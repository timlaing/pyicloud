# Photo Library

[← Back to the documentation index](../index.md)

You can access the iCloud Photo Library through the `photos` property.

The public Photos classes remain in `pyicloud.services.photos.service` with
package re-exports unchanged. The private `queries` module owns typed query
construction and raw request serialization, including zone owner, projections
and continuation markers. Libraries and albums still own caches and request
ordering; materialization remains in `materialize`. These internal module
boundaries are not additional public import guarantees.

## Photos CLI

The Photos CLI is split into browse commands and sync commands:

- `icloud photos libraries`, `albums`, `list`, `get`, `changes`, and `sync-cursor`
  are read-focused inspection commands.
- `icloud photos sync` and `icloud photos watch` are the modern replacement path
  for `icloud_photos_downloader`.

The CloudKit-backed browse/sync path targets the private iCloud Photos library
and Shared Library zones discovered as `shared:<zoneName>` keys. Shared Albums
/ shared streams remain available through the shared-stream module in the
Photos package.

Current scope:

- private-library browsing, download, sync, watch, and mutation flows use the
  modern CloudKit-backed Photos service
- Shared Library CloudKit reads are exposed through `photos libraries` as
  `shared:<zoneName>` keys and are supported by `list`, `get`, `download`,
  `changes`, `sync-cursor`, `sync`, and `watch`
- Shared Library album filters are currently limited to the captured, tested
  smart albums `Library` and `Favorites`
- Shared Albums / shared streams continue to use the shared-stream module
  under the `shared` library key
- Custom albums in the private library list only the personal-library assets
  exposed by the private CloudKit album index, even if the native Photos app
  shows Shared Library assets in the same album. This matches the tested
  Personal Library view on iCloud.com, where custom albums are unsupported
  in the Shared Library and Both Libraries views. Mixed-library album
  enumeration is not supported. Use the Shared Library scope independently to
  browse and download shared assets; do not treat a private album sync as a
  complete backup of a mixed-library album.

Support matrix:

- Private library `root`: full browse/download/sync/watch surface plus the
  implemented private-library mutations
- Shared Library `shared:<zoneName>`: library-scoped reads plus `Library` /
  `Favorites` album filters, `sync-cursor`, `sync`, `watch`, and
  favorite/unfavorite mutations
- Legacy Shared Albums `shared`: old shared-stream adapter only, not a valid
  CloudKit browse/sync target

Typical browse and sync examples:

```console
icloud photos libraries --username jappleseed@apple.com
icloud photos albums --username jappleseed@apple.com
icloud photos list --album Screenshots --limit 20 --username jappleseed@apple.com
icloud photos list --library 'shared:<zoneName>' --limit 20 --username jappleseed@apple.com
icloud photos list --library 'shared:<zoneName>' --album Favorites --limit 20 --username jappleseed@apple.com
icloud photos list --album Favorites --since 2025-06-01 --until 2025-08-31 --username jappleseed@apple.com
icloud photos get photo-id-123 --format json --username jappleseed@apple.com
icloud photos get photo-id-123 --library 'shared:<zoneName>' --format json --username jappleseed@apple.com
icloud photos sync --directory ./downloads --recent 30 --folder-structure '{:%Y/%m}' --username jappleseed@apple.com
icloud photos sync --library 'shared:<zoneName>' --directory ./shared-downloads --username jappleseed@apple.com
icloud photos sync --directory ./downloads --album Favorites --size original --live-photo-size medium --username jappleseed@apple.com
icloud photos watch --directory ./downloads --recent 1 --interval 300 --username jappleseed@apple.com
icloud photos watch --library 'shared:<zoneName>' --directory ./shared-downloads --interval 300 --username jappleseed@apple.com
icloud photos changes --since '<sync-cursor>' --limit 100 --username jappleseed@apple.com
icloud photos changes --library 'shared:<zoneName>' --since '<sync-cursor>' --limit 100 --username jappleseed@apple.com
icloud photos sync-cursor --username jappleseed@apple.com
icloud photos sync-cursor --library 'shared:<zoneName>' --username jappleseed@apple.com
```

Library-key notes:

