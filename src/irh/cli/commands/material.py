"""Thin command interface to the offline saved-material browser."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import typer

from irh.application.material_browser import browse_material


def _run(ctx: typer.Context, operation: str, json_output: bool, **arguments: Any) -> None:
    as_json = json_output or ctx.obj.get("json", False)
    try:
        result = browse_material(ctx.obj.get("workspace"), operation, **arguments)
    except (ValueError, OSError, sqlite3.Error) as exc:
        result = {"status": "REJECTED", "error": str(exc)}
        typer.echo(json.dumps(result, ensure_ascii=False) if as_json else f"REJECTED: {exc}")
        raise typer.Exit(20) from exc
    if as_json:
        typer.echo(json.dumps(result, ensure_ascii=False))
    elif operation == "diff":
        typer.echo(
            f"{result['status']} — {result['old']['snapshot_id']} -> {result['new']['snapshot_id']}"
        )
        if result["metadata_changes"]:
            typer.echo(
                "metadata_changes: " + json.dumps(result["metadata_changes"], ensure_ascii=False)
            )
        for issue in result["issues"]:
            typer.echo("issue: " + json.dumps(issue, ensure_ascii=False))
        typer.echo(f"scope: {result['scope']}")
        for component, comparison in result["components"].items():
            typer.echo(f"{component}: {comparison['status']}")
        text = result["components"]["body"]["unified_diff"]
        typer.echo(text if text is not None else "[Saved body comparison unavailable]", nl=False)
    else:
        typer.echo(
            f"{result['status']} — {result['returned']}/{result['total']} saved materials "
            f"(scanned {result['scanned']}, offset {result['offset']}, more {result['has_more']})"
        )
        for item in result["items"]:
            typer.echo(
                f"{item['snapshot_id']} | {item['source_id']} | {item['title']} "
                f"| {item['body_status']} | {item['acquired_at']}"
            )
            if operation == "show":
                typer.echo(
                    json.dumps(
                        {k: v for k, v in item.items() if k != "body"}, ensure_ascii=False, indent=2
                    )
                )
                typer.echo(item["body"] if item["body"] is not None else "[No verified saved body]")
            elif operation == "search":
                typer.echo(f"Matched {', '.join(item['matched_fields'])}: {item['snippet']}")
        typer.echo(
            "Scope: saved title and verified saved text only; no fetch or semantic acceptance."
        )
        for limitation in result["scope_limitations"]:
            typer.echo(json.dumps(limitation, ensure_ascii=False))
        for issue in result["issues"]:
            typer.echo(json.dumps(issue, ensure_ascii=False))


def material_diff_command(
    ctx: typer.Context,
    old_snapshot_id: str = typer.Argument(...),
    new_snapshot_id: str = typer.Argument(...),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _run(ctx, "diff", json_output, snapshot_id=old_snapshot_id, new_snapshot_id=new_snapshot_id)


def material_list_command(
    ctx: typer.Context,
    source: str | None = typer.Option(None, "--source"),
    limit: int = typer.Option(50, min=1, max=200),
    offset: int = typer.Option(0, min=0),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _run(ctx, "list", json_output, source_id=source, limit=limit, offset=offset)


def material_show_command(
    ctx: typer.Context,
    snapshot_id: str = typer.Argument(...),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _run(ctx, "show", json_output, snapshot_id=snapshot_id)


def material_search_command(
    ctx: typer.Context,
    text: str = typer.Argument(...),
    source: str | None = typer.Option(None, "--source"),
    limit: int = typer.Option(50, min=1, max=200),
    offset: int = typer.Option(0, min=0),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _run(ctx, "search", json_output, query=text, source_id=source, limit=limit, offset=offset)
