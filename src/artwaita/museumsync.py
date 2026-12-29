"""Keeps the works of the museums that have no live API in the app: they come from snapshots alone.

One museum at a time: its manifest is read; if it names data that is not in the catalog yet, the data file is
downloaded and read in, a few hundred works at a time, and then the works of that museum that the file no longer
has are removed. A museum is looked at again after REFRESH_AFTER_S. The Art Institute of Chicago is not handled
here (see sync.py).

Network and parsing happen in a worker thread; everything else, including the database, stays on the main thread.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
import urllib.error
from collections.abc import Callable, Iterable

from gi.repository import GLib, GObject

from . import snapshot, sources
from .sync import (
    ADDED_EVERY_S,
    ERROR,
    IDLE,
    IMPORT_BATCH,
    MAX_RETRY_S,
    OFFLINE,
    PAUSED,
    REFRESH_AFTER_S,
    RETRY_DELAYS_S,
    SYNCING,
)
from .workers import DaemonExecutor

log = logging.getLogger("artwaita.museumsync")

MISSING = "missing"  # there is no snapshot of this museum to be had (none is published)
# A snapshot that would take away more than half of a museum's works looks like a broken build, not like a museum
# withdrawing them: nothing is removed. Below this many works the share says nothing.
REMOVAL_GUARD_MIN = 100


class MuseumSync(GObject.Object):
    __gsignals__ = {
        "state-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "added": (GObject.SignalFlags.RUN_FIRST, None, (int,)),
        "removed": (GObject.SignalFlags.RUN_FIRST, None, (int,)),
    }

    def __init__(
        self,
        catalog,
        museums: Callable[[], Iterable[str]],
        snapshot_url: str = "",
        protected=lambda: (),
        clock=time.time,
        load=snapshot.download,
        work_dir: str | None = None,
        metered=lambda: False,
        metered_allowed=lambda: False,
        retry_delays: tuple[float, ...] = RETRY_DELAYS_S,
    ):
        """`museums()` gives the keys of the museums that are switched on. `snapshot_url` is the address of the
        AIC's manifest, beside which the others lie; empty means that there are none."""
        super().__init__()
        self._catalog = catalog
        self._museums = museums
        self._url = snapshot_url
        self._protected = protected
        self._clock = clock
        self._load = load
        # A folder of its own: a download begins by clearing the half files it finds, and the AIC's may be running.
        self._work_dir = work_dir or os.path.join(GLib.get_user_cache_dir(), "artwaita", "museums")
        self._metered = metered
        self._metered_allowed = metered_allowed
        self._retry_delays = retry_delays
        self._pool = DaemonExecutor(max_workers=1, name="artwaita-museums")
        # A thread of its own: the preferences must not wait behind a download of many megabytes.
        self._sizes = DaemonExecutor(max_workers=1, name="artwaita-sizes")
        self._queue: list[str] = []
        self._generation = 0  # grows when work is set aside: answers that are still on the way are ignored
        self._timer = 0
        self._stopped = False
        self._active = False
        self._forced = False
        self._reader: snapshot.Reader | None = None
        self._path = ""
        self._manifest: dict = {}
        self._met: set[int] = set()
        self._failures = 0
        self._imported = 0
        self._told_at = 0.0
        self._problem: tuple[str, str] | None = None  # (state, museum) to show once the others are done
        self.state = IDLE
        self.museum = ""  # the one that the state is about

    # ---- what the interface shows -----------------------------------------------

    @property
    def active(self) -> bool:
        return self._active

    @property
    def fraction(self) -> float | None:
        return self._reader.progress if self._reader else None  # None while the file is being downloaded

    def _set_state(self, state: str, museum: str = "") -> None:
        self.state, self.museum = state, museum
        self.emit("state-changed")

    # ---- control ----------------------------------------------------------------

    def _due(self, key: str) -> bool:
        done = float(self._catalog.meta_get(f"museum_done_at:{key}") or 0)
        return not done or self._clock() - done >= REFRESH_AFTER_S

    def start(self, force: bool = False) -> bool:
        """Fetch what is due among the museums that are switched on (everything, with `force`)."""
        if self._stopped or not self._url:
            return False
        self._forced = self._forced or force
        wanted = [k for k in self._museums() if k != sources.AIC and (force or self._due(k))]
        if self._active:
            self._queue.extend(k for k in wanted if k not in self._queue and k != self.museum)
            if force and self.state in (PAUSED, OFFLINE, ERROR):
                self._cancel_timer()
                self._next_try()
            return True
        if not wanted:
            return False
        self._queue, self._problem, self._active = wanted, None, True
        self._next_museum()
        return True

    def update(self) -> None:
        """The set of museums that are switched on has changed."""
        on = set(self._museums())
        self._queue = [k for k in self._queue if k in on]
        if self._problem and self._problem[1] not in on:
            self._problem = None
        if self._active and self.museum not in on:
            self._set_aside()
            self._next_museum()
        elif not self._active and self.museum and self.museum not in on:
            self._set_state(IDLE)
        self.start()

    def stop(self) -> None:
        self._stopped = True
        self._set_aside()
        self._pool.shutdown(wait=False, cancel_futures=True)
        self._sizes.shutdown(wait=False, cancel_futures=True)

    def connection_changed(self) -> None:
        if self._active and self.state == PAUSED and not self._blocked():
            self._next_try()

    def network_changed(self, available: bool) -> None:
        if available and self._active and self.state in (OFFLINE, ERROR) and self._timer:
            self._cancel_timer()
            self._next_try()

    def _blocked(self) -> bool:
        return not self._forced and self._metered() and not self._metered_allowed()

    def _cancel_timer(self) -> None:
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0

    def _set_aside(self) -> None:
        self._generation += 1
        self._cancel_timer()
        self._cleanup()

    def _cleanup(self) -> None:
        if self._reader:
            self._reader.close()
            self._reader = None
        if self._path:
            try:
                os.remove(self._path)
            except OSError:
                pass
            self._path = ""
        self._met = set()

    # ---- one museum ---------------------------------------------------------------

    def _next_museum(self) -> None:
        self._cleanup()
        self._failures = 0
        if not self._queue:
            self._active = self._forced = False
            self._set_state(*(self._problem or (IDLE, "")))
            return
        self.museum = self._queue.pop(0)
        self._next_try()

    def _next_try(self) -> bool:
        self._timer = 0
        if self._stopped:
            return GLib.SOURCE_REMOVE
        key = self.museum
        if self._blocked():
            self._set_state(PAUSED, key)
            return GLib.SOURCE_REMOVE
        self._set_state(SYNCING, key)
        known = self._catalog.meta_get(f"museum_sha256:{key}") or ""
        url = snapshot.manifest_url(self._url, key)
        generation = self._generation
        future = self._pool.submit(self._load, url, self._work_dir, known_sha256=known)
        future.add_done_callback(lambda f: GLib.idle_add(self._downloaded, generation, f))
        return GLib.SOURCE_REMOVE

    def _downloaded(self, generation: int, future) -> bool:
        if self._stopped or generation != self._generation:
            return GLib.SOURCE_REMOVE
        try:
            path, manifest = future.result()
            if not path:  # the catalog has this data already
                self._finished()
                return GLib.SOURCE_REMOVE
            self._path, self._manifest = path, manifest
            self._reader = snapshot.Reader(path, self.museum)
            if self._reader.count != manifest["count"]:
                raise snapshot.SnapshotError("the header and the manifest disagree on the count")
        except Exception as exc:
            self._failed(exc)
            return GLib.SOURCE_REMOVE
        self._met, self._imported, self._told_at = set(), 0, time.monotonic()
        self._read_next()
        return GLib.SOURCE_REMOVE

    def _read_next(self) -> None:
        reader, generation = self._reader, self._generation
        future = self._pool.submit(reader.read_batch, IMPORT_BATCH)
        future.add_done_callback(lambda f: GLib.idle_add(self._batch, generation, f))

    def _batch(self, generation: int, future) -> bool:
        if self._stopped or generation != self._generation:
            return GLib.SOURCE_REMOVE
        try:
            batch = future.result()
            if batch:
                self._imported += self._catalog.upsert(batch)
                self._met.update(art.id for art in batch)
            else:
                self._remove_withdrawn()
                self._finished()
                return GLib.SOURCE_REMOVE
        except Exception as exc:  # a damaged file, or the database (a full disk)
            self._failed(exc)
            return GLib.SOURCE_REMOVE
        if self._imported and time.monotonic() - self._told_at >= ADDED_EVERY_S:
            self._tell()
        self._set_state(SYNCING, self.museum)  # the progress moves
        self._read_next()
        return GLib.SOURCE_REMOVE

    def _tell(self) -> None:
        self._told_at = time.monotonic()
        new, self._imported = self._imported, 0
        if new:
            self.emit("added", new)

    def _remove_withdrawn(self) -> None:
        if self._reader.skipped:  # a work that could not be read must not count as withdrawn
            log.warning("%s: %d records refused, nothing is removed", self.museum, self._reader.skipped)
            return
        have = self._catalog.ids_of(self.museum)
        gone = [i for i in have if i not in self._met]
        if len(gone) > REMOVAL_GUARD_MIN and len(gone) > len(have) / 2:
            log.warning("%s: the snapshot lacks %d of %d works, keeping them", self.museum, len(gone), len(have))
            return
        protected = set(self._protected())  # a favorite stays, as with the AIC
        removed = self._catalog.remove([i for i in gone if i not in protected])
        if removed:
            self.emit("removed", removed)

    def _finished(self) -> None:
        """This museum is up to date."""
        key = self.museum
        values = {f"museum_done_at:{key}": str(self._clock())}
        if self._manifest and self._path:
            values[f"museum_sha256:{key}"] = self._manifest["sha256"]
        self._tell()
        try:
            self._catalog.meta_set(**values)
        except sqlite3.Error as exc:
            log.error("catalog database error: %r", exc)
        self._manifest = {}
        self._next_museum()

    def _failed(self, exc: Exception) -> None:
        key = self.museum
        log.warning("snapshot of %s failed: %r", key, exc)
        self._cleanup()
        code = exc.code if isinstance(exc, urllib.error.HTTPError) else 0
        passing = code == 429 or code >= 500 or (not code and isinstance(exc, OSError))
        if passing:  # the same museum again, later
            delay = self._retry_delays[min(self._failures, len(self._retry_delays) - 1)]
            self._failures += 1
            self._set_state(ERROR if code else OFFLINE, key)
            self._timer = GLib.timeout_add(int(min(delay, MAX_RETRY_S) * 1000), self._next_try)
            return
        self._problem = (MISSING if code == 404 else ERROR, key)
        self._next_museum()

    # ---- sizes, for the preferences ------------------------------------------------

    def sizes(self, callback: Callable[[str, int | None, bool], None]) -> None:
        """Calls callback(key, bytes to download or None, there is no snapshot) for every museum, later."""
        if self._stopped or not self._url:
            return
        for key in sources.SOURCES:
            url = snapshot.manifest_url(self._url, key)
            future = self._sizes.submit(snapshot.fetch_manifest, url)
            future.add_done_callback(lambda f, k=key: GLib.idle_add(self._size, k, f, callback))

    @staticmethod
    def _size(key: str, future, callback) -> bool:
        try:
            callback(key, future.result()["size"], False)
        except Exception as exc:
            callback(key, None, isinstance(exc, urllib.error.HTTPError) and exc.code == 404)
        return GLib.SOURCE_REMOVE
