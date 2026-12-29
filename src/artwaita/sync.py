"""Keeps the local catalog in step with the museum's API, in the background.

The first pass starts from a snapshot of the whole catalog (see snapshot.py): one download of
about 12 MB, read into the database in small steps. After it the museum's API is asked only
about what changed since the snapshot was made, which is a few requests. If there is no snapshot
(none is configured, the host keeps failing, the file is not what its manifest says), the
first pass downloads every artwork page by page instead: about 1,300 requests of 100 works,
and the museum asks for no more than one request per second, so it takes around half an hour.
The pass can be interrupted at any time: the next launch continues where it stopped.
Later passes only look at what changed recently and stop early.

Works that the museum has withdrawn are found by a full pass: every work it meets is noted,
and at the end the museum is asked about each local work that was not met (by id, 100 at a
time). A work is removed only if the museum leaves it out of two answers in a row (one answer
may be cut short), and never on the evidence of an answer that lacks all of many works; the
favorites are never touched. A full pass is repeated every FULL_PASS_AFTER_S, because early-stopping
checks cannot see a withdrawal. With a snapshot, the list that the pass "meets" is the snapshot;
without one, a catalog that already works is not worth the thousand requests of an API pass, so the
pass is put off to the next full-pass time and only the quick check is made.

Network work happens in a worker thread; everything else, including the database,
stays on the main thread.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
import urllib.error
from concurrent.futures import Future

from gi.repository import GLib, GObject

from . import data, net, snapshot
from .catalog import Catalog
from .workers import DaemonExecutor

log = logging.getLogger("artwaita.sync")

REQUEST_INTERVAL_MS = 1100  # the museum asks for at most one request per second
REQUEST_TIMEOUT = 25  # seconds
REFRESH_AFTER_S = 14 * 24 * 3600  # how old a finished catalog may get before the next check
REFRESH_STOP_PAGES = 3  # a refresh stops after this many pages in a row without any change
FULL_PASS_AFTER_S = 180 * 24 * 3600  # how often the whole list is read again to find withdrawn works
VERIFY_BATCH = 100  # works asked about in one request (the API's maximum page size)
VERIFY_GLITCH_MIN = 10  # a batch this big of which the museum knows none looks like a failure, not a purge
IMPORT_BATCH = 250  # works stored in one step: about 5 ms on the main thread, so the window stays smooth
ADDED_EVERY_S = 0.25  # how often the gallery hears of works arriving from the snapshot
SNAPSHOT_RETRIES = 2  # a host that answers with an error is tried this many more times before the API is used
# "Not found" is also tried again, once, from the manifest on. While a new snapshot is published the manifest is
# missing for a second or two (GitHub cannot replace a file in one step), and the data file that an old manifest names
# is deleted a week later: an app caught in either would otherwise be on the API for half an hour. The second try
# reads the manifest again, so it finds the new snapshot. A snapshot that is not there at all (no release yet, a wrong
# address) costs one wait (the first of RETRY_DELAYS_S) before the API is used, and nothing is shown to the user:
# the status stays "Downloading the collection…", because nothing has gone wrong that the user could do anything about.
SNAPSHOT_RETRY_CODES = (404,)
SNAPSHOT_NOT_FOUND_RETRIES = 1
SNAPSHOT_PATIENCE_S = 6 * 3600  # with no answer at all (no connection) the snapshot is waited for this long
RETRY_DELAYS_S = (10, 30, 60, 120, 300)
MAX_RETRY_S = 3600  # no wait is longer than this, whatever the server asks for in Retry-After
MAX_BAD_PAGES = 3  # answers that are not what the API documents, in a row, before giving up

IDLE, SYNCING, OFFLINE, ERROR, PAUSED = "idle", "syncing", "offline", "error", "paused"
WAITING = "waiting"  # no snapshot to be had and the API is not crawled instead: looked for again later
SNAPSHOT, LIST, VERIFY = "snapshot", "list", "verify"  # parts of a full pass: the snapshot, the API's list, the check


def system_metered() -> bool:
    """Does the system say that the connection is metered (a mobile hotspot, a data plan)? False if it cannot tell."""
    try:
        from gi.repository import Gio

        return bool(Gio.NetworkMonitor.get_default().get_network_metered())
    except Exception:  # no monitor, no D-Bus: the same as not knowing
        return False


def fetch_json(url: str) -> dict:
    payload = json.loads(net.fetch(url, "application/json", REQUEST_TIMEOUT))
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError("unexpected API answer")
    return payload


class CatalogSync(GObject.Object):
    __gsignals__ = {
        "state-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "added": (GObject.SignalFlags.RUN_FIRST, None, (int,)),  # number of works that are new
        "removed": (GObject.SignalFlags.RUN_FIRST, None, (int,)),  # number of works taken out of the catalog
    }

    def __init__(
        self,
        catalog: Catalog,
        api_base: str = data.API_BASE,
        interval_ms: int = REQUEST_INTERVAL_MS,
        retry_delays: tuple[float, ...] = RETRY_DELAYS_S,
        clock=time.time,
        fetch=fetch_json,
        protected=lambda: (),
        snapshot_url: str = "",
        load_snapshot=snapshot.download,
        work_dir: str | None = None,
        metered=lambda: False,
        metered_allowed=lambda: False,
        enabled=lambda: True,
        crawl_fallback: bool = True,
    ):
        """`enabled()` tells whether this museum is switched on; if not, no pass is started.

        `protected()` gives the ids of works that must never be removed (the favorites).

        `metered()` tells whether the connection is metered right now, and `metered_allowed()` whether the user
        lets the collection be downloaded over such a connection. See _blocked_by_metered().

        `snapshot_url` is the address of a snapshot's manifest; empty means there is none.

        `crawl_fallback`: without a snapshot, read the whole collection from the API (some 1,300 requests). The app
        says no, as the museum asks not to be scraped; it waits for the snapshot instead."""
        super().__init__()
        self._catalog = catalog
        self._api_base = api_base
        self._interval_ms = interval_ms
        self._retry_delays = retry_delays
        self._clock = clock
        self._fetch = fetch
        self._protected = protected
        self._enabled = enabled
        self._crawl_fallback = crawl_fallback
        self._generation = 0  # grows when a pass is set aside: answers that are still on the way are ignored
        self._snapshot_url = snapshot_url
        self._load_snapshot = load_snapshot
        self._work_dir = work_dir or os.path.join(GLib.get_user_cache_dir(), "artwaita")
        self._reader: snapshot.Reader | None = None  # the snapshot that is being read into the database
        self._snapshot_path = ""
        self._snapshot_manifest: dict = {}
        self._imported = 0  # works new to the gallery that it has not been told of yet
        self._told_at = 0.0
        self._metered = metered
        self._metered_allowed = metered_allowed
        self._metered_ok = False  # this pass was asked for by the user (Refresh Collection): it goes on anyway
        self._pool = DaemonExecutor(max_workers=1, name="artwaita-sync")  # daemon: quitting never waits for a request
        self._timer = 0
        self._active = False
        self._stopped = False
        self._mode = "full"  # "full": every page; "refresh": only until nothing changes any more
        self._phase = LIST
        self._tracked = False  # the full pass noted every work it met (a pass begun by an older version did not)
        self._batch: list[int] = []  # the works being asked about in the verify phase
        self._doubt: set[int] = set()  # works the museum left out of one answer: removed only if left out again
        self._snapshot_errors = 0  # answers of the snapshot host that were server errors or "not found"
        self._offline_since = 0.0  # when the snapshot host first gave no answer at all (0: it did)
        self._page = 1
        self._total_pages = 0
        self._unchanged = 0
        self._failures = 0
        self._bad = 0
        self._requested_at = 0.0
        self.state = IDLE
        self.error = ""

    # ---- what the interface shows ----------------------------------------------

    @property
    def active(self) -> bool:
        return self._active

    @property
    def mode(self) -> str:
        # The check for withdrawn works is shown like any quiet check, not as a download.
        return "refresh" if self._phase == VERIFY else self._mode

    @property
    def fraction(self) -> float | None:
        """How much of a full download is done (0..1), or None when it cannot be told."""
        if not self._active:
            return None
        if self._phase == SNAPSHOT:
            return self._reader.progress if self._reader else None  # None while it is being downloaded
        if self._mode != "full" or self._phase != LIST or self._total_pages <= 0:
            return None
        return min(1.0, (self._page - 1) / self._total_pages)

    def _set_state(self, state: str, error: str = "") -> None:
        self.state = state
        self.error = error
        self.emit("state-changed")

    # ---- control ----------------------------------------------------------------

    def start(self, force: bool = False) -> bool:
        """Continue an unfinished pass, or begin one if the catalog is old (or `force`).

        Returns True if a pass is now running."""
        if self._stopped or not self._enabled():  # stop() is for good: a request now would wait for ever
            return False
        if self._active:
            if force and self.state == PAUSED:  # "Refresh Collection" while it waits for a better connection
                self._metered_ok = True
                self.connection_changed()
            return True
        self._cancel_timer()  # a later look for the snapshot, if one is waiting
        self._metered_ok = force
        meta = self._catalog.meta_get
        now = self._clock()
        done_at = float(meta("sync_done_at") or 0)
        full_at = float(meta("sync_full_at") or done_at)  # catalogs of older versions have no full_at
        saved_page = int(meta("sync_next_page") or 0)
        saved_mode = meta("sync_mode") or "full"
        saved_phase = meta("sync_phase")
        self._tracked = meta("sync_tracked") == "1"
        # A pass that notes the works it meets (a full pass, or the quick check after a snapshot) is never
        # thrown away by a forced start: starting again would repeat what may be half an hour of requests.
        if saved_phase in (VERIFY, SNAPSHOT) or (saved_page and (not force or saved_mode == "full" or self._tracked)):
            self._mode = saved_mode
            self._page = saved_page or 1
            self._phase = saved_phase if saved_phase in (VERIFY, SNAPSHOT) else LIST
        elif force or not done_at or now - done_at >= REFRESH_AFTER_S:
            self._mode = "full" if not done_at or now - full_at >= FULL_PASS_AFTER_S else "refresh"
            self._page = 1
            self._tracked = self._mode == "full"
            self._phase = SNAPSHOT if self._tracked and self._snapshot_url else LIST
            if self._tracked:
                self._catalog.pass_reset()  # this pass starts noting the works it meets
            self._catalog.meta_set(
                sync_next_page="1",
                sync_mode=self._mode,
                sync_phase=SNAPSHOT if self._phase == SNAPSHOT else None,
                sync_tracked="1" if self._tracked else None,
            )
        else:
            return False  # recent enough
        if not self._crawl_fallback and self._snapshot_url and self._mode == "full" and self._phase == LIST:
            # a pass of an earlier version that was reading the whole list: take the snapshot instead
            self._phase, self._page, self._tracked = SNAPSHOT, 1, True
            self._catalog.pass_reset()
            self._catalog.meta_set(sync_next_page="1", sync_mode="full", sync_phase=SNAPSHOT, sync_tracked="1")
        self._total_pages = int(meta("sync_total_pages") or 0)
        self._unchanged = self._failures = self._bad = 0
        self._doubt, self._snapshot_errors, self._offline_since = set(), 0, 0.0
        self._active = True
        self._set_state(SYNCING)
        self._request()
        return True

    def suspend(self) -> None:
        """Set the running pass aside (the museum was switched off). What it has noted stays in the catalog, so
        start() goes on from there."""
        if not self._active:
            self._cancel_timer()  # the museum was switched off while the snapshot was waited for
            return
        self._generation += 1
        self._cancel_timer()
        self._cleanup_snapshot()
        self._active = False
        self._set_state(IDLE)

    def stop(self) -> None:
        self._stopped = True
        self._cancel_timer()
        self._pool.shutdown(wait=False, cancel_futures=True)

    def connection_changed(self) -> None:
        """The connection became metered or stopped being so, or the setting changed: a pass that waits goes on
        if it may now."""
        if self._active and self.state == PAUSED and not self._blocked_by_metered():
            self._set_state(SYNCING)
            self._request()

    def _blocked_by_metered(self) -> bool:
        """Is this the kind of work that waits for a connection that is not metered?

        Only what is big: the snapshot (about 12 MB) and, without one, the pages of a full pass (about 1,300
        requests). The quick checks, a few requests, are made anyway, and so is a pass that the user asked for."""
        heavy = self._mode == "full" and self._phase in (SNAPSHOT, LIST)
        return heavy and not self._metered_ok and self._metered() and not self._metered_allowed()

    def network_changed(self, available: bool) -> None:
        """Called when the connection comes back: no need to wait for the next retry."""
        if available and self._active and self.state in (OFFLINE, ERROR) and self._timer:
            self._cancel_timer()
            self._timer = GLib.timeout_add_seconds(2, self._request)

    # ---- the loop -----------------------------------------------------------------

    def _cancel_timer(self) -> None:
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0

    def _request(self) -> bool:
        self._timer = 0
        if self._stopped:
            return GLib.SOURCE_REMOVE
        if self._blocked_by_metered():
            if self.state != PAUSED:
                log.info("the connection is metered: the download of the collection waits")
                self._set_state(PAUSED)
            return GLib.SOURCE_REMOVE  # connection_changed() takes it up again
        page = self._page
        if self._phase == SNAPSHOT:
            return self._request_snapshot(page)
        if self._phase == VERIFY:
            self._batch = self._catalog.unseen(VERIFY_BATCH)
            if not self._batch:
                self._finish_pass()
                return GLib.SOURCE_REMOVE
            ids = ",".join(map(str, self._batch))
            url = f"{self._api_base}/artworks?ids={ids}&limit={len(self._batch)}&fields={data.API_FIELDS}"
        else:
            url = f"{self._api_base}/artworks?page={page}&limit={data.API_PAGE_SIZE}&fields={data.API_FIELDS}"
        self._requested_at = time.monotonic()
        try:
            future = self._pool.submit(self._fetch, url)
        except RuntimeError:  # the pool was shut down
            return GLib.SOURCE_REMOVE
        generation = self._generation
        future.add_done_callback(lambda f: GLib.idle_add(self._on_response, page, f, generation))
        return GLib.SOURCE_REMOVE

    def _on_response(self, page: int, future: Future, generation: int) -> bool:
        if self._stopped or not self._active or page != self._page or generation != self._generation:
            return GLib.SOURCE_REMOVE
        try:
            payload = future.result()
        except Exception as exc:  # classified below
            self._on_failure(exc)
            return GLib.SOURCE_REMOVE
        try:
            if self._phase == SNAPSHOT:
                self._begin_import(*payload)
            elif self._phase == VERIFY:
                self._apply_verify(payload)
            else:
                self._apply(page, payload)
        except sqlite3.Error as exc:  # e.g. the disk is full: nothing more can be stored
            log.error("catalog database error: %r", exc)
            self._active = False
            self._set_state(ERROR, str(exc))
        except Exception as exc:  # whatever is wrong with the answer: counted and retried, never a silent stall
            self._on_failure(ValueError(f"unexpected API answer: {exc!r}"))
        return GLib.SOURCE_REMOVE

    def _apply(self, page: int, payload: dict) -> None:
        items = payload["data"]
        pagination = payload.get("pagination") or {}
        if not isinstance(pagination, dict):
            raise ValueError("pagination is not an object")
        total_pages = int(pagination.get("total_pages") or 0)
        if total_pages <= 0:
            if page > 1:  # only a one-page answer may come without it; later it would cut the list short
                raise ValueError(f"page {page} came without total_pages")
            total_pages = page
        if not items and page < total_pages:  # a hole in the list, not its end: retried, never taken as "done"
            raise ValueError(f"page {page} of {total_pages} is empty")
        artworks = [art for art in map(data.parse_api_item, items) if art]

        known = self._catalog.updated_at_of([a.id for a in artworks])
        changed = any(known.get(a.id) != a.updated_at for a in artworks)
        self._unchanged = 0 if changed else self._unchanged + 1
        quiet = self._mode == "refresh" and self._unchanged >= REFRESH_STOP_PAGES
        complete = page >= total_pages or quiet  # the list is read as far as it needs to be
        finished = complete  # an empty page before the end was refused above
        # A pass that notes the works it meets is complete: what it did not meet must still be checked.
        sweep = self._tracked and complete and bool(items)

        meta: dict[str, str | None] = {"sync_total_pages": str(total_pages)}
        if sweep:
            meta.update(sync_next_page=None, sync_phase=VERIFY)
        elif finished:
            meta.update(sync_done_at=str(self._clock()), sync_next_page=None, sync_mode=None, sync_tracked=None)
        else:
            meta["sync_next_page"] = str(page + 1)
        new = self._catalog.upsert(artworks, meta=meta, seen=self._tracked)

        self._failures = self._bad = 0
        self._total_pages = total_pages
        self._page = page + 1
        if new:
            self.emit("added", new)
        if sweep:
            self._catalog.pass_mark(self._protected())  # the favorites are never candidates for removal
            self._phase = VERIFY
            if not self._catalog.unseen(1):
                self._finish_pass()  # nothing to check: the usual case
                return
        elif finished:
            self._active = False
            self._set_state(IDLE)
            return
        self._set_state(SYNCING)
        self._schedule_next()

    def _schedule_next(self) -> None:
        wait = max(0, self._interval_ms - int((time.monotonic() - self._requested_at) * 1000))
        self._timer = GLib.timeout_add(wait, self._request)

    def _apply_verify(self, payload: dict) -> None:
        """The museum's answer about the works that a full pass did not meet."""
        asked = set(self._batch)
        found: dict[int, dict] = {}
        for raw in payload["data"]:
            art_id = int(raw["id"])
            if art_id not in asked:
                raise ValueError("the answer has works that were not asked for")  # `ids` was ignored
            found[art_id] = raw
        alive = [art for art in map(data.parse_api_item, found.values()) if art]
        if len(asked) >= VERIFY_GLITCH_MIN and not alive:
            # Not one of many works is known to the museum: more likely a failure than a purge.
            # Keep them; the next full pass looks at them again.
            log.warning("the museum knows none of %d works, keeping them", len(asked))
            self._catalog.pass_mark(asked)
            self._doubt -= asked
            gone: list[int] = []
        else:
            alive_ids = {a.id for a in alive}
            # The favorites are read again here, not only when the pass began: one added while the check
            # runs must be safe too. Kept works count as met, or the check would ask about them forever.
            protected = set(self._protected()) & asked
            missing = [i for i in self._batch if i not in alive_ids and i not in protected]
            # One answer is not proof: it may have been cut short (a few works out of a hundred are still
            # "missing"). A work is removed only when it is left out a second time; the first time it only
            # stays unmet, so the next request asks about it again.
            gone = [i for i in missing if i in self._doubt]
            self._doubt = (self._doubt - asked) | (set(missing) - set(gone))
            self._catalog.upsert(alive, seen=True)  # still there: refreshed, and met
            self._catalog.pass_mark(protected)
        removed = self._catalog.remove(gone)
        self._failures = self._bad = 0
        if removed:
            self.emit("removed", removed)
        self._set_state(SYNCING)
        self._schedule_next()

    def _finish_pass(self) -> None:
        """A full pass is complete: the list was read and everything that was missing was checked."""
        now = str(self._clock())
        self._catalog.meta_set(
            sync_done_at=now, sync_full_at=now, sync_next_page=None, sync_mode=None, sync_phase=None, sync_tracked=None
        )
        self._catalog.pass_reset()
        self._phase = LIST
        self._tracked = False
        self._batch = []
        self._doubt = set()
        self._active = False
        self._set_state(IDLE)

    # ---- the snapshot -------------------------------------------------------------

    def _request_snapshot(self, page: int) -> bool:
        if not self._snapshot_url:
            self._skip_snapshot("none is configured")
            return GLib.SOURCE_REMOVE
        try:
            future = self._pool.submit(self._load_snapshot, self._snapshot_url, self._work_dir)
        except RuntimeError:  # the pool was shut down
            return GLib.SOURCE_REMOVE
        generation = self._generation
        future.add_done_callback(lambda f: GLib.idle_add(self._on_response, page, f, generation))
        return GLib.SOURCE_REMOVE

    def _begin_import(self, path: str, manifest: dict) -> None:
        """The snapshot is downloaded and checked: read it into the catalog, a few hundred works at a time."""
        self._snapshot_path = path
        self._snapshot_manifest = manifest
        try:
            self._reader = snapshot.Reader(path)
            if self._reader.count != manifest["count"]:
                raise snapshot.SnapshotError("the header and the manifest disagree on the count")
        except snapshot.SnapshotError as exc:
            self._skip_snapshot(exc)
            return
        self._imported, self._told_at = 0, time.monotonic()
        self._failures = self._bad = 0
        self._snapshot_errors, self._offline_since = 0, 0.0
        self._set_state(SYNCING)
        self._import_next()

    def _import_next(self) -> None:
        reader = self._reader
        try:
            future = self._pool.submit(reader.read_batch, IMPORT_BATCH)  # reading and parsing off the main thread
        except RuntimeError:
            return
        future.add_done_callback(lambda f: GLib.idle_add(self._on_batch, reader, f))

    def _on_batch(self, reader: snapshot.Reader, future: Future) -> bool:
        if self._stopped or not self._active or reader is not self._reader:
            return GLib.SOURCE_REMOVE
        try:
            batch = future.result()
        except Exception as exc:  # SnapshotError: the file is damaged
            self._skip_snapshot(exc)
            return GLib.SOURCE_REMOVE
        if not batch:
            self._finish_import()
            return GLib.SOURCE_REMOVE
        try:
            self._imported += self._catalog.upsert(batch, seen=True)
        except sqlite3.Error as exc:
            log.error("catalog database error: %r", exc)
            self._cleanup_snapshot()
            self._active = False
            self._set_state(ERROR, str(exc))
            return GLib.SOURCE_REMOVE
        if self._imported and time.monotonic() - self._told_at >= ADDED_EVERY_S:
            self._tell_gallery()
        self._set_state(SYNCING)  # the progress moves
        self._import_next()
        return GLib.SOURCE_REMOVE

    def _tell_gallery(self) -> None:
        self._told_at = time.monotonic()
        new, self._imported = self._imported, 0
        if new:
            self.emit("added", new)

    def _finish_import(self) -> None:
        """Everything in the snapshot is in the catalog. What changed since it was made is one quick check away."""
        manifest = self._snapshot_manifest
        log.info("snapshot of %s read: %d works, %d refused", manifest["created"], manifest["count"], self._reader.skipped)
        self._cleanup_snapshot()
        self._tell_gallery()
        self._mode, self._phase, self._page, self._unchanged = "refresh", LIST, 1, 0
        self._catalog.meta_set(
            sync_phase=None, sync_mode="refresh", sync_next_page="1", snapshot_created=manifest["created"]
        )
        self._set_state(SYNCING)
        self._request()

    def _skip_snapshot(self, reason) -> None:
        """No snapshot can be had: go on without it."""
        log.warning("not using a snapshot: %s", reason)
        self._cleanup_snapshot()
        self._failures = self._bad = 0
        self._snapshot_errors, self._offline_since = 0, 0.0
        self._catalog.pass_reset()
        if float(self._catalog.meta_get("sync_done_at") or 0) > 0:
            # The catalog works already, so a thousand requests are not worth it. Only the quick check is made,
            # and the next full-pass time (sync_full_at is left as it is) looks for a snapshot again.
            self._tracked, self._mode = False, "refresh"
            self._catalog.meta_set(sync_mode="refresh", sync_tracked=None, sync_phase=None, sync_next_page="1")
        elif not self._crawl_fallback and self._snapshot_url:
            # Never read the whole collection through the API. The pass stays noted: start() takes it up again.
            self._cancel_timer()
            self._active = False
            self._timer = GLib.timeout_add(MAX_RETRY_S * 1000, self._look_again)
            self._set_state(WAITING, str(reason))
            return
        else:
            self._catalog.meta_set(sync_phase=None)  # the first pass reads the whole list, page by page
        self._phase, self._page, self._unchanged = LIST, 1, 0
        self._set_state(SYNCING)
        self._request()

    def _look_again(self) -> bool:
        self._timer = 0
        self.start()
        return GLib.SOURCE_REMOVE

    def _cleanup_snapshot(self) -> None:
        if self._reader:
            self._reader.close()
            self._reader = None
        if self._snapshot_path:
            try:
                os.remove(self._snapshot_path)
            except OSError:
                pass
            self._snapshot_path = ""

    def _on_failure(self, exc: Exception) -> None:
        log.warning("catalog page %s failed: %r", self._page, exc)
        if self._phase == SNAPSHOT and self._give_up_snapshot(exc):
            self._skip_snapshot(exc)
            return
        if isinstance(exc, urllib.error.HTTPError):
            if exc.code == 429 or exc.code >= 500 or (self._phase == SNAPSHOT and exc.code in SNAPSHOT_RETRY_CODES):
                retry_after = exc.headers.get("Retry-After", "") if exc.headers else ""
                delay = None
                if retry_after.isascii() and retry_after.isdigit():
                    # Never sooner than the normal pace (Retry-After: 0 would be a loop of requests), and
                    # never later than MAX_RETRY_S (a huge number would not even fit in a timer).
                    delay = max(int(retry_after), self._interval_ms / 1000)
                # A snapshot that is "not found" is waited for quietly: it is probably not published, and the API takes over.
                quiet = self._phase == SNAPSHOT and exc.code in SNAPSHOT_RETRY_CODES
                self._retry(SYNCING if quiet else ERROR, f"HTTP {exc.code}", delay)
            else:
                # The museum refuses this page: asking again would not help.
                self._active = False
                self._set_state(ERROR, f"HTTP {exc.code}")
        elif isinstance(exc, OSError):  # no connection, DNS, timeout
            self._retry(OFFLINE, str(exc))
        else:  # an answer that is not what the API documents
            self._bad += 1
            if self._bad >= MAX_BAD_PAGES:
                self._active = False
                self._set_state(ERROR, str(exc))
            else:
                self._retry(ERROR, str(exc))

    def _give_up_snapshot(self, exc: Exception) -> bool:
        """Should the API be used instead of the snapshot? (If not, the failure is retried as usual.)

        - The host refuses (4xx): yes, at once. It answers with a server error: a few more tries. That the
          file is not there (SNAPSHOT_RETRY_CODES): one more try, which reads the manifest again.
        - The host gives no answer at all (no connection, DNS, timeout): the API would not answer either,
          and a snapshot is worth waiting for (the alternative is half an hour of requests once the
          connection is back). Only after SNAPSHOT_PATIENCE_S of silence is it given up, in case just
          that host is out of reach.
        - Anything else (an unusable file, a full disk): yes."""
        if isinstance(exc, urllib.error.HTTPError):
            self._offline_since = 0.0
            if exc.code < 500 and exc.code != 429 and exc.code not in SNAPSHOT_RETRY_CODES:
                return True
            self._snapshot_errors += 1
            limit = SNAPSHOT_NOT_FOUND_RETRIES if exc.code in SNAPSHOT_RETRY_CODES else SNAPSHOT_RETRIES
            return self._snapshot_errors > limit
        if isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError)):
            now = self._clock()
            if not self._offline_since:
                self._offline_since = now
                return False
            return now - self._offline_since >= SNAPSHOT_PATIENCE_S
        return True

    def _retry(self, state: str, error: str, delay: float | None = None) -> None:
        if delay is None:
            delay = self._retry_delays[min(self._failures, len(self._retry_delays) - 1)]
        delay = max(0.0, min(delay, MAX_RETRY_S))
        self._failures += 1
        self._set_state(state, error)
        self._timer = GLib.timeout_add(int(delay * 1000), self._request)
