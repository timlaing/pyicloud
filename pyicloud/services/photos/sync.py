"""State-backed sync pipeline for the modern Photos service."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Sized
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import errno
from functools import partial
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import tempfile
import time
from typing import Any, cast
import unicodedata

from ._cleanup import generation, removal_evidence
from ._cleanup_group import (
    CleanupMember,
    asset_groups,
    move_cleanup_group,
)
from ._xmp_export import XmpExporter, XmpOutcome, xmp_scope
from .constants import (
    legacy_shared_stream_unsupported_message,
    unsupported_shared_library_album_message,
)
from .exceptions import PhotosServiceException
from .materialize import (
    apply_align_raw_policy,
    set_exif_datetime_if_missing,
    verified_xmp_sidecar,
)
from .models import PhotoResource
from .state import (
    SYNC_STATE_DIRECTORY,
    PhotoSyncState,
    SQLitePhotoSyncState,
    SyncedPhotoResource,
    create_photo_sync_state,
    lock_photo_destination,
    require_no_pending_cleanup,
)

DEFAULT_FOLDER_STRUCTURE = "none"
PRIMARY_SYNC_VERSIONS = {"original", "medium", "thumb"}
LIVE_PHOTO_SYNC_VERSIONS = {"original", "medium", "thumb"}
UNSAFE_PATH_COMPONENT_CHARS = re.compile(r"[\x00-\x1f/\\:]+")
_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True, frozen=True)
class PhotoSyncOptions:
    """Options controlling a photos sync target and materialization policy."""

    directory: Path
    state_dir: Path | None = None
    library: str = "root"
    albums: tuple[str, ...] = ()
    size: str = "original"
    live_photo_size: str = "original"
    folder_structure: str = DEFAULT_FOLDER_STRUCTURE
    recent: int | None = None
    until_found: int | None = None
    skip_videos: bool = False
    skip_live_photos: bool = False
    align_raw: str = "as-is"
    xmp_sidecar: bool = False
    set_exif_datetime: bool = False
    keep_icloud_recent_days: int | None = None
    only_print_filenames: bool = False
    dry_run: bool = False
    auto_delete: bool = False

    def normalized_albums(self) -> tuple[str, ...]:
        """Return a stable album selection tuple."""

        return tuple(sorted(album for album in self.albums if album))

    def target_payload(self) -> dict[str, Any]:
        """Return the persisted sync-target identity payload."""

        return {
            "library": self.library,
            "albums": self.normalized_albums(),
            "directory": str(self.directory.resolve()),
            "size": self.size,
            "live_photo_size": self.live_photo_size,
            "folder_structure": self.folder_structure,
            "recent": self.recent,
            "skip_videos": self.skip_videos,
            "skip_live_photos": self.skip_live_photos,
            "align_raw": self.align_raw,
        }

    def target_key(self) -> str:
        """Return a stable identifier for the current sync target."""

        payload = json.dumps(
            self.target_payload(), sort_keys=True, separators=(",", ":")
        )
        digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]  # nosec B324
        album_label = "all"
        if self.albums:
            album_label = "-".join(
                _sanitize_name(name) for name in self.normalized_albums()
            )
            album_label = album_label[:48] or "albums"
        return f"{_sanitize_name(self.library)}-{album_label}-{digest}"

    def state_root(self) -> Path:
        """Return the directory where sync state should be stored."""

        return self.state_dir or self.directory / SYNC_STATE_DIRECTORY

    def state_path(self) -> Path:
        """Return the SQLite path for this sync target."""

        return self.state_root() / f"{self.target_key()}.sqlite3"


@dataclass(slots=True)
class PhotoSyncItem:
    """One file-level action performed or considered by the sync engine."""

    asset_id: str
    resource_key: str
    path: str
    action: str
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly item payload."""

        return {
            "asset_id": self.asset_id,
            "resource_key": self.resource_key,
            "path": self.path,
            "action": self.action,
            "reason": self.reason,
        }


