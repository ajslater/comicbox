"""
A fake simyan ``Comicvine`` for the ComicVine online-source tests.

It answers the two-step volume → issues search from in-memory volumes and
issues, and records every call it receives.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

from comicbox.config.online.settings import OnlineSettings, OnlineSourceCredentials
from comicbox.formats.comicvine_api.online_source import ComicVineOnlineSource

if TYPE_CHECKING:
    import pytest


class FakeBasicVolume:
    """A simyan ``BasicVolume`` with only the fields the search reads."""

    def __init__(
        self,
        vid: int,
        name: str,
        start_year: int | None = None,
        aliases: str | None = None,
        publisher: str | None = None,
        issue_count: int | None = None,
    ) -> None:
        """Hold a volume's id, name, start year, aliases, publisher and count."""
        self.id = vid
        self.name = name
        # simyan's BasicVolume exposes start_year; the search loop uses it
        # to skip volumes that started after the comic was published.
        self.start_year = start_year
        # Newline-separated alternative volume names.
        self.aliases = aliases
        # simyan's `publisher` is a `GenericEntry | None`.
        self.publisher = SimpleNamespace(name=publisher) if publisher else None
        self.issue_count = issue_count


class FakeImage:
    """A simyan issue image with a thumbnail and two sizes."""

    thumbnail = "http://example.com/thumbnail.jpg"
    small_url = None
    medium_url = "http://example.com/medium.jpg"
    screen_url = None
    super_url = None
    original_url = "http://example.com/original.jpg"


class FakeBasicIssue:
    """A simyan ``BasicIssue`` with only the fields the search reads."""

    def __init__(
        self,
        iid: int,
        number: str,
        volume_name: str,
        cover_year: int = 1952,
        name: str | None = None,
        summary: str | None = None,
    ) -> None:
        """Hold an issue's id, number, cover year, volume, title and summary."""
        from datetime import date

        self.id = iid
        self.number = number
        self.cover_date = date(cover_year, 1, 1)
        self.image = FakeImage()
        self.site_url = f"http://example.com/issue/{iid}"
        self.volume = FakeBasicVolume(vid=999, name=volume_name)
        # The issue's own title, and simyan's `summary` (CV's `deck`).
        self.name = name
        self.summary = summary
        # Variant covers; simyan's default for a row that lists none.
        self.associated_images: list = []


class FakeCV:
    """Mock simyan.Comicvine that records the calls it receives."""

    def __init__(
        self,
        volumes: list[FakeBasicVolume],
        issues_by_volume: dict[int, list[FakeBasicIssue]],
        filter_volumes: list[FakeBasicVolume] | None = None,
    ) -> None:
        """Hold the volumes and issues to answer with, and no calls yet."""
        self._volumes = volumes
        self._issues_by_volume = issues_by_volume
        # When set, `list_volumes` returns these instead of an empty list.
        # Exercises the union-with-fuzzy narrow-filter path. None ≡ empty.
        self._filter_volumes = filter_volumes
        self.search_volumes_calls: list[dict] = []
        self.list_issues_calls: list[dict] = []
        self.list_volumes_calls: list[dict] = []

    def search_volumes(self, query, max_results=500):
        self.search_volumes_calls.append({"query": query, "max_results": max_results})
        return list(self._volumes)

    def list_volumes(self, params=None, max_results=500):
        self.list_volumes_calls.append(params or {})
        return list(self._filter_volumes or [])

    def list_issues(self, params=None, max_results=500):
        self.list_issues_calls.append(params or {})
        # Trivial: parse `volume:VOL_ID` out of the filter and return that
        # volume's issues. The issue_number filter is not enforced — that's
        # CV's job, not ours to mock perfectly.
        filter_str = (params or {}).get("filter", "")
        for clause in filter_str.split(","):
            if clause.startswith("volume:"):
                vid = int(clause.split(":", 1)[1])
                return list(self._issues_by_volume.get(vid, []))
        return []


def make_cv_source(
    monkeypatch: pytest.MonkeyPatch, fake_cv: FakeCV
) -> ComicVineOnlineSource:
    creds = OnlineSourceCredentials(key="test-key")
    settings = OnlineSettings()
    src = ComicVineOnlineSource(creds, settings)
    monkeypatch.setattr(src, "_get_session", lambda: fake_cv)
    return src
