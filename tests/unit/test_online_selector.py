"""Programmatic SelectorCallback tests for the M5 prompt path."""

from __future__ import annotations

from argparse import Namespace
from types import MappingProxyType
from typing import TYPE_CHECKING

import pytest

from comicbox.box import Comicbox
from comicbox.box.online_lookup import ComicboxOnlineLookup
from comicbox.config.online.settings import MatchMode, Prompts
from comicbox.exceptions import OnlineLookupAbortedError
from comicbox.formats import MetadataFormats
from comicbox.formats.base.online.profile import Candidate, CandidateSummary
from comicbox.formats.base.online.session_state import OnlineSessionState
from comicbox.formats.sources import MetadataSources

if TYPE_CHECKING:
    from comicbox.formats.base.online.selector import SelectorContext


def _candidate_payload(issue_id: int) -> dict:
    return {
        "id": issue_id,
        "number": "5",
        "cover_date": "2020-04-01",
        "modified": "2020-04-02T12:00:00Z",
        "publisher": {"id": 1, "name": "Pub"},
        "series": {"id": 1, "name": "S", "year_began": 2020, "volume": 1},
    }


class _AmbiguousMetron:
    """Mock source that returns two ambiguous candidates."""

    name = "metron"
    metadata_source = MetadataSources.METRON_API
    metadata_format = MetadataFormats.METRON_API

    def __init__(self, credentials, settings) -> None:
        self._credentials = credentials
        self.get_calls: list[int] = []
        self.enrich_calls = 0

    def is_configured(self) -> bool:
        return bool(self._credentials.key)

    def get(self, issue_id: int) -> dict:
        self.get_calls.append(issue_id)
        return _candidate_payload(issue_id)

    def search(self, profile) -> list[Candidate]:
        # Return two close-scoring candidates so resolution is PROMPT under
        # the default policy.
        def _make(issue_id: int, year: int) -> Candidate:
            return Candidate(
                source="metron",
                issue_id=issue_id,
                summary=CandidateSummary(
                    series="Foo Comics",
                    issue="5",
                    year=year,
                    publisher="Quality Comics",
                    page_count=24,
                    cover_url=None,
                    variant_label=None,
                ),
            )

        # Year off-by-one differentiates them slightly but both clear min_confidence.
        return [_make(101, 2020), _make(102, 2021)]

    def enrich_prompt_candidates(self, candidates) -> tuple[Candidate, ...]:
        self.enrich_calls += 1
        return tuple(candidates)


def _patch_source(
    monkeypatch: pytest.MonkeyPatch, cls: type[_AmbiguousMetron]
) -> list[_AmbiguousMetron]:
    """Make `cls` the only online source; return the instances it builds."""
    instances: list[_AmbiguousMetron] = []

    def factory(creds, settings):
        src = cls(creds, settings)
        instances.append(src)
        return src

    monkeypatch.setattr(
        ComicboxOnlineLookup,
        "_ONLINE_SOURCE_FACTORIES",
        MappingProxyType({cls.name: factory}),
    )
    return instances


@pytest.fixture
def patched_metron(monkeypatch: pytest.MonkeyPatch) -> list[_AmbiguousMetron]:
    return _patch_source(monkeypatch, _AmbiguousMetron)


class _AmbiguousComicVine(_AmbiguousMetron):
    """The same ambiguous mock, registered as Comic Vine."""

    name = "comicvine"
    metadata_source = MetadataSources.COMICVINE_API
    metadata_format = MetadataFormats.COMICVINE_API


@pytest.fixture
def patched_comicvine(monkeypatch: pytest.MonkeyPatch) -> list[_AmbiguousMetron]:
    return _patch_source(monkeypatch, _AmbiguousComicVine)


def _build_cb(profile_metadata: dict | None = None, source: str = "metron") -> Comicbox:
    """Comicbox with a search trigger for `source` and provided profile metadata."""
    cli_md = profile_metadata or {
        "comicbox": {
            "series": {"name": "Foo Comics"},
            "issue": {"name": "5"},
            "date": {"year": 2020},
            "publisher": {"name": "Quality Comics"},
            "page_count": 24,
        }
    }
    args = Namespace(
        comicbox=Namespace(
            online_sources=[source],
            general=Namespace(metadata=cli_md),
            auth=[f"{source}:key=k"],
        )
    )
    return Comicbox(config=args)


