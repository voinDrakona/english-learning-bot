from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from english_bot.domain import (
    CardDraft,
    UserError,
    answer_key,
    card_status,
    expression_input,
    normalize,
    phrase_pattern,
    related_surface,
    schedule,
)


@pytest.mark.parametrize("value", ["", "  ", "123", "привет", "a" * 101])
def test_bad_input(value):
    with pytest.raises(UserError):
        expression_input(value)


def test_normalization_preserves_prepositions():
    assert normalize(expression_input("  Look   AFTER  ")) == "look after"
    assert normalize("look") != normalize("look after") != normalize("look for")
    assert not phrase_pattern("art").search("party")
    assert not phrase_pattern("look after").search("I look for it.")


@pytest.mark.parametrize("stage", range(6))
@pytest.mark.parametrize("grade", ["remembered", "hard", "forgot"])
def test_intervals(stage, grade):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    new, due = schedule(stage, grade, now)
    if grade == "remembered":
        assert new == min(stage + 1, 5)
        assert due == now + timedelta(days=[0, 1, 3, 7, 14, 30][new])
    elif grade == "hard":
        assert new == max(stage - 1, 0) and due == now + timedelta(days=1)
    else:
        assert new == 0 and due == now + timedelta(minutes=10)


@pytest.mark.parametrize(
    "a,b",
    [
        ("look after", "looked after"),
        ("go to", "went to"),
        ("take care of", "took care of"),
        ("child", "children"),
        ("bank", "banks"),
    ],
)
def test_inflected_surfaces(a, b):
    assert related_surface(a, b)


def test_gap_validation(draft):
    assert draft.gap_text == "The _____ is near my house."
    raw = draft.model_dump()
    raw["example_answer"] = "house"
    with pytest.raises(ValidationError):
        CardDraft.model_validate(raw)
    raw["example_answer"] = "ban"
    with pytest.raises(ValidationError):
        CardDraft.model_validate(raw)


@pytest.mark.parametrize(
    "field,value",
    [
        ("translation_ru", ""),
        ("explanation", "x" * 251),
        ("example_en", "Too short."),
        ("example_en", "bank " * 16),
    ],
)
def test_invalid_material_not_accepted(draft, field, value):
    raw = draft.model_dump()
    raw[field] = value
    with pytest.raises(ValidationError):
        CardDraft.model_validate(raw)


def test_read_requires_disambiguation(draft):
    data = {
        **draft.model_dump(),
        "expression": "read",
        "example_answer": "read",
        "example_en": "I read this book yesterday.",
    }
    with pytest.raises(ValidationError):
        CardDraft.model_validate(data)
    assert CardDraft.model_validate({**data, "pronunciation_hint": "read_past"})


def test_status_and_answer_comparison():
    assert [card_status(0, False), card_status(0, True), card_status(5, True)] == [
        "new",
        "learning",
        "mastered",
    ]
    assert answer_key(" Look after.  ") == "look after"
