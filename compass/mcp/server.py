"""The `compass` MCP server (stdio). An entry point: `compass mcp` passes in the clock.

Stdout carries the protocol, so nothing here may print. Use `logging`, which writes to stderr.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from mcp.server import MCPServer


def build_server(clock: Callable[[], datetime]) -> MCPServer:
    """`clock` returns an aware datetime in the configured timezone."""
    server = MCPServer("compass", log_level="WARNING")

    @server.tool()
    def ping() -> str:
        """Check that Compass is connected. Returns the current local time."""
        return f"Compass is connected. Local time: {clock():%a %Y-%m-%d %H:%M %Z}"

    return server
