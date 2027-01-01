"""Local materialization helpers for the Photos sync engine."""

from __future__ import annotations

import base64
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import errno
import json
import logging
import os
from pathlib import Path
import plistlib
import secrets
import stat
import struct
from typing import Any, cast
from xml.etree import ElementTree
import zlib

from .mappers import decode_encrypted_text, record_field_value

LOGGER = logging.getLogger(__name__)
RAW_EXTENSIONS = frozenset({
    ".arw",
    ".cr2",
    ".cr3",
    ".crw",
    ".dng",
    ".nef",
    ".nrf",
    ".nrw",
    ".orf",
    ".pef",
    ".raf",
    ".rw2",
})
PYICLOUD_XMP_TOOLKIT = "pyicloud photos-cloudkit"
RDF_DESCRIPTION = "rdf:Description"
RDF_ABOUT = "rdf:about"
# Canonical IPTC XMP namespace URI (not a network endpoint).
IPTC_EXT_NS = "http://iptc.org/std/Iptc4xmpExt/2008-02-29/"  # noqa: S5332
ExifIfd = dict[int, tuple[int, int, int]]


@dataclass(slots=True)
class PhotoXmpMetadata:
    """Metadata exported into XMP sidecars."""

    toolkit: str
    title: str | None = None
    description: str | None = None
    orientation: int | None = None
    make: str | None = None
    digital_source_type: str | None = None
    keywords: list[str] | None = None
    gps_altitude: float | None = None
    gps_latitude: float | None = None
    gps_longitude: float | None = None
    gps_speed: float | None = None
    gps_timestamp: datetime | None = None
    create_date: datetime | None = None
    rating: int | None = None


def resource_is_raw(resource: Any) -> bool:
    """Return ``True`` when a resource looks like a RAW image."""

    resource_type = (getattr(resource, "type", None) or "").lower()
    if "raw" in resource_type:
        return True
    suffix = Path(getattr(resource, "filename", "")).suffix.lower()
    return suffix in RAW_EXTENSIONS


def apply_align_raw_policy(resources: dict[str, Any], policy: str) -> dict[str, Any]:
    """Return a resource mapping with RAW+JPEG original/alternative aligned."""

    aligned = dict(resources)
    if policy == "as-is":
        return aligned

    original = aligned.get("original")
    alternative = aligned.get("alternative")
    if original is None or alternative is None:
        return aligned

    original_is_raw = resource_is_raw(original)
    alternative_is_raw = resource_is_raw(alternative)
    if (
        policy == "original"
        and alternative_is_raw
        and not original_is_raw
        or policy == "alternative"
        and original_is_raw
        and not alternative_is_raw
    ):
        aligned["original"], aligned["alternative"] = alternative, original
    return aligned


def set_exif_datetime_if_missing(
    path: Path, taken_at: datetime, *, strict: bool = False
) -> None:
    """Write EXIF created timestamps for JPEGs that do not have them yet.

    With ``strict=True``, read, EXIF parse, insertion and write failures are
    raised instead of being logged and ignored.
    """

    if path.suffix.lower() not in {".jpg", ".jpeg"}:
        return
    try:
        data = path.read_bytes()
    except OSError:
        if strict:
            raise
        LOGGER.debug("Failed to read %s for EXIF update", path)
        return

    exif_payload, segments_valid = _jpeg_exif_status(data)
    exif_ifd_tables = (
        _parse_exif_ifd_tables(exif_payload) if exif_payload is not None else None
    )
    if strict and (
        not segments_valid or (exif_payload is not None and exif_ifd_tables is None)
    ):
        raise OSError("Unable to parse EXIF timestamp")

    if _jpeg_has_exif_datetime(data):
        return

    updated = _insert_exif_datetime_segment(
        jpeg_bytes=data,
        timestamp=taken_at.strftime("%Y:%m:%d %H:%M:%S"),
    )
    if updated is None:
        LOGGER.debug("Failed to update EXIF datetime on %s", path)
        return

    try:
        path.write_bytes(updated)  # noqa: S2083 - path validated by callers
    except OSError:
        if strict:
            raise
        LOGGER.debug("Failed to write %s after EXIF update", path)


