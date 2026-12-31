"""Starts Claude Code and Codex sessions on this computer when you send /new on WhatsApp.

Runs on your computer. It asks the server for work, so nothing needs to reach your computer from outside.
"""
import difflib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from .config import home
from .inbox import RUNNER, collect
from .store import slug
from .whatsapp import clip

MARKERS = (".git", "CLAUDE.md", "package.json", "pyproject.toml", "requirements.txt")
SKIP = {"node_modules", "anaconda3", "miniconda3", "venv", "site-packages"}
BUSY_POLL, QUIET_POLL, QUIET_AFTER = 5, 20, 600
MAX_RUNNING = 3
MENTIONS = (r"\b(?:in|inside|into|on|to)\s+(?:the\s+|my\s+)?(\S+)", r"(\S+)\s+(?:project|repo)\b")
FORGET = 12 * 3600
APPROVAL_WAIT = 30 * 60
TEXT = 3400
PROMPT = """You were started from WhatsApp and your user is away from the computer. Your Askback name is "{name}": \
use it as agent_name in every askback tool call. If you need a decision, use ask_human. Your final message is sent \
to them on WhatsApp, so make it short, plain and complete. They can reply to continue this session."""


# Server side: what the runner may ask for

def handle(store, wa, data) -> dict:
    op = data["op"]
    if op == "health":
        store.dashboard()
        return {"sessions": 2, "last_poll": store.get_meta("runner")}
    if op == "poll":
        store.set_meta("runner", time.time())
        store.set_meta("picker", int("sessions" in data))
        store.heartbeat(data.get("sessions", {}))
        for name in data["names"]:
            if name not in data.get("sessions", {}):
                store.touch(slug(name))
        return {"commands": [m["body"] for m in store.take(RUNNER)],
                "messages": {n: [m["text"] for m in collect(store, wa, slug(n))] for n in data["ready"]}}
    if op == "heartbeat":
        store.heartbeat(data["sessions"])
        return {}
    if op == "register":
        return {"name": store.register(data["project"], data["session"])}
    if op == "release":
        store.release(data["project"], data["session"])
        return {}
    if op in ("say", "ask"):
        asking = op == "ask"
        qid = store.add("question" if asking else "notice", data["name"][:40], data["text"][:3500],
                        ["Allow", "Deny"] if asking else [], APPROVAL_WAIT if asking else 86400)
        wa.dispatch(store.get(qid))
        return {"id": qid}
    if op == "answer":
        q = store.get(data["id"])
        return {k: q[k] for k in ("status", "answer", "selected")} if q else {"status": "failed"}
    raise ValueError("unknown op")


def connect(url):
    """A function that sends one request to the store, here or on the server."""
    if url:
        from .hook import ask_server
        from .remote import load_token
        token = load_token()
        return lambda **data: ask_server(url, token, data, "/runner")
    from .config import Config
    from .store import open_store
    from .whatsapp import WhatsApp
    cfg, store = Config.load(), open_store()
    wa = WhatsApp(cfg, store)
    return lambda **data: handle(store, wa, data)


# Approvals: Claude Code runs this when a session needs permission

def describe(tool, args) -> str | None:
    """What you are asked to allow. None if it can't be shown in full, because you can't approve what you can't see."""
    if tool == "Bash":
        text = f"Run this command?\n\n{args.get('command', '')}"
    elif tool in ("Write", "Edit", "NotebookEdit"):
        path = args.get("file_path") or args.get("notebook_path")
        content = str(args.get("content") or args.get("new_string") or args.get("new_source") or "")
        text = f"{tool} this file?\n\n{path}\n\n{clip(content, 1200)}"
        if len(content) > 1200:
            text += f"\n\n(Shortened: {len(content)} characters in all.)"
    else:
        text = f"Use {tool}?\n\n{json.dumps(args, ensure_ascii=False, indent=1)}"
    return text if len(text) <= 2400 else None


def approve(url, name):
    data = json.load(sys.stdin)
    decision = {"behavior": "deny", "message": "Your user didn't approve this, so don't do it another way."}
    try:
        text = describe(data["tool_name"], data["tool_input"])
        if text is None:
            decision["message"] = "This is too long to show on WhatsApp. Split it into shorter steps."
        else:
            call = connect(url)
            qid, end = call(op="ask", name=name, text=text)["id"], time.time() + APPROVAL_WAIT + 30
            while time.time() < end:
                q = call(op="answer", id=qid)
                if q["status"] == "answered":
                    if q["selected"] == "Allow":
                        decision = {"behavior": "allow"}
                    elif q["selected"] != "Deny":
                        decision["message"] = f"Your user didn't approve this. They replied: {q['answer']}"
                    break
                if q["status"] in ("expired", "failed"):
                    break
                time.sleep(3)
    except (SystemExit, Exception) as e:  # any problem means no
        print(f"askback approve: {e}", file=sys.stderr)
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": decision}}))


