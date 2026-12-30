"""Explicitly opted-in bounded content and server-discovered binary downloads."""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass, field
import re
from secrets import token_urlsafe
import time
from typing import Any
from urllib.parse import urlsplit

from requests import Session

from pyicloud.services._drive_download_version import DriveDownloadVersion
from pyicloud.services.drive import CLOUD_DOCS_ZONE, DriveNode, DriveService
from pyicloud.services.photos.service import PhotoAsset

from .additional import AdditionalReads, text
from .context import BoundedAdapter, SessionOwner, ToolFailure
from .one_shot import validate_metadata_session
from .reads import ReadResult, bounded_result


@dataclass
class DownloadState:
    """Bind resumed chunks to the selected representation and its total length."""

    resource: Any
    etag: str | None = None
    active: bool = False
    binding: str = ""
    touched: float = field(default_factory=time.monotonic)
    total_size: int | None = None
    drive_version: DriveDownloadVersion | None = None


def clipped_text(value: str, maximum: int) -> tuple[str, bool]:
    """Bound UTF-8 bytes, never split a code point or silently claim completeness."""
    raw = value.encode("utf-8")
    return raw[:maximum].decode("utf-8", errors="ignore"), len(raw) <= maximum


def resource_url(value: str | None) -> str:
    """Only discovered HTTPS Apple resources; no caller URLs or credentials."""
    try:
        parsed = urlsplit(value or "")
        port = parsed.port
    except ValueError:
        raise ToolFailure("invalid_resource_url") from None
    host = parsed.hostname or ""
    suffixes = (
        "icloud.com",
        "icloud-content.com",
        "apple.com",
        "icloud.com.cn",
        "icloud-content.com.cn",
    )
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
        or not any(host == suffix or host.endswith("." + suffix) for suffix in suffixes)
    ):
        raise ToolFailure("invalid_resource_url")
    return value or ""


def _partial_range(response: Any, offset: int, data: bytes) -> int:
    """Validate range geometry and return the advertised representation length."""
    header = response.headers.get("Content-Range")
    if not isinstance(header, str):
        raise ToolFailure("invalid_download_range")
    matched = re.fullmatch(r"bytes (\d{1,19})-(\d{1,19})/(\d{1,19})", header, re.ASCII)
    if matched is None:
        raise ToolFailure("invalid_download_range")
    first, last, total = map(int, matched.groups())
    if (
        first != offset
        or last - first + 1 != len(data)
        or last >= total
        or total > 2**63
        or not data
    ):
        raise ToolFailure("invalid_download_range")
    return total


def _known_drive_size(resource: DriveNode) -> int | None:
    """Use only a valid ordinary-file byte count, not coerced or absent metadata."""
    value = resource.data.get("size")
    if isinstance(value, str) and re.fullmatch(r"\d{1,19}", value, re.ASCII):
        value = int(value)
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 2**63:
        return value
    return None


def _private_drive_version_supported(resource: Any) -> bool:
    """Limit token-based version checks to the observed ordinary private SDK route."""
    if type(resource) not in {DriveNode} or type(resource.connection) not in {
        DriveService
    }:
        return False
    data = resource.data
    document_id = data.get("docwsid")
    if (
        not isinstance(document_id, str)
        or not document_id
        or data.get("drivewsid") != f"FILE::{CLOUD_DOCS_ZONE}::{document_id}"
        or data.get("zone") != CLOUD_DOCS_ZONE
        or data.get("type") != "FILE"
        or data.get("share")
        or data.get("shareID")
        or getattr(resource.open, "__func__", None) is not DriveNode.open
        or getattr(resource.connection.get_file, "__func__", None)
        is not DriveService.get_file
    ):
        return False
    try:
        resource_url(resource.connection.document_root)
    except ToolFailure:
        return False
    return True


def _strong_etag(etag: Any) -> str | None:
    """Accept only a syntactically valid strong HTTP entity tag."""
    if isinstance(etag, str) and re.fullmatch(r'"[\x21\x23-\x7e\x80-\xff]*"', etag):
        return etag
    return None


