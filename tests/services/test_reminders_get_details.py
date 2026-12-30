"""Regression tests for batched hydration of a single reminder."""

from unittest.mock import MagicMock, call

import pytest

from pyicloud.common.cloudkit import (
    CKErrorItem,
    CKLookupResponse,
    CKRecord,
    CKTombstoneRecord,
    CKZoneIDReq,
)
from pyicloud.services.reminders import Reminder, ReminderDetails, RemindersService
from pyicloud.services.reminders.exceptions import RemindersApiError
from pyicloud.services.reminders.models import (
    DateTrigger,
    ImageAttachment,
    RemindersList,
    URLAttachment,
)


def _record(
    name: str, *, record_type: str | None = None, **fields: str | list[str] | int
) -> CKRecord:
    field_types = {str: "STRING", list: "STRING_LIST", int: "INT64"}
    return CKRecord.model_validate({
        "recordName": name,
        "recordType": record_type or name.split("/", 1)[0],
        "fields": {
            key: {"type": field_types[type(value)], "value": value}
            for key, value in fields.items()
        },
    })


def _response(*records: CKRecord | CKTombstoneRecord | CKErrorItem) -> CKLookupResponse:
    return CKLookupResponse(records=list(records))


def _lookup_names(raw: MagicMock) -> list[list[str]]:
    return [request.kwargs["record_names"] for request in raw.lookup.call_args_list]


