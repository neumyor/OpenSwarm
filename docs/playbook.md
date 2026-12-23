# Running a good swarm

The coordinator's playbook arrives with the `openswarm` tools, so a coordinator
already knows the rules. This page adds what was learned from real runs: what worked,
and what went wrong. Every example below happened.

## When a swarm helps

A swarm pays off when a task splits into pieces that can move at the same time
without touching the same files: one module each, one question each, one paper each.
Each worker is a full agent session, so a swarm of four costs about four agent runs.
Waiting workers cost nothing.

It does not pay off for one tightly coupled change, or when every step needs the
result of the step before it. Then one agent is cheaper and just as fast.

## Team shapes that worked

| Run | Team | Result |
|---|---|---|
| A small library, 3 modules | 3 authors in worktrees, 1 reviewer, a shared channel | About 4 minutes, 12 posts. The reviewer caught a real bug (a doctest that expected single spaces when the code kept double spaces) and sent it back by name; the author fixed it. |
| Unit conversions, 2 modules | 2 DeepSeek Harness authors in worktrees, 1 Claude Code reviewer | The reviewer passed one module and sent the other back with two specific fixes (a misnamed constant, a wrong comment); fixed in one more turn. |
| Unit conversions, 2 modules, 3 harnesses | 1 Codex author, 1 DeepSeek Harness author, 1 Claude Code reviewer | 9 turns, no failures; both passed review and merged. |
| Unit conversions, 3 modules, 4 harnesses | 1 Codex, 1 DeepSeek Harness and 1 Antigravity CLI author, 1 Claude Code reviewer | All three passed review and merged. See [harnesses.md](harnesses.md#a-mixed-swarm-that-worked). |
| A paper survey | 6 readers (`tasks`, one slice each), 1 verifier, 1 synthesizer | Readers worked in parallel; the synthesizer wrote the survey from their posts. |
| A data-analysis project | 13 Claude Code workers (data, engines, strategies, a verifier, an advisor, a report writer) | 140 posts, 62 turns. Worked, but see the lesson on running code below. |

What these have in common:

- **One owner per file or piece.** Briefs name exactly which files a worker owns and
  say "do not touch anyone else's files".
- **Authors get their own worktree** (`workspace:"worktree"`), commit there, and report
  the commit sha. Reviewers and readers stay in the shared checkout.
- **One reviewer for two to four authors.** The reviewer does not edit; it sends
  problems back to the author by name, with the line and the reason.
- **The coordinator merges.** Authors commit on their branches; when the reviewer
  approves, the coordinator (or a worker it names) merges and runs the checks once more
  on the merged result.

## Briefs that worked

A worker has not seen your conversation. Its brief is everything it knows. These are
the briefs from the three-harness run, translated from Chinese.

An author (the same text went to the Codex and the DeepSeek Harness author, with their
own module):

```text
You own conv/weight.py: implement kg_to_lb, lb_to_kg and g_to_oz, with the conversion
factors as module constants. Only change the file you own; do not touch anyone else's
files. Every function gets a docstring and at least 3 doctests. When you are done, run
python3 -m doctest <file> -v and make sure they all pass, then git commit in your
workspace. Then @reviewer to ask for a review, with the commit sha and the doctest
result. If the reviewer sends it back, fix it, commit again and @reviewer again.
```

The reviewer:

```text
You are the reviewer: read, do not edit. weights (Codex) and volumes (DeepSeek Harness)
will each commit in their own git worktree and @mention you. Then read the change with
git -C <workspace> show <sha>, run python3 -m doctest to check it, and check that the
conversion factors are right and the edge cases hold. If something is wrong, @mention
the author by name and say which line and why. When both pass, post @coordinator [done]
with the approved shas. Until an author's commit arrives, call swarm_wait.
```

What makes them work:

- **Ownership and limits:** which file, and "do not touch anyone else's files".
- **A check the worker can run itself:** "run the doctests and make sure they pass".
- **The hand-off:** who to tell next (`@reviewer`), with what evidence (the sha, the
  test output).
- **What "done" means**, and that a send-back means fix, commit, report again.
- **For a reviewer:** how to read another worker's work (`git -C <workspace> show <sha>`)
  and to wait (`swarm_wait`) until there is something to read.

What they leave out is the plan. In a paper-revision swarm the briefs grew to a page
each, with numbered steps for every paragraph, and the coordinator wrote half of the 150
posts. The workers followed the steps and stopped thinking. Give the goal, the limits
and the check; point to a spec instead of retelling it; let the worker find the way.

## Running code and using the web

In the data-analysis run, Claude Code workers could write Python scripts but not run
them, so they posted 66 `[need-run]` requests asking the coordinator to run a script and
paste the output back. The coordinator became a script runner, and every result took an
extra round trip. Later, a figure author could edit its plotting script but not render
the figure, and research workers could not open a web page.

Now every worker can, by default, run commands in its CLI's sandbox (writes only in its
own folders) and search and read the web (`OPENSWARM_WORKER_ALLOW=web,run`, see
[harnesses.md](harnesses.md#what-workers-may-do)). So:

- Brief authors to build and check their own work: "render the figure and look at it",
  "run the tests until they pass", not "ask the coordinator to run it".
- Brief researchers to search and cite sources.
- A worker that is refused something posts `[blocked]`. Nobody can grant more while the
  swarm runs: give that step to a worker that can do it, or leave it out and report it.
- Commands that cannot run in a sandbox (`docker`, anything that writes outside the
  repository) need `OPENSWARM_CLAUDE_TOOLS` / `OPENSWARM_AGY_TOOLS`, or a Codex or dsh
  worker, or `OPENSWARM_WORKER_MODE=full` in a throwaway checkout or container.

## Keeping it moving

- **Long work is fine; idle work is not.** A turn is stopped only after it shows no
  output and no CPU use for a while (20 min, then 10 min after a `[stalled]` post).
  When you know a worker will run something long and quiet, give it room when you add
  it (`limits:{"stall_minutes": 60}`); when you get `[stalled]`, check its steps and
  raise its limits if it is working. Better still, brief it to start long jobs in the
  background with a log and check back.

- **Name the swarm** in the first `add` (`swarm_id:"new"`, `title:"..."`). The board lists
  swarms by title; an unnamed one is hard to find later.
- **Wait, then judge.** `swarm_wait` returns when a post concerns the coordinator or
  when nobody is working (`[idle]`). An `[idle]` means a worker finished without telling
  anyone what to do next: read the board and hand out the next step. A worker that ended
  its turn without posting at all is listed there with what it said last. If it says it
  has no tools, mention it again rather than replacing it: the glitch is usually one
  model call, and a fresh worker hits it just as often.
- **Mention only who must act next.** Every `@name` costs that worker a turn; put those
  who only need to know after `fyi` (`fyi @coordinator`). When a post only talks about a
  member, write the name without `@`. Cite posts by number (`@reviewer see #12`) instead
  of copying text around.
- **Retry a failed worker by name.** In the paper survey, several turns failed at once
  (`[error]`, an old Claude Code that rejected the model). Waking everyone with `@all`
  to retry also woke the workers that had already finished. Fix the cause first (the
  `[error]` post's "Ran on" and "Hint" lines say what ran and what usually fixes it),
  then `@name` each failed worker.
- **Switch models instead of restarting.** If a worker runs out of quota or its model
  fails, `swarm{action:"model", name, model}` keeps its conversation. The same action
  changes a worker's reasoning effort (`effort`), and `add` sets it per worker; `models`
  lists the values each harness takes.
- **Look inside a worker** when a report is unclear: open the board, click the worker,
  and read its steps (see [board.md](board.md)).

## Joining in yourself

You can post on the board too, as `user`: steer a worker directly, answer a question,
or add a requirement. Workers treat your posts as coming before their briefs. Add
`fyi @coordinator` when you change a worker's task, so the coordinator can adjust its
plan without being woken. Workers may `@user` you with news or a question; they carry on
without waiting, so answer only when you want to.

## Lessons

The coordinator keeps notes on what it learned leading swarms, and reads them at the
start of each new one. It updates them when a swarm ends or when you correct it.
Open **Lessons** at the bottom left of the board to read them; edit or delete any that
are wrong. A lesson that holds for one project only (a build command, a style guide)
belongs in that project's own notes, such as its `AGENTS.md`.

## Resuming

Swarms survive restarts. Ask the coordinator to `swarm{action:"list"}` and
`swarm{action:"resume", swarm_id}`, then go on passing that `swarm_id`. Workers whose turn was cut off continue where they
stopped. A worker that was waiting stays waiting until someone mentions it.

## Ending a swarm

A coordinator reports when the job is done but keeps its workers, so you can still ask for
changes: they continue their own conversations. End the swarm when you are satisfied, by
telling the coordinator or by right-clicking the swarm on the board (**End swarm**,
then click again to confirm). Ended workers keep their
conversations; `swarm{action:"revive", name:"all"}` (or **Revive all**) brings them back
for another round.

## Share what worked

If a team shape or brief worked well for you, or failed in an instructive way, open an
issue or a PR adding it here, with the harnesses and models you used.
