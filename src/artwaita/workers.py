"""A small pool of daemon threads for network work.

`concurrent.futures.ThreadPoolExecutor` starts non-daemon threads, and the interpreter waits for
every one of them before it exits, even after `shutdown(wait=False, cancel_futures=True)`. A request
that is still on its way (up to REQUEST_TIMEOUT or the snapshot TIMEOUT) would keep a window that
the user has closed alive for that long. Daemon threads are simply dropped at exit.

What a job leaves behind (a half-written `.part` or `.tmp` file) is cleaned up by the next start.
No GTK in this module.
"""

from __future__ import annotations

import queue
import threading
from concurrent.futures import Future


class DaemonExecutor:
    """The part of ThreadPoolExecutor that the app uses: submit() and shutdown()."""

    def __init__(self, max_workers: int = 1, name: str = "artwaita-worker"):
        self._max = max(1, max_workers)
        self._name = name
        self._queue: queue.SimpleQueue = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._closed = False

    def submit(self, fn, /, *args, **kwargs) -> Future:
        future: Future = Future()
        with self._lock:
            if self._closed:
                raise RuntimeError("cannot schedule new futures after shutdown")
            self._queue.put((future, fn, args, kwargs))
            if len(self._threads) < self._max:
                thread = threading.Thread(
                    target=self._run, name=f"{self._name}-{len(self._threads)}", daemon=True
                )
                self._threads.append(thread)
                thread.start()
        return future

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            future, fn, args, kwargs = item
            if not future.set_running_or_notify_cancel():
                continue  # cancelled while it waited
            try:
                result = fn(*args, **kwargs)
            except BaseException as exc:  # handed to whoever holds the future
                future.set_exception(exc)
            else:
                future.set_result(result)
            del item, future, fn, args, kwargs

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        """Accept no more jobs. With `cancel_futures`, jobs that have not begun are cancelled;
        a job that is running is left to finish (or to be dropped when the process exits)."""
        with self._lock:
            self._closed = True
            threads = list(self._threads)
        if cancel_futures:
            while True:
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    break
                if item is not None:
                    item[0].cancel()
        for _ in threads:
            self._queue.put(None)
        if wait:
            for thread in threads:
                thread.join()
