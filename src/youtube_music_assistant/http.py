"""Optional HTTP transport for clients that connect to a URL."""

from __future__ import annotations

import hmac
import ipaddress
from typing import Any

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from youtube_music_assistant.errors import MusicAssistantError


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class RequireToken:
    """Reject requests without the right bearer token."""

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            given = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(given, self.expected):
                headers = [(b"content-type", b"text/plain"), (b"www-authenticate", b"Bearer")]
                await send({"type": "http.response.start", "status": 401, "headers": headers})
                await send({"type": "http.response.body", "body": b"Unauthorized"})
                return
        await self.app(scope, receive, send)


def build_app(server: MCPServer, host: str, token: str | None) -> Any:
    if not is_loopback(host) and not token:
        raise MusicAssistantError(
            "Anyone who can reach this address could control your library. Set "
            "YTM_ASSISTANT_HTTP_TOKEN to a long random value first, or use --host 127.0.0.1."
        )
    security = None  # loopback: the SDK checks Host and Origin by itself
    if not is_loopback(host):
        security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    app = server.streamable_http_app(host=host, transport_security=security)
    return RequireToken(app, token) if token else app


def serve_http(server: MCPServer, host: str, port: int, token: str | None) -> None:
    import uvicorn

    uvicorn.run(build_app(server, host, token), host=host, port=port, log_level="warning")
