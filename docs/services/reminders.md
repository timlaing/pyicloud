# Reminders

[← Back to the documentation index](../index.md)

You can access your iCloud Reminders through the `reminders` property:

```python
reminders = api.reminders
```

The high-level Reminders service exposes typed list, reminder, alarm, hashtag,
attachment, and recurrence-rule models for both snapshot reads and mutations.

## Shared list routing

Discovery includes available shared lists with `scope`, `zone_name` and
`zone_owner` metadata. Pass the full list model to `list_reminders()` or `create()`
when IDs might collide across zones. String IDs are supported when their route
is unique; ambiguous IDs are rejected rather than choosing a zone silently.

Fetched reminders and linked records retain their route for later reads/writes.
For a single shared reminder, use
`reminders.get(reminder_id, list_context=shared_list)` explicitly. The CLI preserves
successful private lookups and searches shared list contexts after a private miss;
several shared matches are rejected. For explicit scope selection (including an
ID that also exists privately), use the library with a list context.

Unavailable shared zones or rejected shared pages do not hide usable private lists
or later shares; authentication failures still propagate. Targeted string-ID route
discovery reads routing metadata without decoding unrelated membership payloads.
Completed list snapshots replace the route cache; partial iteration does not
invalidate a prior complete snapshot. Caller-supplied linked children must belong
to the same resolved scope and zone as the parent before mutation is submitted.

String-ID routing uses the most recent fully consumed, successful discovery
snapshot. A cached match does not trigger another discovery, so a newly shared
list with the same ID is not detected until you refresh with
`list(reminders.lists())`. Refresh before using string IDs when sharing or access
has changed, or pass the intended list model explicitly. Incomplete discovery
retains the prior snapshot and is not proof that a cached share remains accessible.
Older overlapping iterators cannot overwrite a newer completed snapshot.

_List reminder lists:_

```python
for lst in api.reminders.lists():
    print(lst.id, lst.title, lst.color, lst.count)
```

_List reminders globally or within one list:_

```python
reminders = api.reminders

target_list = next(iter(reminders.lists()), None)
if target_list:
    for reminder in reminders.reminders(list_id=target_list):
        print(reminder.id, reminder.title, reminder.completed)

for reminder in reminders.reminders():
    print(reminder.title)
```

_Fetch one reminder by ID:_

```python
reminder_id = "YOUR_REMINDER_ID"
reminder = api.reminders.get(reminder_id)

print(reminder.title)
print(reminder.desc)
print(reminder.due_date)
```

_Create, update, and delete a reminder:_

```python
from datetime import datetime, timedelta, timezone

reminders = api.reminders
target_list = next(iter(reminders.lists()), None)
if target_list is None:
    raise RuntimeError("No reminder lists found")

created = reminders.create(
    list_id=target_list,
    title="Buy milk",
    desc="2 percent",
    due_date=datetime.now(timezone.utc) + timedelta(days=1),
    priority=1,
    flagged=True,
)

created.desc = "2 percent organic"
created.completed = True
reminders.update(created)

fresh = reminders.get(created.id, list_context=created)
reminders.delete(fresh)
```

`priority` uses Apple's numeric values. Common values are `0` (none), `1`
(high), `5` (medium), and `9` (low).

_Move a reminder to another list:_

```python
from pyicloud.services.reminders.exceptions import RemindersMoveIncompleteError

reminders = api.reminders
groceries = next(item for item in reminders.lists() if item.title == "Groceries")

try:
    moved_subtasks = reminders.move(reminder, groceries)
except RemindersMoveIncompleteError as err:
    moved_subtasks = list(err.moved_subtasks)
    moved_subtasks.extend(
        reminders.reconcile_move(
            reminder,
            err.source_list_id,
            err.target_list_id,
            err.moved_subtasks,
        )
    )
print(reminder.list_id, [child.title for child in moved_subtasks])
```

