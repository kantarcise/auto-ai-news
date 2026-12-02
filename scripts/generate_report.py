#!/usr/bin/env python3
"""Generate a daily AI news report from trusted public feeds."""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import email.utils
import gzip
import html
import http.client
import io
import json
import math
import re
import sys
import textwrap
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

try:
    from scripts.article_content import MAX_REQUESTS, fetch_body
except ModuleNotFoundError:
    from article_content import MAX_REQUESTS, fetch_body

try:
    from scripts.editorial_relevance import (
        Relevance,
        assess,
        keyword_admission,
        load_config,
    )
except ModuleNotFoundError:
    from editorial_relevance import Relevance, assess, keyword_admission, load_config

try:
    from scripts.publication_history import load_history, receipt_comment
except ModuleNotFoundError:
    from publication_history import load_history, receipt_comment

try:
    from scripts.article_labels import label_article
except ModuleNotFoundError:
    from article_labels import label_article

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCES = ROOT / "config" / "sources.json"
DEFAULT_OUTPUT = ROOT / "README.md"
USER_AGENT = "auto-ai-news/0.1 (+https://github.com/kantarcise/auto-ai-news)"
READING_WPM = 225
MIN_CONTENT_WORDS = 100
MAX_ITEMS = 30
MAX_PER_PUBLISHER = 4
LAB_ANNOUNCEMENT_BONUS = 0.75
DEFAULT_LOOKBACK_HOURS = 72
FETCH_TIMEOUT = 20
LINK_TIMEOUT = 10
AI_KEYWORDS = {
    "ai",
    "agi",
    "agentic",
    "software factory",
    "software factories",
    "spatial intelligence",
    "인공지능",
    "agent",
    "agents",
    "anthropic",
    "artificial intelligence",
    "chatgpt",
    "claude",
    "deepmind",
    "deepseek",
    "mistral",
    "qwen",
    "grok",
    "flux",
    "minimax",
    "kimi",
    "glm",
    "seedance",
    "seedream",
    "muse spark",
    "muse image",
    "muse video",
    "diffusion",
    "embedding",
    "eval",
    "evals",
    "frontier model",
    "generative",
    "gpt",
    "inference",
    "language model",
    "llama",
    "llm",
    "machine learning",
    "model",
    "multimodal",
    "neural",
    "openai",
    "prompt",
    "reasoning model",
    "research lab",
    "transformer",
}
TRACKING_PARAMS = {
    "fbclid",
    "gclid",
    "igshid",
    "mc_cid",
    "mc_eid",
    "ref",
    "utm_campaign",
    "utm_content",
    "utm_medium",
    "utm_source",
    "utm_term",
}


@dataclass(frozen=True)
class Source:
    name: str
    homepage: str
    feed_url: str
    priority: int
    enabled: bool = True
    disabled_reason: str = ""
    format: str = "feed"
    category: str = "other"
    publisher: str = ""
    coverage: str = "mixed"


@dataclass
class Item:
    title: str
    url: str
    source: str
    source_priority: int
    summary: str = ""
    published: dt.datetime | None = None
    canonical_url: str = ""
    word_count: int = 0
    read_minutes: int | None = None
    stars: int = 1
    content: str = ""
    content_format: str = "text"
    content_provenance: str = "missing"
    content_structure: dict = field(default_factory=dict)
    category: str = "other"
    publisher: str = ""
    coverage: str = "mixed"
    story_kind: str = "other"
    rank_score: float | None = None
    related_coverage: list[Item] = field(default_factory=list)
    body_status: str = ""
    editorial_relevance: Relevance | None = None


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.rsplit(":", 1)[-1]
        if tag in {"script", "style", "noscript", "svg"}:
            self.skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        tag = tag.rsplit(":", 1)[-1]
        if tag in {"script", "style", "noscript", "svg"} and self.skip_depth:
            self.skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if not self.skip_depth:
            self.parts.append(data)

    def text(self) -> str:
        return normalize_space(" ".join(self.parts))


def normalize_space(value: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(value or "")).strip()


def load_sources(path: Path) -> list[Source]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [Source(**entry) for entry in data]


MAX_DECOMPRESSED_BYTES = 10 * 1024 * 1024


def decompress_gzip(raw: bytes, *, limit: int = MAX_DECOMPRESSED_BYTES) -> bytes:
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Decompressed response exceeds size limit.")
    return data


def fetch_url(url: str, timeout: int = FETCH_TIMEOUT) -> tuple[int, str, str]:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read(MAX_DECOMPRESSED_BYTES + 1)
        if len(raw) > MAX_DECOMPRESSED_BYTES:
            raise ValueError("Response exceeds size limit.")
        encoding = (response.headers.get("Content-Encoding") or "").lower()
        if "gzip" in encoding or raw.startswith(b"\x1f\x8b"):
            try:
                raw = decompress_gzip(raw)
            except (OSError, EOFError, zlib.error) as exc:
                if "gzip" in encoding:
                    raise ValueError("Invalid gzip response.") from exc
        charset = response.headers.get_content_charset() or "utf-8"
        return response.status, response.geturl(), raw.decode(charset, errors="replace")


def canonicalize_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url.strip())
    query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    clean_query = [
        (key, value) for key, value in query if key.lower() not in TRACKING_PARAMS
    ]
    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    return urllib.parse.urlunsplit(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            path,
            urllib.parse.urlencode(clean_query, doseq=True),
            "",
        )
    )


def child_text(element: ET.Element, *names: str) -> str:
    for name in names:
        found = element.find(name)
        if found is not None and found.text:
            return normalize_space(found.text)
    return ""


def parse_datetime(value: str) -> dt.datetime | None:
    value = normalize_space(value)
    if not value:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        parsed = None
    if parsed is None:
        try:
            parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def listing_date(text: str) -> dt.datetime | None:
    match = re.search(r"\b([A-Z][a-z]+ \d{1,2}, \d{4})\b", text)
    if match:
        for date_format in ("%B %d, %Y", "%b %d, %Y"):
            try:
                return dt.datetime.strptime(match[1], date_format).replace(
                    tzinfo=dt.timezone.utc
                )
            except ValueError:
                continue
    match = re.search(r"\b\d{4}-\d{2}-\d{2}\b", text)
    return parse_datetime(match[0]) if match else None


