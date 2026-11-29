"""Narrow SOCKS5 transport for local-pinned and proxy-hostname routes.

This module deliberately stops at a tunneled TLS socket.  It does not select
DNS answers for the proxy-hostname route, follow redirects, inherit proxy
environment variables, or fall back to direct HTTP. Those decisions remain
owned by the retrieval and runner layers.
"""

from __future__ import annotations

import ipaddress
import socket
import ssl
import struct
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal

from irh.contracts.network_profile import NetworkMode, NetworkProfile, ProxyAuthMode
from irh.ports.keychain import KeychainLookupError, KeychainPort, SecretValue
from irh.ports.proxy import ProxyErrorCode, ProxyTransportError, Socks5Handshake, TlsBinding
from irh.ports.retrieval import ValidatedHttpTarget

_SOCKS_VERSION = 5
_NO_AUTH = 0x00
_USERNAME_PASSWORD = 0x02
_NO_ACCEPTABLE_METHODS = 0xFF
_CONNECT = 0x01
_ATYP_IPV4: Literal[1] = 0x01
_ATYP_DOMAIN: Literal[3] = 0x03
_ATYP_IPV6: Literal[4] = 0x04


SocketFactory = Callable[[int, socket.SocketKind, int], socket.socket]


@dataclass
class Socks5Tunnel:
    """A connected SOCKS5 tunnel and its auditable client-side handshake."""

    socket: socket.socket
    handshake: Socks5Handshake
    _closed: bool = False

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            _close_socket(self.socket)


@dataclass
class Socks5TlsSession:
    """A TLS-wrapped SOCKS5 tunnel with explicit target identity metadata."""

    socket: ssl.SSLSocket
    handshake: Socks5Handshake
    tls_binding: TlsBinding
    _closed: bool = False

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            _close_socket(self.socket)


