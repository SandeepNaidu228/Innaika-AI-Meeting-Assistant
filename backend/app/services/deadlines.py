"""Natural-language deadline parsing.

A pure-Python module that converts phrases like "by next Friday",
"end of month", "in two weeks", "2026-08-15" into ``datetime.date`` objects.
No LLM dependency — only ``datetime`` from the standard library.

Public API
----------
``parse_deadline(text: str, *, reference_date: date | None = None,
prefer_day_first: bool = False) -> tuple[date | None, float]``

Returns ``(parsed_date, confidence)`` where ``parsed_date`` is ``None`` if the
input is unparseable. ``confidence`` is a float in ``[0.0, 1.0]``. Callers
should treat confidences below ``0.5`` as untrusted and fall back to other
strategies (e.g. ``due_date_source="LLM"``).

The ``reference_date`` is used as "today" for relative phrases like
"tomorrow", "in 2 weeks", "next Tuesday". Defaults to ``date.today()``.

``prefer_day_first`` switches ``MM/DD/YYYY`` parsing to ``DD/MM/YYYY``.
"""

from __future__ import annotations

import calendar
import re
from datetime import date, timedelta
from typing import Final

# Confidence thresholds. The spec requires callers to fall back when
# confidence < 0.5 (FR-17). We expose this as a constant for tests.
MIN_TRUSTED_CONFIDENCE: Final[float] = 0.5

# Confidence buckets for the various pattern families. They are chosen so
# that the most explicit formats (ISO dates) get the highest score and the
# most ambiguous ones (bare weekday names) get a lower but still usable
# score. Anything that is fully unparseable returns 0.0.
_ISO_CONFIDENCE: Final[float] = 0.99
_NUMERIC_CONFIDENCE: Final[float] = 0.95
_RELATIVE_CONFIDENCE: Final[float] = 0.95
_QUARTER_CONFIDENCE: Final[float] = 0.95
_END_OF_PERIOD_CONFIDENCE: Final[float] = 0.9
_WEEKDAY_CONFIDENCE: Final[float] = 0.85

# Weekday names -> Python ``date.weekday()`` (Monday=0..Sunday=6).
_WEEKDAYS: Final[dict[str, int]] = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}

_MONTHS: Final[dict[str, int]] = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}

# Pre-compiled patterns. Order matters: we try more specific patterns first.
_ISO_RE = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_NUMERIC_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{2,4})\b")
_DASH_NUMERIC_RE = re.compile(r"\b(\d{1,2})-(\d{1,2})-(\d{2,4})\b")
_DOT_NUMERIC_RE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{2,4})\b")
_LONG_DATE_RE = re.compile(
    r"\b(" + "|".join(_MONTHS) + r")\s+(\d{1,2})(?:,?\s+(\d{4}))?\b",
    re.IGNORECASE,
)
_QUARTER_RE = re.compile(
    r"\bq([1-4])\s*(\d{4})?\b", re.IGNORECASE
)
_RELATIVE_DAYS_RE = re.compile(
    r"\b(?:in|after|within)\s+(\d+)\s*(day|days|week|weeks|month|months)\b",
    re.IGNORECASE,
)
_END_OF_WEEK_RE = re.compile(
    r"\b(end\s+of\s+(?:the\s+)?week|by\s+(?:end\s+of\s+)?(?:the\s+)?week)\b",
    re.IGNORECASE,
)
_END_OF_MONTH_RE = re.compile(
    r"\b(end\s+of\s+(?:the\s+)?month|by\s+(?:end\s+of\s+)?(?:the\s+)?month)\b",
    re.IGNORECASE,
)
_NEXT_WEEKDAY_RE = re.compile(
    r"\b(?:next|coming|following)\s+(" + "|".join(_WEEKDAYS) + r")\b",
    re.IGNORECASE,
)
_WEEKDAY_RE = re.compile(
    r"(?<!next )(?<!next)(?<!coming )(?<!following )"
    r"\b(?:by|on|before|due|this)?\s*("
    + "|".join(_WEEKDAYS)
    + r")\b",
    re.IGNORECASE,
)
_TODAY_RE = re.compile(r"\b(today|tonight|now)\b", re.IGNORECASE)
_TOMORROW_RE = re.compile(r"\b(tomorrow|next\s+day)\b", re.IGNORECASE)


