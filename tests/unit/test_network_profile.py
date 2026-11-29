"""Offline contract and secret-boundary tests for the PXY1 network profile."""

from __future__ import annotations

import json
import traceback
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from irh.application.network_profile import (
    NetworkProfileParseError,
    load_network_profile,
    parse_network_profile,
    redact_sensitive,
)
from irh.contracts.network_profile import NetworkProfile
from irh.infrastructure.credentials import FixtureKeychainProvider


def _direct_profile() -> dict[str, object]:
    return {
        "schema": "irh.network-profile.v1",
        "profile_id": "direct-default-v1",
        "mode": "direct",
        "dns_mode": "local_pinned",
        "connect_timeout_seconds": 5.0,
    }


def _socks_profile(**overrides: object) -> dict[str, object]:
    value: dict[str, object] = {
        "schema": "irh.network-profile.v1",
        "profile_id": "loopback-socks-v1",
        "mode": "socks5",
        "endpoint_host": "127.0.0.2",
        "endpoint_port": 1080,
        "dns_mode": "local_pinned",
        "connect_timeout_seconds": 5.0,
        "auth": {"mode": "none"},
    }
    value.update(overrides)
    return value


def test_direct_and_explicit_loopback_socks_profiles_are_valid() -> None:
    direct = parse_network_profile(_direct_profile())
    socks = parse_network_profile(_socks_profile())
    proxy_hostname = parse_network_profile(_socks_profile(dns_mode="proxy_hostname"))
    ipv6 = parse_network_profile(_socks_profile(endpoint_host="::1"))

    assert isinstance(direct, NetworkProfile)
    assert direct.mode.value == "direct"
    assert direct.endpoint_host is None
    assert socks.mode.value == "socks5"
    assert socks.endpoint_host == "127.0.0.2"
    assert socks.auth is not None and socks.auth.mode.value == "none"
    assert proxy_hostname.dns_mode == "proxy_hostname"
    assert ipv6.endpoint_host == "::1"


@pytest.mark.parametrize(
    "payload",
    [
        {**_direct_profile(), "endpoint_host": "127.0.0.1"},
        {**_direct_profile(), "endpoint_host": None},
        {**_direct_profile(), "auth": {"mode": "none"}},
        _socks_profile(endpoint_host="localhost"),
        _socks_profile(endpoint_host="10.0.0.1"),
        _socks_profile(endpoint_host="8.8.8.8"),
        _socks_profile(endpoint_host="127.0.0.1/path"),
        _socks_profile(endpoint_host="127.0.0.1?query=1"),
        _socks_profile(endpoint_host="127.0.0.1#fragment"),
        _socks_profile(endpoint_host="user@127.0.0.1"),
        _socks_profile(endpoint_port=0),
        _socks_profile(endpoint_port=65_536),
        _socks_profile(dns_mode="remote"),
        {**_direct_profile(), "dns_mode": "proxy_hostname"},
        _socks_profile(auth={"mode": "none", "password": "do-not-accept"}),
        _socks_profile(
            auth={"mode": "macos_keychain", "provider": "macos_keychain", "service": "svc"}
        ),
        {**_direct_profile(), "unexpected": True},
    ],
)
def test_network_profile_rejects_unsafe_or_unknown_shapes(payload: dict[str, object]) -> None:
    with pytest.raises(NetworkProfileParseError):
        parse_network_profile(payload)


def test_keychain_auth_contains_only_stable_reference_fields() -> None:
    profile = parse_network_profile(
        _socks_profile(
            auth={
                "mode": "macos_keychain",
                "provider": "macos_keychain",
                "service": "irh-w7-loopback",
                "account": "proxy-auth",
            }
        )
    )

    assert profile.auth is not None
    reference = profile.auth.keychain_reference()
    assert reference.model_dump(mode="json") == {
        "provider": "macos_keychain",
        "service": "irh-w7-loopback",
        "account": "proxy-auth",
    }
    assert "password" not in profile.model_dump(mode="json")
    assert "token" not in profile.model_dump(mode="json")
    assert "secret" not in profile.model_dump(mode="json")


