"""
A stamping write replaces only comicbox's own lines of notes.

Before, the tagger stamp rebuilt the whole notes field, so anything a
person wrote there was lost on the next write. Now a whole line that fits
the stamp's own shape, ``Tagged with <one or two tokens>[ on <timestamp>]
[ [Issue ID <key>]][ urn:...]*``, or any part of that shape comicbox
writes when keys are deleted (urns alone, for one), is replaced by the new
stamp. Every other line is kept byte for byte, below the stamp, one
newline between. A line of urns that holds one comicbox cannot read as an
identifier is kept too, so nothing unreadable is discarded.
"""

from __future__ import annotations

import json
import re
from argparse import Namespace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from comicbox.box import Comicbox
from comicbox.box.computed import stamp as stamp_module
from comicbox.formats import MetadataFormats

_TAGGER = "comicbox 5.7.2"
_T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
_TS = "2026-12-01T09:00:00Z"
# The stamp leaves out the urn's type when it is the default, issue.
_STAMP = f"Tagged with {_TAGGER} on {_TS} [Issue ID 145269] urn:comicvine:145269"
_OLD_STAMP = (
    "Tagged with comicbox 5.7.1 on 2026-11-01T10:00:00Z [Issue ID 145269]"
    " urn:comicvine:issue:145269"
)
_CT_STAMP = (
    "Tagged with ComicTagger 1.3.2a5 using info from Comic Vine on"
    " 2022-04-16 15:52:26. [Issue ID 140529]"
)


class _Clock:
    """A clock that reads ``_T0`` plus however many writes came before."""

    writes = 0

    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        del tz  # stamp.py asks for UTC; the fixed times are UTC already
        return _T0 + timedelta(days=cls.writes)


@pytest.fixture(autouse=True)
def _fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    _Clock.writes = 0
    monkeypatch.setattr(stamp_module, "datetime", _Clock)


def _config(**write: Any) -> Namespace:
    delete_keys = write.pop("delete_keys", None)
    general = Namespace(tagger=_TAGGER)
    if delete_keys:
        general.delete_keys = delete_keys
    return Namespace(
        comicbox=Namespace(general=general, write=Namespace(stamp=True, **write))
    )


def _stamped_md(notes: str | None, *, ids: bool = True, **write: Any) -> dict:
    """Return the comicbox metadata a stamping write would store for these notes."""
    md: dict[str, Any] = {"series": {"name": "Foo"}}
    if notes is not None:
        md["notes"] = notes
    if ids:
        md["identifiers"] = {"comicvine": {"key": "145269"}}
    with Comicbox(config=_config(**write)) as cb:
        cb.add_metadata(json.dumps({"comicbox": md}), MetadataFormats.COMICBOX_JSON)
        return cb.to_dict()["comicbox"]


def _stamp(notes: str | None, *, ids: bool = True, **write: Any) -> str | None:
    return _stamped_md(notes, ids=ids, **write).get("notes")


# --- the cases of the write-up ------------------------------------------------


def test_case_1_a_line_of_its_own_is_kept_below_the_stamp() -> None:
    assert _stamp(f"{_OLD_STAMP}\nScanned by Foo.") == f"{_STAMP}\nScanned by Foo."


def test_case_2_text_appended_to_an_old_stamp_keeps_that_line() -> None:
    old = f"{_OLD_STAMP} Scanned by Foo."
    assert _stamp(old) == f"{_STAMP}\n{old}"


def test_case_3_a_stamp_missing_parts_with_text_appended_is_kept() -> None:
    old = "Tagged with comicbox 5.7.1 Scanned by Foo."
    assert _stamp(old) == f"{_STAMP}\n{old}"


def test_case_4_a_line_of_readable_urns_is_replaced() -> None:
    assert _stamp("urn:comicvine:issue:145269 urn:metron:issue:999") == (
        f"Tagged with {_TAGGER} on {_TS} [Issue ID 145269]"
        " urn:comicvine:145269 urn:metron:999"
    )


def test_case_4_a_line_of_urns_with_an_unreadable_one_is_kept() -> None:
    """Nothing unreadable is discarded; its readable urns appear twice."""
    line = "urn:comicvine:issue:145269 urn:foo:bar"
    first = _stamp(line)
    assert first
    assert first == f"{_STAMP}\n{line}"
    _Clock.writes = 1
    second = _stamp(first)
    assert second == first.replace(_TS, "2026-12-02T09:00:00Z")


