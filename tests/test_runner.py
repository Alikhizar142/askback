import io
import json
import sys
import time

import pytest
from test_inbox import env  # noqa: F401  (runs on SQLite and PostgreSQL)

from askback import hook, runner
from askback.runner import Runner, approve, choose, describe, find_projects, handle

FAKE = """#!{python}
import json, os, sys, time
a, prompt = sys.argv[1:], sys.stdin.read()
sid = a[a.index("--resume" if "--resume" in a else "--session-id") + 1]
if "sleep" in prompt: time.sleep(60)
if "crash" in prompt: sys.exit("boom")
print(json.dumps({{"result": f"{{'resumed' if '--resume' in a else 'new'}} {{os.path.basename(os.getcwd())}} "
                             f"{{os.environ['ASKBACK_RUNNER']}} {{prompt}}", "session_id": sid}}))
print("a hook warning", file=sys.stderr)
"""


@pytest.fixture
def run(env, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ASKBACK_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    (tmp_path / "code/Shop/.git").mkdir(parents=True)
    (tmp_path / "code/private").mkdir()
    exe = tmp_path / "claude"
    exe.write_text(FAKE.format(python=sys.executable))
    exe.chmod(0o755)
    r = Runner(lambda **d: json.loads(json.dumps(handle(env.store, env.wa, d))),
               root=tmp_path / "code", new_root=tmp_path / "new", claude=str(exe))
    r.tick()  # connected
    yield r
    r.close()


def settle(r):
    r.tick()
    end = time.time() + 10
    while r.running and time.time() < end:
        for p, *_ in list(r.running.values()):
            p.wait(10)
        r.tick()


def test_existing_project_then_continue(env, run):  # noqa: F811
    env.say("/new claude shop fix the login")
    settle(run)
    texts = "\n".join(env.wa.texts())
    assert "your existing project" in texts and "new Shop 1 fix the login" in texts
    env.say("@shop -now test it")
    settle(run)
    assert "resumed Shop 1 -now test it" in env.wa.texts()[-1]
    env.say("and deploy")  # the only agent, so no name needed
    settle(run)
    assert "resumed Shop 1 and deploy" in env.wa.texts()[-1] and "error" not in "".join(env.wa.texts())


def test_new_task_gets_a_new_folder(env, run, tmp_path):  # noqa: F811
    env.say("/new claude make a snake game")
    settle(run)
    assert (tmp_path / "new/snake-game").is_dir() and "a new folder" in "\n".join(env.wa.texts())
    assert "snake-game" in find_projects(run.root, run.new_root)  # so it can be found next time


def test_choose(tmp_path):
    projects = {"shop": tmp_path / "shop", "tenderpilot": tmp_path / "t"}
    assert choose("Fix the login in tenderpilot.", projects, tmp_path)[0] == tmp_path / "t"
    assert "Did you mean tenderpilot" in choose("tenderpilt fix it", projects, tmp_path)[1]
    assert choose("fix the shop project", projects, tmp_path)[0] == tmp_path / "shop"
    assert choose("write a shop app", projects, tmp_path)[0] == tmp_path / "write-shop-app"
    assert "Which project" in choose("copy the login in shop to tenderpilot", projects, tmp_path)[1]
    assert "What should I do" in choose("shop", projects, tmp_path)[1]
    folder, _ = choose("../../etc/passwd: ../x", projects, tmp_path)
    assert folder.parent == tmp_path and ".." not in folder.name


def test_only_projects_are_found(run):
    assert set(find_projects(run.root, run.new_root)) == {"shop"}


def test_stop_ends_the_process(env, run):  # noqa: F811
    env.say("/new claude shop sleep")
    run.tick()
    p, *_ = run.running["shop"]
    env.say("/stop @shop")
    run.tick()
    assert p.poll() is not None and not run.sessions and env.store.live_agents() == []
    env.say("/stop shop")
    run.tick()
    assert "only stop sessions started with /new" in env.wa.texts()[-1]


def test_crash_and_restart_are_reported(env, run):  # noqa: F811
    env.say("/new claude shop crash")
    settle(run)
    assert "error" in env.wa.texts()[-1] and "boom" in env.wa.texts()[-1]
    run.sessions["shop"]["busy"] = True
    run.save()
    again = Runner(run.call, root=run.root, new_root=run.new_root, claude=run.claude)
    again.recover()
    assert "interrupted" in env.wa.texts()[-1]


def test_nothing_is_saved_while_the_runner_is_off(env, run):  # noqa: F811
    env.store.set_meta("runner", time.time() - 100)
    env.say("/new claude shop fix it")
    assert "isn't connected" in env.wa.texts()[-1]
    run.tick()
    assert not run.running


def test_strangers_and_agents_cannot_start_sessions(env, run):  # noqa: F811
    env.say("/new claude shop bad", sender="15550001111")
    env.say("/new claude shop bad", secret="wrong")
    env.store.touch("runner")
    env.say("@runner /new shop bad")  # an agent's inbox, not the runner's
    run.tick()
    assert not run.running


@pytest.mark.parametrize("reply,behavior", [("Allow", "allow"), ("Deny", "deny"), ("yes but later", "deny"), (None, "deny")])
def test_approval(env, monkeypatch, capsys, reply, behavior):  # noqa: F811
    def call(**d):
        out = handle(env.store, env.wa, d)
        if d["op"] == "ask":
            assert "rm -rf build" in env.wa.sent[-1]["interactive"]["body"]["text"]
            if reply:
                env.say(reply)
            else:
                env.store.fail(out["id"], "not delivered")
        return out
    monkeypatch.setattr(runner, "connect", lambda url: call)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
        {"tool_name": "Bash", "tool_input": {"command": "rm -rf build"}})))
    approve(None, "shop")
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["decision"]["behavior"] == behavior


