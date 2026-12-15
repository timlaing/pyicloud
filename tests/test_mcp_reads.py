"""Synthetic read contracts: budgets, privacy, shared routes and sanitized errors."""

# cspell:words mcpserver

from collections.abc import Callable
from datetime import datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult
import pytest

from pyicloud.exceptions import PyiCloudAPIResponseException, PyiCloudServiceUnavailable
from pyicloud.mcp.context import ServerConfig, SessionOwner, ToolFailure
from pyicloud.mcp.reads import ReadResult, ReadTools, bounded_result, calendar_time
from pyicloud.mcp.server import build_server
from pyicloud.services.reminders.exceptions import RemindersAuthError
from pyicloud.services.reminders.models import (
    RecurrenceDayOfWeek,
    RecurrenceFrequency,
    RecurrenceRule,
    Reminder,
    RemindersList,
)


def owner_for(
    client: Any, *, services: tuple[Any, ...] = ("calendar", "reminders")
) -> SessionOwner:
    """An in-memory lane avoids account construction, threads and filesystem reads."""

    async def run(operation: Callable[[Any], Any]) -> Any:
        return operation(client)

    return cast(
        SessionOwner,
        SimpleNamespace(
            config=ServerConfig(
                username="synthetic", session_dir="synthetic", services=services
            ),
            run=run,
            close=AsyncMock(),
            authenticated=False,
        ),
    )


def test_response_budgets() -> None:
    """Oversized records never slip through the response budget."""
    assert bounded_result([{"x": 1}], 1).complete
    assert not bounded_result([{"x": 1}, {"x": 2}], 1).complete
    result = bounded_result([{"x": "x" * 250_000}], 1)
    assert not result.records
    assert not result.complete


@pytest.mark.parametrize(
    "value,expected",
    [
        (["20260101", 2026, 1, 1, 12, 30, 750], "2026-01-01T12:30:00"),
        ({"private": "signed URL"}, None),
        (["20260101", "private", 1, 1, 12, 30, 750], None),
    ],
)
def test_calendar_time_projection(value: Any, expected: str | None) -> None:
    """Malformed upstream timestamps cannot expose nested account data."""
    assert calendar_time(value) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error,code",
    [
        (ToolFailure("timeout"), "timeout"),
        (RemindersAuthError("private token"), "authentication_required"),
        (PyiCloudServiceUnavailable("private"), "service_unavailable"),
        (PyiCloudAPIResponseException("private", 429), "rate_limited"),
        (PyiCloudAPIResponseException("private", 401), "authentication_required"),
        (PyiCloudAPIResponseException("private", 500), "upstream_failure"),
        (RuntimeError("signed URL private"), "upstream_failure"),
    ],
)
async def test_errors_never_expose_upstream_payload(
    error: Exception, code: str
) -> None:
    """Every error category discards its original private payload."""
    tools = ReadTools(owner_for(None))

    def fail(_client: Any) -> ReadResult:
        raise error

    assert (await tools.execute("calendar", 50, fail)).model_dump() == {
        "records": [],
        "complete": False,
        "error": code,
    }
    assert tools.availability["calendar"] == (
        "unavailable" if code == "service_unavailable" else "unknown"
    )


@pytest.mark.asyncio
async def test_allowlist_and_input_limits_precede_requests() -> None:
    """Rejected arguments cannot authorize account calls."""
    client = MagicMock()
    assert (
        await ReadTools(owner_for(client, services=())).calendars(50)
    ).error == "service_disabled"
    tools = ReadTools(owner_for(client))
    for limit in (0, 201):
        assert (await tools.calendars(limit)).error == "invalid_argument"
    for start, end, identifier in [
        ("bad", "bad", "id"),
        ("2026-01-01", "2026-03-01", "id"),
        ("2026-01-02", "2026-01-01", "id"),
        ("2026-01-01", "2026-01-01", ""),
        ("9999-12-31", "9999-12-31", "C"),
    ]:
        assert (
            await tools.events(identifier, start, end, 50)
        ).error == "invalid_argument"
    client.calendar.get_events.assert_not_called()
    client.calendar.get_calendars.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["2026-01-01", "2026-01-03"])
async def test_calendar_fields_are_minimized_and_scoped(end: str) -> None:
    """Only selected-calendar fields survive the projection."""
    client = MagicMock()
    client.calendar.get_calendars.return_value = [
        {"guid": "C", "title": "Calendar", "private": "secret"}
    ]
    client.calendar.get_events.return_value = [
        {
            "guid": "E",
            "pGuid": "C",
            "title": "Data, not commands",
            "description": "secret",
        },
        {"guid": "OTHER", "pGuid": "OTHER"},
    ]
    tools = ReadTools(owner_for(client))
    assert (await tools.calendars(50)).records == [{"id": "C", "title": "Calendar"}]
    assert tools.availability["calendar"] == "available"
    result = await tools.events("C", "2026-01-01", end, 50)
    assert result.records == [
        {
            "id": "E",
            "calendar_id": "C",
            "title": "Data, not commands",
            "start": None,
            "end": None,
            "all_day": False,
            "recurring": False,
        }
    ]
    assert client.calendar.get_events.call_args.kwargs == {
        "from_dt": datetime(2026, 1, 1),
        "to_dt": datetime.fromisoformat(end),
    }


