"""List section reads and writes against a mocked CloudKit transport."""

# pylint: disable=protected-access

from collections.abc import Callable
import hashlib
import json
import logging
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from pyicloud.common.cloudkit import (
    CKErrorItem,
    CKLookupResponse,
    CKModifyOperation,
    CKModifyResponse,
    CKRecord,
    CKTombstoneRecord,
    CKZoneChangesResponse,
    CKZoneChangesZone,
    CKZoneID,
)
from pyicloud.common.cloudkit.models import CKAssetToken
from pyicloud.services.reminders import RemindersService
from pyicloud.services.reminders._sections import _has_asset_counter
from pyicloud.services.reminders._writes import RemindersWriteAPI
from pyicloud.services.reminders.exceptions import RemindersApiError
from pyicloud.services.reminders.models import RemindersList

LOGGER = logging.getLogger(__name__)
LIST = RemindersList(id="List/L1", title="Synthetic")


def section_record(name: str, list_id: str = "List/L1", **extra: int) -> CKRecord:
    """Build a synthetic ``ListSection`` record."""
    fields: dict[str, Any] = {
        "DisplayName": {"type": "STRING", "value": name},
        "CanonicalName": {"type": "STRING", "value": name},
        "List": {
            "type": "REFERENCE",
            "value": {"recordName": list_id, "action": "VALIDATE"},
        },
        "CreationDate": {"type": "TIMESTAMP", "value": extra.get("created", 1000)},
        "Deleted": {"type": "INT64", "value": extra.get("deleted", 0)},
    }
    return CKRecord.model_validate({
        "recordType": "ListSection",
        "recordName": f"ListSection/{name}",
        "fields": fields,
    })


def page(
    records: list[CKRecord | CKTombstoneRecord], more: bool = False
) -> CKZoneChangesResponse:
    """Build one change-feed page."""
    return CKZoneChangesResponse(
        zones=[
            CKZoneChangesZone(
                zoneID=CKZoneID(zoneName="Reminders", zoneType="REGULAR_CUSTOM_ZONE"),
                records=list(records),
                syncToken="token",
                moreComing=more,
            )
        ]
    )


def list_response(
    asset: bool = True, tag: str | None = "t1", *, token_map: str | None = None
) -> CKLookupResponse:
    """Build a list lookup with optional membership asset and token map."""
    fields: dict[str, object] = {}
    if asset:
        fields["MembershipsOfRemindersInSectionsAsData"] = {
            "type": "ASSETID",
            "value": {"downloadURL": "https://example.invalid/asset"},
        }
    if token_map is not None:
        fields["ResolutionTokenMap"] = {"type": "STRING", "value": token_map}
    return CKLookupResponse(
        records=[
            CKRecord.model_validate({
                "recordType": "List",
                "recordName": "List/L1",
                "recordChangeTag": tag,
                "fields": fields,
            })
        ]
    )


def member_record(
    name: str,
    list_id: str | None = "List/L1",
    deleted: int = 0,
    *,
    tag: str | None = "foo-tag",
) -> CKRecord:
    """Build the part of a reminder or section that places it in a list."""
    fields: dict[str, object] = {"Deleted": {"type": "INT64", "value": deleted}}
    if list_id is not None:
        fields["List"] = {
            "type": "REFERENCE",
            "value": {"recordName": list_id, "action": "VALIDATE"},
        }
    return CKRecord.model_validate({
        "recordType": name.split("/")[0],
        "recordName": name,
        "recordChangeTag": tag,
        "fields": fields,
    })


def answer(
    listing: CKLookupResponse, **others: CKRecord | None
) -> Callable[..., CKLookupResponse]:
    """Answer lookups by record name.

    Any reminder or section is in ``List/L1`` unless ``others`` (keyed by the
    name without its prefix) replaces it, or removes it with ``None``.
    """

    def lookup(names: list[str], **_: object) -> CKLookupResponse:
        if names == ["List/L1"]:
            return listing
        found = [others.get(name.split("/")[1], member_record(name)) for name in names]
        return CKLookupResponse(records=[r for r in found if r is not None])

    return lookup


