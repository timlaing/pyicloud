"""Publish and refresh Photos XMP files without assuming local ownership."""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from enum import Enum
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
from typing import Any, BinaryIO
import unicodedata
from xml.etree import ElementTree

from ._cleanup_group import CleanupMember, _flush_directory, move_cleanup_group
from ._zone_identity import bound_zone
from .exceptions import PhotosServiceException
from .materialize import (
    PhotoXmpMetadata,
    _create_temporary_xmp,
    _missing_xmp_fields,
    _xmp_bytes,
    build_xmp_metadata,
)
from .state import PhotoSyncState, SyncedPhotoResource


class XmpOutcome(str, Enum):
    """Distinguish metadata completion from a successful media transfer."""

    CURRENT = "already-current"
    CREATED = "xmp-created"
    REFRESHED = "xmp-refreshed"
    WOULD_CREATE = "would-create-xmp"
    WOULD_REFRESH = "would-refresh-xmp"
    CONFLICT = "xmp-conflict"
    UNAVAILABLE = "missing-metadata"
    FAILED = "local-metadata-failed"
    NOT_REQUESTED = "not-requested"

    @property
    def complete(self) -> bool:
        """Whether the requested metadata work is satisfied or shown in preview."""
        return self not in {self.CONFLICT, self.UNAVAILABLE, self.FAILED}

    @property
    def current(self) -> bool:
        """Whether this resource can count towards an early stop."""
        return self in {self.CURRENT, self.NOT_REQUESTED}


def xmp_scope(owner: str | None, library: Any) -> str | None:
    """Bind claims to account, database and zone, not a particular selection."""
    if not owner or not isinstance(getattr(library, "zone_id", None), dict):
        return None
    zone = bound_zone(library) if getattr(library, "service", None) else library.zone_id
    scope = getattr(library, "scope", "private")
    database = getattr(library, "database_scope", None)
    if scope == "private" and database is None:
        database = "private"
    if (
        not zone.get("zoneName")
        or database not in {"private", "shared"}
        or (scope != "private" and not zone.get("ownerRecordName"))
    ):
        return None
    return json.dumps([owner, scope, database, zone], sort_keys=True)


def _identity(info: os.stat_result) -> str:
    return (
        f"{info.st_dev}:{info.st_ino}:{info.st_size}:"
        f"{info.st_mtime_ns}:{getattr(info, 'st_birthtime_ns', 0)}:{info.st_ctime_ns}"
    )


def _fingerprint(path: Path, size: int) -> tuple[str, str] | None:
    """Read only the expected number of bytes from a stable, single-link file."""
    try:
        before = path.lstat()
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or before.st_size != size
        ):
            return None
        with os.fdopen(
            os.open(
                path,
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0),
            ),
            "rb",
        ) as handle:
            if _identity(os.fstat(handle.fileno())) != _identity(before):
                return None
            digest = hashlib.sha256(handle.read(size + 1)).hexdigest()
            after = os.fstat(handle.fileno())
        if _identity(after) == _identity(before) == _identity(path.lstat()):
            return digest, _identity(after)
    except OSError:
        pass
    return None


def _render(record: Any, adjusted: bool) -> bytes | None:
    try:
        metadata = build_xmp_metadata(record)
        if (
            metadata is None
            or metadata == PhotoXmpMetadata(toolkit=metadata.toolkit)
            or _missing_xmp_fields(record, metadata)
        ):
            return None
        if adjusted:
            metadata.orientation = None
        data = _xmp_bytes(metadata)
        ElementTree.fromstring(data)
        return data
    except (
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        OverflowError,
        ElementTree.ParseError,
    ):
        return None


