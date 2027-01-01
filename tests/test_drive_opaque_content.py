"""Drive file bodies remain opaque while service responses retain error handling."""

from collections.abc import Iterator
import io
import json
from typing import Any
from unittest.mock import Mock, patch

import pytest
from requests import Response, Session
from requests.exceptions import Timeout

from pyicloud import PyiCloudService
from pyicloud.exceptions import (
    PyiCloud2FARequiredException,
    PyiCloudAccountLockedException,
    PyiCloudAPIResponseException,
    PyiCloudAuthRequiredException,
    PyiCloudConnectionException,
    PyiCloudEndpointGoneException,
)
from pyicloud.mcp.content import DownloadState, download_chunk
from pyicloud.mcp.context import BoundedAdapter, ToolFailure
from pyicloud.mcp.one_shot import validate_metadata_session
from pyicloud.services.drive import DriveNode, DriveService
from pyicloud.session import PyiCloudSession

CONTENT_URL = "https://icloud-content.com/fixture"
TOKEN_URL = "https://docs.icloud.com"
TOKEN = {"data_token": {"url": CONTENT_URL}}


@pytest.fixture(name="session")
def fixture_session(
    pyicloud_service_working: PyiCloudService,
) -> Iterator[PyiCloudSession]:
    """Exercise the real request pipeline without touching persisted session files."""
    with patch.object(PyiCloudSession, "_load_session_data"):
        session = PyiCloudSession(pyicloud_service_working, "client", "")
    session.trust_env = False
    with patch.object(session, "_save_session_data"):
        yield session
    session.close()


def _drive(session: Any) -> DriveService:
    return DriveService(
        "https://drive.icloud.com", TOKEN_URL, session, {"dsid": "test"}
    )


def _response(
    payload: bytes,
    *,
    status: int = 200,
    mime: str = "application/json",
    buffered: bool = False,
) -> Response:
    response = Response()
    response.status_code = status
    response.reason = "Synthetic response"
    response.url = CONTENT_URL
    response.headers["Content-Type"] = mime
    response.raw = io.BytesIO(payload)
    if buffered:
        _ = response.content
    return response


def _token(payload: Any) -> Response:
    return _response(json.dumps(payload).encode())


@pytest.mark.parametrize(
    ("payload", "mime"),
    [
        (b'{"error":"ordinary file data","errorCode":410}', "application/json"),
        (b'{"reason":"ordinary file data"}', "application/json"),
        (b'{"errorReason":"ordinary file data"}', "text/json"),
        (b'{"errorMessage":"ordinary file data"}', "application/json; charset=utf-8"),
        (b'{"value":1}', "application/json"),
        (b'[{"error":"array item"}]', "application/json"),
        (b"not-json", "application/json"),
        (b"<root/>", "application/xml"),
        (b"plain text", "text/plain"),
        (bytes(range(256)) * 100, "application/octet-stream"),
    ],
)
@pytest.mark.parametrize("raw_reader", [True, False])
def test_successful_file_body_is_not_consumed_or_interpreted(
    session: PyiCloudSession, payload: bytes, mime: str, raw_reader: bool
) -> None:
    """Both the raw reader and iterator see all bytes, even JSON-labelled data."""
    token = _token(TOKEN)
    response = _response(payload, mime=mime)
    with (
        patch("requests.Session.request", side_effect=[token, response]) as transport,
        _drive(session).get_file("file", stream=True, timeout=(3, 10)) as actual,
    ):
        assert actual is response
        assert not vars(actual)["_content_consumed"]
        assert actual.raw.tell() == 0
        body = actual.raw.read() if raw_reader else b"".join(actual.iter_content(8192))
        assert body == payload
    assert vars(token)["_content_consumed"]
    assert transport.call_count == 2
    metadata, content = [call.kwargs for call in transport.call_args_list]
    assert metadata["stream"] is None
    assert metadata["timeout"] == (3, 10)
    assert content["stream"] is True
    assert content["timeout"] == (3, 10)
    assert "opaque_content" not in metadata
    assert "opaque_content" not in content


