"""Unit tests for real-time Free/Paid model catalog discovery, pricing, sorting, and commands."""

from __future__ import annotations

import io
import json
import sqlite3
from pathlib import Path

import pytest
from rich.console import Console
from typer.testing import CliRunner

import irh.infrastructure.executors.capabilities as capabilities_mod
from irh.application.auth_manager import configure_api_endpoint, remove_endpoint_credentials
from irh.application.cli_config import register_custom_model
from irh.application.interactive_shell import InteractiveShellSession
from irh.cli.main import app
from irh.infrastructure.executors.capabilities import (
    classify_model_tier,
    discover_live_model_catalog,
    discover_model_reasoning_efforts,
    get_effective_provider_models,
    get_last_catalog_statuses,
    split_live_model_catalog,
)


def _reset_catalog_caches() -> None:
    capabilities_mod.reset_live_catalog_caches()


def _write_opencode_db_v3(home: Path) -> None:
    db_path = home / ".local" / "share" / "opencode" / "opencode.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    v3_body = {
        "opencode": {
            "models": {
                "big-pickle": {
                    "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}},
                    "capabilities": {"reasoning": {"supported": True, "effort": ["low", "high"]}},
                },
                "claude-sonnet-4": {
                    "cost": {"text": {"input": {"price": 3.0}, "output": {"price": 15.0}}},
                    "capabilities": {"reasoning": {"supported": False}},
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


def test_empty_home_and_offline_remote_never_leak_builtin_or_stale_local_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reset_catalog_caches()
    fake_home = tmp_path / "empty_home"
    _write_opencode_db_v3(fake_home)
    cline_provs = fake_home / ".cline" / "data" / "settings" / "providers.json"
    cline_provs.parent.mkdir(parents=True, exist_ok=True)
    cline_provs.write_text(
        json.dumps({"providers": {"cline": {"settings": {"model": "cline-free/stale-model"}}}}),
        encoding="utf-8",
    )

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setenv("IRH_CREDENTIALS_PATH", str(tmp_path / "credentials.json"))
    monkeypatch.delenv("IRH_OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(
        capabilities_mod,
        "_http_get_json",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("network unreachable")),
    )

    entries = discover_live_model_catalog(include_cli_probe=False, force_refresh=True)
    assert entries == []
    statuses = get_last_catalog_statuses()
    assert statuses["opencode"].source == "error"
    assert statuses["cline"].source == "error"
    assert statuses["openrouter"].source == "unconfigured"

    for prov in ("codex", "opencode", "cline", "openrouter", "api", "ollama"):
        assert (
            get_effective_provider_models(prov, include_builtin=False, include_cli_probe=False)
            == []
        )
        # Default include_builtin=True preserves security guardrails
        assert len(get_effective_provider_models(prov, include_cli_probe=False)) >= 1


def test_opencode_zen_remote_chat_filtering_and_cache_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reset_catalog_caches()
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setenv("IRH_CREDENTIALS_PATH", str(tmp_path / "credentials.json"))

    zen_batches = [
        {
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
                    "capabilities": {
                        "reasoning": {"supported": True, "effort": ["low", "high", "max"]}
                    },
                },
                {
                    "id": "deepseek-v4-pro",
                    "recommended_api": "chat-completions",
                    "cost": {"text": {"input": {"price": 1.25}, "output": {"price": 5.0}}},
                    "capabilities": {"reasoning": {"supported": True, "effort": ["low", "high"]}},
                },
                # Non-chat or non-chat-completions protocols excluded under 1A:
                {
                    "id": "jev-1.13-free",
                    "recommended_api": "systemone",
                    "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}},
                },
                {
                    "id": "gpt-6-astra",
                    "recommended_api": "responses",
                    "cost": {"text": {"input": {"price": 2.5}, "output": {"price": 10.0}}},
                },
                {
                    "id": "claude-opus-5",
                    "recommended_api": "messages",
                    "cost": {"text": {"input": {"price": 5.0}, "output": {"price": 25.0}}},
                },
                {
                    "id": "gemini-4-argon",
                    "recommended_api": "interactions",
                    "cost": {"text": {"input": {"price": 1.0}, "output": {"price": 4.0}}},
                },
                {
                    "id": "embed-large-v1",
                    "recommended_api": "embeddings",
                },
            ],
        },
        {
            "object": "list",
            "data": [
                {
                    "id": "big-pickle",
                    "recommended_api": "chat-completions",
                    "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}},
                    "capabilities": {"reasoning": {"supported": False}},
                },
            ],
        },
    ]

    fetch_urls: list[str] = []

    def _fake_get(url: str, **_kwargs: object) -> object:
        fetch_urls.append(url)
        return zen_batches.pop(0)

    monkeypatch.setattr(capabilities_mod, "_http_get_json", _fake_get)

    entries = discover_live_model_catalog(providers=["opencode"], force_refresh=True)
    assert fetch_urls == ["https://opencode.ai/zen/v1/models"]
    assert [(e.model, e.tier) for e in entries] == [
        ("big-pickle", "free"),
        ("deepseek-v4.1-flash-free", "free"),
        ("deepseek-v4-pro", "paid"),
    ]
    by_model = {e.model: e for e in entries}
    assert by_model["deepseek-v4.1-flash-free"].efforts == ("low", "high", "max")
    assert by_model["deepseek-v4-pro"].input_cost == 1.25
    assert by_model["deepseek-v4-pro"].output_cost == 5.0
    assert discover_model_reasoning_efforts("opencode", "deepseek-v4.1-flash-free") == [
        "low",
        "high",
        "max",
    ]
    assert discover_model_reasoning_efforts("opencode", "opencode/deepseek-v4-pro") == [
        "low",
        "high",
    ]
    assert get_last_catalog_statuses()["opencode"].source == "remote-api"

    # Cached read when force_refresh=False should not hit network again
    entries_cached = discover_live_model_catalog(providers=["opencode"], force_refresh=False)
    assert len(entries_cached) == 3
    assert len(fetch_urls) == 1

    # force_refresh=True clears cache and re-fetches live endpoint
    entries_refreshed = discover_live_model_catalog(providers=["opencode"], force_refresh=True)
    assert [e.model for e in entries_refreshed] == ["big-pickle"]
    assert len(fetch_urls) == 2