# Finding the project

def find_projects(root: Path, new_root: Path) -> dict[str, Path]:
    found = [p for p in new_root.iterdir() if p.is_dir()] if new_root.is_dir() else []

    def walk(folder, depth):
        try:
            children = [p for p in folder.iterdir() if p.is_dir() and not p.is_symlink()
                        and p.name[0] != "." and p.name not in SKIP and p != new_root]
        except OSError:
            return
        for p in children:
            if any((p / m).exists() for m in MARKERS):
                found.append(p)
            elif depth > 1:
                walk(p, depth - 1)

    walk(root, 3)
    names = [slug(p.name) for p in found]
    return {n if names.count(n) == 1 else slug(f"{p.parent.name}-{p.name}"): p for n, p in zip(names, found)}


def choose(text, projects, new_root: Path) -> tuple[Path | None, str]:
    """(folder, task), or (None, what to tell the user)."""
    first, *rest = text.split(None, 1) or [""]
    key = slug(first)
    if key in projects:
        return (projects[key], rest[0]) if rest else (None, f"What should I do in {key}? Send: /new {key} your task")
    if near := difflib.get_close_matches(key, projects, 1, 0.8):
        return None, f"I didn't start that. Did you mean {near[0]}? Send: /new {near[0]} your task"
    # "in shop" or "shop project", so that a project called "task" doesn't catch every task
    words = [w for pattern in MENTIONS for w in re.findall(pattern, text, re.I)]
    named = {s for w in words if (s := slug(w)) in projects}
    if len(named) == 1:
        return projects[named.pop()], text
    if named:
        return None, f"Which project is this for: {', '.join(sorted(named))}? Send: /new project-name your task"
    title, colon, _ = text.partition(":")
    words = re.findall(r"\w+", title if colon and len(title.split()) <= 4 else text)
    words = [w for w in words if w.lower() not in {"a", "an", "the", "me", "please", "make", "create", "build", "new"}]
    base, n = slug("-".join(words[:3])), 1
    while (folder := new_root / (base if n == 1 else f"{base}-{n}")).exists():
        n += 1
    return folder, text


def codex_result(raw, session, code):
    """Read only final agent messages, never tool output or internal reasoning."""
    message = error = ""
    complete = False
    for line in raw.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        kind = event.get("type")
        if kind == "thread.started":
            session["thread"] = event["thread_id"]
        elif kind == "item.completed" and event["item"]["type"] == "agent_message":
            message = event["item"]["text"]
        elif kind == "turn.completed":
            complete = True
        elif kind == "turn.failed":
            error = event.get("error", {}).get("message", "Turn failed.")
    if code or error or not complete or not session.get("thread"):
        return error or f"Codex did not complete (exit {code}). Check the CLI and sign-in.", True
    return message or "Finished without a message.", False


