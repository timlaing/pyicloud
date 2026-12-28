"""Moving reminders between lists of one zone."""

# pylint: disable=protected-access

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock

import pytest

from pyicloud.common.cloudkit import (
    CKErrorItem,
    CKLookupResponse,
    CKModifyResponse,
    CKQueryResponse,
    CKRecord,
)
from pyicloud.services.reminders import RemindersService
from pyicloud.services.reminders._protocol import _encode_urgent_presentation_alarms
from pyicloud.services.reminders._writes import RemindersWriteAPI
from pyicloud.services.reminders.exceptions import (
    RemindersApiError,
    RemindersMoveIncompleteError,
)
from pyicloud.services.reminders.models import Reminder, RemindersList

SOURCE = "List/SOURCE"
TARGET = "List/TARGET"
SHARED_ROUTE: dict[str, Any] = {
    "scope": "shared",
    "zone_name": "Shared",
    "zone_owner": "OWNER",
}
PRIOR_TOKENS: dict[str, Any] = {
    "dueDate": {"counter": 4, "modificationTime": 1.0, "replicaID": "DEV"},
    "titleDocument": {"counter": 2, "modificationTime": 2.0, "replicaID": "DEV"},
    "list": {"counter": 3, "modificationTime": 3.0, "replicaID": "DEV"},
    "lastModifiedDate": {"counter": 9, "modificationTime": 4.0, "replicaID": "DEV"},
}


def _record(record_type: str, name: str, fields: dict[str, Any], **extra: Any) -> Any:
    return CKRecord.model_validate({
        "recordName": name,
        "recordType": record_type,
        "fields": fields,
        **extra,
    })


def _ref(name: str) -> dict[str, Any]:
    return {"type": "REFERENCE", "value": {"recordName": name, "action": "VALIDATE"}}


def _list_record(
    name: str, sorting: str = "manual", order: list[str] | None = None, **fields: Any
) -> Any:
    values: dict[str, Any] = {"SortingStyle": {"type": "STRING", "value": sorting}}
    if order is not None:
        values["ReminderIDs"] = {"type": "STRING", "value": json.dumps(order)}
    values.update(fields)
    return _record("List", name, values, recordChangeTag=f"{name}-tag")


def _reminder_record(
    name: str,
    tokens: dict[str, Any] | None = None,
    *,
    list_id: str | None = SOURCE,
    parent: str | None = None,
    **fields: Any,
) -> Any:
    values: dict[str, Any] = {}
    if list_id is not None:
        values["List"] = _ref(list_id)
    if parent is not None:
        values["ParentReminder"] = _ref(parent)
    if tokens is not None:
        values["ResolutionTokenMap"] = {
            "type": "STRING",
            "value": json.dumps({"map": tokens}),
        }
    values.update(fields)
    return _record("Reminder", name, values, recordChangeTag=f"{name}-old")


def _fake_raw(*records: Any) -> MagicMock:
    """A database answering lookups from ``records`` and accepting writes."""
    raw = MagicMock()
    by_name = {record.recordName: record for record in records}
    raw.lookup.side_effect = lambda *, record_names, zone_id: CKLookupResponse(
        records=[by_name[name] for name in record_names if name in by_name]
    )
    raw.query.return_value = CKQueryResponse(records=[])
    raw.modify.side_effect = lambda *, operations, zone_id, atomic: CKModifyResponse(
        records=[
            _record(
                op.record.recordType,
                op.record.recordName,
                {},
                recordChangeTag=f"{op.record.recordName}-new",
            )
            for op in operations
        ]
    )
    return raw


def _service(*records: Any) -> tuple[RemindersService, MagicMock]:
    svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
    raw = _fake_raw(*records)
    svc._raw = raw
    return svc, raw


def _reminder(name: str = "Reminder/R", **extra: Any) -> Reminder:
    return Reminder(
        id=name,
        list_id=SOURCE,
        title=name,
        record_change_tag=f"{name}-old",
        **extra,
    )


def _target(**extra: Any) -> RemindersList:
    return RemindersList(id=TARGET, title="Target", **extra)


def _ops(raw: MagicMock, call: int = -1) -> dict[str, Any]:
    return {
        op.record.recordName: op
        for op in raw.modify.call_args_list[call].kwargs["operations"]
    }


def _tokens(op: Any) -> dict[str, Any]:
    tokens: dict[str, dict[str, Any]] = json.loads(
        op.record.fields["ResolutionTokenMap"].value
    )
    return tokens["map"]


def _list_queries(
    raw: MagicMock, *pages: list[Any], later: list[Any] | None = None
) -> None:
    """Answer the initial ``reminderList`` query with ``pages``.

    Subsequent source-list reads (the post-move reconciliation) return
    ``later``, defaulting to an empty list. Other queries find nothing.
    """
    queue = list(pages)
    follow_up = list(later or [])

    def query(**kwargs: Any) -> CKQueryResponse:
        if kwargs["query"].recordType != "reminderList":
            return CKQueryResponse(records=[])
        if len(queue) > 1:
            return CKQueryResponse(records=queue.pop(0))
        if queue:
            return CKQueryResponse(records=queue.pop(0))
        return CKQueryResponse(records=follow_up)

    raw.query.side_effect = query


