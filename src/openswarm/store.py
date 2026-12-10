"""On-disk state of a swarm: an append-only board and a roster.

One directory per swarm under ``$OPENSWARM_HOME/swarms/<id>/``:

- ``board.jsonl``  one ``{"seq", "agent", "text", "time"}`` object per line
- ``state.json``   title, board head and the roster (``members``)
- ``lock``         taken around every read-modify-write of the two files
- ``logs/``        raw output of every worker turn

Every process (coordinator server, worker servers, the daemon, ``watch``)
talks to the swarm only through this module.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any, Iterable, Iterator

if os.name == "nt":
    import msvcrt
else:
    import fcntl

RESERVED = {"all", "coordinator", "openswarm"}
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_MENTION_RE = re.compile(r"(?<![\w@#/.-])@([A-Za-z][A-Za-z0-9_-]*)(?![A-Za-z0-9_-])")
_CHANNEL_MENTION_RE = re.compile(r"(?<![\w@#/.-])@#([A-Za-z][A-Za-z0-9_-]*)(?![A-Za-z0-9_-])")
# ``fyi @a @b``: the mentions right after "fyi" only keep those members informed.
_FYI_RE = re.compile(r"(?<![A-Za-z0-9_])fyi\s*[:：]?\s*((?:@#?[A-Za-z][A-Za-z0-9_-]*[\s,，、/;；]*)+)", re.I)
MAIN = "main"

LIVE_STATES = ("starting", "working", "waiting")


def home() -> Path:
    return Path(os.environ.get("OPENSWARM_HOME") or Path.home() / ".openswarm")


def swarms_root() -> Path:
    return home() / "swarms"


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _part(text: str, fyi: bool) -> str:
    """The part of ``text`` that calls members to act, or with ``fyi`` the mentions that
    follow "fyi" and only inform."""
    runs: list[str] = []
    rest = _FYI_RE.sub(lambda m: runs.append(m.group(1)) or " ", text)
    return " ".join(runs) if fyi else rest


def mentions(text: str, fyi: bool = False) -> set[str]:
    """Lower-cased names @mentioned in ``text`` (``all`` included) to act, or with ``fyi``
    those mentioned after "fyi" only to be informed."""
    return {m.lower() for m in _MENTION_RE.findall(_part(text, fyi))}


def channel_mentions(text: str, fyi: bool = False) -> set[str]:
    """Channels called with ``@#name`` (with ``fyi``: after "fyi")."""
    return {m.lower() for m in _CHANNEL_MENTION_RE.findall(_part(text, fyi))}


def group_of(name: str) -> str:
    """``tester`` for ``tester-2``; the name itself otherwise."""
    return re.sub(r"-\d+$", "", name)


def addressed_to(name: str, text: str, channels: Iterable[str] = (), everything: bool = False,
                 fyi: bool = False) -> bool:
    """Whether a post calls on ``name``: ``@name``, ``@all``, the group prefix of
    a numbered member (``@tester`` reaches ``tester-2``), or ``@#channel`` for a
    channel the member is in. ``everything`` members (the coordinator) answer
    to every ``@#channel``. Mentions after "fyi" do not call anyone to act; with
    ``fyi`` they are the ones checked."""
    found = mentions(text, fyi)
    if "all" in found or name in found:
        return True
    group = group_of(name)
    if group != name and group in found:
        return True
    called = channel_mentions(text, fyi) - {MAIN}
    return bool(called) and (everything or bool(called & set(channels)))


def channel_of(msg: dict[str, Any]) -> str:
    return msg.get("channel") or MAIN


