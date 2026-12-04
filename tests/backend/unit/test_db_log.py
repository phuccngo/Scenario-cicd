import logging
import queue
import sys
from datetime import datetime
from unittest.mock import MagicMock, Mock

import pytest


@pytest.fixture
def log(load_app_module, monkeypatch):
    module = load_app_module("db_log")
    monkeypatch.setattr(module, "_ensure_writer", Mock())  # no background thread
    return module


@pytest.fixture
def broken_db(log, monkeypatch):
    db = MagicMock()
    db.commit.side_effect = RuntimeError("db down")
    monkeypatch.setattr(log, "SessionLocal", lambda: db)
    return db


def queued(log):
    rows = []
    while not log._queue.empty():
        rows.append(log._queue.get_nowait())
    return rows


def record(level=logging.WARNING, message="hello %s", args=("An",), exc_info=None):
    return logging.LogRecord("app", level, "file.py", 10, message, args, exc_info)


# --- helpers ---------------------------------------------------------------
def test_clip(log, monkeypatch):
    monkeypatch.setattr(log, "_MAX_TEXT", 5)
    assert log._clip(None) is None
    assert log._clip("12345") == "12345"
    assert log._clip(42) == "42"
    clipped = log._clip("1234567")
    assert clipped.startswith("12345\n") and "7" in clipped and "67" not in clipped


def test_json_safe(log):
    assert log._json_safe(None) is None
    assert log._json_safe({"a": "é"}) == {"a": "é"}
    assert log._json_safe({"t": datetime(2026, 1, 1)}) == {"t": "2026-01-01 00:00:00"}
    circular = {}
    circular["self"] = circular
    assert set(log._json_safe(circular)) == {"_raw"}


@pytest.mark.parametrize(("value", "expected"), [
    (5, 5), ("5", 5), (None, None), ("abc", None), ([], None),
])
def test_build_row_hotel_id(log, value, expected):
    assert log._build_row("t", "s", value, None, None, None, "src")["hotel_id"] == expected


# --- synchronous write -----------------------------------------------------
@pytest.fixture
def string_ids(log, monkeypatch):
    # SQLite has no UUID type
    monkeypatch.setattr(log.uuid, "uuid4", lambda: "event-uuid")


def test_log_system_event_writes_row(log, session, fake_db, string_ids):
    row_id = log.log_system_event("started", "ok", hotel_id="3", payload={"a": 1}, error="e")
    row = session.get(fake_db.EventLog, row_id)
    assert (row.event_type, row.status, row.hotel_id) == ("started", "ok", 3)
    assert (row.payload, row.error, row.source) == ({"a": 1}, "e", "stream_watchdog")


def test_log_system_event_fits_column_sizes(log, session, fake_db, string_ids):
    row_id = log.log_system_event("t" * 200, "s" * 200, source="x" * 200)
    row = session.get(fake_db.EventLog, row_id)
    assert (len(row.event_type), len(row.status), len(row.source)) == (100, 20, 50)


def test_log_system_event_never_raises(log, broken_db):
    assert log.log_system_event("t", "s") is None
    broken_db.rollback.assert_called_once()
    broken_db.close.assert_called_once()


def test_write_row_reports_original_error_when_cleanup_fails(log, broken_db):
    broken_db.rollback.side_effect = broken_db.close.side_effect = OSError("gone")
    with pytest.raises(RuntimeError, match="db down"):
        log._write_row(log._build_row("t", "s", None, None, None, None, "src"))


# --- asynchronous write ----------------------------------------------------
def test_async_only_enqueues(log, broken_db):
    log.log_system_event_async("t", "s", hotel_id=1)
    [row] = queued(log)
    assert (row["event_type"], row["hotel_id"]) == ("t", 1)
    log._ensure_writer.assert_called_once()
    broken_db.add.assert_not_called()


def test_full_queue_drops_row(log, monkeypatch):
    monkeypatch.setattr(log, "_queue", queue.Queue(maxsize=1))
    assert log._enqueue({"event_type": "a"}) is True
    assert log._enqueue({"event_type": "b"}) is False
    assert [r["event_type"] for r in queued(log)] == ["a"]


def test_async_never_raises(log, monkeypatch):
    monkeypatch.setattr(log, "_enqueue", Mock(side_effect=RuntimeError("boom")))
    log.log_system_event_async("t", "s")


def test_writer_drains_queue_and_survives_errors(log, monkeypatch):
    write = Mock(side_effect=[RuntimeError("db down"), 1])
    monkeypatch.setattr(log, "_write_row", write)
    log._enqueue({"event_type": "a"})
    log._enqueue({"event_type": "b"})
    log._stop.set()  # finish once the queue is empty
    log._writer_loop()
    assert [c.args[0]["event_type"] for c in write.call_args_list] == ["a", "b"]
    assert log._queue.unfinished_tasks == 0


@pytest.mark.parametrize(("debug", "printed"), [(True, "[db_log] msg\n"), (False, "")])
def test_internal_errors_are_silent_by_default(log, monkeypatch, capsys, debug, printed):
    monkeypatch.setattr(log, "_DEBUG_STDERR", debug)
    log._stderr("msg")
    assert capsys.readouterr().err == printed


# --- logging handler -------------------------------------------------------
def test_handler_row(log):
    log.DBLogHandler().emit(record())
    [row] = queued(log)
    assert (row["event_type"], row["status"], row["source"]) == ("app.log.warning", "warning", "app_log")
    assert row["error"] == "hello An"
    assert row["payload"]["logger"] == "app" and row["payload"]["line"] == 10
    assert row["console_log"] is None


def test_handler_includes_traceback(log):
    try:
        raise ValueError("boom")
    except ValueError:
        log.DBLogHandler().emit(record(logging.ERROR, exc_info=sys.exc_info()))
    [row] = queued(log)
    assert "ValueError: boom" in row["console_log"]


def test_handler_swallows_bad_format(log):
    log.DBLogHandler().emit(record(message="%d", args=("text",)))
    assert queued(log) == []


def test_handler_ignores_records_from_writer_thread(log):
    log._in_writer.active = True
    log.DBLogHandler().emit(record())
    assert queued(log) == []


def test_handler_rate_limit_resets_each_minute(log, monkeypatch):
    monkeypatch.setattr(log, "_MAX_APP_PER_MIN", 2)
    clock = Mock(return_value=1000.0)
    monkeypatch.setattr(log.time, "time", clock)
    handler = log.DBLogHandler()
    assert [handler._allow() for _ in range(3)] == [True, True, False]
    clock.return_value = 1059.9
    assert handler._allow() is False
    clock.return_value = 1060.0
    assert handler._allow() is True


# --- setup_logging ---------------------------------------------------------
@pytest.fixture
def root(log, monkeypatch):
    fake_root = logging.Logger("root")
    fake_root.addHandler(logging.StreamHandler())
    monkeypatch.setattr(log.logging, "getLogger", lambda *a: fake_root)
    return fake_root


@pytest.mark.parametrize(("env", "level"), [
    ("ERROR", logging.ERROR), ("info", logging.INFO), ("nonsense", logging.WARNING),
])
def test_setup_logging_replaces_handlers(log, root, monkeypatch, env, level):
    monkeypatch.setenv("LOG_DB_LEVEL", env)
    log.setup_logging()
    [handler] = root.handlers
    assert isinstance(handler, log.DBLogHandler)
    assert handler.level == root.level == level


def test_setup_logging_is_idempotent(log, root):
    log.setup_logging()
    first = list(root.handlers)
    log.setup_logging()
    assert len(root.handlers) == 1
    assert root.handlers == first