class DatedNewsParser(HTMLParser):
    """Read dated article cards from the validated research/news listings."""

    CARD_TAGS = frozenset({"article", "li"})
    LIST_TAGS = frozenset({"ul", "ol"})
    HEADING_TAGS = frozenset({"h2", "h3", "h4"})

    def __init__(self, source: Source) -> None:
        super().__init__()
        self.source = source
        self.items: list[Item] = []
        self.href = ""
        self.parts: list[str] = []
        self.title_parts: list[str] = []
        self.title_tag = ""
        self.title_depth = 0
        self.anchor_emitted = False
        self.cards: list[dict[str, object]] = []
        self.in_time = False
        self.time_has_datetime = False
        self.time_parts: list[str] = []
        self.card_heading_tag = ""
        self.card_heading_depth = 0
        self.card_heading_href = ""
        self.card_heading_parts: list[str] = []

    def _is_title_element(self, tag: str, attributes: dict[str, str | None]) -> bool:
        return tag in self.HEADING_TAGS or (
            tag == "span" and "title" in (attributes.get("class") or "").lower()
        )

    def _close_card(self) -> None:
        card = self.cards.pop()
        self.in_time = False
        self.time_has_datetime = False
        self.time_parts = []
        self.card_heading_tag = ""
        self.card_heading_depth = 0
        self.card_heading_href = ""
        self.card_heading_parts = []
        if card["emitted"]:
            return
        unique_dates = set(card["dates"])
        if len(unique_dates) != 1:
            return
        published = next(iter(unique_dates))
        headings: list[tuple[str, str]] = card["headings"]
        linked = [(t, h) for t, h in headings if h]
        title = ""
        href = ""
        if linked:
            title, href = linked[0]
        elif headings:
            unique_links = list(dict.fromkeys(card["links"]))
            if len(unique_links) == 1:
                title = headings[0][0]
                href = unique_links[0]
        if title and href:
            self.items.append(
                Item(
                    title,
                    href,
                    self.source.name,
                    self.source.priority,
                    published=published,
                )
            )
            if self.href:
                self.anchor_emitted = True
            if self.cards and not self.cards[-1]["headings"]:
                self.cards[-1]["emitted"] = True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag in self.LIST_TAGS and self.cards and self.cards[-1]["tag"] == "li":
            self.cards[-1]["list_depth"] = self.cards[-1]["list_depth"] + 1
        if (
            tag == "li"
            and self.cards
            and self.cards[-1]["tag"] == "li"
            and self.cards[-1]["list_depth"] == 0
        ):
            self._close_card()
        if tag in self.CARD_TAGS:
            self.cards.append(
                {
                    "tag": tag,
                    "list_depth": 0,
                    "emitted": False,
                    "dates": [],
                    "headings": [],
                    "links": [],
                }
            )
        if tag == "a":
            href = (attributes.get("href") or "").strip()
            valid_href = "" if href.startswith("#") else href
            self.href = valid_href
            self.parts = []
            self.title_parts = []
            self.title_tag = ""
            self.title_depth = 0
            self.anchor_emitted = False
            if self.card_heading_tag and valid_href and not self.card_heading_href:
                self.card_heading_href = valid_href
            if self.cards and valid_href:
                self.cards[-1]["links"].append(valid_href)
        if self.href:
            if not self.title_tag and self._is_title_element(tag, attributes):
                self.title_tag = tag
                self.title_depth = 1
            elif self.title_tag and tag == self.title_tag:
                self.title_depth += 1
        if self.cards:
            if tag == "time":
                self.in_time = True
                self.time_parts = []
                dt_attr = attributes.get("datetime") or ""
                parsed = parse_datetime(dt_attr) or listing_date(dt_attr)
                self.time_has_datetime = parsed is not None
                if parsed:
                    self.cards[-1]["dates"].append(parsed)
            if not self.card_heading_tag and self._is_title_element(tag, attributes):
                self.card_heading_tag = tag
                self.card_heading_depth = 1
                self.card_heading_href = self.href
                self.card_heading_parts = []
            elif self.card_heading_tag and tag == self.card_heading_tag:
                self.card_heading_depth += 1

    def handle_data(self, data: str) -> None:
        if self.href:
            self.parts.append(data)
            if self.title_tag:
                self.title_parts.append(data)
        if self.cards:
            if self.in_time:
                self.time_parts.append(data)
            if self.card_heading_tag:
                self.card_heading_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self.title_tag and tag == self.title_tag:
            self.title_depth -= 1
            if self.title_depth <= 0:
                self.title_tag = ""
                self.title_depth = 0
        if tag == "time" and self.in_time:
            self.in_time = False
            if self.cards and not self.time_has_datetime:
                parsed = listing_date(normalize_space(" ".join(self.time_parts)))
                if parsed:
                    self.cards[-1]["dates"].append(parsed)
            self.time_has_datetime = False
            self.time_parts = []
        if self.card_heading_tag and tag == self.card_heading_tag:
            self.card_heading_depth -= 1
            if self.card_heading_depth <= 0:
                title = normalize_space(" ".join(self.card_heading_parts))
                if self.cards and title:
                    self.cards[-1]["headings"].append((title, self.card_heading_href))
                self.card_heading_tag = ""
                self.card_heading_depth = 0
                self.card_heading_href = ""
                self.card_heading_parts = []
        if tag == "a" and self.href:
            if not self.anchor_emitted:
                text = normalize_space(" ".join(self.parts))
                title = normalize_space(" ".join(self.title_parts))
                published = listing_date(text)
                if published and title:
                    self.items.append(
                        Item(
                            title,
                            self.href,
                            self.source.name,
                            self.source.priority,
                            published=published,
                        )
                    )
                    if self.cards:
                        self.cards[-1]["emitted"] = True
            self.href = ""
            self.title_tag = ""
            self.title_depth = 0
            self.anchor_emitted = False
        if tag in self.LIST_TAGS and self.cards and self.cards[-1]["tag"] == "li":
            if self.cards[-1]["list_depth"] > 0:
                self.cards[-1]["list_depth"] = self.cards[-1]["list_depth"] - 1
            else:
                self._close_card()
        if tag in self.CARD_TAGS and any(card["tag"] == tag for card in self.cards):
            while self.cards:
                closing = self.cards[-1]["tag"]
                self._close_card()
                if closing == tag:
                    break


class MetaNewsParser(HTMLParser):
    """Meta places a displayed date after the article title link, outside the anchor."""

    def __init__(self, source: Source) -> None:
        super().__init__()
        self.source = source
        self.items: list[Item] = []
        self.href = ""
        self.title_parts: list[str] = []
        self.in_anchor = False
        self.after_title = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            href = dict(attrs).get("href") or ""
            self.href = href if href.startswith("https://ai.meta.com/blog/") else ""
            self.title_parts = []
            self.after_title = ""
            self.in_anchor = bool(self.href)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self.in_anchor = False

    def handle_data(self, data: str) -> None:
        if not self.href:
            return
        if self.in_anchor:
            self.title_parts.append(data)
            return
        self.after_title += data + " "
        title = normalize_space(" ".join(self.title_parts))
        published = listing_date(self.after_title)
        if published and title and title not in {"FEATURED", "Learn More", "Next"}:
            self.items.append(
                Item(
                    title,
                    self.href,
                    self.source.name,
                    self.source.priority,
                    published=published,
                )
            )
            self.href = ""
        elif len(self.after_title) > 100:
            self.href = ""


def parse_qwen_api(content: str, source: Source) -> list[Item]:
    payload = json.loads(content)
    if not isinstance(payload, dict) or payload.get("success") is not True:
        raise ValueError("Qwen article API did not return a successful listing.")
    data = payload.get("data")
    rows = data.get("articles") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ValueError("Qwen article API contained no article list.")  # noqa: TRY004 -- source schema failure
    items = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        path, title, extra = row.get("path"), row.get("title"), row.get("extra", {})
        if (
            not isinstance(path, str)
            or not isinstance(title, str)
            or not isinstance(extra, dict)
        ):
            continue
        published = parse_datetime(str(extra.get("date") or ""))
        if path and title and published:
            url = "https://qwen.ai/blog?" + urllib.parse.urlencode({"id": path})
            items.append(
                Item(
                    normalize_space(title),
                    url,
                    source.name,
                    source.priority,
                    published=published,
                )
            )
    if not items:
        raise ValueError("Qwen article API contained no recognized dated articles.")
    return items


KIMI_MAX_POST_FETCHES = 5
KIMI_ALLOWED_HOSTS = frozenset({"kimi.ai", "www.kimi.ai"})
ZAI_ALLOWED_HOSTS = frozenset({"z.ai", "www.z.ai", "docs.z.ai"})


def _strip_markdown_links(text: str) -> str:
    without_images = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", text)
    return re.sub(r"\[([^\]]+)\]\([^)\s]+\)", r"\1", without_images)


def _normalize_zai_url(raw_url: str, base_url: str) -> str:
    resolved = urllib.parse.urljoin(base_url, raw_url.strip())
    parsed = urllib.parse.urlsplit(resolved)
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or parsed.netloc.lower() not in ZAI_ALLOWED_HOSTS
    ):
        return ""
    path = parsed.path.removesuffix(".md")
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment)
    )


