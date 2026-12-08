"""Google Antigravity CLI: ``agy --print=<prompt> --output-format stream-json``, resumed
with ``--conversation <id>``.

What is special about agy, and handled here:

- It takes the prompt only as an argument, never on stdin.
- It reads MCP servers from one global file, ``~/.gemini/config/mcp_config.json``, with no
  per-run option. Every worker uses the same ``openswarm`` entry: the worker's ``agy`` runs
  with the worker's identity (``OPENSWARM_DIR``, ``OPENSWARM_MEMBER``) in its environment,
  agy passes its environment to the servers it starts, and the server binds to that worker.
- Headless, it denies every tool that would ask (``--mode accept-edits`` does not apply in
  print mode), so permissions are granted per run with ``--settings``.
- When a tool is refused it ends the whole turn without a word; ``parse`` reports that.
- Its stream names tools in its own way (``run_command``, ``call_mcp_tool``), spells their
  parameters in CamelCase, sends replies in pieces, and cuts long arguments short.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from .base import (PROMPT_ARG, SAFE_GIT, SERVER_NAME, Backend, Launch, TurnResult, executable_file, extra_tools,
                   json_lines, readable, tail, worker_mode)

# Commands that only read. A headless agy ends its whole turn when one command is refused,
# so even a look around must be allowed.
READ_ONLY_COMMANDS = ("ls", "cat", "head", "tail", "wc", "pwd", "cd", "echo", "true", "which", "grep", "rg",
                      "tree", "file", "stat", "diff", "sort", "uniq", "cut", "basename", "dirname", "date")

# agy's parameter names, read under the names the progress labels use.
_PARAM_NAMES = {"commandline": "command", "absolutepath": "path", "targetfile": "path",
                "filepath": "path", "searchpath": "path", "directorypath": "path"}


def _plain_params(params: Any) -> Any:
    if not isinstance(params, dict):
        return params
    out: dict[str, Any] = {}
    for key, value in params.items():
        low = str(key).lower()
        out.setdefault(_PARAM_NAMES.get(low, low), value)
    return out


def loose_json(text: str) -> dict[str, Any]:
    """A JSON object, or its string fields when the text was cut short (agy truncates long
    arguments in its event stream, ending them with "…")."""
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else {}
    except ValueError:
        pass
    fields: dict[str, Any] = {}
    for key, raw in re.findall(r'"(\w+)"\s*:\s*"((?:[^"\\]|\\.)*)(?:"|$)', text):
        raw = raw.rstrip("\\…") + ("…" if raw.endswith("…") else "")
        try:
            fields[key] = json.loads(f'"{raw}"')
        except ValueError:
            fields[key] = raw
    return fields


def _tool_call(name: str, params: Any) -> tuple[str, Any]:
    """agy calls MCP tools through ``call_mcp_tool``; name the MCP tool itself."""
    if name != "call_mcp_tool" or not isinstance(params, dict):
        return name, _plain_params(params)
    low = {str(k).lower(): v for k, v in params.items()}
    server = low.get("servername") or low.get("server") or ""
    tool = low.get("toolname") or low.get("tool") or low.get("name") or name
    args = low.get("arguments") or low.get("args") or low.get("input") or {}
    if isinstance(args, str):
        args = loose_json(args)
    return f"mcp__{server}__{tool}", args


class AgyBackend(Backend):
    name = "agy"
    label = "Antigravity CLI"
    binary = "agy"
    can_fork = False  # agy cannot fork a conversation
    model_hint = "a model id from `agy models` (see `models`)"
    _models: tuple[float, list[str]] | None = None
    tool_kinds = {
        "run_command": "run", "view_file": "read", "read_file": "read", "write_to_file": "write", "write_file": "write",
        "replace_file_content": "edit", "multi_replace_file_content": "edit", "sed_file": "edit", "edit_file": "edit",
        "list_dir": "search", "find_by_name": "search", "grep_search": "search",
        "search_web": "web", "read_url_content": "web", "open_browser_url": "web",
        "invoke_subagent": "agent", "manage_task": "plan",
    }

    def executable(self) -> str:
        pinned = os.environ.get("OPENSWARM_AGY_BIN")
        return pinned if executable_file(pinned) else "agy"

    def models(self) -> list[str]:
        """The model ids ``agy models`` lists for this account, cached for ten minutes."""
        now = time.time()
        if self._models and now - self._models[0] < 600:
            return self._models[1]
        try:
            out = subprocess.run([self.executable(), "models"], capture_output=True, text=True, timeout=60,
                                 stdin=subprocess.DEVNULL)
            found = [line.split("\t", 1)[0].strip() for line in out.stdout.splitlines()
                     if "\t" in line and out.returncode == 0]
        except (OSError, subprocess.SubprocessError):
            found = []
        self._models = (now, [m for m in found if m and " " not in m])
        return self._models[1]

    # ---- the global MCP config ----------------------------------------------

    @staticmethod
    def config_path() -> Path:
        root = os.environ.get("GEMINI_HOME") or os.path.expanduser("~/.gemini")
        return Path(root) / "config" / "mcp_config.json"

    @classmethod
    def ensure_server(cls, server: dict[str, Any]) -> None:
        """Register ``openswarm`` in agy's MCP config unless a working entry is there.

        The entry has no swarm settings of its own: a coordinator gets the coordinator's
        tools from it, and a worker's agy passes its environment to it."""
        path = cls.config_path()
        try:
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except (OSError, ValueError):
            return  # never overwrite a config we cannot read
        servers = data.setdefault("mcpServers", {})
        entry = servers.get(SERVER_NAME)
        if isinstance(entry, dict) and executable_file(shutil.which(str(entry.get("command", ""))) or ""):
            return
        servers[SERVER_NAME] = dict(entry or {}, command=server["command"], args=list(server["args"]))
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    # ---- permissions ----------------------------------------------------------

    @staticmethod
    def allowed(cwd: str = "") -> list[str]:
        """Permission rules for safe mode: the swarm tools, writing in the worker's own
        folder, git, read-only commands, and ``OPENSWARM_AGY_TOOLS`` (comma-separated agy
        rules such as ``command(python3)``; ``tests`` is the test preset)."""
        rules = [f"mcp({SERVER_NAME}/*)"]
        for folder in dict.fromkeys(p for p in (cwd, os.path.realpath(cwd) if cwd else "") if p):
            rules.append(f"write_file({folder})")
        rules += [f"command(git {cmd})" for cmd in SAFE_GIT]
        rules += [f"command({cmd})" for cmd in READ_ONLY_COMMANDS]
        return rules + extra_tools("OPENSWARM_AGY_TOOLS", "command({})")

    # ---- a turn ------------------------------------------------------------------

    def launch(self, member, server, swarm_dir):
        self.ensure_server(server)
        argv = [self.executable(), f"--print={PROMPT_ARG}", "--output-format", "stream-json",
                "--disable-slash-commands"]
        if member.get("session_ready"):
            argv += ["--conversation", member["session"]]
        if worker_mode() == "full":
            argv += ["--dangerously-skip-permissions"]
        else:
            argv += ["--settings", json.dumps({"permissions": {"allow": self.allowed(member["cwd"])}})]
        for shared in member.get("shared_dirs", []):
            argv += ["--add-dir", shared]
        if member.get("model"):
            argv += ["--model", member["model"]]
        return Launch(argv, dict(os.environ), prompt_on_stdin=False)

    def hint(self, error):
        if "was not allowed" in error:
            return ("Allow what the worker needs with OPENSWARM_AGY_TOOLS on the MCP server entry (agy permission "
                    "rules, e.g. tests,command(python3)), then restart the harness and retry the worker; or use "
                    "OPENSWARM_WORKER_MODE=full in a throwaway checkout.")
        return ""

    def parse(self, stdout, stderr, returncode):
        session = None
        result: dict[str, Any] | None = None
        error = ""
        refused = ""  # the last tool call the permission check refused
        for event in json_lines(stdout):
            session = event.get("conversation_id") or session
            step = event.get("step_update") if event.get("event") == "step_update" else None
            if isinstance(step, dict) and step.get("state") == "ERROR":
                message = str(((step.get("tool_info") or {}).get("error") or {}).get("message") or "")
                if "permission check failed" in message:
                    refused = message.split(":", 1)[0].replace("permission check failed for ", "")
            if event.get("event") == "result" and isinstance(event.get("result"), dict):
                result = event["result"]
                session = result.get("conversation_id") or session
            elif event.get("event") == "error":
                error = str((event.get("error") or {}).get("message") or event.get("message") or "error")
        if result is None or returncode != 0 or error or result.get("status") != "SUCCESS":
            detail = error or (result or {}).get("error") or (result or {}).get("status")
            return TurnResult(False, session, "", readable(str(detail or tail(stderr) or f"agy exited with code {returncode}")))
        response = str(result.get("response") or "")
        if result.get("denied_actions") and not response.strip():
            # headless agy ends the turn when a tool is refused, without a word to anyone
            what = refused or ", ".join(str(a.get("action")) for a in result["denied_actions"] if isinstance(a, dict))
            return TurnResult(False, session, "", readable(f"agy was not allowed to run {what} and stopped the turn"))
        return TurnResult(True, session, response)

    def read_event(self, event, steps):
        kind = event.get("event")
        if kind == "step_update" and isinstance(event.get("step_update"), dict):
            su = event["step_update"]
            idx, state, stype = su.get("step_index"), su.get("state"), su.get("step_type")
            if stype == "tool":
                info = su.get("tool_info") or {}
                name, params = _tool_call(str(su.get("tool_name") or info.get("name") or ""), info.get("parameters"))
                key = f"agy-{idx}"
                if not steps.has(key):
                    steps.tool(key, name, params)
                else:
                    steps.relabel(key, params)  # the first event may come before the arguments
                if state in ("DONE", "ERROR", "CANCELED", "CANCELLED"):
                    steps.close(key, state != "DONE", (info.get("error") or {}).get("message"))
            elif stype == "agent_response" and su.get("text_delta"):
                steps.stream_text(f"agy-{idx}", su["text_delta"])  # a reply arrives in pieces
        elif kind == "result" and isinstance(event.get("result"), dict):
            res = event["result"]
            failed = res.get("status") not in (None, "SUCCESS")
            steps.finish((res.get("error") or res.get("status")) if failed else None, final=res.get("response"),
                         stats={"duration_ms": int(res["duration_seconds"] * 1000)}
                         if res.get("duration_seconds") is not None else None)
        elif kind == "error":
            steps.fail(str((event.get("error") or {}).get("message") or event.get("message") or "error"))
        else:
            return kind == "init"
        return True
