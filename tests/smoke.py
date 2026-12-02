"""Prove the frozen binary speaks MCP and can query the official source."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def smoke(binary: Path, live: bool) -> None:
    assert binary.is_file(), f"Runtime not built: {binary}"
    with tempfile.TemporaryDirectory() as directory:
        params = StdioServerParameters(
            command=str(binary),
            cwd=directory,
            env={**os.environ, "XDG_CACHE_HOME": directory},
        )
        async with (
            asyncio.timeout(90),
            stdio_client(params) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            tools = {tool.name for tool in (await session.list_tools()).tools}
            assert tools == {"search_decisions", "get_decision_text"}, tools
            if live:
                reply = await session.call_tool(
                    "search_decisions", {"query": "správna žaloba", "size": 1}
                )
                assert not reply.isError, reply
                data = reply.structuredContent or json.loads(reply.content[0].text)
                decision = data["results"][0]
                assert decision["ecli"].startswith("ECLI:SK:NSSSR:"), decision["ecli"]
                reply = await session.call_tool(
                    "get_decision_text", {"id_or_url": decision["url"], "max_chars": 600}
                )
                assert not reply.isError, reply
                text = (reply.structuredContent or {}).get("result") or reply.content[0].text
                assert len(text.strip()) > 100, reply
    print("MCP initialize, tools/list and " + ("live search and PDF text passed" if live else "clean startup passed"))


if __name__ == "__main__":
    asyncio.run(smoke(Path(sys.argv[1]).absolute(), "--live" in sys.argv))
