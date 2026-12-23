"""BetaSeries tools: search/add series, check planning, mark episodes/seasons."""

from collections import defaultdict
from datetime import datetime
from os import getenv
from typing import Annotated, Any
from urllib.parse import urlencode

import requests
from dotenv import load_dotenv
from langchain.tools import tool
from pydantic import Field

load_dotenv()

# Extract in-browser from request headers x-betaseries-key/x-betaseries-token
BETASERIES_API_KEY_TOKEN = getenv("BETASERIES_API_KEY_TOKEN", "")
BETASERIES_API_KEY, BETASERIES_API_TOKEN = (
    BETASERIES_API_KEY_TOKEN.split(":", 1)
    if ":" in BETASERIES_API_KEY_TOKEN
    else ("", "")
)
BETASERIES_USERNAME = getenv("BETASERIES_USERNAME", "")
BASE_URL = getenv("BETASERIES_BASE_URL", "https://api.betaseries.com").rstrip("/")


def _date_to_weekday(date: str) -> str:
    """Convert a YYYY-MM-DD date to its weekday name."""
    return datetime.strptime(date, "%Y-%m-%d").astimezone().strftime("%A")


def _headers(auth: bool = False) -> dict[str, str]:
    """Build request headers, optionally including the auth token."""
    headers = {
        "X-BetaSeries-Key": BETASERIES_API_KEY,
        "X-BetaSeries-Version": "3.0",
    }
    if auth:
        headers["X-BetaSeries-Token"] = BETASERIES_API_TOKEN
    return headers


def _error_detail(response: requests.Response) -> str:
    """Extract the human-readable error list from a BetaSeries response."""
    try:
        errors = response.json().get("errors") or []
    except ValueError, AttributeError:
        return ""
    messages: list[str] = []
    for error in errors:
        if not isinstance(error, dict):
            continue
        text = error.get("text") or "Unknown error"
        code = error.get("code")
        messages.append(f"{text} (code {code})" if code is not None else str(text))
    return "; ".join(messages)


def _raise_for_status(response: requests.Response) -> None:
    """Raise with the API error details instead of a bare HTTP 400."""
    try:
        response.raise_for_status()
    except requests.HTTPError as exc:
        detail = _error_detail(response)
        if not detail:
            raise
        raise requests.HTTPError(
            f"HTTP {response.status_code}: {detail}", response=response
        ) from exc