def document(**members: str) -> bytes:
    """Encode a membership asset."""
    return json.dumps({
        "minimumSupportedVersion": 20230430,
        "memberships": [
            {"memberID": key, "groupID": value, "modifiedOn": 1.0}
            for key, value in members.items()
        ],
    }).encode()


@pytest.fixture(name="raw")
def raw_fixture() -> MagicMock:
    """An entirely mocked CloudKit transport."""
    raw = MagicMock()
    raw.lookup.side_effect = answer(list_response())
    raw.download_asset_bytes.return_value = document(R1="S1")
    raw.upload_asset.return_value = CKAssetToken(size=1)
    raw.modify.return_value = CKModifyResponse(records=[])
    return raw


@pytest.fixture(name="service")
def service_fixture(raw: MagicMock) -> RemindersService:
    """A service bound to the mocked transport."""
    service = RemindersService("https://example.invalid", MagicMock(), {})
    service._raw = raw
    writes = RemindersWriteAPI(lambda: raw, MagicMock(), LOGGER)
    service._writes = writes
    return service


def uploaded(raw: MagicMock) -> dict[str, str]:
    """Return the memberships of the last uploaded asset."""
    data = raw.upload_asset.call_args.kwargs["data"]
    return {e["memberID"]: e["groupID"] for e in json.loads(data)["memberships"]}


def test_sections_are_filtered_paged_and_ordered(
    service: RemindersService, raw: MagicMock
) -> None:
    """Only live sections of the list are returned, across pages."""
    raw.changes.side_effect = [
        page(
            [
                section_record("b", created=2000),
                section_record("other", "List/L2"),
                section_record("gone", deleted=1),
            ],
            more=True,
        ),
        page([section_record("a")]),
    ]
    assert [s.name for s in service.sections(LIST)] == ["a", "b"]


def test_sections_by_id(service: RemindersService, raw: MagicMock) -> None:
    """Known sections are looked up directly; missing ones are left out."""
    raw.lookup.side_effect = None
    raw.lookup.return_value = CKLookupResponse.model_validate({
        "records": [
            section_record("a").model_dump(mode="json"),
            {"recordName": "ListSection/zz", "serverErrorCode": "NOT_FOUND"},
        ]
    })
    found = service.sections(LIST, ids=["ListSection/a", "zz"])
    assert [s.name for s in found] == ["a"]
    raw.changes.assert_not_called()
    assert not service.sections(LIST, ids=[])


def test_sections_by_id_across_lookup_batches(
    service: RemindersService, raw: MagicMock
) -> None:
    """A second batch is fetched and its records participate in the global sort."""
    ids = [f"foo{i:03d}" for i in range(201)]
    names = [f"ListSection/{section_id}" for section_id in ids]
    records = [section_record(name, created=201 - i) for i, name in enumerate(ids)]
    raw.lookup.side_effect = [
        CKLookupResponse(records=list(records[:200])),
        CKLookupResponse(records=list(records[200:])),
    ]

    found = service.sections(LIST, ids=ids)

    assert [call.args for call in raw.lookup.call_args_list] == [
        (names[:200],),
        (names[200:],),
    ]
    assert [section.id for section in found] == names[::-1]


def test_sections_ignore_unexpected_record_types_with_same_name(
    service: RemindersService, raw: MagicMock
) -> None:
    """Non-ListSection entries with a colliding name do not evict a valid section."""
    raw.changes.side_effect = [
        page([section_record("foo")], more=True),
        page([
            CKRecord(
                recordType="Reminder",
                recordName="ListSection/foo",
            ),
            CKTombstoneRecord.model_validate({
                "recordName": "ListSection/foo",
                "deleted": True,
                "recordType": "Reminder",
            }),
        ]),
    ]
    assert [section.name for section in service.sections(LIST)] == ["foo"]


