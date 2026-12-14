"""
Online (tagging) settings assembly.

Precedence for the online block is CLI > the confuse view, which already
carries env-over-file layering. Only the CLI layer is hand-rolled here
instead of going through confuse because:

- Parse failures must raise typed ``ValueError``s with flag-specific
  messages (``--match: unknown name ...``); confuse templates would
  surface generic validation errors instead.
- The ``--id``/``--series-id`` maps and the per-source auth and tuning
  shapes are keyed by dynamic source names, which confuse's fixed
  ``MappingTemplate``s can't express.
"""

from __future__ import annotations

import contextlib
import math
from argparse import Namespace
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import Any

from loguru import logger

from comicbox.config.online.credentials import resolve_credentials
from comicbox.config.online.settings import (
    DEFAULT_AUTO_THRESHOLD,
    CacheMode,
    Effort,
    MatchMode,
    OnlineAuthSettings,
    OnlineCacheSettings,
    OnlineLookupSettings,
    OnlineSettings,
    OnlineSourceLimits,
    OnlineSourceTuning,
    OnlineTuningSettings,
    Prompts,
)
from comicbox.config.settings import parse_enum
from comicbox.exceptions import ConfigurationError
from comicbox.formats.base.online import SOURCE_NAMES
from comicbox.formats.base.online.cli_overrides import CliOverrides
from comicbox.identifiers import PARSE_COMICVINE_RE

# ComicVine resource-type prefixes.
_CV_ISSUE_RESOURCE_TYPE = 4000
_CV_VOLUME_RESOURCE_TYPE = 4050

_TTL_UNIT_SECONDS: Mapping[str, int] = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}
# The online cache's lifetime when cache.ttl is missing or unparsable.
_DEFAULT_CACHE_TTL = timedelta(days=7)


def _coalesce(*values: Any) -> Any:
    """Return the first non-None value (order = priority)."""
    for v in values:
        if v is not None:
            return v
    return None


def _unparsable_ttl(raw: Any, default: timedelta, label: str) -> timedelta:
    logger.warning(
        f"unparsable {label} {raw!r}, defaulting to {_format_ttl(default)} "
        "(use forms like 7d, 24h, 60m, or 0)"
    )
    return default


def _ttl_from_seconds(seconds: float, default: timedelta, label: str) -> timedelta:
    if seconds >= 0 and math.isfinite(seconds):
        return timedelta(seconds=seconds)
    return _unparsable_ttl(seconds, default, label)


def parse_ttl(
    raw: str | float | None,
    *,
    default: timedelta = _DEFAULT_CACHE_TTL,
    label: str = "cache.ttl",
) -> timedelta:
    """
    Parse a duration like '7d', '24h', '60m' or '0', or a number of seconds.

    A number is accepted as YAML writes it, so ``ttl: 0`` works as the
    warning below suggests. A missing or unparsable value falls back to
    ``default``; the warning names the setting by ``label``, so each
    caller's lifetime stays its own.
    """
    if raw is None:
        return default
    if isinstance(raw, int | float) and not isinstance(raw, bool):
        return _ttl_from_seconds(raw, default, label)
    text = str(raw).strip().lower()
    if not text or text == "0":
        return timedelta(0)
    suffix = text[-1]
    try:
        if suffix in _TTL_UNIT_SECONDS:
            return timedelta(seconds=int(text[:-1]) * _TTL_UNIT_SECONDS[suffix])
        return timedelta(seconds=int(text))
    except ValueError:
        return _unparsable_ttl(text, default, label)


# The units a lifetime is spelled in, largest first. Not weeks: the config
# writes 7d, and the warning said "defaulting to 7d" before this was shared.
_TTL_SPELLING_UNITS = (("d", 86400), ("h", 3600), ("m", 60))


def _format_ttl(ttl: timedelta) -> str:
    """Spell a lifetime as the config does: 7d, 4h, 30m, or seconds."""
    seconds = int(ttl.total_seconds())
    for suffix, unit in _TTL_SPELLING_UNITS:
        if seconds and seconds % unit == 0:
            return f"{seconds // unit}{suffix}"
    return str(seconds)


def _parse_explicit_db_id(
    source: str,
    raw: str,
    *,
    flag: str,
    cv_resource_type: int,
    cv_resource_name: str,
) -> int:
    """Normalize a raw `--id`/`--series-id` value into a numeric id."""
    raw = raw.strip()
    if source == "comicvine" and (m := PARSE_COMICVINE_RE.fullmatch(raw)):
        id_type = int(m.group("id_type"))
        if id_type != cv_resource_type:
            reason = (
                f"{flag} comicvine:{raw}: resource type {id_type} is not "
                f"supported (expected {cv_resource_type} = {cv_resource_name})"
            )
            raise ConfigurationError(reason)
        return int(m.group("id_key"))
    try:
        return int(raw)
    except ValueError as exc:
        reason = f"{flag}: non-numeric id {raw!r} for {source}"
        raise ConfigurationError(reason) from exc


