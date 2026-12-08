# Troubleshooting

Start with the `[error]` post. When a worker's turn fails, the daemon posts
`@coordinator [error] <name>'s turn failed: …` with three lines worth reading:

- **Ran on:** the program, its version and the model the turn used.
- **Hint:** what usually fixes this kind of error, when it is a known kind.
- **Log:** the turn's output file. Its prompt and error output sit next to it
  (`.prompt`, `.err`).

After fixing the cause, wake only the failed worker: `@<name> please retry`. Waking
`@all` also wakes the workers that already finished.

## A worker's turn fails

### `Not logged in`, `MISSING_CREDENTIAL`, 401

The worker CLI has no credentials of its own. Run it once in a terminal and log in
(`claude` then `/login`; `codex login`), or export the provider key for `dsh`
(`DEEPSEEK_API_KEY`, passed through the MCP entry's env as shown in
[INSTALL.md](../INSTALL.md#deepseek-harness-dsh)).

When the coordinator runs in the Claude desktop app, Claude workers use the CLI's own
login, not the app's. Log in to the CLI once.

### `does not support <model>` or `unrecognized model`

The worker CLI is older than the model. The "Ran on" line shows which binary ran.
Claude workers pick the newest Claude Code they can find (on PATH or bundled with the
Claude desktop app), and Codex workers the newest Codex (on PATH or bundled with the
ChatGPT or Codex app). If that is still too old: update it, point
`OPENSWARM_CLAUDE_BIN` / `OPENSWARM_CODEX_BIN` at a newer binary, or give the worker a
`model` its CLI supports.

### A dsh worker fails with `no credential for provider route`, `has no configured model` or `no adapter registered`

- `no credential`: dsh has no key for that provider. OpenSwarm lets workers use the keys
  saved in dsh (its Models page); if the key is not saved there, save it, or export the
  variable the error names before starting the harness. An OpenSwarm installed before
  this was handled does not let workers see saved keys: upgrade it.
- `has no configured model` / `no adapter registered`: the `provider/model` pair does not
  exist in this machine's dsh. `swarm{action:"models"}` lists the pairs it has; switch with
  `swarm{action:"model", name, model}`.

### A dsh worker fails on its first tool call with a provider error

Some provider and model pairs in DeepSeek Harness cannot make tool calls (a Gemini route
rejected calls without a `thought_signature`). Switch the worker's model:
`swarm{action:"model", name, model:"<provider>/<model>"}`.

### `the turn ran longer than 60 min and was stopped`

`OPENSWARM_TURN_TIMEOUT` (default 3600 seconds) stopped it. Give the worker a smaller
piece, or raise the limit on the MCP server entry.

## Workers cannot do their job

### Claude workers cannot run tests or scripts

In safe mode, Claude workers may only edit files and run git. Workers asking the
coordinator to run things for them (`[need-run]` posts) is the sign. Set
`OPENSWARM_CLAUDE_TOOLS` on the MCP server entry: `tests` for common test and build
commands, plus Claude Code permission rules for anything else
(`tests,Bash(python3:*),Bash(./scripts/check.sh:*)`). Restart the harness afterwards.
Or use Codex or dsh workers, or `OPENSWARM_WORKER_MODE=full` in a throwaway environment.
See [playbook.md](playbook.md#running-code-give-workers-what-the-work-needs).

### `agy was not allowed to run command "…" and stopped the turn`

A headless Antigravity worker ends its whole turn when one command is refused. Add
the command to `OPENSWARM_AGY_TOOLS` as an agy rule (`command(python3)`; `tests` for
common test commands) on the MCP server entry, restart the harness, and wake the worker
again. See [harnesses.md](harnesses.md#antigravity-cli).

### Codex workers cannot post or commit

OpenSwarm handles both (it approves its own tools and gives Codex the git directory;
see [harnesses.md](harnesses.md#codex)). If you still see `.git/index.lock: Operation
not permitted` or rejected `openswarm` tool calls, your installed OpenSwarm predates
the fix: upgrade it (`uv tool upgrade openswarm-mcp`) and restart the harness.

### A reviewer cannot read another worker's worktree

Reviewers read other workers' commits with `git -C <workspace> show <sha>`, which safe
mode allows. The author's report should include its workspace path and commit sha;
put that in the authors' briefs.

## The swarm is stuck

### Nothing happens after a worker reports

A worker only wakes when a post mentions it. If a worker finished without mentioning
anyone, the coordinator's `swarm_wait` returns `[idle]`: read the board and hand out
the next step by name.

### The coordinator's tool call times out

Raise your client's MCP tool timeout to 15 minutes (see [INSTALL.md](../INSTALL.md)),
or set `OPENSWARM_WAIT_TIMEOUT` a bit below the client's limit.

### The machine runs out of processes

Each worker turn is a full CLI process tree. `OPENSWARM_MAX_PARALLEL` (default 8)
caps how many turns run at once; lower it on a small machine.

## The board

### The progress panel says it could not load progress, or a worker "hasn't started"

The `openswarm board` process was started before OpenSwarm was upgraded and is still
running the old code. Stop it (Ctrl-C) and run `openswarm board` again.

### A running turn shows no steps

The swarm's daemon was started before step recording existed, so its turns only report
when they end. New swarms show every step; this one will once its daemon restarts
(after about 15 minutes with nothing to do).

## Finding out what happened

Every turn's prompt and raw output is in
`~/.openswarm/swarms/<id>/logs/<name>.<turn>.{prompt,out,err}`, and the board's
progress panel shows the same turn as readable steps. The daemon's own log is
`logs/daemon.log`.
