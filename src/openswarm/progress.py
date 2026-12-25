"""What a worker did inside its turns, read from the turn logs.

Every turn writes ``logs/<name>.<turn>.prompt`` and the CLI's event stream to
``logs/<name>.<turn>.out`` while it runs. This module turns those streams into plain
steps (read a file, ran a command, posted to the board, said something) for the live
board. The events themselves are read by each harness (``Backend.read_event`` in
``openswarm.harnesses``) into a ``Steps`` record; this module owns the step model, the
labels and the turn summaries.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

from .harnesses import BACKENDS, HARNESSES, Backend
from .harnesses.base import json_lines

TEXT_LIMIT = 4000
LABEL_LIMIT = 160
STEP_LIMIT = 400
TODO_LIMIT = 30
_TODO_STATES = ("pending", "in_progress", "completed")
_CACHE: dict[str, tuple[int, int, dict[str, Any]]] = {}
_CACHE_MAX = 256

# Tool names, in the spellings most CLIs share, as a few plain kinds. A harness adds its
# own names in ``Backend.tool_kinds``.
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


def tool_kind(tool: str, extra: dict[str, str] | None = None) -> str:
    """A tool name in any CLI's spelling, as one of a few plain kinds."""
    name = tool.lower()
    for suffix, kind in (("post_message", "post"), ("read_board", "board"), ("swarm_wait", "wait")):
        if name.endswith(suffix):
            return kind
    if name.endswith(("__swarm", "_swarm", ".swarm")) and "openswarm" in name:
        return "team"
    if name.endswith(("_todo", ".todo")) and "openswarm" in name:
        return "plan"
    last = re.split(r"__|\.|/", name)[-1]
    return (extra or {}).get(last) or _KINDS.get(last, "tool")


def _roots(cwd: str) -> list[str]:
    """Directories to drop from paths: the worker's own folder, then the swarm's
    (other workers' workspaces read as ``workspaces/<name>/...``)."""
    out: list[str] = []
    for root in (cwd or "").split(os.pathsep):
        for r in (root, os.path.realpath(root) if root else ""):
            r = r.rstrip("/\\")
            if r and r not in out:
                out.append(r)
    return out


def _spellings(root: str) -> tuple[str, ...]:
    # A Windows cwd uses backslashes, but CLIs log paths with either separator
    spellings = {root, root.replace("\\", "/"), root.replace("/", "\\")}
    return tuple(s + sep for s in spellings for sep in ("/", "\\"))


def _rel(path: str, cwd: str) -> str:
    path = str(path)
    for root in _roots(cwd):
        for prefix in _spellings(root):
            if path.startswith(prefix):
                return path[len(prefix):]
    home = os.path.expanduser("~")
    return next(("~" + path[len(p) - 1:] for p in _spellings(home) if path.startswith(p)), path)


def _shorten(text: str, cwd: str) -> str:
    """Paths inside a command line, shortened like ``_rel``."""
    for root in _roots(cwd):
        for prefix in _spellings(root):
            text = text.replace(prefix, "")
    home = os.path.expanduser("~")
    for prefix in _spellings(home):
            text = text.replace(prefix, "~" + prefix[-1])
    return text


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


def _todos(inp: Any) -> list[dict[str, str]] | None:
    """The list a plan call carries: ``todos`` of ``{content, status}``, the shape of the
    ``todo`` tool and of the plan tools of some CLIs. ``None`` when the call has no list."""
    items = inp.get("todos") if isinstance(inp, dict) else None
    if not isinstance(items, list):
        return None
    todo = [{"text": _short(i["content"], 200),
             "status": i["status"] if i.get("status") in _TODO_STATES else "pending"}
            for i in items if isinstance(i, dict) and str(i.get("content") or "").strip()]
    return todo[:TODO_LIMIT]


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
    return "" if content is None else str(content)


