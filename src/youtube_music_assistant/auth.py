"""Local login. Deliberately not reachable through MCP tools.

The saved cookies are as powerful as a password. They are read from a browser
on this computer (or from headers the user supplies), stored with owner-only
permissions, and sent to Google only.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import re
import shlex
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from ytmusicapi.helpers import initialize_headers

from youtube_music_assistant.config import Settings
from youtube_music_assistant.errors import MusicAssistantError

ORIGIN = "https://music.youtube.com"
REQUIRED_COOKIE = "__Secure-3PAPISID"
SESSION_COOKIES = ("SID", "__Secure-1PSID", "__Secure-3PSID")
KEPT_HEADERS = {"cookie", "user-agent", "x-goog-authuser", "accept-language"}
BROWSERS = ("chrome", "firefox", "safari", "edge", "brave", "chromium", "opera", "vivaldi")


class _SilentLogger:
    """yt-dlp's cookie reader logs file paths; keep the terminal clean."""

    def debug(self, message: str) -> None: ...
    def info(self, message: str) -> None: ...
    def warning(self, message: str, only_once: bool = False) -> None: ...
    def error(self, message: str) -> None: ...


def _build(cookie: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    names = {part.partition("=")[0].strip() for part in cookie.split(";")}
    if REQUIRED_COOKIE not in names or not names.intersection(SESSION_COOKIES):
        raise MusicAssistantError(
            "These cookies do not belong to a signed-in YouTube Music session. Open "
            "https://music.youtube.com in that browser, sign in, and try again."
        )
    headers = {str(k).lower(): str(v) for k, v in initialize_headers().items()}
    headers.update(extra or {})
    headers.update({"cookie": cookie, "origin": ORIGIN, "x-origin": ORIGIN})
    if not headers.get("x-goog-authuser", "").isdigit():
        headers["x-goog-authuser"] = "0"
    return headers


def headers_from_browser(browser: str, profile: str | None = None) -> dict[str, str]:
    browser = browser.lower()
    if browser not in BROWSERS:
        raise MusicAssistantError(
            f"Unknown browser '{browser}'. Choose from: {', '.join(BROWSERS)}."
        )
    # yt-dlp reports blocked data as missing, so look first.
    folder = _browser_folders().get(browser)
    if folder is None:
        raise MusicAssistantError(f"{browser.capitalize()} is not available on this system.")
    if _is_blocked(folder):
        raise MusicAssistantError(_blocked_message(browser))
    from yt_dlp.cookies import extract_cookies_from_browser

    try:
        jar = extract_cookies_from_browser(browser, profile, logger=_SilentLogger())
    except FileNotFoundError as exc:
        where = f" profile '{profile}'" if profile else ""
        raise MusicAssistantError(
            f"No {browser}{where} cookies were found on this computer."
        ) from exc
    except PermissionError as exc:
        raise MusicAssistantError(_blocked_message(browser)) from exc
    except Exception as exc:
        raise MusicAssistantError(
            f"Could not read {browser} cookies ({type(exc).__name__}). "
            "Try Firefox, or log in with copied request headers."
        ) from exc
    return headers_from_jar(jar, browser)


def headers_from_jar(jar: Any, browser: str) -> dict[str, str]:
    now = time.time()
    cookies: dict[str, str] = {}
    for cookie in jar:
        domain = (cookie.domain or "").lstrip(".")
        if domain not in {"youtube.com", "music.youtube.com"} or not cookie.value:
            continue
        if cookie.expires and cookie.expires < now:
            continue
        cookies[cookie.name] = cookie.value
    if not cookies and sys.platform == "win32" and browser not in {"firefox"}:
        raise MusicAssistantError(
            f"{browser} on Windows encrypts its cookies so other programs cannot read them. "
            "Sign in with Firefox and use --browser firefox, or use copied request headers."
        )
    return _build("; ".join(f"{name}={value}" for name, value in cookies.items()))


def headers_from_text(text: str) -> dict[str, str]:
    """Accept raw request headers, a "Copy as cURL" command or a saved browser.json."""
    text = text.strip()
    if not text:
        raise MusicAssistantError("No request headers were provided.")
    pairs: dict[str, str] = {}
    if text.startswith("{"):
        try:
            pairs = {str(k).lower(): str(v) for k, v in json.loads(text).items()}
        except ValueError as exc:
            raise MusicAssistantError("That JSON could not be read.") from exc
    elif text.startswith("curl"):
        pairs = _parse_curl(text)
    else:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        index = 0
        while index < len(lines):
            line = lines[index]
            name, separator, value = line.partition(":")
            bare = line.rstrip(":").lower()
            if separator and value.strip():
                pairs[name.strip().lower()] = value.strip()
            elif bare in KEPT_HEADERS and index + 1 < len(lines):
                # Some Chrome versions copy the name and the value on separate lines.
                index += 1
                pairs[bare] = lines[index]
            index += 1
    if "cookie" not in pairs:
        raise MusicAssistantError(
            "No Cookie header found. In the browser's Network tab, pick a POST request to "
            "music.youtube.com (such as 'browse') and copy its request headers."
        )
    extra = {k: v for k, v in pairs.items() if k in KEPT_HEADERS and k != "cookie"}
    return _build(re.sub(r"[\r\n]+", " ", pairs["cookie"]), extra)


def _parse_curl(text: str) -> dict[str, str]:
    try:
        # $'...' is bash quoting that Chrome uses for special characters.
        words = shlex.split(text.replace("\\\n", " ").replace("^\n", " ").replace(" $'", " '"))
    except ValueError as exc:
        raise MusicAssistantError(
            "That cURL command could not be read. Copy it as bash/POSIX."
        ) from exc
    pairs: dict[str, str] = {}
    for option, value in itertools.pairwise(words):
        if option in {"-H", "--header"}:
            name, _, content = value.partition(":")
            pairs[name.strip().lower()] = content.strip()
        elif option in {"-b", "--cookie"}:
            pairs["cookie"] = value
    return pairs


def _browser_folders() -> dict[str, Path]:
    """Where each browser keeps its profiles, most common browser first."""
    home = Path.home()
    if sys.platform == "darwin":
        base = home / "Library/Application Support"
        paths = {
            "chrome": base / "Google/Chrome",
            "firefox": base / "Firefox/Profiles",
            "safari": home / "Library/Containers/com.apple.Safari/Data/Library/Cookies",
            "edge": base / "Microsoft Edge",
            "brave": base / "BraveSoftware/Brave-Browser",
            "chromium": base / "Chromium",
            "opera": base / "com.operasoftware.Opera",
            "vivaldi": base / "Vivaldi",
        }
    elif sys.platform == "win32":
        local, roaming = home / "AppData/Local", home / "AppData/Roaming"
        paths = {
            "firefox": roaming / "Mozilla/Firefox/Profiles",
            "chrome": local / "Google/Chrome/User Data",
            "edge": local / "Microsoft/Edge/User Data",
            "brave": local / "BraveSoftware/Brave-Browser/User Data",
            "chromium": local / "Chromium/User Data",
            "opera": roaming / "Opera Software/Opera Stable",
            "vivaldi": local / "Vivaldi/User Data",
        }
    else:
        config = home / ".config"
        paths = {
            "firefox": home / ".mozilla/firefox",
            "chrome": config / "google-chrome",
            "chromium": config / "chromium",
            "brave": config / "BraveSoftware/Brave-Browser",
            "edge": config / "microsoft-edge",
            "opera": config / "opera",
            "vivaldi": config / "vivaldi",
        }
    return paths


def _is_blocked(folder: Path) -> bool:
    """True if the folder exists but the system does not let this program look inside."""
    try:
        next(folder.iterdir(), None)
    except PermissionError:
        return True
    except OSError:
        pass
    return False


def _blocked_message(browser: str) -> str:
    message = f"This terminal is not allowed to read {browser.capitalize()}'s data."
    if sys.platform == "darwin":
        message += (
            " macOS protects it. Run the login in the Terminal app and choose Allow if macOS "
            "asks. If it is still blocked, turn on Full Disk Access for Terminal in System "
            "Settings > Privacy & Security, reopen Terminal, log in, and turn it off again."
        )
    return message + " To log in without this permission, use copied headers: see login --help."


def installed_browsers() -> list[str]:
    """Browsers that have cookies, or whose data is blocked so that we cannot tell."""
    patterns = ("Cookies", "*/Cookies", "*/Network/Cookies", "*/cookies.sqlite", "*.binarycookies")
    return [
        name
        for name, folder in _browser_folders().items()
        if _is_blocked(folder) or any(any(folder.glob(pattern)) for pattern in patterns)
    ]


def delete_login(settings: Settings) -> bool:
    """Remove every file that holds login data, including those of version 0.1."""
    removed = False
    for path in (
        settings.auth_file,
        settings.session_file,
        settings.data_dir / "session.lock",
        settings.selection_file,
        settings.user_id_file,
        settings.data_dir / "yt-dlp-cookies.txt",
    ):
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
            removed = True
    for profile in settings.data_dir.glob("sign-in-*"):  # left over from an interrupted login
        shutil.rmtree(profile, ignore_errors=True)
    return removed