@dataclass(slots=True)
class PhotoSyncResult:
    """Summary of one sync run."""

    directory: str
    state_path: str
    library: str
    albums: list[str]
    sync_cursor: str | None = None
    short_circuited: bool = False
    downloaded_count: int = 0
    skipped_count: int = 0
    deleted_count: int = 0
    listed_count: int = 0
    items: list[PhotoSyncItem] = field(default_factory=list)
    exported_count: int = 0

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly summary payload."""

        return {
            "directory": self.directory,
            "state_path": self.state_path,
            "library": self.library,
            "albums": self.albums,
            "sync_cursor": self.sync_cursor,
            "short_circuited": self.short_circuited,
            "downloaded_count": self.downloaded_count,
            "skipped_count": self.skipped_count,
            "deleted_count": self.deleted_count,
            "listed_count": self.listed_count,
            "exported_count": self.exported_count,
            "items": [item.as_dict() for item in self.items],
        }


def watch_photo_sync(
    service: Any,
    options: PhotoSyncOptions,
    *,
    interval_seconds: int,
    iterations: int | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Iterator[PhotoSyncResult]:
    """Yield repeated sync runs for the given sync target."""

    if interval_seconds < 1:
        raise PhotosServiceException("--interval must be at least 1 second.")
    if iterations is not None and iterations < 1:
        raise PhotosServiceException("--iterations must be at least 1.")

    completed = 0
    while iterations is None or completed < iterations:
        yield run_photo_sync(service, options)
        completed += 1
        if iterations is not None and completed >= iterations:
            return
        sleep_fn(interval_seconds)


def _validate_cleanup_options(options: PhotoSyncOptions) -> None:
    if options.auto_delete and (
        options.library != "root"
        or options.albums
        or options.recent is not None
        or options.skip_videos
        or options.skip_live_photos
    ):
        raise PhotosServiceException(
            "--auto-delete requires an unfiltered private library (--library root) "
            "without --album, --recent, --skip-videos or --skip-live-photos."
        )
    if options.only_print_filenames:
        if options.auto_delete:
            raise PhotosServiceException(
                "--auto-delete cannot be combined with --only-print-filenames. "
                "Use --dry-run to preview cleanup."
            )
        if options.keep_icloud_recent_days is not None:
            raise PhotosServiceException(
                "--keep-icloud-recent-days cannot be combined with "
                "--only-print-filenames. Use --dry-run to preview retention."
            )


def validate_photo_sync_options(options: PhotoSyncOptions) -> None:
    """Validate mutually exclusive settings before service access."""
    if options.auto_delete and options.keep_icloud_recent_days is not None:
        raise PhotosServiceException(
            "--auto-delete cannot be combined with --keep-icloud-recent-days."
        )
    _validate_cleanup_options(options)
    if options.size not in PRIMARY_SYNC_VERSIONS:
        raise PhotosServiceException(
            f"Unsupported photo size '{options.size}'. Choose from: "
            "original, medium, thumb."
        )
    if options.live_photo_size not in LIVE_PHOTO_SYNC_VERSIONS:
        raise PhotosServiceException(
            "Unsupported live photo size "
            f"'{options.live_photo_size}'. Choose from: original, medium, thumb."
        )
    if options.align_raw not in {"as-is", "original", "alternative"}:
        raise PhotosServiceException(
            "Unsupported RAW alignment "
            f"'{options.align_raw}'. Choose from: as-is, original, alternative."
        )
    if options.auto_delete and options.until_found is not None:
        raise PhotosServiceException(
            "--auto-delete cannot be combined with --until-found."
        )
    if options.until_found is not None and options.until_found < 1:
        raise PhotosServiceException("--until-found must be at least 1.")
    if options.recent is not None and options.recent < 1:
        raise PhotosServiceException("--recent must be at least 1 day.")
    if (
        options.keep_icloud_recent_days is not None
        and options.keep_icloud_recent_days < 0
    ):
        raise PhotosServiceException("--keep-icloud-recent-days must be at least 0.")
    if options.keep_icloud_recent_days is not None and options.until_found is not None:
        raise PhotosServiceException(
            "--keep-icloud-recent-days cannot be combined with --until-found."
        )


@dataclass(slots=True)
class _RetentionCandidate:
    asset: Any
    entries: list[SyncedPhotoResource]
    expected: int
    refreshes: int


def run_photo_sync(  # noqa: S3776
    service: Any, options: PhotoSyncOptions
) -> PhotoSyncResult:
    """Synchronize selected photo resources into a local output directory."""

    validate_photo_sync_options(options)
    preview = options.dry_run or options.only_print_filenames
    params = getattr(service, "params", {})
    dsid = params.get("dsid")
    owner = hashlib.sha256(str(dsid).encode()).hexdigest() if dsid else None
    if owner is None and (
        options.auto_delete or options.keep_icloud_recent_days is not None
    ):
        raise PhotosServiceException(
            "Automatic deletion requires an identified account."
        )
    new_parents = _missing_parents(options.directory)
    if not preview:
        options.directory.mkdir(parents=True, exist_ok=True)
    result = PhotoSyncResult(
        directory=str(options.directory),
        state_path=str(options.state_path()),
        library=options.library,
        albums=list(options.normalized_albums()),
    )

    state_backend = create_photo_sync_state(
        options.state_path(),
        ephemeral=preview and not options.state_path().exists(),
        preview=preview,
    )

    registry_path = options.directory / SYNC_STATE_DIRECTORY / "paths.sqlite3"
    if registry_path.parent.is_symlink() or registry_path.is_symlink():
        raise PhotosServiceException("Refusing redirected destination sync state.")
    registry_backend = create_photo_sync_state(
        registry_path, ephemeral=preview and not registry_path.exists(), preview=preview
    )
    scope = json.dumps([str(options.state_path().resolve()), owner])
    with (
        nullcontext() if preview else lock_photo_destination(options.directory),
        state_backend as state,
        registry_backend as registry,
    ):
        require_no_pending_cleanup(options.directory)
        if not state.bind_owner(owner):
            raise PhotosServiceException("Photo sync state belongs to another account.")
        selected_library = _resolve_library(service, options.library)
        exporter = XmpExporter(
            options.directory,
            registry,
            xmp_scope(owner, selected_library),
            _safe_target_path,
        )
        current_cursor = _sync_cursor(selected_library, service)
        result.sync_cursor = current_cursor
        sync_complete = True
        tracked_resources = list(state.iter_resources())
        tracked_paths = {
            _path_key(entry.relative_path): (entry.asset_id, entry.resource_key)
            for entry in tracked_resources
        }
        if options.until_found is None and _can_short_circuit(
            state=state,
            directory=options.directory,
            current_cursor=current_cursor,
            auto_delete=options.auto_delete,
            dry_run=options.dry_run,
            only_print_filenames=options.only_print_filenames,
            xmp_sidecar=options.xmp_sidecar,
            set_exif_datetime=options.set_exif_datetime,
            keep_icloud_recent_days=options.keep_icloud_recent_days,
        ):
            result.short_circuited = True
            return result

        previous = (
            generation(state) if options.auto_delete and state.get_sync_cursor() else {}
        )
        # Invalidate previous completion before any work that can fail or exit early.
        if not preview:
            state.set_sync_cursor(None)
        active_masters: set[str] = set()
        present_assets: set[str] = set()
        reserved_paths: set[str] = set()
        consecutive_seen = 0
        cutoff = None
        if options.recent is not None:
            cutoff = datetime.now(timezone.utc) - timedelta(days=options.recent)
        now_local = datetime.now().astimezone()
        # Evaluate retention eligibility for previews without executing deletion.
        retention_check_options: PhotoSyncOptions = replace(
            options, dry_run=False, only_print_filenames=False
        )

        incomplete: list[str] = []
        assets = _iter_sync_assets(service, selected_library, options, incomplete)
        pending: list[_RetentionCandidate] = []
        for asset in assets:
            present_assets.add(asset.id)
            if options.auto_delete:
                active_masters.add(getattr(asset, "master_id", ""))
            added_at = _asset_datetime(asset, "added_date", "asset_date")
            if cutoff is not None:
                if added_at is None:
                    consecutive_seen = 0
                    _record_skip(
                        result, asset.id, "asset", asset.filename, "unknown-added-date"
                    )
                    sync_complete = False
                    continue
                if added_at < cutoff:
                    continue
            refreshes_before = getattr(asset, "_download_refreshes", 0)
            resources = _select_resources(asset, options)
            if not resources:
                if not _intentionally_excluded(asset, options):
                    consecutive_seen = 0
                    _record_skip(
                        result,
                        asset.id,
                        "asset",
                        asset.filename,
                        "missing-resource-metadata",
                    )
                    sync_complete = False
                continue
            selection_complete = _complete_selection(asset, resources, options)
            if not selection_complete:
                sync_complete = False
            asset_ready_for_delete = not incomplete
            asset_confirmed_local = False
            asset_paths: list[str] = []
            confirmed: list[SyncedPhotoResource] = []
            current_resources = 0
            metadata_complete = True
            for resource_key, resource in resources:
                manifest = state.get_resource(asset.id, resource_key)
                relative_path = (
                    manifest.relative_path
                    if manifest is not None
                    else _render_relative_path(
                        asset, resource, options.folder_structure
                    )
                )
                try:
                    target_path = _safe_target_path(options.directory, relative_path)
                except PhotosServiceException as exc:
                    _LOGGER.warning(
                        "Skipping resource with unsafe path '%s' under '%s': %s",
                        relative_path,
                        options.directory,
                        exc,
                    )
                    result.items.append(
                        PhotoSyncItem(
                            asset_id=asset.id,
                            resource_key=resource_key,
                            path=relative_path,
                            action="skipped",
                            reason="unsafe-path",
                        )
                    )
                    result.skipped_count += 1
                    asset_ready_for_delete = False
                    sync_complete = False
                    continue
                data = None
                claimant = _claimant(scope, asset.id, resource_key)
                current = (
                    manifest is not None
                    and _is_current_file(target_path, manifest, resource, relative_path)
                    and manifest.edited == options.set_exif_datetime
                    and (
                        options.keep_icloud_recent_days is None
                        or _owned_verified(registry, claimant, target_path, manifest)
                    )
                )
                token = getattr(resource, "file_checksum", None)
                needs_revision = manifest is not None and (
                    not manifest.checksum or token != manifest.file_checksum
                )
                if current and manifest is not None and needs_revision and not preview:
                    data = asset.download(version=resource_key)
                    if not _valid_download(data, resource):
                        _record_skip(
                            result,
                            asset.id,
                            resource_key,
                            relative_path,
                            "unverified-remote-revision",
                        )
                        sync_complete = False
                        asset_ready_for_delete = False
                        continue
                    current = hashlib.sha256(data).hexdigest() == (
                        manifest.source_digest
                        or (manifest.local_digest if not manifest.edited else None)
                    )
                if current and manifest is not None:
                    if not preview and token != manifest.file_checksum:
                        manifest = replace(manifest, file_checksum=token)
                        state.upsert_resource(manifest)
                    result.items.append(
                        PhotoSyncItem(
                            asset_id=asset.id,
                            resource_key=resource_key,
                            path=relative_path,
                            action="skipped",
                            reason="conditional-on-remote-revision"
                            if preview and needs_revision
                            else "already-current",
                        )
                    )
                    result.skipped_count += 1
                    asset_confirmed_local = True
                    confirmed.append(manifest)
                    reserved_paths.add(_path_key(relative_path))
                    asset_paths.append(relative_path)
                    metadata = _record_xmp(
                        exporter,
                        asset,
                        resource_key,
                        target_path,
                        options,
                        result,
                        relative_path,
                        reserved=reserved_paths,
                    )
                    if not metadata.complete:
                        metadata_complete = False
                        sync_complete = False
                        asset_ready_for_delete = False
                        continue
                    if metadata.current and (not preview or not needs_revision):
                        current_resources += 1
                    continue

                if manifest is not None and target_path.exists():
                    asset_ready_for_delete = False
                # Never replace an occupied path, including a locally edited file.
                relative_path = _unique_relative_path(
                    candidate=relative_path,
                    asset_id=asset.id,
                    resource_key=resource_key,
                    reserved_paths=reserved_paths,
                    tracked_paths=tracked_paths,
                    directory=options.directory,
                    path_available=partial(
                        _claim_available, registry, claimant=claimant
                    ),
                )
                target_path = _safe_target_path(options.directory, relative_path)
                reserved_paths.add(_path_key(relative_path))
                asset_paths.append(relative_path)
                action = "listed" if options.only_print_filenames else "downloaded"
                if options.dry_run:
                    action = "listed"
                if options.only_print_filenames or options.dry_run:
                    result.items.append(
                        PhotoSyncItem(
                            asset_id=asset.id,
                            resource_key=resource_key,
                            path=relative_path,
                            action=action,
                            reason="dry-run" if options.dry_run else "print-only",
                        )
                    )
                    result.listed_count += 1
                    metadata = _record_xmp(
                        exporter,
                        asset,
                        resource_key,
                        target_path,
                        options,
                        result,
                        relative_path,
                        reserved=reserved_paths,
                    )
                    if not metadata.complete:
                        metadata_complete = False
                        sync_complete = False
                        asset_ready_for_delete = False
                    continue

                if data is None:
                    data = asset.download(version=resource_key)
                if not _valid_download(data, resource):
                    sync_complete = False
                    asset_ready_for_delete = False
                    result.items.append(
                        PhotoSyncItem(
                            asset_id=asset.id,
                            resource_key=resource_key,
                            path=relative_path,
                            action="skipped",
                            reason="missing-download-data"
                            if data is None
                            else "invalid-download-size",
                        )
                    )
                    result.skipped_count += 1
                    continue
                try:
                    digest, edited, identity = _atomic_write_bytes(
                        target_path,
                        data,
                        exif_date=_asset_datetime(asset, "asset_date")
                        if options.set_exif_datetime
                        else None,
                    )
                except OSError:
                    sync_complete = False
                    asset_ready_for_delete = False
                    result.items.append(
                        PhotoSyncItem(
                            asset.id,
                            resource_key,
                            relative_path,
                            "skipped",
                            "local-write-failed",
                        )
                    )
                    result.skipped_count += 1
                    continue
                entry = SyncedPhotoResource(
                    asset_id=asset.id,
                    resource_key=resource_key,
                    relative_path=relative_path,
                    size=resource.size,
                    checksum=getattr(resource, "checksum", None),
                    file_checksum=getattr(resource, "file_checksum", None),
                    downloaded_at=datetime.now(timezone.utc).isoformat(),
                    local_digest=digest,
                    archived=manifest.archived if manifest else False,
                    edited=edited or options.set_exif_datetime,
                )
                entry.file_identity = identity
                entry.source_digest = hashlib.sha256(data).hexdigest()
                _store_claim(registry, claimant, entry)
                state.upsert_resource(entry)
                confirmed.append(entry)
                result.items.append(
                    PhotoSyncItem(
                        asset_id=asset.id,
                        resource_key=resource_key,
                        path=relative_path,
                        action="downloaded",
                    )
                )
                result.downloaded_count += 1
                asset_confirmed_local = True
                metadata = _record_xmp(
                    exporter,
                    asset,
                    resource_key,
                    target_path,
                    options,
                    result,
                    relative_path,
                    reserved=reserved_paths,
                )
                if not metadata.complete:
                    metadata_complete = False
                    sync_complete = False
                    asset_ready_for_delete = False

            if getattr(asset, "_download_refreshes", 0) != refreshes_before:
                # A refreshed download can expose companion renditions that
                # were absent from this pass's selection; defer remote deletion
                # and keep the pass incomplete so a later run cannot
                # short-circuit before confirming the refreshed selection.
                asset_ready_for_delete = False
                sync_complete = False
                state.set_sync_cursor(None)
            complete_original = _archival_selection(asset, resources, options)
            if (
                options.keep_icloud_recent_days is not None
                and not options.only_print_filenames
            ):
                if not complete_original or not asset_ready_for_delete:
                    result.items.append(
                        PhotoSyncItem(
                            asset.id,
                            "remote",
                            asset.filename,
                            "skipped",
                            "unverified-originals"
                            if metadata_complete
                            else "unverified-xmp",
                        )
                    )
                    result.skipped_count += 1
                elif _asset_datetime(asset, "asset_date") is None:
                    result.items.append(
                        PhotoSyncItem(
                            asset.id,
                            "remote",
                            asset.filename,
                            "skipped",
                            "unknown-capture-date",
                        )
                    )
                    result.skipped_count += 1
            if _should_delete_remote_asset(
                asset=asset,
                options=retention_check_options,
                asset_ready_for_delete=asset_ready_for_delete and complete_original,
                asset_confirmed_local=asset_confirmed_local or preview,
                now_local=now_local,
            ):
                if preview:
                    if not options.only_print_filenames:
                        result.items.append(
                            PhotoSyncItem(
                                asset.id,
                                "remote",
                                asset_paths[0],
                                "would-delete",
                                "conditional-on-verified-originals",
                            )
                        )
                        result.listed_count += 1
                else:
                    pending.append(
                        _RetentionCandidate(
                            asset, confirmed, len(resources), refreshes_before
                        )
                    )
            if options.until_found is not None:
                if (
                    selection_complete
                    and current_resources == len(resources)
                    and getattr(asset, "_download_refreshes", 0) == refreshes_before
                ):
                    consecutive_seen += 1
                else:
                    consecutive_seen = 0
                if consecutive_seen >= options.until_found:
                    sync_complete = False
                    break

        for name in incomplete:
            sync_complete = False
            _record_skip(result, "", "album", name, "incomplete-album-scan")
        if sync_complete and _sync_cursor(selected_library, service) != current_cursor:
            sync_complete = False
        if pending:
            for candidate in pending:
                asset = candidate.asset
                if not sync_complete or not current_cursor:
                    _record_skip(
                        result, asset.id, "remote", asset.filename, "unstable-inventory"
                    )
                    continue
                if not _verify_archive(
                    candidate, options, state, registry, scope, new_parents, result
                ):
                    continue
                # A previous removal can also advance the zone. Do not adopt a
                # new cursor without a fresh inventory.
                if _sync_cursor(selected_library, service) != current_cursor:
                    sync_complete = False
                    _record_skip(
                        result, asset.id, "remote", asset.filename, "unstable-inventory"
                    )
                    continue
                if not _unchanged_archive(candidate, options):
                    _record_skip(
                        result, asset.id, "remote", asset.filename, "archive-changed"
                    )
                    continue
                if asset.delete():
                    result.items.append(
                        PhotoSyncItem(
                            asset.id,
                            "remote",
                            candidate.entries[0].relative_path,
                            "deleted",
                            "keep-icloud-recent-days",
                        )
                    )
                    result.deleted_count += 1
            sync_complete = False
        if (
            options.auto_delete
            and current_cursor
            and sync_complete
            and not options.only_print_filenames
            and options.library == "root"
            and not options.albums
            and options.recent is None
            and not options.skip_videos
            and not options.skip_live_photos
        ):
            missing = {entry.asset_id for entry in tracked_resources} - present_assets
            evidence = removal_evidence(selected_library, missing, active_masters)
            if _sync_cursor(selected_library, service) != current_cursor:
                sync_complete = False
                evidence = {}
            for group in asset_groups(tracked_resources):
                stale = group[0]
                if stale.asset_id not in missing:
                    continue
                removal_revision = evidence.get(stale.asset_id)
                if (
                    not removal_revision
                    or previous.get(stale.asset_id) != removal_revision
                ):
                    reason = (
                        "awaiting-second-scan" if removal_revision else "unconfirmed"
                    )
                    _skip_cleanup_group(result, group, reason)
                    continue
                if _sync_cursor(selected_library, service) != current_cursor:
                    sync_complete = False
                    _skip_cleanup_group(result, group, "unstable-inventory")
                    break
                _cleanup_stale(
                    options,
                    state,
                    registry,
                    scope,
                    group,
                    result,
                    lambda: _sync_cursor(selected_library, service) == current_cursor,
                )
                if _sync_cursor(selected_library, service) != current_cursor:
                    sync_complete = False
                    break
            if sync_complete and not preview:
                generation(state, evidence)

        if sync_complete and not preview and options.until_found is None:
            state.set_sync_cursor(current_cursor)

    return result


def _resolve_library(service: Any, library_key: str) -> Any:
    libraries = getattr(service, "libraries", {})
    if not isinstance(libraries, dict):
        raise PhotosServiceException(
            "Photos service does not expose syncable libraries."
        )
    library = libraries.get(library_key)
    if library is None:
        raise PhotosServiceException(f"No photo library matched '{library_key}'.")
    if library_key == "shared" or getattr(library, "scope", None) == "shared-stream":
        raise PhotosServiceException(
            legacy_shared_stream_unsupported_message(library_key)
        )
    return library


def _sync_cursor(library: Any, service: Any) -> str | None:
    if hasattr(library, "sync_cursor"):
        # A long-lived library caches its token. Refresh it for each sync pass.
        if hasattr(library, "current_sync_token"):
            library.current_sync_token = None
        return cast(str, library.sync_cursor())
    if hasattr(service, "sync_cursor"):
        return cast(str, service.sync_cursor())
    return None


def _can_short_circuit(  # noqa: S3776
    *,
    state: PhotoSyncState,
    directory: Path,
    current_cursor: str | None,
    auto_delete: bool,
    dry_run: bool,
    only_print_filenames: bool,
    xmp_sidecar: bool,
    set_exif_datetime: bool,
    keep_icloud_recent_days: int | None,
) -> bool:
    if (
        auto_delete
        or dry_run
        or only_print_filenames
        or xmp_sidecar
        or set_exif_datetime
        or keep_icloud_recent_days is not None
    ):
        return False
    if current_cursor is None or state.get_sync_cursor() != current_cursor:
        return False
    if state.resource_count() == 0:
        return False
    for entry in state.iter_resources():
        try:
            path = _safe_target_path(directory, entry.relative_path)
        except PhotosServiceException:
            return False
        if entry.edited or not _verified_file(path, entry):
            return False
    return True


def _scan_album(album: Any, incomplete: list[str] | None) -> Iterator[Any]:
    """Check each album before cross-album deduplication can hide a short scan."""
    count = 0
    for asset in album.photos:
        count += 1
        yield asset
    # BasePhotoAlbum.photos yields unique IDs and resets its cached length.
    if incomplete is not None and isinstance(album, Sized) and count != len(album):
        incomplete.append(getattr(album, "name", "All Photos"))


def _iter_sync_assets(  # noqa: S3776
    service: Any,
    library: Any,
    options: PhotoSyncOptions,
    incomplete: list[str] | None = None,
) -> Iterator[Any]:
    seen: set[str] = set()
    album_names = options.normalized_albums()
    if album_names:
        album_container = getattr(library, "albums", getattr(service, "albums", None))
        if album_container is None or not hasattr(album_container, "find"):
            raise PhotosServiceException(
                f"Photo library '{options.library}' does not support album-based sync."
            )
        for album_name in album_names:
            album = album_container.find(album_name)
            if album is None:
                if getattr(library, "scope", None) == "shared-library":
                    raise PhotosServiceException(
                        unsupported_shared_library_album_message(
                            options.library,
                            album_name,
                        )
                    )
                raise PhotosServiceException(
                    f"No album named '{album_name}' was found."
                )
            for asset in _scan_album(album, incomplete):
                if asset.id in seen:
                    continue
                seen.add(asset.id)
                yield asset
        return

    if getattr(library, "recently_added", None) is not None and (
        options.recent is not None or options.until_found is not None
    ):
        source = library.recently_added()
    elif getattr(library, "all", None) is not None:
        source = library.all
    else:
        raise PhotosServiceException(
            f"Photo library '{options.library}' does not expose a default asset feed."
        )
    for asset in _scan_album(source, incomplete):
        if asset.id in seen:
            continue
        seen.add(asset.id)
        yield asset


def _select_resources(
    asset: Any, options: PhotoSyncOptions
) -> list[tuple[str, PhotoResource]]:
    resources = apply_align_raw_policy(
        getattr(asset, "resources", {}), options.align_raw
    )
    if asset.item_type == "movie":
        if options.skip_videos:
            return []
        primary = _resolve_resource(
            resources, [options.size, "original", "medium", "thumb"]
        )
        return [] if primary is None else [primary]

    if getattr(asset, "is_live_photo", False) and options.skip_live_photos:
        return []

    selected: list[tuple[str, PhotoResource]] = []
    primary = _resolve_resource(
        resources, [options.size, "original", "medium", "thumb"]
    )
    if primary is not None:
        selected.append(primary)

    if getattr(asset, "is_live_photo", False) and not options.skip_videos:
        live_key = {
            "original": "original_video",
            "medium": "medium_video",
            "thumb": "thumb_video",
        }[options.live_photo_size]
        live = _resolve_resource(
            resources, [live_key, "original_video", "medium_video", "thumb_video"]
        )
        if live is not None and live[0] not in {entry[0] for entry in selected}:
            selected.append(live)
    return selected


def _resolve_resource(
    resources: dict[str, PhotoResource],
    candidates: Iterable[str],
) -> tuple[str, PhotoResource] | None:
    for candidate in candidates:
        resource = resources.get(candidate)
        if resource is not None and resource.url:
            return getattr(resource, "key", None) or candidate, resource
    return None


def _render_relative_path(
    asset: Any, resource: PhotoResource, folder_structure: str
) -> str:
    filename = _safe_resource_filename(resource)
    if folder_structure == "none":
        return filename
    asset_date = _asset_datetime(asset, "asset_date") or datetime.fromtimestamp(
        0, timezone.utc
    )
    try:
        if "{" in folder_structure:
            folder = folder_structure.format(asset_date)
        else:
            folder = asset_date.strftime(folder_structure)
    except Exception as exc:
        raise PhotosServiceException(
            f"Invalid folder structure format '{folder_structure}'."
        ) from exc
    folder = _safe_relative_folder(folder)
    if not folder:
        return filename
    relative = PurePosixPath(folder) / filename
    return relative.as_posix()


def _unique_relative_path(
    *,
    candidate: str,
    asset_id: str,
    resource_key: str,
    reserved_paths: set[str],
    tracked_paths: dict[str, tuple[str, str]],
    directory: Path | None = None,
    path_available: Callable[[str], bool] | None = None,
) -> str:
    owner = tracked_paths.get(_path_key(candidate))
    if (
        not _occupied(directory, candidate)
        and _path_key(candidate) not in reserved_paths
        and (path_available is None or path_available(candidate))
        and (owner is None or owner == (asset_id, resource_key))
    ):
        return candidate
    path = PurePosixPath(candidate)
    stem = path.stem
    suffix = path.suffix
    parent = path.parent
    discriminator = _sanitize_path_component(asset_id[:8], fallback="asset")
    index = 1
    while True:
        suffix_bits = f"_{discriminator}" if index == 1 else f"_{discriminator}_{index}"
        next_path = (parent / f"{stem}{suffix_bits}{suffix}").as_posix()
        owner = tracked_paths.get(_path_key(next_path))
        if (
            not _occupied(directory, next_path)
            and _path_key(next_path) not in reserved_paths
            and (path_available is None or path_available(next_path))
            and (owner is None or owner == (asset_id, resource_key))
        ):
            return next_path
        index += 1


def _safe_resource_filename(resource: PhotoResource) -> str:
    filename = str(getattr(resource, "filename", "") or "photo")
    filename = PurePosixPath(filename.replace("\\", "/")).name
    return _sanitize_path_component(filename, fallback="photo")


def _safe_relative_folder(folder: str) -> str:
    parts: list[str] = []
    for part in PurePosixPath(folder.replace("\\", "/")).parts:
        if part in {"", ".", "..", "/"}:
            continue
        parts.append(_sanitize_path_component(part, fallback="folder"))
    if not parts:
        return ""
    return PurePosixPath(*parts).as_posix()


def _sanitize_path_component(value: str, *, fallback: str) -> str:
    sanitized = UNSAFE_PATH_COMPONENT_CHARS.sub("-", value).strip()
    if sanitized in {"", ".", ".."}:
        return fallback
    return sanitized


def _safe_target_path(directory: Path, relative_path: str) -> Path:
    base = directory.resolve(strict=False)
    if PurePosixPath(_path_key(relative_path)).parts[:1] == (SYNC_STATE_DIRECTORY,):
        raise PhotosServiceException("Refusing to access internal sync state.")
    target = (base / relative_path).resolve(strict=False)
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise PhotosServiceException(
            f"Refusing to access path outside sync directory: {relative_path}"
        ) from exc
    if target != base / relative_path:
        raise PhotosServiceException(f"Refusing redirected sync path: {relative_path}")
    return target


def _is_current_file(
    path: Path,
    manifest: SyncedPhotoResource | None,
    resource: PhotoResource,
    relative_path: str,
) -> bool:
    if manifest is None:
        return False
    if manifest.relative_path != relative_path:
        return False
    if not _verified_file(path, manifest):
        return False
    return (
        resource.size == manifest.size
        and getattr(resource, "checksum", None) == manifest.checksum
        and (
            manifest.file_checksum is None
            or getattr(resource, "file_checksum", None) == manifest.file_checksum
        )
    )


def _occupied(directory: Path | None, relative_path: str) -> bool:
    if directory is None:
        return False
    path = directory / relative_path
    return path.exists() or path.is_symlink()


def _verified_file(path: Path, entry: SyncedPhotoResource) -> bool:
    if not entry.local_digest:
        return False
    try:
        if not path.is_file() or path.is_symlink():
            return False
        before = path.stat()
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        after = path.stat()
        return (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) == (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ) and digest.hexdigest() == entry.local_digest
    except OSError:
        return False


def _atomic_write_bytes(
    path: Path, data: bytes, *, exif_date: datetime | None = None
) -> tuple[str, bool, str]:
    """Stage bytes and optional metadata, then publish without overwriting."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(
        prefix=".pyicloud-sync-", suffix=path.suffix, dir=path.parent
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        staged = Path(temp_path)
        if exif_date is not None:
            set_exif_datetime_if_missing(staged, exif_date, strict=True)
        if not staged.stat().st_size:
            raise OSError("Empty staged photo")
        with staged.open("rb") as handle:
            digest = hashlib.sha256()
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
            os.fsync(handle.fileno())
            final_digest = digest.hexdigest()
            edited = final_digest != hashlib.sha256(data).hexdigest()
            if edited and exif_date is None:
                raise OSError("Staged photo differs from downloaded bytes")
            try:
                os.link(temp_path, path)
            except OSError as exc:
                if exc.errno in {errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV}:
                    raise PhotosServiceException(
                        "Photo sync requires hard-link support for safe publication."
                    ) from exc
                raise
            # Capture the identity from the open staging inode, not from a
            # destination path that another writer might already have replaced.
            os.unlink(temp_path)
            identity = _stat_identity(os.fstat(handle.fileno()))
        return final_digest, edited, identity
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


