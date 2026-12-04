import json
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest
import requests


@pytest.fixture
def ctm(load_app_module):
    return load_app_module("channel_template_manager")


@pytest.fixture
def meta(ctm, monkeypatch, http_response):
    """meta("get", body, status) stubs one HTTP verb of the Graph API."""
    def install(verb, *args, error=None, **kwargs):
        call = Mock(side_effect=error) if error else Mock(return_value=http_response(*args, **kwargs))
        monkeypatch.setattr(ctm.requests, verb, call)
        return call
    return install


# --- placeholders / rendering ----------------------------------------------
@pytest.mark.parametrize(("text", "name"), [
    ("Hi {{name}}", "name"), ("Hi {{ name }}", "name"), ("{{a}} and {{a}}", "a"),
])
def test_single_placeholder(ctm, text, name):
    assert ctm.extract_single_placeholder(text) == (name, None)


@pytest.mark.parametrize("text", ["", None, "no variable", "{name}", "{{a}} {{b}}", "{{a b}}"])
def test_invalid_placeholder(ctm, text):
    name, error = ctm.extract_single_placeholder(text)
    assert name is None and error


def graph_template(ctm, **overrides):
    """What Meta returns for the default template."""
    return {
        "id": "M1", "name": ctm.TEMPLATE_NAME, "language": ctm.TEMPLATE_LANGUAGE,
        "category": ctm.TEMPLATE_CATEGORY, "status": "APPROVED",
        "components": [{"type": "BODY", "text": ctm.TEMPLATE_BODY_TEXT, "example": {
            "body_text_named_params": [{"param_name": ctm.TEMPLATE_PARAM_NAME}]}}],
        **overrides,
    }


def test_extract_info_from_both_formats(ctm):
    assert ctm.extract_template_info({"param_name": "p", "body_text": "{{p}}"}) == ("p", "{{p}}")
    assert ctm.extract_template_info(graph_template(ctm)) == (
        ctm.TEMPLATE_PARAM_NAME, ctm.TEMPLATE_BODY_TEXT)


@pytest.mark.parametrize("config", [
    None, "text", {}, {"components": [{"type": "HEADER"}]}, {"components": [{"type": "BODY"}]},
])
def test_extract_info_missing(ctm, config):
    assert ctm.extract_template_info(config) == (None, None)


def test_render(ctm):
    config = {"param_name": "p", "body_text": "A {{p}} B {{p}}"}
    assert ctm.render_utility_message(config, "x") == ("A x B x", None)


@pytest.mark.parametrize("config", [
    None, {"param_name": "p", "body_text": ""}, {"param_name": None, "body_text": "{{p}}"},
    {"param_name": "q", "body_text": "{{p}}"},
])
def test_render_errors(ctm, config):
    text, error = ctm.render_utility_message(config, "x")
    assert text is None and error


@pytest.mark.xfail(strict=True, reason="APP BUG: '{{ name }}' is accepted on creation "
                                       "but cannot be rendered")
def test_render_accepts_every_placeholder_form_that_validates(ctm):
    body = "Hi {{ name }}"
    name, _ = ctm.extract_single_placeholder(body)
    assert ctm.render_utility_message({"param_name": name, "body_text": body}, "An")[0] == "Hi An"


# --- validate_template -----------------------------------------------------
def test_validate_accepts_default(ctm):
    assert ctm.validate_template(graph_template(ctm)) is True


@pytest.mark.parametrize("change", [
    {"name": "x"}, {"language": "en"}, {"category": "MARKETING"}, {"components": []},
    {"components": [{"type": "BODY", "text": "other"}]},
])
def test_validate_rejects(ctm, change):
    assert ctm.validate_template(graph_template(ctm, **change)) is False


@pytest.mark.parametrize("params", [[], [{"param_name": "x"}]])
def test_validate_rejects_wrong_params(ctm, params):
    body = {"type": "BODY", "text": ctm.TEMPLATE_BODY_TEXT,
            "example": {"body_text_named_params": params}}
    assert ctm.validate_template(graph_template(ctm, components=[body])) is False


# --- Graph API calls -------------------------------------------------------
def test_get_template_found(ctm, meta):
    call = meta("get", {"data": [{"id": "1"}, {"id": "2"}]})
    assert ctm.get_template("PAGE", "TOKEN", "tpl") == (True, {"id": "1"}, None)
    assert call.call_args.args[0].endswith("/PAGE/message_templates")
    assert call.call_args.kwargs["params"] == {"name": "tpl", "access_token": "TOKEN"}


