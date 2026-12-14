"""
The matcher's second look at covers, when the first pass came back weak.

A comic whose first page is within `ALTERNATE_TRIGGER_BITS` of some hashed
main cover ranks exactly as it did before the second look existed. Past
that, the first page's halves, then a few contenders' variant covers, then
pages 2 and 3, may lift a candidate's cover score, never lowering anyone's.
The look stops at the first step that lifts anyone.

Hashes here are built bit by bit (`_bits`) so every distance is exact.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from comicbox.formats.base.online.cover_hash import (
    ALTERNATE_ACCEPT_BITS,
    ALTERNATE_TRIGGER_BITS,
    HASH_BITS,
    AlternateHash,
)
from comicbox.formats.base.online.matcher import (
    OnlineMatcher,
    _apply_cover_hashing,
    final_score,
)
from comicbox.formats.base.online.profile import (
    Candidate,
    CandidateSummary,
    ComicProfile,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

_PAGE_0 = "0000000000000000"


def _bits(count: int, shift: int = 0) -> str:
    """Return a hash with ``count`` bits set from bit ``shift``: that far from page 0."""
    return f"{((1 << count) - 1) << shift:016x}"


def _far(count: int) -> str:
    """Return a hash ``count`` bits from page 0, set from the top bit down."""
    return _bits(count, HASH_BITS - count)


def _score_at(bits: int) -> float:
    return 1.0 - bits / HASH_BITS


def _half(phash: str, label: str = "right half") -> AlternateHash:
    return AlternateHash(phash, label, from_first_page=True)


def _page(phash: str, label: str = "page 2") -> AlternateHash:
    return AlternateHash(phash, label, from_first_page=False)


class _Covers:
    """Cover URLs and their hashes, recording each fetch."""

    def __init__(self, hashes: dict[str, str]) -> None:
        self.hashes = hashes
        self.batches: list[list[str]] = []

    @property
    def asked(self) -> list[str]:
        return [url for batch in self.batches for url in batch]

    def batch(self, urls: Sequence[str]) -> dict[str, str]:
        self.batches.append(list(urls))
        return {url: self.hashes[url] for url in urls if url in self.hashes}

    def one(self, url: str) -> str | None:
        self.batches.append([url])
        return self.hashes.get(url)


class _Alternates:
    """The comic's other images, counting how often they are asked for."""

    def __init__(self, *hashes: AlternateHash) -> None:
        self.hashes = hashes
        self.calls = 0

    def __call__(self) -> tuple[AlternateHash, ...]:
        self.calls += 1
        return self.hashes


def _candidate(
    issue_id: int,
    metadata_score: float,
    *,
    main: bool = True,
    variants: tuple[str, ...] = (),
) -> Candidate:
    """Build a pre-scored Comic Vine candidate, as `_apply_cover_hashing` gets them."""
    return Candidate(
        source="comicvine",
        issue_id=issue_id,
        summary=CandidateSummary(
            series="Foo Comics",
            issue="5",
            year=2020,
            publisher=None,
            page_count=None,
            cover_url=f"main-{issue_id}" if main else None,
            variant_label=None,
        ),
        metadata_score=metadata_score,
        score=metadata_score,
        volume_id=issue_id,
        alternate_cover_urls=variants,
    )


def _hash(
    candidates: list[Candidate],
    covers: _Covers,
    alternates: _Alternates | None,
    *,
    margin: float = 0.10,
) -> list[Candidate]:
    return _apply_cover_hashing(
        candidates,
        _PAGE_0,
        None,
        covers.batch,
        alternate_hash_provider=alternates,
        disambiguation_margin=margin,
    )


def _by_id(ranked: list[Candidate]) -> dict[int, Candidate]:
    return {c.issue_id: c for c in ranked}


# ------------------------------------------------------------ the trigger


@pytest.mark.parametrize(
    ("closest_bits", "looks_again"),
    [
        pytest.param(ALTERNATE_TRIGGER_BITS, False, id="at-the-trigger-is-strong"),
        pytest.param(ALTERNATE_TRIGGER_BITS + 1, True, id="past-the-trigger-is-weak"),
    ],
)
def test_strong_first_pass_costs_nothing(
    closest_bits: int, *, looks_again: bool
) -> None:
    """
    A main cover near page 0 means no alternates and no variant downloads.

    The variant below would match page 0 exactly, so a second look that
    ran would lift its candidate.
    """
    candidates = [_candidate(1, 0.9), _candidate(2, 0.9, variants=("variant-2",))]
    hashes = {"main-1": _far(closest_bits), "main-2": _far(30), "variant-2": _PAGE_0}
    covers = _Covers(hashes)
    alternates = _Alternates()

    ranked = _hash(candidates, covers, alternates)

    assert alternates.calls == int(looks_again)
    assert ("variant-2" in covers.asked) is looks_again
    if not looks_again:
        assert ranked == _hash(candidates, _Covers(hashes), None)


