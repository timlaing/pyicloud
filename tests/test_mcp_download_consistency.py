"""Offline regression tests for MCP binary representation consistency."""

# pylint: disable=protected-access

import base64
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from pyicloud.mcp.content import DownloadState, download_chunk
from pyicloud.mcp.context import ToolFailure
from pyicloud.services.drive import DriveNode, DriveService
from tests.test_mcp_content import content_for, response


def partial(first: int, data: bytes, total: int, etag: str = '"v1"') -> MagicMock:
    """Build a bounded HTTP range response without network access."""
    return response(
        206,
        data,
        **{
            "Content-Range": f"bytes {first}-{first + len(data) - 1}/{total}",
            "Content-Length": str(len(data)),
            "ETag": etag,
        },
    )


@pytest.mark.parametrize("changed_total", [8, 16])
def test_same_etag_cannot_change_total(changed_total: int) -> None:
    """Contradictory HTTP totals cannot advance or complete the transfer."""
    state = DownloadState(None)
    initial = download_chunk(state, partial(0, b"abcd", 12), 0, 4, "file")
    assert initial.records[0]["total_size"] == 12
    before = state.touched
    changed = partial(4, b"more", changed_total)
    with pytest.raises(ToolFailure, match="stale_download"):
        download_chunk(state, changed, 4, 4, "file")
    changed.close.assert_called_once()
    assert state.total_size == 12
    assert state.active
    assert state.touched == before
    retry = download_chunk(state, partial(4, b"more", 12), 4, 4, "file")
    assert not retry.complete
    assert retry.records[0]["next_offset"] == 8
    final = download_chunk(state, partial(8, b"last", 12), 8, 8, "file")
    assert final.complete
    assert final.records[0]["total_size"] == 12
    assert final.records[0]["next_offset"] is None


@pytest.mark.parametrize(
    "header,data",
    [
        ("bytes 0-3/*", b"abcd"),
        ("bytes 0-3/3", b"abcd"),
        ("bytes 0-2/12", b"abcd"),
        ("bytes 0-3/12", b""),
        ("bytes 0-3/١٢", b"abcd"),
        ("bytes 0-3/9223372036854775809", b"abcd"),
        ("bytes 0-3/" + "9" * 100, b"abcd"),
        ("bytes 0-3/12, bytes 0-3/12", b"abcd"),
        (12, b"abcd"),
    ],
)
def test_invalid_range_never_pins_state(header: Any, data: bytes) -> None:
    """Malformed ranges, unknown totals and incompatible geometry fail closed."""
    state = DownloadState(None)
    reply = response(206, data, **{"Content-Range": header, "ETag": '"v1"'})
    before = state.touched
    with pytest.raises(ToolFailure, match="invalid_download_range"):
        download_chunk(state, reply, 0, 4, "file")
    reply.close.assert_called_once()
    assert state.total_size is None
    assert state.etag is None
    assert not state.active
    assert state.touched == before


@pytest.mark.parametrize("status", [200, 206])
@pytest.mark.parametrize("length", ["3", "5", "-1", "4, 4", "４", "x", 4])
def test_content_length_must_agree_with_body(status: int, length: Any) -> None:
    """Complete and ranged responses must not contradict their HTTP byte count."""
    state = DownloadState(None)
    headers = {"Content-Length": length, "ETag": '"v1"'}
    if status == 206:
        headers["Content-Range"] = "bytes 0-3/8"
    reply = response(status, b"abcd", **headers)
    with pytest.raises(ToolFailure, match="invalid_download_size"):
        download_chunk(state, reply, 0, 4, "file")
    assert state.total_size is None
    reply.close.assert_called_once()


def test_full_response_cannot_carry_partial_range() -> None:
    """HTTP 200 must not present contradictory range framing."""
    state = DownloadState(None)
    reply = response(200, b"abcd", **{"Content-Range": "bytes 0-3/8"})
    with pytest.raises(ToolFailure, match="invalid_download_range"):
        download_chunk(state, reply, 0, 4, "file")
    assert state.total_size is None
    reply.close.assert_called_once()


