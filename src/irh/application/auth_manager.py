"""v0.5 Dual-Track Authentication & Credentials Manager ('irh auth' / '/auth').

Supports:
1. Local CLI subscription providers ('codex', 'opencode', 'cline') — zero API key storage,
   with helper to launch interactive CLI login flows.
2. Direct HTTP API credentials ('api', 'openrouter', 'opencode', 'cline', 'codex') and Local Ollama ('ollama')
   endpoints — stored outside the git repository in ~/.config/irh/credentials.json with strict 0600 permissions.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from dataclasses import asdict
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlsplit

from pydantic import BaseModel, ConfigDict, Field

from irh.application.cli_config import register_custom_model, set_cli_config_value
from irh.infrastructure.retrieval.http import (
    _is_loopback_host,
    _parse_ip_literal,
    _unsafe_address,
)

DEFAULT_API_BASE_URL = "https://api.openai.com/v1"
DEFAULT_OPENROUTER_API_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434/v1"
DEFAULT_OPENCODE_ZEN_BASE_URL = "https://opencode.ai/zen/v1"
DEFAULT_CLINE_API_BASE_URL = "https://api.cline.bot/api/v1"
DEFAULT_CODEX_API_BASE_URL = "https://api.openai.com/v1"

HTTP_API_PROVIDERS: tuple[str, ...] = ("api", "openrouter", "opencode", "cline", "codex")

PROVIDER_DEFAULT_BASE_URLS: dict[str, str] = {
    "api": DEFAULT_API_BASE_URL,
    "openrouter": DEFAULT_OPENROUTER_API_BASE_URL,
    "ollama": DEFAULT_OLLAMA_BASE_URL,
    "opencode": DEFAULT_OPENCODE_ZEN_BASE_URL,
    "cline": DEFAULT_CLINE_API_BASE_URL,
    "codex": DEFAULT_CODEX_API_BASE_URL,
}

PROVIDER_ENV_KEY_VARS: dict[str, tuple[str, ...]] = {
    "api": ("IRH_API_KEY", "OPENAI_API_KEY"),
    "openrouter": ("IRH_OPENROUTER_API_KEY", "OPENROUTER_API_KEY"),
    "opencode": ("IRH_OPENCODE_API_KEY", "OPENCODE_API_KEY"),
    "cline": ("IRH_CLINE_API_KEY", "CLINE_API_KEY"),
    "codex": ("IRH_CODEX_API_KEY", "CODEX_API_KEY"),
}

PROVIDER_ENV_URL_VARS: dict[str, str] = {
    "api": "IRH_API_BASE_URL",
    "openrouter": "IRH_OPENROUTER_BASE_URL",
    "ollama": "IRH_OLLAMA_BASE_URL",
    "opencode": "IRH_OPENCODE_BASE_URL",
    "cline": "IRH_CLINE_BASE_URL",
    "codex": "IRH_CODEX_BASE_URL",
}


class EndpointCredential(BaseModel):
    """Stored credential for a direct HTTP provider ('api' or 'ollama')."""

    model_config = ConfigDict(extra="forbid")

    provider: str
    base_url: str
    api_key: str | None = None
    default_model: str | None = None
    updated_at: str | None = None


class CredentialsStore(BaseModel):
    """Root structure of ~/.config/irh/credentials.json (mode 0600)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = "v0.5.credentials.v1"
    endpoints: dict[str, EndpointCredential] = Field(default_factory=dict)


def get_credentials_path() -> Path:
    """Resolve user-level credentials file path (outside git repository)."""
    env_override = os.environ.get("IRH_CREDENTIALS_PATH", "").strip()
    if env_override:
        return Path(env_override).expanduser().resolve()
    xdg_config = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base_dir = Path(xdg_config).expanduser() if xdg_config else (Path.home() / ".config")
    return base_dir / "irh" / "credentials.json"