def _response_total(response: Any, offset: int, data: bytes) -> int:
    """Reject contradictory framing before exposing any bytes to the caller."""
    if response.status_code != 206 and (response.status_code != 200 or offset != 0):
        raise ToolFailure("download_rejected")
    length = response.headers.get("Content-Length")
    if length is not None and (
        not isinstance(length, str)
        or re.fullmatch(r"\d{1,19}", length, re.ASCII) is None
        or int(length) != len(data)
    ):
        raise ToolFailure("invalid_download_size")
    if response.status_code == 200:
        if "Content-Range" in response.headers:
            raise ToolFailure("invalid_download_range")
        return len(data)
    return _partial_range(response, offset, data)


def _download_bytes(response: Any, maximum: int) -> bytes:
    """Stop streamed responses at the chunk bound; never materialize full content."""
    data = bytearray()
    for chunk in response.iter_content(chunk_size=min(8192, maximum + 1)):
        if not isinstance(chunk, bytes) or len(data) + len(chunk) > maximum:
            raise ToolFailure("content_too_large")
        data.extend(chunk)
    return bytes(data)


def download_chunk(
    state: DownloadState,
    response: Any,
    offset: int,
    maximum: int,
    filename: str,
    *,
    expected_size: int | None = None,
    drive_version: DriveDownloadVersion | None = None,
) -> ReadResult:
    """Validate representation size and version before returning a bounded range."""
    try:
        data = _download_bytes(response, maximum)
        total = _response_total(response, offset, data)
        etag = response.headers.get("ETag")
        if state.etag is not None and etag != state.etag:
            raise ToolFailure("stale_download")
        if state.drive_version is not None and drive_version != state.drive_version:
            raise ToolFailure("stale_download")
        if state.total_size is not None and total != state.total_size:
            raise ToolFailure("stale_download")
        if expected_size is not None and total != expected_size:
            raise ToolFailure("invalid_download_size")
        # Range access can skip earlier bytes; completeness refers to EOF only.
        complete = offset + len(data) == total
        next_offset = None if complete else offset + len(data)
        strong_etag = _strong_etag(etag)
        if not complete and strong_etag is None:
            if etag is not None or drive_version is None or state.etag is not None:
                raise ToolFailure("download_requires_strong_etag")
            # The ordinary private Drive data-token route has been observed
            # to keep its original bytes even after same-size replacement.
            # Never substitute a metadata revision or a byte count alone.
            state.drive_version = drive_version
        if strong_etag is not None:
            state.etag = strong_etag
        state.total_size = total
        state.active = not complete
        state.touched = time.monotonic()
        return bounded_result(
            [
                {
                    "filename": filename,
                    "offset": offset,
                    "data_base64": base64.b64encode(data).decode("ascii"),
                    "next_offset": next_offset,
                    "total_size": total,
                }
            ],
            1,
            complete=complete,
        )
    finally:
        response.close()


