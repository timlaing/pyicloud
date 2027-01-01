"""Persistent sync state for the modern Photos service."""

from __future__ import annotations

from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import sqlite3
from types import TracebackType
from typing import Protocol, runtime_checkable

from .exceptions import PhotosServiceException

SYNC_STATE_DIRECTORY = ".pyicloud-state"


@dataclass(slots=True)
class SyncedPhotoResource:
    """One locally materialized resource tracked by the sync engine."""

    asset_id: str
    resource_key: str
    relative_path: str
    size: int | None = None
    checksum: str | None = None
    downloaded_at: str | None = None
    local_digest: str | None = None
    archived: bool = False
    edited: bool = False
    file_identity: str | None = None
    source_digest: str | None = None
    file_checksum: str | None = None


@runtime_checkable
class PhotoSyncState(Protocol):
    """Backend interface for persisted or ephemeral photo sync state."""

    def __enter__(self) -> PhotoSyncState:
        """Open the backend and return the active state object."""

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Close the backend if needed."""

    def bind_owner(self, owner: str | None) -> bool:
        """Bind an identified account, returning false on a mismatch."""

    def get_sync_cursor(self) -> str | None:
        """Return the last successful sync cursor for this target."""

    def set_sync_cursor(self, value: str | None) -> None:
        """Persist the last successful sync cursor for this target."""

    def get_resource(
        self, asset_id: str, resource_key: str
    ) -> SyncedPhotoResource | None:
        """Look up one tracked resource."""

    def upsert_resource(self, resource: SyncedPhotoResource) -> None:
        """Insert or replace one tracked resource."""

    def delete_resource(self, asset_id: str, resource_key: str) -> None:
        """Delete one tracked resource from the manifest."""

    def iter_resources(self) -> Iterator[SyncedPhotoResource]:
        """Iterate all tracked resources."""

    def resource_count(self) -> int:
        """Return the number of tracked resources."""


class SQLitePhotoSyncState:
    """SQLite-backed manifest and sync-token store for a photo sync target."""

    def __init__(self, db_path: Path, *, preview: bool = False) -> None:
        self.db_path = db_path
        self._preview = preview
        self._conn: sqlite3.Connection | None = None

    def __enter__(self) -> SQLitePhotoSyncState:
        self.open()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def open(self) -> None:
        """Open the SQLite database and initialize the schema."""

        if self._conn is not None:
            return
        if self._preview:
            self._conn = self._preview_snapshot()
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(self.db_path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sync_meta (
                key TEXT PRIMARY KEY,
                value TEXT
            );

            CREATE TABLE IF NOT EXISTS synced_resources (
                asset_id TEXT NOT NULL,
                resource_key TEXT NOT NULL,
                relative_path TEXT NOT NULL,
                size INTEGER,
                checksum TEXT,
                downloaded_at TEXT,
                local_digest TEXT,
                archived INTEGER NOT NULL DEFAULT 0,
                edited INTEGER NOT NULL DEFAULT 0,
                file_identity TEXT,
                source_digest TEXT,
                PRIMARY KEY (asset_id, resource_key)
            );
            """
        )
        columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(synced_resources)")
        }
        if "local_digest" not in columns:
            self._conn.executescript(
                """
                BEGIN IMMEDIATE;
                ALTER TABLE synced_resources ADD COLUMN local_digest TEXT;
                ALTER TABLE synced_resources
                    ADD COLUMN archived INTEGER NOT NULL DEFAULT 1;
                ALTER TABLE synced_resources
                    ADD COLUMN edited INTEGER NOT NULL DEFAULT 0;
                DELETE FROM sync_meta
                WHERE key IN ('sync_cursor', 'verified_sync_cursor');
                COMMIT;
                """
            )
        if "file_identity" not in columns:
            self._conn.execute(
                "ALTER TABLE synced_resources ADD COLUMN file_identity TEXT"
            )
        if "file_checksum" not in columns:
            self._conn.executescript(
                """
                BEGIN IMMEDIATE;
                ALTER TABLE synced_resources ADD COLUMN file_checksum TEXT;
                DELETE FROM sync_meta WHERE key = 'verified_sync_cursor';
                COMMIT;
                """
            )
        if "source_digest" not in columns:
            self._conn.execute(
                "ALTER TABLE synced_resources ADD COLUMN source_digest TEXT"
            )
        self._conn.commit()

    def _preview_signature(self) -> tuple[int, ...]:
        """Reject pending WAL changes instead of touching SQLite sidecars."""
        wal = self.db_path.with_name(f"{self.db_path.name}-wal")
        if wal.exists() and wal.stat().st_size:
            raise PhotosServiceException(
                "Cannot preview photo sync state with pending WAL changes. "
                "Retry after the writer closes or a non-destructive sync recovers it."
            )
        stat = self.db_path.stat()
        return (
            stat.st_dev,
            stat.st_ino,
            stat.st_size,
            stat.st_mtime_ns,
            stat.st_ctime_ns,
        )

    def _preview_snapshot(self) -> sqlite3.Connection:
        # A normal mode=ro connection can still create WAL and SHM files.
        # An immutable connection does not acquire locks or synchronize with a
        # writer. Read only a database without pending WAL changes and reject a change
        # during the copy. A preview is advisory, never deletion authority.
        signature = self._preview_signature()
        destination = sqlite3.connect(":memory:")
        try:
            source = sqlite3.connect(
                f"{self.db_path.resolve().as_uri()}?mode=ro&immutable=1", uri=True
            )
            try:
                source.backup(destination)
            finally:
                source.close()
            if signature != self._preview_signature():
                raise PhotosServiceException(
                    "Photo sync state changed during preview. "
                    "Retry after sync finishes."
                )
        except (OSError, sqlite3.Error, PhotosServiceException):
            destination.close()
            raise
        return destination

    def close(self) -> None:
        """Close the SQLite connection if it is open."""

        if self._conn is None:
            return
        self._conn.close()
        self._conn = None

    @property
    def conn(self) -> sqlite3.Connection:
        """Return the active SQLite connection."""

        if self._conn is None:
            self.open()
        assert self._conn is not None
        return self._conn

    def bind_owner(self, owner: str | None) -> bool:
        """Bind state to an account without accepting a different owner."""
        row = self.conn.execute(
            "SELECT value FROM sync_meta WHERE key = 'owner'"
        ).fetchone()
        if row is not None:
            return bool(owner == row["value"])
        # Ownerless rows predate account attribution. They cannot establish
        # ownership or prove that existing file bytes were downloaded.
        self.conn.execute(
            "UPDATE synced_resources SET archived = 1, local_digest = NULL, "
            "file_identity = NULL, source_digest = NULL, file_checksum = NULL"
        )
        self.conn.execute(
            "DELETE FROM sync_meta WHERE key IN ('sync_cursor', 'verified_sync_cursor')"
        )
        self.conn.execute(
            "INSERT INTO sync_meta(key, value) VALUES('owner', ?)", (owner,)
        )
        self.conn.commit()
        return True

    def get_sync_cursor(self) -> str | None:
        """Return the last successful sync cursor for this target."""

        # Earlier cursors may describe a partial scan. Keep the media claims.
        row = self.conn.execute(
            "SELECT value FROM sync_meta WHERE key = ?",
            ("verified_sync_cursor",),
        ).fetchone()
        return None if row is None else row["value"]

    def set_sync_cursor(self, value: str | None) -> None:
        """Persist the last successful sync cursor for this target."""

        if value is None:
            self.conn.execute(
                "DELETE FROM sync_meta "
                "WHERE key IN ('sync_cursor', 'verified_sync_cursor',"
                " 'cleanup_evidence')"
            )
        else:
            self.conn.execute(
                """
                INSERT INTO sync_meta(key, value)
                VALUES(?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                ("verified_sync_cursor", value),
            )
        self.conn.commit()

    def get_resource(
        self, asset_id: str, resource_key: str
    ) -> SyncedPhotoResource | None:
        """Look up a previously synced resource by asset/version key."""

        row = self.conn.execute(
            """
            SELECT asset_id, resource_key, relative_path, size, checksum, downloaded_at,
                local_digest, archived, edited, file_identity, source_digest,
                file_checksum
            FROM synced_resources
            WHERE asset_id = ? AND resource_key = ?
            """,
            (asset_id, resource_key),
        ).fetchone()
        if row is None:
            return None
        return SyncedPhotoResource(
            asset_id=row["asset_id"],
            resource_key=row["resource_key"],
            relative_path=row["relative_path"],
            size=row["size"],
            checksum=row["checksum"],
            downloaded_at=row["downloaded_at"],
            local_digest=row["local_digest"],
            archived=bool(row["archived"]),
            edited=bool(row["edited"]),
            file_identity=row["file_identity"],
            source_digest=row["source_digest"],
            file_checksum=row["file_checksum"],
        )

    def upsert_resource(self, resource: SyncedPhotoResource) -> None:
        """Persist the latest known local state for one synced resource."""

        self.conn.execute(
            """
            INSERT INTO synced_resources(
                asset_id, resource_key, relative_path, size, checksum, downloaded_at,
                local_digest, archived, edited, file_identity, source_digest,
                file_checksum
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(asset_id, resource_key) DO UPDATE SET
                relative_path = excluded.relative_path,
                size = excluded.size,
                checksum = excluded.checksum,
                downloaded_at = excluded.downloaded_at,
                local_digest = excluded.local_digest,
                archived = MAX(synced_resources.archived, excluded.archived),
                edited = excluded.edited,
                file_identity = excluded.file_identity,
                source_digest = excluded.source_digest,
                file_checksum = excluded.file_checksum
            """,
            (
                resource.asset_id,
                resource.resource_key,
                resource.relative_path,
                resource.size,
                resource.checksum,
                resource.downloaded_at,
                resource.local_digest,
                resource.archived,
                resource.edited,
                resource.file_identity,
                resource.source_digest,
                resource.file_checksum,
            ),
        )
        self.conn.commit()

    def delete_resource(self, asset_id: str, resource_key: str) -> None:
        """Forget one synced resource from the manifest."""

        self.conn.execute(
            """
            DELETE FROM synced_resources
            WHERE asset_id = ? AND resource_key = ?
            """,
            (asset_id, resource_key),
        )
        self.conn.commit()

    def delete_resources(self, keys: list[tuple[str, str]]) -> None:
        """Forget a complete asset group in one database transaction."""
        with self.conn:
            for key in keys:
                self.conn.execute(
                    "DELETE FROM synced_resources "
                    "WHERE asset_id = ? AND resource_key = ?",
                    key,
                )

    def iter_resources(self) -> Iterator[SyncedPhotoResource]:
        """Iterate all tracked resources for this sync target."""

        rows = self.conn.execute(
            """
            SELECT asset_id, resource_key, relative_path, size, checksum, downloaded_at,
                local_digest, archived, edited, file_identity, source_digest,
                file_checksum
            FROM synced_resources
            ORDER BY relative_path
            """
        )
        for row in rows:
            yield SyncedPhotoResource(
                asset_id=row["asset_id"],
                resource_key=row["resource_key"],
                relative_path=row["relative_path"],
                size=row["size"],
                checksum=row["checksum"],
                downloaded_at=row["downloaded_at"],
                local_digest=row["local_digest"],
                archived=bool(row["archived"]),
                edited=bool(row["edited"]),
                file_identity=row["file_identity"],
                source_digest=row["source_digest"],
                file_checksum=row["file_checksum"],
            )

    def resource_count(self) -> int:
        """Return the number of tracked resources in the manifest."""

        row = self.conn.execute(
            "SELECT COUNT(*) AS count FROM synced_resources"
        ).fetchone()
        return 0 if row is None else int(row["count"])


class MemoryPhotoSyncState:
    """Ephemeral manifest used for preview-only sync runs."""

    def __init__(self) -> None:
        self._cursor: str | None = None
        self._owner: str | None = None
        self._resources: dict[tuple[str, str], SyncedPhotoResource] = {}

    def __enter__(self) -> MemoryPhotoSyncState:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None

    def bind_owner(self, owner: str | None) -> bool:
        """Bind the preview state to an account."""
        if self._owner is not None:
            return self._owner == owner
        self._owner = owner
        return True

    def get_sync_cursor(self) -> str | None:
        """Return the stored preview cursor, if any."""

        return self._cursor

    def set_sync_cursor(self, value: str | None) -> None:
        """Store a preview cursor in memory."""

        self._cursor = value

    def get_resource(
        self, asset_id: str, resource_key: str
    ) -> SyncedPhotoResource | None:
        """Look up a preview resource row."""

        return self._resources.get((asset_id, resource_key))

    def upsert_resource(self, resource: SyncedPhotoResource) -> None:
        """Store a preview resource row."""

        self._resources[(resource.asset_id, resource.resource_key)] = resource

    def delete_resource(self, asset_id: str, resource_key: str) -> None:
        """Delete a preview resource row."""

        self._resources.pop((asset_id, resource_key), None)

    def iter_resources(self) -> Iterator[SyncedPhotoResource]:
        """Iterate preview resource rows."""

        yield from self._resources.values()

    def resource_count(self) -> int:
        """Return the number of preview manifest rows."""

        return len(self._resources)


def create_photo_sync_state(
    db_path: Path,
    *,
    ephemeral: bool = False,
    preview: bool = False,
) -> PhotoSyncState:
    """Return the appropriate sync-state backend for one sync target."""

    if ephemeral:
        return MemoryPhotoSyncState()
    return SQLitePhotoSyncState(db_path, preview=preview)


def pending_cleanup_root(directory: Path) -> Path:
    """Locate the private journal directory without following redirects."""
    root = directory.resolve() / SYNC_STATE_DIRECTORY / "cleanup-pending"
    if root.parent.is_symlink() or root.is_symlink():
        raise PhotosServiceException("Refusing redirected Photos cleanup state.")
    return root


def require_no_pending_cleanup(directory: Path) -> None:
    """Never reconcile a partial filesystem transaction from inventory alone."""
    root = pending_cleanup_root(directory)
    if root.exists() and (not root.is_dir() or any(root.iterdir())):
        raise PhotosServiceException(
            f"Interrupted Photos cleanup requires manual recovery in {root}."
        )


@contextmanager
def lock_photo_destination(
    directory: Path, *, allow_pending_cleanup: bool = False
) -> Generator[None, None, None]:
    """Serialize cooperating sync writers, including different state targets.

    SQLite releases the lock on process exit. The empty lock database remains
    on disk; deleting it during another sync would defeat coordination.
    """
    root = pending_cleanup_root(directory).parent
    root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(root / "writer.sqlite3", timeout=0)
    try:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise PhotosServiceException(
                "Another sync holds the destination lock."
            ) from exc
        if not allow_pending_cleanup:
            require_no_pending_cleanup(directory)
        yield
    finally:
        conn.close()