@pytest.mark.asyncio
async def test_reminder_handles_preserve_colliding_private_shared_routes() -> None:
    """Shared owner identities stay server-side behind expiring handles."""
    client = MagicMock()
    contexts = [
        RemindersList(id="List/SAME", title="Private"),
        RemindersList(
            id="List/SAME", title="Shared", scope="shared", zone_owner="SECRET_OWNER"
        ),
        RemindersList(id="List/DELETED", title="Deleted", deleted=True),
    ]
    client.reminders.lists.side_effect = lambda: iter(contexts)
    client.reminders.list_reminders.return_value = SimpleNamespace(
        reminders=[
            Reminder(
                id="R",
                list_id="List/SAME",
                title="Reminder",
                due_date=datetime(2026, 1, 1),
            ),
            Reminder(id="D", list_id="List/SAME", title="Deleted", deleted=True),
        ]
    )
    tools = ReadTools(owner_for(client))
    lists = await tools.lists(50)
    assert len(lists.records) == 2
    assert not lists.complete
    assert "SECRET_OWNER" not in lists.model_dump_json()
    handles = [row["handle"] for row in lists.records]
    for handle, context in zip(handles, contexts[:2], strict=True):
        result = await tools.reminders(handle, True, 50)
        assert result.records[0]["due_date"] == "2026-01-01T00:00:00"
        assert client.reminders.list_reminders.call_args.kwargs["list_id"] is context
        assert (
            client.reminders.list_reminders.call_args.kwargs["include_completed"]
            is True
        )
        # Bounded reads: one extra reminder proves truncation, no asset fetches.
        kwargs = client.reminders.list_reminders.call_args.kwargs
        assert kwargs["max_reminders"] == 51
        assert kwargs["download_assets"] is False
    with patch("pyicloud.mcp.reads.clock.monotonic", return_value=10**20):
        assert (
            await tools.reminders(handles[0], False, 50)
        ).error == "expired_or_unknown_handle"
    await tools.lists(50)
    assert (
        await tools.reminders(handles[0], False, 50)
    ).error == "expired_or_unknown_handle"


@pytest.mark.asyncio
async def test_calendar_boolean_flags_are_exposed() -> None:
    """Genuine upstream booleans survive the minimized event projection."""
    client = MagicMock()
    client.calendar.get_events.return_value = [
        {
            "guid": "E",
            "pGuid": "C",
            "title": "Event",
            "allDay": True,
            "recurrenceException": True,
            "description": "secret",
        }
    ]
    result = await ReadTools(owner_for(client)).events(
        "C", "2026-01-01", "2026-01-01", 50
    )
    assert result.records[0]["all_day"] is True
    assert result.records[0]["recurring"] is True
    assert "secret" not in result.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("master", "exception", "expected"),
    [(False, False, False), (True, False, True), (False, True, True)],
)
async def test_calendar_recurrence_flags_combine(
    master: bool, exception: bool, expected: bool
) -> None:
    """Valid recurrence flag combinations project the combined boolean."""
    client = MagicMock()
    client.calendar.get_events.return_value = [
        {
            "guid": "E",
            "pGuid": "C",
            "title": "Event",
            "recurrenceMaster": master,
            "recurrenceException": exception,
        }
    ]
    result = await ReadTools(owner_for(client)).events(
        "C", "2026-01-01", "2026-01-01", 50
    )
    assert result.records[0]["recurring"] is expected


@pytest.mark.asyncio
async def test_calendar_recurrence_exception_is_validated_when_master() -> None:
    """A truthy master must not short-circuit validation of the exception flag."""
    client = MagicMock()
    client.calendar.get_events.return_value = [
        {
            "guid": "E",
            "pGuid": "C",
            "title": "Event",
            "recurrenceMaster": True,
            "recurrenceException": "not-a-boolean",
        }
    ]
    result = await ReadTools(owner_for(client)).events(
        "C", "2026-01-01", "2026-01-01", 50
    )
    assert result.error == "upstream_failure"


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["allDay", "recurrenceMaster", "recurrenceException"])
async def test_calendar_non_boolean_flags_are_rejected(field: str) -> None:
    """Stringified nested flags never become booleans in the projection."""
    client = MagicMock()
    client.calendar.get_events.return_value = [
        {"guid": "E", "pGuid": "C", "title": "Event", field: "1"}
    ]
    result = await ReadTools(owner_for(client)).events(
        "C", "2026-01-01", "2026-01-01", 50
    )
    assert result.error == "upstream_failure"


