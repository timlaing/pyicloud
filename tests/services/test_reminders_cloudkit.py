"""Unit tests for the CloudKit-based RemindersService record parsing.

Tests all _record_to_*() methods and _decode_crdt_document() using
realistic CKRecord JSON fixtures.
"""
# pylint: disable=protected-access,redefined-outer-name

import base64
from datetime import datetime, timezone
import json
import logging
import plistlib
from typing import Any, cast
from unittest.mock import MagicMock, patch
import zlib
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ValidationError
import pytest

from pyicloud.common.cloudkit import (
    CKAssetToken,
    CKErrorItem,
    CKLookupRequest,
    CKLookupResponse,
    CKModifyOperation,
    CKModifyRequest,
    CKModifyResponse,
    CKQueryResponse,
    CKRecord,
    CKTombstoneRecord,
    CKWriteRecord,
    CKZoneChangesRequest,
    CKZoneChangesResponse,
    CKZoneChangesZone,
    CKZoneChangesZoneReq,
    CKZoneID,
    CKZoneIDReq,
    CKZoneListResponse,
    CKZoneListZone,
)
from pyicloud.common.cloudkit.base import resolve_cloudkit_validation_extra
from pyicloud.common.cloudkit.models import CKStringListField
from pyicloud.services.reminders._mappers import RemindersRecordMapper
from pyicloud.services.reminders._protocol import (
    CRDTDecodeError,
)
from pyicloud.services.reminders._protocol import (
    _decode_crdt_document as decode_crdt_document,
)
from pyicloud.services.reminders._protocol import (
    _decode_nsdatecomponents as decode_date_components,
)
from pyicloud.services.reminders._protocol import (
    _encode_crdt_document as encode_crdt_document,
)
from pyicloud.services.reminders._protocol import (
    _generate_resolution_token_map as generate_resolution_token_map,
)
from pyicloud.services.reminders._reads import RemindersReadAPI
from pyicloud.services.reminders._writes import _due_date_nonce
from pyicloud.services.reminders.client import (
    CloudKitRemindersClient,
    RemindersApiError,
    RemindersAuthError,
)
from pyicloud.services.reminders.models import (
    Alarm,
    AlarmWithTrigger,
    DateComponents,
    DateTrigger,
    EarlyReminder,
    EarlyReminderUnit,
    Hashtag,
    ImageAttachment,
    ListRemindersResult,
    LocationTrigger,
    Proximity,
    RecurrenceDayOfWeek,
    RecurrenceFrequency,
    RecurrenceRule,
    Reminder,
    ReminderChangeEvent,
    RemindersList,
    URLAttachment,
    VehicleTrigger,
)
from pyicloud.services.reminders.protobuf import (
    reminders_pb2,
    versioned_document_pb2,
)
from pyicloud.services.reminders.service import RemindersService
from tests.fixture_loader import load_fixture


def load_reminders_fixture(name: str) -> dict[str, Any]:
    """Load a synthetic Reminders CloudKit fixture."""
    return cast(dict[str, Any], load_fixture("reminders", name))


DATE_TRIGGER_FIXTURE = "reminders_query_alarm_date_trigger_response.json"


def _fixture_records(name: str) -> dict[str, dict[str, Any]]:
    """Index a Reminders query fixture by record name."""
    return {
        cast(str, record["recordName"]): cast(dict[str, Any], record)
        for record in load_reminders_fixture(name)["records"]
    }


def _date_components_data() -> str:
    """Return the archived NSDateComponents blob from the date trigger fixture."""
    trigger = _fixture_records(DATE_TRIGGER_FIXTURE)["AlarmTrigger/TRIG-DATE"]
    return cast(str, trigger["fields"]["DateComponentsData"]["value"])


# ---------------------------------------------------------------------------
# Fixture: a stubbed RemindersService (no network, just parsing)
# ---------------------------------------------------------------------------


@pytest.fixture
def service() -> RemindersService:
    """Create a RemindersService with parsing methods but no network."""
    svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
    svc._raw = MagicMock()
    return svc


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ck_record(
    record_type: str, record_name: str, fields: dict[str, Any], **extra: Any
) -> CKRecord:
    """Build a CKRecord from a raw dict, same as CloudKit JSON on the wire."""
    raw = {
        "recordName": record_name,
        "recordType": record_type,
        "fields": fields,
        **extra,
    }
    return CKRecord.model_validate(raw)


# ---------------------------------------------------------------------------
# Programmatically generated CRDT test blobs
# (versioned_document.Document -> topotext.String -> zlib -> base64)
# ---------------------------------------------------------------------------


def _make_crdt_blob(text: str) -> str:
    """Build a valid reminders CRDT blob: protobuf -> zlib -> base64 string."""
    s = reminders_pb2.String()  # type: ignore[attr-defined]
    s.string = text

    version = versioned_document_pb2.Version()  # type: ignore[attr-defined]
    version.serializationVersion = 0
    version.minimumSupportedVersion = 0
    version.data = s.SerializeToString()

    doc = versioned_document_pb2.Document()  # type: ignore[attr-defined]
    doc.serializationVersion = 0
    doc.version.append(version)

    compressed = zlib.compress(doc.SerializeToString())
    return base64.b64encode(compressed).decode("ascii")


def _make_crdt_version_bytes(text: str) -> bytes:
    """Build the raw, uncompressed versioned_document.Version payload."""
    s = reminders_pb2.String()  # type: ignore[attr-defined]
    s.string = text

    version = versioned_document_pb2.Version()  # type: ignore[attr-defined]
    version.serializationVersion = 0
    version.minimumSupportedVersion = 0
    version.data = s.SerializeToString()
    return cast(bytes, version.SerializeToString())


# Pre-built samples for test use
TITLE_DOC_SAMPLES = {
    "Message Benno": _make_crdt_blob("Message Benno"),
    "PRISE EN CHARGE": _make_crdt_blob("PRISE EN CHARGE"),
    "Cancel Hoess": _make_crdt_blob("Cancel Hoess"),
}


def test_reminder_domain_models_are_pydantic_and_mutable() -> None:
    """Reminder domain models are pydantic-backed and mutable."""
    reminder = Reminder(id="Reminder/A", list_id="List/A", title="A")

    assert reminder.model_dump()["id"] == "Reminder/A"
    reminder.deleted = True
    assert reminder.deleted is True
    with pytest.raises(ValidationError):
        reminder.priority = cast(Any, "high")
    reminder.priority = 3
    assert reminder.priority == 3
    with pytest.raises(ValidationError):
        Reminder.model_validate({
            "id": "Reminder/B",
            "list_id": "List/B",
            "title": "B",
            "unexpected": True,
        })


def test_list_result_models_are_frozen() -> None:
    """ListRemindersResult models are frozen."""
    result = ListRemindersResult(
        reminders=[],
        alarms={},
        triggers={},
        attachments={},
        hashtags={},
        recurrence_rules={},
    )

    with pytest.raises(ValidationError):
        result.reminders = []


def test_location_trigger_radius_must_be_non_negative() -> None:
    """Location trigger radius is validated as non-negative."""
    trigger = LocationTrigger(id="AlarmTrigger/A", alarm_id="Alarm/A")

    with pytest.raises(ValidationError):
        trigger.radius = -10.0


def test_image_attachment_dimensions_and_size_must_be_non_negative() -> None:
    """Image attachment size and dimensions are validated as non-negative."""
    attachment = ImageAttachment(id="Attachment/A", reminder_id="Reminder/A")

    with pytest.raises(ValidationError):
        attachment.file_size = -1
    with pytest.raises(ValidationError):
        attachment.width = -1
    with pytest.raises(ValidationError):
        attachment.height = -1


def test_recurrence_rule_domain_constraints_are_enforced() -> None:
    """Recurrence rule domain constraints are enforced."""
    rule = RecurrenceRule(id="RecurrenceRule/A", reminder_id="Reminder/A")

    with pytest.raises(ValidationError):
        rule.interval = 0
    with pytest.raises(ValidationError):
        rule.occurrence_count = -1
    with pytest.raises(ValidationError):
        rule.first_day_of_week = 7


def test_protocol_crdt_round_trip() -> None:
    """CRDT documents round-trip through encode and decode."""
    encoded = encode_crdt_document("Round trip")

    assert isinstance(encoded, str)
    assert decode_crdt_document(encoded) == "Round trip"


def _decode_crdt_structure(encoded: str) -> Any:
    document = versioned_document_pb2.Document()  # type: ignore[attr-defined]
    document.ParseFromString(zlib.decompress(base64.b64decode(encoded)))
    value = reminders_pb2.String()  # type: ignore[attr-defined]
    value.ParseFromString(document.version[0].data)
    return value


@pytest.mark.parametrize(
    ("text", "expected_length"),
    [
        ("Round trip", 10),
        ("coffee ☕", 8),
        ("rocket 🚀", 9),
        ("🚀🚀", 4),
    ],
)
def test_protocol_crdt_declares_utf16_lengths(text: str, expected_length: int) -> None:
    """CRDT documents declare UTF-16 lengths for substrings and attribute runs."""
    value = _decode_crdt_structure(encode_crdt_document(text))

    assert expected_length == len(text.encode("utf-16-le")) // 2
    assert [s.length for s in value.substring if s.length] == [expected_length]
    assert [a.length for a in value.attributeRun] == [expected_length]
    assert [
        replica.clock
        for clock in value.timestamp.clock
        for replica in clock.replicaClock
    ] == [expected_length, 1]


def test_protocol_resolution_token_map_structure() -> None:
    """Resolution token maps have the expected structure."""
    payload = json.loads(generate_resolution_token_map(["titleDocument", "completed"]))

    assert set(payload.keys()) == {"map"}
    assert set(payload["map"].keys()) == {"titleDocument", "completed"}
    for token in payload["map"].values():
        assert token["counter"] == 1
        assert isinstance(token["modificationTime"], float)
        assert isinstance(token["replicaID"], str)
        assert token["replicaID"]


def test_mapper_asset_backed_list_membership_download() -> None:
    """Asset-backed list membership is downloaded and parsed."""
    raw = MagicMock()
    raw.download_asset_bytes.return_value = b'["REM-3","Reminder/REM-4"]'
    mapper = RemindersRecordMapper(lambda: raw, logging.getLogger(__name__))
    rec = _ck_record(
        "List",
        "List/LIST-ASSET",
        {
            "Name": {"type": "STRING", "value": "Asset-backed"},
            "ReminderIDsAsset": {
                "type": "ASSETID",
                "value": {
                    "fileChecksum": "abc123",
                    "size": 2,
                    "wrappingKey": "key",
                    "downloadURL": "https://example.test/reminder_ids",
                    "referenceChecksum": "ref",
                    "signature": "sig",
                },
            },
        },
    )

    lst = mapper.record_to_list(rec)

    assert lst.reminder_ids == ["REM-3", "REM-4"]
    raw.download_asset_bytes.assert_called_once_with(
        "https://example.test/reminder_ids"
    )


def test_cloudkit_client_uses_bounded_timeouts() -> None:
    """CloudKit client uses bounded connect and read timeouts."""
    session = MagicMock()
    session.post.return_value = MagicMock(
        status_code=200,
        json=lambda: load_reminders_fixture("reminders_lookup_account_response.json"),
    )
    session.get.return_value = MagicMock(status_code=200, content=b"asset-bytes")
    client = CloudKitRemindersClient("https://ckdatabasews.icloud.com", session, {})

    client.lookup(["Reminder/1"], CKZoneIDReq(zoneName="Reminders"))
    client.download_asset_bytes("https://example.test/asset")

    assert session.post.call_args.kwargs["timeout"] == (10.0, 60.0)
    assert session.get.call_args.kwargs["timeout"] == (10.0, 60.0)


def test_resolve_cloudkit_validation_extra_honors_explicit_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit validation extra override beats the environment variable."""
    monkeypatch.setenv("PYICLOUD_CK_EXTRA", "forbid")

    assert resolve_cloudkit_validation_extra("allow") == "allow"


def test_reminders_client_allows_unexpected_fields_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reminders client allows unexpected fields by default."""
    monkeypatch.delenv("PYICLOUD_CK_EXTRA", raising=False)
    session = MagicMock()
    payload = {
        **load_reminders_fixture("reminders_lookup_account_response.json"),
        "unexpectedTopLevel": {"present": True},
    }
    session.post.return_value = MagicMock(
        status_code=200,
        json=lambda: payload,
    )
    client = CloudKitRemindersClient("https://example.com", session, {})

    response = client.lookup(["Reminder/1"], CKZoneIDReq(zoneName="Reminders"))

    assert isinstance(response, CKLookupResponse)
    extra = response.model_extra
    assert extra is not None
    assert extra["unexpectedTopLevel"] == {"present": True}


def test_reminders_client_strict_mode_wraps_validation_error() -> None:
    """Strict mode wraps validation errors as a RemindersApiError."""
    session = MagicMock()
    payload = {
        **load_reminders_fixture("reminders_lookup_account_response.json"),
        "unexpectedTopLevel": {"present": True},
    }
    session.post.return_value = MagicMock(status_code=200, json=lambda: payload)
    client = CloudKitRemindersClient(
        "https://example.com",
        session,
        {},
        validation_extra="forbid",
    )

    reminder_ids = ["Reminder/1"]
    zone = CKZoneIDReq(zoneName="Reminders")

    with pytest.raises(
        RemindersApiError, match="Lookup response validation failed"
    ) as excinfo:
        client.lookup(reminder_ids, zone)

    assert excinfo.value.payload == payload
    assert isinstance(excinfo.value.__cause__, ValidationError)


def test_reminders_client_preserves_429_as_api_error() -> None:
    """A 429 response is preserved as a RemindersApiError."""
    session = MagicMock()
    payload = {"reason": "rate limited"}
    session.post.return_value = MagicMock(status_code=429, json=lambda: payload)
    client = CloudKitRemindersClient("https://example.com", session, {})

    reminder_ids = ["Reminder/1"]
    zone = CKZoneIDReq(zoneName="Reminders")

    with pytest.raises(RemindersApiError, match="HTTP 429") as excinfo:
        client.lookup(reminder_ids, zone)

    assert excinfo.value.payload == payload


def test_reminders_client_current_sync_token_uses_query_sync_token() -> None:
    """Current sync token is retrieved via a query sync token."""
    session = MagicMock()
    session.post.return_value = MagicMock(
        status_code=200,
        json=lambda: load_reminders_fixture(
            "reminders_current_sync_token_query_response.json"
        ),
    )
    client = CloudKitRemindersClient("https://example.com", session, {})

    token = client.current_sync_token(zone_id=CKZoneIDReq(zoneName="Reminders"))

    assert token == "reminders-current-sync-token-fixture"
    query_payload = session.post.call_args.kwargs["json"]
    assert query_payload["query"]["recordType"] == "reminderList"
    assert query_payload["resultsLimit"] == 1


def test_reminders_client_current_sync_token_returns_none_when_missing() -> None:
    """Current sync token returns None when no token is present."""
    session = MagicMock()
    session.post.return_value = MagicMock(
        status_code=200,
        json=lambda: {"records": []},
    )
    client = CloudKitRemindersClient("https://example.com", session, {})

    token = client.current_sync_token(zone_id=CKZoneIDReq(zoneName="Reminders"))

    assert token is None


def test_reminders_service_passes_through_validation_override() -> None:
    """RemindersService passes the validation override through to the client."""
    service = RemindersService(
        "https://example.com",
        MagicMock(),
        {},
        cloudkit_validation_extra="ignore",
    )

    assert service._raw._validation_extra == "ignore"


# ---------------------------------------------------------------------------
# Tests: _decode_crdt_document
# ---------------------------------------------------------------------------


class TestDecodeCrdtDocument:
    """Test the shared CRDT document decoder."""

    def test_decode_message_benno(self, service: RemindersService) -> None:
        """Decoding the Message Benno title document works."""
        result = service._decode_crdt_document(TITLE_DOC_SAMPLES["Message Benno"])
        assert result == "Message Benno"

    def test_decode_prise_en_charge(self, service: RemindersService) -> None:
        """Decoding the PRISE EN CHARGE title document works."""
        result = service._decode_crdt_document(TITLE_DOC_SAMPLES["PRISE EN CHARGE"])
        assert result == "PRISE EN CHARGE"

    def test_decode_cancel_hoess(self, service: RemindersService) -> None:
        """Decoding the Cancel Hoess title document works."""
        result = service._decode_crdt_document(TITLE_DOC_SAMPLES["Cancel Hoess"])
        assert result == "Cancel Hoess"

    def test_decode_empty_raises(self, service: RemindersService) -> None:
        """Decoding an empty CRDT document raises CRDTDecodeError."""
        with pytest.raises(CRDTDecodeError, match="Unable to decode CRDT document"):
            service._decode_crdt_document("")

    def test_decode_malformed_base64_raises(self, service: RemindersService) -> None:
        """Decoding malformed base64 raises CRDTDecodeError."""
        with pytest.raises(
            CRDTDecodeError, match="Invalid base64-encoded CRDT document"
        ):
            service._decode_crdt_document("!!!not-base64!!!")

    def test_decode_bytes_input(self, service: RemindersService) -> None:
        """Accept raw bytes as well as base64 string."""
        raw = base64.b64decode(TITLE_DOC_SAMPLES["Message Benno"])
        result = service._decode_crdt_document(raw)
        assert result == "Message Benno"

    def test_decode_uncompressed_version_bytes(self, service: RemindersService) -> None:
        """Decoding raw uncompressed version bytes works."""
        raw = _make_crdt_version_bytes("Buy groceries")

        result = service._decode_crdt_document(raw)

        assert result == "Buy groceries"


# ---------------------------------------------------------------------------
# Tests: _record_to_reminder
# ---------------------------------------------------------------------------


