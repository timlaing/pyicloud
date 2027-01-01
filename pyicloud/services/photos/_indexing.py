"""Bounded Photos readiness reads and non-authoritative library previews."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import time

from pyicloud.common.cloudkit import CKErrorItem, CKRecord, CKZoneIDReq
from pyicloud.exceptions import PyiCloudConnectionException

from .client import PhotosCloudKitClient
from .constants import PRIMARY_ZONE, DirectionEnum, ListTypeEnum
from .exceptions import PhotosApiError, PhotosServiceException, PhotosZoneNotFoundError
from .mappers import _master_asset_groups, decode_encrypted_text, record_field_value
from .queries import check_indexing_state_query, list_query

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PhotoLibraryPreview:
    """One partial page of (asset ID, filename) pairs without mutation handles."""

    zone_name: str
    indexing_state: str
    items: tuple[tuple[str, str], ...]


def _read_state(
    client: PhotosCloudKitClient, zone: CKZoneIDReq
) -> tuple[str | None, str | None]:
    response = client.query(
        query=check_indexing_state_query(), zone_id=zone, results_limit=1
    )
    records = response.records
    if len(records) != 1:
        return None, None
    record = records[0]
    if isinstance(record, CKErrorItem) and record.serverErrorCode == "ATOMIC_ERROR":
        return "ATOMIC_ERROR", None
    if not isinstance(record, CKRecord):
        return None, None
    state = record_field_value(record, "state")
    return (str(state) if state is not None else None), response.syncToken


def indexing_status(
    client: PhotosCloudKitClient, zone: CKZoneIDReq
) -> tuple[str | None, str | None]:
    """Retry only transient reads. Leave prolonged indexing to a later call."""
    for delay in (0.1, 0.3):
        try:
            state, token = _read_state(client, zone)
        except PhotosApiError as exc:
            if exc.status not in {502, 503, 504}:
                raise
        else:
            if state not in {None, "RUNNING", "NOT_FINISHED", "ATOMIC_ERROR"}:
                return state, token
        time.sleep(delay)
    return _read_state(client, zone)


def _replacement(client: PhotosCloudKitClient) -> CKZoneIDReq:
    candidates = [
        zone.zoneID
        for zone in client.zones_list().zones
        if not zone.deleted and zone.zoneID.zoneName.startswith("PrimarySync")
    ]
    if (
        len(candidates) != 1
        or candidates[0].zoneName != "PrimarySync1"
        or candidates[0].zoneType not in {None, "REGULAR_CUSTOM_ZONE"}
    ):
        raise PhotosServiceException("No unambiguous migrated private Photos library.")
    return CKZoneIDReq(**candidates[0].model_dump(exclude_none=True))


def _primary_status(client: PhotosCloudKitClient) -> tuple[CKZoneIDReq, str | None]:
    zone = CKZoneIDReq(**PRIMARY_ZONE)
    try:
        state, _ = indexing_status(client, zone)
    except PhotosZoneNotFoundError as exc:
        if exc.zone_name != zone.zoneName:
            raise
        zone = _replacement(client)
        state, _ = indexing_status(client, zone)
    return zone, state


def _shared_route(
    private: PhotosCloudKitClient, shared: PhotosCloudKitClient, key: str
) -> tuple[PhotosCloudKitClient, CKZoneIDReq]:
    if not key.startswith("shared:SharedSync-"):
        raise PhotosServiceException(
            "Expected root or a shared:SharedSync- library key."
        )
    failure: PhotosApiError | PyiCloudConnectionException | None = None
    for client in (private, shared):
        try:
            inventory = client.zones_list()
        except (PyiCloudConnectionException, PhotosApiError) as exc:
            # Authorization, rate limits and definitive client errors are not
            # evidence that a different database is safe to try.
            if isinstance(exc, PhotosApiError) and exc.status not in {
                None,
                500,
                502,
                503,
                504,
            }:
                raise
            LOGGER.debug("Photos preview zone inventory unavailable", exc_info=True)
            failure = exc
            continue
        matches = [
            zone.zoneID
            for zone in inventory.zones
            if not zone.deleted and f"shared:{zone.zoneID.zoneName}" == key
        ]
        if len(matches) > 1:
            raise PhotosServiceException(f"Ambiguous Photos library {key}.")
        if matches:
            return client, CKZoneIDReq(**matches[0].model_dump(exclude_none=True))
    if failure is not None:
        # A partial inventory cannot prove that the requested library is absent.
        raise failure
    raise PhotosServiceException(f"No Photos library matched {key}.")


def read_preview(
    private: PhotosCloudKitClient, shared: PhotosCloudKitClient, key: str, limit: int
) -> PhotoLibraryPreview:
    """Read one page without publishing a zone binding or cursor."""
    if not isinstance(key, str):
        raise ValueError("Preview library must be a string.")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("Preview limit must be between 1 and 100.")
    if key == "root":
        client = private
        zone, state = _primary_status(client)
    else:
        client, zone = _shared_route(private, shared, key)
        state, _ = indexing_status(client, zone)
    if state not in ("FINISHED", "RUNNING", "NOT_FINISHED"):
        raise PhotosServiceException(
            f"Cannot preview {zone.zoneName} with indexing state {state!r}."
        )
    response = client.query(
        query=list_query(
            list_type=ListTypeEnum.DEFAULT, direction=DirectionEnum.ASCENDING, offset=0
        ),
        zone_id=zone,
        results_limit=limit * 2,
    )
    if any(isinstance(record, CKErrorItem) for record in response.records):
        raise PhotosServiceException("Photos preview returned record errors.")
    assets, masters = _master_asset_groups(
        record for record in response.records if isinstance(record, CKRecord)
    )
    items = tuple(
        (
            asset.recordName,
            decode_encrypted_text(master, "filenameEnc") or asset.recordName,
        )
        for master in masters
        for asset in assets.get(master.recordName, ())
    )
    return PhotoLibraryPreview(zone.zoneName, state, items[:limit])
