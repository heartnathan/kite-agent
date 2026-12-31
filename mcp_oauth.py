"""MCP authorization (OAuth 2.1) for remote MCP servers, server mode only.

Follows the MCP authorization specification (revision 2026-07-28,
https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization):

  1. An unauthenticated MCP request gets HTTP 401; the WWW-Authenticate header (RFC 6750 / RFC 9728 §5.1)
     may carry resource_metadata and scope.
  2. Protected Resource Metadata (RFC 9728): the resource_metadata URL from the header, else the well-known
     URIs in order: path insertion (/.well-known/oauth-protected-resource/<path>), then the root.
     Its "resource" must equal the resource identifier the document was requested for (RFC 9728 §3.3).
  3. Authorization server metadata for the first entry of authorization_servers, trying in order
     RFC 8414 path insertion, OIDC path insertion, OIDC path appending (issuer with a path), or RFC 8414 then
     OIDC (issuer without a path). The document's "issuer" must be identical to the issuer used (RFC 8414 §3.3).
     PKCE support is required: code_challenge_methods_supported must contain S256, else we refuse.
  4. Client registration, in the spec's priority order: client credentials the user entered (pre-registration),
     Client ID Metadata Document (when the AS sets client_id_metadata_document_supported and this server has an
     https public URL), Dynamic Client Registration (RFC 7591, deprecated but kept for compatibility), else the
     user is asked for a client id / secret. Credentials are bound to the AS issuer and never reused for another.
  5. Authorization code + PKCE (S256) with the "resource" parameter (RFC 8707) in both the authorization and the
     token request, and "state". The issuer is recorded with the state and the PKCE verifier; the callback
     applies RFC 9207 §2.4 (iss) before the code is sent anywhere.
  6. Tokens (access + refresh) live in the database; refreshed shortly before expiry and once on a 401.

State, PKCE verifiers and tokens are stored in the database (tables mcp_oauth, mcp_oauth_pending), so the
callback may land on any instance. Tokens are never returned to the browser.

Every discovered URL (metadata, token, registration endpoints) goes through the caller's URL check (SSRF rules:
no cloud metadata addresses; private addresses only when the MCP server itself is on a private network) and is
fetched without following redirects, over the pinned-IP transport (no DNS rebinding). Authorization server
endpoints must use https, except on loopback / private hosts when private URLs are allowed (local testing).
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import re
import secrets
import threading
import time
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx

import netguard

PENDING_TTL = 600          # seconds an authorization request may take
REFRESH_SKEW = 60          # refresh this many seconds before expires_at
HTTP_TIMEOUT = 20.0
CLIENT_NAME = "Kite Agent"


class OAuthError(Exception):
    def __init__(self, msg: str, code: str = "error"):
        super().__init__(msg)
        self.code = code


# ---------------------------------------------------------------- helpers

def parse_www_authenticate(value: str | None) -> dict:
    """Parameters of the Bearer challenge: {"resource_metadata", "scope", "error", ...} (lowercase keys)."""
    out: dict = {}
    if not value:
        return out
    v = value.strip()
    m = re.search(r"(?i)\bbearer\b", v)
    if m:
        v = v[m.end():]
    for k, q, t in re.findall(r'([A-Za-z_][\w-]*)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^\s,]+))', v):
        out.setdefault(k.lower(), (q.replace('\\"', '"').replace("\\\\", "\\") if q or not t else t))
    return out


def canonical_resource(url: str) -> str:
    """Canonical MCP server URI (RFC 8707 §2 / MCP spec): lowercase scheme and host, no fragment, no query,
    no trailing slash (unless the path is only "/")."""
    p = urlsplit(url.strip())
    if p.scheme.lower() not in ("http", "https") or not p.hostname:
        raise OAuthError(f"Not an absolute http(s) URL: {url[:200]}")
    host = p.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    netloc = host + (f":{p.port}" if p.port else "")
    path = p.path.rstrip("/")
    return urlunsplit((p.scheme.lower(), netloc, path, "", ""))


def _origin(url: str) -> str:
    p = urlsplit(url)
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), "", "", ""))


def pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _is_private_host(host: str) -> bool:
    try:
        ips = netguard.resolve_ips(host)
    except Exception:  # noqa: BLE001
        return False
    return any(ip.is_private or ip.is_loopback or ip.is_link_local for ip in ips)


def _is_loopback_host(host: str) -> bool:
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class Fetcher:
    """Outbound HTTP for discovery / token requests under the SSRF rules described above."""

    def __init__(self, mcp_url: str, url_check=None, timeout: float = HTTP_TIMEOUT):
        self.mcp_url = mcp_url
        self.url_check = url_check
        self.timeout = timeout
        self.mcp_private = _is_private_host(urlsplit(mcp_url).hostname or "")

    def check(self, url: str, *, endpoint: bool = False):
        p = urlsplit(url)
        if p.scheme not in ("http", "https") or not p.hostname:
            raise OAuthError(f"Invalid URL in OAuth metadata: {url[:200]}")
        if self.url_check is not None:
            try:
                self.url_check(url)
            except netguard.BlockedURL as exc:
                raise OAuthError(f"URL blocked: {exc}") from None
        private = _is_private_host(p.hostname)
        if private and not self.mcp_private:
            # a public MCP server must not steer this server into its own private network
            raise OAuthError(f"OAuth metadata points to a private address ({p.hostname}) while the MCP server is public")
        if endpoint and p.scheme != "https" and not (private or _is_loopback_host(p.hostname)):
            raise OAuthError(f"Authorization server endpoints must use https: {url[:200]}")

    def request(self, method: str, url: str, **kw) -> httpx.Response:
        self.check(url, endpoint=kw.pop("endpoint", False))
        ipc = getattr(self.url_check, "ip_check", None)
        transport = netguard.pinned_transport(ip_check=ipc, trust_env=True) if ipc else None
        try:
            with httpx.Client(timeout=self.timeout, follow_redirects=False, trust_env=False,
                              **({"transport": transport} if transport else {})) as c:
                return c.request(method, url, **kw)
        except netguard.BlockedURL as exc:
            raise OAuthError(f"URL blocked: {exc}") from None
        except httpx.HTTPError as exc:
            raise OAuthError(f"Request failed ({method} {url[:200]}): {exc}") from None

    def get_json(self, url: str):
        r = self.request("GET", url, headers={"Accept": "application/json"})
        if r.status_code != 200:
            return None, r.status_code
        try:
            return r.json(), 200
        except ValueError:
            return None, r.status_code


# ---------------------------------------------------------------- discovery

def probe_challenge(fetch: Fetcher, mcp_url: str) -> dict:
    """POST an initialize request without a token; returns the parsed WWW-Authenticate of a 401 (or {})."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "kite-agent-oauth-probe", "version": "1"}}}
    r = fetch.request("POST", mcp_url, json=body,
                      headers={"Accept": "application/json, text/event-stream", "Content-Type": "application/json"})
    if r.status_code == 401:
        return {"status": 401, **parse_www_authenticate(r.headers.get("www-authenticate"))}
    return {"status": r.status_code}