class Socks5Transport:
    """Connect to one configured loopback SOCKS5 endpoint without fallback."""

    def __init__(
        self,
        profile: NetworkProfile,
        *,
        tls_context: ssl.SSLContext | None = None,
        keychain: KeychainPort | None = None,
        socket_factory: SocketFactory = socket.socket,
    ) -> None:
        if profile.mode is not NetworkMode.SOCKS5:
            raise ProxyTransportError(
                "proxy_config_invalid", "SOCKS5 transport requires mode=socks5"
            )
        if profile.endpoint_host is None or profile.endpoint_port is None or profile.auth is None:
            raise ProxyTransportError(
                "proxy_config_invalid", "SOCKS5 profile is missing its endpoint or auth"
            )
        if tls_context is not None and not isinstance(tls_context, ssl.SSLContext):
            raise ProxyTransportError(
                "proxy_config_invalid", "TLS context must be an ssl.SSLContext"
            )
        if profile.auth.mode is ProxyAuthMode.MACOS_KEYCHAIN and keychain is None:
            raise ProxyTransportError(
                "proxy_auth_unavailable",
                "Keychain auth requires an explicit secret provider",
            )
        if profile.auth.mode not in {ProxyAuthMode.NONE, ProxyAuthMode.MACOS_KEYCHAIN}:
            raise ProxyTransportError("proxy_config_invalid", "unsupported SOCKS5 auth mode")
        endpoint: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
        endpoint_invalid = False
        try:
            endpoint = ipaddress.ip_address(profile.endpoint_host)
        except ValueError:
            endpoint_invalid = True
        if endpoint_invalid:
            raise ProxyTransportError(
                "proxy_config_invalid", "SOCKS5 endpoint must be an IP literal"
            )
        assert endpoint is not None
        if not endpoint.is_loopback:
            raise ProxyTransportError("proxy_config_invalid", "SOCKS5 endpoint must be loopback")
        self._profile = profile
        self._endpoint = endpoint
        self._tls_context = tls_context
        self._keychain = keychain
        self._socket_factory = socket_factory

    @contextmanager
    def open_tunnel(self, target: ValidatedHttpTarget) -> Iterator[Socks5Tunnel]:
        """Open one explicitly bound tunnel; all failures close the socket."""
        (
            destination_ip,
            destination_host,
            destination_port,
            atyp,
            addresses,
        ) = _validated_destination(target, expected_dns_mode=self._profile.dns_mode)
        sock = self._connect_proxy()
        failure: ProxyTransportError | None = None
        handshake: Socks5Handshake | None = None
        try:
            handshake = self._negotiate(
                sock,
                destination_ip=destination_ip,
                destination_host=destination_host,
                destination_port=destination_port,
                atyp=atyp,
                validated_addresses=addresses,
                allow_domain_bound=target.resolution_mode == "proxy_hostname",
            )
        except ProxyTransportError as error:
            failure = error
        except TimeoutError:
            failure = ProxyTransportError("proxy_connect_timeout", "SOCKS5 exchange timed out")
        except OSError:
            failure = ProxyTransportError("proxy_protocol_error", "SOCKS5 exchange failed")
        except Exception:
            failure = ProxyTransportError("proxy_protocol_error", "SOCKS5 exchange failed")

        if failure is not None:
            _close_socket(sock)
            raise failure
        assert handshake is not None

        tunnel = Socks5Tunnel(sock, handshake)
        try:
            yield tunnel
        finally:
            tunnel.close()

    @contextmanager
    def open_tls(self, target: ValidatedHttpTarget) -> Iterator[Socks5TlsSession]:
        """Open a tunnel and perform verified TLS with the original hostname."""
        with self.open_tunnel(target) as tunnel:
            context = self._tls_context or ssl.create_default_context()
            if context.check_hostname is not True or context.verify_mode != ssl.CERT_REQUIRED:
                raise ProxyTransportError(
                    "proxy_tls_failed",
                    "TLS context must require certificate verification and hostname checks",
                )
            tls_socket: ssl.SSLSocket | None = None
            failure: ProxyTransportError | None = None
            try:
                tls_socket = context.wrap_socket(
                    tunnel.socket,
                    server_hostname=target.hostname,
                )
                certificate = tls_socket.getpeercert()
                if not isinstance(certificate, Mapping) or not _certificate_matches_hostname(
                    certificate, target.hostname
                ):
                    raise ProxyTransportError(
                        "proxy_tls_failed", "peer certificate does not match target hostname"
                    )
            except ProxyTransportError as error:
                failure = error
            except (ssl.SSLError, OSError, ValueError, TypeError, AttributeError):
                failure = ProxyTransportError(
                    "proxy_tls_failed", "TLS handshake or certificate verification failed"
                )

            if failure is not None:
                if tls_socket is not None:
                    _close_socket(tls_socket)
                raise failure

            assert tls_socket is not None
            session = Socks5TlsSession(
                socket=tls_socket,
                handshake=tunnel.handshake,
                tls_binding=TlsBinding(
                    sni=target.hostname,
                    http_host=target.host_header,
                    certificate_hostname=target.hostname,
                ),
            )
            try:
                yield session
            finally:
                session.close()

    def _connect_proxy(self) -> socket.socket:
        family = socket.AF_INET if self._endpoint.version == 4 else socket.AF_INET6
        sock: socket.socket | None = None
        failure_code: ProxyErrorCode | None = None
        failure_message: str | None = None
        try:
            sock = self._socket_factory(family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
            sock.settimeout(self._profile.connect_timeout_seconds)
            address: tuple[str, int] | tuple[str, int, int, int]
            if self._endpoint.version == 4:
                address = (str(self._endpoint), self._profile.endpoint_port or 0)
            else:
                address = (str(self._endpoint), self._profile.endpoint_port or 0, 0, 0)
            sock.connect(address)
        except TimeoutError:
            failure_code = "proxy_connect_timeout"
            failure_message = "SOCKS5 endpoint connection timed out"
        except ConnectionRefusedError:
            failure_code = "proxy_connect_refused"
            failure_message = "SOCKS5 endpoint refused the connection"
        except OSError:
            failure_code = "proxy_connect_refused"
            failure_message = "SOCKS5 endpoint connection failed"
        except Exception:
            failure_code = "proxy_connect_refused"
            failure_message = "SOCKS5 endpoint connection failed"

        if failure_code is not None:
            if sock is not None:
                _close_socket(sock)
            assert failure_message is not None
            raise ProxyTransportError(failure_code, failure_message)

        assert sock is not None
        peer_failure = False
        try:
            peer = sock.getpeername()
            peer_ip = ipaddress.ip_address(str(peer[0]))
            peer_port = int(peer[1])
        except (OSError, ValueError, IndexError, TypeError):
            peer_failure = True
        except Exception:
            peer_failure = True
        if peer_failure:
            _close_socket(sock)
            raise ProxyTransportError(
                "proxy_target_binding_unverified", "SOCKS5 proxy peer could not be verified"
            )
        if peer_ip != self._endpoint or peer_port != self._profile.endpoint_port:
            _close_socket(sock)
            raise ProxyTransportError(
                "proxy_target_binding_unverified", "connected peer is not the configured proxy"
            )
        return sock

    def _negotiate(
        self,
        sock: socket.socket,
        *,
        destination_ip: str | None,
        destination_host: str | None,
        destination_port: int,
        atyp: Literal[1, 3, 4],
        validated_addresses: tuple[str, ...],
        allow_domain_bound: bool,
    ) -> Socks5Handshake:
        methods = [_NO_AUTH]
        if (
            self._profile.auth is not None
            and self._profile.auth.mode is ProxyAuthMode.MACOS_KEYCHAIN
        ):
            methods = [_USERNAME_PASSWORD]
        _send_frame(sock, bytes((_SOCKS_VERSION, len(methods), *methods)))
        version, method = _read_exact(sock, 2)
        if version != _SOCKS_VERSION:
            raise ProxyTransportError("proxy_protocol_error", "SOCKS5 greeting version mismatch")
        if method == _NO_ACCEPTABLE_METHODS:
            raise ProxyTransportError(
                "proxy_auth_required", "SOCKS5 endpoint requires an unsupported auth method"
            )
        if (
            self._profile.auth is not None
            and self._profile.auth.mode is ProxyAuthMode.MACOS_KEYCHAIN
            and method != _USERNAME_PASSWORD
        ):
            raise ProxyTransportError(
                "proxy_auth_required", "SOCKS5 endpoint did not select configured auth"
            )
        if method == _USERNAME_PASSWORD:
            if (
                self._profile.auth is None
                or self._profile.auth.mode is not ProxyAuthMode.MACOS_KEYCHAIN
            ):
                raise ProxyTransportError(
                    "proxy_auth_required", "SOCKS5 endpoint selected unsupported auth"
                )
            self._authenticate(sock)
        elif method != _NO_AUTH:
            raise ProxyTransportError("proxy_protocol_error", "SOCKS5 selected an unknown method")

        if atyp == _ATYP_DOMAIN:
            if destination_host is None:
                raise ProxyTransportError(
                    "proxy_target_binding_unverified", "SOCKS5 hostname target is missing"
                )
            try:
                encoded_host = destination_host.encode("idna")
            except UnicodeError as exc:
                raise ProxyTransportError(
                    "proxy_target_binding_unverified", "SOCKS5 hostname target is invalid"
                ) from exc
            if not 1 <= len(encoded_host) <= 255 or b"\x00" in encoded_host:
                raise ProxyTransportError(
                    "proxy_target_binding_unverified", "SOCKS5 hostname target is invalid"
                )
            packed = bytes((len(encoded_host),)) + encoded_host
        else:
            if destination_ip is None:
                raise ProxyTransportError(
                    "proxy_target_binding_unverified", "SOCKS5 IP target is missing"
                )
            packed = ipaddress.ip_address(destination_ip).packed
        request = (
            bytes((_SOCKS_VERSION, _CONNECT, 0, atyp))
            + packed
            + struct.pack("!H", destination_port)
        )
        _send_frame(sock, request)
        response_version, reply, reserved, response_atyp = _read_exact(sock, 4)
        if response_version != _SOCKS_VERSION or reserved != 0:
            raise ProxyTransportError(
                "proxy_protocol_error", "SOCKS5 connect response header is invalid"
            )
        if reply != 0:
            raise ProxyTransportError(
                "proxy_tunnel_target_rejected", "SOCKS5 endpoint rejected the target"
            )
        _consume_bound_address(sock, response_atyp, allow_domain=allow_domain_bound)
        peer_failure = False
        try:
            peer = sock.getpeername()
            proxy_peer = (str(ipaddress.ip_address(str(peer[0]))), int(peer[1]))
        except (OSError, ValueError, IndexError, TypeError):
            peer_failure = True
        except Exception:
            peer_failure = True
        if peer_failure:
            raise ProxyTransportError(
                "proxy_target_binding_unverified", "SOCKS5 proxy peer disappeared"
            )
        return Socks5Handshake(
            proxy_peer=proxy_peer,
            socks_atyp=atyp,
            destination_ip=destination_ip,
            destination_port=destination_port,
            validated_addresses=validated_addresses,
            destination_host=destination_host,
        )

    def _authenticate(self, sock: socket.socket) -> None:
        if (
            self._profile.auth is None
            or self._profile.auth.mode is not ProxyAuthMode.MACOS_KEYCHAIN
        ):
            raise ProxyTransportError("proxy_auth_unavailable", "SOCKS5 auth is not configured")
        assert self._keychain is not None
        reference = self._profile.auth.keychain_reference()
        secret: SecretValue | None = None
        failure: ProxyTransportError | None = None
        try:
            secret = self._keychain.resolve(reference)
        except KeychainLookupError:
            failure = ProxyTransportError(
                "proxy_auth_unavailable", "proxy credential is unavailable"
            )
        except Exception:
            failure = ProxyTransportError(
                "proxy_auth_unavailable", "proxy credential lookup failed"
            )
        if failure is not None:
            raise failure
        assert secret is not None
        credential: str | None = None
        username: str | None = None
        password: str | None = None
        username_bytes: bytes | None = None
        password_bytes: bytes | None = None
        payload: bytes | None = None
        failure = None
        credential = secret.reveal()
        if ":" not in credential:
            failure = ProxyTransportError(
                "proxy_auth_unavailable", "proxy credential format is invalid"
            )
        else:
            username, password = credential.split(":", 1)
            try:
                username_bytes = username.encode("utf-8")
                password_bytes = password.encode("utf-8")
            except UnicodeEncodeError:
                failure = ProxyTransportError(
                    "proxy_auth_unavailable", "proxy credential format is invalid"
                )
            if failure is None:
                assert username_bytes is not None and password_bytes is not None
                if (
                    not username_bytes
                    or not password_bytes
                    or len(username_bytes) > 255
                    or len(password_bytes) > 255
                ):
                    failure = ProxyTransportError(
                        "proxy_auth_unavailable", "proxy credential format is invalid"
                    )
                else:
                    payload = (
                        bytes((1, len(username_bytes)))
                        + username_bytes
                        + bytes((len(password_bytes),))
                        + password_bytes
                    )
        if failure is not None:
            del credential, password, password_bytes, secret, username, username_bytes, payload
            raise failure
        assert payload is not None
        del credential, password, password_bytes, secret, username, username_bytes
        try:
            _send_frame(sock, payload)
        finally:
            del payload
        version, status = _read_exact(sock, 2)
        if version != 1:
            raise ProxyTransportError("proxy_protocol_error", "SOCKS5 auth response is invalid")
        if status != 0:
            raise ProxyTransportError("proxy_auth_failed", "SOCKS5 credentials were rejected")


def _validated_destination(
    target: ValidatedHttpTarget,
    *,
    expected_dns_mode: str,
) -> tuple[str | None, str | None, int, Literal[1, 3, 4], tuple[str, ...]]:
    """Bind either a validated IP or an explicit hostname SOCKS request."""
    if target.scheme != "https":
        raise ProxyTransportError(
            "proxy_tunnel_target_rejected", "SOCKS5 transport requires an HTTPS target"
        )
    if (
        not target.hostname
        or any(character.isspace() or ord(character) < 32 for character in target.hostname)
        or not 1 <= target.port <= 65_535
    ):
        raise ProxyTransportError(
            "proxy_target_binding_unverified", "target identity or port is invalid"
        )
    if target.resolution_mode != expected_dns_mode:
        raise ProxyTransportError(
            "proxy_config_invalid", "target resolution mode does not match network profile"
        )
    if target.resolution_mode == "proxy_hostname":
        if target.addresses:
            raise ProxyTransportError(
                "proxy_target_binding_unverified",
                "proxy-hostname target must not carry local DNS answers",
            )
        try:
            encoded_host = target.hostname.encode("idna")
        except UnicodeError as exc:
            raise ProxyTransportError(
                "proxy_target_binding_unverified", "SOCKS5 hostname target is invalid"
            ) from exc
        if not 1 <= len(encoded_host) <= 255 or b"\x00" in encoded_host:
            raise ProxyTransportError(
                "proxy_target_binding_unverified", "SOCKS5 hostname target is invalid"
            )
        return None, target.hostname, target.port, _ATYP_DOMAIN, ()
    normalized: list[str] = []
    for raw_address in target.addresses:
        address: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
        address_invalid = False
        try:
            address = ipaddress.ip_address(raw_address)
        except ValueError:
            address_invalid = True
        if address_invalid:
            raise ProxyTransportError(
                "proxy_target_binding_unverified", "validated target set contains a non-IP"
            )
        assert address is not None
        if not address.is_global:
            raise ProxyTransportError(
                "proxy_target_binding_unverified",
                "validated target set contains a non-public address",
            )
        normalized.append(str(address))
    if not normalized:
        raise ProxyTransportError(
            "proxy_target_binding_unverified", "validated target set is empty"
        )
    destination_ip = normalized[0]
    atyp: Literal[1, 4] = 1 if ipaddress.ip_address(destination_ip).version == 4 else 4
    return destination_ip, None, target.port, atyp, tuple(dict.fromkeys(normalized))


def _read_exact(sock: socket.socket, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    failure: ProxyTransportError | None = None
    while remaining:
        try:
            chunk = sock.recv(remaining)
        except TimeoutError:
            failure = ProxyTransportError("proxy_connect_timeout", "SOCKS5 frame read timed out")
            break
        except OSError:
            failure = ProxyTransportError("proxy_protocol_error", "SOCKS5 frame read failed")
            break
        except Exception:
            failure = ProxyTransportError("proxy_protocol_error", "SOCKS5 frame read failed")
            break
        if not chunk:
            failure = ProxyTransportError(
                "proxy_protocol_error", "SOCKS5 endpoint closed mid-frame"
            )
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    if failure is not None:
        raise failure
    return b"".join(chunks)


def _send_frame(sock: socket.socket, payload: bytes) -> None:
    failure: ProxyTransportError | None = None
    try:
        sock.sendall(payload)
    except TimeoutError:
        failure = ProxyTransportError("proxy_connect_timeout", "SOCKS5 frame write timed out")
    except OSError:
        failure = ProxyTransportError("proxy_protocol_error", "SOCKS5 frame write failed")
    except Exception:
        failure = ProxyTransportError("proxy_protocol_error", "SOCKS5 frame write failed")
    if failure is not None:
        del payload
        raise failure


def _consume_bound_address(sock: socket.socket, atyp: int, *, allow_domain: bool = False) -> None:
    if atyp == _ATYP_IPV4:
        _read_exact(sock, 4)
    elif atyp == _ATYP_IPV6:
        _read_exact(sock, 16)
    elif atyp == _ATYP_DOMAIN:
        if not allow_domain:
            raise ProxyTransportError(
                "proxy_remote_dns_forbidden",
                "SOCKS5 endpoint returned a domain bound address",
            )
        length = _read_exact(sock, 1)[0]
        _read_exact(sock, length)
    else:
        raise ProxyTransportError("proxy_protocol_error", "SOCKS5 response ATYP is invalid")
    _read_exact(sock, 2)


def _certificate_matches_hostname(certificate: Mapping[str, object], hostname: str) -> bool:
    """Check the verified peer's DNS names without depending on removed ssl APIs."""
    names: list[str] = []
    subject_alt_name = certificate.get("subjectAltName", ())
    if isinstance(subject_alt_name, tuple):
        names.extend(
            value for kind, value in subject_alt_name if kind == "DNS" and isinstance(value, str)
        )
    if not names:
        subject = certificate.get("subject", ())
        if isinstance(subject, tuple):
            for attribute_group in subject:
                if not isinstance(attribute_group, tuple):
                    continue
                for kind, value in attribute_group:
                    if kind == "commonName" and isinstance(value, str):
                        names.append(value)
    normalized_hostname = hostname.rstrip(".").casefold()
    for raw_name in names:
        name = raw_name.rstrip(".").casefold()
        if name == normalized_hostname:
            return True
        if name.startswith("*.") and normalized_hostname.count(".") == name.count("."):
            if normalized_hostname.endswith(name[1:]):
                return True
    return False


def _close_socket(value: object) -> None:
    close = getattr(value, "close", None)
    if not callable(close):
        return
    try:
        close()
    except Exception:
        return
