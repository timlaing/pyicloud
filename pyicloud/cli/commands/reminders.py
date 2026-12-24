"""Reminders commands."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import Enum
from functools import partial
from typing import Any, TypeVar, cast

from pydantic import ValidationError
import typer

from pyicloud.base import PyiCloudService
from pyicloud.cli.command_options import (
    CommandOptions,
    with_command_options,
    with_option_bundle,
)
from pyicloud.cli.context import (
    CLIAbort,
    CLIState,
    get_state,
    parse_datetime,
    service_call,
)
from pyicloud.cli.normalize import normalize_sync_cursor
from pyicloud.cli.options import (
    DEFAULT_LOG_LEVEL,
    DEFAULT_OUTPUT_FORMAT,
    HttpProxyOption,
    HttpsProxyOption,
    LogLevelOption,
    NoVerifySslOption,
    OutputFormatOption,
    SessionDirOption,
    UsernameOption,
    store_command_options,
)
from pyicloud.cli.output import console_kv_table, console_table, format_color_value
from pyicloud.services.reminders.exceptions import (
    RemindersApiError,
    RemindersAuthError,
    RemindersZoneNotFoundError,
)
from pyicloud.services.reminders.models import (
    AlarmWithTrigger,
    EarlyReminder,
    EarlyReminderUnit,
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
)
from pyicloud.services.reminders.service import Attachment

app = typer.Typer(help="Inspect and mutate Reminders.")
alarm_app = typer.Typer(help="Work with reminder alarms.")
attachment_app = typer.Typer(help="Work with reminder attachments.")
hashtag_app = typer.Typer(help="Work with reminder hashtags.")
recurrence_app = typer.Typer(help="Work with reminder recurrence rules.")

REMINDERS = "Reminders"
TRelated = TypeVar("TRelated")  # pylint: disable=invalid-name

_REMINDER_ID_HELP = "Reminder id."
_COMPLETED_OPTION_PARAM = "--completed/--not-completed"


class ProximityChoice(str, Enum):
    """CLI-facing proximity choice."""

    ARRIVING = "arriving"
    LEAVING = "leaving"


class RecurrenceFrequencyChoice(str, Enum):
    """CLI-facing recurrence frequency."""

    DAILY = "daily"
    WEEKLY = "weekly"
    MONTHLY = "monthly"
    YEARLY = "yearly"


class EarlyReminderUnitChoice(str, Enum):
    """CLI-facing early reminder unit."""

    HOURS = "hours"
    DAYS = "days"


PROXIMITY_MAP = {
    ProximityChoice.ARRIVING: Proximity.ARRIVING,
    ProximityChoice.LEAVING: Proximity.LEAVING,
}
RECURRENCE_FREQUENCY_MAP = {
    RecurrenceFrequencyChoice.DAILY: RecurrenceFrequency.DAILY,
    RecurrenceFrequencyChoice.WEEKLY: RecurrenceFrequency.WEEKLY,
    RecurrenceFrequencyChoice.MONTHLY: RecurrenceFrequency.MONTHLY,
    RecurrenceFrequencyChoice.YEARLY: RecurrenceFrequency.YEARLY,
}
EARLY_REMINDER_UNIT_MAP = {
    EarlyReminderUnitChoice.HOURS: EarlyReminderUnit.HOURS,
    EarlyReminderUnitChoice.DAYS: EarlyReminderUnit.DAYS,
}


def _group_root(ctx: typer.Context) -> None:
    """Show subgroup help when invoked without a subcommand."""

    if ctx.invoked_subcommand is None:
        typer.echo(ctx.get_help())
        raise typer.Exit()


app.add_typer(
    alarm_app, name="alarm", invoke_without_command=True, callback=_group_root
)
app.add_typer(
    hashtag_app, name="hashtag", invoke_without_command=True, callback=_group_root
)
app.add_typer(
    attachment_app,
    name="attachment",
    invoke_without_command=True,
    callback=_group_root,
)
app.add_typer(
    recurrence_app,
    name="recurrence",
    invoke_without_command=True,
    callback=_group_root,
)


def _normalize_prefixed_id(value: str, prefix: str) -> str:
    """Return an identifier with the expected record prefix."""

    normalized = str(value).strip()
    if not normalized:
        return normalized
    token = f"{prefix}/"
    if normalized.startswith(token):
        return normalized
    return f"{token}{normalized}"


def _id_matches(record_id: str, query: str) -> bool:
    """Return whether a record id matches a full or shorthand query."""

    normalized = str(query).strip()
    if not normalized:
        return False
    if record_id == normalized:
        return True
    return "/" in record_id and record_id.split("/", 1)[1] == normalized


def _reminders_service(api: PyiCloudService) -> Any:
    """Return the Reminders service with reauthentication handling."""

    return service_call(REMINDERS, lambda: api.reminders, account_name=api.account_name)


def _reminders_call(api: PyiCloudService, fn: Callable[[], Any]) -> Any:
    """Wrap reminder calls with reminder-specific user-facing errors."""

    try:
        return service_call(REMINDERS, fn, account_name=api.account_name)
    except (
        LookupError,
        ValueError,
        RemindersApiError,
        RemindersAuthError,
    ) as err:
        raise CLIAbort(str(err)) from err


def _empty_list_reminders_result() -> ListRemindersResult:
    """Return an empty compound snapshot for accounts without a Reminders zone."""

    return ListRemindersResult(
        reminders=[],
        alarms={},
        triggers={},
        attachments={},
        hashtags={},
        recurrence_rules={},
    )


def _is_uninitialised_private_zone(err: RemindersZoneNotFoundError) -> bool:
    """Whether a missing-zone error is the account's own uncreated zone.

    Shared zones carry another owner's record name in the error payload;
    losing one (e.g. a revoked share) is a real failure for the requested
    list, not an empty account.
    """

    payload = err.payload
    if isinstance(payload, dict):
        zone_id = payload.get("zoneID")
        if isinstance(zone_id, dict) and zone_id.get("ownerRecordName"):
            return False
    return err.zone_name in (None, "Reminders")


def _reminders_read_call(
    api: PyiCloudService,
    fn: Callable[[], TRelated],
    *,
    default: TRelated,
    has_progress: Callable[[], bool] | None = None,
) -> TRelated:
    """Wrap read-only reminder calls, returning ``default`` if the zone is missing.

    The empty fallback applies only to the account's own uninitialised
    private zone, and only when the read has not already produced results:
    a failure after progress is reported instead of discarding them.
    """

    try:
        return cast(
            TRelated,
            service_call(REMINDERS, fn, account_name=api.account_name),
        )
    except RemindersZoneNotFoundError as err:
        if (has_progress is not None and has_progress()) or not (
            _is_uninitialised_private_zone(err)
        ):
            raise CLIAbort(str(err)) from err
        return default
    except (
        LookupError,
        ValidationError,
        RemindersApiError,
        RemindersAuthError,
    ) as err:
        raise CLIAbort(str(err)) from err


def _reminders_read_iter_call(
    api: PyiCloudService,
    fn: Callable[[], Iterable[TRelated]],
    *,
    default: list[TRelated],
) -> list[TRelated]:
    """Materialise an iterable read, preserving failures after progress."""

    collected: list[TRelated] = []

    def collect() -> list[TRelated]:
        collected.clear()
        for item in fn():
            collected.append(item)
        return collected

    return _reminders_read_call(
        api,
        collect,
        default=default,
        has_progress=lambda: bool(collected),
    )


def _shared_reminder_matches(reminders: Any, reminder_id: str) -> list[Reminder]:
    """Probe explicit shared contexts, retaining all matching zone identities."""
    matches: dict[tuple[str, str, str | None, str], Reminder] = {}
    for context in reminders.lists():
        if getattr(context, "scope", "private") != "shared":
            continue
        try:
            reminder = reminders.get(reminder_id, list_context=context)
        except (LookupError, RemindersApiError):
            continue
        identity = (
            reminder.scope,
            reminder.zone_name,
            reminder.zone_owner,
            reminder.id,
        )
        matches[identity] = reminder
    return list(matches.values())


def _resolve_reminder(api: PyiCloudService, reminder_id: str) -> Reminder:
    """Return one reminder by id."""

    reminders = _reminders_service(api)

    def resolve() -> Reminder:
        """Preserve private lookups; only a missing record probes shared contexts."""
        try:
            return cast(Reminder, reminders.get(reminder_id))
        except LookupError as private_error:
            matches = _shared_reminder_matches(reminders, reminder_id)
            if len(matches) > 1:
                raise CLIAbort(
                    "Ambiguous shared reminder ID; "
                    "use a list context through the library"
                ) from private_error
            if not matches:
                raise private_error
            return matches[0]

    return cast(Reminder, _reminders_call(api, resolve))


def _list_reminder_rows(
    api: PyiCloudService,
    *,
    list_id: str | None = None,
    include_completed: bool,
    limit: int,
) -> list[Reminder]:
    """Return reminder rows using compound snapshots to preserve
    completion filtering."""

    reminders = _reminders_service(api)
    results_limit = max(limit, 200)
    if list_id:
        snapshot: ListRemindersResult = _reminders_read_call(
            api,
            lambda: reminders.list_reminders(
                list_id=_normalize_prefixed_id(list_id, "List"),
                include_completed=include_completed,
                results_limit=results_limit,
            ),
            default=_empty_list_reminders_result(),
        )
        return snapshot.reminders[:limit]

    rows: list[Reminder] = []
    seen_ids: set[tuple[str, str, str | None, str]] = set()
    reminder_lists: list[RemindersList] = _reminders_read_iter_call(
        api,
        reminders.lists,
        default=[],
    )
    for reminder_list in reminder_lists:
        snapshot = _reminders_call(
            api,
            partial(
                reminders.list_reminders,
                list_id=reminder_list,
                include_completed=include_completed,
                results_limit=results_limit,
            ),
        )
        for reminder in snapshot.reminders:
            identity = (
                reminder.scope,
                reminder.zone_name,
                reminder.zone_owner,
                reminder.id,
            )
            if identity in seen_ids:
                continue
            seen_ids.add(identity)
            rows.append(reminder)
            if len(rows) >= limit:
                return rows
    return rows


def _resolve_related_record(
    api: PyiCloudService,
    reminder_id: str,
    query: str,
    *,
    label: str,
    fetch_rows: Callable[[Reminder], list[TRelated]],
) -> tuple[Reminder, TRelated]:
    """Return one reminder child record matched by full or shorthand id."""

    reminder = _resolve_reminder(api, reminder_id)
    rows = _reminders_call(api, lambda: fetch_rows(reminder))
    for row in rows:
        row_id = getattr(row, "id", "")
        if _id_matches(row_id, query):
            return reminder, row
    raise CLIAbort(f"No {label} matched '{query}' for reminder {reminder.id}.")


def _attachment_kind(attachment: Attachment) -> str:
    """Return a compact attachment type label."""

    if isinstance(attachment, URLAttachment):
        return "url"
    if isinstance(attachment, ImageAttachment):
        return "image"
    return type(attachment).__name__.lower()


def _proximity_label(proximity: Proximity | None) -> str | None:
    """Return a human-readable proximity label."""

    if proximity is None:
        return None
    return proximity.name.lower()


def _frequency_label(frequency: RecurrenceFrequency | None) -> str | None:
    """Return a human-readable recurrence frequency label."""

    if frequency is None:
        return None
    return frequency.name.lower()


_DAY_NAMES = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")

_RECURRENCE_SELECTOR_LABELS = (
    ("month days", "days_of_the_month"),
    ("months", "months_of_the_year"),
    ("weeks", "weeks_of_the_year"),
    ("year days", "days_of_the_year"),
    ("positions", "set_positions"),
)


def _recurrence_selectors_label(rule: RecurrenceRule) -> str:
    """Summarize the selector fields of one recurrence rule."""

    parts: list[str] = []
    if rule.days_of_the_week:
        parts.append(
            "days: "
            + ",".join(
                _DAY_NAMES[day.day_of_the_week - 1]
                + (f"+{day.week_number}" if day.week_number else "")
                for day in rule.days_of_the_week
            )
        )
    for label, attr_name in _RECURRENCE_SELECTOR_LABELS:
        values = getattr(rule, attr_name)
        if values:
            parts.append(f"{label}: {','.join(str(value) for value in values)}")
    return "; ".join(parts) or "-"


def _parse_int_csv(raw: str | None) -> list[int] | None:
    """Parse a comma-separated integer option, preserving an explicit empty list."""

    if raw is None:
        return None
    try:
        return [int(part) for part in raw.split(",") if part.strip()]
    except ValueError as exc:
        raise CLIAbort(f"Invalid integer list: {raw!r}") from exc


def _parse_days_of_week(raw: str | None) -> list[RecurrenceDayOfWeek] | None:
    """Parse ``day[:week],...`` into day-of-week entries."""

    if raw is None:
        return None
    days: list[RecurrenceDayOfWeek] = []
    for token in raw.split(","):
        token = token.strip()
        if not token:
            continue
        day_text, _, week_text = token.partition(":")
        try:
            days.append(
                RecurrenceDayOfWeek(
                    day_of_the_week=int(day_text),
                    week_number=int(week_text) if week_text else 0,
                )
            )
        except ValueError as exc:
            raise CLIAbort(f"Invalid day-of-week entry: {token!r}") from exc
    return days


_EARLY_REMINDER_UNITS = {
    "h": EarlyReminderUnit.HOURS,
    "hr": EarlyReminderUnit.HOURS,
    "hrs": EarlyReminderUnit.HOURS,
    "hour": EarlyReminderUnit.HOURS,
    "hours": EarlyReminderUnit.HOURS,
    "d": EarlyReminderUnit.DAYS,
    "day": EarlyReminderUnit.DAYS,
    "days": EarlyReminderUnit.DAYS,
}


def _parse_early_reminder(spec: str) -> EarlyReminder:
    """Parse an early reminder spec like ``"3 hours"`` or ``"1d"``.

    The count is positive in the spec and stored negative (before the due
    date), which is the wire shape.
    """
    parts = spec.strip().split()
    if len(parts) == 1 and parts[0][-1:].lower() in _EARLY_REMINDER_UNITS:
        count_text, unit_text = parts[0][:-1], parts[0][-1:]
    elif len(parts) == 2:
        count_text, unit_text = parts
    else:
        raise typer.BadParameter(
            f"Invalid early reminder {spec!r}; expected e.g. '3 hours' or '1d'."
        )
    try:
        count = int(count_text)
    except ValueError as exc:
        raise typer.BadParameter(f"Invalid early reminder count in {spec!r}.") from exc
    if count <= 0:
        raise typer.BadParameter(f"Early reminder count must be positive, got {count}.")
    unit = _EARLY_REMINDER_UNITS.get(unit_text.lower())
    if unit is None:
        raise typer.BadParameter(
            f"Invalid early reminder unit in {spec!r}; use hours or days."
        )
    return EarlyReminder(count=-count, unit=unit)


def _early_reminders_label(reminders: tuple[EarlyReminder, ...]) -> str | None:
    """Return a human-readable early reminders label."""

    if not reminders:
        return None
    return ", ".join(f"{-alert.count} {alert.unit.name.lower()}" for alert in reminders)


def _urgent_label(urgent: object) -> str | None:
    """Return a human-readable Urgent state label."""

    enabled = getattr(urgent, "enabled", False)
    return "on" if enabled else "off"


def _sync_cursor_payload(state: CLIState, cursor: str) -> None:
    """Render a sync cursor in JSON or text mode."""

    if state.json_output:
        state.write_json(normalize_sync_cursor(cursor))
        return
    state.console.print(cursor)


@app.command("lists")
def reminders_lists(
    ctx: typer.Context,
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """List reminder lists."""

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    reminders = _reminders_service(api)
    payload: list[RemindersList] = _reminders_read_iter_call(
        api,
        reminders.lists,
        default=[],
    )
    if state.json_output:
        state.write_json(payload)
        return
    state.console.print(
        console_table(
            "Reminder Lists",
            ["ID", "Title", "Color", "Count"],
            [
                (
                    row.id,
                    row.title,
                    format_color_value(row.color),
                    row.count,
                )
                for row in payload
            ],
        )
    )


@app.command("list")
def reminders_list(
    ctx: typer.Context,
    list_id: str | None = typer.Option(None, "--list-id", help="Reminder list id."),
    include_completed: bool = typer.Option(
        False,
        "--include-completed",
        help="Include completed reminders.",
    ),
    limit: int = typer.Option(50, "--limit", min=1, help="Maximum reminders to show."),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """List reminders."""

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    payload = _list_reminder_rows(
        api,
        list_id=list_id,
        include_completed=include_completed,
        limit=limit,
    )
    if state.json_output:
        state.write_json(payload)
        return
    state.console.print(
        console_table(
            "Reminders",
            ["ID", "Title", "Completed", "Due", "Priority"],
            [
                (
                    reminder.id,
                    reminder.title,
                    reminder.completed,
                    reminder.due_date,
                    reminder.priority,
                )
                for reminder in payload
            ],
        )
    )


@app.command("get")
def reminders_get(
    ctx: typer.Context,
    reminder_id: str = typer.Argument(..., help=_REMINDER_ID_HELP),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Get one reminder."""

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    reminder = _resolve_reminder(api, reminder_id)
    if state.json_output:
        state.write_json(reminder)
        return
    state.console.print(
        console_kv_table(
            f"Reminder: {reminder.title}",
            [
                ("ID", reminder.id),
                ("List ID", reminder.list_id),
                ("Description", reminder.desc),
                ("Completed", reminder.completed),
                ("Due Date", reminder.due_date),
                ("Priority", reminder.priority),
                ("Flagged", reminder.flagged),
                ("All Day", reminder.all_day),
                ("Time Zone", reminder.time_zone),
                ("Parent Reminder", reminder.parent_reminder_id),
                ("Early Reminders", _early_reminders_label(reminder.early_reminders)),
                ("Urgent", _urgent_label(reminder.urgent)),
            ],
        )
    )