- `root` is the private iCloud Photos library
- `shared:<zoneName>` is a CloudKit-backed Shared Library zone
- `shared` is the Shared Albums / shared-stream module and is not a
  drop-in substitute for CloudKit library reads, `sync-cursor`, `sync`, or
  `watch`

`list` accepts `--since` and `--until` to keep photos captured in a date range.
Both take an ISO date or datetime: `--since` is inclusive, a bare `--until` date
includes that whole day, and dates without a time zone use local time.

In Python, `album.photos_between(start, end)` yields the photos captured from
`start` (inclusive) to `end` (exclusive); either bound may be `None`. Albums
indexed by capture date, such as `Library`, `Favorites` and user albums, find
the range with a binary search over the index, so a few days out of a large
library cost a handful of requests:

```python
from datetime import date

favorites = api.photos.albums["Favorites"]
for photo in favorites.photos_between(date(2025, 6, 1), date(2025, 9, 1)):
    print(photo.asset_date, photo.filename)
```

`sync` and `watch` support downloader-style options such as `--recent`,
`--until-found`, repeatable `--album`, `--folder-structure`, `--size`,
`--live-photo-size`, `--skip-videos`, `--skip-live-photos`, `--align-raw`,
`--xmp-sidecar`, `--set-exif-datetime`, `--only-print-filenames`, `--dry-run`,
`--auto-delete`, and `--keep-icloud-recent-days`.

Live Photo companion resources can be recognized even when their file type
is missing. The Python asset properties `has_live_photo_components` and
`has_unarchived_components` report companion video metadata and alternate
originals or adjustment sidecars indicated by the master record. The
`recorded_asset_date` and `recorded_added_date` properties return `None` when
their timestamps are unavailable.

### Safe sync and retention

Sync requires a unique live zone for the requested owner. Duplicate matching
zones cannot supply a sync token. Private cleanup keeps local files when
account-bound owner discovery is unavailable, or a cleanup record or its master
reference omits or contradicts the verified zone identity.
Changing the observed owner resets removal confirmation.

Private `--auto-delete` requires two consecutive complete, unfiltered cleanup
runs with the same deleted asset revision. The first reports
`awaiting-second-scan`. Previews never advance this count. Recently Deleted,
the zone change feed and a fresh lookup must agree. Hidden assets and masters
still referenced by another active asset are protected. A full change scan can
take time on large libraries. If the record expires before confirmation, the
local copy stays in place.

Both deletion options are off by default. Keep them off for an independent
backup. Do not combine `--auto-delete` with `--keep-icloud-recent-days`.
Local cleanup requires `--library root` and rejects `--album`, `--recent`,
`--until-found`, `--skip-videos`, and `--skip-live-photos`. Neither deletion
policy can be combined with `--only-print-filenames`; use `--dry-run` to
preview potential removals without changing the library, files, or state.
Invalid combinations are rejected before authentication or state access.

- Remote retention waits for a complete scan and rechecks the library token
  before each removal. A changed token, including one caused by an earlier
  removal, defers remaining candidates until another run. A missing token also
  blocks removal. Look for `unstable-inventory` in the sync result.
- Sync tracks both the resource fingerprint and file checksum. A conflicting
  checksum blocks remote retention. Older manifests are rescanned and saved
  bytes are compared with a fresh download when a checksum first appears.
- Remote retention requires a known capture date, a nonempty download of the
  declared size and verification of the saved bytes. It is restricted to the
  private library, original renditions and complete Live Photos. Assets with
  alternate originals or adjustment sidecars, and runs using EXIF rewriting,
  are retained remotely, including when companion or alternate-resource
  metadata indicates a component whose download is unavailable. CloudKit
  fingerprints are used as resource revision metadata. Without a fingerprint,
  an existing resource is compared to the downloaded bytes during inventory
  processing. The fingerprint algorithm has not been established, so size
  checks and local digests cannot independently prove server-side authenticity.
  Retention requires hard-link publication support and a filesystem that can
  flush the archive and directory entries.
- The manifest binds to the account and records both downloaded and local
  SHA-256 digests. The destination-wide path registry
  (`.pyicloud-state/paths.sqlite3`) records ownership, file identity and
  persistent archive protection. Case and Unicode-equivalent paths are
  reserved conservatively even on case-sensitive filesystems. Previously
  archived assets remain protected from automatic local cleanup, including
  across sync targets, policy changes and ambiguous deletion responses.
