import json

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def logged_in(request, monkeypatch):
    """Treat every request as logged in, except in tests marked ``real_login``."""
    if not request.node.get_closest_marker("real_login"):
        monkeypatch.setattr("app.backend.auth.is_authenticated", lambda _request: True)
        monkeypatch.setattr("app.backend.auth.create_token", lambda *_args: "test")


@pytest.fixture(autouse=True)
def own_data_files(monkeypatch, tmp_path):
    """Keep what tests plan and copy out of the real data folder."""
    monkeypatch.setattr("app.backend.server.PLANNED_PLAYBACK_FILE", str(tmp_path / "planned_playback.json"))
    monkeypatch.setattr("app.backend.stagewire_client.STAGEWIRE_FILE", str(tmp_path / "stagewire.json"))
    monkeypatch.setattr("app.backend.core_daemon.STAGEWIRE_FILE", str(tmp_path / "stagewire.json"))
    monkeypatch.setattr("app.backend.transfer_log.TRANSFERS_FILE", str(tmp_path / "transfers.json"))


@pytest.fixture()
def tmp_data_dir(tmp_path):
    """Provide a temp directory and patch module-level file paths."""
    return tmp_path


@pytest.fixture()
def test_config():
    return {
        "destinations": ["/tmp/test_dest"],
        "filename_template": "{year}-{month}-{day}/{planned_title}_{deck_name}_Slot{slot_id}{ext}",
        "hyperdecks": {"TestDeck": "192.168.1.100"},
        "stage_mode": "global",
        "global_stage": "Main Stage",
        "deck_stages": {},
        "schedule_auto_mode": True,
        "schedule_max_drift_minutes": 45,
        "slate_metadata": {
            "global": {},
            "per_deck": {},
            "per_event": {},
        },
    }


@pytest.fixture()
def client(tmp_data_dir, test_config):
    """Create a TestClient with config/schedule paths pointed at temp dir."""
    config_path = str(tmp_data_dir / "config.json")
    schedule_path = str(tmp_data_dir / "schedule.json")

    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(test_config, f)
    with open(schedule_path, "w", encoding="utf-8") as f:
        json.dump([], f)

    import app.backend.server as srv
    orig_config = srv.CONFIG_FILE
    orig_schedule = srv.SCHEDULE_FILE
    srv.CONFIG_FILE = config_path
    srv.SCHEDULE_FILE = schedule_path

    with TestClient(srv.app) as c:
        yield c

    srv.CONFIG_FILE = orig_config
    srv.SCHEDULE_FILE = orig_schedule