def parse_zai_release_notes(content: str, source: Source) -> list[Item]:
    """Parse Z.ai's official dated release-notes markdown (docs.z.ai/release-notes/new-released.md)."""
    parts = re.split(r"(?m)^\*\*(\d{4}-\d{2}-\d{2})\*\*\s*$", content)
    items: list[Item] = []
    seen_fallback_keys: dict[str, int] = {}
    for index in range(1, len(parts) - 1, 2):
        date_text = parts[index]
        section = parts[index + 1]
        published = parse_datetime(date_text)
        if not published:
            continue
        lines: list[str] = []
        for raw_line in section.splitlines():
            stripped = raw_line.strip()
            if (
                stripped.startswith("## ")
                or re.fullmatch(r"-{3,}", stripped)
                or "Built with [Mintlify]" in stripped
            ):
                break
            lines.append(stripped)
        non_empty = [line for line in lines if line]
        if not non_empty:
            continue
        raw_title = non_empty[0]
        clean_title = re.sub(r"^#+\s*", "", raw_title)
        clean_title = re.sub(r"(?:\\\*)+$", "", clean_title).strip()
        if clean_title.startswith("**") and clean_title.endswith("**"):
            clean_title = clean_title[2:-2].strip()
        title = normalize_space(_strip_markdown_links(clean_title))
        if not title:
            continue
        body_text = "\n".join(non_empty[1:])
        url = ""
        for search_text in (body_text, raw_title):
            cleaned = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", search_text)
            for candidate in re.findall(r"(?<!!)\[[^\]]+\]\(([^)\s]+)\)", cleaned):
                normalized = _normalize_zai_url(candidate, source.feed_url)
                if normalized:
                    url = normalized
                    break
            if url:
                break
        if not url:
            slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-") or "entry"
            base_key = f"{date_text}-{slug}"
            count = seen_fallback_keys.get(base_key, 0) + 1
            seen_fallback_keys[base_key] = count
            entry_key = base_key if count == 1 else f"{base_key}-{count}"
            parsed_base = urllib.parse.urlsplit(source.feed_url)
            base_path = parsed_base.path.removesuffix(".md")
            query = urllib.parse.urlencode({"entry": entry_key})
            url = urllib.parse.urlunsplit(
                (parsed_base.scheme, parsed_base.netloc, base_path, query, slug)
            )
        summary_lines = [
            _strip_markdown_links(
                re.sub(r"(?:\\\*)+$", "", re.sub(r"^(?:[-*+]\s+)+", "", line))
            )
            for line in non_empty[1:]
        ]
        summary = normalize_space(" ".join(summary_lines))
        items.append(
            Item(
                title,
                url,
                source.name,
                source.priority,
                published=published,
                summary=summary,
            )
        )
    if not items:
        raise ValueError("Z.ai release notes contained no recognized dated entries.")
    return items


class _KimiListingParser(HTMLParser):
    """Extract /blog/<slug> links from Kimi's blog listing, skipping scripts/styles."""

    SKIP_TAGS = frozenset({"script", "style", "noscript", "svg"})

    def __init__(self, base_url: str) -> None:
        super().__init__()
        self.base_url = base_url
        self.skip_depth = 0
        self.urls: list[str] = []
        self._seen: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth or tag != "a":
            return
        href = (dict(attrs).get("href") or "").strip()
        if not href:
            return
        resolved = urllib.parse.urljoin(self.base_url, href)
        parsed = urllib.parse.urlsplit(resolved)
        clean_path = parsed.path.rstrip("/")
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or parsed.netloc.lower() not in KIMI_ALLOWED_HOSTS
            or clean_path == "/blog"
            or not clean_path.startswith("/blog/")
        ):
            return
        canonical_post = urllib.parse.urlunsplit(
            (parsed.scheme.lower(), parsed.netloc.lower(), clean_path, "", "")
        )
        if canonical_post not in self._seen:
            self._seen.add(canonical_post)
            self.urls.append(canonical_post)

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP_TAGS and self.skip_depth > 0:
            self.skip_depth -= 1


class _JsonLdParser(HTMLParser):
    """Extract raw JSON bodies from <script type="application/ld+json"> elements."""

    def __init__(self) -> None:
        super().__init__()
        self.in_jsonld = False
        self.parts: list[str] = []
        self.blocks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "script":
            return
        script_type = (dict(attrs).get("type") or "").split(";", 1)[0].strip().lower()
        if script_type == "application/ld+json":
            self.in_jsonld = True
            self.parts = []

    def handle_data(self, data: str) -> None:
        if self.in_jsonld:
            self.parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self.in_jsonld:
            self.blocks.append("".join(self.parts))
            self.in_jsonld = False
            self.parts = []


def _parse_jsonld_date(article: dict[str, object]) -> dt.datetime | None:
    for key in ("datePublished", "dateModified"):
        raw = article.get(key)
        if isinstance(raw, str) and raw.strip():
            parsed = parse_datetime(raw) or listing_date(raw)
            if parsed:
                return parsed
    return None


def _extract_jsonld_article(
    page_html: str,
) -> tuple[dict[str, object], dt.datetime] | None:
    parser = _JsonLdParser()
    parser.feed(page_html)
    for raw_block in parser.blocks:
        try:
            payload = json.loads(raw_block)
        except json.JSONDecodeError:
            continue
        nodes: list[object] = payload if isinstance(payload, list) else [payload]
        expanded: list[dict[str, object]] = []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            expanded.append(node)
            graph = node.get("@graph")
            if isinstance(graph, list):
                expanded.extend(entry for entry in graph if isinstance(entry, dict))
        for obj in expanded:
            node_type = obj.get("@type")
            types = node_type if isinstance(node_type, list) else [node_type]
            if not any(
                isinstance(t, str) and t in {"Article", "BlogPosting"} for t in types
            ):
                continue
            headline = obj.get("headline")
            if not isinstance(headline, str) or not normalize_space(headline):
                continue
            published = _parse_jsonld_date(obj)
            if published:
                return obj, published
    return None


def parse_kimi_blog(
    content: str,
    source: Source,
    *,
    fetch=None,
    max_posts: int = KIMI_MAX_POST_FETCHES,
) -> list[Item]:
    """Read top Kimi blog links and extract verified JSON-LD publication/modified dates."""
    fetcher = fetch or fetch_url
    listing_parser = _KimiListingParser(source.feed_url)
    listing_parser.feed(content)
    post_urls = listing_parser.urls[:max_posts]

    items: list[Item] = []
    for post_url in post_urls:
        try:
            status, final_url, page_html = fetcher(post_url)
        except (
            OSError,
            ValueError,
            UnicodeDecodeError,
            LookupError,
            http.client.HTTPException,
        ):
            continue
        if status >= 400:
            continue
        parsed_final = urllib.parse.urlsplit(final_url)
        if (
            parsed_final.scheme.lower() not in {"http", "https"}
            or parsed_final.netloc.lower() not in KIMI_ALLOWED_HOSTS
        ):
            continue
        extracted = _extract_jsonld_article(page_html)
        if not extracted:
            continue
        article, published = extracted
        headline = normalize_space(str(article["headline"]))
        article_url = post_url
        main_entity = article.get("mainEntityOfPage")
        if isinstance(main_entity, dict):
            entity_id = main_entity.get("@id")
            if isinstance(entity_id, str):
                cleaned_id = entity_id.strip()
                parsed_id = urllib.parse.urlsplit(cleaned_id)
                if (
                    parsed_id.scheme.lower() in {"http", "https"}
                    and parsed_id.netloc.lower() in KIMI_ALLOWED_HOSTS
                    and parsed_id.path.startswith("/blog/")
                    and parsed_id.path.rstrip("/") != "/blog"
                ):
                    article_url = cleaned_id
        description = article.get("description")
        summary = normalize_space(description) if isinstance(description, str) else ""
        items.append(
            Item(
                headline,
                article_url,
                source.name,
                source.priority,
                published=published,
                summary=summary,
            )
        )
    if not items:
        raise ValueError("Kimi blog listing contained no recognized dated articles.")
    return items


def parse_source(content: str, source: Source) -> list[Item]:
    if source.format == "feed":
        return parse_feed(content, source)
    if source.format == "qwen_api":
        return parse_qwen_api(content, source)
    if source.format == "zai_release_notes":
        return parse_zai_release_notes(content, source)
    if source.format == "kimi_blog":
        return parse_kimi_blog(content, source)
    if source.format not in {"dated_html", "meta_html"}:
        raise ValueError(f"Unsupported source format: {source.format}")
    parser = (
        MetaNewsParser(source)
        if source.format == "meta_html"
        else DatedNewsParser(source)
    )
    parser.feed(content)
    if not parser.items:
        raise ValueError("Dated news listing contained no recognized article cards.")
    return parser.items