def _sanitize_name(value: str) -> str:
    sanitized = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-").lower()
    return sanitized or "target"


def _asset_datetime(asset: Any, *attrs: str) -> datetime | None:
    for attr in attrs:
        value = (
            getattr(asset, f"recorded_{attr}")
            if hasattr(asset, f"recorded_{attr}")
            else getattr(asset, attr, None)
        )
        if not isinstance(value, datetime):
            continue
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    return None


def _should_delete_remote_asset(
    *,
    asset: Any,
    options: PhotoSyncOptions,
    asset_ready_for_delete: bool,
    asset_confirmed_local: bool,
    now_local: datetime,
) -> bool:
    if options.keep_icloud_recent_days is None:
        return False
    if options.only_print_filenames or options.dry_run:
        return False
    if not asset_ready_for_delete or not asset_confirmed_local:
        return False
    asset_date = _asset_datetime(asset, "asset_date")
    if asset_date is None:
        return False
    age_days = (now_local - asset_date.astimezone(now_local.tzinfo)).days
    return age_days >= options.keep_icloud_recent_days


def _intentionally_excluded(asset: Any, options: PhotoSyncOptions) -> bool:
    return bool(
        (asset.item_type == "movie" and options.skip_videos)
        or (getattr(asset, "is_live_photo", False) and options.skip_live_photos)
    )


