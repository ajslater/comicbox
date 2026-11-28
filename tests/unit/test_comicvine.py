"""ComicVine online-source tests."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from simyan.errors import RateLimitError

from comicbox.config.online.settings import (
    Effort,
    OnlineSettings,
    OnlineSourceCredentials,
    OnlineSourceTuning,
    OnlineTuningSettings,
)
from comicbox.formats.base.online.profile import ComicProfile
from comicbox.formats.comicvine_api.online_source import (
    ComicVineOnlineSource,
)
from tests.util.comicvine_source import (
    FakeBasicIssue,
    FakeBasicVolume,
    FakeCV,
    FakeImage,
    make_cv_source,
)

if TYPE_CHECKING:
    import pytest

if sys.version_info >= (3, 12):
    from typing import override  # pyright: ignore[reportUnreachable]
else:
    from typing_extensions import override


class _HintedRateLimitError(RateLimitError):
    """
    Real simyan RateLimitError plus the ``retry_after`` duck attribute.

    simyan sets no such attribute (mokkari does); the decorator's generic
    hint probe picks it up regardless of library, and a tiny hint keeps
    the real sleep path fast. The classifier still sees a genuine simyan
    ``RateLimitError`` instance.
    """

    def __init__(
        self, message: str = "Rate limit exceeded", retry_after: float = 0.001
    ) -> None:
        super().__init__(message)
        self.retry_after = retry_after


# ------------------------------------------ two-step volume → issues search


def test_search_returns_empty_with_no_series(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_cv = FakeCV(volumes=[], issues_by_volume={})
    src = make_cv_source(monkeypatch, fake_cv)
    profile = ComicProfile(issue="7", issue_int=7, year=1952)
    assert src.search(profile) == []
    # No volume search either — there's nothing to search by.
    assert fake_cv.search_volumes_calls == []


def test_search_volumes_via_full_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Volume discovery uses CV full-text search (more punctuation-tolerant)."""
    fake_cv = FakeCV(volumes=[], issues_by_volume={})
    src = make_cv_source(monkeypatch, fake_cv)
    profile = ComicProfile(series="GI Joe", issue="7", issue_int=7, year=1952)
    src.search(profile)
    assert len(fake_cv.search_volumes_calls) == 1
    call = fake_cv.search_volumes_calls[0]
    assert call["query"] == "GI Joe"


def test_narrow_filter_unions_with_fuzzy_no_year_skips_narrow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """profile.year=None → only fuzzy runs; narrow skipped (no anchor)."""
    fake_cv = FakeCV(
        volumes=[FakeBasicVolume(vid=100, name="X")],
        issues_by_volume={},
        filter_volumes=[FakeBasicVolume(vid=999, name="X-by-author")],
    )
    src = make_cv_source(monkeypatch, fake_cv)
    profile = ComicProfile(series="X", issue="1", issue_int=1, year=None)
    src.search(profile)
    assert fake_cv.list_volumes_calls == []
    assert len(fake_cv.search_volumes_calls) == 1


def test_narrow_filter_unions_with_fuzzy_both_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """profile.year set → both narrow and fuzzy run; results union'd."""
    fuzzy_vol = FakeBasicVolume(vid=22947, name="Conan the Barbarian")
    narrow_vol = FakeBasicVolume(vid=910095, name="Conan by Jim Zub")
    issues = {
        22947: [FakeBasicIssue(iid=1, number="1", volume_name=fuzzy_vol.name)],
        910095: [FakeBasicIssue(iid=2, number="1", volume_name=narrow_vol.name)],
    }
    fake_cv = FakeCV(
        volumes=[fuzzy_vol],
        issues_by_volume=issues,
        filter_volumes=[narrow_vol],
    )
    src = make_cv_source(monkeypatch, fake_cv)
    profile = ComicProfile(
        series="Conan the Barbarian", issue="1", issue_int=1, year=2021
    )
    candidates = src.search(profile)
    # BOTH calls fired (union).
    assert len(fake_cv.search_volumes_calls) == 1
    assert len(fake_cv.list_volumes_calls) == 1
    # Candidates from BOTH volumes — fuzzy preserved, narrow added.
    issue_ids = {c.issue_id for c in candidates}
    assert issue_ids == {1, 2}