def discover_resource(fetch: Fetcher, mcp_url: str, challenge: dict) -> dict:
    """Protected Resource Metadata (RFC 9728) with the MCP discovery order. Returns the validated document."""
    canon = canonical_resource(mcp_url)
    p = urlsplit(canon)
    tries = []
    if challenge.get("resource_metadata"):
        tries.append((challenge["resource_metadata"], canon))
    else:
        if p.path and p.path != "/":
            tries.append((f"{p.scheme}://{p.netloc}/.well-known/oauth-protected-resource{p.path}", canon))
        tries.append((f"{p.scheme}://{p.netloc}/.well-known/oauth-protected-resource", f"{p.scheme}://{p.netloc}"))
    errors = []
    for url, expect in tries:
        doc, st = fetch.get_json(url)
        if not isinstance(doc, dict):
            errors.append(f"{url} → HTTP {st}")
            continue
        res = doc.get("resource")
        if not isinstance(res, str) or canonical_resource(res) != canonical_resource(expect):
            raise OAuthError(f"Protected resource metadata at {url} names resource {str(res)[:200]!r}, "
                             f"expected {expect} (RFC 9728 §3.3); refusing it")
        servers = doc.get("authorization_servers")
        if not isinstance(servers, list) or not servers or not all(isinstance(s, str) for s in servers):
            raise OAuthError(f"Protected resource metadata at {url} lists no authorization_servers")
        return {**doc, "_url": url, "_resource": res}
    raise OAuthError("This MCP server publishes no protected resource metadata (" + "; ".join(errors) + "); "
                     "it may not support OAuth. Use a token in the server settings instead.", "no_oauth")


