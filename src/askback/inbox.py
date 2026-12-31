"""Messages you send to an agent without being asked, and how each one finds its agent."""
import logging
import time

from .store import ALIVE, Store, slug
from .whatsapp import SendError, clip, text_msg

log = logging.getLogger("askback")
ACTIVE = 10 * 60
RUNNER = "@runner"  # the runner's own inbox. No agent can have this name, because slug() removes the @.
HELP = """/new your task: start a session on your computer. Name an existing project to work in it, \
otherwise it gets a new folder.
@name your message: write to an agent.
/stop name: end a session started with /new.
/agents: list the agents."""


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
