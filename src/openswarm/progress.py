"""What a worker did inside its turns, read from the turn logs.

Every turn writes ``logs/<name>.<turn>.prompt`` and the CLI's event stream to
``logs/<name>.<turn>.out`` while it runs. This module turns those streams into
plain steps (read a file, ran a command, posted to the board, said something)
for the live board. It understands the three worker CLIs by the shape of
their events, so it needs no backend name:

- Claude Code ``--output-format stream-json``: ``assistant`` / ``user`` / ``result``
  (older turns written with ``--output-format json`` hold only the ``result``)
- DeepSeek Harness ``--json``: ``tool_call`` / ``tool_result`` / ``text`` / ``final``
- Codex ``exec --json``: ``item.started`` / ``item.completed`` / ``turn.completed``
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

TEXT_LIMIT = 4000
LABEL_LIMIT = 160
STEP_LIMIT = 400
_CACHE: dict[str, tuple[int, int, dict[str, Any]]] = {}
_CACHE_MAX = 256

_KINDS = {
    "read": "read", "notebookread": "read", "view": "read", "cat": "read",
    "edit": "edit", "multiedit": "edit", "notebookedit": "edit", "apply_patch": "edit", "patch": "edit",
    "str_replace": "edit", "write": "write", "create": "write",
    "bash": "run", "shell": "run", "exec": "run", "exec_command": "run", "command": "run", "run": "run",
    "grep": "search", "glob": "search", "ls": "search", "list": "search", "find": "search", "search": "search",
    "webfetch": "web", "websearch": "web", "web_search": "web", "fetch": "web",
    "todowrite": "plan", "todo": "plan", "todo_write": "plan", "update_plan": "plan",
    "task": "agent", "agent": "agent",
}


def _short(value: Any, limit: int = LABEL_LIMIT) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _clip(value: Any, limit: int = TEXT_LIMIT) -> str:
    text = str(value or "").strip()
    return text if len(text) <= limit else text[:limit] + "…"


def tool_kind(tool: str) -> str:
    """A tool name in any CLI's spelling, as one of a few plain kinds."""
    name = tool.lower()
    for suffix, kind in (("post_message", "post"), ("read_board", "board"), ("swarm_wait", "wait")):
        if name.endswith(suffix):
            return kind
    if name.endswith(("__swarm", "_swarm", ".swarm")) and "openswarm" in name:
        return "team"
    return _KINDS.get(re.split(r"__|\.|/", name)[-1], "tool")


def _roots(cwd: str) -> list[str]:
    """Directories to drop from paths: the worker's own folder, then the swarm's
    (other workers' workspaces read as ``workspaces/<name>/...``)."""
    out: list[str] = []
    for root in (cwd or "").split(os.pathsep):
        for r in (root, os.path.realpath(root) if root else ""):
            r = r.rstrip(os.sep)
            if r and r not in out:
                out.append(r)
    return out


def _rel(path: str, cwd: str) -> str:
    path = str(path)
    for root in _roots(cwd):
        if path.startswith(root + os.sep):
            return path[len(root) + 1:]
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path.startswith(home + os.sep) else path


def _shorten(text: str, cwd: str) -> str:
    """Paths inside a command line, shortened like ``_rel``."""
    for root in _roots(cwd):
        text = text.replace(root + os.sep, "")
    home = os.path.expanduser("~")
    return text.replace(home + os.sep, "~" + os.sep)


def _label(kind: str, inp: Any, cwd: str) -> str:
    if not isinstance(inp, dict):
        return _short(inp) if isinstance(inp, str) and kind != "post" else ""
    for key in ("file_path", "path", "notebook_path", "filePath", "file"):
        if isinstance(inp.get(key), str) and inp[key]:
            return _short(", ".join(_rel(p.strip(), cwd) for p in inp[key].split(",")))
    if inp.get("command"):
        cmd = inp["command"]
        return _short(_shorten(" ".join(map(str, cmd)) if isinstance(cmd, list) else str(cmd), cwd))
    if kind == "post":
        channel = inp.get("channel")
        return _short(("#" + channel + " " if channel and channel != "main" else "") + str(inp.get("text", "")))
    if kind == "team":
        return _short(" ".join(str(inp[k]) for k in ("action", "name") if inp.get(k)))
    if kind == "plan" and isinstance(inp.get("todos"), list):
        return str(len(inp["todos"]))
    if kind in ("board", "wait"):
        return ""
    for key in ("pattern", "query", "url", "description", "prompt", "patch"):
        if isinstance(inp.get(key), str) and inp[key]:
            text = inp[key]
            if key == "patch":
                files = re.findall(r"\*\*\* (?:Update|Add|Delete) File: (.+)", text)
                text = ", ".join(_rel(f.strip(), cwd) for f in files) or text
            return _short(text)
    return ""


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
    return "" if content is None else str(content)


