"""Parsing and redaction boundary for the PXY1 network profile."""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from irh.contracts.network_profile import NetworkProfile

_REDACTED = "[REDACTED]"
_SENSITIVE_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "authorization",
        "cookie",
        "credential",
        "credentials",
        "password",
        "passwd",
        "secret",
        "token",
        "username",
    }
)
_URL_USERINFO_RE = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://)[^/@\s?#]+@")
_BEARER_RE = re.compile(r"(?i)(\bbearer\s+)[a-z0-9._~+/=-]{8,}")
_ASSIGNMENT_RE = re.compile(
    r"(?i)(\b(?:api[_ -]?key|authorization|cookie|credential|password|passwd|secret|token)\s*[=:]\s*)([^\s,;]+)"
)


class NetworkProfileParseError(ValueError):
    """A stable profile error that never includes raw input or validation context."""


def _sanitized_validation_error(error: ValidationError) -> NetworkProfileParseError:
    issues = error.errors(
        include_url=False,
        include_context=False,
        include_input=False,
    )
    error_types = sorted({str(issue.get("type", "validation_error")) for issue in issues})
    return NetworkProfileParseError(
        "invalid network profile "
        f"(validation_error_count={len(issues)}; error_types={','.join(error_types)})"
    )


def parse_network_profile(value: Mapping[str, Any]) -> NetworkProfile:
    """Parse one mapping without consulting environment or system proxy state."""
    if not isinstance(value, Mapping):
        error = NetworkProfileParseError("network profile must be a TOML/JSON table")
        del value
        raise error

    parsed: NetworkProfile | None = None
    sanitized_error: NetworkProfileParseError | None = None
    try:
        parsed = NetworkProfile.model_validate(dict(value))
    except ValidationError as error:
        sanitized_error = _sanitized_validation_error(error)
    del value
    if sanitized_error is not None:
        raise sanitized_error
    assert parsed is not None
    return parsed


def load_network_profile(path: Path | str) -> NetworkProfile:
    """Load a TOML profile, with JSON accepted only for schema/evidence tooling."""
    profile_path = Path(path)
    raw = profile_path.read_bytes()
    value: Any = None
    document_error: NetworkProfileParseError | None = None
    try:
        if profile_path.suffix.casefold() == ".json":
            value = json.loads(raw.decode("utf-8"))
        else:
            value = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, tomllib.TOMLDecodeError):
        document_error = NetworkProfileParseError("invalid network profile document")
    del raw
    if document_error is not None:
        del value
        del profile_path
        raise document_error

    parsed: NetworkProfile | None = None
    profile_error: NetworkProfileParseError | None = None
    try:
        parsed = parse_network_profile(value)
    except NetworkProfileParseError as error:
        profile_error = NetworkProfileParseError(str(error))
    del value
    del profile_path
    if profile_error is not None:
        raise profile_error
    assert parsed is not None
    return parsed


def _redact_string(value: str, secret_values: tuple[str, ...]) -> str:
    result = value
    for secret in secret_values:
        if secret:
            result = result.replace(secret, _REDACTED)
    result = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", result)
    result = _BEARER_RE.sub(r"\1[REDACTED]", result)
    return _ASSIGNMENT_RE.sub(rf"\1{_REDACTED}", result)


def redact_sensitive(value: Any, *, secret_values: Iterable[str] = ()) -> Any:
    """Recursively redact secret fields, URL userinfo, and explicit canaries.

    The returned structure is newly allocated for mappings and sequences.  A
    caller must still avoid persisting the original object that contains a
    ``SecretValue.reveal()`` result.
    """
    secrets = tuple(secret_values)
    if isinstance(value, Mapping):
        redacted: dict[Any, Any] = {}
        for key, item in value.items():
            if isinstance(key, str) and key.casefold() in _SENSITIVE_KEYS:
                redacted[key] = _REDACTED
            else:
                redacted[key] = redact_sensitive(item, secret_values=secrets)
        return redacted
    if isinstance(value, str):
        return _redact_string(value, secrets)
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray, str)):
        return [redact_sensitive(item, secret_values=secrets) for item in value]
    if isinstance(value, (bytes, bytearray)):
        return _REDACTED
    return value


def redacted_profile_dict(profile: NetworkProfile) -> dict[str, Any]:
    """Return a JSON-safe, secret-free profile representation for evidence."""
    value = profile.model_dump(mode="json", by_alias=True, exclude_none=True)
    redacted = redact_sensitive(value)
    assert isinstance(redacted, dict)
    return redacted
