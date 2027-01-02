"""Drive service tests."""
# pylint: disable=protected-access

from typing import Any
from unittest.mock import ANY, Mock, patch

import pytest
from requests.exceptions import ConnectionError as RequestConnectionError

from pyicloud import PyiCloudService
from pyicloud.const import CONTENT_TYPE, CONTENT_TYPE_TEXT
from pyicloud.exceptions import PyiCloudAPIResponseException, TokenException
from pyicloud.services.drive import (
    CLOUD_DOCS_ZONE,
    COOKIE_APPLE_WEBAUTH_VALIDATE,
    NODE_TRASH,
    DriveNode,
    DriveService,
)


def test_root(pyicloud_service_working: PyiCloudService) -> None:
    """Test the root folder."""
    drive: DriveService = pyicloud_service_working.drive
    # root name is now extracted from drivewsid.
    assert drive.name == "root"
    assert drive.type == "folder"
    assert drive.size is None
    assert drive.date_changed is None
    assert drive.date_modified is None
    assert drive.date_last_open is None
    assert drive.dir() == ["Keynote", "Numbers", "Pages", "Preview", "pyiCloud"]


@pytest.mark.parametrize("size", [0, "0"])
def test_legacy_empty_node_without_drive_id_remains_readable(size: int | str) -> None:
    """Legacy cached empty metadata needs no ID, refresh, or content transport."""
    connection = Mock()
    node = DriveNode(connection, {"type": "FILE", "name": "empty", "size": size})
    assert node.size == 0
    assert node.open().content == b""
    connection.get_node_data.assert_not_called()
    connection.get_file.assert_not_called()


def test_trash(pyicloud_service_working: PyiCloudService) -> None:
    """Test the trash folder."""
    trash: DriveNode = pyicloud_service_working.drive.trash
    assert trash.name == NODE_TRASH
    assert trash.type == DriveNode.TYPE_TRASH
    assert trash.size is None
    assert trash.date_changed is None
    assert trash.date_modified is None
    assert trash.date_last_open is None
    assert trash.dir() == [
        "dead-file.download",
        "test_create_folder",
        "test_delete_forever_and_ever",
        "test_files_1",
        "test_random_uuid",
        "test12345",
    ]


def test_trash_recover(pyicloud_service_working: PyiCloudService) -> None:
    """Test recovering a file from the Trash."""
    trash_node = pyicloud_service_working.drive.trash["test_random_uuid"]
    assert trash_node is not None
    recover_result = trash_node.recover()
    recover_result_items = recover_result["items"][0]
    assert recover_result_items["status"] == "OK"
    assert recover_result_items["parentId"] == "FOLDER::com.apple.CloudDocs::root"
    assert recover_result_items["name"] == "test_random_uuid"


def test_trash_delete_forever(pyicloud_service_working: PyiCloudService) -> None:
    """Test permanently deleting a file from the Trash."""
    node = pyicloud_service_working.drive.trash["test_delete_forever_and_ever"]
    assert node is not None, "Expected a valid trash node before deleting forever."
    recover_result = node.delete_forever()
    recover_result_items = recover_result["items"][0]
    assert recover_result_items["status"] == "OK"
    assert (
        recover_result_items["parentId"]
        == "FOLDER::com.apple.CloudDocs::43D7C666-6E6E-4522-8999-0B519C3A1F4B"
    )
    assert recover_result_items["name"] == "test_delete_forever_and_ever"


def test_folder_app(pyicloud_service_working: PyiCloudService) -> None:
    """Test the /Preview folder."""
    folder: DriveNode | None = pyicloud_service_working.drive["Preview"]
    assert folder
    assert folder.name == "Preview"
    assert folder.type == "app_library"
    assert folder.size is None
    assert folder.date_changed is None
    assert folder.date_modified is None
    assert folder.date_last_open is None
    with pytest.raises(KeyError, match="No items in folder, status: ID_INVALID"):
        folder.dir()


def test_folder_not_exists(pyicloud_service_working: PyiCloudService) -> None:
    """Test the /not_exists folder."""
    with pytest.raises(KeyError, match="No child named 'not_exists' exists"):
        _ = pyicloud_service_working.drive["not_exists"]


def test_folder(pyicloud_service_working: PyiCloudService) -> None:
    """Test the /pyiCloud folder."""
    folder: DriveNode | None = pyicloud_service_working.drive["pyiCloud"]
    assert folder
    assert folder.name == "pyiCloud"
    assert folder.type == "folder"
    assert folder.size is None
    assert folder.date_changed is None
    assert folder.date_modified is None
    assert folder.date_last_open is None
    assert folder.dir() == ["Test"]


def test_subfolder(pyicloud_service_working: PyiCloudService) -> None:
    """Test the /pyiCloud/Test folder."""
    parent_folder: DriveNode | None = pyicloud_service_working.drive["pyiCloud"]
    assert parent_folder is not None, "Expected to find 'pyiCloud' folder."
    folder: DriveNode | None = parent_folder["Test"]
    assert folder
    assert folder.name == "Test"
    assert folder.type == "folder"
    assert folder.size is None
    assert folder.date_changed is None
    assert folder.date_modified is None
    assert folder.date_last_open is None
    assert folder.dir() == ["Document scanné 2.pdf", "Scanned document 1.pdf"]


