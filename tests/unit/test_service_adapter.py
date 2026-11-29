"""Unit and integration tests for P3-2 FastAPI & Dify Custom Tool Service Adapter."""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

from irh.application.demo import run_multi_day_demo
from irh.application.ingest import ingest_manifest
from irh.application.planner import ContractPlanner
from irh.application.service_adapter import (
    IRHServiceAdapter,
    MiniASGIAdapterApp,
    build_dify_openapi_schema,
    create_fastapi_app,
)
from irh.application.workspace import init_workspace
from irh.contracts.canonical import ClaimType, ConfidenceLevel, LinkRelation
from irh.contracts.research import QuestionType
from irh.contracts.result import (
    Citation,
    Completeness,
    ExecutionUsage,
    ProposedClaim,
    ProposedEvidence,
    ProposedLink,
    ResultPackage,
)
from irh.domain.common import WorkspaceMode

REPO_ROOT = Path(__file__).resolve().parents[2]


def _run_coro(coro: Any) -> Any:
    """Drive an in-memory coroutine without creating an event-loop socketpair."""
    try:
        while True:
            coro.send(None)
    except StopIteration as exc:
        return exc.value
    finally:
        coro.close()


async def _asgi_request(
    app: MiniASGIAdapterApp,
    *,
    method: str,
    path: str,
    query_string: bytes = b"",
    headers: list[tuple[bytes, bytes]] | None = None,
    body_chunks: list[bytes] | None = None,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    chunks = list(body_chunks or [b""])
    idx = 0

    async def receive() -> dict[str, Any]:
        nonlocal idx
        if idx >= len(chunks):
            return {"type": "http.request", "body": b"", "more_body": False}
        chunk = chunks[idx]
        idx += 1
        return {
            "type": "http.request",
            "body": chunk,
            "more_body": idx < len(chunks),
        }

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "method": method,
        "path": path,
        "query_string": query_string,
        "headers": headers or [],
    }
    await app(scope, receive, send)
    start_msg = sent[0]
    body_msg = sent[1]
    resp_headers = {k.decode("latin1"): v.decode("latin1") for k, v in start_msg["headers"]}
    return int(start_msg["status"]), resp_headers, json.loads(body_msg["body"].decode("utf-8"))


