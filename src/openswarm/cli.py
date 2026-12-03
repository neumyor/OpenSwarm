"""Command line: ``openswarm [serve | watch | ls | daemon]``."""

from __future__ import annotations

import argparse
import sys

from . import __version__


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="openswarm",
        description="Run a swarm of coding agents that work in parallel and talk on a shared board. "
                    "Without a command, serves the MCP server on stdio.")
    parser.add_argument("--version", action="version", version=f"openswarm {__version__}")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="run the MCP server on stdio (what your agent harness launches)")
    watch = sub.add_parser("watch", help="follow a swarm's board in this terminal")
    watch.add_argument("swarm_id", nargs="?", help="swarm id or prefix (default: the newest swarm)")
    watch.add_argument("--history", type=int, default=20, help="earlier posts to show first")
    board = sub.add_parser("board", help="open the live board in your browser")
    board.add_argument("swarm_id", nargs="?", help="swarm id or prefix (default: the newest swarm)")
    board.add_argument("--host", default="127.0.0.1")
    board.add_argument("--port", type=int, default=8765)
    board.add_argument("--no-open", action="store_true", help="do not open a browser")
    sub.add_parser("ls", help="list swarms")
    daemon = sub.add_parser("daemon", help=argparse.SUPPRESS)
    daemon.add_argument("swarm_dir")
    args = parser.parse_args(argv)

    if args.command in (None, "serve"):
        from .server import main as serve
        serve()
    elif args.command == "daemon":
        from .daemon import main as run_daemon
        run_daemon(args.swarm_dir)
    elif args.command == "board":
        from .web import serve as serve_board
        serve_board(args.host, args.port, args.swarm_id, not args.no_open)
    elif args.command == "ls":
        from .store import Swarm
        swarms = Swarm.list_all()
        if not swarms:
            print("no swarms yet")
        for s in swarms:
            live = ", ".join(s["live_workers"]) or "-"
            print(f"{s['id']}  {s['title']!r}  posts={s['head']}  live={live}")
    elif args.command == "watch":
        from .store import Swarm
        from .watch import watch as run_watch
        try:
            if args.swarm_id:
                swarm = Swarm.find(args.swarm_id)
            else:
                swarms = Swarm.list_all()
                if not swarms:
                    sys.exit("no swarms yet")
                swarm = Swarm.find(swarms[0]["id"])
        except LookupError as exc:
            sys.exit(str(exc))
        try:
            run_watch(swarm, args.history)
        except KeyboardInterrupt:
            pass