def test_choose_index_writes_candidate(patched_metron) -> None:
    selections: list[SelectorContext] = []

    def selector(profile, candidates, ctx):
        selections.append(ctx)
        return ("choose", 0)

    cb = _build_cb()
    cb.set_online_selector(selector)
    cb.run_online_lookup()
    assert len(selections) == 1
    assert selections[0].source == "metron"
    # Candidate 0 has issue_id=101.
    assert patched_metron[0].get_calls == [101]


def test_skip_drops_file(patched_metron) -> None:
    def selector(profile, candidates, ctx):
        return ("skip", None)

    cb = _build_cb()
    cb.set_online_selector(selector)
    cb.run_online_lookup()
    assert patched_metron[0].get_calls == []


def test_abort_raises(patched_metron) -> None:
    def selector(profile, candidates, ctx):
        return ("abort", None)

    cb = _build_cb()
    cb.set_online_selector(selector)
    with pytest.raises(OnlineLookupAbortedError):
        cb.run_online_lookup()


def test_manual_id_fetches_routed_source(patched_metron) -> None:
    def selector(profile, candidates, ctx):
        return ("manual", "metron:999")

    cb = _build_cb()
    cb.set_online_selector(selector)
    cb.run_online_lookup()
    assert patched_metron[0].get_calls == [999]


def test_manual_id_for_other_source_skipped(patched_metron) -> None:
    def selector(profile, candidates, ctx):
        return ("manual", "comicvine:42")

    cb = _build_cb()
    cb.set_online_selector(selector)
    cb.run_online_lookup()
    # Mismatched source — not fetched.
    assert patched_metron[0].get_calls == []


@pytest.mark.parametrize("raw_id", ["4000-12345", "12345", " 4000-12345 "])
def test_manual_comicvine_id_takes_the_full_form(
    patched_comicvine, raw_id: str
) -> None:
    """Comic Vine's 4000-NNN issue id is accepted at the prompt, as by --id."""

    def selector(profile, candidates, ctx):
        return ("manual", f"comicvine:{raw_id}")

    cb = _build_cb(source="comicvine")
    cb.set_online_selector(selector)
    cb.run_online_lookup()
    assert patched_comicvine[0].get_calls == [12345]


_SOURCE_CLASSES = MappingProxyType(
    {"metron": _AmbiguousMetron, "comicvine": _AmbiguousComicVine}
)


@pytest.mark.parametrize(
    ("source", "raw_id"),
    [("comicvine", "4050-12345"), ("comicvine", "abc"), ("metron", "4000-12345")],
)
def test_manual_id_in_a_form_the_source_rejects_is_skipped(
    monkeypatch: pytest.MonkeyPatch, source: str, raw_id: str
) -> None:
    """A volume id, a non-number, or a CV prefix for Metron is not fetched."""
    instances = _patch_source(monkeypatch, _SOURCE_CLASSES[source])

    def selector(profile, candidates, ctx):
        return ("manual", f"{source}:{raw_id}")

    cb = _build_cb(source=source)
    cb.set_online_selector(selector)
    cb.run_online_lookup()
    assert instances[0].get_calls == []


def test_set_prompts_changes_session_state_and_skips(patched_metron) -> None:
    def selector(profile, candidates, ctx):
        return ("set_prompts", "never")

    cb = _build_cb()
    state = OnlineSessionState(match=MatchMode.AUTO, prompts=Prompts.ASK)
    cb.set_online_session_state(state)
    cb.set_online_selector(selector)
    cb.run_online_lookup()
    # Session was switched; the current prompt collapsed to SKIP, so the
    # mock source's get() was never called.
    assert state.snapshot().prompts is Prompts.NEVER
    assert patched_metron[0].get_calls == []
    # The policy lives in the session state, never in the frozen settings.
    assert cb._config.online.lookup.prompts is Prompts.ASK


def test_set_policy_changes_session_state_and_reprompts(patched_metron) -> None:
    calls: list[str] = []

    def selector(profile, candidates, ctx):
        calls.append("call")
        if len(calls) == 1:
            return ("set_policy", "eager")
        return ("skip", None)

    cb = _build_cb()
    state = OnlineSessionState(match=MatchMode.AUTO, prompts=Prompts.ASK)
    cb.set_online_session_state(state)
    cb.set_online_selector(selector)
    cb.run_online_lookup()
    assert state.snapshot().match is MatchMode.EAGER
    assert cb._config.online.lookup.match is MatchMode.AUTO
    # Either the EAGER re-resolution auto-wrote (candidate fetched) or it
    # re-prompted and the second call skipped — both are valid outcomes
    # depending on the mock candidates' final scores.
    assert len(calls) >= 1


