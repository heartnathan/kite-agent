"""Fake MCP server protected by a fake OAuth 2.1 authorization server, for tests (not in the docker image).

One FastAPI app (BASE = where it is served):
  POST {BASE}/mcp                     MCP (Streamable HTTP, JSON responses). Without a valid token: 401 with
                                      WWW-Authenticate: Bearer resource_metadata="…", scope="mcp:tools"
  GET  /.well-known/oauth-protected-resource/mcp      RFC 9728 metadata (resource = BASE/mcp, AS = BASE/auth)
  GET  /.well-known/oauth-authorization-server/auth   RFC 8414 metadata (issuer with a path → path insertion)
  GET  /.well-known/openid-configuration/auth         same document, only when CFG["oidc_only"]
  POST /auth/register                 RFC 7591 dynamic client registration (when CFG["dcr"])
  GET  /auth/authorize                consent page with an "Approve" link (checks client, redirect URI, PKCE S256,
                                      resource, state)
  GET  /auth/approve?req=…            redirects to redirect_uri?code=…&state=…&iss=…
  POST /auth/token                    authorization_code (PKCE verified, resource, redirect_uri) and refresh_token
                                      (rotated); access tokens live CFG["ttl"] seconds
Test controls (module globals): CFG, revoke_all(), LOG (every request), TOKENS.
"""
import base64
import hashlib
import secrets
import time
from urllib.parse import urlencode

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

app = FastAPI()
CFG = {"dcr": True, "oidc_only": False, "pkce": True, "ttl": 3600, "iss_param": True, "iss_override": None,
       "prm_wrong_resource": False, "as_wrong_issuer": False, "no_header_metadata": False, "cimd": False,
       "refresh": True, "omit_iss": False, "rm_override": None,
       "static_clients": {"pre-registered-id": "pre-secret"}}
CLIENTS: dict[str, dict] = {}
CODES: dict[str, dict] = {}
PENDING: dict[str, dict] = {}
TOKENS: dict[str, dict] = {}      # access token → {client_id, resource, exp}
REFRESH: dict[str, dict] = {}     # refresh token → {client_id, resource}
LOG: list[tuple] = []


def reset():
    CLIENTS.clear(); CODES.clear(); PENDING.clear(); TOKENS.clear(); REFRESH.clear(); LOG.clear()
    CFG.update({"dcr": True, "oidc_only": False, "pkce": True, "ttl": 3600, "iss_param": True, "iss_override": None,
                "prm_wrong_resource": False, "as_wrong_issuer": False, "no_header_metadata": False, "cimd": False,
                "refresh": True, "omit_iss": False, "rm_override": None})


def revoke_all():
    TOKENS.clear()
    REFRESH.clear()


def base(request: Request) -> str:
    return str(request.base_url).rstrip("/")


@app.middleware("http")
async def log_mw(request: Request, call_next):
    LOG.append((request.method, request.url.path, dict(request.query_params)))
    return await call_next(request)


def as_meta(b: str) -> dict:
    m = {"issuer": b + "/auth" if not CFG["as_wrong_issuer"] else "https://evil.example/auth",
         "authorization_endpoint": b + "/auth/authorize", "token_endpoint": b + "/auth/token",
         "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
         "token_endpoint_auth_methods_supported": ["none", "client_secret_basic", "client_secret_post"],
         "scopes_supported": ["mcp:tools", "offline_access"],
         "authorization_response_iss_parameter_supported": CFG["iss_param"]}
    if CFG["pkce"]:
        m["code_challenge_methods_supported"] = ["S256"]
    if CFG["dcr"]:
        m["registration_endpoint"] = b + "/auth/register"
    if CFG["cimd"]:
        m["client_id_metadata_document_supported"] = True
    return m


@app.get("/.well-known/oauth-protected-resource/mcp")
def prm(request: Request):
    b = base(request)
    return {"resource": (b + "/other") if CFG["prm_wrong_resource"] else b + "/mcp",
            "authorization_servers": [b + "/auth"], "scopes_supported": ["mcp:tools"],
            "bearer_methods_supported": ["header"]}


@app.get("/.well-known/oauth-authorization-server/auth")
def asm(request: Request):
    if CFG["oidc_only"]:
        return JSONResponse({"error": "not found"}, status_code=404)
    return as_meta(base(request))


@app.get("/.well-known/openid-configuration/auth")
def oidc(request: Request):
    if not CFG["oidc_only"]:
        return JSONResponse({"error": "not found"}, status_code=404)
    return as_meta(base(request))


@app.post("/auth/register")
async def register(request: Request):
    if not CFG["dcr"]:
        return JSONResponse({"error": "not supported"}, status_code=404)
    body = await request.json()
    if not body.get("redirect_uris"):
        return JSONResponse({"error": "invalid_redirect_uri"}, status_code=400)
    cid = "dcr-" + secrets.token_hex(6)
    CLIENTS[cid] = {"redirect_uris": body["redirect_uris"], "secret": "", "meta": body}
    return JSONResponse({"client_id": cid, "token_endpoint_auth_method": "none", **body}, status_code=201)


def _client_ok(cid: str, redirect_uri: str | None = None) -> bool:
    if cid in CFG["static_clients"]:
        return True
    c = CLIENTS.get(cid)
    return bool(c) and (redirect_uri is None or redirect_uri in c["redirect_uris"])