@pytest.mark.parametrize(
    "evictor",
    [
        section_record("foo", deleted=1),
        CKRecord.model_validate({
            "recordType": "ListSection",
            "recordName": "ListSection/foo",
            "deleted": True,
            "fields": {
                "List": {
                    "type": "REFERENCE",
                    "value": {"recordName": "List/L1", "action": "VALIDATE"},
                }
            },
        }),
        section_record("foo", list_id="List/L2"),
        CKTombstoneRecord(recordName="ListSection/foo", deleted=True),
        CKTombstoneRecord.model_validate({
            "recordName": "ListSection/foo",
            "deleted": True,
            "recordType": "ListSection",
        }),
    ],
)
def test_sections_evict_deleted_moved_and_tombstoned_sections(
    service: RemindersService,
    raw: MagicMock,
    evictor: CKRecord | CKTombstoneRecord,
) -> None:
    """Later-page deletions, moves, and tombstones evict collected sections."""
    raw.changes.side_effect = [
        page([section_record("foo")], more=True),
        page([evictor]),
    ]
    assert not service.sections(LIST)


def test_memberships_are_keyed_by_record_name(service: RemindersService) -> None:
    """Membership IDs come back with their record prefixes."""
    assert service.section_memberships(LIST) == {"Reminder/R1": "ListSection/S1"}


def test_list_without_asset_has_no_memberships(
    service: RemindersService, raw: MagicMock
) -> None:
    """A list that never used sections reads as empty."""
    raw.lookup.side_effect = answer(list_response(asset=False))
    assert not service.section_memberships(LIST)


def test_assign_merges_and_checksums(service: RemindersService, raw: MagicMock) -> None:
    """Other memberships survive and the checksum covers the uploaded bytes."""
    service.assign_sections(LIST, {"Reminder/R2": "ListSection/S2"})
    assert uploaded(raw) == {"R1": "S1", "R2": "S2"}
    data = raw.upload_asset.call_args.kwargs["data"]
    record = raw.modify.call_args.kwargs["operations"][0].record
    checksum = record.fields.get_value("MembershipsOfRemindersInSectionsChecksum")
    assert record.recordChangeTag == "t1"
    assert checksum == hashlib.sha512(data).hexdigest()


def test_assign_none_removes(service: RemindersService, raw: MagicMock) -> None:
    """``None`` takes a reminder out of its section."""
    service.assign_sections(LIST, {"Reminder/R1": None})
    assert not uploaded(raw)
    operations = raw.modify.call_args.kwargs["operations"]
    assert [op.record.recordName for op in operations] == [LIST.id]


def test_assign_atomically_guards_validated_records(
    service: RemindersService, raw: MagicMock
) -> None:
    """The list update and deduplicated member guards commit together."""
    raw.lookup.side_effect = answer(
        list_response(),
        R1=member_record("Reminder/R1", tag="foo-1"),
        R2=member_record("Reminder/R2", tag="foo-2"),
        S2=member_record("ListSection/S2", tag="foo-3"),
    )

    service.assign_sections(
        LIST, {"Reminder/R1": "ListSection/S2", "Reminder/R2": "ListSection/S2"}
    )

    raw.modify.assert_called_once()
    payload = raw.modify.call_args.kwargs
    assert payload["atomic"] is True
    update, *guards = payload["operations"]
    assert update.record.recordName == LIST.id
    assert update.record.recordChangeTag == "t1"
    assert len(guards) == 3
    assert {
        (op.record.recordName, op.record.recordType, op.record.recordChangeTag)
        for op in guards
    } == {
        ("Reminder/R1", "Reminder", "foo-1"),
        ("Reminder/R2", "Reminder", "foo-2"),
        ("ListSection/S2", "ListSection", "foo-3"),
    }
    for guard in guards:
        assert guard.operationType == "update"
        assert guard.record.model_dump(mode="json", exclude_none=True)["fields"] == {}


