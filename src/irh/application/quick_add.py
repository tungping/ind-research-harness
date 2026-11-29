"""Zero-manifest local file and directory ingestion service ('irh add')."""

from __future__ import annotations

import hashlib
import html
import ipaddress
import json
import os
import re
import shutil
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote_plus, urljoin, urlparse

import httpx
from pydantic import BaseModel, ConfigDict, Field

from irh.application.ingest import IngestResult, ingest_manifest
from irh.application.workspace import load_workspace_config
from irh.contracts.manifest import SourceManifest, SourceManifestItem
from irh.domain.common import WorkspaceMode
from irh.infrastructure.executors.call_ledger import is_real_execution_opted_in
from irh.infrastructure.retrieval.http import (
    _VALIDATED_TARGET_EXTENSION,
    RetrievalPolicyError,
    SystemDnsResolver,
    _DynamicPinnedTransport,
    _normalized_host,
    _parse_ip_literal,
    _unsafe_address,
)
from irh.ports.clock import Clock, SystemClock
from irh.ports.retrieval import DnsResolver, ValidatedHttpTarget

EXTENSION_TO_SOURCE_TYPE: dict[str, str] = {
    ".txt": "txt",
    ".md": "md",
    ".markdown": "md",
    ".html": "html",
    ".htm": "html",
    ".pdf": "pdf",
    ".csv": "csv",
    ".xml": "feed",
    ".rss": "feed",
    ".atom": "feed",
}


class QuickAddResult(BaseModel):
    """Result returned by 'irh add'."""

    model_config = ConfigDict(extra="forbid")

    target_path: str
    generated_manifest_path: str
    manifest_id: str
    total_files: int
    successful_sources: int
    failed_sources: int
    total_observations: int
    ingest_result: IngestResult
    added_files: list[str] = Field(default_factory=list)


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", value.strip()).strip("-").lower()
    return slug or "local-doc"


def _file_published_date(path: Path, explicit_date: str | None) -> str:
    if explicit_date and explicit_date.strip():
        return explicit_date.strip()
    try:
        mtime = path.stat().st_mtime
        return datetime.fromtimestamp(mtime, tz=UTC).strftime("%Y-%m-%d")
    except OSError:
        return datetime.now(tz=UTC).strftime("%Y-%m-%d")


def collect_supported_files(target: Path, *, recursive: bool = True) -> list[Path]:
    """Collect supported document files from a file or directory path."""
    resolved = target.expanduser().resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"Target path does not exist: {target}")

    if resolved.is_file():
        ext = resolved.suffix.lower()
        if ext not in EXTENSION_TO_SOURCE_TYPE:
            supported = ", ".join(sorted(EXTENSION_TO_SOURCE_TYPE.keys()))
            raise ValueError(
                f"Unsupported file extension '{ext}' for '{resolved.name}'. Supported: {supported}"
            )
        return [resolved]

    if resolved.is_dir():
        iterator = resolved.rglob("*") if recursive else resolved.glob("*")
        files: list[Path] = []
        for p in sorted(iterator):
            if p.is_symlink():
                try:
                    if not p.resolve().is_relative_to(resolved):
                        continue
                except OSError:
                    continue
            if not p.is_file():
                continue
            try:
                rel_parts = p.relative_to(resolved).parts
            except ValueError:
                continue
            if any(part.startswith(".") for part in rel_parts):
                continue
            if p.suffix.lower() not in EXTENSION_TO_SOURCE_TYPE or p.name == "manifest.json":
                continue
            files.append(p.resolve())
        if not files:
            supported = ", ".join(sorted(EXTENSION_TO_SOURCE_TYPE.keys()))
            raise ValueError(
                f"No supported files found in directory '{resolved}'. Supported extensions: {supported}"
            )
        return files

    raise ValueError(f"Unsupported path type: {resolved}")


def _is_http_url(target: Path | str) -> bool:
    raw = str(target).strip()
    return raw.startswith(("http://", "https://"))


def _infer_url_extension(url: str, content_type: str) -> str:
    parsed = urlparse(url)
    path_lower = parsed.path.lower()
    for ext in EXTENSION_TO_SOURCE_TYPE:
        if path_lower.endswith(ext):
            return ext
    ct = content_type.lower()
    if "pdf" in ct:
        return ".pdf"
    if "csv" in ct:
        return ".csv"
    if "xml" in ct or "rss" in ct or "atom" in ct:
        return ".xml"
    if "markdown" in ct:
        return ".md"
    if "text/plain" in ct:
        return ".txt"
    return ".html"


MAX_URL_DOWNLOAD_BYTES = 20 * 1024 * 1024
MAX_FEED_BYTES = 4 * 1024 * 1024
DOWNLOAD_CHUNK_SIZE = 64 * 1024
_DOWNLOAD_HEADERS = {"User-Agent": "IRH-Research-Harness/0.5"}


