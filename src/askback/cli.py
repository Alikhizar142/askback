import argparse
import json
import logging
import secrets
import time
from dataclasses import fields
from pathlib import Path

from . import __version__
from .config import Config, home
from .store import open_store
from .whatsapp import SendError, WhatsApp


ENV_KEYS = {  # .env name -> Config field
    "WHATSAPP_PHONE_NUMBER_ID": "phone_number_id",
    "WHATSAPP_OWNER_NUMBER": "owner",
    "WHATSAPP_ACCESS_TOKEN": "access_token",
    "META_APP_SECRET": "app_secret",
}


def read_env(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text("utf-8-sig").splitlines():
        key, sep, value = line.strip().removeprefix("export ").partition("=")
        if not sep or key.startswith("#"):
            continue
        value = value.strip()
        if value[:1] in ("'", '"') and value.find(value[0], 1) > 0:
            value = value[1:value.find(value[0], 1)]
        else:
            value = f" {value}".split(" #")[0].strip()
        values[key.strip()] = value
    return values


def init(env_file: str = ".env"):
    path = Path(env_file)
    if not path.is_file():
        raise SystemExit(f"askback: {path.absolute()} not found. Copy .env.example to .env and fill it in.")
    env = read_env(path)
    missing = [k for k in ENV_KEYS if not env.get(k)]
    if missing:
        raise SystemExit(f"askback: missing in {path.absolute()}: {', '.join(missing)}")
    values = {field: env[key] for key, field in ENV_KEYS.items()}
    values["owner"] = "".join(c for c in values["owner"] if c.isdigit())
    if not values["owner"] or values["owner"].startswith("0"):
        raise SystemExit("WHATSAPP_OWNER_NUMBER needs the country code instead of the leading 0, for example 92300...")
    saved = home() / "config.json"
    old = json.loads(saved.read_text("utf-8")) if saved.exists() else {}
    # Keep the verify token on a rerun: Meta's webhook form already has it.
    old["verify_token"] = old.get("verify_token") or secrets.token_urlsafe(24)
    known = {f.name for f in fields(Config)}
    cfg = Config(**{k: v for k, v in {**old, **values}.items() if k in known})
    print(f"Read {path.absolute()}\nSaved to {cfg.save()}\nVerify token for Meta's webhook form: {cfg.verify_token}")


def doctor(cfg, store, wa):
    try:
        info = wa.check()
        print(f"OK    token works, sending from {info.get('display_phone_number')}")
    except SendError as e:
        print(f"FAIL  {e}")
    last = store.get_meta("last_inbound")
    if not last:
        print("FAIL  no message received yet: run 'askback webhook' and your tunnel, then message the bot")
    elif wa.window_open():
        print("OK    webhook has received your messages, and the 24-hour window is open")
    else:
        print("NOTE  webhook has worked, but the 24-hour window is closed: message the bot to reopen it")


def test(store, wa):
    qid = store.add("question", "askback test", "Is this working?", ["Yes", "No"], 300)
    wa.dispatch(store.get(qid))
    if store.get(qid)["status"] == "queued":
        print("The 24-hour window is closed. Reply to the message you just got to reopen it.")
    print("Waiting up to 5 minutes for your reply...")
    while (q := store.get(qid))["status"] not in ("answered", "expired", "failed"):
        time.sleep(1)
    print(f"{q['status']}: {q['answer'] or q['error'] or 'no reply'}")


def main():
    p = argparse.ArgumentParser(prog="askback", description="Let AI agents ask you questions on WhatsApp.")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)
    setup = sub.add_parser("init", help="save your WhatsApp settings from a .env file")
    setup.add_argument("--env-file", default=".env", help="file to read (default: .env in the current folder)")
    web = sub.add_parser("webhook", help="receive replies (keep this running)")
    web.add_argument("--port", type=int, default=8787)
    sub.add_parser("serve", help="serve the webhook and authenticated HTTP MCP endpoint")
    sub.add_parser("mcp", help="run the MCP server (your agent starts this)")
    hook = sub.add_parser("hook", help="Claude Code hook that delivers your WhatsApp messages")
    hook.add_argument("--url", help="your hosted Askback address (default: use this computer's store)")
    runner = sub.add_parser("runner", help="start Claude Code or Codex sessions here when you send /new (keep this running)")
    runner.add_argument("--url", help="your hosted Askback address (default: use this computer's store)")
    ok = sub.add_parser("approve", help="used by askback runner to ask for permission")
    ok.add_argument("--url")
    ok.add_argument("--name", required=True)
    sub.add_parser("doctor", help="check the setup")
    sub.add_parser("test", help="send yourself a test question")
    a = p.parse_args()
    logging.basicConfig(level=logging.WARNING)
    if a.cmd == "init":
        return init(a.env_file)
    if a.cmd == "hook":
        from .hook import run
        return run(a.url)
    if a.cmd == "runner":
        from .runner import run
        return run(a.url)
    if a.cmd == "approve":
        from .runner import approve
        return approve(a.url, a.name)
    cfg, store = Config.load(), open_store()
    wa = WhatsApp(cfg, store)
    if a.cmd == "webhook":
        import uvicorn
        from .webhook import create_app
        print(f"Listening on http://127.0.0.1:{a.port}/webhook")
        # access_log off: Meta's check puts the verify token in the URL
        uvicorn.run(create_app(cfg, store, wa), host="127.0.0.1", port=a.port, access_log=False, log_level="warning")
    elif a.cmd == "serve":
        import uvicorn
        from .remote import create_remote
        uvicorn.run(create_remote(cfg, store, wa), host="127.0.0.1", port=8787,
                    access_log=False, log_level="warning")
    elif a.cmd == "mcp":
        from .server import build
        build(cfg, store, wa).run("stdio")
    elif a.cmd == "doctor":
        doctor(cfg, store, wa)
    else:
        test(store, wa)