`move(reminder, target_list)` points the reminder's `List` reference at
`target_list` (a `RemindersList` or a list ID). It moves the reminder out of
the list the server has it in, even if the local `list_id` was changed. Its
subtasks, at any depth, move with it: `move()` reads that list, completed
reminders included, to find them, and writes everything in one atomic
request. The source list is re-read afterwards, and any late descendants
added during the move follow in a second atomic request. It returns the
subtasks it moved, read as `reminders()` reads them (Urgent state included);
`list_id`, `record_change_tag` and the zone fields are updated on the
reminder and on each of them.

- Only top-level reminders can be moved. Passing a subtask raises
  `ValueError`, also when only the server copy still has a parent; move its
  parent instead.
- A live subtask under a deleted subtask raises `ValueError` rather than
  being left behind or split from its deleted parent.
- Reminders move only between lists of the same scope and zone: private to
  private, or within one shared list owner's zone. A move between a private
  and a shared list, or between two shares, raises `ValueError` before
  anything is sent. List groups and deleted lists are refused as targets.
- When the source or target list is sorted manually, its order is kept
  consistent: the moved reminders leave the source list's order and the
  reminder is appended to the end of the target list's order. Lists sorted
  any other way are not changed.
- Moving a reminder to the list it is already in does nothing.
- CloudKit cannot tie the write to the list's membership. `move()` re-reads
  the source list after the first write and moves late descendants in a
  second atomic request, but if that follow-up read or write fails, it raises
  `RemindersMoveIncompleteError`. The error carries `source_list_id`,
  `target_list_id` and `moved_subtasks`; call
  `reminders.reconcile_move(reminder, err.source_list_id, err.target_list_id,
err.moved_subtasks)` to move any subtasks still stranded in the source
  list. Retrying `move()` itself is a no-op once the parent is already in
  the target list, so use `reconcile_move()` to recover.

_Work with a compound list snapshot:_

```python
reminders = api.reminders
target_list = next(iter(reminders.lists()), None)
if target_list is None:
    raise RuntimeError("No reminder lists found")

result = api.reminders.list_reminders(
    list_id=target_list,
    include_completed=True,
    results_limit=200,
)

print(len(result.reminders))
print(result.alarms.keys())
print(result.attachments.keys())
print(result.hashtags.keys())
```

`results_limit` is the CloudKit page size, not a cap: by default every page of
the list is fetched. For bounded reads, pass `max_reminders` to stop paging once
that many live reminders of the list were read (related records such as alarms
may then be partial), and `download_assets=False` to skip the per-reminder
Urgent alarm asset download (`urgent` then carries only its checksum):

```python
preview = api.reminders.list_reminders(
    list_id=target_list,
    max_reminders=20,
    download_assets=False,
)
```

`list_reminders()` returns a `ListRemindersResult` containing:

- `reminders`
- `alarms`
- `triggers`
- `attachments`
- `hashtags`
- `recurrence_rules`

_Track incremental changes:_

```python
reminders = api.reminders

# Earlier run: capture and persist a cursor somewhere durable.
cursor = reminders.sync_cursor()
# save cursor to disk / database here

# Later run: reload the previously saved cursor from disk / database.
loaded_cursor = stored_cursor_value
next_cursor = reminders.sync_cursor()
for event in reminders.iter_changes(since=loaded_cursor):
    print(event.type, event.reminder_id)
    if event.reminder is not None:
        print(event.reminder.title)

# After processing, persist next_cursor for the next run.
```

`iter_changes(since=...)` yields `ReminderChangeEvent` objects. Updated
reminders include a hydrated `reminder` payload. Deleted events may still carry
`event.reminder` for soft-deleted records; only true tombstones guarantee
`event.reminder is None`, in which case you should rely on `event.reminder_id`.

_Add date alarms:_

A due date alone does not alert on Apple devices. Add a date alarm to get an
alert at the due date. It needs a timed due date and a time zone.

```python
from datetime import datetime
from zoneinfo import ZoneInfo

reminders = api.reminders
created = reminders.create(
    list_id=target_list,
    title="Call the dentist",
    due_date=datetime(2026, 4, 1, 9, 30, tzinfo=ZoneInfo("America/Montreal")),
    alarm=True,
)

# Or for an existing reminder that already has a timed due date:
alarm, trigger = reminders.add_date_alarm(reminder)
```

