"""Separate working copies for workers that edit at the same time as others."""

from __future__ import annotations

import subprocess
from pathlib import Path

MODES = {"inherit": "inherit", "worktree": "worktree", "share": "worktree", "clone": "clone", "branch": "clone"}


def _git(*args: str, cwd: str | Path) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if result.returncode != 0:
        raise ValueError(f"git {' '.join(args)} failed: {(result.stderr or result.stdout).strip()}")
    return result.stdout.strip()


def create(mode: str, repo_dir: str, swarm_dir: Path, swarm_id: str, name: str) -> tuple[str, str]:
    """Make a working copy of the repository at ``repo_dir`` for worker ``name``.

    ``worktree`` adds a git worktree (same repository, new branch); ``clone``
    makes an independent local clone on a new branch. Both start at the
    repository's current commit: uncommitted changes are not carried over.
    Returns ``(path, branch)``.
    """
    top = _git("rev-parse", "--show-toplevel", cwd=repo_dir)
    rel = Path(repo_dir).resolve().relative_to(Path(top).resolve())
    branch = f"openswarm/{swarm_id[-4:]}-{name}"
    target = swarm_dir / "workspaces" / name
    if target.exists():
        raise ValueError(f"workspace {target} already exists")
    target.parent.mkdir(parents=True, exist_ok=True)
    if mode == "worktree":
        _git("worktree", "add", "-b", branch, str(target), "HEAD", cwd=top)
    else:
        _git("clone", "--quiet", "--local", top, str(target), cwd=top)
        _git("checkout", "--quiet", "-b", branch, cwd=target)
    return str(target / rel), branch
