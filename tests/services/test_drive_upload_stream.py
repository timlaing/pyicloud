"""Streamed Drive uploads send exact framing in bounded reads."""

from collections.abc import Callable
import io
from typing import Any
from unittest.mock import Mock, patch

import pytest
from requests import PreparedRequest, Request, Response
from requests.adapters import BaseAdapter
from requests.exceptions import ConnectionError as RequestsConnectionError

from pyicloud import PyiCloudService
from pyicloud.exceptions import (
    PyiCloudAPIResponseException,
    PyiCloudConnectionException,
    PyiCloudUploadSizeException,
)
from pyicloud.services._upload_stream import UPLOAD_CHUNK_SIZE, UploadStreamBody
from pyicloud.services.drive import CLOUD_DOCS_ZONE, DriveNode, DriveService
from pyicloud.session import PyiCloudSession

NAME = "backup.tar"
CONTENT_URL = "https://content.example.test/upload"
REGISTER_URL = f"https://docs.example.test/ws/{CLOUD_DOCS_ZONE}/upload/web"
COMMIT_URL = f"https://docs.example.test/ws/{CLOUD_DOCS_ZONE}/update/documents"


class ReadOnlyStream:
    """A source with nothing but read(), recording every requested size."""

    def __init__(self, content: bytes, max_read: int | None = None) -> None:
        self._source = io.BytesIO(content)
        self._max_read = max_read
        self.reads: list[int] = []

    def read(self, size: int, /) -> bytes:
        """Return at most ``size`` bytes, or fewer when ``max_read`` is lower."""
        self.reads.append(size)
        return self._source.read(min(size, self._max_read or size))


class FailingStream(ReadOnlyStream):
    """A source that breaks after its content."""

    def __init__(self, content: bytes, error: Exception) -> None:
        super().__init__(content)
        self.error = error

    def read(self, size: int, /) -> bytes:
        """Raise once the content is exhausted."""
        chunk = super().read(size)
        if not chunk:
            raise self.error
        return chunk


class ContentAdapter(BaseAdapter):
    """Consume a request body as urllib3 does, chunk by chunk."""

    def __init__(self) -> None:
        super().__init__()
        self.request: PreparedRequest | None = None
        self.timeout: Any = None
        self.chunks: list[bytes] = []
        self.status = 200
        self.error: Exception | None = None
        self.reported_size: int | None = None

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def send(
        self,
        request: PreparedRequest,
        stream: bool = False,
        timeout: Any = None,
        verify: Any = True,
        cert: Any = None,
        proxies: Any = None,
    ) -> Response:
        """Read the body and answer like the content host."""
        self.request = request
        self.timeout = timeout
        try:
            for chunk in request.body or b"":
                assert isinstance(chunk, bytes)
                self.chunks.append(chunk)
        except OSError as err:
            # The real transport cannot tell this from a network failure.
            raise AssertionError("Source errors must not look like OSError") from err
        if self.error is not None:
            raise self.error
        size = self.reported_size
        if size is None:
            size = len(self.content)
        response = Response()
        response.status_code = self.status
        response.reason = "Synthetic"
        response.url = CONTENT_URL
        response.request = request
        response.headers["Location"] = "https://elsewhere.example.test/"
        response.raw = io.BytesIO(
            (
                '{"singleFile": {"fileChecksum": "sum", "wrappingKey": "key",'
                f' "referenceChecksum": "ref", "size": {size}}}}}'
            ).encode()
        )
        return response

    def close(self) -> None:
        """Nothing to release."""

    @property
    def content(self) -> bytes:
        """The file content between the multipart preamble and epilogue."""
        return b"".join(self.chunks[1:-1])