@app.command("create")
def reminders_create(
    ctx: typer.Context,  # noqa: S107
    list_id: str = typer.Option(..., "--list-id", help="Target list id."),
    title: str = typer.Option(..., "--title", help="Reminder title."),
    desc: str = typer.Option("", "--desc", help="Reminder description."),
    completed: bool = typer.Option(
        False,
        _COMPLETED_OPTION_PARAM,
        help="Create the reminder as completed or incomplete.",
    ),
    due_date: str | None = typer.Option(None, "--due-date", help="Due datetime."),
    priority: int = typer.Option(0, "--priority", help="Apple priority number."),
    flagged: bool = typer.Option(
        False,
        "--flagged/--not-flagged",
        help="Create the reminder flagged or unflagged.",
    ),
    all_day: bool = typer.Option(
        False,
        "--all-day/--not-all-day",
        help="Create the reminder as all-day or timed.",
    ),
    time_zone: str | None = typer.Option(None, "--time-zone", help="IANA time zone."),
    parent_reminder_id: str | None = typer.Option(
        None,
        "--parent-reminder-id",
        help="Parent reminder id for a subtask.",
    ),
    alarm: bool = typer.Option(
        False,
        "--alarm",
        help="Alert at the due date on Apple devices. Needs a timed due date.",
    ),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Create a reminder."""

    if alarm and (due_date is None or all_day):
        raise typer.BadParameter("--alarm needs a timed --due-date.")

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    reminders = _reminders_service(api)
    reminder = _reminders_call(
        api,
        lambda: reminders.create(
            list_id=_normalize_prefixed_id(list_id, "List"),
            title=title,
            desc=desc,
            completed=completed,
            due_date=parse_datetime(due_date),
            priority=priority,
            flagged=flagged,
            all_day=all_day,
            time_zone=time_zone,
            parent_reminder_id=parent_reminder_id,
            alarm=alarm,
        ),
    )
    if state.json_output:
        state.write_json(reminder)
        return
    state.console.print(reminder.id)


@app.command("update")
def reminders_update(  # noqa: S3776
    ctx: typer.Context,  # noqa: S107
    reminder_id: str = typer.Argument(..., help=_REMINDER_ID_HELP),
    title: str | None = typer.Option(None, "--title", help="Reminder title."),
    desc: str | None = typer.Option(None, "--desc", help="Reminder description."),
    completed: bool | None = typer.Option(
        None,
        _COMPLETED_OPTION_PARAM,
        help="Mark the reminder completed or incomplete.",
    ),
    due_date: str | None = typer.Option(None, "--due-date", help="Due datetime."),
    clear_due_date: bool = typer.Option(
        False,
        "--clear-due-date",
        help="Clear the due date.",
    ),
    priority: int | None = typer.Option(None, "--priority", help="Apple priority."),
    flagged: bool | None = typer.Option(
        None,
        "--flagged/--not-flagged",
        help="Flag or unflag the reminder.",
    ),
    all_day: bool | None = typer.Option(
        None,
        "--all-day/--not-all-day",
        help="Mark as all-day or timed.",
    ),
    time_zone: str | None = typer.Option(None, "--time-zone", help="IANA time zone."),
    clear_time_zone: bool = typer.Option(
        False,
        "--clear-time-zone",
        help="Clear the time zone.",
    ),
    parent_reminder_id: str | None = typer.Option(
        None,
        "--parent-reminder-id",
        help="Set the parent reminder id.",
    ),
    clear_parent_reminder: bool = typer.Option(
        False,
        "--clear-parent-reminder",
        help="Clear the parent reminder id.",
    ),
    early_reminder: list[str] | None = typer.Option(
        None,
        "--early-reminder",
        help=(
            "Early reminder before the due date, e.g. '3 hours' or '1d'. "
            "Repeat for several; replaces any existing early reminders."
        ),
    ),
    clear_early_reminders: bool = typer.Option(
        False,
        "--clear-early-reminders",
        help="Remove every early reminder.",
    ),
    urgent: bool | None = typer.Option(
        None,
        "--urgent/--not-urgent",
        help="Turn Urgent presentation alarms (iOS 26.2+) on or off.",
    ),
    urgent_person_id: str | None = typer.Option(
        None,
        "--urgent-person-id",
        help=(
            "Per-account Urgent person id, learned from a reminder the "
            "Reminders app marked Urgent."
        ),
    ),
    alarm: bool = typer.Option(
        False,
        "--alarm",
        help="Add an alert at the due date on Apple devices.",
    ),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Update one reminder."""

    if due_date and clear_due_date:
        raise typer.BadParameter(
            "Choose either --due-date or --clear-due-date, not both."
        )
    if time_zone and clear_time_zone:
        raise typer.BadParameter(
            "Choose either --time-zone or --clear-time-zone, not both."
        )
    if parent_reminder_id and clear_parent_reminder:
        raise typer.BadParameter(
            "Choose either --parent-reminder-id or --clear-parent-reminder, not both."
        )
    if early_reminder and clear_early_reminders:
        raise typer.BadParameter(
            "Choose either --early-reminder or --clear-early-reminders, not both."
        )
    early_alerts = [_parse_early_reminder(spec) for spec in (early_reminder or [])]

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    reminders = _reminders_service(api)
    reminder = _resolve_reminder(api, reminder_id)
    changed = False

    if title is not None:
        reminder.title = title
        changed = True
    if desc is not None:
        reminder.desc = desc
        changed = True
    if completed is not None:
        reminder.completed = completed
        changed = True
    if due_date is not None:
        reminder.due_date = parse_datetime(due_date)
        changed = True
    elif clear_due_date:
        reminder.due_date = None
        changed = True
    if priority is not None:
        reminder.priority = priority
        changed = True
    if flagged is not None:
        reminder.flagged = flagged
        changed = True
    if all_day is not None:
        reminder.all_day = all_day
        changed = True
    if time_zone is not None:
        reminder.time_zone = time_zone
        changed = True
    elif clear_time_zone:
        reminder.time_zone = None
        changed = True
    if parent_reminder_id is not None:
        reminder.parent_reminder_id = parent_reminder_id
        changed = True
    elif clear_parent_reminder:
        reminder.parent_reminder_id = None
        changed = True

    if (
        not changed
        and not early_alerts
        and not clear_early_reminders
        and urgent is None
        and not alarm
    ):
        raise CLIAbort("No reminder updates were requested.")

    if alarm and (reminder.due_date is None or reminder.all_day):
        raise typer.BadParameter("--alarm needs a timed due date.")
    if alarm:
        # The alarm is written last: reject it before anything is saved.
        _reminders_call(api, lambda: reminders.check_date_alarm(reminder))

    if changed:
        _reminders_call(api, lambda: reminders.update(reminder))
    if early_alerts or clear_early_reminders:
        alerts = [] if clear_early_reminders else early_alerts
        _reminders_call(api, lambda: reminders.set_early_reminders(reminder, alerts))
    if urgent is not None:
        _reminders_call(
            api,
            lambda: reminders.set_urgent(reminder, urgent, person_id=urgent_person_id),
        )
    if alarm:
        _reminders_call(api, lambda: reminders.add_date_alarm(reminder))

    if state.json_output:
        state.write_json(reminder)
        return
    state.console.print(f"Updated {reminder.id}")


@app.command("set-status")
def reminders_set_status(
    ctx: typer.Context,
    reminder_id: str = typer.Argument(..., help=_REMINDER_ID_HELP),
    completed: bool = typer.Option(
        True,
        _COMPLETED_OPTION_PARAM,
        help="Mark the reminder completed or incomplete.",
    ),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Mark a reminder completed or incomplete."""

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    reminders = _reminders_service(api)
    reminder = _resolve_reminder(api, reminder_id)
    reminder.completed = completed
    _reminders_call(api, lambda: reminders.update(reminder))
    if state.json_output:
        state.write_json(reminder)
        return
    state.console.print(f"Updated {reminder.id}: completed={completed}")


@app.command("delete")
def reminders_delete(
    ctx: typer.Context,
    reminder_id: str = typer.Argument(..., help=_REMINDER_ID_HELP),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Delete a reminder."""

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    reminders = _reminders_service(api)
    reminder = _resolve_reminder(api, reminder_id)
    _reminders_call(api, lambda: reminders.delete(reminder))
    if state.json_output:
        state.write_json({"reminder_id": reminder.id, "deleted": True})
        return
    state.console.print(f"Deleted {reminder.id}")


@app.command("snapshot")
def reminders_snapshot(
    ctx: typer.Context,
    list_id: str = typer.Option(..., "--list-id", help="Reminder list id."),
    include_completed: bool = typer.Option(
        False,
        "--include-completed",
        help="Include completed reminders.",
    ),
    results_limit: int = typer.Option(
        200,
        "--results-limit",
        min=1,
        help="Maximum reminders to request from the compound query.",
    ),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Fetch a compound reminder snapshot for one list."""

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    reminders = _reminders_service(api)
    payload: ListRemindersResult = _reminders_read_call(
        api,
        lambda: reminders.list_reminders(
            list_id=_normalize_prefixed_id(list_id, "List"),
            include_completed=include_completed,
            results_limit=results_limit,
        ),
        default=_empty_list_reminders_result(),
    )
    if state.json_output:
        state.write_json(payload)
        return
    state.console.print(
        console_kv_table(
            "Reminder Snapshot",
            [
                ("List ID", _normalize_prefixed_id(list_id, "List")),
                ("Reminders", len(payload.reminders)),
                ("Alarms", len(payload.alarms)),
                ("Triggers", len(payload.triggers)),
                ("Attachments", len(payload.attachments)),
                ("Hashtags", len(payload.hashtags)),
                ("Recurrence Rules", len(payload.recurrence_rules)),
            ],
        )
    )
    state.console.print(
        console_table(
            "Snapshot Reminders",
            ["ID", "Title", "Completed", "Due", "Priority"],
            [
                (
                    reminder.id,
                    reminder.title,
                    reminder.completed,
                    reminder.due_date,
                    reminder.priority,
                )
                for reminder in payload.reminders
            ],
        )
    )


@app.command("changes")
def reminders_changes(
    ctx: typer.Context,
    since: str | None = typer.Option(None, "--since", help="Sync cursor."),
    limit: int = typer.Option(50, "--limit", min=1, help="Maximum changes to show."),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """List reminder changes since a cursor."""

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    reminders = _reminders_service(api)
    payload: list[ReminderChangeEvent] = _reminders_read_iter_call(
        api,
        lambda: reminders.iter_changes(since=since),
        default=[],
    )[:limit]
    if state.json_output:
        state.write_json(payload)
        return
    state.console.print(
        console_table(
            "Reminder Changes",
            ["Type", "Reminder ID", "Title", "Completed"],
            [
                (
                    event.type,
                    event.reminder_id,
                    event.reminder.title if event.reminder else None,
                    event.reminder.completed if event.reminder else None,
                )
                for event in payload
            ],
        )
    )


@app.command("sync-cursor")
def reminders_sync_cursor(
    ctx: typer.Context,
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Print the current Reminders sync cursor."""

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    reminders = _reminders_service(api)
    cursor: str = _reminders_read_call(api, reminders.sync_cursor, default="")
    _sync_cursor_payload(state, cursor)


def _alarm_rows(payload: list[AlarmWithTrigger]) -> list[tuple[Any, ...]]:
    """Build table rows for reminder alarms and their optional triggers."""

    rows: list[tuple[Any, ...]] = []
    for row in payload:
        trigger = row.trigger
        location = trigger if isinstance(trigger, LocationTrigger) else None
        rows.append((
            row.alarm.id,
            trigger.id if trigger else None,
            type(trigger).__name__.removesuffix("Trigger") if trigger else None,
            location.title if location else None,
            location.address if location else None,
            location.radius if location else None,
            _proximity_label(location.proximity if location else None),
        ))
    return rows


@alarm_app.command("list")
def reminders_alarm_list(
    ctx: typer.Context,
    reminder_id: str = typer.Argument(..., help=_REMINDER_ID_HELP),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """List alarms for one reminder."""

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    reminders = _reminders_service(api)
    reminder = _resolve_reminder(api, reminder_id)
    payload = _reminders_call(api, lambda: reminders.alarms_for(reminder))
    if state.json_output:
        state.write_json(payload)
        return
    rows = _alarm_rows(payload)
    state.console.print(
        console_table(
            "Reminder Alarms",
            [
                "Alarm ID",
                "Trigger ID",
                "Type",
                "Title",
                "Address",
                "Radius",
                "Proximity",
            ],
            rows,
        )
    )


@alarm_app.command("add-location")
def reminders_alarm_add_location(
    ctx: typer.Context,  # noqa: S107
    reminder_id: str = typer.Argument(..., help=_REMINDER_ID_HELP),
    title: str = typer.Option(..., "--title", help="Location title."),
    address: str = typer.Option(..., "--address", help="Location address."),
    latitude: float = typer.Option(..., "--latitude", help="Location latitude."),
    longitude: float = typer.Option(..., "--longitude", help="Location longitude."),
    radius: float = typer.Option(100.0, "--radius", min=0.0, help="Radius in meters."),
    proximity: ProximityChoice = typer.Option(
        ProximityChoice.ARRIVING,
        "--proximity",
        help="Trigger direction.",
    ),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Add a location alarm to a reminder."""

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    reminders = _reminders_service(api)
    reminder = _resolve_reminder(api, reminder_id)
    alarm, trigger = _reminders_call(
        api,
        lambda: reminders.add_location_trigger(
            reminder,
            title=title,
            address=address,
            latitude=latitude,
            longitude=longitude,
            radius=radius,
            proximity=PROXIMITY_MAP[proximity],
        ),
    )
    payload = AlarmWithTrigger(alarm=alarm, trigger=trigger)
    if state.json_output:
        state.write_json(payload)
        return
    state.console.print(f"Created {alarm.id} with trigger {trigger.id}")


@hashtag_app.command("list")
def reminders_hashtag_list(
    ctx: typer.Context,
    reminder_id: str = typer.Argument(..., help=_REMINDER_ID_HELP),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """List hashtags for one reminder."""

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    reminders = _reminders_service(api)
    reminder = _resolve_reminder(api, reminder_id)
    payload = _reminders_call(api, lambda: reminders.tags_for(reminder))
    if state.json_output:
        state.write_json(payload)
        return
    state.console.print(
        console_table(
            "Reminder Hashtags",
            ["ID", "Name", "Reminder ID"],
            [(row.id, row.name, row.reminder_id) for row in payload],
        )
    )


@hashtag_app.command("create")
def reminders_hashtag_create(
    ctx: typer.Context,
    reminder_id: str = typer.Argument(..., help=_REMINDER_ID_HELP),
    name: str = typer.Argument(..., help="Hashtag name."),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Create a hashtag on one reminder."""

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    reminders = _reminders_service(api)
    reminder = _resolve_reminder(api, reminder_id)
    payload = _reminders_call(api, lambda: reminders.create_hashtag(reminder, name))
    if state.json_output:
        state.write_json(payload)
        return
    state.console.print(payload.id)


@hashtag_app.command("update")
def reminders_hashtag_update(
    ctx: typer.Context,
    reminder_id: str = typer.Argument(..., help=_REMINDER_ID_HELP),
    hashtag_id: str = typer.Argument(..., help="Hashtag id."),
    name: str = typer.Option(..., "--name", help="Updated hashtag name."),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Update a hashtag name."""

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    reminders = _reminders_service(api)
    _reminder, hashtag = _resolve_related_record(
        api,
        reminder_id,
        hashtag_id,
        label="hashtag",
        fetch_rows=reminders.tags_for,
    )
    _reminders_call(api, lambda: reminders.update_hashtag(hashtag, name))
    hashtag.name = name
    if state.json_output:
        state.write_json(hashtag)
        return
    state.console.print(f"Updated {hashtag.id}")


@hashtag_app.command("delete")
def reminders_hashtag_delete(
    ctx: typer.Context,
    reminder_id: str = typer.Argument(..., help=_REMINDER_ID_HELP),
    hashtag_id: str = typer.Argument(..., help="Hashtag id."),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Delete a hashtag from one reminder."""

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    reminders = _reminders_service(api)
    reminder, hashtag = _resolve_related_record(
        api,
        reminder_id,
        hashtag_id,
        label="hashtag",
        fetch_rows=reminders.tags_for,
    )
    _reminders_call(api, lambda: reminders.delete_hashtag(reminder, hashtag))
    payload = {"reminder_id": reminder.id, "hashtag_id": hashtag.id, "deleted": True}
    if state.json_output:
        state.write_json(payload)
        return
    state.console.print(f"Deleted {hashtag.id}")


@attachment_app.command("list")
def reminders_attachment_list(
    ctx: typer.Context,
    reminder_id: str = typer.Argument(..., help=_REMINDER_ID_HELP),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """List attachments for one reminder."""

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    reminders = _reminders_service(api)
    reminder = _resolve_reminder(api, reminder_id)
    payload = _reminders_call(api, lambda: reminders.attachments_for(reminder))
    if state.json_output:
        state.write_json(payload)
        return
    state.console.print(
        console_table(
            "Reminder Attachments",
            ["ID", "Type", "URL", "Filename", "UTI", "Size"],
            [
                (
                    row.id,
                    _attachment_kind(row),
                    getattr(row, "url", None),
                    getattr(row, "filename", None),
                    row.uti,
                    getattr(row, "file_size", None),
                )
                for row in payload
            ],
        )
    )


@attachment_app.command("create-url")
def reminders_attachment_create_url(
    ctx: typer.Context,
    reminder_id: str = typer.Argument(..., help=_REMINDER_ID_HELP),
    url: str = typer.Option(..., "--url", help="Attachment URL."),
    uti: str = typer.Option("public.url", "--uti", help="Attachment UTI."),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Create a URL attachment on one reminder."""

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    reminders = _reminders_service(api)
    reminder = _resolve_reminder(api, reminder_id)
    payload = _reminders_call(
        api,
        lambda: reminders.create_url_attachment(reminder, url=url, uti=uti),
    )
    if state.json_output:
        state.write_json(payload)
        return
    state.console.print(payload.id)


@attachment_app.command("update")
def reminders_attachment_update(
    ctx: typer.Context,  # noqa: S107
    reminder_id: str = typer.Argument(..., help=_REMINDER_ID_HELP),
    attachment_id: str = typer.Argument(..., help="Attachment id."),
    url: str | None = typer.Option(None, "--url", help="Updated attachment URL."),
    uti: str | None = typer.Option(None, "--uti", help="Updated attachment UTI."),
    filename: str | None = typer.Option(
        None,
        "--filename",
        help="Updated attachment filename.",
    ),
    file_size: int | None = typer.Option(
        None,
        "--file-size",
        min=0,
        help="Updated attachment size.",
    ),
    width: int | None = typer.Option(
        None,
        "--width",
        min=0,
        help="Updated attachment width.",
    ),
    height: int | None = typer.Option(
        None,
        "--height",
        min=0,
        help="Updated attachment height.",
    ),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Update one attachment."""

    if all(value is None for value in (url, uti, filename, file_size, width, height)):
        raise CLIAbort("No attachment updates were requested.")

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    reminders = _reminders_service(api)
    _reminder, attachment = _resolve_related_record(
        api,
        reminder_id,
        attachment_id,
        label="attachment",
        fetch_rows=reminders.attachments_for,
    )
    _reminders_call(
        api,
        lambda: reminders.update_attachment(
            attachment,
            url=url,
            uti=uti,
            filename=filename,
            file_size=file_size,
            width=width,
            height=height,
        ),
    )
    if url is not None and hasattr(attachment, "url"):
        attachment.url = url
    if uti is not None:
        attachment.uti = uti
    if filename is not None and hasattr(attachment, "filename"):
        attachment.filename = filename
    if file_size is not None and hasattr(attachment, "file_size"):
        attachment.file_size = file_size
    if width is not None and hasattr(attachment, "width"):
        attachment.width = width
    if height is not None and hasattr(attachment, "height"):
        attachment.height = height
    if state.json_output:
        state.write_json(attachment)
        return
    state.console.print(f"Updated {attachment.id}")


@attachment_app.command("delete")
def reminders_attachment_delete(
    ctx: typer.Context,
    reminder_id: str = typer.Argument(..., help=_REMINDER_ID_HELP),
    attachment_id: str = typer.Argument(..., help="Attachment id."),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Delete one attachment."""

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    reminders = _reminders_service(api)
    reminder, attachment = _resolve_related_record(
        api,
        reminder_id,
        attachment_id,
        label="attachment",
        fetch_rows=reminders.attachments_for,
    )
    _reminders_call(api, lambda: reminders.delete_attachment(reminder, attachment))
    payload = {
        "reminder_id": reminder.id,
        "attachment_id": attachment.id,
        "deleted": True,
    }
    if state.json_output:
        state.write_json(payload)
        return
    state.console.print(f"Deleted {attachment.id}")


@recurrence_app.command("list")
def reminders_recurrence_list(
    ctx: typer.Context,
    reminder_id: str = typer.Argument(..., help=_REMINDER_ID_HELP),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """List recurrence rules for one reminder."""

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    reminders = _reminders_service(api)
    reminder = _resolve_reminder(api, reminder_id)
    payload = _reminders_call(api, lambda: reminders.recurrence_rules_for(reminder))
    if any(row.frequency_invalid for row in payload):
        raise CLIAbort(
            "iCloud returned a recurrence rule with an unrecognised frequency."
        )
    if state.json_output:
        state.write_json(payload)
        return
    state.console.print(
        console_table(
            "Reminder Recurrence Rules",
            [
                "ID",
                "Frequency",
                "Interval",
                "Occurrence Count",
                "First Day",
                "Selectors",
            ],
            [
                (
                    row.id,
                    _frequency_label(row.frequency),
                    row.interval,
                    row.occurrence_count,
                    row.first_day_of_week,
                    _recurrence_selectors_label(row),
                )
                for row in payload
            ],
        )
    )


@dataclass(frozen=True)
class _RecurrenceSelectorOptions:
    """Shared recurrence selector flags for the create and update commands."""

    days_of_week: str | None = typer.Option(
        None,
        "--days-of-week",
        help='Comma-separated day[:week] entries, e.g. "2,3,4" or "2:1".',
    )
    days_of_month: str | None = typer.Option(
        None,
        "--days-of-month",
        help="Comma-separated days of the month.",
    )
    months_of_year: str | None = typer.Option(
        None,
        "--months-of-year",
        help="Comma-separated months (1-12).",
    )
    weeks_of_year: str | None = typer.Option(
        None,
        "--weeks-of-year",
        help="Comma-separated weeks of the year.",
    )
    days_of_year: str | None = typer.Option(
        None,
        "--days-of-year",
        help="Comma-separated days of the year.",
    )
    set_positions: str | None = typer.Option(
        None,
        "--set-positions",
        help="Comma-separated positions within the recurrence set.",
    )


@recurrence_app.command("create")
@partial(
    with_option_bundle,
    bundle_type=_RecurrenceSelectorOptions,
    parameter_name="selectors",
)
@with_command_options
def reminders_recurrence_create(
    ctx: typer.Context,
    common: CommandOptions,
    selectors: _RecurrenceSelectorOptions,
    reminder_id: str = typer.Argument(..., help=_REMINDER_ID_HELP),
    frequency: RecurrenceFrequencyChoice = typer.Option(
        RecurrenceFrequencyChoice.DAILY,
        "--frequency",
        help="Recurrence frequency.",
    ),
    interval: int = typer.Option(1, "--interval", min=1, help="Recurrence interval."),
    occurrence_count: int = typer.Option(
        0,
        "--occurrence-count",
        min=0,
        help="Occurrence count; 0 means unlimited.",
    ),
    first_day_of_week: int = typer.Option(
        0,
        "--first-day-of-week",
        min=0,
        max=6,
        help="First day of week; 0 is Sunday.",
    ),
) -> None:
    """Create a recurrence rule on one reminder."""

    parsed_days_of_week = _parse_days_of_week(selectors.days_of_week)
    parsed_days_of_month = _parse_int_csv(selectors.days_of_month)
    parsed_months_of_year = _parse_int_csv(selectors.months_of_year)
    parsed_weeks_of_year = _parse_int_csv(selectors.weeks_of_year)
    parsed_days_of_year = _parse_int_csv(selectors.days_of_year)
    parsed_set_positions = _parse_int_csv(selectors.set_positions)
    common.store(ctx)
    state = get_state(ctx)
    api = state.get_api()
    reminders = _reminders_service(api)
    reminder = _resolve_reminder(api, reminder_id)
    payload = _reminders_call(
        api,
        lambda: reminders.create_recurrence_rule(
            reminder,
            frequency=RECURRENCE_FREQUENCY_MAP[frequency],
            interval=interval,
            occurrence_count=occurrence_count,
            first_day_of_week=first_day_of_week,
            days_of_the_week=parsed_days_of_week,
            days_of_the_month=parsed_days_of_month,
            months_of_the_year=parsed_months_of_year,
            weeks_of_the_year=parsed_weeks_of_year,
            days_of_the_year=parsed_days_of_year,
            set_positions=parsed_set_positions,
        ),
    )
    if state.json_output:
        state.write_json(payload)
        return
    state.console.print(payload.id)


@recurrence_app.command("update")
@partial(
    with_option_bundle,
    bundle_type=_RecurrenceSelectorOptions,
    parameter_name="selectors",
)
@with_command_options
def reminders_recurrence_update(
    ctx: typer.Context,  # noqa: S107
    common: CommandOptions,
    selectors: _RecurrenceSelectorOptions,
    reminder_id: str = typer.Argument(..., help=_REMINDER_ID_HELP),
    rule_id: str = typer.Argument(..., help="Recurrence rule id."),
    frequency: RecurrenceFrequencyChoice | None = typer.Option(
        None,
        "--frequency",
        help="Recurrence frequency.",
    ),
    interval: int | None = typer.Option(
        None,
        "--interval",
        min=1,
        help="Recurrence interval.",
    ),
    occurrence_count: int | None = typer.Option(
        None,
        "--occurrence-count",
        min=0,
        help="Occurrence count; 0 means unlimited.",
    ),
    first_day_of_week: int | None = typer.Option(
        None,
        "--first-day-of-week",
        min=0,
        max=6,
        help="First day of week; 0 is Sunday.",
    ),
) -> None:
    """Update one recurrence rule."""

    parsed_days_of_week = _parse_days_of_week(selectors.days_of_week)
    parsed_days_of_month = _parse_int_csv(selectors.days_of_month)
    parsed_months_of_year = _parse_int_csv(selectors.months_of_year)
    parsed_weeks_of_year = _parse_int_csv(selectors.weeks_of_year)
    parsed_days_of_year = _parse_int_csv(selectors.days_of_year)
    parsed_set_positions = _parse_int_csv(selectors.set_positions)
    if all(
        value is None
        for value in (
            frequency,
            interval,
            occurrence_count,
            first_day_of_week,
            parsed_days_of_week,
            parsed_days_of_month,
            parsed_months_of_year,
            parsed_weeks_of_year,
            parsed_days_of_year,
            parsed_set_positions,
        )
    ):
        raise CLIAbort("No recurrence updates were requested.")

    common.store(ctx)
    state = get_state(ctx)
    api = state.get_api()
    reminders = _reminders_service(api)
    _reminder, recurrence_rule = _resolve_related_record(
        api,
        reminder_id,
        rule_id,
        label="recurrence rule",
        fetch_rows=reminders.recurrence_rules_for,
    )
    _reminders_call(
        api,
        lambda: reminders.update_recurrence_rule(
            recurrence_rule,
            frequency=(
                RECURRENCE_FREQUENCY_MAP[frequency] if frequency is not None else None
            ),
            interval=interval,
            occurrence_count=occurrence_count,
            first_day_of_week=first_day_of_week,
            days_of_the_week=parsed_days_of_week,
            days_of_the_month=parsed_days_of_month,
            months_of_the_year=parsed_months_of_year,
            weeks_of_the_year=parsed_weeks_of_year,
            days_of_the_year=parsed_days_of_year,
            set_positions=parsed_set_positions,
        ),
    )
    if frequency is not None:
        recurrence_rule.frequency = RECURRENCE_FREQUENCY_MAP[frequency]
    if interval is not None:
        recurrence_rule.interval = interval
    if occurrence_count is not None:
        recurrence_rule.occurrence_count = occurrence_count
    if first_day_of_week is not None:
        recurrence_rule.first_day_of_week = first_day_of_week
    if parsed_days_of_week is not None:
        recurrence_rule.days_of_the_week = parsed_days_of_week
    if parsed_days_of_month is not None:
        recurrence_rule.days_of_the_month = parsed_days_of_month
    if parsed_months_of_year is not None:
        recurrence_rule.months_of_the_year = parsed_months_of_year
    if parsed_weeks_of_year is not None:
        recurrence_rule.weeks_of_the_year = parsed_weeks_of_year
    if parsed_days_of_year is not None:
        recurrence_rule.days_of_the_year = parsed_days_of_year
    if parsed_set_positions is not None:
        recurrence_rule.set_positions = parsed_set_positions
    if state.json_output:
        state.write_json(recurrence_rule)
        return
    state.console.print(f"Updated {recurrence_rule.id}")


@recurrence_app.command("delete")
def reminders_recurrence_delete(
    ctx: typer.Context,
    reminder_id: str = typer.Argument(..., help=_REMINDER_ID_HELP),
    rule_id: str = typer.Argument(..., help="Recurrence rule id."),
    username: UsernameOption = None,
    session_dir: SessionDirOption = None,
    http_proxy: HttpProxyOption = None,
    https_proxy: HttpsProxyOption = None,
    no_verify_ssl: NoVerifySslOption = False,
    output_format: OutputFormatOption = DEFAULT_OUTPUT_FORMAT,
    log_level: LogLevelOption = DEFAULT_LOG_LEVEL,
) -> None:
    """Delete one recurrence rule."""

    store_command_options(
        ctx,
        username=username,
        session_dir=session_dir,
        http_proxy=http_proxy,
        https_proxy=https_proxy,
        no_verify_ssl=no_verify_ssl,
        output_format=output_format,
        log_level=log_level,
    )
    state = get_state(ctx)
    api = state.get_api()
    reminders = _reminders_service(api)
    reminder, recurrence_rule = _resolve_related_record(
        api,
        reminder_id,
        rule_id,
        label="recurrence rule",
        fetch_rows=reminders.recurrence_rules_for,
    )
    _reminders_call(
        api,
        lambda: reminders.delete_recurrence_rule(reminder, recurrence_rule),
    )
    payload = {
        "reminder_id": reminder.id,
        "recurrence_rule_id": recurrence_rule.id,
        "deleted": True,
    }
    if state.json_output:
        state.write_json(payload)
        return
    state.console.print(f"Deleted {recurrence_rule.id}")
