"""Tests for the Photos sync engine and state backend."""

# pylint: disable=protected-access

from __future__ import annotations

import base64
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import errno
import os
from pathlib import Path
import sqlite3
import stat
import struct
import tempfile
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest

from pyicloud.common.cloudkit import CKRecord
from pyicloud.services.photos import (
    PhotoAsset,
    PhotoResource,
    PhotosService,
    PhotosServiceException,
    PhotoSyncOptions,
    run_photo_sync,
    watch_photo_sync,
)
from pyicloud.services.photos import materialize as materialize_module
from pyicloud.services.photos import sync as sync_module
from pyicloud.services.photos._xmp_export import XmpExporter, XmpOutcome, xmp_scope
from pyicloud.services.photos.state import (
    MemoryPhotoSyncState,
    SQLitePhotoSyncState,
    SyncedPhotoResource,
    create_photo_sync_state,
    lock_photo_destination,
)

TEST_BASE = Path(tempfile.gettempdir()) / "python-test-results"
TEST_BASE.mkdir(parents=True, exist_ok=True)
MINIMAL_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8U"
    "HRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/2wBDAQkJCQwLDBgN"
    "DRgyIRwhMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIy"
    "MjIyMjL/wAARCAABAAEDASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQF"
    "BgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEI"
    "I0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNk"
    "ZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLD"
    "xMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEB"
    "AQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJB"
    "UQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZH"
    "SElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaan"
    "qKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oA"
    "DAMBAAIRAxEAPwD3+iiigD//2Q=="
)


class DummyAlbumContainer(list["DummyAlbum"]):
    """Album container fixture for sync tests."""

    def find(self, name: str | None) -> DummyAlbum | None:
        """Return the album matching the given name, or None."""
        if name is None:
            return None
        for album in self:
            if album.name == name:
                return album
        return None


class DummyAlbum:
    """Album fixture for sync tests."""

    def __init__(self, name: str, assets: list[DummyAsset]) -> None:
        self.name = name
        self.fullname = f"/{name}"
        self._assets = assets

    @property
    def photos(self) -> Iterator[DummyAsset]:
        """Yield this album's assets."""
        return iter(self._assets)


@pytest.fixture(autouse=True)
def fixture_removals(monkeypatch: pytest.MonkeyPatch) -> None:
    """Supply authoritative revisions for the synthetic inventory."""

    def evidence(library: Any, missing: set[str], _active: set[str]) -> dict[str, str]:
        return {
            name: "revision" for name in missing if library.confirms_asset_removed(name)
        }

    monkeypatch.setattr(sync_module, "removal_evidence", evidence)


class DummyLibrary:
    """Library fixture for sync tests."""

    def __init__(self, album: DummyAlbum, *, cursor: str) -> None:
        self.all = album
        self.albums = DummyAlbumContainer([album])
        self._cursor = cursor
        self.zone_id = {"zoneName": "PrimarySync", "ownerRecordName": "test-owner"}

    def sync_cursor(self) -> str:
        """Return the library's sync cursor."""
        return self._cursor

    def confirms_asset_removed(self, asset_id: str) -> bool:
        """Treat the fixture inventory as an authoritative source of removals."""
        return all(asset.id != asset_id for asset in self.all.photos)

    def recently_added(self) -> DummyAlbum:
        """Return every photo in the library."""
        return self.all


class DummyService:
    """Minimal service surface consumed by the sync engine."""

    def __init__(self, album: DummyAlbum, *, cursor: str) -> None:
        self.all = album
        self.albums = DummyAlbumContainer([album])
        self.libraries = {"root": DummyLibrary(album, cursor=cursor)}
        self.params = {"dsid": "test-account"}
        self._cursor = cursor

    def sync_cursor(self) -> str:
        """Return the service's sync cursor."""
        return self._cursor


class DummyAsset:
    """Photo asset fixture for sync-engine tests."""

    def __init__(
        self,
        asset_id: str,
        filename: str,
        *,
        item_type: str = "image",
        is_live_photo: bool = False,
        added_days_ago: int = 0,
        asset_date: datetime | None = None,
        added_date: datetime | None = None,
        resources: dict[str, PhotoResource] | None = None,
        asset_record: dict[str, Any] | None = None,
        payloads: dict[str, bytes] | None = None,
    ) -> None:
        self.id = asset_id
        self.master_id = asset_id
        self.filename = filename
        self.item_type = item_type
        self.is_live_photo = is_live_photo
        resolved_asset_date = asset_date
        if resolved_asset_date is None:
            resolved_asset_date = datetime.now(timezone.utc) - timedelta(
                days=added_days_ago
            )
        self.asset_date: datetime | None = resolved_asset_date
        self.added_date: datetime | None = (
            added_date if added_date is not None else resolved_asset_date
        )
        self.downloaded_versions: list[str] = []
        self.deleted = False
        self._asset_record = asset_record or {"fields": {"assetDate": {"value": 0}}}
        self._payloads = payloads or {}
        self.resources = (
            resources
            if resources is not None
            else {
                "original": PhotoResource(
                    key="original",
                    filename=filename,
                    url=f"https://example.com/{asset_id}/original",
                    size=len(
                        self._payloads.get("original", f"{asset_id}:original".encode())
                    ),
                    type="public.jpeg",
                    checksum=f"checksum-{asset_id}",
                )
            }
        )

    def download(self, version: str = "original", **kwargs: Any) -> bytes:
        """Record the download and return the requested version's payload."""
        _ = kwargs
        self.downloaded_versions.append(version)
        return self._payloads.get(version, f"{self.id}:{version}".encode())

    def delete(self) -> bool:
        """Mark the asset as deleted and confirm success."""
        self.deleted = True
        return True


def test_sqlite_photo_sync_state_round_trip() -> None:
    """The SQLite sync state should persist manifest rows and sync cursors."""

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-state-", dir=TEST_BASE))
    try:
        db_path = temp_dir / "photos-sync.sqlite3"
        with SQLitePhotoSyncState(db_path) as state:
            state.set_sync_cursor("cursor-1")
            state.upsert_resource(
                resource=SyncedPhotoResource(
                    asset_id="asset-1",
                    resource_key="original",
                    relative_path="2026/04/photo.jpg",
                    size=42,
                    checksum="checksum-1",
                    downloaded_at="2026-04-01T00:00:00+00:00",
                )
            )
            row = state.get_resource("asset-1", "original")

        assert row is not None
        assert row.relative_path == "2026/04/photo.jpg"
        assert row.checksum == "checksum-1"

        with SQLitePhotoSyncState(db_path) as state:
            assert state.get_sync_cursor() == "cursor-1"
            assert state.resource_count() == 1
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_create_photo_sync_state_selects_expected_backend() -> None:
    """Sync runs should choose ephemeral or SQLite state through the factory."""

    db_path = TEST_BASE / "photos-sync-factory.sqlite3"

    assert isinstance(create_photo_sync_state(db_path), SQLitePhotoSyncState)
    assert isinstance(
        create_photo_sync_state(db_path, ephemeral=True),
        MemoryPhotoSyncState,
    )


def test_run_photo_sync_downloads_and_persists_manifest() -> None:
    """A sync run should write files, manifest entries, and the latest cursor."""

    asset = DummyAsset("asset-1", "photo.jpg")
    service = DummyService(DummyAlbum("All Photos", [asset]), cursor="cursor-1")

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-run-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        result = run_photo_sync(
            service,
            PhotoSyncOptions(directory=output_dir, state_dir=state_dir),
        )

        assert result.downloaded_count == 1
        assert (output_dir / "photo.jpg").read_bytes() == b"asset-1:original"
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            manifest = state.get_resource("asset-1", "original")
            assert manifest is not None
            assert manifest.relative_path == "photo.jpg"
            assert state.get_sync_cursor() == "cursor-1"
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_sanitizes_remote_filenames() -> None:
    """Remote filenames must not escape the configured output directory."""

    asset = DummyAsset("asset-escape", "../escape.jpg")
    service = DummyService(DummyAlbum("All Photos", [asset]), cursor="cursor-escape")

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-escape-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        result = run_photo_sync(
            service,
            PhotoSyncOptions(directory=output_dir, state_dir=state_dir),
        )

        assert result.downloaded_count == 1
        assert (output_dir / "escape.jpg").read_bytes() == b"asset-escape:original"
        assert not (temp_dir / "escape.jpg").exists()
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            manifest = state.get_resource("asset-escape", "original")
            assert manifest is not None
            assert manifest.relative_path == "escape.jpg"
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_sanitizes_folder_structure_paths() -> None:
    """Folder structure output should stay under the configured directory."""

    asset = DummyAsset(
        "asset-folder-escape",
        "photo.jpg",
        asset_date=datetime(2026, 4, 21, tzinfo=timezone.utc),
    )
    service = DummyService(
        DummyAlbum("All Photos", [asset]), cursor="cursor-folder-escape"
    )

    temp_dir = Path(
        tempfile.mkdtemp(prefix="photos-sync-folder-escape-", dir=TEST_BASE)
    )
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        result = run_photo_sync(
            service,
            PhotoSyncOptions(
                directory=output_dir,
                state_dir=state_dir,
                folder_structure="../{:%Y}/../../nested",
            ),
        )

        assert result.downloaded_count == 1
        assert (output_dir / "2026" / "nested" / "photo.jpg").exists()
        assert not (temp_dir / "nested" / "photo.jpg").exists()
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            manifest = state.get_resource("asset-folder-escape", "original")
            assert manifest is not None
            assert manifest.relative_path == "2026/nested/photo.jpg"
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_auto_delete_removes_stale_files() -> None:
    """Auto-delete should remove previously tracked files absent from the latest run."""

    first_service = DummyService(
        DummyAlbum("All Photos", [DummyAsset("asset-1", "old.jpg")]),
        cursor="cursor-1",
    )
    second_service = DummyService(
        DummyAlbum("All Photos", [DummyAsset("asset-2", "new.jpg")]),
        cursor="cursor-2",
    )

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-delete-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        run_photo_sync(
            first_service,
            PhotoSyncOptions(directory=output_dir, state_dir=state_dir),
        )
        assert (
            run_photo_sync(
                second_service,
                PhotoSyncOptions(
                    directory=output_dir, state_dir=state_dir, auto_delete=True
                ),
            ).deleted_count
            == 0
        )
        result = run_photo_sync(
            second_service,
            PhotoSyncOptions(
                directory=output_dir,
                state_dir=state_dir,
                auto_delete=True,
            ),
        )

        assert result.deleted_count == 1
        assert not (output_dir / "old.jpg").exists()
        assert (output_dir / "new.jpg").exists()
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_auto_delete_ignores_unsafe_stale_paths() -> None:
    """Auto-delete must not remove paths outside the configured output directory."""

    service = DummyService(DummyAlbum("All Photos", []), cursor="cursor-clean")

    temp_dir = Path(
        tempfile.mkdtemp(prefix="photos-sync-unsafe-delete-", dir=TEST_BASE)
    )
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        output_dir.mkdir()
        outside_path = temp_dir / "outside.jpg"
        outside_path.write_bytes(b"keep")

        options = PhotoSyncOptions(directory=output_dir, state_dir=state_dir)
        with SQLitePhotoSyncState(options.state_path()) as state:
            state.upsert_resource(
                SyncedPhotoResource(
                    asset_id="asset-stale",
                    resource_key="original",
                    relative_path="../outside.jpg",
                    size=None,
                    checksum=None,
                    downloaded_at="2026-04-21T00:00:00+00:00",
                )
            )

        run_photo_sync(
            service,
            PhotoSyncOptions(
                directory=output_dir, state_dir=state_dir, auto_delete=True
            ),
        )
        result = run_photo_sync(
            service,
            PhotoSyncOptions(
                directory=output_dir,
                state_dir=state_dir,
                auto_delete=True,
            ),
        )

        assert outside_path.read_bytes() == b"keep"
        assert result.deleted_count == 0
        assert result.skipped_count == 1
        assert result.items[0].reason == "unsafe-path"
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            assert state.get_resource("asset-stale", "original") is not None
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_skips_resource_when_safe_target_path_rejects() -> None:
    """Unexpected path validation failures should skip the resource and continue."""

    service = DummyService(
        DummyAlbum(
            "All Photos",
            [
                DummyAsset("asset-unsafe", "unsafe.jpg"),
                DummyAsset("asset-safe", "safe.jpg"),
            ],
        ),
        cursor="cursor-path-validation",
    )

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-path-reject-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        original_safe_target_path = sync_module._safe_target_path

        def reject_one_path(directory: Path, relative_path: str) -> Path:
            if relative_path == "unsafe.jpg":
                raise PhotosServiceException("unsafe test path")
            return original_safe_target_path(directory, relative_path)

        with patch(
            "pyicloud.services.photos.sync._safe_target_path",
            side_effect=reject_one_path,
        ):
            result = run_photo_sync(
                service,
                PhotoSyncOptions(directory=output_dir, state_dir=state_dir),
            )

        assert result.skipped_count == 1
        assert result.downloaded_count == 1
        assert any(item.reason == "unsafe-path" for item in result.items)
        assert not (output_dir / "unsafe.jpg").exists()
        assert (output_dir / "safe.jpg").exists()
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            assert state.get_sync_cursor() is None
            assert state.get_resource("asset-unsafe", "original") is None
            assert state.get_resource("asset-safe", "original") is not None
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_auto_delete_continues_when_unlink_fails() -> None:
    """Auto-delete should skip locked files without corrupting sync state."""

    first_service = DummyService(
        DummyAlbum(
            "All Photos",
            [
                DummyAsset("asset-old-1", "old-1.jpg"),
                DummyAsset("asset-old-2", "old-2.jpg"),
            ],
        ),
        cursor="cursor-1",
    )
    second_service = DummyService(
        DummyAlbum("All Photos", [DummyAsset("asset-new", "new.jpg")]),
        cursor="cursor-2",
    )

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-delete-error-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        run_photo_sync(
            first_service,
            PhotoSyncOptions(directory=output_dir, state_dir=state_dir),
        )

        original_replace = os.replace
        assert (
            run_photo_sync(
                second_service,
                PhotoSyncOptions(
                    directory=output_dir, state_dir=state_dir, auto_delete=True
                ),
            ).deleted_count
            == 0
        )

        def flaky_replace(source: Path, destination: Path) -> None:
            if source.name == "old-1.jpg":
                raise OSError("locked")
            original_replace(source, destination)

        with patch(
            "pyicloud.services.photos.sync.os.replace", side_effect=flaky_replace
        ):
            result = run_photo_sync(
                second_service,
                PhotoSyncOptions(
                    directory=output_dir,
                    state_dir=state_dir,
                    auto_delete=True,
                ),
            )

        assert result.deleted_count == 1
        assert (output_dir / "old-1.jpg").exists()
        assert not (output_dir / "old-2.jpg").exists()
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            assert state.get_resource("asset-old-1", "original") is not None
            assert state.get_resource("asset-old-2", "original") is None
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_dry_run_does_not_create_state() -> None:
    """Preview-only sync runs should avoid creating output directories or state."""

    service = DummyService(
        DummyAlbum("All Photos", [DummyAsset("asset-1", "preview.jpg")]),
        cursor="cursor-preview",
    )

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-preview-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        result = run_photo_sync(
            service,
            PhotoSyncOptions(directory=output_dir, state_dir=state_dir, dry_run=True),
        )

        assert result.listed_count == 1
        assert not output_dir.exists()
        assert not (output_dir / "preview.jpg").exists()
        assert not Path(result.state_path).exists()
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_only_print_does_not_create_output_or_state() -> None:
    """Filename-only previews should leave the filesystem untouched."""

    service = DummyService(
        DummyAlbum("All Photos", [DummyAsset("asset-1", "preview.jpg")]),
        cursor="cursor-print-preview",
    )

    temp_dir = Path(
        tempfile.mkdtemp(prefix="photos-sync-print-preview-", dir=TEST_BASE)
    )
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        result = run_photo_sync(
            service,
            PhotoSyncOptions(
                directory=output_dir,
                state_dir=state_dir,
                only_print_filenames=True,
            ),
        )

        assert result.listed_count == 1
        assert not output_dir.exists()
        assert not Path(result.state_path).exists()
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


