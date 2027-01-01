"""
List sections for the Reminders service.

A section is a ``ListSection`` record that references its list. Which reminder
sits in which section is stored on the list record, as a JSON asset shared by
every reminder in the list. Each write therefore merges into the current asset
and is conditional on the list's change tag.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
import hashlib
import json
import time
from typing import Any
import uuid

from pyicloud.common.cloudkit import (
    CKModifyOperation,
    CKRecord,
    CKTombstoneRecord,
    CKWriteParent,
    CKWriteRecord,
    CKZoneChangesZoneReq,
    CKZoneID,
    CKZoneIDReq,
)

from ._protocol import (
    _APPLE_EPOCH_OFFSET,
    _as_raw_id,
    _as_record_name,
    _generate_resolution_token_map,
    _merge_resolution_token_map,
)
from ._support import (
    _assert_modify_success,
    _assert_read_success,
    _response_record_change_tag,
)
from .client import CloudKitRemindersClient
from .exceptions import RemindersApiError
from .models import ListSection

_DATA_FIELD = "MembershipsOfRemindersInSectionsAsData"
_CHECKSUM_FIELD = "MembershipsOfRemindersInSectionsChecksum"
_DATA_TOKEN = "membershipsOfRemindersInSectionsAsData"
_CHECKSUM_TOKEN = "membershipsOfRemindersInSectionsChecksum"
_SCHEMA_VERSION = 20230430
_WRITE_ATTEMPTS = 4
_LOOKUP_BATCH = 200
_CONFLICT_CODES = frozenset({"CONFLICT", "SERVER_RECORD_CHANGED"})


def _is_conflict(error: RemindersApiError) -> bool:
    """Report whether CloudKit rejected a write because the record changed."""
    payload = error.payload
    records: object = (
        payload.get("records") if isinstance(payload, Mapping) else payload
    )
    return isinstance(records, list) and any(
        isinstance(record, Mapping) and record.get("serverErrorCode") in _CONFLICT_CODES
        for record in records
    )


def _has_asset_counter(token_map: str | None) -> bool:
    """Check for an existing asset counter without requiring valid metadata."""
    if not token_map:
        return False
    try:
        document: object = json.loads(token_map)
    except (ValueError, TypeError):
        return False
    if not isinstance(document, dict):
        return False
    tokens: object = document.get("map")
    return isinstance(tokens, dict) and _DATA_TOKEN in tokens


def _member_guard(record: CKRecord) -> CKModifyOperation:
    """Guard a validated member without changing its fields."""
    if not record.recordChangeTag:
        raise RemindersApiError(f"{record.recordName} has no change tag")
    return CKModifyOperation(
        operationType="update",
        record=CKWriteRecord(
            recordName=record.recordName,
            recordType=record.recordType,
            recordChangeTag=record.recordChangeTag,
            fields={},
        ),
    )


def _assignment_batches(
    changes: Mapping[str, str | None],
) -> Iterable[tuple[dict[str, str | None], set[str]]]:
    """Group assignments and their guards, bounding both batch size and ops."""
    batch: dict[str, str | None] = {}
    filed: set[str] = set()
    for member, group in changes.items():
        names = (
            {
                _as_record_name(member, "Reminder"),
                _as_record_name(group, "ListSection"),
            }
            if group is not None
            else set()
        )
        if (
            len(batch) >= _LOOKUP_BATCH
            or 1 + len(filed) + len(names - filed) > _LOOKUP_BATCH
        ):
            yield batch, filed
            batch, filed = {}, set()
        filed.update(names)
        batch[member] = group
    if batch:
        yield batch, filed


class RemindersSectionsAPI:
    """Section reads and writes for one Reminders zone."""

    def __init__(
        self,
        get_raw: Callable[[], CloudKitRemindersClient],
        zone_id: CKZoneIDReq,
        route: tuple[str, str, str | None],
    ) -> None:
        self._get_raw = get_raw
        self._zone_id = zone_id
        self._scope, self._zone_name, self._zone_owner = route

    def sections(self, list_id: str) -> list[ListSection]:
        """Return the live sections of ``list_id``, oldest first.

        CloudKit has no per-list index for sections, so this walks the zone's
        ``ListSection`` changes.
        """
        list_record_name = _as_record_name(list_id, "List")
        found: dict[str, tuple[int, ListSection]] = {}
        sync_token: str | None = None
        more_coming = True
        while more_coming:
            response = self._get_raw().changes(
                zone_req=CKZoneChangesZoneReq(
                    zoneID=CKZoneID.model_validate(self._zone_id.model_dump()),
                    desiredRecordTypes=["ListSection"],
                    syncToken=sync_token,
                )
            )
            more_coming = False
            for zone in response.zones:
                _assert_read_success(zone.records, "Fetch list sections")
                for record in zone.records:
                    self._collect(found, record, list_record_name)
                sync_token = zone.syncToken
                more_coming = more_coming or bool(zone.moreComing)
        return [section for _, section in sorted(found.values(), key=lambda v: v[0])]

    def _collect(
        self,
        found: dict[str, tuple[int, ListSection]],
        record: object,
        list_record_name: str,
    ) -> None:
        """Apply one change-feed entry to the sections found so far."""
        if isinstance(record, CKTombstoneRecord):
            record_type: object = getattr(record, "recordType", None)
            if record_type is None or record_type == "ListSection":
                found.pop(record.recordName, None)
            return
        if not isinstance(record, CKRecord) or record.recordType != "ListSection":
            return
        name = record.recordName
        fields = record.fields
        parent = fields.get_value("List")
        if (
            record.deleted
            or fields.get_value("Deleted")
            or parent is None
            or parent.recordName != list_record_name
        ):
            found.pop(name, None)
            return
        canonical = fields.get_value("CanonicalName")
        created = fields.get_value("CreationDate")
        found[name] = (
            int(created.timestamp() * 1000) if created else 0,
            ListSection(
                id=name,
                list_id=list_record_name,
                name=fields.get_value("DisplayName") or canonical or "",
                canonical_name=canonical,
                record_change_tag=record.recordChangeTag,
                scope=self._scope,
                zone_name=self._zone_name,
                zone_owner=self._zone_owner,
            ),
        )

    def lookup(self, list_id: str, section_ids: Iterable[str]) -> list[ListSection]:
        """Return the live sections of ``list_id`` among ``section_ids``.

        Much cheaper than ``sections()`` when the IDs are already known, for
        example from ``memberships()``. Unknown IDs are left out.
        """
        names = sorted({_as_record_name(i, "ListSection") for i in section_ids})
        list_record_name = _as_record_name(list_id, "List")
        found: dict[str, tuple[int, ListSection]] = {}
        for start in range(0, len(names), _LOOKUP_BATCH):
            response = self._get_raw().lookup(
                names[start : start + _LOOKUP_BATCH], zone_id=self._zone_id
            )
            _assert_read_success(
                [
                    record
                    for record in response.records
                    if getattr(record, "serverErrorCode", None) != "NOT_FOUND"
                ],
                "Look up list sections",
            )
            for record in response.records:
                if isinstance(record, CKRecord):
                    self._collect(found, record, list_record_name)
        return [section for _, section in sorted(found.values(), key=lambda v: v[0])]

    def create_section(
        self, list_id: str, name: str, *, canonical_name: str | None = None
    ) -> ListSection:
        """Create a section in ``list_id``."""
        if not name.strip():
            raise ValueError("A section needs a name")
        list_record_name = _as_record_name(list_id, "List")
        record_name = _as_record_name(str(uuid.uuid4()).upper(), "ListSection")
        canonical = canonical_name or name
        response = self._get_raw().modify(
            operations=[
                CKModifyOperation(
                    operationType="create",
                    record=CKWriteRecord.model_validate({
                        "recordName": record_name,
                        "recordType": "ListSection",
                        "fields": {
                            "CanonicalName": {
                                "type": "STRING",
                                "value": canonical,
                                "isEncrypted": True,
                            },
                            "DisplayName": {
                                "type": "STRING",
                                "value": name,
                                "isEncrypted": True,
                            },
                            "List": {
                                "type": "REFERENCE",
                                "value": {
                                    "recordName": list_record_name,
                                    "action": "VALIDATE",
                                },
                            },
                            "CreationDate": {
                                "type": "TIMESTAMP",
                                "value": int(time.time() * 1000),
                            },
                            "Deleted": {"type": "INT64", "value": 0},
                            "Imported": {"type": "INT64", "value": 0},
                            "ResolutionTokenMap": {
                                "type": "STRING",
                                "value": _generate_resolution_token_map([
                                    "canonicalName",
                                    "displayName",
                                    "list",
                                    "creationDate",
                                    "minimumSupportedVersion",
                                ]),
                            },
                        },
                        "parent": CKWriteParent(recordName=list_record_name),
                    }),
                )
            ],
            zone_id=self._zone_id,
        )
        _assert_modify_success(response, "Create list section")
        return ListSection(
            id=record_name,
            list_id=list_record_name,
            name=name,
            canonical_name=canonical,
            record_change_tag=_response_record_change_tag(response, record_name),
            scope=self._scope,
            zone_name=self._zone_name,
            zone_owner=self._zone_owner,
        )

    def memberships(self, list_id: str) -> dict[str, str]:
        """Map each sectioned reminder ID in ``list_id`` to its section ID.

        The list's asset can retain stale entries. Omit memberships whose
        reminder or section is missing, deleted, or outside the list.
        """
        document = self._document(self._list_record(list_id))
        sectioned = {
            _as_record_name(entry["memberID"], "Reminder"): _as_record_name(
                entry["groupID"], "ListSection"
            )
            for entry in document["memberships"]
            if entry.get("groupID")
        }
        present = self._in_list(list_id, (*sectioned, *sectioned.values()))
        return {
            name: group
            for name, group in sectioned.items()
            if name in present and group in present
        }

    def _in_list(
        self, list_id: str, record_names: Iterable[str]
    ) -> dict[str, CKRecord]:
        """Return the requested live records of ``list_id``, keyed by name."""
        list_record_name = _as_record_name(list_id, "List")
        names = sorted(set(record_names))
        present: dict[str, CKRecord] = {}
        for start in range(0, len(names), _LOOKUP_BATCH):
            response = self._get_raw().lookup(
                names[start : start + _LOOKUP_BATCH], zone_id=self._zone_id
            )
            _assert_read_success(
                [
                    record
                    for record in response.records
                    if getattr(record, "serverErrorCode", None) != "NOT_FOUND"
                ],
                "Look up list section members",
            )
            for record in response.records:
                if not isinstance(record, CKRecord):
                    continue
                parent = record.fields.get_value("List")
                if parent is None or parent.recordName != list_record_name:
                    continue
                if not record.deleted and not record.fields.get_value("Deleted"):
                    present[record.recordName] = record
        return present

    def assign(self, list_id: str, assignments: Mapping[str, str | None]) -> None:
        """Move reminders into sections; a ``None`` section removes one.

        Each reminder being filed, and its section, must belong to the list.
        Large assignments are validated before writing, then applied in
        independently atomic batches. A later failure does not roll back prior
        batches. On conflict, the batch is revalidated and merged into the
        latest asset.
        """
        if not assignments:
            return
        changes = {
            _as_raw_id(reminder, "Reminder"): (
                None if section is None else _as_raw_id(section, "ListSection")
            )
            for reminder, section in assignments.items()
        }
        batches = list(_assignment_batches(changes))
        # A single batch already validates every member before writing.
        if len(batches) > 1:
            self._validated_members(
                list_id, {name for _, filed in batches for name in filed}
            )
        for batch, filed in batches:
            self._assign_batch(list_id, batch, filed)

    def _validated_members(self, list_id: str, filed: set[str]) -> list[CKRecord]:
        """Return the requested members or fail if any are outside the list."""
        present = self._in_list(list_id, filed)
        missing = filed - present.keys()
        if missing:
            raise LookupError(
                f"Not in {_as_record_name(list_id, 'List')}: "
                f"{', '.join(sorted(missing))}"
            )
        return [present[name] for name in sorted(filed)]

    def _assign_batch(
        self, list_id: str, changes: Mapping[str, str | None], filed: set[str]
    ) -> None:
        """Read, merge, and atomically write one batch, retrying conflicts."""
        for attempt in range(1, _WRITE_ATTEMPTS + 1):
            guards = [
                _member_guard(member)
                for member in self._validated_members(list_id, filed)
            ]
            record = self._list_record(list_id)
            document = self._document(record)
            entries = [
                entry
                for entry in document["memberships"]
                if entry["memberID"] not in changes
            ]
            modified_on = time.time() - _APPLE_EPOCH_OFFSET
            entries.extend(
                {"memberID": member, "groupID": group, "modifiedOn": modified_on}
                for member, group in changes.items()
                if group is not None
            )
            document["memberships"] = entries
            try:
                self._write(record, document, guards)
                return
            except RemindersApiError as exc:
                if attempt == _WRITE_ATTEMPTS or not _is_conflict(exc):
                    raise

    def _list_record(self, list_id: str) -> CKRecord:
        record_name = _as_record_name(list_id, "List")
        response = self._get_raw().lookup([record_name], zone_id=self._zone_id)
        _assert_read_success(
            [
                record
                for record in response.records
                if getattr(record, "serverErrorCode", None) != "NOT_FOUND"
            ],
            "Look up list sections",
        )
        for record in response.records:
            if isinstance(record, CKRecord) and record.recordName == record_name:
                return record
        raise LookupError(f"List not found: {record_name}")

    def _document(self, record: CKRecord) -> dict[str, Any]:
        """Decode the membership asset, refusing anything unreadable.

        Treating a bad asset as empty would let the next write erase every
        membership in the list.
        """
        asset = record.fields.get_value(_DATA_FIELD)
        if asset is None:
            return {"minimumSupportedVersion": _SCHEMA_VERSION, "memberships": []}
        data = asset.downloadedData
        if data is None:
            if not asset.downloadURL:
                raise RemindersApiError(
                    f"Section memberships of {record.recordName} cannot be downloaded"
                )
            data = self._get_raw().download_asset_bytes(asset.downloadURL)
        try:
            document: dict[str, Any] = json.loads(data)
            entries = document["memberships"]
            if not isinstance(entries, list):
                raise TypeError("memberships is not a list")
            for entry in entries:
                if not isinstance(entry["memberID"], str):
                    raise TypeError("memberID is not a string")
                if not isinstance(entry.get("groupID"), str | None):
                    raise TypeError("groupID is not a string")
        except (ValueError, KeyError, TypeError) as exc:
            raise RemindersApiError(
                f"Section memberships of {record.recordName} are not readable"
            ) from exc
        return document

    def _write(
        self,
        record: CKRecord,
        document: dict[str, Any],
        guards: list[CKModifyOperation],
    ) -> None:
        if not record.recordChangeTag:
            raise RemindersApiError(f"List {record.recordName} has no change tag")
        data = json.dumps(document, separators=(",", ":")).encode("utf-8")
        token_map = record.fields.get_value("ResolutionTokenMap")
        modified = [_CHECKSUM_TOKEN]
        # Apple's devices do not always keep a counter for the asset itself,
        # but one that exists must move with the data.
        if _has_asset_counter(token_map):
            modified.append(_DATA_TOKEN)
        token = self._get_raw().upload_asset(
            record_type="List",
            field_name=_DATA_FIELD,
            record_name=record.recordName,
            data=data,
            zone_id=self._zone_id,
        )
        response = self._get_raw().modify(
            operations=[
                CKModifyOperation(
                    operationType="update",
                    record=CKWriteRecord.model_validate({
                        "recordName": record.recordName,
                        "recordType": "List",
                        "recordChangeTag": record.recordChangeTag,
                        "fields": {
                            _DATA_FIELD: {
                                "type": "ASSETID",
                                "value": token.model_dump(
                                    mode="json", exclude_none=True
                                ),
                            },
                            _CHECKSUM_FIELD: {
                                "type": "STRING",
                                "value": hashlib.sha512(data).hexdigest(),
                                "isEncrypted": True,
                            },
                            "ResolutionTokenMap": {
                                "type": "STRING",
                                "value": _merge_resolution_token_map(
                                    token_map, modified
                                ),
                            },
                        },
                    }),
                ),
                *guards,
            ],
            zone_id=self._zone_id,
            atomic=True,
        )
        _assert_modify_success(response, "Write section memberships")
