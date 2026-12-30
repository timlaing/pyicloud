"""Regression tests for complete, non-destructive Drive CLI downloads."""

from collections.abc import Iterator
import errno
import io
import os
from pathlib import Path
import tempfile
from typing import Any
from unittest.mock import Mock, PropertyMock, patch

import pytest
from requests import Response
from requests.exceptions import ChunkedEncodingError
from requests.structures import CaseInsensitiveDict

from pyicloud.cli.context import CLIAbort, _write_to_file, write_response_to_path
from pyicloud.exceptions import PyiCloudAPIResponseException
from pyicloud.services.drive import DriveNode
from tests.test_cmdline import TEST_ROOT, FakeAPI, _invoke


@pytest.fixture(name="download_dir")
def fixture_download_dir() -> Iterator[Path]:
    """Use a fresh directory within the test filesystem sandbox."""
    folder = Path(tempfile.mkdtemp(prefix="drive-download-", dir=TEST_ROOT))
    yield folder
    for child in sorted(folder.rglob("*"), reverse=True):
        if child.is_symlink() or child.is_file():
            child.unlink()
        elif child.is_dir():
            child.rmdir()
    folder.rmdir()


def _response(
    chunks: Iterator[bytes] | list[bytes],
    headers: dict[str, str] | None = None,
    *,
    status: int = 200,
) -> Mock:
    response = Mock(status_code=status, headers=CaseInsensitiveDict(headers or {}))
    response.iter_content.return_value = iter(chunks)
    return response


@pytest.mark.parametrize(
    ("metadata", "headers", "body"),
    [
        (3, {}, b"abc"),
        (None, {"Content-Length": "3"}, b"abc"),
        (3, {"Content-Length": "3"}, b"abc"),
        (3, {"Transfer-Encoding": "chunked"}, b"abc"),
        (0, {}, b""),
        (None, {"Content-Length": "0"}, b""),
        (3, {"content-encoding": "IDENTITY", "content-length": "3"}, b"abc"),
    ],
)
def test_verified_download_publishes_only_after_response_closes(
    download_dir: Path, metadata: int | None, headers: dict[str, str], body: bytes
) -> None:
    """The final filename is not visible during the stream or response close."""
    output = download_dir / "file.bin"

    def chunks() -> Iterator[bytes]:
        assert not output.exists()
        yield body
        assert not output.exists()

    response = _response(chunks(), headers)
    response.close.side_effect = lambda: (
        not output.exists()
        or pytest.fail("Destination appeared before closing the response")
    )
    write_response_to_path(response, output, expected_size=metadata)
    assert output.read_bytes() == body
    response.close.assert_called_once_with()
    assert list(download_dir.iterdir()) == [output]


@pytest.mark.parametrize(
    ("status", "headers", "metadata", "error"),
    [
        (206, {}, 3, "complete HTTP 200"),
        (204, {}, 0, "complete HTTP 200"),
        (302, {}, 3, "complete HTTP 200"),
        (200, {"Content-Range": "bytes 0-2/3"}, 3, "complete HTTP 200"),
        (200, {"Content-Encoding": "gzip"}, 3, "content encoding"),
        (200, {"Content-Length": "-1"}, 3, "invalid Content-Length"),
        (200, {"Content-Length": "3, 3"}, 3, "invalid Content-Length"),
        (200, {"Content-Length": "9" * 5000}, None, "invalid Content-Length"),
        (200, {"Content-Length": "3", "Transfer-Encoding": "chunked"}, 3, "framing"),
        (200, {"Transfer-Encoding": "gzip"}, 3, "transfer encoding"),
        (200, {"Content-Length": "4"}, 3, "disagrees"),
        (200, {}, None, "no verifiable byte count"),
    ],
)
def test_invalid_download_response_never_replaces_destination(
    download_dir: Path,
    status: int,
    headers: dict[str, str],
    metadata: int | None,
    error: str,
) -> None:
    """Invalid or unverifiable HTTP responses cannot overwrite a file."""
    output = download_dir / "file.bin"
    output.write_bytes(b"keep")
    response = _response([b"abc"], headers, status=status)
    with pytest.raises(CLIAbort, match=error):
        write_response_to_path(response, output, expected_size=metadata, overwrite=True)
    response.iter_content.assert_not_called()
    response.close.assert_called_once_with()
    assert output.read_bytes() == b"keep"
    assert list(download_dir.iterdir()) == [output]