class TestRecordToReminder:
    """Test parsing a Reminder CKRecord."""

    def test_basic_reminder(self, service: RemindersService) -> None:
        """Parsing a basic Reminder record works."""
        rec = _ck_record(
            "Reminder",
            "REM-001",
            {
                "TitleDocument": {
                    "type": "ENCRYPTED_BYTES",
                    "value": TITLE_DOC_SAMPLES["Message Benno"],
                },
                "List": {
                    "type": "REFERENCE",
                    "value": {"recordName": "LIST-001", "action": "VALIDATE"},
                },
                "Priority": {"type": "INT64", "value": 0},
                "Completed": {"type": "INT64", "value": 0},
                "Flagged": {"type": "INT64", "value": 0},
                "AllDay": {"type": "INT64", "value": 0},
                "Deleted": {"type": "INT64", "value": 0},
            },
        )
        r = service._record_to_reminder(rec)

        assert isinstance(r, Reminder)
        assert r.id == "REM-001"
        assert r.title == "Message Benno"
        assert r.list_id == "LIST-001"
        assert r.priority == 0
        assert r.completed is False
        assert r.flagged is False
        assert r.all_day is False
        assert r.deleted is False
        assert r.alarm_ids == []
        assert r.hashtag_ids == []

    def test_reminder_with_all_fields(self, service: RemindersService) -> None:
        """Parsing a fully populated Reminder record works."""
        completion_date = datetime(2024, 12, 29, tzinfo=timezone.utc)
        created = datetime(2024, 12, 28, tzinfo=timezone.utc)
        modified = datetime(2024, 12, 30, tzinfo=timezone.utc)
        rec = _ck_record(
            "Reminder",
            "REM-002",
            {
                "TitleDocument": {
                    "type": "ENCRYPTED_BYTES",
                    "value": TITLE_DOC_SAMPLES["PRISE EN CHARGE"],
                },
                "NotesDocument": {
                    "type": "ENCRYPTED_BYTES",
                    "value": TITLE_DOC_SAMPLES["Cancel Hoess"],
                },
                "List": {
                    "type": "REFERENCE",
                    "value": {"recordName": "LIST-002", "action": "VALIDATE"},
                },
                "Priority": {"type": "INT64", "value": 1},
                "Completed": {"type": "INT64", "value": 1},
                "Flagged": {"type": "INT64", "value": 1},
                "AllDay": {"type": "INT64", "value": 1},
                "Deleted": {"type": "INT64", "value": 0},
                "TimeZone": {"type": "STRING", "value": "Europe/Paris"},
                "DueDate": {"type": "TIMESTAMP", "value": 1735488000000},
                "StartDate": {"type": "TIMESTAMP", "value": 1735488000000},
                "CompletionDate": {
                    "type": "TIMESTAMP",
                    "value": int(completion_date.timestamp() * 1000),
                },
                "CreationDate": {
                    "type": "TIMESTAMP",
                    "value": int(created.timestamp() * 1000),
                },
                "LastModifiedDate": {
                    "type": "TIMESTAMP",
                    "value": int(modified.timestamp() * 1000),
                },
                "AlarmIDs": {"type": "STRING_LIST", "value": ["alarm-1", "alarm-2"]},
                "HashtagIDs": {"type": "STRING_LIST", "value": ["hashtag-1"]},
                "AttachmentIDs": {"type": "STRING_LIST", "value": ["attach-1"]},
            },
        )
        r = service._record_to_reminder(rec)

        assert r.title == "PRISE EN CHARGE"
        assert r.desc == "Cancel Hoess"
        assert r.priority == 1
        assert r.completed is True
        assert r.flagged is True
        assert r.all_day is True
        assert r.time_zone == "Europe/Paris"
        assert r.due_date is not None
        assert r.completed_date == completion_date
        assert r.created == created
        assert r.modified == modified
        assert r.alarm_ids == ["alarm-1", "alarm-2"]
        assert r.hashtag_ids == ["hashtag-1"]
        assert r.attachment_ids == ["attach-1"]

    def test_reminder_malformed_title_document_marks_failed_decode(
        self, service: RemindersService
    ) -> None:
        """A malformed title document marks the reminder as unsafe to update."""
        rec = _ck_record(
            "Reminder",
            "REM-BAD-TITLE",
            {
                "TitleDocument": {
                    "type": "ENCRYPTED_BYTES",
                    "value": base64.b64encode(b"not-a-crdt").decode("ascii"),
                },
                "List": {
                    "type": "REFERENCE",
                    "value": {"recordName": "LIST-001", "action": "VALIDATE"},
                },
            },
        )

        reminder = service._record_to_reminder(rec)

        assert reminder.title == ""
        assert reminder.undecodable_text_fields == ("TitleDocument",)

    def test_reminder_falls_back_to_record_audit_timestamps(
        self, service: RemindersService
    ) -> None:
        """Record audit timestamps are used when field timestamps are absent."""
        created = datetime(2024, 12, 28, tzinfo=timezone.utc)
        modified = datetime(2024, 12, 30, tzinfo=timezone.utc)
        rec = _ck_record(
            "Reminder",
            "REM-003",
            {
                "List": {
                    "type": "REFERENCE",
                    "value": {"recordName": "LIST-003", "action": "VALIDATE"},
                },
                "Completed": {"type": "INT64", "value": 0},
                "Priority": {"type": "INT64", "value": 0},
                "Flagged": {"type": "INT64", "value": 0},
                "AllDay": {"type": "INT64", "value": 0},
                "Deleted": {"type": "INT64", "value": 0},
            },
            created={"timestamp": int(created.timestamp() * 1000)},
            modified={"timestamp": int(modified.timestamp() * 1000)},
        )

        reminder = service._record_to_reminder(rec)
        assert reminder.created == created
        assert reminder.modified == modified

    def test_reminder_with_uncompressed_version_bytes_documents(
        self, service: RemindersService
    ) -> None:
        """Uncompressed version-bytes documents are decoded."""
        rec = _ck_record(
            "Reminder",
            "REM-003B",
            {
                "TitleDocument": {
                    "type": "ENCRYPTED_BYTES",
                    "value": base64.b64encode(
                        _make_crdt_version_bytes("Buy groceries")
                    ).decode("ascii"),
                },
                "NotesDocument": {
                    "type": "ENCRYPTED_BYTES",
                    "value": base64.b64encode(
                        _make_crdt_version_bytes("Milk, Eggs")
                    ).decode("ascii"),
                },
                "List": {
                    "type": "REFERENCE",
                    "value": {"recordName": "LIST-003B", "action": "VALIDATE"},
                },
            },
        )

        reminder = service._record_to_reminder(rec)

        assert reminder.title == "Buy groceries"
        assert reminder.desc == "Milk, Eggs"

    def test_subtask_reminder(self, service: RemindersService) -> None:
        """Subtask reminders have a ParentReminder REFERENCE."""
        rec = _ck_record(
            "Reminder",
            "REM-SUBTASK",
            {
                "TitleDocument": {
                    "type": "ENCRYPTED_BYTES",
                    "value": TITLE_DOC_SAMPLES["Cancel Hoess"],
                },
                "List": {
                    "type": "REFERENCE",
                    "value": {"recordName": "LIST-001"},
                },
                "ParentReminder": {
                    "type": "REFERENCE",
                    "value": {"recordName": "REM-PARENT", "action": "VALIDATE"},
                },
                "Priority": {"type": "INT64", "value": 0},
                "Completed": {"type": "INT64", "value": 0},
                "Flagged": {"type": "INT64", "value": 0},
                "AllDay": {"type": "INT64", "value": 0},
                "Deleted": {"type": "INT64", "value": 0},
            },
        )
        r = service._record_to_reminder(rec)

        assert r.id == "REM-SUBTASK"
        assert r.parent_reminder_id == "REM-PARENT"
        assert r.title == "Cancel Hoess"


# ---------------------------------------------------------------------------
# Tests: _record_to_list
# ---------------------------------------------------------------------------


class TestRecordToList:
    """Test parsing a List CKRecord."""

    def test_basic_list(self, service: RemindersService) -> None:
        """Parsing a basic List record works."""
        rec = _ck_record(
            "List",
            "LIST-001",
            {
                "Name": {"type": "STRING", "value": "pyicloud"},
                "Color": {"type": "STRING", "value": "#FF6600"},
                "IsGroup": {"type": "INT64", "value": 0},
            },
        )
        lst = service._record_to_list(rec)

        assert isinstance(lst, RemindersList)
        assert lst.id == "LIST-001"
        assert lst.title == "pyicloud"
        assert lst.color == "#FF6600"
        assert lst.count == 0
        assert lst.is_group is False
        assert lst.deleted is False

    def test_deleted_list(self, service: RemindersService) -> None:
        """A deleted list keeps its tombstone in the zone; expose the flag."""
        rec = _ck_record(
            "List",
            "LIST-003",
            {
                "Name": {"type": "STRING", "value": "Old list"},
                "Deleted": {"type": "INT64", "value": 1},
            },
        )
        lst = service._record_to_list(rec)

        assert lst.deleted is True

    def test_fixture_list_query_record(self, service: RemindersService) -> None:
        """Parsing a fixture List query record works."""
        response = CKQueryResponse.model_validate(
            load_reminders_fixture("reminders_query_lists_response.json")
        )

        record = response.records[0]
        assert isinstance(record, CKRecord)
        lst = service._record_to_list(record)

        assert lst.id == "List/LIST-A"
        assert lst.title == "Synthetic List"
        assert lst.count == 1
        assert lst.reminder_ids == ["REM-FIXTURE"]

    def test_list_untitled(self, service: RemindersService) -> None:
        """A list without a name falls back to Untitled."""
        rec = _ck_record("List", "LIST-002", {})
        lst = service._record_to_list(rec)
        assert lst.title == "Untitled"
        assert lst.count == 0

    def test_list_parses_inline_reminder_ids_json(
        self, service: RemindersService
    ) -> None:
        """Inline JSON ReminderIDs are parsed into reminder_ids."""
        rec = _ck_record(
            "List",
            "LIST-003",
            {
                "ReminderIDs": {
                    "type": "STRING",
                    "value": '["REM-1","Reminder/REM-2"]',
                }
            },
        )

        lst = service._record_to_list(rec)
        assert lst.reminder_ids == ["REM-1", "REM-2"]
        assert lst.count == 2

    def test_list_falls_back_to_reminder_ids_length_when_count_missing(
        self, service: RemindersService
    ) -> None:
        """Count falls back to the reminder IDs length when missing."""
        rec = _ck_record(
            "List",
            "LIST-003A",
            {
                "ReminderIDs": {
                    "type": "STRING",
                    "value": '["REM-1","Reminder/REM-2","REM-3"]',
                }
            },
        )

        lst = service._record_to_list(rec)
        assert lst.reminder_ids == ["REM-1", "REM-2", "REM-3"]
        assert lst.count == 3

    def test_list_falls_back_to_reminder_ids_length_when_count_is_zero(
        self, service: RemindersService
    ) -> None:
        """Count falls back to the reminder IDs length when zero."""
        rec = _ck_record(
            "List",
            "LIST-003B",
            {
                "Count": {"type": "INT64", "value": 0},
                "ReminderIDs": {
                    "type": "STRING",
                    "value": '["REM-1","Reminder/REM-2"]',
                },
            },
        )

        lst = service._record_to_list(rec)
        assert lst.reminder_ids == ["REM-1", "REM-2"]
        assert lst.count == 2

    def test_list_count_ignores_stale_count_field(
        self, service: RemindersService
    ) -> None:
        """A stale server Count must not override the live membership size."""
        rec = _ck_record(
            "List",
            "LIST-003C",
            {
                "Count": {"type": "INT64", "value": 7},
                "ReminderIDs": {
                    "type": "STRING",
                    "value": '["REM-1","REM-2","REM-3"]',
                },
            },
        )

        lst = service._record_to_list(rec)
        assert lst.reminder_ids == ["REM-1", "REM-2", "REM-3"]
        assert lst.count == 3

    def test_list_parses_asset_backed_reminder_ids_from_downloaded_data(
        self, service: RemindersService
    ) -> None:
        """Asset-backed reminder IDs are parsed from downloaded data."""
        payload = base64.b64encode(b'["REM-1","Reminder/REM-2"]').decode("ascii")
        rec = _ck_record(
            "List",
            "LIST-004",
            {
                "ReminderIDsAsset": {
                    "type": "ASSET",
                    "value": {"downloadedData": payload},
                }
            },
        )

        lst = service._record_to_list(rec)
        assert lst.reminder_ids == ["REM-1", "REM-2"]
        assert lst.count == 2
        raw = cast(MagicMock, service._raw)
        raw.download_asset_bytes.assert_not_called()

    def test_list_parses_asset_backed_reminder_ids_from_download_url(
        self, service: RemindersService
    ) -> None:
        """Asset-backed reminder IDs are fetched and parsed from a download URL."""
        raw = cast(MagicMock, service._raw)
        raw.download_asset_bytes.return_value = b'["REM-3","Reminder/REM-4"]'
        rec = _ck_record(
            "List",
            "LIST-005",
            {
                "ReminderIDsAsset": {
                    "type": "ASSET",
                    "value": {"downloadURL": "https://example.com/reminder-ids.json"},
                }
            },
        )

        lst = service._record_to_list(rec)
        assert lst.reminder_ids == ["REM-3", "REM-4"]
        assert lst.count == 2
        raw.download_asset_bytes.assert_called_once_with(
            "https://example.com/reminder-ids.json"
        )

    @pytest.mark.parametrize(
        ("asset_value", "download_side_effect"),
        [
            (
                {"downloadedData": base64.b64encode(b"{bad json").decode("ascii")},
                None,
            ),
            (
                {"downloadURL": "https://example.com/reminder-ids.json"},
                RemindersApiError("download failed"),
            ),
        ],
    )
    def test_list_asset_failures_raise(
        self,
        service: RemindersService,
        asset_value: dict[str, Any],
        download_side_effect: RemindersApiError | None,
    ) -> None:
        """Asset failures raise a RemindersApiError."""
        raw = cast(MagicMock, service._raw)
        if download_side_effect is not None:
            raw.download_asset_bytes.side_effect = download_side_effect

        rec = _ck_record(
            "List",
            "LIST-006",
            {
                "ReminderIDsAsset": {
                    "type": "ASSET",
                    "value": asset_value,
                }
            },
        )

        with pytest.raises(RemindersApiError):
            service._record_to_list(rec)


# ---------------------------------------------------------------------------
# Tests: _record_to_alarm
# ---------------------------------------------------------------------------


class TestRecordToAlarm:
    """Test parsing an Alarm CKRecord."""

    def test_alarm(self, service: RemindersService) -> None:
        """Parsing an Alarm record works."""
        rec = _ck_record(
            "Alarm",
            "Alarm/ALARM-001",
            {
                "AlarmUID": {"type": "STRING", "value": "ALARM-001"},
                "Reminder": {
                    "type": "REFERENCE",
                    "value": {"recordName": "REM-001", "action": "VALIDATE"},
                },
                "TriggerID": {"type": "STRING", "value": "TRIGGER-001"},
                "Deleted": {"type": "INT64", "value": 0},
            },
        )
        a = service._record_to_alarm(rec)

        assert isinstance(a, Alarm)
        assert a.id == "Alarm/ALARM-001"
        assert a.alarm_uid == "ALARM-001"
        assert a.reminder_id == "REM-001"
        assert a.trigger_id == "TRIGGER-001"


# ---------------------------------------------------------------------------
# Tests: _record_to_alarm_trigger
# ---------------------------------------------------------------------------