def as_metadata_urls(issuer: str) -> list[str]:
    p = urlsplit(issuer)
    base = f"{p.scheme}://{p.netloc}"
    path = p.path.rstrip("/")
    if path:
        return [f"{base}/.well-known/oauth-authorization-server{path}",
                f"{base}/.well-known/openid-configuration{path}",
                f"{base}{path}/.well-known/openid-configuration"]
    return [f"{base}/.well-known/oauth-authorization-server", f"{base}/.well-known/openid-configuration"]


def discover_as(fetch: Fetcher, issuer: str) -> dict:
    errors = []
    for url in as_metadata_urls(issuer):
        try:
            doc, st = fetch.get_json(url)
        except OAuthError as exc:
            errors.append(str(exc))
            continue
        if not isinstance(doc, dict):
            errors.append(f"{url} → HTTP {st}")
            continue
        if doc.get("issuer") != issuer:      # identical, no normalisation (RFC 8414 §3.3)
            raise OAuthError(f"Authorization server metadata at {url} has issuer {str(doc.get('issuer'))[:200]!r}, "
                             f"not {issuer!r}; refusing it")
        for k in ("authorization_endpoint", "token_endpoint"):
            if not isinstance(doc.get(k), str):
                raise OAuthError(f"Authorization server metadata has no {k}")
            fetch.check(doc[k], endpoint=True)
        if doc.get("registration_endpoint"):
            fetch.check(doc["registration_endpoint"], endpoint=True)
        rts = doc.get("response_types_supported")
        if isinstance(rts, list) and "code" not in rts:
            raise OAuthError("The authorization server does not support the authorization code flow")
        methods = doc.get("code_challenge_methods_supported")
        if not isinstance(methods, list) or "S256" not in methods:
            raise OAuthError("The authorization server does not advertise PKCE with S256 "
                             "(code_challenge_methods_supported); the MCP spec requires refusing to proceed")
        return {**doc, "_url": url}
    raise OAuthError(f"No authorization server metadata found for {issuer} (" + "; ".join(errors) + ")")


# ---------------------------------------------------------------- client registration

def cimd_url(public_url: str) -> str:
    return public_url.rstrip("/") + "/api/mcp/oauth/client-metadata.json"


def client_metadata(public_url: str, redirect_uri: str) -> dict:
    return {"client_id": cimd_url(public_url), "client_name": CLIENT_NAME, "client_uri": public_url.rstrip("/"),
            "redirect_uris": [redirect_uri], "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"], "token_endpoint_auth_method": "none",
            "application_type": "native" if _is_loopback_host(urlsplit(redirect_uri).hostname or "") else "web"}


