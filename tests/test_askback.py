import hashlib
import hmac
import json
import time

import pytest
from starlette.testclient import TestClient

from askback.config import Config
from askback.store import Store
from askback.webhook import create_app
from askback.whatsapp import SendError, WhatsApp, payloads

ME = "923001234567"


class Fake(WhatsApp):
    def __init__(self, *a):
        super().__init__(*a)
        self.sent, self.error = [], None

    def _call(self, method, path, body=None):
        if self.error:
            raise self.error
        self.sent.append(body)
        return {"messages": [{"id": f"out{len(self.sent)}"}]}

    def texts(self):
        return [b["text"]["body"] for b in self.sent if b.get("type") == "text"]


class Env:
    def __init__(self, tmp):
        self.cfg = Config("tok", "secret", "555", ME, "verify")
        self.store = Store(tmp / "t.db")
        self.wa = Fake(self.cfg, self.store)
        self.http = TestClient(create_app(self.cfg, self.store, self.wa))
        self.n = 0

    def open(self):
        self.store.set_meta("last_inbound", time.time())

    def ask(self, body="Deploy?", options=(), agent="A", ttl=600):
        qid = self.store.add("question", agent, body, list(options), ttl)
        self.wa.dispatch(self.store.get(qid))
        return qid

    def post(self, value, secret="secret"):
        value = {"metadata": {"phone_number_id": "555"}, **value}
        raw = json.dumps({"entry": [{"changes": [{"field": "messages", "value": value}]}]}).encode()
        sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        return self.http.post("/webhook", content=raw, headers={"x-hub-signature-256": sig}).status_code

    def say(self, text=None, tap=None, reply_to=None, sender=ME, mid=None, secret="secret"):
        self.n += 1
        m = {"id": mid or f"in{self.n}", "from": sender, "timestamp": str(int(time.time()))}
        if tap:
            m |= {"type": "interactive", "interactive": {"type": "button_reply", "button_reply": {"id": tap}}}
        else:
            m |= {"type": "text", "text": {"body": text}}
        if reply_to:
            m["context"] = {"id": reply_to}
        return self.post({"messages": [m]}, secret)


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def test_button_answer(env):
    env.open()
    q = env.ask(options=["Yes", "No"])
    assert env.say(tap=f"ab:{q}:1") == 200
    assert env.store.get(q)["selected"] == "No"


def test_single_pending_takes_plain_text(env):
    env.open()
    q = env.ask()
    env.say("use staging")
    assert env.store.get(q)["answer"] == "use staging"


def test_two_agents_do_not_mix(env):
    env.open()
    a, b = env.ask(agent="A"), env.ask(agent="B")
    env.say("yes")
    assert {env.store.get(x)["status"] for x in (a, b)} == {"sent"}
    assert "Several agents" in env.wa.texts()[-1]
    env.say("for b", reply_to=env.store.get(b)["wamid"])
    assert env.store.get(b)["answer"] == "for b" and env.store.get(a)["status"] == "sent"


def test_code_prefix(env):
    env.open()
    a, b = env.ask(options=["Yes", "No"]), env.ask()
    env.say(f"{a} 2")
    assert env.store.get(a)["selected"] == "No" and env.store.get(b)["status"] == "sent"


def test_stranger_and_bad_signature_are_ignored(env):
    env.open()
    q = env.ask()
    env.say("yes", sender="15550001111")
    assert env.say("yes", secret="wrong") == 403
    assert env.store.get(q)["status"] == "sent"


def test_redelivered_message_counts_once(env):
    env.open()
    env.ask()
    env.say("one", mid="same")
    q2 = env.ask()
    env.say("one", mid="same")
    assert env.store.get(q2)["status"] == "sent"


def test_first_answer_wins(env):
    env.open()
    q = env.ask(options=["Yes", "No"])
    env.say(tap=f"ab:{q}:0")
    env.say(tap=f"ab:{q}:1")
    assert env.store.get(q)["answer"] == "Yes" and "already answered" in env.wa.texts()[-1]


def test_closed_window_nudges_once_then_flushes(env):
    a, b = env.ask(), env.ask()
    assert [m["type"] for m in env.wa.sent] == ["template"]
    env.say("hi")  # reopens the window, and must not count as an answer
    assert {env.store.get(x)["status"] for x in (a, b)} == {"sent"}


def test_expired_cannot_be_answered(env):
    env.open()
    q = env.ask(options=["Yes"], ttl=0.05)
    time.sleep(0.1)
    env.say(tap=f"ab:{q}:0")
    assert env.store.get(q)["status"] == "expired" and "expired" in env.wa.texts()[-1]


def test_send_failure_is_reported(env):
    env.open()
    env.wa.error = SendError("WhatsApp error 190: bad token", 190)
    q = env.store.get(env.ask())
    assert q["status"] == "failed" and "190" in q["error"]


def test_late_window_error_requeues(env):
    env.open()
    q = env.ask()
    env.post({"statuses": [{"id": env.store.get(q)["wamid"], "status": "failed", "errors": [{"code": 131047}]}]})
    assert env.store.get(q)["status"] == "queued" and env.wa.sent[-1]["type"] == "template"


def test_numeric_options_are_not_positions(env):
    env.open()
    q = env.ask(options=["3", "5", "1"])
    env.say("1")
    assert env.store.get(q)["selected"] == "1"


def test_verify(env):
    ok = {"hub.mode": "subscribe", "hub.verify_token": "verify", "hub.challenge": "42"}
    assert env.http.get("/webhook", params=ok).text == "42"
    assert env.http.get("/webhook", params={**ok, "hub.verify_token": "x"}).status_code == 403


def test_message_limits():
    q = dict(id="abcde", kind="question", agent="A", body="x" * 2500, options=["o" * 100 for _ in range(10)])
    text, menu = payloads(q)
    assert len(text["text"]["body"]) <= 4096 and len(menu["interactive"]["body"]["text"]) <= 1024
    for row in menu["interactive"]["action"]["sections"][0]["rows"]:
        assert len(row["title"]) <= 24 and len(row["description"]) <= 72
