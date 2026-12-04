from datetime import datetime, timedelta
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

NOW = datetime(2026, 1, 1, 10, 0)


@pytest.fixture
def engine(load_app_module, monkeypatch, freeze_time):
    dispatch = ModuleType("send_dispatch")
    dispatch.log_to_current_event = Mock()
    module = load_app_module("engine")
    # _write_services_fetch_log imports this lazily
    monkeypatch.setitem(__import__("sys").modules, "send_dispatch", dispatch)
    module.event_log = dispatch.log_to_current_event
    freeze_time(module, NOW)
    return module


def booking(**overrides):
    return SimpleNamespace(**{
        "status": "PREARRIVAL", "hotel_id": 1, "booking_reference": "B1",
        "check_in": NOW + timedelta(days=5), "check_out": NOW + timedelta(days=8), **overrides,
    })


def template(id=1, **overrides):
    return SimpleNamespace(**{
        "id": id, "code": f"T{id}", "name": f"Template {id}", "priority": 3, "domain": "BOOKING",
        "stage": ["PREARRIVAL"], "trigger_type": "SCHEDULED",
        "trigger_config": {"anchor": "BOOKING_CONFIRMED", "offset_minutes": 60},
        "creative_context": {"goal": "hi"}, **overrides,
    })


# --- _has_price ------------------------------------------------------------
@pytest.mark.parametrize(("service", "expected"), [
    ({"basePrice": 100, "currency": "VND"}, True),
    ({"basePrice": 0, "currency": "VND"}, True),
    ({"basePrice": None, "currency": "VND"}, False),
    ({"basePrice": "", "currency": "VND"}, False),
    ({"basePrice": 100, "currency": ""}, False),
    ({"basePrice": 100}, False),
    ({}, False),
])
def test_has_price(engine, service, expected):
    assert engine._has_price(service) is expected


# --- fetch_services_by_booking ---------------------------------------------
@pytest.fixture
def pages(engine, monkeypatch, http_response):
    def install(*responses):
        get = Mock(side_effect=[
            r if isinstance(r, Exception) else http_response(*r) if isinstance(r, tuple)
            else http_response(r)
            for r in responses
        ])
        monkeypatch.setattr(engine.requests, "get", get)
        return get
    return install


def page(*ids, total=1):
    return {"data": [{"id": i} for i in ids], "pagination": {"totalPages": total}}


def test_fetch_requires_base_url(engine, monkeypatch):
    monkeypatch.delenv("PMS_API_BASE")
    with pytest.raises(ValueError):
        engine.fetch_services_by_booking("B1")


def test_fetch_single_page_request(engine, pages, monkeypatch):
    monkeypatch.setenv("PMS_API_BASE", "http://pms.invalid/")
    get = pages(page(1, 2))
    assert engine.fetch_services_by_booking("B1") == [{"id": 1}, {"id": 2}]
    assert get.call_args.args == ("http://pms.invalid/api/v1/public/services/by-booking",)
    params = get.call_args.kwargs["params"]
    assert params["bookingRef"] == "B1" and params["isActive"] == "true"


def test_fetch_follows_pagination(engine, pages):
    get = pages(page(1, total=3), page(2, total=3), page(3, total=3))
    assert [s["id"] for s in engine.fetch_services_by_booking("B1")] == [1, 2, 3]
    assert [c.kwargs["params"]["page"] for c in get.call_args_list] == [1, 2, 3]


@pytest.mark.parametrize("body", [{}, {"data": None}, {"data": [], "pagination": None}])
def test_fetch_tolerates_missing_fields(engine, pages, body):
    get = pages(body)
    assert engine.fetch_services_by_booking("B1") == []
    assert get.call_count == 1


@pytest.mark.parametrize("error", [requests.Timeout("slow"), ({}, 500), (None, 200, "<html>")])
def test_fetch_first_page_failure_returns_empty(engine, pages, error):
    pages(error)
    assert engine.fetch_services_by_booking("B1") == []


def test_fetch_keeps_earlier_pages_when_a_later_one_fails(engine, pages):
    get = pages(page(1, total=3), requests.ConnectionError("down"), page(3, total=3))
    assert engine.fetch_services_by_booking("B1") == [{"id": 1}]
    assert get.call_count == 2


