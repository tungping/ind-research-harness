"""FastAPI & Dify Custom Tool Service Adapter for Industry Research Harness (IRH).

Provides:
1. ``IRHServiceAdapter``: Pure, strictly typed service layer wrapping IRH read-only
   workspace status, built-in DomainPack discovery, competing scenarios & cross-period
   metric matrix inspection, 5-stage deterministic QA verification, and bounded
   single-turn / 2-hop research execution.
2. ``build_dify_openapi_schema``: Generates a Dify Custom Tool compatible OpenAPI 3.1.0
   specification with explicit ``operationId`` and JSON Schema definitions.
3. ``create_fastapi_app``: Lazily constructs a ``FastAPI`` application when ``fastapi``
   is installed, or returns a lightweight in-memory ``MiniASGIAdapterApp`` with identical
   route table, ``.openapi()``, and ``.dispatch()`` semantics for zero-network offline
   testing.
"""

from __future__ import annotations

import hmac
import json
import os
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from irh import __version__
from irh.application.ask_workflow import run_ask_workflow
from irh.application.html_visualizer import build_workspace_visualization_bundle
from irh.application.qa import QAEngine, QAVerdict
from irh.application.workspace_status import build_workspace_status
from irh.contracts.research import ResearchContract, ResearchDepth
from irh.contracts.result import ResultPackage
from irh.domain.domain_pack import (
    DomainPackError,
    available_domain_ids,
    load_domain_pack,
    load_workspace_domain_pack,
)


class ServiceAdapterError(ValueError):
    """Raised when a service adapter request fails validation or preconditions."""

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


PROTECTED_PATHS: frozenset[str] = frozenset(
    {
        "/workspace/status",
        "/workspace/scenarios-matrix",
        "/qa/evaluate",
        "/research/ask",
    }
)