def _complete_selection(
    asset: Any, resources: list[tuple[str, PhotoResource]], options: PhotoSyncOptions
) -> bool:
    keys = {key for key, _ in resources}
    wanted = {options.size}
    if options.size == "original" and options.align_raw != "as-is":
        wanted.add("alternative")
    if not keys.intersection(wanted):
        return False
    return (
        not getattr(asset, "is_live_photo", False)
        or options.skip_videos
        or f"{options.live_photo_size}_video" in keys
    )


def _archival_selection(
    asset: Any, resources: list[tuple[str, PhotoResource]], options: PhotoSyncOptions
) -> bool:
    # Alternative originals and adjustment sidecars cannot currently be archived
    # completely by sync. Preserve those assets remotely.
    if (
        options.library != "root"
        or options.set_exif_datetime
        or options.size != "original"
    ):
        return False
    if getattr(asset, "has_unarchived_components", False) or {
        "alternative",
        "sidecar",
    }.intersection(asset.resources):
        return False
    for _, resource in resources:
        token = getattr(resource, "file_checksum", None)
        if token is not None and token != getattr(resource, "checksum", None):
            return False
    required = {"original"}
    if (
        getattr(asset, "is_live_photo", False)
        or getattr(asset, "has_live_photo_components", False)
        or {
            "original_video",
            "medium_video",
            "thumb_video",
        }.intersection(asset.resources)
    ):
        required.add("original_video")
    return {key for key, _ in resources} == required and all(
        resource.size is not None and resource.size > 0 for _, resource in resources
    )