def test_fetch_logs_once_and_flags_duplicates(engine, pages):
    pages(page(1, total=2), page(1, total=2))
    engine.fetch_services_by_booking("B1")
    engine.event_log.assert_called_once()
    assert "trùng id=['1']" in engine.event_log.call_args.args[0]


def test_fetch_dup_only_mode_skips_log_without_duplicates(engine, pages, monkeypatch):
    monkeypatch.setattr(engine, "SERVICE_FETCH_LOG_MODE", "dup_only")
    pages({"data": [{"id": 1, "serviceCode": "A"}, {"id": 2, "serviceCode": "B"}]})
    engine.fetch_services_by_booking("B1")
    engine.event_log.assert_not_called()


def test_fetch_survives_event_log_failure(engine, pages):
    engine.event_log.side_effect = RuntimeError("db down")
    pages(page(1))
    assert engine.fetch_services_by_booking("B1") == [{"id": 1}]


# --- build_base_scenarios --------------------------------------------------
@pytest.fixture
def base(engine, monkeypatch):
    services = Mock(return_value=[])
    monkeypatch.setattr(engine, "service_scenario_for_booking", services)
    hotel = {"quiet_hours_start": 6.0, "quiet_hours_end": 22.5,
             "min_interval_minutes": 5, "buffer_days": 30}
    monkeypatch.setattr(engine, "get_hotel_anti_spam_config", lambda db, hid: hotel)

    def build(templates, hotel_configs=(), domain_configs=(), **booking_fields):
        return engine.build_base_scenarios(
            None, booking(**booking_fields), templates, hotel_configs, domain_configs)
    build.services = services
    return build


def config(template_id=1, is_active=True, trigger_override=({},)):
    override = list(trigger_override) if isinstance(trigger_override, tuple) else trigger_override
    return SimpleNamespace(template_id=template_id, is_active=is_active, trigger_override=override)


def test_base_builds_message(base):
    [msg] = base([template()])
    assert msg.template_id == 1
    assert msg.code == "T1"
    assert msg.send_time == NOW + timedelta(minutes=60)
    assert msg.creative == {"goal": "hi"}
    assert msg.ai_score is None


def test_base_cancelled_booking_gets_nothing(base):
    assert base([template()], status="CANCELLED") == []
    base.services.assert_not_called()


def test_base_skips_other_stages(base):
    assert base([template(stage=["INSTAY"])]) == []


@pytest.mark.parametrize(("active", "count"), [(False, 0), (True, 1)])
def test_base_respects_domain_switch(base, active, count):
    domain = SimpleNamespace(domain="BOOKING", is_active=active)
    assert len(base([template()], domain_configs=[domain])) == count


@pytest.mark.parametrize(("active", "count"), [(False, 0), (True, 1)])
def test_base_respects_hotel_switch(base, active, count):
    assert len(base([template()], [config(is_active=active)])) == count


def test_base_hotel_switch_only_affects_its_template(base):
    result = base([template(1), template(2)], [config(1, is_active=False)])
    assert [m.template_id for m in result] == [2]


def test_base_applies_trigger_override(base):
    [msg] = base([template()], [config(trigger_override=({"offset_minutes": 120},))])
    assert msg.send_time == NOW + timedelta(minutes=120)


@pytest.mark.xfail(strict=True, raises=(TypeError, KeyError),
                   reason="APP BUG: trigger_override is indexed as a list, but the column is "
                          "nullable and documented as a dict")
@pytest.mark.parametrize("override", [None, {"offset_minutes": 120}])
def test_base_accepts_null_or_dict_override(base, override):
    assert len(base([template()], [config(trigger_override=override)])) == 1


def test_base_multiple_triggers_sorted_by_time(base):
    triggers = [{"anchor": "BOOKING_CONFIRMED", "offset_minutes": m} for m in (90, 30)]
    result = base([template(trigger_config=triggers)])
    assert [m.send_time for m in result] == [NOW + timedelta(minutes=m) for m in (30, 90)]


