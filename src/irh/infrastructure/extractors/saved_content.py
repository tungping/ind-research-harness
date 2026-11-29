"""Saved-content extraction, ported from frozen v1/v4_base/v4 helpers.

Source mapping is documented in saved-content-ingestion-v1.md. No scripts
imports or repository-global paths; no HTTP or link following.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

UNKNOWN = "UNKNOWN"


SUPPORTED_HTML_TYPES = {"text/html", "application/xhtml+xml"}


SUPPORTED_XML_TYPES = {"application/xml", "application/rss+xml", "application/atom+xml", "text/xml"}


SKIP_HTML_TAGS = {"aside", "footer", "form", "header", "nav", "script", "style", "template"}


BLOCK_HTML_TAGS = {"br", "div", "h1", "h2", "h3", "h4", "li", "p", "section"}


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _clean_text(value: str) -> str:
    return " ".join(value.split())


def _field(value: str | None, source: str | None) -> dict[str, str]:
    cleaned = _clean_text(value or "")
    if not cleaned:
        return {"value": UNKNOWN, "source": UNKNOWN}
    return {"value": cleaned, "source": source or UNKNOWN}


def _base_result(metadata: dict[str, Any], input_path: Path, raw: bytes) -> dict[str, Any]:
    return {
        "schema": "irh.offline-saved-content-observation.v1",
        "status": "PARSED",
        "document_id": metadata["document_id"],
        "document_role": metadata["document_role"],
        "source_id": metadata["source_id"],
        "input_path": input_path.as_posix(),
        "declared_content_type": metadata.get("content_type", UNKNOWN),
        "provenance": {
            "declared_url": metadata.get("url", UNKNOWN),
            "captured_at": metadata.get("captured_at", UNKNOWN),
            "raw_sha256": sha256_bytes(raw),
            "raw_byte_length": len(raw),
            "network_fetch_performed": False,
            "links_followed": False,
        },
        "fields": {
            "title": _field(None, None),
            "published_date": _field(None, None),
            "canonical_url": _field(None, None),
            "body": _field(None, None),
        },
        "candidate_links": [],
        "limitations": [],
    }


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _first_text(element: ElementTree.Element | None, names: set[str]) -> str | None:
    if element is None:
        return None
    for child in element.iter():
        if _local_name(child.tag) in names:
            value = _clean_text("".join(child.itertext()))
            if value:
                return value
    return None


def _parse_xml(raw: bytes, metadata: dict[str, Any], input_path: Path) -> dict[str, Any]:
    result = _base_result(metadata, input_path, raw)
    root = ElementTree.fromstring(raw)
    role = metadata["document_role"]
    root_title = _first_text(root, {"title"})
    result["fields"]["title"] = _field(root_title or metadata.get("title"), "xml.title" if root_title else "metadata.title")
    result["fields"]["canonical_url"] = _field(metadata.get("url"), "metadata.url")
    entries = [element for element in root.iter() if _local_name(element.tag) in {"item", "entry"}]
    if role == "listing":
        for index, entry in enumerate(entries, start=1):
            title = _first_text(entry, {"title"}) or UNKNOWN
            date = _first_text(entry, {"pubdate", "published", "updated", "date"}) or UNKNOWN
            link_element = next(
                (element for element in entry.iter() if _local_name(element.tag) == "link"), None
            )
            link = UNKNOWN
            if link_element is not None:
                link = link_element.attrib.get("href") or _clean_text("".join(link_element.itertext())) or UNKNOWN
            result["candidate_links"].append(
                {
                    "item": index,
                    "title": title,
                    "date": date,
                    "url": link,
                    "role": "candidate",
                }
            )
        result["status"] = "PARSED_LISTING"
        result["fields"]["published_date"] = _field(None, None)
        result["fields"]["body"] = _field(None, None)
        result["limitations"].extend(
            [
                "LISTING_NOT_ARTICLE",
                "LISTING_DATE_NOT_PROMOTED_TO_ARTICLE_DATE",
                "RSS_OR_ATOM_BODY_NOT_FETCHED",
            ]
        )
    elif role == "article":
        result["fields"]["published_date"] = _field(
            _first_text(root, {"datepublished", "published", "pubdate", "date"}),
            "xml.article.date",
        )
        body = _first_text(root, {"articlebody", "body", "content"})
        result["fields"]["body"] = _field(body, "xml.article.body")
        if not body:
            result["limitations"].append("EMPTY_ARTICLE_BODY")
        if result["fields"]["published_date"]["value"] == UNKNOWN:
            result["limitations"].append("MISSING_PUBLISHED_DATE")
    else:
        raise ValueError(f"unsupported document_role: {role}")
    result["limitations"] = sorted(set(result["limitations"]))
    return result


SKIP_CLASS_TOKENS = {
    "relatedNewsReleaseStories",
    "ti_aem-latestNewsReleaseStories",
    "socialSharing",
    "ti_aem-social",
}


PREFERRED_BODY_CLASS_TOKENS = {
    "content_desc",
    "article-body",
    "article-content",
    "entry-content",
    "post-content",
}


def _body_field(value: str | None, source: str | None) -> dict[str, str]:
    lines = [_clean_text(line) for line in (value or "").splitlines()]
    cleaned = "\n".join(line for line in lines if line)
    cleaned = re.sub(r"\s+([,.;:!?])", r"\1", cleaned)
    if not cleaned:
        return {"value": UNKNOWN, "source": UNKNOWN}
    return {"value": cleaned, "source": source or UNKNOWN}


def _normalized_body(chunks: list[str]) -> str:
    lines = [_clean_text(line) for line in "".join(chunks).splitlines()]
    return "\n".join(line for line in lines if line)


def _class_has_date_token(tokens: set[str]) -> bool:
    return any(
        token == "date" or token.endswith("-date") or token.endswith("_date") for token in tokens
    )


def _url_key(value: Any) -> str | None:
    if isinstance(value, str):
        return value.rstrip("/")
    if isinstance(value, dict):
        identifier = value.get("@id")
        if isinstance(identifier, str):
            return identifier.rstrip("/")
    return None


def _jsonld_article_values(chunks: list[str], declared_url: str | None) -> dict[str, str]:
    candidates: list[dict[str, Any]] = []

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            types = value.get("@type", [])
            if isinstance(types, str):
                types = [types]
            if isinstance(types, list) and any(
                isinstance(item, str) and "article" in item.lower() for item in types
            ):
                candidates.append(value)
            for nested in value.values():
                visit(nested)
        elif isinstance(value, list):
            for nested in value:
                visit(nested)

    for chunk in chunks:
        try:
            visit(json.loads(chunk))
        except (json.JSONDecodeError, TypeError):
            continue

    declared_key = _url_key(declared_url)
    if declared_key:
        matching = [
            candidate
            for candidate in candidates
            if _url_key(candidate.get("url")) == declared_key
            or _url_key(candidate.get("mainEntityOfPage")) == declared_key
            or _url_key(candidate.get("@id")) == declared_key
        ]
        candidates = matching

    values: dict[str, str] = {}
    for candidate in candidates:
        for key in ("headline", "datePublished", "url"):
            value = candidate.get(key)
            if isinstance(value, str) and key not in values:
                values[key] = value
    return values


@dataclass
class _HTMLCollectorV2(HTMLParser):
    role: str
    meta: dict[str, str] = field(default_factory=dict)
    canonical: str | None = None
    h1_chunks: list[str] = field(default_factory=list)
    title_chunks: list[str] = field(default_factory=list)
    time_datetimes: list[str] = field(default_factory=list)
    article_chunks: list[str] = field(default_factory=list)
    main_chunks: list[str] = field(default_factory=list)
    preferred_body_chunks: list[str] = field(default_factory=list)
    date_chunks: list[str] = field(default_factory=list)
    link_records: list[dict[str, str]] = field(default_factory=list)
    jsonld_chunks: list[str] = field(default_factory=list)
    _skip_depth: int = field(default=0, init=False)
    _article_depth: int = field(default=0, init=False)
    _main_depth: int = field(default=0, init=False)
    _preferred_body_depth: int = field(default=0, init=False)
    _date_depth: int = field(default=0, init=False)
    _element_stack: list[tuple[str, bool, bool, bool, bool, bool]] = field(
        default_factory=list, init=False
    )
    _date_capture_chunks: list[str] = field(default_factory=list, init=False)
    _current_capture: str | None = field(default=None, init=False)
    _capture_eligible: bool = field(default=False, init=False)
    _capture_chunks: list[str] = field(default_factory=list, init=False)
    _jsonld_depth: int = field(default=0, init=False)
    _anchor: dict[str, Any] | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        HTMLParser.__init__(self, convert_charrefs=True)

    def _append_body(self, text: str) -> None:
        if self._skip_depth or self._current_capture in {"h1", "title"}:
            return
        if self._preferred_body_depth:
            self.preferred_body_chunks.append(text)
        elif self._article_depth:
            self.article_chunks.append(text)
        elif self._main_depth:
            self.main_chunks.append(text)

    def handle_starttag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attrs = {key.lower(): value or "" for key, value in attrs_list}
        class_tokens = set(attrs.get("class", "").split())
        skip_marker = tag in SKIP_HTML_TAGS or bool(class_tokens & SKIP_CLASS_TOKENS)
        preferred_marker = bool(class_tokens & PREFERRED_BODY_CLASS_TOKENS) and not skip_marker
        date_marker = (
            _class_has_date_token(class_tokens) and not skip_marker and self._skip_depth == 0
        )
        self._element_stack.append(
            (
                tag,
                skip_marker,
                preferred_marker,
                date_marker,
                tag == "article",
                tag == "main",
            )
        )
        if tag in SKIP_HTML_TAGS:
            self._skip_depth += 1
        if class_tokens & SKIP_CLASS_TOKENS:
            self._skip_depth += 1
        if preferred_marker:
            self._preferred_body_depth += 1
        if date_marker:
            if self._date_depth == 0:
                self._date_capture_chunks = []
            self._date_depth += 1
        if tag == "article":
            self._article_depth += 1
        if tag == "main":
            self._main_depth += 1
        if tag == "meta":
            key = (attrs.get("property") or attrs.get("name") or "").lower()
            if key and attrs.get("content"):
                self.meta[key] = attrs["content"]
        elif tag == "link" and attrs.get("rel", "").lower() == "canonical":
            self.canonical = attrs.get("href") or None
        elif tag in {"h1", "title", "time"}:
            self._current_capture = tag
            self._capture_chunks = []
            self._capture_eligible = (
                tag == "title"
                or self._article_depth > 0
                or self._main_depth > 0
                or self._preferred_body_depth > 0
            )
            if (
                tag == "time"
                and attrs.get("datetime")
                and self._skip_depth == 0
                and self._capture_eligible
            ):
                self.time_datetimes.append(attrs["datetime"])
        elif tag == "script" and attrs.get("type", "").lower() == "application/ld+json":
            self._jsonld_depth += 1
            self._current_capture = "jsonld"
            self._capture_chunks = []
        elif tag == "a" and self._skip_depth == 0:
            self._anchor = {"url": attrs.get("href", ""), "text": ""}

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "script" and self._jsonld_depth:
            self.jsonld_chunks.append(" ".join(self._capture_chunks))
            self._jsonld_depth = max(0, self._jsonld_depth - 1)
            self._current_capture = None
            self._capture_chunks = []
        elif self._current_capture == tag:
            captured = " ".join(self._capture_chunks)
            if tag == "h1" and self._capture_eligible:
                self.h1_chunks.append(captured)
            elif tag == "title":
                self.title_chunks.append(captured)
            self._current_capture = None
            self._capture_chunks = []
            self._capture_eligible = False
        if tag == "a" and self._anchor is not None:
            if self._anchor.get("url"):
                self.link_records.append(
                    {
                        "url": str(self._anchor["url"]),
                        "text": _clean_text(str(self._anchor.get("text", ""))),
                    }
                )
            self._anchor = None
        if self._date_depth and self._skip_depth == 0:
            self._date_capture_chunks.append(" ")
        if tag in BLOCK_HTML_TAGS:
            self._append_body("\n")
        match_index = next(
            (
                index
                for index in range(len(self._element_stack) - 1, -1, -1)
                if self._element_stack[index][0] == tag
            ),
            None,
        )
        if match_index is not None:
            popped = self._element_stack[match_index:]
            self._element_stack = self._element_stack[:match_index]
            closed_dates = 0
            for (
                _tag,
                skip_marker,
                preferred_marker,
                date_marker,
                article_marker,
                main_marker,
            ) in popped:
                if skip_marker:
                    self._skip_depth = max(0, self._skip_depth - 1)
                if preferred_marker:
                    self._preferred_body_depth = max(0, self._preferred_body_depth - 1)
                if date_marker:
                    closed_dates += 1
                if article_marker:
                    self._article_depth = max(0, self._article_depth - 1)
                if main_marker:
                    self._main_depth = max(0, self._main_depth - 1)
            self._date_depth = max(0, self._date_depth - closed_dates)
            if closed_dates and self._date_depth == 0:
                self.date_chunks.append(" ".join(self._date_capture_chunks))
                self._date_capture_chunks = []

    def handle_data(self, data: str) -> None:
        if self._current_capture in {"h1", "title", "time", "jsonld"}:
            self._capture_chunks.append(data)
        if self._anchor is not None and self._skip_depth == 0:
            self._anchor["text"] = f"{self._anchor.get('text', '')} {data}"
        if self._date_depth and self._skip_depth == 0:
            self._date_capture_chunks.append(data)
        self._append_body(data)


class _HTMLCollectorV3(_HTMLCollectorV2):
    """v2 collector plus a real start-tag boundary for HTML void ``br``."""

    def handle_starttag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        super().handle_starttag(tag, attrs_list)
        if tag.lower() == "br":
            self._append_body("\n")


class _ScopedDateCollector(HTMLParser):
    """Capture only a date element inside an explicit content_meta scope."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._element_stack: list[tuple[str, bool, bool]] = []
        self._content_meta_depth = 0
        self._date_depth = 0
        self._chunks: list[str] = []
        self.values: list[str] = []

    def handle_starttag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attrs = {key.lower(): value or "" for key, value in attrs_list}
        classes = set(attrs.get("class", "").split())
        content_meta = "content_meta" in classes
        date = content_meta or (
            self._content_meta_depth > 0
            and any(item == "date" or item.endswith("-date") for item in classes)
        )
        self._element_stack.append((tag, content_meta, date))
        if content_meta:
            self._content_meta_depth += 1
        if date and self._content_meta_depth > 0:
            if self._date_depth == 0:
                self._chunks = []
            self._date_depth += 1

    def handle_data(self, data: str) -> None:
        if self._date_depth:
            self._chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        match_index = next(
            (
                index
                for index in range(len(self._element_stack) - 1, -1, -1)
                if self._element_stack[index][0] == tag
            ),
            None,
        )
        if match_index is None:
            return
        popped = self._element_stack[match_index:]
        self._element_stack = self._element_stack[:match_index]
        closed_dates = 0
        for _tag, content_meta, date in popped:
            if content_meta:
                self._content_meta_depth = max(0, self._content_meta_depth - 1)
            if date:
                closed_dates += 1
        self._date_depth = max(0, self._date_depth - closed_dates)
        if closed_dates and self._date_depth == 0:
            value = " ".join(self._chunks).strip()
            if value:
                self.values.append(value)
            self._chunks = []