def _missing_xmp_fields(record: Any, metadata: PhotoXmpMetadata) -> bool:
    """A missing decoded value is safe only when the source was absent."""
    fields = {
        "captionEnc": metadata.title,
        "extendedDescEnc": metadata.description,
        "keywordsEnc": metadata.keywords,
        "adjustmentSimpleDataEnc": metadata.orientation,
        "assetDate": metadata.create_date,
        "locationEnc": metadata.gps_latitude,
    }
    if any(
        value is None and record_field_value(record, key) is not None
        for key, value in fields.items()
    ):
        return True
    return (
        record_field_value(record, "locationEnc") is not None
        and metadata.gps_longitude is None
    )


def verified_xmp_sidecar(path: Path, asset_record: Any) -> bool:
    """Require the current export without parsing arbitrary local XML."""
    sidecar = path.with_name(f"{path.name}.xmp")
    try:
        metadata = build_xmp_metadata(asset_record)
        if metadata is None or _missing_xmp_fields(asset_record, metadata):
            return False
        expected = _xmp_bytes(metadata)
        # Serialization alone can leave invalid XML control characters.
        ElementTree.fromstring(expected)
        before = sidecar.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_size != len(expected):
            return False
        # Verify the actual opened file, not just its path. Non-blocking open
        # also prevents a substituted FIFO from hanging verification.
        with os.fdopen(
            os.open(
                sidecar,
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0),
            ),
            "rb",
        ) as handle:
            if not _same_sidecar_snapshot(before, os.fstat(handle.fileno())):
                return False
            if handle.read(len(expected) + 1) != expected:
                return False
            if not _same_sidecar_snapshot(before, os.fstat(handle.fileno())):
                return False
        return _same_sidecar_snapshot(before, sidecar.lstat())
    except (OSError, ValueError, OverflowError, ElementTree.ParseError):
        return False


def _same_sidecar_snapshot(before: os.stat_result, after: os.stat_result) -> bool:
    """Compare the verified file identity and revision at each read boundary."""
    return (
        stat.S_ISREG(after.st_mode)
        and os.path.samestat(before, after)
        and before.st_size == after.st_size
        and before.st_mtime_ns == after.st_mtime_ns
        and before.st_ctime_ns == after.st_ctime_ns
    )


def _xmp_bytes(metadata: PhotoXmpMetadata) -> bytes:
    data: bytes = ElementTree.tostring(
        _render_xmp_xml(metadata), encoding="utf-8", xml_declaration=True
    )
    return data


def write_xmp_sidecar(
    *,
    path: Path,
    asset_record: Any,
    dry_run: bool,
) -> None:
    """Write a generated XMP sidecar only if the destination is unoccupied."""

    metadata = build_xmp_metadata(asset_record)
    if metadata is None:
        return

    sidecar_path = path.with_name(f"{path.name}.xmp")
    if dry_run or sidecar_path.exists() or sidecar_path.is_symlink():
        return

    data = _xmp_bytes(metadata)
    fd, temporary = _create_temporary_xmp(path.parent)
    try:
        _write_exclusive_fd(fd, data)
        try:
            os.link(temporary, sidecar_path)
        except FileExistsError:
            # Another writer created a sidecar after the initial check.
            return
        except OSError as exc:
            if exc.errno not in {
                errno.EPERM,
                errno.EOPNOTSUPP,
                errno.ENOTSUP,
                errno.ENOSYS,
                errno.EACCES,
            }:
                raise
            # Filesystems without hard-link support (e.g. exFAT, some network
            # mounts): exclusive creation still refuses occupied paths.
            _write_exclusive_path(sidecar_path, data)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary)


def _create_temporary_xmp(directory: Path) -> tuple[int, Path]:
    """Create a staged temp file with normal umask-derived permissions."""

    candidate = directory / f".pyicloud-xmp-{secrets.token_hex(16)}"
    fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    return fd, candidate


def _write_exclusive_fd(fd: int, data: bytes) -> None:
    """Write and flush staged sidecar content through an open descriptor."""

    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _write_exclusive_path(path: Path, data: bytes) -> None:
    """Publish a sidecar only when the destination does not exist."""

    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    except FileExistsError:
        # Another writer created a sidecar after the initial check.
        return
    identity = os.fstat(fd)
    try:
        _write_exclusive_fd(fd, data)
    except BaseException:
        with suppress(OSError):
            current = os.stat(path, follow_symlinks=False)
            if (current.st_dev, current.st_ino) == (
                identity.st_dev,
                identity.st_ino,
            ):
                os.unlink(path)
        raise