async def _asgi_lifespan(app: MiniASGIAdapterApp) -> list[str]:
    events = iter(
        [
            {"type": "lifespan.startup"},
            {"type": "lifespan.shutdown"},
        ]
    )
    sent_types: list[str] = []

    async def receive() -> dict[str, Any]:
        return next(events)

    async def send(message: dict[str, Any]) -> None:
        sent_types.append(str(message["type"]))

    await app({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send)
    return sent_types


def _seed_patent_workspace(ws_dir: Path, data_dir: Path) -> tuple[Path, Any, ResultPackage, str]:
    init_workspace(
        ws_dir,
        mode=WorkspaceMode.FIXTURE,
        topic_id="patent-dd",
        domain="patent-tech-dd",
    )
    data_dir.mkdir(parents=True, exist_ok=True)
    quote = "Claim 1 recites a silicon carbide trench MOSFET with 1500 nm pitch."
    (data_dir / "d1.txt").write_text(quote, encoding="utf-8")
    manifest_path = data_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "manifest_id": "m-pat-1",
                "sources": [
                    {
                        "path": "d1.txt",
                        "source_type": "txt",
                        "publisher": "USPTO",
                        "canonical_locator": "https://example.com/us-d1",
                        "identity_key": "uspto:d1",
                        "published_at": "2023-05-10",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    ing = ingest_manifest(ws_dir, manifest_path)
    item = ing.items[0]
    planner = ContractPlanner(ws_dir)
    contract = planner.plan_contract(
        question="What trench pitch does D1 disclose?",
        question_type=QuestionType.FACTUAL,
    )
    q_hash = contract.permitted_artifact_hashes[0]
    pkg = ResultPackage(
        run_id=contract.run_id,
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        executor_id="exec-adapter-test",
        completeness=Completeness.COMPLETE,
        simulated=True,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        proposed_evidence=[
            ProposedEvidence(
                evidence_id="ev-pat-1",
                claim_id="clm-pat-1",
                snapshot_id=item.snapshot_id,
                locator="p.1",
                quote=quote,
                quote_hash=q_hash,
            )
        ],
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-pat-1",
                title="D1 Trench Pitch Disclosure",
                statement=quote,
                claim_type=ClaimType.FACT,
                confidence=ConfidenceLevel.MEDIUM,
                valid_from="2024-01-01",
                citations=[
                    Citation(
                        source_id=item.source_id,
                        snapshot_id=item.snapshot_id,
                        locator="p.1",
                        text_hash=q_hash,
                        quote=quote,
                    )
                ],
            )
        ],
        proposed_links=[
            ProposedLink(
                source_id="clm-pat-1",
                target_id="ev-pat-1",
                relation=LinkRelation.SUPPORTS,
            )
        ],
        usage=ExecutionUsage(external_calls=0),
    )
    return ws_dir, contract, pkg, quote


def test_dify_openapi_schema_and_domain_discovery() -> None:
    schema = build_dify_openapi_schema(server_url="http://127.0.0.1:8080")
    assert schema["openapi"] == "3.1.0"
    assert schema["servers"] == [{"url": "http://127.0.0.1:8080"}]
    assert schema["components"]["securitySchemes"] == {
        "BearerAuth": {"type": "http", "scheme": "bearer"}
    }

    ask_props = schema["components"]["schemas"]["ResearchAskRequest"]["properties"]
    assert "fixture_path" not in ask_props
    assert "review_fixture_path" not in ask_props

    paths = schema["paths"]
    expected_ops = {
        "/health": ("get", "getIrhServiceHealth", False),
        "/domains": ("get", "listIrhDomainPacks", False),
        "/workspace/status": ("get", "getIrhWorkspaceStatus", True),
        "/workspace/scenarios-matrix": ("get", "getIrhScenariosAndMetricMatrix", True),
        "/qa/evaluate": ("post", "evaluateIrhDeterministicQa", True),
        "/research/ask": ("post", "runIrhBoundedInquiry", True),
    }
    for route_path, (method, op_id, secured) in expected_ops.items():
        assert route_path in paths
        op = paths[route_path][method]
        assert op["operationId"] == op_id
        if secured:
            assert op["security"] == [{"BearerAuth": []}]
        else:
            assert "security" not in op

    example_schema_path = REPO_ROOT / "examples" / "dify_custom_tool_openapi.json"
    expected_json = (
        json.dumps(build_dify_openapi_schema(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    )
    assert example_schema_path.read_text(encoding="utf-8") == expected_json

    app = create_fastapi_app()
    code_h, health = app.dispatch("GET", "/health")
    assert code_h == 200
    assert health["status"] == "ok"
    assert health["default_workspace"] is None
    assert {"semiconductor", "macro-policy", "patent-tech-dd", "failure-rca-qa"} <= set(
        health["builtin_domains"]
    )

    code_d, domains = app.dispatch("GET", "/domains")
    assert code_d == 200
    assert domains["count"] >= 4
    domain_ids = {d["domain_id"] for d in domains["domains"]}
    assert {"semiconductor", "macro-policy", "patent-tech-dd", "failure-rca-qa"} <= domain_ids

    code_o, openapi_resp = app.dispatch("GET", "/dify/openapi.json")
    assert code_o == 200
    assert openapi_resp["openapi"] == "3.1.0"


def test_service_adapter_auth_enforcement_and_health_path_redaction(tmp_path: Path) -> None:
    demo_ws = tmp_path / "demo_ws"
    run_multi_day_demo(out_dir=demo_ws)

    # Unconfigured token fails closed with 503 on protected routes while public routes stay open
    unauth_app = create_fastapi_app(default_workspace=demo_ws)
    code_h, health = unauth_app.dispatch("GET", "/health")
    assert code_h == 200
    assert health["default_workspace"] == "demo_ws"
    assert str(tmp_path) not in json.dumps(health)

    code_503, resp_503 = unauth_app.dispatch("GET", "/workspace/status")
    assert code_503 == 503
    assert resp_503["status"] == "error"

    # Configured token requires exact Bearer token
    app = create_fastapi_app(default_workspace=demo_ws, api_token="secret-token-123")
    code_missing, _ = app.dispatch("GET", "/workspace/status")
    assert code_missing == 401

    code_scheme, _ = app.dispatch(
        "GET", "/workspace/status", headers={"Authorization": "Basic secret-token-123"}
    )
    assert code_scheme == 401

    code_wrong, _ = app.dispatch(
        "GET", "/workspace/status", headers={"Authorization": "Bearer wrong-token"}
    )
    assert code_wrong == 401

    code_ok, st_resp = app.dispatch(
        "GET", "/workspace/status", headers={"authorization": "bearer secret-token-123"}
    )
    assert code_ok == 200
    assert st_resp["status"] == "ok"


def test_service_adapter_workspace_sandbox_and_symlink_containment(tmp_path: Path) -> None:
    allowed_root = tmp_path / "allowed"
    allowed_root.mkdir()
    ws_inside = allowed_root / "ws_inside"
    init_workspace(ws_inside, mode=WorkspaceMode.FIXTURE, topic_id="inside-topic")

    outside_root = tmp_path / "outside"
    outside_root.mkdir()
    ws_outside = outside_root / "ws_outside"
    init_workspace(ws_outside, mode=WorkspaceMode.FIXTURE, topic_id="outside-topic")

    symlink_escape = allowed_root / "ws_symlink_escape"
    symlink_escape.symlink_to(ws_outside, target_is_directory=True)

    token = "sandbox-token"
    auth_headers = {"Authorization": f"Bearer {token}"}

    # No allowed roots configured -> 403 even with valid token
    no_roots_app = create_fastapi_app(api_token=token)
    code_no_roots, _ = no_roots_app.dispatch(
        "GET",
        "/workspace/status",
        query_params={"workspace_path": str(ws_inside)},
        headers=auth_headers,
    )
    assert code_no_roots == 403

    # Scoped app blocks outside path and symlink escape with 403, missing ws inside root with 404
    scoped_app = create_fastapi_app(
        default_workspace=ws_inside,
        allowed_workspace_roots=[allowed_root],
        api_token=token,
    )
    code_in, resp_in = scoped_app.dispatch(
        "GET",
        "/workspace/status",
        query_params={"workspace_path": str(ws_inside)},
        headers=auth_headers,
    )
    assert code_in == 200
    assert resp_in["workspace"]["topic_id"] == "inside-topic"

    code_out, resp_out = scoped_app.dispatch(
        "GET",
        "/workspace/status",
        query_params={"workspace_path": str(ws_outside)},
        headers=auth_headers,
    )
    assert code_out == 403
    assert "outside allowed_workspace_roots" in resp_out["detail"]

    code_sym, resp_sym = scoped_app.dispatch(
        "GET",
        "/workspace/status",
        query_params={"workspace_path": str(symlink_escape)},
        headers=auth_headers,
    )
    assert code_sym == 403
    assert "outside allowed_workspace_roots" in resp_sym["detail"]

    code_missing, _ = scoped_app.dispatch(
        "GET",
        "/workspace/status",
        query_params={"workspace_path": str(allowed_root / "does_not_exist")},
        headers=auth_headers,
    )
    assert code_missing == 404


def test_service_adapter_status_scenarios_qa_and_inquiry_routes(tmp_path: Path) -> None:
    demo_ws = tmp_path / "demo_ws"
    run_multi_day_demo(out_dir=demo_ws)
    patent_ws, contract, pkg, quote = _seed_patent_workspace(
        tmp_path / "patent_ws", tmp_path / "patent_data"
    )

    fix_pkg_path = tmp_path / "fix_pkg.json"
    fix_pkg_path.write_text(pkg.canonical_json(), encoding="utf-8")
    rev_fix_path = tmp_path / "rev_fix.json"
    rev_fix_path.write_text(
        json.dumps(
            {
                "verdict": "APPROVE",
                "items": [
                    {
                        "target_id": "clm-pat-1",
                        "verdict": "APPROVE",
                        "rule_id": "QA-REV-03",
                        "reason": "Quote verified.",
                        "citations": [quote],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    token = "test-service-token"
    auth_headers = {"Authorization": f"Bearer {token}"}

    # Default adapter blocks fixture overrides and auto_web_search
    default_app = create_fastapi_app(
        default_workspace=demo_ws,
        allowed_workspace_roots=[tmp_path],
        api_token=token,
    )

    # 1. GET /workspace/status
    code_st, st_resp = default_app.dispatch("GET", "/workspace/status", headers=auth_headers)
    assert code_st == 200
    assert st_resp["status"] == "ok"
    assert st_resp["domain_pack"]["domain_id"] == "semiconductor"
    assert st_resp["state"]["state_version"] == 4

    # 2. GET /workspace/scenarios-matrix at v3, v4, and invalid state_version="abc"
    code_s3, scen3 = default_app.dispatch(
        "GET",
        "/workspace/scenarios-matrix",
        query_params={"state_version": 3},
        headers=auth_headers,
    )
    assert code_s3 == 200
    assert scen3["state_version"] == 3
    assert scen3["competing_scenarios"]["active_branch_count"] == 1
    assert scen3["competing_scenarios"]["branches"][0]["object_id"] == "ths-hbm-lead"

    code_s4, scen4 = default_app.dispatch(
        "GET", "/workspace/scenarios-matrix", headers=auth_headers
    )
    assert code_s4 == 200
    assert scen4["state_version"] == 4
    assert scen4["competing_scenarios"]["retracted_branch_count"] == 1

    code_bad_ver, bad_ver_resp = default_app.dispatch(
        "GET",
        "/workspace/scenarios-matrix",
        query_params={"state_version": "abc"},
        headers=auth_headers,
    )
    assert code_bad_ver == 400
    assert bad_ver_resp["status"] == "error"

    # 3. POST /qa/evaluate
    code_qa, qa_resp = default_app.dispatch(
        "POST",
        "/qa/evaluate",
        json_body={
            "workspace_path": str(patent_ws),
            "contract": contract.model_dump(mode="json"),
            "result_package": pkg.model_dump(mode="json"),
            "persist": False,
        },
        headers=auth_headers,
    )
    assert code_qa == 200
    assert qa_resp["passed"] is True
    assert qa_resp["overall_verdict"] == "PASS"

    # 4. POST /research/ask blocks fixture overrides and auto_web_search by default (403)
    code_fix_blocked, _ = default_app.dispatch(
        "POST",
        "/research/ask",
        json_body={
            "workspace_path": str(patent_ws),
            "question": "What trench pitch does D1 disclose?",
            "depth": "standard",
            "fixture_path": str(fix_pkg_path),
            "review_fixture_path": str(rev_fix_path),
        },
        headers=auth_headers,
    )
    assert code_fix_blocked == 403

    code_search_blocked, _ = default_app.dispatch(
        "POST",
        "/research/ask",
        json_body={
            "workspace_path": str(patent_ws),
            "question": "What trench pitch does D1 disclose?",
            "auto_web_search": True,
        },
        headers=auth_headers,
    )
    assert code_search_blocked == 403

    # 5. Fixture override succeeds only when explicitly enabled AND contained in allowed roots
    fixture_app = create_fastapi_app(
        default_workspace=patent_ws,
        allowed_workspace_roots=[patent_ws, fix_pkg_path.parent],
        api_token=token,
        allow_fixture_overrides=True,
    )
    code_ask, ask_resp = fixture_app.dispatch(
        "POST",
        "/research/ask",
        json_body={
            "workspace_path": str(patent_ws),
            "question": "What trench pitch does D1 disclose?",
            "depth": "standard",
            "fixture_path": str(fix_pkg_path),
            "review_fixture_path": str(rev_fix_path),
        },
        headers=auth_headers,
    )
    assert code_ask == 200
    assert ask_resp["committed"] is True
    assert ask_resp["state_version_after"] == 1

    # Outside fixture path is still blocked even when allow_fixture_overrides=True
    tight_fixture_app = create_fastapi_app(
        default_workspace=patent_ws,
        allowed_workspace_roots=[patent_ws],
        api_token=token,
        allow_fixture_overrides=True,
    )
    code_fix_outside, _ = tight_fixture_app.dispatch(
        "POST",
        "/research/ask",
        json_body={
            "workspace_path": str(patent_ws),
            "question": "What trench pitch does D1 disclose?",
            "fixture_path": str(fix_pkg_path),
        },
        headers=auth_headers,
    )
    assert code_fix_outside == 403

    adapter = IRHServiceAdapter(default_workspace=patent_ws)
    assert adapter.get_workspace_status()["domain_pack"]["domain_id"] == "patent-tech-dd"


def test_mini_asgi_adapter_app_asgi3_lifespan_and_http_invocation(tmp_path: Path) -> None:
    demo_ws = tmp_path / "demo_ws"
    run_multi_day_demo(out_dir=demo_ws)
    patent_ws, contract, pkg, _ = _seed_patent_workspace(
        tmp_path / "patent_ws", tmp_path / "patent_data"
    )

    token = "asgi-token-xyz"
    adapter = IRHServiceAdapter(
        default_workspace=demo_ws,
        allowed_workspace_roots=[demo_ws, patent_ws],
        api_token=token,
    )
    asgi_app = MiniASGIAdapterApp(adapter)
    assert inspect.iscoroutinefunction(MiniASGIAdapterApp.__call__)
    auth_hdr = [(b"authorization", f"Bearer {token}".encode())]

    # Lifespan protocol
    lifespan_events = _run_coro(_asgi_lifespan(asgi_app))
    assert lifespan_events == ["lifespan.startup.complete", "lifespan.shutdown.complete"]

    # Unauthenticated protected HTTP request via ASGI returns 401
    status_401, _, body_401 = _run_coro(
        _asgi_request(asgi_app, method="GET", path="/workspace/status")
    )
    assert status_401 == 401
    assert body_401["status"] == "error"

    # Authenticated GET with query string
    status_200, hdrs_200, body_200 = _run_coro(
        _asgi_request(
            asgi_app,
            method="GET",
            path="/workspace/scenarios-matrix",
            query_string=b"state_version=3",
            headers=auth_hdr,
        )
    )
    assert status_200 == 200
    assert hdrs_200["content-type"] == "application/json"
    assert body_200["state_version"] == 3

    # Chunked POST JSON body over ASGI
    qa_bytes = json.dumps(
        {
            "workspace_path": str(patent_ws),
            "contract": contract.model_dump(mode="json"),
            "result_package": pkg.model_dump(mode="json"),
            "persist": False,
        }
    ).encode("utf-8")
    mid = len(qa_bytes) // 2
    status_qa, _, body_qa = _run_coro(
        _asgi_request(
            asgi_app,
            method="POST",
            path="/qa/evaluate",
            headers=auth_hdr,
            body_chunks=[qa_bytes[:mid], qa_bytes[mid:]],
        )
    )
    assert status_qa == 200
    assert body_qa["passed"] is True

    # Invalid JSON body over ASGI returns 400
    status_bad_json, _, body_bad_json = _run_coro(
        _asgi_request(
            asgi_app,
            method="POST",
            path="/qa/evaluate",
            headers=auth_hdr,
            body_chunks=[b"{not-valid-json"],
        )
    )
    assert status_bad_json == 400
    assert body_bad_json["status"] == "error"