def test_unreachable_server_or_hidden_text_is_a_no(monkeypatch, capsys):
    def down(url):
        raise SystemExit("offline")
    monkeypatch.setattr(runner, "connect", down)
    for command in ("ls", "x" * 5000):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})))
        approve(None, "shop")
        assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["decision"]["behavior"] == "deny"
    assert describe("Bash", {"command": "x" * 5000}) is None


def test_normal_hook_stays_out_of_runner_sessions(monkeypatch, capsys):
    monkeypatch.setenv("ASKBACK_RUNNER", "1")
    hook.run()
    assert capsys.readouterr().out == ""


def test_codex_and_broadcast(env, run, tmp_path):
    exe = tmp_path / "codex"
    exe.write_text(f"#!{sys.executable}\n" + """
import json, sys
a = sys.argv
assert a[1] == "exec" and a[-1] == "-" and "workspace-write" in a
assert "shop" in sys.stdin.read()
if "resume" in a:
    assert a[-2] == "thread-1"
print(json.dumps({"type":"thread.started","thread_id":"thread-1"}))
print(json.dumps({"type":"item.completed","item":{"type":"command_execution","text":"private"}}))
print(json.dumps({"type":"item.completed","item":{"type":"agent_message",
                 "text":"continued" if "resume" in a else "finished"}}))
print(json.dumps({"type":"turn.completed"}))
""")
    exe.chmod(0o755)
    run.codex = str(exe)
    env.say("/new codex shop test api")
    env.say("/new claude shop test ui")
    settle(run)
    env.say("/status")
    report = env.wa.texts()[-1]
    assert "@shop · codex · idle" in report and "test api" in report
    assert "@shop-2 · claude" in report and "test ui" in report
    env.say("@codex run more")
    assert env.store.unread("shop") == 1 and not env.store.unread("shop-2")
    settle(run)
    assert "continued" in env.wa.texts()[-1]
    assert "private" not in "".join(env.wa.texts())
    env.say("@all check")
    assert env.store.unread("shop") == env.store.unread("shop-2") == 1


def test_pause_and_questions(env, run):
    env.say("/new claude shop sleep")
    run.tick()
    for command, state in [("pause", "paused"), ("resume", "working")]:
        env.say(f"/{command} shop")
        run.tick()
        env.say("/status")
        assert state in env.wa.texts()[-1]
    q = env.ask(agent="shop")
    env.say("/pending")
    assert q in env.wa.texts()[-1]
    env.say("/summary")
    assert "waiting" in env.wa.texts()[-1]
    assert env.store.get(q)["status"] == "sent"