def build_xmp_metadata(asset_record: Any) -> PhotoXmpMetadata | None:
    """Build an XMP metadata payload from a CloudKit asset record."""

    if asset_record is None:
        return None

    title = decode_encrypted_text(asset_record, "captionEnc")
    description = decode_encrypted_text(asset_record, "extendedDescEnc")
    orientation = _extract_orientation(asset_record)
    keywords = _extract_keywords(asset_record)
    location = _extract_location(asset_record)
    create_date = _extract_create_date(asset_record)
    rating = _extract_rating(asset_record)
    asset_subtype = record_field_value(asset_record, "assetSubtypeV2")
    make = "Screenshot" if asset_subtype == 3 else None
    digital_source_type = "screenCapture" if asset_subtype == 3 else None

    return PhotoXmpMetadata(
        toolkit=PYICLOUD_XMP_TOOLKIT,
        title=title,
        description=description,
        orientation=orientation,
        make=make,
        digital_source_type=digital_source_type,
        keywords=keywords,
        gps_altitude=location.get("altitude"),
        gps_latitude=location.get("latitude"),
        gps_longitude=location.get("longitude"),
        gps_speed=location.get("speed"),
        gps_timestamp=location.get("timestamp"),
        create_date=create_date,
        rating=rating,
    )


def _decode_field_bytes(record: Any, field_name: str) -> bytes | None:
    value = record_field_value(record, field_name)
    if value is None:
        return None
    if isinstance(value, bytes):
        raw = value
    elif isinstance(value, str):
        raw = value.encode("ascii")
    else:
        return None
    try:
        return base64.b64decode(raw)
    except Exception:
        return raw


def _extract_orientation(asset_record: Any) -> int | None:
    raw = _decode_field_bytes(asset_record, "adjustmentSimpleDataEnc")
    if not raw or raw.startswith((b"crdt", b"bplist00")):
        return None
    try:
        adjustments = json.loads(zlib.decompress(raw, -zlib.MAX_WBITS))
    except Exception:
        return None
    metadata = adjustments.get("metadata")
    if not isinstance(metadata, dict):
        return None
    orientation = metadata.get("orientation")
    return orientation if isinstance(orientation, int) else None


def _extract_keywords(asset_record: Any) -> list[str] | None:
    raw = _decode_field_bytes(asset_record, "keywordsEnc")
    if not raw:
        return None
    try:
        value = plistlib.loads(raw)
    except Exception:
        return None
    if not isinstance(value, list):
        return None
    return [str(item) for item in value]


def _extract_location(asset_record: Any) -> dict[str, Any]:
    raw = _decode_field_bytes(asset_record, "locationEnc")
    if not raw:
        return {}
    try:
        location = plistlib.loads(raw)
    except Exception:
        return {}
    if not isinstance(location, dict):
        return {}
    timestamp = location.get("timestamp")
    if timestamp is not None and not isinstance(timestamp, datetime):
        timestamp = None
    return {
        "altitude": _maybe_float(location.get("alt")),
        "latitude": _maybe_float(location.get("lat")),
        "longitude": _maybe_float(location.get("lon")),
        "speed": _maybe_float(location.get("speed")),
        "timestamp": timestamp,
    }


def _extract_create_date(asset_record: Any) -> datetime | None:
    asset_date = record_field_value(asset_record, "assetDate")
    if isinstance(asset_date, datetime):
        return asset_date
    if not isinstance(asset_date, (int, float)):
        return None
    offset = record_field_value(asset_record, "timeZoneOffset")
    offset_seconds = int(offset) if isinstance(offset, (int, float)) else 0
    return datetime.fromtimestamp(
        asset_date / 1000.0,
        tz=timezone(timedelta(seconds=offset_seconds)),
    )


def _extract_rating(asset_record: Any) -> int | None:
    if record_field_value(asset_record, "isHidden") == 1:
        return -1
    if record_field_value(asset_record, "isDeleted") == 1:
        return -1
    if record_field_value(asset_record, "isFavorite") == 1:
        return 5
    return None


