"""工作區檔案系統：伺服器模式把工作區檔案存在資料庫（files / file_chunks 資料表）。

兩種後端，介面相同（都吃「絕對路徑」，跟 os / os.path 的語意一樣）：
  - DiskFS：直接用 os / shutil（瀏覽器模式、單元測試）。行為與改版前完全相同。
  - DBFS：伺服器模式（DATABASE_URL = Turso，或 KITE_LOCAL_DB=1）。工作區根目錄是一個「虛擬路徑」
    DB_ROOT（不存在於磁碟），檔案直接在資料庫讀寫，完全不碰伺服器硬碟。

只有一定要真實檔案系統的地方（run_shell / run_python 等子行程）才用暫存目錄：
CacheMirror 在呼叫前把資料庫內容同步到暫存目錄（KITE_CACHE_DIR，預設 系統暫存目錄/kite-cache），
呼叫結束後把新增 / 修改 / 刪除寫回資料庫。暫存目錄隨時可以整個刪掉。

資料表：
  files(path PK, parent, is_dir, size, mtime, sha256, blob_id, chunks, created_at, updated_at)
      path = 工作區相對路徑（posix，不含開頭 /），與磁碟版路徑配置完全相同（chats/…、projects/…）。
  file_chunks(blob_id, seq, data)
      內容切塊存放（預設每塊 1 MiB）。理由：libSQL 伺服器（sqld）預設單列上限 5 MB
      （libsql-server/src/connection/config.rs default_max_row_size = mb(5)），單一回應上限 10 MB
      （libsql-server/src/main.rs SQLD_MAX_RESPONSE_SIZE 預設 10MB），而且 HTTP 傳輸時 blob 以 base64
      編碼（約 4/3 倍）。每次只讀寫一塊，所以不受這些上限影響。
      寫入順序：先寫新 blob 的所有塊 → 再更新 files 列指向新 blob → 最後刪舊 blob，
      讀取中途被覆寫時會重讀（不會讀到一半新一半舊）。
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import posixpath
import shutil
import stat as _stat
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone

# 資料庫工作區的虛擬根目錄（刻意選一個不存在、也不該被建立的路徑：漏改的磁碟操作會直接失敗而不是悄悄寫到硬碟）
DB_ROOT = "/.kite-db/agent_workspace"
CHUNK_BYTES = max(1024, int(float(os.environ.get("KITE_DB_CHUNK_KB", "1024") or 1024) * 1024))
DB_FILE_MAX_BYTES = int(float(os.environ.get("KITE_DB_FILE_MAX_MB", "200") or 200) * 1024 * 1024)
# 同步到資料庫時略過的暫存名稱（與 tools.HIDDEN_NAMES / .kite_save_ 一致）
_SKIP_NAMES = (".kite_tmp",)

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY,
    parent TEXT NOT NULL DEFAULT '',
    is_dir INTEGER NOT NULL DEFAULT 0,
    size INTEGER NOT NULL DEFAULT 0,
    mtime REAL NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL DEFAULT '',
    blob_id TEXT NOT NULL DEFAULT '',
    chunks INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_files_parent ON files(parent);
CREATE INDEX IF NOT EXISTS idx_files_blob ON files(blob_id);
CREATE TABLE IF NOT EXISTS file_chunks (
    blob_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    data BLOB NOT NULL,
    PRIMARY KEY (blob_id, seq)
)
"""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _skip_name(name: str) -> bool:
    return name in _SKIP_NAMES or name.startswith(".kite_save_")


class FileTooLarge(OSError):
    pass


# ---------------------------------------------------------------- 磁碟後端

class DiskFS:
    """直接對應 os / os.path / shutil（行為與改版前相同）。"""
    is_db = False

    exists = staticmethod(os.path.exists)
    lexists = staticmethod(os.path.lexists)
    isfile = staticmethod(os.path.isfile)
    isdir = staticmethod(os.path.isdir)
    islink = staticmethod(os.path.islink)
    getsize = staticmethod(os.path.getsize)
    stat = staticmethod(os.stat)
    listdir = staticmethod(os.listdir)
    walk = staticmethod(os.walk)
    remove = staticmethod(os.remove)
    rename = staticmethod(os.rename)
    rmtree = staticmethod(shutil.rmtree)

    @staticmethod
    def makedirs(p, exist_ok=True):
        os.makedirs(p, exist_ok=exist_ok)

    @staticmethod
    def read_bytes(p, limit: int | None = None) -> bytes:
        with open(p, "rb") as f:
            return f.read() if limit is None else f.read(limit)


DISK = DiskFS()


# ---------------------------------------------------------------- 資料庫後端