def _queried_lists(raw: MagicMock) -> list[str]:
    """Return the list IDs read with ``reminderList`` queries, in order."""
    return [
        str(call.kwargs["query"].filterBy[0].fieldValue.value.recordName)
        for call in raw.query.call_args_list
        if call.kwargs["query"].recordType == "reminderList"
    ]


def test_plain_move_points_list_and_parent_at_target() -> None:
    """A move updates the List reference and CloudKit parent atomically."""
    svc, raw = _service(
        _reminder_record("Reminder/R", PRIOR_TOKENS),
        _list_record(SOURCE, "dueDate"),
        _list_record(TARGET, "title"),
    )
    reminder = _reminder()

    assert not svc.move(reminder, _target())

    assert raw.modify.call_count == 1
    kwargs = raw.modify.call_args.kwargs
    assert kwargs["atomic"] is False
    (op,) = kwargs["operations"]
    assert op.operationType == "update"
    assert op.record.recordName == "Reminder/R"
    assert op.record.recordChangeTag == "Reminder/R-old"
    assert op.record.parent.recordName == TARGET
    assert op.record.fields["List"].type_tag == "REFERENCE"
    assert op.record.fields["List"].value.recordName == TARGET
    assert op.record.fields["List"].value.action == "VALIDATE"
    assert set(op.record.fields) == {"List", "ResolutionTokenMap", "LastModifiedDate"}
    assert reminder.list_id == TARGET
    assert reminder.record_change_tag == "Reminder/R-new"
    assert reminder.modified is not None
    assert _queried_lists(raw) == [SOURCE, SOURCE]


def test_move_merges_resolution_token_map() -> None:
    """Only the list and lastModifiedDate tokens move on; others are kept."""
    svc, raw = _service(
        _reminder_record("Reminder/R", PRIOR_TOKENS),
        _list_record(SOURCE, "title"),
        _list_record(TARGET, "title"),
    )

    svc.move(_reminder(), TARGET)

    tokens = _tokens(_ops(raw)["Reminder/R"])
    assert tokens["dueDate"] == PRIOR_TOKENS["dueDate"]
    assert tokens["titleDocument"] == PRIOR_TOKENS["titleDocument"]
    assert tokens["list"]["counter"] == 4
    assert tokens["lastModifiedDate"]["counter"] == 10


def test_move_updates_manual_source_and_target_order() -> None:
    """Manual lists drop the moved reminders and append the parent atomically."""
    svc, raw = _service(
        _reminder_record("Reminder/R", PRIOR_TOKENS),
        _reminder_record("Reminder/C", parent="Reminder/R"),
        _list_record(SOURCE, order=["A", "R", "C", "B"]),
        _list_record(TARGET, order=["X"]),
    )
    _list_queries(raw, [_reminder_record("Reminder/C", parent="Reminder/R")], [])

    moved = svc.move(_reminder(), _target())

    assert [child.id for child in moved] == ["Reminder/C"]
    kwargs = raw.modify.call_args.kwargs
    assert kwargs["atomic"] is True
    ops = _ops(raw)
    assert list(ops) == ["Reminder/R", "Reminder/C", SOURCE, TARGET]
    source_op, target_op = ops[SOURCE], ops[TARGET]
    assert source_op.record.recordChangeTag == f"{SOURCE}-tag"
    assert json.loads(source_op.record.fields["ReminderIDs"].value) == ["A", "B"]
    assert json.loads(target_op.record.fields["ReminderIDs"].value) == ["X", "R"]
    assert "reminderIDs" in _tokens(target_op)


def test_move_carries_subtasks_in_the_same_request() -> None:
    """Child reminders follow their parent; their own parent link is kept."""
    svc, raw = _service(
        _reminder_record("Reminder/R"),
        _reminder_record("Reminder/C1", {"titleDocument": {"counter": 5}}),
        _list_record(SOURCE, "title"),
        _list_record(TARGET, "title"),
    )
    _list_queries(
        raw,
        [
            _reminder_record("Reminder/C1", parent="Reminder/R"),
            _reminder_record("Reminder/C2", parent="Reminder/R"),
            _reminder_record("Reminder/O", parent="Reminder/OTHER"),
            _reminder_record(
                "Reminder/D",
                parent="Reminder/R",
                Deleted={"type": "INT64", "value": 1},
            ),
        ],
    )
    reminder = _reminder()

    moved = svc.move(reminder, _target())

    assert [child.id for child in moved] == ["Reminder/C1", "Reminder/C2"]
    assert raw.modify.call_count == 1
    assert raw.modify.call_args.kwargs["atomic"] is True
    ops = _ops(raw)
    assert list(ops) == ["Reminder/R", "Reminder/C1", "Reminder/C2"]
    for name in ("Reminder/C1", "Reminder/C2"):
        assert ops[name].record.fields["List"].value.recordName == TARGET
        assert ops[name].record.parent.recordName == TARGET
        assert ops[name].record.recordChangeTag == f"{name}-old"
        assert "ParentReminder" not in ops[name].record.fields
    assert _tokens(ops["Reminder/C1"])["titleDocument"] == {"counter": 5}
    assert set(_tokens(ops["Reminder/C2"])) == {"list", "lastModifiedDate"}
    for child in moved:
        assert child.list_id == TARGET
        assert child.record_change_tag == f"{child.id}-new"
    assert reminder.list_id == TARGET