class IRHServiceAdapter:
    """Stateless/default-workspace service adapter exposing IRH capabilities to REST & Dify."""

    def __init__(
        self,
        default_workspace: str | Path | None = None,
        *,
        allowed_workspace_roots: Sequence[str | Path] | None = None,
        api_token: str | None = None,
        allow_fixture_overrides: bool = False,
        allow_web_search: bool = False,
    ) -> None:
        self.default_workspace = (
            Path(default_workspace).resolve() if default_workspace is not None else None
        )
        if allowed_workspace_roots is not None:
            self.allowed_workspace_roots: tuple[Path, ...] = tuple(
                Path(p).resolve() for p in allowed_workspace_roots
            )
        elif self.default_workspace is not None:
            self.allowed_workspace_roots = (self.default_workspace,)
        else:
            self.allowed_workspace_roots = ()
        self.api_token: str | None = (
            api_token.strip() if isinstance(api_token, str) and api_token.strip() else None
        )
        self.allow_fixture_overrides = bool(allow_fixture_overrides)
        self.allow_web_search = bool(allow_web_search)

    def _resolve_workspace(self, workspace_path: str | Path | None) -> Path:
        if not self.allowed_workspace_roots:
            raise ServiceAdapterError(
                "No allowed workspace roots configured on service adapter.",
                status_code=403,
            )
        raw_target = Path(workspace_path) if workspace_path else self.default_workspace
        if raw_target is None:
            raise ServiceAdapterError(
                "workspace_path is required when no default_workspace is configured.",
                status_code=400,
            )
        target = raw_target.resolve()
        if not any(target.is_relative_to(root) for root in self.allowed_workspace_roots):
            raise ServiceAdapterError(
                f"Workspace path '{target}' is outside allowed_workspace_roots.",
                status_code=403,
            )
        if not target.is_dir() or not (target / "workspace.toml").is_file():
            raise ServiceAdapterError(
                f"Workspace not found or missing workspace.toml: '{target}'",
                status_code=404,
            )
        return target

    def health(self) -> dict[str, Any]:
        """Return service health and built-in DomainPack count."""
        domains = available_domain_ids()
        return {
            "status": "ok",
            "service": "irh-fastapi-dify-adapter",
            "schema_version": "irh.service-adapter.v1",
            "builtin_domain_count": len(domains),
            "builtin_domains": domains,
            "default_workspace": (
                self.default_workspace.name if self.default_workspace is not None else None
            ),
        }

    def list_domains(self) -> dict[str, Any]:
        """List all built-in declarative DomainPacks and their metadata."""
        items: list[dict[str, Any]] = []
        for domain_id in available_domain_ids():
            pack = load_domain_pack(domain_id)
            items.append(
                {
                    "domain_id": pack.domain_id,
                    "name": pack.name,
                    "playbook_id": pack.playbook_id,
                    "playbook_version": pack.playbook_version,
                    "analyst_role": pack.analyst_role,
                    "minimum_relative_change": pack.anomaly.minimum_relative_change,
                    "check_count": len(pack.checks),
                    "check_slugs": [c.check_slug for c in pack.checks],
                }
            )
        return {
            "status": "ok",
            "count": len(items),
            "domains": items,
        }

    def get_workspace_status(self, workspace_path: str | Path | None = None) -> dict[str, Any]:
        """Return read-only workspace status, active DomainPack, and epistemic summary."""
        ws = self._resolve_workspace(workspace_path)
        status_payload = build_workspace_status(ws, resolution_source="service_adapter")
        try:
            pack = load_workspace_domain_pack(ws)
        except DomainPackError:
            pack = load_domain_pack("semiconductor")

        return {
            "status": "ok",
            "workspace": status_payload["workspace"],
            "domain_pack": {
                "domain_id": pack.domain_id,
                "name": pack.name,
                "playbook_id": pack.playbook_id,
                "playbook_version": pack.playbook_version,
                "analyst_role": pack.analyst_role,
            },
            "state": status_payload["state"],
            "materials": status_payload["materials"],
            "runs": status_payload["runs"],
            "forecasts": status_payload["forecasts"],
            "models": status_payload["models"],
        }

    def get_scenarios_and_metrics(
        self,
        workspace_path: str | Path | None = None,
        *,
        state_version: int | None = None,
    ) -> dict[str, Any]:
        """Return competing scenarios (Bull/Base/Bear) and cross-period metric matrix."""
        ws = self._resolve_workspace(workspace_path)
        try:
            bundle = build_workspace_visualization_bundle(ws)
        except ValueError as exc:
            raise ServiceAdapterError(str(exc), status_code=400) from exc

        head_ver = int(bundle["workspace"]["current_state_version"])
        target_ver = head_ver if state_version is None else int(state_version)
        ver_key = str(target_ver)
        if ver_key not in bundle["version_snapshots"]:
            raise ServiceAdapterError(
                f"Requested state_version {target_ver} does not exist (head is v{head_ver}).",
                status_code=404,
            )
        snap = bundle["version_snapshots"][ver_key]
        return {
            "status": "ok",
            "workspace_id": bundle["workspace"]["workspace_id"],
            "topic_id": bundle["workspace"]["topic_id"],
            "state_version": target_ver,
            "head_state_version": head_ver,
            "competing_scenarios": snap["competing_scenarios"],
            "metric_matrix": snap["metric_matrix"],
            "governance_notice": bundle["governance_notice"],
        }

    def evaluate_qa(
        self,
        *,
        workspace_path: str | Path | None = None,
        contract: Mapping[str, Any],
        result_package: Mapping[str, Any],
        persist: bool = False,
    ) -> dict[str, Any]:
        """Run deterministic 5-stage QA verification on a ResearchContract + ResultPackage."""
        ws = self._resolve_workspace(workspace_path)
        try:
            contract_obj = ResearchContract.model_validate(dict(contract))
            result_obj = ResultPackage.model_validate(dict(result_package))
        except Exception as exc:
            raise ServiceAdapterError(f"Invalid contract or result_package: {exc}") from exc

        qa = QAEngine(ws)
        try:
            report = qa.evaluate(contract_obj, result_obj, persist=persist)
        finally:
            qa.close()

        blocking_failures = [
            c.model_dump(mode="json") for c in report.checks if c.verdict == QAVerdict.FAIL
        ]
        return {
            "status": "ok",
            "run_id": report.run_id,
            "contract_id": report.contract_id,
            "overall_verdict": report.overall_verdict.value,
            "passed": report.overall_verdict == QAVerdict.PASS,
            "qa_digest": report.qa_digest,
            "check_count": len(report.checks),
            "blocking_failure_count": len(blocking_failures),
            "blocking_failures": blocking_failures,
            "checks": [c.model_dump(mode="json") for c in report.checks],
        }

    def run_inquiry(
        self,
        *,
        workspace_path: str | Path | None = None,
        question: str,
        depth: str = "standard",
        fixture_path: str | Path | None = None,
        review_fixture_path: str | Path | None = None,
        auto_web_search: bool = False,
    ) -> dict[str, Any]:
        """Execute a bounded 5-stage research inquiry (supporting DEEP 2-hop watch follow-up)."""
        if (fixture_path or review_fixture_path) and not self.allow_fixture_overrides:
            raise ServiceAdapterError(
                "fixture_path and review_fixture_path are disabled over the service adapter.",
                status_code=403,
            )
        if auto_web_search and not self.allow_web_search:
            raise ServiceAdapterError(
                "auto_web_search is disabled on the service adapter.",
                status_code=403,
            )

        ws = self._resolve_workspace(workspace_path)
        cleaned_q = question.strip()
        if not cleaned_q:
            raise ServiceAdapterError("question must be a non-empty string.", status_code=400)

        depth_norm = depth.strip().upper()
        if depth_norm == "QUICK":
            depth_norm = "SHALLOW"
        try:
            depth_enum = ResearchDepth(depth_norm)
        except ValueError as exc:
            raise ServiceAdapterError(
                f"Unsupported depth '{depth}'. Expected one of: {[d.value for d in ResearchDepth]}",
                status_code=400,
            ) from exc

        fix_p: Path | None = None
        if fixture_path:
            if not isinstance(fixture_path, (str, Path)):
                raise ServiceAdapterError("fixture_path must be a string path.", status_code=400)
            fix_p = Path(fixture_path).resolve()
            if not any(fix_p.is_relative_to(root) for root in self.allowed_workspace_roots):
                raise ServiceAdapterError(
                    f"fixture_path '{fix_p}' is outside allowed_workspace_roots.",
                    status_code=403,
                )

        rev_p: Path | None = None
        if review_fixture_path:
            if not isinstance(review_fixture_path, (str, Path)):
                raise ServiceAdapterError(
                    "review_fixture_path must be a string path.", status_code=400
                )
            rev_p = Path(review_fixture_path).resolve()
            if not any(rev_p.is_relative_to(root) for root in self.allowed_workspace_roots):
                raise ServiceAdapterError(
                    f"review_fixture_path '{rev_p}' is outside allowed_workspace_roots.",
                    status_code=403,
                )

        try:
            outcome = run_ask_workflow(
                workspace_path=ws,
                question=cleaned_q,
                depth=depth_enum,
                fixture=fix_p,
                review_fixture=rev_p,
                auto_search=auto_web_search,
            )
        except Exception as exc:
            raise ServiceAdapterError(f"Inquiry execution failed: {exc}", status_code=422) from exc

        dumped = outcome.model_dump(mode="json")
        return {
            "status": "ok",
            "committed": outcome.resolution == "COMMITTED"
            or outcome.commit_disposition == "COMMITTED",
            "state_version_after": outcome.resulting_state_version,
            **dumped,
        }