def test_base_drops_times_in_the_past(base, engine, monkeypatch):
    monkeypatch.setattr(engine, "compute_send_time", lambda *a: [
        NOW - timedelta(seconds=1), None, "not a date", "2026-01-02T08:00:00", NOW])
    result = base([template()])
    assert [m.send_time for m in result] == [NOW, datetime(2026, 1, 2, 8, 0)]


def test_base_merges_service_messages(base, engine):
    extra = SimpleNamespace(template_id=9, send_time=NOW + timedelta(minutes=5))
    no_time = SimpleNamespace(template_id=10, send_time=None)
    base.services.return_value = [extra, no_time]
    assert [m.template_id for m in base([template()])] == [9, 1]


# --- generate_scenarios ----------------------------------------------------
def test_generate_spaces_out_messages(base, engine):
    result = engine.generate_scenarios(None, booking(), [template(1), template(2)], [], [])
    times = sorted(m.send_time for m in result)
    assert times[1] - times[0] >= timedelta(minutes=5)


@pytest.mark.xfail(strict=True, reason="APP BUG: generate_scenarios ignores the hotel's "
                                       "quiet hours / interval and always uses the defaults")
def test_generate_uses_hotel_anti_spam_config(base, engine, monkeypatch):
    hotel = {"quiet_hours_start": 6.0, "quiet_hours_end": 22.5,
             "min_interval_minutes": 60, "buffer_days": 30}
    monkeypatch.setattr(engine, "get_hotel_anti_spam_config", lambda db, hid: hotel)
    result = engine.generate_scenarios(None, booking(), [template(1), template(2)], [], [])
    times = sorted(m.send_time for m in result)
    assert times[1] - times[0] >= timedelta(minutes=60)


# --- ai_generate_scenarios -------------------------------------------------
@pytest.fixture
def ai(base, engine, monkeypatch, session):
    def run(plan, templates=None):
        monkeypatch.setattr(engine.LLMStrategyPlanner, "plan", lambda self, b, p: plan)
        monkeypatch.setattr(engine, "build_plan_prompt", lambda *a: "prompt")
        return engine.ai_generate_scenarios(
            session, booking(), templates or [template(1), template(2, priority=5)], [], [])
    return run


def at(hours):
    return (NOW + timedelta(hours=hours)).isoformat()


def test_ai_uses_planned_time(ai):
    [msg] = ai([{"template_id": 1, "send_time": at(3)}])
    assert (msg.template_id, msg.send_time) == (1, NOW + timedelta(hours=3))
    assert msg.ai_score is not None


def test_ai_clones_message_for_list_of_times(ai):
    result = ai([{"template_id": 1, "send_time": [at(3), at(5), at(-1), "bad"]}])
    assert [m.send_time for m in result] == [NOW + timedelta(hours=h) for h in (3, 5)]


@pytest.mark.parametrize("plan", [
    [], None,
    [{"template_id": 99, "send_time": at(3)}],
    [{"template_id": 1, "send_time": None}],
    [{"template_id": 1, "send_time": at(-1)}],
    [{"template_id": 1, "send_time": "bad"}],
    [{"template_id": 1, "send_time": 123}],
])
def test_ai_falls_back_to_static_schedule(ai, plan):
    assert {m.template_id for m in ai(plan)} == {1, 2}


def test_ai_history_is_sent_messages_of_this_booking(ai, engine, monkeypatch, session, fake_db):
    tpl = fake_db.ScenarioTemplate(id=1, code="T1")
    session.add(tpl)
    for ref, status, tpl_id in [("B1", "SENT", 1), ("B1", "PENDING", 1), ("B2", "SENT", 1),
                                ("B1", "SENT", None)]:
        session.add(fake_db.MessageQueue(booking_ref=ref, status=status, template_id=tpl_id))
    session.commit()
    score = Mock(side_effect=lambda msgs, history, *a: msgs)
    monkeypatch.setattr(engine, "score_messages", score)
    ai([])
    [job] = score.call_args.args[1]
    assert (job.booking_ref, job.status, job.template_id) == ("B1", "SENT", 1)