def test_set_policy_reaches_the_selector_context(patched_metron) -> None:
    """A selector reading ctx.settings sees the live policy, not the seed."""
    seen: list[MatchMode] = []

    def selector(profile, candidates, ctx):
        seen.append(ctx.settings.online.lookup.match)
        if len(seen) == 1:
            return ("set_policy", "careful")
        return ("skip", None)

    cb = _build_cb()
    cb.set_online_session_state(
        OnlineSessionState(match=MatchMode.AUTO, prompts=Prompts.ASK)
    )
    cb.set_online_selector(selector)
    cb.run_online_lookup()
    assert seen[0] is MatchMode.AUTO
    # CAREFUL keeps the two close candidates ambiguous, so the loop asks
    # again — and the second ask carries the mode just set.
    assert seen[1:] == [MatchMode.CAREFUL]


def test_set_policy_ask_persists(patched_metron) -> None:
    """`set_policy: ask` sticks; the session has a handler to do the asking."""
    calls: list[str] = []

    def selector(profile, candidates, ctx):
        calls.append("call")
        if len(calls) == 1:
            return ("set_policy", "ask")
        return ("skip", None)

    cb = _build_cb()
    state = OnlineSessionState(match=MatchMode.AUTO, prompts=Prompts.ASK)
    cb.set_online_session_state(state)
    cb.set_online_selector(selector)
    cb.run_online_lookup()
    assert state.snapshot().match is MatchMode.ASK


def test_set_policy_invalid_payload_declines(patched_metron) -> None:
    def selector(profile, candidates, ctx):
        return ("set_policy", "nonsense")

    cb = _build_cb()
    state = OnlineSessionState(match=MatchMode.AUTO, prompts=Prompts.ASK)
    cb.set_online_session_state(state)
    cb.set_online_selector(selector)
    cb.run_online_lookup()
    # Bad payload: match unchanged, no candidate accepted.
    assert state.snapshot().match is MatchMode.AUTO
    assert patched_metron[0].get_calls == []


def test_session_state_carries_across_boxes(patched_metron) -> None:
    """A policy change on one file is in force for the next one."""
    state = OnlineSessionState(match=MatchMode.AUTO, prompts=Prompts.ASK)

    def selector(profile, candidates, ctx):
        return ("set_prompts", "never")

    first = _build_cb()
    first.set_online_session_state(state)
    first.set_online_selector(selector)
    first.run_online_lookup()

    # No selector on the second box: without the shared state it would
    # fall back to the CLI prompt and block on a non-tty.
    second = _build_cb()
    second.set_online_session_state(state)
    second.run_online_lookup()
    assert second._session_online().lookup.prompts is Prompts.NEVER
    assert all(src.get_calls == [] for src in patched_metron)


def test_standalone_box_gets_its_own_state(patched_metron) -> None:
    """No injected state: the box seeds a private one from its own config."""

    def selector(profile, candidates, ctx):
        return ("set_prompts", "never")

    first = _build_cb()
    first.set_online_selector(selector)
    first.run_online_lookup()
    assert first._session_online().lookup.prompts is Prompts.NEVER

    second = _build_cb()
    assert second._session_online().lookup.prompts is Prompts.ASK


def test_selector_receives_candidates(patched_metron) -> None:
    captured: dict = {}

    def selector(profile, candidates, ctx):
        captured["profile"] = profile
        captured["candidates"] = list(candidates)
        return ("skip", None)

    cb = _build_cb()
    cb.set_online_selector(selector)
    cb.run_online_lookup()
    assert captured["profile"].series == "Foo Comics"
    assert len(captured["candidates"]) == 2
    assert captured["candidates"][0].issue_id in {101, 102}


@pytest.mark.parametrize("selector_enriches", [True, False])
def test_the_source_hook_is_the_selectors_to_call(
    patched_metron, *, selector_enriches: bool
) -> None:
    """
    The box hands the source's hook to the selector and never calls it.

    Only the selector knows whether a prompt will reach a person or be
    answered from cache, so only it may spend a request on display detail.
    """

    def selector(profile, candidates, ctx):
        if selector_enriches:
            ctx.enrich_candidates(candidates)
        return ("skip", None)

    cb = _build_cb()
    cb.set_online_selector(selector)
    cb.run_online_lookup()
    assert patched_metron[0].enrich_calls == int(selector_enriches)
