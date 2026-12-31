"""Messages sent to agents without being asked. Runs on PostgreSQL too when TEST_DATABASE_URL is set."""
import io
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_askback import Env

from askback import hook
from askback.inbox import collect
from askback.store import ALIVE, PostgresStore, slug
from askback.webhook import create_app
from starlette.testclient import TestClient


@pytest.fixture(params=["sqlite", "postgres"])
def env(tmp_path, request):
    env = Env(tmp_path)
    if request.param == "postgres":
        url = os.environ.get("TEST_DATABASE_URL")
        if not url:
            pytest.skip("TEST_DATABASE_URL is not set")
        import psycopg
        with psycopg.connect(url) as c:
            c.execute("DROP TABLE IF EXISTS questions, seen, meta, agents, inbox, activity, clients")
        env.store = env.wa.store = PostgresStore(url)
        env.http = TestClient(create_app(env.cfg, env.store, env.wa))
    env.open()
    return env


def read(env, name):
    return [m["text"] for m in collect(env.store, env.wa, name)]


def age(env, name, seconds):
    with env.store.db() as c:
        c.execute("UPDATE agents SET seen_at=? WHERE name=?", (time.time() - seconds, name))


def test_only_agent_gets_it_once(env):
    env.store.touch("shop")
    env.say("fix the login", mid="wamid1")
    assert env.wa.texts()[-1] == "Sent to shop."
    assert read(env, "shop") == ["fix the login"]
    assert env.wa.sent[-1]["text"]["body"] == "shop has read this."
    assert env.wa.sent[-1]["context"] == {"message_id": "wamid1"}
    assert read(env, "shop") == []


def test_racing_checks_deliver_once(env):
    env.store.put("hello", "w", "shop")
    with ThreadPoolExecutor(8) as pool:
        assert sum(len(m) for m in pool.map(lambda _: env.store.take("shop"), range(8))) == 1


def test_ambiguous_message_asks_and_first_tap_wins(env):
    env.store.touch("shop"), env.store.touch("blog")
    env.say("fix the login")
    buttons = [b["reply"] for b in env.wa.sent[-1]["interactive"]["action"]["buttons"]]
    assert {b["title"] for b in buttons} == {"shop", "blog"}
    assert read(env, "shop") == read(env, "blog") == []
    ids = {b["title"]: b["id"] for b in buttons}
    env.say(tap=ids["blog"])
    env.say(tap=ids["shop"])
    assert "already went to blog" in env.wa.texts()[-1]
    assert read(env, "shop") == [] and read(env, "blog") == ["fix the login"]


def test_many_agents_use_a_list_within_whatsapp_limits(env):
    for i in range(12):
        env.store.touch(slug(f"a very long project name {i}")[:18] + str(i))
    env.say("x" * 4000)
    inter = env.wa.sent[-1]["interactive"]
    rows = inter["action"]["sections"][0]["rows"]
    assert len(rows) == 10 and all(len(r["title"]) <= 24 for r in rows) and len(inter["body"]["text"]) <= 1024


def test_mention_beats_a_pending_question(env):
    env.store.touch("shop"), env.store.touch("blog")
    q = env.ask(agent="blog")
    env.say("@Shop: fix\nthe login")
    assert read(env, "shop") == ["fix\nthe login"] and env.store.get(q)["status"] == "sent"
    env.say("yes")  # a plain message still answers the question
    assert env.store.get(q)["answer"] == "yes" and read(env, "blog") == []


def test_bad_mentions_are_not_delivered(env):
    env.store.touch("shop")
    for text, reply in (("@nope hi", "no agent called nope"), ("@", "no agent called"), ("@shop", "Add your message")):
        env.say(text)
        assert reply in env.wa.texts()[-1]
    assert read(env, "shop") == []