def register_client(fetch: Fetcher, asm: dict, redirect_uri: str, public_url: str, manual: dict | None) -> dict:
    """Return {"client_id", "client_secret", "auth_method", "source", "redirect_uri"}."""
    if manual and manual.get("client_id"):
        sec = manual.get("client_secret") or ""
        methods = asm.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
        meth = "none" if not sec else ("client_secret_basic" if "client_secret_basic" in methods
                                       else "client_secret_post" if "client_secret_post" in methods else "client_secret_basic")
        return {"client_id": manual["client_id"], "client_secret": sec, "auth_method": meth, "source": "manual",
                "redirect_uri": redirect_uri}
    if asm.get("client_id_metadata_document_supported") is True and public_url.startswith("https://"):
        return {"client_id": cimd_url(public_url), "client_secret": "", "auth_method": "none", "source": "cimd",
                "redirect_uri": redirect_uri}
    reg = asm.get("registration_endpoint")
    if reg:
        meta = client_metadata(public_url, redirect_uri)
        meta.pop("client_id")
        r = fetch.request("POST", reg, json=meta, endpoint=True, headers={"Accept": "application/json"})
        try:
            j = r.json()
        except ValueError:
            j = {}
        if r.status_code not in (200, 201) or not isinstance(j, dict) or not j.get("client_id"):
            raise OAuthError(f"Dynamic client registration failed (HTTP {r.status_code}): "
                             f"{(j.get('error_description') or j.get('error') or r.text)[:300] if isinstance(j, dict) else r.text[:300]}. "
                             "Enter a client ID registered with the provider instead.", "needs_client")
        sec = j.get("client_secret") or ""
        meth = j.get("token_endpoint_auth_method") or ("client_secret_basic" if sec else "none")
        return {"client_id": j["client_id"], "client_secret": sec, "auth_method": meth, "source": "dcr",
                "redirect_uri": redirect_uri}
    raise OAuthError("The authorization server supports neither Client ID Metadata Documents (for this server's "
                     "address) nor dynamic client registration. Register Kite as an OAuth client with the provider "
                     f"(redirect URI: {redirect_uri}) and enter its client ID / secret.", "needs_client")


# ---------------------------------------------------------------- store (database)

