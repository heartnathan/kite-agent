"""Outbound connection guard (SSRF): blocks private ranges, loopback and cloud metadata addresses; MCP also uses PinnedBackend to pin the connection IP (against DNS rebinding).

- web_fetch / http_request: always checked in both modes (including every redirect).
- LLM provider / MCP server URLs: cloud metadata addresses are always blocked;
  in browser mode without KITE_PASSWORD, private and loopback ranges are blocked too,
  which KITE_ALLOW_PRIVATE_URLS=1 allows (e.g. a local Ollama).
"""
from __future__ import annotations

import ipaddress
import os
import socket
from urllib.parse import urlparse


class BlockedURL(ValueError):
    pass


_METADATA_HOSTS = {"metadata.google.internal", "metadata", "metadata.azure.com"}


def _is_metadata(ip: ipaddress._BaseAddress) -> bool:
    if ip.version == 4:
        return ip in ipaddress.ip_network("169.254.0.0/16") or \
            str(ip) in ("100.100.100.200",)  # Alibaba Cloud metadata
    return ip in ipaddress.ip_network("fe80::/10") or str(ip) == "fd00:ec2::254"


def _is_private(ip: ipaddress._BaseAddress) -> bool:
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return (ip.is_private or ip.is_loopback or ip.is_link_local
            or ip.is_multicast or ip.is_reserved or ip.is_unspecified
            or (ip.version == 4 and ip in ipaddress.ip_network("100.64.0.0/10")))


def resolve_ips(host: str) -> list[ipaddress._BaseAddress]:
    try:
        return [ipaddress.ip_address(host.strip("[]"))]
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise BlockedURL(f"Cannot resolve host: {host} ({exc})") from exc
    out = []
    for info in infos:
        addr = info[4][0].split("%")[0]
        try:
            out.append(ipaddress.ip_address(addr))
        except ValueError:
            continue
    if not out:
        raise BlockedURL(f"Cannot resolve host: {host}")
    return out


def check_url(url: str, allow_private: bool = False) -> str:
    """Check a URL; raises BlockedURL when it is not allowed. Returns the original URL."""
    p = urlparse(url)
    if p.scheme not in ("http", "https"):
        raise BlockedURL(f"Only http / https URLs are allowed: {url[:100]}")
    host = (p.hostname or "").lower()
    if not host:
        raise BlockedURL("The URL has no host name")
    if host in _METADATA_HOSTS:
        raise BlockedURL("Connections to the cloud metadata address are not allowed")
    for ip in resolve_ips(host):
        if _is_metadata(ip.ipv4_mapped if ip.version == 6 and ip.ipv4_mapped else ip):
            raise BlockedURL("Connections to cloud metadata / link-local addresses are not allowed")
        if not allow_private and _is_private(ip):
            raise BlockedURL(f"Connections to private / loopback addresses are not allowed ({ip})")
    return url


def env_allow_private() -> bool:
    return os.environ.get("KITE_ALLOW_PRIVATE_URLS", "").strip().lower() in (
        "1", "true", "yes", "on")


def check_ip(ip, allow_private: bool = False):
    """Check a single IP; raises BlockedURL when it is not allowed."""
    if isinstance(ip, str):
        ip = ipaddress.ip_address(ip.split("%")[0])
    plain = ip.ipv4_mapped if ip.version == 6 and ip.ipv4_mapped else ip
    if _is_metadata(plain):
        raise BlockedURL("Connections to cloud metadata / link-local addresses are not allowed")
    if not allow_private and _is_private(ip):
        raise BlockedURL(f"Connections to private / loopback addresses are not allowed ({ip})")


# ---------------------------------------------------------------- pinned-IP connections (against DNS rebinding)

import httpcore  # noqa: E402


class PinnedBackend(httpcore.SyncBackend):
    """httpcore network backend: resolves the host name once, checks the IP from that resolution, then connects to that exact IP.

    The TLS SNI and HTTP Host header still use the original host name (httpcore derives them from the URL; only the TCP target changes here),
    so certificate verification and virtual-host routing at Google front ends / CDNs are unaffected.
    The check and the connection use the same DNS answer, so DNS rebinding (public IP at check time, private IP at connect time) cannot get through.
    Every new connection (including each redirect to a new host) goes through here."""

    def __init__(self, ip_check=None, resolver=None, on_connect=None):
        super().__init__()
        self.ip_check = ip_check          # callable(ip) -> None / raise BlockedURL
        self.resolver = resolver or resolve_ips
        self.on_connect = on_connect      # callable(host, ip) — for diagnostics

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        try:
            ips = self.resolver(host)
        except BlockedURL as exc:          # DNS failure → treat as a connection error
            raise httpcore.ConnectError(str(exc)) from None
        if self.ip_check:
            for ip in ips:
                self.ip_check(ip)
        last = None
        for ip in ips:
            try:
                stream = super().connect_tcp(str(ip), port, timeout=timeout,
                                             local_address=local_address,
                                             socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last = exc
                continue
            if self.on_connect:
                try:
                    self.on_connect(host, str(ip))
                except Exception:  # noqa: BLE001
                    pass
            return stream
        raise last or httpcore.ConnectError(f"Cannot connect: {host}")


def pinned_transport(ip_check=None, resolver=None, on_connect=None, **kwargs):
    """Return an httpx.HTTPTransport using PinnedBackend (SSL certificate settings still read SSL_CERT_FILE and similar env vars)."""
    import httpx
    t = httpx.HTTPTransport(**kwargs)
    t._pool._network_backend = PinnedBackend(ip_check, resolver, on_connect)
    return t
