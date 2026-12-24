"""Tests for adding library photos to new-style shared albums."""

# pylint: disable=protected-access,unused-argument

from __future__ import annotations

import time
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from pyicloud.common.cloudkit.client import CloudKitApiError
from pyicloud.common.cloudkit.models import (
    CKErrorItem,
    CKLookupResponse,
    CKModifyResponse,
    CKRecord,
    CKZoneListResponse,
)
from pyicloud.const import CONTENT_TYPE, CONTENT_TYPE_TEXT
from pyicloud.services.photos.client import PhotosCloudKitClient
from pyicloud.services.photos.constants import PRIMARY_ZONE, SmartAlbumEnum
from pyicloud.services.photos.exceptions import (
    PhotosApiError,
    PhotosRateLimited,
    PhotosServiceException,
    PhotosSharedAlbumCopyError,
)
from pyicloud.services.photos.models import PhotosCopyJobStatus
from pyicloud.services.photos.service import (
    PhotoAsset,
    PhotoLibrary,
    _is_shared_album_zone_name,
)

OWNER = "_owner"
ALBUM_ZONE = {
    "zoneName": "SharedCollection-ALBUM",
    "ownerRecordName": OWNER,
    "zoneType": "REGULAR_CUSTOM_ZONE",
}
ROOT_ZONE = {
    "zoneName": "PrimarySync",
    "ownerRecordName": OWNER,
    "zoneType": "REGULAR_CUSTOM_ZONE",
}
SHARED_ZONE = {
    "zoneName": "SharedSync-LIB",
    "ownerRecordName": OWNER,
    "zoneType": "REGULAR_CUSTOM_ZONE",
}


def _service() -> Any:
    service = MagicMock()
    service.session = object()
    service.params = {"dsid": "123"}
    service.service_endpoint = "https://photos.example.test"
    return service


def _library(
    service: Any, zone: dict[str, str], scope: str, client: Any = None
) -> PhotoLibrary:
    return PhotoLibrary(
        service,
        client=client or MagicMock(spec=PhotosCloudKitClient),
        zone_id=dict(zone),
        check_indexing=False,
        scope=scope,
    )


def _photo(service: Any, library: PhotoLibrary | None, name: str) -> PhotoAsset:
    master = CKRecord.model_validate({
        "recordName": f"M-{name}",
        "recordType": "CPLMaster",
        "fields": {},
    })
    asset = CKRecord.model_validate({
        "recordName": name,
        "recordType": "CPLAsset",
        "fields": {},
    })
    return PhotoAsset(service, master, asset, library=library)


def _status(status: str, **extra: Any) -> PhotosCopyJobStatus:
    return PhotosCopyJobStatus.model_validate({
        "jobID": "job",
        "status": status,
        **extra,
    })


def _ok_modify() -> CKModifyResponse:
    return CKModifyResponse.model_validate({"records": []})


# Client -----------------------------------------------------------------


def _client() -> tuple[PhotosCloudKitClient, MagicMock]:
    client = PhotosCloudKitClient(
        base_url="https://example.com/database/1/container/production/private",
        session=MagicMock(),
        base_params={"dsid": "12345"},
    )
    raw = MagicMock()
    client._client = raw
    return client, raw


def test_start_copy_records_posts_the_payload_and_returns_the_job() -> None:
    """The copy job starts with the web client's payload, sent as text."""

    client, raw = _client()
    raw.raw_post.return_value = {"jobID": "job-1"}

    assert client.start_copy_records({"batchId": "B"}) == "job-1"
    raw.raw_post.assert_called_once_with(
        "/records/copy/start",
        {"batchId": "B"},
        headers={CONTENT_TYPE: CONTENT_TYPE_TEXT},
    )


@pytest.mark.parametrize("response", [{}, {"jobID": ""}, ["job"]])
def test_start_copy_records_rejects_a_reply_without_a_job(response: Any) -> None:
    """No job ID means nothing will be copied: say so."""

    client, raw = _client()
    raw.raw_post.return_value = response

    with pytest.raises(PhotosApiError, match="did not start"):
        client.start_copy_records({})


