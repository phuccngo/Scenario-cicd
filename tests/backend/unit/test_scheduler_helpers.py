"""Small helpers of scheduler.py. Payload building and run_scheduler are not covered."""
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from send_errors import NonRetryableSendError, RetryableSendError


@pytest.fixture
def scheduler(load_app_module, monkeypatch):
    module = load_app_module("scheduler")
    monkeypatch.setattr(module, "log_send_message", Mock())
    monkeypatch.setattr(module, "log_message_send", Mock())
    return module


def test_import_requires_pms_base(load_app_module, monkeypatch):
    monkeypatch.delenv("PMS_API_BASE")
    with pytest.raises(ValueError):
        load_app_module("scheduler")


# --- values ----------------------------------------------------------------
@pytest.mark.parametrize(("value", "expected"), [
    (5, 5), ("5", 5), ("1200000.00", 1200000), (1.9, 1), (None, 0), ("abc", 0), ("", 0), ([], 0),
])
def test_to_int(scheduler, value, expected):
    assert scheduler._to_int(value) == expected


def test_to_int_custom_default(scheduler):
    assert scheduler._to_int("abc", default=-1) == -1


@pytest.mark.parametrize(("value", "expected"), [
    ("2026-05-10", "10/05/2026"),
    ("2026-05-10T14:00:00Z", "21:00 10/05/2026"),
    ("2026-05-10T20:00:00Z", "03:00 11/05/2026"),
    ("2026-05-10T14:00:00+07:00", "14:00 10/05/2026"),
    ("Deluxe", "Deluxe"), ("", ""),
    (1200000, "1,200,000"), (1234.6, "1,235"), (0, "0"),
    (None, "None"),
])
def test_format_value(scheduler, value, expected):
    assert scheduler.format_value_for_template(value) == expected


@pytest.mark.xfail(strict=True, reason="APP BUG: the time is dropped when date and time are "
                                       "separated by a space instead of 'T'")
def test_format_value_keeps_time_after_space(scheduler):
    result = scheduler.format_value_for_template("2026-05-10 14:00:00+07:00")
    assert result == "14:00 10/05/2026"


# --- salutations -----------------------------------------------------------
@pytest.mark.parametrize(("value", "expected"), [
    (" anh ", "anh"), ("anh / chị", "anh/chị"), ("", "D"), (None, "D"), ("   ", "D"),
])
def test_clean_salutation(scheduler, value, expected):
    assert scheduler._clean_salutation(value, "D") == expected


@pytest.mark.parametrize(("value", "capitalize", "preserve", "expected"), [
    ("anh/chị", True, False, "Anh/Chị"), ("Anh/Chị", False, False, "anh/chị"),
    ("em", True, False, "Em"), ("mr./ms.", False, False, "Mr./Ms."),
    ("I", False, True, "I"), ("i", True, True, "I"),
    ("anh/", True, False, "Anh/"), ("", True, False, ""), (None, True, False, None),
])
def test_case_salutation(scheduler, value, capitalize, preserve, expected):
    assert scheduler._case_salutation(value, capitalize, preserve) == expected


@pytest.mark.parametrize(("text", "expected"), [
    ("X", True), ("  X", True), ("😀 X", True), ("Xin chào. X", True), ("Ok! 🎉 X", True),
    ("Sao? X", True), ("dòng\nX", True), ("chào X", False), ("chào, X", False),
])
def test_should_capitalize(scheduler, text, expected):
    assert scheduler._should_capitalize_at(text, text.index("X", len(text) - 1)) is expected


@pytest.mark.parametrize(("char", "expected"), [
    ("😀", True), ("🚀", True), ("☀", True), ("✅", True), ("a", False), ("ệ", False), ("", False),
])
def test_is_emoji(scheduler, char, expected):
    assert scheduler.is_emoji(char) is expected