@pytest.mark.parametrize(
    ("chunks", "error"),
    [([b"ab"], "Incomplete Drive download"), ([b"abc", b"d"], "exceeded")],
)
@pytest.mark.parametrize("existing", [True, False])
def test_wrong_byte_count_leaves_no_partial_file(
    download_dir: Path, chunks: list[bytes], error: str, existing: bool
) -> None:
    """Both premature EOF and oversize responses leave the destination intact."""
    output = download_dir / "file.bin"
    if existing:
        output.write_bytes(b"keep")
    response = _response(chunks, {"Content-Length": "3"})
    with pytest.raises(CLIAbort, match=error):
        write_response_to_path(response, output, overwrite=existing)
    response.close.assert_called_once_with()
    if existing:
        assert output.read_bytes() == b"keep"
        assert list(download_dir.iterdir()) == [output]
    else:
        assert not list(download_dir.iterdir())


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ChunkedEncodingError("reset"), CLIAbort),
        (OSError("disk full"), CLIAbort),
        (KeyboardInterrupt(), KeyboardInterrupt),
    ],
)
@pytest.mark.parametrize("existing", [True, False])
def test_interrupted_download_cleans_up(
    download_dir: Path,
    error: BaseException,
    expected: type[BaseException],
    existing: bool,
) -> None:
    """Transfers interrupted after bytes arrive leave no partial final output."""
    output = download_dir / "file.bin"
    if existing:
        output.write_bytes(b"keep")

    def chunks() -> Iterator[bytes]:
        yield b"ab"
        raise error

    response = _response(chunks())
    with pytest.raises(expected):
        write_response_to_path(response, output, expected_size=3, overwrite=existing)
    response.close.assert_called_once_with()
    if existing:
        assert output.read_bytes() == b"keep"
        assert list(download_dir.iterdir()) == [output]
    else:
        assert not list(download_dir.iterdir())


@pytest.mark.parametrize("operation", ["fsync", "replace"])
def test_local_io_failure_preserves_existing_file(
    download_dir: Path, operation: str
) -> None:
    """An error flushing or committing the staged file must preserve old bytes."""
    output = download_dir / "file.bin"
    output.write_bytes(b"keep")
    response = _response([b"abc"])
    with (
        patch(f"pyicloud.cli.context.os.{operation}", side_effect=OSError("disk full")),
        pytest.raises(CLIAbort, match="Unable to save"),
    ):
        write_response_to_path(response, output, expected_size=3, overwrite=True)
    response.close.assert_called_once_with()
    assert output.read_bytes() == b"keep"
    assert list(download_dir.iterdir()) == [output]


def test_short_write_is_rejected() -> None:
    """A local short write cannot be counted as a complete chunk."""
    response = _response([b"abc"])
    file_out = Mock(write=Mock(return_value=2))
    with pytest.raises(CLIAbort, match="Incomplete write"):
        _write_to_file(response, file_out)


def test_close_failure_prevents_publication(download_dir: Path) -> None:
    """Do not publish if closing the transport reports an error."""
    response = _response([b"abc"])
    response.close.side_effect = OSError("close failed")
    with pytest.raises(CLIAbort, match="Unable to save"):
        write_response_to_path(response, download_dir / "file.bin", expected_size=3)
    assert not list(download_dir.iterdir())


def test_overwrite_requires_opt_in_and_is_atomic(download_dir: Path) -> None:
    """The existing regular file survives until successful publication."""
    output = download_dir / "file.bin"
    output.write_bytes(b"keep")
    response = _response([b"abc"])
    with pytest.raises(CLIAbort, match="already exists"):
        write_response_to_path(response, output, expected_size=3)
    response.iter_content.assert_not_called()
    response.close.assert_called_once_with()
    assert output.read_bytes() == b"keep"

    def chunks() -> Iterator[bytes]:
        yield b"abc"
        assert output.read_bytes() == b"keep"

    write_response_to_path(_response(chunks()), output, expected_size=3, overwrite=True)
    assert output.read_bytes() == b"abc"
    assert list(download_dir.iterdir()) == [output]


