import json
import multiprocessing

import pytest
from fastapi.testclient import TestClient

from app.backend.config_store import ConfigUnreadableError, read_config, update_config


@pytest.fixture()
def services(tmp_path, monkeypatch):
    """Both services on one config file, as in production."""
    import app.backend.server as hd
    import app.backend.wp_server as wp

    path = tmp_path / "config.json"
    monkeypatch.setattr(hd, "CONFIG_FILE", str(path))
    monkeypatch.setattr(wp, "CONFIG_FILE", str(path))
    # Without "with", so the background monitors do not start.
    return TestClient(hd.app), TestClient(wp.app), path


def _increment(path, times):
    for _ in range(times):
        update_config(path, lambda c: c.update(count=c.get("count", 0) + 1))


def test_updates_from_two_processes_are_not_lost(tmp_path):
    path = str(tmp_path / "config.json")
    ctx = multiprocessing.get_context("spawn")
    workers = [ctx.Process(target=_increment, args=(path, 50)) for _ in range(2)]
    for w in workers:
        w.start()
    for w in workers:
        w.join(30)
    assert read_config(path)["count"] == 100


def test_unreadable_config_is_not_overwritten(tmp_path):
    path = tmp_path / "config.json"
    path.write_text("{broken")
    with pytest.raises(ConfigUnreadableError):
        update_config(str(path), lambda c: c.update(a=1))
    assert path.read_text() == "{broken"


def test_unreadable_config_gives_clear_error(services):
    hd, wp, path = services
    path.write_text("{broken")
    assert hd.post("/api/config", json={"global_stage": "X"}).status_code == 500
    res = wp.post("/api/wp/presenters", json={"name": "A", "host": "10.0.0.5"})
    assert res.status_code == 500
    assert "not changed" in res.json()["detail"]
    assert path.read_text() == "{broken"


def test_hyperdeck_save_keeps_web_presenters(services):
    hd, wp, _ = services
    hd.get("/api/config")
    wp.post("/api/wp/presenters", json={"name": "WP1", "host": "10.0.0.5", "role": "primary"})
    hd.post("/api/config", json={"global_stage": "Main"})
    assert wp.get("/api/wp/config").json()["webpresenters"] == {"WP1": "10.0.0.5"}
    assert hd.get("/api/config").json()["wp_presenter_roles"] == {"WP1": "primary"}


def test_settings_groups_accumulate_and_delete(services):
    hd, _, _ = services
    for name in ("G1", "G2"):
        payload = {"name": name, "targets": ["10.0.0.1"], "settings": {"take": "1"}}
        assert hd.post("/api/control/settings-groups", json=payload).status_code == 200
    assert set(hd.get("/api/control/settings-groups").json()["groups"]) == {"G1", "G2"}
    assert hd.delete("/api/control/settings-groups/G1").status_code == 200
    assert hd.delete("/api/control/settings-groups/G1").status_code == 404
    assert set(hd.get("/api/control/settings-groups").json()["groups"]) == {"G2"}


def test_deleted_storage_destination_stays_deleted(services):
    hd, _, path = services
    hd.post("/api/storage-destinations", json={"id": "s1", "plugin_type": "s3", "config": {"secret_key": "x"}})
    hd.delete("/api/storage-destinations/s1")
    hd.post("/api/config", json={"global_stage": "B"})
    assert json.loads(path.read_text())["storage_destinations"] == []


def test_saving_global_slate_keeps_per_deck_slate(services):
    hd, _, _ = services
    hd.post("/api/config", json={"slate_metadata": {"per_deck": {"D": {"camera": "A"}}}})
    hd.post("/api/config", json={"slate_metadata": {"global": {"director": "X"}}})
    slate = hd.get("/api/config").json()["slate_metadata"]
    assert slate["per_deck"] == {"D": {"camera": "A"}}
    assert slate["global"] == {"director": "X"}
