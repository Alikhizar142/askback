"""Serve signed WhatsApp callbacks and a private, single-owner MCP endpoint."""
import secrets

from starlette.datastructures import Headers
from starlette.responses import Response

from .config import home


def load_token():
    path = home() / "mcp.token"
    if not path.exists():
        raise SystemExit(f"Missing {path}. Run deploy/install.sh first.")
    token = path.read_bytes().strip()
    if len(token) < 32 or not all(33 <= c <= 126 for c in token):
        raise SystemExit("Invalid MCP token")
    return token


def gateway(webhook, mcp, token):
    expected = b"Bearer " + token

    async def app(scope, receive, send):
        # The SDK owns the session manager lifespan. The webhook has no startup hooks.
        if scope["type"] == "lifespan":
            return await mcp(scope, receive, send)
        if scope["type"] == "websocket":
            return await send({"type": "websocket.close"})
        if scope["path"] == "/webhook":
            return await webhook(scope, receive, send)
        headers = Headers(scope=scope)
        auth = headers.getlist("authorization")
        if scope["path"] != "/mcp":
            response = Response(status_code=404)
        elif "origin" in headers:
            # Only server-to-server clients are supported.
            response = Response(status_code=403)
        elif len(auth) != 1 or not secrets.compare_digest(auth[0].encode("latin1"), expected):
            response = Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
        else:
            return await mcp(scope, receive, send)
        await response(scope, receive, send)

    return app


def create_remote(cfg, store, wa):
    from .server import build
    from .webhook import create_app

    token = load_token()
    mcp = build(cfg, store, wa).streamable_http_app(stateless_http=True, json_response=True)
    return gateway(create_app(cfg, store, wa), mcp, token)