- Local cleanup requires an unfiltered private-library inventory and explicit
  remote deletion confirmed by a fresh lookup and a change page matching the requested
  zone, including its owner and type. Hidden, absent or unresolved records alone do not
  authorize cleanup. Cleanup checks every tracked resource of an asset before
  moving any of them. A missing, changed, archived, edited, linked or unverified
  member protects the entire group, including both halves of a Live Photo.
  Adjacent XMP files also protect the group; sidecar removal is not automated. Cleanup stages the whole verified group in a private
  directory under `.pyicloud-state/cleanup-pending` and verifies it again
  before removing the manifest claims and permanently deleting the staged
  files. An ordinary move failure restores detached files without replacing
  a competing arrival. An interruption, conflicting restoration, or uncertain
  database commit may leave files and a receipt in that directory. Sync refuses
  to continue while a pending receipt exists. Inspect the receipt, original
  paths, staged files and both manifests before manually reconciling the
  transaction; do not delete the pending directory to bypass this safeguard.
  Older interrupted versions may have left `.pyicloud-quarantine-*` files in
  the original directory. Preserve those files until inspected as well.
- Existing media files are never replaced during sync. Modified or conflicting
  files are preserved and new copies receive alternate names. Existing XMP
  sidecars are preserved unless they are unchanged, verified owned exports.
  With `--xmp-sidecar`, remote retention requires a regular sidecar matching
  the current XML export byte for byte. Unresolved stale or edited sidecars
  and unreadable source metadata block deletion (`unverified-xmp`). Back up your edits and move
  the sidecar aside to allow regeneration on the next run. EXIF edits are
  staged before publication. A failed sidecar write leaves the media and
  manifest in place so a later run can retry the metadata without duplicating
  the download. Keep the unmodified originals for archival use.
- If an album yields a different number of distinct assets than its reported
  count, sync reports `incomplete-album-scan`, keeps downloaded files, skips
  cleanup and retries on the next run. Remote retention buffers the asset
  listing in memory before processing it. The first run after upgrading
  rechecks older cursors without discarding verified media.
- Preview results show `would-delete` actions. Remote actions are conditional
  on verification at execution time. Preview does not download media, record
  completion or create SQLite journal files. If state contains pending WAL
  changes, wait for the writer to close or recover the state with a
  non-destructive sync before retrying the preview.
- Existing state databases are migrated automatically. Legacy files without
  verified provenance or a destination ownership claim remain protected from
  automatic cleanup and may be downloaded again under alternate names during
  retention. Back up files and state together before upgrading.

Use a separate destination per account and target. Moving a destination
changes its state key. The previous database will not automatically be
selected at the new location. Sync writers using the same destination are
serialized by a local SQLite lock database in `.pyicloud-state`. Preserve
the entire state directory, including the path registry, even when using
`--state-dir` elsewhere. Do not remove the lock while sync is running.

These safeguards coordinate Pyicloud writers, not arbitrary external programs.
Do not modify, move or remove archive files while retention is running. An
independent backup and verification of the full library are still essential.
The client cannot guarantee server-side deletion semantics or atomicity across
a local filesystem and iCloud.

### Metadata sidecar refresh

Sync reports metadata separately from downloaded media. A newly generated sidecar
is exported, an equal file is current, and a missing or outdated owned sidecar
is created or refreshed. Preview reports the proposed metadata work without
writing files. An outdated sidecar is replaced only if its recorded account,
zone, asset, rendition, path, byte digest and exact file identity still match.
Older untracked exports and locally edited or replaced files are never adopted
or overwritten merely because their names match. Missing or unreadable source
metadata and conflicting local sidecars leave sync incomplete, prevent the
affected asset from counting towards `--until-found`, and do not authorize
remote deletion. Refresh never widens the original file's permissions.

A refresh uses the destination's journalled file move and exclusive publication.
If interrupted in an uncertain state, inspect the pending receipt before retrying;
the writer lock refuses further sync until reconciliation. Filesystems without
hard links may create new sidecars but cannot refresh an existing one safely.
An uncertain exclusive creation leaves the unclaimed file for inspection.
Adjacent sidecars still protect the entire asset group from automatic local cleanup.
The `exported_count` counts newly created and refreshed metadata files;
current and conflicting sidecars appear as skipped items, independently of media.

