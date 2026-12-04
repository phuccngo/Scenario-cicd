"""Shared safety net and helpers for the backend unit tests.

The application is imported from PYTHONPATH and may sit next to a real .env
file, so this file makes sure no test can read it or reach a real service.
"""
import importlib
import os
import socket
import sys
import threading
import types
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import dotenv
import pytest
import requests
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    create_engine,
)
from sqlalchemy.orm import Session, declarative_base, relationship, sessionmaker
from sqlalchemy.pool import StaticPool

# --- Runs before any application module is imported ------------------------
dotenv.load_dotenv = lambda *args, **kwargs: False

TEST_ENV = {
    "SECRET_KEY": "unit-test-secret-key",
    "PMS_API_BASE": "http://pms.invalid",
    "REDIS_URL": "redis://redis.invalid:6379",
    "REDIS_BROKER_URL": "redis://redis.invalid:6379/0",
    "GEMINI_API_KEY": "unit-test",
    "CUSTOMER_STAGE_BASE_URL": "http://stage.invalid",
    "CHATBOT_SERVICE_URL": "http://chatbot.invalid",
}
os.environ.update(TEST_ENV)
for _name in ("DATABASE_URL", "PUBLIC_API_KEY", "META_PAGE_ACCESS_TOKEN"):
    os.environ.pop(_name, None)

# Application modules re-imported for every test that uses load_app_module.
RELOADED_MODULES = (
    "db",
    "util",
    "config",
    "engine",
    "scheduler",
    "authenticate",
    "api_key_management",
    "event_bus",
    "channel_template_manager",
    "db_log",
    "booking_handlers",
    "scenario_queue",
    "send_dispatch",
    "auto_scheduler",
    "auto_scheduler.dispatcher",
    "ai_optimizer.llm_template_picker",
    "ai_optimizer.scorer.features",
)


# --- Network guard ---------------------------------------------------------
@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    """Fail the test on any network attempt, even if the app swallows the error."""
    attempts = []
    local = threading.local()
    real_connect = socket.socket.connect
    real_socketpair = socket.socketpair

    def refuse(target):
        attempts.append(target)
        raise OSError(f"Network access is blocked in unit tests: {target}")

    def connect(self, address):
        if getattr(local, "in_socketpair", False):
            return real_connect(self, address)
        return refuse(address)

    def socketpair(*args, **kwargs):
        # On Windows asyncio builds its self-pipe from a loopback connection.
        local.in_socketpair = True
        try:
            return real_socketpair(*args, **kwargs)
        finally:
            local.in_socketpair = False

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect)
    monkeypatch.setattr(socket, "socketpair", socketpair)
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, *a, **k: refuse(host))
    yield attempts
    if attempts:
        pytest.fail(f"Unmocked network access: {attempts}")


# --- Time ------------------------------------------------------------------
VN_TZ = timezone(timedelta(hours=7))


@pytest.fixture
def freeze_time(monkeypatch):
    """freeze_time(module, now): pin module.datetime to `now` (naive, VN local time)."""

    def freeze(module, now):
        class Meta(type):
            def __instancecheck__(cls, obj):
                return isinstance(obj, datetime)

        class FrozenDatetime(datetime, metaclass=Meta):
            @classmethod
            def now(cls, tz=None):
                return now if tz is None else now.replace(tzinfo=VN_TZ).astimezone(tz)

            @classmethod
            def utcnow(cls):
                return now - timedelta(hours=7)

        monkeypatch.setattr(module, "datetime", FrozenDatetime)
        return now

    return freeze