def test_move_carries_every_descendant() -> None:
    """Grandchildren move too, each written after its own parent."""
    svc, raw = _service(
        _reminder_record("Reminder/R"),
        _list_record(SOURCE, order=["R", "C", "G", "GG", "B"]),
        _list_record(TARGET, order=[]),
    )
    _list_queries(
        raw,
        [
            _reminder_record("Reminder/GG", parent="G"),
            _reminder_record("Reminder/G", parent="Reminder/C"),
            _reminder_record("Reminder/C", parent="Reminder/R"),
            _reminder_record("Reminder/B"),
        ],
    )

    moved = svc.move(_reminder(), _target())

    assert [child.id for child in moved] == ["Reminder/C", "Reminder/G", "Reminder/GG"]
    assert raw.modify.call_count == 1
    ops = _ops(raw)
    assert list(ops) == [
        "Reminder/R",
        "Reminder/C",
        "Reminder/G",
        "Reminder/GG",
        SOURCE,
        TARGET,
    ]
    assert json.loads(ops[SOURCE].record.fields["ReminderIDs"].value) == ["B"]
    assert json.loads(ops[TARGET].record.fields["ReminderIDs"].value) == ["R"]


def test_move_returns_subtasks_with_their_urgent_state() -> None:
    """Moved subtasks come back as a normal read returns them, assets included."""
    svc, raw = _service(
        _reminder_record("Reminder/R"),
        _list_record(SOURCE, "title"),
        _list_record(TARGET, "title"),
    )
    _list_queries(
        raw,
        [
            _reminder_record(
                "Reminder/C",
                parent="Reminder/R",
                UrgentPresentationAlarmsAsData={
                    "type": "ASSETID",
                    "value": {"downloadURL": "https://example.com/urgent"},
                },
                UrgentPresentationAlarmsChecksum={"type": "STRING", "value": "abc"},
            )
        ],
    )
    raw.download_asset_bytes.return_value = _encode_urgent_presentation_alarms(
        enabled=True, person_id="PERSON", modified_on=1.0
    )

    (child,) = svc.move(_reminder(), _target())

    raw.download_asset_bytes.assert_called_once_with("https://example.com/urgent")
    assert child.urgent is not None
    assert child.urgent.enabled is True
    assert child.urgent.person_id == "PERSON"
    assert child.urgent.checksum == "abc"


def test_move_refuses_a_live_subtask_under_a_deleted_one() -> None:
    """With R -> B -> C and B deleted, C would be split off, so nothing moves."""
    svc, raw = _service(
        _reminder_record("Reminder/R"),
        _list_record(SOURCE, "title"),
        _list_record(TARGET, "title"),
    )
    _list_queries(
        raw,
        [
            _reminder_record("Reminder/C", parent="Reminder/B"),
            _reminder_record(
                "Reminder/B",
                parent="Reminder/R",
                Deleted={"type": "INT64", "value": 1},
            ),
        ],
    )
    reminder = _reminder()

    target = _target()
    with pytest.raises(
        ValueError, match="Reminder/C is under the deleted subtask Reminder/B"
    ):
        svc.move(reminder, target)

    raw.modify.assert_not_called()
    assert reminder.list_id == SOURCE


def test_move_skips_a_deleted_subtask_with_only_deleted_children() -> None:
    """Deleted subtasks, and deleted ones under them, are not moved or refused."""
    svc, raw = _service(
        _reminder_record("Reminder/R"),
        _list_record(SOURCE, "title"),
        _list_record(TARGET, "title"),
    )
    deleted: dict[str, Any] = {"Deleted": {"type": "INT64", "value": 1}}
    _list_queries(
        raw,
        [
            _reminder_record("Reminder/B", parent="Reminder/R", **deleted),
            _reminder_record("Reminder/BB", parent="Reminder/B", **deleted),
            _reminder_record("Reminder/C", parent="Reminder/R"),
        ],
    )

    moved = svc.move(_reminder(), _target())

    assert [child.id for child in moved] == ["Reminder/C"]
    assert list(_ops(raw)) == ["Reminder/R", "Reminder/C"]


def test_move_stops_at_a_parent_cycle() -> None:
    """A read that shows the reminder under its own subtask does not loop."""
    svc, raw = _service(
        _reminder_record("Reminder/R"),
        _list_record(SOURCE, "title"),
        _list_record(TARGET, "title"),
    )
    _list_queries(
        raw,
        [
            _reminder_record("Reminder/R", parent="Reminder/C"),
            _reminder_record("Reminder/C", parent="Reminder/R"),
        ],
    )

    moved = svc.move(_reminder(), _target())

    assert [child.id for child in moved] == ["Reminder/C"]
    assert list(_ops(raw)) == ["Reminder/R", "Reminder/C"]


def test_move_uses_the_persisted_list() -> None:
    """A stale local list_id does not decide the source or the no-op check."""
    svc, raw = _service(
        _reminder_record("Reminder/R", list_id="List/ACTUAL"),
        _list_record("List/ACTUAL", order=["R", "A"]),
        _list_record(SOURCE, order=["R", "S"]),
        _list_record(TARGET, "title"),
    )
    reminder = _reminder()
    reminder.list_id = TARGET

    svc.move(reminder, _target())

    assert _queried_lists(raw) == ["List/ACTUAL", "List/ACTUAL"]
    ops = _ops(raw)
    assert list(ops) == ["Reminder/R", "List/ACTUAL"]
    assert json.loads(ops["List/ACTUAL"].record.fields["ReminderIDs"].value) == ["A"]
    assert reminder.list_id == TARGET


