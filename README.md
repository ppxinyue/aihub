# aihub

**English** | [中文](README.zh-CN.md)

<p align="center">
  <img src="assets/hero-carousel.svg" alt="aihub — Local Multi-Agent Hub Showcase" width="100%">
</p>
<p align="center">
  <a href="assets/banner-pixelart.jpg">Pixel Art</a> ·
  <a href="assets/banner-infographic.jpg">Architecture</a> ·
  <a href="assets/banner-blueprint.jpg">Blueprint</a>
</p>

A local hub that lets the AI coding agents on your machine (**Claude Code**, **Codex**, **Antigravity**, **DeepSeek Harness**) share context and work together in one group chat — you can also think of it as a lightweight, practical take on the **DeepSeek SuperAgent** idea.

### Why aihub? (vs. typical AI group chats)

1. **Full Agents, Not Just Models** — `aihub` connects complete coding agents (e.g., **Antigravity** rather than just a Gemini model, **Claude Code** rather than just a raw LLM API). Every member keeps its full agent harness, tools, MCPs, and local resources — whatever the native client can do, it can do here.
2. **Native Client Sessions** — At its core, `aihub` is a local message forwarder over your existing clients. Every group session is stored natively in each agent's own history (**Codex**, **Claude Code**, **DeepSeek Harness**, **Antigravity**), so you can inspect or resume it directly in the original client/CLI anytime.

- **Shared Hub (MCP)** — Shared notebook and mailbox across all agents in a single local SQLite database.
- **Zero Dependencies, Local-Only** — Pure Python 3.8+ standard library, no API keys needed (uses your existing agent logins), binds to `127.0.0.1` only. Works on macOS, Linux, and Windows.

> *Note: The web UI and [detailed configuration docs](docs/configuration.md) are currently in Chinese.*

## Install

Requires **Python 3.8+**, **Node.js 14+** (for npm install), and at least one installed & logged-in agent.

### Option 1: Let your agent install it (recommended)

Paste this prompt into any agent you already use:

```text
Please install and start aihub (https://github.com/ppxinyue/aihub) on this machine:
1. Check `node --version` and Python 3.8+ (`python3 --version` on macOS/Linux, `py -3 --version` on Windows). Stop and tell me if either is missing.
2. Run `npm install -g aihub-chat@latest`.
3. Run `aihub setup --yes` to scan installed agents and register aihub (backups are created automatically). Report the result for each agent.
4. Run `aihub chat --detach` to start the web UI in the background and share the printed URL.
5. Remind me to restart any already-open agent apps so they pick up aihub.
If any step fails, show me the exact error without working around it.
```

### Option 2: Run two commands

```bash
npm install -g aihub-chat@latest
aihub chat
```

Or try without installing globally: `npx aihub-chat@latest chat`.

### Option 3: Install as a DeepSeek Harness (`dsh`) plugin

Embeds the full **aihub** multi-agent group chat in DeepSeek Harness's left sidebar, adds a right-sidebar panel for shared notes / inbox / todos, and registers native `aihub_*` tools directly inside DSH:

- **DeepSeek Harness Desktop (0.2.x):**
  1. Open DeepSeek Harness and go to the **Plugins** install screen.
  2. Enter `aihub-chat` and click **Install**.
  3. Fully quit and reopen DeepSeek Harness — **aihub** appears in the left sidebar.
- **DeepSeek Harness CLI (`web` / `tui` profile):**
  ```bash
  dsh plugin --profile web add aihub-chat@latest
  ```

<details>
<summary>No Node.js? Install with git</summary>

```bash
git clone https://github.com/ppxinyue/aihub ~/.aihub
python3 ~/.aihub/src/aihub.py setup   # Windows: py -3 $HOME\.aihub\aihub.py setup
aihub chat
```

</details>

> Restart already-open agent apps once after setup so they load the `aihub` MCP server. Run `aihub setup --dry-run` to preview config changes first.

## Usage

Open `http://127.0.0.1:8765/`, create a group with a working directory, and `@mention` agents:

| Syntax | Action |
|---|---|
| `@claude` `@codex` `@agy` `@dsh` | Spawn a new member (new native session) and send the message |
| `@claude:opus` or `@claude opus` | Spawn a new member with a specific model |
| `@claude-1` | Continue an existing member's session |
| Reply to an agent's message | Continue that member's session (or quote it when `@mention`ing someone else) |
| Multiple `@mentions` in one message | Fan out to each agent in parallel |
| Agent `@mentions` another member | Automatically relays to that group member (ignores code/quotes, with configurable max-hop loop guard in Settings) |

Aliases: `@cc` → claude · `@gpt` `@chatgpt` `@openai` → codex · `@gemini` `@antigravity` `@google` → agy · `@ds` `@deepseek` → dsh.

### Slash Commands

Type `/` in the chat input for autocomplete:

| Command | Action |
|---|---|
| `/new <agent> [model] [name]` | Add a member with a specific agent, model (`default` for default), and optional name (e.g. `/new claude opus reviewer`) |
| `/rename <member> <new-name>` | Rename an idle member in the current group |
| `/reset <member>` | Clear a member's saved session so the next message starts a fresh conversation |
| `/remove <member>` | Remove an idle member from the current group; its past messages stay and its own agent session is untouched |
| `/stop [member\|all]` | Stop a running/queued member, or stop all active members (default `all`) |
| `/members` | List current group members, models, and live status |
| `/todo <text>` | Quickly add a global todo item |
| `/help` | Show available slash commands in the chat |

Also supports image/file drag-and-drop & paste (`.aihub-uploads/`), stopping running turns, renaming members, pinning/archiving/hiding groups, cross-group search, and global todos.

**Permissions:** Each group can be set to **Standard** (edits in workspace; approval-gated actions are auto-denied in headless mode) or **Full** (all actions auto-approved — use only in trusted directories).

## Supported Agents

| Agent | Mention | Requirement | Hub Integration |
|---|---|---|---|
| [Claude Code](https://claude.com/claude-code) | `@claude` | `claude` CLI | MCP (`~/.claude.json`) |
| [Codex](https://developers.openai.com/codex) | `@codex` | `codex` CLI or ChatGPT desktop | MCP (`~/.codex/config.toml`) |
| [Antigravity](https://antigravity.google) | `@agy` | `agy` CLI | MCP (`~/.gemini/config/mcp_config.json`) |
| DeepSeek Harness | `@dsh` | `dsh` CLI or desktop app | CLI instructions (`~/.dsh/AGENTS.md`) |

## CLI

```bash
aihub chat [--port 8765] [--no-open]   # Start web UI (foreground)
aihub chat --detach | --stop           # Run in background / stop
aihub chat --scan                      # List detected agents & models
aihub setup [--dry-run] [--yes] [--remove]

aihub                                  # Hub overview (unread messages + recent notes)
aihub search [query] [--tag tag]       # Search shared notes
aihub get "key"                        # Read a note
aihub save "key" "content" [--append]  # Save or append a note
aihub send <agent|all> "message"       # Send a message
aihub inbox [--all]                    # Read inbox
```

## Update & Uninstall

```bash
# Update
npm install -g aihub-chat@latest && aihub chat --stop && aihub chat

# Uninstall (workspace files in ~/Documents/aihub-groups/ are untouched)
aihub chat --stop && aihub setup --remove && npm uninstall -g aihub-chat && rm -rf ~/.aihub
```

## More

- [Development and CI](docs/development.md)

- [Configuration & Troubleshooting (中文)](docs/configuration.md)
- CI exercises the CLI and HTTP API on Windows with simulated agents.
- License: [MIT](LICENSE)