@pytest.fixture(name="populated_preview_destination")
def fixture_populated_preview_destination() -> Iterator[tuple[Path, DummyService]]:
    """Create an existing archive and manifest for preview regression tests."""
    destination = Path(tempfile.mkdtemp(prefix="photos-preview-", dir=TEST_BASE))
    try:
        service = DummyService(
            DummyAlbum("All Photos", [DummyAsset("a", "a.jpg")]),
            cursor="cursor",
        )
        run_photo_sync(service, PhotoSyncOptions(directory=destination))
        yield destination, service
    finally:
        for path in sorted(destination.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        destination.rmdir()


def test_preview_rejects_pending_wal(
    populated_preview_destination: tuple[Path, DummyService],
) -> None:
    """Preview cannot modify an active writer's SQLite WAL or shared memory."""
    destination, service = populated_preview_destination
    options = PhotoSyncOptions(directory=destination, dry_run=True)
    with SQLitePhotoSyncState(options.state_path()) as writer:
        writer.set_sync_cursor("new")
        with pytest.raises(PhotosServiceException, match="pending WAL"):
            run_photo_sync(service, options)
        assert writer.get_sync_cursor() == "new"


def test_preview_rejects_changed_snapshot(
    populated_preview_destination: tuple[Path, DummyService],
) -> None:
    """Discard an immutable snapshot when the underlying state changes."""
    destination, service = populated_preview_destination
    with (
        patch.object(
            SQLitePhotoSyncState, "_preview_signature", side_effect=[(1,), (2,)]
        ),
        pytest.raises(PhotosServiceException, match="changed during preview"),
    ):
        run_photo_sync(service, PhotoSyncOptions(directory=destination, dry_run=True))


@pytest.mark.parametrize("mode", ["dry_run", "only_print_filenames"])
def test_populated_preview_preserves_destination(
    populated_preview_destination: tuple[Path, DummyService], mode: str
) -> None:
    """A preview of an existing destination leaves every file unchanged."""
    destination, _ = populated_preview_destination
    service = DummyService(
        DummyAlbum("All Photos", [DummyAsset("a", "a.jpg")]),
        cursor="2",
    )
    before = {
        path.relative_to(destination): path.read_bytes()
        for path in destination.rglob("*")
        if path.is_file()
    }
    run_photo_sync(
        service,
        PhotoSyncOptions(
            directory=destination,
            dry_run=mode == "dry_run",
            only_print_filenames=mode == "only_print_filenames",
        ),
    )
    after = {
        path.relative_to(destination): path.read_bytes()
        for path in destination.rglob("*")
        if path.is_file()
    }
    assert before == after


def test_run_photo_sync_rejects_remote_delete_with_until_found() -> None:
    """Remote deletion must not combine with partial until-found scans."""

    service = DummyService(
        DummyAlbum("All Photos", [DummyAsset("asset-1", "photo.jpg")]),
        cursor="cursor-until-delete",
    )

    options = PhotoSyncOptions(
        directory=Path("/tmp/unused"),
        keep_icloud_recent_days=0,
        until_found=1,
    )

    with pytest.raises(
        PhotosServiceException,
        match="--keep-icloud-recent-days cannot be combined with --until-found",
    ):
        run_photo_sync(service, options)


def test_run_photo_sync_live_photos_respect_video_flags() -> None:
    """Live photo sync should fetch both resources unless video
    downloads are skipped."""

    live_asset = DummyAsset(
        "asset-live",
        "live.jpg",
        is_live_photo=True,
        resources={
            "original": PhotoResource(
                key="original",
                filename="live.jpg",
                url="https://example.com/live/original",
                size=len(b"asset-live:original"),
                type="public.jpeg",
            ),
            "original_video": PhotoResource(
                key="original_video",
                filename="live.mov",
                url="https://example.com/live/video",
                size=len(b"asset-live:original_video"),
                type="com.apple.quicktime-movie",
            ),
        },
    )
    service = DummyService(DummyAlbum("All Photos", [live_asset]), cursor="cursor-live")

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-live-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        first = run_photo_sync(
            service,
            PhotoSyncOptions(directory=output_dir, state_dir=state_dir),
        )
        second = run_photo_sync(
            service,
            PhotoSyncOptions(
                directory=Path(temp_dir) / "skip-output",
                state_dir=Path(temp_dir) / "skip-state",
                skip_videos=True,
            ),
        )

        assert first.downloaded_count == 2
        assert any(item.path.endswith("live.mov") for item in first.items)
        assert second.downloaded_count == 1
        assert all(not item.path.endswith("live.mov") for item in second.items)
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_watch_photo_sync_repeats_runs_and_sleeps_between_iterations() -> None:
    """Watch mode should rerun sync and sleep only between completed iterations."""

    asset = DummyAsset("asset-1", "watch.jpg")
    service = DummyService(DummyAlbum("All Photos", [asset]), cursor="cursor-watch")
    slept: list[float] = []

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-watch-run-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        results = list(
            watch_photo_sync(
                service,
                PhotoSyncOptions(directory=output_dir, state_dir=state_dir),
                interval_seconds=7,
                iterations=2,
                sleep_fn=slept.append,
            )
        )

        assert len(results) == 2
        assert results[0].downloaded_count == 1
        assert results[0].short_circuited is False
        assert results[1].downloaded_count == 0
        assert results[1].short_circuited is True
        assert slept == [7]
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_short_circuit_validates_tracked_file_size() -> None:
    """A matching cursor should not hide a truncated tracked local file."""

    payload = b"complete-image-bytes"
    asset = DummyAsset(
        "asset-sized",
        "photo.jpg",
        payloads={"original": payload},
        resources={
            "original": PhotoResource(
                key="original",
                filename="photo.jpg",
                url="https://example.com/sized/original",
                size=len(payload),
                type="public.jpeg",
            )
        },
    )
    service = DummyService(DummyAlbum("All Photos", [asset]), cursor="cursor-sized")

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-sized-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        first = run_photo_sync(
            service,
            PhotoSyncOptions(directory=output_dir, state_dir=state_dir),
        )
        (output_dir / "photo.jpg").write_bytes(b"bad")
        second = run_photo_sync(
            service,
            PhotoSyncOptions(directory=output_dir, state_dir=state_dir),
        )

        assert first.downloaded_count == 1
        assert second.short_circuited is False
        assert second.downloaded_count == 1
        assert (output_dir / "photo.jpg").read_bytes() == b"bad"
        assert (output_dir / second.items[0].path).read_bytes() == payload
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_align_raw_prefers_requested_representation() -> None:
    """RAW alignment should swap original and alternative resources when requested."""

    raw_asset = DummyAsset(
        "asset-raw",
        "IMG_0001.JPG",
        resources={
            "original": PhotoResource(
                key="original",
                filename="IMG_0001.JPG",
                url="https://example.com/raw/jpeg",
                size=len(b"asset-raw:original"),
                type="public.jpeg",
            ),
            "alternative": PhotoResource(
                key="alternative",
                filename="IMG_0001.CR2",
                url="https://example.com/raw/cr2",
                size=len(b"asset-raw:alternative"),
                type="com.canon.cr2-raw-image",
            ),
        },
    )
    service = DummyService(DummyAlbum("All Photos", [raw_asset]), cursor="cursor-raw")

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-raw-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        default_result = run_photo_sync(
            service,
            PhotoSyncOptions(directory=output_dir, state_dir=state_dir),
        )
        raw_result = run_photo_sync(
            service,
            PhotoSyncOptions(
                directory=temp_dir / "raw-output",
                state_dir=temp_dir / "raw-state",
                align_raw="original",
            ),
        )

        assert default_result.downloaded_count == 1
        assert raw_result.downloaded_count == 1
        assert (output_dir / "IMG_0001.JPG").exists()
        assert (temp_dir / "raw-output" / "IMG_0001.CR2").exists()
        assert raw_asset.downloaded_versions == ["original", "alternative"]
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_writes_xmp_sidecar() -> None:
    """XMP sidecar export should write metadata next to downloaded photo files."""

    asset = DummyAsset(
        "asset-xmp",
        "photo.jpg",
        asset_record={
            "fields": {
                "captionEnc": {"value": "VGl0bGUgSGVyZQ=="},
                "assetDate": {"value": 1711929600000},
                "isFavorite": {"value": 1},
            }
        },
    )
    service = DummyService(DummyAlbum("All Photos", [asset]), cursor="cursor-xmp")

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-xmp-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        run_photo_sync(
            service,
            PhotoSyncOptions(
                directory=output_dir,
                state_dir=state_dir,
                xmp_sidecar=True,
            ),
        )

        sidecar_path = output_dir / "photo.jpg.xmp"
        assert sidecar_path.exists()
        xml_text = sidecar_path.read_text(encoding="utf-8")
        assert "Title Here" in xml_text
        assert "pyicloud photos-cloudkit" in xml_text
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_sets_exif_datetime_for_jpegs_without_exif() -> None:
    """EXIF datetime export should populate empty JPEG timestamps."""

    asset = DummyAsset(
        "asset-exif",
        "photo.jpg",
        asset_date=datetime(2026, 4, 21, tzinfo=timezone.utc),
        payloads={"original": MINIMAL_JPEG},
    )
    service = DummyService(DummyAlbum("All Photos", [asset]), cursor="cursor-exif")

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-exif-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        run_photo_sync(
            service,
            PhotoSyncOptions(
                directory=output_dir,
                state_dir=state_dir,
                set_exif_datetime=True,
            ),
        )

        downloaded = output_dir / "photo.jpg"
        contents = downloaded.read_bytes()
        assert b"Exif\x00\x00" in contents
        assert b"DateTimeOriginal" not in contents
        assert b"2026:" in contents
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_set_exif_datetime_preserves_asset_wall_clock_timezone() -> None:
    """EXIF insertion should not convert asset timestamps to the local timezone."""

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-exif-tz-", dir=TEST_BASE))
    try:
        path = temp_dir / "photo.jpg"
        path.write_bytes(MINIMAL_JPEG)
        taken_at = datetime(
            2026,
            1,
            1,
            23,
            30,
            tzinfo=timezone(timedelta(hours=-5)),
        )

        materialize_module.set_exif_datetime_if_missing(path, taken_at)

        assert b"2026:01:01 23:30:00" in path.read_bytes()
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_jpeg_has_exif_datetime_reads_big_endian_ifd_offsets() -> None:
    """Big-endian EXIF payloads should be inspected without inserting duplicates."""

    timestamp = b"2026:04:21 12:34:56\x00"
    tiff = (
        b"MM"
        + struct.pack(">H", 42)
        + struct.pack(">I", 8)
        + struct.pack(">H", 1)
        + struct.pack(">HHII", 0x0132, 2, len(timestamp), 26)
        + struct.pack(">I", 0)
        + timestamp
    )
    payload = b"Exif\x00\x00" + tiff
    segment = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    jpeg_bytes = b"\xff\xd8" + segment + b"\xff\xd9"

    assert materialize_module._jpeg_has_exif_datetime(jpeg_bytes) is True


def test_run_photo_sync_keep_icloud_recent_days_deletes_old_remote_assets() -> None:
    """Old assets should be deleted remotely once they are confirmed locally."""

    old_asset = DummyAsset("asset-old", "old.jpg", added_days_ago=10)
    service = DummyService(DummyAlbum("All Photos", [old_asset]), cursor="cursor-keep")

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-keep-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        result = run_photo_sync(
            service,
            PhotoSyncOptions(
                directory=output_dir,
                state_dir=state_dir,
                keep_icloud_recent_days=0,
            ),
        )

        assert old_asset.deleted is True
        assert result.deleted_count == 1
        assert any(item.reason == "keep-icloud-recent-days" for item in result.items)
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


class _RefreshingAsset(DummyAsset):
    """Asset whose first download exposes a refreshed Live Photo companion."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._download_refreshes = 0
        self._refreshed = False

    def download(self, version: str = "original", **kwargs: Any) -> bytes:
        data = super().download(version, **kwargs)
        if not self._refreshed:
            self._refreshed = True
            self._download_refreshes += 1
            self.resources["original_video"] = PhotoResource(
                key="original_video",
                filename=self.filename,
                url="https://example.com/asset-old/video",
                size=len(b"video"),
                type="com.apple.quicktime-movie",
            )
        return data


def test_run_photo_sync_defers_deletion_when_download_refreshes() -> None:
    """A refreshed companion must be confirmed locally before remote deletion."""

    asset = _RefreshingAsset(
        "asset-old",
        "old.jpg",
        added_days_ago=10,
        is_live_photo=True,
        payloads={"original_video": b"video"},
    )
    service = DummyService(DummyAlbum("All Photos", [asset]), cursor="cursor-refresh")
    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-refresh-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        options = PhotoSyncOptions(
            directory=output_dir,
            state_dir=state_dir,
            keep_icloud_recent_days=0,
        )
        first = run_photo_sync(service, options)
        assert first.downloaded_count == 1
        assert asset._download_refreshes == 1
        assert asset.deleted is False
        assert first.deleted_count == 0

        # Next pass sees the refreshed companion and confirms both locally.
        second = run_photo_sync(service, options)
        assert second.downloaded_count == 1
        assert asset.downloaded_versions == ["original", "original_video"]
        assert asset.deleted is True
        assert second.deleted_count == 1
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_invalidates_cursor_when_download_refreshes() -> None:
    """A refresh-expanded pass must not allow the next default run to short-circuit."""

    asset = _RefreshingAsset(
        "asset-refresh-cursor",
        "live.jpg",
        is_live_photo=True,
        payloads={"original_video": b"video"},
    )
    service = DummyService(
        DummyAlbum("All Photos", [asset]), cursor="cursor-refresh-default"
    )
    temp_dir = Path(
        tempfile.mkdtemp(prefix="photos-sync-refresh-cursor-", dir=TEST_BASE)
    )
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        options = PhotoSyncOptions(directory=output_dir, state_dir=state_dir)

        first = run_photo_sync(service, options)
        assert first.downloaded_count == 1
        assert first.short_circuited is False
        assert asset._download_refreshes == 1
        with create_photo_sync_state(options.state_path()) as state:
            assert state.get_sync_cursor() is None

        second = run_photo_sync(service, options)
        assert second.short_circuited is False
        assert second.downloaded_count == 1
        assert asset.downloaded_versions == ["original", "original_video"]
        with create_photo_sync_state(options.state_path()) as state:
            assert state.get_sync_cursor() == "cursor-refresh-default"

        third = run_photo_sync(service, options)
        assert third.short_circuited is True
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_recent_uses_asset_date_when_added_date_missing() -> None:
    """Recent filtering should fall back to asset_date when added_date is missing."""

    recent_asset = DummyAsset(
        "asset-recent",
        "recent.jpg",
        asset_date=datetime.now(timezone.utc) - timedelta(hours=1),
        added_date=None,
    )
    old_asset = DummyAsset(
        "asset-old",
        "old.jpg",
        asset_date=datetime.now(timezone.utc) - timedelta(days=10),
        added_date=None,
    )
    recent_asset.added_date = None
    old_asset.added_date = None
    service = DummyService(
        DummyAlbum("All Photos", [recent_asset, old_asset]),
        cursor="cursor-recent-fallback",
    )

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-recent-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        result = run_photo_sync(
            service,
            PhotoSyncOptions(directory=output_dir, state_dir=state_dir, recent=1),
        )

        assert result.downloaded_count == 1
        assert (output_dir / "recent.jpg").exists()
        assert not (output_dir / "old.jpg").exists()
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


def test_run_photo_sync_keep_icloud_recent_days_skips_assets_without_asset_date() -> (
    None
):
    """Remote deletion should not run when asset_date is missing."""

    undated_asset = DummyAsset("asset-undated", "undated.jpg")
    undated_asset.asset_date = None
    service = DummyService(DummyAlbum("All Photos", [undated_asset]), cursor="cursor")

    temp_dir = Path(tempfile.mkdtemp(prefix="photos-sync-undated-", dir=TEST_BASE))
    try:
        output_dir = temp_dir / "output"
        state_dir = temp_dir / "state"
        result = run_photo_sync(
            service,
            PhotoSyncOptions(
                directory=output_dir,
                state_dir=state_dir,
                keep_icloud_recent_days=0,
            ),
        )

        assert undated_asset.deleted is False
        assert result.deleted_count == 0
    finally:
        for path in sorted(temp_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        temp_dir.rmdir()


@contextmanager
def _review_temp() -> Generator[Path, None, None]:
    folder = Path(tempfile.mkdtemp(prefix="photos-review-", dir=TEST_BASE))
    try:
        yield folder
    finally:
        for path in sorted(folder.rglob("*"), reverse=True):
            if path.is_symlink() or path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        folder.rmdir()


def _sync_case(
    directory: Path, assets: list[Any], cursor: str = "cursor", **settings: Any
) -> Any:
    service = DummyService(DummyAlbum("All Photos", assets), cursor=cursor)
    return run_photo_sync(service, PhotoSyncOptions(directory=directory, **settings))


@pytest.mark.parametrize("days", [0, 365])
@pytest.mark.parametrize("dry_run", [True, False])
def test_conflicting_deletion_policies(days: int, dry_run: bool) -> None:
    """Reject both deletion modes before disk creation."""
    with _review_temp() as folder:
        destination = Path(folder) / "output"
        with pytest.raises(PhotosServiceException, match="cannot be combined"):
            _sync_case(
                destination,
                [],
                auto_delete=True,
                keep_icloud_recent_days=days,
                dry_run=dry_run,
            )
        assert not destination.exists()


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"library": "shared"}, "--auto-delete requires"),
        ({"albums": ("Favorites",)}, "--auto-delete requires"),
        ({"recent": 30}, "--auto-delete requires"),
        ({"skip_videos": True}, "--auto-delete requires"),
        ({"skip_live_photos": True}, "--auto-delete requires"),
        ({"only_print_filenames": True}, "--auto-delete.*--only-print-filenames"),
        (
            {
                "auto_delete": False,
                "keep_icloud_recent_days": 0,
                "only_print_filenames": True,
            },
            "--keep-icloud-recent-days.*--only-print-filenames",
        ),
    ],
)
@pytest.mark.parametrize("dry_run", [True, False])
def test_reject_incompatible_cleanup_before_service_access(
    settings: dict[str, Any], message: str, dry_run: bool
) -> None:
    """Invalid cleanup requests cannot access the service or create state."""

    class UnavailableService:
        """Service that fails if validation allows access."""

        @property
        def params(self) -> dict[str, str]:
            """Fail immediately if the service is accessed."""
            raise AssertionError("Invalid options reached service access")

    with _review_temp() as folder:
        destination = folder / "output"
        kwargs: dict[str, Any] = {"auto_delete": True, "dry_run": dry_run}
        kwargs.update(settings)
        options = PhotoSyncOptions(directory=destination, **kwargs)
        with pytest.raises(PhotosServiceException, match=message):
            run_photo_sync(UnavailableService(), options)
        with pytest.raises(PhotosServiceException, match=message):
            next(watch_photo_sync(UnavailableService(), options, interval_seconds=1))
        assert not destination.exists()


@pytest.mark.parametrize("dry_run", [True, False])
def test_allow_scoped_exports_without_cleanup(dry_run: bool) -> None:
    """Inventory restrictions are still valid for nondestructive exports."""
    options = PhotoSyncOptions(
        directory=TEST_BASE,
        library="shared",
        albums=("Favorites",),
        recent=30,
        skip_videos=True,
        skip_live_photos=True,
        only_print_filenames=True,
        dry_run=dry_run,
    )
    sync_module.validate_photo_sync_options(options)


@pytest.mark.parametrize("payload", [b"", b"x", b"01234567890"])
def test_invalid_download_keeps_remote(payload: bytes) -> None:
    """Incorrect sizes cannot publish a file or authorize retention."""
    with _review_temp() as folder:
        destination = Path(folder)
        asset = DummyAsset("a", "a.jpg", payloads={"original": payload})
        asset.resources["original"].size = 10
        result = _sync_case(destination, [asset], keep_icloud_recent_days=0)
        assert not asset.deleted
        assert result.downloaded_count == 0
        assert not (destination / "a.jpg").exists()
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            assert state.resource_count() == 0
            assert state.get_sync_cursor() is None


def test_unknown_size_blocks_retention() -> None:
    """Missing size allows export but cannot establish a full original."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        asset.resources["original"].size = None
        result = _sync_case(Path(folder), [asset], keep_icloud_recent_days=0)
        assert result.downloaded_count == 1
        assert not asset.deleted


def test_edited_local_file_is_preserved_and_retention_deferred() -> None:
    """Local content identity cannot be inferred from length."""
    with _review_temp() as folder:
        destination = Path(folder)
        asset = DummyAsset("a", "a.jpg")
        _sync_case(destination, [asset])
        path = destination / "a.jpg"
        path.write_bytes(b"Z" * 10)
        result = _sync_case(destination, [asset], keep_icloud_recent_days=0)
        assert not result.short_circuited
        assert not asset.deleted
        assert path.read_bytes() == b"Z" * 10
        assert (destination / result.items[0].path).read_bytes() == b"a:original"


@pytest.mark.parametrize("kind", ["thumb", "medium", "alternative", "sidecar", "live"])
def test_incomplete_original_selection_blocks_retention(kind: str) -> None:
    """Preview-only and partial compound assets are not complete archives."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg", is_live_photo=kind == "live")
        if kind != "live":
            resource = PhotoResource(
                key=kind,
                filename=f"{kind}.jpg",
                url="https://example.invalid",
                size=len(f"a:{kind}"),
                type="public.jpeg",
            )
            if kind in {"thumb", "medium"}:
                asset.resources = {kind: resource}
            else:
                asset.resources[kind] = resource
        result = _sync_case(Path(folder), [asset], keep_icloud_recent_days=0)
        assert result.downloaded_count == 1
        assert not asset.deleted


def test_occupied_and_relocated_paths_are_preserved() -> None:
    """An unmanaged path remains untouched and the suffix is reused."""
    with _review_temp() as folder:
        destination = Path(folder) / "before"
        destination.mkdir()
        (destination / "a.jpg").write_bytes(b"local only")
        asset = DummyAsset("a", "a.jpg")
        result = _sync_case(destination, [asset])
        saved = result.items[0].path
        assert saved != "a.jpg"
        assert (destination / "a.jpg").read_bytes() == b"local only"
        assert _sync_case(destination, [asset], "2").downloaded_count == 0
        moved = destination.with_name("after")
        destination.rename(moved)
        (moved / saved).write_bytes(b"local edit")
        result = _sync_case(moved, [asset])
        assert (moved / saved).read_bytes() == b"local edit"
        assert (moved / result.items[0].path).read_bytes() == b"a:original"


def test_incomplete_inventory_preserves_tracked_files_and_recovers() -> None:
    """Missing resource metadata proves neither removal nor completion."""
    with _review_temp() as folder:
        destination = Path(folder)
        a, b = DummyAsset("a", "a.jpg"), DummyAsset("b", "b.jpg")
        _sync_case(destination, [a])
        a_resources, b_resources = a.resources, b.resources
        a.resources = {}
        b.resources = {}
        result = _sync_case(destination, [a, b], "2", auto_delete=True)
        assert result.deleted_count == 0
        assert (destination / "a.jpg").exists()
        a.resources, b.resources = a_resources, b_resources
        result = _sync_case(destination, [a, b], "2")
        assert not result.short_circuited
        assert (destination / "b.jpg").exists()


def test_early_stop_does_not_save_complete_cursor() -> None:
    """A subsequent full pass recovers skipped assets even at the same cursor."""
    with _review_temp() as folder:
        destination = Path(folder)
        a, b = DummyAsset("a", "a.jpg"), DummyAsset("b", "b.jpg")
        _sync_case(destination, [a])
        _sync_case(destination, [a, b], "2", until_found=1)
        result = _sync_case(destination, [a, b], "2")
        assert not result.short_circuited
        assert (destination / "b.jpg").exists()


@pytest.mark.parametrize("delete_result", [True, False])
def test_archive_protection_survives_policy_switch(delete_result: bool) -> None:
    """Persist protection before deletion, even when confirmation is lost."""
    with _review_temp() as folder:
        destination = Path(folder)
        a = DummyAsset("a", "a.jpg")
        with patch.object(a, "delete", return_value=delete_result) as delete:
            _sync_case(destination, [a], keep_icloud_recent_days=0)
            delete.assert_called_once()
        assert _sync_case(destination, [], "2", auto_delete=True).deleted_count == 0
        result = _sync_case(destination, [], "2", auto_delete=True)
        assert result.deleted_count == 0
        assert (destination / "a.jpg").exists()


def test_exif_failure_never_publishes_invalid_file() -> None:
    """A truncated staging file must not replace the previously saved original."""
    with _review_temp() as folder:
        destination = Path(folder)
        a = DummyAsset("a", "a.jpg", payloads={"original": MINIMAL_JPEG})
        _sync_case(destination, [a])

        def fail_after_truncation(path: Path, _data: bytes) -> int:
            with path.open("wb"):
                raise OSError("write failed")

        with patch.object(Path, "write_bytes", fail_after_truncation):
            result = _sync_case(
                destination, [a], "2", set_exif_datetime=True, keep_icloud_recent_days=0
            )
        assert not a.deleted
        assert result.downloaded_count == 0
        assert (destination / "a.jpg").read_bytes() == MINIMAL_JPEG
        assert not list(destination.glob(".pyicloud-sync-*"))
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            assert state.get_sync_cursor() is None


def test_account_mismatch_rejects_cleanup() -> None:
    """A second account cannot adopt the first account's manifest."""
    with _review_temp() as folder:
        destination = Path(folder)
        _sync_case(destination, [DummyAsset("a", "a.jpg")])
        second = DummyService(DummyAlbum("All Photos", []), cursor="2")
        second.params["dsid"] = "other-account"
        with pytest.raises(PhotosServiceException, match="another account"):
            run_photo_sync(
                second, PhotoSyncOptions(directory=destination, auto_delete=True)
            )
        assert (destination / "a.jpg").exists()


def test_preview_plans_destruction_without_mutation() -> None:
    """Both local and remote removal preview paths are side-effect free."""
    with _review_temp() as folder:
        destination = Path(folder)
        asset = DummyAsset("a", "a.jpg")
        original = _sync_case(destination, [asset])
        state_path = Path(original.state_path)
        assert _sync_case(destination, [], "2", auto_delete=True).deleted_count == 0
        before = {
            path: path.read_bytes() for path in destination.rglob("*") if path.is_file()
        }
        remote = _sync_case(
            destination, [asset], "2", dry_run=True, keep_icloud_recent_days=0
        )
        local = _sync_case(destination, [], "2", dry_run=True, auto_delete=True)
        assert any(
            item.action == "would-delete" and item.resource_key == "remote"
            for item in remote.items
        )
        assert any(
            item.action == "would-delete" and item.resource_key == "original"
            for item in local.items
        )
        assert not asset.deleted
        assert (destination / "a.jpg").exists()
        assert state_path in before
        assert {
            path: path.read_bytes() for path in destination.rglob("*") if path.is_file()
        } == before


def test_concurrent_publication_does_not_overwrite_existing_file() -> None:
    """An entry that appears after path selection survives atomic publication."""
    with _review_temp() as folder:
        destination = Path(folder)
        path = destination / "a.jpg"
        path.write_bytes(b"other writer")
        with pytest.raises(FileExistsError):
            sync_module._atomic_write_bytes(path, b"photo")
        assert path.read_bytes() == b"other writer"


def test_remote_removal_must_be_confirmed() -> None:
    """An omitted asset with no authoritative deletion evidence survives."""
    with _review_temp() as folder:
        destination = Path(folder)
        _sync_case(destination, [DummyAsset("a", "a.jpg")])
        with patch.object(DummyLibrary, "confirms_asset_removed", return_value=False):
            result = _sync_case(destination, [], "2", auto_delete=True)
        assert result.deleted_count == 0
        assert (destination / "a.jpg").exists()


def test_missing_capture_date_does_not_authorize_retention() -> None:
    """Use the real record parser, whose display date falls back to the epoch."""
    with _review_temp() as destination:
        master = cast(
            CKRecord,
            {
                "recordName": "master",
                "fields": {
                    "resOriginalRes": {
                        "value": {"downloadURL": "https://example.invalid", "size": 4}
                    },
                    "resOriginalFileType": {"value": "public.jpeg"},
                },
            },
        )
        asset = PhotoAsset(
            cast(PhotosService, None),
            master,
            cast(CKRecord, {"recordName": "a", "fields": {}}),
        )
        assert asset.asset_date.timestamp() == 0
        with (
            patch.object(asset, "download", return_value=b"data"),
            patch.object(asset, "delete", return_value=True) as delete,
        ):
            result = _sync_case(destination, [asset], keep_icloud_recent_days=365)
            assert result.downloaded_count == 1
            delete.assert_not_called()


def test_legacy_manifest_recovery_does_not_adopt_unverified_bytes() -> None:
    """Migration invalidates a legacy cursor and preserves its archived files."""
    with _review_temp() as destination:
        options = PhotoSyncOptions(directory=destination)
        state_path = options.state_path()
        state_path.parent.mkdir()
        (destination / "a.jpg").write_bytes(b"old archive")
        conn = sqlite3.connect(state_path)
        try:
            conn.executescript(
                """
                CREATE TABLE sync_meta (key TEXT PRIMARY KEY, value TEXT);
                INSERT INTO sync_meta VALUES('sync_cursor', 'cursor');
                CREATE TABLE synced_resources (
                    asset_id TEXT, resource_key TEXT, relative_path TEXT,
                    size INTEGER, checksum TEXT, downloaded_at TEXT,
                    PRIMARY KEY(asset_id, resource_key)
                );
                INSERT INTO synced_resources
                    VALUES('a','original','a.jpg',11,NULL,NULL);
                """
            )
        finally:
            conn.close()
        assert _sync_case(destination, [], auto_delete=True).deleted_count == 0
        result = _sync_case(destination, [], auto_delete=True)
        assert result.deleted_count == 0
        assert (destination / "a.jpg").read_bytes() == b"old archive"
        with SQLitePhotoSyncState(state_path) as state:
            row = state.get_resource("a", "original")
            assert row is not None
            assert row.archived
            assert row.local_digest is None


def test_destination_lock_rejects_overlapping_writer() -> None:
    """A second writer cannot race cleanup or archive protection."""
    assets = [DummyAsset("a", "a.jpg")]
    with (
        _review_temp() as destination,
        lock_photo_destination(destination),
        pytest.raises(PhotosServiceException, match="destination lock"),
    ):
        _sync_case(destination, assets)


def test_existing_xmp_sidecar_is_preserved() -> None:
    """A sidecar with user edits is not replaced on later syncs."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        first = _sync_case(destination, [asset], xmp_sidecar=True)
        assert first.downloaded_count == 1
        sidecar = destination / "a.jpg.xmp"
        sidecar.write_bytes(b"user metadata")
        _sync_case(destination, [asset], "2", xmp_sidecar=True)
        assert sidecar.read_bytes() == b"user metadata"


def test_cleanup_preserves_changed_tracked_file() -> None:
    """Even a confirmed removal cannot delete a user-modified file."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(destination, [asset])
        path = destination / "a.jpg"
        path.write_bytes(b"0123456789")
        assert _sync_case(destination, [], "2", auto_delete=True).deleted_count == 0
        assert _sync_case(destination, [], "2", auto_delete=True).deleted_count == 0
        assert path.read_bytes() == b"0123456789"


def test_reused_original_without_fingerprint_is_rechecked() -> None:
    """When the revision fingerprint is unknown, compare the remote bytes again."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        asset.resources["original"].checksum = None
        _sync_case(destination, [asset])
        with patch.object(asset, "download", return_value=b"0123456789"):
            result = _sync_case(destination, [asset], "2", keep_icloud_recent_days=0)
            assert result.downloaded_count == 1
            assert not asset.deleted
            assert (destination / result.items[0].path).read_bytes() == b"0123456789"
            assert (destination / "a.jpg").read_bytes() == b"a:original"
            _sync_case(destination, [asset], "3", keep_icloud_recent_days=0)
        assert asset.deleted


def test_retention_requires_durable_directory_entries() -> None:
    """When the directory cannot be flushed, do not request remote deletion."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(destination, [asset])
        with patch("pyicloud.services.photos.sync.os.fsync", side_effect=OSError):
            result = _sync_case(destination, [asset], keep_icloud_recent_days=0)
        assert not asset.deleted
        assert result.deleted_count == 0
        assert (destination / "a.jpg").read_bytes() == b"a:original"


def test_missing_account_blocks_destructive_sync() -> None:
    """Unknown ownership is insufficient for either deletion policy."""
    with _review_temp() as destination:
        service = DummyService(DummyAlbum("All Photos", []), cursor="1")
        service.params.clear()
        with pytest.raises(PhotosServiceException, match="identified account"):
            run_photo_sync(
                service, PhotoSyncOptions(directory=destination, auto_delete=True)
            )


def test_sidecar_creation_race_preserves_other_writer() -> None:
    """A concurrent sidecar creation must not clobber another writer."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(destination, [asset])
        sidecar = destination / "a.jpg.xmp"

        def create_racing_sidecar(_source: Any, path: Path) -> None:
            assert path == sidecar.resolve()
            path.write_bytes(b"user metadata")
            raise FileExistsError

        with patch(
            "pyicloud.services.photos.materialize.os.link",
            side_effect=create_racing_sidecar,
        ):
            _sync_case(destination, [asset], "2", xmp_sidecar=True)
        assert sidecar.read_bytes() == b"user metadata"
        assert not list(destination.glob(".pyicloud-xmp-*"))


def test_xmp_sidecar_respects_umask_permissions() -> None:
    """New sidecars do not inherit mkstemp's restrictive 0600 mode."""

    previous_umask = os.umask(0o022)
    try:
        with _review_temp() as destination:
            asset = DummyAsset("a", "a.jpg")
            _sync_case(destination, [asset], xmp_sidecar=True)
            sidecar = destination / "a.jpg.xmp"
            assert stat.S_IMODE(sidecar.stat().st_mode) == 0o644
    finally:
        os.umask(previous_umask)


def _reject_hard_link(_source: Any, _target: Any) -> None:
    raise OSError(errno.EOPNOTSUPP, "Operation not supported")


def test_xmp_sidecar_fallback_without_hard_links() -> None:
    """Unsupported hard-link filesystems still publish exclusive sidecars."""

    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(destination, [asset])
        sidecar = destination / "a.jpg.xmp"

        with patch(
            "pyicloud.services.photos.materialize.os.link",
            side_effect=_reject_hard_link,
        ):
            _sync_case(destination, [asset], "2", xmp_sidecar=True)

        assert "pyicloud photos-cloudkit" in sidecar.read_text()
        assert not list(destination.glob(".pyicloud-xmp-*"))


def test_xmp_sidecar_fallback_race_preserves_other_writer() -> None:
    """An occupied path created during fallback is never replaced."""

    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(destination, [asset])
        sidecar = destination / "a.jpg.xmp"
        real_open = os.open

        def racing_open(path: Any, flags: int, mode: int = 0o777) -> int:
            if Path(path).resolve() == sidecar.resolve():
                sidecar.write_bytes(b"user metadata")
                raise FileExistsError
            return real_open(path, flags, mode)

        with (
            patch(
                "pyicloud.services.photos.materialize.os.link",
                side_effect=_reject_hard_link,
            ),
            patch(
                "pyicloud.services.photos.materialize.os.open",
                side_effect=racing_open,
            ),
        ):
            _sync_case(destination, [asset], "2", xmp_sidecar=True)

        assert sidecar.read_bytes() == b"user metadata"
        assert not list(destination.glob(".pyicloud-xmp-*"))


def test_xmp_sidecar_unrelated_link_error_propagates() -> None:
    """Only hard-link-unsupported errors trigger the exclusive-write fallback."""

    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(destination, [asset])

        def fail_link(_source: Any, _target: Any) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        with patch(
            "pyicloud.services.photos.materialize.os.link", side_effect=fail_link
        ):
            with pytest.raises(OSError, match="No space left"):
                materialize_module.write_xmp_sidecar(
                    path=destination / "a.jpg",
                    asset_record=asset._asset_record,
                    dry_run=False,
                )
            result = _sync_case(
                destination, [asset], "2", xmp_sidecar=True, keep_icloud_recent_days=0
            )
        assert any(item.reason == "local-metadata-failed" for item in result.items)
        assert not asset.deleted
        assert (destination / "a.jpg").read_bytes() == b"a:original"
        assert not (destination / "a.jpg.xmp").exists()
        assert not list(destination.glob(".pyicloud-xmp-*"))


def test_xmp_sidecar_fallback_cleans_up_on_write_failure() -> None:
    """A failed fallback write removes the partial sidecar."""

    with _review_temp() as destination:
        sidecar = destination / "a.jpg.xmp"
        with (
            patch(
                "pyicloud.services.photos.materialize.os.fsync",
                side_effect=OSError("disk full"),
            ),
            pytest.raises(OSError, match="disk full"),
        ):
            materialize_module._write_exclusive_path(sidecar, b"data")
        assert not sidecar.exists()


def test_xmp_sidecar_fallback_cleanup_keeps_replacement() -> None:
    """Cleanup must not unlink a sidecar replaced by another writer."""

    with _review_temp() as destination:
        sidecar = destination / "a.jpg.xmp"

        def replace_then_fail(_fd: int) -> None:
            sidecar.unlink()
            sidecar.write_bytes(b"user metadata")
            raise OSError("disk full")

        with (
            patch(
                "pyicloud.services.photos.materialize.os.fsync",
                side_effect=replace_then_fail,
            ),
            pytest.raises(OSError, match="disk full"),
        ):
            materialize_module._write_exclusive_path(sidecar, b"data")
        assert sidecar.read_bytes() == b"user metadata"


def test_xmp_sidecar_publish_survives_removed_staging_file() -> None:
    """A staging file removed externally must not fail a published sidecar."""

    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        real_unlink = os.unlink

        def unlink_if_not_staging(path: Any) -> None:
            if Path(path).name.startswith(".pyicloud-xmp-"):
                real_unlink(path)
                raise FileNotFoundError(path)
            real_unlink(path)

        with patch(
            "pyicloud.services.photos.materialize.os.unlink",
            side_effect=unlink_if_not_staging,
        ):
            _sync_case(destination, [asset], xmp_sidecar=True)

        assert "pyicloud photos-cloudkit" in (destination / "a.jpg.xmp").read_text()
        assert not list(destination.glob(".pyicloud-xmp-*"))


def test_archive_protection_across_manifests() -> None:
    """A second manifest cannot take over a path claimed by another target."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        first = destination / "state-a"
        second = destination / "state-b"
        _sync_case(destination, [asset], state_dir=first)
        (destination / "a.jpg").unlink()
        archive = _sync_case(
            destination, [asset], state_dir=second, keep_icloud_recent_days=0
        )
        assert asset.deleted
        archived = destination / archive.items[0].path
        assert archived.name != "a.jpg"
        assert archived.read_bytes() == b"a:original"
        assert (
            _sync_case(
                destination, [], "2", state_dir=first, auto_delete=True
            ).deleted_count
            == 0
        )
        _sync_case(destination, [], "2", state_dir=first, auto_delete=True)
        assert archived.read_bytes() == b"a:original"


@pytest.mark.parametrize(
    "names", [("IMG.JPG", "img.jpg"), ("café.jpg", "cafe\u0301.jpg")]
)
def test_path_aliases_cannot_claim_archives(names: tuple[str, str]) -> None:
    """Case and Unicode aliases must never reuse another resource's claim."""
    with _review_temp() as destination:
        first = DummyAsset("a", names[0], payloads={"original": b"same"})
        second = DummyAsset("b", names[1], payloads={"original": b"same"})
        preview = _sync_case(destination, [first, second], dry_run=True)
        assert preview.items[0].path == names[0]
        assert preview.items[1].path != names[1]
        _sync_case(destination, [first])
        (destination / names[0]).unlink()
        result = _sync_case(destination, [second], "2", keep_icloud_recent_days=0)
        archived = destination / result.items[0].path
        assert second.deleted
        assert result.items[0].path != names[1]
        assert _sync_case(destination, [], "3", auto_delete=True).deleted_count == 0
        _sync_case(destination, [], "3", auto_delete=True)
        assert archived.read_bytes() == b"same"


@pytest.mark.parametrize(
    "field", ["resOriginalAltFingerprint", "resSidecarFingerprint"]
)
def test_compound_fingerprint_blocks_remote_retention(field: str) -> None:
    """An unavailable component can still be established by the fingerprint."""
    with _review_temp() as destination:
        master = CKRecord.model_validate({
            "recordName": "master",
            "recordType": "CPLMaster",
            "fields": {
                "resOriginalRes": {
                    "type": "ASSETID",
                    "value": {"downloadURL": "https://example.invalid", "size": 4},
                },
                "itemType": {"type": "STRING", "value": "public.jpeg"},
                field: {"type": "STRING", "value": "fingerprint"},
            },
        })
        raw = CKRecord.model_validate({
            "recordName": "a",
            "recordType": "CPLAsset",
            "fields": {"assetDate": {"type": "TIMESTAMP", "value": 1000}},
        })
        asset = PhotoAsset(cast(PhotosService, None), master, raw)
        assert asset.has_unarchived_components
        with (
            patch.object(asset, "download", return_value=b"data"),
            patch.object(asset, "delete") as delete,
        ):
            _sync_case(destination, [asset], keep_icloud_recent_days=0)
            delete.assert_not_called()


def test_live_companion_without_file_type_is_archived() -> None:
    """A companion token, not just its type, identifies a Live Photo."""
    with _review_temp() as destination:
        master = CKRecord.model_validate({
            "recordName": "master",
            "recordType": "CPLMaster",
            "fields": {
                "itemType": {"type": "STRING", "value": "public.jpeg"},
                "resOriginalRes": {
                    "type": "ASSETID",
                    "value": {
                        "downloadURL": "https://example.invalid/photo",
                        "size": 4,
                    },
                },
                "resOriginalVidComplRes": {
                    "type": "ASSETID",
                    "value": {
                        "downloadURL": "https://example.invalid/video",
                        "size": 5,
                    },
                },
            },
        })
        raw = CKRecord.model_validate({
            "recordName": "a",
            "recordType": "CPLAsset",
            "fields": {"assetDate": {"type": "TIMESTAMP", "value": 1000}},
        })
        asset = PhotoAsset(cast(PhotosService, None), master, raw)
        assert asset.is_live_photo
        assert asset.resources["original_video"].filename.endswith(".MOV")
        with (
            patch.object(asset, "download", side_effect=[b"data", b"video"]),
            patch.object(asset, "delete", return_value=True) as delete,
        ):
            result = _sync_case(destination, [asset], keep_icloud_recent_days=0)
        assert result.downloaded_count == 2
        delete.assert_called_once()


def test_cleanup_replacement_after_verification_preserved() -> None:
    """A different file arriving between verification and rename is never deleted."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(destination, [asset])
        path = destination / "a.jpg"
        replace_file = os.replace

        def race(source: Path, target: Path) -> None:
            if source == path.resolve():
                source.unlink()
                source.write_bytes(b"replacement")
            replace_file(source, target)

        assert _sync_case(destination, [], "2", auto_delete=True).deleted_count == 0
        with patch("pyicloud.services.photos.sync.os.replace", side_effect=race):
            result = _sync_case(destination, [], "2", auto_delete=True)
        assert result.deleted_count == 0
        assert path.read_bytes() == b"replacement"


def test_cleanup_quarantine_preserves_both_concurrent_files() -> None:
    """Restoration cannot overwrite a second concurrent arrival."""
    with _review_temp() as destination:
        _sync_case(destination, [DummyAsset("a", "a.jpg")])
        path = destination / "a.jpg"
        replace_file = os.replace

        def race(source: Path, target: Path) -> None:
            source.unlink()
            source.write_bytes(b"first replacement")
            replace_file(source, target)
            source.write_bytes(b"second replacement")

        assert _sync_case(destination, [], "2", auto_delete=True).deleted_count == 0
        with (
            patch("pyicloud.services.photos.sync.os.replace", side_effect=race),
            pytest.raises(PhotosServiceException, match="could not safely restore"),
        ):
            _sync_case(destination, [], "2", auto_delete=True)
        assert path.read_bytes() == b"second replacement"
        pending = destination / ".pyicloud-state" / "cleanup-pending"
        assert [p.read_bytes() for p in pending.glob("*/media-*")] == [
            b"first replacement"
        ]
        with pytest.raises(PhotosServiceException, match="manual recovery"):
            _sync_case(destination, [], "3", auto_delete=True)


def test_identical_replacement_is_not_owned() -> None:
    """Equal content alone cannot authorize deleting another writer's file."""
    with _review_temp() as destination:
        _sync_case(destination, [DummyAsset("a", "a.jpg")])
        path = destination / "a.jpg"
        path.rename(destination / "saved.jpg")
        path.write_bytes(b"a:original")
        assert _sync_case(destination, [], "2", auto_delete=True).deleted_count == 0
        assert _sync_case(destination, [], "2", auto_delete=True).deleted_count == 0
        assert path.read_bytes() == b"a:original"


def test_retention_revalidates_after_protection_is_persisted() -> None:
    """An edit during the archive-state commit must prevent the remote request."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(destination, [asset])
        upsert = SQLitePhotoSyncState.upsert_resource

        def edit_after_protection(
            state: SQLitePhotoSyncState, resource: SyncedPhotoResource
        ) -> None:
            upsert(state, resource)
            if resource.archived and resource.resource_key == "original":
                (destination / "a.jpg").write_bytes(b"replacement")

        with patch.object(
            SQLitePhotoSyncState, "upsert_resource", edit_after_protection
        ):
            result = _sync_case(destination, [asset], "2", keep_icloud_recent_days=0)
        assert not asset.deleted
        assert result.deleted_count == 0


def test_unknown_fingerprint_changed_bytes_are_downloaded_without_retention() -> None:
    """A changed cursor with a same-size revision must materialize the new bytes."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        asset.resources["original"].checksum = None
        _sync_case(destination, [asset])
        with patch.object(asset, "download", return_value=b"0123456789"):
            result = _sync_case(destination, [asset], "2")
            assert result.downloaded_count == 1
            assert (destination / result.items[0].path).read_bytes() == b"0123456789"
            assert _sync_case(destination, [asset], "3").downloaded_count == 0


def test_exif_policy_disabled_bypasses_same_cursor() -> None:
    """Switching to untouched originals must not short-circuit an edited file."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg", payloads={"original": MINIMAL_JPEG})
        _sync_case(destination, [asset], set_exif_datetime=True)
        result = _sync_case(destination, [asset])
        assert not result.short_circuited
        assert result.downloaded_count == 1
        assert (destination / result.items[0].path).read_bytes() == MINIMAL_JPEG


def test_recent_undated_asset_is_retried_at_same_cursor() -> None:
    """Missing date metadata cannot mark a filtered pass complete."""
    with _review_temp() as destination:
        a, b = DummyAsset("a", "a.jpg"), DummyAsset("b", "b.jpg")
        b.asset_date = b.added_date = None
        result = _sync_case(destination, [a, b], recent=1)
        assert any(item.reason == "unknown-added-date" for item in result.items)
        b.asset_date = b.added_date = datetime.now(timezone.utc)
        result = _sync_case(destination, [a, b], recent=1)
        assert not result.short_circuited
        assert (destination / "b.jpg").exists()


def test_sidecar_failure_does_not_repeat_media_download() -> None:
    """The media claim must be committed independently of optional metadata."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        with patch(
            "pyicloud.services.photos._xmp_export.XmpExporter.export",
            side_effect=OSError,
        ):
            result = _sync_case(
                destination, [asset], xmp_sidecar=True, keep_icloud_recent_days=0
            )
            assert result.downloaded_count == 1
            assert not asset.deleted
            assert any(item.reason == "local-metadata-failed" for item in result.items)
            assert (
                _sync_case(destination, [asset], xmp_sidecar=True).downloaded_count == 0
            )
        result = _sync_case(destination, [asset], xmp_sidecar=True)
        assert result.downloaded_count == 0
        assert (destination / "a.jpg.xmp").exists()
        assert asset.downloaded_versions == ["original"]


