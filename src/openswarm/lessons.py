"""The coordinator's lessons: what it learned from earlier swarms about running one.

One Markdown file, ``$OPENSWARM_HOME/lessons.md``, that the coordinator rewrites as a
whole (adding, merging and dropping lessons is its own judgement) and reads when it
starts a swarm. The user can read and edit it on the board. Every save keeps the
previous version in ``lessons-history/``, so a bad rewrite can be undone.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from .store import home

LIMIT = 8000  # characters: a short list the coordinator can read at every start
KEEP = 30  # earlier versions kept


def path() -> Path:
    return home() / "lessons.md"


def history() -> Path:
    return home() / "lessons-history"


def read() -> str:
    try:
        return path().read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def write(text: str) -> str:
    """Replace the lessons with ``text`` and return it. Raises ``ValueError`` when it is
    longer than ``LIMIT``."""
    text = text.strip()
    if len(text) > LIMIT:
        raise ValueError(f"lessons are {len(text)} characters; keep them under {LIMIT}: "
                         "merge similar ones and drop those that no longer hold")
    old = read()
    if text == old.strip():
        return text
    if old.strip():
        folder = history()
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        (folder / f"{stamp}-{os.getpid()}.md").write_text(old, encoding="utf-8")
        for stale in sorted(folder.glob("*.md"))[:-KEEP]:
            stale.unlink(missing_ok=True)
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_text(text + "\n" if text else "", encoding="utf-8")
    os.replace(tmp, target)
    return text
