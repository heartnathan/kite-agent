"""伺服器模式「檔案全部存資料庫」測試（wsfs.py）。不需金鑰、不連外部服務。

涵蓋：
  1. DBFS 單元測試：二進位 / 多塊（> 1 塊）/ 空檔、改名、刪除、複製、walk、上限
  2. 檔案工具差異測試：同一串工具呼叫分別跑在磁碟工作區與資料庫工作區，結果必須相同
  3. 暫存鏡像（run_shell / run_python）：暫存目錄被刪掉、換一個暫存目錄（= 另一個實例）都能正確同步
  4. 真正的伺服器行程（KITE_LOCAL_DB=1）：程式目錄唯讀且沒設 DATA_DIR 也能啟動、啟動時不寫硬碟；
     上傳 / 列表 / 下載 / 改名 / 刪除在刪掉暫存目錄並重啟後仍在；fake LLM 的 agent 用工具寫檔 + shell 建檔；
     舊版磁碟工作區一次性匯入（含 對話 / 專案 / 專案/協作 改名）
  5. 有 sqld（libSQL 伺服器）時：TursoConnection 對真的 Hrana HTTP 伺服器跑 blob 往返與兩個實例共用同一個資料庫
     （設定 KITE_TEST_SQLD=/path/to/sqld；沒有就略過並印出 SKIP）

執行：python test_dbfs.py
"""
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
TMP = tempfile.mkdtemp(prefix="kitedbfs_")
# 小塊（64 KB）讓多塊路徑容易測到；伺服器行程也用同樣設定
os.environ["KITE_DB_CHUNK_KB"] = "64"
os.environ["KITE_CACHE_DIR"] = os.path.join(TMP, "cache-unit")
for k in ("DATABASE_URL", "TURSO_AUTH_TOKEN", "KITE_PASSWORD", "KITE_LOCAL_DB"):
    os.environ.pop(k, None)

import httpx  # noqa: E402

fails = []
passes = [0]


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (("  -> " + str(extra)[:500]) if extra and not cond else ""))
    if cond:
        passes[0] += 1
    else:
        fails.append(name)


def section(t):
    print(f"\n===== {t} =====")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


import db as db_mod  # noqa: E402
import tools  # noqa: E402
import wsfs  # noqa: E402

check("chunk size from KITE_DB_CHUNK_KB", wsfs.CHUNK_BYTES == 64 * 1024, wsfs.CHUNK_BYTES)


def new_db(path):
    os.environ["LIBSQL_PATH"] = path
    try:
        return db_mod.DB()
    finally:
        os.environ.pop("LIBSQL_PATH", None)


# ================================================================ 1. DBFS 單元
section("DBFS 基本操作")
UDB = new_db(os.path.join(TMP, "unit.db"))
FS = wsfs.DBFS(UDB, root="/.kite-test/ws1", cache_dir=os.path.join(TMP, "cache-unit"))
wsfs.register(FS)
A = FS.abs
FS.makedirs(A("chats/x"))
BIN = os.urandom(200 * 1024 + 7)          # 4 塊
FS.write_bytes(A("chats/x/b.bin"), BIN)
check("binary multi-chunk round-trip", FS.read_bytes(A("chats/x/b.bin")) == BIN)
r = FS.row(A("chats/x/b.bin"))
check("row: size / sha256 / chunk count", r["size"] == len(BIN) and r["sha256"] == hashlib.sha256(BIN).hexdigest()
      and r["chunks"] == 4, r)
check("read with limit", FS.read_bytes(A("chats/x/b.bin"), 70000) == BIN[:70000])
check("streamed chunks are <= chunk size", all(len(c) <= wsfs.CHUNK_BYTES for c in FS.iter_bytes(A("chats/x/b.bin"))))
FS.write_bytes(A("chats/x/empty"), b"")
check("empty file", FS.isfile(A("chats/x/empty")) and FS.read_bytes(A("chats/x/empty")) == b"" and FS.getsize(A("chats/x/empty")) == 0)
old_blob = r["blob_id"]
FS.write_bytes(A("chats/x/b.bin"), b"short")
check("overwrite replaces content and drops the old chunks",
      FS.read_bytes(A("chats/x/b.bin")) == b"short"
      and not UDB.query("SELECT 1 AS x FROM file_chunks WHERE blob_id = ?", (old_blob,)))
try:
    FS.write_bytes(A("nope/dir/f.txt"), b"x")
    check("write into a missing folder raises FileNotFoundError (like open())", False)
except FileNotFoundError:
    check("write into a missing folder raises FileNotFoundError (like open())", True)
try:
    FS.makedirs(A("chats/x/b.bin/sub"))
    check("makedirs through a file raises", False)
except OSError:
    check("makedirs through a file raises", True)
FS.makedirs(A("projects/p/deep/er"))
FS.write_bytes(A("projects/p/deep/er/t.txt"), b"t")
check("listdir / entries", sorted(FS.listdir(A("chats/x"))) == ["b.bin", "empty"]
      and FS.entries(A("projects"))[0]["is_dir"])
walked = [(os.path.relpath(dp, FS.root), sorted(d), sorted(f)) for dp, d, f in FS.walk(A("projects"))]
check("walk is top-down like os.walk", walked == [("projects", ["p"], []), ("projects/p", ["deep"], []),
                                                  ("projects/p/deep", ["er"], []), ("projects/p/deep/er", [], ["t.txt"])], walked)
