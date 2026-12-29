import pytest
from starlette.responses import PlainTextResponse
from starlette.testclient import TestClient

from askback.remote import create_remote, gateway, load_token

TOKEN = "a" * 43
AUTH = {"Authorization": "Bearer " + TOKEN}


def test_access():
    client = TestClient(gateway(PlainTextResponse("callback"), PlainTextResponse("tools"), TOKEN.encode()))
    assert client.get("/webhook").text == "callback"
    assert client.get("/").status_code == 200
    assert "Askback is running" in client.get("/").text
    assert client.get("/mcp").status_code == 200
    assert "requires a Bearer token" in client.get("/mcp").text
    assert client.get("/other").status_code == 404
    assert client.post("/mcp").status_code == 401
    assert client.post("/mcp", headers={"Authorization": "Bearer bad"}).status_code == 401
    assert client.post("/mcp", headers={**AUTH, "Origin": "https://example.org"}).status_code == 403
    assert client.post("/mcp", headers=AUTH).text == "tools"


def test_token_required(tmp_path, monkeypatch):
    monkeypatch.setenv("ASKBACK_HOME", str(tmp_path))
    with pytest.raises(SystemExit):
        load_token()
    (tmp_path / "mcp.token").write_text("short")
    with pytest.raises(SystemExit):
        load_token()


def test_remote_tools(tmp_path, monkeypatch):
    from test_askback import Env

    monkeypatch.setenv("ASKBACK_HOME", str(tmp_path))
    (tmp_path / "mcp.token").write_text(TOKEN)
    env = Env(tmp_path)
    env.open()
    app = create_remote(env.cfg, env.store, env.wa)
    headers = {**AUTH, "Accept": "application/json, text/event-stream"}
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        env.http = client  # Send signed replies through the same gateway as MCP.
        assert client.post("/mcp").status_code == 401

        def rpc(method, params):
            response = client.post("/mcp", headers=headers, json={
                "jsonrpc": "2.0", "id": 1, "method": method, "params": params})
            assert response.status_code == 200, response.text
            return response.json()["result"]

        init = rpc("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                  "clientInfo": {"name": "test", "version": "1"}})
        headers["MCP-Protocol-Version"] = init["protocolVersion"]
        initialized = client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "method": "notifications/initialized"})
        assert initialized.status_code == 202, initialized.text
        assert {t["name"] for t in rpc("tools/list", {})["tools"]} == {
            "ask_human", "wait_for_answer", "notify_human", "check_messages"}
        question = rpc("tools/call", {"name": "ask_human", "arguments": {
            "question": "Where?", "wait_seconds": 0}})["structuredContent"]
        assert question["status"] == "waiting"
        assert env.say("staging") == 200
        reply = rpc("tools/call", {"name": "wait_for_answer", "arguments": {
            "question_id": question["question_id"], "wait_seconds": 0}})
        assert reply["structuredContent"]["answer"] == "staging"
        notice = rpc("tools/call", {"name": "notify_human", "arguments": {
            "message": "Deployment finished"}})
        assert not notice.get("isError"), notice
        assert any("Deployment finished" in body for body in env.wa.texts())
