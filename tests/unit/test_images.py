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

    from comicbox.doctor.result import CheckResult


@pytest.fixture(autouse=True)
def _fresh_registration() -> Iterator[None]:
    """Each test registers from scratch, and leaves the real result cached."""
    images.register_codecs.cache_clear()
    yield
    images.register_codecs.cache_clear()


def _fail_plugin_import(
    monkeypatch: pytest.MonkeyPatch, error: type[ImportError] = ModuleNotFoundError
) -> None:
    """Make the plugin's import fail and Pillow lack the codec it registers."""

    def no_plugin(name: str) -> None:
        reason = f"No module named {name!r}"
        raise error(reason, name=name)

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


def test_jxl_decodes_with_named_tiles() -> None:
    """Pillow 13.1 reads a tile's offset by name; the plugin builds tuples."""
    pytest.importorskip("pillow_jxl")
    images.register_codecs()
    buffer = BytesIO()
    Image.new("RGB", (4, 3), (10, 200, 30)).save(buffer, "JXL", lossless=True)
    with Image.open(BytesIO(buffer.getvalue())) as img:
        img.load()
        assert img.format == "JXL"
        assert img.size == (4, 3)
        assert img.getpixel((3, 2)) == (10, 200, 30)


def test_registering_again_does_not_stack_the_tile_patch() -> None:
    plugin = pytest.importorskip("pillow_jxl.JpegXLImagePlugin")
    images.register_codecs()
    patched = plugin.JXLImageFile.load_prepare
    images.register_codecs.cache_clear()
    images.register_codecs()
    assert plugin.JXLImageFile.load_prepare is patched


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


def test_missing_plugin_is_ok_in_the_pillow_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fail_plugin_import(monkeypatch)
    (row,) = doctor_images.check_pillow(DoctorContext())
    assert row.status is Status.OK
    assert row.detail.endswith("no jxl codec")


# -- the doctor's JPEG XL row ---------------------------------------------


def _jxl_row() -> CheckResult:
    (row,) = doctor_images.check_jxl(DoctorContext())
    assert row.name == "JPEG XL"
    return row


def _installed(monkeypatch: pytest.MonkeyPatch, version: str = "1.3.8") -> None:
    monkeypatch.setattr(doctor_images, "dist_version", lambda _name: version)


def test_jxl_absent_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    _installed(monkeypatch, "")
    row = _jxl_row()
    assert row.status is Status.OFF
    assert not row.status.is_failure
    assert row.detail == "pillow-jxl-plugin not installed"
    assert row.fix == "pip install 'comicbox[jxl]'"


def test_jxl_installed_is_ok() -> None:
    pytest.importorskip("pillow_jxl")
    row = _jxl_row()
    assert row.status is Status.OK
    assert str(row.found).startswith("pillow-jxl-plugin ")
    assert row.detail == "codec registered"


def test_jxl_wrong_version(monkeypatch: pytest.MonkeyPatch) -> None:
    _installed(monkeypatch, "0.9.0")
    row = _jxl_row()
    assert row.status is Status.WRONG_VERSION
    assert row.detail.startswith("comicbox requires pillow-jxl-plugin")


@pytest.mark.parametrize(
    ("error", "status"),
    [(ModuleNotFoundError, Status.MISSING), (ImportError, Status.MISCONFIGURED)],
    ids=["module_gone", "wont_load"],
)
def test_jxl_installed_but_broken_carries_the_error(
    monkeypatch: pytest.MonkeyPatch, error: type[ImportError], status: Status
) -> None:
    """Installed but not importable: telling the user to install it is wrong."""
    _installed(monkeypatch)
    _fail_plugin_import(monkeypatch, error)
    row = _jxl_row()
    assert row.status is status
    assert row.status.is_failure
    assert row.detail == "can't import pillow_jxl: No module named 'pillow_jxl'"
    assert row.fix.startswith("pip install --force-reinstall 'pillow-jxl-plugin")