def test_unsupported_hard_link_reports_destination_requirement() -> None:
    """A filesystem without safe publication support must fail explicitly."""
    assets = [DummyAsset("a", "a.jpg")]
    with _review_temp() as destination:
        with (
            patch(
                "pyicloud.services.photos.sync.os.link",
                side_effect=OSError(errno.ENOTSUP, "not supported"),
            ),
            pytest.raises(PhotosServiceException, match="hard-link support"),
        ):
            _sync_case(destination, assets)
        assert not list(destination.glob(".pyicloud-sync-*"))
        assert not (destination / "a.jpg").exists()


def test_missing_resource_metadata_reported() -> None:
    """An asset with no download metadata must be visible in the result."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg", resources={})
        result = _sync_case(destination, [asset])
        assert result.skipped_count == 1
        assert result.items[0].reason == "missing-resource-metadata"


def test_unknown_revision_failed_download_keeps_pass_incomplete() -> None:
    """An unconfirmed remote revision cannot be recorded as verified."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        asset.resources["original"].checksum = None
        _sync_case(destination, [asset])
        with patch.object(asset, "download", return_value=b""):
            result = _sync_case(destination, [asset], "2")
        assert any(item.reason == "unverified-remote-revision" for item in result.items)
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            assert state.get_sync_cursor() is None
        assert (destination / "a.jpg").read_bytes() == b"a:original"


