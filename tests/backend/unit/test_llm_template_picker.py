import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest


@pytest.fixture
def picker(load_app_module, monkeypatch):
    module = load_app_module("ai_optimizer.llm_template_picker")
    monkeypatch.setattr(module, "_log_translate_text", Mock())
    monkeypatch.setattr(module, "client", MagicMock())
    monkeypatch.setattr("time.sleep", Mock())
    return module


def llm(picker, *replies):
    """Queue LLM replies; exceptions are raised, strings become response.text."""
    call = picker.client.models.generate_content
    call.side_effect = [
        r if isinstance(r, Exception) else SimpleNamespace(text=r) for r in replies
    ]
    return call


# --- translate_text --------------------------------------------------------
@pytest.mark.parametrize("text", ["", None])
def test_translate_text_empty_input(picker, text):
    assert picker.translate_text(text, "English") == ""
    picker.client.models.generate_content.assert_not_called()


@pytest.mark.parametrize("language", ["", None])
def test_translate_text_without_target_returns_original(picker, language):
    assert picker.translate_text("xin chào", language) == "xin chào"
    picker.client.models.generate_content.assert_not_called()


def test_translate_text_strips_output_and_sends_prompt(picker):
    call = llm(picker, "  hello \n")
    assert picker.translate_text("xin chào", "English") == "hello"
    prompt = call.call_args.kwargs["contents"]
    assert "xin chào" in prompt and "English" in prompt


def test_translate_text_retries_then_succeeds(picker):
    call = llm(picker, RuntimeError("busy"), RuntimeError("busy"), "hello")
    assert picker.translate_text("xin chào", "English") == "hello"
    assert call.call_count == 3


def test_translate_text_returns_original_after_three_failures(picker):
    call = llm(picker, *[RuntimeError("down")] * 4)
    assert picker.translate_text("xin chào", "English") == "xin chào"
    assert call.call_count == 3


# --- translate_ai_payload_json ---------------------------------------------
@pytest.mark.parametrize(("payload", "language"), [
    ({}, "English"), (None, "English"), ({"a": "b"}, None), ({"a": "b"}, "Vi"),
])
def test_translate_payload_skipped(picker, payload, language):
    assert picker.translate_ai_payload_json(payload, language) == payload
    picker.client.models.generate_content.assert_not_called()


@pytest.mark.parametrize("reply", [
    '{"goal": "hello"}', '```json\n{"goal": "hello"}\n```', '```\n{"goal": "hello"}\n```',
])
def test_translate_payload_parses_json(picker, reply):
    llm(picker, reply)
    assert picker.translate_ai_payload_json({"goal": "chào"}, "English") == {"goal": "hello"}


@pytest.mark.parametrize("failure", ["not json", RuntimeError("busy")])
def test_translate_payload_retries_once(picker, failure):
    call = llm(picker, failure, '{"goal": "hello"}')
    assert picker.translate_ai_payload_json({"goal": "chào"}, "English") == {"goal": "hello"}
    assert call.call_count == 2


@pytest.mark.parametrize("failure", ["not json", RuntimeError("down")])
def test_translate_payload_falls_back_to_original(picker, failure):
    call = llm(picker, *[failure] * 3)
    payload = {"goal": "chào"}
    assert picker.translate_ai_payload_json(payload, "English") is payload
    assert call.call_count == 2


# --- LLMStrategyPlanner ----------------------------------------------------
def test_planner_without_prompt(picker):
    assert picker.LLMStrategyPlanner().plan(None, "") == []
    picker.client.models.generate_content.assert_not_called()


@pytest.mark.parametrize("wrapper", ["{}", "```json\n{}\n```", "Here is the plan: {} Done."])
def test_planner_extracts_plan(picker, wrapper):
    body = json.dumps({"plan": [{"template_id": 1}]})
    llm(picker, wrapper.replace("{}", body))
    assert picker.LLMStrategyPlanner().plan(None, "prompt") == [{"template_id": 1}]


def test_planner_json_without_plan_key(picker):
    llm(picker, '{"other": 1}')
    assert picker.LLMStrategyPlanner().plan(None, "prompt") == []


@pytest.mark.parametrize("bad", ["no json here", "{broken}"])
def test_planner_retries_bad_output(picker, bad):
    call = llm(picker, bad, '{"plan": [1]}')
    assert picker.LLMStrategyPlanner().plan(None, "prompt") == [1]
    assert call.call_count == 2


@pytest.mark.parametrize("replies", [["nope", "nope"], [RuntimeError("down")]])
def test_planner_returns_empty_list_on_failure(picker, replies):
    llm(picker, *replies)
    assert picker.LLMStrategyPlanner().plan(None, "prompt") == []


# --- prompts ---------------------------------------------------------------
@pytest.mark.parametrize("send_time", [datetime(2026, 1, 2, 10, 0), "2026-01-02T10:00:00"])
def test_plan_prompt_contains_scenarios(picker, send_time):
    msg = SimpleNamespace(
        template_id=7, code="SALE_SPA", name="Spa", priority=3, trigger_type="SCHEDULED",
        creative={"goal": "upsell"}, send_time=send_time, ai_score=1.5,
    )
    prompt = picker.build_plan_prompt(MagicMock(), [msg], ["template_id", "send_time"])
    assert "SALE_SPA" in prompt
    assert "2026-01-02T10:00:00" in prompt