pruned = [dp for dp, d, f in FS.walk(A("projects")) if d.clear() is None]
check("walk honours pruning", len(pruned) == 1, pruned)
FS.rename(A("projects/p"), A("projects/q"))
check("rename folder moves the whole subtree", FS.read_bytes(A("projects/q/deep/er/t.txt")) == b"t"
      and not FS.exists(A("projects/p")) and FS.listdir(A("projects/q/deep")) == ["er"])
FS.copy2(A("projects/q/deep/er/t.txt"), A("projects/q/copy.txt"))
FS.copytree(A("projects/q"), A("projects/q2"))
check("copy2 / copytree", FS.read_bytes(A("projects/q2/copy.txt")) == b"t" and FS.read_bytes(A("projects/q2/deep/er/t.txt")) == b"t")
FS.rmtree(A("projects/q"))
check("rmtree removes rows and chunks of the subtree", not FS.exists(A("projects/q/deep/er/t.txt"))
      and FS.read_bytes(A("projects/q2/deep/er/t.txt")) == b"t")
_mt0 = FS.stat(A("chats/x")).st_mtime
time.sleep(0.02)
FS.write_bytes(A("chats/x/new.txt"), b"n")
check("folder mtime changes when an entry is added (like a disk folder)", FS.stat(A("chats/x")).st_mtime > _mt0)
_old_max = wsfs.DB_FILE_MAX_BYTES
wsfs.DB_FILE_MAX_BYTES = 100
try:
    FS.write_bytes(A("chats/x/big"), b"x" * 101)
    check("file larger than KITE_DB_FILE_MAX_MB is refused", False)
except wsfs.FileTooLarge:
    check("file larger than KITE_DB_FILE_MAX_MB is refused", not FS.exists(A("chats/x/big")))
finally:
    wsfs.DB_FILE_MAX_BYTES = _old_max
check("paths outside the root are refused", not FS.exists("/etc/passwd"))
try:
    FS.rel("/etc/passwd")
    check("rel() outside the root raises", False)
except PermissionError:
    check("rel() outside the root raises", True)

# ================================================================ 2. 工具差異測試
section("檔案工具：磁碟 vs 資料庫，結果相同")
DISK_WS = os.path.join(TMP, "diskws")
os.makedirs(DISK_WS)
DFS = wsfs.DBFS(new_db(os.path.join(TMP, "diff.db")), root="/.kite-test/ws2", cache_dir=os.path.join(TMP, "cache-diff"))
wsfs.register(DFS)
CWD = "chats/diff·abcdef12"
for ws in (DISK_WS, DFS.root):
    tools.conversation_dir(ws, "se_xxabcdef12", "diff")

PNG = bytes(range(256)) * 50
_zb = io.BytesIO()
with zipfile.ZipFile(_zb, "w") as _z:
    _z.writestr("pkg/a.txt", "AAA")
    _z.writestr("pkg/sub/b.bin", PNG)
    _z.writestr("pkg/empty/", b"")
ZIPDATA = _zb.getvalue()


def put_raw(ws, rel, data):
    fs = wsfs.fs_for(ws)
    full = os.path.join(ws, rel)
    if fs.is_db:
        fs.makedirs(os.path.dirname(full))
        fs.write_bytes(full, data)
    else:
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(data)


for ws in (DISK_WS, DFS.root):
    put_raw(ws, f"{CWD}/img.png", PNG)
    put_raw(ws, f"{CWD}/in.zip", ZIPDATA)

STEPS = [
    ("write_file", {"path": "a.txt", "content": "hello\nworld\n"}),
    ("write_file", {"path": "a.txt", "content": "more\n", "append": True}),
    ("write_file", {"path": "/root.txt", "content": "x"}),
    ("write_file", {"path": "../../escape", "content": "x"}),
    ("read_file", {"path": "a.txt"}),
    ("read_file", {"path": "img.png"}),
    ("read_file", {"path": "missing.txt"}),
    ("edit_file", {"path": "a.txt", "old_string": "world", "new_string": "there"}),
    ("multi_edit", {"path": "a.txt", "edits": [{"old_string": "hello", "new_string": "hi"}, {"old_string": "more", "new_string": "less"}]}),
    ("insert_lines", {"path": "a.txt", "line": 1, "text": "first"}),
    ("make_dir", {"path": "sub/deep"}),
    ("make_dir", {"path": "a.txt"}),
    ("copy_file", {"source": "a.txt", "destination": "sub/b.txt"}),
    ("copy_file", {"source": "sub", "destination": "sub2"}),
    ("copy_file", {"source": "a.txt", "destination": "sub/b.txt"}),
    ("move_file", {"source": "sub2", "destination": "/projects/moved"}),
    ("move_file", {"source": "a.txt", "destination": "sub/b.txt", "overwrite": True}),
    ("list_files", {"path": "."}),
    ("list_files", {"path": "/projects/moved"}),
    ("list_files", {"path": "sub/b.txt"}),
    ("glob_files", {"pattern": "**/*.txt", "path": "/"}),
    ("grep_files", {"pattern": "there|less", "path": "/"}),
    ("zip_files", {"paths": ["/projects/moved", "img.png"], "output": "bundle.zip"}),
    ("unzip_file", {"path": "in.zip", "destination": "/projects/unz"}),
    ("unzip_file", {"path": "in.zip", "destination": "/projects/unz"}),
    ("read_file", {"path": "/projects/unz/pkg/a.txt"}),
    ("list_files", {"path": "/projects/unz/pkg"}),
    ("delete_file", {"path": "/projects/unz"}),
    ("delete_file", {"path": "/projects/unz", "recursive": True}),
    ("delete_file", {"path": "."}),
    ("delete_file", {"path": "missing"}),
    ("read_document", {"path": "img.png"}),
]


