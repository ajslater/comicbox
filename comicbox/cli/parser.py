"""
Argparse layer for the comicbox CLI.

Config-tree args name their ``dest`` after the confuse template path they
set (``general.config``, ``read.except``, ...). ``set_args(dots=True)``
splits those dots into the nested config tree, so the parser and the
template share one string instead of a hand-maintained reshaping table.

Online runtime args (``--online``, ``--id``, ``--match``, ...) are the
exception: they stay flat and are consumed by ``runtime_online_inputs`` /
``build_online_settings`` directly, which need typed per-flag errors and
dynamically keyed maps that a fixed template can't express.
"""

import re
import sys
from argparse import Action, ArgumentParser, Namespace
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from rich_argparse import RichHelpFormatter

from comicbox._pdf import PAGE_FORMAT_VALUES, PDF_INSTALLED
from comicbox.config.online.settings import (
    DEFAULT_AUTO_THRESHOLD,
    CacheMode,
    Effort,
    MatchMode,
    Prompts,
)
from comicbox.config.settings import MergeMode

if sys.version_info >= (3, 12):
    from typing import override  # pyright: ignore[reportUnreachable]
else:
    from typing_extensions import override

if TYPE_CHECKING:
    from rich.console import Group

# Dests that deliberately do not name a config template path. Everything
# else must, and the dest drift test enforces it.
ONLINE_RUNTIME_DESTS = frozenset(
    {
        "online_sources",
        "explicit_ids",
        "explicit_series_ids",
        "match",
        "prompts",
        "rematch",
        "all_sources",
        "auth",
        "cache",
        "cache_dir",
        "cache_ttl",
        "auto_threshold",
        "effort",
        # Not online, but also not template paths:
        "paths",  # positional; already the template key
        "extract_pages",  # PageRangeAction writes convert.extract_pages_*
        "help",
    }
)

# Dests folded into another key by ``compute_config`` rather than landing
# on one of their own. Each is a CLI shorthand (-Q -> general.loglevel,
# -p/-v -> print.phases) that a config file may also set.
FOLDED_DESTS = frozenset({"general.quiet", "print.metadata", "print.version"})


class LazyEpilog:
    """
    Stand-in for the rich epilog that builds it only when help renders.

    argparse asks for the epilog in `format_help()` and nowhere else, but
    `build_epilog()` was called eagerly in `build_parser()` — so every
    `comicbox` invocation imported `comicbox.cli.epilog` (and through it
    the whole format registry) and assembled seven rich Tables that
    almost no run ever prints. Rich resolves any object exposing
    `__rich__` at render time, so the parser can hold this instead.
    """

    def __rich__(self) -> "Group":
        """Assemble the real epilog. Called by rich while rendering help."""
        from comicbox.cli.epilog import build_epilog

        return build_epilog()


class LazyDescription:
    """
    Stand-in for the description that says whether PDFs work only when help renders.

    Asking imports pdffile, and with it pymupdf: half a second that a run
    which prints no help should not pay. Rendered by rich, as LazyEpilog is.
    """

    def __rich__(self) -> str:
        """Assemble the real description. Called by rich while rendering help."""
        from comicbox import _pdf

        description = "Comic book archive multi format metadata read/write/transform tool and image extractor."
        if not _pdf.PDF_ENABLED:
            description += (
                " [yellow]Comicbox is not installed with PDF support.[/yellow]"
            )
        return description


class RichArgumentParser(ArgumentParser):
    """
    An ArgumentParser whose help is rich by default.

    Its subcommands' parsers are built from the same class, so they are
    rich too without each naming the formatter.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Default the formatter to rich."""
        kwargs.setdefault("formatter_class", RichHelpFormatter)
        super().__init__(*args, **kwargs)


class CSVAction(Action):
    """Parse comma delimited sequences."""

    @override
    def __call__(
        self,
        parser: ArgumentParser,
        namespace: Namespace,
        values: str | Sequence[Any] | None,
        option_string: str | None = None,
    ) -> None:
        """Parse comma delimited sequences."""
        if isinstance(values, str):
            values_array = [v.strip() for v in values.split(",") if v.strip()]
        elif isinstance(values, Sequence):
            values_array = list(values)
        else:
            return
        setattr(namespace, self.dest, values_array)


# A page index: plain decimal digits, or empty for an open end.
_PAGE_INDEX_RE = re.compile(r"[0-9]*")


