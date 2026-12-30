"""The direct connection to Stagewire. It belongs to the HyperDeck service, so there is only one.

Someone signs in the way Stagewire Console does: this app shows a code, and the person allows that code in Stagewire.
The app then registers itself in Stagewire and gets a key of its own. With that key it keeps a socket open, on which
it gets the stream destinations of the chosen job, with their keys, and reports what the devices do.

The sign-in runs out when nobody uses it for some weeks. Then only choosing a job needs a new one. The app's own key
lasts until someone removes it in Stagewire.

Everything is kept in ``stagewire.json``. Its keys never go to the page or to the log.
"""

import asyncio
import json
import logging
import re
import socket
import ssl
import time
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus, WebSocketException

from app.backend import core_daemon, wp_daemon
from app.backend.config_store import file_lock, split_host_port
from app.backend.device_states import device_states
from app.backend.hyperdeck_control import HYPERDECK_PORT
from app.backend.paths import data_path
from app.backend.stream_profiles import changes_made_here, load_profiles, merge_plan, remove_other_jobs, update_profiles
from app.backend.utils import app_version, atomic_json_write, describe_error
from app.backend.wp_control import WP_PORT

logger = logging.getLogger(__name__)
# These write addresses to the log, and the address of the socket has the key in it.
logging.getLogger("websockets").setLevel(logging.WARNING)

STAGEWIRE_FILE = data_path("stagewire.json")
STREAM_PROFILES_FILE = data_path("stream_profiles.json")

API = "/api/v1"
POLL_SECONDS = 2.0
LOGIN_SECONDS = 11 * 60  # Stagewire's codes last ten minutes.
RENEW_SECONDS = 45 * 60  # Its short keys last an hour.
LOOK_SECONDS = 2.0  # A change of a device is reported this soon.
REPORT_SECONDS = 10.0
# Stagewire doesn't tell when the video plan changes, so the plan is asked for.
REFRESH_SECONDS = 30.0
MAX_WAIT_SECONDS = 60.0
MAX_JOBS = 50

SIGN_IN_AGAIN = "The sign-in has run out. Sign in to Stagewire again."
NOT_ACCEPTED = "Stagewire no longer accepts this connection. Disconnect, and connect again."


class StagewireError(Exception):
    """Something that the person at the page has to know."""


def tidy_address(text: str) -> str:
    """Return the address of Stagewire as typed: with or without https, and maybe that of a page in it."""
    found = re.match(r"\s*(?:(https?)://)?([^\s/?#@]+)", text or "", re.IGNORECASE)
    if not found:
        return ""
    host = found[2].lower()
    near = re.match(
        r"(localhost|127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.|[^.]+(:\d+)?$|.*\.(local|lan)(:\d+)?$)", host
    )
    return f"{(found[1] or ('http' if near else 'https')).lower()}://{host}"


def _reason(response: httpx.Response) -> str:
    try:
        detail = response.json()["detail"]
    except (ValueError, KeyError, TypeError):
        detail = None
    return detail if isinstance(detail, str) else f"Stagewire answered with error {response.status_code}."


def _unreachable(exc: Exception) -> str:
    cause = exc.__cause__ if isinstance(exc, httpx.HTTPError) and exc.__cause__ else exc
    while cause.__cause__ or cause.__context__:
        cause = cause.__cause__ or cause.__context__
    if isinstance(cause, ssl.SSLCertVerificationError):
        return "Stagewire's certificate is not trusted on this computer."
    if isinstance(exc, httpx.TimeoutException):
        cause = TimeoutError()
    if isinstance(cause, OSError):
        return f"Stagewire can't be reached. {describe_error(cause)}"
    return "Stagewire can't be reached."