class OAuthStore:
    def __init__(self, db):
        self.db = db

    def get(self, sid: str) -> dict | None:
        rows = self.db.query("SELECT * FROM mcp_oauth WHERE server_id = ?", (sid,))
        if not rows:
            return None
        r = rows[0]
        for k in ("as_meta", "client"):
            try:
                r[k] = json.loads(r.get(k) or "{}")
            except ValueError:
                r[k] = {}
        return r

    def put(self, sid: str, **kw):
        cur = self.get(sid)
        now = time.time()
        for k in ("as_meta", "client"):
            if k in kw and not isinstance(kw[k], str):
                kw[k] = json.dumps(kw[k])
        if cur is None:
            base = {"server_id": sid, "issuer": "", "resource": "", "as_meta": "{}", "client": "{}",
                    "access_token": "", "refresh_token": "", "expires_at": 0, "scope": "", "status": "none",
                    "error": "", "updated_at": now}
            base.update(kw)
            cols = list(base)
            self.db.execute(f"INSERT INTO mcp_oauth ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                            [base[c] for c in cols])
        else:
            kw["updated_at"] = now
            self.db.execute(f"UPDATE mcp_oauth SET {', '.join(k + ' = ?' for k in kw)} WHERE server_id = ?",
                            list(kw.values()) + [sid])

    def swap_tokens(self, sid: str, old_refresh: str, **kw) -> bool:
        """Store refreshed tokens only if nobody else refreshed meanwhile (another instance)."""
        kw["updated_at"] = time.time()
        n = self.db.execute(f"UPDATE mcp_oauth SET {', '.join(k + ' = ?' for k in kw)} "
                            "WHERE server_id = ? AND refresh_token = ?", list(kw.values()) + [sid, old_refresh])
        return n != 0

    def delete(self, sid: str):
        self.db.execute("DELETE FROM mcp_oauth WHERE server_id = ?", (sid,))
        self.db.execute("DELETE FROM mcp_oauth_pending WHERE server_id = ?", (sid,))

    def add_pending(self, state: str, sid: str, data: dict):
        now = time.time()
        self.db.execute("DELETE FROM mcp_oauth_pending WHERE created_at < ?", (now - PENDING_TTL,))
        self.db.execute("INSERT INTO mcp_oauth_pending (state, server_id, data, created_at) VALUES (?,?,?,?)",
                        (state, sid, json.dumps(data), now))

    def take_pending(self, state: str) -> dict | None:
        """Single use: the row is deleted; only the caller whose DELETE removed it gets the data."""
        rows = self.db.query("SELECT * FROM mcp_oauth_pending WHERE state = ?", (state,))
        if not rows:
            return None
        if self.db.execute("DELETE FROM mcp_oauth_pending WHERE state = ?", (state,)) == 0:
            return None
        r = rows[0]
        if time.time() - float(r["created_at"]) > PENDING_TTL:
            return None
        return {"server_id": r["server_id"], **json.loads(r["data"])}


def public_status(row: dict | None) -> dict:
    """What the browser may see: never a token."""
    if not row:
        return {"status": "none"}
    st = row.get("status") or "none"
    if st == "connected" and row.get("expires_at") and float(row["expires_at"]) < time.time() and not row.get("refresh_token"):
        st = "expired"
    cl = row.get("client") or {}
    return {"status": st, "issuer": row.get("issuer") or "", "scope": row.get("scope") or "",
            "expires_at": float(row.get("expires_at") or 0) or None, "has_refresh_token": bool(row.get("refresh_token")),
            "client_source": cl.get("source") or "", "client_id": cl.get("client_id") or "",
            "has_manual_client": cl.get("source") == "manual", "error": row.get("error") or ""}


# ---------------------------------------------------------------- flow

def start(db, server: dict, *, public_url: str, url_check=None, manual: dict | None = None) -> str:
    """Discover, register and build the authorization URL; stores state + PKCE verifier + issuer in the DB."""
    sid, mcp_url = server["id"], server["url"]
    redirect_uri = public_url.rstrip("/") + "/api/mcp/oauth/callback"
    rp = urlsplit(redirect_uri)
    if rp.scheme != "https" and not _is_loopback_host(rp.hostname or ""):
        raise OAuthError(f"The redirect URI {redirect_uri} must use https (or localhost). Serve Kite over https or "
                         "set KITE_PUBLIC_URL to its https address.", "bad_redirect")
    fetch = Fetcher(mcp_url, url_check)
    fetch.check(mcp_url)
    challenge = probe_challenge(fetch, mcp_url)
    prm = discover_resource(fetch, mcp_url, challenge)
    issuer = prm["authorization_servers"][0]
    asm = discover_as(fetch, issuer)
    store = OAuthStore(db)
    row = store.get(sid) or {}
    old = row.get("client") or {}
    # reuse stored credentials only for the same issuer and redirect URI (Authorization Server Binding)
    if manual is None and old.get("source") == "manual" and row.get("issuer") == issuer:
        manual = {"client_id": old.get("client_id"), "client_secret": old.get("client_secret")}
    if (not manual and old.get("source") == "dcr" and row.get("issuer") == issuer
            and old.get("redirect_uri") == redirect_uri):
        client = old
    else:
        client = register_client(fetch, asm, redirect_uri, public_url, manual)
    scope = challenge.get("scope") or " ".join(prm.get("scopes_supported") or [])
    if scope and "offline_access" in (asm.get("scopes_supported") or []) and "offline_access" not in scope.split():
        scope += " offline_access"
    verifier, challenge_s256 = pkce_pair()
    state = secrets.token_urlsafe(32)
    resource = prm["_resource"]
    store.put(sid, issuer=issuer, resource=resource, as_meta={k: asm.get(k) for k in (
        "issuer", "authorization_endpoint", "token_endpoint", "registration_endpoint", "revocation_endpoint",
        "authorization_response_iss_parameter_supported", "token_endpoint_auth_methods_supported")},
        client=client, status=row.get("status") or "none", error="")
    store.add_pending(state, sid, {"verifier": verifier, "issuer": issuer, "redirect_uri": redirect_uri,
                                   "resource": resource, "scope": scope, "mcp_url": mcp_url})
    q = {"response_type": "code", "client_id": client["client_id"], "redirect_uri": redirect_uri,
         "code_challenge": challenge_s256, "code_challenge_method": "S256", "state": state, "resource": resource}
    if scope:
        q["scope"] = scope
    ep = asm["authorization_endpoint"]
    return ep + ("&" if "?" in ep else "?") + urlencode(q)


def _token_request(fetch: Fetcher, row: dict, form: dict) -> dict:
    asm, client = row["as_meta"], row["client"]
    headers = {"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"}
    form = dict(form, client_id=client["client_id"])
    if client.get("client_secret"):
        if client.get("auth_method") == "client_secret_post":
            form["client_secret"] = client["client_secret"]
        else:
            from urllib.parse import quote
            cred = f"{quote(client['client_id'], safe='')}:{quote(client['client_secret'], safe='')}"
            headers["Authorization"] = "Basic " + base64.b64encode(cred.encode()).decode()
    r = fetch.request("POST", asm["token_endpoint"], data=form, headers=headers, endpoint=True)
    try:
        j = r.json()
    except ValueError:
        j = {}
    if r.status_code != 200 or not isinstance(j, dict) or not j.get("access_token"):
        err = (j.get("error") if isinstance(j, dict) else None) or f"HTTP {r.status_code}"
        desc = (j.get("error_description") if isinstance(j, dict) else None) or ""
        raise OAuthError(f"Token request failed: {err} {desc}".strip(), str(err))
    if str(j.get("token_type") or "bearer").lower() != "bearer":
        raise OAuthError(f"Unsupported token type {j.get('token_type')!r}")
    return j


def _token_fields(j: dict, keep_refresh: str = "") -> dict:
    exp = j.get("expires_in")
    return {"access_token": j["access_token"], "refresh_token": j.get("refresh_token") or keep_refresh,
            "expires_at": (time.time() + float(exp)) if isinstance(exp, (int, float)) and exp > 0 else 0,
            "scope": j.get("scope") or "", "status": "connected", "error": ""}


def finish(db, params: dict, url_check=None) -> dict:
    """Handle the redirect to /api/mcp/oauth/callback. Returns {"server_id", "ok", "error"}."""
    state = params.get("state") or ""
    store = OAuthStore(db)
    pend = store.take_pending(state) if state else None
    if not pend:
        return {"ok": False, "server_id": "", "error": "Unknown or expired authorization request (state); start again"}
    sid = pend["server_id"]
    row = store.get(sid)
    if not row:
        return {"ok": False, "server_id": sid, "error": "The MCP server was removed"}
    # RFC 9207 §2.4, before the code goes anywhere (and before acting on an error response)
    iss = params.get("iss")
    supported = (row["as_meta"] or {}).get("authorization_response_iss_parameter_supported") is True
    if iss is not None:
        if iss != pend["issuer"]:
            store.put(sid, status="error", error="Authorization response came from a different issuer")
            return {"ok": False, "server_id": sid, "error": "The authorization response came from a different issuer (iss mismatch); ignored"}
    elif supported:
        store.put(sid, status="error", error="Authorization response without iss")
        return {"ok": False, "server_id": sid, "error": "The authorization response has no iss although the server advertises it; rejected"}
    if params.get("error"):
        msg = f"{params.get('error')}: {params.get('error_description') or ''}".strip(": ")
        store.put(sid, status="error", error=msg[:300])
        return {"ok": False, "server_id": sid, "error": f"Authorization was not granted ({msg[:300]})"}
    code = params.get("code")
    if not code:
        return {"ok": False, "server_id": sid, "error": "No authorization code in the response"}
    if row["issuer"] != pend["issuer"]:
        return {"ok": False, "server_id": sid, "error": "The server's authorization server changed meanwhile; start again"}
    try:
        fetch = Fetcher(pend["mcp_url"], url_check)
        j = _token_request(fetch, row, {"grant_type": "authorization_code", "code": code,
                                        "redirect_uri": pend["redirect_uri"], "code_verifier": pend["verifier"],
                                        "resource": pend["resource"]})
    except OAuthError as exc:
        store.put(sid, status="error", error=str(exc)[:300])
        return {"ok": False, "server_id": sid, "error": str(exc)}
    store.put(sid, **_token_fields(j))
    return {"ok": True, "server_id": sid, "error": ""}


_refresh_lock = threading.Lock()


def refresh(db, sid: str, mcp_url: str, url_check=None, failed_token: str | None = None) -> str | None:
    """Refresh the access token. Safe across instances: if another instance already stored a newer token,
    that one is used. Returns the new access token, or None (status becomes needs_reconnect)."""
    store = OAuthStore(db)
    with _refresh_lock:
        row = store.get(sid)
        if not row or not row.get("access_token"):
            return None
        if failed_token is not None and row["access_token"] != failed_token:
            return row["access_token"]          # someone refreshed already
        rt = row.get("refresh_token")
        if not rt:
            store.put(sid, status="needs_reconnect", error="The access token expired and there is no refresh token")
            return None
        try:
            j = _token_request(Fetcher(mcp_url, url_check), row,
                               {"grant_type": "refresh_token", "refresh_token": rt, "resource": row["resource"]})
        except OAuthError as exc:
            again = store.get(sid)
            if again and again.get("refresh_token") != rt and again.get("access_token"):
                return again["access_token"]    # lost a race with another instance; its token is fine
            store.put(sid, status="needs_reconnect", error=f"Refresh failed: {exc}"[:300])
            return None
        fields = _token_fields(j, keep_refresh=rt)
        if not store.swap_tokens(sid, rt, **fields):
            again = store.get(sid)
            return again.get("access_token") if again else None
        return fields["access_token"]


def current_token(db, sid: str, mcp_url: str, url_check=None) -> str | None:
    """Access token for requests, refreshed first when it expires within REFRESH_SKEW seconds."""
    row = OAuthStore(db).get(sid)
    if not row or row.get("status") not in ("connected",) or not row.get("access_token"):
        return None
    exp = float(row.get("expires_at") or 0)
    if exp and exp - REFRESH_SKEW < time.time():
        return refresh(db, sid, mcp_url, url_check, failed_token=row["access_token"])
    return row["access_token"]


class Provider:
    """Hook object for mcp_client (mcp_client.OAUTH): token(cfg) / refresh(cfg, failed_token)."""

    def __init__(self, db, url_check=None):
        self.db = db
        self.url_check = url_check

    def token(self, cfg: dict) -> str | None:
        if not cfg.get("id"):
            return None
        try:
            return current_token(self.db, cfg["id"], cfg["url"], self.url_check)
        except Exception:  # noqa: BLE001
            return None

    def refresh(self, cfg: dict, failed_token: str | None) -> str | None:
        if not cfg.get("id") or not failed_token:
            return None
        try:
            return refresh(self.db, cfg["id"], cfg["url"], self.url_check, failed_token=failed_token)
        except Exception:  # noqa: BLE001
            return None


def public_base_url(request_headers, request_base: str) -> str:
    """KITE_PUBLIC_URL, else the forwarded scheme / host (Enzonic, Pxxl and other proxies), else the request URL."""
    env = os.environ.get("KITE_PUBLIC_URL", "").strip().rstrip("/")
    if env:
        return env
    proto = (request_headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    host = (request_headers.get("x-forwarded-host") or "").split(",")[0].strip()
    base = urlsplit(request_base)
    scheme = proto if proto in ("http", "https") else base.scheme
    netloc = host or base.netloc
    return f"{scheme}://{netloc}"
