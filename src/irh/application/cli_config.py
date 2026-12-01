"""v0.5 CLI Configuration, Dual-Model Profile Management, and Workspace Auto-Discovery."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

SUPPORTED_PROVIDERS = ("codex", "opencode", "cline", "openrouter", "api", "ollama")

VALID_CONFIG_KEYS = (
    "executor.provider",
    "executor.model",
    "executor.reasoning_effort",
    "reviewer.provider",
    "reviewer.model",
    "reviewer.reasoning_effort",
    "default_workspace",
    "tui.lang",
    "tui.live_on_startup",
    "tui.default_max_calls",
    "tui.confirm_commit",
    "tui.auto_search_when_empty",
    "tui.timeout_seconds",
    "security.llm_scope_classifier",
    "security.block_unsandboxed_cli",
)


class ModelRoleProfile(BaseModel):
    """Configuration for a single model role (Executor or Reviewer)."""

    model_config = ConfigDict(extra="forbid")

    provider: str
    model: str
    reasoning_effort: str | None = None


class TUIPreferences(BaseModel):
    """Persistent TUI and session defaults stored in user/workspace CLI config."""

    model_config = ConfigDict(extra="forbid")

    lang: str = "zh"
    live_on_startup: bool = False
    default_max_calls: int = 12
    confirm_commit: bool = False
    auto_search_when_empty: bool = True
    timeout_seconds: int = 300


class SecurityPreferences(BaseModel):
    """Security and prompt-injection guardrail preferences."""

    model_config = ConfigDict(extra="forbid")

    llm_scope_classifier: bool = False
    block_unsandboxed_cli: bool = False


class CLIConfig(BaseModel):
    """Effective hierarchical CLI configuration (user + workspace overrides)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = "v0.5.cli_config.v1"
    executor: ModelRoleProfile = Field(
        default_factory=lambda: ModelRoleProfile(
            provider="codex",
            model="gpt-5.6-sol",
            reasoning_effort=None,
        )
    )
    reviewer: ModelRoleProfile = Field(
        default_factory=lambda: ModelRoleProfile(
            provider="opencode",
            model="opencode/deepseek-v4.1-flash-free",
            reasoning_effort=None,
        )
    )
    default_workspace: str | None = None
    tui: TUIPreferences = Field(default_factory=TUIPreferences)
    security: SecurityPreferences = Field(default_factory=SecurityPreferences)
    custom_models: dict[str, list[str]] = Field(default_factory=dict)


def get_user_config_path() -> Path:
    """Resolve user-level CLI configuration file path."""
    env_override = os.environ.get("IRH_CLI_CONFIG_PATH", "").strip()
    if env_override:
        return Path(env_override).expanduser().resolve()
    xdg_config = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base_dir = Path(xdg_config).expanduser() if xdg_config else (Path.home() / ".config")
    return base_dir / "irh" / "config.json"


def get_workspace_config_override_path(workspace_path: Path) -> Path:
    """Resolve workspace-level CLI configuration override file path."""
    return workspace_path.resolve() / "irh_cli_config.json"