# --- language --------------------------------------------------------------
@pytest.mark.parametrize(("value", "expected"), [
    ("vi", "vi"), ("VN", "vi"), ("en-US", "en"), ("en_GB", "en"), ("zh_TW", "zh"), ("zh-CN", "zh"),
    ("kr", "ko"), ("jp", "ja"), ("French", "fr"), (" Thai ", "th"), ("es-MX", "es"), ("ru", "ru"),
    ("de", None), ("xx", None), ("", None), (None, None),
])
def test_normalize_language(scheduler, value, expected):
    assert scheduler.normalize_language(value) == expected


@pytest.mark.parametrize(("value", "expected"), [
    ("en", "English (en)"), (" VI ", "Vietnamese (vi)"), ("de", "de"),
    ("", "Vietnamese (vi)"), (None, "Vietnamese (vi)"),
])
def test_language_label(scheduler, value, expected):
    assert scheduler._language_label(value) == expected


def test_fill_language_placeholder(scheduler):
    fill = scheduler._fill_language_placeholder
    assert fill("in {{language}}", "en") == "in English (en)"
    assert fill(["{{language}}", ["{{language}}"], 5], "en") == ["English (en)", ["English (en)"], 5]
    assert fill(None, "en") is None


@pytest.mark.parametrize("data", [None, {}, {"customer_id": None}])
def test_fallback_language_without_guest(scheduler, data):
    assert scheduler._fallback_language(Mock(), Mock(), None, data) is None


def test_fallback_language_asks_pms(scheduler, monkeypatch):
    get = Mock(return_value="en-US")
    monkeypatch.setattr(scheduler, "get_language", get)
    job = SimpleNamespace(template_id=1, hotel_id=2, booking_ref="B1")
    db = MagicMock()
    assert scheduler._fallback_language(db, job, None, {"customer_id": 7, "channel": "zalo"}) == "en"
    assert get.call_args.args == ("7",)
    assert get.call_args.kwargs["channel"] == "zalo"
    db.commit.assert_called_once()  # transaction released before the HTTP call


# --- send results ----------------------------------------------------------
def test_successful_result_does_not_raise(scheduler):
    scheduler._raise_for_failed_result({"success": True}, "x")


@pytest.mark.parametrize(("result", "error"), [
    ({"success": False, "retryable": False}, NonRetryableSendError),
    ({"success": False, "retryable": True}, RetryableSendError),
    ({"success": False}, RetryableSendError),
    ({}, RetryableSendError),
])
def test_failed_result_raises_typed_error(scheduler, result, error):
    with pytest.raises(error):
        scheduler._raise_for_failed_result({**result, "error": "e", "method": "n8n"}, "x")


@pytest.mark.parametrize("results", [None, [], [{"ok": 1}]])
def test_no_channel_failed(scheduler, results):
    scheduler._raise_if_all_failed(results)
    scheduler.log_send_message.assert_not_called()


@pytest.mark.parametrize(("errors", "expected"), [
    ([NonRetryableSendError("a")], NonRetryableSendError),
    ([NonRetryableSendError("a"), NonRetryableSendError("b")], NonRetryableSendError),
    ([NonRetryableSendError("a"), RetryableSendError("b")], RetryableSendError),
])
def test_all_channels_failed(scheduler, errors, expected):
    with pytest.raises(expected):
        scheduler._raise_if_all_failed(errors, 1)


def test_partial_failure_is_only_logged(scheduler):
    # Retrying would send duplicates to the channel that succeeded.
    scheduler._raise_if_all_failed([{"ok": 1}, RetryableSendError("x")], 1)
    scheduler.log_send_message.assert_called_once()


def test_mark_job_rolls_back_first(scheduler):
    db, job = Mock(), SimpleNamespace(status="PROCESSING")
    scheduler._mark_job(db, job, "FAILED")
    assert job.status == "FAILED"
    assert [c[0] for c in db.method_calls] == ["rollback", "commit"]


def test_mark_job_never_raises(scheduler):
    db = Mock()
    db.rollback.side_effect = db.commit.side_effect = RuntimeError("db down")
    scheduler._mark_job(db, SimpleNamespace(status="PROCESSING"), "FAILED")


