"""The roster: adding, stopping, ending and reviving workers, and a coordinator taking a swarm over.

Shared by the agents' tools (``server``) and the user's board (``user``). This module
checks a worker's own settings and writes the roster; who may manage whom is the
caller's business.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any

from . import workspace
from .daemon import ensure_daemon
from .harnesses import BACKENDS
from .store import MAIN, NAME_RE, RESERVED, USER, Swarm, coordinator_member

MAX_BATCH = 16


@dataclass
class Setup:
    """What the workers of one ``add`` run on, already checked."""
    backend: str
    model: str = ""
    effort: str = ""
    cwd: str = ""
    channels: list[str] = field(default_factory=list)
    workspace: str = "inherit"
    limits: dict[str, float] | None = None
    fork_session: str = ""


def names_for(name: str | None, count: int = 0) -> list[str]:
    """``name``, or ``name-1``..``name-count`` for a group."""
    if not name or not NAME_RE.match(name) or name in RESERVED:
        raise ValueError("name must be lowercase letters, digits, '-' or '_' (start with a letter, "
                         "max 32) and not all/coordinator/openswarm/user")
    if count > MAX_BATCH:
        raise ValueError(f"at most {MAX_BATCH} workers per add")
    return [f"{name}-{i}" for i in range(1, count + 1)] if count else [name]


def setup(state: dict[str, Any], backend: str, model: str | None = None, effort: str | None = None,
          cwd: str | None = None, channels: list[str] | None = None, ws: str | None = None,
          limits: dict[str, float] | None = None, fork_session: str = "") -> Setup:
    """Check what new workers would run on. Raises ``ValueError`` with what to fix."""
    backend = (backend or "").strip().lower()
    if backend not in BACKENDS:
        raise ValueError(f"backend must be one of {', '.join(BACKENDS)}")
    be = BACKENDS[backend]
    if not be.available():
        raise ValueError(be.missing())
    if fork_session and not be.can_fork:
        raise ValueError(f"{be.label or backend} workers cannot be forked")
    model, effort = (model or "").strip(), (effort or "").strip().lower()
    if model:
        be.check_model(model)
    if effort:
        be.check_effort(model, effort)
    ws_mode = workspace.MODES.get((ws or "inherit").lower())
    if ws_mode is None:
        raise ValueError("workspace must be inherit, worktree (alias share) or clone (alias branch)")
    chans = [c.lstrip("#").lower() for c in (channels or [])]
    for c in chans:
        info = state.get("channels", {}).get(c)
        if c == MAIN or info is None or info.get("archived"):
            raise ValueError(f"#{c} is not an open channel (create it first)")
    base_dir = os.path.abspath(os.path.expanduser(cwd or state.get("cwd") or os.getcwd()))
    if not os.path.isdir(base_dir):
        raise ValueError(f"cwd {base_dir!r} is not a directory")
    return Setup(backend, model, effort, base_dir, chans, ws_mode, limits, fork_session)


def add(swarm: Swarm, names: list[str], briefs: list[str], how: Setup, author: str,
        parent: str = "") -> list[dict[str, Any]]:
    """Add the workers ``names``, each with its brief. A worker with a brief starts on it at
    once: ``author`` posts it as ``@name <brief>``. One without parks until it is
    @mentioned. ``parent`` is whom it reports to: "" for the coordinator, the worker that
    added a helper, or ``user``."""
    state = swarm.read_state()
    taken = [k for k in names if k in state["members"]]
    if taken:
        raise ValueError(f"{', '.join(taken)} already taken (names of killed workers stay taken)")
    be = BACKENDS.get(how.backend)
    label = (be.label if be else "") or how.backend
    # The coordinator should know about workers the user adds, without spending a turn on it.
    informs = "fyi @coordinator" if author == USER and "coordinator" in state["members"] else ""
    home = how.channels[0] if how.channels else MAIN
    added = []
    for worker, brief in zip(names, briefs):
        brief = brief.strip()
        work_dir, branch = how.cwd, ""
        if how.workspace != "inherit":
            work_dir, branch = workspace.create(how.workspace, how.cwd, swarm.dir, swarm.id, worker)
        with swarm.edit() as st:
            if worker in st["members"]:
                raise ValueError(f"{worker} already taken")
            if brief:
                seq = swarm.append(st, author, f"@{worker} {brief}" + (f"\n\n{informs}" if informs else ""), home)
            else:
                runs = ", ".join(x for x in (label, how.model, how.effort and f"effort {how.effort}") if x)
                seq = swarm.append(st, "openswarm", f"{worker} joined ({runs}). " + (informs or ""), home)
            st["members"][worker] = {
                "role": "worker", "backend": how.backend, "model": how.model, "effort": how.effort, "cwd": work_dir,
                "state": "starting" if brief else "waiting", "brief": brief, "brief_seq": seq, "turns": 0,
                "last_read_seq": seq, "last_woken_seq": seq, "last_post_seq": 0,
                "wake_mode": "mentions", "wait_since": 0 if brief else seq, "added": time.strftime("%H:%M:%S"),
                "channels": list(how.channels), "workspace": how.workspace, "branch": branch,
                "parent": parent, "fork_session": how.fork_session,
                **({"limits": dict(how.limits)} if how.limits else {}),
            }
        added.append({"name": worker, "brief_seq": seq, "cwd": work_dir, **({"branch": branch} if branch else {})})
    ensure_daemon(swarm)
    return added


def stop(swarm: Swarm, names: list[str]) -> list[str]:
    """Ask the daemon to stop the running turns of ``names``; their conversations are kept.
    Returns the names that had a turn to stop."""
    with swarm.edit() as state:
        busy = [k for k in names if state["members"][k]["state"] == "working"]
        for k in busy:
            state["members"][k]["stop"] = True
    ensure_daemon(swarm)
    return busy


def workers(state: dict[str, Any], ended: bool = False) -> list[str]:
    """The live workers, or with ``ended`` the ones that were ended."""
    return [k for k, m in state["members"].items()
            if m.get("role") == "worker" and (m.get("state") == "killed") == ended]


def kill(swarm: Swarm, names: list[str], wake: bool = True) -> list[str]:
    """End ``names``: the daemon ends their turns (``wake``: start it if it is not running)
    and nothing wakes them again until they are revived. Their conversations and workspaces
    are kept. Returns the workspaces."""
    with swarm.edit() as state:
        for k in names:
            state["members"][k]["state"] = "killed"
        kept = [state["members"][k]["cwd"] for k in names if state["members"][k].get("branch")]
    if wake:
        ensure_daemon(swarm)
    return kept


def revive(swarm: Swarm, names: list[str]) -> list[str]:
    """Bring ended workers back, parked: the next post that calls on one continues its
    conversation. Posts made while it was ended do not wake it. Returns the names that had
    no conversation yet, so they start again from their brief."""
    with swarm.edit() as state:
        for k in names:
            state["members"][k].update(state="waiting", pid=None, stop=False, interrupted=False,
                                       wait_since=state["head"], last_woken_seq=state["head"])
        return [k for k in names if not state["members"][k].get("session_ready")]


def take_over(swarm: Swarm, backend: str) -> bool:
    """Make a coordinator the leader of a swarm the user started on the board. The workers
    that reported to the user report to it from then on. False if it already has one."""
    with swarm.edit() as state:
        if "coordinator" in state["members"]:
            return False
        state["members"]["coordinator"] = coordinator_member(backend)
        for member in state["members"].values():
            if member.get("parent") == USER:
                member["parent"] = ""
        be = BACKENDS.get(backend)
        swarm.append(state, "openswarm", f"A coordinator ({(be.label if be else '') or backend or 'agent'}) now leads this swarm. Workers: report "
                     "[done], [blocked] and questions to the coordinator from now on, and keep answering the "
                     "user's own posts to them. fyi @all")
    return True
