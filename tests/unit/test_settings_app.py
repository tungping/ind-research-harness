"""Unit tests for Step 5 + live Free/Paid two-column prompt_toolkit /settings application."""

from __future__ import annotations

import json
import os
import sqlite3
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console

import irh.application.shell.settings_app as settings_app_mod
import irh.infrastructure.executors.capabilities as capabilities_mod
from irh.application.cli_config import load_effective_cli_config, set_cli_config_value
from irh.application.shell.session import InteractiveShellSession
from irh.application.shell.settings_app import SettingsAppState, run_settings_app
from irh.application.shell.terminal_io import _display_width
from irh.application.workspace import init_workspace
from irh.domain.common import WorkspaceMode
from irh.infrastructure.executors.capabilities import LiveModelEntry


class _SizedDummyOutput(DummyOutput):
    """DummyOutput with configurable terminal dimensions for layout tests."""

    def __init__(self, rows: int = 18, columns: int = 64) -> None:
        super().__init__()
        self._size = Size(rows=rows, columns=columns)

    def get_size(self) -> Size:
        return self._size


def _mock_zen_http(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fake_get(url: str, **_kwargs: object) -> object:
        if "opencode.ai" in url:
            return {
                "object": "list",
                "data": [
                    {
                        "id": "big-pickle",
                        "recommended_api": "chat-completions",
                        "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}},
                        "capabilities": {"reasoning": {"supported": False}},
                    },
                    {
                        "id": "deepseek-v4.1-flash-free",
                        "recommended_api": "chat-completions",
                        "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}},
                        "capabilities": {"reasoning": {"supported": False}},
                    },
                    {
                        "id": "deepseek-v4-pro",
                        "recommended_api": "chat-completions",
                        "cost": {"text": {"input": {"price": 1.25}, "output": {"price": 5.0}}},
                        "capabilities": {
                            "reasoning": {"supported": True, "effort": ["low", "high"]}
                        },
                    },
                    {
                        "id": "claude-sonnet-4",
                        "recommended_api": "messages",
                        "cost": {"text": {"input": {"price": 3.0}, "output": {"price": 15.0}}},
                        "capabilities": {
                            "reasoning": {"supported": True, "effort": ["low", "high"]}
                        },
                    },
                ],
            }
        raise RuntimeError("offline")

    monkeypatch.setattr(capabilities_mod, "_http_get_json", _fake_get)


def _plain_lines(ft: FormattedText) -> list[str]:
    text = "".join(chunk for _, chunk in ft)
    return text.split("\n")


def _sample_live_catalog() -> list[LiveModelEntry]:
    """Return an unsorted-input-safe live catalog fixture covering free & paid models."""
    return [
        LiveModelEntry(
            provider="ollama",
            model="qwen2.5:14b",
            tier="free",
            source="live-sync",
            efforts=(),
        ),
        LiveModelEntry(
            provider="opencode",
            model="opencode/big-pickle",
            tier="free",
            source="live-sync",
            efforts=(),
            input_cost=0.0,
            output_cost=0.0,
        ),
        LiveModelEntry(
            provider="opencode",
            model="opencode/deepseek-v4.1-flash-free",
            tier="free",
            source="live-sync",
            efforts=(),
            input_cost=0.0,
            output_cost=0.0,
        ),
        LiveModelEntry(
            provider="codex",
            model="gpt-5.6-luna",
            tier="paid",
            source="live-sync",
            efforts=("low", "medium", "high", "xhigh"),
        ),
        LiveModelEntry(
            provider="codex",
            model="gpt-5.6-sol",
            tier="paid",
            source="live-sync",
            efforts=("low", "medium", "high", "xhigh"),
        ),
        LiveModelEntry(
            provider="opencode",
            model="opencode/claude-sonnet-4",
            tier="paid",
            source="live-sync",
            efforts=("low", "high"),
            input_cost=3.0,
            output_cost=15.0,
        ),
    ]


def _setup_fake_home_cli_files(home: Path) -> None:
    codex_dir = home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    (codex_dir / "models_cache.json").write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "gpt-5.6-sol",
                        "visibility": "list",
                        "supported_reasoning_levels": [
                            {"effort": "low"},
                            {"effort": "medium"},
                            {"effort": "high"},
                            {"effort": "xhigh"},
                        ],
                    },
                    {
                        "slug": "gpt-5.6-luna",
                        "visibility": "list",
                        "supported_reasoning_levels": [
                            {"effort": "low"},
                            {"effort": "medium"},
                            {"effort": "high"},
                            {"effort": "xhigh"},
                        ],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    op_cfg = home / ".config" / "opencode" / "opencode.jsonc"
    op_cfg.parent.mkdir(parents=True, exist_ok=True)
    op_cfg.write_text(
        json.dumps(
            {
                "provider": {
                    "opencode": {
                        "models": {
                            "big-pickle": {},
                            "deepseek-v4.1-flash-free": {},
                            "claude-sonnet-4": {},
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    db_path = home / ".local" / "share" / "opencode" / "opencode.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    v3_body = {
        "opencode": {
            "models": {
                "big-pickle": {
                    "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}},
                    "capabilities": {"reasoning": {"supported": False}},
                },
                "deepseek-v4.1-flash-free": {
                    "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}},
                    "capabilities": {"reasoning": {"supported": False}},
                },
                "claude-sonnet-4": {
                    "cost": {"text": {"input": {"price": 3.0}, "output": {"price": 15.0}}},
                    "capabilities": {"reasoning": {"supported": True, "effort": ["low", "high"]}},
                },
            }
        }
    }
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute(
            "INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)",
            ("models-dev:v3:catalog", json.dumps({"body": json.dumps(v3_body)})),
        )
        conn.commit()
    finally:
        conn.close()


def test_settings_app_state_caching_and_explicit_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "fake_home"))
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(tmp_path / "config.json"))
    capabilities_mod._OPENCODE_CATALOG_CACHE = None
    capabilities_mod._LIVE_OPENCODE_CLI_MODELS_CACHE = None

    load_calls = 0
    catalog_calls: list[bool] = []
    orig_load = load_effective_cli_config
    sample_catalog = _sample_live_catalog()

    def _spy_load(*args: Any, **kwargs: Any) -> Any:
        nonlocal load_calls
        load_calls += 1
        return orig_load(*args, **kwargs)

    def _spy_catalog(*_args: Any, **kwargs: Any) -> list[LiveModelEntry]:
        catalog_calls.append(bool(kwargs.get("force_refresh", False)))
        return list(sample_catalog)

    monkeypatch.setattr(settings_app_mod, "load_effective_cli_config", _spy_load)
    monkeypatch.setattr(settings_app_mod, "discover_live_model_catalog", _spy_catalog)

    session = InteractiveShellSession(
        workspace_path=None,
        console=Console(file=StringIO(), force_terminal=False, width=120),
        lang="zh",
    )
    state = SettingsAppState(session)
    assert load_calls == 1
    assert catalog_calls == [True]

    # Repeated cursor movements and renders must incur zero disk/model re-probes.
    state.render_main(120, 30)
    for _ in range(6):
        state.move_main(1)
        state.render_main(120, 30)
    for _ in range(3):
        state.move_main(-1)
        state.render_main(120, 30)

    assert load_calls == 1
    assert catalog_calls == [True]

    # Explicit refresh clears caches and re-probes with force_refresh=True.
    state.refresh_main()
    assert load_calls == 2
    assert catalog_calls == [True, True]
    assert state.status_message != ""

    # Entering model view, searching, toggling tiers, and moving incur zero re-probes.
    state.open_model("executor")
    state.render_model_header(120)
    state.render_model_body(120, 24)
    state.set_search_query("gpt")
    state.render_model_body(120, 24)
    state.toggle_tier()
    state.move_model(1)
    state.render_model_body(120, 24)
    assert catalog_calls == [True, True]

    # Explicit refresh inside model view re-probes with force_refresh=True.
    state.refresh_model_catalog()
    assert catalog_calls == [True, True, True]


def test_settings_app_mutations_and_persistence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_path = tmp_path / "config.json"
    monkeypatch.setenv("HOME", str(tmp_path / "fake_home"))
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(cfg_path))
    monkeypatch.delenv("IRH_REAL_EXECUTION", raising=False)
    monkeypatch.setattr(settings_app_mod, "discover_live_model_catalog", lambda *a, **kw: [])

    ws = tmp_path / "ws_settings"
    init_workspace(ws, mode=WorkspaceMode.FIXTURE)

    session = InteractiveShellSession(
        workspace_path=ws,
        console=Console(file=StringIO(), force_terminal=False, width=100),
        lang="zh",
        confirm_commit=False,
    )
    state = SettingsAppState(session)

    # 0: UI language toggle
    state.mutate_item(0, 1)
    assert session.lang == "en"
    assert load_effective_cli_config(workspace_path=ws).tui.lang == "en"

    # 1: LIVE mode toggle + IRH_REAL_EXECUTION env var
    state.mutate_item(1, 1)
    assert load_effective_cli_config(workspace_path=ws).tui.live_on_startup is True
    assert os.environ.get("IRH_REAL_EXECUTION") == "1"
    state.mutate_item(1, 1)
    assert load_effective_cli_config(workspace_path=ws).tui.live_on_startup is False
    assert "IRH_REAL_EXECUTION" not in os.environ

    # 2: Call budget cycle (default 12 -> 20 -> 30)
    state.mutate_item(2, 1)
    assert load_effective_cli_config(workspace_path=ws).tui.default_max_calls == 20
    state.mutate_item(2, 1)
    assert load_effective_cli_config(workspace_path=ws).tui.default_max_calls == 30

    # 3: Pre-commit confirm toggle
    state.mutate_item(3, 1)
    assert session.confirm_commit_enabled is True
    assert load_effective_cli_config(workspace_path=ws).tui.confirm_commit is True

    # 6: Empty live catalog shows clear hint instead of cycling hardcoded models
    state.mutate_item(6, 1)
    assert "no live models" in state.status_message.lower()

    # 11: Default workspace bind & unbind
    state.mutate_item(11, 1)
    assert load_effective_cli_config(workspace_path=ws).default_workspace == str(ws.resolve())
    state.mutate_item(11, 1)
    assert load_effective_cli_config(workspace_path=ws).default_workspace is None

    # 12: Timeout cycle (default 300 -> 600 -> 300)
    state.mutate_item(12, 1)
    assert load_effective_cli_config(workspace_path=ws).tui.timeout_seconds == 600
    state.mutate_item(12, -1)
    assert load_effective_cli_config(workspace_path=ws).tui.timeout_seconds == 300

    persisted = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert persisted["tui"]["lang"] == "en"
    assert persisted["tui"]["live_on_startup"] is False
    assert persisted["tui"]["default_max_calls"] == 30
    assert persisted["tui"]["confirm_commit"] is True
    assert persisted["tui"]["timeout_seconds"] == 300
    assert "default_workspace" not in persisted


@pytest.mark.enable_socket
def test_run_settings_app_chained_provider_model_effort_flow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_path = tmp_path / "config.json"
    fake_home = tmp_path / "fake_home"
    _setup_fake_home_cli_files(fake_home)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(cfg_path))
    capabilities_mod.reset_live_catalog_caches()
    _mock_zen_http(monkeypatch)

    # Start executor on opencode so selecting codex is an observable transition.
    set_cli_config_value("executor.provider", "opencode")

    session = InteractiveShellSession(
        workspace_path=None,
        console=Console(file=StringIO(), force_terminal=False, width=120),
        lang="zh",
    )

    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=_SizedDummyOutput(rows=24, columns=120)):
            # 1. Move down then back up to item 0 and toggle language (zh -> en)
            # 2. Move down 5 times to item 5 (Executor Provider) and press Enter
            # 3. Move up from 'opencode' (1) to 'codex' (0) and press Enter -> enters Model view
            #    positioned on codex's first live model ('gpt-5.6-luna' in paid tier)
            # 4. Type 'gpt-5.6-sol' in search box (auto-stays/jumps to paid tier match) and press Enter -> enters Effort view
            # 5. Move down 4 times (default -> low -> medium -> high -> xhigh) and press Enter -> returns to main
            # 6. Press Esc to exit settings
            pipe.send_text(
                "\x1b[B"
                "\x1b[A"
                "\r"
                + ("\x1b[B" * 5)
                + "\r"
                + "\x1b[A"
                + "\r"
                + "gpt-5.6-sol"
                + "\r"
                + ("\x1b[B" * 4)
                + "\r"
                + "\x1b"
            )
            run_settings_app(session)

    assert session.lang == "en"
    cfg = load_effective_cli_config()
    assert cfg.tui.lang == "en"
    assert cfg.executor.provider == "codex"
    assert cfg.executor.model == "gpt-5.6-sol"
    assert cfg.executor.reasoning_effort == "xhigh"

    persisted = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert persisted["tui"]["lang"] == "en"
    assert persisted["executor"]["provider"] == "codex"
    assert persisted["executor"]["model"] == "gpt-5.6-sol"
    assert persisted["executor"]["reasoning_effort"] == "xhigh"


