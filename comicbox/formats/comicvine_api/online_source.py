"""
ComicVine API source via simyan.

Wraps simyan's `Comicvine` client. simyan manages its own response cache
(requests_cache; `api_key` stripped from cache keys) and rate limiting
(1/sec, 200/hr in per-endpoint buckets) with a *bounded* blocking wait
(`max_delay = timeout * 2`); waits past that bound surface as errors that
comicbox's logged, cancellable retry layer handles. We point the cache
and rate-limit bucket files into comicbox's cache dir via
`online.cache_dir` / `cache_ttl`.

Both of those sqlite files are also read directly here, for things
simyan offers no accessor for: `_maintain_cache` purges expired response
rows (requests_cache never does so on its own), and
`shared_client_rate_limit_status` counts rate-limit bucket rows to report
what each endpoint pool has left of its hourly budget.

Comic Vine reports application-level failures as an HTTP 200 whose body
carries a non-1 `status_code`. simyan 4.0 turns those into its own typed
exceptions rather than letting them fail validation downstream, so
`classify_retry_exception` reads the class first and the message only for
what the class cannot say.

ComicVine candidates do *not* arrive with a precomputed cover hash, so
the matcher's hashing path downloads the candidate's `image.thumbnail`
when needed, and its variant covers (`associated_images`) only for a
second look when no main cover was close. Downloaded hashes are cached in
`${cache_dir}/cover_hashes.sqlite` keyed by URL.
"""

from __future__ import annotations

import re
import sqlite3
import sys
import threading
import time
from contextlib import closing, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import islice
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar, Final

from loguru import logger

from comicbox.exceptions import OnlineLookupAbortedError
from comicbox.formats import MetadataFormats
from comicbox.formats.base.online.profile import (
    Candidate,
    CandidateSummary,
    strip_issue_leading_zeros,
)
from comicbox.formats.base.online.rate_limits import COMICVINE_DEFAULT_PER_HOUR
from comicbox.formats.base.online.retry import RetryCategory, with_retry
from comicbox.formats.base.online.sanitize import strip_html
from comicbox.formats.base.online.series_filter import (
    max_calls_for,
    should_keep_volume_name,
)
from comicbox.formats.base.online.shared_clients import SharedClients
from comicbox.formats.base.online.sources.base import (
    OnlineSource,
    resolve_cache_db_path,
)
from comicbox.formats.base.online.transform_helpers import split_aliases
from comicbox.formats.base.online.warn_once import warn_once
from comicbox.formats.sources import MetadataSources
from comicbox.version import user_agent

if sys.version_info >= (3, 12):
    from typing import override  # pyright: ignore[reportUnreachable]
else:
    from typing_extensions import override

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import timedelta
    from pathlib import Path

    from simyan.comicvine import Comicvine
    from simyan.schemas.issue import BasicIssue
    from simyan.schemas.story_arc import StoryArc
    from simyan.schemas.volume import BasicVolume

    from comicbox.config.online.settings import OnlineSettings
    from comicbox.formats.base.online.profile import ComicProfile

# Cache files already housekept this process. Keyed by cache PATH, not by
# client: distinct credential sets share one `comicvine_cache.sqlite`, so
# the shared-session cache below doesn't subsume this guard even though it
# makes it a no-op in the common single-credential case.
_maintained_cache_paths: set[str] = set()
_maintenance_lock = threading.Lock()

# Wall-clock ceiling for one `search()`'s per-volume fan-out. At CV's
# 1/sec pacing this is ~40 issue-list calls' worth of time, so it only
# bites when the calls are also being slowed by retries or rate-limit
# backoff — precisely the case where the fan-out would otherwise stall a
# batch behind one pathological comic. The volume discovery calls
# themselves are outside it: they are the search, not the fan-out.
_SEARCH_DEADLINE_S = 45.0

# The endpoint pool `probe` spends from. simyan names a pool after the
# resource, and nothing else comicbox does lists origins.
_PROBE_POOL: Final = "origins"

# The pools the reading-list calls spend from. simyan names a detail
# endpoint's pool `get_<resource>` and a list endpoint's after the list.
_STORY_ARC_POOL: Final = "get_story_arc"
_ISSUES_POOL: Final = "issues"
_VOLUMES_POOL: Final = "volumes"

# Comic Vine's cap is per hour, so its sliding window is an hour wide.
# In milliseconds to match pyrate-limiter's `item_timestamp` stamps.
_RATE_LIMIT_WINDOW_MS: Final[int] = 3600 * 1000

# Clients are shared by the credential set that built them, keyed by
# (api_key, base_url), under the first-build-wins contract in
# `base/online/shared_clients`. Without sharing, every file of a batch
# paid for a fresh `Comicvine`: a new requests session (no connection
# reuse across files), a new requests_cache sqlite handle, a new
# ratelimit-bucket file handle, and a re-run of the cache maintenance
# path. simyan keeps its rate-limit state in a sqlite bucket file rather
# than in memory, so sharing is about connection and handle reuse
# rather than about rate-limit visibility -- that part already worked
# across instances.
_sessions: SharedClients[tuple[str, str], Comicvine] = SharedClients(
    "comicvine", "simyan client"
)


def reset_shared_sessions() -> None:
    """
    Drop every shared simyan client. Test seam; not used in production.

    Unit tests build ad-hoc sources with throwaway credentials and
    tmp_path cache dirs; without this the first test's client would be
    handed to every later test that reuses a credential set.
    """
    _sessions.drain()


def close_shared_sessions() -> None:
    """
    Release the connections and sqlite handles every shared client holds.

    Optional, and not a cancel: a closed client stays usable, at the cost
    of reopening what it needs on its next request. The response cache
    reopens lazily and the hourly budget lives in the rate-limit bucket
    *file* rather than in the bucket object, so nothing a run has spent
    is forgotten by closing. The entries stay, as Metron's do.
    """
    for client in _sessions.clients():
        close_client(client)


def close_client(client: Any) -> None:
    """
    Close one simyan client: the session first, then what that leaves open.

    A `Comicvine` exposes no `close` of its own, so this goes through
    `_session` -- private simyan surface, as in `_maintain_cache`.
    Closing it releases the pooled sockets and the response cache's
    sqlite connection and stops pyrate-limiter's leaker thread, but
    leaves the rate-limit buckets holding theirs (`_close_limiter_buckets`).
    """
    # Tests seed fakes that are neither `Comicvine`s nor real sessions.
    session = getattr(client, "_session", client)
    close = getattr(session, "close", None)
    if close is not None:
        close()
    _close_limiter_buckets(session)