def parse_feed(xml_text: str, source: Source) -> list[Item]:
    root = ET.fromstring(xml_text)
    if root.tag.endswith("rss") or root.find("channel") is not None:
        entries = root.findall("./channel/item")
        return [parse_rss_item(entry, source) for entry in entries]
    entries = root.findall("{http://www.w3.org/2005/Atom}entry")
    return [parse_atom_entry(entry, source) for entry in entries]


def content_value(element: ET.Element | None) -> str:
    if element is None:
        return ""
    # Preserve XHTML structure for text extraction rather than flattening tags.
    if len(element):
        return (element.text or "") + "".join(
            ET.tostring(child, encoding="unicode") for child in element
        )
    return element.text or ""


def parse_rss_item(entry: ET.Element, source: Source) -> Item:
    title = child_text(entry, "title") or "Untitled"
    link = child_text(entry, "link", "guid")
    summary = child_text(entry, "description", "summary")
    published = parse_datetime(child_text(entry, "pubDate", "published", "updated"))
    content = content_value(
        entry.find("{http://purl.org/rss/1.0/modules/content/}encoded")
    )
    return Item(
        title,
        link,
        source.name,
        source.priority,
        summary,
        published,
        content=content,
        content_format="html",
        content_provenance="rss_content"
        if content.strip()
        else ("summary" if summary else "missing"),
    )


def parse_atom_entry(entry: ET.Element, source: Source) -> Item:
    ns = "{http://www.w3.org/2005/Atom}"
    title = child_text(entry, f"{ns}title") or "Untitled"
    link = ""
    for candidate in entry.findall(f"{ns}link"):
        rel = candidate.attrib.get("rel", "alternate")
        href = candidate.attrib.get("href", "")
        if href and rel == "alternate":
            link = href
            break
    if not link:
        link_node = entry.find(f"{ns}link")
        link = link_node.attrib.get("href", "") if link_node is not None else ""
    summary = child_text(entry, f"{ns}summary")
    published = parse_datetime(child_text(entry, f"{ns}published", f"{ns}updated"))
    node = entry.find(f"{ns}content")
    content_type = node.attrib.get("type", "text") if node is not None else "text"
    supported = (
        node is not None
        and not node.attrib.get("src")
        and content_type in {"text", "html", "xhtml"}
    )
    content = content_value(node) if supported else ""
    if not summary and supported:
        summary = child_text(entry, f"{ns}content")
    return Item(
        title,
        link,
        source.name,
        source.priority,
        summary,
        published,
        content=content,
        content_format="html" if content_type in {"html", "xhtml"} else "text",
        content_provenance="atom_content"
        if content.strip()
        else ("summary" if summary else "missing"),
    )


def ai_relevance_score(item: Item) -> int:
    text = f"{item.title} {item.summary}".lower()
    score = 0
    for keyword in AI_KEYWORDS:
        pattern = r"\b" + re.escape(keyword.lower()) + r"\b"
        if re.search(pattern, text):
            score += 2 if " " in keyword else 1
    return score


def is_ai_related(item: Item) -> bool:
    assessment = item.editorial_relevance
    if assessment is None:
        assessment = assess(
            [{"title": item.title, "summary": item.summary, "url": item.url}]
        )[0]
    if assessment.event_listing:
        return False
    if assessment.admitted:
        return True
    if item.source in {"Latent Space", "smol.ai"}:
        return True
    return keyword_admission(item.title, item.summary, AI_KEYWORDS)


def is_quiet_day_roundup(item: Item) -> bool:
    """Identify the publishers' quiet-day editions, not articles quoting the phrase."""
    if item.source not in {"Latent Space", "smol.ai"}:
        return False
    title = normalize_space(item.title).casefold()
    return (
        re.fullmatch(r"(?:\[ainews\]\s*)?not much happened today[.!]?", title)
        is not None
    )


def extract_text_from_html(html_text: str) -> str:
    parser = TextExtractor()
    parser.feed(html_text)
    return parser.text()


def estimate_reading_time(item: Item) -> int | None:
    """Estimate explicit feed content only; completeness is not established."""
    text = (
        extract_text_from_html(item.content)
        if item.content_format == "html"
        else item.content
    )
    item.word_count = len(re.findall(r"\b[\w'-]+\b", text))
    item.read_minutes = None
    if (
        item.content_provenance in {"rss_content", "atom_content", "article_body"}
        and item.word_count >= MIN_CONTENT_WORDS
    ):
        item.read_minutes = math.ceil(item.word_count / READING_WPM)
    return item.read_minutes


def reading_time_label(item: Item) -> str:
    if item.read_minutes is not None:
        label = (
            "extracted body"
            if item.content_provenance == "article_body"
            else "feed content"
        )
        return f"~{format_reading_time(item.read_minutes)} ({label})"
    if item.body_status:
        return "Read time unknown (article body unavailable)"
    if item.content.strip():
        return "Read time unknown (insufficient feed content)"
    if item.summary:
        return "Read time unknown (summary only)"
    return "Read time unknown (no article text)"


def enrich_article_bodies(
    items: list[Item], request_limit: int = MAX_REQUESTS
) -> list[tuple[str, str]]:
    """Enrich selected representatives only; failures never remove a story."""
    cache: dict[str, tuple[str, str, dict]] = {}
    diagnostics = []
    for item in items:
        if estimate_reading_time(item) is not None:
            continue
        key = canonicalize_url(item.url)
        if key not in cache:
            structure = {}
            body, reason = (
                fetch_body(item.url, USER_AGENT, structure=structure)
                if len(cache) < request_limit
                else ("", "Article request budget exhausted.")
            )
            cache[key] = (body, reason, structure)
        body, reason, structure = cache[key]
        if body:
            item.content = body
            item.content_format = "text"
            item.content_provenance = "article_body"
            item.content_structure = dict(structure)
            estimate_reading_time(item)
        else:
            item.body_status = reason
            diagnostics.append((item.source, f"Content: {item.title}: {reason}"))
    return diagnostics


def classify_story(item: Item) -> str:
    """Conservative headline rule; lab membership is not automatic importance."""
    if item.category != "frontier_lab" or not is_ai_related(item):
        return "other"
    title = item.title.casefold()
    if re.search(
        r"\b(partners?|partnership|customers?|case study|funding|raises|investment|acquisition|pricing|hiring|careers|conference)\b",
        title,
    ):
        return "other"
    if item.coverage == "research" or re.search(
        r"\b(research|benchmark|evaluations?|alignment|interpretability|discovers|proof|world model|spatial intelligence)\b",
        title,
    ):
        return "lab_research"
    assessment = (
        item.editorial_relevance
        or assess([{"title": item.title, "summary": item.summary, "url": item.url}])[0]
    )
    family_match = assessment.model_family
    model_topic = re.search(
        r"\b(model|llm|multimodal|inference|reasoning|agent|agents|diffusion)\b", title
    )
    if (family_match or model_topic) and re.search(
        r"^(introducing|announcing|releasing|unveiling)\b", title
    ):
        return "lab_announcement"
    if family_match and re.search(r"\d|\b(model|reasoning|vision)\b", title):
        return "lab_announcement"
    return "other"


def score_item(item: Item, now: dt.datetime) -> int:
    score = 1.0
    if item.source_priority >= 5:
        score += 1.25
    elif item.source_priority >= 3:
        score += 1.0
    if ai_relevance_score(item) >= 3:
        score += 1.0
    if item.published:
        age_hours = max(0.0, (now - item.published).total_seconds() / 3600)
        if age_hours <= 24:
            score += 1.0
        elif age_hours > 7 * 24:
            score -= 1.0
    item.story_kind = classify_story(item)
    if item.story_kind in {"lab_research", "lab_announcement"}:
        score += LAB_ANNOUNCEMENT_BONUS
    item.rank_score = score
    item.stars = max(1, min(5, math.ceil(score)))
    return item.stars


