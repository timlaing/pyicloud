"""Regression tests for atomic standalone Photos CLI downloads."""

from collections.abc import Generator, Iterator
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
from typing import IO, Any
from unittest.mock import patch

import pytest
from typer.testing import Result

from pyicloud.cli.context import CLIAbort, write_photo_to_path
from tests.test_cmdline import TEST_ROOT, FakeAPI, _invoke


@pytest.fixture(name="download_dir")
def fixture_download_dir() -> Iterator[Path]:
    """Use a fresh destination in the test filesystem sandbox."""
    folder = Path(tempfile.mkdtemp(prefix="photos-download-", dir=TEST_ROOT))
    yield folder
    for child in sorted(folder.rglob("*"), reverse=True):
        if not child.is_symlink() and child.is_dir():
            child.rmdir()
        else:
            child.unlink()
    folder.rmdir()


def _download(api: FakeAPI, output: Path, *flags: str) -> Result:
    return _invoke(
        api,
        "photos",
        "download",
        "photo-1",
        "--output",
        str(output),
        *flags,
        output_format="json",
    )


def test_photo_download_publishes_to_nested_path(download_dir: Path) -> None:
    """Successful download keeps the established JSON result and exact bytes."""
    output = download_dir / "nested" / "photo.jpg"
    result = _download(FakeAPI(), output)
    assert result.exit_code == 0
    assert json.loads(result.stdout) == {
        "photo_id": "photo-1",
        "path": str(output),
        "version": "original",
    }
    assert output.read_bytes() == b"photo-1:original"
    assert list(output.parent.iterdir()) == [output]


def test_photo_download_existing_file_needs_overwrite(download_dir: Path) -> None:
    """A pre-existing file is never downloaded over without explicit consent."""
    api = FakeAPI()
    photo = api.photos.all["photo-1"]
    output = download_dir / "photo.jpg"
    output.write_bytes(b"keep")
    with patch.object(photo, "download", wraps=photo.download) as download:
        result = _download(api, output)
    assert isinstance(result.exception, CLIAbort)
    assert "Photos download destination already exists. Use --overwrite." in str(
        result.exception
    )
    download.assert_not_called()
    assert output.read_bytes() == b"keep"
    assert list(download_dir.iterdir()) == [output]


def test_photo_overwrite_is_atomic(download_dir: Path) -> None:
    """Old bytes remain visible until the complete staging file is published."""
    output = download_dir / "photo.jpg"
    output.write_bytes(b"keep")
    replace = os.replace

    def publish(source: Path, destination: Path) -> None:
        if Path(destination) == output:
            assert Path(source).parent == output.parent
            assert Path(source).read_bytes() == b"photo-1:original"
            assert output.read_bytes() == b"keep"
        replace(source, destination)

    with patch("pyicloud.cli.context.os.replace", side_effect=publish):
        result = _download(FakeAPI(), output, "--overwrite")
    assert result.exit_code == 0
    assert output.read_bytes() == b"photo-1:original"
    assert list(download_dir.iterdir()) == [output]


@pytest.mark.parametrize("overwrite", [False, True])
@pytest.mark.parametrize(
    "kind",
    [
        "symlink",
        "dangling",
        "directory",
        pytest.param(
            "fifo",
            marks=pytest.mark.skipif(
                not hasattr(os, "mkfifo"), reason="FIFO support is unavailable"
            ),
        ),
    ],
)
def test_photo_destination_rejects_non_regular_files(
    download_dir: Path, overwrite: bool, kind: str
) -> None:
    """Neither ordinary downloads nor overwrites follow destination symlinks."""
    output = download_dir / "photo.jpg"
    referent = download_dir / "referent"
    if kind == "directory":
        output.mkdir()
    elif kind == "fifo":
        os.mkfifo(output)
    else:
        if kind == "symlink":
            referent.write_bytes(b"keep")
        output.symlink_to(referent)
    api = FakeAPI()
    photo = api.photos.all["photo-1"]
    with patch.object(photo, "download", wraps=photo.download) as download:
        result = _download(api, output, *(["--overwrite"] if overwrite else []))
    assert isinstance(result.exception, CLIAbort)
    assert "not a regular file" in str(result.exception)
    download.assert_not_called()
    if kind == "directory":
        assert output.is_dir()
    elif kind == "fifo":
        assert output.is_fifo()
    else:
        assert output.is_symlink()
        if kind == "symlink":
            assert referent.read_bytes() == b"keep"
        else:
            assert not referent.exists()


