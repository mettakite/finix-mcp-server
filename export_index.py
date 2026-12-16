"""Export the docs index to a JSON file a Worker can search without re-tokenizing documents.

    uv run python export_index.py                  # writes ./docs-index.json
    uv run python export_index.py --out path.json --docs-root /path/to/finix-docs

Everything comes from the code the MCP server already runs: ``build_index`` walks the docs
folder and splits pages into sections, ``BM25Index`` computes document frequencies and
average length, and ``tokenize`` is the server's tokenizer. The Worker only has to
tokenize queries, using the same rules as ``finix_mcp.search.tokenize``.

Sections with no public URL (unpublished ``_`` pages, OpenAPI operations) are left out:
a section the Worker can't cite shouldn't be retrievable. ``stats`` still describes
every section the server indexes, so ``stats.n_docs`` is larger than the number of
exported sections, and each exported section scores exactly as it does in the server.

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


def public_urls(page: Page, anchor: str) -> tuple[str, str] | None:
    """``(url, md_url)`` on docs.finix.com for a section, or None when it can't be derived.

    ``url`` is the HTML page and ``md_url`` is the Markdown copy the site serves at the
    same path plus ``.md`` (the form docs.finix.com's llms.txt lists). Neither has a
    trailing slash, since the site redirects ``/page/`` to ``/page``. Both keep the anchor.

    No page in the repo sets a ``slug`` in front matter, so the path comes from the file
    path. Returns None for:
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
    path = "/".join(parts)
    url = f"{PUBLIC_SITE}/{path}" if path else f"{PUBLIC_SITE}/"
    md_url = f"{PUBLIC_SITE}/{path or 'index'}.md"
    if anchor:
        url, md_url = f"{url}#{anchor}", f"{md_url}#{anchor}"
    return url, md_url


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
    dropped = []
    for ch in index.chunks:
        # IDs are assigned before filtering so they don't shift if a page becomes citable.
        sid = section_id(ch, used)
        urls = public_urls(ch.page, ch.anchor)
        if urls is None:
            dropped.append(ch)
        sections.append({
            "id": sid,
            "page": ch.page.path,
            "title": ch.page.title,
            "heading": ch.heading,
            "url": urls and urls[0],
            "md_url": urls and urls[1],
            "text": ch.text,
            "examples": extract_examples(ch.text),
            "tokens": tokenize(ch.text),
            # Same string the server tokenizes for its title boost.
            "title_tokens": tokenize(f"{ch.page.title} {ch.heading}"),
            "source": ch.page.source,
            "legacy": ch.page.legacy,
        })

    # Parity is checked on every section the server indexes, before sections without a URL
    # are dropped, so the exported stats stay the server's and scores match it exactly.
    check_parity(sections, bm25)
    sections = [s for s in sections if s["url"] is not None]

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
    dropped_pages = sorted({ch.page.path for ch in dropped})
    size = out.stat().st_size
    print(f"Wrote {out} from {index.root}")
    print(f"  pages:            {len(index.pages)}")
    print(f"  sections:         {len(sections)} exported of {bm25.n} indexed")
    print(f"  examples:         {n_examples}")
    print(f"  file size:        {size:,} bytes ({size / 1024 / 1024:.2f} MB)")
    print(f"  dropped (no URL): {len(dropped)} sections across {len(dropped_pages)} pages")
    for p in dropped_pages:
        print(f"    - {p}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
