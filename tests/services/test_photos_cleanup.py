"""Offline cross-checks for private and shared Photos cleanup."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from pyicloud.common.cloudkit import CKRecord, CKTombstoneRecord, CKZoneID
from pyicloud.services.photos._cleanup import removal_evidence
from pyicloud.services.photos.exceptions import PhotosServiceException


def _asset(
    name: str = "a", master: str = "m", deleted: int = 1, hidden: int = 0
) -> CKRecord:
    fields: dict[str, Any] = {
        "isDeleted": {"type": "INT64", "value": deleted},
        "isHidden": {"type": "INT64", "value": hidden},
    }
    if master:
        fields["masterRef"] = {"type": "REFERENCE", "value": {"recordName": master}}
    return CKRecord.model_validate({
        "recordName": name,
        "recordType": "CPLAsset",
        "recordChangeTag": "rev",
        "fields": fields,
    })


class Album(list[Any]):
    """Expose raw records through the same interface as smart albums."""

    @property
    def photos(self) -> list[Any]:
        """Expose a separate listing for count checks."""
        return [SimpleNamespace(id=r.recordName, asset_record=r) for r in self]


def _library(scope: str = "private") -> tuple[Any, Any, Any]:
    client = Mock()
    page = SimpleNamespace(
        zoneID=CKZoneID(zoneName="zone"),
        syncToken="1",
        moreComing=False,
        records=[_asset()],
    )
    client.iter_changes.return_value = [page]
    client.lookup.return_value.records = [_asset()]
    library = SimpleNamespace(
        scope=scope,
        _client=client,
        zone_id={"zoneName": "zone"},
        albums={"Hidden": Album(), "Recently Deleted": Album([_asset()])},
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
        _asset("other", deleted=0, hidden=1),
        _asset(),
        CKTombstoneRecord(recordName="a", deleted=True),
    ]:
        last.records = [record]
        assert not removal_evidence(library, {"a"}, set())
    for invalid in [None, _asset("b", "", 0), _asset("a", "", 0)]:
        last.records = [invalid]
        with pytest.raises(PhotosServiceException):
            removal_evidence(library, {"a"}, set())
