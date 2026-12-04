from datetime import datetime, timedelta
from unittest.mock import MagicMock, Mock

import pytest

NOW = datetime(2026, 1, 1, 10, 0)


@pytest.fixture
def dispatcher(load_app_module, freeze_time, monkeypatch):
    module = load_app_module("auto_scheduler.dispatcher")
    freeze_time(module, NOW)
    monkeypatch.setattr(module, "RETRY_BACKOFF_MINUTES", 5)
    monkeypatch.setattr(module, "RETRY_WINDOW_MINUTES", 30)
    monkeypatch.setattr(module, "MAX_RETRY_ATTEMPTS", 6)
    return module


@pytest.fixture
def add_job(fake_db, session):
    def add(status="PENDING", due=0, updated=60, retries=0, ref="B1"):
        """due / updated: minutes before NOW."""
        job = fake_db.MessageQueue(
            status=status, booking_ref=ref, retry_count=retries,
            scheduled_at=NOW - timedelta(minutes=due), updated_at=NOW - timedelta(minutes=updated))
        session.add(job)
        session.commit()
        return job
    return add


def status_of(session, job):
    session.expire_all()
    return job.status


# --- dispatch_due_jobs -----------------------------------------------------
@pytest.mark.parametrize(("job", "picked"), [
    ({"due": 0}, True),
    ({"due": -1}, False),  # not due yet
    ({"due": 30}, True),
    ({"due": 31}, False),  # outside the retry window
    ({"status": "FAILED", "due": 10, "updated": 5}, True),
    ({"status": "FAILED", "due": 10, "updated": 4}, False),  # still backing off
    ({"status": "FAILED", "due": 10, "retries": 5}, True),
    ({"status": "FAILED", "due": 31}, False),
    ({"status": "FAILED_PERMANENT", "due": 1}, False),
    ({"status": "SENT", "due": 1}, False),
    ({"status": "PROCESSING", "due": 1}, False),
    ({"status": "CANCELLED", "due": 1}, False),
])
def test_job_selection(dispatcher, session, add_job, job, picked):
    row = add_job(**job)
    before = row.status
    assert dispatcher.dispatch_due_jobs() == ([row.id] if picked else [])
    assert status_of(session, row) == ("PROCESSING" if picked else before)
    if picked:
        assert row.updated_at == NOW


@pytest.mark.parametrize("retries", [6, 7])
def test_exhausted_job_becomes_permanent_failure(dispatcher, session, add_job, retries):
    job = add_job("FAILED", due=10, retries=retries)
    assert dispatcher.dispatch_due_jobs() == []
    assert status_of(session, job) == "FAILED_PERMANENT"


def test_retry_limit_only_applies_to_failed_jobs(dispatcher, session, add_job):
    job = add_job("PENDING", retries=10)
    assert dispatcher.dispatch_due_jobs() == [job.id]


def test_jobs_are_returned_oldest_first(dispatcher, add_job):
    late, early = add_job(due=1), add_job(due=20)
    assert dispatcher.dispatch_due_jobs() == [early.id, late.id]


def test_jobs_of_cancelled_booking_are_cancelled(dispatcher, session, add_job, fake_db):
    session.add_all([fake_db.Booking(booking_reference="B1", status="CANCELLED"),
                     fake_db.Booking(booking_reference="B2", status="INSTAY")])
    session.commit()
    dead, alive = add_job(ref="B1"), add_job(ref="B2")
    assert dispatcher.dispatch_due_jobs() == [alive.id]
    assert status_of(session, dead) == "CANCELLED"
    assert dead.updated_at == NOW


@pytest.mark.parametrize("rollback_error", [None, RuntimeError("gone")])
def test_dispatch_error_rolls_back_and_closes(dispatcher, monkeypatch, rollback_error):
    db = MagicMock()
    db.query.side_effect = RuntimeError("db down")
    db.rollback.side_effect = rollback_error
    monkeypatch.setattr(dispatcher, "SessionLocal", lambda: db)
    assert dispatcher.dispatch_due_jobs() == []
    db.rollback.assert_called_once()
    db.commit.assert_not_called()
    db.close.assert_called_once()