`add_date_alarm()` adds an alarm for the current due date. Date alarms then
follow the due date: `update()` moves them to a new timed due date in the same
request, and deletes them when the due date is cleared or made all-day. Call
`add_date_alarm()` once; calling it again adds a second alarm.

`add_date_alarm()` raises `ValueError` without a timed due date or a known IANA
time zone. To change a reminder and add its alarm, call
`reminders.check_date_alarm(reminder)` before `update()`: it raises the same
error without any request, so nothing is saved for an invalid alarm.
`icloud reminders update --alarm` does this.

_Add location triggers and inspect alarms:_

```python
from pyicloud.services.reminders.models import Proximity

reminders = api.reminders
reminder = next(iter(reminders.reminders()), None)
if reminder is None:
    raise RuntimeError("No reminders found")

alarm, trigger = reminders.add_location_trigger(
    reminder,
    title="Office",
    address="1 Infinite Loop, Cupertino, CA",
    latitude=37.3318,
    longitude=-122.0312,
    radius=150.0,
    proximity=Proximity.ARRIVING,
)

for row in reminders.alarms_for(reminder):
    print(row.alarm.id, row.trigger.id if row.trigger else None)
```

Existing vehicle alarms are returned as `VehicleTrigger` records. Their optional
`event` is the CloudKit integer code. The API supports reading these triggers.

_Add hashtags, URL attachments, and recurrence rules:_

```python
from pyicloud.services.reminders.models import (
    RecurrenceDayOfWeek,
    RecurrenceFrequency,
)

reminders = api.reminders
reminder = next(iter(reminders.reminders()), None)
if reminder is None:
    raise RuntimeError("No reminders found")

hashtag = reminders.create_hashtag(reminder, "errands")
attachment = reminders.create_url_attachment(
    reminder,
    url="https://example.com/checklist",
)
rule = reminders.create_recurrence_rule(
    reminder,
    frequency=RecurrenceFrequency.WEEKLY,
    interval=1,
    days_of_the_week=[
        RecurrenceDayOfWeek(day_of_the_week=2),
        RecurrenceDayOfWeek(day_of_the_week=3),
        RecurrenceDayOfWeek(day_of_the_week=4),
        RecurrenceDayOfWeek(day_of_the_week=5),
        RecurrenceDayOfWeek(day_of_the_week=6),
    ],
)

print(reminders.tags_for(reminder))
print(reminders.attachments_for(reminder))
print(reminders.recurrence_rules_for(reminder))
```

You can also update and delete related records:

```python
reminders.update_attachment(attachment, url="https://example.org/checklist")
reminders.update_recurrence_rule(rule, interval=2)
reminders.delete_hashtag(reminder, hashtag)
reminders.delete_attachment(reminder, attachment)
reminders.delete_recurrence_rule(reminder, rule)
```

Recurrence writes raise `ValueError` before contacting CloudKit if selector
values are out of range, repeated, or incompatible with the frequency:

| Frequency | Supported selectors                                            |
| --------- | -------------------------------------------------------------- |
| `HOURLY`  | None                                                           |
| `DAILY`   | Months of the year                                             |
| `WEEKLY`  | Weekdays with `week_number=0`                                  |
| `MONTHLY` | Weekdays, days of the month, months of the year, set positions |
| `YEARLY`  | All selectors                                                  |

Use weekday numbers 1 (Sunday) through 7 (Saturday) and `week_number` 0
(every week) or 1–5 (an ordinal weekday). Months are 1–12. The other numeric
selectors accept nonzero values of either sign: up to 31 for days of the month,
53 for weeks of the year, and 366 for days of the year and set positions. Negative
values count from the end. Set positions require a day or week selector and
cannot be combined with ordinal weekdays.

Updates validate the resulting rule, not just the changed fields. Pass `[]` to
clear a selector and omit it (or pass `None`) to leave it unchanged. For example,
when changing a monthly rule with `days_of_the_month` to weekly, clear that
selector in the same update. Reads still decode legacy selector combinations.
If a rule has `frequency_invalid=True`, supply a recognized frequency when
changing its selectors. Updates to scalar fields such as `interval` can leave the
unknown frequency and its selectors untouched.

