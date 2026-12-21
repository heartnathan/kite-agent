"""Skills: parse SKILL.md (YAML frontmatter + Markdown body) and .zip uploads.

Follows the Agent Skills specification (https://agentskills.io/specification):

  name           required. 1-64 chars: lowercase a-z, 0-9 and hyphens; no leading / trailing hyphen,
                 no consecutive hyphens; must match the skill's directory name.
  description    required. 1-1024 chars.
  license        optional. License name or reference to a bundled license file.
  compatibility  optional. Max 500 chars (intended product, system packages, network access...).
  metadata       optional. Map of string keys to string values.
  allowed-tools  optional (experimental). Space-delimited list of pre-approved tools.

New skills (created or uploaded) must follow these rules (strict=True). Skills that already exist on disk
are loaded leniently (strict=False): violations become warnings so older skills keep working.

Does not require PyYAML (used when installed; otherwise a small built-in parser).
"""
from __future__ import annotations

import io
import os
import re
import zipfile

MAX_SKILL_BYTES = 512 * 1024          # max size of one SKILL.md
MAX_ZIP_BYTES = 10 * 1024 * 1024      # max uploaded zip size
MAX_UNZIPPED = 30 * 1024 * 1024       # max total extracted size (zip bomb guard)
MAX_EXTRA_FILE = 256 * 1024           # max size of one bundled text file
TEXT_EXT = {".md", ".txt", ".py", ".js", ".ts", ".json", ".yaml", ".yml",
            ".sh", ".csv", ".html", ".css", ".toml", ".ini", ".sql", ".xml"}

MAX_NAME = 64
MAX_DESCRIPTION = 1024
MAX_COMPATIBILITY = 500
# Agent Skills name: lowercase letters, digits, hyphens; no leading/trailing/consecutive hyphen.
SPEC_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
# Names accepted for skills that already exist (pre-spec Kite rule); still safe as a folder / URI segment.
LEGACY_NAME_RE = re.compile(r"^[\w\-. \u4e00-\u9fff]{1,64}$")
NAME_RE = LEGACY_NAME_RE              # backward-compatible alias
# Optional fields kept on the skill dict (frontmatter key -> dict key)
OPTIONAL_FIELDS = {"license": "license", "compatibility": "compatibility",
                   "metadata": "metadata", "allowed-tools": "allowed_tools"}


class SkillError(ValueError):
    pass


def name_problem(name: str) -> str:
    """Why name breaks the Agent Skills naming rule ("" = valid)."""
    if not name:
        return "name is required"
    if len(name) > MAX_NAME:
        return f"name must be at most {MAX_NAME} characters"
    if name != name.lower():
        return "name must be lowercase"
    if name.startswith("-") or name.endswith("-"):
        return "name must not start or end with a hyphen"
    if "--" in name:
        return "name must not contain consecutive hyphens"
    if not SPEC_NAME_RE.match(name):
        return "name may only contain lowercase letters a-z, digits 0-9 and hyphens"
    return ""


def valid_name(name: str) -> bool:
    return not name_problem(name)


def _scalar(val: str):
    val = val.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
        if val[0] == '"' and "\\" in val:
            # YAML double-quoted escapes (\" \n \uXXXX ...) are the JSON ones; keep the raw text if it is not valid JSON
            try:
                import json
                out = json.loads(val)
                if isinstance(out, str):
                    return out
            except ValueError:
                pass
        return val[1:-1]
    return val


def _simple_yaml(text: str) -> dict:
    """Minimal YAML: key: value, quoted strings, | and > blocks, one level of nested map or list."""
    out: dict = {}
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        m = re.match(r"^([A-Za-z_][\w\-]*)\s*:\s*(.*)$", line)
        if not m:
            i += 1
            continue
        key, val = m.group(1), m.group(2).strip()
        if val in ("|", ">", "|-", ">-", "|+", ">+"):
            block = []
            i += 1
            while i < len(lines) and (lines[i].startswith((" ", "\t")) or not lines[i].strip()):
                block.append(lines[i].strip())
                i += 1
            out[key] = ("\n" if val.startswith("|") else " ").join(block).strip()
            continue
        if val == "":
            # nested map (  k: v) or list (  - item)
            j = i + 1
            nested: dict | list | None = None
            while j < len(lines) and (lines[j].startswith((" ", "\t")) or not lines[j].strip()):
                sub = lines[j].strip()
                j += 1
                if not sub or sub.startswith("#"):
                    continue
                if sub.startswith("- "):
                    nested = nested if isinstance(nested, list) else []
                    nested.append(_scalar(sub[2:]))
                    continue
                sm = re.match(r"^([^:]+?)\s*:\s*(.*)$", sub)
                if sm:
                    nested = nested if isinstance(nested, dict) else {}
                    nested[_scalar(sm.group(1))] = _scalar(sm.group(2))
            out[key] = "" if nested is None else nested
            i = j
            continue
        out[key] = _scalar(val)
        i += 1
    return out


