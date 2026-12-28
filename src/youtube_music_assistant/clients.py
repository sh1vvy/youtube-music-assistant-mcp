"""Add this server to the configuration of common MCP clients."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from youtube_music_assistant.errors import MusicAssistantError
from youtube_music_assistant.launch import launch_command
from youtube_music_assistant.streams import which

NAME = "ytmusic"


def server_entry() -> dict[str, Any]:
    command = launch_command()
    entry: dict[str, Any] = {"command": command[0], "args": command[1:]}
    # Settings from this terminal would otherwise be lost in the client.
    env = {
        key: value
        for key, value in os.environ.items()
        if key.startswith("YTM_ASSISTANT_") and key != "YTM_ASSISTANT_HTTP_TOKEN" and value
    }
    if "YTM_ASSISTANT_DATA_DIR" in env:
        env["YTM_ASSISTANT_DATA_DIR"] = str(
            Path(env["YTM_ASSISTANT_DATA_DIR"]).expanduser().absolute()
        )
    if env:
        entry["env"] = env
    return entry


def _app_support() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support"
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming")
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


@dataclass(frozen=True, slots=True)
class Client:
    key: str
    title: str
    config: Callable[[], Path] | None = None  # JSON file to edit...
    root: str = "mcpServers"
    extra: tuple[tuple[str, Any], ...] = ()
    binary: str | None = None  # ...or a command line tool that does it

    def installed(self) -> bool:
        if self.binary:
            return which(self.binary) is not None
        assert self.config
        return self.config().parent.is_dir()


CLIENTS = {
    client.key: client
    for client in (
        Client("claude-code", "Claude Code", binary="claude"),
        Client(
            "claude-desktop",
            "Claude Desktop",
            lambda: _app_support() / "Claude/claude_desktop_config.json",
        ),
        Client("codex", "Codex", binary="codex"),
        Client("cursor", "Cursor", lambda: Path.home() / ".cursor/mcp.json"),
        Client(
            "vscode",
            "VS Code",
            lambda: _app_support() / "Code/User/mcp.json",
            root="servers",
            extra=(("type", "stdio"),),
        ),
        Client("windsurf", "Windsurf", lambda: Path.home() / ".codeium/windsurf/mcp_config.json"),
        Client("gemini", "Gemini CLI", lambda: Path.home() / ".gemini/settings.json"),
    )
}


def install(key: str) -> str:
    client = CLIENTS.get(key)
    if not client:
        raise MusicAssistantError(f"Unknown client '{key}'. Choose from: {', '.join(CLIENTS)}.")
    if client.binary:
        return _install_with_cli(client)
    assert client.config
    path = client.config()
    _edit_json(path, client.root, {**dict(client.extra), **server_entry()})
    return f"Added to {client.title} ({path}). Restart {client.title} to load it."


def _install_with_cli(client: Client) -> str:
    binary = which(client.binary or "")
    if not binary:
        raise MusicAssistantError(f"{client.title} is not installed.")
    entry = server_entry()
    env = [f"{key}={value}" for key, value in entry.get("env", {}).items()]
    command = [entry["command"], *entry["args"]]
    if client.key == "claude-code":
        remove = [binary, "mcp", "remove", "--scope", "user", NAME]
        add = [binary, "mcp", "add", "--scope", "user", NAME]
        add += [part for pair in env for part in ("--env", pair)]
    else:
        remove = [binary, "mcp", "remove", NAME]
        add = [binary, "mcp", "add", NAME, *(part for pair in env for part in ("--env", pair))]
    # Replace an older entry; it is fine if there was none.
    subprocess.run(remove, capture_output=True, timeout=60, check=False)
    result = subprocess.run(
        [*add, "--", *command], capture_output=True, text=True, timeout=60, check=False
    )
    if result.returncode:
        raise MusicAssistantError(
            f"{client.title} did not accept the server: {(result.stderr or result.stdout).strip()}"
        )
    return f"Added to {client.title}. New sessions will have it."


def _edit_json(path: Path, root: str, entry: dict[str, Any]) -> None:
    data: Any = {}
    path = path.resolve()  # keep a symlinked config (dotfiles) a symlink
    if path.exists():
        text = path.read_text(encoding="utf-8-sig")
        try:
            data = json.loads(text) if text.strip() else {}
        except ValueError as exc:
            raise MusicAssistantError(
                f"{path} has comments or a syntax error, so it was left alone. "
                "Add the output of 'youtube-music-assistant-mcp install --print' yourself."
            ) from exc
        if not isinstance(data, dict) or not isinstance(data.get(root, {}), dict):
            raise MusicAssistantError(f"{path} has an unexpected structure, so it was left alone.")
        if data.get(root, {}).get(NAME) == entry:
            return
        shutil.copy2(path, path.with_name(path.name + ".bak"))
    data.setdefault(root, {})[NAME] = entry
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if path.exists():
        shutil.copymode(path, temporary)
    os.replace(temporary, path)
