"""FastAPI & Dify Custom Tool REST Adapter Example for Industry Research Harness (IRH).

Security note: Bind only to localhost/loopback (``127.0.0.1``) unless fronted by a TLS-terminating
reverse proxy, configure ``IRH_SERVICE_API_TOKEN`` for Bearer authentication, and constrain
workspaces with ``IRH_ALLOWED_WORKSPACE_ROOTS`` (``os.pathsep``-delimited).

Usage:
1. Run with Uvicorn (when ``fastapi`` and ``uvicorn`` are installed):
   ``IRH_SERVICE_API_TOKEN=... IRH_DEFAULT_WORKSPACE=/path/to/ws uvicorn examples.fastapi_adapter:app --host 127.0.0.1 --port 8000``
2. Export Dify Custom Tool OpenAPI 3.1.0 JSON schema:
   ``python examples/fastapi_adapter.py --export-openapi examples/dify_custom_tool_openapi.json``
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

from irh.application.service_adapter import (
    IRHServiceAdapter,
    MiniASGIAdapterApp,
    ServiceAdapterError,
    build_dify_openapi_schema,
    create_fastapi_app,
)


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes")


def _parse_allowed_roots(raw: str | None) -> tuple[str, ...] | None:
    if not raw:
        return None
    roots = tuple(part.strip() for part in raw.split(os.pathsep) if part.strip())
    return roots or None


DEFAULT_WORKSPACE = os.environ.get("IRH_DEFAULT_WORKSPACE")
ALLOWED_WORKSPACE_ROOTS = _parse_allowed_roots(os.environ.get("IRH_ALLOWED_WORKSPACE_ROOTS"))
SERVICE_API_TOKEN = os.environ.get("IRH_SERVICE_API_TOKEN")
ALLOW_FIXTURE_OVERRIDES = _env_flag("IRH_SERVICE_ALLOW_FIXTURES", default=False)
ALLOW_WEB_SEARCH = _env_flag("IRH_SERVICE_ALLOW_WEB_SEARCH", default=False)

app: Any = create_fastapi_app(
    default_workspace=DEFAULT_WORKSPACE,
    allowed_workspace_roots=ALLOWED_WORKSPACE_ROOTS,
    api_token=SERVICE_API_TOKEN,
    allow_fixture_overrides=ALLOW_FIXTURE_OVERRIDES,
    allow_web_search=ALLOW_WEB_SEARCH,
)

__all__ = [
    "IRHServiceAdapter",
    "MiniASGIAdapterApp",
    "ServiceAdapterError",
    "app",
    "build_dify_openapi_schema",
    "create_fastapi_app",
]


def main() -> int:
    parser = argparse.ArgumentParser(
        description="IRH FastAPI & Dify Custom Tool Service Adapter utility."
    )
    parser.add_argument(
        "--export-openapi",
        type=Path,
        default=None,
        help="Write the Dify Custom Tool OpenAPI 3.1.0 JSON schema to the given path.",
    )
    parser.add_argument(
        "--server-url",
        type=str,
        default="http://127.0.0.1:8000",
        help="Server base URL embedded in the exported OpenAPI schema.",
    )
    args = parser.parse_args()

    schema = build_dify_openapi_schema(server_url=args.server_url)
    rendered = json.dumps(schema, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.export_openapi is not None:
        args.export_openapi.parent.mkdir(parents=True, exist_ok=True)
        args.export_openapi.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