class TestRecordToAlarmTrigger:
    """Test parsing supported AlarmTrigger CKRecords."""

    def test_location_trigger(self, service: RemindersService) -> None:
        """Parsing a Location alarm trigger works."""
        rec = _ck_record(
            "AlarmTrigger",
            "AlarmTrigger/TRIG-001",
            {
                "Type": {"type": "STRING", "value": "Location"},
                "Title": {"type": "STRING", "value": "Paris"},
                "Address": {"type": "STRING", "value": "Paris, France"},
                "Latitude": {"type": "DOUBLE", "value": 48.8567879},
                "Longitude": {"type": "DOUBLE", "value": 2.3510768},
                "Radius": {"type": "DOUBLE", "value": 8972.70},
                "Proximity": {"type": "INT64", "value": 1},
                "LocationUID": {"type": "STRING", "value": "LOC-UUID-001"},
                "Alarm": {
                    "type": "REFERENCE",
                    "value": {"recordName": "Alarm/ALARM-001", "action": "VALIDATE"},
                },
            },
        )
        t = service._record_to_alarm_trigger(rec)

        assert isinstance(t, LocationTrigger)
        assert t.title == "Paris"
        assert t.address == "Paris, France"
        assert abs(t.latitude - 48.8567879) < 0.0001
        assert abs(t.longitude - 2.3510768) < 0.0001
        assert abs(t.radius - 8972.70) < 0.1
        assert t.proximity == Proximity.ARRIVING
        assert t.alarm_id == "Alarm/ALARM-001"

    def test_location_trigger_leaving(self, service: RemindersService) -> None:
        """A leaving proximity trigger is parsed correctly."""
        rec = _ck_record(
            "AlarmTrigger",
            "AlarmTrigger/TRIG-002",
            {
                "Type": {"type": "STRING", "value": "Location"},
                "Title": {"type": "STRING", "value": "Home"},
                "Proximity": {"type": "INT64", "value": 2},
                "Alarm": {
                    "type": "REFERENCE",
                    "value": {"recordName": "Alarm/ALARM-002"},
                },
            },
        )
        t = service._record_to_alarm_trigger(rec)

        assert isinstance(t, LocationTrigger)
        assert t.proximity == Proximity.LEAVING

    def test_date_trigger(self, service: RemindersService) -> None:
        """A Date trigger is parsed with decoded components and its alarm link."""
        rec = _ck_record(
            "AlarmTrigger",
            "AlarmTrigger/TRIG-DATE",
            {
                "Type": {"type": "STRING", "value": "Date"},
                "DateComponentsData": {
                    "type": "BYTES",
                    "value": _date_components_data(),
                },
                "Alarm": {
                    "type": "REFERENCE",
                    "value": {"recordName": "Alarm/ALARM-DATE", "action": "VALIDATE"},
                },
            },
        )
        t = service._record_to_alarm_trigger(rec)

        assert isinstance(t, DateTrigger)
        assert t.id == "AlarmTrigger/TRIG-DATE"
        assert t.alarm_id == "Alarm/ALARM-DATE"
        assert t.date_components is not None
        assert t.date_components.year == 2026
        assert t.date_components.month == 10
        assert t.date_components.day == 9
        assert t.date_components.hour == 9
        assert t.date_components.minute == 30
        assert t.date_components.second == 0
        assert t.date_components.time_zone == "America/Los_Angeles"

    def test_date_trigger_without_components(self, service: RemindersService) -> None:
        """A Date trigger without a components blob is still retained."""
        rec = _ck_record(
            "AlarmTrigger",
            "AlarmTrigger/TRIG-DATE-EMPTY",
            {
                "Type": {"type": "STRING", "value": "Date"},
                "Alarm": {
                    "type": "REFERENCE",
                    "value": {"recordName": "Alarm/ALARM-DATE"},
                },
            },
        )
        t = service._record_to_alarm_trigger(rec)

        assert isinstance(t, DateTrigger)
        assert t.date_components is None
        assert t.alarm_id == "Alarm/ALARM-DATE"

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param(b"not-an-archive", id="binary-garbage"),
            pytest.param(b"<?xml version='1.0'?><plist><dict>", id="truncated-xml"),
            pytest.param(
                b'{"nested":' + b"[" * 2000 + b"]" * 2000 + b"}",
                id="deeply-nested-json",
            ),
        ],
    )
    def test_date_trigger_with_malformed_components(
        self, service: RemindersService, payload: bytes
    ) -> None:
        """An undecodable components blob yields a trigger without components."""
        rec = _ck_record(
            "AlarmTrigger",
            "AlarmTrigger/TRIG-DATE-BAD",
            {
                "Type": {"type": "STRING", "value": "Date"},
                "DateComponentsData": {
                    "type": "BYTES",
                    "value": base64.b64encode(payload).decode("ascii"),
                },
                "Alarm": {
                    "type": "REFERENCE",
                    "value": {"recordName": "Alarm/ALARM-DATE"},
                },
            },
        )
        t = service._record_to_alarm_trigger(rec)

        assert isinstance(t, DateTrigger)
        assert t.date_components is None

    def test_date_trigger_with_invalid_components(
        self, service: RemindersService
    ) -> None:
        """A parseable archive with an invalid component is retained safely."""
        archive = {
            "$version": 100000,
            "$archiver": "NSKeyedArchiver",
            "$top": {"root": plistlib.UID(1)},
            "$objects": [
                "$null",
                {
                    "$class": plistlib.UID(2),
                    "NS.year": "not-an-int",
                },
                {
                    "$classname": "NSDateComponents",
                    "$classes": ["NSDateComponents", "NSObject"],
                },
            ],
        }
        rec = _ck_record(
            "AlarmTrigger",
            "AlarmTrigger/TRIG-DATE-INVALID",
            {
                "Type": {"type": "STRING", "value": "Date"},
                "DateComponentsData": {
                    "type": "BYTES",
                    "value": base64.b64encode(
                        plistlib.dumps(archive, fmt=plistlib.PlistFormat.FMT_BINARY)
                    ).decode("ascii"),
                },
                "Alarm": {
                    "type": "REFERENCE",
                    "value": {"recordName": "Alarm/ALARM-DATE"},
                },
            },
        )
        t = service._record_to_alarm_trigger(rec)

        assert isinstance(t, DateTrigger)
        assert t.date_components is None

    def test_date_trigger_does_not_warn(
        self, service: RemindersService, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Reading a Date trigger never logs an unsupported-type warning."""
        rec = _ck_record(
            "AlarmTrigger",
            "AlarmTrigger/TRIG-DATE",
            {
                "Type": {"type": "STRING", "value": "Date"},
                "DateComponentsData": {
                    "type": "BYTES",
                    "value": _date_components_data(),
                },
                "Alarm": {
                    "type": "REFERENCE",
                    "value": {"recordName": "Alarm/ALARM-DATE"},
                },
            },
        )

        with caplog.at_level(logging.WARNING):
            service._record_to_alarm_trigger(rec)
            service._record_to_alarm_trigger(rec)

        assert "Unsupported AlarmTrigger" not in caplog.text

    def test_vehicle_trigger_preserves_event(
        self, service: RemindersService, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Vehicle triggers retain their event code without a warning."""
        rec = _ck_record(
            "AlarmTrigger",
            "AlarmTrigger/TRIG-003",
            {
                "Type": {"type": "STRING", "value": "Vehicle"},
                "Event": {"type": "INT64", "value": 1},
                "Alarm": {
                    "type": "REFERENCE",
                    "value": {"recordName": "Alarm/ALARM-003"},
                },
            },
        )
        with caplog.at_level(logging.WARNING):
            trigger = service._record_to_alarm_trigger(rec)

        assert isinstance(trigger, VehicleTrigger)
        assert trigger.trigger_type == "Vehicle"
        assert trigger.event == 1
        assert trigger.alarm_id == "Alarm/ALARM-003"
        assert not caplog.records

    def test_unknown_type_returns_none(self, service: RemindersService) -> None:
        """Unknown trigger types return None."""
        rec = _ck_record(
            "AlarmTrigger",
            "AlarmTrigger/TRIG-005",
            {
                "Type": {"type": "STRING", "value": "FutureTriggerType"},
                "Alarm": {
                    "type": "REFERENCE",
                    "value": {"recordName": "Alarm/ALARM-005"},
                },
            },
        )
        assert service._record_to_alarm_trigger(rec) is None

    def test_unknown_type_warns_once(
        self, service: RemindersService, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An unsupported type is logged once across repeated reads."""
        rec = _ck_record(
            "AlarmTrigger",
            "AlarmTrigger/TRIG-005",
            {
                "Type": {"type": "STRING", "value": "FutureTriggerType"},
                "Alarm": {
                    "type": "REFERENCE",
                    "value": {"recordName": "Alarm/ALARM-005"},
                },
            },
        )

        with caplog.at_level(logging.WARNING):
            service._record_to_alarm_trigger(rec)
            service._record_to_alarm_trigger(rec)
            service._record_to_alarm_trigger(rec)

        warnings = [
            record
            for record in caplog.records
            if "Unsupported AlarmTrigger" in record.getMessage()
        ]
        assert len(warnings) == 1


# ---------------------------------------------------------------------------
# Tests: _record_to_attachment
# ---------------------------------------------------------------------------


class TestRecordToAttachment:
    """Test parsing Attachment CKRecords (URL and Image)."""

    def test_url_attachment(self, service: RemindersService) -> None:
        """Parsing a URL attachment works."""
        rec = _ck_record(
            "Attachment",
            "Attachment/ATT-001",
            {
                "Type": {"type": "STRING", "value": "URL"},
                "URL": {"type": "STRING", "value": "https://discord.gg/CAGYSbyqYk"},
                "UTI": {"type": "STRING", "value": "public.url"},
                "Reminder": {
                    "type": "REFERENCE",
                    "value": {"recordName": "REM-URL", "action": "VALIDATE"},
                },
            },
        )
        att = service._record_to_attachment(rec)

        assert isinstance(att, URLAttachment)
        assert att.url == "https://discord.gg/CAGYSbyqYk"
        assert att.uti == "public.url"
        assert att.reminder_id == "REM-URL"

    def test_url_attachment_decodes_base64_payload(
        self, service: RemindersService
    ) -> None:
        """URL attachment values are base64-decoded."""
        encoded_url = base64.b64encode(b"https://discord.gg/CAGYSbyqYk").decode("ascii")
        rec = _ck_record(
            "Attachment",
            "Attachment/ATT-001B",
            {
                "Type": {"type": "STRING", "value": "URL"},
                "URL": {"type": "STRING", "value": encoded_url},
                "UTI": {"type": "STRING", "value": "public.url"},
                "Reminder": {
                    "type": "REFERENCE",
                    "value": {"recordName": "REM-URL", "action": "VALIDATE"},
                },
            },
        )

        att = service._record_to_attachment(rec)

        assert isinstance(att, URLAttachment)
        assert att.url == "https://discord.gg/CAGYSbyqYk"

    def test_url_attachment_falls_back_to_raw_invalid_payload(
        self, service: RemindersService
    ) -> None:
        """A non-base64 URL payload falls back to the raw value."""
        rec = _ck_record(
            "Attachment",
            "Attachment/ATT-001C",
            {
                "Type": {"type": "STRING", "value": "URL"},
                "URL": {"type": "STRING", "value": "not-base64-at-all"},
                "UTI": {"type": "STRING", "value": "public.url"},
                "Reminder": {
                    "type": "REFERENCE",
                    "value": {"recordName": "REM-URL", "action": "VALIDATE"},
                },
            },
        )

        att = service._record_to_attachment(rec)

        assert isinstance(att, URLAttachment)
        assert att.url == "not-base64-at-all"

    def test_image_attachment(self, service: RemindersService) -> None:
        """Parsing an Image attachment works."""
        rec = _ck_record(
            "Attachment",
            "Attachment/ATT-002",
            {
                "Type": {"type": "STRING", "value": "Image"},
                "FileAsset": {
                    "type": "ASSETID",
                    "value": {
                        "fileChecksum": "abc123",
                        "downloadURL": "https://cvws.icloud-content.com/photo.jpeg",
                        "size": 116261,
                    },
                },
                "FileName": {"type": "STRING", "value": "IMG_1234.jpeg"},
                "FileSize": {"type": "INT64", "value": 116261},
                "Width": {"type": "INT64", "value": 1164},
                "Height": {"type": "INT64", "value": 1248},
                "UTI": {"type": "STRING", "value": "public.jpeg"},
                "Reminder": {
                    "type": "REFERENCE",
                    "value": {"recordName": "REM-IMG", "action": "VALIDATE"},
                },
            },
        )
        att = service._record_to_attachment(rec)

        assert isinstance(att, ImageAttachment)
        assert att.filename == "IMG_1234.jpeg"
        assert att.file_size == 116261
        assert att.width == 1164
        assert att.height == 1248
        assert att.uti == "public.jpeg"
        assert att.reminder_id == "REM-IMG"
        assert "photo.jpeg" in att.file_asset_url

    def test_unknown_type_returns_none(self, service: RemindersService) -> None:
        """Unknown attachment types return None."""
        rec = _ck_record(
            "Attachment",
            "Attachment/ATT-003",
            {
                "Type": {"type": "STRING", "value": "UnknownType"},
                "Reminder": {
                    "type": "REFERENCE",
                    "value": {"recordName": "REM-X"},
                },
            },
        )
        assert service._record_to_attachment(rec) is None


# ---------------------------------------------------------------------------
# Tests: _record_to_hashtag
# ---------------------------------------------------------------------------


class TestRecordToHashtag:
    """Test parsing Hashtag CKRecords."""

    def test_hashtag(self, service: RemindersService) -> None:
        """Parsing a Hashtag record works."""
        rec = _ck_record(
            "Hashtag",
            "Hashtag/HASH-001",
            {
                "Name": {"type": "STRING", "value": "mytag1"},
                "Type": {"type": "INT64", "value": 0},
                "Reminder": {
                    "type": "REFERENCE",
                    "value": {"recordName": "REM-TAG", "action": "VALIDATE"},
                },
                "CreationDate": {"type": "TIMESTAMP", "value": 1735488000000},
                "Deleted": {"type": "INT64", "value": 0},
            },
        )
        h = service._record_to_hashtag(rec)

        assert isinstance(h, Hashtag)
        assert h.name == "mytag1"
        assert h.reminder_id == "REM-TAG"
        assert h.created is not None

    def test_hashtag_name_from_encrypted_bytes(self, service: RemindersService) -> None:
        """Hashtag names are decoded from encrypted bytes."""
        rec = _ck_record(
            "Hashtag",
            "Hashtag/HASH-002",
            {
                "Name": {
                    "type": "ENCRYPTED_BYTES",
                    "value": base64.b64encode(b"personal").decode("ascii"),
                },
                "Reminder": {
                    "type": "REFERENCE",
                    "value": {"recordName": "REM-TAG", "action": "VALIDATE"},
                },
            },
        )

        h = service._record_to_hashtag(rec)

        assert h.name == "personal"

    def test_hashtag_name_with_undecodable_bytes_does_not_crash(
        self, service: RemindersService
    ) -> None:
        """Undecodable hashtag name bytes do not crash parsing."""
        rec = _ck_record(
            "Hashtag",
            "Hashtag/HASH-003",
            {
                "Name": {
                    "type": "ENCRYPTED_BYTES",
                    "value": base64.b64encode(b"\xa7(\x9c\x96\x8b\x9d\xfa\xea").decode(
                        "ascii"
                    ),
                },
                "Reminder": {
                    "type": "REFERENCE",
                    "value": {"recordName": "REM-TAG", "action": "VALIDATE"},
                },
            },
        )

        h = service._record_to_hashtag(rec)

        assert isinstance(h.name, str)
        assert h.name


# ---------------------------------------------------------------------------
# Tests: STRING_LIST field type handling
# ---------------------------------------------------------------------------


class TestStringListField:
    """Verify STRING_LIST fields are properly parsed by CKRecord."""

    def test_string_list_parsed(self) -> None:
        """STRING_LIST should be parsed as CKStringListField, not CKPassthroughField."""
        rec = _ck_record(
            "Reminder",
            "REM-SL",
            {
                "AlarmIDs": {"type": "STRING_LIST", "value": ["id-1", "id-2", "id-3"]},
            },
        )
        field = rec.fields.get_field("AlarmIDs")
        assert isinstance(field, CKStringListField)
        assert field.value == ["id-1", "id-2", "id-3"]

    def test_empty_string_list(self) -> None:
        """An empty STRING_LIST field parses to an empty list."""
        rec = _ck_record(
            "Reminder",
            "REM-SL2",
            {
                "HashtagIDs": {"type": "STRING_LIST", "value": []},
            },
        )
        field = rec.fields.get_field("HashtagIDs")
        assert field.value == []


# ---------------------------------------------------------------------------
# Tests: _record_to_recurrence_rule
# ---------------------------------------------------------------------------


class TestRecordToRecurrenceRule:
    """Test parsing RecurrenceRule CKRecords."""

    def test_monthly_recurrence(self, service: RemindersService) -> None:
        """Parsing a monthly recurrence rule works."""
        rec = _ck_record(
            "RecurrenceRule",
            "RecurrenceRule/RR-001",
            {
                "Reminder": {
                    "type": "REFERENCE",
                    "value": {"recordName": "REM-001", "action": "VALIDATE"},
                },
                "Frequency": {"type": "INT64", "value": 2},
                "Interval": {"type": "INT64", "value": 1},
                "OccurrenceCount": {"type": "INT64", "value": 0},
                "FirstDayOfTheWeek": {"type": "INT64", "value": 0},
            },
        )
        rr = service._record_to_recurrence_rule(rec)

        assert isinstance(rr, RecurrenceRule)
        assert rr.id == "RecurrenceRule/RR-001"
        assert rr.reminder_id == "REM-001"
        assert rr.frequency == RecurrenceFrequency.MONTHLY
        assert rr.interval == 1
        assert rr.occurrence_count == 0
        assert rr.first_day_of_week == 0

    def test_weekly_with_occurrence_limit(self, service: RemindersService) -> None:
        """A weekly recurrence rule with an occurrence limit is parsed."""
        rec = _ck_record(
            "RecurrenceRule",
            "RecurrenceRule/RR-002",
            {
                "Reminder": {
                    "type": "REFERENCE",
                    "value": {"recordName": "REM-002"},
                },
                "Frequency": {"type": "INT64", "value": 1},
                "Interval": {"type": "INT64", "value": 2},
                "OccurrenceCount": {"type": "INT64", "value": 10},
                "FirstDayOfTheWeek": {"type": "INT64", "value": 2},
            },
        )
        rr = service._record_to_recurrence_rule(rec)

        assert rr.frequency == RecurrenceFrequency.WEEKLY
        assert rr.interval == 2
        assert rr.occurrence_count == 10
        assert rr.first_day_of_week == 2

    def test_unknown_frequency_defaults_to_daily(
        self, service: RemindersService
    ) -> None:
        """An unknown frequency defaults to daily."""
        rec = _ck_record(
            "RecurrenceRule",
            "RecurrenceRule/RR-003",
            {
                "Reminder": {
                    "type": "REFERENCE",
                    "value": {"recordName": "REM-003"},
                },
                "Frequency": {"type": "INT64", "value": 99},
            },
        )
        rr = service._record_to_recurrence_rule(rec)

        assert rr.frequency == RecurrenceFrequency.DAILY
        assert rr.frequency_invalid

    def test_hourly_recurrence(self, service: RemindersService) -> None:
        """Frequency 4 is hourly, not an unknown frequency."""
        rec = _ck_record(
            "RecurrenceRule",
            "RecurrenceRule/RR-004",
            {
                "Reminder": {
                    "type": "REFERENCE",
                    "value": {"recordName": "REM-004"},
                },
                "Frequency": {"type": "INT64", "value": 4},
                "Interval": {"type": "INT64", "value": 2},
            },
        )
        rr = service._record_to_recurrence_rule(rec)

        assert rr.frequency == RecurrenceFrequency.HOURLY
        assert not rr.frequency_invalid
        assert rr.interval == 2

    def test_selector_fields(self, service: RemindersService) -> None:
        """Selector fields are preserved, including BYTES-encoded days of week."""
        days = [
            {"dayOfTheWeek": 2, "weekNumber": 0},
            {"dayOfTheWeek": 4, "weekNumber": 1},
        ]
        rec = _ck_record(
            "RecurrenceRule",
            "RecurrenceRule/RR-006",
            {
                "Reminder": {
                    "type": "REFERENCE",
                    "value": {"recordName": "REM-006"},
                },
                "Frequency": {"type": "INT64", "value": 1},
                "DaysOfTheWeek": {
                    "type": "BYTES",
                    "value": base64.b64encode(json.dumps(days).encode()).decode(),
                },
                "DaysOfTheMonth": {"type": "INT64_LIST", "value": [1, 15]},
                "MonthsOfTheYear": {"type": "EMPTY_LIST", "value": []},
                "WeeksOfTheYear": {"type": "INT64_LIST", "value": [2]},
                "DaysOfTheYear": {"type": "INT64_LIST", "value": [-1]},
                "SetPositions": {"type": "INT64_LIST", "value": [1, -1]},
            },
        )
        rr = service._record_to_recurrence_rule(rec)

        assert rr.days_of_the_week == [
            RecurrenceDayOfWeek(day_of_the_week=2),
            RecurrenceDayOfWeek(day_of_the_week=4, week_number=1),
        ]
        assert rr.days_of_the_month == [1, 15]
        assert rr.months_of_the_year == []
        assert rr.weeks_of_the_year == [2]
        assert rr.days_of_the_year == [-1]
        assert rr.set_positions == [1, -1]

    def test_undecodable_selectors_warn_and_stay_empty(
        self, service: RemindersService, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Malformed selector values are reported, not silently dropped."""
        rec = _ck_record(
            "RecurrenceRule",
            "RecurrenceRule/RR-007",
            {
                "Reminder": {
                    "type": "REFERENCE",
                    "value": {"recordName": "REM-007"},
                },
                "DaysOfTheWeek": {"type": "STRING", "value": "not json"},
                "DaysOfTheMonth": {"type": "STRING", "value": "not a number"},
            },
        )

        with caplog.at_level(logging.WARNING):
            rr = service._record_to_recurrence_rule(rec)

        assert rr.days_of_the_week == []
        assert rr.days_of_the_month == []
        messages = [record.getMessage() for record in caplog.records]
        assert any("DaysOfTheWeek" in message for message in messages)
        assert any("DaysOfTheMonth" in message for message in messages)

    def test_unknown_frequency_warns_with_reminder(
        self, service: RemindersService, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An unrecognised frequency warns on every read and names the reminder."""
        rec = _ck_record(
            "RecurrenceRule",
            "RecurrenceRule/RR-005",
            {
                "Reminder": {
                    "type": "REFERENCE",
                    "value": {"recordName": "REM-005"},
                },
                "Frequency": {"type": "INT64", "value": 99},
            },
        )

        with caplog.at_level(logging.WARNING):
            first = service._record_to_recurrence_rule(rec)
            second = service._record_to_recurrence_rule(rec)

        warnings = [
            record
            for record in caplog.records
            if "Recurrence frequency" in record.getMessage()
        ]
        assert len(warnings) == 2
        assert all("REM-005" in record.getMessage() for record in warnings)
        assert first.frequency == RecurrenceFrequency.DAILY
        assert first.frequency_invalid
        assert second.frequency == RecurrenceFrequency.DAILY
        assert second.frequency_invalid


# ---------------------------------------------------------------------------
# Tests: modify serialization + mutation failure handling
# ---------------------------------------------------------------------------


class TestModifySerialization:
    """Ensure request models preserve CloudKit wire shape."""

    def test_double_field_keeps_is_encrypted_in_modify_payload(self) -> None:
        """Encrypted double fields keep isEncrypted in the modify payload."""
        trigger_record = CKWriteRecord.model_validate({
            "recordName": "AlarmTrigger/TRIG-DOUBLE",
            "recordType": "AlarmTrigger",
            "fields": {
                "Latitude": {
                    "type": "DOUBLE",
                    "value": 48.8584,
                    "isEncrypted": True,
                },
                "Longitude": {
                    "type": "DOUBLE",
                    "value": 2.2945,
                    "isEncrypted": True,
                },
                "Type": {"type": "STRING", "value": "Location"},
            },
        })
        op = CKModifyOperation(operationType="create", record=trigger_record)
        payload = CKModifyRequest(
            operations=[op],
            zoneID=CKZoneIDReq(zoneName="Reminders", zoneType="REGULAR_CUSTOM_ZONE"),
        ).model_dump(mode="json", exclude_none=True)

        fields = payload["operations"][0]["record"]["fields"]
        assert fields["Latitude"]["isEncrypted"] is True
        assert fields["Longitude"]["isEncrypted"] is True

    def test_lookup_request_serializes_desired_keys(self) -> None:
        """Lookup requests serialize desired keys."""
        payload = CKLookupRequest(
            records=[],
            zoneID=CKZoneIDReq(zoneName="Reminders", zoneType="REGULAR_CUSTOM_ZONE"),
            desiredKeys=["TitleDocument", "NotesDocument"],
        ).model_dump(mode="json", exclude_none=True)

        assert payload["desiredKeys"] == ["TitleDocument", "NotesDocument"]

    def test_zone_changes_request_serializes_results_limit(self) -> None:
        """Zone changes requests serialize the results limit."""
        payload = CKZoneChangesRequest(
            zones=[
                CKZoneChangesZoneReq(
                    zoneID=CKZoneID(
                        zoneName="Reminders",
                        zoneType="REGULAR_CUSTOM_ZONE",
                    )
                )
            ],
            resultsLimit=50,
        ).model_dump(mode="json", exclude_none=True)

        assert payload["resultsLimit"] == 50


class TestMutationErrorHandling:
    """Mutation methods should raise on per-record CloudKit failures."""

    def test_add_location_trigger_raises_on_partial_modify_failure(self) -> None:
        """Partial modify failures raise a RemindersApiError."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.modify.return_value = CKModifyResponse(
            records=[
                CKErrorItem(
                    serverErrorCode="BAD_REQUEST",
                    reason="Invalid value, expected type ENCRYPTED_BYTES.",
                    recordName="AlarmTrigger/TRIG-FAIL",
                )
            ],
            syncToken="mock-sync-token",
        )

        reminder = Reminder(
            id="Reminder/REM-001",
            list_id="List/LIST-001",
            title="Pick up coffee near Eiffel Tower",
            record_change_tag="mock-change-tag",
            alarm_ids=[],
        )

        with pytest.raises(RemindersApiError, match=r"AlarmTrigger/TRIG-FAIL"):
            svc.add_location_trigger(
                reminder=reminder,
                title="Eiffel Tower",
                address="Paris",
                latitude=48.8584,
                longitude=2.2945,
                radius=150.0,
                proximity=Proximity.ARRIVING,
            )

        assert reminder.alarm_ids == []

    def test_add_location_trigger_validates_radius_before_modify(self) -> None:
        """Radius is validated before issuing a modify request."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()

        reminder = Reminder(
            id="Reminder/REM-001",
            list_id="List/LIST-001",
            title="Pick up coffee near Eiffel Tower",
            record_change_tag="mock-change-tag",
            alarm_ids=[],
        )

        with pytest.raises(ValidationError):
            svc.add_location_trigger(
                reminder=reminder,
                title="Eiffel Tower",
                address="Paris",
                latitude=48.8584,
                longitude=2.2945,
                radius=-1.0,
                proximity=Proximity.ARRIVING,
            )

        svc._raw.modify.assert_not_called()

    def test_add_location_trigger_normalizes_shorthand_reminder_ids(self) -> None:
        """Shorthand reminder IDs are normalized to full record names."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()

        def _ack(
            record_name: str, record_type: str, record_change_tag: str
        ) -> CKRecord:
            return CKRecord.model_validate({
                "recordName": record_name,
                "recordType": record_type,
                "recordChangeTag": record_change_tag,
                "fields": {},
            })

        svc._raw.modify.return_value = CKModifyResponse(
            records=[
                _ack("Reminder/REM-TRIG", "Reminder", "ctag-rem-new"),
                _ack("Alarm/ALARM-1", "Alarm", "ctag-alarm-new"),
                _ack("AlarmTrigger/TRIG-1", "AlarmTrigger", "ctag-trigger-new"),
            ],
            syncToken="mock-sync",
        )

        with patch(
            "uuid.uuid4",
            side_effect=["ALARM-1", "TRIG-1", "LOC-1", "TOKEN-1", "TOKEN-2"],
        ):
            alarm, trigger = svc.add_location_trigger(
                reminder=Reminder(
                    id="REM-TRIG",
                    list_id="List/LIST-001",
                    title="Reminder",
                    record_change_tag="ctag-rem-old",
                    alarm_ids=[],
                ),
                title="Office",
                address="1 Infinite Loop",
                latitude=37.3318,
                longitude=-122.0312,
                radius=150.0,
                proximity=Proximity.ARRIVING,
            )

        operations = svc._raw.modify.call_args.kwargs["operations"]
        assert operations[0].record.recordName == "Reminder/REM-TRIG"
        assert (
            operations[1].record.fields["Reminder"].value.recordName
            == "Reminder/REM-TRIG"
        )
        assert operations[1].record.parent.recordName == "Reminder/REM-TRIG"
        assert alarm.reminder_id == "Reminder/REM-TRIG"
        assert trigger.id == "AlarmTrigger/TRIG-1"

    def test_create_child_reminder_sets_parent_reference(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Creating a child reminder sets the ParentReminder reference."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.modify.return_value = CKModifyResponse(records=[], syncToken="mock")
        expected = Reminder(
            id="Reminder/CHILD-001",
            list_id="List/LIST-001",
            title="Child reminder",
            parent_reminder_id="Reminder/PARENT-001",
        )
        monkeypatch.setattr(
            svc._writes,
            "_lookup_created_reminder",
            MagicMock(return_value=expected),
        )

        created = svc.create(
            list_id="List/LIST-001",
            title="Child reminder",
            parent_reminder_id="Reminder/PARENT-001",
        )

        op = svc._raw.modify.call_args.kwargs["operations"][0]
        parent_field = op.record.fields["ParentReminder"]
        assert parent_field.type_tag == "REFERENCE"
        assert parent_field.value.recordName == "Reminder/PARENT-001"
        assert created.parent_reminder_id == "Reminder/PARENT-001"

    @pytest.mark.parametrize("storage", ["inline", "asset", "empty", "automatic"])
    def test_create_updates_manual_list_order(self, storage: str) -> None:
        """Create preserves existing order and writes the new bare UUID atomically."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        raw = MagicMock()
        svc._raw = raw
        fields: dict[str, Any] = {
            "SortingStyle": {
                "type": "STRING",
                "value": "title" if storage == "automatic" else "manual",
            },
        }
        existing = '["REM-1","REM-2"]'
        if storage in {"inline", "automatic"}:
            fields["ReminderIDs"] = {"type": "STRING", "value": existing}
        if storage == "asset":
            fields["ReminderIDsAsset"] = {
                "type": "ASSET",
                "value": {
                    "downloadedData": base64.b64encode(existing.encode()).decode()
                },
            }
        list_record = _ck_record(
            "List", "List/LIST-001", fields, recordChangeTag="list-revision"
        )
        reminder = _ck_record("Reminder", "Reminder/NEW", {})
        records = {record.recordName: record for record in (list_record, reminder)}
        raw.lookup.side_effect = lambda *, record_names, zone_id: CKLookupResponse(
            records=[records[name] for name in record_names]
        )
        raw.modify.return_value = CKModifyResponse(records=[], syncToken="mock")
        raw.upload_asset.return_value = CKAssetToken(fileChecksum="checksum")
        with patch("uuid.uuid4", return_value="NEW"):
            assert svc.create(list_id="List/LIST-001", title="New").id == "Reminder/NEW"

        kwargs = raw.modify.call_args.kwargs
        if storage == "automatic":
            assert len(kwargs["operations"]) == 1
            raw.upload_asset.assert_not_called()
            return

        create, update = kwargs["operations"]
        assert create.operationType == "create"
        assert update.operationType == "update"
        assert kwargs["atomic"] is True
        assert update.record.recordName == list_record.recordName
        assert update.record.recordChangeTag == list_record.recordChangeTag
        if storage == "asset":
            assert (
                update.record.fields["ReminderIDsAsset"].value.fileChecksum
                == "checksum"
            )
            payload = raw.upload_asset.call_args.kwargs["data"]
        else:
            raw.upload_asset.assert_not_called()
            payload = update.record.fields["ReminderIDs"].value
        assert json.loads(payload) == (
            ["NEW"]
            if storage == "empty"
            else [
                "REM-1",
                "REM-2",
                "NEW",
            ]
        )

    @pytest.mark.parametrize("change_tag", [None, "stale"])
    def test_create_rejects_unusable_manual_list_revision(
        self, change_tag: str | None
    ) -> None:
        """A missing or stale revision cannot overwrite the manual order."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        raw = MagicMock()
        svc._raw = raw
        list_id = "List/LIST-001"
        record = _ck_record(
            "List",
            list_id,
            {"SortingStyle": {"type": "STRING", "value": "manual"}},
            recordChangeTag=change_tag,
        )
        raw.lookup.return_value = CKLookupResponse(records=[record])
        raw.modify.return_value = CKModifyResponse(
            records=[
                CKErrorItem(
                    recordName=list_id,
                    serverErrorCode="CONFLICT",
                    reason="Stale revision",
                )
            ]
        )
        with pytest.raises(
            RemindersApiError, match="CONFLICT" if change_tag else "change tag"
        ):
            svc.create(list_id=RemindersList(id=list_id, title="Manual"), title="New")

        assert raw.lookup.call_count == 1
        if change_tag:
            assert raw.modify.call_args.kwargs["atomic"] is True
        else:
            raw.modify.assert_not_called()

    def test_create_completed_reminder_sets_completion_date(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Creating a completed reminder sets the CompletionDate field."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.modify.return_value = CKModifyResponse(records=[], syncToken="mock")
        expected = Reminder(
            id="Reminder/COMPLETE-001",
            list_id="List/LIST-001",
            title="Completed reminder",
            completed=True,
        )
        monkeypatch.setattr(
            svc._writes,
            "_lookup_created_reminder",
            MagicMock(return_value=expected),
        )

        svc.create(
            list_id="List/LIST-001",
            title="Completed reminder",
            completed=True,
        )

        op = svc._raw.modify.call_args.kwargs["operations"][0]
        completion_field = op.record.fields["CompletionDate"]
        assert completion_field.type_tag == "TIMESTAMP"
        assert completion_field.value is not None


# Built at import time: ZoneInfo caches them, and tests may not read tzdata.
MONTREAL = ZoneInfo("America/Montreal")
PARIS = ZoneInfo("Europe/Paris")
UTC_ZONE = ZoneInfo("UTC")


class TestDateAlarms:
    """Date alarms make timed due dates alert on Apple devices."""

    EXPECTED = DateComponents(
        era=1,
        year=2026,
        month=4,
        day=1,
        hour=9,
        minute=30,
        second=0,
        leap_month=False,
        time_zone="America/Montreal",
    )

    @staticmethod
    def _service() -> tuple[RemindersService, MagicMock]:
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        raw = MagicMock()
        raw.modify.return_value = CKModifyResponse(records=[], syncToken="mock")
        svc._raw = raw
        return svc, raw

    def test_create_with_alarm_writes_linked_records_atomically(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """create(alarm=True) links an Alarm and a Date trigger to the reminder."""
        svc, raw = self._service()
        lookup = MagicMock(return_value=Reminder(id="R", list_id="L", title="T"))
        monkeypatch.setattr(svc._writes, "_lookup_created_reminder", lookup)

        svc.create(
            list_id="List/LIST-001",
            title="Call mom",
            due_date=datetime(2026, 4, 1, 13, 30, tzinfo=timezone.utc),
            time_zone="America/Montreal",
            parent_reminder_id="Reminder/PARENT",
            alarm=True,
        )

        kwargs = raw.modify.call_args.kwargs
        reminder_op, alarm_op, trigger_op = kwargs["operations"]
        assert kwargs["atomic"] is True
        reminder_name = reminder_op.record.recordName
        alarm_name = alarm_op.record.recordName
        alarm_uuid = alarm_name.removeprefix("Alarm/")
        trigger_uuid = alarm_op.record.fields["TriggerID"].value
        assert reminder_op.record.fields["AlarmIDs"].value == [alarm_uuid]
        tokens = json.loads(reminder_op.record.fields["ResolutionTokenMap"].value)
        assert "alarmIDs" in tokens["map"]
        due_token = tokens["map"]["dueDate"]
        assert alarm_op.record.fields[
            "DueDateResolutionTokenAsNonce"
        ].value == pytest.approx(
            due_token["counter"] * 100_000_000_000 + due_token["modificationTime"]
        )
        assert alarm_op.record.fields["Reminder"].value.recordName == reminder_name
        assert alarm_op.record.parent.recordName == reminder_name
        assert trigger_op.record.recordName == f"AlarmTrigger/{trigger_uuid}"
        assert trigger_op.record.parent.recordName == alarm_name
        assert trigger_op.record.fields["Type"].value == "Date"
        assert trigger_op.record.fields["Alarm"].value.recordName == alarm_name
        data = trigger_op.record.fields["DateComponentsData"]
        assert decode_date_components(data.value) == self.EXPECTED

    @pytest.mark.parametrize(
        ("due_date", "all_day", "time_zone", "message"),
        [
            (None, False, None, "timed due date"),
            (datetime(2026, 4, 1, tzinfo=timezone.utc), True, None, "timed"),
            (
                datetime(2026, 4, 1, 9, tzinfo=PARIS),
                False,
                "Nowhere/Unknown",
                "Unknown time zone",
            ),
            (
                datetime.fromisoformat("2026-04-01T09:30:00-04:00"),
                False,
                None,
                "IANA time zone",
            ),
        ],
    )
    def test_create_with_alarm_validates_before_writing(
        self,
        due_date: datetime | None,
        all_day: bool,
        time_zone: str | None,
        message: str,
    ) -> None:
        """An alarm without a usable timed due date is rejected up front."""
        svc, raw = self._service()
        with (
            patch(
                "pyicloud.services.reminders._writes.ZoneInfo",
                side_effect=ZoneInfoNotFoundError(time_zone),
            ),
            pytest.raises(ValueError, match=message),
        ):
            svc.create(
                list_id="List/LIST-001",
                title="T",
                due_date=due_date,
                all_day=all_day,
                time_zone=time_zone,
                alarm=True,
            )
        raw.modify.assert_not_called()

    def test_add_date_alarm_links_alarm_to_current_due_date(self) -> None:
        """add_date_alarm() appends an alarm for the reminder's due date."""
        svc, raw = self._service()
        tokens = json.dumps({
            "map": {
                "dueDate": {
                    "counter": 3,
                    "modificationTime": 800000000.5,
                    "replicaID": "REPLICA",
                },
                "alarmIDs": {
                    "counter": 2,
                    "modificationTime": 1.0,
                    "replicaID": "REPLICA",
                },
            }
        })
        raw.lookup.return_value = CKLookupResponse(
            records=[
                _ck_record(
                    "Reminder",
                    "Reminder/REM-1",
                    {"ResolutionTokenMap": {"type": "STRING", "value": tokens}},
                )
            ]
        )
        raw.modify.return_value = CKModifyResponse(records=[], syncToken="m")
        reminder = Reminder(
            id="REM-1",
            list_id="List/LIST-001",
            title="T",
            due_date=datetime(2026, 4, 1, 9, 30, tzinfo=MONTREAL),
            alarm_ids=["EXISTING"],
            record_change_tag="tag",
        )

        alarm, trigger = svc.add_date_alarm(reminder)

        kwargs = raw.modify.call_args.kwargs
        reminder_op, alarm_op, trigger_op = kwargs["operations"]
        assert kwargs["atomic"] is True
        assert reminder_op.operationType == "update"
        assert reminder_op.record.recordChangeTag == "tag"
        new_id = alarm.id.removeprefix("Alarm/")
        assert reminder_op.record.fields["AlarmIDs"].value == ["EXISTING", new_id]
        merged = json.loads(reminder_op.record.fields["ResolutionTokenMap"].value)
        assert merged["map"]["alarmIDs"]["counter"] == 3
        assert merged["map"]["dueDate"]["counter"] == 3
        assert (
            alarm_op.record.fields["DueDateResolutionTokenAsNonce"].value
            == 300_000_000_000 + 800000000.5
        )
        assert (
            decode_date_components(trigger_op.record.fields["DateComponentsData"].value)
            == self.EXPECTED
        )
        assert reminder.alarm_ids == ["EXISTING", new_id]
        assert alarm.reminder_id == "Reminder/REM-1"
        assert trigger.alarm_id == alarm.id
        assert trigger.date_components == self.EXPECTED

    def test_add_date_alarm_requires_a_due_date(self) -> None:
        """A reminder without a due date cannot get a date alarm."""
        svc, raw = self._service()
        with pytest.raises(ValueError, match="timed due date"):
            svc.add_date_alarm(Reminder(id="REM-1", list_id="L", title="T"))
        raw.modify.assert_not_called()

    def test_add_date_alarm_raises_on_partial_modify_failure(self) -> None:
        """A rejected trigger leaves the local alarm list unchanged."""
        svc, raw = self._service()
        raw.lookup.return_value = CKLookupResponse(records=[])
        raw.modify.return_value = CKModifyResponse(
            records=[
                CKErrorItem(
                    serverErrorCode="BAD_REQUEST",
                    reason="Invalid value",
                    recordName="AlarmTrigger/FAIL",
                )
            ]
        )
        reminder = Reminder(
            id="REM-1",
            list_id="L",
            title="T",
            due_date=datetime(2026, 4, 1, 13, 30, tzinfo=timezone.utc),
            time_zone="America/Montreal",
        )
        with pytest.raises(RemindersApiError, match="AlarmTrigger/FAIL"):
            svc.add_date_alarm(reminder)
        assert reminder.alarm_ids == []

    @pytest.mark.parametrize(
        "token_map",
        [
            None,
            "not json",
            "[]",
            '{"map": {}}',
            '{"map": {"dueDate": {"counter": "x", "modificationTime": 1}}}',
        ],
    )
    def test_due_date_nonce_falls_back_to_now(self, token_map: object) -> None:
        """Without a usable dueDate token, the nonce uses the current time."""
        with patch("time.time", return_value=978307200.0 + 5):
            assert _due_date_nonce(token_map) == 100_000_000_005

    @staticmethod
    def _alarm_pair(day: int = 1) -> AlarmWithTrigger:
        return AlarmWithTrigger(
            alarm=Alarm(
                id="Alarm/AL-1",
                alarm_uid="AL-1",
                reminder_id="Reminder/REM-1",
                trigger_id="TR-1",
                record_change_tag="alarm-tag",
            ),
            trigger=DateTrigger(
                id="AlarmTrigger/TR-1",
                alarm_id="Alarm/AL-1",
                date_components=DateComponents(
                    era=1,
                    year=2026,
                    month=4,
                    day=day,
                    hour=9,
                    minute=30,
                    second=0,
                    leap_month=False,
                    time_zone="America/Montreal",
                ),
                record_change_tag="trigger-tag",
            ),
        )

    def _update_with_alarms(
        self,
        monkeypatch: pytest.MonkeyPatch,
        reminder: Reminder,
        pairs: list[AlarmWithTrigger],
        *,
        ensure_alarm: bool = False,
    ) -> tuple[MagicMock, MagicMock]:
        svc, raw = self._service()
        raw.lookup.return_value = CKLookupResponse(records=[])
        raw.modify.return_value = CKModifyResponse(
            records=[
                _ck_record("Reminder", "Reminder/REM-1", {}, recordChangeTag="r2"),
                _ck_record("Alarm", "Alarm/AL-1", {}, recordChangeTag="a2"),
                _ck_record(
                    "AlarmTrigger", "AlarmTrigger/TR-1", {}, recordChangeTag="t2"
                ),
            ]
        )
        alarms_for = MagicMock(return_value=pairs)
        monkeypatch.setattr(RemindersReadAPI, "alarms_for", alarms_for)
        svc.update(reminder, ensure_alarm=ensure_alarm)
        return raw, alarms_for

    @pytest.mark.parametrize("ensure_alarm", [False, True])
    def test_update_moves_date_alarms_with_the_due_date(
        self, monkeypatch: pytest.MonkeyPatch, ensure_alarm: bool
    ) -> None:
        """A new timed due date moves the alarm and its due-date revision."""
        pair = self._alarm_pair(day=2)
        location = AlarmWithTrigger(
            alarm=Alarm(
                id="Alarm/LOC",
                alarm_uid="LOC",
                reminder_id="Reminder/REM-1",
                trigger_id="LOC-TR",
            ),
            trigger=LocationTrigger(id="AlarmTrigger/LOC-TR", alarm_id="Alarm/LOC"),
        )
        reminder = Reminder(
            id="REM-1",
            list_id="List/LIST-001",
            title="T",
            due_date=datetime(2026, 4, 1, 9, 30, tzinfo=MONTREAL),
            time_zone="America/Montreal",
            alarm_ids=["AL-1", "LOC"],
            record_change_tag="tag",
        )

        raw, _ = self._update_with_alarms(
            monkeypatch, reminder, [pair, location], ensure_alarm=ensure_alarm
        )

        raw.modify.assert_called_once()
        kwargs = raw.modify.call_args.kwargs
        reminder_op, alarm_op, trigger_op = kwargs["operations"]
        assert kwargs["atomic"] is True
        assert all(op.operationType == "update" for op in kwargs["operations"])
        assert "AlarmIDs" not in reminder_op.record.fields
        tokens = json.loads(reminder_op.record.fields["ResolutionTokenMap"].value)
        due_token = tokens["map"]["dueDate"]
        assert alarm_op.record.recordName == "Alarm/AL-1"
        assert alarm_op.record.recordChangeTag == "alarm-tag"
        assert alarm_op.record.fields[
            "DueDateResolutionTokenAsNonce"
        ].value == pytest.approx(
            due_token["counter"] * 100_000_000_000 + due_token["modificationTime"]
        )
        assert trigger_op.record.recordName == "AlarmTrigger/TR-1"
        assert trigger_op.record.recordChangeTag == "trigger-tag"
        assert (
            decode_date_components(trigger_op.record.fields["DateComponentsData"].value)
            == self.EXPECTED
        )
        trigger = cast(DateTrigger, pair.trigger)
        assert trigger.date_components == self.EXPECTED
        assert trigger.record_change_tag == "t2"
        assert pair.alarm.record_change_tag == "a2"
        assert reminder.record_change_tag == "r2"
        assert reminder.alarm_ids == ["AL-1", "LOC"]

    @pytest.mark.parametrize(
        ("due_date", "all_day"),
        [(None, False), (datetime(2026, 4, 1, tzinfo=timezone.utc), True)],
    )
    @pytest.mark.parametrize("ensure_alarm", [False, True])
    def test_update_deletes_date_alarms_without_a_timed_due_date(
        self,
        monkeypatch: pytest.MonkeyPatch,
        due_date: datetime | None,
        all_day: bool,
        ensure_alarm: bool,
    ) -> None:
        """Clearing the due date, or making it all-day, deletes its alarms."""
        pair = self._alarm_pair()
        reminder = Reminder(
            id="REM-1",
            list_id="List/LIST-001",
            title="T",
            due_date=due_date,
            all_day=all_day,
            alarm_ids=["Alarm/AL-1", "LOC"],
            record_change_tag="tag",
        )

        raw, _ = self._update_with_alarms(
            monkeypatch, reminder, [pair], ensure_alarm=ensure_alarm
        )

        raw.modify.assert_called_once()
        kwargs = raw.modify.call_args.kwargs
        reminder_op, trigger_op, alarm_op = kwargs["operations"]
        assert kwargs["atomic"] is True
        assert all(op.operationType == "update" for op in kwargs["operations"])
        assert reminder_op.record.fields["AlarmIDs"].value == ["LOC"]
        tokens = json.loads(reminder_op.record.fields["ResolutionTokenMap"].value)
        assert "alarmIDs" in tokens["map"]
        assert trigger_op.record.fields["Deleted"].value == 1
        assert alarm_op.record.fields["Deleted"].value == 1
        assert reminder.alarm_ids == ["LOC"]

    def test_update_without_alarms_does_not_look_them_up(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A reminder without alarms keeps the single-record update."""
        reminder = Reminder(
            id="REM-1", list_id="List/LIST-001", title="T", record_change_tag="tag"
        )

        raw, alarms_for = self._update_with_alarms(monkeypatch, reminder, [])

        alarms_for.assert_not_called()
        assert len(raw.modify.call_args.kwargs["operations"]) == 1

    @pytest.mark.parametrize("with_location", [False, True])
    def test_update_ensures_date_alarm_atomically(self, with_location: bool) -> None:
        """A timed due date and new date alarm are written together."""
        svc, raw = self._service()
        old_tokens = {
            field: {"counter": counter, "modificationTime": 1.0, "replicaID": "foo"}
            for field, counter in {"dueDate": 3, "alarmIDs": 2, "list": 1}.items()
        }
        current = CKLookupResponse(
            records=[
                _ck_record(
                    "Reminder",
                    "Reminder/REM-1",
                    {
                        "ResolutionTokenMap": {
                            "type": "STRING",
                            "value": json.dumps({"map": old_tokens}),
                        }
                    },
                )
            ]
        )
        if with_location:
            raw.lookup.side_effect = [
                CKLookupResponse(
                    records=[
                        _ck_record(
                            "Alarm",
                            "Alarm/LOC",
                            {"TriggerID": {"type": "STRING", "value": "LOC-TR"}},
                        )
                    ]
                ),
                CKLookupResponse(
                    records=[
                        _ck_record(
                            "AlarmTrigger",
                            "AlarmTrigger/LOC-TR",
                            {"Type": {"type": "STRING", "value": "Location"}},
                        )
                    ]
                ),
                current,
            ]
        else:
            raw.lookup.return_value = current
        raw.modify.return_value = CKModifyResponse(
            records=[_ck_record("Reminder", "Reminder/REM-1", {}, recordChangeTag="r2")]
        )
        reminder = Reminder(
            id="REM-1",
            list_id="List/FOO",
            title="foo",
            scope="private",
            time_zone="America/Montreal" if with_location else None,
            alarm_ids=["Alarm/LOC"] if with_location else [],
            record_change_tag="r1",
        )
        reminder.due_date = datetime(2026, 4, 1, 9, 30, tzinfo=MONTREAL)

        svc.update(reminder, ensure_alarm=True)

        raw.modify.assert_called_once()
        kwargs = raw.modify.call_args.kwargs
        reminder_op, alarm_op, trigger_op = kwargs["operations"]
        assert kwargs["atomic"] is True
        assert [op.operationType for op in kwargs["operations"]] == [
            "update",
            "create",
            "create",
        ]
        assert reminder_op.record.recordChangeTag == "r1"
        fields = reminder_op.record.fields
        assert fields["DueDate"].value == reminder.due_date.astimezone(timezone.utc)
        assert fields["TimeZone"].value == reminder.time_zone == "America/Montreal"
        alarm_name = alarm_op.record.recordName
        alarm_uuid = alarm_name.removeprefix("Alarm/")
        expected_ids = ["LOC", alarm_uuid] if with_location else [alarm_uuid]
        assert fields["AlarmIDs"].value == reminder.alarm_ids == expected_ids
        assert reminder.record_change_tag == "r2"
        tokens = json.loads(fields["ResolutionTokenMap"].value)["map"]
        assert tokens["alarmIDs"]["counter"] == 3
        assert tokens["list"] == old_tokens["list"]
        due_token = tokens["dueDate"]
        assert due_token["counter"] == 4
        assert alarm_op.record.fields["DueDateResolutionTokenAsNonce"].value == (
            due_token["counter"] * 100_000_000_000 + due_token["modificationTime"]
        )
        assert alarm_op.record.parent.recordName == reminder_op.record.recordName
        assert trigger_op.record.parent.recordName == alarm_name
        assert trigger_op.record.fields["Type"].value == "Date"
        assert (
            decode_date_components(trigger_op.record.fields["DateComponentsData"].value)
            == self.EXPECTED
        )
        expected_reads = (
            [["Alarm/LOC"], ["AlarmTrigger/LOC-TR"]] if with_location else []
        )
        assert [c.kwargs["record_names"] for c in raw.lookup.call_args_list] == [
            *expected_reads,
            ["Reminder/REM-1"],
        ]

    @pytest.mark.parametrize(
        ("due_date", "all_day", "ensure_alarm", "expected_zone"),
        [
            (datetime(2026, 4, 1, tzinfo=timezone.utc), False, False, None),
            (datetime(2026, 4, 1, tzinfo=timezone.utc), False, True, UTC_ZONE.key),
            (None, False, True, None),
            (datetime(2026, 4, 1), True, True, None),
        ],
    )
    def test_update_creates_only_when_ensuring_a_timed_due_date(
        self,
        due_date: datetime | None,
        all_day: bool,
        ensure_alarm: bool,
        expected_zone: str | None,
    ) -> None:
        """Only an opt-in timed update can create a missing date alarm."""
        svc, raw = self._service()
        raw.lookup.return_value = CKLookupResponse(records=[])
        reminder = Reminder(
            id="REM-1",
            list_id="List/FOO",
            title="foo",
            scope="private",
            due_date=due_date,
            all_day=all_day,
        )

        if ensure_alarm:
            svc.update(reminder, ensure_alarm=True)
        else:
            svc.update(reminder)

        raw.modify.assert_called_once()
        kwargs = raw.modify.call_args.kwargs
        ops = kwargs["operations"]
        assert ops[0].record.fields["TimeZone"].value == expected_zone
        assert reminder.time_zone == expected_zone
        if expected_zone:
            assert len(ops) == 3
            assert kwargs["atomic"] is True
            components = decode_date_components(
                ops[2].record.fields["DateComponentsData"].value
            )
            assert components is not None
            assert components.time_zone == expected_zone
        else:
            assert len(ops) == 1
            assert "AlarmIDs" not in ops[0].record.fields
            assert reminder.alarm_ids == []

    @pytest.mark.parametrize(
        ("due_date", "time_zone", "message"),
        [
            (
                datetime.fromisoformat("2026-04-01T09:30:00-04:00"),
                None,
                "IANA time zone",
            ),
            (datetime(2026, 4, 1, 9, 30), "foo", "Unknown time zone"),
        ],
    )
    def test_update_ensure_alarm_validates_before_writing(
        self, due_date: datetime, time_zone: str | None, message: str
    ) -> None:
        """An unusable time zone leaves the caller's model unchanged."""
        svc, raw = self._service()
        reminder = Reminder(
            id="REM-1",
            list_id="List/FOO",
            title="foo",
            scope="private",
            due_date=due_date,
            time_zone=time_zone,
            record_change_tag="r1",
        )
        before = reminder.model_copy(deep=True)

        with (
            patch(
                "pyicloud.services.reminders._writes.ZoneInfo",
                side_effect=ZoneInfoNotFoundError(time_zone),
            ),
            pytest.raises(ValueError, match=message),
        ):
            svc.update(reminder, ensure_alarm=True)

        raw.lookup.assert_not_called()
        raw.modify.assert_not_called()
        assert reminder == before

    def test_update_ensure_alarm_failure_preserves_local_state(self) -> None:
        """A rejected atomic batch doesn't link the alarm on the caller's model."""
        svc, raw = self._service()
        raw.lookup.return_value = CKLookupResponse(records=[])
        raw.modify.return_value = CKModifyResponse(
            records=[
                CKErrorItem(
                    serverErrorCode="BAD_REQUEST", recordName="AlarmTrigger/FOO"
                )
            ]
        )
        reminder = Reminder(
            id="REM-1",
            list_id="List/FOO",
            title="foo",
            scope="private",
            due_date=datetime(2026, 4, 1, 9, 30, tzinfo=MONTREAL),
            record_change_tag="r1",
        )
        before = reminder.model_copy(deep=True)

        with pytest.raises(RemindersApiError, match="AlarmTrigger/FOO"):
            svc.update(reminder, ensure_alarm=True)

        raw.modify.assert_called_once()
        assert reminder == before


class TestAdditionalWriteApis:
    """Validate payload shape and local state updates for newly added write APIs."""

    @staticmethod
    def _ok_modify() -> CKModifyResponse:
        return CKModifyResponse(records=[], syncToken="mock-sync")

    @staticmethod
    def _ack(record_name: str, record_type: str, record_change_tag: str) -> CKRecord:
        return CKRecord.model_validate({
            "recordName": record_name,
            "recordType": record_type,
            "recordChangeTag": record_change_tag,
            "fields": {},
        })

    def test_create_and_delete_hashtag(self) -> None:
        """Creating and deleting hashtags updates local and remote state."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()

        reminder = Reminder(
            id="Reminder/REM-TAG",
            list_id="List/LIST-001",
            title="Hashtag reminder",
            record_change_tag="ctag-rem",
            hashtag_ids=[],
        )

        existing_token = {"counter": 12, "replicaID": "OTHER"}
        existing_tokens = {
            "titleDocument": existing_token,
            "hashtagIDs": {"counter": 7},
            "lastModifiedDate": {"counter": 3},
        }

        def lookup_response(token_map: str) -> CKLookupResponse:
            return CKLookupResponse(
                records=[
                    _ck_record(
                        "Reminder",
                        reminder.id,
                        {"ResolutionTokenMap": {"type": "STRING", "value": token_map}},
                    ),
                ]
            )

        svc._raw.lookup.return_value = lookup_response(
            json.dumps({"map": existing_tokens})
        )
        svc._raw.modify.return_value = CKModifyResponse(
            records=[self._ack(reminder.id, "Reminder", "ctag-rem-created")]
        )
        hashtag = svc.create_hashtag(reminder, "travel")
        assert hashtag.id.startswith("Hashtag/")
        assert hashtag.name == "travel"
        assert reminder.hashtag_ids == [hashtag.id.split("/")[1]]

        create_call = svc._raw.modify.call_args.kwargs
        reminder_op, hashtag_op = [
            op.model_dump(mode="json", exclude_none=True)
            for op in create_call["operations"]
        ]
        assert create_call["atomic"] is True
        assert hashtag_op["operationType"] == "create"
        record = hashtag_op["record"]
        assert record["recordName"] == hashtag.id
        assert record["recordType"] == "Hashtag"
        assert "parent" not in record
        assert record["fields"] == {
            "Name": {"type": "STRING", "value": "travel", "isEncrypted": True},
            "Type": {"type": "INT64", "value": 0},
            "Imported": {"type": "INT64", "value": 0},
            "Deleted": {"type": "INT64", "value": 0},
            "CreationDate": record["fields"]["CreationDate"],
            "Reminder": {
                "type": "REFERENCE",
                "value": {"recordName": reminder.id, "action": "VALIDATE"},
            },
        }
        assert record["fields"]["CreationDate"]["type"] == "TIMESTAMP"
        assert reminder_op["record"]["fields"]["HashtagIDs"]["value"] == (
            reminder.hashtag_ids
        )

        assert reminder.record_change_tag == "ctag-rem-created"
        saved_token_map = reminder_op["record"]["fields"]["ResolutionTokenMap"]["value"]
        svc._raw.lookup.return_value = lookup_response(saved_token_map)
        hashtag.record_change_tag = "ctag-tag"
        svc._raw.modify.side_effect = [
            CKModifyResponse(
                records=[
                    CKErrorItem(
                        recordName=reminder.id,
                        serverErrorCode="CONFLICT",
                        reason="Stale change tag",
                    ),
                ]
            ),
            CKModifyResponse(
                records=[
                    self._ack(reminder.id, "Reminder", "ctag-rem-new"),
                    CKTombstoneRecord(recordName=hashtag.id, deleted=True),
                ]
            ),
        ]
        with pytest.raises(RemindersApiError, match="CONFLICT"):
            svc.delete_hashtag(reminder, hashtag)
        assert reminder.hashtag_ids == [hashtag.id.split("/")[1]]
        assert reminder.record_change_tag == "ctag-rem-created"

        svc.delete_hashtag(reminder, hashtag)
        assert reminder.record_change_tag == "ctag-rem-new"

        assert reminder.hashtag_ids == []
        delete_call = svc._raw.modify.call_args.kwargs
        delete_reminder_op, delete_hashtag_op = delete_call["operations"]
        assert delete_call["atomic"] is True
        assert delete_hashtag_op.operationType == "delete"
        assert delete_hashtag_op.record.recordName == hashtag.id
        assert delete_hashtag_op.record.recordChangeTag == "ctag-tag"
        assert not delete_hashtag_op.record.fields
        delete_reminder = delete_reminder_op.model_dump(mode="json", exclude_none=True)
        assert delete_reminder["record"]["fields"]["HashtagIDs"]["value"] == []

        conflict_reminder = svc._raw.modify.call_args_list[1].kwargs["operations"][0]
        assert svc._raw.lookup.call_count == 3
        for update, change_tag, hashtag_counter, modified_counter in (
            (reminder_op, "ctag-rem", 8, 4),
            (
                conflict_reminder.model_dump(mode="json", exclude_none=True),
                "ctag-rem-created",
                9,
                5,
            ),
            (delete_reminder, "ctag-rem-created", 9, 5),
        ):
            assert update["record"]["recordChangeTag"] == change_tag
            fields = update["record"]["fields"]
            assert set(fields) == {
                "HashtagIDs",
                "LastModifiedDate",
                "ResolutionTokenMap",
            }
            tokens = json.loads(fields["ResolutionTokenMap"]["value"])["map"]
            assert tokens["titleDocument"] == existing_token
            assert tokens["hashtagIDs"]["counter"] == hashtag_counter
            assert tokens["lastModifiedDate"]["counter"] == modified_counter

    def test_delete_hashtag_rejects_mismatched_parent(self) -> None:
        """Deleting a hashtag with a mismatched parent raises ValueError."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()

        reminder = Reminder(
            id="Reminder/REM-TAG",
            list_id="List/LIST-001",
            title="Hashtag reminder",
            record_change_tag="ctag-rem",
            hashtag_ids=["TAG-1"],
        )
        hashtag = Hashtag(
            id="Hashtag/TAG-1",
            name="travel",
            reminder_id="Reminder/OTHER-REMINDER",
            record_change_tag="ctag-tag",
        )

        with pytest.raises(ValueError, match="Hashtag child"):
            svc.delete_hashtag(reminder, hashtag)

        svc._raw.modify.assert_not_called()
        assert reminder.hashtag_ids == ["TAG-1"]

    def test_create_update_delete_url_attachment(self) -> None:
        """Creating, updating, and deleting URL attachments works."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.modify.return_value = self._ok_modify()

        reminder = Reminder(
            id="Reminder/REM-ATT",
            list_id="List/LIST-001",
            title="Attachment reminder",
            record_change_tag="ctag-rem",
            attachment_ids=[],
        )

        attachment = svc.create_url_attachment(
            reminder=reminder,
            url="https://example.com",
            uti="public.url",
        )
        assert attachment.id.startswith("Attachment/")
        assert len(reminder.attachment_ids) == 1
        create_ops = svc._raw.modify.call_args.kwargs["operations"]
        assert create_ops[1].record.recordType == "Attachment"
        assert create_ops[1].record.fields["Type"].value == "URL"
        assert create_ops[1].record.fields["URL"].value == "https://example.com"
        assert create_ops[1].record.fields["URL"].unwrap().isEncrypted is True

        svc._raw.modify.reset_mock()
        svc._raw.modify.return_value = self._ok_modify()
        svc.update_attachment(attachment, url="https://example.org")
        assert attachment.url == "https://example.org"
        update_ops = svc._raw.modify.call_args.kwargs["operations"]
        assert len(update_ops) == 1
        assert update_ops[0].record.fields["URL"].value == "https://example.org"
        assert update_ops[0].record.fields["URL"].unwrap().isEncrypted is True

        svc._raw.modify.reset_mock()
        svc._raw.modify.return_value = self._ok_modify()
        svc.delete_attachment(reminder, attachment)
        assert reminder.attachment_ids == []
        delete_ops = svc._raw.modify.call_args.kwargs["operations"]
        assert len(delete_ops) == 2
        assert delete_ops[1].record.fields["Deleted"].value == 1

    def test_delete_attachment_rejects_mismatched_parent(self) -> None:
        """Deleting an attachment with a mismatched parent raises ValueError."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()

        reminder = Reminder(
            id="Reminder/REM-ATT",
            list_id="List/LIST-001",
            title="Attachment reminder",
            record_change_tag="ctag-rem",
            attachment_ids=["ATT-1"],
        )
        attachment = URLAttachment(
            id="Attachment/ATT-1",
            reminder_id="Reminder/OTHER-REMINDER",
            url="https://example.com",
            record_change_tag="ctag-att",
        )

        with pytest.raises(ValueError, match="Attachment child"):
            svc.delete_attachment(reminder, attachment)

        svc._raw.modify.assert_not_called()
        assert reminder.attachment_ids == ["ATT-1"]

    _PRIOR_TOKENS: dict[str, Any] = {
        "dueDate": {"counter": 4, "modificationTime": 1.0, "replicaID": "DEV"},
        "titleDocument": {"counter": 2, "modificationTime": 2.0, "replicaID": "DEV"},
        "hashtagIDs": {"counter": 1, "modificationTime": 3.0, "replicaID": "DEV"},
        "lastModifiedDate": {"counter": 6, "modificationTime": 4.0},
    }

    @pytest.mark.parametrize(
        ("operation", "field_name", "token_name"),
        [
            ("create_recurrence_rule", "RecurrenceRuleIDs", "recurrenceRuleIDs"),
            ("delete_recurrence_rule", "RecurrenceRuleIDs", "recurrenceRuleIDs"),
            ("create_url_attachment", "AttachmentIDs", "attachmentIDs"),
            ("delete_attachment", "AttachmentIDs", "attachmentIDs"),
            ("add_location_trigger", "AlarmIDs", "alarmIDs"),
        ],
    )
    def test_linked_id_writes_keep_prior_resolution_tokens(
        self, operation: str, field_name: str, token_name: str
    ) -> None:
        """Linking a record bumps its token on top of the server's current map.

        Replacing the map would drop the tokens of every other field (due date,
        title, hashtags), so devices would lose their conflict history.
        """
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.modify.return_value = self._ok_modify()
        reminder_name = "Reminder/REM-TOKENS"
        svc._raw.lookup.return_value = CKLookupResponse(
            records=[
                _ck_record(
                    "Reminder",
                    reminder_name,
                    {
                        "ResolutionTokenMap": {
                            "type": "STRING",
                            "value": json.dumps({"map": self._PRIOR_TOKENS}),
                        }
                    },
                )
            ]
        )
        reminder = Reminder(
            id=reminder_name,
            list_id="List/LIST-001",
            title="Tokens",
            record_change_tag="ctag-rem",
            recurrence_rule_ids=["RR-1"],
            attachment_ids=["ATT-1"],
        )
        rule = RecurrenceRule(id="RecurrenceRule/RR-1", reminder_id=reminder_name)
        attachment = URLAttachment(id="Attachment/ATT-1", reminder_id=reminder_name)
        call_args: dict[str, tuple[Any, ...]] = {
            "create_recurrence_rule": (reminder,),
            "delete_recurrence_rule": (reminder, rule),
            "create_url_attachment": (reminder, "https://example.com"),
            "delete_attachment": (reminder, attachment),
            "add_location_trigger": (reminder,),
        }

        getattr(svc, operation)(*call_args[operation])

        svc._raw.lookup.assert_called_once()
        assert svc._raw.lookup.call_args.kwargs["record_names"] == [reminder_name]
        reminder_op = svc._raw.modify.call_args.kwargs["operations"][0]
        assert reminder_op.record.recordName == reminder_name
        assert field_name in reminder_op.record.fields
        tokens = json.loads(reminder_op.record.fields["ResolutionTokenMap"].value)[
            "map"
        ]
        for kept in ("dueDate", "titleDocument", "hashtagIDs"):
            assert tokens[kept] == self._PRIOR_TOKENS[kept]
        assert tokens["lastModifiedDate"]["counter"] == 7
        assert tokens[token_name]["counter"] == 1

    def test_linked_id_write_without_server_copy_starts_fresh_tokens(self) -> None:
        """A reminder the server cannot find gets a token map of its own."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.modify.return_value = self._ok_modify()
        svc._raw.lookup.return_value = CKLookupResponse(
            records=[
                CKErrorItem(
                    recordName="Reminder/GONE",
                    serverErrorCode="NOT_FOUND",
                    reason="missing",
                )
            ]
        )
        reminder = Reminder(id="Reminder/GONE", list_id="List/L", title="Gone")

        svc.create_recurrence_rule(reminder)

        reminder_op = svc._raw.modify.call_args.kwargs["operations"][0]
        tokens = json.loads(reminder_op.record.fields["ResolutionTokenMap"].value)
        assert set(tokens["map"]) == {"recurrenceRuleIDs", "lastModifiedDate"}

    def test_create_url_attachment_normalizes_shorthand_reminder_ids(self) -> None:
        """Shorthand reminder IDs are normalized when creating a URL attachment."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.modify.return_value = CKModifyResponse(
            records=[
                self._ack("Reminder/REM-ATT", "Reminder", "ctag-rem-new"),
                self._ack("Attachment/ATT-NEW", "Attachment", "ctag-att-new"),
            ],
            syncToken="mock-sync",
        )

        with patch("uuid.uuid4", return_value="ATT-NEW"):
            attachment = svc.create_url_attachment(
                reminder=Reminder(
                    id="REM-ATT",
                    list_id="List/LIST-001",
                    title="Attachment reminder",
                    record_change_tag="ctag-rem-old",
                    attachment_ids=[],
                ),
                url="https://example.com",
            )

        operations = svc._raw.modify.call_args.kwargs["operations"]
        assert operations[0].record.recordName == "Reminder/REM-ATT"
        assert (
            operations[1].record.fields["Reminder"].value.recordName
            == "Reminder/REM-ATT"
        )
        assert operations[1].record.parent.recordName == "Reminder/REM-ATT"
        assert attachment.reminder_id == "Reminder/REM-ATT"

    def test_update_attachment_rejects_noop(self) -> None:
        """Updating an attachment with no changes raises ValueError."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()

        attachment = URLAttachment(
            id="Attachment/A-NOOP",
            reminder_id="Reminder/REM-ATT",
            url="https://example.com",
            record_change_tag="ctag-att",
        )

        with pytest.raises(ValueError, match="No attachment fields"):
            svc.update_attachment(attachment)

        svc._raw.modify.assert_not_called()

    def test_update_image_attachment_validates_before_modify(self) -> None:
        """Image attachment updates are validated before modifying."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()

        attachment = ImageAttachment(
            id="Attachment/A-IMG",
            reminder_id="Reminder/REM-ATT",
            file_asset_url="https://example.com/file.jpg",
            filename="file.jpg",
            file_size=10,
            width=100,
            height=50,
            record_change_tag="ctag-att",
        )

        with pytest.raises(ValidationError):
            svc.update_attachment(attachment, width=-1)

        svc._raw.modify.assert_not_called()

    def test_create_update_delete_recurrence_rule(self) -> None:
        """Creating, updating, and deleting recurrence rules works."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.modify.return_value = self._ok_modify()

        reminder = Reminder(
            id="Reminder/REM-RR",
            list_id="List/LIST-001",
            title="Recurring reminder",
            record_change_tag="ctag-rem",
            recurrence_rule_ids=[],
        )

        rr = svc.create_recurrence_rule(
            reminder=reminder,
            frequency=RecurrenceFrequency.WEEKLY,
            interval=2,
            occurrence_count=0,
            first_day_of_week=1,
            days_of_the_week=[
                RecurrenceDayOfWeek(day_of_the_week=2),
                RecurrenceDayOfWeek(day_of_the_week=4, week_number=1),
            ],
            days_of_the_month=[1, 15],
        )
        assert rr.id.startswith("RecurrenceRule/")
        assert rr.frequency == RecurrenceFrequency.WEEKLY
        assert len(reminder.recurrence_rule_ids) == 1
        create_ops = svc._raw.modify.call_args.kwargs["operations"]
        assert create_ops[1].record.recordType == "RecurrenceRule"
        create_fields = create_ops[1].record.fields
        assert create_fields["Frequency"].value == int(RecurrenceFrequency.WEEKLY)
        assert create_fields["DaysOfTheMonth"].type_tag == "BYTES"
        assert json.loads(create_fields["DaysOfTheMonth"].value) == [1, 15]
        for unset in ("MonthsOfTheYear", "WeeksOfTheYear", "DaysOfTheYear"):
            assert unset not in create_fields
        assert "SetPositions" not in create_fields
        assert json.loads(create_fields["DaysOfTheWeek"].value) == [
            {"dayOfTheWeek": 2, "weekNumber": 0},
            {"dayOfTheWeek": 4, "weekNumber": 1},
        ]

        svc._raw.modify.reset_mock()
        svc._raw.modify.return_value = self._ok_modify()
        svc.update_recurrence_rule(
            rr,
            interval=3,
            occurrence_count=5,
            days_of_the_month=[],
            set_positions=[2],
        )
        assert rr.interval == 3
        assert rr.occurrence_count == 5
        assert rr.days_of_the_month == []
        assert rr.set_positions == [2]
        update_ops = svc._raw.modify.call_args.kwargs["operations"]
        assert len(update_ops) == 1
        assert update_ops[0].record.fields["Interval"].value == 3
        assert update_ops[0].record.fields["OccurrenceCount"].value == 5
        assert update_ops[0].record.fields["DaysOfTheMonth"].type_tag == "BYTES"
        assert json.loads(update_ops[0].record.fields["DaysOfTheMonth"].value) == []
        assert json.loads(update_ops[0].record.fields["SetPositions"].value) == [2]

        svc._raw.modify.reset_mock()
        svc._raw.modify.return_value = self._ok_modify()
        svc.delete_recurrence_rule(reminder, rr)
        assert reminder.recurrence_rule_ids == []
        delete_ops = svc._raw.modify.call_args.kwargs["operations"]
        assert len(delete_ops) == 2
        assert delete_ops[1].record.fields["Deleted"].value == 1

    def test_delete_recurrence_rule_rejects_mismatched_parent(self) -> None:
        """Deleting a recurrence rule with a mismatched parent raises ValueError."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()

        reminder = Reminder(
            id="Reminder/REM-RR",
            list_id="List/LIST-001",
            title="Recurring reminder",
            record_change_tag="ctag-rem",
            recurrence_rule_ids=["RR-1"],
        )
        recurrence_rule = RecurrenceRule(
            id="RecurrenceRule/RR-1",
            reminder_id="Reminder/OTHER-REMINDER",
            record_change_tag="ctag-rr",
        )

        with pytest.raises(ValueError, match="RecurrenceRule child"):
            svc.delete_recurrence_rule(reminder, recurrence_rule)

        svc._raw.modify.assert_not_called()
        assert reminder.recurrence_rule_ids == ["RR-1"]

    def test_create_recurrence_rule_validates_before_modify(self) -> None:
        """Recurrence rules are validated before modifying."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()

        reminder = Reminder(
            id="Reminder/REM-RR",
            list_id="List/LIST-001",
            title="Recurring reminder",
            record_change_tag="ctag-rem",
            recurrence_rule_ids=[],
        )

        with pytest.raises(ValidationError):
            svc.create_recurrence_rule(
                reminder=reminder,
                frequency=RecurrenceFrequency.WEEKLY,
                interval=0,
            )

        svc._raw.modify.assert_not_called()

    def test_update_recurrence_rule_rejects_noop(self) -> None:
        """Updating a recurrence rule with no changes raises ValueError."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()

        recurrence_rule = RecurrenceRule(
            id="RecurrenceRule/RR-NOOP",
            reminder_id="Reminder/REM-RR",
            record_change_tag="ctag-rr",
        )

        with pytest.raises(ValueError, match="No recurrence rule fields"):
            svc.update_recurrence_rule(recurrence_rule)

        svc._raw.modify.assert_not_called()

    def test_delete_marks_reminder_deleted_and_modified(self) -> None:
        """Deleting marks the reminder deleted and sets LastModifiedDate."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.modify.return_value = self._ok_modify()

        reminder = Reminder(
            id="Reminder/REM-DEL",
            list_id="List/LIST-001",
            title="Delete me",
            record_change_tag="ctag-rem",
            deleted=False,
        )

        svc.delete(reminder)

        assert reminder.deleted is True
        assert reminder.modified is not None
        delete_ops = svc._raw.modify.call_args.kwargs["operations"]
        expected_modified = delete_ops[0].record.fields["LastModifiedDate"].value
        assert reminder.modified == expected_modified

    def test_update_persists_editable_reminder_fields(self) -> None:
        """Updating persists all editable reminder fields."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.modify.return_value = CKModifyResponse(
            records=[self._ack("Reminder/REM-UPD-ALL", "Reminder", "new-reminder-tag")],
            syncToken="mock-sync",
        )

        due_date = datetime(2026, 3, 15, 10, 0, tzinfo=timezone.utc)
        completed_date = datetime(2026, 3, 15, 9, 30, tzinfo=timezone.utc)
        reminder = Reminder(
            id="Reminder/REM-UPD-ALL",
            list_id="List/LIST-001",
            title="Reminder",
            desc="Body",
            completed=True,
            completed_date=completed_date,
            due_date=due_date,
            priority=1,
            flagged=True,
            all_day=True,
            time_zone="Europe/Paris",
            parent_reminder_id="PARENT-001",
            record_change_tag="old-reminder-tag",
        )

        svc.update(reminder)

        update_op = svc._raw.modify.call_args.kwargs["operations"][0]
        fields = update_op.record.fields
        assert fields["Completed"].value == 1
        assert fields["CompletionDate"].value == completed_date
        assert fields["Priority"].value == 1
        assert fields["Flagged"].value == 1
        assert fields["AllDay"].value == 1
        assert fields["DueDate"].value == due_date
        assert fields["TimeZone"].value == "Europe/Paris"
        assert fields["ParentReminder"].value.recordName == "Reminder/PARENT-001"
        assert reminder.record_change_tag == "new-reminder-tag"
        assert reminder.modified == fields["LastModifiedDate"].value

    def test_update_normalizes_shorthand_reminder_ids(self) -> None:
        """Updating normalizes shorthand reminder IDs."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.modify.return_value = CKModifyResponse(
            records=[self._ack("Reminder/REM-UPD-SHORT", "Reminder", "new-rem-tag")],
            syncToken="mock-sync",
        )

        reminder = Reminder(
            id="REM-UPD-SHORT",
            list_id="List/LIST-001",
            title="Reminder",
            desc="Body",
            parent_reminder_id="PARENT-001",
            record_change_tag="old-rem-tag",
        )

        svc.update(reminder)

        update_op = svc._raw.modify.call_args.kwargs["operations"][0]
        assert update_op.record.recordName == "Reminder/REM-UPD-SHORT"
        assert (
            update_op.record.fields["ParentReminder"].value.recordName
            == "Reminder/PARENT-001"
        )

    def test_update_can_clear_optional_reminder_fields(self) -> None:
        """Updating can clear optional reminder fields."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.modify.return_value = CKModifyResponse(
            records=[
                self._ack("Reminder/REM-UPD-CLEAR", "Reminder", "new-reminder-tag")
            ],
            syncToken="mock-sync",
        )

        reminder = Reminder(
            id="Reminder/REM-UPD-CLEAR",
            list_id="List/LIST-001",
            title="Reminder",
            desc="Body",
            due_date=None,
            time_zone=None,
            parent_reminder_id=None,
            record_change_tag="old-reminder-tag",
        )

        svc.update(reminder)

        update_op = svc._raw.modify.call_args.kwargs["operations"][0]
        fields = update_op.record.fields
        assert fields["DueDate"].value is None
        assert fields["TimeZone"].value is None
        assert fields["ParentReminder"].value is None

        token_map = json.loads(fields["ResolutionTokenMap"].value)
        assert "dueDate" in token_map["map"]
        assert "timeZone" in token_map["map"]
        assert "parentReminder" in token_map["map"]

    def test_update_sets_completion_date_when_marked_completed_without_one(
        self,
    ) -> None:
        """Marking complete without a date sets a completion date."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.modify.return_value = CKModifyResponse(
            records=[
                self._ack("Reminder/REM-UPD-COMPLETE", "Reminder", "new-reminder-tag")
            ],
            syncToken="mock-sync",
        )

        reminder = Reminder(
            id="Reminder/REM-UPD-COMPLETE",
            list_id="List/LIST-001",
            title="Reminder",
            completed=True,
            completed_date=None,
            record_change_tag="old-reminder-tag",
        )

        svc.update(reminder)

        update_op = svc._raw.modify.call_args.kwargs["operations"][0]
        completion_value = update_op.record.fields["CompletionDate"].value
        assert completion_value is not None
        assert reminder.completed_date == completion_value

    def test_update_clears_completion_date_when_marked_incomplete(self) -> None:
        """Marking incomplete clears the completion date."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.modify.return_value = CKModifyResponse(
            records=[
                self._ack(
                    "Reminder/REM-UPD-INCOMPLETE",
                    "Reminder",
                    "new-reminder-tag",
                )
            ],
            syncToken="mock-sync",
        )

        reminder = Reminder(
            id="Reminder/REM-UPD-INCOMPLETE",
            list_id="List/LIST-001",
            title="Reminder",
            completed=False,
            completed_date=datetime(2026, 3, 15, 9, 30, tzinfo=timezone.utc),
            record_change_tag="old-reminder-tag",
        )

        svc.update(reminder)

        update_op = svc._raw.modify.call_args.kwargs["operations"][0]
        assert update_op.record.fields["CompletionDate"].value is None
        assert reminder.completed_date is None

    def test_create_hashtag_hydrates_record_change_tags(self) -> None:
        """Creating a hashtag hydrates record change tags."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()

        def _side_effect(**kwargs: Any) -> CKModifyResponse:
            reminder_name = kwargs["operations"][0].record.recordName
            hashtag_name = kwargs["operations"][1].record.recordName
            return CKModifyResponse(
                records=[
                    self._ack(reminder_name, "Reminder", "ctag-rem-new"),
                    self._ack(hashtag_name, "Hashtag", "ctag-hash-new"),
                ],
                syncToken="mock-sync",
            )

        svc._raw.modify.side_effect = _side_effect

        reminder = Reminder(
            id="Reminder/REM-TAG-CTAG",
            list_id="List/LIST-001",
            title="Hashtag reminder",
            record_change_tag="ctag-rem-old",
            hashtag_ids=[],
        )
        hashtag = svc.create_hashtag(reminder, "travel")

        assert reminder.record_change_tag == "ctag-rem-new"
        assert hashtag.record_change_tag == "ctag-hash-new"

    def test_create_hashtag_name_round_trips_via_mapper(self) -> None:
        """Hashtag names round-trip through the record mapper."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.modify.return_value = self._ok_modify()

        reminder = Reminder(
            id="Reminder/REM-TAG-ROUNDTRIP",
            list_id="List/LIST-001",
            title="Hashtag reminder",
            record_change_tag="ctag-rem-old",
            hashtag_ids=[],
        )

        svc.create_hashtag(reminder, "travel")

        name_field = (
            svc._raw.modify.call_args.kwargs["operations"][1].record.fields["Name"].root
        )
        parsed = svc._record_to_hashtag(
            _ck_record(
                "Hashtag",
                "Hashtag/HASH-ROUNDTRIP",
                {
                    "Name": {
                        "type": name_field.type,
                        "value": name_field.value,
                        "isEncrypted": name_field.isEncrypted,
                    },
                    "Reminder": {
                        "type": "REFERENCE",
                        "value": {
                            "recordName": "Reminder/REM-TAG-ROUNDTRIP",
                            "action": "VALIDATE",
                        },
                    },
                },
            )
        )

        assert parsed.name == "travel"

    def test_create_url_attachment_hydrates_record_change_tags(self) -> None:
        """Creating a URL attachment hydrates record change tags."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()

        def _side_effect(**kwargs: Any) -> CKModifyResponse:
            reminder_name = kwargs["operations"][0].record.recordName
            attachment_name = kwargs["operations"][1].record.recordName
            return CKModifyResponse(
                records=[
                    self._ack(reminder_name, "Reminder", "ctag-rem-new"),
                    self._ack(attachment_name, "Attachment", "ctag-att-new"),
                ],
                syncToken="mock-sync",
            )

        svc._raw.modify.side_effect = _side_effect

        reminder = Reminder(
            id="Reminder/REM-ATT-CTAG",
            list_id="List/LIST-001",
            title="Attachment reminder",
            record_change_tag="ctag-rem-old",
            attachment_ids=[],
        )
        attachment = svc.create_url_attachment(
            reminder=reminder, url="https://example.com"
        )

        assert reminder.record_change_tag == "ctag-rem-new"
        assert attachment.record_change_tag == "ctag-att-new"

    def test_create_recurrence_rule_hydrates_record_change_tags(self) -> None:
        """Creating a recurrence rule hydrates record change tags."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()

        def _side_effect(**kwargs: Any) -> CKModifyResponse:
            reminder_name = kwargs["operations"][0].record.recordName
            recurrence_name = kwargs["operations"][1].record.recordName
            return CKModifyResponse(
                records=[
                    self._ack(reminder_name, "Reminder", "ctag-rem-new"),
                    self._ack(recurrence_name, "RecurrenceRule", "ctag-rr-new"),
                ],
                syncToken="mock-sync",
            )

        svc._raw.modify.side_effect = _side_effect

        reminder = Reminder(
            id="Reminder/REM-RR-CTAG",
            list_id="List/LIST-001",
            title="Recurring reminder",
            record_change_tag="ctag-rem-old",
            recurrence_rule_ids=[],
        )
        rr = svc.create_recurrence_rule(reminder=reminder)

        assert reminder.record_change_tag == "ctag-rem-new"
        assert rr.record_change_tag == "ctag-rr-new"

    def test_update_methods_refresh_record_change_tag(self) -> None:
        """Update methods refresh record change tags."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()

        def _side_effect(**kwargs: Any) -> CKModifyResponse:
            operation = kwargs["operations"][0]
            record_name = operation.record.recordName
            record_type = operation.record.recordType
            return CKModifyResponse(
                records=[
                    self._ack(
                        record_name, record_type, f"new-{record_type.lower()}-tag"
                    )
                ],
                syncToken="mock-sync",
            )

        svc._raw.modify.side_effect = _side_effect

        reminder = Reminder(
            id="Reminder/REM-UPD",
            list_id="List/LIST-001",
            title="Reminder",
            desc="Body",
            record_change_tag="old-reminder-tag",
        )
        svc.update(reminder)
        assert reminder.record_change_tag == "new-reminder-tag"

        hashtag = Hashtag(
            id="Hashtag/H-UPD",
            name="old",
            reminder_id=reminder.id,
            record_change_tag="old-hashtag-tag",
        )
        svc.update_hashtag(hashtag, "new")
        assert hashtag.record_change_tag == "new-hashtag-tag"

        attachment = URLAttachment(
            id="Attachment/A-UPD",
            reminder_id=reminder.id,
            url="https://example.com",
            record_change_tag="old-attachment-tag",
        )
        svc.update_attachment(attachment, url="https://example.org")
        assert attachment.record_change_tag == "new-attachment-tag"

        recurrence_rule = RecurrenceRule(
            id="RecurrenceRule/RR-UPD",
            reminder_id=reminder.id,
            record_change_tag="old-recurrencerule-tag",
        )
        svc.update_recurrence_rule(recurrence_rule, interval=2)
        assert recurrence_rule.record_change_tag == "new-recurrencerule-tag"

    def test_update_hashtag_writes_encrypted_string_name_field(self) -> None:
        """Updating a hashtag writes an encrypted string name field."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.modify.return_value = self._ok_modify()

        hashtag = Hashtag(
            id="Hashtag/H-UPD-ENC",
            name="old",
            reminder_id="Reminder/REM-UPD-ENC",
            record_change_tag="old-hashtag-tag",
        )
        svc.update_hashtag(hashtag, "chores")

        operation = svc._raw.modify.call_args.kwargs["operations"][0]
        name_field = operation.record.fields["Name"].root
        assert name_field.type == "STRING"
        assert name_field.value == "chores"
        assert name_field.isEncrypted is True

        parsed = svc._record_to_hashtag(
            _ck_record(
                "Hashtag",
                "Hashtag/H-UPD-ENC",
                {
                    "Name": {
                        "type": name_field.type,
                        "value": name_field.value,
                        "isEncrypted": name_field.isEncrypted,
                    },
                    "Reminder": {
                        "type": "REFERENCE",
                        "value": {
                            "recordName": "Reminder/REM-UPD-ENC",
                            "action": "VALIDATE",
                        },
                    },
                },
            )
        )
        assert parsed.name == "chores"


class TestReminderReadPaths:
    """Validate reminders() and list_reminders() query behavior."""

    @pytest.fixture(autouse=True)
    def _lists_from_changes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Private lists come from the changes feed in these tests."""
        monkeypatch.setattr(RemindersReadAPI, "_private_list_query", lambda self: None)

    LIST_A = "List/LIST-A"
    LIST_B = "List/LIST-B"

    @staticmethod
    def _reminder_record(
        reminder_id: str, list_id: str, **fields: dict[str, Any]
    ) -> CKRecord:
        return _ck_record(
            "Reminder",
            reminder_id,
            {
                "List": {
                    "type": "REFERENCE",
                    "value": {"recordName": list_id, "action": "VALIDATE"},
                },
                "Completed": {"type": "INT64", "value": 0},
                "Priority": {"type": "INT64", "value": 0},
                "Flagged": {"type": "INT64", "value": 0},
                "AllDay": {"type": "INT64", "value": 0},
                "Deleted": {"type": "INT64", "value": 0},
                **fields,
            },
        )

    @staticmethod
    def _alarm_record(
        alarm_id: str,
        reminder_id: str,
        trigger_id: str,
    ) -> CKRecord:
        return _ck_record(
            "Alarm",
            alarm_id,
            {
                "AlarmUID": {"type": "STRING", "value": alarm_id.split("/", 1)[1]},
                "Reminder": {
                    "type": "REFERENCE",
                    "value": {"recordName": reminder_id, "action": "VALIDATE"},
                },
                "TriggerID": {"type": "STRING", "value": trigger_id.split("/", 1)[1]},
            },
        )

    @staticmethod
    def _trigger_record(trigger_id: str, alarm_id: str) -> CKRecord:
        return _ck_record(
            "AlarmTrigger",
            trigger_id,
            {
                "Type": {"type": "STRING", "value": "Location"},
                "Alarm": {
                    "type": "REFERENCE",
                    "value": {"recordName": alarm_id, "action": "VALIDATE"},
                },
                "Title": {"type": "STRING", "value": "Test Trigger"},
                "Address": {"type": "STRING", "value": "Test Address"},
                "Latitude": {"type": "DOUBLE", "value": 48.0},
                "Longitude": {"type": "DOUBLE", "value": 2.0},
                "Radius": {"type": "DOUBLE", "value": 100.0},
                "Proximity": {"type": "INT64", "value": 1},
                "LocationUID": {"type": "STRING", "value": "LOC-1"},
            },
        )

    @staticmethod
    def _attachment_record(attachment_id: str, reminder_id: str) -> CKRecord:
        return _ck_record(
            "Attachment",
            attachment_id,
            {
                "Type": {"type": "STRING", "value": "URL"},
                "Reminder": {
                    "type": "REFERENCE",
                    "value": {"recordName": reminder_id, "action": "VALIDATE"},
                },
                "URL": {"type": "STRING", "value": "https://example.com"},
                "UTI": {"type": "STRING", "value": "public.url"},
            },
        )

    @staticmethod
    def _hashtag_record(hashtag_id: str, reminder_id: str) -> CKRecord:
        return _ck_record(
            "Hashtag",
            hashtag_id,
            {
                "Name": {"type": "STRING", "value": "tag"},
                "Reminder": {
                    "type": "REFERENCE",
                    "value": {"recordName": reminder_id, "action": "VALIDATE"},
                },
            },
        )

    @staticmethod
    def _recurrence_rule_record(recurrence_id: str, reminder_id: str) -> CKRecord:
        return _ck_record(
            "RecurrenceRule",
            recurrence_id,
            {
                "Reminder": {
                    "type": "REFERENCE",
                    "value": {"recordName": reminder_id, "action": "VALIDATE"},
                },
                "Frequency": {"type": "INT64", "value": 1},
                "Interval": {"type": "INT64", "value": 1},
                "OccurrenceCount": {"type": "INT64", "value": 0},
                "FirstDayOfTheWeek": {"type": "INT64", "value": 1},
            },
        )

    @staticmethod
    def _changes_response(
        records: list[CKRecord | CKErrorItem | CKTombstoneRecord],
        sync_token: str,
        more_coming: bool,
    ) -> CKZoneChangesResponse:
        return CKZoneChangesResponse(
            zones=[
                CKZoneChangesZone(
                    records=records,
                    moreComing=more_coming,
                    syncToken=sync_token,
                    zoneID=CKZoneID(
                        zoneName="Reminders", zoneType="REGULAR_CUSTOM_ZONE"
                    ),
                )
            ]
        )

    def test_reminders_aggregates_from_list_reminders(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """reminders() aggregates and dedupes across lists."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()

        rem_a = Reminder(id="Reminder/A", list_id=self.LIST_A, title="A")
        rem_b = Reminder(id="Reminder/B", list_id=self.LIST_B, title="B")

        lists_mock = MagicMock(
            return_value=[
                RemindersList(id=self.LIST_A, title="List A"),
                RemindersList(id=self.LIST_B, title="List B"),
            ]
        )
        monkeypatch.setattr(svc, "lists", lists_mock)
        list_reminders_mock = MagicMock(
            side_effect=[
                ListRemindersResult(
                    reminders=[rem_a],
                    alarms={},
                    triggers={},
                    attachments={},
                    hashtags={},
                    recurrence_rules={},
                ),
                ListRemindersResult(
                    reminders=[rem_b, rem_a],
                    alarms={},
                    triggers={},
                    attachments={},
                    hashtags={},
                    recurrence_rules={},
                ),  # duplicate across lists -> dedup
            ]
        )
        monkeypatch.setattr(svc, "list_reminders", list_reminders_mock)

        out = list(svc.reminders())
        assert [r.id for r in out] == ["Reminder/A", "Reminder/B"]
        assert list_reminders_mock.call_count == 2
        assert list_reminders_mock.call_args_list[0].kwargs == {
            "list_id": RemindersList(id=self.LIST_A, title="List A"),
            "include_completed": True,
            "results_limit": 200,
        }
        assert list_reminders_mock.call_args_list[1].kwargs == {
            "list_id": RemindersList(id=self.LIST_B, title="List B"),
            "include_completed": True,
            "results_limit": 200,
        }
        assert svc._raw.query.call_count == 0
        assert svc._raw.changes.call_count == 0

    def test_lists_stops_when_changes_returns_no_zones(self) -> None:
        """lists() stops when zone changes return no zones."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.changes.return_value = CKZoneChangesResponse(zones=[])
        svc._shared_raw = MagicMock()
        svc._shared_raw.zones_list.return_value = CKZoneListResponse(zones=[])

        out = list(svc.lists())
        assert not out
        assert svc._raw.changes.call_count == 1
        svc._shared_raw.zones_list.assert_called_once_with()

    def test_lists_includes_lists_from_shared_zones(self) -> None:
        """Shared list discovery reads each zone and retains its routing data."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.changes.return_value = CKZoneChangesResponse(zones=[])
        shared_zone = CKZoneID(
            zoneName="Reminders",
            ownerRecordName="OWNER",
            zoneType="REGULAR_CUSTOM_ZONE",
        )
        svc._shared_raw = MagicMock()
        svc._shared_raw.zones_list.return_value = CKZoneListResponse(
            zones=[CKZoneListZone(zoneID=shared_zone)]
        )
        svc._shared_raw.query.return_value = CKQueryResponse(
            records=[_ck_record("List", "List/SHARED", {"Name": {"value": "Shared"}})],
            continuationMarker=None,
        )

        lists = list(svc.lists())

        assert len(lists) == 1
        assert (lists[0].scope, lists[0].zone_name, lists[0].zone_owner) == (
            "shared",
            "Reminders",
            "OWNER",
        )
        svc._shared_raw.changes.assert_not_called()
        query_zone = svc._shared_raw.query.call_args.kwargs["zone_id"]
        assert (query_zone.zoneName, query_zone.ownerRecordName) == (
            "Reminders",
            "OWNER",
        )
        assert svc._shared_raw.query.call_args.kwargs["query"].recordType == "Lists"

    @pytest.mark.parametrize(
        "entry_point", ["list_reminders", "reminders", "discovered"]
    )
    def test_shared_list_query_resolves_scope(self, entry_point: str) -> None:
        """Both fresh-ID queries and discovered-list queries use the shared owner."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.changes.return_value = CKZoneChangesResponse(zones=[])
        svc._shared_raw = MagicMock()
        svc._shared_raw.zones_list.return_value = CKZoneListResponse(
            zones=[
                CKZoneListZone(
                    zoneID=CKZoneID(
                        zoneName="SharedZone",
                        ownerRecordName="OWNER",
                        zoneType="REGULAR_CUSTOM_ZONE",
                    )
                )
            ]
        )
        svc._shared_raw.query.side_effect = [
            CKQueryResponse(
                records=[
                    _ck_record("List", "List/SHARED", {"Name": {"value": "Shared"}})
                ],
                continuationMarker=None,
            ),
            CKQueryResponse(records=[]),
        ]

        if entry_point == "reminders":
            assert not list(svc.reminders(list_id="List/SHARED"))
        else:
            if entry_point == "discovered":
                assert list(svc.lists())[0].id == "List/SHARED"
            svc.list_reminders(list_id="List/SHARED")

        zone_id = svc._shared_raw.query.call_args.kwargs["zone_id"]
        assert (zone_id.zoneName, zone_id.ownerRecordName) == ("SharedZone", "OWNER")
        svc._shared_raw.zones_list.assert_called_once()
        svc._raw.query.assert_not_called()

    def test_lists_continues_after_shared_zone_error(self) -> None:
        """An unavailable shared zone does not hide lists in later zones."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.changes.return_value = CKZoneChangesResponse(zones=[])
        svc._shared_raw = MagicMock()
        svc._shared_raw.zones_list.return_value = CKZoneListResponse(
            zones=[
                CKZoneListZone(
                    zoneID=CKZoneID(
                        zoneName="Reminders",
                        ownerRecordName=owner,
                        zoneType="REGULAR_CUSTOM_ZONE",
                    )
                )
                for owner in ["UNAVAILABLE", "AVAILABLE"]
            ]
        )
        svc._shared_raw.query.side_effect = RemindersApiError("List query failed")
        svc._shared_raw.changes.side_effect = [
            RemindersApiError("Zone changes failed"),
            self._changes_response(
                [_ck_record("List", "List/SHARED", {"Name": {"value": "Shared"}})],
                sync_token="shared-token",
                more_coming=False,
            ),
        ]

        lists = list(svc.lists())

        assert [(item.id, item.zone_owner) for item in lists] == [
            ("List/SHARED", "AVAILABLE")
        ]
        assert svc._shared_raw.changes.call_count == 2

    def test_duplicate_list_ids_retain_distinct_shared_routes(self) -> None:
        """List models disambiguate IDs that exist in multiple shared zones."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.changes.return_value = CKZoneChangesResponse(zones=[])
        svc._shared_raw = MagicMock()
        svc._shared_raw.zones_list.return_value = CKZoneListResponse(
            zones=[
                CKZoneListZone(
                    zoneID=CKZoneID(
                        zoneName="Reminders",
                        ownerRecordName=owner,
                        zoneType="REGULAR_CUSTOM_ZONE",
                    )
                )
                for owner in ["OWNER-A", "OWNER-B"]
            ]
        )
        svc._shared_raw.changes.return_value = self._changes_response(
            [_ck_record("List", "List/SAME", {"Name": {"value": "Shared"}})],
            sync_token="shared-token",
            more_coming=False,
        )
        compound_response = CKQueryResponse(
            records=[
                _ck_record(
                    "Reminder",
                    "Reminder/SAME",
                    {
                        "List": {
                            "type": "REFERENCE",
                            "value": {"recordName": "List/SAME", "action": "VALIDATE"},
                        }
                    },
                )
            ]
        )

        def query_side_effect(*, query: Any, **_kwargs: Any) -> CKQueryResponse:
            """Fail List discovery queries; serve compound reminder queries."""
            if query.recordType == "Lists":
                raise RemindersApiError("List query failed")
            return compound_response

        svc._shared_raw.query.side_effect = query_side_effect

        lists = list(svc.lists())
        assert len(svc._list_zones) == 2
        for item in lists:
            batch = svc.list_reminders(item)
            assert (
                svc._shared_raw.query.call_args.kwargs["zone_id"].ownerRecordName
                == item.zone_owner
            )
            assert batch.reminders[0].zone_owner == item.zone_owner
        with pytest.raises(ValueError, match="Ambiguous list ID"):
            svc.list_reminders("List/SAME")
        reminders = list(svc.reminders())
        assert [(item.id, item.zone_owner) for item in reminders] == [
            ("Reminder/SAME", "OWNER-A"),
            ("Reminder/SAME", "OWNER-B"),
        ]
        svc._raw.query.assert_not_called()

    @pytest.mark.parametrize(
        "operation",
        [
            "update",
            "delete",
            "tags_for",
            "attachments_for",
            "recurrence_rules_for",
            "alarms_for",
        ],
    )
    def test_shared_reminder_operations_use_shared_zone(self, operation: str) -> None:
        """Follow-up operations retain the shared database and owner."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._shared_raw = MagicMock()
        svc._shared_raw.lookup.return_value = CKLookupResponse(records=[])
        svc._shared_raw.modify.return_value = CKModifyResponse(
            records=[], syncToken="mock"
        )
        reminder = Reminder(
            id="Reminder/SHARED",
            list_id="List/SHARED",
            title="Shared",
            scope="shared",
            zone_name="SharedZone",
            zone_owner="OWNER",
            alarm_ids=["ALARM"],
            hashtag_ids=["TAG"],
            attachment_ids=["ATTACHMENT"],
            recurrence_rule_ids=["RULE"],
        )

        getattr(svc, operation)(reminder)

        calls = (
            svc._shared_raw.lookup.call_args_list
            + svc._shared_raw.modify.call_args_list
        )
        assert calls
        for call in calls:
            assert call.kwargs["zone_id"].zoneName == "SharedZone"
            assert call.kwargs["zone_id"].ownerRecordName == "OWNER"
        svc._raw.lookup.assert_not_called()
        svc._raw.modify.assert_not_called()

    def test_shared_get_retains_route_for_later_operations(self) -> None:
        """Explicit list context routes lookup and remains on the returned model."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._shared_raw = MagicMock()
        svc._shared_raw.lookup.return_value = CKLookupResponse(
            records=[
                _ck_record(
                    "Reminder",
                    "Reminder/SHARED",
                    {
                        "List": {
                            "type": "REFERENCE",
                            "value": {
                                "recordName": "List/SHARED",
                                "action": "VALIDATE",
                            },
                        },
                    },
                )
            ]
        )
        context = RemindersList(
            id="List/SHARED",
            title="Shared",
            scope="shared",
            zone_name="SharedZone",
            zone_owner="OWNER",
        )

        reminder = svc.get("Reminder/SHARED", list_context=context)

        assert (reminder.scope, reminder.zone_name, reminder.zone_owner) == (
            "shared",
            "SharedZone",
            "OWNER",
        )
        assert (
            svc._shared_raw.lookup.call_args.kwargs["zone_id"].ownerRecordName
            == "OWNER"
        )
        svc._raw.lookup.assert_not_called()

    def test_explicit_private_reminder_route_ignores_shared_id_collision(self) -> None:
        """A fetched private reminder remains private even if its list ID collides."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._shared_raw = MagicMock()
        for scope, owner in [("private", None), ("shared", "OWNER")]:
            item = RemindersList(
                id="List/SAME", title="Same", scope=scope, zone_owner=owner
            )
            svc._list_zones[(item.id, item.scope, item.zone_name, item.zone_owner)] = (
                item
            )
        reminder = Reminder(
            id="Reminder/SAME", list_id="List/SAME", title="Private", scope="private"
        )
        svc._raw.lookup.return_value = CKLookupResponse(records=[])
        svc._raw.modify.return_value = CKModifyResponse(records=[], syncToken="mock")

        svc.update(reminder)

        assert svc._raw.modify.call_args.kwargs["zone_id"].ownerRecordName is None
        svc._shared_raw.modify.assert_not_called()

    def test_lists_propagates_shared_zone_auth_error(self) -> None:
        """Authentication failures must not be mistaken for unavailable zones."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.changes.return_value = CKZoneChangesResponse(zones=[])
        svc._shared_raw = MagicMock()
        svc._shared_raw.zones_list.return_value = CKZoneListResponse(
            zones=[
                CKZoneListZone(
                    zoneID=CKZoneID(
                        zoneName="Reminders", zoneType="REGULAR_CUSTOM_ZONE"
                    )
                )
            ]
        )
        svc._shared_raw.query.side_effect = RemindersApiError("List query failed")
        svc._shared_raw.changes.side_effect = RemindersAuthError(
            "Authentication failed"
        )

        with pytest.raises(RemindersAuthError, match="Authentication failed"):
            list(svc.lists())

    def test_lists_raises_on_error_item(self) -> None:
        """lists() raises on a per-record error item."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.changes.return_value = self._changes_response(
            [
                CKErrorItem(
                    serverErrorCode="ACCESS_DENIED",
                    reason="Permission denied",
                    recordName="List/LIST-A",
                )
            ],
            sync_token="tok-1",
            more_coming=False,
        )

        with pytest.raises(RemindersApiError, match="List/LIST-A"):
            list(svc.lists())

    def test_reminders_applies_list_filter(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """reminders() applies a list filter."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()

        rem_a = Reminder(id="Reminder/A", list_id=self.LIST_A, title="A")
        rem_b = Reminder(id="Reminder/B", list_id=self.LIST_A, title="B")

        lists_mock = MagicMock()
        monkeypatch.setattr(svc, "lists", lists_mock)
        list_reminders_mock = MagicMock(
            return_value=ListRemindersResult(
                reminders=[rem_a, rem_b],
                alarms={},
                triggers={},
                attachments={},
                hashtags={},
                recurrence_rules={},
            )
        )
        monkeypatch.setattr(svc, "list_reminders", list_reminders_mock)

        out = list(svc.reminders(list_id=self.LIST_A))
        assert [r.id for r in out] == ["Reminder/A", "Reminder/B"]
        list_reminders_mock.assert_called_once_with(
            list_id=self.LIST_A,
            include_completed=True,
            results_limit=200,
        )
        assert lists_mock.call_count == 0
        assert svc._raw.query.call_count == 0
        assert svc._raw.changes.call_count == 0

    def test_list_reminders_enforces_list_scope_for_related_records(self) -> None:
        """Related records are scoped to the requested list."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.changes.return_value = CKZoneChangesResponse(zones=[])
        svc._shared_raw = MagicMock()
        svc._shared_raw.zones_list.return_value = CKZoneListResponse(zones=[])

        rem_a = self._reminder_record("Reminder/A", self.LIST_A)
        rem_b = self._reminder_record("Reminder/B", self.LIST_B)

        alarm_a = self._alarm_record(
            "Alarm/ALARM-A",
            "Reminder/A",
            "AlarmTrigger/TRIG-A",
        )
        alarm_b = self._alarm_record(
            "Alarm/ALARM-B",
            "Reminder/B",
            "AlarmTrigger/TRIG-B",
        )

        trig_a = self._trigger_record("AlarmTrigger/TRIG-A", "Alarm/ALARM-A")
        trig_b = self._trigger_record("AlarmTrigger/TRIG-B", "Alarm/ALARM-B")

        att_a = self._attachment_record("Attachment/ATT-A", "Reminder/A")
        att_b = self._attachment_record("Attachment/ATT-B", "Reminder/B")

        tag_a = self._hashtag_record("Hashtag/TAG-A", "Reminder/A")
        tag_b = self._hashtag_record("Hashtag/TAG-B", "Reminder/B")
        rr_a = self._recurrence_rule_record("RecurrenceRule/RR-A", "Reminder/A")
        rr_b = self._recurrence_rule_record("RecurrenceRule/RR-B", "Reminder/B")

        svc._raw.query.return_value = CKQueryResponse(
            records=[
                rem_a,
                rem_b,
                alarm_a,
                alarm_b,
                trig_a,
                trig_b,
                att_a,
                att_b,
                tag_a,
                tag_b,
                rr_a,
                rr_b,
            ],
            continuationMarker=None,
        )

        result = svc.list_reminders(list_id=self.LIST_A, include_completed=True)

        assert isinstance(result, ListRemindersResult)
        assert [r.id for r in result.reminders] == ["Reminder/A"]
        assert set(result.alarms.keys()) == {"Alarm/ALARM-A"}
        assert set(result.triggers.keys()) == {"AlarmTrigger/TRIG-A"}
        assert set(result.attachments.keys()) == {"Attachment/ATT-A"}
        assert set(result.hashtags.keys()) == {"Hashtag/TAG-A"}
        assert set(result.recurrence_rules.keys()) == {"RecurrenceRule/RR-A"}

    def test_list_reminders_maps_fixture_query_response(self) -> None:
        """A fixture query response is mapped into a list result."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.changes.return_value = CKZoneChangesResponse(zones=[])
        svc._shared_raw = MagicMock()
        svc._shared_raw.zones_list.return_value = CKZoneListResponse(zones=[])
        svc._raw.query.return_value = CKQueryResponse.model_validate(
            load_reminders_fixture("reminders_query_reminders_response.json")
        )

        result = svc.list_reminders(list_id=self.LIST_A, include_completed=True)

        assert isinstance(result, ListRemindersResult)
        assert len(result.reminders) == 1
        reminder = result.reminders[0]
        assert reminder.id == "Reminder/REM-FIXTURE"
        assert reminder.title == "Fixture Reminder"
        assert reminder.desc == "Fixture notes"
        assert reminder.list_id == self.LIST_A
        assert reminder.due_date is not None

    def test_list_reminders_maps_fixture_date_and_location_triggers(self) -> None:
        """A compound snapshot retains date and location triggers with fields."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.changes.return_value = CKZoneChangesResponse(zones=[])
        svc._shared_raw = MagicMock()
        svc._shared_raw.zones_list.return_value = CKZoneListResponse(zones=[])
        svc._raw.query.return_value = CKQueryResponse.model_validate(
            load_reminders_fixture(DATE_TRIGGER_FIXTURE)
        )

        result = svc.list_reminders(list_id="List/LIST-DATE", include_completed=True)

        assert isinstance(result, ListRemindersResult)
        assert set(result.alarms.keys()) == {"Alarm/ALARM-DATE", "Alarm/ALARM-LOC"}
        assert set(result.triggers.keys()) == {
            "AlarmTrigger/TRIG-DATE",
            "AlarmTrigger/TRIG-LOC",
        }

        date_trigger = result.triggers["AlarmTrigger/TRIG-DATE"]
        assert isinstance(date_trigger, DateTrigger)
        assert date_trigger.alarm_id == "Alarm/ALARM-DATE"
        assert date_trigger.date_components is not None
        assert date_trigger.date_components.year == 2026
        assert date_trigger.date_components.hour == 9
        assert date_trigger.date_components.time_zone == "America/Los_Angeles"

        location_trigger = result.triggers["AlarmTrigger/TRIG-LOC"]
        assert isinstance(location_trigger, LocationTrigger)
        assert location_trigger.alarm_id == "Alarm/ALARM-LOC"

    def test_list_reminders_repeated_reads_do_not_warn(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Repeated compound reads of known trigger types stay silent."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.changes.return_value = CKZoneChangesResponse(zones=[])
        svc._shared_raw = MagicMock()
        svc._shared_raw.zones_list.return_value = CKZoneListResponse(zones=[])
        svc._raw.query.return_value = CKQueryResponse.model_validate(
            load_reminders_fixture(DATE_TRIGGER_FIXTURE)
        )

        with caplog.at_level(logging.WARNING):
            svc.list_reminders(list_id="List/LIST-DATE", include_completed=True)
            svc.list_reminders(list_id="List/LIST-DATE", include_completed=True)

        assert "Unsupported AlarmTrigger" not in caplog.text

    def test_list_reminders_paginates_query_results(self) -> None:
        """Query results are paginated via continuation markers."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.changes.return_value = CKZoneChangesResponse(zones=[])
        svc._shared_raw = MagicMock()
        svc._shared_raw.zones_list.return_value = CKZoneListResponse(zones=[])

        rem_a = self._reminder_record("Reminder/A", self.LIST_A)
        rem_b = self._reminder_record("Reminder/B", self.LIST_A)
        svc._raw.query.side_effect = [
            CKQueryResponse(records=[rem_a], continuationMarker="page-2"),
            CKQueryResponse(records=[rem_b], continuationMarker=None),
        ]

        result = svc.list_reminders(
            list_id=self.LIST_A,
            include_completed=True,
            results_limit=1,
        )

        assert isinstance(result, ListRemindersResult)
        assert {r.id for r in result.reminders} == {"Reminder/A", "Reminder/B"}
        assert svc._raw.query.call_count == 2
        first_call = svc._raw.query.call_args_list[0].kwargs
        second_call = svc._raw.query.call_args_list[1].kwargs
        assert first_call["continuation"] is None
        assert second_call["continuation"] == "page-2"

    def test_list_reminders_stops_paging_at_max_reminders(self) -> None:
        """max_reminders bounds the number of pages fetched for large lists."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.query.side_effect = [
            CKQueryResponse(
                records=[self._reminder_record("Reminder/A", self.LIST_A)],
                continuationMarker="page-2",
            ),
            CKQueryResponse(
                records=[self._reminder_record("Reminder/B", self.LIST_A)],
                continuationMarker="page-3",
            ),
            AssertionError("third page must not be requested"),
        ]

        result = svc.list_reminders(
            list_id=RemindersList(id=self.LIST_A, title=""),
            results_limit=1,
            max_reminders=2,
        )

        assert {r.id for r in result.reminders} == {"Reminder/A", "Reminder/B"}
        assert svc._raw.query.call_count == 2

    def test_list_reminders_max_reminders_counts_only_live_list_members(self) -> None:
        """Deleted and other-list reminders do not satisfy max_reminders."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.query.side_effect = [
            CKQueryResponse(
                records=[
                    self._reminder_record(
                        "Reminder/DELETED",
                        self.LIST_A,
                        Deleted={"type": "INT64", "value": 1},
                    ),
                    self._reminder_record("Reminder/OTHER", self.LIST_B),
                ],
                continuationMarker="page-2",
            ),
            CKQueryResponse(
                records=[self._reminder_record("Reminder/A", self.LIST_A)],
                continuationMarker="page-3",
            ),
            AssertionError("third page must not be requested"),
        ]

        result = svc.list_reminders(
            list_id=RemindersList(id=self.LIST_A, title=""),
            results_limit=2,
            max_reminders=1,
        )

        # Page 1 held no live reminder of the list, so paging continued; the
        # deleted record is still returned, the other list's record is not.
        assert {r.id for r in result.reminders} == {"Reminder/DELETED", "Reminder/A"}
        assert svc._raw.query.call_count == 2

    def test_list_reminders_without_asset_downloads(self) -> None:
        """download_assets=False reaches the mapper through the service."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.query.return_value = CKQueryResponse(
            records=[
                self._reminder_record(
                    "Reminder/URGENT",
                    self.LIST_A,
                    UrgentPresentationAlarmsAsData={
                        "type": "ASSETID",
                        "value": {"downloadURL": "https://example.com/urgent"},
                    },
                    UrgentPresentationAlarmsChecksum={
                        "type": "STRING",
                        "value": "abc",
                    },
                )
            ],
            continuationMarker=None,
        )

        result = svc.list_reminders(
            list_id=RemindersList(id=self.LIST_A, title=""),
            download_assets=False,
        )

        urgent = result.reminders[0].urgent
        assert urgent is not None
        assert urgent.checksum == "abc"
        svc._raw.download_asset_bytes.assert_not_called()

    def test_list_reminders_raises_on_error_item(self) -> None:
        """list_reminders() raises on a per-record error item."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.changes.return_value = CKZoneChangesResponse(zones=[])
        svc._shared_raw = MagicMock()
        svc._shared_raw.zones_list.return_value = CKZoneListResponse(zones=[])
        svc._raw.query.return_value = CKQueryResponse(
            records=[
                CKErrorItem(
                    serverErrorCode="REQUEST_FAILED",
                    reason="Backend timeout",
                    recordName="Reminder/FAIL",
                )
            ],
            continuationMarker=None,
        )

        with pytest.raises(RemindersApiError, match="Reminder/FAIL"):
            svc.list_reminders(list_id=self.LIST_A, include_completed=True)

    def test_get_raises_lookup_error_when_missing(self) -> None:
        """get() raises LookupError when the reminder is missing."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.lookup.return_value = MagicMock(records=[])

        with pytest.raises(LookupError, match="Reminder not found"):
            svc.get("Reminder/MISSING")

    def test_get_normalizes_unprefixed_reminder_id(self) -> None:
        """get() normalizes unprefixed reminder IDs."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.lookup.return_value = MagicMock(
            records=[self._reminder_record("Reminder/NORMALIZED", self.LIST_A)]
        )

        reminder = svc.get("NORMALIZED")

        assert reminder.id == "Reminder/NORMALIZED"
        assert svc._raw.lookup.call_args.kwargs["record_names"] == [
            "Reminder/NORMALIZED"
        ]

    def test_get_raises_on_error_item(self) -> None:
        """get() raises on a per-record error item."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.lookup.return_value = MagicMock(
            records=[
                CKErrorItem(
                    serverErrorCode="ACCESS_DENIED",
                    reason="Permission denied",
                    recordName="Reminder/FAIL",
                )
            ]
        )

        with pytest.raises(RemindersApiError, match="Reminder/FAIL"):
            svc.get("Reminder/FAIL")

    @pytest.mark.parametrize(
        (
            "method_name",
            "id_field",
            "raw_id",
            "record_name",
            "record_factory_name",
            "expected_attr",
            "expected_value",
        ),
        [
            (
                "tags_for",
                "hashtag_ids",
                "TAG-1",
                "Hashtag/TAG-1",
                "_hashtag_record",
                "name",
                "tag",
            ),
            (
                "attachments_for",
                "attachment_ids",
                "ATT-1",
                "Attachment/ATT-1",
                "_attachment_record",
                "url",
                "https://example.com",
            ),
            (
                "recurrence_rules_for",
                "recurrence_rule_ids",
                "RR-1",
                "RecurrenceRule/RR-1",
                "_recurrence_rule_record",
                "frequency",
                RecurrenceFrequency.WEEKLY,
            ),
        ],
    )
    def test_lookup_helpers_use_lookup_ids_and_map_records(
        self,
        method_name: str,
        id_field: str,
        raw_id: str,
        record_name: str,
        record_factory_name: str,
        expected_attr: str,
        expected_value: str | RecurrenceFrequency,
    ) -> None:
        """Lookup helpers use lookup IDs and map their records."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()

        reminder = Reminder.model_validate({
            "id": "Reminder/A",
            "list_id": self.LIST_A,
            "title": "A",
            id_field: [raw_id],
        })
        record_factory = getattr(self, record_factory_name)
        svc._raw.lookup.return_value = MagicMock(
            records=[record_factory(record_name, "Reminder/A")]
        )

        out = getattr(svc, method_name)(reminder)
        assert len(out) == 1
        assert out[0].id == record_name
        assert out[0].reminder_id == "Reminder/A"
        assert getattr(out[0], expected_attr) == expected_value
        assert svc._raw.lookup.call_args.kwargs["record_names"] == [record_name]

    @pytest.mark.parametrize(
        ("method_name", "id_field", "raw_id", "record_name"),
        [
            ("tags_for", "hashtag_ids", "TAG-1", "Hashtag/TAG-1"),
            ("attachments_for", "attachment_ids", "ATT-1", "Attachment/ATT-1"),
            (
                "recurrence_rules_for",
                "recurrence_rule_ids",
                "RR-1",
                "RecurrenceRule/RR-1",
            ),
        ],
    )
    def test_lookup_helpers_raise_on_error_item(
        self,
        method_name: str,
        id_field: str,
        raw_id: str,
        record_name: str,
    ) -> None:
        """Lookup helpers raise on a per-record error item."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.lookup.return_value = MagicMock(
            records=[
                CKErrorItem(
                    serverErrorCode="REQUEST_FAILED",
                    reason="Backend timeout",
                    recordName=record_name,
                )
            ]
        )

        reminder = Reminder.model_validate({
            "id": "Reminder/A",
            "list_id": self.LIST_A,
            "title": "A",
            id_field: [raw_id],
        })

        method = getattr(svc, method_name)
        with pytest.raises(RemindersApiError, match=record_name):
            method(reminder)

    def test_alarms_for_returns_typed_rows(self) -> None:
        """alarms_for() returns typed AlarmWithTrigger rows."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.lookup.side_effect = [
            MagicMock(
                records=[
                    self._alarm_record(
                        "Alarm/AL-1",
                        "Reminder/A",
                        "AlarmTrigger/TRIG-1",
                    )
                ]
            ),
            MagicMock(
                records=[
                    self._trigger_record(
                        "AlarmTrigger/TRIG-1",
                        "Alarm/AL-1",
                    )
                ]
            ),
        ]

        reminder = Reminder(
            id="Reminder/A",
            list_id=self.LIST_A,
            title="A",
            alarm_ids=["AL-1"],
        )

        out = svc.alarms_for(reminder)

        assert len(out) == 1
        assert isinstance(out[0], AlarmWithTrigger)
        assert out[0].alarm.id == "Alarm/AL-1"
        assert out[0].trigger is not None
        assert out[0].alarm.id == "Alarm/AL-1"
        assert out[0].trigger.id == "AlarmTrigger/TRIG-1"

    def test_alarms_for_normalizes_prefixed_trigger_ids(self) -> None:
        """alarms_for() normalizes prefixed trigger IDs."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.lookup.side_effect = [
            MagicMock(
                records=[
                    self._alarm_record(
                        "Alarm/AL-1",
                        "Reminder/A",
                        "AlarmTrigger/TRIG-1",
                    )
                ]
            ),
            MagicMock(
                records=[
                    self._trigger_record(
                        "AlarmTrigger/TRIG-1",
                        "Alarm/AL-1",
                    )
                ]
            ),
        ]

        reminder = Reminder(
            id="Reminder/A",
            list_id=self.LIST_A,
            title="A",
            alarm_ids=["AL-1"],
        )

        out = svc.alarms_for(reminder)

        assert len(out) == 1
        assert out[0].trigger is not None
        assert out[0].trigger.id == "AlarmTrigger/TRIG-1"
        assert svc._raw.lookup.call_args_list[1].kwargs["record_names"] == [
            "AlarmTrigger/TRIG-1"
        ]

    def test_alarms_for_returns_date_trigger(self) -> None:
        """alarms_for() returns a typed DateTrigger with its decoded fields."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        records = _fixture_records(DATE_TRIGGER_FIXTURE)
        svc._raw.lookup.side_effect = [
            MagicMock(records=[CKRecord.model_validate(records["Alarm/ALARM-DATE"])]),
            MagicMock(
                records=[CKRecord.model_validate(records["AlarmTrigger/TRIG-DATE"])]
            ),
        ]

        reminder = Reminder(
            id="Reminder/REM-DATE",
            list_id="List/LIST-DATE",
            title="A",
            alarm_ids=["ALARM-DATE"],
        )

        out = svc.alarms_for(reminder)

        assert len(out) == 1
        trigger = out[0].trigger
        assert isinstance(trigger, DateTrigger)
        assert trigger.id == "AlarmTrigger/TRIG-DATE"
        assert trigger.alarm_id == "Alarm/ALARM-DATE"
        assert trigger.date_components is not None
        assert trigger.date_components.day == 9
        assert trigger.date_components.minute == 30
        assert trigger.date_components.time_zone == "America/Los_Angeles"

    def test_alarms_for_raises_on_alarm_lookup_error_item(self) -> None:
        """alarms_for() raises on an alarm lookup error item."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.lookup.return_value = MagicMock(
            records=[
                CKErrorItem(
                    serverErrorCode="REQUEST_FAILED",
                    reason="Backend timeout",
                    recordName="Alarm/AL-1",
                )
            ]
        )

        reminder = Reminder(
            id="Reminder/A",
            list_id=self.LIST_A,
            title="A",
            alarm_ids=["AL-1"],
        )

        with pytest.raises(RemindersApiError, match="Alarm/AL-1"):
            svc.alarms_for(reminder)

    def test_alarms_for_raises_on_trigger_lookup_error_item(self) -> None:
        """alarms_for() raises on a trigger lookup error item."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.lookup.side_effect = [
            MagicMock(
                records=[
                    self._alarm_record(
                        "Alarm/AL-1",
                        "Reminder/A",
                        "AlarmTrigger/TRIG-1",
                    )
                ]
            ),
            MagicMock(
                records=[
                    CKErrorItem(
                        serverErrorCode="REQUEST_FAILED",
                        reason="Backend timeout",
                        recordName="AlarmTrigger/TRIG-1",
                    )
                ]
            ),
        ]

        reminder = Reminder(
            id="Reminder/A",
            list_id=self.LIST_A,
            title="A",
            alarm_ids=["AL-1"],
        )

        with pytest.raises(RemindersApiError, match="AlarmTrigger/TRIG-1"):
            svc.alarms_for(reminder)


class TestReminderDeltaSync:
    """Validate explicit reminder delta-sync APIs."""

    LIST_A = "List/LIST-A"

    @staticmethod
    def _reminder_record(reminder_id: str, *, deleted: bool = False) -> CKRecord:
        return _ck_record(
            "Reminder",
            reminder_id,
            {
                "List": {
                    "type": "REFERENCE",
                    "value": {
                        "recordName": TestReminderDeltaSync.LIST_A,
                        "action": "VALIDATE",
                    },
                },
                "Completed": {"type": "INT64", "value": 0},
                "Priority": {"type": "INT64", "value": 0},
                "Flagged": {"type": "INT64", "value": 0},
                "AllDay": {"type": "INT64", "value": 0},
                "Deleted": {"type": "INT64", "value": 1 if deleted else 0},
            },
        )

    @staticmethod
    def _changes_response(
        records: list[CKRecord | CKTombstoneRecord | CKErrorItem],
        sync_token: str,
        more_coming: bool,
    ) -> CKZoneChangesResponse:
        return CKZoneChangesResponse(
            zones=[
                CKZoneChangesZone(
                    records=records,
                    moreComing=more_coming,
                    syncToken=sync_token,
                    zoneID=CKZoneID(
                        zoneName="Reminders", zoneType="REGULAR_CUSTOM_ZONE"
                    ),
                )
            ]
        )

    def test_sync_cursor_returns_final_paged_token(self) -> None:
        """sync_cursor() returns the final paged sync token."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.current_sync_token.return_value = None
        svc._raw.changes.side_effect = [
            self._changes_response([], sync_token="tok-1", more_coming=True),
            self._changes_response([], sync_token="tok-2", more_coming=False),
        ]

        assert svc.sync_cursor() == "tok-2"
        assert svc._raw.changes.call_count == 2
        first_zone_req = svc._raw.changes.call_args_list[0].kwargs["zone_req"]
        second_zone_req = svc._raw.changes.call_args_list[1].kwargs["zone_req"]
        assert first_zone_req.syncToken is None
        assert second_zone_req.syncToken == "tok-1"
        assert first_zone_req.desiredRecordTypes == []
        assert first_zone_req.desiredKeys == []

    def test_sync_cursor_prefers_query_sync_token(self) -> None:
        """sync_cursor() prefers the query sync token."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.current_sync_token.return_value = "tok-query"

        assert svc.sync_cursor() == "tok-query"
        svc._raw.current_sync_token.assert_called_once()
        svc._raw.changes.assert_not_called()

    def test_iter_changes_emits_updated_deleted_and_tombstone_events(self) -> None:
        """iter_changes() emits updated, deleted, and tombstone events."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.changes.return_value = self._changes_response(
            [
                self._reminder_record("Reminder/UPD"),
                self._reminder_record("Reminder/SOFT-DEL", deleted=True),
                CKTombstoneRecord(recordName="Reminder/TOMBSTONE", deleted=True),
            ],
            sync_token="tok-1",
            more_coming=False,
        )

        out = list(svc.iter_changes(since="tok-0"))
        assert out == [
            ReminderChangeEvent(
                type="updated",
                reminder_id="Reminder/UPD",
                reminder=Reminder(
                    id="Reminder/UPD",
                    list_id=self.LIST_A,
                    title="Untitled",
                    server_title="Untitled",
                    server_desc="",
                    completed=False,
                    priority=0,
                    flagged=False,
                    all_day=False,
                    deleted=False,
                ),
            ),
            ReminderChangeEvent(
                type="deleted",
                reminder_id="Reminder/SOFT-DEL",
                reminder=Reminder(
                    id="Reminder/SOFT-DEL",
                    list_id=self.LIST_A,
                    title="Untitled",
                    server_title="Untitled",
                    server_desc="",
                    completed=False,
                    priority=0,
                    flagged=False,
                    all_day=False,
                    deleted=True,
                ),
            ),
            ReminderChangeEvent(
                type="deleted",
                reminder_id="Reminder/TOMBSTONE",
                reminder=None,
            ),
        ]
        zone_req = svc._raw.changes.call_args.kwargs["zone_req"]
        assert zone_req.syncToken == "tok-0"
        assert zone_req.desiredRecordTypes == ["Reminder"]

    def test_iter_changes_maps_fixture_zone_response(self) -> None:
        """A fixture zone changes response is mapped into events."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.changes.return_value = CKZoneChangesResponse.model_validate(
            load_reminders_fixture("reminders_changes_zone_response.json")
        )

        out = list(svc.iter_changes(since="tok-0"))

        assert len(out) == 1
        assert out[0].type == "updated"
        assert out[0].reminder_id == "Reminder/REM-FIXTURE"
        assert out[0].reminder is not None
        assert out[0].reminder.title == "Fixture Reminder"

    def test_iter_changes_paginates(self) -> None:
        """iter_changes() paginates through zone changes."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.changes.side_effect = [
            self._changes_response(
                [self._reminder_record("Reminder/A")],
                sync_token="tok-1",
                more_coming=True,
            ),
            self._changes_response(
                [self._reminder_record("Reminder/B")],
                sync_token="tok-2",
                more_coming=False,
            ),
        ]

        out = list(svc.iter_changes(since="tok-0"))
        assert [event.reminder_id for event in out] == ["Reminder/A", "Reminder/B"]
        assert svc._raw.changes.call_count == 2
        first_zone_req = svc._raw.changes.call_args_list[0].kwargs["zone_req"]
        second_zone_req = svc._raw.changes.call_args_list[1].kwargs["zone_req"]
        assert first_zone_req.syncToken == "tok-0"
        assert second_zone_req.syncToken == "tok-1"

    def test_iter_changes_raises_on_error_item(self) -> None:
        """iter_changes() raises on a per-record error item."""
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        svc._raw.changes.return_value = self._changes_response(
            [
                CKErrorItem(
                    serverErrorCode="ACCESS_DENIED",
                    reason="Token expired",
                    recordName="Reminder/FAIL",
                )
            ],
            sync_token="tok-1",
            more_coming=False,
        )

        with pytest.raises(RemindersApiError, match="Reminder/FAIL"):
            list(svc.iter_changes(since="tok-0"))


