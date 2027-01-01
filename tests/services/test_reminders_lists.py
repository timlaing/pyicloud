"""Offline tests for private CloudKit list writes."""

# pylint: disable=protected-access

from __future__ import annotations

from collections.abc import Callable, Generator, Iterable
import json
import re
from typing import cast
from unittest.mock import MagicMock, patch

import pytest

from pyicloud.common.cloudkit import (
    CKErrorItem,
    CKLookupResponse,
    CKModifyOperation,
    CKModifyResponse,
    CKQueryResponse,
    CKRecord,
)
from pyicloud.services.reminders import RemindersService
from pyicloud.services.reminders._constants import _REMINDERS_ZONE_REQ
from pyicloud.services.reminders._reads import ListDiscoveryState
from pyicloud.services.reminders.client import CloudKitRemindersClient
from pyicloud.services.reminders.exceptions import RemindersApiError
from pyicloud.services.reminders.models import RemindersList

LIST_ID = "List/foo"
CACHE_KEY = (LIST_ID, "private", "Reminders", None)
PRIOR_TOKENS = {
    key: {"counter": index, "modificationTime": 1.0, "replicaID": "foo"}
    for index, key in enumerate(
        (
            "name",
            "color",
            "badgeEmblem",
            "sortingStyle",
            "reminderIDs",
            "parentAccount",
        ),
        2,
    )
}
CallableListWrite = Callable[[str | RemindersList], RemindersList | None]
BASE_TOKENS = {
    "name",
    "sortingStyle",
    "minimumSupportedVersion",
    "reminderIDs",
    "shouldAutoCategorizeItems",
    "shouldCategorizeGroceryItems",
}


def _wire_field(
    value: str | int, *, encrypted: bool = False
) -> dict[str, str | int | bool]:
    result: dict[str, str | int | bool] = {
        "type": "STRING" if isinstance(value, str) else "INT64",
        "value": value,
    }
    if encrypted:
        result["isEncrypted"] = True
    return result


def _record(
    *,
    name: str = LIST_ID,
    record_type: str = "List",
    tag: str | None = "foo-old",
    is_group: bool = False,
    deleted: bool = False,
    share: dict[str, object] | None = None,
    token_map: str | int = json.dumps({"map": PRIOR_TOKENS, "meta": "foo"}),
) -> CKRecord:
    payload: dict[str, object] = {
        "recordName": name,
        "recordType": record_type,
        "recordChangeTag": tag,
        "fields": {
            "Name": _wire_field("foo", encrypted=True),
            "Color": _wire_field('{"daHexString":"#007AFF"}'),
            "BadgeEmblem": _wire_field("foo"),
            "SortingStyle": _wire_field("manual"),
            "ReminderIDs": _wire_field('["Reminder/foo"]'),
            "IsGroup": _wire_field(int(is_group)),
            "Deleted": _wire_field(int(deleted)),
            "ResolutionTokenMap": _wire_field(token_map),
        },
    }
    if share is not None:
        payload["share"] = share
    return CKRecord.model_validate(payload)


def _ack(*, operations: list[CKModifyOperation], zone_id: object) -> CKModifyResponse:
    assert zone_id is not None
    return CKModifyResponse(
        records=[_record(name=op.record.recordName, tag="foo-new") for op in operations]
    )


def _service(*records: CKRecord | CKErrorItem) -> tuple[RemindersService, MagicMock]:
    service = RemindersService("https://example.invalid", MagicMock(), {})
    raw = MagicMock(spec=CloudKitRemindersClient)
    raw.lookup.return_value = CKLookupResponse(records=list(records))
    raw.modify.side_effect = _ack
    raw.query.return_value = CKQueryResponse(records=[])
    service._raw = raw
    return service, raw


def _operation(raw: MagicMock) -> CKModifyOperation:
    raw.modify.assert_called_once()
    operations: list[CKModifyOperation] = raw.modify.call_args.kwargs["operations"]
    assert len(operations) == 1
    return operations[0]


def _tokens(operation: CKModifyOperation) -> dict[str, object]:
    data: dict[str, object] = json.loads(
        operation.record.fields["ResolutionTokenMap"].value
    )
    return data


