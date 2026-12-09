"""The per-swarm daemon: runs worker turns and wakes parked workers.

A worker is "parked" whenever no turn of it is running. The daemon watches the
board and starts a turn when a post concerns a parked worker, so a parked
worker costs nothing. One daemon runs per swarm (it holds ``daemon.lock``);
any OpenSwarm process starts it again (``ensure_daemon``) if it has exited.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import progress, prompts, watchdog
from .harnesses import BACKENDS, PROMPT_ARG, Backend, TurnResult
from .store import LIVE_STATES, MAIN, Swarm, try_lock, wake_trigger

POLL_SECONDS = 0.5
IDLE_EXIT_SECONDS = 15 * 60
KILL_GRACE_SECONDS = 10
LAST_REPLY_CHARS = 600  # how much of a silent turn's last reply its boss is shown


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name) or default))
    except ValueError:
        return default
SWARM_ENV = ("OPENSWARM_DIR", "OPENSWARM_MEMBER", "OPENSWARM_SWARM")


@dataclass
class Turn:
    proc: subprocess.Popen
    out_path: Path
    err_path: Path
    started: float
    runtime: str = ""  # program and model, for error reports
    stopped_at: float | None = None  # set when the daemon stopped the turn
    stop_reason: str = ""
    watch: watchdog.Watch | None = None
    head: int = 0  # the board's head when the turn started


def _alive(pid: int | None) -> bool:
    if not pid:
        return False
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _terminate(pid: int, force: bool = False) -> None:
    """Stop a worker turn and everything it started (it leads its own process group)."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
        else:
            os.killpg(pid, signal.SIGKILL if force else signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in SWARM_ENV}


def server_spec(swarm: Swarm, name: str) -> dict[str, Any]:
    """How a worker's harness starts the OpenSwarm MCP server, bound to that worker."""
    env = {"OPENSWARM_DIR": str(swarm.dir), "OPENSWARM_MEMBER": name}
    if os.environ.get("OPENSWARM_HOME"):
        env["OPENSWARM_HOME"] = os.environ["OPENSWARM_HOME"]
    return {"command": sys.executable, "args": ["-m", "openswarm", "serve"], "env": env}


def daemon_running(swarm: Swarm) -> bool:
    probe = try_lock(swarm.dir / "daemon.lock")
    if probe is None:
        return True
    probe.close()
    return False


def ensure_daemon(swarm: Swarm) -> None:
    if daemon_running(swarm):
        return
    log = open(swarm.logs / "daemon.log", "ab")
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen([sys.executable, "-m", "openswarm", "daemon", str(swarm.dir)], env=_clean_env(),
                     stdin=subprocess.DEVNULL, stdout=log, stderr=log, **kwargs)
    log.close()


def _neutralize(text: str) -> str:
    """Error text quoted on the board must not @mention anyone."""
    return text.replace("@", "@​")


