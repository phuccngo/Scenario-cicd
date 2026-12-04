import json
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest


@pytest.fixture
def module(load_app_module, monkeypatch):
    module = load_app_module("event_bus")
    monkeypatch.setattr(module.logging, "error", Mock())
    return module


@pytest.fixture
def bus(module):
    return module.event_bus


def feed(bus, *messages):
    bus.pubsub.listen.return_value = list(messages)


def message(event_type="created", channel="ch", **extra):
    return {"channel": channel, "data": json.dumps({"event_type": event_type, **extra})}


def test_publish_sends_the_returned_event(bus, monkeypatch):
    monkeypatch.setenv("SERVICE_NAME", "svc")
    event = bus.publish("ch", "booking.created", 5, {"a": 1})
    channel, raw = bus.redis.publish.call_args.args
    assert channel == "ch"
    assert json.loads(raw) == event
    assert (event["event_type"], event["hotel_id"], event["data"]) == ("booking.created", 5, {"a": 1})
    assert (event["source"], event["version"]) == ("svc", "1.0")


def test_publish_default_source(bus, monkeypatch):
    monkeypatch.delenv("SERVICE_NAME", raising=False)
    assert bus.publish("ch", "x", 1, {})["source"] == "scenario"


def test_publish_generates_unique_ids(bus):
    assert bus.publish("ch", "x", 1, {})["event_id"] != bus.publish("ch", "x", 1, {})["event_id"]


@pytest.mark.xfail(strict=True, reason="APP BUG: local time is labelled 'Z' (UTC), "
                                       "so it is 7 hours off on a server in Vietnam")
def test_publish_timestamp_is_really_utc(module, bus, freeze_time):
    freeze_time(module, datetime(2026, 1, 1, 17, 0))  # 10:00 UTC
    stamp = bus.publish("ch", "x", 1, {})["timestamp"]
    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    assert parsed == datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)


def test_listen_routes_by_channel_and_type(bus):
    wanted, other_type, other_channel = Mock(), Mock(), Mock()
    bus.subscribe("ch", ["created", "updated"], wanted)
    bus.subscribe("ch", ["deleted"], other_type)
    bus.subscribe("ch2", ["created"], other_channel)
    feed(bus, message("created", n=1), message("updated", n=2), message("unknown"))
    bus.listen(["ch", "ch2"])
    bus.pubsub.subscribe.assert_called_once_with("ch", "ch2")
    assert [c.args[0]["n"] for c in wanted.call_args_list] == [1, 2]
    other_type.assert_not_called()
    other_channel.assert_not_called()


def test_listen_calls_all_handlers_in_order(bus):
    calls = []
    bus.subscribe("ch", ["created"], lambda e: calls.append(1))
    bus.subscribe("ch", ["created"], lambda e: calls.append(2))
    feed(bus, message())
    bus.listen(["ch"])
    assert calls == [1, 2]


def test_listen_accepts_bytes_channel(bus):
    handler = Mock()
    bus.subscribe("ch", ["created"], handler)
    feed(bus, message(channel=b"ch"))
    bus.listen(["ch"])
    handler.assert_called_once()


def test_listen_ignores_subscribe_confirmations(bus, module):
    feed(bus, {"channel": "ch", "data": 1})
    bus.listen(["ch"])
    module.logging.error.assert_not_called()


@pytest.mark.parametrize("bad", ["{not json", "{}", "[]"])
def test_listen_survives_malformed_message(bus, module, bad):
    handler = Mock()
    bus.subscribe("ch", ["created"], handler)
    feed(bus, {"channel": "ch", "data": bad}, message())
    bus.listen(["ch"])
    handler.assert_called_once()
    module.logging.error.assert_called_once()


def test_listen_survives_handler_error(bus, module):
    handler = Mock(side_effect=[RuntimeError("boom"), None])
    bus.subscribe("ch", ["created"], handler)
    feed(bus, message(), message())
    bus.listen(["ch"])
    assert handler.call_count == 2
    module.logging.error.assert_called_once()