@pytest.mark.parametrize("payload", [b"short", b"extra" * 10, None])
@pytest.mark.parametrize("overwrite", [False, True])
def test_invalid_photo_download_preserves_destination(
    download_dir: Path, payload: bytes | None, overwrite: bool
) -> None:
    """Missing or wrong-size downloaded bytes must never publish a file."""
    output = download_dir / "photo.jpg"
    if overwrite:
        output.write_bytes(b"keep")
    api = FakeAPI()
    photo = api.photos.all["photo-1"]
    with patch.object(photo, "download", return_value=payload):
        result = _download(api, output, *(["--overwrite"] if overwrite else []))
    assert isinstance(result.exception, CLIAbort)
    assert ("No data was returned" if payload is None else "size disagrees") in str(
        result.exception
    )
    if overwrite:
        assert output.read_bytes() == b"keep"
        assert list(download_dir.iterdir()) == [output]
    else:
        assert not list(download_dir.iterdir())


def test_photo_download_uses_selected_version_size(download_dir: Path) -> None:
    """Check the requested rendition, not the size of the original photo."""
    output = download_dir / "photo.jpg"
    api = FakeAPI()
    photo = api.photos.all["photo-1"]
    photo.resources["thumb"] = SimpleNamespace(size=2)
    with patch.object(photo, "download", return_value=b"ok") as download:
        result = _download(api, output, "--version", "thumb")
    assert result.exit_code == 0
    download.assert_called_once_with(version="thumb")
    assert output.read_bytes() == b"ok"


@pytest.mark.parametrize("missing_resource", [False, True])
def test_photo_download_without_known_size(
    download_dir: Path, missing_resource: bool
) -> None:
    """Unknown resource size preserves existing SDK behavior and stages bytes."""
    output = download_dir / "photo.jpg"
    api = FakeAPI()
    photo = api.photos.all["photo-1"]
    if missing_resource:
        photo.resources.clear()
    else:
        photo.resources["original"].size = None
    result = _download(api, output)
    assert result.exit_code == 0
    assert output.read_bytes() == b"photo-1:original"


@pytest.mark.parametrize("operation", ["fsync", "replace"])
def test_photo_local_io_failure_preserves_existing_file(
    download_dir: Path, operation: str
) -> None:
    """Failed local flush or publication reports a CLI error and cleans staging."""
    output = download_dir / "photo.jpg"
    output.write_bytes(b"keep")
    with (
        patch(f"pyicloud.cli.context.os.{operation}", side_effect=OSError("disk full")),
        pytest.raises(CLIAbort, match="Unable to save the Photos download: disk full"),
    ):
        write_photo_to_path(b"photo data", output, overwrite=True)
    assert output.read_bytes() == b"keep"
    assert list(download_dir.iterdir()) == [output]


@pytest.mark.parametrize("failure", ["short write", "disk full", "interrupted"])
def test_photo_staging_write_failure_preserves_existing_file(
    download_dir: Path, failure: str
) -> None:
    """Even a partially written staging file never overwrites the destination."""
    output = download_dir / "photo.jpg"
    output.write_bytes(b"keep")
    temporary_file = tempfile.NamedTemporaryFile

    @contextmanager
    def partial_write(*args: Any, **kwargs: Any) -> Generator[IO[bytes], None, None]:
        with temporary_file(*args, **kwargs) as staged:
            original_write = staged.write

            def write(data: bytes) -> int:
                count = original_write(data[:2])
                if failure == "disk full":
                    raise OSError("disk full")
                if failure == "interrupted":
                    raise KeyboardInterrupt
                return count

            with patch.object(staged, "write", side_effect=write):
                yield staged

    expected = KeyboardInterrupt if failure == "interrupted" else CLIAbort
    with (
        patch("pyicloud.cli.context.NamedTemporaryFile", side_effect=partial_write),
        pytest.raises(expected) as exc,
    ):
        write_photo_to_path(b"photo data", output, overwrite=True)
    if failure == "short write":
        assert "expected 10 bytes, got 2" in str(exc.value)
    assert output.read_bytes() == b"keep"
    assert list(download_dir.iterdir()) == [output]


