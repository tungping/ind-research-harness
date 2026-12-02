"""InteractiveShellSession lifecycle and main REPL entrypoint."""

from __future__ import annotations

import os
import re
import shlex
import sys
from collections.abc import Callable
from pathlib import Path
from typing import IO, Literal, TextIO, cast

from rich.console import Console
from rich.markup import escape as rich_escape

from irh import __version__
from irh.application.cli_config import load_effective_cli_config
from irh.application.shell.constants import COMMAND_LOOKUP, PASSTHROUGH_CLI_GROUPS
from irh.application.shell.slash_commands import SlashCommandsMixin
from irh.application.shell.terminal_io import (
    _ALTSCREEN_MOUSE_OFF_AND_LEAVE,
    _setup_readline_completion,
    _TranscriptWriter,
    create_shared_alt_output,
    format_compact_status,
)
from irh.infrastructure.executors.call_ledger import (
    get_real_call_ledger,
)

_API_KEY_TOKEN_RE = re.compile(r"(?:oc_sk_|sk-)[A-Za-z0-9_-]{8,}")
_CLI_SET_KEY_VALUE_FLAGS = frozenset(
    {"--provider", "-p", "--base-url", "-u", "--model", "-m", "--role", "-r"}
)
_CLI_AUTH_PREFIX_VALUE_FLAGS = frozenset({"--workspace", "-w"})
_AUTH_API_PROVIDER_NAMES = frozenset({"api", "openrouter", "opencode", "cline", "codex"})


def _redact_cli_set_key_tokens(tokens: list[str]) -> bool:
    """Redact the secret positional argument in '/cli ... auth set-key <secret>' tokens."""
    idx = 1
    while idx < len(tokens):
        tok = tokens[idx]
        low = tok.lower()
        if low == "auth":
            if idx + 1 < len(tokens) and tokens[idx + 1].lower() == "set-key":
                pos = idx + 2
                while pos < len(tokens):
                    arg = tokens[pos]
                    if arg in _CLI_SET_KEY_VALUE_FLAGS:
                        pos += 2
                        continue
                    if arg.startswith("-"):
                        pos += 1
                        continue
                    tokens[pos] = "***REDACTED***"
                    return True
            return False
        if tok in _CLI_AUTH_PREFIX_VALUE_FLAGS:
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        return False
    return False


def _sanitize_history_line(line: str) -> str:
    """Redact secret API keys from shell history entries before persistence."""
    stripped = line.strip()
    if not stripped:
        return stripped
    low = stripped.lower()
    is_auth_cmd = low.startswith("/auth") or (low.startswith("/cli") and "auth" in low)
    if not is_auth_cmd:
        return stripped

    try:
        tokens = shlex.split(stripped)
    except ValueError:
        sanitized = _API_KEY_TOKEN_RE.sub("***REDACTED***", stripped)
        sanitized = re.sub(
            r"^(\s*/auth\s+(?:key|set-key)\s+(?:api|openrouter|opencode|cline|codex)\s+)(\S+)",
            r"\1***REDACTED***",
            sanitized,
            flags=re.IGNORECASE,
        )
        sanitized = re.sub(
            r"^(\s*/auth\s+(?:key|set-key)\s+(?!(?:api|openrouter|opencode|cline|codex)\b))(\S+)",
            r"\1***REDACTED***",
            sanitized,
            flags=re.IGNORECASE,
        )
        sanitized = re.sub(
            r"^(\s*/cli\b.*?\bauth\s+set-key\s+(?:-(?:-?[A-Za-z0-9_-]+)(?:\s+\S+)?\s+)*)([^\s-]+(?:\S*)?)",
            r"\1***REDACTED***",
            sanitized,
            flags=re.IGNORECASE,
        )
        return sanitized

    if tokens:
        cmd = tokens[0].lower()
        if cmd == "/auth" and len(tokens) >= 3 and tokens[1].lower() in ("key", "set-key"):
            if len(tokens) >= 4 and tokens[2].lower() in _AUTH_API_PROVIDER_NAMES:
                if not tokens[3].startswith("-"):
                    tokens[3] = "***REDACTED***"
            elif not tokens[2].startswith("-"):
                tokens[2] = "***REDACTED***"
        elif cmd == "/cli":
            _redact_cli_set_key_tokens(tokens)

    sanitized_tokens = [_API_KEY_TOKEN_RE.sub("***REDACTED***", t) for t in tokens]
    return shlex.join(sanitized_tokens)