_Set early reminders and Urgent alarms:_

```python
from pyicloud.services.reminders.models import EarlyReminder, EarlyReminderUnit

# "3 hours before" and "1 day before" the due date
reminders.set_early_reminders(
    reminder,
    [
        EarlyReminder(count=-3, unit=EarlyReminderUnit.HOURS),
        EarlyReminder(count=-1, unit=EarlyReminderUnit.DAYS),
    ],
)
print(reminder.early_reminders)

# Remove them again
reminders.set_early_reminders(reminder, [])

# Urgent (iOS 26.2+); person_id is per-account and only readable from a
# reminder the Reminders app itself marked Urgent
reminders.set_urgent(reminder, True, person_id="<learned-from-app-record>")
print(reminder.urgent.enabled)
```

Reminders caveats:

- Reminder mutations operate on typed models. The normal pattern is to fetch a
  reminder, mutate fields locally, then call `update(reminder)`.
- Naive `datetime` values passed to `create()` are interpreted as UTC by the
  service.
- `update()` reads the reminder's current server copy first. A changed title or
  notes text is written as an edit on top of that document (the old text is
  marked deleted under a new replica), which is what Apple devices need to
  accept it; unchanged text documents are not rewritten. A stored copy that
  decodes to text but carries no CRDT structure is rewritten from scratch,
  while one that carries structure pyicloud cannot edit (for example a missing
  vector clock or start sentinel) raises rather than discarding that structure.
  Inline formatting and inline hashtags in a changed text are not preserved.
- A title or notes text is only written when it differs from the text the
  reminder had when it was read. Updating another field on an older reminder
  object therefore keeps a newer text edited on a device. If you do change the
  text, your value wins, as it does for the other fields.
- Apple devices show a timed due date without a time zone as floating time
  (its UTC clock time as local time). `create()` therefore stores a time zone
  when `time_zone` is not given: the IANA name of a `zoneinfo.ZoneInfo`, or
  `UTC` for naive and UTC values. A reminder created from a naive or UTC due
  date therefore displays at its true local time rather than the literal clock
  time. `update()` only fills in the zone of a `ZoneInfo` due date; to set or
  clear the zone yourself, pass `time_zone` to `create()`, or set
  `reminder.time_zone` before calling `update(reminder)`. All-day reminders
  stay floating.
- `update_hashtag()` exists, but the iCloud Reminders web app currently treats
  hashtag names as effectively read-only in some live flows, so rename behavior
  may not be reflected consistently outside the API.
- `RecurrenceFrequency` values mirror Apple's wire encoding, which is
  zero-based (`DAILY=0`, `WEEKLY=1`, `MONTHLY=2`, `YEARLY=3`, `HOURLY=4`).
  `HOURLY` exists only in Reminders: EventKit has no hourly frequency and
  treats it as daily. Earlier releases were one-based and wrote every
  frequency one step late on the wire.
- Selector lists narrow when a recurrence fires. `days_of_the_week` holds
  `RecurrenceDayOfWeek` entries (1 Sunday ... 7 Saturday, with an optional
  week number for "the first Monday"); `days_of_the_month`,
  `months_of_the_year`, `weeks_of_the_year`, `days_of_the_year`, and
  `set_positions` hold integers. On update, `None` leaves a selector
  unchanged and an empty list clears it.
- Early reminders (`set_early_reminders()`) live in the reminder record's
  `DueDateDeltaAlertsData` field, not in alarm records. The payload carries a
  per-account identifier: a value the Reminders app already wrote is reused,
  and otherwise the signed-in account's directory id is used, so no extra
  input is needed even for an account's first early reminder.
- Urgent presentation alarms (`set_urgent()`) are best-effort: the checksum
  Apple writes is not reproducible (the algorithm is unknown), so pyicloud
  writes the SHA-512 of the asset bytes in its place. Both the per-account
  `person_id` and the checksum format were reverse-engineered from a single
  account and may change with iOS.

## Reminders Example Scripts

