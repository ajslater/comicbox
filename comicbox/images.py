"""
Optional image codecs for Pillow.

Pillow has no JPEG XL decoder. The optional ``jxl`` extra installs
``pillow-jxl-plugin``, which registers one with Pillow when it is imported.
It is GPL-3.0-or-later, so it stays an optional extra and comicbox never
imports it until something is about to open an image.

Never import Pillow or the plugin at module scope here: ``import comicbox``
must load neither.
"""

from __future__ import annotations

from functools import cache
from importlib import import_module
from typing import Final

__all__ = ("register_codecs",)

JXL_EXTRA_FIX: Final = "pip install 'comicbox[jxl]'"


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
    except ImportError as exc:
        return exc
    return None