def _get(endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
    """Perform a GET request to the BetaSeries API."""
    url = f"{BASE_URL}{endpoint}?{urlencode(params)}"
    response = requests.get(url, headers=_headers(), timeout=10)
    _raise_for_status(response)
    return response.json()


def _post(endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
    """Perform an authenticated POST request to the BetaSeries API."""
    url = f"{BASE_URL}{endpoint}?{urlencode(params)}"
    response = requests.post(url, headers=_headers(auth=True), timeout=10)
    _raise_for_status(response)
    return response.json()


def _require_key() -> dict[str, str] | None:
    """Return an error payload when the API key is missing."""
    if not BETASERIES_API_KEY:
        return {"error": "BETASERIES_API_KEY_TOKEN not set"}
    return None


def _require_auth() -> dict[str, str] | None:
    """Return an error payload when the key or auth token is missing."""
    if err := _require_key():
        return err
    if not BETASERIES_API_TOKEN:
        return {"error": "BETASERIES_API_KEY_TOKEN has no auth token"}
    return None


def _find_user_id(username: str) -> int | None:
    """Resolve a BetaSeries username to its user ID."""
    data = _get("/search/all", {"query": username})
    for user in data.get("users", []):
        if user.get("login", "").lower() == username.lower():
            return user["id"]
    return None


def _show_summary(show: dict[str, Any]) -> dict[str, Any]:
    """Project the fields of a BetaSeries show used by planning responses."""
    return {
        "id": show.get("id"),
        "title": show.get("title"),
        "creation": show.get("creation"),
        "status": show.get("status"),
    }


@tool
def search_series(
    query: Annotated[
        str,
        Field(description="Search terms"),
    ],
    max_items: Annotated[
        int,
        Field(description="Optional: max results (default 20, max 100)", default=20),
    ] = 20,
) -> dict[str, Any]:
    """Search series on BetaSeries by name. No login required."""
    if err := _require_key():
        return err
    try:
        data = _get("/search/shows", {"text": query, "limit": max_items})
    except requests.RequestException as e:
        return {"error": f"Search failed: {e}"}
    return {
        "found_series": [
            {
                "id": show.get("id"),
                "title": show.get("title"),
                "release_date": show.get("release_date"),
                "poster": show.get("poster"),
                "followers": show.get("following"),
            }
            for show in data.get("shows", [])[:max_items]
        ]
    }


@tool
def add_series(
    series_id: Annotated[
        int,
        Field(description="BetaSeries series ID to add"),
    ],
) -> dict[str, Any]:
    """Add a series to the authenticated user's planning. Requires BetaSeries login."""
    if err := _require_auth():
        return err
    try:
        data = _post("/shows/show", {"id": series_id})
    except requests.RequestException as e:
        return {"error": f"Add failed: {e}"}
    show = data.get("show", {})
    return {
        "id": show.get("id"),
        "title": show.get("title"),
        "description": show.get("description"),
        "status": show.get("status"),
        "seasons": show.get("seasons"),
        "episodes": show.get("episodes"),
        "genres": show.get("genres"),
        "network": show.get("network"),
        "country": show.get("country"),
        "language": show.get("language"),
    }


@tool
def check_series_planning(
    username: Annotated[
        str | None,
        Field(
            description="Optional username to check planning for (default: configured user)",
            default=None,
        ),
    ] = None,
    undownloaded: Annotated[
        bool,
        Field(
            description="Only return undownloaded episodes",
            default=True,
        ),
    ] = True,
    month: Annotated[
        str | None,
        Field(
            description="Optional month to check in YYYY-MM format (e.g. '2026-02')",
            default=None,
        ),
    ] = None,
    max_items: Annotated[
        int,
        Field(
            description="Optional maximum number of items to return",
            default=20,
        ),
    ] = 20,
) -> dict[str, Any]:
    """Check the BetaSeries episode release planning for a user. No login required.

    Returns a dict mapping each date ``YYYY-MM-DD (Weekday)`` to a list of
    episodes with their show, id, code, episode_title and downloaded status.
    """
    if err := _require_key():
        return err
    user = username or BETASERIES_USERNAME
    if not user:
        return {"error": "user not set"}
    try:
        user_id = _find_user_id(user)
        if user_id is None:
            return {"error": f"User '{user}' not found on BetaSeries"}
        params: dict[str, Any] = {"id": user_id}
        if undownloaded:
            params["unseen"] = "true"
        if month:
            params["month"] = month
        data = _get("/planning/member", params)
    except requests.RequestException as e:
        return {"error": f"Planning fetch failed: {e}"}

    episodes = data.get("episodes", [])
    if not episodes:
        return {"info": "No episodes found"}

    planning: dict[str, list[dict[str, Any]]] = defaultdict(list)
    count = 0
    for episode in episodes:
        date = episode.get("date")
        code = episode.get("code")
        if not date or not code:
            continue
        user_info = episode.get("user") or {}
        downloaded = user_info.get("downloaded", False)
        if undownloaded and downloaded:
            continue
        if count >= max_items:
            break
        planning[f"{date} ({_date_to_weekday(date)})"].append(
            {
                "show": _show_summary(episode.get("show", {})),
                "id": episode.get("id"),
                "code": code,
                "episode_title": episode.get("title"),
                "downloaded": downloaded,
            }
        )
        count += 1
    return dict(planning)


@tool
def mark_episode_downloaded(
    episode_id: Annotated[
        int,
        Field(description="BetaSeries episode ID"),
    ],
) -> dict[str, Any]:
    """Mark an episode as downloaded. Requires BetaSeries login.

    Call it automatically after downloading an episode.
    """
    if err := _require_auth():
        return err
    try:
        data = _post("/episodes/downloaded", {"id": episode_id})
    except requests.RequestException as e:
        return {"error": f"Mark failed: {e}"}
    episode = data.get("episode", {})
    code = episode.get("code")
    date = episode.get("date")
    if not code or not date:
        return {"error": "Episode not found"}
    return {
        "show": _show_summary(episode.get("show", {})),
        "id": episode.get("id"),
        "code": code,
        "on_air": date,
        "downloaded": episode.get("user", {}).get("downloaded", False),
    }


@tool
def mark_season_downloaded(
    series_id: Annotated[
        int,
        Field(description="BetaSeries series ID"),
    ],
    season: Annotated[
        int,
        Field(description="Season number to mark as downloaded"),
    ],
) -> dict[str, Any]:
    """Mark all episodes of a season as downloaded. Requires BetaSeries login.

    Call it automatically after downloading a complete season pack.
    """
    if err := _require_auth():
        return err
    try:
        data = _get("/shows/episodes", {"id": series_id, "season": season})
        episodes = data.get("episodes", [])
        episode_ids = [
            episode["id"] for episode in episodes if episode.get("id") is not None
        ]
        if not episode_ids:
            return {"error": "Season not found"}
        for episode_id in episode_ids:
            _post("/episodes/downloaded", {"id": episode_id})
    except requests.RequestException as e:
        return {"error": f"Mark season failed: {e}"}
    return {
        "series_id": series_id,
        "season": season,
        "episodes": len(episode_ids),
        "downloaded": True,
    }
