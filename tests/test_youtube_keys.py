"""Which YouTube broadcast the stream key is taken from, with a simulated YouTube."""

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.backend.plugins.keys import youtube


def _broadcast(title, hours, stream=True):
    start = (datetime.now(timezone.utc) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    details = {"boundStreamId": f"stream-{title}"} if stream else {}
    return {"snippet": {"title": title, "scheduledStartTime": start}, "contentDetails": details}


@pytest.fixture()
def fetch(monkeypatch):
    def _fetch(active=(), upcoming=(), error=None):
        def answer(request):
            if request.url.path == "/token":
                return httpx.Response(200, json={"access_token": "token"})
            assert request.headers["Authorization"] == "Bearer token"
            if error:
                return httpx.Response(403, json={"error": {"message": error}})
            if request.url.path.endswith("/liveBroadcasts"):
                items = {"active": active, "upcoming": upcoming}[request.url.params["broadcastStatus"]]
                return httpx.Response(200, json={"items": list(items)})
            info = {"ingestionAddress": "rtmp://a", "streamName": f"key-of-{request.url.params['id']}"}
            return httpx.Response(200, json={"items": [{"cdn": {"ingestionInfo": info}}]})

        real_client = httpx.AsyncClient
        with monkeypatch.context() as patch:
            transport = httpx.MockTransport(answer)
            patch.setattr(httpx, "AsyncClient", lambda **kwargs: real_client(transport=transport, **kwargs))
            patch.setattr(youtube, "_load_credentials", lambda: dict.fromkeys(
                ("client_id", "client_secret", "refresh_token"), "x"))
            return asyncio.run(youtube.fetch_keys("event"))

    return _fetch


def test_live_broadcast_comes_first(fetch):
    result = fetch(active=[_broadcast("Live", -1)], upcoming=[_broadcast("Next", 0.1)])
    assert result["primary_key"] == "key-of-stream-Live"
    assert result["broadcast"]["is_live"] is True


def test_upcoming_broadcast_closest_to_now(fetch):
    never_started = _broadcast("Old", -24 * 14)
    without_key = _broadcast("No key", 0.1, stream=False)
    result = fetch(upcoming=[never_started, _broadcast("Next week", 24 * 7), without_key, _broadcast("Tonight", 3)])
    assert result["primary_key"] == "key-of-stream-Tonight"
    assert result["broadcast"]["title"] == "Tonight"
    assert result["broadcast"]["is_live"] is False


def test_unknown_start_time_is_the_last_choice(fetch):
    undated = {"snippet": {"title": "Undated"}, "contentDetails": {"boundStreamId": "u"}}
    assert fetch(upcoming=[undated, _broadcast("Dated", 500)])["broadcast"]["title"] == "Dated"
    assert fetch(upcoming=[undated])["primary_key"] == "key-of-u"


def test_no_broadcast_and_refused_requests_are_explained(fetch):
    assert "No live or upcoming" in fetch()["error"]
    assert "API is disabled" in fetch(error="API is disabled")["error"]
