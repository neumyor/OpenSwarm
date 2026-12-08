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

### `[stalled]`, or a turn `stopped: no output and no CPU use for …`

A turn is stopped only when it does nothing: no new output and no CPU use for
`stall_minutes` (default 20), then `grace_minutes` (default 10) after the `[stalled]`
post. Long builds, test runs and training keep the CPU busy and are not stopped.
What gets stopped is usually a command waiting for input, a server or `tail -f` run in
the foreground, or a call that hangs.

- The coordinator decides, without the user: after `[stalled]`, look at the worker's
  steps on the board; if it is working, raise its limits:
  `swarm{action:"limits", name, limits:{"stall_minutes": 60}}`. This applies at once,
  also to the running turn.
- If a stop was wrong, raise that worker's limits the same way and @mention it to
  continue: its conversation is kept.
- To change the starting values for every worker, set
  `OPENSWARM_STALL_MINUTES`, `OPENSWARM_STALL_GRACE_MINUTES` or
  `OPENSWARM_MAX_TURN_MINUTES` on the MCP server entry.
- Better: brief workers to start long jobs in the background with a log file and end
  their turn, instead of holding one turn for hours.

### `stopped: the turn ran longer than …`

`max_minutes` (default 360, `0` for none) caps any turn, however busy. Raise it for that
worker with `swarm{action:"limits", name, limits:{"max_minutes": 0}}`, or split the work.

## Workers cannot do their job

### A worker cannot run a command or reach the web

Workers run commands in their CLI's sandbox and use the web unless
`OPENSWARM_WORKER_ALLOW` leaves `run` or `web` out (`status` shows `worker_access`). If
workers ask the coordinator to run things for them (`[need-run]`), check that setting on
the MCP server entry and that your OpenSwarm is up to date (`uv tool upgrade
openswarm-mcp`), then restart the harness.

A command refused inside the sandbox (`Operation not permitted`) is writing or reading
outside the worker's folders. That is the sandbox working; brief the worker to keep its
files in its own folder. For a command that cannot run sandboxed at all (`docker`), add a
permission rule: `OPENSWARM_CLAUDE_TOOLS=Bash(docker:*)` for Claude workers, or give the
step to a Codex or dsh worker. See [harnesses.md](harnesses.md#what-workers-may-do).

### `agy was not allowed to run … and stopped the turn`

A headless Antigravity worker ends its whole turn when one tool call is refused. With
`run` (the default) every command is allowed inside its sandbox, so this means it asked
to leave the sandbox (`unsandboxed`) or to read a folder outside its own. Without `run`,
add the command to `OPENSWARM_AGY_TOOLS` as an agy rule (`command(python3)`; `tests` for
common test commands). Restart the harness and wake the worker again. See
[harnesses.md](harnesses.md#antigravity-cli).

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
