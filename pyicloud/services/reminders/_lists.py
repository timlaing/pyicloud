"""Private list mutations for the Reminders service."""

from __future__ import annotations

from collections.abc import Callable
import json
import logging
import re
from typing import Literal
import uuid

from pyicloud.common.cloudkit import (
    CKErrorItem,
    CKFieldOpen,
    CKModifyOperation,
    CKModifyResponse,
    CKRecord,
    CKWriteFields,
    CKWriteRecord,
    CKZoneIDReq,
)
from pyicloud.common.cloudkit.models import CKFields, CKInt64Field, CKStringField

from ._constants import _REMINDERS_ZONE_REQ
from ._mappers import RemindersRecordMapper
from ._protocol import (
    _as_record_name,
    _generate_resolution_token_map,
    _merge_resolution_token_map,
)
from ._support import (
    _assert_modify_success,
    _raise_record_errors,
    _refresh_record_change_tag,
)
from .client import CloudKitRemindersClient
from .exceptions import RemindersApiError
from .models import RemindersList

_PALETTE = {
    "red": "#FF3B30",
    "orange": "#FF9500",
    "yellow": "#FFCC00",
    "green": "#34C759",
    "lightBlue": "#5AC8FA",
    "blue": "#007AFF",
    "indigo": "#5856D6",
    "purple": "#CB30E0",
    "pink": "#FF2D55",
    "brown": "#A2845E",
    "gray": "#8E8E93",
    "rose": "#FF375F",
}
_SYMBOLIC_COLORS = {name.lower(): name for name in _PALETTE}
_HEX_COLOR = re.compile(r"#[0-9a-fA-F]{6}")
_RGB_KEYS = ("red", "green", "blue")


def _is_rgb_component(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and 0 <= value <= 1
    )


def _is_color_json(color: str) -> bool:
    try:
        value: object = json.loads(color)
    except ValueError:
        return False
    if not isinstance(value, dict):
        return False
    hex_color = value.get("daHexString")
    return (
        isinstance(hex_color, str) and _HEX_COLOR.fullmatch(hex_color) is not None
    ) or all(_is_rgb_component(value.get(key)) for key in _RGB_KEYS)


