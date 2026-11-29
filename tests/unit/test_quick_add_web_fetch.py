"""Web search ingestion and streamed download tests (roadmap P0-1/P0-2)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from irh.application import quick_add
from irh.application.quick_add import (
    DOWNLOAD_CHUNK_SIZE,
    MAX_URL_DOWNLOAD_BYTES,
    _download_url_bytes,
    quick_search_and_ingest,
)
from irh.application.workspace import init_workspace
from irh.domain.common import WorkspaceMode
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import SourceModel, SourceSnapshotModel
from irh.infrastructure.retrieval.http import (
    _VALIDATED_TARGET_EXTENSION,
    FixtureDnsResolver,
    _DynamicPinnedTransport,
)
from irh.ports.retrieval import ValidatedHttpTarget

_PUBLIC_RESOLVER = FixtureDnsResolver(
    {
        "example.com": ("93.184.216.34",),
        "public.example.com": ("93.184.216.35",),
        "news.google.com": ("142.250.80.14",),
        "www.bing.com": ("204.79.197.200",),
    }
)


def _articles(count: int = 3) -> list[dict[str, str]]:
    return [
        {
            "title": f"Story {index}",
            "publisher": f"Publisher {index}",
            "published_at": "2026-10-18",
            "link": f"https://example.com/news/story-{index}?utm=feed",
            "description": f"Summary {index}",
        }
        for index in range(count)
    ]


def _snapshots(ws: Path) -> tuple[list[SourceModel], list[SourceSnapshotModel]]:
    engine = create_sqlite_engine(ws / "state.sqlite3")
    factory = get_session_factory(engine)
    try:
        with factory() as session:
            sources = list(session.execute(select(SourceModel)).scalars().all())
            snapshots = list(session.execute(select(SourceSnapshotModel)).scalars().all())
    finally:
        engine.dispose()
    return sources, snapshots


def test_download_url_bytes_streams_and_aborts_at_the_byte_cap() -> None:
    chunk = b"x" * DOWNLOAD_CHUNK_SIZE
    consumed = {"chunks": 0, "bytes": 0}

    def _body() -> Any:
        for _ in range(1_000):  # 64 MiB available, far beyond the 20 MiB cap
            consumed["chunks"] += 1
            consumed["bytes"] += len(chunk)
            yield chunk

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/pdf"},
            content=_body(),
            request=request,
        )

    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        with pytest.raises(ValueError, match="20 MiB"):
            _download_url_bytes(client, "https://example.com/huge.pdf", resolver=_PUBLIC_RESOLVER)

    assert consumed["chunks"] < 1_000
    assert consumed["bytes"] <= MAX_URL_DOWNLOAD_BYTES + DOWNLOAD_CHUNK_SIZE


def test_download_url_bytes_returns_streamed_payload_and_content_type() -> None:
    body = b"<html><body>release schedule</body></html>"
    seen_targets: list[Any] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_targets.append(request.extensions.get(_VALIDATED_TARGET_EXTENSION))
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            content=body,
            request=request,
        )

    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        payload, final_url, content_type = _download_url_bytes(
            client, "https://example.com/report", resolver=_PUBLIC_RESOLVER
        )

    assert payload == body
    assert final_url == "https://example.com/report"
    assert content_type.startswith("text/html")
    assert len(seen_targets) == 1
    assert isinstance(seen_targets[0], ValidatedHttpTarget)
    assert seen_targets[0].addresses == ("93.184.216.34",)


def test_quick_search_ingests_each_candidate_url_as_its_own_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws, mode=WorkspaceMode.OFFLINE)
    monkeypatch.setattr(
        quick_add,
        "_fetch_rss_items_offline_fallback",
        lambda query, max_results=5, **kwargs: _articles(3),
    )

    def _download(client: httpx.Client, url: str, **kwargs: Any) -> tuple[bytes, str, str]:
        body = f"<html><body><p>Unique page body for {url}</p></body></html>".encode()
        return body, url, "text/html; charset=utf-8"

    monkeypatch.setattr(quick_add, "_download_url_bytes", _download)

    result = quick_search_and_ingest(ws, "memory pricing outlook", allow_network=True)

    assert result.total_files == 3
    assert result.successful_sources == 3
    assert len(set(result.added_files)) == 3
    assert result.target_path == "search:memory pricing outlook"

    sources, snapshots = _snapshots(ws)
    assert len(sources) == 3
    assert len({source.source_id for source in sources}) == 3
    assert len({snapshot.snapshot_id for snapshot in snapshots}) == 3
    assert {snapshot.provenance for snapshot in snapshots} == {"irh_web_search_fetched"}
    # Each snapshot belongs to a different source, so QA-DIF-02 can see two
    # genuinely independent sources instead of one merged digest.
    assert {snapshot.source_id for snapshot in snapshots} == {
        source.source_id for source in sources
    }


def test_quick_search_downgrades_only_the_unfetchable_candidate_to_snippet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws, mode=WorkspaceMode.OFFLINE)
    articles = _articles(2)
    articles[1]["link"] = "https://blocked.example.com/news/story-1"
    monkeypatch.setattr(
        quick_add,
        "_fetch_rss_items_offline_fallback",
        lambda query, max_results=5, **kwargs: articles,
    )

    def _download(client: httpx.Client, url: str, **kwargs: Any) -> tuple[bytes, str, str]:
        if "blocked" in url:
            raise ValueError("HTTP 403 from anti-bot challenge")
        return b"<html><body><p>Fetched page</p></body></html>", url, "text/html"

    monkeypatch.setattr(quick_add, "_download_url_bytes", _download)

    result = quick_search_and_ingest(ws, "packaging capacity", allow_network=True)

    assert result.total_files == 2
    assert result.successful_sources == 2
    _sources, snapshots = _snapshots(ws)
    assert {snapshot.provenance for snapshot in snapshots} == {
        "irh_web_search_fetched",
        "irh_web_search_snippet_only",
    }
    snippet_file = next(Path(result.generated_manifest_path).parent.glob("*_snippet_*.txt"), None)
    assert snippet_file is not None
    snippet_text = snippet_file.read_text(encoding="utf-8")
    assert snippet_text.startswith("[Web search snippet only]")
    assert (
        "Non-citable discovery audit record (provenance=irh_web_search_snippet_only); "
        "blocked by QA-SRC-09 from grounding canonical claims."
    ) in snippet_text
    assert "HTTP 403 from anti-bot challenge" in snippet_text


def test_quick_search_rejects_undiscoverable_prompt_without_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws, mode=WorkspaceMode.OFFLINE)
    monkeypatch.setattr(
        quick_add,
        "_fetch_rss_items_offline_fallback",
        lambda query, max_results=5, **kwargs: [
            {
                "title": "Agent prose",
                "publisher": "Agent",
                "published_at": "2026-10-18",
                "link": "",
                "description": "A model-written summary with no source URL.",
            }
        ],
    )

    with pytest.raises(ValueError, match="No public source URL"):
        quick_search_and_ingest(ws, "unsourced prompt", allow_network=True)


def test_download_url_bytes_rejects_oversized_declared_content_length() -> None:
    consumed = {"chunks": 0}

    def _body() -> Any:
        for _ in range(100):
            consumed["chunks"] += 1
            yield b"x" * DOWNLOAD_CHUNK_SIZE

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={
                "content-type": "application/pdf",
                "content-length": str(MAX_URL_DOWNLOAD_BYTES + 1),
            },
            content=_body(),
            request=request,
        )

    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        with pytest.raises(ValueError, match="Declared Content-Length"):
            _download_url_bytes(
                client, "https://example.com/declared-huge.pdf", resolver=_PUBLIC_RESOLVER
            )

    assert consumed["chunks"] == 0


def test_quick_search_stages_one_source_when_candidates_share_a_final_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws, mode=WorkspaceMode.OFFLINE)
    monkeypatch.setattr(
        quick_add,
        "_fetch_rss_items_offline_fallback",
        lambda query, max_results=5, **kwargs: _articles(2),
    )

    def _download(client: httpx.Client, url: str, **kwargs: Any) -> tuple[bytes, str, str]:
        # Both discovery entries are carriers of the same page after redirect.
        return (
            b"<html><body><p>One canonical article</p></body></html>",
            ("https://publisher.example.com/canonical"),
            "text/html",
        )

    monkeypatch.setattr(quick_add, "_download_url_bytes", _download)

    result = quick_search_and_ingest(ws, "duplicate carriers", allow_network=True)

    assert result.total_files == 1
    _sources, snapshots = _snapshots(ws)
    assert len(snapshots) == 1
    assert snapshots[0].provenance == "irh_web_search_fetched"


def test_quick_search_honors_max_results_before_fetching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws, mode=WorkspaceMode.OFFLINE)
    monkeypatch.setattr(
        quick_add,
        "_fetch_rss_items_offline_fallback",
        lambda query, max_results=5, **kwargs: _articles(5),
    )
    fetched: list[str] = []

    def _download(client: httpx.Client, url: str, **kwargs: Any) -> tuple[bytes, str, str]:
        fetched.append(url)
        return f"<html><body><p>{url}</p></body></html>".encode(), url, "text/html"

    monkeypatch.setattr(quick_add, "_download_url_bytes", _download)

    result = quick_search_and_ingest(ws, "bounded discovery", max_results=2, allow_network=True)

    assert result.total_files == 2
    assert len(fetched) == 2


def test_fetch_rss_items_streams_and_parses_a_redirected_feed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rss = (
        b"<rss><channel><item><title>Streamed Story</title>"
        b"<link>https://example.com/news/streamed</link>"
        b"<description>Summary</description><pubDate>Sat, 18 Oct 2026 08:00:00 GMT</pubDate>"
        b"</item></channel></rss>"
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search":
            return httpx.Response(
                302,
                headers={"location": "https://example.com/feed.xml"},
                request=request,
            )
        return httpx.Response(
            200,
            headers={"content-type": "application/rss+xml"},
            content=rss,
            request=request,
        )

    real_client = httpx.Client
    observed_kwargs: list[dict[str, Any]] = []

    def _factory(*args: Any, **kwargs: Any) -> httpx.Client:
        observed_kwargs.append(dict(kwargs))
        kwargs["transport"] = httpx.MockTransport(_handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(quick_add.httpx, "Client", _factory)

    items = quick_add._fetch_rss_items("memory pricing", resolver=_PUBLIC_RESOLVER)

    assert [item["title"] for item in items] == ["Streamed Story"]
    assert items[0]["link"] == "https://example.com/news/streamed"
    assert len(observed_kwargs) == 1
    assert observed_kwargs[0]["trust_env"] is False
    assert observed_kwargs[0]["follow_redirects"] is False
    assert isinstance(observed_kwargs[0]["transport"], _DynamicPinnedTransport)


def test_fetch_rss_items_skips_an_oversized_declared_feed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _body() -> Any:
        for _ in range(100):
            yield b"x" * DOWNLOAD_CHUNK_SIZE

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={
                "content-type": "application/rss+xml",
                "content-length": str(quick_add.MAX_FEED_BYTES + 1),
            },
            content=_body(),
            request=request,
        )

    real_client = httpx.Client

    def _factory(*args: Any, **kwargs: Any) -> httpx.Client:
        kwargs["transport"] = httpx.MockTransport(_handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(quick_add.httpx, "Client", _factory)

    assert quick_add._fetch_rss_items("memory pricing", resolver=_PUBLIC_RESOLVER) == []


def test_quick_add_url_records_the_resolved_redirect_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws, mode=WorkspaceMode.OFFLINE)
    monkeypatch.setattr(
        quick_add,
        "_download_url_bytes",
        lambda client, url, **kwargs: (
            b"<html><body><p>Resolved report body</p></body></html>",
            "https://final.example.com/report.html",
            "text/html",
        ),
    )

    result = quick_add.quick_add_materials(
        ws, "https://short.example.com/r/abc", allow_network=True
    )

    manifest = json.loads(Path(result.generated_manifest_path).read_text(encoding="utf-8"))
    item = manifest["sources"][0]
    assert item["canonical_locator"] == "https://final.example.com/report.html"
    assert item["publisher"] == "final.example.com"
    assert item["identity_key"].startswith("web-final.example.com-report")
    assert result.target_path == "https://short.example.com/r/abc"


def test_download_url_bytes_rejects_redirect_to_loopback() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "public.example.com":
            return httpx.Response(
                302,
                headers={"location": "http://127.0.0.1:8080/secret"},
                request=request,
            )
        return httpx.Response(200, content=b"secret", request=request)

    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        with pytest.raises(ValueError, match="Blocked private/loopback"):
            _download_url_bytes(
                client, "https://public.example.com/report", resolver=_PUBLIC_RESOLVER
            )


def test_validate_and_resolve_public_url_fails_closed_on_dns_failure() -> None:
    empty_resolver = FixtureDnsResolver({})
    http_called = False

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_called
        http_called = True
        return httpx.Response(200, content=b"should never be reached", request=request)

    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        with pytest.raises(ValueError, match="unresolvable"):
            _download_url_bytes(
                client, "https://missing.example.com/report", resolver=empty_resolver
            )
    assert http_called is False


def test_validate_and_resolve_public_url_fails_closed_on_dns_rebinding() -> None:
    class _RebindingResolver:
        def __init__(self) -> None:
            self.count = 0

        def resolve(self, hostname: str, port: int) -> tuple[str, ...]:
            del hostname, port
            self.count += 1
            if self.count == 1:
                return ("93.184.216.34",)
            return ("127.0.0.1",)

    http_called = False

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_called
        http_called = True
        return httpx.Response(200, content=b"rebound", request=request)

    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        with pytest.raises(ValueError, match="dns_rebinding_detected"):
            _download_url_bytes(
                client, "https://rebind.example.com/report", resolver=_RebindingResolver()
            )
    assert http_called is False


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://100.64.0.1/internal",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::ffff:127.0.0.1]/admin",
        "http://localhost/admin",
        "http://localhost.localdomain/admin",
        "https://user:pass@example.com/secret",
        "ftp://example.com/file",
    ],
)
def test_validate_and_resolve_public_url_blocks_ssrf_targets(blocked_url: str) -> None:
    with pytest.raises(ValueError):
        quick_add._validate_and_resolve_public_url(blocked_url, resolver=_PUBLIC_RESOLVER)


def test_validate_and_resolve_public_url_blocks_unsafe_dns_answers() -> None:
    unsafe_resolver = FixtureDnsResolver(
        {
            "cgnat.example.com": ("100.64.0.1",),
            "meta.example.com": ("169.254.169.254",),
            "v4mapped.example.com": ("::ffff:127.0.0.1",),
        }
    )
    for host in ("cgnat.example.com", "meta.example.com", "v4mapped.example.com"):
        with pytest.raises(ValueError, match="Blocked private/loopback/internal"):
            quick_add._validate_and_resolve_public_url(
                f"https://{host}/data", resolver=unsafe_resolver
            )


def test_offline_and_fixture_modes_block_web_fetch_unless_opted_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("IRH_REAL_EXECUTION", raising=False)
    monkeypatch.delenv("IRH_ALLOW_WEB_FETCH", raising=False)

    fixture_ws = tmp_path / "fixture_ws"
    init_workspace(fixture_ws, mode=WorkspaceMode.FIXTURE)
    offline_ws = tmp_path / "offline_ws"
    init_workspace(offline_ws, mode=WorkspaceMode.OFFLINE)

    # Local file ingestion remains permitted in both FIXTURE and OFFLINE modes.
    note = tmp_path / "local.md"
    note.write_text("# Note\n\nHBM3E pricing note.\n", encoding="utf-8")
    assert quick_add.quick_add_materials(fixture_ws, note).successful_sources == 1
    assert quick_add.quick_add_materials(offline_ws, note).successful_sources == 1

    # FIXTURE mode blocks external URL/search even if env opt-ins are set.
    with pytest.raises(ValueError, match="FIXTURE workspace mode"):
        quick_add.quick_add_materials(fixture_ws, "https://example.com/doc.html")
    with pytest.raises(ValueError, match="FIXTURE workspace mode"):
        quick_search_and_ingest(fixture_ws, "memory pricing")

    monkeypatch.setenv("IRH_ALLOW_WEB_FETCH", "1")
    with pytest.raises(ValueError, match="FIXTURE workspace mode"):
        quick_add.quick_add_materials(fixture_ws, "https://example.com/doc.html")

    # OFFLINE_SAFE blocks without env opt-in, and allows when IRH_ALLOW_WEB_FETCH=1 or IRH_REAL_EXECUTION=1.
    monkeypatch.delenv("IRH_ALLOW_WEB_FETCH", raising=False)
    with pytest.raises(ValueError, match="OFFLINE_SAFE mode"):
        quick_add.quick_add_materials(offline_ws, "https://example.com/doc.html")
    with pytest.raises(ValueError, match="OFFLINE_SAFE mode"):
        quick_search_and_ingest(offline_ws, "memory pricing")

    monkeypatch.setenv("IRH_ALLOW_WEB_FETCH", "1")
    monkeypatch.setattr(
        quick_add,
        "_download_url_bytes",
        lambda client, url, **kwargs: (
            b"<html><body><p>Opted in web doc</p></body></html>",
            url,
            "text/html",
        ),
    )
    res = quick_add.quick_add_materials(offline_ws, "https://example.com/doc.html")
    assert res.successful_sources == 1


def test_agent_autonomous_research_never_inflates_budget_and_fails_on_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from irh.infrastructure.executors import capabilities as cap_mod
    from irh.infrastructure.executors import subscribed as sub_mod
    from irh.infrastructure.executors.call_ledger import get_real_call_ledger

    ws = tmp_path / "budget_ws"
    init_workspace(ws, mode=WorkspaceMode.OFFLINE)

    # Set max_calls=2 (< 4); _agent_autonomous_research must NOT auto-inflate max_calls.
    ledger = get_real_call_ledger(workspace_path=ws, max_calls=2)
    assert ledger.max_calls == 2
    assert ledger.remaining_calls == 2

    class _FakeProbe:
        installed = True
        auth_status = "CONFIGURED"
        default_model = "fake-model"
        error_message = ""

    class _FakeExecutor:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def cancel_active(self, reason: str) -> None:
            del reason

        def invoke_text_once(self, prompt: str, **kwargs: Any) -> str:
            del prompt, kwargs
            return json.dumps(
                {
                    "articles": [
                        {
                            "title": "HBM3E Supply",
                            "publisher": "Wire",
                            "published_at": "2026-10-18",
                            "link": "https://example.com/hbm3e",
                            "description": "Capacity expanded.",
                        }
                    ]
                }
            )

        def record_text_parse_status(self, status: str, err: str | None = None) -> None:
            del status, err

    monkeypatch.setattr(cap_mod, "probe_provider_capability", lambda *a, **kw: _FakeProbe())
    monkeypatch.setattr(sub_mod, "SubscribedAgentExecutor", _FakeExecutor)

    articles = quick_add._agent_autonomous_research(ws, "HBM3E supply")
    assert len(articles) == 1
    assert ledger.max_calls == 2  # Never auto-inflated from 2 to 4 or higher!

    # Now exhaust the ledger (remaining_calls == 0) and verify fail-closed error.
    ledger.acquire_call_slot(
        phase="RESEARCH", provider="opencode", model="fake-model", bypass_opt_in_check=True
    )
    ledger.acquire_call_slot(
        phase="RESEARCH", provider="opencode", model="fake-model", bypass_opt_in_check=True
    )
    assert ledger.remaining_calls == 0

    with pytest.raises(RuntimeError, match="Real call budget exhausted"):
        quick_add._agent_autonomous_research(ws, "HBM3E supply")


def test_unwrap_ddg_and_http_transport_query_planner_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from irh.infrastructure.executors import capabilities as cap_mod
    from irh.infrastructure.executors import subscribed as sub_mod
    from irh.infrastructure.executors.call_ledger import get_real_call_ledger

    # 1. Redirect unwrapping for Bing apiclick & DuckDuckGo /l/?uddg=
    bing_url = (
        "http://www.bing.com/news/apiclick.aspx?ref=FexRss&url="
        "https%3A%2F%2Fwww.reuters.com%2Ftechnology%2Fnvidia-story%2F&c=123"
    )
    assert (
        quick_add._unwrap_search_redirect_url(bing_url)
        == "https://www.reuters.com/technology/nvidia-story/"
    )
    ddg_url = (
        "//duckduckgo.com/l/?uddg=https%3A%2F%2Ffinance.yahoo.com%2Fnews%2Fsox-123.html&rut=abc"
    )
    assert (
        quick_add._unwrap_search_redirect_url(ddg_url)
        == "https://finance.yahoo.com/news/sox-123.html"
    )

    # 2. _fetch_ddg_html_items parses result anchors/snippets, unwraps uddg=, skips y.js ads, keeps SSRF flags
    ddg_html = (
        b"<html><body>"
        b'<a class="result__a" href="https://duckduckgo.com/y.js?ad_domain=bad.com">Ad</a>'
        b'<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fnvidia-1">Nvidia Story</a>'
        b'<a class="result__snippet" href="#">Jensen Huang CEO timeline summary.</a>'
        b"</body></html>"
    )

    ddg_resolver = FixtureDnsResolver({"html.duckduckgo.com": ("52.142.124.215",)})
    real_client = httpx.Client
    observed: list[dict[str, Any]] = []

    def _ddg_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            content=ddg_html,
            request=request,
        )

    def _client_factory(*args: Any, **kwargs: Any) -> httpx.Client:
        observed.append(dict(kwargs))
        kwargs["transport"] = httpx.MockTransport(_ddg_handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(quick_add.httpx, "Client", _client_factory)
    ddg_items = quick_add._fetch_ddg_html_items("Nvidia CEO", resolver=ddg_resolver)
    assert len(ddg_items) == 1
    assert ddg_items[0]["link"] == "https://example.com/nvidia-1"
    assert ddg_items[0]["title"] == "Nvidia Story"
    assert "Jensen Huang" in ddg_items[0]["description"]
    assert observed[0]["trust_env"] is False
    assert observed[0]["follow_redirects"] is False
    assert isinstance(observed[0]["transport"], _DynamicPinnedTransport)

    # 3. _agent_autonomous_research on HTTP transport omits webfetch instructions and plans queries cleanly
    ws = tmp_path / "http_search_ws"
    init_workspace(ws, mode=WorkspaceMode.OFFLINE)
    get_real_call_ledger(workspace_path=ws, max_calls=5)

    class _HttpProbe:
        installed = True
        auth_status = "CONFIGURED"
        default_model = "nvidia/nemotron-3.5-lightning-free"
        error_message = ""
        diagnostics = {"transport": "http"}

    seen_calls: list[dict[str, Any]] = []

    class _HttpExecutor:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def cancel_active(self, reason: str) -> None:
            del reason

        def invoke_text_once(self, prompt: str, **kwargs: Any) -> str:
            seen_calls.append({"prompt": prompt, **kwargs})
            return json.dumps(
                {"queries": ["Jensen Huang Nvidia CEO resignation", "SOX semiconductor trend"]}
            )

        def record_text_parse_status(self, status: str, err: str | None = None) -> None:
            del status, err

    discovered_queries: list[str] = []

    def _fake_discover(
        queries: list[str], *, max_results: int = 6, **_kw: Any
    ) -> list[dict[str, str]]:
        del max_results
        discovered_queries.extend(queries)
        return _articles(2)

    monkeypatch.setattr(cap_mod, "probe_provider_capability", lambda *a, **kw: _HttpProbe())
    monkeypatch.setattr(sub_mod, "SubscribedAgentExecutor", _HttpExecutor)
    monkeypatch.setattr(quick_add, "_discover_public_web_articles", _fake_discover)

    found = quick_add._agent_autonomous_research(ws, "分析英伟达CEO事件与美股半导体走向")
    assert len(found) == 2
    assert len(seen_calls) == 1
    assert seen_calls[0]["allow_web_search"] is False
    assert "webfetch" not in seen_calls[0]["prompt"].lower()
    assert discovered_queries == ["Jensen Huang Nvidia CEO resignation", "SOX semiconductor trend"]


def test_validate_and_resolve_public_url_tun_fake_ip_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tun_resolver = FixtureDnsResolver(
        {
            "www.bing.com": ("198.18.2.206",),
            "router.local": ("198.18.2.207",),
            "intranet": ("198.18.2.208",),
            "mixed.example.com": ("198.18.2.206", "127.0.0.1"),
            "priv.example.com": ("10.0.0.1",),
            "meta.example.com": ("169.254.169.254",),
            "cgnat.example.com": ("100.64.0.1",),
            "v4mapped.example.com": ("::ffff:127.0.0.1",),
        }
    )

    # 1. Public HTTPS domain resolving strictly to 198.18.0.0/15 succeeds when enabled
    target = quick_add._validate_and_resolve_public_url(
        "https://www.bing.com/news/search?q=nvidia",
        resolver=tun_resolver,
        allow_tun_fake_ip=True,
    )
    assert target.addresses == ("198.18.2.206",)
    assert target.resolution_mode == "local_pinned"

    # 2. Cleartext http://, IP literals, non-public domains, mixed & private answers stay blocked
    blocked_urls = [
        "http://www.bing.com/news/search?q=nvidia",
        "https://198.18.2.206/news",
        "https://router.local/status",
        "https://intranet/doc",
        "https://mixed.example.com/feed",
        "https://priv.example.com/feed",
        "https://meta.example.com/latest",
        "https://cgnat.example.com/feed",
        "https://v4mapped.example.com/feed",
    ]
    for blocked in blocked_urls:
        with pytest.raises(ValueError):
            quick_add._validate_and_resolve_public_url(
                blocked,
                resolver=tun_resolver,
                allow_tun_fake_ip=True,
            )

    # 3. Disabled via IRH_ALLOW_TUN_FAKE_IP=0 and default FixtureDnsResolver stay strict
    monkeypatch.setenv("IRH_ALLOW_TUN_FAKE_IP", "0")
    assert quick_add._is_tun_fake_ip_enabled() is False
    with pytest.raises(ValueError, match="Blocked private/loopback/internal"):
        quick_add._validate_and_resolve_public_url(
            "https://www.bing.com/news/search?q=nvidia",
            resolver=tun_resolver,
        )

    # 4. Discovery surfaces errors cleanly instead of silently swallowing them
    err_list: list[str] = []
    assert (
        quick_add._discover_public_web_articles(
            ["nvidia ceo"], resolver=FixtureDnsResolver({}), errors=err_list
        )
        == []
    )
    assert len(err_list) >= 3
    assert any("dns_resolution_failed" in entry for entry in err_list)