def parse_turn(text: str, cwd: str = "") -> dict[str, Any]:
    """Steps from one turn's event stream (complete lines only; a running turn is fine).

    Returns ``{"steps": [...], "done": bool, "error": str, "stats": {...}}``. A step is
    ``{"kind", "tool", "label", "status"}`` for a tool call (status ``running`` /
    ``done`` / ``failed``) or ``{"kind": "text" | "think", "text"}`` for words.
    """
    steps: list[dict[str, Any]] = []
    calls: dict[str, dict[str, Any]] = {}
    out: dict[str, Any] = {"done": False, "error": "", "stats": {}}

    def tool(call_id: Any, name: str, inp: Any) -> None:
        kind = tool_kind(name or "")
        step = {"kind": kind, "tool": name, "label": _label(kind, inp, cwd), "status": "running"}
        steps.append(step)
        if call_id:
            calls[str(call_id)] = step

    def close(call_id: Any, failed: bool, result: Any = None) -> None:
        step = calls.get(str(call_id))
        if step is None:
            return
        step["status"] = "failed" if failed else "done"
        if failed and result:
            step["error"] = _short(_content_text(result), 300)

    def words(kind: str, value: Any) -> None:
        value = str(value or "").strip()
        if value:
            steps.append({"kind": kind, "text": _clip(value)})

    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")

        # Claude Code
        if kind == "assistant":
            for block in (event.get("message") or {}).get("content") or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    tool(block.get("id"), block.get("name", ""), block.get("input"))
                elif block.get("type") == "text":
                    words("text", block.get("text"))
                elif block.get("type") == "thinking":
                    words("think", block.get("thinking"))
        elif kind == "user":
            content = (event.get("message") or {}).get("content")
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    close(block.get("tool_use_id"), bool(block.get("is_error")), block.get("content"))
        elif kind == "result":
            out["done"] = True
            if event.get("is_error"):
                out["error"] = _short(event.get("result") or event.get("subtype") or "error", 600)
            elif not steps:
                words("text", event.get("result"))  # a turn logged with --output-format json
            for key in ("duration_ms", "total_cost_usd", "num_turns"):
                if event.get(key) is not None:
                    out["stats"][key] = event[key]

        # DeepSeek Harness
        elif kind == "tool_call":
            tool(event.get("callId"), event.get("tool", ""), event.get("input"))
        elif kind == "tool_result":
            close(event.get("callId"), event.get("status") not in (None, "completed", "success", "ok"), event.get("result"))
        elif kind == "text":
            words("text", event.get("text"))
        elif kind in ("reasoning", "thinking"):
            words("think", event.get("text"))
        elif kind == "final":
            out["done"] = True
            reason = event.get("reason")
            if isinstance(reason, dict) and reason.get("kind") not in (None, "completed"):
                out["error"] = _short(((reason.get("error") or {}).get("message")) or f"turn ended: {reason.get('kind')}", 600)
        elif kind == "error":
            out["error"] = _short(event.get("message") or "error", 600)

        # Codex
        elif kind in ("item.started", "item.updated", "item.completed"):
            item = event.get("item") or {}
            itype, iid, finished = item.get("type"), item.get("id"), kind == "item.completed"
            if itype == "agent_message":
                if finished:
                    words("text", item.get("text"))
            elif itype == "reasoning":
                if finished:
                    words("think", item.get("text"))
            elif itype in ("command_execution", "file_change", "mcp_tool_call", "web_search", "todo_list"):
                if str(iid) not in calls:
                    if itype == "command_execution":
                        tool(iid, "shell", {"command": item.get("command", "")})
                    elif itype == "file_change":
                        paths = [c.get("path", "") for c in item.get("changes") or [] if isinstance(c, dict)]
                        tool(iid, "apply_patch", {"path": ",".join(p for p in paths if p)})
                    elif itype == "mcp_tool_call":
                        tool(iid, f"mcp__{item.get('server', '')}__{item.get('tool', '')}", item.get("arguments") or {})
                    elif itype == "web_search":
                        tool(iid, "web_search", {"query": item.get("query", "")})
                    else:
                        tool(iid, "update_plan", {})
                if finished:
                    close(iid, item.get("status") == "failed" or item.get("exit_code") not in (None, 0),
                          item.get("aggregated_output") or (item.get("error") or {}).get("message"))
        elif kind == "turn.completed":
            out["done"] = True
        elif kind == "turn.failed":
            out["done"] = True
            out["error"] = _short((event.get("error") or {}).get("message") or "turn failed", 600)

    out["total"] = len(steps)
    out["actions"] = sum(1 for s in steps if "tool" in s)
    out["steps"] = steps[-STEP_LIMIT:]
    return out