class Upload:
    """A Drive folder whose document requests are mocked, but not the content."""

    def __init__(self, session: PyiCloudSession) -> None:
        self.adapter = ContentAdapter()
        session.mount("https://content.example.test", self.adapter)
        self.params = {"clientId": "client", "dsid": "123"}
        self.drive = DriveService(
            "https://drive.example.test",
            "https://docs.example.test",
            session,
            self.params,
        )
        self.folder = DriveNode(
            self.drive, {"docwsid": "folder", "zone": CLOUD_DOCS_ZONE}
        )
        self.documents: list[tuple[str, dict[str, Any]]] = []
        self.rejected_url = ""
        self.post = session.post

    def dispatch(self, url: str, **kwargs: Any) -> Any:
        """Answer the document requests; pass the content through requests."""
        if url == CONTENT_URL:
            return self.post(url, **kwargs)
        self.documents.append((url, kwargs))
        return Mock(
            ok=url != self.rejected_url,
            status_code=400,
            reason="Synthetic rejection",
            json=lambda: [{"document_id": "document", "url": CONTENT_URL}],
        )

    @property
    def urls(self) -> list[str]:
        """The document requests made so far."""
        return [url for url, _ in self.documents]


@pytest.fixture(name="upload")
def upload_fixture(
    mock_service_with_cookies: PyiCloudService, monkeypatch: pytest.MonkeyPatch
) -> Upload:
    """Use the real session and requests pipeline for the content request."""
    monkeypatch.setattr(PyiCloudSession, "_load_session_data", Mock())
    monkeypatch.setattr(PyiCloudSession, "_save_session_data", Mock())
    session = PyiCloudSession(
        mock_service_with_cookies, client_id="client", cookie_directory=""
    )
    session.trust_env = False  # Do not look for a .netrc file.
    session.cookies = mock_service_with_cookies.session.cookies
    upload = Upload(session)
    monkeypatch.setattr(session, "post", upload.dispatch)
    monkeypatch.setattr("mimetypes.guess_type", lambda _: ("application/x-tar", None))
    return upload


@pytest.mark.parametrize("max_read", [None, 1000])
@pytest.mark.parametrize(
    "size", [1, UPLOAD_CHUNK_SIZE, 3 * UPLOAD_CHUNK_SIZE, 3 * UPLOAD_CHUNK_SIZE + 7]
)
def test_upload_streams_in_bounded_reads(
    upload: Upload, size: int, max_read: int | None
) -> None:
    """A read()-only source is sent with its exact length and never read whole."""
    content = bytes(index % 251 for index in range(size))
    stream = ReadOnlyStream(content, max_read)
    progress: list[int] = []

    upload.folder.upload_stream(
        stream, NAME, size, on_progress=progress.append, mtime=1, ctime=2
    )

    adapter = upload.adapter
    assert adapter.content == content
    assert max(stream.reads) <= UPLOAD_CHUNK_SIZE
    assert max(len(chunk) for chunk in adapter.chunks) <= UPLOAD_CHUNK_SIZE
    assert stream.reads[-1] == 1  # Only looks for excess content.
    assert progress == sorted(set(progress))
    assert progress[-1] == size
    assert adapter.request is not None
    headers = adapter.request.headers
    assert headers["Content-Length"] == str(len(b"".join(adapter.chunks)))
    assert "Transfer-Encoding" not in headers
    assert adapter.timeout is None

    assert upload.urls == [REGISTER_URL, COMMIT_URL]
    register, commit = (kwargs for _, kwargs in upload.documents)
    assert register["json"] == {
        "filename": NAME,
        "type": "FILE",
        "content_type": "application/x-tar",
        "size": size,
    }
    assert register["params"] == commit["params"]
    assert register["params"] == {**upload.params, "token": "768y9u"}
    assert "timeout" not in register
    assert "timeout" not in commit
    assert commit["json"]["document_id"] == "document"
    assert commit["json"]["path"] == {"starting_document_id": "folder", "path": NAME}
    assert commit["json"]["data"]["size"] == size
    assert commit["json"]["mtime"] == 1000
    assert commit["json"]["btime"] == 2000


