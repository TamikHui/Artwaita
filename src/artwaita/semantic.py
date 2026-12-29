"""Search by description, as the rest of the app sees it: switched on by the user, then it takes care of itself.

    off ──enable()──▶ downloading the model ──▶ preparing (a vector for every work, in the background) ──▶ ready

* The model (about 346 MB) is downloaded once, when the user asks, into the user's data folder. Nothing happens
  before that, and nothing is started by default.
* After that every work gets a vector, a few at a time, at a low priority, between pauses that are as long as the
  work itself (three times as long while the collection is being downloaded, `busy`), and not while the system is
  saving power (`hold`). The search works on the part that is done. New and changed works are picked up by `wake()`.
* A search runs on the worker: the words of the query find some works, the model finds others by meaning, and
  vectorindex.rank() puts them in one list. The model is loaded when it is first needed and let go after a while.
* All the database work is done on the main thread, all the heavy work on one worker thread. GLib, no GTK.

Everything the user should see is in `state`, `fraction` and `status_text()`; `available` says whether the feature
exists in this build at all (the packages are there and the model is pinned): when it does not, nothing mentions it.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
import urllib.error
from collections.abc import Callable

from gi.repository import GLib, GObject

from . import data, embedding, modelstore, net
from .catalog import Catalog
from .i18n import _
from .workers import DaemonExecutor

log = logging.getLogger(__name__)

OFF, UNAVAILABLE, DOWNLOADING, PAUSED, PREPARING, READY, ERROR = (
    "off", "unavailable", "downloading", "paused", "preparing", "ready", "error",
)  # fmt: skip
BATCH = 16  # works per step of the indexing
EMBED_THREADS = 2  # threads of the ONNX Runtime: the work is in the background, not on every core
FAST_THREADS_MAX = 8  # the fast mode takes more threads, but more than this rarely helps a model of this size
DUTY = 1.0  # after a step that took t seconds the next waits DUTY × t: the indexing takes half of the time it could
IDLE_UNLOAD_S = 120  # the model leaves the memory after this long without a use
BUSY_SLOWDOWN = 3  # while the collection is downloading the pauses between steps are this many times longer
HOLD_RETRY_MS = 5000  # how often a held-back indexing looks again
EMIT_EVERY_S = 0.5  # how often the progress is announced
LOAD_BLOCK = 2000  # vectors read from the database at a time while loading: a few milliseconds each
LOAD_SLICE_S = 0.008  # how long one step of loading the vectors keeps the main thread (at least one block)
POLL_MS = 300


def embed_threads(fast: bool) -> int:
    """Threads for the model: few in the background; in the fast mode all the processors but one."""
    if not fast:
        return EMBED_THREADS
    try:
        processors = len(os.sched_getaffinity(0))
    except AttributeError:  # not Linux
        processors = os.cpu_count() or EMBED_THREADS
    return min(FAST_THREADS_MAX, max(EMBED_THREADS, processors - 1))


class SemanticSearch(GObject.Object):
    __gsignals__ = {"state-changed": (GObject.SignalFlags.RUN_FIRST, None, ())}

    def __init__(
        self,
        catalog: Catalog,
        store: modelstore.ModelStore,
        *,
        enabled: Callable[[], bool] = lambda: False,
        set_enabled: Callable[[bool], None] = lambda value: None,
        hold: Callable[[], bool] = lambda: False,
        busy: Callable[[], bool] = lambda: False,
        metered: Callable[[], bool] = lambda: False,
        metered_allowed: Callable[[], bool] = lambda: False,
        museums: Callable[[], tuple[str, ...] | None] = lambda: None,
        fast: Callable[[], bool] = lambda: False,
        embedder_factory: Callable[[str, embedding.ModelSpec], object] | None = None,
        batch: int = BATCH,
        duty: float = DUTY,
        idle_unload_s: float = IDLE_UNLOAD_S,
        poll_ms: int = POLL_MS,
    ):
        super().__init__()
        self._catalog = catalog
        self._store = store
        self._enabled = enabled
        self._set_enabled = set_enabled
        self._hold = hold
        self._busy = busy  # the collection is downloading: go on, but gently
        self._metered = metered
        self._metered_allowed = metered_allowed
        self._museums = museums  # only these are indexed and found; None: all
        self._fast = fast  # the user wants the preparation done soon: no pauses, more threads
        self._factory = embedder_factory or (
            lambda d, s: embedding.OnnxEmbedder(d, s, threads=embed_threads(bool(self._fast())))
        )
        self._batch = batch
        self._duty = duty
        self._idle_unload_s = idle_unload_s
        self._poll_ms = poll_ms
        self._pool = DaemonExecutor(1, name="artwaita-embed")
        self._timers: dict[str, int] = {}
        self._gen = 0  # bumped when the work is stopped: what was on its way is dropped when it arrives
        self._cancel = threading.Event()
        self._bytes = (0, 0)
        self._index = None  # vectorindex.VectorIndex, made when the vectors are first needed
        self._loading = None  # (the index being filled, the blocks still to read) while the vectors are loaded
        self._cursor = 0  # seq of the last work that a step has looked at
        self._token = 0  # of the last search
        self._embedder = None  # created and dropped only on the worker thread
        self._user_asked = False  # the user has just said "yes": a metered connection does not stop the download
        self._running_step = False
        self._last_emit = 0.0
        self.state = OFF
        self.error_kind = ""  # "download", "space", "corrupt", "storage" or "model", while state is ERROR
        self.error = ""

    # ---- what the app asks ----------------------------------------------------------------------

    @property
    def spec(self) -> embedding.ModelSpec:
        return self._store.spec

    def unavailable_reason(self) -> str | None:
        missing = embedding.missing_dependencies()
        if missing:
            return "this build lacks " + ", ".join(missing)
        if not self.spec.pinned():
            return "the model is not pinned to checksums"
        return None

    @property
    def available(self) -> bool:
        """Does this build have the feature at all?"""
        return self.unavailable_reason() is None

    @property
    def enabled(self) -> bool:
        return bool(self._enabled())

    @property
    def searchable(self) -> bool:
        return self.state in (PREPARING, READY) and self._index is not None and len(self._index) > 0

    @property
    def model_megabytes(self) -> int:
        return round(self.spec.total_bytes / 1_000_000)

    @property
    def fraction(self) -> float | None:
        if self.state == DOWNLOADING:
            done, total = self._bytes
            return done / total if total else None
        if self.state == PREPARING:
            museums = self._museums()
            total = self._catalog.count(museums=museums)
            return min(1.0, self._catalog.embedding_count(museums) / total) if total else None
        return None

    @property
    def model_name(self) -> str:
        return self.spec.name or self.spec.id

    def disk_bytes(self) -> int:
        return self._store.disk_bytes()

    def model_is_complete(self) -> bool:
        """Are all the files of the model here, as they should be?"""
        return self._store.is_complete()

    def model_is_on_disk(self) -> bool:
        return self.disk_bytes() > 0

    def status_text(self) -> str:
        """One line for the status area; empty when there is nothing to say."""
        fraction = self.fraction
        percent = "" if fraction is None else f" {int(fraction * 100)}%"
        if self.state == DOWNLOADING:
            return _("Downloading the search model…") + percent
        if self.state == PAUSED:
            return _("The search model waits for a connection that is not metered.")
        if self.state == PREPARING:
            return _("Getting search by description ready…") + percent
        if self.state == ERROR:
            if self.error_kind == "space":
                return _("There is not enough free space for the search model.")
            if self.error_kind == "download":
                return _("Couldn’t download the search model. Check the connection and try again.")
            if self.error_kind == "storage":
                return _("Couldn’t save the search index. Free some disk space and try again.")
            return _("Search by description doesn’t work. Remove the model in the preferences and try again.")
        return ""

    # ---- turning it on and off ---------------------------------------------------------------------

    def start(self) -> None:
        """At the start of the application, and after enable(): go on from wherever the work had got to."""
        if self.state in (DOWNLOADING, PREPARING, READY):
            return
        if not self.enabled:
            self._set_state(OFF)
        elif self.unavailable_reason():
            self._set_state(UNAVAILABLE)
        elif self._store.is_complete():
            self._prepare()
        else:
            self._download()

    def enable(self) -> None:
        """The user asked for it: switch it on, and do not let a metered connection stop the download."""
        self._set_enabled(True)
        self._user_asked = True
        self.start()

    def retry(self) -> None:
        """The user asks again after an error, or to go on although the connection is metered."""
        self._user_asked = True
        self.start()

    def disable(self) -> None:
        """Switch it off. The model and the vectors stay, so that switching on again takes no time."""
        self._set_enabled(False)
        self._stop_work()
        self._set_state(OFF)

    def remove_data(self) -> None:
        """Switch it off and delete the model and all the vectors."""
        self.disable()
        try:
            self._pool.submit(self._store.remove)  # after whatever the worker is doing: no half-written file is left
        except RuntimeError:  # the pool is shut down: nobody else is writing, so it can be done here
            self._store.remove()
        self._catalog.embedding_clear()
        self._catalog.meta_set(embedding_model=None)
        self._index = None
        self._cursor = 0
        self._emit()

    def shutdown(self) -> None:
        self._stop_work()
        self._pool.shutdown(wait=False, cancel_futures=True)

    def wake(self) -> None:
        """The catalog has changed (works were added or changed): look for works without a vector."""
        if self.state == READY:
            self._set_state(PREPARING)
            self._schedule("tick", self._tick, 0)

    def speed_changed(self) -> None:
        """The fast mode was switched: reload the model with the other number of threads, and do not sit out a pause."""
        try:
            self._pool.submit(self._drop_embedder)  # after the step that may be running
        except RuntimeError:  # the pool is already shut down
            return
        if self.state == PREPARING and not self._running_step:
            self._schedule("tick", self._tick, 0)

    def connection_changed(self) -> None:
        """The connection stopped being metered, or the user lets metered connections be used."""
        if self.state == PAUSED and not (self._metered() and not self._metered_allowed()):
            self._download()

    def network_changed(self, available: bool) -> None:
        if available and self.state == ERROR and self.error_kind == "download":
            self._download()

    # ---- the model: download ------------------------------------------------------------------------

    def _download(self) -> None:
        if not self._user_asked and self._metered() and not self._metered_allowed():
            self._set_state(PAUSED)
            return
        cancel = threading.Event()
        self._cancel = cancel
        gen = self._gen
        self._bytes = (self.spec.total_bytes - self._store.remaining_bytes(), self.spec.total_bytes)
        self._set_state(DOWNLOADING)
        self._schedule("poll", self._poll, self._poll_ms)
        future = self._pool.submit(self._store.download, self._on_bytes, cancel.is_set)
        future.add_done_callback(lambda f: GLib.idle_add(self._downloaded, gen, f))

    def _on_bytes(self, done: int, total: int) -> None:  # on the worker
        self._bytes = (done, total)

    def _poll(self) -> None:
        if self.state == DOWNLOADING:
            self._emit(throttle=True)
            self._schedule("poll", self._poll, self._poll_ms)

    def _downloaded(self, gen: int, future) -> bool:
        if gen != self._gen or self.state != DOWNLOADING:
            return GLib.SOURCE_REMOVE
        self._cancel_timer("poll")
        try:
            future.result()
        except net.Cancelled:
            return GLib.SOURCE_REMOVE
        except modelstore.ModelNotPinned:
            self._set_state(UNAVAILABLE)
        except modelstore.NotEnoughSpace as exc:
            self._fail("space", exc)
        except modelstore.ModelCorrupt as exc:
            self._fail("corrupt", exc)
        except (OSError, urllib.error.URLError, ValueError) as exc:  # the network, in all its kinds
            self._fail("download", exc)
        except Exception as exc:  # a bug: say so, do not take the application down with it
            log.exception("search model: unexpected error while downloading")
            self._fail("download", exc)
        else:
            self._prepare()
        return GLib.SOURCE_REMOVE

    # ---- the vectors of the works --------------------------------------------------------------------

    def _prepare(self) -> None:
        self._set_state(PREPARING)
        try:
            self._begin_load()
        except ImportError as exc:
            log.warning("search by description is not available: %s", exc)
            self._set_state(UNAVAILABLE)
            return
        except sqlite3.Error as exc:
            self._fail("storage", exc)
            return
        self._schedule("tick", self._tick, 0)

    def _begin_load(self) -> None:
        """The vectors are read from the database in blocks, a few milliseconds of the main thread at a time (see
        _load_step): 130,000 of them read at once would freeze the window for a second."""
        from .vectorindex import VectorIndex

        tag = self.spec.tag()
        if self._catalog.meta_get("embedding_model") != tag:  # made by another model or in another way: not usable
            self._catalog.embedding_clear()
            self._catalog.meta_set(embedding_model=tag)
        self._index = None  # not searchable until it is whole
        self._loading = (VectorIndex(self.spec.dim), self._catalog.embedding_batches(LOAD_BLOCK))

    def _load_step(self) -> None:
        """Read blocks for LOAD_SLICE_S (at least one), then give the main loop back."""
        index, blocks = self._loading
        started = time.monotonic()
        try:
            while True:
                block = next(blocks, None)
                if block is None:  # all of them: the index is whole and the indexing of new works can begin
                    self._loading, self._index, self._cursor = None, index, 0
                    break
                index.add([i for i, _blob in block], [blob for _i, blob in block])
                if time.monotonic() - started >= LOAD_SLICE_S:
                    break
        except sqlite3.Error as exc:
            self._loading = None
            self._fail("storage", exc)
            return
        self._schedule("tick", self._tick, 0)

    def _tick(self) -> None:
        """One step of the indexing, on the main thread: choose works, hand their texts to the worker."""
        if self.state != PREPARING or self._running_step:
            return
        if self._loading is not None:  # before the hold: search must work while the collection is downloading
            self._load_step()
            return
        if self._hold():
            self._schedule("tick", self._tick, HOLD_RETRY_MS)
            return
        try:
            pending = self._catalog.embedding_pending(self._cursor, self._batch, self._museums())
            if not pending and self._cursor:  # the end of the catalog: once more from the start, for works that changed
                self._cursor = 0
                pending = self._catalog.embedding_pending(0, self._batch, self._museums())
        except sqlite3.Error as exc:  # no next tick is scheduled after this: say so instead of waiting for ever
            self._fail("storage", exc)
            return
        if not pending:
            self._set_state(READY)
            return
        gen, started = self._gen, time.monotonic()
        self._running_step = True
        texts = [embedding.document_text(art) for _seq, art in pending]
        future = self._pool.submit(self._embed_documents, texts)
        future.add_done_callback(lambda f: GLib.idle_add(self._stepped, gen, f, pending, started))

    def _embed_documents(self, texts: list[str]) -> list[bytes]:  # on the worker
        from . import vectorindex

        return vectorindex.pack(self._embedder_or_load().embed_documents(texts))

    def _stepped(self, gen: int, future, pending, started: float) -> bool:
        self._running_step = False
        if gen != self._gen or self.state != PREPARING:
            return GLib.SOURCE_REMOVE
        try:
            blobs = future.result()
        except Exception as exc:
            log.warning("search by description: the model failed: %s", exc)
            self._fail("model", exc)
            return GLib.SOURCE_REMOVE
        rows = [(art.id, art.updated_at, blob) for (_seq, art), blob in zip(pending, blobs)]
        try:
            self._catalog.embedding_put(rows)
        except sqlite3.Error as exc:  # the disk is full or the database is locked: without this the indexing would
            self._fail("storage", exc)  # stay in PREPARING for ever, with no next step scheduled
            return GLib.SOURCE_REMOVE
        self._index.add([r[0] for r in rows], blobs)
        self._cursor = pending[-1][0]
        self._touch()
        self._emit(throttle=True)
        slowdown = BUSY_SLOWDOWN if self._busy() else 1
        duty = 0.0 if self._fast() else self._duty
        self._schedule("tick", self._tick, max(10, (time.monotonic() - started) * duty * slowdown * 1000))
        return GLib.SOURCE_REMOVE

    # ---- searching ----------------------------------------------------------------------------------

    def museums_changed(self) -> None:
        """Another set of museums is to be indexed: look from the start of the catalog again."""
        self._cursor = 0
        self._token += 1  # a ranking on its way was made for the old set
        self.wake()

    def search(
        self,
        query: str,
        style: str | None,
        public_only: bool,
        callback: Callable[[list[int] | None], None],
        museums: tuple[str, ...] | None = None,
    ) -> bool:
        """Rank the works for `query`. Returns False if search by description cannot be used right now (the caller
        shows what the words find). Otherwise `callback(ids)` is called later, on the main thread: the ids to list, best
        first, or None if the search failed. A search that a newer one overtook is never called back."""
        if not self.searchable:
            return False
        if museums is None:
            museums = self._museums()
        hits = self._catalog.ids_matching(query, style, public_only, museums) if data.search_words(query) else []
        narrowed = style or public_only or museums is not None
        allowed = self._catalog.ids_matching("", style, public_only, museums) if narrowed else None
        self._token += 1
        token, gen = self._token, self._gen
        future = self._pool.submit(self._rank, query, self._index.snapshot(), hits, allowed)
        future.add_done_callback(lambda f: GLib.idle_add(self._ranked, gen, token, f, callback))
        self._touch()
        return True

    def _rank(self, query: str, snapshot, hits, allowed) -> list[int]:  # on the worker
        from . import vectorindex

        vector = self._embedder_or_load().embed_queries([query])[0]
        return vectorindex.rank(snapshot, vector, hits, allowed)

    def _ranked(self, gen: int, token: int, future, callback) -> bool:
        if gen != self._gen or token != self._token:
            return GLib.SOURCE_REMOVE
        try:
            ids = future.result()
        except embedding.EmbeddingError as exc:
            log.warning("search by description: %s", exc)
            self._fail("model", exc)
            callback(None)
        except Exception:
            log.exception("search by description failed")
            callback(None)
        else:
            callback(ids)
        return GLib.SOURCE_REMOVE

    # ---- the model in memory -----------------------------------------------------------------------

    def _embedder_or_load(self):  # on the worker
        if self._embedder is None:
            self._embedder = self._factory(self._store.directory, self.spec)
        return self._embedder

    def _touch(self) -> None:
        self._schedule("idle", self._idle, self._idle_unload_s * 1000)

    def _idle(self) -> None:
        if self.state == PREPARING:  # busy with the indexing: look again later
            self._touch()
            return
        try:
            self._pool.submit(self._drop_embedder)
        except RuntimeError:
            pass

    def _drop_embedder(self) -> None:  # on the worker
        self._embedder = None

    # ---- plumbing ------------------------------------------------------------------------------

    def _stop_work(self) -> None:
        self._gen += 1
        self._token += 1
        self._cancel.set()
        self._loading = None
        for name in list(self._timers):
            self._cancel_timer(name)
        self._running_step = False
        try:
            self._pool.submit(self._drop_embedder)
        except RuntimeError:  # the pool is already shut down
            pass

    def _fail(self, kind: str, exc: BaseException) -> None:
        log.warning("search by description (%s): %s", kind, exc)
        self._set_state(ERROR, kind=kind, error=str(exc))

    def _set_state(self, state: str, *, kind: str = "", error: str = "") -> None:
        changed = (state, kind) != (self.state, self.error_kind)
        self.state, self.error_kind, self.error = state, kind, error
        if changed:
            self._emit()

    def _emit(self, throttle: bool = False) -> None:
        now = time.monotonic()
        if throttle and now - self._last_emit < EMIT_EVERY_S:
            return
        self._last_emit = now
        self.emit("state-changed")

    def _schedule(self, name: str, fn: Callable[[], None], delay_ms: float) -> None:
        self._cancel_timer(name)

        def run() -> bool:
            self._timers.pop(name, None)
            fn()
            return GLib.SOURCE_REMOVE

        self._timers[name] = GLib.timeout_add(max(0, int(delay_ms)), run)

    def _cancel_timer(self, name: str) -> None:
        source = self._timers.pop(name, None)
        if source is not None:
            GLib.source_remove(source)
