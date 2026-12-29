"""The saved login must stay alive without anyone logging in again."""

from __future__ import annotations

import json
import sqlite3
import threading
from types import SimpleNamespace

import pytest
import requests

from youtube_music_assistant import cli, session, signin
from youtube_music_assistant.client import YtMusicClient
from youtube_music_assistant.errors import AuthExpiredError, MusicAssistantError
from youtube_music_assistant.session import ROTATE_EVERY, SavedLogin, parse_cookies

TS = "__Secure-3PSIDTS"


def cookie(value, psid="p"):
    return f"__Secure-3PSID={psid}; __Secure-3PAPISID=s; {TS}={value}; SIDCC=c1; PREF=x"


class Google:
    """Hands out a new short-lived cookie each time and accepts only the newest one."""

    def __init__(self):
        self.valid, self.count, self.status, self.calls = "v0", 0, None, []

    def post(self, url, *, headers, **options):
        self.calls.append(url)
        assert options["allow_redirects"] is False
        sent = parse_cookies(headers["cookie"])
        status = self.status or (200 if sent[TS] == self.valid else 401)
        cookies = []
        if status == 200:
            self.count += 1
            self.valid = f"v{self.count}"
            cookies = [
                SimpleNamespace(name=TS, value=self.valid),
                SimpleNamespace(name="SIDCC", value=f"c{self.count}"),
                SimpleNamespace(name="PREF", value="changed"),
            ]
        return SimpleNamespace(status_code=status, cookies=cookies, headers={})


@pytest.fixture
def google(monkeypatch):
    fake = Google()
    monkeypatch.setattr(session.requests, "post", fake.post)
    return fake


@pytest.fixture
def clock(monkeypatch):
    now = SimpleNamespace(value=1_800_000_000.0)
    monkeypatch.setattr(session.time, "time", lambda: now.value)
    return now


@pytest.fixture
def login(settings, google, clock):
    login = SavedLogin(settings)
    login.save({"cookie": cookie("v0"), "x-goog-authuser": "0"}, "own")
    return login


def saved(login):
    return parse_cookies(json.loads(login.settings.auth_file.read_text())["cookie"])


def test_login_survives_weeks_and_restarts(login, google, clock):
    """Log in, wait, restart: every new process finds a session Google still accepts."""
    for _ in range(3 * 7 * 24 * 6):  # three weeks in steps of ten minutes
        clock.value += ROTATE_EVERY
        assert SavedLogin(login.settings).refresh() is True
        assert saved(login)[TS] == google.valid
    assert saved(login)["SIDCC"] == f"c{google.count}"
    assert saved(login)["PREF"] == "x"  # only session cookies are touched
    assert login.settings.auth_file.stat().st_mode & 0o077 == 0 or session.os.name == "nt"


def test_waits_for_the_interval(login, google, clock):
    assert login.refresh() is False  # just logged in
    clock.value += ROTATE_EVERY - 1
    assert login.refresh() is False
    clock.value += 1
    assert login.refresh() is True
    assert login.refresh() is False
    assert login.refresh(force=True) is False  # Google refuses more than one a minute
    assert google.count == 1


def test_several_processes_renew_only_once(login, google, clock):
    clock.value += ROTATE_EVERY
    others = [SavedLogin(login.settings) for _ in range(8)]
    threads = [threading.Thread(target=other.refresh) for other in others]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert google.count == 1 and saved(login)[TS] == google.valid


def test_session_shared_with_a_browser_is_never_renewed(login, google, clock):
    login.save({"cookie": cookie("v0")}, "shared")
    clock.value += 10 * ROTATE_EVERY
    assert login.refresh(force=True) is False
    login.settings.session_file.unlink()  # a login saved by version 0.2
    assert login.refresh(force=True) is False
    assert google.calls == [] and login.summary()["renews_itself"] is False


@pytest.mark.parametrize(
    ("status", "result"), [(401, "rejected"), (429, "too soon"), (500, "failed")]
)
def test_failed_renewal_keeps_the_login_and_is_reported(login, google, clock, status, result):
    google.status = status
    clock.value += ROTATE_EVERY
    assert login.refresh() is False
    assert saved(login)[TS] == "v0"
    summary = login.summary()
    assert (summary["last_renewal"], summary["last_renewal_http_status"]) == (result, status)
    google.status = None
    clock.value += ROTATE_EVERY
    assert login.refresh() is True


