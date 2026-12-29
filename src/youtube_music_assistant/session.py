"""Keeps the saved login alive.

Google replaces the short-lived part of a YouTube session (``__Secure-*PSIDTS`` and the
``SIDCC`` family) about every ten minutes. Whoever holds the session has to fetch the new
values and keep them; a copy that does not is signed out within hours.

Only one holder can do that. A session that belongs to this program alone is renewed here,
once per interval for all running processes. One copied from a browser that is still in use
is left alone: renewing it would sign the browser out.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from collections.abc import Iterator, Mapping
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit

import requests

from youtube_music_assistant.config import (
    Settings,
    ensure_private_directory,
    write_private_json,
)

Source = Literal["own", "shared"]

ROTATE_URL = "https://accounts.youtube.com/RotateCookies"
ROTATE_BODY = '[000,"-0000000000000000000"]'  # what YouTube's own pages send
ROTATE_EVERY = 600
RETRY_AFTER = 90  # Google answers 429 when asked more than about once a minute
SHORT_LIVED = {
    "__Secure-1PSIDTS", "__Secure-3PSIDTS", "SIDCC", "__Secure-1PSIDCC", "__Secure-3PSIDCC",
}  # fmt: skip
BOUND_NOTE = (
    "Google tied this session to the browser it was started in, so it cannot be renewed here and "
    "will end soon. Firefox does not do that: install it and log in again."
)
DEVICE_BOUND = {"__Secure-1PSIDRTS", "__Secure-3PSIDRTS"}


def parse_cookies(header: str) -> dict[str, str]:
    pairs = (part.strip().partition("=") for part in header.split(";"))
    return {name: value for name, separator, value in pairs if separator}


def format_cookies(cookies: Mapping[str, str]) -> str:
    return "; ".join(f"{name}={value}" for name, value in cookies.items())


class SavedLogin:
    """The login file and what is known about it, shared by all running processes."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._thread_lock = threading.RLock()

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        path = ensure_private_directory(self.settings.data_dir) / "session.lock"
        with self._thread_lock:
            descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(descriptor, msvcrt.LK_LOCK, 1)
                else:
                    import fcntl

                    fcntl.flock(descriptor, fcntl.LOCK_EX)
                yield
            finally:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(descriptor, 0, os.SEEK_SET)
                    with contextlib.suppress(OSError):
                        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                os.close(descriptor)

    @staticmethod
    def _read(path: Any) -> dict[str, Any]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _headers(self) -> dict[str, str]:
        data = self._read(self.settings.auth_file)
        return {str(key).lower(): str(value) for key, value in data.items()}

    def state(self) -> dict[str, Any]:
        # Logins saved before 0.3 were all copied from a browser.
        return {"source": "shared", **self._read(self.settings.session_file)}

    def _update_state(self, **changes: Any) -> None:
        write_private_json(self.settings.session_file, {**self.state(), **changes})

    def save(self, headers: Mapping[str, str], source: Source) -> None:
        now = time.time()
        with self._locked():
            write_private_json(self.settings.auth_file, dict(headers))
            state = {"source": source, "logged_in_at": now, "attempted_at": now}
            write_private_json(self.settings.session_file, state)

    def merge(self, sent_cookie: str, received: Mapping[str, str]) -> str | None:
        """Store cookies YouTube replaced. Returns the new Cookie header if anything changed.

        ``sent_cookie`` is what the request was made with. If someone logged in again since,
        the answer belongs to the old session and is dropped.
        """
        fresh = {k: v for k, v in received.items() if k in SHORT_LIVED and v}
        if not fresh or self.state()["source"] != "own":
            return None
        with self._locked():
            return self._merge(sent_cookie, fresh)

    def _merge(self, sent_cookie: str, fresh: Mapping[str, str]) -> str | None:
        headers = self._headers()
        saved, sent = parse_cookies(headers.get("cookie", "")), parse_cookies(sent_cookie)
        if not saved or saved.get("__Secure-3PSID") != sent.get("__Secure-3PSID"):
            return None
        # A slow request must not bring back a value that was replaced in the meantime.
        changes = {
            name: value
            for name, value in fresh.items()
            if value != saved.get(name) and saved.get(name) == sent.get(name)
        }
        if not changes:
            return None
        headers["cookie"] = format_cookies({**saved, **changes})
        write_private_json(self.settings.auth_file, headers)
        return headers["cookie"]

    def refresh(self, *, force: bool = False) -> bool:
        """Renew the session if it is due. Returns whether new cookies were saved."""
        wait = RETRY_AFTER if force else ROTATE_EVERY
        if not self._due(wait):
            return False
        with self._locked():
            if not self._due(wait):
                return False  # another process was faster
            headers = self._headers()
            self._update_state(attempted_at=time.time())
            try:
                status, received = _rotate(headers)
            except requests.RequestException as exc:
                self._update_state(result="unreachable", detail=type(exc).__name__, status=None)
                return False
            changed = None
            if status == 200:
                changed = self._merge(
                    headers["cookie"],
                    {k: v for k, v in received.items() if k in SHORT_LIVED and v},
                )
            if changed and received.get("__Secure-3PSIDTS", received.get("__Secure-1PSIDTS")):
                self._update_state(
                    result="renewed", status=status, detail=None, renewed_at=time.time()
                )
                return True
            result = {200: "unchanged", 401: "rejected", 429: "too soon"}.get(status, "failed")
            self._update_state(result=result, status=status, detail=None)
            return bool(changed)

    def _due(self, wait: int) -> bool:
        state = self.state()
        if state["source"] != "own" or not self.settings.auth_file.is_file():
            return False
        elapsed = time.time() - float(state.get("attempted_at") or 0)
        return elapsed >= wait or elapsed < 0  # negative: the clock was set back

    def device_bound(self) -> bool:
        cookies = parse_cookies(self._headers().get("cookie", ""))
        return not DEVICE_BOUND.isdisjoint(cookies)

    def summary(self) -> dict[str, Any]:
        """What the status tool shows. Contains no secrets."""
        state = self.state()
        bound = self.device_bound()
        own = state["source"] == "own"
        result: dict[str, Any] = {
            "source": "own session" if own else "copied from a browser",
            "renews_itself": own and not bound,
        }
        for key in ("logged_in_at", "renewed_at"):
            if state.get(key):
                moment = datetime.fromtimestamp(state[key]).astimezone()
                result[key] = moment.isoformat(timespec="seconds")
        if state.get("result"):
            result["last_renewal"] = state["result"]
            if state.get("status"):
                result["last_renewal_http_status"] = state["status"]
        if bound:
            result["note"] = BOUND_NOTE
        elif not own:
            result["note"] = (
                "The browser this came from renews the session for itself, which ends this copy "
                "within hours. Log in with a separate sign-in window to stay logged in."
            )
        return result


