import argparse
import getpass
import logging
import secrets
import time

from . import __version__
from .config import Config
from .store import Store
from .whatsapp import SendError, WhatsApp


def init():
    print("Paste the values from your Meta app. Secrets stay hidden and are saved only on this computer.\n")
    cfg = Config(
        phone_number_id=input("Phone number ID: ").strip(),
        owner="".join(c for c in input("Your WhatsApp number with country code (e.g. 923001234567): ") if c.isdigit()),
        access_token=getpass.getpass("Access token (hidden): ").strip(),
        app_secret=getpass.getpass("App secret (hidden): ").strip(),
        verify_token=secrets.token_urlsafe(24))
    if cfg.owner.startswith("0"):
        raise SystemExit("Use the country code instead of the leading 0, for example 92300...")
    print(f"\nSaved to {cfg.save()}\nVerify token for Meta's webhook form: {cfg.verify_token}")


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
    sub.add_parser("init", help="save your WhatsApp settings")
    web = sub.add_parser("webhook", help="receive replies (keep this running)")
    web.add_argument("--port", type=int, default=8787)
    sub.add_parser("serve", help="serve the webhook and authenticated HTTP MCP endpoint")
    sub.add_parser("mcp", help="run the MCP server (your agent starts this)")
    sub.add_parser("doctor", help="check the setup")
    sub.add_parser("test", help="send yourself a test question")
    a = p.parse_args()
    logging.basicConfig(level=logging.WARNING)
    if a.cmd == "init":
        return init()
    cfg, store = Config.load(), Store()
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
