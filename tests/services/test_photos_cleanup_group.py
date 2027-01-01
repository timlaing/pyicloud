"""Filesystem transaction tests shared by private and Shared Library cleanup."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from pyicloud.services.photos import PhotosServiceException
from pyicloud.services.photos._cleanup_group import (
    CleanupMember,
    move_cleanup_group,
)
from pyicloud.services.photos.state import (
    SyncedPhotoResource,
    lock_photo_destination,
    require_no_pending_cleanup,
)
from tests.services.test_photos_sync import _review_temp


def _members(folder: Path) -> list[CleanupMember]:
    root = folder / ".pyicloud-state"
    root.mkdir()
    members = []
    for name in ("still.jpg", "motion.mov"):
        path = folder / name
        path.write_bytes(name.encode())
        entry = SyncedPhotoResource("asset", name, name)
        members.append(CleanupMember(entry, path, "identity"))
    return members


def _verify(member: CleanupMember, path: Path) -> bool:
    return path.is_file() and path.read_bytes() == member.entry.relative_path.encode()


@pytest.mark.parametrize("recoverable", [False, True])
def test_group_receipt_precedes_all_moves(recoverable: bool) -> None:
    """No file can detach before the entire asset mapping is persisted."""
    with _review_temp() as folder:
        members = _members(folder)
        root = folder / ".pyicloud-state" / "cleanup-pending"
        recovery = root.parent / "recovery"
        original_replace = os.replace

        def replace_file(source: Path, target: Path) -> None:
            receipt = next(root.glob("*/receipt.json"))
            data = json.loads(receipt.read_text(encoding="utf-8"))
            assert [row["path"] for row in data["members"]] == [
                "still.jpg",
                "motion.mov",
            ]
            if recoverable:
                assert (target.parent / "receipt.json").is_file()
            original_replace(source, target)

        committed = []

        def commit() -> None:
            assert not any(member.path.exists() for member in members)
            committed.append(True)

        with patch.object(os, "replace", side_effect=replace_file):
            moved = move_cleanup_group(
                folder,
                members,
                scope="scope",
                verify=_verify,
                safe_source=lambda _: True,
                stable=lambda: True,
                commit=commit,
                recovery_root=recovery if recoverable else None,
            )
        assert moved is not None
        assert committed == [True]
        assert all(item.payload.exists() == recoverable for item in moved)
        require_no_pending_cleanup(folder)


def test_group_recovery_rolls_back_on_unstable_inventory() -> None:
    """Rollback removes empty recovery slots and restores all original paths."""
    with _review_temp() as folder:
        members = _members(folder)
        recovery = folder / ".pyicloud-state" / "recovery"
        assert (
            move_cleanup_group(
                folder,
                members,
                scope="scope",
                verify=_verify,
                safe_source=lambda _: True,
                stable=lambda: False,
                commit=lambda: pytest.fail("unstable inventory committed"),
                recovery_root=recovery,
            )
            is None
        )
        assert not list(recovery.iterdir())
        assert all(_verify(member, member.path) for member in members)
        require_no_pending_cleanup(folder)


def test_group_refuses_redirected_journal_and_recovery() -> None:
    """Neither private state area may be redirected by a symbolic link."""
    with _review_temp() as folder:
        members = _members(folder)
        root = folder / ".pyicloud-state"
        link = root / "cleanup-pending"
        link.symlink_to(folder)
        with pytest.raises(
            PhotosServiceException, match="redirected cleanup|redirected Photos"
        ):
            require_no_pending_cleanup(folder)
        link.unlink()
        recovery = root / "recovery"
        recovery.symlink_to(folder)
        with pytest.raises(PhotosServiceException, match="redirected"):
            move_cleanup_group(
                folder,
                members,
                scope="scope",
                verify=_verify,
                safe_source=lambda _: True,
                stable=lambda: True,
                commit=lambda: pytest.fail("unsafe state committed"),
                recovery_root=recovery,
            )
        assert all(_verify(member, member.path) for member in members)


def test_group_receipt_failure_never_detaches_media() -> None:
    """A journal write failure cannot result in unrecorded detached data."""
    with _review_temp() as folder:
        members = _members(folder)
        with (
            patch(
                "pyicloud.services.photos._cleanup_group._write_receipt",
                side_effect=OSError("disk"),
            ),
            pytest.raises(PhotosServiceException, match="prepare"),
        ):
            move_cleanup_group(
                folder,
                members,
                scope="scope",
                verify=_verify,
                safe_source=lambda _: True,
                stable=lambda: True,
                commit=lambda: pytest.fail("unrecorded transaction committed"),
            )
        assert all(_verify(member, member.path) for member in members)
        with pytest.raises(PhotosServiceException, match="manual recovery"):
            require_no_pending_cleanup(folder)
        with (
            pytest.raises(PhotosServiceException, match="manual recovery"),
            lock_photo_destination(folder),
        ):
            pytest.fail("pending cleanup admitted a writer")
        with lock_photo_destination(folder, allow_pending_cleanup=True):
            assert all(_verify(member, member.path) for member in members)


@pytest.mark.parametrize(
    "change", ["before-move", "unsafe-rollback", "missing-payload", "after-commit"]
)
def test_group_preserves_uncertain_transactions(change: str) -> None:
    """A changed path, lost payload or post-commit discrepancy cannot be hidden."""
    with _review_temp() as folder:
        members = _members(folder)
        root = folder / ".pyicloud-state" / "cleanup-pending"
        original_replace = os.replace
        detached = False

        def safe_source(member: CleanupMember) -> bool:
            return not (
                change == "unsafe-rollback" and detached and member == members[0]
            )

        def verify(member: CleanupMember, path: Path) -> bool:
            if change == "before-move" and member == members[1]:
                return False
            return _verify(member, path)

        def replace_file(source: Path, target: Path) -> None:
            nonlocal detached
            if source == members[1].path:
                if change == "missing-payload":
                    next(root.glob("*/media-0")).unlink()
                if change in {"unsafe-rollback", "missing-payload"}:
                    raise OSError("second move failed")
            original_replace(source, target)
            detached = True

        def commit() -> None:
            assert change == "after-commit"
            next(root.glob("*/media-0")).write_bytes(b"changed")

        with patch.object(os, "replace", side_effect=replace_file):
            if change == "before-move":
                assert (
                    move_cleanup_group(
                        folder,
                        members,
                        scope="scope",
                        verify=verify,
                        safe_source=safe_source,
                        stable=lambda: True,
                        commit=commit,
                    )
                    is None
                )
                assert all(_verify(member, member.path) for member in members)
            else:
                with pytest.raises(PhotosServiceException, match="inspect"):
                    move_cleanup_group(
                        folder,
                        members,
                        scope="scope",
                        verify=verify,
                        safe_source=safe_source,
                        stable=lambda: True,
                        commit=commit,
                    )
                assert len(list(root.glob("*/receipt.json"))) == 1


def test_group_never_replaces_unexpected_quarantine_file() -> None:
    """An unexpected staged file is not ours to overwrite or restore."""
    with _review_temp() as folder:
        members = _members(folder)
        root = folder / ".pyicloud-state" / "cleanup-pending"
        original_replace = os.replace

        def replace_file(source: Path, target: Path) -> None:
            original_replace(source, target)
            if source == members[0].path:
                (target.parent / "media-1").write_bytes(b"unexpected")

        with (
            patch.object(os, "replace", side_effect=replace_file),
            pytest.raises(PhotosServiceException, match="inspect"),
        ):
            move_cleanup_group(
                folder,
                members,
                scope="scope",
                verify=_verify,
                safe_source=lambda _: True,
                stable=lambda: True,
                commit=lambda: pytest.fail("unexpected path committed"),
            )
        assert all(_verify(member, member.path) for member in members)
        assert [p.read_bytes() for p in root.glob("*/media-1")] == [b"unexpected"]
        with pytest.raises(PhotosServiceException, match="manual recovery"):
            require_no_pending_cleanup(folder)