# --- Fake db module --------------------------------------------------------
def build_fake_db():
    """A stand-in for db.py backed by in-memory SQLite.

    Importing the real one creates a PostgreSQL engine and monkeypatches
    `requests`. Models only carry the columns and relationships the tests need.
    """
    Base = declarative_base()

    def pk():
        return Column(Integer, primary_key=True)

    class ScenarioTemplate(Base):
        __tablename__ = "scenario_templates"
        id = pk()
        code = Column(String)
        name = Column(String)
        priority = Column(Integer)
        domain = Column(String)
        stage = Column(JSON)
        trigger_type = Column(String)
        trigger_config = Column(JSON)
        creative_context = Column(JSON)
        is_active = Column(Boolean, default=True)

    class HotelScenarioConfig(Base):
        __tablename__ = "hotel_configs"
        hotel_id = Column(Integer, primary_key=True)
        template_id = Column(Integer, primary_key=True)
        is_active = Column(Boolean, default=True)
        trigger_override = Column(JSON)

    class HotelDomainConfig(Base):
        __tablename__ = "hotel_domain_configs"
        hotel_id = Column(Integer, primary_key=True)
        domain = Column(String, primary_key=True)
        is_active = Column(Boolean, default=True)

    class Guest(Base):
        __tablename__ = "guest"
        id = pk()
        guest_id = Column(String, unique=True)
        name = Column(String)
        email = Column(String)
        phone = Column(String)
        updated_at = Column(DateTime, default=datetime.now)
        bookings = relationship("Booking", back_populates="guest")
        channels = relationship("GuestChannel", back_populates="guest")

    class GuestChannel(Base):
        __tablename__ = "guest_channels"
        id = pk()
        guest_id = Column(Integer, ForeignKey("guest.id"))
        channel = Column(String)
        platform_user_id = Column(String)
        channel_uid = Column(String)
        is_active = Column(Boolean, default=True)
        updated_at = Column(DateTime)
        guest = relationship("Guest", back_populates="channels")
        __table_args__ = (UniqueConstraint("guest_id", "channel", name="uq_guest_channel"),)

    class Booking(Base):
        __tablename__ = "booking"
        id = pk()
        booking_reference = Column(String, unique=True)
        booking_time = Column(DateTime)
        status = Column(String)
        hotel_id = Column(Integer)
        guest_id = Column(Integer, ForeignKey("guest.id"))
        num_rooms = Column(Integer)
        num_adults = Column(Integer)
        num_children = Column(Integer)
        special_requests = Column(String)
        check_in = Column(DateTime)
        check_out = Column(DateTime)
        created_at = Column(DateTime, default=datetime.now)
        guest = relationship("Guest", back_populates="bookings")

    class Room(Base):
        __tablename__ = "rooms"
        room_id = pk()
        hotel_id = Column(Integer)
        room_number = Column(String)

    class BookingRoom(Base):
        __tablename__ = "booking_rooms"
        id = pk()
        booking_id = Column(Integer)
        room_id = Column(Integer)
        hotel_id = Column(Integer)

    class MessageQueue(Base):
        __tablename__ = "message_queue"
        id = pk()
        hotel_id = Column(Integer)
        booking_ref = Column(String)
        template_id = Column(Integer, ForeignKey("scenario_templates.id"))
        scheduled_at = Column(DateTime)
        status = Column(String, default="PENDING")
        updated_at = Column(DateTime)
        retry_count = Column(Integer, default=0)
        last_error = Column(String)
        creative = Column(JSON)
        template = relationship("ScenarioTemplate")

    class ApiKey(Base):
        __tablename__ = "api_keys"
        id = pk()
        name = Column(String)
        key_hash = Column(String)
        scopes = Column(JSON)
        is_active = Column(Boolean, default=True)
        created_at = Column(DateTime)
        revoked_at = Column(DateTime)

    class Account(Base):
        __tablename__ = "accounts"
        id = pk()
        username = Column(String)
        password_hash = Column(String)
        role = Column(String)
        is_active = Column(Boolean, default=True)

    class EventLog(Base):
        __tablename__ = "redis_event_log"
        id = pk()
        # UUID in production; SQLite has no such type.
        event_id = Column(String)
        event_type = Column(String)
        source = Column(String)
        hotel_id = Column(Integer)
        payload = Column(JSON)
        status = Column(String)
        error = Column(String)
        console_log = Column(String)

    class AntiSpamConfig(Base):
        __tablename__ = "anti_spam_configs"
        id = pk()
        hotel_id = Column(Integer, unique=True)
        quiet_hours_start = Column(Float)
        quiet_hours_end = Column(Float)
        min_interval_minutes = Column(Integer)
        buffer_days = Column(Integer)

    class FacebookChannel(Base):
        __tablename__ = "facebook_channels"
        id = pk()
        channel_uid = Column(String, unique=True)
        page_id = Column(String)
        app_id = Column(String)
        access_token = Column(String)

    class FacebookUtilityTemplate(Base):
        __tablename__ = "facebook_utility_templates"
        id = pk()
        channel_id = Column(Integer, ForeignKey("facebook_channels.id"))
        template_name = Column(String)
        meta_template_id = Column(String)
        template_config = Column(JSON)
        status = Column(String)
        category = Column(String)
        language = Column(String)
        is_active = Column(Boolean, default=False)
        error = Column(String)
        raw_response = Column(String)
        created_at = Column(DateTime, default=datetime.now)
        updated_at = Column(DateTime, default=datetime.now)
        channel = relationship("FacebookChannel")

    class ScenarioUtilityTemplate(Base):
        __tablename__ = "scenario_utility_templates"
        id = pk()
        scenario_code = Column(String)
        language = Column(String)
        channel_id = Column(Integer, ForeignKey("facebook_channels.id"))
        utility_template_id = Column(Integer)
        is_active = Column(Boolean, default=True)

    class TemplateSyncLog(Base):
        __tablename__ = "template_sync_logs"
        id = pk()
        run_type = Column(String)
        triggered_by = Column(String)
        total_checked = Column(Integer)
        total_updated = Column(Integer)
        total_errors = Column(Integer)
        details = Column(JSON)
        finished_at = Column(DateTime)

    class ApiKeyCreateRequest(types.SimpleNamespace):
        pass

    models = {m.class_.__name__: m.class_ for m in Base.registry.mappers}
    sql_engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(sql_engine)
    session_factory = sessionmaker(bind=sql_engine, autoflush=False)

    module = types.ModuleType("db")
    vars(module).update(models)
    vars(module).update(
        # Re-exported by `from db import *`, which the app relies on.
        os=os, requests=requests, datetime=datetime, timedelta=timedelta,
        timezone=timezone, Session=Session,
        List=List, Optional=Optional, Dict=Dict, Any=Any,
        SessionLocal=session_factory,
        EventSessionLocal=session_factory,
        get_db=lambda: None,
        release_tx=lambda db: db.commit(),
        http_get=MagicMock(name="http_get"),
        # Only ever imported by name in the code under test.
        Hotel=MagicMock(name="Hotel"),
        BookingScenarioExclusion=MagicMock(name="BookingScenarioExclusion"),
        MessageSendLog=MagicMock(name="MessageSendLog"),
        ApiKeyCreateRequest=ApiKeyCreateRequest,
    )
    return module, sql_engine


