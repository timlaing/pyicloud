"""Tests for capture-date range queries on Photos albums."""

from __future__ import annotations

# The fakes drive the album's private paging seams on purpose.
# pylint: disable=protected-access
from collections.abc import Generator
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from pyicloud.services.photos.constants import DirectionEnum, ListTypeEnum
from pyicloud.services.photos.service import (
    BasePhotoAlbum,
    BasePhotoLibrary,
    _date_bound_utc,
    _in_date_range,
)

UTC = timezone.utc


def _photo(photo_id: str, day: int) -> Any:
    """Return a fake photo captured at noon UTC on December ``day`` 2024."""

    return SimpleNamespace(
        id=photo_id, asset_date=datetime(2024, 12, day, 12, tzinfo=UTC)
    )


class _RankedAlbum(BasePhotoAlbum):
    """Album backed by an in-memory index, counting the page requests it serves."""

    def __init__(
        self,
        library: Any,
        ranks: list[Any],
        *,
        list_type: ListTypeEnum = ListTypeEnum.DEFAULT,
        page_size: int = 2,
        count: int | None = None,
    ) -> None:
        super().__init__(
            library=library,
            name="Ranked",
            list_type=list_type,
            direction=DirectionEnum.ASCENDING,
            page_size=page_size,
        )
        self._ranks = ranks
        self._count = len(ranks) if count is None else count
        self.requests: list[tuple[int, int]] = []

    @property
    def fullname(self) -> str:
        """Return the album full name."""

        return "Ranked"

    @property
    def id(self) -> str:
        """Return the album identifier."""

        return "ranked"

    def _get_len(self) -> int:
        """Return the configured index length."""

        return self._count

    def _get_photos_at(
        self, index: int, direction: DirectionEnum, page_size: int
    ) -> Generator[Any]:
        """Yield up to ``page_size`` photos from rank ``index``."""

        assert direction == DirectionEnum.ASCENDING
        self.requests.append((index, page_size))
        start = max(0, index)
        yield from self._ranks[start : start + page_size]


NEWEST_FIRST = [_photo(f"p{day}", day) for day in range(20, 0, -1)]


def _ids(photos: Any) -> list[str]:
    return [photo.id for photo in photos]


def test_date_bound_utc_accepts_dates_and_datetimes() -> None:
    """Dates mean local midnight, naive datetimes local time, aware ones as given."""

    assert _date_bound_utc(None) is None
    aware = datetime(2024, 12, 25, 8, tzinfo=timezone(timedelta(hours=-5)))
    assert _date_bound_utc(aware) == datetime(2024, 12, 25, 13, tzinfo=UTC)
    naive = datetime(2024, 12, 25, 8)
    assert _date_bound_utc(naive) == naive.astimezone().astimezone(UTC)
    local_midnight = datetime(2024, 12, 25).astimezone()
    assert _date_bound_utc(date(2024, 12, 25)) == local_midnight.astimezone(UTC)


def test_date_bound_utc_clamps_unrepresentable_utc_conversions() -> None:
    """Bounds outside the UTC range are clamped rather than raising OverflowError."""

    negative_offset = timezone(timedelta(hours=-5))
    positive_offset = timezone(timedelta(hours=5))
    assert _date_bound_utc(datetime.max.replace(tzinfo=negative_offset)) == (
        datetime.max.replace(tzinfo=UTC)
    )
    assert _date_bound_utc(datetime.min.replace(tzinfo=positive_offset)) == (
        datetime.min.replace(tzinfo=UTC)
    )


def test_in_date_range_is_half_open() -> None:
    """The lower bound is inclusive and the upper bound exclusive."""

    lower = datetime(2024, 12, 1, tzinfo=UTC)
    upper = datetime(2024, 12, 2, tzinfo=UTC)
    assert _in_date_range(lower, lower, upper)
    assert not _in_date_range(upper, lower, upper)
    assert _in_date_range(upper, None, None)


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        (
            datetime(2024, 12, 5, tzinfo=UTC),
            datetime(2024, 12, 8, tzinfo=UTC),
            ["p7", "p6", "p5"],
        ),
        (None, datetime(2024, 12, 3, tzinfo=UTC), ["p2", "p1"]),
        (datetime(2024, 12, 19, tzinfo=UTC), None, ["p20", "p19"]),
        (
            datetime(2024, 12, 30, tzinfo=UTC),
            datetime(2024, 12, 31, tzinfo=UTC),
            [],
        ),
    ],
)
def test_photos_between_newest_first_index(
    mock_photo_library: BasePhotoLibrary,
    start: datetime | None,
    end: datetime | None,
    expected: list[str],
) -> None:
    """A newest-first capture-date index yields exactly the photos in range."""

    album = _RankedAlbum(mock_photo_library, NEWEST_FIRST)
    assert _ids(album.photos_between(start, end)) == expected


