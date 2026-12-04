import importlib, sys, types
from unittest.mock import Mock
import pytest

@pytest.fixture
def dispatch_module(monkeypatch):
    # Mock database module
    db = types.ModuleType("db")
    db.SessionLocal = Mock()
    db.EventLog = type("EventLog", (), {
        "id": object(),
        "event_id": object()
    })
    db.release_tx = Mock()
    monkeypatch.setitem(sys.modules, "db", db)

    # Mock Redis
    redis = types.ModuleType("redis")
    redis.Redis = type("Redis", (), {
        "from_url": staticmethod(lambda *a, **k: Mock())
    })
    monkeypatch.setitem(sys.modules, "redis", redis)

    # Mock scheduler vì dispatch_scheduler import module này
    # ngay cả khi thực hiện đường xử lý Celery.
    scheduler = types.ModuleType("scheduler")
    scheduler.run_scheduler = Mock(return_value={"success": True})
    monkeypatch.setitem(sys.modules, "scheduler", scheduler)

    sys.modules.pop("send_dispatch", None)
    module = importlib.import_module("send_dispatch")

    yield module

    sys.modules.pop("send_dispatch", None)

def test_partition_key_priority(dispatch_module):
    assert dispatch_module.partition_key("B1", {"platform_user_id": "U"}, 7) == "b:B1"
    assert dispatch_module.partition_key(None, {"platform_user_id": "U"}, 7) == "u:7:U"
    assert dispatch_module.partition_key(None, {}, 7) == "h:7"

def test_send_queue_is_deterministic(dispatch_module):
    key = "b:BOOKING-1"
    assert dispatch_module.send_queue_for(key) == dispatch_module.send_queue_for(key)
    assert dispatch_module.send_queue_for(key).startswith("send_")

def test_event_context_tracks_queued_codes(dispatch_module):
    token = dispatch_module.begin_event("log", "source")
    try:
        dispatch_module._event_ctx.get()["queued"].append("CODE")
        assert dispatch_module.queued_codes() == ["CODE"]
    finally:
        dispatch_module.end_event(token)
    assert dispatch_module.queued_codes() == []

def test_claim_fails_open_when_redis_unavailable(dispatch_module, monkeypatch):
    monkeypatch.setattr(dispatch_module, "_get_redis",
                        lambda: (_ for _ in ()).throw(RuntimeError("redis down")))
    assert dispatch_module._claim("key") is True

def test_dispatch_inline_when_celery_disabled(dispatch_module, monkeypatch):
    scheduler = types.ModuleType("scheduler")
    scheduler.run_scheduler = Mock(return_value={"success": True})
    monkeypatch.setitem(sys.modules, "scheduler", scheduler)
    monkeypatch.setattr(dispatch_module, "_celery_enabled", lambda: False)
    result = dispatch_module.dispatch_scheduler(object(), 1, "WELCOME", "B1", {}, None)
    assert result == {"success": True}
    scheduler.run_scheduler.assert_called_once()

def test_inline_code_bypasses_celery(dispatch_module, monkeypatch):
    scheduler = types.ModuleType("scheduler")
    scheduler.run_scheduler = Mock(return_value={"success": True})
    monkeypatch.setitem(sys.modules, "scheduler", scheduler)
    monkeypatch.setattr(dispatch_module, "_celery_enabled", lambda: True)
    monkeypatch.setattr(dispatch_module, "INLINE_CODES", {"BKG_PROCESSING_NOTIFY"})
    result = dispatch_module.dispatch_scheduler(
        object(), 1, "BKG_PROCESSING_NOTIFY", "B1", {}, None)
    assert result == {"success": True}
    scheduler.run_scheduler.assert_called_once()

def install_task(monkeypatch, task):
    tasks = types.ModuleType("auto_scheduler.tasks")
    tasks.run_scheduler_task = task
    package = types.ModuleType("auto_scheduler")
    package.__path__ = []
    monkeypatch.setitem(sys.modules, "auto_scheduler", package)
    monkeypatch.setitem(sys.modules, "auto_scheduler.tasks", tasks)

def test_dispatch_enqueues_celery(dispatch_module, monkeypatch):
    dispatch_module.release_tx = Mock()
    monkeypatch.setattr(dispatch_module, "_celery_enabled", lambda: True)
    monkeypatch.setattr(dispatch_module, "_claim", lambda key: True)
    monkeypatch.setattr(dispatch_module, "_cancel_near_due_scheduled_jobs", lambda *a: 0)
    task = Mock()
    install_task(monkeypatch, task)
    token = dispatch_module.begin_event("log-id", "source-id")
    try:
        result = dispatch_module.dispatch_scheduler(
            object(), 3, "SALE_SPA", "BOOK-1", {"x": 1}, ["image"])
        assert result["success"] and result["queued"]
        task.apply_async.assert_called_once()
        assert dispatch_module.queued_codes() == ["SALE_SPA"]
    finally:
        dispatch_module.end_event(token)