def test_start_copy_records_maps_cloudkit_errors() -> None:
    """CloudKit failures surface as Photos errors."""

    client, raw = _client()
    raw.raw_post.side_effect = CloudKitApiError("boom", payload={"x": 1})

    with pytest.raises(PhotosApiError, match="boom"):
        client.start_copy_records({})


def test_copy_records_status_parses_the_job() -> None:
    """The status endpoint reports progress for one job."""

    client, raw = _client()
    raw.raw_post.return_value = {
        "jobID": "job-1",
        "status": "COMPLETED",
        "itemsProcessed": 3,
        "estimatedTotalItems": 2,
        "reason": "",
    }

    status = client.copy_records_status("job-1")

    raw.raw_post.assert_called_once_with(
        "/records/copy/status",
        {"jobID": "job-1"},
        headers={CONTENT_TYPE: CONTENT_TYPE_TEXT},
    )
    assert status.is_finished
    assert status.is_success
    assert status.itemsProcessed == 3


def test_copy_records_status_rejects_a_malformed_reply() -> None:
    """A reply without a status is an API error, not a silent success."""

    client, raw = _client()
    raw.raw_post.return_value = {"jobID": "job-1"}

    with pytest.raises(PhotosApiError, match="malformed"):
        client.copy_records_status("job-1")


@pytest.mark.parametrize(
    ("status", "finished", "success"),
    [
        ("SUBMITTED", False, False),
        ("IN_PROGRESS", False, False),
        ("COMPLETED", True, True),
        ("FAILED", True, False),
        ("UNKNOWN", True, False),
    ],
)
def test_copy_job_status_flags(status: str, finished: bool, success: bool) -> None:
    """Only COMPLETED is a success; FAILED and UNKNOWN still end the job."""

    job = _status(status)
    assert job.is_finished is finished
    assert job.is_success is success


# Library ----------------------------------------------------------------


def test_shared_album_zone_names_are_recognised() -> None:
    """SharedCollection zones are shared albums; other zones are not."""

    assert _is_shared_album_zone_name("SharedCollection-ABC")
    assert not _is_shared_album_zone_name("SharedSync-ABC")
    assert not _is_shared_album_zone_name(None)


def test_shared_album_offers_only_all_photos() -> None:
    """A shared album zone has no album records to query, which 400s."""

    library = _library(_service(), ALBUM_ZONE, "shared-album")
    with patch.object(PhotoLibrary, "_fetch_album_records") as fetch:
        names = [album.name for album in library.albums]

    assert names == [SmartAlbumEnum.ALL_PHOTOS]
    fetch.assert_not_called()


def test_title_reads_the_zone_share_once() -> None:
    """The shared album's title lives on its zone share record."""

    client = MagicMock(spec=PhotosCloudKitClient)
    client.lookup.return_value = CKLookupResponse.model_validate({
        "records": [
            {
                "recordName": "cloudkit.zoneshare",
                "recordType": "cloudkit.share",
                "fields": {"cloudkit.title": {"value": "Album Test", "type": "STRING"}},
            }
        ]
    })
    library = _library(_service(), ALBUM_ZONE, "shared-album", client)

    assert library.title == "Album Test"
    assert library.title == "Album Test"
    client.lookup.assert_called_once()
    assert client.lookup.call_args.kwargs["record_names"] == ["cloudkit.zoneshare"]


def test_title_is_none_without_a_titled_share() -> None:
    """A share without a title, or an error item, gives no title."""

    client = MagicMock(spec=PhotosCloudKitClient)
    client.lookup.return_value = CKLookupResponse.model_validate({
        "records": [
            {"recordName": "cloudkit.zoneshare", "serverErrorCode": "NOT_FOUND"},
            {
                "recordName": "cloudkit.zoneshare",
                "recordType": "cloudkit.share",
                "fields": {},
            },
        ]
    })
    library = _library(_service(), ALBUM_ZONE, "shared-album", client)

    assert library.title is None


def test_title_is_none_outside_shared_albums() -> None:
    """Other libraries have no title and make no request."""

    client = MagicMock(spec=PhotosCloudKitClient)
    library = _library(_service(), ROOT_ZONE, "private", client)

    assert library.title is None
    client.lookup.assert_not_called()