def test_retention_legacy_claim_is_not_adopted() -> None:
    """Migration must not grant deletion authority to a pre-registry manifest."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(destination, [asset])
        registry = destination / ".pyicloud-state" / "paths.sqlite3"
        registry.unlink()
        result = _sync_case(destination, [asset], "2", keep_icloud_recent_days=0)
        assert not asset.deleted
        assert result.downloaded_count == 1
        assert result.items[0].path != "a.jpg"
        assert (destination / "a.jpg").read_bytes() == b"a:original"
        _sync_case(destination, [asset], "3", keep_icloud_recent_days=0)
        assert asset.deleted


def test_exif_without_fingerprint_does_not_repeat_download_publication() -> None:
    """Track the original digest separately from the transformed JPEG digest."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg", payloads={"original": MINIMAL_JPEG})
        asset.resources["original"].checksum = None
        _sync_case(destination, [asset], set_exif_datetime=True)
        result = _sync_case(destination, [asset], "2", set_exif_datetime=True)
        assert result.downloaded_count == 0
        assert len(list(destination.glob("*.jpg"))) == 1


def test_durable_archive_flushes_new_destination_ancestors() -> None:
    """Nested directory creation must be durable before requesting deletion."""
    with _review_temp() as folder:
        destination = folder / "first" / "second" / "third"
        asset = DummyAsset("a", "a.jpg")
        paths: set[Path] = set()
        open_file = os.open

        def observe(path: Path, flags: int, *args: Any, **kwargs: Any) -> int:
            if isinstance(path, Path):
                paths.add(path)
            return open_file(path, flags, *args, **kwargs)

        with patch("pyicloud.services.photos.sync.os.open", side_effect=observe):
            _sync_case(destination, [asset], keep_icloud_recent_days=0)
        assert asset.deleted
        assert {
            folder.resolve(),
            destination.parent.parent.resolve(),
            destination.parent.resolve(),
            destination.resolve(),
        } <= paths