def test_subfolder_file(pyicloud_service_working: PyiCloudService) -> None:
    """Test the /pyiCloud/Test/Scanned document 1.pdf file."""
    drive: DriveNode | None = pyicloud_service_working.drive["pyiCloud"]
    assert drive
    folder: DriveNode | None = drive["Test"]
    assert folder
    file_test: DriveNode | None = folder["Scanned document 1.pdf"]
    assert file_test
    assert file_test.name == "Scanned document 1.pdf"
    assert file_test.type == "file"
    assert file_test.size == 21644358
    assert str(file_test.date_changed) == "2020-05-03 00:16:17"
    assert str(file_test.date_modified) == "2020-05-03 00:15:17"
    assert str(file_test.date_last_open) == "2020-05-03 00:24:25"
    with pytest.raises(NotADirectoryError):
        file_test.dir()


def test_file_open(pyicloud_service_working: PyiCloudService) -> None:
    """Test the /pyiCloud/Test/Scanned document 1.pdf file open."""
    drive: DriveNode | None = pyicloud_service_working.drive["pyiCloud"]
    assert drive
    folder: DriveNode | None = drive["Test"]
    assert folder
    file_test: DriveNode | None = folder["Scanned document 1.pdf"]
    assert file_test
    with file_test.open(stream=True) as response:
        assert response.raw


@pytest.mark.parametrize("size", [0, "0", 4, "4"])
def test_open_revalidates_cached_empty_file(size: int | str) -> None:
    """A cached empty file can grow before open; its current size decides dispatch."""
    connection = Mock()
    data = {"drivewsid": "F", "docwsid": "D", "zone": "Z", "type": "FILE", "size": 0}
    connection.get_node_data.return_value = {**data, "size": size}
    node = DriveNode(connection, data)
    result = node.open(stream=True)
    connection.get_node_data.assert_called_once_with("F", None)
    assert node.size == int(size)
    if size in (0, "0"):
        assert result.status_code == 200
        assert result.content == b""
        connection.get_file.assert_not_called()
    else:
        assert result is connection.get_file.return_value
        connection.get_file.assert_called_once_with("D", zone="Z", stream=True)


@pytest.mark.parametrize("size", [0, "0", 4, "4"])
@pytest.mark.parametrize("scope", ["personal", "shared", "trash"])
def test_empty_file_refresh_uses_parent_inventory(size: int | str, scope: str) -> None:
    """The folder endpoint must be addressed with a folder ID, not a file ID."""
    connection = Mock()
    parent_id = NODE_TRASH if scope == "trash" else "P"
    data: dict[str, Any] = {
        "drivewsid": "F",
        "docwsid": "D",
        "zone": "Z",
        "parentId": parent_id,
        "type": "FILE",
        "size": 0,
        "etag": "old",
    }
    if scope == "shared":
        data.update(
            drivewsid="FILE_IN_SHARED_FOLDER::Z::D",
            shareID={"owner": "OWNER"},
            owner={"ownerRecordName": "OWNER"},
        )
    fresh = {**data, "size": size, "etag": "new", "status": "OK"}
    connection.get_node_data.return_value = {
        "drivewsid": parent_id,
        "status": "OK",
        "items": [
            {"drivewsid": "OTHER", "type": "FILE", "size": 0},
            fresh,
        ],
    }
    node = DriveNode(connection, data)
    result = node.open(stream=True)
    connection.get_node_data.assert_called_once_with(parent_id, data.get("shareID"))
    assert node.size == int(size)
    assert node.data["etag"] == "new"
    if int(size):
        kwargs = {"owner_record_name": "OWNER"} if scope == "shared" else {}
        assert result is connection.get_file.return_value
        connection.get_file.assert_called_once_with(
            "D", zone="Z", stream=True, **kwargs
        )
    else:
        assert result.status_code == 200
        assert result.content == b""
        connection.get_file.assert_not_called()


