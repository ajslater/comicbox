"""Get Metadata mixin."""

from collections.abc import Mapping
from copy import deepcopy
from types import MappingProxyType
from typing import Any

from glom import Delete, glom
from loguru import logger

from comicbox.box.computed import ComicboxComputed
from comicbox.box.computed.stories_title import (
    retitle_from_stories,
    title_is_joined_stories,
)
from comicbox.formats import MetadataFormats
from comicbox.formats.base.schemas.cache import get_schema
from comicbox.formats.comicbox.schema import ComicboxSchemaMixin


class ComicboxMetadata(ComicboxComputed):
    """Get Metadata mixin."""

    def _set_computed_merged_metadata_delete(self, merged_md: dict[str, Any]) -> None:
        """Delete keys with glom."""
        sub_data = merged_md.get(ComicboxSchemaMixin.ROOT_TAG)
        retitle = isinstance(sub_data, dict) and title_is_joined_stories(sub_data)
        # The computed pass earns delete keys of its own — date parts that
        # cannot form a real date. Deleting only the config's meant those
        # were flagged and then kept.
        for key_path in sorted(self._all_delete_keys()):
            try:
                delete = Delete(key_path, ignore_missing=True)
                glom(sub_data, delete)
            except Exception as exc:
                logger.warning(f"Could not delete key path {key_path}: {exc}")
        if retitle:
            # A story deleted by its path left a title that still named it.
            retitle_from_stories(sub_data)

    def _set_computed_merged_metadata(self) -> None:
        # The computed pass already merged each delta into its own snapshot,
        # in order, because every action has to see what the ones before it
        # produced. Replaying the same deltas onto a second copy of the
        # merged metadata here did that identical work twice.
        # Deep copy, not dict(): the delete below reaches into nested dicts,
        # and a shallow copy would mutate the ones the computed cache still
        # references.
        merged_md = deepcopy(dict(self.get_computed_merged_metadata()))
        self._set_computed_merged_metadata_delete(merged_md)
        self._metadata = MappingProxyType(merged_md)
        self._metadata_dict_formats = self._dict_formats

    def get_internal_metadata(self) -> MappingProxyType:
        """
        Return the internal metadata from the archive.

        Most external applications should use box.to_dict()
        """
        # Recompute when the dict-format context changed — without this,
        # the first to_dict() format's computed pages froze into the
        # cache for every later call under a different format. None is
        # the set_internal_metadata wildcard: pinned for every context.
        stale = (
            self._metadata_dict_formats is not None
            and self._metadata_dict_formats != self._dict_formats
        )
        if not self._metadata or stale:
            self._set_computed_merged_metadata()
        return self._metadata

    def set_internal_metadata(self, metadata: Mapping) -> None:
        """Programmatically set the raw metadata."""
        self._metadata = MappingProxyType(metadata)
        # Wildcard: pinned metadata is never recomputed for a different
        # dict-format context.
        self._metadata_dict_formats = None
        # Covers come from the metadata's pages and cover_image.
        self._cover_paths = None

    def _to_dict(
        self,
        fmt: MetadataFormats = MetadataFormats.COMICBOX_YAML,
    ) -> tuple:
        # Get schema instance.
        schema_class = fmt.value.schema_class
        schema = get_schema(schema_class, path=self._path)

        # Get transformed md
        transform = self._get_transform(fmt.value.transform_class)

        try:
            # dict_format is used to determine whether or not to compute some values
            # currently only pages & page_count
            self._dict_formats = frozenset({fmt})
            md = self.get_internal_metadata()
            md = transform.from_comicbox(md)
        finally:
            self._dict_formats = frozenset()

        return schema, MappingProxyType(md)

    def to_dict(
        self,
        fmt: MetadataFormats = MetadataFormats.COMICBOX_YAML,
        **kwargs: Any,
    ) -> dict:
        """Get merged metadata as a dict."""
        schema, md = self._to_dict(fmt)
        dump = schema.dump(md, **kwargs)
        return dict(dump)

    def to_string(
        self,
        fmt: MetadataFormats = MetadataFormats.COMICBOX_YAML,
        **kwargs: Any,
    ) -> str:
        """Get mergeesized metadata as a string."""
        schema, md = self._to_dict(fmt)
        return schema.dumps(md, **kwargs)
