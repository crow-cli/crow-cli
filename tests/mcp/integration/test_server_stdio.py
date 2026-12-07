"""End-to-end smoke test: boot the real crow-mcp server over stdio and drive
it through the MCP protocol, exactly as a client (crow-cli) would.

This is the integration tier — it runs on every pytest invocation. It
spawns a subprocess server, so it is slower and non-hermetic compared to the
unit suite. Its job is to prove the whole server wires up over the transport:
registration of the one execute tool, and a real cell round-trip that hits
disk and comes back over the wire.
"""

import json
import os

import pytest
from fastmcp import Client

# crow-cli project root: tests/mcp/integration/<this file> -> up three
CROW_CLI_DIR = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)


@pytest.fixture
async def client():
    """A live crow-mcp server spoken to over stdio, as a real client would."""
    config = {
        "mcpServers": {
            "crow_mcp": {
                "transport": "stdio",
                "command": "uv",
                "args": ["--project", CROW_CLI_DIR, "run", "crow-cli", "mcp"],
                "cwd": CROW_CLI_DIR,
            }
        }
    }
    async with Client(config) as c:
        yield c


class TestServerOverStdio:
    async def test_ping(self, client):
        await client.ping()

    async def test_execute_is_the_only_tool_over_wire(self, client):
        tools = await client.list_tools()
        assert {t.name for t in tools} == {"execute"}

    async def test_execute_roundtrip_hits_disk(self, client, tmp_path):
        """A real cell runs in a real kernel subprocess: its print comes back
        over stdio in the v2 envelope, and its file write really lands."""
        target = tmp_path / "e2e-roundtrip.txt"
        marker = "crow-e2e-marker-12345"
        code = (
            f"from pathlib import Path\n"
            f"Path({str(target)!r}).write_text({marker!r})\n"
            f"print({marker!r})\n"
        )
        result = await client.call_tool(
            "execute", {"code": code}, meta={"session_id": "stdio-smoke"}
        )
        assert not getattr(result, "isError", False)
        envelope = json.loads(result.content[0].text)
        assert envelope["exit_code"] == 0
        assert marker in envelope["output"]
        assert target.read_text() == marker  # really landed on the filesystem
