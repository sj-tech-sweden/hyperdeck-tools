"""One shared password for both services, plus the check on which web pages may call them.

``AccessMiddleware`` guards every API route by default. A new route is therefore
private unless its path is listed in ``PUBLIC_API_PATHS``.

The password hash and the key that signs sessions live in ``auth.json`` in the
data folder. Both services read that file and browsers send cookies to every
port of a host, so logging in to one service also logs in to the other.
"""

import argparse
import asyncio
import base64
import getpass
import hashlib
import hmac
import logging
import os
import secrets
import time
from typing import Any
from urllib.parse import SplitResult, urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import Response

from app.backend.config_store import read_config, update_config
from app.backend.paths import data_path, program_path

logger = logging.getLogger(__name__)

AUTH_FILE = data_path("auth.json")
PASSWORD_ENV = "HYPERDECK_PASSWORD"
LOGIN_PAGE = program_path("frontend", "login.html")

COOKIE_NAME = "hyperdeck_session"
# Kept after logging out. It shows that someone has logged in with this browser before.
BROWSER_COOKIE_NAME = "hyperdeck_browser"
BROWSER_SECONDS = 365 * 24 * 3600
SESSION_SECONDS = 30 * 24 * 3600
OAUTH_STATE_SECONDS = 15 * 60
MIN_PASSWORD_LENGTH = 8

MAX_FAILED_LOGINS = 5
LOCKOUT_SECONDS = 30.0

PUBLIC_API_PATHS = frozenset(
    {"/api/auth/status", "/api/auth/setup", "/api/auth/login", "/api/auth/logout"}
)
# These routes check their own bearer token (see stagewire_integration.py).
TOKEN_API_PREFIX = "/api/integration/stagewire/"
PRIVATE_PATHS = ("/api", "/docs", "/redoc", "/openapi.json")


# --- Password ---------------------------------------------------------------


def _hash_password(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32).hex()


def _env_password() -> str:
    return os.environ.get(PASSWORD_ENV, "")


def is_password_set() -> bool:
    return bool(_env_password() or read_config(AUTH_FILE).get("password_hash"))


def verify_password(password: str) -> bool:
    env_password = _env_password()
    if env_password:
        return hmac.compare_digest(password.encode(), env_password.encode())
    stored = read_config(AUTH_FILE)
    if not stored.get("password_hash"):
        return False
    return hmac.compare_digest(_hash_password(password, bytes.fromhex(stored["salt"])), stored["password_hash"])


class PasswordAlreadySetError(RuntimeError):
    """Someone else chose the first password in the meantime."""


def set_password(password: str, only_if_unset: bool = False) -> None:
    """Store a new password. Every existing session stops working."""
    salt = secrets.token_bytes(16)
    password_hash = _hash_password(password, salt)

    def _save(stored: dict[str, Any]) -> None:
        if only_if_unset and stored.get("password_hash"):
            raise PasswordAlreadySetError
        stored.update(salt=salt.hex(), password_hash=password_hash, session_key=secrets.token_hex(32))

    update_config(AUTH_FILE, _save)


# --- Signed tokens ----------------------------------------------------------


def _signing_key() -> bytes | None:
    """Return the key for sessions, or None when no password has been set.

    With a password from the environment, the key also depends on that password,
    so changing it logs everyone out.
    """
    stored = read_config(AUTH_FILE)
    env_password = _env_password()
    if not env_password:
        return bytes.fromhex(stored["session_key"]) if stored.get("password_hash") else None
    if not stored.get("session_key"):
        stored = update_config(AUTH_FILE, lambda data: data.setdefault("session_key", secrets.token_hex(32)))
    return hmac.digest(bytes.fromhex(stored["session_key"]), env_password.encode(), "sha256")


def _signature(key: bytes, purpose: str, expires: str) -> str:
    digest = hmac.digest(key, f"{purpose}:{expires}".encode(), "sha256")
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def create_token(purpose: str, lifetime: int) -> str:
    key = _signing_key()
    if key is None:
        raise RuntimeError("No password has been set")
    expires = str(int(time.time()) + lifetime)
    return f"{expires}.{_signature(key, purpose, expires)}"


def is_valid_token(token: str, purpose: str) -> bool:
    expires, _, signature = token.partition(".")
    if not (expires.isascii() and expires.isdigit() and signature):
        return False
    key = _signing_key()
    if key is None or not hmac.compare_digest(signature.encode(), _signature(key, purpose, expires).encode()):
        return False
    return int(expires) > time.time()


