"""Needs a throwaway PostgreSQL database: set TEST_DATABASE_URL. Its askback tables are dropped."""
import os
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from starlette.testclient import TestClient

from askback.remote import create_serverless
from askback.store import PostgresStore

URL = os.environ.get("TEST_DATABASE_URL")
TOKEN = "b" * 43


@pytest.fixture
def pg():
    if not URL:
        pytest.skip("TEST_DATABASE_URL is not set")
    import psycopg
    with psycopg.connect(URL) as c:
        c.execute("DROP TABLE IF EXISTS questions, seen, meta, agents, inbox, activity, clients")
    return URL


def test_store(pg):
    with ThreadPoolExecutor(8) as pool:  # simultaneous cold starts
        store = list(pool.map(lambda _: PostgresStore(pg), range(8)))[0]
        now = time.time()
        store.set_meta("last_inbound", now)
        assert store.get_meta("last_inbound") == now
        qid = store.add("question", "A", "100% sure?", ["Yes", "No"], 60)
        assert sum(pool.map(lambda _: store.claim(qid), range(8))) == 1
        assert sum(pool.map(lambda _: store.claim_nudge(60), range(8))) == 1
        assert sum(pool.map(lambda _: store.first_time("m1"), range(8))) == 1
    store.mark_sent(qid, "w1")
    assert store.by_wamid("w1")["body"] == "100% sure?"
    assert store.answer(qid, "Yes", "Yes") and not store.answer(qid, "No", "No")
    late = store.add("question", "A", "Late?", [], -1)
    assert store.get(late)["status"] == "expired"


def test_gateway(pg, tmp_path, monkeypatch):
    from test_askback import ME, Env, Fake

    for key, value in {"HOME": str(tmp_path / "none"), "ACCESS_TOKEN": "tok", "APP_SECRET": "secret",
                       "PHONE_NUMBER_ID": "555", "OWNER": ME, "VERIFY_TOKEN": "verify", "MCP_TOKEN": TOKEN}.items():
        monkeypatch.setenv(f"ASKBACK_{key}", value)
    monkeypatch.setenv("DATABASE_URL", pg)
    monkeypatch.setattr("askback.whatsapp.WhatsApp", Fake)
    env = Env(tmp_path)
    env.store = PostgresStore(pg)
    env.open()
    with TestClient(create_serverless(), base_url="https://askback.vercel.app") as client:
        env.http = client

        def call(name, **arguments):
            r = client.post("/mcp", headers={"Authorization": f"Bearer {TOKEN}",
                                             "Accept": "application/json, text/event-stream"},
                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": name, "arguments": arguments}})
            assert r.status_code == 200, r.text
            return r.json()["result"]["structuredContent"]

        assert client.post("/mcp").status_code == 401
        q = call("ask_human", question="Where?", options=["Staging", "Production"], wait_seconds=0)
        assert q["status"] == "waiting"
        assert env.say("2") == 200
        assert call("wait_for_answer", question_id=q["question_id"], wait_seconds=0)["answer"] == "2"
        assert env.store.get(q["question_id"])["selected"] == "Production"
        hook = {"event": "SessionStart", "session": "s1", "project": "Shop"}
        assert client.post("/hook", json=hook).status_code == 401
        auth = {"Authorization": f"Bearer {TOKEN}"}
        assert client.post("/hook", json={"event": "x"}, headers=auth).status_code == 400
        assert client.post("/hook", json=hook, headers=auth).json() == {"agent_name": "shop", "messages": []}
        env.say("fix the login")
        got = client.post("/hook", json={**hook, "event": "Stop"}, headers=auth).json()
        assert [m["text"] for m in got["messages"]] == ["fix the login"]
        env.say("@shop and the tests")
        assert call("check_messages", agent_name="shop")["messages"][0]["text"] == "and the tests"
    assert not (tmp_path / "none").exists()  # nothing written to disk