def build_dify_openapi_schema(server_url: str = "http://127.0.0.1:8000") -> dict[str, Any]:
    """Build a Dify Custom Tool compatible OpenAPI 3.1.0 schema dictionary."""
    bearer_security: list[dict[str, list[str]]] = [{"BearerAuth": []}]
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "IRH Epistemic Research Harness Tool Service",
            "version": __version__,
            "description": (
                "RESTful & Dify Custom Tool adapter for Industry Research Harness (IRH): "
                "read-only Canonical State inspection, multi-industry DomainPacks, "
                "competing scenarios (Bull/Base/Bear) & cross-period metric matrix, "
                "and 5-stage deterministic QA verification."
            ),
        },
        "servers": [{"url": server_url}],
        "paths": {
            "/health": {
                "get": {
                    "operationId": "getIrhServiceHealth",
                    "summary": "Check IRH service health and available DomainPacks",
                    "responses": {
                        "200": {
                            "description": "Service health and built-in DomainPack IDs",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/HealthResponse"}
                                }
                            },
                        }
                    },
                }
            },
            "/domains": {
                "get": {
                    "operationId": "listIrhDomainPacks",
                    "summary": "List built-in declarative industry DomainPacks",
                    "responses": {
                        "200": {
                            "description": "List of available DomainPacks",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/DomainListResponse"}
                                }
                            },
                        }
                    },
                }
            },
            "/workspace/status": {
                "get": {
                    "operationId": "getIrhWorkspaceStatus",
                    "summary": "Query read-only workspace state version, materials, and active DomainPack",
                    "security": bearer_security,
                    "parameters": [
                        {
                            "name": "workspace_path",
                            "in": "query",
                            "required": False,
                            "description": "Filesystem path to the target IRH workspace directory",
                            "schema": {"type": "string"},
                        }
                    ],
                    "responses": {
                        "200": {
                            "description": "Workspace status summary",
                            "content": {"application/json": {"schema": {"type": "object"}}},
                        }
                    },
                }
            },
            "/workspace/scenarios-matrix": {
                "get": {
                    "operationId": "getIrhScenariosAndMetricMatrix",
                    "summary": "Get competing scenarios (Bull/Base/Bear) and Entity x Metric x Period matrix",
                    "security": bearer_security,
                    "parameters": [
                        {
                            "name": "workspace_path",
                            "in": "query",
                            "required": False,
                            "description": "Filesystem path to the target IRH workspace directory",
                            "schema": {"type": "string"},
                        },
                        {
                            "name": "state_version",
                            "in": "query",
                            "required": False,
                            "description": "Optional state version number (defaults to head)",
                            "schema": {"type": "integer"},
                        },
                    ],
                    "responses": {
                        "200": {
                            "description": "Competing scenarios and cross-period metric matrix",
                            "content": {"application/json": {"schema": {"type": "object"}}},
                        }
                    },
                }
            },
            "/qa/evaluate": {
                "post": {
                    "operationId": "evaluateIrhDeterministicQa",
                    "summary": "Run 5-stage deterministic QA on a ResearchContract and ResultPackage",
                    "security": bearer_security,
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/QAEvaluateRequest"}
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "Structured 5-stage QA report",
                            "content": {"application/json": {"schema": {"type": "object"}}},
                        }
                    },
                }
            },
            "/research/ask": {
                "post": {
                    "operationId": "runIrhBoundedInquiry",
                    "summary": "Trigger a bounded 5-stage research inquiry in an IRH workspace",
                    "security": bearer_security,
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/ResearchAskRequest"}
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "Research workflow execution result and state transition",
                            "content": {"application/json": {"schema": {"type": "object"}}},
                        }
                    },
                }
            },
        },
        "components": {
            "securitySchemes": {
                "BearerAuth": {
                    "type": "http",
                    "scheme": "bearer",
                }
            },
            "schemas": {
                "HealthResponse": {
                    "type": "object",
                    "properties": {
                        "status": {"type": "string"},
                        "service": {"type": "string"},
                        "schema_version": {"type": "string"},
                        "builtin_domain_count": {"type": "integer"},
                        "builtin_domains": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["status", "service", "builtin_domains"],
                },
                "DomainListResponse": {
                    "type": "object",
                    "properties": {
                        "status": {"type": "string"},
                        "count": {"type": "integer"},
                        "domains": {"type": "array", "items": {"type": "object"}},
                    },
                    "required": ["status", "count", "domains"],
                },
                "QAEvaluateRequest": {
                    "type": "object",
                    "properties": {
                        "workspace_path": {"type": "string"},
                        "contract": {"type": "object"},
                        "result_package": {"type": "object"},
                        "persist": {"type": "boolean", "default": False},
                    },
                    "required": ["contract", "result_package"],
                },
                "ResearchAskRequest": {
                    "type": "object",
                    "properties": {
                        "workspace_path": {"type": "string"},
                        "question": {"type": "string"},
                        "depth": {
                            "type": "string",
                            "enum": ["quick", "standard", "deep"],
                            "default": "standard",
                        },
                        "auto_web_search": {"type": "boolean", "default": False},
                    },
                    "required": ["question"],
                },
            },
        },
    }