def test_cline_and_codex_live_remote_discovery_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reset_catalog_caches()
    home = tmp_path / "home_cc"
    codex_dir = home / ".codex"
    codex_dir.mkdir(parents=True)
    (codex_dir / "models_cache.json").write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "gpt-5.6-sol",
                        "visibility": "list",
                        "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setenv("IRH_CREDENTIALS_PATH", str(tmp_path / "credentials.json"))
    monkeypatch.delenv("IRH_CODEX_API_KEY", raising=False)
    monkeypatch.delenv("CODEX_API_KEY", raising=False)

    def _fake_get(url: str, **kwargs: object) -> object:
        if "recommended-models" in url:
            return {
                "free": [{"id": "cline-free/nemotron-3.5-super-vl"}],
                "clinePass": [{"id": "cline-pass/muse-spark-1.3-contributor"}],
                "recommended": [{"id": "anthropic/claude-sonnet-5.5"}],
                "clineCloud": [],
            }
        if url.endswith("api.openai.com/v1/models"):
            headers = kwargs.get("headers") or {}
            assert headers.get("Authorization") == "Bearer sk-codex-live-123"
            return {
                "data": [
                    {"id": "gpt-5.6-api"},
                    {"id": "text-embedding-3-small"},
                    {"id": "whisper-1"},
                ]
            }
        raise RuntimeError(f"Unexpected URL: {url}")

    monkeypatch.setattr(capabilities_mod, "_http_get_json", _fake_get)

    # Without Codex API key: Cline uses remote-api (recommended-models only), Codex reads local models_cache.json (cli-cache)
    entries = discover_live_model_catalog(providers=["cline", "codex"], force_refresh=True)
    cline_free = [e.model for e in entries if e.provider == "cline" and e.tier == "free"]
    cline_paid = [e.model for e in entries if e.provider == "cline" and e.tier == "paid"]
    assert cline_free == ["cline-free/nemotron-3.5-super-vl"]
    assert cline_paid == [
        "anthropic/claude-sonnet-5.5",
        "cline-pass/muse-spark-1.3-contributor",
    ]
    assert [e.model for e in entries if e.provider == "codex"] == ["gpt-5.6-sol"]
    assert get_last_catalog_statuses()["cline"].source == "remote-api"
    assert (
        get_last_catalog_statuses()["cline"].endpoint
        == "https://api.cline.bot/api/v1/ai/cline/recommended-models"
    )
    assert get_last_catalog_statuses()["codex"].source == "cli-cache"

    # With Codex API key configured: Codex queries remote /v1/models and filters non-chat models
    configure_api_endpoint("sk-codex-live-123", provider="codex")
    codex_api_entries = discover_live_model_catalog(providers=["codex"], force_refresh=True)
    assert [e.model for e in codex_api_entries] == ["gpt-5.6-api"]
    assert get_last_catalog_statuses()["codex"].source == "remote-api"
    remove_endpoint_credentials("codex")


