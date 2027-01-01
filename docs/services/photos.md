# Photo Library

[← Back to the documentation index](../index.md)

You can access the iCloud Photo Library through the `photos` property.

Import Photos classes from `pyicloud.services.photos`. The private `queries` module owns typed query
construction and raw request serialization, including zone owner, projections
and continuation markers. Libraries and albums still own caches and request
ordering; materialization remains in `materialize`. These internal module
boundaries are not additional public import guarantees.

## Preview a library during indexing

```python
preview = api.photos.preview_library(limit=25)
print(preview.zone_name, preview.indexing_state)
for asset_id, filename in preview.items:
    print(asset_id, filename)
```

Pass a `shared:SharedSync-…` library key as the first argument to check only
that shared library. The default is `root`. The preview returns at most one
page (1 to 100 requested assets). It can be empty or incomplete even when the
index is ready. It exposes no mutation methods or cursor. Never use missing
entries to infer deletion.

The preview tries a migrated private zone only when Apple explicitly reports
`PrimarySync` missing and the private zone list identifies `PrimarySync1` as
the sole live primary candidate. A preview is not an authoritative inventory.

### Read-only access to a migrated primary library

If the private zone inventory confirms a single live `PrimarySync1` with
an explicit owner and its index is ready, `photos libraries` also exposes
`migrated:PrimarySync1` with scope `migrated-private`. The usual `root` key
continues to mean the conventional `PrimarySync`; there is no alias or
automatic switch. Select the migrated library explicitly:

```bash
icloud photos libraries
icloud photos list --library 'migrated:PrimarySync1' --limit 20
icloud photos download PHOTO_ID --library 'migrated:PrimarySync1' --output photo.jpg
```

The SDK provides the same read-only library through
`api.photos.libraries["migrated:PrimarySync1"]`. The authenticated private
database, account, session and full discovered zone identity are retained for
reads. If discovery is ambiguous, ownership is missing, or indexing is not
ready, the library is not exposed. The bounded preview remains a diagnostic
option during indexing.

Album or asset mutations, uploads, shared-album copies, sync, watch and cursor
operations are not supported for migrated libraries. No conventional root
manifest or cursor is reused. Persistent resumable download checkpoints are
not supported for this scope.

CloudKit readiness checks make up to three attempts for active indexing,
isolated `ATOMIC_ERROR` records, missing or ambiguous readiness records, and HTTP
502, 503 or 504. Authentication
errors and rate limits receive no additional retries. A preview can proceed
during active indexing if Apple allows the listing query. Normal library
access still requires `FINISHED`. An unavailable secondary index is omitted
from discovery and checked again on the next access. Shared Library previews try the
other database if a zone inventory is temporarily unavailable; authentication and
rate-limit errors still propagate.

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
- Shared Library album-scoped browsing and mixed `Both Libraries` semantics are
  still narrower than the private-library path and continue to rely on further
  captures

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

## Migrating from `icloud_photos_downloader`

If you currently use `icloudpd`, the equivalent workflow in `pyicloud` is:

- Authenticate once with `icloud auth login`, then run `icloud photos sync` or
  `icloud photos watch`.
- Use `icloud photos sync` for one-shot materialization into a local directory.
- Use `icloud photos watch` for repeated polling with the same sync options.
- For private-library downloader workflows, `sync` and `watch` are the intended
  replacement path. Shared streams remain a separate surface.

The `--dry-run` and `--only-print-filenames` options read existing sync state
through a non-mutating snapshot. If SQLite has pending WAL changes, wait for
the writer to close before retrying.

Common option mappings:

- `icloudpd --directory DIR` -> `icloud photos sync --directory DIR`
- `icloudpd --recent N` -> `icloud photos sync --recent N`
- `icloudpd --until-found N` -> `icloud photos sync --until-found N`
- `icloudpd --album NAME` -> `icloud photos sync --album NAME`
- `icloudpd --folder-structure FORMAT` -> `icloud photos sync --folder-structure FORMAT`
- `icloudpd --size SIZE` -> `icloud photos sync --size SIZE`
- `icloudpd --live-photo-size SIZE` -> `icloud photos sync --live-photo-size SIZE`
- `icloudpd --skip-videos` -> `icloud photos sync --skip-videos`
- `icloudpd --skip-live-photos` -> `icloud photos sync --skip-live-photos`
- `icloudpd --align-raw MODE` -> `icloud photos sync --align-raw MODE`
- `icloudpd --xmp-sidecar` -> `icloud photos sync --xmp-sidecar`
- `icloudpd --set-exif-datetime` -> `icloud photos sync --set-exif-datetime`
- `icloudpd --auto-delete` -> `icloud photos sync --auto-delete`
- `icloudpd --only-print-filenames` -> `icloud photos sync --only-print-filenames`
- `icloudpd --watch-with-interval SECONDS` -> `icloud photos watch --interval SECONDS`

Existing XMP sidecars are preserved, including those previously generated by
PyiCloud. New sidecars are published without overwriting an occupied path.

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