@pytest.mark.parametrize(
    "case",
    [
        "wrong_folder",
        "folder_error_status",
        "missing_items",
        "invalid_items",
        "invalid_parent_response",
        "missing_file",
        "duplicate_file",
        "wrong_parent",
        "missing_parent",
        "wrong_docwsid",
        "missing_docwsid",
        "wrong_zone",
        "missing_zone",
        "wrong_type",
        "file_error_status",
        "missing_size",
        "invalid_size",
        "wrong_share",
        "changed_owner",
    ],
)
def test_empty_folder_refresh_rejects_invalid_or_retargeted_metadata(case: str) -> None:
    """An incomplete or ambiguous parent inventory must fail closed."""
    connection = Mock()
    data: dict[str, Any] = {
        "drivewsid": "FILE_IN_SHARED_FOLDER::Z::D",
        "docwsid": "D",
        "zone": "Z",
        "parentId": "P",
        "type": "FILE",
        "size": 0,
        "shareID": {"owner": "OWNER"},
        "owner": {"ownerRecordName": "OWNER"},
    }
    fresh = dict(data)
    parent: dict[str, Any] = {"drivewsid": "P", "items": [fresh]}
    if case == "wrong_folder":
        parent["drivewsid"] = "OTHER"
    elif case == "folder_error_status":
        parent["status"] = "ID_INVALID"
    elif case == "missing_items":
        del parent["items"]
    elif case == "invalid_items":
        parent["items"] = {}
    elif case == "missing_file":
        fresh["drivewsid"] = "OTHER"
    elif case == "duplicate_file":
        parent["items"].append(dict(fresh))
    elif case == "wrong_parent":
        fresh["parentId"] = "OTHER"
    elif case == "missing_parent":
        del fresh["parentId"]
    elif case == "wrong_docwsid":
        fresh["docwsid"] = "OTHER"
    elif case == "missing_docwsid":
        del fresh["docwsid"]
    elif case == "wrong_zone":
        fresh["zone"] = "OTHER"
    elif case == "missing_zone":
        del fresh["zone"]
    elif case == "wrong_type":
        fresh["type"] = "FOLDER"
    elif case == "file_error_status":
        fresh["status"] = "ID_INVALID"
    elif case == "missing_size":
        del fresh["size"]
    elif case == "invalid_size":
        fresh["size"] = False
    elif case == "wrong_share":
        fresh["shareID"] = {"owner": "OTHER"}
    elif case == "changed_owner":
        fresh["owner"] = {"ownerRecordName": "OTHER"}
    connection.get_node_data.return_value = (
        [] if case == "invalid_parent_response" else parent
    )
    node = DriveNode(connection, data)
    before = dict(data)
    with pytest.raises(PyiCloudAPIResponseException, match="Invalid refreshed"):
        node.open()
    assert node.data == before
    connection.get_node_data.assert_called_once_with("P", data["shareID"])
    connection.get_file.assert_not_called()


@pytest.mark.parametrize("parent_id", [None, "P"])
@pytest.mark.parametrize(
    "error",
    [
        IndexError("list index out of range"),
        KeyError(0),
        TypeError("'NoneType' object is not subscriptable"),
    ],
)
def test_empty_refresh_converts_malformed_api_response(
    parent_id: str | None, error: Exception
) -> None:
    """Malformed inventory responses raise the documented API exception."""
    connection = Mock()
    data: dict[str, Any] = {"drivewsid": "F", "type": "FILE", "size": 0}
    if parent_id is not None:
        data["parentId"] = parent_id
    connection.get_node_data.side_effect = error
    node = DriveNode(connection, data)
    with pytest.raises(PyiCloudAPIResponseException, match="Invalid refreshed"):
        node.open()
    connection.get_node_data.assert_called_once_with(parent_id or "F", None)
    connection.get_file.assert_not_called()


@pytest.mark.parametrize("parent_id", ["", False, "F", {}])
def test_empty_refresh_rejects_invalid_parent_id(parent_id: Any) -> None:
    """Never use invalid parent metadata as a request target."""
    connection = Mock()
    data = {"drivewsid": "F", "parentId": parent_id, "type": "FILE", "size": 0}
    node = DriveNode(connection, data)
    with pytest.raises(PyiCloudAPIResponseException, match="Invalid refreshed"):
        node.open()
    connection.get_node_data.assert_not_called()
    connection.get_file.assert_not_called()


@pytest.mark.parametrize("identifier", ["", False, 42])
def test_empty_refresh_rejects_invalid_file_id(identifier: Any) -> None:
    """An invalid file identifier cannot be used to establish emptiness."""
    connection = Mock()
    node = DriveNode(connection, {"drivewsid": identifier, "type": "FILE", "size": 0})
    with pytest.raises(PyiCloudAPIResponseException, match="Invalid refreshed"):
        node.open()
    connection.get_node_data.assert_not_called()
    connection.get_file.assert_not_called()


def test_empty_parent_refresh_failure_never_falls_back_to_cached_or_direct() -> None:
    """Actual HTTP outages must not be interpreted as verified emptiness."""
    connection = Mock()
    data = {"drivewsid": "F", "parentId": "P", "type": "FILE", "size": 0}
    error = PyiCloudAPIResponseException("HTTP failure", 500)
    connection.get_node_data.side_effect = error
    node = DriveNode(connection, data)
    with pytest.raises(PyiCloudAPIResponseException) as raised:
        node.open()
    assert raised.value is error
    assert node.data == data
    connection.get_node_data.assert_called_once_with("P", None)
    connection.get_file.assert_not_called()


def test_empty_direct_refresh_rejects_non_dictionary_response() -> None:
    """Legacy nodes also reject non-object refreshed metadata."""
    connection = Mock()
    connection.get_node_data.return_value = []
    node = DriveNode(connection, {"drivewsid": "F", "type": "FILE", "size": 0})
    with pytest.raises(PyiCloudAPIResponseException, match="Invalid refreshed"):
        node.open()
    connection.get_file.assert_not_called()


