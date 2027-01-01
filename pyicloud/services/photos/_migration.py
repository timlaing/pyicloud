"""Read-only handling for explicitly identified migrated primary zones."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from pyicloud.common.cloudkit import CKZoneIDReq, CKZoneListResponse

from .constants import PRIMARY_ZONE
from .exceptions import PhotosServiceException

if TYPE_CHECKING:
    from .service import PhotosService

MIGRATED_SCOPE = "migrated-private"
MIGRATED_ZONE = "PrimarySync1"
MIGRATED_KEY = f"migrated:{MIGRATED_ZONE}"
READ_ONLY_MESSAGE = (
    "Migrated Photos libraries support listing and standalone downloads only."
)


def is_migrated_zone(name: object) -> bool:
    """Reserve nonconventional primary names, including unknown versions."""
    return (
        isinstance(name, str)
        and name.startswith(PRIMARY_ZONE["zoneName"])
        and name != PRIMARY_ZONE["zoneName"]
    )


def require_writable_zone(name: object) -> None:
    """Never dispatch a mutation or cursor operation for a migrated zone."""
    if is_migrated_zone(name):
        raise PhotosServiceException(READ_ONLY_MESSAGE)


def require_syncable_key(key: str) -> None:
    """Reject explicit migration keys before creating any sync state."""
    if key.startswith("migrated:") or is_migrated_zone(key.removeprefix("shared:")):
        raise PhotosServiceException(READ_ONLY_MESSAGE)


def is_migrated_library(library: Any) -> bool:
    """Preserve the read-only classification even if public metadata changes."""
    if (
        getattr(library, "_migration_read_only", False) is True
        or getattr(library, "scope", None) == MIGRATED_SCOPE
    ):
        return True
    zone = getattr(library, "zone_id", None)
    return isinstance(zone, dict) and is_migrated_zone(zone.get("zoneName"))


def require_writable_library(library: Any) -> None:
    """Reject migrated library handles even when an asset omits its zone."""
    if is_migrated_library(library):
        raise PhotosServiceException(READ_ONLY_MESSAGE)


def replacement_zone(inventory: CKZoneListResponse) -> CKZoneIDReq | None:
    """Accept only a unique, live, owned, known private replacement."""
    candidates = [
        zone.zoneID
        for zone in inventory.zones
        if not zone.deleted
        and zone.zoneID.zoneName.startswith(PRIMARY_ZONE["zoneName"])
    ]
    if len(candidates) != 1:
        return None
    zone = candidates[0]
    owner = zone.ownerRecordName
    if (
        zone.zoneName != MIGRATED_ZONE
        or not owner
        or owner != owner.strip()
        or zone.zoneType not in (None, "REGULAR_CUSTOM_ZONE")
    ):
        return None
    return CKZoneIDReq(**zone.model_dump(exclude_none=True))


def account_guard(service: PhotosService) -> Callable[[], None] | None:
    """Bind the initial authenticated account, private route and session."""
    account = service.params.get("dsid")
    endpoint = service.service_endpoint
    session = service.session
    client = service.private_client
    expected_endpoint = (
        f"{service.service_root}/database/1/com.apple.photos.cloud/production/private"
    )
    if (
        isinstance(account, bool)
        or not isinstance(account, (str, int))
        or not str(account).strip()
        or str(account) != str(account).strip()
        or not client.matches_route(endpoint, account, session)
        or endpoint != expected_endpoint
    ):
        return None

    def check() -> None:
        if (
            type(service.params.get("dsid")) is not type(account)
            or service.params.get("dsid") != account
            or service.session is not session
            or service.service_endpoint != endpoint
            or service.private_client is not client
        ):
            raise PhotosServiceException("Migrated Photos account or route changed.")

    return check