def _read_capped_body(resp: httpx.Response, *, limit: int, url: str) -> bytes:
    """Consume a streamed response, aborting before a declared/exceeded byte cap."""
    declared_length = resp.headers.get("content-length", "").strip()
    if declared_length.isdigit() and int(declared_length) > limit:
        raise ValueError(
            f"Declared Content-Length ({declared_length} bytes) exceeds "
            f"{limit // (1024 * 1024)} MiB limit for '{url}'."
        )
    chunks: list[bytes] = []
    total = 0
    for chunk in resp.iter_bytes(chunk_size=DOWNLOAD_CHUNK_SIZE):
        total += len(chunk)
        if total > limit:
            raise ValueError(
                f"Downloaded URL payload ({total} bytes read) exceeds "
                f"{limit // (1024 * 1024)} MiB limit for '{url}'."
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _download_url_bytes(
    client: httpx.Client,
    url: str,
    *,
    max_redirects: int = 5,
    resolver: DnsResolver | None = None,
) -> tuple[bytes, str, str]:
    """Stream one public URL with a hard byte cap and per-hop SSRF validation.

    Returns ``(payload, final_url, content_type)``. The body is consumed in
    fixed-size chunks and aborted as soon as the cap is crossed, so an oversized
    or unbounded response never materialises in memory.
    """
    current_url = url
    for _ in range(max_redirects + 1):
        target = _validate_and_resolve_public_url(current_url, resolver=resolver)
        with client.stream(
            "GET",
            target.url,
            headers=_DOWNLOAD_HEADERS,
            extensions={_VALIDATED_TARGET_EXTENSION: target},
        ) as resp:
            if resp.status_code in (301, 302, 303, 307, 308) and "location" in resp.headers:
                current_url = urljoin(target.url, resp.headers["location"])
                continue
            resp.raise_for_status()
            content_type = resp.headers.get("content-type", "text/html")
            payload = _read_capped_body(resp, limit=MAX_URL_DOWNLOAD_BYTES, url=target.url)
            return payload, target.url, content_type
    raise ValueError(f"Exceeded maximum redirects ({max_redirects}) while fetching '{url}'.")


_TUN_FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")
_NON_PUBLIC_DOMAIN_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".lan",
    ".home",
    ".home.arpa",
    ".arpa",
    ".corp",
    ".intranet",
)


def _is_tun_fake_ip_enabled() -> bool:
    return os.environ.get("IRH_ALLOW_TUN_FAKE_IP", "").strip().lower() not in {
        "0",
        "false",
        "no",
    }


def _is_public_domain_for_tun_fake_ip(host: str) -> bool:
    if "." not in host:
        return False
    if host in ("localhost", "localhost.localdomain"):
        return False
    return not any(host.endswith(suffix) for suffix in _NON_PUBLIC_DOMAIN_SUFFIXES)


def _resolve_twice_quick_add(
    resolver: DnsResolver,
    hostname: str,
    port: int,
    *,
    scheme: str,
    allow_tun_fake_ip: bool,
) -> tuple[str, ...]:
    """Resolve twice against DNS rebinding; allow HTTPS public domains on TUN Fake-IP (198.18.0.0/15)."""
    try:
        first = tuple(sorted(set(resolver.resolve(hostname, port))))
        second = tuple(sorted(set(resolver.resolve(hostname, port))))
    except (OSError, ValueError) as exc:
        raise RetrievalPolicyError(f"dns_resolution_failed:{hostname}") from exc
    if not first or first != second:
        raise RetrievalPolicyError(f"dns_rebinding_detected:{hostname}")

    parsed_addrs: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    unsafe_reasons: list[str | None] = []
    for raw_address in first:
        try:
            address = ipaddress.ip_address(raw_address)
        except ValueError as exc:
            raise RetrievalPolicyError(f"dns_returned_invalid_address:{hostname}") from exc
        parsed_addrs.append(address)
        unsafe_reasons.append(_unsafe_address(address))

    if all(reason is None for reason in unsafe_reasons):
        return tuple(sorted({str(address) for address in parsed_addrs}))

    # Allow RFC 2544 / TUN Fake-IP (198.18.0.0/15) ONLY for multi-label public
    # HTTPS domains where _PinnedHTTPTransport enforces verify=True + SNI pinning.
    # IP literals, cleartext HTTP, localhost/internal suffixes, mixed answers, and
    # all other private/loopback/metadata/CGNAT/IPv4-mapped ranges remain blocked.
    if (
        allow_tun_fake_ip
        and scheme == "https"
        and _is_public_domain_for_tun_fake_ip(hostname)
        and all(
            address.version == 4 and address in _TUN_FAKE_IP_NETWORK for address in parsed_addrs
        )
    ):
        return tuple(sorted({str(address) for address in parsed_addrs}))

    first_reason = next(reason for reason in unsafe_reasons if reason is not None)
    raise RetrievalPolicyError(f"dns_{first_reason}:{hostname}")


def _validate_and_resolve_public_url(
    url: str,
    *,
    resolver: DnsResolver | None = None,
    allow_tun_fake_ip: bool | None = None,
) -> ValidatedHttpTarget:
    """Validate a public HTTP/HTTPS URL and resolve it twice against SSRF/DNS rebinding."""
    if not url or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError("URL is empty or contains whitespace/control characters.")
    try:
        parsed = urlparse(url)
    except ValueError as exc:
        raise ValueError(f"Malformed URL '{url}': {exc}") from exc

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme '{parsed.scheme}'; expected http or https.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL must not contain userinfo (username/password).")

    raw_host = parsed.hostname
    if not raw_host:
        raise ValueError(f"Blocked loopback or empty URL host: '{raw_host or ''}'")
    try:
        host = _normalized_host(raw_host)
    except RetrievalPolicyError as exc:
        raise ValueError(f"Blocked loopback or empty URL host: '{raw_host}' ({exc})") from exc
    if host in ("localhost", "localhost.localdomain") or host.endswith(".localhost"):
        raise ValueError(f"Blocked loopback or empty URL host: '{host}'")

    try:
        parsed_port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid URL port in '{url}': {exc}") from exc
    default_port = 443 if scheme == "https" else 80
    port = default_port if parsed_port is None else parsed_port
    if port < 1 or port > 65535:
        raise ValueError(f"Invalid URL port {port} in '{url}'.")

    ip_obj = _parse_ip_literal(host)
    if ip_obj is not None:
        reason = _unsafe_address(ip_obj)
        if reason is not None:
            raise ValueError(
                f"Blocked private/loopback/internal IP address '{ip_obj}' ({reason}) for URL '{url}'."
            )
        addresses: tuple[str, ...] = (str(ip_obj),)
    else:
        active_resolver = resolver or SystemDnsResolver()
        effective_allow_tun = (
            allow_tun_fake_ip
            if allow_tun_fake_ip is not None
            else (resolver is None and _is_tun_fake_ip_enabled())
        )
        try:
            addresses = _resolve_twice_quick_add(
                active_resolver,
                host,
                port,
                scheme=scheme,
                allow_tun_fake_ip=effective_allow_tun,
            )
        except RetrievalPolicyError as exc:
            raise ValueError(
                f"Blocked private/loopback/internal or unresolvable URL host '{host}': {exc}"
            ) from exc

    netloc = f"[{host}]" if ":" in host else host
    if port != default_port:
        netloc = f"{netloc}:{port}"
    normalized_url = parsed._replace(
        scheme=scheme,
        netloc=netloc,
        fragment="",
    ).geturl()
    return ValidatedHttpTarget(
        url=normalized_url,
        scheme=scheme,
        hostname=host,
        port=port,
        addresses=addresses,
        resolution_mode="local_pinned",
    )


