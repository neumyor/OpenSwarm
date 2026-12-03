"""``openswarm watch``: follow a swarm's board and roster in the terminal."""

from __future__ import annotations

import os
import re
import sys
import time

from .store import Swarm, mentions

_COLORS = [36, 33, 35, 32, 34, 91, 96, 93, 95, 92]


def _paint(text: str, code: int, on: bool) -> str:
    return f"\033[{code}m{text}\033[0m" if on else text


def _roster(state: dict, color: bool) -> str:
    parts = []
    for name, m in state["members"].items():
        if m["role"] != "worker":
            continue
        mark = {"working": "●", "starting": "◐", "waiting": "○", "killed": "×"}.get(m["state"], "?")
        parts.append(f"{mark} {name}" + (_paint(" !", 91, color) if m.get("error") else ""))
    return "  ".join(parts) or "(no workers yet)"


def watch(swarm: Swarm, history: int = 20) -> None:
    color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    palette: dict[str, int] = {"coordinator": 1, "openswarm": 90}
    state = swarm.read_state()
    print(_paint(f"OpenSwarm · {state['title']} · {swarm.id}", 1, color))
    print(_paint("● working  ◐ starting  ○ parked  × killed    (Ctrl-C to stop)", 90, color))
    msgs = swarm.messages(0)
    seen = msgs[-history - 1]["seq"] if len(msgs) > history else 0
    roster = ""
    while True:
        state = swarm.read_state()
        line = _roster(state, color)
        if line != roster:
            roster = line
            print(_paint(f"[{time.strftime('%H:%M:%S')}] {line}", 90, color))
        for msg in swarm.messages(seen):
            seen = msg["seq"]
            agent = msg["agent"]
            code = palette.setdefault(agent, _COLORS[len(palette) % len(_COLORS)])
            to = " ".join("@" + n for n in sorted(mentions(msg["text"])))
            head = f"#{msg['seq']} {_paint(agent, code, color)}" + (_paint(f" → {to}", 90, color) if to else "")
            body = msg["text"].strip()
            body = re.sub(r"\n{3,}", "\n\n", body)
            print(f"\n{head}  {_paint(msg['time'][11:19], 90, color)}\n{body}")
        sys.stdout.flush()
        time.sleep(1)
