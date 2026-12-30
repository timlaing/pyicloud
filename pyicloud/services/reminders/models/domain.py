"""Domain models for reminders and related data structures."""

from datetime import datetime
from enum import IntEnum
from typing import Literal

from pydantic import Field

from pyicloud.common.models import FrozenServiceModel, MutableServiceModel


class EarlyReminderUnit(IntEnum):
    """Unit for an early-reminder offset relative to the due date."""

    HOURS = 1
    DAYS = 2


class EarlyReminder(FrozenServiceModel):
    """An "Early Reminder" alert set before a reminder is due.

    Mirrors the app's ``dueDateDeltaAlerts`` payload: ``count`` is the offset
    and is negative (before the due date), so "3 hours before" is
    ``EarlyReminder(count=-3, unit=EarlyReminderUnit.HOURS)``.
    """

    count: int = Field(le=0)
    unit: EarlyReminderUnit = EarlyReminderUnit.HOURS
    identifier: str = ""
    creation_date: float | None = None


class UrgentPresentationAlarms(FrozenServiceModel):
    """Decoded "Urgent" presentation-alarm state (iOS 26.2+).

    Stored as an asset (``UrgentPresentationAlarmsAsData``) holding a small
    JSON document, plus a checksum string (``UrgentPresentationAlarmsChecksum``)
    the schema marks as encrypted. ``person_id`` is per-account and is only
    available from a reminder where the app itself enabled Urgent.
    """

    enabled: bool = False
    person_id: str | None = None
    modified_on: float | None = None
    minimum_supported_version: int | None = None
    checksum: str | None = None


class ZonedRemindersRecord(MutableServiceModel):
    """A record's database scope and zone identity, retained for later operations."""

    scope: str = "private"
    zone_name: str = "Reminders"
    zone_owner: str | None = None


class Reminder(ZonedRemindersRecord):
    """A reminder in a reminders list with metadata and related IDs."""

    id: str
    list_id: str
    title: str
    desc: str = ""
    completed: bool = False
    completed_date: datetime | None = None
    due_date: datetime | None = None
    start_date: datetime | None = None
    priority: int = 0
    flagged: bool = False
    all_day: bool = False
    deleted: bool = False
    time_zone: str | None = None
    alarm_ids: list[str] = Field(default_factory=list)
    hashtag_ids: list[str] = Field(default_factory=list)
    attachment_ids: list[str] = Field(default_factory=list)
    recurrence_rule_ids: list[str] = Field(default_factory=list)
    parent_reminder_id: str | None = None
    early_reminders: tuple[EarlyReminder, ...] = ()
    urgent: UrgentPresentationAlarms | None = None
    created: datetime | None = None
    modified: datetime | None = None
    record_change_tag: str | None = None
    # A failed read is not editable empty text. Preserve affected field names
    # so update can refuse before re-encoding either document.
    undecodable_text_fields: tuple[str, ...] = ()
    # Text as last read from (or written to) the server. ``update`` only writes
    # a text document the caller changed, so a stale object does not revert an
    # edit made on a device in the meantime. ``None`` means unknown.
    server_title: str | None = Field(default=None, repr=False)
    server_desc: str | None = Field(default=None, repr=False)
    # Account id Apple only reveals inside a stored early-reminder payload.
    # Kept so set_early_reminders can write a payload the app recognises.
    early_reminder_account_id: str | None = Field(default=None, repr=False)


class ReminderChangeEvent(FrozenServiceModel):
    """Incremental reminder change event emitted by ``iter_changes()``."""

    type: Literal["updated", "deleted"]
    reminder_id: str
    reminder: Reminder | None = None


class RemindersList(ZonedRemindersRecord):
    """A collection of reminders with list metadata."""

    id: str
    title: str
    color: str | None = None
    count: int = 0
    badge_emblem: str | None = None
    sorting_style: str | None = None
    is_group: bool = False
    deleted: bool = False
    reminder_ids: list[str] = Field(default_factory=list)
    guid: str | None = None
    record_change_tag: str | None = None


class ListSection(ZonedRemindersRecord):
    """A named section of a list."""

    id: str
    list_id: str
    name: str
    # Stable identifier Apple clients use for built-in sections; for a custom
    # section it equals the name it was created with.
    canonical_name: str | None = None
    record_change_tag: str | None = None


# --- Alarm records ---


class Alarm(ZonedRemindersRecord):
    """Container for alarm triggers, referenced by Reminder.alarm_ids."""

    id: str
    alarm_uid: str
    reminder_id: str
    trigger_id: str
    record_change_tag: str | None = None


class Proximity(IntEnum):
    """Geofence proximity direction."""

    ARRIVING = 1
    LEAVING = 2


