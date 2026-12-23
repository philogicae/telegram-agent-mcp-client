"""Tests for the native BetaSeries tools in ``config/tools/media/betaseries.py``."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest
import requests

MODULE_PATH = (
    Path(__file__).resolve().parents[2] / "config" / "tools" / "media" / "betaseries.py"
)


@pytest.fixture
def bs(monkeypatch: pytest.MonkeyPatch) -> Any:
    spec = importlib.util.spec_from_file_location("test_betaseries_tool", MODULE_PATH)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "BETASERIES_API_KEY", "key")
    monkeypatch.setattr(module, "BETASERIES_API_TOKEN", "token")
    monkeypatch.setattr(module, "BETASERIES_USERNAME", "viewer")
    return module


class FakeResponse:
    def __init__(self, payload: dict[str, Any], status_code: int = 200) -> None:
        self.payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Client Error", response=self)

    def json(self) -> dict[str, Any]:
        return self.payload


def _get(
    bs: Any, monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any] | Exception
) -> list[Any]:
    calls: list[Any] = []

    def fake_get(url: str, **kwargs: Any) -> FakeResponse:
        calls.append((url, kwargs))
        if isinstance(payload, Exception):
            raise payload
        return FakeResponse(payload)

    monkeypatch.setattr(bs.requests, "get", fake_get)
    return calls


def _post(
    bs: Any, monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any] | Exception
) -> list[Any]:
    calls: list[Any] = []

    def fake_post(url: str, **kwargs: Any) -> FakeResponse:
        calls.append((url, kwargs))
        if isinstance(payload, Exception):
            raise payload
        return FakeResponse(payload)

    monkeypatch.setattr(bs.requests, "post", fake_post)
    return calls


class TestAuthGuards:
    @pytest.mark.parametrize(
        ("key", "token", "error"),
        [
            ("", "token", "BETASERIES_API_KEY_TOKEN not set"),
            ("key", "", "BETASERIES_API_KEY_TOKEN has no auth token"),
        ],
    )
    def test_authenticated_tools_refuse_without_credentials(
        self, bs: Any, monkeypatch: pytest.MonkeyPatch, key: str, token: str, error: str
    ) -> None:
        monkeypatch.setattr(bs, "BETASERIES_API_KEY", key)
        monkeypatch.setattr(bs, "BETASERIES_API_TOKEN", token)
        assert bs.add_series.func(1) == {"error": error}
        assert bs.mark_episode_downloaded.func(1) == {"error": error}
        assert bs.mark_season_downloaded.func(1, 2) == {"error": error}

    def test_search_refuses_without_key(
        self, bs: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(bs, "BETASERIES_API_KEY", "")
        assert bs.search_series.func("Marshals") == {
            "error": "BETASERIES_API_KEY_TOKEN not set"
        }


class TestSearchAndAdd:
    def test_search_projects_and_truncates(
        self, bs: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = _get(
            bs,
            monkeypatch,
            {
                "shows": [
                    {
                        "id": 1,
                        "title": "Marshals",
                        "release_date": "2025-01-01",
                        "poster": "p",
                        "following": 42,
                    },
                    {"id": 2, "title": "Other"},
                ]
            },
        )
        result = bs.search_series.func("Marshals", max_items=1)
        assert result == {
            "found_series": [
                {
                    "id": 1,
                    "title": "Marshals",
                    "release_date": "2025-01-01",
                    "poster": "p",
                    "followers": 42,
                }
            ]
        }
        assert "/search/shows" in calls[0][0]
        assert "text=Marshals" in calls[0][0]

    def test_search_request_error(
        self, bs: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(*args: Any, **kwargs: Any) -> Any:
            raise requests.RequestException("down")

        monkeypatch.setattr(bs.requests, "get", boom)
        assert bs.search_series.func("x") == {"error": "Search failed: down"}

    def test_add_series_returns_projection(
        self, bs: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        show = {
            "id": 7,
            "title": "Marshals",
            "description": "d",
            "status": "Continuing",
            "seasons": 2,
            "episodes": 18,
            "genres": ["Drama"],
            "network": "CBS",
            "country": "US",
            "language": "en",
        }
        calls = _post(bs, monkeypatch, {"show": show})
        assert bs.add_series.func(7) == show
        assert "id=7" in calls[0][0]
        assert calls[0][1]["headers"]["X-BetaSeries-Token"] == "token"
        assert calls[0][1]["headers"]["X-BetaSeries-Version"] == "3.0"

    def test_add_series_request_error(
        self, bs: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _post(bs, monkeypatch, requests.RequestException("nope"))
        assert bs.add_series.func(7) == {"error": "Add failed: nope"}


class TestPlanning:
    def test_planning_groups_filters_and_limits(
        self, bs: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        responses = [
            {"users": [{"login": "other", "id": 1}, {"login": "Viewer", "id": 9}]},
            {
                "episodes": [
                    {
                        "id": 11,
                        "code": "S01E01",
                        "date": "2026-02-03",
                        "title": "Pilot",
                        "show": {
                            "id": 5,
                            "title": "Show",
                            "creation": "2025",
                            "status": "Continuing",
                        },
                        "user": {"downloaded": False},
                    },
                    {"id": 12, "code": "", "date": "2026-02-03"},
                    {
                        "id": 13,
                        "code": "S01E02",
                        "date": "2026-02-04",
                        "title": "Next",
                        "show": {"id": 5, "title": "Show"},
                        "user": {"downloaded": True},
                    },
                    {"id": 14, "code": "S01E03", "date": "2026-02-05", "title": "Cut"},
                ]
            },
        ]
        calls: list[str] = []

        def fake_get(url: str, **kwargs: Any) -> FakeResponse:
            calls.append(url)
            return FakeResponse(responses.pop(0))

        monkeypatch.setattr(bs.requests, "get", fake_get)
        result = bs.check_series_planning.func(
            username=None, undownloaded=False, month="2026-02", max_items=2
        )
        assert list(result) == ["2026-02-03 (Tuesday)", "2026-02-04 (Wednesday)"]
        assert result["2026-02-03 (Tuesday)"][0] == {
            "show": {
                "id": 5,
                "title": "Show",
                "creation": "2025",
                "status": "Continuing",
            },
            "id": 11,
            "code": "S01E01",
            "episode_title": "Pilot",
            "downloaded": False,
        }
        assert "query=viewer" in calls[0]
        assert "unseen" not in calls[1]
        assert "month=2026-02" in calls[1]

    def test_planning_default_flags_and_empty(
        self, bs: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        responses = [{"users": [{"login": "viewer", "id": 9}]}, {"episodes": []}]
        calls: list[str] = []

        def fake_get(url: str, **kwargs: Any) -> FakeResponse:
            calls.append(url)
            return FakeResponse(responses.pop(0))

        monkeypatch.setattr(bs.requests, "get", fake_get)
        assert bs.check_series_planning.func() == {"info": "No episodes found"}
        assert "unseen=true" in calls[1]
        assert "id=9" in calls[1]

    def test_planning_filters_downloaded(
        self, bs: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        responses = [
            {"users": [{"login": "viewer", "id": 9}]},
            {
                "episodes": [
                    {
                        "id": 11,
                        "code": "S01E01",
                        "date": "2026-02-03",
                        "user": {"downloaded": True},
                    },
                    {
                        "id": 12,
                        "code": "S01E02",
                        "date": "2026-02-04",
                        "user": {"downloaded": False},
                    },
                ]
            },
        ]

        def fake_get(url: str, **kwargs: Any) -> FakeResponse:
            return FakeResponse(responses.pop(0))

        monkeypatch.setattr(bs.requests, "get", fake_get)
        result = bs.check_series_planning.func()
        assert list(result) == ["2026-02-04 (Wednesday)"]
        assert result["2026-02-04 (Wednesday)"][0]["id"] == 12

    @pytest.mark.parametrize(
        ("user", "error"),
        [
            (None, "user not set"),
            ("ghost", "User 'ghost' not found on BetaSeries"),
        ],
    )
    def test_planning_user_errors(
        self, bs: Any, monkeypatch: pytest.MonkeyPatch, user: str | None, error: str
    ) -> None:
        if user is None:
            monkeypatch.setattr(bs, "BETASERIES_USERNAME", "")
        else:
            _get(bs, monkeypatch, {"users": [{"login": "someone", "id": 1}]})
        assert bs.check_series_planning.func(username=user) == {"error": error}

    def test_planning_request_error(
        self, bs: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(*args: Any, **kwargs: Any) -> Any:
            raise requests.RequestException("timeout")

        monkeypatch.setattr(bs.requests, "get", boom)
        assert bs.check_series_planning.func(username="viewer") == {
            "error": "Planning fetch failed: timeout"
        }


class TestMarking:
    def test_mark_episode_downloaded(
        self, bs: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = _post(
            bs,
            monkeypatch,
            {
                "episode": {
                    "id": 11,
                    "code": "S01E01",
                    "date": "2026-02-03",
                    "title": "Pilot",
                    "show": {
                        "id": 5,
                        "title": "Show",
                        "creation": "2025",
                        "status": "Continuing",
                    },
                    "user": {"downloaded": True},
                }
            },
        )
        assert bs.mark_episode_downloaded.func(11) == {
            "show": {
                "id": 5,
                "title": "Show",
                "creation": "2025",
                "status": "Continuing",
            },
            "id": 11,
            "code": "S01E01",
            "on_air": "2026-02-03",
            "downloaded": True,
        }
        assert "/episodes/downloaded" in calls[0][0]

    def test_mark_episode_not_found_and_error(
        self, bs: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _post(bs, monkeypatch, {"episode": {"id": 1}})
        assert bs.mark_episode_downloaded.func(1) == {"error": "Episode not found"}
        _post(bs, monkeypatch, requests.RequestException("down"))
        assert bs.mark_episode_downloaded.func(1) == {"error": "Mark failed: down"}

    def test_mark_episode_surfaces_api_error(
        self, bs: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_post(url: str, **kwargs: Any) -> FakeResponse:
            return FakeResponse(
                {"errors": [{"code": 2001, "text": "Invalid token."}]},
                status_code=400,
            )

        monkeypatch.setattr(bs.requests, "post", fake_post)
        assert bs.mark_episode_downloaded.func(11) == {
            "error": "Mark failed: HTTP 400: Invalid token. (code 2001)"
        }

    def test_mark_season_downloaded(
        self, bs: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _get(bs, monkeypatch, {"episodes": [{"id": 1}, {"id": 2}, {}]})
        posts = _post(bs, monkeypatch, {"episode": {}})
        assert bs.mark_season_downloaded.func(5, 2) == {
            "series_id": 5,
            "season": 2,
            "episodes": 2,
            "downloaded": True,
        }
        assert len(posts) == 2
        assert "/episodes/downloaded" in posts[0][0]
        assert "id=1" in posts[0][0]
        assert "id=2" in posts[1][0]

    def test_mark_season_not_found_and_error(
        self, bs: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _get(bs, monkeypatch, {"episodes": []})
        assert bs.mark_season_downloaded.func(5, 2) == {"error": "Season not found"}
        _get(bs, monkeypatch, requests.RequestException("down"))
        assert bs.mark_season_downloaded.func(5, 2) == {
            "error": "Mark season failed: down"
        }
        _get(bs, monkeypatch, {"episodes": [{"id": 1}]})
        _post(bs, monkeypatch, requests.RequestException("post down"))
        assert bs.mark_season_downloaded.func(5, 2) == {
            "error": "Mark season failed: post down"
        }