class _Stat:
    __slots__ = ("st_size", "st_mtime", "st_mtime_ns", "st_mode")

    def __init__(self, row):
        self.st_size = int(row.get("size") or 0)
        self.st_mtime = float(row.get("mtime") or 0)
        self.st_mtime_ns = int(round(self.st_mtime * 1e9))
        self.st_mode = (_stat.S_IFDIR | 0o755) if row.get("is_dir") else (_stat.S_IFREG | 0o644)


def _err(code, p):
    return OSError(code, os.strerror(code), p) if code not in (errno.ENOENT, errno.EEXIST, errno.EISDIR, errno.ENOTDIR) \
        else {errno.ENOENT: FileNotFoundError, errno.EEXIST: FileExistsError,
              errno.EISDIR: IsADirectoryError, errno.ENOTDIR: NotADirectoryError}[code](code, os.strerror(code), p)


def _range(rel: str) -> tuple[str, str]:
    """rel 的所有子孫路徑範圍：path >= lo AND path < hi（'0' 是 '/' 的下一個字元）。"""
    return rel + "/", rel + "0"


class DBFS:
    """工作區存在資料庫。路徑一律是 root 底下的絕對路徑（與磁碟版相同的字串），內部轉成相對路徑。"""
    is_db = True

    def __init__(self, db, root: str = DB_ROOT, cache_dir: str | None = None):
        self.db = db
        self.root = os.path.realpath(root)
        self._cache_dir = cache_dir
        self._mirror = None
        self._mlock = threading.Lock()
        self._wlock = threading.RLock()     # 本行程內的寫入互斥（同一路徑的讀改寫）

    # ---------- 路徑 ----------
    def rel(self, p: str) -> str:
        p = os.path.realpath(p) if not str(p).startswith(self.root) else os.path.normpath(p)
        if p == self.root:
            return ""
        if not p.startswith(self.root + os.sep):
            raise PermissionError("Path is outside the workspace")
        return p[len(self.root) + 1:].replace(os.sep, "/")

    def abs(self, rel: str) -> str:
        return os.path.join(self.root, *rel.split("/")) if rel else self.root

    # ---------- 中繼資料 ----------
    def row(self, p) -> dict | None:
        rel = self.rel(p)
        if rel == "":
            return {"path": "", "is_dir": 1, "size": 0, "mtime": 0.0, "sha256": "", "blob_id": "", "chunks": 0}
        rows = self.db.query("SELECT path, is_dir, size, mtime, sha256, blob_id, chunks FROM files WHERE path = ?", (rel,))
        return rows[0] if rows else None

    def rows_under(self, p, include_self: bool = False) -> list[dict]:
        """p 底下所有列（依 path 排序）。"""
        rel = self.rel(p)
        cols = "path, parent, is_dir, size, mtime, sha256, blob_id, chunks"
        if rel == "":
            return self.db.query(f"SELECT {cols} FROM files ORDER BY path")
        lo, hi = _range(rel)
        sql = f"SELECT {cols} FROM files WHERE (path >= ? AND path < ?)" + (" OR path = ?" if include_self else "")
        return self.db.query(sql + " ORDER BY path", (lo, hi, rel) if include_self else (lo, hi))

    def children(self, p) -> list[dict]:
        rel = self.rel(p)
        return self.db.query("SELECT path, is_dir, size, mtime, sha256 FROM files WHERE parent = ? AND path != '' "
                             "ORDER BY path", (rel,))

    def exists(self, p) -> bool:
        try:
            return self.row(p) is not None
        except PermissionError:
            return False

    lexists = exists

    def isfile(self, p) -> bool:
        try:
            r = self.row(p)
        except PermissionError:
            return False
        return bool(r) and not r["is_dir"]

    def isdir(self, p) -> bool:
        try:
            r = self.row(p)
        except PermissionError:
            return False
        return bool(r) and bool(r["is_dir"])

    @staticmethod
    def islink(p) -> bool:
        return False

    def stat(self, p) -> _Stat:
        r = self.row(p)
        if r is None:
            raise _err(errno.ENOENT, p)
        return _Stat(r)

    def getsize(self, p) -> int:
        return self.stat(p).st_size

    def listdir(self, p) -> list[str]:
        r = self.row(p)
        if r is None:
            raise _err(errno.ENOENT, p)
        if not r["is_dir"]:
            raise _err(errno.ENOTDIR, p)
        return [posixpath.basename(c["path"]) for c in self.children(p)]

    def entries(self, p) -> list[dict]:
        """一層的項目：[{name, is_dir, size, mtime}]（一次查詢，給列表用）。"""
        return [{"name": posixpath.basename(c["path"]), "is_dir": bool(c["is_dir"]), "size": int(c["size"] or 0),
                 "mtime": float(c["mtime"] or 0)} for c in self.children(p)]

    def walk(self, top):
        """os.walk 的資料庫版（由上而下；呼叫端可修改 dirnames 來略過子資料夾）。一次查詢取得整棵樹。"""
        r = self.row(top)
        if r is None or not r["is_dir"]:
            return
        base = self.rel(top)
        kids: dict[str, list[dict]] = {}
        for row in self.rows_under(top):
            kids.setdefault(row["parent"], []).append(row)

        def _walk(rel, absp):
            items = kids.get(rel, [])
            dns = [posixpath.basename(x["path"]) for x in items if x["is_dir"]]
            fns = [posixpath.basename(x["path"]) for x in items if not x["is_dir"]]
            yield absp, dns, fns
            for d in list(dns):
                sub = f"{rel}/{d}" if rel else d
                yield from _walk(sub, os.path.join(absp, d))
        yield from _walk(base, self.abs(base))

    # ---------- 寫入 ----------
    def _touch(self, *rels: str):
        """更新資料夾的 mtime（跟磁碟一樣：資料夾裡新增 / 刪除 / 改名項目時才變）。"""
        now = time.time()
        for r in {x for x in rels if x}:
            self.db.execute("UPDATE files SET mtime = ? WHERE path = ? AND is_dir = 1", (now, r))

    def _ensure_parents(self, rel: str):
        """建立 rel 的所有上層資料夾列（已存在的略過；中途是檔案 → NotADirectoryError）。"""
        parts = rel.split("/")[:-1]
        if not parts:
            return
        anc = ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]
        have = {x["path"]: x for x in self.db.query(
            "SELECT path, is_dir FROM files WHERE path IN (%s)" % ",".join("?" * len(anc)), tuple(anc))}
        now, ts = time.time(), _now()
        for a in anc:
            h = have.get(a)
            if h is None:
                self.db.execute("INSERT OR IGNORE INTO files (path, parent, is_dir, size, mtime, created_at, updated_at) "
                                "VALUES (?, ?, 1, 0, ?, ?, ?)", (a, posixpath.dirname(a), now, ts, ts))
                self._touch(posixpath.dirname(a))
            elif not h["is_dir"]:
                raise _err(errno.ENOTDIR, self.abs(a))

    def makedirs(self, p, exist_ok=True):
        rel = self.rel(p)
        if rel == "":
            return
        r = self.row(p)
        if r is not None:
            if not r["is_dir"]:
                raise _err(errno.EEXIST, p)
            if not exist_ok:
                raise _err(errno.EEXIST, p)
            return
        self._ensure_parents(rel)
        now, ts = time.time(), _now()
        self.db.execute("INSERT OR IGNORE INTO files (path, parent, is_dir, size, mtime, created_at, updated_at) "
                        "VALUES (?, ?, 1, 0, ?, ?, ?)", (rel, posixpath.dirname(rel), now, ts, ts))
        self._touch(posixpath.dirname(rel))

    def _parent_ok(self, rel: str, p: str):
        par = posixpath.dirname(rel)
        if par == "":
            return
        r = self.db.query("SELECT is_dir FROM files WHERE path = ?", (par,))
        if not r:
            raise _err(errno.ENOENT, p)
        if not r[0]["is_dir"]:
            raise _err(errno.ENOTDIR, p)

    def write_chunks(self, p, chunks, mtime: float | None = None) -> int:
        """把一連串 bytes（可迭代）寫成檔案 p（取代舊內容）。上層資料夾必須已存在（同 open(p, 'wb')）。回傳位元組數。"""
        rel = self.rel(p)
        if rel == "":
            raise _err(errno.EISDIR, p)
        self._parent_ok(rel, p)
        old = self.row(p)
        if old is not None and old["is_dir"]:
            raise _err(errno.EISDIR, p)
        blob = uuid.uuid4().hex
        h, size, seq, buf = hashlib.sha256(), 0, 0, bytearray()

        def flush(final=False):
            nonlocal seq, buf
            while len(buf) >= CHUNK_BYTES or (final and buf):
                part = bytes(buf[:CHUNK_BYTES])
                del buf[:CHUNK_BYTES]
                self.db.execute("INSERT INTO file_chunks (blob_id, seq, data) VALUES (?, ?, ?)", (blob, seq, part))
                seq += 1
        try:
            for c in chunks:
                if not c:
                    continue
                size += len(c)
                if size > DB_FILE_MAX_BYTES:
                    raise FileTooLarge(errno.EFBIG, f"File too large for database storage (limit {DB_FILE_MAX_BYTES // 1024 // 1024}MB, KITE_DB_FILE_MAX_MB)", p)
                h.update(c)
                buf += c
                flush()
            flush(final=True)
        except BaseException:
            self._drop_blob(blob)
            raise
        mt = time.time() if mtime is None else float(mtime)
        ts = _now()
        self.db.execute(
            "INSERT INTO files (path, parent, is_dir, size, mtime, sha256, blob_id, chunks, created_at, updated_at) "
            "VALUES (?, ?, 0, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(path) DO UPDATE SET is_dir = 0, size = excluded.size, "
            "mtime = excluded.mtime, sha256 = excluded.sha256, blob_id = excluded.blob_id, chunks = excluded.chunks, "
            "updated_at = excluded.updated_at",
            (rel, posixpath.dirname(rel), size, mt, h.hexdigest(), blob, seq, ts, ts))
        if old is not None and old.get("blob_id"):
            self._drop_blob(old["blob_id"])
        if old is None:
            self._touch(posixpath.dirname(rel))
        return size

    def write_bytes(self, p, data: bytes, mtime: float | None = None) -> int:
        data = bytes(data)
        return self.write_chunks(p, (data[i:i + CHUNK_BYTES] for i in range(0, len(data), CHUNK_BYTES)) if data else [], mtime)

    def _drop_blob(self, blob_id: str):
        if blob_id:
            # 同一個 blob 可能被複製出來的檔案共用（copy2 不複製內容）：還有人用就不刪
            if self.db.query("SELECT 1 AS x FROM files WHERE blob_id = ? LIMIT 1", (blob_id,)):
                return
            self.db.execute("DELETE FROM file_chunks WHERE blob_id = ?", (blob_id,))

    # ---------- 讀取 ----------
    def iter_bytes(self, p, limit: int | None = None):
        """逐塊讀出檔案內容（一次查詢一塊：大檔不會一次佔滿記憶體，也不會超過 Turso 單一回應上限）。
        第一塊就讀不到（剛好被別人覆寫、舊 blob 已刪）時重讀；已經送出一部分後才發生則丟 EIO。"""
        for _attempt in range(3):
            r = self.row(p)
            if r is None:
                raise _err(errno.ENOENT, p)
            if r["is_dir"]:
                raise _err(errno.EISDIR, p)
            got, retry = 0, False
            for seq in range(int(r["chunks"] or 0)):
                if limit is not None and got >= limit:
                    return
                rows = self.db.query("SELECT data FROM file_chunks WHERE blob_id = ? AND seq = ?", (r["blob_id"], seq))
                if not rows:
                    if got == 0 and seq == 0:
                        retry = True
                        break
                    raise _err(errno.EIO, p)
                d = bytes(rows[0]["data"] or b"")
                if limit is not None and got + len(d) > limit:
                    d = d[:limit - got]
                got += len(d)
                yield d
            if not retry:
                return
        raise _err(errno.EIO, p)

    def read_bytes(self, p, limit: int | None = None) -> bytes:
        return b"".join(self.iter_bytes(p, limit))

    # ---------- 刪除 / 搬移 / 複製 ----------
    def remove(self, p):
        r = self.row(p)
        if r is None:
            raise _err(errno.ENOENT, p)
        if r["is_dir"]:
            raise _err(errno.EISDIR, p)
        self.db.execute("DELETE FROM files WHERE path = ?", (r["path"],))
        self._drop_blob(r.get("blob_id") or "")
        self._touch(posixpath.dirname(r["path"]))

    def rmdir(self, p):
        rel = self.rel(p)
        if self.children(p):
            raise _err(errno.ENOTEMPTY, p)
        self.db.execute("DELETE FROM files WHERE path = ? AND is_dir = 1", (rel,))

    def rmtree(self, p, ignore_errors=False):
        rel = self.rel(p)
        if rel == "":
            rows = self.rows_under(p)
            self.db.execute("DELETE FROM files")
        else:
            r = self.row(p)
            if r is None:
                if ignore_errors:
                    return
                raise _err(errno.ENOENT, p)
            rows = self.rows_under(p, include_self=True)
            lo, hi = _range(rel)
            self.db.execute("DELETE FROM files WHERE path = ? OR (path >= ? AND path < ?)", (rel, lo, hi))
            self._touch(posixpath.dirname(rel))
        for b in {x["blob_id"] for x in rows if x.get("blob_id")}:
            self._drop_blob(b)

    def rename(self, src, dst):
        """同 os.rename：dst 是既有檔案時覆蓋；dst 是資料夾時必須是空的（呼叫端都會先檢查）。上層必須存在。"""
        s, d = self.rel(src), self.rel(dst)
        if s == "" or d == "":
            raise _err(errno.EBUSY, src)
        r = self.row(src)
        if r is None:
            raise _err(errno.ENOENT, src)
        if s == d:
            return
        if r["is_dir"] and (d + "/").startswith(s + "/"):
            raise _err(errno.EINVAL, dst)
        self._parent_ok(d, dst)
        t = self.row(dst)
        if t is not None:
            if t["is_dir"]:
                if not r["is_dir"]:
                    raise _err(errno.EISDIR, dst)
                if self.children(dst):
                    raise _err(errno.ENOTEMPTY, dst)
                self.db.execute("DELETE FROM files WHERE path = ?", (d,))
            else:
                if r["is_dir"]:
                    raise _err(errno.ENOTDIR, dst)
                self.remove(dst)
        ts = _now()
        if r["is_dir"]:
            lo, hi = _range(s)
            n = len(s) + 1
            self.db.execute("UPDATE files SET path = ? || substr(path, ?), parent = ? || substr(parent, ?), updated_at = ? "
                            "WHERE path >= ? AND path < ?", (d, n, d, n, ts, lo, hi))
        self.db.execute("UPDATE files SET path = ?, parent = ?, updated_at = ? WHERE path = ?",
                        (d, posixpath.dirname(d), ts, s))
        self._touch(posixpath.dirname(s), posixpath.dirname(d))

    def move(self, src, dst):
        """shutil.move 的資料庫版（呼叫端已解析好最終 dst 並建立上層）。"""
        self.rename(src, dst)

    def copy2(self, src, dst):
        """複製檔案（共用同一個 blob 的內容不重傳：在資料庫內複製塊）。"""
        r = self.row(src)
        if r is None:
            raise _err(errno.ENOENT, src)
        if r["is_dir"]:
            raise _err(errno.EISDIR, src)
        d = self.rel(dst)
        self._parent_ok(d, dst)
        t = self.row(dst)
        if t is not None and t["is_dir"]:
            raise _err(errno.EISDIR, dst)
        blob = uuid.uuid4().hex
        if r["chunks"]:
            self.db.execute("INSERT INTO file_chunks (blob_id, seq, data) SELECT ?, seq, data FROM file_chunks WHERE blob_id = ?",
                            (blob, r["blob_id"]))
        ts = _now()
        self.db.execute(
            "INSERT INTO files (path, parent, is_dir, size, mtime, sha256, blob_id, chunks, created_at, updated_at) "
            "VALUES (?, ?, 0, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(path) DO UPDATE SET is_dir = 0, size = excluded.size, "
            "mtime = excluded.mtime, sha256 = excluded.sha256, blob_id = excluded.blob_id, chunks = excluded.chunks, "
            "updated_at = excluded.updated_at",
            (d, posixpath.dirname(d), r["size"], r["mtime"], r["sha256"], blob if r["chunks"] else "", r["chunks"], ts, ts))
        if t is not None and t.get("blob_id"):
            self._drop_blob(t["blob_id"])
        if t is None:
            self._touch(posixpath.dirname(d))

    def copytree(self, src, dst, ignore_names=(), on_names=None):
        """複製資料夾（dst 不可存在）。on_names(n) 每處理一層呼叫一次（給取消 / 數量上限用）。"""
        if self.exists(dst):
            raise _err(errno.EEXIST, dst)
        self.makedirs(dst)
        for dp, dns, fns in self.walk(src):
            if on_names:
                on_names(len(dns) + len(fns))
            dns[:] = [x for x in dns if x not in ignore_names]
            rel = os.path.relpath(dp, src)
            tdir = dst if rel == "." else os.path.join(dst, rel)
            for x in dns:
                self.makedirs(os.path.join(tdir, x))
            for f in fns:
                if f in ignore_names:
                    continue
                self.copy2(os.path.join(dp, f), os.path.join(tdir, f))

    # ---------- 暫存目錄（只給子行程用） ----------
    def mirror(self) -> "CacheMirror":
        with self._mlock:
            if self._mirror is None:
                self._mirror = CacheMirror(self, self._cache_dir or cache_root())
            return self._mirror

    def drop_idle_mirror(self, idle_sec: float) -> bool:
        """已建立的暫存鏡像閒置夠久就刪掉（沒建立過就什麼都不做）。"""
        m = self._mirror
        return m.drop_if_idle(idle_sec) if m is not None else False

    def file_count(self) -> int:
        r = self.db.query("SELECT COUNT(*) AS n FROM files")
        return int(r[0]["n"]) if r else 0