@app.get("/auth/authorize")
def authorize(request: Request):
    q = dict(request.query_params)
    errs = []
    if q.get("response_type") != "code":
        errs.append("response_type")
    if not _client_ok(q.get("client_id", ""), q.get("redirect_uri")):
        errs.append("client_id/redirect_uri")
    if q.get("code_challenge_method") != "S256" or not q.get("code_challenge"):
        errs.append("pkce")
    if q.get("resource") != base(request) + "/mcp":
        errs.append("resource")
    if not q.get("state"):
        errs.append("state")
    if errs:
        return HTMLResponse(f"<h1>bad request: {', '.join(errs)}</h1>", status_code=400)
    rid = secrets.token_hex(8)
    PENDING[rid] = q
    return HTMLResponse(f"""<html><body><h1>Fake authorization server</h1>
<p>Client <b>{q['client_id']}</b> wants scope <b>{q.get('scope', '')}</b>.</p>
<a id="approve" href="/auth/approve?req={rid}">Approve</a> <a id="deny" href="/auth/approve?req={rid}&deny=1">Deny</a>
</body></html>""")


@app.get("/auth/approve")
def approve(request: Request, req: str, deny: int = 0):
    q = PENDING.pop(req, None)
    if not q:
        return HTMLResponse("expired", status_code=400)
    iss = CFG["iss_override"] or (base(request) + "/auth")
    if deny:
        params = {"error": "access_denied", "state": q["state"]}
    else:
        code = secrets.token_urlsafe(16)
        CODES[code] = {**q, "exp": time.time() + 120}
        params = {"code": code, "state": q["state"]}
    if (CFG["iss_param"] or CFG["iss_override"]) and not CFG["omit_iss"]:
        params["iss"] = iss
    return RedirectResponse(q["redirect_uri"] + "?" + urlencode(params), status_code=302)


def _issue(cid: str, resource: str, scope: str) -> dict:
    at = "at-" + secrets.token_urlsafe(16)
    TOKENS[at] = {"client_id": cid, "resource": resource, "exp": time.time() + CFG["ttl"]}
    out = {"access_token": at, "token_type": "Bearer", "expires_in": CFG["ttl"], "scope": scope}
    if CFG["refresh"]:
        rt = "rt-" + secrets.token_urlsafe(16)
        REFRESH[rt] = {"client_id": cid, "resource": resource, "scope": scope}
        out["refresh_token"] = rt
    return out


@app.post("/auth/token")
async def token(request: Request):
    f = dict(await request.form())
    cid = f.get("client_id", "")
    auth = request.headers.get("authorization", "")
    if auth.startswith("Basic "):
        u, _, p = base64.b64decode(auth[6:]).decode().partition(":")
        cid = u
        if CFG["static_clients"].get(u) != p:
            return JSONResponse({"error": "invalid_client"}, status_code=401)
    elif cid in CFG["static_clients"] and CFG["static_clients"][cid] and f.get("client_secret") != CFG["static_clients"][cid]:
        return JSONResponse({"error": "invalid_client"}, status_code=401)
    if f.get("grant_type") == "authorization_code":
        c = CODES.pop(f.get("code", ""), None)
        if not c or c["exp"] < time.time():
            return JSONResponse({"error": "invalid_grant", "error_description": "bad code"}, status_code=400)
        if c["client_id"] != cid or c["redirect_uri"] != f.get("redirect_uri"):
            return JSONResponse({"error": "invalid_grant", "error_description": "client/redirect mismatch"}, status_code=400)
        ch = base64.urlsafe_b64encode(hashlib.sha256((f.get("code_verifier") or "").encode()).digest()).rstrip(b"=").decode()
        if ch != c["code_challenge"]:
            return JSONResponse({"error": "invalid_grant", "error_description": "PKCE verification failed"}, status_code=400)
        if f.get("resource") != c["resource"]:
            return JSONResponse({"error": "invalid_target"}, status_code=400)
        return _issue(cid, c["resource"], c.get("scope", ""))
    if f.get("grant_type") == "refresh_token":
        r = REFRESH.pop(f.get("refresh_token", ""), None)      # rotation: single use
        if not r or r["client_id"] != cid:
            return JSONResponse({"error": "invalid_grant", "error_description": "refresh token revoked"}, status_code=400)
        if f.get("resource") != r["resource"]:
            return JSONResponse({"error": "invalid_target"}, status_code=400)
        return _issue(cid, r["resource"], r["scope"])
    return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)


TOOLS = [{"name": "whoami", "description": "Who the token belongs to", "annotations": {"readOnlyHint": True},
          "inputSchema": {"type": "object", "properties": {}}}]


@app.post("/mcp")
async def mcp(request: Request):
    b = base(request)
    auth = request.headers.get("authorization", "")
    tok = TOKENS.get(auth[7:]) if auth.startswith("Bearer ") else None
    if not tok or tok["exp"] < time.time() or tok["resource"] != b + "/mcp":
        hdr = 'Bearer error="invalid_token", scope="mcp:tools"' if CFG["no_header_metadata"] else \
            f'Bearer resource_metadata="{CFG["rm_override"] or b + "/.well-known/oauth-protected-resource/mcp"}", scope="mcp:tools"'
        return JSONResponse({"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": hdr})
    msg = await request.json()
    if "id" not in msg:
        return Response(status_code=202)
    m = msg.get("method")
    if m == "initialize":
        res = {"protocolVersion": msg["params"].get("protocolVersion"), "capabilities": {"tools": {}},
               "serverInfo": {"name": "oauth-mock", "version": "1"}}
    elif m == "tools/list":
        res = {"tools": TOOLS}
    elif m == "tools/call":
        res = {"content": [{"type": "text", "text": f"client={tok['client_id']}"}]}
    else:
        return JSONResponse({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "no method"}})
    return JSONResponse({"jsonrpc": "2.0", "id": msg["id"], "result": res})
