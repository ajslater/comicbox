"""
Computed Stories and Title Methods.

A title and the stories say one thing twice, so one source decides both:
the highest-ranked source, in merge order, that states either. When it
states only one of them, the other is rebuilt from it, replacing whatever
a lower source said. When it states both, both stand as merged, even where
they differ.

A source states a key when any of its formats gives it a value, so an
archive whose ComicInfo has a ``Title`` and whose MetronInfo has
``Stories`` states both. Before, a title any source stated was never
rebuilt, so a patch that changed only the stories, or a Metron match,
which has no title tag, left the old title standing beside new stories.

A patch that adds to the sources below it adds to their stories, and a
comic that holds its stories only as a title holds them there: adding
stories to a ComicInfo-only comic adds them to its title instead of
replacing it. Deleting either deletes both, since each would rebuild the
other.
"""

from collections.abc import Iterable, Iterator, Mapping, MutableMapping
from collections.abc import Set as AbstractSet
from typing import Any

from loguru import logger

from comicbox.box.computed.date import ComicboxComputedDate
from comicbox.formats.comicbox.schema import (
    STORIES_KEY,
    TITLE_KEY,
    ComicboxSchemaMixin,
)
from comicbox.formats.sources import MetadataSources

_TITLE_STORIES_DELIMITER = ";"
_TITLE_STORIES_JOIN_DELIMITER = f"{_TITLE_STORIES_DELIMITER} "
_PAIR_KEYS = frozenset({TITLE_KEY, STORIES_KEY})
_TITLE_ONLY = frozenset({TITLE_KEY})
_STORIES_ONLY = frozenset({STORIES_KEY})
_NOTHING_STATED: tuple[None, frozenset[str]] = (None, frozenset())


def _split_title(title: str) -> tuple[str, ...]:
    """Read the stories out of a title, in order, each once."""
    names = (raw.strip() for raw in title.split(_TITLE_STORIES_DELIMITER))
    return tuple(dict.fromkeys(name for name in names if name))


def _join_stories(stories: Iterable[str]) -> str:
    return _TITLE_STORIES_JOIN_DELIMITER.join(stories)


def with_title_stories_pair(keys: AbstractSet[str]) -> frozenset[str]:
    """Delete the title and the stories together: each rebuilds the other."""
    if keys & _PAIR_KEYS:
        return frozenset(keys | _PAIR_KEYS)
    return frozenset(keys)


def title_is_joined_stories(sub_data: Mapping[str, Any]) -> bool:
    """Tell whether the title is nothing but the stories joined."""
    stories = sub_data.get(STORIES_KEY)
    return bool(stories) and sub_data.get(TITLE_KEY) == _join_stories(stories)


def retitle_from_stories(sub_data: MutableMapping[str, Any]) -> None:
    """Rebuild a title that was the stories joined from the stories left."""
    if stories := sub_data.get(STORIES_KEY):
        sub_data[TITLE_KEY] = _join_stories(stories)
        return
    sub_data.pop(TITLE_KEY, None)
    sub_data.pop(STORIES_KEY, None)


class ComicboxComputedStoriesTitle(ComicboxComputedDate):
    """Computed Stories and Title Methods."""

    # What has been said about this comic's title and stories. The computed
    # pass runs once for each format a write serializes, and said each
    # replacement every time.
    _title_stories_said: frozenset[str] = frozenset()

    def _stated_title_stories(self, source: MetadataSources) -> frozenset[str]:
        """Name which of title and stories one source states."""
        return frozenset(
            key
            for loaded in self.get_normalized_metadata(source) or ()
            if (sub_md := loaded.metadata.get(ComicboxSchemaMixin.ROOT_TAG))
            for key in _PAIR_KEYS
            if sub_md.get(key)
        )

    def _sources_stating_title_stories(
        self,
    ) -> Iterator[tuple[MetadataSources, frozenset[str]]]:
        """Walk the sources that state title or stories, from the top."""
        for source in reversed(self._merge_order()):
            if stated := self._stated_title_stories(source):
                yield source, stated

    def _deciding_title_stories(
        self,
    ) -> tuple[MetadataSources | None, frozenset[str]]:
        """Name the deciding source, and which of title and stories it states."""
        return next(self._sources_stating_title_stories(), _NOTHING_STATED)

    def _story_names(self, sources: Iterable[MetadataSources]) -> tuple[str, ...]:
        """Name the stories these sources give, in order, each once."""
        names = (
            name
            for source in sources
            for loaded in self.get_normalized_metadata(source) or ()
            if (sub_md := loaded.metadata.get(ComicboxSchemaMixin.ROOT_TAG))
            for name in sub_md.get(STORIES_KEY) or ()
        )
        return tuple(dict.fromkeys(names))

    def _stories_added_to_a_title(self) -> tuple[str, ...]:
        """
        Name the stories that adding patches give over a title.

        Only where every source above the highest one stating a title is a
        patch that adds stories and gives no title. Their names come in merge
        order, lowest patch first.
        """
        patches: list[MetadataSources] = []
        for source, stated in self._sources_stating_title_stories():
            if stated == _STORIES_ONLY and self._adds_to_lower_sources(source):
                patches.append(source)
            elif stated == _TITLE_ONLY and patches:
                return self._story_names(reversed(patches))
            else:
                break
        return ()

    def _say_title_stories(self, source: MetadataSources | None, said: str) -> None:
        """
        Say once that one of the pair replaced a different value.

        INFO when the caller or an online answer decided it. When the
        comic's own tags did, as they outrank its filename on every read, it
        is not news.
        """
        message = f"{self._path}: {said}"
        if message in self._title_stories_said:
            return
        self._title_stories_said = self._title_stories_said | {message}
        level = "INFO" if source and self._is_patch_or_online(source) else "DEBUG"
        logger.log(level, message)

    def _get_computed_from_stories(
        self, sub_data: dict[str, Any], **_kwargs: Any
    ) -> dict[str, Any] | None:
        """Build the title out of the stories when they decide it."""
        stories = sub_data.get(STORIES_KEY)
        source, stated = self._deciding_title_stories()
        if not stories or stated != _STORIES_ONLY:
            return None
        computed: dict[str, Any] = {}
        old_title = sub_data.get(TITLE_KEY)
        if added := self._stories_added_to_a_title():
            names = dict.fromkeys((*_split_title(old_title or ""), *added))
            stories = computed[STORIES_KEY] = {
                name: stories.get(name, {}) for name in names
            }
        title = computed[TITLE_KEY] = _join_stories(stories)
        if old_title and old_title != title and source:
            self._say_title_stories(
                source,
                f"title {old_title!r} replaced with {title!r},"
                f" from the stories {source.value.label} gives",
            )
        return computed

    def _get_computed_from_title(
        self, sub_data: dict[str, Any], **_kwargs: Any
    ) -> dict[str, dict] | None:
        """
        Read the stories out of the title when it decides them.

        A story the title still names keeps what is known about it, such as
        its identifiers; the stories it no longer names go.
        """
        title = sub_data.get(TITLE_KEY)
        source, stated = self._deciding_title_stories()
        if not title or stated != _TITLE_ONLY:
            return None
        old_stories = sub_data.get(STORIES_KEY) or {}
        stories = {story: old_stories.get(story, {}) for story in _split_title(title)}
        if not stories:
            return None
        if old_stories and set(old_stories) != set(stories) and source:
            self._say_title_stories(
                source,
                f"stories {', '.join(old_stories)} replaced with"
                f" {', '.join(stories)}, from the title {source.value.label} gives",
            )
        return {STORIES_KEY: stories}
