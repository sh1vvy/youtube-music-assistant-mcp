"""Google accounts and channels available to a signed-in browser session.

One browser session can hold several Google accounts, and each account can own
several brand channels. Every one of them has a separate YouTube Music library.
A request is addressed with two values: the account's position in the session
(the ``x-goog-authuser`` header) and, for a brand channel, its page ID.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import parse_qs, urlparse

from youtube_music_assistant.config import Selection
from youtube_music_assistant.errors import AuthExpiredError, MusicAssistantError

SWITCHER_URL = "https://music.youtube.com/getAccountSwitcherEndpoint"


@dataclass(frozen=True, slots=True)
class Channel:
    name: str
    handle: str | None
    authuser: str
    page_id: str | None
    gaia_id: str | None
    has_channel: bool
    disabled: bool

    @property
    def is_brand(self) -> bool:
        return self.page_id is not None

    def selection(self) -> Selection:
        return Selection(self.authuser, self.page_id, self.gaia_id, self.name, self.handle)

    def matches(self, selection: Selection) -> bool:
        return self.authuser == selection.authuser and self.page_id == selection.page_id

    def label(self) -> str:
        kind = "brand channel" if self.is_brand else "personal"
        handle = f" {self.handle}" if self.handle else ""
        notes = "" if self.has_channel else ", no channel yet"
        notes += ", unavailable" if self.disabled else ""
        return f"{self.name}{handle} ({kind}, Google account {int(self.authuser) + 1}{notes})"

    def public(self, index: int, active: Selection) -> dict[str, Any]:
        data = asdict(self)
        # The gaia ID identifies a person and is of no use to an assistant.
        for key in ("gaia_id", "authuser", "page_id"):
            data.pop(key)
        return {
            "number": index,
            **data,
            "type": "brand" if self.is_brand else "personal",
            "google_account": int(self.authuser) + 1,
            "active": self.matches(active),
        }


def _text(value: Any) -> str | None:
    if not isinstance(value, dict):
        return None
    if value.get("simpleText"):
        return str(value["simpleText"])
    return "".join(str(run.get("text", "")) for run in value.get("runs") or []) or None


def _account_items(node: Any) -> list[dict[str, Any]]:
    """Find every accountItem, wherever YouTube currently nests them."""
    if isinstance(node, dict):
        if isinstance(node.get("accountItem"), dict):
            return [node["accountItem"]]
        return [item for child in node.values() for item in _account_items(child)]
    if isinstance(node, list):
        return [item for child in node for item in _account_items(child)]
    return []


def parse_channels(response: Any, default_authuser: str = "0") -> list[Channel]:
    channels: dict[tuple[str, str | None], Channel] = {}
    for item in _account_items(response):
        endpoint = (item.get("serviceEndpoint") or {}).get("selectActiveIdentityEndpoint")
        if not endpoint:  # "Add account" and similar rows
            continue
        tokens: dict[str, Any] = {}
        for token in endpoint.get("supportedTokens") or []:
            tokens.update(token)
        signin_url = (tokens.get("accountSigninToken") or {}).get("signinUrl") or ""
        authuser = parse_qs(urlparse(signin_url).query).get("authuser", [default_authuser])[0]
        if not authuser.isdigit():
            authuser = default_authuser
        channel = Channel(
            name=_text(item.get("accountName")) or "Unnamed account",
            handle=_text(item.get("channelHandle")),
            authuser=authuser,
            page_id=(tokens.get("pageIdToken") or {}).get("pageId") or None,
            gaia_id=(tokens.get("accountStateToken") or {}).get("obfuscatedGaiaId") or None,
            has_channel=bool(item.get("hasChannel")),
            disabled=bool(item.get("isDisabled")),
        )
        channels.setdefault((channel.authuser, channel.page_id), channel)
    return list(channels.values())


def fetch_channels(api: Any, authuser: str = "0") -> list[Channel]:
    """List every channel in the session behind an authenticated ``YTMusic``."""
    # This endpoint covers all signed-in Google accounts.
    response = api._session.get(SWITCHER_URL, headers=dict(api.headers), cookies=api.cookies)
    if response.status_code in (401, 403):
        raise AuthExpiredError("YouTube Music rejected the saved login.")
    try:
        channels = parse_channels(json.loads(response.text[response.text.index("{") :]), authuser)
    except ValueError:
        channels = []
    if not channels:
        # Fallback: the API the web player uses, limited to the current Google account.
        channels = parse_channels(api._send_request("account/accounts_list", {}), authuser)
    if not channels:
        raise AuthExpiredError("YouTube Music did not return any account for this login.")
    return channels


def find_channel(channels: list[Channel], wanted: str) -> Channel:
    """Match a list number, @handle, page ID or name. Never guess between two matches."""
    wanted = wanted.strip()
    matches: list[Channel] = []
    if wanted.isdigit() and 1 <= int(wanted) <= len(channels):
        matches = [channels[int(wanted) - 1]]
    if not matches:
        matches = [c for c in channels if c.page_id == wanted]
    if not matches:
        handle, name = "@" + wanted.lstrip("@").casefold(), wanted.casefold()
        matches = [
            c
            for c in channels
            if (c.handle or "").casefold() == handle or c.name.casefold() == name
        ]
    options = "; ".join(f"{i}. {c.label()}" for i, c in enumerate(channels, 1))
    if not matches:
        raise MusicAssistantError(f"No channel matches '{wanted}'. Available: {options}")
    if len(matches) > 1:
        raise MusicAssistantError(
            f"Several channels are called '{wanted}'. Use the number instead: {options}"
        )
    if matches[0].disabled:
        raise MusicAssistantError(f"{matches[0].name} is not available for YouTube Music.")
    return matches[0]


def find_previous(channels: list[Channel], previous: Selection) -> Channel | None:
    """Find an earlier selection again, even if the Google accounts were reordered."""
    usable = [c for c in channels if not c.disabled]
    if previous.page_id:
        return next((c for c in usable if c.page_id == previous.page_id), None)
    if previous.gaia_id:
        return next((c for c in usable if c.gaia_id == previous.gaia_id), None)
    return None