def _record_skip(
    result: PhotoSyncResult, asset_id: str, resource_key: str, path: str, reason: str
) -> None:
    result.items.append(PhotoSyncItem(asset_id, resource_key, path, "skipped", reason))
    result.skipped_count += 1


def _valid_download(data: bytes | None, resource: PhotoResource) -> bool:
    return bool(data) and (resource.size is None or len(data or b"") == resource.size)


def _record_xmp(
    exporter: XmpExporter,
    asset: Any,
    resource_key: str,
    target_path: Path,
    options: PhotoSyncOptions,
    result: PhotoSyncResult,
    relative_path: str,
    *,
    metadata_only: bool = False,
    reserved: set[str] | None = None,
) -> XmpOutcome:
    if not (options.xmp_sidecar or metadata_only) or resource_key.endswith("_video"):
        return XmpOutcome.NOT_REQUESTED
    name = relative_path + ".xmp"
    path_key = _path_key(name)
    if reserved is not None and path_key in reserved:
        _record_skip(result, asset.id, resource_key + ":xmp", name, "path-conflict")
        return XmpOutcome.CONFLICT
    if reserved is not None:
        reserved.add(path_key)
    try:
        outcome = exporter.export(
            target_path,
            asset.id,
            resource_key,
            getattr(asset, "_asset_record", None),
            preview=options.dry_run or options.only_print_filenames,
        )
    except OSError as exc:
        del exc
        outcome = XmpOutcome.FAILED
    key = "xmp" if metadata_only else resource_key + ":xmp"
    if outcome in {XmpOutcome.CREATED, XmpOutcome.REFRESHED}:
        result.items.append(
            PhotoSyncItem(asset.id, key, name, "exported", outcome.value)
        )
        result.exported_count += 1
    elif outcome in {XmpOutcome.WOULD_CREATE, XmpOutcome.WOULD_REFRESH}:
        result.items.append(PhotoSyncItem(asset.id, key, name, "listed", outcome.value))
        result.listed_count += 1
    elif outcome == XmpOutcome.FAILED:
        _record_skip(result, asset.id, key, name, outcome.value)
    else:
        _record_skip(result, asset.id, key, name, outcome.value)
    return outcome