def test_redirected_registry_is_rejected() -> None:
    """Do not write a destination's shared registry into another directory."""
    assets = [DummyAsset("a", "a.jpg")]
    with _review_temp() as folder:
        destination = folder / "destination"
        destination.mkdir()
        (destination / ".pyicloud-state").symlink_to(folder)
        try:
            with pytest.raises(PhotosServiceException, match="redirected destination"):
                _sync_case(destination, assets)
        finally:
            (destination / ".pyicloud-state").unlink()


def test_publication_replacement_cannot_authorize_remote_deletion() -> None:
    """The recorded identity must come from the staged file, not its final path."""
    with _review_temp() as destination:
        asset = DummyAsset("a", "a.jpg")
        link = os.link

        def race(source: str, target: Path) -> None:
            link(source, target)
            target.unlink()
            target.write_bytes(b"a:original")

        with patch("pyicloud.services.photos.sync.os.link", side_effect=race):
            result = _sync_case(destination, [asset], keep_icloud_recent_days=0)
        assert not asset.deleted
        assert result.deleted_count == 0
        assert (destination / "a.jpg").read_bytes() == b"a:original"


def test_staged_digest_uses_bounded_reads() -> None:
    """Ordinary media staging must not read the entire staged file into memory."""
    with _review_temp() as destination:
        data = b"data" * (1024 * 1024)
        with patch.object(Path, "read_bytes", side_effect=AssertionError):
            result = _sync_case(
                destination, [DummyAsset("a", "a.jpg", payloads={"original": data})]
            )
        assert result.downloaded_count == 1
        assert (destination / "a.jpg").read_bytes() == data


