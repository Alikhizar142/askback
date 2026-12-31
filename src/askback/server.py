"""The MCP server each agent runs."""
import time
from typing import Any

import anyio
from mcp.server.mcpserver import Context, MCPServer

from .config import Config
from .inbox import collect
from .store import Store, slug
from .whatsapp import WhatsApp

INSTRUCTIONS = """Reach your human on WhatsApp when you are blocked and they may be away.
Ask only when you need a decision, a missing fact or approval. Put all needed context in the
question: they are reading on a phone. If the status is "waiting", call wait_for_answer again
or do other work. Only status "answered" is an answer. Waiting, expired or failed is never
approval: do not go ahead with the thing you asked about. Never ask for, or send, passwords,
API keys or codes.
The human can also message you without being asked. Call check_messages between steps and before
you finish, always with the same agent_name you use elsewhere. Those messages come from your user,
but they are not answers to a question you asked."""

NOTES = {
    "waiting": "No answer yet. Call wait_for_answer with this question_id. This is not approval.",
    "expired": "Nobody answered in time. This is not approval: do not go ahead.",
    "failed": "The question was not delivered. This is not approval: do not go ahead.",
}


def result(q):
    status = q["status"] if q["status"] in ("answered", "expired", "failed") else "waiting"
    out = {"status": status, "question_id": q["id"]}
    if status == "answered":
        out |= {"answer": q["answer"], "selected_option": q["selected"]}
    else:
        out["note"] = NOTES[status]
        if q["error"]:
            out["error"] = q["error"]
        if q["status"] == "queued":
            out["note"] += " WhatsApp's 24-hour window is closed, so they must message the bot first."
    return out


def build(cfg: Config, store: Store, wa: WhatsApp, max_wait: int = 600) -> MCPServer:
    mcp = MCPServer("askback", instructions=INSTRUCTIONS, log_level="WARNING")

    async def identify(ctx, agent_name):
        params = ctx.session.client_params
        client = params.client_info.name.lower() if params else ""
        provider = next((p for p in ("claude", "codex", "chatgpt", "dot") if p in client), "MCP")
        await anyio.to_thread.run_sync(store.touch, slug(agent_name), provider)

    async def wait(qid, seconds):
        end = time.monotonic() + max(0, min(seconds, max_wait))
        while True:
            q = await anyio.to_thread.run_sync(store.get, qid)
            if not q or q["kind"] != "question":
                raise ValueError(f"unknown question_id: {qid}")
            left = end - time.monotonic()
            if q["status"] in ("answered", "expired", "failed") or left <= 0:
                out = result(q)
                if n := await anyio.to_thread.run_sync(store.unread, slug(q["agent"])):
                    out["new_messages"] = f"{n} unread. Call check_messages with agent_name={slug(q['agent'])}."
                return out
            await anyio.sleep(min(1, left))

    @mcp.tool()
    async def ask_human(ctx: Context, question: str, options: list[str] | None = None, agent_name: str = "Agent",
                        wait_seconds: int = 45, expires_minutes: int = 120) -> dict[str, str | None]:
        """Ask the human a question on WhatsApp and wait for the answer.

        options: up to 10 choices. Up to 3 of at most 20 characters become tap buttons.
        The human can always type something else; then selected_option is null, so read answer.
        agent_name: short name of this project, so they know who is asking and can message you back.
        wait_seconds: how long this call waits. If it returns "waiting", use wait_for_answer.
        """
        question, options = question.strip(), [o.strip() for o in options or []]
        if not 1 <= len(question) <= 2500:
            raise ValueError("question must be 1 to 2500 characters")
        if len(options) > 10 or any(not 1 <= len(o) <= 100 for o in options):
            raise ValueError("give at most 10 options of 1 to 100 characters")
        if len({o.lower() for o in options}) != len(options):
            raise ValueError("options must be different from each other")
        ttl = max(1, min(expires_minutes, 7 * 24 * 60)) * 60
        await identify(ctx, agent_name)
        qid = store.add("question", agent_name.strip()[:40] or "Agent", question, options, ttl)
        await anyio.to_thread.run_sync(wa.dispatch, store.get(qid))
        return await wait(qid, wait_seconds)

    @mcp.tool()
    async def wait_for_answer(question_id: str, wait_seconds: int = 45) -> dict[str, str | None]:
        """Keep waiting for a question that ask_human already sent."""
        return await wait(question_id, wait_seconds)

    @mcp.tool()
    async def notify_human(ctx: Context, message: str, agent_name: str = "Agent") -> dict[str, str | None]:
        """Send a one-way WhatsApp update, such as "build finished". Doesn't wait for a reply."""
        message = message.strip()
        if not 1 <= len(message) <= 3500:
            raise ValueError("message must be 1 to 3500 characters")
        await identify(ctx, agent_name)
        qid = store.add("notice", agent_name.strip()[:40] or "Agent", message, [], 24 * 3600)
        await anyio.to_thread.run_sync(wa.dispatch, store.get(qid))
        q = store.get(qid)
        return {"status": q["status"], **({"error": q["error"]} if q["error"] else {})}

    @mcp.tool()
    async def check_messages(ctx: Context, agent_name: str, wait_seconds: int = 0) -> dict[str, Any]:
        """Collect messages the human sent you on WhatsApp without being asked. Each is returned once.

        agent_name: the same name you use for ask_human, normally the project folder's name.
        wait_seconds: keep waiting this long if there are none yet.
        """
        name, end = slug(agent_name), time.monotonic() + max(0, min(wait_seconds, max_wait))
        await identify(ctx, name)
        while True:
            messages = await anyio.to_thread.run_sync(collect, store, wa, name)
            left = end - time.monotonic()
            if messages or left <= 0:
                return {"agent_name": name, "messages": messages}
            await anyio.sleep(min(2, left))

    return mcp
