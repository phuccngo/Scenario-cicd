from datetime import datetime, timedelta

import pytest

import triggers
from triggers import compute_send_time, merge_trigger

BOOKED = datetime(2026, 1, 1, 9, 0)
CHECK_IN = datetime(2026, 1, 10, 14, 0)  # Saturday
CHECK_OUT = datetime(2026, 1, 13, 12, 0)  # Tuesday


def send_time(stage, config, tpl_stage=None, buffer_days=30):
    return compute_send_time(
        stage, tpl_stage or [stage], "SCHEDULED", config, BOOKED, CHECK_IN, CHECK_OUT, buffer_days
    )


# --- merge_trigger ---------------------------------------------------------
@pytest.mark.parametrize(
    ("base", "override", "expected"),
    [
        (None, None, {}),
        ({}, None, {}),
        ([], None, {}),
        (None, {"a": 1}, {"a": 1}),
        ([], [{"a": 1}], [{"a": 1}]),
        ({"a": 1}, None, {"a": 1}),
        ({"a": 1}, {}, {"a": 1}),
        ([{"a": 1}], [], [{"a": 1}]),
        ({"a": 1, "b": 2}, {"b": 3, "c": 4}, {"a": 1, "b": 3, "c": 4}),
        ([{"a": 1}, {"a": 2}], [{"b": 3}, {"a": 4}], [{"a": 1, "b": 3}, {"a": 4}]),
        ([{"a": 1}], [None], [{"a": 1}]),
        ([None], [{"b": 1}], [{"b": 1}]),
        ([{"a": 1}], {"b": 2}, [{"a": 1, "b": 2}]),
        ([None], {"b": 2}, [{"b": 2}]),
        ({"a": 1}, "unsupported", {"a": 1}),
        ("raw", "unsupported", "raw"),
    ],
)
def test_merge_trigger(base, override, expected):
    assert merge_trigger(base, override) == expected


def test_merge_trigger_does_not_mutate_inputs():
    base, override = {"a": 1}, {"a": 2}
    merge_trigger(base, override)
    assert (base, override) == ({"a": 1}, {"a": 2})

    base, override = [{"a": 1}], [{"a": 2}]
    merge_trigger(base, override)
    assert (base, override) == ([{"a": 1}], [{"a": 2}])


@pytest.mark.xfail(strict=True, reason="APP BUG: dict base + list override calls dict.update(list)")
def test_merge_trigger_list_override_wins_over_dict_base():
    override = [{"offset_minutes": 5}]
    assert merge_trigger({"anchor": "CHECK_IN"}, override) == override


@pytest.mark.xfail(strict=True, raises=IndexError,
                   reason="APP BUG: override list longer than base raises IndexError")
def test_merge_trigger_accepts_override_longer_than_base():
    merge_trigger([{"a": 1}], [{"a": 2}, {"a": 3}])


# --- compute_send_time: anchors --------------------------------------------
@pytest.mark.parametrize(
    ("stage", "anchor", "offset", "expected"),
    [
        ("PREARRIVAL", "BOOKING_CONFIRMED", 30, datetime(2026, 1, 1, 9, 30)),
        # CHECK_IN / CHECK_OUT count from midnight, *_EVENT from the exact time
        ("PREARRIVAL", "CHECK_IN", -600, datetime(2026, 1, 9, 14, 0)),
        ("PREARRIVAL", "CHECK_IN_EVENT", -60, datetime(2026, 1, 10, 13, 0)),
        ("INSTAY", "CHECK_IN_EVENT", 60, datetime(2026, 1, 10, 15, 0)),
        ("INSTAY", "CHECK_OUT", 480, datetime(2026, 1, 13, 8, 0)),
        ("INSTAY", "CHECK_OUT_EVENT", -60, datetime(2026, 1, 13, 11, 0)),
        ("POSTSTAY", "CHECK_OUT_EVENT", 120, datetime(2026, 1, 13, 14, 0)),
    ],
)
def test_single_time_anchor(stage, anchor, offset, expected):
    assert send_time(stage, {"anchor": anchor, "offset_minutes": offset}) == expected


@pytest.mark.parametrize("config", [
    {"anchor": "CHECK_IN_EVENT", "offset_minutes": 0},
    {"anchor": "CHECK_IN_EVENT"},
    {"anchor": "UNKNOWN", "offset_minutes": 10},
    {"offset_minutes": 10},
])
def test_no_send_time_without_offset_or_known_anchor(config):
    assert send_time("INSTAY", config) is None


@pytest.mark.parametrize("stage", ["BOOKING", "CANCELLED", "NO_SHOW", None])
def test_other_stages_are_never_scheduled(stage):
    assert send_time(stage, {"anchor": "CHECK_IN_EVENT", "offset_minutes": 60}, ["INSTAY"]) is None