def test_duplicate_event_is_not_enqueued(dispatch_module, monkeypatch):
    monkeypatch.setattr(dispatch_module, "_celery_enabled", lambda: True)
    monkeypatch.setattr(dispatch_module, "_claim", lambda key: False)
    task = Mock()
    install_task(monkeypatch, task)
    token = dispatch_module.begin_event("log", "source")
    try:
        result = dispatch_module.dispatch_scheduler(
            object(), 1, "SALE_SPA", "B1", {}, None)
        assert result["duplicate"] is True
        task.apply_async.assert_not_called()
    finally:
        dispatch_module.end_event(token)

def test_celery_failure_falls_back_to_inline(dispatch_module, monkeypatch):
    scheduler = types.ModuleType("scheduler")
    scheduler.run_scheduler = Mock(return_value={"inline": True})
    monkeypatch.setitem(sys.modules, "scheduler", scheduler)
    dispatch_module.release_tx = Mock()
    monkeypatch.setattr(dispatch_module, "_celery_enabled", lambda: True)
    monkeypatch.setattr(dispatch_module, "_claim", lambda key: True)
    monkeypatch.setattr(dispatch_module, "_unclaim", Mock())
    monkeypatch.setattr(dispatch_module, "_cancel_near_due_scheduled_jobs", lambda *a: 0)
    task = Mock()
    task.apply_async.side_effect = RuntimeError("broker down")
    install_task(monkeypatch, task)
    result = dispatch_module.dispatch_scheduler(
        object(), 1, "SALE_SPA", "B1", {}, None)
    assert result == {"inline": True}
    scheduler.run_scheduler.assert_called_once()
    dispatch_module._unclaim.assert_called_once()


# --- checkout image ---------------------------------------------------------
@pytest.fixture
def checkout(dispatch_module, monkeypatch):
    image = types.ModuleType("temp_checkout_image")
    image.send_temp_checkout_image = Mock(return_value=None)
    monkeypatch.setitem(sys.modules, "temp_checkout_image", image)
    install_task(monkeypatch, Mock())
    task = Mock()
    sys.modules["auto_scheduler.tasks"].run_checkout_image_task = task
    monkeypatch.setattr(dispatch_module, "_celery_enabled", lambda: True)
    monkeypatch.setattr(dispatch_module, "_claim", Mock(return_value=True))
    monkeypatch.setattr(dispatch_module, "_unclaim", Mock())
    token = dispatch_module.begin_event("log", "source")
    yield types.SimpleNamespace(
        send=lambda: dispatch_module.dispatch_checkout_image(object(), 1, "B1", {}),
        inline=image.send_temp_checkout_image,
        task=task.apply_async,
    )
    dispatch_module.end_event(token)

@pytest.mark.parametrize("error", [None, "no image"])
def test_checkout_image_inline(dispatch_module, checkout, monkeypatch, error):
    monkeypatch.setattr(dispatch_module, "_celery_enabled", lambda: False)
    checkout.inline.return_value = error
    assert checkout.send() == {"success": not error, "description": error}
    checkout.task.assert_not_called()

def test_checkout_image_uses_the_queue_of_its_booking(dispatch_module, checkout):
    assert checkout.send() == {"success": True, "queued": True}
    assert checkout.task.call_args.kwargs["queue"] == dispatch_module.send_queue_for("b:B1")
    assert checkout.task.call_args.kwargs["kwargs"] == {"event_id": "log"}
    assert dispatch_module.queued_codes() == ["CHECKOUT_IMAGE"]
    dispatch_module.release_tx.assert_called_once()

def test_checkout_image_duplicate(dispatch_module, checkout):
    dispatch_module._claim.return_value = False
    assert checkout.send()["duplicate"] is True
    checkout.task.assert_not_called()

def test_checkout_image_falls_back_inline(dispatch_module, checkout):
    checkout.task.side_effect = RuntimeError("broker down")
    assert checkout.send()["success"] is True
    checkout.inline.assert_called_once()
    dispatch_module._unclaim.assert_called_once_with("send:q:source:CHECKOUT_IMAGE:B1")

# --- append_event_result / log_to_current_event -----------------------------
EVENT_ID = "11111111-1111-1111-1111-111111111111"

@pytest.fixture
def event_row(dispatch_module):
    row = types.SimpleNamespace(console_log=None, status="processing", error=None)
    row.db = dispatch_module.SessionLocal.return_value
    locked = row.db.query.return_value.filter.return_value.with_for_update.return_value
    locked.first.return_value = row
    row.first = locked.first
    return row

def test_append_event_result_appends_lines(dispatch_module, event_row):
    assert dispatch_module.append_event_result(EVENT_ID, "one") is True
    assert dispatch_module.append_event_result(EVENT_ID, "two") is True
    first, second = event_row.console_log.split("\n")
    assert first.endswith("] one") and second.endswith("] two")
    assert event_row.status == "processing"
    assert event_row.db.commit.call_count == event_row.db.close.call_count == 2

