"""Export the docs index to a JSON file a Worker can search without re-tokenizing documents.

    uv run python export_index.py                  # writes ./docs-index.json
    uv run python export_index.py --out path.json --docs-root /path/to/finix-docs

Everything comes from the code the MCP server already runs: ``build_index`` walks the docs
folder and splits pages into sections, ``BM25Index`` computes document frequencies and
average length, and ``tokenize`` is the server's tokenizer. The Worker only has to
tokenize queries, using the same rules as ``finix_mcp.search.tokenize``.

To score a section the same way the server does, the Worker computes:

    tf[t]   = count(t in tokens) + stats.title_weight * count(t in title_tokens)
    dl      = len(tokens) + len(title_tokens)
    idf(t)  = ln(1 + (n_docs - df[t] + 0.5) / (df[t] + 0.5))
    score   = sum over unique query terms of idf * tf*(k1+1) / (tf + k1*(1 - b + b*dl/avgdl))
    score  *= stats.legacy_penalty   if section.legacy
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

from finix_mcp.indexer import Chunk, Page, build_index, discover_root
from finix_mcp.search import B, K1, LEGACY_PENALTY, TITLE_WEIGHT, BM25Index, tokenize

PUBLIC_SITE = "https://docs.finix.com"

FENCE_RE = re.compile(r"^```[ \t]*([^\s`]*)[^\n]*\n(.*?)^```[ \t]*$", re.S | re.M)


def public_url(page: Page, anchor: str) -> str | None:
    """docs.finix.com URL for a page, or None when it can't be derived from the repo.

    No page in the repo sets a ``slug`` in front matter, so the URL comes from the file
    path. It is None for:
      * OpenAPI operations: there is no per-operation page in the repo to point at.
      * files or folders whose name starts with ``_``: Redocly doesn't publish them.
    """
    if page.source == "openapi" or page.path.startswith("openapi:"):
        return None
    rel = Path(page.path)
    if rel.suffix.lower() not in {".md", ".mdx"}:
        return None
    if any(part.startswith("_") for part in rel.parts):
        return None
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "index":
        parts = parts[:-1]
    url = f"{PUBLIC_SITE}/" + "/".join(parts) + "/"
    return f"{url}#{anchor}" if anchor else url


def extract_examples(text: str) -> list[dict]:
    """Complete fenced code blocks in a section as ``{"lang", "code"}``.

    The code stays in ``text`` (and in ``tokens``) as well, so search behaves as it does
    in the server. A fence that a long section was split across is not counted.
    """
    return [
        {"lang": (m.group(1) or None), "code": m.group(2).rstrip("\n")}
        for m in FENCE_RE.finditer(text)
    ]


def section_id(chunk: Chunk, used: Counter) -> str:
    """Stable ID: ``path#anchor``, plus ``~N`` when a long section was split into parts."""
    base = f"{chunk.page.path}#{chunk.anchor}"
    used[base] += 1
    return base if used[base] == 1 else f"{base}~{used[base]}"


def check_parity(sections: list[dict], bm25: BM25Index) -> None:
    """Rebuild df and avgdl from the exported token lists and compare with the server's."""
    df: Counter = Counter()
    total = 0
    for s in sections:
        df.update(set(s["tokens"]) | set(s["title_tokens"]))
        total += len(s["tokens"]) + len(s["title_tokens"])
    avgdl = total / len(sections) if sections else 1.0
    if df != bm25.df or abs(avgdl - bm25.avgdl) > 1e-9:
        raise SystemExit("Exported tokens don't reproduce the server's BM25 stats; not writing.")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", default="docs-index.json", help="output path (default: docs-index.json)")
    ap.add_argument("--docs-root", help="Finix docs repo (default: FINIX_DOCS_ROOT or auto-detect)")
    args = ap.parse_args(argv)

    index = build_index(discover_root(args.docs_root))
    bm25 = BM25Index(index)

    used: Counter = Counter()
    sections = []
    for ch in index.chunks:
        sections.append({
            "id": section_id(ch, used),
            "page": ch.page.path,
            "title": ch.page.title,
            "heading": ch.heading,
            "url": public_url(ch.page, ch.anchor),
            "text": ch.text,
            "examples": extract_examples(ch.text),
            "tokens": tokenize(ch.text),
            # Same string the server tokenizes for its title boost.
            "title_tokens": tokenize(f"{ch.page.title} {ch.heading}"),
            "source": ch.page.source,
            "legacy": ch.page.legacy,
        })

    check_parity(sections, bm25)

    payload = {
        "stats": {
            "n_docs": bm25.n,
            "avgdl": bm25.avgdl,
            "df": dict(sorted(bm25.df.items())),
            "k1": K1,
            "b": B,
            "title_weight": TITLE_WEIGHT,
            "legacy_penalty": LEGACY_PENALTY,
        },
        "sections": sections,
    }

    out = Path(args.out)
    out.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    n_examples = sum(len(s["examples"]) for s in sections)
    n_null = sum(1 for s in sections if s["url"] is None)
    null_pages = sorted({s["page"] for s in sections if s["url"] is None})
    size = out.stat().st_size
    print(f"Wrote {out} from {index.root}")
    print(f"  pages:            {len(index.pages)}")
    print(f"  sections:         {len(sections)}")
    print(f"  examples:         {n_examples}")
    print(f"  file size:        {size:,} bytes ({size / 1024 / 1024:.2f} MB)")
    print(f"  url: null:        {n_null} sections across {len(null_pages)} pages")
    for p in null_pages:
        print(f"    - {p}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