def item_sort_key(item: Item) -> tuple[float, dt.datetime]:
    published = item.published or dt.datetime.min.replace(tzinfo=dt.timezone.utc)
    return item.rank_score if item.rank_score is not None else float(
        item.stars
    ), published


def freshness_reason(item: Item, now: dt.datetime, lookback_hours: int) -> str:
    if item.published is None:
        return "missing or invalid publication date"
    age = (now - item.published).total_seconds()
    if age < 0:
        return "future publication date"
    if age > lookback_hours * 3600:
        return "older than coverage window"
    return ""


def label_item(item: Item) -> dict:
    return label_article(
        item.title,
        item.summary,
        content=item.content,
        content_format=item.content_format,
        content_provenance=item.content_provenance,
        content_structure=item.content_structure,
    )


def evaluation_metadata(item: Item) -> dict:
    """Export attributed metadata only, never feed text or article bodies."""
    return {
        "title": item.title,
        "url": item.url,
        "source": item.source,
        "publisher": item.publisher,
        "category": item.category,
        "published": item.published.isoformat() if item.published else None,
    }


def collect_items(
    sources: list[Source],
    now: dt.datetime,
    lookback_hours: int = DEFAULT_LOOKBACK_HOURS,
    *,
    evaluation: dict | None = None,
    evaluation_excerpts: bool = False,
    evaluation_article_content: bool = False,
    evaluation_defer_article_content: bool = False,
    published_urls: dict[str, str] | None = None,
    previously_included: list[tuple[Item, str]] | None = None,
) -> tuple[list[Item], list[tuple[str, str]]]:
    if lookback_hours <= 0:
        raise ValueError("lookback_hours must be positive")
    comparison_capture = evaluation_article_content or evaluation_defer_article_content
    if (evaluation_excerpts or comparison_capture) and evaluation is None:
        raise ValueError("Evaluation excerpts require evaluation capture")
    if evaluation is not None and (now.tzinfo is None or now.utcoffset() is None):
        raise ValueError("Evaluation capture requires a timezone-aware clock")
    collection = []
    items: list[Item] = []
    pending: list[tuple[Item, dict | None]] = []
    unavailable: list[tuple[str, str]] = []
    for source in sources:
        if not source.enabled:
            unavailable.append(
                (source.name, source.disabled_reason or "Source disabled.")
            )
            continue
        if not source.feed_url:
            unavailable.append((source.name, "No feed URL configured."))
            continue
        try:
            status, final_url, feed_text = fetch_url(source.feed_url)
            if status >= 400:
                unavailable.append(
                    (source.name, f"HTTP {status} from {source.feed_url}.")
                )
                continue
            parsed_items = parse_source(feed_text, source)
        except (
            ET.ParseError,
            ValueError,
            TimeoutError,
            urllib.error.URLError,
            UnicodeDecodeError,
        ) as exc:
            unavailable.append((source.name, reason_from_error(exc)))
            continue
        freshness_counts: dict[str, int] = {}
        fresh_count = 0
        for item in parsed_items:
            item.category = source.category
            item.publisher = source.publisher or source.name
            item.coverage = source.coverage
            reason = freshness_reason(item, now, lookback_hours)
            record = None
            if evaluation is not None:
                record = evaluation_metadata(item)
                record["url"] = (
                    urllib.parse.urljoin(final_url, item.url) if item.url else ""
                )
                record["rejection_reason"] = reason
                collection.append(record)
            if reason:
                freshness_counts[reason] = freshness_counts.get(reason, 0) + 1
                continue
            fresh_count += 1
            if not item.url:
                if record is not None:
                    record["rejection_reason"] = "missing link"
                unavailable.append((source.name, "Feed item missing link."))
                continue
            item.url = urllib.parse.urljoin(final_url, item.url)
            item.canonical_url = canonicalize_url(item.url)
            previous_date = (published_urls or {}).get(item.canonical_url)
            if previous_date:
                if previously_included is not None:
                    previously_included.append((item, previous_date))
                if record is not None:
                    record["rejection_reason"] = "previously published"
                    record["previous_report_date"] = previous_date
                unavailable.append(
                    (
                        f"{item.source}: {item.title}",
                        f"Selection: Previously published on {previous_date}; repeated URL excluded.",
                    )
                )
                continue
            if is_quiet_day_roundup(item):
                if record is not None:
                    record["rejection_reason"] = "quiet-day title policy"
                unavailable.append(
                    (
                        f"{item.source}: {item.title}",
                        "Quiet-day roundup excluded by title policy.",
                    )
                )
                continue
            pending.append((item, record))
        if not fresh_count:
            unavailable.append(
                (source.name, "Freshness: no dated entries within the coverage window.")
            )
        for reason, count in freshness_counts.items():
            unavailable.append(
                (source.name, f"Freshness: {count} entries excluded: {reason}.")
            )
    if evaluation_article_content:
        # Capture evidence for baseline rejects too, without changing the Items
        # or the title/summary inputs used by production admission and ranking.
        try:
            from scripts.article_evidence import EvidenceCollector
        except ModuleNotFoundError:
            from article_evidence import EvidenceCollector

        collector = EvidenceCollector(USER_AGENT)
        for item, record in pending:
            record["article_evidence"] = collector.capture(item)
    elif evaluation_defer_article_content:
        # Persist original feed fields without optional retrieval/parsing. A later
        # isolated step enriches these exact candidates after the baseline exists.
        for item, record in pending:
            record["evidence_input"] = {
                key: getattr(item, key)
                for key in (
                    "summary",
                    "content",
                    "content_format",
                    "content_provenance",
                )
            }
    editorial_config = load_config()
    features = [] if evaluation_excerpts else None
    relevance = assess(
        [
            {"title": item.title, "summary": item.summary, "url": item.canonical_url}
            for item, _ in pending
        ],
        editorial_config,
        features=features,
    )
    for (item, record), assessment in zip(pending, relevance):
        item.editorial_relevance = assessment
        if record is not None:
            record["editorial_relevance"] = {
                "similarity": round(assessment.similarity, 6),
                "topic": assessment.topic,
                "matched_terms": list(assessment.terms),
                "proposed_rank_bonus": round(assessment.proposed_rank_bonus, 6),
            }
        if comparison_capture:
            # Freeze baseline features from the original feed fields, including
            # rejects. A copy keeps observation from mutating production Items.
            replay = copy.deepcopy(item)
            estimate_reading_time(replay)
            score_item(replay, now)
            record["comparison_candidate"] = {
                "canonical_url": item.canonical_url,
                "source_priority": item.source_priority,
                "coverage": item.coverage,
                "baseline_admit": is_ai_related(item),
                "event_listing": assessment.event_listing,
                "rank_score": replay.rank_score,
                "stars": replay.stars,
                "word_count": replay.word_count,
                "read_minutes": replay.read_minutes,
                "content_provenance": replay.content_provenance,
            }
        if is_ai_related(item):
            estimate_reading_time(item)
            score_item(item, now)
            items.append(item)
        elif record is not None:
            record["rejection_reason"] = (
                "event listing without technical topic"
                if assessment.event_listing
                else "title relevance filter"
            )
    candidates = group_stories(dedupe_items(items))
    if evaluation is not None:
        if comparison_capture:
            evaluation["model_comparison"] = {
                "schema_version": 1,
                "published_urls": dict(published_urls or {}),
                "collection_diagnostics": copy.deepcopy(unavailable),
                "selection_parameters": {
                    "report_limit": MAX_ITEMS,
                    "publisher_limit": MAX_PER_PUBLISHER,
                },
            }
        evaluation["editorial_config"] = editorial_config
        evaluation["scoring_parameters"] = {
            "base": 1.0,
            "priority_5": 1.25,
            "priority_3": 1.0,
            "keyword_threshold": 3,
            "keyword_bonus": 1.0,
            "recent_hours": 24,
            "recent_bonus": 1.0,
            "lab_bonus": LAB_ANNOUNCEMENT_BONUS,
            "old_hours": 168,
            "old_penalty": 1.0,
        }
        if features is not None:
            evaluation["ranking_inputs"] = [
                {
                    "id": index,
                    **evaluation_metadata(item),
                    **feature,
                    "canonical_url": item.canonical_url,
                    "summary_excerpt": extract_text_from_html(item.summary)[:1000],
                    "source_priority": item.source_priority,
                    "coverage": item.coverage,
                    "legacy_keyword_score": ai_relevance_score(item),
                    "story_kind": item.story_kind,
                    "current_score": item.rank_score,
                    "admitted": is_ai_related(item),
                    "adaptive_bonus": item.editorial_relevance.proposed_rank_bonus,
                    "fixed_bonus": item.editorial_relevance.proposed_fixed_bonus,
                    "article_labels": label_item(item),
                }
                for index, ((item, _), feature) in enumerate(zip(pending, features))
            ]
        input_ids = {id(item): index for index, (item, _) in enumerate(pending)}
        ranking_rows = []
        for item in candidates:
            members = [item, *item.related_coverage]
            current_score = max(member.rank_score for member in members)
            proposed_score = max(
                member.rank_score + member.editorial_relevance.proposed_rank_bonus
                for member in members
            )
            fixed_score = max(
                member.rank_score + member.editorial_relevance.proposed_fixed_bonus
                for member in members
            )
            ranking_rows.append(
                {
                    "url": item.url,
                    "current_score": current_score,
                    "proposed_score": proposed_score,
                    "fixed_score": fixed_score,
                    "title": item.title,
                    "member_ids": [input_ids[id(member)] for member in members],
                }
            )
        evaluation["shadow_ranking"] = {
            "scope": "admitted story groups before publisher caps and access checks; not selected reports",
            "current_order": [
                row["url"]
                for row in sorted(
                    ranking_rows, key=lambda row: row["current_score"], reverse=True
                )
            ],
            "proposed_order": [
                row["url"]
                for row in sorted(
                    ranking_rows, key=lambda row: row["proposed_score"], reverse=True
                )
            ],
            "fixed_order": [
                row["url"]
                for row in sorted(
                    ranking_rows, key=lambda row: row["fixed_score"], reverse=True
                )
            ],
            "scores": ranking_rows,
        }
    # Freeze group membership before selection mutates related coverage on fallback.
    groups = (
        [
            [member.url for member in [item, *item.related_coverage]]
            for item in candidates
        ]
        if evaluation is not None
        else []
    )
    link_outcomes = {} if evaluation is not None else None
    accessible, link_failures = filter_accessible_items(
        candidates, MAX_ITEMS, link_outcomes=link_outcomes
    )
    if evaluation is not None:
        # One review row per exact resolved URL; retain all occurrences in collection.
        rows = {}
        for record in collection:
            if record["url"]:
                rows.setdefault(
                    record["url"],
                    {k: v for k, v in record.items() if k != "rejection_reason"},
                )
        evaluation.update(
            schema_version=1,
            captured_at=now.astimezone(dt.timezone.utc).isoformat(),
            lookback_hours=lookback_hours,
            candidate_scope="all parsed entries with links, including pre-ranking rejects",
            collection=collection,
            story_groups=groups,
            link_outcomes=link_outcomes,
            diagnostics=unavailable + link_failures,
            policies={
                "frontier": {
                    "candidates": list(rows.values()),
                    "selected": [evaluation_metadata(item) for item in accessible],
                    "alternate_coverage": [
                        {
                            "representative_url": item.url,
                            "urls": [member.url for member in item.related_coverage],
                        }
                        for item in accessible
                        if item.related_coverage
                    ],
                }
            },
        )
    return accessible, unavailable + link_failures