def test_case_5_comictaggers_stamp_is_kept_and_its_id_read_once() -> None:
    md = _stamped_md(_CT_STAMP, ids=False)
    assert md["notes"] == (
        f"Tagged with {_TAGGER} on {_TS} [Issue ID 140529]"
        f" urn:comicvine:140529\n{_CT_STAMP}"
    )
    assert md["identifiers"] == {"comicvine": {"key": "140529"}}


def test_case_6_a_comictagger_line_of_comicboxs_shape_is_replaced() -> None:
    assert _stamp("Tagged with ComicTagger on 2020-01-01 12:00:00") == _STAMP


def test_case_7_a_three_word_tagger_is_kept_beside_the_stamp() -> None:
    old = (
        "Tagged with My Archive Tool 2.0 on 2026-11-01T10:00:00Z"
        " urn:comicvine:issue:145269"
    )
    assert _stamp(old) == f"{_STAMP}\n{old}"


def test_case_8_a_persons_text_first_moves_below_the_stamp() -> None:
    assert _stamp(f"Scanned by Foo.\n{_OLD_STAMP}") == f"{_STAMP}\nScanned by Foo."


# --- stability ----------------------------------------------------------------


def _three_writes(notes: str, **write: Any) -> list[str]:
    written = []
    for write_number in range(3):
        _Clock.writes = write_number
        notes = _stamp(notes, **write) or ""
        written.append(notes)
    return written