def parse_deadline(
    text: str | None,
    *,
    reference_date: date | None = None,
    prefer_day_first: bool = False,
) -> tuple[date | None, float]:
    """Parse a natural-language deadline phrase.

    Returns ``(parsed_date, confidence)``. On failure returns
    ``(None, 0.0)``.

    Parameters
    ----------
    text:
        The input phrase. ``None`` and empty strings return ``(None, 0.0)``.
    reference_date:
        The "today" anchor for relative phrases. Defaults to
        ``date.today()``.
    prefer_day_first:
        When ``True``, ambiguous numeric dates like ``08/03/2026`` are
        parsed as ``DD/MM/YYYY`` instead of ``MM/DD/YYYY``.
    """
    if not text or not text.strip():
        return None, 0.0

    today = reference_date or date.today()
    lowered = text.lower().strip()

    # --- ISO dates (highest confidence) ---
    match = _ISO_RE.search(text)
    if match:
        parsed = _safe_date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        if parsed is not None:
            return parsed, _ISO_CONFIDENCE

    # --- Long-form dates: "March 5, 2026" or "5 March 2026" ---
    match = _LONG_DATE_RE.search(lowered)
    if match:
        month = _MONTHS[match.group(1)]
        day = int(match.group(2))
        year = int(match.group(3)) if match.group(3) else today.year
        parsed = _safe_date(year, month, day)
        if parsed is not None:
            return parsed, _ISO_CONFIDENCE

    # --- Numeric dates: MM/DD/YYYY or DD/MM/YYYY ---
    for regex in (_NUMERIC_RE, _DASH_NUMERIC_RE, _DOT_NUMERIC_RE):
        match = regex.search(text)
        if not match:
            continue
        a, b, c = int(match.group(1)), int(match.group(2)), int(match.group(3))
        year = c if c >= 100 else 2000 + c
        if prefer_day_first:
            day, month = a, b
        else:
            month, day = a, b
        parsed = _safe_date(year, month, day)
        if parsed is not None:
            return parsed, _NUMERIC_CONFIDENCE
        # If the MM/DD interpretation fails (e.g. month 13), try the
        # DD/MM interpretation as a fallback.
        if not prefer_day_first:
            parsed = _safe_date(year, b, a)
            if parsed is not None:
                return parsed, _NUMERIC_CONFIDENCE

    # --- Quarters: "Q1 2027" -> last day of that quarter ---
    match = _QUARTER_RE.search(lowered)
    if match:
        quarter = int(match.group(1))
        year = int(match.group(2)) if match.group(2) else today.year
        last_month = quarter * 3
        last_day = calendar.monthrange(year, last_month)[1]
        return date(year, last_month, last_day), _QUARTER_CONFIDENCE

    # --- End of week / end of month ---
    if _END_OF_WEEK_RE.search(lowered):
        return _end_of_week(today), _END_OF_PERIOD_CONFIDENCE
    if _END_OF_MONTH_RE.search(lowered):
        last_day = calendar.monthrange(today.year, today.month)[1]
        return date(today.year, today.month, last_day), _END_OF_PERIOD_CONFIDENCE

    # --- Today / tomorrow ---
    if _TODAY_RE.search(lowered):
        return today, _RELATIVE_CONFIDENCE
    if _TOMORROW_RE.search(lowered):
        return today + timedelta(days=1), _RELATIVE_CONFIDENCE

    # --- "in N days/weeks/months" ---
    match = _RELATIVE_DAYS_RE.search(lowered)
    if match:
        n = int(match.group(1))
        unit = match.group(2).lower()
        if unit.startswith("day"):
            return today + timedelta(days=n), _RELATIVE_CONFIDENCE
        if unit.startswith("week"):
            return today + timedelta(weeks=n), _RELATIVE_CONFIDENCE
        if unit.startswith("month"):
            return _add_months(today, n), _RELATIVE_CONFIDENCE

    # --- "next Tuesday" (the next-week weekday) ---
    match = _NEXT_WEEKDAY_RE.search(lowered)
    if match:
        target = _WEEKDAYS[match.group(1).lower()]
        # Convention: "next Tuesday" = the upcoming Tuesday that is
        # at least one day away. If today is Tuesday, "next Tuesday"
        # is 7 days from now; otherwise it is the upcoming Tuesday
        # which is already in the next week.
        delta = (target - today.weekday() + 7) % 7
        if delta == 0:
            delta = 7
        return today + timedelta(days=delta), _WEEKDAY_CONFIDENCE

    # --- Bare weekday: "Friday" / "by Friday" / "due Tuesday" ---
    match = _WEEKDAY_RE.search(lowered)
    if match:
        token = match.group(1).lower()
        if token in _WEEKDAYS:
            target = _WEEKDAYS[token]
            delta = (target - today.weekday()) % 7
            # If today is the target weekday, the convention is "next
            # occurrence" (i.e. 7 days from now) for deadline language
            # like "due Friday" when Friday has not yet passed.
            if delta == 0:
                delta = 7
            return today + timedelta(days=delta), _WEEKDAY_CONFIDENCE

    return None, 0.0


def _safe_date(year: int, month: int, day: int) -> date | None:
    """Construct a ``date``, returning ``None`` for out-of-range values."""
    try:
        return date(year, month, day)
    except (ValueError, TypeError):
        return None


def _add_months(anchor: date, months: int) -> date:
    """Add ``months`` calendar months to ``anchor``, clamping the day."""
    month_index = anchor.month - 1 + months
    year = anchor.year + month_index // 12
    month = month_index % 12 + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(anchor.day, last_day))


def _end_of_week(anchor: date) -> date:
    """Return the upcoming Friday of ``anchor``'s ISO business week.

    The spec says "end of week" should be supported. We default to Friday
    (the standard end-of-business-week) which is the most common
    interpretation in a corporate deadline context.
    """
    return anchor + timedelta(days=(4 - anchor.weekday()) % 7)
