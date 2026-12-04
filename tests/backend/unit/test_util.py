import sys
from datetime import datetime
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
import requests
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.sqlite import insert as sqlite_insert


@pytest.fixture
def util(load_app_module, monkeypatch):
    module = load_app_module("util")
    # INSERT ... ON CONFLICT DO NOTHING has the same form in SQLite.
    monkeypatch.setattr(module, "pg_insert", sqlite_insert)
    return module


@pytest.fixture
def pms(util, monkeypatch):
    """pms({path: data}) replaces the PMS API."""
    def install(routes):
        get = Mock(side_effect=lambda path: routes.get(path))
        monkeypatch.setattr(util, "_pms_get", get)
        return get
    return install


@pytest.fixture
def http(util, monkeypatch, http_response):
    def install(*args, error=None, **kwargs):
        get = Mock(side_effect=error) if error else Mock(return_value=http_response(*args, **kwargs))
        monkeypatch.setattr(util.requests, "get", get)
        return get
    return install


# --- dates -----------------------------------------------------------------
@pytest.mark.parametrize(("value", "expected"), [
    ("2026-01-01T00:00:00Z", datetime(2026, 1, 1, 7, 0)),
    ("2026-01-01T20:30:00Z", datetime(2026, 1, 2, 3, 30)),
    ("2026-01-01T07:00:00+07:00", datetime(2026, 1, 1, 7, 0)),
    ("", None), (None, None), ("rubbish", None), (123, None),
])
def test_parse_utc_to_vn(util, value, expected):
    assert util._parse_utc_str_to_vn_naive(value) == expected


@pytest.mark.parametrize(("value", "expected"), [
    ("2026-01-01", datetime(2026, 1, 1)),
    ("2026-01-01 23:00:00", datetime(2026, 1, 1)),
    ("2026-01-01T20:00:00Z", datetime(2026, 1, 2, 3, 0)),
    ("01/02/2026", None), ("", None), (None, None),
])
def test_parse_pms_dt(util, value, expected):
    assert util._parse_pms_dt(value) == expected


# --- _pms_get --------------------------------------------------------------
def test_pms_get_returns_data(util, http, monkeypatch):
    monkeypatch.setenv("PMS_API_BASE", "http://pms.invalid/")
    get = http({"success": True, "data": {"id": 1}})
    assert util._pms_get("/x") == {"id": 1}
    assert get.call_args.args == ("http://pms.invalid/x",)
    assert get.call_args.kwargs["timeout"] == util.PMS_FETCH_TIMEOUT


@pytest.mark.parametrize(("body", "status"), [
    ({"success": False, "data": {"id": 1}}, 200), ({"data": 1}, 200),
    ({}, 404), ({"success": True, "data": 1}, 500),
])
def test_pms_get_unusable_response(util, http, body, status):
    http(body, status)
    assert util._pms_get("/x") is None


def test_pms_get_network_error(util, http):
    http(error=requests.Timeout("slow"))
    assert util._pms_get("/x") is None


def test_pms_get_without_base_url(util, http, monkeypatch):
    monkeypatch.delenv("PMS_API_BASE")
    get = http({})
    assert util._pms_get("/x") is None
    get.assert_not_called()


# --- guests ----------------------------------------------------------------
def add_guest(fake_db, session, guest_id="C1", updated_at=None, **channel):
    guest = fake_db.Guest(guest_id=guest_id, updated_at=updated_at or datetime(2026, 1, 1))
    if channel:
        guest.channels.append(fake_db.GuestChannel(**channel))
    session.add(guest)
    session.commit()
    return guest


def test_get_or_create_guest_is_idempotent(util, session, fake_db):
    first = util.get_or_create_guest(session, 12, "An", "a@x", "1")
    second = util.get_or_create_guest(session, "12", "Other")
    assert first is second
    assert (first.guest_id, first.name) == ("12", "An")
    assert session.query(fake_db.Guest).count() == 1