def test_move_to_persisted_list_does_nothing() -> None:
    """A reminder the server already has in the target list is left alone."""
    svc, raw = _service(
        _reminder_record("Reminder/R", list_id=TARGET),
        _list_record(TARGET, "title"),
    )
    reminder = _reminder()

    assert not svc.move(reminder, _target())

    assert not _queried_lists(raw)
    raw.modify.assert_not_called()
    assert reminder.list_id == SOURCE
    assert reminder.record_change_tag == "Reminder/R-old"


@pytest.mark.parametrize(
    "target",
    [
        _target(**SHARED_ROUTE),
        _target(zone_name="Other"),
        _target(zone_owner="OWNER"),
    ],
)
def test_move_rejects_another_zone(target: RemindersList) -> None:
    """CloudKit cannot move a record across zones or databases."""
    svc, raw = _service()

    reminder = _reminder()
    with pytest.raises(ValueError, match="another zone"):
        svc.move(reminder, target)

    raw.lookup.assert_not_called()
    assert not _queried_lists(raw)
    raw.modify.assert_not_called()


def test_move_rejects_shared_reminder_to_private_list() -> None:
    """A shared reminder cannot move into the private database either."""
    svc, _ = _service()
    svc._shared_raw = MagicMock()
    shared = _reminder(**SHARED_ROUTE)

    target = _target()
    with pytest.raises(ValueError, match="another zone"):
        svc.move(shared, target)

    svc._shared_raw.modify.assert_not_called()


def test_move_rejects_subtasks() -> None:
    """A subtask moves with its parent, not on its own."""
    svc, raw = _service()

    reminder = _reminder(parent_reminder_id="PARENT")
    target = _target()
    with pytest.raises(ValueError, match="Reminder/PARENT instead"):
        svc.move(reminder, target)

    raw.modify.assert_not_called()


def test_move_rejects_a_persisted_subtask() -> None:
    """A reminder the server has as a subtask is refused, whatever the model says."""
    svc, raw = _service(
        _reminder_record("Reminder/R", parent="Reminder/PARENT"),
        _list_record(TARGET, "title"),
    )
    reminder = _reminder()

    target = _target()
    with pytest.raises(ValueError, match="Reminder/PARENT instead"):
        svc.move(reminder, target)

    assert not _queried_lists(raw)
    raw.modify.assert_not_called()
    assert reminder.list_id == SOURCE


@pytest.mark.parametrize(
    ("records", "error", "match"),
    [
        ([], LookupError, "Reminder not found: Reminder/R"),
        (
            [_reminder_record("Reminder/R", list_id=None)],
            ValueError,
            "current list is unknown",
        ),
    ],
)
def test_move_rejects_unusable_reminder(
    records: list[Any], error: type[Exception], match: str
) -> None:
    """A reminder the server lacks, or has in no list, cannot be moved."""
    svc, raw = _service(*records, _list_record(TARGET, "title"))

    reminder = _reminder()
    target = _target()
    with pytest.raises(error, match=match):
        svc.move(reminder, target)

    raw.modify.assert_not_called()


@pytest.mark.parametrize(
    ("target_record", "error", "match"),
    [
        (None, LookupError, f"Reminder list not found: {TARGET}"),
        (
            _record("Reminder", TARGET, {}),
            LookupError,
            f"Reminder list not found: {TARGET}",
        ),
        (
            _list_record(TARGET, IsGroup={"type": "INT64", "value": 1}),
            ValueError,
            "it is a list group",
        ),
        (
            _list_record(TARGET, Deleted={"type": "INT64", "value": 1}),
            ValueError,
            "it is a deleted list",
        ),
    ],
)
def test_move_rejects_unusable_target(
    target_record: Any, error: type[Exception], match: str
) -> None:
    """A missing, group, or deleted target list is refused before writing."""
    records = [_reminder_record("Reminder/R"), _list_record(SOURCE)]
    if target_record is not None:
        records.append(target_record)
    svc, raw = _service(*records)

    reminder = _reminder()
    target = _target()
    with pytest.raises(error, match=match):
        svc.move(reminder, target)

    assert not _queried_lists(raw)
    raw.modify.assert_not_called()


def test_move_without_server_copies_writes_fresh_tokens() -> None:
    """A source list the server no longer has and an empty token map are fine."""
    svc, raw = _service(_reminder_record("Reminder/R"), _list_record(TARGET, "title"))

    svc.move(_reminder(), _target())

    (op,) = raw.modify.call_args.kwargs["operations"]
    assert set(_tokens(op)) == {"list", "lastModifiedDate"}


def test_move_leaves_manual_orders_that_already_match() -> None:
    """No order write when the source lacks the reminder and target has it."""
    svc, raw = _service(
        _reminder_record("Reminder/R"),
        _list_record(SOURCE, order=["A"]),
        _list_record(TARGET, order=["R"]),
    )

    svc.move(_reminder(), _target())

    assert list(_ops(raw)) == ["Reminder/R"]