def test_ambiguous_primary_media_type_with_companion_is_not_deleted() -> None:
    """A primary movie classification cannot hide an original video companion."""
    with _review_temp() as destination:
        master = CKRecord.model_validate({
            "recordName": "master",
            "recordType": "CPLMaster",
            "fields": {
                "resOriginalRes": {
                    "type": "ASSETID",
                    "value": {"downloadURL": "https://example.invalid", "size": 4},
                },
                "resOriginalVidComplFingerprint": {
                    "type": "STRING",
                    "value": "companion",
                },
            },
        })
        raw = CKRecord.model_validate({
            "recordName": "a",
            "recordType": "CPLAsset",
            "fields": {"assetDate": {"type": "TIMESTAMP", "value": 1000}},
        })
        asset = PhotoAsset(cast(PhotosService, None), master, raw)
        assert asset.has_live_photo_components
        with (
            patch.object(asset, "download", return_value=b"data"),
            patch.object(asset, "delete") as delete,
        ):
            _sync_case(destination, [asset], keep_icloud_recent_days=0)
            delete.assert_not_called()


@pytest.mark.parametrize(
    "kind", ["empty", "directory", "link", "edited", "missing", "invalid"]
)
def test_retention_requires_verified_xmp(kind: str) -> None:
    """Keep the original if the requested metadata cannot be verified."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        sidecar = folder / "a.jpg.xmp"
        _sync_case(folder, [asset], xmp_sidecar=True)
        data = sidecar.read_bytes()
        sidecar.unlink()
        if kind == "directory":
            sidecar.mkdir()
        elif kind == "link":
            sidecar.symlink_to(folder / "absent")
        elif kind == "edited":
            sidecar.write_bytes(data.replace(b"pyicloud", b"modified"))
        elif kind == "empty":
            sidecar.touch()
        elif kind == "invalid":
            sidecar.write_bytes(b"<broken")
        else:
            del asset._asset_record
        result = _sync_case(
            folder, [asset], "2", xmp_sidecar=True, keep_icloud_recent_days=0
        )
        assert not asset.deleted
        assert any(item.reason == "unverified-xmp" for item in result.items)
        assert asset.downloaded_versions == ["original"]


def test_retention_accepts_regenerated_xmp() -> None:
    """A missing export can be repaired without downloading media again."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(folder, [asset], xmp_sidecar=True)
        (folder / "a.jpg.xmp").unlink()
        _sync_case(folder, [asset], "2", xmp_sidecar=True, keep_icloud_recent_days=0)
        assert asset.deleted
        assert asset.downloaded_versions == ["original"]


def test_invalid_generated_xmp_blocks_retention() -> None:
    """A byte match alone cannot validate a caption containing a control character."""
    with _review_temp() as folder:
        asset = DummyAsset(
            "a", "a.jpg", asset_record={"fields": {"captionEnc": {"value": "YQFi"}}}
        )
        result = _sync_case(
            folder, [asset], xmp_sidecar=True, keep_icloud_recent_days=0
        )
        assert not (folder / "a.jpg.xmp").exists()
        assert not asset.deleted
        assert any(item.reason == "unverified-xmp" for item in result.items)


@pytest.mark.parametrize("repeat", [False, True])
def test_partial_album_retries_same_cursor(mock_photo_album: Any, repeat: bool) -> None:
    """An empty or repeated page must not seal a partial inventory."""
    assets = [DummyAsset(str(i), f"{i}.jpg") for i in range(5)]
    mock_photo_album._page_size = 4
    service = DummyService(mock_photo_album, cursor="same")
    with (
        _review_temp() as folder,
        patch.object(mock_photo_album, "_get_len", return_value=5),
    ):
        options = PhotoSyncOptions(directory=folder)
        with patch.object(
            mock_photo_album,
            "_get_photos_at",
            side_effect=[assets[:2], assets[:2] if repeat else []],
        ) as pages:
            first = run_photo_sync(service, options)
            assert pages.call_count == 2
            assert first.downloaded_count == 2
            assert any(item.reason == "incomplete-album-scan" for item in first.items)
        with patch.object(
            mock_photo_album, "_get_photos_at", side_effect=[assets[:4], assets[4:]]
        ):
            second = run_photo_sync(service, options)
            assert not second.short_circuited
            assert second.downloaded_count == 3
            assert run_photo_sync(service, options).short_circuited
        assert all(asset.downloaded_versions == ["original"] for asset in assets)


@pytest.mark.parametrize("expected", [0, 3])
def test_partial_album_blocks_deletion(mock_photo_album: Any, expected: int) -> None:
    """A count disagreement in either direction prevents both forms of deletion."""
    asset = DummyAsset("a", "a.jpg")
    service = DummyService(mock_photo_album, cursor="next")
    with (
        _review_temp() as folder,
        patch.object(mock_photo_album, "_get_len", return_value=expected),
        patch.object(mock_photo_album, "_get_photos_at", return_value=[asset]),
        patch.object(
            service.libraries["root"], "confirms_asset_removed", return_value=True
        ) as confirm,
    ):
        _sync_case(folder, [DummyAsset("old", "old.jpg")])
        run_photo_sync(service, PhotoSyncOptions(directory=folder, auto_delete=True))
        confirm.assert_not_called()
        assert (folder / "old.jpg").exists()
        result = run_photo_sync(
            service, PhotoSyncOptions(directory=folder, keep_icloud_recent_days=0)
        )
        assert not asset.deleted
        assert any(item.reason == "incomplete-album-scan" for item in result.items)


def test_legacy_cursor_rechecks_inventory_once() -> None:
    """An old completion marker cannot conceal a missing photo after upgrade."""
    with _review_temp() as folder:
        first = DummyAsset("a", "a.jpg")
        result = _sync_case(folder, [first])
        with SQLitePhotoSyncState(Path(result.state_path)) as state:
            state.conn.execute(
                "UPDATE sync_meta SET key = 'sync_cursor' "
                "WHERE key = 'verified_sync_cursor'"
            )
            state.conn.commit()
        assets = [first, DummyAsset("b", "b.jpg")]
        assert _sync_case(folder, assets).downloaded_count == 1
        assert first.downloaded_versions == ["original"]
        assert _sync_case(folder, assets).short_circuited


def test_overlapping_albums_checked_individually(mock_photo_album: Any) -> None:
    """Membership in a second album counts even if the file was already seen."""
    asset = DummyAsset("a", "a.jpg")
    service = DummyService(DummyAlbum("First", [asset]), cursor="same")
    service.libraries["root"].albums.append(mock_photo_album)
    with (
        _review_temp() as folder,
        patch.object(mock_photo_album, "_get_len", side_effect=[2, 1]),
        patch.object(mock_photo_album, "_get_photos_at", return_value=[asset]),
    ):
        options = PhotoSyncOptions(directory=folder, albums=("First", "Test Album"))
        first = run_photo_sync(service, options)
        assert first.downloaded_count == 1
        assert any(item.reason == "incomplete-album-scan" for item in first.items)
        assert not run_photo_sync(service, options).short_circuited
        assert run_photo_sync(service, options).short_circuited
        assert asset.downloaded_versions == ["original"]


def _live_sync_asset() -> DummyAsset:
    asset = DummyAsset("live", "live.jpg", is_live_photo=True)
    asset.resources["original_video"] = PhotoResource(
        key="original_video",
        filename="live.mov",
        url="https://example.invalid/live.mov",
        size=len(b"live:original_video"),
        type="com.apple.quicktime-movie",
        checksum="video",
    )
    return asset