def norm(o):
    """移除跟後端無關的欄位（時間、zip 位元組數會因 mtime 不同而不同）。"""
    if isinstance(o, dict):
        return {k: norm(v) for k, v in o.items() if k not in ("modified", "zip_bytes", "duration_sec")}
    if isinstance(o, list):
        return [norm(x) for x in o]
    return o


ctxs = {ws: tools.ToolContext(workspace=ws, cwd=CWD) for ws in (DISK_WS, DFS.root)}
for name, args in STEPS:
    out = [norm(json.loads(tools.run_tool(name, args, ctxs[ws]))) for ws in (DISK_WS, DFS.root)]
    if name in ("glob_files", "grep_files"):
        # os.walk 的順序由檔案系統決定（沒有定義），資料庫版是排序過的：比較時不看順序
        for o in out:
            o["matches"] = sorted(o.get("matches") or [], key=lambda m: json.dumps(m, ensure_ascii=False))
    check(f"same result: {name} {json.dumps(args, ensure_ascii=False)[:60]}", out[0] == out[1], out)


def tree_disk(ws):
    res = {}
    for dp, dns, fns in os.walk(ws):
        for d in dns:
            res[os.path.relpath(os.path.join(dp, d), ws)] = None
        for f in fns:
            with open(os.path.join(dp, f), "rb") as fh:
                res[os.path.relpath(os.path.join(dp, f), ws)] = hashlib.sha256(fh.read()).hexdigest()
    return res


def tree_db(fs):
    return {r["path"]: (None if r["is_dir"] else r["sha256"]) for r in fs.rows_under(fs.root)}


check("same final tree (paths, folders and file contents)", tree_disk(DISK_WS) == tree_db(DFS),
      (sorted(set(tree_disk(DISK_WS).items()) ^ set(tree_db(DFS).items()))))
# file_info: same except time; zip contents identical by name
fi = [norm(json.loads(tools.run_tool("file_info", {"path": "img.png"}, ctxs[ws]))) for ws in (DISK_WS, DFS.root)]
check("file_info same (size, sha256, mime, text detection)", fi[0] == fi[1], fi)
fi = [norm(json.loads(tools.run_tool("file_info", {"path": "/projects"}, ctxs[ws]))) for ws in (DISK_WS, DFS.root)]
check("file_info on a folder: same counts and total size", fi[0] == fi[1], fi)
_zd = zipfile.ZipFile(os.path.join(DISK_WS, CWD, "bundle.zip"))
_zq = zipfile.ZipFile(io.BytesIO(DFS.read_bytes(os.path.join(DFS.root, CWD, "bundle.zip"))))
check("zip_files output: same members and same contents",
      sorted(_zd.namelist()) == sorted(_zq.namelist()) and all(_zd.read(n) == _zq.read(n) for n in _zd.namelist())
      and all(i.compress_type == zipfile.ZIP_DEFLATED for i in _zq.infolist() if not i.is_dir()), (_zd.namelist(), _zq.namelist()))
check("no disk writes for the database workspace", not os.path.exists("/.kite-test"))
check("no temp cache used by file tools", not os.path.exists(os.path.join(TMP, "cache-diff")))

# ================================================================ 3. 暫存鏡像
section("run_shell / run_python 的暫存鏡像")
SCTX = tools.ToolContext(workspace=DFS.root, cwd=CWD)
R = lambda n, a, c=SCTX: json.loads(tools.run_tool(n, a, c))  # noqa: E731
r1 = R("run_shell", {"command": "cat sub/b.txt; printf 'from shell' > shell.txt; mkdir -p d1/d2; head -c 300000 /dev/urandom > d1/rand.bin; "
                                "ls \"$KITE_WORKSPACE/projects\""})
check("shell sees database files (cwd + $KITE_WORKSPACE)", r1["ok"] and "there" in r1["stdout"] and "moved" in r1["stdout"], r1)
check("shell output files are in the database right after the call",
      DFS.read_bytes(os.path.join(DFS.root, CWD, "shell.txt")) == b"from shell" and DFS.isdir(os.path.join(DFS.root, CWD, "d1/d2"))
      and DFS.getsize(os.path.join(DFS.root, CWD, "d1/rand.bin")) == 300000)
