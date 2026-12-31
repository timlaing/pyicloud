"""Resolve Photos zone identities without guessing a CloudKit owner."""

from typing import Any

from .constants import PRIMARY_ZONE


def bound_zone(library: Any) -> dict[str, str]:
    """Bind the primary request to the account-specific discovery result."""
    zone: dict[str, str] = dict(library.zone_id)
    if (
        zone.get("zoneName") == PRIMARY_ZONE["zoneName"]
        and getattr(library, "scope", "private") == "private"
    ):
        observed = getattr(library.service, "private_primary_zone", None)
        if isinstance(observed, dict):
            if observed.get("zoneName") != zone["zoneName"] or any(
                key in observed and observed[key] != value
                for key, value in zone.items()
            ):
                return {}
            zone.update(observed)
    return zone


def zone_cursor(expected: dict[str, str], rows: list[dict[str, Any]]) -> str | None:
    """Accept exactly one live match, even if a duplicate lacks a token."""
    name = expected.get("zoneName")
    owner = expected.get("ownerRecordName")
    matches = [
        row
        for row in rows
        if not row.get("deleted")
        and name
        and row.get("zoneID", {}).get("zoneName") == name
        and (owner is None or row["zoneID"].get("ownerRecordName") == owner)
    ]
    if len(matches) != 1:
        return None
    zone = matches[0]["zoneID"]
    if (
        expected.get("zoneType")
        and zone.get("zoneType", expected["zoneType"]) != expected["zoneType"]
    ):
        return None
    token = matches[0].get("syncToken")
    return token if isinstance(token, str) and token else None