def _close_limiter_buckets(session: Any) -> None:
    """
    Close the rate-limit buckets the session's own close leaves open.

    requests-ratelimiter's `close` does ask pyrate-limiter to close them,
    but `BucketFactory.close()` drops its leaker before iterating
    `get_buckets()`, which reads that leaker -- so the loop sees nothing
    and every `SQLiteBucket` keeps its sqlite connection (pyrate-limiter
    4.5.0). There is one bucket per endpoint pool, so closing only the
    session trades a silent leak for a `ResourceWarning` apiece once the
    buckets are finally collected: worse than not closing at all.

    The factory would hand a closed bucket straight back out, and a
    request holding one dies on its `None` connection, so the registry is
    emptied first -- a racing lookup then builds a fresh bucket over the
    same file instead of finding the one being closed. Each bucket's own
    lock covers the rest: `close` waits behind an in-flight acquire.
    """
    factory = getattr(getattr(session, "limiter", None), "bucket_factory", None)
    registry = getattr(factory, "buckets", None)
    if not isinstance(registry, dict):
        # The limiter stack is upstream's to rearrange; a run that cannot
        # find the buckets has still closed the session above.
        logger.debug("online comicvine: no rate-limit buckets to close")
        return
    buckets = list(registry.values())
    registry.clear()
    for bucket in buckets:
        try:
            bucket.close()
        # Broad on purpose: one bucket backend that will not close must
        # not cost the others their close, nor fail the caller's teardown.
        except Exception as exc:
            logger.debug(f"online comicvine: rate-limit bucket close skipped: {exc}")


def _bucket_window(conn: sqlite3.Connection, table: str, now_ms: int) -> dict[str, Any]:
    """Summarize one bucket table as a `limit`/`remaining`/`reset_epoch` window."""
    window_start = now_ms - _RATE_LIMIT_WINDOW_MS
    # Quoted, not parameterized: sqlite takes no placeholder for an
    # identifier. The name comes from sqlite_master filtered to our own
    # `bucket_%` prefix, so it is never caller-supplied.
    row = conn.execute(
        f'SELECT COUNT(*), MIN(item_timestamp) FROM "{table}" '  # noqa: S608
        "WHERE item_timestamp >= ?",
        (window_start,),
    ).fetchone()
    used, oldest = (row[0] or 0), row[1]
    # A sliding window frees its next slot when the oldest request in it
    # ages out, so that — not the top of the hour — is the reset instant.
    reset_epoch = (
        (oldest + _RATE_LIMIT_WINDOW_MS) / 1000 if oldest is not None else None
    )
    return {
        "limit": COMICVINE_DEFAULT_PER_HOUR,
        "remaining": max(0, COMICVINE_DEFAULT_PER_HOUR - used),
        "reset_epoch": reset_epoch,
    }


def _read_rate_limit_buckets(path: Path) -> dict[str, dict[str, Any]]:
    """
    Read each rate-limit pool's remaining hourly budget from its bucket file.

    simyan builds its limiter internally and exposes no budget to read,
    but requests-ratelimiter persists one pyrate-limiter ``SQLiteBucket``
    table per endpoint pool (``bucket_issues``, ``bucket_search``, …),
    each row one request stamped in epoch milliseconds. Counting the rows
    still inside the hour window is therefore an exact read of what
    Comic Vine's 200-per-resource-per-hour cap has left.

    Opened read-only so a live limiter's connection is never disturbed,
    and so this cannot create the file. Best-effort: a missing, locked or
    unexpected database reports ``{}`` rather than failing a caller who
    only asked for a status. Reads the file rather than the in-process
    client on purpose — the budget outlives the process that spent it,
    so a fresh run can show it before issuing any request.
    """
    if not path.exists():
        return {}
    windows: dict[str, dict[str, Any]] = {}
    now_ms = int(time.time() * 1000)
    try:
        with closing(
            sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1.0)
        ) as conn:
            tables = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='table' AND name LIKE 'bucket_%'"
                )
            ]
            for table in tables:
                pool = table.removeprefix("bucket_")
                windows[pool] = _bucket_window(conn, table, now_ms)
    except sqlite3.Error as exc:
        logger.debug(f"online comicvine: rate-limit status unavailable: {exc}")
        return {}
    return windows


def shared_client_rate_limit_status(
    settings: OnlineSettings,
) -> dict[str, dict[str, Any]]:
    """
    Comic Vine's remaining hourly budget, one window per endpoint pool.

    Comic Vine rate-limits per resource, so there is no single number to
    report: `{"issues": {...}, "search": {...}}`, each window carrying
    `limit` / `remaining` / `reset_epoch` exactly as Metron's do. A pool
    absent from the result has never been used.

    Returns ``{}`` when the bucket file does not exist yet or cannot be
    read. Needs no client and no credentials — only where the cache
    lives — so it is safe to call before a session has issued a request.
    """
    path = resolve_cache_db_path(
        settings.cache.dir,
        ComicVineOnlineSource.name,
        "rate_limit",
        create=False,
    )
    return _read_rate_limit_buckets(path)


def _refuse_spent_pool(settings: OnlineSettings, pool: str) -> None:
    """
    Raise ``RateLimitError`` when an endpoint pool has spent its hour.

    simyan would otherwise block for up to twice its timeout waiting for a
    slot, and then fail anyway: a slot frees only when the oldest call in
    the hour ages out, which the message says.
    """
    from simyan.errors import RateLimitError

    window = shared_client_rate_limit_status(settings).get(pool, {})
    if window.get("remaining") != 0:
        return
    reason = f"the hourly {pool} budget is spent"
    if (reset := window.get("reset_epoch")) is not None:
        at = datetime.fromtimestamp(reset, tz=UTC).astimezone()
        reason += f"; a call frees at {at:%H:%M}"
    raise RateLimitError(reason)


def _id_filter(ids: Sequence[int]) -> dict[str, str]:
    """Filter a list endpoint to some ids: Comic Vine ORs a field's values."""
    return {"filter": "id:" + "|".join(str(id_) for id_ in ids)}


def _drop_v2_cache_table(cache_path: Path) -> None:
    """
    Drop simyan v2's `queries` table from the shared cache file.

    simyan's requests_cache creates its own tables alongside; the old
    blob rows would otherwise sit as dead weight forever. A no-op once
    dropped. Best-effort — a locked/busy db just skips until next build.
    """
    with (
        suppress(sqlite3.Error),
        closing(sqlite3.connect(cache_path, isolation_level=None)) as conn,
    ):
        conn.execute("DROP TABLE IF EXISTS queries")


@dataclass
class _SearchBudget:
    """
    Pre-call spend limit for one `search()`: N issue-list requests, T seconds.

    ComicVine's fan-out is the one place a single comic can cost an
    unbounded amount of wall clock: `_discover_volumes` unions two
    capped result sets, so the volume list can reach 2x the discovery
    cap, and every survivor costs one rate-limited `list_issues` call
    (two when the cover-date window comes back empty). Each call asks for
    one page (`_ISSUE_LIST_MAX_RESULTS`), so a unit is one request, and an
    unnumbered listing pages on one unit per page while units remain. At
    1/sec that is minutes for one comic, and there was nothing to stop it.

    Both limits gate whether a call is ISSUED. Neither looks at a
    response, so the effort/api-budget contract — pre-call fan-out
    throttling only — holds. Whatever calls do go out are ranked exactly
    as before.

    ``max_calls=None`` means unlimited (THOROUGH).
    """

    max_calls: int | None
    deadline: float | None
    spent: int = 0
    dropped: int = 0
    pages_cut: bool = False

    def take_page(self) -> bool:
        """
        Claim one more page of a listing already started.

        A refusal marks the listing as cut short rather than counting a
        volume as unasked.
        """
        if self.take():
            return True
        self.dropped -= 1
        self.pages_cut = True
        return False

    def take(self) -> bool:
        """Claim one call. False when the budget or the clock is out."""
        if self.max_calls is not None and self.spent >= self.max_calls:
            self.dropped += 1
            return False
        if self.deadline is not None and time.monotonic() >= self.deadline:
            self.dropped += 1
            return False
        self.spent += 1
        return True

    def exhausted_reason(self) -> str:
        """Why the budget stopped, for the log line."""
        if self.max_calls is not None and self.spent >= self.max_calls:
            return f"call budget ({self.max_calls}) exhausted"
        return f"search deadline ({_SEARCH_DEADLINE_S:.0f}s) reached"


