"""
The comic's other images for the matcher's second look.

The halves of a spread first page, then archive pages 1 and 2, each hashed
once per box and only when the matcher asks.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import imagehash

from comicbox.box import Comicbox
from comicbox.config.online.settings import OnlineSettings
from comicbox.formats.base.online.cover_hash import (
    AlternateHash,
    alternate_hashes,
    compute_phash,
    search_hashes,
)
from comicbox.formats.base.online.matcher import OnlineMatcher
from comicbox.formats.base.online.profile import ComicProfile
from tests.const import TEST_FILES_DIR
from tests.unit.test_cover_search_hashes import _noise, _png

if TYPE_CHECKING:
    import pytest

_MULTI_PAGE = TEST_FILES_DIR / "Captain Science #001.cbz"
_ONE_PAGE = TEST_FILES_DIR / "pdf" / "0.pdf"


# ------------------------------------------------------------ the helper


def test_portrait_cover_adds_only_the_pages() -> None:
    """A single cover has no halves; each page is hashed whole, by number."""
    cover = _png(_noise((200, 300)))
    page_2 = _png(_noise((200, 300), seed=4))
    page_3 = _png(_noise((200, 300), seed=5))

    hashes = alternate_hashes(search_hashes(cover), ((1, page_2), (2, page_3)))

    assert hashes == (
        AlternateHash(compute_phash(page_2), "page 2", from_first_page=False),
        AlternateHash(compute_phash(page_3), "page 3", from_first_page=False),
    )


def test_spread_cover_adds_its_halves_first() -> None:
    """Right half, then left half, then the pages; never the whole spread."""
    spread = _noise((600, 400))
    page_2 = _png(_noise((200, 300), seed=4))

    hashes = alternate_hashes(search_hashes(_png(spread)), ((1, page_2),))

    assert [h.label for h in hashes] == ["right half", "left half", "page 2"]
    # The matcher tries the first page's halves before later pages.
    assert [h.from_first_page for h in hashes] == [True, True, False]
    right, left, _ = (h.phash for h in hashes)
    assert right == str(imagehash.phash(spread.crop((300, 0, 600, 400))))
    assert left == str(imagehash.phash(spread.crop((0, 0, 300, 400))))


def test_undecodable_page_is_skipped() -> None:
    """A page that isn't an image is left out, not an error."""
    cover = _png(_noise((200, 300)))
    page_3 = _png(_noise((200, 300), seed=5))

    hashes = alternate_hashes(search_hashes(cover), ((1, b"not an image"), (2, page_3)))

    assert hashes == (
        AlternateHash(compute_phash(page_3), "page 3", from_first_page=False),
    )


def test_no_cover_hashes_and_no_pages_is_empty() -> None:
    """With nothing to compare, there is nothing to look at again."""
    assert alternate_hashes((), ()) == ()


# --------------------------------------------------------------- the box


def test_box_hashes_pages_two_and_three() -> None:
    """A many-page archive adds archive pages 1 and 2, hashed whole."""
    with Comicbox(_MULTI_PAGE) as car:
        hashes = car._local_alternate_cover_hashes()
        pages = [car.get_page_by_index(i, pdf_format="pixmap") for i in (1, 2)]

    assert [h.label for h in hashes] == ["page 2", "page 3"]
    assert not any(h.from_first_page for h in hashes)
    assert [h.phash for h in hashes] == [compute_phash(page) for page in pages if page]


def test_box_one_page_archive_has_no_alternates() -> None:
    """A one-page comic with a portrait cover has nothing else to compare."""
    with Comicbox(_ONE_PAGE) as car:
        assert car._local_alternate_cover_hashes() == ()


def test_box_spread_cover_contributes_its_halves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The halves come from the cover's search hashes, ahead of the pages."""
    spread = _png(_noise((600, 400)))
    with Comicbox(_MULTI_PAGE) as car:
        monkeypatch.setattr(car, "_read_local_cover", lambda: spread)
        hashes = car._local_alternate_cover_hashes()

    assert [(h.label, h.from_first_page) for h in hashes] == [
        ("right half", True),
        ("left half", True),
        ("page 2", False),
        ("page 3", False),
    ]


def test_box_alternates_are_memoized(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pages are read once however often the matcher asks."""
    reads: list[int] = []
    with Comicbox(_MULTI_PAGE) as car:
        original = car._read_local_page

        def counting_read(index: int) -> bytes | None:
            reads.append(index)
            return original(index)

        monkeypatch.setattr(car, "_read_local_page", counting_read)
        first = car._local_alternate_cover_hashes()
        second = car._local_alternate_cover_hashes()

    assert first == second
    assert reads == [1, 2]


def test_box_unreadable_page_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    """A page the archive can't read is left out, not an error."""

    def failing_page(index: int, pdf_format: str = "") -> bytes | None:
        del pdf_format
        reason = f"bad page {index}"
        raise OSError(reason)

    with Comicbox(_MULTI_PAGE) as car:
        monkeypatch.setattr(car, "get_page_by_index", failing_page)
        assert car._local_alternate_cover_hashes() == ()


def test_rank_candidates_passes_the_alternates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lookup hands the matcher the box's alternates, lazily."""
    seen: dict[str, Any] = {}

    def recording_rank(
        _self: OnlineMatcher,
        _profile: ComicProfile,
        candidates: list,
        **kwargs: Any,
    ) -> list:
        seen.update(kwargs)
        return candidates

    monkeypatch.setattr(OnlineMatcher, "rank", recording_rank)
    with Comicbox(_MULTI_PAGE) as car:
        car._rank_candidates(ComicProfile(), "comicvine", [], OnlineSettings())
        provider = seen["alternate_hash_provider"]
        assert provider == car._local_alternate_cover_hashes
        assert car._local_alternate_cover_hashes_value is None