def test_narrow_dedups_overlapping_volume_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same volume in both narrow + fuzzy → list_issues called once for it."""
    shared = FakeBasicVolume(vid=42, name="Shared")
    issues = {42: [FakeBasicIssue(iid=1, number="1", volume_name="Shared")]}
    fake_cv = FakeCV(
        volumes=[shared],
        issues_by_volume=issues,
        filter_volumes=[shared],  # same volume_id
    )
    src = make_cv_source(monkeypatch, fake_cv)
    profile = ComicProfile(series="Shared", issue="1", issue_int=1, year=2021)
    src.search(profile)
    # Only one list_issues call for the shared volume id (dedup'd).
    list_issues_volumes = [
        int(clause.split(":", 1)[1])
        for call in fake_cv.list_issues_calls
        for clause in call.get("filter", "").split(",")
        if clause.startswith("volume:")
    ]
    assert list_issues_volumes.count(42) == 1


def test_narrow_failure_falls_back_to_fuzzy_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Narrow call raises → log + use fuzzy results only (degraded mode)."""
    fuzzy_vol = FakeBasicVolume(vid=100, name="X")
    issues = {100: [FakeBasicIssue(iid=1, number="1", volume_name="X")]}

    class _FailingNarrow(FakeCV):
        @override
        def list_volumes(self, params=None, max_results=500):
            self.list_volumes_calls.append(params or {})
            msg = "permanent narrow failure"
            raise ValueError(msg)  # ValueError is non-retriable

    fake_cv = _FailingNarrow(volumes=[fuzzy_vol], issues_by_volume=issues)
    src = make_cv_source(monkeypatch, fake_cv)
    profile = ComicProfile(series="X", issue="1", issue_int=1, year=2021)
    candidates = src.search(profile)
    # Narrow was tried (and failed).
    assert len(fake_cv.list_volumes_calls) == 1
    # Fuzzy still ran and returned candidates.
    assert [c.issue_id for c in candidates] == [1]


def test_search_retries_volume_search_on_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    `session.search_volumes(...)` is now retry-wrapped.

    Pre-fix: a `RateLimitError` from CV's volume search propagated up
    through `except Exception: ... raise`, dropping the whole fixture's
    candidate set. Mirrors the Metron `series_list` fix from the same
    2026-05-15-stress-100 audit pass.
    """
    vol1 = FakeBasicVolume(vid=100, name="A")
    issues = {100: [FakeBasicIssue(iid=5001, number="1", volume_name="A")]}

    class _RateLimitedCV(FakeCV):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self._fail_count = 0

        @override
        def search_volumes(self, query, max_results=500):
            if self._fail_count < 1:
                self.search_volumes_calls.append(
                    {"query": query, "max_results": max_results}
                )
                self._fail_count += 1
                raise _HintedRateLimitError
            return super().search_volumes(query, max_results)

    fake_cv = _RateLimitedCV(volumes=[vol1], issues_by_volume=issues)
    src = make_cv_source(monkeypatch, fake_cv)
    profile = ComicProfile(series="A", issue="1", issue_int=1)
    candidates = src.search(profile)
    # The retry succeeded — we got the issue.
    assert [c.issue_id for c in candidates] == [5001]
    # Two search calls happened: the rate-limited one + the replay.
    assert len(fake_cv.search_volumes_calls) == 2


def _make_cv_source_with_series_id(
    monkeypatch: pytest.MonkeyPatch, fake_cv: FakeCV, series_id: int
) -> ComicVineOnlineSource:
    from comicbox.config.online.settings import OnlineLookupSettings

    creds = OnlineSourceCredentials(key="test-key")
    settings = OnlineSettings(
        lookup=OnlineLookupSettings(series_ids={"comicvine": series_id})
    )
    src = ComicVineOnlineSource(creds, settings)
    monkeypatch.setattr(src, "_get_session", lambda: fake_cv)
    return src


def test_search_series_id_skips_volume_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--series-id comicvine:NNN skips the volume search call entirely."""
    issues = {500: [FakeBasicIssue(iid=9001, number="7", volume_name="Direct")]}
    fake_cv = FakeCV(volumes=[], issues_by_volume=issues)
    src = _make_cv_source_with_series_id(monkeypatch, fake_cv, series_id=500)
    profile = ComicProfile(series="GI Joe", issue="007", issue_int=7, year=1952)
    candidates = src.search(profile)

    # The volume-search step was skipped.
    assert fake_cv.search_volumes_calls == []
    # list_issues ran exactly once with the explicit volume id in the filter.
    assert len(fake_cv.list_issues_calls) == 1
    filter_str = fake_cv.list_issues_calls[0].get("filter", "")
    assert "volume:500" in filter_str
    assert "issue_number:7" in filter_str  # leading zeros stripped
    assert [c.issue_id for c in candidates] == [9001]


