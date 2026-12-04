# Installing OpenSwarm (instructions for AI agents)

You are an AI agent and a user has asked you to install OpenSwarm from
`https://github.com/neumyor/OpenSwarm`. Follow these steps in order. Run every
command yourself. Do not ask the user anything unless a step tells you to.

OpenSwarm is an MCP server. You register one command with the user's agent
client (the "harness"), and the client starts the server when it needs it. Nothing
runs in the background until a swarm is started.

---

## Step 1: Check the prerequisites

```bash
uv --version
```

If `uv` is missing, install it, then run `uv --version` again:

- macOS / Linux: `curl -LsSf https://astral.sh/uv/install.sh | sh` (then open a new shell, or `source $HOME/.local/bin/env`)
- Windows (PowerShell): `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`

Download OpenSwarm and check that it runs. This also caches it, so the first
start inside the client is fast:

```bash
uvx --from git+https://github.com/neumyor/OpenSwarm openswarm --version
```

Expected output: `openswarm <version>`.

## Step 2: Find the worker CLIs

Workers are headless agent CLIs. At least one must be installed **and logged in**:

```bash
claude --version   # Claude Code
codex --version    # OpenAI Codex
dsh --version      # DeepSeek Harness
```

For each CLI that exists, run a quick headless check:

| CLI | Check | Works if |
|---|---|---|
| `claude` | `claude -p "Reply with OK"` | it prints OK |
| `codex` | `codex exec --skip-git-repo-check "Reply with OK"` | it prints OK |
| `dsh` | `dsh --profile headless "Reply with OK"` | it prints OK (needs `DEEPSEEK_API_KEY` or a provider key in the environment) |

If the `dsh` check works but dsh workers later fail on their first tool call with a
provider error, the profile's default model does not handle tool calls. Tell the
user to give dsh workers another model (`provider/model` from their dsh profile).

Pick the **worker backend**, written as `<BACKEND>` below:

1. The CLI of the harness you are running in, if it passed the check (Claude Code → `claude`, Codex → `codex`, DeepSeek Harness → `dsh`).
2. Otherwise, the first one that passed, in the order `claude`, `codex`, `dsh`.
3. If none passed, stop and tell the user: "OpenSwarm needs one of Claude Code, Codex or DeepSeek Harness installed and logged in to run workers. Install one, log in, and ask me again."

## Step 3: Register the MCP server with the harness

Use the section for the harness **you are running in**. If OpenSwarm is already
registered under the name `openswarm`, replace that entry rather than adding a second one.

### Claude Code

```bash
claude mcp add openswarm -s user -e OPENSWARM_BACKEND=<BACKEND> -- uvx --from git+https://github.com/neumyor/OpenSwarm openswarm serve
```

Check with `claude mcp list`: the list should show `openswarm`.

### Codex

```bash
codex mcp add openswarm --env OPENSWARM_BACKEND=<BACKEND> -- uvx --from git+https://github.com/neumyor/OpenSwarm openswarm serve
```

Then open `~/.codex/config.toml`, find the `[mcp_servers.openswarm]` table that the
command created, and add this line inside it. It lets the coordinator's wait run
longer than Codex's default 60-second tool limit:

```toml
tool_timeout_sec = 900
```

Check with `codex mcp list`.

### DeepSeek Harness (dsh)

The user patch layer for every profile is `$DSH_HOME/cordis.patch.yml`, and
`DSH_HOME` defaults to `~/.dsh`. Add this entry to the YAML list in that file
(create the file if it does not exist). If the file already exists,
**append** the entry to its list; do not overwrite other entries:

```yaml
- insert:
    - id: openswarm
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: openswarm
        transport: stdio
        command: uvx
        args: ['--from', 'git+https://github.com/neumyor/OpenSwarm', 'openswarm', 'serve']
        cwd: !!js process.cwd()
        toolCallTimeoutMs: 900000
        env:
          OPENSWARM_BACKEND: <BACKEND>
          DEEPSEEK_API_KEY: !!js process.env.DEEPSEEK_API_KEY
```

dsh removes credential variables from MCP servers, so keep the
`DEEPSEEK_API_KEY` line when the workers are dsh. If your dsh provider uses a
different key variable, pass that one the same way.

### Gemini CLI

Add this to `mcpServers` in `~/.gemini/settings.json`. Create the key if it is
missing and keep any other servers:

```json
"openswarm": {
  "command": "uvx",
  "args": ["--from", "git+https://github.com/neumyor/OpenSwarm", "openswarm", "serve"],
  "env": { "OPENSWARM_BACKEND": "<BACKEND>" },
  "timeout": 900000
}
```

### Cursor

Add the same `openswarm` entry (without `timeout`) to `mcpServers` in `~/.cursor/mcp.json`.

### Claude Desktop

Add the same entry (without `timeout`) to `mcpServers` in
`~/Library/Application Support/Claude/claude_desktop_config.json` (macOS) or
`%APPDATA%\Claude\claude_desktop_config.json` (Windows).

### Windsurf

Add the same entry (without `timeout`) to `mcpServers` in `~/.codeium/windsurf/mcp_config.json`.

### OpenCode

Add this to `mcp` in `~/.config/opencode/opencode.json`:

```json
"openswarm": {
  "type": "local",
  "command": ["uvx", "--from", "git+https://github.com/neumyor/OpenSwarm", "openswarm", "serve"],
  "environment": { "OPENSWARM_BACKEND": "<BACKEND>" }
}
```

### Any other MCP client

Register a stdio server named `openswarm` with command `uvx`, args
`--from git+https://github.com/neumyor/OpenSwarm openswarm serve`, and env
`OPENSWARM_BACKEND=<BACKEND>`. If the client stops tool calls after a fixed
time, either raise that limit to 15 minutes or add env
`OPENSWARM_WAIT_TIMEOUT=<seconds a bit below the limit>`.

## Step 4: Optional settings

Add these as extra env entries next to `OPENSWARM_BACKEND`, and only when the user asks:

| Env | Effect |
|---|---|
| `OPENSWARM_WORKER_MODE=full` | Workers skip all permission prompts. Use only in a disposable checkout or container. |
| `OPENSWARM_CLAUDE_TOOLS=Bash(pytest:*),Bash(npm test:*)` | Extra tools Claude workers may use in safe mode. |
| `OPENSWARM_WAIT_TIMEOUT=50` | Shorter coordinator waits for clients with strict tool time limits. |

## Step 5: Tell the user

Say this, filling in the parts in angle brackets:

> OpenSwarm is installed for <harness>. Workers will run on <BACKEND>.
> Restart <harness> (or reload its MCP servers) so the `openswarm` tools appear.
> Then ask for a swarm, for example: "Use a swarm to add tests for every module
> in src/: one worker per module and a verifier." To watch it live, run
> `uvx --from git+https://github.com/neumyor/OpenSwarm openswarm board`.

After the restart, you can check the install yourself: you should have the tools
`swarm`, `post_message`, `read_board` and `swarm_wait`.

## Uninstall

- Claude Code: `claude mcp remove openswarm -s user`
- Codex: `codex mcp remove openswarm`
- Other clients: delete the `openswarm` entry from the config file.
- Swarm history is kept in `~/.openswarm/`. Delete that folder to remove it.
