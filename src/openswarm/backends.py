"""Headless agent CLIs that can run a worker turn.

Each backend turns "run this prompt as the next turn of this worker" into a
command line, and turns the command's output back into a ``TurnResult``.
A worker keeps one session across turns, so every wake resumes the same
conversation.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SERVER_NAME = "openswarm"


@dataclass
class TurnResult:
    ok: bool
    session: str | None = None
    final: str = ""
    error: str = ""


@dataclass
class Launch:
    argv: list[str]
    env: dict[str, str]
    member_updates: dict[str, Any] = field(default_factory=dict)


def worker_mode() -> str:
    """``safe`` (default) or ``full``: how much a worker may do without asking."""
    mode = os.environ.get("OPENSWARM_WORKER_MODE", "safe").strip().lower()
    return mode if mode in ("safe", "full") else "safe"


SAFE_GIT = ("status", "diff", "log", "show", "add", "commit", "branch", "rev-parse")


# What ``OPENSWARM_CLAUDE_TOOLS=tests`` lets Claude workers run: the usual ways to run a
# project's tests and builds. These run project code, so they are opt-in.
TEST_COMMANDS = (
    "pytest", "python -m pytest", "python3 -m pytest", "python -m unittest", "python3 -m unittest",
    "python -m doctest", "python3 -m doctest", "uv run", "tox", "npm test", "npm run", "pnpm test",
    "pnpm run", "yarn test", "yarn run", "npx vitest", "npx jest", "go test", "go build", "go vet",
    "cargo test", "cargo build", "cargo check", "make", "mvn test", "gradle test", "./gradlew test",
    "dotnet test", "swift test",
)


def claude_safe_tools() -> list[str]:
    """Tools a Claude worker may use without asking in ``safe`` mode: the swarm tools,
    the git commands needed to inspect and commit its own work, and whatever the
    user adds in ``OPENSWARM_CLAUDE_TOOLS``: comma-separated permission rules
    (e.g. ``Bash(pytest:*)``), where the word ``tests`` stands for ``TEST_COMMANDS``."""
    tools = [f"mcp__{SERVER_NAME}"]
    for cmd in SAFE_GIT:
        # Also the `git -C <dir> ...` form, which reviewers use to look into other workers' worktrees.
        tools += [f"Bash(git {cmd}:*)", f"Bash(git -C * {cmd})", f"Bash(git -C * {cmd} *)"]
    for item in os.environ.get("OPENSWARM_CLAUDE_TOOLS", "").split(","):
        item = item.strip()
        if item == "tests":
            tools += [f"Bash({cmd}:*)" for cmd in TEST_COMMANDS]
        elif item:
            tools.append(item)
    return tools


def git_dir_outside(cwd: str) -> str | None:
    """The repository's shared git directory when it lies outside ``cwd`` (a git
    worktree), so a sandboxed worker can be allowed to commit there."""
    try:
        out = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=cwd,
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0 or not out.stdout.strip():
        return None
    git_dir = os.path.realpath(out.stdout.strip())  # sandboxes want physical paths (/tmp is a link on macOS)
    root = os.path.realpath(cwd)
    return None if git_dir == root or git_dir.startswith(root + os.sep) else git_dir


def _last_json_line(text: str) -> dict[str, Any] | None:
    for line in reversed(text.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return None


def _tail(text: str, limit: int = 600) -> str:
    text = text.strip()
    return text if len(text) <= limit else "..." + text[-limit:]


def _readable(text: str, limit: int = 600) -> str:
    """An error message as a person would want to read it: provider errors often
    arrive as JSON escaped several times over, so drop the escaping and keep the start."""
    text = re.sub(r'\\+"', '"', text)
    text = re.sub(r"\\+n", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[:limit] + "..."


class Backend:
    name = ""
    binary = ""
    can_fork = True

    def available(self) -> bool:
        return shutil.which(self.binary) is not None

    def launch(self, member: dict[str, Any], server: dict[str, Any], swarm_dir: Path) -> Launch:
        raise NotImplementedError

    def parse(self, stdout: str, stderr: str, returncode: int) -> TurnResult:
        raise NotImplementedError


class ClaudeBackend(Backend):
    """Claude Code: ``claude -p`` with an MCP config passed on the command line."""

    name = "claude"
    binary = "claude"

    @staticmethod
    def executable() -> str:
        """``$OPENSWARM_CLAUDE_BIN``, else the Claude Code running the coordinator
        (``$CLAUDE_CODE_EXECPATH``), else ``claude`` on PATH. Preferring the
        coordinator's own binary matters when an app bundles a newer Claude Code
        than the one on PATH, which may not support the account's default model."""
        for candidate in (os.environ.get("OPENSWARM_CLAUDE_BIN"), os.environ.get("CLAUDE_CODE_EXECPATH")):
            if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        return "claude"

    def available(self) -> bool:
        return shutil.which(self.executable()) is not None

    def launch(self, member, server, swarm_dir):
        updates: dict[str, Any] = {}
        argv = [self.executable(), "-p", "--output-format", "json"]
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
            argv += ["--permission-mode", "acceptEdits", "--allowedTools", *claude_safe_tools()]
        for shared in member.get("shared_dirs", []):
            argv += ["--add-dir", shared]  # read the main checkout and the other workers' workspaces
        if member.get("model"):
            argv += ["--model", member["model"]]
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
        data = _last_json_line(stdout)
        if data is None:
            return TurnResult(False, error=_tail(stderr or stdout) or f"claude exited with code {returncode}")
        if data.get("is_error") or returncode != 0:
            return TurnResult(False, session=data.get("session_id"),
                              error=_readable(str(data.get("result") or stderr or f"exit code {returncode}")))
        return TurnResult(True, session=data.get("session_id"), final=str(data.get("result") or ""))