_mirror = DFS.mirror()
_rand_disk = open(os.path.join(_mirror.root, CWD, "d1/rand.bin"), "rb").read()
check("binary written by a shell is stored byte-for-byte", DFS.read_bytes(os.path.join(DFS.root, CWD, "d1/rand.bin")) == _rand_disk)
# 透過資料庫改檔（例如 API / 另一個實例），shell 下次看到的是新內容；刪除的也跟著不見
DFS.write_bytes(os.path.join(DFS.root, CWD, "shell.txt"), b"changed in db")
DFS.remove(os.path.join(DFS.root, CWD, "img.png"))
r2 = R("run_shell", {"command": "cat shell.txt; ls"})
check("mirror pulls changes and deletions made in the database", "changed in db" in r2["stdout"] and "img.png" not in r2["stdout"], r2)
r3 = R("run_shell", {"command": "rm -r d1 shell.txt && mv bundle.zip /dev/null 2>/dev/null; rm -f bundle.zip; ls"})
check("files deleted by a shell are deleted in the database", not DFS.exists(os.path.join(DFS.root, CWD, "d1"))
      and not DFS.exists(os.path.join(DFS.root, CWD, "shell.txt")) and not DFS.exists(os.path.join(DFS.root, CWD, "bundle.zip")), r3)
shutil.rmtree(_mirror.base)
r4 = R("run_shell", {"command": "cat sub/b.txt && ls /dev/null"})
check("cache dir wiped: next shell call rebuilds it from the database", r4["ok"] and "there" in r4["stdout"], r4)
# 另一個實例（另一個暫存目錄、同一個資料庫）
DFS2 = wsfs.DBFS(DFS.db, root="/.kite-test/ws2", cache_dir=os.path.join(TMP, "cache-other"))
c2 = tools.ToolContext(workspace=DFS.root, cwd=CWD)
c2_mirror = DFS2.mirror()
c2_mirror.pull()
check("second instance: mirror built from the database", open(os.path.join(c2_mirror.root, CWD, "sub/b.txt")).read().startswith("first"))
with open(os.path.join(c2_mirror.root, CWD, "from_b.txt"), "w") as f:
    f.write("B")
c2_mirror.push()
r5 = R("run_shell", {"command": "cat from_b.txt"})
check("first instance sees a file the second instance's shell wrote", r5["stdout"] == "B", r5)
r6 = R("run_python", {"code": "open('py.bin', 'wb').write(bytes(range(256)) * 4)\nprint('ok')"})
check("run_python output file stored; .kite_tmp script not stored", r6["ok"]
      and DFS.read_bytes(os.path.join(DFS.root, CWD, "py.bin")) == bytes(range(256)) * 4
      and not any(".kite_tmp" in r["path"] for r in DFS.rows_under(DFS.root)), r6)
r7 = R("run_shell", {"command": "ln -s /etc/passwd leak; mkfifo fifo; echo done"})
check("symlinks / special files made by a shell are not stored and are reported", r7["ok"]
      and not DFS.exists(os.path.join(DFS.root, CWD, "leak")) and not DFS.exists(os.path.join(DFS.root, CWD, "fifo"))
      and any("leak" in x for x in r7.get("files_not_saved", [])), r7)
r8 = R("run_shell", {"command": "rm -f leak fifo; (sleep 0.5; echo bg > bg.txt) &", "run_in_background": False})
r9 = R("run_shell", {"command": "sleep 0.4; echo later > bg2.txt", "run_in_background": True})
_bgid = r9.get("shell_id")
for _ in range(50):
    if DFS.exists(os.path.join(DFS.root, CWD, "bg2.txt")):
        break
    time.sleep(0.1)
check("background shell: files are saved when it exits", DFS.exists(os.path.join(DFS.root, CWD, "bg2.txt")), r9)

# 閒置清理（KITE_CACHE_IDLE_SEC）
section("暫存鏡像閒置清理")
check("idle setting: default 600, 0 allowed, off / negative = never",
      wsfs.cache_idle_sec() == 600 and [(os.environ.__setitem__("KITE_CACHE_IDLE_SEC", v), wsfs.cache_idle_sec())[1]
                                        for v in ("0", "off", "-1", "30")] == [0, None, None, 30])
os.environ.pop("KITE_CACHE_IDLE_SEC", None)
_m = DFS.mirror()
for _ in range(50):
    if _m.users == 0:
        break
    time.sleep(0.1)
check("no users once commands and background shells finished", _m.users == 0, _m.users)
check("not removed before the idle time", not DFS.drop_idle_mirror(3600) and os.path.isdir(_m.root))
# 有尚未寫回的本機修改：清理前先寫回資料庫
with open(os.path.join(_m.root, CWD, "unsynced.txt"), "w") as f:
    f.write("keep me")
check("idle mirror removed", DFS.drop_idle_mirror(0) and not os.path.exists(_m.root)
      and not os.path.exists(os.path.join(_m.base, "manifest.json")))
check("local changes are saved to the database before removal",
      DFS.read_bytes(os.path.join(DFS.root, CWD, "unsynced.txt")) == b"keep me")
check("nothing to remove twice", not DFS.drop_idle_mirror(0))
r10 = R("run_shell", {"command": "cat unsynced.txt"})
check("next command rebuilds the mirror from the database", r10["ok"] and r10["stdout"] == "keep me", r10)
# 背景 shell 還在跑時不刪
r11 = R("run_shell", {"command": "sleep 1.5; echo done > bg3.txt", "run_in_background": True})
check("busy mirror (background shell running) is not removed", _m.users == 1 and not DFS.drop_idle_mirror(0)
      and os.path.isdir(_m.root), (_m.users, r11))
for _ in range(50):
    if _m.users == 0:
        break
    time.sleep(0.1)