@pytest.mark.parametrize("overwrite", [False, True])
@pytest.mark.parametrize("kind", ["symlink", "dangling", "directory"])
def test_non_regular_destination_rejected(
    download_dir: Path, overwrite: bool, kind: str
) -> None:
    """Do not follow destination symlinks or replace directories."""
    output = download_dir / "file.bin"
    referent = download_dir / "referent"
    if kind == "directory":
        output.mkdir()
    else:
        if kind == "symlink":
            referent.write_bytes(b"keep")
        output.symlink_to(referent)
    response = _response([b"abc"])
    with pytest.raises(CLIAbort, match="not a regular file"):
        write_response_to_path(response, output, expected_size=3, overwrite=overwrite)
    response.close.assert_called_once_with()
    if kind == "directory":
        assert output.is_dir()
    else:
        assert output.is_symlink()
        if kind == "symlink":
            assert referent.read_bytes() == b"keep"
        else:
            assert not referent.exists()


def test_concurrent_destination_creation_is_not_overwritten(download_dir: Path) -> None:
    """An atomic no-clobber publication must lose to a concurrent writer."""
    output = download_dir / "file.bin"

    def chunks() -> Iterator[bytes]:
        yield b"abc"
        output.write_bytes(b"concurrent")

    response = _response(chunks())
    with pytest.raises(CLIAbort, match="already exists"):
        write_response_to_path(response, output, expected_size=3)
    assert output.read_bytes() == b"concurrent"
    assert list(download_dir.iterdir()) == [output]


def test_concurrent_symlink_is_rejected_even_on_overwrite(download_dir: Path) -> None:
    """Recheck the destination after streaming before replacing it."""
    output = download_dir / "file.bin"
    referent = download_dir / "referent"
    referent.write_bytes(b"keep")

    def chunks() -> Iterator[bytes]:
        yield b"abc"
        output.symlink_to(referent)

    response = _response(chunks())
    with pytest.raises(CLIAbort, match="not a regular file"):
        write_response_to_path(response, output, expected_size=3, overwrite=True)
    assert output.is_symlink()
    assert referent.read_bytes() == b"keep"