class StagewireClient:
    def __init__(self) -> None:
        self.saved: dict[str, Any] = {}
        self.asked: dict[str, str] = {}  # The code while someone is asked to allow it.
        self.problem = ""
        self.connected = False
        self.plan_at = ""
        self.destinations = 0
        self.devices: list[dict[str, Any]] = []  # The video devices in the plan.
        self.assignment_id = ""
        self.revision = -1
        self._told: dict[str, Any] = {}  # The changes made here that Stagewire knows about.
        self._access = ""
        self._access_at = 0.0
        self._renewing = asyncio.Lock()
        self._changing = asyncio.Lock()
        self._wake = asyncio.Event()
        self._tasks: dict[str, asyncio.Task] = {}

    # --- Start and stop ---

    def start(self) -> None:
        try:
            with open(STAGEWIRE_FILE, encoding="utf-8") as f:
                saved = json.load(f)
            self.saved = saved if isinstance(saved, dict) else {}
        except (OSError, ValueError):
            self.saved = {}
        self._tasks["connection"] = asyncio.create_task(self._stay_connected())

    async def stop(self) -> None:
        for task in self._tasks.values():
            task.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        self._tasks.clear()

    def _save(self) -> None:
        with file_lock(STAGEWIRE_FILE):
            atomic_json_write(STAGEWIRE_FILE, self.saved)

    @property
    def job(self) -> dict[str, str]:
        return self.saved.get("job") or {}

    def status(self) -> dict[str, Any]:
        """What the page shows. It has no keys."""
        return {
            "step": "waiting" if self.asked else "on" if self.saved.get("utility_token") else "off",
            "address": self.saved.get("address", ""),
            "code": self.asked.get("code", ""),
            "link": self.asked.get("link", ""),
            "signed_in": bool(self.saved.get("refresh")),
            "who": self.saved.get("who", ""),
            "connected": self.connected,
            "problem": self.problem,
            "job": self.job or None,
            "destinations": self.destinations,
            "plan_at": self.plan_at,
        }

    # --- Calls to Stagewire's API ---

    async def _http(
        self, method: str, url: str, headers: dict[str, str] | None = None, body: Any = None
    ) -> httpx.Response:
        try:
            async with httpx.AsyncClient(timeout=15, follow_redirects=method == "GET") as client:
                return await client.request(method, url, headers=headers, json=body)
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise StagewireError(_unreachable(exc)) from exc

    def _take_session(self, answer: dict[str, Any]) -> None:
        user = answer.get("user") or {}
        self._access = answer["access_token"]
        self._access_at = time.monotonic()
        self.saved.update(refresh=answer["refresh_token"], who=user.get("full_name") or user.get("email") or "")

    async def _renew(self, old_access: str) -> None:
        async with self._renewing:
            if self._access and self._access != old_access:
                return  # Another call did it in the meantime.
            refresh = self.saved.get("refresh")
            if not refresh:
                raise StagewireError(SIGN_IN_AGAIN)
            response = await self._http(
                "POST", f"{self.saved['api']}{API}/auth/refresh", {"X-Refresh-Token": refresh}
            )
            if response.status_code == 401:
                self.saved.pop("refresh", None)
                self._access = ""
                self._save()
                raise StagewireError(SIGN_IN_AGAIN)
            if response.status_code != 200:
                raise StagewireError(_reason(response))
            self._take_session(response.json())
            self._save()

    async def _api(self, method: str, path: str, body: Any = None) -> Any:
        if not self._access or time.monotonic() - self._access_at > RENEW_SECONDS:
            await self._renew(self._access)
        url = f"{self.saved['api']}{API}{path}"
        access = self._access
        response = await self._http(method, url, {"Authorization": f"Bearer {access}"}, body)
        if response.status_code == 401:
            await self._renew(access)
            response = await self._http(method, url, {"Authorization": f"Bearer {self._access}"}, body)
        if not response.is_success:
            raise StagewireError(_reason(response))
        return response.json() if response.content else None

    # --- Signing in ---

    async def connect(self, address: str) -> None:
        wanted = tidy_address(address)
        if not wanted:
            raise StagewireError("Type the address that you open Stagewire on.")
        known = self.saved.get("address")
        if self.saved.get("utility_token") and wanted != known:
            raise StagewireError("Disconnect first, to use another Stagewire.")
        self.cancel()

        # Stagewire's own page says where its API is. It can be on another address.
        page = await self._http("GET", f"{wanted}/env-config.js")
        site = tidy_address(str(page.url))
        text = page.text if page.is_success else ""
        said = re.search(r"API_BASE_URL[\"']?\s*:\s*[\"'](https?://[^\"']+?)/*[\"']", text)
        api = said[1] if said else site
        response = await self._http(
            "POST", f"{api}{API}/auth/devices/start", body={"name": f"HyperDeck Tools on {socket.gethostname()}"[:80]}
        )
        try:
            start = response.json()
            asked = {"code": start["user_code"], "link": f"{site}{start['path']}"}
            device_code = start["device_code"]
        except (ValueError, KeyError, TypeError):
            if response.status_code == 429:
                raise StagewireError(_reason(response)) from None
            raise StagewireError(
                "There is no Stagewire on that address, or it is too old for a direct connection."
            ) from None
        self.problem = ""
        self.asked = asked
        self._tasks["login"] = asyncio.create_task(self._wait_until_allowed(device_code, wanted, api))

    def cancel(self) -> None:
        self.asked = {}
        if task := self._tasks.pop("login", None):
            task.cancel()

    async def _wait_until_allowed(self, device_code: str, address: str, api: str) -> None:
        ends_at = time.monotonic() + LOGIN_SECONDS
        try:
            while time.monotonic() < ends_at:
                await asyncio.sleep(POLL_SECONDS)
                try:
                    response = await self._http(
                        "POST", f"{api}{API}/auth/devices/collect", body={"device_code": device_code}
                    )
                except StagewireError:
                    continue  # The network can come back.
                if response.status_code == 202 or response.status_code >= 500:
                    continue
                if response.status_code == 200:
                    await self._signed_in(response.json(), address, api)
                    return
                if response.status_code == 403:
                    raise StagewireError("It was not allowed in Stagewire.")
                break
            raise StagewireError("Nobody allowed it in time. Try again.")
        except StagewireError as exc:
            self.problem = str(exc)
        except Exception as exc:
            logger.error("Signing in to Stagewire failed: %s", type(exc).__name__)
            self.problem = "The sign-in failed. Try again."
        finally:
            if self._tasks.get("login") is asyncio.current_task():
                self.asked = {}

    async def _signed_in(self, answer: dict[str, Any], address: str, api: str) -> None:
        if (answer.get("user") or {}).get("role") not in ("admin", "manager"):
            await self._log_out(api, answer["refresh_token"])
            raise StagewireError("A viewer can't connect devices. Allow it as an editor or an admin in Stagewire.")
        self.saved.update(address=address, api=api)
        self._take_session(answer)
        self._save()
        registered = {str(utility["id"]) for utility in await self._api("GET", "/sync/utilities")}
        if self.saved.get("utility_id") not in registered:
            name = f"HyperDeck Tools on {socket.gethostname()}"
            utility = await self._api("POST", "/sync/utilities", {"name": name})
            self.saved.update(utility_id=str(utility["id"]), utility_token=utility["token"])
            self.saved.pop("job", None)
            self._save()
        self._wake.set()

    async def disconnect(self) -> bool:
        """Forget Stagewire. Returns whether this app was removed there too."""
        async with self._changing:
            self.cancel()
            # Stagewire also tells on the socket that this app was removed, and then these are forgotten.
            utility_id, api = self.saved.get("utility_id"), self.saved.get("api")
            removed = not utility_id
            if utility_id and self.saved.get("refresh"):
                with suppress(StagewireError):
                    await self._api("DELETE", f"/sync/utilities/{utility_id}")
                    removed = True
            await self._log_out(api, self.saved.get("refresh"))
            self._forget()
            await self._remove_other_jobs("")
            return removed

    async def _log_out(self, api: str | None, refresh: str | None) -> None:
        if api and refresh:
            with suppress(StagewireError):
                await self._http("POST", f"{api}{API}/auth/logout", {"X-Refresh-Token": refresh})

    def _forget(self, problem: str = "") -> None:
        self.saved = {"address": self.saved.get("address", "")}
        self._access = ""
        self.connected = False
        self.problem = problem
        self._forget_plan()
        self._save()
        self._drop_socket()

    def _forget_plan(self) -> None:
        self.assignment_id = ""
        self.revision = -1
        self.devices = []
        self.destinations = 0
        self.plan_at = ""

    # --- The job ---

    async def jobs(self, search: str) -> list[dict[str, str]]:
        path = f"/jobs?newest_first=true&limit={MAX_JOBS}"
        if search.strip():
            path += f"&search={quote(search.strip()[:200])}"
        return [self._job_info(job) for job in await self._api("GET", path)]

    @staticmethod
    def _job_info(job: dict[str, Any]) -> dict[str, str]:
        return {
            "id": str(job["id"]),
            "title": str(job.get("title") or ""),
            "venue": str(job.get("venue_name") or ""),
            "date": str(job.get("start_date") or job.get("event_date") or "")[:10],
        }

    async def choose_job(self, job_id: str) -> None:
        """Use one job, or none when *job_id* is empty."""
        async with self._changing:
            job = self._job_info(await self._api("GET", f"/jobs/{quote(job_id, safe='')}")) if job_id else None
            before = self.saved.get("job")
            # Before Stagewire answers, because the plan can arrive on the socket sooner.
            self.saved.update(job=job, destinations=None)
            try:
                kept = None
                if job:
                    body = {"utility_id": self.saved["utility_id"], "job_id": job["id"]}
                    kept = (await self._api("POST", "/sync/video/assignments", body))["id"]
                for old in await self._api("GET", f"/sync/video/assignments?utility_id={self.saved['utility_id']}"):
                    if old["id"] != kept:
                        await self._api("DELETE", f"/sync/video/assignments/{old['id']}")
            except StagewireError:
                self.saved["job"] = before
                raise
            if (before or {}).get("id") != (job or {}).get("id") and self.assignment_id != kept:
                self._forget_plan()
            self._save()
            await self._remove_other_jobs(job["id"] if job else "")

    async def _remove_other_jobs(self, job_id: str) -> None:
        await asyncio.to_thread(update_profiles, STREAM_PROFILES_FILE, lambda p: remove_other_jobs(p, job_id))

    # --- The socket ---

    def _drop_socket(self) -> None:
        """End the socket. It opens again if there is still a key."""
        self._wake.set()
        if task := self._tasks.get("socket"):
            task.cancel()

    async def _stay_connected(self) -> None:
        wait = POLL_SECONDS
        while True:
            self._wake.clear()
            if not self.saved.get("utility_token"):
                await self._wake.wait()
                wait = POLL_SECONDS
                continue
            self._tasks["socket"] = asyncio.create_task(self._use_socket())
            started = time.monotonic()
            try:
                await asyncio.wait({self._tasks["socket"]})
            finally:
                self._tasks["socket"].cancel()
                self.connected = False
            if time.monotonic() - started > MAX_WAIT_SECONDS:
                wait = POLL_SECONDS
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), wait)
                wait = POLL_SECONDS / 2
            wait = min(wait * 2, MAX_WAIT_SECONDS)

    async def _use_socket(self) -> None:
        url = re.sub("^http", "ws", self.saved["api"]) + f"{API}/ws/sync-utilities?token="
        try:
            async with connect(
                url + quote(self.saved["utility_token"], safe=""), open_timeout=15, max_size=16 * 1024 * 1024
            ) as ws:
                await self._send(ws, "sync.hello", {
                    "platform": "hyperdeck-tools",
                    "version": app_version(),
                    # The kind tells Stagewire that this is not an old Stagewire Link.
                    "capabilities": {"kind": "hyperdeck-tools"},
                })
                self._told = {}
                self.connected = True
                self.problem = ""
                reports = asyncio.create_task(self._report_devices(ws))
                try:
                    async for text in ws:
                        with suppress(ValueError):
                            message = json.loads(text)
                            if isinstance(message, dict):
                                await self._receive(ws, str(message.get("type")), message.get("payload") or {})
                finally:
                    reports.cancel()
        except InvalidStatus as exc:
            refused = exc.response.status_code in (401, 403)
            self.problem = NOT_ACCEPTED if refused else f"Stagewire answered with error {exc.response.status_code}."
        except (OSError, WebSocketException) as exc:
            self.problem = _unreachable(exc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Only the kind of error: its text could hold a key.
            logger.error("The connection to Stagewire failed: %s", type(exc).__name__)
            self.problem = "The connection to Stagewire failed. Trying again."

    @staticmethod
    async def _send(ws: Any, kind: str, payload: dict[str, Any]) -> None:
        await ws.send(json.dumps({"type": kind, "payload": payload}))

    async def _receive(self, ws: Any, kind: str, payload: dict[str, Any]) -> None:
        if kind == "video.assignment":
            await self._take_plan(ws, payload)
        elif kind == "video.unassign" and str(payload.get("assignment_id")) == self.assignment_id:
            # Someone took the job away in Stagewire. The profiles stay, because they may be in use now.
            self._forget_plan()
            self.saved.pop("job", None)
            self._save()
        elif kind == "sync.revoked":
            self._tasks["logout"] = asyncio.create_task(
                self._log_out(self.saved.get("api"), self.saved.get("refresh"))
            )
            self._forget("This connection was removed in Stagewire. Connect again to use it.")

    async def _take_plan(self, ws: Any, payload: dict[str, Any]) -> None:
        assignment_id, job_id = str(payload.get("assignment_id")), str(payload.get("job_id"))
        snapshot = payload.get("snapshot") or {}
        revision = int(snapshot.get("revision", -1))
        if not self.job:
            # Sent from Stagewire's own page instead of chosen here.
            self.saved.update(job=await self._read_job(job_id), destinations=None)
            self._save()
        if job_id != self.job.get("id"):
            text = f"HyperDeck Tools uses another job: {self.job.get('title')}. Change it in HyperDeck Tools."
            await self._send(
                ws, "video.status", {"assignment_id": assignment_id, "applied_revision": -1, "last_error": text}
            )
            return
        devices = [device for device in snapshot.get("devices") or [] if isinstance(device, dict)]
        error = ""
        try:
            await asyncio.to_thread(update_profiles, STREAM_PROFILES_FILE, lambda p: merge_plan(p, job_id, devices))
        except OSError as exc:
            error = f"The stream profiles could not be saved. {describe_error(exc)}"
            logger.error("%s", error)
        first = assignment_id != self.assignment_id
        self.assignment_id = assignment_id
        self.revision = revision
        self.devices = [{key: device.get(key) for key in ("device_id", "name", "identifier")} for device in devices]
        self.destinations = sum(len(device.get("streaming") or []) for device in devices)
        self.plan_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if first:
            self._told = {}
        if first or error or error != self.problem:
            await self._send(ws, "video.status", {
                "assignment_id": assignment_id, "applied_revision": revision, "last_error": error,
            })
        self.problem = error
        # Stagewire compares changes from here with the plan that it sent when the job was chosen. A destination
        # that was added later is missing there, so ask it to send the plan anew. It reads that on a new socket.
        known = {f"{d.get('device_id')}/{p.get('slot')}" for d in devices for p in d.get("streaming") or []}
        if self.saved.get("destinations") is None:
            self.saved["destinations"] = sorted(known)
            self._save()
        elif self.saved.get("refresh") and known - set(self.saved["destinations"]):
            with suppress(StagewireError):
                body = {"utility_id": self.saved["utility_id"], "job_id": job_id}
                await self._api("POST", "/sync/video/assignments", body)
                self.saved["destinations"] = sorted(known)
                self._save()
                self._drop_socket()

    async def _read_job(self, job_id: str) -> dict[str, str]:
        try:
            return self._job_info(await self._api("GET", f"/jobs/{quote(job_id, safe='')}"))
        except StagewireError:
            return {"id": job_id, "title": "", "venue": "", "date": ""}

    # --- What the devices do ---

    async def _report_devices(self, ws: Any) -> None:
        last: list[dict[str, Any]] = []
        reported_at = refreshed_at = time.monotonic()
        while True:
            await asyncio.sleep(LOOK_SECONDS)
            now = time.monotonic()
            try:
                if now - refreshed_at >= REFRESH_SECONDS:
                    refreshed_at = now
                    await self._send(ws, "sync.refresh", {})
                if not self.assignment_id:
                    continue
                devices = await self._describe_devices()
                # The numbers change all the time. They can wait for the next report.
                state = [{**d, "bitrate_kbps": None, "remaining_seconds": None} for d in devices]
                if state == last and now - reported_at < REPORT_SECONDS:
                    continue
                last, reported_at = state, now
                changes = {str(d["device_id"]): d["streaming"] for d in devices if d["streaming"]}
                for device in devices:
                    # Once is enough. If the answer in Stagewire was no, it would be asked again.
                    if device["streaming"] == self._told.get(str(device["device_id"])):
                        device["streaming"] = []
                observed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                await self._send(ws, "video.telemetry", {
                    "assignment_id": self.assignment_id,
                    "revision": self.revision,
                    "devices": [{**device, "observed_at": observed_at} for device in devices],
                })
                self._told = changes
            except WebSocketException:
                return  # The reader of the socket sees it too.
            except Exception as exc:
                logger.error("The devices could not be reported to Stagewire: %s", type(exc).__name__)

    async def _describe_devices(self) -> list[dict[str, Any]]:
        decks, presenters = await device_states()
        config = core_daemon._load_runtime_config()
        found: list[tuple[str, str, dict[str, Any]]] = []
        for name, value in (config.get("hyperdecks") or {}).items():
            host = split_host_port(value, HYPERDECK_PORT)[0]
            if state := decks.get(host):
                online = bool(state.get("connected"))
                found.append((str(name), host, {
                    "transport": str(state.get("transport_status") or "") if online else "Offline",
                    "remaining_seconds": state.get("remaining_recording_seconds") if online else None,
                }))
        for presenter in wp_daemon._enumerate_presenters(config):
            if state := presenters.get(split_host_port(presenter["host"], WP_PORT)[0]):
                status = str(state.get("status") or "")
                found.append((str(presenter["name"]), presenter["host"], {
                    "stream_status": status,
                    "bitrate_kbps": _kbps(state.get("bitrate")) if state.get("live") else None,
                }))

        profiles = await asyncio.to_thread(load_profiles, STREAM_PROFILES_FILE)
        changes = changes_made_here(profiles, self.job.get("id", ""))
        planned = list(self.devices)
        described = []
        for name, host, state in found:
            match = next((d for d in planned if {name.casefold(), host} & _names(d)), None)
            if match:
                planned.remove(match)
            taken = {device["identifier"] for device in described}
            described.append({
                "identifier": name if name not in taken else f"{name} ({host})",
                "device_id": match["device_id"] if match else None,
                "streaming": changes.pop(str(match["device_id"]), []) if match else [],
                **state,
            })
        # A planned device that isn't here can still have destinations that were changed here.
        for device in planned:
            if changed := changes.pop(str(device["device_id"]), None):
                described.append({
                    "identifier": device.get("name") or "Stagewire", "device_id": device["device_id"],
                    "streaming": changed,
                })
        return described


def _names(device: dict[str, Any]) -> set[str]:
    return {str(device[key]).casefold() for key in ("name", "identifier") if device.get(key)}


def _kbps(bits_per_second: Any) -> int | None:
    try:
        return int(float(bits_per_second)) // 1000
    except (TypeError, ValueError):
        return None


client = StagewireClient()

# --- Routes for the page ------------------------------------------------------

router = APIRouter(prefix="/api/stagewire", tags=["stagewire"])


class Address(BaseModel):
    address: str


class Job(BaseModel):
    id: str


def _refused(exc: StagewireError) -> HTTPException:
    return HTTPException(502, str(exc))


@router.get("")
async def stagewire_status() -> dict[str, Any]:
    return client.status()


@router.post("/connect")
async def stagewire_connect(payload: Address) -> dict[str, Any]:
    try:
        await client.connect(payload.address)
    except StagewireError as exc:
        raise _refused(exc) from exc
    return client.status()


@router.post("/cancel")
async def stagewire_cancel() -> dict[str, Any]:
    client.cancel()
    return client.status()


@router.post("/disconnect")
async def stagewire_disconnect() -> dict[str, Any]:
    return {"removed_there": await client.disconnect(), **client.status()}


@router.get("/jobs")
async def stagewire_jobs(search: str = "") -> list[dict[str, str]]:
    try:
        return await client.jobs(search)
    except StagewireError as exc:
        raise _refused(exc) from exc


@router.post("/job")
async def stagewire_choose_job(payload: Job) -> dict[str, Any]:
    try:
        await client.choose_job(payload.id)
    except StagewireError as exc:
        raise _refused(exc) from exc
    return client.status()