def _path_key(relative_path: str) -> str:
    """Conservatively reserve case and Unicode aliases on every filesystem."""
    return unicodedata.normalize("NFC", relative_path).casefold()


def _claimant(scope: str, asset_id: str, resource_key: str) -> str:
    return hashlib.sha256(
        json.dumps([scope, asset_id, resource_key]).encode()
    ).hexdigest()


def _file_identity(path: Path) -> str:
    return _stat_identity(path.stat())


def _stat_identity(stat: os.stat_result) -> str:
    birthtime = getattr(stat, "st_birthtime_ns", 0)
    return (
        f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:"
        f"{stat.st_mtime_ns}:{birthtime}:{stat.st_ctime_ns}"
    )


def _claim_available(
    registry: PhotoSyncState, relative_path: str, claimant: str
) -> bool:
    claim = registry.get_resource(_path_key(relative_path), "path")
    return claim is None or claim.checksum == claimant


def _store_claim(
    registry: PhotoSyncState, claimant: str, entry: SyncedPhotoResource
) -> None:
    # The shared registry uses canonical paths as keys and a hashed manifest,
    # account, asset and resource identity as the owner. Archive flags are sticky.
    registry.upsert_resource(
        replace(
            entry,
            asset_id=_path_key(entry.relative_path),
            resource_key="path",
            checksum=claimant,
        )
    )