@dataclass(frozen=True, slots=True)
class _VolumeFacts:
    """
    What a volume search row says about the issues listed under it.

    The two-step search has already paid for the row, so carrying it
    down to the candidates is free. ``name`` overrides the issue row's
    sparse ``volume.name`` and ``alt_series`` feeds the matcher's series
    signal; the rest is display only, for telling apart candidates whose
    titles read identically. The id-only paths have no row and pass
    `_NO_VOLUME_FACTS`.
    """

    name: str | None = None
    alt_series: tuple[str, ...] = ()
    start_year: int | None = None
    publisher: str | None = None
    issue_count: int | None = None

    @classmethod
    def from_volume(cls, vol: Any, alt_series: tuple[str, ...]) -> _VolumeFacts:
        """Read simyan's `BasicVolume`; tolerate a sparse row."""
        publisher = getattr(vol, "publisher", None)
        return cls(
            name=vol.name,
            alt_series=alt_series,
            start_year=getattr(vol, "start_year", None),
            publisher=getattr(publisher, "name", None) or None,
            issue_count=getattr(vol, "issue_count", None),
        )


_NO_VOLUME_FACTS: Final = _VolumeFacts()


@dataclass(frozen=True, slots=True)
class _Listing:
    """Where one volume's unnumbered issue list goes on: its next page."""

    volume_id: int
    volume: _VolumeFacts
    year: int | None
    offset: int


def _display_text(text: str | None) -> str | None:
    """Trim a free-text display field; blank reads as absent."""
    return (text or "").strip() or None


# Comic Vine reports application-level failures as an HTTP 200 whose body
# carries a non-1 `status_code`. simyan raises the typed
# AuthenticationError (CV 100 "Invalid API Key") and RateLimitError (CV
# 107 "Rate Limit Exceeded") for the two it recognizes, and a plain
# ServiceError carrying the body's `error` string for everything else —
# so for those the message is the only signal. Matched as lower-cased
# substrings; first hit wins.
_CV_BODY_ERRORS: Final[tuple[tuple[str, RetryCategory], ...]] = (
    # CV 101, plus simyan's own wording for an HTTP 404.
    ("object not found", RetryCategory.NOT_FOUND),
    ("resource not found", RetryCategory.NOT_FOUND),
    # CV 102 / 104: comicbox sent a malformed url or filter expression.
    # That is our bug, not a server hiccup, so replaying it verbatim can
    # only fail the same way — fail fast and let the traceback show.
    ("error in url format", RetryCategory.INVALID),
    ("filter error", RetryCategory.INVALID),
)

# What each HTTP status means once recovered from a plain ServiceError.
# simyan raises dedicated classes for 401 and 429/420 when it can parse
# the error body; these are the same statuses arriving down the
# unparsable-body path, where everything collapses into ServiceError.
_STATUS_CATEGORIES: Final = MappingProxyType(
    {
        401: RetryCategory.AUTH,
        404: RetryCategory.NOT_FOUND,
        420: RetryCategory.RATE_LIMIT,
        429: RetryCategory.RATE_LIMIT,
    }
)

# simyan prefixes the status when it could not parse the error body:
# ServiceError("429: Unable to parse response from '...' as Json").
_STATUS_PREFIX_RE: Final = re.compile(r"^(\d{3}):")


def _service_error_status(exc: BaseException) -> int | None:
    """
    Recover the HTTP status simyan folded into a plain ServiceError.

    The chained requests error carries it whenever the error body parsed
    as JSON. When it did not, simyan's inner ``except JSONDecodeError as
    err`` rebinds the cause, and requests' JSONDecodeError has no
    response — an edge-served HTML 429 would otherwise look like a plain
    server error and forfeit the rate-limit schedule. The status survives
    there only as the message's leading token.
    """
    response = getattr(exc.__cause__, "response", None)
    status = getattr(response, "status_code", None)
    if status is not None:
        return status
    match = _STATUS_PREFIX_RE.match(str(exc))
    return int(match.group(1)) if match else None


def _classify_body_error(message: str) -> RetryCategory | None:
    """Match a Comic Vine body `error` string; None when unrecognized."""
    lowered = message.lower()
    for phrase, category in _CV_BODY_ERRORS:
        if phrase in lowered:
            return category
    return None


def _classify_service_error(exc: BaseException) -> RetryCategory:
    """
    Disambiguate a plain simyan ServiceError by cause, status and message.

    Three signals, in order of reliability: the chained cause (the only
    thing that distinguishes a client-side rate-limit wait from a real
    read timeout), the HTTP status, and finally Comic Vine's body `error`
    string. Anything unrecognized is treated as transient — the
    conservative choice, since retrying a permanent failure only costs
    time while giving up on a transient one loses the lookup.
    """
    # Client-side rate-limit cap exhaustion: ServiceError("Service took
    # too long to respond") whose __cause__ is requests'
    # Timeout("Rate limit not cleared within max_delay=..."). Only the
    # cause distinguishes it from a genuine read timeout.
    if "rate limit not cleared" in str(exc.__cause__ or "").lower():
        return RetryCategory.RATE_LIMIT
    status = _service_error_status(exc)
    if status is not None:
        return _STATUS_CATEGORIES.get(status, RetryCategory.TRANSIENT)
    return _classify_body_error(str(exc)) or RetryCategory.TRANSIENT


