"""Bounded-memory multipart body for uploading a stream of known size."""

from collections.abc import Callable, Iterator
from typing import Protocol

from requests import Request

from pyicloud.exceptions import PyiCloudUploadSizeException

# Each chunk is one source read and one socket write. Transports apply their
# timeout to a whole write, so keep chunks small enough for slow uplinks.
UPLOAD_CHUNK_SIZE: int = 64 * 1024


class UploadSource(Protocol):  # pylint: disable=too-few-public-methods
    """The only part of a binary file object that a streamed upload needs."""

    def read(self, size: int, /) -> bytes:
        """Return up to ``size`` bytes, and nothing only at the end."""


class UploadAborted(Exception):
    """Carry an error raised by the caller's stream or callback past the transport.

    urllib3 and requests treat an ``OSError`` raised while sending as a network
    failure, and ignore a broken pipe or connection reset altogether. Wrapping
    the error keeps a failed read of the source from being mistaken for either.
    """

    def __init__(self, error: Exception) -> None:
        super().__init__("The upload source failed")
        self.error: Exception = error


class UploadStreamBody:
    """Iterate a single-file multipart body without buffering the file.

    requests streams any iterable body, and takes ``Content-Length`` from ``len``.
    That is an attribute because ``__len__`` cannot exceed ``sys.maxsize``, which
    is 2 GiB on 32-bit systems. The body deliberately has no ``read``: urllib3
    would then pick the read size. It can be iterated only once.
    """

    def __init__(
        self,
        stream: UploadSource,
        name: str,
        size: int,
        on_progress: Callable[[int], None] | None = None,
    ) -> None:
        self._stream: UploadSource = stream
        self._size: int = size
        self._on_progress: Callable[[int], None] | None = on_progress
        # Let requests encode an empty file, so that names are escaped and framed
        # exactly as in a regular upload, then send the content in between.
        envelope = Request(
            "POST", "https://upload.invalid", files={name: (name, b"")}
        ).prepare()
        self.content_type: str = envelope.headers["Content-Type"]
        boundary: str = self.content_type.partition("boundary=")[2]
        self._epilogue: bytes = f"\r\n--{boundary}--\r\n".encode()
        assert isinstance(envelope.body, bytes)
        self._preamble: bytes = envelope.body.removesuffix(self._epilogue)
        self.len: int = len(self._preamble) + size + len(self._epilogue)

    def __iter__(self) -> Iterator[bytes]:
        yield self._preamble
        sent: int = 0
        while sent < self._size:
            chunk: bytes = self._read(min(UPLOAD_CHUNK_SIZE, self._size - sent))
            if not chunk:
                raise PyiCloudUploadSizeException(
                    f"Upload stream ended after {sent} of {self._size} bytes"
                )
            if len(chunk) > self._size - sent:
                raise self._too_long()
            yield chunk
            sent += len(chunk)
            self._report(sent)
        # Look for excess content before the epilogue completes the request.
        if self._read(1):
            raise self._too_long()
        yield self._epilogue

    def _too_long(self) -> PyiCloudUploadSizeException:
        return PyiCloudUploadSizeException(
            f"Upload stream is longer than the declared {self._size} bytes"
        )

    def _read(self, size: int) -> bytes:
        try:
            # bytes() rejects text and None, whose length would break the framing.
            return bytes(self._stream.read(size))
        except Exception as err:
            raise UploadAborted(err) from err

    def _report(self, sent: int) -> None:
        if self._on_progress is None:
            return
        try:
            self._on_progress(sent)
        except Exception as err:
            raise UploadAborted(err) from err
