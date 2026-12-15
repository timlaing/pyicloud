"""Shared CLI resolution never silently uses the private database after a miss."""

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from pyicloud import PyiCloudService
from pyicloud.cli.commands.reminders import (
    _empty_list_reminders_result,
    _list_reminder_rows,
    _reminders_read_call,
    _reminders_read_iter_call,
    _resolve_reminder,
)
from pyicloud.cli.context import CLIAbort
from pyicloud.services.reminders.exceptions import (
    RemindersApiError,
    RemindersAuthError,
    RemindersZoneNotFoundError,
)
from pyicloud.services.reminders.models import Reminder, RemindersList


def api_for(reminders: MagicMock) -> PyiCloudService:
    """Only synthetic service objects are used, with no auth/network construction."""
    return cast(
        PyiCloudService, SimpleNamespace(reminders=reminders, account_name="Synthetic")
    )


def test_private_cli_lookup_does_not_enumerate_unrelated_lists() -> None:
    """A successful private lookup retains its original single-request behavior."""
    reminders = MagicMock()
    reminder = Reminder(
        id="Reminder/R", list_id="List/L", title="Synthetic", scope="private"
    )
    reminders.get.return_value = reminder
    assert _resolve_reminder(api_for(reminders), reminder.id) is reminder
    reminders.get.assert_called_once_with(reminder.id)
    reminders.lists.assert_not_called()


def shared_lookup(identifier: str, **kwargs: Any) -> Reminder:
    """Only an explicit shared context can return the synthetic shared record."""
    context = kwargs.get("list_context")
    if context is None:
        raise LookupError("Reminder not found")
    return Reminder(
        id=identifier,
        list_id=context.id,
        title="Synthetic",
        scope=context.scope,
        zone_name=context.zone_name,
        zone_owner=context.zone_owner,
    )


def test_shared_cli_lookup_passes_discovered_context() -> None:
    """A private miss is followed by a lookup in the explicit discovered share."""
    reminders = MagicMock()
    context = RemindersList(
        id="List/L",
        title="Shared",
        scope="shared",
        zone_name="Shared",
        zone_owner="OWNER",
    )
    reminders.lists.return_value = [context]
    reminders.get.side_effect = shared_lookup
    reminder = _resolve_reminder(api_for(reminders), "Reminder/R")
    assert (reminder.scope, reminder.zone_name, reminder.zone_owner) == (
        "shared",
        "Shared",
        "OWNER",
    )
    assert reminders.get.call_args.kwargs == {"list_context": context}


def test_shared_cli_lookup_rejects_ambiguous_shared_ids() -> None:
    """Several shared records with one ID cannot be chosen silently for mutation."""
    reminders = MagicMock()
    reminders.lists.return_value = [
        RemindersList(id="List/L", title="Shared", scope="shared", zone_owner=owner)
        for owner in ["A", "B"]
    ]
    reminders.get.side_effect = shared_lookup
    api = api_for(reminders)
    with pytest.raises(CLIAbort, match="Ambiguous shared"):
        _resolve_reminder(api, "Reminder/R")


def test_shared_cli_lookup_propagates_auth_failure() -> None:
    """Authentication failures during discovery remain explicit CLI errors."""
    reminders = MagicMock()
    reminders.get.side_effect = LookupError("Missing")
    reminders.lists.side_effect = RemindersAuthError("Authentication")
    api = api_for(reminders)
    with pytest.raises(CLIAbort, match="Authentication"):
        _resolve_reminder(api, "Reminder/R")


def test_shared_lookup_deduplicates_lists_in_one_zone() -> None:
    """Several lists in one zone must not make one record appear ambiguous."""
    reminders = MagicMock()
    reminders.lists.return_value = [
        RemindersList(id=identifier, title="Shared", scope="shared", zone_owner="A")
        for identifier in ["List/A", "List/B"]
    ]
    reminders.get.side_effect = shared_lookup
    assert _resolve_reminder(api_for(reminders), "Reminder/R").id == "Reminder/R"


