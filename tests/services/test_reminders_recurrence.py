"""Unit tests for recurrence selector codecs and write validation."""

import base64
import json
from unittest.mock import MagicMock

import pytest

from pyicloud.common.cloudkit import CKModifyResponse
from pyicloud.services import reminders
from pyicloud.services.reminders import RemindersService, validate_recurrence_rule
from pyicloud.services.reminders._recurrence import (
    decode_days_of_week,
    decode_int_selector,
    encode_days_of_week,
    encode_days_of_week_field,
    encode_int_selector_field,
)
from pyicloud.services.reminders.models import (
    RecurrenceDayOfWeek,
    RecurrenceFrequency,
    RecurrenceRule,
    Reminder,
)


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


_NUMERIC_SELECTORS = (
    ("days_of_the_month", 31, True),
    ("months_of_the_year", 12, False),
    ("weeks_of_the_year", 53, True),
    ("days_of_the_year", 366, True),
    ("set_positions", 366, True),
)


class TestValidateSelectors:
    """Check write-only selector bounds, uniqueness, and combinations."""

    def test_public_export(self) -> None:
        """The validator is part of the Reminders package's public API."""
        assert "validate_recurrence_rule" in reminders.__all__

    @pytest.mark.parametrize(("selector", "limit", "signed"), _NUMERIC_SELECTORS)
    def test_numeric_selector_limits(
        self, selector: str, limit: int, signed: bool
    ) -> None:
        """Both endpoints are accepted and out-of-range values and duplicates fail."""
        rule = RecurrenceRule(
            id="foo", reminder_id="foo", frequency=RecurrenceFrequency.YEARLY
        )
        day = RecurrenceDayOfWeek(day_of_the_week=1)
        rule.days_of_the_week = [day]
        valid = [-limit, -1, 1, limit] if signed else [1, limit]
        validate_recurrence_rule(rule.model_copy(update={selector: valid}))

        invalid = (0, limit + 1, -limit - 1 if signed else -1)
        for value in invalid:
            candidate = rule.model_copy(update={selector: [value]})
            with pytest.raises(ValueError, match=rf"{selector}.*outside"):
                validate_recurrence_rule(candidate)
        duplicate_rule = rule.model_copy(update={selector: [1, 1]})
        with pytest.raises(ValueError, match=rf"{selector}.*duplicate"):
            validate_recurrence_rule(duplicate_rule)

    @pytest.mark.parametrize("bad_value", [True, False, 1.0, 2.5])
    @pytest.mark.parametrize(("selector", "_limit", "_signed"), _NUMERIC_SELECTORS)
    def test_numeric_selector_rejects_non_int(
        self, selector: str, _limit: int, _signed: bool, bad_value: object
    ) -> None:
        """Bool and float values bypassing Pydantic are rejected."""
        rule = RecurrenceRule(
            id="foo",
            reminder_id="foo",
            frequency=RecurrenceFrequency.YEARLY,
            days_of_the_week=[RecurrenceDayOfWeek(day_of_the_week=1)],
        )
        object.__setattr__(rule, selector, [bad_value])
        with pytest.raises(ValueError, match=rf"{selector} entries must be integers"):
            validate_recurrence_rule(rule)

    def test_distinct_weekday_pairs(self) -> None:
        """A weekday may appear with several ordinals, but never the same pair."""
        first = RecurrenceDayOfWeek(day_of_the_week=1, week_number=1)
        rule = RecurrenceRule(
            id="foo",
            reminder_id="foo",
            frequency=RecurrenceFrequency.MONTHLY,
            days_of_the_week=[
                first,
                RecurrenceDayOfWeek(day_of_the_week=1, week_number=5),
                RecurrenceDayOfWeek(day_of_the_week=7, week_number=1),
            ],
        )
        validate_recurrence_rule(rule)
        rule.days_of_the_week.append(first)
        with pytest.raises(ValueError, match="days_of_the_week.*duplicate"):
            validate_recurrence_rule(rule)

    @pytest.mark.parametrize(
        ("weekday", "week", "error"),
        [
            (0, 0, "day_of_the_week"),
            (8, 0, "day_of_the_week"),
            (True, 0, "day_of_the_week"),
            (2.0, 0, "day_of_the_week"),
            (1, -1, "week_number"),
            (1, 6, "week_number"),
            (1, False, "week_number"),
            (1, 1.0, "week_number"),
        ],
    )
    def test_weekday_bounds(self, weekday: object, week: object, error: str) -> None:
        """Write checks guard bounds and non-int values bypassing Pydantic."""
        rule = RecurrenceRule(
            id="foo",
            reminder_id="foo",
            frequency=RecurrenceFrequency.MONTHLY,
            days_of_the_week=[
                RecurrenceDayOfWeek.model_construct(
                    day_of_the_week=weekday, week_number=week
                ),
            ],
        )
        with pytest.raises(ValueError, match=error):
            validate_recurrence_rule(rule)

    def test_frequency_invalid_skips_validation(self) -> None:
        """Direct validation returns early when frequency_invalid is True."""
        rule = RecurrenceRule(
            id="foo",
            reminder_id="foo",
            frequency_invalid=True,
            days_of_the_week=[RecurrenceDayOfWeek(day_of_the_week=2, week_number=6)],
            days_of_the_month=[99, 99],
        )
        validate_recurrence_rule(rule)

    def test_unsupported_frequency_raises_value_error(self) -> None:
        """An unrecognised frequency bypassing Pydantic raises ValueError."""
        rule = RecurrenceRule.model_construct(
            id="foo",
            reminder_id="foo",
            frequency=99,
            frequency_invalid=False,
        )
        with pytest.raises(ValueError, match="Unsupported recurrence frequency"):
            validate_recurrence_rule(rule)

    @pytest.mark.parametrize(
        ("frequency", "allowed"),
        [
            (RecurrenceFrequency.HOURLY, ()),
            (RecurrenceFrequency.DAILY, ("months_of_the_year",)),
            (RecurrenceFrequency.WEEKLY, ("days_of_the_week",)),
            (
                RecurrenceFrequency.MONTHLY,
                (
                    "days_of_the_week",
                    "days_of_the_month",
                    "months_of_the_year",
                    "set_positions",
                ),
            ),
            (
                RecurrenceFrequency.YEARLY,
                (
                    "days_of_the_week",
                    "days_of_the_month",
                    "months_of_the_year",
                    "weeks_of_the_year",
                    "days_of_the_year",
                    "set_positions",
                ),
            ),
        ],
    )
    def test_frequency_selector_matrix(
        self, frequency: RecurrenceFrequency, allowed: tuple[str, ...]
    ) -> None:
        """Each frequency accepts an empty rule and only its supported selectors."""
        rule = RecurrenceRule(id="foo", reminder_id="foo", frequency=frequency)
        validate_recurrence_rule(rule)
        weekday = RecurrenceDayOfWeek(day_of_the_week=2)
        selectors: dict[str, list[int] | list[RecurrenceDayOfWeek]] = {
            "days_of_the_week": [weekday],
            **{name: [1] for name, *_ in _NUMERIC_SELECTORS},
        }
        for selector, values in selectors.items():
            update = {selector: values}
            if selector == "set_positions" and selector in allowed:
                update["days_of_the_week"] = [weekday]
            candidate = rule.model_copy(update=update)
            if selector in allowed:
                validate_recurrence_rule(candidate)
            else:
                with pytest.raises(ValueError, match=rf"{frequency.name}.*{selector}"):
                    validate_recurrence_rule(candidate)

    def test_set_positions_need_day_or_week_selector(self) -> None:
        """A month filter alone is insufficient; a day or week selector is enough."""
        rule = RecurrenceRule(
            id="foo",
            reminder_id="foo",
            frequency=RecurrenceFrequency.YEARLY,
            months_of_the_year=[1],
            set_positions=[1],
        )
        with pytest.raises(ValueError, match="set_positions requires"):
            validate_recurrence_rule(rule)
        for selector in ("days_of_the_month", "weeks_of_the_year", "days_of_the_year"):
            validate_recurrence_rule(rule.model_copy(update={selector: [1]}))


