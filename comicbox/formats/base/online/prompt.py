"""
Default CLI selector — a `questionary`-based interactive prompt.

Used when no programmatic selector is registered and stdin is a TTY.
Falls back to a plain `input()` loop in non-TTY environments and when
`questionary` import fails.

Layout matches the Phase 4 spec:

  ═══ <database> ═══════════════════════════════════════
  Ambiguous match for <file>
    Existing: series=<...> issue=#<...> year=<...> publisher=<...>

    1. <series> #<issue> (<year>)         score=<X> [<source>:<id>]
       publisher=<...>, format=<...>, started=<...>, issues=<...>, pages=<...>, year=<...>
       "<issue title>" — <deck>
       <url>
    ...

    s. Skip this file
    m. Enter ID manually
    o. Session options ...
    q. Abort entire run

Display rules:
- Top 9 candidates max.
- `cover_score` shown in parens after `score` when hashing was invoked.
- Trims the auxiliary lines when the run asked for less output.
  `-Q` has no setting of its own — `compute_config` folds it into
  `general.loglevel` — so that resolved level is what's read.

Session options (nested under `o`) let the user switch the rest of
this run to unattended mode or change the match policy
(ask / careful / auto / eager). These exist as flat
SelectorResult actions in the API but are tucked behind a submenu
in the CLI so the primary prompt stays uncluttered.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from loguru import logger

from comicbox.config.online.settings import Prompts
from comicbox.formats.base.online.attribution import (
    source_attribution,
    source_cli_info,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from comicbox.config.settings import ComicboxSettings
    from comicbox.formats.base.online.attribution import SourceAttribution
    from comicbox.formats.base.online.profile import (
        Candidate,
        CandidateSummary,
        ComicProfile,
    )
    from comicbox.formats.base.online.selector import SelectorContext, SelectorResult


_MAX_DISPLAYED = 9

#: Width of the rule that names the database atop the prompt.
_HEADER_WIDTH = 60
_HEADER_RULE = "\N{BOX DRAWINGS DOUBLE HORIZONTAL}"

#: Trim the per-candidate detail lines at this loglevel and above.
#: `-Q` resolves to SUCCESS, so one Q is where trimming starts.
_TERSE_MIN_LEVEL = "SUCCESS"

_POLICY_CHOICES: tuple[tuple[str, str], ...] = (
    ("1", "ask"),
    ("2", "careful"),
    ("3", "auto"),
    ("4", "eager"),
)


def _format_candidate_line(idx: int, c: Candidate) -> str:
    parts = [f"{idx}. {c.summary.series} #{c.summary.issue}"]
    if c.summary.year:
        parts.append(f"({c.summary.year})")
    parts.append(f"  score={c.score:.2f}")
    if c.cover_score is not None:
        parts[-1] += f" (cov={c.cover_score:.2f})"
    parts.append(f"[{c.source}:{c.issue_id}]")
    return " ".join(parts)


def _format_detail_parts(s: CandidateSummary) -> list[str]:
    # The series fields tell apart candidates whose titles read the same:
    # a reprint volume, a foreign edition, a collected edition.
    values = (
        ("publisher", s.publisher or s.series_publisher),
        ("format", s.series_type),
        ("started", s.series_start_year),
        ("issues", s.series_issue_count),
        ("pages", s.page_count),
        ("year", s.year),
    )
    return [f"{label}={value!r}" for label, value in values if value not in (None, "")]


def _format_title_line(s: CandidateSummary) -> str:
    title = (
        f"\N{LEFT DOUBLE QUOTATION MARK}{s.issue_title}\N{RIGHT DOUBLE QUOTATION MARK}"
    )
    parts = (title if s.issue_title else "", s.issue_summary or "")
    return " \N{EM DASH} ".join(part for part in parts if part)


def _format_aux_lines(c: Candidate) -> list[str]:
    aux: list[str] = []
    if detail_parts := _format_detail_parts(c.summary):
        aux.append("   " + ", ".join(detail_parts))
    if title_line := _format_title_line(c.summary):
        aux.append(f"   {title_line}")
    if c.url:
        aux.append(f"   {c.url}")
    return aux


def _display_name(source: str) -> str:
    """Return the database's own name for ``source``; its short name if unknown."""
    info = source_cli_info(source)
    return info.display_name if info else source