# --- compute_send_time: allowed window -------------------------------------
@pytest.mark.parametrize(
    ("stage", "anchor", "at_limit", "outside"),
    [
        ("PREARRIVAL", "BOOKING_CONFIRMED", 13260, 13261),  # latest = check_in
        ("PREARRIVAL", "CHECK_IN_EVENT", -13260, -13261),  # earliest = booking_time
        ("INSTAY", "CHECK_IN_EVENT", 4200, 4201),  # latest = check_out
        ("INSTAY", "CHECK_OUT_EVENT", -4200, -4201),  # earliest = check_in
        ("POSTSTAY", "CHECK_OUT_EVENT", 30 * 1440, 30 * 1440 + 1),  # latest = buffer
        ("POSTSTAY", "CHECK_IN_EVENT", 4200, 4199),  # earliest = check_out
    ],
)
def test_window_limits_are_inclusive(stage, anchor, at_limit, outside):
    assert send_time(stage, {"anchor": anchor, "offset_minutes": at_limit}) is not None
    assert send_time(stage, {"anchor": anchor, "offset_minutes": outside}) is None


def test_poststay_window_follows_buffer_days():
    config = {"anchor": "CHECK_OUT_EVENT", "offset_minutes": 2 * 1440}
    assert send_time("POSTSTAY", config, buffer_days=2) == CHECK_OUT + timedelta(days=2)
    assert send_time("POSTSTAY", config, buffer_days=1) is None


# --- compute_send_time: STAY_DAY -------------------------------------------
def stay_days(tpl_stage=("INSTAY",), **config):
    result = send_time("INSTAY", {"anchor": "STAY_DAY", **config}, list(tpl_stage))
    return result and [t.day for t in result]


def test_stay_day_at_fixed_hour_skips_checkout_day():
    result = send_time("INSTAY", {"anchor": "STAY_DAY", "offset_minutes": 1080}, ["INSTAY"])
    assert result == [datetime(2026, 1, d, 18, 0) for d in (10, 11, 12)]


def test_stay_day_skips_hours_before_check_in():
    assert stay_days(offset_minutes=480) == [11, 12]


def test_stay_day_is_exclusive_at_check_in_and_check_out():
    assert stay_days(offset_minutes=14 * 60) == [11, 12]
    assert stay_days(("INSTAY", "CHECKOUT"), offset_minutes=12 * 60) == [11, 12]


def test_stay_day_includes_checkout_day_for_checkout_templates():
    assert stay_days(("INSTAY", "CHECKOUT"), offset_minutes=480) == [11, 12, 13]


@pytest.mark.parametrize(("rule", "days"), [
    ("EVEN_DAY", [10, 12]), ("ODD_DAY", [11]), ("OTHER", [10, 11, 12]), (None, [10, 11, 12]),
])
def test_stay_day_rule(rule, days):
    assert stay_days(offset_minutes=1080, day_rule=rule) == days


@pytest.mark.parametrize(("weekdays", "days"), [
    (["SAT"], [10]), (["SUN", "MON"], [11, 12]), ([], [10, 11, 12]), (["WED"], None),
])
def test_stay_day_days_of_week(weekdays, days):
    assert stay_days(offset_minutes=1080, days_of_week=weekdays) == days


def test_stay_day_combines_weekday_and_day_rule():
    assert stay_days(offset_minutes=1080, days_of_week=["SAT", "SUN"], day_rule="ODD_DAY") == [11]


# --- compute_send_time: PAYMENT_RECEIVED_CONFIRM ----------------------------
def payment(monkeypatch, freeze_time, **config):
    now = freeze_time(triggers, datetime(2026, 1, 10, 13, 0))
    result = send_time("PREARRIVAL", {"anchor": "PAYMENT_RECEIVED_CONFIRM", **config})
    return result and [int((t - now).total_seconds() // 60) for t in result]


def test_payment_anchor_uses_each_offset_from_now(monkeypatch, freeze_time):
    assert payment(monkeypatch, freeze_time, offset_minutes=[10, 30]) == [10, 30]


def test_payment_anchor_repeats_first_offset(monkeypatch, freeze_time):
    assert payment(monkeypatch, freeze_time, offset_minutes=[15], times=3) == [15, 30, 45]


def test_payment_anchor_drops_times_outside_window(monkeypatch, freeze_time):
    # check_in is 60 minutes away
    assert payment(monkeypatch, freeze_time, offset_minutes=[60, 61]) == [60]
    assert payment(monkeypatch, freeze_time, offset_minutes=[61]) is None