class Runner:
    def __init__(self, call, url=None, root=None, new_root=None, claude=None, codex=None):
        self.call, self.url = call, url
        self.root = Path(root or Path.home())
        self.new_root = Path(new_root or Path.home() / "askback-projects")
        self.claude = claude or shutil.which("claude") or str(Path.home() / ".local/bin/claude")
        self.codex = codex or shutil.which("codex") or "codex"
        self.digest = home() / "digest.json"
        self.batch = json.loads(self.digest.read_text()) if self.digest.exists() else None
        self.file = home() / "runner.json"
        self.sessions = json.loads(self.file.read_text()) if self.file.exists() else {}
        self.running, self.last_work = {}, 0.0
        self.cursor = 0

    def snapshot(self):
        return {name: dict(id=s["id"], provider=s.get("provider", "claude"),
                           project=Path(s["folder"]).name, state=s.get("state", "idle"),
                           task=s.get("task", ""))
                for name, s in self.sessions.items()}

    def flush(self, force=False):
        if not self.batch or (not force and self.batch["due"] > time.time()):
            return
        self.say("askback", clip("Completed · use @name to follow up\n" +
                                 "\n".join(self.batch["items"]), TEXT))
        self.batch = {}
        self.digest.write_text("{}")

    def control(self, word, name):
        s = self.sessions.get(name)
        if not s:
            return self.say("askback", "Choose a runner session from /status.")
        if word == "/logs":
            return self.say(name, clip("\n".join(s.get("log", [])) or "No activity yet.", TEXT))
        if word == "/diff":
            try:
                result = subprocess.run(["git", "diff", "--no-ext-diff", "--no-textconv", "--stat", "HEAD"],
                                        cwd=s["folder"], capture_output=True, text=True, timeout=8)
                text = result.stdout.strip() or "No tracked changes."
                if result.returncode:
                    text = "No Git comparison available against HEAD."
            except (OSError, subprocess.TimeoutExpired):
                text = "Could not read Git changes."
            return self.say(name, clip(text, TEXT))
        pause = word == "/pause"
        if name not in self.running or pause == (s.get("state") == "paused"):
            return self.say(name, "Pause requires a working session. Resume requires a paused one.")
        try:
            os.killpg(self.running[name][0].pid, signal.SIGSTOP if pause else signal.SIGCONT)
        except (OSError, AttributeError):
            return self.say(name, "Could not change the process state.")
        s["state"] = "paused" if pause else "working"
        self.save()
        self.say(name, "Paused. Approval timers still run." if pause else "Resumed.")

    def save(self):
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.sessions, indent=2))
        tmp.replace(self.file)

    def say(self, name, text):
        self.call(op="say", name=name, text=text)

    def recover(self):
        """After a restart: say which sessions were cut off."""
        for name, s in self.sessions.items():
            if s.pop("busy", None):
                s["state"] = "interrupted"
                self.say(name, "I was interrupted because the runner on your computer restarted. Reply to continue.")
        self.save()

    def command(self, text):
        word, *rest = text.split(None, 1)
        rest = rest[0].strip() if rest else ""
        word = word.lower()
        if word in ("/stop", "/pause", "/resume", "/diff", "/logs") and not rest.strip("@ "):
            return self.say("askback", f"Add a session name after {word}.")
        if word == "/digest":
            if rest not in ("on", "off"):
                return self.say("askback", "Send /digest on or /digest off.")
            self.flush(force=True)
            self.batch = {} if rest == "on" else None
            self.digest.write_text(json.dumps(self.batch))
            return self.say("askback", f"Completion digest {rest}. Errors and questions stay immediate.")
        if word in ("/pause", "/resume", "/logs", "/diff"):
            return self.control(word, slug(rest.lstrip("@")))
        if word == "/stop":
            return self.stop(slug(rest.lstrip("@")))
        provider = "claude"
        parts = rest.split(None, 1)
        if parts and parts[0].lower() in ("claude", "codex"):
            provider = parts[0].lower()
            rest = parts[1] if len(parts) > 1 else ""
        if not rest:
            return self.say("askback", "Add a task, for example: /new make a snake game")
        if len(self.running) >= MAX_RUNNING:
            return self.say("askback", f"{MAX_RUNNING} sessions are already working, so I didn't start that. "
                                       "Try again later, or end one with /stop name.")
        folder, task = choose(rest, find_projects(self.root, self.new_root), self.new_root)
        if not folder:
            return self.say("askback", task)
        created = not folder.exists()
        folder.mkdir(parents=True, exist_ok=True)
        sid = str(uuid.uuid4())
        name = self.call(op="register", project=folder.name, session=sid)["name"]
        self.sessions[name] = {"id": sid, "provider": provider, "folder": str(folder), "used": time.time()}
        if not self.start(name, task, first=True):
            return
        self.say(name, f"Started in {'a new folder' if created else 'your existing project'}:\n{folder}\n\n"
                       f"I'll message you when it's done. To end it, send /stop {name}")

    def start(self, name, prompt, first=False):
        s = self.sessions[name]
        hook = [sys.executable, "-m", "askback", "approve", "--name", name] + (["--url", self.url] if self.url else [])
        settings = {"hooks": {"PermissionRequest": [{"hooks": [
            {"type": "command", "command": hook[0], "args": hook[1:], "timeout": APPROVAL_WAIT + 120}]}]}}
        out, err = tempfile.TemporaryFile("w+"), tempfile.TemporaryFile("w+")
        args = [self.claude, "-p", "--output-format", "json", "--permission-mode", "acceptEdits",
                "--allowedTools", "mcp__askback", "--settings", json.dumps(settings),
                "--append-system-prompt", PROMPT.format(name=name), "--session-id" if first else "--resume", s["id"]]
        s["task"] = clip(prompt, 120)
        s["log"] = (s.get("log", []) + ["Task · " + s["task"]])[-6:]
        if s.get("provider") == "codex":
            args = [self.codex, "exec", "--json", "--sandbox", "workspace-write", "--skip-git-repo-check"]
            if s.get("thread"):
                args += ["resume", s["thread"]]
            args.append("-")
            prompt = PROMPT.format(name=name) + "\n\n" + prompt
        try:
            p = subprocess.Popen(args, cwd=s["folder"], stdin=subprocess.PIPE, stdout=out, stderr=err,
                                 text=True, start_new_session=True, env={**os.environ, "ASKBACK_RUNNER": "1"})
        except OSError as exc:
            out.close()
            err.close()
            s["state"] = "failed"
            self.save()
            self.say(name, f"Could not start {args[0]}: {exc.strerror}. Check installation and project folder.")
            if first:
                self.stop(name)
            return False
        try:
            p.stdin.write(prompt)  # not an argument: a message may start with "-"
            p.stdin.close()
        except BrokenPipeError:
            pass
        self.running[name] = (p, out, err)
        s |= {"busy": True, "used": time.time(), "state": "working"}
        self.save()
        return True

    def finish(self, name):
        p, *files = self.running.pop(name)
        raw, errors = "", ""
        for f in files:  # apart, because hooks can print warnings after the result
            f.seek(0)
            raw, errors = errors, f.read()
            f.close()
        s = self.sessions[name]
        s.pop("busy", None)
        s["used"] = time.time()
        if s.get("provider") == "codex":
            text, failed = codex_result(raw, s, p.returncode)
        else:
            try:
                data = json.loads(raw)
                text = data.get("result") or "Finished without a message."
                failed = data.get("is_error") or p.returncode
            except ValueError:
                text = (errors.strip() or raw.strip())[-800:] or f"Claude Code exited with code {p.returncode}."
                failed = True
        s["state"] = "failed" if failed else "idle"
        s.setdefault("log", []).append(("Error · " if failed else "Result · ") + clip(text, 800))
        self.save()
        if self.batch is not None and not failed:
            self.batch.setdefault("due", time.time() + 300)
            self.batch.setdefault("items", []).append(f"@{name} · {clip(text, 280)}")
            self.digest.write_text(json.dumps(self.batch))
            self.flush(force=len(self.batch["items"]) >= 10)
        else:
            self.say(name, ("This stopped with an error:\n\n" if failed else "") + clip(text, TEXT))

    def stop(self, name):
        s = self.sessions.pop(name, None)
        if not s:
            names = ", ".join(self.sessions) or "none"
            return self.say("askback", f"I can only stop sessions started with /new. Open now: {names}")
        if name in self.running:
            p, *files = self.running.pop(name)
            end(p)
            for f in files:
                f.close()
        self.save()
        self.call(op="release", project=Path(s["folder"]).name, session=s["id"])
        self.say("askback", f"Stopped {name}. Its files are still in {s['folder']}")

    def tick(self):
        for name in [n for n, (p, *_) in self.running.items() if p.poll() is not None]:
            self.finish(name)
        for name in [n for n, s in self.sessions.items() if n not in self.running and s["used"] < time.time() - FORGET]:
            s = self.sessions.pop(name)
            self.save()
            self.call(op="release", project=Path(s["folder"]).name, session=s["id"])
        idle = [n for n in self.sessions if n not in self.running]
        slots = max(0, MAX_RUNNING - len(self.running))
        self.cursor %= max(1, len(idle))
        ready = (idle[self.cursor:] + idle[:self.cursor])[:slots]
        self.cursor += len(ready)
        self.flush()
        work = self.call(op="poll", names=list(self.sessions), ready=ready, sessions=self.snapshot())
        for name, texts in work["messages"].items():
            if texts:
                self.start(name, "\n\n".join(texts))
        for text in work["commands"]:
            self.command(text)
        if work["commands"] or any(work["messages"].values()):
            self.call(op="heartbeat", sessions=self.snapshot())
        if self.running or work["commands"]:
            self.last_work = time.time()

    def close(self):
        for p, *_ in self.running.values():
            end(p)


def end(p):
    """Stop Claude Code and anything it started."""
    try:
        os.killpg(p.pid, signal.SIGCONT)
    except ProcessLookupError:
        return
    for sig, wait in ((signal.SIGTERM, 8), (signal.SIGKILL, 5)):
        try:
            os.killpg(p.pid, sig)
            p.wait(wait)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            continue


def run(url=None):
    runner = Runner(connect(url), url)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    print("Waiting for /new on WhatsApp. Press Ctrl+C to stop.", flush=True)
    recovered = False
    try:
        while True:
            try:
                if not recovered:
                    runner.recover()
                    recovered = True
                runner.tick()
            except KeyboardInterrupt:
                return
            except SystemExit as e:
                if e.code in (0, None):
                    raise
                print(e, file=sys.stderr, flush=True)  # offline: try again
            except Exception as e:
                print(f"askback runner: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            time.sleep(BUSY_POLL if time.time() - runner.last_work < QUIET_AFTER else QUIET_POLL)
    finally:
        runner.close()