def _format_header(display_name: str) -> str:
    """Return a rule naming the database, to stand out above the candidates."""
    title = f"{_HEADER_RULE * 3} {display_name} "
    return title + _HEADER_RULE * max(3, _HEADER_WIDTH - len(title))


def _build_lines(
    profile: ComicProfile,
    candidates: Sequence[Candidate],
    file_path: object,
    *,
    terse: bool,
    attribution: SourceAttribution | None = None,
    display_name: str | None = None,
) -> list[str]:
    head = [""]
    if display_name:
        head.append(_format_header(display_name))
    head.append(f"Ambiguous match for {file_path}" if file_path else "Ambiguous match")
    if profile.series or profile.issue or profile.year or profile.publisher:
        head.append(
            f"  Existing: series={profile.series!r} issue=#{profile.issue} "
            f"year={profile.year} publisher={profile.publisher!r}"
        )
    head.append("")
    body: list[str] = []
    for i, c in enumerate(candidates[:_MAX_DISPLAYED], start=1):
        body.append("  " + _format_candidate_line(i, c))
        if not terse:
            body.extend(_format_aux_lines(c))
    if attribution is not None:
        # The source's terms want the credit near its data and readable
        # without a click, so it shows even when terse drops the detail.
        body.extend(["", f"  {attribution.text}: {attribution.url}"])
    body.extend(
        [
            "",
            "  s. Skip this file",
            "  m. Enter ID manually",
            "  o. Session options ...",
            "  q. Abort entire run",
        ]
    )
    return head + body


_OPTIONS_SENTINEL = "__options__"

_TOP_LEVEL_REPLIES: dict[str, SelectorResult | str] = {
    "s": ("skip", None),
    "skip": ("skip", None),
    "q": ("abort", None),
    "quit": ("abort", None),
    "abort": ("abort", None),
    "m": ("manual", ""),  # caller re-prompts for the id
    "manual": ("manual", ""),
    "o": _OPTIONS_SENTINEL,
    "options": _OPTIONS_SENTINEL,
}


def _interpret(
    raw: str,
    candidates_count: int,
) -> SelectorResult | str | None:
    """
    Parse the user's reply.

    Returns a `SelectorResult` for terminal actions, the
    `_OPTIONS_SENTINEL` string when the user wants the session-options
    submenu, or `None` for an unrecognized input.
    """
    s = raw.strip().lower()
    if not s:
        return None
    if (action := _TOP_LEVEL_REPLIES.get(s)) is not None:
        return action
    if s.isdigit():
        idx = int(s)
        if 1 <= idx <= candidates_count:
            return ("choose", idx - 1)
    return None


def _read_line(message: str) -> str | None:
    """Read one line from stdin; None at end of input."""
    try:
        return input(message)
    except EOFError:
        return None


def _read_input(message: str) -> str:
    """Read one line from stdin; never returns None (EOF reads as '')."""
    line = _read_line(message)
    return "" if line is None else line


def _manual_id_message(source: str) -> str:
    """Name the database and the id forms it takes, e.g. ``NNN or 4000-NNN``."""
    info = source_cli_info(source)
    if info is None:
        return f"Enter {source} issue id: "
    forms = " ".join(info.id_form.replace(f"{source}:", "").split())
    return f"Enter {info.display_name} issue id ({forms}): "


def _ask_manual_id(default_source: str) -> str | None:
    raw = _read_input(_manual_id_message(default_source)).strip()
    if not raw:
        return None
    return raw if ":" in raw else f"{default_source}:{raw}"


def _is_tty() -> bool:
    return sys.stdin is not None and sys.stdin.isatty()


def _build_options_lines() -> list[str]:
    return [
        "",
        "  Session options (apply to all remaining files in this run):",
        "    u. Unattended — skip any remaining prompts",
        "    p. Change match policy ...",
        "    b. Back",
    ]


def _build_policy_lines() -> list[str]:
    lines = ["", "  Match policy:"]
    lines.extend(f"    {key}. {name}" for key, name in _POLICY_CHOICES)
    lines.append("    b. Back")
    return lines