def _patch_tokens(operation: CKModifyOperation, changed: str) -> None:
    data = _tokens(operation)
    assert data["meta"] == "foo"
    tokens = data["map"]
    assert isinstance(tokens, dict)
    assert tokens.keys() == PRIOR_TOKENS.keys()
    for name, previous in PRIOR_TOKENS.items():
        if name == changed:
            counter = previous["counter"]
            assert isinstance(counter, int)
            assert tokens[name]["counter"] == counter + 1
        else:
            assert tokens[name] == previous


def test_create_default() -> None:
    """A single parentless List suffices; no Account write or lookup occurs."""
    service, raw = _service()
    created = service.create_list(" foo ")
    operation = _operation(raw)
    fields = operation.record.model_dump(exclude_none=True)["fields"]
    assert operation.operationType == "create"
    assert operation.record.recordType == "List"
    assert re.fullmatch(r"List/[0-9A-F]{8}(?:-[0-9A-F]{4}){3}-[0-9A-F]{12}", created.id)
    assert operation.record.recordName == created.id
    assert "parent" not in operation.record.model_dump(exclude_none=True)
    assert "recordChangeTag" not in operation.record.model_dump(exclude_none=True)
    assert raw.modify.call_args.kwargs["zone_id"] == _REMINDERS_ZONE_REQ
    raw.lookup.assert_not_called()
    tokens = _tokens(operation)["map"]
    assert isinstance(tokens, dict)
    assert tokens.keys() == BASE_TOKENS
    assert all(token["counter"] == 1 for token in tokens.values())
    assert fields.pop("ResolutionTokenMap")["type"] == "STRING"
    assert created.color is not None
    assert json.loads(created.color)["daHexString"] == "#007AFF"
    assert fields == {
        "Name": _wire_field(" foo ", encrypted=True),
        "Color": _wire_field(created.color),
        "SortingStyle": _wire_field("manual"),
        "Deleted": _wire_field(0),
        "IsGroup": _wire_field(0),
        "IsLinkedToAccount": _wire_field(1),
        "Imported": _wire_field(0),
        "ReminderIDs": _wire_field("[]"),
        "ShouldAutoCategorizeItems": _wire_field(0, encrypted=True),
        "ShouldCategorizeGroceryItems": _wire_field(0, encrypted=True),
    }
    assert created.title == " foo "
    assert created.sorting_style == "manual"
    assert created.badge_emblem is None
    assert created.count == 0
    assert created.record_change_tag == "foo-new"
    assert service._list_zones[(created.id, "private", "Reminders", None)] == created


@pytest.mark.parametrize(
    ("color", "name", "hex_color"),
    [
        ("PuRpLe", "purple", "#CB30E0"),
        ("LIGHTBLUE", "lightBlue", "#5AC8FA"),
        ("#aa00ff", "custom", "#AA00FF"),
    ],
)
def test_create_color(color: str, name: str, hex_color: str) -> None:
    """Apple colors carry normalized channels, hex and both symbolic names."""
    service, raw = _service()
    created = service.create_list(
        "foo", color=color, badge_emblem="foo", sorting_style="title"
    )
    operation = _operation(raw)
    assert created.color is not None
    assert json.loads(created.color) == {
        "red": int(hex_color[1:3], 16) / 255,
        "green": int(hex_color[3:5], 16) / 255,
        "blue": int(hex_color[5:7], 16) / 255,
        "alpha": 1,
        "colorRGBSpace": 2,
        "daHexString": hex_color,
        "daSymbolicColorName": name,
        "ckSymbolicColorName": name,
    }
    assert operation.record.fields["Color"].value == created.color
    assert operation.record.fields["BadgeEmblem"].value == created.badge_emblem == "foo"
    assert (
        operation.record.fields["SortingStyle"].value
        == created.sorting_style
        == "title"
    )
    tokens = _tokens(operation)["map"]
    assert isinstance(tokens, dict)
    assert tokens.keys() == BASE_TOKENS | {"color", "badgeEmblem"}


@pytest.mark.parametrize(
    "color",
    [
        ' {"daHexString": "#007AFF", "foo": "foo"} ',
        '{"red":0,"green":0.5,"blue":1}',
    ],
)
def test_create_color_json(color: str) -> None:
    """Existing color JSON round-trips byte for byte."""
    service, raw = _service()
    created = service.create_list("foo", color=color)
    assert _operation(raw).record.fields["Color"].value == created.color == color


