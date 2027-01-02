# File Storage

[← Back to the documentation index](../index.md)

## Read-only integration routing metadata

`DriveNode.open()` refreshes cached zero-size metadata when `drivewsid` is
available. When the parent ID is known, it refreshes the parent folder's
inventory and requires exactly one matching file with the same download identity.
Apple can reject direct file ID lookups with HTTP 500; nodes without a known
parent retain the direct metadata lookup. Only a successful refresh confirming
the same file and zero size returns an empty response without downloading.
Network and HTTP refresh errors propagate to the caller; empty or invalid
refreshed metadata raises
`PyiCloudAPIResponseException`. Neither case falls back to cached emptiness or
starts a content download. Legacy zero-size nodes without `drivewsid` retain
their cached empty response. `DriveNode.size` returns the integer `0` for an
empty file and `None` if no size is available. Invalid size metadata raises
`PyiCloudAPIResponseException` rather than being interpreted as an empty file.

`DriveService.document_root` exposes the observed document-service endpoint without
making a request or accepting a caller-selected URL. It is read-only and grants no
upload authorization; integrations remain responsible for their own transport policy.

## Ubiquity (legacy service)

You can access documents stored in your iCloud account by using the
`files` property\'s `dir` method:

**NOTE** If you receive a `Account migrated` error, apple has migrated your account to iCloud drive. Please use the `api.drive` API instead.

```pycon
>>> api.files.dir()
['.do-not-delete',
 '.localized',
 'com~apple~Notes',
 'com~apple~Preview',
 'com~apple~mail',
 'com~apple~shoebox',
 'com~apple~system~spotlight'
]
```

You can access children and their children\'s children using the
filename as an index:

```pycon
>>> api.files["com~apple~Notes"]
<Folder: 'com~apple~Notes'>
>>> api.files["com~apple~Notes"].type
'folder'
>>> api.files["com~apple~Notes"].dir()
['Documents']
>>> api.files["com~apple~Notes"]["Documents"].dir()
['Some Document']
>>> api.files["com~apple~Notes"]["Documents"]["Some Document"].name
'Some Document'
>>> api.files["com~apple~Notes"]["Documents"]["Some Document"].modified
datetime.datetime(2012, 9, 13, 2, 26, 17)
>>> api.files["com~apple~Notes"]["Documents"]["Some Document"].size
1308134
>>> api.files["com~apple~Notes"]["Documents"]["Some Document"].type
'file'
```

And when you have a file that you\'d like to download, the `open` method
will return a response object from which you can read the `content`.

```pycon
>>> api.files["com~apple~Notes"]["Documents"]["Some Document"].open().content
'Hello, these are the file contents'
```

