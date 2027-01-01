"""Cross-check deletion evidence without trusting an absent listing or bare ID."""

from __future__ import annotations

from collections.abc import Iterator
import hashlib
import json
from typing import Any

from pyicloud.common.cloudkit import (
    CKRecord,
    CKTombstoneRecord,
    CKZoneChangesZoneReq,
    CKZoneID,
    CKZoneIDReq,
)

from ._zone_identity import bound_zone
from .constants import SmartAlbumEnum
from .exceptions import PhotosServiceException
from .state import PhotoSyncState, SQLitePhotoSyncState

_FIELDS = ["masterRef", "isHidden", "isDeleted", "isExpunged"]


def generation(
    state: PhotoSyncState, replacement: dict[str, str] | None = None
) -> dict[str, str]:
    """Read or atomically replace the last complete cleanup observation."""
    if not isinstance(state, SQLitePhotoSyncState):
        return {}
    row = state.conn.execute(
        "SELECT value FROM sync_meta WHERE key='cleanup_evidence'"
    ).fetchone()
    if replacement is not None:
        with state.conn:
            state.conn.execute(
                "INSERT OR REPLACE INTO sync_meta(key,value) "
                "VALUES('cleanup_evidence',?)",
                (json.dumps(replacement),),
            )
    data = json.loads(row[0]) if row else {}
    return data if isinstance(data, dict) else {}


def _master(record: CKRecord) -> str:
    return getattr(record.fields.get_value("masterRef"), "recordName", None) or ""


def _deleted(record: CKRecord) -> bool:
    return any(record.fields.get_value(key) == 1 for key in ("isDeleted", "isExpunged"))


def _zone_matches(record: CKRecord, zone: dict[str, Any]) -> bool:
    reference = record.fields.get_value("masterRef")
    return all(
        identity is not None and identity.model_dump(exclude_none=True) == zone
        for identity in (record.zoneID, getattr(reference, "zoneID", None))
    )


def _inventory(library: Any, kind: SmartAlbumEnum) -> dict[str, CKRecord]:
    album = library.albums[kind.value]
    expected = len(album)
    records = {photo.id: photo.asset_record for photo in album.photos}
    if len(records) != expected or len(album) != expected:
        raise PhotosServiceException("Incomplete cleanup album.")
    return records


def _change_records(
    client: Any, route: dict[str, Any], zone: dict[str, Any]
) -> Iterator[CKRecord | CKTombstoneRecord]:
    """Yield records while verifying the feed, raising if it is incomplete."""
    request = CKZoneChangesZoneReq(
        zoneID=CKZoneID(**route),
        desiredKeys=_FIELDS,
        desiredRecordTypes=["CPLAsset"],
        reverse=True,
    )
    tokens: set[str] = set()
    for page in client.iter_changes(zone_req=request):
        if (
            page.zoneID.model_dump(exclude_none=True) not in (route, zone)
            or not page.syncToken
            or page.syncToken in tokens
        ):
            raise PhotosServiceException("Invalid Photos cleanup change page.")
        tokens.add(page.syncToken)
        yield from page.records
        if not page.moreComing:
            return
    raise PhotosServiceException("Incomplete Photos change feed.")


def _changes(
    client: Any,
    route: dict[str, Any],
    zone: dict[str, Any],
    missing: set[str],
    active: set[str],
) -> dict[str, CKRecord]:
    found: dict[str, CKRecord] = {}
    seen: set[str] = set()
    for record in _change_records(client, route, zone):
        if isinstance(record, CKTombstoneRecord):
            found.pop(record.recordName, None)
            seen.add(record.recordName)
            continue
        if (
            not isinstance(record, CKRecord)
            or record.recordType != "CPLAsset"
            or not _zone_matches(record, zone)
        ):
            raise PhotosServiceException("Unexpected Photos cleanup record.")
        name = record.recordName
        deleted = _deleted(record)
        master = _master(record)
        if not deleted and not master:
            raise PhotosServiceException("Incomplete Photos master reference.")
        if name in seen:
            found.pop(name, None)
            active.add(master)
        elif not deleted:
            active.add(master)
        elif name in missing:
            found[name] = record
        seen.add(name)
    return found


def _same_revision(record: Any, source: CKRecord, zone: dict[str, Any]) -> bool:
    return bool(
        isinstance(record, CKRecord)
        and record.recordType == "CPLAsset"
        and record.recordName == source.recordName
        and source.recordChangeTag
        and record.recordChangeTag == source.recordChangeTag
        and _master(record) == _master(source)
        and _deleted(record)
        and all(
            record.fields.get_value(key) == source.fields.get_value(key)
            for key in ("isDeleted", "isExpunged")
        )
        and record.fields.get_value("isHidden") != 1
        and _zone_matches(record, zone)
    )


def _private_candidates(
    library: Any, missing: set[str], active: set[str]
) -> dict[str, CKRecord]:
    """Require the deleted inventory and exclude any hidden master."""
    hidden = _inventory(library, SmartAlbumEnum.HIDDEN)
    active.update(_master(record) for record in hidden.values())
    if "" in active:
        return {}
    deleted = _inventory(library, SmartAlbumEnum.RECENTLY_DELETED)
    return {
        name: record
        for name, record in deleted.items()
        if name in missing and name not in hidden
    }


def _verified_removals(
    library: Any,
    client: Any,
    route: dict[str, Any],
    zone: dict[str, Any],
    changes: dict[str, CKRecord],
    active: set[str],
    deleted: dict[str, CKRecord] | None,
) -> dict[str, str]:
    verified = {}
    for name, record in changes.items():
        master = _master(record)
        if not master or master in active or record.fields.get_value("isHidden") == 1:
            continue
        if deleted is not None and not _same_revision(deleted[name], record, zone):
            continue
        records = client.lookup(
            record_names=[name], zone_id=CKZoneIDReq(**route), desired_keys=_FIELDS
        ).records
        if len(records) == 1 and _same_revision(records[0], record, zone):
            identity = [
                getattr(library, "database_scope", None),
                zone,
                library.scope,
                name,
                master,
                record.recordChangeTag,
            ]
            verified[name] = hashlib.sha256(
                json.dumps(identity, sort_keys=True).encode()
            ).hexdigest()
    return verified


def removal_evidence(
    library: Any, missing: set[str], active: set[str]
) -> dict[str, str]:
    """Require a zone-bound revision and a separate, matching current lookup."""
    client = getattr(library, "_client", None)
    if (
        not missing
        or client is None
        or library.scope not in ("private", "shared-library")
        or "" in active
    ):
        return {}
    private = library.scope == "private"
    deleted = _private_candidates(library, missing, active) if private else None
    if deleted is not None:
        missing = set(deleted)
    if not missing:
        return {}
    route = dict(library.zone_id)
    zone = bound_zone(library)
    if (
        not zone
        or (private or getattr(library, "database_scope", None) == "shared")
        and not zone.get("ownerRecordName")
    ):
        return {}
    changes = _changes(client, route, zone, missing, active)
    return _verified_removals(library, client, route, zone, changes, active, deleted)