def test_schema_is_closed_and_exposes_the_frozen_version() -> None:
    schema = NetworkProfile.model_json_schema()

    assert schema["additionalProperties"] is False
    assert schema["properties"]["schema"]["const"] == "irh.network-profile.v1"
    assert "pattern" in schema["properties"]["endpoint_host"]["anyOf"][0]
    assert len(schema["allOf"]) == 2
    assert len(schema["$defs"]["ProxyAuth"]["allOf"]) == 2


def test_committed_json_schema_rejects_nullable_conditional_shapes() -> None:
    schema_path = Path(__file__).parents[2] / "schemas" / "network-profile.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    validator.check_schema(schema)

    valid = _socks_profile()
    direct_proxy_hostname = {**_direct_profile(), "dns_mode": "proxy_hostname"}
    nullable_endpoint = _socks_profile(endpoint_host=None)
    nullable_auth = _socks_profile(auth=None)
    nullable_keychain_ref = _socks_profile(
        auth={
            "mode": "macos_keychain",
            "provider": "macos_keychain",
            "service": None,
            "account": "proxy-auth",
        }
    )

    assert validator.is_valid(valid)
    assert not validator.is_valid(direct_proxy_hostname)
    assert not validator.is_valid(nullable_endpoint)
    assert not validator.is_valid(nullable_auth)
    assert not validator.is_valid(nullable_keychain_ref)


def test_parser_validation_error_never_echoes_secret_input_or_context() -> None:
    canary = "PX-PLAINTEXT-SECRET-7f2a"
    payload = _socks_profile(
        auth={"mode": "none", "password": canary},
        **{f"unknown-{canary}": canary},
    )

    try:
        parse_network_profile(payload)
    except NetworkProfileParseError as error:
        captured_error = error
        rendered = "\n".join(
            (
                str(error),
                repr(error),
                json.dumps({"error": error}, default=str),
                traceback.format_exc(),
            )
        )
    else:
        pytest.fail("invalid secret-bearing profile unexpectedly parsed")

    assert canary not in rendered
    assert "input_value" not in rendered
    assert captured_error.__cause__ is None
    assert captured_error.__context__ is None
    assert captured_error.__suppress_context__ is False
    assert canary not in repr(captured_error.args)
    assert not any(canary in repr(value) for value in captured_error.__dict__.values())

    needle = canary
    del canary
    del payload
    traceback_frame_locals = []
    traceback_cursor = captured_error.__traceback__
    while traceback_cursor is not None:
        if traceback_cursor.tb_frame.f_code.co_filename != __file__:
            traceback_frame_locals.extend(traceback_cursor.tb_frame.f_locals.values())
        traceback_cursor = traceback_cursor.tb_next
    assert not any(needle in repr(value) for value in traceback_frame_locals)

    # The underlying model also hides input in its ordinary string rendering;
    # callers should still use parse_network_profile as the public boundary.
    direct_payload = _socks_profile(
        auth={"mode": "none", "password": needle},
        unknown_field=needle,
    )
    with pytest.raises(ValidationError) as direct_error:
        NetworkProfile.model_validate(direct_payload)
    assert needle not in str(direct_error.value)


@pytest.mark.parametrize("suffix", (".json", ".toml"))
def test_loader_sanitizes_json_and_toml_validation_errors(tmp_path: Path, suffix: str) -> None:
    canary = "PX-LOADER-SECRET-8e91"
    if suffix == ".json":
        content = json.dumps(_socks_profile(auth={"mode": "none", "password": canary}))
    else:
        content = "\n".join(
            (
                'schema = "irh.network-profile.v1"',
                'profile_id = "loopback-socks-v1"',
                'mode = "socks5"',
                'endpoint_host = "127.0.0.2"',
                "endpoint_port = 1080",
                'dns_mode = "local_pinned"',
                "connect_timeout_seconds = 5.0",
                "[auth]",
                'mode = "none"',
                f'password = "{canary}"',
            )
        )
    profile_path = tmp_path / f"network-profile{suffix}"
    profile_path.write_text(content, encoding="utf-8")

    with pytest.raises(NetworkProfileParseError) as exc_info:
        load_network_profile(profile_path)
    assert canary not in str(exc_info.value)
    assert exc_info.value.__context__ is None


