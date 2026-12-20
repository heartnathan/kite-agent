"""MCP Skills extension (io.modelcontextprotocol/skills, Beta) for /mcp/hub.

Spec: https://github.com/modelcontextprotocol/ext-skills/blob/main/specification/beta/skills.mdx

Each enabled Kite skill is served as skill://<name>/SKILL.md plus its supporting files.
SKILL.md is rebuilt from the stored fields (name / description and the optional Agent Skills
fields license / compatibility / metadata / allowed-tools) and body, so the frontmatter in
the entry is always identical to the file content.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re

import skills as skills_mod

EXT_ID = "io.modelcontextprotocol/skills"
PAGE_SIZE = 50
TTL_MS = 60_000
MAX_RESOURCES = 512
MAX_TOTAL = 16 * 1024 * 1024
# Agent Skills naming rule: lowercase letters, digits, hyphens; no leading/trailing/double hyphen; max 64.
AGENT_NAME_RE = re.compile(r"^(?=.{1,64}$)[a-z0-9]+(?:-[a-z0-9]+)*$")

MIME = {".md": "text/markdown", ".txt": "text/plain", ".py": "text/x-python", ".js": "text/javascript",
        ".ts": "text/x-typescript", ".json": "application/json", ".yaml": "application/yaml",
        ".yml": "application/yaml", ".sh": "text/x-shellscript", ".csv": "text/csv",
        ".html": "text/html", ".css": "text/css", ".toml": "application/toml", ".ini": "text/plain",
        ".sql": "application/sql", ".xml": "application/xml"}


class SkillsError(Exception):
    """Maps to JSON-RPC -32602 (Invalid params)."""


def enabled() -> bool:
    return os.environ.get("KITE_HUB_SKILLS", "on").strip().lower() not in ("0", "off", "false", "no")


def _yaml_str(s: str) -> str:
    # A JSON string is a valid YAML double-quoted scalar.
    return json.dumps(s, ensure_ascii=False)


def skill_md(sk: dict) -> str:
    fm = skills_mod.frontmatter(sk)
    lines = ["---"]
    for k, v in fm.items():
        if isinstance(v, dict):
            lines.append(f"{k}:")
            lines += [f"  {_yaml_str(mk)}: {_yaml_str(mv)}" for mk, mv in v.items()]
        else:
            lines.append(f"{k}: {_yaml_str(v)}")
    lines.append("---")
    return "\n".join(lines) + f"\n\n{(sk.get('body') or '').strip()}\n"


def _digest(b: bytes) -> str:
    return "sha256:" + hashlib.sha256(b).hexdigest()


def _mime(path: str) -> str:
    return MIME.get(os.path.splitext(path)[1].lower(), "text/plain")


def _safe_rel(rel: str) -> bool:
    parts = rel.split("/")
    return bool(rel) and not rel.startswith("/") and all(p not in ("", ".", "..") for p in parts) \
        and rel.upper() != "SKILL.MD"


class SkillCatalog:
    """Snapshot of servable skills, built per request from folder skills + enabled DB skills."""

    def __init__(self, folder_skills: list[dict], db_skills: list[dict]):
        merged: dict[str, dict] = {}
        for s in folder_skills or []:
            merged[s["name"]] = s
        for s in db_skills or []:
            if s.get("enabled", True):
                merged[s["name"]] = s
            else:
                merged.pop(s["name"], None)
        self.skills: dict[str, dict] = {}      # name -> {"entry", "files": {uri: bytes}}
        self.skipped: list[str] = []
        for name in sorted(merged):
            sk = merged[name]
            desc = (sk.get("description") or "").strip()
            if not AGENT_NAME_RE.match(name) or not desc or len(desc) > skills_mod.MAX_DESCRIPTION:
                self.skipped.append(name)
                continue
            files = {f"skill://{name}/SKILL.md": skill_md(sk).encode("utf-8")}
            for rel, text in sorted((sk.get("files") or {}).items()):
                if _safe_rel(rel):
                    files[f"skill://{name}/{rel}"] = (text or "").encode("utf-8")
            if len(files) > MAX_RESOURCES or sum(len(b) for b in files.values()) > MAX_TOTAL:
                self.skipped.append(name)
                continue
            entry = {
                "uri": f"skill://{name}/SKILL.md",
                "frontmatter": skills_mod.frontmatter(sk),
                "resources": [{"uri": u, "digest": _digest(b), "size": len(b)} for u, b in files.items()],
            }
            self.skills[name] = {"entry": entry, "files": files}

    # ---- skills/* ----
    def list(self, cursor: str | None) -> dict:
        names = list(self.skills)
        start = 0
        if cursor:
            try:
                start = int(base64.urlsafe_b64decode(cursor.encode()).decode())
            except (ValueError, UnicodeDecodeError):
                raise SkillsError("Invalid cursor")
        page = names[start:start + PAGE_SIZE]
        res = {"resultType": "complete", "skills": [self.skills[n]["entry"] for n in page],
               "ttlMs": TTL_MS, "cacheScope": "private"}
        if start + PAGE_SIZE < len(names):
            res["nextCursor"] = base64.urlsafe_b64encode(str(start + PAGE_SIZE).encode()).decode()
        return res

    def get(self, uri: str) -> dict:
        m = re.match(r"^skill://([^/]+)/SKILL\.md$", uri or "")
        if not m or m.group(1) not in self.skills:
            raise SkillsError(f"No skill is served at {uri}")
        return {"resultType": "complete", "skill": self.skills[m.group(1)]["entry"],
                "ttlMs": TTL_MS, "cacheScope": "private"}

    # ---- resources/* ----
    def _find_file(self, uri: str) -> bytes | None:
        m = re.match(r"^skill://([^/]+)/(.+)$", uri or "")
        if not m or m.group(1) not in self.skills:
            return None
        return self.skills[m.group(1)]["files"].get(uri)

    def resources(self) -> list[dict]:
        out = []
        for name, s in self.skills.items():
            for uri, b in s["files"].items():
                r = {"uri": uri, "name": uri.rsplit("/", 1)[1], "mimeType": _mime(uri), "size": len(b)}
                if uri.endswith("/SKILL.md"):
                    r["name"] = name
                    r["description"] = s["entry"]["frontmatter"]["description"]
                out.append(r)
        return out

    def read(self, uri: str) -> dict:
        b = self._find_file(uri)
        if b is None:
            raise SkillsError(f"Resource not found: {uri}")
        return {"contents": [{"uri": uri, "mimeType": _mime(uri), "text": b.decode("utf-8")}]}

    def read_dir(self, uri: str, cursor: str | None = None) -> dict:
        uri = (uri or "").rstrip("/")
        m = re.match(r"^skill://([^/]+)(?:/(.*))?$", uri)
        if not m or m.group(1) not in self.skills:
            raise SkillsError(f"{uri} is not a directory resource")
        prefix = uri + "/"
        files = self.skills[m.group(1)]["files"]
        if uri in files:
            raise SkillsError(f"{uri} is not a directory resource")
        kids: dict[str, dict] = {}
        for f, b in files.items():
            if not f.startswith(prefix):
                continue
            head, _, rest = f[len(prefix):].partition("/")
            if rest:
                kids.setdefault(head, {"uri": prefix + head, "name": head, "mimeType": "inode/directory"})
            else:
                kids[head] = {"uri": f, "name": head, "mimeType": _mime(f), "size": len(b)}
        if not kids:
            raise SkillsError(f"{uri} is not a directory resource")
        return {"resultType": "complete", "resources": [kids[k] for k in sorted(kids)],
                "ttlMs": TTL_MS, "cacheScope": "private"}