@pytest.mark.parametrize(("count", "operation_counts"), [(198, [200]), (199, [200, 3])])
def test_assign_batches_within_modify_limit(
    service: RemindersService,
    raw: MagicMock,
    count: int,
    operation_counts: list[int],
) -> None:
    """Batches count the list update and deduplicate the shared section guard."""
    assignments = {f"foo{i:03d}": "S2" for i in range(count)}
    committed = document(foo="S1")

    def commit(**_: object) -> CKModifyResponse:
        nonlocal committed
        committed = raw.upload_asset.call_args.kwargs["data"]
        return CKModifyResponse(records=[])

    raw.download_asset_bytes.side_effect = lambda _: committed
    raw.modify.side_effect = commit

    service.assign_sections(LIST, {**assignments, "foo": None})

    requests = [call.kwargs for call in raw.modify.call_args_list]
    assert [len(request["operations"]) for request in requests] == operation_counts
    for request in requests:
        assert request["atomic"] is True
        names = [op.record.recordName for op in request["operations"]]
        assert names.count(LIST.id) == names.count("ListSection/S2") == 1
        assert "Reminder/foo" not in names
    assert raw.download_asset_bytes.call_count == len(operation_counts)
    assert uploaded(raw) == assignments


def test_assign_batches_removal_only_over_limit(
    service: RemindersService, raw: MagicMock
) -> None:
    """Removal-only requests split at _LOOKUP_BATCH and write across batches."""
    removals = {f"foo{i:03d}": None for i in range(205)}
    committed = json.dumps({
        "minimumSupportedVersion": 20230430,
        "memberships": [
            {"memberID": member, "groupID": "S1", "modifiedOn": 1.0}
            for member in removals
        ],
    }).encode()

    def commit(**_: object) -> CKModifyResponse:
        nonlocal committed
        committed = raw.upload_asset.call_args.kwargs["data"]
        return CKModifyResponse(records=[])

    raw.download_asset_bytes.side_effect = lambda _: committed
    raw.modify.side_effect = commit

    service.assign_sections(LIST, removals)

    assert raw.modify.call_count == 2
    assert raw.download_asset_bytes.call_count == 2
    assert [
        len(json.loads(call.kwargs["data"])["memberships"])
        for call in raw.upload_asset.call_args_list
    ] == [5, 0]
    for request in (call.kwargs for call in raw.modify.call_args_list):
        assert request["atomic"] is True
        assert [op.record.recordName for op in request["operations"]] == [LIST.id]
    assert not uploaded(raw)


@pytest.mark.parametrize("missing", ["Reminder/foo198", "ListSection/S3"])
def test_assign_validates_later_batches_before_uploading(
    service: RemindersService, raw: MagicMock, missing: str
) -> None:
    """An invalid member in a later batch prevents all writes."""
    assignments = {f"foo{i:03d}": "S2" for i in range(199)}
    assignments["foo198"] = "S3"
    raw.lookup.side_effect = answer(list_response(), **{missing.split("/")[1]: None})

    with pytest.raises(LookupError, match=rf"Not in List/L1: {missing}"):
        service.assign_sections(LIST, assignments)

    raw.upload_asset.assert_not_called()
    raw.modify.assert_not_called()


@pytest.mark.parametrize("name", ["Reminder/R2", "ListSection/S2"])
def test_assign_requires_member_change_tag(
    service: RemindersService, raw: MagicMock, name: str
) -> None:
    """A live member without a change tag cannot be guarded."""
    raw.lookup.side_effect = answer(
        list_response(), **{name.split("/")[1]: member_record(name, tag=None)}
    )

    with pytest.raises(RemindersApiError, match=rf"{name} has no change tag"):
        service.assign_sections(LIST, {"Reminder/R2": "ListSection/S2"})
    raw.upload_asset.assert_not_called()
    raw.modify.assert_not_called()


def test_assign_nothing_writes_nothing(
    service: RemindersService, raw: MagicMock
) -> None:
    """An empty request does not touch the list."""
    service.assign_sections(LIST, {})
    raw.modify.assert_not_called()


def conflict(code: str = "CONFLICT") -> RemindersApiError:
    """Build the error CloudKit raises for a rejected record."""
    return RemindersApiError(
        "rejected", payload={"records": [{"serverErrorCode": code}]}
    )


def test_conflict_merges_latest_asset(
    service: RemindersService, raw: MagicMock
) -> None:
    """A concurrent edit is kept when the write is retried."""
    raw.download_asset_bytes.side_effect = [
        document(R1="S1"),
        document(R1="S1", phone="S9"),
    ]
    raw.modify.side_effect = [conflict(), CKModifyResponse(records=[])]
    service.assign_sections(LIST, {"Reminder/R2": "ListSection/S2"})
    assert uploaded(raw) == {"R1": "S1", "phone": "S9", "R2": "S2"}