def is_authenticated(request: Request) -> bool:
    return is_valid_token(request.cookies.get(COOKIE_NAME, ""), "session")


def _set_session_cookie(request: Request, response: Response) -> None:
    # SameSite=Lax also stops other websites from using the cookie, while the
    # return from Google's sign-in page still works.
    response.set_cookie(
        COOKIE_NAME,
        create_token("session", SESSION_SECONDS),
        max_age=SESSION_SECONDS,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
    )


def _browser_id(request: Request) -> str:
    """Return the ID of a browser that has logged in before, or an empty text."""
    browser_id, _, token = request.cookies.get(BROWSER_COOKIE_NAME, "").partition(".")
    return browser_id if browser_id and is_valid_token(token, f"browser:{browser_id}") else ""


def _set_login_cookies(request: Request, response: Response) -> None:
    _set_session_cookie(request, response)
    browser_id = _browser_id(request) or secrets.token_hex(16)
    response.set_cookie(
        BROWSER_COOKIE_NAME,
        f"{browser_id}.{create_token(f'browser:{browser_id}', BROWSER_SECONDS)}",
        max_age=BROWSER_SECONDS,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
    )


# --- Which web pages may call the API ---------------------------------------


def _extra_origins() -> set[str]:
    origins: set[str] = set()
    for name in ("HYPERDECK_CORS_ORIGINS", "WP_CORS_ORIGINS"):
        origins.update(o.strip().rstrip("/").lower() for o in os.environ.get(name, "").split(",") if o.strip())
    if "*" in origins:
        origins.discard("*")
        logger.warning("Ignoring '*' in the allowed origins: it would let any website control the app.")
    return origins


def _own_ports() -> set[int]:
    # 80 and 443 cover a published Docker port or a reverse proxy on this host.
    ports = {8008, 8009, 80, 443}
    for name in ("HD_PORT", "HYPERDECK_PORT", "WP_PORT", "WP_HTTP_PORT"):
        value = os.environ.get(name, "")
        if value.isdigit():
            ports.add(int(value))
    return ports


def _port(url: SplitResult) -> int | None:
    return url.port or {"http": 80, "https": 443}.get(url.scheme)


