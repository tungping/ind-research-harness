"""Narrow secret-provider port used by explicit proxy authentication."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from irh.contracts.network_profile import KeychainReference


class KeychainLookupError(LookupError):
    """A requested credential reference is unavailable."""


class SecretValue:
    """Runtime-only secret wrapper whose normal string representations redact."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not isinstance(value, str) or not value:
            raise ValueError("secret value must be a non-empty string")
        self._value = value

    def reveal(self) -> str:
        """Explicitly access the secret at the transport boundary."""
        return self._value

    def __str__(self) -> str:
        return "[REDACTED]"

    def __repr__(self) -> str:
        return "SecretValue([REDACTED])"


@runtime_checkable
class KeychainPort(Protocol):
    """Resolve one explicit stable reference without ambient lookup."""

    def resolve(self, reference: KeychainReference) -> SecretValue:
        """Return runtime-only secret material for the exact reference."""
