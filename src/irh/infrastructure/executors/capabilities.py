"""Provider capabilities registry: verified local subscription CLI specifications."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, TypeGuard


class UnsupportedProviderError(Exception):
    """Raised when an unknown or unsupported provider is requested."""


class UnsupportedModelError(Exception):
    """Raised when an unsupported model is requested for a provider."""


class UnsupportedReasoningEffortError(Exception):
    """Raised when a provider cannot run the requested reasoning effort."""


# Cline's default coding-agent system prompt can decide to use tools even when
# the relay already contains every permitted source.  The subscribed adapter
# therefore runs it as a text-only completion engine.  This preserves the
# relay boundary and avoids an interactive approval/hook path in headless
# execution; it does not alter the research contract or scoring prompts.
CLINE_TEXT_ONLY_SYSTEM_PROMPT = (
    "You are a text-only completion engine for a research harness. "
    "Do not use tools, read files, execute commands, request approvals, or emit tool calls. "
    "Use only the user-provided prompt and return the requested final text."
)

CLINE_TEXT_ONLY_TOOL_NAMES = (
    "read_files",
    "search_codebase",
    "run_commands",
    "fetch_web_content",
    "apply_patch",
    "editor",
    "skills",
    "ask_question",
    "submit_and_exit",
    "spawn_agent",
    "use_mcp_server",
    "access_mcp_resource",
)


@dataclass(frozen=True)
class ProviderCapability:
    """Verified capability manifest for a local subscription CLI provider."""

    provider: str
    default_binary: str
    detected_version: str
    verified_date: str
    supported_models: list[str]
    default_model: str
    supported_flags: list[str]
    sandbox_mode: str
    auth_status: Literal["CONFIGURED", "MISSING", "UNVERIFIED"]
    cancellation_support: Literal["VERIFIED", "UNVERIFIED"] = "UNVERIFIED"
    rate_limit_observability: Literal["VERIFIED", "UNVERIFIED"] = "UNVERIFIED"
    usage_observability: Literal["FULL", "PARTIAL", "UNVERIFIED"] = "PARTIAL"
    verification_source: str = ""
    notes: list[str] = field(default_factory=list)
    supported_reasoning_efforts: list[str] = field(default_factory=list)

    def resolve_binary(self, *, prefer_http: bool = True) -> Path:
        """Resolve execution entrypoint binary path on host system."""
        if self.provider in ("api", "openrouter", "ollama") or (
            prefer_http and resolve_execution_transport(self.provider) == "http"
        ):
            return Path(sys.executable)
        found = shutil.which(self.provider)
        if found:
            return Path(found)
        candidate = Path(self.default_binary)
        if candidate.exists():
            return candidate
        hint = (
            f" Or configure an API key via '/auth key {self.provider} <api_key>'."
            if self.provider in ("opencode", "cline", "codex")
            else ""
        )
        raise FileNotFoundError(
            f"Binary for provider '{self.provider}' not found at '{self.default_binary}' or in PATH.{hint}"
        )


VERIFIED_CAPABILITIES: dict[str, ProviderCapability] = {
    "codex": ProviderCapability(
        provider="codex",
        default_binary="/opt/homebrew/bin/codex",
        detected_version="0.153.4",
        verified_date="2026-09-07",
        supported_models=[
            "gpt-5.6-sol",
            "gpt-5.6-luna",
            "gpt-5",
            "o3",
            "o4",
        ],
        default_model="gpt-5.6-sol",
        supported_flags=[
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--sandbox",
            "-m",
            "--output-schema",
            "-o",
            "--json",
            "-C",
            "--cd",
        ],
        sandbox_mode="read-only",
        auth_status="CONFIGURED",
        cancellation_support="UNVERIFIED",
        rate_limit_observability="UNVERIFIED",
        usage_observability="PARTIAL",
        verification_source="codex doctor (0.153.4, ChatGPT auth configured, 22 ok); codex exec --help; live gpt-5.6-luna xhigh smoke (2026-09-07)",
        notes=[
            "Execution requires non-interactive --ephemeral --skip-git-repo-check --sandbox read-only",
            "Codex reasoning effort is passed through -c model_reasoning_effort=<effort>",
            "Local process termination does not guarantee server-side task cancellation",
        ],
        supported_reasoning_efforts=["low", "medium", "high", "xhigh", "max"],
    ),
    "opencode": ProviderCapability(
        provider="opencode",
        default_binary="/opt/homebrew/bin/opencode",
        detected_version="2.0.32",
        verified_date="2026-10-18",
        supported_models=[
            "opencode/deepseek-v4.1-flash-free",
            "opencode/glm-5.3-flash-free",
            "opencode/mimo-v2.6-flash-free",
            "opencode/longcat-2.5-preview-free",
            "opencode/nemotron-3.5-lightning-free",
            "opencode/nemotron-3.5-super-vl-free",
            "opencode/nemotron-3-ultra-free",
            "opencode/beam-free",
            "opencode/space-bunny-free",
            "opencode/big-pickle",
            "magpie/opencode-zen-free/deepseek-v4.1-flash-free",
            "magpie/opencode-zen-free/glm-5.3-flash-free",
            "magpie/opencode-zen-free/mimo-v2.6-flash-free",
            "magpie/opencode-zen-free/longcat-2.5-preview-free",
            "magpie/opencode-zen-free/nemotron-3.5-lightning-free",
            "magpie/opencode-zen-free/nemotron-3.5-super-vl-free",
            "magpie/opencode-zen-free/beam-free",
            "magpie/opencode-zen-free/space-bunny-free",
            "magpie/opencode-zen-free/big-pickle",
        ],
        default_model="opencode/deepseek-v4.1-flash-free",
        supported_flags=[
            "run",
            "--standalone",
            "--model",
            "-m",
            "--format",
            "--thinking",
        ],
        sandbox_mode="--standalone",
        auth_status="CONFIGURED",
        cancellation_support="UNVERIFIED",
        rate_limit_observability="UNVERIFIED",
        usage_observability="PARTIAL",
        verification_source="opencode --version (v2.0.32); opencode models --standalone (OpenCode Zen Free catalog verified)",
        notes=[
            "Execution runs via non-interactive 'opencode run --standalone --model <model> <prompt>'",
            "Supports OpenCode Zen Free catalog models (opencode/*-free, opencode/big-pickle, magpie/opencode-zen-free/*)",
            "Local process termination does not guarantee server-side task cancellation",
        ],
    ),
    "cline": ProviderCapability(
        provider="cline",
        default_binary="/opt/homebrew/bin/cline",
        detected_version="3.0.61",
        verified_date="2026-09-23",
        supported_models=[
            "z-ai/glm-5.3-flash",
            "cline-free/muse-spark-1.3-contributor",
            "cline-free/deepseek-v4.1-flash",
            "deepseek/deepseek-v4-flash",
        ],
        default_model="z-ai/glm-5.3-flash",
        supported_flags=[
            "--cwd",
            "--config",
            "--data-dir",
            "--provider",
            "--model",
            "--auto-approve",
            "--thinking",
            "--timeout",
            "--system",
            "--compaction",
            "--retries",
            "--hooks-dir",
        ],
        sandbox_mode="isolated --config/--data-dir + all known tools disabled + isolated cwd",
        auth_status="CONFIGURED",
        cancellation_support="UNVERIFIED",
        rate_limit_observability="UNVERIFIED",
        usage_observability="PARTIAL",
        verification_source=(
            "cline --version (3.0.61); local Cline provider configuration; "
            "official Cline recommended-model catalog (2026-09-23); "
            "GLM-5.3-flash probe (2026-09-09); user-authorized fallback model IDs"
        ),
        notes=[
            "Execution uses Cline's text-only final output with --system, --compaction off, --retries 1, and a per-call isolated configuration/data directory",
            "The temporary child-only global settings disable all known built-in/team tools; --auto-approve false remains a fail-safe for any unknown tool",
            "Cline free-model authentication is read from the user's existing Cline login state",
            "Fallback model IDs are allowlisted for bounded real attempts; model availability and quality remain UNVERIFIED until each model completes a real call",
            "Local process termination does not guarantee server-side task cancellation",
        ],
        supported_reasoning_efforts=["none", "low"],
    ),
    "openrouter": ProviderCapability(
        provider="openrouter",
        default_binary=sys.executable,
        detected_version="openrouter-v1-http",
        verified_date="2026-11-28",
        supported_models=[
            "openai/gpt-4o-mini",
            "openai/gpt-4o",
            "anthropic/claude-sonnet-4",
            "deepseek/deepseek-r1:free",
        ],
        default_model="openai/gpt-4o-mini",
        supported_flags=["--provider", "--model", "--timeout", "--reasoning-effort"],
        sandbox_mode="isolated http-only subprocess (no local tools)",
        auth_status="UNVERIFIED",
        cancellation_support="UNVERIFIED",
        rate_limit_observability="UNVERIFIED",
        usage_observability="PARTIAL",
        verification_source="OpenRouter OpenAI-compatible /api/v1/chat/completions HTTP bridge (httpx)",
        notes=[
            "Credentials stored outside repository in ~/.config/irh/credentials.json (mode 0600) or IRH_OPENROUTER_API_KEY / OPENROUTER_API_KEY",
            "Connects to https://openrouter.ai/api/v1 with live /models discovery when configured",
        ],
    ),
    "api": ProviderCapability(
        provider="api",
        default_binary=sys.executable,
        detected_version="openai-v1-http",
        verified_date="2026-10-18",
        supported_models=[
            "gpt-4o-mini",
            "gpt-4o",
            "deepseek-chat",
            "deepseek-reasoner",
            "claude-3-7-sonnet",
        ],
        default_model="gpt-4o-mini",
        supported_flags=["--provider", "--model", "--timeout"],
        sandbox_mode="isolated http-only subprocess (no local tools)",
        auth_status="UNVERIFIED",
        cancellation_support="UNVERIFIED",
        rate_limit_observability="UNVERIFIED",
        usage_observability="PARTIAL",
        verification_source="OpenAI-compatible /v1/chat/completions HTTP bridge (httpx)",
        notes=[
            "Credentials stored outside repository in ~/.config/irh/credentials.json (mode 0600) or IRH_API_KEY",
            "Supports OpenAI, DeepSeek, OpenRouter, SiliconFlow, and any OpenAI-compatible endpoint",
        ],
    ),
    "ollama": ProviderCapability(
        provider="ollama",
        default_binary=sys.executable,
        detected_version="ollama-v1-http",
        verified_date="2026-10-18",
        supported_models=[
            "qwen2.5:14b",
            "deepseek-r1:14b",
            "llama3.3",
            "gemma3:12b",
        ],
        default_model="qwen2.5:14b",
        supported_flags=["--provider", "--model", "--timeout"],
        sandbox_mode="isolated loopback http subprocess (no local tools)",
        auth_status="CONFIGURED",
        cancellation_support="UNVERIFIED",
        rate_limit_observability="UNVERIFIED",
        usage_observability="PARTIAL",
        verification_source="Local Ollama /v1/chat/completions HTTP bridge (default http://127.0.0.1:11434/v1)",
        notes=[
            "Connects to local Ollama OpenAI-compatible API without external API key requirements",
        ],
    ),
}


def create_cline_text_only_runtime(
    *, allow_web_search: bool = False
) -> tuple[Path, dict[str, str]]:
    """Create isolated child state that prevents Cline local file/command tool execution.

    When ``allow_web_search=True`` (used for Stage 0 autonomous web research),
    Cline's built-in ``web_search`` and ``fetch_web_content`` remain enabled while
    all local filesystem/command tools stay disabled.
    """
    runtime_dir = Path(tempfile.mkdtemp(prefix="irh_cline_runtime_"))
    config_dir = runtime_dir / "config"
    data_dir = runtime_dir / "data"
    hooks_dir = runtime_dir / "hooks"
    settings_dir = data_dir / "settings"
    config_dir.mkdir(parents=True, exist_ok=True)
    settings_dir.mkdir(parents=True, exist_ok=True)
    hooks_dir.mkdir(parents=True, exist_ok=True)

    disabled_tools = (
        [t for t in CLINE_TEXT_ONLY_TOOL_NAMES if t not in ("fetch_web_content", "web_search")]
        if allow_web_search
        else list(CLINE_TEXT_ONLY_TOOL_NAMES)
    )
    global_settings_payload: dict[str, Any] = {
        "disabledTools": disabled_tools,
        "toolAutoApprove": False,
    }
    if allow_web_search:
        global_settings_payload["tools"] = {"web_search": {"enabled": True}}

    global_settings = runtime_dir / "global-settings.json"
    global_settings.write_text(
        json.dumps(global_settings_payload, ensure_ascii=False),
        encoding="utf-8",
    )
    mcp_settings = runtime_dir / "mcp-settings.json"
    mcp_settings.write_text("{}", encoding="utf-8")

    env = cli_environment("cline")
    configured_data_dir = env.get("CLINE_DATA_DIR", "").strip()
    if configured_data_dir:
        source_data_dir = Path(configured_data_dir).expanduser()
    else:
        configured_cline_dir = env.get("CLINE_DIR", "").strip()
        cline_dir = (
            Path(configured_cline_dir).expanduser()
            if configured_cline_dir
            else Path.home() / ".cline"
        )
        source_data_dir = cline_dir / "data"
    provider_settings_path = env.get("CLINE_PROVIDER_SETTINGS_PATH", "").strip()
    source_provider_settings = (
        Path(provider_settings_path).expanduser()
        if provider_settings_path
        else source_data_dir / "settings" / "providers.json"
    )

    try:
        # Cline stores OAuth/session material in these two data files rather
        # than in providers.json.  Copy only the authentication state into
        # the disposable child data directory; never point the child at the
        # user's live database or emit the file contents.
        for auth_filename in ("globalState.json", "secrets.json"):
            source_path = source_data_dir / auth_filename
            if source_path.is_file():
                shutil.copy2(source_path, data_dir / auth_filename)
        if source_provider_settings.is_file():
            shutil.copy2(source_provider_settings, settings_dir / "providers.json")
        source_models_settings = source_data_dir / "settings" / "models.json"
        if source_models_settings.is_file():
            shutil.copy2(source_models_settings, settings_dir / "models.json")
    except Exception:
        shutil.rmtree(runtime_dir, ignore_errors=True)
        raise

    env.update(
        {
            "CLINE_DIR": str(config_dir),
            "CLINE_DATA_DIR": str(data_dir),
            "CLINE_PROVIDER_SETTINGS_PATH": str(settings_dir / "providers.json"),
            "CLINE_GLOBAL_SETTINGS_PATH": str(global_settings),
            "CLINE_MCP_SETTINGS_PATH": str(mcp_settings),
        }
    )
    return runtime_dir, env


def resolve_cline_cli_provider(model: str) -> str:
    """Resolve the Cline CLI '--provider' argument for a given model ID.

    Built-in Cline models (e.g., 'z-ai/glm-5.3-flash', 'cline-free/...') use 'cline',
    while models registered under 'openai-compatible' (e.g. 'clinepass/...') in
    ~/.cline/data/settings/models.json use 'openai-compatible'.
    """
    if model in VERIFIED_CAPABILITIES["cline"].supported_models:
        return "cline"
    try:
        models_path = Path.home() / ".cline" / "data" / "settings" / "models.json"
        if models_path.is_file():
            data = json.loads(models_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("providers"), dict):
                for prov_key, prov_val in data["providers"].items():
                    if isinstance(prov_val, dict) and isinstance(prov_val.get("models"), dict):
                        if model in prov_val["models"]:
                            return str(prov_key)
    except Exception:
        pass
    if model.startswith("clinepass/"):
        return "openai-compatible"
    return "cline"


def get_provider_capability(provider: str) -> ProviderCapability:
    """Retrieve capability manifest for a supported provider."""
    p_lower = provider.lower()
    if p_lower not in VERIFIED_CAPABILITIES:
        supported = list(VERIFIED_CAPABILITIES.keys())
        raise UnsupportedProviderError(
            f"Unsupported provider '{provider}'. Must be one of: {supported}"
        )
    return VERIFIED_CAPABILITIES[p_lower]


_LIVE_OPENCODE_CLI_MODELS_CACHE: list[str] | None = None
_OPENCODE_CATALOG_CACHE: tuple[dict[str, list[str]], dict[str, tuple[float, float]]] | None = None


@dataclass(frozen=True)
class ProviderCatalogStatus:
    """Status of the latest live model catalog fetch for a provider."""

    provider: str
    source: Literal["remote-api", "cli-cache", "local-runtime", "unconfigured", "error"]
    model_count: int
    endpoint: str | None = None
    error: str | None = None


_CATALOG_LOCK = threading.Lock()
_REMOTE_CATALOG_CACHE: dict[str, tuple[list[LiveModelEntry], ProviderCatalogStatus]] = {}
_LAST_CATALOG_STATUSES: dict[str, ProviderCatalogStatus] = {}
_REMOTE_OPENCODE_EFFORTS: dict[str, list[str]] = {}
_REMOTE_OPENCODE_COSTS: dict[str, tuple[float, float]] = {}
_REMOTE_OPENROUTER_EFFORTS: dict[str, list[str]] = {}

_NON_CHAT_MODEL_SUBSTRINGS: tuple[str, ...] = (
    "text-embedding",
    "embedding-",
    "-embedding",
    "/embed",
    "whisper",
    "tts-",
    "-tts",
    "dall-e",
    "gpt-image",
    "sora-",
    "omni-moderation",
    "text-moderation",
    "babbage-",
    "davinci-",
    "gpt-realtime",
    "realtime-preview",
    "gpt-audio",
    "audio-preview",
    "-transcribe",
    "image-preview",
    "imagen-",
    "veo-",
)


def get_last_catalog_statuses() -> dict[str, ProviderCatalogStatus]:
    """Return a snapshot of the most recent live model catalog statuses by provider."""
    with _CATALOG_LOCK:
        return dict(_LAST_CATALOG_STATUSES)


def reset_live_catalog_caches() -> None:
    """Clear cached remote/local live model catalogs and reasoning metadata."""
    global _OPENCODE_CATALOG_CACHE, _LIVE_OPENCODE_CLI_MODELS_CACHE
    with _CATALOG_LOCK:
        _REMOTE_CATALOG_CACHE.clear()
        _LAST_CATALOG_STATUSES.clear()
        _REMOTE_OPENCODE_EFFORTS.clear()
        _REMOTE_OPENCODE_COSTS.clear()
        _REMOTE_OPENROUTER_EFFORTS.clear()
        _OPENCODE_CATALOG_CACHE = None
        _LIVE_OPENCODE_CLI_MODELS_CACHE = None


def resolve_execution_transport(
    provider: str, *, require_text_only: bool = False
) -> Literal["http", "cli"]:
    """Choose 'http' when provider is HTTP-only or has a configured API key, else 'cli'."""
    p_low = provider.strip().lower()
    if p_low in ("api", "openrouter", "ollama"):
        return "http"
    if require_text_only:
        return "cli"
    if p_low in ("opencode", "cline", "codex"):
        from irh.application.auth_manager import resolve_http_endpoint_config

        try:
            ep = resolve_http_endpoint_config(p_low)
            if ep.api_key and ep.api_key.strip():
                return "http"
        except Exception:
            pass
    return "cli"


def normalize_opencode_http_model(model: str) -> tuple[str, str | None]:
    """Strip CLI-only prefixes and extract optional '#<effort>' for OpenCode Zen HTTP API."""
    clean = model.strip()
    inline_effort: str | None = None
    if "#" in clean:
        clean, eff_part = clean.split("#", 1)
        clean = clean.strip()
        eff_clean = eff_part.strip()
        if eff_clean:
            inline_effort = eff_clean
    if clean.startswith("magpie/opencode-zen-free/"):
        clean = clean[len("magpie/opencode-zen-free/") :]
    elif clean.startswith("opencode/"):
        clean = clean[len("opencode/") :]
    return clean, inline_effort


def normalize_opencode_cli_model(model: str) -> str:
    """Ensure OpenCode CLI model arguments keep an explicit provider prefix (e.g. 'opencode/...')."""
    clean = model.strip()
    base, sep, rest = clean.partition("#")
    if "/" not in base:
        base = f"opencode/{base}"
    return f"{base}{sep}{rest}" if sep else base


def is_opencode_free_model(model: str) -> bool:
    """Return True when an OpenCode model is known free per live/cached cost or '-free' rules."""
    bare, _ = normalize_opencode_http_model(model)
    for key in (bare, f"opencode/{bare}"):
        if key in _REMOTE_OPENCODE_COSTS:
            inp, out = _REMOTE_OPENCODE_COSTS[key]
            return inp == 0.0 and out == 0.0
    _, local_costs = _load_opencode_catalog()
    for key in (model.strip(), bare, f"opencode/{bare}"):
        if key in local_costs:
            inp, out = local_costs[key]
            return inp == 0.0 and out == 0.0
    if bare == "big-pickle":
        return True
    return classify_model_tier("opencode", model) == "free"


def build_http_provider_command(
    provider: str,
    model: str,
    prompt: str = "",
    *,
    timeout_seconds: int,
    reasoning_effort: str | None = None,
    use_stdin_json: bool = False,
) -> list[str]:
    """Build subprocess argv for invoking irh.infrastructure.executors.http_provider_cli."""
    cmd = [
        sys.executable,
        "-m",
        "irh.infrastructure.executors.http_provider_cli",
        "--provider",
        provider.strip().lower(),
        "--model",
        model,
        "--timeout",
        str(max(1, timeout_seconds - 5)),
    ]
    if reasoning_effort is not None and reasoning_effort.strip():
        cmd.extend(["--reasoning-effort", reasoning_effort.strip()])
    if use_stdin_json:
        cmd.append("--stdin-json")
    else:
        cmd.extend(["--", prompt])
    return cmd


_BASE_CHILD_ENV_KEYS = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TMPDIR",
        "TEMP",
        "TMP",
        "TERM",
        "COLORTERM",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
    }
)

_PROXY_ENV_KEYS = (
    "http_proxy",
    "https_proxy",
    "socks5_proxy",
    "all_proxy",
    "no_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "SOCKS5_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
)

_HTTP_BRIDGE_RUNTIME_KEYS = frozenset(
    {
        "PYTHONPATH",
        "VIRTUAL_ENV",
        "PYTHONHOME",
        "IRH_CREDENTIALS_PATH",
        "IRH_CLI_CONFIG_PATH",
        "IRH_WORKSPACE",
        "IRH_REAL_EXECUTION",
        "IRH_ALLOW_TUN_FAKE_IP",
        "IRH_FORCE_HTTP_TRANSPORT",
    }
)


def _copy_base_environment() -> dict[str, str]:
    env: dict[str, str] = {}
    for key, val in os.environ.items():
        if key in _BASE_CHILD_ENV_KEYS or key.startswith("LC_"):
            env[key] = val
    return env


def http_provider_environment(provider: str) -> dict[str, str]:
    """Return minimal allowlisted environment for http_provider_cli.

    Preserves Python/IRH runtime config, target-provider key/base-URL env vars, and proxy
    settings (stripped for local ollama), while dropping unrelated host credentials such
    as GITHUB_TOKEN, AWS_*, or other providers' API keys.
    """
    from irh.application.auth_manager import PROVIDER_ENV_KEY_VARS, PROVIDER_ENV_URL_VARS

    p_low = provider.strip().lower()
    env = _copy_base_environment()
    for key in _HTTP_BRIDGE_RUNTIME_KEYS:
        if key in os.environ:
            env[key] = os.environ[key]
    for key in PROVIDER_ENV_KEY_VARS.get(p_low, ()):
        if key in os.environ:
            env[key] = os.environ[key]
    for key in PROVIDER_ENV_URL_VARS.get(p_low, ()):
        if key in os.environ:
            env[key] = os.environ[key]
    if p_low != "ollama":
        for key in _PROXY_ENV_KEYS:
            if key in os.environ:
                env[key] = os.environ[key]
    return env


def _http_get_json(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 4.0,
    trust_env: bool = True,
) -> Any:
    """Perform a read-only GET request and parse JSON without exposing bearer secrets in errors."""
    import httpx

    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    try:
        with httpx.Client(timeout=timeout, trust_env=trust_env, follow_redirects=True) as client:
            resp = client.get(url, headers=req_headers)
            resp.raise_for_status()
            return resp.json()
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(f"HTTP {exc.response.status_code} from {url}") from exc
    except Exception as exc:
        msg = str(exc)
        auth_val = req_headers.get("Authorization")
        if auth_val:
            msg = msg.replace(auth_val, "***REDACTED***")
        raise RuntimeError(msg) from exc


def _is_non_chat_model_id(model_id: str) -> bool:
    m_low = model_id.strip().lower()
    if not m_low:
        return True
    return any(tok in m_low for tok in _NON_CHAT_MODEL_SUBSTRINGS)


def _extract_pricing_cost(item: dict[str, Any]) -> tuple[float, float] | None:
    """Extract (input_cost, output_cost) from OpenCode cost or OpenRouter-style pricing dicts."""
    cost = _extract_catalog_cost(item)
    if cost is not None:
        return cost
    pricing = item.get("pricing")
    if not isinstance(pricing, dict):
        return None
    inp = pricing.get("prompt", pricing.get("input"))
    out = pricing.get("completion", pricing.get("output"))
    try:
        if (
            inp is not None
            and out is not None
            and not isinstance(inp, bool)
            and not isinstance(out, bool)
        ):
            inp_f = float(inp)
            out_f = float(out)
            if inp_f < 0 or out_f < 0:
                return None
            return (inp_f, out_f)
    except (TypeError, ValueError):
        return None
    return None


def _discover_codex_local_models() -> list[str]:
    discovered: list[str] = []
    try:
        codex_cfg = Path.home() / ".codex" / "config.toml"
        if codex_cfg.is_file():
            m = re.search(
                r'^model\s*=\s*"([^"]+)"',
                codex_cfg.read_text(encoding="utf-8", errors="ignore"),
                re.M,
            )
            if m and m.group(1).strip():
                discovered.append(m.group(1).strip())
    except Exception:
        pass
    try:
        codex_cache = Path.home() / ".codex" / "models_cache.json"
        if codex_cache.is_file():
            data = json.loads(codex_cache.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for item in data.get("models", []):
                    if (
                        isinstance(item, dict)
                        and item.get("visibility") == "list"
                        and isinstance(item.get("slug"), str)
                        and item["slug"].strip()
                    ):
                        discovered.append(item["slug"].strip())
    except Exception:
        pass
    return list(dict.fromkeys(discovered))


def _discover_ollama_local_models() -> list[str]:
    discovered: list[str] = []
    try:
        manifests_root = (
            Path.home() / ".ollama" / "models" / "manifests" / "registry.ollama.ai" / "library"
        )
        if manifests_root.is_dir():
            for model_dir in sorted(manifests_root.iterdir()):
                if model_dir.is_dir() and not model_dir.name.startswith("."):
                    for tag_file in sorted(model_dir.iterdir()):
                        if tag_file.is_file() and not tag_file.name.startswith("."):
                            discovered.append(f"{model_dir.name}:{tag_file.name}")
    except Exception:
        pass
    try:
        from irh.application.auth_manager import load_credentials_store

        creds = load_credentials_store()
        ep_ollama = creds.endpoints.get("ollama")
        if ep_ollama and ep_ollama.default_model:
            discovered.append(ep_ollama.default_model)
    except Exception:
        pass
    return list(dict.fromkeys(discovered))


def _fetch_opencode_zen_catalog() -> tuple[list[LiveModelEntry], ProviderCatalogStatus]:
    from irh.application.auth_manager import resolve_http_endpoint_config

    try:
        ep = resolve_http_endpoint_config("opencode")
    except Exception as exc:
        return [], ProviderCatalogStatus(
            provider="opencode", source="error", model_count=0, error=str(exc)
        )

    url = f"{ep.base_url.rstrip('/')}/models"
    headers = {"Authorization": f"Bearer {ep.api_key}"} if ep.api_key else None
    try:
        payload = _http_get_json(url, headers=headers, timeout=4.0, trust_env=True)
    except Exception as exc:
        return [], ProviderCatalogStatus(
            provider="opencode", source="error", endpoint=url, model_count=0, error=str(exc)
        )

    raw_items = payload.get("data", []) if isinstance(payload, dict) else payload
    if not isinstance(raw_items, list):
        return [], ProviderCatalogStatus(
            provider="opencode",
            source="error",
            endpoint=url,
            model_count=0,
            error="Unexpected /models response payload shape",
        )

    efforts_tmp: dict[str, list[str]] = {}
    costs_tmp: dict[str, tuple[float, float]] = {}
    entries: list[LiveModelEntry] = []
    seen: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        mid = item.get("id")
        if not isinstance(mid, str) or not mid.strip():
            continue
        mid = mid.strip()
        if mid in seen:
            continue
        rec_api = item.get("recommended_api")
        if rec_api is not None:
            if str(rec_api).strip() != "chat-completions":
                continue
        else:
            m_type = item.get("type")
            if m_type not in (None, "chat", "text") or _is_non_chat_model_id(mid):
                continue

        seen.add(mid)
        cost = _extract_pricing_cost(item)
        tier = classify_model_tier("opencode", mid, cost=cost)
        efforts = _extract_opencode_catalog_variants(item)
        efforts_tmp[mid] = list(efforts)
        efforts_tmp[f"opencode/{mid}"] = list(efforts)
        if cost is not None:
            costs_tmp[mid] = cost
            costs_tmp[f"opencode/{mid}"] = cost

        entries.append(
            LiveModelEntry(
                provider="opencode",
                model=mid,
                tier=tier,
                source="live-sync",
                efforts=tuple(efforts),
                input_cost=cost[0] if cost is not None else None,
                output_cost=cost[1] if cost is not None else None,
            )
        )

    with _CATALOG_LOCK:
        _REMOTE_OPENCODE_EFFORTS.clear()
        _REMOTE_OPENCODE_EFFORTS.update(efforts_tmp)
        _REMOTE_OPENCODE_COSTS.clear()
        _REMOTE_OPENCODE_COSTS.update(costs_tmp)

    return entries, ProviderCatalogStatus(
        provider="opencode",
        source="remote-api",
        model_count=len(entries),
        endpoint=url,
    )


def _fetch_cline_live_catalog() -> tuple[list[LiveModelEntry], ProviderCatalogStatus]:
    from irh.application.auth_manager import resolve_http_endpoint_config

    try:
        ep = resolve_http_endpoint_config("cline")
    except Exception as exc:
        return [], ProviderCatalogStatus(
            provider="cline", source="error", model_count=0, error=str(exc)
        )

    base = ep.base_url.rstrip("/")
    rec_url = f"{base}/ai/cline/recommended-models"
    headers = {"Authorization": f"Bearer {ep.api_key}"} if ep.api_key else None

    try:
        rec_payload = _http_get_json(rec_url, headers=headers, timeout=4.0, trust_env=True)
    except Exception as exc:
        return [], ProviderCatalogStatus(
            provider="cline",
            source="error",
            model_count=0,
            endpoint=rec_url,
            error=str(exc) or "Failed to fetch Cline live catalog",
        )

    if not isinstance(rec_payload, dict):
        return [], ProviderCatalogStatus(
            provider="cline",
            source="error",
            model_count=0,
            endpoint=rec_url,
            error="Unexpected Cline recommended-models payload",
        )

    rec_entries: list[LiveModelEntry] = []
    seen: set[str] = set()

    models_items: list[Any] = []
    cost_by_id: dict[str, tuple[float, float]] = {}
    try:
        models_url = f"{base}/models"
        models_payload = _http_get_json(models_url, headers=headers, timeout=4.0, trust_env=True)
        raw_models = (
            models_payload.get("data", []) if isinstance(models_payload, dict) else models_payload
        )
        if isinstance(raw_models, list):
            models_items = raw_models
            for item in models_items:
                if not isinstance(item, dict):
                    continue
                mid_raw = item.get("id")
                if not isinstance(mid_raw, str) or not mid_raw.strip():
                    continue
                c = _extract_pricing_cost(item)
                if c is not None:
                    cost_by_id[mid_raw.strip()] = c
    except Exception:
        models_items = []

    tier_groups: tuple[
        tuple[str, Literal["free", "paid"], Literal["free", "subscription", "balance"]], ...
    ] = (
        ("free", "free", "free"),
        ("clinePass", "paid", "subscription"),
        ("recommended", "paid", "balance"),
        ("clineCloud", "paid", "balance"),
    )
    for group_key, group_tier, default_billing in tier_groups:
        group_items = rec_payload.get(group_key)
        if not isinstance(group_items, list):
            continue
        for item in group_items:
            mid: str | None = None
            if isinstance(item, str):
                mid = item.strip()
            elif isinstance(item, dict) and isinstance(item.get("id"), str):
                mid = item["id"].strip()
            if not mid or mid in seen or _is_non_chat_model_id(mid):
                continue
            seen.add(mid)
            billing: Literal["free", "subscription", "balance"] = (
                "subscription" if mid.startswith("cline-pass/") else default_billing
            )
            c = cost_by_id.get(mid)
            rec_entries.append(
                LiveModelEntry(
                    provider="cline",
                    model=mid,
                    tier=group_tier,
                    source="live-sync",
                    efforts=tuple(discover_model_reasoning_efforts("cline", mid)),
                    input_cost=c[0] if c is not None else None,
                    output_cost=c[1] if c is not None else None,
                    billing=billing,
                )
            )

    extra_entries: list[LiveModelEntry] = []
    for item in models_items:
        mid_extra: str | None = None
        if isinstance(item, str):
            mid_extra = item.strip()
        elif isinstance(item, dict) and isinstance(item.get("id"), str):
            mid_extra = item["id"].strip()
        if not mid_extra or mid_extra in seen or _is_non_chat_model_id(mid_extra):
            continue
        seen.add(mid_extra)
        billing_extra: Literal["subscription", "balance"] = (
            "subscription" if mid_extra.startswith("cline-pass/") else "balance"
        )
        c_extra = cost_by_id.get(mid_extra)
        extra_entries.append(
            LiveModelEntry(
                provider="cline",
                model=mid_extra,
                tier="paid",
                source="live-sync",
                efforts=tuple(discover_model_reasoning_efforts("cline", mid_extra)),
                input_cost=c_extra[0] if c_extra is not None else None,
                output_cost=c_extra[1] if c_extra is not None else None,
                billing=billing_extra,
            )
        )

    entries = [*rec_entries, *extra_entries]
    return entries, ProviderCatalogStatus(
        provider="cline",
        source="remote-api",
        model_count=len(entries),
        endpoint=rec_url,
    )


def _fetch_codex_live_catalog() -> tuple[list[LiveModelEntry], ProviderCatalogStatus]:
    from irh.application.auth_manager import resolve_http_endpoint_config

    try:
        ep = resolve_http_endpoint_config("codex")
    except Exception as exc:
        return [], ProviderCatalogStatus(
            provider="codex", source="error", model_count=0, error=str(exc)
        )

    if ep.api_key:
        url = f"{ep.base_url.rstrip('/')}/models"
        try:
            payload = _http_get_json(
                url,
                headers={"Authorization": f"Bearer {ep.api_key}"},
                timeout=4.0,
                trust_env=True,
            )
        except Exception as exc:
            return [], ProviderCatalogStatus(
                provider="codex", source="error", endpoint=url, model_count=0, error=str(exc)
            )
        raw_items = payload.get("data", []) if isinstance(payload, dict) else payload
        entries: list[LiveModelEntry] = []
        seen: set[str] = set()
        if isinstance(raw_items, list):
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                raw_id = item.get("id")
                if not isinstance(raw_id, str) or not raw_id.strip():
                    continue
                mid = raw_id.strip()
                if mid in seen or _is_non_chat_model_id(mid):
                    continue
                seen.add(mid)
                cost = _extract_pricing_cost(item)
                tier = classify_model_tier("codex", mid, cost=cost)
                entries.append(
                    LiveModelEntry(
                        provider="codex",
                        model=mid,
                        tier=tier,
                        source="live-sync",
                        efforts=tuple(discover_model_reasoning_efforts("codex", mid)),
                        input_cost=cost[0] if cost is not None else None,
                        output_cost=cost[1] if cost is not None else None,
                    )
                )
        return entries, ProviderCatalogStatus(
            provider="codex",
            source="remote-api",
            model_count=len(entries),
            endpoint=url,
        )

    local_models = _discover_codex_local_models()
    entries = [
        LiveModelEntry(
            provider="codex",
            model=m,
            tier="paid",
            source="live-sync",
            efforts=tuple(discover_model_reasoning_efforts("codex", m)),
        )
        for m in local_models
    ]
    return entries, ProviderCatalogStatus(
        provider="codex",
        source="cli-cache" if entries else "unconfigured",
        model_count=len(entries),
        endpoint="~/.codex/models_cache.json",
    )


def _fetch_api_live_catalog() -> tuple[list[LiveModelEntry], ProviderCatalogStatus]:
    from irh.application.auth_manager import resolve_http_endpoint_config

    try:
        ep = resolve_http_endpoint_config("api")
    except Exception as exc:
        return [], ProviderCatalogStatus(
            provider="api", source="error", model_count=0, error=str(exc)
        )

    if not ep.api_key:
        return [], ProviderCatalogStatus(
            provider="api",
            source="unconfigured",
            model_count=0,
            endpoint=ep.base_url,
        )

    url = f"{ep.base_url.rstrip('/')}/models"
    try:
        payload = _http_get_json(
            url,
            headers={"Authorization": f"Bearer {ep.api_key}"},
            timeout=4.0,
            trust_env=True,
        )
    except Exception as exc:
        return [], ProviderCatalogStatus(
            provider="api", source="error", endpoint=url, model_count=0, error=str(exc)
        )

    raw_items = payload.get("data", []) if isinstance(payload, dict) else payload
    entries: list[LiveModelEntry] = []
    seen: set[str] = set()
    if isinstance(raw_items, list):
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            if not isinstance(raw_id, str) or not raw_id.strip():
                continue
            mid = raw_id.strip()
            if mid in seen or _is_non_chat_model_id(mid):
                continue
            seen.add(mid)
            cost = _extract_pricing_cost(item)
            tier = classify_model_tier("api", mid, cost=cost)
            entries.append(
                LiveModelEntry(
                    provider="api",
                    model=mid,
                    tier=tier,
                    source="live-sync",
                    efforts=(),
                    input_cost=cost[0] if cost is not None else None,
                    output_cost=cost[1] if cost is not None else None,
                )
            )
    return entries, ProviderCatalogStatus(
        provider="api",
        source="remote-api",
        model_count=len(entries),
        endpoint=url,
    )


def _fetch_openrouter_live_catalog() -> tuple[list[LiveModelEntry], ProviderCatalogStatus]:
    from irh.application.auth_manager import resolve_http_endpoint_config

    try:
        ep = resolve_http_endpoint_config("openrouter")
    except Exception as exc:
        return [], ProviderCatalogStatus(
            provider="openrouter", source="error", model_count=0, error=str(exc)
        )

    if not ep.api_key:
        return [], ProviderCatalogStatus(
            provider="openrouter",
            source="unconfigured",
            model_count=0,
            endpoint=ep.base_url,
        )

    url = f"{ep.base_url.rstrip('/')}/models"
    try:
        payload = _http_get_json(
            url,
            headers={
                "Authorization": f"Bearer {ep.api_key}",
                "X-Title": "Industry Research Harness (IRH)",
            },
            timeout=4.0,
            trust_env=True,
        )
    except Exception as exc:
        return [], ProviderCatalogStatus(
            provider="openrouter",
            source="error",
            endpoint=url,
            model_count=0,
            error=str(exc),
        )

    raw_items = payload.get("data", []) if isinstance(payload, dict) else payload
    entries: list[LiveModelEntry] = []
    seen: set[str] = set()
    efforts_tmp: dict[str, list[str]] = {}
    if isinstance(raw_items, list):
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            if not isinstance(raw_id, str) or not raw_id.strip():
                continue
            mid = raw_id.strip()
            if mid in seen or mid.lower().startswith("openrouter/") or _is_non_chat_model_id(mid):
                continue
            arch = item.get("architecture")
            if isinstance(arch, dict):
                out_mods = arch.get("output_modalities")
                if isinstance(out_mods, list) and "text" not in {
                    str(m).strip().lower() for m in out_mods
                }:
                    continue
            seen.add(mid)
            cost = _extract_pricing_cost(item)
            tier = classify_model_tier("openrouter", mid, cost=cost)
            raw_params = item.get("supported_parameters")
            efforts: list[str] = []
            if isinstance(raw_params, list) and any(
                isinstance(p, str) and p.strip().lower() in ("reasoning", "include_reasoning")
                for p in raw_params
            ):
                efforts = ["low", "medium", "high"]
                efforts_tmp[mid] = list(efforts)
            entries.append(
                LiveModelEntry(
                    provider="openrouter",
                    model=mid,
                    tier=tier,
                    source="live-sync",
                    efforts=tuple(efforts),
                    input_cost=cost[0] if cost is not None else None,
                    output_cost=cost[1] if cost is not None else None,
                )
            )

    with _CATALOG_LOCK:
        _REMOTE_OPENROUTER_EFFORTS.clear()
        _REMOTE_OPENROUTER_EFFORTS.update(efforts_tmp)

    return entries, ProviderCatalogStatus(
        provider="openrouter",
        source="remote-api",
        model_count=len(entries),
        endpoint=url,
    )


def _fetch_ollama_live_catalog() -> tuple[list[LiveModelEntry], ProviderCatalogStatus]:
    from irh.application.auth_manager import resolve_http_endpoint_config

    try:
        ep = resolve_http_endpoint_config("ollama")
        url = f"{ep.base_url.rstrip('/')}/models"
    except Exception as exc:
        return [], ProviderCatalogStatus(
            provider="ollama", source="error", model_count=0, error=str(exc)
        )

    try:
        payload = _http_get_json(url, timeout=1.5, trust_env=False)
        raw_items = payload.get("data", []) if isinstance(payload, dict) else payload
        if isinstance(raw_items, list):
            entries: list[LiveModelEntry] = []
            seen: set[str] = set()
            for item in raw_items:
                mid = (
                    item.get("id")
                    if isinstance(item, dict)
                    else (item if isinstance(item, str) else None)
                )
                if isinstance(mid, str) and mid.strip() and mid.strip() not in seen:
                    m_clean = mid.strip()
                    seen.add(m_clean)
                    entries.append(
                        LiveModelEntry(
                            provider="ollama",
                            model=m_clean,
                            tier="free",
                            source="live-sync",
                            efforts=(),
                        )
                    )
            if entries:
                return entries, ProviderCatalogStatus(
                    provider="ollama",
                    source="local-runtime",
                    model_count=len(entries),
                    endpoint=url,
                )
    except Exception:
        pass

    local_models = _discover_ollama_local_models()
    entries = [
        LiveModelEntry(
            provider="ollama",
            model=m,
            tier="free",
            source="live-sync",
            efforts=(),
        )
        for m in local_models
    ]
    return entries, ProviderCatalogStatus(
        provider="ollama",
        source="local-runtime" if entries else "unconfigured",
        model_count=len(entries),
        endpoint="~/.ollama/models",
    )


def _get_provider_remote_catalog(
    provider: str, *, force_refresh: bool = False
) -> tuple[list[LiveModelEntry], ProviderCatalogStatus]:
    p_low = provider.strip().lower()
    if not force_refresh:
        with _CATALOG_LOCK:
            if p_low in _REMOTE_CATALOG_CACHE:
                cached_entries, cached_status = _REMOTE_CATALOG_CACHE[p_low]
                _LAST_CATALOG_STATUSES[p_low] = cached_status
                return list(cached_entries), cached_status

    if p_low == "opencode":
        result = _fetch_opencode_zen_catalog()
    elif p_low == "cline":
        result = _fetch_cline_live_catalog()
    elif p_low == "codex":
        result = _fetch_codex_live_catalog()
    elif p_low == "api":
        result = _fetch_api_live_catalog()
    elif p_low == "openrouter":
        result = _fetch_openrouter_live_catalog()
    elif p_low == "ollama":
        result = _fetch_ollama_live_catalog()
    else:
        result = (
            [],
            ProviderCatalogStatus(
                provider=p_low,
                source="error",
                model_count=0,
                error=f"Unsupported provider '{provider}'",
            ),
        )

    entries, status = result
    with _CATALOG_LOCK:
        _REMOTE_CATALOG_CACHE[p_low] = (list(entries), status)
        _LAST_CATALOG_STATUSES[p_low] = status
    return list(entries), status


def discover_live_provider_models(
    provider: str,
    *,
    include_cli_probe: bool = False,
    force_refresh: bool = False,
) -> list[str]:
    """Discover real-time models from official provider endpoints or local runtimes (0 LLM calls)."""
    del include_cli_probe
    p_low = provider.strip().lower()
    entries, _ = _get_provider_remote_catalog(p_low, force_refresh=force_refresh)
    return [e.model for e in entries]


_ORIG_DISCOVER_LIVE_PROVIDER_MODELS = discover_live_provider_models


def get_effective_provider_models(
    provider: str,
    *,
    workspace_path: Path | None = None,
    include_live_local: bool = True,
    include_cli_probe: bool = False,
    force_refresh: bool = False,
    include_builtin: bool = True,
) -> list[str]:
    """Return deduplicated list of (optional builtin +) live-synced + user-registered models."""
    from irh.application.cli_config import get_custom_models_for_provider

    cap = get_provider_capability(provider)
    live = (
        discover_live_provider_models(
            cap.provider, include_cli_probe=include_cli_probe, force_refresh=force_refresh
        )
        if include_live_local
        else []
    )
    custom = get_custom_models_for_provider(cap.provider, workspace_path=workspace_path)
    if include_builtin:
        return list(dict.fromkeys([*cap.supported_models, *live, *custom]))
    return list(dict.fromkeys([*live, *custom]))


def _model_matches_allowed(provider: str, model: str, allowed: Iterable[str]) -> bool:
    allowed_set = set(allowed)
    if model in allowed_set:
        return True
    if provider == "opencode":
        bare, _ = normalize_opencode_http_model(model)
        norm_allowed = {normalize_opencode_http_model(a)[0] for a in allowed_set}
        if bare in norm_allowed:
            return True
    return False


def validate_provider_and_model(
    provider: str,
    model: str | None = None,
    workspace_path: Path | None = None,
) -> ProviderCapability:
    """Validate that provider and optional model are verified, live-synced, or user-registered."""
    from irh.application.cli_config import get_custom_models_for_provider

    cap = get_provider_capability(provider)
    if model is None:
        return cap

    custom = get_custom_models_for_provider(cap.provider, workspace_path=workspace_path)
    cached_remote = [e.model for e in _REMOTE_CATALOG_CACHE.get(cap.provider, ([], None))[0]]
    local_fast: list[str] = [*cap.supported_models, *custom, *cached_remote]
    if cap.provider == "codex":
        local_fast.extend(_discover_codex_local_models())
    elif cap.provider == "ollama":
        local_fast.extend(_discover_ollama_local_models())

    if _model_matches_allowed(cap.provider, model, local_fast):
        return cap

    allowed = get_effective_provider_models(cap.provider, workspace_path=workspace_path)
    if _model_matches_allowed(cap.provider, model, allowed):
        return cap

    raise UnsupportedModelError(
        f"Unsupported model '{model}' for provider '{provider}'. Supported models: {allowed}"
    )


def _is_number(val: Any) -> TypeGuard[int | float]:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _extract_catalog_cost(model_entry: dict[str, Any]) -> tuple[float, float] | None:
    """Extract (input_cost, output_cost) from v3 (cost.text.*) or v2 (cost.*) catalog entry."""
    if not isinstance(model_entry, dict):
        return None
    cost = model_entry.get("cost")
    if not isinstance(cost, dict):
        return None
    text_cost = cost.get("text")
    if isinstance(text_cost, dict):
        inp_obj = text_cost.get("input")
        out_obj = text_cost.get("output")
        if isinstance(inp_obj, dict) and isinstance(out_obj, dict):
            inp_p = inp_obj.get("price")
            out_p = out_obj.get("price")
            if _is_number(inp_p) and _is_number(out_p):
                return (float(inp_p), float(out_p))
    inp = cost.get("input")
    out = cost.get("output")
    if _is_number(inp) and _is_number(out):
        return (float(inp), float(out))
    return None


def _extract_opencode_catalog_variants(model_entry: dict[str, Any]) -> list[str]:
    """Extract reasoning efforts from OpenCode v3 `capabilities.reasoning` or v2 `reasoning` fields."""
    if not isinstance(model_entry, dict):
        return []
    caps = model_entry.get("capabilities")
    if isinstance(caps, dict) and isinstance(caps.get("reasoning"), dict):
        r_cap = caps["reasoning"]
        if not r_cap.get("supported"):
            return []
        eff_raw = r_cap.get("effort")
        if isinstance(eff_raw, list) and len(eff_raw) > 0:
            cleaned = [
                str(v).strip()
                for v in eff_raw
                if v is not None and str(v).strip() not in ("", "null", "default")
            ]
            return list(dict.fromkeys(cleaned))
        return []

    if not model_entry.get("reasoning"):
        return []
    ropts = model_entry.get("reasoning_options")
    if ropts is None:
        return ["low", "medium", "high"]
    if not isinstance(ropts, list) or len(ropts) == 0:
        return []
    has_toggle = any(isinstance(x, dict) and x.get("type") == "toggle" for x in ropts)
    effort_opt = next((x for x in ropts if isinstance(x, dict) and x.get("type") == "effort"), None)
    budget_opt = next(
        (x for x in ropts if isinstance(x, dict) and x.get("type") == "budget_tokens"), None
    )
    r_list = ["none", "thinking"] if has_toggle else []
    if effort_opt is not None:
        s_list = [
            str(v).strip()
            for v in (effort_opt.get("values") or ["low", "medium", "high"])
            if v is not None and str(v).strip() not in ("", "null", "default")
        ]
    elif budget_opt is not None:
        s_list = ["high", "max"]
    else:
        s_list = r_list
    combined = ([x for x in r_list if x == "none"] + s_list) if has_toggle else s_list
    return list(dict.fromkeys(combined))


def _load_opencode_catalog(
    *, force_refresh: bool = False
) -> tuple[dict[str, list[str]], dict[str, tuple[float, float]]]:
    """Load per-model reasoning efforts and costs from OpenCode SQLite catalog and JSON caches."""
    global _OPENCODE_CATALOG_CACHE
    if force_refresh:
        _OPENCODE_CATALOG_CACHE = None
    if _OPENCODE_CATALOG_CACHE is not None:
        return _OPENCODE_CATALOG_CACHE

    efforts_map: dict[str, list[str]] = {}
    costs_map: dict[str, tuple[float, float]] = {}

    def _ingest_catalog_dict(cat_dict: dict[str, Any]) -> None:
        for pk, pv in cat_dict.items():
            if not isinstance(pv, dict):
                continue
            models = pv.get("models")
            if not isinstance(models, dict):
                continue
            for mk, mv in models.items():
                if not isinstance(mv, dict):
                    continue
                effs = _extract_opencode_catalog_variants(mv)
                cost = _extract_catalog_cost(mv)
                keys = [f"{pk}/{mk}"]
                if pk == "opencode":
                    keys.extend([str(mk), str(mk).removesuffix("-free")])
                for key in keys:
                    if key not in efforts_map:
                        efforts_map[key] = effs
                    if cost is not None and key not in costs_map:
                        costs_map[key] = cost

    # 1. Check ~/.local/share/opencode/opencode.db (prefer v3, then v2)
    try:
        import sqlite3

        db_path = Path.home() / ".local" / "share" / "opencode" / "opencode.db"
        if db_path.is_file():
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
            try:
                for kv_key in ("models-dev:v3:catalog", "models-dev:catalog"):
                    row = conn.execute("SELECT value FROM kv WHERE key = ?", (kv_key,)).fetchone()
                    if row and row[0]:
                        outer = json.loads(row[0])
                        body = (
                            outer.get("body")
                            if isinstance(outer, dict) and "body" in outer
                            else outer
                        )
                        cat = json.loads(body) if isinstance(body, str) else body
                        if isinstance(cat, dict):
                            _ingest_catalog_dict(cat)
            finally:
                conn.close()
    except Exception:
        pass

    # 2. Check ~/.cache/magpie/models.json and ~/.cache/opencode/models.json (fallback only)
    for cache_path in (
        Path.home() / ".cache" / "magpie" / "models.json",
        Path.home() / ".cache" / "opencode" / "models.json",
    ):
        try:
            if cache_path.is_file():
                cat_data = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(cat_data, dict):
                    _ingest_catalog_dict(cat_data)
        except Exception:
            pass

    _OPENCODE_CATALOG_CACHE = (efforts_map, costs_map)
    return _OPENCODE_CATALOG_CACHE


def _load_opencode_catalog_efforts() -> dict[str, list[str]]:
    """Thin wrapper returning OpenCode catalog reasoning efforts for compatibility."""
    return _load_opencode_catalog()[0]


@dataclass(frozen=True)
class LiveModelEntry:
    """Normalized live/custom model entry with Free/Paid tier classification."""

    provider: str
    model: str
    tier: Literal["free", "paid"]
    source: Literal["live-sync", "custom"]
    efforts: tuple[str, ...] = ()
    input_cost: float | None = None
    output_cost: float | None = None
    billing: Literal["free", "subscription", "balance"] | None = None


def classify_model_tier(
    provider: str,
    model: str,
    *,
    cost: tuple[float, float] | None = None,
) -> Literal["free", "paid"]:
    """Classify a model as 'free' or 'paid' using catalog cost, provider, and free suffixes."""
    if cost is not None:
        inp, out = cost
        return "free" if (inp == 0.0 and out == 0.0) else "paid"
    if provider.strip().lower() == "ollama":
        return "free"
    m_low = model.strip().lower()
    leaf = m_low.rsplit("/", 1)[-1]
    if (
        m_low.startswith("cline-free/")
        or "/opencode-zen-free/" in m_low
        or leaf.endswith("-free")
        or leaf.endswith(":free")
    ):
        return "free"
    return "paid"


def _load_cline_model_costs() -> dict[str, tuple[float, float]]:
    """Load optional per-model cost/pricing metadata from ~/.cline/data/settings/models.json."""
    costs: dict[str, tuple[float, float]] = {}
    try:
        models_path = Path.home() / ".cline" / "data" / "settings" / "models.json"
        if not models_path.is_file():
            return costs
        data = json.loads(models_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("providers"), dict):
            return costs
        for pv in data["providers"].values():
            if not isinstance(pv, dict) or not isinstance(pv.get("models"), dict):
                continue
            for mk, mv in pv["models"].items():
                if not isinstance(mv, dict):
                    continue
                c = _extract_catalog_cost(mv)
                if c is None and isinstance(mv.get("pricing"), dict):
                    pricing = mv["pricing"]
                    inp = pricing.get("input", pricing.get("prompt"))
                    out = pricing.get("output", pricing.get("completion"))
                    try:
                        if (
                            inp is not None
                            and out is not None
                            and not isinstance(inp, bool)
                            and not isinstance(out, bool)
                        ):
                            c = (float(inp), float(out))
                    except (TypeError, ValueError):
                        c = None
                if c is not None and str(mk) not in costs:
                    costs[str(mk)] = c
    except Exception:
        pass
    return costs


def discover_live_model_catalog(
    *,
    workspace_path: Path | None = None,
    providers: Iterable[str] | None = None,
    include_cli_probe: bool = True,
    force_refresh: bool = False,
) -> list[LiveModelEntry]:
    """Discover real-time official API / runtime and custom-registered models (zero builtin fallback).

    Returns entries sorted with Free models first, Paid models second, and strictly by
    ``(provider.casefold(), model.casefold())`` within each tier.
    """
    from irh.application.cli_config import get_custom_models_for_provider

    if providers is None:
        prov_list = list(VERIFIED_CAPABILITIES.keys())
    else:
        prov_list = list(
            dict.fromkeys(
                p.strip().lower() for p in providers if p.strip().lower() in VERIFIED_CAPABILITIES
            )
        )

    if force_refresh:
        if providers is None:
            reset_live_catalog_caches()
        else:
            with _CATALOG_LOCK:
                for p_item in prov_list:
                    _REMOTE_CATALOG_CACHE.pop(p_item, None)
                if "opencode" in prov_list:
                    _REMOTE_OPENCODE_EFFORTS.clear()
                    _REMOTE_OPENCODE_COSTS.clear()
                if "openrouter" in prov_list:
                    _REMOTE_OPENROUTER_EFFORTS.clear()

    is_default_discover = discover_live_provider_models is _ORIG_DISCOVER_LIVE_PROVIDER_MODELS
    _, oc_costs = (
        _load_opencode_catalog(force_refresh=force_refresh) if not is_default_discover else ({}, {})
    )
    cline_costs = (
        _load_cline_model_costs() if ("cline" in prov_list and not is_default_discover) else {}
    )

    prewarmed = False
    if is_default_discover and len(prov_list) > 1:
        with ThreadPoolExecutor(max_workers=min(len(prov_list), 6)) as pool:
            futs = [
                pool.submit(_get_provider_remote_catalog, prov, force_refresh=force_refresh)
                for prov in prov_list
            ]
            for fut in futs:
                fut.result()
        prewarmed = True

    entries: list[LiveModelEntry] = []
    for prov in prov_list:
        live_models = discover_live_provider_models(
            prov,
            include_cli_probe=(include_cli_probe and prov == "opencode"),
            force_refresh=(False if prewarmed else force_refresh),
        )
        remote_by_model: dict[str, LiveModelEntry] = {}
        if is_default_discover:
            with _CATALOG_LOCK:
                if prov in _REMOTE_CATALOG_CACHE:
                    remote_by_model = {e.model: e for e in _REMOTE_CATALOG_CACHE[prov][0]}

        custom_models = get_custom_models_for_provider(prov, workspace_path=workspace_path)
        seen_src: dict[str, Literal["live-sync", "custom"]] = {}
        for m in live_models:
            seen_src.setdefault(m, "live-sync")
        for m in custom_models:
            seen_src.setdefault(m, "custom")

        for mod, src in seen_src.items():
            if src == "live-sync" and mod in remote_by_model:
                entries.append(remote_by_model[mod])
                continue
            base_mod = mod.split("#", 1)[0].strip()
            cost: tuple[float, float] | None = None
            if prov == "opencode":
                without_magpie = base_mod.removeprefix("magpie/")
                bare, _ = normalize_opencode_http_model(base_mod)
                for cand in (base_mod, without_magpie, bare, f"opencode/{bare}"):
                    if cand in _REMOTE_OPENCODE_COSTS:
                        cost = _REMOTE_OPENCODE_COSTS[cand]
                        break
                    if cand in oc_costs:
                        cost = oc_costs[cand]
                        break
            elif prov == "cline":
                cost = cline_costs.get(base_mod)

            tier = classify_model_tier(prov, mod, cost=cost)
            efforts = tuple(discover_model_reasoning_efforts(prov, mod))
            entries.append(
                LiveModelEntry(
                    provider=prov,
                    model=mod,
                    tier=tier,
                    source=src,
                    efforts=efforts,
                    input_cost=cost[0] if cost is not None else None,
                    output_cost=cost[1] if cost is not None else None,
                )
            )

    entries.sort(
        key=lambda e: (0 if e.tier == "free" else 1, e.provider.casefold(), e.model.casefold())
    )
    return entries


def split_live_model_catalog(
    entries: Sequence[LiveModelEntry],
) -> tuple[list[LiveModelEntry], list[LiveModelEntry]]:
    """Split LiveModelEntry sequence into (free_entries, paid_entries) sorted by (provider, model)."""
    free_entries = sorted(
        (e for e in entries if e.tier == "free"),
        key=lambda e: (e.provider.casefold(), e.model.casefold()),
    )
    paid_entries = sorted(
        (e for e in entries if e.tier == "paid"),
        key=lambda e: (e.provider.casefold(), e.model.casefold()),
    )
    return free_entries, paid_entries


def discover_model_reasoning_efforts(
    provider: str,
    model: str | None = None,
) -> list[str]:
    """Return the exact available reasoning efforts for (provider, model) from local CLI metadata.

    Never returns hardcoded presets for models that do not support reasoning effort selection.
    """
    cap = get_provider_capability(provider)
    if model is None or not model.strip():
        return list(cap.supported_reasoning_efforts)

    base_model = model.split("#", 1)[0].strip()
    p_low = cap.provider

    # 1. Read OpenCode user config variants from ~/.config/opencode/opencode.jsonc
    oc_explicit_map: dict[str, list[str]] = {}
    oc_short_map: dict[str, list[str]] = {}
    try:
        op_cfg = Path.home() / ".config" / "opencode" / "opencode.jsonc"
        if op_cfg.is_file():
            raw_txt = re.sub(
                r"^\s*//.*$",
                "",
                op_cfg.read_text(encoding="utf-8", errors="ignore"),
                flags=re.M,
            )
            od = json.loads(raw_txt)
            if isinstance(od, dict) and isinstance(od.get("provider"), dict):
                for pk, pv in od["provider"].items():
                    if isinstance(pv, dict) and isinstance(pv.get("models"), dict):
                        for mk, mv in pv["models"].items():
                            if isinstance(mv, dict):
                                v_keys = [
                                    str(k).strip()
                                    for k in (mv.get("variants") or {}).keys()
                                    if str(k).strip()
                                ]
                                oc_explicit_map[f"{pk}/{mk}"] = v_keys
                                oc_short_map[str(mk)] = v_keys
                                short_mk = str(mk).split("/")[-1]
                                oc_short_map[short_mk] = v_keys
                                oc_short_map[short_mk.removesuffix("-free")] = v_keys
    except Exception:
        pass

    # 2. Read OpenCode official catalog (opencode.db kv 'models-dev:catalog' & ~/.cache/magpie/models.json)
    oc_catalog_map = _load_opencode_catalog_efforts()

    # 3. Read Codex model supported_reasoning_levels from ~/.codex/models_cache.json
    codex_map: dict[str, list[str]] = {}
    try:
        codex_cache = Path.home() / ".codex" / "models_cache.json"
        if codex_cache.is_file():
            cd = json.loads(codex_cache.read_text(encoding="utf-8"))
            if isinstance(cd, dict):
                for item in cd.get("models", []):
                    if isinstance(item, dict) and isinstance(item.get("slug"), str):
                        slug = item["slug"].strip()
                        lvls = [
                            str(x.get("effort")).strip()
                            for x in (item.get("supported_reasoning_levels") or [])
                            if isinstance(x, dict)
                            and isinstance(x.get("effort"), str)
                            and x["effort"].strip()
                        ]
                        codex_map[slug] = lvls
    except Exception:
        pass

    if p_low == "codex":
        if base_model in codex_map:
            return codex_map[base_model]
        if base_model in oc_explicit_map:
            return oc_explicit_map[base_model]
        if base_model in oc_short_map:
            return oc_short_map[base_model]
        if base_model in cap.supported_models:
            return list(cap.supported_reasoning_efforts)
        return []

    if p_low == "opencode":
        if base_model in oc_explicit_map:
            return oc_explicit_map[base_model]
        bare_model, _ = normalize_opencode_http_model(base_model)
        if (
            "opencode" not in _REMOTE_CATALOG_CACHE
            and discover_live_provider_models is _ORIG_DISCOVER_LIVE_PROVIDER_MODELS
        ):
            _get_provider_remote_catalog("opencode", force_refresh=False)
        for remote_key in (base_model, bare_model, f"opencode/{bare_model}"):
            if remote_key in _REMOTE_OPENCODE_EFFORTS:
                return list(_REMOTE_OPENCODE_EFFORTS[remote_key])
        if base_model in oc_catalog_map:
            return oc_catalog_map[base_model]
        without_magpie = base_model.removeprefix("magpie/")
        if without_magpie in oc_catalog_map:
            return oc_catalog_map[without_magpie]
        if without_magpie in codex_map:
            return codex_map[without_magpie]
        leaf = base_model.split("/")[-1]
        leaf_no_free = leaf.removesuffix("-free")
        for candidate in (
            f"opencode/{leaf}",
            f"opencode/{leaf_no_free}",
            f"opencode-zen-free/{leaf}",
            f"opencode-zen-free/{leaf_no_free}",
            leaf,
            leaf_no_free,
        ):
            if candidate in oc_catalog_map:
                return oc_catalog_map[candidate]
            if candidate in oc_short_map:
                return oc_short_map[candidate]
            if candidate in codex_map:
                return codex_map[candidate]
        return []

    if p_low == "cline":
        # Check ~/.cline/data/settings/models.json capabilities first
        try:
            cline_models_path = Path.home() / ".cline" / "data" / "settings" / "models.json"
            if cline_models_path.is_file():
                cmd_data = json.loads(cline_models_path.read_text(encoding="utf-8"))
                if isinstance(cmd_data, dict) and isinstance(cmd_data.get("providers"), dict):
                    for pv in cmd_data["providers"].values():
                        if isinstance(pv, dict) and isinstance(pv.get("models"), dict):
                            if base_model in pv["models"]:
                                m_meta = pv["models"][base_model]
                                caps = (
                                    m_meta.get("capabilities") if isinstance(m_meta, dict) else None
                                ) or []
                                if "reasoning" not in caps:
                                    return []
        except Exception:
            pass
        if base_model in oc_explicit_map:
            return oc_explicit_map[base_model]
        if base_model in oc_short_map:
            return oc_short_map[base_model]
        if base_model in oc_catalog_map:
            return oc_catalog_map[base_model]
        if base_model in codex_map:
            return codex_map[base_model]
        if base_model in cap.supported_models:
            return list(cap.supported_reasoning_efforts)
        return []

    if p_low == "openrouter":
        from irh.application.auth_manager import has_configured_api_key

        if (
            "openrouter" not in _REMOTE_CATALOG_CACHE
            and discover_live_provider_models is _ORIG_DISCOVER_LIVE_PROVIDER_MODELS
        ):
            try:
                if has_configured_api_key("openrouter"):
                    _get_provider_remote_catalog("openrouter", force_refresh=False)
            except Exception:
                pass
        with _CATALOG_LOCK:
            if base_model in _REMOTE_OPENROUTER_EFFORTS:
                return list(_REMOTE_OPENROUTER_EFFORTS[base_model])
        return []

    return []


def validate_reasoning_effort(
    provider: str,
    reasoning_effort: str | None = None,
    model: str | None = None,
) -> ProviderCapability:
    """Validate an optional model-specific reasoning-effort override."""
    cap = get_provider_capability(provider)
    if reasoning_effort is None:
        return cap
    supported = discover_model_reasoning_efforts(provider, model)
    if model is not None and not supported and cap.supported_reasoning_efforts:
        # If model was a builtin fixture model, allow provider's verified efforts
        if model in cap.supported_models:
            supported = list(cap.supported_reasoning_efforts)
    if reasoning_effort not in supported:
        supported_desc = supported or ["none (not configurable for this model)"]
        raise UnsupportedReasoningEffortError(
            f"Unsupported reasoning effort '{reasoning_effort}' for provider '{provider}'"
            f"{f' model {model!r}' if model else ''}. "
            f"Supported efforts: {supported_desc}"
        )
    return cap


def cli_environment(provider: str) -> dict[str, str]:
    """Return a strictly allowlisted minimal child-process environment for a CLI provider.

    Replaces wholesale ``os.environ.copy()`` so unrelated host credentials (e.g.
    ``GITHUB_TOKEN``, ``AWS_*``, ``ANTHROPIC_API_KEY``, ``OPENAI_API_KEY``,
    ``IRH_*_API_KEY``) are never exposed to third-party CLIs.
    """
    p_low = provider.strip().lower()
    env = _copy_base_environment()
    if p_low == "cline":
        for key, val in os.environ.items():
            if key.startswith("CLINE_"):
                env[key] = val
    elif p_low == "codex":
        for key, val in os.environ.items():
            if key.startswith("CODEX_"):
                env[key] = val
    elif p_low == "opencode":
        for key, val in os.environ.items():
            if key.startswith("OPENCODE_"):
                env[key] = val
    elif p_low == "ollama":
        for key, val in os.environ.items():
            if key.startswith("OLLAMA_") or key == "IRH_OLLAMA_BASE_URL":
                env[key] = val
    elif p_low in ("api", "openrouter"):
        return http_provider_environment(p_low)

    if p_low in {"codex", "cline", "opencode", "ollama"}:
        for name in _PROXY_ENV_KEYS:
            env.pop(name, None)
    return env


def create_opencode_restricted_runtime(
    *, allow_web_search: bool = False
) -> tuple[Path, dict[str, str]]:
    """Create an isolated temporary OpenCode config file disabling write/exec tools where supported."""
    runtime_dir = Path(tempfile.mkdtemp(prefix="irh_opencode_runtime_"))
    cfg_path = runtime_dir / "opencode.json"
    permissions: dict[str, str] = {
        "bash": "deny",
        "edit": "deny",
        "write": "deny",
        "patch": "deny",
        "multiedit": "deny",
        "read": "deny",
        "glob": "deny",
        "grep": "deny",
        "list": "deny",
        "todowrite": "deny",
        "todoread": "deny",
        "task": "deny",
        "webfetch": "allow" if allow_web_search else "deny",
        "websearch": "allow" if allow_web_search else "deny",
    }
    cfg_payload = {
        "$schema": "https://opencode.ai/config.json",
        "permission": permissions,
        "mcp": {},
    }
    cfg_path.write_text(json.dumps(cfg_payload, ensure_ascii=False), encoding="utf-8")
    env = cli_environment("opencode")
    env["OPENCODE_CONFIG"] = str(cfg_path)
    return runtime_dir, env


def assert_safe_provider_invocation(
    *,
    provider: str,
    transport: str,
    cmd: Sequence[str],
    exec_cwd: Path | None,
    allow_web_search: bool = False,
    require_text_only: bool = False,
    cline_runtime_dir: Path | None = None,
    block_unsandboxed_cli: bool = False,
) -> str:
    """Centralized pre-Popen least-privilege & isolation assertion across providers.

    Returns truthful ``sandbox_strength`` classification for ``execution_trace``.
    """
    p_low = provider.strip().lower()
    if transport == "http":
        if "irh.infrastructure.executors.http_provider_cli" not in cmd:
            raise ValueError(
                f"Unsafe HTTP provider invocation for '{provider}': must invoke http_provider_cli."
            )
        return "HTTP_NO_TOOLS"

    if exec_cwd is None:
        raise ValueError(
            f"Unsafe CLI invocation for '{provider}': isolated empty working directory is required."
        )
    if exec_cwd.exists() and any(exec_cwd.iterdir()):
        raise ValueError(
            f"Unsafe CLI invocation for '{provider}': exec_cwd '{exec_cwd}' is non-empty."
        )

    if p_low == "codex":
        if not allow_web_search:
            if "--ephemeral" not in cmd or "--skip-git-repo-check" not in cmd:
                raise ValueError(
                    "Codex CLI invocation must include --ephemeral and --skip-git-repo-check."
                )
            has_ro = False
            for idx, tok in enumerate(cmd):
                if tok == "--sandbox" and idx + 1 < len(cmd) and cmd[idx + 1] == "read-only":
                    has_ro = True
                    break
            if not has_ro:
                raise ValueError(
                    "Codex CLI invocation with allow_web_search=False must use '--sandbox read-only'."
                )
            if any("web_search=" in str(tok) and "live" in str(tok) for tok in cmd):
                raise ValueError(
                    "Codex CLI must not enable web_search=live when allow_web_search=False."
                )
        return "OS_SANDBOX_READ_ONLY"

    if p_low == "cline":
        if "--auto-approve" in cmd:
            auto_idx = list(cmd).index("--auto-approve")
            if auto_idx + 1 >= len(cmd) or cmd[auto_idx + 1] != "false":
                raise ValueError("Cline CLI invocation must enforce '--auto-approve false'.")
        else:
            raise ValueError("Cline CLI invocation missing '--auto-approve false'.")
        if require_text_only and "--json" not in cmd:
            raise ValueError("Cline require_text_only=True invocation must pass '--json'.")
        if not allow_web_search:
            if cline_runtime_dir is None:
                raise ValueError("Cline CLI invocation requires isolated cline_runtime_dir.")
            global_settings_path = cline_runtime_dir / "global-settings.json"
            mcp_settings_path = cline_runtime_dir / "mcp-settings.json"
            if not global_settings_path.is_file() or not mcp_settings_path.is_file():
                raise ValueError(
                    "Cline isolated runtime missing global-settings.json or mcp-settings.json."
                )
            try:
                gs = json.loads(global_settings_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid Cline global-settings.json: {exc}") from exc
            disabled = set(gs.get("disabledTools") or [])
            missing_disabled = [t for t in CLINE_TEXT_ONLY_TOOL_NAMES if t not in disabled]
            if missing_disabled or gs.get("toolAutoApprove") is not False:
                raise ValueError(
                    f"Cline disabledTools/toolAutoApprove invariant violated: missing={missing_disabled}"
                )
            if mcp_settings_path.read_text(encoding="utf-8").strip() != "{}":
                raise ValueError("Cline isolated mcp-settings.json must be empty '{}'.")
        return "CLI_TOOLS_DISABLED"

    if p_low == "opencode":
        if block_unsandboxed_cli:
            raise ValueError(
                "Blocked OpenCode CLI fallback: native OS sandbox is unavailable and "
                "security.block_unsandboxed_cli=True."
            )
        return "PROMPT_ONLY_DEGRADED"

    return "UNVERIFIED_CLI"


def is_provider_timeout_failure(provider: str, error_message: str, stderr: str = "") -> bool:
    """Recognize a provider-reported timeout returned as a non-zero exit.

    Some subscription CLIs enforce their own deadline and exit with code 1
    instead of allowing the parent process to raise ``TimeoutExpired``.  Only
    an explicit timeout diagnostic is retryable; an arbitrary non-zero exit
    remains fail-closed and is not retried.
    """
    del provider  # The markers are intentionally safe for every registered CLI.
    combined = f"{error_message}\n{stderr}".casefold()
    return any(
        marker in combined for marker in ("timed out", "timeout", "time out", "deadline exceeded")
    )


def is_provider_unavailable_failure(provider: str, error_message: str, stderr: str = "") -> bool:
    """Recognize a provider-side quota or rate-limit failure.

    Subscription CLIs commonly report exhausted usage as a non-zero exit with
    no structured response.  This is a provider availability state, not a
    malformed JSON response and not a retryable timeout.  Keep the marker set
    deliberately narrow so arbitrary non-zero exits remain fail-closed.
    """
    del provider  # The markers are intentionally safe for every registered CLI.
    combined = f"{error_message}\n{stderr}".casefold()
    return any(
        marker in combined
        for marker in (
            "usage limit",
            "usage_limit",
            "rate limit",
            "rate_limit",
            "quota exceeded",
            "quota_exceeded",
            "too many requests",
            "out of credits",
            "insufficient credits",
            "no credits left",
            "credit limit",
            "entitlement_error",
            "not subscribed to required model plan",
            "subscription required",
        )
    )


@dataclass(frozen=True)
class LiveCapabilityReport:
    """Dynamic live probe result for a provider CLI on the host system (A4)."""

    provider: str
    binary_path: str | None
    installed: bool
    detected_version: str | None
    auth_status: Literal["CONFIGURED", "MISSING", "UNVERIFIED"]
    probe_timestamp: str
    error_message: str | None = None
    supported_models: list[str] = field(default_factory=list)
    default_model: str = ""
    diagnostics: dict[str, Any] = field(default_factory=dict)


def probe_provider_capability(
    provider: str, check_auth: bool = True, workspace_path: Path | None = None
) -> LiveCapabilityReport:
    """Probe live capability of provider CLI on the host system without consuming call budget.

    Detects actual installed binary, runtime version, and auth readiness dynamically.
    Never hardcodes CONFIGURED.
    """
    import datetime
    import os

    p_lower = provider.lower()
    if p_lower not in VERIFIED_CAPABILITIES:
        return LiveCapabilityReport(
            provider=provider,
            binary_path=None,
            installed=False,
            detected_version=None,
            auth_status="MISSING",
            probe_timestamp=datetime.datetime.now(datetime.UTC).isoformat(),
            error_message=f"Unsupported provider '{provider}'. Supported: {list(VERIFIED_CAPABILITIES.keys())}",
        )

    spec = VERIFIED_CAPABILITIES[p_lower]
    from irh.application.cli_config import get_custom_models_for_provider

    custom = get_custom_models_for_provider(p_lower, workspace_path=workspace_path)
    combined_models = list(dict.fromkeys([*spec.supported_models, *custom]))

    if p_lower in ("api", "openrouter", "ollama"):
        from irh.application.auth_manager import (
            load_credentials_store,
            resolve_http_endpoint_config,
        )

        ep = resolve_http_endpoint_config(p_lower)
        store = load_credentials_store()
        if p_lower in ("api", "openrouter"):
            a_status: Literal["CONFIGURED", "MISSING", "UNVERIFIED"] = (
                "CONFIGURED" if ep.api_key else "MISSING"
            )
        else:
            has_ollama_bin = bool(
                shutil.which("ollama") or Path("/opt/homebrew/bin/ollama").is_file()
            )
            a_status = (
                "CONFIGURED" if ("ollama" in store.endpoints or has_ollama_bin) else "UNVERIFIED"
            )
        return LiveCapabilityReport(
            provider=p_lower,
            binary_path=ep.base_url,
            installed=True,
            detected_version=spec.detected_version,
            auth_status=a_status,
            probe_timestamp=datetime.datetime.now(datetime.UTC).isoformat(),
            supported_models=combined_models,
            default_model=ep.default_model or spec.default_model,
            diagnostics={"base_url": ep.base_url, "transport": "http"},
        )

    if p_lower in ("opencode", "cline", "codex"):
        from irh.application.auth_manager import EndpointCredential, resolve_http_endpoint_config

        ep_opt: EndpointCredential | None = None
        try:
            ep_opt = resolve_http_endpoint_config(p_lower)
        except Exception:
            ep_opt = None
        if ep_opt is not None and ep_opt.api_key and ep_opt.api_key.strip():
            key_mode = (
                "public-free-only"
                if (p_lower == "opencode" and ep_opt.api_key == "public")
                else "api-key"
            )
            return LiveCapabilityReport(
                provider=p_lower,
                binary_path=ep_opt.base_url,
                installed=True,
                detected_version=f"{p_lower}-http-api",
                auth_status="CONFIGURED",
                probe_timestamp=datetime.datetime.now(datetime.UTC).isoformat(),
                supported_models=combined_models,
                default_model=ep_opt.default_model or spec.default_model,
                diagnostics={
                    "transport": "http",
                    "base_url": ep_opt.base_url,
                    "key_mode": key_mode,
                },
            )

    bin_name = p_lower
    found_bin = shutil.which(bin_name) or shutil.which(spec.default_binary)

    if not found_bin:
        cand = Path(spec.default_binary)
        if cand.is_file() and os.access(cand, os.X_OK):
            found_bin = str(cand)

    if not found_bin:
        return LiveCapabilityReport(
            provider=p_lower,
            binary_path=None,
            installed=False,
            detected_version=None,
            auth_status="MISSING",
            probe_timestamp=datetime.datetime.now(datetime.UTC).isoformat(),
            error_message=f"Binary for provider '{p_lower}' not found in PATH or at '{spec.default_binary}'",
            supported_models=combined_models,
            default_model=spec.default_model,
        )

    detected_version: str | None = None
    try:
        ver_proc = subprocess.run(
            [found_bin, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if ver_proc.returncode == 0:
            out = (ver_proc.stdout + " " + ver_proc.stderr).strip()
            import re

            m = re.search(r"(\d+\.\d+(?:\.\d+)?)", out)
            if m:
                detected_version = m.group(1)
            else:
                detected_version = out.splitlines()[0] if out else "detected"
    except Exception as exc:
        detected_version = f"probe_failed: {exc}"

    auth_status: Literal["CONFIGURED", "MISSING", "UNVERIFIED"] = "UNVERIFIED"
    diag: dict[str, Any] = {"transport": "cli"}

    if check_auth:
        try:
            if p_lower == "codex":
                auth_proc = subprocess.run(
                    [found_bin, "doctor"],
                    capture_output=True,
                    text=True,
                    timeout=8,
                    check=False,
                )
                diag["doctor_code"] = auth_proc.returncode
                diag["doctor_summary"] = auth_proc.stdout[:200]
                if auth_proc.returncode == 0 or "ok" in auth_proc.stdout.lower():
                    auth_status = "CONFIGURED"
                else:
                    auth_status = "MISSING"
            elif p_lower == "opencode":
                models_proc = subprocess.run(
                    [found_bin, "models", "--standalone"],
                    capture_output=True,
                    text=True,
                    timeout=8,
                    check=False,
                    env=cli_environment("opencode"),
                )
                diag["models_code"] = models_proc.returncode
                if models_proc.returncode == 0 and "opencode/" in models_proc.stdout.lower():
                    auth_status = "CONFIGURED"
                else:
                    auth_status = "MISSING"
            elif p_lower == "cline":
                import json

                config_path = Path.home() / ".cline" / "data" / "settings" / "providers.json"
                diag["config_file"] = str(config_path)
                if config_path.is_file():
                    config = json.loads(config_path.read_text(encoding="utf-8"))
                    provider_config = config.get("providers", {}).get("cline", {})
                    settings = provider_config.get("settings", {})
                    auth = settings.get("auth", {})
                    diag["configured_model"] = settings.get("model", "")
                    if (auth.get("accessToken") or auth.get("refreshToken")) and settings.get(
                        "model"
                    ):
                        auth_status = "CONFIGURED"
                    else:
                        auth_status = "MISSING"
                else:
                    auth_status = "MISSING"
        except Exception as exc:
            auth_status = "UNVERIFIED"
            diag["probe_error"] = str(exc)

    from irh.application.cli_config import get_custom_models_for_provider

    custom = get_custom_models_for_provider(p_lower, workspace_path=workspace_path)
    combined_models = list(dict.fromkeys([*spec.supported_models, *custom]))
    return LiveCapabilityReport(
        provider=p_lower,
        binary_path=str(found_bin),
        installed=True,
        detected_version=detected_version,
        auth_status=auth_status,
        probe_timestamp=datetime.datetime.now(datetime.UTC).isoformat(),
        supported_models=combined_models,
        default_model=spec.default_model,
        diagnostics=diag,
    )
