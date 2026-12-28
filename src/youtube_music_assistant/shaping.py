"""Compact, predictable results: assistants pay for every character."""

from __future__ import annotations

import re
from typing import Any

NOISY_KEYS = {
    "feedbackTokens",
    "feedbackToken",
    "listenAgainFeedbackTokens",
    "pinnedToListenAgain",
    "menu",
    "trackingParams",
    "clickTrackingParams",
    "params",
    "continuation",
    "continuations",
    "descriptionRuns",
    "communityVoteStatus",
    "counterpart",
    "category",
    "streamingData",
    "playbackTracking",
}

SECRET_PATTERNS = [
    re.compile(r"(?i)\b(cookie|authorization)\s*[:=]\s*[^\n]+"),
    re.compile(r"(?i)\b((?:sap|ap|h|s)?s?id|__secure-[a-z0-9_-]+|login_info)\s*=\s*[^\s;]+"),
    re.compile(r"(?i)\b(bearer|sapisidhash)\s+\S+"),
]
MAX_DEPTH = 12


def redact_error(message: str) -> str:
    for pattern in SECRET_PATTERNS:
        message = pattern.sub(r"\1=[redacted]", message)
    return " ".join(message.split())[:300]


def music_url(item: dict[str, Any]) -> str | None:
    def text(key: str) -> str | None:
        value = item.get(key)
        return value if isinstance(value, str) and value else None

    if value := text("videoId"):
        return f"https://music.youtube.com/watch?v={value}"
    if value := text("playlistId"):
        return f"https://music.youtube.com/playlist?list={value.removeprefix('VL')}"
    if value := text("browseId"):
        if value.startswith("VL"):
            return f"https://music.youtube.com/playlist?list={value[2:]}"
        if value.startswith("UC"):
            return f"https://music.youtube.com/channel/{value}"
        return f"https://music.youtube.com/browse/{value}"
    if value := text("channelId"):
        return f"https://music.youtube.com/channel/{value}"
    return None


def prune(value: Any, *, depth: int = 0) -> Any:
    """Drop empty and internal fields, and add a link where one can be built."""
    if depth > MAX_DEPTH:
        return None
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, child in value.items():
            if key in NOISY_KEYS:
                continue
            if key in {"thumbnails", "thumbnail"}:
                images = child.get("thumbnails") if isinstance(child, dict) else child
                if isinstance(images, list) and images and isinstance(images[-1], dict):
                    result["thumbnail"] = images[-1].get("url")
                continue
            pruned = prune(child, depth=depth + 1)
            if pruned is not None and pruned != [] and pruned != {}:
                result[key] = pruned
        url = music_url(value)
        if url and "url" not in result:
            result["url"] = url
        return result
    if isinstance(value, (list, tuple)):
        return [prune(item, depth=depth + 1) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if hasattr(value, "__dict__"):  # e.g. timed lyrics lines
        return prune(vars(value), depth=depth + 1)
    return str(value)


def page(items: Any, *, limit: int, offset: int = 0) -> dict[str, Any]:
    """One page of a list. Callers fetch one item more than they need for has_more."""
    items = items if isinstance(items, list) else []
    selected = prune(items[offset : offset + limit])
    result = {"items": selected, "count": len(selected), "offset": offset}
    result["has_more"] = len(items) > offset + limit
    return result


def cap_sections(value: Any, limit: int) -> Any:
    """Limit every list of rich items and their blurbs, for pages made of many shelves."""
    if isinstance(value, dict):
        result = {key: cap_sections(child, limit) for key, child in value.items()}
        blurb = result.get("description")
        if isinstance(blurb, str) and len(blurb) > 300:
            result["description"] = blurb[:300].rstrip() + "..."
        return result
    if isinstance(value, list):
        if value and isinstance(value[0], dict):
            value = value[:limit]
        return [cap_sections(child, limit) for child in value]
    return value