def _read_raw_json(path: Path) -> dict[str, Any]:
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_raw_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _merge_config_dicts(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = dict(json.loads(json.dumps(base)))
    for section in ("executor", "reviewer", "tui", "security"):
        if isinstance(override.get(section), dict):
            merged.setdefault(section, {})
            for k, v in override[section].items():
                if v is not None:
                    merged[section][k] = v
                elif k in merged[section] and k == "reasoning_effort":
                    merged[section][k] = None
    if "default_workspace" in override and override["default_workspace"] is not None:
        merged["default_workspace"] = override["default_workspace"]

    custom_models: dict[str, list[str]] = {}
    for src in (base.get("custom_models"), override.get("custom_models")):
        if isinstance(src, dict):
            for prov, models in src.items():
                p_low = str(prov).lower()
                bucket = custom_models.setdefault(p_low, [])
                if isinstance(models, list):
                    for m in models:
                        m_str = str(m).strip()
                        if m_str and m_str not in bucket:
                            bucket.append(m_str)
    merged["custom_models"] = custom_models
    return merged


def load_effective_cli_config(workspace_path: Path | None = None) -> CLIConfig:
    """Load merged CLI config from defaults -> user config -> optional workspace config."""
    default_cfg = CLIConfig().model_dump(mode="json")
    user_raw = _read_raw_json(get_user_config_path())
    merged = _merge_config_dicts(default_cfg, user_raw)
    if workspace_path is not None:
        ws_raw = _read_raw_json(get_workspace_config_override_path(workspace_path))
        merged = _merge_config_dicts(merged, ws_raw)
    return CLIConfig.model_validate(merged)


def get_custom_models_for_provider(provider: str, workspace_path: Path | None = None) -> list[str]:
    """Return user/workspace registered custom model IDs for a provider."""
    cfg = load_effective_cli_config(workspace_path=workspace_path)
    return list(cfg.custom_models.get(provider.lower(), []))


def set_cli_config_value(
    key: str,
    value: str,
    *,
    workspace_path: Path | None = None,
    scope: str = "user",
) -> CLIConfig:
    """Set a dotted configuration key ('executor.provider', 'reviewer.model', etc.)."""
    if key not in VALID_CONFIG_KEYS:
        raise ValueError(f"Unknown config key '{key}'. Valid keys: {', '.join(VALID_CONFIG_KEYS)}")
    if scope not in ("user", "workspace"):
        raise ValueError("Config scope must be 'user' or 'workspace'.")
    if scope == "workspace" and workspace_path is None:
        raise ValueError("Workspace path is required when setting '--scope workspace'.")

    clean_val = value.strip()
    if key in ("executor.provider", "reviewer.provider"):
        clean_val = clean_val.lower()
        if clean_val not in SUPPORTED_PROVIDERS:
            raise ValueError(
                f"Unsupported provider '{value}'. Supported providers: {', '.join(SUPPORTED_PROVIDERS)}"
            )

    target_path = (
        get_workspace_config_override_path(workspace_path)
        if scope == "workspace" and workspace_path is not None
        else get_user_config_path()
    )
    raw = _read_raw_json(target_path)

    if "." in key:
        section, field_name = key.split(".", 1)
        sec_dict = raw.get(section)
        if not isinstance(sec_dict, dict):
            sec_dict = {}
        if section == "tui":
            if field_name == "lang":
                low = clean_val.lower()
                if low in ("zh", "cn", "chinese", "中文"):
                    sec_dict["lang"] = "zh"
                elif low in ("en", "eng", "english", "英文"):
                    sec_dict["lang"] = "en"
                else:
                    raise ValueError(f"Invalid tui.lang '{value}'. Expected 'zh' or 'en'.")
            elif field_name in ("live_on_startup", "confirm_commit", "auto_search_when_empty"):
                low = clean_val.lower()
                if low in ("1", "true", "on", "yes"):
                    sec_dict[field_name] = True
                elif low in ("0", "false", "off", "no"):
                    sec_dict[field_name] = False
                else:
                    raise ValueError(
                        f"Invalid boolean for '{key}': '{value}'. Expected on/off or true/false."
                    )
            elif field_name == "default_max_calls":
                try:
                    num = int(clean_val)
                except ValueError as exc:
                    raise ValueError(
                        f"Invalid integer for 'tui.default_max_calls': '{value}'."
                    ) from exc
                if num < 1:
                    raise ValueError("tui.default_max_calls must be >= 1.")
                sec_dict["default_max_calls"] = num
            elif field_name == "timeout_seconds":
                try:
                    t_num = int(clean_val.rstrip("sS"))
                except ValueError as exc:
                    raise ValueError(
                        f"Invalid integer for 'tui.timeout_seconds': '{value}'."
                    ) from exc
                if t_num < 30 or t_num > 3600:
                    raise ValueError("tui.timeout_seconds must be between 30 and 3600 seconds.")
                sec_dict["timeout_seconds"] = t_num
        elif section == "security":
            low = clean_val.lower()
            if low in ("1", "true", "on", "yes"):
                sec_dict[field_name] = True
            elif low in ("0", "false", "off", "no"):
                sec_dict[field_name] = False
            else:
                raise ValueError(
                    f"Invalid boolean for '{key}': '{value}'. Expected on/off or true/false."
                )
        elif field_name == "reasoning_effort" and clean_val.lower() in (
            "null",
            "default",
            "clear",
            "",
        ):
            sec_dict[field_name] = None
        elif field_name == "reasoning_effort":
            from irh.infrastructure.executors.capabilities import discover_model_reasoning_efforts

            eff_cfg_now = load_effective_cli_config(workspace_path=workspace_path)
            role_prof = eff_cfg_now.executor if section == "executor" else eff_cfg_now.reviewer
            cur_prov = str(sec_dict.get("provider") or role_prof.provider)
            cur_mod = str(sec_dict.get("model") or role_prof.model)
            avail = discover_model_reasoning_efforts(cur_prov, cur_mod)
            if clean_val.lower() == "none" and "none" not in avail:
                sec_dict[field_name] = None
            elif clean_val not in avail:
                raise ValueError(
                    f"Reasoning effort '{clean_val}' is not available for model '{cur_prov}:{cur_mod}'. "
                    f"Available efforts: {avail or ['(none configurable for this model)']}"
                )
            else:
                sec_dict[field_name] = clean_val
        else:
            from irh.infrastructure.executors.capabilities import (
                VERIFIED_CAPABILITIES,
                _model_matches_allowed,
                discover_live_model_catalog,
                discover_model_reasoning_efforts,
                get_effective_provider_models,
            )

            sec_dict[field_name] = clean_val
            if field_name == "provider":
                if clean_val in VERIFIED_CAPABILITIES:
                    cap = VERIFIED_CAPABILITIES[clean_val]
                    live_entries = discover_live_model_catalog(
                        workspace_path=workspace_path,
                        providers=[clean_val],
                        include_cli_probe=(clean_val == "opencode"),
                        force_refresh=False,
                    )
                    live_models = [e.model for e in live_entries]
                    eff_list = get_effective_provider_models(
                        clean_val, workspace_path=workspace_path
                    )
                    allowed_models = set(eff_list) | set(live_models)
                    cur_mod_val = sec_dict.get("model")
                    if not isinstance(cur_mod_val, str) or not _model_matches_allowed(
                        clean_val, cur_mod_val, allowed_models
                    ):
                        if live_models:
                            sec_dict["model"] = live_models[0]
                        else:
                            sec_dict["model"] = eff_list[0] if eff_list else cap.default_model
            if field_name in ("provider", "model"):
                eff_cfg_now = load_effective_cli_config(workspace_path=workspace_path)
                role_prof = eff_cfg_now.executor if section == "executor" else eff_cfg_now.reviewer
                cur_prov = str(sec_dict.get("provider") or role_prof.provider)
                cur_mod = str(sec_dict.get("model") or role_prof.model)
                avail = discover_model_reasoning_efforts(cur_prov, cur_mod)
                if (
                    sec_dict.get("reasoning_effort") is not None
                    and sec_dict.get("reasoning_effort") not in avail
                ):
                    sec_dict.pop("reasoning_effort", None)
        raw[section] = sec_dict
    else:
        raw[key] = str(Path(clean_val).expanduser().resolve()) if clean_val else None

    _write_raw_json(target_path, raw)
    return load_effective_cli_config(workspace_path=workspace_path)


def unset_cli_config_value(
    key: str,
    *,
    workspace_path: Path | None = None,
    scope: str = "user",
) -> CLIConfig:
    """Remove a custom setting from user or workspace config so it reverts to default."""
    if key not in VALID_CONFIG_KEYS:
        raise ValueError(f"Unknown config key '{key}'. Valid keys: {', '.join(VALID_CONFIG_KEYS)}")
    if scope not in ("user", "workspace"):
        raise ValueError(f"Invalid config scope '{scope}'. Expected 'user' or 'workspace'.")
    if scope == "workspace" and workspace_path is None:
        raise ValueError("Workspace path is required when unsetting '--scope workspace'.")
    target_path = (
        get_workspace_config_override_path(workspace_path)
        if scope == "workspace" and workspace_path is not None
        else get_user_config_path()
    )
    raw = _read_raw_json(target_path)
    if "." in key:
        section, field_name = key.split(".", 1)
        if isinstance(raw.get(section), dict):
            raw[section].pop(field_name, None)
            if not raw[section]:
                raw.pop(section, None)
    else:
        raw.pop(key, None)

    _write_raw_json(target_path, raw)
    return load_effective_cli_config(workspace_path=workspace_path)


def register_custom_model(
    provider: str,
    model_id: str,
    *,
    workspace_path: Path | None = None,
    scope: str = "user",
) -> CLIConfig:
    """Register a custom model ID under a supported provider ('codex', 'opencode', or 'cline')."""
    p_low = provider.strip().lower()
    if p_low not in SUPPORTED_PROVIDERS:
        raise ValueError(
            f"Unsupported provider '{provider}'. Supported providers: {', '.join(SUPPORTED_PROVIDERS)}"
        )
    clean_model = model_id.strip()
    if not clean_model:
        raise ValueError("Model ID must not be empty.")
    if scope not in ("user", "workspace"):
        raise ValueError(f"Invalid config scope '{scope}'. Expected 'user' or 'workspace'.")
    if scope == "workspace" and workspace_path is None:
        raise ValueError("Workspace path is required when using '--scope workspace'.")
    target_path = (
        get_workspace_config_override_path(workspace_path)
        if scope == "workspace" and workspace_path is not None
        else get_user_config_path()
    )
    raw = _read_raw_json(target_path)
    custom = raw.get("custom_models")
    if not isinstance(custom, dict):
        custom = {}
    bucket = custom.get(p_low)
    if not isinstance(bucket, list):
        bucket = []
    if clean_model not in bucket:
        bucket.append(clean_model)
    custom[p_low] = bucket
    raw["custom_models"] = custom
    _write_raw_json(target_path, raw)
    return load_effective_cli_config(workspace_path=workspace_path)


def remove_custom_model(
    provider: str,
    model_id: str,
    *,
    workspace_path: Path | None = None,
    scope: str = "user",
) -> CLIConfig:
    """Remove a previously registered custom model ID from a provider."""
    p_low = provider.strip().lower()
    if p_low not in SUPPORTED_PROVIDERS:
        raise ValueError(
            f"Unsupported provider '{provider}'. Supported providers: {', '.join(SUPPORTED_PROVIDERS)}"
        )
    clean_model = model_id.strip()
    if scope not in ("user", "workspace"):
        raise ValueError(f"Invalid config scope '{scope}'. Expected 'user' or 'workspace'.")
    if scope == "workspace" and workspace_path is None:
        raise ValueError("Workspace path is required when using '--scope workspace'.")
    target_path = (
        get_workspace_config_override_path(workspace_path)
        if scope == "workspace" and workspace_path is not None
        else get_user_config_path()
    )
    raw = _read_raw_json(target_path)
    custom = raw.get("custom_models")
    if isinstance(custom, dict) and isinstance(custom.get(p_low), list):
        custom[p_low] = [m for m in custom[p_low] if m != clean_model]
        if not custom[p_low]:
            custom.pop(p_low, None)
        raw["custom_models"] = custom
        _write_raw_json(target_path, raw)
    return load_effective_cli_config(workspace_path=workspace_path)


def _is_initialized_workspace_dir(path: Path) -> bool:
    """Return True if path contains both workspace.toml and state.sqlite3, degrading on OSError."""
    try:
        return (path / "workspace.toml").is_file() and (path / "state.sqlite3").is_file()
    except OSError:
        return False


def discover_workspace_path(
    explicit_workspace: Path | None = None,
    cwd: Path | None = None,
) -> tuple[Path | None, str]:
    """Resolve active workspace path and resolution source.

    Precedence:
    1. Explicit ``--workspace`` / ``IRH_WORKSPACE`` option
    2. Upward directory walk from ``cwd`` looking for ``workspace.toml`` + ``state.sqlite3``
    3. ``default_workspace`` configured in user CLI config (if valid initialized workspace)
    4. ``None`` (no active workspace discovered)
    """
    if explicit_workspace is not None:
        return explicit_workspace, "explicit"

    try:
        start_dir: Path | None = (cwd or Path.cwd()).resolve()
    except OSError:
        start_dir = None

    if start_dir is not None:
        for candidate in (start_dir, *start_dir.parents):
            if _is_initialized_workspace_dir(candidate):
                return candidate, "cwd_autodiscovery"

    cfg = load_effective_cli_config(workspace_path=None)
    if cfg.default_workspace:
        try:
            def_path = Path(cfg.default_workspace).expanduser()
            if _is_initialized_workspace_dir(def_path):
                return def_path.resolve(), "config_default_workspace"
        except OSError:
            pass

    return None, "none"
