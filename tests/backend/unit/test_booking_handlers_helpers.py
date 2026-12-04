"""Only the pure helper of booking_handlers.py; the handlers need integration tests."""
from types import ModuleType
from unittest.mock import Mock

import pytest


def stub(name, *attributes):
    module = ModuleType(name)
    for attribute in attributes:
        setattr(module, attribute, Mock())
    return module


@pytest.fixture
def render(load_app_module):
    module = load_app_module(
        "booking_handlers",
        engine=stub("engine", "generate_scenarios", "ai_generate_scenarios"),
        scheduler=stub("scheduler", "run_scheduler"),
        send_dispatch=stub("send_dispatch", "dispatch_scheduler", "log_to_current_event"),
    )
    return module._render_greeting_template


@pytest.mark.parametrize(("template", "data", "expected"), [
    ("Chào {customer_name}", {"customer_name": " An "}, "Chào An"),
    ("{hotel_name} / {booking_reference}", {"hotel_name": "H", "booking_reference": 12}, "H / 12"),
    ("Chào {customer_name}!", {}, "Chào !"),
    ("Chào {customer_name}!", {"customer_name": None}, "Chào !"),
    ("{customer_name} {customer_name}", {"customer_name": "An"}, "An An"),
    ("giữ {unknown} nguyên", {"unknown": "x"}, "giữ {unknown} nguyên"),
    ("  không có biến \n", {}, "không có biến"),
    ("", {}, ""),
])
def test_render_greeting(render, template, data, expected):
    assert render(template, data) == expected


@pytest.mark.parametrize(("data", "expected"), [
    ({"room_number": "101"}, "101"),
    ({"room_numbers": ["101", 102]}, "101, 102"),
    ({"room_number": "101", "room_numbers": ["102"]}, "101"),
    ({"room_number": "", "room_numbers": ["102"]}, "102"),
    ({"room_numbers": []}, ""),
])
def test_render_greeting_rooms(render, data, expected):
    assert render("{room_number}", data) == expected


def test_render_does_not_expand_values(render):
    data = {"customer_name": "{hotel_name}", "hotel_name": "H"}
    assert render("{customer_name}", data) == "{hotel_name}"
