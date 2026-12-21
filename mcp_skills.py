"""Client side of the MCP Skills extension (io.modelcontextprotocol/skills): skills served by external MCP servers.

Spec: https://github.com/modelcontextprotocol/ext-skills/blob/main/specification/beta/skills.mdx
(the server side, /mcp/hub, lives in hub_skills.py and follows the same spec).

This module is pure logic plus a process-wide cache; the network calls live in mcp_client.MCPClient
(list_skills / get_skill / read_resource) and the orchestration in mcp_client.MCPManager.

How Kite uses an external skill
  * A server's skills are imported only when its "Import skills" toggle is on (off by default) and
    KITE_MCP_SKILLS is not off. The server must declare the extension in its capabilities.
  * skills/list (paged) gives complete entries: frontmatter + a manifest of every file with a sha256 digest
    and size. Each entry is validated with the Agent Skills rules in non-strict mode: unusable entries are
    skipped with a warning, minor problems are kept as warnings.
  * Only "<server>:<name>" and the description reach the system prompt. The SKILL.md body is fetched when the
    agent calls load_skill: skills/get refreshes the held entry, then resources/read fetches SKILL.md, which is
    checked against the entry's size + digest and its frontmatter compared field by field. Supporting files are
    read on demand, only when listed in the held entry, and verified the same way.
  * Content is kept only in memory (never written to disk, never placed in the local skills folder), is tagged
    with its server when it enters the model's context, and allowed-tools from an external skill is ignored.
"""
from __future__ import annotations

import base64
import hashlib
import os
import re
import threading
import time
from collections import OrderedDict

import skills as skills_mod

EXT_ID = "io.modelcontextprotocol/skills"
SOURCE = "mcp"
MAX_LIST_PAGES = 50                    # skills/list page limit (beyond it the listing is reported as truncated)
SPEC_MAX_RESOURCES = 512               # spec limits per skill (checkable from the entry alone)
SPEC_MAX_TOTAL = 16 * 1024 * 1024
LIST_CHANGED = ("notifications/skills/list_changed", "notifications/resources/list_changed")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_URI_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]*)://(.+)/SKILL\.md$")
_CACHE_MAX = 64                        # cached server listings (LRU)
_FILE_CACHE_MAX_BYTES = 32 * 1024 * 1024


class SkillLoadError(RuntimeError):
    """A verification or fetch failure while loading an external skill (reported to the model as ok=false)."""


# ---------------------------------------------------------------- settings

def _env_int(name: str, default: int, lo: int = 1) -> int:
    try:
        return max(lo, int(str(os.environ.get(name, "")).strip() or default))
    except ValueError:
        return default


def feature_enabled() -> bool:
    """Global switch (KITE_MCP_SKILLS, default on). Per-server opt-in is the import_skills toggle."""
    return os.environ.get("KITE_MCP_SKILLS", "on").strip().lower() not in ("0", "off", "false", "no")


def max_bytes() -> int:
    """Largest SKILL.md / supporting file Kite reads from an MCP server (KITE_MCP_SKILL_MAX_BYTES, default 64 KB)."""
    return _env_int("KITE_MCP_SKILL_MAX_BYTES", 64 * 1024)


def ttl_cap() -> float:
    """Upper bound on how long a server's listing is cached (KITE_MCP_SKILLS_TTL_SEC, default 300 s).
    The server's own ttlMs is used when it is shorter."""
    return float(_env_int("KITE_MCP_SKILLS_TTL_SEC", 300, lo=0))


def max_per_server() -> int:
    """Skills imported per server (KITE_MCP_SKILLS_MAX_PER_SERVER, default 100, like Claude Code)."""
    return _env_int("KITE_MCP_SKILLS_MAX_PER_SERVER", 100)


def import_enabled(cfg: dict) -> bool:
    return feature_enabled() and bool((cfg or {}).get("import_skills"))


# ---------------------------------------------------------------- protocol helpers

def server_supports(init_result: dict) -> bool:
    """Whether the server declared the extension (capabilities.extensions[EXT_ID] is an object).
    capabilities.experimental[EXT_ID] is accepted too, for servers on revisions without "extensions"."""
    caps = (init_result or {}).get("capabilities") or {}
    if not isinstance(caps, dict):
        return False
    for key in ("extensions", "experimental"):
        ext = caps.get(key)
        if isinstance(ext, dict) and isinstance(ext.get(EXT_ID), dict):
            return True
    return False


def request_meta(protocol_version: str, client_info: dict) -> dict:
    """params._meta for skills/* requests (the spec requires the request metadata on every request)."""
    return {"io.modelcontextprotocol/protocolVersion": protocol_version or "",
            "io.modelcontextprotocol/clientInfo": dict(client_info or {}),
            "io.modelcontextprotocol/clientCapabilities": {"extensions": {EXT_ID: {}}}}


