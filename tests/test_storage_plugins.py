import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.backend.plugins.storage import nfs as nfs_plugin
from app.backend.storage_plugin_manager import (
    StorageTransferQueue,
    discover_storage_plugins,
    read_storage_plugin_manifest,
)


class TestDiscoverStoragePlugins:
    def test_finds_smb_plugin(self):
        plugins = discover_storage_plugins()
        types = [p["storage_type"] for p in plugins]
        assert "smb" in types

    def test_finds_nfs_plugin(self):
        plugins = discover_storage_plugins()
        types = [p["storage_type"] for p in plugins]
        assert "nfs" in types

    def test_finds_s3_plugin(self):
        plugins = discover_storage_plugins()
        types = [p["storage_type"] for p in plugins]
        assert "s3" in types

    def test_finds_sharepoint_plugin(self):
        plugins = discover_storage_plugins()
        types = [p["storage_type"] for p in plugins]
        assert "sharepoint" in types

    def test_finds_nextcloud_plugin(self):
        plugins = discover_storage_plugins()
        types = [p["storage_type"] for p in plugins]
        assert "nextcloud" in types


class TestReadStoragePluginManifest:
    def test_smb_manifest(self):
        manifest = read_storage_plugin_manifest("smb")
        assert manifest is not None
        assert manifest["storage_type"] == "smb"
        assert manifest["label"] == "SMB / CIFS Share"
        assert manifest["enabled"] is True
        assert len(manifest["config_fields"]) == 7

    def test_nfs_manifest(self):
        manifest = read_storage_plugin_manifest("nfs")
        assert manifest is not None
        assert manifest["storage_type"] == "nfs"
        assert manifest["label"] == "NFS Share"
        assert manifest["enabled"] is True
        assert len(manifest["config_fields"]) == 5

    def test_s3_manifest(self):
        manifest = read_storage_plugin_manifest("s3")
        assert manifest is not None
        assert manifest["storage_type"] == "s3"
        assert manifest["label"] == "Amazon S3"
        assert manifest["enabled"] is True
        assert len(manifest["config_fields"]) == 6

    def test_sharepoint_manifest(self):
        manifest = read_storage_plugin_manifest("sharepoint")
        assert manifest is not None
        assert manifest["storage_type"] == "sharepoint"
        assert manifest["label"] == "SharePoint / OneDrive"
        assert manifest["enabled"] is True
        assert len(manifest["config_fields"]) == 7

    def test_nextcloud_manifest(self):
        manifest = read_storage_plugin_manifest("nextcloud")
        assert manifest is not None
        assert manifest["storage_type"] == "nextcloud"
        assert manifest["label"] == "Nextcloud"
        assert manifest["enabled"] is True
        assert len(manifest["config_fields"]) == 4

    def test_nonexistent_plugin(self):
        manifest = read_storage_plugin_manifest("nonexistent_plugin")
        assert manifest is None

    def test_config_field_structure(self):
        manifest = read_storage_plugin_manifest("smb")
        field = manifest["config_fields"][0]
        assert "key" in field
        assert "label" in field
        assert "type" in field
        assert "required" in field