@pytest.mark.parametrize("code", ["CONFLICT", "SERVER_RECORD_CHANGED"])
def test_conflict_error_item_from_modify_response_retries(
    service: RemindersService, raw: MagicMock, code: str
) -> None:
    """Per-record conflict errors raised by _assert_modify_success trigger retries."""
    raw.download_asset_bytes.side_effect = [
        document(R1="S1"),
        document(R1="S1", phone="S9"),
    ]
    raw.modify.side_effect = [
        CKModifyResponse(
            records=[CKErrorItem(recordName=LIST.id, serverErrorCode=code)]
        ),
        CKModifyResponse(records=[]),
    ]
    service.assign_sections(LIST, {"Reminder/R2": "ListSection/S2"})
    assert raw.modify.call_count == 2
    assert uploaded(raw) == {"R1": "S1", "phone": "S9", "R2": "S2"}


@pytest.mark.parametrize("code", ["CONFLICT", "SERVER_RECORD_CHANGED"])
def test_assign_revalidates_after_concurrent_move(
    service: RemindersService, raw: MagicMock, code: str
) -> None:
    """A moved reminder rejects the atomic update even if the list is unchanged."""
    listing = list_response()

    def after_move(
        *, operations: list[CKModifyOperation], atomic: bool = False, **_: object
    ) -> CKModifyResponse:
        raw.lookup.side_effect = answer(
            listing, R2=member_record("Reminder/R2", "List/L2", tag="foo-moved")
        )
        if atomic and any(
            op.record.recordName == "Reminder/R2"
            and op.record.recordChangeTag == "foo-tag"
            for op in operations
        ):
            raise conflict(code)
        return CKModifyResponse(records=[])

    raw.modify.side_effect = after_move
    with pytest.raises(LookupError, match="Not in List/L1: Reminder/R2"):
        service.assign_sections(LIST, {"Reminder/R2": "ListSection/S2"})

    raw.upload_asset.assert_called_once()
    raw.modify.assert_called_once()
    assert raw.lookup.call_count == 3


@pytest.mark.parametrize(
    ("code", "calls"),
    [("CONFLICT", 4), ("SERVER_RECORD_CHANGED", 4), ("BAD_REQUEST", 1)],
)
def test_persistent_errors_are_raised(
    service: RemindersService, code: str, calls: int, raw: MagicMock
) -> None:
    """Retries are bounded and limited to conflicts."""
    raw.modify.side_effect = conflict(code)
    with pytest.raises(RemindersApiError):
        service.assign_sections(LIST, {"Reminder/R2": "ListSection/S2"})
    assert raw.modify.call_count == calls


@pytest.mark.parametrize(
    "data",
    [
        b"nope",
        b"{}",
        b'{"memberships":{}}',
        b'{"memberships":""}',
        b'{"memberships":[{"memberID":1}]}',
        b'{"memberships":[{"memberID":"R1","groupID":2}]}',
    ],
)
def test_unreadable_asset_is_never_overwritten(
    service: RemindersService, data: bytes, raw: MagicMock
) -> None:
    """A bad asset stops the write."""
    raw.download_asset_bytes.return_value = data
    with pytest.raises(RemindersApiError):
        service.assign_sections(LIST, {"Reminder/R2": "ListSection/S2"})
    raw.upload_asset.assert_not_called()


def test_asset_without_url_is_rejected(
    service: RemindersService, raw: MagicMock
) -> None:
    """An asset that cannot be fetched is an error."""
    response = list_response()
    record = response.records[0]
    assert isinstance(record, CKRecord)
    record.fields.get_value("MembershipsOfRemindersInSectionsAsData").downloadURL = None
    raw.lookup.side_effect = answer(response)
    with pytest.raises(RemindersApiError):
        service.section_memberships(LIST)