@pytest.mark.parametrize("status", [200, 206])
@pytest.mark.parametrize("token_name", ["data_token", "package_token"])
def test_range_and_buffered_download_keep_original_file_data(
    session: PyiCloudSession, status: int, token_name: str
) -> None:
    """The opaque-content behavior also applies to 206 and non-streamed responses."""
    payload = b'{"error":"file data"}'
    response = _response(payload, status=status, buffered=True)
    metadata = _token({token_name: {"url": CONTENT_URL}})
    headers = {"Range": "bytes=0-18", "If-Match": '"version"'}
    with patch(
        "requests.Session.request", side_effect=[metadata, response]
    ) as transport:
        actual = _drive(session).get_file(
            "file", stream=False, headers=headers, allow_redirects=False, timeout=5
        )
    assert actual.content == payload
    first, second = [call.kwargs for call in transport.call_args_list]
    assert first["headers"] is None
    assert first["stream"] is None
    assert second["headers"] == headers
    assert second["stream"] is False
    assert first["allow_redirects"] is second["allow_redirects"] is False
    assert first["timeout"] == second["timeout"] == 5


@pytest.mark.parametrize("timeout", [3, (3, 10), None])
@pytest.mark.parametrize("scope", ["legacy", "parent", "shared"])
@pytest.mark.parametrize("size", [0, 4])
def test_empty_file_refresh_inherits_download_timeout(
    session: PyiCloudSession,
    timeout: float | tuple[float, float] | None,
    scope: str,
    size: int,
) -> None:
    """Every request honors the timeout without sending content options to metadata."""
    data: dict[str, Any] = {
        "drivewsid": "F",
        "docwsid": "D",
        "zone": "com.apple.CloudDocs",
        "type": "FILE",
        "size": 0,
    }
    if scope != "legacy":
        data["parentId"] = "P"
    if scope == "shared":
        data.update(
            drivewsid="FILE_IN_SHARED_FOLDER::Z::D",
            shareID={"owner": "OWNER"},
            owner={"ownerRecordName": "OWNER"},
        )
    fresh = {**data, "size": size}
    metadata = {"drivewsid": "P", "items": [fresh]} if scope != "legacy" else fresh
    responses = [_token([metadata])]
    if size:
        responses.extend([_token(TOKEN), _response(b"data", mime="text/plain")])
    node = DriveNode(_drive(session), data)
    headers = {"Range": "bytes=0-3", "If-Match": '"version"'}
    with (
        patch("requests.Session.request", side_effect=responses) as transport,
        node.open(
            stream=True, headers=headers, allow_redirects=False, timeout=timeout
        ) as actual,
    ):
        assert node.size == size
        assert actual.raw.read() == (b"data" if size else b"")
    assert transport.call_count == len(responses)
    refresh = transport.call_args_list[0].kwargs
    assert refresh["url"].endswith("/retrieveItemDetailsInFolders")
    assert refresh["method"] == "POST"
    assert refresh["timeout"] == timeout
    assert refresh["stream"] is None
    assert refresh["headers"] is None
    assert refresh["allow_redirects"] is False
    request_item = {"drivewsid": metadata["drivewsid"], "partialData": False}
    if scope == "shared":
        request_item["shareID"] = data["shareID"]
    assert refresh["json"] == [request_item]
    if size:
        discovery, content = [call.kwargs for call in transport.call_args_list[1:]]
        assert discovery["timeout"] == content["timeout"] == timeout
        assert discovery["headers"] is None
        assert discovery["stream"] is None
        if scope == "shared":
            assert discovery["url"].endswith("/download/by_id/OWNER")
        assert content["headers"] == headers
        assert content["stream"] is True


@pytest.mark.parametrize("parent_id", [None, "P"])
def test_empty_file_refresh_timeout_stops_download(
    session: PyiCloudSession, parent_id: str | None
) -> None:
    """A timeout must not be interpreted as a verified empty file or retried."""
    data = {"drivewsid": "F", "type": "FILE", "size": 0, "parentId": parent_id}
    node = DriveNode(_drive(session), data)
    with (
        patch("requests.Session.request", side_effect=Timeout("offline")) as transport,
        pytest.raises(PyiCloudConnectionException),
    ):
        node.open(stream=True, timeout=(3, 10))
    transport.assert_called_once()
    assert transport.call_args.kwargs["timeout"] == (3, 10)
    assert node.data == data


