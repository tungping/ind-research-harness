"""Interactive Local Studio WebUI server, background job queue, and SSE stream engine."""

from __future__ import annotations

import hmac
import html
import importlib.resources
import json
import os
import secrets
import sqlite3
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from irh.application.ask_workflow import run_ask_workflow
from irh.application.cli_config import (
    SUPPORTED_PROVIDERS,
    load_effective_cli_config,
    set_cli_config_value,
)
from irh.application.html_visualizer import (
    build_workspace_visualization_bundle,
    export_workspace_html_report,
    render_workspace_html_report,
)
from irh.application.quick_add import (
    EXTENSION_TO_SOURCE_TYPE,
    _ensure_web_fetch_allowed,
    quick_add_materials,
)
from irh.application.scope_guard import ScopeViolationError
from irh.application.service_adapter import IRHServiceAdapter, ServiceAdapterError
from irh.application.showcase_suite import switch_workspace_domain
from irh.application.web_dashboard import (
    LOOPBACK_HOSTS,
    DashboardApplication,
    validate_loopback_host,
)
from irh.application.workspace import load_workspace_config
from irh.contracts.research import ResearchDepth
from irh.domain.domain_pack import (
    DomainPackError,
    available_domain_ids,
    load_domain_pack,
    load_workspace_domain_pack,
)
from irh.infrastructure.executors.call_ledger import (
    get_real_call_ledger,
    is_real_execution_opted_in,
)
from irh.infrastructure.executors.capabilities import (
    discover_live_model_catalog,
    discover_model_reasoning_efforts,
    get_effective_provider_models,
    get_last_catalog_statuses,
    split_live_model_catalog,
)

STUDIO_CSP_HEADER = (
    "default-src 'none'; script-src 'self'; style-src 'self'; "
    "connect-src 'self'; img-src 'self' data:; base-uri 'none'; "
    "form-action 'self'; frame-ancestors 'none';"
)

MAX_UPLOAD_BYTES = 20 * 1024 * 1024

_STATIC_MIME_TYPES: dict[str, str] = {
    "index.html": "text/html; charset=utf-8",
    "styles.css": "text/css; charset=utf-8",
    "api.js": "application/javascript; charset=utf-8",
    "app.js": "application/javascript; charset=utf-8",
}

_STAGE_ALIAS_MAP: dict[str, str] = {
    "3_REVIEWER_BLIND": "3_REVIEWER",
    "3_REVIEWER_COMPARE": "3_REVIEWER",
}


class StudioConflictError(RuntimeError):
    """Raised when a concurrent operation conflicts with an active workspace job."""


class StudioForbiddenError(PermissionError):
    """Raised when a Studio request violates local CSRF/origin/security guards."""


@dataclass(frozen=True)
class StudioHttpResponse:
    """In-memory HTTP response returned by ``StudioApplication.dispatch_request``."""

    status_code: int
    content_type: str
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)


def _json_response(
    status_code: int,
    payload: Mapping[str, Any],
    *,
    headers: dict[str, str] | None = None,
) -> StudioHttpResponse:
    encoded = json.dumps(dict(payload), ensure_ascii=False, sort_keys=True).encode("utf-8")
    return StudioHttpResponse(
        status_code=status_code,
        content_type="application/json; charset=utf-8",
        body=encoded,
        headers=headers or {},
    )


def _get_header(headers: Mapping[str, str] | None, name: str) -> str:
    if not headers:
        return ""
    target = name.lower()
    for k, v in headers.items():
        if k.lower() == target:
            return v.strip()
    return ""


def _parse_host_header(raw_host: str) -> tuple[str, int | None]:
    """Parse HTTP Host header into (normalized_hostname, optional_port)."""
    cleaned = raw_host.strip()
    if not cleaned:
        raise StudioForbiddenError("MISSING_HOST_HEADER")
    if cleaned.startswith("["):
        end_idx = cleaned.find("]")
        if end_idx == -1:
            raise StudioForbiddenError("INVALID_HOST_HEADER")
        host_part = cleaned[1:end_idx].lower()
        rest = cleaned[end_idx + 1 :]
        if not rest:
            return host_part, None
        if not rest.startswith(":") or not rest[1:].isdigit():
            raise StudioForbiddenError("INVALID_HOST_HEADER")
        return host_part, int(rest[1:])
    if ":" in cleaned:
        host_part, port_str = cleaned.rsplit(":", 1)
        if not port_str.isdigit():
            raise StudioForbiddenError("INVALID_HOST_HEADER")
        return host_part.lower(), int(port_str)
    return cleaned.lower(), None