def _page_parts(values: str | Sequence[Any] | None) -> list[str]:
    """Split a page index or range into one or two index strings, or raise."""
    parts = values.split(":") if isinstance(values, str) else list(values or ())
    if not 1 <= len(parts) <= 2 or not all(  # noqa: PLR2004
        isinstance(part, str) and _PAGE_INDEX_RE.fullmatch(part) for part in parts
    ):
        reason = f"expected N or N:M, got {values!r}"
        raise ValueError(reason)
    return parts


def _page_index(part: str) -> int | None:
    """Read one index string; empty is an open end."""
    return int(part) if part else None


def _page_range(values: str | Sequence[Any] | None) -> tuple[int | None, int | None]:
    """
    Read a page index ``N`` or a range ``N:M``, ``N:`` or ``:M``.

    Indexes are plain decimal digits, from 0, and a range is inclusive.
    Anything else names no page and raises ``ValueError``: an empty value
    or bare ``:``, a sign, an underscore, a third part, or a range that
    ends before it starts.
    """
    parts = _page_parts(values)
    index_from = _page_index(parts[0])
    index_to = index_from if len(parts) == 1 else _page_index(parts[1])
    if index_from is None and index_to is None:
        reason = f"expected N or N:M, got {values!r}"
        raise ValueError(reason)
    if index_from is not None and index_to is not None and index_to < index_from:
        reason = f"{values!r} ends before it starts"
        raise ValueError(reason)
    return index_from, index_to


class PageRangeAction(Action):
    """Parse page range delimited by ``:``."""

    @override
    def __call__(
        self,
        parser: ArgumentParser,
        namespace: Namespace,
        values: str | Sequence[Any] | None,
        option_string: str | None = None,
    ) -> None:
        """Parse a page index or range; anything else is a usage error."""
        try:
            index_from, index_to = _page_range(values)
        except ValueError as exc:
            # argparse makes a usage error only of its own exceptions.
            parser.error(f"--extract-pages: {exc}")

        # Dotted keys, matching the confuse template path directly. This
        # action's own dest stays None and is dropped by confuse.
        if index_from is not None:
            setattr(namespace, "convert.extract_pages_from", index_from)
        if index_to is not None:
            setattr(namespace, "convert.extract_pages_to", index_to)


def _add_general_group(parser: ArgumentParser) -> None:
    group = parser.add_argument_group("general")
    group.add_argument(
        "-c",
        "--config",
        metavar="PATH",
        action="store",
        default=None,
        dest="general.config",
        help="Path to an alternate config file.",
    )
    group.add_argument(
        "-r",
        "--recurse",
        action="store_true",
        default=None,
        dest="general.recurse",
        help="Perform selected actions recursively on directory arguments.",
    )
    group.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        default=None,
        dest="general.dry_run",
        help="Do not write anything to the filesystem. Report on what would be done.",
    )
    group.add_argument(
        "-Q",
        "--quiet",
        action="count",
        default=None,
        dest="general.quiet",
        help=(
            "Log less with each Q: [green]-Q[/green] hides info, "
            "[green]-QQ[/green] success messages, [green]-QQQ[/green] warnings "
            "and [green]-QQQQ[/green] errors. Never logs more than "
            "[green]general.loglevel[/green] would."
        ),
    )
    group.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=None,
        metavar="N",
        dest="general.jobs",
        help=(
            "Parallel workers across files. Default [green]1[/green] (serial). "
            "[green]4[/green] is the recommended ceiling for cold-cache batch runs."
        ),
    )
    group.add_argument(
        "-d",
        "--dest-path",
        default=None,
        metavar="PATH",
        dest="general.dest_path",
        help="Destination path for extracting pages and metadata.",
    )
    group.add_argument(
        "-m",
        "--metadata",
        action="append",
        default=None,
        metavar="YAML",
        dest="general.metadata_cli",
        help=(
            "Set metadata fields with linear YAML. (e.g.: [green]'keyA: value,"
            " keyB: \\[valueA,valueB,valueC], keyC: {subkey: {subsubkey: value}'[/green])"
            " Place a space after colons so they are properly parsed as YAML key"
            " value pairs. If your value contains a special YAML character (e.g."
            " :[]{}) quote the value. Linear YAML delineates subkeys with curly"
            " brackets in place of indentation. Repeatable."
        ),
    )
    group.add_argument(
        "-D",
        "--delete-keys",
        action=CSVAction,
        default=None,
        metavar="KEYS",
        dest="general.delete_keys",
        help=(
            "Delete a comma delimited list of comicbox glom key paths entirely from the final "
            "metadata. Example below."
        ),
    )
    group.add_argument(
        "--delete-orig",
        action="store_true",
        default=None,
        dest="general.delete_orig",
        help="Delete the original cbr, cbt, or cb7 file if it was converted to a cbz successfully.",
    )