# ------------------------------------- step 1: the first page's halves


def test_half_match_lifts_without_downloading_variants() -> None:
    """
    A half of the first page near a main cover lifts; no variant is fetched.

    Candidate 2's variant would match the whole first page exactly, but the
    free step found a match first.
    """
    candidates = [
        _candidate(1, 0.9),
        _candidate(2, 0.9, variants=("variant-2",)),
    ]
    covers = _Covers({"main-1": _far(25), "main-2": _bits(30), "variant-2": _PAGE_0})
    alternates = _Alternates(_half(_bits(28)))

    ranked = _hash(candidates, covers, alternates)

    lifted = ranked[0]
    assert lifted.issue_id == 2
    assert lifted.cover_alternate == "right half"
    assert lifted.cover_score == pytest.approx(_score_at(2))
    assert lifted.score == pytest.approx(final_score(lifted, hash_used=True))
    assert ranked[1].cover_alternate is None
    assert ranked[1].cover_score == pytest.approx(_score_at(25))
    assert covers.asked == ["main-1", "main-2"]
    assert alternates.calls == 1


# ---------------------------- step 2: the first page against variants


def test_first_page_variant_beats_a_later_page_main_cover() -> None:
    """
    A collected edition whose third page is a single issue's cover.

    The single issue's main cover is page 3 exactly; the edition's own
    variant cover is 6 bits from the first page. The first page is the
    cover, so the edition is lifted and the single issue is left alone.
    """
    candidates = [
        _candidate(1, 0.92),
        _candidate(2, 0.90, variants=("variant-2",)),
    ]
    hashes = {"main-1": _far(25), "main-2": _far(30), "variant-2": _bits(6)}
    alternates = _Alternates(_page(_far(25), "page 3"))

    ranked = _hash(candidates, _Covers(hashes), alternates)
    without = _by_id(_hash(candidates, _Covers(hashes), None))

    edition, single = ranked
    assert edition.issue_id == 2
    assert edition.cover_alternate == "variant cover"
    assert edition.cover_score == pytest.approx(_score_at(6))
    assert single == without[1]


def _four_contenders() -> tuple[list[Candidate], dict[str, str]]:
    """
    Four tied candidates with two variants each, and every cover's hash.

    Candidate 3's second variant is 3 bits from page 0 and candidate 4's
    first is 1 bit away; every other cover is far.
    """
    candidates = [
        _candidate(i, 0.9, variants=(f"variant-{i}a", f"variant-{i}b"))
        for i in range(1, 5)
    ]
    hashes = {f"main-{i}": _far(25) for i in range(1, 5)}
    hashes |= {url: _far(40) for c in candidates for url in c.alternate_cover_urls}
    hashes |= {"variant-3b": _bits(3), "variant-4a": _bits(1)}
    return candidates, hashes


def test_variant_match_lifts_and_only_three_contenders_download() -> None:
    """
    The first three contenders' variants are fetched, in one batch.

    The fourth contender's variant would match page 0 at 1 bit, but it is
    past the cap, so it is never downloaded.
    """
    candidates, hashes = _four_contenders()
    covers = _Covers(hashes)
    alternates = _Alternates()

    ranked = _hash(candidates, covers, alternates)

    assert covers.batches[1] == [
        "variant-1a",
        "variant-1b",
        "variant-2a",
        "variant-2b",
        "variant-3a",
        "variant-3b",
    ]
    assert len(covers.batches) == 2
    assert alternates.calls == 1
    lifted = ranked[0]
    assert lifted.issue_id == 3
    assert lifted.cover_alternate == "variant cover"
    assert lifted.cover_score == pytest.approx(_score_at(3))
    assert _by_id(ranked)[4].cover_alternate is None