@pytest.mark.parametrize("case", ["identity", "type", "size", "null_size", "empty"])
def test_empty_refresh_rejects_incomplete_or_mismatched_metadata(case: str) -> None:
    """Invalid metadata cannot establish an empty file or retarget a download."""
    connection = Mock()
    data: dict[str, Any] = {"drivewsid": "F", "type": "FILE", "size": 0}
    fresh = dict(data)
    if case == "identity":
        fresh["drivewsid"] = "OTHER"
    elif case == "type":
        fresh["type"] = "FOLDER"
    elif case == "null_size":
        fresh["size"] = None
    elif case == "empty":
        fresh = {}
    else:
        del fresh["size"]
    connection.get_node_data.return_value = fresh
    node = DriveNode(connection, data)
    with pytest.raises(PyiCloudAPIResponseException, match="Invalid refreshed"):
        node.open()
    assert node.data == data
    connection.get_file.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [RequestConnectionError("offline"), PyiCloudAPIResponseException("HTTP failure")],
)
def test_identified_empty_file_refresh_errors_propagate_without_download(
    error: Exception,
) -> None:
    """Unverified cached emptiness never hides refresh errors or triggers a fallback."""
    connection = Mock()
    connection.get_node_data.side_effect = error
    data = {"drivewsid": "F", "type": "FILE", "size": 0}
    node = DriveNode(connection, data)
    with pytest.raises(type(error)) as raised:
        node.open()
    assert raised.value is error
    assert node.data == data
    connection.get_file.assert_not_called()


@pytest.mark.parametrize(
    "size", [True, False, -1, 0.0, 1.5, "", "-1", "3.5", " 3", "²", "٣", "9" * 5000]
)
def test_invalid_drive_size_is_rejected(size: Any) -> None:
    """Malformed sizes must not be interpreted as valid byte counts."""
    connection = Mock()
    node = DriveNode(
        connection, {"type": "FILE", "docwsid": "D", "zone": "Z", "size": size}
    )
    with pytest.raises(PyiCloudAPIResponseException, match="Invalid Drive file size"):
        _ = node.size
    # Invalid cached sizes are not treated as empty; open() defers to the transport.
    assert node.open() is connection.get_file.return_value
    connection.get_file.assert_called_once_with("D", zone="Z")


@pytest.mark.parametrize("size", [False, 0.0, -1, "bad"])
def test_empty_refresh_rejects_malformed_size(size: Any) -> None:
    """Do not modify cached metadata when the refreshed size is invalid."""
    connection = Mock()
    data = {"drivewsid": "F", "type": "FILE", "size": 0}
    connection.get_node_data.return_value = {**data, "size": size}
    node = DriveNode(connection, data)
    with pytest.raises(PyiCloudAPIResponseException, match="Invalid refreshed"):
        node.open()
    assert node.data == data
    connection.get_file.assert_not_called()


def test_get_node_data(pyicloud_service_working: PyiCloudService) -> None:
    """Test retrieving node data."""
    drive: DriveService = pyicloud_service_working.drive
    mock_response = {"drivewsid": "test_id", "name": "Test Node"}
    with patch.object(
        drive.session, "post", return_value=Mock(ok=True, json=lambda: [mock_response])
    ) as mock_post:
        node_data = drive.get_node_data("test_id")
        assert node_data == mock_response
        mock_post.assert_called_once_with(
            drive.service_root + "/retrieveItemDetailsInFolders",
            params=drive.params,
            json=[{"drivewsid": "test_id", "partialData": False}],
            allow_redirects=False,
        )


def test_get_file(pyicloud_service_working: PyiCloudService) -> None:
    """Test retrieving a file."""
    drive: DriveService = pyicloud_service_working.drive
    mock_response = {"data_token": {"url": "https://example.com/file"}}
    with patch.object(
        drive.session,
        "get",
        side_effect=[
            Mock(ok=True, json=lambda: mock_response),
            Mock(ok=True, content=b"file content"),
        ],
    ) as mock_get:
        file_response = drive.get_file("file_id")
        assert file_response.content == b"file content"
        mock_get.assert_any_call(
            drive._document_root + f"/ws/{CLOUD_DOCS_ZONE}/download/by_id",
            params={**drive.params, "document_id": "file_id"},
        )
        mock_get.assert_any_call(
            "https://example.com/file", params=drive.params, opaque_content=True
        )


def test_create_folders(pyicloud_service_working: PyiCloudService) -> None:
    """Test creating a folder."""
    drive: DriveService = pyicloud_service_working.drive
    mock_response = {"folders": [{"name": "New Folder"}]}
    with patch.object(
        drive.session, "post", return_value=Mock(ok=True, json=lambda: mock_response)
    ) as mock_post:
        response = drive.create_folders("parent_id", "New Folder")
        assert response == mock_response
        mock_post.assert_called_once_with(
            drive.service_root + "/createFolders",
            params=drive.params,
            headers={CONTENT_TYPE: CONTENT_TYPE_TEXT},
            json=ANY,
        )