def _add_read_group(parser: ArgumentParser) -> None:
    group = parser.add_argument_group("read")
    group.add_argument(
        "-f",
        "--read",
        action=CSVAction,
        metavar="FORMATS",
        default=None,
        dest="read.formats",
        help="Metadata formats to read. Defaults to all. Keys listed below.",
    )
    group.add_argument(
        "--read-except",
        action=CSVAction,
        metavar="FORMATS",
        default=None,
        dest="read.except",
        help="Subtract these formats from the read formats.",
    )


def _add_write_group(parser: ArgumentParser) -> None:
    group = parser.add_argument_group("write")
    group.add_argument(
        "-w",
        "--write",
        action=CSVAction,
        metavar="FORMATS",
        default=None,
        dest="write.formats",
        help=(
            "Write comic metadata formats back to the archive, removing every other tag"
            " file, unless 'keep' is among them: '-w keep' writes back the formats the"
            " comic has, '-w cix,keep' adds ComicInfo to them. A free-text archive"
            " comment, such as a scanner's note, is kept unless cbi is written in its"
            " place. A format the archive can't"
            " hold, such as pdf in a cbz, is skipped with a warning, and naming only"
            " such formats is refused. cbr, cbt and cb7 files are always converted to"
            " a cbz file. Format keys listed below."
        ),
    )
    group.add_argument(
        "--merge-mode",
        action="store",
        default=None,
        choices=tuple(mode.value for mode in MergeMode),
        metavar="MODE",
        dest="write.merge_mode",
        help=(
            "How supplied metadata merges into a comic's existing tags: "
            "[green]additive[/green] (default; dicts recurse, lists concatenate), "
            "[green]replace[/green] (dicts recurse, lists overwrite), "
            "[green]update[/green] (top level keys replaced wholesale, "
            "siblings of a patched key are dropped). Table below."
        ),
    )
    group.add_argument(
        "--stamp",
        action="store_true",
        default=None,
        dest="write.stamp",
        help=(
            "Normally comicbox only updates the notes (if enabled), tagger, and updated_at "
            "tags when performing a write or export action. This adds the stamps anyway."
        ),
    )
    group.add_argument(
        "--no-stamp-notes",
        action="store_false",
        default=None,
        dest="write.stamp_notes",
        help=(
            "Do not write the notes field with tagger, timestamp and identifiers "
            "when writing metadata out to a file."
        ),
    )
    group.add_argument(
        "--delete-all-tags",
        action="store_true",
        default=None,
        dest="write.delete_all_tags",
        help=(
            "Delete all tags from the archive: every tag file, the archive comment, and"
            " a PDF's own metadata. Overrides --write."
        ),
    )


def _add_print_group(parser: ArgumentParser) -> None:
    group = parser.add_argument_group("print")
    group.add_argument(
        "-P",
        "--print",
        action="store",
        default=None,
        metavar="PHASES",
        dest="print.phases",
        help=(
            "Print one or more phases of metadata processing. Pass a string of phase"
            " characters listed below (e.g. [green]slcm[/green])."
        ),
    )
    group.add_argument(
        "-p",
        "--print-metadata",
        action="store_true",
        default=None,
        dest="print.metadata",
        help="Print merged metadata. Shortcut for [green]--print p[/green].",
    )
    group.add_argument(
        "-v",
        "--version",
        action="store_true",
        default=None,
        dest="print.version",
        help="Print software version. Shortcut for [green]--print v[/green].",
    )
    group.add_argument(
        "--validate",
        action="store_true",
        default=None,
        dest="print.validate",
        help=(
            "Validate formats against schema if available. Schemas like ComicInfo enforce a "
            "strict tag order. Schema references at "
            "https://comicbox.readthedocs.io/schema/"
        ),
    )