## Migrating from `icloud_photos_downloader`

If you currently use `icloudpd`, the equivalent workflow in `pyicloud` is:

- Authenticate once with `icloud auth login`, then run `icloud photos sync` or
  `icloud photos watch`.
- Use `icloud photos sync` for one-shot materialization into a local directory.
- Use `icloud photos watch` for repeated polling with the same sync options.
- For private-library downloader workflows, `sync` and `watch` are the intended
  replacement path. Shared streams remain a separate surface.

Three options need special attention when migrating.

- `icloudpd --recent N` selects the latest N assets. PyiCloud's `--recent N`
  selects assets added within the past N **days**.
- `--until-found N` counts consecutive assets with all requested media already
  current. A Live Photo counts once. Repairing either component resets the
  count. Use a full scan to find gaps beyond the stopping point.
- `icloudpd --skip-live-photos` omits the video companion. PyiCloud's
  `--skip-live-photos` omits the entire pair. Use `--skip-videos` to keep
  the still image if you also want to exclude standalone videos.

Common option mappings:

- `icloudpd --directory DIR` -> `icloud photos sync --directory DIR`
- `icloudpd --album NAME` -> `icloud photos sync --album NAME`
- `icloudpd --folder-structure FORMAT` -> `icloud photos sync --folder-structure FORMAT`
- `icloudpd --size SIZE` -> `icloud photos sync --size SIZE`
- `icloudpd --live-photo-size SIZE` -> `icloud photos sync --live-photo-size SIZE`
- `icloudpd --skip-videos` -> `icloud photos sync --skip-videos`
- `icloudpd --align-raw MODE` -> `icloud photos sync --align-raw MODE`
- `icloudpd --xmp-sidecar` -> `icloud photos sync --xmp-sidecar`
- `icloudpd --set-exif-datetime` -> `icloud photos sync --set-exif-datetime`
- `icloudpd --auto-delete` -> `icloud photos sync --auto-delete`
- `icloudpd --only-print-filenames` -> `icloud photos sync --only-print-filenames`
- `icloudpd --watch-with-interval SECONDS` -> `icloud photos watch --interval SECONDS`

Unlike `icloudpd`, authentication and session management stay under
`icloud auth ...`; the Photos commands do not reimplement separate auth flags.

```pycon
>>> api.photos.all
<PhotoAlbum: 'All Photos'>
```

Individual albums are available through the `albums` property:

```pycon
>>> api.photos.albums["Screenshots"]
<PhotoAlbum: 'Screenshots'>
```

To delete an individual album, call the `delete` method.

```pycon
>>> api.photos.albums["MyAlbum"]
<PhotoAlbum: 'MyAlbum'>
>>> api.photos.albums["MyAlbum"].delete()
True
```

Shared streams are still available separately:

```pycon
>>> api.photos.shared_streams
<AlbumContainer: ...>
```

Those shared-stream albums continue to use the shared-stream module, even though the
private-library path is now CloudKit-backed.

Which you can iterate to access the photo assets. The "All Photos"
album is sorted by `added_date` so the most recently added
photos are returned first. All other albums are sorted by
`asset_date` (which represents the exif date) :

```pycon
>>> for photo in api.photos.albums['Screenshots']:
        print(photo, photo.filename)
<PhotoAsset: id=AVbLPCGkp798nTb9KZozCXtO7jds> IMG_6045.JPG
```

To download a photo, use the `download` method, which will return a raw stream:

```python
photo = next(iter(api.photos.albums["Screenshots"]), None)
with open(photo.filename, "wb") as opened_file:
    opened_file.write(photo.download())
```

Information about each version can be accessed through the `versions`
property:

```pycon
>>> photo.versions.keys()
['medium', 'original', 'thumb']
```

To download a specific version of the photo asset, pass the version to
`download()`:

```python
with open(photo.versions["thumb"]["filename"], "wb") as thumb_file:
    thumb_file.write(photo.download("thumb"))
```

