"""對外連線防護（SSRF）：擋下私有網段、迴路位址、雲端中繼資料位址；MCP 另用 PinnedBackend 固定連線 IP（防 DNS rebinding）。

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
    """檢查網址；不合格就 raise BlockedURL。回傳原網址。"""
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
    """檢查單一 IP；不合格就 raise BlockedURL。"""
    if isinstance(ip, str):
        ip = ipaddress.ip_address(ip.split("%")[0])
    plain = ip.ipv4_mapped if ip.version == 6 and ip.ipv4_mapped else ip
    if _is_metadata(plain):
        raise BlockedURL("Connections to cloud metadata / link-local addresses are not allowed")
    if not allow_private and _is_private(ip):
        raise BlockedURL(f"Connections to private / loopback addresses are not allowed ({ip})")


# ---------------------------------------------------------------- 固定 IP 連線（防 DNS rebinding）

import httpcore  # noqa: E402


class PinnedBackend(httpcore.SyncBackend):
    """httpcore 網路層：主機名稱只解析一次，檢查「這次解析到的 IP」後直接連那個 IP。

    TLS 的 SNI 與 HTTP 的 Host 標頭仍是原本的主機名稱（由 httpcore 依網址決定，這裡只換掉 TCP 連線的目標），
    所以憑證驗證、Google 前端 / CDN 的虛擬主機判斷都不受影響。
    檢查與連線用同一次 DNS 結果，DNS rebinding（檢查時是公網 IP、連線時變私有 IP）無法繞過。
    每個新連線（包含每次轉址到新主機）都會經過這裡。"""

    def __init__(self, ip_check=None, resolver=None, on_connect=None):
        super().__init__()
        self.ip_check = ip_check          # callable(ip) -> None / raise BlockedURL
        self.resolver = resolver or resolve_ips
        self.on_connect = on_connect      # callable(host, ip) — 診斷用

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        try:
            ips = self.resolver(host)
        except BlockedURL as exc:          # DNS 失敗 → 當成連線錯誤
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
    """回傳使用 PinnedBackend 的 httpx.HTTPTransport（SSL 憑證設定仍讀 SSL_CERT_FILE 等環境變數）。"""
    import httpx
    t = httpx.HTTPTransport(**kwargs)
    t._pool._network_backend = PinnedBackend(ip_check, resolver, on_connect)
    return t
