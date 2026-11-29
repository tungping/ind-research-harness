"""Integration tests for IRH v0.5 CLI Phase 1:
- Version & shell completion readiness
- Workspace auto-discovery (upward cwd walk & config default_workspace)
- Dual-role model configuration (irh config show/get/set/unset)
- Provider/model catalog, probe, and custom model allowlist registration (irh models list/probe/add/remove)
- Porcelain workspace status overview (irh status)
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from irh import __version__
from irh.application.demo import run_multi_day_demo
from irh.cli.main import app
from irh.infrastructure.executors.capabilities import (
    UnsupportedModelError,
    validate_provider_and_model,
)
from irh.infrastructure.executors.subscribed import SubscribedAgentExecutor
from irh.infrastructure.executors.subscribed_reviewer import SubscribedReviewer

runner = CliRunner()


def test_cli_version_flag() -> None:
    res = runner.invoke(app, ["--version"])
    assert res.exit_code == 0
    assert "irh 0.6.1" in res.stdout


def test_cli_config_and_custom_models_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_cfg_file = tmp_path / "user_config" / "config.json"
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(user_cfg_file))

    # 1. Default config show
    res_show = runner.invoke(app, ["config", "show", "--json"])
    assert res_show.exit_code == 0
    data = json.loads(res_show.stdout)
    assert data["effective"]["executor"]["provider"] == "codex"
    assert data["effective"]["reviewer"]["provider"] == "opencode"
    assert data["effective"]["reviewer"]["model"] == "opencode/deepseek-v4.1-flash-free"

    # 2. Set executor to opencode and reviewer to glm-5.3-flash-free
    res_set1 = runner.invoke(app, ["config", "set", "executor.provider", "opencode", "--json"])
    assert res_set1.exit_code == 0
    res_set2 = runner.invoke(
        app,
        ["config", "set", "reviewer.model", "opencode/glm-5.3-flash-free", "--json"],
    )
    assert res_set2.exit_code == 0

    res_get = runner.invoke(app, ["config", "get", "reviewer.model"])
    assert res_get.exit_code == 0
    assert res_get.stdout.strip() == "opencode/glm-5.3-flash-free"

    # 3. Register a custom model via 'irh models add' and verify executor/reviewer allowlist
    custom_model_id = "opencode/custom-zen-researcher-free"
    with pytest.raises(UnsupportedModelError):
        validate_provider_and_model("opencode", custom_model_id)

    res_add = runner.invoke(app, ["models", "add", "opencode", custom_model_id, "--json"])
    assert res_add.exit_code == 0
    add_payload = json.loads(res_add.stdout)
    assert custom_model_id in add_payload["custom_models"]

    # Now validate_provider_and_model, SubscribedAgentExecutor, and SubscribedReviewer accept it
    validate_provider_and_model("opencode", custom_model_id)
    exec_inst = SubscribedAgentExecutor(provider="opencode", model=custom_model_id)
    rev_inst = SubscribedReviewer(provider="opencode", model=custom_model_id)
    assert exec_inst.model == custom_model_id
    assert rev_inst.model == custom_model_id

    # 4. List models shows custom model
    res_list = runner.invoke(app, ["models", "list", "--provider", "opencode", "--json"])
    assert res_list.exit_code == 0
    list_payload = json.loads(res_list.stdout)
    assert custom_model_id in list_payload["providers"]["opencode"]["custom_models"]

    # 5. Remove custom model and unset config
    res_rm = runner.invoke(app, ["models", "remove", "opencode", custom_model_id, "--json"])
    assert res_rm.exit_code == 0
    with pytest.raises(UnsupportedModelError):
        validate_provider_and_model("opencode", custom_model_id)

    res_unset = runner.invoke(app, ["config", "unset", "reviewer.model", "--json"])
    assert res_unset.exit_code == 0
    assert json.loads(res_unset.stdout)["effective_value"] == "opencode/deepseek-v4.1-flash-free"


def test_workspace_autodiscovery_and_status_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_cfg_file = tmp_path / "user_config" / "config.json"
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(user_cfg_file))

    demo_ws = tmp_path / "demo_ws"
    run_multi_day_demo(out_dir=demo_ws)

    # 1. Run 'irh status' from inside a subdirectory of demo_ws WITHOUT passing --workspace
    nested_dir = demo_ws / "reports"
    nested_dir.mkdir(exist_ok=True)
    monkeypatch.chdir(nested_dir)

    res_status = runner.invoke(app, ["status", "--json"])
    assert res_status.exit_code == 0, res_status.output
    status_data = json.loads(res_status.stdout)
    assert status_data["status"] == "OK"
    assert Path(status_data["workspace"]["path"]).resolve() == demo_ws.resolve()
    assert status_data["workspace"]["resolution_source"] == "cwd_autodiscovery"
    assert status_data["state"]["state_version"] == 4
    assert status_data["state"]["commit_count"] == 4
    assert status_data["state"]["active_by_kind"]["CLAIM"] >= 1
    assert status_data["state"]["validity_counts"]["RETRACTED"] >= 1
    assert status_data["materials"]["snapshots"] >= 2

    # 2.Also test human-readable Rich output of 'irh status'
    res_human = runner.invoke(app, ["status"])
    assert res_human.exit_code == 0
    assert f"IRH v{__version__} Workspace Status" in res_human.stdout
    assert "v4" in res_human.stdout

    # 3. Test default_workspace fallback when cwd is outside any workspace
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    monkeypatch.chdir(outside_dir)

    res_no_ws = runner.invoke(app, ["status", "--json"])
    assert res_no_ws.exit_code != 0

    runner.invoke(app, ["config", "set", "default_workspace", str(demo_ws)])
    res_def_ws = runner.invoke(app, ["status", "--json"])
    assert res_def_ws.exit_code == 0
    def_data = json.loads(res_def_ws.stdout)
    assert def_data["workspace"]["resolution_source"] == "config_default_workspace"
    assert Path(def_data["workspace"]["path"]).resolve() == demo_ws.resolve()

    # 4. Test workspace-scoped custom model registration (--scope workspace)
    ws_custom_model = "opencode/ws-scoped-zen-model-free"
    res_ws_add = runner.invoke(
        app,
        [
            "--workspace",
            str(demo_ws),
            "models",
            "add",
            "opencode",
            ws_custom_model,
            "--scope",
            "workspace",
            "--json",
        ],
    )
    assert res_ws_add.exit_code == 0
    # Rejected without workspace_path, accepted with workspace_path=demo_ws
    with pytest.raises(UnsupportedModelError):
        validate_provider_and_model("opencode", ws_custom_model, workspace_path=None)
    validate_provider_and_model("opencode", ws_custom_model, workspace_path=demo_ws)
    ws_exec = SubscribedAgentExecutor(
        provider="opencode", model=ws_custom_model, workspace_path=demo_ws
    )
    ws_rev = SubscribedReviewer(provider="opencode", model=ws_custom_model, workspace_path=demo_ws)
    assert ws_exec.model == ws_custom_model
    assert ws_rev.model == ws_custom_model