To upload a photo use the `upload` method. You can upload directly through an
album object, or use the top-level `api.photos.upload(...)` helper to target
the root library or a named album. Uploads to a specific album will also appear
automatically in your `All Photos` library. Each form returns the uploaded
PhotoAsset for further information, or `None` if iCloud has not finished
indexing it in time (see the note below).

```python
api.photos.upload(file_path)
api.photos.upload(file_path, album="Screenshots")
```

```python
api.photos.albums["Screenshots"].upload(file_path)
```

```pycon
>>> album = api.photos.albums["Screenshots"]
>>> album
<PhotoAlbum: 'Screenshots'>
>>> album.upload("./my_test_image.jpg")
<PhotoAsset: id=AVbLPCGkp798nTb9KZozCXtO7jdQ> my_test_image.jpg
>>> api.photos.upload("./my_test_image.jpg", album="Screenshots")
<PhotoAsset: id=AVbLPCGkp798nTb9KZozCXtO7jdQ> my_test_image.jpg
```

Note: Only limited media types are accepted; iCloud's own web uploader declares
`.jpeg`, `.jpg`, and `image/jpeg`. An unsupported file is rejected with HTTP 415
and raises a `PhotosApiError` naming the status.

Uploads run against Apple's `photosupload` webservice, which replaced the
withdrawn `uploadimagews` endpoint. The host is read from the account's
webservice list at login; on the rare account that does not publish it, uploads
raise "Photos uploads are not configured" while every other Photos feature keeps
working.

Registering an upload and being able to read it back are separate steps: iCloud
indexes a new asset a few seconds after it is stored, so `upload()` retries the
lookup until the asset is available before returning it. Against a live account
this took 14-20 seconds. Uploading a file iCloud already holds returns the
**existing** asset rather than raising, and resolves immediately.

If indexing has not finished within the 60-second budget, `upload()` returns
`None`. The file is stored in iCloud regardless and appears once indexing
completes, so treat `None` as "uploaded, not yet readable" rather than as a
failure. Both the budget and the retry interval are configurable:

```python
api = PyiCloudService(
    "jappleseed@apple.com",
    "password",
    upload_hydration_timeout=120.0,  # optional, default 60
    upload_hydration_interval=5.0,  # optional, default 2
)
```

To delete a photo, use the `delete` method on the PhotoAsset. It returns a bool indicating success.

```pycon
>>> photo = api.photos.albums["Screenshots"][0]
>>> photo
<PhotoAsset: id=AVbLPCGkp798nTb9KZozCXtO7jds> IMG_6045.JPG
>>> photo.delete()
True
```

To add an existing photo to an album, use the `add_photo` method, which will link the PhotoAsset to the requested album.
It returns a bool indicating success.

```python
api.photos.albums["Screenshots"].add_photo(photo_asset)
```

```pycon
>>> photo = api.photos.albums["Screenshots"][0]
>>> photo
<PhotoAsset: id=AVbLPCGkp798nTb9KZozCXtO7jds> IMG_6045.JPG
>>> my_album = api.photos.albums["MyAlbum"]
>>> my_album
<PhotoAlbum: 'MyAlbum'>
>>> my_album.add_photo(photo)
True
```

### Shared albums

Shared albums created on iOS 18 / macOS 15 or later are CloudKit zones named
`SharedCollection-<UUID>`. They appear in `api.photos.libraries` with the
`shared-album` scope, and their `title` comes from the album's share record.
Their `all` album lists the album's photos.

To add photos that are already in iCloud Photos, from the private library or
the Shared Library, call `add_photos` on the shared album. iCloud copies the
assets server-side, as the iCloud Photos web client does, so nothing is
uploaded again; the call waits for the copy jobs and then posts the batch to
the album's activity. It returns one `PhotosCopyJobStatus` per source library and raises
`PhotosApiError` (usually `PhotosSharedAlbumCopyError`) if a job does not
finish within `timeout` seconds (120 by default), or fails without its photos
reaching the album. The timeout is shared across the whole batch, not per
source library. iCloud can report a job `FAILED` (`ATOMIC_ERROR`) after
copying every photo to an album with several participants, so a failed job is
checked against the album.

