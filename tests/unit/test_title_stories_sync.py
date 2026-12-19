"""
One source decides both the title and the stories.

The highest-ranked source, in merge order, that states either one decides
the pair. When it states only one, the other is rebuilt from it, replacing
what a lower source said; when it states both, both stand as merged. Before,
a title any source stated was never rebuilt, so a patch of only the stories,
or a Metron match, which has no title tag, left the old title beside the new
stories, and a Comic Vine or VerseDB match, which have only a title, left the
old stories beside the new title.
"""

from __future__ import annotations

import re
import zipfile
from typing import TYPE_CHECKING, Any

import pytest
from loguru import logger

from comicbox import cli, run
from comicbox.box import Comicbox
from comicbox.config import get_config
from comicbox.formats import MetadataFormats
from comicbox.formats.sources import MetadataSources
from comicbox.write import write_metadata

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from pathlib import Path

    from loguru import Message

    from comicbox.config.settings import ComicboxSettings

_CIX = "COMIC_INFO"
_MI = "METRON_INFO"
_BOTH = (_CIX, _MI)
_TITLED_NAME = "Series 001 - The Title.cbz"
_TITLE_RE = re.compile(r"<Title>([^<]*)</Title>")
_STORY_RE = re.compile(r"<Story[^>]*>([^<]*)</Story>")


def _comic(
    tmp_path: Path,
    tags: Mapping[str, Any],
    formats: Iterable[str],
    name: str = "Series 001.cbz",
) -> Path:
    """Write the tags into a fresh one-page comic in the named formats."""
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("001.jpg", b"page")
    result = write_metadata(
        path,
        {"series": {"name": "Series"}, **tags},
        merge_mode="update",
        formats=formats,
    )
    assert result.written, result.error
    return path


@pytest.fixture
def both(tmp_path: Path) -> Path:
    """ComicInfo Title AAA and MetronInfo Story AAA."""
    return _comic(tmp_path, {"stories": ["AAA"]}, _BOTH)


@pytest.fixture
def cix_only(tmp_path: Path) -> Path:
    """ComicInfo Title AAA, and no tag that lists stories."""
    return _comic(tmp_path, {"stories": ["AAA"]}, (_CIX,))


def _dry_run(
    path: Path, patch: Mapping[str, Any], formats: Iterable[str] = _BOTH, **kwargs: Any
) -> Mapping[str, str]:
    result = write_metadata(
        path,
        patch,
        formats=formats,
        dry_run=True,
        **kwargs,
    )
    assert result.error is None
    assert result.dry_run_payload is not None
    return result.dry_run_payload


def _title(payload: Mapping[str, str]) -> str | None:
    match = _TITLE_RE.search(payload[_CIX])
    return match.group(1) if match else None


def _stories(payload: Mapping[str, str]) -> set[str]:
    return set(_STORY_RE.findall(payload[_MI]))


def _read(path: Path | None = None, config: ComicboxSettings | None = None) -> dict:
    with Comicbox(path, config=config) as cb:
        return dict(cb.to_dict()["comicbox"])


#############
# Patches   #
#############


def test_a_stories_patch_rewrites_the_title(both: Path) -> None:
    payload = _dry_run(both, {"stories": ["BBB"]}, merge_mode="update")
    assert _title(payload) == "BBB"
    assert _stories(payload) == {"BBB"}


def test_a_stories_patch_rewrites_a_comicinfo_only_title(cix_only: Path) -> None:
    payload = _dry_run(
        cix_only, {"stories": ["BBB"]}, formats=(_CIX,), merge_mode="update"
    )
    assert _title(payload) == "BBB"


def test_an_additive_stories_patch_titles_the_merged_stories(both: Path) -> None:
    payload = _dry_run(both, {"stories": ["BBB"]}, merge_mode="additive")
    assert _title(payload) == "AAA; BBB"
    assert _stories(payload) == {"AAA", "BBB"}


def test_a_title_patch_rewrites_the_stories(tmp_path: Path) -> None:
    """A story the title still names keeps its identifiers; the rest go."""
    stories = {"AAA": {"identifiers": {"metron": {"key": "12"}}}, "CCC": {}}
    comic = _comic(tmp_path, {"stories": stories}, _BOTH)
    payload = _dry_run(comic, {"title": "AAA; BBB"}, merge_mode="update")
    assert _title(payload) == "AAA; BBB"
    assert _stories(payload) == {"AAA", "BBB"}
    assert '<Story id="12">AAA</Story>' in payload[_MI]


def test_a_patch_stating_both_is_kept_as_given(both: Path) -> None:
    payload = _dry_run(both, {"stories": ["BBB"], "title": "CCC"}, merge_mode="update")
    assert _title(payload) == "CCC"
    assert _stories(payload) == {"BBB"}


def test_stories_keep_the_order_given(both: Path) -> None:
    """They came back in hash order, and so did the title joined from them."""
    names = ["Hotel", "Delta", "Alpha", "Golf", "Charlie", "Echo", "Bravo", "Foxtrot"]
    payload = _dry_run(both, {"stories": names}, merge_mode="update")
    assert _title(payload) == "; ".join(names)
    assert _STORY_RE.findall(payload[_MI]) == names


