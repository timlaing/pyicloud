"""Tests for the public Reminders batch-sync API."""

from unittest.mock import MagicMock

from pydantic import ValidationError
import pytest

from pyicloud.common.cloudkit import (
    CKErrorItem,
    CKRecord,
    CKTombstoneRecord,
    CKZoneChangesResponse,
    CKZoneChangesZone,
    CKZoneID,
)
from pyicloud.services.reminders import ReminderChangesResult, RemindersService
from pyicloud.services.reminders.exceptions import RemindersApiError
from pyicloud.services.reminders.models import ReminderChangeEvent


@pytest.fixture(name="sync_service")
def _sync_service(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[RemindersService, MagicMock]:
    service = RemindersService("https://example.com", MagicMock(), {})
    raw = MagicMock()
    monkeypatch.setattr(service, "_raw", raw)
    return service, raw


def _record(record_type: str, name: str, *, deleted: bool = False) -> CKRecord:
    return CKRecord.model_validate({
        "recordName": name,
        "recordType": record_type,
        "recordChangeTag": "foo",
        "fields": {
            "Deleted": {"type": "INT64", "value": int(deleted)},
            "Name": {"type": "STRING", "value": "foo"},
        },
    })


def _page(
    *records: CKRecord | CKTombstoneRecord | CKErrorItem,
    cursor: str = "foo",
    more: bool = False,
) -> CKZoneChangesResponse:
    return CKZoneChangesResponse(
        zones=[
            CKZoneChangesZone(
                records=list(records),
                syncToken=cursor,
                moreComing=more,
                zoneID=CKZoneID(zoneName="Reminders"),
            )
        ]
    )


def test_sync_changes_maps_mixed_pages_and_returns_the_last_cursor(
    sync_service: tuple[RemindersService, MagicMock],
) -> None:
    """Collect events in feed order and request tags only when opted in."""
    service, raw = sync_service
    raw.changes.side_effect = [
        _page(
            _record("Reminder", "Reminder/foo"),
            _record("Hashtag", "Hashtag/foo"),
            _record("List", "List/foo"),
            CKTombstoneRecord(recordName="Hashtag/bar", deleted=True),
            CKTombstoneRecord.model_validate({
                "recordName": "foo",
                "recordType": "List",
                "deleted": True,
            }),
            cursor="foo-1",
            more=True,
        ),
        _page(
            _record("Reminder", "Reminder/bar", deleted=True),
            CKTombstoneRecord.model_validate({
                "recordName": "bar",
                "recordType": "Reminder",
                "deleted": True,
            }),
            CKTombstoneRecord(recordName="Reminder/baz", deleted=True),
            cursor="foo-2",
        ),
    ]

    batch = service.sync_changes(since="foo-0", include_hashtags=True, max_changes=4)

    assert isinstance(batch, ReminderChangesResult)
    assert batch.cursor == "foo-2"
    updated, soft_deleted, *tombstones = batch.changes
    assert (updated.type, updated.reminder_id) == ("updated", "Reminder/foo")
    assert updated.reminder is not None
    assert not updated.reminder.deleted
    assert (soft_deleted.type, soft_deleted.reminder_id) == ("deleted", "Reminder/bar")
    assert soft_deleted.reminder is not None
    assert soft_deleted.reminder.deleted
    assert tombstones == [
        ReminderChangeEvent(type="deleted", reminder_id="bar"),
        ReminderChangeEvent(type="deleted", reminder_id="Reminder/baz"),
    ]
    assert {key: tag.name for key, tag in batch.hashtags.items()} == {
        "Hashtag/foo": "foo"
    }
    requests = [call.kwargs["zone_req"] for call in raw.changes.call_args_list]
    assert [req.syncToken for req in requests] == ["foo-0", "foo-1"]
    assert all(req.desiredRecordTypes == ["Reminder", "Hashtag"] for req in requests)
    assert all(req.reverse is False for req in requests)
    raw.current_sync_token.assert_not_called()
    with pytest.raises(ValidationError, match="frozen"):
        batch.cursor = "bar"


def test_sync_changes_defaults_to_the_reminder_feed(
    sync_service: tuple[RemindersService, MagicMock],
) -> None:
    """Unexpected tag records are ignored even if the server sends them."""
    service, raw = sync_service
    raw.changes.return_value = _page(_record("Hashtag", "Hashtag/foo"))

    assert service.sync_changes() == ReminderChangesResult(
        cursor="foo", changes=[], hashtags={}
    )
    request = raw.changes.call_args.kwargs["zone_req"]
    assert request.syncToken is None
    assert request.desiredRecordTypes == ["Reminder"]
    raw.current_sync_token.assert_not_called()


def test_sync_changes_only_counts_reminder_tombstones_without_record_type(
    sync_service: tuple[RemindersService, MagicMock],
) -> None:
    """Non-reminder prefixes must not emit deletions or consume the limit."""
    service, raw = sync_service
    raw.changes.return_value = _page(
        *(
            CKTombstoneRecord(recordName=name, deleted=True)
            for name in (
                "List/foo",
                "Alarm/foo",
                "Attachment/foo",
                "foo",
                "Reminder/bar",
            )
        )
    )

    batch = service.sync_changes(max_changes=2)

    assert batch.changes == [
        ReminderChangeEvent(type="deleted", reminder_id="foo"),
        ReminderChangeEvent(type="deleted", reminder_id="Reminder/bar"),
    ]


def test_sync_changes_trusts_record_type_over_tombstone_name_prefix(
    sync_service: tuple[RemindersService, MagicMock],
) -> None:
    """Present recordType overrides the slash heuristic for both accept and reject."""
    service, raw = sync_service
    raw.changes.return_value = _page(
        CKTombstoneRecord.model_validate({
            "recordName": "Custom/foo",
            "recordType": "Reminder",
            "deleted": True,
        }),
        CKRecord.model_validate({
            "recordName": "Custom/bar",
            "recordType": "Reminder",
            "deleted": True,
        }),
        CKTombstoneRecord.model_validate({
            "recordName": "Reminder/ignored",
            "recordType": "List",
            "deleted": True,
        }),
        CKRecord.model_validate({
            "recordName": "ignored",
            "recordType": "List",
            "deleted": True,
        }),
        CKTombstoneRecord(recordName="Reminder/baz", deleted=True),
        CKTombstoneRecord(recordName="baz", deleted=True),
        CKTombstoneRecord(recordName="List/ignored", deleted=True),
    )

    batch = service.sync_changes()

    assert batch.changes == [
        ReminderChangeEvent(type="deleted", reminder_id="Custom/foo"),
        ReminderChangeEvent(type="deleted", reminder_id="Custom/bar"),
        ReminderChangeEvent(type="deleted", reminder_id="Reminder/baz"),
        ReminderChangeEvent(type="deleted", reminder_id="baz"),
    ]


def test_sync_changes_handles_typed_tombstones_from_wire_json(
    sync_service: tuple[RemindersService, MagicMock],
) -> None:
    """The CloudKit union can parse tombstones with recordType as CKRecord."""
    service, raw = sync_service
    raw.changes.return_value = CKZoneChangesResponse.model_validate({
        "zones": [
            {
                "syncToken": "foo",
                "zoneID": {"zoneName": "Reminders"},
                "records": [
                    {"recordName": "foo", "recordType": "Hashtag", "deleted": True},
                    {"recordName": "bar", "recordType": "Reminder", "deleted": True},
                ],
            }
        ],
    })

    assert service.sync_changes(include_hashtags=True) == ReminderChangesResult(
        cursor="foo",
        changes=[ReminderChangeEvent(type="deleted", reminder_id="bar")],
        hashtags={},
    )


def test_iter_changes_still_streams_only_reminder_records(
    sync_service: tuple[RemindersService, MagicMock],
) -> None:
    """The streaming API remains lazy and skips unexpected live records."""
    service, raw = sync_service
    raw.changes.return_value = _page(
        _record("Hashtag", "Hashtag/foo"),
        CKTombstoneRecord(recordName="Reminder/bar", deleted=True),
    )

    stream = service.iter_changes(since="foo")
    raw.changes.assert_not_called()
    assert list(stream) == [
        ReminderChangeEvent(type="deleted", reminder_id="Reminder/bar"),
    ]
    assert raw.changes.call_args.kwargs["zone_req"].desiredRecordTypes == ["Reminder"]


@pytest.mark.parametrize("has_page", [False, True])
def test_sync_changes_keeps_previous_cursor_when_the_feed_has_no_token(
    sync_service: tuple[RemindersService, MagicMock], has_page: bool
) -> None:
    """An existing cursor predates the feed read and is safe to keep."""
    service, raw = sync_service
    raw.changes.return_value = _page(cursor="") if has_page else CKZoneChangesResponse()

    assert service.sync_changes(since="foo").cursor == "foo"
    raw.current_sync_token.assert_not_called()


def test_sync_changes_keeps_latest_nonempty_page_token(
    sync_service: tuple[RemindersService, MagicMock],
) -> None:
    """A trailing page with an empty token does not erase a usable token."""
    service, raw = sync_service
    raw.changes.side_effect = [_page(cursor="foo", more=True), _page(cursor="")]

    assert service.sync_changes(since="bar").cursor == "foo"
    raw.current_sync_token.assert_not_called()


@pytest.mark.parametrize("since", [None, ""])
@pytest.mark.parametrize("has_page", [False, True])
def test_sync_changes_rejects_missing_cursor_without_fetching_a_later_one(
    sync_service: tuple[RemindersService, MagicMock], since: str | None, has_page: bool
) -> None:
    """A cursor from after the feed read could skip an intervening write."""
    service, raw = sync_service
    response = _page(cursor="") if has_page else CKZoneChangesResponse()

    def read_feed(**_kwargs: object) -> CKZoneChangesResponse:
        # Simulate a write after taking the feed snapshot but before returning it.
        raw.current_sync_token.return_value = "foo-after-write"
        return response

    raw.changes.side_effect = read_feed

    with pytest.raises(RemindersApiError, match="Unable to obtain sync token"):
        service.sync_changes(since=since)

    raw.changes.assert_called_once()
    raw.current_sync_token.assert_not_called()


@pytest.mark.parametrize("limit", [-1, 0, True, False, 1.5, 1.0, "1"])
def test_sync_changes_rejects_invalid_limits_without_io(
    sync_service: tuple[RemindersService, MagicMock], limit: int | float | str
) -> None:
    """An invalid limit never reads the feed or obtains a cursor."""
    service, raw = sync_service
    with pytest.raises(ValueError, match="max_changes must be a positive integer"):
        service.sync_changes(max_changes=limit)  # type: ignore[arg-type]
    raw.changes.assert_not_called()
    raw.current_sync_token.assert_not_called()


def test_sync_changes_overflow_can_be_retried_from_the_original_cursor(
    sync_service: tuple[RemindersService, MagicMock],
) -> None:
    """Fail mid-page without returning a cursor that would skip records."""
    service, raw = sync_service
    pages = [
        _page(_record("Reminder", "Reminder/foo"), cursor="foo-1", more=True),
        _page(
            _record("Reminder", "Reminder/bar"),
            _record("Reminder", "Reminder/baz"),
            cursor="foo-2",
        ),
    ]
    raw.changes.side_effect = pages * 2

    with pytest.raises(ValueError, match="exceed max_changes=2"):
        service.sync_changes(since="foo-0", max_changes=2)
    assert raw.changes.call_count == 2
    batch = service.sync_changes(since="foo-0")

    assert batch.cursor == "foo-2"
    assert [change.reminder_id for change in batch.changes] == [
        "Reminder/foo",
        "Reminder/bar",
        "Reminder/baz",
    ]
    requests = [call.kwargs["zone_req"] for call in raw.changes.call_args_list]
    assert [req.syncToken for req in requests] == ["foo-0", "foo-1", "foo-0", "foo-1"]
    raw.current_sync_token.assert_not_called()


def test_sync_changes_propagates_record_errors_after_an_exact_limit(
    sync_service: tuple[RemindersService, MagicMock],
) -> None:
    """Reaching the limit does not silently drop a later page or its errors."""
    service, raw = sync_service
    raw.changes.side_effect = [
        _page(_record("Reminder", "Reminder/foo"), more=True),
        _page(CKErrorItem(serverErrorCode="ACCESS_DENIED")),
    ]

    with pytest.raises(
        RemindersApiError, match="<unknown record>.*no reason provided"
    ) as exc:
        service.sync_changes(max_changes=1)

    assert exc.value.payload == {
        "recordName": None,
        "serverErrorCode": "ACCESS_DENIED",
        "reason": None,
    }
    raw.current_sync_token.assert_not_called()