def server_label(server: str) -> str:
    """Host-assigned server label used in "<server>:<skill>" (as Claude Code: other characters become "_")."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", (server or "").strip()) or "server"


def digest(b: bytes) -> str:
    return "sha256:" + hashlib.sha256(b).hexdigest()


def _rel_ok(rel: str) -> bool:
    parts = rel.split("/")
    return bool(rel) and all(p not in ("", ".", "..") for p in parts) and "\\" not in rel


# ---------------------------------------------------------------- entry validation

def validate_entry(entry, server: str) -> tuple[dict | None, list[str]]:
    """Check one Skill entry. Returns (record, warnings); record is None when the entry must be skipped."""
    if not isinstance(entry, dict):
        return None, ["skipped an entry that is not an object"]
    uri = entry.get("uri")
    m = _URI_RE.match(uri) if isinstance(uri, str) else None
    label = uri if isinstance(uri, str) else "?"
    if not m:
        return None, [f"skipped {label!s:.200}: uri must point to a SKILL.md"]
    skill_path = m.group(2)
    last = skill_path.rsplit("/", 1)[-1]
    try:
        fields = skills_mod.check_frontmatter(entry.get("frontmatter"), strict=False)
    except skills_mod.SkillError as exc:
        return None, [f"skipped {label}: {exc}"]
    if last != fields["name"]:
        return None, [f"skipped {label}: the last path segment {last!r} must equal the skill name {fields['name']!r}"]
    res = entry.get("resources")
    if res == "dynamic":
        return None, [f"skipped {label}: dynamic skills publish no digests, so Kite cannot verify them"]
    if not isinstance(res, list):
        return None, [f"skipped {label}: resources must be a list of files (or \"dynamic\")"]
    root = uri[: -len("SKILL.md")]
    files: dict[str, dict] = {}
    for r in res:
        if not (isinstance(r, dict) and isinstance(r.get("uri"), str) and isinstance(r.get("digest"), str)
                and isinstance(r.get("size"), int) and not isinstance(r.get("size"), bool) and r["size"] >= 0):
            return None, [f"skipped {label}: every resource needs uri, digest and size"]
        if not _DIGEST_RE.match(r["digest"]):
            return None, [f"skipped {label}: bad digest for {r['uri']}"]
        if not r["uri"].startswith(root) or not _rel_ok(r["uri"][len(root):]):
            return None, [f"skipped {label}: resource {r['uri']} is outside the skill directory"]
        if r["uri"] in files:
            return None, [f"skipped {label}: resource {r['uri']} is listed twice"]
        files[r["uri"]] = {"uri": r["uri"], "digest": r["digest"], "size": r["size"]}
    if uri not in files:
        return None, [f"skipped {label}: resources does not list SKILL.md"]
    if len(files) > SPEC_MAX_RESOURCES or sum(f["size"] for f in files.values()) > SPEC_MAX_TOTAL:
        return None, [f"skipped {label}: exceeds the spec limits (512 files / 16 MiB per skill)"]
    cap = max_bytes()
    if files[uri]["size"] > cap:
        return None, [f"skipped {label}: SKILL.md is {files[uri]['size']} bytes, over KITE_MCP_SKILL_MAX_BYTES ({cap})"]
    warnings = [f"{label}: {w}" for w in fields.pop("warnings", [])]
    rec = {**fields, "source": SOURCE, "server": server, "uri": uri, "skill_path": skill_path,
           "frontmatter": dict(entry["frontmatter"]), "resources": files,
           "files": sorted(u[len(root):] for u in files if u != uri),
           "size": files[uri]["size"], "enabled": True}
    if warnings:
        rec["warnings"] = warnings
    return rec, warnings


def build_catalog(entries: list, server: str, label: str | None = None) -> tuple[list[dict], list[str]]:
    """Validate a listing and give every skill its qualified name "<label>:<name>".
    Names colliding within one listing are disambiguated by their full skill path (spec: never drop one)."""
    label = label or server_label(server)
    recs, warns = [], []
    for e in entries or []:
        rec, w = validate_entry(e, server)
        warns += w
        if rec is not None:
            recs.append(rec)
    seen_uri: set[str] = set()
    uniq = []
    for r in recs:
        if r["uri"] in seen_uri:
            warns.append(f"skipped a duplicate entry for {r['uri']}")
            continue
        seen_uri.add(r["uri"])
        uniq.append(r)
    limit = max_per_server()
    if len(uniq) > limit:
        warns.append(f"server lists {len(uniq)} skills; kept the first {limit} (KITE_MCP_SKILLS_MAX_PER_SERVER)")
        uniq = uniq[:limit]
    counts: dict[str, int] = {}
    for r in uniq:
        counts[r["name"]] = counts.get(r["name"], 0) + 1
    for r in uniq:
        short = r["name"] if counts[r["name"]] == 1 else r["skill_path"]
        r["skill_name"] = r["name"]
        r["name"] = f"{label}:{short}"
        r["label"] = label
    return uniq, warns


# ---------------------------------------------------------------- verification

def decode_contents(contents, uri: str) -> bytes:
    """The raw bytes of a resources/read result for uri (text is UTF-8 encoded; blob is base64)."""
    for c in contents or []:
        if not isinstance(c, dict) or c.get("uri") not in (uri, None):
            continue
        if isinstance(c.get("text"), str):
            return c["text"].encode("utf-8")
        if isinstance(c.get("blob"), str):
            try:
                return base64.b64decode(c["blob"], validate=True)
            except ValueError as exc:
                raise SkillLoadError(f"{uri}: invalid base64 blob") from exc
    raise SkillLoadError(f"{uri}: the server returned no content for this resource")


def verify(data: bytes, res: dict) -> str | None:
    """None when data matches the manifest entry; otherwise why not."""
    if len(data) != res["size"]:
        return f"size mismatch ({len(data)} bytes, manifest says {res['size']})"
    if digest(data) != res["digest"]:
        return "digest mismatch"
    return None


def _norm_fm(v):
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, dict):
        return {str(k): _norm_fm(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_norm_fm(x) for x in v]
    return "" if v is None else str(v)


def frontmatter_mismatch(text: str, entry_fm: dict) -> str | None:
    """Compare SKILL.md's frontmatter with the entry's, field by field (spec: any discrepancy fails)."""
    meta, _body = skills_mod.parse_front_matter(text)
    a = {k: _norm_fm(v) for k, v in meta.items()}
    b = {str(k): _norm_fm(v) for k, v in (entry_fm or {}).items()}
    for k in sorted(set(a) | set(b)):
        if a.get(k) != b.get(k):
            return f"frontmatter field {k!r} differs from the listed entry"
    return None


def body_of(text: str) -> str:
    return skills_mod.parse_front_matter(text)[1].strip()


def as_text(data: bytes, uri: str) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SkillLoadError(f"{uri} is a binary file; Kite only passes text files to the model") from exc


# ---------------------------------------------------------------- caches (memory only, never on disk)

_LOCK = threading.Lock()
_LISTINGS: "OrderedDict[str, dict]" = OrderedDict()     # cfg key -> {"at", "expires", "supported", "skills", "warnings"}
_FILES: "OrderedDict[tuple, bytes]" = OrderedDict()      # (cfg key, uri, digest) -> verified bytes
_FILES_BYTES = [0]


def cache_get(key: str) -> dict | None:
    now = time.time()
    with _LOCK:
        hit = _LISTINGS.get(key)
        if hit is None:
            return None
        if now >= hit["expires"]:
            _LISTINGS.pop(key, None)
            return None
        _LISTINGS.move_to_end(key)
        return hit


def cache_put(key: str, *, supported: bool, skills: list, warnings: list, ttl_ms=None) -> dict:
    ttl = ttl_cap()
    if isinstance(ttl_ms, (int, float)) and not isinstance(ttl_ms, bool) and ttl_ms >= 0:
        ttl = min(ttl, ttl_ms / 1000.0)
    now = time.time()
    item = {"at": now, "expires": now + ttl, "supported": supported, "skills": skills, "warnings": warnings}
    with _LOCK:
        _LISTINGS[key] = item
        _LISTINGS.move_to_end(key)
        while len(_LISTINGS) > _CACHE_MAX:
            _LISTINGS.popitem(last=False)
    return item


def invalidate(key: str | None = None):
    """Drop a server's cached listing (all servers when key is None): on reconnect, on list_changed, on settings changes."""
    with _LOCK:
        if key is None:
            _LISTINGS.clear()
        else:
            _LISTINGS.pop(key, None)