def _toml_str(value: str) -> str:
    return json.dumps(value)


class CodexBackend(Backend):
    """OpenAI Codex CLI: ``codex exec --json``, resumed with ``codex exec resume``."""

    name = "codex"
    binary = "codex"

    def launch(self, member, server, swarm_dir):
        env_table = ", ".join(f"{k} = {_toml_str(v)}" for k, v in server["env"].items())
        argv = [self.binary, "exec", "--json", "--skip-git-repo-check", "-C", member["cwd"],
                "-c", f"mcp_servers.{SERVER_NAME}.command={_toml_str(server['command'])}",
                "-c", f"mcp_servers.{SERVER_NAME}.args=[{', '.join(_toml_str(a) for a in server['args'])}]",
                "-c", f"mcp_servers.{SERVER_NAME}.env={{{env_table}}}",
                "-c", 'approval_policy="never"']
        if worker_mode() == "full":
            argv += ["--dangerously-bypass-approvals-and-sandbox"]
        else:
            argv += ["--sandbox", "workspace-write"]
            git_dir = git_dir_outside(member["cwd"])
            if git_dir:
                argv += ["--add-dir", git_dir]
        if member.get("model"):
            argv += ["-m", member["model"]]
        if member.get("session_ready"):
            argv += ["resume", member["session"]]
        elif member.get("fork_session"):
            argv += ["fork", member["fork_session"]]
        argv += ["-"]
        return Launch(argv, dict(os.environ))

    def parse(self, stdout, stderr, returncode):
        session = None
        final = ""
        error = ""
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            kind = event.get("type")
            if kind == "thread.started":
                session = event.get("thread_id")
            elif kind == "item.completed" and (event.get("item") or {}).get("type") == "agent_message":
                final = event["item"].get("text", "")
            elif kind == "turn.failed":
                error = ((event.get("error") or {}).get("message")) or "turn failed"
            elif kind == "error" and not error:
                error = event.get("message") or "error"
        if error or returncode != 0:
            return TurnResult(False, session, final, _readable(error or _tail(stderr) or f"codex exited with code {returncode}"))
        return TurnResult(True, session, final)


