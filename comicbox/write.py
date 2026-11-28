"""
Public write API: single-file ``write_metadata`` and batch ``bulk_write``.

Wraps the existing ``Comicbox(...).dump()`` plumbing with a documented,
Codex-facing surface:

- ``merge_mode``: ``"additive"`` / ``"update"`` / ``"replace"`` — picks
  the merge strategy applied to the patch dict against the comic's
  existing metadata. ``None`` (the default) defers to the config's
  ``write.merge_mode``, itself ``additive`` unless a config file or
  ``--merge-mode`` says otherwise. See
  :class:`comicbox.config.settings.MergeMode`.
- ``formats``: which on-archive formats to write back (ComicInfo.xml,
  comicbox.yaml, …). Names match the ``MetadataFormats`` enum value.
- ``delete_keys``: glom key paths removed from the final metadata
  before writing. Merging can only add or replace — an empty patch
  value is pruned by the schema, so this is the *only* way a write can
  clear an existing field.
- ``dry_run``: return the would-be-written payload instead of touching
  the archive.

``bulk_write`` orchestrates the same call over many files via a process-
global ``ThreadPoolExecutor`` (writes are I/O bound — full archive
repack per CBZ). A module-level semaphore caps concurrent writes so a
big batch can't starve other disk traffic.
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Mapping
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal, TypeAlias

from comicbox.box import Comicbox
from comicbox.box.archive.write import file_key
from comicbox.config import get_config
from comicbox.config.formats import KEEP_KEYWORD
from comicbox.config.settings import MergeMode
from comicbox.events import (
    BatchFinished,
    BatchStarted,
    FileError,
    FileParsed,
    FileShortCircuited,
)
from comicbox.exceptions import ComicboxError, MetadataError

# Historical import path for the write exceptions; the definitions live in
# comicbox.exceptions so they share the ComicboxError base without cycles. The
# redundant alias marks each as an explicit re-export for the old path.
from comicbox.exceptions import (
    DestinationOccupiedError as DestinationOccupiedError,  # noqa: PLC0414
)
from comicbox.exceptions import (
    WriteValidationError as WriteValidationError,  # noqa: PLC0414
)
from comicbox.formats import MetadataFormats
from comicbox.formats.comicbox.schema import ComicboxSchemaMixin
from comicbox.formats.sources import MetadataSources
from comicbox.predict import predict_write_destination

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable, Iterator
    from pathlib import Path

    from comicbox.box.archive.write import FileKey
    from comicbox.config.settings import ComicboxSettings
    from comicbox.events import EventHandler


Mode: TypeAlias = Literal["additive", "update", "replace"]
FormatName: TypeAlias = str  # Matches MetadataFormats.name; e.g. "COMIC_INFO".

# Module-level cap on concurrent writes across the process. CBZ writes
# fully repack the archive; running too many in parallel just contends
# on disk IO. Codex can bump this if its workload calls for it.
_MAX_CONCURRENT_WRITES = 8
_write_semaphore = threading.BoundedSemaphore(_MAX_CONCURRENT_WRITES)


@dataclass(frozen=True, slots=True)
class WriteResult:
    """Per-file outcome of a write."""

    path: Path
    written: bool = False
    dry_run_payload: dict[str, str] | None = None
    error: BaseException | None = None
    # True when the batch was cancelled before this file's write started
    # (stop_on_error tripped, or the caller set the cancel event).
    cancelled: bool = False
    # On-disk path after a successful write. Differs from ``path`` when the
    # write converted the archive to CBZ (CBR/CBT/CB7 sources are unwritable,
    # so a write repacks them; the original survives alongside the new CBZ
    # unless the config sets ``general.delete_orig``). None for dry runs,
    # errors, and cancellations, which leave the archive untouched.
    final_path: Path | None = None


@dataclass(frozen=True, slots=True)
class _BatchOptions:
    """The settings every stage of the bulk-write pipeline reads."""

    # How many writes may be in the pool at once.
    window: int
    base_config: ComicboxSettings | None
    # The caller's item count, which preflight failures do not reduce:
    # every event still reports a position in the submitted list.
    total: int
    on_event: EventHandler | None
    stop_on_error: bool
    cancel: threading.Event | None
    preflight: bool


@dataclass(frozen=True, slots=True)
class BulkWriteItem:
    """One unit of work for ``bulk_write``."""

    path: Path
    patch: Mapping[str, Any]
    # None defers to the base config's write.merge_mode (default: additive).
    merge_mode: Mode | None = None
    formats: frozenset[FormatName] | None = None
    delete_keys: frozenset[str] | None = None


def write_metadata(
    path: Path,
    patch: Mapping[str, Any],
    *,
    merge_mode: Mode | None = None,
    formats: Iterable[FormatName] | None = None,
    delete_keys: Iterable[str] | None = None,
    dry_run: bool = False,
    base_config: ComicboxSettings | None = None,
) -> WriteResult:
    """
    Write metadata to one comic archive.

    ``patch`` is a comicbox-shaped dict — either the contents *under* the
    ``"comicbox"`` root tag, or the root-wrapped form ``Comicbox.to_dict``
    returns (``{"comicbox": {...}}``); the wrapper is detected and
    unwrapped so the natural round-trip works.

    ``merge_mode`` selects how the patch overlays the comic's existing
    tags: ``"additive"`` (dicts recurse, lists concatenate),
    ``"replace"`` (dicts recurse, lists overwrite) or ``"update"``
    (top level keys replaced wholesale, siblings of a patched key
    dropped). ``None`` defers to the config's ``write.merge_mode``; an
    explicit value always wins. See
    :class:`comicbox.config.settings.MergeMode`.

    ``delete_keys`` are glom key paths (relative to the root tag, e.g.
    ``"summary"`` or ``"series.name"``) removed from the final merged
    metadata before serialization — the only way a write can *clear* an
    existing field, since empty patch values are pruned on schema load
    and merging never removes. They are layered onto the config's
    ``general.delete_keys``; unknown keys are ignored. The patch may be
    empty when ``delete_keys`` is non-empty (a pure-clear write).

    ``formats`` may include ``"keep"``: the write then removes no tag
    format the comic already carries, and writes the ones it read back
    beside those named, so ``["keep"]`` alone rewrites what the comic has.
    A comic with nothing to keep and none named is not written, without
    an error.

    With ``dry_run=True`` no archive is touched; the result's
    ``dry_run_payload`` carries the serialized would-be-written content
    per format written (keyed by format name).
    """
    patch = _unwrap_root_tag(patch) if patch else {}
    delete_key_set = _normalize_delete_keys(delete_keys)
    if not patch and not delete_key_set:
        msg = (
            "write_metadata(): patch must be a non-empty mapping"
            " unless delete_keys is non-empty"
        )
        raise WriteValidationError(msg)
    mode_enum = _validate_merge_mode(merge_mode) if merge_mode is not None else None
    fmt_set, keep = _resolve_formats(formats)
    settings = _build_write_settings(
        mode_enum,
        fmt_set,
        delete_keys=delete_key_set,
        base_config=base_config,
        keep=keep,
    )
    # A delete-only write passes no API metadata; the archive's own
    # sources minus delete_keys are what gets rewritten.
    wrapped: dict[str, Any] | None = (
        {ComicboxSchemaMixin.ROOT_TAG: dict(patch)} if patch else None
    )

    try:
        return _write_comic(
            path, settings, wrapped, fmt_set, keep=keep, dry_run=dry_run
        )
    except Exception as exc:
        return WriteResult(path=path, error=exc)


def _write_comic(
    path: Path,
    settings: ComicboxSettings,
    wrapped: dict[str, Any] | None,
    fmt_set: frozenset[MetadataFormats],
    *,
    keep: bool,
    dry_run: bool,
) -> WriteResult:
    """Write, or with ``dry_run`` serialize, one comic; raise what fails."""
    with Comicbox(path, config=settings, metadata=wrapped) as cb:
        if _patch_did_not_load(cb, settings, wrapped):
            reason = (
                f"{path}: the patch did not load as comicbox metadata; nothing written."
            )
            return WriteResult(path=path, error=MetadataError(reason))
        written = _keep_formats(cb, settings) if keep else fmt_set
        # The config's dry run too: dump() would write nothing under it.
        if dry_run or settings.general.dry_run:
            payload = {fmt.name: cb.to_string(fmt) for fmt in written or ()}
            return WriteResult(path=path, written=False, dry_run_payload=payload)
        if written is None:
            return WriteResult(path=path, written=False)
        cb.dump()
        # Capture before the context closes: dump() repacks unwritable
        # archives (CBR/CBT/CB7) into a CBZ and moves the box onto the
        # new path. Callers tracking files on disk need where the
        # archive actually ended up, not where it was submitted.
        final_path = cb.get_path() or path
    return WriteResult(path=path, written=True, final_path=final_path)


def _patch_did_not_load(
    cb: Comicbox, settings: ComicboxSettings, wrapped: dict[str, Any] | None
) -> bool:
    """
    Report a patch that loaded nothing, so writing it would change nothing.

    Written anyway, the comic was rewritten from its own tags and reported
    as written with none of the patch applied. With delete_keys the write
    still does something: it deletes them.
    """
    return (
        wrapped is not None
        and not settings.general.delete_keys
        and not cb.get_loaded_metadata(MetadataSources.API)
    )


def _keep_formats(
    cb: Comicbox, settings: ComicboxSettings
) -> frozenset[MetadataFormats] | None:
    """
    Get what a ``keep`` write of this comic writes, or None when nothing.

    Raises when a tag file it carries could not be parsed.
    """
    formats = cb.get_write_formats() or frozenset()
    if formats or settings.convert.cbz or settings.write.delete_all_tags:
        return formats
    return None


def _run_bulk_write(
    pool: ThreadPoolExecutor,
    indexed_items: Iterable[tuple[int, BulkWriteItem]],
    options: _BatchOptions,
) -> Iterator[tuple[WriteResult, bool]]:
    """
    Submit a bounded window of items, drain completions, refill.

    Draining leads submission so a tripped ``cancel`` event genuinely stops
    work: unsubmitted items are never handed to the pool and are yielded as
    cancelled results. Yields (result, ok) pairs.

    Items arrive pre-enumerated: the preflight drops failures from the
    batch, and the survivors keep the index they were submitted under so
    their events still report their own position in the caller's list.
    """
    cancel = options.cancel
    queue = deque(indexed_items)
    pending: dict[Future, tuple[int, BulkWriteItem]] = {}
    while pending or queue:
        if cancel is not None and cancel.is_set():
            yield from _flush_cancelled(queue)
        else:
            while queue and len(pending) < options.window:
                index, item = queue.popleft()
                future = pool.submit(_write_one, item, options.base_config, cancel)
                pending[future] = (index, item)
        if not pending:
            break
        yield from _drain_completed(pending, options)


def _flush_cancelled(
    queue: deque[tuple[int, BulkWriteItem]],
) -> Iterator[tuple[WriteResult, bool]]:
    """Drain unsubmitted items as cancelled results."""
    while queue:
        _index, item = queue.popleft()
        yield WriteResult(path=item.path, cancelled=True), False


def _drain_completed(
    pending: dict[Future, tuple[int, BulkWriteItem]],
    options: _BatchOptions,
) -> Iterator[tuple[WriteResult, bool]]:
    """Wait for at least one completion; yield and signal cancel on error."""
    done, _running = wait(pending, return_when=FIRST_COMPLETED)
    for future in done:
        index, item = pending.pop(future)
        try:
            result = future.result()
        except Exception as exc:
            result = WriteResult(path=item.path, error=exc)
        if (
            result.error is not None
            and options.stop_on_error
            and options.cancel is not None
        ):
            options.cancel.set()
        ok = _emit_write_event(result, index, options.total, options.on_event)
        yield result, ok


def _preflight_destinations(
    indexed_items: list[tuple[int, BulkWriteItem]],
    options: _BatchOptions,
) -> tuple[list[tuple[int, BulkWriteItem]], list[tuple[int, WriteResult]]]:
    """
    Sniff every destination before any archive is written.

    Returns (survivors, failures) as (index, ...) pairs, both keeping the
    caller's submission indices.

    Deliberately serial, although the sniff is pure I/O and would run
    happily on the pool: the claim map's "first submission wins" has to be
    deterministic, and that determinism *is* the improvement over the
    ``_INFLIGHT_DESTINATIONS`` thread race it replaces. Parallelizing this
    loop would optimize a guarantee back into a race.
    """
    cancel = options.cancel
    config = get_config(options.base_config)
    # Destination file -> the first item that claimed it. One item can't
    # collide with itself, so a single-item batch needs no map.
    claimed: dict[FileKey, Path] = {}
    use_claim_map = len(indexed_items) > 1
    survivors: list[tuple[int, BulkWriteItem]] = []
    failures: list[tuple[int, WriteResult]] = []
    cancelled_from: int | None = None
    for position, (index, item) in enumerate(indexed_items):
        if cancel is not None and cancel.is_set():
            cancelled_from = position
            break
        error = _preflight_one(item.path, config, claimed if use_claim_map else None)
        if error is None:
            survivors.append((index, item))
        else:
            failures.append((index, WriteResult(path=item.path, error=error)))
    if cancelled_from is not None:
        # Cancelled mid-sniff: every item still unsniffed, and every
        # survivor sniffed so far, is reported cancelled rather than run.
        for index, item in indexed_items[cancelled_from:]:
            failures.append((index, WriteResult(path=item.path, cancelled=True)))
        for index, item in survivors:
            failures.append((index, WriteResult(path=item.path, cancelled=True)))
        failures.sort(key=lambda pair: pair[0])
        survivors = []
    return survivors, failures


def _preflight_one(
    path: Path,
    config: ComicboxSettings,
    claimed: dict[FileKey, Path] | None,
) -> BaseException | None:
    """
    Sniff one destination; return the error that refuses it, or None.

    Destinations are told apart by the file they name (``file_key``), so a
    symlink or hard link submitted beside its target is the same archive
    twice: both written at once, it failed its CRC check in half of runs.
    """
    try:
        dest = predict_write_destination(path, base_config=config)
    except (ComicboxError, OSError) as exc:
        # A corrupt, missing, or unsupported archive fails here with the
        # sniff's own error, instead of after a pool round trip.
        return exc
    if dest.occupied:
        return DestinationOccupiedError(path, dest.destination, "convert")
    if claimed is None:
        return None
    key = file_key(dest.destination)
    occupant = claimed.get(key)
    if occupant is None:
        claimed[key] = path
        return None
    if dest.converts:
        return DestinationOccupiedError(path, dest.destination, "convert", occupant)
    # Not a conversion, so the destination is the path itself: the same
    # archive was submitted twice, perhaps by two names (a symlink or a hard
    # link beside its target). The earlier submission is the writer in
    # flight for it, which is what the inflight message already says.
    return DestinationOccupiedError(path, dest.destination, "inflight", occupant)


def _preflight_stage(
    indexed_items: list[tuple[int, BulkWriteItem]], options: _BatchOptions
) -> tuple[list[tuple[int, BulkWriteItem]], list[tuple[int, WriteResult]]]:
    """Sniff every destination, then trip ``stop_on_error`` if any refused."""
    survivors, failures = _preflight_destinations(indexed_items, options)
    if (
        options.stop_on_error
        and options.cancel is not None
        and any(result.error is not None for _index, result in failures)
    ):
        # Set before the pool sees anything, so the survivors flush as
        # cancelled exactly as a worker error under stop_on_error would.
        options.cancel.set()
    return survivors, failures


def _emit_batch_finished(
    on_event: EventHandler | None, *, total: int, parsed: int, errored: int
) -> None:
    """No-op if no handler; else fire the per-batch summary event."""
    if on_event is None:
        return
    on_event(
        BatchFinished(
            total=total,
            parsed=parsed,
            short_circuited=0,
            errored=errored,
        )
    )


def bulk_write(
    items: Iterable[BulkWriteItem],
    *,
    workers: int | None = None,
    on_event: EventHandler | None = None,
    stop_on_error: bool = False,
    cancel: threading.Event | None = None,
    base_config: ComicboxSettings | None = None,
    preflight: bool = True,
) -> Generator[WriteResult, None, None]:
    """
    Write metadata to many files in parallel.

    Returns an iterator that MUST be drained: writes are submitted in a
    bounded window as results are consumed, so discarding the iterator
    without iterating performs no writes. Input handling, the
    ``BatchStarted`` event, and pool creation happen eagerly at call
    time. Abandoning the iterator midway never blocks: queued writes are
    cancelled and in-flight ones finish in their worker threads.

    Yields :class:`WriteResult` per file in *completion* order, not
    submission order. Caller may pass a ``cancel`` :class:`threading.Event`;
    once set, no new writes start: in-flight writes run to completion and
    every queued file is reported with ``cancelled=True``. With
    ``stop_on_error=True`` the first failed write trips the same
    cancellation (an internal event is created if the caller didn't pass
    one). ``on_event`` receives the shared :class:`comicbox.events`
    stream (``BatchStarted`` / ``FileParsed`` / ``FileError`` /
    ``BatchFinished``); cancelled files emit no per-file event.

    ``preflight`` (default on) sniffs every destination before any
    archive is written, on the first ``next()`` rather than at call
    time. It refuses a batch's collisions up front -- a destination
    already on disk, and two archives converging on one name -- so a
    batch fails fast instead of repacking an archive and refusing it at
    the end, and the loser of an in-batch collision is decided by
    submission order rather than by thread race. It also fails an
    unreadable or unsupported file here, with the sniff's own error.
    ``preflight=False`` restores the pre-5.2.0 behavior. The write path's
    own destination claim stays either way, as the backstop for
    *concurrent callers*: two ``bulk_write`` calls in one process see
    each other only through it.
    """
    item_list = list(items)
    total = len(item_list)
    if stop_on_error and cancel is None:
        # stop_on_error signals through the cancel event; make one if the
        # caller didn't supply their own.
        cancel = threading.Event()
    if on_event is not None:
        on_event(BatchStarted(total=total))
    # Eager pool creation; its threads only spawn on first submit, so a
    # never-iterated iterator leaks nothing.
    pool = ThreadPoolExecutor(max_workers=workers)
    # Submission window matches the pool width so the pool stays saturated
    # while no item waits in the pool's internal queue beyond cancel's reach.
    options = _BatchOptions(
        window=workers or _MAX_CONCURRENT_WRITES,
        base_config=base_config,
        total=total,
        on_event=on_event,
        stop_on_error=stop_on_error,
        cancel=cancel,
        preflight=preflight,
    )
    return _drain_bulk_write(pool, item_list, options)


def _drain_bulk_write(
    pool: ThreadPoolExecutor,
    items: list[BulkWriteItem],
    options: _BatchOptions,
) -> Generator[WriteResult, None, None]:
    """
    Drain the bulk-write pipeline; owns the pool's lifecycle.

    The preflight pre-pass runs here, on the first ``next()``, and not in
    ``bulk_write``: sniffing a 20k-file batch off a network mount must not
    block the call, where ``cancel`` is never consulted.
    """
    parsed = 0
    errored = 0
    indexed_items = list(enumerate(items))
    try:
        if options.preflight:
            indexed_items, failures = _preflight_stage(indexed_items, options)
            errored += sum(result.error is not None for _index, result in failures)
            for index, result in failures:
                _emit_write_event(result, index, options.total, options.on_event)
                yield result
        for result, ok in _run_bulk_write(pool, indexed_items, options):
            if result.error is not None:
                errored += 1
            elif ok:
                parsed += 1
            yield result
    finally:
        # Never block here: on abandonment this runs from the generator's
        # close(), and waiting out queued CBZ repacks would stall the
        # caller's error handling. Mirrors iter_process_files.
        pool.shutdown(wait=False, cancel_futures=True)
        _emit_batch_finished(
            options.on_event, total=options.total, parsed=parsed, errored=errored
        )


def _emit_write_event(
    result: WriteResult,
    index: int,
    total: int,
    on_event: EventHandler | None,
) -> bool:
    """Pick + emit the right event for a result. Return True if it was a parse."""
    if result.cancelled:
        # Cancelled files never started; they get no per-file event.
        return False
    if on_event is None:
        return result.error is None and result.dry_run_payload is None
    if result.error is not None:
        on_event(
            FileError(
                path=result.path,
                index=index,
                total=total,
                error=str(result.error),
            )
        )
        return False
    if result.dry_run_payload is not None:
        # "dry_run", not "filtered": the latter is the read-workflow
        # meaning (caller passed full_metadata=False) and misled event
        # consumers matching on the shared stream.
        on_event(
            FileShortCircuited(
                path=result.path,
                index=index,
                total=total,
                reason="dry_run",
            )
        )
        return False
    on_event(FileParsed(path=result.path, index=index, total=total))
    return True


# --- internals --------------------------------------------------------------


def _unwrap_root_tag(patch: Mapping[str, Any]) -> Mapping[str, Any]:
    """
    Accept a root-wrapped patch (the exact shape ``Comicbox.to_dict`` returns).

    Without this, the wrapper key would be silently dropped as unknown by
    the schema and the write would no-op while reporting success.
    """
    if set(patch) == {ComicboxSchemaMixin.ROOT_TAG}:
        inner = patch[ComicboxSchemaMixin.ROOT_TAG]
        if isinstance(inner, Mapping):
            return inner
    return patch


def _write_one(
    item: BulkWriteItem,
    base_config: ComicboxSettings | None,
    cancel: threading.Event | None = None,
) -> WriteResult:
    """Per-thread worker. Acquires the global write semaphore."""
    with _write_semaphore:
        # Re-check after the semaphore wait: the batch may have been
        # cancelled while this item was queued behind other writes.
        if cancel is not None and cancel.is_set():
            return WriteResult(path=item.path, cancelled=True)
        return write_metadata(
            item.path,
            item.patch,
            merge_mode=item.merge_mode,
            formats=item.formats,
            delete_keys=item.delete_keys,
            base_config=base_config,
        )


def _validate_merge_mode(merge_mode: Mode) -> MergeMode:
    try:
        return MergeMode(merge_mode)
    except ValueError as exc:
        valid = [mode.value for mode in MergeMode]
        msg = f"Unknown merge mode {merge_mode!r}; expected one of {valid}"
        raise WriteValidationError(msg) from exc


def _resolve_formats(
    formats: Iterable[FormatName] | None,
) -> tuple[frozenset[MetadataFormats], bool]:
    """
    Convert a mixed iterable of names / enum values to MetadataFormats.

    Returns the formats and whether the ``keep`` keyword was among them.
    """
    if not formats:
        msg = "write_metadata(): at least one format is required"
        raise WriteValidationError(msg)
    resolved: set[MetadataFormats] = set()
    keep = False
    for f in formats:
        if isinstance(f, MetadataFormats):
            resolved.add(f)
            continue
        if str(f).strip().lower() == KEEP_KEYWORD:
            keep = True
            continue
        try:
            resolved.add(MetadataFormats[str(f).upper()])
        except KeyError as exc:
            valid = ", ".join(m.name for m in MetadataFormats)
            msg = f"Unknown format {f!r}; expected one of: {valid}, or {KEEP_KEYWORD}"
            raise WriteValidationError(msg) from exc
    return frozenset(resolved), keep


def _normalize_delete_keys(delete_keys: Iterable[str] | None) -> frozenset[str]:
    """Coerce to key paths relative to the root tag, as config loading does."""
    if not delete_keys:
        return frozenset()
    normalized = (str(kp).removeprefix("comicbox.") for kp in delete_keys)
    return frozenset(kp for kp in normalized if kp)


def _build_write_settings(
    merge_mode: MergeMode | None,
    formats: frozenset[MetadataFormats],
    *,
    delete_keys: frozenset[str],
    base_config: ComicboxSettings | None,
    keep: bool = False,
) -> ComicboxSettings:
    """
    Layer write.merge_mode / write.formats / general.delete_keys over a base.

    ``keep`` sets write.keep_formats, as the formats given replace the
    base's: a base config's own ``keep`` does not carry over.
    """
    base = base_config or get_config()
    # replace() carries every other WriteSettings field forward; the old
    # field-by-field copy silently reset any newly added field to its
    # default for every caller passing base_config.
    #
    # An unset merge_mode must leave the base config's value alone.
    # Passing a resolved default here instead would overwrite whatever a
    # config file or --merge-mode had established, making those surfaces
    # dead for every API caller.
    # Deleting all tags wins over keeping them, as it does from the config.
    keep = keep and not base.write.delete_all_tags
    new_write = (
        replace(base.write, formats=formats, keep_formats=keep)
        if merge_mode is None
        else replace(
            base.write, formats=formats, keep_formats=keep, merge_mode=merge_mode
        )
    )
    if not delete_keys:
        return replace(base, write=new_write)
    new_general = replace(
        base.general, delete_keys=base.general.delete_keys | delete_keys
    )
    return replace(base, write=new_write, general=new_general)
