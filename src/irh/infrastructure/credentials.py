"""Hermetic credential fixtures for offline proxy-boundary tests."""

from __future__ import annotations

from collections.abc import Mapping

from irh.contracts.network_profile import KeychainReference
from irh.ports.keychain import KeychainLookupError, SecretValue


class FixtureKeychainProvider:
    """Resolve only an in-memory reference map; never consult the host Keychain."""

    def __init__(self, secrets: Mapping[KeychainReference, str]) -> None:
        self._secrets = dict(secrets)
        if any(not isinstance(value, str) or not value for value in self._secrets.values()):
            raise ValueError("fixture Keychain values must be non-empty strings")

    def resolve(self, reference: KeychainReference) -> SecretValue:
        """Resolve an exact reference and keep the lookup failure secret-free."""
        try:
            value = self._secrets[reference]
        except KeyError as exc:
            raise KeychainLookupError("Keychain reference not found") from exc
        return SecretValue(value)

    def __repr__(self) -> str:
        return "FixtureKeychainProvider([REDACTED])"