# ---------------------------------------------------------------- 註冊表

_REG: dict[str, DBFS] = {}


def register(fs: DBFS):
    _REG[fs.root] = fs


def unregister(root: str):
    _REG.pop(os.path.realpath(root), None)


def fs_for(ws: str | None):
    """工作區根目錄 → 後端。註冊過的資料庫工作區用 DBFS，其他一律 DiskFS。"""
    if ws and _REG:
        p = os.path.normpath(os.path.abspath(ws))
        f = _REG.get(p)
        if f is not None:
            return f
        for root, f in _REG.items():
            if p.startswith(root + os.sep):
                return f
    return DISK


def cache_idle_sec() -> float | None:
    """暫存鏡像閒置多久後刪除（KITE_CACHE_IDLE_SEC，預設 600 秒）。
    0 = 每次指令結束（且沒有背景 shell 在用）就刪；負數或 off = 永不刪除（舊行為）。"""
    v = (os.environ.get("KITE_CACHE_IDLE_SEC", "") or "600").strip().lower()
    if v in ("off", "never", "none", "false"):
        return None
    try:
        n = float(v)
    except ValueError:
        return 600.0
    return None if n < 0 else n


def cache_root() -> str:
    """暫存根目錄：KITE_CACHE_DIR，否則 系統暫存目錄/kite-cache。只在第一次需要時建立。"""
    return os.path.abspath(os.environ.get("KITE_CACHE_DIR", "").strip() or os.path.join(tempfile.gettempdir(), "kite-cache"))


