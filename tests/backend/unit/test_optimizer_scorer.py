from datetime import datetime
from types import SimpleNamespace

import pytest

from ai_optimizer.scorer.features import extract_features
from ai_optimizer.scorer.scorer import LinearScorer, score_messages


def message(**overrides):
    return SimpleNamespace(**{
        "code": "SALE_SPA", "priority": 5, "trigger_type": "SCHEDULED",
        "send_time": datetime(2026, 1, 1, 12, 0), "ai_score": None, **overrides,
    })


def booking(**overrides):
    return SimpleNamespace(**{
        "status": "INSTAY", "check_in": datetime(2026, 1, 1, 14, 0),
        "check_out": datetime(2026, 1, 4, 14, 0), **overrides,
    })


def sent(code):
    return SimpleNamespace(template=SimpleNamespace(code=code))


def test_extract_features():
    history = [sent("SALE_SPA"), sent("OTHER"), sent("SALE_SPA")]
    assert extract_features(message(), booking(), history) == {
        "priority": 1.0, "stage": 2, "stay_length": 3, "send_time": 0.5,
        "sent_count": 3, "same_intent_count": 2, "trigger_type": 2, "complaint_rate": 0.0,
    }


@pytest.mark.parametrize(("status", "value"), [
    ("PREARRIVAL", 1), ("INSTAY", 2), ("POSTSTAY", 3), ("CANCELLED", 0),
])
def test_stage_feature(status, value):
    assert extract_features(message(), booking(status=status), [])["stage"] == value


@pytest.mark.parametrize(("trigger", "value"), [
    ("EVENT_BASED", 1), ("SCHEDULED", 2), ("EXTERNAL_TRIGGER", 3), ("OTHER", 0),
])
def test_trigger_feature(trigger, value):
    assert extract_features(message(trigger_type=trigger), booking(), [])["trigger_type"] == value


def test_score_is_weighted_sum_and_ignores_unknown_features():
    scorer = LinearScorer({"a": 2.0, "b": -1.0, "missing": 100})
    assert scorer.score({"a": 3, "b": 4, "unweighted": 50}) == 2.0


def test_default_weights_reward_priority_and_punish_spam():
    scorer = LinearScorer()
    base = scorer.score({})
    assert base == 0
    assert scorer.score({"priority": 1}) > base
    for negative in ("sent_count", "same_intent_count", "complaint_rate", "send_time"):
        assert scorer.score({negative: 1}) < base


def test_update_moves_only_given_weights():
    scorer = LinearScorer({"a": 1.0, "b": 1.0})
    scorer.update({"a": 2.0}, lr=0.5)
    assert scorer.weights == {"a": 2.0, "b": 1.0}


def test_default_weights_are_not_shared_between_instances():
    first = LinearScorer()
    first.update({"priority": 100})
    assert LinearScorer().weights["priority"] == 2.0


def test_score_messages_sets_score_and_keeps_order():
    messages = [message(priority=1), message(priority=5)]
    result = score_messages(messages, [], booking(), extract_features, LinearScorer())
    assert result is messages
    assert result[0].ai_score < result[1].ai_score
    assert result[1].ai_score == pytest.approx(2.0 + 2 + 0.9 - 0.5 + 1.0)