class InteractiveShellSession(SlashCommandsMixin):
    """Stateful interactive Agent REPL TUI session for IRH v0.5."""

    def __init__(
        self,
        workspace_path: Path | None = None,
        *,
        console: Console | None = None,
        lang: str | None = None,
        confirm_commit: bool | None = None,
    ) -> None:
        self.workspace_path = workspace_path.resolve() if workspace_path else None
        self.console = console or Console(stderr=False)
        cfg = load_effective_cli_config(workspace_path=self.workspace_path)
        if self.workspace_path is None and cfg.default_workspace:
            cand_ws = Path(cfg.default_workspace).expanduser()
            if cand_ws.is_dir() and (cand_ws / "workspace.toml").is_file():
                self.workspace_path = cand_ws.resolve()
                cfg = load_effective_cli_config(workspace_path=self.workspace_path)
        resolved_lang = (
            (lang or os.environ.get("IRH_TUI_LANG") or cfg.tui.lang or "zh").strip().lower()
        )
        self.lang: str = "en" if resolved_lang.startswith("en") else "zh"
        self.confirm_commit_enabled: bool = (
            confirm_commit if confirm_commit is not None else bool(cfg.tui.confirm_commit)
        )
        env_history = os.environ.get("IRH_HISTORY_PATH", "").strip()
        if env_history:
            self.history_path: Path = Path(env_history).expanduser()
        else:
            xdg_config = os.environ.get("XDG_CONFIG_HOME", "").strip()
            base_dir = Path(xdg_config).expanduser() if xdg_config else (Path.home() / ".config")
            self.history_path = base_dir / "irh" / "history.txt"
        self.history: list[str] = self._load_history()
        self._input_byte_buffer: bytearray = bytearray()
        self._use_tty_viewport: bool = False
        self._in_alt_screen: bool = False
        self._shared_alt_output = None
        self._transcript_lines = []
        self._transcript_writer = None
        self._transcript_scroll = 0
        self._last_transcript_height = 16
        self._ansi_line_cache = {}
        self._live_console = None
        self._studio_server = None
        self._studio_thread = None
        self._studio_url: str | None = None
        self._studio_workspace: Path | None = None

    def enable_alt_screen(self) -> None:
        """Enter full-screen alternate screen buffer and route session console to transcript."""
        if self._in_alt_screen:
            return
        sys.stdout.write("\x1b[?1049h\x1b[2J\x1b[H")
        sys.stdout.flush()
        self._live_console = self.console
        self._transcript_writer = _TranscriptWriter(
            self._transcript_lines,
            on_append=self._on_transcript_append,
        )
        cols, _ = self._get_terminal_size()
        raw_cs = self._live_console.color_system
        color_sys: Literal["auto", "standard", "256", "truecolor", "windows"] = (
            cast(Literal["auto", "standard", "256", "truecolor", "windows"], raw_cs)
            if raw_cs in ("auto", "standard", "256", "truecolor", "windows")
            else "256"
        )
        self.console = Console(
            file=cast(IO[str], self._transcript_writer),
            force_terminal=True,
            color_system=color_sys,
            width=max(40, cols),
            legacy_windows=False,
        )
        self._shared_alt_output = create_shared_alt_output(sys.stdout)
        self._in_alt_screen = True
        self._pt_app = None

    def disable_alt_screen(self) -> None:
        """Leave alternate screen buffer and restore original terminal screen and console."""
        if not self._in_alt_screen:
            return
        sys.stdout.write(_ALTSCREEN_MOUSE_OFF_AND_LEAVE)
        sys.stdout.flush()
        if self._live_console is not None:
            self.console = self._live_console
        self._live_console = None
        self._transcript_writer = None
        self._shared_alt_output = None
        self._in_alt_screen = False
        self._pt_app = None

    def echo_submitted_input(self, raw_line: str) -> None:
        """Echo sanitized user input into the scrollable transcript before execution."""
        stripped = raw_line.strip()
        if not stripped:
            return
        sanitized = _sanitize_history_line(raw_line)
        lines = sanitized.splitlines() or [sanitized]
        for idx, part in enumerate(lines):
            prefix = "[bold cyan]›[/bold cyan]" if idx == 0 else "[dim]…[/dim]"
            self.console.print(f"{prefix} {rich_escape(part)}")

    def _load_history(self) -> list[str]:
        try:
            if self.history_path.is_file():
                lines = [
                    ln.strip()
                    for ln in self.history_path.read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                return lines[-300:]
        except Exception:
            pass
        return []

    def record_history(self, line: str) -> None:
        cleaned = line.strip()
        if not cleaned:
            return
        sanitized = _sanitize_history_line(cleaned)
        if self.history and self.history[-1] == sanitized:
            return
        self.history.append(sanitized)
        if len(self.history) > 300:
            self.history = self.history[-300:]
        try:
            self.history_path.parent.mkdir(parents=True, exist_ok=True)
            payload = ("\n".join(self.history) + "\n").encode("utf-8")
            tmp_path = self.history_path.parent / f".{self.history_path.name}.tmp.{os.getpid()}"
            fd = os.open(
                str(tmp_path),
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                0o600,
            )
            try:
                os.write(fd, payload)
            finally:
                os.close(fd)
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self.history_path)
        except Exception:
            pass

    def render_welcome_banner(self) -> int:
        if self.lang == "zh":
            self.console.print(f"[bold cyan]IRH v{__version__}[/bold cyan] · 交互式行业研究终端")
            if self.workspace_path is None:
                self.console.print("[yellow]未挂载工作区：/init <目录> 或 /ws <目录>[/yellow]")
                return 2
            return 1
        self.console.print(
            f"[bold cyan]IRH v{__version__}[/bold cyan] · Interactive Research Terminal"
        )
        if self.workspace_path is None:
            self.console.print("[yellow]No workspace attached: /init <dir> or /ws <dir>[/yellow]")
            return 2
        return 1

    def clear_and_render_banner(
        self,
        *,
        push_scrollback: bool = False,
        sink_to_bottom: bool | None = None,
        extra_input_lines: int = 1,
        extra_panel_lines: int = 0,
    ) -> None:
        if self._in_alt_screen:
            self._transcript_lines.clear()
            self._ansi_line_cache.clear()
            self._transcript_scroll = 0
            cols, _ = self._get_terminal_size()
            self.console.width = max(40, cols)
            self.render_welcome_banner()
            return

        use_tty = self._use_tty_viewport if sink_to_bottom is None else sink_to_bottom
        if use_tty or sys.stdout.isatty():
            _, term_rows = self._get_terminal_size()
            prefix = ("\n" * max(24, term_rows)) if push_scrollback else ""
            sys.stdout.write(f"{prefix}\x1b[2J\x1b[H\x1b[?1007l")
            sys.stdout.flush()
        else:
            if not push_scrollback:
                self.console.clear()

        banner_lines = self.render_welcome_banner()

        if use_tty:
            term_cols, term_rows = self._get_terminal_size()
            status_rows = format_compact_status(
                self._collect_status_metrics(), term_cols, self.lang
            )
            input_area_height = (
                2 + max(1, extra_input_lines) + len(status_rows) + max(0, extra_panel_lines)
            )
            blank_lines = max(0, term_rows - banner_lines - input_area_height)
            if blank_lines > 0:
                sys.stdout.write("\n" * blank_lines)
                sys.stdout.flush()

    def _cmd_quit(self) -> bool:
        self.console.print("[dim]Exiting IRH Interactive Session. Goodbye![/dim]")
        return False

    def _cmd_clear(self) -> None:
        self.clear_and_render_banner(
            push_scrollback=False,
            sink_to_bottom=self._use_tty_viewport or (sys.stdin.isatty() and sys.stdout.isatty()),
        )

    def handle_line(self, raw_line: str) -> bool:
        """Process one input line. Returns False when session should exit, True otherwise."""
        line = raw_line.strip()
        if not line:
            return True
        self.record_history(line)
        if not line.startswith("/"):
            self._cmd_ask([line])
            return True

        try:
            tokens = shlex.split(line)
        except ValueError as exc:
            self.console.print(f"[red]Parse error: {exc}[/red]")
            return True

        cmd = tokens[0].lower()
        args = tokens[1:]

        spec = COMMAND_LOOKUP.get(cmd)
        if spec is not None:
            handler = getattr(self, spec.handler)
            result = handler(args) if spec.takes_args else handler()
            return False if result is False else True

        if cmd.lstrip("/") in PASSTHROUGH_CLI_GROUPS:
            self._cmd_cli_passthrough([cmd.lstrip("/"), *args])
            return True

        self.console.print(
            f"[yellow]Unknown slash command '{cmd}'. Type [bold]/help[/bold] to see available commands.[/yellow]"
        )
        return True


