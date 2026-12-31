"""MCP authorization (OAuth 2.1) tests against a local fake OAuth + MCP server (mock_oauth_mcp.py).

No keys, no external services. Two real server processes A and B share one database (local SQLite file,
and sqld when KITE_TEST_SQLD is set): the flow starts on A and the authorization server's redirect is
delivered to B.

Covers: 401 + WWW-Authenticate, protected resource metadata (header and well-known fallback), AS metadata
(RFC 8414 path insertion and OIDC), PKCE S256 required, dynamic client registration, pre-registered client
(entered by the user, client_secret_basic), Client ID Metadata Document selection, state single use,
RFC 9207 iss checks, resource parameter, token storage (never returned to the browser), refresh on expiry and
on 401 (rotation), revoked tokens → reconnect, disconnect, URL change and delete drop tokens, the redirect URI
behind a proxy (X-Forwarded-*), SSRF rules for discovered URLs.

Run: python test_mcp_oauth.py
"""
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
for k in ("DATABASE_URL", "TURSO_AUTH_TOKEN", "KITE_PASSWORD", "KITE_LOCAL_DB", "KITE_PUBLIC_URL"):
    os.environ.pop(k, None)
TMP = tempfile.mkdtemp(prefix="kiteoauth_")

import httpx  # noqa: E402
import uvicorn  # noqa: E402

import fake_llm  # noqa: E402
import mock_oauth_mcp as M  # noqa: E402

fails, passes = [], [0]


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (("  -> " + str(extra)[:700]) if extra and not cond else ""), flush=True)
    if cond:
        passes[0] += 1
    else:
        fails.append(name)


def section(t):
    print(f"\n===== {t} =====", flush=True)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def serve(app):
    port = free_port()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=srv.run, daemon=True).start()
    while not srv.started:
        time.sleep(0.05)
    return f"http://127.0.0.1:{port}"


FAKE = serve(M.app)
LLM = serve(fake_llm.app) + "/v1"

# ================================================================ unit
section("unit: parsing, canonical URI, SSRF rules")
import mcp_oauth  # noqa: E402
import netguard  # noqa: E402

p = mcp_oauth.parse_www_authenticate('Bearer resource_metadata="https://m.example/.well-known/oauth-protected-resource", scope="files:read files:write", error="invalid_token"')
check("WWW-Authenticate parsed", p == {"resource_metadata": "https://m.example/.well-known/oauth-protected-resource",
                                       "scope": "files:read files:write", "error": "invalid_token"}, p)
check("WWW-Authenticate token68-style values", mcp_oauth.parse_www_authenticate('Bearer realm=x, scope=a')["scope"] == "a")
C = mcp_oauth.canonical_resource
check("canonical resource: lowercase scheme/host, no trailing slash / fragment",
      C("HTTPS://MCP.Example.com/Mcp/#frag") == "https://mcp.example.com/Mcp" and C("https://x.example:8443/") == "https://x.example:8443")
check("AS metadata URLs, issuer with path (spec order)", mcp_oauth.as_metadata_urls("https://auth.example.com/tenant1") == [
    "https://auth.example.com/.well-known/oauth-authorization-server/tenant1",
    "https://auth.example.com/.well-known/openid-configuration/tenant1",
    "https://auth.example.com/tenant1/.well-known/openid-configuration"])
check("AS metadata URLs, issuer without path", mcp_oauth.as_metadata_urls("https://auth.example.com") == [
    "https://auth.example.com/.well-known/oauth-authorization-server", "https://auth.example.com/.well-known/openid-configuration"])
v, ch = mcp_oauth.pkce_pair()
import base64, hashlib  # noqa: E401,E402
check("PKCE S256 pair", 43 <= len(v) <= 128 and ch == base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode())
f = mcp_oauth.Fetcher("http://127.0.0.1:1/mcp")
f.mcp_private = False        # pretend the MCP server is public


def raises(fn):
    try:
        fn()
        return False
    except mcp_oauth.OAuthError:
        return True


check("public MCP server: discovered private URL refused", raises(lambda: f.check("http://10.1.2.3/token")))
check("public MCP server: plain-http public AS endpoint refused", raises(lambda: f.check("http://auth.example.com/token", endpoint=True)))


