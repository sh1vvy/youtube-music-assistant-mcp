"""Turn links and the various YouTube Music ID spellings into plain IDs."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

from youtube_music_assistant.errors import MusicAssistantError

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
GENERIC_ID = re.compile(r"[A-Za-z0-9_-]+")
HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}


def parse_link(value: str) -> dict[str, str]:
    """Extract every ID a YouTube or YouTube Music link contains."""
    url = urlparse(value.strip())
    if url.scheme not in {"http", "https"} or (url.hostname or "") not in HOSTS:
        raise MusicAssistantError("Not a YouTube or YouTube Music link.")
    query = parse_qs(url.query)
    parts = [part for part in url.path.split("/") if part]
    found: dict[str, str] = {}
    if "v" in query:
        found["video_id"] = query["v"][0]
    if "list" in query:
        found["playlist_id"] = query["list"][0]
    if url.hostname == "youtu.be" and parts:
        found["video_id"] = parts[0]
    elif len(parts) >= 2:
        kind, identifier = parts[0], parts[1]
        if kind in {"shorts", "live", "embed"}:
            found["video_id"] = identifier
        elif kind == "channel":
            found["channel_id"] = identifier
        elif kind == "browse":
            if identifier.startswith("VL"):
                found["playlist_id"] = identifier[2:]
            elif identifier.startswith("UC"):
                found["channel_id"] = identifier
            else:
                found["browse_id"] = identifier
    if not found:
        raise MusicAssistantError("That link does not point to a song, playlist, album or artist.")
    return found


def _is_link(value: str) -> bool:
    return value.startswith(("http://", "https://"))


def _extract(value: str, key: str, what: str) -> str:
    value = value.strip()
    if _is_link(value):
        found = parse_link(value)
        if key not in found:
            raise MusicAssistantError(f"That link does not contain {what}.")
        value = found[key]
    if not GENERIC_ID.fullmatch(value):
        raise MusicAssistantError(f"'{value[:60]}' is not {what}. Search first to get an ID.")
    return value


def video_id(value: str) -> str:
    value = _extract(value, "video_id", "a song or video ID")
    if not VIDEO_ID.fullmatch(value):
        raise MusicAssistantError(
            f"'{value[:60]}' is not a song or video ID. Search first to get one."
        )
    return value


def playlist_id(value: str) -> str:
    value = _extract(value, "playlist_id", "a playlist ID")
    return value[2:] if value.startswith("VL") else value


def channel_id(value: str) -> str:
    return _extract(value, "channel_id", "an artist or channel ID")


def album_id(value: str) -> str:
    """An album browse ID (MPREb_...) or its audio playlist ID (OLAK5uy_...)."""
    value = value.strip()
    if _is_link(value):
        found = parse_link(value)
        value = found.get("browse_id") or found.get("playlist_id") or ""
    if not value.startswith(("MPREb", "OLAK5uy")):
        raise MusicAssistantError(
            "That is not an album ID or album link. Search with filter='albums'."
        )
    return value
