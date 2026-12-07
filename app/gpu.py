"""One GPU worker; donations first, then dashboard tests, then voice previews."""
from __future__ import annotations

import itertools
import queue
import threading
import time
from concurrent.futures import Future

PRIO_DONATION, PRIO_TEST, PRIO_PREVIEW = 0, 5, 9


class GpuQueue:
    def __init__(self):
        self.q: queue.PriorityQueue = queue.PriorityQueue()
        self.seq = itertools.count()
        self.busy: str | None = None
        self.busy_since: float | None = None
        threading.Thread(target=self._run, name="gpu-worker", daemon=True).start()

    def submit(self, prio: int, fn, *args, label: str = "") -> Future:
        f: Future = Future()
        self.q.put((prio, next(self.seq), f, fn, args, label or getattr(fn, "__name__", "")))
        return f

    def pending(self) -> int:
        return self.q.qsize()

    def _run(self) -> None:
        while True:
            _, _, f, fn, args, label = self.q.get()
            if not f.set_running_or_notify_cancel():
                continue
            self.busy, self.busy_since = label, time.time()
            try:
                f.set_result(fn(*args))
            except BaseException as exc:
                f.set_exception(exc)
            finally:
                self.busy, self.busy_since = None, None