def test_delete_items(pyicloud_service_working: PyiCloudService) -> None:
    """Test deleting an item."""
    drive: DriveService = pyicloud_service_working.drive
    mock_response = {"status": "OK"}
    with patch.object(
        drive.session, "post", return_value=Mock(ok=True, json=lambda: mock_response)
    ) as mock_post:
        response = drive.delete_items("node_id", "etag")
        assert response == mock_response
        mock_post.assert_called_once_with(
            drive.service_root + "/deleteItems",
            params=drive.params,
            json={
                "items": [
                    {
                        "drivewsid": "node_id",
                        "etag": "etag",
                        "clientId": drive.params["clientId"],
                    },
                ]
            },
        )


@pytest.mark.parametrize(
    ("method", "args", "endpoint"),
    [
        ("get_node_data", ("node_id",), "/retrieveItemDetailsInFolders"),
        ("create_folders", ("parent_id", "New Folder"), "/createFolders"),
        ("delete_items", ("node_id", "etag"), "/deleteItems"),
    ],
)
def test_timeout_reaches_the_request(
    pyicloud_service_working: PyiCloudService,
    method: str,
    args: tuple[str, ...],
    endpoint: str,
) -> None:
    """A supplied timeout is passed to the request, an unset one is omitted."""
    drive: DriveService = pyicloud_service_working.drive
    with patch.object(
        drive.session, "post", return_value=Mock(ok=True, json=lambda: [{}])
    ) as mock_post:
        getattr(drive, method)(*args, timeout=(1, 2))
        getattr(drive, method)(*args)

    with_timeout, without_timeout = mock_post.call_args_list
    assert with_timeout.args == (drive.service_root + endpoint,)
    assert with_timeout.kwargs["timeout"] == (1, 2)
    assert "timeout" not in without_timeout.kwargs


def test_node_timeout_reaches_the_service() -> None:
    """Listing, folder creation and deletion pass a supplied timeout on."""
    connection = Mock()
    connection.get_node_data.return_value = {"items": []}
    node = DriveNode(connection, {"drivewsid": "node_id", "etag": "etag"})

    assert node.get_children(force=True, timeout=5) == []
    node.mkdir("New Folder", timeout=5)
    node.delete(timeout=5)

    connection.get_node_data.assert_called_once_with("node_id", None, timeout=5)
    connection.create_folders.assert_called_once_with(
        "node_id", "New Folder", timeout=5
    )
    connection.delete_items.assert_called_once_with("node_id", "etag", timeout=5)


def test_node_omits_unset_timeout() -> None:
    """Without a timeout the service is called as before."""
    connection = Mock()
    connection.get_node_data.return_value = {"items": []}
    node = DriveNode(connection, {"drivewsid": "node_id", "etag": "etag"})

    node.get_children(force=True)
    node.mkdir("New Folder")
    node.delete()

    connection.get_node_data.assert_called_once_with("node_id", None)
    connection.create_folders.assert_called_once_with("node_id", "New Folder")
    connection.delete_items.assert_called_once_with("node_id", "etag")


def test_rename_items(pyicloud_service_working: PyiCloudService) -> None:
    """Test renaming an item."""
    drive: DriveService = pyicloud_service_working.drive
    mock_response = {"status": "OK"}
    with patch.object(
        drive.session,
        "post",
        return_value=Mock(ok=True, json=lambda: mock_response),
    ) as mock_post:
        response = drive.rename_items("node_id", "etag", "New Name")
        assert response == mock_response
        mock_post.assert_called_once_with(
            drive.service_root + "/renameItems",
            params=drive.params,
            json={
                "items": [
                    {"drivewsid": "node_id", "etag": "etag", "name": "New Name"},
                ]
            },
        )


def test_move_items_to_trash(pyicloud_service_working: PyiCloudService) -> None:
    """Test moving an item to trash."""
    drive: DriveService = pyicloud_service_working.drive
    mock_response = {"status": "OK"}
    with patch.object(
        drive.session, "post", return_value=Mock(ok=True, json=lambda: mock_response)
    ) as mock_post:
        response = drive.move_items_to_trash("node_id", "etag")
        assert response == mock_response
        mock_post.assert_called_once_with(
            drive.service_root + "/moveItemsToTrash",
            params=drive.params,
            json={
                "items": [
                    {"drivewsid": "node_id", "etag": "etag", "clientId": "node_id"},
                ]
            },
        )


def test_recover_items_from_trash(pyicloud_service_working: PyiCloudService) -> None:
    """Test recovering an item from trash."""
    drive: DriveService = pyicloud_service_working.drive
    mock_response = {"status": "OK"}
    with patch.object(
        drive.session, "post", return_value=Mock(ok=True, json=lambda: mock_response)
    ) as mock_post:
        response = drive.recover_items_from_trash("node_id", "etag")
        assert response == mock_response
        mock_post.assert_called_once_with(
            drive.service_root + "/putBackItemsFromTrash",
            params=drive.params,
            json={
                "items": [
                    {"drivewsid": "node_id", "etag": "etag"},
                ]
            },
        )