@pytest.mark.parametrize("authentication", [False, True])
def test_shared_lookup_zone_errors(authentication: bool) -> None:
    """API errors stay zone-local, but authentication must not be hidden."""
    reminders = MagicMock()
    reminders.lists.return_value = [
        RemindersList(id="List/L", title="Shared", scope="shared", zone_owner=owner)
        for owner in ["BAD", "GOOD"]
    ]
    result = Reminder(id="Reminder/R", list_id="List/L", title="Shared", scope="shared")
    error = (
        RemindersAuthError("Authentication")
        if authentication
        else RemindersApiError("Unavailable")
    )
    reminders.get.side_effect = [LookupError("Missing"), error, result]
    api = api_for(reminders)
    if authentication:
        with pytest.raises(CLIAbort, match="Authentication"):
            _resolve_reminder(api, result.id)
        assert reminders.get.call_count == 2
    else:
        assert _resolve_reminder(api_for(reminders), result.id) is result
        assert reminders.get.call_count == 3


def test_global_listing_preserves_private_and_shared_list_contexts() -> None:
    """Colliding list IDs must retain route models for both scopes."""
    reminders = MagicMock()
    contexts = [
        RemindersList(id="List/L", title="Private"),
        RemindersList(id="List/L", title="Shared", scope="shared", zone_owner="A"),
    ]
    reminders.lists.return_value = contexts
    reminders.list_reminders.return_value = SimpleNamespace(reminders=[])
    assert (
        _list_reminder_rows(api_for(reminders), include_completed=True, limit=10) == []
    )
    assert [
        call.kwargs["list_id"] for call in reminders.list_reminders.call_args_list
    ] == contexts


def test_read_commands_return_empty_when_reminders_zone_not_found() -> None:
    """Missing CloudKit Reminders zone returns empty defaults instead of aborting."""
    reminders = MagicMock()
    err = RemindersZoneNotFoundError("Zone does not exist", zone_name="Reminders")
    reminders.lists.side_effect = err
    reminders.list_reminders.side_effect = err
    reminders.iter_changes.side_effect = err
    reminders.sync_cursor.side_effect = err
    api = api_for(reminders)

    assert _list_reminder_rows(api, include_completed=False, limit=10) == []
    by_list = _list_reminder_rows(
        api,
        list_id="List/L",
        include_completed=False,
        limit=10,
    )
    assert by_list == []
    lists_res: list[RemindersList] = _reminders_read_call(
        api,
        lambda: list(reminders.lists()),
        default=[],
    )
    assert lists_res == []
    changes_res: list[object] = _reminders_read_call(
        api,
        lambda: list(reminders.iter_changes()),
        default=[],
    )
    assert changes_res == []
    snapshot_res = _reminders_read_call(
        api,
        lambda: reminders.list_reminders(list_id="List/L"),
        default=_empty_list_reminders_result(),
    )
    assert snapshot_res == _empty_list_reminders_result()
    assert _reminders_read_call(api, reminders.sync_cursor, default="") == ""


def test_missing_shared_zone_is_not_treated_as_empty_account() -> None:
    """A revoked shared zone stays an error instead of an empty result."""
    reminders = MagicMock()
    err = RemindersZoneNotFoundError(
        "Zone does not exist",
        payload={
            "serverErrorCode": "ZONE_NOT_FOUND",
            "zoneID": {"zoneName": "Reminders", "ownerRecordName": "_owner"},
        },
        zone_name="Reminders",
    )
    reminders.list_reminders.side_effect = err
    api = api_for(reminders)

    with pytest.raises(CLIAbort, match="Zone does not exist"):
        _list_reminder_rows(
            api,
            list_id="List/L",
            include_completed=False,
            limit=10,
        )


def test_zone_not_found_after_progress_is_not_discarded() -> None:
    """A missing zone after yielded changes preserves the error, not ``[]``."""
    reminders = MagicMock()
    err = RemindersZoneNotFoundError("Zone does not exist", zone_name="Reminders")

    def changes_then_missing() -> Any:
        yield MagicMock()
        raise err

    reminders.iter_changes.side_effect = changes_then_missing
    api = api_for(reminders)

    with pytest.raises(CLIAbort, match="Zone does not exist"):
        _reminders_read_iter_call(api, reminders.iter_changes, default=[])