class TestStorageTransferQueue:
    def test_initial_status(self):
        queue = StorageTransferQueue("test-dest", max_concurrent=1)
        status = queue.get_status()
        assert status["pending"] == 0
        assert status["active"] == 0
        assert status["completed"] == 0
        assert status["failed"] == 0

    @pytest.fixture()
    def uploads(self, monkeypatch, tmp_path):
        """What goes wrong with the next uploads (None for nothing), and the names that were sent."""
        from app.backend import storage_plugin_manager as manager

        answers, sent = [], []
        monkeypatch.setattr(manager, "QUEUE_FILE", str(tmp_path / "queue.json"))
        monkeypatch.setattr(manager, "RETRY_SECONDS", (0, 0))
        monkeypatch.setattr(manager, "_queue_registry", {})
        monkeypatch.setattr(manager, "load_storage_destinations", lambda: [{"id": "d", "plugin_type": "smb"}])
        monkeypatch.setattr(manager, "test_storage_connection", lambda _type, _config: {"ok": True, "message": ""})

        def _send(_type, _path, name, _config):
            sent.append(name)
            if error := answers.pop(0):
                raise error

        monkeypatch.setattr(manager, "send_file_to_storage", _send)
        return manager, answers, sent

    def test_upload_is_tried_again(self, uploads, monkeypatch):
        manager, answers, sent = uploads

        async def _run():
            queue = manager.get_or_create_queue("d")
            answers[:] = [OSError("no"), None]
            queue.queue_transfer("/x/a.mov", "a.mov")
            await asyncio.gather(*queue._tasks)
            assert (queue.get_status()["completed"], queue.get_status()["failed"]) == (1, 0)

            answers[:] = [OSError("no")] * 3
            queue.queue_transfer("/x/b.mov", "b.mov")
            await asyncio.gather(*queue._tasks)
            assert queue.get_status()["failures"] == [{"file": "b.mov", "reason": "no"}]

            # What the connection test says is easier to understand.
            monkeypatch.setattr(
                manager, "test_storage_connection", lambda _type, _config: {"ok": False, "message": "No share x"}
            )
            answers[:] = [OSError("no")] * 3
            queue.retry_failed()
            await asyncio.gather(*queue._tasks)
            assert queue.get_status()["failures"] == [{"file": "b.mov", "reason": "No share x"}]

            answers[:] = [None]
            assert queue.retry_failed() == 1
            await asyncio.gather(*queue._tasks)
            assert (queue.get_status()["completed"], queue.get_status()["failed"]) == (2, 0)

        asyncio.run(_run())
        assert sent == ["a.mov"] * 2 + ["b.mov"] * 7

    def test_unfinished_uploads_continue_after_a_restart(self, uploads, tmp_path):
        manager, answers, sent = uploads
        recording = tmp_path / "a.mov"
        recording.write_bytes(b"x")

        async def _run(start):
            answers[:] = [OSError("no")] * 3
            start()
            await asyncio.gather(*manager.get_or_create_queue("d")._tasks)

        asyncio.run(_run(lambda: manager.get_or_create_queue("d").queue_transfer(str(recording), "a.mov")))
        manager._queue_registry.clear()
        asyncio.run(_run(manager.resume_unfinished_uploads))
        assert sent == ["a.mov"] * 6

    def test_max_concurrent_property(self):
        queue = StorageTransferQueue("test-dest", max_concurrent=3)
        assert queue.max_concurrent == 3
        queue.max_concurrent = 5
        assert queue.max_concurrent == 5
        queue.max_concurrent = 0
        assert queue.max_concurrent == 1


class TestNfsMount:
    def test_ensure_mounted_reports_missing_nfs_helper(self, monkeypatch):
        monkeypatch.setattr(nfs_plugin, "_is_mounted", lambda p: False)
        monkeypatch.setattr(nfs_plugin.shutil, "which", lambda name: None)

        try:
            nfs_plugin.ensure_mounted(
                {"server": "10.0.0.5", "share": "/export", "mount_point": "/mnt/foo"}
            )
            assert False, "expected RuntimeError"
        except RuntimeError as exc:
            assert "Install nfs-common" in str(exc)

    def test_ensure_mounted_invokes_mount(self, monkeypatch):
        captured = {}
        state = {"mounted": False}

        def fake_ismount(p):
            return state["mounted"]

        def fake_run(cmd, timeout=30):
            state["mounted"] = True
            captured["cmd"] = list(cmd)

            class R:
                returncode = 0
                stderr = ""
                stdout = ""

            return R()

        monkeypatch.setattr(nfs_plugin, "_run", fake_run)
        monkeypatch.setattr(nfs_plugin, "_is_mounted", fake_ismount)
        monkeypatch.setattr(nfs_plugin.shutil, "which", lambda name: "/sbin/mount.nfs")
        monkeypatch.setattr(nfs_plugin, "MOUNT_HELPER", __file__)
        assert nfs_plugin.ensure_mounted(
            {"server": "10.0.0.5", "share": "/export", "mount_point": "/mnt/foo"}
        ) is True
        assert captured["cmd"] == [__file__, "mount", "10.0.0.5", "/export", "/mnt/foo", "rw,soft,timeo=10"]

    def test_ensure_mounted_never_falls_back_to_plain_mount(self, monkeypatch):
        monkeypatch.setattr(nfs_plugin, "_run", lambda *a, **k: pytest.fail("ran a command"))
        monkeypatch.setattr(nfs_plugin, "_is_mounted", lambda p: False)
        monkeypatch.setattr(nfs_plugin.shutil, "which", lambda name: "/sbin/mount.nfs")
        monkeypatch.setattr(nfs_plugin, "MOUNT_HELPER", "/nonexistent")
        with pytest.raises(RuntimeError, match="helper is not installed"):
            nfs_plugin.ensure_mounted({"server": "10.0.0.5", "share": "/export", "mount_point": "/mnt/foo"})

    @pytest.mark.skipif(sys.platform != "linux", reason="The helper is for Linux")
    @pytest.mark.parametrize(
        "args",
        [
            ["mount", "attacker", "/x", "/etc"],
            ["mount", "attacker", "/x", "/mnt/../etc"],
            ["mount", "attacker", "/x", "/mnt/a/b"],
            ["mount", "attacker", "/x", "/mnt/.."],
            ["mount", "attacker", "/x", "/mnt/hyperdeck-usb"],
            ["mount", "-o", "/x", "/mnt/hdt_test"],
            ["mount", "attacker", "x", "/mnt/hdt_test"],
            ["mount", "attacker", "/x", "/mnt/hdt_test", "rw,suid"],
            ["mount", "attacker", "/x", "/mnt/hdt_test", "rw,\nsuid"],
            ["mount", "attacker", "/x", "/mnt/hdt_test", "*"],
            ["unmount", "/"],
            ["remount", "/mnt/hdt_test"],
            [],
        ],
    )
    def test_mount_helper_refuses_unsafe_arguments(self, args):
        helper = Path(__file__).parent.parent / "scripts" / "hyperdeck-nfs-mount"
        result = subprocess.run(["bash", str(helper), *args], capture_output=True, text=True)
        assert result.returncode == 2, result.stderr
        assert not Path("/mnt/hdt_test").exists()

    def test_ensure_mounted_raises_on_failure(self, monkeypatch):
        def fake_run(cmd, timeout=30):
            class R:
                returncode = 32
                stderr = "mount.nfs: access denied by server"
                stdout = ""

            return R()

        monkeypatch.setattr(nfs_plugin, "_run", fake_run)
        monkeypatch.setattr(nfs_plugin, "_is_mounted", lambda p: False)
        monkeypatch.setattr(nfs_plugin.shutil, "which", lambda name: "/sbin/mount.nfs")
        monkeypatch.setattr(nfs_plugin, "MOUNT_HELPER", __file__)
        try:
            nfs_plugin.ensure_mounted(
                {"server": "10.0.0.5", "share": "/export", "mount_point": "/mnt/foo"}
            )
            assert False, "expected RuntimeError"
        except RuntimeError as exc:
            assert "access denied" in str(exc)

    def test_ensure_unmounted_true_when_not_mounted(self, monkeypatch):
        monkeypatch.setattr(nfs_plugin, "_is_mounted", lambda p: False)
        assert nfs_plugin.ensure_unmounted("/mnt/foo") is True


