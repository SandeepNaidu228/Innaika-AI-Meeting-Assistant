"""Tests for ``app.services.deadlines`` — the natural-language deadline parser.

The parser is a pure-Python module with no LLM dependency. The reference
date is injected so the tests are deterministic.
"""

from datetime import date

import pytest

from app.services.deadlines import (
    MIN_TRUSTED_CONFIDENCE,
    parse_deadline,
)

# Wednesday 2026-07-22 is the canonical "today" for these tests so that
# weekday arithmetic is predictable.
REF = date(2026, 7, 22)


def test_iso_date_high_confidence():
    d, conf = parse_deadline("2026-08-15", reference_date=REF)
    assert d == date(2026, 8, 15)
    assert conf == pytest.approx(0.99)


def test_iso_date_with_by_prefix():
    d, conf = parse_deadline("by 2026-12-31", reference_date=REF)
    assert d == date(2026, 12, 31)
    assert conf >= 0.5


def test_numeric_date_us_default():
    d, conf = parse_deadline("08/15/2026", reference_date=REF)
    assert d == date(2026, 8, 15)
    assert conf >= 0.5


def test_numeric_date_day_first_fallback():
    """In default (US) mode an unambiguous DD/MM date is interpreted correctly
    after the MM/DD attempt fails for the month field."""
    d, conf = parse_deadline("15/03/2026", reference_date=REF)
    # 15/03 in MM/DD mode: month=15 (invalid), fallback to DD/MM => 15 March.
    assert d == date(2026, 3, 15)
    assert conf >= 0.5


def test_numeric_date_with_prefer_day_first():
    d, conf = parse_deadline(
        "15/03/2026", reference_date=REF, prefer_day_first=True
    )
    assert d == date(2026, 3, 15)
    assert conf >= 0.5


def test_today():
    d, conf = parse_deadline("today", reference_date=REF)
    assert d == REF
    assert conf >= 0.5


def test_tomorrow():
    d, conf = parse_deadline("tomorrow", reference_date=REF)
    assert d == date(2026, 7, 23)
    assert conf >= 0.5


def test_in_n_days():
    d, conf = parse_deadline("in 3 days", reference_date=REF)
    assert d == date(2026, 7, 25)
    assert conf >= 0.5


def test_in_n_weeks():
    d, conf = parse_deadline("in 2 weeks", reference_date=REF)
    assert d == date(2026, 8, 5)
    assert conf >= 0.5


def test_in_n_months_calendar_arithmetic():
    d, conf = parse_deadline("in 1 month", reference_date=REF)
    assert d == date(2026, 8, 22)
    assert conf >= 0.5


def test_bare_weekday_upcoming():
    """From Wednesday, bare 'Friday' resolves to this coming Friday."""
    d, conf = parse_deadline("Friday", reference_date=REF)
    assert d == date(2026, 7, 24)
    assert conf >= 0.5


def test_next_weekday():
    """From Wednesday, 'next Tuesday' is the upcoming Tuesday (>= today)."""
    d, conf = parse_deadline("next Tuesday", reference_date=REF)
    assert d == date(2026, 7, 28)
    assert conf >= 0.5


def test_by_weekday():
    d, conf = parse_deadline("by Friday", reference_date=REF)
    assert d == date(2026, 7, 24)
    assert conf >= 0.5


def test_end_of_week_is_friday():
    d, conf = parse_deadline("end of week", reference_date=REF)
    assert d == date(2026, 7, 24)
    assert conf >= 0.5


def test_end_of_month():
    d, conf = parse_deadline("end of month", reference_date=REF)
    assert d == date(2026, 7, 31)
    assert conf >= 0.5


def test_quarter_q1_2027():
    d, conf = parse_deadline("Q1 2027", reference_date=REF)
    assert d == date(2027, 3, 31)
    assert conf >= 0.5


def test_quarter_q4_2025():
    d, conf = parse_deadline("Q4 2025", reference_date=REF)
    assert d == date(2025, 12, 31)
    assert conf >= 0.5


def test_unparseable_returns_none_and_zero_confidence():
    d, conf = parse_deadline("not a date at all", reference_date=REF)
    assert d is None
    assert conf == 0.0


def test_empty_string_returns_none_and_zero_confidence():
    d, conf = parse_deadline("", reference_date=REF)
    assert d is None
    assert conf == 0.0


def test_none_input_returns_none_and_zero_confidence():
    d, conf = parse_deadline(None, reference_date=REF)
    assert d is None
    assert conf == 0.0


def test_long_form_date():
    d, conf = parse_deadline("March 5, 2026", reference_date=REF)
    assert d == date(2026, 3, 5)
    assert conf >= 0.5


def test_confidence_constant_matches_spec():
    """The spec says callers should fall back when confidence < 0.5."""
    assert MIN_TRUSTED_CONFIDENCE == 0.5


def test_confidence_floor_for_parseable_inputs():
    """Every parseable input should have confidence >= 0.5 so the
    spec's fallback rule actually works as a discriminator."""
    for text in [
        "2026-08-15",
        "08/15/2026",
        "today",
        "tomorrow",
        "in 3 days",
        "Friday",
        "next Tuesday",
        "end of month",
        "Q1 2027",
    ]:
        d, conf = parse_deadline(text, reference_date=REF)
        assert d is not None, f"expected parseable for {text!r}"
        assert conf >= MIN_TRUSTED_CONFIDENCE, (
            f"confidence {conf} below floor for {text!r}"
        )


def test_module_has_no_llm_dependency():
    """The deadlines module must be importable and must not import any
    LLM/network libraries. This guards against future regressions
    where someone might add `import openai` or similar."""
    import app.services.deadlines as m

    src = open(m.__file__).read()
    for forbidden in (
        "import openai",
        "import langchain",
        "import anthropic",
        "import ollama",
        "from openai",
        "from langchain",
    ):
        assert forbidden not in src, (
            f"deadlines.py must not depend on LLM libraries; found {forbidden!r}"
        )


def test_default_reference_date_is_today():
    """When no reference_date is passed, the module uses date.today()."""
    from datetime import date as date_cls

    d, conf = parse_deadline("today")
    assert d == date_cls.today()
    assert conf >= 0.5