@pytest.mark.parametrize(("update_active", "touches_active"), [(None, False), (True, True), (False, True)])
def test_upsert_guest_channel_sql(load_app_module, update_active, touches_active):
    util = load_app_module("util")  # real PostgreSQL insert
    db = MagicMock()
    util.upsert_guest_channel(db, 1, "zalo", "U1", None, update_active=update_active)
    sql = str(db.execute.call_args.args[0].compile(dialect=postgresql.dialect()))
    conflict = sql.split("ON CONFLICT ON CONSTRAINT uq_guest_channel DO UPDATE SET")[1]
    # an existing channel_uid must survive an event that does not carry one
    assert "coalesce(excluded.channel_uid, guest_channels.channel_uid)" in conflict
    assert ("is_active" in conflict) is touches_active


def test_pull_customer(util, session, pms, monkeypatch):
    upsert = Mock()
    monkeypatch.setattr(util, "upsert_guest_channel", upsert)
    pms({"/api/v1/public/customers/7": {
        "id": 7, "firstname": "An", "lastname": "Nguyễn", "email": "a@x", "phone": "1",
        "channelType": "zalo", "platformUserId": "U1", "channelUid": "OA"}})
    guest = util.pull_customer_from_pms(session, 7)
    assert (guest.guest_id, guest.name, guest.email) == ("7", "An Nguyễn", "a@x")
    upsert.assert_called_once_with(session, guest.id, "zalo", "U1", "OA")


def test_pull_customer_without_channel_uses_name(util, session, pms, monkeypatch):
    upsert = Mock()
    monkeypatch.setattr(util, "upsert_guest_channel", upsert)
    pms({"/api/v1/public/customers/7": {"name": "Khách"}})
    guest = util.pull_customer_from_pms(session, 7)
    assert (guest.guest_id, guest.name) == ("7", "Khách")
    upsert.assert_not_called()


def test_pull_customer_not_found(util, session, pms):
    pms({})
    assert util.pull_customer_from_pms(session, 7) is None


@pytest.mark.parametrize("data", [
    {"customer_id": "C1"},
    {"customer_id": "unknown", "old_customer_id": "C1"},
    {"platform_user_id": "U1", "channel_uid": "OA"},
    {"platform_user_id": "U1", "channel": "zalo", "channel_uid": "other"},
])
def test_upsert_guests_finds_existing(util, session, fake_db, pms, monkeypatch, data):
    monkeypatch.setattr(util, "upsert_guest_channel", Mock())
    get = pms({})
    guest = add_guest(fake_db, session, channel="zalo", platform_user_id="U1", channel_uid="OA")
    add_guest(fake_db, session, "C2", channel="zalo", platform_user_id="U2", channel_uid="OA")
    assert util.upsert_guests(session, data) == [guest]
    get.assert_not_called()


@pytest.mark.parametrize("key", ["booking_reference", "booking_ref", "bookingReference"])
def test_upsert_guests_finds_by_booking(util, session, fake_db, pms, key):
    pms({})
    guest = add_guest(fake_db, session)
    session.add(fake_db.Booking(booking_reference="B1", guest=guest))
    session.commit()
    assert util.upsert_guests(session, {key: "B1"}) == [guest]


def test_upsert_guests_pulls_from_pms(util, session, pms):
    get = pms({"/api/v1/public/customers/C9": {"id": "C9", "name": "An"}})
    [guest] = util.upsert_guests(session, {"customer_id": "C9"})
    assert guest.name == "An"
    get.assert_called_once()


def test_upsert_guests_creates_from_event_data(util, session, pms, monkeypatch):
    upsert = Mock()
    monkeypatch.setattr(util, "upsert_guest_channel", upsert)
    pms({})
    [guest] = util.upsert_guests(session, {
        "customer_id": "C9", "customer_name": "An", "channel": "zalo", "platform_user_id": "U1"})
    assert (guest.guest_id, guest.name) == ("C9", "An")
    upsert.assert_called_once_with(session, guest.id, "zalo", "U1", None)


def test_upsert_guests_without_identity(util, session, pms):
    pms({})
    assert util.upsert_guests(session, {}) == []


def test_upsert_guests_most_recent_first(util, session, fake_db, pms):
    pms({})
    ids = {}
    for gid, day in [("OLD", 1), ("NEW", 3), ("MID", 2)]:
        ids[gid] = add_guest(fake_db, session, gid, datetime(2026, 1, day),
                             channel="web", platform_user_id="U1", channel_uid="OA")
    result = util.upsert_guests(session, {"platform_user_id": "U1", "channel_uid": "OA"})
    assert [g.guest_id for g in result] == ["NEW", "MID", "OLD"]