# ---------------------------------------------------------------- 子行程用的暫存鏡像

class CacheMirror:
    """資料庫工作區在暫存目錄的鏡像（只給 run_shell / run_python 這類需要真實檔案系統的工具用）。

    pull()：讓暫存目錄跟資料庫一致（只下載有變動的檔案；資料庫已刪除的也刪掉）。
    push()：把暫存目錄裡的新增 / 修改 / 刪除寫回資料庫。
    manifest（暫存目錄裡的 manifest.json）記錄「上次同步時」每個檔案的大小 / mtime / sha256，
    用來分辨誰改了什麼。暫存目錄（含 manifest）被整個刪掉也沒關係：下次 pull 會從資料庫重建。
    沒有 manifest 的暫存工作區視為不可信，整個清掉重建。
    """

    def __init__(self, fs: DBFS, base: str):
        self.fs = fs
        self.base = os.path.abspath(base)
        self.root = os.path.join(self.base, "agent_workspace")
        self._man_path = os.path.join(self.base, "manifest.json")
        self.lock = threading.RLock()
        self.man: dict[str, list] | None = None   # rel -> ["d"] 或 ["f", size, mtime_ns, sha]
        self.users = 0                       # 正在使用鏡像的指令 / 背景 shell 數
        self.last_used = time.monotonic()

    # ---------- 使用計數與清理 ----------
    def acquire(self):
        with self.lock:
            self.users += 1
            self.last_used = time.monotonic()

    def release(self):
        with self.lock:
            self.users = max(0, self.users - 1)
            self.last_used = time.monotonic()
        if cache_idle_sec() == 0:
            self.drop_if_idle(0)

    def drop_if_idle(self, idle_sec: float) -> bool:
        """沒有人在用、且閒置超過 idle_sec 秒時，先把尚未寫回的修改 push 回資料庫，再刪掉暫存工作區
        （agent_workspace 與 manifest.json；KITE_CACHE_DIR 本身保留）。push 失敗就不刪，下次再試。"""
        with self.lock:
            if self.users > 0 or time.monotonic() - self.last_used < idle_sec:
                return False
            if not os.path.isdir(self.root) and not os.path.exists(self._man_path):
                self.man = None
                return False
            try:
                self.push()
            except Exception as exc:  # noqa: BLE001
                print(f"Workspace cache: not removed, could not save changes to the database first: {exc}")
                return False
            shutil.rmtree(self.root, ignore_errors=True)
            try:
                os.remove(self._man_path)
            except OSError:
                pass
            self.man = None
            return True

    # ---------- manifest ----------
    def _load(self):
        if self.man is not None and os.path.isfile(self._man_path) and os.path.isdir(self.root):
            return
        man = None
        try:
            with open(self._man_path, encoding="utf-8") as f:
                man = json.load(f)
        except (OSError, ValueError):
            man = None
        if not isinstance(man, dict) or not os.path.isdir(self.root):
            shutil.rmtree(self.root, ignore_errors=True)
            man = {}
        os.makedirs(self.root, exist_ok=True)
        self.man = man

    def _save(self):
        tmp = self._man_path + f".{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.man, f)
        os.replace(tmp, self._man_path)

    def local(self, rel: str) -> str:
        return os.path.join(self.root, *rel.split("/")) if rel else self.root

    # ---------- 資料庫 → 暫存 ----------
    def pull(self) -> dict:
        with self.lock:
            self._load()
            rows = {r["path"]: r for r in self.fs.rows_under(self.fs.root)}
            got = removed = 0
            # 1) 資料夾與檔案
            for rel, r in rows.items():
                lp = self.local(rel)
                m = self.man.get(rel)
                if r["is_dir"]:
                    if os.path.lexists(lp) and not os.path.isdir(lp):
                        os.remove(lp)
                    os.makedirs(lp, exist_ok=True)
                    self.man[rel] = ["d"]
                    continue
                try:
                    st = os.lstat(lp)
                except OSError:
                    st = None
                if st is not None and _stat.S_ISDIR(st.st_mode):
                    shutil.rmtree(lp, ignore_errors=True)
                    st = None
                if st is not None and m and m[0] == "f" and m[3] == r["sha256"] \
                        and st.st_size == m[1] and st.st_mtime_ns == m[2]:
                    continue            # 已是最新
                if st is not None and m and m[0] == "f" and m[3] == r["sha256"]:
                    continue            # 資料庫沒變、本機有尚未寫回的修改 → 留給 push
                os.makedirs(os.path.dirname(lp), exist_ok=True)
                tmp = os.path.join(os.path.dirname(lp), f".kite_save_{uuid.uuid4().hex[:8]}")
                try:
                    with open(tmp, "wb") as f:
                        for chunk in self.fs.iter_bytes(self.fs.abs(rel)):
                            f.write(chunk)
                    if os.path.islink(lp):
                        os.remove(lp)
                    os.replace(tmp, lp)
                except FileNotFoundError:
                    # 這段期間被別人刪掉了
                    if os.path.exists(tmp):
                        os.remove(tmp)
                    continue
                finally:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                try:
                    os.utime(lp, (time.time(), float(r["mtime"] or time.time())))
                except OSError:
                    pass
                st = os.lstat(lp)
                self.man[rel] = ["f", st.st_size, st.st_mtime_ns, r["sha256"]]
                got += 1
            # 2) 資料庫裡已經沒有、但上次同步過的 → 刪掉（本機有改過的保留，交給 push 決定）
            gone = sorted((k for k in self.man if k not in rows), key=lambda k: -k.count("/"))
            for rel in gone:
                m = self.man[rel]
                lp = self.local(rel)
                if m[0] == "f":
                    try:
                        st = os.lstat(lp)
                    except OSError:
                        st = None
                    if st is not None and (st.st_size != m[1] or st.st_mtime_ns != m[2]):
                        continue
                    if st is not None:
                        os.remove(lp)
                        removed += 1
                else:
                    try:
                        os.rmdir(lp)
                    except OSError:
                        if os.path.isdir(lp):
                            continue
                self.man.pop(rel, None)
            self._save()
            return {"downloaded": got, "removed": removed}

    # ---------- 暫存 → 資料庫 ----------
    def push(self) -> dict:
        """回傳 {uploaded, deleted, skipped: [說明…]}。"""
        with self.lock:
            self._load()
            fs = self.fs
            local: dict[str, tuple] = {}
            skipped: list[str] = []
            for dp, dns, fns in os.walk(self.root):
                keep = []
                for d in dns:
                    full = os.path.join(dp, d)
                    rel = os.path.relpath(full, self.root).replace(os.sep, "/")
                    if _skip_name(d):
                        continue
                    if os.path.islink(full):
                        skipped.append(f"/{rel} (symbolic link; not stored)")
                        continue
                    keep.append(d)
                    local[rel] = ("d",)
                dns[:] = keep
                for fn in fns:
                    if _skip_name(fn):
                        continue
                    full = os.path.join(dp, fn)
                    rel = os.path.relpath(full, self.root).replace(os.sep, "/")
                    try:
                        st = os.lstat(full)
                    except OSError:
                        continue
                    if not _stat.S_ISREG(st.st_mode):
                        skipped.append(f"/{rel} ({'symbolic link' if _stat.S_ISLNK(st.st_mode) else 'special file'}; not stored)")
                        continue
                    local[rel] = ("f", st.st_size, st.st_mtime_ns)
            db_rows = {r["path"]: r for r in fs.rows_under(fs.root)}
            uploaded = deleted = 0
            # 1) 刪除：上次同步過、本機已不在 → 資料庫也刪（資料庫那邊在這段期間被改過的保留）
            for rel in sorted((k for k in self.man if k not in local), key=lambda k: -k.count("/")):
                m = self.man.pop(rel)
                r = db_rows.get(rel)
                if r is None:
                    continue
                if m[0] == "f" and not r["is_dir"] and r["sha256"] == m[3]:
                    fs.remove(fs.abs(rel))
                    db_rows.pop(rel, None)
                    deleted += 1
                elif m[0] == "d" and r["is_dir"]:
                    if not any(k.startswith(rel + "/") for k in db_rows):
                        fs.db.execute("DELETE FROM files WHERE path = ? AND is_dir = 1", (rel,))
                        db_rows.pop(rel, None)
                        deleted += 1
            # 2) 新增 / 修改（由淺到深，資料夾先）
            for rel in sorted(local, key=lambda k: (k.count("/"), k)):
                info = local[rel]
                m = self.man.get(rel)
                r = db_rows.get(rel)
                if info[0] == "d":
                    if r is not None and not r["is_dir"]:
                        fs.remove(fs.abs(rel))
                        r = None
                    if r is None:
                        fs.makedirs(fs.abs(rel))
                        db_rows[rel] = {"is_dir": 1}
                    self.man[rel] = ["d"]
                    continue
                if m and m[0] == "f" and m[1] == info[1] and m[2] == info[2] and r is not None \
                        and not r["is_dir"] and r["sha256"] == m[3]:
                    continue            # 沒變
                full = self.local(rel)
                if info[1] > DB_FILE_MAX_BYTES:
                    skipped.append(f"/{rel} ({info[1]} bytes, larger than the {DB_FILE_MAX_BYTES // 1024 // 1024}MB "
                                   "database file limit KITE_DB_FILE_MAX_MB; kept only in the temporary cache and will be lost)")
                    continue
                h = hashlib.sha256()
                try:
                    with open(full, "rb") as f:
                        for chunk in iter(lambda: f.read(CHUNK_BYTES), b""):
                            h.update(chunk)
                except OSError:
                    continue
                sha = h.hexdigest()
                if r is not None and not r["is_dir"] and r["sha256"] == sha:
                    self.man[rel] = ["f", info[1], info[2], sha]
                    continue
                if r is not None and r["is_dir"]:
                    fs.rmtree(fs.abs(rel))
                try:
                    with open(full, "rb") as f:
                        fs.write_chunks(fs.abs(rel), iter(lambda: f.read(CHUNK_BYTES), b""),
                                        mtime=os.path.getmtime(full))
                except FileTooLarge as exc:
                    skipped.append(f"/{rel} ({exc.strerror})")
                    continue
                except OSError:
                    continue
                st = os.lstat(full)
                self.man[rel] = ["f", st.st_size, st.st_mtime_ns, sha]
                uploaded += 1
            self._save()
            return {"uploaded": uploaded, "deleted": deleted, "skipped": skipped}