@pytest.mark.parametrize(
    "color",
    [
        "",
        "foo",
        "#123",
        "#GG0000",
        "{}",
        "[]",
        '{"daHexString":"foo"}',
        '{"red":-0.1,"green":0,"blue":0}',
        '{"red":true,"green":0,"blue":0}',
    ],
)
def test_invalid_colors(color: str) -> None:
    """Reject unrecognized names, invalid hex and malformed color objects."""
    service, raw = _service()
    with pytest.raises(ValueError, match="Color must be"):
        service.create_list("foo", color=color)
    with pytest.raises(ValueError, match="Color must be"):
        service.update_list(LIST_ID, color=color)
    raw.lookup.assert_not_called()
    raw.modify.assert_not_called()


def test_create_requires_string_title_and_sorting_style() -> None:
    """Untyped callers cannot omit a required field by passing None."""
    service, raw = _service()
    missing = cast(str, None)
    with pytest.raises(ValueError, match="title"):
        service.create_list(missing)
    with pytest.raises(ValueError, match="sorting style"):
        service.create_list("foo", sorting_style=missing)
    raw.modify.assert_not_called()


@pytest.mark.parametrize(
    ("field", "pattern"),
    [
        ("title", "title"),
        ("color", "Color must be"),
        ("badge_emblem", "badge emblem"),
        ("sorting_style", "sorting style"),
    ],
)
def test_non_string_fields_raise_value_error(field: str, pattern: str) -> None:
    """Untyped non-string field values raise ValueError before any requests."""
    service, raw = _service()
    bad_value = cast(str, 123)
    create_kwargs: dict[str, str] = {"title": "foo", field: bad_value}
    with pytest.raises(ValueError, match=pattern):
        service.create_list(**create_kwargs)
    with pytest.raises(ValueError, match=pattern):
        service.update_list(LIST_ID, **{field: bad_value})
    raw.lookup.assert_not_called()
    raw.modify.assert_not_called()


@pytest.mark.parametrize("value", ["", " \t"])
def test_invalid_title_and_sorting_style(value: str) -> None:
    """Validate required strings before making any requests."""
    service, raw = _service()
    with pytest.raises(ValueError, match="title"):
        service.create_list(value)
    with pytest.raises(ValueError, match="sorting style"):
        service.create_list("foo", sorting_style=value)
    with pytest.raises(ValueError, match="title"):
        service.update_list(LIST_ID, title=value)
    raw.lookup.assert_not_called()
    raw.modify.assert_not_called()


@pytest.mark.parametrize(
    ("field", "wire_key", "token", "value"),
    [
        ("title", "Name", "name", "foo-renamed"),
        ("color", "Color", "color", '{"daHexString":"#CB30E0"}'),
        ("badge_emblem", "BadgeEmblem", "badgeEmblem", "foo-emblem"),
        ("sorting_style", "SortingStyle", "sortingStyle", "title"),
    ],
)
def test_update_patches_only_requested_field(
    field: str, wire_key: str, token: str, value: str
) -> None:
    """Use the current server tag and merge only the requested field's token."""
    service, raw = _service(_record())
    cached = RemindersList(id=LIST_ID, title="foo-stale", record_change_tag="foo-stale")
    service._list_zones[CACHE_KEY] = cached
    updated = service.update_list("foo", **{field: value})
    raw.lookup.assert_called_once_with(
        record_names=[LIST_ID], zone_id=_REMINDERS_ZONE_REQ
    )
    operation = _operation(raw)
    assert operation.operationType == "update"
    assert operation.record.recordType == "List"
    assert operation.record.recordChangeTag == "foo-old"
    fields = operation.record.model_dump(exclude_none=True)["fields"]
    assert fields.keys() == {wire_key, "ResolutionTokenMap"}
    assert fields[wire_key] == _wire_field(value, encrypted=field == "title")
    _patch_tokens(operation, token)
    assert getattr(updated, field) == value
    assert updated.record_change_tag == "foo-new"
    assert updated.count == 1
    assert updated.reminder_ids == ["foo"]
    assert updated.title == (value if field == "title" else "foo")
    assert cached.title == "foo-stale"
    assert service._list_zones[CACHE_KEY] is updated