def check_url_accessible(url: str, timeout: int = LINK_TIMEOUT) -> tuple[bool, str]:
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT}, method="HEAD"
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status < 400:
                return True, ""
            return False, f"HTTP {response.status}."
    except urllib.error.HTTPError as exc:
        if exc.code in {403, 405}:
            return check_url_accessible_with_get(url, timeout)
        return False, f"HTTP {exc.code}."
    except urllib.error.URLError as exc:
        return False, f"Network error: {exc.reason}."


def check_url_accessible_with_get(url: str, timeout: int) -> tuple[bool, str]:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Range": "bytes=0-0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status < 400:
                return True, ""
            return False, f"HTTP {response.status}."
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}."
    except urllib.error.URLError as exc:
        return False, f"Network error: {exc.reason}."


def filter_accessible_items(
    items: list[Item],
    limit: int,
    publisher_limit: int | None = MAX_PER_PUBLISHER,
    *,
    link_outcomes: dict | None = None,
    access_checker=None,
) -> tuple[list[Item], list[tuple[str, str]]]:
    accessible: list[Item] = []
    if publisher_limit is not None and publisher_limit <= 0:
        raise ValueError("publisher_limit must be positive")
    publisher_counts: dict[str, int] = {}
    failures: list[tuple[str, str]] = []
    for index, item in enumerate(items):
        publisher = item.publisher or item.source
        if (
            publisher_limit is not None
            and publisher_counts.get(publisher, 0) >= publisher_limit
        ):
            failures.append(
                (
                    item.source,
                    f"Selection: publisher cap ({publisher_limit}) excluded {item.title}.",
                )
            )
            continue
        verified = []
        for member in [item, *item.related_coverage]:
            ok, reason = (access_checker or check_url_accessible)(member.url)
            if link_outcomes is not None:
                link_outcomes[member.url] = {"accessible": ok, "reason": reason}
            if ok:
                verified.append(member)
            else:
                failures.append(
                    (f"{member.source}: [{member.title}]({member.url})", reason)
                )
        primary = next(
            (
                member
                for member in verified
                if publisher_limit is None
                or publisher_counts.get(member.publisher or member.source, 0)
                < publisher_limit
            ),
            None,
        )
        if primary is not None:
            primary.related_coverage = [
                member for member in verified if member is not primary
            ]
            accessible.append(primary)
            publisher = primary.publisher or primary.source
            publisher_counts[publisher] = publisher_counts.get(publisher, 0) + 1
            if len(accessible) == limit:
                remaining: dict[str, int] = {}
                for candidate in items[index + 1 :]:
                    remaining[candidate.source] = remaining.get(candidate.source, 0) + 1
                for source, count in remaining.items():
                    failures.append(
                        (
                            source,
                            f"Selection: report limit ({limit}) left {count} lower-ranked candidates unselected; links not checked.",
                        )
                    )
                break
        elif verified:
            failures.append(
                (
                    item.source,
                    "Selection: all accessible representatives reached their publisher cap.",
                )
            )
    return accessible, failures


def reason_from_error(exc: BaseException) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code} from source."
    if isinstance(exc, urllib.error.URLError):
        return f"Network error: {exc.reason}."
    if isinstance(exc, ET.ParseError):
        return "Feed XML could not be parsed."
    return str(exc) or exc.__class__.__name__


def dedupe_items(items: list[Item]) -> list[Item]:
    best_by_url: dict[str, Item] = {}
    for item in items:
        existing = best_by_url.get(item.canonical_url)
        if existing is None or item_sort_key(item) > item_sort_key(existing):
            best_by_url[item.canonical_url] = item
    return sorted(best_by_url.values(), key=item_sort_key, reverse=True)


def story_title_key(title: str) -> tuple[str, ...]:
    tokens = tuple(
        re.findall(
            r"\w+(?:[+#]+|\.\d+)*", unicodedata.normalize("NFKC", title).casefold()
        )
    )
    # Short/generic headlines are poor evidence of a shared announcement.
    return tokens if len(tokens) >= 6 else ()


def group_stories(items: list[Item]) -> list[Item]:
    """Group only identical normalized detailed titles published within 24 hours."""
    groups: list[list[Item]] = []
    for item in items:
        key = story_title_key(item.title)
        match = next(
            (
                group
                for group in groups
                if key
                and story_title_key(group[0].title) == key
                and item.published is not None
                and all(
                    member.published is not None
                    and abs((item.published - member.published).total_seconds())
                    <= 24 * 3600
                    for member in group
                )
            ),
            None,
        )
        if match is None:
            groups.append([item])
        else:
            match.append(item)
    representatives = []
    for group in groups:
        preferred = sorted(
            group,
            key=lambda item: (
                item.category in {"frontier_lab", "research"},
                item_sort_key(item),
            ),
            reverse=True,
        )
        primary = preferred[0]
        primary.related_coverage = preferred[1:]
        representatives.append(primary)
    return sorted(
        representatives,
        key=lambda item: max(
            item_sort_key(member) for member in [item, *item.related_coverage]
        ),
        reverse=True,
    )