def test_get_template_not_found(ctm, meta):
    meta("get", {"data": []})
    assert ctm.get_template("P", "T") == (False, None, None)


@pytest.mark.parametrize(("body", "error"), [
    ({"error": {"message": "bad token"}}, "bad token"), ({}, "HTTP 400"),
])
def test_get_template_api_error(ctm, meta, body, error):
    meta("get", body, 400)
    assert ctm.get_template("P", "T") == (False, None, error)


@pytest.mark.parametrize("failure", [
    {"error": requests.ConnectionError("down")}, {"text": "<html>", "status": 502},
])
def test_get_template_transport_error(ctm, meta, failure):
    meta("get", **failure)
    ok, data, error = ctm.get_template("P", "T")
    assert (ok, data) == (False, None) and error


def test_delete_template(ctm, meta):
    meta("delete", {"success": True})
    assert ctm.delete_template("P", "T") == (True, None)
    meta("delete", {"error": {"message": "nope"}}, 400)
    assert ctm.delete_template("P", "T") == (False, "nope")
    meta("delete", error=requests.Timeout("slow"))
    assert ctm.delete_template("P", "T") == (False, "slow")


def test_create_template_payload(ctm, meta):
    call = meta("post", {"id": "M1"})
    result = ctm.create_template("P", "T", "tpl", "en", "UTILITY", "Hi {{p}}", "p", "An")
    assert result == (True, {"id": "M1"}, None, False)
    body = call.call_args.kwargs["json"]
    assert (body["name"], body["language"], body["parameter_format"]) == ("tpl", "en", "NAMED")
    assert body["components"][0]["text"] == "Hi {{p}}"
    assert body["components"][0]["example"]["body_text_named_params"] == [
        {"param_name": "p", "example": "An"}]


def test_create_template_error_details(ctm, meta):
    body = {"error": {"message": "Fatal", "error_user_title": "Title", "error_user_msg": "Msg",
                      "code": 100, "error_subcode": 33, "fbtrace_id": "abc"}}
    meta("post", body, 400)
    ok, data, error, timeout = ctm.create_template("P", "T")
    assert (ok, data, timeout) == (False, body, False)
    assert error == "Fatal (Title; Msg; code=100; error_subcode=33; fbtrace_id=abc)"


def test_create_template_error_without_details(ctm, meta):
    meta("post", {}, 500)
    assert ctm.create_template("P", "T")[2] == "HTTP 500"


@pytest.mark.parametrize(("error", "is_timeout"), [
    (requests.Timeout("slow"), True), (requests.ConnectionError("down"), False),
])
def test_create_template_timeout_is_distinguished(ctm, meta, error, is_timeout):
    meta("post", error=error)
    ok, data, message, timeout = ctm.create_template("P", "T")
    assert (ok, data, timeout) == (False, None, is_timeout) and message


# --- database helpers ------------------------------------------------------
@pytest.fixture
def add_channel(fake_db, session):
    def add(uid="OA", **fields):
        channel = fake_db.FacebookChannel(
            channel_uid=uid, **{"page_id": "P", "access_token": "T", **fields})
        session.add(channel)
        session.commit()
        return channel
    return add


@pytest.fixture
def add_template(fake_db, session):
    def add(channel, **fields):
        tpl = fake_db.FacebookUtilityTemplate(channel_id=channel.id, **{
            "template_name": "tpl", "status": "APPROVED", "is_active": True, **fields})
        session.add(tpl)
        session.commit()
        return tpl
    return add


@pytest.fixture
def bind(fake_db, session):
    def add(channel, tpl, code="S1", language="vi", **fields):
        session.add(fake_db.ScenarioUtilityTemplate(
            scenario_code=code, language=language, channel_id=channel.id,
            utility_template_id=tpl.id, **fields))
        session.commit()
    return add


def lookup(ctm, session, code="S1", language="vi", uid="OA"):
    return ctm.get_scenario_channel_template(session, uid, code, language)


def test_lookup_prefers_binding(ctm, session, add_channel, add_template, bind):
    channel = add_channel()
    bound = add_template(channel, is_active=False)
    add_template(channel)
    bind(channel, bound)
    assert lookup(ctm, session) == (bound, "binding")


