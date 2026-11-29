"""Content-type-aware RSS/Atom, HTML and sitemap URL adapters."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin
from xml.etree import ElementTree

import feedparser
import trafilatura

from irh.contracts.automation import SourceType


class AdapterError(ValueError):
    """Raised when a bounded response cannot be parsed for its source type."""


@dataclass(frozen=True)
class ParsedLink:
    """Raw candidate emitted by an adapter before source-policy validation."""

    url: str
    title: str | None = None
    locator: str | None = None


def normalize_content_type(value: str | None) -> str | None:
    """Return only the media type portion of a Content-Type header."""
    if value is None:
        return None
    media_type = value.split(";", 1)[0].strip().lower()
    return media_type or None


def content_type_allowed(source_type: SourceType, value: str | None) -> bool:
    """Require a declared media type compatible with the selected adapter."""
    media_type = normalize_content_type(value)
    if media_type is None:
        return False
    allowed: dict[SourceType, set[str]] = {
        SourceType.RSS: {
            "application/rss+xml",
            "application/atom+xml",
            "application/rdf+xml",
            "application/xml",
            "text/xml",
        },
        SourceType.ATOM: {
            "application/atom+xml",
            "application/xml",
            "text/xml",
        },
        SourceType.HTML: {"text/html", "application/xhtml+xml"},
        SourceType.SITEMAP: {"application/xml", "text/xml", "application/x-xml"},
    }
    return media_type in allowed[source_type]


def _http_links(values: Iterator[str], base_url: str) -> Iterator[str]:
    for value in values:
        candidate = value.strip()
        if not candidate:
            continue
        resolved = urljoin(base_url, candidate)
        if resolved.startswith(("https://", "http://")):
            yield resolved


class FeedAdapter:
    """Extract RSS or Atom entry links with feedparser."""

    name = "feedparser"

    def __init__(self, source_type: SourceType) -> None:
        self.source_type = source_type

    def parse(self, data: bytes, base_url: str) -> list[ParsedLink]:
        parsed = feedparser.parse(data)
        if parsed.bozo:
            raise AdapterError(f"feed_parse_failed:{parsed.bozo_exception}")

        links: list[ParsedLink] = []
        for index, entry in enumerate(parsed.entries, start=1):
            title_value = entry.get("title")
            title = str(title_value).strip() if title_value else None
            raw_links: list[str] = []
            for link_entry in entry.get("links", []) or []:
                if not isinstance(link_entry, dict) or not link_entry.get("href"):
                    continue
                rel = str(link_entry.get("rel") or "alternate").strip().lower()
                if rel not in {"", "alternate"}:
                    continue
                raw_links.append(str(link_entry["href"]))
            if entry.get("link"):
                raw_links.append(str(entry["link"]))
            for link in _http_links(iter(raw_links), base_url):
                links.append(ParsedLink(link, title=title, locator=f"entry.{index}"))
        return _deduplicate_links(links)


class _HtmlLinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []
        self._title_parts: list[str] = []
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)
        if tag.lower() == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)

    @property
    def title(self) -> str | None:
        value = " ".join(part.strip() for part in self._title_parts if part.strip()).strip()
        return value or None


class HtmlAdapter:
    """Extract links from HTML after asking Trafilatura to validate article text."""

    name = "trafilatura+html.parser"

    def parse(self, data: bytes, base_url: str) -> list[ParsedLink]:
        try:
            html = data.decode("utf-8")
        except UnicodeDecodeError:
            html = data.decode("latin-1", errors="replace")
        try:
            extracted = trafilatura.extract(
                html,
                include_comments=False,
                include_tables=True,
                include_links=False,
                output_format="txt",
                favor_precision=True,
            )
        except Exception as exc:
            raise AdapterError(f"html_extract_failed:{exc}") from exc
        parser = _HtmlLinkParser()
        try:
            parser.feed(html)
            parser.close()
        except Exception as exc:
            raise AdapterError(f"html_parse_failed:{exc}") from exc
        if not extracted or not extracted.strip():
            if not parser.links:
                raise AdapterError("html_contains_no_extractable_text_or_links")
        links = [
            ParsedLink(url, title=parser.title, locator=f"link.{index}")
            for index, url in enumerate(_http_links(iter(parser.links), base_url), start=1)
        ]
        return _deduplicate_links(links)


class SitemapAdapter:
    """Extract URL locations from a bounded XML sitemap or sitemap index."""

    name = "xml.etree.sitemap"

    def parse(self, data: bytes, base_url: str) -> list[ParsedLink]:
        del base_url
        try:
            root = ElementTree.fromstring(data)
        except ElementTree.ParseError as exc:
            raise AdapterError(f"sitemap_xml_parse_failed:{exc}") from exc
        root_name = root.tag.rsplit("}", 1)[-1].lower()
        if root_name not in {"urlset", "sitemapindex"}:
            raise AdapterError("sitemap_root_not_urlset_or_sitemapindex")
        links: list[ParsedLink] = []
        for index, loc in enumerate(root.iter(), start=1):
            if loc.tag.rsplit("}", 1)[-1].lower() != "loc" or not loc.text:
                continue
            value = loc.text.strip()
            if value.startswith(("https://", "http://")):
                links.append(ParsedLink(value, locator=f"loc.{index}"))
        if not links:
            raise AdapterError("sitemap_contains_no_http_locations")
        return _deduplicate_links(links)


def adapter_for(source_type: SourceType) -> FeedAdapter | HtmlAdapter | SitemapAdapter:
    """Return the only parser allowed for the declared source type."""
    if source_type in {SourceType.RSS, SourceType.ATOM}:
        return FeedAdapter(source_type)
    if source_type is SourceType.HTML:
        return HtmlAdapter()
    if source_type is SourceType.SITEMAP:
        return SitemapAdapter()
    raise AdapterError(f"unsupported_source_type:{source_type}")


def _deduplicate_links(links: list[ParsedLink]) -> list[ParsedLink]:
    seen: set[str] = set()
    unique: list[ParsedLink] = []
    for link in links:
        if link.url in seen:
            continue
        seen.add(link.url)
        unique.append(link)
    return unique