@contextmanager
def _stage(path: Path, data: bytes) -> Generator[tuple[Path, BinaryIO], None, None]:
    fd, temporary = _create_temporary_xmp(path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            yield temporary, handle
    finally:
        with suppress(FileNotFoundError):
            temporary.unlink()


def _published_identity(path: Path, handle: BinaryIO, data: bytes) -> str:
    identity = _identity(os.fstat(handle.fileno()))
    if _fingerprint(path, len(data)) != (
        hashlib.sha256(data).hexdigest(),
        identity,
    ):
        raise OSError("Published Photos metadata changed")
    return identity


def _publish(
    path: Path, temporary: Path, handle: BinaryIO, data: bytes, *, fallback: bool
) -> str:
    try:
        os.link(temporary, path)
    except OSError as exc:
        if not fallback or exc.errno not in {
            errno.EPERM,
            errno.EOPNOTSUPP,
            errno.ENOTSUP,
            errno.ENOSYS,
            errno.EACCES,
        }:
            raise
        # A filesystem without hard links can still create an absent path
        # exclusively. Never use this fallback to replace an owned sidecar.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        # On an uncertain exclusive write leave the unclaimed file in
        # place: another process may have opened or edited it already.
        with os.fdopen(fd, "wb") as exclusive:
            exclusive.write(data)
            exclusive.flush()
            os.fsync(exclusive.fileno())
            return _published_identity(path, exclusive, data)
    with suppress(FileNotFoundError):
        temporary.unlink()
    identity = _published_identity(path, handle, data)
    if not fallback:
        # The old file may be purged after this commit, so the new name
        # must be durable first. Creation alone is safe without this step.
        _flush_directory(path.parent)
    return identity


def _claim(registry: PhotoSyncState, key: str) -> SyncedPhotoResource | None:
    return registry.get_resource(key, "path")


@dataclass(frozen=True)
class XmpExporter:
    """A destination-wide metadata writer using the shared path registry."""

    root: Path
    registry: PhotoSyncState
    scope: str | None
    safe_path: Callable[[Path, str], Path]

    def export(
        self,
        target: Path,
        asset_id: str,
        resource_key: str,
        record: Any,
        *,
        preview: bool,
    ) -> XmpOutcome:
        """Create, compare, or refresh only an unchanged owned sidecar."""
        data = _render(record, resource_key == "adjusted")
        if data is None:
            return XmpOutcome.UNAVAILABLE
        relative = target.relative_to(self.root.resolve()).as_posix() + ".xmp"
        try:
            path = self.safe_path(self.root, relative)
        except PhotosServiceException:
            return XmpOutcome.CONFLICT
        key = unicodedata.normalize("NFC", relative).casefold()
        claimant = (
            hashlib.sha256(
                json.dumps(["xmp", self.scope, asset_id, resource_key, key]).encode()
            ).hexdigest()
            if self.scope is not None
            else None
        )
        entry = _claim(self.registry, key)
        if entry is not None and (
            claimant is None
            or entry.checksum != claimant
            or entry.archived
            or entry.relative_path != relative
        ):
            return XmpOutcome.CONFLICT
        digest = hashlib.sha256(data).hexdigest()
        observed = _fingerprint(path, len(data))
        if observed is not None and observed[0] == digest:
            return XmpOutcome.CURRENT
        if path.exists() or path.is_symlink():
            if not self._owned(path, entry):
                return XmpOutcome.CONFLICT
            if preview:
                return XmpOutcome.WOULD_REFRESH
            assert entry is not None and claimant is not None
            return self._refresh(path, data, entry)
        if preview:
            return XmpOutcome.WOULD_CREATE
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with _stage(path, data) as (temporary, handle):
                if not self._safe(relative, path):
                    return XmpOutcome.CONFLICT
                identity = _publish(path, temporary, handle, data, fallback=True)
        except FileExistsError:
            return XmpOutcome.CONFLICT
        if claimant is not None:
            self.registry.upsert_resource(
                SyncedPhotoResource(
                    key,
                    "path",
                    relative,
                    len(data),
                    claimant,
                    local_digest=digest,
                    file_identity=identity,
                )
            )
        return XmpOutcome.CREATED

    def _safe(self, relative: str, path: Path) -> bool:
        try:
            return self.safe_path(self.root, relative) == path
        except PhotosServiceException:
            return False

    @staticmethod
    def _owned(path: Path, entry: SyncedPhotoResource | None) -> bool:
        return bool(
            entry is not None
            and entry.size is not None
            and entry.file_identity
            and entry.local_digest
            and _fingerprint(path, entry.size)
            == (entry.local_digest, entry.file_identity)
        )

    def _refresh(
        self, path: Path, data: bytes, entry: SyncedPhotoResource
    ) -> XmpOutcome:
        assert entry.file_identity and entry.size is not None
        original_identity = entry.file_identity
        size = entry.size

        def verify(member: CleanupMember, candidate: Path) -> bool:
            observed = _fingerprint(candidate, size)
            if observed is None or observed[0] != member.entry.local_digest:
                return False
            # A rename changes ctime. All other identity fields must match.
            return (
                observed[1] == original_identity
                if candidate == path
                else observed[1].rsplit(":", 1)[0]
                == original_identity.rsplit(":", 1)[0]
            )

        def safe_source(_member: CleanupMember) -> bool:
            return self._safe(entry.relative_path, path)

        with _stage(path, data) as (temporary, handle):
            # Never widen the permissions of an existing metadata file.
            original = path.lstat()
            if _identity(original) != original_identity:
                return XmpOutcome.CONFLICT
            if not hasattr(os, "fchmod"):
                return XmpOutcome.CONFLICT
            os.fchmod(
                handle.fileno(),
                stat.S_IMODE(original.st_mode)
                & stat.S_IMODE(os.fstat(handle.fileno()).st_mode)
                & 0o777,
            )
            # Check hard-link support before detaching anything.
            probe = temporary.with_suffix(".probe")
            os.link(temporary, probe)
            probe.unlink()

            def commit() -> None:
                if not safe_source(member):
                    raise PhotosServiceException("Photos metadata destination changed.")
                identity = _publish(path, temporary, handle, data, fallback=False)
                self.registry.upsert_resource(
                    replace(
                        entry,
                        size=len(data),
                        local_digest=hashlib.sha256(data).hexdigest(),
                        file_identity=identity,
                    )
                )

            member = CleanupMember(entry, path, original_identity)
            moved = move_cleanup_group(
                self.root,
                [member],
                scope=self.scope or "",
                verify=verify,
                safe_source=safe_source,
                stable=lambda: _claim(self.registry, entry.asset_id) == entry,
                commit=commit,
            )
        if moved is None:
            # Successful rollback may change ctime; do not silently adopt it.
            return XmpOutcome.CONFLICT
        return XmpOutcome.REFRESHED