# --- service_scenario_for_booking ------------------------------------------
def service(id=1, **overrides):
    return {"id": id, "serviceName": f" Dịch vụ {id} ", "basePrice": 100, "currency": "VND",
            "images": [{"url": f"http://img/{id}", "title": f"Ảnh {id}"}], **overrides}


@pytest.fixture
def upsell(engine, monkeypatch):
    def run(services, tpl=None, templates=None, times=NOW + timedelta(hours=1)):
        tpl = tpl or template(creative_context={"key_points": ["k"], "example_wording": "w"})
        found = [tpl] if templates is None else templates
        monkeypatch.setattr(engine, "fetch_services_by_booking", lambda ref: services)
        monkeypatch.setattr(engine, "get_hotel_anti_spam_config", lambda db, hid: {})
        monkeypatch.setattr(engine, "load_templates", lambda *a, **k: found)
        monkeypatch.setattr(engine, "compute_send_time", lambda *a: times)
        matcher = Mock()
        matcher.match_services.side_effect = lambda svcs: {"SALE_SPA": svcs}
        monkeypatch.setattr(engine, "ServiceScenarioMatcher", lambda templates: matcher)
        return engine.service_scenario_for_booking(Mock(), booking(), 1)
    return run


def test_upsell_skips_services_without_price(upsell):
    assert upsell([service(currency=None), service(basePrice=None)]) == []


def test_upsell_creative_content(upsell):
    [msg] = upsell([service(1), service(2, basePrice=None), service(3)])
    assert msg.send_time == NOW + timedelta(hours=1)
    assert [g["id"] for g in msg.creative["goal"]] == [1, 3]
    assert msg.creative["goal"][0]["serviceName"] == "Dịch vụ 1"
    assert "goal" in msg.creative["goal"][0] and "goal" not in msg.creative["goal"][1]
    assert msg.creative["key_points"] == ["k"]
    assert msg.creative["example_wording"] == "w"


@pytest.mark.parametrize(("count", "titles"), [
    (1, ["Chi tiết Dịch vụ 1", "Đặt dịch vụ Dịch vụ 1"]),
    (2, ["Chi tiết Dịch vụ 1", "Chi tiết Dịch vụ 2", "Đặt dịch vụ Dịch vụ 1"]),
    (4, ["Chi tiết Dịch vụ 1", "Chi tiết Dịch vụ 2", "Chi tiết Dịch vụ 3"]),
])
def test_upsell_has_at_most_three_buttons_per_channel(upsell, count, titles):
    [msg] = upsell([service(i) for i in range(1, count + 1)])
    buttons = msg.creative["button"]
    for channel in ("zalo", "facebook", "webchat"):
        assert [b["title"] for b in buttons[channel]] == titles
    assert len(buttons["whatsapp"]) == len(titles)
    assert {b["type"] for b in buttons["facebook"]} == {"postback"}


def test_upsell_images_use_channel_format(upsell):
    [msg] = upsell([service(1)])
    images = msg.creative["image_url"]
    assert images["facebook"]["elements"] == [{"title": "Ảnh 1", "image_url": "http://img/1"}]
    for channel in ("zalo", "whatsapp", "webchat"):
        assert images[channel]["elements"] == [
            {"url": "http://img/1", "media_type": "image", "title": "Ảnh 1"}]


@pytest.mark.parametrize("templates", [[], [None]])
def test_upsell_without_template(upsell, templates):
    assert upsell([service()], templates=templates) == []


@pytest.mark.parametrize(("times", "expected"), [
    (None, []),
    (NOW - timedelta(minutes=1), []),
    ((NOW - timedelta(minutes=1)).isoformat(), []),
    ("bad", []),
    ([NOW - timedelta(minutes=1), NOW + timedelta(hours=2)], [NOW + timedelta(hours=2)]),
    ([at(-1), "bad", at(3)], [NOW + timedelta(hours=3)]),
])
def test_upsell_send_times(upsell, times, expected):
    assert [m.send_time for m in upsell([service()], times=times)] == expected


def test_upsell_commits_session(upsell, engine, monkeypatch):
    db = Mock()
    upsell([service()])
    engine.service_scenario_for_booking(db, booking(), 1)
    db.commit.assert_called_once()
