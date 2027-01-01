"""Offline cross-checks for private and shared Photos cleanup."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from pyicloud.common.cloudkit import CKRecord, CKTombstoneRecord, CKZoneID
from pyicloud.services.photos import PhotoSyncOptions, run_photo_sync
from pyicloud.services.photos._cleanup import removal_evidence
from pyicloud.services.photos.exceptions import PhotosServiceException
from tests.services.test_photos_sync import (
    DummyAlbum,
    DummyAsset,
    DummyService,
    _review_temp,
    _sync_case,
)
from tests.test_cov_photos_cloudkit_service import _raw_library


def _asset(
    name: str = "a",
    master: str = "m",
    deleted: int = 1,
    hidden: int = 0,
    *,
    zone: dict[str, str] | None = None,
) -> CKRecord:
    if zone is None:
        zone = {"zoneName": "PrimarySync", "ownerRecordName": "expected"}
    fields: dict[str, Any] = {
        "isDeleted": {"type": "INT64", "value": deleted},
        "isHidden": {"type": "INT64", "value": hidden},
    }
    if master:
        fields["masterRef"] = {
            "type": "REFERENCE",
            "value": {"recordName": master, "zoneID": zone},
        }
    return CKRecord.model_validate({
        "recordName": name,
        "recordType": "CPLAsset",
        "recordChangeTag": "rev",
        "zoneID": zone,
        "fields": fields,
    })


class Album(list[Any]):
    """Expose raw records through the same interface as smart albums."""

    @property
    def photos(self) -> list[Any]:
        """Expose a separate listing for count checks."""
        return [SimpleNamespace(id=r.recordName, asset_record=r) for r in self]


def _library(scope: str = "private") -> tuple[Any, Any, Any]:
    name = "PrimarySync" if scope == "private" else "zone"
    client = Mock()
    zone = (
        {"zoneName": name, "ownerRecordName": "expected"}
        if scope == "private"
        else {"zoneName": name}
    )
    page = SimpleNamespace(
        zoneID=CKZoneID(zoneName=name),
        syncToken="1",
        moreComing=False,
        records=[_asset(zone=zone)],
    )
    client.iter_changes.return_value = [page]
    client.lookup.return_value.records = [_asset(zone=zone)]
    library = SimpleNamespace(
        scope=scope,
        _client=client,
        zone_id={"zoneName": name},
        service=SimpleNamespace(
            private_primary_zone={"zoneName": name, "ownerRecordName": "expected"}
        ),
        albums={"Hidden": Album(), "Recently Deleted": Album([_asset(zone=zone)])},
    )
    return library, page, client


def test_private_removal_evidence() -> None:
    """All three sources must agree and no active reference may survive."""
    library, page, client = _library()
    assert removal_evidence(library, {"a"}, set()).keys() == {"a"}
    assert not removal_evidence(library, {"a"}, {"m"})
    for result in [
        [],
        [_asset(), _asset()],
        [_asset("b")],
        [_asset(master="other")],
        [_asset(hidden=1)],
        [_asset(deleted=0)],
        [_asset().model_copy(update={"recordChangeTag": "new"})],
        [_asset().model_copy(update={"zoneID": CKZoneID(zoneName="other")})],
    ]:
        client.lookup.return_value.records = result
        assert not removal_evidence(library, {"a"}, set())
    client.lookup.return_value.records = [_asset()]
    for hidden in [_asset("other"), _asset(master="other"), _asset(master="")]:
        library.albums["Hidden"] = Album([hidden])
        assert not removal_evidence(library, {"a"}, set())
    library.albums["Hidden"] = Album()
    library.albums["Recently Deleted"] = Album([_asset(master="other")])
    assert not removal_evidence(library, {"a"}, set())
    library.albums["Recently Deleted"] = Album([_asset(), _asset()])
    with pytest.raises(PhotosServiceException, match="Incomplete"):
        removal_evidence(library, {"a"}, set())
    page.records = []
    library.albums["Recently Deleted"] = Album()
    assert not removal_evidence(library, {"a"}, set())


def test_shared_change_pages() -> None:
    """Active references on later pages, duplicates and tombstones block moves."""
    library, page, client = _library("shared-library")
    library.albums = {}
    assert removal_evidence(library, {"a"}, set())
    page.moreComing = True
    with pytest.raises(PhotosServiceException, match="Incomplete"):
        removal_evidence(library, {"a"}, set())
    client.iter_changes.return_value = [page, page]
    with pytest.raises(PhotosServiceException, match="Invalid"):
        removal_evidence(library, {"a"}, set())
    last = SimpleNamespace(zoneID=page.zoneID, syncToken="2", moreComing=False)
    client.iter_changes.return_value = [page, last]
    for record in [
        _asset("other", deleted=0, hidden=1, zone=library.zone_id),
        _asset(zone=library.zone_id),
        CKTombstoneRecord(recordName="a", deleted=True),
    ]:
        last.records = [record]
        assert not removal_evidence(library, {"a"}, set())
    for invalid in [
        None,
        _asset("b", "", 0, zone=library.zone_id),
        _asset("a", "", 0, zone=library.zone_id),
    ]:
        last.records = [invalid]
        with pytest.raises(PhotosServiceException):
            removal_evidence(library, {"a"}, set())


def _owned(owner: str) -> CKRecord:
    return _asset(zone={"zoneName": "PrimarySync", "ownerRecordName": owner})


def test_cleanup_owner_binding() -> None:
    """Both record and master must match the verified owner."""
    library, page, client = _library()
    client.lookup.return_value.records = [_owned("expected")]
    first = removal_evidence(library, {"a"}, set())
    assert first
    client.lookup.return_value.records = [_owned("wrong")]
    assert not removal_evidence(library, {"a"}, set())
    client.lookup.return_value.records = [_asset()]
    library.albums["Recently Deleted"] = Album([_owned("wrong")])
    assert not removal_evidence(library, {"a"}, set())
    library.albums["Recently Deleted"] = Album([_asset()])
    page.records = [_owned("wrong")]
    with pytest.raises(PhotosServiceException, match="Unexpected"):
        removal_evidence(library, {"a"}, set())
    page.records = [_asset()]
    library.service.private_primary_zone["ownerRecordName"] = "new"
    page.records = [_owned("new")]
    library.albums["Recently Deleted"] = Album([_owned("new")])
    client.lookup.return_value.records = [_owned("new")]
    assert removal_evidence(library, {"a"}, set())["a"] != first["a"]
    library.service.private_primary_zone = None
    assert not removal_evidence(library, {"a"}, set())
    library.service.private_primary_zone = {
        "zoneName": "other",
        "ownerRecordName": "expected",
    }
    assert not removal_evidence(library, {"a"}, set())


def test_shared_cleanup_requires_discovered_owner() -> None:
    """A shared database requires the owner on its route and change page."""
    library, page, client = _library("shared-library")
    library.database_scope = "shared"
    assert not removal_evidence(library, {"a"}, set())
    library.zone_id["ownerRecordName"] = "owner"
    with pytest.raises(PhotosServiceException, match="Invalid"):
        removal_evidence(library, {"a"}, set())
    page.zoneID = CKZoneID(**library.zone_id)
    page.records = [_asset(zone=library.zone_id)]
    client.lookup.return_value.records = [_asset(zone=library.zone_id)]
    assert removal_evidence(library, {"a"}, set())
    client.lookup.return_value.records = [
        _asset().model_copy(
            update={"zoneID": CKZoneID(zoneName="zone", ownerRecordName="another")}
        )
    ]
    assert not removal_evidence(library, {"a"}, set())


@pytest.mark.parametrize("typed", [True, False])
def test_zone_cursor_isolation(typed: bool) -> None:
    """Typed and legacy tokens must come from one live, correctly owned zone."""
    client = Mock()
    session = Mock()
    library = _raw_library(
        client=client if typed else None,
        session=object() if typed else session,
        zone_id={"zoneName": "shared", "ownerRecordName": "B", "zoneType": "custom"},
    )
    library.scope = "shared-library"

    def cursor(rows: list[dict[str, Any]]) -> str:
        library.current_sync_token = None
        if typed:
            client.zones_list.return_value.zones = [
                SimpleNamespace(
                    zoneID=CKZoneID(**row["zoneID"]),
                    deleted=row.get("deleted", False),
                    syncToken=row.get("syncToken"),
                )
                for row in rows
            ]
        else:
            session.post.return_value.json.return_value = {"zones": rows}
        token = library.sync_cursor()
        assert isinstance(token, str)
        return token

    right = {"zoneID": dict(library.zone_id), "syncToken": "right"}
    wrong = {"zoneID": dict(library.zone_id, ownerRecordName="A"), "syncToken": "wrong"}
    assert cursor([wrong, right]) == "right"
    assert cursor([dict(right, deleted=True), right]) == "right"
    for rows in [
        [wrong],
        [right, right],
        [dict(right, zoneID={"zoneName": "shared"})],
        [dict(right, zoneID=dict(library.zone_id, zoneType="other"))],
    ]:
        with pytest.raises(PhotosServiceException):
            cursor(rows)
    del library.zone_id["ownerRecordName"]
    with pytest.raises(PhotosServiceException):
        cursor([wrong, right])


def test_contradictory_owner_preserves_local_file() -> None:
    """Run real removal checks across scans without a mocked evidence verdict."""
    with _review_temp() as folder:
        _sync_case(folder, [DummyAsset("a", "audit.jpg")])
        service = DummyService(DummyAlbum("all", []), cursor="current")
        library, _, client = _library()
        library.all = service.all
        library.sync_cursor = service.sync_cursor
        service.libraries["root"] = library
        options = PhotoSyncOptions(folder, auto_delete=True)
        for owner, reason in [
            ("expected", "awaiting-second-scan"),
            ("other", "unconfirmed"),
            ("expected", "awaiting-second-scan"),
        ]:
            client.lookup.return_value.records = [_owned(owner)]
            result = run_photo_sync(service, options)
            assert result.items[0].reason == reason
            assert (folder / "audit.jpg").is_file()
        assert run_photo_sync(service, options).deleted_count == 1


def test_master_reference_cannot_cross_zones() -> None:
    """An explicitly foreign master invalidates an otherwise matching lookup."""
    library, _, client = _library()
    record = _owned("expected")
    record.fields.get_value("masterRef").zoneID = CKZoneID(
        zoneName="PrimarySync", ownerRecordName="foreign"
    )
    client.lookup.return_value.records = [record]
    assert not removal_evidence(library, {"a"}, set())


@pytest.mark.parametrize("source", ["changes", "deleted", "lookup"])
@pytest.mark.parametrize("missing", ["record", "master"])
def test_missing_cleanup_zone_identity(source: str, missing: str) -> None:
    """Missing zone fields never authorize removal in any evidence source."""
    library, page, client = _library()
    record = _asset()
    if missing == "record":
        record.zoneID = None
    else:
        record.fields.get_value("masterRef").zoneID = None
    if source == "changes":
        page.records = [record]
        with pytest.raises(PhotosServiceException, match="Unexpected"):
            removal_evidence(library, {"a"}, set())
        client.lookup.assert_not_called()
        return
    if source == "deleted":
        library.albums["Recently Deleted"] = Album([record])
    else:
        client.lookup.return_value.records = [record]
    assert not removal_evidence(library, {"a"}, set())


def test_cleanup_rejects_empty_master_even_with_zone() -> None:
    """A matching zone cannot substitute for a missing master identifier."""
    library, page, client = _library()
    record = _asset(deleted=0)
    record.fields.get_value("masterRef").recordName = ""
    page.records = [record]
    with pytest.raises(PhotosServiceException, match="Incomplete Photos master"):
        removal_evidence(library, {"a"}, set())
    client.lookup.assert_not_called()


def test_cleanup_ignores_unrelated_deleted_records() -> None:
    """Unrelated deleted revisions are not candidates for lookup."""
    library, page, client = _library()
    page.records = [_asset("other")]
    assert not removal_evidence(library, {"a"}, set())
    client.lookup.assert_not_called()


def test_cleanup_without_candidates_never_reads_cloudkit() -> None:
    """An incomplete active inventory or empty candidate set is not evidence."""
    library, _, client = _library()
    assert not removal_evidence(library, set(), set())
    assert not removal_evidence(library, {"a"}, {""})
    client.iter_changes.assert_not_called()