def _owned_verified(
    registry: PhotoSyncState, claimant: str, path: Path, entry: SyncedPhotoResource
) -> bool:
    claim = registry.get_resource(_path_key(entry.relative_path), "path")
    if (
        claim is None
        or claim.checksum != claimant
        or claim.local_digest != entry.local_digest
        or not claim.file_identity
    ):
        return False
    try:
        return (
            _file_identity(path) == claim.file_identity
            and _verified_file(path, entry)
            and _file_identity(path) == claim.file_identity
        )
    except OSError:
        return False


def _cleanup_member(
    directory: Path, registry: PhotoSyncState, scope: str, entry: SyncedPhotoResource
) -> tuple[CleanupMember | None, str]:
    try:
        path = _safe_target_path(directory, entry.relative_path)
    except PhotosServiceException:
        return None, "unsafe-path"
    claim = registry.get_resource(_path_key(entry.relative_path), "path")
    claimant = _claimant(scope, entry.asset_id, entry.resource_key)
    if (
        entry.archived
        or entry.edited
        or claim is None
        or claim.archived
        or not claim.file_identity
        or not _owned_verified(registry, claimant, path, entry)
    ):
        return None, "cleanup-group-protected"
    member = CleanupMember(entry, path, claim.file_identity)
    if not _verify_cleanup_member(member, path):
        return None, "cleanup-group-protected"
    return member, ""


def _safe_cleanup_source(directory: Path, member: CleanupMember) -> bool:
    try:
        return _safe_target_path(directory, member.entry.relative_path) == member.path
    except (OSError, PhotosServiceException):
        return False


def _verify_cleanup_member(member: CleanupMember, path: Path) -> bool:
    """Check media identity and protect sidecars until their ownership is tracked."""
    sidecars = {
        member.path.with_name(f"{member.path.name}{suffix}")
        for suffix in (".xmp", ".XMP")
    } | {member.path.with_suffix(suffix) for suffix in (".xmp", ".XMP")}
    sidecars.discard(member.path)
    try:
        if any(p.exists() or p.is_symlink() for p in sidecars):
            return False
        if path.stat().st_nlink != 1:
            return False
        identity = _file_identity(path)
        # Detaching the name changes ctime, not the underlying inode or bytes.
        expected = member.identity
        if path != member.path:
            identity = identity.rsplit(":", 1)[0]
            expected = expected.rsplit(":", 1)[0]
        if identity != expected or not _verified_file(path, member.entry):
            return False
        current = _file_identity(path)
        if path != member.path:
            current = current.rsplit(":", 1)[0]
        return current == expected and path.stat().st_nlink == 1
    except OSError:
        return False


def _cleanup_plan(
    directory: Path,
    registry: PhotoSyncState,
    scope: str,
    entries: list[SyncedPhotoResource],
) -> tuple[list[CleanupMember], str]:
    """Fail the entire asset if any member cannot be safely detached."""
    members = []
    for entry in entries:
        member, reason = _cleanup_member(directory, registry, scope, entry)
        if member is None:
            return [], reason
        members.append(member)
    return members, ""


def _skip_cleanup_group(
    result: PhotoSyncResult, entries: list[SyncedPhotoResource], reason: str
) -> None:
    for entry in entries:
        _record_skip(
            result, entry.asset_id, entry.resource_key, entry.relative_path, reason
        )


