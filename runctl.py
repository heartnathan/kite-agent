"""執行控制：取消權杖（停止按鈕）、核准閘門（智能權限模式）與執行中任務登記表。"""
from __future__ import annotations

import threading
import time


class Cancelled(Exception):
    """使用者按下停止。"""


class CancelToken:
    def __init__(self, parent: "CancelToken | None" = None):
        self._ev = threading.Event()
        self._lock = threading.Lock()
        self._closers: dict[int, callable] = {}
        self._n = 0
        if parent is not None:
            parent.register(self.cancel)

    def is_set(self) -> bool:
        return self._ev.is_set()

    def raise_if(self):
        if self._ev.is_set():
            raise Cancelled()

    def wait(self, seconds: float) -> bool:
        return self._ev.wait(seconds)

    def register(self, fn) -> int:
        """登記取消時要呼叫的函式（關閉連線、殺掉子行程…）。已取消則立刻呼叫。"""
        with self._lock:
            self._n += 1
            hid = self._n
            self._closers[hid] = fn
            already = self._ev.is_set()
        if already:
            _safe(fn)
        return hid

    def unregister(self, hid: int):
        with self._lock:
            self._closers.pop(hid, None)

    def cancel(self):
        with self._lock:
            if self._ev.is_set():
                return
            self._ev.set()
            fns = list(self._closers.values())
        for fn in fns:
            _safe(fn)


def _safe(fn):
    try:
        fn()
    except Exception:  # noqa: BLE001
        pass


class ApprovalGate:
    """智能權限模式的核准閘門。

    工具執行緒呼叫 request() 後會阻塞等待（不設逾時），直到：
      - 使用者在前端按「允許 / 拒絕」（POST /api/runs/{run_id}/approve → resolve()）
      - 使用者按停止或用戶端斷線（CancelToken 取消）→ 視為拒絕
    remember=True 會記住這一類操作（本對話之後不再詢問），並呼叫 on_remember(category)。
    """

    def __init__(self, run_id: str, emit, cancel: "CancelToken", remembered=None,
                 on_remember=None):
        self.run_id = run_id
        self.emit = emit
        self.cancel = cancel
        self.remembered: set[str] = {str(c) for c in (remembered or []) if c}
        self.on_remember = on_remember
        self._lock = threading.Lock()
        self._pending: dict[str, dict] = {}

    def is_remembered(self, category: str) -> bool:
        with self._lock:
            return category in self.remembered

    def request(self, call_id: str, tool: str, arguments, reason: str, category: str,
                **extra) -> bool:
        if self.is_remembered(category):
            return True
        if self.cancel.is_set():
            return False
        ev = threading.Event()
        with self._lock:
            key = call_id or f"ap_{len(self._pending)}"
            n = 2
            while key in self._pending:
                key = f"{call_id}_{n}"
                n += 1
            item = {"event": ev, "allow": False, "remember": False, "category": category}
            self._pending[key] = item
        hid = self.cancel.register(lambda: self.resolve(key, False, False, by="cancel"))
        self.emit({"type": "approval_request", "run_id": self.run_id, "call_id": key,
                   "tool": tool, "arguments": arguments, "reason": reason,
                   "category": category, **extra})
        try:
            ev.wait()          # 刻意不設逾時：等使用者決定（keepalive 由 SSE 層持續送出）
        finally:
            self.cancel.unregister(hid)
            with self._lock:
                self._pending.pop(key, None)
        return bool(item["allow"])

    def resolve(self, call_id: str, allow: bool, remember: bool = False, by: str = "user") -> bool:
        with self._lock:
            item = self._pending.get(call_id)
            if item is None or item["event"].is_set():
                return False
            allow = bool(allow) and not self.cancel.is_set()
            item["allow"], item["remember"] = allow, bool(remember and allow)
            targets = [(call_id, item)]
            new_cat = None
            if item["remember"] and item["category"] not in self.remembered:
                new_cat = item["category"]
                self.remembered.add(new_cat)
            if item["remember"]:      # 同類別、正在等待的其他呼叫一併允許
                for k, it in self._pending.items():
                    if k != call_id and it["category"] == item["category"] and not it["event"].is_set():
                        it["allow"] = True
                        targets.append((k, it))
        for k, it in targets:
            self.emit({"type": "approval_result", "run_id": self.run_id, "call_id": k,
                       "allow": it["allow"], "remember": k == call_id and it["remember"], "by": by})
            it["event"].set()
        if new_cat:
            self.emit({"type": "approval_remembered", "run_id": self.run_id, "category": new_cat})
            if self.on_remember:
                _safe(lambda: self.on_remember(new_cat))
        return True

    def pending(self) -> list[str]:
        with self._lock:
            return list(self._pending)


class RunRegistry:
    """run_id → CancelToken（與核准閘門），供 /api/runs/{id}/cancel、/approve 使用。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._runs: dict[str, tuple[CancelToken, float]] = {}
        self._gates: dict[str, ApprovalGate] = {}

    def add(self, run_id: str, token: CancelToken, gate: "ApprovalGate | None" = None):
        with self._lock:
            self._runs[run_id] = (token, time.time())
            if gate is not None:
                self._gates[run_id] = gate

    def gate(self, run_id: str) -> "ApprovalGate | None":
        with self._lock:
            return self._gates.get(run_id)

    def remove(self, run_id: str):
        with self._lock:
            self._runs.pop(run_id, None)
            self._gates.pop(run_id, None)

    def cancel(self, run_id: str) -> bool:
        with self._lock:
            item = self._runs.get(run_id)
        if not item:
            return False
        item[0].cancel()
        return True

    def active(self) -> list[str]:
        with self._lock:
            return list(self._runs)


RUNS = RunRegistry()


def run_cancellable(fn, cancel: "CancelToken | None"):
    """在背景執行緒跑會阻塞的呼叫；取消時立刻返回（不必等網路讀取結束）。"""
    if cancel is None:
        return fn()
    cancel.raise_if()
    box: dict = {}
    done = threading.Event()

    def worker():
        try:
            box["v"] = fn()
        except BaseException as exc:  # noqa: BLE001
            box["e"] = exc
        finally:
            done.set()

    threading.Thread(target=worker, daemon=True).start()
    while not done.wait(0.1):
        if cancel.is_set():
            raise Cancelled()
    if "e" in box:
        raise box["e"]
    return box["v"]


def iter_cancellable(make_iter, cancel: "CancelToken | None"):
    """把會阻塞的生成器（例如 LLM 串流）放到背景執行緒；取消時立刻停止迭代。"""
    if cancel is None:
        yield from make_iter()
        return
    import queue as _queue
    q: _queue.Queue = _queue.Queue()
    _END = object()

    def worker():
        try:
            for item in make_iter():
                q.put(("v", item))
                if cancel.is_set():
                    break
        except BaseException as exc:  # noqa: BLE001
            q.put(("e", exc))
        finally:
            q.put(("v", _END))

    threading.Thread(target=worker, daemon=True).start()
    while True:
        try:
            kind, item = q.get(timeout=0.1)
        except _queue.Empty:
            if cancel.is_set():
                raise Cancelled()
            continue
        if kind == "e":
            if cancel.is_set():
                raise Cancelled()
            raise item
        if item is _END:
            cancel.raise_if()
            return
        yield item
