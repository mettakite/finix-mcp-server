"""End-to-end check: start the server over stdio exactly as Claude Desktop would and call its tools.

Run: ``uv run python tests/test_stdio_client.py``
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = Path(__file__).resolve().parent.parent


async def main() -> int:
    params = StdioServerParameters(command=sys.executable, args=["-m", "finix_mcp.server"], cwd=str(HERE))
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            info = init.server_info  # SDK 2.x uses snake_case (was ``serverInfo`` in 1.x)
            print(f"connected to {info.name} v{info.version}")

            tools = await session.list_tools()
            names = sorted(t.name for t in tools.tools)
            print("tools:", ", ".join(names))
            assert {"search_docs", "read_page", "list_pages", "index_stats"} <= set(names)

            prompts = await session.list_prompts()
            print("prompts:", ", ".join(p.name for p in prompts.prompts))

            res = await session.call_tool("search_docs", {"query": "verify a webhook", "limit": 3})
            text = res.content[0].text
            assert "URL: https://finix.com/docs/" in text, text[:300]
            print("\nsearch_docs OK — first line:", text.splitlines()[2])

            first_path = next(l for l in text.splitlines() if l.startswith("Path: `")).split("`")[1]
            page = await session.call_tool("read_page", {"path": first_path})
            assert page.content[0].text.startswith("# "), page.content[0].text[:100]
            print(f"read_page OK — {first_path} ({len(page.content[0].text)} chars)")

            stats = await session.call_tool("index_stats", {})
            print("\n" + stats.content[0].text)
    print("\nALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