@pytest.mark.enable_socket
def test_model_view_two_column_wide_narrow_tab_smart_jump_and_escape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_path = tmp_path / "config.json"
    fake_home = tmp_path / "fake_home"
    _setup_fake_home_cli_files(fake_home)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(cfg_path))
    capabilities_mod.reset_live_catalog_caches()
    _mock_zen_http(monkeypatch)

    session = InteractiveShellSession(
        workspace_path=None,
        console=Console(file=StringIO(), force_terminal=False, width=64),
        lang="zh",
    )

    # 1. Verify Esc clears non-empty search without exiting model view,
    #    Tab switches between Free and Paid tiers, and second Esc returns to main without saving.
    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=_SizedDummyOutput(rows=18, columns=64)):
            pipe.send_text(("\x1b[B" * 6) + "\r\tbig-pickle\x1b\x1bq")
            run_settings_app(session)

    cfg_after_cancel = load_effective_cli_config()
    assert cfg_after_cancel.executor.provider == "codex"
    assert cfg_after_cancel.executor.model == "gpt-5.6-sol"

    # 2. Verify smart tier auto-jump on search:
    #    Executor starts in Paid ('codex:gpt-5.6-sol'). Typing 'big-pickle' (only in Free)
    #    automatically jumps active_tier from Paid -> Free so pressing Enter immediately selects it!
    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=_SizedDummyOutput(rows=24, columns=120)):
            pipe.send_text(("\x1b[B" * 6) + "\rbig-pickle\r\x1b")
            run_settings_app(session)

    cfg_after_jump = load_effective_cli_config()
    assert cfg_after_jump.executor.provider == "opencode"
    assert cfg_after_jump.executor.model == "big-pickle"

    # 3. Verify wide (120x24) side-by-side two-column layout & narrow (64x18) two-tab layout
    state = SettingsAppState(session)
    state.open_model("executor")

    # Free models sorted (provider, model), Paid models sorted (provider, model)
    assert [(e.provider, e.model) for e in state._free_models] == [
        ("opencode", "big-pickle"),
        ("opencode", "deepseek-v4.1-flash-free"),
    ]
    assert [(e.provider, e.model) for e in state._paid_models] == [
        ("codex", "gpt-5.6-luna"),
        ("codex", "gpt-5.6-sol"),
        ("opencode", "deepseek-v4-pro"),
    ]

    # Wide mode (120x24): 1-line title header; column headers sit directly above '────┼────' in body
    wide_hdr = _plain_lines(state.render_model_header(120))
    wide_body = _plain_lines(state.render_model_body(120, 24))
    assert len(wide_hdr) == 1
    assert "免费模型" in wide_body[0] and "付费模型" in wide_body[0] and "│" in wide_body[0]
    assert "┼" in wide_body[1]
    assert len(wide_hdr) + 1 + len(wide_body) <= 24
    assert any("│" in ln for ln in wide_body[2:])
    for ln in [*wide_hdr, *wide_body]:
        assert _display_width(ln) <= 120, f"Wide line exceeded 120 cols: {ln!r}"

    # Smart jump unit check
    assert state.active_tier == "free"
    state.set_search_query("gpt-5.6-sol")
    assert state.active_tier == "paid"
    state.set_search_query("")

    # Narrow 64x18 rendering across all 4 views & both languages never exceeds width or height
    for lang in ("zh", "en"):
        session.lang = lang
        for main_idx in (0, 12):
            state.main_idx = main_idx
            lines = _plain_lines(state.render_main(64, 18))
            assert len(lines) <= 18
            for ln in lines:
                assert _display_width(ln) <= 64, f"Main line exceeded 64 cols: {ln!r}"

        state.open_provider("executor")
        prov_lines = _plain_lines(state.render_provider(64, 18))
        assert len(prov_lines) <= 18
        for ln in prov_lines:
            assert _display_width(ln) <= 64, f"Provider line exceeded 64 cols: {ln!r}"

        state.open_model("executor")
        for q in ("", "no-such-model-xyz"):
            state.set_search_query(q)
            hdr_lines = _plain_lines(state.render_model_header(64))
            body_lines = _plain_lines(state.render_model_body(64, 18))
            assert len(hdr_lines) == 1
            assert ("免费" in body_lines[0] and "付费" in body_lines[0]) or (
                "Free" in body_lines[0] and "Paid" in body_lines[0]
            )
            assert body_lines[1].startswith("─")
            assert len(hdr_lines) + 1 + len(body_lines) <= 18
            for ln in [*hdr_lines, *body_lines]:
                assert _display_width(ln) <= 64, f"Model line exceeded 64 cols: {ln!r}"

        # Point executor to a model with efforts so effort view has options
        set_cli_config_value("executor.provider", "codex")
        set_cli_config_value("executor.model", "gpt-5.6-sol")
        state._reload_cfg()
        assert state.open_effort("executor") is True
        eff_lines = _plain_lines(state.render_effort(64, 18))
        assert len(eff_lines) <= 18
        for ln in eff_lines:
            assert _display_width(ln) <= 64, f"Effort line exceeded 64 cols: {ln!r}"

    # Empty state (0 live models) never shows builtin models
    monkeypatch.setattr(settings_app_mod, "discover_live_model_catalog", lambda *a, **kw: [])
    empty_state = SettingsAppState(session)
    empty_state.open_model("executor")
    empty_text = "\n".join(_plain_lines(empty_state.render_model_body(120, 24)))
    assert "No live models found" in empty_text
    assert "gpt-5.6-luna" not in empty_text