def mask_api_key(key: str | None) -> str:
    """Mask an API key so raw secrets are never printed to stdout or logs."""
    if not key or not key.strip():
        return "(not set)"
    clean = key.strip()
    if len(clean) <= 8:
        return "****"
    return f"{clean[:4]}****{clean[-4:]}"


def load_credentials_store() -> CredentialsStore:
    """Load credentials store from disk, returning empty store if absent."""
    path = get_credentials_path()
    try:
        if not path.is_file():
            return CredentialsStore()
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return CredentialsStore.model_validate(raw)
    except OSError:
        return CredentialsStore()
    except Exception:
        pass
    return CredentialsStore()


def _validate_api_base_url(base_url: str) -> str:
    """Validate OpenAI-compatible API base_url against SSRF, private IPs, and cleartext remote HTTP."""
    clean = base_url.strip().rstrip("/")
    if not clean or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in clean):
        raise ValueError("API base_url must not be empty or contain whitespace/control characters.")
    try:
        parsed = urlsplit(clean)
    except ValueError as exc:
        raise ValueError(f"Malformed API base_url '{base_url}': {exc}") from exc
    if parsed.scheme not in ("http", "https"):
        raise ValueError("API base_url must start with http:// or https://")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("API base_url must not contain userinfo (username/password).")
    if parsed.fragment or "#" in clean:
        raise ValueError("API base_url must not contain a URL fragment.")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"API base_url has an invalid port: {exc}") from exc

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("API base_url must contain a hostname.")

    ip = _parse_ip_literal(host)
    if ip is not None:
        if getattr(ip, "ipv4_mapped", None) is not None:
            raise ValueError(f"Blocked IPv4-mapped IPv6 API base_url IP address: '{ip}'.")
        if _is_loopback_host(host):
            return clean
        reason = _unsafe_address(ip)
        if reason is not None:
            raise ValueError(
                f"Blocked private/link-local/reserved API base_url IP address: '{ip}' ({reason})."
            )
    elif _is_loopback_host(host):
        return clean

    if parsed.scheme != "https":
        raise ValueError(
            "Remote 'api' base_url must use https:// (cleartext http:// is only allowed for loopback hosts)."
        )
    return clean