_parse_explicit_id = partial(
    _parse_explicit_db_id,
    flag="--id",
    cv_resource_type=_CV_ISSUE_RESOURCE_TYPE,
    cv_resource_name="issue",
)
#: An issue id typed at the prompt's "Enter ID manually"; same forms as `--id`.
parse_manual_issue_id = partial(
    _parse_explicit_db_id,
    flag="manual id",
    cv_resource_type=_CV_ISSUE_RESOURCE_TYPE,
    cv_resource_name="issue",
)
_parse_explicit_series_id = partial(
    _parse_explicit_db_id,
    flag="--series-id",
    cv_resource_type=_CV_VOLUME_RESOURCE_TYPE,
    cv_resource_name="volume",
)


def _parse_db_id_list(
    raw_list: Iterable[str] | None,
    flag_name: str,
    parse_value: Callable[[str, str], int],
) -> dict[str, int]:
    """Parse a list of `DB:ID` strings."""
    out: dict[str, int] = {}
    for raw in raw_list or ():
        if ":" not in raw:
            reason = f"{flag_name} expects DB:ID, got {raw!r}"
            raise ConfigurationError(reason)
        source, _, value = raw.partition(":")
        source = source.strip().lower()
        if source not in SOURCE_NAMES:
            reason = (
                f"{flag_name}: unknown source {source!r}; "
                f"known: {', '.join(SOURCE_NAMES)}"
            )
            raise ConfigurationError(reason)
        out[source] = parse_value(source, value)
    return out


# Sentinel for an explicit "all": select every configured source in
# default order, skipping the env/config-file fallback. Distinct from
# None, which means "not specified here — fall through".
ALL_SOURCES: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _RuntimeOnlineInputs:
    """Bag of CLI-derived online inputs for `build_online_settings`."""

    cli_overrides: CliOverrides | None = None
    enabled: bool = False
    sources: tuple[str, ...] | None = None
    ids: Mapping[str, int] = field(default_factory=dict)
    series_ids: Mapping[str, int] = field(default_factory=dict)
    cache_mode_cli: CacheMode | None = None


def _threshold(raw: Any, label: str) -> float:
    """
    Read a score threshold, which must lie in [0, 1].

    95, a percentage, would never auto-write; a negative one would let
    every match through, and nan compares false to every score. A
    boolean (YAML's bare ``yes``) is no threshold either.
    """
    value = float(raw)
    if isinstance(raw, bool) or not 0 <= value <= 1:
        reason = f"{label}: {raw!r} is not a number from 0 to 1"
        raise ConfigurationError(reason)
    return value


def _build_per_source_tuning(
    online_block: Any,
) -> dict[str, OnlineSourceTuning]:
    """Read `online.tuning.per_source.<name>.*` into `OnlineSourceTuning` objects."""
    raw: Any = getattr(online_block.tuning, "per_source", None)
    if not raw:
        return {}
    out: dict[str, OnlineSourceTuning] = {}
    for name, raw_block in dict(raw).items():
        if not isinstance(raw_block, Mapping):
            continue
        source = str(name).lower()
        if source not in SOURCE_NAMES:
            # Same treatment as an unknown read.merge_order source: no
            # source would ever read this block, so say it's ignored.
            logger.warning(
                f"online.tuning.per_source: unknown source {name!r}, skipping; "
                f"known: {', '.join(SOURCE_NAMES)}"
            )
            continue
        block: Mapping[str, Any] = raw_block
        rl_raw: Mapping[str, Any] = block.get("rate_limit") or {}
        limits = OnlineSourceLimits(
            per_minute=rl_raw.get("per_minute"),
            per_day=rl_raw.get("per_day"),
            per_second=rl_raw.get("per_second"),
            per_hour=rl_raw.get("per_hour"),
        )
        effort_raw = block.get("effort")
        auto_threshold_raw = block.get("auto_threshold")
        out[source] = OnlineSourceTuning(
            auto_threshold=_threshold(
                auto_threshold_raw,
                f"online.tuning.per_source.{source}.auto_threshold",
            )
            if auto_threshold_raw is not None
            else None,
            effort=parse_enum(Effort, "--effort", str(effort_raw))
            if effort_raw
            else None,
            min_confidence=block.get("min_confidence"),
            disambiguation_margin=block.get("disambiguation_margin"),
            solo_threshold=block.get("solo_threshold"),
            rate_limit=limits,
        )
    return out