def run_interactive_shell(
    workspace_path: Path | None = None,
    *,
    input_fn: Callable[[str], str] | None = None,
    stdin_stream: TextIO | None = None,
    console: Console | None = None,
    lang: str | None = None,
) -> int:
    """Launch the interactive IRH Agent REPL TUI loop."""
    prev_real_exec = os.environ.get("IRH_REAL_EXECUTION")
    startup_cfg = load_effective_cli_config(workspace_path=workspace_path)
    if startup_cfg.tui.live_on_startup and prev_real_exec is None:
        os.environ["IRH_REAL_EXECUTION"] = "1"
        get_real_call_ledger(
            workspace_path=workspace_path, max_calls=startup_cfg.tui.default_max_calls
        )

    session = InteractiveShellSession(workspace_path=workspace_path, console=console, lang=lang)
    use_tty_viewport = (
        input_fn is None and stdin_stream is None and sys.stdin.isatty() and sys.stdout.isatty()
    )
    session._use_tty_viewport = use_tty_viewport
    if input_fn is None and stdin_stream is None and not use_tty_viewport:
        _setup_readline_completion(session)

    try:
        if use_tty_viewport:
            session.enable_alt_screen()
            session.clear_and_render_banner()
        else:
            session.render_welcome_banner()

        while True:
            prompt_str = session.prompt_label()
            try:
                if input_fn is not None:
                    raw_line = input_fn(prompt_str)
                elif stdin_stream is not None:
                    session.console.print(prompt_str, end="")
                    read_line = stdin_stream.readline()
                    if read_line == "":
                        session.console.print(
                            "\n[dim]EOF received. Exiting IRH Interactive Session.[/dim]"
                        )
                        break
                    raw_line = read_line
                else:
                    raw_line = session.read_tui_line()
            except EOFError:
                session.console.print("\n[dim]Exiting IRH Interactive Session.[/dim]")
                break
            except KeyboardInterrupt:
                session.console.print("\n[dim](Interrupted — type /quit or Ctrl+D to exit)[/dim]")
                continue

            if session._in_alt_screen:
                session.console.width = max(40, session._get_terminal_size()[0])
                if raw_line.strip():
                    session.echo_submitted_input(raw_line)
            should_continue = session.handle_line(raw_line)
            if not should_continue:
                break
    finally:
        session._stop_studio_server()
        session.disable_alt_screen()
        if prev_real_exec is None:
            os.environ.pop("IRH_REAL_EXECUTION", None)
        else:
            os.environ["IRH_REAL_EXECUTION"] = prev_real_exec

    return 0