@pytest.mark.enable_socket
def test_dual_effort_app_lists_and_selects_both_roles_independently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from irh.application.shell.settings_app import DualEffortAppState, run_effort_app

    cfg_path = tmp_path / "config.json"
    fake_home = tmp_path / "fake_home"
    _setup_fake_home_cli_files(fake_home)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(cfg_path))
    capabilities_mod.reset_live_catalog_caches()
    _mock_zen_http(monkeypatch)

    # Executor: codex:gpt-5.6-sol (default, low, medium, high, xhigh)
    # Reviewer: opencode:deepseek-v4-pro (default, low, high)
    set_cli_config_value("executor.provider", "codex")
    set_cli_config_value("executor.model", "gpt-5.6-sol")
    set_cli_config_value("reviewer.provider", "opencode")
    set_cli_config_value("reviewer.model", "deepseek-v4-pro")

    session = InteractiveShellSession(
        workspace_path=None,
        console=Console(file=StringIO(), force_terminal=False, width=120),
        lang="zh",
    )

    state = DualEffortAppState(session)
    assert [k for k, _ in state.options_for("executor")] == [
        "default",
        "low",
        "medium",
        "high",
        "xhigh",
    ]
    assert [k for k, _ in state.options_for("reviewer")] == ["default", "low", "high"]

    for cols, rows in ((100, 24), (58, 20)):
        for lang in ("zh", "en"):
            session.lang = lang
            lines = _plain_lines(state.render(cols, rows))
            assert len(lines) <= rows
            joined = "\n".join(lines)
            assert "gpt-5.6-sol" in joined
            assert "deepseek-v4-pro" in joined
            for ln in lines:
                assert _display_width(ln) <= cols, f"Effort picker exceeded {cols} cols: {ln!r}"

    # Interactive selection:
    # 1. In Executor column: Down x2 (default -> low -> medium) + Enter -> saves 'medium'
    # 2. Tab -> switches to Reviewer column
    # 3. Down x2 (default -> low -> high) + Enter -> saves 'high'
    # 4. Esc -> exits cleanly
    session.lang = "en"
    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=_SizedDummyOutput(rows=24, columns=100)):
            pipe.send_text("\x1b[B\x1b[B\r\t\x1b[B\x1b[B\r\x1b")
            final_state = run_effort_app(session)

    assert final_state.changed is True
    cfg = load_effective_cli_config()
    assert cfg.executor.reasoning_effort == "medium"
    assert cfg.reviewer.reasoning_effort == "high"

    # Model with zero configurable efforts reports non-configurable without crashing
    set_cli_config_value("reviewer.model", "big-pickle")
    no_eff_state = DualEffortAppState(session, initial_role="reviewer")
    assert no_eff_state.options_for("reviewer") == []
    assert no_eff_state.confirm() is False
    assert "no configurable reasoning effort" in no_eff_state.status_message