def test_swipe_reply_goes_to_the_sender(env):
    env.store.touch("shop"), env.store.touch("my-blog")
    n = env.store.add("notice", "My Blog", "Build finished", [], 600)
    env.wa.dispatch(env.store.get(n))
    env.say("now deploy", reply_to=env.store.get(n)["wamid"])
    text, = read(env, "my-blog")
    assert "Build finished" in text and text.endswith("now deploy")
    q = env.ask("Deploy?", agent="shop")
    env.say("yes")
    env.say("wait, stop", reply_to=env.store.get(q)["wamid"])
    text, = read(env, "shop")
    assert "already answered: yes" in text and text.endswith("wait, stop") and env.store.get(q)["answer"] == "yes"


def test_late_answer_to_expired_question_is_not_passed_on(env):
    env.store.touch("a")
    q = env.ask(ttl=600)
    wamid = env.store.get(q)["wamid"]
    with env.store.db() as c:
        c.execute("UPDATE questions SET expires=1 WHERE id=?", (q,))
    env.say("yes", reply_to=wamid)
    assert "expired" in env.wa.texts()[-1] and read(env, "a") == []


def test_no_agent_and_closed_agent(env):
    env.say("hi")
    assert "No agent is checking" in env.wa.texts()[-1]
    env.store.touch("shop")
    age(env, "shop", 3 * 3600)
    env.say("one")
    assert "last checked 3 h ago" in env.wa.texts()[-1]
    age(env, "shop", ALIVE + 60)
    env.say("two")
    assert "didn't send" in env.wa.texts()[-1]
    env.say("@shop three")
    assert "when it next starts" in env.wa.texts()[-1]
    env.say("/agents")
    assert "@shop: closed, 2 unread" in env.wa.texts()[-1]
    assert read(env, "shop") == ["one", "three"]


def test_strangers_and_redelivery(env):
    env.store.touch("shop")
    env.say("do bad things", sender="15550001111")
    env.say("@shop do bad things", secret="wrong")
    env.say("@shop once", mid="same")
    env.say("@shop once", mid="same")
    assert read(env, "shop") == ["once"]


def test_sessions_get_their_own_names(env):
    s = env.store
    assert s.register("Shop", "s1") == "shop" and s.register("Shop", "s2") == "shop-2"
    assert s.register("Shop", "s1") == "shop" and s.register("Shop", "s2") == "shop-2"
    env.say("@shop-2 later")
    s.release("Shop", "s2")
    assert read(env, "shop") == ["later"]  # not stranded
    s.release("Shop", "s1")
    assert s.live_agents() == [] and s.register("Shop", "s3") == "shop"
    age(env, "shop", ALIVE + 60)  # s3 crashed without saying goodbye
    assert s.register("Shop", "s4") == "shop"
    long = "a" * 40
    assert [slug(n) == n and len(n) <= 20 for n in (s.register(long, "x"), s.register(long, "y"))] == [True, True]


def test_hook_output(env, monkeypatch, capsys):
    monkeypatch.setattr("askback.config.Config.load", lambda: env.cfg)
    monkeypatch.setattr("askback.store.open_store", lambda: env.store)
    monkeypatch.setattr("askback.whatsapp.WhatsApp", lambda *a: env.wa)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/home/me/Shop")

    def fire(event):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
            {"hook_event_name": event, "session_id": "s1", "cwd": "/elsewhere"})))
        hook.run()
        out = capsys.readouterr().out
        return json.loads(out) if out else None

    assert '"shop"' in fire("SessionStart")["hookSpecificOutput"]["additionalContext"]
    assert fire("Stop") is None  # nothing to say, so Claude may stop
    env.say("run the tests")
    out = fire("Stop")
    assert out["decision"] == "block" and "run the tests" in out["reason"]
    assert fire("Stop") is None and fire("SessionEnd") is None and env.store.live_agents() == []


def test_hook_never_sends_the_token_unencrypted():
    with pytest.raises(SystemExit):
        hook.ask_server("http://example.org/mcp", b"token", {})
