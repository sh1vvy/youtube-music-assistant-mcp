"""How this installation can be started again: used in client configs and hints."""

from __future__ import annotations

import contextlib
import json
import shlex
import sys
from importlib import metadata

from youtube_music_assistant.streams import which

PACKAGE = "youtube-music-assistant-mcp"


def launch_command() -> list[str]:
    """An absolute command, because desktop apps do not see the terminal's PATH."""
    source: dict = {}
    with contextlib.suppress(metadata.PackageNotFoundError, ValueError):
        source = json.loads(metadata.distribution(PACKAGE).read_text("direct_url.json") or "{}")
    local = str(source.get("url", "")).startswith("file:")
    uvx = which("uvx")
    if uvx and not local:
        if "vcs_info" in source:
            return [uvx, "--from", f"git+{source['url']}", PACKAGE]
        return [uvx, PACKAGE]
    return [sys.executable, "-m", "youtube_music_assistant"]


def command_text(*arguments: str) -> str:
    command = launch_command()
    if which(command[0].rsplit("/", 1)[-1]) == command[0]:
        command[0] = command[0].rsplit("/", 1)[-1]  # "uvx" reads better than its full path
    return shlex.join([*command, *arguments])