def test_model_search_multi_token_highlighting_and_matched_counts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "fake_home"))
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(tmp_path / "config.json"))

    catalog = [
        LiveModelEntry(
            provider="ollama",
            model="qwen2.5:14b",
            tier="free",
            source="live-sync",
            efforts=(),
        ),
        LiveModelEntry(
            provider="opencode",
            model="opencode/big-pickle",
            tier="free",
            source="live-sync",
            efforts=(),
        ),
        LiveModelEntry(
            provider="opencode",
            model="opencode/deepseek-v4.1-flash-free",
            tier="free",
            source="live-sync",
            efforts=(),
        ),
        LiveModelEntry(
            provider="openrouter",
            model="deepseek/deepseek-r1:free",
            tier="free",
            source="live-sync",
            efforts=("low", "medium", "high"),
        ),
        LiveModelEntry(
            provider="openrouter",
            model="anthropic/claude-sonnet-4",
            tier="paid",
            source="live-sync",
            efforts=(),
        ),
        LiveModelEntry(
            provider="codex",
            model="gpt-5.6-sol",
            tier="paid",
            source="live-sync",
            efforts=("low", "medium", "high", "xhigh"),
        ),
        LiveModelEntry(
            provider="cline",
            model="cline-pass/claude-sonnet-4.5",
            tier="paid",
            source="live-sync",
            billing="subscription",
            efforts=(),
        ),
        LiveModelEntry(
            provider="opencode",
            model="opencode/deepseek-v4-pro",
            tier="paid",
            source="live-sync",
            efforts=("low", "high"),
        ),
    ]
    monkeypatch.setattr(settings_app_mod, "discover_live_model_catalog", lambda *a, **kw: list(catalog))

    session = InteractiveShellSession(
        workspace_path=None,
        console=Console(file=StringIO(), force_terminal=False, width=120),
        lang="zh",
    )
    state = SettingsAppState(session, standalone_model=True, initial_target="executor")
    state.open_model("executor", target="executor")

    # Multi-token searches across provider, model, tier (en & zh), effort, and cline pass
    state.set_search_query("openrouter deepseek")
    assert [e.model for e in state.filtered_tier_models("free")] == ["deepseek/deepseek-r1:free"]
    assert state.filtered_tier_models("paid") == []
    assert state.active_tier == "free"

    # Matched/total counts and highlighted style segments render without overflowing
    for cols, rows in ((120, 24), (64, 18)):
        for lang in ("zh", "en"):
            session.lang = lang
            hdr_ft = state.render_model_header(cols)
            body_ft = state.render_model_body(cols, rows)
            body_txt = "".join(t for _, t in body_ft)
            assert "1/4" in body_txt
            assert "0/4" in body_txt or "Free" in body_txt or "免费" in body_txt
            assert any(st in ("class:match", "class:selected-match") for st, _ in body_ft)
            for ln in [*_plain_lines(hdr_ft), *_plain_lines(body_ft)]:
                assert _display_width(ln) <= cols

    state.set_search_query("codex xhigh")
    assert [e.model for e in state.filtered_tier_models("paid")] == ["gpt-5.6-sol"]
    assert state.active_tier == "paid"

    state.set_search_query("free big")
    assert [e.model for e in state.filtered_tier_models("free")] == ["opencode/big-pickle"]

    state.set_search_query("免费 big")
    assert [e.model for e in state.filtered_tier_models("free")] == ["opencode/big-pickle"]

    state.set_search_query("cline pass")
    assert [e.model for e in state.filtered_tier_models("paid")] == ["cline-pass/claude-sonnet-4.5"]


