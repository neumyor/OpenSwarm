"""OpenAI Codex CLI: ``codex exec --json``, resumed with ``codex exec resume <id>``.
The swarm's MCP server is passed with ``-c mcp_servers.openswarm.*``."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

from .base import (SERVER_NAME, Backend, Launch, TurnResult, capabilities, executable_file, existing, git_common_dir,
                   json_lines, newest, readable, tail, worker_mode)


def _toml_str(value: str) -> str:
    return json.dumps(value)


def git_folders(cwd: str) -> list[str]:
    """The git folders a worker writes when it commits, to pass with ``--add-dir``.

    Codex keeps every ``.git`` folder read-only, even inside the workspace and, in newer
    versions, even when it is passed with ``--add-dir``; the folders inside it are not
    protected. A worktree keeps its index in its own folder under ``.git/worktrees``, and a
    commit adds objects, refs and logs. (A plain checkout keeps its index in ``.git``
    itself, so a newer Codex cannot commit there; authors work in worktrees.)"""
    common = git_common_dir(cwd)
    if not common:
        return []
    try:
        out = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-dir"], cwd=cwd,
                             capture_output=True, text=True, timeout=10)
        own = os.path.realpath(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else common
    except (OSError, subprocess.SubprocessError):
        own = common
    folders = [common, own] + [os.path.join(common, sub) for sub in ("objects", "refs", "logs")]
    return [f for f in dict.fromkeys(folders) if os.path.isdir(f)]


class CodexBackend(Backend):
    name = "codex"
    label = "Codex"
    binary = "codex"
    tool_kinds = {"shell": "run", "apply_patch": "edit", "web_search": "web", "update_plan": "plan"}

    @staticmethod
    def candidates() -> list[str]:
        """``codex`` on PATH and the copies bundled with the ChatGPT and Codex desktop apps."""
        found = [shutil.which("codex") or ""]
        if sys.platform == "darwin":
            for app in ("ChatGPT", "Codex"):
                found.append(f"/Applications/{app}.app/Contents/Resources/codex-cli/bin/codex")
                found.append(os.path.expanduser(f"~/Applications/{app}.app/Contents/Resources/codex-cli/bin/codex"))
        found.append(os.path.expanduser("~/.codex/plugins/.plugin-appserver/codex-cli/bin/codex"))
        return existing(found)

    @classmethod
    def executable(cls) -> str:
        """``$OPENSWARM_CODEX_BIN`` if set, else the newest Codex CLI found."""
        pinned = os.environ.get("OPENSWARM_CODEX_BIN")
        if executable_file(pinned):
            return pinned
        return newest(cls.candidates(), "codex")

    efforts = ("low", "medium", "high", "xhigh")
    effort_hint = "low, medium, high, xhigh (what the model accepts)"

    def inside(self) -> bool:
        return any(k.startswith("CODEX_") for k in os.environ)

    def launch(self, member, server, swarm_dir):
        env_table = ", ".join(f"{k} = {_toml_str(v)}" for k, v in server["env"].items())
        argv = [self.executable(), "exec", "--json", "--skip-git-repo-check", "-C", member["cwd"],
                "-c", f"mcp_servers.{SERVER_NAME}.command={_toml_str(server['command'])}",
                "-c", f"mcp_servers.{SERVER_NAME}.args=[{', '.join(_toml_str(a) for a in server['args'])}]",
                "-c", f"mcp_servers.{SERVER_NAME}.env={{{env_table}}}",
                # Never ask anyone. With approval_policy="never" Codex rejects every MCP call that would
                # need approval, so the swarm tools are approved up front; the sandbox decides the rest.
                "-c", f'mcp_servers.{SERVER_NAME}.default_tools_approval_mode="approve"',
                "-c", 'approval_policy="never"']
        web = "web" in capabilities()
        if web:
            argv += ["-c", 'web_search="live"']  # current results, not a cached index
        if worker_mode() == "full":
            argv += ["--dangerously-bypass-approvals-and-sandbox"]
        else:
            # Commands always run in the sandbox (Codex has no mode without them), online with `web`.
            argv += ["--sandbox", "workspace-write", "-c", f"sandbox_workspace_write.network_access={str(web).lower()}"]
            for folder in git_folders(member["cwd"]):
                argv += ["--add-dir", folder]
        if member.get("model"):
            argv += ["-m", member["model"]]
        if member.get("effort"):
            argv += ["-c", f"model_reasoning_effort={_toml_str(member['effort'])}"]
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
        for event in json_lines(stdout):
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
            return TurnResult(False, session, final, readable(error or tail(stderr) or f"codex exited with code {returncode}"))
        return TurnResult(True, session, final)

    def read_event(self, event, steps):
        kind = event.get("type")
        if kind in ("item.started", "item.updated", "item.completed"):
            item = event.get("item") or {}
            itype, iid, finished = item.get("type"), item.get("id"), kind == "item.completed"
            if itype == "agent_message":
                if finished:
                    steps.words("text", item.get("text"))
            elif itype == "reasoning":
                if finished:
                    steps.words("think", item.get("text"))
            elif itype in ("command_execution", "file_change", "mcp_tool_call", "web_search", "todo_list"):
                if not steps.has(iid):
                    if itype == "command_execution":
                        steps.tool(iid, "shell", {"command": item.get("command", "")})
                    elif itype == "file_change":
                        paths = [c.get("path", "") for c in item.get("changes") or [] if isinstance(c, dict)]
                        steps.tool(iid, "apply_patch", {"path": ",".join(p for p in paths if p)})
                    elif itype == "mcp_tool_call":
                        steps.tool(iid, f"mcp__{item.get('server', '')}__{item.get('tool', '')}",
                                   item.get("arguments") or {})
                    elif itype == "web_search":
                        steps.tool(iid, "web_search", {"query": item.get("query", "")})
                    else:
                        steps.tool(iid, "update_plan", {})
                if finished:
                    steps.close(iid, item.get("status") == "failed" or item.get("exit_code") not in (None, 0),
                                item.get("aggregated_output") or (item.get("error") or {}).get("message"))
        elif kind == "turn.completed":
            u = event.get("usage") or {}  # input_tokens includes the cached ones, output_tokens the reasoning
            steps.tokens(u.get("input_tokens"), u.get("output_tokens"), u.get("cached_input_tokens"))
            steps.finish()
        elif kind == "turn.failed":
            steps.finish((event.get("error") or {}).get("message") or "turn failed")
        elif kind == "error":
            steps.fail(event.get("message") or "error")
        else:
            return kind in ("thread.started", "turn.started")
        return True