def test_contenders_stay_within_the_disambiguation_margin() -> None:
    """A candidate too far behind on metadata isn't worth a download."""
    candidates = [
        _candidate(1, 0.9, variants=("variant-1",)),
        _candidate(2, 0.75, variants=("variant-2",)),
    ]
    hashes = {"main-1": _far(25), "main-2": _far(25)}
    hashes |= {"variant-1": _far(40), "variant-2": _PAGE_0}
    covers = _Covers(hashes)

    ranked = _hash(candidates, covers, _Alternates(), margin=0.10)

    assert "variant-2" not in covers.asked
    assert "variant-1" in covers.asked
    assert all(c.cover_alternate is None for c in ranked)


def test_another_image_can_match_a_variant() -> None:
    """The label names both images when neither is page 0 or a main cover."""
    candidates = [_candidate(1, 0.9, variants=("variant-1",))]
    covers = _Covers({"main-1": _far(25), "variant-1": _bits(30, 10)})
    alternates = _Alternates(_half(_bits(28, 10)))

    (lifted,) = _hash(candidates, covers, alternates)

    assert lifted.cover_alternate == "right half vs variant cover"
    assert lifted.cover_score == pytest.approx(_score_at(2))


def test_variants_fall_back_to_the_per_url_fetcher() -> None:
    """With no batch fetcher, each variant is fetched on its own."""
    candidates = [_candidate(1, 0.9, variants=("variant-1",))]
    covers = _Covers({"main-1": _far(25), "variant-1": _bits(2)})

    (lifted,) = _apply_cover_hashing(
        candidates,
        _PAGE_0,
        covers.one,
        alternate_hash_provider=_Alternates(),
    )

    assert covers.asked == ["main-1", "variant-1"]
    assert lifted.cover_alternate == "variant cover"


def test_failed_variant_download_is_no_signal() -> None:
    """A variant that fails or won't resolve lifts nobody, and isn't an error."""
    candidates = [_candidate(1, 0.9, variants=("variant-1a", "variant-1b"))]
    covers = _Covers({"main-1": _far(25)})

    def fetch(url: str) -> str | None:
        if url == "variant-1a":
            reason = "connection reset"
            raise OSError(reason)
        return covers.one(url)

    (unlifted,) = _apply_cover_hashing(
        candidates, _PAGE_0, fetch, alternate_hash_provider=_Alternates()
    )

    assert covers.asked == ["main-1", "variant-1b"]
    assert unlifted.cover_alternate is None
    assert unlifted.cover_score == pytest.approx(_score_at(25))


# --------------------------------------------- steps 3 and 4: later pages


def test_page_two_lifts_when_variants_match_nothing() -> None:
    """Page 2 near a main cover lifts, after the variants found nothing."""
    candidates = [
        _candidate(1, 0.9),
        _candidate(2, 0.9, variants=("variant-2",)),
    ]
    hashes = {"main-1": _far(25), "main-2": _bits(30), "variant-2": _far(40)}
    covers = _Covers(hashes)

    ranked = _hash(candidates, covers, _Alternates(_page(_bits(28))))

    lifted = ranked[0]
    assert lifted.issue_id == 2
    assert lifted.cover_alternate == "page 2"
    assert lifted.cover_score == pytest.approx(_score_at(2))
    assert covers.batches == [["main-1", "main-2"], ["variant-2"]]


def test_page_two_lifts_with_no_download_when_nobody_has_variants() -> None:
    """With no variants to fetch, page 2 is compared for free."""
    candidates = [_candidate(1, 0.9), _candidate(2, 0.9)]
    covers = _Covers({"main-1": _far(25), "main-2": _bits(30)})

    ranked = _hash(candidates, covers, _Alternates(_page(_bits(28))))

    assert ranked[0].issue_id == 2
    assert ranked[0].cover_alternate == "page 2"
    assert covers.batches == [["main-1", "main-2"]]


def test_later_page_can_match_a_variant() -> None:
    """Page 2 against the variants step 2 fetched: no second download."""
    candidates = [_candidate(1, 0.9, variants=("variant-1",))]
    covers = _Covers({"main-1": _far(25), "variant-1": _bits(30, 10)})

    (lifted,) = _hash(candidates, covers, _Alternates(_page(_bits(28, 10))))

    assert lifted.cover_alternate == "page 2 vs variant cover"
    assert lifted.cover_score == pytest.approx(_score_at(2))
    assert covers.batches == [["main-1"], ["variant-1"]]


# ---------------------------------------------------------- the accept limit


