"""Sign in with a separate browser window, to get a session nobody else uses.

Firefox (or another browser) is started with an empty, temporary profile. The user signs in
there, the window is closed, and the cookies are read from that profile. The profile is then
deleted, so this program is the only holder of the session and can keep it alive.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

from youtube_music_assistant.auth import headers_from_jar
from youtube_music_assistant.config import Settings, ensure_private_directory
from youtube_music_assistant.errors import MusicAssistantError

PROFILE_PREFIX = "sign-in-"
SIGN_IN_URL = (
    "https://accounts.google.com/ServiceLogin?service=youtube&continue="
    "https%3A%2F%2Fwww.youtube.com%2Fsignin%3Faction_handle_signin%3Dtrue%26next%3D"
    "https%253A%252F%252Fmusic.youtube.com%252F"
)


# Keeps a new Firefox profile from opening welcome pages next to the sign-in page.
FIREFOX_PREFERENCES = {
    "browser.aboutwelcome.enabled": False,
    "browser.shell.checkDefaultBrowser": False,
    "browser.startup.homepage_override.mstone": "ignore",
    "datareporting.policy.dataSubmissionPolicyBypassNotification": True,
    "termsofuse.bypassNotification": True,
}


def find_browser() -> str | None:
    """Firefox if possible: Chromium-based browsers may get a session that Google ties to
    them, and nobody else can renew such a session."""
    if sys.platform == "darwin":
        names = ("Firefox", "Google Chrome", "Microsoft Edge", "Brave Browser", "Chromium")
        roots = (Path("/Applications"), Path.home() / "Applications")
        paths = [
            root / f"{name}.app/Contents/MacOS/{name.lower() if name == 'Firefox' else name}"
            for name in names
            for root in roots
        ]
    elif sys.platform == "win32":
        variables = ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")
        roots = tuple(Path(os.environ[name]) for name in variables if os.environ.get(name))
        programs = (
            "Mozilla Firefox/firefox.exe",
            "Google/Chrome/Application/chrome.exe",
            "Microsoft/Edge/Application/msedge.exe",
            "BraveSoftware/Brave-Browser/Application/brave.exe",
        )
        paths = [root / program for program in programs for root in roots]
    else:
        commands = (
            "firefox", "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
            "microsoft-edge", "brave-browser",
        )  # fmt: skip
        return next((found for name in commands if (found := shutil.which(name))), None)
    return next((str(path) for path in paths if path.is_file()), None)


def _is_firefox(browser: str) -> bool:
    return "firefox" in Path(browser).name.lower()


def _start(browser: str, profile: Path, *arguments: str) -> subprocess.Popen[bytes]:
    if _is_firefox(browser):
        preferences = "".join(
            f"user_pref({json.dumps(name)}, {json.dumps(value)});\n"
            for name, value in FIREFOX_PREFERENCES.items()
        )
        (profile / "user.js").write_text(preferences, encoding="utf-8")
        command = [browser, "--no-remote", "--profile", str(profile), *arguments]
    else:
        command = [browser, f"--user-data-dir={profile}", "--no-first-run"]
        command += ["--no-default-browser-check", "--disable-sync", *arguments]
    try:
        return subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        raise MusicAssistantError("The browser could not be started.") from exc


def _stop(process: subprocess.Popen[bytes]) -> None:
    """Quit the browser normally, so that it writes its cookies to disk."""
    if process.poll() is None:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/PID", str(process.pid)], capture_output=True, check=False)
        else:
            process.terminate()
    try:
        process.wait(15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(5)


def _read_cookies(browser: str, profile: Path) -> list[SimpleNamespace]:
    if _is_firefox(browser):
        return _read_firefox_cookies(profile)
    return _read_chromium_cookies(browser, profile)


def _read_firefox_cookies(profile: Path) -> list[SimpleNamespace]:
    query = "SELECT name, value, host, expiry FROM moz_cookies WHERE originAttributes = ''"
    try:
        with contextlib.closing(sqlite3.connect(profile / "cookies.sqlite")) as database:
            rows = database.execute(query).fetchall()
    except sqlite3.Error as exc:
        raise MusicAssistantError("The browser did not hand over the login. Try again.") from exc
    return [
        # Newer versions store the expiry in milliseconds.
        SimpleNamespace(name=n, value=v, domain=host, expires=e / 1000 if e > 10**11 else e)
        for n, v, host, e in rows
    ]


def _read_chromium_cookies(browser: str, profile: Path) -> list[SimpleNamespace]:
    from websockets.sync.client import connect

    port_file = profile / "DevToolsActivePort"
    port_file.unlink(missing_ok=True)
    process = _start(browser, profile, "--headless=new", "--remote-debugging-port=0", "about:blank")
    try:
        deadline = time.monotonic() + 30
        while True:
            lines = port_file.read_text().split() if port_file.is_file() else []
            if len(lines) == 2:
                break
            if process.poll() is not None or time.monotonic() > deadline:
                raise MusicAssistantError("The browser did not hand over the login. Try again.")
            time.sleep(0.1)
        address = f"ws://127.0.0.1:{lines[0]}{lines[1]}"
        with connect(address, max_size=None, proxy=None, open_timeout=10) as socket:
            socket.send(json.dumps({"id": 1, "method": "Storage.getCookies"}))
            while (answer := json.loads(socket.recv(timeout=15))).get("id") != 1:
                pass
        found = answer["result"]["cookies"]
    except (OSError, KeyError, ValueError) as exc:
        raise MusicAssistantError("The browser did not hand over the login. Try again.") from exc
    finally:
        _stop(process)
    return [
        SimpleNamespace(
            name=c["name"], value=c["value"], domain=c["domain"], expires=max(0, c["expires"])
        )
        for c in found
    ]


def _delete(profile: Path) -> None:
    for _ in range(20):
        shutil.rmtree(profile, ignore_errors=True)
        if not profile.exists():
            return
        time.sleep(0.25)
    raise MusicAssistantError(f"The temporary browser profile is still in use. Delete {profile}.")


def sign_in(settings: Settings, wait: Callable[[], None]) -> dict[str, str]:
    """Open the window, call ``wait`` until the user is done, and return the login."""
    browser = find_browser()
    if not browser:
        raise MusicAssistantError(
            "A separate sign-in window needs Firefox, Chrome, Edge, Brave or Chromium. "
            "See login --help for other ways."
        )
    folder = ensure_private_directory(settings.data_dir)
    for old in folder.glob(f"{PROFILE_PREFIX}*"):  # left over if a login was interrupted
        if time.time() - old.stat().st_mtime > 86400:  # a newer one may still be in use
            shutil.rmtree(old, ignore_errors=True)
    profile = Path(tempfile.mkdtemp(prefix=PROFILE_PREFIX, dir=folder))
    try:
        process = _start(browser, profile, SIGN_IN_URL)
        try:
            wait()
        finally:
            _stop(process)
        return headers_from_jar(_read_cookies(browser, profile), "the sign-in window")
    finally:
        with contextlib.suppress(MusicAssistantError):
            _delete(profile)
