"""
Optional image codecs for Pillow.

Pillow has no JPEG XL decoder. The optional ``jxl`` extra installs
``pillow-jxl-plugin``, which registers one with Pillow when it is imported.
It is GPL-3.0-or-later, so it stays an optional extra and comicbox never
imports it until something is about to open an image.

pillow-jxl-plugin <= 1.3.8 builds an image's tile list from plain tuples.
Pillow 13.1 reads a tile's ``offset`` by name, so loading any JPEG XL image
raises ``AttributeError: 'tuple' object has no attribute 'offset'``.
``register_codecs()`` patches the plugin to hand Pillow the named tuples it
expects, which is why it is the sanctioned way to load the plugin.

Never import Pillow or the plugin at module scope here: ``import comicbox``
must load neither.
"""

from __future__ import annotations

from functools import cache
from importlib import import_module
from typing import Final

__all__ = ("register_codecs",)

JXL_EXTRA_FIX: Final = "pip install 'comicbox[jxl]'"


def _name_jxl_tiles() -> None:
    """Make the plugin's tiles the named tuples Pillow 13.1 reads."""
    from PIL import ImageFile
    from pillow_jxl.JpegXLImagePlugin import JXLImageFile

    inherited = ImageFile.ImageFile.load_prepare
    if JXLImageFile.load_prepare is not inherited:
        # Already patched, or a later plugin prepares its own load.
        return

    def load_prepare(self: ImageFile.ImageFile) -> None:
        # Pillow calls this after the plugin's load() has built the tile
        # list and before it sorts that list by offset. Naming a tile that
        # is already named changes nothing, so this stays harmless once the
        # plugin builds them itself. Pillow's own plugins spell the type
        # this way.
        self.tile = [ImageFile._Tile(*tile) for tile in self.tile]  # noqa: SLF001
        inherited(self)

    JXLImageFile.load_prepare = load_prepare


@cache
def register_codecs() -> ImportError | None:
    """
    Register the optional codecs with Pillow, once per process.

    Call before opening an image. Returns ``None`` when the JPEG XL codec
    is registered, or the ``ImportError`` that stopped it, without raising,
    so callers carry on with Pillow's built-in codecs.
    """
    # Imported for its side effect alone: pillow_jxl registers the codec
    # with Pillow at import time, so a plain import reads as unused and
    # autofixers strip it.
    try:
        import_module("pillow_jxl")
        _name_jxl_tiles()
    except ImportError as exc:
        return exc
    return None