@pytest.mark.parametrize("missing", ["live.mov", "live.jpg"])
def test_until_found_repairs_live_pair_before_stopping(missing: str) -> None:
    """Neither half of a repaired pair can trigger an early stop."""
    with _review_temp() as folder:
        live = _live_sync_asset()
        _sync_case(folder, [live])
        (folder / missing).unlink()
        later = DummyAsset("later", "later.jpg")
        result = _sync_case(folder, [live, later], until_found=1)
        assert result.downloaded_count == 2
        assert (folder / missing).is_file()
        assert later.downloaded_versions == ["original"]


def test_until_found_counts_live_pair_once() -> None:
    """Two files from one asset cannot satisfy a two-asset threshold."""
    with _review_temp() as folder:
        live = _live_sync_asset()
        second = DummyAsset("second", "second.jpg")
        later = DummyAsset("later", "later.jpg")
        _sync_case(folder, [live, second])
        result = _sync_case(folder, [live, second, later], until_found=2)
        assert result.skipped_count == 3
        assert not later.downloaded_versions


def test_until_found_resets_on_incomplete_live_selection() -> None:
    """Missing companion metadata interrupts a streak even with a current still."""
    with _review_temp() as folder:
        first = DummyAsset("first", "first.jpg")
        live = _live_sync_asset()
        second = DummyAsset("second", "second.jpg")
        later = DummyAsset("later", "later.jpg")
        _sync_case(folder, [first, live, second])
        del live.resources["original_video"]
        _sync_case(folder, [first, live, second, later], until_found=2)
        assert later.downloaded_versions == ["original"]


def test_until_found_respects_skipped_video() -> None:
    """An intentionally excluded companion is not required for early stopping."""
    with _review_temp() as folder:
        live = _live_sync_asset()
        later = DummyAsset("later", "later.jpg")
        _sync_case(folder, [live], skip_videos=True)
        _sync_case(folder, [live, later], skip_videos=True, until_found=1)
        assert live.downloaded_versions == ["original"]
        assert not later.downloaded_versions


def test_retention_waits_for_stable_inventory() -> None:
    """A later download can invalidate an earlier deletion candidate."""
    with _review_temp() as folder:
        first = DummyAsset("a", "first.jpg")
        second = DummyAsset("b", "second.jpg")
        service = DummyService(DummyAlbum("all", [first, second]), cursor="start")

        def changed(version: str) -> bytes:
            assert not first.deleted
            service.libraries["root"]._cursor = "changed"
            return f"b:{version}".encode()

        with patch.object(second, "download", side_effect=changed):
            result = run_photo_sync(
                service, PhotoSyncOptions(folder, keep_icloud_recent_days=0)
            )
        assert not first.deleted
        assert not second.deleted
        assert result.downloaded_count == 2
        assert any(item.reason == "unstable-inventory" for item in result.items)


def test_cleanup_rechecks_cursor_after_lookup() -> None:
    """A changed inventory invalidates a positive removal response."""
    with _review_temp() as folder:
        _sync_case(folder, [DummyAsset("a", "a.jpg")])
        service = DummyService(DummyAlbum("all", []), cursor="start")
        library = service.libraries["root"]

        def changed(_: str) -> bool:
            library._cursor = "changed"
            return True

        with patch.object(library, "confirms_asset_removed", side_effect=changed):
            result = run_photo_sync(service, PhotoSyncOptions(folder, auto_delete=True))
        assert result.deleted_count == 0
        assert (folder / "a.jpg").is_file()


@pytest.mark.parametrize(
    "field",
    [
        "captionEnc",
        "extendedDescEnc",
        "keywordsEnc",
        "locationEnc",
        "adjustmentSimpleDataEnc",
    ],
)
def test_unreadable_xmp_source_prevents_retention(field: str) -> None:
    """Discarded metadata must not become evidence of a complete archive."""
    with _review_temp() as folder:
        asset = DummyAsset(
            "a",
            "a.jpg",
            asset_record={"recordName": "a", "fields": {field: {"value": b"\xff"}}},
        )
        _sync_case(folder, [asset], xmp_sidecar=True, keep_icloud_recent_days=0)
        assert not asset.deleted


def test_conflicting_token_prevents_retention() -> None:
    """An unchanged fingerprint cannot override a changed token checksum."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        resource = asset.resources["original"]
        resource.file_checksum = resource.checksum
        _sync_case(folder, [asset])
        resource.file_checksum = "different"
        asset._payloads["original"] = b"b:original"
        result = _sync_case(folder, [asset], "second", keep_icloud_recent_days=0)
        assert not asset.deleted
        assert (folder / "a.jpg").read_bytes() == b"a:original"
        assert not any(item.reason == "already-current" for item in result.items)
        _sync_case(folder, [asset], "third", keep_icloud_recent_days=0)
        assert not asset.deleted


def test_migrate_file_checksum_without_duplicate() -> None:
    """Upgrade an old manifest only after comparing the remote bytes again."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(folder, [asset])
        path = PhotoSyncOptions(folder).state_path()
        with sqlite3.connect(path) as db:
            db.execute("ALTER TABLE synced_resources DROP COLUMN file_checksum")
        db.close()
        resource = asset.resources["original"]
        resource.file_checksum = resource.checksum
        result = _sync_case(folder, [asset])
        assert not result.short_circuited
        assert asset.downloaded_versions == ["original", "original"]
        assert result.downloaded_count == 0
        with SQLitePhotoSyncState(path) as state:
            assert next(state.iter_resources()).file_checksum == resource.checksum
        _sync_case(folder, [asset], "next", keep_icloud_recent_days=0)
        assert asset.deleted
        assert len(asset.downloaded_versions) == 2


@pytest.mark.parametrize("change", ["token", "file", "sidecar", "missing"])
def test_retention_last_check(change: str) -> None:
    """Do not delete if evidence changes during the final request."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        service = DummyService(DummyAlbum("all", [asset]), cursor="start")

        def cursor() -> str:
            if cursor_mock.call_count == 3:
                if change == "token":
                    return "changed"
                if change == "missing":
                    (folder / "a.jpg").unlink()
                else:
                    name = "a.jpg" if change == "file" else "a.jpg.xmp"
                    (folder / name).write_bytes(b"edited")
            return "start"

        with patch.object(
            service.libraries["root"], "sync_cursor", side_effect=cursor
        ) as cursor_mock:
            result = run_photo_sync(
                service,
                PhotoSyncOptions(folder, xmp_sidecar=True, keep_icloud_recent_days=0),
            )
        assert not asset.deleted
        assert result.items[-1].reason in {"archive-changed", "unstable-inventory"}


def test_cleanup_requires_consecutive_revisions() -> None:
    """A preview, changed revision or reappearance cannot count as confirmation."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(folder, [asset])
        with patch.object(sync_module, "removal_evidence", return_value={"a": "old"}):
            assert not _sync_case(
                folder, [], "2", auto_delete=True, dry_run=True
            ).deleted_count
            assert not _sync_case(folder, [], "2", auto_delete=True).deleted_count
        assert not _sync_case(folder, [], "2", auto_delete=True).deleted_count
        _sync_case(folder, [asset], "3", auto_delete=True)
        assert not _sync_case(folder, [], "4", auto_delete=True).deleted_count
        assert _sync_case(folder, [], "4", auto_delete=True).deleted_count == 1


@pytest.mark.parametrize(
    "change",
    ["still", "motion", "missing", "link", "sidecar", "sidecar-link", "archive"],
)
def test_cleanup_protects_whole_asset_group(change: str) -> None:
    """No member of an incomplete or changed Live Photo may be removed."""
    with _review_temp() as folder:
        _sync_case(folder, [_live_sync_asset(), DummyAsset("other", "other.jpg")])
        still, motion = folder / "live.jpg", folder / "live.mov"
        if change == "still":
            still.write_bytes(b"edited")
        elif change == "motion":
            motion.write_bytes(b"edited")
        elif change == "missing":
            motion.unlink()
        elif change == "link":
            os.link(motion, folder / "user.mov")
        elif change == "sidecar":
            (folder / "live.jpg.xmp").write_bytes(b"metadata")
        elif change == "sidecar-link":
            (folder / "live.xmp").symlink_to(folder / "absent")
        else:
            with SQLitePhotoSyncState(PhotoSyncOptions(folder).state_path()) as state:
                entry = state.get_resource("live", "original_video")
                assert entry is not None
                entry.archived = True
                state.upsert_resource(entry)

        assert _sync_case(folder, [], "2", auto_delete=True).deleted_count == 0
        preview = _sync_case(folder, [], "2", auto_delete=True, dry_run=True)
        assert [i.action for i in preview.items if i.asset_id == "live"] == [
            "skipped"
        ] * 2
        assert preview.listed_count == 1
        result = _sync_case(folder, [], "2", auto_delete=True)
        assert result.deleted_count == 1
        assert still.exists()
        assert motion.exists() == (change != "missing")
        with SQLitePhotoSyncState(PhotoSyncOptions(folder).state_path()) as state:
            assert state.get_resource("live", "original")
            assert state.get_resource("live", "original_video")


def test_cleanup_group_rollback_can_retry() -> None:
    """A failure moving the second member restores the first and keeps ownership."""
    with _review_temp() as folder:
        _sync_case(folder, [_live_sync_asset()])
        assert not _sync_case(folder, [], "2", auto_delete=True).deleted_count
        real_replace = os.replace

        def fail_second(source: Path, target: Path) -> None:
            if source.name == "live.mov":
                raise OSError("locked")
            real_replace(source, target)

        with patch.object(os, "replace", side_effect=fail_second):
            result = _sync_case(folder, [], "2", auto_delete=True)
        assert not result.deleted_count
        assert (folder / "live.jpg").read_bytes() == b"live:original"
        assert (folder / "live.mov").read_bytes() == b"live:original_video"
        pending = folder / ".pyicloud-state" / "cleanup-pending"
        assert not list(pending.iterdir())
        assert _sync_case(folder, [], "2", auto_delete=True).deleted_count == 2


def test_cleanup_group_interrupted_after_first_move() -> None:
    """A crash leaves a durable path mapping and blocks subsequent sync."""
    with _review_temp() as folder:
        _sync_case(folder, [_live_sync_asset()])
        assert not _sync_case(folder, [], "2", auto_delete=True).deleted_count
        real_replace = os.replace

        def interrupt(source: Path, target: Path) -> None:
            if source.name == "live.mov":
                raise KeyboardInterrupt
            real_replace(source, target)

        with (
            patch.object(os, "replace", side_effect=interrupt),
            pytest.raises(KeyboardInterrupt),
        ):
            _sync_case(folder, [], "2", auto_delete=True)
        pending = folder / ".pyicloud-state" / "cleanup-pending"
        assert len(list(pending.glob("*/receipt.json"))) == 1
        assert [p.read_bytes() for p in pending.glob("*/media-*")] == [b"live:original"]
        assert (folder / "live.mov").read_bytes() == b"live:original_video"
        with SQLitePhotoSyncState(PhotoSyncOptions(folder).state_path()) as state:
            assert state.resource_count() == 2
            assert state.get_sync_cursor() is None
        with pytest.raises(PhotosServiceException, match="manual recovery"):
            _sync_case(folder, [_live_sync_asset()])


@pytest.mark.parametrize("fail_at", ["manifest", "registry", "purge"])
def test_cleanup_group_uncertain_commit_preserves_receipt(fail_at: str) -> None:
    """Neither an incomplete database commit nor purge can look successful."""
    with _review_temp() as folder:
        _sync_case(folder, [_live_sync_asset()])
        assert not _sync_case(folder, [], "2", auto_delete=True).deleted_count
        delete_resources = SQLitePhotoSyncState.delete_resources
        unlink = Path.unlink

        def fail_commit(
            state: SQLitePhotoSyncState, keys: list[tuple[str, str]]
        ) -> None:
            registry = state.db_path.name == "paths.sqlite3"
            if fail_at == ("registry" if registry else "manifest"):
                raise sqlite3.OperationalError("locked")
            delete_resources(state, keys)

        def fail_purge(path: Path, *args: Any, **kwargs: Any) -> None:
            if fail_at == "purge" and path.name == "media-0":
                raise OSError("locked")
            unlink(path, *args, **kwargs)

        with (
            patch.object(SQLitePhotoSyncState, "delete_resources", fail_commit),
            patch.object(Path, "unlink", fail_purge),
            pytest.raises(PhotosServiceException, match="uncertain"),
        ):
            _sync_case(folder, [], "2", auto_delete=True)
        pending = folder / ".pyicloud-state" / "cleanup-pending"
        assert sorted(p.read_bytes() for p in pending.glob("*/media-*")) == [
            b"live:original",
            b"live:original_video",
        ]
        assert len(list(pending.glob("*/receipt.json"))) == 1
        with pytest.raises(PhotosServiceException, match="manual recovery"):
            _sync_case(folder, [], "3", auto_delete=True)