def parse_front_matter(text: str) -> tuple[dict, str]:
    text = text.lstrip("\ufeff")
    m = re.match(r"^---\s*\n(.*?)\n---\s*(?:\n|$)(.*)$", text, re.S)
    if not m:
        return {}, text
    raw, body = m.group(1), m.group(2)
    meta = None
    try:
        import yaml  # type: ignore
        meta = yaml.safe_load(raw)
    except Exception:
        meta = None
    if not isinstance(meta, dict):
        meta = _simple_yaml(raw)
    return {str(k): ("" if v is None else v) for k, v in meta.items()}, body


def _norm_metadata(val, problems: list[str]) -> dict:
    if val in ("", None):
        return {}
    if not isinstance(val, dict):
        problems.append("metadata must be a map of string keys to string values")
        return {}
    out = {}
    for k, v in val.items():
        if isinstance(v, (dict, list)):
            problems.append(f"metadata value for {k!r} must be a string")
            continue
        out[str(k)] = "" if v is None else (str(v).lower() if isinstance(v, bool) else str(v))
    return out


def _norm_allowed_tools(val, problems: list[str]) -> list[str]:
    if val in ("", None):
        return []
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str):
        return val.split()
    problems.append("allowed-tools must be a space-delimited string")
    return []


def parse_skill_md(text: str, fallback_name: str = "", *, strict: bool = True,
                   dir_name: str | None = None) -> dict:
    """Parse one SKILL.md.

    strict=True (creating / uploading a skill): any rule violation raises SkillError.
    strict=False (loading an existing skill): violations are collected in the result's "warnings"
    and the skill is still returned, as long as it has a usable name and a body.
    dir_name: the directory the SKILL.md lives in; the name must match it.
    """
    if len(text.encode("utf-8")) > MAX_SKILL_BYTES:
        raise SkillError("SKILL.md is too large (limit 512KB)")
    meta, body = parse_front_matter(text)
    name = str(meta.get("name") or fallback_name or "").strip()
    desc = meta.get("description")
    desc = "" if desc is None else str(desc).strip()
    body = body.strip()
    problems: list[str] = []
    if not name:
        raise SkillError("Missing name (add name: my-skill to the frontmatter)")
    np = name_problem(name)
    if np:
        if strict or not LEGACY_NAME_RE.match(name):
            raise SkillError(f"Invalid skill name {name!r}: {np}")
        problems.append(f"name {name!r}: {np}")
    if dir_name and dir_name != name:
        problems.append(f"name {name!r} does not match its directory name {dir_name!r}")
    if not desc:
        problems.append("description is required")
        if not strict:
            # Older skills without a description: use the first paragraph of the body.
            first = next((p.strip() for p in body.split("\n\n") if p.strip()), "")
            desc = re.sub(r"^#+\s*", "", first)[:300]
    elif len(desc) > MAX_DESCRIPTION:
        problems.append(f"description must be at most {MAX_DESCRIPTION} characters")
        desc = desc[:MAX_DESCRIPTION]
    lic = meta.get("license")
    lic = "" if lic in (None, "") else str(lic).strip()
    compat = meta.get("compatibility")
    compat = "" if compat in (None, "") else str(compat).strip()
    if len(compat) > MAX_COMPATIBILITY:
        problems.append(f"compatibility must be at most {MAX_COMPATIBILITY} characters")
        compat = compat[:MAX_COMPATIBILITY]
    metadata = _norm_metadata(meta.get("metadata"), problems)
    allowed = _norm_allowed_tools(meta.get("allowed-tools"), problems)
    if not body:
        raise SkillError("SKILL.md has an empty body")
    if problems and strict:
        raise SkillError("Invalid SKILL.md: " + "; ".join(problems))
    sk = {"name": name, "description": desc, "body": body, "files": {},
          "license": lic, "compatibility": compat, "metadata": metadata, "allowed_tools": allowed}
    if problems:
        sk["warnings"] = problems
    return sk