def test_progress_follows_the_transport() -> None:
    """Bytes are reported after the transport took them, not when they are read."""
    progress: list[int] = []
    size = 2 * UPLOAD_CHUNK_SIZE
    chunks = iter(
        UploadStreamBody(ReadOnlyStream(b"x" * size), NAME, size, progress.append)
    )
    next(chunks)
    next(chunks)
    assert not progress
    next(chunks)
    assert progress == [UPLOAD_CHUNK_SIZE]


@pytest.mark.parametrize("name", [NAME, 'quote".tar', "line\r\nbreak.tar", "naïve.tar"])
@pytest.mark.parametrize("content", [b"", b"content"])
def test_body_matches_a_regular_upload(name: str, content: bytes) -> None:
    """Framing and escaping equal what requests sends for send_file()."""
    body = UploadStreamBody(ReadOnlyStream(content), name, len(content))
    file = io.BytesIO(content)
    file.name = name
    regular = Request("POST", CONTENT_URL, files={name: file}).prepare()
    assert isinstance(regular.body, bytes)
    prefix, _, boundary = body.content_type.partition("boundary=")
    regular_prefix, _, regular_boundary = regular.headers["Content-Type"].partition(
        "boundary="
    )
    assert prefix == regular_prefix
    expected = regular.body.replace(regular_boundary.encode(), boundary.encode())
    assert b"".join(body) == expected
    assert body.len == len(expected)


def test_length_is_not_limited_by_the_platform() -> None:
    """Multi-gigabyte sizes keep a Content-Length, also on 32-bit systems."""
    size = 5 * 1024**3
    body = UploadStreamBody(ReadOnlyStream(b""), NAME, size)
    request = Request("POST", CONTENT_URL, data=body).prepare()
    assert int(request.headers["Content-Length"]) == body.len > size
    assert not hasattr(body, "__len__")


def test_empty_upload_uses_current_time(upload: Upload) -> None:
    """Empty content is valid, and timestamps default to now."""
    with patch("pyicloud.services.drive.time.time", return_value=3):
        upload.folder.upload_stream(ReadOnlyStream(b""), NAME, 0)
    assert upload.adapter.content == b""
    commit = upload.documents[1][1]["json"]
    assert (commit["mtime"], commit["btime"]) == (3000, 3000)


def test_timeout_applies_to_every_request(upload: Upload) -> None:
    """The same timeout reaches registration, content and commit."""
    upload.folder.upload_stream(ReadOnlyStream(b"x"), NAME, 1, timeout=(1, 2))
    assert upload.adapter.timeout == (1, 2)
    assert [kwargs["timeout"] for _, kwargs in upload.documents] == [(1, 2), (1, 2)]


@pytest.mark.parametrize(
    ("actual", "message"),
    [
        (0, "ended after 0 of 10"),
        (9, "ended after 9 of 10"),
        (11, "longer than the declared 10"),
    ],
)
def test_size_mismatch_never_completes_the_request(
    upload: Upload, actual: int, message: str
) -> None:
    """A wrong size leaves the body short of its Content-Length and uncommitted."""
    stream = ReadOnlyStream(b"x" * actual)
    with pytest.raises(PyiCloudUploadSizeException, match=message):
        upload.folder.upload_stream(stream, NAME, 10)
    adapter = upload.adapter
    assert adapter.request is not None
    sent = len(b"".join(adapter.chunks))
    assert sent < int(adapter.request.headers["Content-Length"])
    assert upload.urls == [REGISTER_URL]


def test_oversized_read_is_rejected(upload: Upload) -> None:
    """A source ignoring the requested size cannot break the framing."""
    stream = Mock(read=Mock(return_value=b"x" * 11))
    with pytest.raises(PyiCloudUploadSizeException, match="longer"):
        upload.folder.upload_stream(stream, NAME, 10)
    assert upload.urls == [REGISTER_URL]


@pytest.mark.parametrize("value", ["text", None])
def test_source_must_return_bytes(upload: Upload, value: Any) -> None:
    """Text and non-blocking sources fail instead of sending a wrong length."""
    source = Mock(read=Mock(return_value=value))
    with pytest.raises(TypeError):
        upload.folder.upload_stream(source, NAME, 4)
    assert upload.urls == [REGISTER_URL]