def _refresh_rolled_back_claims(
    directory: Path,
    state: PhotoSyncState,
    registry: PhotoSyncState,
    scope: str,
    members: list[CleanupMember],
) -> None:
    """Refresh ctime after a successful rollback of the exact original group."""
    updated = []
    try:
        for member in members:
            if not _safe_cleanup_source(directory, member):
                return
            identity = _file_identity(member.path)
            if identity.rsplit(":", 1)[0] != member.identity.rsplit(":", 1)[0]:
                return
            if not _verify_cleanup_member(
                replace(member, identity=identity), member.path
            ):
                return
            updated.append(replace(member.entry, file_identity=identity))
    except OSError:
        return
    for entry in updated:
        state.upsert_resource(entry)
        _store_claim(
            registry, _claimant(scope, entry.asset_id, entry.resource_key), entry
        )


def _commit_cleanup_group(
    state: PhotoSyncState,
    registry: PhotoSyncState,
    entries: list[SyncedPhotoResource],
) -> None:
    # The receipt remains until both independently durable commits succeed.
    if not isinstance(state, SQLitePhotoSyncState) or not isinstance(
        registry, SQLitePhotoSyncState
    ):
        raise PhotosServiceException("Cleanup requires persistent Photos state.")
    state.delete_resources([(entry.asset_id, entry.resource_key) for entry in entries])
    registry.delete_resources([
        (_path_key(entry.relative_path), "path") for entry in entries
    ])


def _cleanup_stale(
    options: PhotoSyncOptions,
    state: PhotoSyncState,
    registry: PhotoSyncState,
    scope: str,
    entries: list[SyncedPhotoResource],
    result: PhotoSyncResult,
    stable: Callable[[], bool],
) -> None:
    members, reason = _cleanup_plan(options.directory, registry, scope, entries)
    if not members:
        _skip_cleanup_group(result, entries, reason)
        return
    if not options.dry_run:
        moved = move_cleanup_group(
            options.directory,
            members,
            scope=scope,
            verify=_verify_cleanup_member,
            safe_source=partial(_safe_cleanup_source, options.directory),
            stable=stable,
            commit=partial(_commit_cleanup_group, state, registry, entries),
        )
        if moved is None:
            _refresh_rolled_back_claims(
                options.directory, state, registry, scope, members
            )
            _skip_cleanup_group(result, entries, "local-cleanup-failed")
            return
    for entry in entries:
        result.items.append(
            PhotoSyncItem(
                entry.asset_id,
                entry.resource_key,
                entry.relative_path,
                "would-delete" if options.dry_run else "deleted",
                "auto-delete",
            )
        )
        if options.dry_run:
            result.listed_count += 1
        else:
            result.deleted_count += 1


def _missing_parents(directory: Path) -> set[Path]:
    """Record parent directories that must be flushed if newly created."""
    parent = directory.resolve()
    parents: set[Path] = set()
    while not parent.exists():
        parent = parent.parent
        parents.add(parent)
    return parents


def _unchanged_archive(
    candidate: _RetentionCandidate, options: PhotoSyncOptions
) -> bool:
    """Close the local verification gap during the last remote cursor read."""
    asset = candidate.asset
    if getattr(asset, "_download_refreshes", 0) != candidate.refreshes:
        return False
    try:
        for entry in candidate.entries:
            path = _safe_target_path(options.directory, entry.relative_path)
            if _file_identity(path) != entry.file_identity:
                return False
            if (
                options.xmp_sidecar
                and not entry.resource_key.endswith("_video")
                and not verified_xmp_sidecar(
                    path, getattr(asset, "_asset_record", None)
                )
            ):
                return False
    except (OSError, PhotosServiceException):
        return False
    return True


def _verify_archive(
    candidate: _RetentionCandidate,
    options: PhotoSyncOptions,
    state: PhotoSyncState,
    registry: PhotoSyncState,
    scope: str,
    new_parents: set[Path],
    result: PhotoSyncResult,
) -> bool:
    """Revalidate the archive after the entire scan and before remote removal."""
    asset = candidate.asset
    if options.xmp_sidecar and any(
        not verified_xmp_sidecar(
            _safe_target_path(options.directory, entry.relative_path),
            getattr(asset, "_asset_record", None),
        )
        for entry in candidate.entries
        if not entry.resource_key.endswith("_video")
    ):
        _record_skip(result, asset.id, "remote", asset.filename, "unverified-xmp")
        return False
    if getattr(
        asset, "_download_refreshes", 0
    ) != candidate.refreshes or not _protect_archive(
        options.directory,
        state,
        registry,
        scope,
        candidate.entries,
        candidate.expected,
        new_parents,
    ):
        _record_skip(result, asset.id, "remote", asset.filename, "unverified-originals")
        return False
    return True


def _protect_archive(
    directory: Path,
    state: PhotoSyncState,
    registry: PhotoSyncState,
    scope: str,
    entries: list[SyncedPhotoResource],
    expected: int,
    new_parents: set[Path],
) -> bool:
    if len(entries) != expected or not all(
        entry.size is not None
        and not entry.edited
        and _owned_verified(
            registry,
            _claimant(scope, entry.asset_id, entry.resource_key),
            _safe_target_path(directory, entry.relative_path),
            entry,
        )
        for entry in entries
    ):
        return False
    for entry in entries:
        protected: SyncedPhotoResource = replace(entry, archived=True)
        _store_claim(
            registry, _claimant(scope, entry.asset_id, entry.resource_key), protected
        )
        state.upsert_resource(protected)
    return _durable_archive(directory, entries, new_parents) and all(
        _owned_verified(
            registry,
            _claimant(scope, entry.asset_id, entry.resource_key),
            _safe_target_path(directory, entry.relative_path),
            entry,
        )
        for entry in entries
    )


def _durable_archive(
    directory: Path, entries: list[SyncedPhotoResource], new_parents: set[Path]
) -> bool:
    """Flush the archive bytes, registry and containing directory entries."""
    base = directory.resolve()
    parents = new_parents | {base, base.parent, base / SYNC_STATE_DIRECTORY}
    try:
        for entry in entries:
            path = _safe_target_path(base, entry.relative_path)
            with path.open("rb") as handle:
                os.fsync(handle.fileno())
            parent = path.parent
            while parent != base:
                parents.add(parent)
                parent = parent.parent
        # Flush children before their parents.
        for parent in sorted(parents, key=lambda path: len(path.parts), reverse=True):
            fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    except OSError:
        return False
    return True
