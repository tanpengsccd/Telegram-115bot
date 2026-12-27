# -*- coding: utf-8 -*-
"""Global pytest safeguards: forbid accidental outbound DNS/TCP/UDP calls in unit/regression tests (P2-01 / R13 P1-09)."""

import os
import socket
import pytest


# R13 P1-09: Strictly allow ONLY true loopback hosts (NEVER forward `testserver` to system DNS!)
_ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "", None})
_NETWORK_VIOLATIONS = []
_ORIG_FUNCS = {}
_GUARD_INSTALLED = False


def _normalize_host(host) -> str:
    if host is None:
        return ""
    if isinstance(host, (bytes, bytearray)):
        return host.decode("ascii", errors="ignore").strip()
    return str(host).strip()


def _extract_socket_target_host(sock, address) -> str:
    family = getattr(sock, "family", None)
    if family not in (socket.AF_INET, socket.AF_INET6):
        return ""
    if isinstance(address, (tuple, list)) and address:
        return _normalize_host(address[0])
    return ""


def _install_network_guard() -> None:
    global _GUARD_INSTALLED
    if _GUARD_INSTALLED or os.environ.get("ALLOW_TEST_NETWORK") == "1":
        return

    _ORIG_FUNCS["getaddrinfo"] = socket.getaddrinfo
    _ORIG_FUNCS["gethostbyname"] = socket.gethostbyname
    _ORIG_FUNCS["gethostbyname_ex"] = socket.gethostbyname_ex
    _ORIG_FUNCS["create_connection"] = socket.create_connection
    _ORIG_FUNCS["socket_connect"] = socket.socket.connect
    _ORIG_FUNCS["socket_connect_ex"] = socket.socket.connect_ex
    _ORIG_FUNCS["socket_sendto"] = socket.socket.sendto
    if hasattr(socket.socket, "sendmsg"):
        _ORIG_FUNCS["socket_sendmsg"] = socket.socket.sendmsg

    def _guarded_getaddrinfo(host, port, *args, **kwargs):
        h = _normalize_host(host)
        if h not in _ALLOWED_LOOPBACK_HOSTS:
            _NETWORK_VIOLATIONS.append(("getaddrinfo", h))
            raise OSError(f"Outbound DNS (getaddrinfo) blocked during pytest: {h!r}")
        return _ORIG_FUNCS["getaddrinfo"](host, port, *args, **kwargs)

    def _guarded_gethostbyname(hostname):
        h = _normalize_host(hostname)
        if h not in _ALLOWED_LOOPBACK_HOSTS:
            _NETWORK_VIOLATIONS.append(("gethostbyname", h))
            raise OSError(f"Outbound DNS (gethostbyname) blocked during pytest: {h!r}")
        return _ORIG_FUNCS["gethostbyname"](hostname)

    def _guarded_gethostbyname_ex(hostname):
        h = _normalize_host(hostname)
        if h not in _ALLOWED_LOOPBACK_HOSTS:
            _NETWORK_VIOLATIONS.append(("gethostbyname_ex", h))
            raise OSError(f"Outbound DNS (gethostbyname_ex) blocked during pytest: {h!r}")
        return _ORIG_FUNCS["gethostbyname_ex"](hostname)

    def _guarded_create_connection(address, *args, **kwargs):
        host = address[0] if isinstance(address, (tuple, list)) and address else ""
        h = _normalize_host(host)
        if h not in _ALLOWED_LOOPBACK_HOSTS:
            _NETWORK_VIOLATIONS.append(("create_connection", h))
            raise OSError(f"Outbound TCP connection blocked during pytest: {h!r}")
        return _ORIG_FUNCS["create_connection"](address, *args, **kwargs)

    def _guarded_socket_connect(self, address):
        h = _extract_socket_target_host(self, address)
        if h and h not in _ALLOWED_LOOPBACK_HOSTS:
            _NETWORK_VIOLATIONS.append(("socket.connect", h))
            raise OSError(f"Outbound socket.connect blocked during pytest: {h!r}")
        return _ORIG_FUNCS["socket_connect"](self, address)

    def _guarded_socket_connect_ex(self, address):
        h = _extract_socket_target_host(self, address)
        if h and h not in _ALLOWED_LOOPBACK_HOSTS:
            _NETWORK_VIOLATIONS.append(("socket.connect_ex", h))
            raise OSError(f"Outbound socket.connect_ex blocked during pytest: {h!r}")
        return _ORIG_FUNCS["socket_connect_ex"](self, address)

    def _guarded_socket_sendto(self, data, *args):
        # sendto(data, address) or sendto(data, flags, address)
        address = args[-1] if args else None
        h = _extract_socket_target_host(self, address)
        if h and h not in _ALLOWED_LOOPBACK_HOSTS:
            _NETWORK_VIOLATIONS.append(("socket.sendto", h))
            raise OSError(f"Outbound UDP socket.sendto blocked during pytest: {h!r}")
        return _ORIG_FUNCS["socket_sendto"](self, data, *args)

    def _guarded_socket_sendmsg(self, buffers, ancdata=(), flags=0, address=None):
        h = _extract_socket_target_host(self, address)
        if h and h not in _ALLOWED_LOOPBACK_HOSTS:
            _NETWORK_VIOLATIONS.append(("socket.sendmsg", h))
            raise OSError(f"Outbound socket.sendmsg blocked during pytest: {h!r}")
        return _ORIG_FUNCS["socket_sendmsg"](self, buffers, ancdata, flags, address)

    socket.getaddrinfo = _guarded_getaddrinfo
    socket.gethostbyname = _guarded_gethostbyname
    socket.gethostbyname_ex = _guarded_gethostbyname_ex
    socket.create_connection = _guarded_create_connection
    socket.socket.connect = _guarded_socket_connect
    socket.socket.connect_ex = _guarded_socket_connect_ex
    socket.socket.sendto = _guarded_socket_sendto
    if "socket_sendmsg" in _ORIG_FUNCS:
        socket.socket.sendmsg = _guarded_socket_sendmsg
    _GUARD_INSTALLED = True


# Install immediately at import time (BEFORE pytest test collection!)
_install_network_guard()


def pytest_configure(config):
    _install_network_guard()


@pytest.fixture(autouse=True, scope="session")
def _assert_zero_outbound_network_violations():
    _install_network_guard()
    # R12 P2-01: NEVER clear _NETWORK_VIOLATIONS here — preserve any collection-time violations!
    yield
    assert _NETWORK_VIOLATIONS == [], f"Unexpected outbound network/DNS attempts during pytest: {_NETWORK_VIOLATIONS}"