def test_move_reports_lookup_and_modify_errors() -> None:
    """Record errors abort the move and leave the local model unchanged."""
    svc, raw = _service(_list_record(TARGET, "title"))
    raw.lookup.side_effect = None
    raw.lookup.return_value = CKLookupResponse(
        records=[
            CKErrorItem(
                recordName="Reminder/R", serverErrorCode="ACCESS_DENIED", reason="no"
            )
        ]
    )
    reminder = _reminder()
    target = _target()
    with pytest.raises(RemindersApiError, match="ACCESS_DENIED"):
        svc.move(reminder, target)
    raw.modify.assert_not_called()

    svc, raw = _service(_reminder_record("Reminder/R"), _list_record(TARGET, "title"))
    raw.modify.side_effect = None
    raw.modify.return_value = CKModifyResponse(
        records=[
            CKErrorItem(
                recordName="Reminder/R", serverErrorCode="CONFLICT", reason="stale"
            )
        ]
    )
    target = _target()
    with pytest.raises(RemindersApiError, match="CONFLICT"):
        svc.move(reminder, target)
    assert raw.modify.call_count == 1
    assert reminder.list_id == SOURCE
    assert reminder.record_change_tag == "Reminder/R-old"


def test_write_api_rejects_foreign_subtasks() -> None:
    """Subtasks passed to the write API must descend from a moved reminder."""
    svc, raw = _service()
    writes: RemindersWriteAPI = svc._writes
    stranger = _reminder("Reminder/S", parent_reminder_id="Reminder/OTHER")
    orphan = _reminder("Reminder/O")
    # A grandchild listed before its own parent is refused too.
    early = _reminder("Reminder/G", parent_reminder_id="Reminder/C")

    for children in ([stranger], [orphan], [early, _reminder("Reminder/C")]):
        reminder = _reminder()
        target = _target()
        with pytest.raises(ValueError, match="not a subtask of a reminder moved"):
            writes.move(reminder, target, SOURCE, children)

    raw.lookup.assert_not_called()
    raw.modify.assert_not_called()


def test_write_api_rechecks_the_reminder_before_writing() -> None:
    """The writer refuses a reminder that left its source list or got a parent."""
    reminder = _reminder()
    for record, match in (
        (_reminder_record("Reminder/R", list_id="List/OTHER"), "is in List/OTHER"),
        (_reminder_record("Reminder/R", parent="Reminder/P"), "Reminder/P instead"),
    ):
        svc, raw = _service(record, _list_record(TARGET, "title"))
        target = _target()
        with pytest.raises(ValueError, match=match):
            svc._writes.move(reminder, target, SOURCE)
        raw.modify.assert_not_called()

    svc, raw = _service()
    svc._writes.move(reminder, _target(), TARGET)
    raw.lookup.assert_not_called()


def test_shared_move_stays_in_the_shared_zone() -> None:
    """Moves between two lists of one shared zone use the shared database."""
    svc, raw = _service()
    shared_raw = _fake_raw(
        _reminder_record("Reminder/R"),
        _list_record(SOURCE, "title"),
        _list_record(TARGET, "title"),
    )
    svc._shared_raw = shared_raw
    reminder = _reminder(**SHARED_ROUTE)

    svc.move(reminder, _target(**SHARED_ROUTE))

    zone_id = shared_raw.modify.call_args.kwargs["zone_id"]
    assert (zone_id.zoneName, zone_id.ownerRecordName) == ("Shared", "OWNER")
    assert shared_raw.query.call_args.kwargs["zone_id"].ownerRecordName == "OWNER"
    assert reminder.list_id == TARGET
    raw.lookup.assert_not_called()
    raw.modify.assert_not_called()


def test_unscoped_reminder_in_cached_shared_list_keeps_its_route() -> None:
    """A reminder without zone fields follows its list's cached route and keeps it.

    After the move, the reminder carries the shared route itself, so a later
    update no longer depends on the cached routes for its new list ID.
    """
    svc, raw = _service()
    shared_raw = _fake_raw(
        _reminder_record("Reminder/R"),
        _list_record(SOURCE, "title"),
        _list_record(TARGET, "title"),
    )
    svc._shared_raw = shared_raw
    source = RemindersList(id=SOURCE, title="Source", **SHARED_ROUTE)
    svc._list_zones[(SOURCE, "shared", "Shared", "OWNER")] = source
    reminder = _reminder()

    svc.move(reminder, _target(**SHARED_ROUTE))

    assert shared_raw.query.call_args.kwargs["zone_id"].ownerRecordName == "OWNER"
    assert shared_raw.modify.call_count == 1
    raw.query.assert_not_called()
    raw.modify.assert_not_called()
    assert (reminder.scope, reminder.zone_name, reminder.zone_owner) == (
        "shared",
        "Shared",
        "OWNER",
    )
    # TARGET is cached under two routes now; the moved model is unambiguous.
    svc._list_zones[(TARGET, "private", "Reminders", None)] = RemindersList(
        id=TARGET, title="Private target"
    )
    reads, writes = svc._apis_for(reminder)
    assert writes.route == ("shared", "Shared", "OWNER")
    assert reads is not svc._reads