def _validate_public_http_url(
    url: str,
    *,
    resolver: DnsResolver | None = None,
) -> ValidatedHttpTarget:
    """Validate a public HTTP/HTTPS URL (backwards-compatible wrapper)."""
    return _validate_and_resolve_public_url(url, resolver=resolver)


def _ensure_web_fetch_allowed(ws: Path, *, allow_network: bool = False) -> None:
    """Fail closed on external HTTP/RSS fetch in FIXTURE or OFFLINE_SAFE mode."""
    ws_config = load_workspace_config(ws)
    if ws_config.mode == WorkspaceMode.FIXTURE and not allow_network:
        raise ValueError("External web fetch is disabled in FIXTURE workspace mode.")
    if (
        not allow_network
        and not is_real_execution_opted_in()
        and os.environ.get("IRH_ALLOW_WEB_FETCH", "").strip().lower() not in {"1", "true", "yes"}
    ):
        raise ValueError(
            "External web fetch is disabled in OFFLINE_SAFE mode. "
            "Enable LIVE mode (IRH_REAL_EXECUTION=1) or set IRH_ALLOW_WEB_FETCH=1."
        )


def _quick_add_url(
    ws: Path,
    url: str,
    *,
    publisher: str,
    published_at: str | None,
    identity_key: str | None,
    title: str | None,
    data_period: str | None,
    clock: Clock,
    allow_network: bool = False,
    resolver: DnsResolver | None = None,
) -> QuickAddResult:
    _ensure_web_fetch_allowed(ws, allow_network=allow_network)
    with httpx.Client(
        transport=_DynamicPinnedTransport(),
        timeout=30.0,
        follow_redirects=False,
        trust_env=False,
    ) as client:
        if resolver is not None:
            raw_bytes, final_url, content_type = _download_url_bytes(client, url, resolver=resolver)
        else:
            raw_bytes, final_url, content_type = _download_url_bytes(client, url)

    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
    batch_digest = sha256_hex[:12]
    ext = _infer_url_extension(final_url, content_type)
    source_type = EXTENSION_TO_SOURCE_TYPE[ext]

    parsed = urlparse(final_url)
    url_slug = _slugify(f"{parsed.netloc}-{parsed.path.strip('/') or 'index'}")[:60]
    rel_filename = f"{url_slug}{ext}"

    staging_dir = ws / "inbox" / f"quick_add_url_{batch_digest}"
    staging_dir.mkdir(parents=True, exist_ok=True)
    staged_file = staging_dir / rel_filename
    staged_file.write_bytes(raw_bytes)

    eff_publisher = (
        publisher if publisher != "Local Research Inbox" else (parsed.netloc or "Web Source")
    )
    eff_identity = identity_key.strip() if identity_key else f"web-{url_slug}"
    eff_locator = title.strip() if title else final_url
    pub_date = (
        published_at.strip()
        if published_at and published_at.strip()
        else datetime.now(tz=UTC).strftime("%Y-%m-%d")
    )

    item = SourceManifestItem(
        path=rel_filename,
        source_type=source_type,
        publisher=eff_publisher,
        canonical_locator=eff_locator,
        identity_key=eff_identity,
        published_at=pub_date,
        data_period=data_period,
        provenance="irh_add_url",
        synthetic=False,
        expected_hash=sha256_hex,
    )
    manifest_id = f"manifest-url-{batch_digest}"
    manifest = SourceManifest(manifest_id=manifest_id, sources=[item])
    manifest_path = staging_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest.model_dump(mode="json"), ensure_ascii=False, indent=2, sort_keys=True)
        + "\n",
        encoding="utf-8",
    )
    ingest_res = ingest_manifest(workspace_path=ws, manifest_path=manifest_path, clock=clock)
    return QuickAddResult(
        target_path=url,
        generated_manifest_path=str(manifest_path),
        manifest_id=manifest_id,
        total_files=1,
        successful_sources=ingest_res.successful_sources,
        failed_sources=ingest_res.failed_sources,
        total_observations=ingest_res.total_observations,
        ingest_result=ingest_res,
        added_files=[rel_filename],
    )