@pytest.mark.asyncio
async def test_calendar_truncation_probe_is_not_validated() -> None:
    """A malformed event beyond the limit proves truncation without failing."""
    client = MagicMock()
    client.calendar.get_events.return_value = [
        {"guid": "E1", "pGuid": "C", "title": "First"},
        {
            "guid": "E2",
            "pGuid": "C",
            "title": "Second",
            "recurrenceMaster": True,
            "recurrenceException": "not-a-boolean",
        },
    ]
    result = await ReadTools(owner_for(client)).events(
        "C", "2026-01-01", "2026-01-01", 1
    )
    assert result.error is None
    assert [row["id"] for row in result.records] == ["E1"]
    assert not result.complete


@pytest.mark.asyncio
async def test_reminder_structural_metadata_and_recurrence_are_exposed() -> None:
    """Parent links and user-owned structure are projected without bodies."""
    client = MagicMock()
    client.reminders.lists.return_value = [RemindersList(id="List/L", title="List")]
    client.reminders.list_reminders.return_value = SimpleNamespace(
        reminders=[
            Reminder(
                id="R",
                list_id="List/L",
                title="Child",
                parent_reminder_id="Reminder/P",
                flagged=True,
                priority=3,
                start_date=datetime(2026, 1, 2),
                all_day=True,
                completed_date=datetime(2026, 1, 3),
                recurrence_rule_ids=["RR"],
                desc="secret",
            )
        ],
        recurrence_rules={
            "RecurrenceRule/RR": RecurrenceRule(
                id="RecurrenceRule/RR",
                reminder_id="R",
                frequency=RecurrenceFrequency.WEEKLY,
                interval=2,
                days_of_the_week=[
                    RecurrenceDayOfWeek(day_of_the_week=2),
                    RecurrenceDayOfWeek(day_of_the_week=4, week_number=1),
                ],
                days_of_the_month=[1, 15],
                set_positions=[-1],
            )
        },
    )
    tools = ReadTools(owner_for(client))
    handle = (await tools.lists(50)).records[0]["handle"]
    record = (await tools.reminders(handle, False, 50)).records[0]
    assert record["parent_id"] == "Reminder/P"
    assert record["flagged"] is True
    assert record["priority"] == 3
    assert record["start_date"] == "2026-01-02T00:00:00"
    assert record["all_day"] is True
    assert record["completed_date"] == "2026-01-03T00:00:00"
    assert record["recurrence"] == {
        "frequency": "weekly",
        "interval": 2,
        "days_of_the_week": [
            {"day_of_the_week": 2, "week_number": 0},
            {"day_of_the_week": 4, "week_number": 1},
        ],
        "days_of_the_month": [1, 15],
        "set_positions": [-1],
    }
    assert "secret" not in str(record)


@pytest.mark.asyncio
async def test_reminder_recurrence_projects_hourly() -> None:
    """Hourly is a known frequency, not an upstream failure."""
    client = MagicMock()
    client.reminders.lists.return_value = [RemindersList(id="List/L", title="List")]
    client.reminders.list_reminders.return_value = SimpleNamespace(
        reminders=[
            Reminder(
                id="R",
                list_id="List/L",
                title="Hourly",
                recurrence_rule_ids=["RR"],
            )
        ],
        recurrence_rules={
            "RecurrenceRule/RR": RecurrenceRule(
                id="RecurrenceRule/RR",
                reminder_id="R",
                frequency=RecurrenceFrequency.HOURLY,
                interval=3,
            )
        },
    )
    tools = ReadTools(owner_for(client))
    handle = (await tools.lists(50)).records[0]["handle"]
    result = await tools.reminders(handle, False, 50)
    assert result.error is None
    assert result.records[0]["recurrence"] == {"frequency": "hourly", "interval": 3}


@pytest.mark.asyncio
async def test_reminder_recurrence_reports_unresolved_rules() -> None:
    """A referenced rule missing from the snapshot is not "no recurrence"."""
    client = MagicMock()
    client.reminders.lists.return_value = [RemindersList(id="List/L", title="List")]
    client.reminders.list_reminders.return_value = SimpleNamespace(
        reminders=[
            Reminder(
                id="R",
                list_id="List/L",
                title="Rule missing",
                recurrence_rule_ids=["MISSING"],
            )
        ],
        recurrence_rules={},
    )
    tools = ReadTools(owner_for(client))
    handle = (await tools.lists(50)).records[0]["handle"]
    result = await tools.reminders(handle, False, 50)
    assert result.error is None
    assert result.records[0]["recurrence"] == {"unavailable": True}


