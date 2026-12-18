"""Private Reminders lists are queried rather than replayed from changes."""

# pylint: disable=protected-access

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from pyicloud.common.cloudkit.models import (
    CKQueryResponse,
    CKRecord,
    CKZoneChangesResponse,
    CKZoneChangesZone,
    CKZoneID,
    CKZoneListResponse,
)
from pyicloud.exceptions import PyiCloudAPIResponseException
from pyicloud.services.reminders import RemindersService
from pyicloud.services.reminders.exceptions import RemindersApiError


def _list(identifier: str) -> CKRecord:
    return CKRecord.model_validate({
        "recordType": "List",
        "recordName": identifier,
        "fields": {"Name": {"type": "STRING", "value": identifier}},
    })


def _service() -> Any:
    svc = RemindersService("https://example.invalid", MagicMock(), {})
    svc._raw = MagicMock()
    svc._raw.changes.return_value = CKZoneChangesResponse(
        zones=[
            CKZoneChangesZone(
                zoneID=CKZoneID(zoneName="Reminders", zoneType="REGULAR_CUSTOM_ZONE"),
                records=[_list("List/FROM-CHANGES")],
                syncToken="synthetic",
                moreComing=False,
            )
        ]
    )
    svc._shared_raw = MagicMock()
    svc._shared_raw.zones_list.return_value = CKZoneListResponse(zones=[])
    return svc


def test_private_lists_come_from_a_paged_query() -> None:
    """The query returns current lists without replaying the changes feed."""
    svc = _service()
    svc._raw.query.side_effect = [
        CKQueryResponse(records=[_list("List/A")], continuationMarker="next"),
        CKQueryResponse(records=[_list("List/B")]),
    ]

    assert [item.id for item in svc.lists()] == ["List/A", "List/B"]

    first, second = svc._raw.query.call_args_list
    assert first.kwargs["query"].recordType == "Lists"
    assert first.kwargs["zone_id"].zoneName == "Reminders"
    assert second.kwargs["continuation"] == "next"
    svc._raw.changes.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [
        RemindersApiError("Lists query unavailable"),
        PyiCloudAPIResponseException("Bad Request", code=400),
    ],
)
def test_private_list_query_failure_falls_back_to_changes(error: Exception) -> None:
    """A rejected query still finds the lists through the changes feed."""
    svc = _service()
    svc._raw.query.side_effect = error

    assert [item.id for item in svc.lists()] == ["List/FROM-CHANGES"]
    svc._raw.changes.assert_called_once()


def test_private_list_query_auth_failure_propagates() -> None:
    """An auth failure is not hidden behind the changes fallback."""
    svc = _service()
    svc._raw.query.side_effect = PyiCloudAPIResponseException("Unauthorized", code=401)

    with pytest.raises(PyiCloudAPIResponseException, match="Unauthorized"):
        list(svc.lists())
    svc._raw.changes.assert_not_called()
