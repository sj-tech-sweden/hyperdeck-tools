"""The shared password, and which web pages may call the API."""

import json

import pytest
from fastapi.testclient import TestClient

from app.backend import auth, server, wp_audit, wp_server
from app.backend.storage_plugin_manager import SECRET_MASK

pytestmark = pytest.mark.real_login

PASSWORD = "correct horse"


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.delenv(auth.PASSWORD_ENV, raising=False)
    monkeypatch.setattr(auth, "AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.setattr(auth, "_failed_logins", {})
    for module in (server, wp_server):
        monkeypatch.setattr(module, "CONFIG_FILE", str(tmp_path / "config.json"))
    monkeypatch.setattr("app.backend.storage_plugin_manager.CONFIG_FILE", str(tmp_path / "config.json"))
    monkeypatch.setattr(wp_server, "YOUTUBE_CONFIG_FILE", str(tmp_path / "youtube_config.json"))
    return tmp_path


@pytest.fixture()
def anonymous():
    return TestClient(server.app, base_url="http://deck.local:8008")


@pytest.fixture()
def client(anonymous):
    assert anonymous.post("/api/auth/setup", json={"password": PASSWORD}).status_code == 200
    return anonymous


def _wp_client(cookies=None):
    return TestClient(wp_server.app, base_url="http://deck.local:8009", cookies=cookies)


def _cookies(client):
    return {auth.COOKIE_NAME: client.cookies[auth.COOKIE_NAME]}


def _api_routes(app):
    for path, operations in app.openapi()["paths"].items():
        for method in operations:
            yield method, path.replace("{", "").replace("}", "")


@pytest.mark.parametrize("app", [server.app, wp_server.app])
def test_every_api_route_needs_a_login(app):
    auth.set_password(PASSWORD)
    client = TestClient(app)
    routes = [r for r in _api_routes(app) if r[1].startswith("/api/") and r[1] not in auth.PUBLIC_API_PATHS]
    guarded = [r for r in routes if not r[1].startswith(auth.TOKEN_API_PREFIX)]
    assert len(guarded) > 30
    for method, path in guarded:
        assert client.request(method, path).status_code == 401, (method, path)
    # The integration API answers with its own check: 503 until a token is configured.
    for method, path in set(routes) - set(guarded):
        assert client.request(method, path).status_code in (401, 503), (method, path)


@pytest.mark.parametrize("path", ["/docs", "/openapi.json", "/api", "/api/unknown"])
def test_other_private_paths_need_a_login(anonymous, path):
    assert anonymous.get(path).status_code == 401


def test_nothing_is_open_before_a_password_is_chosen(anonymous):
    assert anonymous.get("/api/config").status_code == 401
    assert anonymous.get("/api/auth/status").json()["password_set"] is False
    assert "/api/auth/login" in anonymous.get("/").text


def test_first_password_can_only_be_chosen_once(client):
    assert client.get("/api/config").status_code == 200
    other = TestClient(server.app)
    assert other.post("/api/auth/setup", json={"password": "another password"}).status_code == 409
    with pytest.raises(auth.PasswordAlreadySetError):
        auth.set_password("another password", only_if_unset=True)
    assert auth.verify_password(PASSWORD)


def test_short_password_is_refused(anonymous):
    assert anonymous.post("/api/auth/setup", json={"password": "1234567"}).status_code == 400
    assert not auth.is_password_set()


def test_one_login_covers_both_services_and_opens_the_app(client):
    assert "/app.js" in client.get("/").text
    assert _wp_client(_cookies(client)).get("/api/wp/config").status_code == 200
    assert _wp_client().get("/api/wp/config").status_code == 401


def test_wrong_password_and_lockout(client):
    other = TestClient(server.app)
    for _ in range(auth.MAX_FAILED_LOGINS):
        assert other.post("/api/auth/login", json={"password": "wrong"}).status_code == 403
    assert other.post("/api/auth/login", json={"password": PASSWORD}).status_code == 429
    # People who are already logged in are not affected.
    assert client.get("/api/config").status_code == 200


def test_logout(client):
    client.post("/api/auth/logout")
    assert client.get("/api/config").status_code == 401
    assert client.post("/api/auth/login", json={"password": PASSWORD}).status_code == 200
    assert client.get("/api/config").status_code == 200


def test_changing_the_password_logs_others_out(client):
    old = _cookies(client)
    payload = {"current_password": "wrong", "new_password": "a new password"}
    assert client.post("/api/auth/password", json=payload).status_code == 403
    payload["current_password"] = PASSWORD
    assert client.post("/api/auth/password", json=payload).status_code == 200
    assert client.get("/api/config").status_code == 200
    assert _wp_client(old).get("/api/wp/config").status_code == 401
    assert not auth.verify_password(PASSWORD)


@pytest.mark.parametrize(("app", "path"), [(server.app, "/api/events"), (wp_server.app, "/api/wp/events")])
def test_changing_the_password_ends_live_updates(app, path, monkeypatch):
    # Logged in when the page connects, logged out by the time of the first update.
    answers = iter([True])
    monkeypatch.setattr(auth, "is_authenticated", lambda _request: next(answers, False))
    res = TestClient(app).get(path)
    assert (res.status_code, res.text) == (200, "")


def test_password_from_the_environment(client, monkeypatch):
    old = _cookies(client)
    monkeypatch.setenv(auth.PASSWORD_ENV, "from-env")
    assert client.get("/api/config").status_code == 401
    assert client.post("/api/auth/login", json={"password": PASSWORD}).status_code == 403
    assert client.post("/api/auth/login", json={"password": "from-env"}).status_code == 200
    assert client.get("/api/config").status_code == 200
    payload = {"current_password": "from-env", "new_password": "a new password"}
    assert client.post("/api/auth/password", json=payload).status_code == 409
    monkeypatch.setenv(auth.PASSWORD_ENV, "changed")
    assert client.get("/api/config").status_code == 401
    assert _wp_client(old).get("/api/wp/config").status_code == 401


@pytest.mark.parametrize("token", ["", ".", "9999999999.", "9999999999.x", "x.y", "²²²²²²²²²²²².x", "9999999999.é"])
def test_forged_sessions_are_refused(token):
    auth.set_password(PASSWORD)
    assert not auth.is_valid_token(token, "session")


def test_tokens_expire_and_have_one_purpose():
    auth.set_password(PASSWORD)
    assert auth.is_valid_token(auth.create_token("session", 60), "session")
    assert not auth.is_valid_token(auth.create_token("session", -1), "session")
    assert not auth.is_valid_token(auth.create_token("youtube", 60), "session")


@pytest.mark.parametrize(
    ("origin", "allowed"),
    [
        ("http://deck.local:8008", True),
        ("http://deck.local:8009", True),
        ("http://deck.local", True),
        ("http://deck.local:3000", False),
        ("http://evil.example", False),
        ("http://evil.example:8009", False),
        ("http://deck.local.evil.example:8009", False),
        ("http://deck.local:8009@evil.example", False),
        ("http://deck.local:bad", False),
        ("null", False),
    ],
)
def test_only_the_apps_own_pages_may_call_it(client, origin, allowed):
    headers = {"Origin": origin}
    res = client.get("/api/config", headers=headers)
    assert res.status_code == (200 if allowed else 403)
    assert res.headers.get("access-control-allow-origin") == (origin if allowed else None)

    preflight_headers = {**headers, "Access-Control-Request-Method": "POST"}
    preflight = client.options("/api/control/x/format-card", headers=preflight_headers)
    assert preflight.status_code == (204 if allowed else 403)

    # A page on another site can send a form without a preflight.
    assert client.post("/api/config", headers=headers, json={}).status_code == (200 if allowed else 403)


def test_extra_origins(monkeypatch):
    monkeypatch.setenv("HYPERDECK_CORS_ORIGINS", "*, https://Decks.example.com/")
    middleware = auth.AccessMiddleware(server.app)
    assert middleware._is_allowed_origin("https://decks.example.com", "10.0.0.5:8008")
    assert not middleware._is_allowed_origin("https://evil.example", "10.0.0.5:8008")


def test_saved_passwords_stay_on_the_server(client, data_dir, monkeypatch):
    dest = {"plugin_type": "smb", "label": "NAS", "config": {"server": "nas", "username": "u", "password": "hunter22"}}
    dest_id = client.post("/api/storage-destinations", json=dest).json()["id"]

    def saved():
        return json.loads((data_dir / "config.json").read_text())["storage_destinations"][0]["config"]

    listed = client.get("/api/storage-destinations").json()["storage_destinations"][0]
    config = client.get("/api/config").json()
    assert listed["config"] == {"server": "nas", "username": "u", "password": SECRET_MASK}
    assert "hunter22" not in json.dumps(config)

    # Saving what the page shows keeps the password, on both routes.
    client.post("/api/storage-destinations", json={**listed, "label": "Renamed"})
    assert saved()["password"] == "hunter22"
    client.post("/api/config", json=config)
    assert saved()["password"] == "hunter22"

    tested = []
    monkeypatch.setattr(
        "app.backend.storage_plugin_manager.test_storage_connection",
        lambda _type, config: tested.append(config) or {"ok": True, "message": ""},
    )
    client.post("/api/storage-plugins/smb/test", json={"id": dest_id, "config": listed["config"]})
    assert tested[0]["password"] == "hunter22"

    client.post("/api/storage-destinations", json={**listed, "config": {**listed["config"], "password": "new"}})
    assert saved()["password"] == "new"
    client.post("/api/storage-destinations", json={**listed, "config": {**listed["config"], "password": ""}})
    assert saved()["password"] == ""


def test_apply_log_hides_stream_keys(data_dir, monkeypatch):
    log = data_dir / "wp_apply_log.jsonl"
    monkeypatch.setattr(wp_audit, "AUDIT_LOG", str(log))
    details = {"Stream Key": "abcd-1234", "Password": "hunter22", "Current URL": "srt://x?passphrase=s3cret&mode=caller"}
    log.write_text(json.dumps({"host": "old", "details": details}) + "\nnot json abcd-1234\n")

    wp_audit.redact_existing_log()
    wp_audit.log_wp_apply("new", "device_settings", details=details)

    text = log.read_text()
    assert [json.loads(line)["host"] for line in text.splitlines()] == ["old", "new"]
    assert not any(secret in text for secret in ("abcd-1234", "hunter22", "s3cret"))
    assert "mode=caller" in text
    assert log.stat().st_mode & 0o077 == 0


def test_youtube_sign_in_must_start_in_the_app(data_dir):
    auth.set_password(PASSWORD)
    client = _wp_client()
    client.post("/api/auth/login", json={"password": PASSWORD})
    (data_dir / "youtube_config.json").write_text(json.dumps({"client_id": "id"}))
    callback = "/api/wp/plugins/keys/youtube/callback"

    assert "expired" in client.get(callback, params={"code": "attacker"}).text
    auth_url = client.get("/api/wp/plugins/keys/youtube/authorize").json()["auth_url"]
    state = auth_url.split("state=")[1].split("&")[0]
    assert "credentials not configured" in client.get(callback, params={"code": "x", "state": state}).text

    page = client.get(callback, params={"error": "<script>alert(1)</script>"}).text
    assert "<script>alert(1)" not in page
