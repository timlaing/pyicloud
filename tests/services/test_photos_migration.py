"""Read-only migrated primary Photos discovery and access."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest

from pyicloud.common.cloudkit import (
    CKLookupResponse,
    CKQueryObject,
    CKQueryResponse,
    CKRecord,
    CKZoneChangesZoneReq,
    CKZoneID,
    CKZoneIDReq,
    CKZoneListResponse,
)
from pyicloud.common.cloudkit.client import CloudKitContainerClient
from pyicloud.services.photos import (
    PhotosApiError,
    PhotosAuthError,
    PhotosRateLimited,
    PhotosService,
    PhotosServiceException,
    PhotosZoneNotFoundError,
)
from pyicloud.services.photos._migration import MIGRATED_KEY, MIGRATED_SCOPE
from pyicloud.services.photos.service import PhotoAsset, PhotoLibrary
from pyicloud.services.photos.sync import PhotoSyncOptions, run_photo_sync
from pyicloud.session import PyiCloudSession
from tests.fixture_loader import load_fixture

ZONE = {
    "zoneName": "PrimarySync1",
    "ownerRecordName": "owner",
    "zoneType": "REGULAR_CUSTOM_ZONE",
}
ASSET_ID = "ASSET_RECORD_ID_201"


def _service(**params: Any) -> PhotosService:
    return PhotosService(
        "https://example.com",
        cast(PyiCloudSession, object()),
        {"dsid": "test", **params},
        None,
        None,
    )


def _zones(*zones: dict[str, Any]) -> CKZoneListResponse:
    return CKZoneListResponse.model_validate({"zones": [{"zoneID": z} for z in zones]})


def _missing() -> PhotosZoneNotFoundError:
    return PhotosZoneNotFoundError("missing", zone_name="PrimarySync")


def _status(state: str = "FINISHED") -> CKQueryResponse:
    return CKQueryResponse.model_validate({
        "records": [
            {
                "recordName": "status",
                "recordType": "CheckIndexingState",
                "fields": {"state": {"type": "STRING", "value": state}},
            }
        ],
        "syncToken": "must-not-be-published",
    })


def _page() -> CKQueryResponse:
    data = load_fixture("photos_all_photos_response.json")
    data["records"][0]["fields"]["masterRef"]["type"] = "REFERENCE"
    data["records"][1]["fields"]["filenameEnc"]["type"] = "STRING"
    data["records"][1]["fields"]["resOriginalRes"] = {
        "type": "ASSETID",
        "value": {"size": 7, "downloadURL": "https://example.com/photo.jpg"},
    }
    return CKQueryResponse.model_validate(data)


@pytest.fixture(name="migrated")
def _migrated() -> Any:
    """Discover via the real client adapter with a mocked CloudKit transport."""
    service = _service()
    with (
        patch.object(
            service.private_client, "zones_list", return_value=_zones(ZONE)
        ) as zones,
        patch.object(service.private_client, "query", side_effect=_missing()),
        patch.object(service._shared_client, "zones_list", return_value=_zones()),  # pylint: disable=protected-access
        patch.object(CloudKitContainerClient, "query", return_value=_status()) as query,
    ):
        libraries = service.libraries
        assert list(libraries) == [MIGRATED_KEY]
        assert service.private_primary_zone is None
        zones.assert_called_once()
        query.assert_called_once()
        assert query.call_args.kwargs["zone_id"] == CKZoneIDReq(**ZONE)
    library = libraries[MIGRATED_KEY]
    assert isinstance(library, PhotoLibrary)
    assert library.scope == MIGRATED_SCOPE
    assert library.zone_id == ZONE
    assert library.current_sync_token is None
    return service, library


def test_migrated_list_lookup_and_download(migrated: Any) -> None:
    """Every record request uses the discovered owner; no root cursor is exposed."""
    service, library = migrated
    page = _page()
    with (
        patch.object(
            CloudKitContainerClient, "query", side_effect=[CKQueryResponse(), page]
        ) as query,
        patch.object(
            CloudKitContainerClient,
            "raw_post",
            return_value={
                "batch": [{"records": [{"fields": {"itemCount": {"value": 1}}}]}]
            },
        ) as count,
        patch.object(
            CloudKitContainerClient,
            "lookup",
            return_value=CKLookupResponse(records=page.records),
        ) as lookup,
        patch.object(
            CloudKitContainerClient, "download_asset_bytes", return_value=b"content"
        ) as download,
        patch.object(
            service.private_client, "download_asset_bytes"
        ) as unbound_download,
    ):
        album = library.all
        asset = next(iter(album.photos))
        assert asset.id == ASSET_ID
        assert asset.download() == b"content"
        assert album[ASSET_ID].id == ASSET_ID
        assert all(
            call.kwargs["zone_id"] == CKZoneIDReq(**ZONE)
            for call in query.call_args_list + lookup.call_args_list
        )
        assert count.call_args.args[1]["batch"][0]["zoneID"] == ZONE
        download.assert_called_once_with("https://example.com/photo.jpg")
        unbound_download.assert_not_called()
    library.current_sync_token = "ignored"
    assert library.current_sync_token is None


@pytest.mark.parametrize(
    "zones",
    [
        (),
        ({"zoneName": "PrimarySync1"},),
        ({**ZONE, "ownerRecordName": ""},),
        ({**ZONE, "ownerRecordName": " owner"},),
        ({**ZONE, "zoneType": "OTHER"},),
        (ZONE, {"zoneName": "PrimarySync"}),
        (ZONE, {"zoneName": "PrimarySync2"}),
        (ZONE, ZONE),
        ({"zoneName": "PrimarySync2", "ownerRecordName": "owner"},),
    ],
)
def test_reject_ambiguous_or_unowned_replacement(
    zones: tuple[dict[str, Any], ...],
) -> None:
    """Missing or conflicting identity cannot create a usable library."""
    service = _service()
    with (
        patch.object(service.private_client, "query", side_effect=_missing()),
        patch.object(service.private_client, "zones_list", return_value=_zones(*zones)),
        patch.object(service._shared_client, "zones_list", return_value=_zones()),  # pylint: disable=protected-access
        patch.object(CloudKitContainerClient, "query") as query,
        pytest.raises(PhotosZoneNotFoundError),
    ):
        _ = service.libraries
    query.assert_not_called()


@pytest.mark.parametrize("dsid", [None, "", " ", True])
def test_missing_account_identity(dsid: Any) -> None:
    """Discovery is unavailable without an identified account."""
    service = _service(dsid=dsid)
    with (
        patch.object(service.private_client, "query", side_effect=_missing()),
        patch.object(service.private_client, "zones_list") as private_zones,
        patch.object(service._shared_client, "zones_list", return_value=_zones()),  # pylint: disable=protected-access
        pytest.raises(PhotosZoneNotFoundError),
    ):
        _ = service.libraries
    private_zones.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [
        PhotosApiError("missing", status=404),
        PhotosZoneNotFoundError("missing", zone_name="other"),
        PhotosRateLimited("slow"),
        PhotosAuthError("unauthorized"),
    ],
)
def test_no_migration_after_unrelated_error(error: Exception) -> None:
    """An unrelated error never establishes evidence of migration."""
    service = _service()
    with (
        patch.object(service.private_client, "query", side_effect=error),
        patch.object(service.private_client, "zones_list") as zones,
        patch.object(service._shared_client, "zones_list", return_value=_zones()),  # pylint: disable=protected-access
        pytest.raises(type(error)),
    ):
        _ = service.libraries
    zones.assert_not_called()


def test_not_ready_migration_is_not_published() -> None:
    """The preview remains available, but a normal library requires readiness."""
    service = _service()
    with (
        patch.object(service.private_client, "query", side_effect=_missing()),
        patch.object(service.private_client, "zones_list", return_value=_zones(ZONE)),
        patch.object(service._shared_client, "zones_list", return_value=_zones()),  # pylint: disable=protected-access
        patch.object(CloudKitContainerClient, "query", return_value=_status("RUNNING")),
        patch("pyicloud.services.photos._indexing.time.sleep"),
        pytest.raises(PhotosZoneNotFoundError),
    ):
        _ = service.libraries


def test_root_present_does_not_expose_migrated_names() -> None:
    """A conventional root and migrated name never expose two writable libraries."""
    service = _service()
    with (
        patch.object(service.private_client, "query", return_value=_status()),
        patch.object(
            service.private_client,
            "zones_list",
            return_value=_zones({"zoneName": "PrimarySync"}, ZONE),
        ),
        patch.object(service._shared_client, "zones_list", return_value=_zones(ZONE)),  # pylint: disable=protected-access
    ):
        assert list(service.libraries) == ["root"]


def test_migration_writes_and_stateful_calls_fail(migrated: Any) -> None:
    """Neither facade operations nor the bound client can issue a write."""
    service, library = migrated
    client = library._client  # pylint: disable=protected-access
    assert client is not None
    with (
        patch.object(
            CloudKitContainerClient, "query", side_effect=[CKQueryResponse(), _page()]
        ),
        patch.object(
            CloudKitContainerClient,
            "raw_post",
            return_value={
                "batch": [{"records": [{"fields": {"itemCount": {"value": 1}}}]}]
            },
        ),
    ):
        album = library.all
        asset = next(iter(album.photos))
    directory = Path("not-created")
    with (
        patch.object(CloudKitContainerClient, "modify") as modify,
        patch.object(CloudKitContainerClient, "raw_post") as post,
        patch.object(Path, "mkdir") as mkdir,
        patch("pyicloud.services.photos.sync.create_photo_sync_state") as state,
    ):
        for invoke in (
            lambda: library.create_album("new"),
            lambda: library.create_album_correlated("new"),
            lambda: library.upload_file("file"),
            lambda: library.add_photos([asset]),
            library.owned_zone_id,
            library.sync_cursor,
            lambda: list(library.iter_changes()),
            lambda: album.rename("new"),
            album.delete,
            lambda: album.add_photo(asset),
            lambda: album.add_photo_correlated(asset),
            asset.favorite,
            asset.unfavorite,
            asset.delete,
            lambda: client.modify(operations=[], zone_id=CKZoneIDReq(**ZONE)),
            lambda: client.upload_file("file", zone_name="PrimarySync"),
            lambda: client.start_copy_records({}),
            client.zones_list,
            client.database_changes,
            lambda: list(
                client.iter_changes(
                    zone_req=CKZoneChangesZoneReq(zoneID=CKZoneID(**ZONE))
                )
            ),
            lambda: client.upload_status([]),
            lambda: run_photo_sync(
                service, PhotoSyncOptions(directory, library=MIGRATED_KEY)
            ),
            lambda: service.private_client.modify(
                operations=[], zone_id=CKZoneIDReq(**ZONE)
            ),
            lambda: service.private_client.start_copy_records({"sourceZoneID": ZONE}),
            lambda: service.private_client.upload_file(
                "file", zone_name=ZONE["zoneName"]
            ),
        ):
            with pytest.raises(PhotosServiceException):
                invoke()
        modify.assert_not_called()
        post.assert_not_called()
        mkdir.assert_not_called()
        state.assert_not_called()


@pytest.mark.parametrize("change", ["account", "endpoint", "session", "client", "zone"])
def test_stale_migration_handles_fail_before_read(migrated: Any, change: str) -> None:
    """A handle must not silently switch account, database, session or zone."""
    service, library = migrated
    with patch.object(CloudKitContainerClient, "query", return_value=CKQueryResponse()):
        album = library.all
    if change == "account":
        service.params["dsid"] = "another"
    elif change == "endpoint":
        service.service_endpoint = "https://other.example.com"
    elif change == "session":
        service._BaseService__session = object()  # pylint: disable=protected-access
    elif change == "client":
        service._private_client = object()  # pylint: disable=protected-access
    else:
        library.zone_id["ownerRecordName"] = "another"
    with (
        patch.object(CloudKitContainerClient, "query") as query,
        patch.object(CloudKitContainerClient, "raw_post") as count,
        pytest.raises(PhotosServiceException),
    ):
        next(iter(album.photos))
    query.assert_not_called()
    count.assert_not_called()


@pytest.mark.parametrize(
    "different",
    [
        {"zoneName": "PrimarySync"},
        {**ZONE, "ownerRecordName": "another"},
        {**ZONE, "zoneType": "OTHER"},
    ],
)
def test_reject_foreign_records(migrated: Any, different: dict[str, str]) -> None:
    """Reject explicit contradictory zone identities in returned records."""
    _, library = migrated
    client = library._client  # pylint: disable=protected-access
    record = _status().records[0].model_dump(exclude_none=True)
    record["zoneID"] = different
    response = CKQueryResponse.model_validate({"records": [record]})
    with (
        patch.object(CloudKitContainerClient, "query", return_value=response),
        pytest.raises(PhotosServiceException, match="different zone"),
    ):
        client.query(
            query=CKQueryObject(recordType="CheckIndexingState"),
            zone_id=CKZoneIDReq(**ZONE),
        )


def test_deleted_primary_does_not_make_replacement_ambiguous(migrated: Any) -> None:
    """A deleted predecessor is not a competing live primary zone."""
    service, _ = migrated
    inventory = CKZoneListResponse.model_validate({
        "zones": [
            {"zoneID": {"zoneName": "PrimarySync"}, "deleted": True},
            {"zoneID": ZONE},
        ]
    })
    with (
        patch.object(service.private_client, "query", side_effect=_missing()),
        patch.object(service.private_client, "zones_list", return_value=inventory),
        patch.object(service._shared_client, "zones_list", return_value=_zones()),  # pylint: disable=protected-access
        patch.object(CloudKitContainerClient, "query", return_value=_status()),
    ):
        assert list(service.libraries) == [MIGRATED_KEY]


@pytest.mark.parametrize("change", ["account", "endpoint", "during_inventory"])
def test_account_route_must_match_discovering_client(change: str) -> None:
    """A client built before an account or endpoint change is not evidence."""
    service = _service()

    def inventory() -> CKZoneListResponse:
        service.params["dsid"] = "changed"
        return _zones(ZONE)

    if change == "account":
        service.params["dsid"] = "changed"
    elif change == "endpoint":
        service.service_endpoint = "https://example.com/other"
    error_type = (
        PhotosServiceException
        if change == "during_inventory"
        else PhotosZoneNotFoundError
    )
    with (
        patch.object(service.private_client, "query", side_effect=_missing()),
        patch.object(
            service.private_client, "zones_list", side_effect=inventory
        ) as zones,
        patch.object(service._shared_client, "zones_list", return_value=_zones()),  # pylint: disable=protected-access
        patch.object(CloudKitContainerClient, "query") as query,
        pytest.raises(error_type),
    ):
        _ = service.libraries
    query.assert_not_called()
    assert zones.call_count == int(change == "during_inventory")


def test_shared_database_cannot_supply_migrated_primary() -> None:
    """Even a matching name and owner in the shared database is insufficient."""
    service = _service()
    with (
        patch.object(service.private_client, "query", side_effect=_missing()),
        patch.object(service.private_client, "zones_list", return_value=_zones()),
        patch.object(service._shared_client, "zones_list", return_value=_zones(ZONE)),  # pylint: disable=protected-access
        patch.object(CloudKitContainerClient, "query") as query,
        pytest.raises(PhotosZoneNotFoundError),
    ):
        _ = service.libraries
    query.assert_not_called()


def test_partial_migration_discovery_is_not_cached(migrated: Any) -> None:
    """The conventional primary can recover without a new service instance."""
    service, _ = migrated
    with (
        patch.object(service.private_client, "query", return_value=_status()),
        patch.object(
            service.private_client,
            "zones_list",
            return_value=_zones({"zoneName": "PrimarySync"}),
        ),
        patch.object(service._shared_client, "zones_list", return_value=_zones()),  # pylint: disable=protected-access
    ):
        assert list(service.libraries) == ["root"]


def test_foreign_lookup_and_cross_zone_count_fail(migrated: Any) -> None:
    """Do not accept results or counts from a different owner or zone."""
    _, library = migrated
    client = library._client  # pylint: disable=protected-access
    record = _status().records[0].model_dump(exclude_none=True)
    record["zoneID"] = {"zoneName": "PrimarySync"}
    response = CKLookupResponse.model_validate({"records": [record]})
    with (
        patch.object(CloudKitContainerClient, "lookup", return_value=response),
        pytest.raises(PhotosServiceException, match="different zone"),
    ):
        client.lookup(record_names=["status"], zone_id=CKZoneIDReq(**ZONE))
    with (
        patch.object(CloudKitContainerClient, "raw_post") as raw,
        pytest.raises(PhotosServiceException, match="different zone"),
    ):
        client.batch_count(container_id="count", zone_id={"zoneName": "PrimarySync"})
    raw.assert_not_called()


def test_account_change_during_download_rejects_bytes(migrated: Any) -> None:
    """Recheck the binding after a transport read, before returning data."""
    service, library = migrated
    client = library._client  # pylint: disable=protected-access

    def transfer(_: str) -> bytes:
        service.params["dsid"] = "changed"
        return b"data"

    with (
        patch.object(
            CloudKitContainerClient, "download_asset_bytes", side_effect=transfer
        ),
        pytest.raises(PhotosServiceException, match="account or route changed"),
    ):
        client.download_asset_bytes("https://example.com/photo.jpg")


def test_migration_auth_error_is_not_swallowed() -> None:
    """An auth failure in the candidate is not an indexing failure."""
    service = _service()
    with (
        patch.object(service.private_client, "query", side_effect=_missing()),
        patch.object(service.private_client, "zones_list", return_value=_zones(ZONE)),
        patch.object(
            CloudKitContainerClient, "query", side_effect=PhotosAuthError("auth")
        ),
        pytest.raises(PhotosAuthError),
    ):
        _ = service.libraries


def test_migrated_library_cannot_use_unbound_client(migrated: Any) -> None:
    """An ordinary client is not an authenticated migrated-zone binding."""
    service, library = migrated
    library._client = service.private_client  # pylint: disable=protected-access
    with (
        patch.object(CloudKitContainerClient, "query") as query,
        pytest.raises(PhotosServiceException, match="bound client"),
    ):
        _ = library.all
    query.assert_not_called()


def test_read_only_classification_survives_metadata_changes(migrated: Any) -> None:
    """Changing public scope and zone metadata cannot turn a handle into root."""
    _, library = migrated
    library.scope = "private"
    library.zone_id = {"zoneName": "PrimarySync"}
    assert library.current_sync_token is None
    with (
        patch.object(CloudKitContainerClient, "modify") as modify,
        pytest.raises(PhotosServiceException, match="standalone downloads only"),
    ):
        library.create_album("new")
    modify.assert_not_called()
    with pytest.raises(PhotosServiceException, match="different zone"):
        _ = library.all


def test_detached_migrated_asset_cannot_be_added_to_root() -> None:
    """An explicit migrated record is read-only even without its library handle."""
    service = _service()
    records = [record for record in _page().records if isinstance(record, CKRecord)]
    asset_record, master = records
    asset_record.zoneID = CKZoneID(**ZONE)
    detached = PhotoAsset(service, master, asset_record)
    with (
        patch.object(
            service.private_client, "query", side_effect=[_status(), CKQueryResponse()]
        ),
        patch.object(CloudKitContainerClient, "modify") as modify,
        pytest.raises(PhotosServiceException, match="standalone downloads only"),
    ):
        service.all.add_photo(detached)
    modify.assert_not_called()