def file_get(key: str, uri: str, dig: str) -> bytes | None:
    with _LOCK:
        b = _FILES.get((key, uri, dig))
        if b is not None:
            _FILES.move_to_end((key, uri, dig))
    # the cache is process memory only the host writes to; still re-hash on every access (cheap, spec option 2)
    if b is not None and digest(b) != dig:
        return None
    return b


def file_put(key: str, uri: str, dig: str, data: bytes):
    with _LOCK:
        k = (key, uri, dig)
        if k not in _FILES:
            _FILES[k] = data
            _FILES_BYTES[0] += len(data)
        while _FILES_BYTES[0] > _FILE_CACHE_MAX_BYTES and _FILES:
            _k, old = _FILES.popitem(last=False)
            _FILES_BYTES[0] -= len(old)


def forget_server(key: str):
    """Remove everything cached for one server (used when it is deleted or its skills are turned off)."""
    with _LOCK:
        _LISTINGS.pop(key, None)
        for k in [k for k in _FILES if k[0] == key]:
            _FILES_BYTES[0] -= len(_FILES.pop(k))


def summary(rec: dict) -> dict:
    """API view of an external skill (GET /api/skills)."""
    return {"name": rec["name"], "skill_name": rec.get("skill_name", rec["name"]),
            "description": rec.get("description", ""), "enabled": True, "source": SOURCE,
            "server": rec["server"], "uri": rec["uri"], "read_only": True,
            "files": list(rec.get("files") or []), "size": rec.get("size", 0),
            "license": rec.get("license") or "", "compatibility": rec.get("compatibility") or "",
            "metadata": rec.get("metadata") or {},
            # shown for transparency only: allowed-tools from an MCP server never widens permissions
            "allowed_tools": [], "allowed_tools_ignored": list(rec.get("allowed_tools") or []),
            "warnings": list(rec.get("warnings") or [])}
