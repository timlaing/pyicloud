"""Selector codecs and write validation for ``RecurrenceRule`` records.

Apple stores every selector (``DaysOfTheWeek`` and the numeric lists) as a JSON
array inside a CloudKit ``BYTES`` field. CloudKit rejects ``EMPTY_LIST`` and
``INT64_LIST`` for these fields with ``BAD_REQUEST``. Reads still accept the
list shapes. These helpers keep the wire shapes in one place so reads and
writes agree.
"""

from __future__ import annotations

import base64
import json
from typing import Any

from .models import RecurrenceDayOfWeek, RecurrenceFrequency, RecurrenceRule

# CloudKit field name -> RecurrenceRule attribute for the plain integer lists.
INT_SELECTOR_FIELDS: dict[str, str] = {
    "DaysOfTheMonth": "days_of_the_month",
    "MonthsOfTheYear": "months_of_the_year",
    "WeeksOfTheYear": "weeks_of_the_year",
    "DaysOfTheYear": "days_of_the_year",
    "SetPositions": "set_positions",
}

# Reminders write policy, not a general EventKit or RFC 5545 validator.
_ALLOWED_SELECTORS: dict[RecurrenceFrequency, frozenset[str]] = {
    RecurrenceFrequency.HOURLY: frozenset(),
    RecurrenceFrequency.DAILY: frozenset({"months_of_the_year"}),
    RecurrenceFrequency.WEEKLY: frozenset({"days_of_the_week"}),
    RecurrenceFrequency.MONTHLY: frozenset({
        "days_of_the_week",
        "days_of_the_month",
        "months_of_the_year",
        "set_positions",
    }),
    RecurrenceFrequency.YEARLY: frozenset({
        "days_of_the_week",
        *INT_SELECTOR_FIELDS.values(),
    }),
}


_NUMERIC_SELECTOR_SPECS: tuple[tuple[str, int, bool], ...] = (
    ("days_of_the_month", 31, True),
    ("months_of_the_year", 12, False),
    ("weeks_of_the_year", 53, True),
    ("days_of_the_year", 366, True),
    ("set_positions", 366, True),
)


def _validate_weekdays(days: list[RecurrenceDayOfWeek]) -> bool:
    """Reject invalid or repeated weekday pairs and report whether any is ordinal."""
    pairs: set[tuple[int, int]] = set()
    for day in days:
        weekday, week = day.day_of_the_week, day.week_number
        if (
            isinstance(weekday, bool)
            or not isinstance(weekday, int)
            or not 1 <= weekday <= 7
        ):
            raise ValueError("days_of_the_week entries require day_of_the_week in 1..7")
        if isinstance(week, bool) or not isinstance(week, int) or not 0 <= week <= 5:
            raise ValueError("days_of_the_week entries require week_number in 0..5")
        pair = (weekday, week)
        if pair in pairs:
            raise ValueError(f"days_of_the_week contains duplicate entry {pair}")
        pairs.add(pair)
    return any(week for _, week in pairs)


def _validate_int_selector(
    name: str, values: list[int], limit: int, *, signed: bool
) -> None:
    """Validate types, bounds, and uniqueness for one numeric selector list."""
    bounds = f"-{limit}..-1 or 1..{limit}" if signed else f"1..{limit}"
    for value in values:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{name} entries must be integers, got {value!r}")
        magnitude = abs(value) if signed else value
        if not 1 <= magnitude <= limit:
            raise ValueError(f"{name} entry {value} is outside {bounds}")
    if len(values) != len(set(values)):
        raise ValueError(f"{name} contains duplicate entries")


def _validate_int_selectors(rule: RecurrenceRule) -> set[str]:
    """Validate all numeric selectors and return the non-empty selector names."""
    active: set[str] = set()
    for name, limit, signed in _NUMERIC_SELECTOR_SPECS:
        values: list[int] = getattr(rule, name)
        if values:
            active.add(name)
            _validate_int_selector(name, values, limit, signed=signed)
    return active


def _validate_set_positions(active: set[str], *, ordinal_weekdays: bool) -> None:
    """Ensure ``set_positions`` is paired with a compatible day or week selector."""
    if not active - {"months_of_the_year", "set_positions"}:
        raise ValueError("set_positions requires at least one day or week selector")
    if ordinal_weekdays:
        raise ValueError("set_positions cannot be combined with ordinal weekdays")


