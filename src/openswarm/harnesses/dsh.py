"""DeepSeek Harness: ``dsh --profile headless --json``, resumed with ``--session-id``.

The MCP server (and, when the worker has one, its model) is attached with a Cordis
patch overlay written next to the swarm. dsh has no per-run model flag, so the
overlay replaces the profile's default model.

The headless profile switches dsh's credentials store off, so a headless dsh only
finds provider keys in its environment. Keys saved through dsh (its Models page, the
desktop app) live in that store, and the MCP server that starts the daemon rarely has
them exported; the overlay switches the store back on.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from typing import Any

from .base import SERVER_NAME, Backend, Launch, TurnResult, git_dir_outside, json_lines, readable, tail, worker_mode

MODELS_CACHE_SECONDS = 600
_models_cache: tuple[float, list[str]] | None = None


def parse_models(config: str) -> list[str]:
    """``provider/model`` for every model in a ``dsh --dump-config`` listing (the
    ``providers`` of the ``llm-pi-ai`` entry). A model entry is a list item under a
    provider's ``models:``; its ``id`` may come after other keys."""
    found: list[str] = []
    providers_indent = provider_indent = models_indent = item_indent = -1
    provider = ""
    for line in config.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if stripped == "providers:":
            providers_indent, provider_indent, models_indent, item_indent, provider = indent, -1, -1, -1, ""
            continue
        if providers_indent < 0:
            continue
        if indent <= providers_indent:
            providers_indent = -1
            continue
        key = re.match(r"^(- )?([A-Za-z0-9_.\-]+):\s*(.*)$", stripped)
        if not key:
            continue
        dash, name, value = key.group(1), key.group(2), key.group(3).strip().strip("'\"")
        if not dash and (provider_indent < 0 or indent == provider_indent) and not value:
            provider, provider_indent, models_indent, item_indent = name, indent, -1, -1
        elif provider and not dash and name == "models" and indent > provider_indent:
            models_indent, item_indent = indent, -1
        elif models_indent >= 0 and indent <= models_indent:
            models_indent = item_indent = -1
        elif models_indent >= 0 and dash:
            item_indent = indent  # a new model entry
            if name == "id" and value:
                found.append(f"{provider}/{value}")
        elif models_indent >= 0 and name == "id" and value and indent == item_indent + 2:
            found.append(f"{provider}/{value}")
    return found


class DshBackend(Backend):
    name = "dsh"
    label = "DeepSeek Harness"
    binary = "dsh"
    can_fork = False  # headless dsh refuses forked sessions
    model_hint = "provider/model as configured in dsh (see `models`)"
    effort_hint = "the ids the model lists (e.g. low, medium, high); needs model"

    @staticmethod
    def split_model(model: str) -> tuple[str, str]:
        provider, _, name = model.partition("/")
        if not provider or not name:
            raise ValueError(f"dsh models are written provider/model (see swarm{{action:\"models\"}}), got {model!r}")
        return provider, name

    def models(self) -> list[str]:
        """The ``provider/model`` pairs this machine's dsh headless profile has, cached."""
        global _models_cache
        now = time.time()
        if _models_cache and now - _models_cache[0] < MODELS_CACHE_SECONDS:
            return _models_cache[1]
        try:
            out = subprocess.run(self._base() + ["--profile", "headless", "--dump-config"], capture_output=True,
                                 text=True, timeout=60, stdin=subprocess.DEVNULL)
            found = parse_models(out.stdout) if out.returncode == 0 else []
        except (OSError, subprocess.SubprocessError):
            found = []
        _models_cache = (now, found)
        return found

    def check_effort(self, model: str, effort: str) -> None:
        if not model:
            raise ValueError("dsh sets the reasoning effort on the model: pass model (provider/model) "
                             "together with effort")

    def check_model(self, model: str) -> None:
        self.split_model(model)
        known = self.models()
        if known and model not in known:
            raise ValueError(f"dsh has no model {model!r} here; its headless profile has: {', '.join(known)}")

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
        # Use the provider keys saved in dsh's credentials store (the headless profile disables it).
        layers: list[dict[str, Any]] = [{"insert": [entry]}, {"id": "credentials", "disabled": False}]
        if member.get("model"):
            provider, name = self.split_model(member["model"])
            config = {"provider": provider, "model": name}
            if member.get("effort"):
                config["reasoningEffort"] = member["effort"]
            layers.append({"id": "agent-default-model", "config": config})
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

    def hint(self, error):
        if re.search(r"no credential|MISSING_CREDENTIAL", error):
            return ("dsh has no key for this provider. Save it in dsh (its Models page) or export the variable the "
                    "error names in the environment the harness starts OpenSwarm with, then retry the worker.")
        if re.search(r"no configured model|no adapter registered", error):
            return "Pick a provider/model that dsh has; the models list shows them."
        return ""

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
        elif kind == "text" and isinstance(event.get("text"), str):
            steps.words("text", event["text"])
        elif kind in ("reasoning", "thinking") and isinstance(event.get("text"), str):
            steps.words("think", event["text"])
        elif kind == "final":
            reason = event.get("reason")
            failed = isinstance(reason, dict) and reason.get("kind") not in (None, "completed")
            steps.finish((((reason.get("error") or {}).get("message")) or f"turn ended: {reason.get('kind')}")
                         if failed else None)
        elif kind == "error":
            steps.fail(event.get("message") or "error")
        elif kind == "status" and isinstance(event.get("usage"), dict):
            # one model call; cache hits are counted apart from inputTokens
            u = event["usage"]
            steps.tokens((u.get("inputTokens") or 0) + (u.get("cacheReadTokens") or 0), u.get("outputTokens"))
        else:
            return kind in ("session", "status")
        return True