def test_move_reconciles_a_subtask_created_during_the_move() -> None:
    """A child created after the source scan follows in a second atomic write."""
    child = _reminder_record("Reminder/C", parent="Reminder/R")
    late = _reminder_record("Reminder/LATE", parent="Reminder/C")
    before = {
        "Reminder/R": _reminder_record("Reminder/R", PRIOR_TOKENS),
        "Reminder/C": child,
        "Reminder/LATE": late,
        SOURCE: _list_record(SOURCE, order=["R", "C", "LATE"]),
        TARGET: _list_record(TARGET, order=[]),
    }
    after = dict(before)
    after["Reminder/R"] = _reminder_record("Reminder/R", PRIOR_TOKENS, list_id=TARGET)
    after["Reminder/C"] = _reminder_record(
        "Reminder/C", PRIOR_TOKENS, list_id=TARGET, parent="Reminder/R"
    )
    after[SOURCE] = _list_record(SOURCE, order=["LATE"])
    svc, raw = _service()
    raw.lookup.side_effect = lambda *, record_names, zone_id: CKLookupResponse(
        records=[
            current[name]
            for current in (after if raw.modify.call_count else before,)
            for name in record_names
            if name in current
        ]
    )
    _list_queries(raw, [child], later=[late])
    reminder = _reminder()

    moved = svc.move(reminder, _target())

    assert [item.id for item in moved] == ["Reminder/C", "Reminder/LATE"]
    assert raw.modify.call_count == 2
    assert set(_ops(raw, 0)) == {"Reminder/R", "Reminder/C", SOURCE, TARGET}
    second_ops = _ops(raw, 1)
    late_op = second_ops["Reminder/LATE"]
    assert late_op.record.parent.recordName == TARGET
    assert late_op.record.fields["List"].value.recordName == TARGET
    assert json.loads(_ops(raw, 1)[SOURCE].record.fields["ReminderIDs"].value) == []
    assert moved[1].list_id == TARGET
    assert moved[1].record_change_tag == "Reminder/LATE-new"


def test_move_reports_an_incomplete_reconciliation_and_recovers() -> None:
    """A follow-up read failure exposes a resumable partial move."""
    child = _reminder_record("Reminder/C", parent="Reminder/R")
    late = _reminder_record("Reminder/LATE", parent="Reminder/R")
    before = {
        "Reminder/R": _reminder_record("Reminder/R", PRIOR_TOKENS),
        "Reminder/C": child,
        "Reminder/LATE": late,
        SOURCE: _list_record(SOURCE, "title"),
        TARGET: _list_record(TARGET, "title"),
    }
    after = dict(before)
    after["Reminder/R"] = _reminder_record("Reminder/R", PRIOR_TOKENS, list_id=TARGET)
    svc, raw = _service()
    raw.lookup.side_effect = lambda *, record_names, zone_id: CKLookupResponse(
        records=[
            current[name]
            for current in (after if raw.modify.call_count else before,)
            for name in record_names
            if name in current
        ]
    )
    queries = 0

    def query(**kwargs: Any) -> CKQueryResponse:
        nonlocal queries
        if kwargs["query"].recordType != "reminderList":
            return CKQueryResponse(records=[])
        queries += 1
        if queries == 1:
            return CKQueryResponse(records=[child])
        if queries == 2:
            raise RemindersApiError("READ_FAILED")
        return CKQueryResponse(records=[late])

    raw.query.side_effect = query
    reminder = _reminder()
    target = _target()

    with pytest.raises(RemindersMoveIncompleteError) as raised:
        svc.move(reminder, target)

    err = raised.value
    assert err.source_list_id == SOURCE
    assert err.target_list_id == TARGET
    assert [item.id for item in err.moved_subtasks] == ["Reminder/C"]
    assert isinstance(err.__cause__, RemindersApiError)
    assert reminder.list_id == TARGET

    recovered = svc.reconcile_move(
        reminder,
        err.source_list_id,
        err.target_list_id,
        err.moved_subtasks,
    )

    assert [item.id for item in recovered] == ["Reminder/LATE"]
    assert raw.modify.call_count == 2
    second_ops = _ops(raw)
    assert second_ops["Reminder/R"].record.recordChangeTag == "Reminder/R-old"
    assert not second_ops["Reminder/R"].record.fields
    assert second_ops["Reminder/LATE"].record.fields["List"].value.recordName == TARGET
    assert recovered[0].list_id == TARGET


def test_reconcile_move_rejects_a_late_subtask_with_a_source_parent() -> None:
    """A late child whose moved parent is still in source is not moved."""
    late = _reminder_record("Reminder/LATE", parent="Reminder/C")
    svc, raw = _service(
        _reminder_record("Reminder/C", parent="Reminder/R"),
        late,
        _list_record(SOURCE, "title"),
        _list_record(TARGET, "title"),
    )
    _list_queries(raw, [late])
    reminder = _reminder()
    reminder.list_id = TARGET
    parent = _reminder("Reminder/C")
    target = _target()

    with pytest.raises(ValueError, match="its parent is in List/SOURCE"):
        svc.reconcile_move(reminder, SOURCE, target, [parent])

    raw.modify.assert_not_called()


