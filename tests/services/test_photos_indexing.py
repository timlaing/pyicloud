"""Offline Photos discovery, readiness and partial reads."""

from __future__ import annotations

from typing import cast
from unittest.mock import MagicMock, patch

import pytest

from pyicloud.common.cloudkit import CKQueryResponse, CKZoneListResponse
from pyicloud.exceptions import (
    PyiCloudConnectionException,
    PyiCloudServiceNotActivatedException,
)
from pyicloud.services.photos import (
    PhotosApiError,
    PhotosAuthError,
    PhotosRateLimited,
    PhotosService,
    PhotosServiceException,
    PhotosZoneNotFoundError,
)
from pyicloud.session import PyiCloudSession
from tests.fixture_loader import load_fixture


def _service() -> PhotosService:
    return PhotosService(
        "https://example.com",
        cast(PyiCloudSession, object()),
        {"dsid": "test"},
        None,
        None,
    )


def _status(value: str) -> CKQueryResponse:
    return CKQueryResponse.model_validate({
        "records": [
            {
                "recordName": "status",
                "recordType": "CheckIndexingState",
                "fields": {"state": {"type": "STRING", "value": value}},
            }
        ]
    })


def _zones(*names: str) -> CKZoneListResponse:
    return CKZoneListResponse.model_validate({
        "zones": [
            {
                "zoneID": {"zoneName": name, "ownerRecordName": "owner"},
                "deleted": name == "PrimarySync0",
            }
            for name in names
        ]
    })


def _page(*, typed: bool = False) -> CKQueryResponse:
    page = load_fixture("photos_all_photos_response.json")
    if typed:
        page["records"][0]["fields"]["masterRef"]["type"] = "REFERENCE"
        page["records"][1]["fields"]["filenameEnc"]["type"] = "STRING"
    return CKQueryResponse.model_validate(page)


@pytest.mark.parametrize(
    "first",
    [
        _status("RUNNING"),
        CKQueryResponse(records=[]),
        CKQueryResponse(records=_status("RUNNING").records * 2),
        PhotosApiError("busy", status=503),
        CKQueryResponse.model_validate({
            "records": [{"serverErrorCode": "ATOMIC_ERROR"}]
        }),
    ],
)
def test_retry_indexing(first: object) -> None:
    """A transient first read can recover without a new service."""
    service = _service()
    with (
        patch.object(
            service.private_client,
            "query",
            side_effect=[first, _status("FINISHED"), _page()],
        ),
        patch("pyicloud.services.photos._indexing.time.sleep") as sleep,
    ):
        preview = service.preview_library()
    sleep.assert_called_once_with(0.1)
    assert preview.items == (("ASSET_RECORD_ID_201", "all_photo.jpg"),)


@pytest.mark.parametrize(
    "error",
    [
        PhotosAuthError("auth"),
        PhotosRateLimited("slow", 60),
        PhotosApiError("invalid", status=400),
        PhotosZoneNotFoundError("missing", zone_name="Other"),
    ],
)
def test_permanent_failure(error: Exception) -> None:
    """Do not retry or reroute unrelated errors."""
    service = _service()
    with (
        patch.object(service.private_client, "query", side_effect=error) as query,
        pytest.raises(type(error)),
    ):
        service.preview_library()
    query.assert_called_once()


def test_migrated_preview() -> None:
    """Keep the replacement owner and never publish a writable root."""
    service = _service()
    with (
        patch.object(
            service.private_client,
            "zones_list",
            return_value=_zones("PrimarySync0", "PrimarySync1"),
        ),
        patch.object(
            service.private_client,
            "query",
            side_effect=[
                PhotosZoneNotFoundError("missing", zone_name="PrimarySync"),
                *[_status("NOT_FINISHED")] * 3,
                _page(),
                PhotosZoneNotFoundError("missing", zone_name="PrimarySync"),
            ],
        ) as query,
        patch("pyicloud.services.photos._indexing.time.sleep") as sleep,
    ):
        preview = service.preview_library(limit=1)
        assert preview.zone_name == "PrimarySync1"
        assert preview.indexing_state == "NOT_FINISHED"
        assert preview.items
        assert sleep.call_count == 2
        assert service.private_primary_zone is None
        assert query.call_args.kwargs["zone_id"].ownerRecordName == "owner"
        assert query.call_args.kwargs["results_limit"] == 2
        with pytest.raises(PhotosZoneNotFoundError):
            _ = service.all


