"""DeepSeek Harness: ``dsh --profile headless --json``, resumed with ``--session-id``.

The MCP server (and, when the worker has one, its model) is attached with a Cordis
patch overlay written next to the swarm. dsh has no per-run model flag, so the
overlay replaces the profile's default model.
"""

from __future__ import annotations

import json
import os
import shutil
from typing import Any

from .base import SERVER_NAME, Backend, Launch, TurnResult, git_dir_outside, json_lines, readable, tail, worker_mode


class DshBackend(Backend):
    name = "dsh"
    label = "DeepSeek Harness"
    binary = "dsh"
    can_fork = False  # headless dsh refuses forked sessions
    model_hint = "provider/model as configured in dsh, e.g. llmpro/deepseek-v4.1-flash-mb"

    @staticmethod
    def split_model(model: str) -> tuple[str, str]:
        provider, _, name = model.partition("/")
        if not provider or not name:
            raise ValueError(f"dsh models are written provider/model (e.g. llmpro/deepseek-v4.1-flash-mb), got {model!r}")
        return provider, name

    def check_model(self, model: str) -> None:
        self.split_model(model)

    def available(self) -> bool:
        return bool(shutil.which("dsh") or shutil.which("npx"))  # npx can fetch dsh on demand

    def missing(self) -> str:
        return "DeepSeek Harness needs `dsh` (npm i -g @deepseek-ai/dsh) or npx on PATH"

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
        for event in json_lines(stdout):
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
            return TurnResult(False, session, final, readable(detail or tail(stderr) or f"dsh exited with code {returncode}"))
        return TurnResult(True, session, final)

    def read_event(self, event, steps):
        kind = event.get("type")
        if kind == "tool_call":
            steps.tool(event.get("callId"), event.get("tool", ""), event.get("input"))
        elif kind == "tool_result":
            steps.close(event.get("callId"), event.get("status") not in (None, "completed", "success", "ok"),
                        event.get("result"))
        elif kind == "text":
            steps.words("text", event.get("text"))
        elif kind in ("reasoning", "thinking"):
            steps.words("think", event.get("text"))
        elif kind == "final":
            reason = event.get("reason")
            failed = isinstance(reason, dict) and reason.get("kind") not in (None, "completed")
            steps.finish((((reason.get("error") or {}).get("message")) or f"turn ended: {reason.get('kind')}")
                         if failed else None)
        elif kind == "error":
            steps.fail(event.get("message") or "error")
        else:
            return kind in ("session", "status")
        return True