def test_reconcile_move_rejects_a_deleted_target_list() -> None:
    """A target soft-deleted before recovery cannot receive late subtasks."""
    late = _reminder_record("Reminder/LATE", parent="Reminder/R")
    svc, raw = _service(
        _reminder_record("Reminder/R", list_id=TARGET),
        late,
        _list_record(SOURCE, "title"),
        _list_record(TARGET, "title", Deleted={"type": "INT64", "value": 1}),
    )
    _list_queries(raw, [late])
    reminder = _reminder()
    reminder.list_id = TARGET
    target = _target()

    with pytest.raises(ValueError, match="it is a deleted list"):
        svc.reconcile_move(reminder, SOURCE, target)

    raw.modify.assert_not_called()


def test_reconcile_move_uses_the_reminder_route_for_string_ids() -> None:
    """Recovery interprets string IDs in the moved reminder's own zone."""
    svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
    shared_raw = _fake_raw(
        _reminder_record("Reminder/R", list_id=TARGET),
        _list_record(SOURCE, "title"),
        _list_record(TARGET, "title"),
    )
    svc._shared_raw = shared_raw
    private_raw = MagicMock()
    svc._raw = private_raw
    # An ambiguous cached private route must not redirect reconciliation.
    svc._list_zones[(SOURCE, "private", "Reminders", None)] = RemindersList(
        id=SOURCE, title="Private decoy"
    )
    svc._list_zones[(TARGET, "private", "Reminders", None)] = RemindersList(
        id=TARGET, title="Private decoy"
    )
    reminder = _reminder(**SHARED_ROUTE)
    reminder.list_id = TARGET

    assert not svc.reconcile_move(reminder, SOURCE, TARGET)

    assert shared_raw.query.call_args.kwargs["zone_id"].ownerRecordName == "OWNER"
    private_raw.query.assert_not_called()
    private_raw.modify.assert_not_called()

    bad_target = _target()
    with pytest.raises(ValueError, match="another zone"):
        svc.reconcile_move(reminder, SOURCE, bad_target)


def test_reconcile_move_rejects_re_parented_moved_parent() -> None:
    """A late grandchild is refused if its moved parent was re-parented elsewhere."""
    late = _reminder_record("Reminder/LATE", parent="Reminder/C")
    svc, raw = _service(
        _reminder_record("Reminder/R", list_id=TARGET),
        _reminder_record("Reminder/C", list_id=TARGET, parent="Reminder/OTHER"),
        late,
        _list_record(SOURCE, "title"),
        _list_record(TARGET, "title"),
    )
    _list_queries(raw, [late])
    reminder = _reminder()
    reminder.list_id = TARGET
    moved_child = _reminder("Reminder/C", parent_reminder_id="Reminder/R")
    moved_child.list_id = TARGET

    target = _target()
    with pytest.raises(ValueError, match="re-parented to Reminder/OTHER"):
        svc.reconcile_move(reminder, SOURCE, target, [moved_child])

    raw.modify.assert_not_called()


def test_reconcile_move_rejects_moved_or_re_parented_root() -> None:
    """A late grandchild is refused if the root left target or became a subtask."""
    late = _reminder_record("Reminder/LATE", parent="Reminder/C")
    for root_record, match in (
        (_reminder_record("Reminder/R", list_id="List/THIRD"), "is in List/THIRD"),
        (
            _reminder_record("Reminder/R", list_id=TARGET, parent="Reminder/OTHER"),
            "Reminder/OTHER instead",
        ),
    ):
        svc, raw = _service(
            root_record,
            _reminder_record("Reminder/C", list_id=TARGET, parent="Reminder/R"),
            late,
            _list_record(SOURCE, "title"),
            _list_record(TARGET, "title"),
        )
        _list_queries(raw, [late])
        reminder = _reminder()
        reminder.list_id = TARGET
        moved_child = _reminder("Reminder/C", parent_reminder_id="Reminder/R")
        moved_child.list_id = TARGET

        target = _target()
        with pytest.raises(ValueError, match=match):
            svc.reconcile_move(reminder, SOURCE, target, [moved_child])

        raw.modify.assert_not_called()


def test_reconcile_move_rejects_deleted_external_parent() -> None:
    """A late subtask is refused if its parent in the target list was deleted."""
    late = _reminder_record("Reminder/LATE", parent="Reminder/R")
    svc, raw = _service(
        _reminder_record(
            "Reminder/R", list_id=TARGET, Deleted={"type": "INT64", "value": 1}
        ),
        late,
        _list_record(SOURCE, "title"),
        _list_record(TARGET, "title"),
    )
    _list_queries(raw, [late])
    reminder = _reminder()
    reminder.list_id = TARGET

    target = _target()
    with pytest.raises(ValueError, match="under deleted reminder Reminder/R"):
        svc.reconcile_move(reminder, SOURCE, target)

    raw.modify.assert_not_called()


def test_reconcile_move_refreshes_guarded_parent_change_tags() -> None:
    """Guarded external parents take the new change tag returned by modify."""
    late = _reminder_record("Reminder/LATE", parent="Reminder/C")
    svc, raw = _service(
        _reminder_record("Reminder/R", list_id=TARGET),
        _reminder_record("Reminder/C", list_id=TARGET, parent="Reminder/R"),
        late,
        _list_record(SOURCE, "title"),
        _list_record(TARGET, "title"),
    )
    _list_queries(raw, [late])
    reminder = _reminder()
    reminder.list_id = TARGET
    moved_child = _reminder("Reminder/C", parent_reminder_id="Reminder/R")
    moved_child.list_id = TARGET

    svc.reconcile_move(reminder, SOURCE, _target(), [moved_child])

    assert reminder.record_change_tag == "Reminder/R-new"
    assert moved_child.record_change_tag == "Reminder/C-new"