@pytest.mark.enable_socket
def test_run_model_app_interactive_search_navigation_role_cycle_and_save(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from irh.application.shell.settings_app import run_model_app

    cfg_path = tmp_path / "config.json"
    fake_home = tmp_path / "fake_home"
    _setup_fake_home_cli_files(fake_home)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(cfg_path))
    capabilities_mod.reset_live_catalog_caches()
    _mock_zen_http(monkeypatch)

    ws = tmp_path / "ws_model_picker"
    init_workspace(ws, mode=WorkspaceMode.FIXTURE)

    session = InteractiveShellSession(
        workspace_path=ws,
        console=Console(file=StringIO(), force_terminal=False, width=120),
        lang="zh",
    )

    # 1. Pre-filled query + Ctrl+T role cycling (executor -> reviewer -> both) + double Esc exits cleanly
    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=_SizedDummyOutput(rows=24, columns=120)):
            pipe.send_text("\x14\x14\x1b\x1b")
            cancelled_state = run_model_app(
                session,
                initial_target="executor",
                initial_query="deepseek",
            )

    assert cancelled_state.model_target == "both"
    assert cancelled_state.model_changed is False
    assert cancelled_state.search_query == ""

    # 2. Type multi-token query ('codex gpt'): default active executor 'gpt-5.6-sol' is pinned at index 0,
    #    so Ctrl+N down -> Ctrl+P up -> Ctrl+N down selects 'gpt-5.6-luna', Enter saves model in workspace scope
    #    and chains into effort picker ('high' = Down x3 + Enter).
    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=_SizedDummyOutput(rows=24, columns=120)):
            pipe.send_text("codex gpt\x0e\x10\x0e\r\x1b[B\x1b[B\x1b[B\r")
            saved_state = run_model_app(session, initial_target="reviewer")

    assert saved_state.model_changed is True
    assert saved_state.effort_changed is True
    assert saved_state.selected_entry is not None
    assert saved_state.selected_entry.model == "gpt-5.6-luna"
    cfg = load_effective_cli_config(workspace_path=ws)
    assert cfg.reviewer.provider == "codex"
    assert cfg.reviewer.model == "gpt-5.6-luna"
    assert cfg.reviewer.reasoning_effort == "high"