def test_offline_is_not_an_error(login, clock, monkeypatch):
    def offline(*args, **kwargs):
        raise requests.ConnectionError("cookie: secret")

    monkeypatch.setattr(session.requests, "post", offline)
    clock.value += ROTATE_EVERY
    assert login.refresh() is False
    assert login.state()["result"] == "unreachable"
    assert "secret" not in login.settings.session_file.read_text()


def test_late_answers_do_not_bring_back_old_cookies(login, google, clock):
    slow_request = cookie("v0")
    clock.value += ROTATE_EVERY
    login.refresh()
    assert login.merge(slow_request, {TS: "older"}) is None
    # Someone logged in again while a request of the old session was still running.
    login.save({"cookie": cookie("n0", psid="other")}, "own")
    assert login.merge(slow_request, {TS: "older"}) is None
    assert saved(login)[TS] == "n0"


def test_signed_out_answer_does_not_empty_the_login(login):
    assert login.merge(cookie("v0"), {TS: "", "SIDCC": "", "LOGIN_INFO": "x"}) is None
    assert saved(login)[TS] == "v0"


def test_login_is_not_sent_to_other_hosts(login, clock, monkeypatch):
    calls = []

    def redirect(url, **options):
        calls.append(url)
        target = {"location": "https://evil.example/RotateCookies"}
        return SimpleNamespace(status_code=307, cookies=[], headers=target)

    monkeypatch.setattr(session.requests, "post", redirect)
    clock.value += ROTATE_EVERY
    assert login.refresh() is False and calls == [session.ROTATE_URL]


def test_device_bound_sessions_are_explained(login):
    login.save({"cookie": cookie("v0") + "; __Secure-3PSIDRTS=x"}, "own")
    assert login.summary()["renews_itself"] is False
    assert "tied" in login.summary()["note"]


# -- use by the client ----------------------------------------------------------
class Api:
    """A ytmusicapi stand-in that only accepts the newest cookie."""

    context, cookies, params = {}, {}, ""

    def __init__(self, google, headers=None):
        self.google = google
        self.base_headers = self.headers = headers or {}
        self._session = SimpleNamespace(post=self.post)

    def signed_in(self):
        return parse_cookies(self.headers.get("cookie", "")).get(TS) == self.google.valid

    def post(self, *args, **kwargs):
        error = {"status": "UNAUTHENTICATED", "message": "bad cookie: SID=secret1"}
        return SimpleNamespace(status_code=401, json=lambda: {"error": error}, text="")

    def get_account_info(self):
        if not self.signed_in():
            raise KeyError("header")
        return {"accountName": "Sam"}

    def get_library_playlists(self, *args, **kwargs):
        return [{"title": "Mine"}] if self.signed_in() else []

    def search(self, *args, **kwargs):
        if self.headers and not self.signed_in():
            from ytmusicapi.exceptions import YTMusicServerError

            raise YTMusicServerError("Server returned HTTP 401: no")
        return [{"title": "Song"}]


@pytest.fixture
def client(login, google, monkeypatch):
    monkeypatch.setattr(YtMusicClient, "build_api", lambda self, h, s: Api(google, dict(h)))
    monkeypatch.setattr(YtMusicClient, "_construct", lambda self, **k: Api(google))
    return YtMusicClient(login.settings)


def test_running_server_uses_cookies_renewed_elsewhere(client, login, google, clock):
    assert client.library_playlists()["count"] == 1
    clock.value += ROTATE_EVERY
    SavedLogin(login.settings).refresh()
    assert client.library_playlists()["count"] == 1
    assert client.auth_status()["validated"] is True


def test_status_reports_what_youtube_said(client, google, clock):
    google.valid = "gone"
    clock.value += ROTATE_EVERY
    status = client.auth_status()
    assert status["validated"] is False
    assert status["check"]["http_status"] == 401
    assert "UNAUTHENTICATED" in status["check"]["youtube_error"]
    assert status["session"]["last_renewal"] == "rejected"
    assert "secret1" not in json.dumps(status)


