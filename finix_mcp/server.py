"""MCP server exposing the Finix docs to an MCP client (Claude Desktop, Claude Code, …).

Built on the MCP Python SDK 2.x (``MCPServer``; in SDK 1.x this class was ``FastMCP``).
Run with ``uv run finix-mcp`` (stdio transport). All diagnostics go to stderr: on stdio,
stdout *is* the protocol channel, and a stray print() will break the handshake.
"""

from __future__ import annotations

import logging
import sys
from functools import lru_cache

from mcp.server.mcpserver import MCPServer

from . import __version__
from .indexer import DocsIndex, build_index
from .search import BM25Index, excerpt

logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
log = logging.getLogger("finix_mcp.server")

mcp = MCPServer(
    "finix-docs",
    version=__version__,
    instructions=(
        "Answers questions about integrating with Finix (payments, onboarding, payouts, "
        "disputes, settlements, webhooks) from the Finix documentation repo. Always call "
        "search_docs first, then read_page for the top hit if more context is needed. "
        "Cite every claim with the URL returned in the results."
    ),
)


@lru_cache(maxsize=1)
def _state() -> tuple[DocsIndex, BM25Index]:
    index = build_index()
    return index, BM25Index(index)


def _format_hit(rank: int, hit, query: str) -> str:
    ch = hit.chunk
    page = ch.page
    where = f"{page.title}" + (f" › {ch.heading}" if ch.heading and ch.heading != page.title else "")
    flags = []
    if page.legacy:
        flags.append("legacy API example — the live reference is https://finix.com/docs/api/overview/")
    if page.source == "openapi":
        flags.append("from OpenAPI spec")
    flag_txt = f" _({'; '.join(flags)})_" if flags else ""
    url_line = f"URL: {ch.url}" if ch.url else "URL: (unpublished page)"
    return (
        f"### {rank}. {where}{flag_txt}\n"
        f"{url_line}\n"
        f"Path: `{page.path}`  ·  score {hit.score:.2f}\n\n"
        f"{excerpt(ch.text, query)}\n"
    )


@mcp.tool()
def search_docs(query: str, limit: int = 5, source: str | None = None) -> str:
    """Search the Finix documentation and return the best-matching sections with URLs to cite.

    Args:
        query: A developer question or keywords, e.g. "how do I create a merchant identity"
               or "webhook signature verification".
        limit: Maximum number of sections to return (1–15).
        source: Optional filter: "guides" (published guides), "api-examples" (request and
                response examples per endpoint), or "openapi" (only when a spec is loaded).
    """
    _, bm25 = _state()
    limit = max(1, min(int(limit), 15))
    if source not in (None, "guides", "api-examples", "openapi"):
        return 'source must be one of: "guides", "api-examples", "openapi"'
    hits = bm25.search(query, limit=limit, source=source)
    if not hits:
        return f"No matches for {query!r}. Try fewer or different keywords, or call list_pages to browse."
    out = [f"## Results for: {query}\n"]
    out += [_format_hit(i + 1, h, query) for i, h in enumerate(hits)]
    out.append("Cite the URL of each section you rely on. Call read_page(path) for the full page.")
    return "\n".join(out)


@mcp.tool()
def read_page(path: str) -> str:
    """Return the full cleaned Markdown of one documentation page.

    Args:
        path: The repo-relative path from a search result (e.g. "guides/payments/modify.mdx"),
              or the page URL.
    """
    index, _ = _state()
    page = index.page_by_path(path)
    if not page:
        return f"No page found for {path!r}. Use the Path value from search_docs."
    header = [f"# {page.title}", f"URL: {page.url or '(unpublished)'}", f"Path: `{page.path}`"]
    if page.legacy:
        header.append("Note: legacy API example; the live reference is https://finix.com/docs/api/overview/")
    if page.description:
        header.append(f"Summary: {page.description}")
    return "\n".join(header) + "\n\n---\n\n" + page.text


@mcp.tool()
def list_pages(section: str | None = None) -> str:
    """List indexed pages as a table (title, path, URL), optionally filtered by section.

    Args:
        section: A path prefix such as "guides/onboarding", "guides/payments", or "apis/transfers".
                 Omit to list every page.
    """
    index, _ = _state()
    prefix = (section or "").strip().lstrip("/")
    rows = [p for p in index.pages if p.path.startswith(prefix)] if prefix else index.pages
    if not rows:
        return f"No pages under {prefix!r}."
    lines = [f"{len(rows)} page(s)" + (f" under `{prefix}`" if prefix else ""), "",
             "| Title | Path | URL |", "|---|---|---|"]
    for p in rows:
        lines.append(f"| {p.title} | `{p.path}` | {p.url or ''} |")
    return "\n".join(lines)


@mcp.tool()
def index_stats() -> str:
    """Report what is indexed: docs root, page and section counts per source, and whether an OpenAPI spec is loaded."""
    index, bm25 = _state()
    by_source: dict[str, int] = {}
    for p in index.pages:
        by_source[p.source] = by_source.get(p.source, 0) + 1
    lines = [f"Docs root: `{index.root}`", f"Pages: {len(index.pages)}", f"Sections (chunks): {len(index.chunks)}",
             f"Vocabulary: {len(bm25.df)} terms", "", "| Source | Pages |", "|---|---|"]
    lines += [f"| {k} | {v} |" for k, v in sorted(by_source.items())]
    if "openapi" not in by_source:
        lines.append("\nNo OpenAPI spec loaded. Set FINIX_OPENAPI_PATH to a YAML/JSON file to index operations.")
    return "\n".join(lines)


@mcp.prompt()
def answer_developer_question(question: str) -> str:
    """Answer a Finix integration question with inline citations to the docs."""
    return (
        f"Answer this Finix integration question: {question}\n\n"
        "1. Call search_docs with the question (and once more with 2–3 key terms if the first pass is thin).\n"
        "2. Call read_page on the one or two most relevant paths.\n"
        "3. Answer in plain language with a code sample when one exists in the docs.\n"
        "4. After each claim, cite the section URL in parentheses. If the docs do not cover it, say so "
        "instead of guessing, and point to https://finix.com/docs/api/overview/ for the live API reference."
    )


def main() -> None:
    try:
        index, _ = _state()   # fail fast with a clear message before the client waits on us
    except FileNotFoundError as exc:
        log.error("%s", exc)
        sys.exit(1)
    log.info("finix-docs MCP server ready: %d pages, %d sections", len(index.pages), len(index.chunks))
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