def test_cmd_model_tty_dispatch_and_multitoken_table_filter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import irh.application.shell.settings_tui as settings_tui_mod

    monkeypatch.setenv("HOME", str(tmp_path / "fake_home"))
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(tmp_path / "config.json"))

    catalog = [
        LiveModelEntry(
            provider="opencode",
            model="opencode/big-pickle",
            tier="free",
            source="live-sync",
            efforts=(),
        ),
        LiveModelEntry(
            provider="openrouter",
            model="deepseek/deepseek-r1:free",
            tier="free",
            source="live-sync",
            efforts=("low", "high"),
        ),
        LiveModelEntry(
            provider="opencode",
            model="opencode/deepseek-v4-pro",
            tier="paid",
            source="live-sync",
            efforts=("low", "high"),
        ),
    ]
    discover_calls = 0

    def _spy_discover(*_a: Any, **_kw: Any) -> list[LiveModelEntry]:
        nonlocal discover_calls
        discover_calls += 1
        return list(catalog)

    monkeypatch.setattr(settings_tui_mod, "discover_live_model_catalog", _spy_discover)
    monkeypatch.setattr(settings_app_mod, "discover_live_model_catalog", _spy_discover)

    launched: list[dict[str, Any]] = []

    def _fake_run_model_app(
        sess: Any,
        *,
        initial_role: str = "executor",
        initial_target: Any = None,
        initial_query: str = "",
        initial_tier: Any = None,
    ) -> SettingsAppState:
        launched.append(
            {
                "initial_role": initial_role,
                "initial_target": initial_target,
                "initial_query": initial_query,
                "initial_tier": initial_tier,
            }
        )
        st = SettingsAppState(sess, standalone_model=True, initial_target=initial_target or "executor")
        st.model_changed = True
        return st

    monkeypatch.setattr(settings_tui_mod, "run_model_app", _fake_run_model_app)

    out_buf = StringIO()
    session = InteractiveShellSession(
        workspace_path=None,
        console=Console(file=out_buf, force_terminal=False, width=120),
        lang="en",
    )

    # TTY dispatch routes bare /model, role target, search keyword, and free-form query to run_model_app
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)

    session.handle_line("/model")
    session.handle_line("/model reviewer")
    session.handle_line("/model both")
    session.handle_line("/model search openrouter deepseek")
    session.handle_line("/model reviewer search pro")
    session.handle_line("/model opencode big")

    assert launched == [
        {"initial_role": "executor", "initial_target": "executor", "initial_query": "", "initial_tier": None},
        {"initial_role": "executor", "initial_target": "reviewer", "initial_query": "", "initial_tier": None},
        {"initial_role": "executor", "initial_target": "both", "initial_query": "", "initial_tier": None},
        {"initial_role": "executor", "initial_target": "executor", "initial_query": "openrouter deepseek", "initial_tier": None},
        {"initial_role": "executor", "initial_target": "reviewer", "initial_query": "pro", "initial_tier": None},
        {"initial_role": "executor", "initial_target": "executor", "initial_query": "opencode big", "initial_tier": None},
    ]
    assert "Updated executor" in out_buf.getvalue()
    assert discover_calls == 6

    # /model free still renders static table in TTY without launching run_model_app
    out_buf.truncate(0)
    out_buf.seek(0)
    launched.clear()
    session.handle_line("/model free")
    assert launched == []
    assert "Free Models" in out_buf.getvalue()

    # Non-TTY multi-token /model search & /model kw1 kw2 filter static catalog tables
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr("sys.stdout.isatty", lambda: False)

    out_buf.truncate(0)
    out_buf.seek(0)
    session.handle_line("/model openrouter deepseek")
    table_out = out_buf.getvalue().split("Numbered Model Selector Catalog", 1)[1]
    assert "deepseek/deepseek-r1:free" in table_out
    assert "opencode/big-pickle" not in table_out
    assert "opencode/deepseek-v4-pro" not in table_out

    out_buf.truncate(0)
    out_buf.seek(0)
    session.handle_line("/model search opencode pro")
    search_out = out_buf.getvalue().split("Numbered Model Selector Catalog", 1)[1]
    assert "opencode/deepseek-v4-pro" in search_out
    assert "deepseek/deepseek-r1:free" not in search_out


