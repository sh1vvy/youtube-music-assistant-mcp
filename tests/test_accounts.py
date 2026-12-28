from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from youtube_music_assistant import cli
from youtube_music_assistant.accounts import (
    fetch_channels,
    find_channel,
    find_previous,
    parse_channels,
)
from youtube_music_assistant.client import YtMusicClient
from youtube_music_assistant.config import Selection, Settings
from youtube_music_assistant.errors import AuthExpiredError, MusicAssistantError


class FakeSession:
    """Behaves like a YTMusic object that acts as one selected channel."""

    def __init__(self, switcher, selection=None, status=200, wrong=False):
        self.switcher, self.selection, self.wrong = switcher, selection, wrong
        self.cookies, self.headers = {}, {}
        self._session = SimpleNamespace(
            get=lambda *a, **k: SimpleNamespace(
                status_code=status, text=")]}'\n" + json.dumps(switcher)
            )
        )

    def _send_request(self, endpoint, body):
        return {}

    def get_account_info(self):
        for channel in parse_channels(self.switcher):
            if channel.matches(self.selection) and not self.wrong:
                return {"accountName": channel.name, "channelHandle": channel.handle}
        return {"accountName": "Someone else", "channelHandle": None}


@pytest.fixture
def client(logged_in, switcher, monkeypatch) -> YtMusicClient:
    monkeypatch.setattr(
        YtMusicClient, "build_api", lambda self, headers, sel: FakeSession(switcher, sel)
    )
    return YtMusicClient(logged_in)


def test_parses_all_accounts_and_brand_channels(switcher):
    channels = parse_channels(switcher)
    assert [(c.name, c.authuser, c.page_id) for c in channels] == [
        ("Sam", "0", None),
        ("Band", "0", "111"),
        ("Mixes", "0", "222"),
        ("Sam", "1", None),
        ("Kids", "1", "333"),
    ]
    assert channels[1].is_brand and not channels[3].has_channel and channels[4].disabled


@pytest.mark.parametrize(
    ("wanted", "expected"),
    [
        ("2", "Band"),
        ("@BAND", "Band"),
        ("@sam", "Sam"),
        ("band", "Band"),
        ("222", "Mixes"),
        ("mixes", "Mixes"),
    ],
)
def test_find_channel(switcher, wanted, expected):
    assert find_channel(parse_channels(switcher), wanted).name == expected


@pytest.mark.parametrize(
    ("wanted", "message"),
    [("Sam", "Several"), ("Nobody", "No channel"), ("Kids", "not available"), ("9", "No channel")],
)
def test_find_channel_never_guesses(switcher, wanted, message):
    channels = parse_channels(switcher)
    with pytest.raises(MusicAssistantError, match=message):
        find_channel(channels, wanted)


def test_previous_choice_survives_reordered_google_accounts(switcher):
    channels = parse_channels(switcher)
    assert find_previous(channels, Selection("5", "222")).name == "Mixes"
    assert find_previous(channels, Selection("0", None, "g-work")).authuser == "1"
    assert find_previous(channels, Selection("0", "gone")) is None
    assert find_previous(channels, Selection("1", "333")) is None  # disabled


def test_fetch_reports_a_dead_login(switcher):
    with pytest.raises(AuthExpiredError):
        fetch_channels(FakeSession(switcher, status=401))
    with pytest.raises(AuthExpiredError):
        fetch_channels(FakeSession({}))


def test_switching_is_saved_and_used(client):
    result = client.switch_account("@band")
    assert result["type"] == "brand"
    assert client.selection() == Selection("0", "111", "g-band", "Band", "@band")
    assert client.api().selection.page_id == "111"
    listed = client.list_accounts()["accounts"]
    assert [a["name"] for a in listed if a["active"]] == ["Band"]
    assert "gaia" not in json.dumps(listed) and "111" not in json.dumps(listed)
    assert "note" in client.switch_account("4")  # account without a channel


def test_switch_made_by_another_process_is_picked_up(client):
    before = client.api()
    assert client.api() is before
    YtMusicClient(client.settings).switch_account("Mixes")
    assert client.api().selection.page_id == "222"


def test_wrong_identity_changes_nothing(client, switcher, monkeypatch):
    client.switch_account("Band")
    monkeypatch.setattr(
        YtMusicClient,
        "build_api",
        lambda self, headers, sel: FakeSession(switcher, sel, wrong=sel.page_id == "222"),
    )
    with pytest.raises(MusicAssistantError, match="Nothing changed"):
        client.switch_account("Mixes")
    assert client.selection().name == "Band"


def test_environment_override_blocks_switching(logged_in):
    fixed = Settings(data_dir=logged_in.data_dir, user_id="111")
    with pytest.raises(MusicAssistantError, match="YTM_ASSISTANT_USER_ID"):
        YtMusicClient(fixed).switch_account("1")
    assert YtMusicClient(fixed).selection().page_id == "111"


def test_choice_from_version_0_1_is_kept(logged_in):
    logged_in.user_id_file.write_text("222\n")
    logged_in.auth_file.write_text(json.dumps({"cookie": "x", "X-Goog-AuthUser": "3"}))
    selection = YtMusicClient(logged_in).selection()
    assert (selection.authuser, selection.page_id) == ("3", "222")


def run_login(monkeypatch, *arguments, stdin=""):
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    with pytest.raises(SystemExit) as stopped:
        cli.main(["login", *arguments])
    return stopped.value.code


HEADERS = "cookie: SID=1; __Secure-3PAPISID=2\nx-goog-authuser: 0"


def test_login_flow(client, monkeypatch, capsys):
    settings = client.settings
    settings.auth_file.unlink()
    assert run_login(monkeypatch, "--stdin", "--account", "@band", stdin=HEADERS) == 0
    assert settings.load_selection().name == "Band"
    assert settings.auth_file.exists()
    # Logging in again without a choice keeps the channel and says what else there is.
    assert run_login(monkeypatch, "--stdin", stdin=HEADERS) == 0
    assert settings.load_selection().name == "Band"
    assert "Using Band" in capsys.readouterr().out


def test_failed_login_keeps_the_old_one(client, monkeypatch, capsys):
    before = client.settings.auth_file.read_text()
    assert run_login(monkeypatch, "--stdin", stdin="cookie: PREF=1") == 1
    assert run_login(monkeypatch, "--stdin", "--account", "Nobody", stdin=HEADERS) == 1
    assert client.settings.auth_file.read_text() == before
    assert "Traceback" not in capsys.readouterr().err


def test_interactive_channel_menu(client, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    answers = iter(["7", "x", "3"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    channel = cli._pick_channel(client.channels(), None, None)
    assert channel.name == "Mixes"
    assert "Kids" not in capsys.readouterr().out