def _untimed(notes: str) -> str:
    return re.sub(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", "<ts>", notes)


@pytest.mark.parametrize(
    "notes",
    [
        f"{_OLD_STAMP}\nScanned by Foo.\n\nSecond paragraph.  ",
        f"{_OLD_STAMP} Scanned by Foo.",
        _CT_STAMP,
        "urn:comicvine:issue:145269 urn:foo:bar",
        "Just a note.",
    ],
    ids=["own-line", "appended", "comictagger", "unreadable-urn", "free-text"],
)
def test_three_writes_give_the_same_bytes_but_the_timestamp(notes: str) -> None:
    first, second, third = _three_writes(notes)
    assert _untimed(first) == _untimed(second) == _untimed(third)
    assert third.count("Tagged with comicbox") == first.count("Tagged with comicbox")
    assert "\n\n\n" not in third
    assert not third.endswith("\n")


@pytest.mark.parametrize(
    "delete_keys",
    [{"tagger"}, {"updated_at"}, {"tagger", "updated_at"}],
    ids=["no-tagger", "no-updated-at", "neither"],
)
def test_a_stamp_written_with_keys_deleted_is_its_own_on_the_next_write(
    delete_keys: set[str],
) -> None:
    """With -D tagger, the stamp is `on <ts> [Issue ID n] urn:...`: still own."""
    first, second, third = _three_writes(
        "Scanned by Foo.", delete_keys=frozenset(delete_keys)
    )
    assert _untimed(first) == _untimed(second) == _untimed(third)
    assert third.endswith("\nScanned by Foo.")
    assert third.count("urn:comicvine:145269") == 1


def test_crlf_notes_keep_their_line_ending() -> None:
    assert _stamp(f"{_OLD_STAMP}\r\nScanned by Foo.\r\nLine two.\r\n") == (
        f"{_STAMP}\r\nScanned by Foo.\r\nLine two."
    )


def test_a_trailing_newline_is_not_kept() -> None:
    assert _stamp("Scanned by Foo.\n") == f"{_STAMP}\nScanned by Foo."


def test_empty_notes_are_the_stamp_alone() -> None:
    assert _stamp("") == _STAMP
    assert _stamp(None) == _STAMP


def test_free_text_alone_is_kept_below_the_stamp() -> None:
    assert _stamp("Just a note.") == f"{_STAMP}\nJust a note."


def test_stamp_notes_off_leaves_notes_alone() -> None:
    notes = f"{_OLD_STAMP}\nScanned by Foo."
    assert _stamp(notes, stamp_notes=False) == notes


def test_a_notes_delete_key_still_deletes_them() -> None:
    assert _stamp("Scanned by Foo.", delete_keys=frozenset({"notes"})) is None


# --- reading back -------------------------------------------------------------

# Every stamp shape the write-up found in the wild, with what reading it
# back after a stamping write gives: the same as before this change.
_SHAPES = {
    "comicbox-v3": (
        (
            "Tagged with comicbox dev on 1970-01-01T00:00:00Z [Issue ID 145269]"
            " urn:comicvine:issue:145269 urn:isbn:123-456789-0123 urn:upc:12345"
        ),
        {"comicvine": "145269", "isbn": "123-456789-0123", "upc": "12345"},
    ),
    "comicbox-v1-v2": (
        (
            "Tagged with comicbox dev on 1970-01-01T00:00:00 [Issue ID 145269]"
            " urn:comicvine:4000-145269"
        ),
        {"comicvine": "145269"},
    ),
    "no-updated-at": (
        "Tagged with comicbox 5.7.2 [Issue ID 145269] urn:comicvine:issue:145269",
        {"comicvine": "145269"},
    ),
    "no-tagger-no-updated-at": (
        "[Issue ID 145269] urn:comicvine:issue:145269",
        {"comicvine": "145269"},
    ),
    "cvdb-fixture": (
        (
            "Tagged with comicbox dev on 1970-01-01T00:00:00Z [Issue ID 145269]"
            " [CVDB145269]"
        ),
        {"comicvine": "145269"},
    ),
    "comictagger": (_CT_STAMP, {"comicvine": "140529"}),
    "comictagger-metron-fixture": (
        (
            "Tagged with Comictagger on 1970-01-01T00:00:00Z using info from Metron"
            " [Issue ID 145269] [CVDB145269]"
        ),
        {"metron": "145269", "comicvine": "145269"},
    ),
    "comictagger-short": ("Tagged with ComicTagger on 2020-01-01 12:00:00", {}),
}


@pytest.mark.parametrize(
    "fmt", [MetadataFormats.COMIC_INFO, MetadataFormats.METRON_INFO]
)
@pytest.mark.parametrize("shape", sorted(_SHAPES))
def test_reading_back_after_a_write_gives_the_ids_tagger_and_time(
    shape: str, fmt: MetadataFormats
) -> None:
    """In formats with no tagger field, the fresh stamp is read, first."""
    notes, ids = _SHAPES[shape]
    with Comicbox(config=_config()) as cb:
        cb.add_metadata(
            json.dumps({"comicbox": {"series": {"name": "Foo"}, "notes": notes}}),
            MetadataFormats.COMICBOX_JSON,
        )
        written = cb.to_string(fmt)
    with Comicbox() as cb:
        cb.add_metadata(written, fmt)
        md = cb.to_dict()["comicbox"]
    assert {
        source: identifier["key"]
        for source, identifier in md.get("identifiers", {}).items()
    } == ids
    assert md["tagger"] == _TAGGER
    assert md["updated_at"] == _T0


@pytest.mark.parametrize(
    "fmt",
    [
        MetadataFormats.COMIC_INFO,
        MetadataFormats.METRON_INFO,
        MetadataFormats.COMICBOX_YAML,
        MetadataFormats.COMICBOX_JSON,
    ],
)
def test_each_notes_format_round_trips_the_kept_text(fmt: MetadataFormats) -> None:
    kept = "Scanned by Foo.\n\nSecond paragraph, with <angle> & ampersand."
    with Comicbox(config=_config()) as cb:
        cb.add_metadata(
            json.dumps(
                {
                    "comicbox": {
                        "series": {"name": "Foo"},
                        "notes": f"{_OLD_STAMP}\n{kept}",
                    }
                }
            ),
            MetadataFormats.COMICBOX_JSON,
        )
        written = cb.to_string(fmt)
    with Comicbox() as cb:
        cb.add_metadata(written, fmt)
        notes = cb.to_dict()["comicbox"]["notes"]
    assert notes.endswith(f"\n{kept}")
    assert notes.startswith(f"Tagged with {_TAGGER} on ")


# --- review follow-up ---------------------------------------------------------


def _write_on(
    monkeypatch: pytest.MonkeyPatch, day: int, notes: str, **write: Any
) -> dict:
    """Stamp on the given day of December 2026, write ComicInfo, read it back."""

    class _Day:
        @staticmethod
        def now(tz: Any = None) -> datetime:
            del tz
            return datetime(2026, 12, day, 9, 0, tzinfo=UTC)

    monkeypatch.setattr(stamp_module, "datetime", _Day)
    with Comicbox(config=_config(**write)) as cb:
        cb.add_metadata(
            json.dumps({"comicbox": {"series": {"name": "Foo"}, "notes": notes}}),
            MetadataFormats.COMICBOX_JSON,
        )
        written = cb.to_string(MetadataFormats.COMIC_INFO)
    with Comicbox() as cb:
        cb.add_metadata(written, MetadataFormats.COMIC_INFO)
        return cb.to_dict()["comicbox"]


@pytest.mark.parametrize("day", [1, 19, 20, 31])
@pytest.mark.parametrize(
    "notes",
    ["x", "Bought on 2020-01-01 12:00:00 at the con", _CT_STAMP],
    ids=["no-kept-date", "kept-date", "comictagger"],
)
def test_the_stamps_own_time_reads_back_on_any_day(
    monkeypatch: pytest.MonkeyPatch, day: int, notes: str
) -> None:
    """The reader's day class stopped at 19: days 20 to 31 read None, or a kept date."""
    md = _write_on(monkeypatch, day, notes)
    assert md["updated_at"] == datetime(2026, 12, day, 9, 0, tzinfo=UTC)


def test_a_long_run_of_spaces_reads_in_linear_time() -> None:
    """`Tagged with` and 200,000 spaces took about 120 s; it is kept on every write."""
    import time

    started = time.process_time()
    # Text after the spaces, or the loader strips them off.
    notes = _stamp("Tagged with" + " " * 200_000 + "x")
    # CPU time, generous: linear is well under a second, quadratic minutes.
    assert time.process_time() - started < 10
    assert notes
    assert notes.startswith("Tagged with comicbox 5.7.2 on ")


@pytest.mark.parametrize(
    "line",
    [
        "[Issue ID 145269]",
        "Tagged with ComicTagger [Issue ID 140529]",
        "Tagged with ComicTagger on 2022-04-16 15:52:26. [Issue ID 140529]",
        "[Issue ID 145269] urn:metron:999",
    ],
    ids=["alone", "after-tagger", "comictagger-short", "beside-another-urn"],
)
def test_an_issue_id_with_no_comic_vine_urn_beside_it_is_kept(line: str) -> None:
    """Comicbox never writes `[Issue ID n]` without its comicvine urn."""
    first, second, third = _three_writes(line)
    assert first.endswith(f"\n{line}")
    assert _untimed(first) == _untimed(second) == _untimed(third)


@pytest.mark.parametrize(
    "line",
    [
        (
            "Tagged with comicbox 5.7.1 on 2026-11-01T10:00:00Z [Issue ID 145269]"
            " urn:comicvine:145269"
        ),
        "[Issue ID 145269] urn:comicvine:issue:145269",
        "Tagged with comicbox",
        "on 2026-11-01T10:00:00Z",
    ],
    ids=["whole-stamp", "issue-id-with-its-urn", "tagger-alone", "time-alone"],
)
def test_the_shapes_comicbox_writes_stay_its_own(line: str) -> None:
    assert _stamp(line) == _STAMP


def test_deleting_tagger_does_not_edit_a_kept_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A kept ComicTagger line is read again: -D tagger does not remove its tagger."""
    md = _write_on(monkeypatch, 1, _CT_STAMP, delete_keys=frozenset({"tagger"}))
    assert md["tagger"] == "ComicTagger 1.3.2a5"


def test_a_fixtures_stamp_carries_its_urns() -> None:
    """The export tests ignore notes, so the stamp's urns for a fixture are pinned here."""
    from tests.const import TEST_METADATA_DIR

    path = TEST_METADATA_DIR / "comicbox.yaml"
    config = _config()
    config.comicbox.convert = Namespace(import_paths=(str(path),))
    with Comicbox(config=config) as cb:
        notes = cb.to_dict()["comicbox"]["notes"]
    stamp, kept = notes.split("\n")
    assert stamp == _STAMP
    assert kept == (
        "Tagged with comicbox dev on 1970-01-01T00:00:00Z [Issue ID 145269]"
        " [CVDB145269] urn:comicvine:145269"
    )
