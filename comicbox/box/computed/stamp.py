"""
Comicbox Computed tagger, updated_at and notes stamps.

The notes stamp replaces only comicbox's own lines of notes. A line is its
own when, stripped, all of it is, in this order, each part optional and
separated by one space:

    Tagged with <one or two tokens>
    on <YYYY-MM-DD>[ T]<HH:MM:SS...>
    [Issue ID <key>]
    urn:... urn:...

and it is not empty, every urn on it reads as an identifier, and an
``[Issue ID <key>]`` on it has a Comic Vine urn beside it. Those are
exactly the lines comicbox writes, with or without the tagger and
updated_at keys deleted: ``Tagged with <tagger>`` alone, ``on <ts>``
alone and urns alone included, so short lines of that shape a person
wrote, such as ``Tagged with love``, are replaced too.

Every other line is kept below the new stamp, the text of each line
unchanged, joined by one kind of line break: CRLF when the notes hold
one, else LF, so mixed breaks become one kind. Blank lines at both ends
are trimmed and no trailing break is kept. A line holding a urn that is
no identifier, or an ``[Issue ID]`` with no Comic Vine urn, is kept, so
nothing unreadable is discarded. Formats store the result as they store
any notes: comicbox YAML and JSON read it back as written; ComicInfo and
MetronInfo read it back with CRLF as LF and each tab as a space, as XML
readers do.

What that costs, accepted: an old stamp line with text appended to it, a
stamp missing parts with text appended, and a stamp whose tagger is three
or more words are kept beside the new stamp, so the notes hold two stamps
(stable from then on). Another tagger's line of exactly this shape is
replaced as comicbox's.
"""

import re
from datetime import UTC, datetime
from typing import Any

from comicbox.box.computed.notes import STAMP_DATE_EXP, STAMP_TIME_EXP
from comicbox.box.computed.pages import ComicboxComputedPages
from comicbox.enums.comicbox import IdSources
from comicbox.formats.base.fields.time_fields import DateTimeField
from comicbox.formats.comicbox.schema import (
    IDENTIFIERS_KEY,
    NOTES_KEY,
    TAGGER_KEY,
    UPDATED_AT_KEY,
)
from comicbox.identifiers import ID_KEY_KEY, ID_TYPE_KEY
from comicbox.identifiers.urns import parse_urn_identifier, to_urn_string

# A field instance is a stateless serializer; one is enough.
_DATETIME_FIELD = DateTimeField()

# The timestamp the notes reader takes for updated_at.
_TIMESTAMP_EXP = rf"{STAMP_DATE_EXP}[ T]{STAMP_TIME_EXP}"
# Each part comicbox may write, separated by one space, in this order.
_OWN_LINE_RE = re.compile(
    r"(?:Tagged with \S+(?: \S+)?)?"
    rf"(?:(?:^| )on {_TIMESTAMP_EXP})?"
    r"(?P<issue_id>(?:^| )\[Issue ID \w+\])?"
    r"(?P<urns>(?:(?:^| )urn:\S+)*)"
)
_LINE_BREAK_RE = re.compile(r"\r?\n")


def _is_own_line(line: str) -> bool:
    """Whether a line of notes is a stamp comicbox wrote, and nothing else."""
    text = line.strip()
    if not text or not (match := _OWN_LINE_RE.fullmatch(text)):
        return False
    sources = [parse_urn_identifier(urn)[0] for urn in match.group("urns").split()]
    # A urn that is no identifier would be lost with the line.
    if not all(sources):
        return False
    # comicbox writes [Issue ID n] only beside its Comic Vine urn.
    return not match.group("issue_id") or IdSources.COMICVINE in sources


def _kept_notes(notes: str | None) -> tuple[str, str]:
    """Split off the lines of notes that are not the stamp's own, and their line break."""
    if not notes:
        return "", "\n"
    line_break = "\r\n" if "\r\n" in notes else "\n"
    lines = [line for line in _LINE_BREAK_RE.split(notes) if not _is_own_line(line)]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return line_break.join(lines), line_break


