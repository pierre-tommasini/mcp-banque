"""Contract test: the MCP SDK v2 behaves as the rest of the plan assumes."""

from typing import Any

import pytest
from mcp import Client
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

server = MCPServer("contract-probe")

_READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)


@server.tool(annotations=_READ_ONLY)
def probe(x: int) -> dict[str, Any]:
    return {"x": x}


@server.tool(annotations=_READ_ONLY)
def boom() -> dict[str, Any]:
    raise ToolError("nope")


@pytest.mark.anyio
async def test_sdk_contract() -> None:
    tools = {tool.name: tool for tool in await server.list_tools()}
    assert tools["probe"].annotations.read_only_hint is True
    assert tools["probe"].annotations.destructive_hint is False
    async with Client(server, raise_exceptions=True) as client:
        ok = await client.call_tool("probe", {"x": 1})
        assert ok.is_error is False and ok.structured_content == {"x": 1}
        ko = await client.call_tool("boom", {})
        assert ko.is_error is True and "nope" in ko.content[0].text
