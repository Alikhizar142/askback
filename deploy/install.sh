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
install -Dm644 deploy/askback.service "$HOME/.config/systemd/user/askback.service"
systemctl --user daemon-reload
systemctl --user enable askback.service
systemctl --user restart askback.service
systemctl --user status askback.service --no-pager