@pytest.mark.parametrize("status", [200, 206])
@pytest.mark.parametrize("size", [8, "8"])
@pytest.mark.asyncio
async def test_real_drive_node_checks_known_metadata_size(
    status: int, size: int | str
) -> None:
    """Both full bodies and partial totals must match ordinary Drive metadata."""
    client = MagicMock()
    tools = content_for(client)
    node = DriveNode(
        client.drive, {"name": "file", "docwsid": "D", "zone": "Z", "size": size}
    )
    reply = (
        response(200, b"abcd", **{"Content-Length": "4"})
        if status == 200
        else partial(0, b"abcd", 6)
    )
    client.drive.get_file.return_value = reply
    handle = tools.additional.remember("drive-file", node)
    result = await tools.file("drive", handle, 0, 4)
    assert result.error == "invalid_download_size"
    assert not result.records
    reply.close.assert_called_once()
    assert all(state.total_size is None for state in tools._downloads.values())


@pytest.mark.parametrize(
    "metadata_size", [None, True, -1, 4.0, "bogus", "٤", 2**63 + 1]
)
@pytest.mark.asyncio
async def test_unknown_drive_metadata_is_not_coerced(metadata_size: Any) -> None:
    """HTTP evidence still defines the representation when no reliable size exists."""
    client = MagicMock()
    tools = content_for(client)
    node = DriveNode(
        client.drive,
        {"name": "file", "docwsid": "D", "zone": "Z", "size": metadata_size},
    )
    client.drive.get_file.return_value = response(200, b"abcd")
    handle = tools.additional.remember("drive-file", node)
    result = await tools.file("drive", handle, 0, 4)
    assert result.complete
    assert result.error is None
    assert result.records[0]["total_size"] == 4


@pytest.mark.parametrize("token_kind", ["data_token", "package_token"])
@pytest.mark.asyncio
async def test_package_serialized_size_is_independent_of_node_size(
    token_kind: str,
) -> None:
    """The actual SDK token selection distinguishes package bytes from file bytes."""
    client = MagicMock()
    drive = DriveService(
        "https://drive.icloud.com", "https://docs.icloud.com", client.session, {}
    )
    node = DriveNode(drive, {"name": "file", "docwsid": "D", "zone": "Z", "size": 8})
    tools = content_for(client)
    # This fixture is a fake transport; no Requests session or external URL access.
    tools._guard_drive_resource = MagicMock()  # type: ignore[method-assign]
    discovery = response()
    discovery.json.return_value = {
        token_kind: {"url": "https://cvws.icloud-content.com/synthetic"}
    }
    reply = response(200, b"abcd", **{"Content-Length": "4"})
    client.session.get.side_effect = [discovery, reply]
    handle = tools.additional.remember("drive-file", node)
    result = await tools.file("drive", handle, 0, 4)
    if token_kind == "data_token":
        assert result.error == "invalid_download_size"
    else:
        assert result.complete
        assert result.error is None
        assert result.records[0]["total_size"] == 4
    reply.close.assert_called_once()
    assert client.session.get.call_count == 2
    assert "on_package_download" not in client.session.get.call_args.kwargs


