"""Skills：解析 SKILL.md（YAML front matter：name / description + 本文）與 .zip。

不依賴 PyYAML（有裝就用，沒有就用內建的簡易解析器）。
"""
from __future__ import annotations

import io
import os
import re
import zipfile

MAX_SKILL_BYTES = 512 * 1024          # 單一 SKILL.md 上限
MAX_ZIP_BYTES = 10 * 1024 * 1024      # 上傳 zip 上限
MAX_UNZIPPED = 30 * 1024 * 1024       # 解壓後總量上限（防 zip bomb）
MAX_EXTRA_FILE = 256 * 1024           # 附帶文字檔單檔上限
TEXT_EXT = {".md", ".txt", ".py", ".js", ".ts", ".json", ".yaml", ".yml",
            ".sh", ".csv", ".html", ".css", ".toml", ".ini", ".sql", ".xml"}

NAME_RE = re.compile(r"^[\w\-. \u4e00-\u9fff]{1,64}$")


class SkillError(ValueError):
    pass


def _simple_yaml(text: str) -> dict:
    """極簡 YAML：key: value、引號字串、| 與 > 多行區塊。"""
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
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        out[key] = val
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


def parse_skill_md(text: str, fallback_name: str = "") -> dict:
    if len(text.encode("utf-8")) > MAX_SKILL_BYTES:
        raise SkillError("SKILL.md is too large (limit 512KB)")
    meta, body = parse_front_matter(text)
    name = str(meta.get("name") or fallback_name or "").strip()
    desc = str(meta.get("description") or "").strip()
    body = body.strip()
    if not name:
        raise SkillError("Missing name (add name: xxx to the front matter)")
    if not NAME_RE.match(name):
        raise SkillError(f"Invalid skill name: {name!r} (max 64 characters; letters, digits, -_. and spaces only)")
    if not desc:
        # 沒寫 description 就拿本文第一段
        first = next((p.strip() for p in body.split("\n\n") if p.strip()), "")
        desc = re.sub(r"^#+\s*", "", first)[:300]
    if not body:
        raise SkillError("SKILL.md has an empty body")
    return {"name": name, "description": desc[:1024], "body": body,
            "files": {}}


def parse_zip(data: bytes) -> list[dict]:
    """zip 內可有一或多個含 SKILL.md 的資料夾；同資料夾的文字檔一起收進 files。"""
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
        sk = parse_skill_md(text, fallback_name=os.path.basename(d) or "skill")
        for i in infos:
            if i is md_info or not i.filename.startswith(prefix):
                continue
            rel = i.filename[len(prefix):]
            # 屬於更深層的另一個 skill 就跳過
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


def parse_upload(filename: str, data: bytes) -> list[dict]:
    fn = (filename or "").lower()
    if fn.endswith(".zip"):
        return parse_zip(data)
    if fn.endswith(".md") or fn.endswith(".markdown") or fn.endswith(".txt"):
        base = os.path.splitext(os.path.basename(filename))[0]
        if base.upper() == "SKILL":
            base = ""
        return [parse_skill_md(data.decode("utf-8", "replace"), fallback_name=base)]
    raise SkillError("Only .md or .zip files are accepted")


def load_folder(root: str) -> list[dict]:
    """讀取資料夾：root/<name>/SKILL.md（含附帶文字檔）或 root/<name>.md。"""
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
                    sk = parse_skill_md(f.read(), fallback_name=entry)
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
                    out.append(parse_skill_md(f.read(), fallback_name=entry[:-3]))
        except (SkillError, OSError) as exc:
            print(f"⚠️ 略過 skill {full}：{exc}")
    return out