def test_add_photos_copies_each_source_zone_and_posts_one_batch() -> None:
    """Photos from two libraries become two copy jobs sharing one batch post."""

    service = _service()
    client = MagicMock(spec=PhotosCloudKitClient)
    client.start_copy_records.side_effect = ["job-root", "job-shared"]
    client.copy_records_status.side_effect = [
        _status("SUBMITTED"),
        _status("COMPLETED", jobID="job-root"),
        _status("COMPLETED", jobID="job-shared"),
    ]
    client.modify.return_value = _ok_modify()
    album = _library(service, ALBUM_ZONE, "shared-album", client)
    root = _library(service, ROOT_ZONE, "private")
    shared = _library(service, SHARED_ZONE, "shared-library")
    photos = [
        _photo(service, root, "A"),
        _photo(service, shared, "B"),
        _photo(service, root, "A"),
        _photo(service, root, "C"),
    ]

    with patch("pyicloud.services.photos.service.time.sleep") as sleep:
        statuses = album.add_photos(photos, interval=0.5)

    assert [status.jobID for status in statuses] == ["job-root", "job-shared"]
    sleep.assert_called_once_with(0.5)
    root_payload, shared_payload = (
        call.args[0] for call in client.start_copy_records.call_args_list
    )
    assert root_payload["sourceZoneID"] == ROOT_ZONE
    assert root_payload["targetZoneID"] == ALBUM_ZONE
    assert root_payload["targetShareName"] == "cloudkit.zoneshare"
    assert root_payload["includeRecords"] == ["A", "C"]
    assert "sourceShareName" not in root_payload
    assert shared_payload["sourceShareName"] == "cloudkit.zoneshare"
    assert shared_payload["includeRecords"] == ["B"]
    batch_id = root_payload["batchId"]
    assert shared_payload["batchId"] == batch_id
    assert batch_id == batch_id.upper()

    operation = client.modify.call_args.kwargs["operations"][0]
    assert operation.operationType == "create"
    assert operation.record.recordName == batch_id
    assert operation.record.recordType == "CPLPost"
    timestamp = operation.record.model_dump(mode="json")["fields"]["postTimestamp"]
    assert timestamp["type"] == "TIMESTAMP"
    assert client.modify.call_args.kwargs["zone_id"].zoneName == ALBUM_ZONE["zoneName"]


def test_add_photos_with_nothing_to_add_does_nothing() -> None:
    """No photos means no job and no post."""

    client = MagicMock(spec=PhotosCloudKitClient)
    album = _library(_service(), ALBUM_ZONE, "shared-album", client)

    assert not album.add_photos([])
    client.start_copy_records.assert_not_called()
    client.modify.assert_not_called()


def test_add_photos_requires_a_shared_album() -> None:
    """Private libraries and the Shared Library are not shared albums."""

    library = _library(_service(), ROOT_ZONE, "private")

    with pytest.raises(PhotosServiceException, match="shared album"):
        library.add_photos([])


def test_add_photos_requires_typed_transport() -> None:
    """A mock session cannot reach the copy endpoints."""

    service = _service()
    service.session = MagicMock()
    album = _library(service, ALBUM_ZONE, "shared-album")

    with pytest.raises(PhotosServiceException, match="typed CloudKit"):
        album.add_photos([])


def test_add_photos_rejects_photos_from_elsewhere() -> None:
    """A photo without a library, or from another account, cannot be copied."""

    service = _service()
    client = MagicMock(spec=PhotosCloudKitClient)
    album = _library(service, ALBUM_ZONE, "shared-album", client)
    other = _service()
    other_root = _library(other, ROOT_ZONE, "private")

    for photo in (_photo(service, None, "A"), _photo(other, other_root, "B")):
        with pytest.raises(PhotosServiceException, match="this account"):
            album.add_photos([photo])
    client.start_copy_records.assert_not_called()


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (_status("FAILED", serverErrorCode="QUOTA"), "ended FAILED: QUOTA"),
        (_status("UNKNOWN", reason="gone"), "ended UNKNOWN: gone"),
        (_status("FAILED"), "ended FAILED: no reason"),
    ],
)
def test_add_photos_raises_when_the_copy_fails(
    status: PhotosCopyJobStatus, message: str
) -> None:
    """A failed job whose photos did not reach the album raises, posting nothing."""

    service = _service()
    client = MagicMock(spec=PhotosCloudKitClient)
    client.start_copy_records.return_value = "job"
    client.copy_records_status.return_value = status
    client.lookup.return_value = CKLookupResponse.model_validate({
        "records": [{"recordName": "A", "serverErrorCode": "NOT_FOUND"}]
    })
    album = _library(service, ALBUM_ZONE, "shared-album", client)
    root = _library(service, ROOT_ZONE, "private")

    photo = _photo(service, root, "A")
    with pytest.raises(PhotosApiError, match=message):
        album.add_photos([photo])
    client.modify.assert_not_called()


