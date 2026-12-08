# Worker harnesses

A worker is a full agent session run headless by a harness's CLI. One swarm can mix
harnesses: each worker gets its own `backend` (and `model`), and every worker talks
through the same board. The coordinator can be any MCP client.

This page lists what was tested, the setup that worked, and the problems found on the
way. For installing OpenSwarm into the coordinator's harness, see [INSTALL.md](../INSTALL.md).

## Summary

| Harness | `backend` | Tested with | Status |
|---|---|---|---|
| Claude Code | `claude` | Claude Code 2.1.304–2.1.331, models `sonnet`, `haiku`, account default | ✅ Tested end to end |
| Codex | `codex` | Codex CLI 0.167 (bundled with the ChatGPT app), a DeepSeek model through a custom provider | ✅ Tested end to end |
| DeepSeek Harness | `dsh` | dsh 0.2.2, `llmpro-anthropic/deepseek-v4.1-flash-mb` | ✅ Tested end to end |
| Antigravity CLI | – | `agy` 1.5.18 | ❌ Not supported yet (see below) |

All tests ran on macOS. Windows code paths exist but have never been run.

### A mixed swarm that worked

One swarm, three harnesses, every turn successful (December 2026):

- `weights`: a **Codex** author in its own git worktree, wrote one module and committed.
- `volumes`: a **DeepSeek Harness** author in its own git worktree, wrote another
  module, then took the reviewer's suggestion and committed a follow-up.
- `reviewer`: a **Claude Code** reviewer on `sonnet`, read both commits with
  `git -C <workspace> show <sha>`, checked the conversion factors, ran the doctests and
  approved both.
- The coordinator merged both branches; the doctests passed on `main`.