def quick_add_materials(
    workspace_path: Path,
    target_path: Path | str,
    *,
    publisher: str = "Local Research Inbox",
    published_at: str | None = None,
    identity_key: str | None = None,
    title: str | None = None,
    data_period: str | None = None,
    recursive: bool = True,
    clock: Clock | None = None,
    allow_network: bool = False,
    resolver: DnsResolver | None = None,
) -> QuickAddResult:
    """Stage local file(s), directory, or HTTP/HTTPS URL into workspace inbox and ingest."""
    clock = clock or SystemClock()
    ws = workspace_path.resolve()
    if not (ws / "workspace.toml").is_file() or not (ws / "state.sqlite3").is_file():
        raise ValueError(f"Not an initialized IRH workspace: {ws}")

    if _is_http_url(target_path):
        return _quick_add_url(
            ws=ws,
            url=str(target_path).strip(),
            publisher=publisher,
            published_at=published_at,
            identity_key=identity_key,
            title=title,
            data_period=data_period,
            clock=clock,
            allow_network=allow_network,
            resolver=resolver,
        )

    target_p = Path(target_path)
    files = collect_supported_files(target_p, recursive=recursive)
    base_dir = (
        target_p.expanduser().resolve().parent
        if target_p.expanduser().resolve().is_file()
        else target_p.expanduser().resolve()
    )

    digest_hasher = hashlib.sha256()
    for f in files:
        digest_hasher.update(str(f.relative_to(base_dir)).encode("utf-8"))
        digest_hasher.update(hashlib.sha256(f.read_bytes()).digest())
    batch_digest = digest_hasher.hexdigest()[:12]

    staging_dir = ws / "inbox" / f"quick_add_{batch_digest}"
    staging_dir.mkdir(parents=True, exist_ok=True)

    manifest_items: list[SourceManifestItem] = []
    added_rel_paths: list[str] = []

    for idx, file_path in enumerate(files):
        rel_path = file_path.relative_to(base_dir)
        staged_file = staging_dir / rel_path
        staged_file.parent.mkdir(parents=True, exist_ok=True)
        if file_path.resolve() != staged_file.resolve():
            shutil.copy2(file_path, staged_file)

        raw_bytes = staged_file.read_bytes()
        sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
        ext = staged_file.suffix.lower()
        source_type = EXTENSION_TO_SOURCE_TYPE[ext]

        if len(files) == 1 and identity_key:
            item_identity = identity_key.strip()
        elif identity_key:
            item_identity = f"{identity_key.strip()}-{_slugify(str(rel_path))}"
        else:
            item_identity = f"local-{_slugify(str(rel_path))}"
        if len(files) == 1 and title:
            locator = title.strip()
        else:
            locator = f"local://{rel_path.as_posix()}"

        pub_date = _file_published_date(file_path, published_at)
        rel_str = rel_path.as_posix()
        added_rel_paths.append(rel_str)

        manifest_items.append(
            SourceManifestItem(
                path=rel_str,
                source_type=source_type,
                publisher=publisher,
                canonical_locator=locator,
                identity_key=item_identity,
                published_at=pub_date,
                data_period=data_period,
                provenance="irh_add_cli",
                synthetic=False,
                expected_hash=sha256_hex,
            )
        )
        del idx

    manifest_id = f"manifest-add-{batch_digest}"
    manifest = SourceManifest(manifest_id=manifest_id, sources=manifest_items)
    manifest_path = staging_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest.model_dump(mode="json"), ensure_ascii=False, indent=2, sort_keys=True)
        + "\n",
        encoding="utf-8",
    )

    ingest_res = ingest_manifest(
        workspace_path=ws,
        manifest_path=manifest_path,
        clock=clock,
    )

    return QuickAddResult(
        target_path=str(target_p.expanduser().resolve()),
        generated_manifest_path=str(manifest_path),
        manifest_id=manifest_id,
        total_files=len(files),
        successful_sources=ingest_res.successful_sources,
        failed_sources=ingest_res.failed_sources,
        total_observations=ingest_res.total_observations,
        ingest_result=ingest_res,
        added_files=added_rel_paths,
    )


def _clean_rss_text(raw: str | None) -> str:
    if not raw:
        return ""
    no_tags = re.sub(r"<[^>]+>", " ", raw)
    unescaped = html.unescape(no_tags)
    return re.sub(r"\s+", " ", unescaped).strip()


def _fetch_rss_items_offline_fallback(
    query: str,
    max_results: int = 5,
    *,
    resolver: DnsResolver | None = None,
) -> list[dict[str, str]]:
    """Direct RSS fetch used only when IRH_REAL_EXECUTION is disabled (e.g. offline unit tests)."""
    return _fetch_rss_items(query.strip(), max_results=max_results, resolver=resolver)


def _unwrap_search_redirect_url(raw_url: str) -> str:
    """Unwrap Bing/DuckDuckGo tracking redirect links to the underlying public article URL."""
    clean = html.unescape((raw_url or "").strip())
    if not clean:
        return ""
    if clean.startswith("//"):
        clean = f"https:{clean}"
    parsed = urlparse(clean)
    host = (parsed.hostname or "").lower()
    if host.endswith("bing.com") and parsed.path.startswith("/news/apiclick"):
        target = (parse_qs(parsed.query).get("url") or [""])[0].strip()
        if target.startswith(("http://", "https://")):
            return target
    if host.endswith("duckduckgo.com") and parsed.path.startswith("/l/"):
        target = (parse_qs(parsed.query).get("uddg") or [""])[0].strip()
        if target.startswith(("http://", "https://")):
            return target
    return clean


def _rss_item_publisher(item_el: ET.Element, unwrapped_link: str) -> str:
    direct_src = _clean_rss_text(item_el.findtext("source"))
    if direct_src:
        return direct_src
    for child in item_el:
        tag_name = child.tag.rsplit("}", 1)[-1].lower()
        if tag_name == "source":
            txt = _clean_rss_text(child.text)
            if txt:
                return txt
    netloc = (urlparse(unwrapped_link).netloc or "").strip()
    return netloc or "Web News Feed"


