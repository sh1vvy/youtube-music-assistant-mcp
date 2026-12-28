from __future__ import annotations

import json
from pathlib import Path

import pytest

from youtube_music_assistant.config import Settings

COOKIE = "SID=s3cr3t; __Secure-3PSID=s3cr3t; __Secure-3PAPISID=s3cr3t"


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep tests away from the developer's own login, settings and app configs."""
    import os

    for name in list(os.environ):
        if name.startswith("YTM_ASSISTANT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("YTM_ASSISTANT_DATA_DIR", str(tmp_path / "data"))
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("APPDATA", str(home / "AppData/Roaming"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    (tmp_path / "data").mkdir(mode=0o700)
    return Settings(data_dir=tmp_path / "data")


@pytest.fixture
def logged_in(settings: Settings) -> Settings:
    settings.auth_file.write_text(json.dumps({"cookie": COOKIE, "x-goog-authuser": "0"}))
    settings.auth_file.chmod(0o600)
    return settings


def account_item(name, authuser, page=None, handle=None, gaia="g", channel=True, disabled=False):
    query = f"authuser={authuser}" + (f"&pageid={page}" if page else "")
    tokens = [
        {"accountStateToken": {"hasChannel": channel, "obfuscatedGaiaId": gaia}},
        {"accountSigninToken": {"signinUrl": f"https://music.youtube.com/signin?{query}"}},
    ]
    if page:
        tokens.insert(0, {"pageIdToken": {"pageId": page}})
    item = {
        "accountName": {"simpleText": name},
        "hasChannel": channel,
        "isDisabled": disabled,
        "serviceEndpoint": {"selectActiveIdentityEndpoint": {"supportedTokens": tokens}},
    }
    if handle:
        item["channelHandle"] = {"runs": [{"text": handle}]}
    return {"accountItem": item}


@pytest.fixture
def switcher() -> dict:
    first = [
        account_item("Sam", 0, handle="@sam", gaia="g-sam"),
        account_item("Band", 0, page="111", handle="@band", gaia="g-band"),
        account_item("Mixes", 0, page="222", gaia="g-mix"),
        {"compactLinkRenderer": {"title": "Add account"}},
    ]
    second = [
        account_item("Sam", 1, gaia="g-work", channel=False),
        account_item("Kids", 1, page="333", gaia="g-kids", disabled=True),
    ]
    return {"data": {"sections": [{"contents": first}, {"contents": second}]}}