def test_update_preserves_explicit_private_zone() -> None:
    """Use the caller's private zone for lookup, modify and result mapping."""
    service, raw = _service(_record(token_map=0))
    target = RemindersList(id=LIST_ID, title="foo", zone_name="foo", zone_owner="foo")
    updated = service.update_list(
        target, title="foo-renamed", badge_emblem="foo-emblem"
    )
    zone = raw.lookup.call_args.kwargs["zone_id"]
    assert (zone.zoneName, zone.ownerRecordName) == ("foo", "foo")
    operation = _operation(raw)
    assert raw.modify.call_args.kwargs["zone_id"] == zone
    assert (updated.zone_name, updated.zone_owner) == ("foo", "foo")
    tokens = _tokens(operation)["map"]
    assert isinstance(tokens, dict)
    assert tokens.keys() == {"name", "badgeEmblem"}
    assert all(token["counter"] == 1 for token in tokens.values())


def test_update_no_fields() -> None:
    """Do not look up a list for an empty patch."""
    service, raw = _service()
    with pytest.raises(ValueError, match="At least one list field"):
        service.update_list(LIST_ID)
    raw.lookup.assert_not_called()
    raw.modify.assert_not_called()


def test_modify_ack_without_change_tag_preserves_tag() -> None:
    """Omitting recordChangeTag in the ack does not clear an existing tag."""
    service, raw = _service(_record())
    raw.modify.side_effect = None
    raw.modify.return_value = CKModifyResponse(records=[])

    created = service.create_list("foo")
    assert created.record_change_tag is None

    updated = service.update_list(LIST_ID, title="foo-renamed")
    assert updated.record_change_tag == "foo-old"


@pytest.mark.parametrize("action", ["update", "delete"])
def test_refuse_shared_and_local_groups(action: str) -> None:
    """Do not send writes or lookups for known shared lists or local groups."""
    service, raw = _service()
    write = _action(service, action)
    shared_list = RemindersList(id=LIST_ID, title="foo", scope="shared")
    group_list = RemindersList(id=LIST_ID, title="foo", is_group=True)
    with pytest.raises(ValueError, match=f"Cannot {action} a shared list"):
        write(shared_list)
    with pytest.raises(ValueError, match="list group"):
        write(group_list)
    raw.lookup.assert_not_called()
    raw.modify.assert_not_called()


def _action(service: RemindersService, action: str) -> CallableListWrite:
    if action == "update":
        return lambda target: service.update_list(target, title="foo-renamed")
    return service.delete_list


@pytest.mark.parametrize("action", ["update", "delete"])
def test_reject_owner_shared_private_list(action: str) -> None:
    """Owner-shared lists in the private database carry share metadata and fail."""
    owner_shared = _record(share={"recordName": "cloudkit.share/foo"})
    target = RemindersList(id=LIST_ID, title="foo", scope="private")
    service, raw = _service(owner_shared)
    write = _action(service, action)
    with pytest.raises(ValueError, match=f"Cannot {action} a shared list"):
        write(target)
    raw.modify.assert_not_called()


@pytest.mark.parametrize("action", ["update", "delete"])
@pytest.mark.parametrize(
    ("record", "error", "message"),
    [
        (_record(is_group=True), ValueError, "list group"),
        (
            CKErrorItem(recordName=LIST_ID, serverErrorCode="NOT_FOUND"),
            LookupError,
            "not found",
        ),
        (_record(record_type="Reminder"), LookupError, "not found"),
        (_record(name="List/other"), LookupError, "not found"),
        (
            CKErrorItem(recordName=LIST_ID, serverErrorCode="ACCESS_DENIED"),
            RemindersApiError,
            "ACCESS_DENIED",
        ),
        (_record(tag=None), RemindersApiError, "no recordChangeTag"),
    ],
)
def test_reject_unsuitable_server_records(
    action: str, record: CKRecord | CKErrorItem, error: type[Exception], message: str
) -> None:
    """Check live server state, including lookup errors and missing tags."""
    service, raw = _service(record)
    write = _action(service, action)
    target = RemindersList(id=LIST_ID, title="foo")
    with pytest.raises(error, match=message):
        write(target)
    raw.lookup.assert_called_once()
    raw.modify.assert_not_called()


def test_deleted_list_cannot_be_updated_and_delete_is_idempotent() -> None:
    """Respect a server tombstone even when local metadata is stale."""
    service, raw = _service(_record(deleted=True))
    target = RemindersList(id=LIST_ID, title="foo")
    service._list_zones[CACHE_KEY] = target
    with pytest.raises(ValueError, match="deleted list"):
        service.update_list(target, title="foo-renamed")
    assert service._list_zones[CACHE_KEY] == target
    service.delete_list(target)
    assert CACHE_KEY not in service._list_zones
    raw.modify.assert_not_called()