@pytest.fixture(name="transports")
def transports_fixture(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[RemindersService, MagicMock, MagicMock]:
    """Serve records locally while exercising the actual reader and mapper."""
    service = RemindersService("https://example.invalid", MagicMock(), {})
    private, shared = MagicMock(), MagicMock()
    monkeypatch.setattr(service, "_raw", private)
    monkeypatch.setattr(service, "_shared_raw", shared)
    return service, private, shared


def test_get_details_without_links(
    transports: tuple[RemindersService, MagicMock, MagicMock],
) -> None:
    """A reminder without references needs just the initial lookup."""
    service, raw, _ = transports
    raw.lookup.return_value = _response(_record("Reminder/foo", Title="foo"))

    details = service.get_details("foo")

    assert isinstance(details, ReminderDetails)
    assert details.reminder.id == "Reminder/foo"
    assert details.alarms == []
    assert details.hashtags == []
    assert details.attachments == []
    assert details.recurrence_rules == []
    assert _lookup_names(raw) == [["Reminder/foo"]]


def test_get_details_hydrates_all_types_in_reference_order(
    transports: tuple[RemindersService, MagicMock, MagicMock],
) -> None:
    """Deduplicate requests, not references, regardless of response order."""
    service, raw, _ = transports
    raw.lookup.side_effect = [
        _response(
            _record(
                "Reminder/foo",
                AlarmIDs=["foo-b", "foo-a", "Alarm/foo-b"],
                HashtagIDs=["foo-b", "Hashtag/foo-a"],
                AttachmentIDs=["foo-b", "Attachment/foo-a"],
                RecurrenceRuleIDs=["foo-b", "foo-a"],
            )
        ),
        _response(
            _record("RecurrenceRule/foo-a", Interval=1),
            _record("Attachment/foo-a", Type="URL", URL="https://example.invalid/foo"),
            _record("Hashtag/foo-a", Name="foo-a"),
            _record("Alarm/foo-a", TriggerID="AlarmTrigger/foo"),
            _record("Alarm/foo-b", TriggerID="foo"),
            _record("Hashtag/foo-b", Name="foo-b"),
            _record("Attachment/foo-b", Type="Image", FileName="example.txt"),
            _record("RecurrenceRule/foo-b", Interval=2),
        ),
        _response(_record("AlarmTrigger/foo", Type="Date")),
    ]

    details = service.get_details("Reminder/foo")

    assert _lookup_names(raw) == [
        ["Reminder/foo"],
        [
            "Alarm/foo-b",
            "Alarm/foo-a",
            "Hashtag/foo-b",
            "Hashtag/foo-a",
            "Attachment/foo-b",
            "Attachment/foo-a",
            "RecurrenceRule/foo-b",
            "RecurrenceRule/foo-a",
        ],
        ["AlarmTrigger/foo"],
    ]
    assert [row.alarm.id for row in details.alarms] == [
        "Alarm/foo-b",
        "Alarm/foo-a",
        "Alarm/foo-b",
    ]
    for row in details.alarms:
        assert isinstance(row.trigger, DateTrigger)
        assert row.trigger.id == "AlarmTrigger/foo"
    assert [tag.name for tag in details.hashtags] == ["foo-b", "foo-a"]
    image, url = details.attachments
    assert isinstance(image, ImageAttachment)
    assert image.filename == "example.txt"
    assert isinstance(url, URLAttachment)
    assert url.url == "https://example.invalid/foo"
    assert [rule.interval for rule in details.recurrence_rules] == [2, 1]


def test_get_details_batches_children_and_triggers(
    transports: tuple[RemindersService, MagicMock, MagicMock],
) -> None:
    """Both dependent stages respect the 200-record limit across chunks."""
    service, raw, _ = transports
    ids = [f"foo-{i}" for i in range(201)]
    alarms = [_record(f"Alarm/{uid}", TriggerID=uid) for uid in ids]
    triggers = [_record(f"AlarmTrigger/{uid}", Type="Date") for uid in ids]
    raw.lookup.side_effect = [
        _response(_record("Reminder/foo", AlarmIDs=ids, HashtagIDs=["foo"])),
        _response(*reversed(alarms[:200])),
        _response(_record("Hashtag/foo", Name="foo"), alarms[200]),
        _response(*reversed(triggers[:200])),
        _response(triggers[200]),
    ]

    details = service.get_details("foo")

    assert _lookup_names(raw) == [
        ["Reminder/foo"],
        [f"Alarm/{uid}" for uid in ids[:200]],
        ["Alarm/foo-200", "Hashtag/foo"],
        [f"AlarmTrigger/{uid}" for uid in ids[:200]],
        ["AlarmTrigger/foo-200"],
    ]
    assert [row.alarm.id for row in details.alarms] == [
        row.recordName for row in alarms
    ]
    assert [row.trigger for row in details.alarms] == [
        DateTrigger(id=record.recordName, alarm_id="") for record in triggers
    ]
    assert [tag.id for tag in details.hashtags] == ["Hashtag/foo"]


def test_get_details_hydrates_soft_deleted_reminder_without_triggers(
    transports: tuple[RemindersService, MagicMock, MagicMock],
) -> None:
    """Soft deletion does not suppress hydration or require a trigger request."""
    service, raw, _ = transports
    raw.lookup.side_effect = [
        _response(_record("Reminder/foo", Deleted=1, AlarmIDs=["foo"])),
        _response(_record("Alarm/foo")),
    ]

    details = service.get_details("foo")

    assert details.reminder.deleted
    assert len(details.alarms) == 1
    assert details.alarms[0].trigger is None
    assert _lookup_names(raw) == [["Reminder/foo"], ["Alarm/foo"]]


def test_get_details_ignores_unavailable_or_unsupported_children(
    transports: tuple[RemindersService, MagicMock, MagicMock],
) -> None:
    """Unusable rows are skipped; an unsupported trigger leaves its alarm intact."""
    service, raw, _ = transports
    raw.lookup.side_effect = [
        _response(
            _record(
                "Reminder/foo",
                AlarmIDs=["foo"],
                HashtagIDs=["foo-a", "foo-b"],
                AttachmentIDs=["foo"],
                RecurrenceRuleIDs=["foo"],
            )
        ),
        _response(
            _record("Alarm/foo", TriggerID="foo"),
            CKTombstoneRecord(recordName="Hashtag/foo-a", deleted=True),
            _record("Hashtag/foo-b", record_type="Attachment", Type="Image"),
            _record("Attachment/foo", Type="foo"),
            _record("Hashtag/foo-c", Name="foo"),
        ),
        _response(_record("AlarmTrigger/foo", Type="foo")),
    ]

    details = service.get_details("foo")

    assert len(details.alarms) == 1
    assert details.alarms[0].trigger is None
    assert details.hashtags == []
    assert details.attachments == []
    assert details.recurrence_rules == []
    assert _lookup_names(raw)[-1] == ["AlarmTrigger/foo"]


def test_get_details_missing_reminder(
    transports: tuple[RemindersService, MagicMock, MagicMock],
) -> None:
    """No matching reminder is a LookupError, with no follow-up requests."""
    service, raw, _ = transports
    raw.lookup.return_value = _response()

    with pytest.raises(LookupError, match="Reminder not found: Reminder/foo"):
        service.get_details("foo")

    assert _lookup_names(raw) == [["Reminder/foo"]]


@pytest.mark.parametrize(
    ("stage", "operation", "record_name"),
    [
        (0, "Lookup reminder", "Reminder/foo"),
        (1, "Lookup reminder children", "Alarm/foo"),
        (2, "Lookup alarm triggers", "AlarmTrigger/foo"),
    ],
)
def test_get_details_propagates_record_errors(
    transports: tuple[RemindersService, MagicMock, MagicMock],
    stage: int,
    operation: str,
    record_name: str,
) -> None:
    """Per-record errors are not treated as absent children or reminders."""
    service, raw, _ = transports
    successful = [
        _response(_record("Reminder/foo", AlarmIDs=["foo"])),
        _response(_record("Alarm/foo", TriggerID="foo")),
    ]
    error = CKErrorItem(recordName=record_name, serverErrorCode="ACCESS_DENIED")
    raw.lookup.side_effect = [*successful[:stage], _response(error)]

    with pytest.raises(RemindersApiError, match=f"^{operation} failed") as exc:
        service.get_details("foo")

    assert exc.value.payload == [
        {"recordName": record_name, "serverErrorCode": "ACCESS_DENIED", "reason": None}
    ]
    assert raw.lookup.call_count == stage + 1


def test_get_details_stops_on_a_later_batch_error(
    transports: tuple[RemindersService, MagicMock, MagicMock],
) -> None:
    """An error after a successful chunk aborts instead of returning partial data."""
    service, raw, _ = transports
    ids = [f"foo-{i}" for i in range(201)]
    raw.lookup.side_effect = [
        _response(_record("Reminder/foo", AlarmIDs=ids)),
        _response(_record("Alarm/foo-0", TriggerID="foo")),
        _response(
            CKErrorItem(recordName="Alarm/foo-200", serverErrorCode="ACCESS_DENIED")
        ),
    ]

    with pytest.raises(RemindersApiError, match="Alarm/foo-200: ACCESS_DENIED"):
        service.get_details("foo")

    assert _lookup_names(raw) == [
        ["Reminder/foo"],
        [f"Alarm/{uid}" for uid in ids[:200]],
        ["Alarm/foo-200"],
    ]


@pytest.mark.parametrize("use_reminder", [False, True])
def test_get_details_routes_every_lookup_to_shared_zone(
    transports: tuple[RemindersService, MagicMock, MagicMock], use_reminder: bool
) -> None:
    """List and reminder contexts route all three stages to the shared database."""
    service, private, shared = transports
    context: RemindersList | Reminder = (
        Reminder(
            id="Reminder/foo",
            list_id="List/foo",
            title="foo",
            scope="shared",
            zone_name="foo",
            zone_owner="foo",
        )
        if use_reminder
        else RemindersList(
            id="List/foo",
            title="foo",
            scope="shared",
            zone_name="foo",
            zone_owner="foo",
        )
    )
    zone = CKZoneIDReq(
        zoneName="foo", ownerRecordName="foo", zoneType="REGULAR_CUSTOM_ZONE"
    )
    shared.lookup.side_effect = [
        _response(_record("Reminder/foo", AlarmIDs=["foo"])),
        _response(_record("Alarm/foo", TriggerID="foo")),
        _response(_record("AlarmTrigger/foo", Type="Date")),
    ]

    details = service.get_details("foo", list_context=context)

    private.lookup.assert_not_called()
    assert shared.lookup.call_args_list == [
        call(record_names=[name], zone_id=zone)
        for name in ["Reminder/foo", "Alarm/foo", "AlarmTrigger/foo"]
    ]
    row = details.alarms[0]
    assert row.trigger is not None
    for model in (details.reminder, row.alarm, row.trigger):
        assert (model.scope, model.zone_name, model.zone_owner) == (
            "shared",
            "foo",
            "foo",
        )
