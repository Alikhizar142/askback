"""Claude Code hook: names each session, and delivers your messages when it starts or finishes."""
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .inbox import collect

EVENTS = ("SessionStart", "Stop", "SessionEnd")


def handle(store, wa, event, session, project) -> dict:
    """Runs where the store is: in this process, or on the server behind /hook."""
    if event not in EVENTS or not all(isinstance(v, str) and 0 < len(v) <= 300 for v in (session, project)):
        raise ValueError("bad hook request")
    if event == "SessionEnd":
        store.release(project, session)
        return {"agent_name": "", "messages": []}
    name = store.register(project, session)
    messages = collect(store, wa, name)
    state = "hook idle" if event == "Stop" and not messages else "checked in"
    store.heartbeat({name: dict(id=session, provider="claude", project=project,
                                state=state, task=messages[-1]["text"] if messages else "")})
    return {"agent_name": name, "messages": messages}


def output(event, reply) -> dict | None:
    """What Claude Code should do with the reply."""
    name = reply["agent_name"]
    text = "\n\n".join(f"[{m['sent_at']}] {m['text']}" for m in reply["messages"])
    if text:
        text = f"Your user sent you this on WhatsApp:\n\n{text}"
    if event == "SessionStart":
        intro = f'Your Askback name is "{name}". Use it as agent_name in every askback tool call.'
        return {"hookSpecificOutput": {"hookEventName": event,
                                       "additionalContext": f"{intro}\n\n{text}".strip()}}
    if event == "Stop" and text:
        return {"decision": "block", "reason": f'{text}\n\n(Your Askback name is "{name}".)'}
    return None


def ask_server(url, token: bytes, payload, path="/hook") -> dict:
    parts = urlsplit(url)
    if parts.scheme != "https" and parts.hostname not in ("127.0.0.1", "localhost"):
        raise SystemExit("askback: --url must start with https://, because it carries your token")
    try:
        r = httpx.post(f"{parts.scheme}://{parts.netloc}{path}", json=payload, timeout=12,
                       headers={"Authorization": f"Bearer {token.decode()}"})
        r.raise_for_status()
        return r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise SystemExit(f"askback: could not reach the server ({type(e).__name__})") from None


def run(url=None):
    if os.environ.get("ASKBACK_RUNNER"):
        return  # askback runner names this session and delivers its messages
    data = json.load(sys.stdin)
    event = data.get("hook_event_name")
    if event not in EVENTS:
        return
    folder = os.environ.get("CLAUDE_PROJECT_DIR") or data.get("cwd") or ""
    payload = {"event": event, "session": data["session_id"], "project": Path(folder).name or "agent"}
    if url:
        from .remote import load_token
        reply = ask_server(url, load_token(), payload)
    else:
        from .config import Config
        from .store import open_store
        from .whatsapp import WhatsApp
        cfg, store = Config.load(), open_store()
        reply = handle(store, WhatsApp(cfg, store), **payload)
    if out := output(event, reply):
        print(json.dumps(out))