@pytest.mark.parametrize("query", [
    {"code": "S2"}, {"language": "en"}, {"code": None}, {"language": None},
])
def test_lookup_falls_back_without_matching_binding(ctm, session, add_channel, add_template, bind, query):
    channel = add_channel()
    default = add_template(channel)
    bind(channel, add_template(channel, is_active=False))
    assert lookup(ctm, session, **query) == (default, "default_active")


def test_lookup_ignores_disabled_binding(ctm, session, add_channel, add_template, bind):
    channel = add_channel()
    default = add_template(channel)
    bind(channel, add_template(channel, is_active=False), is_active=False)
    assert lookup(ctm, session) == (default, "default_active")


def test_lookup_ignores_unapproved_bound_template(ctm, session, add_channel, add_template, bind):
    channel = add_channel()
    default = add_template(channel)
    bind(channel, add_template(channel, status="REJECTED"))
    assert lookup(ctm, session) == (default, "default_active")


def test_lookup_never_uses_another_channel(ctm, session, add_channel, add_template, bind):
    other = add_channel("OTHER")
    bind(other, add_template(other))
    add_channel("OA")
    assert lookup(ctm, session) == (None, None)


@pytest.mark.parametrize("fields", [{"is_active": False}, {"status": "PENDING"}])
def test_lookup_default_must_be_active_and_approved(ctm, session, add_channel, add_template, fields):
    add_template(add_channel(), **fields)
    assert lookup(ctm, session) == (None, None)


def test_lookup_default_is_most_recent(ctm, session, add_channel, add_template):
    channel = add_channel()
    newest = add_template(channel, updated_at=datetime(2026, 1, 2))
    add_template(channel, updated_at=datetime(2026, 1, 1))
    assert lookup(ctm, session) == (newest, "default_active")


def test_upsert_channel_creates_then_updates(ctm, session):
    created = ctm._upsert_channel(session, "OA", "P", "A", "T")
    updated = ctm._upsert_channel(session, "OA", "P2", None, None)
    assert updated is created
    # empty values must not wipe stored credentials
    assert (created.page_id, created.app_id, created.access_token) == ("P2", "A", "T")
    renewed = ctm._upsert_channel(session, "OA", None, "A2", "T2")
    assert (renewed.page_id, renewed.app_id, renewed.access_token) == ("P2", "A2", "T2")


def test_log_to_db(ctm, session, fake_db):
    result = {"page_id": "P", "template_name": "tpl", "template_id": "M1", "status": "APPROVED"}
    tpl_id = ctm._log_to_db("OA", result, {"id": "M1"}, "T", is_active=True)
    tpl = session.get(fake_db.FacebookUtilityTemplate, tpl_id)
    assert (tpl.channel.channel_uid, tpl.meta_template_id, tpl.is_active) == ("OA", "M1", True)
    assert json.loads(tpl.raw_response) == {"id": "M1"}


def test_log_to_db_failure_returns_none(ctm, fake_db, monkeypatch):
    db = Mock()
    db.query.side_effect = RuntimeError("db down")
    monkeypatch.setattr(fake_db, "SessionLocal", lambda: db)
    assert ctm._log_to_db("OA", {"status": "FAILED"}, None) is None
    db.rollback.assert_called_once()
    db.close.assert_called_once()


# --- process_channel_template ----------------------------------------------
@pytest.fixture
def graph(ctm, monkeypatch):
    """Stub the three Graph API wrappers; returns the DB log mock."""
    def install(get=(False, None, None), delete=(True, None),
                create=(True, {"id": "NEW", "status": "APPROVED"}, None, False)):
        stubs = {}
        for name, value in [("get_template", get), ("delete_template", delete),
                            ("create_template", create)]:
            stubs[name] = Mock(side_effect=value) if isinstance(value, Exception) else Mock(return_value=value)
            monkeypatch.setattr(ctm, name, stubs[name])
        stubs["log"] = Mock(return_value=77)
        monkeypatch.setattr(ctm, "_log_to_db", stubs["log"])
        return stubs
    return install


def process(ctm):
    return ctm.process_channel_template("OA", "P", "T", Mock())


def test_process_keeps_valid_template(ctm, graph):
    stubs = graph(get=(True, graph_template(ctm), None))
    result = process(ctm)
    assert (result["status"], result["action_taken"]) == ("APPROVED", "template_already_valid")
    stubs["create_template"].assert_not_called()
    assert stubs["log"].call_args.kwargs["is_active"] is True