def test_delete_forever_from_trash(pyicloud_service_working: PyiCloudService) -> None:
    """Test permanently deleting an item from trash."""
    drive: DriveService = pyicloud_service_working.drive
    mock_response = {"status": "OK"}
    with patch.object(
        drive.session, "post", return_value=Mock(ok=True, json=lambda: mock_response)
    ) as mock_post:
        response = drive.delete_forever_from_trash("node_id", "etag")
        assert response == mock_response
        mock_post.assert_called_once_with(
            drive.service_root + "/deleteItems",
            params=drive.params,
            json={
                "items": [
                    {"drivewsid": "node_id", "etag": "etag"},
                ]
            },
        )


def test_get_upload_contentws_url_success(
    mock_service_with_cookies: PyiCloudService,
) -> None:
    """Test successful retrieval of upload contentWS URL."""
    drive: DriveService = mock_service_with_cookies.drive
    mock_file = Mock()
    mock_file.name = "test_file.txt"
    mock_file.tell = Mock(side_effect=[0, 100, 0])  # Mock file size as 100 bytes

    mock_response = [
        {"document_id": "mock_document_id", "url": "https://example.com/upload"}
    ]
    with (
        patch.object(
            drive.session,
            "post",
            return_value=Mock(ok=True, json=lambda: mock_response),
        ) as mock_post,
        patch("mimetypes.guess_type", return_value=("text/plain", None)),
    ):
        document_id, url = drive._get_upload_contentws_url(mock_file)

        assert document_id == "mock_document_id"
        assert url == "https://example.com/upload"

        mock_post.assert_called_once_with(
            drive._document_root + f"/ws/{CLOUD_DOCS_ZONE}/upload/web",
            params=ANY,
            headers={CONTENT_TYPE: CONTENT_TYPE_TEXT},
            json={
                "filename": "test_file.txt",
                "type": "FILE",
                "content_type": "text/plain",
                "size": 100,
            },
        )


def test_get_upload_contentws_url_no_content_type(
    mock_service_with_cookies: PyiCloudService,
) -> None:
    """Test retrieval of upload contentWS URL when content type is None."""
    drive: DriveService = mock_service_with_cookies.drive
    mock_file = Mock()
    mock_file.name = "test_file.unknown"
    mock_file.tell = Mock(side_effect=[0, 200, 0])  # Mock file size as 200 bytes

    mock_response = [
        {"document_id": "mock_document_id", "url": "https://example.com/upload"}
    ]
    with (
        patch.object(
            drive.session,
            "post",
            return_value=Mock(ok=True, json=lambda: mock_response),
        ) as mock_post,
        patch("mimetypes.guess_type", return_value=(None, None)),
    ):
        document_id, url = drive._get_upload_contentws_url(mock_file)

        assert document_id == "mock_document_id"
        assert url == "https://example.com/upload"

        mock_post.assert_called_once_with(
            drive._document_root + f"/ws/{CLOUD_DOCS_ZONE}/upload/web",
            params=ANY,
            headers={CONTENT_TYPE: CONTENT_TYPE_TEXT},
            json={
                "filename": "test_file.unknown",
                "type": "FILE",
                "content_type": "",
                "size": 200,
            },
        )


def test_get_upload_contentws_url_error_response(
    mock_service_with_cookies: PyiCloudService,
) -> None:
    """Test retrieval of upload contentWS URL with an error response."""
    drive: DriveService = mock_service_with_cookies.drive
    mock_file = Mock()
    mock_file.name = "test_file.txt"
    mock_file.tell = Mock(side_effect=[0, 300, 0])  # Mock file size as 300 bytes

    with (
        patch.object(
            drive.session, "post", return_value=Mock(ok=False, reason="Bad Request")
        ) as mock_post,
        patch("mimetypes.guess_type", return_value=("text/plain", None)),
    ):
        with pytest.raises(PyiCloudAPIResponseException, match="Bad Request"):
            drive._get_upload_contentws_url(mock_file)

        mock_post.assert_called_once_with(
            drive._document_root + f"/ws/{CLOUD_DOCS_ZONE}/upload/web",
            params=ANY,
            headers={CONTENT_TYPE: CONTENT_TYPE_TEXT},
            json={
                "filename": "test_file.txt",
                "type": "FILE",
                "content_type": "text/plain",
                "size": 300,
            },
        )


def test_get_upload_contentws_url_invalid_response_format(
    mock_service_with_cookies: PyiCloudService,
) -> None:
    """Test retrieval of upload contentWS URL with an invalid response format."""
    drive: DriveService = mock_service_with_cookies.drive
    mock_file = Mock()
    mock_file.name = "test_file.txt"
    mock_file.tell = Mock(side_effect=[0, 400, 0])  # Mock file size as 400 bytes

    mock_response: list[Any] = []  # Invalid response format
    with (
        patch.object(
            drive.session,
            "post",
            return_value=Mock(ok=True, json=lambda: mock_response),
        ) as mock_post,
        patch("mimetypes.guess_type", return_value=("text/plain", None)),
    ):
        with pytest.raises(IndexError):
            drive._get_upload_contentws_url(mock_file)

        mock_post.assert_called_once_with(
            drive._document_root + f"/ws/{CLOUD_DOCS_ZONE}/upload/web",
            params=ANY,
            headers={CONTENT_TYPE: CONTENT_TYPE_TEXT},
            json={
                "filename": "test_file.txt",
                "type": "FILE",
                "content_type": "text/plain",
                "size": 400,
            },
        )


