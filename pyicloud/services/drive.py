"""Drive service."""

from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
import io
import logging
import mimetypes
import os
from re import Match, search
import time
from typing import IO, Any, cast
from urllib.parse import quote, urlsplit
import uuid

from requests import Response

from pyicloud.const import CONTENT_TYPE, CONTENT_TYPE_TEXT
from pyicloud.exceptions import (
    PyiCloudAPIResponseException,
    PyiCloudUploadSizeException,
    TokenException,
)
from pyicloud.services._upload_stream import (
    UploadAborted,
    UploadSource,
    UploadStreamBody,
)
from pyicloud.services.base import BaseService
from pyicloud.session import PyiCloudSession

LOGGER: logging.Logger = logging.getLogger(__name__)

COOKIE_APPLE_WEBAUTH_VALIDATE: str = "X-APPLE-WEBAUTH-VALIDATE"
CLOUD_DOCS_ZONE: str = "com.apple.CloudDocs"
NODE_ROOT: str = "root"
NODE_TRASH: str = "TRASH_ROOT"
CLOUD_DOCS_ZONE_ID_ROOT: str = f"FOLDER::{CLOUD_DOCS_ZONE}::{NODE_ROOT}"
CLOUD_DOCS_ZONE_ID_TRASH: str = f"FOLDER::{CLOUD_DOCS_ZONE}::{NODE_TRASH}"
_INVALID_REFRESHED_FILE_METADATA = "Invalid refreshed Drive file metadata"


_INVALID_DOWNLOAD_TOKEN = "Invalid Drive download token metadata"


def _download_token_url(token: Any) -> str | None:
    """Check a token's URL without changing the existing origin/redirect policy."""
    if token is None:
        return None
    if not isinstance(token, dict):
        raise PyiCloudAPIResponseException(_INVALID_DOWNLOAD_TOKEN)
    url = token.get("url")
    # An absent URL can legitimately mean that this representation is unavailable.
    if url is None or url == "":
        return None
    if (
        not isinstance(url, str)
        or url != url.strip()
        or any(ord(char) < 32 or ord(char) == 127 for char in url)
    ):
        raise PyiCloudAPIResponseException(_INVALID_DOWNLOAD_TOKEN)
    try:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("Invalid content URL")
        # Accessing port catches out-of-range and non-integer port values.
        _ = parts.port
    except ValueError as exc:
        raise PyiCloudAPIResponseException(_INVALID_DOWNLOAD_TOKEN) from exc
    return url


def _parse_file_size(
    value: Any, *, error: str = "Invalid Drive file size"
) -> int | None:
    """Parse byte counts without accepting booleans, fractions, or negatives."""
    if value is None:
        return None
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        try:
            return int(value)
        except ValueError as exc:
            raise PyiCloudAPIResponseException(error) from exc
    raise PyiCloudAPIResponseException(error)


def _timeout_option(timeout: float | tuple[float, float] | None) -> dict[str, Any]:
    """Return the request option for a timeout, omitting an unset one."""
    return {} if timeout is None else {"timeout": timeout}