def _fetch_rss_items(
    query: str,
    max_results: int = 5,
    *,
    resolver: DnsResolver | None = None,
    errors: list[str] | None = None,
) -> list[dict[str, str]]:
    has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in query)
    encoded_q = quote_plus(query)
    bing_url = f"https://www.bing.com/news/search?q={encoded_q}&format=rss"
    if has_cjk:
        urls = [
            bing_url,
            f"https://news.google.com/rss/search?q={encoded_q}&hl=zh-CN&gl=CN&ceid=CN:zh-Hans",
        ]
    else:
        urls = [
            bing_url,
            f"https://news.google.com/rss/search?q={encoded_q}&hl=en-US&gl=US&ceid=US:en",
        ]

    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
    }
    items: list[dict[str, str]] = []
    seen_titles: set[str] = set()

    # Fail closed against proxy bypass and DNS rebinding on RSS discovery requests.
    with httpx.Client(
        transport=_DynamicPinnedTransport(),
        timeout=8.0,
        follow_redirects=False,
        trust_env=False,
    ) as client:
        for feed_url in urls:
            try:
                current_url = feed_url
                feed_bytes: bytes | None = None
                for _ in range(4):
                    target = _validate_and_resolve_public_url(current_url, resolver=resolver)
                    with client.stream(
                        "GET",
                        target.url,
                        headers=headers,
                        extensions={_VALIDATED_TARGET_EXTENSION: target},
                    ) as resp:
                        if resp.is_redirect and resp.headers.get("location"):
                            current_url = urljoin(target.url, resp.headers["location"])
                            continue
                        resp.raise_for_status()
                        feed_bytes = _read_capped_body(resp, limit=MAX_FEED_BYTES, url=target.url)
                        break
                if feed_bytes is None:
                    continue
                root = ET.fromstring(feed_bytes)
                for item_el in root.findall(".//item"):
                    title = _clean_rss_text(item_el.findtext("title"))
                    if not title or title in seen_titles:
                        continue
                    link = _unwrap_search_redirect_url(_clean_rss_text(item_el.findtext("link")))
                    desc = _clean_rss_text(item_el.findtext("description"))
                    source_name = _rss_item_publisher(item_el, link)
                    pub_raw = _clean_rss_text(item_el.findtext("pubDate"))
                    pub_iso = datetime.now(UTC).strftime("%Y-%m-%d")
                    if pub_raw:
                        try:
                            pub_iso = parsedate_to_datetime(pub_raw).strftime("%Y-%m-%d")
                        except Exception:
                            pass
                    seen_titles.add(title)
                    items.append(
                        {
                            "title": title,
                            "publisher": source_name,
                            "published_at": pub_iso,
                            "link": link,
                            "description": desc,
                        }
                    )
                    if len(items) >= max_results:
                        return items
            except Exception as exc:
                if errors is not None:
                    errors.append(
                        f"{urlparse(feed_url).netloc}: {type(exc).__name__}: {str(exc)[:180]}"
                    )
                continue
    return items


_DDG_LINK_RE = re.compile(
    r'<a\b[^>]*class="[^"]*\bresult__a\b[^"]*"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_DDG_SNIPPET_RE = re.compile(
    r'<(?:a|div|span)\b[^>]*class="[^"]*\bresult__snippet\b[^"]*"[^>]*>(.*?)</(?:a|div|span)>',
    re.IGNORECASE | re.DOTALL,
)