class AccessMiddleware:
    """Require a session for the API, and refuse calls made by other websites."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.extra_origins = _extra_origins()
        self.own_ports = _own_ports()

    def _is_allowed_origin(self, origin: str, host: str) -> bool:
        if origin.lower() in self.extra_origins:
            return True
        try:
            source, own = urlsplit(origin), urlsplit(f"//{host}")
            if source.scheme not in ("http", "https") or not source.hostname or source.hostname != own.hostname:
                return False
            return source.netloc.lower() == own.netloc.lower() or _port(source) in self.own_ports
        except ValueError:
            return False

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["path"].startswith(TOKEN_API_PREFIX):
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        headers = Headers(scope=scope)
        origin = headers.get("origin")
        path = scope["path"]

        if origin is not None and not self._is_allowed_origin(origin, headers.get("host", "")):
            response: Response = JSONResponse({"detail": "This website may not use HyperDeck Tools."}, 403)
            await response(scope, receive, send)
            return

        async def send_with_cors(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                # Other websites may not show the page in a frame, where a click could be stolen.
                security_headers = MutableHeaders(scope=message)
                security_headers["Content-Security-Policy"] = "frame-ancestors 'self'"
                security_headers["X-Content-Type-Options"] = "nosniff"
            if origin is not None and message["type"] == "http.response.start":
                response_headers = MutableHeaders(scope=message)
                response_headers["Access-Control-Allow-Origin"] = origin
                response_headers["Access-Control-Allow-Credentials"] = "true"
                response_headers.add_vary_header("Origin")
            await send(message)

        if origin is not None and scope["method"] == "OPTIONS" and "access-control-request-method" in headers:
            response = Response(
                status_code=204,
                headers={
                    "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE",
                    "Access-Control-Allow-Headers": headers.get("access-control-request-headers", ""),
                    "Access-Control-Max-Age": "600",
                },
            )
            await response(scope, receive, send_with_cors)
            return

        if path == "/":
            await self._serve_page(request, scope, receive, send_with_cors)
            return

        is_private = path not in PUBLIC_API_PATHS and any(path == p or path.startswith(p + "/") for p in PRIVATE_PATHS)
        if is_private and not is_authenticated(request):
            response = JSONResponse({"detail": "Log in first."}, 401)
            await response(scope, receive, send_with_cors)
            return

        await self.app(scope, receive, send_with_cors)

    async def _serve_page(self, request: Request, scope: dict[str, Any], receive: Any, send: Any) -> None:
        """Serve the app, or the login page in its place."""
        if not is_authenticated(request):
            await FileResponse(LOGIN_PAGE, headers={"Cache-Control": "no-store"})(scope, receive, send)
            return

        # Opening the page renews the session, so regular users stay logged in.
        renewed = Response()
        _set_session_cookie(request, renewed)

        async def send_renewed(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                response_headers = MutableHeaders(scope=message)
                response_headers["Cache-Control"] = "no-store"
                response_headers.append("Set-Cookie", renewed.headers["set-cookie"])
            await send(message)

        await self.app(scope, receive, send_renewed)


# --- Routes -----------------------------------------------------------------

router = APIRouter(prefix="/api/auth", tags=["auth"])

_failed_logins: dict[str, tuple[int, float]] = {}


class PasswordPayload(BaseModel):
    password: str


class ChangePasswordPayload(BaseModel):
    current_password: str
    new_password: str


def _check_new_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(400, f"Use at least {MIN_PASSWORD_LENGTH} characters.")


async def _check_password(request: Request, password: str) -> None:
    # Behind a proxy or Docker everyone can have the same address. So a browser that has logged in before is
    # counted on its own, and wrong passwords from others do not lock it out.
    client = _browser_id(request) or (request.client.host if request.client else "")
    now = time.monotonic()
    for host in [h for h, (_, last) in _failed_logins.items() if now - last > LOCKOUT_SECONDS]:
        del _failed_logins[host]
    failures = _failed_logins.get(client, (0, 0.0))[0]
    if failures >= MAX_FAILED_LOGINS:
        raise HTTPException(429, f"Too many wrong passwords. Wait {LOCKOUT_SECONDS:.0f} seconds and try again.")
    # Count the attempt before the slow check, so parallel attempts are limited too.
    _failed_logins[client] = (failures + 1, now)
    if not await asyncio.to_thread(verify_password, password):
        raise HTTPException(403, "Wrong password.")
    _failed_logins.pop(client, None)


@router.get("/status")
async def auth_status(request: Request) -> dict[str, bool]:
    return {
        "authenticated": is_authenticated(request),
        "password_set": is_password_set(),
        "can_change_password": not _env_password(),
    }


@router.post("/setup")
async def setup_password(payload: PasswordPayload, request: Request, response: Response) -> dict[str, str]:
    """Choose the first password."""
    _check_new_password(payload.password)
    if is_password_set():
        raise HTTPException(409, "A password has already been set. Reload the page and log in.")
    try:
        await asyncio.to_thread(set_password, payload.password, only_if_unset=True)
    except PasswordAlreadySetError:
        raise HTTPException(409, "A password has already been set. Reload the page and log in.")
    _set_login_cookies(request, response)
    return {"status": "ok"}


@router.post("/login")
async def login(payload: PasswordPayload, request: Request, response: Response) -> dict[str, str]:
    await _check_password(request, payload.password)
    _set_login_cookies(request, response)
    return {"status": "ok"}


@router.post("/logout")
async def logout(response: Response) -> dict[str, str]:
    response.delete_cookie(COOKIE_NAME, httponly=True, samesite="lax")
    return {"status": "ok"}


@router.post("/password")
async def change_password(payload: ChangePasswordPayload, request: Request, response: Response) -> dict[str, str]:
    if _env_password():
        raise HTTPException(409, f"The password is set by {PASSWORD_ENV}. Change it there.")
    _check_new_password(payload.new_password)
    await _check_password(request, payload.current_password)
    await asyncio.to_thread(set_password, payload.new_password)
    _set_login_cookies(request, response)
    return {"status": "ok"}


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="python -m app.backend.auth",
        description="Set a new HyperDeck Tools password, for example when it has been forgotten.",
    )
    parser.parse_args()
    if _env_password():
        parser.exit(1, f"The password is set by {PASSWORD_ENV}. Change it there.\n")
    password = getpass.getpass("New password: ")
    if len(password) < MIN_PASSWORD_LENGTH:
        parser.exit(1, f"Use at least {MIN_PASSWORD_LENGTH} characters.\n")
    if getpass.getpass("Repeat it: ") != password:
        parser.exit(1, "The passwords are different.\n")
    set_password(password)
    print("Password changed. Everyone has been logged out.")


if __name__ == "__main__":
    main()
