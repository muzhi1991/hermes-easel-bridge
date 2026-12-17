"""Optional interactive MCP adapter. Use a separate local store from Hermes."""

import asyncio
import os
from pathlib import Path

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

from easel_bridge.bridge import Easel, Store
from easel_bridge.tools import NEWS, TOOLS, encode, invoke

server = Server("hermes-easel-bridge")
api = Easel(
    Store(
        Path(
            os.getenv(
                "EASEL_BRIDGE_DATA", Path.home() / ".local/share/easel-bridge-mcp"
            )
        )
    ),
    os.getenv("EASEL_URL", "http://127.0.0.1:7860"),
)


@server.list_tools()
async def listing():
    result = []
    for name, spec in TOOLS.items():
        if name in NEWS:
            continue
        schema = spec["parameters"]
        desc = spec["description"]
        if name == "send":
            schema = {
                **schema,
                "properties": {
                    **schema["properties"],
                    "request_id": {"type": "string"},
                },
                "required": schema["required"] + ["request_id"],
            }
            desc = "新建时 persona 传通用模式或命名画像名。续聊传 conversation_id 和 revision，不传 persona。每次用户操作提供唯一 request_id，重试复用。通过 turn 查询结果。"
        result.append(Tool(name=name, description=desc, inputSchema=schema))
    return result


@server.call_tool()
async def run(name, arguments):
    key = arguments.pop("request_id", "")
    answer = await asyncio.to_thread(invoke, api, name, arguments, operation=key)
    return [TextContent(type="text", text=encode(answer))]


async def main():
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
