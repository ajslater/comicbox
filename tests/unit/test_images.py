"""The optional image codecs: JPEG XL through the ``jxl`` extra."""

from __future__ import annotations

from io import BytesIO
from typing import TYPE_CHECKING

import pytest
from PIL import Image

from comicbox import images
from comicbox.doctor import images as doctor_images
from comicbox.doctor.context import DoctorContext
from comicbox.doctor.result import Status
from comicbox.formats.base.online.cover_hash import compute_phash

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _fresh_registration() -> Iterator[None]:
    """Each test registers from scratch, and leaves the real result cached."""
    images.register_codecs.cache_clear()
    yield
    images.register_codecs.cache_clear()


def _fail_plugin_import(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the plugin's import fail and Pillow lack the codec it registers."""

    def no_plugin(name: str) -> None:
        reason = f"No module named {name!r}"
        raise ModuleNotFoundError(reason, name=name)

    monkeypatch.setattr(images, "import_module", no_plugin)
    registered = dict(Image.registered_extensions())
    registered.pop(".jxl", None)
    monkeypatch.setattr(Image, "registered_extensions", lambda: registered)


def test_register_codecs_registers_jxl() -> None:
    pytest.importorskip("pillow_jxl")
    assert images.register_codecs() is None
    assert Image.registered_extensions()[".jxl"] == "JXL"


def test_jxl_cover_hashes_like_its_png() -> None:
    """A lossless JPEG XL of the doctor's test card hashes the same."""
    pytest.importorskip("pillow_jxl")
    images.register_codecs()
    with Image.open(BytesIO(doctor_images._test_card_png())) as card:
        buffer = BytesIO()
        card.save(buffer, "JXL", lossless=True)
    assert compute_phash(buffer.getvalue()) == doctor_images._CARD_PHASH


def test_doctor_lists_the_jxl_codec() -> None:
    pytest.importorskip("pillow_jxl")
    (row,) = doctor_images.check_pillow(DoctorContext())
    assert row.status is Status.OK
    assert "jxl" in row.detail.split(" · ")[0].split()


def test_missing_plugin_returns_the_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _fail_plugin_import(monkeypatch)
    error = images.register_codecs()
    assert isinstance(error, ImportError)
    assert error.name == "pillow_jxl"
    assert images.register_codecs() is error  # cached: imported once


def test_missing_plugin_is_ok_in_the_doctor(monkeypatch: pytest.MonkeyPatch) -> None:
    _fail_plugin_import(monkeypatch)
    (row,) = doctor_images.check_pillow(DoctorContext())
    assert row.status is Status.OK
    assert row.detail.endswith("no jxl codec: pip install 'comicbox[jxl]'")
