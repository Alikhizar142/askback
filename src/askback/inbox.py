"""Messages you send to an agent without being asked, and how each one finds its agent."""
import json
import logging
import time

from .store import ALIVE, Store, slug
from .whatsapp import SendError, clip, text_msg

log = logging.getLogger("askback")
ACTIVE = 10 * 60
RUNNER = "@runner"  # the runner's own inbox. No agent can have this name, because slug() removes the @.
PROVIDERS = {"claude": "Claude Code", "codex": "Codex"}
HELP = """/new your task: choose where to run it.
@name your message: write to an agent.
/stop name: end a session started with /new.
/agents: list the agents.
/status, /summary, /pending: sessions and questions.
/new claude task or /new codex task: skip the picker.
/new @name task: assign to a connected agent.
/pause name, /resume name, /logs name, /diff name
@all, @claude, @codex: broadcast to recent agents.
/digest on or /digest off: batch successful results."""


def ago(at) -> str:
    seconds = time.time() - at
    if seconds > ALIVE:
        return "closed"
    if seconds < ACTIVE:
        return "active"
    minutes = int(seconds // 60)
    return f"last checked {f'{minutes // 60} h' if minutes >= 60 else f'{minutes} min'} ago"


def list_agents(store: Store) -> str:
    agents = store.agents()[:20]
    if not agents:
        return "No agent has checked for messages yet."
    lines = []
    for a in agents:
        n = store.unread(a["name"])
        lines.append(f"• @{a['name']}: {ago(a['seen_at'])}{f', {n} unread' if n else ''}")
    return "\n".join(lines) + "\n\nStart a message with @name to send it to that agent."


def receipt(store: Store, name) -> str:
    seen = next((a["seen_at"] for a in store.agents() if a["name"] == name), None)
    if seen is None:
        return f"Saved for {name}, but it has never checked for messages, so it may not see this."
    state = ago(seen)
    if state == "active":
        return f"Sent to {name}."
    if state == "closed":
        return f"Saved for {name}. It's closed, so it will see this when it next starts."
    return f"Sent to {name}. It {state}, so it may take a while."


def new_task(store, text, wamid):
    parts = text.split(None, 2)
    if len(parts) == 1:
        return "Send /new followed by your task, then choose who should handle it."
    key = parts[1].lower()
    if key in PROVIDERS or key.startswith("@"):
        if len(parts) < 3:
            return f"Add your task after /new {parts[1]}."
        if key in PROVIDERS:
            if not store.get_meta("picker") and time.time() - store.get_meta("runner") <= 90:
                return "Update the runner before starting a new session."
            return to_runner(store, text, wamid)
        name = key[1:]
        if name not in {a["name"] for a in store.live_agents()}:
            return "Choose a connected agent from /status."
        return send_to(store, name, parts[2], wamid)
    task = text.split(None, 1)[1]
    agents = [{"name": a["name"], "session": a["session"], "provider": a["provider"] or "MCP"}
              for a in store.dashboard()]
    data = {"task": task, "agents": agents}
    mid = store.put(json.dumps(data), wamid, choosing=True)
    return task_menu(mid, data, 0)


def task_menu(mid, data, offset):
    # WhatsApp allows ten rows total. Preserve the original order across pages.
    sections = [{"title": "Start a new session", "rows": [
        {"id": f"new:{mid}:{key}", "title": label} for key, label in PROVIDERS.items()]}]
    agents = data["agents"]
    rows = [{"id": f"new:{mid}:agent{i}", "title": "@" + a["name"], "description": a["provider"]}
            for i, a in enumerate(agents[offset:offset + 7], offset)]
    if len(agents) > 7:
        next_offset = offset + 7 if offset + 7 < len(agents) else 0
        rows.append({"id": f"new:{mid}:page{next_offset}", "title": "More agents" if next_offset else "First page"})
    if rows:
        sections.append({"title": "Use an existing session", "rows": rows})
    return {"type": "interactive", "interactive": {
        "type": "list", "body": {"text": f"Who should handle this task?\n\n{clip(data['task'], 650)}"},
        "action": {"button": "Choose an assistant", "sections": sections}}}


def select_provider(store, mid, key):
    expired = "That choice expired or was already used."
    message = store.message(mid)
    if not message or message["status"] != "choosing" or time.time() - message["created"] >= 900:
        return expired
    data = json.loads(message["body"])
    if key in PROVIDERS:
        if time.time() - store.get_meta("runner") > 90 or not store.get_meta("picker"):
            return "Runner unavailable. Reconnect or choose an existing agent within 15 minutes."
        if not store.choose_provider(mid, RUNNER, f"/new {key} {data['task']}"):
            return expired
        return f"Queued for {PROVIDERS[key]}."
    for index, agent in enumerate(data["agents"]):
        if key == f"page{index}" and index % 7 == 0:
            return task_menu(mid, data, index)
        if key == f"agent{index}":
            name = agent["name"]
            if store.choose_provider(mid, name, data["task"], agent["session"]):
                return f"Queued for @{name}. It will get the task on its next check-in."
            return "Session changed or choice already used. Check /status."
    return "Unknown assistant."


def to_runner(store: Store, text, wamid) -> str | None:
    """The runner replies itself. Nothing is saved while it's off, so an old task can't start hours later."""
    if time.time() - store.get_meta("runner") > 90:
        return "Your computer isn't connected, so I didn't do that. Is it on, with askback runner running?"
    store.put(text, wamid, RUNNER)


def send_to(store: Store, name, text, wamid) -> str:
    store.put(text, wamid, name)
    return receipt(store, name)


def mentioned(store: Store, text, wamid) -> str:
    """"@shop fix the login" goes to shop."""
    first, *rest = text[1:].split(None, 1) or [""]
    name = slug(first)
    if first.lower() in ("all", "codex", "claude") and name not in {a["name"] for a in store.agents()}:
        return broadcast(store, name, rest[0] if rest else "", wamid)
    if name not in {a["name"] for a in store.agents()}:
        return f"There's no agent called {clip(first, 20) or '@'}, so I didn't send that.\n\n{list_agents(store)}"
    if not rest:
        return f"Add your message after the name, for example: @{name} run the tests"
    return send_to(store, name, rest[0], wamid)


def route(store: Store, text, wamid) -> str | dict | None:
    """A message with no name and no question to answer."""
    if not text:
        return None
    live = store.live_agents()[:10]
    if not live:
        return ("No agent is checking for messages right now, so I didn't send that. "
                "Start with @name to leave a message, send /agents to see the names, or start a session with /new and a task.")
    if len(live) == 1:
        return send_to(store, live[0]["name"], text, wamid)
    mid = store.put(text, wamid)
    body = {"text": f"Who is this for?\n\n“{clip(text, 200)}”"}
    rows = [{"id": f"to:{mid}:{a['name']}", "title": a["name"]} for a in live]
    if len(rows) <= 3:
        inter = {"type": "button", "body": body,
                 "action": {"buttons": [{"type": "reply", "reply": r} for r in rows]}}
    else:
        rows = [{**r, "description": ago(a["seen_at"])} for r, a in zip(rows, live)]
        inter = {"type": "list", "body": body,
                 "action": {"button": "Choose", "sections": [{"title": "Agents", "rows": rows}]}}
    return {"type": "interactive", "interactive": inter}


def pick(store: Store, mid, name) -> str:
    """You tapped an agent for a held message. The first tap wins."""
    if store.assign(mid, name):
        return receipt(store, name)
    message = store.message(mid)
    return f"That message already went to {message['agent']}." if message else "I can't find that message any more."


def collect(store: Store, wa, name) -> list[dict]:
    """Give an agent its unread messages, and tell you it has them."""
    messages = store.take(name)
    for m in messages:
        try:
            wa.send({**text_msg(f"{name} has read this."), "context": {"message_id": m["wamid"]}})
        except SendError as e:
            log.warning("no read receipt: %s", e)
    return [{"text": m["body"], "sent_at": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(m["created"]))}
            for m in messages]


