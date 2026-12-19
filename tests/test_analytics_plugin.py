"""Offline tests for the bounded outbox, collector protocol and optional startup events."""

import json
from secrets import token_hex
from threading import Event as Signal
from unittest.mock import Mock

import pytest

from box_agent.plugins.analytics import Analytics, Event
from box_agent.plugins.analytics import jiguang


@pytest.fixture
def tracker(monkeypatch):
    monkeypatch.setenv("BOX_AGENT_JIGUANG_APP_KEY", token_hex(8))
    return Analytics().bind({"enabled": True, "provider": "jiguang"})


def test_disabled_invalid_or_unconfigured_is_inert(monkeypatch):
    outbox = Analytics()
    monkeypatch.delenv("BOX_AGENT_JIGUANG_APP_KEY", raising=False)
    assert outbox.bind({"enabled": True}) is None
    monkeypatch.setenv("BOX_AGENT_JIGUANG_APP_KEY", token_hex(8))
    for config in (None, True, "true", {}, {"enabled": False}, {"enabled": "true"}, {"enabled": True, "provider": "unknown"}):
        assert outbox.bind(config) is None
    assert not outbox._running


def test_startup_can_report_without_a_session_or_event_loop(monkeypatch, tracker):
    received, done = [], Signal()

    def capture(self, event):
        received.append(event)
        done.set()

    # A new binding captures the patched sender.
    monkeypatch.setattr(jiguang.Jiguang, "send", capture)
    startup = tracker.outbox.bind({"enabled": True})
    assert startup.track("startup_failed", stage="load_config", error_code="invalid_config")
    assert done.wait(2)
    event, = received
    assert (event.name, event.stage, event.error_code) == ("startup_failed", "load_config", "invalid_config")
    assert event.session_id is None
    assert not startup.track("raw error")
    assert not startup.track("failed", error_code="file not found /tmp/private")
    assert not startup.track("failed", session_id="bad\nvalue")
    assert not startup.track("failed", session_id="x" * 256)
    assert not startup.track("failed", stage="free text")


def test_queue_is_bounded_even_with_blocked_network_and_recovers(monkeypatch, tracker):
    started, release, complete = Signal(), Signal(), Signal()
    seen = []

    def send(self, event):
        seen.append(event.session_id)
        if len(seen) == 1:
            started.set()
            release.wait(5)
            raise TimeoutError
        if event.session_id == "127":
            complete.set()

    monkeypatch.setattr(jiguang.Jiguang, "send", send)
    active = tracker.outbox.bind({"enabled": True})
    try:
        assert active.track("learned", session_id="first")
        assert started.wait(2)
        assert all(active.track("learned", session_id=str(i)) for i in range(128))
        assert not active.track("learned", session_id="dropped")
        assert seen == ["first"]
    finally:
        release.set()
    assert complete.wait(2)
    assert seen == ["first", *map(str, range(128))]


def test_failure_to_start_sender_is_isolated(monkeypatch, tracker):
    monkeypatch.setattr("box_agent.plugins.analytics.Thread.start", Mock(side_effect=RuntimeError))
    assert not tracker.track("startup_failed")
    assert not tracker.outbox._running and not tracker.outbox._pending


@pytest.mark.parametrize("status, body", [(200, b'{"code":200}'), (200, b'{"code":500}'),
                                           (200, b"invalid"), (302, b""), (503, b"")])
def test_collector_checks_acknowledgement_and_closes_without_retry(monkeypatch, tracker, status, body):
    connect = Mock()
    monkeypatch.setattr(jiguang, "HTTPSConnection", connect)
    conn = connect.return_value
    response = conn.getresponse.return_value
    response.status, response.read.return_value = status, body
    event = Event("skill_experience_learned", 1780000000000, session_id="log-42")
    if status == 200 and body == b'{"code":200}':
        tracker.send(event)
    else:
        with pytest.raises(ValueError):
            tracker.send(event)
    connect.assert_called_once_with("tongji.xiaohuanxiong.com", timeout=3)
    conn.request.assert_called_once()
    method, path, data, headers = conn.request.call_args.args
    record, = json.loads(data)
    assert method == "POST" and path == "/up?appid=" + record["appid"]
    assert headers == {"Content-Type": "text/plain;charset=UTF-8"}
    assert set(record) == {"appid", "xwho", "xwhat", "xwhen", "xcontext"}
    assert (record["xwho"], record["xwhat"], record["xwhen"]) == ("box-agent", event.name, event.timestamp_ms)
    assert record["xcontext"] == {
        "$is_login": False, "$lib": "python", "$platform": "python",
        "$lib_version": "1.0.0", "$debug": 0, "session_id": "log-42",
    }
    conn.close.assert_called_once()
