"""Workarounds for MCP clients that do not quite follow the protocol.

The ``openswarm`` server talks to whatever harness starts it: the coordinator's, and
every worker's. These shims keep a client's quirk from breaking the swarm tools, and
keep the quirk out of the server itself.

- The Antigravity CLI sends ``tools/call`` arguments as a JSON string
  (``"arguments": "{\\"since\\": 0}"``) instead of an object. The MCP library would reject
  every such call with "Invalid request parameters".
"""

from __future__ import annotations

import io
import json
import sys
from typing import Any

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.server.stdio import stdio_server


def lenient_line(line: str) -> str:
    """One JSON-RPC line from the client, with string ``tools/call`` arguments decoded."""
    if '"tools/call"' not in line:
        return line
    try:
        msg = json.loads(line)
        args = msg["params"]["arguments"]
    except (ValueError, KeyError, TypeError):
        return line
    if not isinstance(args, str):
        return line
    try:
        parsed = json.loads(args) if args.strip() else {}
    except ValueError:
        return line
    if not isinstance(parsed, dict):
        return line
    msg["params"]["arguments"] = parsed
    return json.dumps(msg) + "\n"


class LenientStdin:
    """Lines from stdin, each passed through :func:`lenient_line`."""

    def __init__(self, stream: Any):
        self.stream = stream

    def __aiter__(self) -> "LenientStdin":
        self.lines = self.stream.__aiter__()
        return self

    async def __anext__(self) -> str:
        return lenient_line(await self.lines.__anext__())


async def _serve(server: FastMCP) -> None:
    raw = anyio.wrap_file(io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace"))
    async with stdio_server(stdin=LenientStdin(raw)) as (read_stream, write_stream):
        await server._mcp_server.run(read_stream, write_stream, server._mcp_server.create_initialization_options())


def run_stdio(server: FastMCP) -> None:
    """``server.run()`` over stdio, through the shims above."""
    anyio.run(_serve, server)