def _maybe_float(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _render_xmp_xml(metadata: PhotoXmpMetadata) -> ElementTree.Element:  # noqa: S3776
    xml_doc = ElementTree.Element(
        "x:xmpmeta",
        {"xmlns:x": "adobe:ns:meta/", "x:xmptk": metadata.toolkit},
    )
    rdf = ElementTree.SubElement(
        xml_doc,
        "rdf:RDF",
        {"xmlns:rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#"},
    )

    description_dc = ElementTree.Element(
        RDF_DESCRIPTION,
        {
            RDF_ABOUT: "",
            "xmlns:dc": "http://purl.org/dc/elements/1.1/",
        },
    )
    description_exif = ElementTree.Element(
        RDF_DESCRIPTION,
        {
            RDF_ABOUT: "",
            "xmlns:exif": "http://ns.adobe.com/exif/1.0/",
        },
    )
    description_iptc = ElementTree.Element(
        RDF_DESCRIPTION,
        {
            RDF_ABOUT: "",
            "xmlns:Iptc4xmpExt": IPTC_EXT_NS,
        },
    )
    description_photoshop = ElementTree.Element(
        RDF_DESCRIPTION,
        {
            RDF_ABOUT: "",
            "xmlns:photoshop": "http://ns.adobe.com/photoshop/1.0/",
        },
    )
    description_tiff = ElementTree.Element(
        RDF_DESCRIPTION,
        {
            RDF_ABOUT: "",
            "xmlns:tiff": "http://ns.adobe.com/tiff/1.0/",
        },
    )
    description_xmp = ElementTree.Element(
        RDF_DESCRIPTION,
        {
            RDF_ABOUT: "",
            "xmlns:xmp": "http://ns.adobe.com/xap/1.0/",
        },
    )

    if metadata.title:
        ElementTree.SubElement(description_dc, "dc:title").text = metadata.title
    if metadata.description:
        ElementTree.SubElement(
            description_dc, "dc:description"
        ).text = metadata.description
    if metadata.keywords:
        subject = ElementTree.SubElement(description_dc, "dc:subject")
        seq = ElementTree.SubElement(subject, "rdf:Seq")
        for keyword in metadata.keywords:
            ElementTree.SubElement(seq, "rdf:li").text = keyword

    if metadata.orientation is not None:
        ElementTree.SubElement(description_tiff, "tiff:Orientation").text = str(
            metadata.orientation
        )
    if metadata.make:
        ElementTree.SubElement(description_tiff, "tiff:Make").text = metadata.make
    if metadata.digital_source_type:
        ElementTree.SubElement(
            description_iptc,
            "Iptc4xmpExt:DigitalSourceType",
        ).text = metadata.digital_source_type

    if metadata.gps_altitude is not None:
        ElementTree.SubElement(description_exif, "exif:GPSAltitude").text = str(
            metadata.gps_altitude
        )
    if metadata.gps_latitude is not None:
        ElementTree.SubElement(description_exif, "exif:GPSLatitude").text = str(
            metadata.gps_latitude
        )
    if metadata.gps_longitude is not None:
        ElementTree.SubElement(description_exif, "exif:GPSLongitude").text = str(
            metadata.gps_longitude
        )
    if metadata.gps_speed is not None:
        ElementTree.SubElement(description_exif, "exif:GPSSpeed").text = str(
            metadata.gps_speed
        )
    if metadata.gps_timestamp is not None:
        ElementTree.SubElement(
            description_exif, "exif:GPSTimeStamp"
        ).text = metadata.gps_timestamp.strftime("%Y-%m-%dT%H:%M:%S%z")

    if metadata.create_date is not None:
        timestamp = metadata.create_date.strftime("%Y-%m-%dT%H:%M:%S%z")
        ElementTree.SubElement(description_xmp, "xmp:CreateDate").text = timestamp
        ElementTree.SubElement(
            description_photoshop,
            "photoshop:DateCreated",
        ).text = timestamp

    if metadata.rating is not None:
        ElementTree.SubElement(description_xmp, "xmp:Rating").text = str(
            metadata.rating
        )

    for description in (
        description_dc,
        description_exif,
        description_iptc,
        description_photoshop,
        description_tiff,
        description_xmp,
    ):
        if len(list(description)) > 0:
            rdf.append(description)

    return xml_doc


def _jpeg_has_exif_datetime(jpeg_bytes: bytes) -> bool:
    exif_payload = _extract_exif_payload(jpeg_bytes)
    if exif_payload is None:
        return False
    exif_ifd_tables = _parse_exif_ifd_tables(exif_payload)
    return exif_ifd_tables is not None and _has_exif_datetime(
        exif_payload, exif_ifd_tables
    )


def _has_exif_datetime(
    exif_payload: bytes,
    exif_ifd_tables: tuple[ExifIfd, ExifIfd | None],
) -> bool:
    ifd0, exif_ifd = exif_ifd_tables
    if any(_read_ascii_tag(exif_payload, ifd0, tag) for tag in (0x0132,)):
        return True
    return exif_ifd is not None and any(
        _read_ascii_tag(exif_payload, exif_ifd, tag) for tag in (0x9003, 0x9004)
    )


def _jpeg_exif_status(jpeg_bytes: bytes) -> tuple[bytes | None, bool]:
    """Return the first Exif payload and whether the JPEG markers are valid."""

    if len(jpeg_bytes) < 4 or jpeg_bytes[:2] != b"\xff\xd8":
        return None, False

    index = 2
    while index + 2 <= len(jpeg_bytes):
        if jpeg_bytes[index] != 0xFF:
            return None, False
        marker = jpeg_bytes[index + 1]
        if marker == 0xD9:
            return None, True
        segment = _jpeg_segment_bounds(jpeg_bytes, index)
        if segment is None:
            return None, False
        payload_start, payload_end = segment
        if marker == 0xDA:
            return None, True
        if (
            marker == 0xE1
            and jpeg_bytes[payload_start : payload_start + 6] == b"Exif\x00\x00"
        ):
            return jpeg_bytes[payload_start + 6 : payload_end], True
        index = payload_end
    return None, False


def _jpeg_segment_bounds(jpeg_bytes: bytes, index: int) -> tuple[int, int] | None:
    if index + 4 > len(jpeg_bytes):
        return None
    segment_length = struct.unpack(">H", jpeg_bytes[index + 2 : index + 4])[0]
    if segment_length < 2 or index + 2 + segment_length > len(jpeg_bytes):
        return None
    return index + 4, index + 2 + segment_length


def _extract_exif_payload(jpeg_bytes: bytes) -> bytes | None:
    exif_payload, _ = _jpeg_exif_status(jpeg_bytes)
    return exif_payload


def _parse_exif_ifd_tables(
    exif_payload: bytes,
) -> tuple[ExifIfd, ExifIfd | None] | None:
    byte_order = _tiff_byte_order(exif_payload)
    if byte_order is None:
        return None
    ifd0_offset = _read_uint32(exif_payload, 4, byte_order)
    if ifd0_offset is None:
        return None
    parsed = _parse_tiff_ifd(exif_payload, ifd0_offset)
    if parsed is None:
        return None
    _, ifd0 = parsed
    if _read_ascii_tag(exif_payload, ifd0, 0x0132):
        return ifd0, None
    exif_ifd_offset = _read_long_tag(exif_payload, ifd0, 0x8769)
    if exif_ifd_offset is None:
        return ifd0, None
    parsed_exif = _parse_tiff_ifd(exif_payload, exif_ifd_offset)
    if parsed_exif is None:
        return None
    return ifd0, parsed_exif[1]


def _tiff_byte_order(exif_payload: bytes) -> bytes | None:
    if len(exif_payload) < 2:
        return None
    if exif_payload[:2] == b"II":
        return b"<"
    if exif_payload[:2] == b"MM":
        return b">"
    return None


def _insert_exif_datetime_segment(*, jpeg_bytes: bytes, timestamp: str) -> bytes | None:
    if len(jpeg_bytes) < 2 or jpeg_bytes[:2] != b"\xff\xd8":
        return None

    ascii_timestamp = timestamp.encode("ascii") + b"\x00"
    tiff = _build_exif_tiff(ascii_timestamp)
    payload = b"Exif\x00\x00" + tiff
    segment = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    return jpeg_bytes[:2] + segment + jpeg_bytes[2:]


def _build_exif_tiff(ascii_timestamp: bytes) -> bytes:
    byte_order = b"II"
    tiff_header = byte_order + struct.pack("<H", 42) + struct.pack("<I", 8)

    ifd0_offset = 8
    ifd0_size = 2 + (2 * 12) + 4
    ifd0_data_offset = ifd0_offset + ifd0_size
    exif_ifd_offset = ifd0_data_offset + len(ascii_timestamp)
    exif_ifd_size = 2 + (2 * 12) + 4
    exif_data_offset = exif_ifd_offset + exif_ifd_size
    digitized_offset = exif_data_offset + len(ascii_timestamp)

    ifd0 = [
        _pack_ascii_entry(0x0132, len(ascii_timestamp), ifd0_data_offset),
        _pack_long_entry(0x8769, exif_ifd_offset),
    ]
    exif_ifd = [
        _pack_ascii_entry(0x9003, len(ascii_timestamp), exif_data_offset),
        _pack_ascii_entry(0x9004, len(ascii_timestamp), digitized_offset),
    ]

    return (
        tiff_header
        + struct.pack("<H", len(ifd0))
        + b"".join(ifd0)
        + struct.pack("<I", 0)
        + ascii_timestamp
        + struct.pack("<H", len(exif_ifd))
        + b"".join(exif_ifd)
        + struct.pack("<I", 0)
        + ascii_timestamp
        + ascii_timestamp
    )


def _pack_ascii_entry(tag: int, count: int, offset: int) -> bytes:
    return struct.pack("<HHI", tag, 2, count) + struct.pack("<I", offset)


def _pack_long_entry(tag: int, value: int) -> bytes:
    return struct.pack("<HHI", tag, 4, 1) + struct.pack("<I", value)


def _parse_tiff_ifd(
    exif_payload: bytes, offset: int
) -> tuple[bytes, dict[int, tuple[int, int, int]]] | None:
    if len(exif_payload) < 8 or offset + 2 > len(exif_payload):
        return None
    byte_order = exif_payload[:2]
    if byte_order == b"II":
        fmt = b"<"
    elif byte_order == b"MM":
        fmt = b">"
    else:
        return None

    count = _read_uint16(exif_payload, offset, fmt)
    if count is None:
        return None
    entries: dict[int, tuple[int, int, int]] = {}
    entry_offset = offset + 2
    for _ in range(count):
        if entry_offset + 12 > len(exif_payload):
            return None
        tag = _read_uint16(exif_payload, entry_offset, fmt)
        field_type = _read_uint16(exif_payload, entry_offset + 2, fmt)
        item_count = _read_uint32(exif_payload, entry_offset + 4, fmt)
        value_offset = _read_uint32(exif_payload, entry_offset + 8, fmt)
        if (
            tag is None
            or field_type is None
            or item_count is None
            or value_offset is None
        ):
            return None
        entries[int(tag)] = (int(field_type), int(item_count), int(value_offset))
        entry_offset += 12
    return fmt, entries


def _read_ascii_tag(
    exif_payload: bytes, ifd: dict[int, tuple[int, int, int]], tag: int
) -> str | None:
    entry = ifd.get(tag)
    if entry is None:
        return None
    field_type, count, value_offset = entry
    if field_type != 2 or count < 1:
        return None
    if count <= 4:
        raw = struct.pack("<I", value_offset)[:count]
    elif value_offset + count <= len(exif_payload):
        raw = exif_payload[value_offset : value_offset + count]
    else:
        return None
    return raw.rstrip(b"\x00").decode("ascii", errors="ignore") or None


def _read_long_tag(
    _exif_payload: bytes, ifd: dict[int, tuple[int, int, int]], tag: int
) -> int | None:
    entry = ifd.get(tag)
    if entry is None:
        return None
    field_type, count, value_offset = entry
    if field_type != 4 or count != 1:
        return None
    return value_offset


def _read_uint16(data: bytes, offset: int, fmt: bytes) -> int | None:
    if offset + 2 > len(data):
        return None
    return cast(int, struct.unpack(f"{fmt.decode()}H", data[offset : offset + 2])[0])


def _read_uint32(data: bytes, offset: int, fmt: bytes) -> int | None:
    if offset + 4 > len(data):
        return None
    return cast(int, struct.unpack(f"{fmt.decode()}I", data[offset : offset + 4])[0])