def _require_non_empty_str(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _encode_list_color(color: str) -> str:
    """Encode a symbolic or hex color, or preserve a valid color JSON string."""
    if not isinstance(color, str):
        raise ValueError("Color must be a symbolic color, #RRGGBB, or color JSON")
    value = color.strip()
    name = _SYMBOLIC_COLORS.get(value.lower())
    if name is not None:
        hex_color = _PALETTE[name]
    elif _HEX_COLOR.fullmatch(value):
        name, hex_color = "custom", value.upper()
    elif _is_color_json(value):
        return color
    else:
        raise ValueError("Color must be a symbolic color, #RRGGBB, or color JSON")

    components = {
        key: int(hex_color[index : index + 2], 16) / 255
        for key, index in zip(_RGB_KEYS, (1, 3, 5), strict=True)
    }
    return json.dumps(
        {
            **components,
            "alpha": 1,
            "colorRGBSpace": 2,
            "daHexString": hex_color,
            "daSymbolicColorName": name,
            "ckSymbolicColorName": name,
        },
        separators=(",", ":"),
    )


def _string(value: str, *, encrypted: bool = False) -> CKFieldOpen:
    return CKFieldOpen(
        CKStringField(type="STRING", value=value, isEncrypted=True)
        if encrypted
        else CKStringField(type="STRING", value=value)
    )


def _integer(value: int, *, encrypted: bool = False) -> CKFieldOpen:
    return CKFieldOpen(
        CKInt64Field.model_validate({
            "type": "INT64",
            "value": value,
            "isEncrypted": True,
        })
        if encrypted
        else CKInt64Field(type="INT64", value=value)
    )


def list_edit_fields(
    *,
    title: str | None,
    color: str | None,
    badge_emblem: str | None,
    sorting_style: str | None,
) -> CKWriteFields:
    """Build a validated field patch, before performing any network requests."""
    fields = CKWriteFields()
    if title is not None:
        fields["Name"] = _string(
            _require_non_empty_str(title, "List title"), encrypted=True
        )
    if color is not None:
        fields["Color"] = _string(_encode_list_color(color))
    if badge_emblem is not None:
        if not isinstance(badge_emblem, str):
            raise ValueError("List badge emblem must be a string")
        fields["BadgeEmblem"] = _string(badge_emblem)
    if sorting_style is not None:
        fields["SortingStyle"] = _string(
            _require_non_empty_str(sorting_style, "List sorting style")
        )
    if not fields:
        raise ValueError("At least one list field must be provided")
    return fields


def _lookup_list(
    raw: CloudKitRemindersClient, record_name: str, zone: CKZoneIDReq, action: str
) -> CKRecord:
    response = raw.lookup(record_names=[record_name], zone_id=zone)
    _raise_record_errors(
        (
            item
            for item in response.records
            if isinstance(item, CKErrorItem) and item.serverErrorCode != "NOT_FOUND"
        ),
        "Lookup reminder list",
    )
    for item in response.records:
        if (
            isinstance(item, CKRecord)
            and item.recordName == record_name
            and item.recordType == "List"
        ):
            if item.share is not None:
                raise ValueError(f"Cannot {action} a shared list")
            if item.fields.get_value("IsGroup"):
                raise ValueError("Cannot mutate a list group")
            return item
    raise LookupError(f"Reminder list not found: {record_name}")


def _merged_list_tokens(record: CKRecord, keys: list[str]) -> CKFieldOpen:
    existing: object = record.fields.get_value("ResolutionTokenMap")
    return _string(
        _merge_resolution_token_map(
            existing if isinstance(existing, str) else None, keys
        )
    )


class RemindersListAPI:
    """Create and conditionally modify list records in the private database."""

    def __init__(
        self,
        get_raw: Callable[[], CloudKitRemindersClient],
        logger: logging.Logger,
    ) -> None:
        self._get_raw = get_raw
        self._logger = logger

    def create_list(
        self,
        title: str,
        *,
        color: str | None,
        badge_emblem: str | None,
        sorting_style: str,
    ) -> RemindersList:
        """Create a parentless List without mutating the Account record."""
        if not isinstance(title, str):
            raise ValueError("List title must be a non-empty string")
        if not isinstance(sorting_style, str):
            raise ValueError("List sorting style must be a non-empty string")
        fields = list_edit_fields(
            title=title,
            color=color,
            badge_emblem=badge_emblem,
            sorting_style=sorting_style,
        )
        tokens = [
            "name",
            "sortingStyle",
            "minimumSupportedVersion",
            "reminderIDs",
            "shouldAutoCategorizeItems",
            "shouldCategorizeGroceryItems",
        ]
        if color is None:
            fields["Color"] = _string(_encode_list_color("blue"))
        else:
            tokens.append("color")
        if badge_emblem is not None:
            tokens.append("badgeEmblem")
        fields.update({
            "Deleted": _integer(0),
            "IsGroup": _integer(0),
            "IsLinkedToAccount": _integer(1),
            "Imported": _integer(0),
            "ReminderIDs": _string("[]"),
            "ShouldAutoCategorizeItems": _integer(0, encrypted=True),
            "ShouldCategorizeGroceryItems": _integer(0, encrypted=True),
            "ResolutionTokenMap": _string(_generate_resolution_token_map(tokens)),
        })
        record_name = f"List/{str(uuid.uuid4()).upper()}"
        created = RemindersRecordMapper(self._get_raw, self._logger).record_to_list(
            CKRecord(recordName=record_name, recordType="List", fields=CKFields(fields))
        )
        response = self._submit(
            "create",
            _REMINDERS_ZONE_REQ,
            CKWriteRecord(recordName=record_name, recordType="List", fields=fields),
        )
        _refresh_record_change_tag(response, created, record_name)
        return created

    def update_list(
        self, target: RemindersList, fields: CKWriteFields
    ) -> RemindersList:
        """Patch metadata on the latest version of a private list."""
        zone, current = self._current_list(target, "update")
        if current.fields.get_value("Deleted"):
            raise ValueError("Cannot update a deleted list")
        updated = RemindersRecordMapper(
            self._get_raw,
            self._logger,
            zone_name=target.zone_name,
            zone_owner=target.zone_owner,
        ).record_to_list(
            current.model_copy(
                update={"fields": CKFields({**current.fields, **fields})}
            )
        )
        fields["ResolutionTokenMap"] = _merged_list_tokens(
            current, [key[0].lower() + key[1:] for key in fields]
        )
        response = self._conditional_update(zone, current, fields)
        _refresh_record_change_tag(response, updated, current.recordName)
        return updated

    def delete_list(self, target: RemindersList) -> None:
        """Soft-delete and unlink a private list without rewriting Account ordering."""
        zone, current = self._current_list(target, "delete")
        if current.fields.get_value("Deleted"):
            return
        self._conditional_update(
            zone,
            current,
            CKWriteFields({
                "Deleted": _integer(1),
                "IsLinkedToAccount": _integer(0),
                "ResolutionTokenMap": _merged_list_tokens(current, ["parentAccount"]),
            }),
        )

    def _current_list(
        self, target: RemindersList, action: str
    ) -> tuple[CKZoneIDReq, CKRecord]:
        if target.scope == "shared":
            raise ValueError(f"Cannot {action} a shared list")
        if target.is_group:
            raise ValueError("Cannot mutate a list group")
        zone = CKZoneIDReq(
            zoneName=target.zone_name,
            ownerRecordName=target.zone_owner,
            zoneType="REGULAR_CUSTOM_ZONE",
        )
        return zone, _lookup_list(
            self._get_raw(), _as_record_name(target.id, "List"), zone, action
        )

    def _conditional_update(
        self, zone: CKZoneIDReq, current: CKRecord, fields: CKWriteFields
    ) -> CKModifyResponse:
        if not current.recordChangeTag:
            raise RemindersApiError(f"List {current.recordName} has no recordChangeTag")
        return self._submit(
            "update",
            zone,
            CKWriteRecord(
                recordName=current.recordName,
                recordType="List",
                recordChangeTag=current.recordChangeTag,
                fields=fields,
            ),
        )

    def _submit(
        self,
        operation: Literal["create", "update"],
        zone: CKZoneIDReq,
        record: CKWriteRecord,
    ) -> CKModifyResponse:
        response = self._get_raw().modify(
            operations=[CKModifyOperation(operationType=operation, record=record)],
            zone_id=zone,
        )
        _assert_modify_success(response, f"{operation.capitalize()} reminder list")
        return response
