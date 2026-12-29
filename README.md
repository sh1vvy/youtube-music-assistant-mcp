# YouTube Music Assistant MCP

<!-- mcp-name: io.github.sh1vvy/youtube-music-assistant-mcp -->

A YouTube Music [MCP server](https://modelcontextprotocol.io) with a built-in player. It lets an AI
assistant search YouTube Music, manage your library and playlists, and play music out loud on
your computer.

- **Plays music.** Songs, albums, playlists and radios play in the background through
  [mpv](https://mpv.io), with a real queue. No browser tab needed. (macOS and Linux)
- **Knows your channels.** Every Google account and brand channel in your login is listed, and
  you can switch between them by asking.
- **Simple login.** You sign in once in a normal browser window, and the server keeps that login
  alive. No API key, no Google Cloud project, no copying of headers.
- **Works with any local MCP client**, such as Claude, Codex, Cursor, VS Code, Windsurf and
  Gemini CLI.

> [!IMPORTANT]
> This is an unofficial project, not made or endorsed by Google or YouTube. It is also not
> related to [Music Assistant](https://www.music-assistant.io), the home media server. Please read
> [Good to know](#good-to-know) before you log in.

## Get started

You need [uv](https://docs.astral.sh/uv/getting-started/installation/). For playback also
install mpv (`brew install mpv`, or your Linux package manager) and
[Deno](https://deno.com) or Node.js.

```bash
uvx youtube-music-assistant-mcp setup
```

This logs you in, asks which channel to use, and connects the AI apps it finds. Restart the app
and try:

> Play something like Khruangbin, then queue my latest liked songs.

> Make a private playlist for a rainy Sunday from artists I follow.

> Switch to my band's channel and show its playlists.

Without a login you can still search, browse and play. Your library, playlists and ratings
need one.

### Connect an app yourself

`uvx youtube-music-assistant-mcp install cursor` connects one app. Supported names: `claude-code`,
`claude-desktop`, `codex`, `cursor`, `vscode`, `windsurf`, `gemini`.

For any other app, add this to its MCP settings:

```json
{
  "mcpServers": {
    "ytmusic": {
      "command": "uvx",
      "args": ["youtube-music-assistant-mcp"]
    }
  }
}
```

If a desktop app says it cannot find `uvx`, use the full path that
`uvx youtube-music-assistant-mcp install --print` shows.

Apps that only connect to a public web address, such as ChatGPT in the browser, cannot use a
local server like this one.

## Login and channels

| Command | What it does |
|---|---|
| `uvx youtube-music-assistant-mcp login` | Log in, or replace a login that has ended |
| `uvx youtube-music-assistant-mcp accounts` | List Google accounts and brand channels |
| `uvx youtube-music-assistant-mcp switch` | Use another account or channel |
| `uvx youtube-music-assistant-mcp status` | Check that the login works |
| `uvx youtube-music-assistant-mcp logout` | Delete the login from this computer |
| `uvx youtube-music-assistant-mcp doctor` | Check everything and explain what is missing |

**Choose the separate sign-in window** when `login` asks. It opens Firefox with an empty
profile, and you sign in as usual. The window is then closed and its profile deleted, so the
server is the only one using that session and can renew it.

Without Firefox it uses Chrome, Edge, Brave or Chromium. Google can tie a session to those
browsers, and then nobody else can renew it. `login` warns you if that happens.

The other ways copy a session your browser keeps using. YouTube replaces the keys of a session
every few minutes, so such a copy ends within hours:

- **Several browser profiles:** `login --browser chrome --profile "Profile 1"`.
- **macOS protects browser data.** Run the login in the Terminal app, not in a terminal inside
  another app, and choose Allow if macOS asks. Safari, and sometimes other browsers, also need
  Full Disk Access for Terminal (System Settings > Privacy & Security).
- **Chrome and Edge on Windows** do not let other programs read their cookies. Use Firefox.
- **No supported browser:** `login --help` explains how to use copied request headers instead.
  Take them from a private window, close it, and add `--private-window` so they are renewed.

Each channel has its own library. If a playlist seems to be missing, it is probably on another
channel. A login or channel change applies right away, without restarting your AI app.

## Tools

68 tools in 7 groups:

| Group | What it covers |
|---|---|
| `catalog` | Search, songs, albums, artists, discographies, playlists, lyrics, credits, related music, charts, moods, home, links |
| `podcasts` | Shows, episodes, saved podcasts |
| `account` | Login status, list and switch channels |
| `library` | Library, liked songs, history, like, save, follow, taste profile |
| `playlists` | Create, edit, add, remove, reorder, delete, collaborate |
| `uploads` | List, upload and delete your own files |
| `playback` | Play, pause, seek, skip, volume, repeat, queue |

Fewer tools make assistants faster and more accurate, so switch off what you do not need:

```bash
uvx youtube-music-assistant-mcp --toolsets catalog,playback
```

```bash
uvx youtube-music-assistant-mcp --read-only
```

Tools that change or delete something are marked as such, so your AI app can ask you first.
Deleting a playlist or an upload also needs an explicit confirmation.

## Settings

All optional, set as environment variables:

| Variable | Meaning |
|---|---|
| `YTM_ASSISTANT_TOOLSETS` | Same as `--toolsets` |
| `YTM_ASSISTANT_READ_ONLY` | `1` is the same as `--read-only` |
| `YTM_ASSISTANT_LANGUAGE` | Language of results, such as `de` (default `en`) |
| `YTM_ASSISTANT_LOCATION` | Two-letter country, such as `IN` (default: where you are) |
| `YTM_ASSISTANT_PLAYBACK_LOGIN` | `off` plays without your login, at lower quality |
| `YTM_ASSISTANT_DATA_DIR` | Where the login is stored |
| `YTM_ASSISTANT_USER_ID` | Always use the brand channel with this ID |
| `YTM_ASSISTANT_HTTP_TOKEN` | Password for the HTTP mode below |

**HTTP mode:** `uvx youtube-music-assistant-mcp serve --transport http` serves `http://127.0.0.1:8765/mcp`.
Any other `--host` requires `YTM_ASSISTANT_HTTP_TOKEN`, which clients send as a bearer token. Use
HTTPS in front of it: whoever has the token controls your library.

## Good to know

- **Your login is as sensitive as a password.** It is stored only on your computer, readable only
  by you, and sent only to Google. It is never shown to the assistant. Never paste cookies or
  headers into a chat.
- **Unofficial APIs.** This builds on [ytmusicapi](https://github.com/sigma67/ytmusicapi) and
  [yt-dlp](https://github.com/yt-dlp/yt-dlp), which use YouTube's internal interfaces. Google can
  break them at any time, may restrict accounts that use them, and YouTube's terms do not allow
  playing streams outside its own players. Whether you use it is your decision. A separate
  Google account lowers the risk.
- **Songs played here do not appear in your history** unless you ask the assistant to add them.
- **Phones and speakers cannot be controlled.** YouTube Music has no interface for that.
- **Windows** has everything except playback.
- **Something broke?** Update first: `uvx --refresh youtube-music-assistant-mcp doctor`.

## Development

```bash
git clone https://github.com/sh1vvy/youtube-music-assistant-mcp && cd youtube-music-assistant-mcp
```

```bash
uv venv && uv pip install -e '.[dev]' && uv run pytest && uv run ruff check .
```

**Checking that a login lasts** (needs a real account, so it is done by hand):

1. `youtube-music-assistant-mcp login --window`, then `status`: it says `source: own session`.
2. Leave an MCP client connected for 30 minutes. `status` now shows `last renewal: renewed`.
3. Quit the client and stop the player, so that nothing is running, and start the client again.
4. Run `status` again after a few hours and the next day. It still says `Logged in`. If not,
   `YouTube's answer` and `last renewal` say why.

Tests use fakes and never touch a real account. To release: raise `__version__`, update
`server.json`, `manifest.json` and [CHANGELOG.md](CHANGELOG.md), then push a `v*` tag.

Security problems: see [SECURITY.md](SECURITY.md). License: [MIT](LICENSE).