#############
# Reads     #
#############


def test_one_source_stating_both_keeps_both(tmp_path: Path) -> None:
    """ComicInfo and MetronInfo are one source, the archive, so both stand."""
    comic = _comic(tmp_path, {"title": "AAA", "stories": ["BBB"]}, _BOTH)
    md = _read(comic)
    assert md["title"] == "AAA"
    assert set(md["stories"]) == {"BBB"}


def test_metroninfo_stories_outrank_a_filename_title(tmp_path: Path) -> None:
    """The archive's tags rank above its filename, so its stories title it."""
    bare = tmp_path / "bare"
    bare.mkdir()
    assert _read(_comic(bare, {}, (_MI,), name=_TITLED_NAME))["title"] == "The Title"
    comic = _comic(tmp_path, {"stories": ["AAA"]}, (_MI,), name=_TITLED_NAME)
    assert _read(comic)["title"] == "AAA"


#############
# Online    #
#############


def _with_answer(path: Path, source: MetadataSources, tags: Mapping) -> dict:
    """Read the comic with one online source's answer added to it."""
    with Comicbox(path) as cb:
        cb.add_source(source, {"comicbox": tags}, fmt=MetadataFormats.COMICBOX_JSON)
        return dict(cb.to_dict()["comicbox"])


def test_a_stories_only_answer_rewrites_the_archive_title(cix_only: Path) -> None:
    md = _with_answer(cix_only, MetadataSources.METRON_API, {"stories": {"BBB": {}}})
    assert md["title"] == "BBB"
    assert set(md["stories"]) == {"BBB"}


@pytest.mark.parametrize(
    "source", [MetadataSources.COMICVINE_API, MetadataSources.VERSEDB_API]
)
def test_a_title_only_answer_rewrites_the_archive_stories(
    both: Path, source: MetadataSources
) -> None:
    md = _with_answer(both, source, {"title": "BBB"})
    assert md["title"] == "BBB"
    assert set(md["stories"]) == {"BBB"}


@pytest.mark.parametrize(
    ("merge_order", "title"),
    [(None, "BBB"), (["metron_api", "archive_file"], "AAA")],
    ids=["default", "archive-first"],
)
def test_the_merge_order_names_the_deciding_source(
    merge_order: list[str] | None, title: str
) -> None:
    """The decider walks the order the merge used, from the top."""
    config = get_config({"comicbox": {"read": {"merge_order": merge_order}}})
    with Comicbox(config=config) as cb:
        cb.add_source(
            MetadataSources.ARCHIVE_FILE,
            {"comicbox": {"title": "AAA"}},
            fmt=MetadataFormats.COMICBOX_JSON,
        )
        cb.add_source(
            MetadataSources.METRON_API,
            {"comicbox": {"stories": {"BBB": {}}}},
            fmt=MetadataFormats.COMICBOX_JSON,
        )
        md = dict(cb.to_dict()["comicbox"])
    assert md["title"] == title
    assert set(md["stories"]) == {title}


##################
# Adding patches #
##################

_ADDING_MODES = ("additive", "replace")


@pytest.fixture
def mi_only(tmp_path: Path) -> Path:
    """MetronInfo Story AAA, and no tag that holds a title."""
    return _comic(tmp_path, {"stories": ["AAA"]}, (_MI,))


@pytest.mark.parametrize("merge_mode", _ADDING_MODES)
def test_an_adding_stories_patch_adds_to_a_comicinfo_title(
    cix_only: Path, merge_mode: str
) -> None:
    """A comic that holds its stories only as its title holds them there."""
    payload = _dry_run(
        cix_only, {"stories": ["BBB"]}, formats=(_CIX,), merge_mode=merge_mode
    )
    assert _title(payload) == "AAA; BBB"


@pytest.mark.parametrize("merge_mode", _ADDING_MODES)
def test_an_adding_stories_patch_adds_to_both(both: Path, merge_mode: str) -> None:
    payload = _dry_run(both, {"stories": ["BBB"]}, merge_mode=merge_mode)
    assert _title(payload) == "AAA; BBB"
    assert _STORY_RE.findall(payload[_MI]) == ["AAA", "BBB"]


@pytest.mark.parametrize("merge_mode", _ADDING_MODES)
def test_an_adding_stories_patch_adds_to_metroninfo_stories(
    mi_only: Path, merge_mode: str
) -> None:
    payload = _dry_run(
        mi_only, {"stories": ["BBB"]}, formats=(_MI,), merge_mode=merge_mode
    )
    assert _STORY_RE.findall(payload[_MI]) == ["AAA", "BBB"]


