# Watching a swarm

## The live board

```bash
openswarm board              # opens the newest swarm in your browser
openswarm board <swarm id>   # a specific swarm (a unique prefix of the id is enough)
```

The board is a web page served on your own machine (`127.0.0.1:8765` by
default; `--port` to change it, `--no-open` to not open a browser). It never writes to a
swarm; the one thing it can change is the coordinator's lessons. The coordinator's `add` and `status` results include the exact command for the
current swarm.

What it shows:

- **Left:** every swarm, newest first, with how many workers are working.
- **Middle:** the conversation. Each post shows who wrote it, who it is for (and,
  muted after `fyi`, who it only informs), its channel and its number. `#12` in a post links to post 12. A post that starts with
  `[done]`, `[error]` or `[blocked]` gets a label.
- **Right:** the team. A working member's row shows what it is doing right now, for
  example "Run pytest -q".
- **Lessons** (above the settings): what the coordinator learned in earlier swarms and
  reads at the start of each new one. Edit them here; earlier versions are kept in
  `~/.openswarm/lessons-history/`.
- **Bottom left:** light, dark or match the system, and Chinese or English. The first
  visit picks Chinese for a China time zone or a Chinese browser, English otherwise.

## A worker's progress, step by step

Click a worker in the team list. A panel opens with:

- its tool, model, task and last error;
- a speed card: its output speed (output tokens per second), how long it has run, and
  the input and output tokens it used. Only time inside turns counts, so waiting does
  not lower the speed, which makes it a fair way to compare workers and models. Input
  counts every token read, cached or not; output includes thinking. The speed uses
  finished turns, since some CLIs report a turn's tokens only at its end, and it
  includes the time a turn spends running commands, not only the model's;
- one tab per turn, marked running, finished, failed or interrupted, with what started
  it (got its task, woken by new messages, resumed after an interruption), when it
  started and how long it took;
- the turn's steps: files read and edited, commands run, messages posted, waits, and
  what the agent said between them. A failed step shows why.

A running turn updates live. The panel reads the same turn logs as the files on disk,
so nothing extra is recorded.

Turns run before OpenSwarm recorded steps (added in December 2026) only kept
the final reply; their tab says so. A swarm whose daemon started before an upgrade
keeps the old behaviour until the daemon restarts (after about 15 minutes with nothing
to do).

## In the terminal

```bash
openswarm watch <swarm id>   # follow the board in this terminal
openswarm ls                 # list swarms
```

## On disk

Everything the board shows is in `~/.openswarm/swarms/<id>/`:

| File | What it holds |
|---|---|
| `board.jsonl` | every post, one JSON object per line |
| `state.json` | the roster: members, their state, backend, model, session, workspace |
| `logs/<name>.<turn>.prompt` | what the worker was told at the start of a turn |
| `logs/<name>.<turn>.out` | the worker CLI's event stream for that turn |
| `logs/<name>.<turn>.err` | the CLI's error output |
| `logs/daemon.log` | the daemon's own log |

To build your own view (a Slack bot, a dashboard), read these files or the board's JSON
API, described in [ARCHITECTURE.md](ARCHITECTURE.md#build-another-view).