@pytest.mark.parametrize("service", ["drive", "photos"])
@pytest.mark.asyncio
async def test_random_access_reports_eof_not_assembly(service: str) -> None:
    """Allow random access, retries, token release and short final ranges."""
    client = MagicMock()
    replies = [
        partial(0, b"abcd", 11),
        partial(4, b"more", 8),
        partial(8, b"ijk", 11),
        partial(4, b"more", 11),
        partial(4, b"more", 11),
    ]
    open_mock = MagicMock(side_effect=replies)
    if service == "drive":
        resource = SimpleNamespace(name="fixture", open=open_mock)
        kind = "drive-file"
    else:
        resource = SimpleNamespace(
            filename="fixture",
            download_urls={"original": "https://cvws.icloud-content.com/synthetic"},
        )
        client.session = SimpleNamespace(get=open_mock)
        kind = "photo-asset"
    tools = content_for(client)
    handle = tools.additional.remember(kind, resource)
    initial = await tools.file(service, handle, 0, 4)
    token = initial.records[0]["transfer_token"]
    assert not initial.complete
    changed = await tools.file(service, handle, 4, 4, transfer_token=token)
    assert changed.error == "stale_download"
    assert not changed.records
    assert not changed.complete
    for offset in (11, 12):
        beyond = await tools.file(service, handle, offset, 4, transfer_token=token)
        assert beyond.error == "invalid_download_range"
        assert not beyond.records
    assert open_mock.call_count == 2
    final = await tools.file(service, handle, 8, 4, transfer_token=token)
    assert open_mock.call_args.kwargs["headers"]["Range"] == "bytes=8-10"
    assert final.complete
    assert final.records[0]["total_size"] == 11
    assert final.records[0]["next_offset"] is None
    assert base64.b64decode(final.records[0]["data_base64"]) == b"ijk"
    for _attempt in range(2):
        middle = await tools.file(service, handle, 4, 4, transfer_token=token)
        assert not middle.complete
        assert middle.records[0]["next_offset"] == 8
        assert middle.records[0]["total_size"] == 11
        assert open_mock.call_args.kwargs["headers"]["If-Match"] == '"v1"'
    assert (await tools.release_transfer(service, handle, token)).error is None
    assert (
        await tools.file(service, handle, 4, 4, transfer_token=token)
    ).error == "invalid_download_transfer"
    assert open_mock.call_count == 5
    for reply in replies:
        reply.close.assert_called_once()


def test_nonzero_offset_rejects_ignored_range() -> None:
    """A full HTTP 200 response cannot be mistaken for a requested tail."""
    state = DownloadState(None)
    download_chunk(state, partial(0, b"data", 8), 0, 4, "file")
    reply = response(200, b"data" + b"more", **{"Content-Length": "8", "ETag": '"v1"'})
    before = state.touched
    with pytest.raises(ToolFailure, match="download_rejected"):
        download_chunk(state, reply, 4, 8, "file")
    reply.close.assert_called_once()
    assert state.active
    assert state.total_size == 8
    assert state.touched == before


@pytest.mark.parametrize("etag", ['"v1"', 'W/"v1"', None])
@pytest.mark.asyncio
async def test_complete_response_only_permits_random_access_with_strong_etag(
    etag: str | None,
) -> None:
    """Retain a strong ETag from a complete response; require it for later ranges."""
    client = MagicMock()
    headers: dict[str, Any] = {"Content-Length": "8"}
    if etag is not None:
        headers["ETag"] = etag
    replies = [response(200, b"data" + b"last", **headers), partial(4, b"last", 8)]
    open_mock = MagicMock(side_effect=replies)
    resource = SimpleNamespace(name="file", open=open_mock)
    tools = content_for(client)
    handle = tools.additional.remember("drive-file", resource)
    first = await tools.file("drive", handle, 0, 8)
    assert first.complete
    assert first.error is None
    assert first.records[0]["total_size"] == 8
    token = first.records[0]["transfer_token"]
    second = await tools.file("drive", handle, 4, 4, transfer_token=token)
    if etag == '"v1"':
        assert second.complete
        assert second.error is None
        assert second.records[0]["total_size"] == 8
        assert base64.b64decode(second.records[0]["data_base64"]) == b"last"
        assert open_mock.call_args.kwargs["headers"]["If-Match"] == '"v1"'
        assert open_mock.call_args.kwargs["headers"]["Range"] == "bytes=4-7"
        replies[1].close.assert_called_once()
    else:
        assert second.error == "download_requires_strong_etag"
        assert not second.records
        assert open_mock.call_count == 1
    replies[0].close.assert_called_once()