@pytest.mark.parametrize(
    "bits",
    [
        pytest.param(ALTERNATE_ACCEPT_BITS, id="at-the-limit"),
        pytest.param(ALTERNATE_ACCEPT_BITS + 1, id="past-the-limit"),
    ],
)
def test_accept_limit(bits: int) -> None:
    """
    A pair counts at the accept limit and not one bit past it.

    At the limit, candidate 1's variant lifts it and the look stops before
    the later pages. Past it, every step runs and finds nothing: ranking
    and every score are what they are without the second look.
    """
    candidates = [
        _candidate(1, 0.9, variants=("variant-1",)),
        _candidate(2, 0.9, variants=("variant-2",)),
    ]
    hashes = {"main-1": _far(25), "main-2": _bits(30)}
    hashes |= {"variant-1": _far(bits), "variant-2": _far(40)}
    covers = _Covers(hashes)
    # Page 2 is `bits` from candidate 2's main cover.
    alternates = _Alternates(_page(_bits(30 + bits)))

    ranked = _hash(candidates, covers, alternates)
    without = _hash(candidates, _Covers(hashes), None)

    if bits > ALTERNATE_ACCEPT_BITS:
        assert ranked == without
        assert alternates.calls == 1
        assert "variant-1" in covers.asked
    else:
        assert _by_id(ranked)[1].cover_alternate == "variant cover"
        assert _by_id(ranked)[2].cover_alternate is None


# --------------------------------------------------------- scores never fall


def test_candidate_without_a_main_cover_can_be_lifted_by_a_variant() -> None:
    """No main cover hash, but a variant within the limit: lifted."""
    candidates = [
        _candidate(1, 0.85),
        _candidate(2, 0.80, main=False, variants=("variant-2",)),
    ]
    covers = _Covers({"main-1": _far(25), "variant-2": _bits(2)})

    ranked = _hash(candidates, covers, _Alternates())

    lifted = ranked[0]
    assert lifted.issue_id == 2
    assert lifted.cover_hash_attempted
    assert lifted.cover_alternate == "variant cover"
    assert lifted.cover_score == pytest.approx(_score_at(2))
    assert lifted.score == pytest.approx(0.8 * 0.80 + 0.2 * _score_at(2))


def test_no_score_is_lower_than_without_the_second_look() -> None:
    """
    Lifts only ever raise a score.

    Candidate 1 has no main cover, so it is scored on metadata alone;
    blending in its variant's match would lower it, so it is left as is.
    Candidate 2 is lifted; 3 has no variants; 4 is no contender.
    """
    candidates = [
        _candidate(1, 0.95, main=False, variants=("variant-1",)),
        _candidate(2, 0.90, variants=("variant-2",)),
        _candidate(3, 0.88),
        _candidate(4, 0.60, variants=("variant-4",)),
    ]
    hashes = {"main-2": _far(30), "main-3": _far(25), "main-4": _far(20)}
    hashes |= {
        "variant-1": _bits(ALTERNATE_ACCEPT_BITS),
        "variant-2": _bits(2),
        "variant-4": _PAGE_0,
    }
    alternates = _Alternates(_page(_bits(5, 40)))

    with_look = _by_id(_hash(candidates, _Covers(hashes), alternates))
    without = _by_id(_hash(candidates, _Covers(hashes), None))

    assert all(with_look[i].score >= without[i].score for i in without)
    assert with_look[2].score > without[2].score
    assert with_look[1] == without[1]
    assert with_look[3] == without[3]
    assert with_look[4] == without[4]


def test_rank_wires_the_second_look_through() -> None:
    """`OnlineMatcher.rank` passes the alternates and its margin down."""
    profile = ComicProfile(series="Foo Comics", issue="5", issue_int=5, year=2020)
    candidates = [_candidate(1, 0.0), _candidate(2, 0.0, variants=("variant-2",))]
    covers = _Covers({"main-1": _far(25), "main-2": _far(30), "variant-2": _bits(1)})
    alternates = _Alternates()

    ranked = OnlineMatcher().rank(
        profile,
        candidates,
        local_hash_provider=lambda: _PAGE_0,
        alternate_hash_provider=alternates,
        candidate_hash_batch_fetcher=covers.batch,
    )

    assert alternates.calls == 1
    assert ranked[0].issue_id == 2
    assert ranked[0].cover_alternate == "variant cover"
