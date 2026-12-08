# OpenSwarm documentation

Everything here is plain Markdown, written for people and for agents. An agent can
read these pages straight from GitHub; point it at a page by its link.

| Page | Read it when you want to… |
|---|---|
| [INSTALL.md](../INSTALL.md) | install OpenSwarm into an agent (written as steps for an AI agent) |
| [harnesses.md](harnesses.md) | know which harnesses can be workers, what was tested, and the setup that worked for each |
| [playbook.md](playbook.md) | run a good swarm: team shapes, briefs, reviews, merging, what went wrong in real runs |
| [board.md](board.md) | watch a swarm: the live board, a worker's step-by-step progress, the terminal view |
| [troubleshooting.md](troubleshooting.md) | fix a failed turn, a stuck swarm or a board that shows nothing |
| [ARCHITECTURE.md](ARCHITECTURE.md) | understand how OpenSwarm works inside, or change it |

## For agents

- **Installing:** follow [INSTALL.md](../INSTALL.md) from top to bottom.
- **Coordinating:** the coordinator's playbook already arrives with the `openswarm`
  tools (the server instructions), and `swarm{action:"guide"}` prints it again.
  [playbook.md](playbook.md) adds what was learned from real runs.
- **A worker's turn failed:** read the `[error]` post's "Ran on" and "Hint" lines, then
  [troubleshooting.md](troubleshooting.md).
- **Choosing a worker's harness or model:** [harnesses.md](harnesses.md).

## Keeping these pages true

Each page says what was tested and with which version. When you try OpenSwarm with a
harness, model or platform that is not listed, or find that something listed no
longer works, please open an issue or a PR with what you ran and what happened.
