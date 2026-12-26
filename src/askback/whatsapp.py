"""Sending through the official WhatsApp Cloud API."""
import time

import httpx

from .config import Config
from .store import Store

WINDOW = 24 * 3600 - 300  # 24-hour window, minus a safety margin
NUDGE_EVERY = 30 * 60
WINDOW_CLOSED = 131047  # Meta: more than 24 hours since the user's last message


class SendError(Exception):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def clip(text, n):
    return text if len(text) <= n else text[: n - 1] + "…"


def payloads(q) -> list[dict]:
    """Turn a stored question into messages. Answers attach to the last one."""
    tag = f"*{q['agent']}* · {q['id']}"
    if q["kind"] == "notice":
        return [text_msg(f"ℹ️ {tag}\n\n{q['body']}")]
    full, opts = f"❓ {tag}\n\n{q['body']}", q["options"]
    if not opts:
        return [text_msg(full + "\n\n_Reply to answer._")]
    buttons = len(opts) <= 3 and all(len(o) <= 20 for o in opts)
    if not buttons:
        full += "\n\n" + "\n".join(f"{i}. {o}" for i, o in enumerate(opts, 1))
    out, body = [], full
    if len(full) > 1024:  # interactive bodies are short, so send the long text first
        out.append(text_msg(full))
        body = f"{tag}\n\nYour answer to the question above:"
    ids = [f"ab:{q['id']}:{i}" for i in range(len(opts))]
    if buttons:
        inter = {"type": "button", "body": {"text": body}, "action": {"buttons": [
            {"type": "reply", "reply": {"id": i, "title": o}} for i, o in zip(ids, opts)]}}
    else:
        inter = {"type": "list", "body": {"text": body}, "action": {"button": "Choose", "sections": [
            {"title": "Options", "rows": [
                {"id": i, "title": clip(f"{n}. {o}", 24), "description": clip(o, 72)}
                for n, (i, o) in enumerate(zip(ids, opts), 1)]}]}}
    return out + [{"type": "interactive", "interactive": inter}]


def text_msg(body):
    return {"type": "text", "text": {"body": body, "preview_url": False}}


class WhatsApp:
    def __init__(self, cfg: Config, store: Store):
        self.cfg, self.store = cfg, store

    def _call(self, method, path, body=None) -> dict:
        url = f"{self.cfg.api_base}/{self.cfg.api_version}/{path}"
        try:
            r = httpx.request(method, url, json=body, timeout=20,
                              headers={"Authorization": f"Bearer {self.cfg.access_token}"})
        except httpx.HTTPError as e:
            raise SendError(f"could not reach WhatsApp ({type(e).__name__})") from None
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code >= 400:
            err = data.get("error", {})
            raise SendError(f"WhatsApp error {err.get('code', r.status_code)}: "
                            f"{err.get('message', 'unknown')}", err.get("code"))
        return data

    def send(self, payload) -> str:
        data = self._call("POST", f"{self.cfg.phone_number_id}/messages", {
            "messaging_product": "whatsapp", "recipient_type": "individual",
            "to": self.cfg.owner, **payload})
        try:
            return data["messages"][0]["id"]
        except (KeyError, IndexError):
            raise SendError("unexpected response from WhatsApp") from None

    def mark_read(self, message_id):
        """Blue ticks confirm receipt without using up a message."""
        self._call("POST", f"{self.cfg.phone_number_id}/messages", {
            "messaging_product": "whatsapp", "status": "read", "message_id": message_id})

    def check(self) -> dict:
        return self._call("GET", f"{self.cfg.phone_number_id}?fields=display_phone_number,verified_name")

    def window_open(self) -> bool:
        return time.time() - self.store.get_meta("last_inbound") < WINDOW

    def dispatch(self, q):
        """Send now, or keep it queued and nudge the owner to reopen the window."""
        if not self.window_open():
            return self.nudge(q)
        if not self.store.claim(q["id"]):
            return
        try:
            for p in payloads(q):
                wamid = self.send(p)
            self.store.mark_sent(q["id"], wamid)
        except SendError as e:
            if e.code == WINDOW_CLOSED:
                self.window_lost(q)
            else:
                self.store.fail(q["id"], str(e))

    def window_lost(self, q):
        self.store.set_meta("last_inbound", 0)
        self.store.requeue(q["id"])
        self.nudge(q)

    def nudge(self, q):
        if not self.store.claim_nudge(NUDGE_EVERY):
            return
        try:
            self.send({"type": "template", "template": {
                "name": self.cfg.template_name, "language": {"code": self.cfg.template_lang}}})
        except SendError as e:
            self.store.set_meta("nudge", 0)
            self.store.fail(q["id"], f"could not send the reopen template: {e}")

    def flush(self):
        for q in self.store.queued():
            self.dispatch(q)