@pytest.fixture
def fake_db(monkeypatch):
    module, sql_engine = build_fake_db()
    monkeypatch.setitem(sys.modules, "db", module)
    yield module
    sql_engine.dispose()


@pytest.fixture
def session(fake_db):
    db = fake_db.SessionLocal()
    yield db
    db.close()


@pytest.fixture
def load_app_module(fake_db, monkeypatch):
    """load_app_module(name, **stubs): import an app module against fake_db.

    `stubs` are extra entries for sys.modules. Import-time side effects (log
    files, directories, the Gemini client, atexit hooks) are neutralised, and
    the previous sys.modules entries are restored after the test.
    """
    saved = {name: sys.modules.get(name) for name in RELOADED_MODULES}

    def drop():
        for name in RELOADED_MODULES:
            sys.modules.pop(name, None)

    def load(name, **stubs):
        drop()
        sys.modules["db"] = fake_db
        with pytest.MonkeyPatch.context() as import_patch:
            import_patch.setattr("os.makedirs", lambda *a, **k: None)
            import_patch.setattr("logging.basicConfig", lambda *a, **k: None)
            import_patch.setattr("atexit.register", lambda f, *a, **k: f)
            import_patch.setattr("redis.Redis.from_url", MagicMock(name="Redis.from_url"))
            if name in ("engine", "scheduler", "ai_optimizer.llm_template_picker"):
                import_patch.setattr("google.genai.Client", MagicMock(name="genai.Client"))
            for stub_name, stub in stubs.items():
                monkeypatch.setitem(sys.modules, stub_name, stub)
            return importlib.import_module(name)

    yield load
    drop()
    for name, module in saved.items():
        if module is not None:
            sys.modules[name] = module


def _http_response(body=None, status=200, text=None):
    import json

    response = requests.Response()
    response.status_code = status
    response._content = (json.dumps(body) if text is None else text).encode()
    return response


@pytest.fixture
def http_response():
    """Factory for real requests.Response objects (raise_for_status() etc. work)."""
    return _http_response