def blocked_check(url):
    netguard.check_url(url, allow_private=True)


blocked_check.ip_check = lambda ip: netguard.check_ip(ip, allow_private=True)
f2 = mcp_oauth.Fetcher("http://127.0.0.1:1/mcp", url_check=blocked_check)
check("cloud metadata address refused through the URL check", raises(lambda: f2.check("http://169.254.169.254/latest")))
check("non-http scheme refused", raises(lambda: f2.check("file:///etc/passwd")))
check("public_status never contains tokens",
      "secret-at" not in json.dumps(mcp_oauth.public_status({"status": "connected", "access_token": "secret-at",
                                                                "refresh_token": "secret-rt", "client": {"client_secret": "cs"}})))

# ================================================================ servers
PROCS = []


def start_server(name, extra):
    port = free_port()
    env = {k: v for k, v in os.environ.items() if k not in ("DATA_DIR", "LIBSQL_PATH", "DATABASE_URL", "TURSO_AUTH_TOKEN",
                                                             "KITE_LOCAL_DB")}
    data = os.path.join(TMP, f"data_{name}")
    os.makedirs(data, exist_ok=True)
    env.update({"HOST": "127.0.0.1", "KITE_PASSWORD": "pw", "DATA_DIR": data, "PYTHONUNBUFFERED": "1",
                "KITE_LLM_RETRY_DELAY": "0.01", "KITE_AUTO_MEMORY_TIMEOUT": "1"})
    env.update(extra)
    log = open(os.path.join(TMP, f"server_{name}.log"), "w")
    p = subprocess.Popen([sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(port),
                          "--log-level", "warning"], cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
    PROCS.append(p)
    base = f"http://127.0.0.1:{port}"
    for _ in range(300):
        if p.poll() is not None:
            break
        try:
            if httpx.get(base + "/api/health", timeout=1, trust_env=False).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    return p, httpx.Client(base_url=base, headers={"Authorization": "Bearer pw"}, timeout=60, trust_env=False), base, log.name


ANON = httpx.Client(timeout=30, trust_env=False)


def approve(authorize_url, deny=False):
    """Act as the user's browser at the fake AS: open the consent page, press Approve; returns the redirect."""
    r = ANON.get(authorize_url)
    if r.status_code != 200:
        return None, r
    href = re.search(r'id="%s" href="([^"]+)"' % ("deny" if deny else "approve"), r.text).group(1)
    r2 = ANON.get(FAKE + href.replace("&amp;", "&"), follow_redirects=False)
    return r2.headers.get("location"), r2


def on(base_to, url):
    """Deliver a callback URL to another instance (same path / query, other host)."""
    s = urlsplit(url)
    return base_to + s.path + ("?" + s.query if s.query else "")


def parse_sse(text):
    out = []
    for block in text.split("\n\n"):
        data = [ln[5:].strip() for ln in block.split("\n") if ln.startswith("data:")]
        if data:
            try:
                out.append(json.loads("\n".join(data)))
            except ValueError:
                pass
    return out


def chat(c, msg):
    buf = ""
    with c.stream("POST", "/api/chat", json={"agent_id": "builtin", "message": msg, "permission_mode": "root"}, timeout=60) as r:
        for chunk in r.iter_text():
            buf += chunk
    return parse_sse(buf)


def token_paths():
    return [x for x in M.LOG if x[1] == "/auth/token"]


def scenario(label, env, db_open):
    section(f"OAuth flow: {label} (instances A and B on one database)")
    M.reset()
    pa, A, baseA, logA = start_server(label + "_A", env)
    pb, B, baseB, logB = start_server(label + "_B", env)
    try:
        r = A.post("/api/mcp", json={"name": "oa", "url": FAKE + "/mcp", "transport": "streamable_http"})
        sid = r.json()["server"]["id"]
        check(f"[{label}] new server: oauth status none", r.json()["server"]["oauth"]["status"] == "none")
        r = A.post(f"/api/mcp/{sid}/test")
        check(f"[{label}] without a token: test fails with a hint to press Connect",
              "Connect" in r.text, r.text[:300])
        # ---- connect on A, callback on B
        M.LOG.clear()
        r = A.post(f"/api/mcp/{sid}/oauth/connect")
        au = r.json().get("authorize_url", "")
        q = {k: v[0] for k, v in parse_qs(urlsplit(au).query).items()}
        check(f"[{label}] connect: authorize URL with code + PKCE S256 + state + resource + scope + redirect URI on A",
              au.startswith(FAKE + "/auth/authorize?") and q.get("response_type") == "code"
              and q.get("code_challenge_method") == "S256" and len(q.get("code_challenge", "")) == 43
              and len(q.get("state", "")) > 30 and q.get("resource") == FAKE + "/mcp"
              and q.get("scope") == "mcp:tools offline_access"
              and q.get("redirect_uri") == baseA + "/api/mcp/oauth/callback", (r.text[:300], q))
        paths = [x[1] for x in M.LOG]
        check(f"[{label}] discovery order: 401 probe → PRM (from header) → RFC 8414 path insertion → DCR",
              paths[:4] == ["/mcp", "/.well-known/oauth-protected-resource/mcp",
                            "/.well-known/oauth-authorization-server/auth", "/auth/register"], paths[:6])
        reg = next(iter(M.CLIENTS.values()))["meta"]
        check(f"[{label}] DCR metadata: redirect URI, grant types, application_type, auth method none",
              reg["redirect_uris"] == [baseA + "/api/mcp/oauth/callback"] and "refresh_token" in reg["grant_types"]
              and reg["application_type"] == "native" and reg["token_endpoint_auth_method"] == "none", reg)
        D = db_open()
        pend = D.query("SELECT * FROM mcp_oauth_pending")
        check(f"[{label}] state + PKCE verifier + issuer stored in the database (not memory)",
              len(pend) == 1 and pend[0]["state"] == q["state"] and "verifier" in json.loads(pend[0]["data"])
              and json.loads(pend[0]["data"])["issuer"] == FAKE + "/auth")
        loc, _ = approve(au)
        check(f"[{label}] AS redirects to the callback with code, state and iss",
              loc and loc.startswith(baseA + "/api/mcp/oauth/callback?") and "iss=" in loc and "code=" in loc, loc)
        r = ANON.get(on(baseB, loc))            # B handles it; no Kite login cookie / header needed
        check(f"[{label}] callback on instance B (no login) exchanges the code", r.status_code == 200 and "Connected" in r.text, r.text[:300])
        tok = [x for x in token_paths()]
        check(f"[{label}] token request carried code_verifier + resource (verified by the fake AS)", len(tok) == 1)
        check(f"[{label}] callback page posts a message to the opener, no token in it",
              "kite-mcp-oauth" in r.text and "at-" not in r.text and "rt-" not in r.text)
        r = ANON.get(on(baseB, loc))
        check(f"[{label}] state is single use (replay rejected)", r.status_code == 400 and "state" in r.text)
        lst = A.get("/api/mcp")
        srv = lst.json()["servers"][0]
        at = next(iter(M.TOKENS))
        rt = next(iter(M.REFRESH))
        check(f"[{label}] A sees the server connected (status, issuer, scope, client source DCR)",
              srv["oauth"]["status"] == "connected" and srv["oauth"]["issuer"] == FAKE + "/auth"
              and srv["oauth"]["client_source"] == "dcr" and srv["oauth"]["has_refresh_token"], srv["oauth"])
        check(f"[{label}] tokens never returned to the browser (/api/mcp)", at not in lst.text and rt not in lst.text)
        row = D.query("SELECT * FROM mcp_oauth WHERE server_id = ?", (sid,))[0]
        check(f"[{label}] access + refresh token stored in the database", row["access_token"] == at and row["refresh_token"] == rt)
        r = A.post(f"/api/mcp/{sid}/test")
        check(f"[{label}] test connection on A uses the token", r.json().get("ok") and "whoami" in r.text, r.text[:300])
        A.put("/api/memory-settings", json={"auto_memory": False})
        pv = A.post("/api/providers", json={"name": "F", "base_url": LLM}).json()["provider"]["id"]
        A.put("/api/default", json={"provider_id": pv, "model": "gpt-4o"})
        evs = chat(B, '[[tool:mcp__oa__whoami {}]]')
        tr = next((e for e in evs if e.get("type") == "tool_result"), {})
        check(f"[{label}] chat on B calls the OAuth-protected MCP tool", "client=dcr-" in tr.get("output", ""), tr)
        # ---- refresh on 401 (expired at the server)
        for t in M.TOKENS.values():
            t["exp"] = time.time() - 1
        r = B.post(f"/api/mcp/{sid}/test")
        new_row = D.query("SELECT * FROM mcp_oauth WHERE server_id = ?", (sid,))[0]
        check(f"[{label}] 401 → refresh (rotated refresh token) → retry succeeds",
              r.json().get("ok") and new_row["access_token"] != at and new_row["refresh_token"] != rt
              and rt not in M.REFRESH, r.text[:300])
        # ---- proactive refresh before expiry
        n_tok = len(token_paths())
        D.execute("UPDATE mcp_oauth SET expires_at = ? WHERE server_id = ?", (time.time() + 5, sid))
        r = A.post(f"/api/mcp/{sid}/test")
        check(f"[{label}] token expiring within 60 s is refreshed before use",
              r.json().get("ok") and len(token_paths()) == n_tok + 1)
        # ---- A and B refresh at the same moment (refresh token rotation): both must end up working
        for t in M.TOKENS.values():
            t["exp"] = time.time() - 1
        box = {}

        def hit(name, cl):
            box[name] = cl.post(f"/api/mcp/{sid}/test").json().get("ok")
        ths = [threading.Thread(target=hit, args=(n, cl)) for n, cl in (("A", A), ("B", B))]
        [t.start() for t in ths]
        [t.join(60) for t in ths]
        st = A.get("/api/mcp").json()["servers"][0]["oauth"]["status"]
        check(f"[{label}] concurrent refresh on A and B: both succeed, still connected",
              box.get("A") and box.get("B") and st == "connected", (box, st))
        # ---- revoked token
        M.revoke_all()
        r = A.post(f"/api/mcp/{sid}/test")
        st = A.get("/api/mcp").json()["servers"][0]["oauth"]
        check(f"[{label}] revoked token + revoked refresh token → test fails, status needs_reconnect, hint to reconnect",
              not r.json().get("ok") and st["status"] == "needs_reconnect" and "Reconnect" in r.text, (r.text[:300], st))
        # ---- reconnect reuses the DCR client (same issuer + redirect URI)
        n_clients = len(M.CLIENTS)
        au = A.post(f"/api/mcp/{sid}/oauth/connect").json()["authorize_url"]
        loc, _ = approve(au)
        r = ANON.get(loc)
        check(f"[{label}] reconnect works and reuses the registered client",
              r.status_code == 200 and len(M.CLIENTS) == n_clients
              and A.get("/api/mcp").json()["servers"][0]["oauth"]["status"] == "connected")
        # ---- denied
        au = A.post(f"/api/mcp/{sid}/oauth/connect").json()["authorize_url"]
        loc, _ = approve(au, deny=True)
        r = ANON.get(loc)
        check(f"[{label}] user denies → callback reports it, no token request", r.status_code == 400 and "access_denied" in r.text)
        # ---- iss mismatch
        M.CFG["iss_override"] = "https://evil.example/auth"
        n_tok = len(token_paths())
        au = A.post(f"/api/mcp/{sid}/oauth/connect").json()["authorize_url"]
        loc, _ = approve(au)
        r = ANON.get(loc)
        check(f"[{label}] iss mismatch (RFC 9207) → rejected before the code is sent anywhere",
              r.status_code == 400 and "issuer" in r.text and len(token_paths()) == n_tok)
        M.CFG["iss_override"] = None
        M.CFG["omit_iss"] = True
        au = A.post(f"/api/mcp/{sid}/oauth/connect").json()["authorize_url"]
        loc, _ = approve(au)
        r = ANON.get(loc)
        check(f"[{label}] iss missing although advertised → rejected", r.status_code == 400 and "iss" in r.text)
        M.CFG["omit_iss"] = False
        r = ANON.get(baseB + "/api/mcp/oauth/callback?code=x&state=forged")
        check(f"[{label}] unknown state → rejected", r.status_code == 400)
        # ---- disconnect
        au = A.post(f"/api/mcp/{sid}/oauth/connect").json()["authorize_url"]
        ANON.get(approve(au)[0])
        r = B.post(f"/api/mcp/{sid}/oauth/disconnect")
        check(f"[{label}] disconnect clears tokens (status none), keeps the server", r.json()["server"]["oauth"]["status"] == "none"
              and not D.query("SELECT access_token FROM mcp_oauth WHERE server_id = ?", (sid,))[0]["access_token"])
        r = A.post(f"/api/mcp/{sid}/test")
        check(f"[{label}] after disconnect the server answers 401 again", not r.json().get("ok"))
        # ---- variants of discovery / registration
        M.CFG["no_header_metadata"] = True
        M.CFG["oidc_only"] = True
        M.LOG.clear()
        r = A.post(f"/api/mcp/{sid}/oauth/connect")
        paths = [x[1] for x in M.LOG]
        check(f"[{label}] no resource_metadata in the header → well-known path insertion; OIDC discovery fallback",
              "authorize_url" in r.json() and "/.well-known/oauth-protected-resource/mcp" in paths
              and "/.well-known/openid-configuration/auth" in paths, (r.text[:200], paths))
        M.CFG["no_header_metadata"] = False
        M.CFG["oidc_only"] = False
        M.CFG["pkce"] = False
        r = A.post(f"/api/mcp/{sid}/oauth/connect")
        check(f"[{label}] AS without S256 in code_challenge_methods_supported → refused", r.status_code == 400 and "PKCE" in r.text)
        M.CFG["pkce"] = True
        M.CFG["prm_wrong_resource"] = True
        r = A.post(f"/api/mcp/{sid}/oauth/connect")
        check(f"[{label}] protected resource metadata for another resource → refused", r.status_code == 400 and "RFC 9728" in r.text)
        M.CFG["prm_wrong_resource"] = False
        M.CFG["as_wrong_issuer"] = True
        r = A.post(f"/api/mcp/{sid}/oauth/connect")
        check(f"[{label}] AS metadata with a different issuer → refused", r.status_code == 400 and "issuer" in r.text)
        M.CFG["as_wrong_issuer"] = False
        M.CFG["rm_override"] = "http://169.254.169.254/latest/meta-data"
        r = A.post(f"/api/mcp/{sid}/oauth/connect")
        check(f"[{label}] resource_metadata pointing at the cloud metadata address → blocked", r.status_code == 400 and "blocked" in r.text.lower(), r.text[:300])
        M.CFG["rm_override"] = None
        # pre-registered client entered by the user
        A.post(f"/api/mcp/{sid}/oauth/disconnect", params={"forget_client": 1})
        M.CFG["dcr"] = False
        r = A.post(f"/api/mcp/{sid}/oauth/connect")
        j = r.json()
        check(f"[{label}] no DCR / CIMD → asks for a client id, tells the redirect URI",
              j.get("needs_client") and j.get("redirect_uri") == baseA + "/api/mcp/oauth/callback", j)
        r = A.post(f"/api/mcp/{sid}/oauth/connect", json={"client_id": "pre-registered-id", "client_secret": "pre-secret"})
        au = r.json().get("authorize_url", "")
        loc, _ = approve(au)
        r = ANON.get(on(baseB, loc))
        st = A.get("/api/mcp")
        check(f"[{label}] pre-registered client with secret (client_secret_basic) connects; secret never shown",
              r.status_code == 200 and st.json()["servers"][0]["oauth"]["client_source"] == "manual"
              and "pre-secret" not in st.text, r.text[:300])
        r = A.post(f"/api/mcp/{sid}/test")
        check(f"[{label}] tools work with the pre-registered client", r.json().get("ok"), r.text[:300])
        # behind a proxy: redirect URI from X-Forwarded-*; CIMD with an https public URL
        M.CFG["dcr"] = True
        A.post(f"/api/mcp/{sid}/oauth/disconnect", params={"forget_client": 1})
        r = A.post(f"/api/mcp/{sid}/oauth/connect", headers={"X-Forwarded-Proto": "http", "X-Forwarded-Host": "kite.example.com"})
        check(f"[{label}] plain-http public redirect URI refused (must be https or localhost)",
              r.status_code == 400 and "https" in r.text and "KITE_PUBLIC_URL" in r.text)
        M.CFG["cimd"] = True
        r = A.post(f"/api/mcp/{sid}/oauth/connect", headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "kite.example.com"})
        q = {k: v[0] for k, v in parse_qs(urlsplit(r.json().get("authorize_url", "")).query).items()}
        check(f"[{label}] behind a proxy: redirect URI from X-Forwarded-*; CIMD client_id used when the AS supports it",
              q.get("redirect_uri") == "https://kite.example.com/api/mcp/oauth/callback"
              and q.get("client_id") == "https://kite.example.com/api/mcp/oauth/client-metadata.json", q)
        r = ANON.get(baseA + "/api/mcp/oauth/client-metadata.json",
                     headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "kite.example.com"})
        j = r.json()
        check(f"[{label}] client metadata document served without login, client_id matches its URL",
              r.status_code == 200 and j["client_id"] == "https://kite.example.com/api/mcp/oauth/client-metadata.json"
              and j["redirect_uris"] == ["https://kite.example.com/api/mcp/oauth/callback"] and j["client_name"] == "Kite Agent")
        M.CFG["cimd"] = False
        # URL change and delete drop the OAuth rows
        A.post(f"/api/mcp/{sid}/oauth/disconnect", params={"forget_client": 1})
        ANON.get(approve(A.post(f"/api/mcp/{sid}/oauth/connect").json()["authorize_url"])[0])
        A.patch(f"/api/mcp/{sid}", json={"url": FAKE + "/mcp2"})
        check(f"[{label}] changing the server URL drops its tokens", A.get("/api/mcp").json()["servers"][0]["oauth"]["status"] == "none")
        A.delete(f"/api/mcp/{sid}")
        check(f"[{label}] deleting the server deletes its OAuth rows",
              not D.query("SELECT * FROM mcp_oauth WHERE server_id = ?", (sid,)))
        D.close()
    finally:
        for p in (pa, pb):
            p.terminate()
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()
    for name in (logA, logB):
        txt = open(name).read()
        check(f"[{label}] server log {os.path.basename(name)} has no traceback", "Traceback" not in txt, txt[-1500:])