check("background shell finished: its file saved, then the mirror can be removed",
      DFS.exists(os.path.join(DFS.root, CWD, "bg3.txt")) and DFS.drop_idle_mirror(0))
# KITE_CACHE_IDLE_SEC=0：每次指令後立即刪
os.environ["KITE_CACHE_IDLE_SEC"] = "0"
r12 = R("run_python", {"code": "open('now.txt', 'w').write('x')"})
check("KITE_CACHE_IDLE_SEC=0: mirror removed right after the command, output saved",
      r12["ok"] and not os.path.exists(_m.root) and DFS.read_bytes(os.path.join(DFS.root, CWD, "now.txt")) == b"x", r12)
os.environ.pop("KITE_CACHE_IDLE_SEC", None)

# ================================================================ 4. 伺服器行程
section("伺服器行程（KITE_LOCAL_DB=1）")
import fake_llm  # noqa: E402
import uvicorn  # noqa: E402

LLM_PORT = free_port()
_srv = uvicorn.Server(uvicorn.Config(fake_llm.app, host="127.0.0.1", port=LLM_PORT, log_level="warning"))
threading.Thread(target=_srv.run, daemon=True).start()
while not _srv.started:
    time.sleep(0.05)
LLM = f"http://127.0.0.1:{LLM_PORT}/v1"

# 唯讀的程式目錄副本（沒有 DATA_DIR、cwd 在這裡）
APP_RO = os.path.join(TMP, "app_ro")
shutil.copytree(ROOT, APP_RO, ignore=shutil.ignore_patterns(".git", "data", "__pycache__", "*.db", "test_*.py"))
for dp, dns, fns in os.walk(APP_RO):
    for n in dns + fns:
        os.chmod(os.path.join(dp, n), 0o555 if n in dns or n.endswith(".py") else 0o444)
os.chmod(APP_RO, 0o555)
check("app copy is read-only", not os.access(APP_RO, os.W_OK))
PROCS = []


def start(name, *, app=ROOT, extra=None, cwd=None):
    port = free_port()
    tmpd = os.path.join(TMP, f"tmpdir_{name}_{len(PROCS)}")
    os.makedirs(tmpd)
    env = {k: v for k, v in os.environ.items() if k not in ("DATA_DIR", "LIBSQL_PATH", "KITE_CACHE_DIR", "DATABASE_URL",
                                                             "TURSO_AUTH_TOKEN", "KITE_LOCAL_DB")}
    env.update({"PORT": str(port), "HOST": "127.0.0.1", "KITE_PASSWORD": "pw", "TMPDIR": tmpd,
                "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1", "KITE_LLM_RETRY_DELAY": "0.01"})
    env.update(extra or {})
    log = open(os.path.join(TMP, f"server_{name}_{len(PROCS)}.log"), "w")
    p = subprocess.Popen([sys.executable, os.path.join(app, "web.py")], cwd=cwd or app, env=env,
                         stdout=log, stderr=subprocess.STDOUT)
    PROCS.append(p)
    base = f"http://127.0.0.1:{port}"
    ok = False
    for _ in range(300):
        if p.poll() is not None:
            break
        try:
            if httpx.get(base + "/api/health", timeout=1, trust_env=False).status_code == 200:
                ok = True
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    c = httpx.Client(base_url=base, headers={"Authorization": "Bearer pw"}, timeout=60, trust_env=False)
    return p, c, ok, tmpd, log.name


def stop(p):
    p.terminate()
    try:
        p.wait(10)
    except subprocess.TimeoutExpired:
        p.kill()


def chat(c, msg, sid=None):
    body = {"agent_id": "builtin", "message": msg, "permission_mode": "root"}
    if sid:
        body["session_id"] = sid
    evs = []
    with c.stream("POST", "/api/chat", json=body) as r:
        buf = ""
        for chunk in r.iter_text():
            buf += chunk
        for block in buf.split("\n\n"):
            data = [ln[5:].strip() for ln in block.split("\n") if ln.startswith("data:")]
            if data:
                try:
                    evs.append(json.loads("\n".join(data)))
                except ValueError:
                    pass
    return evs


def tree_rows(dbpath):
    import sqlite3
    cx = sqlite3.connect(dbpath)
    try:
        return {p: (d, s) for p, d, s in cx.execute("SELECT path, is_dir, size FROM files")}
    finally:
        cx.close()