def _sanitize_upload_filename(raw_header_val: str) -> str:
    """Decode and validate an uploaded filename against path traversal and allowlist."""
    decoded = unquote(raw_header_val or "").strip()
    if not decoded:
        raise ValueError("FILENAME_REQUIRED")
    if "\x00" in decoded or "/" in decoded or "\\" in decoded or ".." in decoded:
        raise ValueError("INVALID_FILENAME_PATH")
    if decoded.startswith("."):
        raise ValueError("HIDDEN_FILENAME_FORBIDDEN")
    name = Path(decoded).name
    if name != decoded or not name:
        raise ValueError("INVALID_FILENAME")
    ext = Path(name).suffix.lower()
    if ext not in EXTENSION_TO_SOURCE_TYPE:
        supported = ", ".join(sorted(EXTENSION_TO_SOURCE_TYPE))
        raise ValueError(f"UNSUPPORTED_FILE_EXTENSION:{ext} (supported: {supported})")
    return name


def _load_webui_asset(filename: str) -> bytes:
    """Load an allowlisted static asset from ``irh.resources/webui``."""
    if filename not in _STATIC_MIME_TYPES:
        raise FileNotFoundError(filename)
    resource = importlib.resources.files("irh.resources").joinpath("webui", filename)
    return resource.read_bytes()


@dataclass
class _AskJob:
    job_id: str
    question: str
    status: str = "running"  # running | completed | cancelled | scope_blocked | failed
    events: list[tuple[int, str, dict[str, Any]]] = field(default_factory=list)
    condition: threading.Condition = field(default_factory=threading.Condition)
    done: bool = False
    cancel_event: threading.Event = field(default_factory=threading.Event)
    cancel_hooks: list[Callable[[], Any]] = field(default_factory=list)
    thread: threading.Thread | None = None
    next_seq: int = 1


class StudioJobManager:
    """In-memory background job runner with replayable SSE event logs."""

    def __init__(
        self,
        workspace: Path,
        *,
        ask_runner: Callable[..., Any] | None = None,
        max_history: int = 20,
    ) -> None:
        self.workspace = workspace.resolve()
        self._ask_runner = ask_runner or run_ask_workflow
        self._max_history = max(1, max_history)
        self._lock = threading.Lock()
        self._jobs: dict[str, _AskJob] = {}
        self._job_order: list[str] = []

    def active_job_id(self) -> str | None:
        """Return currently running job_id if any."""
        with self._lock:
            for jid in reversed(self._job_order):
                job = self._jobs.get(jid)
                if job is not None and not job.done:
                    return jid
            return None

    def get_job(self, job_id: str) -> _AskJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def _append_event(self, job: _AskJob, event_name: str, payload: dict[str, Any]) -> None:
        with job.condition:
            seq = job.next_seq
            job.next_seq += 1
            job.events.append((seq, event_name, payload))
            job.condition.notify_all()

    def _prune_old_jobs_unlocked(self) -> None:
        completed = [jid for jid in self._job_order if jid in self._jobs and self._jobs[jid].done]
        while len(completed) > self._max_history:
            oldest = completed.pop(0)
            self._jobs.pop(oldest, None)
            if oldest in self._job_order:
                self._job_order.remove(oldest)

    def start_job(
        self,
        *,
        question: str,
        depth: ResearchDepth,
        auto_search: bool,
        fixture: Path | None = None,
        review_fixture: Path | None = None,
    ) -> str:
        """Start one bounded ask workflow in a background daemon thread."""
        with self._lock:
            for existing in self._jobs.values():
                if not existing.done:
                    raise StudioConflictError(f"JOB_ALREADY_RUNNING:{existing.job_id}")
            job_id = secrets.token_urlsafe(24)
            job = _AskJob(job_id=job_id, question=question)
            self._jobs[job_id] = job
            self._job_order.append(job_id)
            self._prune_old_jobs_unlocked()

        def _worker() -> None:
            def _on_stage(stage_key: str, detail: str) -> None:
                canonical = _STAGE_ALIAS_MAP.get(stage_key, stage_key)
                self._append_event(
                    job,
                    "stage",
                    {
                        "stage": stage_key,
                        "canonical_stage": canonical,
                        "detail": detail,
                    },
                )

            def _register_cancel(cb: Callable[[], Any]) -> None:
                with job.condition:
                    job.cancel_hooks.append(cb)
                if job.cancel_event.is_set():
                    try:
                        cb()
                    except Exception:
                        pass

            try:
                result = self._ask_runner(
                    self.workspace,
                    question,
                    depth=depth,
                    fixture=fixture,
                    review_fixture=review_fixture,
                    auto_search=auto_search,
                    on_stage=_on_stage,
                    register_cancel=_register_cancel,
                    cancel_event=job.cancel_event,
                    confirm_commit=None,
                )
                payload = (
                    result.model_dump(mode="json")
                    if hasattr(result, "model_dump")
                    else dict(result)
                )
                if job.cancel_event.is_set():
                    payload["cancel_requested_after_commit"] = True
                with job.condition:
                    job.status = "completed"
                    job.done = True
                self._append_event(job, "result", payload)
            except ScopeViolationError as exc:
                res_obj = exc.result
                with job.condition:
                    job.status = "scope_blocked"
                    job.done = True
                self._append_event(
                    job,
                    "scope_blocked",
                    {
                        "verdict": getattr(res_obj.verdict, "value", str(res_obj.verdict)),
                        "reason": res_obj.reason,
                        "matched_rules": list(getattr(res_obj, "matched_rules", [])),
                    },
                )
            except Exception as exc:
                is_cancelled = job.cancel_event.is_set() or "INTERRUPTED_BY_ESC" in str(exc)
                with job.condition:
                    job.status = "cancelled" if is_cancelled else "failed"
                    job.done = True
                if is_cancelled:
                    self._append_event(
                        job,
                        "cancelled",
                        {"job_id": job.job_id, "reason": "任务已停止"},
                    )
                else:
                    self._append_event(
                        job,
                        "error",
                        {
                            "job_id": job.job_id,
                            "error": str(exc),
                            "error_type": type(exc).__name__,
                        },
                    )

        thread = threading.Thread(target=_worker, name=f"irh-studio-job-{job_id[:8]}", daemon=True)
        job.thread = thread
        thread.start()
        return job_id

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        """Request cancellation for a running job and invoke registered hooks."""
        job = self.get_job(job_id)
        if job is None:
            raise KeyError(f"JOB_NOT_FOUND:{job_id}")
        job.cancel_event.set()
        with job.condition:
            hooks = list(job.cancel_hooks)
            already_done = job.done
        if not already_done:
            for hook in hooks:
                try:
                    hook()
                except Exception:
                    pass
        return {
            "status": "OK",
            "job_id": job_id,
            "cancel_requested": True,
            "already_done": already_done,
        }

    def cancel_all(self) -> None:
        """Cancel all active jobs during server shutdown."""
        with self._lock:
            active_ids = [jid for jid, job in self._jobs.items() if not job.done]
        for jid in active_ids:
            try:
                self.cancel_job(jid)
            except KeyError:
                pass

    def iter_events(
        self,
        job_id: str,
        *,
        last_event_id: int = 0,
        shutdown_event: threading.Event | None = None,
        heartbeat_seconds: float = 15.0,
    ) -> Iterator[bytes]:
        """Yield SSE frames for ``job_id``, replaying history after ``last_event_id``."""
        job = self.get_job(job_id)
        if job is None:
            raise KeyError(f"JOB_NOT_FOUND:{job_id}")

        cursor = max(0, last_event_id)
        while True:
            if shutdown_event is not None and shutdown_event.is_set():
                return
            with job.condition:
                pending = [ev for ev in job.events if ev[0] > cursor]
                is_done = job.done
                if not pending and not is_done:
                    notified = job.condition.wait(timeout=heartbeat_seconds)
                    if shutdown_event is not None and shutdown_event.is_set():
                        return
                    if not notified:
                        yield b": ping\n\n"
                        continue
                    pending = [ev for ev in job.events if ev[0] > cursor]
                    is_done = job.done

            for seq, event_name, payload in pending:
                cursor = seq
                frame = (
                    f"id: {seq}\n"
                    f"event: {event_name}\n"
                    f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                ).encode()
                yield frame

            if is_done:
                with job.condition:
                    remaining = [ev for ev in job.events if ev[0] > cursor]
                if not remaining:
                    return