def test_send_file_success(mock_service_with_cookies: PyiCloudService) -> None:
    """Test successfully sending a file to iCloud Drive."""
    drive: DriveService = mock_service_with_cookies.drive

    mock_file = Mock()
    mock_file.name = "test_file.txt"
    mock_file.tell = Mock(side_effect=[0, 100, 0])  # Mock file size as 100 bytes

    mock_upload_url_response = [
        {"document_id": "mock_document_id", "url": "https://example.com/upload"}
    ]
    mock_upload_response = {
        "singleFile": {
            "fileChecksum": "mock_checksum",
            "wrappingKey": "mock_key",
            "referenceChecksum": "mock_reference",
            "size": 100,
        }
    }
    mock_update_response = {"status": "OK"}

    with (
        patch.object(
            drive.session,
            "post",
            side_effect=[
                Mock(
                    ok=True, json=lambda: mock_upload_url_response
                ),  # _get_upload_contentws_url
                Mock(ok=True, json=lambda: mock_upload_response),  # Upload file
                Mock(ok=True, json=lambda: mock_update_response),  # _update_contentws
            ],
        ) as mock_post,
        patch("mimetypes.guess_type", return_value=("text/plain", None)),
    ):
        drive.send_file("mock_folder_id", mock_file)

        # Assert _get_upload_contentws_url call
        mock_post.assert_any_call(
            drive._document_root + f"/ws/{CLOUD_DOCS_ZONE}/upload/web",
            params=ANY,
            headers={CONTENT_TYPE: CONTENT_TYPE_TEXT},
            json={
                "filename": "test_file.txt",
                "type": "FILE",
                "content_type": "text/plain",
                "size": 100,
            },
        )

        # Assert file upload call
        mock_post.assert_any_call(
            "https://example.com/upload",
            files={"test_file.txt": mock_file},
        )

        # Assert _update_contentws call
        mock_post.assert_any_call(
            drive._document_root + f"/ws/{CLOUD_DOCS_ZONE}/update/documents",
            params={**drive.params, "token": "768y9u"},
            headers={CONTENT_TYPE: CONTENT_TYPE_TEXT},
            json=ANY,
        )


def test_send_file_upload_error(mock_service_with_cookies: PyiCloudService) -> None:
    """Test sending a file to iCloud Drive with an upload error."""
    drive: DriveService = mock_service_with_cookies.drive
    mock_file = Mock()
    mock_file.name = "test_file.txt"
    mock_file.tell = Mock(side_effect=[0, 100, 0])  # Mock file size as 100 bytes

    mock_upload_url_response = [
        {"document_id": "mock_document_id", "url": "https://example.com/upload"}
    ]

    with (
        patch.object(
            drive.session,
            "post",
            side_effect=[
                Mock(
                    ok=True, json=lambda: mock_upload_url_response
                ),  # _get_upload_contentws_url
                Mock(ok=False, reason="Upload Failed"),  # Upload file
            ],
        ) as mock_post,
        patch("mimetypes.guess_type", return_value=("text/plain", None)),
    ):
        with pytest.raises(PyiCloudAPIResponseException, match="Upload Failed"):
            drive.send_file("mock_folder_id", mock_file)

        # Assert _get_upload_contentws_url call
        mock_post.assert_any_call(
            drive._document_root + f"/ws/{CLOUD_DOCS_ZONE}/upload/web",
            params=ANY,
            headers={CONTENT_TYPE: CONTENT_TYPE_TEXT},
            json={
                "filename": "test_file.txt",
                "type": "FILE",
                "content_type": "text/plain",
                "size": 100,
            },
        )

        # Assert file upload call
        mock_post.assert_any_call(
            "https://example.com/upload",
            files={"test_file.txt": mock_file},
        )


def test_send_file_update_error(mock_service_with_cookies: PyiCloudService) -> None:
    """Test sending a file to iCloud Drive with an update error."""
    drive: DriveService = mock_service_with_cookies.drive
    mock_file = Mock()
    mock_file.name = "test_file.txt"
    mock_file.tell = Mock(side_effect=[0, 100, 0])  # Mock file size as 100 bytes

    mock_upload_url_response = [
        {"document_id": "mock_document_id", "url": "https://example.com/upload"}
    ]
    mock_upload_response = {
        "singleFile": {
            "fileChecksum": "mock_checksum",
            "wrappingKey": "mock_key",
            "referenceChecksum": "mock_reference",
            "size": 100,
        }
    }

    with (
        patch.object(
            drive.session,
            "post",
            side_effect=[
                Mock(
                    ok=True, json=lambda: mock_upload_url_response
                ),  # _get_upload_contentws_url
                Mock(ok=True, json=lambda: mock_upload_response),  # Upload file
                Mock(ok=False, reason="Update Failed"),  # _update_contentws
            ],
        ) as mock_post,
        patch("mimetypes.guess_type", return_value=("text/plain", None)),
    ):
        with pytest.raises(PyiCloudAPIResponseException, match="Update Failed"):
            drive.send_file("mock_folder_id", mock_file)

        # Assert _get_upload_contentws_url call
        mock_post.assert_any_call(
            drive._document_root + f"/ws/{CLOUD_DOCS_ZONE}/upload/web",
            params=ANY,
            headers={CONTENT_TYPE: CONTENT_TYPE_TEXT},
            json={
                "filename": "test_file.txt",
                "type": "FILE",
                "content_type": "text/plain",
                "size": 100,
            },
        )

        # Assert file upload call
        mock_post.assert_any_call(
            "https://example.com/upload",
            files={"test_file.txt": mock_file},
        )

        # Assert _update_contentws call
        mock_post.assert_any_call(
            drive._document_root + f"/ws/{CLOUD_DOCS_ZONE}/update/documents",
            params={**drive.params, "token": "768y9u"},
            headers={CONTENT_TYPE: CONTENT_TYPE_TEXT},
            json=ANY,
        )