class Daemon:
    def __init__(self, swarm: Swarm, backends: dict[str, Backend] | None = None):
        self.swarm = swarm
        self.backends = backends or BACKENDS
        self.turns: dict[str, Turn] = {}
        # At most this many worker turns run at once; other woken workers wait for a free slot.
        self.max_parallel = _env_int("OPENSWARM_MAX_PARALLEL", 8)
        self.last_activity = time.time()
        self.last_head = -1
        self.stopping = False

    # ---- main loop ---------------------------------------------------------

    def run(self) -> None:
        lock = try_lock(self.swarm.dir / "daemon.lock")
        if lock is None:
            return  # another daemon owns this swarm
        (self.swarm.dir / "daemon.pid").write_text(str(os.getpid()))
        signal.signal(signal.SIGTERM, self._on_signal)
        signal.signal(signal.SIGINT, self._on_signal)
        try:
            self.recover()
            while not self.stopping:
                try:
                    self.step()
                except Exception:  # one bad pass must not take the running turns down with it
                    traceback.print_exc()
                    sys.stderr.flush()
                if self.should_exit():
                    break
                time.sleep(POLL_SECONDS)
        finally:
            for name, turn in list(self.turns.items()):
                _terminate(turn.proc.pid)
                with self.swarm.edit() as state:
                    member = state["members"][name]
                    member["pid"] = None
                    if member["state"] != "killed":
                        member.update(state="waiting", interrupted=True)
            try:
                (self.swarm.dir / "daemon.pid").unlink()
            except OSError:
                pass
            lock.close()
        if not self.stopping and self.pending():
            ensure_daemon(self.swarm)  # a post arrived while we were exiting

    def _on_signal(self, *_: Any) -> None:
        self.stopping = True

    def recover(self) -> None:
        """Turns that a previous daemon left behind are stopped and marked interrupted."""
        with self.swarm.edit() as state:
            for member in state["members"].values():
                if member["role"] == "worker" and member["state"] == "working":
                    if _alive(member.get("pid")):
                        _terminate(member["pid"])
                    member.update(state="waiting", pid=None, interrupted=True)

    def pending(self) -> bool:
        state = self.swarm.read_state()
        board = None
        for name, member in state["members"].items():
            if member["role"] != "worker" or member["state"] not in LIVE_STATES:
                continue
            if member["state"] == "starting" or member.get("interrupted"):
                return True
            board = board if board is not None else self.swarm.messages(0)
            if wake_trigger(name, member, board) is not None:
                return True
        return False

    def should_exit(self) -> bool:
        if self.turns:
            return False
        state = self.swarm.read_state()
        workers = [m for m in state["members"].values() if m["role"] == "worker"]
        if workers and all(m["state"] == "killed" for m in workers):
            return True
        return time.time() - self.last_activity > IDLE_EXIT_SECONDS

    # ---- one pass ------------------------------------------------------------

    def step(self) -> None:
        now = time.time()
        for name, turn in list(self.turns.items()):
            if turn.proc.poll() is not None:
                self.finish(name, turn)
            elif turn.stopped_at is not None and now - turn.stopped_at > KILL_GRACE_SECONDS:
                _terminate(turn.proc.pid, force=True)
        if self.turns:
            self.watch_turns(now)
        state = self.swarm.read_state()
        if state["head"] != self.last_head:
            self.last_head = state["head"]
            self.last_activity = time.time()
        messages = None
        for name, member in state["members"].items():
            if member["role"] != "worker":
                continue
            if member["state"] == "killed":
                if name in self.turns:
                    _terminate(self.turns.pop(name).proc.pid)
                    self.swarm.update_member(name, pid=None)
                continue
            if name in self.turns or len(self.turns) >= self.max_parallel:
                continue
            if member["state"] != "starting" and not member.get("interrupted"):
                if messages is None:
                    messages = self.swarm.messages(0)
                if wake_trigger(name, member, messages) is None:
                    continue
            self.start(name, member, state)

    # ---- stuck turns (the watchdog decides) -----------------------------------

    def watch_turns(self, now: float) -> None:
        state = self.swarm.read_state()
        cpu: dict[int, float] | None = None
        for name, turn in list(self.turns.items()):
            if turn.stopped_at is not None or turn.watch is None:
                continue
            w = turn.watch
            member = state["members"].get(name) or {}
            backend = self.backends.get(member.get("backend", ""))
            if w.saw_output(turn.out_path, backend.is_heartbeat if backend else lambda e: False):
                w.last_active = now
            if w.wants_cpu(now):
                cpu = watchdog.group_cpu() if cpu is None else cpu
                if w.saw_cpu(cpu.get(turn.proc.pid), now):
                    w.last_active = now
            verdict = w.check(watchdog.effective(member), now)
            if verdict is None:
                continue
            kind, detail = verdict
            if kind == "warn":
                self.warn(name, member, detail)
            elif kind == "recovered":
                self.swarm.update_member(name, stalled_since=None)
            else:
                turn.stopped_at, turn.stop_reason = now, detail
                _terminate(turn.proc.pid)

    def warn(self, name: str, member: dict[str, Any], quiet_for: str) -> None:
        last = (progress.current_activity(self.swarm.logs, name, member) or {}).get("last") or {}
        what = last.get("label") or last.get("text") or last.get("tool") or ""
        step = f"{last.get('kind', 'step')} {what}".strip() if last else "none recorded"
        grace = watchdog.span(watchdog.effective(member)["grace_minutes"] * 60)
        boss = member.get("parent") or "coordinator"
        text = (f"@{boss} [stalled] {name} has shown no output and no CPU use for {quiet_for}. Last step: "
                f"{_neutralize(step)}. It will be stopped in {grace} unless it becomes active again. If it is "
                f'working (a long job that prints nothing), give it room: swarm{{action:"limits", name:"{name}", '
                f'limits:{{"stall_minutes": 60}}}}; if it is stuck, let it be stopped.')
        with self.swarm.edit() as st:
            m = st["members"].get(name)
            if m is not None:
                m["stalled_since"] = time.strftime("%H:%M:%S")
                self.swarm.append(st, "openswarm", text, (m.get("channels") or [MAIN])[0])

    def first_prompt(self, name: str, member: dict[str, Any], state: dict[str, Any]) -> str:
        extras = ""
        if member.get("branch"):
            extras += prompts.WORKSPACE_NOTE.format(path=member["cwd"], branch=member["branch"])
        channels = member.get("channels") or []
        if channels:
            extras += prompts.CHANNEL_NOTE.format(channels=", ".join("#" + c for c in channels), home=channels[0])
        return prompts.WORKER_RULES.format(name=name, title=state["title"], boss=member.get("parent") or "coordinator",
                                           seq=member["brief_seq"], brief=member["brief"], extras=extras)

    def start(self, name: str, member: dict[str, Any], state: dict[str, Any]) -> None:
        if not member.get("session_ready"):
            # No conversation yet (first turn, or every earlier turn failed): send the brief.
            prompt = self.first_prompt(name, member, state)
        elif member.get("interrupted"):
            prompt = prompts.RESUME_PROMPT
        else:
            prompt = prompts.WAKE_PROMPT.format(head=state["head"], read=member.get("last_read_seq", 0))
        backend = self.backends.get(member["backend"])
        turn_no = member.get("turns", 0) + 1
        base = str(self.swarm.logs / f"{name}.{turn_no:03d}")
        prompt_path = Path(base + ".prompt")
        prompt_path.write_text(prompt, encoding="utf-8")
        try:
            if backend is None:
                raise RuntimeError(f"unknown backend {member['backend']!r}")
            shared = [d for d in (state.get("cwd"), str(self.swarm.dir / "workspaces"))
                      if d and os.path.isdir(d) and os.path.abspath(d) != os.path.abspath(member["cwd"])]
            launch = backend.launch(dict(member, name=name, shared_dirs=shared),
                                    server_spec(self.swarm, name), self.swarm.dir)
            argv = list(launch.argv)
            if not launch.prompt_on_stdin:
                argv = [a.replace(PROMPT_ARG, prompt) for a in argv]
            argv[0] = shutil.which(argv[0]) or argv[0]  # Windows: npm shims are .cmd files
            runtime = backend.describe(argv[0], member)
            env = dict(launch.env)
            env.update(server_spec(self.swarm, name)["env"])  # any openswarm server the CLI loads speaks for this worker
            kwargs: dict[str, Any] = {}
            if os.name == "nt":
                kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                kwargs["start_new_session"] = True
            out_path, err_path = Path(base + ".out"), Path(base + ".err")
            stdin_path = prompt_path if launch.prompt_on_stdin else os.devnull
            with open(stdin_path, "rb") as stdin, open(out_path, "wb") as out, open(err_path, "wb") as err:
                proc = subprocess.Popen(argv, stdin=stdin, stdout=out, stderr=err,
                                        cwd=member["cwd"], env=env, **kwargs)
        except (OSError, RuntimeError, ValueError) as exc:
            with self.swarm.edit() as st:
                m = st["members"][name]
                m.update(turns=turn_no, error=str(exc), interrupted=False)
                if m["state"] != "killed":
                    m["state"] = "waiting"
                seq = self.swarm.append(st, "openswarm", f"@{m.get('parent') or 'coordinator'} [error] {name} "
                                                         f"could not start: {_neutralize(str(exc))}")
                m["last_woken_seq"] = seq
            return
        with self.swarm.edit() as st:
            m = st["members"][name]
            if m["state"] == "killed":
                _terminate(proc.pid)
                return
            m.update(state="working", pid=proc.pid, interrupted=False, last_woken_seq=st["head"],
                     turn_started=time.strftime("%H:%M:%S"), **launch.member_updates)
            head = st["head"]
        started = time.time()
        self.turns[name] = Turn(proc, out_path, err_path, started, runtime, watch=watchdog.Watch(started), head=head)
        self.last_activity = time.time()

    def finish(self, name: str, turn: Turn) -> None:
        del self.turns[name]
        self.last_activity = time.time()
        stdout = turn.out_path.read_text(encoding="utf-8", errors="replace")
        stderr = turn.err_path.read_text(encoding="utf-8", errors="replace")
        with self.swarm.edit() as state:
            member = state["members"][name]
            result = self.backends[member["backend"]].parse(stdout, stderr, turn.proc.returncode)
            if turn.stopped_at is not None:
                result = TurnResult(False, result.session, result.final, f"stopped: {turn.stop_reason}")
            member.update(pid=None, turns=member.get("turns", 0) + 1, error="" if result.ok else result.error,
                          stalled_since=None)
            if result.session:
                member["session"] = result.session
            if result.ok:
                member["session_ready"] = True
            # A turn that posted nothing leaves its boss nothing to go on, so keep what the worker
            # said last; the boss sees it when the swarm goes idle.
            silent = result.ok and member.get("last_post_seq", 0) <= turn.head
            if silent and result.final.strip():
                member["last_reply"] = result.final.strip()[:LAST_REPLY_CHARS]
            else:
                member.pop("last_reply", None)
            if member["state"] == "killed":
                return
            member["state"] = "waiting"
            if not result.ok:
                boss = member.get("parent") or "coordinator"
                channel = (member.get("channels") or [MAIN])[0]
                backend = self.backends[member["backend"]]
                if turn.stopped_at is not None:
                    hint = (f"Its conversation is kept. If it was still working, give it more room with "
                            f'swarm{{action:"limits", name:"{name}", limits:{{"stall_minutes": 60}}}} (or '
                            f'"max_minutes": 0 for no cap) and @mention it to continue; for long jobs, tell it '
                            f"to run them in the background with a log and check back.")
                else:
                    hint = backend.hint(result.error)
                text = (f"@{boss} [error] {name}'s turn failed: {_neutralize(result.error)}\n"
                        f"Ran on: {turn.runtime or member['backend']}, turn started {time.strftime('%H:%M:%S', time.localtime(turn.started))}\n"
                        + (f"Hint: {hint}\n" if hint else "") + f"Log: {turn.out_path}")
                seq = self.swarm.append(state, "openswarm", text, channel)
                member["last_woken_seq"] = seq


def main(swarm_dir: str) -> None:
    Daemon(Swarm(swarm_dir)).run()
