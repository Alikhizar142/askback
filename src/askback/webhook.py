"""Receives your WhatsApp replies and matches each one to its question."""
import hashlib
import hmac
import json
import logging
import time

from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from .config import Config
from .inbox import HELP, broadcast, dashboard, list_agents, mentioned, new_task, pick, select_provider, route, send_to, to_runner
from .store import Store, slug
from .whatsapp import WINDOW_CLOSED, SendError, WhatsApp, clip, text_msg

log = logging.getLogger("askback")
MAX_BODY = 1_000_000


def match_option(text, options):
    t = text.strip().lower()
    for o in options:
        if t == o.lower():
            return o
    # "2" means the second option, unless the options are themselves numbers
    if t.isascii() and t.isdigit() and not any(o.strip().isdigit() for o in options):
        if 1 <= int(t) <= len(options):
            return options[int(t) - 1]
    return None


def handle_message(m, store: Store) -> str | dict | None:
    """Record one message from the owner. Returns a note or a payload to send back, if any."""
    kind = m.get("type")
    context = (m.get("context") or {}).get("id")
    if kind in ("interactive", "button"):
        inter = m.get("interactive") or {}
        ref = (inter.get(inter.get("type", "")) or {}).get("id") or (m.get("button") or {}).get("payload", "")
        parts = str(ref).split(":")
        if len(parts) == 3 and parts[0] == "new":
            return select_provider(store, parts[1], parts[2])
        if len(parts) == 3 and parts[0] == "to":
            return pick(store, parts[1], parts[2])
        if len(parts) != 3 or parts[0] != "ab" or not parts[2].isdigit():
            return None
        q, i = store.get(parts[1]), int(parts[2])
        if not q or i >= len(q["options"]):
            return "I can't find that question any more."
        return save(q, q["options"][i], q["options"][i], store)
    if kind != "text":
        if kind == "reaction":
            return None
        return "I can only read text and button replies, so please type your message."

    text = (m.get("text") or {}).get("body", "").strip()
    if text.lower() == "/agents":
        return list_agents(store)
    if text.lower() == "/help":
        return HELP
    command = text.lower().split(None, 1)[0] if text else ""
    if command == "/broadcast":
        parts = text.split(None, 2)
        if len(parts) != 3 or parts[1].lower() not in ("all", "claude", "codex"):
            return "Use /broadcast all, claude or codex followed by your message."
        return broadcast(store, parts[1].lower(), parts[2], m["id"])
    if command in ("/status", "/summary", "/pending"):
        return dashboard(store, command)
    if command == "/new":
        return new_task(store, text, m["id"])
    if command in ("/stop", "/pause", "/resume", "/logs", "/diff", "/digest"):
        return to_runner(store, text, m["id"])
    if text.startswith("@"):  # always a new message, never an answer
        return mentioned(store, text, m["id"])
    pending = store.open_questions()
    if context:
        q = store.by_wamid(context)
        if q and (q["kind"] == "notice" or q["status"] == "answered"):
            what = "update" if q["kind"] == "notice" else f"question (already answered: {clip(q['answer'], 100)})"
            return send_to(store, slug(q["agent"]), f'[Reply to your {what}: "{clip(q["body"], 200)}"]\n{text}', m["id"])
        if q:
            return save(q, text, match_option(text, q["options"]), store)
    first, _, rest = text.partition(" ")
    for q in pending:  # "k7m2p yes" answers question k7m2p
        if first.lower() == q["id"] and rest.strip():
            return save(q, rest.strip(), match_option(rest, q["options"]), store)
    if store.queued():  # this message only reopened the window
        return "The chat is open again, so waiting messages follow. To send an agent something new, start with @name."
    if not pending:
        return route(store, text, m["id"])
    if len(pending) == 1:
        return save(pending[0], text, match_option(text, pending[0]["options"]), store)
    lines = "\n".join(f"• {q['id']} ({q['agent']}): {clip(q['body'], 60)}" for q in pending[:10])
    return ("Several agents are waiting. Swipe right on the question to reply to it, "
            f"or start your message with its code:\n\n{lines}")


def save(q, text, selected, store):
    if store.answer(q["id"], text, selected):
        return None
    now = store.get(q["id"])
    if now["status"] == "answered":
        return f"Question {q['id']} was already answered: {clip(now['answer'], 100)}"
    return f"Question {q['id']} has expired, so your answer wasn't passed on."


def create_app(cfg: Config, store: Store, wa: WhatsApp, background: bool = True) -> Starlette:
    async def verify(request):
        p = request.query_params
        ok = p.get("hub.mode") == "subscribe" and hmac.compare_digest(
            p.get("hub.verify_token", "").encode(), cfg.verify_token.encode())
        return PlainTextResponse(p.get("hub.challenge", "")) if ok else Response(status_code=403)

    async def receive(request):
        raw = b""
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_BODY:
                return Response(status_code=413)
        want = "sha256=" + hmac.new(cfg.app_secret.encode(), raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(want.encode(), request.headers.get("x-hub-signature-256", "").encode()):
            return Response(status_code=403)
        try:
            values = [c["value"] for e in json.loads(raw)["entry"] for c in e["changes"]
                      if c.get("field") == "messages"]
        except (ValueError, KeyError, TypeError):
            return Response(status_code=400)
        todo = await run_in_threadpool(record, values)
        if not background:  # serverless hosts may freeze the process once we respond
            await run_in_threadpool(follow_up, todo)
            return Response(status_code=200)
        return Response(status_code=200, background=BackgroundTask(follow_up, todo))

    def record(values):
        todo = []
        for v in values:
            if (v.get("metadata") or {}).get("phone_number_id") != cfg.phone_number_id:
                continue
            for m in v.get("messages", []):
                if m.get("from") != cfg.owner:
                    log.warning("ignored a message that was not from the owner")
                    continue
                if not store.first_time(m["id"]):
                    continue
                # use WhatsApp's own time: a late redelivery must not fake an open window
                sent_at = min(float(m.get("timestamp", 0)), time.time())
                store.set_meta("last_inbound", max(sent_at, store.get_meta("last_inbound")))
                todo.append(("message", m["id"], handle_message(m, store)))
            for s in v.get("statuses", []):
                if s.get("status") == "failed":
                    err = (s.get("errors") or [{}])[0]
                    todo.append(("failed", s.get("id"), err))
        return todo

    def follow_up(todo):
        for what, wamid, info in todo:
            try:
                if what == "message":
                    wa.mark_read(wamid)
                    if info:
                        wa.send(text_msg(info) if isinstance(info, str) else info)
                elif q := store.by_wamid(wamid):
                    if info.get("code") == WINDOW_CLOSED:
                        wa.window_lost(q)
                    else:
                        store.fail(q["id"], f"WhatsApp error {info.get('code')}: {info.get('title', 'not delivered')}")
            except SendError as e:
                log.warning("%s", e)
        if any(t[0] == "message" for t in todo):
            wa.flush()

    return Starlette(routes=[
        Route("/webhook", verify, methods=["GET"]),
        Route("/webhook", receive, methods=["POST"])])