try:
    DBP = os.path.join(TMP, "srv.db")
    p, c, ok, tmpd, logname = start("ro", app=APP_RO, extra={"KITE_LOCAL_DB": "1", "LIBSQL_PATH": DBP})
    check("server mode starts from a read-only app dir with DATA_DIR unset", ok, open(logname).read()[-2000:])
    check("startup created no ./data and no cache dir", not os.path.exists(os.path.join(APP_RO, "data"))
          and os.listdir(tmpd) == [], os.listdir(tmpd))
    pr = c.post("/api/providers", json={"name": "fake", "base_url": LLM, "api_key": "x"}).json()["provider"]
    c.put("/api/default", json={"provider_id": pr["id"], "model": "gpt-4o"})
    # 對話標題在第一個請求開始時就存好（收到 run_started 時已經有，不等整輪結束）
    with c.stream("POST", "/api/chat", json={"agent_id": "builtin", "message": "  title   from\nfirst request  "}) as r:
        _buf, _it = "", r.iter_text()
        for _ch in _it:
            _buf += _ch
            if "run_started" in _buf and "\n\n" in _buf.split("run_started", 1)[1]:
                break
        _ev = json.loads(next(ln[5:] for ln in _buf.split("\n") if ln.startswith("data:") and "run_started" in ln))
        _ts = {x["id"]: x.get("title") for x in c.get("/api/sessions").json()["sessions"]}
        check("session title is saved when the run starts", _ts.get(_ev["session_id"]) == "title   from first request", _ts)
        for _ch in _it:
            pass
    c.delete(f"/api/sessions/{_ev['session_id']}")
    if _ev.get("workspace_dir"):
        c.delete("/api/files/" + _ev["workspace_dir"])      # 不留空對話資料夾，避免影響下面的資料夾計數
    BIG = os.urandom(1024 * 1024 + 333)          # > 1 MB，多塊
    r = c.post("/api/files/upload", data={"dir": "projects/up"},
               files=[("files", ("big.bin", BIG, "application/octet-stream")), ("files", ("中文.txt", "內容".encode(), "text/plain"))])
    check("upload binary > 1 MB + unicode name", r.status_code == 201 and [f["size"] for f in r.json()["files"]] == [len(BIG), 6], r.text)
    r = c.post("/api/files/upload", files=[("files", ("x.txt", b"x", "text/plain"))], data={"dir": ""})
    check("upload to the root refused", r.status_code == 400, r.text)
    _lst = c.get("/api/files", params={"dir": "projects/up"}).json()
    check("list a folder", sorted(f["name"] for f in _lst["files"]) == ["big.bin", "中文.txt"], _lst)
    _root = c.get("/api/files", params={"dir": ""}).json()
    check("list root: fixed folders + item counts", [d["name"] for d in _root["dirs"]][:2] == ["chats", "projects"]
          and next(d for d in _root["dirs"] if d["name"] == "projects")["items"] == 1, _root)
    r = c.get("/api/files/projects/up/big.bin")
    check("download returns the exact bytes", r.status_code == 200 and r.content == BIG
          and r.headers.get("content-length") == str(len(BIG)) and "attachment" in r.headers.get("content-disposition", ""), r.headers)
    r = c.get("/api/files/projects/up/中文.txt", params={"view": 1}).json()
    _etag = r.get("etag")
    check("view text", r.get("text") == "內容" and r.get("editable"), r)
    r = c.put("/api/files/projects/up/中文.txt", json={"content": "新內容", "etag": _etag})
    check("save with etag", r.status_code == 200, r.text)
    r = c.put("/api/files/projects/up/中文.txt", json={"content": "衝突", "etag": _etag})
    check("save with a stale etag → 409", r.status_code == 409, r.text)
    check("cache dir still not created by file APIs", os.listdir(tmpd) == [], os.listdir(tmpd))
    stop(p)
    rows = tree_rows(DBP)
    check("files are in the database file", rows.get("projects/up/big.bin") == (0, len(BIG)), rows)

    # 重啟（新的暫存目錄 = 另一個實例；舊的暫存目錄刪掉）
    shutil.rmtree(tmpd, ignore_errors=True)
    p, c, ok, tmpd, logname = start("ro2", app=APP_RO, extra={"KITE_LOCAL_DB": "1", "LIBSQL_PATH": DBP})
    check("restart ok", ok, open(logname).read()[-2000:])
    r = c.get("/api/files/projects/up/big.bin")
    check("after restart + wiped cache: download still exact", r.content == BIG)
    r = c.get("/api/files/projects/up/中文.txt", params={"view": 1}).json()
    check("after restart: saved text kept", r.get("text") == "新內容", r)
    r = c.patch("/api/files/projects/up", json={"to": "projects/renamed"})
    check("rename a folder", r.status_code == 200 and c.get("/api/files/projects/renamed/big.bin").content == BIG
          and c.get("/api/files/projects/up/big.bin").status_code == 404, r.text)
    r = c.get("/api/files/projects/renamed", params={"zip": 1})
    _z = zipfile.ZipFile(io.BytesIO(r.content)) if r.status_code == 200 else None
    check("folder ZIP download from the database", _z is not None and _z.read("renamed/big.bin") == BIG, r.status_code)
    r = c.get("/api/files/projects/renamed/big.bin", params={"inline": 1})
    check("inline binary → served as download", r.status_code == 200 and r.content == BIG)
    r = c.post("/api/files/mkdir", json={"path": "projects/empty/dir"})
    check("mkdir", r.status_code == 201 and r.json()["created"], r.text)
    r = c.delete("/api/files/projects/renamed/中文.txt")
    check("delete a file", r.status_code == 200 and c.get("/api/files/projects/renamed/中文.txt").status_code == 404)

    # 專案知識檔
    pj = c.post("/api/projects", json={"name": "Docs"}).json()["project"]
    r = c.post(f"/api/projects/{pj['id']}/files", files=[("files", ("k.md", b"KNOW-1", "text/markdown"))])
    check("project knowledge upload", r.status_code == 201, r.text)

    # agent：write_file 工具 + run_shell 建檔（同一回合平行呼叫）
    evs = chat(c, '[[tool:write_file {"path": "tool.txt", "content": "via tool"}]] '
                  '[[tool:run_shell {"command": "echo via shell > shell.txt; head -c 4096 /dev/urandom > r.bin; cat tool.txt || true"}]]')
    sid = next((e.get("session_id") for e in evs if e.get("session_id")), None)
    check("agent run finished", evs and evs[-1].get("type") in ("done", "stream_end"), [e.get("type") for e in evs][-5:])
    conv = c.get("/api/files", params={"dir": "chats"}).json()["dirs"]
    cdir = conv[0]["path"] if conv else ""
    check("conversation folder exists", bool(cdir), conv)
    stop(p)
    rows = tree_rows(DBP)
    check("tool file and shell file are both in the database", rows.get(f"{cdir}/tool.txt", (None,))[0] == 0
          and rows.get(f"{cdir}/shell.txt", (None,))[0] == 0 and rows.get(f"{cdir}/r.bin") == (0, 4096), sorted(rows)[:40])
    shutil.rmtree(tmpd, ignore_errors=True)
    p, c, ok, tmpd, logname = start("ro3", app=APP_RO, extra={"KITE_LOCAL_DB": "1", "LIBSQL_PATH": DBP})
    check("restart after the agent run", ok)
    check("after cache wipe + restart: files via API",
          c.get(f"/api/files/{cdir}/tool.txt").text == "via tool" and c.get(f"/api/files/{cdir}/shell.txt").text == "via shell\n"
          and len(c.get(f"/api/files/{cdir}/r.bin").content) == 4096)
    # 同一個對話再跑一次：資料夾沿用、shell 看得到上次的檔案
    evs = chat(c, '[[tool:run_shell {"command": "cat tool.txt shell.txt"}]]', sid=sid)
    tr = [e for e in evs if e.get("type") == "tool_result"]
    check("same conversation after restart: shell sees earlier files",
          tr and "via tool" in json.dumps(tr, ensure_ascii=False) and "via shell" in json.dumps(tr, ensure_ascii=False),
          [e.get("type") for e in evs])
    conv2 = c.get("/api/files", params={"dir": "chats"}).json()["dirs"]
    check("no duplicate conversation folder", len(conv2) == 1, conv2)
    stop(p)
