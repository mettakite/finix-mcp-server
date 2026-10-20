"""Build a searchable index from the Finix docs repo.

Three sources feed the index:

* ``guides/**/*.mdx|md`` — the published guides at https://finix.com/docs/guides/...
* ``apis/**/*.md``       — legacy request/response examples (curl + JSON), one per endpoint
* an OpenAPI spec (optional) — set ``FINIX_OPENAPI_PATH`` to a YAML/JSON file and every
  operation becomes a searchable document

Every page is cleaned (front matter, MDX imports and JSX wrappers removed), then split
into chunks at headings so a search hit points at a specific section, not a whole page.
Each chunk carries the URL and heading anchor it came from so answers can cite it.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator

import yaml

log = logging.getLogger("finix_mcp.indexer")

SITE_URL = "https://finix.com/docs"
GUIDE_EXTS = {".md", ".mdx"}
MAX_CHUNK_CHARS = 1800

# Directories inside the repo that are not documentation content.
SKIP_DIRS = {
    "node_modules", ".git", "images", "static", "components", "_override",
    ".cspell", ".vscode", "source", "openapi", "finix-mcp-server",
}


@dataclass
class Page:
    path: str            # repo-relative path, e.g. guides/payments/modify.mdx
    title: str
    url: str | None      # public URL, or None when the page isn't published
    source: str          # "guides" | "api-examples" | "openapi"
    text: str            # cleaned Markdown
    description: str = ""
    legacy: bool = False


@dataclass
class Chunk:
    id: int
    page: Page
    heading: str
    anchor: str
    text: str

    @property
    def url(self) -> str | None:
        if not self.page.url:
            return None
        return f"{self.page.url}#{self.anchor}" if self.anchor else self.page.url


@dataclass
class DocsIndex:
    root: Path
    pages: list[Page] = field(default_factory=list)
    chunks: list[Chunk] = field(default_factory=list)

    def page_by_path(self, path: str) -> Page | None:
        norm = path.strip().lstrip("/")
        for p in self.pages:
            if p.path == norm:
                return p
        # Allow lookups by URL or by path without extension.
        for p in self.pages:
            if p.url and norm.rstrip("/") in (p.url.rstrip("/"), p.url.replace(SITE_URL, "").strip("/")):
                return p
            if p.path.rsplit(".", 1)[0] == norm.rsplit(".", 1)[0]:
                return p
        return None


# --------------------------------------------------------------------------- cleaning

FRONT_MATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.S)
IMPORT_RE = re.compile(r"^import\s[\s\S]*?from\s+['\"][^'\"]+['\"];?\s*$", re.M)
EXPORT_RE = re.compile(r"^export\s+(const|default)[\s\S]*?(?=\n\n|\Z)", re.M)
JSX_TAG_RE = re.compile(r"</?([A-Za-z][A-Za-z0-9.]*)(\s[^<>]*?)?/?>")
# Inline HTML tags are removed in place; anything else (block tags and Redocly components
# such as <Tile>, <FlexSection>) becomes a line break so neighbouring text stays separated.
INLINE_TAGS = {"a", "b", "i", "em", "strong", "code", "span", "sup", "sub", "u", "kbd", "small", "abbr", "mark"}
ROOT_LINK_RE = re.compile(r"\]\((/(?!/)[^)\s]*)\)")
TRAILING_WS_RE = re.compile(r"[ \t]+$", re.M)
HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
JSX_COMMENT_RE = re.compile(r"\{/\*[\s\S]*?\*/\}")
ADMONITION_OPEN_RE = re.compile(r"^:::(\w+)\s*(.*)$", re.M)
ADMONITION_CLOSE_RE = re.compile(r"^:::\s*$", re.M)
BLANK_RUN_RE = re.compile(r"\n{3,}")
HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*#*\s*$", re.M)


def split_front_matter(raw: str) -> tuple[dict, str]:
    m = FRONT_MATTER_RE.match(raw)
    if not m:
        return {}, raw
    try:
        meta = yaml.safe_load(m.group(1)) or {}
        if not isinstance(meta, dict):
            meta = {}
    except yaml.YAMLError:
        meta = {}
    return meta, raw[m.end():]


def clean_mdx(body: str) -> str:
    """Strip the MDX/JSX scaffolding Redocly pages carry and return plain Markdown."""
    text = IMPORT_RE.sub("", body)
    text = EXPORT_RE.sub("", text)
    text = HTML_COMMENT_RE.sub("", text)
    text = JSX_COMMENT_RE.sub("", text)
    # Keep admonition content, mark its type in prose.
    text = ADMONITION_OPEN_RE.sub(lambda m: f"**{m.group(1).title()}:** {m.group(2)}".rstrip(), text)
    text = ADMONITION_CLOSE_RE.sub("", text)
    # Drop JSX wrappers but keep whatever text sat inside them. Code fences are protected
    # so literal <tags> in examples survive.
    parts = re.split(r"(```[\s\S]*?```)", text)
    for i in range(0, len(parts), 2):
        parts[i] = JSX_TAG_RE.sub(_tag_replacement, parts[i])
        # Root-relative links (/guides/..., /api/...) become absolute so they can be cited.
        parts[i] = ROOT_LINK_RE.sub(lambda m: f"]({_absolute(m.group(1))})", parts[i])
    text = "".join(parts)
    text = TRAILING_WS_RE.sub("", text)
    text = BLANK_RUN_RE.sub("\n\n", text)
    return text.strip()


def _tag_replacement(m: re.Match) -> str:
    return "" if m.group(1).lower() in INLINE_TAGS else "\n"


def _absolute(link: str) -> str:
    if link.startswith("/docs/"):
        return "https://finix.com" + link
    return SITE_URL + link


def slugify(heading: str) -> str:
    s = re.sub(r"[`*_~]", "", heading).strip().lower()
    s = re.sub(r"[^a-z0-9\s-]", "", s)
    s = re.sub(r"[\s-]+", "-", s).strip("-")
    return s


def chunk_markdown(text: str, page_title: str) -> Iterator[tuple[str, str, str]]:
    """Yield (heading, anchor, chunk_text) by splitting at H1–H3 headings.

    Long sections are split further on paragraph boundaries so one chunk stays
    small enough to quote back in a tool result.
    """
    positions = [(m.start(), m.end(), m.group(2).strip()) for m in HEADING_RE.finditer(text)]
    sections: list[tuple[str, str]] = []
    if not positions or positions[0][0] > 0:
        head = text[: positions[0][0]] if positions else text
        if head.strip():
            sections.append((page_title, head.strip()))
    for i, (start, end, heading) in enumerate(positions):
        stop = positions[i + 1][0] if i + 1 < len(positions) else len(text)
        body = text[end:stop].strip()
        sections.append((heading, body))

    for heading, body in sections:
        anchor = slugify(heading) if heading != page_title else ""
        if not body:
            continue
        if len(body) <= MAX_CHUNK_CHARS:
            yield heading, anchor, body
            continue
        buf = ""
        for para in re.split(r"\n\n+", body):
            if buf and len(buf) + len(para) + 2 > MAX_CHUNK_CHARS:
                yield heading, anchor, buf.strip()
                buf = ""
            buf += para + "\n\n"
        if buf.strip():
            yield heading, anchor, buf.strip()


# --------------------------------------------------------------------------- sources

def iter_content_files(root: Path, subdir: str) -> Iterable[Path]:
    base = root / subdir
    if not base.is_dir():
        return []
    files = []
    for p in sorted(base.rglob("*")):
        if p.suffix.lower() not in GUIDE_EXTS or not p.is_file():
            continue
        if any(part in SKIP_DIRS for part in p.relative_to(root).parts):
            continue
        files.append(p)
    return files


def page_url(rel: Path) -> str:
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "index":
        parts = parts[:-1]
    return f"{SITE_URL}/" + "/".join(parts) + "/"


def title_from(meta: dict, text: str, fallback: str) -> tuple[str, str]:
    seo = meta.get("seo") if isinstance(meta.get("seo"), dict) else {}
    title = (seo.get("title") or meta.get("title") or "").strip()
    title = re.sub(r"\s*\|\s*Finix\s*$", "", title)
    if not title:
        m = re.search(r"^#\s+(.+)$", text, re.M)
        title = m.group(1).strip() if m else fallback
    description = (seo.get("description") or meta.get("description") or "").strip()
    return title, description


def load_guides(root: Path) -> list[Page]:
    pages = []
    for f in iter_content_files(root, "guides"):
        rel = f.relative_to(root)
        meta, body = split_front_matter(f.read_text(encoding="utf-8", errors="replace"))
        text = clean_mdx(body)
        title, description = title_from(meta, text, rel.stem.replace("-", " ").title())
        pages.append(Page(
            path=rel.as_posix(), title=title, url=page_url(rel), source="guides",
            text=text, description=description,
        ))
    return pages


def load_api_examples(root: Path) -> list[Page]:
    pages = []
    for f in iter_content_files(root, "apis"):
        rel = f.relative_to(root)
        meta, body = split_front_matter(f.read_text(encoding="utf-8", errors="replace"))
        text = clean_mdx(body)
        legacy = bool(meta.get("excludeFromSearch")) or "Deprecated API Reference" in text
        title, description = title_from(meta, text, rel.stem.replace("-", " ").title())
        resource = rel.parts[1].replace("-", " ") if len(rel.parts) > 2 else ""
        if resource and resource.lower() not in title.lower():
            title = f"{title} ({resource})"
        pages.append(Page(
            path=rel.as_posix(), title=title, url=page_url(rel), source="api-examples",
            text=text, description=description, legacy=legacy,
        ))
    return pages


def load_openapi(spec_path: Path) -> list[Page]:
    raw = spec_path.read_text(encoding="utf-8", errors="replace")
    spec = json.loads(raw) if spec_path.suffix == ".json" else yaml.safe_load(raw)
    if not isinstance(spec, dict) or "paths" not in spec:
        log.warning("OpenAPI file %s has no 'paths'; skipping", spec_path)
        return []
    base = (spec.get("servers") or [{}])[0].get("url", "")
    pages = []
    for route, ops in (spec.get("paths") or {}).items():
        if not isinstance(ops, dict):
            continue
        shared_params = ops.get("parameters", [])
        for method, op in ops.items():
            if method.lower() not in {"get", "post", "put", "patch", "delete"} or not isinstance(op, dict):
                continue
            summary = op.get("summary") or op.get("operationId") or f"{method.upper()} {route}"
            lines = [f"# {method.upper()} {route}", "", f"**{summary}**", ""]
            if op.get("description"):
                lines += [op["description"].strip(), ""]
            if op.get("tags"):
                lines += ["Tags: " + ", ".join(op["tags"]), ""]
            params = list(shared_params) + list(op.get("parameters", []))
            if params:
                lines += ["## Parameters", ""]
                for p in params:
                    if not isinstance(p, dict):
                        continue
                    req = " (required)" if p.get("required") else ""
                    lines.append(f"- `{p.get('name')}` in {p.get('in')}{req}: {p.get('description', '').strip()}")
                lines.append("")
            body = op.get("requestBody", {})
            if body:
                lines += ["## Request body", ""]
                for ctype, media in (body.get("content") or {}).items():
                    schema = media.get("schema", {}) if isinstance(media, dict) else {}
                    lines.append(f"Content type: `{ctype}`")
                    lines += _schema_lines(schema)
                lines.append("")
            if op.get("responses"):
                lines += ["## Responses", ""]
                for code, resp in op["responses"].items():
                    desc = resp.get("description", "").strip() if isinstance(resp, dict) else ""
                    lines.append(f"- `{code}`: {desc}")
                lines.append("")
            pages.append(Page(
                path=f"openapi:{method.upper()} {route}", title=f"{method.upper()} {route} — {summary}",
                url=f"{SITE_URL}/api/overview/", source="openapi",
                text="\n".join(lines).strip(), description=base,
            ))
    return pages


def _schema_lines(schema: dict, depth: int = 0, seen: set | None = None) -> list[str]:
    """Flatten the first two levels of a schema into bullet lines."""
    seen = seen or set()
    out: list[str] = []
    if not isinstance(schema, dict) or depth > 1:
        return out
    for key in ("allOf", "oneOf", "anyOf"):
        for sub in schema.get(key, []) or []:
            out += _schema_lines(sub, depth, seen)
    props = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    for name, prop in props.items():
        if not isinstance(prop, dict):
            continue
        req = " (required)" if name in required else ""
        typ = prop.get("type") or ("object" if prop.get("properties") else "")
        desc = (prop.get("description") or "").strip().split("\n")[0]
        out.append(f"{'  ' * depth}- `{name}` {typ}{req}: {desc}")
        if prop.get("properties"):
            out += _schema_lines(prop, depth + 1, seen)
    return out


# --------------------------------------------------------------------------- build

def discover_root(explicit: str | None = None) -> Path:
    """Find the docs repo: env var, else walk up from this package looking for guides/."""
    if explicit:
        return Path(explicit).expanduser().resolve()
    env = os.environ.get("FINIX_DOCS_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "guides").is_dir() and (parent / "siteConfig.yaml").exists():
            return parent
    raise FileNotFoundError(
        "Could not find the Finix docs repo. Set FINIX_DOCS_ROOT to the folder that contains guides/."
    )


def build_index(root: Path | None = None, openapi_path: str | None = None) -> DocsIndex:
    root = root or discover_root()
    index = DocsIndex(root=root)
    index.pages += load_guides(root)
    index.pages += load_api_examples(root)

    spec = openapi_path or os.environ.get("FINIX_OPENAPI_PATH")
    if spec:
        spec_path = Path(spec).expanduser()
        if spec_path.exists():
            index.pages += load_openapi(spec_path)
        else:
            log.warning("FINIX_OPENAPI_PATH=%s does not exist; skipping spec", spec)

    cid = 0
    for page in index.pages:
        for heading, anchor, text in chunk_markdown(page.text, page.title):
            index.chunks.append(Chunk(id=cid, page=page, heading=heading, anchor=anchor, text=text))
            cid += 1
    log.info("Indexed %d pages → %d chunks from %s", len(index.pages), len(index.chunks), root)
    return index
