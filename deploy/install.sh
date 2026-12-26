#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
if [ "$(id -u)" = 0 ]; then
    echo 'Run as the non-root account that will run your agent.' >&2
    exit 1
fi
umask 077
venv="$HOME/.local/share/askback/venv"
python3 -m venv "$venv"
"$venv/bin/python" -m pip install .
"$venv/bin/python" -c 'from askback.server import build'
if [ ! -f "$HOME/.askback/config.json" ]; then
    "$venv/bin/askback" init
fi
if [ ! -e "$HOME/.askback/mcp.token" ]; then
    "$venv/bin/python" -c 'import secrets; print(secrets.token_urlsafe(32))' > "$HOME/.askback/mcp.token"
fi
"$venv/bin/python" -c 'from askback.remote import create_remote; from askback.config import Config; from askback.store import Store; from askback.whatsapp import WhatsApp; c, s = Config.load(), Store(); create_remote(c, s, WhatsApp(c, s))'
install -Dm644 deploy/askback.service "$HOME/.config/systemd/user/askback.service"
systemctl --user daemon-reload
systemctl --user enable askback.service
systemctl --user restart askback.service
systemctl --user status askback.service --no-pager