class TestCloudKitQueryResponseRobustness:
    """Validate query parsing against malformed field values seen in real data."""

    def test_query_response_tolerates_out_of_range_due_date_timestamp(self) -> None:
        """Out-of-range DueDate timestamps are coerced to None."""
        # Captured variant: DueDate TIMESTAMP can be out-of-range (e.g. year 12177).
        # Parsing should coerce that field to None, not fail the entire response page.
        response = CKQueryResponse.model_validate({
            "records": [
                {
                    "recordName": "Reminder/GOOD-1",
                    "recordType": "Reminder",
                    "fields": {
                        "List": {
                            "type": "REFERENCE",
                            "value": {
                                "recordName": "List/LIST-A",
                                "action": "VALIDATE",
                            },
                        },
                        "Completed": {"type": "INT64", "value": 0},
                        "Priority": {"type": "INT64", "value": 0},
                        "Flagged": {"type": "INT64", "value": 0},
                        "AllDay": {"type": "INT64", "value": 0},
                        "Deleted": {"type": "INT64", "value": 0},
                        "DueDate": {"type": "TIMESTAMP", "value": 1735488000000},
                    },
                },
                {
                    "recordName": "Reminder/BAD-DUE-DATE",
                    "recordType": "Reminder",
                    "fields": {
                        "List": {
                            "type": "REFERENCE",
                            "value": {
                                "recordName": "List/LIST-A",
                                "action": "VALIDATE",
                            },
                        },
                        "Completed": {"type": "INT64", "value": 0},
                        "Priority": {"type": "INT64", "value": 0},
                        "Flagged": {"type": "INT64", "value": 0},
                        "AllDay": {"type": "INT64", "value": 0},
                        "Deleted": {"type": "INT64", "value": 0},
                        "DueDate": {"type": "TIMESTAMP", "value": 322123125600000},
                    },
                },
            ],
        })

        assert len(response.records) == 2
        good = response.records[0]
        bad = response.records[1]
        assert isinstance(good, CKRecord)
        assert isinstance(bad, CKRecord)
        assert good.fields.get_value("DueDate") is not None
        assert bad.fields.get_value("DueDate") is None

    def test_query_response_parses_asset_backed_list_field(self) -> None:
        """A query response parses an asset-backed list field."""
        payload = base64.b64encode(b'["REM-1","REM-2"]').decode("ascii")
        response = CKQueryResponse.model_validate({
            "records": [
                {
                    "recordName": "List/LIST-A",
                    "recordType": "List",
                    "fields": {
                        "ReminderIDsAsset": {
                            "type": "ASSET",
                            "value": {"downloadedData": payload},
                        }
                    },
                }
            ]
        })

        rec = response.records[0]
        assert isinstance(rec, CKRecord)
        asset = rec.fields.get_value("ReminderIDsAsset")
        assert asset is not None
        assert asset.downloadedData == b'["REM-1","REM-2"]'


