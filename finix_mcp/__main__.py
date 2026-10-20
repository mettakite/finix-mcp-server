"""Command-line smoke test: ``uv run python -m finix_mcp "how do I create a merchant"``.

Runs the same search the MCP tool runs, without needing an MCP client attached.
With no arguments it prints index statistics.
"""

from __future__ import annotations

import sys

from .server import index_stats, search_docs


def main(argv: list[str]) -> int:
    if not argv:
        print(index_stats())
        return 0
    print(search_docs(" ".join(argv), limit=5))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
