"""對外連線防護（SSRF）：擋下私有網段、迴路位址、雲端中繼資料位址。

- web_fetch / http_request：兩種模式一律檢查（含每一次重新導向）。
- LLM 供應商 / MCP 伺服器網址：一律擋雲端中繼資料位址；
  「瀏覽器模式且未設 KITE_PASSWORD」時另外擋私有與迴路網段，
  可用 KITE_ALLOW_PRIVATE_URLS=1 放行（例如本機 Ollama）。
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
            str(ip) in ("100.100.100.200",)  # 阿里雲中繼資料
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
        raise BlockedURL(f"無法解析主機：{host}（{exc}）") from exc
    out = []
    for info in infos:
        addr = info[4][0].split("%")[0]
        try:
            out.append(ipaddress.ip_address(addr))
        except ValueError:
            continue
    if not out:
        raise BlockedURL(f"無法解析主機：{host}")
    return out


def check_url(url: str, allow_private: bool = False) -> str:
    """檢查網址；不合格就 raise BlockedURL。回傳原網址。"""
    p = urlparse(url)
    if p.scheme not in ("http", "https"):
        raise BlockedURL(f"只允許 http / https 網址：{url[:100]}")
    host = (p.hostname or "").lower()
    if not host:
        raise BlockedURL("網址缺少主機名稱")
    if host in _METADATA_HOSTS:
        raise BlockedURL("禁止連線到雲端中繼資料位址")
    for ip in resolve_ips(host):
        if _is_metadata(ip.ipv4_mapped if ip.version == 6 and ip.ipv4_mapped else ip):
            raise BlockedURL("禁止連線到雲端中繼資料 / link-local 位址")
        if not allow_private and _is_private(ip):
            raise BlockedURL(f"禁止連線到私有 / 迴路網段（{ip}）")
    return url


def env_allow_private() -> bool:
    return os.environ.get("KITE_ALLOW_PRIVATE_URLS", "").strip().lower() in (
        "1", "true", "yes", "on")