# ---------------------------------------------------------------------------
# Tests: service facade delegation for #419 write helpers
# ---------------------------------------------------------------------------


class TestServiceFacadeDelegation:
    """The service delegates its new write helpers to the write API."""

    @staticmethod
    def _service() -> RemindersService:
        svc = RemindersService("https://ckdatabasews.icloud.com", MagicMock(), {})
        svc._raw = MagicMock()
        return svc

    def test_write_api_receives_signed_in_account_id(self) -> None:
        """The write API gets the session's directory id as account id."""
        svc = RemindersService(
            "https://ckdatabasews.icloud.com",
            MagicMock(),
            {"dsid": "DSID-123"},
        )

        assert svc._writes._account_id == "DSID-123"

    def test_set_early_reminders_delegates(self) -> None:
        """set_early_reminders forwards alerts to the write API."""
        svc = self._service()
        svc._writes.set_early_reminders = MagicMock()  # type: ignore[method-assign]
        reminder = Reminder(id="Reminder/R-1", list_id="List/L-1", title="t")
        alerts = (EarlyReminder(count=-1, unit=EarlyReminderUnit.HOURS),)

        svc.set_early_reminders(reminder, alerts)

        svc._writes.set_early_reminders.assert_called_once_with(reminder, alerts)

    def test_set_urgent_delegates(self) -> None:
        """set_urgent forwards the enabled flag and person id."""
        svc = self._service()
        svc._writes.set_urgent = MagicMock()  # type: ignore[method-assign]
        reminder = Reminder(id="Reminder/R-1", list_id="List/L-1", title="t")

        svc.set_urgent(reminder, True, person_id="PERSON-1")

        svc._writes.set_urgent.assert_called_once_with(
            reminder, True, person_id="PERSON-1"
        )