def _rotate(headers: Mapping[str, str]) -> tuple[int, dict[str, str]]:
    url = ROTATE_URL
    received: dict[str, str] = {}
    cookies = parse_cookies(headers["cookie"])
    for _ in range(4):
        # Redirects are followed by hand: requests would drop the Cookie header.
        response = requests.post(
            url,
            data=ROTATE_BODY,
            headers={
                "cookie": format_cookies({**cookies, **received}),
                "user-agent": headers.get("user-agent", "Mozilla/5.0"),
                "content-type": "application/json",
                "origin": "https://accounts.youtube.com",
            },
            timeout=15,
            allow_redirects=False,
        )
        received.update({c.name: c.value for c in response.cookies if c.value})
        if response.status_code not in {307, 308}:
            break
        url = urljoin(url, response.headers.get("location", ""))
        target = urlsplit(url)
        if target.scheme != "https" or not (target.hostname or "").endswith(".youtube.com"):
            break  # never send the login anywhere else
    return response.status_code, received


def keep_alive(settings: Settings) -> threading.Thread:
    """Renew the login in the background for as long as this process runs."""
    login = SavedLogin(settings)

    def loop() -> None:
        while True:
            with contextlib.suppress(Exception):  # the next round tries again
                login.refresh()
            time.sleep(30)  # short, so that waking from sleep is noticed soon

    thread = threading.Thread(target=loop, name="login-keep-alive", daemon=True)
    thread.start()
    return thread