def test_openrouter_live_catalog_key_gated_filtering_pricing_and_reasoning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reset_catalog_caches()
    monkeypatch.setenv("HOME", str(tmp_path / "home_or"))
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setenv("IRH_CREDENTIALS_PATH", str(tmp_path / "credentials.json"))
    monkeypatch.delenv("IRH_OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    requested_urls: list[str] = []

    def _fake_get(url: str, **kwargs: object) -> object:
        requested_urls.append(url)
        headers = kwargs.get("headers") or {}
        assert headers.get("Authorization") == "Bearer sk-or-v1-live-test-1234"
        assert headers.get("X-Title") == "Industry Research Harness (IRH)"
        return {
            "data": [
                {
                    "id": "deepseek/deepseek-r1:free",
                    "architecture": {"output_modalities": ["text"]},
                    "pricing": {"prompt": "0", "completion": "0"},
                    "supported_parameters": ["reasoning", "temperature"],
                },
                {
                    "id": "anthropic/claude-sonnet-4",
                    "architecture": {"output_modalities": ["text"]},
                    "pricing": {"prompt": "0.000003", "completion": "0.000015"},
                    "supported_parameters": ["temperature", "max_tokens"],
                },
                {
                    "id": "openrouter/auto",
                    "architecture": {"output_modalities": ["text"]},
                    "pricing": {"prompt": "-1", "completion": "-1"},
                },
                {
                    "id": "black-forest-labs/flux-pro",
                    "architecture": {"output_modalities": ["image"]},
                    "pricing": {"prompt": "0", "completion": "0"},
                },
                {
                    "id": "openai/text-embedding-3-large",
                    "architecture": {"output_modalities": ["embedding"]},
                    "pricing": {"prompt": "0.00000013", "completion": "0"},
                },
            ]
        }

    monkeypatch.setattr(capabilities_mod, "_http_get_json", _fake_get)

    # Without key: unconfigured and zero network requests
    unconf = discover_live_model_catalog(providers=["openrouter"], force_refresh=True)
    assert unconf == []
    assert requested_urls == []
    assert get_last_catalog_statuses()["openrouter"].source == "unconfigured"

    # With key: queries /models, splits free/paid, removes routers/image/embeddings, detects reasoning
    configure_api_endpoint("sk-or-v1-live-test-1234", provider="openrouter")
    entries = discover_live_model_catalog(providers=["openrouter"], force_refresh=True)
    assert requested_urls == ["https://openrouter.ai/api/v1/models"]
    assert [(e.model, e.tier, e.efforts) for e in entries] == [
        ("deepseek/deepseek-r1:free", "free", ("low", "medium", "high")),
        ("anthropic/claude-sonnet-4", "paid", ()),
    ]
    assert discover_model_reasoning_efforts("openrouter", "deepseek/deepseek-r1:free") == [
        "low",
        "medium",
        "high",
    ]
    assert discover_model_reasoning_efforts("openrouter", "anthropic/claude-sonnet-4") == []
    assert get_last_catalog_statuses()["openrouter"].source == "remote-api"
    remove_endpoint_credentials("openrouter")


def test_classify_model_tier_rules() -> None:
    assert classify_model_tier("opencode", "opencode/any", cost=(0.0, 0.0)) == "free"
    assert classify_model_tier("opencode", "opencode/any-free", cost=(0.5, 1.0)) == "paid"
    assert classify_model_tier("ollama", "qwen2.5:14b") == "free"
    assert classify_model_tier("cline", "cline-free/deepseek-v4.1-flash") == "free"
    assert classify_model_tier("opencode", "magpie/opencode-zen-free/big-pickle") == "free"
    assert classify_model_tier("opencode", "opencode/glm-5.3-flash-free") == "free"
    assert classify_model_tier("api", "deepseek/r1:free") == "free"
    assert classify_model_tier("codex", "gpt-5.6-sol") == "paid"
    assert classify_model_tier("api", "gpt-4o") == "paid"


def test_live_catalog_sorting_and_cli_slash_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reset_catalog_caches()
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setenv("IRH_CREDENTIALS_PATH", str(tmp_path / "credentials.json"))

    # Deliberately out-of-order mixed providers & models across all 5 providers
    mixed_live: dict[str, list[str]] = {
        "opencode": ["opencode/zeta-paid", "opencode/alpha-free"],
        "codex": ["gpt-5.6-sol", "gpt-4.1"],
        "cline": ["z-ai/glm-5.3-flash", "cline-free/alpha-contrib"],
        "ollama": ["qwen2.5:14b", "llama3.3"],
        "api": ["gpt-4o", "openrouter/beta:free"],
    }
    monkeypatch.setattr(
        capabilities_mod,
        "discover_live_provider_models",
        lambda prov, include_cli_probe=False, force_refresh=False: list(mixed_live.get(prov, [])),
    )

    entries = discover_live_model_catalog(include_cli_probe=True, force_refresh=True)
    free_list, paid_list = split_live_model_catalog(entries)

    assert [(e.provider, e.model) for e in free_list] == [
        ("api", "openrouter/beta:free"),
        ("cline", "cline-free/alpha-contrib"),
        ("ollama", "llama3.3"),
        ("ollama", "qwen2.5:14b"),
        ("opencode", "opencode/alpha-free"),
    ]
    assert [(e.provider, e.model) for e in paid_list] == [
        ("api", "gpt-4o"),
        ("cline", "z-ai/glm-5.3-flash"),
        ("codex", "gpt-4.1"),
        ("codex", "gpt-5.6-sol"),
        ("opencode", "opencode/zeta-paid"),
    ]
    # Combined catalog has Free before Paid
    assert entries == [*free_list, *paid_list]

    # Verify /model, /model free, /model paid output only live models, split and sorted
    out_buf = io.StringIO()
    con = Console(file=out_buf, force_terminal=False, width=140)
    session = InteractiveShellSession(workspace_path=None, console=con, lang="zh")

    session.handle_line("/model")
    full_out = out_buf.getvalue()
    assert "免费模型 (Free) — 共 5 个" in full_out
    assert "付费模型 (Paid) — 共 5 个" in full_out
    # Hardcoded builtin models not in mixed_live must NOT appear in catalog tables
    table_part = full_out.split("Numbered Model Selector Catalog", 1)[1]
    assert "gpt-5.6-luna" not in table_part
    assert "deepseek-v4.1-flash-free" not in table_part

    # English session /model output must not leak Chinese footer hints
    out_buf.truncate(0)
    out_buf.seek(0)
    en_session = InteractiveShellSession(workspace_path=None, console=con, lang="en")
    en_session.handle_line("/model")
    en_out = out_buf.getvalue()
    assert "Quick usage:" in en_out
    assert "快捷用法" not in en_out
    assert "关键词" not in en_out
    assert "双栏选择" not in en_out

    out_buf.truncate(0)
    out_buf.seek(0)
    session.handle_line("/model free")
    free_out = out_buf.getvalue()
    free_table = free_out.split("Numbered Model Selector Catalog", 1)[1]
    assert "免费模型 (Free)" in free_table
    assert "付费模型 (Paid)" not in free_table
    assert "openrouter/beta:free" in free_table
    assert "gpt-5.6-sol" not in free_table

    out_buf.truncate(0)
    out_buf.seek(0)
    session.handle_line("/model paid")
    paid_out = out_buf.getvalue()
    paid_table = paid_out.split("Numbered Model Selector Catalog", 1)[1]
    assert "付费模型 (Paid)" in paid_table
    assert "免费模型 (Free)" not in paid_table
    assert "gpt-5.6-sol" in paid_table
    assert "openrouter/beta:free" not in paid_table

    # Verify irh models list --json
    register_custom_model("codex", "custom-paid-x")
    runner = CliRunner()
    res = runner.invoke(app, ["models", "list", "--json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert [(x["provider"], x["model"]) for x in payload["free_models"]] == [
        ("api", "openrouter/beta:free"),
        ("cline", "cline-free/alpha-contrib"),
        ("ollama", "llama3.3"),
        ("ollama", "qwen2.5:14b"),
        ("opencode", "opencode/alpha-free"),
    ]
    assert [(x["provider"], x["model"]) for x in payload["paid_models"]] == [
        ("api", "gpt-4o"),
        ("cline", "z-ai/glm-5.3-flash"),
        ("codex", "custom-paid-x"),
        ("codex", "gpt-4.1"),
        ("codex", "gpt-5.6-sol"),
        ("opencode", "opencode/zeta-paid"),
    ]
    assert "builtin_models" not in payload["providers"]["codex"]
    assert "gpt-5.6-luna" not in payload["providers"]["codex"]["all_models"]
    assert "custom-paid-x" in payload["providers"]["codex"]["custom_models"]


def test_cline_live_catalog_limits_to_recommended_models_and_enriches_pricing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reset_catalog_caches()
    monkeypatch.setenv("HOME", str(tmp_path / "home_cline_merge"))
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setenv("IRH_CREDENTIALS_PATH", str(tmp_path / "credentials.json"))

    def _fake_get(url: str, **kwargs: object) -> object:
        if "recommended-models" in url:
            return {
                "free": [{"id": "cline-free/nemotron-3.5-super-vl"}],
                "clinePass": [{"id": "cline-pass/deepseek-v4.1-flash-1017"}],
                "recommended": [{"id": "anthropic/claude-sonnet-5.5"}],
                "clineCloud": [],
            }
        if url.endswith("/models"):
            return {
                "data": [
                    {
                        "id": "anthropic/claude-sonnet-5.5",
                        "pricing": {"prompt": "0.000003", "completion": "0.000015"},
                    },
                    {
                        "id": "deepseek/deepseek-v4.1-flash-1017",
                        "pricing": {"prompt": "0.00000028", "completion": "0.00000042"},
                    },
                    {
                        "id": "zero-cost/should-stay-paid",
                        "pricing": {"prompt": "0", "completion": "0"},
                    },
                    {"id": "text-embedding-3-small"},
                ]
            }
        raise RuntimeError(f"Unexpected URL: {url}")

    monkeypatch.setattr(capabilities_mod, "_http_get_json", _fake_get)
    entries = discover_live_model_catalog(providers=["cline"], force_refresh=True)
    by_id = {e.model: e for e in entries}

    assert [e.model for e in entries if e.tier == "free"] == [
        "cline-free/nemotron-3.5-super-vl",
    ]
    assert by_id["cline-free/nemotron-3.5-super-vl"].billing == "free"
    assert by_id["cline-pass/deepseek-v4.1-flash-1017"].tier == "paid"
    assert by_id["cline-pass/deepseek-v4.1-flash-1017"].billing == "subscription"
    assert by_id["anthropic/claude-sonnet-5.5"].tier == "paid"
    assert by_id["anthropic/claude-sonnet-5.5"].billing == "balance"
    assert by_id["anthropic/claude-sonnet-5.5"].input_cost == pytest.approx(3.0e-6)
    assert "deepseek/deepseek-v4.1-flash-1017" not in by_id
    assert "zero-cost/should-stay-paid" not in by_id
    assert "text-embedding-3-small" not in by_id
