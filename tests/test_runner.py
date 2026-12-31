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
    env.say("/new shop fix the login")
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
    env.say("/new make a snake game")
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
    env.say("/new shop sleep")
    run.tick()
    p, *_ = run.running["shop"]
    env.say("/stop @shop")
    run.tick()
    assert p.poll() is not None and not run.sessions and env.store.live_agents() == []
    env.say("/stop shop")
    run.tick()
    assert "only stop sessions started with /new" in env.wa.texts()[-1]


def test_crash_and_restart_are_reported(env, run):  # noqa: F811
    env.say("/new shop crash")
    settle(run)
    assert "error" in env.wa.texts()[-1] and "boom" in env.wa.texts()[-1]
    run.sessions["shop"]["busy"] = True
    run.save()
    again = Runner(run.call, root=run.root, new_root=run.new_root, claude=run.claude)
    again.recover()
    assert "interrupted" in env.wa.texts()[-1]


def test_nothing_is_saved_while_the_runner_is_off(env, run):  # noqa: F811
    env.store.set_meta("runner", time.time() - 100)
    env.say("/new shop fix it")
    assert "isn't connected" in env.wa.texts()[-1]
    run.tick()
    assert not run.running


def test_strangers_and_agents_cannot_start_sessions(env, run):  # noqa: F811
    env.say("/new shop bad", sender="15550001111")
    env.say("/new shop bad", secret="wrong")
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