def _album_asset(name: str, batch_id: str, **fields: Any) -> dict[str, Any]:
    return {
        "recordName": name,
        "recordType": "CPLAsset",
        "fields": {
            "assetBatchId": {"value": batch_id, "type": "STRING"},
            **{key: {"value": value, "type": "INT64"} for key, value in fields.items()},
        },
    }


@pytest.mark.parametrize(
    ("in_album", "succeeds"),
    [
        ("this-batch", True),
        ("other-batch", False),
        ("deleted", False),
        ("partly", False),
    ],
)
def test_add_photos_checks_the_album_when_a_job_reports_failure(
    in_album: str, succeeds: bool
) -> None:
    """A FAILED job whose assets all reached the album in this batch succeeds.

    iCloud reported ATOMIC_ERROR after copying every asset to a shared album
    with several participants.
    """

    service = _service()
    client = MagicMock(spec=PhotosCloudKitClient)
    client.start_copy_records.return_value = "job"
    client.copy_records_status.return_value = _status(
        "FAILED", serverErrorCode="ATOMIC_ERROR"
    )
    client.modify.return_value = _ok_modify()
    album = _library(service, ALBUM_ZONE, "shared-album", client)
    root = _library(service, ROOT_ZONE, "private")

    def lookup(*, record_names: list[str], zone_id: Any) -> CKLookupResponse:
        assert zone_id.zoneName == ALBUM_ZONE["zoneName"]
        batch_id = client.start_copy_records.call_args.args[0]["batchId"]
        if record_names != ["A", "B"]:
            return CKLookupResponse.model_validate({"records": []})
        records = {
            "this-batch": [_album_asset("A", batch_id), _album_asset("B", batch_id)],
            "other-batch": [_album_asset("A", batch_id), _album_asset("B", "OLD")],
            "deleted": [
                _album_asset("A", batch_id),
                _album_asset("B", batch_id, isDeleted=1),
            ],
            "partly": [
                _album_asset("A", batch_id),
                {"recordName": "B", "serverErrorCode": "NOT_FOUND"},
            ],
        }[in_album]
        return CKLookupResponse.model_validate({"records": records})

    client.lookup.side_effect = lookup
    photos = [_photo(service, root, "A"), _photo(service, root, "B")]

    if succeeds:
        statuses = album.add_photos(photos)
        assert statuses[0].status == "FAILED"
        client.modify.assert_called_once()
    else:
        with pytest.raises(PhotosApiError, match="ATOMIC_ERROR"):
            album.add_photos(photos)
        client.modify.assert_not_called()


def test_copy_records_status_reads_a_failed_job_from_an_http_error() -> None:
    """iCloud answers a failed job with an HTTP error whose body is the job."""

    client, raw = _client()
    failed = {
        "jobID": "job-1",
        "status": "FAILED",
        "itemsProcessed": 0,
        "estimatedTotalItems": 6,
        "reason": "Atomic failure",
        "serverErrorCode": "ATOMIC_ERROR",
    }
    raw.raw_post.side_effect = CloudKitApiError("Atomic failure", payload=failed)

    status = client.copy_records_status("job-1")

    assert status.is_finished
    assert not status.is_success
    assert status.serverErrorCode == "ATOMIC_ERROR"