def _build_lookup(
    online_block: Any,
    runtime: _RuntimeOnlineInputs,
    cli: Callable[[str], Any],
) -> OnlineLookupSettings:
    """Build `OnlineLookupSettings` from CLI > config."""
    match_raw = _coalesce(cli("match"), online_block.lookup.match)
    prompts_raw = _coalesce(cli("prompts"), online_block.lookup.prompts)
    rematch = bool(_coalesce(cli("rematch"), online_block.lookup.rematch))
    # The --all-sources flag asserts "query everything" (first_wins off);
    # absent, the first_wins key comes from the config view.
    all_sources_cli = cli("all_sources")
    first_wins = bool(
        _coalesce(
            None if all_sources_cli is None else not all_sources_cli,
            online_block.lookup.first_wins,
        )
    )
    # Ordered selection: CLI > config view. ALL_SOURCES (or an
    # empty/all-containing list at any layer) collapses to None = every
    # configured source in default order.
    selected = _coalesce(
        runtime.sources,
        _normalize_sources(online_block.lookup.sources, origin="config"),
    )
    if not selected:
        selected = None
    match_mode = (
        parse_enum(MatchMode, "--match", str(match_raw))
        if match_raw
        else MatchMode.AUTO
    )
    prompts_value = (
        parse_enum(Prompts, "--prompts", str(prompts_raw), noun="value")
        if prompts_raw
        else Prompts.ASK
    )

    return OnlineLookupSettings(
        enabled=runtime.enabled,
        sources=selected,
        ids=dict(runtime.ids),
        series_ids=dict(runtime.series_ids),
        match=match_mode,
        prompts=prompts_value,
        rematch=rematch,
        first_wins=first_wins,
    )


def _build_auth_settings(
    online_block: Any,
    runtime: _RuntimeOnlineInputs,
) -> OnlineAuthSettings:
    """Build per-source credentials from CLI + config."""
    config_creds: dict[str, dict[str, Any]] = {}
    auth_block: Any = getattr(online_block, "auth", None)
    for source in SOURCE_NAMES:
        block: Any = getattr(auth_block, source, None) if auth_block else None
        if block is None:
            continue
        config_creds[source] = {
            "key": getattr(block, "key", None),
            "url": getattr(block, "url", None),
        }

    resolved = resolve_credentials(
        config_creds=config_creds,
        cli_overrides=runtime.cli_overrides,
    )
    return OnlineAuthSettings(sources=resolved)


# YAML 1.1, which the env layer speaks too, reads these bare words as
# booleans; quoted, they mean the same.
_CACHE_MODE_WORDS: Mapping[str, CacheMode] = MappingProxyType(
    {
        "yes": CacheMode.ON,
        "true": CacheMode.ON,
        "no": CacheMode.OFF,
        "false": CacheMode.OFF,
    }
)


def _config_cache_mode(raw: Any) -> CacheMode:
    """Read ``online.cache.mode``: a mode, or a YAML boolean, bare or quoted."""
    if isinstance(raw, bool):
        return CacheMode.ON if raw else CacheMode.OFF
    word = str(raw).strip().lower()
    with contextlib.suppress(ValueError):
        return _CACHE_MODE_WORDS.get(word) or CacheMode(word)
    reason = (
        f"online.cache.mode: unknown value {raw!r}; valid: on, off, refresh "
        "(yes and true mean on, no and false mean off)"
    )
    raise ConfigurationError(reason)


def _build_cache(
    online_block: Any,
    runtime: _RuntimeOnlineInputs,
    cli: Callable[[str], Any],
) -> OnlineCacheSettings:
    """Build `OnlineCacheSettings` from CLI > config."""
    cache_mode = runtime.cache_mode_cli or _config_cache_mode(online_block.cache.mode)
    cache_dir_raw = _coalesce(cli("cache_dir"), online_block.cache.dir)
    cache_dir = Path(cache_dir_raw).expanduser() if cache_dir_raw else None
    cache_ttl_raw = _coalesce(cli("cache_ttl"), online_block.cache.ttl)
    return OnlineCacheSettings(
        mode=cache_mode,
        dir=cache_dir,
        ttl=parse_ttl(cache_ttl_raw),
    )


def _build_tuning(
    online_block: Any,
    cli: Callable[[str], Any],
) -> OnlineTuningSettings:
    """Build `OnlineTuningSettings` from CLI > config."""
    cli_threshold = cli("auto_threshold")
    auto_threshold_raw = _coalesce(cli_threshold, online_block.tuning.auto_threshold)
    auto_threshold = (
        _threshold(
            auto_threshold_raw,
            "--auto-threshold"
            if cli_threshold is not None
            else "online.tuning.auto_threshold",
        )
        if auto_threshold_raw is not None
        else DEFAULT_AUTO_THRESHOLD
    )
    # Left None when no layer named an effort. Defaulting it to
    # BALANCED here is what made an explicit `--effort balanced`
    # indistinguishable from silence, so auto-engagement overrode it.
    effort_raw = _coalesce(cli("effort"), online_block.tuning.effort)
    effort_value = (
        parse_enum(Effort, "--effort", str(effort_raw)) if effort_raw else None
    )
    retry_budget = int(_coalesce(online_block.tuning.retry_budget, 5))
    per_source = _build_per_source_tuning(online_block)
    return OnlineTuningSettings(
        auto_threshold=auto_threshold,
        effort=effort_value,
        retry_budget=retry_budget,
        per_source=per_source,
    )


