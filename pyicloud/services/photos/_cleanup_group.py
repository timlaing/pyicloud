"""Journalled local cleanup of complete, verified Photos asset groups."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
import json
import os
from pathlib import Path
import secrets
import sqlite3

from .exceptions import PhotosServiceException
from .state import SyncedPhotoResource, pending_cleanup_root, require_no_pending_cleanup


@dataclass(frozen=True, slots=True)
class CleanupMember:
    """A verified path and its exact original file identity."""

    entry: SyncedPhotoResource
    path: Path
    identity: str


@dataclass(frozen=True, slots=True)
class StagedMember:
    """A planned quarantine location, recorded before any file is moved."""

    member: CleanupMember
    payload: Path
    recovery_id: str = ""


def asset_groups(
    entries: Iterable[SyncedPhotoResource],
) -> Iterator[list[SyncedPhotoResource]]:
    """Group by manifest asset identity, never filename similarity."""
    groups: dict[str, list[SyncedPhotoResource]] = {}
    for entry in entries:
        groups.setdefault(entry.asset_id, []).append(entry)
    yield from groups.values()


def _flush_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_receipt(path: Path, receipt: object) -> None:
    with path.open("x", encoding="utf-8") as handle:
        json.dump(receipt, handle)
        handle.flush()
        os.fsync(handle.fileno())
    _flush_directory(path.parent)


def _stage_plan(
    slot: Path, members: list[CleanupMember], recovery_root: Path | None
) -> list[StagedMember]:
    staged = []
    for index, member in enumerate(members):
        token = secrets.token_hex(16) if recovery_root is not None else ""
        payload = (
            recovery_root / token / "media"
            if recovery_root is not None
            else slot / f"media-{index}"
        )
        staged.append(StagedMember(member, payload, token))
    return staged


def _prepare(slot: Path, staged: list[StagedMember], scope: str) -> None:
    _write_receipt(
        slot / "receipt.json",
        {
            "scope": scope,
            "members": [
                {
                    "path": item.member.entry.relative_path,
                    "asset": item.member.entry.asset_id,
                    "resource": item.member.entry.resource_key,
                    "digest": item.member.entry.local_digest,
                    "identity": item.member.identity,
                    "payload": str(item.payload),
                }
                for item in staged
            ],
        },
    )
    for item in staged:
        if not item.recovery_id:
            continue
        parent = item.payload.parent
        parent.mkdir(mode=0o700)
        _flush_directory(parent.parent)
        _write_receipt(
            parent / "receipt.json",
            {
                "path": item.member.entry.relative_path,
                "digest": item.member.entry.local_digest,
            },
        )


def _remove_receipts(slot: Path, staged: list[StagedMember]) -> None:
    for item in staged:
        if item.recovery_id and item.payload.parent.exists():
            (item.payload.parent / "receipt.json").unlink(missing_ok=True)
            item.payload.parent.rmdir()
            _flush_directory(item.payload.parent.parent)
    (slot / "receipt.json").unlink(missing_ok=True)
    slot.rmdir()
    _flush_directory(slot.parent)


def _rollback(
    staged: list[StagedMember],
    detached: set[Path],
    safe_source: Callable[[CleanupMember], bool],
) -> bool:
    """Restore without overwriting a concurrent arrival, preserving all failures."""
    complete = True
    for item in reversed(staged):
        try:
            present = item.payload.exists() or item.payload.is_symlink()
            if item.payload not in detached:
                # A failed/uncertain rename or unexpected destination is not
                # authority to restore a file that we did not detach.
                if present or not (
                    item.member.path.exists() or item.member.path.is_symlink()
                ):
                    complete = False
                continue
            if not present:
                complete = False
                continue
            if not safe_source(item.member):
                complete = False
                continue
            os.link(item.payload, item.member.path, follow_symlinks=False)
            _flush_directory(item.member.path.parent)
            item.payload.unlink()
            _flush_directory(item.payload.parent)
        except OSError:
            complete = False
    return complete


def _detach(
    staged: list[StagedMember],
    verify: Callable[[CleanupMember, Path], bool],
    safe_source: Callable[[CleanupMember], bool],
    stable: Callable[[], bool],
    detached: set[Path],
) -> None:
    for item in staged:
        member = item.member
        if not safe_source(member) or not verify(member, member.path):
            raise PhotosServiceException("Photos cleanup group changed before move.")
        if item.payload.exists() or item.payload.is_symlink():
            raise PhotosServiceException("Occupied Photos quarantine path.")
        os.replace(member.path, item.payload)
        detached.add(item.payload)
        _flush_directory(member.path.parent)
        _flush_directory(item.payload.parent)
        if not verify(member, item.payload):
            raise PhotosServiceException("Photos cleanup group changed during move.")
    if not stable() or not all(
        safe_source(item.member)
        and not item.member.path.exists()
        and not item.member.path.is_symlink()
        and verify(item.member, item.payload)
        for item in staged
    ):
        raise PhotosServiceException("Photos cleanup group changed before commit.")


def move_cleanup_group(
    directory: Path,
    members: list[CleanupMember],
    *,
    scope: str,
    verify: Callable[[CleanupMember, Path], bool],
    safe_source: Callable[[CleanupMember], bool],
    stable: Callable[[], bool],
    commit: Callable[[], None],
    recovery_root: Path | None = None,
) -> list[StagedMember] | None:
    """Detach all verified members before committing either state database.

    A durable receipt precedes every move. Ordinary move failures roll back;
    an uncertain rollback or state commit leaves the receipt and payloads
    intact and prevents further sync until manually reconciled.
    """
    root = pending_cleanup_root(directory)
    require_no_pending_cleanup(directory)
    root.mkdir(mode=0o700, exist_ok=True)
    _flush_directory(root.parent)
    if recovery_root is not None:
        if recovery_root.is_symlink() or recovery_root.parent.resolve() != root.parent:
            raise PhotosServiceException("Refusing redirected Photos recovery state.")
        recovery_root = root.parent / recovery_root.name
        recovery_root.mkdir(mode=0o700, exist_ok=True)
        _flush_directory(recovery_root.parent)
    slot = root / secrets.token_hex(16)
    slot.mkdir(mode=0o700)
    _flush_directory(root)
    staged = _stage_plan(slot, members, recovery_root)
    # Do not attempt rollback or remove recovery slots after preparation fails:
    # an unexpected preexisting slot does not belong to this transaction.
    try:
        _prepare(slot, staged, scope)
    except OSError as exc:
        raise PhotosServiceException(
            f"Unable to prepare Photos cleanup receipt; inspect {slot}."
        ) from exc
    detached: set[Path] = set()
    try:
        _detach(staged, verify, safe_source, stable, detached)
    except (OSError, PhotosServiceException) as exc:
        if _rollback(staged, detached, safe_source):
            _remove_receipts(slot, staged)
            return None
        raise PhotosServiceException(
            f"Photos cleanup could not safely restore every file; inspect {slot}."
        ) from exc
    # From here, a database failure can leave partially committed state.
    # Do not silently restore paths against uncertain manifest ownership.
    try:
        commit()
        _write_receipt(slot / "committed.json", {"committed": True})
        if recovery_root is None:
            # All original names are detached and both manifests committed.
            # Leave the receipt on a purge failure for manual inspection.
            if not all(verify(item.member, item.payload) for item in staged):
                raise PhotosServiceException("Quarantined Photos changed after commit.")
            for item in staged:
                item.payload.unlink()
        (slot / "committed.json").unlink()
        (slot / "receipt.json").unlink()
        slot.rmdir()
        _flush_directory(root)
    except (OSError, sqlite3.Error, PhotosServiceException) as exc:
        raise PhotosServiceException(
            f"Photos cleanup commit or purge is uncertain; inspect {slot}."
        ) from exc
    return staged
