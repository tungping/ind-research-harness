"""Modular interactive Agent REPL TUI package ('irh shell' / 'irh chat')."""

from __future__ import annotations

from irh.application.shell.constants import (
    COMMAND_GROUP_BY_ID,
    COMMAND_GROUPS,
    COMMAND_LOOKUP,
    COMMAND_REGISTRY,
    PASSTHROUGH_CLI_GROUPS,
    SLASH_COMMANDS,
    SLASH_COMMANDS_EN,
    SLASH_COMMANDS_ZH,
    ArgOption,
    CommandGroup,
    CommandSpec,
)
from irh.application.shell.session import (
    InteractiveShellSession,
    run_interactive_shell,
)
from irh.application.shell.terminal_io import (
    _char_width,
    _display_width,
    _esc_interrupt_monitor_loop,
    _pad_or_trim_display,
    _setup_readline_completion,
    _trim_display,
)

__all__ = [
    "COMMAND_GROUPS",
    "COMMAND_GROUP_BY_ID",
    "COMMAND_LOOKUP",
    "COMMAND_REGISTRY",
    "PASSTHROUGH_CLI_GROUPS",
    "SLASH_COMMANDS",
    "SLASH_COMMANDS_EN",
    "SLASH_COMMANDS_ZH",
    "ArgOption",
    "CommandGroup",
    "CommandSpec",
    "InteractiveShellSession",
    "_char_width",
    "_display_width",
    "_esc_interrupt_monitor_loop",
    "_pad_or_trim_display",
    "_setup_readline_completion",
    "_trim_display",
    "run_interactive_shell",
]
