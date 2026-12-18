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
"""

from typing import Any

from comicbox.box.computed.date import ComicboxComputedDate
from comicbox.formats.comicbox.schema import (
    STORIES_KEY,
    TITLE_KEY,
    ComicboxSchemaMixin,
)

_TITLE_STORIES_DELIMITER = ";"
_TITLE_STORIES_JOIN_DELIMITER = f"{_TITLE_STORIES_DELIMITER} "
_PAIR_KEYS = (TITLE_KEY, STORIES_KEY)
_TITLE_ONLY = frozenset({TITLE_KEY})
_STORIES_ONLY = frozenset({STORIES_KEY})


class ComicboxComputedStoriesTitle(ComicboxComputedDate):
    """Computed Stories and Title Methods."""

    def _deciding_title_stories(self) -> frozenset[str]:
        """Name which of title and stories the deciding source states."""
        for source in reversed(self._merge_order()):
            stated = {
                key
                for loaded in self.get_normalized_metadata(source) or ()
                if (sub_md := loaded.metadata.get(ComicboxSchemaMixin.ROOT_TAG))
                for key in _PAIR_KEYS
                if sub_md.get(key)
            }
            if stated:
                return frozenset(stated)
        return frozenset()

    def _get_computed_from_stories(
        self, sub_data: dict[str, Any], **_kwargs: Any
    ) -> dict[str, str] | None:
        """Build the title out of the stories when they decide it."""
        stories = sub_data.get(STORIES_KEY)
        if not stories or self._deciding_title_stories() != _STORIES_ONLY:
            return None
        return {TITLE_KEY: _TITLE_STORIES_JOIN_DELIMITER.join(stories)}

    def _get_computed_from_title(
        self, sub_data: dict[str, Any], **_kwargs: Any
    ) -> dict[str, dict] | None:
        """
        Read the stories out of the title when it decides them.

        A story the title still names keeps what is known about it, such as
        its identifiers; the stories it no longer names go.
        """
        title = sub_data.get(TITLE_KEY)
        if not title or self._deciding_title_stories() != _TITLE_ONLY:
            return None
        old_stories = sub_data.get(STORIES_KEY) or {}
        stories = {
            story: old_stories.get(story, {})
            for story in (raw.strip() for raw in title.split(_TITLE_STORIES_DELIMITER))
            if story
        }
        if not stories:
            return None
        return {STORIES_KEY: stories}
