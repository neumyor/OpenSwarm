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
| DeepSeek Harness | `dsh` | dsh 0.2.2, a DeepSeek model through a custom provider | ✅ Tested end to end |
| Antigravity CLI | `agy` | agy 1.5.18, its default Gemini model | ✅ Tested: edits, commits, swarm tools, resume (see below) |
| OpenCode | `opencode` | Unit-tested against `opencode run --format json` schema; live CLI run pending | ⚠️ Experimental (needs live run) |

All tests ran on macOS. Windows code paths exist but have never been run.

### Reasoning effort

Each worker can have its own `effort` (`add{effort:...}`, or `swarm{action:"model", name,
effort}` later); `models` lists the values for each harness. OpenSwarm passes the value
through; the CLI, or the model behind it, rejects one it does not take.

| Harness | How it is passed | Notes |
|---|---|---|
| Claude Code | `--effort <level>` | low, medium, high, xhigh, max |
| Codex | `-c model_reasoning_effort=<level>` | what the model accepts, e.g. low, medium, high, xhigh |
| DeepSeek Harness | `reasoningEffort` in the worker's model settings | needs `model` too; the model lists its effort ids |
| Antigravity CLI | `--effort <level>` | a model id ending in `-low`, `-medium`, `-high` or `-xhigh` already sets it; a different effort is refused |
| OpenCode | `--variant <level>` | model variant (e.g. low, medium, high, xhigh, max); a model id ending in `#<variant>` already sets it |

### A mixed swarm that worked

One swarm, four harnesses (December 2026):