Note: the object returned from the above `open` method is a [response
object](http://www.python-requests.org/en/latest/api/#classes) and the
`open` method can accept any parameters you might normally use in a
request using [requests](https://github.com/kennethreitz/requests).

For example, if you know that the file you\'re opening has JSON content:

```pycon
>>> api.files["com~apple~Notes"]["Documents"]["information.json"].open().json()
{'How much we love you': 'lots'}
>>> api.files["com~apple~Notes"]["Documents"]["information.json"].open().json()[
...     "How much we love you"
... ]
'lots'
```

Or, if you\'re downloading a particularly large file, you may want to
use the `stream` keyword argument, and read directly from the raw
response object:

```pycon
>>> download = api.files["com~apple~Notes"]["Documents"]["big_file.zip"].open(stream=True)
>>> with open('downloaded_file.zip', 'wb') as opened_file:
        opened_file.write(download.raw.read())
```

## iCloud Drive

You can access your iCloud Drive using an API identical to the Ubiquity
one described in the previous section, except that it is rooted at
`api.drive`:

```pycon
>>> api.drive.dir()
['Holiday Photos', 'Work Files']
>>> api.drive["Holiday Photos"]["2013"]["Sicily"].dir()
['DSC08116.JPG', 'DSC08117.JPG']

>>> drive_file = api.drive["Holiday Photos"]["2013"]["Sicily"]["DSC08116.JPG"]
>>> drive_file.name
'DSC08116.JPG'
>>> drive_file.date_modified
datetime.datetime(2013, 3, 21, 12, 28, 12) # NB this is UTC
>>> drive_file.size
2021698
>>> drive_file.type
'file'
```

The `open` method returns a low-level response object which supports streaming
and request options. Applications saving a response to disk are responsible for
validating the response and publishing a complete file safely. To download to a
local file using the CLI:

```bash
icloud drive download "/Holiday Photos/2013/Sicily/DSC08116.JPG" --output DSC08116.JPG
```

Drive download token discovery uses the standard iCloud service response handling.
Successful file responses are returned as opaque data, even when they are labelled
as JSON or contain keys such as `error` or `reason`. With `stream=True`, the
ordinary Drive SDK does not read the file body in advance to interpret it as
service metadata. Actual HTTP errors retain the normal session error handling.

A supplied `timeout` applies to both download-token discovery and the content
request. The separate zero-size metadata refresh does not yet inherit this
timeout. Malformed download token metadata raises `PyiCloudAPIResponseException`;
if neither a data nor package URL is available, the existing `KeyError` is raised.

The CLI verifies the full response and byte count before making the file
available at the destination. It uses Drive metadata and, when available, the
HTTP content length; package downloads require their own HTTP content length
because the serialized package size may differ from the logical file size.
Incomplete, oversized, partial, or unverifiable responses fail without
publishing a partial file. Responses with non-identity content encoding are
rejected because the decoded byte count may differ from the HTTP content
length. Conflicting HTTP framing and unsupported transfer encodings are also
rejected. This is a length check, not a cryptographic integrity check.

Existing destinations are preserved by default. To replace a regular file
after a successful download, pass `--overwrite`. Symbolic links and directories
are not accepted as destination files. A temporary file in the same directory
is used for atomic publication; the destination filesystem must support hard
links for the default no-overwrite operation. The published file uses the
temporary file's private permissions, even when replacing an existing file.

To interact with files and directions the `mkdir`, `rename` and `delete`
functions are available for a file or folder:

```python
api.drive["Holiday Photos"].mkdir("2020")
api.drive["Holiday Photos"]["2020"].rename("2020_copy")
api.drive["Holiday Photos"]["2020_copy"].delete()
```

Listing a folder with `get_children`, `mkdir` and `delete` take an optional
`timeout` in seconds, or a `(connect, read)` tuple. There is no timeout by
default, so a request that iCloud never answers waits indefinitely:

```python
folder = api.drive["Holiday Photos"]
folder.get_children(force=True, timeout=(30, 300))
folder.mkdir("2021", timeout=(30, 300))
```

The `upload` method can be used to send a file-like object to the iCloud
Drive:

```python
with open("Vacation.jpeg", "rb") as file_in:
    api.drive["Holiday Photos"].upload(file_in)
```

It is strongly suggested to open file handles as binary rather than text
to prevent decoding errors further down the line.

`upload` loads the whole file into memory and needs a seekable file object. For
large files, or content that is not a local file, use `upload_stream` with an
explicit name and size. It only calls `read(size)` on the source and sends the
content in small chunks:

```python
from pathlib import Path

backup = Path("backup.tar")
size = backup.stat().st_size

with backup.open("rb") as stream:
    api.drive["Backups"].upload_stream(
        stream,
        backup.name,
        size,
        on_progress=lambda sent: print(f"{sent} of {size} bytes"),
        timeout=(30, 300),
    )
```

- `size` must match the content exactly. If the stream is shorter or longer,
  `PyiCloudUploadSizeException` is raised and no file is created.
- Errors raised by the stream or by `on_progress` propagate unchanged and cancel
  the upload.
- `timeout` is passed to each of the three requests and is not a deadline for the
  whole upload. The connect value also limits each write of the content, and the
  read value limits the wait for iCloud's answer. There is no timeout by default.
- Nothing is retried, because the stream cannot be read again. To retry, open a new
  stream. If the connection was lost, list the folder first: the file may already
  exist, and iCloud does not reject a second file with the same name.

You can also interact with files in the `trash`:

```pycon
>>> delete_output = api.drive["Holiday Photos"]["2013"]["Sicily"]["DSC08116.JPG"].delete()
>>> api.drive.trash.dir()
['DSC08116.JPG']

>>> delete_output = api.drive["Holiday Photos"]["2013"]["Sicily"]["DSC08117.JPG"].delete()
>>> api.drive.refresh_trash()
>>> api.drive.trash.dir()
['DSC08116.JPG', 'DSC08117.JPG']
```

You can interact with the `trash` similar to a standard directory, with some restrictions. In addition, files in the `trash` can be recovered back to their original location, or deleted forever:

```pycon
>>> api.drive["Holiday Photos"]["2013"]["Sicily"].dir()
[]

>>> recover_output = api.drive.trash["DSC08116.JPG"].recover()
>>> api.drive["Holiday Photos"]["2013"]["Sicily"].dir()
['DSC08116.JPG']

>>> api.drive.trash.dir()
['DSC08117.JPG']

>>> purge_output = api.drive.trash["DSC08117.JPG"].delete_forever()
>>> api.drive.refresh_trash()
>>> api.drive.trash.dir()
[]
```
