# Run Askback while your computer is off

Use a persistent Debian 13 VPS with systemd, a regular SSH account with sudo, and a domain pointing to the server. Allow inbound TCP ports 80 and 443 for Caddy. Keep port 8787 private. Hosting and domain fees may apply.

## Start the webhook

Copy the project to the VPS. SSH in as the user who will run Askback and run these commands from the project root.

```sh
sudo apt update
sudo apt install python3-venv caddy tmux
sudo loginctl enable-linger "$(id -un)"
sh deploy/install.sh
```

Before running the installer, copy `.env.example` to `.env` in the repository folder and fill in the Meta settings from [step 1](../README.md#1-create-the-whatsapp-app). Save the printed verify token for Meta. The installer reuses existing settings on subsequent runs. The user service starts at boot, survives SSH logout and restarts after a crash.

## Connect HTTPS

On a fresh server using the default Caddy configuration, replace ask.example.com below with your domain. If Caddy already serves other sites, add the site block from deploy/Caddyfile to your existing configuration instead of replacing it.

```sh
sed 's/ask.example.com/ask.yourdomain.com/' deploy/Caddyfile | sudo tee /etc/caddy/Caddyfile
sudo caddy validate --config /etc/caddy/Caddyfile
sudo systemctl enable --now caddy
sudo systemctl reload caddy
```

Set Meta's callback to `https://ask.yourdomain.com/webhook`, enter the verify token and subscribe to **messages**. Switching the callback sends new replies to this server. Finish pending local questions first because the server has its own database.

## Connect a cloud agent

For a hosted agent such as Dot, check that it accepts custom Streamable HTTP servers with a secret Authorization header. The agent can stay on its own cloud platform. Skip the tmux instructions below in that case.

1. On the VPS, run `cat ~/.askback/mcp.token` in a private terminal. The installer generated this secret for MCP. Keep your Meta access token on the VPS.
2. Add a remote MCP server named **askback** in the agent. Choose **Streamable HTTP** and enter `https://ask.yourdomain.com/mcp` using your actual domain. Set the Bearer token field to the secret, or set a secret header named `Authorization` with value `Bearer YOUR_SECRET`. Never put the token in the URL or prompt.
3. Connect and check for three tools, `ask_human`, `wait_for_answer` and `notify_human`. Send "hi" to your WhatsApp test number. Ask the agent to call `ask_human` with question "Which environment?", options ["Staging", "Production"] and wait_seconds 5. Reply on WhatsApp. If the status is waiting, have the agent call `wait_for_answer` with the returned question_id until answered, failed or expired. Confirm the agent reports your choice without taking any action.

This endpoint is for trusted server-side clients. It rejects browser Origin headers and has no OAuth flow. Anyone with the token can send messages and retrieve answers by ID. For rotation, replace the token with a fresh random value using `(umask 077; openssl rand -hex 32 > ~/.askback/mcp.token)`, restart with `systemctl --user restart askback` and update the client.

## Optional agent on the same VPS

Send "hi" to the WhatsApp number. On the VPS run the following commands.

```sh
export PATH="$HOME/.local/share/askback/venv/bin:$PATH"
askback doctor
tmux new -s agent
```

Inside tmux, run `askback test`. Detach with Ctrl+B then D, disconnect SSH, and reply on WhatsApp within five minutes. Reconnect and run `tmux attach -t agent` to check the recorded answer.

Install your agent and its project on the VPS under this same account. For Claude Code, run the following inside tmux from the agent's project.

```sh
claude mcp add --scope user askback -- "$HOME/.local/share/askback/venv/bin/askback" mcp
claude
```

For other clients, use the absolute path printed by `echo "$HOME/.local/share/askback/venv/bin/askback"` with argument `mcp`. The webhook and agent share the server's persistent `~/.askback` directory. The HTTPS proxy exposes the signed webhook and token-protected MCP endpoint.

Detach from tmux before shutting down your computer. The agent keeps working while the VPS is running. After a VPS reboot, the webhook starts automatically and you need to resume the agent. To inspect webhook logs, run `journalctl --user -u askback.service -n 50`.
