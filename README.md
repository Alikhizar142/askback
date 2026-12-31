# askback

Your AI agent gets stuck while you're away. It asks you on WhatsApp, you tap a button or type a reply, and it carries on.

askback is an MCP server, so it works with any agent that can run a local (stdio) MCP server, such as Claude Code. It uses the official WhatsApp Cloud API. You can run it locally or on your own server.

- **Several agents, one chat.** Every question has a name and a code, so a reply never reaches the wrong agent. If a reply could belong to two questions, askback asks you which.
- **Silence is never a yes.** Unanswered questions expire, and the agent is told not to go ahead.
- **Only you can answer.** askback checks Meta's signature on every message and ignores all other numbers.


## Set up

**Want to turn your computer off?** Complete step 1, then follow the [server setup](deploy/README.md) to host Askback on a VPS. Your agent can run in a separate cloud service.

For local use, you need Python 3.10+, a Meta developer account and a free ngrok account. Keep your agent, webhook and ngrok running during local sessions.

Cloud agents that support Streamable HTTP and Bearer authentication can [connect remotely](deploy/README.md#connect-a-cloud-agent) at `https://ask.yourdomain.com/mcp`. The local stdio command remains available.

### 1. Create the WhatsApp app

1. In [Meta for Developers](https://developers.facebook.com/apps), create an app with the WhatsApp use case. Meta gives you a free test number.
2. In **API Setup**, add your own WhatsApp number as a recipient, and copy the **Phone number ID**.
3. Copy the **App secret** from **App settings > Basic**.
4. Create a permanent token by following step 5 of [Meta's guide](https://developers.facebook.com/documentation/business-messaging/whatsapp/get-started). The temporary token on the API Setup page expires quickly.

### 2. Install askback

```bash
cd askback
pip install .
cp .env.example .env
```

Put the values from step 1 in `.env`, then run this in the same folder:

```bash
askback init
```

`init` reads `.env` without asking anything and prints a **verify token** for step 3. After changing `.env`, run it again and restart askback; the verify token stays the same. To use another file, pass `--env-file PATH`.

### 3. Connect the webhook

Keep both of these running, in two terminals:

```bash
askback webhook
```
```bash
ngrok http 8787
```

In your Meta app's WhatsApp **Configuration** page, set:

- **Callback URL:** `https://YOUR-NGROK-DOMAIN/webhook`
- **Verify token:** the one `askback init` printed

Then subscribe to the **messages** field. ngrok's free domain stays the same after a restart, so you do this once.

### 4. Test it

Send "hi" to the test number from your WhatsApp, then:

```bash
askback doctor
askback test
```

### 5. Add it to your agent

Claude Code:

```bash
claude mcp add --scope user askback -- askback mcp
```

Other MCP clients:

```json
{ "mcpServers": { "askback": { "command": "askback", "args": ["mcp"] } } }
```

Then tell your agent, for example in `CLAUDE.md`: *"If you are blocked or need a decision, use ask_human instead of stopping."*

## Tools

| Tool | What it does |
|---|---|
| `ask_human` | Sends a question, with optional choices, and waits |
| `wait_for_answer` | Keeps waiting for a question already sent |
| `notify_human` | Sends a one-way update |
| `check_messages` | Collects messages you sent the agent without being asked |

`ask_human` waits 45 seconds by default, because many clients stop slow tool calls. After that the agent gets `waiting` and calls `wait_for_answer`.

## Answering

- Tap a button, or type any answer you like.
- If several questions are open, swipe right on one to reply to it, or start with its code: `k7m2p yes`.
- Blue ticks mean askback received your reply.

## Message an agent first

You can also write to an agent that hasn't asked you anything. askback picks the agent like this:

1. **Swipe-reply** to an agent's update or answered question: it goes to that agent.
2. **Start with its name**, such as `@shop fix the login page`: it goes to `shop`, even if a question is open.
3. If one question is open, a plain message answers it.
4. If only one agent has checked in during the last 12 hours, a plain message goes to it. If there are several, askback asks you to tap one.

Send `/agents` to see the names. You get a note when the message is saved, and another when the agent has read it.

**askback can't wake an idle agent.** An agent sees your message when it calls `check_messages`, or when the hook below runs.

### Claude Code hook

The hook names each session after its project folder (`shop`, then `shop-2`), and checks for messages when a session starts and each time Claude is about to stop. Add this to `~/.claude/settings.json`:

```json
{
  "hooks": {
    "SessionStart": [{ "hooks": [{ "type": "command", "command": "askback hook", "timeout": 15 }] }],
    "Stop": [{ "hooks": [{ "type": "command", "command": "askback hook", "timeout": 15 }] }],
    "SessionEnd": [{ "hooks": [{ "type": "command", "command": "askback hook", "timeout": 15 }] }]
  }
}
```

If you host askback on a server, use `askback hook --url https://ask.yourdomain.com` instead. It reads the MCP token from `~/.askback/mcp.token` or `ASKBACK_MCP_TOKEN`.

## Start a session from WhatsApp

Keep the runner on your computer running, with Claude Code installed and signed in:

```bash
askback runner
```

If you host askback on a server, use `askback runner --url https://ask.yourdomain.com`. The runner asks the server for work, so you don't need to open any ports.

| Send | What happens |
|---|---|
| `/new shop fix the login` | Starts a session in your existing `shop` project |
| `/new make a snake game` | Creates a folder in `~/askback-projects` and starts there |
| `@shop now add tests` | Continues that session, even if it had finished |
| `/stop shop` | Ends the session. Its files stay |
| `/help` | Lists the commands |

The result arrives on WhatsApp. Sessions you don't use for 12 hours are closed.

**Which project?** The runner looks up to three folders deep in your home folder for ones that contain `.git`, `CLAUDE.md`, `package.json`, `pyproject.toml` or `requirements.txt`. It uses a project if your task starts with its name or says something like "in shop" or "shop project". It always tells you which folder it chose.

**Permissions.** Sessions run in Claude Code's `acceptEdits` mode: edits inside the project, and simple file commands there, go ahead without asking. Anything else that needs permission is sent to you with **Allow** and **Deny** buttons. No answer in 30 minutes means no. Your own Claude Code permission rules also apply, so commands you always allow run without asking.

To keep the runner on in the background on Linux, see [askback-runner.service](deploy/askback-runner.service).

## Limits

- **24-hour window.** WhatsApp lets a business number message you freely only within 24 hours of your last message. After that, askback sends a template (`hello_world` by default). Reply with anything and the waiting questions arrive. On your own number, set `template_name` and `template_lang` in `~/.askback/config.json` to an approved template.
- **Cost.** Meta includes 1,000 free service messages a month per number, then charges. Templates may cost extra. See [Meta's pricing](https://developers.facebook.com/documentation/business-messaging/whatsapp/pricing).
- **It doesn't answer permission prompts.** askback covers questions the agent chooses to ask, not the client's own "allow this command?" prompts.
- **Meta's AI rules.** Meta restricts AI providers from offering general-purpose assistants on this API. askback is a personal alert tool that you run for yourself, but Meta decides what its rules cover, so read its terms.

## Security

- Treat the token and app secret like passwords. They are saved in `~/.askback/config.json`, readable only by your user on macOS and Linux.
- Never send passwords or keys as answers: the agent, and its AI provider, will see them.
- Questions, answers and messages are stored unencrypted in `~/.askback/askback.db`. Messages are deleted after about 14 days.
- With the hook, a WhatsApp message can start work in an open Claude Code session. Claude Code's own permission rules still apply. Anyone who can use your WhatsApp can send these messages.
- The runner lets your WhatsApp start Claude Code on your computer and approve its commands. Lock your phone and WhatsApp, and only run it if you accept that. Projects' own Claude Code hooks and MCP servers run without a trust prompt.

## Develop

```bash
pip install -e ".[dev]"
pytest
```

MIT licence.