def test_concurrent_photo_destination_creation_is_not_overwritten(
    download_dir: Path,
) -> None:
    """Default atomic publication loses to another writer creating the final path."""
    output = download_dir / "photo.jpg"
    link = os.link

    def competing_link(source: Path, destination: Path) -> None:
        destination.write_bytes(b"concurrent")
        link(source, destination)

    with patch("pyicloud.cli.context.os.link", side_effect=competing_link):
        result = _download(FakeAPI(), output)
    assert isinstance(result.exception, CLIAbort)
    assert "already exists" in str(result.exception)
    assert output.read_bytes() == b"concurrent"
    assert list(download_dir.iterdir()) == [output]


def test_photo_download_hard_link_failure_is_safe(download_dir: Path) -> None:
    """Unsupported filesystems fail safely rather than clobbering the final path."""
    output = download_dir / "photo.jpg"
    with patch(
        "pyicloud.cli.context.os.link",
        side_effect=OSError(errno.ENOTSUP, "not supported"),
    ):
        result = _download(FakeAPI(), output)
    assert isinstance(result.exception, CLIAbort)
    assert "hard links" in str(result.exception)
    assert not list(download_dir.iterdir())


def test_concurrent_photo_symlink_is_rejected_on_overwrite(download_dir: Path) -> None:
    """Recheck a destination that changes while the photo is being staged."""
    output = download_dir / "photo.jpg"
    referent = download_dir / "referent"
    referent.write_bytes(b"keep")
    flush = os.fsync

    def competing_symlink(fd: int) -> None:
        flush(fd)
        output.symlink_to(referent)

    with (
        patch("pyicloud.cli.context.os.fsync", side_effect=competing_symlink),
        pytest.raises(CLIAbort, match="not a regular file"),
    ):
        write_photo_to_path(b"photo data", output, overwrite=True)
    assert output.is_symlink()
    assert referent.read_bytes() == b"keep"
    assert set(download_dir.iterdir()) == {output, referent}


@pytest.mark.parametrize("size", [True, False, 1.0, "1", -1])
@pytest.mark.parametrize("overwrite", [False, True])
def test_photo_rejects_malformed_size(
    download_dir: Path, size: Any, overwrite: bool
) -> None:
    """Invalid revision metadata is never treated as a verified byte count."""
    output = download_dir / "photo.jpg"
    if overwrite:
        output.write_bytes(b"keep")
    api = FakeAPI()
    photo = api.photos.all["photo-1"]
    photo.resources["original"].size = size
    with patch.object(photo, "download", return_value=b"x"):
        result = _download(api, output, *(["--overwrite"] if overwrite else []))
    assert isinstance(result.exception, CLIAbort)
    assert "Invalid Photos download size" in str(result.exception)
    if overwrite:
        assert output.read_bytes() == b"keep"
    else:
        assert not output.exists()


def test_zero_size_is_verified(download_dir: Path) -> None:
    """A legitimate size of zero is not treated as missing metadata."""
    api = FakeAPI()
    photo = api.photos.all["photo-1"]
    photo.resources["original"].size = 0
    output = download_dir / "photo.jpg"
    with patch.object(photo, "download", return_value=b"x"):
        result = _download(api, output)
    assert isinstance(result.exception, CLIAbort)
    assert "size disagrees" in str(result.exception)
    assert not output.exists()
    with patch.object(photo, "download", return_value=b""):
        assert _download(api, output).exit_code == 0
    assert output.read_bytes() == b""


def test_photo_download_parent_collision_is_not_overwrite_error(
    download_dir: Path,
) -> None:
    """A parent appearing as a regular file cannot be fixed by --overwrite."""
    parent = download_dir / "parent"
    output = parent / "photo.jpg"
    mkdir = Path.mkdir

    def competing_parent(path: Path, *args: Any, **kwargs: Any) -> None:
        if path == parent:
            parent.write_bytes(b"not a directory")
        mkdir(path, *args, **kwargs)

    with (
        patch.object(Path, "mkdir", side_effect=competing_parent, autospec=True),
        pytest.raises(CLIAbort, match="Unable to save the Photos download") as exc,
    ):
        write_photo_to_path(b"data", output)
    assert "Use --overwrite" not in str(exc.value)
    assert parent.read_bytes() == b"not a directory"
