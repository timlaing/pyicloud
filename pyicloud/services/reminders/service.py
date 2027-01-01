"""
High-level Reminders service built on top of the iCloud Reminders CloudKit API.

Public API:
  - RemindersService.lists() -> Iterable[RemindersList]
  - RemindersService.create_list(...) / update_list(...) / delete_list(...)
  - RemindersService.reminders(list_id=None) -> Iterable[Reminder]
  - RemindersService.list_reminders(list_id, include_completed=False, results_limit=200)
  - RemindersService.get(reminder_id) -> Reminder
  - RemindersService.sync_cursor() -> str
  - RemindersService.iter_changes(since=None) -> Iterable[ReminderChangeEvent]
  - RemindersService.create(...)
  - RemindersService.update(reminder) -> None
  - RemindersService.delete(reminder) -> None
  - RemindersService.move(reminder, target_list) -> list[Reminder]
  - RemindersService.reconcile_move(reminder, source, target, ...) -> list[Reminder]
  - RemindersService.set_early_reminders(reminder, alerts) -> None
  - RemindersService.set_urgent(reminder, enabled, person_id=None) -> None
  - RemindersService.add_location_trigger(reminder, ...) ->
    tuple[Alarm, LocationTrigger]
  - RemindersService.create_hashtag(...) / update_hashtag(...) /
    delete_hashtag(...)
  - RemindersService.create_url_attachment(...) / update_attachment(...) /
    delete_attachment(...)
  - RemindersService.create_recurrence_rule(...) / update_recurrence_rule(...) /
    delete_recurrence_rule(...)
  - RemindersService.alarms_for(reminder) -> list[AlarmWithTrigger]
  - RemindersService.tags_for(reminder) -> list[Hashtag]
  - RemindersService.attachments_for(reminder) -> list[Attachment]
  - RemindersService.recurrence_rules_for(reminder) -> list[RecurrenceRule]

The service returns typed reminder, list, alarm, attachment, hashtag, and
recurrence models so normal callers do not need to work with CloudKit records
directly.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Sequence
from datetime import datetime
import logging
from typing import Any, Union

from pyicloud.common.cloudkit import CKRecord, CKZoneIDReq
from pyicloud.common.cloudkit.base import CloudKitExtraMode
from pyicloud.services.base import BaseService

from ._lists import RemindersListAPI, list_edit_fields
from ._mappers import RemindersRecordMapper
from ._protocol import (
    _as_record_name,
    _decode_crdt_document,
    _encode_crdt_document,
    _generate_resolution_token_map,
)
from ._reads import ListDiscoveryState, RemindersReadAPI
from ._writes import RemindersWriteAPI, reminder_date_alarm_time
from .client import CloudKitRemindersClient
from .exceptions import RemindersMoveIncompleteError
from .models import (
    Alarm,
    AlarmWithTrigger,
    DateTrigger,
    EarlyReminder,
    Hashtag,
    ImageAttachment,
    ListRemindersResult,
    LocationTrigger,
    Proximity,
    RecurrenceDayOfWeek,
    RecurrenceFrequency,
    RecurrenceRule,
    Reminder,
    ReminderChangeEvent,
    RemindersList,
    URLAttachment,
    VehicleTrigger,
)
from .models.domain import ZonedRemindersRecord

LOGGER = logging.getLogger(__name__)

Attachment = Union[URLAttachment, ImageAttachment]
_ListCacheKey = tuple[str, str, str, str | None]


class RemindersService(BaseService):
    """
    Typed Reminders API for snapshot reads, incremental sync, and mutations.

    Use this service for list discovery, private list CRUD, reminder CRUD, and
    supported reminder metadata such as alarms, attachments, and recurrence rules.
    """

    _CONTAINER = "com.apple.reminders"
    _ENV = "production"
    _SCOPE = "private"

    def __init__(
        self,
        service_root: str,
        session: Any,
        params: dict[str, Any],
        *,
        cloudkit_validation_extra: CloudKitExtraMode | None = None,
    ):
        super().__init__(service_root, session, params)
        endpoint = (
            f"{self.service_root}/database/1/"
            f"{self._CONTAINER}/{self._ENV}/{self._SCOPE}"
        )
        base_params = {
            "remapEnums": True,
            "getCurrentSyncToken": True,
            **(params or {}),
        }
        self._raw = CloudKitRemindersClient(
            endpoint,
            session,
            base_params,
            validation_extra=cloudkit_validation_extra,
        )
        shared_endpoint = (
            f"{self.service_root}/database/1/{self._CONTAINER}/{self._ENV}/shared"
        )
        self._shared_raw = CloudKitRemindersClient(
            shared_endpoint,
            session,
            base_params,
            validation_extra=cloudkit_validation_extra,
        )
        self._list_zones: dict[_ListCacheKey, RemindersList] = {}
        self._list_zone_mutations: dict[
            _ListCacheKey, tuple[int, RemindersList | None]
        ] = {}
        self._active_discoveries = 0
        self._discovery_order = 0
        self._committed_discovery_order = 0

        def get_raw() -> CloudKitRemindersClient:
            return self._raw

        self._list_writes = RemindersListAPI(get_raw, LOGGER)
        self._mapper = RemindersRecordMapper(get_raw, LOGGER)
        self._reads = RemindersReadAPI(
            get_raw, self._mapper, LOGGER, lambda: self._shared_raw
        )
        self._writes = RemindersWriteAPI(
            get_raw,
            self._mapper,
            LOGGER,
            account_id=(params or {}).get("dsid"),
        )

    def lists(self) -> Iterable[RemindersList]:
        """
        Yield reminder lists as ``RemindersList`` models.

        Use this to discover available lists and obtain the ``list_id`` values
        needed by creation and query helpers.
        """

        state = ListDiscoveryState()
        return self._cache_lists(self._reads.lists(state=state), state=state)

    def create_list(
        self,
        title: str,
        *,
        color: str | None = None,
        badge_emblem: str | None = None,
        sorting_style: str = "manual",
    ) -> RemindersList:
        """Create a private reminder list and return it.

        Supply a non-blank title. ``color`` accepts a symbolic color name,
        ``#RRGGBB``, or Apple color JSON; the default is blue.
        """
        created = self._list_writes.create_list(
            title, color=color, badge_emblem=badge_emblem, sorting_style=sorting_style
        )
        self._cache_list_mutation(created, created)
        return created

    def update_list(
        self,
        target_list: str | RemindersList,
        *,
        title: str | None = None,
        color: str | None = None,
        badge_emblem: str | None = None,
        sorting_style: str | None = None,
    ) -> RemindersList:
        """Update and return a private list, leaving omitted fields unchanged.

        Supply at least one field. Shared lists, groups, and deleted lists
        cannot be updated. See :meth:`create_list` for color formats.
        """
        fields = list_edit_fields(
            title=title,
            color=color,
            badge_emblem=badge_emblem,
            sorting_style=sorting_style,
        )
        updated = self._list_writes.update_list(
            self._list_write_context(target_list), fields
        )
        self._cache_list_mutation(updated, updated)
        return updated

    def delete_list(self, target_list: str | RemindersList) -> None:
        """Soft-delete a private list, as the iPhone app does.

        Does not rewrite ``Account.ListIDsMergeableOrdering``. Shared lists
        and groups cannot be deleted. A list already soft-deleted is unchanged.
        """
        target = self._list_write_context(target_list)
        self._list_writes.delete_list(target)
        self._cache_list_mutation(target, None)

    def _list_write_context(self, target: str | RemindersList) -> RemindersList:
        if isinstance(target, str):
            return self._list_context(_as_record_name(target, "List"))
        return target

    def _cache_list_mutation(
        self, target: RemindersList, item: RemindersList | None
    ) -> None:
        key = (
            _as_record_name(target.id, "List"),
            target.scope,
            target.zone_name,
            target.zone_owner,
        )
        self._apply_list_mutation(self._list_zones, key, item)
        self._discovery_order += 1
        if self._active_discoveries:
            self._list_zone_mutations[key] = (self._discovery_order, item)

    @staticmethod
    def _apply_list_mutation(
        routes: dict[_ListCacheKey, RemindersList],
        key: _ListCacheKey,
        item: RemindersList | None,
    ) -> None:
        if item is None:
            routes.pop(key, None)
        else:
            routes[key] = item

    def _cache_lists(
        self, items: Iterable[RemindersList], *, state: ListDiscoveryState
    ) -> Iterable[RemindersList]:
        """Replace the routing snapshot only when discovery completes."""
        self._discovery_order += 1
        order = self._discovery_order
        self._active_discoveries += 1
        discovered: dict[_ListCacheKey, RemindersList] = {}
        try:
            for item in items:
                if not item.deleted:
                    discovered[
                        (item.id, item.scope, item.zone_name, item.zone_owner)
                    ] = item
                yield item
            if state.complete and order > self._committed_discovery_order:
                # Only writes newer than this snapshot override what it saw.
                pending = {
                    key: mutation
                    for key, mutation in self._list_zone_mutations.items()
                    if mutation[0] > order
                }
                for key, (_, replacement) in pending.items():
                    self._apply_list_mutation(discovered, key, replacement)
                self._list_zones = discovered
                self._committed_discovery_order = order
                self._list_zone_mutations = pending
        finally:
            self._active_discoveries -= 1
            if not self._active_discoveries:
                self._list_zone_mutations.clear()

    def reminders(
        self,
        list_id: str | RemindersList | None = None,
    ) -> Iterable[Reminder]:
        """
        Yield reminders across all lists or for a specific list.

        Args:
            list_id: Optional list identifier. When provided, only reminders in
                that list are returned.
        """
        reminder_map: dict[tuple[str, str, str | None, str], Reminder] = {}

        list_ids: list[str | RemindersList] = (
            [list_id] if list_id else list(self.lists())
        )

        for lid in list_ids:
            batch = self.list_reminders(
                list_id=lid,
                include_completed=True,
                results_limit=200,
            )
            for reminder in batch.reminders:
                reminder_map[
                    (
                        reminder.scope,
                        reminder.zone_name,
                        reminder.zone_owner,
                        reminder.id,
                    )
                ] = reminder

        yield from reminder_map.values()

    def sync_cursor(self) -> str:
        """
        Return the current sync token for the Reminders zone.

        Persist this token and pass it to ``iter_changes(since=...)`` later to
        enumerate only newer changes.
        """
        return self._reads.sync_cursor()

    def iter_changes(
        self,
        *,
        since: str | None = None,
    ) -> Iterable[ReminderChangeEvent]:
        """
        Yield reminder change events since an optional sync token.

        Updated reminders are returned with ``type="updated"`` and a hydrated
        ``reminder`` payload. Deletions are returned with ``type="deleted"``
        and only the ``reminder_id`` populated.
        """
        return self._reads.iter_changes(since=since)

    def _list_route(
        self, list_id: str, *, discover: bool = False
    ) -> tuple[str, str, str | None]:
        """Resolve a unique cached list route, rejecting ambiguous record IDs."""
        matches = [item for key, item in self._list_zones.items() if key[0] == list_id]
        if not matches and discover:
            state = ListDiscoveryState()
            list(
                self._cache_lists(
                    self._reads.lists(routing_only=True, state=state), state=state
                )
            )
            matches = [
                item for key, item in self._list_zones.items() if key[0] == list_id
            ]
        if len(matches) > 1:
            raise ValueError(
                "Ambiguous list ID; pass a RemindersList with zone metadata"
            )
        if matches:
            item = matches[0]
            return item.scope, item.zone_name, item.zone_owner
        return "private", "Reminders", None

    def _apis_for(
        self, record: ZonedRemindersRecord
    ) -> tuple[RemindersReadAPI, RemindersWriteAPI]:
        """Build immutable per-operation routing without changing private helpers."""
        route = (record.scope, record.zone_name, record.zone_owner)
        if (
            isinstance(record, Reminder)
            and "scope" not in record.model_fields_set
            and not {"zone_name", "zone_owner"} & record.model_fields_set
        ):
            route = self._list_route(record.list_id, discover=True)
        scope, zone_name, zone_owner = route
        if route == ("private", "Reminders", None):
            return self._reads, self._writes
        raw = self._shared_raw if scope == "shared" else self._raw
        mapper = RemindersRecordMapper(
            lambda: raw,
            LOGGER,
            scope=scope,
            zone_name=zone_name,
            zone_owner=zone_owner,
        )
        zone_id = CKZoneIDReq(
            zoneName=zone_name,
            ownerRecordName=zone_owner,
            zoneType="REGULAR_CUSTOM_ZONE",
        )
        return (
            RemindersReadAPI(lambda: raw, mapper, LOGGER, zone_id=zone_id),
            RemindersWriteAPI(
                lambda: raw,
                mapper,
                LOGGER,
                zone_id=zone_id,
                account_id=self.params.get("dsid"),
                scope=scope,
            ),
        )

    def get(
        self, reminder_id: str, *, list_context: RemindersList | Reminder | None = None
    ) -> Reminder:
        """
        Return a single reminder by ID.

        Args:
            reminder_id: The full reminder record identifier.
            list_context: List or reminder carrying the shared zone identity.
        """
        reads = self._reads if list_context is None else self._apis_for(list_context)[0]
        return reads.get(reminder_id)

    def _list_context(self, value: str | RemindersList) -> RemindersList:
        """Retain an explicit route or resolve a unique string list identity."""
        if isinstance(value, RemindersList):
            return value
        scope, zone_name, zone_owner = self._list_route(value, discover=True)
        return RemindersList(
            id=value, title="", scope=scope, zone_name=zone_name, zone_owner=zone_owner
        )

    def create(
        self,
        list_id: str | RemindersList,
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
        """
        Create a reminder and return the hydrated ``Reminder`` model.

        Args:
            list_id: Target reminder list ID.
            title: Reminder title.
            desc: Reminder notes/body text.
            completed: Whether the reminder should be created as completed.
            due_date: Optional due date. Naive datetimes are treated as UTC.
            priority: Apple Reminders priority value. Common values are
                ``0`` (none), ``1`` (high), ``5`` (medium), and ``9`` (low).
            flagged: Whether the reminder is flagged.
            all_day: Whether the reminder should be treated as all-day.
            time_zone: Optional IANA time zone name for the due date. When
                omitted, it is taken from a ``ZoneInfo`` due date, or set to
                ``UTC`` for naive and UTC due dates (not for all-day ones).
            parent_reminder_id: Optional parent reminder ID for subtasks.
            alarm: Also create a date alarm at the due date, so Apple devices
                alert when the reminder is due. Requires a timed due date and
                a time zone; a due date alone does not alert.
        """
        context = self._list_context(list_id)
        return self._apis_for(context)[1].create(
            list_id=context.id,
            title=title,
            desc=desc,
            completed=completed,
            due_date=due_date,
            priority=priority,
            flagged=flagged,
            all_day=all_day,
            time_zone=time_zone,
            parent_reminder_id=parent_reminder_id,
            alarm=alarm,
        )

    def update(self, reminder: Reminder) -> None:
        """
        Persist changes made to a ``Reminder`` model back to iCloud.

        Fetch the reminder, mutate its fields locally, then pass it to
        ``update()``. Date alarms follow the due date: they move with a timed
        due date and are deleted when the due date is cleared or made all-day.
        """
        reads, writes = self._apis_for(reminder)
        date_alarms = (
            [
                pair
                for pair in reads.alarms_for(reminder)
                if isinstance(pair.trigger, DateTrigger)
            ]
            if reminder.alarm_ids
            else []
        )
        writes.update(reminder, date_alarms)

    def delete(self, reminder: Reminder) -> None:
        """
        Soft-delete a reminder in iCloud.

        The provided ``Reminder`` model is marked deleted and the remote record
        is updated accordingly.
        """
        self._apis_for(reminder)[1].delete(reminder)

    def move(
        self, reminder: Reminder, target_list: str | RemindersList
    ) -> list[Reminder]:
        """
        Move a reminder, with its subtasks, to another list in the same zone.

        The reminder's ``List`` reference is pointed at ``target_list``. The
        list it is moved from is the one the server has it in, which can
        differ from a stale local ``list_id``. Its subtasks, at any depth, are
        found by reading that list (completed ones included) and are moved in
        the same atomic request. The source list is re-read afterwards, and
        any late descendants added during the move follow in a second atomic
        request, so children created concurrently are not left stranded.
        Manually sorted lists keep a consistent order: the moved reminders
        leave the source list's order and the reminder is appended to the
        target list's order.

        Returns the subtasks that were moved along, read as ``reminders()``
        reads them (Urgent state included). ``reminder`` and those subtasks
        have their ``list_id``, ``record_change_tag`` and zone fields
        updated.

        Raises:
            ValueError: ``reminder`` is a subtask, locally or on the server
                (move its parent instead), a live subtask sits under a
                deleted one, or ``target_list`` is in another scope or zone
                (for example a shared list when the reminder is private), or
                is a list group or a deleted list.
            LookupError: ``reminder`` or ``target_list`` does not exist.
            RemindersMoveIncompleteError: the main move committed, but reading
                or moving late descendants failed. Call ``reconcile_move()``
                with the error's ``source_list_id``, ``target_list_id`` and
                ``moved_subtasks`` to repair any stranded children.
        """
        context = self._list_context(target_list)
        reads, writes = self._apis_for(reminder)
        source_list_id = writes.move_source(reminder, context)
        if context.id == source_list_id:
            return []
        subtasks = self._source_descendants(
            reads, writes.route, source_list_id, [reminder.id]
        )
        writes.move(reminder, context, source_list_id, subtasks)
        try:
            late = self._reconcile_move(
                reads, writes, reminder, context, source_list_id, subtasks
            )
        except Exception as err:  # pylint: disable=broad-exception-caught
            raise RemindersMoveIncompleteError(
                f"Moved {reminder.id} to {context.id}, but reconciling late "
                f"subtasks from {source_list_id} failed; call reconcile_move() "
                "with this error's source and target to repair the move",
                reminder_id=reminder.id,
                source_list_id=source_list_id,
                target_list_id=context.id,
                moved_subtasks=subtasks,
            ) from err
        return [*subtasks, *late]

    def reconcile_move(
        self,
        reminder: Reminder,
        source_list: str | RemindersList,
        target_list: str | RemindersList,
        moved_subtasks: Sequence[Reminder] = (),
    ) -> list[Reminder]:
        """
        Move any descendants left in ``source_list`` after an incomplete move.

        Use this after :class:`RemindersMoveIncompleteError` to repair a
        partial move: pass the error's ``source_list_id``, ``target_list_id``
        and ``moved_subtasks``. The source list is re-read and any live
        descendants of ``reminder`` or of ``moved_subtasks`` still there are
        moved to ``target_list`` in one atomic request. Returns the subtasks
        moved by this call.
        """
        reads, writes = self._apis_for(reminder)
        route = writes.route
        source_context = self._move_list_context(source_list, route)
        target_context = self._move_list_context(target_list, route)
        return self._reconcile_move(
            reads,
            writes,
            reminder,
            target_context,
            source_context.id,
            moved_subtasks,
        )

    @staticmethod
    def _move_list_context(
        value: str | RemindersList,
        route: tuple[str, str, str | None],
    ) -> RemindersList:
        """Interpret a reconciliation list ID inside an already resolved route."""
        context = (
            value
            if isinstance(value, RemindersList)
            else RemindersList(
                id=value,
                title="",
                scope=route[0],
                zone_name=route[1],
                zone_owner=route[2],
            )
        )
        if (context.scope, context.zone_name, context.zone_owner) != route:
            raise ValueError(f"Cannot reconcile a move to {context.id} in another zone")
        return context

    def _reconcile_move(
        self,
        reads: RemindersReadAPI,
        writes: RemindersWriteAPI,
        reminder: Reminder,
        target_list: RemindersList,
        source_list_id: str,
        moved_subtasks: Sequence[Reminder],
    ) -> list[Reminder]:
        """Re-read the source list and move descendants added during the move."""
        roots = [reminder.id, *(item.id for item in moved_subtasks)]
        late = self._source_descendants(reads, writes.route, source_list_id, roots)
        if late:
            writes.move_descendants(
                reminder, target_list, source_list_id, moved_subtasks, late
            )
        return late

    @staticmethod
    def _child_map(result: ListRemindersResult) -> dict[str, list[Reminder]]:
        """Group reminders in a list by their parent record name."""
        children: dict[str, list[Reminder]] = {}
        items: list[Reminder] = result.reminders
        for item in items:
            if item.parent_reminder_id:
                parent = _as_record_name(item.parent_reminder_id, "Reminder")
                children.setdefault(parent, []).append(item)
        return children

    @classmethod
    def _source_descendants(
        cls,
        reads: RemindersReadAPI,
        route: tuple[str, str, str | None],
        list_id: str,
        root_ids: Sequence[str],
    ) -> list[Reminder]:
        """Return the live descendants of ``root_ids`` in a list, parents first.

        Deleted reminders are walked through but not returned. A live
        reminder under a deleted one is refused with ``ValueError``: moving
        it would split the hierarchy, and leaving it would hide it.
        """
        scope, zone_name, zone_owner = route
        source, raw_reminders = reads.list_reminders_with_records(
            list_id=list_id,
            include_completed=True,
            scope=scope,
            zone_name=zone_name,
            zone_owner=zone_owner,
            download_assets=False,
        )
        children = cls._child_map(source)
        roots = [_as_record_name(name, "Reminder") for name in root_ids]
        pending: deque[tuple[str, str | None]] = deque((name, None) for name in roots)
        seen = set(roots)
        found: list[Reminder] = []
        while pending:
            name, deleted_ancestor = pending.popleft()
            for child in children.get(name, []):
                child_name = _as_record_name(child.id, "Reminder")
                if child_name in seen:
                    continue
                seen.add(child_name)
                if child.deleted:
                    pending.append((child_name, deleted_ancestor or child_name))
                    continue
                if deleted_ancestor:
                    raise ValueError(
                        f"A subtask {child_name} is under the deleted subtask "
                        f"{deleted_ancestor}"
                    )
                pending.append((child_name, None))
                found.append(child)
        return reads.hydrate_reminders(found, raw_reminders)

    def set_early_reminders(
        self,
        reminder: Reminder,
        alerts: Sequence[EarlyReminder],
    ) -> None:
        """
        Replace a reminder's "Early Reminder" alerts (before the due date).

        Apple stores early reminders in the reminder record's
        ``DueDateDeltaAlertsData`` field rather than as alarm records. The
        payload carries a per-account ``accountIdentifier``: a value the
        Reminders app already wrote is reused, and otherwise the signed-in
        account's directory id is used, so no extra input is needed even for
        an account's first early reminder. Pass an empty ``alerts`` sequence
        to remove them all.
        """
        self._apis_for(reminder)[1].set_early_reminders(reminder, alerts)

    def set_urgent(
        self,
        reminder: Reminder,
        enabled: bool,
        *,
        person_id: str | None = None,
    ) -> None:
        """
        Enable or disable Urgent presentation alarms (iOS 26.2+) on a reminder.

        The state is an uploaded asset plus a checksum string. Apple only
        exposes the per-account ``person_id`` on a reminder the app itself
        marked Urgent, so read one of those first (or pass ``person_id``).
        The checksum Apple writes is not reproducible; the SHA-512 of the
        asset bytes is written in its place, which the server accepted.
        """
        self._apis_for(reminder)[1].set_urgent(reminder, enabled, person_id=person_id)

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
        """
        Add a location-based alarm trigger to a reminder.

        Returns the created ``Alarm`` and ``LocationTrigger`` records.
        """
        return self._apis_for(reminder)[1].add_location_trigger(
            reminder=reminder,
            title=title,
            address=address,
            latitude=latitude,
            longitude=longitude,
            radius=radius,
            proximity=proximity,
        )

    def add_date_alarm(self, reminder: Reminder) -> tuple[Alarm, DateTrigger]:
        """
        Add a date alarm at the reminder's current due date.

        Apple devices only alert for a timed due date when the reminder has
        such an alarm. The reminder needs a timed due date and a time zone.
        Returns the created ``Alarm`` and ``DateTrigger`` records.
        """
        return self._apis_for(reminder)[1].add_date_alarm(reminder)

    @staticmethod
    def check_date_alarm(reminder: Reminder) -> None:
        """
        Check that ``reminder`` can have a date alarm, without any request.

        Raises ``ValueError`` when it has no timed due date or no known IANA
        time zone. Call it before ``update()`` when an ``add_date_alarm()``
        follows, so that an invalid alarm does not leave a partial change.
        """
        reminder_date_alarm_time(reminder)

    def create_hashtag(self, reminder: Reminder, name: str) -> Hashtag:
        """Create and attach a hashtag to ``reminder``."""
        return self._apis_for(reminder)[1].create_hashtag(reminder, name)

    def update_hashtag(self, hashtag: Hashtag, name: str) -> None:
        """
        Update a hashtag name.

        Note: the iCloud Reminders web app currently treats hashtag names as
        effectively read-only in some live flows, so rename behavior may not be
        reflected consistently outside the API.
        """
        self._apis_for(hashtag)[1].update_hashtag(hashtag, name)

    def delete_hashtag(self, reminder: Reminder, hashtag: Hashtag) -> None:
        """Detach and delete a hashtag from ``reminder``."""
        self._apis_for(reminder)[1].delete_hashtag(reminder, hashtag)

    def create_url_attachment(
        self,
        reminder: Reminder,
        url: str,
        uti: str = "public.url",
    ) -> URLAttachment:
        """Create a URL attachment on ``reminder``."""
        return self._apis_for(reminder)[1].create_url_attachment(reminder, url, uti)

    def update_attachment(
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
        """
        Update a reminder attachment in place.

        URL attachments can update ``url`` and ``uti``. Image attachments can
        update metadata such as filename, size, and dimensions.
        """
        self._apis_for(attachment)[1].update_attachment(
            attachment,
            url=url,
            uti=uti,
            filename=filename,
            file_size=file_size,
            width=width,
            height=height,
        )

    def delete_attachment(self, reminder: Reminder, attachment: Attachment) -> None:
        """Detach and delete an attachment from ``reminder``."""
        self._apis_for(reminder)[1].delete_attachment(reminder, attachment)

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
        """
        Create and attach a recurrence rule to ``reminder``.

        ``occurrence_count=0`` means the recurrence is open-ended. Selector
        lists (``days_of_the_week``, ``days_of_the_month``, ...) narrow when
        the rule fires, e.g. weekdays or the last day of the month.
        """
        return self._apis_for(reminder)[1].create_recurrence_rule(
            reminder,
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
        """Update fields on an existing recurrence rule.

        Selector arguments follow patch semantics: ``None`` leaves the field
        unchanged and an empty list clears it.
        """
        self._apis_for(recurrence_rule)[1].update_recurrence_rule(
            recurrence_rule,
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

    def delete_recurrence_rule(
        self,
        reminder: Reminder,
        recurrence_rule: RecurrenceRule,
    ) -> None:
        """Detach and delete a recurrence rule from ``reminder``."""
        self._apis_for(reminder)[1].delete_recurrence_rule(reminder, recurrence_rule)

    def list_reminders(
        self,
        list_id: str | RemindersList,
        include_completed: bool = False,
        results_limit: int = 200,
        *,
        max_reminders: int | None = None,
        download_assets: bool = True,
    ) -> ListRemindersResult:
        """
        Return a compound reminder snapshot for one list.

        The result includes the list's reminders plus related alarms,
        triggers, attachments, hashtags, and recurrence rules keyed by ID.

        ``results_limit`` is the CloudKit page size; all pages are fetched
        unless ``max_reminders`` is given, in which case paging stops once that
        many live reminders of the list were read (related records may then be
        partial). ``download_assets=False`` skips per-reminder asset downloads
        (Urgent alarm details keep only their checksum).
        """
        if isinstance(list_id, RemindersList):
            scope, zone_name, zone_owner = (
                list_id.scope,
                list_id.zone_name,
                list_id.zone_owner,
            )
            list_id = list_id.id
        else:
            scope, zone_name, zone_owner = self._list_route(list_id, discover=True)
        reads = self._apis_for(
            RemindersList(
                id=list_id,
                title="",
                scope=scope,
                zone_name=zone_name,
                zone_owner=zone_owner,
            )
        )[0]
        return reads.list_reminders(
            list_id=list_id,
            include_completed=include_completed,
            results_limit=results_limit,
            max_reminders=max_reminders,
            download_assets=download_assets,
            scope=scope,
            zone_name=zone_name,
            zone_owner=zone_owner,
        )

    def alarms_for(self, reminder: Reminder) -> list[AlarmWithTrigger]:
        """Return alarm rows, including attached location or date triggers."""
        return self._apis_for(reminder)[0].alarms_for(reminder)

    def tags_for(self, reminder: Reminder) -> list[Hashtag]:
        """Return hashtags currently attached to ``reminder``."""
        return self._apis_for(reminder)[0].tags_for(reminder)

    def attachments_for(self, reminder: Reminder) -> list[Attachment]:
        """Return attachments currently attached to ``reminder``."""
        return self._apis_for(reminder)[0].attachments_for(reminder)

    def recurrence_rules_for(self, reminder: Reminder) -> list[RecurrenceRule]:
        """Return recurrence rules currently attached to ``reminder``."""
        return self._apis_for(reminder)[0].recurrence_rules_for(reminder)

    # Compatibility wrappers for the service's tested helper surface.
    def _decode_crdt_document(self, encrypted_value: str | bytes) -> str:
        return _decode_crdt_document(encrypted_value)

    def _encode_crdt_document(self, text: str) -> str:
        return _encode_crdt_document(text)

    def _generate_resolution_token_map(self, fields_modified: list[str]) -> str:
        return _generate_resolution_token_map(fields_modified)

    def _record_to_list(self, rec: CKRecord) -> RemindersList:
        return self._mapper.record_to_list(rec)

    def _record_to_reminder(self, rec: CKRecord) -> Reminder:
        return self._mapper.record_to_reminder(rec)

    def _record_to_alarm(self, rec: CKRecord) -> Alarm:
        return self._mapper.record_to_alarm(rec)

    def _record_to_alarm_trigger(
        self, rec: CKRecord
    ) -> LocationTrigger | DateTrigger | VehicleTrigger | None:
        return self._mapper.record_to_alarm_trigger(rec)

    def _record_to_attachment(self, rec: CKRecord) -> Attachment | None:
        return self._mapper.record_to_attachment(rec)

    def _record_to_hashtag(self, rec: CKRecord) -> Hashtag:
        return self._mapper.record_to_hashtag(rec)

    def _record_to_recurrence_rule(self, rec: CKRecord) -> RecurrenceRule:
        return self._mapper.record_to_recurrence_rule(rec)