class Steps:
    """The steps of one turn, as a harness reads them from its event stream.

    A step is ``{"kind", "tool", "label", "status"}`` for a tool call (status
    ``running`` / ``done`` / ``failed``) or ``{"kind": "text" | "think", "text"}`` for words.
    """

    def __init__(self, cwd: str = "", kinds: dict[str, str] | None = None):
        self.cwd = cwd
        self.kinds = kinds or {}
        self.steps: list[dict[str, Any]] = []
        self.calls: dict[str, dict[str, Any]] = {}
        self.pieces: dict[str, tuple[dict[str, Any], str]] = {}
        self.done = False
        self.error = ""
        self.stats: dict[str, Any] = {}
        self.usage = {"input": 0, "output": 0, "cached": 0}
        self.todo: list[dict[str, str]] = []  # the worker's latest plan for this turn

    def tool(self, call_id: Any, name: str, inp: Any) -> None:
        """A tool call started."""
        kind = tool_kind(name or "", self.kinds)
        step = {"kind": kind, "tool": name, "label": _label(kind, inp, self.cwd), "status": "running"}
        self.steps.append(step)
        if call_id:
            self.calls[str(call_id)] = step
        self._plan(step, inp)

    def _plan(self, step: dict[str, Any], inp: Any) -> None:
        """A plan call replaces the turn's todo list with the whole list it carries."""
        todo = _todos(inp) if step["kind"] == "plan" else None
        if todo is not None:
            self.todo = todo

    def has(self, call_id: Any) -> bool:
        return str(call_id) in self.calls

    def relabel(self, call_id: Any, inp: Any) -> None:
        """Label a call whose first event had no arguments yet."""
        step = self.calls.get(str(call_id))
        if step is not None and not step["label"]:
            step["label"] = _label(step["kind"], inp, self.cwd)
            self._plan(step, inp)

    def close(self, call_id: Any, failed: bool, result: Any = None) -> None:
        """A tool call finished."""
        step = self.calls.get(str(call_id))
        if step is None:
            return
        step["status"] = "failed" if failed else "done"
        if failed and result:
            step["error"] = _short(_content_text(result), 300)

    def words(self, kind: str, value: Any) -> None:
        """Something the agent said (``text``) or thought (``think``)."""
        value = str(value or "").strip()
        if value:
            self.steps.append({"kind": kind, "text": _clip(value)})

    def stream_text(self, key: str, piece: Any) -> None:
        """One piece of a reply that arrives in pieces; all pieces of ``key`` make one step."""
        step, text = self.pieces.get(key) or ({"kind": "text", "text": ""}, "")
        if key not in self.pieces:
            self.steps.append(step)
        text += str(piece)
        step["text"] = _clip(text)
        self.pieces[key] = (step, text)

    def tokens(self, input: Any = 0, output: Any = 0, cached: Any = 0) -> None:
        """Tokens one model call (or a whole turn) used. ``input`` counts everything read,
        cached or not; ``cached`` the part of it read from the prompt cache; ``output``
        everything written, thinking included."""
        for key, value in (("input", input), ("output", output), ("cached", cached)):
            if isinstance(value, (int, float)) and value > 0:
                self.usage[key] += int(value)

    def fail(self, error: Any) -> None:
        """The CLI reported an error (the turn may still go on)."""
        self.error = _short(error, 600)

    def finish(self, error: Any = None, final: Any = None, stats: dict[str, Any] | None = None) -> None:
        """The turn ended: with ``error``, or with the ``final`` reply (shown when no step
        was recorded, as for turns logged before steps were streamed)."""
        self.done = True
        if error:
            self.error = _short(error, 600)
        elif not self.steps:
            self.words("text", final)
        if stats:
            self.stats.update(stats)

    def result(self) -> dict[str, Any]:
        steps = [s for s in self.steps if s.get("kind") != "text" or s.get("text")]
        return {"done": self.done, "error": self.error, "stats": self.stats, "total": len(steps),
                "actions": sum(1 for s in steps if "tool" in s), "steps": steps[-STEP_LIMIT:],
                "tokens": dict(self.usage), "todo": self.todo}


def parse_turn(text: str, cwd: str = "", backend: str | None = None) -> dict[str, Any]:
    """Steps from one turn's event stream (complete lines only; a running turn is fine).

    ``backend`` names the harness that wrote it; without one, every harness gets to read
    each event (their event shapes do not overlap).

    Returns ``{"steps": [...], "done", "error", "stats", "total", "actions"}``.
    """
    readers: list[Backend] = [BACKENDS[backend]] if backend in BACKENDS else list(HARNESSES)
    kinds: dict[str, str] = {}
    for be in readers:
        kinds.update(be.tool_kinds)
    steps = Steps(cwd, kinds)
    for event in json_lines(text):
        for be in readers:
            if be.read_event(event, steps):
                break
    return steps.result()