class DriveService(BaseService):
    """The 'Drive' iCloud service."""

    def __init__(
        self,
        service_root: str,
        document_root: str,
        session: PyiCloudSession,
        params: dict[str, Any],
    ) -> None:
        super().__init__(service_root, session, params)
        self._document_root: str = document_root
        self._root: DriveNode | None = None
        self._trash: DriveNode | None = None

    @property
    def document_root(self) -> str:
        """Observed document-service route, not a caller-selected upload endpoint."""
        return self._document_root

    def _get_token_from_cookie(self) -> dict[str, Any]:
        # Copy cookies to avoid "dictionary changed size during iteration"
        # when concurrent HTTP responses modify the cookie jar
        for cookie in self.session.cookies.copy():
            if cookie.name == COOKIE_APPLE_WEBAUTH_VALIDATE and cookie.value:
                match: Match[str] | None = search(r"\bt=([^:]+)", cookie.value)
                if match is None:
                    raise TokenException(f"Can't extract token from {cookie.value}")
                return {"token": match.group(1)}
        raise TokenException("Token cookie not found")

    def get_node_data(
        self,
        drivewsid: str,
        share_id: dict[str, Any] | None = None,
        *,
        timeout: float | tuple[float, float] | None = None,
    ) -> dict[str, Any]:
        """Returns the node data.

        ``timeout`` is in seconds, or a ``(connect, read)`` tuple. By default
        there is no timeout.
        """
        payload = [
            {
                "drivewsid": drivewsid,
                "partialData": False,
            }
        ]
        if share_id:
            payload[0]["shareID"] = share_id
        request: Response = self.session.post(
            self.service_root + "/retrieveItemDetailsInFolders",
            params=self.params,
            json=payload,
            allow_redirects=False,
            **_timeout_option(timeout),
        )
        self._raise_if_error(request)
        return cast(dict[str, Any], request.json()[0])

    def get_file(
        self,
        file_id: str,
        zone: str = CLOUD_DOCS_ZONE,
        *,
        owner_record_name: str | None = None,
        on_package_download: Callable[[], None] | None = None,
        **kwargs: Any,
    ) -> Response:
        """Return the raw download response for a Drive file.

        If supplied, `on_package_download` runs before downloading via a package
        token, whose serialized byte length can differ from the node's size.
        """
        file_params: dict[str, Any] = dict(self.params)
        file_params.update({"document_id": file_id})
        # Shared-folder documents live in the owner's zone. The caller's dsid
        # alone addresses a different document namespace and can return 404.
        path = f"/ws/{zone}/download/by_id"
        if owner_record_name:
            path += "/" + quote(owner_record_name, safe="")
        response: Response = self.session.get(
            self._document_root + path,
            params=file_params,
            **{
                key: kwargs[key]
                for key in ("allow_redirects", "timeout")
                if key in kwargs
            },
        )
        self._raise_if_error(response)
        try:
            response_json = response.json()
        except ValueError as exc:
            raise PyiCloudAPIResponseException(_INVALID_DOWNLOAD_TOKEN) from exc
        if not isinstance(response_json, dict):
            raise PyiCloudAPIResponseException(_INVALID_DOWNLOAD_TOKEN)
        validator = kwargs.pop("download_url_validator", None)

        # Only the content request is opaque. Token discovery and all HTTP
        # failures continue through the session's control-response processing.
        if isinstance(self.session, PyiCloudSession):
            kwargs["opaque_content"] = True
        data_url = _download_token_url(response_json.get("data_token"))
        if data_url is not None:
            url = validator(data_url) if validator else data_url
            return self.session.get(url, params=self.params, **kwargs)
        package_url = _download_token_url(response_json.get("package_token"))
        if package_url is not None:
            url = validator(package_url) if validator else package_url
            if on_package_download is not None:
                on_package_download()
            return self.session.get(url, params=self.params, **kwargs)
        raise KeyError("'data_token' nor 'package_token'")

    def get_app_data(self) -> Any:
        """Returns the app library (previously ubiquity)."""
        request: Response = self.session.get(
            self.service_root + "/retrieveAppLibraries",
            params=self.params,
        )
        self._raise_if_error(request)
        return request.json()["items"]

    def _get_upload_contentws_url(
        self,
        file_object: IO[bytes],
        zone: str = CLOUD_DOCS_ZONE,
        request_params: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        """Get the contentWS endpoint URL to add a new file."""

        # Get filesize from file object
        orig_pos: int = file_object.tell()
        file_object.seek(0, os.SEEK_END)
        file_size: int = file_object.tell()
        file_object.seek(orig_pos, os.SEEK_SET)

        return self._register_upload(file_object.name, file_size, zone, request_params)

    def _register_upload(
        self,
        name: str,
        size: int,
        zone: str,
        request_params: dict[str, Any] | None,
        **request_options: Any,
    ) -> tuple[str, str]:
        """Reserve a document for an upload; return its ID and content URL."""
        content_type: str | None = mimetypes.guess_type(name)[0]
        if content_type is None:
            content_type = ""

        file_params: dict[str, Any] = dict(
            self.params if request_params is None else request_params
        )
        if request_params is None:
            file_params.update(self._get_token_from_cookie())

        request: Response = self.session.post(
            self._document_root + f"/ws/{zone}/upload/web",
            params=file_params,
            headers={CONTENT_TYPE: CONTENT_TYPE_TEXT},
            json={
                "filename": name,
                "type": "FILE",
                "content_type": content_type,
                "size": size,
            },
            **request_options,
        )
        self._raise_if_error(request)
        return request.json()[0]["document_id"], request.json()[0]["url"]

    def _update_contentws(
        self,
        folder_id: str,
        file_info: dict[str, Any],
        document_id: str,
        file_object: IO[bytes],
        zone: str = CLOUD_DOCS_ZONE,
        request_params: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        return self._commit_upload(
            folder_id,
            file_info,
            document_id,
            os.path.basename(file_object.name),
            zone,
            request_params,
            mtime=kwargs.get("mtime", time.time()),
            ctime=kwargs.get("ctime", time.time()),
        )

    def _commit_upload(
        self,
        folder_id: str,
        file_info: dict[str, Any],
        document_id: str,
        name: str,
        zone: str,
        request_params: dict[str, Any] | None,
        *,
        mtime: float,
        ctime: float,
        **request_options: Any,
    ) -> Any:
        """Add uploaded content to a folder as a new file."""
        data: dict[str, Any] = {
            "data": {
                "signature": file_info["fileChecksum"],
                "wrapping_key": file_info["wrappingKey"],
                "reference_signature": file_info["referenceChecksum"],
                "size": file_info["size"],
            },
            "command": "add_file",
            "create_short_guid": True,
            "document_id": document_id,
            "path": {
                "starting_document_id": folder_id,
                "path": name,
            },
            "allow_conflict": True,
            "file_flags": {
                "is_writable": True,
                "is_executable": False,
                "is_hidden": False,
            },
            "mtime": int(mtime * 1000),
            "btime": int(ctime * 1000),
        }

        # Add the receipt if we have one. Will be absent for 0-sized files
        if file_info.get("receipt"):
            data["data"].update({"receipt": file_info["receipt"]})

        request: Response = self.session.post(
            self._document_root + f"/ws/{zone}/update/documents",
            params=self.params if request_params is None else request_params,
            headers={CONTENT_TYPE: CONTENT_TYPE_TEXT},
            json=data,
            **request_options,
        )
        self._raise_if_error(request)
        return request.json()

    def send_file(
        self,
        folder_id: str,
        file_object: IO[bytes],
        zone: str = CLOUD_DOCS_ZONE,
        **kwargs: Any,
    ) -> None:
        """Send new file to iCloud Drive."""
        # This public option was historically ignored; keep it from colliding
        # with the private helper's operation-local parameter snapshot.
        kwargs.pop("request_params", None)
        # Keep the upload token on both document requests, without changing the
        # dictionary shared with the account and its other services. Use one
        # snapshot even if an HTTP response refreshes the cookie jar mid-upload.
        upload_params = dict(self.params)
        upload_params.update(self._get_token_from_cookie())
        document_id, content_url = self._get_upload_contentws_url(
            file_object, zone, upload_params
        )

        request: Response = self.session.post(
            content_url, files={file_object.name: file_object}
        )
        self._raise_if_error(request)
        content_response = request.json()["singleFile"]
        self._update_contentws(
            folder_id,
            content_response,
            document_id,
            file_object,
            zone,
            upload_params,
            **kwargs,
        )

    def send_stream(
        self,
        folder_id: str,
        stream: UploadSource,
        name: str,
        size: int,
        zone: str = CLOUD_DOCS_ZONE,
        *,
        on_progress: Callable[[int], None] | None = None,
        timeout: float | tuple[float, float] | None = None,
        mtime: float | None = None,
        ctime: float | None = None,
    ) -> None:
        """Send a stream of known size to iCloud Drive with bounded memory.

        See :meth:`DriveNode.upload_stream` for the arguments and errors.
        """
        if not name or "/" in name:
            raise ValueError("name must be a file name without a path")
        if size < 0:
            raise ValueError("size must not be negative")
        # Omit an unset timeout, so requests look the same as in send_file().
        options = _timeout_option(timeout)
        # One snapshot for both document requests, as in send_file().
        upload_params = {**self.params, **self._get_token_from_cookie()}
        document_id, content_url = self._register_upload(
            name, size, zone, upload_params, **options
        )

        body = UploadStreamBody(stream, name, size, on_progress)
        source_error: Exception | None = None
        try:
            # The body cannot be replayed, so never follow a redirect with it.
            response: Response = self.session.post(
                content_url,
                data=body,
                headers={CONTENT_TYPE: body.content_type},
                allow_redirects=False,
                **options,
            )
        except UploadAborted as aborted:
            source_error = aborted.error
        if source_error is not None:
            # Outside the handler, so the caller's exception keeps its own context.
            raise source_error
        self._raise_if_error(response)
        file_info = response.json()["singleFile"]
        if int(file_info["size"]) != size:
            raise PyiCloudUploadSizeException(
                f"iCloud received {file_info['size']} of {size} bytes"
            )
        now = time.time()
        self._commit_upload(
            folder_id,
            file_info,
            document_id,
            name,
            zone,
            upload_params,
            mtime=now if mtime is None else mtime,
            ctime=now if ctime is None else ctime,
            **options,
        )

    def create_folders(
        self,
        parent: str,
        name: str,
        *,
        timeout: float | tuple[float, float] | None = None,
    ) -> Any:
        """Creates a new iCloud Drive folder.

        ``timeout`` is in seconds, or a ``(connect, read)`` tuple. By default
        there is no timeout.
        """
        # when creating a folder on icloud.com, the clientID is set to the following:
        temp_client_id: str = f"FOLDER::UNKNOWN_ZONE::TempId-{uuid.uuid4()}"
        request: Response = self.session.post(
            self.service_root + "/createFolders",
            params=self.params,
            headers={CONTENT_TYPE: CONTENT_TYPE_TEXT},
            json={
                "destinationDrivewsId": parent,
                "folders": [
                    {
                        "clientId": temp_client_id,
                        "name": name,
                    }
                ],
            },
            **_timeout_option(timeout),
        )
        self._raise_if_error(request)
        return request.json()

    def delete_items(
        self,
        node_id: str,
        etag: str,
        *,
        timeout: float | tuple[float, float] | None = None,
    ) -> Any:
        """Deletes an iCloud Drive node.

        ``timeout`` is in seconds, or a ``(connect, read)`` tuple. By default
        there is no timeout.
        """
        request: Response = self.session.post(
            self.service_root + "/deleteItems",
            params=self.params,
            json={
                "items": [
                    {
                        "drivewsid": node_id,
                        "etag": etag,
                        "clientId": self.params["clientId"],
                    }
                ],
            },
            **_timeout_option(timeout),
        )
        self._raise_if_error(request)
        return request.json()

    def rename_items(self, node_id: str, etag: str, name: str, **kwargs: Any) -> Any:
        """Renames an iCloud Drive node"""
        request: Response = self.session.post(
            self.service_root + "/renameItems",
            params=self.params,
            json={
                "items": [
                    {
                        "drivewsid": node_id,
                        "etag": etag,
                        "name": name,
                    }
                ],
            },
            **kwargs,
        )
        self._raise_if_error(request)
        return request.json()

    def move_nodes_to_node(
        self, nodes: list["DriveNode"], destination: "DriveNode", **kwargs: Any
    ) -> Any:
        """Moves iCloud Drive node(s) to the specified folder"""
        node_ids = [node.data["drivewsid"] for node in nodes]
        etags = [node.data["etag"] for node in nodes]

        items = zip(node_ids, etags, node_ids, strict=True)  # clientId == node_id

        # when moving a node on icloud.com, the clientID is set to the node_id:
        request: Response = self.session.post(
            self.service_root + "/moveItems",
            params=self.params,
            json={
                "destinationDrivewsId": destination.data["drivewsid"],
                "items": [
                    {
                        "drivewsid": _drivewsid,
                        "etag": _etag,
                        "clientId": _client_id,
                    }
                    for _drivewsid, _etag, _client_id in items
                ],
            },
            **kwargs,
        )
        self._raise_if_error(request)
        return request.json()

    def move_items_to_trash(self, node_id: str, etag: str, **kwargs: Any) -> Any:
        """Moves an iCloud Drive node to the trash bin"""
        # when moving a node to the trash on icloud.com, the clientID is set
        # to the node_id:
        temp_client_id: str = node_id
        request: Response = self.session.post(
            self.service_root + "/moveItemsToTrash",
            params=self.params,
            json={
                "items": [
                    {
                        "drivewsid": node_id,
                        "etag": etag,
                        "clientId": temp_client_id,
                    }
                ],
            },
            **kwargs,
        )
        self._raise_if_error(request)
        return request.json()

    def recover_items_from_trash(self, node_id: str, etag: str) -> Any:
        """Restores an iCloud Drive node from the trash bin"""
        request: Response = self.session.post(
            self.service_root + "/putBackItemsFromTrash",
            params=self.params,
            json={
                "items": [
                    {
                        "drivewsid": node_id,
                        "etag": etag,
                    }
                ],
            },
        )
        self._raise_if_error(request)
        return request.json()

    def delete_forever_from_trash(self, node_id: str, etag: str, **kwargs: Any) -> Any:
        """Permanently deletes an iCloud Drive node from the trash bin"""
        request: Response = self.session.post(
            self.service_root + "/deleteItems",
            params=self.params,
            json={
                "items": [
                    {
                        "drivewsid": node_id,
                        "etag": etag,
                    }
                ],
            },
            **kwargs,
        )
        self._raise_if_error(request)
        return request.json()

    @property
    def root(self) -> "DriveNode":
        """Returns the root node."""
        if not self._root:
            self.refresh_root()
        if self._root:
            return self._root
        raise ValueError("Root not found")

    @property
    def trash(self) -> "DriveNode":
        """Returns the trash node."""
        if not self._trash:
            self.refresh_trash()
        if self._trash:
            return self._trash
        raise ValueError("Trash not found")

    def refresh_root(self) -> None:
        """Refreshes and returns a fresh root node."""
        self._root = DriveNode(self, self.get_node_data(CLOUD_DOCS_ZONE_ID_ROOT))

    def refresh_trash(self) -> None:
        """Refreshes and returns a fresh trash node."""
        self._trash = DriveNode(self, self.get_node_data(CLOUD_DOCS_ZONE_ID_TRASH))

    def __getattr__(self, attr: str) -> Any:
        return getattr(self.root, attr)

    def __getitem__(self, key: str) -> "DriveNode":
        return self.root[key]

    @staticmethod
    def _raise_if_error(response: Response) -> None:
        if response.status_code in {301, 302, 303, 307, 308}:
            raise PyiCloudAPIResponseException(
                "Drive redirect not followed", response.status_code
            )
        if not response.ok:
            api_error = PyiCloudAPIResponseException(
                response.reason, response.status_code
            )
            LOGGER.error(api_error)
            raise api_error


class DriveNode:
    """Drive node."""

    TYPE_UNKNOWN = "unknown"
    TYPE_TRASH = "trash"
    NAME_ROOT = "root"
    NAME_UNKNOWN = "<UNKNOWN>"

    def __init__(self, conn: DriveService, data: dict[str, Any]) -> None:
        self.data: dict[str, Any] = data
        self.connection: DriveService = conn
        self._children: list[DriveNode] | None = None

    @property
    def name(self) -> str:
        """Gets the node name."""
        # check if name is undefined, return drivewsid instead if so.
        node_name: str | None = self.data.get("name")
        if not node_name:
            # use drivewsid as name if no name present.
            node_name = self.data.get("drivewsid")
            # Clean up well-known drivewsid names
            if node_name == CLOUD_DOCS_ZONE_ID_ROOT:
                node_name = self.NAME_ROOT
            # if no name still, return unknown string.
            if not node_name:
                node_name = self.NAME_UNKNOWN

        if "extension" in self.data:
            return f"{node_name}.{self.data['extension']}"
        return node_name

    @property
    def type(self) -> str:
        """Gets the node type."""
        node_type: str | None = self.data.get("type")
        # handle trash which has no node type
        if not node_type and self.data.get("drivewsid") == NODE_TRASH:
            node_type = self.TYPE_TRASH

        if not node_type:
            node_type = self.TYPE_UNKNOWN

        return node_type.lower()

    def get_children(
        self,
        force: bool = False,
        *,
        timeout: float | tuple[float, float] | None = None,
    ) -> list["DriveNode"]:
        """Gets the node children.

        ``timeout`` is in seconds, or a ``(connect, read)`` tuple, for the
        request that is made when the children are not cached or ``force`` is
        set. By default there is no timeout.
        """
        if not self._children or force:
            if "items" not in self.data or force:
                node_data = self.connection.get_node_data(
                    self.data["drivewsid"],
                    self.data.get("shareID"),
                    **_timeout_option(timeout),
                )
                self._children = None
                self.data.pop("items", None)
                # Copy to avoid dict mutation during iteration in concurrent access
                self.data = {**self.data, **node_data}
            if "items" not in self.data:
                raise KeyError(f"No items in folder, status: {self.data['status']}")
            # Copy items list to avoid "dictionary changed size during iteration"
            self._children = [
                DriveNode(self.connection, item_data)
                for item_data in self.data["items"].copy()
            ]
        return self._children

    def iter_children(
        self, *, force: bool = False, max_children: int = 2000
    ) -> Iterator["DriveNode"]:
        """Refresh raw inventory; construct a bounded prefix without a child cache."""
        if (
            isinstance(max_children, bool)
            or not isinstance(max_children, int)
            or not 1 <= max_children <= 2000
        ):
            raise ValueError("Invalid child enumeration bound")
        if force or "items" not in self.data:
            observed = self.connection.get_node_data(
                self.data["drivewsid"], self.data.get("shareID")
            )
            self._children = None
            self.data.pop("items", None)
            if "items" not in observed:
                raise KeyError("Drive folder inventory unavailable")
            self.data = {**self.data, **observed}
        items = self.data.get("items")
        if not isinstance(items, list):
            raise ValueError("Invalid Drive folder inventory")
        for item in items[:max_children]:
            yield DriveNode(self.connection, item)

    def remove(self, child: "DriveNode") -> None:
        """Removes a child from the node."""
        if self._children:
            for item_data in self.data["items"]:
                if item_data["docwsid"] == child.data["docwsid"]:
                    self.data["items"].remove(item_data)
                    break
            self._children.remove(child)
        else:
            raise ValueError("No children to remove")

    @property
    def size(self) -> int | None:
        """Gets the node size."""
        return _parse_file_size(self.data.get("size"))

    @property
    def date_changed(self) -> datetime | None:
        """Gets the node changed date (in UTC)."""
        return _date_to_utc(self.data.get("dateChanged"))  # Folder does not have date

    @property
    def date_modified(self) -> datetime | None:
        """Gets the node modified date (in UTC)."""
        return _date_to_utc(self.data.get("dateModified"))  # Folder does not have date

    @property
    def date_last_open(self) -> datetime | None:
        """Gets the node last open date (in UTC)."""
        return _date_to_utc(self.data.get("lastOpenTime"))  # Folder does not have date

    @property
    def owner_record_name(self) -> str | None:
        """Address an indirectly shared document only when its owner is known."""
        node_type = str(self.data.get("drivewsid") or "").split("::", 1)[0]
        if node_type not in {"FILE_IN_SHARED_FOLDER", "FOLDER_IN_SHARED_FOLDER"}:
            return None
        if not (self.data.get("share") or self.data.get("shareID")):
            return None
        owner = self.data.get("owner")
        if not isinstance(owner, dict):
            return None
        name = owner.get("ownerRecordName")
        return name if isinstance(name, str) and name else None

    def open(self, **kwargs: Any) -> Response:
        """Get the raw download response; forward options to `get_file`."""
        # iCloud returns 400 Bad Request for 0-byte files
        if self._is_empty_file():
            response = Response()
            response.status_code = 200
            response.raw = io.BytesIO()
            return response
        owner = self.owner_record_name
        if owner is not None:
            kwargs.setdefault("owner_record_name", owner)
        return self.connection.get_file(
            self.data["docwsid"], zone=self.data["zone"], **kwargs
        )

    def _get_refreshed_node_data(
        self, drivewsid: str, share_id: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Fetch refreshed node data, turning malformed API data into a clean error."""
        try:
            return self.connection.get_node_data(drivewsid, share_id)
        except (IndexError, KeyError, TypeError) as exc:
            raise PyiCloudAPIResponseException(
                _INVALID_REFRESHED_FILE_METADATA
            ) from exc

    def _refresh_empty_file_metadata(self, identifier: str) -> dict[str, Any]:
        """Resolve the same file from a fresh parent inventory when available."""
        parent_id = self.data.get("parentId")
        share_id = self.data.get("shareID")
        if parent_id is None:
            # Preserve the direct lookup for legacy nodes without a known parent.
            return self._get_refreshed_node_data(identifier, share_id)
        if not isinstance(parent_id, str) or not parent_id or parent_id == identifier:
            raise PyiCloudAPIResponseException(_INVALID_REFRESHED_FILE_METADATA)

        # retrieveItemDetailsInFolders accepts the parent folder's ID.
        # Direct requests for file IDs can return HTTP 500 even for valid files.
        parent = self._get_refreshed_node_data(parent_id, share_id)
        if (
            not isinstance(parent, dict)
            or parent.get("drivewsid") != parent_id
            or parent.get("status", "OK") != "OK"
        ):
            raise PyiCloudAPIResponseException(_INVALID_REFRESHED_FILE_METADATA)
        items = parent.get("items")
        if not isinstance(items, list):
            raise PyiCloudAPIResponseException(_INVALID_REFRESHED_FILE_METADATA)
        matches = [
            item
            for item in items
            if isinstance(item, dict) and item.get("drivewsid") == identifier
        ]
        if len(matches) != 1 or matches[0].get("parentId") != parent_id:
            raise PyiCloudAPIResponseException(_INVALID_REFRESHED_FILE_METADATA)
        return matches[0]

    def _is_empty_file(self) -> bool:
        """Verify identified zero sizes; propagate refresh errors without fallback."""
        raw_size = self.data.get("size")
        if raw_size != "0" and not (
            isinstance(raw_size, int)
            and not isinstance(raw_size, bool)
            and raw_size == 0
        ):
            return False
        identifier = self.data.get("drivewsid")
        if identifier is None:
            return True
        if not isinstance(identifier, str) or not identifier:
            raise PyiCloudAPIResponseException(_INVALID_REFRESHED_FILE_METADATA)
        fresh = self._refresh_empty_file_metadata(identifier)
        if (
            not isinstance(fresh, dict)
            or fresh.get("drivewsid") != identifier
            or fresh.get("type") != "FILE"
            or fresh.get("status", "OK") != "OK"
            or fresh.get("size") is None
        ):
            raise PyiCloudAPIResponseException(_INVALID_REFRESHED_FILE_METADATA)
        size = _parse_file_size(fresh["size"], error=_INVALID_REFRESHED_FILE_METADATA)
        # The file revision/size may change, but its download identity must not.
        if any(
            key in self.data and fresh.get(key) != self.data[key]
            for key in ("docwsid", "zone")
        ):
            raise PyiCloudAPIResponseException(_INVALID_REFRESHED_FILE_METADATA)
        if "shareID" in fresh and fresh["shareID"] != self.data.get("shareID"):
            raise PyiCloudAPIResponseException(_INVALID_REFRESHED_FILE_METADATA)
        merged = {**self.data, **fresh}
        if (
            DriveNode(self.connection, merged).owner_record_name
            != self.owner_record_name
        ):
            raise PyiCloudAPIResponseException(_INVALID_REFRESHED_FILE_METADATA)
        self.data = merged
        return size == 0

    def upload(self, file_object: IO[bytes], **kwargs: Any) -> None:
        """Upload a new file."""
        return self.connection.send_file(
            self.data["docwsid"], file_object, zone=self.data["zone"], **kwargs
        )

    def upload_stream(
        self,
        stream: UploadSource,
        name: str,
        size: int,
        *,
        on_progress: Callable[[int], None] | None = None,
        timeout: float | tuple[float, float] | None = None,
        mtime: float | None = None,
        ctime: float | None = None,
    ) -> None:
        """Upload a new file from a stream, without loading it into memory.

        Args:
            stream: Binary source. Only ``read(size)`` is used, so it does not
                have to be seekable. It is read once and is not closed.
            name: Name of the new file.
            size: Exact number of bytes that ``stream`` will deliver.
            on_progress: Called with the number of content bytes sent so far. An
                exception raised by the callback cancels the upload.
            timeout: Timeout in seconds, or a ``(connect, read)`` tuple, for each
                of the three requests. The connect value also limits every write
                of the content. By default there is no timeout.
            mtime: Modification time as a Unix timestamp; defaults to now.
            ctime: Creation time as a Unix timestamp; defaults to now.

        Raises:
            PyiCloudUploadSizeException: The content did not have ``size`` bytes.
                No file was created.
            PyiCloudAPIResponseException: iCloud rejected a request or could not
                be reached. If the connection was lost during the last request,
                the file may exist nevertheless; list the folder before retrying.

        Errors raised by ``stream`` or ``on_progress`` propagate unchanged, and no
        file is created. Nothing is retried, because the stream cannot be replayed.
        """
        self.connection.send_stream(
            self.data["docwsid"],
            stream,
            name,
            size,
            zone=self.data["zone"],
            on_progress=on_progress,
            timeout=timeout,
            mtime=mtime,
            ctime=ctime,
        )

    def dir(self) -> list[str]:
        """Gets the node list of directories."""
        if self.type == "file":
            raise NotADirectoryError(self.name)
        return [child.name for child in self.get_children()]

    def mkdir(
        self,
        folder: str,
        *,
        timeout: float | tuple[float, float] | None = None,
    ) -> Any:
        """Create a new directory.

        ``timeout`` is in seconds, or a ``(connect, read)`` tuple. By default
        there is no timeout.
        """
        return self.connection.create_folders(
            self.data["drivewsid"], folder, **_timeout_option(timeout)
        )

    def rename(self, name: str, **kwargs: Any) -> Any:
        """Rename an iCloud Drive item."""
        return self.connection.rename_items(
            self.data["drivewsid"], self.data["etag"], name, **kwargs
        )

    def move_to_trash(self, **kwargs: Any) -> Any:
        """Move an iCloud Drive item to the trash bin (Recently Deleted)."""
        return self.connection.move_items_to_trash(
            self.data["drivewsid"], self.data["etag"], **kwargs
        )

    def delete(self, *, timeout: float | tuple[float, float] | None = None) -> Any:
        """Delete an iCloud Drive item.

        ``timeout`` is in seconds, or a ``(connect, read)`` tuple. By default
        there is no timeout.
        """
        return self.connection.delete_items(
            self.data["drivewsid"], self.data["etag"], **_timeout_option(timeout)
        )

    def recover(self) -> Any:
        """Recovers an iCloud Drive item from trash."""
        # check to ensure item is in the trash - it should have a "restorePath" property
        if self.data.get("restorePath"):
            return self.connection.recover_items_from_trash(
                self.data["drivewsid"], self.data["etag"]
            )
        raise ValueError(f"'{self.name}' does not appear to be in the Trash.")

    def delete_forever(self, **kwargs: Any) -> Any:
        """Permanently deletes an iCloud Drive item from trash."""
        # check to ensure item is in the trash - it should have a "restorePath" property
        if self.data.get("restorePath"):
            return self.connection.delete_forever_from_trash(
                self.data["drivewsid"], self.data["etag"], **kwargs
            )
        raise ValueError(
            f"'{self.name}' does not appear to be in the Trash. Please "
            f"'delete()' it first before "
            f"trying to 'delete_forever()'."
        )

    def get(self, name: str) -> "DriveNode":
        """Gets the node child."""
        if self.type == "file":
            raise NotADirectoryError(name)
        return [child for child in self.get_children() if child.name == name][0]

    def __getitem__(self, key: str) -> "DriveNode":
        try:
            return self.get(key)
        except IndexError as i:
            raise KeyError(f"No child named '{key}' exists") from i

    def __str__(self) -> str:
        return "{" + f"type: {self.type}, name: {self.name}" + "}"

    def __repr__(self) -> str:
        return f"<{type(self).__name__}: {str(self)}>"


def _date_to_utc(date: str | None) -> datetime | None:
    if not date:
        return None
    # jump through hoops to return time in UTC rather than California time
    match: Match[str] | None = search(r"^(.+?)([\+\-]\d+):(\d\d)$", date)
    if not match:
        # Already in UTC
        return datetime.strptime(date, "%Y-%m-%dT%H:%M:%SZ")
    base: datetime = datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M:%S")
    diff = timedelta(hours=int(match.group(2)), minutes=int(match.group(3)))
    return base - diff