def visible(msg: dict[str, Any], channels: Iterable[str], everything: bool = False) -> bool:
    """Whether a member in ``channels`` sees ``msg`` in its own view of the board."""
    return everything or channel_of(msg) == MAIN or channel_of(msg) in set(channels)


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as fh:
        if os.name == "nt":
            fh.seek(0)
            while True:
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
            try:
                yield
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def try_lock(path: Path):
    """Take an exclusive lock on ``path`` without waiting. Returns the open file
    (close it to release) or ``None`` if another process holds the lock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+b")
    try:
        if os.name == "nt":
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def _write_json(path: Path, data: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    for attempt in range(50):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # Windows: a reader has the file open
            if attempt == 49:
                raise
            time.sleep(0.02)


class Swarm:
    def __init__(self, path: Path | str):
        self.dir = Path(path)
        self.board_path = self.dir / "board.jsonl"
        self.state_path = self.dir / "state.json"
        self.lock_path = self.dir / "lock"
        self.logs = self.dir / "logs"

    # ---- lifecycle -------------------------------------------------------

    @classmethod
    def create(cls, title: str, cwd: str, coordinator_backend: str = "") -> "Swarm":
        swarm_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
        swarm = cls(swarms_root() / swarm_id)
        swarm.dir.mkdir(parents=True)
        swarm.logs.mkdir()
        swarm.board_path.touch()
        _write_json(swarm.state_path, {
            "id": swarm_id,
            "title": title,
            "cwd": cwd,
            "created": now(),
            "head": 0,
            "members": {
                "coordinator": {
                    "role": "coordinator",
                    "backend": coordinator_backend,
                    "state": "waiting",
                    "last_read_seq": 0,
                    "last_post_seq": 0,
                },
            },
        })
        return swarm

    @classmethod
    def find(cls, swarm_id: str) -> "Swarm":
        """Resolve a full id, a unique id prefix, or a path."""
        candidate = Path(swarm_id).expanduser()
        if (candidate / "state.json").exists():
            return cls(candidate)
        root = swarms_root()
        exact = root / swarm_id
        if (exact / "state.json").exists():
            return cls(exact)
        matches = [p for p in root.glob(f"{swarm_id}*") if (p / "state.json").exists()] if root.exists() else []
        if len(matches) == 1:
            return cls(matches[0])
        if not matches:
            raise LookupError(f"no swarm matches {swarm_id!r}")
        raise LookupError(f"{swarm_id!r} matches several swarms: " + ", ".join(p.name for p in matches))

    @staticmethod
    def list_all() -> list[dict[str, Any]]:
        root = swarms_root()
        out = []
        if not root.exists():
            return out
        for path in sorted(root.iterdir(), reverse=True):
            try:
                state = json.loads((path / "state.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            workers = {n: m for n, m in state["members"].items() if m["role"] == "worker"}
            live = [n for n, m in workers.items() if m["state"] in LIVE_STATES]
            busy = [n for n, m in workers.items() if m["state"] in ("starting", "working")]
            out.append({"id": state["id"], "title": state["title"], "cwd": state.get("cwd"),
                        "created": state["created"], "head": state["head"], "live_workers": live,
                        "working": busy, "workers": len(workers)})
        return out

    @property
    def id(self) -> str:
        return self.dir.name

    # ---- state -----------------------------------------------------------

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        with _locked(self.lock_path):
            yield

    def read_state(self) -> dict[str, Any]:
        for _ in range(20):
            try:
                return json.loads(self.state_path.read_text(encoding="utf-8"))
            except (ValueError, PermissionError):
                time.sleep(0.05)  # a writer is mid-replace (Windows, or no atomic rename)
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    @contextlib.contextmanager
    def edit(self) -> Iterator[dict[str, Any]]:
        """Read-modify-write the state under the swarm lock."""
        with self.locked():
            state = self.read_state()
            yield state
            _write_json(self.state_path, state)

    def update_member(self, name: str, **fields: Any) -> None:
        with self.edit() as state:
            state["members"][name].update(fields)

    # ---- board -----------------------------------------------------------

    def post(self, agent: str, text: str, channel: str = MAIN) -> int:
        with self.edit() as state:
            return self.append(state, agent, text, channel)

    def append(self, state: dict[str, Any], agent: str, text: str, channel: str = MAIN) -> int:
        """Append a post; the caller holds ``edit()`` and passes its state."""
        seq = state["head"] + 1
        record = {"seq": seq, "agent": agent, "text": text, "time": now()}
        if channel != MAIN:
            record["channel"] = channel
        with open(self.board_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        state["head"] = seq
        member = state["members"].get(agent)
        if member is not None:
            member["last_post_seq"] = seq
            member["last_post_time"] = now()
        return seq

    def messages(self, since: int = 0) -> list[dict[str, Any]]:
        """Posts after ``since``. Reads only complete lines and skips any that
        do not parse, so a post being written (or a damaged line) is never fatal."""
        try:
            raw = self.board_path.read_bytes()
        except FileNotFoundError:
            return []
        out = []
        for line in raw[: raw.rfind(b"\n") + 1].splitlines():
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("seq", 0) > since:
                out.append(msg)
        return out

def wake_trigger(name: str, member: dict[str, Any], messages: list[dict[str, Any]]) -> int | None:
    """The first post that should wake a parked worker, or ``None``.

    A worker wakes for a post by someone else that it has not read, that came
    after the point it parked on, that has not already woken it, and that
    concerns it: an @mention (``wake_mode == "mentions"``), or any post in its
    view of the board (``wake_mode == "any"``).
    """
    floor = max(member.get("wait_since", 0), member.get("last_read_seq", 0), member.get("last_woken_seq", 0))
    any_post = member.get("wake_mode") == "any"
    channels = member.get("channels", [])
    for msg in messages:
        if msg["seq"] <= floor or msg["agent"] == name:
            continue
        if addressed_to(name, msg["text"], channels) or (any_post and visible(msg, channels)):
            return msg["seq"]
    return None