def test_model_picker_marks_both_executor_and_reviewer_roles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "fake_home"))
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(tmp_path / "config.json"))

    catalog = [
        LiveModelEntry(
            provider="opencode",
            model="opencode/big-pickle",
            tier="free",
            source="live-sync",
            efforts=(),
        ),
        LiveModelEntry(
            provider="opencode",
            model="opencode/deepseek-v4.1-flash-free",
            tier="free",
            source="live-sync",
            efforts=(),
        ),
        LiveModelEntry(
            provider="codex",
            model="gpt-5.6-sol",
            tier="paid",
            source="live-sync",
            efforts=("low", "high"),
        ),
    ]
    monkeypatch.setattr(settings_app_mod, "discover_live_model_catalog", lambda *a, **kw: list(catalog))

    set_cli_config_value("executor.provider", "codex")
    set_cli_config_value("executor.model", "gpt-5.6-sol")
    set_cli_config_value("reviewer.provider", "opencode")
    set_cli_config_value("reviewer.model", "deepseek-v4.1-flash-free")

    session = InteractiveShellSession(
        workspace_path=None,
        console=Console(file=StringIO(), force_terminal=False, width=120),
        lang="zh",
    )
    state = SettingsAppState(session, standalone_model=True, initial_target="executor")
    state.open_model("executor", target="executor")

    # Wide 120x24 shows BOTH Executor and Reviewer badges simultaneously
    wide_zh = "\n".join(_plain_lines(state.render_model_body(120, 24)))
    assert "★[执行]" in wide_zh
    assert "★[审计]" in wide_zh

    session.lang = "en"
    wide_en = "\n".join(_plain_lines(state.render_model_body(120, 24)))
    assert "★[EXEC]" in wide_en
    assert "★[REV]" in wide_en

    # Narrow 64x18 also respects column width while marking active role on current tab
    for lang, expected_free_tag, expected_paid_tag in (
        ("zh", "★[审计]", "★[执行]"),
        ("en", "★[REV]", "★[EXEC]"),
    ):
        session.lang = lang
        state.active_tier = "free"
        free_lines = _plain_lines(state.render_model_body(64, 18))
        assert expected_free_tag in "\n".join(free_lines)
        for ln in free_lines:
            assert _display_width(ln) <= 64

        state.active_tier = "paid"
        paid_lines = _plain_lines(state.render_model_body(64, 18))
        assert expected_paid_tag in "\n".join(paid_lines)
        for ln in paid_lines:
            assert _display_width(ln) <= 64

    # When both roles use the exact same model, show combined badge
    set_cli_config_value("reviewer.provider", "codex")
    set_cli_config_value("reviewer.model", "gpt-5.6-sol")
    state._reload_cfg()
    session.lang = "zh"
    assert "★[执行+审计]" in "\n".join(_plain_lines(state.render_model_body(120, 24)))
    session.lang = "en"
    assert "★[EXEC+REV]" in "\n".join(_plain_lines(state.render_model_body(120, 24)))