def _add_convert_group(parser: ArgumentParser) -> None:
    group = parser.add_argument_group("convert")
    group.add_argument(
        "-z",
        "--cbz",
        action="store_true",
        default=None,
        dest="convert.cbz",
        help=(
            "Export the archive to CBZ format. Without [cyan]--write[/cyan] it writes "
            "back the tag formats the comic has; a PDF with no embedded tag file "
            "gets ComicInfo. "
            "When converting PDFs, by default each page is rendered to a jpeg. "
            "Try [cyan]--pdf-pages image[/cyan] if the PDF is a comic with only one big "
            "image per page."
        ),
    )
    group.add_argument(
        "--rename",
        action="store_true",
        default=None,
        dest="convert.rename",
        help="Rename the file with comicbox's filename format.",
    )
    group.add_argument(
        "-x",
        "--extract-pages",
        action=PageRangeAction,
        default=None,
        metavar="RANGE",
        dest="extract_pages",
        help=(
            "Extract a single page or [green]:[/green] delimited range of pages by zero based"
            " index to --dest-path."
        ),
    )
    group.add_argument(
        "-X",
        "--extract-covers",
        action="store_true",
        default=None,
        dest="convert.extract_covers",
        help="Extract cover pages.",
    )
    group.add_argument(
        "-i",
        "--import",
        action="append",
        default=None,
        metavar="PATH",
        dest="convert.import_paths",
        help="Import metadata from external files. Accepts quoted globs. Repeatable.",
    )
    group.add_argument(
        "-e",
        "--export",
        action=CSVAction,
        default=None,
        metavar="FORMATS",
        dest="convert.export_formats",
        help="Export metadata as external files to --dest-path. Format keys listed below.",
    )
    if PDF_INSTALLED:
        group.add_argument(
            "--pdf-pages",
            action="store",
            default=None,
            choices=PAGE_FORMAT_VALUES,
            metavar="MODE",
            dest="convert.pdf_pages",
            help="Method to extract pdf pages and covers. Valid values listed below.",
        )


def _add_online_lookup_group(parser: ArgumentParser) -> None:
    group = parser.add_argument_group("online: lookup")
    group.add_argument(
        "-o",
        "--online",
        action=CSVAction,
        dest="online_sources",
        default=None,
        metavar="SOURCES",
        help=(
            "Enable online metadata lookup. Pass [green]all[/green] to use "
            "every configured source, or a comma-separated list of sources "
            "to filter (e.g. [green]--online metron,comicvine,versedb[/green]). "
            "List order is run priority: the first source that matches "
            "wins, and with [cyan]--all-sources[/cyan] the first-listed "
            "source wins where sources disagree. A durable "
            "order can be set via the [cyan]online.lookup.sources[/cyan] "
            "config key. See the [cyan]Online sources[/cyan] table below."
        ),
    )
    group.add_argument(
        "-I",
        "--id",
        action="append",
        dest="explicit_ids",
        default=None,
        metavar="DB:ID",
        help=(
            "Skip search; tag by exact issue id from named source. "
            "Implicitly enables online for that source. "
            "ComicVine accepts both [green]comicvine:NNN[/green] and "
            "[green]comicvine:4000-NNN[/green]; VerseDB takes "
            "[green]versedb:NNN[/green]. Repeatable for cross-source "
            "confirmation (first non-error wins). Errors out if more than "
            "one input comic is submitted. Sources listed in the "
            "[cyan]Online sources[/cyan] table below."
        ),
    )
    group.add_argument(
        "--series-id",
        action="append",
        dest="explicit_series_ids",
        default=None,
        metavar="DB:ID",
        help=(
            "Constrain search to a specific series id from named source — "
            "skips the per-source series-discovery API call. "
            "Filename-extracted issue number and year still apply. "
            "Implicitly enables online for that source. "
            "ComicVine accepts both [green]comicvine:NNN[/green] "
            "and [green]comicvine:4050-NNN[/green] (volume resource type); "
            "VerseDB takes [green]versedb:NNN[/green]."
        ),
    )
    group.add_argument(
        "--match",
        action="store",
        default=None,
        choices=tuple(mode.value for mode in MatchMode),
        metavar="MODE",
        dest="match",
        help=(
            "Match-resolution aggressiveness: one of "
            "[green]ask[/green], [green]careful[/green], "
            "[green]auto[/green] (default), [green]eager[/green]. "
            "See the [cyan]Match Resolution[/cyan] table below."
        ),
    )
    group.add_argument(
        "--prompts",
        action="store",
        default=None,
        choices=tuple(prompts.value for prompts in Prompts),
        metavar="MODE",
        dest="prompts",
        help=(
            "Whether comicbox may prompt mid-run. "
            "[green]ask[/green] (default) or [green]never[/green] "
            "(turn 'prompt' decisions into 'skip' — required for cron / batch runs)."
        ),
    )
    group.add_argument(
        "--rematch",
        action="store_true",
        default=None,
        dest="rematch",
        help=(
            "Force a fresh search even if the comic has a stored upstream id, "
            "ignoring the fast stored-id refresh path."
        ),
    )
    group.add_argument(
        "--all-sources",
        action="store_true",
        default=None,
        dest="all_sources",
        help=(
            "Query every configured online source instead of stopping after "
            "the first one that contributes data (overrides the "
            "[cyan]online.lookup.first_wins[/cyan] config key). Sources run "
            "in [cyan]--online[/cyan] / config-key order, defaulting to "
            "[green]metron[/green], [green]comicvine[/green], then "
            "[green]versedb[/green], and the first-listed source wins "
            "where sources disagree; per-source "
            "[cyan]--id[/cyan] / [cyan]--series-id[/cyan] flags always run "
            "regardless."
        ),
    )


