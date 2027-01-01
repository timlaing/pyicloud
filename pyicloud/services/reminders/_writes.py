"""Write-side orchestration for the Reminders service."""

from __future__ import annotations

import base64
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import time
from typing import Any, cast
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pyicloud.common.cloudkit import (
    CKErrorItem,
    CKModifyOperation,
    CKModifyResponse,
    CKRecord,
    CKWriteFields,
    CKWriteParent,
    CKWriteRecord,
    CKZoneIDReq,
)

from ._constants import _REMINDERS_ZONE_REQ
from ._mappers import Attachment, RemindersRecordMapper
from ._protocol import (
    _APPLE_EPOCH_OFFSET,
    _URGENT_PRESENTATION_ALARMS_MIN_VERSION,
    _as_raw_id,
    _as_record_name,
    _decode_crdt_document,
    _decode_due_date_delta_alerts,
    _edit_crdt_document,
    _encode_crdt_document,
    _encode_due_date_delta_alerts,
    _encode_urgent_presentation_alarms,
    _generate_resolution_token_map,
    _merge_resolution_token_map,
    _ref_name,
)
from ._recurrence import (
    encode_days_of_week_field,
    encode_int_selector_field,
)
from ._support import (
    _assert_modify_success,
    _assert_read_success,
    _raise_record_errors,
    _refresh_record_change_tag,
    _response_record_change_tag,
)
from .exceptions import CRDTDecodeError, CRDTStructureError, RemindersApiError
from .models import (
    Alarm,
    AlarmWithTrigger,
    DateComponents,
    DateTrigger,
    EarlyReminder,
    Hashtag,
    ImageAttachment,
    LocationTrigger,
    Proximity,
    RecurrenceDayOfWeek,
    RecurrenceFrequency,
    RecurrenceRule,
    Reminder,
    RemindersList,
    UrgentPresentationAlarms,
    URLAttachment,
)

_LOGGER = logging.getLogger(__name__)
_SCALAR_FIELDS: dict[str, str] = {
    "frequency": "Frequency",
    "interval": "Interval",
    "occurrence_count": "OccurrenceCount",
    "first_day_of_week": "FirstDayOfTheWeek",
}
_INT_SELECTOR_FIELDS: dict[str, str] = {
    "days_of_the_month": "DaysOfTheMonth",
    "months_of_the_year": "MonthsOfTheYear",
    "weeks_of_the_year": "WeeksOfTheYear",
    "days_of_the_year": "DaysOfTheYear",
    "set_positions": "SetPositions",
}


def _zone_key(value: datetime | None) -> str | None:
    """Return the IANA key of ``value``'s tzinfo when it names a zone."""
    if value is None:
        return None
    key = getattr(value.tzinfo, "key", None)
    return key if isinstance(key, str) and key else None


def _default_time_zone(due_date: datetime | None, all_day: bool) -> str | None:
    """Return the IANA time zone name to store with a timed ``due_date``.

    Apple devices treat a due date without ``TimeZone`` as floating time and
    show its UTC clock time as local time. A ``zoneinfo.ZoneInfo`` carries its
    IANA name, and naive or UTC values are stored as UTC. A fixed non-UTC
    offset has no IANA name, so ``None`` is returned and the caller has to pass
    ``time_zone`` explicitly. All-day reminders stay floating, as on devices.
    """
    if due_date is None or all_day:
        return None
    key = _zone_key(due_date)
    if key:
        return key
    if due_date.tzinfo is None or due_date.utcoffset() == timedelta(0):
        return "UTC"
    return None


def _filled_time_zone(reminder: Reminder) -> str | None:
    """Return the time zone ``update()`` should fill in for ``reminder``.

    Only a ``ZoneInfo`` due date names the caller's zone unambiguously; a UTC
    value may be a floating time read back from the server, so it is left unset
    rather than guessed. An already-set zone and all-day reminders are left
    alone. Returns ``None`` when nothing is filled.
    """
    if reminder.time_zone or reminder.all_day or reminder.due_date is None:
        return None
    return _zone_key(reminder.due_date)


def _due_date_field(due_date: datetime) -> dict[str, Any]:
    """Encode a due date; naive values are treated as UTC."""
    if due_date.tzinfo is None:
        due_date = due_date.replace(tzinfo=timezone.utc)
    return {"type": "TIMESTAMP", "value": int(due_date.timestamp() * 1000)}


def _date_alarm_time(
    due_date: datetime | None, all_day: bool, time_zone: str | None
) -> datetime:
    """Return the due date in its own time zone, for a date alarm.

    Apple's date alarm repeats the due date as calendar components in the
    reminder's time zone, so it needs a timed due date and an IANA zone name.
    Naive due dates are treated as UTC, as for the due date itself.
    """
    if due_date is None or all_day:
        raise ValueError("A date alarm needs a timed due date")
    if not time_zone:
        raise ValueError("A date alarm needs an IANA time zone")
    try:
        zone = ZoneInfo(time_zone)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise ValueError(f"Unknown time zone for a date alarm: {time_zone}") from exc
    if due_date.tzinfo is None:
        due_date = due_date.replace(tzinfo=timezone.utc)
    return due_date.astimezone(zone)


def reminder_date_alarm_time(reminder: Reminder) -> datetime:
    """Return when a date alarm of ``reminder`` fires, in its own time zone.

    Raises ``ValueError`` when the reminder cannot have a date alarm: no timed
    due date, or no known IANA time zone.
    """
    time_zone = reminder.time_zone or _default_time_zone(
        reminder.due_date, reminder.all_day
    )
    return _date_alarm_time(reminder.due_date, reminder.all_day, time_zone)


def _date_alarm_components(value: datetime) -> dict[str, Any]:
    """Encode ``value`` as the JSON ``DateComponentsData`` Reminders writes."""
    zone = cast(ZoneInfo, value.tzinfo)
    components = {
        "era": 1,
        "year": value.year,
        "month": value.month,
        "day": value.day,
        "hour": value.hour,
        "minute": value.minute,
        "second": value.second,
        "isLeapMonth": False,
        "timeZone": {"identifier": zone.key},
    }
    encoded = json.dumps(components, separators=(",", ":")).encode("utf-8")
    return {"type": "BYTES", "value": base64.b64encode(encoded).decode("ascii")}


def _due_date_nonce(token_map: object) -> float:
    """Return the due-date revision a date alarm belongs to.

    Reminders written by Apple devices store the ``dueDate`` resolution token
    in the alarm as ``counter * 100_000_000_000 + modificationTime``.
    """
    token: object = None
    if isinstance(token_map, str):
        try:
            parsed = json.loads(token_map)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and isinstance(parsed.get("map"), dict):
            token = parsed["map"].get("dueDate")
    if isinstance(token, dict):
        try:
            return int(token["counter"]) * 100_000_000_000 + float(
                token["modificationTime"]
            )
        except (KeyError, TypeError, ValueError):
            pass
    return 100_000_000_000 + time.time() - _APPLE_EPOCH_OFFSET