def test_process_replaces_invalid_template(ctm, graph):
    stubs = graph(get=(True, graph_template(ctm, language="en"), None))
    result = process(ctm)
    assert (result["template_id"], result["action_taken"]) == ("NEW", "deleted_invalid_template")
    stubs["delete_template"].assert_called_once()


def test_process_creates_missing_template(ctm, graph):
    stubs = graph()
    result = process(ctm)
    assert (result["status"], result["template_id"]) == ("APPROVED", "NEW")
    stubs["delete_template"].assert_not_called()


@pytest.mark.parametrize(("stub", "status", "fragment"), [
    ({"get": (False, None, "bad token")}, "FAILED", "GET template failed: bad token"),
    ({"create": (False, {}, "nope", False)}, "FAILED", "POST template failed: nope"),
    ({"create": (False, None, "slow", True)}, "PENDING", "POST template failed: slow"),
    ({"get": RuntimeError("boom")}, "FAILED", "Unexpected error: boom"),
])
def test_process_failures_are_logged_inactive(ctm, graph, stub, status, fragment):
    stubs = graph(**stub)
    result = process(ctm)
    assert (result["status"], result["error"]) == (status, fragment)
    assert stubs["log"].call_args.kwargs["is_active"] is False


def test_process_delete_failure_stops(ctm, graph):
    stubs = graph(get=(True, graph_template(ctm, language="en"), None), delete=(False, "locked"))
    assert process(ctm)["error"] == "DELETE template failed: locked"
    stubs["create_template"].assert_not_called()


@pytest.mark.xfail(strict=True, reason="APP BUG: the status returned by Meta is ignored, so a "
                                       "template that is still PENDING is stored as APPROVED")
@pytest.mark.parametrize("case", ["created", "already_exists"])
def test_process_keeps_meta_status(ctm, graph, case):
    if case == "created":
        graph(create=(True, {"id": "NEW", "status": "PENDING"}, None, False))
    else:
        graph(get=(True, graph_template(ctm, status="PENDING"), None))
    assert process(ctm)["status"] == "PENDING"


# --- create_channel_template_manual ----------------------------------------
def manual(ctm, body_text="Hi {{p}}", **kwargs):
    return ctm.create_channel_template_manual(
        "OA", "P", "T", Mock(), template_name="tpl", body_text=body_text, **kwargs)


@pytest.mark.parametrize("set_active", [True, False])
def test_manual_success(ctm, graph, set_active):
    stubs = graph(create=(True, {"id": "NEW", "status": "PENDING"}, None, False))
    result = manual(ctm, set_active=set_active)
    assert (result["status"], result["template_id"]) == ("PENDING", "NEW")
    assert (result["is_active"], result["db_template_id"]) == (set_active, 77)
    assert result["template_config"]["param_name"] == "p"
    assert stubs["log"].call_args.kwargs["is_active"] is set_active


@pytest.mark.parametrize("body", ["", "none", "{{a}} {{b}}"])
def test_manual_bad_body_never_calls_meta(ctm, graph, body):
    stubs = graph()
    result = manual(ctm, body)
    assert result["status"] == "FAILED" and result["error"]
    stubs["get_template"].assert_not_called()
    stubs["create_template"].assert_not_called()


@pytest.mark.parametrize("get", [(True, {"id": "OLD"}, None), (False, None, "bad token")])
def test_manual_stops_when_name_taken_or_unknown(ctm, graph, get):
    stubs = graph(get=get)
    result = manual(ctm)
    assert result["status"] == "FAILED" and result["error"]
    stubs["create_template"].assert_not_called()


def test_manual_rejected_by_meta(ctm, graph):
    graph(create=(True, {"id": "N", "status": "REJECTED", "rejection_reason": "R",
                         "specific_rejection_reason": "S"}, None, False))
    result = manual(ctm)
    assert (result["status"], result["error"]) == ("REJECTED", "Meta từ chối mẫu: R (S)")


@pytest.mark.parametrize(("is_timeout", "status"), [(True, "PENDING"), (False, "FAILED")])
def test_manual_create_failure(ctm, graph, is_timeout, status):
    graph(create=(False, None, "err", is_timeout))
    result = manual(ctm)
    assert (result["status"], result["error"], result["is_active"]) == (status, "err", False)


