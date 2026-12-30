"""Read-side orchestration for the Reminders service."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
import logging
from typing import Any, Literal, TypeVar, cast

from pyicloud.common.cloudkit import (
    CKErrorItem,
    CKFVInt64,
    CKFVReference,
    CKQueryFilterBy,
    CKQueryObject,
    CKRecord,
    CKReference,
    CKTombstoneRecord,
    CKZoneChangesZone,
    CKZoneChangesZoneReq,
    CKZoneID,
    CKZoneIDReq,
)
from pyicloud.exceptions import PyiCloudAPIResponseException

from ._constants import _REMINDERS_ZONE, _REMINDERS_ZONE_REQ
from ._mappers import Attachment, RemindersRecordMapper
from ._protocol import _as_record_name
from ._support import _assert_read_success
from .exceptions import RemindersApiError
from .models import (
    Alarm,
    AlarmWithTrigger,
    DateTrigger,
    Hashtag,
    ListRemindersResult,
    LocationTrigger,
    RecurrenceRule,
    Reminder,
    ReminderChangeEvent,
    ReminderDetails,
    RemindersList,
    VehicleTrigger,
)

TRelated = TypeVar("TRelated")  # pylint: disable=invalid-name

_LIST_DISCOVERY_PAGE_SIZE = 200
_LOOKUP_BATCH = 200


@dataclass
class ListDiscoveryState:
    """Completion outcome owned by one list discovery, never shared by iterators."""

    complete: bool = True


@dataclass
class _ListRecords:
    """Compound records gathered while paging one reminder list."""

    reminders: dict[str, Reminder] = field(default_factory=dict)
    alarms: dict[str, Alarm] = field(default_factory=dict)
    triggers: dict[str, LocationTrigger | DateTrigger | VehicleTrigger] = field(
        default_factory=dict
    )
    attachments: dict[str, Attachment] = field(default_factory=dict)
    hashtags: dict[str, Hashtag] = field(default_factory=dict)
    recurrence_rules: dict[str, RecurrenceRule] = field(default_factory=dict)
    raw_reminders: dict[str, CKRecord] = field(default_factory=dict)


class RemindersReadAPI:
    """Encapsulates read/query behavior for the Reminders service."""

    def __init__(
        self,
        get_raw: Callable[[], Any],
        mapper: RemindersRecordMapper,
        logger: logging.Logger,
        get_shared: Callable[[], Any] | None = None,
        *,
        zone_id: CKZoneIDReq | None = None,
    ) -> None:
        self._get_raw = get_raw
        self._mapper = mapper
        self._logger = logger
        self._get_shared = get_shared
        self._zone_id = zone_id or _REMINDERS_ZONE_REQ

    def _iter_zone_change_pages(
        self,
        *,
        desired_record_types: list[str] | None,
        desired_keys: list[str] | None = None,
        sync_token: str | None = None,
        reverse: bool | None = None,
        results_limit: int | None = None,
    ) -> Iterable[CKZoneChangesZone]:
        """Yield paged /changes/zone results, advancing the zone sync token."""
        next_sync_token = sync_token
        more_coming = True

        while more_coming:
            response = self._get_raw().changes(
                zone_req=CKZoneChangesZoneReq(
                    zoneID=_REMINDERS_ZONE,
                    desiredRecordTypes=desired_record_types,
                    desiredKeys=desired_keys,
                    reverse=reverse,
                    syncToken=next_sync_token,
                ),
                results_limit=results_limit,
            )
            if not response.zones:
                return

            more_coming = False
            for zone in response.zones:
                yield zone
                next_sync_token = zone.syncToken
                more_coming = more_coming or bool(zone.moreComing)

    def lists(
        self, *, routing_only: bool = False, state: ListDiscoveryState | None = None
    ) -> Iterable[RemindersList]:
        """Fetch lists, optionally reading only identity/zone routing metadata."""
        outcome = state if state is not None else ListDiscoveryState()
        for records in self._private_list_pages():
            _assert_read_success(records, "Fetch reminder lists")
            for rec in records:
                if not isinstance(rec, CKRecord) or rec.recordType != "List":
                    continue
                yield self._list_record(rec, routing_only=routing_only)
        if self._get_shared is None:
            return
        yield from self._shared_lists(routing_only=routing_only, state=outcome)

    def _private_list_pages(self) -> Iterable[Iterable[Any]]:
        """Select the private zone's list pages, preferring a query.

        The changes feed replays the zone's whole history from the
        beginning, every reminder edit included, so on a long-used account
        it takes dozens of pages to reach the few list records. A query of
        the ``Lists`` pseudo-type returns only the current lists.
        """
        pages = self._private_list_query()
        if pages is not None:
            return pages
        return (
            zone.records
            for zone in self._iter_zone_change_pages(
                desired_record_types=["List"],
                results_limit=_LIST_DISCOVERY_PAGE_SIZE,
            )
        )

    def _private_list_query(self) -> list[list[Any]] | None:
        """Query the private zone's lists; ``None`` on non-auth failures."""
        try:
            return self._shared_list_query_pages(self._get_raw(), _REMINDERS_ZONE)
        except RemindersApiError:
            return None
        except PyiCloudAPIResponseException as exc:
            status = exc.response.status_code if exc.response is not None else exc.code
            if status in (401, 403):
                raise
            return None

    def _list_record(self, record: CKRecord, *, routing_only: bool) -> RemindersList:
        """Route lookup does not require unrelated membership assets to decode."""
        if routing_only:
            return RemindersList(
                id=record.recordName,
                title="",
                deleted=bool(record.fields.get_value("Deleted")),
            )
        return self._mapper.record_to_list(record)

    def _shared_lists(
        self, *, routing_only: bool, state: ListDiscoveryState
    ) -> Iterable[RemindersList]:
        """Discover lists in available, non-deleted shared zones."""
        if self._get_shared is None:
            return
        shared = self._get_shared()
        try:
            listed_zones = shared.zones_list().zones
        except RemindersApiError:
            state.complete = False
            self._logger.warning("Skipping unavailable shared Reminders zones")
            return
        for listed_zone in listed_zones:
            zid = listed_zone.zoneID
            if listed_zone.deleted:
                continue
            yield from self._shared_zone_lists(
                shared, zid, routing_only=routing_only, state=state
            )

    def _shared_zone_lists(
        self,
        shared: Any,
        zone_id: CKZoneID,
        *,
        routing_only: bool,
        state: ListDiscoveryState,
    ) -> Iterable[RemindersList]:
        """Validate each shared page before exposing models; errors stay zone-local.

        Lists are queried directly first: a query returns only current list
        records, while the changes feed replays the zone owner's whole
        history from the beginning, which for a recipient account with no
        stored sync token is unbounded and slow. Query failures (but not
        auth failures) fall back to that changes paging.
        """
        for records in self._shared_list_pages(shared, zone_id, state=state):
            try:
                _assert_read_success(records, "Fetch shared reminder lists")
            except RemindersApiError:
                state.complete = False
                self._logger.warning(
                    "Skipping shared Reminders zone with record errors"
                )
                return
            for record in records:
                if not isinstance(record, CKRecord) or record.recordType != "List":
                    continue
                try:
                    item = self._list_record(record, routing_only=routing_only)
                except (RemindersApiError, ValueError):
                    state.complete = False
                    self._logger.warning("Skipping malformed shared Reminders list")
                    continue
                item.scope = "shared"
                item.zone_name = zone_id.zoneName
                item.zone_owner = zone_id.ownerRecordName
                yield item

    def _shared_list_pages(
        self, shared: Any, zone_id: CKZoneID, *, state: ListDiscoveryState
    ) -> Iterable[Iterable[Any]]:
        """Select query pages, falling back to changes on non-auth failures."""
        try:
            return self._shared_list_query_pages(shared, zone_id)
        except RemindersApiError:
            return self._shared_list_changes_pages(shared, zone_id, state=state)
        except PyiCloudAPIResponseException as exc:
            # The session raises this directly for HTTP failures and
            # timeouts (via its connection subclass), bypassing CloudKit
            # error translation, so a query rejection such as HTTP 400
            # arrives here untranslated. Only auth statuses stay explicit;
            # every other failure still allows the changes fallback.
            status = exc.response.status_code if exc.response is not None else exc.code
            if status in (401, 403):
                raise
            return self._shared_list_changes_pages(shared, zone_id, state=state)

    def _shared_list_changes_pages(
        self, shared: Any, zone_id: CKZoneID, *, state: ListDiscoveryState
    ) -> Iterable[Iterable[Any]]:
        """Fall back to the unbounded changes feed when the List query fails."""
        self._logger.warning(
            "Shared reminder list query unavailable; falling back to zone changes"
        )
        return (
            zone.records
            for zone in self._iter_shared_list_pages(shared, zone_id, state=state)
        )

    def _shared_list_query_pages(
        self, shared: Any, zone_id: CKZoneID
    ) -> list[list[Any]]:
        """Collect current ``List`` records from one zone via query.

        The queryable pseudo-type is ``Lists`` (plural): querying the
        ``List`` record type itself is rejected because that type is not
        marked indexable. Pages are collected rather than streamed so a
        failure partway through can fall back to the changes feed without
        yielding duplicates. Raises :class:`RemindersApiError` on
        query/record errors or a repeated continuation marker; auth
        errors propagate.
        """
        pages: list[list[Any]] = []
        seen_continuations: set[str] = set()
        continuation: str | None = None
        while True:
            response = shared.query(
                query=CKQueryObject(recordType="Lists"),
                zone_id=CKZoneIDReq(
                    zoneName=zone_id.zoneName,
                    zoneType=zone_id.zoneType,
                    ownerRecordName=zone_id.ownerRecordName,
                ),
                results_limit=_LIST_DISCOVERY_PAGE_SIZE,
                continuation=continuation,
            )
            _assert_read_success(response.records, "Query reminder lists")
            pages.append(list(response.records))
            continuation = response.continuationMarker
            if not continuation:
                return pages
            if continuation in seen_continuations:
                raise RemindersApiError(
                    "Reminder list query repeated a continuation marker"
                )
            seen_continuations.add(continuation)

    def _iter_shared_list_pages(
        self, shared: Any, zone_id: CKZoneID, *, state: ListDiscoveryState
    ) -> Iterable[CKZoneChangesZone]:
        """Page one shared zone, stopping locally on API but not auth failures."""
        sync_token: str | None = None
        more_coming = True
        while more_coming:
            try:
                response = shared.changes(
                    zone_req=CKZoneChangesZoneReq(
                        zoneID=zone_id,
                        desiredRecordTypes=["List"],
                        syncToken=sync_token,
                    ),
                    results_limit=_LIST_DISCOVERY_PAGE_SIZE,
                )
            except RemindersApiError:
                state.complete = False
                self._logger.warning("Skipping unavailable shared Reminders zone")
                return
            more_coming = False
            for zone in response.zones:
                yield zone
                sync_token = zone.syncToken
                more_coming = more_coming or bool(zone.moreComing)

    def reminders(self, list_id: str | None = None) -> Iterable[Reminder]:
        """Fetch reminders as a full snapshot, optionally filtered by list."""
        reminder_map: dict[str, Reminder] = {}

        list_ids: list[str] = [list_id] if list_id else [lst.id for lst in self.lists()]

        for lid in list_ids:
            batch = self.list_reminders(
                list_id=lid,
                include_completed=True,
                results_limit=200,
            )
            for reminder in batch.reminders:
                reminder_map[reminder.id] = reminder

        yield from reminder_map.values()

    def sync_cursor(self) -> str:
        """Return the latest usable sync token for the Reminders zone."""
        query_token = self._get_raw().current_sync_token(zone_id=_REMINDERS_ZONE_REQ)
        if query_token:
            return cast(str, query_token)

        sync_token: str | None = None
        for zone in self._iter_zone_change_pages(
            desired_record_types=[],
            desired_keys=[],
            reverse=False,
        ):
            sync_token = zone.syncToken

        if sync_token:
            return sync_token

        raise RemindersApiError("Unable to obtain sync token for Reminders zone")

    def iter_changes(  # noqa: S3776
        self, *, since: str | None = None
    ) -> Iterable[ReminderChangeEvent]:
        """Iterate reminder changes since an optional sync token."""
        for zone in self._iter_zone_change_pages(
            desired_record_types=["Reminder"],
            sync_token=since,
            reverse=False,
        ):
            for rec in zone.records:
                if isinstance(rec, CKRecord):
                    if rec.recordType != "Reminder":
                        continue

                    reminder = self._mapper.record_to_reminder(rec)
                    evt_type: Literal["updated", "deleted"] = (
                        "deleted" if reminder.deleted else "updated"
                    )
                    yield ReminderChangeEvent(
                        type=evt_type,
                        reminder_id=reminder.id,
                        reminder=reminder,
                    )
                    continue

                if isinstance(rec, CKTombstoneRecord):
                    yield ReminderChangeEvent(
                        type="deleted",
                        reminder_id=rec.recordName,
                        reminder=None,
                    )
                    continue

                if isinstance(rec, CKErrorItem):
                    record_name = rec.recordName or "<unknown record>"
                    reason = rec.reason or "no reason provided"
                    raise RemindersApiError(
                        "Iterating reminder changes failed for "
                        f"{record_name}: {rec.serverErrorCode} ({reason})",
                        payload={
                            "recordName": rec.recordName,
                            "serverErrorCode": rec.serverErrorCode,
                            "reason": rec.reason,
                        },
                    )

    def get(self, reminder_id: str) -> Reminder:
        """Fetch a single reminder by ID."""
        record_name = _as_record_name(reminder_id, "Reminder")
        resp = self._get_raw().lookup(
            record_names=[record_name],
            zone_id=self._zone_id,
        )
        _assert_read_success(resp.records, "Lookup reminder")

        target = None
        for rec in resp.records:
            if isinstance(rec, CKRecord) and rec.recordName == record_name:
                target = rec
                break

        if not target:
            raise LookupError(f"Reminder not found: {record_name}")

        return self._mapper.record_to_reminder(target)

    def get_details(self, reminder_id: str) -> ReminderDetails:
        """Fetch a reminder, then its children and their alarm triggers."""
        reminder = self.get(reminder_id)
        linked_ids = {
            "Alarm": reminder.alarm_ids,
            "Hashtag": reminder.hashtag_ids,
            "Attachment": reminder.attachment_ids,
            "RecurrenceRule": reminder.recurrence_rule_ids,
        }
        linked_records = self._lookup_details_records(
            (
                _as_record_name(raw_id, record_type)
                for record_type, ids in linked_ids.items()
                for raw_id in ids
            ),
            "Lookup reminder children",
        )
        alarms = self._map_linked_records(
            linked_records, reminder.alarm_ids, "Alarm", self._mapper.record_to_alarm
        )
        trigger_names = dict.fromkeys(
            _as_record_name(alarm.trigger_id, "AlarmTrigger")
            for alarm in alarms
            if alarm.trigger_id
        )
        trigger_records = self._lookup_details_records(
            trigger_names, "Lookup alarm triggers"
        )
        triggers = self._map_linked_records(
            trigger_records,
            trigger_names,
            "AlarmTrigger",
            self._mapper.record_to_alarm_trigger,
        )
        trigger_by_id = {trigger.id: trigger for trigger in triggers}
        return ReminderDetails(
            reminder=reminder,
            alarms=[
                AlarmWithTrigger(
                    alarm=alarm,
                    trigger=(
                        trigger_by_id.get(
                            _as_record_name(alarm.trigger_id, "AlarmTrigger")
                        )
                        if alarm.trigger_id
                        else None
                    ),
                )
                for alarm in alarms
            ],
            hashtags=self._map_linked_records(
                linked_records,
                reminder.hashtag_ids,
                "Hashtag",
                self._mapper.record_to_hashtag,
            ),
            attachments=self._map_linked_records(
                linked_records,
                reminder.attachment_ids,
                "Attachment",
                self._mapper.record_to_attachment,
            ),
            recurrence_rules=self._map_linked_records(
                linked_records,
                reminder.recurrence_rule_ids,
                "RecurrenceRule",
                self._mapper.record_to_recurrence_rule,
            ),
        )

    def _lookup_details_records(
        self, record_names: Iterable[str], operation_name: str
    ) -> dict[str, CKRecord]:
        """Lookup each distinct record name, validating every CloudKit batch."""
        names = list(dict.fromkeys(record_names))
        records: dict[str, CKRecord] = {}
        for start in range(0, len(names), _LOOKUP_BATCH):
            response = self._get_raw().lookup(
                record_names=names[start : start + _LOOKUP_BATCH], zone_id=self._zone_id
            )
            _assert_read_success(response.records, operation_name)
            records.update(
                (record.recordName, record)
                for record in response.records
                if isinstance(record, CKRecord)
            )
        return records

    @staticmethod
    def _map_linked_records(
        records: dict[str, CKRecord],
        raw_ids: Iterable[str],
        record_type: str,
        mapper: Callable[[CKRecord], TRelated | None],
    ) -> list[TRelated]:
        """Map found records in reference order, skipping unsupported rows."""
        result: list[TRelated] = []
        for raw_id in raw_ids:
            record = records.get(_as_record_name(raw_id, record_type))
            if record is not None and record.recordType == record_type:
                mapped = mapper(record)
                if mapped is not None:
                    result.append(mapped)
        return result

    def _lookup_related_records(
        self,
        *,
        raw_ids: list[str],
        prefix: str,
        record_type: str,
        mapper: Callable[[CKRecord], TRelated | None],
        operation_name: str,
    ) -> list[TRelated]:
        """Fetch and map linked child records while preserving lookup order."""
        if not raw_ids:
            return []

        resp = self._get_raw().lookup(
            record_names=[_as_record_name(uid, prefix) for uid in raw_ids],
            zone_id=self._zone_id,
        )
        _assert_read_success(resp.records, operation_name)

        mapped_records: list[TRelated] = []
        for rec in resp.records:
            if not isinstance(rec, CKRecord) or rec.recordType != record_type:
                continue
            mapped = mapper(rec)
            if mapped is not None:
                mapped_records.append(mapped)
        return mapped_records

    @staticmethod
    def _scope_related_records(
        records: dict[str, TRelated],
        *,
        relation_getter: Callable[[TRelated], str | None],
        allowed_ids: set[str],
    ) -> dict[str, TRelated]:
        """Filter a related-record map down to rows linked to allowed parent IDs."""
        return {
            record_id: record
            for record_id, record in records.items()
            if relation_getter(record) in allowed_ids
        }

    def _ingest_compound_record(
        self,
        rec: CKRecord,
        *,
        reminders_map: dict[str, Reminder],
        alarms: dict[str, Alarm],
        triggers: dict[str, LocationTrigger | DateTrigger | VehicleTrigger],
        attachments: dict[str, Attachment],
        hashtags: dict[str, Hashtag],
        recurrence_rules: dict[str, RecurrenceRule],
        raw_reminders: dict[str, CKRecord],
        download_assets: bool = True,
    ) -> None:
        """Route one compound reminderList record into its typed collection."""
        record_type = rec.recordType
        if record_type == "Reminder":
            raw_reminders[rec.recordName] = rec
            reminder = self._mapper.record_to_reminder(
                rec, download_assets=download_assets
            )
            reminders_map[reminder.id] = reminder
            return

        if record_type == "Alarm":
            alarm = self._mapper.record_to_alarm(rec)
            alarms[alarm.id] = alarm
            return

        if record_type == "AlarmTrigger":
            trigger = self._mapper.record_to_alarm_trigger(rec)
            if trigger:
                triggers[trigger.id] = trigger
            return

        if record_type == "Attachment":
            attachment = self._mapper.record_to_attachment(rec)
            if attachment:
                attachments[attachment.id] = attachment
            return

        if record_type == "Hashtag":
            hashtag = self._mapper.record_to_hashtag(rec)
            hashtags[hashtag.id] = hashtag
            return

        if record_type == "RecurrenceRule":
            recurrence_rule = self._mapper.record_to_recurrence_rule(rec)
            recurrence_rules[recurrence_rule.id] = recurrence_rule

    def list_reminders(
        self,
        list_id: str,
        include_completed: bool = False,
        results_limit: int = 200,
        scope: str = "private",
        zone_name: str = "Reminders",
        zone_owner: str | None = None,
        max_reminders: int | None = None,
        download_assets: bool = True,
    ) -> ListRemindersResult:
        """Fetch all records for a list using the compound ``reminderList`` query."""
        result, _ = self.list_reminders_with_records(
            list_id,
            include_completed=include_completed,
            results_limit=results_limit,
            scope=scope,
            zone_name=zone_name,
            zone_owner=zone_owner,
            max_reminders=max_reminders,
            download_assets=download_assets,
        )
        return result

    def list_reminders_with_records(
        self,
        list_id: str,
        include_completed: bool = False,
        results_limit: int = 200,
        scope: str = "private",
        zone_name: str = "Reminders",
        zone_owner: str | None = None,
        max_reminders: int | None = None,
        download_assets: bool = True,
    ) -> tuple[ListRemindersResult, dict[str, CKRecord]]:
        """Fetch a list and keep its raw reminder records for selective hydration."""
        query = CKQueryObject(
            recordType="reminderList",
            filterBy=[
                CKQueryFilterBy(
                    comparator="EQUALS",
                    fieldName="List",
                    fieldValue=CKFVReference(
                        type="REFERENCE",
                        value=CKReference(recordName=list_id, action="VALIDATE"),
                    ),
                ),
                CKQueryFilterBy(
                    comparator="EQUALS",
                    fieldName="includeCompleted",
                    fieldValue=CKFVInt64(
                        type="INT64",
                        value=1 if include_completed else 0,
                    ),
                ),
                CKQueryFilterBy(
                    comparator="EQUALS",
                    fieldName="LookupValidatingReference",
                    fieldValue=CKFVInt64(type="INT64", value=1),
                ),
            ],
        )

        collected = self._collect_list_records(
            query,
            list_id,
            results_limit=results_limit,
            max_reminders=max_reminders,
            scope=scope,
            zone_name=zone_name,
            zone_owner=zone_owner,
            download_assets=download_assets,
        )

        scoped_reminders = [
            reminder
            for reminder in collected.reminders.values()
            if reminder.list_id == list_id
        ]
        scoped_reminder_ids = {reminder.id for reminder in scoped_reminders}

        scoped_alarms = self._scope_related_records(
            collected.alarms,
            relation_getter=lambda alarm: alarm.reminder_id,
            allowed_ids=scoped_reminder_ids,
        )
        scoped_alarm_ids = set(scoped_alarms.keys())

        scoped_triggers = self._scope_related_records(
            collected.triggers,
            relation_getter=lambda trigger: trigger.alarm_id,
            allowed_ids=scoped_alarm_ids,
        )
        scoped_attachments = self._scope_related_records(
            collected.attachments,
            relation_getter=lambda attachment: attachment.reminder_id,
            allowed_ids=scoped_reminder_ids,
        )
        scoped_hashtags = self._scope_related_records(
            collected.hashtags,
            relation_getter=lambda hashtag: hashtag.reminder_id,
            allowed_ids=scoped_reminder_ids,
        )
        scoped_recurrence_rules = self._scope_related_records(
            collected.recurrence_rules,
            relation_getter=lambda recurrence_rule: recurrence_rule.reminder_id,
            allowed_ids=scoped_reminder_ids,
        )

        return (
            ListRemindersResult(
                reminders=scoped_reminders,
                alarms=scoped_alarms,
                triggers=scoped_triggers,
                attachments=scoped_attachments,
                hashtags=scoped_hashtags,
                recurrence_rules=scoped_recurrence_rules,
            ),
            collected.raw_reminders,
        )

    def hydrate_reminders(
        self, reminders: Sequence[Reminder], records: dict[str, CKRecord]
    ) -> list[Reminder]:
        """Re-map selected reminders from raw records, downloading their assets."""
        return [
            self._mapper.record_to_reminder(records[item.id])
            if item.id in records
            else item
            for item in reminders
        ]

    def _collect_list_records(
        self,
        query: CKQueryObject,
        list_id: str,
        *,
        results_limit: int,
        max_reminders: int | None,
        scope: str,
        zone_name: str,
        zone_owner: str | None,
        download_assets: bool,
    ) -> _ListRecords:
        """Page the compound query, ingesting every related record type."""
        collected = _ListRecords()
        continuation: str | None = None
        while True:
            raw = (
                self._get_shared()
                if scope == "shared" and self._get_shared
                else self._get_raw()
            )
            resp = raw.query(
                query=query,
                zone_id=type(_REMINDERS_ZONE_REQ)(
                    zoneName=zone_name,
                    zoneType="REGULAR_CUSTOM_ZONE",
                    ownerRecordName=zone_owner,
                ),
                results_limit=results_limit,
                continuation=continuation,
            )
            _assert_read_success(resp.records, "List reminders query")

            for rec in resp.records:
                if not isinstance(rec, CKRecord):
                    continue
                self._ingest_compound_record(
                    rec,
                    reminders_map=collected.reminders,
                    alarms=collected.alarms,
                    triggers=collected.triggers,
                    attachments=collected.attachments,
                    hashtags=collected.hashtags,
                    recurrence_rules=collected.recurrence_rules,
                    raw_reminders=collected.raw_reminders,
                    download_assets=download_assets,
                )

            continuation = resp.continuationMarker
            if not continuation:
                break
            if self._reminder_limit_reached(
                collected.reminders, list_id, max_reminders
            ):
                break
        return collected

    @staticmethod
    def _reminder_limit_reached(
        reminders: dict[str, Reminder],
        list_id: str,
        max_reminders: int | None,
    ) -> bool:
        """Whether enough live reminders were read to stop paging."""
        if max_reminders is None:
            return False
        return (
            sum(
                1
                for reminder in reminders.values()
                if reminder.list_id == list_id and not reminder.deleted
            )
            >= max_reminders
        )

    def alarms_for(self, reminder: Reminder) -> list[AlarmWithTrigger]:  # noqa: S3776
        """Fetch alarms + triggers for a reminder via lookup."""
        if not reminder.alarm_ids:
            return []

        resp = self._get_raw().lookup(
            record_names=[_as_record_name(uid, "Alarm") for uid in reminder.alarm_ids],
            zone_id=self._zone_id,
        )
        _assert_read_success(resp.records, "Lookup alarms")

        alarms = []
        for rec in resp.records:
            if isinstance(rec, CKRecord) and rec.recordType == "Alarm":
                alarm = self._mapper.record_to_alarm(rec)
                alarms.append(alarm)

        trigger_ids = [
            _as_record_name(alarm.trigger_id, "AlarmTrigger")
            for alarm in alarms
            if alarm.trigger_id
        ]
        trigger_map = {}
        if trigger_ids:
            trigger_response = self._get_raw().lookup(
                record_names=trigger_ids,
                zone_id=self._zone_id,
            )
            _assert_read_success(trigger_response.records, "Lookup alarm triggers")
            for rec in trigger_response.records:
                if isinstance(rec, CKRecord) and rec.recordType == "AlarmTrigger":
                    trigger = self._mapper.record_to_alarm_trigger(rec)
                    if trigger:
                        trigger_map[_as_record_name(trigger.id, "AlarmTrigger")] = (
                            trigger
                        )
        return [
            AlarmWithTrigger(
                alarm=alarm,
                trigger=(
                    trigger_map.get(_as_record_name(alarm.trigger_id, "AlarmTrigger"))
                    if alarm.trigger_id
                    else None
                ),
            )
            for alarm in alarms
        ]

    def tags_for(self, reminder: Reminder) -> list[Hashtag]:
        """Fetch hashtags for a reminder via lookup."""
        return self._lookup_related_records(
            raw_ids=reminder.hashtag_ids,
            prefix="Hashtag",
            record_type="Hashtag",
            mapper=self._mapper.record_to_hashtag,
            operation_name="Lookup hashtags",
        )

    def attachments_for(self, reminder: Reminder) -> list[Attachment]:
        """Fetch attachments for a reminder via lookup."""
        return self._lookup_related_records(
            raw_ids=reminder.attachment_ids,
            prefix="Attachment",
            record_type="Attachment",
            mapper=self._mapper.record_to_attachment,
            operation_name="Lookup attachments",
        )

    def recurrence_rules_for(self, reminder: Reminder) -> list[RecurrenceRule]:
        """Fetch recurrence rules for a reminder via lookup."""
        return self._lookup_related_records(
            raw_ids=reminder.recurrence_rule_ids,
            prefix="RecurrenceRule",
            record_type="RecurrenceRule",
            mapper=self._mapper.record_to_recurrence_rule,
            operation_name="Lookup recurrence rules",
        )
