# Security

Please report problems privately through
[GitHub security advisories](https://github.com/sh1vvy/youtube-music-assistant-mcp/security/advisories/new),
not in a public issue. Never include cookies, headers or your `browser.json`.

What this project protects:

- The saved login (`browser.json`) is readable by its owner only, and no tool returns it.
- Logging in is only possible from the command line, never through an AI assistant.
- Error messages are cleaned of cookies and tokens.
- The player listens on a socket that only you can access.
- HTTP mode is local by default, and refuses other addresses without a token.

If a login may have leaked, sign out of that browser session or remove the device at
<https://myaccount.google.com/device-activity>. That makes the cookies useless.
