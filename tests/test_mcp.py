import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from mcp import Client, StdioServerParameters, stdio_client

from compass.mcp.server import build_server

NOW = datetime(2026, 11, 30, 7, 5, tzinfo=ZoneInfo("America/Chicago"))
EXPECTED = "Compass is connected. Local time: Mon 2026-11-30 07:05 CST"
REPO = Path(__file__).resolve().parent.parent


def ask(server, request):
    async def run():
        async with Client(server, raise_exceptions=True) as client:
            return await request(client)

    return asyncio.run(run())


def test_server_is_named_compass_and_lists_ping():
    server = build_server(lambda: NOW)
    tools = ask(server, lambda c: c.list_tools()).tools
    assert server.name == "compass"
    assert [t.name for t in tools] == ["ping"]
    assert tools[0].description


def test_ping_returns_the_message_and_local_time():
    result = ask(build_server(lambda: NOW), lambda c: c.call_tool("ping", {}))
    assert not result.is_error
    assert result.content[0].text == EXPECTED


def test_ping_reads_the_clock_on_every_call():
    times = iter([NOW, NOW.replace(hour=8)])
    server = build_server(lambda: next(times))

    async def twice(client):
        return [(await client.call_tool("ping", {})).content[0].text for _ in range(2)]

    first, second = ask(server, twice)
    assert "07:05" in first and "08:05" in second


def test_compass_mcp_serves_stdio_from_another_folder(tmp_path):
    """The way Claude Desktop starts it: a subprocess whose working directory isn't the repo.
    Local pipes only, no network."""
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "compass.cli", "mcp", "--demo", "--dir", str(REPO)],
        cwd=str(tmp_path),
    )
    result = ask(stdio_client(params), lambda c: c.call_tool("ping", {}))
    assert result.content[0].text == "Compass is connected. Local time: Mon 2026-11-30 07:00 CST"


def test_mcp_command_rejects_a_missing_folder(tmp_path, capsys):
    from compass.cli import main

    assert main(["mcp", "--dir", str(tmp_path / "nope")]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""  # stdout belongs to the protocol
    assert "not a folder" in captured.err


def test_mcp_command_needs_config_yaml(tmp_path, monkeypatch, capsys):
    from compass.cli import main

    monkeypatch.chdir(tmp_path)  # restores the working directory that --dir changes
    assert main(["mcp", "--dir", str(tmp_path)]) == 1
    assert "config.yaml not found" in capsys.readouterr().err