def test_cleanup_failure_warns_without_erasing_success(
    download_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Cleanup problems must not conceal the successfully published destination."""
    output = download_dir / "file.bin"
    with patch.object(Path, "unlink", side_effect=PermissionError("denied")):
        write_response_to_path(_response([b"abc"]), output, expected_size=3)
    assert output.read_bytes() == b"abc"
    assert "Could not remove Drive download staging file" in caplog.text


@pytest.mark.parametrize("length", ["3", None])
def test_cli_package_download_uses_transport_size(
    download_dir: Path, length: str | None
) -> None:
    """Packaged representations use their own byte count, not the node's size."""
    api = FakeAPI()
    node = api.drive.root["report.txt"]
    output = download_dir / "package.bin"
    response = _response([b"abc"], {"Content-Length": length} if length else {})

    def fake_open(**kwargs: Any) -> Mock:
        assert kwargs["headers"] == {"Accept-Encoding": "identity"}
        kwargs["on_package_download"]()
        return response

    with patch.object(node, "open", side_effect=fake_open):
        result = _invoke(
            api, "drive", "download", "/report.txt", "--output", str(output)
        )
    response.close.assert_called_once_with()
    if length:
        assert result.exit_code == 0
        assert output.read_bytes() == b"abc"
    else:
        assert result.exit_code != 0
        assert not output.exists()


def test_cli_overwrite_option_preserves_file_until_validated(
    download_dir: Path,
) -> None:
    """The real CLI must opt in to replacing a destination."""
    api = FakeAPI()
    output = download_dir / "file.bin"
    output.write_bytes(b"keep")
    args = ("drive", "download", "/report.txt", "--output", str(output))
    with patch.object(api.drive.root["report.txt"], "open") as open_file:
        assert _invoke(api, *args).exit_code != 0
        open_file.assert_not_called()
    assert output.read_bytes() == b"keep"
    assert _invoke(api, *args, "--overwrite").exit_code == 0
    assert output.read_bytes() == b"hello"


def test_cli_closes_response_if_size_lookup_fails(download_dir: Path) -> None:
    """A metadata error after opening must not leak the response."""
    api = FakeAPI()
    node = api.drive.root["report.txt"]
    output = download_dir / "file.bin"
    response = _response([b"abc"])
    with (
        patch.object(node, "open", return_value=response),
        patch.object(
            type(node), "size", new_callable=PropertyMock, create=True
        ) as size,
    ):
        size.side_effect = ValueError("invalid size")
        result = _invoke(
            api, "drive", "download", "/report.txt", "--output", str(output)
        )
    assert result.exit_code != 0
    response.close.assert_called_once_with()
    assert not output.exists()


@pytest.mark.parametrize(
    ("reason", "code", "abort"),
    [
        ("Invalid Drive file size", None, True),
        ("Invalid refreshed Drive file metadata", None, True),
        ("Apple outage", 503, False),
    ],
)
def test_cli_open_api_errors_report_cleanly(
    download_dir: Path, reason: str, code: int | None, abort: bool
) -> None:
    """Non-5xx metadata errors become CLIAbort; 5xx keeps the outage hint path."""
    api = FakeAPI()
    output = download_dir / "file.bin"
    error = PyiCloudAPIResponseException(reason, code)
    with patch.object(api.drive.root["report.txt"], "open", side_effect=error):
        result = _invoke(
            api, "drive", "download", "/report.txt", "--output", str(output)
        )
    expected = CLIAbort if abort else PyiCloudAPIResponseException
    assert isinstance(result.exception, expected)
    assert reason in str(result.exception)
    assert not output.exists()


@pytest.mark.parametrize("path", ["/", "/report.txt"])
@pytest.mark.parametrize(
    ("reason", "code", "abort"),
    [
        ("Invalid Drive file size", None, True),
        ("Apple outage", 503, False),
    ],
)
def test_cli_drive_list_metadata_error_reporting(
    path: str, reason: str, code: int | None, abort: bool
) -> None:
    """Malformed Drive metadata becomes CLIAbort; 5xx keeps the outage path."""
    api = FakeAPI()
    error = PyiCloudAPIResponseException(reason, code)
    with patch("pyicloud.cli.commands.drive.normalize_drive_node", side_effect=error):
        result = _invoke(api, "drive", "list", path)
    expected = CLIAbort if abort else PyiCloudAPIResponseException
    assert isinstance(result.exception, expected)
    assert reason in str(result.exception)


def test_cli_missing_download_representation_aborts(download_dir: Path) -> None:
    """A token response without a usable URL reports a clean CLI error."""
    api = FakeAPI()
    output = download_dir / "file.bin"
    error = KeyError("'data_token' nor 'package_token'")
    with patch.object(api.drive.root["report.txt"], "open", side_effect=error):
        result = _invoke(
            api, "drive", "download", "/report.txt", "--output", str(output)
        )
    assert isinstance(result.exception, CLIAbort)
    assert "No downloadable representation" in str(result.exception)
    assert not output.exists()


def test_cli_invalid_size_closes_response_and_aborts(download_dir: Path) -> None:
    """Invalid size metadata closes the open response and raises CLIAbort."""
    api = FakeAPI()
    node = api.drive.root["report.txt"]
    output = download_dir / "file.bin"
    response = _response([b"abc"])
    with (
        patch.object(node, "open", return_value=response),
        patch.object(
            type(node), "size", new_callable=PropertyMock, create=True
        ) as size,
    ):
        size.side_effect = PyiCloudAPIResponseException("Invalid Drive file size")
        result = _invoke(
            api, "drive", "download", "/report.txt", "--output", str(output)
        )
    assert isinstance(result.exception, CLIAbort)
    assert "Invalid Drive file size" in str(result.exception)
    response.close.assert_called_once_with()
    assert not output.exists()


def test_destination_inspection_failure_closes_response(download_dir: Path) -> None:
    """An inaccessible destination must stop the transfer before staging."""
    response = _response([b"abc"])
    output = download_dir / "file.bin"
    with (
        patch.object(Path, "lstat", side_effect=PermissionError("denied")),
        pytest.raises(CLIAbort, match="Unable to inspect"),
    ):
        write_response_to_path(response, output, expected_size=3)
    response.close.assert_called_once_with()
    response.iter_content.assert_not_called()
    assert not list(download_dir.iterdir())


def test_no_clobber_publication_requires_hard_link_support(download_dir: Path) -> None:
    """Unsupported filesystems fail safely with a hard-link hint."""
    output = download_dir / "file.bin"
    response = _response([b"abc"])
    error = OSError(errno.ENOTSUP, "Operation not supported")
    with (
        patch("pyicloud.cli.context.os.link", side_effect=error),
        pytest.raises(CLIAbort, match="hard links") as raised,
    ):
        write_response_to_path(response, output, expected_size=3)
    assert "Operation not supported" in str(raised.value)
    assert "--overwrite" in str(raised.value)
    response.close.assert_called_once_with()
    assert not list(download_dir.iterdir())


def test_save_failure_includes_os_reason(download_dir: Path) -> None:
    """Local I/O failures report the underlying reason to the CLI user."""
    output = download_dir / "file.bin"
    response = _response([b"abc"])
    error = OSError(errno.ENOSPC, "No space left on device")
    with (
        patch("pyicloud.cli.context.os.fsync", side_effect=error),
        pytest.raises(CLIAbort, match="No space left on device"),
    ):
        write_response_to_path(response, output, expected_size=3)
    assert not output.exists()


def test_directory_fsync_persists_publication(download_dir: Path) -> None:
    """Publication flushes both the staged file and its directory entry."""
    output = download_dir / "file.bin"
    with patch("pyicloud.cli.context.os.fsync", wraps=os.fsync) as fsync:
        write_response_to_path(_response([b"abc"]), output, expected_size=3)
    assert fsync.call_count == 2
    assert output.read_bytes() == b"abc"


def test_directory_fsync_failure_warns_without_erasing_success(
    download_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A directory sync error after publication warns without hiding success."""
    output = download_dir / "file.bin"
    error = OSError(errno.EIO, "I/O error")
    with patch("pyicloud.cli.context.os.fsync", side_effect=[None, error]):
        write_response_to_path(_response([b"abc"]), output, expected_size=3)
    assert "Could not sync Drive download directory" in caplog.text
    assert "I/O error" in caplog.text
    assert output.read_bytes() == b"abc"


def test_directory_open_for_sync_failure_warns(
    download_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Filesystems that cannot open a directory fd warn without failing publication."""
    output = download_dir / "file.bin"
    real_open = os.open

    def guarded_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if Path(path) == download_dir:
            raise OSError(errno.EPERM, "Operation not permitted")
        return real_open(path, flags, *args, **kwargs)

    with patch("pyicloud.cli.context.os.open", side_effect=guarded_open):
        write_response_to_path(_response([b"abc"]), output, expected_size=3)
    assert "Could not open Drive download directory for sync" in caplog.text
    assert output.read_bytes() == b"abc"


@pytest.mark.parametrize("size", [0, "0", 3, "3"])
@pytest.mark.parametrize("parent_id", [None, "P"])
def test_cli_uses_refreshed_size_from_real_drive_node(
    download_dir: Path, size: int | str, parent_id: str | None
) -> None:
    """Cached zero sizes are revalidated before the verifier chooses a byte count."""
    api = FakeAPI()
    connection = Mock()
    data = {
        "drivewsid": "F",
        "docwsid": "D",
        "zone": "Z",
        "type": "FILE",
        "name": "report",
        "extension": "txt",
        "size": 0,
    }
    if parent_id:
        data["parentId"] = parent_id
    fresh = {**data, "size": size}
    connection.get_node_data.return_value = (
        {"drivewsid": parent_id, "items": [fresh]} if parent_id else fresh
    )
    response = Response()
    response.status_code = 200
    response.raw = io.BytesIO(b"abc")
    connection.get_file.return_value = response
    node = DriveNode(connection, data)
    api.drive.root = {"report.txt": node}
    output = download_dir / "file.bin"
    result = _invoke(api, "drive", "download", "/report.txt", "--output", str(output))
    assert result.exit_code == 0
    connection.get_node_data.assert_called_once_with(parent_id or "F", None)
    if int(size):
        assert output.read_bytes() == b"abc"
        connection.get_file.assert_called_once()
    else:
        assert output.read_bytes() == b""
        connection.get_file.assert_not_called()
