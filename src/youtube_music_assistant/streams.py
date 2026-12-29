"""Resolve a track to an audio stream with yt-dlp. Stream links stay in this process."""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from http.cookiejar import Cookie
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import requests

from youtube_music_assistant.config import Settings
from youtube_music_assistant.errors import PlayerError
from youtube_music_assistant.session import SavedLogin

EXTRA_PATHS = ("/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local/bin"))
RESOLVE_TIMEOUT = 60


def which(name: str) -> str | None:
    """Like shutil.which, but also finds tools when a desktop app gives us a bare PATH."""
    return shutil.which(name) or next(
        (hit for path in EXTRA_PATHS if (hit := shutil.which(name, path=path))), None
    )


def javascript_runtimes() -> dict[str, dict[str, str]]:
    return {name: {"path": path} for name in ("deno", "node", "bun") if (path := which(name))}


class _Logger:
    def debug(self, message: str) -> None: ...
    def info(self, message: str) -> None: ...
    def warning(self, message: str) -> None: ...
    def error(self, message: str) -> None: ...


class StreamResolver:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._cache: dict[str, tuple[str, float]] = {}
        self._running: dict[str, Future[str]] = {}
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="resolve")

    def forget(self, video_id: str) -> None:
        self._cache.pop(video_id, None)

    def prefetch(self, video_id: str) -> None:
        self._submit(video_id)

    def _submit(self, video_id: str) -> Future[str]:
        """Share the work when a track is wanted while it is still being prefetched."""
        with self._lock:
            running = self._running.get(video_id)
            if running is None or running.done():
                running = self._running[video_id] = self._pool.submit(self._resolve, video_id)
                self._running = {k: v for k, v in self._running.items() if not v.done()} | {
                    video_id: running
                }
            return running

    def resolve(self, video_id: str) -> str:
        try:
            return self._submit(video_id).result(timeout=RESOLVE_TIMEOUT)
        except FutureTimeout:
            raise PlayerError(f"YouTube took too long to return audio for {video_id}.") from None

    def _resolve(self, video_id: str) -> str:
        cached = self._cache.get(video_id)
        if cached and cached[1] > time.time() + 300:
            return cached[0]
        error: Exception | None = None
        for use_login, clients in self._strategies():
            try:
                url = self._extract(video_id, use_login=use_login, clients=clients)
                self._check(url)
            except Exception as exc:
                error = error or exc  # the first reason is the most telling one
                if _is_final(exc):
                    break
                continue
            expires = parse_qs(urlparse(url).query).get("expire", ["0"])[0]
            expiry = float(expires) if expires.isdigit() and expires != "0" else time.time() + 3600
            self._cache[video_id] = (url, expiry)
            return url
        raise PlayerError(f"Could not get audio for {video_id}: {_reason(error)}") from error

    def _strategies(self) -> list[tuple[bool, list[str] | None]]:
        """Ways to ask for a stream, best first: (send the login, yt-dlp player clients).

        With a login YouTube offers all qualities. Without one it refuses many of the links it
        hands out, and only some clients get a working one, at a lower quality.
        """
        anonymous = [(False, None), (False, ["web_music", "tv_simply"])]
        login_allowed = os.environ.get("YTM_ASSISTANT_PLAYBACK_LOGIN", "").lower() not in {
            "0", "false", "no", "off",
        }  # fmt: skip
        if login_allowed and self.settings.auth_file.is_file():
            return [(True, None), *reversed(anonymous)]
        return anonymous

    @staticmethod
    def _check(url: str) -> None:
        """Links can be dead on arrival. Find out here, where another one can be tried."""
        headers = {"Range": "bytes=0-1"}
        with requests.get(url, headers=headers, stream=True, timeout=10) as response:
            if response.status_code >= 400:
                raise PlayerError(f"stream refused with HTTP {response.status_code}")

    def _extract(self, video_id: str, *, use_login: bool, clients: list[str] | None) -> str:
        import yt_dlp

        options: dict[str, Any] = {
            "format": "bestaudio/best",
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "logger": _Logger(),
            "socket_timeout": 15,
            "noplaylist": True,
            "skip_download": True,
        }
        if runtimes := javascript_runtimes():
            options["js_runtimes"] = runtimes
        if clients:
            options["extractor_args"] = {"youtube": {"player_client": clients}}
        with yt_dlp.YoutubeDL(options) as ydl:
            if use_login:
                sent = self._load_cookies(ydl.cookiejar)
            info = ydl.extract_info(f"https://music.youtube.com/watch?v={video_id}", download=False)
            if use_login:
                received = {c.name: c.value for c in ydl.cookiejar if "youtube.com" in c.domain}
                SavedLogin(self.settings).merge(sent, received)
        url = (info or {}).get("url")
        if not isinstance(url, str) or not url.startswith("http"):
            raise PlayerError("no audio stream was offered")
        return url

    def _load_cookies(self, jar: Any) -> str:
        """Hand the login over in memory; it is never written to a second file."""
        headers = json.loads(self.settings.auth_file.read_text(encoding="utf-8"))
        cookie = str(headers.get("cookie", ""))
        for part in cookie.split(";"):
            name, separator, value = part.strip().partition("=")
            if separator:
                jar.set_cookie(
                    Cookie(
                        0, name, value, None, False, ".youtube.com", True, True,
                        "/", True, True, int(time.time()) + 86400, False, None, None, {},
                    )
                )  # fmt: skip
        return cookie


def _is_final(error: Exception) -> bool:
    text = str(error).lower()
    return "video unavailable" in text or "has been removed" in text or "private video" in text


def _reason(error: Exception | None) -> str:
    text = str(error or "").lower()
    if "not available" in text or "unavailable" in text:
        return "it is unavailable in your region or was removed."
    if "refused" in text:
        return "YouTube refused the stream. Logging in or updating this server usually helps."
    if "sign in" in text or "not a bot" in text or "confirm your age" in text:
        return "YouTube wants a signed-in session. Log in again, or try later."
    if "premium" in text or "members" in text:
        return "it needs a YouTube Music Premium membership."
    if "network" in text or "resolve host" in text or "timed out" in text:
        return "the network request failed."
    return "yt-dlp found no playable stream. Updating this server usually fixes that."