def test_search_two_step_returns_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vol1 = FakeBasicVolume(vid=100, name="G.I. Joe")
    vol2 = FakeBasicVolume(vid=101, name="GI Joe Vol. 2")
    issues = {
        100: [FakeBasicIssue(iid=5001, number="7", volume_name="G.I. Joe")],
        101: [FakeBasicIssue(iid=5002, number="7", volume_name="GI Joe Vol. 2")],
    }
    fake_cv = FakeCV(volumes=[vol1, vol2], issues_by_volume=issues)
    src = make_cv_source(monkeypatch, fake_cv)
    profile = ComicProfile(series="GI Joe", issue="007", issue_int=7, year=1952)
    candidates = src.search(profile)
    assert len(candidates) == 2
    assert {c.issue_id for c in candidates} == {5001, 5002}
    # Issue number was leading-zero-stripped.
    issue_filters = [c.get("filter", "") for c in fake_cv.list_issues_calls]
    assert all("issue_number:7" in f for f in issue_filters)
    # Volume id flowed through.
    assert any("volume:100" in f for f in issue_filters)
    assert any("volume:101" in f for f in issue_filters)
    # Series name on candidates comes from the (CV-canonical) volume name,
    # not the user's punctuation-thin profile.series.
    assert {c.summary.series for c in candidates} == {"G.I. Joe", "GI Joe Vol. 2"}
    # Cover URL fell through to the first available preference (`thumbnail`).
    assert all(c.summary.cover_url == FakeImage.thumbnail for c in candidates)


def test_search_candidates_carry_volume_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Volume aliases ride onto the candidates for the matcher's series signal."""
    vol = FakeBasicVolume(vid=100, name="G.I. Joe", aliases="GI Joe\n\n Joe ")
    issues = {100: [FakeBasicIssue(iid=5001, number="7", volume_name="G.I. Joe")]}
    fake_cv = FakeCV(volumes=[vol], issues_by_volume=issues)
    src = make_cv_source(monkeypatch, fake_cv)
    profile = ComicProfile(series="GI Joe", issue="007", issue_int=7, year=1952)
    candidates = src.search(profile)
    assert [c.summary.alt_series for c in candidates] == [("GI Joe", "Joe")]


