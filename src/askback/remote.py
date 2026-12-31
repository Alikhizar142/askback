"""Serve signed WhatsApp callbacks and a private, single-owner MCP endpoint."""
import os
import secrets

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

from .config import home
from .hook import handle
from .runner import handle as handle_runner


def load_token():
    path = home() / "mcp.token"
    if value := os.environ.get("ASKBACK_MCP_TOKEN"):
        token = value.strip().encode()
    elif path.exists():
        token = path.read_bytes().strip()
    else:
        raise SystemExit(f"Missing {path}. Run deploy/install.sh first.")
    if len(token) < 32 or not all(33 <= c <= 126 for c in token):
        raise SystemExit("Invalid MCP token")
    return token


def hook_app(store, wa):
    """Lets the Claude Code hook and the runner on your computer reach the store on this server."""
    async def app(scope, receive, send):
        try:
            data = await Request(scope, receive).json()
            if scope["path"] == "/runner":
                reply = await run_in_threadpool(handle_runner, store, wa, data)
            else:
                reply = await run_in_threadpool(handle, store, wa, data["event"], data["session"], data["project"])
            response = JSONResponse(reply)
        except (ValueError, KeyError, TypeError, AttributeError):
            response = Response(status_code=400)
        await response(scope, receive, send)

    return app


def gateway(webhook, mcp, token, hook=None):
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
        if scope["path"] == "/":
            response = HTMLResponse(
                "<!doctype html><title>Askback</title>"
                "<main><h1>Askback is running</h1>"
                "<p>WhatsApp webhook: <code>/webhook</code></p>"
                "<p>MCP endpoint: <code>/mcp</code></p></main>"
            )
        elif scope["path"] == "/mcp" and scope["method"] == "GET":
            response = HTMLResponse(
                "<!doctype html><title>Askback MCP</title>"
                "<main><h1>Askback MCP endpoint</h1>"
                "<p>This endpoint is for MCP clients and requires a Bearer token.</p>"
                "<p>Connect this URL in a server-side MCP client:</p>"
                "<code>/mcp</code></main>"
            )
        elif scope["path"] != "/mcp" and not (hook and scope["path"] in ("/hook", "/runner") and scope["method"] == "POST"):
            response = Response(status_code=404)
        elif "origin" in headers:
            # Only server-to-server clients are supported.
            response = Response(status_code=403)
        elif len(auth) != 1 or not secrets.compare_digest(auth[0].encode("latin1"), expected):
            response = Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
        else:
            return await (mcp if scope["path"] == "/mcp" else hook)(scope, receive, send)
        await response(scope, receive, send)

    return app


def create_remote(cfg, store, wa):
    from .server import build
    from .webhook import create_app

    token = load_token()
    mcp = build(cfg, store, wa).streamable_http_app(stateless_http=True, json_response=True)
    return gateway(create_app(cfg, store, wa), mcp, token, hook_app(store, wa))


def create_serverless():
    """The same gateway for hosts such as Vercel: settings from env vars, state in PostgreSQL."""
    from mcp.server.transport_security import TransportSecuritySettings

    from .config import Config
    from .server import build
    from .store import PostgresStore
    from .webhook import create_app
    from .whatsapp import WhatsApp

    url = os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit("askback: set DATABASE_URL to a PostgreSQL database")
    token, cfg, store = load_token(), Config.load(), PostgresStore(url)
    wa = WhatsApp(cfg, store)
    # Host checks protect localhost servers from browsers. Here the gateway needs a token and rejects Origin.
    mcp = build(cfg, store, wa, max_wait=240).streamable_http_app(
        stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    return gateway(create_app(cfg, store, wa, background=False), mcp, token, hook_app(store, wa))