finally:
    for pp in PROCS:
        if pp.poll() is None:
            stop(pp)

# ---------------------------------------------------------------- 舊版磁碟工作區匯入
section("舊版磁碟工作區 → 資料庫（一次性）")
LEG = os.path.join(TMP, "legacy_data")
OLDWS = os.path.join(LEG, "agent_workspace")
os.makedirs(os.path.join(OLDWS, "對話", "舊對話·12345678"))
os.makedirs(os.path.join(OLDWS, "專案", "協作", "房間·abcdefgh"))
os.makedirs(os.path.join(OLDWS, "專案", "報告", "空"))
os.makedirs(os.path.join(OLDWS, "uploads"))
open(os.path.join(OLDWS, "對話", "舊對話·12345678", "a.txt"), "w", encoding="utf-8").write("舊 A")
open(os.path.join(OLDWS, "專案", "協作", "房間·abcdefgh", "b.bin"), "wb").write(BIG)
open(os.path.join(OLDWS, "uploads", "u.txt"), "w").write("U")
open(os.path.join(OLDWS, "root-old.txt"), "w").write("root file from <2.4")
os.makedirs(os.path.join(OLDWS, ".kite_tmp"))
open(os.path.join(OLDWS, ".kite_tmp", "junk.py"), "w").write("junk")
os.symlink("/etc/passwd", os.path.join(OLDWS, "uploads", "link"))
_before = tree_disk(OLDWS) if False else sorted(os.listdir(OLDWS))
LDB = os.path.join(TMP, "legacy.db")
try:
    p, c, ok, tmpd, logname = start("legacy", extra={"KITE_LOCAL_DB": "1", "LIBSQL_PATH": LDB, "DATA_DIR": LEG})
    check("server with an old workspace starts", ok, open(logname).read()[-1500:])
    check("import logged", "imported 4 files" in open(logname).read(), open(logname).read()[-1500:])
    check("legacy names migrated: 對話 → chats", c.get("/api/files/chats/舊對話·12345678/a.txt").text == "舊 A")
    check("legacy names migrated: 專案/協作 → projects/collab", c.get("/api/files/projects/collab/房間·abcdefgh/b.bin").content == BIG)
    check("other folders / root files / empty folders kept", c.get("/api/files/uploads/u.txt").text == "U"
          and c.get("/api/files/root-old.txt").text.startswith("root file")
          and c.get("/api/files", params={"dir": "projects/報告/空"}).status_code == 200)
    rows = tree_rows(LDB)
    check("temp files and symlinks not imported", not any(".kite_tmp" in k or k.endswith("/link") for k in rows), sorted(rows))
    check("old folder left untouched", sorted(os.listdir(OLDWS)) == _before and os.path.isdir(os.path.join(OLDWS, "對話")))
    c.delete("/api/files/uploads/u.txt")
    stop(p)
    p, c, ok, tmpd, logname = start("legacy2", extra={"KITE_LOCAL_DB": "1", "LIBSQL_PATH": LDB, "DATA_DIR": LEG})
    check("import runs only once (a deleted file does not come back)", ok and c.get("/api/files/uploads/u.txt").status_code == 404
          and "imported" not in open(logname).read())
    stop(p)