@pytest.mark.parametrize("before, expected", [
    ("processed", "partial_success"), ("failed", "failed"), ("retrying", "retrying"),
])
def test_append_event_result_partial_status(dispatch_module, event_row, before, expected):
    event_row.status = before
    dispatch_module.append_event_result(EVENT_ID, "x", error="e", mark_partial=True)
    assert event_row.status == expected

@pytest.mark.parametrize("before, expected", [
    (None, "new"), ("", "new"), ("success", "new"), ("old", "old; new"),
])
def test_append_event_result_merges_errors(dispatch_module, event_row, before, expected):
    event_row.error = before
    dispatch_module.append_event_result(EVENT_ID, "x", error="new", mark_partial=True)
    assert event_row.error == expected

def test_append_event_result_without_event(dispatch_module, event_row):
    assert dispatch_module.append_event_result(None, "x") is False
    dispatch_module.SessionLocal.assert_not_called()

def test_append_event_result_invalid_id_rolls_back(dispatch_module, event_row):
    assert dispatch_module.append_event_result("not-a-uuid", "x") is False
    event_row.db.rollback.assert_called_once()
    event_row.db.close.assert_called_once()

def test_append_event_result_unknown_event(dispatch_module, event_row):
    event_row.first.return_value = None
    assert dispatch_module.append_event_result(EVENT_ID, "x") is False
    event_row.db.commit.assert_not_called()

def test_log_to_current_event(dispatch_module, monkeypatch):
    append = Mock(return_value=True)
    monkeypatch.setattr(dispatch_module, "append_event_result", append)
    assert dispatch_module.log_to_current_event("x") is False
    token = dispatch_module.begin_event("log")
    try:
        assert dispatch_module.log_to_current_event("x") is True
        append.side_effect = RuntimeError("boom")
        assert dispatch_module.log_to_current_event("x") is False
    finally:
        dispatch_module.end_event(token)

# --- redis claim / near-due jobs / countdown --------------------------------
@pytest.mark.parametrize("reply, claimed", [(True, True), (None, False)])
def test_claim_is_atomic_and_expires(dispatch_module, monkeypatch, reply, claimed):
    client = Mock()
    client.set.return_value = reply
    monkeypatch.setattr(dispatch_module, "_get_redis", lambda: client)
    assert dispatch_module._claim("key") is claimed
    client.set.assert_called_once_with("key", "1", nx=True, ex=86400)

def test_unclaim(dispatch_module, monkeypatch):
    client = Mock()
    monkeypatch.setattr(dispatch_module, "_get_redis", lambda: client)
    dispatch_module._unclaim(None)
    client.delete.assert_not_called()
    dispatch_module._unclaim("key")
    client.delete.assert_called_once_with("key")
    client.delete.side_effect = RuntimeError("redis down")
    dispatch_module._unclaim("key")

@pytest.mark.parametrize("rowcount, expected", [(2, 2), (0, 0), (None, 0)])
def test_cancel_near_due_jobs(dispatch_module, rowcount, expected):
    db = Mock()
    db.execute.return_value.rowcount = rowcount
    assert dispatch_module._cancel_near_due_scheduled_jobs(db, 1, "CODE", "B1") == expected
    params = db.execute.call_args.args[1]
    assert (params["hid"], params["code"], params["ref"]) == (1, "CODE", "B1")
    db.commit.assert_called_once()

def test_cancel_near_due_jobs_needs_booking(dispatch_module):
    db = Mock()
    assert dispatch_module._cancel_near_due_scheduled_jobs(db, 1, "CODE", None) == 0
    db.execute.assert_not_called()

def test_cancel_near_due_jobs_error_does_not_block_sending(dispatch_module):
    db = Mock()
    db.execute.side_effect = RuntimeError("lock timeout")
    assert dispatch_module._cancel_near_due_scheduled_jobs(db, 1, "CODE", "B1") == 0
    db.rollback.assert_called_once()

def test_countdown_uses_celery_even_when_disabled(dispatch_module, monkeypatch):
    monkeypatch.setattr(dispatch_module, "_celery_enabled", lambda: False)
    monkeypatch.setattr(dispatch_module, "_cancel_near_due_scheduled_jobs", lambda *a: 0)
    task = Mock()
    install_task(monkeypatch, task)
    result = dispatch_module.dispatch_scheduler(object(), 1, "SALE_SPA", "B1", {}, countdown=30)
    assert result["queued"] is True
    assert task.apply_async.call_args.kwargs["countdown"] == 30

@pytest.mark.parametrize("value, enabled", [
    ("true", True), ("TRUE", True), ("false", False), ("1", False),
])
def test_celery_switch(dispatch_module, monkeypatch, value, enabled):
    monkeypatch.setenv("SEND_VIA_CELERY", value)
    assert dispatch_module._celery_enabled() is enabled