def check_frontmatter(fm: dict, *, strict: bool = False, dir_name: str | None = None) -> dict:
    """Validate a frontmatter object on its own (no SKILL.md text), e.g. a Skill entry served by an MCP server.

    Uses the same Agent Skills rules as parse_skill_md, but the name rule is never relaxed to the legacy
    Kite rule and a missing description cannot fall back to the body (there is none here). Problems that make
    the skill unusable (missing / invalid name, missing description) raise SkillError; the rest become
    "warnings" in non-strict mode (strict=True raises on any problem). Returns the normalized skill fields
    (name, description, license, compatibility, metadata, allowed_tools, warnings) without a body.
    """
    if not isinstance(fm, dict):
        raise SkillError("frontmatter must be an object")
    name = fm.get("name")
    name = "" if name is None else str(name).strip()
    np = name_problem(name)
    if np:
        raise SkillError(f"Invalid skill name {name!r}: {np}")
    desc = fm.get("description")
    desc = "" if desc is None or isinstance(desc, (dict, list)) else str(desc).strip()
    if not desc:
        raise SkillError("description is required")
    problems: list[str] = []
    if dir_name is not None and dir_name != name:
        problems.append(f"name {name!r} does not match its directory name {dir_name!r}")
    if len(desc) > MAX_DESCRIPTION:
        problems.append(f"description must be at most {MAX_DESCRIPTION} characters")
        desc = desc[:MAX_DESCRIPTION]
    lic = fm.get("license")
    lic = "" if lic in (None, "") or isinstance(lic, (dict, list)) else str(lic).strip()
    compat = fm.get("compatibility")
    compat = "" if compat in (None, "") or isinstance(compat, (dict, list)) else str(compat).strip()
    if len(compat) > MAX_COMPATIBILITY:
        problems.append(f"compatibility must be at most {MAX_COMPATIBILITY} characters")
        compat = compat[:MAX_COMPATIBILITY]
    metadata = _norm_metadata(fm.get("metadata"), problems)
    allowed = _norm_allowed_tools(fm.get("allowed-tools"), problems)
    if problems and strict:
        raise SkillError("Invalid frontmatter: " + "; ".join(problems))
    out = {"name": name, "description": desc, "license": lic, "compatibility": compat,
           "metadata": metadata, "allowed_tools": allowed}
    if problems:
        out["warnings"] = problems
    return out


def frontmatter(sk: dict) -> dict:
    """The spec frontmatter of a parsed / stored skill (optional fields only when set)."""
    fm: dict = {"name": sk.get("name") or "", "description": sk.get("description") or ""}
    if sk.get("license"):
        fm["license"] = sk["license"]
    if sk.get("compatibility"):
        fm["compatibility"] = sk["compatibility"]
    if sk.get("metadata"):
        fm["metadata"] = {str(k): str(v) for k, v in sk["metadata"].items()}
    tools = sk.get("allowed_tools")
    if isinstance(tools, str):
        tools = tools.split()
    if tools:
        fm["allowed-tools"] = " ".join(tools)
    return fm


def extra_fields(sk: dict) -> dict:
    """The optional spec fields of a skill dict, in storage form (dict keys, defaults filled)."""
    tools = sk.get("allowed_tools") or []
    if isinstance(tools, str):
        tools = tools.split()
    return {"license": str(sk.get("license") or ""), "compatibility": str(sk.get("compatibility") or ""),
            "metadata": {str(k): str(v) for k, v in (sk.get("metadata") or {}).items()}
            if isinstance(sk.get("metadata"), dict) else {},
            "allowed_tools": [str(t) for t in tools]}