A failed call may have already copied some or all of the photos and may have
created the album's activity post, so retrying blindly starts a new batch and
can add a duplicate post. The raised error carries `batch_id`, the completed
job `statuses` and the `copied` asset ids; pass `batch_id` back to
`add_photos(..., batch_id=...)` to resume the same batch: already copied
assets are skipped and an existing post is not created twice.

```pycon
>>> album = next(
...     lib
...     for lib in api.photos.libraries.values()
...     if lib.scope == "shared-album" and lib.title == "Holidays"
... )
>>> photo = api.photos.all[0]
>>> album.add_photos([photo])
[PhotosCopyJobStatus(jobID='…', status='COMPLETED', itemsProcessed=3, …)]
```

From the CLI, name the album by its title and the photos by their ids:

```console
icloud photos add-to-shared-album photo-id-123 photo-id-456 --shared-album Holidays --username jappleseed@apple.com
icloud photos add-to-shared-album photo-id-789 --library 'shared:<zoneName>' --shared-album Holidays --username jappleseed@apple.com
```

Older shared albums, still served by the shared-stream module under the
`shared` key, are not supported by `add_photos`.

## Errors

Photo and video downloads use temporary CloudKit asset URLs. When a download
from a CloudKit-backed library returns HTTP 410, the service looks up the
original records in that library and retries once with a fresh URL, provided
that the resource metadata is unchanged. If the record or URL is unavailable,
the service raises `PhotosApiError` rather than assuming Apple removed the API.
Legacy Shared Albums are not covered by this recovery path.

Photos transport and API failures derive from `PhotosServiceException`, which
itself derives from `PyiCloudException`, so a single `except PyiCloudException`
block still catches everything:

- `PhotosAuthError` — authentication or entitlement problems (HTTP 401/403).
- `PhotosRateLimited` — HTTP 429; carries `retry_after` in seconds when Apple
  sends a `Retry-After` header.
- `PhotosApiError` — the catch-all API failure; carries the response `payload`
  when one is available.
- `PhotosZoneNotFoundError` — Apple reported the requested Photos zone as
  missing (`ZONE_NOT_FOUND`). It derives from `PhotosApiError` and carries the
  zone name in `zone_name`. It reaches the caller when the Photos service's
  root library is accessed (the indexing-state check) as well as from later
  queries, zone discovery, and writes.

```python
from pyicloud.exceptions import PyiCloudException
from pyicloud.services.photos import PhotosZoneNotFoundError

try:
    photos = api.photos
    library = photos.libraries["root"]
    lists = photos.albums
except PhotosZoneNotFoundError:
    print("Photos is not available for this account")
except PyiCloudException as err:
    print(f"Photos failed: {err}")
```

## Integration metadata and correlated mutations

`PhotoAlbum.record_change_tag`, `zone_id`, `parent_id` and `object_type` expose
observed identity metadata without requests or approval. Zone mappings are detached;
missing revisions remain unknown. `PhotoLibrary.server_albums()` reads server album
records without merging pending local creation acknowledgements into visibility proof.

`correlated_album_creation_available` is a passive capability check.
`create_album_correlated(name)` supports typed private album creation only, without
a REST fallback. Typed creation acknowledgements must match the submitted ID, record
and album types, live deletion flag, encoded name and valid revision. Encoded name comparison uses the typed record's
wire representation, supporting both STRING and decoded ENCRYPTED_BYTES fields.
An unrelated response is uncertain, not permission to retry a possibly completed write.

`can_add_photo_correlated(photo)` checks typed private relation eligibility without
requests. `contains_photo_scoped(photo)` uses one exact container-scoped query, not a
full-album scan. Foreign assets, assets missing their master and query error items
raise an error instead of establishing membership. `add_photo_correlated(photo)` checks exact relation, item and container
acknowledgement identity. Acknowledgement is not independently observed membership:
query fresh state before asserting the final outcome; never blindly retry uncertainty.

`PhotosService.upload_root` exposes the observed modern upload route without a
fallback or mutation. `private_primary_zone` returns a detached passive snapshot of
private PrimarySync discovery bound to its account and service route. Owned primary
records are accepted only against that observation; foreign/shared/unverified owners
and unsupported zone types remain refused. No owner is inferred from a DSID.