class ComicVineOnlineSource(OnlineSource):
    """Wraps simyan for the ComicVine API."""

    name: ClassVar[str] = "comicvine"
    metadata_source: ClassVar[MetadataSources] = MetadataSources.COMICVINE_API
    metadata_format: ClassVar[MetadataFormats] = MetadataFormats.COMICVINE_API

    @override
    def is_configured(self) -> bool:
        """ComicVine requires an api_key."""
        return bool(self._credentials.key)

    @override
    @staticmethod
    def classify_retry_exception(exc: BaseException) -> RetryCategory | None:
        """
        Classify simyan's exceptions.

        simyan encodes the failure in its class hierarchy (ServiceError >
        AuthenticationError on HTTP 401 and Comic Vine body status 100,
        RateLimitError on HTTP 429/420 and body status 107), so the two
        cases worth retrying differently arrive already typed. The
        remaining ServiceErrors need `_classify_service_error`.

        RateLimitError and AuthenticationError both subclass
        ServiceError, so they must be tested before it.
        """
        from simyan.errors import AuthenticationError, RateLimitError, ServiceError

        if isinstance(exc, RateLimitError):  # 429/420 or body 107; msg may be None
            return RetryCategory.RATE_LIMIT
        if isinstance(exc, AuthenticationError):  # HTTP 401 or body status 100
            return RetryCategory.AUTH
        if isinstance(exc, ServiceError):
            return _classify_service_error(exc)
        return None

    def _get_session(self) -> Comicvine:
        """
        Return the process-wide simyan client shared by this credential set.

        Sources are rebuilt per file (`_build_active_online_sources` in
        comicbox/box/online_lookup.py), so memoizing on `self` alone gave
        every file of a batch its own client — a fresh HTTPS connection
        pool, response-cache handle and ratelimit-bucket handle per
        comic. Memoizing by (api_key, base_url) at module scope lets
        every file, and every thread in `Runner._run_parallel`'s pool,
        reuse one. See `_sessions` for the first-build-wins
        contract.
        """
        if self._client is None:
            # Warn here rather than in _build_session so ignored-config
            # warnings don't depend on winning the session-cache miss;
            # warn_once keeps them at one line per process either way.
            self._warn_ignored_rate_limit_overrides()
            self._client = self._get_or_build_shared_session()
        return self._client

    def _session_config_signature(self) -> tuple:
        """Return the per-instance settings a built client bakes in."""
        cache = self._settings.cache
        return (cache.mode, cache.dir, cache.ttl)

    def _get_or_build_shared_session(self) -> Comicvine:
        key = (self._credentials.key or "", self._credentials.url or "")
        return _sessions.get_or_build(
            key, self._session_config_signature(), self._build_session
        )

    def _new_client(self, cache_expiry: Any) -> Comicvine:
        from simyan.comicvine import Comicvine

        # Both paths are always passed explicitly — simyan's defaults land
        # in ~/.cache/simyan, outside comicbox's cache dir.
        kwargs: dict[str, Any] = {
            "api_key": self._credentials.key,
            "user_agent": user_agent(),
            "cache_path": self.cache_db_path(),
            "cache_expiry": cache_expiry,
            "ratelimit_path": self.cache_db_path("rate_limit"),
        }
        if self._credentials.url:
            kwargs["base_url"] = self._credentials.url
        return Comicvine(**kwargs)

    def _build_session(self) -> Comicvine:
        resolved = self._resolve_response_cache()  # REFRESH unlinks in here
        client = self._new_client(self._cache_expiry(resolved))
        if resolved is not None:
            self._maintain_cache(client, self.cache_db_path())
        return client

    @override
    def probe(self) -> Mapping[str, Mapping[str, Any]] | None:
        """
        Verify the key with one one-row ``list_origins`` request.

        Origins have their own hourly bucket, which tagging never touches,
        so the probe costs no tagging budget. The request still goes through
        that shared bucket file, so it counts.
        """
        from requests_cache import DO_NOT_CACHE

        _refuse_spent_pool(self._settings, _PROBE_POOL)
        client = self._new_client(DO_NOT_CACHE)
        try:
            self._record_api_call("list_origins")
            client.list_origins(params={"limit": "1"}, max_results=1)
        finally:
            close_client(client)
        return shared_client_rate_limit_status(self._settings)

    # -- reading lists ----------------------------------------------------
    # One attempt each through the shared client, and no retry: a
    # reading-list fetch reports a failure to its caller, and an hour's
    # wait for a spent pool is refused before the request, not slept.

    def story_arc(self, arc_id: int) -> StoryArc:
        """Fetch a story arc: its name, dates and its issues' ids."""
        _refuse_spent_pool(self._settings, _STORY_ARC_POOL)
        self._record_api_call("get_story_arc")
        return self._get_session().get_story_arc(arc_id)

    def issues_by_id(self, ids: Sequence[int]) -> list[BasicIssue]:
        """List the issues with these ids, one call for each 100."""
        _refuse_spent_pool(self._settings, _ISSUES_POOL)
        self._record_api_call("list_issues")
        return self._get_session().list_issues(_id_filter(ids), max_results=len(ids))

    def volumes_by_id(self, ids: Sequence[int]) -> list[BasicVolume]:
        """List the volumes with these ids, one call for each 100."""
        _refuse_spent_pool(self._settings, _VOLUMES_POOL)
        self._record_api_call("list_volumes")
        return self._get_session().list_volumes(_id_filter(ids), max_results=len(ids))

    @staticmethod
    def _cache_expiry(resolved: tuple[Path, timedelta] | None) -> Any:
        """
        Map comicbox's resolved cache mode/ttl onto simyan's `cache_expiry`.

        `DO_NOT_CACHE` is the whole of CacheMode.OFF: simyan no longer
        passes `cache_control`, so a response's own cache headers cannot
        re-derive an expiry and get themselves written anyway, and
        requests_cache counts "disabled by expiration" against reads and
        writes alike. Under simyan 3.x this needed a private reach-in to
        set `session.settings.disabled`.

        A zero ttl means "keep forever" rather than "expire instantly" —
        `NEVER_EXPIRE`, since OFF already covers not caching.
        """
        from requests_cache import DO_NOT_CACHE, NEVER_EXPIRE

        if resolved is None:  # CacheMode.OFF
            return DO_NOT_CACHE
        _, ttl = resolved
        return ttl if ttl.total_seconds() > 0 else NEVER_EXPIRE

    def _warn_ignored_rate_limit_overrides(self) -> None:
        from comicbox.config.online.settings import resolve_rate_limit

        limits = resolve_rate_limit(self._settings, self.name)
        if limits.per_second is not None or limits.per_hour is not None:
            # Sources are rebuilt per file; warn_once keeps this at one
            # line per process instead of one per file in a batch run.
            warn_once(
                f"{self.name}:rate-limit-override",
                f"online {self.name}: rate_limit.per_second/per_hour "
                "overrides are ignored — simyan manages ComicVine "
                "rates internally (1/sec, 200/hr)",
            )

    def _maintain_cache(self, client: Comicvine, cache_path: Path) -> None:
        """
        Purge expired rows, drop the v2 table, and vacuum if bloated.

        requests_cache never deletes expired rows on its own (simyan v2's
        cache did, on open) — without the purge the freelist-based vacuum
        trigger would rarely fire and the cache would grow unbounded.
        Runs once per process per cache file.
        """
        from comicbox.formats.base.online.vacuum import vacuum_if_bloated

        if not cache_path.exists():
            return
        with _maintenance_lock:
            if str(cache_path) in _maintained_cache_paths:
                return
            _maintained_cache_paths.add(str(cache_path))
        try:
            # The session and its cache are private simyan surface (typed
            # Any accordingly); degrade to "no purge" on a rename.
            cache: Any = client._session.cache  # noqa: SLF001
            # vacuum=False: requests_cache's SQLite backend would otherwise
            # rewrite the whole file on every purge; vacuum_if_bloated below
            # only does so when the freelist justifies it.
            cache.delete(expired=True, vacuum=False)
        except Exception as exc:
            logger.debug(f"online {self.name}: cache purge skipped: {exc}")
        _drop_v2_cache_table(cache_path)
        vacuum_if_bloated(cache_path)

    @with_retry()
    def get(self, issue_id: int) -> dict[str, Any]:
        """
        Fetch one ComicVine issue by id; return its model dump.

        CV's issue endpoint does NOT include the publisher inline —
        `Issue.volume` is a bare `GenericEntry`. We chase one extra
        request to ``get_volume(volume.id)`` to pull
        ``Volume.publisher`` and inject it under a top-level ``publisher``
        key for the transform to pick up. simyan's response cache is
        URL-keyed, so this is "+1 API call per unique volume" rather
        than per issue — successive issues from the same volume are free.

        ``Volume.aliases``, start year, issue count and description ride
        along on that same fetch and are injected onto the volume block for
        the transform to read as series detail.
        """
        session = self._get_session()
        self._record_api_call("get_issue")
        issue = session.get_issue(issue_id)
        dump: dict[str, Any] = issue.model_dump(mode="json")
        # `issue.volume` is a GenericEntry with id; fetch the full volume
        # to get its publisher. Best-effort — log and continue on failure.
        volume_id = (issue.volume.id if issue.volume else None) or (
            (dump.get("volume") or {}).get("id")
        )
        if volume_id is not None:
            self._enrich_from_volume(session, dump, int(volume_id))
        return dump

    def _enrich_from_volume(
        self, session: Any, dump: dict[str, Any], volume_id: int
    ) -> None:
        """
        Inject the volume's publisher and series detail into an issue dump.

        Best-effort: a source-side failure leaves the issue without them
        rather than failing the fetch. An abort is not such a failure --
        it ends the whole lookup, as in `OnlineSource.lookup_issue`.
        """
        try:
            volume = self._get_volume_with_retry(session, volume_id)
        except OnlineLookupAbortedError:
            raise
        except Exception as exc:
            logger.warning(
                f"online {self.name}: get_volume({volume_id}) failed; "
                f"publisher and series detail will be missing from this issue: {exc}"
            )
            return
        if volume.publisher is not None:
            dump["publisher"] = volume.publisher.model_dump(mode="json")
        if not isinstance(volume_dump := dump.get("volume"), dict):
            return
        detail = {
            "aliases": volume.aliases,
            "start_year": volume.start_year,
            "issue_count": volume.issue_count,
            # `summary` is simyan's name for CV's short `deck`.
            "description": volume.description or volume.summary,
        }
        volume_dump.update({key: value for key, value in detail.items() if value})

    # Limit how many candidate volumes to expand into issue queries; each
    # volume → one extra `list_issues` API call under CV's 1/sec rate limit.
    _MAX_VOLUMES_PER_SEARCH: ClassVar[int] = 20

    # ComicVine `Images` field names from smallest to largest.
    # `thumbnail` is sufficient for pHash; the rest are fallbacks for
    # records where a particular size is missing.
    _COVER_URL_PREFERENCE: ClassVar[tuple[str, ...]] = (
        "thumbnail",
        "small_url",
        "medium_url",
        "screen_url",
        "super_url",
        "original_url",
    )

    # The same field names largest first, for the display-only full-size
    # url. `small_url` and `thumbnail` are deliberately absent: a record
    # carrying only those tiers has nothing genuinely larger to show, and
    # `cover_url_full` stays None rather than repeating the thumbnail.
    _COVER_URL_FULL_PREFERENCE: ClassVar[tuple[str, ...]] = (
        "original_url",
        "super_url",
        "screen_url",
        "medium_url",
    )

    # Variant covers ride in every issue-list row (`associated_images`: no
    # `field_list` is sent) as `original` urls. The matcher's second look
    # hashes them at `scale_large`, which resolved for all 30 variants
    # checked on 2026-12-13 (median 264 KB, against 594 KB for `original`)
    # and hashes within a few bits of the thumbnail the main cover is
    # hashed at.
    _VARIANT_ORIGINAL_SEGMENT: ClassVar[str] = "/uploads/original/"
    _VARIANT_SCALED_SEGMENT: ClassVar[str] = "/uploads/scale_large/"
    # The most variant covers kept per issue.
    _MAX_VARIANT_COVER_URLS: ClassVar[int] = 8

    @classmethod
    def _variant_cover_urls(cls, basic_issue: Any) -> tuple[str, ...]:
        """
        Return an issue row's variant cover urls, at the size the matcher hashes.

        A url without the `original` segment to rewrite is skipped rather
        than downloaded at full size.
        """
        urls = (
            url.replace(cls._VARIANT_ORIGINAL_SEGMENT, cls._VARIANT_SCALED_SEGMENT, 1)
            for image in basic_issue.associated_images
            if cls._VARIANT_ORIGINAL_SEGMENT in (url := str(image.url))
        )
        return tuple(islice(urls, cls._MAX_VARIANT_COVER_URLS))

    @staticmethod
    def _pick_cover_url(image: Any, preference: tuple[str, ...]) -> str | None:
        """Return the first url present on ``image``, in ``preference`` order."""
        if image is None:
            return None
        for attr in preference:
            url = getattr(image, attr, None)
            if url:
                return str(url)
        return None

    def _to_candidate(
        self,
        basic_issue: Any,
        volume: _VolumeFacts = _NO_VOLUME_FACTS,
    ) -> Candidate:
        """
        Map simyan's `BasicIssue` to a Candidate.

        ``volume.name`` overrides the series field when supplied — the
        two-step search has already resolved the volume so we use its
        canonical name even if `basic_issue.volume.name` is sparse.

        ``volume.alt_series`` carries the volume's aliases so the matcher
        can score a localized or variant title against the profile.
        """
        bi_volume = basic_issue.volume
        series = volume.name or (bi_volume.name if bi_volume else "") or ""
        cover_year = basic_issue.cover_date.year if basic_issue.cover_date else None
        image = basic_issue.image
        cover_url = self._pick_cover_url(image, self._COVER_URL_PREFERENCE)
        site_url = str(basic_issue.site_url) if basic_issue.site_url else ""
        summary = CandidateSummary(
            series=series,
            issue=basic_issue.number or "",
            year=cover_year,
            publisher=None,  # BasicIssue from search doesn't include publisher
            page_count=None,
            cover_url=cover_url,
            variant_label=None,
            alt_series=volume.alt_series,
            # Free: the six Images variants ride in the search response
            # comicbox already paid for.
            cover_url_full=self._pick_cover_url(image, self._COVER_URL_FULL_PREFERENCE),
            series_start_year=volume.start_year,
            series_publisher=volume.publisher,
            series_issue_count=volume.issue_count,
            # Also free: no `field_list` is sent, so every issue row
            # carries its title and deck.
            issue_title=_display_text(getattr(basic_issue, "name", None)),
            issue_summary=_display_text(
                strip_html(getattr(basic_issue, "summary", None))
            ),
        )
        return Candidate(
            source=self.name,
            issue_id=basic_issue.id,
            summary=summary,
            url=site_url,
            # ComicVine doesn't expose a precomputed pHash; matcher will
            # download and hash on demand if needed.
            precomputed_cover_hash=None,
            alternate_cover_urls=self._variant_cover_urls(basic_issue),
            # CV's volume.id — propagated for calibration diagnostics
            # (lets us tell "variant cover of same volume" apart from
            # "wrong volume with the same name" when two candidates tie).
            volume_id=bi_volume.id if bi_volume else None,
        )

    # Cover-date window applied around `profile.year` when filtering
    # CV's per-volume issue lookup. ±2 years gives the year-only matcher
    # a small slop budget without admitting wholly-wrong-volume matches
    # that score well on every other signal.
    _COVER_DATE_WINDOW_YEARS: ClassVar[int] = 2

    # The most rows one per-volume issue-list request asks for: one page of
    # Comic Vine's offset paginator. simyan's default of 500 is five
    # requests, which the search budget counted as one. Capped, one budget
    # unit is one request; an unnumbered listing pages on, a unit a page,
    # while the budget lasts (`_page_on`). A number filter returns a row
    # or two anyway.
    _ISSUE_LIST_MAX_RESULTS: ClassVar[int] = 100

    # Maximum number of years a comic may pre-date its volume's start_year
    # before we treat the volume as causally impossible and skip the
    # per-volume issue lookup. A 1987 Wardens issue with profile.year=1987
    # cannot have been published in a reprint volume that started in 2008;
    # any candidate from that volume is a reprint with cover_date=1987
    # preserved from the original, score-identical to the original on
    # every signal the matcher reads. Skip-and-save-budget is cleaner
    # than admitting the candidate and hoping a tiebreaker resolves it.
    #
    # The slop=1 matches `s_year`'s diff=1 tolerance — we accept "started
    # the year after the comic's cover date" cases (off-by-one cover
    # dating across publisher fiscal year boundaries) without keeping
    # outright impossible volumes.
    _VOLUME_START_YEAR_SLOP: ClassVar[int] = 1

    @with_retry()
    def _get_volume_with_retry(self, session: Any, volume_id: int) -> Any:
        """
        Per-call retry wrapper around `session.get_volume`.

        This is the supplementary publisher-lookup call in `get()`. The
        outer `get()` is itself `@with_retry()`-decorated but its inner
        `try/except` swallows rate-limit errors as "best effort" —
        meaning under -j N contention every transient rate-limit on
        get_volume silently drops the publisher field. Wrapping the
        call here lets rate-limit hits replay transparently; the outer
        except only catches terminal failures (404, retries exhausted).
        """
        self._record_api_call("get_volume")
        return session.get_volume(volume_id)

    def _discover_volumes(
        self, session: Any, profile: ComicProfile, max_volumes: int
    ) -> list[Any]:
        """
        Union-of-narrow-and-fuzzy volume discovery.

        Always runs both:
        - Fuzzy `session.search_volumes(query)` — CV's text-relevance
          ranking. Surfaces canonical / popular volumes.
        - Narrow `session.list_volumes(name+start_year filter)` — only
          when profile.year is set. Surfaces the specific year's volume
          for Pattern A cases (reissues, trade collections, facsimiles)
          where CV's relevance buries the year-anchored volume below
          older canonical runs.

        Results are dedup'd by volume_id (fuzzy order preserved first;
        narrow's new entries appended). Both halves are independently
        capped at ``max_volumes``; the union is capped at
        ``2 * max_volumes``.

        Replaces the 2026-05-17 narrow-then-fuzzy approach which lost
        previously-correct fuzzy candidates whenever the narrow filter
        returned a wrong volume. Union preserves fuzzy's candidates so
        the matcher still scores them; narrow's contribution is purely
        additive.
        """
        # Fuzzy always runs (preserves today's behaviour as a floor).
        try:
            fuzzy = self._volume_search_with_retry(session, profile.series, max_volumes)
        except Exception as exc:
            logger.warning(f"online {self.name}: volume search failed: {exc}")
            raise

        if profile.year is None:
            return fuzzy

        try:
            narrow = self._volume_filter_search_with_retry(
                session, profile.series, profile.year, max_volumes
            )
        except OnlineLookupAbortedError:
            # An abort ends the whole lookup; it is not a source-side
            # failure to degrade past. Mirrors OnlineSource.lookup_issue.
            raise
        except Exception as exc:
            logger.info(
                f"online {self.name}: volume filter-search failed "
                f"({exc}); proceeding with fuzzy-only candidates"
            )
            return fuzzy

        if not narrow:
            return fuzzy

        # Dedup union, fuzzy first to preserve relevance ordering for
        # already-good cases. Narrow's new entries appended.
        fuzzy_ids = {v.id for v in fuzzy}
        narrow_only = [v for v in narrow if v.id not in fuzzy_ids]
        if narrow_only:
            logger.debug(
                f"online {self.name}: narrow filter added "
                f"{len(narrow_only)} volume(s) to fuzzy's {len(fuzzy)} "
                f"for series={profile.series!r} start_year={profile.year}"
            )
        return fuzzy + narrow_only

    @with_retry()
    def _volume_search_with_retry(
        self, session: Any, query: str, max_results: int
    ) -> list[Any]:
        """
        Per-call retry wrapper around `session.search_volumes(...)`.

        Mirrors the Metron `_series_list_with_retry` fix from the same
        2026-05-15-stress-100 audit pass: the volume-search call was
        un-retried, so under -j N contention a single rate-limit hit
        would drop the entire fixture's candidate set instead of
        retrying transparently.
        """
        self._record_api_call("search_volumes")
        return session.search_volumes(query=query, max_results=max_results)

    @with_retry()
    def _volume_filter_search_with_retry(
        self, session: Any, query: str, start_year: int, max_results: int
    ) -> list[Any]:
        """
        Narrow volume search via `list_volumes` server-side filter.

        Uses CV's `/volumes` endpoint with `name:<query>,start_year:<year>`
        filter — different code path from the fuzzy `/search` endpoint.
        Always paired with fuzzy via ``_discover_volumes``; never used
        as a replacement. See that method's docstring + the failure
        history in
        ``tasks/online-tagging/research-notes/cv-top-5-search-relevance.md``.
        """
        self._record_api_call("filter_volumes")
        # CV's filter syntax: `field1:value1,field2:value2`. Commas and
        # colons in the query would break the parser. Strip them — they're
        # rare in series names and won't affect icontains matching.
        safe_query = query.replace(",", " ").replace(":", " ").strip()
        return session.list_volumes(
            params={"filter": f"name:{safe_query},start_year:{start_year}"},
            max_results=max_results,
        )

    @override
    def _lookup_issue_in_volume(
        self, volume_id: int, issue_number: str | None
    ) -> Candidate | None:
        """
        Volume-scoped issue lookup; cheaper than the fuzzy search path.

        One ``list_issues`` call filtered by ``volume:`` + ``issue_number:``.
        Returns None without a request when there is no issue number: a
        bare ``volume:`` filter lists the whole volume and the first row
        would win. The base class's ``lookup_issue`` wrapper owns the
        failure semantics (plan §3.10).
        """
        number = strip_issue_leading_zeros(issue_number)
        if not number:
            return None
        session = self._get_session()
        candidates = self._list_issues_by_volume(session, volume_id, number)
        if not candidates:
            return None
        # First-result-wins on variant collisions; same approach as Metron.
        return candidates[0]

    @with_retry()
    def _list_issues_by_volume(
        self,
        session: Any,
        volume_id: int,
        issue_number: str | None,
        volume: _VolumeFacts = _NO_VOLUME_FACTS,
        *,
        year: int | None = None,
        offset: int = 0,
    ) -> list[Candidate]:
        """
        Run a single ``list_issues`` call constrained by volume id.

        One page of at most `_ISSUE_LIST_MAX_RESULTS` rows, from row
        ``offset``: one request, one budget unit.

        Used both by the fast path (`--series-id comicvine:<id>`) and by
        each iteration of the discovery two-step. ``volume`` carries what
        the discovery step's volume row knew onto the returned
        candidates' summary; the fast path has no row.

        ``year``, when supplied, narrows results to a ±_COVER_DATE_WINDOW_YEARS
        window around it via CV's ``cover_date:Y0-01-01|Y1-12-31``
        filter syntax. Cover-date drift is rarely more than ±1 year so a
        2-year slop is generous; this prevents wrong-volume picks (e.g.
        a 1986 series matching a 2005 collected edition with the same
        issue number) from polluting the candidate set in the first place.

        Decorated with ``@with_retry()`` so a rate-limit hit on this
        single call waits out the rate-limit backoff schedule and replays
        just the failed call. The outer ``search`` loop catches and continues
        on the FINAL failure after retries are exhausted, so transient
        rate-limit hits inside the loop no longer silently drop the
        per-volume issue data.
        """
        self._record_api_call("list_issues")
        issue_filter = [f"volume:{volume_id}"]
        if issue_number:
            issue_filter.append(f"issue_number:{issue_number}")
        if year is not None:
            window = self._COVER_DATE_WINDOW_YEARS
            issue_filter.append(
                f"cover_date:{year - window}-01-01|{year + window}-12-31"
            )
        params = {"filter": ",".join(issue_filter)}
        if offset:
            params["offset"] = str(offset)
        issues = session.list_issues(
            params=params, max_results=self._ISSUE_LIST_MAX_RESULTS
        )
        return [self._to_candidate(i, volume) for i in issues]

    def _volume_predates_comic(
        self, vol_start_year: int | None, comic_year: int | None
    ) -> bool:
        """
        Return True when the volume started so far after the comic to be impossible.

        Used to skip per-volume issue queries for volumes whose `start_year`
        is later than the comic year + slop. Reprint volumes (which copy the
        original's cover_date onto their issues) are score-identical to
        the original on every signal the matcher reads — the only thing
        that distinguishes them is their volume start_year, and the
        matcher doesn't see that. Filtering at search time avoids both
        wrong-volume picks and the wasted `list_issues` call.

        Returns False (i.e. keep the volume) when either input is None —
        we'd rather over-include than drop the right answer on missing
        data.
        """
        if vol_start_year is None or comic_year is None:
            return False
        return vol_start_year > comic_year + self._VOLUME_START_YEAR_SLOP

    @override
    def search(self, profile: ComicProfile) -> list[Candidate]:
        """
        Search ComicVine for candidate issues matching the profile.

        ComicVine's ``list_issues`` filter has no series/volume-name field —
        its `name:` filter matches the *issue's* title, which is rarely
        useful. So we do the canonical two-step:

        1. Full-text-search for volumes matching the series name. (The
           ``list_volumes`` filter `name:` is strict and trips on
           punctuation: "GI Joe" vs "G.I. Joe". Full-text search is
           more permissive.)
        2. For each volume, ``list_issues`` filtered by ``volume:VOL_ID``
           and ``issue_number:N`` → candidate issues for that volume.

        ``--series-id comicvine:<id>`` short-circuits step 1 and runs
        only step 2 against the supplied volume id.

        Volumes whose ``start_year`` is *later* than ``profile.year + 1``
        (causally impossible — a reprint volume started in 2008 cannot
        contain the original 1987 issue) are dropped before step 2;
        otherwise ``start_year`` is NOT used as a filter, since a comic
        dated 2020 can legitimately be issue #100 of a series that
        started in 1963. ``profile.year`` is also used as a per-issue
        ``cover_date`` window (±2 years) inside step 2, to keep
        wrong-volume candidates with the same issue number out of the
        candidate set entirely. If that year filter returns empty (CV
        has issues with missing cover_date), we retry once without it.
        """
        session = self._get_session()
        issue_number = strip_issue_leading_zeros(profile.issue)
        year = profile.year
        # Fast path: --series-id comicvine:<id> skips the volume search and
        # goes straight to a single list_issues call constrained by that
        # volume id, saving the discovery API call.
        explicit_sid = self._settings.lookup.series_ids.get(self.name)
        if explicit_sid is not None:
            return self._search_explicit_volume(
                session, explicit_sid, issue_number, year
            )

        if not profile.series:
            logger.debug(
                f"online {self.name}: no series in profile; cannot search CV "
                "(use --id comicvine:<id> for direct lookup, or "
                "--series-id comicvine:<id>)"
            )
            return []

        # Phase D: `minimal` effort caps the volume-search breadth more
        # aggressively than the class default (20 → 5). Cuts the per-volume
        # `list_issues` fan-out further at scale; the pre-filter already
        # drops obvious mismatches but the long tail of weakly-matching
        # volumes adds up across thousands of comics.
        max_volumes = self._effort_max_results(self._MAX_VOLUMES_PER_SEARCH)
        volumes = self._discover_volumes(session, profile, max_volumes)
        if not volumes:
            logger.info(
                f"online {self.name}: no volumes match series {profile.series!r}"
            )
            return []
        self._log_discovery_sample(
            volumes,
            lambda v: f"{v.name} ({v.id})",
            noun="volumes",
            query=f"series={profile.series!r}",
        )

        # Pre-call filter threshold from the resolved effort. The values
        # are calibrated and live in `series_filter.threshold_for`: at the
        # `balanced` default the filter drops obvious mismatches before
        # they cost a call, and `thorough` turns it off.
        name_threshold = self._effort_name_threshold()

        budget = self._new_search_budget()
        candidates, failure = self._fan_out(
            session,
            volumes,
            profile=profile,
            issue_number=issue_number,
            year=year,
            name_threshold=name_threshold,
            budget=budget,
        )
        if budget.dropped or budget.pages_cut:
            # Never truncate silently: a short candidate list has to be
            # distinguishable from a thin one upstream.
            cut = []
            if budget.dropped:
                cut.append(f"{budget.dropped} volume(s) not queried")
            if budget.pages_cut:
                cut.append("issue lists cut short")
            logger.info(
                f"online {self.name}: {budget.exhausted_reason()} after "
                f"{budget.spent} issue-list call(s) for "
                f"series={profile.series!r}; {', '.join(cut)}. Use "
                "`--effort thorough` (config key `online.tuning.effort`) "
                "to search them all."
            )
        if failure is not None:
            raise failure
        return candidates

    def _search_explicit_volume(
        self,
        session: Any,
        explicit_sid: int,
        issue_number: str | None,
        year: int | None,
    ) -> list[Candidate]:
        """List the issues of the volume ``--series-id`` named."""
        budget = self._new_search_budget()
        budget.take()  # the first call always goes; pages are budgeted
        pending: list[_Listing] = []
        try:
            candidates = self._list_with_year_retry(
                session,
                explicit_sid,
                issue_number,
                year=year,
                budget=budget,
                pending=pending,
            )
        except Exception as exc:
            logger.warning(
                f"online {self.name}: issue-list for volume {explicit_sid} "
                f"failed: {exc}"
            )
            raise
        self._page_on(session, pending, budget, candidates)
        if budget.pages_cut:
            logger.info(
                f"online {self.name}: {budget.exhausted_reason()} after "
                f"{budget.spent} issue-list call(s) for volume "
                f"{explicit_sid}; issue list cut short."
            )
        return candidates

    def _fan_out(
        self,
        session: Any,
        volumes: Sequence[Any],
        *,
        profile: ComicProfile,
        issue_number: str | None,
        year: int | None,
        name_threshold: float,
        budget: _SearchBudget,
    ) -> tuple[list[Candidate], Exception | None]:
        """
        List each volume's matching issues, degrading past a failed volume.

        One volume's failure costs only its candidates while another
        volume still offers some. When nothing came back and any volume
        failed -- an outage, a spent pool, or one failure beside volumes
        without the issue -- the last failure comes back for the caller to
        raise, so the lookup reports a failed search rather than a
        no-match: the answer may have been in the volume that failed. A
        volume a filter or the budget skipped was never asked and counts
        for neither.

        Every kept volume's first page comes first, in discovery order;
        unnumbered listings then page on (`_page_on`).
        """
        candidates: list[Candidate] = []
        failure: Exception | None = None
        pending: list[_Listing] = []
        for vol in volumes:
            try:
                found = self._candidates_for_volume(
                    session,
                    vol,
                    profile=profile,
                    issue_number=issue_number,
                    year=year,
                    name_threshold=name_threshold,
                    budget=budget,
                    pending=pending,
                )
            except OnlineLookupAbortedError:
                # An abort ends the whole lookup; it is not a source-side
                # failure to degrade past. Mirrors OnlineSource.lookup_issue.
                raise
            except Exception as exc:
                logger.warning(
                    f"online {self.name}: issue-list for volume {vol.id} "
                    f"({vol.name!r}) failed: {exc}"
                )
                failure = exc
                continue
            if found:
                candidates.extend(found)
        failure = self._page_on(session, pending, budget, candidates) or failure
        return candidates, None if candidates else failure

    def _page_on(
        self,
        session: Any,
        pending: list[_Listing],
        budget: _SearchBudget,
        candidates: list[Candidate],
    ) -> Exception | None:
        """
        Page on through unnumbered listings while the budget lasts.

        Breadth first and deterministic: one more page for each listing
        in turn, in discovery order, round after round, so when the
        budget cannot cover them all the earlier volumes are never paged
        deeper than the later ones by more than a page. Each page costs a
        unit before it is sent. A listing ends at a short page. A failed
        page ends its listing and is returned, the last one, for the
        caller to weigh; what earlier pages found is kept.
        """
        page_size = self._ISSUE_LIST_MAX_RESULTS
        failure: Exception | None = None
        while pending:
            next_round: list[_Listing] = []
            for listing in pending:
                if not budget.take_page():
                    return failure
                try:
                    page = self._list_issues_by_volume(
                        session,
                        listing.volume_id,
                        None,
                        listing.volume,
                        year=listing.year,
                        offset=listing.offset,
                    )
                except OnlineLookupAbortedError:
                    raise
                except Exception as exc:
                    logger.warning(
                        f"online {self.name}: issue-list page at row "
                        f"{listing.offset} for volume {listing.volume_id} "
                        f"failed: {exc}"
                    )
                    failure = exc
                    continue
                candidates.extend(page)
                if len(page) >= page_size:
                    next_round.append(
                        replace(listing, offset=listing.offset + page_size)
                    )
            pending = next_round
        return failure

    def _new_search_budget(self) -> _SearchBudget:
        """Resolve this search's pre-call fan-out limits from the effort knob."""
        from comicbox.config.online.settings import resolve_effort

        max_calls = max_calls_for(resolve_effort(self._settings, self.name))
        deadline = None if max_calls is None else time.monotonic() + _SEARCH_DEADLINE_S
        return _SearchBudget(max_calls=max_calls, deadline=deadline)

    def _candidates_for_volume(
        self,
        session: Any,
        vol: Any,
        *,
        profile: ComicProfile,
        issue_number: str | None,
        year: int | None,
        name_threshold: float,
        budget: _SearchBudget | None = None,
        pending: list[_Listing] | None = None,
    ) -> list[Candidate] | None:
        """
        Apply pre-call filters and (if kept) fetch the volume's matching issues.

        Returns None when a filter or the budget skipped the volume, so no
        request was made; the caller handles a failed request.

        Pre-filters in order: start_year causality (skip volumes that
        started after the comic), then series-name fuzzy match (skip
        volumes whose name diverges from `profile.series` past the
        effort threshold), then the per-search call/deadline budget.
        The name filters log at debug level so calibration runs can audit
        drops; the budget's drops are counted and reported once by the
        caller. The actual `list_issues` call only fires for volumes that
        survive every gate.

        The volume's aliases are read off the already-fetched search
        result — no extra API call — and both widen the name gate and
        ride onto the candidates for the matcher's series signal. Its
        start year, publisher and issue count ride along for display.
        """
        vol_start = getattr(vol, "start_year", None)
        if self._volume_predates_comic(vol_start, year):
            logger.debug(
                f"online {self.name}: skipping volume {vol.id} "
                f"({vol.name!r}, start_year={vol_start}); comic "
                f"year={year} predates the volume — issue cannot "
                f"originate here."
            )
            return None
        alt_series = tuple(split_aliases(getattr(vol, "aliases", None)))
        if not should_keep_volume_name(
            profile.series, vol.name, name_threshold, alt_names=alt_series
        ):
            logger.debug(
                f"online {self.name}: skipping volume {vol.id} "
                f"({vol.name!r}); name dissimilar to "
                f"profile.series={profile.series!r} (threshold="
                f"{name_threshold:.2f}, effort pre-filter)."
            )
            return None
        if budget is not None and not budget.take():
            return None
        return self._list_with_year_retry(
            session,
            vol.id,
            issue_number,
            _VolumeFacts.from_volume(vol, alt_series),
            year=year,
            budget=budget,
            pending=pending,
        )

    def _list_with_year_retry(
        self,
        session: Any,
        volume_id: int,
        issue_number: str | None,
        volume: _VolumeFacts = _NO_VOLUME_FACTS,
        *,
        year: int | None,
        budget: _SearchBudget | None = None,
        pending: list[_Listing] | None = None,
    ) -> list[Candidate]:
        """
        Per-volume issue lookup with a year-window filter and one fallback.

        The first page only. An unnumbered page that came back full is
        appended to ``pending`` with the filter that produced it, for
        `_page_on` to continue.

        Tries `cover_date:Y±2` first (cuts out wrong-volume candidates).
        If that returns empty AND a year was supplied, retries without
        the year filter — cover_date can be missing on CV issues, and
        we'd rather see *something* and let the matcher score it than
        wrongly drop the right answer.

        That fallback is a second rate-limited call, so it claims from
        the same per-search budget the first one did. This is why the
        budget is counted in CALLS rather than in volumes: a volume can
        cost one or two.
        """
        candidates = self._list_issues_by_volume(
            session, volume_id, issue_number, volume, year=year
        )
        if not candidates and year is not None:
            if budget is not None and not budget.take():
                return candidates
            year = None
            candidates = self._list_issues_by_volume(
                session, volume_id, issue_number, volume, year=None
            )
        if (
            pending is not None
            and not issue_number
            and len(candidates) >= self._ISSUE_LIST_MAX_RESULTS
        ):
            pending.append(
                _Listing(volume_id, volume, year, self._ISSUE_LIST_MAX_RESULTS)
            )
        return candidates
