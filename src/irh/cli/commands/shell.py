"""CLI command for 'irh shell' / 'irh chat' (v0.5 Interactive Agent REPL TUI - Style A)."""

from __future__ import annotations

import sys
from pathlib import Path

import typer

from irh.application.interactive_shell import run_interactive_shell
from irh.domain.common import ExitCode


def shell_command(
    ctx: typer.Context,
    lang: str | None = typer.Option(
        None,
        "--lang",
        "-l",
        help="TUI language: 'zh' (Chinese, default) or 'en' (English).",
    ),
) -> None:
    """Launch the interactive IRH Agent REPL TUI session (Claude Code / Codex style with /slash commands)."""
    workspace_path: Path | None = ctx.obj.get("workspace")
    ws = Path(workspace_path) if workspace_path else None

    stdin_stream = None if sys.stdin.isatty() else sys.stdin
    code = run_interactive_shell(workspace_path=ws, stdin_stream=stdin_stream, lang=lang)
    raise typer.Exit(ExitCode.SUCCESS if code == 0 else ExitCode.REJECTED)
