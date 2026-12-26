"""Starts the real app with an empty data folder, and opens it in a real browser."""

import os
import re
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx
import pytest
from devices import Deck, Nextcloud, WebPresenter
from playwright.sync_api import BrowserContext, Page, expect

ROOT = Path(__file__).parent.parent
PASSWORD = "e2e-password"

# The app asks its devices for news every other second, and a copy waits for the clip to be complete.
expect.set_options(timeout=20_000)


def _free_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as server:
        return server.getsockname()[1]


class App:
    """Both services, started with run_both.py as in the Docker image."""

    def __init__(self, data_dir: Path, ftp_port: int):
        self.port, self.wp_port = _free_port(), _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.wp_url = f"http://127.0.0.1:{self.wp_port}"
        self.log_file = data_dir.parent / "app.log"
        self._env = {
            **{k: v for k, v in os.environ.items() if not k.startswith(("HYPERDECK_", "HD_", "WP_", "STAGEWIRE_"))},
            "HYPERDECK_DATA_DIR": str(data_dir),
            "PYTHONPATH": str(ROOT / "e2e" / "app_site"),
            "E2E_FTP_PORT": str(ftp_port),
        }
        self._process: subprocess.Popen | None = None

    def start(self) -> None:
        command = [
            sys.executable, "run_both.py", "--no-kill-port", "--hd-host", "127.0.0.1", "--wp-host", "127.0.0.1",
            "--hd-port", str(self.port), "--wp-port", str(self.wp_port),
        ]
        with self.log_file.open("ab") as log:
            self._process = subprocess.Popen(
                command, cwd=ROOT, env=self._env, stdout=log, stderr=log, start_new_session=True
            )
        for url in (self.url, self.wp_url):
            self._wait_until_ready(url)

    def _wait_until_ready(self, url: str) -> None:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{url}/api/auth/status", trust_env=False).is_success:
                    return
            except httpx.TransportError:
                pass
            time.sleep(0.1)
        pytest.fail(f"The app did not start.\n{self.log_file.read_text()}")

    def stop(self) -> None:
        """Stop it as Docker and systemd do."""
        self._process.terminate()
        self._process.wait(20)

    def kill(self) -> None:
        """Stop it at once, as in a power cut."""
        if self._process and self._process.poll() is None:
            os.killpg(self._process.pid, signal.SIGKILL)
            self._process.wait()


@pytest.fixture(scope="session")
def ftp_port() -> int:
    return _free_port()


@pytest.fixture()
def app(tmp_path, ftp_port):
    """The app as it is just after it was installed: no password and no settings."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    app = App(data_dir, ftp_port)
    try:
        app.start()
        yield app
    finally:
        app.kill()
        # pytest shows this with a test that failed.
        print(app.log_file.read_text())


@pytest.fixture()
def api(app, context: BrowserContext):
    """Calls the app's API, to prepare what a test is not about. The browser gets the same login."""
    with httpx.Client(base_url=app.url, trust_env=False, timeout=20) as client:
        client.post("/api/auth/setup", json={"password": PASSWORD}).raise_for_status()
        context.add_cookies([{"name": c.name, "value": c.value, "url": app.url} for c in client.cookies.jar])
        yield client


@pytest.fixture()
def deck(ftp_port):
    deck = Deck("127.0.0.1", ftp_port)
    yield deck
    deck.may_send_files.set()
    deck.switch_off()


@pytest.fixture()
def second_deck(ftp_port):
    deck = Deck("127.0.0.2", ftp_port)
    yield deck
    deck.switch_off()


@pytest.fixture()
def presenter():
    presenter = WebPresenter("127.0.0.1")
    yield presenter
    presenter.switch_off()


@pytest.fixture()
def nextcloud():
    nextcloud = Nextcloud()
    yield nextcloud
    nextcloud.switch_off()


@pytest.fixture()
def folder(tmp_path) -> Path:
    """The folder that recordings are copied to."""
    folder = tmp_path / "recordings"
    folder.mkdir()
    return folder


@pytest.fixture()
def one_deck(api, deck, folder) -> Deck:
    """A deck that is already in the settings, as "Camera 1"."""
    save_settings(api, {"Camera 1": deck}, [folder])
    return deck


def save_settings(api: httpx.Client, decks: dict[str, Deck], folders: list[Path], **settings) -> None:
    api.post("/api/config", json={
        "hyperdecks": {name: {"ip": deck.host, "port": deck.port} for name, deck in decks.items()},
        "destinations": [str(folder) for folder in folders],
        **settings,
    }).raise_for_status()


@pytest.fixture(scope="session")
def browser_type_launch_args(browser_type_launch_args):
    """Use another Chromium than the one from ``playwright install``, if E2E_CHROMIUM names one."""
    path = os.environ.get("E2E_CHROMIUM")
    return {**browser_type_launch_args, **({"executable_path": path} if path else {})}


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args):
    return {**browser_context_args, "locale": "en-GB", "viewport": {"width": 1400, "height": 1000}}


@pytest.fixture(autouse=True)
def page_problems(context: BrowserContext):
    """Fail a test when the page has an error in its code, or loads something from the internet."""
    problems = []
    context.on("weberror", lambda error: problems.append(f"Error on the page: {error.error}"))
    context.on("request", lambda request: None if re.match(r"(https?://127\.0\.0\.1:|data:|blob:)", request.url)
               else problems.append(f"Request to {request.url}"))
    yield
    assert not problems


def open_app(page: Page, app: App) -> None:
    page.goto(app.url)
    # Until the settings are here, the form is empty and typing in it would be lost.
    expect(page.locator("#cfg-template")).not_to_have_value("")


def deck_card(page: Page, name: str):
    return page.locator("[data-deck-card]").filter(has=page.get_by_role("heading", name=name, exact=True))


def start_time(minutes: int = 0) -> str:
    """A time that the schedule understands, some minutes from now."""
    return datetime.fromtimestamp(time.time() + minutes * 60).strftime("%Y-%m-%d %H:%M")


def wait_for_file(path: Path, content: bytes, timeout: float = 20) -> None:
    deadline = time.monotonic() + timeout
    while not (path.is_file() and path.read_bytes() == content):
        found = sorted(str(p.relative_to(path.parent)) for p in path.parent.rglob("*"))
        assert time.monotonic() < deadline, f"{path.name} was not copied. The folder holds: {found}"
        time.sleep(0.1)