def test_owned_xmp_refresh_and_early_stop() -> None:
    """Preview is read-only and a refreshed sidecar cannot stop an asset scan."""
    with _review_temp() as folder:
        first = DummyAsset("a", "a.jpg")
        second = DummyAsset("b", "b.jpg")
        result = _sync_case(folder, [first], xmp_sidecar=True)
        assert result.exported_count == 1
        sidecar = folder / "a.jpg.xmp"
        old = sidecar.read_bytes()
        first._asset_record = {"fields": {"assetDate": {"value": 1000}}}
        preview = _sync_case(folder, [first], "2", xmp_sidecar=True, dry_run=True)
        assert any(item.reason == "would-refresh-xmp" for item in preview.items)
        assert sidecar.read_bytes() == old
        result = _sync_case(
            folder, [first, second], "2", xmp_sidecar=True, until_found=1
        )
        assert result.downloaded_count == 1
        assert result.exported_count == 2
        assert any(item.reason == "xmp-refreshed" for item in result.items)
        assert sidecar.read_bytes() != old
        assert first.downloaded_versions == ["original"]
        assert (folder / "b.jpg").exists()
        assert _sync_case(folder, [first], "3", xmp_sidecar=True).exported_count == 0


@pytest.mark.parametrize(
    "kind",
    ["changed", "replaced", "untracked", "hard-link", "other-owner", "unreadable"],
)
def test_xmp_refresh_protects_unverified_sidecars(kind: str) -> None:
    """Only our unchanged, exact file in the same scope may be refreshed."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        sidecar = folder / "a.jpg.xmp"
        service = DummyService(DummyAlbum("All Photos", [asset]), cursor="1")
        if kind == "untracked":
            sidecar.write_bytes(b"legacy")
        else:
            run_photo_sync(service, PhotoSyncOptions(folder, xmp_sidecar=True))
        before = sidecar.read_bytes()
        if kind == "changed":
            sidecar.write_bytes(b"local edit")
        elif kind == "replaced":
            sidecar.unlink()
            sidecar.write_bytes(before)
        elif kind == "hard-link":
            os.link(sidecar, folder / "alias")
        elif kind == "other-owner":
            service.libraries["root"].zone_id["ownerRecordName"] = "different"
        before = sidecar.read_bytes()
        asset._asset_record = {"fields": {"assetDate": {"value": 1000}}}
        if kind == "unreadable":
            asset._asset_record["recordName"] = "a"
            asset._asset_record["fields"]["captionEnc"] = {"value": b"\xff"}
        result = run_photo_sync(service, PhotoSyncOptions(folder, xmp_sidecar=True))
        assert not result.exported_count
        assert sidecar.read_bytes() == before
        with create_photo_sync_state(Path(result.state_path)) as state:
            assert state.get_sync_cursor() is None
        assert any(
            item.reason in {"xmp-conflict", "missing-metadata"} for item in result.items
        )


def test_xmp_refresh_racing_publication_retains_old_file() -> None:
    """Never overwrite a competing arrival or purge the original on uncertainty."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(folder, [asset], xmp_sidecar=True)
        sidecar = folder / "a.jpg.xmp"
        before = sidecar.read_bytes()
        asset._asset_record = {"fields": {"assetDate": {"value": 1000}}}
        real_link = os.link

        def racing_link(source: Any, target: Any, **kwargs: Any) -> None:
            if Path(target) == sidecar.resolve():
                Path(target).write_bytes(b"competing arrival")
                raise FileExistsError
            real_link(source, target, **kwargs)

        with (
            patch(
                "pyicloud.services.photos._xmp_export.os.link", side_effect=racing_link
            ),
            pytest.raises(PhotosServiceException, match="uncertain"),
        ):
            _sync_case(folder, [asset], "2", xmp_sidecar=True)
        assert sidecar.read_bytes() == b"competing arrival"
        pending = folder / ".pyicloud-state" / "cleanup-pending"
        assert any(path.read_bytes() == before for path in pending.glob("*/media-0"))
        with pytest.raises(PhotosServiceException):
            _sync_case(folder, [asset], "3", xmp_sidecar=True)


def test_xmp_export_scope_and_adjusted_orientation() -> None:
    """An unidentified account or shared zone cannot claim sidecar ownership."""

    assert xmp_scope(None, SimpleNamespace()) is None
    assert (
        xmp_scope(
            "account",
            SimpleNamespace(scope="shared-library", zone_id={"zoneName": "shared"}),
        )
        is None
    )
    with (
        _review_temp() as folder,
        create_photo_sync_state(folder / "claims.sqlite3") as registry,
    ):
        exporter = XmpExporter(folder, registry, None, sync_module._safe_target_path)
        path = folder.resolve() / "a.jpg"
        record = {"fields": {"assetDate": {"value": 0}}}
        assert (
            exporter.export(path, "a", "adjusted", record, preview=True)
            == XmpOutcome.WOULD_CREATE
        )
        assert (
            exporter.export(path, "a", "adjusted", record, preview=False)
            == XmpOutcome.CREATED
        )
        assert not list(registry.iter_resources())
        assert (
            exporter.export(path, "a", "adjusted", record, preview=False)
            == XmpOutcome.CURRENT
        )
        record["fields"]["assetDate"]["value"] = 1000
        assert (
            exporter.export(path, "a", "adjusted", record, preview=False)
            == XmpOutcome.CONFLICT
        )


def test_xmp_refresh_rollback_and_unavailable_hard_links() -> None:
    """Do not detach an old file without hard-link support or after a failed move."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        _sync_case(folder, [asset], xmp_sidecar=True)
        sidecar = folder / "a.jpg.xmp"
        before = sidecar.read_bytes()
        asset._asset_record = {"fields": {"assetDate": {"value": 1000}}}
        with patch(
            "pyicloud.services.photos._xmp_export.os.link",
            side_effect=_reject_hard_link,
        ):
            result = _sync_case(folder, [asset], "2", xmp_sidecar=True)
            assert any(item.reason == "local-metadata-failed" for item in result.items)
        assert sidecar.read_bytes() == before
        with patch(
            "pyicloud.services.photos._cleanup_group.os.replace", side_effect=OSError
        ):
            result = _sync_case(folder, [asset], "3", xmp_sidecar=True)
            assert any(item.reason == "xmp-conflict" for item in result.items)
        assert sidecar.read_bytes() == before
        assert _sync_case(folder, [asset], "4", xmp_sidecar=True).exported_count == 1


def test_xmp_new_sidecar_redirect_and_publication_identity() -> None:
    """A redirected or replaced file is not a successful export."""

    with (
        _review_temp() as folder,
        create_photo_sync_state(folder / "claims.sqlite3") as registry,
    ):
        path = folder.resolve() / "a.jpg"
        exporter = XmpExporter(folder, registry, "scope", sync_module._safe_target_path)
        record = {"fields": {"assetDate": {"value": 0}}}
        sidecar = folder / "a.jpg.xmp"
        sidecar.symlink_to(folder / "outside")
        assert (
            exporter.export(path, "a", "original", record, preview=False)
            == XmpOutcome.CONFLICT
        )
        sidecar.unlink()
        with (
            patch(
                "pyicloud.services.photos._xmp_export._fingerprint", return_value=None
            ),
            pytest.raises(OSError, match="metadata changed"),
        ):
            exporter.export(path, "a", "original", record, preview=False)
        assert sidecar.exists()
        assert not list(registry.iter_resources())


def test_xmp_refresh_does_not_widen_permissions() -> None:
    """A later permissive umask cannot expose a previously private sidecar."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        before = os.umask(0o077)
        try:
            _sync_case(folder, [asset], xmp_sidecar=True)
            sidecar = folder / "a.jpg.xmp"
            assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600
            os.umask(0o022)
            asset._asset_record = {"fields": {"assetDate": {"value": 1000}}}
            result = _sync_case(folder, [asset], "2", xmp_sidecar=True)
            assert result.exported_count == 1
            assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600
        finally:
            os.umask(before)


def test_xmp_preview_reserves_sidecar_paths() -> None:
    """Preview and publication must not allocate a sidecar name to later media."""
    with _review_temp() as folder:
        assets = [DummyAsset("a", "a.jpg"), DummyAsset("b", "a.jpg.xmp")]
        preview = _sync_case(folder, assets, xmp_sidecar=True, dry_run=True)
        assert not list(folder.iterdir())
        names = [item.path for item in preview.items if item.action == "listed"]
        assert len(names) == len(set(names))
        result = _sync_case(folder, assets, xmp_sidecar=True)
        actual = [
            item.path
            for item in result.items
            if item.action in {"downloaded", "exported"}
        ]
        assert actual == names
        assert (folder / "a.jpg.xmp").read_bytes() != b"b:original"


def test_resource_compatibility_dict_preserves_file_checksum() -> None:
    """Legacy callers receive the independently tracked resource revision."""
    resource = PhotoResource("original", "a.jpg", None, 1, "image", "content")
    assert resource.as_dict()["file_checksum"] is None
    resource.file_checksum = "revision"
    assert resource.as_dict()["file_checksum"] == "revision"
    assert resource.as_dict()["checksum"] == "content"


def test_binding_legacy_owner_invalidates_file_checksum() -> None:
    """Account attribution cannot inherit unverified resource revisions."""
    with _review_temp() as folder, SQLitePhotoSyncState(folder / "state.db") as state:
        state.upsert_resource(
            SyncedPhotoResource(
                "a",
                "original",
                "a.jpg",
                file_checksum="old",
                local_digest="digest",
                source_digest="source",
                file_identity="identity",
            )
        )
        assert state.bind_owner("account")
        entry = state.get_resource("a", "original")
        assert entry is not None
        assert entry.file_checksum is None
        assert entry.local_digest is None
        assert entry.source_digest is None
        assert entry.file_identity is None
        assert entry.archived
        entry.file_checksum = "verified"
        state.upsert_resource(entry)
        assert state.bind_owner("account")
        entry = state.get_resource("a", "original")
        assert entry is not None
        assert entry.file_checksum == "verified"


@pytest.mark.parametrize(
    "swap",
    [
        "symlink",
        "regular",
        pytest.param(
            "fifo",
            marks=pytest.mark.skipif(
                not hasattr(os, "mkfifo"), reason="FIFO support is unavailable"
            ),
        ),
    ],
)
def test_xmp_verification_rejects_replaced_file(swap: str) -> None:
    """A path swapped after lstat must not be trusted or block the reader."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        path = folder / "a.jpg"
        sidecar = folder / "a.jpg.xmp"
        materialize_module.write_xmp_sidecar(
            path=path, asset_record=asset._asset_record, dry_run=False
        )
        data = sidecar.read_bytes()
        outside = folder / "other.xmp"
        outside.write_bytes(data)
        original_open = os.open

        def replaced_open(file: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            if file == sidecar:
                sidecar.unlink()
                if swap == "symlink":
                    sidecar.symlink_to(outside)
                elif swap == "fifo":
                    os.mkfifo(sidecar)
                else:
                    sidecar.write_bytes(data)
            return original_open(file, flags, *args, **kwargs)

        try:
            with patch.object(os, "open", side_effect=replaced_open):
                assert not materialize_module.verified_xmp_sidecar(
                    path, asset._asset_record
                )
            assert outside.read_bytes() == data
        finally:
            sidecar.unlink(missing_ok=True)


def test_xmp_verification_rejects_mismatched_bytes_and_missing_record() -> None:
    """Exact length alone cannot establish that metadata is current."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        path = folder / "a.jpg"
        sidecar = folder / "a.jpg.xmp"
        record = asset._asset_record
        materialize_module.write_xmp_sidecar(
            path=path, asset_record=record, dry_run=False
        )
        assert materialize_module.verified_xmp_sidecar(path, record)
        sidecar.write_bytes(b"x" * sidecar.stat().st_size)
        assert not materialize_module.verified_xmp_sidecar(path, record)
        assert not materialize_module.verified_xmp_sidecar(path, None)


def test_xmp_verification_rejects_change_during_read() -> None:
    """Do not accept previously read bytes if the opened file changes."""
    with _review_temp() as folder:
        asset = DummyAsset("a", "a.jpg")
        path = folder / "a.jpg"
        sidecar = folder / "a.jpg.xmp"
        record = asset._asset_record
        materialize_module.write_xmp_sidecar(
            path=path, asset_record=record, dry_run=False
        )
        original_fstat = os.fstat
        calls = 0

        def changed(fd: int) -> os.stat_result:
            nonlocal calls
            calls += 1
            if calls == 2:
                info = sidecar.stat()
                os.utime(
                    sidecar, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000)
                )
            return original_fstat(fd)

        with patch.object(os, "fstat", side_effect=changed):
            assert not materialize_module.verified_xmp_sidecar(path, record)
        assert calls == 2
