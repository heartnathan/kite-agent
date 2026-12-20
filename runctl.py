"""Run control: cancel tokens (Stop button), approval gates (smart permission mode) and the registry of running tasks."""
from __future__ import annotations

import threading
import time


class Cancelled(Exception):
    """The user pressed Stop."""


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
        """Register a function to call on cancel (close connections, kill child processes…). Called immediately if already cancelled."""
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
    """Approval gate for the smart permission mode.

    A tool thread calling request() blocks (no timeout) until:
      - the user presses Allow / Deny in the UI (POST /api/runs/{run_id}/approve → resolve())
      - the user presses Stop, or the run waits for approval with nobody connected past the limit (RunRegistry.reap_orphans) → CancelToken cancelled → treated as denied
    remember=True remembers this category of action (not asked again in this conversation) and calls on_remember(category).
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
            ev.wait()          # deliberately no timeout: wait for the user's decision (the SSE layer keeps sending keepalives)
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
            if item["remember"]:      # other waiting calls of the same category are allowed too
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


class RunLog:
    """Event log of one run (resumable).

    Every event is numbered in order (seq starts at 1) and sent over SSE as `id: <seq>`.
    After a disconnect the client can resume with GET /api/runs/{run_id}/events?after=<seq> (or Last-Event-ID),
    receiving every event exactly once. The log is kept for a while after the run ends (RUN_LOG_TTL).
    """

    def __init__(self, run_id: str, session_id: str | None = None):
        self.run_id = run_id
        self.session_id = session_id
        self._lock = threading.Lock()
        self._events: list[dict] = []
        self._waiters: set = set()
        self.done = False
        self.created_at = time.time()
        self.finished_at: float | None = None
        self.subscribers = 0
        self.detached_since: float | None = time.time()   # since when no client has been watching
        self.last_message_seq = 0                         # seq of the last "message" event

    def append(self, ev: dict) -> int:
        with self._lock:
            if self.done:
                return len(self._events)
            self._events.append(ev)
            seq = len(self._events)
            if isinstance(ev, dict) and ev.get("type") == "message":
                self.last_message_seq = seq
            waiters = list(self._waiters)
        for w in waiters:
            _safe(w)
        return seq

    def finish(self):
        with self._lock:
            if self.done:
                return
            self.done = True
            self.finished_at = time.time()
            waiters = list(self._waiters)
        for w in waiters:
            _safe(w)

    @property
    def last_seq(self) -> int:
        with self._lock:
            return len(self._events)

    def since(self, after: int) -> tuple[list[tuple[int, dict]], bool]:
        """Return (events with seq > after, finished?); both from the same snapshot."""
        after = max(0, int(after or 0))
        with self._lock:
            items = [(i + 1, e) for i, e in enumerate(self._events[after:], start=after)]
            return items, self.done

    def attach(self, waiter) -> None:
        with self._lock:
            self._waiters.add(waiter)
            self.subscribers += 1
            self.detached_since = None

    def detach(self, waiter) -> None:
        with self._lock:
            self._waiters.discard(waiter)
            self.subscribers = max(0, self.subscribers - 1)
            if self.subscribers == 0:
                self.detached_since = time.time()


class RunRegistry:
    """run_id → CancelToken (plus approval gate and event log), used by /api/runs/{id}/cancel, /approve and /events.

    _runs / _gates hold only running tasks; _logs also keeps the event logs of finished tasks (for resuming),
    dropped after log_ttl seconds or beyond max_logs entries.
    """

    def __init__(self, log_ttl: float = 900.0, max_logs: int = 300):
        self._lock = threading.Lock()
        self._runs: dict[str, tuple[CancelToken, float]] = {}
        self._gates: dict[str, ApprovalGate] = {}
        self._logs: dict[str, RunLog] = {}
        self._by_session: dict[str, str] = {}
        self.log_ttl = log_ttl
        self.max_logs = max_logs
        self.orphan_grace: float = 600.0
        self._reaper: threading.Thread | None = None

    def start_reaper(self, interval: float = 0.5):
        """Background cleanup: cancel unattended approval waits and drop expired event logs."""
        with self._lock:
            if self._reaper is not None:
                return
            self._reaper = threading.Thread(target=self._reap_loop, args=(interval,),
                                            daemon=True, name="kite-run-reaper")
        self._reaper.start()

    def _reap_loop(self, interval: float):
        while True:
            time.sleep(interval)
            try:
                self.reap_orphans(self.orphan_grace)
                self.prune()
            except Exception:  # noqa: BLE001
                pass

    def add(self, run_id: str, token: CancelToken, gate: "ApprovalGate | None" = None,
            log: "RunLog | None" = None):
        with self._lock:
            self._runs[run_id] = (token, time.time())
            if gate is not None:
                self._gates[run_id] = gate
            if log is not None:
                self._logs[run_id] = log
                if log.session_id:
                    self._by_session[log.session_id] = run_id
        self.prune()

    def gate(self, run_id: str) -> "ApprovalGate | None":
        with self._lock:
            return self._gates.get(run_id)

    def log(self, run_id: str) -> "RunLog | None":
        with self._lock:
            return self._logs.get(run_id)

    def token(self, run_id: str) -> "CancelToken | None":
        with self._lock:
            item = self._runs.get(run_id)
            return item[0] if item else None

    def exists(self, run_id: str) -> bool:
        with self._lock:
            return run_id in self._runs or run_id in self._logs

    def remove(self, run_id: str):
        """Run finished: no longer cancellable / approvable; the event log is kept for resuming."""
        with self._lock:
            self._runs.pop(run_id, None)
            self._gates.pop(run_id, None)
            for sid, rid in list(self._by_session.items()):
                if rid == run_id:
                    self._by_session.pop(sid, None)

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

    def active_for_session(self, session_id: str) -> "RunLog | None":
        with self._lock:
            rid = self._by_session.get(session_id)
            if rid and rid in self._runs:
                return self._logs.get(rid)
            return None

    def prune(self):
        now = time.time()
        with self._lock:
            done = [(lg.finished_at or 0, rid) for rid, lg in self._logs.items()
                    if lg.done and rid not in self._runs]
            drop = {rid for t, rid in done if now - t > self.log_ttl}
            keep = sorted((x for x in done if x[1] not in drop), reverse=True)
            drop |= {rid for _, rid in keep[self.max_logs:]}
            for rid in drop:
                self._logs.pop(rid, None)

    def reap_orphans(self, grace: float) -> list[str]:
        """Cancel runs waiting for approval with no client connected for more than grace seconds (the pending approval counts as denied).

        Runs that are working (calling the LLM, running tools) finish even when nobody is watching; only runs stuck waiting for a person are stopped,
        so a task never hangs forever after its tab is closed."""
        if grace is None or grace < 0:
            return []
        now = time.time()
        out = []
        with self._lock:
            items = [(rid, tok, self._gates.get(rid), self._logs.get(rid))
                     for rid, (tok, _t) in self._runs.items()]
        for rid, tok, gate, lg in items:
            if gate is None or lg is None or not gate.pending():
                continue
            ds = lg.detached_since
            if ds is not None and now - ds >= grace:
                tok.cancel()
                out.append(rid)
        return out


RUNS = RunRegistry()


def run_cancellable(fn, cancel: "CancelToken | None"):
    """Run a blocking call in a background thread; return immediately on cancel (without waiting for the network read to finish)."""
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
    """Run a blocking generator (e.g. an LLM stream) in a background thread; stop iterating immediately on cancel."""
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
