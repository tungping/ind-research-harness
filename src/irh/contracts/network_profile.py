"""Strict, secret-free network profile contracts for the PXY1 boundary."""

from __future__ import annotations

import ipaddress
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

NETWORK_PROFILE_SCHEMA = "irh.network-profile.v1"
_LOOPBACK_ENDPOINT_PATTERN = (
    r"^(?:127\.(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])\."
    r"(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])\."
    r"(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])|::1)$"
)


class NetworkMode(StrEnum):
    """Explicit routing modes supported by the v1 profile contract."""

    DIRECT = "direct"
    SOCKS5 = "socks5"


class DnsMode(StrEnum):
    """DNS policy for local pinning or trusted SOCKS hostname forwarding."""

    LOCAL_PINNED = "local_pinned"
    PROXY_HOSTNAME = "proxy_hostname"


class ProxyAuthMode(StrEnum):
    """Authentication references supported by the v1 SOCKS profile."""

    NONE = "none"
    MACOS_KEYCHAIN = "macos_keychain"


class NetworkProfileContract(BaseModel):
    """Closed and immutable base for network-bound configuration."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )


class KeychainReference(NetworkProfileContract):
    """Stable macOS Keychain lookup coordinates, never secret material."""

    provider: Literal["macos_keychain"]
    service: str = Field(min_length=1, max_length=255)
    account: str = Field(min_length=1, max_length=255)

    @field_validator("service", "account")
    @classmethod
    def validate_reference_text(cls, value: str) -> str:
        if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
            raise ValueError("Keychain references must not contain control characters")
        return value


class ProxyAuth(NetworkProfileContract):
    """Proxy authentication selection without username/password/token fields."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        json_schema_extra={
            "allOf": [
                {
                    "if": {"properties": {"mode": {"const": "none"}}, "required": ["mode"]},
                    "then": {
                        "not": {
                            "anyOf": [
                                {"required": ["provider"]},
                                {"required": ["service"]},
                                {"required": ["account"]},
                            ]
                        }
                    },
                },
                {
                    "if": {
                        "properties": {"mode": {"const": "macos_keychain"}},
                        "required": ["mode"],
                    },
                    "then": {
                        "properties": {
                            "provider": {"const": "macos_keychain", "type": "string"},
                            "service": {"minLength": 1, "type": "string"},
                            "account": {"minLength": 1, "type": "string"},
                        },
                        "required": ["provider", "service", "account"],
                    },
                },
            ]
        },
    )

    mode: ProxyAuthMode
    provider: Literal["macos_keychain"] | None = None
    service: str | None = Field(default=None, min_length=1, max_length=255)
    account: str | None = Field(default=None, min_length=1, max_length=255)

    @field_validator("service", "account")
    @classmethod
    def validate_reference_text(cls, value: str | None) -> str | None:
        if value is not None and any(
            ord(character) < 0x20 or ord(character) == 0x7F for character in value
        ):
            raise ValueError("Keychain references must not contain control characters")
        return value

    @model_validator(mode="after")
    def validate_auth_shape(self) -> ProxyAuth:
        reference_fields = (self.provider, self.service, self.account)
        if self.mode is ProxyAuthMode.NONE:
            if any(
                value is not None for value in reference_fields
            ) or self.model_fields_set.intersection({"provider", "service", "account"}):
                raise ValueError("auth.mode=none must not contain Keychain reference fields")
            return self

        if self.provider != "macos_keychain" or self.service is None or self.account is None:
            raise ValueError(
                "auth.mode=macos_keychain requires provider, service, and account references"
            )
        return self

    def keychain_reference(self) -> KeychainReference:
        """Return the stable reference; reject accidental use for auth=none."""
        if self.mode is not ProxyAuthMode.MACOS_KEYCHAIN:
            raise ValueError("Keychain reference is unavailable when auth.mode=none")
        assert self.provider is not None
        assert self.service is not None
        assert self.account is not None
        return KeychainReference(
            provider=self.provider,
            service=self.service,
            account=self.account,
        )