def test_delete_soft_updates_only_the_list() -> None:
    """Unlink the list and advance only the parentAccount token."""
    service, raw = _service(_record())
    target = RemindersList(id=LIST_ID, title="foo")
    service._list_zones[CACHE_KEY] = target
    service.delete_list(LIST_ID)
    operation = _operation(raw)
    assert operation.operationType == "update"
    assert operation.record.recordName == LIST_ID
    assert operation.record.recordChangeTag == "foo-old"
    fields = operation.record.model_dump(exclude_none=True)["fields"]
    assert fields.keys() == {"Deleted", "IsLinkedToAccount", "ResolutionTokenMap"}
    assert fields["Deleted"] == _wire_field(1)
    assert fields["IsLinkedToAccount"] == _wire_field(0)
    _patch_tokens(operation, "parentAccount")
    assert CACHE_KEY not in service._list_zones
    assert not target.deleted


def test_rejected_write_does_not_update_cache() -> None:
    """Surface optimistic-write conflicts without claiming a cache update."""
    service, raw = _service(_record())
    target = RemindersList(id=LIST_ID, title="foo")
    service._list_zones[CACHE_KEY] = target
    raw.modify.side_effect = None
    raw.modify.return_value = CKModifyResponse(
        records=[
            CKErrorItem(recordName=LIST_ID, serverErrorCode="CONFLICT"),
        ]
    )
    with pytest.raises(RemindersApiError, match="CONFLICT"):
        service.update_list(target, title="foo-renamed")
    assert service._list_zones[CACHE_KEY] is target


@pytest.mark.parametrize("action", ["create", "update", "delete"])
def test_list_write_overlays_only_its_route_during_discovery(action: str) -> None:
    """Keep the write without letting an unrelated revoked route linger."""
    service, _ = _service(_record())
    target = RemindersList(id=LIST_ID, title="foo")
    private = RemindersList(id="List/foo-route", title="foo")
    shared = RemindersList(
        id=private.id, title="foo", scope="shared", zone_name="foo", zone_owner="foo"
    )

    def initial(*, state: ListDiscoveryState) -> Iterable[RemindersList]:
        yield from (private, shared, target)
        state.complete = True

    def refreshed(*, state: ListDiscoveryState) -> Iterable[RemindersList]:
        yield private.model_copy(update={"title": "foo-refreshed"})
        yield target
        state.complete = True

    with patch.object(service._reads, "lists", side_effect=initial):
        list(service.lists())
    with pytest.raises(ValueError, match="Ambiguous list ID"):
        service._list_route(private.id)
    with patch.object(service._reads, "lists", side_effect=refreshed):
        snapshot = iter(service.lists())
        assert next(snapshot).id == private.id
        result: RemindersList | None
        if action == "create":
            result = service.create_list("foo-created")
        else:
            result = _action(service, action)(target)
        assert list(snapshot) == [target]
    assert service._list_route(private.id) == ("private", "Reminders", None)
    assert (
        service._list_zones[(private.id, "private", "Reminders", None)].title
        == "foo-refreshed"
    )
    assert (
        shared.id,
        shared.scope,
        shared.zone_name,
        shared.zone_owner,
    ) not in service._list_zones
    if result is None:
        assert CACHE_KEY not in service._list_zones
    else:
        assert service._list_zones[(result.id, "private", "Reminders", None)] is result
    assert not service._list_zone_mutations


def test_list_mutations_are_pruned_after_overlapping_discoveries() -> None:
    """A newer snapshot supersedes old mutations, even with a snapshot still open."""
    service, _ = _service(_record())
    target = RemindersList(id=LIST_ID, title="foo")

    def items(*, state: ListDiscoveryState) -> Iterable[RemindersList]:
        yield target
        state.complete = True

    with patch.object(service._reads, "lists", side_effect=items):
        older = cast(Generator[RemindersList, None, None], service.lists())
        assert next(older) is target
        service.update_list(target, title="foo-renamed")
        assert CACHE_KEY in service._list_zone_mutations
        list(service.lists())
        assert not service._list_zone_mutations
        service.delete_list(target)
        assert CACHE_KEY in service._list_zone_mutations
        older.close()
    assert not service._list_zone_mutations
    assert CACHE_KEY not in service._list_zones
    service.update_list(target, title="foo-renamed")
    assert not service._list_zone_mutations