@pytest.mark.parametrize("payload", [None, {"jobID": "other", "status": "FAILED"}])
def test_copy_records_status_keeps_other_http_errors(payload: Any) -> None:
    """Errors that do not describe this job still raise."""

    client, raw = _client()
    raw.raw_post.side_effect = CloudKitApiError("boom", payload=payload)

    with pytest.raises(PhotosApiError, match="boom"):
        client.copy_records_status("job-1")


def test_add_photos_raises_when_the_copy_does_not_finish() -> None:
    """The wait is bounded by the timeout."""

    service = _service()
    client = MagicMock(spec=PhotosCloudKitClient)
    client.start_copy_records.return_value = "job"
    client.copy_records_status.return_value = _status("IN_PROGRESS")
    album = _library(service, ALBUM_ZONE, "shared-album", client)
    root = _library(service, ROOT_ZONE, "private")

    photo = _photo(service, root, "A")
    with pytest.raises(PhotosApiError, match="did not finish"):
        album.add_photos([photo], timeout=0)
    client.modify.assert_not_called()


def test_add_photos_raises_when_the_post_is_rejected() -> None:
    """A rejected post record is reported."""

    service = _service()
    client = MagicMock(spec=PhotosCloudKitClient)
    client.start_copy_records.return_value = "job"
    client.copy_records_status.return_value = _status("COMPLETED")
    client.modify.return_value = CKModifyResponse.model_validate({
        "records": [{"recordName": "B", "serverErrorCode": "CONFLICT"}]
    })
    album = _library(service, ALBUM_ZONE, "shared-album", client)
    root = _library(service, ROOT_ZONE, "private")

    photo = _photo(service, root, "A")
    with pytest.raises(PhotosApiError, match="post .* was rejected"):
        album.add_photos([photo])
    assert isinstance(client.modify.return_value.records[0], CKErrorItem)


# Retry / partial result ---------------------------------------------------


def test_add_photos_retries_a_rejected_post_without_recopying() -> None:
    """A rejected post can be retried with the same batch id, no second copy."""
    service = _service()
    client = MagicMock(spec=PhotosCloudKitClient)
    client.start_copy_records.return_value = "job"
    client.copy_records_status.return_value = _status("COMPLETED")
    client.modify.side_effect = [
        CKModifyResponse.model_validate({
            "records": [{"recordName": "B", "serverErrorCode": "CONFLICT"}]
        }),
        _ok_modify(),
    ]
    album = _library(service, ALBUM_ZONE, "shared-album", client)
    root = _library(service, ROOT_ZONE, "private")
    photo = _photo(service, root, "A")

    def lookup(*, record_names: list[str], zone_id: Any) -> CKLookupResponse:
        batch_id = client.start_copy_records.call_args.args[0]["batchId"]
        if record_names == ["A"]:
            return CKLookupResponse.model_validate({
                "records": [_album_asset("A", batch_id)]
            })
        return CKLookupResponse.model_validate({"records": []})

    client.lookup.side_effect = lookup

    with pytest.raises(
        PhotosSharedAlbumCopyError, match="post .* was rejected"
    ) as exc_info:
        album.add_photos([photo])
    err = exc_info.value
    assert err.copied == ["A"]
    assert err.statuses
    assert err.statuses[0].status == "COMPLETED"
    assert client.start_copy_records.call_count == 1

    statuses = album.add_photos([photo], batch_id=err.batch_id)
    assert not statuses
    assert client.start_copy_records.call_count == 1
    assert client.modify.call_count == 2


