"""The OpenSwarm MCP server.

The same server runs in two modes:

- coordinator (default): started by the user's harness; creates a swarm on
  the first ``swarm add`` and owns it.
- worker: started by a worker's harness with ``OPENSWARM_DIR`` and
  ``OPENSWARM_MEMBER`` set; speaks for that member of that swarm.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
import time
from typing import Any, Literal

import anyio
from mcp.server.fastmcp import FastMCP

from . import compat, lessons, prompts, watchdog, workspace
from .harnesses import BACKENDS, default_backend, worker_access
from .daemon import ensure_daemon
from .store import (LIVE_STATES, MAIN, NAME_RE, RESERVED, Swarm, addressed_to, channel_mentions,
                    channel_of, mentions, visible, wake_trigger)

WAIT_POLL = 0.5
IDLE_CONFIRM_SECONDS = 2.0
READ_LIMIT = 50
MAX_BATCH = 16


def _json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=1)


def _lessons() -> dict[str, Any]:
    """What the coordinator learned in earlier swarms, for the start of a new one."""
    text = lessons.read().strip()
    if not text:
        return {"lessons": "(none yet)", "lessons_note": "Record what this swarm teaches you with "
                "swarm{action:'lessons', text} when it ends or when the user corrects you."}
    return {"lessons": text, "lessons_note": "What you learned in earlier swarms. Weigh them with your "
            "own judgement; what the user says now comes first."}


def _cli(sub: str, swarm: Swarm) -> str:
    """The command a user can paste into a terminal to run ``openswarm <sub>``."""
    if shutil.which("openswarm"):
        return f"openswarm {sub} {swarm.id}"
    script = sys.argv[0] if sys.argv and os.path.basename(sys.argv[0]) == "openswarm" else ""
    if script and os.path.isfile(script):
        return f"{shlex.quote(os.path.abspath(script))} {sub} {swarm.id}"
    return f"{shlex.quote(sys.executable)} -m openswarm {sub} {swarm.id}"


class Session:
    """Who this server speaks for, and in which swarm."""

    def __init__(self) -> None:
        self.member = os.environ.get("OPENSWARM_MEMBER") or "coordinator"
        self.is_worker = bool(os.environ.get("OPENSWARM_MEMBER"))
        self.swarm: Swarm | None = None
        self.pending_title = ""  # a title given before the first worker created the swarm
        if os.environ.get("OPENSWARM_DIR"):
            self.swarm = Swarm(os.environ["OPENSWARM_DIR"])
        elif os.environ.get("OPENSWARM_SWARM"):
            self.swarm = Swarm.find(os.environ["OPENSWARM_SWARM"])

    def require(self) -> Swarm:
        if self.swarm is None:
            raise ValueError("No swarm yet. Start one with swarm{action:'add', name, brief}, "
                             "or reattach with swarm{action:'resume', swarm_id} (see action 'list').")
        return self.swarm

    def me(self, state: dict[str, Any]) -> dict[str, Any]:
        return state["members"].get(self.member, {})

    def view(self, state: dict[str, Any]) -> tuple[list[str], bool]:
        """(channels, sees everything) for this member."""
        return self.me(state).get("channels", []), not self.is_worker

    def concerns(self, state: dict[str, Any], msg: dict[str, Any], mentions_only: bool) -> bool:
        channels, everything = self.view(state)
        if msg["agent"] == self.member:
            return False
        if addressed_to(self.member, msg["text"], channels, everything):
            return True
        return not mentions_only and visible(msg, channels, everything)

    def in_view(self, state: dict[str, Any], msg: dict[str, Any]) -> bool:
        channels, everything = self.view(state)
        return (visible(msg, channels, everything) or addressed_to(self.member, msg["text"], channels, everything)
                or addressed_to(self.member, msg["text"], channels, everything, fyi=True))

    def head_note(self, swarm: Swarm) -> dict[str, int]:
        state = swarm.read_state()
        return {"head": state["head"], "you_have_read": self.me(state).get("last_read_seq", 0)}

    def mark_read(self, swarm: Swarm, seq: int) -> None:
        with swarm.edit() as state:
            member = state["members"].get(self.member)
            if member is not None and seq > member.get("last_read_seq", 0):
                member["last_read_seq"] = seq


def build_server() -> FastMCP:
    session = Session()
    instructions = prompts.COORDINATOR_GUIDE if not session.is_worker else (
        "You are a worker in an OpenSwarm swarm. Use read_board, post_message and swarm_wait "
        "to work with the other members; your first message has your brief and the rules.")
    mcp = FastMCP("openswarm", instructions=instructions, log_level="WARNING")

    # ---- board tools (everyone) ---------------------------------------------

    @mcp.tool()
    def post_message(text: str, channel: str | None = None) -> str:
        """Post a message to the swarm's shared board. Start it with @name for each member who
        must act next (@coordinator, a worker, @all, or @#channel for everyone in a channel):
        only those are woken. Members who only need to know go after "fyi" (`fyi @a @b`): they
        are not woken and see the post when they next read the board. Cite earlier posts by
        number (#12) instead of repeating them.
        `channel`: where to post (default: your home channel, else main)."""
        swarm = session.require()
        if not text.strip():
            raise ValueError("text is empty")
        state = swarm.read_state()
        target = (channel or (session.me(state).get("channels") or [MAIN])[0]).lstrip("#").lower()
        if target != MAIN:
            info = state.get("channels", {}).get(target)
            if info is None:
                raise ValueError(f"no channel #{target} (see swarm{{action:'channel', op:'list'}})")
            if info.get("archived"):
                raise ValueError(f"#{target} is archived")
        seq = swarm.post(session.member, text, target)
        state = swarm.read_state()
        live = {n: m for n, m in state["members"].items() if m["state"] != "killed"}
        wakes = sorted(n for n, m in live.items() if n != session.member
                       and addressed_to(n, text, m.get("channels", []), m["role"] == "coordinator"))
        fyi = sorted(n for n, m in live.items() if n != session.member and n not in wakes
                     and addressed_to(n, text, m.get("channels", []), m["role"] == "coordinator", fyi=True))
        named = mentions(text) | mentions(text, fyi=True)
        unknown = sorted(n for n in named if n != "all" and n not in live
                         and not any(addressed_to(m, f"@{n}") for m in live))
        unknown += sorted("#" + c for c in channel_mentions(text) | channel_mentions(text, fyi=True)
                          if c not in state.get("channels", {}))
        ensure_daemon(swarm)
        result: dict[str, Any] = {"status": "posted", "seq": seq, "channel": target, "wakes": wakes}
        if fyi:
            result["fyi"] = fyi
        if unknown:
            result["warning"] = f"nobody live matches {', '.join('@' + n for n in unknown)}"
        elif not wakes:
            result["note"] = "nobody was @mentioned, so nobody is woken by this post"
        if not session.is_worker and not wakes and "[done]" in text:
            result["lessons"] = ("Before you report to the user: if this swarm taught you something to do "
                                 "differently next time, or the user corrected you, update your lessons with "
                                 "swarm{action:'lessons'}.")
        return _json(result)

    @mcp.tool()
    def read_board(since: int | None = None, limit: int = READ_LIMIT, seqs: list[int] | None = None,
                   channel: str | None = None, status: bool = False) -> str:
        """Read posts from the board, oldest first. By default returns the posts in your view
        (main, your channels, and anything that @mentions you, fyi included) that you have not
        read yet.
        `since`: read everything after that post number (0 = from the start).
        `seqs`: fetch specific posts. `channel`: one channel's posts, or "*" for all channels.
        `status`: instead of posts, every member's state, wake mode and read/post positions."""
        swarm = session.require()
        if status:
            return _status(swarm)
        state = swarm.read_state()
        if seqs:
            wanted = set(seqs)
            msgs = [m for m in swarm.messages(min(wanted) - 1) if m["seq"] in wanted]
            return _json({"messages": msgs, **session.head_note(swarm)})
        start = session.me(state).get("last_read_seq", 0) if since is None else max(0, since)
        msgs = swarm.messages(start)
        if channel == "*":
            pass
        elif channel:
            msgs = [m for m in msgs if channel_of(m) == channel.lstrip("#").lower()]
        else:
            msgs = [m for m in msgs if session.in_view(state, m)]
        limit = max(1, min(limit, 200))
        page, more = msgs[:limit], len(msgs) > limit
        if not channel or channel == "*":
            # Everything up to the head is read, except what did not fit on this page.
            session.mark_read(swarm, page[-1]["seq"] if more else max([state["head"]] + [m["seq"] for m in page]))
        result: dict[str, Any] = {"messages": page, **session.head_note(swarm)}
        if more:
            result["more"] = f"{len(msgs) - limit} more; call read_board{{since: {page[-1]['seq']}}}"
        return _json(result)

    @mcp.tool()
    async def swarm_wait(since: int, mentions_only: bool = True, timeout: int | None = None) -> str:
        """Wait for the next post that concerns you. Pass the highest post number you have
        actually read as `since` (not the board head). mentions_only=true wakes you only for
        @you, @all or @#your-channel; false wakes you for any post in your view.

        Workers: this parks you; end your turn right after it. You are restarted when a
        post concerns you, and waiting costs nothing.
        Coordinator: this blocks until a post concerns you, every worker is idle (nobody
        is coming), or `timeout` seconds pass (default 600, or $OPENSWARM_WAIT_TIMEOUT); then
        read and act. If your client cuts tool calls off sooner, pass a smaller timeout."""
        swarm = session.require()
        if session.is_worker:
            return _park(swarm, since, mentions_only)
        limit = timeout or int(os.environ.get("OPENSWARM_WAIT_TIMEOUT") or 600)
        return await _coordinator_wait(swarm, since, mentions_only, max(5, limit))

    def _park(swarm: Swarm, since: int, mentions_only: bool) -> str:
        state = swarm.read_state()
        since = max(0, min(since, state["head"]))
        pending = [m for m in swarm.messages(since) if session.concerns(state, m, mentions_only)]
        if pending:
            session.mark_read(swarm, pending[-1]["seq"])
            return _json({"status": "not parked: these posts already concern you", "messages": pending,
                          **session.head_note(swarm)})
        swarm.update_member(session.member, wake_mode="mentions" if mentions_only else "any", wait_since=since)
        return ("Parked. End your turn now. You will be restarted when a post "
                + ("@mentions you." if mentions_only else "arrives."))

    async def _coordinator_wait(swarm: Swarm, since: int, mentions_only: bool, timeout: int) -> str:
        deadline = time.monotonic() + timeout
        idle_since: float | None = None
        last_ensure = 0.0
        while True:
            state = swarm.read_state()
            msgs = swarm.messages(since)
            if any(session.concerns(state, m, mentions_only) for m in msgs):
                return _deliver(swarm, msgs, "posts for you")
            live = {n: m for n, m in state["members"].items() if m["role"] == "worker" and m["state"] in LIVE_STATES}
            board = None
            busy = []
            for name, member in live.items():
                if member["state"] in ("starting", "working") or member.get("interrupted"):
                    busy.append(name)
                else:
                    board = board if board is not None else swarm.messages(0)
                    if wake_trigger(name, member, board) is not None:
                        busy.append(name)
            if busy:
                idle_since = None
            else:
                idle_since = idle_since or time.monotonic()
                if time.monotonic() - idle_since >= IDLE_CONFIRM_SECONDS or not live:
                    note = ("[idle] no worker is working or about to be woken: nobody will post "
                            "until you hand out the next step (or finish).")
                    quiet = [f"{n} ended its last turn without posting; it said: {m['last_reply']}"
                             for n, m in live.items() if m.get("last_reply")]
                    if quiet:
                        note += "\n" + "\n".join(quiet)
                    return _deliver(swarm, msgs, note)
            if time.monotonic() >= deadline:
                return _json({"status": f"[timeout] nothing for you yet; still working: {', '.join(busy)}. "
                                        f"Call swarm_wait{{since: {since}}} again.",
                              **session.head_note(swarm)})
            if time.monotonic() - last_ensure > 10:
                ensure_daemon(swarm)
                last_ensure = time.monotonic()
            await anyio.sleep(WAIT_POLL)

    def _deliver(swarm: Swarm, msgs: list[dict[str, Any]], status: str) -> str:
        page = msgs[:READ_LIMIT]
        if page:
            session.mark_read(swarm, page[-1]["seq"])
        result: dict[str, Any] = {"status": status, "messages": page, **session.head_note(swarm)}
        if len(msgs) > len(page):
            result["more"] = f"{len(msgs) - len(page)} more; call read_board"
        return _json(result)

    # ---- swarm management --------------------------------------------------

    @mcp.tool()
    def swarm(action: Literal["add", "status", "kill", "model", "models", "limits", "title", "channel",
                              "list", "resume", "guide", "lessons"],
              name: str | None = None, brief: str | None = None, backend: str | None = None,
              model: str | None = None, cwd: str | None = None, tasks: list[str] | None = None,
              n: int | None = None, fork: str | None = None, workspace: str | None = None,
              channels: list[str] | None = None, op: str | None = None, channel: str | None = None,
              topic: str | None = None, title: str | None = None, swarm_id: str | None = None,
              limits: dict[str, float] | None = None, text: str | None = None) -> str:
        """Manage the swarm. Actions:
        - add{name, brief, title?, backend?, model?, cwd?, tasks?, n?, fork?, workspace?, channels?, limits?}:
          start a worker in its own agent session. The brief is posted on the board as
          "@name <brief>" and is everything the worker knows: what it owns, what it must not
          touch, what done looks like, and to post "@coordinator [done] ..." when finished.
          backend: a harness from `models` (default: the harness you run in).
          tasks: one slice per worker -> name-1..name-k (brief is the shared part); n: k copies.
          fork: "<member>" or "coordinator" to start from that conversation instead of cold.
          workspace: "inherit" (default, shared checkout) | "worktree" | "clone" for authors
          who edit while others do. channels: put the worker in these channels.
          The first add creates the swarm and needs `title`: a short name for the job,
          shown to the user (e.g. "parser rewrite"), unless title was already set.
          limits: when a turn counts as stuck, in minutes: {stall_minutes, grace_minutes,
          max_minutes} (see `limits`).
        - status: members, their state (starting/working/waiting/killed), turns, positions.
        - kill{name}: stop a worker (or a whole name-N group) for good.
        - model{name, model}: switch a worker's model from its next turn (e.g. after quota).
        - models: available worker CLIs and what each worker runs.
        - limits{name, limits?}: a turn is never stopped for being long, only for doing
          nothing. After stall_minutes (default 20) without output or CPU use you get a
          [stalled] post; grace_minutes (default 10) later the turn is stopped; max_minutes
          (default 360, 0 = none) caps any turn. Sets a worker's (or group's) limits, at
          once, also for a running turn; without limits, shows them.
        - title{title}: name or rename the swarm (before the first add too).
        - channel{op: create|subscribe|unsubscribe|list|archive, channel, topic?, name?}.
        - list / resume{swarm_id}: find and reattach a swarm after a restart.
        - guide: the full coordinator guide.
        - lessons{text?}: what you learned in earlier swarms (also shown by the first add).
          With text, replace them all with text: add, merge and drop lessons as you see fit.
        Workers can use status, models, and add/kill/model/channel-subscribe for their own helpers."""
        if action == "guide":
            text = lessons.read().strip()
            return prompts.COORDINATOR_GUIDE + (f"\n## Your lessons from earlier swarms\n\n{text}\n" if text else "")
        if action == "models":
            return _models()
        if action in ("list", "resume", "title", "lessons") and session.is_worker:
            raise ValueError(f"only the coordinator can use {action!r}")
        if action == "list":
            return _json({"swarms": Swarm.list_all()[:20]})
        if action == "lessons":
            if text is None:
                return _json({**_lessons(), "path": str(lessons.path())})
            saved = lessons.write(text)
            return _json({"status": "saved", "characters": len(saved), "path": str(lessons.path()),
                          "note": "earlier versions are kept in " + str(lessons.history())})
        if action == "resume":
            if not swarm_id:
                raise ValueError("resume needs swarm_id (see action 'list')")
            session.swarm = Swarm.find(swarm_id)
            ensure_daemon(session.swarm)
            return _status(session.swarm)
        if action == "add":
            return _add(name, brief, title, backend, model, cwd, tasks, n, fork, workspace, channels,
                        watchdog.clean(limits))
        if action == "title":
            if not title or not title.strip():
                raise ValueError("title needs title")
            if session.swarm is None:
                session.pending_title = title.strip()
                return _json({"status": "titled", "title": session.pending_title,
                              "note": "the swarm gets this title when you add the first worker"})
            with session.swarm.edit() as state:
                state["title"] = title.strip()
            return _json({"status": "titled", "title": title.strip()})
        current = session.require()
        if action == "status":
            return _status(current)
        if action == "kill":
            return _kill(current, name)
        if action == "model":
            return _set_model(current, name, model)
        if action == "limits":
            return _limits(current, name, limits)
        if action == "channel":
            return _channel(current, op, channel, topic, name)
        raise ValueError(f"unknown action {action!r}")

    def _targets(state: dict[str, Any], name: str | None) -> list[str]:
        """A member name or a ``name-N`` group, limited to what this member may manage."""
        if not name:
            raise ValueError("name is required")
        members = state["members"]
        found = [name] if name in members else [k for k in members if re.fullmatch(rf"{re.escape(name)}-\d+", k)]
        found = [k for k in found if members[k]["role"] == "worker"]
        if not found:
            raise ValueError(f"no worker named {name!r}")
        if session.is_worker:
            if not all(members[k].get("parent") == session.member or k == session.member for k in found):
                raise ValueError("workers can only manage themselves and the helpers they added")
        return found

    def _kill(swarm: Swarm, name: str | None) -> str:
        with swarm.edit() as state:
            names = _targets(state, name)
            if session.member in names:
                raise ValueError("you cannot kill yourself; post [done] and park instead")
            for k in names:
                state["members"][k]["state"] = "killed"
        ensure_daemon(swarm)
        kept = [state["members"][k]["cwd"] for k in names if state["members"][k].get("branch")]
        result: dict[str, Any] = {"status": "killed", "names": names}
        if kept:
            result["note"] = f"their workspaces are kept (merge their branches, then delete): {', '.join(kept)}"
        return _json(result)

    def _set_model(swarm: Swarm, name: str | None, model: str | None) -> str:
        if not model:
            raise ValueError("model is required (see action 'models')")
        if not name or name == session.member:
            if not session.is_worker:
                raise ValueError("the coordinator runs in your own harness: switch its model there")
            name = session.member
        with swarm.edit() as state:
            names = _targets(state, name)
            for k in names:
                be = BACKENDS.get(state["members"][k]["backend"])
                if be is not None:
                    be.check_model(model)
                state["members"][k]["model"] = model
        ensure_daemon(swarm)
        return _json({"status": "switched", "names": names, "model": model,
                      "note": "applies from each worker's next turn; its conversation is kept"})

    def _limits(swarm: Swarm, name: str | None, raw: dict[str, Any] | None) -> str:
        new = watchdog.clean(raw)
        with swarm.edit() as state:
            names = _targets(state, name)
            if new and session.member in names:
                raise ValueError("ask your boss to change your own limits")
            for k in names:
                if new:
                    state["members"][k].setdefault("limits", {}).update(new)
            rows = {k: watchdog.effective(state["members"][k]) for k in names}
        return _json({"status": "set" if new else "current", "limits": rows,
                      "note": "applies at once, also to a turn that is running"})

    def _models() -> str:
        rows = []
        for key, be in BACKENDS.items():
            row = {"backend": key, "name": be.label or key, "available": be.available(), "fork": be.can_fork,
                   "model_format": be.model_hint}
            known = be.models() if row["available"] else []
            if known:
                row["models"] = known
            rows.append(row)
        result: dict[str, Any] = {"default_backend": default_backend(), "backends": rows,
                                  "note": "write a model the way its backend's model_format says; leave model "
                                          "empty for the CLI's own default"}
        if session.swarm is not None:
            state = session.swarm.read_state()
            result["workers"] = {k: f"{m['backend']}:{m.get('model') or 'default'}"
                                 for k, m in state["members"].items() if m["role"] == "worker" and m["state"] != "killed"}
        return _json(result)

    def _channel(swarm: Swarm, op: str | None, channel: str | None, topic: str | None, name: str | None) -> str:
        ops = ("create", "subscribe", "unsubscribe", "list", "archive")
        if op not in ops:
            raise ValueError(f"op must be one of {', '.join(ops)}")
        if op == "list":
            state = swarm.read_state()
            rows = [{"channel": c, "topic": info.get("topic", ""), "creator": info.get("creator"),
                     "archived": info.get("archived", False),
                     "subscribers": sorted(k for k, m in state["members"].items()
                                           if c in m.get("channels", []) and m["state"] != "killed")}
                    for c, info in state.get("channels", {}).items()]
            return _json({"channels": [{"channel": MAIN, "topic": "everyone"}] + rows})
        chan = (channel or "").lstrip("#").lower()
        if not NAME_RE.match(chan) or chan == MAIN:
            raise ValueError("channel must be a lowercase name other than main")
        with swarm.edit() as state:
            table = state.setdefault("channels", {})
            if op in ("create", "archive") and session.is_worker:
                raise ValueError(f"only the coordinator can {op} channels")
            if op == "create":
                if chan in table:
                    raise ValueError(f"#{chan} exists")
                table[chan] = {"topic": topic or "", "creator": session.member, "archived": False}
                return _json({"status": "created", "channel": chan})
            if chan not in table:
                raise ValueError(f"no channel #{chan}")
            if op == "archive":
                table[chan]["archived"] = True
                return _json({"status": "archived", "channel": chan,
                              "note": f"no more posts; history stays readable with read_board{{channel:'{chan}'}}"})
            names = _targets(state, name or session.member)
            for k in names:
                subs = state["members"][k].setdefault("channels", [])
                if op == "subscribe" and chan not in subs:
                    if table[chan].get("archived"):
                        raise ValueError(f"#{chan} is archived")
                    subs.append(chan)
                elif op == "unsubscribe" and chan in subs:
                    subs.remove(chan)
        return _json({"status": op + "d", "channel": chan, "names": names,
                      "note": "sees new posts from now on; read_board{channel} for the history"})

    def _add(name: str | None, brief: str | None, title: str | None, backend: str | None, model: str | None,
             cwd: str | None,
             tasks: list[str] | None, n: int | None, fork: str | None, ws: str | None,
             channels: list[str] | None, worker_limits: dict[str, float] | None = None) -> str:
        if not name or not NAME_RE.match(name) or name in RESERVED:
            raise ValueError("name must be lowercase letters, digits, '-' or '_' (start with a letter, "
                             "max 32) and not all/coordinator/openswarm")
        if not brief or not brief.strip():
            raise ValueError("brief is required: it is everything the worker knows")
        if tasks and n:
            raise ValueError("pass tasks or n, not both")
        count = len(tasks) if tasks else (n or 0)
        if count > MAX_BATCH:
            raise ValueError(f"at most {MAX_BATCH} workers per add")
        names = [f"{name}-{i}" for i in range(1, count + 1)] if count else [name]
        ws_mode = workspace.MODES.get((ws or "inherit").lower())
        if ws_mode is None:
            raise ValueError("workspace must be inherit, worktree (alias share) or clone (alias branch)")

        title = (title or "").strip()
        if title and session.is_worker:
            raise ValueError("only the coordinator can name the swarm")
        created = False
        if session.swarm is None:
            if session.is_worker:
                raise ValueError("this worker is not in a swarm")
            title = title or session.pending_title
            if not title:
                raise ValueError("name the swarm: pass title (a short name for the job, e.g. \"parser rewrite\") "
                                 "with the first add")
            session.swarm = Swarm.create(title=title, cwd=os.getcwd(), coordinator_backend=default_backend())
            session.pending_title = ""
            created = True
        elif title:
            with session.swarm.edit() as st:
                st["title"] = title
        swarm = session.swarm
        state = swarm.read_state()
        me = session.me(state)
        taken = [k for k in names if k in state["members"]]
        if taken:
            raise ValueError(f"{', '.join(taken)} already taken (names of killed workers stay taken)")

        fork_session = None
        if fork:
            fork_session, fork_backend = _fork_source(state, fork)
            if backend and backend.lower() != fork_backend:
                raise ValueError(f"a fork runs on its source's backend ({fork_backend})")
            backend = fork_backend
        if not backend and session.is_worker:
            backend = me.get("backend")
        backend = (backend or default_backend()).lower()
        if backend not in BACKENDS:
            raise ValueError(f"backend must be one of {', '.join(BACKENDS)}")
        be = BACKENDS[backend]
        if not be.available():
            raise ValueError(be.missing())
        if fork and not be.can_fork:
            raise ValueError(f"{be.label or backend} workers cannot be forked")
        if model:
            be.check_model(model)

        if channels is None and session.is_worker:
            channels = list(me.get("channels", []))
        chans = [c.lstrip("#").lower() for c in (channels or [])]
        for c in chans:
            info = state.get("channels", {}).get(c)
            if c == MAIN or info is None or info.get("archived"):
                raise ValueError(f"#{c} is not an open channel (create it first)")

        base_dir = cwd or (me.get("cwd") if session.is_worker else None) or state.get("cwd") or os.getcwd()
        base_dir = os.path.abspath(os.path.expanduser(base_dir))
        if not os.path.isdir(base_dir):
            raise ValueError(f"cwd {base_dir!r} is not a directory")

        added = []
        for i, worker in enumerate(names):
            text = brief.strip() + (f"\n\nYour slice: {tasks[i]}" if tasks else "")
            work_dir, branch = base_dir, ""
            if ws_mode != "inherit":
                work_dir, branch = workspace.create(ws_mode, base_dir, swarm.dir, swarm.id, worker)
            with swarm.edit() as st:
                seq = swarm.append(st, session.member, f"@{worker} {text}", chans[0] if chans else MAIN)
                st["members"][worker] = {
                    "role": "worker", "backend": backend, "model": model or "", "cwd": work_dir,
                    "state": "starting", "brief": text, "brief_seq": seq, "turns": 0,
                    "last_read_seq": seq, "last_woken_seq": seq, "last_post_seq": 0,
                    "wake_mode": "mentions", "wait_since": 0, "added": time.strftime("%H:%M:%S"),
                    "channels": chans, "workspace": ws_mode, "branch": branch,
                    "parent": session.member if session.is_worker else "",
                    "fork_session": fork_session or "",
                    **({"limits": dict(worker_limits)} if worker_limits else {}),
                }
            added.append({"name": worker, "brief_seq": seq, "cwd": work_dir, **({"branch": branch} if branch else {})})
        ensure_daemon(swarm)
        boss = session.member
        return _json({
            **(_lessons() if created else {}),
            "status": "added", "workers": added, "backend": backend, "model": model or "(CLI default)",
            "swarm_id": swarm.id, "worker_access": worker_access(),
            "watch": _cli("watch", swarm), "board": _cli("board", swarm),
            "note": f"Workers are starting with their briefs. Brief them to post @{boss} [done] when finished. "
                    + ("Add the other workers, give the user the watch/board commands, then call swarm_wait."
                       if not session.is_worker else "Park with swarm_wait; they will @mention you."),
        })

    def _fork_source(state: dict[str, Any], source: str) -> tuple[str, str]:
        if source == "coordinator":
            session_id = os.environ.get("OPENSWARM_COORDINATOR_SESSION")
            backend = os.environ.get("OPENSWARM_COORDINATOR_BACKEND")
            if not session_id:  # ask the harness this server runs inside
                for be in BACKENDS.values():
                    if be.coordinator_session():
                        session_id, backend = be.coordinator_session(), backend or be.name
                        break
            if not session_id:
                raise ValueError("cannot see the coordinator's session id here; set OPENSWARM_COORDINATOR_SESSION "
                                 "in this server's env, or fork from a worker")
            return session_id, backend or default_backend()
        member = state["members"].get(source)
        if not member or member["role"] != "worker":
            raise ValueError(f"no member named {source!r} to fork from")
        if not member.get("session_ready") or not member.get("session"):
            raise ValueError(f"{source} has no conversation yet (its first turn has not finished)")
        return member["session"], member["backend"]

    def _status(swarm: Swarm) -> str:
        state = swarm.read_state()
        members = []
        for name, m in state["members"].items():
            row = {"name": name, "role": m["role"], "state": m["state"],
                   "last_read_seq": m.get("last_read_seq", 0), "last_post_seq": m.get("last_post_seq", 0)}
            if m.get("last_post_time"):
                row["last_post_time"] = m["last_post_time"]
            if m["role"] == "worker":
                row.update(backend=m["backend"], model=m.get("model") or "(default)", turns=m.get("turns", 0),
                           wake_mode=m.get("wake_mode", "mentions"), wait_since=m.get("wait_since", 0))
                for key in ("parent", "channels", "branch"):
                    if m.get(key):
                        row[key] = m[key]
                if m.get("branch"):
                    row["workspace"] = m["cwd"]
                if m.get("error"):
                    row["last_error"] = m["error"]
                row["limits"] = watchdog.effective(m)
                if m.get("stalled_since"):
                    row["stalled_since"] = m["stalled_since"]
                if m["state"] == "working" and m.get("turn_started"):
                    row["turn_started"] = m["turn_started"]
            members.append(row)
        return _json({"swarm_id": swarm.id, "title": state["title"], "head": state["head"],
                      "worker_access": worker_access(), "watch": _cli("watch", swarm), "board": _cli("board", swarm),
                      "channels": sorted(state.get("channels", {})), "members": members})

    return mcp


def main() -> None:
    compat.run_stdio(build_server())
