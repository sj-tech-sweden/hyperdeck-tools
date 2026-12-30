"""Stream profiles that come from Stagewire."""

import pytest

from app.backend import core_daemon
from app.backend.stagewire_client import tidy_address
from app.backend.stream_profiles import changes_made_here, merge_plan, save_profile


def _plan(*destinations):
    return [{"device_id": "d1", "name": "Encoder", "streaming": list(destinations)}]


def _destination(**changes):
    destination = {"slot": "main", "platform": "twitch", "protocol": "rtmps", "primary_url": "rtmps://a"}
    return {**destination, "secret": "k1", **changes}


def test_new_destinations_do_not_replace_own_profiles():
    profiles = [{"name": "Encoder main", "settings": {"primary_key": "own"}}]
    merge_plan(profiles, "j1", _plan(_destination()))
    assert [p["name"] for p in profiles] == ["Encoder main", "Encoder main (2)"]
    assert profiles[0] == {"name": "Encoder main", "settings": {"primary_key": "own"}}
    settings = profiles[1]["settings"]
    assert (settings["platform"], settings["protocol"], settings["primary_url"]) == ("Twitch", "rtmp", "rtmps://a")
    assert settings["primary_key"] == settings["backup_key"] == "k1"


def test_a_change_made_here_stays_until_the_plan_changes():
    profiles = []
    merge_plan(profiles, "j1", _plan(_destination()))
    settings = {**profiles[0]["settings"], "primary_url": "rtmp://here", "primary_key": "mine", "video_mode": "1080p50"}
    save_profile(profiles, "Encoder main", settings)
    merge_plan(profiles, "j1", _plan(_destination()))
    assert profiles[0]["settings"] == settings
    assert changes_made_here(profiles, "j1") == {"d1": [{"slot": "main", "primary_url": "rtmp://here"}]}

    # Only what is new in the plan is taken over.
    merge_plan(profiles, "j1", _plan(_destination(platform="youtube")))
    assert profiles[0]["settings"] == {**settings, "platform": "YouTube"}
    merge_plan(profiles, "j1", _plan(_destination(platform="youtube", primary_url="rtmp://here", secret="k2")))
    assert profiles[0]["settings"]["primary_key"] == "k2"
    assert changes_made_here(profiles, "j1") == {}


def test_srt_has_its_own_fields():
    profiles = []
    merge_plan(profiles, "j1", _plan(_destination()))
    merge_plan(profiles, "j1", _plan(_destination(protocol="srt", primary_url="srt://a:1")))
    settings = profiles[0]["settings"]
    assert (settings["protocol"], settings["srt_primary"], settings["srt_passphrase"]) == ("srt", "srt://a:1", "k1")
    assert changes_made_here(profiles, "j1") == {}


def test_a_destination_that_leaves_the_plan_stays_as_an_own_profile():
    profiles = []
    merge_plan(profiles, "j1", _plan(_destination()))
    merge_plan(profiles, "j1", _plan())
    assert [(p["name"], "stagewire" in p) for p in profiles] == [("Encoder main", False)]


def test_another_job_replaces_the_profiles_of_the_first():
    profiles = [{"name": "Own", "settings": {}}]
    merge_plan(profiles, "j1", _plan(_destination()))
    merge_plan(profiles, "j2", _plan(_destination(secret="k2")))
    assert [p["name"] for p in profiles] == ["Own", "Encoder main"]
    assert profiles[1]["settings"]["primary_key"] == "k2"


@pytest.mark.parametrize(("typed", "address"), [
    ("stage.example.com", "https://stage.example.com"),
    (" https://Stage.example.com/jobs/3?x=1 ", "https://stage.example.com"),
    ("http://stage.example.com:8080/", "http://stage.example.com:8080"),
    ("192.168.1.5:3000", "http://192.168.1.5:3000"),
    ("stagewire:3000", "http://stagewire:3000"),
    ("stagewire.local", "http://stagewire.local"),
    ("", ""),
])  # fmt: skip
def test_the_address_can_be_typed_in_many_ways(typed, address):
    assert tidy_address(typed) == address


@pytest.mark.parametrize(("job", "template", "title", "name"), [
    ("Spring/Gala", "{job}/{planned_title}{ext}", "Opening", "Spring-Gala/Opening.mov"),
    ("", "{job}/{planned_title}{ext}", "Opening", "Opening.mov"),
    ("", "{year}_{job}_{planned_title}{ext}", "Opening", "2027_Opening.mov"),
    ("Gala", "{job}/{planned_title}{ext}", "", "Gala/20270102_0304_Cam.mov"),
    ("Gala", "{job}_{planned_title}{ext}", "", "Gala_20270102_0304_Cam.mov"),
    ("Gala", "{planned_title}{ext}", "", "20270102_0304_Cam.mov"),
])  # fmt: skip
def test_the_job_can_be_in_the_name_of_a_recording(monkeypatch, job, template, title, name):
    monkeypatch.setattr(core_daemon, "stagewire_job_title", lambda: job)
    started_at = core_daemon.datetime.datetime(2027, 1, 2, 3, 4)
    assert core_daemon.filename_template_error(template) == ""
    assert core_daemon.generate_target_filename("Cam", template, started_at=started_at, title=title) == name