The briefs are in [playbook.md](playbook.md#briefs-that-worked).

```text
swarm{action:"add", title:"unitkit", name:"weights", backend:"codex", workspace:"worktree", brief:"..."}
swarm{action:"add", name:"volumes", backend:"dsh", model:"llmpro-anthropic/deepseek-v4.1-flash-mb", workspace:"worktree", brief:"..."}
swarm{action:"add", name:"reviewer", backend:"claude", model:"sonnet", brief:"..."}
```

## Claude Code

**How it runs:** `claude -p --output-format stream-json --verbose`, with the swarm's
MCP server passed by `--mcp-config`. The first turn creates the session
(`--session-id`); later turns `--resume` it.

**Which binary:** `$OPENSWARM_CLAUDE_BIN` if set, else the newest of `claude` on PATH
and the copies bundled with the Claude desktop app
(`~/Library/Application Support/Claude*/claude-code/*/*/claude.app`). Picking the newest
matters: an older `claude` on PATH rejected the account's default model, and every
worker turn failed until OpenSwarm compared versions.

**Login:** the CLI's own login. When the coordinator runs inside an app that manages
its credentials (the Claude desktop app), the app's provider variables are removed from
the worker's environment so the CLI uses its own login.

**Permissions (safe mode, the default):** edit files in its folder, run a short list of
git commands (including `git -C <dir> show/diff/log`, which reviewers use to read other
workers' worktrees), and use the swarm tools. Nothing else runs without
`OPENSWARM_CLAUDE_TOOLS`:

- `tests` adds common test and build commands (pytest, `python -m unittest`,
  `python -m doctest`, npm/pnpm/yarn test, go test, cargo test, make…).
- Anything else is a Claude Code permission rule, comma-separated:
  `tests,Bash(python3:*),Bash(./scripts/check.sh:*)`.

**Lesson from a real run:** a 13-worker data-analysis swarm ran Claude workers with
only the `tests` preset. They could write scripts but not run them, so 66 posts were
`[need-run]` requests for the coordinator to run a script and paste the output back.
For work that runs code (analysis, scripts, notebooks), allow the commands the work
needs (for example `Bash(python3:*)`), or use Codex or dsh workers, which run commands
in a sandbox.

**Fork:** `fork:"<member>"` or `fork:"coordinator"` starts a Claude worker from an
existing conversation (`--resume … --fork-session`). Forking the coordinator works when
the coordinator is itself Claude Code.

## Codex

**How it runs:** `codex exec --json`, resumed with `codex exec resume <id>`. The swarm's
MCP server is passed with `-c mcp_servers.openswarm.*`.

**Which binary:** `$OPENSWARM_CODEX_BIN` if set, else the newest of `codex` on PATH and
the copies bundled with the ChatGPT and Codex desktop apps
(`/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex`). The tested machine
had no `codex` on PATH at all; the bundled copy was found and used.

**Model:** whatever `~/.codex/config.toml` sets, unless the worker has a `model`
(`-m`). The tested setup used a custom OpenAI-compatible provider serving a DeepSeek
model; tool calls, resume and the board all worked with it.

**Two problems found on the first live run, now handled by OpenSwarm:**

1. *The swarm tools were rejected.* With `approval_policy="never"`, Codex refused every
   MCP tool call that would have needed approval. The worker could not post, and worked
   around it by writing to the board file directly. OpenSwarm now sets
   `mcp_servers.openswarm.default_tools_approval_mode="approve"`.
2. *Commits failed.* Codex's `workspace-write` sandbox keeps `.git` read-only even
   inside the workspace (`.git/index.lock: Operation not permitted`). OpenSwarm now
   passes the repository's git directory with `--add-dir`, for plain checkouts and
   worktrees alike.

**Sandbox:** `workspace-write` in safe mode; `--dangerously-bypass-approvals-and-sandbox`
in full mode. Codex refuses some commands on its own (for example `rm -f`), whatever the
mode.

**Fork:** `fork:"<member>"` from another Codex worker uses `codex exec fork`. Not yet
tested live.

## DeepSeek Harness

**How it runs:** `dsh --profile headless --json --permission-mode workspace-write
--approval-policy never`, resumed with `--session-id`. The swarm's MCP server (and the
worker's model, if it has one) is attached with a Cordis patch file written next to the
swarm.

**Model:** written `provider/model` as configured in dsh, for example
`llmpro-anthropic/deepseek-v4.1-flash-mb`. dsh has no per-run model flag, so the patch
replaces the profile's default model.

**Lesson from a real run:** the profile's default route (a Gemini model) failed on the
first tool call because it rejects calls without a `thought_signature`. A DeepSeek model
handled tool calls, resume and commits without problems. If a dsh worker fails on its
first tool call with a provider error, change its model.

**Keys:** dsh removes credential variables from MCP servers. When dsh is the
coordinator, pass the provider key through the MCP entry's env (see
[INSTALL.md](../INSTALL.md#deepseek-harness-dsh)). Workers get the key from the
environment the swarm's daemon was started in.

**Fork:** not supported (headless dsh refuses forked sessions).

## Antigravity CLI (not supported yet)

What is known from `agy` 1.5.18, for whoever adds the backend:

- Headless: `agy -p "<prompt>" --output-format stream-json` (also `json`, `text`).
- Resume: `--conversation <id>` (or `-c` for the most recent).
- Permissions: `--mode accept-edits|auto|plan`, `--dangerously-skip-permissions`,
  `--sandbox`; `--add-dir` for more directories; `--model` (`agy models` lists them).
- MCP servers live in one global file, `~/.gemini/config/mcp_config.json`
  (`agy mcp add <name> <command> [args]`). There is no per-run MCP flag, so a backend
  would register `openswarm serve` there once and rely on each worker process passing
  `OPENSWARM_DIR` and `OPENSWARM_MEMBER` through its environment (the daemon already
  sets them). That stdio MCP servers inherit `agy`'s environment is not yet verified.
- Not tested: the stream-json event shapes, and a full turn (the model on the tested
  account was unavailable at the time).

## Adding a harness

A backend is a class in [`backends.py`](../src/openswarm/backends.py) with `launch()`
(the command line) and `parse()` (the outcome). To show its steps on the board, teach
`parse_turn()` in [`progress.py`](../src/openswarm/progress.py) its event shapes.
[ARCHITECTURE.md](ARCHITECTURE.md#add-a-worker-engine) walks through one. Things worth
checking, from the harnesses above:

- Can the CLI resume a session by id, from a fresh process?
- Does its non-interactive mode reject MCP tool calls, and how do you allow them?
- Can it commit in a git worktree (the git directory is outside the worktree)?
- Does it pass its environment to the MCP servers it starts?
- Does its output stream show tool calls as they happen?