@pytest.mark.parametrize(
    "names",
    [
        (),
        ("PrimarySync1", "PrimarySync2"),
        ("PrimarySync", "PrimarySync1"),
        ("PrimarySync0",),
    ],
)
def test_ambiguous_migration(names: tuple[str, ...]) -> None:
    """A deleted, absent or ambiguous zone is never guessed."""
    service = _service()
    with (
        patch.object(service.private_client, "zones_list", return_value=_zones(*names)),
        patch.object(
            service.private_client,
            "query",
            side_effect=PhotosZoneNotFoundError("missing", zone_name="PrimarySync"),
        ),
        pytest.raises(PhotosServiceException, match="unambiguous"),
    ):
        service.preview_library()


@pytest.mark.parametrize("private", [True, False])
def test_shared_preview(private: bool) -> None:
    """Only the selected shared library needs a working index."""
    service = _service()
    shared = MagicMock()
    shared.zones_list.return_value = _zones("SharedSync-A")
    shared.query.side_effect = [_status("FINISHED"), _page(typed=True)]
    with (
        patch.object(service, "_shared_client", shared),
        patch.object(
            service.private_client,
            "zones_list",
            return_value=_zones("SharedSync-A") if private else _zones(),
        ),
        patch.object(
            service.private_client, "query", side_effect=[_status("FINISHED"), _page()]
        ) as query,
    ):
        assert service.preview_library("shared:SharedSync-A").items
        assert query.call_count == (2 if private else 0)
        assert shared.query.call_count == (0 if private else 2)


def test_preview_rejects_bad_routes() -> None:
    """Reject invalid requests before reading the index."""
    service = _service()
    with pytest.raises(ValueError):
        service.preview_library(limit=0)
    with pytest.raises(PhotosServiceException, match="Expected"):
        service.preview_library("shared")
    with (
        patch.object(
            service.private_client,
            "zones_list",
            return_value=_zones("SharedSync-A", "SharedSync-A"),
        ),
        pytest.raises(PhotosServiceException, match="Ambiguous"),
    ):
        service.preview_library("shared:SharedSync-A")
    with (
        patch.object(service.private_client, "zones_list", return_value=_zones()),
        patch.object(service, "_shared_client") as shared,
    ):
        shared.zones_list.return_value = _zones()
        with pytest.raises(PhotosServiceException, match="No Photos"):
            service.preview_library("shared:SharedSync-A")


def test_preview_rejects_record_errors() -> None:
    """Never use a mixed status or report a failed page as empty."""
    service = _service()
    error = CKQueryResponse.model_validate({
        "records": [{"serverErrorCode": "UNKNOWN_ITEM"}]
    })
    with (
        patch.object(
            service.private_client,
            "query",
            side_effect=[
                error,
                CKQueryResponse(records=[]),
                error,
                *[CKQueryResponse(records=[])] * 3,
                _status("FINISHED"),
                error,
            ],
        ) as query,
        patch("pyicloud.services.photos._indexing.time.sleep"),
    ):
        for _ in range(2):
            with pytest.raises(PhotosServiceException, match="Cannot preview"):
                service.preview_library()
        assert query.call_count == 6
        with pytest.raises(PhotosServiceException, match="record errors"):
            service.preview_library()


@pytest.mark.parametrize("private", [True, False])
@pytest.mark.parametrize("failure", ["index", "connection"])
def test_sibling_recovery(private: bool, failure: str) -> None:
    """Unavailable zones do not hide later siblings or poison the cache."""
    service = _service()
    shared = MagicMock()
    zones = _zones("Slow", "Ready")
    shared.zones_list.return_value = _zones() if private else zones
    unavailable = (
        [_status("RUNNING")] * 3
        if failure == "index"
        else [PyiCloudConnectionException("unavailable")]
    )
    responses = [*unavailable, *[_status("FINISHED")] * 3]
    shared.query.side_effect = responses
    with (
        patch.object(service, "_shared_client", shared),
        patch.object(
            service.private_client,
            "zones_list",
            return_value=zones if private else _zones(),
        ),
        patch.object(
            service.private_client,
            "query",
            side_effect=[_status("FINISHED"), *responses],
        ),
        patch("pyicloud.services.photos._indexing.time.sleep"),
    ):
        prefix = "" if private else "shared:"
        first = service.libraries
        assert prefix + "Ready" in first
        assert prefix + "Slow" not in first
        assert prefix + "Slow" in service.libraries


