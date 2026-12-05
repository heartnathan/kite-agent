"""執行控制：取消權杖（停止按鈕）與執行中任務登記表。"""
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


class RunRegistry:
    """run_id → CancelToken，供 /api/runs/{id}/cancel 使用。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._runs: dict[str, tuple[CancelToken, float]] = {}

    def add(self, run_id: str, token: CancelToken):
        with self._lock:
            self._runs[run_id] = (token, time.time())

    def remove(self, run_id: str):
        with self._lock:
            self._runs.pop(run_id, None)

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