# --- synchronisation -------------------------------------------------------
@pytest.fixture
def pending(add_channel, add_template):
    return add_template(add_channel(), status="PENDING", error="old")


def sync(ctm, monkeypatch, session, tpl, reply):
    get = Mock(return_value=reply)
    monkeypatch.setattr(ctm, "get_template", get)
    return ctm.sync_single_template(session, tpl), get


def test_sync_approved(ctm, monkeypatch, session, pending):
    detail, get = sync(ctm, monkeypatch, session, pending, (True, {"id": "M1", "status": "APPROVED"}, None))
    assert (detail["old_status"], detail["new_status"], detail["updated"]) == ("PENDING", "APPROVED", True)
    assert (pending.status, pending.meta_template_id, pending.error) == ("APPROVED", "M1", None)
    get.assert_called_once_with("P", "T", "tpl")


@pytest.mark.parametrize(("specific", "error"), [
    (None, "Meta từ chối mẫu: R"), ("S", "Meta từ chối mẫu: R (S)"),
])
def test_sync_rejected(ctm, monkeypatch, session, pending, specific, error):
    data = {"id": "M1", "status": "REJECTED", "rejection_reason": "R",
            "specific_rejection_reason": specific}
    sync(ctm, monkeypatch, session, pending, (True, data, None))
    assert (pending.status, pending.error) == ("REJECTED", error)


def test_sync_keeps_manual_config(ctm, monkeypatch, session, pending):
    pending.template_config = {"param_name": "p", "body_text": "{{p}}"}
    data = {"id": "M1", "status": "APPROVED"}
    sync(ctm, monkeypatch, session, pending, (True, data, None))
    assert pending.template_config == {"param_name": "p", "body_text": "{{p}}", "graph_response": data}


def test_sync_unchanged_or_missing(ctm, monkeypatch, session, pending):
    for reply in [(True, {"status": "PENDING"}, None), (False, None, None)]:
        detail, _ = sync(ctm, monkeypatch, session, pending, reply)
        assert (detail["updated"], detail["error"], pending.status) == (False, None, "PENDING")


def test_sync_api_error(ctm, monkeypatch, session, pending):
    detail, _ = sync(ctm, monkeypatch, session, pending, (False, None, "bad token"))
    assert "bad token" in detail["error"]
    assert pending.status == "PENDING"


@pytest.mark.parametrize("missing", ["page_id", "access_token"])
def test_sync_without_credentials(ctm, monkeypatch, session, pending, missing):
    setattr(pending.channel, missing, None)
    detail, get = sync(ctm, monkeypatch, session, pending, None)
    assert detail["error"]
    get.assert_not_called()


@pytest.fixture
def batch(ctm, monkeypatch):
    def detail(db, tpl):
        return {"template_id": tpl.id, "updated": tpl.template_name == "ok",
                "error": "x" if tpl.template_name == "bad" else None}
    monkeypatch.setattr(ctm, "sync_single_template", detail)
    return ctm.sync_pending_templates


def test_batch_only_checks_pending_and_logs_totals(batch, session, fake_db, add_channel, add_template):
    channel = add_channel()
    for name in ("ok", "ok", "bad", "same"):
        add_template(channel, template_name=name, status="PENDING")
    add_template(channel, status="APPROVED")
    result = batch(session, triggered_by="api")
    assert (result["total_checked"], result["total_updated"], result["total_errors"]) == (4, 2, 1)
    log = session.get(fake_db.TemplateSyncLog, result["sync_log_id"])
    assert (log.run_type, log.triggered_by, log.total_checked) == ("MANUAL", "api", 4)
    assert len(log.details) == 4


def test_batch_max_age(batch, session, add_channel, add_template):
    channel = add_channel()
    fresh = add_template(channel, status="PENDING")
    add_template(channel, status="PENDING", created_at=datetime.now() - timedelta(hours=25))
    result = batch(session, max_age_hours=24)
    assert [d["template_id"] for d in result["details"]] == [fresh.id]


def test_batch_explicit_ids_ignore_status_and_age(batch, session, add_channel, add_template):
    channel = add_channel()
    chosen = add_template(channel, status="APPROVED", created_at=datetime(2020, 1, 1))
    add_template(channel, status="PENDING")
    result = batch(session, template_ids=[chosen.id], max_age_hours=1)
    assert [d["template_id"] for d in result["details"]] == [chosen.id]