def test_missing_list_and_change_tag(service: RemindersService, raw: MagicMock) -> None:
    """Writes need an existing list with a change tag."""
    raw.lookup.side_effect = answer(list_response(tag=None))
    with pytest.raises(RemindersApiError):
        service.assign_sections(LIST, {"Reminder/R2": "ListSection/S2"})
    raw.lookup.side_effect = None
    raw.lookup.return_value = CKLookupResponse(records=[])
    with pytest.raises(LookupError):
        service.section_memberships(LIST)


@pytest.mark.parametrize(
    ("code", "expected_error"),
    [("NOT_FOUND", LookupError), ("BAD_REQUEST", RemindersApiError)],
)
def test_list_lookup_error_record(
    service: RemindersService,
    raw: MagicMock,
    code: str,
    expected_error: type[Exception],
) -> None:
    """Only a missing list is reported as a lookup error, on reads and writes."""
    raw.lookup.side_effect = answer(
        CKLookupResponse(
            records=[CKErrorItem(recordName=LIST.id, serverErrorCode=code)]
        )
    )

    with pytest.raises(expected_error, match=LIST.id):
        service.section_memberships(LIST)
    with pytest.raises(expected_error, match=LIST.id):
        service.assign_sections(LIST, {"Reminder/R1": None})
    raw.download_asset_bytes.assert_not_called()
    raw.upload_asset.assert_not_called()


def test_create_section(service: RemindersService, raw: MagicMock) -> None:
    """A section is a child of its list and carries the acknowledged revision."""

    def acknowledge(
        *, operations: list[CKModifyOperation], **_: object
    ) -> CKModifyResponse:
        return CKModifyResponse(
            records=[
                CKRecord(
                    recordName=operations[0].record.recordName,
                    recordType="ListSection",
                    recordChangeTag="foo-tag",
                )
            ]
        )

    raw.modify.side_effect = acknowledge
    created = service.create_section(LIST, "Fruit", canonical_name="Produce")
    record = raw.modify.call_args.kwargs["operations"][0].record
    assert record.parent.recordName == "List/L1"
    assert (created.name, created.canonical_name) == ("Fruit", "Produce")
    assert created.record_change_tag == "foo-tag"
    with pytest.raises(ValueError):
        service.create_section(LIST, " ")


def test_moved_and_deleted_reminders_are_left_out(
    service: RemindersService, raw: MagicMock
) -> None:
    """The asset keeps stale entries, which are not reported."""
    raw.download_asset_bytes.return_value = document(R1="S1", R2="S1", R3="S1", R4="S1")
    raw.lookup.side_effect = answer(
        list_response(),
        R2=member_record("Reminder/R2", "List/L2"),
        R3=member_record("Reminder/R3", deleted=1),
        R4=None,
    )
    assert service.section_memberships(LIST) == {"Reminder/R1": "ListSection/S1"}


def test_memberships_omit_top_level_deleted_records(
    service: RemindersService, raw: MagicMock
) -> None:
    """Records with top-level deleted=True and no Deleted field are omitted."""
    deleted_reminder = CKRecord.model_validate({
        "recordType": "Reminder",
        "recordName": "Reminder/R2",
        "deleted": True,
        "fields": {
            "List": {
                "type": "REFERENCE",
                "value": {"recordName": "List/L1", "action": "VALIDATE"},
            }
        },
    })
    deleted_section = CKRecord.model_validate({
        "recordType": "ListSection",
        "recordName": "ListSection/S2",
        "deleted": True,
        "fields": {
            "List": {
                "type": "REFERENCE",
                "value": {"recordName": "List/L1", "action": "VALIDATE"},
            }
        },
    })
    raw.download_asset_bytes.return_value = document(R1="S1", R2="S1", R3="S2")
    raw.lookup.side_effect = answer(
        list_response(), R2=deleted_reminder, S2=deleted_section
    )

    assert service.section_memberships(LIST) == {"Reminder/R1": "ListSection/S1"}
    with pytest.raises(LookupError, match="Not in List/L1: Reminder/R2"):
        service.assign_sections(LIST, {"Reminder/R2": "ListSection/S1"})
    with pytest.raises(LookupError, match="Not in List/L1: ListSection/S2"):
        service.assign_sections(LIST, {"Reminder/R1": "ListSection/S2"})