def test_an_adding_patch_adds_to_a_title_answer_not_the_stories_below(
    both: Path,
) -> None:
    """The answer's title replaced the archive's stories; the patch adds to it."""
    config = get_config({"comicbox": {"write": {"merge_mode": "additive"}}})
    with Comicbox(both, config=config) as cb:
        cb.add_source(
            MetadataSources.COMICVINE_API,
            {"comicbox": {"title": "CV"}},
            fmt=MetadataFormats.COMICBOX_JSON,
        )
        cb.add_metadata(
            {"comicbox": {"stories": {"BBB": {}}}}, fmt=MetadataFormats.COMICBOX_JSON
        )
        md = dict(cb.to_dict()["comicbox"])
    assert md["title"] == "CV; BBB"
    assert list(md["stories"]) == ["CV", "BBB"]


#############
# Deletes   #
#############


def _tags_on_disk(path: Path) -> str:
    with zipfile.ZipFile(path) as archive:
        return "".join(
            archive.read(name).decode()
            for name in archive.namelist()
            if name.endswith(".xml")
        )


@pytest.mark.parametrize("key", ["stories", "title"])
def test_deleting_either_deletes_both(both: Path, key: str) -> None:
    """Each is rebuilt from the other, so deleting one alone never stuck."""
    result = write_metadata(
        both, {}, merge_mode="update", formats=_BOTH, delete_keys=[key]
    )
    assert result.written, result.error
    tags = _tags_on_disk(both)
    assert not _TITLE_RE.search(tags)
    assert not _STORY_RE.search(tags)
    md = _read(both)
    assert "title" not in md
    assert "stories" not in md


def test_deleting_one_story_retitles_the_rest(tmp_path: Path) -> None:
    comic = _comic(tmp_path, {"stories": ["AAA", "BBB"]}, _BOTH)
    payload = _dry_run(comic, {}, merge_mode="update", delete_keys=["stories.AAA"])
    assert _title(payload) == "BBB"
    assert _STORY_RE.findall(payload[_MI]) == ["BBB"]


def test_deleting_the_only_story_drops_its_title(both: Path) -> None:
    payload = _dry_run(both, {}, merge_mode="update", delete_keys=["stories.AAA"])
    assert _title(payload) is None
    assert not _STORY_RE.findall(payload[_MI])


def test_deleting_a_story_keeps_a_title_of_its_own(tmp_path: Path) -> None:
    """Only a title made of the stories follows them."""
    comic = _comic(tmp_path, {"title": "Own", "stories": ["AAA", "BBB"]}, _BOTH)
    payload = _dry_run(comic, {}, merge_mode="update", delete_keys=["stories.AAA"])
    assert _title(payload) == "Own"
    assert _STORY_RE.findall(payload[_MI]) == ["BBB"]


#############
# Logging   #
#############


def _said(func: Callable[[], object]) -> list[tuple[str, str]]:
    """Run func; return the title and stories lines it logged, with levels."""
    said: list[tuple[str, str]] = []

    def sink(message: Message) -> None:
        said.append((message.record["level"].name, message.record["message"]))

    handler = logger.add(sink, level="DEBUG")
    try:
        func()
    finally:
        logger.remove(handler)
    return [(level, text) for level, text in said if " replaced with " in text]


def test_a_patch_replacing_the_title_says_so_once(both: Path) -> None:
    """Once, though the computed pass runs once for each format written."""
    said = _said(lambda: _dry_run(both, {"stories": ["BBB"]}, merge_mode="update"))
    assert said == [
        ("INFO", f"{both}: title 'AAA' replaced with 'BBB', from the stories API gives")
    ]


def test_an_online_title_replacing_the_stories_says_so(both: Path) -> None:
    said = _said(
        lambda: _with_answer(both, MetadataSources.COMICVINE_API, {"title": "CV"})
    )
    assert said == [
        (
            "INFO",
            f"{both}: stories AAA replaced with CV, from the title ComicVine API gives",
        )
    ]


def test_one_cli_write_says_so_once(
    both: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The CLI's own logging setup would replace the test's sink.
    monkeypatch.setattr(run, "init_logging", lambda *_a, **_k: None)
    said = _said(
        lambda: cli.main(
            ("comicbox", "-m", "{stories: [BBB]}", "-w", "cix,mi", str(both))
        )
    )
    assert said == [
        (
            "INFO",
            f"{both}: title 'AAA' replaced with 'AAA; BBB', from the stories Comicbox CLI gives",
        )
    ]


def test_the_comic_replacing_a_filename_title_says_so_quietly(
    tmp_path: Path,
) -> None:
    """Tags outranking a filename happens on every read: not worth an INFO."""
    comic = _comic(tmp_path, {"stories": ["AAA"]}, (_MI,), name=_TITLED_NAME)
    said = _said(lambda: _read(comic))
    assert said == [
        (
            "DEBUG",
            f"{comic}: title 'The Title' replaced with 'AAA', from the stories Archive File gives",
        )
    ]


@pytest.mark.parametrize(
    "patch",
    [{"stories": ["AAA"]}, {"title": "AAA"}, {"stories": ["BBB"], "title": "CCC"}],
    ids=["same stories", "same title", "both given"],
)
def test_nothing_replaced_says_nothing(both: Path, patch: dict) -> None:
    assert _said(lambda: _dry_run(both, patch, merge_mode="update")) == []