@pytest.fixture(name="recurrence_service")
def _recurrence_service() -> tuple[RemindersService, MagicMock]:
    """Provide a Reminders service backed by an offline CloudKit mock."""
    service = RemindersService("https://example.com", MagicMock(), {})
    raw = MagicMock()
    raw.modify.return_value = CKModifyResponse(records=[], syncToken="foo")
    service._raw = raw  # pylint: disable=protected-access
    return service, raw


class TestRecurrenceWrites:
    """Validate before creating or changing any remote records."""

    def test_create_rejects_ordinal_weekdays_in_weekly_rule(
        self, recurrence_service: tuple[RemindersService, MagicMock]
    ) -> None:
        """A weekday ordinal is invalid in a weekly rule even when in range."""
        service, raw = recurrence_service
        reminder = Reminder(id="foo", list_id="foo", title="foo")
        days = [RecurrenceDayOfWeek(day_of_the_week=2, week_number=1)]
        with pytest.raises(ValueError, match="WEEKLY.*week_number=0"):
            service.create_recurrence_rule(
                reminder,
                frequency=RecurrenceFrequency.WEEKLY,
                days_of_the_week=days,
            )
        raw.modify.assert_not_called()
        assert reminder.recurrence_rule_ids == []

    def test_update_frequency_validates_retained_selectors(
        self, recurrence_service: tuple[RemindersService, MagicMock]
    ) -> None:
        """A retained month-day blocks a weekly update unless explicitly cleared."""
        service, raw = recurrence_service
        rule = RecurrenceRule(
            id="foo",
            reminder_id="foo",
            frequency=RecurrenceFrequency.MONTHLY,
            days_of_the_month=[1],
            record_change_tag="foo",
        )
        original = rule.model_copy(deep=True)
        with pytest.raises(ValueError, match="WEEKLY.*days_of_the_month"):
            service.update_recurrence_rule(
                rule, frequency=RecurrenceFrequency.WEEKLY, days_of_the_month=None
            )
        raw.modify.assert_not_called()
        assert rule == original

        service.update_recurrence_rule(
            rule, frequency=RecurrenceFrequency.WEEKLY, days_of_the_month=[]
        )
        raw.modify.assert_called_once()
        fields = raw.modify.call_args.kwargs["operations"][0].record.fields
        assert fields["Frequency"].value == int(RecurrenceFrequency.WEEKLY)
        assert json.loads(fields["DaysOfTheMonth"].value) == []
        assert rule.frequency == RecurrenceFrequency.WEEKLY
        assert rule.days_of_the_month == []

    def test_update_set_positions_validates_retained_weekdays(
        self, recurrence_service: tuple[RemindersService, MagicMock]
    ) -> None:
        """Ordinal weekdays block positions, and clearing the only day also fails."""
        service, raw = recurrence_service
        day = RecurrenceDayOfWeek(day_of_the_week=2, week_number=1)
        rule = RecurrenceRule(
            id="foo",
            reminder_id="foo",
            frequency=RecurrenceFrequency.MONTHLY,
            days_of_the_week=[day],
            record_change_tag="foo",
        )
        with pytest.raises(ValueError, match="set_positions.*ordinal weekdays"):
            service.update_recurrence_rule(rule, set_positions=[1])
        with pytest.raises(ValueError, match="set_positions requires"):
            service.update_recurrence_rule(rule, set_positions=[1], days_of_the_week=[])
        raw.modify.assert_not_called()
        assert rule.days_of_the_week == [day]
        assert rule.set_positions == []

        service.update_recurrence_rule(
            rule, set_positions=[1], days_of_the_week=[], days_of_the_month=[-1]
        )
        raw.modify.assert_called_once()
        fields = raw.modify.call_args.kwargs["operations"][0].record.fields
        assert json.loads(fields["DaysOfTheWeek"].value) == []
        assert json.loads(fields["DaysOfTheMonth"].value) == [-1]
        assert json.loads(fields["SetPositions"].value) == [1]

    def test_update_selectors_with_unknown_frequency_requires_replacement(
        self, recurrence_service: tuple[RemindersService, MagicMock]
    ) -> None:
        """A read-side fallback is not treated as the actual wire frequency."""
        service, raw = recurrence_service
        rule = RecurrenceRule(
            id="foo",
            reminder_id="foo",
            frequency_invalid=True,
            record_change_tag="foo",
            days_of_the_week=[RecurrenceDayOfWeek(day_of_the_week=2)],
        )
        with pytest.raises(ValueError, match="Provide frequency"):
            service.update_recurrence_rule(rule, days_of_the_week=[])
        raw.modify.assert_not_called()
        assert rule.frequency_invalid

        service.update_recurrence_rule(rule, interval=2)
        raw.modify.assert_called_once()
        fields = raw.modify.call_args.kwargs["operations"][0].record.fields
        assert "Frequency" not in fields
        assert "DaysOfTheWeek" not in fields
        assert rule.frequency_invalid

        raw.modify.reset_mock()
        service.update_recurrence_rule(rule, frequency=RecurrenceFrequency.WEEKLY)
        raw.modify.assert_called_once()
        assert rule.frequency == RecurrenceFrequency.WEEKLY
        assert not rule.frequency_invalid

    def test_scalar_update_preserves_legacy_selectors_with_unknown_frequency(
        self, recurrence_service: tuple[RemindersService, MagicMock]
    ) -> None:
        """An interval-only write neither validates nor sends legacy selectors."""
        service, raw = recurrence_service
        legacy_day = RecurrenceDayOfWeek(day_of_the_week=4, week_number=6)
        rule = RecurrenceRule(
            id="foo",
            reminder_id="foo",
            frequency_invalid=True,
            record_change_tag="foo",
            days_of_the_week=[legacy_day],
            days_of_the_month=[15, 15],
        )

        service.update_recurrence_rule(rule, interval=2)

        raw.modify.assert_called_once()
        fields = raw.modify.call_args.kwargs["operations"][0].record.fields
        assert fields["Interval"].value == 2
        assert "Frequency" not in fields
        assert "DaysOfTheWeek" not in fields
        assert "DaysOfTheMonth" not in fields
        assert rule.interval == 2
        assert rule.frequency_invalid
        assert rule.days_of_the_week == [legacy_day]
        assert rule.days_of_the_month == [15, 15]