# --- pull_booking_from_pms -------------------------------------------------
BOOKING_PATH = "/api/v1/public/bookings/reference/B1"


def pms_booking(**overrides):
    return {"ebotCustomerId": "C1", "ebotHotelId": 5, "bookingReference": "B1",
            "bookingDate": "2026-01-01", "bookingStatus": "confirmed",
            "checkInDate": "2026-01-10", "checkOutDate": "2026-01-12", **overrides}


def test_pull_booking_creates_row(util, session, fake_db, pms):
    guest = add_guest(fake_db, session)
    pms({BOOKING_PATH: pms_booking(actualCheckIn="2026-01-10T07:00:00Z")})
    booking = util.pull_booking_from_pms(session, "B1")
    assert booking.guest is guest
    assert (booking.hotel_id, booking.status) == (5, "PREARRIVAL")
    assert booking.check_in == datetime(2026, 1, 10, 14, 0)  # actual time wins
    assert booking.check_out == datetime(2026, 1, 12)


@pytest.mark.parametrize(("pms_status", "status"), [
    ("pending", "BOOKING"), ("confirmed", "PREARRIVAL"), ("checked_in", "INSTAY"),
    ("checked_out", "POSTSTAY"), ("cancelled", "CANCELLED"), ("no_show", "NO_SHOW"),
    (None, "PREARRIVAL"),
])
def test_pull_booking_status_map(util, session, fake_db, pms, pms_status, status):
    add_guest(fake_db, session)
    pms({BOOKING_PATH: pms_booking(bookingStatus=pms_status)})
    assert util.pull_booking_from_pms(session, "B1").status == status


def test_pull_booking_fetches_unknown_guest(util, session, pms):
    pms({BOOKING_PATH: pms_booking(), "/api/v1/public/customers/C1": {"id": "C1", "name": "An"}})
    assert util.pull_booking_from_pms(session, "B1").guest.name == "An"


@pytest.mark.parametrize("routes", [
    {}, {BOOKING_PATH: pms_booking(ebotCustomerId=None)}, {BOOKING_PATH: pms_booking()},
])
def test_pull_booking_incomplete_data(util, session, pms, routes):
    pms(routes)
    assert util.pull_booking_from_pms(session, "B1") is None


def test_pull_booking_race_returns_existing_row(util, fake_db, pms):
    from sqlalchemy.exc import IntegrityError
    pms({BOOKING_PATH: pms_booking()})
    existing, db = object(), MagicMock()
    db.begin_nested.return_value.__exit__.return_value = False
    db.flush.side_effect = IntegrityError("insert", {}, Exception("duplicate"))
    guest = fake_db.Guest(guest_id="C1")
    db.query.return_value.filter.return_value.first.side_effect = [guest, existing]
    assert util.pull_booking_from_pms(db, "B1") is existing


# --- upsert_booking --------------------------------------------------------
def event(event_type="booking.created", hotel_id=1, **data):
    return {"event_type": event_type, "hotel_id": hotel_id,
            "data": {"booking_reference": "B1", "customer_id": "C1", **data}}


@pytest.fixture
def existing_booking(fake_db, session, pms):
    pms({})
    guest = add_guest(fake_db, session)
    booking = fake_db.Booking(
        booking_reference="B1", hotel_id=1, status="BOOKING", guest=guest,
        check_in=datetime(2026, 1, 10), check_out=datetime(2026, 1, 12))
    session.add(booking)
    session.commit()
    return booking


@pytest.mark.parametrize(("event_type", "status"), [
    ("booking.created", "PREARRIVAL"), ("booking.checkin", "INSTAY"),
    ("booking.checkout", "POSTSTAY"), ("booking.updated", "BOOKING"),
])
def test_upsert_booking_status_transition(util, session, existing_booking, event_type, status):
    assert util.upsert_booking(session, event(event_type)) is existing_booking
    assert existing_booking.status == status


def test_upsert_booking_created_overwrites_dates(util, session, existing_booking):
    util.upsert_booking(session, event(check_in_date="2026-01-10T07:00:00Z"))
    assert existing_booking.check_in == datetime(2026, 1, 10, 14, 0)
    assert existing_booking.check_out == datetime(2026, 1, 12)  # not in event: kept


