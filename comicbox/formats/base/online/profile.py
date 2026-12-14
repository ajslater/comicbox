"""
ComicProfile / Candidate types and helpers.

`ComicProfile` is the input the matcher reads to score candidates against
the comic at hand. It's built once per comic from the normalized
non-online source metadata so we don't depend on what the online lookup
itself produced.

`Candidate` and `CandidateSummary` are the matcher output unit — one per
search hit.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Final

from glom import glom


@dataclass(frozen=True, slots=True)
class ComicProfile:
    """Comic-side inputs for the matcher."""

    series: str | None = None
    issue: str | None = None
    issue_int: int | None = None
    year: int | None = None
    publisher: str | None = None
    page_count: int | None = None
    # Series volume ordinal (e.g. "Snail-Man Vol. 2 #1" → 2). When set,
    # used as a soft search filter for sources that support it (Metron's
    # `series_volume`); CV's API has no ordinal-volume filter.
    volume: int | None = None
    # The year the SERIES began, not this issue's cover year (that's
    # `year`). Only some sources populate it — Metron writes
    # `comicbox.series.start_year`, most embedded formats don't — so it
    # is frequently None. Used by the series-level fingerprints, where a
    # per-issue field would fork the key for every issue of a
    # multi-year run.
    series_start_year: int | None = None


@dataclass(frozen=True, slots=True)
class CandidateSummary:
    """Display fields shown in the prompt UX."""

    series: str
    issue: str
    year: int | None
    publisher: str | None
    page_count: int | None
    cover_url: str | None
    variant_label: str | None
    # Alternative series names (ComicVine volume aliases). Empty for
    # sources whose search results don't carry them — mokkari's
    # BasicSeries has no `alt_names`. `s_series` scores best-of over
    # `series` and these.
    alt_series: tuple[str, ...] = ()
    # The series' ordinal volume ("Vol. N"), when the search result
    # carries one. Metron's `BasicSeries.volume` is a required int on
    # every issue-list row; ComicVine's search results have no
    # equivalent, so they leave it None. Read by Metron's wide fallback
    # to reproduce client-side the precedence its old six-call cascade
    # got from the order it made the calls in.
    volume: int | None = None
    # A genuinely larger image of the same cover, for a frontend that
    # wants a hover or lightbox next to the thumbnail. Display only: the
    # matcher keeps hashing `cover_url`, because hashing a larger image
    # moves every score and would need a fresh calibration run (see
    # `matcher.py`'s audit note). None means this record carries no
    # larger tier than `cover_url` already is, which is what a frontend
    # keys "no hover" on.
    cover_url_full: str | None = None
    # The fields below are display only, for telling apart candidates
    # whose covers and titles read identically: the same issue in a
    # reprint volume, a foreign edition, or a collected edition. No
    # signal reads them. `series_publisher` is deliberately not
    # `publisher`: `s_publisher` scores that one, and filling it would
    # move every score.
    #
    # The year the series began ("Bladehawk (2016)"). Metron's issue rows
    # carry it; ComicVine's come from the volume row the two-step search
    # already fetched, so its id-only paths leave it None.
    series_start_year: int | None = None
    # The series' publisher, its issue count and its publication format
    # ("Trade Paperback", "One-Shot"). ComicVine fills the first two from
    # the volume row and has no format. Metron fills all three only from
    # `enrich_prompt_candidates`, which pays for a series lookup only
    # when titles would otherwise collide.
    series_publisher: str | None = None
    series_issue_count: int | None = None
    series_type: str | None = None
    # The issue's own title and one-line description (ComicVine's
    # `name` and `deck`). Metron's search rows carry neither.
    issue_title: str | None = None
    issue_summary: str | None = None


@dataclass(frozen=True, slots=True)
class Candidate:
    """One search result, post-ranking."""

    source: str
    issue_id: int
    summary: CandidateSummary
    raw: dict[str, Any] = field(default_factory=dict)
    metadata_score: float = 0.0
    cover_score: float | None = None
    score: float = 0.0
    url: str = ""
    precomputed_cover_hash: str | None = None
    # Variant cover images the source's search row carried for free
    # (ComicVine's `associated_images`). The matcher downloads them only
    # for its second look, when no main cover was close to the comic's.
    alternate_cover_urls: tuple[str, ...] = ()
    # True once the matcher tried to hash this candidate's cover, whatever
    # came of it. With `cover_score` it forms a tri-state the tiebreak
    # needs: scored (attempted, comparable), attempted-but-unscored (the
    # candidate has no usable cover — a real absence of signal), and
    # never-attempted (outside the hashing top-K, so its absence is our
    # cost cap talking, not the data).
    cover_hash_attempted: bool = False
    # Which pair of images produced `cover_score` when the matcher's
    # second look found it ("page 2", "right half", "variant cover"), for
    # the log and the calibration report. None means the comic's first
    # page against the candidate's main cover.
    cover_alternate: str | None = None
    # The parent container's id — CV's `volume.id`, Metron's `series.id`.
    # Two issues sharing a volume_id are siblings in the same series run;
    # this is what calibration uses to distinguish "variant cover of the
    # same issue" (same volume_id) from "wrong-series collision" (different
    # volume_ids that happen to share a name like "Wardens"). Sources set
    # this when constructing the candidate; left as None for sources that
    # don't expose it.
    volume_id: int | None = None


_INT_RE = re.compile(r"^\d+$")
_LEADING_DIGITS_RE = re.compile(r"^(\d+)(.*)$")


def parse_issue_int(raw: Any) -> int | None:
    """
    Return the integer form of an issue number when parseable.

    Strips leading zeros (`001` → `1`); returns None for non-numeric forms
    like `1a`, `1.5`, `0a`, `Special`, etc.
    """
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or not _INT_RE.match(s):
        return None
    return int(s)


def strip_issue_leading_zeros(raw: str | None) -> str | None:
    """
    Strip leading zeros from an issue number string, preserving any suffix.

    Used when building API search params: comicvine, metron, etc. expect
    `7` not `007`. Variant suffixes (`a`, `.5`) survive unchanged.

    Examples:
        "007" → "7"
        "001a" → "1a"
        "0" → "0"
        "1.5" → "1.5"
        "Special" → "Special"
        None → None

    """
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return s
    m = _LEADING_DIGITS_RE.match(s)
    if not m:
        return s
    digits, rest = m.groups()
    stripped = digits.lstrip("0") or "0"
    return stripped + rest


def parse_year(raw: Any) -> int | None:
    """Pull a 4-digit year out of a date-ish input."""
    if raw is None:
        return None
    s = str(raw).strip()
    m = re.search(r"\b(\d{4})\b", s)
    return int(m.group(1)) if m else None


def _resolve_volume(md: dict) -> int | None:
    """
    Extract `comicbox.volume.number` as an int, defensively.

    Rejects 4-digit year-shaped values (1900-2100). The
    [ComicInfo.xml convention](https://anansi-project.github.io/docs/comicinfo/documentation#volume)
    of using the year-of-first-issue as the volume number is widespread
    (comictagger writes it that way), but Metron's `series_volume`
    filter expects an ordinal (1, 2, 3 — "Vol. N of M"). Sending the
    year as `series_volume` matches no issues and wastes API budget on
    the wide fallback.

    A real volume "Vol. 2019 of 9999" doesn't exist in the wild —
    real ordinal volumes are well under 50 in practice. Treating
    1900-2100 as "year masquerading as volume" is safe and matches the
    failure mode we actually see.
    """
    raw = glom(md, "comicbox.volume.number", default=None)
    if raw is None:
        return None
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return None
    if 1900 <= v <= 2100:  # noqa: PLR2004 — year range, not a magic threshold
        return None
    return v


_SIMPLE_PROFILE_PATHS: Final[tuple[tuple[str, str], ...]] = (
    ("series", "comicbox.series.name"),
    ("issue", "comicbox.issue.name"),
    ("publisher", "comicbox.publisher.name"),
    ("page_count", "comicbox.page_count"),
)


def accumulate_profile_fields(fields: dict[str, Any], md: dict) -> None:
    """
    Last-wins accumulation of profile fields across normalized sources.

    Callers feed sources in `MetadataSources` enum order, which is the
    same order the main merge overlays them (`box/merge.py`,
    `_set_merged_metadata`) — and that merge is last-wins: a
    higher-precedence source overwrites an earlier one. So a later source
    that supplies a field overwrites the value already collected, which
    is why embedded archive files (`ARCHIVE_FILE`) beat the filename
    parse (`ARCHIVE_FILENAME`) here, matching the merged metadata the rest
    of comicbox produces. A later source that *lacks* the field leaves the
    earlier value intact (the truthiness guards below), so absent embedded
    fields still fall back to the filename.
    """
    for field_name, path in _SIMPLE_PROFILE_PATHS:
        if v := glom(md, path, default=None):
            fields[field_name] = v
    raw_year = glom(md, "comicbox.date.year", default=None) or glom(
        md, "comicbox.date.cover_date", default=None
    )
    if (parsed := parse_year(raw_year)) is not None:
        fields["year"] = parsed
    raw_start = glom(md, "comicbox.series.start_year", default=None)
    if (parsed_start := parse_year(raw_start)) is not None:
        fields["series_start_year"] = parsed_start
    if (v := _resolve_volume(md)) is not None:
        fields["volume"] = v