def test_token_discovery_retains_json_control_plane_error_handling(
    session: PyiCloudSession,
) -> None:
    """An API error in discovery is not mistaken for user file contents."""
    token = _token({"errorReason": "token unavailable", "errorCode": "ACCESS_DENIED"})
    with patch("requests.Session.request", return_value=token) as transport:
        drive = _drive(session)
        with pytest.raises(
            PyiCloudAPIResponseException, match="token unavailable"
        ) as exc:
            drive.get_file("file", stream=True)
    assert exc.value.code == "ACCESS_DENIED"
    transport.assert_called_once()


@pytest.mark.parametrize(
    ("status", "mime", "payload", "expected"),
    [
        (410, "application/json", b'{"error":"Gone"}', PyiCloudEndpointGoneException),
        (410, "text/plain", b"Gone", PyiCloudEndpointGoneException),
        (404, "application/json", b'{"error":"Missing"}', PyiCloudAPIResponseException),
        (404, "text/plain", b"Missing", PyiCloudAPIResponseException),
        (421, "application/json", b'{"error":"Expired"}', PyiCloudAPIResponseException),
        (450, "application/json", b"{}", PyiCloudAuthRequiredException),
        (409, "application/json", b'{"authType":"hsa2"}', PyiCloud2FARequiredException),
        (
            403,
            "application/json",
            b'{"serviceErrors":[{"code":-20209}]}',
            PyiCloudAccountLockedException,
        ),
        (
            403,
            "text/plain",
            b'{"serviceErrors":[{"code":-20209}]}',
            PyiCloudAccountLockedException,
        ),
        (500, "text/plain", b"Server error", PyiCloudAPIResponseException),
    ],
)
def test_opaque_download_does_not_bypass_http_or_auth_errors(
    session: PyiCloudSession,
    status: int,
    mime: str,
    payload: bytes,
    expected: type[Exception],
) -> None:
    """Opaque means no JSON decoding on success, never bypass HTTP error handling."""
    response = _response(payload, mime=mime, status=status)
    with patch(
        "requests.Session.request", side_effect=[_token(TOKEN), response]
    ) as transport:
        drive = _drive(session)
        with pytest.raises(expected):
            drive.get_file("file", stream=True)
    assert transport.call_count == 2


def test_opaque_mode_is_request_local(session: PyiCloudSession) -> None:
    """A subsequent service response on the same session is still interpreted."""
    payload = b'{"error":"ordinary file data"}'
    response = _response(payload)
    control = _token({"error": "actual service error"})
    with patch(
        "requests.Session.request", side_effect=[_token(TOKEN), response, control]
    ):
        with _drive(session).get_file("file", stream=True) as actual:
            assert actual.raw.read() == payload
        with pytest.raises(PyiCloudAPIResponseException, match="actual service error"):
            session.get("https://docs.icloud.com/control")


@pytest.mark.parametrize(
    ("payload", "mime"),
    [
        (b"redirect", "text/plain"),
        (b'{"reason":"temporary redirect"}', "application/json"),
    ],
)
def test_no_redirect_content_response_is_not_changed(
    session: PyiCloudSession, payload: bytes, mime: str
) -> None:
    """A low-level SDK caller or MCP still controls the final redirect policy."""
    response = _response(payload, status=302, mime=mime)
    with patch(
        "requests.Session.request", side_effect=[_token(TOKEN), response]
    ) as transport:
        actual = _drive(session).get_file("file", stream=True, allow_redirects=False)
    assert actual is response
    assert actual.status_code == 302
    assert actual.raw.read() == payload
    assert all(
        call.kwargs["allow_redirects"] is False for call in transport.call_args_list
    )


def test_request_failure_remains_normalized(session: PyiCloudSession) -> None:
    """Opaque downloads still classify connection failures normally."""
    with patch(
        "requests.Session.request", side_effect=[_token(TOKEN), Timeout("offline")]
    ):
        drive = _drive(session)
        with pytest.raises(PyiCloudConnectionException):
            drive.get_file("file", stream=True)