def parse_zip(data: bytes, *, strict: bool = True) -> list[dict]:
    """The zip may hold one or more folders containing SKILL.md; text files in the same folder go into files."""
    if len(data) > MAX_ZIP_BYTES:
        raise SkillError("zip is too large (limit 10MB)")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise SkillError(f"Not a valid zip: {exc}") from exc
    infos = [i for i in zf.infolist() if not i.is_dir()
             and "__MACOSX" not in i.filename]
    if sum(i.file_size for i in infos) > MAX_UNZIPPED:
        raise SkillError("zip is too large when extracted")
    skill_dirs = sorted({os.path.dirname(i.filename) for i in infos
                         if os.path.basename(i.filename).upper() == "SKILL.MD"},
                        key=lambda d: (len(d), d))
    if not skill_dirs:
        raise SkillError("No SKILL.md found in the zip")
    out = []
    for d in skill_dirs:
        prefix = (d + "/") if d else ""
        md_info = next(x for x in infos if os.path.dirname(x.filename) == d
                       and os.path.basename(x.filename).upper() == "SKILL.MD")
        text = zf.read(md_info).decode("utf-8", "replace")
        base = os.path.basename(d)
        sk = parse_skill_md(text, fallback_name=base or "skill", strict=strict)
        if base and base != sk["name"]:
            # Kite stores the skill under its name (that becomes its directory), so a differently named
            # folder inside the archive is only packaging: note it instead of rejecting the upload.
            sk.setdefault("warnings", []).append(
                f"name {sk['name']!r} does not match its folder name {base!r} in the zip (stored as {sk['name']!r})")
        for i in infos:
            if i is md_info or not i.filename.startswith(prefix):
                continue
            rel = i.filename[len(prefix):]
            # skip files that belong to a deeper skill folder
            if any(o != d and o.startswith(prefix) and i.filename.startswith(o + "/")
                   for o in skill_dirs):
                continue
            if os.path.splitext(rel)[1].lower() not in TEXT_EXT or i.file_size > MAX_EXTRA_FILE:
                continue
            if ".." in rel.split("/"):
                continue
            sk["files"][rel] = zf.read(i).decode("utf-8", "replace")
        out.append(sk)
    return out


def parse_upload(filename: str, data: bytes, *, strict: bool = True) -> list[dict]:
    fn = (filename or "").lower()
    if fn.endswith(".zip"):
        return parse_zip(data, strict=strict)
    if fn.endswith(".md") or fn.endswith(".markdown") or fn.endswith(".txt"):
        base = os.path.splitext(os.path.basename(filename))[0]
        if base.upper() == "SKILL":
            base = ""
        return [parse_skill_md(data.decode("utf-8", "replace"), fallback_name=base, strict=strict)]
    raise SkillError("Only .md or .zip files are accepted")


def load_folder(root: str) -> list[dict]:
    """Read a folder: root/<name>/SKILL.md (plus bundled text files) or root/<name>.md.
    Existing skills load leniently: rule violations are printed as warnings, not rejected."""
    out: list[dict] = []
    if not root or not os.path.isdir(root):
        return out
    for entry in sorted(os.listdir(root)):
        full = os.path.join(root, entry)
        try:
            if os.path.isdir(full):
                md = next((os.path.join(full, f) for f in os.listdir(full)
                           if f.upper() == "SKILL.MD"), None)
                if not md:
                    continue
                with open(md, encoding="utf-8", errors="replace") as f:
                    sk = parse_skill_md(f.read(), fallback_name=entry, strict=False, dir_name=entry)
                for dp, _dn, fns in os.walk(full):
                    for fn in fns:
                        p = os.path.join(dp, fn)
                        rel = os.path.relpath(p, full).replace(os.sep, "/")
                        if p == md or os.path.splitext(fn)[1].lower() not in TEXT_EXT:
                            continue
                        if os.path.getsize(p) > MAX_EXTRA_FILE:
                            continue
                        with open(p, encoding="utf-8", errors="replace") as f:
                            sk["files"][rel] = f.read()
                out.append(sk)
            elif entry.lower().endswith(".md") and entry.upper() != "README.MD":
                with open(full, encoding="utf-8", errors="replace") as f:
                    sk = parse_skill_md(f.read(), fallback_name=entry[:-3], strict=False)
                out.append(sk)
            else:
                continue
            for w in sk.get("warnings") or []:
                print(f"⚠️ Skill {full}: {w} (loaded anyway; fix it to follow the Agent Skills spec)")
        except (SkillError, OSError) as exc:
            print(f"⚠️ Skipping skill {full}: {exc}")
    return out