def test_search_series_id_candidates_have_no_alt_series(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The --series-id fast path has no volume object, so no aliases."""
    issues = {500: [FakeBasicIssue(iid=9001, number="7", volume_name="Direct")]}
    fake_cv = FakeCV(volumes=[], issues_by_volume=issues)
    src = _make_cv_source_with_series_id(monkeypatch, fake_cv, series_id=500)
    profile = ComicProfile(series="GI Joe", issue="007", issue_int=7, year=1952)
    candidates = src.search(profile)
    assert [c.summary.alt_series for c in candidates] == [()]


def test_search_candidates_carry_volume_facts_title_and_deck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The volume row and issue row already fetched ride onto the summary.

    They tell apart candidates whose titles read identically, at no
    extra request. The deck is HTML-stripped and trimmed.
    """
    vol = FakeBasicVolume(
        vid=100,
        name="Bladehawk",
        start_year=2016,
        publisher="DC Comics",
        issue_count=85,
    )
    issue = FakeBasicIssue(
        iid=5001,
        number="1",
        volume_name="Bladehawk",
        cover_year=2016,
        name=" I Am Gotham, Part One ",
        summary="<p>A new hero arrives.</p> ",
    )
    fake_cv = FakeCV(volumes=[vol], issues_by_volume={100: [issue]})
    src = make_cv_source(monkeypatch, fake_cv)
    profile = ComicProfile(series="Bladehawk", issue="1", issue_int=1, year=2016)

    [cand] = src.search(profile)

    summary = cand.summary
    assert summary.series_start_year == 2016
    assert summary.series_publisher == "DC Comics"
    assert summary.series_issue_count == 85
    assert summary.issue_title == "I Am Gotham, Part One"
    assert summary.issue_summary == "A new hero arrives."
    # Display only: the scored field stays unset, so scores don't move.
    assert summary.publisher is None


def test_search_series_id_candidates_have_no_volume_facts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fast path has no volume row, but the issue row still has a title."""
    issue = FakeBasicIssue(
        iid=9001, number="7", volume_name="Direct", name="Title", summary="  "
    )
    fake_cv = FakeCV(volumes=[], issues_by_volume={500: [issue]})
    src = _make_cv_source_with_series_id(monkeypatch, fake_cv, series_id=500)
    profile = ComicProfile(series="GI Joe", issue="007", issue_int=7, year=1952)

    [cand] = src.search(profile)

    summary = cand.summary
    assert summary.series_start_year is None
    assert summary.series_publisher is None
    assert summary.series_issue_count is None
    assert summary.issue_title == "Title"
    # A blank deck reads as absent, not as an empty line.
    assert summary.issue_summary is None


def test_search_alias_rescues_volume_from_prefilter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A localized volume survives the pre-call name gate via its alias."""
    vol = FakeBasicVolume(vid=100, name="Shingeki no Kyojin", aliases="Attack on Titan")
    issues = {
        100: [FakeBasicIssue(iid=5001, number="7", volume_name="Shingeki no Kyojin")]
    }
    fake_cv = FakeCV(volumes=[vol], issues_by_volume=issues)
    creds = OnlineSourceCredentials(key="test-key")
    # MINIMAL resolves the pre-filter threshold to 0.7, which the volume's
    # own name cannot clear against this profile.
    settings = OnlineSettings(
        tuning=OnlineTuningSettings(
            per_source={"comicvine": OnlineSourceTuning(effort=Effort.MINIMAL)}
        )
    )
    src = ComicVineOnlineSource(creds, settings)
    monkeypatch.setattr(src, "_get_session", lambda: fake_cv)
    profile = ComicProfile(
        series="Attack on Titan", issue="007", issue_int=7, year=1952
    )
    candidates = src.search(profile)

    assert len(fake_cv.list_issues_calls) == 1
    assert [c.issue_id for c in candidates] == [5001]


# -------------------------------------------- get(issue_id) → volume publisher


class _FakeGenericEntry:
    """Mock simyan GenericEntry (publisher / volume sub-object)."""

    def __init__(self, eid: int, name: str) -> None:
        self.id = eid
        self.name = name

    def model_dump(self, mode: str = "json") -> dict:
        return {"id": self.id, "name": self.name}


class _FakeFullIssue:
    """Mock simyan Issue returned by get_issue (richer than BasicIssue)."""

    def __init__(self, iid: int, volume: _FakeGenericEntry) -> None:
        self.id = iid
        self.volume = volume

    def model_dump(self, mode: str = "json") -> dict:
        return {
            "id": self.id,
            "volume": {"id": self.volume.id, "name": self.volume.name},
        }


class _FakeFullVolume:
    """Mock simyan Volume returned by get_volume (carries publisher)."""

    def __init__(
        self,
        vid: int,
        name: str,
        publisher: _FakeGenericEntry | None,
        aliases: str | None = None,
        *,
        start_year: int | None = None,
        issue_count: int | None = None,
        description: str | None = None,
        summary: str | None = None,
    ) -> None:
        self.id = vid
        self.name = name
        self.publisher = publisher
        self.aliases = aliases
        self.start_year = start_year
        self.issue_count = issue_count
        self.description = description
        # simyan's name for CV's short `deck`.
        self.summary = summary


class _FakeCVForGet:
    """Mock simyan.Comicvine for the get(issue_id) path."""

    def __init__(
        self,
        issue: _FakeFullIssue,
        volume: _FakeFullVolume | None,
    ) -> None:
        self._issue = issue
        self._volume = volume
        self.get_issue_calls: list[int] = []
        self.get_volume_calls: list[int] = []

    def get_issue(self, issue_id: int) -> _FakeFullIssue:
        self.get_issue_calls.append(issue_id)
        return self._issue

    def get_volume(self, volume_id: int) -> _FakeFullVolume:
        self.get_volume_calls.append(volume_id)
        if self._volume is None:
            # ValueError is in `_NON_RETRIABLE` so the retry decorator
            # passes it through unchanged. That matches the test's
            # intent (graceful degradation on a permanent failure)
            # rather than triggering the rate-limit retry path, which
            # has its own dedicated test below.
            msg = f"no fake volume for {volume_id}"
            raise ValueError(msg)
        return self._volume


def _make_cv_source_for_get(
    monkeypatch: pytest.MonkeyPatch, fake_cv: _FakeCVForGet
) -> ComicVineOnlineSource:
    creds = OnlineSourceCredentials(key="test-key")
    settings = OnlineSettings()
    src = ComicVineOnlineSource(creds, settings)
    monkeypatch.setattr(src, "_get_session", lambda: fake_cv)
    return src


def test_get_injects_publisher_from_volume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """get() augments the issue dump with publisher fetched via get_volume."""
    publisher = _FakeGenericEntry(eid=10, name="Marvel")
    issue = _FakeFullIssue(iid=42, volume=_FakeGenericEntry(eid=999, name="Z-Men"))
    volume = _FakeFullVolume(vid=999, name="Z-Men", publisher=publisher)
    fake_cv = _FakeCVForGet(issue=issue, volume=volume)
    src = _make_cv_source_for_get(monkeypatch, fake_cv)

    payload = src.get(42)

    assert fake_cv.get_issue_calls == [42]
    assert fake_cv.get_volume_calls == [999]
    assert payload["publisher"] == {"id": 10, "name": "Marvel"}


def test_get_injects_volume_aliases(monkeypatch: pytest.MonkeyPatch) -> None:
    """Aliases ride along on the volume fetch get() already makes."""
    issue = _FakeFullIssue(iid=42, volume=_FakeGenericEntry(eid=999, name="Z-Men"))
    volume = _FakeFullVolume(
        vid=999,
        name="Z-Men",
        publisher=None,
        aliases="Uncanny Z-Men\nThe Z-Men",
    )
    fake_cv = _FakeCVForGet(issue=issue, volume=volume)
    src = _make_cv_source_for_get(monkeypatch, fake_cv)

    payload = src.get(42)

    # No extra API call — the same get_volume that chases the publisher.
    assert fake_cv.get_volume_calls == [999]
    assert payload["volume"]["aliases"] == "Uncanny Z-Men\nThe Z-Men"


def test_get_injects_volume_series_details(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start year, issue count and description ride the same volume fetch."""
    issue = _FakeFullIssue(iid=42, volume=_FakeGenericEntry(eid=999, name="Z-Men"))
    volume = _FakeFullVolume(
        vid=999,
        name="Z-Men",
        publisher=None,
        start_year=1963,
        issue_count=544,
        description="<p>Marvel's mutants.</p>",
        summary="Mutants.",
    )
    fake_cv = _FakeCVForGet(issue=issue, volume=volume)
    src = _make_cv_source_for_get(monkeypatch, fake_cv)

    payload = src.get(42)

    assert fake_cv.get_volume_calls == [999]
    vol = payload["volume"]
    assert vol["start_year"] == 1963
    assert vol["issue_count"] == 544
    assert vol["description"] == "<p>Marvel's mutants.</p>"


def test_get_falls_back_to_volume_deck(monkeypatch: pytest.MonkeyPatch) -> None:
    """A volume with no description offers its short deck instead."""
    issue = _FakeFullIssue(iid=42, volume=_FakeGenericEntry(eid=999, name="Z-Men"))
    volume = _FakeFullVolume(vid=999, name="Z-Men", publisher=None, summary="Mutants.")
    fake_cv = _FakeCVForGet(issue=issue, volume=volume)
    src = _make_cv_source_for_get(monkeypatch, fake_cv)

    assert src.get(42)["volume"]["description"] == "Mutants."


def test_get_omits_publisher_when_volume_has_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A volume without a publisher leaves the dump unchanged."""
    issue = _FakeFullIssue(iid=42, volume=_FakeGenericEntry(eid=999, name="Z-Men"))
    volume = _FakeFullVolume(vid=999, name="Z-Men", publisher=None)
    fake_cv = _FakeCVForGet(issue=issue, volume=volume)
    src = _make_cv_source_for_get(monkeypatch, fake_cv)

    payload = src.get(42)
    assert "publisher" not in payload
    # No aliases or series detail on the volume → nothing injected.
    assert not {"aliases", "start_year", "issue_count", "description"} & set(
        payload["volume"]
    )


def test_get_handles_get_volume_failure_gracefully(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If get_volume raises, the issue dump still comes back (sans publisher)."""
    issue = _FakeFullIssue(iid=42, volume=_FakeGenericEntry(eid=999, name="Z-Men"))
    fake_cv = _FakeCVForGet(issue=issue, volume=None)  # → get_volume raises
    src = _make_cv_source_for_get(monkeypatch, fake_cv)

    payload = src.get(42)
    assert payload["id"] == 42
    assert "publisher" not in payload
    # The issue fetch itself wasn't disrupted.
    assert fake_cv.get_issue_calls == [42]
    assert fake_cv.get_volume_calls == [999]


def test_get_retries_get_volume_on_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    `get_volume`'s rate-limit hits replay transparently.

    Pre-fix: the inner `try/except` in `get()` swallowed ALL exceptions
    from `get_volume`, including `RateLimitError`. Under -j N cold-cache
    contention, that silently dropped publisher fields on every
    rate-limit hit. With `_get_volume_with_retry`, rate-limit errors
    retry inside the helper; only terminal failures (404, retries
    exhausted) hit the outer `except: warn`.
    """
    issue = _FakeFullIssue(iid=42, volume=_FakeGenericEntry(eid=999, name="Z-Men"))
    volume = _FakeFullVolume(
        vid=999, name="Z-Men", publisher=_FakeGenericEntry(eid=1, name="Marvel")
    )

    class _RateLimitedGetCV(_FakeCVForGet):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self._fail_count = 0

        @override
        def get_volume(self, volume_id: int) -> _FakeFullVolume:
            if self._fail_count < 1:
                self.get_volume_calls.append(volume_id)
                self._fail_count += 1
                raise _HintedRateLimitError
            return super().get_volume(volume_id)

    fake_cv = _RateLimitedGetCV(issue=issue, volume=volume)
    src = _make_cv_source_for_get(monkeypatch, fake_cv)

    payload = src.get(42)
    # The retry succeeded — publisher came through.
    assert payload["id"] == 42
    assert payload.get("publisher", {}).get("name") == "Marvel"
    # Two get_volume calls: the rate-limited one + the replay.
    assert fake_cv.get_volume_calls == [999, 999]


# ----------------------------------------- cover_date year-window filter


def test_search_includes_cover_date_window_when_year_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """profile.year → cover_date:Y-2-01-01|Y+2-12-31 in the issue filter."""
    vol = FakeBasicVolume(vid=100, name="Lila Lane")
    issues = {100: [FakeBasicIssue(iid=1, number="1", volume_name="Lila Lane")]}
    fake_cv = FakeCV(volumes=[vol], issues_by_volume=issues)
    src = make_cv_source(monkeypatch, fake_cv)
    profile = ComicProfile(series="Lila Lane", issue="1", issue_int=1, year=2019)
    src.search(profile)
    # First (and only) per-volume call carries the cover_date window.
    [call] = fake_cv.list_issues_calls
    assert "cover_date:2017-01-01|2021-12-31" in call.get("filter", "")


def test_search_omits_cover_date_when_no_year(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """profile.year=None → no cover_date filter (we have no year to gate on)."""
    vol = FakeBasicVolume(vid=100, name="Lila Lane")
    issues = {100: [FakeBasicIssue(iid=1, number="1", volume_name="Lila Lane")]}
    fake_cv = FakeCV(volumes=[vol], issues_by_volume=issues)
    src = make_cv_source(monkeypatch, fake_cv)
    profile = ComicProfile(series="Lila Lane", issue="1", issue_int=1, year=None)
    src.search(profile)
    [call] = fake_cv.list_issues_calls
    assert "cover_date" not in call.get("filter", "")


def test_search_retries_without_year_when_year_filter_returns_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    CV may have issues without cover_date set; fall back so we don't drop them.

    The fake's `list_issues` ignores cover_date filters by design — but we
    want to verify the retry happens. To do that we make a fake that
    *does* honor cover_date and returns empty under it: that triggers
    the year=None fallback.
    """
    vol = FakeBasicVolume(vid=100, name="Lila Lane")
    real_issue = FakeBasicIssue(iid=42, number="1", volume_name="Lila Lane")

    class _YearFilterCV(FakeCV):
        @override
        def list_issues(self, params=None, max_results=500):
            params = params or {}
            self.list_issues_calls.append(params)
            filter_str = params.get("filter", "")
            # First call has cover_date filter → return empty.
            # Second call doesn't → return the real issue.
            if "cover_date:" in filter_str:
                return []
            return [real_issue]

    fake_cv = _YearFilterCV(volumes=[vol], issues_by_volume={})
    src = make_cv_source(monkeypatch, fake_cv)
    profile = ComicProfile(series="Lila Lane", issue="1", issue_int=1, year=2019)
    candidates = src.search(profile)
    assert [c.issue_id for c in candidates] == [42]
    assert len(fake_cv.list_issues_calls) == 2
    assert "cover_date:" in fake_cv.list_issues_calls[0].get("filter", "")
    assert "cover_date:" not in fake_cv.list_issues_calls[1].get("filter", "")


# --------------------------------------- volume-predates-comic skip filter


def test_volume_predates_comic_basic() -> None:
    """Volume started after comic year + slop → predates."""
    src = ComicVineOnlineSource(OnlineSourceCredentials(key="x"), OnlineSettings())
    # 1987 comic, 2008 volume → predates by 21y.
    assert src._volume_predates_comic(2008, 1987) is True
    # 1987 comic, 1986 volume → not predates (volume started earlier, fine).
    assert src._volume_predates_comic(1986, 1987) is False
    # 1987 comic, 1987 volume → same year, fine.
    assert src._volume_predates_comic(1987, 1987) is False
    # Slop tolerance: 1987 comic, 1988 volume → diff=1, within slop.
    assert src._volume_predates_comic(1988, 1987) is False
    # Slop tolerance: 1987 comic, 1989 volume → diff=2, beyond slop.
    assert src._volume_predates_comic(1989, 1987) is True


def test_volume_predates_comic_none_inputs_keep_volume() -> None:
    """Missing data → keep the volume (don't drop on uncertainty)."""
    src = ComicVineOnlineSource(OnlineSourceCredentials(key="x"), OnlineSettings())
    assert src._volume_predates_comic(None, 1987) is False
    assert src._volume_predates_comic(2008, None) is False
    assert src._volume_predates_comic(None, None) is False


def test_search_skips_volumes_started_after_comic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Wardens-shaped case: 1987 comic, reprint volume started 2008 is dropped.

    The matcher otherwise can't distinguish the reprint from the original
    — both candidates carry cover_date=1987, so all metadata signals
    score identically and the wrong volume wins on sort order.
    """
    # 1986 vol — keep (original); 2008 vol — skip (started after comic).
    vol_keep = FakeBasicVolume(vid=100, name="Wardens", start_year=1986)
    vol_skip = FakeBasicVolume(vid=200, name="Wardens Reprint", start_year=2008)
    issues = {
        100: [FakeBasicIssue(iid=27650, number="5", volume_name="Wardens")],
        200: [FakeBasicIssue(iid=476696, number="5", volume_name="Wardens Reprint")],
    }
    fake_cv = FakeCV(volumes=[vol_keep, vol_skip], issues_by_volume=issues)
    src = make_cv_source(monkeypatch, fake_cv)
    profile = ComicProfile(series="Wardens", issue="5", issue_int=5, year=1987)
    candidates = src.search(profile)

    # Only the original volume's issue survived.
    assert [c.issue_id for c in candidates] == [27650]
    # The skipped volume never received a list_issues call.
    filters = [c.get("filter", "") for c in fake_cv.list_issues_calls]
    assert any("volume:100" in f for f in filters)
    assert not any("volume:200" in f for f in filters)


def test_search_keeps_volume_when_start_year_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A volume with no start_year is kept (don't drop on missing data)."""
    vol = FakeBasicVolume(vid=100, name="Mystery Vol", start_year=None)
    issues = {100: [FakeBasicIssue(iid=1, number="1", volume_name="Mystery Vol")]}
    fake_cv = FakeCV(volumes=[vol], issues_by_volume=issues)
    src = make_cv_source(monkeypatch, fake_cv)
    profile = ComicProfile(series="Mystery Vol", issue="1", issue_int=1, year=1987)
    candidates = src.search(profile)
    assert [c.issue_id for c in candidates] == [1]


def test_search_keeps_volume_when_profile_year_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No profile.year → no basis to compare; all volumes kept."""
    # Volume started in 2020; absent a comic year we can't say it predates.
    vol = FakeBasicVolume(vid=100, name="Future Vol", start_year=2020)
    issues = {100: [FakeBasicIssue(iid=1, number="1", volume_name="Future Vol")]}
    fake_cv = FakeCV(volumes=[vol], issues_by_volume=issues)
    src = make_cv_source(monkeypatch, fake_cv)
    profile = ComicProfile(series="Future Vol", issue="1", issue_int=1, year=None)
    candidates = src.search(profile)
    assert [c.issue_id for c in candidates] == [1]


def test_search_keeps_long_running_volume(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 2020 issue from a volume that started in 1963 should NOT be dropped."""
    vol = FakeBasicVolume(vid=100, name="Agile Comics", start_year=1938)
    issues = {100: [FakeBasicIssue(iid=1, number="1000", volume_name="Agile Comics")]}
    fake_cv = FakeCV(volumes=[vol], issues_by_volume=issues)
    src = make_cv_source(monkeypatch, fake_cv)
    profile = ComicProfile(
        series="Agile Comics", issue="1000", issue_int=1000, year=2018
    )
    candidates = src.search(profile)
    assert [c.issue_id for c in candidates] == [1]


# --------------------------------------------- volume_id plumbing


def test_to_candidate_propagates_volume_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Candidates carry the parent volume.id (used by calibration diagnostics)."""
    vol = FakeBasicVolume(vid=10455, name="Wardens", start_year=1986)
    # FakeBasicIssue's internal volume defaults to vid=999; override
    # to match the parent volume the search step found, so the
    # `basic_issue.volume.id` plumbing has a meaningful value to read.
    issue = FakeBasicIssue(iid=27650, number="5", volume_name="Wardens")
    issue.volume = FakeBasicVolume(vid=10455, name="Wardens")
    fake_cv = FakeCV(volumes=[vol], issues_by_volume={10455: [issue]})
    src = make_cv_source(monkeypatch, fake_cv)
    profile = ComicProfile(series="Wardens", issue="5", issue_int=5, year=1987)
    [cand] = src.search(profile)
    assert cand.volume_id == 10455


# --------------------------------------------- rate-limit per-call retry


def test_list_issues_by_volume_retries_on_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Per-call retry honors the server's retry_after and replays the call.

    Before this fix, a `RateLimitError` from simyan was caught by the
    `search` loop's `except Exception: continue` and silently dropped
    that volume's issue data. With `@with_retry()` on
    `_list_issues_by_volume`, the retry decorator catches the error,
    sleeps the hinted duration, and replays the same call.
    """
    vol = FakeBasicVolume(vid=100, name="Foo", start_year=2020)
    issue = FakeBasicIssue(iid=5001, number="1", volume_name="Foo")

    class _RateLimitedCV(FakeCV):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # pyright: ignore[reportArgumentType], # ty: ignore[invalid-argument-type]
            self._fail_count = 0

        @override
        def list_issues(self, params=None, max_results=500):
            if self._fail_count < 1:
                self.list_issues_calls.append(dict(params or {}))
                self._fail_count += 1
                raise _HintedRateLimitError
            return super().list_issues(params, max_results)

    fake = _RateLimitedCV(volumes=[vol], issues_by_volume={100: [issue]})
    src = make_cv_source(monkeypatch, fake)
    profile = ComicProfile(series="Foo", issue="1", issue_int=1, year=2020)
    candidates = src.search(profile)
    assert [c.issue_id for c in candidates] == [5001]
    # Two list_issues calls: failed + replay.
    assert len(fake.list_issues_calls) == 2