# --- reset_stuck_processing_jobs -------------------------------------------
@pytest.mark.parametrize(("status", "age", "reset"), [
    ("PROCESSING", 10, True), ("PROCESSING", 9, False), ("PENDING", 60, False), ("SENT", 60, False),
])
def test_reset_stuck_selection(dispatcher, session, add_job, status, age, reset):
    job = add_job(status, updated=age, retries=2)
    assert dispatcher.reset_stuck_processing_jobs(10) == ([job.id] if reset else [])
    assert status_of(session, job) == ("FAILED" if reset else status)
    assert job.retry_count == (3 if reset else 2)
    assert bool(job.last_error) is reset


def test_reset_stuck_handles_null_retry_count(dispatcher, session, add_job):
    job = add_job("PROCESSING", retries=0)
    job.retry_count = None
    session.commit()
    dispatcher.reset_stuck_processing_jobs()
    session.expire_all()
    assert job.retry_count == 1


def test_reset_stuck_error(dispatcher, monkeypatch):
    db = MagicMock()
    db.query.side_effect = RuntimeError("db down")
    monkeypatch.setattr(dispatcher, "SessionLocal", lambda: db)
    assert dispatcher.reset_stuck_processing_jobs() == []
    db.rollback.assert_called_once()
    db.close.assert_called_once()


# --- simulated clock -------------------------------------------------------
@pytest.fixture
def anchors(dispatcher, monkeypatch):
    def install(values):
        redis = Mock()
        redis.hgetall.return_value = values
        monkeypatch.setattr(dispatcher, "_get_redis_client", lambda: redis)
        return redis
    return install


def anchor(**overrides):
    return {"real_start": (NOW - timedelta(hours=1)).isoformat(),
            "sim_start": "2026-06-01T00:00:00", "factor": "24", **overrides}


def test_simulated_now_scales_elapsed_time(dispatcher, anchors):
    redis = anchors(anchor())
    assert dispatcher.get_simulated_now(3) == datetime(2026, 6, 2)
    redis.hgetall.assert_called_once_with("simulation:anchors:3")


def test_simulated_now_bad_factor_means_real_speed(dispatcher, anchors):
    anchors(anchor(factor="fast"))
    assert dispatcher.get_simulated_now(3) == datetime(2026, 6, 1, 1, 0)


def test_simulated_now_without_simulation(dispatcher, anchors):
    redis = anchors(anchor())
    assert dispatcher.get_simulated_now() == NOW
    redis.hgetall.assert_not_called()


def test_simulated_now_without_anchors_or_redis(dispatcher, anchors, monkeypatch):
    anchors({})
    assert dispatcher.get_simulated_now(3) == NOW
    monkeypatch.setattr(dispatcher, "_get_redis_client", lambda: None)
    assert dispatcher.get_simulated_now(3) == NOW


def test_simulated_now_bad_anchor_falls_back_to_now(dispatcher, anchors):
    redis = anchors(anchor(real_start="bad"))
    assert dispatcher.get_simulated_now(3) == NOW
    redis.hset.assert_called_once()


@pytest.mark.xfail(strict=True, reason="APP BUG: repaired anchors are written to "
                                       "'simulation:anchors' without the simulation id")
def test_simulated_now_repairs_the_same_key(dispatcher, anchors):
    redis = anchors(anchor(real_start="bad"))
    dispatcher.get_simulated_now(3)
    assert redis.hset.call_args.args[0] == "simulation:anchors:3"


def test_redis_client_error_returns_none(dispatcher, monkeypatch):
    monkeypatch.setattr("redis.Redis.from_url", Mock(side_effect=ValueError("bad url")))
    assert dispatcher._get_redis_client() is None