def test_digest_logs_and_diff(env, run):
    env.say("/digest on")
    env.say("/new claude shop test")
    settle(run)
    assert "new Shop" not in "".join(env.wa.texts())
    run.batch["due"] = 0
    run.tick()
    assert "new Shop" in env.wa.texts()[-1]
    env.say("/logs shop")
    run.tick()
    assert "Result · new Shop" in env.wa.texts()[-1]
    env.say("/diff shop")
    run.tick()
    assert "No Git comparison" in env.wa.texts()[-1]


def test_named_agent_wins_over_group(env, run):
    env.store.touch("all")
    env.store.touch("shop")
    env.say("@all private")
    assert not env.store.unread("shop")
    env.say("/broadcast all update")
    assert env.store.unread("shop") == 1


def test_stale_runner_excluded_from_broadcast(env, run):
    env.say("/new claude shop check")
    settle(run)
    with env.store.db() as db:
        db.execute("UPDATE activity SET updated=?", (time.time() - 100,))
    env.say("/status")
    assert "last seen" in env.wa.texts()[-1]
    env.say("@all update")
    assert not env.store.unread("shop")
    run.tick()
    env.say("@all update")
    assert env.store.unread("shop") == 1


def test_missing_codex(env, run, tmp_path):
    run.codex = str(tmp_path / "missing")
    env.say("/new codex shop review")
    run.tick()
    assert "Could not start" in "".join(env.wa.texts())
    assert not run.sessions and not env.store.live_agents()


def test_new_task_picker(env, run):
    for name in ("dot", "askback-repo", "chatgpt"):
        env.store.touch(name)
    env.say("/new shop draft a plan")
    sections = env.wa.sent[-1]["interactive"]["action"]["sections"]
    assert [r["title"] for r in sections[0]["rows"]] == ["Claude Code", "Codex"]
    assert [r["title"] for r in sections[1]["rows"]] == ["@askback-repo", "@chatgpt", "@dot"]
    run.tick()
    assert not run.sessions and not env.store.unread("dot")
    env.store.set_meta("runner", 0)
    ref = sections[1]["rows"][-1]["id"]
    env.post({"messages": [{"from": env.cfg.owner, "id": "choice", "type": "interactive",
                            "timestamp": str(int(time.time())), "interactive": {
                                "type": "list_reply", "list_reply": {"id": ref}}}]})
    env.say(tap=sections[0]["rows"][0]["id"])
    run.tick()
    assert [m["body"] for m in env.store.take("dot")] == ["shop draft a plan"]
    assert not run.sessions and not run.new_root.exists()
    env.say("/new @askback-repo second task")
    assert env.store.take("askback-repo")[0]["body"] == "second task"


def test_picker_pages_and_replaced_session(env):
    for i in range(9):
        env.store.register(f"agent{i}", f"session{i}")
    env.say("/new review this")
    rows = env.wa.sent[-1]["interactive"]["action"]["sections"][1]["rows"]
    assert len(rows) == 8
    env.say(tap=rows[-1]["id"])
    rows = env.wa.sent[-1]["interactive"]["action"]["sections"][1]["rows"]
    assert rows[0]["title"] == "@agent7"
    env.store.release("agent7", "session7")
    env.store.register("agent7", "replacement")
    env.say(tap=rows[0]["id"])
    assert not env.store.unread("agent7")
    env.say(tap=rows[1]["id"])
    assert env.store.unread("agent8") == 1


def test_picker_expires_and_is_independent_of_questions(env, run):
    q = env.ask()
    env.say("/new shop review")
    ref = env.wa.sent[-1]["interactive"]["action"]["sections"][0]["rows"][0]["id"]
    with env.store.db() as db:
        db.execute("UPDATE inbox SET created=0 WHERE status='choosing'")
    env.say(tap=ref)
    run.tick()
    assert not run.sessions
    env.say("/new shop review")
    ref = env.wa.sent[-1]["interactive"]["action"]["sections"][0]["rows"][0]["id"]
    env.say(tap=ref)
    settle(run)
    assert "new Shop 1 review" in env.wa.texts()[-1]
    assert env.store.get(q)["status"] == "sent"
