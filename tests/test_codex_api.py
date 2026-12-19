"""Test the API surface that Codex uses."""

from argparse import Namespace
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from comicbox.box import Comicbox
from comicbox.config import get_config
from comicbox.enums.comicinfo import ComicInfoPageTypeEnum
from comicbox.formats.comicbox.schema import ComicboxSchemaMixin
from comicbox.merge import AdditiveMerger
from comicbox.version import VERSION
from tests.const import (
    CB7_SOURCE_PATH,
    CIX_CBI_CBR_SOURCE_PATH,
    CIX_CBT_SOURCE_PATH,
    CIX_CBZ_SOURCE_PATH,
    PDF_SOURCE_PATH,
    TEST_DATETIME,
    TEST_FILES_DIR,
    TEST_METADATA_DIR,
    TEST_READ_NOTES,
)
from tests.util import assert_diff
from tests.util.pdf import assert_same_pdf_pages

CONFIG = get_config(
    Namespace(
        comicbox=Namespace(
            print=Namespace(phases="sc"),
            compute=Namespace(page_count=False),
        )
    )
)


@dataclass
class Fixture:
    """Test results."""

    path: Path
    page_count: int
    metadata: MappingProxyType
    files_path: str
    cover_path: str
    cover_path_list: tuple[str, ...]


TEMPLATE_MD = MappingProxyType(
    {
        ComicboxSchemaMixin.ROOT_TAG: {
            "arcs": {
                "Captain Arc": {"number": 4},
                "Other Arc": {"number": 2},
                "Captain Science Alternate": {"number": 1},
            },
            "age_rating": "Teen",
            "characters": {"Captain Science": {}, "Gordon Dane": {}},
            "credits": {
                "Joe Orlando": {"roles": {"Writer": {}}},
                "Wally Wood": {"roles": {"Inker": {}, "Penciller": {}}},
            },
            "date": {
                "cover_date": date(1950, 11, 1),
                "day": 1,
                "month": 11,
                "year": 1950,
            },
            "ext": "cbz",
            "genres": {"Science Fiction": {}},
            "identifiers": {
                "comicvine": {
                    "key": "145269",
                }
            },
            "urls": ["https://comicvine.gamespot.com/c/4000-145269/"],
            "issue": {
                "name": "1",
                "number": Decimal(1),
            },
            "language": "en",
            "notes": TEST_READ_NOTES,
            "page_count": 5,
            "pages": {
                0: {"page_type": ComicInfoPageTypeEnum.FRONT_COVER, "size": 4542},
                1: {"size": 4065},
                2: {"size": 4081},
                3: {"size": 4157},
                4: {"size": 4108},
            },
            "publisher": {"name": "Youthful Adventure Stories"},
            "series": {"name": "Captain Science"},
            "tagger": f"comicbox {VERSION}",
            "title": "The Beginning; The End",
            "updated_at": TEST_DATETIME,
            "volume": {"number": 1950, "issue_count": 7},
        }
    }
)


def _patch_md(patch: dict[str, Any]) -> MappingProxyType[str, Any]:
    res = {}
    AdditiveMerger.merge(res, TEMPLATE_MD, patch)
    return MappingProxyType(res)


CBZ_MD_PATCH = {
    ComicboxSchemaMixin.ROOT_TAG: {
        "page_count": 0,
        "stories": {
            "The Beginning": {},
            "The End": {},
        },
    }
}
CBZ_MD = _patch_md(CBZ_MD_PATCH)

CBR_MD_PATCH = {
    ComicboxSchemaMixin.ROOT_TAG: {
        "country": "US",
        # The CBR carries ComicBookInfo, whose primary credit flag lands on
        # the person's role.
        "credits": {"Joe Orlando": {"roles": {"Writer": {"primary": True}}}},
        "ext": "cbr",
        "page_count": 0,
        "series": {"volume_count": 1},
        "stories": {
            "The Beginning": {},
            "The End": {},
        },
    },
}
CBR_MD = _patch_md(CBR_MD_PATCH)
CBT_MD_PATCH = {
    ComicboxSchemaMixin.ROOT_TAG: {
        "ext": "cbt",
        "primary_id_source": "comicvine",
        "identifiers": {
            "comicvine": {
                "key": "145269",
            },
            "isbn": {
                "key": "123-456789-0123",
            },
            "upc": {"key": "12345"},
        },
        "urls": [
            "https://comicvine.gamespot.com/c/4000-145269/",
            "https://isbndb.com/book/123-456789-0123",
            "https://barcodelookup.com/12345",
        ],
        "date": {"cover_date": date(1950, 11, 1)},
        "notes": (
            "Tagged with "
            "comicbox dev "
            "on "
            "1970-01-01T00:00:00Z "
            "[Issue ID "
            "145269] "
            "urn:comicvine:issue:145269 "
            "urn:isbn:123-456789-0123 "
            "urn:upc:12345"
        ),
        "stories": {
            "The Beginning": {},
            "The End": {},
        },
    }
}
CBT_MD = _patch_md(CBT_MD_PATCH)
PDF_MD = MappingProxyType(
    {
        ComicboxSchemaMixin.ROOT_TAG: {
            "credits": {"Jon Osterman": {"roles": {"Writer": {}}}},
            "ext": "pdf",
            "genres": {"Science Fiction": {}},
            "scan_info": "Pages",
            "series": {"name": "test pdf"},
            "stories": {"the tangle of their lives": {}},
            "tags": {"d": {}, "e": {}, "f": {}},
            "title": "the tangle of their lives",
            "tagger": "comicbox dev",
            "updated_at": datetime(2025, 11, 21, 3, 11, 14, tzinfo=UTC),
        }
    }
)

