"""Codecs for the selector fields stored on a ``RecurrenceRule`` record.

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

from .models import RecurrenceDayOfWeek

# CloudKit field name -> RecurrenceRule attribute for the plain integer lists.
INT_SELECTOR_FIELDS: dict[str, str] = {
    "DaysOfTheMonth": "days_of_the_month",
    "MonthsOfTheYear": "months_of_the_year",
    "WeeksOfTheYear": "weeks_of_the_year",
    "DaysOfTheYear": "days_of_the_year",
    "SetPositions": "set_positions",
}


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