def test_get_token_from_cookie_success(
    mock_service_with_cookies: PyiCloudService,
) -> None:
    """Test successful token extraction from cookie."""
    drive: DriveService = mock_service_with_cookies.drive

    # Mock cookie with valid token format
    mock_cookie = Mock()
    mock_cookie.name = COOKIE_APPLE_WEBAUTH_VALIDATE
    mock_cookie.value = "some_prefix;t=valid_token_123:other_data"

    with patch.object(drive.session, "cookies", [mock_cookie]):
        token_data = drive._get_token_from_cookie()
        assert token_data == {"token": "valid_token_123"}


def test_get_token_from_cookie_no_token_cookie(
    mock_service_with_cookies: PyiCloudService,
) -> None:
    """Test token extraction when no token cookie exists."""

    drive: DriveService = mock_service_with_cookies.drive

    # Mock cookie with different name
    mock_cookie = Mock()
    mock_cookie.name = "OTHER_COOKIE"
    mock_cookie.value = "some_value"

    with (
        patch.object(drive.session, "cookies", [mock_cookie]),
        pytest.raises(TokenException, match="Token cookie not found"),
    ):
        drive._get_token_from_cookie()


def test_get_token_from_cookie_empty_value(
    mock_service_with_cookies: PyiCloudService,
) -> None:
    """Test token extraction when cookie has empty value."""

    drive: DriveService = mock_service_with_cookies.drive

    # Mock cookie with correct name but empty value
    mock_cookie = Mock()
    mock_cookie.name = COOKIE_APPLE_WEBAUTH_VALIDATE
    mock_cookie.value = ""

    with (
        patch.object(drive.session, "cookies", [mock_cookie]),
        pytest.raises(TokenException, match="Token cookie not found"),
    ):
        drive._get_token_from_cookie()


def test_get_token_from_cookie_invalid_token_format(
    mock_service_with_cookies: PyiCloudService,
) -> None:
    """Test token extraction when cookie value has invalid token format."""

    drive: DriveService = mock_service_with_cookies.drive

    # Mock cookie with invalid token format
    mock_cookie = Mock()
    mock_cookie.name = COOKIE_APPLE_WEBAUTH_VALIDATE
    mock_cookie.value = "invalid_format_without_token"

    with (
        patch.object(drive.session, "cookies", [mock_cookie]),
        pytest.raises(
            TokenException,
            match="Can't extract token from invalid_format_without_token",
        ),
    ):
        drive._get_token_from_cookie()


def test_get_token_from_cookie_multiple_cookies(
    mock_service_with_cookies: PyiCloudService,
) -> None:
    """Test token extraction with multiple cookies."""
    drive: DriveService = mock_service_with_cookies.drive

    # Mock multiple cookies, only one with valid token
    mock_cookie_1 = Mock()
    mock_cookie_1.name = "OTHER_COOKIE"
    mock_cookie_1.value = "other_value"

    mock_cookie_2 = Mock()
    mock_cookie_2.name = COOKIE_APPLE_WEBAUTH_VALIDATE
    mock_cookie_2.value = "prefix;t=correct_token:suffix"

    mock_cookie_3 = Mock()
    mock_cookie_3.name = "ANOTHER_COOKIE"
    mock_cookie_3.value = "another_value"

    with patch.object(
        drive.session, "cookies", [mock_cookie_1, mock_cookie_2, mock_cookie_3]
    ):
        token_data = drive._get_token_from_cookie()
        assert token_data == {"token": "correct_token"}


def test_get_token_from_cookie_concurrent_modification_safety(
    mock_service_with_cookies: PyiCloudService,
) -> None:
    """Test that cookie copying prevents concurrent modification issues."""
    drive: DriveService = mock_service_with_cookies.drive

    # Mock cookie with valid token
    mock_cookie = Mock()
    mock_cookie.name = COOKIE_APPLE_WEBAUTH_VALIDATE
    mock_cookie.value = "t=thread_safe_token:data"

    # Create a mock cookies object that would simulate concurrent modification
    mock_cookies = [mock_cookie]

    with patch.object(drive.session, "cookies", mock_cookies):
        # This should work without raising "dictionary changed size during iteration"
        token_data = drive._get_token_from_cookie()
        assert token_data == {"token": "thread_safe_token"}