@pytest.mark.parametrize("suffix", (".json", ".toml"))
def test_loader_drops_malformed_document_context(tmp_path: Path, suffix: str) -> None:
    canary = "MALFORMED-JSON-SECRET-abc" if suffix == ".json" else "MALFORMED-TOML-SECRET-def"
    content = f'{{"password": "{canary}' if suffix == ".json" else f'password = "{canary}'
    profile_path = tmp_path / f"malformed{suffix}"
    profile_path.write_text(content, encoding="utf-8")

    with pytest.raises(NetworkProfileParseError) as exc_info:
        load_network_profile(profile_path)

    error = exc_info.value
    rendered = "\n".join(
        (
            str(error),
            repr(error),
            repr(error.args),
            json.dumps({"error": error}, default=str),
            traceback.format_exc(),
        )
    )
    assert canary not in rendered
    assert "input_value" not in rendered
    assert error.__context__ is None
    assert error.__cause__ is None
    needle = canary
    del canary
    del content
    traceback_frame_locals = []
    traceback_cursor = error.__traceback__
    while traceback_cursor is not None:
        if traceback_cursor.tb_frame.f_code.co_filename != __file__:
            traceback_frame_locals.extend(traceback_cursor.tb_frame.f_locals.values())
        traceback_cursor = traceback_cursor.tb_next
    assert not any(needle in repr(value) for value in traceback_frame_locals)


def test_loader_ignores_ambient_proxy_and_credential_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "network-profile.toml"
    config_path.write_text(
        "\n".join(
            [
                'schema = "irh.network-profile.v1"',
                'profile_id = "direct-default-v1"',
                'mode = "direct"',
                'dns_mode = "local_pinned"',
                "connect_timeout_seconds = 5.0",
                "",
            ]
        ),
        encoding="utf-8",
    )

    clean = load_network_profile(config_path)
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "NETRC",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    ):
        monkeypatch.setenv(name, "socks5://user:ambient-secret@203.0.113.10:9999")
    ambient = load_network_profile(config_path)

    assert ambient == clean
    assert ambient.mode.value == "direct"
    assert ambient.auth is None


def test_redactor_removes_secret_values_from_nested_payload_and_url_userinfo() -> None:
    canary = "PXY1-secret-canary-9f4f"
    payload = {
        "profile": _socks_profile(),
        "proxy_url": f"socks5://proxy-user:{canary}@127.0.0.1:1080/path",
        "auth": {"password": canary, "token": canary},
        "message": f"authorization=Bearer {canary}",
        "safe_reference": "irh-w7-loopback",
    }

    redacted = redact_sensitive(payload, secret_values=(canary,))
    encoded = json.dumps(redacted, sort_keys=True)

    assert canary not in encoded
    assert "proxy-user" not in encoded
    assert redacted["safe_reference"] == "irh-w7-loopback"
    assert redacted["auth"] == {"password": "[REDACTED]", "token": "[REDACTED]"}


def test_fixture_keychain_requires_explicit_reference_and_never_repr_leaks_secret() -> None:
    canary = "PXY1-keychain-canary-2c77"
    profile = parse_network_profile(
        _socks_profile(
            auth={
                "mode": "macos_keychain",
                "provider": "macos_keychain",
                "service": "irh-w7-loopback",
                "account": "proxy-auth",
            }
        )
    )
    assert profile.auth is not None
    provider = FixtureKeychainProvider({profile.auth.keychain_reference(): canary})

    secret = provider.resolve(profile.auth.keychain_reference())
    assert secret.reveal() == canary
    assert str(secret) == "[REDACTED]"
    assert repr(secret) == "SecretValue([REDACTED])"
    assert canary not in repr(provider)

    missing = profile.auth.keychain_reference().model_copy(update={"account": "missing"})
    with pytest.raises(LookupError, match="Keychain reference not found") as exc_info:
        provider.resolve(missing)
    assert canary not in str(exc_info.value)