def _resolve_terse(settings: ComicboxSettings) -> bool:
    """
    Trim the per-candidate detail lines when the run asked for less output.

    `-Q/--quiet` has no setting of its own: `comicbox.config.computed`
    folds it into `general.loglevel`, so that level is the only record of it.
    Anything above the INFO default trims: `-Q` and up, or a
    `loglevel` above INFO in the config file.

    This used to read `settings.quiet`, which `ComicboxSettings` has
    never defined and — being `slots=True` — nothing could attach. The
    `getattr` default won every time, so trimming never once happened.
    """
    loglevel = settings.general.loglevel
    if isinstance(loglevel, str):
        try:
            loglevel = logger.level(loglevel.upper()).no
        except ValueError:
            return False
    return loglevel >= logger.level(_TERSE_MIN_LEVEL).no


def _prompt_line(message: str) -> str | None:
    """Prompt the user once; return None if the user aborts."""
    if _is_tty():
        try:
            import questionary

            return questionary.text(message).ask()
        except (ImportError, KeyboardInterrupt):
            return None
    # EOF is None, an abort: read as '', it re-prompted forever.
    return _read_line(message + " ")


def _resolve_policy_input(s: str, *, key_to_name: dict[str, str]) -> str | None:
    """Map a policy submenu input to a policy name; None when unrecognized."""
    if name := key_to_name.get(s):
        return name
    if s in key_to_name.values():
        return s
    return None


def _ask_policy_choice() -> SelectorResult | None:
    """Show the policy submenu. Return a SelectorResult or None for back."""
    key_to_name = dict(_POLICY_CHOICES)
    while True:
        for line in _build_policy_lines():
            print(line)  # noqa: T201
        raw = _prompt_line("Policy:")
        if raw is None:
            return ("abort", None)
        s = raw.strip().lower()
        if s in {"b", "back", ""}:
            return None
        if name := _resolve_policy_input(s, key_to_name=key_to_name):
            return ("set_policy", name)
        print(f"  unrecognized: {raw!r}")  # noqa: T201


def _ask_session_options() -> SelectorResult | None:
    """Show the session-options submenu. Return a SelectorResult or None for back."""
    while True:
        for line in _build_options_lines():
            print(line)  # noqa: T201
        raw = _prompt_line("Option:")
        if raw is None:
            return ("abort", None)
        s = raw.strip().lower()
        if s in {"b", "back", ""}:
            return None
        if s in {"u", "unattended"}:
            return ("set_prompts", Prompts.NEVER.value)
        if s in {"p", "policy"}:
            sub = _ask_policy_choice()
            if sub is not None:
                return sub
            continue
        print(f"  unrecognized: {raw!r}")  # noqa: T201


def _handle_manual_result(result: SelectorResult, source: str) -> SelectorResult | None:
    """For ('manual', '') prompt for an id; None when the user backed out."""
    if result[0] == "manual" and not result[1]:
        manual = _ask_manual_id(source)
        if not manual:
            return None
        return ("manual", manual)
    return result


def _resolve_cli_selector_input(
    raw: str, candidates: Sequence[Candidate], source: str
) -> SelectorResult | None:
    """Translate one user reply into a SelectorResult. None means re-prompt."""
    result = _interpret(raw, len(candidates[:_MAX_DISPLAYED]))
    if result is None:
        print(f"  unrecognized: {raw!r}")  # noqa: T201
        return None
    if result == _OPTIONS_SENTINEL:
        return _ask_session_options()  # None when the user backs out of the submenu
    if isinstance(result, tuple):
        return _handle_manual_result(result, source)
    return None


def cli_selector(
    profile: ComicProfile,
    candidates: Sequence[Candidate],
    ctx: SelectorContext,
) -> SelectorResult:
    """
    Default CLI prompt selector.

    Uses `questionary.text` when available + TTY; falls back to a
    plain `input()` loop otherwise. Loops on `m` and `o` (session
    options submenu) until the user enters a valid id, skips, or
    aborts.
    """
    terse = _resolve_terse(ctx.settings)
    attribution = source_attribution(ctx.source)
    display_name = _display_name(ctx.source)
    if not terse:
        # Only the aux lines show what enrichment adds; terse hides them.
        candidates = ctx.enrich_candidates(candidates)

    while True:
        for line in _build_lines(
            profile,
            candidates,
            ctx.file_path,
            terse=terse,
            attribution=attribution,
            display_name=display_name,
        ):
            print(line)  # noqa: T201
        raw = _prompt_line("Choose:")
        if raw is None:
            return ("abort", None)
        resolved = _resolve_cli_selector_input(raw, candidates, ctx.source)
        if resolved is not None:
            return resolved