class ComicboxComputedStamp(ComicboxComputedPages):
    """Comicbox Computed tagger, updated_at and notes stamps."""

    def _get_unparsed_comictagger_style_notes(self, sub_data: dict[str, Any]) -> str:
        """Build notes from other tags."""
        notes = ""
        if sub_data and (tagger := sub_data.get(TAGGER_KEY)):
            notes += f"Tagged with {tagger}"

        if (
            sub_data
            and (updated_at := sub_data.get(UPDATED_AT_KEY))
            and (ts := _DATETIME_FIELD._serialize(updated_at))  # noqa: SLF001
        ):
            notes += f" on {ts}"

        if sub_data and (
            comicvine_id := sub_data.get(IDENTIFIERS_KEY, {})
            .get(IdSources.COMICVINE.value, {})
            .get(ID_KEY_KEY)
        ):
            notes += f" [Issue ID {comicvine_id}]"
        return notes

    def _get_unparsed_urns_for_notes(self, sub_data: dict[str, Any]) -> str:
        """Unparse all types."""
        notes = ""
        if not sub_data:
            return notes
        identifiers = sub_data.get(IDENTIFIERS_KEY)
        if not identifiers:
            return notes
        urn_strs = set()
        for id_source, identifier in identifiers.items():
            id_key = identifier.get(ID_KEY_KEY)
            if not id_key:
                continue
            # Issue is the top level type, so an id_type only appears here
            # when the key overrode it.
            id_type = identifier.get(ID_TYPE_KEY, "")
            if urn_str := to_urn_string(id_source, id_type, id_key):
                urn_strs.add(urn_str)
        notes += " ".join(sorted(urn_strs))
        return notes

    def _get_computed_notes_stamp(
        self, sub_data: dict[str, Any], stamp_md: dict[str, Any]
    ) -> str | None:
        """Write comicbox notes to notes field if present."""
        if (
            not self._config.write.stamp_notes
            or NOTES_KEY in self._config.general.delete_keys
        ):
            return None
        if identifiers := sub_data.get(IDENTIFIERS_KEY):
            stamp_md[IDENTIFIERS_KEY] = identifiers

        comictagger_style_notes = self._get_unparsed_comictagger_style_notes(stamp_md)
        urn_notes = self._get_unparsed_urns_for_notes(stamp_md)
        stamp = f"{comictagger_style_notes} {urn_notes}".strip()
        if not stamp:
            return None
        kept, line_break = _kept_notes(sub_data.get(NOTES_KEY))
        return f"{stamp}{line_break}{kept}" if kept else stamp

    def _is_stamping(self) -> bool:
        """Tell whether this run writes or was explicitly told to stamp."""
        return bool(
            self._config.write.stamp
            or self._config.all_write_formats
            or self._config.is_write_keep
            or self._config.convert.cbz
            or self._config.convert.export_formats
        )

    def _get_tagger_stamp(self, sub_data: dict[str, Any]) -> dict | None:
        """Stamp when writing or explicitly told to."""
        if not self._is_stamping():
            return None

        delete_keys = self._config.general.delete_keys
        stamp_md = {}
        if TAGGER_KEY not in delete_keys:
            stamp_md[TAGGER_KEY] = self._config.general.tagger

        if UPDATED_AT_KEY not in delete_keys:
            # One reading per metadata state, not per computed pass: each
            # format reruns the pass, and the tag files one write writes
            # must agree on when they were stamped.
            if self._stamp_dttm is None:
                self._stamp_dttm = datetime.now(tz=UTC)
            stamp_md[UPDATED_AT_KEY] = self._stamp_dttm

        if notes := self._get_computed_notes_stamp(sub_data, stamp_md):
            stamp_md[NOTES_KEY] = notes

        if not stamp_md:
            return None

        return stamp_md