def test_reconcile_move_guards_every_moved_ancestor() -> None:
    """All moved ancestors are revision-guarded in the follow-up atomic write."""
    late = _reminder_record("Reminder/LATE", parent="Reminder/B")
    svc, raw = _service(
        _reminder_record("Reminder/R", list_id=TARGET),
        _reminder_record("Reminder/A", list_id=TARGET, parent="Reminder/R"),
        _reminder_record("Reminder/B", list_id=TARGET, parent="Reminder/A"),
        late,
        _list_record(SOURCE, "title"),
        _list_record(TARGET, "title"),
    )
    _list_queries(raw, [late])
    reminder = _reminder()
    reminder.list_id = TARGET
    moved_a = _reminder("Reminder/A", parent_reminder_id="Reminder/R")
    moved_b = _reminder("Reminder/B", parent_reminder_id="Reminder/A")
    moved_a.list_id = TARGET
    moved_b.list_id = TARGET

    recovered = svc.reconcile_move(reminder, SOURCE, _target(), [moved_a, moved_b])

    assert [item.id for item in recovered] == ["Reminder/LATE"]
    ops = _ops(raw)
    assert set(ops) == {"Reminder/R", "Reminder/A", "Reminder/B", "Reminder/LATE"}
    for name in ("Reminder/R", "Reminder/A", "Reminder/B"):
        assert not ops[name].record.fields


def test_reconcile_move_rejects_a_deleted_intermediate_ancestor() -> None:
    """A late descendant cannot be moved under a deleted moved ancestor."""
    late = _reminder_record("Reminder/LATE", parent="Reminder/B")
    svc, raw = _service(
        _reminder_record("Reminder/R", list_id=TARGET),
        _reminder_record(
            "Reminder/A",
            list_id=TARGET,
            parent="Reminder/R",
            Deleted={"type": "INT64", "value": 1},
        ),
        _reminder_record("Reminder/B", list_id=TARGET, parent="Reminder/A"),
        late,
        _list_record(SOURCE, "title"),
        _list_record(TARGET, "title"),
    )
    _list_queries(raw, [late])
    reminder = _reminder()
    reminder.list_id = TARGET
    moved_a = _reminder("Reminder/A", parent_reminder_id="Reminder/R")
    moved_b = _reminder("Reminder/B", parent_reminder_id="Reminder/A")
    moved_a.list_id = TARGET
    moved_b.list_id = TARGET

    target = _target()
    with pytest.raises(ValueError, match="under deleted reminder Reminder/A"):
        svc.reconcile_move(reminder, SOURCE, target, [moved_a, moved_b])

    raw.modify.assert_not_called()


def test_reconcile_move_rejects_unguarded_server_ancestry() -> None:
    """Server ancestry outside the guarded chain is not accepted as a parent."""
    late = _reminder_record("Reminder/LATE", parent="Reminder/B")
    svc, raw = _service(
        _reminder_record("Reminder/R", list_id=TARGET),
        _reminder_record(
            "Reminder/A",
            list_id=TARGET,
            parent="Reminder/R",
            Deleted={"type": "INT64", "value": 1},
        ),
        _reminder_record("Reminder/B", list_id=TARGET, parent="Reminder/A"),
        late,
        _list_record(SOURCE, "title"),
        _list_record(TARGET, "title"),
    )
    _list_queries(raw, [late])
    reminder = _reminder()
    reminder.list_id = TARGET
    # The saved models still treat A and B as siblings under R.
    moved_a = _reminder("Reminder/A", parent_reminder_id="Reminder/R")
    moved_b = _reminder("Reminder/B", parent_reminder_id="Reminder/R")
    moved_a.list_id = TARGET
    moved_b.list_id = TARGET

    target = _target()
    with pytest.raises(ValueError, match="re-parented to Reminder/A"):
        svc.reconcile_move(reminder, SOURCE, target, [moved_a, moved_b])

    raw.modify.assert_not_called()


def test_source_scan_downloads_assets_only_for_selected_descendants() -> None:
    """Unrelated Urgent assets are not downloaded while scanning the source."""

    def urgent_record(name: str, parent: str | None) -> Any:
        return _reminder_record(
            name,
            parent=parent,
            UrgentPresentationAlarmsAsData={
                "type": "ASSETID",
                "value": {"downloadURL": f"https://example.com/{name}"},
            },
            UrgentPresentationAlarmsChecksum={"type": "STRING", "value": "abc"},
        )

    svc, raw = _service(
        _reminder_record("Reminder/R"),
        _list_record(SOURCE, "title"),
        _list_record(TARGET, "title"),
    )
    _list_queries(
        raw,
        [
            urgent_record("Reminder/C", "Reminder/R"),
            urgent_record("Reminder/U", "Reminder/OTHER"),
        ],
    )
    raw.download_asset_bytes.return_value = _encode_urgent_presentation_alarms(
        enabled=True, person_id="PERSON", modified_on=1.0
    )

    (child,) = svc.move(_reminder(), _target())

    raw.download_asset_bytes.assert_called_once_with("https://example.com/Reminder/C")
    assert child.urgent is not None
    assert child.urgent.enabled is True