- `weights`: a **Codex** author in its own git worktree, wrote one module and committed.
- `volumes`: a **DeepSeek Harness** author in its own git worktree, wrote another.
- `lengths`: an **Antigravity CLI** author in its own git worktree, wrote a third. Its
  first turn ended at once when a harmless `ls` was refused (see
  [Antigravity CLI](#antigravity-cli)); after read-only commands were allowed it
  finished the module in one more turn.
- `reviewer`: a **Claude Code** reviewer on `sonnet`, read each commit with
  `git -C <workspace> show <sha>`, checked the conversion factors, ran the doctests and
  approved all three.
- The coordinator merged the three branches; the doctests passed on `main`.

An earlier run with the first three harnesses (Codex, DeepSeek Harness, Claude Code)
went through 9 turns without a failure, including one round of review feedback.

The briefs are in [playbook.md](playbook.md#briefs-that-worked).

```text
swarm{action:"add", swarm_id:"new", title:"unitkit", name:"weights", backend:"codex", workspace:"worktree", brief:"..."}
swarm{action:"add", swarm_id:"<id>", name:"volumes", backend:"dsh", model:"<provider>/<model>", workspace:"worktree", brief:"..."}
swarm{action:"add", swarm_id:"<id>", name:"lengths", backend:"agy", workspace:"worktree", brief:"..."}
swarm{action:"add", name:"reviewer", backend:"claude", model:"sonnet", brief:"..."}
```

## What workers may do

Every worker may edit files in its own folders, use git and the swarm tools. Beyond that,
`OPENSWARM_WORKER_ALLOW` (default `web,run`) gives every worker the same two
capabilities, set once by the user. Nothing is granted while a swarm runs, so a swarm
never waits for a person to approve a permission:

- `web`: search and read the web.
- `run`: run any command (build a figure, run the tests, a script) inside the CLI's own
  sandbox, which writes only in the worker's folders. In Claude Code and Antigravity the
  sandbox also cannot read credentials (`~/.ssh`, `~/.aws`, `~/.config/gh`, …).

Each harness module turns them into its CLI's settings. All of this was tried live
(December 2026), including committing from a git worktree inside the sandbox:

| | `run` | `web` | Without `web` |
|---|---|---|---|
| Claude Code | `--settings` turns on its sandbox; sandboxed commands need no approval | `WebSearch`, `WebFetch`; the sandbox may reach any host | Commands are offline; no web tools |
| Codex | Always: commands run in `workspace-write` | The sandbox may reach the network; `web_search="live"` | Commands are offline. Codex's own search tool stays on |
| DeepSeek Harness | Always: commands run in `workspace-write` | On already | Its web tools and network stay on: dsh has no switch for them |
| Antigravity CLI | `--sandbox` and `command(*)` | Its `search_web` tool; commands stay offline | `search_web` stays on |
| OpenCode | `permission.bash = "allow"` via `OPENCODE_CONFIG_CONTENT` | `webfetch`, `websearch`, `codesearch` allowed | Web tools denied |

Without `run`, Claude Code workers may only run git (plus `OPENSWARM_CLAUDE_TOOLS`), and
Antigravity workers git and read-only commands (plus `OPENSWARM_AGY_TOOLS`).

**Why not a switch per worker:** permissions are command-line settings, so a grant
only takes effect on the next turn. A worker that needed one would stop, ask, and wait
for the coordinator, which only answers while it is waiting on the board. Giving everyone
the user's chosen set up front removes the wait; the sandbox is what keeps it safe.

**Lesson from real runs:** before this, Claude Code workers could run nothing but git. A
figure author edited its plotting script but could not render the figure, and research
workers could not open a web page: the coordinator ended up running their commands.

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

**Permissions (safe mode, the default):** edit files, the swarm tools, git commands
(including `git -C <dir> show/diff/log`, which reviewers use to read other workers'
worktrees), and, with `run`, every other command in Claude Code's sandbox:

```json
{"sandbox": {"enabled": true, "autoAllowBashIfSandboxed": true, "allowUnsandboxedCommands": false,
             "network": {"allowedDomains": ["*"]}},
 "permissions": {"deny": ["Read(~/.ssh)", "Read(~/.ssh/**)", "..."]},
 "skipWebFetchPreflight": true}
```

`network` and `skipWebFetchPreflight` come with `web` (WebFetch otherwise first asks
claude.ai whether a domain is safe, which fails behind other API providers). The sandbox
can write in the worker's folder and the folders passed with `--add-dir` (the main
checkout and the other workspaces), so commits from a git worktree work.
`OPENSWARM_CLAUDE_TOOLS` adds permission rules for commands that cannot run sandboxed,
comma-separated (`Bash(docker:*)`; `tests` adds common test and build commands).

**Lesson from a real run:** a 13-worker data-analysis swarm ran Claude workers before
`run` existed, with only the `tests` preset. They could write scripts but not run them,
so 66 posts were `[need-run]` requests for the coordinator to run a script and paste the
output back. With `run` (the default now) they run their own scripts in the sandbox.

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
3. *Commits failed again with a newer Codex* (0.167 alpha, December 2026): it keeps every
   `.git` folder read-only even when it is passed with `--add-dir`, though not the folders
   inside it. OpenSwarm now also passes the worktree's own git folder
   (`.git/worktrees/<name>`, which holds its index) and `.git/objects`, `.git/refs` and
   `.git/logs`, so authors in a worktree commit again. In a plain checkout the index sits
   in `.git` itself, so a Codex worker there cannot commit; give authors a worktree.

**Sandbox:** `workspace-write` in safe mode, online with `web`
(`sandbox_workspace_write.network_access=true`); `--dangerously-bypass-approvals-and-sandbox`
in full mode. The sandbox can read the whole disk, credentials included. Codex refuses some commands on its own (for example `rm -f`), whatever the
mode.

**Fork:** `fork:"<member>"` from another Codex worker uses `codex exec fork`. Not yet
tested live.

## DeepSeek Harness

**How it runs:** `dsh --profile headless --json --permission-mode workspace-write
--approval-policy never`, resumed with `--session-id`. The swarm's MCP server (and the
worker's model, if it has one) is attached with a Cordis patch file written next to the
swarm. Commands run in the `workspace-write` sandbox, which reaches the network, and its
`web_search` and `web_fetch` tools are on, whatever `OPENSWARM_WORKER_ALLOW` says:
disabling their plugins in the patch did not remove them.

**Model:** written `<provider>/<model>` as configured in this machine's dsh headless
profile. Provider names are whatever the user called them in dsh and differ from machine
to machine, so never copy one from an example: `swarm{action:"models"}` lists the pairs dsh
has (OpenSwarm reads them from `dsh --profile headless --dump-config`), and `add` or
`model` refuses a pair that is not on the list. dsh has no per-run model flag, so the
patch replaces the profile's default model.

**Lesson from a real run:** the profile's default route (a Gemini model) failed on the
first tool call because it rejects calls without a `thought_signature`. A DeepSeek model
handled tool calls, resume and commits without problems. If a dsh worker fails on its
first tool call with a provider error, change its model.

**Keys:** the headless profile switches dsh's credentials store off, so a headless dsh
only looks for provider keys in its environment. Keys saved through dsh (its Models
page, the desktop app) are in that store, and the harness that starts OpenSwarm rarely
has them exported. OpenSwarm's patch switches the store back on (`credentials`,
`disabled: false`), so workers use the keys saved in dsh; an exported variable works too.
When dsh is the coordinator, dsh removes credential variables from MCP servers: pass the
provider key through the MCP entry's env (see
[INSTALL.md](../INSTALL.md#deepseek-harness-dsh)).

**Lesson from a real run:** in a research swarm, every dsh worker failed three times in a
row: first `pi-ai provider "…" has no configured model …` (a provider/model pair copied
from an example in these docs), then `no credential for provider route "…"` (the right
pair, but the key was only in dsh's credentials store, which headless dsh had switched
off), then `no adapter registered for provider "deepseek"` (a guessed name). The
coordinator replaced them with Claude workers. Both causes are now handled: wrong pairs
are refused at `add` with the real list, and workers read the credentials store.

**Fork:** not supported (headless dsh refuses forked sessions).

## Antigravity CLI

**How it runs:** `agy --print=<prompt> --output-format stream-json`, resumed with
`--conversation <id>`. agy takes the prompt only as an argument (not on stdin), so the
daemon puts it on the command line.

**Which binary:** `$OPENSWARM_AGY_BIN` if set, else `agy` on PATH.

**Model:** the CLI's default, unless the worker has a `model` (`--model`; `agy models`
lists them).

**MCP server:** agy has no per-run MCP option; it reads one global file,
`~/.gemini/config/mcp_config.json`. Every agy worker uses the same `openswarm` entry
there: OpenSwarm starts each worker's `agy` with the worker's identity
(`OPENSWARM_DIR`, `OPENSWARM_MEMBER`) in its environment, agy passes its environment to
the MCP servers it starts (merged with the entry's own `env`), and the server binds to
that worker. If the entry is missing when the first agy worker starts, OpenSwarm adds
it; an existing entry is left alone. The same entry makes agy a coordinator when no
worker identity is set (see [INSTALL.md](../INSTALL.md#antigravity-cli-agy)).

**Permissions (safe mode, the default):** a headless agy denies every tool that would
ask, and `--mode accept-edits` does not apply in print mode. OpenSwarm passes allow
rules with `--settings`:

- `mcp(openswarm/*)` for the swarm tools;
- `write_file(<the worker's folder>)`, and the repository's git directory when it lies
  outside (a worktree), so it can edit and commit;
- `read_file(<folder>)` for the main checkout and the other workspaces;
- with `run`: `command(*)` and `--sandbox`. The sandbox lets commands write and read
  only the folders those rules name, keeps them offline, and refuses to run a command
  outside it (a headless agy cannot ask, so a `BypassSandbox` retry is denied);
- without `run`: `command(git …)` for the same git commands Claude workers get, and
  read-only commands (`ls`, `cat`, `grep`, `head`, …);
- `OPENSWARM_AGY_TOOLS`: more rules, comma-separated, such as `command(python3)`;
  `tests` adds the common test and build commands.

agy checks each part of a chained command (`ls && cat x || true`) on its own.

**Problems found on the first live runs, now handled by OpenSwarm:**

1. *Every swarm tool call failed* with "Invalid request parameters". agy sends tool
   arguments as a JSON string (`"arguments": "{\"since\": 0}"`) instead of an
   object, which the MCP library rejects. The `openswarm` server now accepts both.
2. *A refused tool ends the turn in silence.* When a headless agy is refused a command,
   it stops the whole turn without replying or posting, and the swarm goes quiet. In a
   test, one worker's first command (`ls -la && ls -la conv/`) was refused and it did
   nothing else. OpenSwarm now allows read-only commands, and reports a turn that was
   refused and ended empty as `[error] … agy was not allowed to run command "…"`,
   with a hint about `OPENSWARM_AGY_TOOLS`.
3. *Edits were refused* until the worker's folder got a `write_file(...)` rule.
4. *Commands ran in the wrong folder.* agy runs commands in the first folder given with
   `--add-dir`, not the one it started in, so a worker in a worktree ran `git commit` in
   the main checkout. OpenSwarm now grants the shared folders with `read_file(...)`
   rules instead of `--add-dir`.

**"I don't have access to the tools":** an agy worker sometimes ends a turn by saying it
has no file, shell or `openswarm` tools, right after using them, and stops half done. In
the runs where it happened, the turn's last model call had reached the model without the
conversation (a few thousand tokens of input, where the turn's earlier calls had tens of
thousands or more), so the cause is the model provider in front of agy. When such a turn
posts nothing, the coordinator's `[idle]` shows what the worker said last, and the
coordinator wakes it again: its files and conversation are kept, and it carries on.

**Full mode:** `--dangerously-skip-permissions`.

**Fork:** not supported (agy cannot fork a conversation).

## OpenCode

**How it runs:** `opencode run --format json`, resumed with `--session <id>` (and forked
with `--fork`). The prompt is sent on stdin. The swarm's MCP server and unattended
permission rules are passed inline through `OPENCODE_CONFIG_CONTENT`.

**Which binary:** `$OPENSWARM_OPENCODE_BIN` if set, else `opencode` on PATH.

**Model and variant:** written `<provider>/<model>` as listed by `opencode models` (and
`swarm{action:"models"}`), passed with `--model`. Reasoning effort is passed as a model
variant with `--variant <level>` (unless the model id already carries `#<variant>`).

**MCP server:** attached inline under `mcp.openswarm` (`type: "local"`) with the worker's
identity (`OPENSWARM_DIR`, `OPENSWARM_MEMBER`) in both `environment` and the process
environment. `OPENCODE_SERVER_PASSWORD` and `OPENCODE_SERVER_USERNAME` are stripped from
the worker environment so headless `opencode run` does not fail internal authentication.

**Permissions (safe mode, the default):**

- `openswarm_*` is allowed and `question` / `doom_loop` are denied so a headless turn
  never pauses for approval;
- `read` denies credential folders (`~/.ssh`, `~/.aws`, `~/.config/gh`, …);
- `external_directory` allows the shared workspaces and a worktree's outer `.git`
  directory so commits from a git worktree work, and denies other external paths;
- with `run`: `bash` is set to `"allow"`; without `run`: only safe git commands plus
  comma-separated patterns from `OPENSWARM_OPENCODE_TOOLS` (`tests` adds common test and
  build commands);
- with `web`: `webfetch`, `websearch`, and `codesearch` are allowed (denied without `web`).

**Full mode:** `permission: {"*": "allow", "question": "deny"}`.

**Fork:** `fork:"<member>"` passes `--session <id> --fork`.

**Status:** unit-tested against OpenCode's `--format json` event schema (`step_start`,
`tool_use`, `text`, `reasoning`, `step_finish`, `error`). End-to-end live verification
with an actual `opencode` CLI (session resume across fresh processes, unattended MCP
calls, worktree commits, and token streaming) is still needed before removing the
experimental note.

## Adding a harness

Each harness is one module in [`src/openswarm/harnesses/`](../src/openswarm/harnesses/)
(`claude.py`, `codex.py`, `dsh.py`, `agy.py`): the command line (`launch`), the outcome
(`parse`), the progress steps (`read_event`) and every quirk listed on this page live
there, and nowhere else. [ARCHITECTURE.md](ARCHITECTURE.md#add-a-worker-engine) lists
the interface and walks through a new one. Things worth
checking, from the harnesses above:

- Can the CLI resume a session by id, from a fresh process?
- Does its non-interactive mode reject MCP tool calls, and how do you allow them?
- Can it commit in a git worktree (the git directory is outside the worktree)?
- Does it pass its environment to the MCP servers it starts?
- Does its output stream show tool calls as they happen?
