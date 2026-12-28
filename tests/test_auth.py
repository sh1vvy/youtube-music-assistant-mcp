from __future__ import annotations

import json
import os
import time
from types import SimpleNamespace

import pytest

from youtube_music_assistant import auth, cli
from youtube_music_assistant.config import write_private_json
from youtube_music_assistant.errors import MusicAssistantError
from youtube_music_assistant.shaping import redact_error

COOKIE = "SID=a; __Secure-3PAPISID=b; PREF=c=d"


@pytest.mark.parametrize(
    "text",
    [
        f"POST /youtubei/v1/browse HTTP/2\nHost: music.youtube.com\nCookie: {COOKIE}\n"
        "X-Goog-AuthUser: 2\nAuthorization: SAPISIDHASH 1_2",
        f":authority: music.youtube.com\ncookie:\n{COOKIE}\nx-goog-authuser:\n2",
        f"cookie\n{COOKIE}\nx-goog-authuser\n2",
        f"curl 'https://music.youtube.com/x' \\\n  -H 'x-goog-authuser: 2' \\\n  -b '{COOKIE}'",
        f"curl 'https://music.youtube.com/x' -H $'cookie: {COOKIE}' -H 'X-Goog-AuthUser: 2'",
        json.dumps({"Cookie": COOKIE, "X-Goog-AuthUser": "2"}),
    ],
    ids=["raw", "chrome-two-line", "chrome-no-colon", "curl-b", "curl-H", "json"],
)
def test_headers_in_every_format(text):
    headers = auth.headers_from_text(text)
    assert headers["cookie"] == COOKIE
    assert headers["x-goog-authuser"] == "2"
    assert headers["origin"] == "https://music.youtube.com"
    assert "authorization" not in headers and "host" not in headers


@pytest.mark.parametrize("text", ["", "{", "curl 'x", "hello", "cookie: PREF=1"])
def test_unusable_headers_are_explained(text):
    with pytest.raises(MusicAssistantError):
        auth.headers_from_text(text)


def cookie(name, value="v", domain=".youtube.com", expires=None):
    return SimpleNamespace(name=name, value=value, domain=domain, expires=expires)


def test_browser_cookies_are_filtered():
    jar = [
        cookie("SID"),
        cookie("__Secure-3PAPISID"),
        cookie("OLD", expires=time.time() - 5),
        cookie("SESSION", expires=0),
        cookie("BANK", domain=".bank.example"),
        cookie("FAKE", domain="notyoutube.com"),
    ]
    kept = auth.headers_from_jar(jar, "chrome")["cookie"]
    assert kept == "SID=v; __Secure-3PAPISID=v; SESSION=v"


def test_signed_out_browser(monkeypatch):
    monkeypatch.setattr("sys.platform", "darwin")
    with pytest.raises(MusicAssistantError, match="sign in"):
        auth.headers_from_jar([cookie("PREF")], "chrome")


def test_windows_encryption_is_explained(monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")
    with pytest.raises(MusicAssistantError, match="Firefox"):
        auth.headers_from_jar([], "chrome")


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (FileNotFoundError(), "No safari"),
        (PermissionError(), "not allowed"),
        (ValueError("/Users/x/secret"), "Could not read"),
    ],
)
def test_browser_errors(monkeypatch, tmp_path, error, message):
    monkeypatch.setattr(auth, "_browser_folders", lambda: {"safari": tmp_path})

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr("yt_dlp.cookies.extract_cookies_from_browser", fail)
    with pytest.raises(MusicAssistantError, match=message) as caught:
        auth.headers_from_browser("safari")
    assert "secret" not in str(caught.value)


def test_private_files(tmp_path):
    path = tmp_path / "new" / "x.json"
    write_private_json(path, {"a": 1})
    write_private_json(path, {"a": 2})
    assert json.loads(path.read_text()) == {"a": 2}
    assert [p.name for p in path.parent.iterdir()] == ["x.json"]
    if os.name == "posix":
        assert path.stat().st_mode & 0o077 == 0
        assert path.parent.stat().st_mode & 0o077 == 0


def test_logout_removes_everything(logged_in, capsys):
    for name in ("account.json", "user-id.txt", "yt-dlp-cookies.txt"):
        (logged_in.data_dir / name).write_text("x")
    with pytest.raises(SystemExit) as refused:
        cli.main(["logout"])  # not interactive and no --yes
    assert refused.value.code == 1 and logged_in.auth_file.exists()
    with pytest.raises(SystemExit) as done:
        cli.main(["logout", "--yes"])
    assert done.value.code == 0 and list(logged_in.data_dir.iterdir()) == []


def test_errors_never_contain_secrets():
    text = redact_error(
        "bad Cookie: SID=abc; HSID=def Authorization: SAPISIDHASH 123_xyz\n__Secure-3PSID=ghi; q"
    )
    assert not any(secret in text for secret in ("abc", "def", "xyz", "ghi"))
    assert redact_error("invalid id: 5") == "invalid id: 5"


def test_blocked_browser_data_is_not_called_missing(monkeypatch, tmp_path):
    folders = {name: tmp_path / name for name in ("chrome", "firefox", "edge", "brave")}
    for name in ("chrome", "firefox", "edge"):
        (folders[name] / "Default").mkdir(parents=True)
    (folders["firefox"] / "Default" / "cookies.sqlite").touch()
    monkeypatch.setattr(auth, "_browser_folders", lambda: folders)
    monkeypatch.setattr(auth, "_is_blocked", lambda folder: folder.name == "chrome")
    monkeypatch.setattr("sys.platform", "darwin")
    # Edge was removed but left a folder behind, Brave was never installed.
    assert auth.installed_browsers() == ["chrome", "firefox"]
    with pytest.raises(MusicAssistantError, match="Terminal app"):
        auth.headers_from_browser("chrome")


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs file permissions")
def test_blocked_folder_detection(tmp_path):
    folder = tmp_path / "locked"
    assert auth._is_blocked(folder) is False
    folder.mkdir()
    assert auth._is_blocked(folder) is False
    folder.chmod(0)
    try:
        assert auth._is_blocked(folder) is True
    finally:
        folder.chmod(0o700)


@pytest.mark.parametrize("system", ["linux", "win32"])
def test_browser_of_another_system(monkeypatch, system):
    monkeypatch.setattr("sys.platform", system)
    with pytest.raises(MusicAssistantError, match="not available"):
        auth.headers_from_browser("safari")