def _scoped_content_meta_date(raw: bytes) -> str | None:
    collector = _ScopedDateCollector()
    collector.feed(raw.decode("utf-8", errors="replace"))
    return collector.values[0] if collector.values else None


def _parse_html(raw: bytes, metadata: dict[str, Any], input_path: Path) -> dict[str, Any]:
    result = _base_result(metadata, input_path, raw)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("utf-8", errors="replace")
        result["limitations"].append("UTF8_REPLACEMENT_USED")
    collector = _HTMLCollectorV3(str(metadata["document_role"]))
    collector.feed(text)
    role = metadata["document_role"]
    jsonld = _jsonld_article_values(collector.jsonld_chunks, metadata.get("url"))
    title_candidates = [
        (collector.meta.get("og:title"), "html.meta[property=og:title]"),
        (jsonld.get("headline"), "html.script[type=application/ld+json].headline"),
        (collector.h1_chunks[0] if collector.h1_chunks else None, "html.h1"),
        (collector.title_chunks[0] if collector.title_chunks else None, "html.title"),
        (metadata.get("title"), "metadata.title"),
    ]
    scoped_date = _scoped_content_meta_date(raw)
    date_candidates = [
        (
            collector.meta.get("article:published_time"),
            "html.meta[property=article:published_time]",
        ),
        (collector.meta.get("published_time"), "html.meta[name=published_time]"),
        (jsonld.get("datePublished"), "html.script[type=application/ld+json].datePublished"),
        (scoped_date, "html.content_meta .date"),
        (collector.time_datetimes[0] if collector.time_datetimes else None, "html.time[datetime]"),
    ]
    link_candidates = [
        (collector.canonical, "html.link[rel=canonical]"),
        (collector.meta.get("og:url"), "html.meta[property=og:url]"),
        (jsonld.get("url"), "html.script[type=application/ld+json].url"),
        (metadata.get("url"), "metadata.url"),
    ]
    for value, source in title_candidates:
        if value:
            result["fields"]["title"] = _field(str(value), source)
            break
    for value, source in date_candidates:
        if value:
            result["fields"]["published_date"] = _field(str(value), source)
            break
    for value, source in link_candidates:
        if value:
            result["fields"]["canonical_url"] = _field(str(value), source)
            break
    result["candidate_links"] = [
        {"url": item["url"], "title": item["text"] or UNKNOWN, "role": "candidate"}
        for item in collector.link_records
        if item["url"]
    ]
    if role == "listing":
        result["status"] = "PARSED_LISTING"
        result["fields"]["published_date"] = _field(None, None)
        result["fields"]["body"] = _field(None, None)
        result["limitations"].extend(
            [
                "LISTING_NOT_ARTICLE",
                "LISTING_DATE_NOT_PROMOTED_TO_ARTICLE_DATE",
                "LISTING_BODY_NOT_EXTRACTED",
            ]
        )
    elif role == "article":
        body_chunks = (
            collector.preferred_body_chunks or collector.article_chunks or collector.main_chunks
        )
        body_source = (
            "html.preferred-content.text"
            if collector.preferred_body_chunks
            else "html.article.text"
            if collector.article_chunks
            else "html.main.text"
        )
        body = _normalized_body(body_chunks)
        if body:
            result["fields"]["body"] = _body_field(body, body_source)
        else:
            result["limitations"].append("EMPTY_ARTICLE_BODY")
        if (
            not collector.preferred_body_chunks
            and not collector.article_chunks
            and collector.main_chunks
        ):
            result["limitations"].append("ARTICLE_BODY_FALLBACK_TO_MAIN")
        if result["fields"]["published_date"]["value"] == UNKNOWN:
            result["limitations"].append("MISSING_PUBLISHED_DATE")
    else:
        raise ValueError(f"unsupported document_role: {role}")
    result["limitations"] = sorted(set(result["limitations"]))
    return result


def parse_document(raw: bytes, metadata: dict[str, Any], input_path: Path) -> dict[str, Any]:
    content_type = str(metadata.get("content_type", "")).lower().split(";", 1)[0].strip()
    if content_type in SUPPORTED_HTML_TYPES:
        return _parse_html(raw, metadata, input_path)
    if content_type in SUPPORTED_XML_TYPES:
        try:
            return _parse_xml(raw, metadata, input_path)
        except ElementTree.ParseError as exc:
            result = _base_result(metadata, input_path, raw)
            result["status"] = "PARSE_FAILED"
            result["limitations"] = [f"MALFORMED_XML:{exc.__class__.__name__}"]
            return result
    result = _base_result(metadata, input_path, raw)
    result["status"] = "UNSUPPORTED"
    result["limitations"] = ["UNSUPPORTED_MEDIA_TYPE"]
    return result