def test_upsert_booking_other_events_keep_dates(util, session, existing_booking):
    util.upsert_booking(session, event("booking.checkin", check_in_date="2026-02-01T07:00:00Z"))
    assert existing_booking.check_in == datetime(2026, 1, 10)


def test_upsert_booking_never_touches_another_hotel(util, session, existing_booking):
    # booking_reference is unique, so creating it for hotel 2 hits an IntegrityError
    evt = event("booking.checkin", hotel_id=2)
    evt["timestamp"] = datetime(2026, 1, 1)  # SQLite, unlike PostgreSQL, rejects ISO strings
    assert util.upsert_booking(session, evt) is None
    session.expire_all()
    assert (existing_booking.hotel_id, existing_booking.status) == (1, "BOOKING")


def test_upsert_booking_creates_with_rooms(util, session, fake_db, pms):
    pms({})
    guest = add_guest(fake_db, session)
    session.add_all([fake_db.Room(room_id=1, hotel_id=1, room_number="101"),
                     fake_db.Room(room_id=2, hotel_id=2, room_number="102")])
    session.commit()
    evt = event(check_in_date="2026-01-10T07:00:00Z", num_adults=2,
                room_types=[{"room_number": "101"}, {"room_number": "102"}])
    evt["timestamp"] = datetime(2026, 1, 1)
    booking = util.upsert_booking(session, evt)
    assert booking.guest is guest
    assert (booking.status, booking.num_adults) == ("PREARRIVAL", 2)
    assert booking.check_in == datetime(2026, 1, 10, 14, 0)
    [room] = session.query(fake_db.BookingRoom).all()  # 102 belongs to another hotel
    assert (room.booking_id, room.room_id) == (booking.id, 1)


def test_upsert_booking_prefers_pms_over_event(util, session, fake_db, pms):
    add_guest(fake_db, session)
    get = pms({BOOKING_PATH: pms_booking(ebotHotelId=1, numAdults=4)})
    booking = util.upsert_booking(session, event("booking.checkin", num_adults=1))
    assert (booking.num_adults, booking.status) == (4, "INSTAY")
    get.assert_called_once_with(BOOKING_PATH)


def test_upsert_booking_without_guest(util, session, fake_db, pms):
    pms({})
    evt = event()
    del evt["data"]["customer_id"]
    assert util.upsert_booking(session, evt) is None
    assert session.query(fake_db.Booking).count() == 0


def test_upsert_booking_survives_guest_error(util, session, pms, monkeypatch):
    pms({})
    monkeypatch.setattr(util, "upsert_guests", Mock(side_effect=RuntimeError("boom")))
    assert util.upsert_booking(session, event()) is None


def test_upsert_booking_updated_falls_back_to_latest_of_guest(util, session, fake_db, pms, monkeypatch):
    pms({})
    monkeypatch.setattr(util, "upsert_guests", Mock(return_value=[]))
    guest = add_guest(fake_db, session, channel="zalo", platform_user_id="U1")
    for ref, day in [("OLD", 1), ("NEW", 2)]:
        session.add(fake_db.Booking(booking_reference=ref, hotel_id=1, guest=guest,
                                    created_at=datetime(2026, 1, day)))
    session.commit()
    data = {"channel": "zalo", "platform_user_id": "U1"}
    found = util.upsert_booking(session, event("booking.updated", **data))
    assert found.booking_reference == "NEW"
    data["platform_user_id"] = "stranger"
    assert util.upsert_booking(session, event("booking.updated", **data)) is None


# --- small helpers ---------------------------------------------------------
def guest_with(*channels):
    return SimpleNamespace(guest=SimpleNamespace(channels=[
        SimpleNamespace(channel=c, is_active=a) for c, a in channels]))


@pytest.mark.parametrize(("data", "booking", "expected"), [
    ({"channel": "zalo"}, guest_with(("web", True)), "zalo"),
    ({}, guest_with(("zalo", True), ("facebook", True), ("web", False), (None, True)), "facebook,zalo"),
    (None, guest_with(("web", False)), None),
    ("text", None, None),
    ({}, SimpleNamespace(guest=None), None),
])
def test_resolve_channel_hint(util, data, booking, expected):
    assert util.resolve_channel_hint(data, booking) == expected