def test_dead_login_does_not_stop_public_music(client, google):
    google.valid = "gone"
    assert client.search("song")["count"] == 1
    with pytest.raises(AuthExpiredError):
        client.library_playlists()


# -- sign-in window -------------------------------------------------------------
def test_sign_in_window_leaves_nothing_behind(settings, monkeypatch):
    events = []
    monkeypatch.setattr(signin, "find_browser", lambda: "chrome")
    monkeypatch.setattr(signin, "_start", lambda *a: events.append("open"))
    monkeypatch.setattr(signin, "_stop", lambda p: events.append("close"))
    jar = [
        SimpleNamespace(name=name, value="v", domain=domain, expires=0)
        for name, domain in (
            ("SID", ".youtube.com"),
            ("__Secure-3PAPISID", ".youtube.com"),
            ("GOOGLE", ".google.com"),
        )
    ]
    monkeypatch.setattr(signin, "_read_cookies", lambda *a: events.append("read") or jar)
    headers = signin.sign_in(settings, lambda: events.append("wait"))
    assert events == ["open", "wait", "close", "read"]  # closed before the cookies are taken
    assert headers["cookie"] == "SID=v; __Secure-3PAPISID=v"

    def cancel():
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        signin.sign_in(settings, cancel)
    assert not list(settings.data_dir.glob("sign-in-*"))


def test_two_logins_at_once_do_not_share_a_profile(settings, monkeypatch):
    profiles = []
    monkeypatch.setattr(signin, "find_browser", lambda: "firefox")
    monkeypatch.setattr(signin, "_start", lambda browser, profile, *a: profiles.append(profile))
    monkeypatch.setattr(signin, "_stop", lambda p: None)
    monkeypatch.setattr(signin, "_read_cookies", lambda *a: [])

    def second_login():
        with pytest.raises(MusicAssistantError):
            signin.sign_in(settings, lambda: None)
        assert profiles[0].is_dir() and not profiles[1].exists()

    with pytest.raises(MusicAssistantError):
        signin.sign_in(settings, second_login)
    assert profiles[0] != profiles[1]


def test_firefox_cookies(tmp_path):
    with sqlite3.connect(tmp_path / "cookies.sqlite") as database:
        database.execute("CREATE TABLE moz_cookies (name, value, host, expiry, originAttributes)")
        rows = [
            ("SID", "a", ".youtube.com", 1_900_000_000, ""),
            ("NEW", "b", ".youtube.com", 1_900_000_000_000, ""),
            ("SID", "embedded", ".youtube.com", 1_900_000_000, "^partitionKey=x"),
        ]
        database.executemany("INSERT INTO moz_cookies VALUES (?, ?, ?, ?, ?)", rows)
    database.close()
    found = signin._read_cookies("/usr/bin/firefox", tmp_path)
    assert [(c.name, c.value, c.expires) for c in found] == [
        ("SID", "a", 1_900_000_000),
        ("NEW", "b", 1_900_000_000),
    ]


def test_window_needs_a_terminal_and_a_browser(settings, monkeypatch):
    with pytest.raises(MusicAssistantError, match="terminal"):
        cli._window_headers(settings)
    monkeypatch.setattr(signin, "find_browser", lambda: None)
    with pytest.raises(MusicAssistantError, match="Chrome"):
        signin.sign_in(settings, lambda: None)


def test_cookies_replaced_in_normal_answers_are_kept(client, login, google):
    api = Api(google, {"cookie": cookie("v0")})
    api._session = requests.Session()
    client._api, client._api_stamp = api, client._stamp()
    client._keep_new_cookies(api)

    def answer(url, sidcc):
        request = SimpleNamespace(url=url, headers={"cookie": api.base_headers["cookie"]})
        cookies = [SimpleNamespace(name="SIDCC", value=sidcc)]
        for hook in api._session.hooks["response"]:
            hook(SimpleNamespace(request=request, cookies=cookies), timeout=30)

    answer("https://evil.example/", "bad")
    assert saved(login)["SIDCC"] == "c1"
    answer("https://music.youtube.com/youtubei/v1/browse", "c2")
    assert saved(login)["SIDCC"] == "c2"
    assert "SIDCC=c2" in api.base_headers["cookie"]
    assert client.api() is api  # our own change does not force a new session
