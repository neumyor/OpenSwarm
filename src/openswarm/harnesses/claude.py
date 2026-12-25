"""Claude Code: ``claude -p --output-format stream-json``, with the swarm's MCP server
passed by ``--mcp-config``. The first turn creates the session (``--session-id``);
later turns ``--resume`` it."""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import sys
import uuid
from typing import Any

from .base import (SAFE_GIT, SERVER_NAME, Backend, Launch, TurnResult, capabilities, executable_file, existing,
                   extra_tools, json_lines, newest, readable, tail, worker_mode)


def safe_tools(caps: frozenset[str] = frozenset()) -> list[str]:
    """Tools a Claude worker may use without asking in ``safe`` mode: the swarm tools,
    the git commands needed to inspect and commit its own work, the web tools with the
    ``web`` capability, and whatever the user adds in ``OPENSWARM_CLAUDE_TOOLS``:
    comma-separated permission rules (e.g. ``Bash(pytest:*)``), where the word
    ``tests`` stands for the test preset. (With ``run``, the sandbox allows every
    other command; see ``settings``.)"""
    tools = [f"mcp__{SERVER_NAME}"]
    for cmd in SAFE_GIT:
        # Also the `git -C <dir> ...` form, which reviewers use to look into other workers' worktrees.
        tools += [f"Bash(git {cmd}:*)", f"Bash(git -C * {cmd})", f"Bash(git -C * {cmd} *)"]
    if "web" in caps:
        tools += ["WebSearch", "WebFetch"]
    return tools + extra_tools("OPENSWARM_CLAUDE_TOOLS", "Bash({}:*)")


# Credentials a worker never needs to read. Denied to the Read tool and, under the
# sandbox, to every command, so a worker that reads a hostile web page cannot send them out.
SECRETS = ("~/.ssh", "~/.aws", "~/.gnupg", "~/.config/gh", "~/.config/gcloud", "~/.docker", "~/.kube",
           "~/.netrc", "~/.git-credentials", "~/.npmrc", "~/.pypirc")


def settings(caps: frozenset[str]) -> dict[str, Any]:
    """The ``--settings`` of a safe-mode worker. With ``run``, commands run in Claude
    Code's sandbox (writes only in the worker's folders) and need no approval; with
    ``web`` as well, the sandbox lets them reach the network."""
    out: dict[str, Any] = {"permissions": {"deny": [rule for path in SECRETS
                                                    for rule in (f"Read({path})", f"Read({path}/**)")]}}
    if "run" in caps:
        out["sandbox"] = {"enabled": True, "autoAllowBashIfSandboxed": True, "allowUnsandboxedCommands": False}
        if "web" in caps:
            out["sandbox"]["network"] = {"allowedDomains": ["*"]}
    if "web" in caps:
        # WebFetch first asks claude.ai whether a domain is safe; that fails behind other API providers.
        out["skipWebFetchPreflight"] = True
    return out


def _result_event(text: str) -> dict[str, Any] | None:
    """The closing ``{"type": "result"}`` event (or the one object that
    ``--output-format json`` printed, for turns logged before streaming)."""
    events = list(json_lines(text))
    for event in reversed(events):
        if event.get("type") == "result":
            return event
    return events[-1] if events else None