def test_load_configs_filter_by_hotel(util, session, fake_db):
    for hotel in (1, 2):
        session.add(fake_db.HotelScenarioConfig(hotel_id=hotel, template_id=1))
        session.add(fake_db.HotelDomainConfig(hotel_id=hotel, domain="SALE"))
    session.commit()
    assert [c.hotel_id for c in util.load_hotel_configs(session, 2)] == [2]
    assert [c.hotel_id for c in util.load_domain_configs(session, 2)] == [2]


def test_load_templates_filters(util, session, fake_db):
    for id, code, domain, active in [(1, "A", "SALE", True), (2, "B", "BOOKING", True),
                                     (3, "C", "SALE", False)]:
        session.add(fake_db.ScenarioTemplate(id=id, code=code, domain=domain, is_active=active))
    session.commit()

    def codes(**kw):
        return [t.code for t in util.load_templates(session, **kw)]
    assert codes() == ["A", "B"]
    assert codes(domain="SALE") == ["A"]
    assert codes(not_domain="SALE") == ["B"]
    assert codes(code="B") == ["B"]
    assert codes(code="C") == []


def test_get_offset_minutes(util, session, fake_db):
    session.add(fake_db.ScenarioTemplate(id=1, code="A", trigger_config={"offset_minutes": 10}))
    session.add(fake_db.ScenarioTemplate(id=2, code="B", trigger_config={"offset_minutes": 10}))
    session.add(fake_db.HotelScenarioConfig(
        hotel_id=1, template_id=1, trigger_override={"offset_minutes": 99}))
    session.commit()
    assert util.get_offset_minutes(session, 1, "B1", "A") == 99
    assert util.get_offset_minutes(session, 1, "B1", "B") is None


@pytest.mark.xfail(strict=True, raises=AttributeError,
                   reason="APP BUG: template.id is read before the None check")
def test_get_offset_minutes_unknown_template(util, session):
    assert util.get_offset_minutes(session, 1, "B1", "NOPE") is None


def test_write_env_updates_and_keeps_other_keys(util, tmp_path):
    path = tmp_path / "env"
    path.write_text("A=1\nB=2\n")
    util.write_env("B", "3", str(path))
    util.write_env("C", "4", str(path))
    assert path.read_text().split() == ["A=1", "B=3", "C=4"]


# --- gender / language -----------------------------------------------------
@pytest.mark.parametrize(("body", "expected"), [
    ({"success": True, "data": {"gender": "male"}}, "male"),
    ({"success": True, "data": {}}, None),
    ({"success": False, "data": {"gender": "male"}}, None),
])
def test_get_gender(util, http, body, expected):
    http(body)
    assert util.get_gender("7") == expected


def test_get_gender_failures(util, http, monkeypatch):
    http({}, 500)
    assert util.get_gender("7") is None
    monkeypatch.delenv("PMS_API_BASE")
    assert util.get_gender("7") is None


@pytest.fixture
def send_log(util, monkeypatch):
    scheduler = ModuleType("scheduler")
    scheduler.log_message_send = Mock()
    monkeypatch.setitem(sys.modules, "scheduler", scheduler)
    return scheduler.log_message_send


@pytest.mark.parametrize(("body", "expected", "status"), [
    ({"success": True, "data": {"language": "en"}}, "en", "LANGUAGE_FETCHED"),
    ({"success": True, "data": {}}, None, "LANGUAGE_FAILED"),
    ({"success": False}, None, "LANGUAGE_FAILED"),
])
def test_get_language(util, http, send_log, body, expected, status):
    http(body)
    assert util.get_language("7", hotel_id=1, booking_ref="B1") == expected
    logged = send_log.call_args.kwargs
    assert (logged["status"], logged["hotel_id"], logged["booking_ref"]) == (status, 1, "B1")


def test_get_language_http_error_is_logged(util, http, send_log):
    http({"error": "x"}, 503)
    assert util.get_language("7") is None
    assert send_log.call_args.kwargs["status"] == "LANGUAGE_FAILED"


def test_get_language_ignores_logging_failure(util, http, send_log):
    send_log.side_effect = RuntimeError("db down")
    http({"success": True, "data": {"language": "en"}})
    assert util.get_language("7") == "en"


def test_get_language_without_base_url(util, send_log, monkeypatch):
    monkeypatch.delenv("PMS_API_BASE")
    assert util.get_language("7") is None