def test_add_photos_retry_skips_post_already_created() -> None:
    """A retry finds a post created by an earlier attempt and posts nothing."""
    service = _service()
    client = MagicMock(spec=PhotosCloudKitClient)
    client.start_copy_records.return_value = "job"
    client.copy_records_status.return_value = _status("COMPLETED")

    modify_calls = {"n": 0}

    def modify_side_effect(*args: Any, **kwargs: Any) -> CKModifyResponse:
        modify_calls["n"] += 1
        if modify_calls["n"] == 1:
            raise PhotosApiError("boom", status=500)
        return _ok_modify()

    client.modify.side_effect = modify_side_effect

    album = _library(service, ALBUM_ZONE, "shared-album", client)
    root = _library(service, ROOT_ZONE, "private")
    photo = _photo(service, root, "A")

    def lookup(*, record_names: list[str], zone_id: Any) -> CKLookupResponse:
        batch_id = client.start_copy_records.call_args.args[0]["batchId"]
        if record_names == ["A"]:
            return CKLookupResponse.model_validate({
                "records": [_album_asset("A", batch_id)]
            })
        if modify_calls["n"] >= 1:
            return CKLookupResponse.model_validate({
                "records": [
                    {
                        "recordName": batch_id,
                        "recordType": "CPLPost",
                        "fields": {},
                    }
                ]
            })
        return CKLookupResponse.model_validate({"records": []})

    client.lookup.side_effect = lookup

    with pytest.raises(PhotosSharedAlbumCopyError):
        album.add_photos([photo])
    assert client.modify.call_count == 1

    statuses = album.add_photos(
        [photo], batch_id=client.start_copy_records.call_args.args[0]["batchId"]
    )
    assert not statuses
    assert client.modify.call_count == 1


def test_add_photos_reports_partial_result_when_a_later_job_fails() -> None:
    """A failed later job leaves the earlier job's status and copied ids."""
    service = _service()
    client = MagicMock(spec=PhotosCloudKitClient)
    client.start_copy_records.side_effect = ["job-root", "job-shared"]
    client.copy_records_status.side_effect = [
        _status("COMPLETED", jobID="job-root"),
        _status("FAILED", jobID="job-shared", serverErrorCode="QUOTA"),
    ]

    def lookup(*, record_names: list[str], zone_id: Any) -> CKLookupResponse:
        batch_id = client.start_copy_records.call_args.args[0]["batchId"]
        records: list[Any] = []
        if "A" in record_names:
            records.append(_album_asset("A", batch_id))
        if "B" in record_names:
            records.append({"recordName": "B", "serverErrorCode": "NOT_FOUND"})
        return CKLookupResponse.model_validate({"records": records})

    client.lookup.side_effect = lookup

    album = _library(service, ALBUM_ZONE, "shared-album", client)
    root = _library(service, ROOT_ZONE, "private")
    shared = _library(service, SHARED_ZONE, "shared-library")
    photos = [_photo(service, root, "A"), _photo(service, shared, "B")]

    with pytest.raises(PhotosSharedAlbumCopyError) as exc_info:
        album.add_photos(photos)
    err = exc_info.value
    assert [status.jobID for status in err.statuses] == ["job-root", "job-shared"]
    assert err.copied == ["A"]
    client.modify.assert_not_called()


def test_add_photos_shares_one_deadline_across_jobs(monkeypatch: Any) -> None:
    """A multi-library copy uses one deadline, not one per job."""
    service = _service()
    client = MagicMock(spec=PhotosCloudKitClient)
    client.start_copy_records.side_effect = ["job-1", "job-2"]

    job1_calls = {"n": 0}

    def status(job_id: str) -> PhotosCopyJobStatus:
        if job_id == "job-1":
            job1_calls["n"] += 1
            if job1_calls["n"] < 4:
                return _status("IN_PROGRESS", jobID="job-1")
            return _status("COMPLETED", jobID="job-1")
        return _status("IN_PROGRESS", jobID="job-2")

    client.copy_records_status.side_effect = status

    now = {"t": 0.0}
    sleeps = {"n": 0}

    def fake_monotonic() -> float:
        return now["t"]

    def fake_sleep(seconds: float) -> None:
        sleeps["n"] += 1
        now["t"] += seconds

    monkeypatch.setattr(time, "monotonic", fake_monotonic)
    monkeypatch.setattr(time, "sleep", fake_sleep)

    album = _library(service, ALBUM_ZONE, "shared-album", client)
    root = _library(service, ROOT_ZONE, "private")
    shared = _library(service, SHARED_ZONE, "shared-library")
    photos = [_photo(service, root, "A"), _photo(service, shared, "B")]

    with pytest.raises(PhotosApiError, match="did not finish"):
        album.add_photos(photos, timeout=5, interval=1)
    assert sleeps["n"] == 5