class StudioApplication:
    """Interactive Local Studio WebUI dispatcher over an initialized IRH workspace."""

    def __init__(
        self,
        workspace: Path | None,
        *,
        session_token: str | None = None,
        allow_fixture_overrides: bool = False,
        allowed_fixture_roots: Sequence[Path] | None = None,
        bound_host: str | None = None,
        bound_port: int | None = None,
        ask_runner: Callable[..., Any] | None = None,
        allow_live_catalog: bool = True,
    ) -> None:
        if workspace is None:
            raise ValueError("EXPLICIT_EXISTING_WORKSPACE_REQUIRED")
        self.workspace = workspace.resolve()
        self.dashboard = DashboardApplication(self.workspace)
        self.session_token = session_token or secrets.token_urlsafe(24)
        self.allow_fixture_overrides = bool(allow_fixture_overrides)
        self.allowed_fixture_roots: tuple[Path, ...] = (
            tuple(Path(p).resolve() for p in allowed_fixture_roots)
            if allowed_fixture_roots is not None
            else (self.workspace,)
        )
        self.bound_host = bound_host
        self.bound_port = bound_port
        self.allow_live_catalog = bool(allow_live_catalog)
        self.jobs = StudioJobManager(self.workspace, ask_runner=ask_runner)

    def _validate_security(
        self,
        method: str,
        headers: Mapping[str, str] | None,
    ) -> None:
        raw_host = _get_header(headers, "Host")
        if raw_host:
            hostname, port = _parse_host_header(raw_host)
            if hostname not in LOOPBACK_HOSTS:
                raise StudioForbiddenError(f"NON_LOOPBACK_HOST_HEADER:{raw_host}")
            if self.bound_port is not None:
                eff_port = port if port is not None else 80
                if eff_port != self.bound_port:
                    raise StudioForbiddenError(f"PORT_MISMATCH_HOST_HEADER:{raw_host}")
        elif self.bound_port is not None:
            raise StudioForbiddenError("MISSING_HOST_HEADER")

        if method.upper() in {"POST", "PUT", "DELETE", "PATCH"}:
            token = _get_header(headers, "X-IRH-Token")
            if not token or not hmac.compare_digest(token, self.session_token):
                raise StudioForbiddenError("INVALID_OR_MISSING_CSRF_TOKEN")

            raw_origin = _get_header(headers, "Origin")
            if raw_origin:
                parsed_origin = urlparse(raw_origin)
                o_host = (parsed_origin.hostname or "").lower()
                if parsed_origin.scheme != "http" or o_host not in LOOPBACK_HOSTS:
                    raise StudioForbiddenError(f"CROSS_SITE_ORIGIN_FORBIDDEN:{raw_origin}")
                if self.bound_port is not None and parsed_origin.port != self.bound_port:
                    raise StudioForbiddenError(f"ORIGIN_PORT_MISMATCH:{raw_origin}")

            sec_fetch = _get_header(headers, "Sec-Fetch-Site").lower()
            if sec_fetch and sec_fetch not in {"same-origin", "none"}:
                raise StudioForbiddenError(f"SEC_FETCH_SITE_FORBIDDEN:{sec_fetch}")

    def _handle_bootstrap(self) -> StudioHttpResponse:
        ws_cfg = load_workspace_config(self.workspace)
        bundle = build_workspace_visualization_bundle(self.workspace)
        try:
            active_pack = load_workspace_domain_pack(self.workspace)
        except DomainPackError:
            active_pack = load_domain_pack("semiconductor")

        domains = []
        for did in available_domain_ids():
            pack = load_domain_pack(did)
            domains.append({"domain_id": pack.domain_id, "name": pack.name})

        eff_cfg = load_effective_cli_config(workspace_path=self.workspace)
        ledger = get_real_call_ledger(
            workspace_path=self.workspace,
            max_calls=eff_cfg.tui.default_max_calls,
        )
        real_opted_in = is_real_execution_opted_in()
        web_fetch_flag = os.environ.get("IRH_ALLOW_WEB_FETCH", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        web_fetch_enabled = ws_cfg.mode.value != "fixture" and (real_opted_in or web_fetch_flag)

        return _json_response(
            200,
            {
                "status": "ok",
                "workspace": bundle["workspace"],
                "active_domain": {
                    "domain_id": active_pack.domain_id,
                    "name": active_pack.name,
                    "analyst_role": active_pack.analyst_role,
                },
                "available_domains": domains,
                "config": {
                    "executor": eff_cfg.executor.model_dump(mode="json"),
                    "reviewer": eff_cfg.reviewer.model_dump(mode="json"),
                    "tui": eff_cfg.tui.model_dump(mode="json"),
                },
                "call_ledger": {
                    "calls_count": ledger.calls_count,
                    "remaining_calls": ledger.remaining_calls,
                    "max_calls": ledger.max_calls,
                },
                "real_execution_enabled": real_opted_in,
                "web_fetch_enabled": web_fetch_enabled,
                "active_job_id": self.jobs.active_job_id(),
                "confirm_commit_mode": "auto",
            },
        )

    def _handle_settings_catalog(self, params: Mapping[str, list[str]]) -> StudioHttpResponse:
        raw_refresh = (params.get("refresh") or [""])[0].strip().lower()
        force_refresh = raw_refresh in {"1", "true", "yes"}
        raw_live = (params.get("live") or [""])[0].strip().lower()
        use_live = self.allow_live_catalog and raw_live not in {"0", "false", "no"}

        if use_live:
            live_entries = discover_live_model_catalog(
                workspace_path=self.workspace,
                include_cli_probe=True,
                force_refresh=force_refresh,
            )
            statuses = get_last_catalog_statuses()
            free_entries, paid_entries = split_live_model_catalog(live_entries)
        else:
            live_entries = []
            statuses = {}
            free_entries = []
            paid_entries = []

        providers_payload: dict[str, Any] = {}
        for prov in SUPPORTED_PROVIDERS:
            prov_live = [e for e in live_entries if e.provider == prov]
            if prov_live:
                models = [e.model for e in prov_live]
                entries_payload = [
                    {
                        "model": e.model,
                        "tier": e.tier,
                        "source": e.source,
                        "efforts": list(e.efforts),
                    }
                    for e in prov_live
                ]
                efforts_by_model = {
                    e.model: (
                        list(e.efforts)
                        if e.efforts
                        else discover_model_reasoning_efforts(prov, e.model)
                    )
                    for e in prov_live
                }
                is_live = True
            else:
                models = get_effective_provider_models(
                    prov,
                    workspace_path=self.workspace,
                    include_live_local=False,
                    include_cli_probe=False,
                )
                efforts_by_model = {
                    mod: discover_model_reasoning_efforts(prov, mod) for mod in models
                }
                entries_payload = [
                    {
                        "model": mod,
                        "tier": "paid",
                        "source": "builtin",
                        "efforts": efforts_by_model[mod],
                    }
                    for mod in models
                ]
                is_live = False

            st = statuses.get(prov)
            catalog_status = (
                {
                    "source": st.source,
                    "model_count": st.model_count,
                    "error": st.error,
                }
                if st is not None
                else {
                    "source": "builtin",
                    "model_count": len(models),
                    "error": None,
                }
            )
            providers_payload[prov] = {
                "models": models,
                "entries": entries_payload,
                "efforts_by_model": efforts_by_model,
                "is_live": is_live,
                "catalog_status": catalog_status,
            }

        return _json_response(
            200,
            {
                "status": "ok",
                "supported_providers": list(SUPPORTED_PROVIDERS),
                "providers": providers_payload,
                "summary": {
                    "live_total": len(live_entries),
                    "free_count": len(free_entries),
                    "paid_count": len(paid_entries),
                    "refreshed": force_refresh,
                    "failed_providers": [p for p, st in statuses.items() if st.source == "error"],
                },
            },
        )

    def _handle_ask_start(self, body: bytes) -> StudioHttpResponse:
        try:
            payload = json.loads(body.decode("utf-8") if body else "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return _json_response(400, {"status": "REJECTED", "error": f"INVALID_JSON:{exc}"})
        if not isinstance(payload, dict):
            return _json_response(400, {"status": "REJECTED", "error": "JSON_OBJECT_REQUIRED"})

        question = str(payload.get("question") or "").strip()
        if not question:
            return _json_response(400, {"status": "REJECTED", "error": "QUESTION_REQUIRED"})

        raw_depth = str(payload.get("depth") or "STANDARD").strip().upper()
        try:
            depth = ResearchDepth(raw_depth)
        except ValueError:
            return _json_response(
                400,
                {"status": "REJECTED", "error": f"INVALID_DEPTH:{raw_depth}"},
            )

        auto_search = bool(payload.get("auto_search", False))
        raw_fixture = payload.get("fixture_path")
        raw_rev_fixture = payload.get("review_fixture_path")

        fix_path: Path | None = None
        rev_path: Path | None = None
        if raw_fixture is not None or raw_rev_fixture is not None:
            if not self.allow_fixture_overrides:
                return _json_response(
                    403,
                    {"status": "FORBIDDEN", "error": "FIXTURE_OVERRIDES_DISABLED"},
                )
            if raw_fixture is not None:
                cand = Path(str(raw_fixture)).resolve()
                if not any(cand.is_relative_to(r) for r in self.allowed_fixture_roots):
                    return _json_response(
                        403,
                        {"status": "FORBIDDEN", "error": "FIXTURE_PATH_OUTSIDE_ALLOWED_ROOTS"},
                    )
                fix_path = cand
            if raw_rev_fixture is not None:
                cand_rev = Path(str(raw_rev_fixture)).resolve()
                if not any(cand_rev.is_relative_to(r) for r in self.allowed_fixture_roots):
                    return _json_response(
                        403,
                        {
                            "status": "FORBIDDEN",
                            "error": "REVIEW_FIXTURE_PATH_OUTSIDE_ALLOWED_ROOTS",
                        },
                    )
                rev_path = cand_rev

        try:
            job_id = self.jobs.start_job(
                question=question,
                depth=depth,
                auto_search=auto_search,
                fixture=fix_path,
                review_fixture=rev_path,
            )
        except StudioConflictError as exc:
            return _json_response(409, {"status": "CONFLICT", "error": str(exc)})

        return _json_response(202, {"status": "ACCEPTED", "job_id": job_id})

    def _handle_ask_cancel(self, body: bytes) -> StudioHttpResponse:
        try:
            payload = json.loads(body.decode("utf-8") if body else "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return _json_response(400, {"status": "REJECTED", "error": f"INVALID_JSON:{exc}"})
        if not isinstance(payload, dict) or not payload.get("job_id"):
            return _json_response(400, {"status": "REJECTED", "error": "JOB_ID_REQUIRED"})
        job_id = str(payload["job_id"])
        try:
            res = self.jobs.cancel_job(job_id)
        except KeyError as exc:
            return _json_response(404, {"status": "NOT_FOUND", "error": str(exc)})
        return _json_response(200, res)

    def _handle_add_url(self, body: bytes) -> StudioHttpResponse:
        try:
            payload = json.loads(body.decode("utf-8") if body else "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return _json_response(400, {"status": "REJECTED", "error": f"INVALID_JSON:{exc}"})
        if not isinstance(payload, dict):
            return _json_response(400, {"status": "REJECTED", "error": "JSON_OBJECT_REQUIRED"})

        url = str(payload.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            return _json_response(400, {"status": "REJECTED", "error": "INVALID_HTTP_URL"})

        try:
            _ensure_web_fetch_allowed(self.workspace, allow_network=False)
        except ValueError as exc:
            return _json_response(
                403,
                {"status": "FORBIDDEN", "error": f"OFFLINE_WEB_FETCH_DISABLED:{exc}"},
            )

        res = quick_add_materials(self.workspace, url, allow_network=False)
        snapshot_ids = [it.snapshot_id for it in res.ingest_result.items if it.snapshot_id]
        return _json_response(
            200,
            {
                "status": "OK",
                "snapshot_ids": snapshot_ids,
                "successful_sources": res.successful_sources,
                "failed_sources": res.failed_sources,
                "total_observations": res.total_observations,
            },
        )

    def _handle_upload(self, headers: Mapping[str, str] | None, body: bytes) -> StudioHttpResponse:
        raw_cl = _get_header(headers, "Content-Length")
        if raw_cl.isdigit() and int(raw_cl) > MAX_UPLOAD_BYTES:
            return _json_response(
                413,
                {"status": "REJECTED", "error": "UPLOAD_EXCEEDS_20_MIB_LIMIT"},
            )
        if len(body) > MAX_UPLOAD_BYTES:
            return _json_response(
                413,
                {"status": "REJECTED", "error": "UPLOAD_EXCEEDS_20_MIB_LIMIT"},
            )
        if not body:
            return _json_response(400, {"status": "REJECTED", "error": "EMPTY_UPLOAD_BODY"})

        raw_name = _get_header(headers, "X-IRH-Filename")
        filename = _sanitize_upload_filename(raw_name)

        staging_dir = self.workspace / "inbox" / f"studio_upload_{uuid.uuid4().hex[:12]}"
        staging_dir.mkdir(parents=True, exist_ok=True)
        staged_file = (staging_dir / filename).resolve()
        if not staged_file.is_relative_to(staging_dir.resolve()):
            raise ValueError("INVALID_STAGED_PATH")
        staged_file.write_bytes(body)

        res = quick_add_materials(self.workspace, staged_file)
        snapshot_ids = [it.snapshot_id for it in res.ingest_result.items if it.snapshot_id]
        return _json_response(
            200,
            {
                "status": "OK",
                "filename": filename,
                "snapshot_id": snapshot_ids[0] if snapshot_ids else None,
                "snapshot_ids": snapshot_ids,
                "successful_sources": res.successful_sources,
                "failed_sources": res.failed_sources,
                "total_observations": res.total_observations,
            },
        )

    def _handle_domain_switch(self, body: bytes) -> StudioHttpResponse:
        try:
            payload = json.loads(body.decode("utf-8") if body else "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return _json_response(400, {"status": "REJECTED", "error": f"INVALID_JSON:{exc}"})
        if not isinstance(payload, dict) or not payload.get("domain_id"):
            return _json_response(400, {"status": "REJECTED", "error": "DOMAIN_ID_REQUIRED"})
        info = switch_workspace_domain(self.workspace, str(payload["domain_id"]))
        return _json_response(200, {"status": "OK", **info})

    def _handle_settings_update(self, body: bytes) -> StudioHttpResponse:
        try:
            payload = json.loads(body.decode("utf-8") if body else "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return _json_response(400, {"status": "REJECTED", "error": f"INVALID_JSON:{exc}"})
        if not isinstance(payload, dict):
            return _json_response(400, {"status": "REJECTED", "error": "JSON_OBJECT_REQUIRED"})

        ordered_updates: list[tuple[str, str]] = []
        mapping = (
            ("executor_provider", "executor.provider"),
            ("executor_model", "executor.model"),
            ("executor_reasoning_effort", "executor.reasoning_effort"),
            ("reviewer_provider", "reviewer.provider"),
            ("reviewer_model", "reviewer.model"),
            ("reviewer_reasoning_effort", "reviewer.reasoning_effort"),
            ("default_max_calls", "tui.default_max_calls"),
            ("lang", "tui.lang"),
        )
        for req_key, cfg_key in mapping:
            if req_key in payload:
                raw_val = payload[req_key]
                if raw_val is None and cfg_key.endswith("reasoning_effort"):
                    ordered_updates.append((cfg_key, "clear"))
                elif raw_val is not None:
                    ordered_updates.append((cfg_key, str(raw_val)))

        if not ordered_updates:
            return _json_response(400, {"status": "REJECTED", "error": "NO_SETTINGS_PROVIDED"})

        eff_cfg = load_effective_cli_config(workspace_path=self.workspace)
        for cfg_key, cfg_val in ordered_updates:
            eff_cfg = set_cli_config_value(
                cfg_key,
                cfg_val,
                workspace_path=self.workspace,
                scope="workspace",
            )

        if "default_max_calls" in payload and payload["default_max_calls"] is not None:
            new_limit = eff_cfg.tui.default_max_calls
            ledger_path = self.workspace / ".irh_call_ledger.json"
            if ledger_path.is_file():
                ledger = get_real_call_ledger(workspace_path=self.workspace)
                if new_limit < ledger.max_calls and new_limit >= ledger.calls_count:
                    ledger.constrain_max_calls(new_limit)

        return _json_response(
            200,
            {
                "status": "OK",
                "scope": "workspace",
                "config": {
                    "executor": eff_cfg.executor.model_dump(mode="json"),
                    "reviewer": eff_cfg.reviewer.model_dump(mode="json"),
                    "tui": eff_cfg.tui.model_dump(mode="json"),
                },
            },
        )

    def _handle_export_html(self) -> StudioHttpResponse:
        out_path = self.workspace.parent / f"{self.workspace.name}_studio_report.html"
        summary = export_workspace_html_report(workspace=self.workspace, out_path=out_path)
        return _json_response(
            200,
            {
                **summary,
                "download_url": "/api/export/html/download",
            },
        )

    def dispatch_request(
        self,
        method: str,
        path_and_query: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: bytes = b"",
    ) -> StudioHttpResponse:
        """Dispatch an HTTP request in-process (supports socket-free testing)."""
        upper_method = method.upper()
        try:
            self._validate_security(upper_method, headers)
        except StudioForbiddenError as exc:
            return _json_response(403, {"status": "FORBIDDEN", "error": str(exc)})

        parsed = urlparse(path_and_query)
        route = parsed.path
        params = parse_qs(parsed.query, keep_blank_values=True)

        try:
            if upper_method in {"GET", "HEAD"}:
                if route in {"/", "/index.html"}:
                    raw_html = _load_webui_asset("index.html").decode("utf-8")
                    rendered = raw_html.replace(
                        "__IRH_STUDIO_TOKEN__",
                        html.escape(self.session_token, quote=True),
                    )
                    return StudioHttpResponse(
                        200,
                        "text/html; charset=utf-8",
                        rendered.encode("utf-8"),
                    )

                if route.startswith("/static/"):
                    asset_name = route.removeprefix("/static/")
                    if asset_name in _STATIC_MIME_TYPES and asset_name != "index.html":
                        return StudioHttpResponse(
                            200,
                            _STATIC_MIME_TYPES[asset_name],
                            _load_webui_asset(asset_name),
                        )
                    return _json_response(404, {"status": "NOT_FOUND", "error": route})

                if route in {
                    "/api/overview",
                    "/api/materials",
                    "/api/materials/show",
                    "/api/materials/search",
                    "/api/materials/diff",
                    "/api/state/diff",
                    "/api/reports/view",
                }:
                    code, ctype, data = self.dashboard.dispatch_get(path_and_query)
                    return StudioHttpResponse(code, ctype, data)

                if route == "/api/studio/bootstrap":
                    return self._handle_bootstrap()

                if route == "/api/settings/catalog":
                    return self._handle_settings_catalog(params)

                if route == "/api/scenarios-matrix":
                    raw_vals = params.get("state_version") or []
                    raw_ver = raw_vals[0] if raw_vals else None
                    state_ver = int(raw_ver) if raw_ver is not None and raw_ver != "" else None
                    adapter = IRHServiceAdapter(default_workspace=self.workspace)
                    res = adapter.get_scenarios_and_metrics(
                        self.workspace,
                        state_version=state_ver,
                    )
                    return _json_response(200, res)

                if route == "/api/failures":
                    bundle = build_workspace_visualization_bundle(self.workspace)
                    qa_gov = bundle.get("qa_and_governance") or {}
                    return _json_response(
                        200,
                        {
                            "status": "ok",
                            "failure_counts_by_category": qa_gov.get(
                                "failure_counts_by_category", {}
                            ),
                            "failure_records": qa_gov.get("failure_records", []),
                            "qa_reports": qa_gov.get("qa_reports", []),
                        },
                    )

                if route == "/api/export/html/download":
                    bundle = build_workspace_visualization_bundle(self.workspace)
                    html_doc = render_workspace_html_report(bundle)
                    return StudioHttpResponse(
                        200,
                        "text/html; charset=utf-8",
                        html_doc.encode("utf-8"),
                        headers={
                            "Content-Disposition": (
                                f'attachment; filename="{self.workspace.name}_report.html"'
                            )
                        },
                    )

                return _json_response(
                    404, {"status": "NOT_FOUND", "error": f"Unknown route: {route}"}
                )

            if upper_method == "POST":
                if route == "/api/ask/start":
                    return self._handle_ask_start(body)
                if route == "/api/ask/cancel":
                    return self._handle_ask_cancel(body)
                if route == "/api/materials/add-url":
                    return self._handle_add_url(body)
                if route == "/api/materials/upload":
                    return self._handle_upload(headers, body)
                if route == "/api/domain/switch":
                    return self._handle_domain_switch(body)
                if route == "/api/settings/update":
                    return self._handle_settings_update(body)
                if route == "/api/export/html":
                    return self._handle_export_html()
                return _json_response(
                    404, {"status": "NOT_FOUND", "error": f"Unknown route: {route}"}
                )

            return _json_response(
                405,
                {"status": "REJECTED", "error": f"METHOD_NOT_ALLOWED:{upper_method}"},
                headers={"Allow": "GET, HEAD, POST"},
            )
        except ServiceAdapterError as exc:
            return _json_response(exc.status_code, {"status": "REJECTED", "error": str(exc)})
        except (ValueError, DomainPackError, OSError, sqlite3.Error) as exc:
            return _json_response(400, {"status": "REJECTED", "error": str(exc)})


class StudioHTTPServer(ThreadingHTTPServer):
    """Daemonized loopback HTTP server hosting ``StudioApplication`` and SSE streams."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        request_handler_class: type[BaseHTTPRequestHandler],
        *,
        studio_app: StudioApplication,
    ) -> None:
        self.studio_app = studio_app
        self.shutdown_event = threading.Event()
        super().__init__(server_address, request_handler_class)
        bound_port = int(self.server_address[1])
        self.studio_app.bound_port = bound_port

    def close_studio(self) -> None:
        """Signal active SSE streams & jobs to stop, then shut down server socket."""
        self.shutdown_event.set()
        self.studio_app.jobs.cancel_all()
        try:
            self.shutdown()
        except Exception:
            pass
        self.server_close()


def create_studio_http_server(
    workspace: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    allow_fixture_overrides: bool = False,
    allowed_fixture_roots: Sequence[Path] | None = None,
) -> StudioHTTPServer:
    """Create a loopback-bound ``StudioHTTPServer`` for interactive Studio WebUI."""
    validated_host = validate_loopback_host(host)
    if isinstance(port, bool) or not isinstance(port, int) or not (0 <= port <= 65535):
        raise ValueError("INVALID_PORT")

    app_instance = StudioApplication(
        workspace,
        allow_fixture_overrides=allow_fixture_overrides,
        allowed_fixture_roots=allowed_fixture_roots,
        bound_host=validated_host,
        bound_port=port if port > 0 else None,
    )

    class _StudioHandler(BaseHTTPRequestHandler):
        def _header_map(self) -> dict[str, str]:
            return dict(self.headers.items())

        def _send_studio_response(
            self,
            resp: StudioHttpResponse,
            *,
            head_only: bool = False,
        ) -> None:
            self.send_response(resp.status_code)
            self.send_header("Content-Type", resp.content_type)
            self.send_header("Content-Length", str(len(resp.body)))
            self.send_header("Content-Security-Policy", STUDIO_CSP_HEADER)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            for hk, hv in resp.headers.items():
                self.send_header(hk, hv)
            self.end_headers()
            if not head_only and resp.body:
                self.wfile.write(resp.body)

        def _handle_sse_stream(self, job_id: str) -> None:
            hdrs = self._header_map()
            try:
                app_instance._validate_security("GET", hdrs)
            except StudioForbiddenError as exc:
                self._send_studio_response(
                    _json_response(403, {"status": "FORBIDDEN", "error": str(exc)})
                )
                return

            raw_last_id = _get_header(hdrs, "Last-Event-ID")
            last_id = int(raw_last_id) if raw_last_id.isdigit() else 0
            try:
                stream = app_instance.jobs.iter_events(
                    job_id,
                    last_event_id=last_id,
                    shutdown_event=self.server.shutdown_event,  # type: ignore[attr-defined]
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                for chunk in stream:
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except KeyError as exc:
                self._send_studio_response(
                    _json_response(404, {"status": "NOT_FOUND", "error": str(exc)})
                )
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/api/ask/stream":
                params = parse_qs(parsed.query, keep_blank_values=True)
                job_id = (params.get("job_id") or [""])[0]
                if not job_id:
                    self._send_studio_response(
                        _json_response(400, {"status": "REJECTED", "error": "JOB_ID_REQUIRED"})
                    )
                    return
                self._handle_sse_stream(job_id)
                return

            resp = app_instance.dispatch_request("GET", self.path, headers=self._header_map())
            self._send_studio_response(resp, head_only=False)

        def do_HEAD(self) -> None:
            resp = app_instance.dispatch_request("HEAD", self.path, headers=self._header_map())
            self._send_studio_response(resp, head_only=True)

        def do_POST(self) -> None:
            hdrs = self._header_map()
            raw_cl = _get_header(hdrs, "Content-Length")
            try:
                content_length = int(raw_cl) if raw_cl else 0
            except ValueError:
                self._send_studio_response(
                    _json_response(400, {"status": "REJECTED", "error": "INVALID_CONTENT_LENGTH"})
                )
                return
            if content_length < 0:
                self._send_studio_response(
                    _json_response(400, {"status": "REJECTED", "error": "INVALID_CONTENT_LENGTH"})
                )
                return
            if content_length > MAX_UPLOAD_BYTES:
                self._send_studio_response(
                    _json_response(
                        413, {"status": "REJECTED", "error": "UPLOAD_EXCEEDS_20_MIB_LIMIT"}
                    )
                )
                return
            body = self.rfile.read(content_length) if content_length > 0 else b""
            resp = app_instance.dispatch_request("POST", self.path, headers=hdrs, body=body)
            self._send_studio_response(resp, head_only=False)

        def _handle_other_method(self, method_name: str) -> None:
            resp = app_instance.dispatch_request(
                method_name,
                self.path,
                headers=self._header_map(),
            )
            self._send_studio_response(resp, head_only=False)

        def do_PUT(self) -> None:
            self._handle_other_method("PUT")

        def do_DELETE(self) -> None:
            self._handle_other_method("DELETE")

        def do_PATCH(self) -> None:
            self._handle_other_method("PATCH")

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return StudioHTTPServer((validated_host, port), _StudioHandler, studio_app=app_instance)