# ---------------------------------------------------------------- 舊版磁碟工作區 → 資料庫（一次性）

def import_disk_workspace(fs: DBFS, src: str, legacy_roots: dict[str, str] | None = None,
                          legacy_subdirs: dict[str, dict[str, str]] | None = None) -> dict:
    """把舊的磁碟工作區（DATA_DIR/agent_workspace）匯入資料庫。只讀磁碟，不修改舊目錄。

    同時套用 2.8 的舊資料夾名稱遷移：對話 → chats、專案 → projects、專案/協作 → projects/collab
    （只在新名稱不存在時改名；兩個都在就兩個都保留，跟 tools.migrate_legacy_layout 的規則相同）。
    符號連結一律略過（舊版遷移可能留下「新名稱 → 舊資料夾」的連結）。"""
    src = os.path.realpath(src)
    legacy_roots = legacy_roots or {}
    legacy_subdirs = legacy_subdirs or {}

    def real_dir(p):
        return os.path.isdir(p) and not os.path.islink(p)

    rename: dict[str, str] = {}
    for new, old in legacy_roots.items():
        if real_dir(os.path.join(src, old)) and not real_dir(os.path.join(src, new)):
            rename[old] = new
        for snew, sold in (legacy_subdirs.get(new) or {}).items():
            for pd in (new, old):
                d = os.path.join(src, pd)
                if real_dir(os.path.join(d, sold)) and not real_dir(os.path.join(d, snew)):
                    rename[f"{pd}/{sold}"] = f"{rename.get(pd, pd)}/{snew}"

    def map_rel(rel: str) -> str:
        parts = rel.split("/")
        if len(parts) >= 2 and "/".join(parts[:2]) in rename:
            return rename["/".join(parts[:2])] + ("/" + "/".join(parts[2:]) if len(parts) > 2 else "")
        if parts[0] in rename:
            return "/".join([rename[parts[0]]] + parts[1:])
        return rel

    files = dirs = 0
    skipped = []
    for dp, dns, fns in os.walk(src):
        keep = []
        for d in dns:
            full = os.path.join(dp, d)
            if os.path.islink(full) or _skip_name(d):
                continue
            keep.append(d)
            rel = map_rel(os.path.relpath(full, src).replace(os.sep, "/"))
            fs.makedirs(fs.abs(rel))
            dirs += 1
        dns[:] = keep
        for fn in fns:
            full = os.path.join(dp, fn)
            if _skip_name(fn) or os.path.islink(full) or not os.path.isfile(full):
                continue
            rel = map_rel(os.path.relpath(full, src).replace(os.sep, "/"))
            try:
                with open(full, "rb") as f:
                    fs.write_chunks(fs.abs(rel), iter(lambda: f.read(CHUNK_BYTES), b""), mtime=os.path.getmtime(full))
                files += 1
            except OSError as exc:
                skipped.append(f"{rel}: {exc}")
    return {"files": files, "dirs": dirs, "skipped": skipped, "renamed": rename}