def validate_recurrence_rule(rule: RecurrenceRule) -> None:
    """Check selectors before a write, without restricting CloudKit decoding."""
    if rule.frequency_invalid:
        return
    allowed = _ALLOWED_SELECTORS.get(rule.frequency)
    if allowed is None:
        raise ValueError(f"Unsupported recurrence frequency: {rule.frequency!r}")

    ordinal_weekdays = _validate_weekdays(rule.days_of_the_week)
    active = _validate_int_selectors(rule)
    if rule.days_of_the_week:
        active.add("days_of_the_week")

    unsupported = active - allowed
    if unsupported:
        selectors = ", ".join(sorted(unsupported))
        raise ValueError(
            f"{rule.frequency.name} recurrence does not support {selectors}"
        )
    if rule.frequency == RecurrenceFrequency.WEEKLY and ordinal_weekdays:
        raise ValueError("WEEKLY recurrence requires week_number=0 in days_of_the_week")
    if rule.set_positions:
        _validate_set_positions(active, ordinal_weekdays=ordinal_weekdays)


def _json_entries(value: object) -> list[Any] | None:
    """Decode a CloudKit value that may hold a JSON array.

    ``None`` means "no entries". ``None`` is also returned for values that
    cannot hold an array at all, so callers can raise a field-specific error.
    """
    if value is None:
        return []
    if isinstance(value, (bytes, bytearray, memoryview)):
        try:
            value = bytes(value).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("value is not UTF-8 JSON") from exc
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError("value is not valid JSON") from exc
    if isinstance(value, (list, tuple)):
        return list(value)
    return None


def decode_days_of_week(value: object) -> list[RecurrenceDayOfWeek]:
    """Decode ``DaysOfTheWeek`` into structured day/week entries.

    Accepts the shapes seen in iCloud records and older payloads: BYTES or
    STRING holding JSON, a JSON array of integers, or a list of mappings with
    ``dayOfTheWeek``/``weekNumber`` keys.
    """
    entries = _json_entries(value)
    if entries is None:
        raise ValueError("expected a JSON array of day-of-week entries")

    days: list[RecurrenceDayOfWeek] = []
    for entry in entries:
        if isinstance(entry, dict):
            day = entry.get("dayOfTheWeek", entry.get("day_of_the_week"))
            week = entry.get("weekNumber", entry.get("week_number", 0))
        else:
            day, week = entry, 0
        if day is None or isinstance(day, bool) or isinstance(week, bool):
            raise ValueError("day-of-week entries must be integers")
        if isinstance(day, float) or isinstance(week, float):
            # int() would truncate 2.9 silently or raise OverflowError on inf.
            raise ValueError("day-of-week entries must be integers")
        try:
            days.append(
                RecurrenceDayOfWeek(
                    day_of_the_week=int(day),
                    week_number=0 if week is None else int(week),
                )
            )
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"invalid day-of-week entry {entry!r}: {exc}") from exc
    return days


def decode_int_selector(value: object) -> list[int]:
    """Decode one numeric selector field into a list of integers."""
    if isinstance(value, int) and not isinstance(value, bool):
        return [value]
    entries = _json_entries(value)
    if entries is None:
        raise ValueError("expected an integer list")

    values: list[int] = []
    for entry in entries:
        if isinstance(entry, bool) or not isinstance(entry, (int, str)):
            raise ValueError(f"invalid selector entry {entry!r}")
        try:
            values.append(int(entry))
        except ValueError as exc:
            raise ValueError(f"invalid selector entry {entry!r}") from exc
    return values


def encode_days_of_week(days: list[RecurrenceDayOfWeek]) -> bytes:
    """Encode day-of-week entries as the JSON bytes Apple stores."""
    return json.dumps(
        [
            {"dayOfTheWeek": day.day_of_the_week, "weekNumber": day.week_number}
            for day in days
        ],
        separators=(",", ":"),
    ).encode("utf-8")


def _json_bytes_field(value: list[Any]) -> dict[str, Any]:
    """Wrap a JSON array as a CloudKit ``BYTES`` field.

    ``CKBytesField`` values are base64-decoded on validation, so the payload
    carries the base64 text of the JSON document.
    """
    encoded = json.dumps(value, separators=(",", ":")).encode("utf-8")
    return {"type": "BYTES", "value": base64.b64encode(encoded).decode("ascii")}


def encode_days_of_week_field(days: list[RecurrenceDayOfWeek]) -> dict[str, Any]:
    """Build the CloudKit ``DaysOfTheWeek`` field payload.

    An empty list encodes ``[]``, which clears the selector on update.
    """
    return _json_bytes_field(json.loads(encode_days_of_week(days)))


def encode_int_selector_field(values: list[int]) -> dict[str, Any]:
    """Build a CloudKit numeric selector payload as JSON ``BYTES``.

    An empty list encodes ``[]``, which clears the selector on update.
    """
    return _json_bytes_field(list(values))