def dashboard(store, command):
    questions = store.open_questions()
    if command == "/pending":
        lines = [f"{q['id']} @{slug(q['agent'])} · {clip(q['body'], 150)}" for q in questions]
        return clip("\n".join(lines), 3500) if lines else "No pending questions."
    waiting = {slug(q["agent"]) for q in questions}
    agents = store.dashboard()
    lines = [f"Askback · {len(agents)} sessions · {len(questions)} pending"]
    for a in agents:
        state = a["state"] or ago(a["seen_at"])
        age = int(time.time() - (a["updated"] or a["seen_at"]))
        if state == "hook idle":
            state = "idle (hook)"
        if state in ("working", "idle", "paused", "failed", "interrupted") and age > 90:
            state = "last seen"
        if a["name"] in waiting:
            state = "waiting"
        lines.append(f"@{a['name']} · {a['provider'] or 'MCP'} · {state} · {age}s ago")
        if command == "/status" and a["project"]:
            lines.append(f"  {a['project']}  {a['task']}")
    return clip("\n".join(lines), 3500)


def broadcast(store, target, body, wamid):
    if not body:
        return f"Add a message after @{target}."
    names = [a["name"] for a in store.dashboard()
             if (target == "all" or a["provider"] == target)
             and (not a["updated"] or time.time() - a["updated"] <= 90
                  or a["state"] == "checked in" or a["state"] == "hook idle")]
    if not names:
        return "No matching sessions."
    for name in names:
        store.put(body, wamid, name)
    return clip("Queued for " + ", ".join("@" + n for n in names), 3500)