def _parse_file(path: Path, cwd: str) -> dict[str, Any]:
    try:
        st = path.stat()
    except OSError:
        return {"steps": [], "done": False, "error": "", "stats": {}, "total": 0, "actions": 0}
    hit = _CACHE.get(str(path))
    if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2]
    text = path.read_text(encoding="utf-8", errors="replace")
    end = text.rfind("\n")
    result = parse_turn(text[: end + 1] if end >= 0 else "", cwd)  # skip a line still being written
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.pop(next(iter(_CACHE)))
    _CACHE[str(path)] = (st.st_mtime_ns, st.st_size, result)
    return result


def _cwds(logs: Path, member: dict[str, Any]) -> str:
    return os.pathsep.join(p for p in (str(member.get("cwd") or ""), str(logs.parent)) if p)


def turn_numbers(logs: Path, name: str) -> list[int]:
    pattern = re.compile(rf"^{re.escape(name)}\.(\d+)\.prompt$")
    try:
        found = {int(m.group(1)) for f in os.listdir(logs) if (m := pattern.match(f))}
    except OSError:
        return []
    return sorted(found)


def _reason(prompt_path: Path) -> str:
    try:
        head = prompt_path.read_text(encoding="utf-8", errors="replace")[:200]
    except OSError:
        return "wake"
    if head.startswith("You are"):
        return "brief"
    if "interrupted" in head:
        return "resume"
    return "wake"


def turn_summary(logs: Path, name: str, n: int, member: dict[str, Any], with_steps: bool = False) -> dict[str, Any]:
    """One turn: when it ran, how it ended, and (``with_steps``) what it did."""
    base = logs / f"{name}.{n:03d}"
    prompt, out_path, err_path = Path(f"{base}.prompt"), Path(f"{base}.out"), Path(f"{base}.err")
    running = member.get("state") == "working" and n == int(member.get("turns") or 0) + 1
    info: dict[str, Any] = {"n": n, "reason": _reason(prompt), "running": running}
    try:
        info["started"] = prompt.stat().st_mtime
    except OSError:
        info["started"] = None
    parsed = _parse_file(out_path, _cwds(logs, member))
    if not running:
        try:
            info["ended"] = max(out_path.stat().st_mtime, err_path.stat().st_mtime)
        except OSError:
            info["ended"] = info["started"]
    if running:
        status = "running"
    elif parsed["error"]:
        status = "failed"
    elif parsed["done"]:
        status = "ok"
    else:
        status = "failed" if n == int(member.get("turns") or 0) and member.get("error") else "stopped"
    info["status"] = status
    info["error"] = parsed["error"] or (member.get("error", "") if status == "failed" and n == member.get("turns") else "")
    info["actions"] = parsed["actions"]
    if parsed["stats"]:
        info["stats"] = parsed["stats"]
    if with_steps:
        info["items"] = parsed["steps"]
        info["hidden"] = parsed["total"] - len(parsed["steps"])
    return info


def member_progress(logs: Path, name: str, member: dict[str, Any], turn: int | None = None) -> dict[str, Any]:
    """Every turn of a worker, with the steps of ``turn`` (default: the latest)."""
    numbers = turn_numbers(logs, name)
    if not numbers:
        return {"name": name, "turns": [], "turn": None}
    pick = turn if turn in numbers else numbers[-1]
    return {"name": name,
            "turns": [turn_summary(logs, name, n, member) for n in numbers],
            "turn": turn_summary(logs, name, pick, member, with_steps=True)}


def current_activity(logs: Path, name: str, member: dict[str, Any]) -> dict[str, Any] | None:
    """For a working member: its turn number, step count and latest step."""
    if member.get("state") != "working":
        return None
    n = int(member.get("turns") or 0) + 1
    parsed = _parse_file(logs / f"{name}.{n:03d}.out", _cwds(logs, member))
    last = parsed["steps"][-1] if parsed["steps"] else None
    if last and last.get("text"):
        last = {"kind": last["kind"], "text": _short(last["text"], 140)}
    return {"turn": n, "actions": parsed["actions"], "last": last}