finally:
    for pp in PROCS:
        if pp.poll() is None:
            stop(pp)

# ================================================================ 5. 真的 libSQL 伺服器（sqld）
section("TursoConnection 對真的 sqld（Hrana over HTTP）")
SQLD = os.environ.get("KITE_TEST_SQLD", "")
if not SQLD or not os.path.isfile(SQLD):
    print("SKIP sqld tests (set KITE_TEST_SQLD to a libsql-server `sqld` binary)")
else:
    sq_port = free_port()
    sq_dir = os.path.join(TMP, "sqld_data")
    sq = subprocess.Popen([SQLD, "--db-path", sq_dir, "--http-listen-addr", f"127.0.0.1:{sq_port}"],
                          stdout=open(os.path.join(TMP, "sqld.log"), "w"), stderr=subprocess.STDOUT)
    try:
        url = f"http://127.0.0.1:{sq_port}"
        for _ in range(100):
            try:
                httpx.get(url + "/health", timeout=1, trust_env=False)
                break
            except httpx.HTTPError:
                time.sleep(0.1)
        tc = db_mod.TursoConnection(url, "unused")
        cur = tc.cursor()
        cur.execute("CREATE TABLE IF NOT EXISTS bt (k INTEGER, v BLOB)")
        okall = True
        for n in (0, 1, 2, 3, 4, 5, 255, 1024 * 1024, 4 * 1024 * 1024 + 1):
            data = os.urandom(n)
            cur.execute("DELETE FROM bt")
            cur.execute("INSERT INTO bt VALUES (?, ?)", (n, data))
            got = cur.execute("SELECT v FROM bt").fetchall()[0][0]
            if (got or b"") != data:
                okall = False
                print("  mismatch at", n)
        check("blob round-trip through sqld (0..4 MB, all padding lengths)", okall)
        try:
            cur.execute("INSERT INTO bt VALUES (?, ?)", (9, os.urandom(6 * 1024 * 1024)))
            check("sqld refuses a 6 MB value (default 5 MB row limit; why files are chunked)", False)
        except db_mod.TursoError as exc:
            check("sqld refuses a 6 MB value (default 5 MB row limit; why files are chunked)", "too big" in str(exc), exc)
        # 兩個伺服器實例共用同一個 sqld 資料庫（Turso 模式），各自的暫存目錄
        procs2 = []
        turso_env = {"DATABASE_URL": url, "TURSO_AUTH_TOKEN": "unused", "KITE_DB_CHUNK_KB": "1024"}
        p1, c1, ok1, t1, l1 = start("turso1", app=APP_RO, extra=turso_env)
        p2, c2, ok2, t2, l2 = start("turso2", app=APP_RO, extra=turso_env)
        check("two Turso-mode instances start from a read-only app dir with DATA_DIR unset", ok1 and ok2,
              open(l1).read()[-1500:] + open(l2).read()[-1500:])
        check("Turso mode: startup wrote nothing to the temp dir", os.listdir(t1) == [] and os.listdir(t2) == [])
        HUGE = os.urandom(3 * 1024 * 1024 + 17)
        r = c1.post("/api/files/upload", data={"dir": "projects/t"}, files=[("files", ("huge.bin", HUGE, "application/octet-stream"))])
        check("instance 1: upload 3 MB (multi-chunk over Hrana)", r.status_code == 201, r.text)
        check("instance 2: downloads the same bytes", c2.get("/api/files/projects/t/huge.bin").content == HUGE)
        for cc in (c1, c2):
            pr = cc.post("/api/providers", json={"name": "fake", "base_url": LLM, "api_key": "x"}).json()["provider"]
            cc.put("/api/default", json={"provider_id": pr["id"], "model": "gpt-4o"})
        evs = chat(c1, '[[tool:run_shell {"command": "cmp $KITE_WORKSPACE/projects/t/huge.bin $KITE_WORKSPACE/projects/t/huge.bin && echo same > $KITE_WORKSPACE/projects/t/from1.txt"}]]')
        check("instance 1: shell output saved", c2.get("/api/files/projects/t/from1.txt").text == "same\n",
              [e for e in evs if e.get("type") == "tool_result"][:1])
        evs = chat(c2, '[[tool:read_file {"path": "/projects/t/from1.txt"}]]')
        check("instance 2: read_file tool sees it", "same" in json.dumps([e for e in evs if e.get("type") == "tool_result"]))
        r = c2.delete("/api/files/projects/t/huge.bin")
        check("instance 2 deletes; instance 1 sees 404", r.status_code == 200 and c1.get("/api/files/projects/t/huge.bin").status_code == 404)
        for pp in (p1, p2):
            stop(pp)
    finally:
        for pp in PROCS:
            if pp.poll() is None:
                stop(pp)
        sq.terminate()
        sq.wait(10)

for dp, dns, fns in os.walk(APP_RO):
    os.chmod(dp, 0o755)
os.chmod(APP_RO, 0o755)
print("\n" + "=" * 40)
print(f"{passes[0]} PASS, {len(fails)} FAIL")
if fails:
    print("FAILED:\n  " + "\n  ".join(fails))
shutil.rmtree(TMP, ignore_errors=True) if not fails else print(f"(kept {TMP})")
sys.exit(1 if fails else 0)