def test_model_picker_and_table_pin_configured_models_to_top(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import irh.application.shell.settings_tui as settings_tui_mod
    import irh.application.shell.terminal_io as terminal_io_mod

    monkeypatch.setenv("HOME", str(tmp_path / "fake_home"))
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(tmp_path / "config.json"))

    catalog = [
        LiveModelEntry(
            provider="ollama",
            model="qwen2.5:14b",
            tier="free",
            source="live-sync",
            efforts=(),
        ),
        LiveModelEntry(
            provider="opencode",
            model="opencode/big-pickle",
            tier="free",
            source="live-sync",
            efforts=(),
        ),
        LiveModelEntry(
            provider="opencode",
            model="opencode/zeta-exec",
            tier="free",
            source="live-sync",
            efforts=(),
        ),
        LiveModelEntry(
            provider="opencode",
            model="opencode/zeta-rev",
            tier="free",
            source="live-sync",
            efforts=(),
        ),
        LiveModelEntry(
            provider="codex",
            model="gpt-5.6-alpha",
            tier="paid",
            source="live-sync",
            efforts=("low", "high"),
        ),
        LiveModelEntry(
            provider="openrouter",
            model="z-vendor/omega-paid",
            tier="paid",
            source="live-sync",
            efforts=(),
        ),
    ]
    monkeypatch.setattr(settings_app_mod, "discover_live_model_catalog", lambda *a, **kw: list(catalog))
    monkeypatch.setattr(settings_tui_mod, "discover_live_model_catalog", lambda *a, **kw: list(catalog))
    monkeypatch.setattr(terminal_io_mod, "discover_live_model_catalog", lambda *a, **kw: list(catalog))

    set_cli_config_value("executor.provider", "opencode")
    set_cli_config_value("executor.model", "opencode/zeta-exec")
    set_cli_config_value("reviewer.provider", "opencode")
    set_cli_config_value("reviewer.model", "opencode/zeta-rev")

    out_buf = StringIO()
    session = InteractiveShellSession(
        workspace_path=None,
        console=Console(file=out_buf, force_terminal=False, width=120),
        lang="zh",
    )
    state = SettingsAppState(session, standalone_model=True, initial_target="executor")
    state.open_model("executor", target="executor")

    # Executor pinned #1, Reviewer pinned #2, remaining models keep sorted order
    assert [e.model for e in state.filtered_tier_models("free")] == [
        "opencode/zeta-exec",
        "opencode/zeta-rev",
        "qwen2.5:14b",
        "opencode/big-pickle",
    ]

    # Filtered search still excludes non-matching active models while pinning matching active models
    state.set_search_query("opencode")
    assert [e.model for e in state.filtered_tier_models("free")] == [
        "opencode/zeta-exec",
        "opencode/zeta-rev",
        "opencode/big-pickle",
    ]
    state.set_search_query("ollama")
    assert [e.model for e in state.filtered_tier_models("free")] == ["qwen2.5:14b"]
    state.set_search_query("")

    # Single model used for both roles pins to index 0 ahead of all others
    set_cli_config_value("executor.provider", "openrouter")
    set_cli_config_value("executor.model", "z-vendor/omega-paid")
    set_cli_config_value("reviewer.provider", "openrouter")
    set_cli_config_value("reviewer.model", "z-vendor/omega-paid")
    state._reload_cfg()
    assert [e.model for e in state.filtered_tier_models("paid")] == [
        "z-vendor/omega-paid",
        "gpt-5.6-alpha",
    ]

    # Restore dual free pinning and check static /model table & slash completion order
    set_cli_config_value("executor.provider", "opencode")
    set_cli_config_value("executor.model", "opencode/zeta-exec")
    set_cli_config_value("reviewer.provider", "opencode")
    set_cli_config_value("reviewer.model", "opencode/zeta-rev")

    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr("sys.stdout.isatty", lambda: False)
    out_buf.truncate(0)
    out_buf.seek(0)
    session.handle_line("/model")
    rendered = out_buf.getvalue()
    assert rendered.index("zeta-exec") < rendered.index("zeta-rev") < rendered.index("qwen2.5:14b")

    stage2_models = [c[1] for c in session.filter_slash_candidates("/model executor ", limit=None)]
    assert stage2_models[:2] == ["opencode:opencode/zeta-exec", "opencode:opencode/zeta-rev"]