class LocationTrigger(ZonedRemindersRecord):
    """Location-based alarm trigger (geofence)."""

    id: str
    alarm_id: str
    title: str = ""
    address: str = ""
    latitude: float = 0.0
    longitude: float = 0.0
    radius: float = Field(default=0.0, ge=0.0)
    proximity: Proximity = Proximity.ARRIVING
    location_uid: str = ""
    record_change_tag: str | None = None


class DateComponents(FrozenServiceModel):
    """Decoded date components carried by a date alarm trigger.

    Read from the CloudKit ``DateComponentsData`` field, which Reminders writes
    as JSON. ``NSKeyedArchiver`` archives of ``NSDateComponents`` are also read.
    Every component is optional: an alarm can specify a full timestamp, a
    time-of-day only, or a date without a time.
    """

    era: int | None = None
    year: int | None = None
    month: int | None = None
    day: int | None = None
    hour: int | None = None
    minute: int | None = None
    second: int | None = None
    nanosecond: int | None = None
    weekday: int | None = None
    weekday_ordinal: int | None = None
    week_of_month: int | None = None
    week_of_year: int | None = None
    year_for_week_of_year: int | None = None
    quarter: int | None = None
    leap_month: bool | None = None
    repeated_day: bool | None = None
    time_zone: str | None = None


class DateTrigger(ZonedRemindersRecord):
    """Date-based (temporal) alarm trigger."""

    id: str
    alarm_id: str
    date_components: DateComponents | None = None
    record_change_tag: str | None = None


class VehicleTrigger(ZonedRemindersRecord):
    """Vehicle alarm trigger with Apple's event code preserved as received."""

    id: str
    alarm_id: str
    trigger_type: Literal["Vehicle"] = "Vehicle"
    event: int | None = None
    record_change_tag: str | None = None


# --- Attachment records ---


class URLAttachment(ZonedRemindersRecord):
    """URL attachment on a reminder."""

    id: str
    reminder_id: str
    url: str = ""
    uti: str = "public.url"
    record_change_tag: str | None = None


class ImageAttachment(ZonedRemindersRecord):
    """Image attachment on a reminder."""

    id: str
    reminder_id: str
    file_asset_url: str = ""
    filename: str = ""
    file_size: int = Field(default=0, ge=0)
    width: int = Field(default=0, ge=0)
    height: int = Field(default=0, ge=0)
    uti: str = "public.jpeg"
    record_change_tag: str | None = None


# --- Hashtag records ---


class Hashtag(ZonedRemindersRecord):
    """Tag associated with a reminder."""

    id: str
    name: str
    reminder_id: str
    created: datetime | None = None
    record_change_tag: str | None = None


# --- Recurrence rules ---


class RecurrenceFrequency(IntEnum):
    """Recurrence frequency type.

    The values mirror Apple's wire encoding in ``RecurrenceRule.Frequency``
    exactly: the field on the wire is zero-based (``0`` daily ... ``4``
    hourly), so ``int(frequency)`` is the value to write and the value read
    back. ``HOURLY`` only exists in Reminders; EventKit has no hourly
    frequency and falls back to daily for it. Earlier releases were one-based
    and wrote every frequency one step late on the wire (a weekly rule landed
    as monthly).
    """

    DAILY = 0
    WEEKLY = 1
    MONTHLY = 2
    YEARLY = 3
    HOURLY = 4


class RecurrenceDayOfWeek(FrozenServiceModel):
    """One day-of-week entry in a recurrence rule.

    Apple stores these as a JSON array in the ``DaysOfTheWeek`` bytes field,
    e.g. ``[{"dayOfTheWeek": 2, "weekNumber": 0}]``. ``day_of_the_week`` uses
    Apple's one-based weekday numbering (1 Sunday ... 7 Saturday);
    ``week_number`` is 0 for every week, or 1-5 for "the first Monday".
    """

    day_of_the_week: int = Field(ge=1, le=7)
    week_number: int = Field(default=0, ge=0)


class RecurrenceRule(ZonedRemindersRecord):
    """Recurrence rule for a repeating reminder."""

    id: str
    reminder_id: str
    frequency: RecurrenceFrequency = RecurrenceFrequency.DAILY
    # An unrecognised upstream Frequency is kept as a status instead of being
    # silently reported as daily. It is internal state, so it is not serialized.
    frequency_invalid: bool = Field(default=False, exclude=True, repr=False)
    interval: int = Field(default=1, ge=1)
    occurrence_count: int = Field(default=0, ge=0)  # 0 == infinite
    first_day_of_week: int = Field(default=0, ge=0, le=6)
    days_of_the_week: list[RecurrenceDayOfWeek] = Field(default_factory=list)
    days_of_the_month: list[int] = Field(default_factory=list)
    months_of_the_year: list[int] = Field(default_factory=list)
    weeks_of_the_year: list[int] = Field(default_factory=list)
    days_of_the_year: list[int] = Field(default_factory=list)
    set_positions: list[int] = Field(default_factory=list)
    record_change_tag: str | None = None