def add_online_auth_group(
    parser: ArgumentParser,
    sources: Sequence[str] = ("metron", "comicvine", "versedb"),
) -> None:
    """Add ``--auth``, its examples naming ``sources``; the reading-list CLI shares it."""
    examples = ", ".join(f"[green]--auth {source}:TOKEN[/green]" for source in sources)
    group = parser.add_argument_group("online: auth")
    group.add_argument(
        "-a",
        "--auth",
        action="append",
        default=None,
        metavar="SRC:TOKEN",
        dest="auth",
        help=(
            f"Per-source API token. Repeatable. Examples: {examples}. "
            "[green]comicvine:url=URL[/green] overrides the ComicVine API "
            "endpoint. A token on the command line lands in shell history; "
            "use the [cyan]COMICBOX_ONLINE__AUTH__<SOURCE>__KEY[/cyan] "
            "env vars where possible."
        ),
    )


def add_online_cache_group(parser: ArgumentParser) -> None:
    """Add the online cache options; the reading-list CLI shares them."""
    group = parser.add_argument_group("online: cache")
    group.add_argument(
        "--cache",
        action="store",
        default=None,
        choices=tuple(mode.value for mode in CacheMode),
        metavar="MODE",
        dest="cache",
        help=(
            "Cache mode for online responses: "
            "[green]on[/green] (default), [green]off[/green] (no read or write), "
            "[green]refresh[/green] (skip reads, write fresh results)."
        ),
    )
    group.add_argument(
        "--cache-dir",
        default=None,
        metavar="PATH",
        dest="cache_dir",
        help="Override the on-disk cache directory for online responses.",
    )
    group.add_argument(
        "--cache-ttl",
        default=None,
        metavar="DURATION",
        dest="cache_ttl",
        help=(
            "Cache entry TTL ([green]7d[/green], [green]24h[/green], [green]60m[/green],"
            " [green]0[/green] for no expiry)."
        ),
    )


def _add_online_tuning_group(parser: ArgumentParser) -> None:
    group = parser.add_argument_group("online: tuning")
    group.add_argument(
        "--auto-threshold",
        default=None,
        type=float,
        metavar="FLOAT",
        dest="auto_threshold",
        help=(
            "Global auto-write threshold in [green][0, 1][/green]. Default "
            f"[green]{DEFAULT_AUTO_THRESHOLD}[/green]. "
            "Per-source overrides via YAML only."
        ),
    )
    group.add_argument(
        "--effort",
        action="store",
        default=None,
        choices=tuple(effort.value for effort in Effort),
        metavar="MODE",
        dest="effort",
        help=(
            "Per-comic API effort for fan-out sources: [green]minimal[/green], "
            "[green]balanced[/green] (default), [green]thorough[/green]. Trades "
            "accuracy for fewer API calls on ComicVine; Metron and VerseDB don't "
            "fan out, so they ignore this. Per-source overrides via YAML only."
        ),
    )


def _add_target_group(parser: ArgumentParser) -> None:
    target_group = parser.add_argument_group("targets")
    target_group.add_argument(
        "paths",
        nargs="*",
        help="Paths to comic archives or directories.",
    )


def build_parser(*, prog: str | None = None) -> ArgumentParser:
    """
    Assemble the full comicbox argument parser from the group builders.

    ``prog`` overrides the program name in usage lines; ``comicbox doctor``
    passes its own so its ``--help`` doesn't claim to be a normal run.
    """
    parser = RichArgumentParser(
        prog=prog,
        description=LazyDescription(),
        epilog=LazyEpilog(),
        add_help=False,
    )
    _add_general_group(parser)
    _add_read_group(parser)
    _add_write_group(parser)
    _add_print_group(parser)
    _add_convert_group(parser)
    _add_online_lookup_group(parser)
    add_online_auth_group(parser)
    add_online_cache_group(parser)
    _add_online_tuning_group(parser)
    _add_target_group(parser)
    parser.add_argument(
        "-h", "--help", action="help", help="Show this help message and exit."
    )
    return parser