def test_photos_between_oldest_first_index(
    mock_photo_library: BasePhotoLibrary,
) -> None:
    """The binary search also handles an index sorted oldest first."""

    album = _RankedAlbum(mock_photo_library, list(reversed(NEWEST_FIRST)))
    start = datetime(2024, 12, 5, tzinfo=UTC)
    end = datetime(2024, 12, 8, tzinfo=UTC)
    assert _ids(album.photos_between(start, end)) == ["p5", "p6", "p7"]
    assert _ids(album.photos_between(None, datetime(2024, 12, 3, tzinfo=UTC))) == [
        "p1",
        "p2",
    ]


def test_photos_between_uses_a_binary_search(
    mock_photo_library: BasePhotoLibrary,
) -> None:
    """A narrow range in a large index costs a logarithmic number of requests."""

    november = datetime(2024, 11, 1, tzinfo=UTC)
    ranks = [_photo(f"new{rank}", 2) for rank in range(500)]
    ranks += [_photo("target", 1)]
    ranks += [
        SimpleNamespace(id=f"old{rank}", asset_date=november) for rank in range(499)
    ]
    album = _RankedAlbum(mock_photo_library, ranks, page_size=2)
    start = datetime(2024, 12, 1, tzinfo=UTC)
    end = datetime(2024, 12, 2, tzinfo=UTC)
    assert _ids(album.photos_between(start, end)) == ["target"]
    assert len(album.requests) < 20


def test_photos_between_skips_duplicates_across_pages(
    mock_photo_library: BasePhotoLibrary,
) -> None:
    """A photo repeated across page boundaries is yielded once."""

    ranks = [_photo("p3", 3), _photo("p2", 2), _photo("p2", 2), _photo("p1", 1)]
    album = _RankedAlbum(mock_photo_library, ranks)
    assert _ids(album.photos_between(None, None)) == ["p3", "p2", "p1"]


def test_photos_between_stops_on_an_empty_page(
    mock_photo_library: BasePhotoLibrary,
) -> None:
    """A stale count larger than the served index falls back to a scan."""

    album = _RankedAlbum(mock_photo_library, NEWEST_FIRST[:3], count=10)
    assert _ids(album.photos_between(None, None)) == ["p20", "p19", "p18"]


def test_photos_between_returns_nothing_for_an_empty_range(
    mock_photo_library: BasePhotoLibrary,
) -> None:
    """A range whose start is not before its end makes no request."""

    album = _RankedAlbum(mock_photo_library, NEWEST_FIRST)
    day = datetime(2024, 12, 5, tzinfo=UTC)
    assert not list(album.photos_between(day, day))
    assert not album.requests


def test_photos_between_with_unreadable_endpoints(
    mock_photo_library: BasePhotoLibrary,
) -> None:
    """An empty index served behind a stale count yields nothing."""

    album = _RankedAlbum(mock_photo_library, [], count=5)
    assert not list(album.photos_between(None, None))


def test_photos_between_single_photo(mock_photo_library: BasePhotoLibrary) -> None:
    """A one-photo index needs no second endpoint lookup."""

    album = _RankedAlbum(mock_photo_library, [_photo("only", 4)])
    assert _ids(album.photos_between(None, None)) == ["only"]


@pytest.mark.parametrize(
    ("list_type", "count"),
    [(ListTypeEnum.ADDED, None), (ListTypeEnum.DEFAULT, 0)],
)
def test_photos_between_falls_back_to_a_filtered_scan(
    mock_photo_library: BasePhotoLibrary,
    list_type: ListTypeEnum,
    count: int | None,
) -> None:
    """Indexes not sorted by capture date, or without a count, are scanned."""

    shuffled = [_photo("p2", 2), _photo("p9", 9), _photo("p5", 5)]
    album = _RankedAlbum(mock_photo_library, shuffled, list_type=list_type, count=count)
    start = datetime(2024, 12, 2, tzinfo=UTC)
    end = datetime(2024, 12, 6, tzinfo=UTC)
    assert _ids(album.photos_between(start, end)) == ["p2", "p5"]


class _GappedAlbum(_RankedAlbum):
    """Album whose scan pages run dry before the index count says they should."""

    def _get_photos_at(
        self, index: int, direction: DirectionEnum, page_size: int
    ) -> Generator[Any]:
        """Serve single-rank lookups but no scan page past the first one."""

        if page_size > 1 and index > 0:
            self.requests.append((index, page_size))
            return
        yield from super()._get_photos_at(index, direction, page_size)


def test_photos_between_stops_when_a_scan_page_is_empty(
    mock_photo_library: BasePhotoLibrary,
) -> None:
    """An empty scan page ends the range even if the count promised more."""

    album = _GappedAlbum(mock_photo_library, NEWEST_FIRST)
    assert _ids(album.photos_between(None, None)) == ["p20", "p19"]
