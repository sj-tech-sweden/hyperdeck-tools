"""Transfers against a fake deck FTP server."""
import asyncio
import datetime
import ftplib
import os
import shutil

import pytest

from app.backend import core_daemon as cd


class FakeFtp:
    """Stands in for ftplib.FTP; ``clips`` is {name: content}."""

    clips: dict[str, bytes] = {}
    modified: dict[str, str] = {}
    truncate_to: int | None = None
    reports_size = True

    def __init__(self, host, timeout=None):
        pass

    def login(self):
        pass

    def voidcmd(self, cmd):
        pass

    def cwd(self, path):
        pass

    def quit(self):
        pass

    def close(self):
        pass

    def nlst(self):
        return list(self.clips)

    def size(self, name):
        if not self.reports_size:
            raise ftplib.error_perm("550 SIZE not supported")
        return len(self.clips[name])

    def sendcmd(self, cmd):
        name = cmd.removeprefix("MDTM ")
        if name not in self.modified:
            raise ftplib.error_perm("502 MDTM not supported")
        return f"213 {self.modified[name]}"

    def retrbinary(self, cmd, callback):
        callback(self.clips[cmd.removeprefix("RETR ")][: self.truncate_to])


@pytest.fixture()
def ftp(monkeypatch):
    class Ftp(FakeFtp):
        clips = {"clip.mov": b"x" * 1000}

    monkeypatch.setattr(cd.ftplib, "FTP", Ftp)
    monkeypatch.setattr(cd.time, "sleep", lambda s: None)
    return Ftp


@pytest.fixture()
def dirs(tmp_path):
    paths = [tmp_path / "a", tmp_path / "b"]
    for p in paths:
        p.mkdir()
    return [str(p) for p in paths]


def _download(destinations):
    return cd._download_and_distribute_sync("deck", "1", "clip.mov", "out.mov", destinations)


def test_copies_to_every_destination(ftp, dirs):
    result = _download(dirs)
    assert result.ok and result.completed == dirs
    assert [os.listdir(d) for d in dirs] == [["out.mov"], ["out.mov"]]


def test_failed_second_copy_is_not_reported_as_complete(ftp, dirs, monkeypatch):
    def _fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(shutil, "copy2", _fail)
    result = _download(dirs)
    assert not result.ok
    assert result.completed == [dirs[0]]
    assert result.failed == {dirs[1]: "disk full"}
    assert os.listdir(dirs[1]) == []


def test_second_copy_is_retried(ftp, dirs, monkeypatch):
    real, calls = shutil.copy2, []

    def _fail_once(*args):
        calls.append(args)
        if len(calls) == 1:
            raise OSError("temporary")
        return real(*args)

    monkeypatch.setattr(shutil, "copy2", _fail_once)
    assert _download(dirs).ok


def test_truncated_download_fails_and_leaves_no_file(ftp, dirs):
    ftp.truncate_to = 400
    result = _download(dirs)
    assert result.completed == []
    assert "400 of 1000" in result.error_summary()
    assert [os.listdir(d) for d in dirs] == [[], []]


def test_missing_first_destination_is_not_created(ftp, dirs, tmp_path):
    missing = str(tmp_path / "unplugged")
    result = _download([missing, dirs[0]])
    assert result.completed == [dirs[0]]
    assert "folder not found" in result.failed[missing]
    assert not os.path.exists(missing)


def test_full_disk_is_reported(ftp, dirs, monkeypatch):
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10, 9, 1))
    assert "not enough free space" in _download(dirs[:1]).error_summary()


def test_two_decks_cannot_claim_the_same_name(dirs):
    first = cd.reserve_filename(dirs, "Show.mov")
    second = cd.reserve_filename(dirs, "Show.mov")
    try:
        assert (first, second) == ("Show.mov", "Show_2.mov")
        assert cd.reserve_filename(dirs, "Show.mov", exact=True) is None
    finally:
        cd.release_filename(first)
        cd.release_filename(second)
    assert cd.reserve_filename(dirs, "Show.mov", exact=True) == "Show.mov"
    cd.release_filename("Show.mov")


# --- Which clip was recorded? ---


def _find(before):
    return cd._find_recorded_clip_sync("deck", "1", before)


def test_finds_new_clip_even_when_it_sorts_first(ftp):
    before = {"Zulu_0001.mov": 5}
    ftp.clips = {"Zulu_0001.mov": b"12345", "Alpha_0002.mov": b"123"}
    assert _find(before) == ("Alpha_0002.mov", True)