def _validate_loopback_ollama_url(url: str) -> str:
    clean_url = url.strip().rstrip("/")
    parsed = urlparse(clean_url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Ollama Base URL must start with http:// or https://")
    host = (parsed.hostname or "").strip().lower()
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(
            f"Ollama endpoint must be a local loopback host (127.0.0.1, localhost, or ::1); got '{host}'."
        )
    return clean_url


def save_credentials_store(store: CredentialsStore) -> Path:
    """Persist credentials store to disk atomically with strict 0600 file permissions."""
    path = get_credentials_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (
        json.dumps(store.model_dump(mode="json"), ensure_ascii=False, indent=2, sort_keys=True)
        + "\n"
    ).encode("utf-8")
    tmp_path = path.parent / f".{path.name}.tmp.{os.getpid()}"
    fd = os.open(
        str(tmp_path),
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
        stat.S_IRUSR | stat.S_IWUSR,
    )
    try:
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
    os.replace(tmp_path, path)
    return path


def resolve_http_endpoint_config(provider: str) -> EndpointCredential:
    """Resolve effective base_url and api_key for 'api', 'openrouter', 'ollama', 'opencode', 'cline', or 'codex'."""
    p_low = provider.strip().lower()
    store = load_credentials_store()
    stored = store.endpoints.get(p_low)

    if p_low == "ollama":
        env_url = os.environ.get(PROVIDER_ENV_URL_VARS["ollama"], "").strip()
        raw_url = (
            stored.base_url if stored and stored.base_url else env_url
        ) or DEFAULT_OLLAMA_BASE_URL
        return EndpointCredential(
            provider="ollama",
            base_url=_validate_loopback_ollama_url(raw_url),
            api_key=(stored.api_key if stored else None) or "ollama-local",
            default_model=(stored.default_model if stored else None) or "qwen2.5:14b",
        )

    if p_low in HTTP_API_PROVIDERS:
        env_key = ""
        for var_name in PROVIDER_ENV_KEY_VARS[p_low]:
            candidate = os.environ.get(var_name, "").strip()
            if candidate:
                env_key = candidate
                break
        env_url = os.environ.get(PROVIDER_ENV_URL_VARS[p_low], "").strip()
        raw_url = (
            stored.base_url if stored and stored.base_url else env_url
        ) or PROVIDER_DEFAULT_BASE_URLS[p_low]
        default_mod = (
            stored.default_model
            if stored and stored.default_model
            else ("gpt-4o-mini" if p_low == "api" else None)
        )
        return EndpointCredential(
            provider=p_low,
            base_url=_validate_api_base_url(raw_url),
            api_key=(stored.api_key if stored and stored.api_key else env_key) or None,
            default_model=default_mod,
        )

    raise ValueError(
        f"Unsupported HTTP endpoint provider '{provider}'. "
        f"Expected one of: {', '.join((*HTTP_API_PROVIDERS, 'ollama'))}."
    )


def has_configured_api_key(provider: str) -> bool:
    """Return True when provider has an API key configured in credentials store or env vars."""
    p_low = provider.strip().lower()
    if p_low not in HTTP_API_PROVIDERS:
        return False
    return bool(resolve_http_endpoint_config(p_low).api_key)


def configure_api_endpoint(
    api_key: str,
    *,
    provider: str = "api",
    base_url: str | None = None,
    default_model: str | None = None,
    workspace_path: Path | None = None,
    activate_role: str | None = None,
) -> EndpointCredential:
    """Save HTTP API endpoint credentials (mode 0600) and optionally register/activate model."""
    from datetime import UTC, datetime

    p_low = provider.strip().lower()
    if p_low not in HTTP_API_PROVIDERS:
        raise ValueError(
            f"Unsupported API provider '{provider}'. Expected one of: {', '.join(HTTP_API_PROVIDERS)}."
        )

    clean_key = api_key.strip()
    if not clean_key:
        raise ValueError("API key must not be empty.")
    effective_url = PROVIDER_DEFAULT_BASE_URLS[p_low] if base_url is None else base_url
    clean_url = _validate_api_base_url(effective_url)
    clean_model = (
        default_model.strip()
        if isinstance(default_model, str) and default_model.strip()
        else ("gpt-4o-mini" if p_low == "api" else None)
    )

    store = load_credentials_store()
    cred = EndpointCredential(
        provider=p_low,
        base_url=clean_url,
        api_key=clean_key,
        default_model=clean_model,
        updated_at=datetime.now(UTC).isoformat(),
    )
    store.endpoints[p_low] = cred
    save_credentials_store(store)

    scope = "workspace" if workspace_path is not None else "user"
    if cred.default_model:
        register_custom_model(p_low, cred.default_model, workspace_path=workspace_path, scope=scope)
    if activate_role in ("executor", "reviewer", "both"):
        roles = ("executor", "reviewer") if activate_role == "both" else (activate_role,)
        for r in roles:
            set_cli_config_value(f"{r}.provider", p_low, workspace_path=workspace_path, scope=scope)
            if cred.default_model:
                set_cli_config_value(
                    f"{r}.model", cred.default_model, workspace_path=workspace_path, scope=scope
                )
    return cred


def configure_ollama_endpoint(
    model: str = "qwen2.5:14b",
    *,
    base_url: str = DEFAULT_OLLAMA_BASE_URL,
    workspace_path: Path | None = None,
    activate_role: str | None = None,
) -> EndpointCredential:
    """Save local Ollama endpoint configuration and register the model."""
    from datetime import UTC, datetime

    clean_model = model.strip() or "qwen2.5:14b"
    clean_url = _validate_loopback_ollama_url(base_url)

    store = load_credentials_store()
    cred = EndpointCredential(
        provider="ollama",
        base_url=clean_url,
        api_key="ollama-local",
        default_model=clean_model,
        updated_at=datetime.now(UTC).isoformat(),
    )
    store.endpoints["ollama"] = cred
    save_credentials_store(store)

    scope = "workspace" if workspace_path is not None else "user"
    register_custom_model("ollama", clean_model, workspace_path=workspace_path, scope=scope)
    if activate_role in ("executor", "reviewer", "both"):
        roles = ("executor", "reviewer") if activate_role == "both" else (activate_role,)
        for r in roles:
            set_cli_config_value(
                f"{r}.provider", "ollama", workspace_path=workspace_path, scope=scope
            )
            set_cli_config_value(
                f"{r}.model", clean_model, workspace_path=workspace_path, scope=scope
            )
    return cred


def remove_endpoint_credentials(provider: str) -> bool:
    """Remove stored HTTP API or Ollama credentials from ~/.config/irh/credentials.json."""
    p_low = provider.strip().lower()
    store = load_credentials_store()
    if p_low in store.endpoints:
        store.endpoints.pop(p_low, None)
        save_credentials_store(store)
        return True
    return False


def build_auth_status_overview(workspace_path: Path | None = None) -> dict[str, Any]:
    """Build a unified authentication status report across CLI and HTTP providers."""
    from irh.infrastructure.executors.capabilities import (
        VERIFIED_CAPABILITIES,
        probe_provider_capability,
    )

    cred_path = get_credentials_path()
    providers_report: dict[str, Any] = {}
    for prov in VERIFIED_CAPABILITIES:
        probe = asdict(
            probe_provider_capability(prov, check_auth=True, workspace_path=workspace_path)
        )
        raw_diag = probe.get("diagnostics")
        diag: dict[str, Any] = raw_diag if isinstance(raw_diag, dict) else {}
        is_http = prov in ("api", "openrouter", "ollama") or diag.get("transport") == "http"
        if is_http:
            ep = resolve_http_endpoint_config(prov)
            probe["base_url"] = ep.base_url
            if prov == "ollama":
                probe["masked_key"] = "not-required (local)"
            elif prov == "opencode" and ep.api_key == "public":
                probe["masked_key"] = "public (free-only)"
            else:
                probe["masked_key"] = mask_api_key(ep.api_key)
            probe["track"] = "http_endpoint"
            probe["transport"] = "http"
        else:
            probe["base_url"] = "local-cli-subprocess"
            probe["masked_key"] = "subscription-cli-session"
            probe["track"] = "cli_subscription"
            probe["transport"] = "cli"
        providers_report[prov] = probe

    try:
        credentials_file_exists = cred_path.is_file()
    except OSError:
        credentials_file_exists = False

    return {
        "credentials_path": str(cred_path),
        "credentials_file_exists": credentials_file_exists,
        "providers": providers_report,
    }


def launch_cli_provider_login(provider: str) -> tuple[int, str]:
    """Launch interactive login command for a CLI subscription provider."""
    import shutil

    p_low = provider.strip().lower()
    login_cmds: dict[str, list[str]] = {
        "codex": ["codex", "login"],
        "opencode": ["opencode", "auth", "login"],
        "cline": ["cline", "auth"],
    }
    if p_low not in login_cmds:
        raise ValueError(
            f"Interactive CLI login is supported for {list(login_cmds.keys())}. "
            f"For 'api', 'openrouter', or 'ollama', use 'irh auth set-key' or 'irh auth ollama'."
        )
    cmd = login_cmds[p_low]
    bin_path = shutil.which(cmd[0]) or f"/opt/homebrew/bin/{cmd[0]}"
    if not Path(bin_path).exists():
        raise RuntimeError(f"CLI binary '{cmd[0]}' is not installed on this machine.")
    full_cmd = [bin_path, *cmd[1:]]
    proc = subprocess.run(full_cmd, check=False)
    return proc.returncode, " ".join(full_cmd)