class ContentReads:
    """No content tools are authorized by metadata opt-in alone."""

    def __init__(self, additional: AdditionalReads) -> None:
        self.additional = additional
        self._downloads: dict[str, DownloadState] = {}

    async def _run(
        self,
        service: str,
        maximum: int,
        ceiling: int,
        operation: Callable[[Any], ReadResult],
    ) -> ReadResult:
        if service not in self.additional.reads.owner.config.content_services:
            return ReadResult(error="content_disabled")
        if not 1 <= maximum <= ceiling:
            return ReadResult(error="invalid_argument")
        return await self.additional.reads.execute(service, 1, operation)

    async def note(self, handle: str, maximum: int) -> ReadResult:
        """Return untrusted plaintext without attachments or HTML rendering."""

        def read(client: Any) -> ReadResult:
            identifier = self.additional.resolve("note", handle)
            note = client.notes.get(identifier, with_attachments=False)
            if note.is_locked or note.text is None:
                raise ToolFailure("content_unavailable")
            body, complete = clipped_text(note.text, maximum)
            return bounded_result(
                [{"title": text(note.title), "text": body, "untrusted": True}],
                1,
                complete=complete,
            )

        return await self._run("notes", maximum, 32768, read)

    async def mail_body(self, handle: str, maximum: int) -> ReadResult:
        """Fetch fresh typed message context; HTML is data and headers are omitted."""

        def read(client: Any) -> ReadResult:
            previous = self.additional.resolve("mail-message", handle)
            message = client.mail.message(previous.folder, previous.id)
            if message is None:
                raise ToolFailure("content_unavailable")
            body = client.mail.body(message)
            remaining, complete = maximum, True
            parts = []
            for index, part in enumerate(body.parts):
                content, whole = clipped_text(part.content, remaining)
                parts.append({"content": content})
                remaining -= len(content.encode("utf-8"))
                complete = complete and whole
                if not whole:
                    break
                if remaining <= 0:
                    complete = complete and index == len(body.parts) - 1
                    break
            return bounded_result(
                [
                    {
                        "subject": text(message.subject),
                        "parts": parts,
                        "content_type": text(body.content_type),
                        "untrusted": True,
                    }
                ],
                1,
                complete=complete,
            )

        return await self._run("mail", maximum, 32768, read)

    async def file(
        self,
        service: str,
        handle: str,
        offset: int,
        maximum: int,
        version: str = "original",
        transfer_token: str = "",
    ) -> ReadResult:
        """Read range-checked chunks without local paths or caller URLs."""
        if (
            service not in {"drive", "photos"}
            or offset < 0
            or offset > 2**63 - 1
            or len(version) > 64
            or not isinstance(transfer_token, str)
            or len(transfer_token) > 64
        ):
            return ReadResult(error="invalid_argument")

        def read(client: Any) -> ReadResult:
            previous: dict[BoundedAdapter, float | None] = {}
            try:
                return perform(client, previous)
            finally:
                for adapter, deadline in previous.items():
                    adapter.deadline = deadline

        def perform(
            client: Any, previous: dict[BoundedAdapter, float | None]
        ) -> ReadResult:
            resource = self.additional.resolve(
                "drive-file" if service == "drive" else "photo-asset", handle
            )
            self._guard_drive_resource(resource, previous)
            if (
                service == "drive"
                and isinstance(resource, DriveNode)
                and resource._is_empty_file()  # pylint: disable=protected-access
            ):
                result = self._empty_download(resource, offset)
                token, state = self._transfer_state(
                    f"{service}:{handle}:{version}", resource, offset, transfer_token
                )
                state.total_size = 0
                result.records[0]["transfer_token"] = token
                return result
            binding = f"{service}:{handle}:{version}"
            token, state = self._transfer_state(
                binding, resource, offset, transfer_token
            )
            range_request = self._download_range(state, offset, maximum)
            filename, response, expected_size, drive_version = self._open_download(
                client,
                service,
                resource,
                version,
                range_request,
                previous,
                expected_version=state.drive_version,
            )
            result = download_chunk(
                state,
                response,
                offset,
                range_request[0],
                filename,
                expected_size=expected_size,
                drive_version=drive_version,
            )
            result.records[0]["transfer_token"] = token
            return result

        return await self._run(service, maximum, 131072, read)

    @staticmethod
    def _empty_download(resource: Any, offset: int) -> ReadResult:
        """Return explicit empty bytes only at the beginning of a zero-size file."""
        if offset:
            raise ToolFailure("invalid_download_range")
        return bounded_result(
            [
                {
                    "filename": text(resource.name),
                    "offset": 0,
                    "data_base64": "",
                    "next_offset": None,
                    "total_size": 0,
                }
            ],
            1,
        )

    @staticmethod
    def _download_range(
        state: DownloadState, offset: int, maximum: int
    ) -> tuple[int, dict[str, str]]:
        """Bound a continuation to the pinned representation and version evidence."""
        if offset and state.etag is None and state.drive_version is None:
            raise ToolFailure("download_requires_strong_etag")
        # Some content servers ignore a range extending past EOF. Once the
        # representation length is pinned, never request more than remains.
        end = offset + maximum - 1
        if state.total_size is not None:
            end = min(end, state.total_size - 1)
        if end < offset:
            raise ToolFailure("invalid_download_range")
        headers = {"Range": f"bytes={offset}-{end}"}
        if state.etag:
            headers["If-Match"] = state.etag
        return end - offset + 1, headers

    def _transfer_state(
        self, binding: str, resource: Any, offset: int, token: str
    ) -> tuple[str, DownloadState]:
        """Pin each independent transfer, not a shared handle, to its own version."""
        if offset == 0:
            if token:
                raise ToolFailure("invalid_download_transfer")
            token = self._new_transfer_token()
            state = self._download_state(token, resource)
            state.binding = binding
            return token, state
        if not token:
            raise ToolFailure("download_transfer_required")
        existing = self._downloads.get(token)
        if existing is None or existing.binding != binding:
            raise ToolFailure("invalid_download_transfer")
        return token, existing

    def _new_transfer_token(self) -> str:
        """Retry only random-token collisions, never remote transfer operations."""
        for _attempt in range(4):
            token = token_urlsafe(32)
            if token not in self._downloads:
                return token
        raise ToolFailure("download_token_unavailable")

    def _download_state(self, key: str, resource: Any) -> DownloadState:
        """Retain the bounded original resource/version-specific download registry."""
        if key not in self._downloads:
            if len(self._downloads) >= 1000:
                now = time.monotonic()
                inactive = next(
                    (
                        key
                        for key, state in self._downloads.items()
                        if not state.active or now - state.touched > 600
                    ),
                    None,
                )
                if inactive is None:
                    raise ToolFailure("download_registry_full")
                del self._downloads[inactive]
            self._downloads[key] = DownloadState(resource)
        return self._downloads[key]

    async def release_transfer(
        self, service: str, handle: str, token: str, version: str = "original"
    ) -> ReadResult:
        """Retire the selected local transfer without touching other entity pins."""
        if (
            service not in {"drive", "photos"}
            or not isinstance(token, str)
            or not token
            or len(token) > 64
        ):
            return ReadResult(error="invalid_argument")

        def release(_client: Any) -> ReadResult:
            state = self._downloads.get(token)
            if state is None or state.binding != f"{service}:{handle}:{version}":
                raise ToolFailure("invalid_download_transfer")
            del self._downloads[token]
            return bounded_result([{"released": True}], 1)

        owner = self.additional.reads.owner
        if service not in owner.config.content_services:
            return ReadResult(error="content_disabled")
        try:
            if isinstance(owner, SessionOwner):
                return await owner.run_local(lambda: release(None))
            return await owner.run(release)
        except ToolFailure as error:
            return ReadResult(error=str(error))

    def _guard_drive_resource(
        self, resource: Any, previous: dict[BoundedAdapter, float | None]
    ) -> None:
        """Apply real-library transport policy before any Drive content refresh."""
        if isinstance(resource, DriveNode) and isinstance(
            resource.connection, DriveService
        ):
            for root in (
                resource.connection.service_root,
                resource.connection.document_root,
            ):
                parsed = urlsplit(root)
                if (
                    parsed.scheme != "https"
                    or parsed.username is not None
                    or parsed.password is not None
                ):
                    raise ToolFailure("invalid_resource_url")
            self._guard_download_session(resource.connection.session, previous)

    def _guard_download_session(
        self, session: Any, previous: dict[BoundedAdapter, float | None] | None = None
    ) -> None:
        """Require body-bounded HTTPS adapters before any injected SDK download."""
        if (
            not isinstance(session, Session)
            or getattr(session.get_adapter, "__func__", None) is not Session.get_adapter
        ):
            raise ToolFailure("unsupported_download_transport")
        try:
            validate_metadata_session(session)
        except Exception:
            raise ToolFailure("unsupported_download_transport") from None
        adapters = [
            adapter
            for prefix, adapter in session.adapters.items()
            if prefix.lower().startswith("https")
        ]
        if not adapters or any(
            type(adapter) not in {BoundedAdapter} for adapter in adapters
        ):
            raise ToolFailure("unsupported_download_transport")
        for adapter in adapters:
            assert isinstance(adapter, BoundedAdapter)
            owner = self.additional.reads.owner
            if isinstance(owner, SessionOwner):
                owner.bind_adapter(adapter)
            else:
                self._bind_injected_read_adapter(adapter, previous)

    def _bind_injected_read_adapter(
        self,
        adapter: BoundedAdapter,
        previous: dict[BoundedAdapter, float | None] | None,
    ) -> None:
        """Keep one budget admission and original deadline for injected-owner reads."""
        if previous is not None and adapter not in previous:
            previous[adapter] = adapter.deadline
            adapter.requests_left = 32
        deadline = time.monotonic() + self.additional.reads.owner.config.timeout
        adapter.deadline = (
            min(adapter.deadline, deadline)
            if adapter.deadline is not None
            else deadline
        )

    def _open_download(
        self,
        client: Any,
        service: str,
        resource: Any,
        version: str,
        range_request: tuple[int, dict[str, str]],
        previous: dict[BoundedAdapter, float | None],
        *,
        expected_version: DriveDownloadVersion | None,
    ) -> tuple[str, Any, int | None, DriveDownloadVersion | None]:
        """Use only discovered resources with the existing no-redirect range policy."""
        maximum, headers = range_request
        drive_version: DriveDownloadVersion | None = None
        limits: dict[BoundedAdapter, int] = {}

        def observe_version(candidate: DriveDownloadVersion | None) -> None:
            nonlocal drive_version
            if expected_version is not None and candidate != expected_version:
                raise ToolFailure("stale_download")
            drive_version = candidate

        def limit(session: Any, value: str | None) -> str:
            url = resource_url(value)
            if isinstance(session, Session):
                self._guard_download_session(session, previous)
                adapter = session.get_adapter(url)
                assert isinstance(adapter, BoundedAdapter)
                limits.setdefault(adapter, adapter.response_limit)
                adapter.response_limit = min(adapter.response_limit, maximum)
            return url

        try:
            filename, response, expected_size = self._open_limited_download(
                client,
                service,
                resource,
                version,
                headers,
                limit,
                on_drive_version=observe_version,
            )
            return filename, response, expected_size, drive_version
        finally:
            for adapter, prior_limit in limits.items():
                adapter.response_limit = prior_limit

    @staticmethod
    def _open_limited_download(
        client: Any,
        service: str,
        resource: Any,
        version: str,
        headers: dict[str, str],
        limit: Callable[[Any, str | None], str],
        *,
        on_drive_version: Callable[[DriveDownloadVersion | None], None],
    ) -> tuple[str, Any, int | None]:
        """Apply the transport cap only to content, never token-discovery metadata."""
        if service == "drive":
            return ContentReads._open_drive_download(
                resource, headers, limit, on_drive_version
            )
        filename = text(resource.filename)
        if type(resource) in {PhotoAsset}:
            value = PhotoAsset.download_url(resource, version)
        else:
            urls = getattr(resource, "download_urls", None)
            if not isinstance(urls, dict):
                raise ToolFailure("unsupported_photo_url_producer")
            value = urls.get(version)
        url = limit(client.session, value)
        response = client.session.get(
            url, stream=True, headers=headers, allow_redirects=False
        )
        return filename, response, None

    @staticmethod
    def _open_drive_download(
        resource: Any,
        headers: dict[str, str],
        limit: Callable[[Any, str | None], str],
        on_drive_version: Callable[[DriveDownloadVersion | None], None],
    ) -> tuple[str, Any, int | None]:
        """Verify discovered Drive version evidence before requesting content."""
        filename = text(resource.name)
        session = (
            resource.connection.session if isinstance(resource, DriveNode) else None
        )
        package = False

        def mark_package() -> None:
            nonlocal package
            package = True

        options: dict[str, Any] = (
            {"on_package_download": mark_package}
            if isinstance(resource, DriveNode)
            else {}
        )
        if _private_drive_version_supported(resource):
            options["on_download_version"] = on_drive_version
        else:
            on_drive_version(None)
        response = resource.open(
            stream=True,
            headers=headers,
            allow_redirects=False,
            download_url_validator=lambda value: limit(session, value),
            **options,
        )
        expected_size = (
            _known_drive_size(resource)
            if isinstance(resource, DriveNode) and not package
            else None
        )
        return filename, response, expected_size
