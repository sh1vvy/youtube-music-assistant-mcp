"""Command line: `youtube-music-assistant-mcp` alone runs the MCP server, subcommands set it up."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from collections.abc import Sequence
from importlib import metadata

from youtube_music_assistant import __version__, auth
from youtube_music_assistant.accounts import Channel, fetch_channels, find_channel, find_previous
from youtube_music_assistant.client import YtMusicClient, client_for_headers
from youtube_music_assistant.clients import CLIENTS, NAME, install, server_entry
from youtube_music_assistant.config import Settings
from youtube_music_assistant.errors import MusicAssistantError
from youtube_music_assistant.launch import command_text
from youtube_music_assistant.session import BOUND_NOTE, Source, keep_alive
from youtube_music_assistant.signin import find_browser, sign_in

HEADERS_HELP = """\
Without a readable browser, copy the request headers yourself:
  1. Open https://music.youtube.com signed in, then the developer tools, tab Network.
  2. Click around until a POST request called "browse" appears.
  3. Right-click it: Copy > Copy request headers (Firefox) or Copy as cURL (Chrome).
  4. Pipe the clipboard in. Do not paste it: terminals cut long lines.
       macOS:   pbpaste | {command}
       Linux:   xclip -o -selection clipboard | {command}
       Windows: powershell Get-Clipboard | {command}"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="youtube-music-assistant-mcp",
        description="YouTube Music MCP server. Without a command it serves MCP over stdio.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", metavar="command")

    commands.add_parser("setup", help="log in, pick a channel and connect your AI apps")

    serve = commands.add_parser("serve", help="run the MCP server (the default)")
    for target in (parser, serve):
        # Without a default here, `serve` would overwrite what the main parser read.
        default = argparse.SUPPRESS if target is serve else None
        target.add_argument("--toolsets", default=default, help="comma-separated tool groups")
        target.add_argument(
            "--read-only",
            action="store_true",
            default=argparse.SUPPRESS if target is serve else False,
            help="offer only tools that change nothing",
        )
    serve.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    serve.add_argument("--host", default="127.0.0.1", help="address for --transport http")
    serve.add_argument("--port", type=int, default=8765, help="port for --transport http")

    login = commands.add_parser(
        "login",
        help="log in with a browser that is signed in to YouTube Music",
        epilog=HEADERS_HELP.format(command="youtube-music-assistant-mcp login --stdin"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    source = login.add_mutually_exclusive_group()
    source.add_argument(
        "--window", action="store_true", help="sign in in a separate window (stays logged in)"
    )
    source.add_argument("--browser", choices=auth.BROWSERS, help="browser to read the login from")
    source.add_argument("--headers-file", help="file with copied request headers or cURL command")
    source.add_argument("--stdin", action="store_true", help="read copied headers from a pipe")
    login.add_argument("--profile", help="browser profile name or path, such as 'Profile 1'")
    login.add_argument(
        "--private-window",
        action="store_true",
        help="the copied headers come from a private window that is closed now, so renew them",
    )
    login.add_argument("--account", help="channel to use: number, @handle or name")

    commands.add_parser("accounts", help="list Google accounts and brand channels")
    switch = commands.add_parser("switch", help="use another account or brand channel")
    switch.add_argument("account", nargs="?", help="number, @handle or name; asks if left out")

    status = commands.add_parser("status", help="show the login and check that it works")
    status.add_argument("--json", action="store_true")
    logout = commands.add_parser("logout", help="delete the saved login from this computer")
    logout.add_argument("--yes", action="store_true", help="do not ask")

    add = commands.add_parser("install", help="connect AI apps to this server")
    add.add_argument("clients", nargs="*", metavar="client", help=", ".join(CLIENTS))
    add.add_argument("--print", action="store_true", dest="show", help="only print the config")
    commands.add_parser("doctor", help="check everything this server depends on")
    return parser


def _interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _ask(question: str) -> str:
    try:
        return input(question).strip()
    except EOFError:
        raise MusicAssistantError("Cancelled.") from None


def _choose(title: str, options: Sequence[str], default: int = 1) -> int:
    print(title)
    for number, option in enumerate(options, 1):
        print(f"  {number}. {option}")
    while True:
        answer = _ask(f"Number [{default}]: ") or str(default)
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return int(answer) - 1
        print(f"Enter a number from 1 to {len(options)}.")


def _pick_channel(channels: list[Channel], wanted: str | None, previous: Channel | None) -> Channel:
    if wanted:
        return find_channel(channels, wanted)
    usable = [channel for channel in channels if not channel.disabled]
    if not usable:
        raise MusicAssistantError("None of the accounts can use YouTube Music.")
    if len(usable) == 1:
        return usable[0]
    fallback = previous or usable[0]
    if not _interactive():
        print("Several channels are available; each has its own library:")
        for number, channel in enumerate(channels, 1):
            print(f"  {number}. {channel.label()}")
        print(f"Using {fallback.name}. Change it with: {command_text('switch')} NUMBER")
        return fallback
    labels = [channel.label() for channel in usable]
    title = "\nWhich channel should be used? Each has its own library and playlists."
    return usable[_choose(title, labels, usable.index(fallback) + 1)]


def _window_headers(settings: Settings) -> dict[str, str]:
    if not _interactive():
        raise MusicAssistantError("The sign-in window has to be started in a terminal.")

    def wait() -> None:
        print(
            "\nA separate browser window opens. Sign in to Google there and wait until YouTube\n"
            "Music has loaded. Then come back here. Do not close or sign out in that window."
        )
        _ask("Press Enter when YouTube Music shows your account: ")
        print("Closing the window and saving the login...")

    return sign_in(settings, wait)


def _browser_headers(browser: str | None, profile: str | None) -> dict[str, str]:
    if not browser:
        found = auth.installed_browsers()
        if not _interactive() or not found:
            raise MusicAssistantError(
                "Say where to log in from, for example: "
                f"{command_text('login', '--browser', 'chrome')}\n\n"
                + HEADERS_HELP.format(command=command_text("login", "--stdin"))
            )
        title = "Which browser is signed in to music.youtube.com?"
        browser = found[_choose(title, [name.capitalize() for name in found])]
    print(f"Reading the YouTube login from {browser.capitalize()}. It stays on this computer.")
    if sys.platform == "darwin" and browser not in {"firefox", "safari"}:
        print("macOS may ask for your password to unlock the browser's cookies.")
    return auth.headers_from_browser(browser, profile)


def login(args: argparse.Namespace, settings: Settings) -> None:
    if args.private_window and not (args.stdin or args.headers_file):
        raise MusicAssistantError("--private-window only applies to copied headers.")
    if args.profile and not args.browser:
        raise MusicAssistantError("--profile only applies to logging in from a browser.")
    source: Source = "own" if args.private_window else "shared"
    if args.stdin:
        headers = auth.headers_from_text(sys.stdin.read())
    elif args.headers_file:
        try:
            with open(os.path.expanduser(args.headers_file), encoding="utf-8") as file:
                headers = auth.headers_from_text(file.read())
        except (OSError, UnicodeDecodeError) as exc:
            raise MusicAssistantError("The headers file could not be read.") from exc
    else:
        window = args.window
        if not window and not args.browser and _interactive() and find_browser():
            options = [
                "In a separate sign-in window (recommended: stays logged in)",
                "Copy it from a browser that is already signed in (ends within hours)",
            ]
            window = _choose("How do you want to log in?", options) == 0
        if window:
            source = "own"
            headers = _window_headers(settings)
        else:
            headers = _browser_headers(args.browser, args.profile)

    # Prove the login works before touching the one that is already saved.
    client, api = client_for_headers(settings, headers)
    authuser = headers["x-goog-authuser"]
    channels = client._run("login", lambda: fetch_channels(api, authuser), retry=False)
    previous = find_previous(channels, settings.load_selection(authuser))
    channel = _pick_channel(channels, args.account, previous)
    client.select(channel, headers)
    client.login.save(headers, source)
    print(f"\nLogged in. Using {channel.label()}.")
    if client.login.device_bound():
        print("Warning: " + BOUND_NOTE)
    elif source == "shared":
        print(
            "This copy stops working within hours if that browser stays signed in. To stay "
            f"logged in, use: {command_text('login', '--window')}"
        )
    if not channel.has_channel:
        print(
            "It has no YouTube channel yet, so likes and playlists may not work until one exists."
        )
    if settings.user_id:
        print("Note: YTM_ASSISTANT_USER_ID is set and overrides this choice.")


def accounts(settings: Settings) -> None:
    client = YtMusicClient(settings)
    active = client.selection()
    for number, channel in enumerate(client.channels(), 1):
        print(f"{'*' if channel.matches(active) else ' '} {number}. {channel.label()}")


def switch(args: argparse.Namespace, settings: Settings) -> None:
    client = YtMusicClient(settings)
    wanted = args.account
    if not wanted:
        if not _interactive():
            raise MusicAssistantError("Say which channel to use. See: " + command_text("accounts"))
        active, channels = client.selection(), client.channels()
        current = next((i for i, c in enumerate(channels, 1) if c.matches(active)), 1)
        labels = [channel.label() for channel in channels]
        wanted = str(_choose("Which channel should be used?", labels, current) + 1)
    result = client.switch_account(wanted)
    print(f"Now using {result['switched_to']} ({result['type']}).")
    if result.get("note"):
        print(result["note"])


def status(args: argparse.Namespace, settings: Settings) -> int:
    result = YtMusicClient(settings).auth_status(validate=True)
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    elif result.get("validated"):
        account = result["account"]
        handle = f" {account['channelHandle']}" if account.get("channelHandle") else ""
        print(f"Logged in as {account.get('accountName')}{handle} ({result['channel_type']}).")
    else:
        print(result["message"])
        if result.get("check"):
            print("YouTube's answer: " + json.dumps(result["check"], ensure_ascii=False))
        if result.get("next_step"):
            print(result["next_step"])
    if session := result.get("session"):
        details = [f"{key.replace('_', ' ')}: {value}" for key, value in session.items()]
        print("Session: " + "; ".join(details))
    return 0 if result.get("validated") else 1


def logout(args: argparse.Namespace, settings: Settings) -> None:
    if not args.yes:
        if not _interactive():
            raise MusicAssistantError("Add --yes to delete the saved login.")
        if _ask("Delete the saved YouTube Music login from this computer? [y/N] ").lower() != "y":
            print("Nothing was deleted.")
            return
    removed = auth.delete_login(settings)
    print("The saved login was deleted." if removed else "There was no saved login.")
    if removed:
        print("Your browser stays signed in. To end that session too, sign out there.")


def add_clients(args: argparse.Namespace) -> int:
    if args.show:
        print(json.dumps({"mcpServers": {NAME: server_entry()}}, indent=2))
        return 0
    keys = args.clients
    if not keys:
        found = [key for key, client in CLIENTS.items() if client.installed()]
        if not found:
            raise MusicAssistantError(
                "No supported app was found. Add this to your app's MCP settings:\n"
                + json.dumps({"mcpServers": {NAME: server_entry()}}, indent=2)
            )
        if not _interactive():
            raise MusicAssistantError(f"Say which app to connect. Found: {', '.join(found)}.")
        for number, key in enumerate(found, 1):
            print(f"  {number}. {CLIENTS[key].title}")
        answer = _ask("Connect which apps? Numbers, or Enter for all, or 'none': ")
        if answer.lower() in {"none", "n", "no"}:
            return 0
        if answer:
            numbers = answer.replace(",", " ").split()
            if not all(n.isdigit() and 1 <= int(n) <= len(found) for n in numbers):
                raise MusicAssistantError("Those are not numbers from the list.")
            keys = [found[int(n) - 1] for n in dict.fromkeys(numbers)]
        else:
            keys = found
    failed = False
    for key in keys:
        try:
            print(install(key))
        except (MusicAssistantError, OSError) as exc:
            failed = True
            print(f"{key}: {exc}", file=sys.stderr)
    return int(failed)


def setup(settings: Settings) -> int:
    if not _interactive():
        raise MusicAssistantError("setup asks questions, so run it in a terminal.")
    parser = build_parser()
    works = settings.auth_file.exists() and YtMusicClient(settings).auth_status().get("validated")
    if works:
        print("You are already logged in.")
    if not works or _ask("Log in again? [y/N] ").lower() == "y":
        login(parser.parse_args(["login"]), settings)
    print("\nConnecting your AI apps:")
    code = add_clients(parser.parse_args(["install"]))
    print()
    doctor(settings)
    return code


def doctor(settings: Settings) -> int:
    from youtube_music_assistant.player import supported
    from youtube_music_assistant.streams import javascript_runtimes

    problems = 0

    def report(ok: bool, label: str, detail: str, required: bool = True) -> None:
        nonlocal problems
        problems += not ok and required
        print(f"{'ok     ' if ok else 'PROBLEM' if required else 'note   '} {label}: {detail}")

    versions = ", ".join(f"{n} {metadata.version(n)}" for n in ("mcp", "ytmusicapi", "yt-dlp"))
    report(True, "Version", f"{__version__} ({versions})")
    client = YtMusicClient(settings)
    try:
        client.search("test", limit=1)
        report(True, "YouTube Music", "reachable")
    except MusicAssistantError as exc:
        report(False, "YouTube Music", str(exc))
    try:
        result = client.auth_status(validate=True)
        if result.get("validated"):
            name = result["account"].get("accountName")
            report(True, "Login", f"{name} ({result['channel_type']})")
        else:
            expired = result["authenticated"]
            why = (result.get("check") or {}).get("reason", "")
            report(False, "Login", f"{result['message']} {why}".strip(), required=expired)
        if result.get("auth_file_private") is False:
            report(False, "Login file", f"other users can read it: chmod 600 {settings.auth_file}")
    except MusicAssistantError as exc:
        report(False, "Login", str(exc))
    problem = supported()
    report(not problem, "Playback", problem or "mpv found", required=False)
    runtimes = ", ".join(javascript_runtimes())
    hint = "none found. Some songs will not play; install Deno or Node.js"
    report(bool(runtimes), "JavaScript runtime", runtimes or hint, required=False)
    print(f"        Data folder: {settings.data_dir}")
    return int(problems > 0)


def serve(args: argparse.Namespace) -> None:
    from youtube_music_assistant.server import create_server

    toolsets = args.toolsets or os.environ.get("YTM_ASSISTANT_TOOLSETS")
    read_only = args.read_only or os.environ.get("YTM_ASSISTANT_READ_ONLY", "").lower() in {
        "1", "true", "yes",
    }  # fmt: skip
    names = [name.strip() for name in toolsets.split(",") if name.strip()] if toolsets else None
    try:
        server = create_server(toolsets=names, read_only=read_only)
    except ValueError as exc:
        raise MusicAssistantError(str(exc)) from None
    if getattr(args, "transport", "stdio") == "http":
        from youtube_music_assistant.http import serve_http

        token = os.environ.get("YTM_ASSISTANT_HTTP_TOKEN") or None
        keep_alive(Settings.from_environment())
        print(f"Serving http://{args.host}:{args.port}/mcp", file=sys.stderr)
        serve_http(server, args.host, args.port, token)
        return
    keep_alive(Settings.from_environment())
    if sys.stdin.isatty():
        print(
            "This is an MCP server: an AI app starts it and talks to it.\n"
            f"To set everything up, run: {command_text('setup')}",
            file=sys.stderr,
        )
    server.run()


def main(argv: Sequence[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    settings = Settings.from_environment()
    code: int | None = 0
    try:
        match args.command:
            case None | "serve":
                serve(args)
            case "setup":
                code = setup(settings)
            case "login":
                login(args, settings)
            case "accounts":
                accounts(settings)
            case "switch":
                switch(args, settings)
            case "status":
                code = status(args, settings)
            case "logout":
                logout(args, settings)
            case "install":
                code = add_clients(args)
            case "doctor":
                code = doctor(settings)
    except MusicAssistantError as exc:
        with contextlib.suppress(OSError):
            print(f"Error: {exc}", file=sys.stderr)
        code = 1
    except KeyboardInterrupt:
        code = 130
    raise SystemExit(code)


if __name__ == "__main__":
    main()