CB7_MD_PATCH = {
    ComicboxSchemaMixin.ROOT_TAG: {
        "date": {
            "cover_date": date(1950, 11, 1),
        },
        "ext": "cb7",
        "primary_id_source": "comicvine",
        "identifiers": {
            "comicvine": {
                "key": "145269",
            },
            "isbn": {
                "key": "123-456789-0123",
            },
            "upc": {"key": "12345"},
        },
        "urls": [
            "https://comicvine.gamespot.com/c/4000-145269/",
            "https://isbndb.com/book/123-456789-0123",
            "https://barcodelookup.com/12345",
        ],
        "notes": (
            "Tagged with comicbox dev on 1970-01-01T00:00:00Z "
            "[Issue ID 145269] urn:comicvine:issue:145269 "
            "urn:isbn:123-456789-0123 urn:upc:12345"
        ),
        "stories": {"The Beginning": {}, "The End": {}},
    }
}
CB7_MD = _patch_md(CB7_MD_PATCH)

CS = "Captain Science 001"
CS_COVER = CS + "/CaptainScience#1_01.jpg"
CS_COVER_PATH_LIST = (CS_COVER,)
FIXTURES = MappingProxyType(
    {
        "CBZ": Fixture(
            CIX_CBZ_SOURCE_PATH, 5, CBZ_MD, CS, CS_COVER, CS_COVER_PATH_LIST
        ),
        "CBR": Fixture(
            CIX_CBI_CBR_SOURCE_PATH, 5, CBR_MD, CS, CS_COVER, CS_COVER_PATH_LIST
        ),
        "CBT": Fixture(
            CIX_CBT_SOURCE_PATH, 5, CBT_MD, CS, CS_COVER, CS_COVER_PATH_LIST
        ),
        "PDF": Fixture(PDF_SOURCE_PATH, 4, PDF_MD, "pdf", "pdf/0.pdf", ("0",)),
        "CB7": Fixture(CB7_SOURCE_PATH, 5, CB7_MD, CS, CS_COVER, CS_COVER_PATH_LIST),
    }
)
INDEXES = (2, 0, 1, 3)


def test_check_unrar() -> None:
    """Test the check unrar exec method."""
    Comicbox.check_unrar_executable()
    assert True


@pytest.mark.parametrize("ft", FIXTURES)
def test_codex_import(ft: str) -> None:
    """Test codex import methods."""
    fixture = FIXTURES[ft]
    with Comicbox(fixture.path, config=CONFIG) as car:
        car_ft = car.get_file_type()
        car_md = MappingProxyType(car.get_internal_metadata())
        car_count = car.get_page_count()
        car.print_out()  # debug
    assert car_ft == ft
    assert car_count == fixture.page_count
    assert_diff(fixture.metadata, car_md)


def _written(page: bytes | None, path: Path) -> Path:
    """Write a page out, for a PDF page to be rendered from a file."""
    assert page
    path.write_bytes(page)
    return path


@pytest.mark.parametrize("ft", FIXTURES)
def test_cover_page(ft: str, tmp_path: Path) -> None:
    """Test codex cover extraction methods."""
    fixture = FIXTURES[ft]
    cover_path = Path(TEST_FILES_DIR / fixture.cover_path)
    with Comicbox(fixture.path, config=CONFIG) as car:
        cover = car.get_cover_page()
    if ft == "PDF":
        # A PDF page is a PDF MuPDF writes, stamped with its version; every
        # other archive's pages are copied out verbatim.
        assert_same_pdf_pages(_written(cover, tmp_path / cover_path.name), cover_path)
        return
    with cover_path.open("rb") as f:
        disk_cover = f.read()
    if cover != disk_cover:
        print(f"{cover_path=}")  # noqa: T201
    assert cover == disk_cover


_COVER_PATH_LIST = (
    "Captain Science 001/CaptainScience#1_01.jpg",
    "Captain Science 001/CaptainScience#1_03.jpg",
    "Captain Science 001/CaptainScience#1_02.jpg",
)
_COVER_PATH_LIST_IMPORTS = (
    TEST_METADATA_DIR / "comicinfo-cover-path-list.xml",
    TEST_METADATA_DIR / "comet-cover-path-list.xml",
)


def test_cover_paths() -> None:
    """Test codex cover path lists."""
    config = Namespace(
        comicbox=Namespace(convert=Namespace(import_paths=_COVER_PATH_LIST_IMPORTS))
    )
    with Comicbox(CIX_CBZ_SOURCE_PATH, config=config) as car:
        cover_path_list = car.get_cover_paths()
    assert_diff(_COVER_PATH_LIST, cover_path_list)


@pytest.mark.parametrize("ft", FIXTURES)
def test_random_access_page(ft: str, tmp_path: Path) -> None:
    """Test codex get page image methods."""
    fixture = FIXTURES[ft]
    files = sorted(Path(TEST_FILES_DIR / fixture.files_path).iterdir())
    with Comicbox(fixture.path, config=CONFIG) as car:
        for index in INDEXES:
            page = car.get_page_by_index(index)
            page_path = files[index]
            if ft == "PDF":
                written = _written(page, tmp_path / page_path.name)
                assert_same_pdf_pages(written, page_path)
                continue
            disk_page = page_path.read_bytes()
            # with Path( "/tmp/" / Path(page_path.name) ).open("wb") as f:
            #   f.write(page) # noqa: ERA001
            if disk_page != page:
                print(f"{fixture.path=} {car.get_page_count()} {index=} {page_path=}")  # noqa: T201
            assert disk_page == page
