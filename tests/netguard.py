"""Network guard: block every non-loopback socket connect and every non-loopback DNS lookup.

Installed for the whole test suite by ``tests/conftest.py`` (a run with a blocked attempt
fails), and inside any separately started end-to-end process that installs it. Blocked attempts are
recorded in :data:`ATTEMPTS` (host and port only, never payloads) and raise ``OSError`` in
the caller, like an unreachable network would.
"""

from __future__ import annotations

import socket

LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost", "0.0.0.0", "", b"127.0.0.1",
                      b"localhost", b"::1"})
ATTEMPTS: list[str] = []
CURRENT: dict[str, str | None] = {"id": None}

_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex
_real_getaddrinfo = socket.getaddrinfo
_real_create_connection = socket.create_connection
_installed = False


def _host(address):
    if isinstance(address, tuple) and address:
        return address[0]
    return None  # AF_UNIX path etc.


def _check(address, what: str) -> None:
    host = _host(address)
    if host is not None and host not in LOOPBACK:
        ATTEMPTS.append(f"{what} {address!r} in {CURRENT['id']}")
        raise OSError(f"netguard: blocked {what} to {address!r}")


def _connect(self, address):
    _check(address, "connect")
    return _real_connect(self, address)


def _connect_ex(self, address):
    _check(address, "connect_ex")
    return _real_connect_ex(self, address)


def _getaddrinfo(host, *args, **kwargs):
    if host is not None and host not in LOOPBACK:
        ATTEMPTS.append(f"getaddrinfo {host!r} in {CURRENT['id']}")
        raise OSError(f"netguard: blocked DNS lookup of {host!r}")
    return _real_getaddrinfo(host, *args, **kwargs)


def _create_connection(address, *args, **kwargs):
    _check(address, "create_connection")
    return _real_create_connection(address, *args, **kwargs)


def install() -> None:
    global _installed
    if _installed:
        return
    socket.socket.connect = _connect  # type: ignore[method-assign]
    socket.socket.connect_ex = _connect_ex  # type: ignore[method-assign]
    socket.getaddrinfo = _getaddrinfo  # type: ignore[assignment]
    socket.create_connection = _create_connection  # type: ignore[assignment]
    _installed = True


__all__ = ["ATTEMPTS", "CURRENT", "install"]
