"""OpenCode CLI: ``opencode run --format json``, resumed with ``--session <id>`` (and
forked with ``--fork``).

The swarm's MCP server and unattended permission rules are passed inline through
``OPENCODE_CONFIG_CONTENT``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from typing import Any

from .base import (SAFE_GIT, SERVER_NAME, Backend, Launch, TurnResult, capabilities, executable_file, extra_tools,
                   git_dir_outside, json_lines, readable, tail, worker_mode)

# Credentials a safe-mode worker never needs to read.
SECRETS = ("~/.ssh", "~/.aws", "~/.gnupg", "~/.config/gh", "~/.config/gcloud", "~/.docker", "~/.kube",
           "~/.netrc", "~/.git-credentials", "~/.npmrc", "~/.pypirc")


def _error_message(error: Any) -> str:
    if isinstance(error, dict):
        data = error.get("data")
        if isinstance(data, dict) and data.get("message"):
            return str(data["message"])
        for key in ("message", "name"):
            if error.get(key):
                return str(error[key])
    return str(error or "error")


def _bash_permissions(caps: frozenset[str]) -> str | dict[str, str]:
    """Shell command rules for safe mode: ``allow`` with ``run``, else git plus
    ``OPENSWARM_OPENCODE_TOOLS`` (comma-separated patterns; ``tests`` expands to
    common test and build commands)."""
    if "run" in caps:
        return "allow"
    rules: dict[str, str] = {"*": "deny"}
    for cmd in SAFE_GIT:
        rules[f"git {cmd}"] = "allow"
        rules[f"git {cmd} *"] = "allow"
        rules[f"git -C * {cmd}"] = "allow"
        rules[f"git -C * {cmd} *"] = "allow"
    for pattern in extra_tools("OPENSWARM_OPENCODE_TOOLS", "{}*"):
        rules[pattern] = "allow"
    return rules


def _external_directories(cwd: str, shared_dirs: list[str]) -> dict[str, str]:
    """Allow the shared workspaces and a worktree's outer git directory, deny the rest
    so OpenCode never pauses to ask."""
    rules: dict[str, str] = {"*": "deny"}
    allowed = list(shared_dirs)
    git_dir = git_dir_outside(cwd)
    if git_dir:
        allowed.append(git_dir)
    for folder in dict.fromkeys(allowed):
        clean = folder.rstrip("/\\")
        if clean:
            rules[clean] = "allow"
            rules[f"{clean}/*"] = "allow"
    return rules


def config(member: dict[str, Any], server: dict[str, Any], caps: frozenset[str] | None = None) -> dict[str, Any]:
    """The inline ``OPENCODE_CONFIG_CONTENT`` JSON for one worker turn."""
    mcp_entry: dict[str, Any] = {
        "type": "local",
        "command": [server["command"], *server["args"]],
        "enabled": True,
    }
    if server.get("env"):
        mcp_entry["environment"] = dict(server["env"])

    if worker_mode() == "full":
        permission: dict[str, Any] = {"*": "allow", "question": "deny"}
    else:
        caps = capabilities() if caps is None else caps
        web = "allow" if "web" in caps else "deny"
        read_rules: dict[str, str] = {"*": "allow"}
        for path in SECRETS:
            read_rules[path] = "deny"
            read_rules[f"{path}/*"] = "deny"
        permission = {
            "*": "allow",
            "question": "deny",
            "doom_loop": "deny",
            f"{SERVER_NAME}_*": "allow",
            "read": read_rules,
            "external_directory": _external_directories(member["cwd"], list(member.get("shared_dirs", []))),
            "bash": _bash_permissions(caps),
            "webfetch": web,
            "websearch": web,
            "codesearch": web,
        }
    return {"mcp": {SERVER_NAME: mcp_entry}, "permission": permission}


class OpenCodeBackend(Backend):
    name = "opencode"
    label = "OpenCode"
    binary = "opencode"
    can_fork = True
    model_hint = "provider/model from `opencode models` (e.g. anthropic/claude-sonnet-4-5)"
    efforts = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
    effort_hint = "model variant (e.g. low, medium, high, xhigh, max), passed via --variant"
    _models: tuple[float, list[str]] | None = None
    tool_kinds = {
        "bash": "run", "read": "read", "write": "write", "edit": "edit", "patch": "edit", "multiedit": "edit",
        "glob": "search", "grep": "search", "list": "search",
        "webfetch": "web", "websearch": "web", "codesearch": "web",
        "todowrite": "plan", "todoread": "plan", "task": "agent",
    }

    def executable(self) -> str:
        pinned = os.environ.get("OPENSWARM_OPENCODE_BIN")
        return pinned if executable_file(pinned) else "opencode"

    def inside(self) -> bool:
        return bool(os.environ.get("OPENCODE") or os.environ.get("OPENCODE_CLIENT"))

    @staticmethod
    def _model_variant(model: str) -> str:
        """The variant a suffixed model reference such as ``openai/gpt-5#high`` carries."""
        if "#" not in model:
            return ""
        return model.rsplit("#", 1)[1].strip()

    def check_model(self, model: str) -> None:
        base = model.split("#", 1)[0]
        provider, sep, name = base.partition("/")
        if not sep or not provider.strip() or not name.strip():
            raise ValueError(f"opencode models are written <provider>/<model> (got {model!r}); "
                             "run `opencode models` to list yours")

    def check_effort(self, model: str, effort: str) -> None:
        fixed = self._model_variant(model)
        if fixed and fixed != effort:
            raise ValueError(f"opencode model {model!r} already sets variant {fixed!r}: pass a model without "
                             f"the #{fixed} suffix with effort {effort!r}, or effort {fixed!r}")

    def models(self) -> list[str]:
        """The ``provider/model`` ids ``opencode models`` lists, cached for ten minutes."""
        now = time.time()
        if self._models and now - self._models[0] < 600:
            return self._models[1]
        try:
            out = subprocess.run([self.executable(), "models"], capture_output=True, text=True, timeout=60,
                                 stdin=subprocess.DEVNULL)
            found = [line.strip() for line in out.stdout.splitlines()
                     if out.returncode == 0 and "/" in line.strip() and " " not in line.strip()]
        except (OSError, subprocess.SubprocessError):
            found = []
        self._models = (now, found)
        return self._models[1]

    def hint(self, error: str) -> str:
        if re.search(r"not logged in|api key|authentication|unauthorized|401", error, re.I):
            return ("This OpenCode has no credentials for the provider. Run `opencode auth login` or export "
                    "the provider's API key, then retry the worker.")
        if re.search(r"model.*not found|provider.*not found|unknown.*variant", error, re.I):
            return "Run `opencode models` (or `swarm{action:\"models\"}`) to list valid provider/model names."
        return ""

    def launch(self, member, server, swarm_dir):
        argv = [self.executable(), "run", "--format", "json"]
        if member.get("session_ready"):
            argv += ["--session", member["session"]]
        elif member.get("fork_session"):
            argv += ["--session", member["fork_session"], "--fork"]
        model = member.get("model") or ""
        if model:
            argv += ["--model", model]
        effort = member.get("effort") or ""
        if effort and not self._model_variant(model):
            argv += ["--variant", effort]

        env = dict(os.environ)
        # Headless `opencode run` uses an internal client that can fail with "Session not found"
        # if server basic-auth variables are inherited from the environment.
        env.pop("OPENCODE_SERVER_PASSWORD", None)
        env.pop("OPENCODE_SERVER_USERNAME", None)
        if server.get("env"):
            env.update(server["env"])
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps(config(member, server))
        return Launch(argv, env)

    def parse(self, stdout, stderr, returncode):
        session: str | None = None
        texts: list[str] = []
        error = ""
        for event in json_lines(stdout):
            sid = event.get("sessionID") or (event.get("part") or {}).get("sessionID")
            if sid:
                session = str(sid)
            kind = event.get("type")
            if kind == "text":
                part = event.get("part") or {}
                text = part.get("text")
                if isinstance(text, str) and text.strip():
                    texts.append(text.strip())
            elif kind == "error":
                error = _error_message(event.get("error"))
        final = "\n\n".join(texts)
        if error or returncode != 0:
            return TurnResult(False, session, final,
                              readable(error or tail(stderr or stdout) or f"opencode exited with code {returncode}"))
        return TurnResult(True, session, final)

    def read_event(self, event, steps):
        kind = event.get("type")
        part = event.get("part")
        if kind == "error" and isinstance(event.get("error"), dict):
            steps.finish(_error_message(event["error"]))
            return True
        if not isinstance(part, dict):
            return False
        if kind == "step_start":
            return True
        if kind == "tool_use":
            call_id = part.get("callID") or part.get("id")
            state = part.get("state") or {}
            inp = state.get("input")
            if not steps.has(call_id):
                steps.tool(call_id, part.get("tool") or "", inp)
            else:
                steps.relabel(call_id, inp)
            status = state.get("status")
            if status == "completed":
                meta = state.get("metadata") or {}
                failed = meta.get("exit") not in (None, 0)
                steps.close(call_id, failed, state.get("output") if failed else None)
            elif status == "error":
                steps.close(call_id, True, state.get("error") or state.get("output") or "tool error")
            return True
        if kind == "text":
            steps.words("text", part.get("text"))
            return True
        if kind == "reasoning":
            steps.words("think", part.get("text"))
            return True
        if kind == "step_finish":
            tokens = part.get("tokens") or {}
            cache = tokens.get("cache") or {}
            inp_tokens = (tokens.get("input") or 0) + (cache.get("read") or 0) + (cache.get("write") or 0)
            out_tokens = (tokens.get("output") or 0) + (tokens.get("reasoning") or 0)
            steps.tokens(inp_tokens, out_tokens)
            cost = part.get("cost")
            if cost is not None:
                steps.stats["total_cost_usd"] = round((steps.stats.get("total_cost_usd") or 0) + float(cost), 8)
            if part.get("reason") == "stop":
                steps.finish()
            return True
        return False