def test_finds_clip_that_was_already_listed_but_grew(ftp):
    before = {"Zulu.mov": 5, "Alpha.mov": 0}
    ftp.clips = {"Zulu.mov": b"12345", "Alpha.mov": b"123"}
    assert _find(before) == ("Alpha.mov", True)


def test_no_new_clip_does_not_pick_an_old_one(ftp):
    ftp.clips = {"Old.mov": b"12345"}
    assert _find({"Old.mov": 5}) == (None, True)


def test_without_a_first_listing_uses_modification_time(ftp):
    ftp.clips = {"Zulu.mov": b"1", "Alpha.mov": b"1"}
    ftp.modified = {"Zulu.mov": "20260101120000", "Alpha.mov": "20260102120000"}
    assert _find(None) == ("Alpha.mov", False)


def test_without_times_uses_clip_number(ftp):
    ftp.reports_size = False
    ftp.clips = {"Clip_9.mov": b"1", "Clip_10.mov": b"1"}
    assert _find(None) == ("Clip_10.mov", False)


# --- Recording to finished transfer ---


@pytest.fixture()
def deck_state(monkeypatch, tmp_path):
    from app.backend import transfer_log

    real_sleep = asyncio.sleep
    monkeypatch.setattr(cd.asyncio, "sleep", lambda s: real_sleep(0))
    monkeypatch.setattr(cd, "get_live_event_title", lambda: "")
    monkeypatch.setattr(transfer_log, "TRANSFERS_FILE", str(tmp_path / "transfers.json"))
    monkeypatch.setattr(cd, "_runtime_state", {})
    monkeypatch.setattr(cd, "global_deck_state_cache", {})
    monkeypatch.setattr("app.backend.storage_plugin_manager.load_storage_destinations", list)
    return cd.global_deck_state_cache


def _stop(destinations, before=None):
    asyncio.run(cd._trigger_transfer_for_stop(
        "D", "deck", "1", datetime.datetime.now(), {"destinations": destinations}, before))


def test_missing_destination_ends_with_a_visible_error(ftp, deck_state):
    _stop(["/nonexistent/drive"], {})
    assert deck_state["deck"]["is_transferring"] is False
    assert deck_state["deck"]["status"] == "Transfer Failed"
    assert "folder not found" in deck_state["deck"]["transfer_error"]


def test_unexpected_error_does_not_leave_deck_transferring(ftp, deck_state, dirs, monkeypatch):
    def _boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(cd, "_download_and_distribute_sync", _boom)
    _stop(dirs, {})
    assert deck_state["deck"]["is_transferring"] is False
    assert "boom" in deck_state["deck"]["transfer_error"]
    assert not cd._reserved_filenames


def test_partial_copy_is_shown_as_incomplete(ftp, deck_state, dirs):
    _stop([dirs[0], "/nonexistent/drive"], {})
    assert deck_state["deck"]["status"] == "Transfer Incomplete"
    assert len(os.listdir(dirs[0])) == 1


def test_polling_transfers_the_recorded_clip(ftp, deck_state, dirs, monkeypatch):
    ftp.clips = {"Zulu_0001.mov": b"old"}
    replies = iter(["record", "record", "stopped", "stopped"])

    async def _transport(host, command, port=9993, timeout=5.0):
        return f"208 transport info:\r\nstatus: {next(replies)}\r\nslot id: 1\r\n"

    monkeypatch.setattr(cd, "send_hyperdeck_command", _transport)
    config = {"hyperdecks": {"D": "deck"}, "destinations": dirs[:1]}

    async def _session():
        await cd._poll_single_deck("D", "deck", config)
        await asyncio.wait(cd._background_tasks)  # the listing taken at record start
        ftp.clips = {**ftp.clips, "Alpha_0002.mov": b"new"}
        await cd._poll_single_deck("D", "deck", config)
        await cd._poll_single_deck("D", "deck", config)
        await asyncio.wait(cd._background_tasks)
        await cd._poll_single_deck("D", "deck", config)

    asyncio.run(_session())
    [saved] = os.listdir(dirs[0])
    with open(os.path.join(dirs[0], saved), "rb") as f:
        assert f.read() == b"new"
    assert deck_state["deck"]["transfer_error"] == ""
    assert deck_state["deck"]["is_transferring"] is False