class ClaudeBackend(Backend):
    name = "claude"
    label = "Claude Code"
    binary = "claude"

    @staticmethod
    def candidates() -> list[str]:
        """Every Claude Code binary we can find: the one running this process tree,
        ``claude`` on PATH, and the copies bundled with the Claude desktop app."""
        found = [os.environ.get("CLAUDE_CODE_EXECPATH") or "", shutil.which("claude") or ""]
        if sys.platform == "darwin":
            found += sorted(glob.glob(os.path.expanduser(
                "~/Library/Application Support/Claude*/claude-code/*/*/claude.app/Contents/MacOS/claude")))
        return existing(found)

    @classmethod
    def executable(cls) -> str:
        """``$OPENSWARM_CLAUDE_BIN`` if set, else the newest Claude Code found.

        The newest matters: a ``claude`` on PATH can be older than the one an app
        bundles, too old for the account's default model, and MCP servers started
        by the app are not told which binary the app itself runs."""
        pinned = os.environ.get("OPENSWARM_CLAUDE_BIN")
        if executable_file(pinned):
            return pinned
        return newest(cls.candidates(), "claude")

    def inside(self) -> bool:
        return bool(os.environ.get("CLAUDECODE"))

    def coordinator_session(self) -> str | None:
        return os.environ.get("CLAUDE_CODE_SESSION_ID") or None

    efforts = ("low", "medium", "high", "xhigh", "max")
    effort_hint = "low, medium, high, xhigh, max"

    def hint(self, error):
        if re.search(r"does not support|not supported|unrecognized model|upgrade to", error, re.I):
            return ("This Claude Code is too old for the model. Set OPENSWARM_CLAUDE_BIN to a newer `claude` "
                    "in the MCP server's env, update this one, or switch the worker's model.")
        if re.search(r"not logged in|/login|authentication|401", error, re.I):
            return ("This Claude Code has no login of its own. Run it once in a terminal and log in, or put the "
                    "API settings in ~/.claude/settings.json (env), then retry the worker.")
        return ""

    def launch(self, member, server, swarm_dir):
        updates: dict[str, Any] = {}
        # stream-json writes each step as it happens, so the board can show a running turn.
        argv = [self.executable(), "-p", "--output-format", "stream-json", "--verbose"]
        if member.get("session_ready"):
            argv += ["--resume", member["session"]]
        elif member.get("fork_session"):
            argv += ["--resume", member["fork_session"], "--fork-session"]
        else:
            session = str(uuid.uuid4())
            updates["session"] = session
            argv += ["--session-id", session]
        config = swarm_dir / "mcp" / f"{member['name']}.json"
        config.parent.mkdir(exist_ok=True)
        config.write_text(json.dumps({"mcpServers": {SERVER_NAME: server}}, indent=1), encoding="utf-8")
        argv += ["--mcp-config", str(config)]
        if worker_mode() == "full":
            argv += ["--permission-mode", "bypassPermissions"]
        else:
            caps = capabilities()
            argv += ["--permission-mode", "acceptEdits", "--settings", json.dumps(settings(caps)),
                     "--allowedTools", *safe_tools(caps)]
        for shared in member.get("shared_dirs", []):
            argv += ["--add-dir", shared]  # read the main checkout and the other workers' workspaces
        if member.get("model"):
            argv += ["--model", member["model"]]
        if member.get("effort"):
            argv += ["--effort", member["effort"]]
        return Launch(argv, self._env(), updates)

    @staticmethod
    def _env() -> dict[str, str]:
        """The environment of a nested ``claude``, minus what ties it to a parent session.

        When the parent is hosted by an app that manages its credentials, the
        parent's provider variables point at the app, so the child falls back
        to the CLI's own login.
        """
        hosted = "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST" in os.environ
        env = {}
        for key, value in os.environ.items():
            if key in ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT"):
                continue
            if key.startswith(("CLAUDE_CODE_SESSION", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_MESSAGING",
                               "CLAUDE_CODE_CHILD", "CLAUDE_AGENT_SDK_")):
                continue
            if hosted and key.startswith(("CLAUDE_CODE_", "ANTHROPIC_")):
                continue
            env[key] = value
        return env

    def parse(self, stdout, stderr, returncode):
        data = _result_event(stdout)
        if data is None:
            return TurnResult(False, error=tail(stderr or stdout) or f"claude exited with code {returncode}")
        if data.get("is_error") or returncode != 0:
            return TurnResult(False, session=data.get("session_id"),
                              error=readable(str(data.get("result") or stderr or f"exit code {returncode}")))
        return TurnResult(True, session=data.get("session_id"), final=str(data.get("result") or ""))

    def is_heartbeat(self, event):
        # While a tool runs, Claude Code writes {"type": "tool_progress", "heartbeat": true} every 30 s.
        return event.get("type") == "tool_progress" and bool(event.get("heartbeat"))

    def read_event(self, event, steps):
        kind = event.get("type")
        if kind == "assistant":
            for block in (event.get("message") or {}).get("content") or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    steps.tool(block.get("id"), block.get("name", ""), block.get("input"))
                elif block.get("type") == "text":
                    steps.words("text", block.get("text"))
                elif block.get("type") == "thinking":
                    steps.words("think", block.get("thinking"))
        elif kind == "user":
            content = (event.get("message") or {}).get("content")
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    steps.close(block.get("tool_use_id"), bool(block.get("is_error")), block.get("content"))
        elif kind == "result":
            u = event.get("usage") or {}  # the whole turn's tokens
            steps.tokens(sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens",
                                                       "cache_read_input_tokens")), u.get("output_tokens"),
                         u.get("cache_read_input_tokens"))
            failed = event.get("is_error")
            steps.finish((event.get("result") or event.get("subtype") or "error") if failed else None,
                         final=event.get("result"),
                         stats={k: event[k] for k in ("duration_ms", "total_cost_usd", "num_turns")
                                if event.get(k) is not None})
        else:
            return kind == "system"
        return True