# --- images ----------------------------------------------------------------
def test_event_images_only_for_listed_templates(scheduler):
    data = {"hotel_images": [{"url": " http://a ", "title": "A"}, {"url": ""}, "bad", {"url": "http://b"}]}
    assert scheduler.get_event_images("STY_WELCOME_MSG", data) == [
        {"url": "http://a", "title": "A"}, {"url": "http://b", "title": ""}]
    assert scheduler.get_event_images("OTHER", data) == []
    assert scheduler.get_event_images(None, data) == []


@pytest.mark.parametrize("data", [None, {}, {"hotel_images": None}])
def test_event_images_missing(scheduler, data):
    assert scheduler.get_event_images("STY_WELCOME_MSG", data) == []


def test_event_images_are_limited(scheduler):
    data = {"hotel_images": [{"url": f"http://{i}"} for i in range(15)]}
    assert len(scheduler.get_event_images("STY_WELCOME_MSG", data)) == 10


@pytest.mark.parametrize(("channel", "element"), [
    ("facebook", {"title": "A", "image_url": "u"}),
    ("zalo", {"url": "u", "media_type": "image", "title": "A"}),
    ("whatsapp", {"url": "u", "media_type": "image", "title": "A"}),
    ("webchat", {"url": "u", "media_type": "image", "title": "A"}),
])
def test_hotel_images_payload(scheduler, channel, element):
    payload = scheduler.build_hotel_images_payload(channel, [{"url": "u", "title": "A"}])
    assert payload == {"template_type": "media", "elements": [element]}


def test_hotel_images_payload_empty(scheduler):
    assert scheduler.build_hotel_images_payload("zalo", []) is None


# --- customer-stage --------------------------------------------------------
DEFAULTS = {"customer_salutation": "anh/chị", "bot_salutation": "em", "language": None}
JOB = SimpleNamespace(hotel_id=1, booking_ref="B1", template=SimpleNamespace(code="T1"))


@pytest.fixture
def stage(scheduler, monkeypatch, http_response):
    def call(*args, error=None, ids=("U1", "zalo", "OA"), **kwargs):
        get = Mock(side_effect=error) if error else Mock(return_value=http_response(*args, **kwargs))
        monkeypatch.setattr(scheduler, "http_get", get)
        call.http = get
        return scheduler.fetch_customer_stage(Mock(), JOB, None, *ids)
    return call


@pytest.mark.parametrize("wrap", [lambda c: {"customer": c}, lambda c: c])
def test_customer_stage_both_formats(scheduler, stage, wrap):
    customer = {"customer_salutation": "chị", "bot_salutation": "em ", "language": "en-US"}
    info = stage({"success": True, "data": wrap(customer)})
    assert info == {"customer_salutation": "chị", "bot_salutation": "em", "language": "en"}
    assert scheduler.log_message_send.call_args.kwargs["status"] == "SALUTATION_FETCHED"


@pytest.mark.parametrize("body", [{"success": True, "data": {}}, {"success": True, "data": None}])
def test_customer_stage_fills_defaults(stage, body):
    assert stage(body) == DEFAULTS


@pytest.mark.parametrize("failure", [
    {"body": {"success": False}}, {"body": {"success": True, "data": {"language": "en"}}, "status": 500},
    {"text": "<html>"}, {"error": RuntimeError("down")},
])
def test_customer_stage_failure_returns_defaults(scheduler, stage, failure):
    assert stage(**failure) == DEFAULTS
    assert scheduler.log_message_send.call_args.kwargs["status"] == "SALUTATION_FAILED"


@pytest.mark.parametrize("ids", [(None, "zalo", "OA"), ("U1", "", "OA"), ("U1", "zalo", None)])
def test_customer_stage_needs_all_ids(stage, ids):
    assert stage({}, ids=ids) == DEFAULTS
    stage.http.assert_not_called()


def test_customer_stage_ignores_log_failure(scheduler, stage):
    scheduler.log_message_send.side_effect = RuntimeError("db down")
    assert stage({"success": True, "data": {"language": "ko"}})["language"] == "ko"
