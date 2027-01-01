# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog].

Releases from `2.0.0b6` up to `2.7.0` follow [Semantic Versioning](https://semver.org/). Starting with the next release after `2.7.0`, versions will follow [CalVer](https://calver.org/) format (`YYYY.M.PATCH`).

## [Unreleased]

### Changed

- Check Photos zone ownership before cleanup and reject ambiguous sync tokens.

- Require matching Photos removal evidence across two complete private library scans before local cleanup.

- `icloud drive download` preserves existing local files by default. Use
  `--overwrite` to replace a regular file after successful verification.

### Fixed

- Refresh verified Photos metadata sidecars without overwriting local edits, and report incomplete metadata exports.

- Preserve whole Photos asset groups during local cleanup and keep a durable receipt for interrupted moves.

- Reject incompatible Photos cleanup options before authentication instead of silently disabling deletion. Use dry runs to preview removals.

- Photos sync rechecks inventory stability before deletion and preserves files when zone identity, checksums or requested metadata cannot be verified.

- Photos sync and watch count complete assets for `--until-found` so a current still cannot hide a missing Live Photo video.

- Photos sync retries incomplete album scans and skips local and remote deletion when album counts disagree.

- Photos sync keeps the iCloud copy when a requested XMP sidecar cannot be verified.

- Treat successful Drive download responses as opaque file data instead of
  parsing JSON file contents as iCloud service errors or prematurely consuming
  streamed bodies. Preserve HTTP error handling and pass the supplied timeout
  to download-token discovery as well as file transfer. Reject malformed
  download token metadata without issuing a content request.
- Verify Drive CLI download status and byte counts before publishing files
  atomically, preserving existing contents on failed transfers.
- Report zero-byte Drive files as size `0`, reject invalid size metadata, and
  revalidate cached empty files through their parent folder when known. Apple
  can return HTTP 500 for direct file ID metadata requests.

- Pin the total byte length and strong entity tag (when present) of MCP Drive
  and Photos downloads, reject contradictory ranges and known file lengths,
  clamp resumed ranges to the remaining bytes, and return `total_size` so
  clients can verify full-file assembly.
- Protect Photos sync archives across deletion-policy changes and account
  mismatches. Reject incompatible deletion options, validate download lengths
  and local digests, defer deletion for incomplete originals or unknown
  capture dates, and require explicit remote deletion before local cleanup.
- Preserve occupied paths, stage EXIF edits before publication, serialize sync
  writers and invalidate incomplete inventory cursors. Report conditional
  deletion actions in dry runs and migrate legacy manifests conservatively.
- Reserve case and Unicode-equivalent Photos paths across sync targets, persist
  archive protection in the destination-wide registry, and verify a quarantined
  file before local removal. Revalidate archive ownership and bytes after
  persisting deletion protection.
- Recheck downloads without revision fingerprints, and retry missing metadata
  without completing the cursor. Preserve media when XMP creation fails, honor
  changes to the EXIF policy, and report filesystems without safe hard-link
  publication support.

## [2026.12.6] - 2026-12-29

### Changed

- Preview Photos sync state through a non-mutating snapshot, without creating
  SQLite journal files. Refuse previews of state with pending WAL changes.

### Fixed

- Detect Live Photo companions and unavailable alternate resources from their
  metadata, and distinguish missing from recorded capture and addition dates.
- Retry sign-in initialization once when Apple responds with HTTP 400 and
  `-900007` before checking the password. Keep the same session and leave
  password and verification code submissions unchanged.
- Preserve existing XMP sidecars, including ones created concurrently, and
  publish new sidecars without replacing occupied paths.

## [2026.12.5] - 2026-12-28

### Added

- Upload large files to iCloud Drive in bounded memory with
  `DriveNode.upload_stream(stream, name, size)`. The source needs only
  `read(size)`, so it does not have to be seekable, and `on_progress` and
  `timeout` are optional. A stream that does not match `size` raises
  `PyiCloudUploadSizeException` and creates no file.
- `BasePhotoAlbum.photos_between(start, end)` yields the photos captured in a
  date range, using a binary search over capture-date indexes, and
  `icloud photos list` gains `--since` and `--until` to filter by capture date.
- Add photos already in iCloud Photos to a shared album with
  `PhotoLibrary.add_photos` and `icloud photos add-to-shared-album`. Shared
  albums (`SharedCollection-` zones) are now discovered with the
  `shared-album` scope and a `title`, and their photos can be listed.
  A copy job iCloud reports `FAILED` counts as done when its photos reached
  the album in this batch.
- Add date alarms so timed reminders alert on Apple devices: a due date alone
  does not. Use `RemindersService.create(..., alarm=True)` or
  `RemindersService.add_date_alarm(reminder)`, and `--alarm` on
  `icloud reminders create` and `icloud reminders update` (#623).
  `RemindersService.update` moves date alarms with the due date, and deletes
  them when the due date is cleared or made all-day.
- Add `RemindersService.move(reminder, target_list)` to move a reminder to
  another list in the same scope and zone. Its subtasks, at any depth, move
  with it, and manually sorted source and target lists keep a consistent
  order, all in one atomic request. The source list is re-read afterwards to
  move late subtasks added during the move; if that follow-up fails,
  `RemindersMoveIncompleteError` carries the source, target and already-moved
  subtasks so callers can recover with `RemindersService.reconcile_move()`.
  Subtasks, moves across zones (such as private to shared), and a reminder
  with a live subtask under a deleted one are rejected with `ValueError`.

### Fixed

- Refresh expired iCloud Photos download URLs on HTTP 410 and retry once,
  without treating an unavailable asset URL as a withdrawn API endpoint (#630).
- Keep the minimum `protobuf` pin at the declared 6.33.5 runtime lower bound so
  the minimum-runtime installation check passes again after Dependabot bumped
  only `requirements_min.txt` to 7.37.1 (#632).
- Write Reminders recurrence selectors as JSON `BYTES` fields and omit unset
  selectors when creating a rule. CloudKit rejected the `EMPTY_LIST` and
  `INT64_LIST` values written since 2026.12.1 with `BAD_REQUEST`, so
  `create_recurrence_rule()` failed for every rule, including plain daily ones.
- Keep a reminder's other resolution tokens when linking or unlinking a
  recurrence rule, attachment, or location alarm. These writes replaced the
  whole `ResolutionTokenMap`, so tokens such as `dueDate`, `titleDocument`, and
  `hashtagIDs` were lost; they now bump only their own token on top of the
  server's current map, as hashtag links already did.
- Find private Reminders lists with a query instead of replaying the zone's
  whole change history: `RemindersService.lists()`, and `list_reminders()` with
  a list ID string, went from about 45 seconds to under a second on a
  long-used account. The changes feed remains the fallback.
- Look up a photo by id in a library's All Photos (`library.all[photo_id]`,
  `.get()`) with a direct record lookup. The list index ignores the
  `recordName` filter in a Shared Library, so the lookup fell back to paging
  every photo: about three minutes on a 10,000-item library, now a quarter of
  a second.
- `PhotoLibrary.add_photos` now exposes partial progress (`batch_id`,
  `statuses`, `copied`) on failure, retries a batch safely through
  `batch_id=...`, and shares one timeout across the whole batch.

### Documentation

- Refresh the README service descriptions to summarize supported capabilities consistently.

## [2026.12.4] - 2026-12-18

### Fixed

- Decode the JSON `DateComponentsData` payload that Reminders writes for date
  alarm triggers, so `DateTrigger.date_components` is no longer `None`.

## [2026.12.3] - 2026-12-15

### Fixed

- Send the required `locale` and `order` query parameters on `ContactsService.me`
  (`/co/mecard`) to avoid HTTP 400 errors, guard `MeCard` against empty contact
  lists and return `None` from `MeCard.photo` when no photo is present, and
  update `normalize_contact` to read `emailAddresses` (with `emails` fallback),
  handle `None` fields safely, and render labelled phones/emails as
  `value (LABEL)` in CLI table and `--format json` output (#611).
- Return empty results (`[]`, an empty snapshot, or an empty cursor `""`) and
  exit `0` instead of aborting with `ZONE_NOT_FOUND` in read-only Reminders CLI
  commands (`lists`, `list`, `snapshot`, `changes`, `sync-cursor`) when the
  account has no CloudKit Reminders zone yet (#612).
- Restore the minimum `protobuf` pin to the declared 6.33.5 runtime lower
  bound so the minimum-runtime installation check passes again.

## [2026.12.2] - 2026-12-14

### Fixed

- Discover shared Reminders lists with the queryable `Lists` pseudo-type
  instead of the `List` record type, which CloudKit rejects as not
  indexable. The bounded query now succeeds for recipient accounts instead
  of silently falling back to replaying the zone owner's full change
  history, which could stall indefinitely (#613).
- Derive `RemindersList.count` from live reminder membership instead of
  the server `Count` field, which some endpoints omit and the `Lists`
  query can carry as a stale value matching neither live membership nor
  the incomplete count.

## [2026.12.1] - 2026-12-13

### Added

- Preserve Reminders recurrence selector fields: `RecurrenceRule` now carries
  `days_of_the_week` (structured `RecurrenceDayOfWeek` entries),
  `days_of_the_month`, `months_of_the_year`, `weeks_of_the_year`,
  `days_of_the_year`, and `set_positions`. Create/update accept them, MCP
  projections expose non-empty selectors, and the CLI can set them and shows
  them in `recurrence list` (#608).

### Fixed

- Discover shared Reminders lists with a bounded `List` record query instead
  of replaying the zone owner's full change history, which could stall
  indefinitely for recipient accounts (#613). Zone-changes paging remains as
  a fallback when the query is unavailable, now with an explicit page size.
- Preserve the HTTP status or Apple error code and response when
  `signin/complete` rejects a login, on `PyiCloudFailedLoginException.code` and
  `.response`, instead of collapsing every failure into a generic
  invalid-credentials error.
- Normalize the Apple Account identifier (trim whitespace, lower-case) before
  authentication and keyring lookup.
- Treat Reminders recurrence `Frequency` value `4` as `HOURLY` instead of an
  unknown frequency that defaulted to daily. Unrecognised values still fall
  back to daily, and the fallback warning now names the owning reminder id
  (#604).

## [2026.12.0] - 2026-12-10

### Added

- Add keyword-only `max_reminders` and `download_assets` options to
  `RemindersService.list_reminders()`. `max_reminders` stops paging once that
  many live reminders of the list were read; `download_assets=False` skips the
  per-reminder Urgent alarm asset download and keeps only its checksum. Both
  default to the previous behaviour.
- Add revision-checked, single-line text replacement for supported private
  Notes protected with a custom Notes password, without removing the lock.
  The CLI supports this through `notes replace-text --unlock`.
- Expose existing Reminders vehicle alarms and their event codes through the read APIs and CLI.
- Add `PyiCloudService.stop_monitoring()` and `start_monitoring()`, plus
  `FindMyiPhoneServiceManager.monitor.stop()` and `monitor.start()`, to
  stop/restart the Find My background monitor without building the manager.
  An explicit stop is preserved across data calls and device actions until
  the monitor is started again (#580).
- Expose user-owned structural metadata in MCP reads: reminder parent/flags/dates/recurrence, note folder ids with a continuable folder-discovery tool, and calendar all-day/recurring flags.
- Discover and read supported JPEG and PNG attachments on custom-password
  locked Notes through the Python API.

### Changed

- Restore separate, individually visible workflow checks (Tests, Linting, Docs,
  Action references, CodeQL, SonarQube, Check, Home Assistant compatibility, and
  Actionlint) in place of the consolidated `CI passed` check and `Quality` status.
- Keep full 40-character action SHA pinning, daily stale processing, and the
  Home Assistant compatibility check.
- Disable CodeRabbit automatic reviews; the dedicated after-checks review
  workflow is no longer used to request them.
- Allow Pydantic 2.14.1 to match the latest stable Home Assistant runtime pin.
- Support targeted multiline replacement in ordinary private Notes body
  paragraphs while preserving formatting and linked objects outside the edit.
- Document that MCP contact details are intentionally restricted to a handle
  from a recent `icloud_contacts_list` call: handles live at most 10 minutes,
  can be evicted earlier from the handle cache shared with other discovery
  tools, are not valid after a process restart, and no stable contact id or
  id-based lookup is exposed.

### Removed

- Move the Find My service into the `pyicloud.services.find_my` package and
  remove the `pyicloud.services.findmyiphone` module. The
  `pyicloud.AppleDevice`, `pyicloud.services.AppleDevice` and
  `pyicloud.services.FindMyiPhoneServiceManager` imports are unchanged, but
  `from pyicloud.services.findmyiphone import ...` now fails and pickles of
  the moved classes that reference the old module no longer load.
- Remove scheduled independent CodeQL scans, fork-PR quality-head resolution,
  the consolidated workflow automation test harness, Quality-gated publication
  with release-tag revalidation, and the consolidated Dependabot auto-merge
  workflow.
- Remove the component-label and Sonar-workflow test steps from the action
  reference check and delete their test files.

### Fixed

- Reject a recurrence rule with an unrecognised upstream frequency in the
  Reminders CLI instead of displaying it as daily.
- Stop the MCP `icloud_notes_folders` tool returning handles that no tool can
  resolve, which evicted usable handles from the shared handle cache.
- Stop the MCP reminders read failing when a reminder's recurrence rule was
  not returned on a truncated page: an unresolved rule is reported as
  `{"unavailable": true}` instead of failing the whole call.
- Stop the MCP `icloud_photos_albums` tool failing with `upstream_failure`
  for shared-stream libraries, which have no "All photos" album.
- Keep MCP `icloud_reminders_list` reads within the per-call request budget:
  stop paging once the requested number of reminders is known, and skip
  per-reminder asset downloads the tool never returns. Medium-sized lists
  previously failed with `request_budget_exceeded`.
- Recover Find My device actions (`play_sound`, `display_message`,
  `lost_device`) from a rejected session the same way device refreshes do:
  re-authenticate with the saved session and retry, then force one full login
  and retry a final time. Previously these actions raised
  `PyiCloudAuthRequiredException` while location polling kept recovering.
  Other errors are not retried, and `erase_device` is never resent.
- Preserve manual list order when creating a top-level reminder (#571).

- Harden trusted-device bridge websocket frame decoding: validate wire field types before conversion, reject length-delimited push message IDs, and route malformed frames to phase-specific prompt or verification failures (#556).
- Stop 2FA bridge retries from silently falling back to the legacy verifier: a bridge challenge is single-use, so a rejected code, a consumed challenge, or an ambiguous transport failure retires it and raises `PyiCloudTrustedDeviceChallengeRequiredException`, telling callers to request a fresh code. Cancellation and unexpected verification failures retire the challenge too, then propagate their original exception (`KeyboardInterrupt` on cancellation, `ValueError` for a malformed push frame).
- Recover reminder titles and notes for display when formatting attributes cannot be decoded, while protecting unreadable documents from updates.
- Align the minimum Pydantic pin with the declared 2.14.1 runtime lower bound so the minimum-runtime installation check passes again.
- Keep Apple HTTP 5xx responses from `/validate` and `/accountLogin` as service errors instead of treating them as an invalid cached session or rejected credentials, so a temporary outage no longer triggers a full reauthentication cycle. The CLI reports these as outages and keeps stored keyring passwords intact. File an issue if the underlying session rejection persists.
- Preserve HTTP 5xx server failures during SRP authentication instead of converting
  them to `PyiCloudFailedLoginException` (#545).
- Cache successful PCS queries for six hours for Photos, Drive, Notes, and Reminders instead of
  repeatedly prompting for Advanced Data Protection consent during polling.
  Refresh expired queries, clear cached results on authentication reset, and
  leave failed queries uncached so subsequent service access can try again.
- Write native-compatible Reminders hashtags and delete their CloudKit records when removing them, preserving unrelated reminder sync tokens (#559).

### Tests

- Build the CLI's Typer command tree once per test session instead of on every
  `CliRunner.invoke`, so CLI tests with many invocations stay well inside the
  2-second per-test timeout on slower machines.
- Skip parsing source files that cannot contain a webservice lookup in the
  endpoint inventory test.

## [2026.11.2] - 2026-11-13

### Added

- Support opt-in local reads of private iCloud Notes locked with a custom
  Notes password, including a hidden CLI prompt.
- Render supported custom-password locked Notes as HTML without fetching
  attachments or writing an export file.

- Add private Notes tag removal, whole-table removal, and confirmed permanent
  deletion of individual notes from Recently Deleted.

### Changed

- Allow targeted Notes text replacement without an image and across formatting
  runs, preserving formatting outside the selection.

### Fixed

- Preserve paragraph breaks when removing a Notes tag whose formatting run
  includes its trailing newline.

### Refactored

- Centralize Notes tag validation errors without changing their public messages.

- Simplify locked Notes envelope error handling without changing supported
  formats or error messages.

### Tests

- Clarify locked Notes authentication and read assertions.

## [2026.11.1] - 2026-11-12

### Fixed

- Allow Pydantic 2.14.2 to preserve compatibility with Home Assistant's pinned dependency.

## [2026.11.0] - 2026-11-12

### Security

- Require certifi 2026.10.18 or newer to remove root certificates associated
  with compromised intermediate CA keys from the bundled TLS trust store.

- Verify source-folder privacy before existing Notes writes and reject mutation
  adapters that can retry a request.

- Enforce the approval-bound Drive upload host policy before transferring staged bytes, even when an injected transport permits additional hosts.

- Route plaintext MCP requests and HTTPS-to-HTTP redirects through the bounded adapter so they are rejected before plaintext dispatch.

- Bind operator-visible MCP approval content to the live ledger before accepting a receipt, reject blocking special files, disable service login recovery on saved-session owners, require valid strong download entity tags and reject retry-enabled registration transports.

- Redact signed URL queries, user information and numeric account IDs from session request debug logs without changing the URLs sent to Apple or public request errors.

- Isolate Sonar coverage validation from pull-request Python modules, restrict the Sonar token to scan steps, and reject linked scan inputs while retaining fork pull-request analysis. Reject ambiguous fork PR matches rather than attributing analysis to the first PR sharing a commit.

### Changed

- Raise the minimum supported `pydantic` version to `2.14.3`, keeping runtime requirements and minimum-installation constraints aligned.

- Raise the minimum supported `typing-extensions` version to `4.16.0`, keeping runtime requirements and minimum-installation constraints aligned.

- Drive library metadata reads (`DriveService.get_node_data`) reject HTTP redirects for all callers, including ordinary library reads, rather than following a different service route.

- Require typed Photos album-creation acknowledgements to match the submitted record ID, record type, album type, live deletion flag, encoded name and valid change tag; unrelated or ambiguous responses now raise uncertainty instead of returning an uncorrelated album. Request payloads and public signatures are unchanged.

- Include shared Reminders lists alongside private lists and route reminder queries through each shared list's CloudKit zone.
- Preserve Reminders routes through incomplete shared discovery, exclude deleted lists from routing, skip malformed shared list records individually, and retain explicit zone metadata. CLI listings preserve list contexts and deduplicate shared reminder matches while continuing past zone-local API errors.
- Isolate Reminders discovery outcomes per iterator so overlapping enumerations cannot replace complete routing snapshots with partial results; malformed shared list counts do not hide later usable lists.
- Prevent older Reminders discovery iterators from overwriting newer completed snapshots and document explicit refresh requirements for cached string-ID routes.
- Raise the cryptography, protobuf and Requests runtime floors to match their upgraded minimum-version checks, and require Fido2 2.2.1 for compatibility with cryptography 50 while retaining Python 3.10 support.
- Raise the Photos service's own error types instead of raw CloudKit errors: Photos client methods raise `PhotosApiError` in place of `CloudKitApiError`, `PhotosRateLimited` in place of `CloudKitRateLimited`, and `PhotosAuthError` in place of `CloudKitAuthError`, each with the same message. Session-raised transport failures that previously surfaced as `PyiCloudAPIResponseException` are mapped the same way the other CloudKit services map them: a missing zone keeps `PhotosZoneNotFoundError`, 401/403 become `PhotosAuthError`, 429 becomes `PhotosRateLimited` (carrying `Retry-After` when Apple sends one), and everything else (including connection failures) becomes `PhotosApiError`. An authentication failure during upload hydration now surfaces immediately as `PhotosAuthError` instead of being retried until the hydration deadline. Existing handlers for `PhotosServiceException` or `PyiCloudException` keep catching all of these.
- Simplify Mail Drop capability validation and centralize shared Mail error messages and MIME types without changing download behavior.
- Redact capability-bearing Mail Drop URLs and cloud-part identifiers from serialized message metadata; select Mail Drop attachments by their 1-based position in the parts array instead of copying signed URLs into commands.
- Use exact message-ID lookup by default for Mail CLI preview and export commands too; explicit `--limit N` retains the bounded newest-message lookup.
- Use exact message-ID lookup by default for Mail CLI body and download commands; an explicit `--limit` retains the existing bounded newest-message lookup.

### Refactored

- Extract Notes table marker-span editing and resize-position validation helpers
  without changing table histories or write safeguards.

- Separate private Mail query and pagination validation helpers from the unchanged facade, preserving lazy requests, mailbox checks and whole-page error handling.
- Consolidate Photos query construction and raw request serialization behind unchanged library and album facades, retaining zone ownership and paging payloads.
- Separate private authentication header and verification-response helpers from the unchanged core facade, retaining session ownership and request ordering.
- Move each service's exception classes into a dedicated `exceptions` module (`notes`, `reminders`, `invites`, `mail`, `photos`); supported import paths re-export the same classes.
- Share the session-error mapping helpers between the Invites and Photos services in a new `pyicloud.common.cloudkit.errors` module: HTTP-status extraction, `Retry-After` parsing, and the unauthorized/rate-limited status constants now live in one place instead of per service.
- Simplify Mail draft validation and failure-path tests without changing write outcomes, safety checks, or retry behavior.

### Removed

- Remove `pyicloud.services.photos_cloudkit`; use `pyicloud.services.photos` instead.

- Remove `pyicloud.services.photos_legacy` module; photos are now accessed solely through the `pyicloud.services.photos` package.

### Fixed

- Resolve Notes table UUID registry names when inserting rows or columns, so
  readable tables with reordered key or type registries can also be resized.

- Reuse valid persisted sessions when Find My requires reauthentication, falling back to a full login when the saved session cannot be reused or Find My still rejects it, with bounded refresh retries (#523).

- Dispatch Notes mutations through one pinned non-retrying adapter, bypassing session retry overrides and response hooks while retaining session request settings and response cookies.

- Render Notes formatting at the correct UTF-16 offsets and support zlib-compressed
  Notes table data alongside gzip and uncompressed table data.

- Read SMS 2FA options (`trustedPhoneNumber`, `trustedPhoneNumbers`, `phoneNumberVerification`, `mode`) from Apple's JSON auth response when the HTML auth shell carries no trusted phone number, as on HSA2 accounts without trusted devices. `two_factor_delivery_method` now reports `"sms"` and `request_2fa_code()` sends the code instead of the route staying `"unknown"`. Phone data from the HTML is never overwritten (#521).

- Revoke pending decisions when Drive rename/Trash, move, create/recover or deletion selectors are evicted; mark transfer release as destructive to its local continuation state.

- Preserve create/recover approvals when source selectors expire during refresh by retiring them atomically before approval consumption.

- Retire deletion, rename and Trash selectors atomically with approval consumption, preserving pending decisions on known pre-dispatch expiry; map queued upload expiry to `target_unavailable`.

- Map upload destination expiry during snapshot admission to `target_unavailable` without consuming approval or staged bytes.

- Validate known metadata dispatch methods before Drive reads and reject arbitrary Photos URL callbacks, using the pure SDK asset resolver or explicit static URL metadata instead.
- Share complete bounded Trash inspection across recovery and post-write verification, and distinguish document-route failures from account mismatches.

- Reject custom adapter-selection overrides before real Drive inventory reads so dispatch cannot bypass the validated body and deadline policy.

- Reject folder reads through mismatched Drive connections, recheck recovery bindings after Trash refresh, and validate malformed/shared discovered nodes before preparation.
- Run local transfer release on the serialized owner lane without authentication probes and mark release tools as local-state mutations rather than read-only calls.

- Add explicitly bound local download-transfer release tools for abandoned Drive and Photos reads, preserving other active transfers' version pins.
- Bound complete Trash inventory inspection before file-deletion uniqueness or absence checks; oversized or incomplete inventories deny proof instead of being treated as absent.

- Preserve optional SOCKS proxy connection routing with absolute header deadlines, and require bounded transport before real Drive discovery reads.
- Revoke unpublished Photos decisions, cache accepted receipts before revalidation, validate Photos account and stage-size policy before consumption, and enforce approved transfer hosts in the Photos pipeline.

- Restore injected Drive operation deadlines and refresh per-operation download request budgets, while rejecting plaintext metadata routes and bare document-root fragments before SDK reads or upload admission.
- Align Photos registration parameters with preflight, carry the owner deadline through transfer, acquire stages atomically with approval consumption, and preserve accepted receipts and approved context across pre-dispatch retries.

- Compare Drive retirement identities without hashing malformed metadata and close original inventory producers on truncation or failures.
- Pin acknowledgement registration adapters, revalidate mutation context after acceptance, preserve specific transport denials and reject only actual redirect statuses.
- Require correlated permanent-deletion acknowledgements and report acknowledgement-only outcomes rather than claiming final deletion from generic HTTP absence. Preserve Photos upload resources on proven pre-dispatch transport rejection.

- Require bounded producers for injected Drive inventories, restore injected-owner download deadlines, and turn malformed upload roots or missing folder identifiers into safe denials.
- Revoke evicted upload decisions, reject account/route changes after receipt acceptance, validate pinned dispatch URLs, and restore resources on proven first adapter-lookup failure.

- Cap download response buffers at the requested chunk size, bind metadata and mutation endpoint adapters, and reject contradictory Drive identifier/type metadata or non-node selectors.
- Recheck approved account/route bindings across deletion and final move verification, reject empty document-root query delimiters, and validate live handles before no-op rename approval consumption.

- Keep shorter adapter read timeouts within absolute header budgets, bind separate upload endpoints to the owner operation, and pin registration dispatch to its marked adapter.
- Validate live handles for no-op moves, retain accepted receipts for proven pre-dispatch retries, reject Drive root query/fragment delimiters, and bound streamed downloads before full-body materialization.

- Preserve explicit account/upload query precedence, require owner-budgeted mutation transports, retain account CA/proxy settings, and keep nested header failures classified as timeouts.
- Restore exact upload approvals, staged bytes and destination aliases only when transport admission proves no request began; retain consumed resources after any dispatch attempt. Validate the final refreshed move destination revision.

- Use a scoped real Drive service clone for one-shot mutations instead of assigning its read-only session property, preserving session query defaults and response cookies.
- Apply absolute response-header deadlines to HTTP/HTTPS proxy pools and CONNECT responses, preserve detached connection state, and carry the owner deadline through uploads.
- Admit both move handles before retiring either, validate listed move metadata against fresh detail, retire duplicate Drive aliases, and compare displayed filename leaves for rename no-ops and verification.
- Reject plaintext Drive routes before metadata reads or previews, disable redirects during download token discovery, and retry random download-token collisions within a fixed local bound.

- Reject evicted queued Drive write previews before accepting receipts, consuming approvals, retiring handles, or dispatching mutations.
- Retire selected Drive move source handles before dispatch, including uncertain outcomes, while preserving handles for same-parent no-ops.
- Roll back unpublished Drive previews and selectors, require fresh collision inventories, invalidate refreshed child caches, bound Trash scans, and return tokens for empty downloads.
- Validate actual mutation endpoint and document-service adapter policies before consuming approvals, bypass custom-session replay and hooks during dispatch, enforce absolute response-header deadlines, and reject redirected verification reads or changed Drive accounts.
- Treat staged-upload expiry as an admission check so an already-acquired immutable upload does not expire between approval consumption and dispatch.

- Validate required account storage byte counts before caching a refresh, preserving the previous snapshot when the response is missing fields or contains invalid counts.

- Document and test fail-closed refresh behavior for identified cached empty Drive files: refresh errors propagate without returning unverified empty content or attempting a fallback download.

- Keep MCP Drive and Photos searches independent of Notes availability, and safely reject oversized integer approval deadlines during publication, operator decisions and cleanup.

- Coordinate private MCP mailbox operations across processes, reject unusable persisted deadlines and excessive payload nesting, reset entity tags for fresh downloads, and validate Drive token URLs before credential-bearing download requests.
- Preserve wall-clock approval deadlines across restarts/reboots, bind displayed risk before receipt consumption, reclaim aged malformed private records safely, and avoid issuing unusable handles for unsupported Drive search types.
- Refresh cached zero-size Drive metadata before returning an empty response, so stale sizes cannot hide file contents; this adds a metadata request for cached empty files with a Drive ID, while legacy empty nodes without an ID remain readable. Missing or null refreshed sizes are rejected before download.
- Read MCP response bodies in deadline-checked buffers instead of byte-sized iterations, and stop Mail content at the first UTF-8-truncated part.
- Preserve CloudKit query error items even when the server includes record-shaped fields, so callers can handle errors instead of mistaking them for successful query records.
- Preserve Unicode Photos album names from already-decoded encrypted byte fields instead of silently discarding non-Base64 bytes during acknowledgement decoding.
- Restore minimum-runtime dependency pins to the declared lower bounds and separate invites and notes test fixture methods from their stored patch instances to fix CI validation.

- Reclaim expired MCP approval records safely, reserve independent receipt capacity at the preview limit, and preserve explicitly supplied upload deadlines, including zero.

- Reject unexpected asset IDs in scoped Photos album-membership responses, including mixed expected/unexpected results and unpaired raw assets discarded by conversion, instead of mistaking mismatched results for absence. Matching assets without a master and query error items also raise an error instead of establishing absence or presence.

- Bind correlated Photos relation eligibility to the supplied asset's originating account and service endpoint, accepting equivalent same-account service instances while refusing foreign or unknown provenance before lookup or mutation.

- Refuse photo membership lookups and correlated photo additions for album folders, including top-level folders with container metadata, before any lookup or mutation dispatch.

- Ignore caller-supplied `request_params` in Drive uploads without interrupting finalisation or replacing the operation-local upload token.
- Keep Drive upload tokens local to each upload while preserving preparation and finalisation request parameters; uploads no longer add credentials to shared service parameters.
- Recover from persisted session JSON rejected by the parser's integer-size limit without exposing saved values or losing independently valid cookies.
- Recover from non-object, malformed or invalidly encoded session JSON without discarding valid cookies; distinguish missing and unreadable session files in safe diagnostics.
- Replace session and cookie files atomically after successful writes, preserving the previous file on write failures and restricting replacement files to owner access on POSIX systems.
- Keep authentication staging filenames short so valid near-limit destination names remain saveable.
- Preserve authentication destination symlinks by atomically updating their resolved targets.
- Reject cyclic authentication destination symlinks before staging and document the writable target-directory requirement for atomic saves.

- Contain shared Reminders discovery failures, refresh routing snapshots, validate linked-child zone identities, and route shared creation and CLI lookups safely; routing discovery no longer decodes unrelated membership payloads.
- Discover uncached Reminders list IDs before selecting their database scope, so shared-list queries work on fresh service instances.
- Preserve Reminders lists and reminders with identical IDs in different zones; accept a full list model for unambiguous queries and reject ambiguous string list IDs.
- Retain shared Reminders zone metadata for reminder updates, deletions, and related-record operations; allow single-reminder lookups with explicit list context.
- Continue discovering shared Reminders lists when an individual shared zone is unavailable, while propagating authentication failures.
- Preserve cached Photos counts on malformed count refreshes, and use safe metadata defaults for shared-stream records with invalid fields or out-of-range timestamps.

- Read shared-stream REST metadata from nested fields, tolerate malformed like counts, and preserve boolean write results for record-level rejections while propagating transport and account errors. Indexed Photos reads no longer reject available assets based on stale cached counts.

- Retry incomplete Photos library discovery after private or shared zone-list failures, preserving access to available libraries; reject unsupported shared-stream sync cursors without querying private Photos.

- Discover shared CloudKit libraries even when the private Photos library is not indexed or its zone is missing, and report a clear error for unsupported shared-stream change feeds.

- Keep shared photo streams on their REST transport, reject non-positive shared-album page sizes, and allow shared-library access while private Photos indexing is unavailable.

- Stop shared-album pagination on an empty page, so iterating a `SharedPhotoStreamAlbum` with `page_size=1` ends after the last photo instead of re-requesting the same offset indefinitely.

- Give `mail delete-forever` actionable folder-refresh guidance when UID validity is missing instead of suggesting its unavailable `--limit` option.
- Preserve MIME parameters and repeated filenames for distinct source attachments in forward drafts while retaining strict upload validation and exact source-part checks.
- Reject duplicate Mail UIDs with conflicting flags or thread metadata instead of keeping an arbitrary record during enumeration or synchronization.
- Roll back interrupted Mail inventory transactions, including generator closure and process interruption, and simplify synchronization validation without changing its CLI options or safety budgets.
- Explain fresh-state recovery for unsupported Mail sync histories and avoid duplicate folder discovery around exact UID refreshes while retaining both identity guards.
- Verify saved Mail recipient headers even after explicitly clearing every recipient, reporting unexpected retained recipients as an uncertain save.
- Treat unexpected attachment identity mappings on an attachment-free Mail draft save as an uncertain outcome instead of accepting unrequested attachment effects.
- Handle malformed Mail draft headers consistently across supported Python versions and give draft commands actionable guidance when exact lookup lacks a verified mailbox namespace.
- Treat a move or flag per-message failure whose value is not a structured reason as `MailWriteUncertain` instead of `MailWriteRejected`, so malformed rejection maps never imply that a retry is safe.
- Reject reserved label and virtual mailbox name prefixes during message moves even when their advertised flags are zero.
- Keep Mail Drop download TLS verification and proxy isolation independent of CLI SSL and proxy overrides.
- Preserve Mail Drop capability metadata for search-pagination messages, keep caller exceptions unchanged through `mail_drop_attachment()`, name the Mail Drop transport failure class instead of a generic message, and stop suggesting a nonexistent `--limit` option when a `download-maildrop` folder lacks UID validity.
- Accept a valid SMS two-factor code that Apple answers with HTTP 412 and a repair session, continuing to session trust instead of reporting an incorrect code.
- Guard Mail body and attachment reads against observed mailbox recreation and path changes when UID validity is available; reject in-flight renames for path-selected preview/filter reads too, use the current folder name, and prevent failed downloads from being published.
- Explain the explicit `--limit N` fallback when Mail CLI exact lookup cannot use a folder without positive UID validity; never silently broaden the lookup.
- Accept whitespace-padded plain-text and HTML body media types without changing the supported types or marking messages read.
- Reject whitespace-padded HTML attachment responses and report advertised Mail endpoints with credentials, query strings, or fragments as malformed in diagnostics.
- Parse the MFA bootstrap HTML when Apple's authentication endpoint returns HTTP 409, allowing two-factor authentication to continue instead of raising an API error containing the HTML page.
- Keep an absent optional Mail endpoint visible in `icloud doctor` without failing the account check, and skip its unavailable probe with `--probe`; malformed advertised endpoints and missing required services still fail.

### Added

- Add private plain-text iCloud Notes creation, editing, trash, and restore to
  the Python API and CLI. Changes to existing notes require a current revision.
- Support basic rich-text Notes creation and editing through structured Python
  input and CLI JSON files.
- Add targeted text replacement that preserves one existing Notes image, private
  note moves, and private folder creation, rename, move, and empty deletion.
- Support checked and unchecked checklist items, list indentation, and external
  web links in rich Notes bodies.
- Add targeted checklist toggles and private note pin and unpin commands.
- Add revision-guarded tagging for private notes without replacing their content.
- Add private Notes table creation, inspection, and targeted plain-text cell edits
  with separate note and table revision guards.
- Add revision-guarded Notes table row and column insertion and deletion, with
  explicit confirmation for deleting populated cells.

- Add `AccountService.refresh_storage()` to explicitly fetch current storage usage while preserving the cached `storage` property and retaining the previous snapshot if a refresh fails.
- Add explicitly selected MCP Calendar metadata tools and a new receipt-gated create/delete adapter; runtime write-tool wiring remains in the final integration slice. Rejected tool calls are marked as tool execution errors (`isError`) while retaining structured error codes. Creation rejects sub-minute times before preview; deletion previews support untitled events, and read-back treats HTTP 404 as confirmed absence but HTTP 410 as uncertain. Failed publication and terminal approval denials retire their preview targets; requests awaiting operator approval remain available.
- Validate Calendar timezone keys before preview creation and map preflight read failures to safe denial codes before approval consumption or mutation dispatch.
- Distinguish unverified Calendar read-back from uncertain transport outcomes; both retire approval without permitting replay.
- Bound exact deletion preview titles to 4,096 UTF-8 bytes and reject unsafe Calendar/event URL-path identifiers before authenticated reads.
- Add explicitly selected MCP Reminders discovery/read tools and the existing guarded create/update/soft-delete adapter; runtime write-tool wiring remains in the final integration slice.
- Preserve live Reminders approval targets while pruning retired requests, and require a matching acknowledgement-derived new change tag before reporting update or soft-delete success. Missing acknowledgements remain uncertain and non-retryable.
- Add explicitly selected MCP Notes title listing/search and separately opted-in plaintext tools; Notes mutations remain unsupported.
- Add explicitly selected MCP Contacts name discovery and individually selected email/phone detail tools; Contacts mutations remain unsupported.
- Include company-only names in contact discovery and provide bounded paging for selected email/phone details, with explicit incomplete-page indicators.
- Add explicitly selected MCP Photos library/album/asset discovery, bounded filename search and opted-in downloads alongside existing guarded album/favorite/relation/upload adapters; runtime write-tool wiring remains in the final integration slice.
- Bound creation inventory at the typed producer across pages/folders, allow nested inventory without expanding rename eligibility, reject names that cannot be UTF-8 encoded and unusable revisions, validate discovered relation provenance before lookup, and canonicalize resource bindings. Preserve active download entity tags at capacity. Photos upload registration requires deadline-aware transport and refuses unsupported custom sessions before registration dispatch.
- Allow idle Photos download state to be reclaimed after 600 seconds when registry capacity is reached, canonicalize relation zone bindings, and restore temporary registration deadlines before subsequent session reads.
- Add explicitly selected MCP Drive discovery/search/download registration and existing guarded rename/move/trash/permanent-delete/recovery/create/upload adapters; runtime write-tool wiring remains in the final integration slice.
- Normalize numeric Drive account IDs, clean staging on owner shutdown, enforce the 4 MiB upload limit before approval, reject invalid UTF-8 names, revalidate move destinations after refresh, and require successful upload commit statuses correlated with the reserved document ID.
- Compare Trash detail/listing metadata before permanent deletion, revalidate the final move destination, bind approvals to the Drive service account, retire rename source handles, and enforce the shared deadline for upload reservation/commit. Failed pre-dispatch destination retirement preserves staged bytes and approval; rejected downloads are flagged as tool execution errors.
- Require private-only Trash listing metadata for recovery/deletion, preserve destinations when staged bytes expire during refresh, distinguish pre-dispatch retirement failures, reject retry-enabled mutation transports before approval consumption, and flag all rejected Drive reads as tool execution errors.
- Map recovery/deletion retirement failures to known target denials, retire selected move destinations before dispatch, reject evicted upload requests before spending resources, and mark rejected Note/Photo content reads as tool execution errors.
- Validate private upload credential snapshots before consumption, disable mutation redirects, cross-check post-Trash snapshots, bound browse child construction and scans, and isolate resumable download versions with per-transfer tokens. Notes and Photos metadata failures now carry tool-error flags.
- Add explicitly selected MCP Mail mailbox/message metadata, bounded field-aware search and opted-in MIME content alongside existing guarded draft/folder/flag/move/send/deletion adapters; runtime write-tool wiring remains in the final integration slice.
- Verify folder mutations by stable identity rather than volatile message counts, recheck Mail permission before draft application, tolerate queued payload-map eviction after capturing a request, and verify the saved body's single approved sender before returning a draft handle.
- Preserve edit/send/move/permanent-delete retirement when private mappings are evicted while queued, and flag failed Mail reads as tool execution errors with structured safe error codes.
- Exclude volatile folder message counts from Mail message-operation identity and revisions, while retaining mailbox-incarnation checks, and tolerate queued folder create/rename mapping eviction.

- Add shared MCP read projections, opaque handle storage, independent approval primitives, bounded staging/transports and explicit service registration infrastructure; service tools and runtime writes are supplied by dependent integration slices.
- Expose read-only Drive document and Photos upload routes, Mail Drafts discovery and saved-draft/move/deletion preflight methods, and detached Photos album revision/zone/parent/type metadata for integrations without initiating writes.
- Add cache-independent Photos album reads and typed-only correlated album creation/relation helpers; capability checks remain passive and shared or unsupported routes fail closed.
- Retain observed private PrimarySync zone identity with account/route binding so owned zone metadata can be distinguished from foreign/shared ownership without guessing account-to-owner mappings.
- Add optional `mcp` and `all` extras and the dependency-light `icloud-mcp` entry point, exposing offline local status (`icloud_status`) and capabilities (`icloud_capabilities`) only. No Apple account is authenticated automatically.
- Publish a supported compatibility and operational-guarantees guide, and enforce the agreed per-file combined line-and-branch coverage policy alongside the existing aggregate gate.
- Check released public compatibility contracts and installed runtime-only, CLI, and source-distribution packages offline, including declared minimum runtime dependencies.
- Validate standard Python 3.15 with the full offline suite and clean runtime-only and CLI package installation checks, retaining Python 3.10 support. CLI checks clear inherited Python environment overrides so checkout sources cannot hide a broken wheel.
- Add `CloudKitZoneNotFoundError`, raised when CloudKit reports `ZONE_NOT_FOUND` instead of the generic `CloudKitApiError`, so callers can treat a missing zone (e.g. Reminders not enabled on the account) as a valid account state; it derives from `CloudKitApiError` and keeps the same message and payload, so existing handlers that catch `CloudKitApiError` and look for `ZONE_NOT_FOUND` keep working. The Reminders, Notes, and Invites services re-raise it as `RemindersZoneNotFoundError`, `NotesZoneNotFoundError`, and `InvitesZoneNotFoundError`; each derives from the service's generic API error.
- Add a Photos error hierarchy following the same convention as the other CloudKit services: `PhotosAuthError`, `PhotosRateLimited`, `PhotosApiError`, and `PhotosZoneNotFoundError`, all deriving from `PhotosServiceException` (and therefore from `PyiCloudException`), exported from `pyicloud.services.photos`. Callers can catch `PhotosZoneNotFoundError` to treat a missing Photos zone as a valid account state; accessing `api.photos` does not raise it, but root-library operations such as indexing checks, queries, zone discovery, and writes can.

- Add explicitly confirmed, single-message permanent Mail deletion from the discovered Trash mailbox through `delete_permanently()` and `icloud mail delete-forever`, with fresh identity checks, exact destruction acknowledgements, target-only post-verification, and no automatic retries or mailbox purge.
- Add explicit reply and forward draft creation through the library and CLI, retaining validated parent/reference headers across edits and sending. Forward drafts preserve account-bound ordinary source attachments without reuploading them and explicitly report previous versions Apple retains on edit, without deleting or sending those versions. Recipients and complete body content remain explicit, and moved/changed sources are refused.
- Add explicitly confirmed sending of one saved Mail draft through `send_draft()` and `icloud mail send-draft`, with fresh identity/recipient/attachment checks, source-only acknowledgements, and no automatic retries or Undo Send delay. Submission acknowledgement does not confirm delivery.
- Add explicit Mail draft creation, full subject/body replacement, recoverable Trash discard, To/Cc/Bcc recipients, and account-bound ordinary attachments preserved by default during edits. Include verified senders, fresh identity checks, rotating-UID handles, bounded uploads, attachment remapping, UTF-8 inputs, private CLI state, explicit clear options, and no automatic write retries. Mail Drop uploads remain unsupported.
- Add experimental, read-only `icloud mail sync` for a one-shot folder-scoped metadata inventory on POSIX, with explicit private state storage, bounded requests, content-free summaries, and separate opt-ins for expired-history rebuilds and count-hint rescans. It neither downloads content nor modifies mail, and is not an atomic backup or watcher.
- Add read-only Mail sender discovery from authenticated account preferences, excluding inactive and disabled identities instead of inferring a sender from the Apple login address.
- Add explicit Mail folder creation, leaf renaming, and confirmed irreversible deletion through the library and CLI, with Unicode name encoding, fresh identity checks, collision/system-folder protection, and no automatic mutation retries. Empty-folder preflight is not atomic; new arrivals can race deletion.
- Add explicit single-message Mail moves through `MailService.move()` and `icloud mail move`, with fresh mailbox guards, mailbox-only patches, source-only acknowledgements, and no automatic retries. Trash/restore use explicit folder destinations; Junk, Drafts, labels, and nonzero-flag folders remain unsupported.
- Add explicit, size-bounded Mail Drop downloads through `MailService.mail_drop_attachment()` and `icloud mail download-maildrop`, using verified Apple capability URLs, isolated credential-free transport, mandatory content TLS verification, mailbox guards, and private non-overwriting output.
- Add explicit cursor enumeration of unread/flagged thread identities through `MailService.iter_filtered_threads()` and `icloud mail filter-threads`, with checked mailbox scope, typed metadata, empty terminal responses, and explicit failures on incomplete or non-progressing scans. Bounded thread digests and full-text search remain unchanged.
- Add original MIME/EML streaming with `MailService.raw_message()` and private, non-overwriting `icloud mail export-eml` downloads, preserving Apple's returned message bytes without reconstruction or new dependencies and checking mailbox identity around retrieval.
- Add `icloud mail get` for exact metadata-only lookup by message ID or folder-local UID, without scanning messages or fetching bodies.
- Add explicit single-message Mail read/unread and flag/unflag updates through `set_read()`, `set_flagged()`, and `icloud mail mark`, with fresh identity checks, targeted named-flag patches, typed acknowledgements, and distinct rejected/uncertain outcomes without automatic write retries.
- Add explicit folder-scoped Mail thread-member and unread/flagged individual-message UID pagination through `iter_thread_messages()`, `iter_filtered_messages()`, `icloud mail thread --all`, and `icloud mail filter-messages`, with checked scopes, empty-page exhaustion, and explicit request-budget failures. Existing bounded thread and grouped search behavior is unchanged; live scans are not atomic snapshots.
- Add exact folder-scoped Mail metadata lookup by message ID or UID, with mailbox UID-validity checks and explicit missing-message results.
- Add bounded, folder-scoped Mail thread expansion through `MailService.thread_messages()` and `icloud mail thread`, returning individual message metadata with explicit incomplete-result semantics and mailbox identity checks.
- Add bounded search across explicitly selected Mail folders, preserving per-folder thread identity and incomplete-result semantics through the library and `icloud mail search-folders`.
- Add versioned Mail message JSON export with metadata-only defaults, opt-in body data, and private non-overwriting output through `icloud mail export`.
- Add Mail snippets using advertised preview IDs and separate Unread/Flagged browser thread filters through the library and `icloud mail preview` / `icloud mail filter`, with mailbox identity checks and explicit bounded thread-group semantics.
- Add explicit `MailService.iter_messages()` UID-based mailbox enumeration and `icloud mail list --all`, with mailbox identity checks, validated paging boundaries, and explicit failure on incomplete scans. Default message listing and search remain bounded; enumeration is not an atomic snapshot or synchronization API.
- Add read-only `icloud mail` commands for folders, bounded message listings and thread-grouped search, body data, and attachment downloads to explicit non-overwriting paths.
- Add experimental `PyiCloudService.mail` reads for folders, bounded message and thread-grouped search results, body retrieval without marking messages read, and context-managed attachment streaming. Supported Mail writes, including folder mutations, are separate explicit operations; permanent single-message deletion remains unsupported. Confirmed folder deletion is irreversible and may remove contained messages.
- Add `InvitesService.create_event()` to create unpublished hosted events with a share, validate inputs before writes, and report partial creation failures with best-effort cleanup of the newly created zone (#431).
- Add experimental `InvitesService.invite_via_link()` for creating participant-specific one-time-link invitations to hosted events, with a typed guest/link result, current share tags, and explicit uncertain-outcome errors (#433).
- Add `InvitesService.publish(event, published=True)` to publish or unpublish a hosted event, updating EventDetails and its share atomically with the required encryption marker (#432).

### Tests

- Cover Notes table insertion after deletion on both axes, retained marker
  tombstones and cell identities, and fail-closed resize guards.

- Bind explicit session mocks in Photos tests to avoid Pylint `no-member` errors on dynamically inferred mock attributes.

- Add synthetic ordinary Mail draft-upload, attachment-reference, and attachment-remapping fixtures with strict offline protocol validation. These do not enable attachment uploads or sending by themselves.
- Add offline Mail attachment regression coverage for interrupted and invalidly encoded streams, zero-byte downloads, opaque remote filenames, and MIME-type mismatches through the real service and CLI file writer.
- Harden a private Mail date-search pagination candidate with offline cases for timestamp ties, saturated boundary buckets, concurrent changes, identity failures, and request budgets. This does not add public search pagination or infer boundary completeness from short responses.

### Documentation

- Explain that Notes table resizing can reject unsupported object-replica clocks
  and requires re-reading or re-creating the table rather than blind retries.

- Clarify the separate ordinary-attachment and Mail Drop download paths and capability redaction in serialized metadata.
- Document the observed iCloud Mail HTTP protocol research and capture limitations.
- Reconcile the Invites design document with the shipped reads, CLI, RSVP image downloads, and cancellation support; document the entitlement flow and remaining owner-write limitations (#434).

## [2026.10.1] - 2026-10-15

### Changed

- Publish pushes to `main` to TestPyPI using the `test` GitHub environment, alongside prereleases; stable releases continue to publish to PyPI
- **Breaking:** `RecurrenceFrequency` is now zero-based (`DAILY=0` ... `YEARLY=3`) to mirror Apple's wire encoding, so `int(frequency)` is the value stored in `RecurrenceRule.Frequency` and the value read back (#419)

### Added

- Add service and component labels, issue form selection, and automatic classification of issues and pull requests (#428)
- Add `--one-factor` to `icloud devices` `list`, `show`, `sound`, `message`, `lost-mode` and `export` for a password-only Find My sign-in that skips the two-factor prompt. The session lives for that one command only — its cookies go to a temporary directory that is removed when the command exits, so the stored session is never touched — and `devices erase` deliberately still requires a full session (#358)
- Accept an optional `event` in `PyiCloudService.confirm_security_key()` so callers can stop waiting for a security key touch
- Add `RemindersService.set_early_reminders()` for the "Early Reminder" setting (hours/days before the due date), stored in the reminder record's `DueDateDeltaAlertsData` field; the payload's account identifier is taken from an existing app-written payload or, by default, the signed-in account's directory id. `Reminder` now carries `early_reminders` (#419)
- Add `RemindersService.set_urgent()` for Urgent presentation alarms (iOS 26.2+), with a generic CloudKit asset upload (`assets/upload` token request plus content upload) shared by the container client; `Reminder` now carries `urgent` (#419)
- Add `icloud reminders update --early-reminder` / `--clear-early-reminders` and `--urgent/--not-urgent` options (#419)

### Fixed

- Raise a `PyiCloudException` from `PyiCloudService.confirm_security_key()` instead of leaking a non-pyiCloud error: `PyiCloudSecurityKeyTimeoutException` when the wait is aborted through the cancel event, and `PyiCloudSecurityKeyException` for a missing FIDO2 device or any other failure of the security key ceremony (the fido2 error, where there is one, is chained as `__cause__`)
- Write Reminder title and notes changes as CRDT edits on top of the server document, so Apple devices show them instead of keeping (and later restoring) the old text, and bump the field resolution counters instead of resetting them (#421). A title or notes text is only written when the caller changed it since the reminder was read, so updating another field on an older object no longer reverts a text edited on a device
- Edit title and notes documents that are wrapped in a bare CloudKit `Version`, as well as those in a `Document`, and raise on a stored copy whose structure cannot be edited instead of replacing it
- Reminders recurrence rules now map to the correct frequency on the wire: a weekly rule was stored (and shown in the app) as monthly, and a daily rule could not be created at all (#419)
- An explicit `RecurrenceFrequency.DAILY` is no longer dropped by `update_recurrence_rule()` in favour of the rule's current frequency (#419)
- Store a time zone with timed Reminder due dates created without `time_zone` (the `ZoneInfo` name, or `UTC` for naive and UTC values), so Apple devices no longer show the UTC clock time as local time; a reminder created from a naive or UTC due date now displays at its true local time rather than the literal clock time. `update()` fills in the zone of a `ZoneInfo` due date (#422)

## [2026.10.0] - 2026-10-12

### Added

- Add `InvitesService.cancel()` to cancel or reinstate an Invites event you host (#355)
- Expose guest photos attached to an Invites RSVP through `InvitesService.rsvp_image()` (#349)
- Add an opt-in `--probe` layer to `icloud doctor` that calls each service once to catch withdrawn endpoints (#347)
- Add an `icloud invites` command group for listing, showing, and resolving Invites events (#346)

### Fixed

- Derive the Invites, Notes, Reminders, and CloudKit error hierarchies from `PyiCloudException` so a single `except PyiCloudException` catches them (#415)
- Read Invites RSVPs and one-time link guests for events you own through the zone changes feed instead of a per-zone query Apple rejects (#352)
- Surface CloudKit per-record modify failures with Apple's error code and reason instead of discarding them (#354)
- Reject advertised service endpoints that do not use HTTPS (#401)
- Refuse Reminder updates after a text document fails to decode (#400)
- Correct Calendar end-date minutes remaining until midnight (#399)
- List nested Notes folders from the zone change feed (#398)
- Preserve Find My authentication cookies when loading a session (#397)
- Address shared-folder downloads using the document owner (#396)
- Preserve duplicated Photos assets that share a master (#395)
- Keep GPS fresh via locating monitor refreshes in Find My iPhone (#390)
- Accept SMS codes Apple validates with a 409 (#389)
- Parse Date alarm triggers in Reminders instead of dropping them (#392)
- Do not report an unreachable iCloud as a failed login (#357)
- Make rich optional so the core install imports cleanly (#369)
- Translate transport errors from the Invites public-scope endpoint and preserve Retry-After (#345)

### Refactored

- Reduce cognitive complexity and fix code smells (#409)
- Resolve SonarQube complexity and exception-test findings (#410)
- Resolve open SonarQube findings (S5713, S8513, S3776, S107, S2083) (#411)

### Changed

- Update package name to pyicloud
- Rename the Find My `monitor_locate` option to `locate` (it now also gates the construction fetch), treat `refresh_interval=None` as "no monitor", and start that monitor from the `icloud` CLI only for `devices list --refresh-interval` (#347) and add allowScripts configuration

### Documentation

- Split the monolithic README into focused guides and per-service docs under `docs/`, leaving a slim landing page
- Publish the docs and a generated API reference to Read the Docs via MkDocs, mkdocstrings, and a `.readthedocs.yaml`

### Features

- Update @opencode/cli version and clean up setup script

### Tests

- Raise branch coverage above 90% for all source files (#394, #406)
- Drop coverage pragmas and cover the exposed branches (#408)
- Isolate filesystem access behind a sanctioned load_fixture helper (#407)

### Misc

- Various dependency and infrastructure updates

## [2.7.0] - 2026-08-26

### Added

- Identify withdrawn endpoints instead of a generic response error (#334)
- Add an inventory of the webservices the library depends on (#335)
- Add `icloud doctor` CLI command for read-only service diagnostics (#336)
- Make family device polling delay and max retries configurable (#326)
- Support minimal (paused) 2FA auth for Find My operations (#325)
- Expose `deleted` on RemindersList (#319)

### Fixed

- Resolve SonarCloud findings on main (#340, #344)
- Port Photos uploads to Apple's photosupload endpoint (#331)
- Request PCS access so encrypted fields decode for Reminders (#317)
- Raise PyiCloudPCSTimeoutException when PCS retries are exhausted (#343)
- Request PCS access so encrypted fields decode for Notes (#318)
- Report an advertised webservice with no url as unavailable (#337)
- Read the shared scope zone by zone in invites (#339)
- Refresh webservices after token authentication (#332)
- Parse Apple's date arrays into datetimes for Calendar (#320)
- Handle Apple authenticationType key in 409 2FA responses (#323)
- Handle nested JSON boot context and auth-state wipe during SRP 2FA (#322)
- Declare CRDT lengths in UTF-16 code units, not codepoints for Reminders (#304)
- Fix China mainland auth endpoints and 2FA fallback (#285)
- Adjust Dependabot pip updates to only widen requirements when needed (#291)

### Changed

- Refactor setup/startup scripts: set -e + pipefail, opt-in trace (#327)
- Strict-mode cleanup (mypy/pylint) with SonarQube noqa suppressions (#321)

### Dependencies

- Bump actions/checkout from 4 to 7 (#329)
- Bump actions/setup-node from 4 to 7 (#328)
- Bump actions/setup-python from 5 to 7 (#330)
- Bump github/codeql-action/analyze/init from 4.36.2 to 4.37.8 (#314, #315)
- Bump actions/setup-python from 6 to 7 (#299)
- Update setuptools requirement from <82.1,>=77.0 to >=77.0,<84.1 (#309)
- Update ruff requirement from >=0.15.15 to >=0.15.20 (#280, #287)
- Bump ghcr.io/devcontainers/features/docker-in-docker from 3.1.0 to 4.0.0 (#286)
- Bump actions/checkout from 6 to 7 (#284)

### Contributors

@FezVrasta, @hackermengzhi, @MrJarnould, @timlaing, @YoraiLevi, [@copilot-swe-agent[bot]], [@dependabot[bot]], Cherry, @claude, @Copilot

## [2.6.5] - 2026-06-09

### Features

- Add additional video media versions for thumbnails and medium images (#277)

### Dependencies

- Update srp requirement from >=1.0.21 to >=1.0.22 (#271)
- Update pydantic requirement from <3,>=2.12 to >=2.13.4,<3 (#270)
- Bump actions/github-script from 8 to 9 (#275)
- Bump github/codeql-action from 4.36.0 to 4.36.2 (#278)
- Update click requirement from >=8.1.8 to >=8.4.1 (#273)
- Update isort requirement from >=5.11.5 to >=8.0.1 (#272)
- Update ruff requirement from >=0.15.14 to >=0.15.15 (#274)

## [2.6.4] - 2026-05-19

### Fixed

- Fix invalid credentials handling in response from iCloud (#269)
- Fix Service Unavailable error when logging in (#266)
- Handle preexisting session state better (#265)

### Dependencies

- Bump github/codeql-action from 4.28.20 to 4.36.0 (#264)
- Update pydantic requirement from <3,>=2.11 to >=2.12,<3 (#261)
- Update tzlocal requirement from >=5.3.1 to >=5.3.2 (#262)
- Update ruff requirement from >=0.15.9 to >=0.15.14 (#263)
- Bump actions/setup-python from 5.6.0 to 6.0.0 (#260)
- Bump actions/github-script from 7.0.1 to 8.0.0 (#259)
- Bump github/codeql-action from 4.28.17 to 4.28.20 (#258)
- Bump actions/checkout from 5.0.0 to 6.0.0 (#257)

## [2.6.3] - 2026-05-16

### Fixed

- Fix for Chinese mainland auth (#254)

## [2.6.2] - 2026-05-15

### Fixed

- Add missing test dependency for China mainland server test (#253)

## [2.6.1] - 2026-05-14

### Fixed

- Fix China mainland server detection (#252)

## [2.6.0] - 2026-05-14

### Added

- Add China mainland server support (#248)

### Dependencies

- Bump srp from 1.0.21 to 1.0.22 (#250)
- Bump ruff from >=0.15.9 to >=0.15.10 (#249)

## [2.6.0b0] - 2026-05-13

_Pre-release for testing China mainland support_

## [2.5.0] - 2026-04-30

### Added

- Add support for trusted device authentication with code delivery (#244)

### Fixed

- Fix and improve handling of 2FA scenarios (#243)
- Fix calendar service timezone handling (#236)

### Dependencies

- Bump github/codeql-action from 4.28.5 to 4.28.17 (#242, #241, #238)
- Bump ruff from >=0.15.3 to >=0.15.9 (#240, #239, #237)
- Bump pydantic from >=2.10.6 to >=2.11,<3 (#235)
- Bump tzlocal from >=5.3 to >=5.3.1 (#234)
- Bump actions/checkout from 4.2.2 to 5.0.0 (#233)
- Bump pytest from >=8.3.4 to >=8.4.1 (#232)

## [2.4.1] - 2026-03-26

### Fixed

- Fix HSA2 authentication flow for 2FA (#229)
- Fix calendar event parsing for all-day events (#228)

### Dependencies

- Bump ruff from >=0.15.1 to >=0.15.3 (#227)
- Bump click from >=8.1.8 to >=8.2.0 (#226)

## [2.4.0] - 2026-03-05

### Added

- Add Notes service (#219)
- Add Reminders service (#218)

### Fixed

- Fix Find My authentication and location refresh (#221)
- Fix Drive file download for shared items (#220)

### Dependencies

- Bump ruff from >=0.11.5 to >=0.15.1 (#217, #216)
- Bump pytest-cov from >=6.1.1 to >=6.2.1 (#215)
- Bump pydantic from >=2.10.6 to >=2.11.7 (#214)

## [2.3.0] - 2026-02-22

### Added

- Add support for iCloud Keychain and authentication tokens (#209)

### Fixed

- Fix Photos album handling (#208)
- Fix Drive upload issues (#207)

## [2.2.0] - 2026-02-08

### Added

- Add Calendar service (#205)

### Fixed

- Improve error handling for authentication failures (#204)

## [2.1.0] - 2026-01-25

### Added

- Add Find My iPhone service (#201)
- Add support for 2FA via SMS and email (#200)

### Fixed

- Fix session persistence (#199)

## [2.0.2] - 2025-12-15

### Fixed

- Bug fixes and stability improvements

## [2.0.0b6] - 2025-11-20

### Changed

- Beta release for v2.0.0
