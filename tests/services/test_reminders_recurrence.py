"""Unit tests for the recurrence selector codecs."""

import base64
import json

import pytest

from pyicloud.services.reminders._recurrence import (
    decode_days_of_week,
    decode_int_selector,
    encode_days_of_week,
    encode_days_of_week_field,
    encode_int_selector_field,
)
from pyicloud.services.reminders.models import RecurrenceDayOfWeek


class TestDecodeDaysOfWeek:
    """Days-of-week payloads from BYTES, STRING, and list shapes."""

    def test_none_is_empty(self) -> None:
        """A missing field yields no entries."""
        assert not decode_days_of_week(None)

    def test_bytes_mapping_entries(self) -> None:
        """BYTES holding JSON mappings keeps day and week numbers."""
        raw = json.dumps([{"dayOfTheWeek": 2, "weekNumber": 1}]).encode()
        assert decode_days_of_week(raw) == [
            RecurrenceDayOfWeek(day_of_the_week=2, week_number=1)
        ]

    def test_string_of_integers(self) -> None:
        """An older STRING payload of day numbers is accepted."""
        assert decode_days_of_week("[2,3]") == [
            RecurrenceDayOfWeek(day_of_the_week=2),
            RecurrenceDayOfWeek(day_of_the_week=3),
        ]

    def test_list_with_snake_case_and_default_week(self) -> None:
        """Snake-case mappings and bare integers default the week to zero."""
        assert decode_days_of_week([{"day_of_the_week": 5}, 6]) == [
            RecurrenceDayOfWeek(day_of_the_week=5),
            RecurrenceDayOfWeek(day_of_the_week=6),
        ]

    @pytest.mark.parametrize("raw", [b"\xff", "not json", 3, {"day": 2}])
    def test_invalid_shapes_raise(self, raw: object) -> None:
        """Values that cannot hold a JSON array are rejected."""
        with pytest.raises(ValueError):
            decode_days_of_week(raw)

    @pytest.mark.parametrize(
        "raw",
        [
            [{"dayOfTheWeek": None}],
            [True],
            [{"dayOfTheWeek": 9}],
            [{"dayOfTheWeek": "x"}],
            [{"dayOfTheWeek": 2.9, "weekNumber": 1.9}],
            [{"dayOfTheWeek": 1e999}],
        ],
    )
    def test_invalid_entries_raise(self, raw: object) -> None:
        """Entries that are not valid weekdays are rejected."""
        with pytest.raises(ValueError):
            decode_days_of_week(raw)


class TestDecodeIntSelector:
    """Numeric selector payloads from scalar, list, and JSON shapes."""

    def test_none_is_empty(self) -> None:
        """A missing field yields no values."""
        assert not decode_int_selector(None)

    def test_scalar(self) -> None:
        """A bare integer becomes a one-item list."""
        assert decode_int_selector(5) == [5]

    def test_mixed_list(self) -> None:
        """Numeric strings in a list are coerced to integers."""
        assert decode_int_selector([1, "2"]) == [1, 2]

    def test_json_string_and_bytes(self) -> None:
        """JSON strings and bytes are decoded before coercion."""
        assert decode_int_selector("[3,4]") == [3, 4]
        assert decode_int_selector(b"[5]") == [5]

    @pytest.mark.parametrize(
        "raw",
        [True, [True], [{"a": 1}], ["x"], {"a": 1}],
    )
    def test_invalid_values_raise(self, raw: object) -> None:
        """Booleans, mappings, and non-numeric strings are rejected."""
        with pytest.raises(ValueError):
            decode_int_selector(raw)


class TestEncodeSelectors:
    """Wire encodings written back to CloudKit."""

    def test_days_of_week_bytes(self) -> None:
        """Day entries become Apple's JSON document."""
        encoded = encode_days_of_week([
            RecurrenceDayOfWeek(day_of_the_week=2),
            RecurrenceDayOfWeek(day_of_the_week=4, week_number=1),
        ])
        assert json.loads(encoded) == [
            {"dayOfTheWeek": 2, "weekNumber": 0},
            {"dayOfTheWeek": 4, "weekNumber": 1},
        ]

    def test_days_of_week_field(self) -> None:
        """The CloudKit field is base64 BYTES holding a JSON array."""
        empty = encode_days_of_week_field([])
        assert empty["type"] == "BYTES"
        assert json.loads(base64.b64decode(empty["value"])) == []
        field = encode_days_of_week_field([RecurrenceDayOfWeek(day_of_the_week=1)])
        assert field["type"] == "BYTES"
        assert json.loads(base64.b64decode(field["value"])) == [
            {"dayOfTheWeek": 1, "weekNumber": 0}
        ]

    def test_int_selector_field(self) -> None:
        """Numeric selectors are base64 BYTES holding a JSON array."""
        for values in ([], [1, -1]):
            field = encode_int_selector_field(values)
            assert field["type"] == "BYTES"
            assert json.loads(base64.b64decode(field["value"])) == values

    def test_int_selector_field_round_trips(self) -> None:
        """Encoded numeric selectors decode back to the same values."""
        field = encode_int_selector_field([1, 15, -1])
        assert decode_int_selector(base64.b64decode(field["value"])) == [1, 15, -1]