[`example_reminders.py`](https://github.com/timlaing/pyicloud/blob/main/examples/example_reminders.py) is a comprehensive live
integration validator for the Reminders service. It exercises list discovery,
read paths, write paths, location triggers, hashtags, attachments, recurrence
rules, and delete flows against a real iCloud account.

[`example_reminders_delta.py`](https://github.com/timlaing/pyicloud/blob/main/examples/example_reminders_delta.py) is a smaller live
validator focused on `sync_cursor()` and `iter_changes(since=...)`.

## Reminders CLI

The official Typer CLI exposes `icloud reminders ...` for common read and write
flows.

_List reminder lists and open reminders:_

```bash
icloud reminders lists --username you@example.com
icloud reminders list --username you@example.com
icloud reminders list --username you@example.com --list-id INBOX --include-completed
```

`icloud reminders list` defaults to open reminders only. Use
`--include-completed` to include completed reminders, and `--list-id` to scope
the query to one list.

_Get, create, update, and delete reminders:_

```bash
icloud reminders get REMINDER_ID --username you@example.com
icloud reminders create --username you@example.com --list-id INBOX --title "Buy milk"
icloud reminders update REMINDER_ID --username you@example.com --title "Buy oat milk"
icloud reminders set-status REMINDER_ID --username you@example.com --completed
icloud reminders delete REMINDER_ID --username you@example.com
```

_Alert at the due date:_

```bash
icloud reminders create --username you@example.com --list-id INBOX \
  --title "Call the dentist" --due-date 2026-04-01T09:30:00-04:00 \
  --time-zone America/Montreal --alarm
icloud reminders update REMINDER_ID --username you@example.com --alarm
```

_Set early reminders and Urgent alarms:_

```bash
icloud reminders update REMINDER_ID --username you@example.com \
  --early-reminder "3 hours" --early-reminder "1d"
icloud reminders update REMINDER_ID --username you@example.com \
  --clear-early-reminders
icloud reminders update REMINDER_ID --username you@example.com --urgent
icloud reminders update REMINDER_ID --username you@example.com --not-urgent
```

Early reminders resolve their per-account identifier automatically; the Urgent
person id, though, is only readable from a record the Reminders app itself
wrote — to enable Urgent on an account's first reminder, read one such record
first (its JSON output carries `urgent.person_id`).

_Inspect snapshots and incremental changes:_

```bash
icloud reminders snapshot --username you@example.com --list-id INBOX
icloud reminders changes --username you@example.com --since PREVIOUS_CURSOR
icloud reminders sync-cursor --username you@example.com
```

On an account whose CloudKit `Reminders` zone does not exist yet (for example,
an account that has never opened the modern Reminders app or is still on legacy
Reminders), the read-only CLI commands (`lists`, `list`, `snapshot`, `changes`,
and `sync-cursor`) catch `RemindersZoneNotFoundError`, return empty results
(`[]`, an empty snapshot, or an empty cursor `""` — printing a blank line in
text mode for `sync-cursor`), and exit with status `0` instead of aborting.
Because this output is intentionally indistinguishable from a genuinely empty
account, script consumers that need to differentiate an uninitialized Reminders
zone from an empty one should call `RemindersService` directly in Python and
handle `RemindersZoneNotFoundError`.

_Work with reminder sub-records:_

```bash
icloud reminders alarm add-location REMINDER_ID \
  --username you@example.com \
  --title "Office" \
  --address "1 Infinite Loop, Cupertino, CA" \
  --latitude 37.3318 \
  --longitude -122.0312

icloud reminders hashtag create REMINDER_ID errands --username you@example.com
icloud reminders attachment create-url REMINDER_ID \
  --username you@example.com \
  --url https://example.com/checklist
icloud reminders recurrence create REMINDER_ID \
  --username you@example.com \
  --frequency weekly \
  --interval 1 \
  --days-of-week "2,3,4,5,6"
```

The reminder CLI is organized as core commands plus `alarm`, `hashtag`,
`attachment`, and `recurrence` subgroups. Hashtag rename is exposed through
`icloud reminders hashtag update`, but Apple’s web app may still treat hashtag
names as effectively read-only in some live flows.