@pytest.mark.parametrize(
    "error", [OSError("disk"), BrokenPipeError(), ConnectionResetError(), ValueError()]
)
def test_source_error_propagates_unchanged(upload: Upload, error: Exception) -> None:
    """A failing source is not reported as an iCloud connection problem."""
    stream = FailingStream(b"xy", error)
    with pytest.raises(type(error)) as raised:
        upload.folder.upload_stream(stream, NAME, 10)
    assert raised.value is error
    assert upload.urls == [REGISTER_URL]


def test_progress_error_cancels_the_upload(upload: Upload) -> None:
    """Callers can cancel from the callback; the source is not read further."""
    cancelled = RuntimeError("cancelled")
    stream = ReadOnlyStream(b"x" * 3 * UPLOAD_CHUNK_SIZE)
    with pytest.raises(RuntimeError) as raised:
        upload.folder.upload_stream(
            stream,
            NAME,
            3 * UPLOAD_CHUNK_SIZE,
            on_progress=Mock(side_effect=cancelled),
        )
    assert raised.value is cancelled
    assert len(stream.reads) == 1
    assert upload.urls == [REGISTER_URL]


def _reject_registration(upload: Upload) -> None:
    upload.rejected_url = REGISTER_URL


def _reject_content(upload: Upload) -> None:
    upload.adapter.status = 503


def _redirect_content(upload: Upload) -> None:
    upload.adapter.status = 307


def _reject_commit(upload: Upload) -> None:
    upload.rejected_url = COMMIT_URL


@pytest.mark.parametrize(
    ("fail", "code", "urls", "sent"),
    [
        (_reject_registration, 400, [REGISTER_URL], False),
        (_reject_content, 503, [REGISTER_URL], True),
        (_redirect_content, 307, [REGISTER_URL], True),
        (_reject_commit, 400, [REGISTER_URL, COMMIT_URL], True),
    ],
)
def test_http_errors_stop_the_upload(
    upload: Upload,
    fail: Callable[[Upload], None],
    code: int,
    urls: list[str],
    sent: bool,
) -> None:
    """Each stage reports its status, and nothing is retried or replayed."""
    fail(upload)
    stream = ReadOnlyStream(b"x" * 10)
    with pytest.raises(PyiCloudAPIResponseException) as raised:
        upload.folder.upload_stream(stream, NAME, 10)
    assert raised.value.code == code
    assert upload.urls == urls
    # A rejected registration leaves the source untouched for another attempt.
    assert stream.reads == ([10, 1] if sent else [])


def test_connection_loss_is_a_connection_error(upload: Upload) -> None:
    """Network failures keep the session's public exception."""
    upload.adapter.error = RequestsConnectionError()
    stream = ReadOnlyStream(b"x")
    with pytest.raises(PyiCloudConnectionException):
        upload.folder.upload_stream(stream, NAME, 1)
    assert upload.urls == [REGISTER_URL]


def test_incomplete_receipt_is_not_committed(upload: Upload) -> None:
    """Content that iCloud reports as truncated must not become a file."""
    upload.adapter.reported_size = 9
    stream = ReadOnlyStream(b"x" * 10)
    with pytest.raises(PyiCloudUploadSizeException, match="received 9 of 10"):
        upload.folder.upload_stream(stream, NAME, 10)
    assert upload.urls == [REGISTER_URL]


@pytest.mark.parametrize(("name", "size"), [("", 1), ("folder/file", 1), (NAME, -1)])
def test_invalid_arguments_make_no_request(
    upload: Upload, name: str, size: int
) -> None:
    """Unusable names and sizes are rejected before iCloud is contacted."""
    stream = ReadOnlyStream(b"x")
    with pytest.raises(ValueError, match="must"):
        upload.folder.upload_stream(stream, name, size)
    assert not upload.documents
