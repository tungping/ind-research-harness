"""Interactive Agent REPL TUI session facade ('irh shell' / 'irh chat' - v0.5 Style A).

Re-exports the modularized shell implementation from ``irh.application.shell``
for 100% backward compatibility.
"""

from __future__ import annotations

from irh.application.shell import (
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
    InteractiveShellSession,
    _char_width,
    _display_width,
    _esc_interrupt_monitor_loop,
    _pad_or_trim_display,
    _setup_readline_completion,
    _trim_display,
    run_interactive_shell,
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