class NetworkProfile(NetworkProfileContract):
    """Explicit direct or loopback SOCKS5 routing profile.

    The model validates the proxy endpoint only. It does not open sockets or
    resolve target hosts. ``local_pinned`` is the legacy direct/IP-bound path;
    ``proxy_hostname`` is an explicit SOCKS5-only path where the trusted local
    proxy receives the official hostname for upstream DNS.
    """

    # ``schema`` is the wire name.  Store it under a non-conflicting Python
    # attribute because BaseModel already exposes a legacy ``schema()`` method.
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        json_schema_extra={
            "allOf": [
                {
                    "if": {"properties": {"mode": {"const": "direct"}}, "required": ["mode"]},
                    "then": {
                        "not": {
                            "anyOf": [
                                {"required": ["endpoint_host"]},
                                {"required": ["endpoint_port"]},
                                {"required": ["auth"]},
                            ]
                        },
                        "properties": {
                            "dns_mode": {"const": "local_pinned", "type": "string"}
                        }
                    },
                },
                {
                    "if": {"properties": {"mode": {"const": "socks5"}}, "required": ["mode"]},
                    "then": {
                        "properties": {
                            "endpoint_host": {"type": "string"},
                            "endpoint_port": {"type": "integer"},
                            "auth": {"type": "object"},
                        },
                        "required": ["endpoint_host", "endpoint_port", "auth"],
                    },
                },
            ]
        },
    )

    schema_version: Literal["irh.network-profile.v1"] = Field(alias="schema")
    profile_id: str = Field(
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
    )
    # ``unspecified`` preserves compatibility for older profiles while making
    # the PXY5 real-only entry point require an explicit machine-readable
    # declaration.  Fixture profiles must declare ``fixture``.
    profile_kind: Literal["real", "fixture", "unspecified"] = "unspecified"
    mode: NetworkMode
    endpoint_host: (
        Annotated[
            str,
            StringConstraints(
                min_length=1,
                max_length=45,
                pattern=_LOOPBACK_ENDPOINT_PATTERN,
            ),
        ]
        | None
    ) = None
    endpoint_port: int | None = Field(default=None, ge=1, le=65_535)
    dns_mode: Literal["local_pinned", "proxy_hostname"]
    connect_timeout_seconds: float = Field(gt=0, le=60)
    auth: ProxyAuth | None = None

    @field_validator("endpoint_port", mode="before")
    @classmethod
    def reject_coerced_port(cls, value: object) -> object:
        if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
            raise ValueError("endpoint_port must be an integer")
        return value

    @field_validator("connect_timeout_seconds", mode="before")
    @classmethod
    def reject_coerced_timeout(cls, value: object) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("connect_timeout_seconds must be a number")
        return float(value)

    @field_validator("endpoint_host")
    @classmethod
    def validate_loopback_endpoint(cls, value: str | None) -> str | None:
        if value is None:
            return value
        try:
            address = ipaddress.ip_address(value)
        except ValueError as exc:
            raise ValueError("endpoint_host must be an explicit loopback IP literal") from exc
        if not address.is_loopback:
            raise ValueError("endpoint_host must be an explicit loopback IP literal")
        if address.version == 6 and address != ipaddress.IPv6Address("::1"):
            raise ValueError("IPv6 endpoint_host must be ::1")
        return value

    @model_validator(mode="after")
    def validate_mode_shape(self) -> NetworkProfile:
        endpoint_fields = (self.endpoint_host, self.endpoint_port, self.auth)
        if self.mode is NetworkMode.DIRECT:
            if any(
                value is not None for value in endpoint_fields
            ) or self.model_fields_set.intersection({"endpoint_host", "endpoint_port", "auth"}):
                raise ValueError(
                    "mode=direct must not contain endpoint_host, endpoint_port, or auth"
                )
            if self.dns_mode != DnsMode.LOCAL_PINNED.value:
                raise ValueError("mode=direct requires dns_mode=local_pinned")
            return self

        if self.endpoint_host is None or self.endpoint_port is None or self.auth is None:
            raise ValueError("mode=socks5 requires endpoint_host, endpoint_port, and auth")
        return self
