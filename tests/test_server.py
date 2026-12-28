from __future__ import annotations

import asyncio
import json
import subprocess
import sys

import pytest

from youtube_music_assistant import cli, clients
from youtube_music_assistant.client import YtMusicClient
from youtube_music_assistant.errors import MusicAssistantError
from youtube_music_assistant.http import build_app
from youtube_music_assistant.server import TOOLSETS, create_server


def tools(**options):
    return {tool.name: tool for tool in asyncio.run(create_server(**options).list_tools())}


def test_every_tool_is_described_and_annotated():
    for tool in tools().values():
        assert tool.name.startswith("ytm_") and tool.title and len(tool.description) > 10
        assert tool.annotations.read_only_hint is not None


def test_tools_of_0_1_still_exist():
    old = (
        "auth_status search search_suggestions get_song get_album get_artist get_playlist "
        "get_watch_playlist get_lyrics get_song_related account_info library_playlists "
        "library_songs library_albums library_artists library_subscriptions liked_songs history "
        "home explore charts mood_categories play_song play_query play_playlist pause resume next "
        "previous stop repeat volume now_playing"
    )
    assert {f"ytm_{name}" for name in old.split()} <= tools().keys()


def test_destructive_tools_say_so():
    marked = {name for name, tool in tools().items() if tool.annotations.destructive_hint}
    assert marked == {
        "ytm_delete_playlist",
        "ytm_delete_upload",
        "ytm_remove_from_playlist",
        "ytm_remove_from_history",
    }


def test_toolsets_and_read_only():
    assert set(tools(toolsets=["account"])) == {
        "ytm_auth_status",
        "ytm_account_info",
        "ytm_list_accounts",
        "ytm_switch_account",
    }
    assert sum(len(tools(toolsets=[name])) for name in TOOLSETS) == len(tools())
    assert all(tool.annotations.read_only_hint for tool in tools(read_only=True).values())
    with pytest.raises(ValueError, match="Unknown toolset"):
        create_server(toolsets=["nope"])


def rpc(number, method, **params):
    return json.dumps({"jsonrpc": "2.0", "id": number, "method": method, "params": params})


def test_stdio_session():
    """Talk to the real process the way an MCP client does."""
    info = {"name": "test", "version": "1"}
    process = subprocess.Popen(
        [sys.executable, "-m", "youtube_music_assistant", "--toolsets", "account,library"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )

    def ask(line):
        process.stdin.write(line + "\n")
        process.stdin.flush()
        return json.loads(process.stdout.readline())["result"]

    try:
        hello = ask(
            rpc(1, "initialize", protocolVersion="2025-06-18", capabilities={}, clientInfo=info)
        )
        assert hello["serverInfo"]["name"] == "youtube-music-assistant-mcp"
        process.stdin.write('{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        assert ask(rpc(2, "tools/list"))["tools"]
        status = ask(rpc(3, "tools/call", name="ytm_auth_status", arguments={}))
        assert status["structuredContent"]["authenticated"] is False
        failed = ask(rpc(4, "tools/call", name="ytm_liked_songs", arguments={}))
        assert failed["isError"] and "login" in failed["content"][0]["text"]
    finally:
        process.stdin.close()
        assert process.wait(10) == 0


def test_http_is_protected():
    from starlette.testclient import TestClient

    server = create_server(YtMusicClient(), toolsets=["account"])
    with pytest.raises(MusicAssistantError, match="YTM_ASSISTANT_HTTP_TOKEN"):
        build_app(server, "0.0.0.0", None)
    with TestClient(build_app(server, "0.0.0.0", "secret")) as http:
        assert http.post("/mcp").status_code == 401
        assert http.post("/mcp", headers={"Authorization": "Bearer wrong"}).status_code == 401
        ok = http.post("/mcp", headers={"Authorization": "Bearer secret"})
        assert ok.status_code not in (401, 500)


# -- client configuration --------------------------------------------------------
def test_install_keeps_other_servers(tmp_path):
    config = clients.CLIENTS["cursor"].config()
    config.parent.mkdir(parents=True)
    config.write_text(
        '{"mcpServers": {"other": {"command": "x"}}, "theme": "dünkel"}', encoding="utf-8"
    )
    clients.install("cursor")
    clients.install("cursor")
    data = json.loads(config.read_text(encoding="utf-8"))
    assert set(data["mcpServers"]) == {"other", "ytmusic"} and data["theme"] == "dünkel"
    entry = data["mcpServers"]["ytmusic"]
    assert entry["env"]["YTM_ASSISTANT_DATA_DIR"] == str(tmp_path / "data")
    assert "other" in config.with_name("mcp.json.bak").read_text()


def test_install_does_not_touch_files_it_cannot_parse():
    config = clients.CLIENTS["vscode"].config()
    config.parent.mkdir(parents=True)
    config.write_text('{"servers": {} // comment\n}')
    with pytest.raises(MusicAssistantError, match="left alone"):
        clients.install("vscode")
    assert "// comment" in config.read_text()


def test_new_config_file_and_vscode_format():
    clients.install("vscode")
    data = json.loads(clients.CLIENTS["vscode"].config().read_text())
    assert data["servers"]["ytmusic"]["type"] == "stdio"


def test_token_is_not_copied_into_configs(monkeypatch):
    monkeypatch.setenv("YTM_ASSISTANT_HTTP_TOKEN", "secret")
    assert "secret" not in json.dumps(clients.server_entry())


def test_cli_errors_are_short(capsys):
    for arguments in (["switch"], ["install", "nope"], ["setup"], ["login"]):
        with pytest.raises(SystemExit) as stopped:
            cli.main(arguments)
        assert stopped.value.code == 1
    assert "Traceback" not in capsys.readouterr().err