def build_online_settings(
    online_block: Any,
    runtime: _RuntimeOnlineInputs,
    *,
    cns: Namespace | None = None,
) -> OnlineSettings:
    """Build the nested `OnlineSettings` from the confuse view + CLI overrides."""

    def _cli(field: str) -> Any:
        return getattr(cns, field, None) if cns is not None else None

    return OnlineSettings(
        lookup=_build_lookup(online_block, runtime, _cli),
        auth=_build_auth_settings(online_block, runtime),
        cache=_build_cache(online_block, runtime, _cli),
        tuning=_build_tuning(online_block, _cli),
    )


def _split_source_names(value: Any) -> tuple[str, ...]:
    """Normalize raw input into an ordered, deduped tuple of lowercase names."""
    if isinstance(value, str):
        value = value.split(",")
    cleaned = (str(v).strip().lower() for v in value)
    return tuple(dict.fromkeys(s for s in cleaned if s))


def _normalize_sources(value: Any, *, origin: str) -> tuple[str, ...] | None:
    """
    Normalize a sources list from CLI/env/config into an ordered tuple.

    Returns None when the value is absent (fall through to the next
    layer), ALL_SOURCES when it's empty or contains the ``all``
    sentinel, and otherwise an order-preserving dedupe of the listed
    names.

    Unknown names raise. Dropping them used to leave an all-unknown
    selection empty, which is the ALL_SOURCES sentinel — so a typo in
    ``--online metrn`` silently widened the run to *every* source
    instead of narrowing it to the one the user asked for. Matches
    ``--id``/``--series-id``, which have always rejected unknown names.
    """
    if value is None:
        return None
    names = _split_source_names(value)
    if not names or "all" in names:
        return ALL_SOURCES
    if unknown := tuple(n for n in names if n not in SOURCE_NAMES):
        reason = (
            f"{origin}: unknown source(s) {', '.join(unknown)}; "
            f"known: {', '.join(SOURCE_NAMES)}"
        )
        raise ConfigurationError(reason)
    return names


def _resolve_runtime_sources(
    online_arg: Any, explicit_id_sources: tuple[str, ...]
) -> tuple[bool, tuple[str, ...] | None]:
    """
    Decide (enabled, selected) from --online + explicit-id presence.

    ``selected`` is ordered (run priority). None = the CLI didn't choose,
    so selection falls through to env/config; ALL_SOURCES = an explicit
    ``--online all``, which overrides the lower layers.
    """
    if online_arg is None:
        if explicit_id_sources:
            return True, explicit_id_sources
        return False, None
    normalized = _normalize_sources(online_arg, origin="--online")
    if not normalized:
        return True, ALL_SOURCES
    return True, tuple(dict.fromkeys((*normalized, *explicit_id_sources)))


def runtime_online_inputs(
    args: Namespace | Mapping | None,
) -> _RuntimeOnlineInputs:
    """Extract online-related runtime values from CLI args (Namespace only)."""
    cns: Any = cns_for_overrides(args)
    if cns is None:
        return _RuntimeOnlineInputs()

    ids = _parse_db_id_list(
        getattr(cns, "explicit_ids", None), "--id", _parse_explicit_id
    )
    series_ids = _parse_db_id_list(
        getattr(cns, "explicit_series_ids", None),
        "--series-id",
        _parse_explicit_series_id,
    )
    explicit_id_sources = tuple(dict.fromkeys((*ids, *series_ids)))
    runtime_enabled, selected = _resolve_runtime_sources(
        getattr(cns, "online_sources", None), explicit_id_sources
    )

    cli_overrides = CliOverrides.from_auth_list(getattr(cns, "auth", None) or ())
    cache_cli = getattr(cns, "cache", None)
    cache_mode_cli = (
        parse_enum(CacheMode, "--cache", str(cache_cli), noun="value")
        if cache_cli
        else None
    )

    return _RuntimeOnlineInputs(
        cli_overrides=cli_overrides,
        enabled=runtime_enabled,
        sources=selected,
        ids=ids,
        series_ids=series_ids,
        cache_mode_cli=cache_mode_cli,
    )


def cns_for_overrides(args: Namespace | Mapping | None) -> Namespace | None:
    """Locate the inner `args.comicbox` Namespace for CLI overrides, when present."""
    if not isinstance(args, Namespace):
        return None
    candidate = getattr(args, "comicbox", args)
    return candidate if isinstance(candidate, Namespace) else args
