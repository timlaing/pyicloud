"""Cross-check deletion evidence without trusting an absent listing or bare ID."""

from __future__ import annotations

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
        identity is None or identity.model_dump(exclude_none=True) == zone
        for identity in (record.zoneID, getattr(reference, "zoneID", None))
    )


def _inventory(library: Any, kind: SmartAlbumEnum) -> dict[str, CKRecord]:
    album = library.albums[kind.value]
    expected = len(album)
    records = {photo.id: photo.asset_record for photo in album.photos}
    if len(records) != expected or len(album) != expected:
        raise PhotosServiceException("Incomplete cleanup album.")
    return records


def _changes(
    client: Any,
    route: dict[str, Any],
    zone: dict[str, Any],
    missing: set[str],
    active: set[str],
) -> dict[str, CKRecord]:
    request = CKZoneChangesZoneReq(
        zoneID=CKZoneID(**route),
        desiredKeys=_FIELDS,
        desiredRecordTypes=["CPLAsset"],
        reverse=True,
    )
    found: dict[str, CKRecord] = {}
    seen: set[str] = set()
    tokens: set[str] = set()
    for page in client.iter_changes(zone_req=request):
        if (
            page.zoneID.model_dump(exclude_none=True) not in (route, zone)
            or not page.syncToken
            or page.syncToken in tokens
        ):
            raise PhotosServiceException("Invalid Photos cleanup change page.")
        tokens.add(page.syncToken)
        for record in page.records:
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
            if name in seen:
                found.pop(name, None)
                if not _deleted(record) and not _master(record):
                    raise PhotosServiceException("Missing duplicate master reference.")
                active.add(_master(record))
                continue
            seen.add(name)
            if not _deleted(record):
                if not _master(record):
                    raise PhotosServiceException("Incomplete Photos master reference.")
                active.add(_master(record))
            elif name in missing:
                found[name] = record
        if not page.moreComing:
            return found
    raise PhotosServiceException("Incomplete Photos change feed.")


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
    if private:
        hidden = _inventory(library, SmartAlbumEnum.HIDDEN)
        active.update(_master(r) for r in hidden.values())
        if "" in active:
            return {}
        missing = missing - hidden.keys()
        deleted = _inventory(library, SmartAlbumEnum.RECENTLY_DELETED)
        missing = missing & deleted.keys()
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
    verified = {}
    for name, record in changes.items():
        master = _master(record)
        if not master or master in active or record.fields.get_value("isHidden") == 1:
            continue
        if private and not _same_revision(deleted[name], record, zone):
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