def stars(value: int) -> str:
    return "★" * value + "☆" * (5 - value)


def format_reading_time(minutes: int) -> str:
    return f"{minutes} min"


def markdown_escape(value: str) -> str:
    value = html.escape(normalize_space(value), quote=False)
    return re.sub(r"([\\`*_{}\[\]()#+.!|~>\-])", r"\\\1", value)


def markdown_link(title: str, url: str) -> str:
    destination = urllib.parse.quote(url, safe=":/?#@!$&'*+,;=%~._-")
    return f"[{markdown_escape(title)}]({destination})"


def render_report(
    items: list[Item],
    unavailable: list[tuple[str, str]],
    now: dt.datetime,
    lookback_hours: int = DEFAULT_LOOKBACK_HOURS,
    *,
    history_enabled: bool = False,
    legacy_release_count: int = 0,
    previously_included: list[tuple[Item, str]] | None = None,
    previous_report_dates: list[str] | None = None,
    selection_disclosure: str | None = None,
    source_policy: str | None = None,
    reading_time_disclosure: str | None = None,
) -> str:
    generated = now.astimezone(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    if previously_included is not None:
        unavailable = [
            (source, reason)
            for source, reason in unavailable
            if not reason.startswith("Selection: Previously published on ")
        ]
    selection = [
        (source, reason.removeprefix("Selection: "))
        for source, reason in unavailable
        if reason.startswith("Selection: ")
    ]
    unavailable = [
        (source, reason)
        for source, reason in unavailable
        if not reason.startswith("Selection: ")
    ]
    freshness = [
        (source, reason.removeprefix("Freshness: "))
        for source, reason in unavailable
        if reason.startswith("Freshness: ")
    ]
    unavailable = [
        (source, reason)
        for source, reason in unavailable
        if not reason.startswith("Freshness: ")
    ]
    start = (
        (now - dt.timedelta(hours=lookback_hours))
        .astimezone(dt.timezone.utc)
        .strftime("%Y-%m-%d %H:%M UTC")
    )
    coverage = [member for item in items for member in [item, *item.related_coverage]]
    source_count = len({member.source for member in coverage})
    publisher_count = len({member.publisher or member.source for member in coverage})
    article_label = "story" if len(items) == 1 else "stories"
    if history_enabled:
        article_label = "new " + article_label
    source_label = "source" if source_count == 1 else "sources"
    publisher_label = "publisher" if publisher_count == 1 else "publishers"
    lines = [
        "# Daily AI News",
        "",
        (
            f"{len(items)} {article_label} · {source_count} {source_label} · "
            f"{publisher_count} {publisher_label} · Generated {generated}"
        ),
        "",
        f"Coverage: last {lookback_hours} hours ({start} through {generated}, inclusive).",
        "",
    ]
    if history_enabled:
        lines.extend(
            [
                (
                    "New articles appear first; repeated links are available in the catch-up section below. "
                    f"Repeat checks do not cover {legacy_release_count} older daily reports."
                ),
                "",
            ]
        )
    lines.extend(["## New articles" if history_enabled else "## Articles", ""])
    if items:
        for index, item in enumerate(items, start=1):
            indent = " " * (len(str(index)) + 2)
            source = markdown_escape(item.source)
            published = (
                item.published.astimezone(dt.timezone.utc).strftime("%Y-%m-%d")
                if item.published
                else "Date unknown"
            )
            lines.extend(
                [
                    f"{index}. **{markdown_link(item.title, item.url)}**  ",
                    (
                        f"{indent}{stars(item.stars)} · {source} · {published} · "
                        f"{reading_time_label(item)}"
                    ),
                    "",
                ]
            )
            if item.related_coverage:
                lines[-2] += "  "
                lines.insert(
                    len(lines) - 1,
                    f"{indent}Also published by: "
                    + "; ".join(
                        markdown_link(member.source, member.url)
                        for member in item.related_coverage
                    ),
                )
    else:
        lines.extend(
            [
                "No new accessible AI-related articles found within the coverage window."
                if previously_included
                else "No accessible AI-related articles found within the coverage window.",
                "",
            ]
        )
    if history_enabled:
        # Keep one original feed link per canonical URL, without refreshing history.
        repeats = {}
        for item, date in sorted(
            previously_included or [], key=lambda row: row[1], reverse=True
        ):
            repeats.setdefault(
                item.canonical_url or canonicalize_url(item.url), (item, date)
            )
        lines.extend(
            [
                "<details>",
                f"<summary>Previously included — catch up ({len(repeats)})</summary>",
                "",
                f"These articles appeared in earlier reports and are still in the {lookback_hours}-hour coverage window. Links have not been checked again today.",
                "",
            ]
        )
        for item, date in repeats.values():
            earlier_report = markdown_link(
                date,
                f"https://github.com/kantarcise/auto-ai-news/releases/tag/daily-{date}",
            )
            lines.append(
                f"- {markdown_link(item.title, item.url)} · {markdown_escape(item.source)} · Last included: {earlier_report}"
            )
        if not repeats:
            lines.append("- None today.")
        lines.extend(["", "</details>", ""])
        dates = sorted(set(previous_report_dates or []), reverse=True)[:14]
        lines.extend(
            [
                "<details>",
                "<summary>Previous daily reports</summary>",
                "",
                "Missed a few days? Read up to 14 earlier reports below, newest first. Dates are in UTC.",
                "",
            ]
        )
        for date in dates:
            lines.append(
                "- "
                + markdown_link(
                    date,
                    f"https://github.com/kantarcise/auto-ai-news/releases/tag/daily-{date}",
                )
            )
        if not dates:
            lines.append("- No earlier reports recorded.")
        lines.extend(
            [
                "",
                markdown_link(
                    "View full report history",
                    "https://github.com/kantarcise/auto-ai-news/releases",
                ),
                "",
                "</details>",
                "",
            ]
        )
    lines.extend(
        [
            "<details>",
            f"<summary>Freshness exclusions ({len(freshness)} source diagnostics)</summary>",
            "",
        ]
    )
    lines.extend(
        f"- **{markdown_escape(source)}**: {markdown_escape(reason)}"
        for source, reason in freshness
    )
    if not freshness:
        lines.append("- None.")
    lines.extend(["", "</details>", ""])
    lines.extend(
        ["<details>", f"<summary>Selection exclusions ({len(selection)})</summary>", ""]
    )
    lines.extend(
        f"- **{markdown_escape(source)}**: {markdown_escape(reason)}"
        for source, reason in selection
    )
    if not selection:
        lines.append("- None.")
    lines.extend(["", "</details>", ""])
    content_failures = [
        (source, reason.removeprefix("Content: "))
        for source, reason in unavailable
        if reason.startswith("Content: ")
    ]
    unavailable = [
        (source, reason)
        for source, reason in unavailable
        if not reason.startswith("Content: ")
    ]
    lines.extend(
        [
            "<details>",
            f"<summary>Article text unavailable ({len(content_failures)})</summary>",
            "",
        ]
    )
    lines.extend(
        f"- **{markdown_escape(source)}**: {markdown_escape(reason)}"
        for source, reason in content_failures
    )
    if not content_failures:
        lines.append("- None.")
    lines.extend(["", "</details>", ""])
    lines.extend(
        [
            "<details>",
            f"<summary>Skipped sources and links ({len(unavailable)})</summary>",
            "",
        ]
    )
    if unavailable:
        for source, reason in unavailable:
            lines.append(f"- **{markdown_escape(source)}**: {markdown_escape(reason)}")
    else:
        lines.append("- None.")
    lines.extend(
        [
            "",
            "</details>",
            "",
            "<details>",
            "<summary>About this report</summary>",
            "",
            "## Disclosure",
            "",
            textwrap.fill(
                "This report was generated automatically by auto-ai-news, a project built with "
                "AI assistance. auto-ai-news is an aggregator: original articles, titles, and "
                "linked content belong to their respective sources and authors.",
                width=100,
                break_on_hyphens=False,
            ),
            "",
            "Ratings range from 1 to 5 stars and indicate heuristic rank, not article quality.",
            (
                reading_time_disclosure
                if reading_time_disclosure is not None
                else "Frozen replay reading times use available feed text at 225 words per minute with a 100-word minimum; no selected-body retrieval is performed. Estimates may be incomplete. Publication dates are UTC."
                if selection_disclosure is not None
                else "Reading times estimate available text at 225 words per minute with a 100-word minimum. Feed content and extracted bodies may be incomplete; "
                "full articles may take longer. Selected stories with insufficient feed text receive bounded HTML body retrieval; estimates are labeled extracted body when successful, and failures remain unknown. Publication dates are shown in UTC."
            ),
            "",
            "Articles with missing/invalid or future dates are excluded. Older articles never backfill a short report. Date-only HTML listings use midnight UTC; boundary decisions are conservative. "
            + (
                "URLs recorded in earlier published reports move to the catch-up section and do not occupy new-article slots; same-day reruns keep today’s articles. New URLs remain eligible, even for related stories."
                if history_enabled
                else "A story may recur across consecutive reports within the window; publication history is disabled."
            ),
            "",
            selection_disclosure
            if selection_disclosure is not None
            else "Selection uses a continuous score before mapping to stars. Source bonuses are 1.25 for priority 5, 1 for priorities 3–4 and zero for priorities 1–2; qualifying frontier-lab research/model announcements add 0.75. Stable topic/context rules use headlines and feed summaries; known model families accept future version numbers. Experimental topic similarity scores are recorded only in optional evaluation captures and do not change selection order. Matching is lexical, not content understanding; event-directory listings without technical context are excluded. Headline classification is heuristic; corporate posts receive no lab bonus. At most four story headlines per representative publisher are selected, with shared lab channels grouped together. Detailed identical titles within 24 hours are grouped, preferring research/lab representatives when available; other accessible source links appear as alternate coverage. This is a conservative title rule, not semantic story matching. No older articles fill excluded slots.",
            "",
            "## Source policy",
            "",
            textwrap.fill(
                source_policy
                if source_policy is not None
                else "This unpublished comparison replays frozen public-feed candidates. Admission and ordering follow the selection policy described above; stars remain heuristic buckets. Attribution, grouping and publisher limits are preserved."
                if selection_disclosure is not None
                else "This report is generated from trusted public feeds. Links are deduplicated by "
                "canonical URL, filtered for AI relevance, and scored with a transparent heuristic "
                "based on source priority, recency, and title or summary relevance.",
                width=100,
                break_on_hyphens=False,
            ),
            "",
            (
                "Quiet-day editions titled ‘not much happened today’ from Latent Space and "
                "smol.ai are excluded by title policy, even when they contain recap content."
            ),
            "",
            "</details>",
            "",
        ]
    )
    return "\n".join(lines)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sources", type=Path, default=DEFAULT_SOURCES)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--publication-history",
        type=Path,
        help="History captured from published daily releases; local runs omit it by default.",
    )
    parser.add_argument(
        "--evaluation-excerpts",
        action="store_true",
        help="Include bounded feed-summary excerpts and normalized scoring inputs in the evaluation snapshot.",
    )
    parser.add_argument(
        "--evaluation-article-content",
        action="store_true",
        help="Opt in to bounded pre-admission article text in the evaluation snapshot; does not change selection.",
    )
    parser.add_argument(
        "--evaluation-defer-article-content",
        action="store_true",
        help="Freeze original feed fields and model-comparison metadata without supplemental evidence retrieval; enrich the saved snapshot separately.",
    )
    parser.add_argument(
        "--evaluation-output",
        type=Path,
        help="Optional review snapshot including pre-ranking rejects; text requires explicit capture flags.",
    )
    parser.add_argument(
        "--lookback-hours",
        type=int,
        default=DEFAULT_LOOKBACK_HOURS,
        help="Positive coverage window in hours (default: 72).",
    )
    parser.add_argument(
        "--no-article-bodies",
        action="store_true",
        help="Disable bounded body retrieval for selected stories.",
    )
    args = parser.parse_args(argv)
    if args.lookback_hours <= 0:
        parser.error("--lookback-hours must be positive")
    if args.evaluation_article_content and args.evaluation_output is None:
        parser.error("--evaluation-article-content requires --evaluation-output")
    if args.evaluation_defer_article_content and args.evaluation_output is None:
        parser.error("--evaluation-defer-article-content requires --evaluation-output")
    if args.evaluation_defer_article_content and args.evaluation_article_content:
        parser.error("Choose immediate or deferred article evidence, not both")
    if args.evaluation_article_content and args.no_article_bodies:
        parser.error("--evaluation-article-content conflicts with --no-article-bodies")
    if args.evaluation_excerpts and args.evaluation_output is None:
        parser.error("--evaluation-excerpts requires --evaluation-output")
    if (
        args.evaluation_output is not None
        and args.evaluation_output.resolve() == args.output.resolve()
    ):
        parser.error("--evaluation-output must differ from --output")
    if args.publication_history is not None and args.publication_history.resolve() in {
        args.output.resolve(),
        args.evaluation_output.resolve()
        if args.evaluation_output
        else args.output.resolve(),
    }:
        parser.error("--publication-history must differ from output paths")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    now = dt.datetime.now(dt.timezone.utc)
    today = now.date().isoformat()
    history = (
        load_history(args.publication_history, today)
        if args.publication_history
        else None
    )
    published_urls = (
        {
            canonicalize_url(url): date
            for date, urls in sorted(history["published"].items())
            if date < today
            for url in urls
        }
        if history
        else None
    )
    sources = load_sources(args.sources)
    evaluation = {} if args.evaluation_output is not None else None
    previously_included: list[tuple[Item, str]] = []
    items, unavailable = collect_items(
        sources,
        now,
        args.lookback_hours,
        evaluation=evaluation,
        evaluation_excerpts=args.evaluation_excerpts,
        evaluation_article_content=args.evaluation_article_content,
        evaluation_defer_article_content=args.evaluation_defer_article_content,
        published_urls=published_urls,
        previously_included=previously_included,
    )
    if evaluation is not None and history is not None:
        evaluation["publication_history"] = history
        evaluation["previously_included"] = [
            {**evaluation_metadata(item), "previous_report_date": date}
            for item, date in previously_included
        ]
    if args.evaluation_output is not None:
        args.evaluation_output.write_text(
            json.dumps(evaluation, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    if not args.no_article_bodies:
        unavailable.extend(enrich_article_bodies(items))
    if evaluation is not None and args.evaluation_excerpts:
        # Ranking inputs remain frozen before body enrichment. Export labels only,
        # never the selected article text used to derive these annotations.
        evaluation["selected_article_labels"] = [
            {**evaluation_metadata(item), "assessment": label_item(item)}
            for item in items
        ]
        args.evaluation_output.write_text(
            json.dumps(evaluation, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    report = render_report(
        items,
        unavailable,
        now,
        args.lookback_hours,
        history_enabled=history is not None,
        legacy_release_count=history.get("legacy_release_count", 0) if history else 0,
        previously_included=previously_included if history is not None else None,
        previous_report_dates=history.get("report_dates", []) if history else None,
    )
    if history is not None:
        urls = [canonicalize_url(url) for url in history["published"].get(today, [])]
        urls.extend(
            canonicalize_url(member.url)
            for item in items
            for member in [item, *item.related_coverage]
        )
        report += "\n" + receipt_comment(today, urls)
    args.output.write_text(report, encoding="utf-8")
    print(
        f"Wrote {args.output} with {len(items)} stories and {len(unavailable)} diagnostics."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