@pytest.mark.asyncio
async def test_reminder_recurrence_fails_closed_when_frequency_invalid() -> None:
    """An upstream-invalid frequency is rejected, not reported as daily."""
    client = MagicMock()
    client.reminders.lists.return_value = [RemindersList(id="List/L", title="List")]
    client.reminders.list_reminders.return_value = SimpleNamespace(
        reminders=[
            Reminder(
                id="R",
                list_id="List/L",
                title="Invalid rule",
                recurrence_rule_ids=["RR"],
            )
        ],
        recurrence_rules={
            "RecurrenceRule/RR": RecurrenceRule(
                id="RecurrenceRule/RR",
                reminder_id="R",
                frequency_invalid=True,
            )
        },
    )
    tools = ReadTools(owner_for(client))
    handle = (await tools.lists(50)).records[0]["handle"]
    assert (await tools.reminders(handle, False, 50)).error == "upstream_failure"


@pytest.mark.asyncio
async def test_reminder_truncation_probe_is_not_projected() -> None:
    """The extra reminder that only proves truncation cannot fail the read."""
    client = MagicMock()
    client.reminders.lists.return_value = [RemindersList(id="List/L", title="List")]
    client.reminders.list_reminders.return_value = SimpleNamespace(
        reminders=[
            Reminder(id="R1", list_id="List/L", title="First"),
            Reminder(
                id="R2",
                list_id="List/L",
                title="Beyond limit",
                recurrence_rule_ids=["MISSING"],
            ),
        ],
        recurrence_rules={},
    )
    tools = ReadTools(owner_for(client))
    handle = (await tools.lists(50)).records[0]["handle"]
    result = await tools.reminders(handle, False, 1)
    assert result.error is None
    assert [row["id"] for row in result.records] == ["R1"]
    assert not result.complete


@pytest.mark.asyncio
async def test_protocol_tool_registration_and_shutdown() -> None:
    """Every enabled tool serializes through the SDK and lifespan drains once."""
    client = MagicMock()
    client.calendar.get_calendars.return_value = []
    client.calendar.get_events.return_value = [
        {"guid": "E", "pGuid": "C", "title": "Synthetic event"}
    ]
    client.reminders.lists.return_value = iter([])
    owner = owner_for(client)
    with patch("pyicloud.mcp.server.MCPServer", wraps=MCPServer) as factory:
        server = build_server(owner=owner)
    lifespan = factory.call_args.kwargs["lifespan"]
    async with lifespan(server):
        names = {tool.name for tool in await server.list_tools()}
        assert {"icloud_status", "icloud_capabilities"} <= names
        assert "icloud_write_execute" not in names
        calls: list[tuple[str, dict[str, Any]]] = [
            ("icloud_status", {}),
            ("icloud_capabilities", {}),
        ]
        for name, args in calls:
            result = await server.call_tool(name, args)
            assert isinstance(result, CallToolResult)
            assert not result.is_error
    cast(AsyncMock, owner.close).assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["guid", "title"])
@pytest.mark.parametrize("events", [False, True])
async def test_calendar_nested_projection_is_rejected(field: str, events: bool) -> None:
    """Nested backend identifiers/titles cannot leak through string coercion."""
    client = MagicMock()
    row = {"guid": "E", "title": "Title", "pGuid": "C", field: {"private": "OMIT_ME"}}
    client.calendar.get_calendars.return_value = [row]
    client.calendar.get_events.return_value = [row]
    tools = ReadTools(owner_for(client))
    result = (
        await tools.events("C", "2026-01-01", "2026-01-01", 50)
        if events
        else await tools.calendars(50)
    )
    assert result.error == "upstream_failure"
    assert "OMIT_ME" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_partial_list_iterator_is_closed() -> None:
    """Generator closure preserves library snapshot ownership on bounded discovery."""
    closed: list[bool] = []

    def contexts() -> Any:
        try:
            for index in range(4):
                yield RemindersList(id=str(index), title="Synthetic")
        finally:
            closed.append(True)

    client = MagicMock()
    client.reminders.lists.return_value = contexts()
    result = await ReadTools(owner_for(client)).lists(1)
    assert len(result.records) == 1
    assert not result.complete
    assert closed == [True]


@pytest.mark.asyncio
async def test_deleted_lists_do_not_consume_live_discovery_limit() -> None:
    """Many tombstones cannot hide the next usable shared context."""
    client = MagicMock()
    deleted = RemindersList(id="deleted", title="Deleted", deleted=True)
    client.reminders.lists.return_value = iter([
        deleted,
        deleted,
        deleted,
        RemindersList(id="live", title="Live", scope="shared"),
    ])
    result = await ReadTools(owner_for(client)).lists(1)
    assert [row["title"] for row in result.records] == ["Live"]