@pytest.mark.parametrize(
    "refusal",
    [PhotosApiError("refused", status=503), PhotosRateLimited("refused")],
)
def test_add_photos_can_resume_when_a_later_job_does_not_start(
    refusal: PhotosServiceException,
) -> None:
    """A refused second job still gives the batch id; a retry copies the rest."""
    service = _service()
    client = MagicMock(spec=PhotosCloudKitClient)
    client.start_copy_records.side_effect = ["job-root", refusal, "job-shared"]
    client.copy_records_status.return_value = _status("COMPLETED", jobID="job-shared")
    client.modify.return_value = _ok_modify()

    def lookup(*, record_names: list[str], zone_id: Any) -> CKLookupResponse:
        batch_id = client.start_copy_records.call_args.args[0]["batchId"]
        records = [_album_asset("A", batch_id)] if "A" in record_names else []
        return CKLookupResponse.model_validate({"records": records})

    client.lookup.side_effect = lookup
    album = _library(service, ALBUM_ZONE, "shared-album", client)
    root = _library(service, ROOT_ZONE, "private")
    shared = _library(service, SHARED_ZONE, "shared-library")
    photos = [_photo(service, root, "A"), _photo(service, shared, "B")]

    with pytest.raises(PhotosSharedAlbumCopyError, match="refused") as exc_info:
        album.add_photos(photos)
    err = exc_info.value
    assert err.__cause__ is refusal
    assert err.copied == ["A"]
    assert not err.statuses
    client.modify.assert_not_called()

    album.add_photos(photos, batch_id=err.batch_id)
    payload = client.start_copy_records.call_args.args[0]
    assert payload["batchId"] == err.batch_id
    assert payload["includeRecords"] == ["B"]
    client.modify.assert_called_once()


def test_add_photos_keeps_the_batch_id_when_the_album_cannot_be_read() -> None:
    """Losing the connection at the post must not hide the batch id."""
    service = _service()
    client = MagicMock(spec=PhotosCloudKitClient)
    client.start_copy_records.return_value = "job"
    client.copy_records_status.return_value = _status("COMPLETED")
    client.lookup.side_effect = PhotosApiError("offline")
    album = _library(service, ALBUM_ZONE, "shared-album", client)
    photo = _photo(service, _library(service, ROOT_ZONE, "private"), "A")

    with pytest.raises(PhotosSharedAlbumCopyError, match="offline") as exc_info:
        album.add_photos([photo])
    err = exc_info.value
    assert err.batch_id == client.start_copy_records.call_args.args[0]["batchId"]
    assert [status.status for status in err.statuses] == ["COMPLETED"]
    assert not err.copied


def test_add_photos_names_the_private_library_owner() -> None:
    """The private zone is sent with its owner, without which iCloud answers 500."""
    service = _service()
    source_client = MagicMock(spec=PhotosCloudKitClient)
    source_client.zones_list.return_value = CKZoneListResponse.model_validate({
        "zones": [{"zoneID": ALBUM_ZONE}, {"zoneID": ROOT_ZONE}]
    })
    client = MagicMock(spec=PhotosCloudKitClient)
    client.start_copy_records.return_value = "job"
    client.copy_records_status.return_value = _status("COMPLETED")
    client.lookup.return_value = CKLookupResponse(records=[])
    client.modify.return_value = _ok_modify()
    root = _library(service, PRIMARY_ZONE, "private", source_client)
    album = _library(service, ALBUM_ZONE, "shared-album", client)

    album.add_photos([_photo(service, root, "A"), _photo(service, root, "B")])

    payload = client.start_copy_records.call_args.args[0]
    assert payload["sourceZoneID"] == ROOT_ZONE
    source_client.zones_list.assert_called_once_with()


def test_add_photos_needs_the_private_library_owner() -> None:
    """Nothing is copied when the source zone's owner cannot be found."""
    service = _service()
    source_client = MagicMock(spec=PhotosCloudKitClient)
    source_client.zones_list.return_value = CKZoneListResponse(zones=[])
    client = MagicMock(spec=PhotosCloudKitClient)
    root = _library(service, PRIMARY_ZONE, "private", source_client)
    album = _library(service, ALBUM_ZONE, "shared-album", client)
    photos = [_photo(service, root, "A")]

    with pytest.raises(PhotosApiError, match="No owner found"):
        album.add_photos(photos)
    client.start_copy_records.assert_not_called()