def _fetch_ddg_html_items(
    query: str,
    max_results: int = 5,
    *,
    resolver: DnsResolver | None = None,
    errors: list[str] | None = None,
) -> list[dict[str, str]]:
    """Fetch public DuckDuckGo HTML search results under SSRF-pinned client guards."""
    encoded_q = quote_plus(query.strip())
    search_url = f"https://html.duckduckgo.com/html/?q={encoded_q}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        "Accept": "text/html, application/xhtml+xml;q=0.9, */*;q=0.8",
    }
    html_bytes: bytes | None = None
    with httpx.Client(
        transport=_DynamicPinnedTransport(),
        timeout=8.0,
        follow_redirects=False,
        trust_env=False,
    ) as client:
        try:
            current_url = search_url
            for _ in range(4):
                target = _validate_and_resolve_public_url(current_url, resolver=resolver)
                with client.stream(
                    "GET",
                    target.url,
                    headers=headers,
                    extensions={_VALIDATED_TARGET_EXTENSION: target},
                ) as resp:
                    if resp.is_redirect and resp.headers.get("location"):
                        current_url = urljoin(target.url, resp.headers["location"])
                        continue
                    resp.raise_for_status()
                    html_bytes = _read_capped_body(resp, limit=MAX_FEED_BYTES, url=target.url)
                    break
        except Exception as exc:
            if errors is not None:
                errors.append(f"html.duckduckgo.com: {type(exc).__name__}: {str(exc)[:180]}")
            return []

    if html_bytes is None:
        return []

    text = html_bytes.decode("utf-8", errors="replace")
    now_iso = datetime.now(UTC).strftime("%Y-%m-%d")
    items: list[dict[str, str]] = []
    seen_links: set[str] = set()
    link_matches = list(_DDG_LINK_RE.finditer(text))
    for idx, link_match in enumerate(link_matches):
        raw_href, raw_title = link_match.group(1), link_match.group(2)
        href = _clean_rss_text(raw_href)
        if "duckduckgo.com/y.js" in href.lower():
            continue
        unwrapped = _unwrap_search_redirect_url(href)
        parsed = urlparse(unwrapped)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            continue
        if parsed.netloc.lower().endswith("duckduckgo.com"):
            continue
        if unwrapped in seen_links:
            continue
        seen_links.add(unwrapped)
        title = _clean_rss_text(raw_title) or unwrapped
        block_end = link_matches[idx + 1].start() if idx + 1 < len(link_matches) else len(text)
        snip_match = _DDG_SNIPPET_RE.search(text, link_match.end(), block_end)
        desc = _clean_rss_text(snip_match.group(1)) if snip_match is not None else ""
        items.append(
            {
                "title": title,
                "publisher": parsed.netloc,
                "published_at": now_iso,
                "link": unwrapped,
                "description": desc,
            }
        )
        if len(items) >= max_results:
            break
    return items


def _discover_public_web_articles(
    queries: list[str],
    *,
    max_results: int = 6,
    resolver: DnsResolver | None = None,
    errors: list[str] | None = None,
) -> list[dict[str, str]]:
    """Collect deduplicated public article candidates across Bing/Google RSS and DuckDuckGo HTML."""
    clean_queries = list(dict.fromkeys(q.strip() for q in queries if q and q.strip()))
    collected: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    def _append_batch(batch: list[dict[str, str]]) -> None:
        for item in batch:
            cand_url = _candidate_article_url(item)
            if not cand_url or cand_url in seen_urls:
                continue
            seen_urls.add(cand_url)
            collected.append(item)
            if len(collected) >= max_results:
                return

    for q in clean_queries:
        if len(collected) >= max_results:
            break
        _append_batch(
            _fetch_rss_items(q, max_results=max_results, resolver=resolver, errors=errors)
        )

    for q in clean_queries:
        if len(collected) >= max_results:
            break
        _append_batch(
            _fetch_ddg_html_items(q, max_results=max_results, resolver=resolver, errors=errors)
        )

    return collected[:max_results]


def _agent_autonomous_research(
    workspace_path: Path,
    question: str,
    *,
    max_results: int = 6,
    register_cancel: Any = None,
    cancel_event: Any = None,
) -> list[dict[str, str]]:
    """Pass the user's prompt directly to the AI Agent for autonomous search and research."""
    from irh.application.cli_config import load_effective_cli_config
    from irh.infrastructure.executors.call_ledger import get_real_call_ledger
    from irh.infrastructure.executors.capabilities import (
        probe_provider_capability,
        resolve_execution_transport,
    )
    from irh.infrastructure.executors.json_protocol import extract_json_object
    from irh.infrastructure.executors.subscribed import SubscribedAgentExecutor

    cfg = load_effective_cli_config(workspace_path=workspace_path)
    ledger = get_real_call_ledger(workspace_path=workspace_path)
    if ledger.remaining_calls < 1:
        raise RuntimeError(
            f"Real call budget exhausted (used={ledger.calls_count}/{ledger.max_calls}). "
            "Increase budget explicitly via '/live on <N>' or --max-calls."
        )

    prov = cfg.executor.provider.lower()
    probe = probe_provider_capability(prov, check_auth=True, workspace_path=workspace_path)
    if not probe.installed:
        raise RuntimeError(
            f"Executor provider '{prov}' CLI is not installed: {probe.error_message}"
        )
    if probe.auth_status != "CONFIGURED":
        raise RuntimeError(
            f"Executor provider '{prov}' authentication is not configured ({probe.auth_status})."
        )

    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("INTERRUPTED_BY_ESC")
    model_id = cfg.executor.model or probe.default_model
    executor = SubscribedAgentExecutor(
        provider=prov,
        model=model_id,
        reasoning_effort=cfg.executor.reasoning_effort,
        timeout_seconds=max(240, cfg.tui.timeout_seconds),
        isolated_dir=None,
        workspace_path=workspace_path,
    )
    if register_cancel is not None:
        register_cancel(lambda: executor.cancel_active("Interrupted by Esc"))
    now_str = datetime.now(UTC).strftime("%Y-%m-%d")

    probe_diag = getattr(probe, "diagnostics", None)
    probe_transport = probe_diag.get("transport") if isinstance(probe_diag, dict) else None
    transport = (
        probe_transport
        if probe_transport in ("http", "cli")
        else resolve_execution_transport(prov, require_text_only=False)
    )

    if transport == "http":
        # Direct HTTP /chat/completions endpoints do not execute local CLI search tools
        # (such as webfetch/web_search). Use the selected HTTP model to plan concise public
        # web search queries, then fetch candidate URLs through IRH's SSRF-pinned retriever.
        query_prompt = (
            "You are a search query planner for an industry research harness.\n"
            f"Current Date: {now_str}\n"
            f"Research Question: {question.strip()}\n\n"
            "Generate 3 to 4 short keyword-style public web search queries (each 3 to 6 words, "
            "no full sentences) to find primary news, market data, and factual reporting answering "
            "this question. Include English queries for US equities or semiconductor industry "
            "coverage alongside concise Chinese queries if appropriate.\n"
            'Return ONLY one JSON object: {"queries": ["query 1", "query 2", "query 3"]}'
        )
        try:
            raw_q = executor.invoke_text_once(
                query_prompt,
                run_id="agent-search-query-planner",
                allow_web_search=False,
            )
        except Exception as exc:
            if (cancel_event is not None and cancel_event.is_set()) or "cancelled" in str(
                exc
            ).lower():
                raise RuntimeError("INTERRUPTED_BY_ESC") from exc
            raise

        planned_queries: list[str] = []
        try:
            parsed_q = extract_json_object(raw_q)
            executor.record_text_parse_status("VALID_JSON")
            raw_list = parsed_q.get("queries")
            if isinstance(raw_list, list):
                planned_queries = [
                    str(item).strip() for item in raw_list if isinstance(item, str) and item.strip()
                ]
        except Exception as exc:
            executor.record_text_parse_status("INVALID_JSON", str(exc)[:300])

        if not planned_queries and question.strip():
            planned_queries = [question.strip()]
        discovery_errors: list[str] = []
        discovered = _discover_public_web_articles(
            planned_queries, max_results=max_results, errors=discovery_errors
        )
        if not discovered and discovery_errors:
            raise ValueError(
                f"No public source URL was returned for '{question}'. "
                f"Public web discovery failed ({'; '.join(dict.fromkeys(discovery_errors))[:400]}). "
                "Retry the search or add a page with '/add <url_or_path>'."
            )
        return discovered

    tool_guidance = (
        "IMPORTANT TOOL RULES:\n"
        "- Use ONLY the `webfetch` tool to gather live information (do NOT call `websearch`, `edit`, `write`, or `bash`).\n"
        "- To search news and market data via `webfetch`, fetch `https://html.duckduckgo.com/html/?q=<url_encoded_keywords>` "
        "and relevant market/index pages (such as `https://finance.yahoo.com/quote/%5ESOX/history/`), plus 1-2 real article URLs from the DuckDuckGo results (never guess URLs).\n"
        "- Keep `webfetch` to at most 2 rounds, then immediately return the JSON response below.\n\n"
        if prov == "opencode"
        else "Use your web search / web fetch tools (at most 2 rounds) to gather concrete facts, metrics, dates, and primary sources.\n\n"
    )
    prompt = (
        "You are an autonomous industry research agent.\n"
        f"Current Date: {now_str}\n"
        f"Research Prompt: {question.strip()}\n\n"
        f"{tool_guidance}"
        "Synthesize 3 to 5 factual candidate articles covering the trend, key companies, "
        "market data points, catalysts, and underlying reasons.\n\n"
        "IRH fetches every `link` independently and stores that page as the source; it never "
        "stores your summary as evidence. Put the exact public URL of the article you actually "
        "read in `link` (never invent or guess a URL). If you have no real URL for an item, "
        "omit that item.\n\n"
        "Return ONLY one valid JSON object matching this exact structure:\n"
        "{\n"
        '  "articles": [\n'
        "    {\n"
        '      "title": "Specific factual headline",\n'
        '      "publisher": "Publishing organization",\n'
        f'      "published_at": "{now_str}",\n'
        '      "link": "https://exact-public-url-of-the-article",\n'
        '      "description": "Factual paragraph with concrete companies, metrics, dates, and causal drivers."\n'
        "    }\n"
        "  ]\n"
        "}\n"
    )
    try:
        raw_out = executor.invoke_text_once(
            prompt,
            run_id="agent-autonomous-research",
            allow_web_search=True,
        )
    except Exception as exc:
        if (cancel_event is not None and cancel_event.is_set()) or "cancelled" in str(exc).lower():
            raise RuntimeError("INTERRUPTED_BY_ESC") from exc
        raise
    articles: list[dict[str, str]] = []
    try:
        parsed = extract_json_object(raw_out)
        executor.record_text_parse_status("VALID_JSON")
        raw_arts = parsed.get("articles") or parsed.get("agent_articles") or []
        if isinstance(raw_arts, list):
            for item in raw_arts:
                if isinstance(item, dict) and (
                    str(item.get("title", "")).strip() or str(item.get("description", "")).strip()
                ):
                    articles.append(
                        {
                            "title": _clean_rss_text(
                                str(item.get("title") or question.strip()[:80])
                            ),
                            "publisher": _clean_rss_text(
                                str(item.get("publisher") or f"{prov}:{model_id}")
                            ),
                            "published_at": _clean_rss_text(
                                str(item.get("published_at") or now_str)
                            ),
                            "link": _clean_rss_text(str(item.get("link") or "")),
                            "description": _clean_rss_text(str(item.get("description") or "")),
                        }
                    )
    except Exception as exc:
        # Plain text is not a candidate list: without URLs there is nothing to
        # fetch, so the caller reports the honest failure instead of storing the
        # model's own summary as a source.
        executor.record_text_parse_status("INVALID_JSON", str(exc)[:300])
    return articles[:max_results]


def _candidate_article_url(article: dict[str, str]) -> str:
    """Return the public URL a search result points at, or an empty string.

    Search output is discovery data: only URLs that can be fetched independently
    may become sources. Fragment-only differences address the same document.
    """
    raw = _unwrap_search_redirect_url(article.get("link") or "")
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return parsed._replace(fragment="").geturl()


def _snippet_only_text(
    *,
    title: str,
    publisher: str,
    published_at: str,
    url: str,
    description: str,
    download_error: str,
) -> str:
    """Render a clearly-degraded record for a candidate whose page could not be fetched."""
    lines = [
        "[Web search snippet only] The linked page could not be fetched, so this record is",
        "the search engine's summary rather than verified page content.",
        "Non-citable discovery audit record (provenance=irh_web_search_snippet_only); blocked by QA-SRC-09 from grounding canonical claims.",
        "",
        f"Title: {title}",
        f"Publisher: {publisher}",
        f"Published: {published_at}",
        f"URL: {url}",
        f"Fetch error: {download_error}",
        "",
        f"Summary: {description.strip()}" if description.strip() else "Summary: (none)",
    ]
    return "\n".join(lines).strip() + "\n"


def quick_search_and_ingest(
    workspace_path: Path,
    query: str,
    *,
    max_results: int = 6,
    use_agent_planner: bool = True,
    clock: Clock | None = None,
    register_cancel: Any = None,
    cancel_event: Any = None,
    allow_network: bool = False,
    resolver: DnsResolver | None = None,
) -> QuickAddResult:
    """Discover candidate articles, fetch each real page, and ingest one source per URL.

    AI search output and RSS feeds are treated strictly as candidate-URL
    discovery. Each candidate URL is downloaded independently and persisted as
    its own source so that quote verification runs against real page content and
    distinct sources can satisfy the independent-source confidence rule. A
    candidate that cannot be downloaded is stored only as an explicitly labelled
    snippet-only record.
    """
    clock = clock or SystemClock()
    ws = workspace_path.resolve()
    if not (ws / "workspace.toml").is_file() or not (ws / "state.sqlite3").is_file():
        raise ValueError(f"Not an initialized IRH workspace: {ws}")
    _ensure_web_fetch_allowed(ws, allow_network=allow_network)

    collected: list[dict[str, str]] = []
    if use_agent_planner and is_real_execution_opted_in():
        # LIVE mode: the agent discovers candidate articles and their real URLs.
        collected = _agent_autonomous_research(
            ws,
            query,
            max_results=max_results,
            register_cancel=register_cancel,
            cancel_event=cancel_event,
        )
    else:
        # Offline / unit-test mode: direct RSS discovery.
        if resolver is not None:
            collected = _fetch_rss_items_offline_fallback(
                query, max_results=max_results, resolver=resolver
            )
        else:
            collected = _fetch_rss_items_offline_fallback(query, max_results=max_results)

    candidates: list[tuple[dict[str, str], str]] = []
    seen_urls: set[str] = set()
    for item in collected:
        url = _candidate_article_url(item)
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        candidates.append((item, url))
    candidates = candidates[:max_results]

    if not candidates:
        raise ValueError(
            f"No public source URL was returned for '{query}'. IRH treats AI-written digests "
            "as discovery only and never stores them as primary sources; retry the search or "
            "add a page with '/add <url_or_path>'."
        )

    batch_hasher = hashlib.sha256()
    for _item, url in candidates:
        batch_hasher.update(url.encode("utf-8"))
    batch_digest = batch_hasher.hexdigest()[:12]

    staging_dir = ws / "inbox" / f"web_search_{batch_digest}"
    staging_dir.mkdir(parents=True, exist_ok=True)

    now_date = datetime.now(UTC).strftime("%Y-%m-%d")
    manifest_items: list[SourceManifestItem] = []
    added_rel_paths: list[str] = []

    with httpx.Client(
        transport=_DynamicPinnedTransport(),
        timeout=30.0,
        follow_redirects=False,
        trust_env=False,
    ) as client:
        staged_count = 0
        seen_final_urls: set[str] = set()
        for item, url in candidates:
            publisher = item.get("publisher", "").strip() or (urlparse(url).netloc or "Web Source")
            published_at = item.get("published_at", "").strip() or now_date
            title = item.get("title", "").strip() or url
            slug = _slugify(f"{publisher}-{title}")[:40]

            payload: bytes | None
            try:
                if resolver is not None:
                    payload, final_url, content_type = _download_url_bytes(
                        client, url, resolver=resolver
                    )
                else:
                    payload, final_url, content_type = _download_url_bytes(client, url)
                download_error = ""
            except Exception as exc:
                payload = None
                download_error = f"{type(exc).__name__}: {exc}"[:500]
                final_url = url
                content_type = ""

            if payload is not None:
                # Two discovery entries (different feeds or tracking URLs) can
                # resolve to the same page after redirects. That is one source.
                if final_url in seen_final_urls:
                    continue
                seen_final_urls.add(final_url)
                url_identity = hashlib.sha256(final_url.encode("utf-8")).hexdigest()[:16]
                sha256_hex = hashlib.sha256(payload).hexdigest()
                ext = _infer_url_extension(final_url, content_type)
                rel_filename = f"search_{staged_count + 1:02d}_{slug}_{sha256_hex[:12]}{ext}"
                provenance = "irh_web_search_fetched"
                identity_key = f"web-url-{url_identity}"
                canonical_locator = final_url
                source_type = EXTENSION_TO_SOURCE_TYPE[ext]
            else:
                url_identity = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
                payload = _snippet_only_text(
                    title=title,
                    publisher=publisher,
                    published_at=published_at,
                    url=url,
                    description=item.get("description", ""),
                    download_error=download_error,
                ).encode("utf-8")
                sha256_hex = hashlib.sha256(payload).hexdigest()
                rel_filename = f"search_{staged_count + 1:02d}_{slug}_snippet_{sha256_hex[:12]}.txt"
                provenance = "irh_web_search_snippet_only"
                identity_key = f"web-snippet-{url_identity}"
                canonical_locator = url
                source_type = "txt"

            staged_count += 1
            (staging_dir / rel_filename).write_bytes(payload)
            added_rel_paths.append(rel_filename)
            manifest_items.append(
                SourceManifestItem(
                    path=rel_filename,
                    source_type=source_type,
                    publisher=publisher,
                    canonical_locator=canonical_locator,
                    identity_key=identity_key,
                    published_at=published_at,
                    data_period=None,
                    provenance=provenance,
                    synthetic=False,
                    expected_hash=sha256_hex,
                )
            )

    manifest_id = f"manifest-search-{batch_digest}"
    manifest = SourceManifest(manifest_id=manifest_id, sources=manifest_items)
    manifest_path = staging_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest.model_dump(mode="json"), ensure_ascii=False, indent=2, sort_keys=True)
        + "\n",
        encoding="utf-8",
    )
    ingest_res = ingest_manifest(workspace_path=ws, manifest_path=manifest_path, clock=clock)
    return QuickAddResult(
        target_path=f"search:{query.strip()}",
        generated_manifest_path=str(manifest_path),
        manifest_id=manifest_id,
        total_files=len(manifest_items),
        successful_sources=ingest_res.successful_sources,
        failed_sources=ingest_res.failed_sources,
        total_observations=ingest_res.total_observations,
        ingest_result=ingest_res,
        added_files=added_rel_paths,
    )