class _Response:
    def __init__(self, status_code, data=None):
        self.status_code, self.data = status_code, data

    def json(self):
        return self.data

    def raise_for_status(self):
        assert self.status_code < 400


def test_sharepoint_uploads_large_files_in_parts(monkeypatch, tmp_path):
    import requests

    from app.backend.plugins.storage import sharepoint

    recording = tmp_path / "a.mov"
    recording.write_bytes(os.urandom(2500))
    received, answers = bytearray(), iter([503, 202, 202, 201])

    def _post(url, **_kwargs):
        assert url.endswith("/me/drive/root:/Shows/2026/My%20show.mov:/createUploadSession")
        return _Response(200, {"uploadUrl": "https://upload"})

    def _put(url, data, headers, timeout):
        assert "Authorization" not in headers
        status = next(answers)
        if status < 300:
            assert headers["Content-Range"] == f"bytes {len(received)}-{len(received) + len(data) - 1}/2500"
            received.extend(data)
        return _Response(status)

    monkeypatch.setattr(sharepoint, "_get_access_token", lambda _config: "token")
    monkeypatch.setattr(sharepoint, "_PART_SIZE", 1000)
    monkeypatch.setattr(sharepoint.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(requests, "post", _post)
    monkeypatch.setattr(requests, "put", _put)
    assert sharepoint.send_file(str(recording), "My show.mov", {"drive_path": "Shows/2026"}) is True
    assert received == recording.read_bytes()


def test_nextcloud_creates_every_folder(monkeypatch, tmp_path):
    import requests

    from app.backend.plugins.storage import nextcloud

    recording = tmp_path / "a.mov"
    recording.write_bytes(b"x")
    created, uploaded = [], []
    monkeypatch.setattr(requests, "request", lambda _method, url, **_kwargs: created.append(url) or _Response(201))
    monkeypatch.setattr(requests, "put", lambda url, **_kwargs: uploaded.append(url) or _Response(201))
    config = {"server_url": "https://cloud/", "username": "me", "password": "p", "folder": "Shows/2026"}
    assert nextcloud.send_file(str(recording), "Show #1.mov", config) is True
    root = "https://cloud/remote.php/dav/files/me/Shows"
    assert created == [root, f"{root}/2026"]
    assert uploaded == [f"{root}/2026/Show%20%231.mov"]