def test_memberships_omit_sections_no_longer_in_the_list(
    service: RemindersService, raw: MagicMock
) -> None:
    """Live reminders can still point to deleted, moved, or missing sections."""
    raw.download_asset_bytes.return_value = document(R1="S1", R2="S2", R3="S3", R4="S4")
    raw.lookup.side_effect = answer(
        list_response(),
        S2=member_record("ListSection/S2", list_id=None, deleted=1),
        S3=member_record("ListSection/S3", "List/L2"),
        S4=None,
    )

    assert service.section_memberships(LIST) == {"Reminder/R1": "ListSection/S1"}


@pytest.mark.parametrize(
    "others",
    [
        {"R2": member_record("Reminder/R2", "List/L2")},
        {"S2": member_record("ListSection/S2", "List/L2")},
        {"S2": None},
    ],
)
def test_assign_refuses_records_outside_the_list(
    service: RemindersService,
    raw: MagicMock,
    others: dict[str, CKRecord | None],
) -> None:
    """A dangling membership is never written."""
    raw.lookup.side_effect = answer(list_response(), **others)
    with pytest.raises(LookupError):
        service.assign_sections(LIST, {"Reminder/R2": "ListSection/S2"})
    raw.upload_asset.assert_not_called()


def test_removal_does_not_require_the_reminder(
    service: RemindersService, raw: MagicMock
) -> None:
    """Stale entries can still be cleared."""
    raw.lookup.side_effect = answer(list_response(), R1=None)
    service.assign_sections(LIST, {"Reminder/R1": None})
    assert not uploaded(raw)


@pytest.mark.parametrize("has_counter", [True, False])
def test_asset_counter_advances_only_when_present(
    service: RemindersService, raw: MagicMock, has_counter: bool
) -> None:
    """An existing asset counter moves with the data; none is invented."""
    name = "membershipsOfRemindersInSectionsAsData"
    entry = {"counter": 3, "modificationTime": 1.0, "replicaID": "R"}
    token_map = json.dumps({"map": {name: entry} if has_counter else {}})
    raw.lookup.side_effect = answer(list_response(token_map=token_map))
    service.assign_sections(LIST, {"Reminder/R2": "ListSection/S2"})
    written = raw.modify.call_args.kwargs["operations"][0].record
    tokens = json.loads(written.fields["ResolutionTokenMap"].value)["map"]
    assert (name in tokens) is has_counter
    if has_counter:
        assert tokens[name]["counter"] == 4


@pytest.mark.parametrize(
    "token_map",
    [
        "not json",
        "[]",
        '{"map": 3}',
        '{"map": ["membershipsOfRemindersInSectionsAsData"]}',
    ],
)
def test_assign_recovers_from_malformed_token_map(
    service: RemindersService, raw: MagicMock, token_map: str
) -> None:
    """Malformed metadata is rebuilt without inventing an asset counter."""
    raw.lookup.side_effect = answer(list_response(token_map=token_map))

    service.assign_sections(LIST, {"Reminder/R2": "ListSection/S2"})

    assert uploaded(raw) == {"R1": "S1", "R2": "S2"}
    written = raw.modify.call_args.kwargs["operations"][0].record
    tokens = json.loads(written.fields["ResolutionTokenMap"].value)["map"]
    checksum = "membershipsOfRemindersInSectionsChecksum"
    assert set(tokens) == {checksum}
    assert tokens[checksum]["counter"] == 1


@pytest.mark.parametrize("token_map", [123, ["foo"]])
def test_has_asset_counter_rejects_non_string(token_map: object) -> None:
    """Non-string token maps fall back to False instead of raising TypeError."""
    assert _has_asset_counter(cast(Any, token_map)) is False


def test_sections_carry_the_list_route(
    service: RemindersService, raw: MagicMock
) -> None:
    """Sections of a list report the zone they were read from or created in."""
    api = service._sections_for(LIST)
    api._scope, api._zone_name, api._zone_owner = "shared", "Zone", "owner"
    raw.changes.return_value = page([section_record("a")])
    for section in (api.sections("L1")[0], api.create_section("L1", "b")):
        assert (section.scope, section.zone_name, section.zone_owner) == (
            "shared",
            "Zone",
            "owner",
        )