import db as db_mod  # noqa: E402

DBFILE = os.path.join(TMP, "shared.db")


def open_local():
    os.environ["LIBSQL_PATH"] = DBFILE
    return db_mod.DB()


scenario("local-sqlite", {"KITE_LOCAL_DB": "1", "LIBSQL_PATH": DBFILE}, open_local)

SQLD = os.environ.get("KITE_TEST_SQLD", "")
if not SQLD or not os.path.isfile(SQLD):
    print("SKIP sqld scenario (set KITE_TEST_SQLD to a libsql-server `sqld` binary)")
else:
    port = free_port()
    sq = subprocess.Popen([SQLD, "--db-path", os.path.join(TMP, "sqld"), "--http-listen-addr", f"127.0.0.1:{port}"],
                          stdout=open(os.path.join(TMP, "sqld.log"), "w"), stderr=subprocess.STDOUT)
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            httpx.get(url + "/health", timeout=1, trust_env=False)
            break
        except httpx.HTTPError:
            time.sleep(0.1)

    def open_sqld():
        os.environ["DATABASE_URL"], os.environ["TURSO_AUTH_TOKEN"] = url, "unused"
        try:
            return db_mod.DB()
        finally:
            os.environ.pop("DATABASE_URL")
            os.environ.pop("TURSO_AUTH_TOKEN")
    try:
        scenario("sqld", {"DATABASE_URL": url, "TURSO_AUTH_TOKEN": "unused"}, open_sqld)
    finally:
        sq.terminate()
        sq.wait(10)

# browser mode: no database → OAuth endpoints answer 409
section("browser mode")
pbm, BM, baseBM, logBM = start_server("browser", {})
r = BM.post("/api/mcp/x/oauth/connect")
check("browser mode: Connect is not available (409, server mode only)", r.status_code == 409, r.status_code)
pbm.terminate()
pbm.wait(10)

for p in PROCS:
    if p.poll() is None:
        p.kill()
print("\n" + "=" * 40)
print(f"{passes[0]} PASS, {len(fails)} FAIL")
for f_ in fails:
    print("  FAIL:", f_)
sys.exit(1 if fails else 0)