@dataclass(frozen=True)
class RouteSpec:
    """Lightweight route descriptor for inspection and zero-dependency dispatch."""

    method: str
    path: str
    operation_id: str
    handler: Callable[..., dict[str, Any]]


class MiniASGIAdapterApp:
    """Fallback adapter application when ``fastapi`` is not installed in the environment.

    Provides ``.routes``, ``.openapi()``, ``.dispatch(method, path, ...)``, and an ASGI 3.0
    ``__call__`` entrypoint so callers and unit tests can exercise every REST endpoint either
    in-memory or via any ASGI 3.0 server/harness.
    """

    def __init__(
        self,
        adapter: IRHServiceAdapter,
        *,
        server_url: str = "http://127.0.0.1:8000",
        require_auth: bool = True,
    ) -> None:
        self.adapter = adapter
        self.server_url = server_url
        self.require_auth = require_auth
        self.api_token = adapter.api_token
        self._openapi_schema = build_dify_openapi_schema(server_url=server_url)
        self.routes: list[RouteSpec] = [
            RouteSpec("GET", "/health", "getIrhServiceHealth", self._handle_health),
            RouteSpec("GET", "/domains", "listIrhDomainPacks", self._handle_domains),
            RouteSpec("GET", "/dify/openapi.json", "getDifyOpenApiSchema", self.openapi),
            RouteSpec("GET", "/workspace/status", "getIrhWorkspaceStatus", self._handle_status),
            RouteSpec(
                "GET",
                "/workspace/scenarios-matrix",
                "getIrhScenariosAndMetricMatrix",
                self._handle_scenarios_matrix,
            ),
            RouteSpec("POST", "/qa/evaluate", "evaluateIrhDeterministicQa", self._handle_qa),
            RouteSpec("POST", "/research/ask", "runIrhBoundedInquiry", self._handle_ask),
        ]

    def openapi(self) -> dict[str, Any]:
        return self._openapi_schema

    def _authorize_headers(self, path: str, headers: Mapping[str, str] | None) -> None:
        if path not in PROTECTED_PATHS or not self.require_auth:
            return
        if not self.api_token:
            raise ServiceAdapterError(
                "Service adapter API token is not configured.",
                status_code=503,
            )
        auth_header: str | None = None
        if headers:
            for key, value in headers.items():
                if key.lower() == "authorization":
                    auth_header = value
                    break
        if not isinstance(auth_header, str):
            raise ServiceAdapterError(
                "Unauthorized: missing or invalid Bearer token.",
                status_code=401,
            )
        parts = auth_header.strip().split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise ServiceAdapterError(
                "Unauthorized: missing or invalid Bearer token.",
                status_code=401,
            )
        provided_token = parts[1].strip()
        if not provided_token or not hmac.compare_digest(provided_token, self.api_token):
            raise ServiceAdapterError(
                "Unauthorized: missing or invalid Bearer token.",
                status_code=401,
            )

    def _handle_health(
        self,
        query_params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        _ = (query_params, json_body)
        return self.adapter.health()

    def _handle_domains(
        self,
        query_params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        _ = (query_params, json_body)
        return self.adapter.list_domains()

    def _handle_status(
        self,
        query_params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        _ = json_body
        qp = query_params or {}
        return self.adapter.get_workspace_status(qp.get("workspace_path"))

    def _handle_scenarios_matrix(
        self,
        query_params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        _ = json_body
        qp = query_params or {}
        raw_ver = qp.get("state_version")
        state_ver: int | None
        if raw_ver is not None and raw_ver != "":
            if isinstance(raw_ver, bool):
                raise ServiceAdapterError("state_version must be an integer.", status_code=400)
            try:
                state_ver = int(raw_ver)
            except (TypeError, ValueError) as exc:
                raise ServiceAdapterError(
                    "state_version must be an integer.", status_code=400
                ) from exc
        else:
            state_ver = None
        return self.adapter.get_scenarios_and_metrics(
            qp.get("workspace_path"), state_version=state_ver
        )

    def _handle_qa(
        self,
        query_params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        _ = query_params
        body = json_body or {}
        if not isinstance(body.get("contract"), Mapping) or not isinstance(
            body.get("result_package"), Mapping
        ):
            raise ServiceAdapterError(
                "Request body must contain 'contract' and 'result_package' objects.",
                status_code=400,
            )
        return self.adapter.evaluate_qa(
            workspace_path=body.get("workspace_path"),
            contract=body["contract"],
            result_package=body["result_package"],
            persist=bool(body.get("persist", False)),
        )

    def _handle_ask(
        self,
        query_params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        _ = query_params
        body = json_body or {}
        return self.adapter.run_inquiry(
            workspace_path=body.get("workspace_path"),
            question=str(body.get("question") or ""),
            depth=str(body.get("depth") or "standard"),
            fixture_path=body.get("fixture_path"),
            review_fixture_path=body.get("review_fixture_path"),
            auto_web_search=bool(body.get("auto_web_search", False)),
        )

    def dispatch(
        self,
        method: str,
        path: str,
        *,
        query_params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Synchronously dispatch a request and return ``(status_code, response_dict)``."""
        norm_method = method.strip().upper()
        norm_path = path.strip()
        for route in self.routes:
            if route.method == norm_method and route.path == norm_path:
                try:
                    self._authorize_headers(norm_path, headers)
                    if route.path == "/dify/openapi.json":
                        return 200, self.openapi()
                    return 200, route.handler(query_params=query_params, json_body=json_body)
                except ServiceAdapterError as exc:
                    return exc.status_code, {
                        "status": "error",
                        "detail": str(exc),
                        "status_code": exc.status_code,
                    }
        return 404, {"status": "error", "detail": f"Route not found: {norm_method} {norm_path}"}

    async def _send_json_response(
        self,
        send: Callable[[Mapping[str, Any]], Any],
        status_code: int,
        payload: Mapping[str, Any],
    ) -> None:
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status_code,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body_bytes)).encode("ascii")),
                ],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": body_bytes,
                "more_body": False,
            }
        )

    async def __call__(
        self,
        scope: Mapping[str, Any],
        receive: Callable[[], Any],
        send: Callable[[Mapping[str, Any]], Any],
    ) -> None:
        """ASGI 3.0 application interface supporting HTTP and lifespan scopes."""
        scope_type = scope.get("type")
        if scope_type == "lifespan":
            while True:
                message = await receive()
                msg_type = message.get("type")
                if msg_type == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif msg_type == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
                else:
                    return
        if scope_type != "http":
            return

        method = str(scope.get("method", "GET"))
        path = str(scope.get("path", "/"))
        raw_qs = scope.get("query_string", b"")
        qs_text = raw_qs.decode("latin1") if isinstance(raw_qs, (bytes, bytearray)) else str(raw_qs)
        parsed_qs = urllib.parse.parse_qs(qs_text, keep_blank_values=True)
        query_params: dict[str, Any] = {
            key: vals[0] if len(vals) == 1 else vals for key, vals in parsed_qs.items()
        }

        headers: dict[str, str] = {}
        for item in scope.get("headers") or ():
            if isinstance(item, (tuple, list)) and len(item) == 2:
                raw_k, raw_v = item
                k_str = (
                    raw_k.decode("latin1") if isinstance(raw_k, (bytes, bytearray)) else str(raw_k)
                )
                v_str = (
                    raw_v.decode("latin1") if isinstance(raw_v, (bytes, bytearray)) else str(raw_v)
                )
                headers[k_str] = v_str

        body_chunks: list[bytes] = []
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8")
            if chunk:
                body_chunks.append(bytes(chunk))
            if not message.get("more_body", False):
                break
        raw_body = b"".join(body_chunks)

        json_body: dict[str, Any] | None = None
        if raw_body.strip():
            try:
                parsed_body = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                await self._send_json_response(
                    send,
                    400,
                    {
                        "status": "error",
                        "detail": f"Invalid JSON request body: {exc}",
                        "status_code": 400,
                    },
                )
                return
            if not isinstance(parsed_body, Mapping):
                await self._send_json_response(
                    send,
                    400,
                    {
                        "status": "error",
                        "detail": "Request body must be a JSON object.",
                        "status_code": 400,
                    },
                )
                return
            json_body = dict(parsed_body)

        status_code, resp_payload = self.dispatch(
            method,
            path,
            query_params=query_params,
            json_body=json_body,
            headers=headers,
        )
        await self._send_json_response(send, status_code, resp_payload)


def create_fastapi_app(
    default_workspace: str | Path | None = None,
    *,
    server_url: str = "http://127.0.0.1:8000",
    allowed_workspace_roots: Sequence[str | Path] | None = None,
    api_token: str | None = None,
    require_auth: bool = True,
    allow_fixture_overrides: bool = False,
    allow_web_search: bool = False,
) -> Any:
    """Create a FastAPI app (if ``fastapi`` is installed) or a ``MiniASGIAdapterApp``.

    In both cases, ``app.dispatch(method, path, query_params=..., json_body=..., headers=...)``
    and ``app.openapi()`` are available for deterministic offline testing.
    """
    resolved_token = api_token if api_token is not None else os.environ.get("IRH_SERVICE_API_TOKEN")
    adapter = IRHServiceAdapter(
        default_workspace=default_workspace,
        allowed_workspace_roots=allowed_workspace_roots,
        api_token=resolved_token,
        allow_fixture_overrides=allow_fixture_overrides,
        allow_web_search=allow_web_search,
    )
    mini_app = MiniASGIAdapterApp(adapter, server_url=server_url, require_auth=require_auth)

    try:
        import importlib

        fastapi_mod: Any = importlib.import_module("fastapi")
    except ImportError:
        return mini_app

    fastapi_cls: Any = fastapi_mod.FastAPI
    http_exception_cls: Any = fastapi_mod.HTTPException
    body_fn: Any = fastapi_mod.Body
    header_fn: Any = fastapi_mod.Header
    query_fn: Any = fastapi_mod.Query

    app: Any = fastapi_cls(
        title="IRH Epistemic Research Harness Tool Service",
        version=__version__,
        description=mini_app.openapi()["info"]["description"],
    )
    app.state.irh_adapter = adapter
    app.state.irh_mini_app = mini_app
    app.dispatch = mini_app.dispatch

    @app.get("/health", operation_id="getIrhServiceHealth")  # type: ignore[untyped-decorator]
    def get_health() -> dict[str, Any]:
        return adapter.health()

    @app.get("/domains", operation_id="listIrhDomainPacks")  # type: ignore[untyped-decorator]
    def get_domains() -> dict[str, Any]:
        return adapter.list_domains()

    @app.get("/dify/openapi.json", operation_id="getDifyOpenApiSchema")  # type: ignore[untyped-decorator]
    def get_dify_openapi() -> dict[str, Any]:
        return build_dify_openapi_schema(server_url=server_url)

    @app.get("/workspace/status", operation_id="getIrhWorkspaceStatus")  # type: ignore[untyped-decorator]
    def get_status(
        workspace_path: str | None = query_fn(default=None),
        authorization: str | None = header_fn(default=None),
    ) -> dict[str, Any]:
        headers = {"authorization": authorization} if authorization is not None else None
        code, resp = mini_app.dispatch(
            "GET",
            "/workspace/status",
            query_params={"workspace_path": workspace_path},
            headers=headers,
        )
        if code != 200:
            raise http_exception_cls(status_code=code, detail=resp.get("detail", "Status error"))
        return resp

    @app.get(  # type: ignore[untyped-decorator]
        "/workspace/scenarios-matrix",
        operation_id="getIrhScenariosAndMetricMatrix",
    )
    def get_scenarios_matrix(
        workspace_path: str | None = query_fn(default=None),
        state_version: int | None = query_fn(default=None),
        authorization: str | None = header_fn(default=None),
    ) -> dict[str, Any]:
        headers = {"authorization": authorization} if authorization is not None else None
        code, resp = mini_app.dispatch(
            "GET",
            "/workspace/scenarios-matrix",
            query_params={"workspace_path": workspace_path, "state_version": state_version},
            headers=headers,
        )
        if code != 200:
            raise http_exception_cls(
                status_code=code, detail=resp.get("detail", "Scenarios matrix error")
            )
        return resp

    @app.post("/qa/evaluate", operation_id="evaluateIrhDeterministicQa")  # type: ignore[untyped-decorator]
    def post_qa_evaluate(
        payload: dict[str, Any] = body_fn(...),
        authorization: str | None = header_fn(default=None),
    ) -> dict[str, Any]:
        headers = {"authorization": authorization} if authorization is not None else None
        code, resp = mini_app.dispatch("POST", "/qa/evaluate", json_body=payload, headers=headers)
        if code != 200:
            raise http_exception_cls(status_code=code, detail=resp.get("detail", "QA error"))
        return resp

    @app.post("/research/ask", operation_id="runIrhBoundedInquiry")  # type: ignore[untyped-decorator]
    def post_research_ask(
        payload: dict[str, Any] = body_fn(...),
        authorization: str | None = header_fn(default=None),
    ) -> dict[str, Any]:
        headers = {"authorization": authorization} if authorization is not None else None
        code, resp = mini_app.dispatch("POST", "/research/ask", json_body=payload, headers=headers)
        if code != 200:
            raise http_exception_cls(
                status_code=code, detail=resp.get("detail", "Research ask error")
            )
        return resp

    return app
