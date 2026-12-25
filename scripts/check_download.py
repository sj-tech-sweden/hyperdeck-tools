#!/usr/bin/env python3
"""Start a packaged download and check that it works. Usage: check_download.py PROGRAM

A packaged program can be built without errors and still miss the web page, the
plugins or their libraries, so this looks at each of them.
"""
import http.cookiejar
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request

HD, WP = "http://127.0.0.1:8008", "http://127.0.0.1:8009"
STORAGE_PLUGINS = {"nextcloud", "nfs", "s3", "sharepoint", "smb"}

SCHEDULE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "templates", "schedule_template.xlsx")
# Not real either: enough to make the YouTube plugin try to log in.
YOUTUBE = {"YOUTUBE_CLIENT_ID": "x", "YOUTUBE_CLIENT_SECRET": "x", "YOUTUBE_REFRESH_TOKEN": "x"}

opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


def call(url: str, payload: dict | None = None) -> str:
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(url, data, {"Content-Type": "application/json"})
    with opener.open(request, timeout=60) as response:
        return response.read().decode()


def wait_until_ready(process: subprocess.Popen) -> None:
    deadline = time.monotonic() + 120
    while True:
        if process.poll() is not None:
            sys.exit(f"The program stopped with exit code {process.returncode}.")
        try:
            for base in (HD, WP):
                call(f"{base}/api/auth/status")
            return
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(1)


def check(data_dir: str) -> None:
    call(f"{HD}/api/auth/setup", {"password": "smoke-test"})
    for base in (HD, WP):
        assert "/app.js" in call(f"{base}/"), f"{base} does not show the app"
        assert "hdFetch" in call(f"{base}/app.js")
        assert ".flex" in call(f"{base}/app.css")
        assert '"version": ""' not in call(f"{base}/service.js"), f"{base} does not know its version"

    call(f"{HD}/api/config", {"global_stage": "Smoke"})
    with open(os.path.join(data_dir, "config.json"), encoding="utf-8") as f:
        assert json.load(f)["global_stage"] == "Smoke"

    found = {p["storage_type"] for p in json.loads(call(f"{HD}/api/storage-plugins")) if p["enabled"]}
    assert found == STORAGE_PLUGINS, f"Storage plugins: {found}"
    # These settings are not real, so each test fails, but only after loading its library.
    config = {
        "server": "127.0.0.1:9", "server_url": "http://127.0.0.1:9", "endpoint": "http://127.0.0.1:9", "bucket": "b",
        "region": "r", "access_key": "a", "secret_key": "s", "share": "s", "username": "u", "password": "p",
        "tenant_id": "t", "client_id": "c", "client_secret": "s", "auth_mode": "sharepoint_app",
        "site_url": "https://127.0.0.1:9/",
    }
    for name in sorted(found - {"nfs"}):
        message = json.loads(call(f"{HD}/api/storage-plugins/{name}/test", {"config": config}))["message"]
        assert "No module" not in message and "not installed" not in message, f"{name}: {message}"
        print(f"  {name}: {message[:100]}")

    plugins = {p["name"] for p in json.loads(call(f"{HD}/api/plugins"))}
    assert "excel_schedule_uploader" in plugins, f"Schedule plugins: {plugins}"
    call(f"{HD}/api/plugins/run/excel_schedule_uploader", {"file_path": SCHEDULE})
    keys = {p["name"] for p in json.loads(call(f"{WP}/api/wp/plugins/keys"))}
    assert keys == {"custom", "youtube"}, f"Key plugins: {keys}"
    message = json.loads(call(f"{WP}/api/wp/plugins/keys/fetch/youtube", {}))["error"]
    assert "not installed" not in message and "not configured" not in message, f"youtube: {message}"
    print(f"  youtube: {message[:100]}")


def main() -> None:
    program = os.path.abspath(sys.argv[1])
    windows = sys.platform == "win32"
    # Start it from an empty folder: it must not depend on the source code.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        data_dir = os.path.join(folder, "data")
        process = subprocess.Popen(
            [program],
            cwd=folder,
            env={**os.environ, "HYPERDECK_DATA_DIR": data_dir, "HYPERDECK_HOST": "127.0.0.1", **YOUTUBE},
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if windows else 0,
        )
        try:
            wait_until_ready(process)
            check(data_dir)
            process.send_signal(signal.CTRL_BREAK_EVENT if windows else signal.SIGTERM)
            assert process.wait(timeout=20) == 0, f"Exit code {process.returncode}"
        finally:
            if process.poll() is None:
                process.kill()
    print("The download works.")


if __name__ == "__main__":
    main()