class DshBackend(Backend):
    """DeepSeek Harness: ``dsh --profile headless --json``, resumed with ``--session-id``.

    The MCP server (and, when the worker has one, its model) is attached with a
    Cordis patch overlay written next to the swarm.
    """

    name = "dsh"
    binary = "dsh"
    can_fork = False  # headless refuses forked sessions
    model_hint = "provider/model as configured in dsh, e.g. llmpro/deepseek-v4.1-flash-mb"

    @staticmethod
    def split_model(model: str) -> tuple[str, str]:
        provider, _, name = model.partition("/")
        if not provider or not name:
            raise ValueError(f"dsh models are written provider/model (e.g. llmpro/deepseek-v4.1-flash-mb), got {model!r}")
        return provider, name

    def available(self) -> bool:
        return shutil.which("dsh") is not None

    def _base(self) -> list[str]:
        if shutil.which("dsh"):
            return ["dsh"]
        return ["npx", "-y", "@deepseek-ai/dsh"]

    def launch(self, member, server, swarm_dir):
        patch_dir = swarm_dir / "dsh"
        patch_dir.mkdir(exist_ok=True)
        patch = patch_dir / f"{member['name']}.cordis.yml"
        entry = {"id": "openswarm-mcp", "name": "@deepseek-ai/dsh-mcp-client",
                 "config": {"serverName": SERVER_NAME, "transport": "stdio", "command": server["command"],
                            "args": server["args"], "env": server["env"], "cwd": member["cwd"],
                            "toolCallTimeoutMs": 120000}}
        layers: list[dict[str, Any]] = [{"insert": [entry]}]
        if member.get("model"):
            # dsh has no per-run model flag; the overlay replaces the profile's default model.
            provider, name = self.split_model(member["model"])
            layers.append({"id": "agent-default-model", "config": {"provider": provider, "model": name}})
        patch.write_text(json.dumps(layers, indent=1), encoding="utf-8")  # JSON is valid YAML
        mode = "danger-full-access" if worker_mode() == "full" else "workspace-write"
        argv = self._base() + ["--profile", "headless", "--patch", str(patch), "--json",
                               "--permission-mode", mode, "--approval-policy", "never"]
        git_dir = git_dir_outside(member["cwd"]) if mode == "workspace-write" else None
        if git_dir:
            argv += ["--add-dir", git_dir]
        if member.get("session_ready"):
            argv += ["--session-id", member["session"]]
        argv += ["-"]
        return Launch(argv, dict(os.environ))

    def parse(self, stdout, stderr, returncode):
        session = None
        final = ""
        error = ""
        reason = ""
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            kind = event.get("type")
            if kind in ("session", "final") and event.get("sessionId"):
                session = event["sessionId"]
            if kind == "final":
                final = event.get("text", "")
            elif kind == "error":
                error = event.get("message") or "error"
            if kind in ("status", "final") and isinstance(event.get("reason"), dict):
                raw = event["reason"]
                reason = raw.get("kind") or ""
                if reason != "completed" and not error:
                    error = ((raw.get("error") or {}).get("message")) or f"turn ended: {reason}"
            elif kind == "status" and event.get("phase") == "turn_end" and event.get("reason"):
                reason = str(event["reason"])
        if error or returncode != 0 or (reason and reason != "completed"):
            detail = error or (f"turn ended: {reason}" if reason and reason != "completed" else "")
            return TurnResult(False, session, final, _readable(detail or _tail(stderr) or f"dsh exited with code {returncode}"))
        return TurnResult(True, session, final)

BACKENDS: dict[str, Backend] = {b.name: b for b in (ClaudeBackend(), CodexBackend(), DshBackend())}


def default_backend() -> str:
    """``$OPENSWARM_BACKEND``, else the harness we run inside, else the first CLI on PATH."""
    chosen = os.environ.get("OPENSWARM_BACKEND", "").strip().lower()
    if chosen in BACKENDS:
        return chosen
    if os.environ.get("CLAUDECODE"):
        return "claude"
    if any(k.startswith("CODEX_") for k in os.environ):
        return "codex"
    for name in ("claude", "codex", "dsh"):
        if BACKENDS[name].available():
            return name
    return "claude"