@pytest.mark.parametrize(
    "payload",
    [
        [],
        "bad",
        None,
        {"data_token": "bad"},
        {"data_token": []},
        {"data_token": {"url": False}},
        {"data_token": {"url": 123}},
        {"data_token": {"url": "not-a-url"}},
        {"data_token": {"url": "https://[invalid"}},
        {"data_token": {"url": "https:///missing-host"}},
        {"data_token": {"url": " https://icloud-content.com/fixture"}},
        {"data_token": {"url": "https://icloud-content.com/fi\nxture"}},
        {"data_token": {"url": "https://icloud-content.com:abc/fixture"}},
        {"package_token": {"url": "file:///tmp/fixture"}},
    ],
)
def test_malformed_token_never_dispatches_a_content_request(
    session: PyiCloudSession, payload: Any
) -> None:
    """A malformed token response cannot cause an arbitrary follow-up request."""
    with patch("requests.Session.request", return_value=_token(payload)) as transport:
        drive = _drive(session)
        with pytest.raises(
            PyiCloudAPIResponseException, match="Invalid Drive download token metadata"
        ):
            drive.get_file("file", stream=True)
    transport.assert_called_once()


def test_invalid_token_json_does_not_dispatch_content(session: PyiCloudSession) -> None:
    """Normalize invalid token JSON without leaking the body into an error."""
    with patch(
        "requests.Session.request", return_value=_response(b"bad token body")
    ) as transport:
        drive = _drive(session)
        with pytest.raises(
            PyiCloudAPIResponseException, match="Invalid Drive download token metadata"
        ):
            drive.get_file("file", stream=True)
    transport.assert_called_once()


@pytest.mark.parametrize("data_token", [None, {}, {"url": None}, {"url": ""}])
def test_package_selected_when_data_representation_unavailable(
    session: PyiCloudSession, data_token: Any
) -> None:
    """The existing package fallback and download URL validator remain intact."""
    metadata = _token({
        "data_token": data_token,
        "package_token": {"url": CONTENT_URL},
    })
    response = _response(b"package bytes")
    validator = Mock(side_effect=lambda url: url)
    with patch("requests.Session.request", side_effect=[metadata, response]):
        assert (
            _drive(session).get_file("file", download_url_validator=validator)
            is response
        )
    validator.assert_called_once_with(CONTENT_URL)


def test_data_token_takes_precedence_over_unused_package(
    session: PyiCloudSession,
) -> None:
    """An available data token still wins even if unused package metadata is invalid."""
    metadata = _token({**TOKEN, "package_token": "not needed"})
    response = _response(b"data")
    with patch("requests.Session.request", side_effect=[metadata, response]):
        assert _drive(session).get_file("file") is response


def test_plain_requests_session_does_not_receive_unsupported_option() -> None:
    """A plain Requests session is already opaque and remains supported for MCP."""
    with (
        Session() as session,
        patch.object(
            session, "request", side_effect=[_token(TOKEN), _response(b"data")]
        ) as transport,
    ):
        assert _drive(session).get_file("file", stream=True).raw.read() == b"data"
    assert "opaque_content" not in transport.call_args.kwargs


def test_opaque_download_preserves_mcp_bounded_adapter_and_validator(
    session: PyiCloudSession,
) -> None:
    """MCP's known request methods, validator and response cap remain in force."""
    adapter = BoundedAdapter(2)
    session.mount("https://", adapter)
    validate_metadata_session(session)
    payload = b'{"error":"ordinary file data"}'
    metadata = _response(json.dumps(TOKEN).encode(), buffered=True)
    response = _response(payload, buffered=True)
    original_limit = adapter.response_limit

    def limit(url: str) -> str:
        assert url == CONTENT_URL
        adapter.response_limit = len(payload)
        return url

    with patch(
        "requests.adapters.HTTPAdapter.send", side_effect=[metadata, response]
    ) as send:
        actual = _drive(session).get_file(
            "file", stream=True, allow_redirects=False, download_url_validator=limit
        )
        result = download_chunk(
            DownloadState(object()), actual, 0, len(payload), "file.json"
        )
    assert result.error is None
    assert result.complete
    assert json.loads(actual.content) == {"error": "ordinary file data"}
    assert send.call_count == 2
    assert adapter.requests_left == 30
    adapter.response_limit = original_limit

    metadata = _response(json.dumps(TOKEN).encode(), buffered=True)
    response = _response(payload + b"x", buffered=True)
    with patch("requests.adapters.HTTPAdapter.send", side_effect=[metadata, response]):
        drive = _drive(session)
        with pytest.raises(ToolFailure, match="response_too_large"):
            drive.get_file(
                "file", stream=True, allow_redirects=False, download_url_validator=limit
            )
