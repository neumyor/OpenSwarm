"""When a worker's turn counts as stuck.

A turn is not stopped for being long, only for doing nothing. Doing something means new
output in the turn log (not counting heartbeats, which a harness marks with
``Backend.is_heartbeat``) or CPU use by the turn's processes (a build or training run
prints nothing for a while but keeps the CPU busy). The limits, in minutes:

- ``stall_minutes``: quiet this long, and the worker's boss gets a ``[stalled]`` post
  (``0``: never);
- ``grace_minutes``: quiet this much longer after that post, and the turn is stopped;
- ``max_minutes``: no turn runs longer than this, however busy (``0``: no cap).

A worker's own limits (set by its boss) win over the environment
(``OPENSWARM_STALL_MINUTES``, ``OPENSWARM_STALL_GRACE_MINUTES``,
``OPENSWARM_MAX_TURN_MINUTES``), and those over ``DEFAULTS``.

This module decides; the daemon acts (posts, stops processes).
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULTS: dict[str, float] = {"stall_minutes": 20, "grace_minutes": 10, "max_minutes": 360}
ENV = {"stall_minutes": "OPENSWARM_STALL_MINUTES", "grace_minutes": "OPENSWARM_STALL_GRACE_MINUTES",
       "max_minutes": "OPENSWARM_MAX_TURN_MINUTES"}

# A quiet turn's CPU use is sampled this often; this share of one core counts as working.
# An agent CLI waiting on a hung call uses about 1%.
CPU_SAMPLE_SECONDS = 30
CPU_ACTIVE_SHARE = 0.05


# ---- limits -----------------------------------------------------------------

def _number(key: str, value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a number of minutes, got {value!r}") from None
    if number < 0:
        raise ValueError(f"{key} cannot be negative")
    return int(number) if number == int(number) else number


def clean(raw: dict[str, Any] | None) -> dict[str, float]:
    """Validated limits from a tool call; unknown keys are an error, so typos do not pass."""
    if not raw:
        return {}
    if not isinstance(raw, dict):
        raise ValueError('limits must be an object such as {"stall_minutes": 30}')
    unknown = sorted(set(raw) - set(DEFAULTS))
    if unknown:
        raise ValueError(f"unknown limit {unknown[0]!r}; use {', '.join(DEFAULTS)}")
    out = {k: _number(k, v) for k, v in raw.items()}
    if out.get("grace_minutes") == 0:
        raise ValueError("grace_minutes must be above 0: it is the time the boss gets to answer [stalled]")
    return out


def effective(member: dict[str, Any] | None = None) -> dict[str, float]:
    """The limits that apply to ``member`` (the defaults when ``member`` is None)."""
    out = dict(DEFAULTS)
    for key, var in ENV.items():
        if os.environ.get(var):
            try:
                out[key] = _number(key, os.environ[var])
            except ValueError:
                pass
    if not os.environ.get(ENV["max_minutes"]) and os.environ.get("OPENSWARM_TURN_TIMEOUT"):
        try:  # the older setting, in seconds
            out["max_minutes"] = _number("max_minutes", float(os.environ["OPENSWARM_TURN_TIMEOUT"]) / 60)
        except ValueError:
            pass
    out.update((member or {}).get("limits") or {})
    return out


def span(seconds: float) -> str:
    """A length of time for a post: "45 s", "12 min", "2 h 5 min"."""
    seconds = int(seconds)
    if seconds < 90:
        return f"{seconds} s"
    minutes = round(seconds / 60)
    return f"{minutes} min" if minutes < 120 else f"{minutes // 60} h {minutes % 60} min"


# ---- watching one turn ---------------------------------------------------------

def cpu_seconds(text: str) -> float:
    """``ps`` CPU time (``[[DD-]HH:]MM:SS[.ss]``) in seconds."""
    days, _, clock = text.strip().rpartition("-")
    total = 0.0
    for part in clock.split(":"):
        total = total * 60 + float(part)
    return total + (int(days) * 86400 if days else 0)


def group_cpu() -> dict[int, float]:
    """CPU seconds used so far by each process group (a turn leads its own group)."""
    if os.name == "nt":
        from openswarm.windows_cpu import windows_group_cpu
        return windows_group_cpu()
    try:
        out = subprocess.run(["ps", "-A", "-o", "pgid=,time="], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return {}
    groups: dict[int, float] = {}
    for line in out.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2:
            try:
                groups[int(parts[0])] = groups.get(int(parts[0]), 0.0) + cpu_seconds(parts[1])
            except ValueError:
                continue
    return groups


@dataclass
class Watch:
    """The activity of one running turn."""

    started: float
    last_active: float = 0.0
    out_read: int = 0  # how much of the turn log has been looked at
    cpu: float | None = None
    cpu_sampled: float = 0.0
    warned_at: float | None = None

    def __post_init__(self) -> None:
        self.last_active = self.last_active or self.started

    def saw_output(self, log: Path, is_heartbeat) -> bool:
        """Read what the turn wrote since last time; True if any of it is not a heartbeat."""
        try:
            size = log.stat().st_size
        except OSError:
            return False
        if size <= self.out_read:
            return False
        with open(log, "rb") as f:
            f.seek(self.out_read)
            chunk = f.read(size - self.out_read)
        end = chunk.rfind(b"\n")
        if end < 0:
            return False  # a line still being written
        self.out_read += end + 1
        for line in chunk[: end + 1].decode("utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                return True  # plain output is progress
            if not (isinstance(event, dict) and is_heartbeat(event)):
                return True
        return False

    def wants_cpu(self, now: float) -> bool:
        """CPU is only looked at once the log has been quiet for a while."""
        return now - self.last_active >= CPU_SAMPLE_SECONDS and now - self.cpu_sampled >= CPU_SAMPLE_SECONDS

    def saw_cpu(self, cpu: float | None, now: float) -> bool:
        """Record a CPU sample; True if the turn used enough CPU since the last one."""
        busy = (cpu is not None and self.cpu is not None
                and cpu - self.cpu >= CPU_ACTIVE_SHARE * (now - self.cpu_sampled))
        self.cpu, self.cpu_sampled = cpu, now
        return busy

    def check(self, limits: dict[str, float], now: float) -> tuple[str, str] | None:
        """``("warn", quiet-for)``, ``("recovered", "")``, ``("stop", reason)`` or None."""
        cap = limits["max_minutes"] * 60
        if cap and now - self.started > cap:
            return "stop", f"the turn ran longer than {span(cap)} (max_minutes {limits['max_minutes']})"
        idle = now - self.last_active
        stalled = bool(limits["stall_minutes"]) and idle >= limits["stall_minutes"] * 60
        if self.warned_at is not None and not stalled:
            self.warned_at = None  # it came back to life, or its limits were raised
            return "recovered", ""
        if not stalled:
            return None
        if self.warned_at is None:
            self.warned_at = now
            return "warn", span(idle)
        if now - self.warned_at > limits["grace_minutes"] * 60:
            return "stop", (f"no output and no CPU use for {span(idle)} (stall_minutes {limits['stall_minutes']}, "
                            f"grace_minutes {limits['grace_minutes']})")
        return None
