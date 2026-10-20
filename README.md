# finix-mcp-server

A Model Context Protocol (MCP) server that answers developer questions from the Finix documentation repo and cites the exact section it drew from.

Point Claude Desktop (or Claude Code, or any MCP client) at it and ask things like *"How do I onboard a seller and verify their identity?"* or *"How do I authenticate a webhook?"* The answer comes back with links such as `https://finix.com/docs/guides/platforms/platform-qsg/#step-3-verify-and-onboard-your-seller`.

Built on the [MCP Python SDK 2.x](https://github.com/modelcontextprotocol/python-sdk) (`MCPServer`). Runs fully offline over stdio: no API keys, no vector database, no model download.

## What it indexes

| Source | Where it comes from | Pages |
|---|---|---|
| `guides` | `guides/**/*.mdx` and `*.md` — the published guides at finix.com/docs | 163 |
| `api-examples` | `apis/**/*.md` — one request/response example (curl + JSON) per endpoint. Marked legacy because the repo deprecates them in favor of the live API reference | 118 |
| `openapi` | Optional. Set `FINIX_OPENAPI_PATH` to a YAML or JSON spec and every operation becomes a document (parameters, request body, responses) | 0 by default |

Every page is cleaned (front matter, MDX imports, and Redocly JSX components removed; root-relative links made absolute), then split at headings so a hit points at a section, not a whole page. Ranking is BM25 with a title boost and identifier-aware tokenizing, so `merchant_identity` matches "merchant identity" and vice versa.

## Tools

| Tool | What it does |
|---|---|
| `search_docs(query, limit=5, source=None)` | Ranked sections with title, heading, URL, path, and an excerpt centered on the query terms. `source` filters to `guides`, `api-examples`, or `openapi`. |
| `read_page(path)` | Full cleaned Markdown of one page, by repo path or URL. |
| `list_pages(section=None)` | Table of indexed pages, optionally under a path prefix such as `guides/onboarding`. |
| `index_stats()` | Docs root, counts per source, vocabulary size, and whether a spec is loaded. |

One prompt, `answer_developer_question(question)`, tells the model to search, read, answer with a code sample when the docs have one, and cite every claim.

## Setup

Requires [uv](https://docs.astral.sh/uv/) (`brew install uv`). Python 3.10 or later; uv installs one if needed.

```bash
cd finix-mcp-server
uv sync
uv run python -m finix_mcp                      # index stats
uv run python -m finix_mcp "verify a webhook"   # try a search from the terminal
uv run python tests/test_stdio_client.py        # full MCP handshake over stdio
```

The server indexes a local checkout of the Finix documentation source (the MDX repo behind docs.finix.com), which is not included here. It finds that repo by walking up from its own folder until it sees `guides/` and `siteConfig.yaml`; to run it from anywhere else, set `FINIX_DOCS_ROOT` to the folder that contains `guides/`. The indexer is generic: point it at any folder of Markdown or MDX with the same layout and it works the same way.

### Claude Desktop

Edit `~/Library/Application Support/Claude/claude_desktop_config.json` and add:

```json
{
  "mcpServers": {
    "finix-docs": {
      "command": "/opt/homebrew/bin/uv",
      "args": [
        "--directory",
        "/path/to/finix-mcp-server",
        "run",
        "finix-mcp"
      ]
    }
  }
}
```

Use the full path to `uv` (`which uv` prints it). Claude Desktop does not read your shell profile, so a bare `uv` often fails with `spawn uv ENOENT`. Restart Claude Desktop after saving; the server shows up under the tools icon in the chat box.

### Claude Code

```bash
claude mcp add finix-docs -- uv --directory "/path/to/finix-mcp-server" run finix-mcp
```

### Optional: index an OpenAPI spec

```json
"env": { "FINIX_OPENAPI_PATH": "/path/to/finix-openapi.yaml" }
```

Add that inside the `finix-docs` block. The repo itself has no spec on disk: the Redocly portal pulled it from Redocly's registry at build time (`siteConfig.yaml` → `oasDefinitions`).

## Debugging notes

* **Nothing may print to stdout.** On the stdio transport, stdout is the JSON-RPC channel. All logging in this project goes to stderr. A stray `print()` in a tool shows up in Claude Desktop as a parse error or a server that "disconnects immediately."
* **Logs:** `~/Library/Logs/Claude/mcp-server-finix-docs.log` holds the server's stderr, including the `Indexed N pages → M chunks` line on startup.
* **stdio servers only work with a local client.** Claude Desktop and Claude Code can start this process; the Claude web and mobile apps cannot.
* **SDK 1.x vs 2.x.** In SDK 1.x the server class was `mcp.server.fastmcp.FastMCP`; in 2.x it is `mcp.server.mcpserver.MCPServer`, and client-side result fields are snake_case (`init.server_info`, not `init.serverInfo`). Pin `mcp<2` to run 1.x code unchanged.

## Project layout

```
finix-mcp-server/
├── pyproject.toml              # uv project; `finix-mcp` console script
├── finix_mcp/
│   ├── indexer.py              # load guides, api-examples, optional OpenAPI; clean MDX; chunk at headings
│   ├── search.py               # BM25 ranking, identifier-aware tokenizer, excerpt selection
│   ├── server.py               # MCPServer: tools, prompt, stdio entry point
│   └── __main__.py             # terminal smoke test: python -m finix_mcp "query"
└── tests/
    └── test_stdio_client.py    # spawns the server over stdio and calls each tool
```

## How this compares with the Nium server

Both answer developer questions with cited sources over MCP; the inputs and the SDK generation differ.

| | nium-server | finix-mcp-server |
|---|---|---|
| Docs platform | Docusaurus (Markdown/MDX) | Redocly developer portal (MDX with JSX components) |
| Reference source | OpenAPI YAML spec in the repo | No spec on disk; 118 per-endpoint curl/JSON examples instead, with optional spec loading |
| MCP SDK | 1.x, `FastMCP` | 2.x, `MCPServer` |
| Transport | stdio, Claude Desktop | stdio, Claude Desktop and Claude Code |
| Cleaning problem | Docusaurus admonitions and MDX imports | Redocly `<Tile>`/`<FlexSection>` components, root-relative links |

The interesting comparison is what each corpus does to answer quality: the Nium one could quote parameter tables straight from the spec, while the Finix one leans on worked examples and the long-form guides, which tends to produce answers with more context and fewer field-level details unless a spec is supplied.