def _parse_file(path: Path, cwd: str, backend: str | None = None) -> dict[str, Any]:
    try:
        st = path.stat()
    except OSError:
        return {"steps": [], "done": False, "error": "", "stats": {}, "total": 0, "actions": 0,
                "tokens": {"input": 0, "output": 0, "cached": 0}, "todo": []}
    hit = _CACHE.get(str(path))
    if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2]
    text = path.read_text(encoding="utf-8", errors="replace")
    end = text.rfind("\n")
    result = parse_turn(text[: end + 1] if end >= 0 else "", cwd, backend)  # skip a line still being written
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
    parsed = _parse_file(out_path, _cwds(logs, member), member.get("backend"))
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
    info["tokens"] = parsed["tokens"]
    if with_steps:
        info["todo"] = parsed["todo"]
        info["items"] = parsed["steps"]
        info["hidden"] = parsed["total"] - len(parsed["steps"])
    return info


def member_progress(logs: Path, name: str, member: dict[str, Any], turn: int | None = None) -> dict[str, Any]:
    """Every turn of a worker, with the steps of ``turn`` (default: the latest)."""
    numbers = turn_numbers(logs, name)
    if not numbers:
        return {"name": name, "turns": [], "usage": usage([]), "turn": None}
    pick = turn if turn in numbers else numbers[-1]
    turns = [turn_summary(logs, name, n, member) for n in numbers]
    return {"name": name, "turns": turns, "usage": usage(turns),
            "turn": turn_summary(logs, name, pick, member, with_steps=True)}


def usage(turns: list[dict[str, Any]], now: float | None = None) -> dict[str, Any]:
    """A worker's tokens, how much of its input came from the prompt cache (``cache``,
    0 to 1), and how fast it writes while it runs. Only time inside turns counts, so
    waiting does not slow it down. The speed (output tokens per second) comes from
    finished turns alone: some CLIs report a turn's tokens only when it ends."""
    now = time.time() if now is None else now
    out = {"seconds": 0.0, "input": 0, "output": 0, "cached": 0, "cache": None, "speed": None}
    done_seconds = done_output = 0.0
    for tn in turns:
        if not tn.get("started"):
            continue
        seconds = max(0.0, (now if tn.get("running") else tn.get("ended") or tn["started"]) - tn["started"])
        tokens = tn.get("tokens") or {}
        out["seconds"] += seconds
        out["input"] += tokens.get("input", 0)
        out["output"] += tokens.get("output", 0)
        out["cached"] += tokens.get("cached", 0)
        if not tn.get("running") and tokens.get("output"):
            done_seconds += seconds
            done_output += tokens["output"]
    out["seconds"] = round(out["seconds"], 1)
    if out["input"]:
        out["cache"] = round(out["cached"] / out["input"], 3)
    if done_seconds >= 1:
        out["speed"] = round(done_output / done_seconds, 1)
    return out


def current_activity(logs: Path, name: str, member: dict[str, Any]) -> dict[str, Any] | None:
    """For a working member: its turn number, step count, latest step and plan progress."""
    if member.get("state") != "working":
        return None
    n = int(member.get("turns") or 0) + 1
    parsed = _parse_file(logs / f"{name}.{n:03d}.out", _cwds(logs, member), member.get("backend"))
    last = parsed["steps"][-1] if parsed["steps"] else None
    if last and last.get("text"):
        last = {"kind": last["kind"], "text": _short(last["text"], 140)}
    activity = {"turn": n, "actions": parsed["actions"], "last": last}
    if parsed["todo"]:
        todo = parsed["todo"]
        doing = next((i for i in todo if i["status"] == "in_progress"), None) or next(
            (i for i in todo if i["status"] == "pending"), None)
        activity["todo"] = {"done": sum(i["status"] == "completed" for i in todo), "total": len(todo),
                            "doing": doing["text"] if doing else ""}
    return activity