def test_busy_root_stays_closed() -> None:
    """Normal operations require a complete index."""
    service = _service()
    with (
        patch.object(
            service.private_client, "query", return_value=_status("RUNNING")
        ) as query,
        patch("pyicloud.services.photos._indexing.time.sleep"),
        pytest.raises(
            PyiCloudServiceNotActivatedException, match="PrimarySync.*RUNNING"
        ),
    ):
        _ = service.all
    assert query.call_count == 3


def test_transient_root_failure_preserves_shared_access() -> None:
    """Retry exhaustion should not hide a ready shared library."""
    service = _service()
    with (
        patch.object(service, "_shared_client") as shared,
        patch.object(
            service.private_client,
            "query",
            side_effect=PhotosApiError("busy", status=503),
        ) as query,
        patch("pyicloud.services.photos._indexing.time.sleep"),
    ):
        shared.zones_list.return_value = _zones("SharedSync-A")
        shared.query.return_value = _status("FINISHED")
        assert "shared:SharedSync-A" in service.libraries
        assert query.call_count == 3


def test_invalid_root_query_propagates() -> None:
    """Do not hide configuration errors behind partial discovery."""
    service = _service()
    with (
        patch.object(
            service.private_client,
            "query",
            side_effect=PhotosApiError("invalid", status=400),
        ),
        pytest.raises(PhotosApiError),
    ):
        _ = service.libraries


@pytest.mark.parametrize("key", [None, 42, False, []])
def test_preview_rejects_non_string_library(key: object) -> None:
    """Invalid caller input fails before any network request."""
    service = _service()
    with (
        patch.object(service.private_client, "query") as query,
        patch.object(service.private_client, "zones_list") as zones,
        pytest.raises(ValueError, match="library must be a string"),
    ):
        service.preview_library(cast(str, key))
    query.assert_not_called()
    zones.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    [
        PyiCloudConnectionException("unavailable"),
        PhotosApiError("busy", status=503),
        PhotosApiError("transport"),
    ],
)
def test_preview_falls_back_to_available_database(failure: Exception) -> None:
    """A failed private listing must not hide a matching shared library."""
    service = _service()
    with (
        patch.object(service.private_client, "zones_list", side_effect=failure),
        patch.object(service.private_client, "query") as private_query,
        patch.object(service, "_shared_client") as shared,
    ):
        shared.zones_list.return_value = _zones("SharedSync-A")
        shared.query.side_effect = [_status("FINISHED"), _page()]
        preview = service.preview_library("shared:SharedSync-A")
        assert preview.zone_name == "SharedSync-A"
        assert shared.query.call_args.kwargs["zone_id"].ownerRecordName == "owner"
        private_query.assert_not_called()


def test_preview_does_not_infer_absence_from_partial_inventory() -> None:
    """Preserve the transport failure when the other database has no match."""
    service = _service()
    failure = PyiCloudConnectionException("unavailable")
    with (
        patch.object(service.private_client, "zones_list", side_effect=failure),
        patch.object(service, "_shared_client") as shared,
    ):
        shared.zones_list.return_value = _zones()
        with pytest.raises(PyiCloudConnectionException, match="unavailable"):
            service.preview_library("shared:SharedSync-A")


@pytest.mark.parametrize(
    "failure",
    [
        PhotosAuthError("auth"),
        PhotosRateLimited("slow"),
        PhotosApiError("invalid", status=400),
    ],
)
def test_preview_provider_errors_are_not_rerouted(failure: Exception) -> None:
    """Do not conceal an account-wide or permanent failure."""
    service = _service()
    with (
        patch.object(service.private_client, "zones_list", side_effect=failure),
        patch.object(service, "_shared_client") as shared,
        pytest.raises(type(failure)),
    ):
        service.preview_library("shared:SharedSync-A")
    shared.zones_list.assert_not_called()


@pytest.mark.parametrize(
    "failure", [PhotosAuthError("auth"), PhotosRateLimited("slow")]
)
@pytest.mark.parametrize("source", ["private-list", "shared-list", "shared-query"])
def test_discovery_propagates_account_failures(failure: Exception, source: str) -> None:
    """Do not turn authentication or throttling into a partial success."""
    service = _service()
    with (
        patch.object(service.private_client, "query", return_value=_status("FINISHED")),
        patch.object(service.private_client, "zones_list") as private,
        patch.object(service, "_shared_client") as shared,
    ):
        private.return_value = _zones()
        shared.zones_list.return_value = _zones("SharedSync-A")
        if source == "private-list":
            private.side_effect = failure
        elif source == "shared-list":
            shared.zones_list.side_effect = failure
        else:
            shared.query.side_effect = failure
        with pytest.raises(type(failure)):
            _ = service.libraries