class RemindersWriteAPI:
    """Encapsulates mutation behavior for the Reminders service."""

    def __init__(
        self,
        get_raw: Callable[[], Any],
        mapper: RemindersRecordMapper,
        logger: logging.Logger,
        *,
        account_id: str | None = None,
        zone_id: CKZoneIDReq | None = None,
        scope: str = "private",
    ) -> None:
        self._get_raw = get_raw
        self._zone_id = zone_id or _REMINDERS_ZONE_REQ
        self._route: dict[str, Any] = {
            "scope": scope,
            "zone_name": self._zone_id.zoneName,
            "zone_owner": self._zone_id.ownerRecordName,
        }
        self._mapper = mapper
        self._logger = logger
        # The signed-in account's directory id; Apple stores it in the
        # early-reminder payload, so it doubles as the default account id
        # when no app-written payload has revealed one yet.
        self._account_id = account_id

    @staticmethod
    def _reminder_record_name(reminder_id: str) -> str:
        """Normalize reminder IDs so writes accept shorthand and canonical forms."""
        return _as_record_name(reminder_id, "Reminder")

    @property
    def route(self) -> tuple[str, str, str | None]:
        """Return this writer's ``(scope, zone_name, zone_owner)`` route."""
        return (
            self._route["scope"],
            self._route["zone_name"],
            self._route["zone_owner"],
        )

    @staticmethod
    def _validated_location_trigger(
        *,
        trigger_id: str,
        alarm_id: str,
        title: str,
        address: str,
        latitude: float,
        longitude: float,
        radius: float,
        proximity: Proximity,
        location_uid: str,
    ) -> LocationTrigger:
        """Validate geofence data before sending a remote write."""
        return LocationTrigger(
            id=trigger_id,
            alarm_id=alarm_id,
            title=title,
            address=address,
            latitude=latitude,
            longitude=longitude,
            radius=radius,
            proximity=proximity,
            location_uid=location_uid,
        )

    @staticmethod
    def _validated_image_attachment(
        attachment: ImageAttachment,
        *,
        uti: str | None = None,
        filename: str | None = None,
        file_size: int | None = None,
        width: int | None = None,
        height: int | None = None,
    ) -> ImageAttachment:
        """Validate image metadata updates before sending a remote write."""
        return ImageAttachment(
            id=attachment.id,
            reminder_id=attachment.reminder_id,
            file_asset_url=attachment.file_asset_url,
            filename=attachment.filename if filename is None else filename,
            file_size=attachment.file_size if file_size is None else int(file_size),
            width=attachment.width if width is None else int(width),
            height=attachment.height if height is None else int(height),
            uti=attachment.uti if uti is None else uti,
            record_change_tag=attachment.record_change_tag,
        )

    @classmethod
    def _validated_recurrence_rule(
        cls,
        *,
        recurrence_id: str,
        reminder_id: str,
        frequency: RecurrenceFrequency,
        interval: int,
        occurrence_count: int,
        first_day_of_week: int,
        days_of_the_week: list[RecurrenceDayOfWeek] | None = None,
        days_of_the_month: list[int] | None = None,
        months_of_the_year: list[int] | None = None,
        weeks_of_the_year: list[int] | None = None,
        days_of_the_year: list[int] | None = None,
        set_positions: list[int] | None = None,
        record_change_tag: str | None = None,
    ) -> RecurrenceRule:
        """Validate recurrence values before mutating remote state."""
        return RecurrenceRule(
            id=_as_record_name(recurrence_id, "RecurrenceRule"),
            reminder_id=cls._reminder_record_name(reminder_id),
            frequency=frequency,
            interval=interval,
            occurrence_count=occurrence_count,
            first_day_of_week=first_day_of_week,
            days_of_the_week=days_of_the_week or [],
            days_of_the_month=days_of_the_month or [],
            months_of_the_year=months_of_the_year or [],
            weeks_of_the_year=weeks_of_the_year or [],
            days_of_the_year=days_of_the_year or [],
            set_positions=set_positions or [],
            record_change_tag=record_change_tag,
        )

    @staticmethod
    def _completion_datetime(
        *,
        completed: bool,
        completed_date: datetime | None,
        now_ms: int,
    ) -> datetime | None:
        """Resolve the completion timestamp to persist for a reminder write."""
        if not completed:
            return None
        if completed_date is None:
            return datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc)
        if completed_date.tzinfo is None:
            return completed_date.replace(tzinfo=timezone.utc)
        return completed_date

    @staticmethod
    def _write_record(
        *,
        record_name: str,
        record_type: str,
        fields: dict[str, Any],
        record_change_tag: str | None = None,
        parent_record_name: str | None = None,
    ) -> CKWriteRecord:
        """Build a typed CloudKit modify-record payload."""
        parent = None
        if parent_record_name:
            parent = CKWriteParent(recordName=parent_record_name)

        return CKWriteRecord(
            recordName=record_name,
            recordType=record_type,
            recordChangeTag=record_change_tag,
            fields=cast(CKWriteFields, fields),
            parent=parent,
        )

    def _build_linked_ids_update_op(
        self,
        *,
        reminder: Reminder,
        field_name: str,
        token_field_name: str,
        raw_ids: list[str],
    ) -> CKModifyOperation:
        """Build a Reminder update operation for an ID-list field.

        The server's current ResolutionTokenMap is read and only the tokens of
        the written fields are bumped, so the other fields' tokens (due date,
        title, hashtags, ...) survive the write.
        """
        now_ms = int(time.time() * 1000)
        reminder_record_name = self._reminder_record_name(reminder.id)
        token_map = self._merged_token_map(
            reminder_record_name, [token_field_name, "lastModifiedDate"]
        )
        return CKModifyOperation(
            operationType="update",
            record=self._write_record(
                record_name=reminder_record_name,
                record_type="Reminder",
                record_change_tag=reminder.record_change_tag,
                fields={
                    field_name: {"type": "STRING_LIST", "value": raw_ids},
                    "ResolutionTokenMap": {"type": "STRING", "value": token_map},
                    "LastModifiedDate": {"type": "TIMESTAMP", "value": now_ms},
                },
            ),
        )

    def _merged_token_map(self, record_name: str, fields_modified: list[str]) -> str:
        """Return the server's ResolutionTokenMap with ``fields_modified`` bumped."""
        current_fields = self._lookup_current_fields(record_name)
        return _merge_resolution_token_map(
            current_fields.get_value("ResolutionTokenMap")
            if current_fields is not None
            else None,
            fields_modified,
        )

    def _submit_single_record_update(
        self,
        *,
        operation_name: str,
        record_name: str,
        record_type: str,
        record_change_tag: str | None,
        fields: dict[str, Any],
        model_obj: Any,
    ) -> CKModifyResponse:
        """Run a one-record update and refresh the local object's change tag."""
        op = CKModifyOperation(
            operationType="update",
            record=self._write_record(
                record_name=record_name,
                record_type=record_type,
                record_change_tag=record_change_tag,
                fields=fields,
            ),
        )
        modify_response = self._get_raw().modify(
            operations=[op],
            zone_id=self._zone_id,
        )
        _assert_modify_success(modify_response, operation_name)
        _refresh_record_change_tag(modify_response, model_obj, record_name)
        return cast(CKModifyResponse, modify_response)

    def _lookup_created_reminder(self, record_name: str) -> Reminder:
        """Fetch a freshly-created reminder by record name."""
        resp = self._get_raw().lookup(
            record_names=[record_name],
            zone_id=self._zone_id,
        )
        _assert_read_success(resp.records, "Lookup reminder")

        for rec in resp.records:
            if isinstance(rec, CKRecord) and rec.recordName == record_name:
                return self._mapper.record_to_reminder(rec)

        raise LookupError(f"Reminder not found: {record_name}")

    def _create_linked_child(
        self,
        *,
        reminder: Reminder,
        reminder_ids_attr: str,
        prefix: str,
        record_type: str,
        field_name: str,
        token_field_name: str,
        child_fields: dict[str, Any],
        operation_name: str,
    ) -> tuple[str, CKModifyResponse]:
        """Create a linked child record and update the reminder ID list."""
        child_uuid = str(uuid.uuid4()).upper()
        child_record_name = f"{prefix}/{child_uuid}"
        reminder_record_name = self._reminder_record_name(reminder.id)
        linked_ids = [
            _as_raw_id(x, prefix) for x in (getattr(reminder, reminder_ids_attr) or [])
        ]
        linked_ids.append(child_uuid)

        reminder_op = self._build_linked_ids_update_op(
            reminder=reminder,
            field_name=field_name,
            token_field_name=token_field_name,
            raw_ids=linked_ids,
        )
        child_op = CKModifyOperation(
            operationType="create",
            record=self._write_record(
                record_name=child_record_name,
                record_type=record_type,
                fields=child_fields,
                parent_record_name=None
                if record_type == "Hashtag"
                else reminder_record_name,
            ),
        )

        modify_response = self._get_raw().modify(
            operations=[reminder_op, child_op],
            zone_id=self._zone_id,
            atomic=True,
        )
        _assert_modify_success(modify_response, operation_name)

        setattr(reminder, reminder_ids_attr, linked_ids)
        _refresh_record_change_tag(modify_response, reminder, reminder_record_name)
        return child_record_name, modify_response

    def _delete_linked_child(
        self,
        *,
        reminder: Reminder,
        reminder_ids_attr: str,
        child: Any,
        prefix: str,
        record_type: str,
        field_name: str,
        token_field_name: str,
        operation_name: str,
    ) -> None:
        """Delete a linked child record and update the reminder ID list."""
        child_record_name = _as_record_name(child.id, prefix)
        child_uuid = _as_raw_id(child_record_name, prefix)
        reminder_record_name = self._reminder_record_name(reminder.id)
        child_reminder_id = getattr(child, "reminder_id", None)
        if child_reminder_id and (
            self._reminder_record_name(child_reminder_id) != reminder_record_name
        ):
            raise ValueError(
                f"{prefix} child {child_record_name} is linked to "
                f"{self._reminder_record_name(child_reminder_id)}, not "
                f"{reminder_record_name}"
            )

        child_route = (
            getattr(child, "scope", "private"),
            getattr(child, "zone_name", "Reminders"),
            getattr(child, "zone_owner", None),
        )
        if child_route != self.route:
            raise ValueError(
                f"{prefix} child {child_record_name} has a different zone route"
            )

        linked_ids = [
            _as_raw_id(x, prefix)
            for x in (getattr(reminder, reminder_ids_attr) or [])
            if _as_raw_id(x, prefix) != child_uuid
        ]
        reminder_op = self._build_linked_ids_update_op(
            reminder=reminder,
            field_name=field_name,
            token_field_name=token_field_name,
            raw_ids=linked_ids,
        )

        hard_delete = record_type == "Hashtag"
        child_fields: dict[str, Any] = {}
        if not hard_delete:
            child_fields["Deleted"] = {"type": "INT64", "value": 1}
            if child_reminder_id:
                child_fields["Reminder"] = {
                    "type": "REFERENCE",
                    "value": {
                        "recordName": self._reminder_record_name(child_reminder_id),
                        "action": "VALIDATE",
                    },
                }

        child_op = CKModifyOperation(
            operationType="delete" if hard_delete else "update",
            record=self._write_record(
                record_name=child_record_name,
                record_type=record_type,
                record_change_tag=getattr(child, "record_change_tag", None),
                fields=child_fields,
            ),
        )

        modify_response = self._get_raw().modify(
            operations=[reminder_op, child_op],
            zone_id=self._zone_id,
            atomic=True,
        )
        _assert_modify_success(modify_response, operation_name)

        setattr(reminder, reminder_ids_attr, linked_ids)
        _refresh_record_change_tag(modify_response, reminder, reminder_record_name)
        _refresh_record_change_tag(modify_response, child, child_record_name)

    def _manual_list_order_update(
        self, list_id: str, reminder_uuid: str
    ) -> CKModifyOperation | None:
        """Append a top-level reminder to a manual list using its current revision."""
        raw = self._get_raw()
        response = raw.lookup(record_names=[list_id], zone_id=self._zone_id)
        _assert_read_success(response.records, "Look up list before creating reminder")
        for record in response.records:
            if (
                isinstance(record, CKRecord)
                and record.recordName == list_id
                and record.recordType == "List"
            ):
                if record.fields.get_value("SortingStyle") != "manual":
                    return None
                return self._build_list_order_update(record, reminder_uuid)
        return None

    def _build_list_order_update(
        self, record: CKRecord, reminder_uuid: str
    ) -> CKModifyOperation:
        """Append ``reminder_uuid`` to a manual list's order."""
        reminder_ids = self._mapper.reminder_ids_for_list_record(record)
        reminder_ids.append(reminder_uuid)
        return self._list_order_operation(record, reminder_ids)

    def _list_order_operation(
        self, record: CKRecord, reminder_ids: list[str]
    ) -> CKModifyOperation:
        """Write ``reminder_ids`` as a manual list's order.

        Keeps the existing order representation and advances its sync token.
        """
        if not record.recordChangeTag:
            raise RemindersApiError(
                f"Manual reminder list {record.recordName} has no change tag"
            )
        payload = json.dumps(reminder_ids, separators=(",", ":"))
        current_fields = record.fields
        field_name = "ReminderIDs"
        token_field_name = "reminderIDs"
        order_field: dict[str, Any] = {"type": "STRING", "value": payload}
        if (
            current_fields.get_value(field_name) is None
            and current_fields.get_value("ReminderIDsAsset") is not None
        ):
            field_name = "ReminderIDsAsset"
            token_field_name = "reminderIDsAsset"
            token = self._get_raw().upload_asset(
                record_type="List",
                field_name=field_name,
                record_name=record.recordName,
                data=payload.encode("utf-8"),
                zone_id=self._zone_id,
            )
            order_field = {
                "type": "ASSETID",
                "value": token.model_dump(mode="json", exclude_none=True),
            }
        return CKModifyOperation(
            operationType="update",
            record=self._write_record(
                record_name=record.recordName,
                record_type="List",
                record_change_tag=record.recordChangeTag,
                fields={
                    field_name: order_field,
                    "ResolutionTokenMap": {
                        "type": "STRING",
                        "value": _merge_resolution_token_map(
                            current_fields.get_value("ResolutionTokenMap"),
                            [token_field_name],
                        ),
                    },
                },
            ),
        )

    def create(
        self,
        list_id: str,
        title: str,
        desc: str = "",
        completed: bool = False,
        due_date: datetime | None = None,
        priority: int = 0,
        flagged: bool = False,
        all_day: bool = False,
        time_zone: str | None = None,
        parent_reminder_id: str | None = None,
        *,
        alarm: bool = False,
    ) -> Reminder:
        """Create a new Reminder inside a List, optionally as a child reminder.

        With ``alarm=True``, a date alarm at the due date is created in the
        same atomic request, so the reminder alerts on Apple devices.
        """
        time_zone = time_zone or _default_time_zone(due_date, all_day)
        alarm_time = _date_alarm_time(due_date, all_day, time_zone) if alarm else None
        reminder_uuid = str(uuid.uuid4()).upper()
        record_name = f"Reminder/{reminder_uuid}"

        title_doc = _encode_crdt_document(title)
        notes_doc = _encode_crdt_document(desc)

        fields_mod = [
            "allDay",
            "titleDocument",
            "notesDocument",
            "parentReminder",
            "priority",
            "icsDisplayOrder",
            "creationDate",
            "list",
            "flagged",
            "completed",
            "completionDate",
            "lastModifiedDate",
            "recurrenceRuleIDs",
            "dueDate",
            "timeZone",
        ]
        alarm_uuid = str(uuid.uuid4()).upper()
        if alarm_time is not None:
            fields_mod.append("alarmIDs")
        token_map = _generate_resolution_token_map(fields_mod)
        now_ms = int(time.time() * 1000)

        record_fields: dict[str, Any] = {
            "AllDay": {"type": "INT64", "value": 1 if all_day else 0},
            "Completed": {"type": "INT64", "value": 1 if completed else 0},
            "CompletionDate": {
                "type": "TIMESTAMP",
                "value": now_ms if completed else None,
            },
            "CreationDate": {"type": "TIMESTAMP", "value": now_ms},
            "Deleted": {"type": "INT64", "value": 0},
            "Flagged": {"type": "INT64", "value": 1 if flagged else 0},
            "Imported": {"type": "INT64", "value": 0},
            "LastModifiedDate": {"type": "TIMESTAMP", "value": now_ms},
            "List": {
                "type": "REFERENCE",
                "value": {"recordName": list_id, "action": "VALIDATE"},
            },
            "NotesDocument": {"type": "STRING", "value": notes_doc},
            "Priority": {"type": "INT64", "value": priority},
            "ResolutionTokenMap": {"type": "STRING", "value": token_map},
            "TitleDocument": {"type": "STRING", "value": title_doc},
        }

        if due_date is not None:
            record_fields["DueDate"] = _due_date_field(due_date)
        if time_zone:
            record_fields["TimeZone"] = {"type": "STRING", "value": time_zone}
        if alarm_time is not None:
            record_fields["AlarmIDs"] = {"type": "STRING_LIST", "value": [alarm_uuid]}

        if parent_reminder_id:
            record_fields["ParentReminder"] = {
                "type": "REFERENCE",
                "value": {
                    "recordName": _as_record_name(parent_reminder_id, "Reminder"),
                    "action": "VALIDATE",
                },
            }

        op = CKModifyOperation(
            operationType="create",
            record=self._write_record(
                record_name=record_name,
                record_type="Reminder",
                fields=record_fields,
                parent_record_name=list_id,
            ),
        )

        operations = [op]
        if not parent_reminder_id:
            order_update = self._manual_list_order_update(list_id, reminder_uuid)
            if order_update is not None:
                operations.append(order_update)
        if alarm_time is not None:
            operations.extend(
                self._date_alarm_operations(
                    reminder_record_name=record_name,
                    alarm_uuid=alarm_uuid,
                    trigger_uuid=str(uuid.uuid4()).upper(),
                    alarm_time=alarm_time,
                    nonce=_due_date_nonce(token_map),
                )
            )

        modify_response = self._get_raw().modify(
            operations=operations,
            zone_id=self._zone_id,
            atomic=len(operations) > 1,
        )
        _assert_modify_success(modify_response, "Create reminder")

        return self._lookup_created_reminder(record_name)

    def _lookup_current_fields(self, record_name: str) -> Any | None:
        """Return the server's current fields for ``record_name``, if found.

        A record the server reports as ``NOT_FOUND`` yields ``None``; any other
        lookup error is raised, so an update never replaces the server's CRDT
        state with a fresh document by mistake.
        """
        record = self._lookup_records(
            [record_name], "Lookup reminder before update"
        ).get(record_name)
        return record.fields if record is not None else None

    def _lookup_records(
        self, record_names: list[str], operation_name: str
    ) -> dict[str, CKRecord]:
        """Return the server's current records by name.

        Records the server reports as ``NOT_FOUND`` are left out; any other
        lookup error is raised.
        """
        resp = self._get_raw().lookup(
            record_names=record_names,
            zone_id=self._zone_id,
        )
        records = getattr(resp, "records", None) or []
        _raise_record_errors(
            [
                rec
                for rec in records
                if isinstance(rec, CKErrorItem) and rec.serverErrorCode != "NOT_FOUND"
            ],
            operation_name,
        )
        return {rec.recordName: rec for rec in records if isinstance(rec, CKRecord)}

    def _validate_move(self, reminder: Reminder, target_list: RemindersList) -> None:
        """Reject a move the local models already rule out.

        Only top-level reminders move (their subtasks follow them), and only to
        a list in this writer's scope and zone.
        """
        if reminder.parent_reminder_id:
            raise self._subtask_move_error(reminder.parent_reminder_id)
        self._check_move_zone(target_list)

    def _subtask_move_error(self, parent_id: str) -> ValueError:
        """Build the error for an attempt to move a subtask on its own."""
        return ValueError(
            "A subtask moves with its parent reminder; move "
            f"{self._reminder_record_name(parent_id)} instead"
        )

    def _check_move_zone(self, target_list: RemindersList) -> None:
        """Reject a target list outside this writer's scope and zone.

        CloudKit cannot move a record between zones.
        """
        target_route = (
            target_list.scope,
            target_list.zone_name,
            target_list.zone_owner,
        )
        if target_route != self.route:
            raise ValueError(
                f"Cannot move a reminder to {target_list.id} in another zone; "
                "reminders only move between lists of the same scope and zone"
            )

    def _movable_list_id(self, record: CKRecord | None, record_name: str) -> str:
        """Return the list the server has a top-level reminder in.

        Reads the server's copy, as the local model can be out of date: a
        reminder the server has as a subtask is refused.
        """
        if record is None:
            raise LookupError(f"Reminder not found: {record_name}")
        parent_id = _ref_name(record.fields, "ParentReminder")
        if parent_id:
            raise self._subtask_move_error(parent_id)
        list_id = _ref_name(record.fields, "List")
        if not list_id:
            raise ValueError("The reminder's current list is unknown")
        return list_id

    @staticmethod
    def _move_target(record: CKRecord | None, list_id: str) -> CKRecord:
        """Return a target list's record, refusing list groups and deleted lists."""
        if record is None or record.recordType != "List":
            raise LookupError(f"Reminder list not found: {list_id}")
        if record.fields.get_value("IsGroup"):
            raise ValueError(f"Cannot move a reminder to {list_id}: it is a list group")
        if record.fields.get_value("Deleted"):
            raise ValueError(
                f"Cannot move a reminder to {list_id}: it is a deleted list"
            )
        return record

    def _check_subtasks(
        self,
        subtasks: Sequence[Reminder],
        reminder_id: str,
        ancestors: Sequence[str] = (),
    ) -> None:
        """Require each subtask's parent to be moved before it.

        The parent must be ``reminder_id``, one of ``ancestors``, or an earlier
        subtask in ``subtasks``.
        """
        known = {self._reminder_record_name(name) for name in (reminder_id, *ancestors)}
        for child in subtasks:
            parent_name = self._reminder_record_name(child.parent_reminder_id or "")
            if parent_name not in known:
                raise ValueError(
                    f"{child.id} is not a subtask of a reminder moved before it"
                )
            known.add(self._reminder_record_name(child.id))

    def move_source(self, reminder: Reminder, target_list: RemindersList) -> str:
        """Check a move before anything is sent and return its source list.

        The source is the list the server has ``reminder`` in, which can differ
        from the local ``list_id``. Raises ``ValueError`` for a subtask (on the
        server or locally), an unknown current list, a target list in another
        scope or zone, a list group or a deleted list, and ``LookupError``
        when the server has no such reminder or target list.
        """
        self._validate_move(reminder, target_list)
        record_name = self._reminder_record_name(reminder.id)
        records = self._lookup_records(
            [record_name, target_list.id], "Look up records before moving reminder"
        )
        source_list_id = self._movable_list_id(records.get(record_name), record_name)
        self._move_target(records.get(target_list.id), target_list.id)
        return source_list_id

    def move(
        self,
        reminder: Reminder,
        target_list: RemindersList,
        source_list_id: str,
        subtasks: Sequence[Reminder] = (),
    ) -> None:
        """Move a top-level reminder and its subtasks to ``target_list``.

        ``source_list_id`` is the list the server has the reminder in, from
        ``move_source()``. ``subtasks`` are the reminder's live descendants,
        each listed after its own parent. Every moved reminder gets a ``List``
        reference and a CloudKit parent pointing at the target list, with its
        ``list`` resolution token bumped on top of the server's current map.
        A manually sorted source list drops the moved reminders from its
        order and a manually sorted target list appends the top-level
        reminder. Everything is written in one atomic request. Moving to the
        source list does nothing. Moved models take the new list, change tag
        and this writer's route, so later writes do not depend on a cached
        list route.
        """
        self._validate_move(reminder, target_list)
        if target_list.id == source_list_id:
            return
        self._check_subtasks(subtasks, reminder.id)
        moved = [reminder, *subtasks]
        moved_names = [self._reminder_record_name(item.id) for item in moved]
        records = self._lookup_records(
            list(dict.fromkeys([*moved_names, source_list_id, target_list.id])),
            "Look up records before moving reminder",
        )
        target_record = self._move_target(records.get(target_list.id), target_list.id)
        current_list_id = self._movable_list_id(
            records.get(moved_names[0]), moved_names[0]
        )
        if current_list_id != source_list_id:
            raise ValueError(
                f"{moved_names[0]} is in {current_list_id}, not {source_list_id}"
            )

        now_ms = int(time.time() * 1000)
        operations = [
            self._move_reminder_operation(
                item, record_name, target_list.id, records.get(record_name), now_ms
            )
            for item, record_name in zip(moved, moved_names, strict=True)
        ]
        operations.extend(
            self._move_order_updates(
                records.get(source_list_id), target_record, moved_names
            )
        )
        modify_response = self._get_raw().modify(
            operations=operations,
            zone_id=self._zone_id,
            atomic=len(operations) > 1,
        )
        _assert_modify_success(modify_response, "Move reminder")
        self._apply_move_result(
            modify_response, moved, moved_names, target_list.id, now_ms
        )

    def move_descendants(
        self,
        reminder: Reminder,
        target_list: RemindersList,
        source_list_id: str,
        moved: Sequence[Reminder],
        subtasks: Sequence[Reminder],
    ) -> None:
        """Move subtasks that appeared in ``source_list_id`` after the main move.

        ``moved`` are the descendants already moved with ``reminder``;
        ``subtasks`` are the newly discovered live descendants, parents before
        children. Every parent must already be in ``target_list`` or earlier in
        ``subtasks``; reject the batch otherwise rather than split a hierarchy.
        Their removal from a manually sorted source list order and model fields
        are updated just as in ``move()``.
        """
        self._validate_move(reminder, target_list)
        self._check_subtasks(
            subtasks, reminder.id, ancestors=[item.id for item in moved]
        )
        reminder_name = self._reminder_record_name(reminder.id)
        moved_names = [self._reminder_record_name(item.id) for item in subtasks]
        guarded_names = sorted(
            self._late_ancestor_names(moved, subtasks, reminder_name)
        )
        records = self._lookup_records(
            list(
                dict.fromkeys([
                    *moved_names,
                    *guarded_names,
                    source_list_id,
                    target_list.id,
                ])
            ),
            "Look up records before moving late subtasks",
        )
        self._move_target(records.get(target_list.id), target_list.id)
        parent_guards = self._reconcile_parent_guards(
            records, guarded_names, reminder_name, target_list.id
        )
        now_ms = int(time.time() * 1000)
        operations = [
            *parent_guards,
            *(
                self._move_reminder_operation(
                    item, record_name, target_list.id, records.get(record_name), now_ms
                )
                for item, record_name in zip(subtasks, moved_names, strict=True)
            ),
        ]
        source_update = self._source_order_update(
            records.get(source_list_id), moved_names
        )
        if source_update is not None:
            operations.append(source_update)
        modify_response = self._get_raw().modify(
            operations=operations,
            zone_id=self._zone_id,
            atomic=len(operations) > 1,
        )
        _assert_modify_success(modify_response, "Move late subtasks")
        self._apply_move_result(
            modify_response, subtasks, moved_names, target_list.id, now_ms
        )
        guarded_set = set(guarded_names)
        for item in (reminder, *moved):
            item_name = self._reminder_record_name(item.id)
            if item_name in guarded_set:
                _refresh_record_change_tag(modify_response, item, item_name)

    def _late_ancestor_names(
        self,
        moved: Sequence[Reminder],
        subtasks: Sequence[Reminder],
        reminder_name: str,
    ) -> set[str]:
        """Return every already-moved ancestor of ``subtasks`` and the root.

        Walking the full chain, rather than only the immediate parents, ensures
        a late descendant cannot be moved beneath a deleted intermediate
        ancestor. Late subtasks themselves are excluded because they are part
        of the same atomic write.
        """
        parents = {
            self._reminder_record_name(item.id): self._reminder_record_name(
                item.parent_reminder_id or ""
            )
            for item in (*moved, *subtasks)
        }
        pending = {
            self._reminder_record_name(item.parent_reminder_id or "")
            for item in subtasks
        }
        ancestors = pending | {reminder_name}
        while pending:
            parent = parents.get(pending.pop())
            if parent and parent not in ancestors:
                ancestors.add(parent)
                pending.add(parent)
        return ancestors - {self._reminder_record_name(item.id) for item in subtasks}

    def _reconcile_parent_guards(
        self,
        records: dict[str, CKRecord],
        guarded_names: Sequence[str],
        reminder_name: str,
        target_list_id: str,
    ) -> list[CKModifyOperation]:
        """Validate external ancestors in ``target_list_id`` and guard them."""
        allowed_parents = set(guarded_names)
        guards: list[CKModifyOperation] = []
        for name in guarded_names:
            parent = self._check_reconcile_ancestor(
                records.get(name),
                name,
                reminder_name,
                allowed_parents,
                target_list_id,
            )
            guards.append(
                CKModifyOperation(
                    operationType="update",
                    record=self._write_record(
                        record_name=name,
                        record_type=parent.recordType,
                        fields={},
                        record_change_tag=parent.recordChangeTag,
                    ),
                )
            )
        return guards

    def _check_reconcile_ancestor(
        self,
        parent: CKRecord | None,
        name: str,
        reminder_name: str,
        allowed_parents: set[str],
        target_list_id: str,
    ) -> CKRecord:
        """Require an external ancestor to be live, in target and not re-parented."""
        parent_list = _ref_name(parent.fields, "List") if parent else None
        if parent is None or parent_list != target_list_id:
            raise ValueError(
                f"Cannot move {name} to {target_list_id}: its parent is in "
                f"{parent_list or 'an unknown list'}"
            )
        if parent.fields.get_value("Deleted"):
            raise ValueError(f"Cannot move subtasks under deleted reminder {name}")
        server_parent = _ref_name(parent.fields, "ParentReminder")
        if name == reminder_name:
            if server_parent:
                raise self._subtask_move_error(server_parent)
        elif server_parent not in allowed_parents:
            raise ValueError(
                f"Cannot move subtasks under {name}: it was re-parented to "
                f"{server_parent or 'root'}"
            )
        return parent

    def _apply_move_result(
        self,
        modify_response: CKModifyResponse,
        moved: Sequence[Reminder],
        moved_names: Sequence[str],
        target_list_id: str,
        now_ms: int,
    ) -> None:
        """Update moved models with their new list, route, timestamp and tag."""
        modified = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc)
        scope, zone_name, zone_owner = self.route
        for item, record_name in zip(moved, moved_names, strict=True):
            item.list_id = target_list_id
            item.modified = modified
            item.scope = scope
            item.zone_name = zone_name
            item.zone_owner = zone_owner
            _refresh_record_change_tag(modify_response, item, record_name)

    def _move_reminder_operation(
        self,
        reminder: Reminder,
        record_name: str,
        target_list_id: str,
        current: CKRecord | None,
        now_ms: int,
    ) -> CKModifyOperation:
        """Point one reminder's ``List`` reference and parent at a new list."""
        token_map = _merge_resolution_token_map(
            current.fields.get_value("ResolutionTokenMap")
            if current is not None
            else None,
            ["list", "lastModifiedDate"],
        )
        return CKModifyOperation(
            operationType="update",
            record=self._write_record(
                record_name=record_name,
                record_type="Reminder",
                record_change_tag=reminder.record_change_tag,
                fields={
                    "List": {
                        "type": "REFERENCE",
                        "value": {"recordName": target_list_id, "action": "VALIDATE"},
                    },
                    "ResolutionTokenMap": {"type": "STRING", "value": token_map},
                    "LastModifiedDate": {"type": "TIMESTAMP", "value": now_ms},
                },
                parent_record_name=target_list_id,
            ),
        )

    def _move_order_updates(
        self,
        source: CKRecord | None,
        target: CKRecord,
        moved_names: list[str],
    ) -> list[CKModifyOperation]:
        """Keep manual list orders consistent with a move.

        The moved reminders leave the source list's order, and the top-level
        reminder (the first moved one) is appended to the target list's
        order. Lists sorted any other way are left alone, as is an order that
        already has the wanted membership.
        """
        operations: list[CKModifyOperation] = []
        source_update = self._source_order_update(source, moved_names)
        if source_update is not None:
            operations.append(source_update)
        if target.fields.get_value("SortingStyle") == "manual":
            moved_id = _as_raw_id(moved_names[0], "Reminder")
            order = self._mapper.reminder_ids_for_list_record(target)
            if moved_id not in order:
                operations.append(
                    self._list_order_operation(target, [*order, moved_id])
                )
        return operations

    def _source_order_update(
        self,
        source: CKRecord | None,
        moved_names: Sequence[str],
    ) -> CKModifyOperation | None:
        """Remove moved reminders from a manually sorted source list order."""
        if source is None or source.fields.get_value("SortingStyle") != "manual":
            return None
        moved_ids = {_as_raw_id(name, "Reminder") for name in moved_names}
        order = self._mapper.reminder_ids_for_list_record(source)
        kept = [raw_id for raw_id in order if raw_id not in moved_ids]
        return self._list_order_operation(source, kept) if kept != order else None

    @staticmethod
    def _text_document_for_update(
        current_fields: Any | None,
        field_name: str,
        text: str,
    ) -> str | None:
        """Build the CRDT document to write for ``text``, or ``None`` if unchanged.

        When the server already holds a document, the change is written as a
        CRDT edit on top of it so Apple devices accept it. A fresh document is
        only built when there is nothing to edit: no server copy, or one whose
        text is already ``text``, or one that carries no CRDT structure at all.
        """
        existing = (
            current_fields.get_value(field_name) if current_fields is not None else None
        )
        if not existing:
            return _encode_crdt_document(text)
        if _decode_crdt_document(existing) == text:
            return None
        try:
            return _edit_crdt_document(existing, text)
        except CRDTStructureError as exc:
            # Substrings are absent, so there is no replica state to preserve
            # and a fresh document reaches devices as well as an edit would.
            _LOGGER.debug("%s has no CRDT structure to edit (%s)", field_name, exc)
            return _encode_crdt_document(text)

    def _changed_text_documents(
        self,
        reminder: Reminder,
        current_fields: Any | None,
    ) -> tuple[dict[str, Any], list[str]]:
        """Return the text documents the caller changed, and their token names.

        A text the caller did not change since the reminder was read is left
        alone, keeping whatever the server holds — including a newer edit made
        on a device.
        """
        text_fields: dict[str, Any] = {}
        token_names: list[str] = []
        for field_name, token_name, text, read_text in (
            ("TitleDocument", "titleDocument", reminder.title, reminder.server_title),
            (
                "NotesDocument",
                "notesDocument",
                reminder.desc or "",
                reminder.server_desc,
            ),
        ):
            if read_text is not None and text == read_text:
                continue
            document = self._text_document_for_update(current_fields, field_name, text)
            if document is not None:
                text_fields[field_name] = {"type": "STRING", "value": document}
                token_names.append(token_name)
        return text_fields, token_names

    @staticmethod
    def _update_base_fields(
        reminder: Reminder,
        completion_date_ms: int | None,
        now_ms: int,
        fields_mod: list[str],
        time_zone: str | None,
    ) -> dict[str, Any]:
        """Return the non-text fields of an update, recording their token names.

        ``reminder.due_date`` is normalized to UTC in place, which is what the
        caller sees afterwards. ``time_zone`` is the zone to store — either the
        one already on ``reminder`` or one filled in by the caller — so the
        model is not mutated before the write is known to have succeeded.
        """
        due_date = reminder.due_date
        if due_date is not None and due_date.tzinfo is None:
            due_date = due_date.replace(tzinfo=timezone.utc)
            reminder.due_date = due_date
        parent_reminder: dict[str, Any] | None = None
        if reminder.parent_reminder_id:
            parent_reminder = {
                "recordName": _as_record_name(
                    reminder.parent_reminder_id,
                    "Reminder",
                ),
                "action": "VALIDATE",
            }
        fields_mod.extend(["dueDate", "timeZone", "parentReminder"])
        return {
            "Completed": {"type": "INT64", "value": 1 if reminder.completed else 0},
            "CompletionDate": {"type": "TIMESTAMP", "value": completion_date_ms},
            "Priority": {"type": "INT64", "value": reminder.priority},
            "Flagged": {"type": "INT64", "value": 1 if reminder.flagged else 0},
            "AllDay": {"type": "INT64", "value": 1 if reminder.all_day else 0},
            "LastModifiedDate": {"type": "TIMESTAMP", "value": now_ms},
            "DueDate": (
                {"type": "TIMESTAMP", "value": int(due_date.timestamp() * 1000)}
                if due_date is not None
                else {"type": "TIMESTAMP", "value": None}
            ),
            "TimeZone": (
                {"type": "STRING", "value": time_zone}
                if time_zone
                else {"type": "STRING", "value": None}
            ),
            "ParentReminder": (
                {"type": "REFERENCE", "value": parent_reminder}
                if parent_reminder is not None
                else {"type": "REFERENCE", "value": None}
            ),
        }

    @staticmethod
    def _plan_new_date_alarm(
        reminder: Reminder,
        date_alarms: Sequence[AlarmWithTrigger],
        *,
        ensure_alarm: bool,
        timed: bool,
    ) -> tuple[tuple[str, datetime] | None, str | None]:
        """Plan an opt-in date alarm and any time zone to persist with it."""
        # Ordinary updates leave floating UTC due dates alone. When creating
        # an alarm, persist the same zone used to encode its date components.
        filled_zone = _filled_time_zone(reminder)
        if not (ensure_alarm and timed and not date_alarms):
            return None, filled_zone
        new_alarm_time = reminder_date_alarm_time(reminder)
        new_alarm = (str(uuid.uuid4()).upper(), new_alarm_time)
        if not reminder.time_zone:
            filled_zone = cast(ZoneInfo, new_alarm_time.tzinfo).key
        return new_alarm, filled_zone

    @staticmethod
    def _updated_alarm_ids(
        reminder: Reminder,
        date_alarms: Sequence[AlarmWithTrigger],
        new_alarm: tuple[str, datetime] | None,
        alarm_time: datetime | None,
    ) -> list[str] | None:
        """Return updated ``AlarmIDs`` when alarms are added or removed."""
        if new_alarm is not None:
            alarm_ids = [_as_raw_id(x, "Alarm") for x in reminder.alarm_ids]
            alarm_ids.append(new_alarm[0])
            return alarm_ids
        if date_alarms and alarm_time is None:
            dropped = {_as_raw_id(pair.alarm.id, "Alarm") for pair in date_alarms}
            return [
                raw_id
                for raw_id in (_as_raw_id(x, "Alarm") for x in reminder.alarm_ids)
                if raw_id not in dropped
            ]
        return None

    def _submit_reminder_update(
        self,
        reminder: Reminder,
        reminder_record_name: str,
        fields: dict[str, Any],
        date_alarms: Sequence[AlarmWithTrigger],
        *,
        alarm_time: datetime | None,
        new_alarm: tuple[str, datetime] | None,
        nonce: float,
    ) -> None:
        """Submit a reminder update with any associated date-alarm writes."""
        if date_alarms:
            self._update_with_date_alarms(
                reminder,
                fields,
                date_alarms,
                alarm_time=alarm_time,
                nonce=nonce,
            )
        elif new_alarm is not None:
            alarm_uuid, new_alarm_time = new_alarm
            self._submit_reminder_update_with_alarms(
                reminder,
                fields,
                self._date_alarm_operations(
                    reminder_record_name=reminder_record_name,
                    alarm_uuid=alarm_uuid,
                    trigger_uuid=str(uuid.uuid4()).upper(),
                    alarm_time=new_alarm_time,
                    nonce=nonce,
                ),
            )
        else:
            self._submit_single_record_update(
                operation_name="Update reminder",
                record_name=reminder_record_name,
                record_type="Reminder",
                record_change_tag=reminder.record_change_tag,
                fields=fields,
                model_obj=reminder,
            )

    def update(
        self,
        reminder: Reminder,
        date_alarms: Sequence[AlarmWithTrigger] = (),
        *,
        ensure_alarm: bool = False,
    ) -> None:
        """Update an existing reminder, refusing unreadable text documents.

        ``date_alarms`` are the reminder's date alarms. Every update writes a
        new due-date revision, which a date alarm must follow: they are moved
        to the new timed due date in the same atomic request, or deleted when
        the reminder no longer has one. ``ensure_alarm`` creates a date alarm
        in that request if the reminder has a timed due date but no date alarm.
        """
        if reminder.undecodable_text_fields:
            # A changed text document is written as an edit on top of the
            # server copy, which cannot be done safely for an unreadable value.
            raise CRDTDecodeError(
                "Reminder text could not be decoded; refusing to overwrite it"
            )

        timed = reminder.due_date is not None and not reminder.all_day
        new_alarm, filled_zone = self._plan_new_date_alarm(
            reminder, date_alarms, ensure_alarm=ensure_alarm, timed=timed
        )

        reminder_record_name = self._reminder_record_name(reminder.id)
        current_fields = self._lookup_current_fields(reminder_record_name)
        now_ms = int(time.time() * 1000)

        fields_mod = [
            "completed",
            "completionDate",
            "priority",
            "flagged",
            "allDay",
            "lastModifiedDate",
        ]
        text_fields, text_tokens = self._changed_text_documents(
            reminder, current_fields
        )
        fields_mod.extend(text_tokens)
        completion_date = self._completion_datetime(
            completed=reminder.completed,
            completed_date=reminder.completed_date,
            now_ms=now_ms,
        )
        completion_date_ms = (
            int(completion_date.timestamp() * 1000)
            if completion_date is not None
            else None
        )

        time_zone = reminder.time_zone or filled_zone

        fields: dict[str, Any] = {
            **text_fields,
            **self._update_base_fields(
                reminder, completion_date_ms, now_ms, fields_mod, time_zone
            ),
        }
        alarm_time = (
            _date_alarm_time(reminder.due_date, False, time_zone)
            if date_alarms and timed
            else None
        )
        alarm_ids = self._updated_alarm_ids(
            reminder, date_alarms, new_alarm, alarm_time
        )
        if alarm_ids is not None:
            fields["AlarmIDs"] = {"type": "STRING_LIST", "value": alarm_ids}
            fields_mod.append("alarmIDs")
        token_map = _merge_resolution_token_map(
            current_fields.get_value("ResolutionTokenMap")
            if current_fields is not None
            else None,
            fields_mod,
        )
        fields["ResolutionTokenMap"] = {"type": "STRING", "value": token_map}

        self._submit_reminder_update(
            reminder,
            reminder_record_name,
            fields,
            date_alarms,
            alarm_time=alarm_time,
            new_alarm=new_alarm,
            nonce=_due_date_nonce(token_map),
        )
        if alarm_ids is not None:
            reminder.alarm_ids = alarm_ids
        if filled_zone is not None:
            reminder.time_zone = filled_zone
        reminder.completed_date = completion_date
        reminder.modified = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc)
        reminder.server_title = reminder.title
        reminder.server_desc = reminder.desc or ""

    def _submit_reminder_update_with_alarms(
        self,
        reminder: Reminder,
        fields: dict[str, object],
        alarm_operations: list[CKModifyOperation],
    ) -> CKModifyResponse:
        """Submit reminder and alarm changes atomically and refresh the change tag."""
        reminder_record_name = self._reminder_record_name(reminder.id)
        reminder_op = CKModifyOperation(
            operationType="update",
            record=self._write_record(
                record_name=reminder_record_name,
                record_type="Reminder",
                record_change_tag=reminder.record_change_tag,
                fields=fields,
            ),
        )
        modify_response = self._get_raw().modify(
            operations=[reminder_op, *alarm_operations],
            zone_id=self._zone_id,
            atomic=True,
        )
        _assert_modify_success(modify_response, "Update reminder")
        _refresh_record_change_tag(modify_response, reminder, reminder_record_name)
        return cast(CKModifyResponse, modify_response)

    def _update_with_date_alarms(
        self,
        reminder: Reminder,
        fields: dict[str, object],
        date_alarms: Sequence[AlarmWithTrigger],
        *,
        alarm_time: datetime | None,
        nonce: float,
    ) -> None:
        """Write a reminder update together with its moved or deleted alarms."""
        linked: list[tuple[Alarm | DateTrigger, str, dict[str, Any]]] = []
        for pair in date_alarms:
            trigger = cast(DateTrigger, pair.trigger)
            if alarm_time is None:
                deleted = {"Deleted": {"value": 1, "type": "INT64"}}
                linked.append((trigger, "AlarmTrigger", deleted))
                linked.append((pair.alarm, "Alarm", deleted))
                continue
            linked.append((
                pair.alarm,
                "Alarm",
                {"DueDateResolutionTokenAsNonce": {"value": nonce, "type": "DOUBLE"}},
            ))
            linked.append((
                trigger,
                "AlarmTrigger",
                {"DateComponentsData": _date_alarm_components(alarm_time)},
            ))
        modify_response = self._submit_reminder_update_with_alarms(
            reminder,
            fields,
            [
                CKModifyOperation(
                    operationType="update",
                    record=self._write_record(
                        record_name=_as_record_name(record.id, record_type),
                        record_type=record_type,
                        record_change_tag=record.record_change_tag,
                        fields=record_fields,
                    ),
                )
                for record, record_type, record_fields in linked
            ],
        )
        for record, record_type, _ in linked:
            record.record_change_tag = _response_record_change_tag(
                modify_response, _as_record_name(record.id, record_type)
            )
        if alarm_time is not None:
            for pair in date_alarms:
                trigger = cast(DateTrigger, pair.trigger)
                trigger.date_components = DateComponents(
                    era=1,
                    year=alarm_time.year,
                    month=alarm_time.month,
                    day=alarm_time.day,
                    hour=alarm_time.hour,
                    minute=alarm_time.minute,
                    second=alarm_time.second,
                    leap_month=False,
                    time_zone=cast(ZoneInfo, alarm_time.tzinfo).key,
                )

    def delete(self, reminder: Reminder) -> None:
        """Delete a reminder using soft-update (Deleted: 1)."""
        reminder_record_name = self._reminder_record_name(reminder.id)
        fields_mod = ["deleted", "lastModifiedDate"]
        token_map = _generate_resolution_token_map(fields_mod)
        now_ms = int(time.time() * 1000)

        fields: dict[str, Any] = {
            "Deleted": {"type": "INT64", "value": 1},
            "ResolutionTokenMap": {"type": "STRING", "value": token_map},
            "LastModifiedDate": {"type": "TIMESTAMP", "value": now_ms},
        }

        self._submit_single_record_update(
            operation_name="Delete reminder",
            record_name=reminder_record_name,
            record_type="Reminder",
            record_change_tag=reminder.record_change_tag,
            fields=fields,
            model_obj=reminder,
        )
        reminder.deleted = True
        reminder.modified = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc)

    @staticmethod
    def _normalized_early_reminders(
        alerts: Sequence[EarlyReminder],
        existing: tuple[EarlyReminder, ...],
    ) -> list[EarlyReminder]:
        """Validate alerts and keep app-assigned metadata where it matches.

        The app stamps each alert with an identifier and a creation date; a
        replacement alert with the same offset reuses them, so a device sees
        an edited alert rather than a deleted-and-recreated one.
        """
        by_offset = {(alert.count, alert.unit): alert for alert in existing}
        normalized: list[EarlyReminder] = []
        for alert in alerts:
            previous = by_offset.get((alert.count, alert.unit))
            identifier = alert.identifier
            if not identifier and previous is not None:
                identifier = previous.identifier
            if not identifier:
                identifier = str(uuid.uuid4()).upper()
            creation_date = alert.creation_date
            if creation_date is None and previous is not None:
                creation_date = previous.creation_date
            normalized.append(
                EarlyReminder(
                    count=alert.count,
                    unit=alert.unit,
                    identifier=identifier,
                    creation_date=creation_date,
                )
            )
        return normalized

    def set_early_reminders(
        self,
        reminder: Reminder,
        alerts: Sequence[EarlyReminder],
    ) -> None:
        """Replace a reminder's early reminders (the "Early Reminder" setting).

        Apple stores these in the reminder's ``DueDateDeltaAlertsData`` field
        rather than as alarm records. The payload carries a per-account
        ``accountIdentifier``: the value the app itself wrote is reused when
        one is stored on the reminder, and otherwise the signed-in account's
        directory id is used. An empty ``alerts`` sequence removes every early
        reminder.
        """
        reminder_record_name = self._reminder_record_name(reminder.id)
        current_fields = self._lookup_current_fields(reminder_record_name)
        existing_value = (
            current_fields.get_value("DueDateDeltaAlertsData")
            if current_fields is not None
            else None
        )
        existing_payload, existing_alerts = _decode_due_date_delta_alerts(
            existing_value
        )
        account_id = (
            existing_payload.get("accountIdentifier")
            or reminder.early_reminder_account_id
            or self._account_id
        )
        if alerts and not account_id:
            raise ValueError(
                "No account identifier known for early reminders; the "
                "signed-in account's directory id is unavailable and the "
                "reminder carries no app-written early-reminder payload"
            )
        reminder_identifier = str(
            existing_payload.get("reminderIdentifier") or reminder_record_name
        )
        normalized = self._normalized_early_reminders(alerts, existing_alerts)

        now_ms = int(time.time() * 1000)
        fields: dict[str, Any] = {
            "DueDateDeltaAlertsData": _encode_due_date_delta_alerts(
                reminder_identifier=reminder_identifier,
                account_identifier=account_id or "",
                alerts=normalized,
            ),
            "LastModifiedDate": {"type": "TIMESTAMP", "value": now_ms},
            "ResolutionTokenMap": {
                "type": "STRING",
                "value": _merge_resolution_token_map(
                    current_fields.get_value("ResolutionTokenMap")
                    if current_fields is not None
                    else None,
                    ["dueDateDeltaAlertsData", "lastModifiedDate"],
                ),
            },
        }

        self._submit_single_record_update(
            operation_name="Set early reminders",
            record_name=reminder_record_name,
            record_type="Reminder",
            record_change_tag=reminder.record_change_tag,
            fields=fields,
            model_obj=reminder,
        )
        reminder.early_reminders = tuple(normalized)
        reminder.early_reminder_account_id = account_id
        reminder.modified = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc)

    def set_urgent(
        self,
        reminder: Reminder,
        enabled: bool,
        *,
        person_id: str | None = None,
    ) -> None:
        """Enable or disable Urgent presentation alarms on a reminder.

        The state lives in an uploaded asset (``UrgentPresentationAlarmsAsData``)
        plus a checksum string. Apple only exposes the per-account
        ``person_id`` on reminders where the app itself set Urgent, so it must
        be passed in or already known from a read. The checksum Apple writes is
        not reproducible here (its algorithm is unknown); the SHA-512 of the
        asset bytes has been accepted by the server in its place, and Urgent
        alarms were observed to fire. Treat this as best-effort.
        """
        reminder_record_name = self._reminder_record_name(reminder.id)
        resolved_person_id = person_id or (
            reminder.urgent.person_id if reminder.urgent else None
        )
        if not resolved_person_id:
            raise ValueError(
                "No person id known for Urgent alarms; read a reminder the "
                "Reminders app marked Urgent, or pass person_id"
            )

        current_fields = self._lookup_current_fields(reminder_record_name)
        asset_bytes = _encode_urgent_presentation_alarms(
            enabled=enabled,
            person_id=resolved_person_id,
        )
        asset_token = self._get_raw().upload_asset(
            record_type="Reminder",
            field_name="UrgentPresentationAlarmsAsData",
            record_name=reminder_record_name,
            data=asset_bytes,
            zone_id=self._zone_id,
        )
        checksum = hashlib.sha512(asset_bytes).hexdigest()
        now_ms = int(time.time() * 1000)
        modified_on = time.time() - _APPLE_EPOCH_OFFSET

        fields: dict[str, Any] = {
            "UrgentPresentationAlarmsAsData": {
                "type": "ASSETID",
                "value": asset_token.model_dump(mode="json", exclude_none=True),
            },
            "UrgentPresentationAlarmsChecksum": {
                "type": "STRING",
                "value": checksum,
                "isEncrypted": True,
            },
            "LastModifiedDate": {"type": "TIMESTAMP", "value": now_ms},
            "ResolutionTokenMap": {
                "type": "STRING",
                "value": _merge_resolution_token_map(
                    current_fields.get_value("ResolutionTokenMap")
                    if current_fields is not None
                    else None,
                    [
                        "urgentPresentationAlarmsAsData",
                        "urgentPresentationAlarmsChecksum",
                        "lastModifiedDate",
                    ],
                ),
            },
        }

        self._submit_single_record_update(
            operation_name="Set urgent presentation alarms",
            record_name=reminder_record_name,
            record_type="Reminder",
            record_change_tag=reminder.record_change_tag,
            fields=fields,
            model_obj=reminder,
        )
        reminder.urgent = UrgentPresentationAlarms(
            enabled=enabled,
            person_id=resolved_person_id,
            modified_on=modified_on,
            minimum_supported_version=_URGENT_PRESENTATION_ALARMS_MIN_VERSION,
            checksum=checksum,
        )
        reminder.modified = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc)

    def add_location_trigger(
        self,
        reminder: Reminder,
        title: str = "",
        address: str = "",
        latitude: float = 0.0,
        longitude: float = 0.0,
        radius: float = 100.0,
        proximity: Proximity = Proximity.ARRIVING,
    ) -> tuple[Alarm, LocationTrigger]:
        """Attach a location-based alarm trigger to an existing Reminder."""
        alarm_uuid = str(uuid.uuid4()).upper()
        trigger_uuid = str(uuid.uuid4()).upper()
        location_uid = str(uuid.uuid4()).upper()
        alarm_record_name = f"Alarm/{alarm_uuid}"
        trigger_record_name = f"AlarmTrigger/{trigger_uuid}"
        reminder_record_name = self._reminder_record_name(reminder.id)
        now_ms = int(time.time() * 1000)

        apple_epoch_secs = time.time() - 978307200.0
        due_date_nonce = 100_000_000_000 + apple_epoch_secs
        trigger = self._validated_location_trigger(
            trigger_id=trigger_record_name,
            alarm_id=alarm_record_name,
            title=title,
            address=address,
            latitude=latitude,
            longitude=longitude,
            radius=radius,
            proximity=proximity,
            location_uid=location_uid,
        )

        existing_alarm_ids = [
            _as_raw_id(x, "Alarm") for x in (reminder.alarm_ids or [])
        ]
        existing_alarm_ids.append(alarm_uuid)
        token_map = self._merged_token_map(
            reminder_record_name, ["alarmIDs", "lastModifiedDate"]
        )
        reminder_op = CKModifyOperation(
            operationType="update",
            record=self._write_record(
                record_name=reminder_record_name,
                record_type="Reminder",
                record_change_tag=reminder.record_change_tag,
                fields={
                    "AlarmIDs": {"type": "STRING_LIST", "value": existing_alarm_ids},
                    "ResolutionTokenMap": {"type": "STRING", "value": token_map},
                    "LastModifiedDate": {"type": "TIMESTAMP", "value": now_ms},
                },
            ),
        )

        alarm_op = CKModifyOperation(
            operationType="create",
            record=self._write_record(
                record_name=alarm_record_name,
                record_type="Alarm",
                fields={
                    "AlarmUID": {"value": alarm_uuid, "type": "STRING"},
                    "Deleted": {"value": 0, "type": "INT64"},
                    "Imported": {"value": 0, "type": "INT64"},
                    "Reminder": {
                        "type": "REFERENCE",
                        "value": {
                            "recordName": reminder_record_name,
                            "action": "VALIDATE",
                        },
                    },
                    "TriggerID": {"value": trigger_uuid, "type": "STRING"},
                    "DueDateResolutionTokenAsNonce": {
                        "value": due_date_nonce,
                        "type": "DOUBLE",
                    },
                },
                parent_record_name=reminder_record_name,
            ),
        )

        trigger_op = CKModifyOperation(
            operationType="create",
            record=self._write_record(
                record_name=trigger_record_name,
                record_type="AlarmTrigger",
                fields={
                    "Address": {
                        "value": address,
                        "isEncrypted": True,
                        "type": "STRING",
                    },
                    "Alarm": {
                        "type": "REFERENCE",
                        "value": {
                            "recordName": alarm_record_name,
                            "action": "VALIDATE",
                        },
                    },
                    "Deleted": {"value": 0, "type": "INT64"},
                    "Latitude": {
                        "value": trigger.latitude,
                        "isEncrypted": True,
                        "type": "DOUBLE",
                    },
                    "LocationUID": {"value": location_uid, "type": "STRING"},
                    "Longitude": {
                        "value": trigger.longitude,
                        "isEncrypted": True,
                        "type": "DOUBLE",
                    },
                    "Proximity": {"value": int(trigger.proximity), "type": "INT64"},
                    "Radius": {"value": trigger.radius, "type": "DOUBLE"},
                    "ReferenceFrameString": {
                        "value": "1",
                        "isEncrypted": True,
                        "type": "STRING",
                    },
                    "Title": {
                        "value": trigger.title,
                        "isEncrypted": True,
                        "type": "STRING",
                    },
                    "Type": {"value": "Location", "type": "STRING"},
                },
                parent_record_name=alarm_record_name,
            ),
        )

        modify_response = self._get_raw().modify(
            operations=[reminder_op, alarm_op, trigger_op],
            zone_id=self._zone_id,
            atomic=True,
        )
        _assert_modify_success(modify_response, "Add location trigger")

        reminder.alarm_ids = existing_alarm_ids
        _refresh_record_change_tag(modify_response, reminder, reminder_record_name)

        alarm = Alarm(
            **self._route,
            id=alarm_record_name,
            alarm_uid=alarm_uuid,
            reminder_id=reminder_record_name,
            trigger_id=trigger_uuid,
            record_change_tag=_response_record_change_tag(
                modify_response,
                alarm_record_name,
            ),
        )
        trigger.record_change_tag = _response_record_change_tag(
            modify_response,
            trigger_record_name,
        )
        trigger.scope = self._route["scope"]
        trigger.zone_name = self._route["zone_name"]
        trigger.zone_owner = self._route["zone_owner"]
        return alarm, trigger

    def _date_alarm_operations(
        self,
        *,
        reminder_record_name: str,
        alarm_uuid: str,
        trigger_uuid: str,
        alarm_time: datetime,
        nonce: float,
    ) -> list[CKModifyOperation]:
        """Build the Alarm and Date AlarmTrigger records of a date alarm."""
        alarm_record_name = f"Alarm/{alarm_uuid}"
        return [
            CKModifyOperation(
                operationType="create",
                record=self._write_record(
                    record_name=alarm_record_name,
                    record_type="Alarm",
                    fields={
                        "AlarmUID": {"value": alarm_uuid, "type": "STRING"},
                        "Deleted": {"value": 0, "type": "INT64"},
                        "Imported": {"value": 0, "type": "INT64"},
                        "Reminder": {
                            "type": "REFERENCE",
                            "value": {
                                "recordName": reminder_record_name,
                                "action": "VALIDATE",
                            },
                        },
                        "TriggerID": {"value": trigger_uuid, "type": "STRING"},
                        "DueDateResolutionTokenAsNonce": {
                            "value": nonce,
                            "type": "DOUBLE",
                        },
                    },
                    parent_record_name=reminder_record_name,
                ),
            ),
            CKModifyOperation(
                operationType="create",
                record=self._write_record(
                    record_name=f"AlarmTrigger/{trigger_uuid}",
                    record_type="AlarmTrigger",
                    fields={
                        "Alarm": {
                            "type": "REFERENCE",
                            "value": {
                                "recordName": alarm_record_name,
                                "action": "VALIDATE",
                            },
                        },
                        "DateComponentsData": _date_alarm_components(alarm_time),
                        "Deleted": {"value": 0, "type": "INT64"},
                        "Imported": {"value": 0, "type": "INT64"},
                        "Type": {"value": "Date", "type": "STRING"},
                    },
                    parent_record_name=alarm_record_name,
                ),
            ),
        ]

    def add_date_alarm(self, reminder: Reminder) -> tuple[Alarm, DateTrigger]:
        """Attach a date alarm at the reminder's current due date."""
        alarm_time = reminder_date_alarm_time(reminder)
        alarm_uuid = str(uuid.uuid4()).upper()
        trigger_uuid = str(uuid.uuid4()).upper()
        alarm_record_name = f"Alarm/{alarm_uuid}"
        trigger_record_name = f"AlarmTrigger/{trigger_uuid}"
        reminder_record_name = self._reminder_record_name(reminder.id)
        current_fields = self._lookup_current_fields(reminder_record_name)
        current_tokens = (
            current_fields.get_value("ResolutionTokenMap")
            if current_fields is not None
            else None
        )

        alarm_ids = [_as_raw_id(x, "Alarm") for x in (reminder.alarm_ids or [])]
        alarm_ids.append(alarm_uuid)
        reminder_op = CKModifyOperation(
            operationType="update",
            record=self._write_record(
                record_name=reminder_record_name,
                record_type="Reminder",
                record_change_tag=reminder.record_change_tag,
                fields={
                    "AlarmIDs": {"type": "STRING_LIST", "value": alarm_ids},
                    "ResolutionTokenMap": {
                        "type": "STRING",
                        "value": _merge_resolution_token_map(
                            current_tokens, ["alarmIDs", "lastModifiedDate"]
                        ),
                    },
                    "LastModifiedDate": {
                        "type": "TIMESTAMP",
                        "value": int(time.time() * 1000),
                    },
                },
            ),
        )
        modify_response = self._get_raw().modify(
            operations=[
                reminder_op,
                *self._date_alarm_operations(
                    reminder_record_name=reminder_record_name,
                    alarm_uuid=alarm_uuid,
                    trigger_uuid=trigger_uuid,
                    alarm_time=alarm_time,
                    nonce=_due_date_nonce(current_tokens),
                ),
            ],
            zone_id=self._zone_id,
            atomic=True,
        )
        _assert_modify_success(modify_response, "Add date alarm")

        reminder.alarm_ids = alarm_ids
        _refresh_record_change_tag(modify_response, reminder, reminder_record_name)
        alarm = Alarm(
            **self._route,
            id=alarm_record_name,
            alarm_uid=alarm_uuid,
            reminder_id=reminder_record_name,
            trigger_id=trigger_uuid,
            record_change_tag=_response_record_change_tag(
                modify_response, alarm_record_name
            ),
        )
        trigger = DateTrigger(
            **self._route,
            id=trigger_record_name,
            alarm_id=alarm_record_name,
            date_components=DateComponents(
                era=1,
                year=alarm_time.year,
                month=alarm_time.month,
                day=alarm_time.day,
                hour=alarm_time.hour,
                minute=alarm_time.minute,
                second=alarm_time.second,
                leap_month=False,
                time_zone=cast(ZoneInfo, alarm_time.tzinfo).key,
            ),
            record_change_tag=_response_record_change_tag(
                modify_response, trigger_record_name
            ),
        )
        return alarm, trigger

    def create_hashtag(self, reminder: Reminder, name: str) -> Hashtag:
        """Create a hashtag linked to a reminder and update Reminder.HashtagIDs."""
        now_ms = int(time.time() * 1000)
        reminder_record_name = self._reminder_record_name(reminder.id)
        hashtag_record_name, modify_response = self._create_linked_child(
            reminder=reminder,
            reminder_ids_attr="hashtag_ids",
            prefix="Hashtag",
            record_type="Hashtag",
            field_name="HashtagIDs",
            token_field_name="hashtagIDs",
            child_fields={
                "Name": {"type": "STRING", "value": name, "isEncrypted": True},
                "Type": {"type": "INT64", "value": 0},
                "Imported": {"type": "INT64", "value": 0},
                "Deleted": {"type": "INT64", "value": 0},
                "Reminder": {
                    "type": "REFERENCE",
                    "value": {
                        "recordName": reminder_record_name,
                        "action": "VALIDATE",
                    },
                },
                "CreationDate": {"type": "TIMESTAMP", "value": now_ms},
            },
            operation_name="Create hashtag",
        )
        return Hashtag(
            **self._route,
            id=hashtag_record_name,
            name=name,
            reminder_id=reminder_record_name,
            record_change_tag=_response_record_change_tag(
                modify_response,
                hashtag_record_name,
            ),
        )

    def update_hashtag(self, hashtag: Hashtag, name: str) -> None:
        """Update an existing hashtag name."""
        fields: dict[str, Any] = {
            "Name": {"type": "STRING", "value": name, "isEncrypted": True},
        }
        if hashtag.reminder_id:
            fields["Reminder"] = {
                "type": "REFERENCE",
                "value": {
                    "recordName": self._reminder_record_name(hashtag.reminder_id),
                    "action": "VALIDATE",
                },
            }

        hashtag_record_name = _as_record_name(hashtag.id, "Hashtag")
        self._submit_single_record_update(
            operation_name="Update hashtag",
            record_name=hashtag_record_name,
            record_type="Hashtag",
            record_change_tag=hashtag.record_change_tag,
            fields=fields,
            model_obj=hashtag,
        )
        hashtag.name = name

    def delete_hashtag(self, reminder: Reminder, hashtag: Hashtag) -> None:
        """Delete a hashtag and remove it from Reminder.HashtagIDs."""
        self._delete_linked_child(
            reminder=reminder,
            reminder_ids_attr="hashtag_ids",
            child=hashtag,
            prefix="Hashtag",
            record_type="Hashtag",
            field_name="HashtagIDs",
            token_field_name="hashtagIDs",
            operation_name="Delete hashtag",
        )

    def create_url_attachment(
        self,
        reminder: Reminder,
        url: str,
        uti: str = "public.url",
    ) -> URLAttachment:
        """Create a URL attachment and link it from Reminder.AttachmentIDs."""
        reminder_record_name = self._reminder_record_name(reminder.id)
        attachment_record_name, modify_response = self._create_linked_child(
            reminder=reminder,
            reminder_ids_attr="attachment_ids",
            prefix="Attachment",
            record_type="Attachment",
            field_name="AttachmentIDs",
            token_field_name="attachmentIDs",
            child_fields={
                "Type": {"type": "STRING", "value": "URL"},
                "Reminder": {
                    "type": "REFERENCE",
                    "value": {
                        "recordName": reminder_record_name,
                        "action": "VALIDATE",
                    },
                },
                "URL": {
                    "type": "STRING",
                    "value": url,
                    "isEncrypted": True,
                },
                "UTI": {"type": "STRING", "value": uti},
                "Imported": {"type": "INT64", "value": 0},
                "Deleted": {"type": "INT64", "value": 0},
            },
            operation_name="Create attachment",
        )
        return URLAttachment(
            **self._route,
            id=attachment_record_name,
            reminder_id=reminder_record_name,
            url=url,
            uti=uti,
            record_change_tag=_response_record_change_tag(
                modify_response,
                attachment_record_name,
            ),
        )

    def update_attachment(  # noqa: S3776
        self,
        attachment: Attachment,
        *,
        url: str | None = None,
        uti: str | None = None,
        filename: str | None = None,
        file_size: int | None = None,
        width: int | None = None,
        height: int | None = None,
    ) -> None:
        """Update an attachment record (URL fields or image metadata fields)."""
        fields: dict[str, Any] = {}

        if isinstance(attachment, URLAttachment):
            has_mutation = url is not None or uti is not None
            if not has_mutation:
                raise ValueError("No attachment fields provided for update")
            if url is not None:
                fields["URL"] = {
                    "type": "STRING",
                    "value": url,
                    "isEncrypted": True,
                }
            if uti is not None:
                fields["UTI"] = {"type": "STRING", "value": uti}
            fields["Type"] = {"type": "STRING", "value": "URL"}
        else:
            has_mutation = any(
                value is not None for value in (uti, filename, file_size, width, height)
            )
            if not has_mutation:
                raise ValueError("No attachment fields provided for update")
            validated_attachment = self._validated_image_attachment(
                attachment,
                uti=uti,
                filename=filename,
                file_size=file_size,
                width=width,
                height=height,
            )
            if uti is not None:
                fields["UTI"] = {"type": "STRING", "value": uti}
            if filename is not None:
                fields["FileName"] = {"type": "STRING", "value": filename}
            if file_size is not None:
                fields["FileSize"] = {"type": "INT64", "value": int(file_size)}
            if width is not None:
                fields["Width"] = {"type": "INT64", "value": int(width)}
            if height is not None:
                fields["Height"] = {"type": "INT64", "value": int(height)}
            fields["Type"] = {"type": "STRING", "value": "Image"}

        if attachment.reminder_id:
            fields["Reminder"] = {
                "type": "REFERENCE",
                "value": {
                    "recordName": self._reminder_record_name(attachment.reminder_id),
                    "action": "VALIDATE",
                },
            }

        attachment_record_name = _as_record_name(attachment.id, "Attachment")
        self._submit_single_record_update(
            operation_name="Update attachment",
            record_name=attachment_record_name,
            record_type="Attachment",
            record_change_tag=attachment.record_change_tag,
            fields=fields,
            model_obj=attachment,
        )

        if isinstance(attachment, URLAttachment):
            if url is not None:
                attachment.url = url
            if uti is not None:
                attachment.uti = uti
        else:
            attachment.uti = validated_attachment.uti
            attachment.filename = validated_attachment.filename
            attachment.file_size = validated_attachment.file_size
            attachment.width = validated_attachment.width
            attachment.height = validated_attachment.height

    def delete_attachment(self, reminder: Reminder, attachment: Attachment) -> None:
        """Soft-delete an attachment and unlink it from Reminder.AttachmentIDs."""
        self._delete_linked_child(
            reminder=reminder,
            reminder_ids_attr="attachment_ids",
            child=attachment,
            prefix="Attachment",
            record_type="Attachment",
            field_name="AttachmentIDs",
            token_field_name="attachmentIDs",
            operation_name="Delete attachment",
        )

    def create_recurrence_rule(
        self,
        reminder: Reminder,
        *,
        frequency: RecurrenceFrequency = RecurrenceFrequency.DAILY,
        interval: int = 1,
        occurrence_count: int = 0,
        first_day_of_week: int = 0,
        days_of_the_week: list[RecurrenceDayOfWeek] | None = None,
        days_of_the_month: list[int] | None = None,
        months_of_the_year: list[int] | None = None,
        weeks_of_the_year: list[int] | None = None,
        days_of_the_year: list[int] | None = None,
        set_positions: list[int] | None = None,
    ) -> RecurrenceRule:
        """Create a recurrence rule and link it from Reminder.RecurrenceRuleIDs."""
        validated_rule = self._validated_recurrence_rule(
            recurrence_id="RecurrenceRule/NEW",
            reminder_id=reminder.id,
            frequency=frequency,
            interval=interval,
            occurrence_count=occurrence_count,
            first_day_of_week=first_day_of_week,
            days_of_the_week=days_of_the_week,
            days_of_the_month=days_of_the_month,
            months_of_the_year=months_of_the_year,
            weeks_of_the_year=weeks_of_the_year,
            days_of_the_year=days_of_the_year,
            set_positions=set_positions,
        )
        reminder_record_name = self._reminder_record_name(reminder.id)
        recurrence_record_name, modify_response = self._create_linked_child(
            reminder=reminder,
            reminder_ids_attr="recurrence_rule_ids",
            prefix="RecurrenceRule",
            record_type="RecurrenceRule",
            field_name="RecurrenceRuleIDs",
            token_field_name="recurrenceRuleIDs",
            child_fields={
                "Reminder": {
                    "type": "REFERENCE",
                    "value": {
                        "recordName": reminder_record_name,
                        "action": "VALIDATE",
                    },
                },
                "Frequency": {
                    "type": "INT64",
                    "value": int(validated_rule.frequency),
                },
                "Interval": {"type": "INT64", "value": int(validated_rule.interval)},
                "OccurrenceCount": {
                    "type": "INT64",
                    "value": int(validated_rule.occurrence_count),
                },
                "FirstDayOfTheWeek": {
                    "type": "INT64",
                    "value": int(validated_rule.first_day_of_week),
                },
                **self._recurrence_selector_fields(validated_rule),
                "Imported": {"type": "INT64", "value": 0},
                "Deleted": {"type": "INT64", "value": 0},
            },
            operation_name="Create recurrence rule",
        )
        validated_rule.id = recurrence_record_name
        validated_rule.reminder_id = reminder_record_name
        validated_rule.record_change_tag = _response_record_change_tag(
            modify_response,
            recurrence_record_name,
        )
        validated_rule.scope = self._route["scope"]
        validated_rule.zone_name = self._route["zone_name"]
        validated_rule.zone_owner = self._route["zone_owner"]
        return validated_rule

    def update_recurrence_rule(
        self,
        recurrence_rule: RecurrenceRule,
        *,
        frequency: RecurrenceFrequency | None = None,
        interval: int | None = None,
        occurrence_count: int | None = None,
        first_day_of_week: int | None = None,
        days_of_the_week: list[RecurrenceDayOfWeek] | None = None,
        days_of_the_month: list[int] | None = None,
        months_of_the_year: list[int] | None = None,
        weeks_of_the_year: list[int] | None = None,
        days_of_the_year: list[int] | None = None,
        set_positions: list[int] | None = None,
    ) -> None:
        """Update an existing recurrence rule."""
        provided: dict[str, Any] = {
            "frequency": frequency,
            "interval": interval,
            "occurrence_count": occurrence_count,
            "first_day_of_week": first_day_of_week,
            "days_of_the_week": days_of_the_week,
            "days_of_the_month": days_of_the_month,
            "months_of_the_year": months_of_the_year,
            "weeks_of_the_year": weeks_of_the_year,
            "days_of_the_year": days_of_the_year,
            "set_positions": set_positions,
        }
        if all(value is None for value in provided.values()):
            raise ValueError("No recurrence rule fields provided for update")
        validated_rule = self._validated_recurrence_rule(
            recurrence_id=recurrence_rule.id,
            reminder_id=recurrence_rule.reminder_id,
            record_change_tag=recurrence_rule.record_change_tag,
            **{
                key: getattr(recurrence_rule, key) if value is None else value
                for key, value in provided.items()
            },
        )

        recurrence_record_name = _as_record_name(recurrence_rule.id, "RecurrenceRule")
        self._submit_single_record_update(
            operation_name="Update recurrence rule",
            record_name=recurrence_record_name,
            record_type="RecurrenceRule",
            record_change_tag=recurrence_rule.record_change_tag,
            fields=self._recurrence_update_fields(recurrence_rule, provided),
            model_obj=recurrence_rule,
        )

        for key in provided:
            setattr(recurrence_rule, key, getattr(validated_rule, key))
        if frequency is not None:
            # An explicit frequency repairs an unrecognised mapped value.
            recurrence_rule.frequency_invalid = False

    @staticmethod
    def _recurrence_selector_fields(rule: RecurrenceRule) -> dict[str, Any]:
        """Encode the non-empty selectors of a new rule.

        Unset selectors are omitted, the way Reminders itself creates rules.
        """
        fields: dict[str, Any] = {}
        if rule.days_of_the_week:
            fields["DaysOfTheWeek"] = encode_days_of_week_field(rule.days_of_the_week)
        for attr, field_name in _INT_SELECTOR_FIELDS.items():
            values = getattr(rule, attr)
            if values:
                fields[field_name] = encode_int_selector_field(values)
        return fields

    def _recurrence_update_fields(
        self, recurrence_rule: RecurrenceRule, provided: dict[str, Any]
    ) -> dict[str, Any]:
        """Build the CloudKit fields for the explicitly provided values."""
        fields: dict[str, Any] = {}
        for key, value in provided.items():
            if value is None:
                continue
            if key == "days_of_the_week":
                fields["DaysOfTheWeek"] = encode_days_of_week_field(value)
            elif key in _INT_SELECTOR_FIELDS:
                fields[_INT_SELECTOR_FIELDS[key]] = encode_int_selector_field(value)
            else:
                fields[_SCALAR_FIELDS[key]] = {"type": "INT64", "value": int(value)}
        if recurrence_rule.reminder_id:
            fields["Reminder"] = {
                "type": "REFERENCE",
                "value": {
                    "recordName": self._reminder_record_name(
                        recurrence_rule.reminder_id
                    ),
                    "action": "VALIDATE",
                },
            }
        return fields

    def delete_recurrence_rule(
        self,
        reminder: Reminder,
        recurrence_rule: RecurrenceRule,
    ) -> None:
        """Soft-delete a recurrence rule and unlink it from the reminder."""
        self._delete_linked_child(
            reminder=reminder,
            reminder_ids_attr="recurrence_rule_ids",
            child=recurrence_rule,
            prefix="RecurrenceRule",
            record_type="RecurrenceRule",
            field_name="RecurrenceRuleIDs",
            token_field_name="recurrenceRuleIDs",
            operation_name="Delete recurrence rule",
        )
