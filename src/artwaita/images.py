"""Background image loading with an in-memory and an on-disk cache."""

from __future__ import annotations

import http.client
import logging
import os
import threading
import time
import urllib.error
from collections import OrderedDict
from collections.abc import Callable, Iterable

from gi.repository import Gdk, Gio, GLib

from . import data, net, sources
from .workers import DaemonExecutor

log = logging.getLogger("artwaita.images")

TIMEOUT = 8  # seconds
# A picture wider than the detail-page one is made by the museum on request and can be slow to start.
LARGE_TIMEOUT = 30  # seconds without a byte
# A picture at its own size is big, and the museum may take a while to make it before the first byte comes.
SAVE_TIMEOUT = 60  # seconds without a byte
SAVE_MAX_BYTES = 128 << 20
WORKERS = 4
MEMORY_ITEMS = 120
MEMORY_MAX_WIDTH = data.VIEW_WIDTH  # larger (full-screen) textures are decoded again from the disk cache
PRUNE_EVERY = 200  # new files in the cache between two checks of its size
PRUNE_TO = 0.9  # when the cache is too big, old files are removed until it is this full
PREFETCH_PAUSE = 1.0  # seconds between two downloads of images saved for offline use
# A size the museum has refused (it has no picture that wide) is not asked for again for this long.
REFUSED_TTL_S = 30 * 24 * 3600
REFUSAL_CODES = (400, 403, 404)  # not 429 or 5xx: those are about the moment, not about the picture


def _fetch(image_id: str, width: int, timeout: float = TIMEOUT, max_bytes: int = net.MAX_BODY_BYTES) -> bytes:
    referer = sources.source_of(image_id).referer or None
    url = data.image_url(image_id, width)
    return net.fetch(url, "image/jpeg,image/*;q=0.8", timeout, referer=referer, max_bytes=max_bytes)


def _large_steps(image_id: str) -> tuple[int, ...]:
    """The full-screen widths that this picture's museum tells apart, narrowest first."""
    museum = sources.source_of(image_id)
    return tuple(dict.fromkeys(museum.fit(step) for step in data.FULLSCREEN_STEPS))


def _fit(image_id: str, width: int) -> int:
    return sources.source_of(image_id).fit(width)


def _transient(exc: BaseException) -> bool:
    """A failure that a second try may get past: the museum was slow, or the connection dropped."""
    if isinstance(exc, urllib.error.HTTPError):
        return False  # the museum answered, and the answer was no: asking again does not help
    if isinstance(exc, urllib.error.URLError):
        exc = exc.reason
    return isinstance(exc, (TimeoutError, ConnectionError, http.client.IncompleteRead))


def _fetch_picture(key: tuple[str, int]) -> bytes:
    """A picture for display. A big one gets more time, and one more try after a timeout or a dropped connection."""
    if key[1] <= data.VIEW_WIDTH:
        return _fetch(*key)
    try:
        return _fetch(*key, LARGE_TIMEOUT)
    except Exception as exc:
        if not _transient(exc):
            raise
        log.info("image %s: %r, trying once more", key, exc)
        return _fetch(*key, LARGE_TIMEOUT)


def _fetch_for_saving(image_id: str, width: int) -> bytes:
    """The picture for "Save Image…": patient, and with room for a big file.

    If the picture at its own size cannot be had (the server refuses it, or it is bigger than SAVE_MAX_BYTES),
    the largest size that is known to work is saved instead, so that saving never gets worse than it was.
    A timeout, a lost connection or a server in trouble (429, 5xx) is not a reason to save something smaller
    without a word: it is an error, and the person is told so."""
    width = sources.source_of(image_id).fit(width)
    try:
        return _fetch(image_id, width, SAVE_TIMEOUT, SAVE_MAX_BYTES)
    except (urllib.error.HTTPError, ValueError) as exc:
        if width != data.ORIGINAL:
            raise
        if isinstance(exc, urllib.error.HTTPError) and exc.code not in REFUSAL_CODES:
            raise  # about the moment, not about the picture: another size would not be better, only smaller
        log.info("image %s at its own size failed (%r): saving %s px instead", image_id, exc, data.SAVE_WIDTH)
        return _fetch(image_id, data.SAVE_WIDTH, SAVE_TIMEOUT, SAVE_MAX_BYTES)


class WriteError(str):
    """The text of a save that failed while writing the file, not while getting the picture (it is still a str)."""


def _nothing() -> None:
    pass


class ImageLoader:
    """Call load()/download() from the main thread; callbacks run there too.

    Pictures wait in a line that is served newest first and that cards can leave (the
    function load() returns), so that scrolling fast through a huge list does not
    download what has already scrolled out of sight.
    """

    def __init__(self, cache_dir: str | None = None):
        self._cache_dir = cache_dir or os.path.join(GLib.get_user_cache_dir(), "artwaita", "images")
        self._pool = DaemonExecutor(max_workers=2, name="artwaita-save")  # for "Save Image…"; daemon threads: quitting never waits for them
        self._lock = threading.Lock()
        self._wake = threading.Condition(self._lock)
        self._queue: list[tuple[str, int]] = []  # the newest request is last, and served first
        # Saving images for offline use must never delay the ones on the screen.
        self._background = DaemonExecutor(max_workers=1, name="artwaita-prefetch")
        # Keeping the cache under its limit has a thread of its own: a prefetch can take minutes (a pause after every
        # picture, a long timeout for the big ones), and the cache must not grow past its limit meanwhile.
        self._housekeeping = DaemonExecutor(max_workers=1, name="artwaita-prune")
        self._prefetching: set[tuple[str, tuple[int, ...]]] = set()  # asked for and not finished yet
        self._closing = threading.Event()
        self._limit_bytes = 0  # 0: unlimited
        self._pinned: Callable[[], Iterable[str]] = lambda: ()
        self._writes = 0
        self._pruning = False
        self._memory: OrderedDict[tuple[str, int], Gdk.Texture] = OrderedDict()
        self._pending: dict[tuple[str, int], list] = {}  # picture → who is waiting for it
        for number in range(WORKERS):
            threading.Thread(target=self._worker, name=f"artwaita-img-{number}", daemon=True).start()

    # ---- textures for display -------------------------------------------------

    def load(self, image_id: str, width: int, callback) -> Callable[[], None]:
        """Calls callback(texture) later (texture is None if it failed).

        Returns a function that withdraws the request if the picture is no longer needed."""
        key = (image_id, _fit(image_id, width))
        texture = self._memory.get(key)
        if texture is not None:
            self._memory.move_to_end(key)
            callback(texture)
            return _nothing
        with self._lock:
            waiting = self._pending.get(key)
            if waiting is not None:
                waiting.append(callback)
                if key in self._queue:  # wanted again, so wanted now: to the front of the line
                    self._queue.remove(key)
                    self._queue.append(key)
            else:
                self._pending[key] = [callback]
                self._queue.append(key)
            self._wake.notify()
        return lambda: self._withdraw(key, callback)

    def _withdraw(self, key, callback) -> None:
        with self._lock:
            waiting = self._pending.get(key)
            if waiting and callback in waiting:
                waiting.remove(callback)

    def _worker(self) -> None:
        while True:
            with self._wake:
                while not self._queue and not self._closing.is_set():
                    self._wake.wait()
                if self._closing.is_set():
                    return
                key = self._queue.pop()
                if not self._pending.get(key):
                    self._pending.pop(key, None)  # nobody wants it any more
                    continue
            self._work(key)

    def _cache_file(self, key: tuple[str, int]) -> str:
        if not data.valid_image_id(key[0]):  # the id is part of a file name: it must not be able to leave the folder
            raise ValueError(f"not a usable image id: {key[0]!r}")
        return os.path.join(self._cache_dir, f"{key[0]}-{key[1]}.img")

    def _work(self, key: tuple[str, int]) -> None:
        texture = None
        fresh = False  # a new file was written: only those fill the cache
        try:
            path = self._cache_file(key)
            payload = None
            try:
                with open(path, "rb") as f:
                    payload = f.read()
                os.utime(path)  # the least recently used files are the first to go when space runs out
            except OSError:
                pass
            if payload:
                try:
                    texture = Gdk.Texture.new_from_bytes(GLib.Bytes.new(payload))
                except GLib.Error:
                    payload = None  # damaged cache entry: fetch again
            if texture is None:
                payload = _fetch_picture(key)
                texture = Gdk.Texture.new_from_bytes(GLib.Bytes.new(payload))
                fresh = self._write_cache(path, payload)
        except Exception as exc:
            log.warning("image %s failed: %r", key, exc)
            texture = None
        GLib.idle_add(self._finish, key, texture, fresh)

    def _write_cache(self, path: str, payload: bytes) -> bool:
        """Returns whether a new file is on disk now."""
        try:
            os.makedirs(self._cache_dir, exist_ok=True)
            net.write_atomic(path, payload)
        except OSError:
            return False
        return True

    def _finish(self, key, texture, fresh: bool = False) -> bool:
        with self._lock:
            callbacks = self._pending.pop(key, [])
        if fresh:
            self._maybe_prune()
        if texture is not None and key[1] <= MEMORY_MAX_WIDTH:
            self._memory[key] = texture
            while len(self._memory) > MEMORY_ITEMS:
                self._memory.popitem(last=False)
        for callback in callbacks:
            try:
                callback(texture)
            except Exception:  # a widget may be gone; never break the loop
                pass
        return GLib.SOURCE_REMOVE

    # ---- the disk cache: size, offline copies -------------------------------------------

    def configure_cache(self, limit_bytes: int, pinned: Callable[[], Iterable[str]]) -> None:
        """`pinned()` gives the image ids that must never be removed (the favorites)."""
        self._limit_bytes = limit_bytes
        self._pinned = pinned
        self.prune_soon()

    def _files(self) -> list[tuple[float, int, str]]:
        found = []
        try:
            with os.scandir(self._cache_dir) as entries:
                for entry in entries:
                    if entry.name.endswith(".img"):
                        try:
                            st = entry.stat()
                        except OSError:
                            continue
                        found.append((st.st_mtime, st.st_size, entry.path))
        except OSError:
            pass
        return found

    def cache_size(self) -> int:
        return sum(size for _mtime, size, _path in self._files())

    def _maybe_prune(self) -> None:
        self._writes += 1
        if self._limit_bytes and self._writes >= PRUNE_EVERY:
            self.prune_soon()

    def prune_soon(self) -> None:
        """Remove the least recently used files if the cache is over its limit (in the background)."""
        self._writes = 0
        if not self._limit_bytes or self._pruning:
            return
        self._pruning = True
        try:
            keep = set(self._pinned())  # asked here, on the main thread: it reads the database
            self._housekeeping.submit(self._prune, self._limit_bytes, keep)
        except Exception:
            self._pruning = False  # otherwise the cache would never be pruned again
            raise

    def _prune(self, limit: int, keep: set[str]) -> int:
        try:
            return self.prune(limit, keep)
        finally:
            self._pruning = False

    def prune(self, limit: int, keep: Iterable[str] = ()) -> int:
        """Delete old files until the cache is under `limit` bytes; returns how many bytes were freed."""
        keep = set(keep)
        net.remove_stale_temp(self._cache_dir)  # what a crash left half-written; not counted as cache
        self._forget_old_refusals()
        files = self._files()
        total = sum(size for _m, size, _p in files)
        if total <= limit:
            return 0
        goal, freed = limit * PRUNE_TO, 0
        for _mtime, size, path in sorted(files):
            if total - freed <= goal:
                break
            if os.path.basename(path).rsplit("-", 1)[0] in keep:
                continue
            try:
                os.remove(path)
                freed += size
            except OSError:
                pass
        return freed

    def clear_cache(self, keep: Iterable[str] = ()) -> int:
        """Delete every cached file except those of `keep`; returns how many bytes were freed.

        Walks the whole folder: on the main thread use clear_cache_async instead."""
        freed = self._clear_files(set(keep))
        self._memory.clear()
        return freed

    def _clear_files(self, keep: set[str]) -> int:
        """The disk part of clear_cache: safe in any thread (it leaves the textures in memory alone)."""
        freed = 0
        net.remove_stale_temp(self._cache_dir)
        self._forget_old_refusals()
        for _mtime, size, path in self._files():
            if os.path.basename(path).rsplit("-", 1)[0] in keep:
                continue
            try:
                os.remove(path)
                freed += size
            except OSError:
                pass
        return freed

    # The folder can hold tens of thousands of files, and walking it takes seconds on a slow disk: the dialog asks
    # for these in the background. They share the thread of the pruning, so that the two never work on the folder
    # at the same moment, and the answer comes back on the main thread, where the widgets are.

    def cache_size_async(self, callback: Callable[[int | None], None]) -> None:
        """Calls callback(bytes) later; callback(None) if the folder could not be measured."""
        self._housekeeping_call(self.cache_size, callback)

    def clear_cache_async(self, keep: Iterable[str], callback: Callable[[int | None], None] | None = None) -> None:
        """Clear the cache in the background; calls callback(bytes freed) later (None if it failed).

        `keep` is read now, on the main thread: the favorites come from the database."""
        keep = set(keep)

        def done(freed: int | None) -> None:
            self._memory.clear()  # textures belong to the main thread
            if callback is not None:
                callback(freed)

        self._housekeeping_call(lambda: self._clear_files(keep), done)

    def _housekeeping_call(self, work: Callable[[], int], callback: Callable[[int | None], None]) -> None:
        def job() -> None:
            try:
                result: int | None = work()
            except Exception as exc:
                log.warning("image cache: %r", exc)
                result = None
            GLib.idle_add(lambda: (callback(result), GLib.SOURCE_REMOVE)[1])

        try:
            self._housekeeping.submit(job)
        except RuntimeError:  # the loader was closed: nobody is waiting any more
            pass

    def display_width(self, image_id: str, wanted: int) -> int:
        """The width to ask for when a screen could use `wanted` (one of data.FULLSCREEN_STEPS).

        A copy that is already on disk and wide enough saves a request to the museum; a size that the museum
        has refused is not asked for again, the next narrower one is used instead."""
        steps = _large_steps(image_id)
        for step in steps:
            if step >= wanted and self.is_cached(image_id, step):
                return step
        for step in reversed(steps):
            if step <= wanted and not self._was_refused((image_id, step)):
                return step
        return steps[0]

    def _refusal_file(self, key: tuple[str, int]) -> str:
        return self._cache_file(key)[: -len(".img")] + ".none"

    def _was_refused(self, key: tuple[str, int]) -> bool:
        try:
            return os.stat(self._refusal_file(key)).st_mtime > time.time() - REFUSED_TTL_S
        except (OSError, ValueError):
            return False

    def _mark_refused(self, key: tuple[str, int]) -> None:
        try:
            os.makedirs(self._cache_dir, exist_ok=True)
            net.write_atomic(self._refusal_file(key), b"")
        except (OSError, ValueError):
            pass

    def _forget_old_refusals(self) -> None:
        limit = time.time() - REFUSED_TTL_S
        try:
            with os.scandir(self._cache_dir) as entries:
                for entry in entries:
                    if entry.name.endswith(".none"):
                        try:
                            if entry.stat().st_mtime < limit:
                                os.remove(entry.path)
                        except OSError:
                            pass
        except OSError:
            pass

    def is_cached(self, image_id: str, width: int) -> bool:
        if not data.valid_image_id(image_id):
            return False
        return os.path.exists(self._cache_file((image_id, _fit(image_id, width))))

    def prefetch(self, image_id: str, widths: Iterable[int]) -> None:
        """Save the image on disk now, so that it can be seen without a connection later."""
        if not data.valid_image_id(image_id):
            return
        widths = tuple(dict.fromkeys(_fit(image_id, width) for width in widths))
        job = (image_id, widths)
        with self._lock:
            if job in self._prefetching:
                return  # already waiting in the line, or being fetched: asking again would only pile up
            self._prefetching.add(job)
        try:
            self._background.submit(self._prefetch_job, job)
        except Exception:
            self._prefetching.discard(job)
            raise

    def _prefetch_job(self, job: tuple[str, tuple[int, ...]]) -> None:
        try:
            self._prefetch(*job)
        finally:
            with self._lock:
                self._prefetching.discard(job)

    @staticmethod
    def _offline_candidates(image_id: str, width: int) -> list[int]:
        """What to try for `width`: a big size, then the narrower big ones if the museum has no picture that wide."""
        steps = _large_steps(image_id)
        if width in steps and width > steps[0]:
            return [step for step in reversed(steps) if step <= width]
        return [width]

    def _prefetch(self, image_id: str, widths: tuple[int, ...]) -> None:
        # One request at a time, a pause after each, and nothing that is on disk or was refused lately is asked
        # for: the museum sees a trickle of single requests, and a refusal costs it one request in 30 days.
        for width in widths:
            for candidate in self._offline_candidates(image_id, width):
                if self._closing.is_set():
                    return
                key = (image_id, candidate)
                if os.path.exists(self._cache_file(key)):
                    break  # this one is already here
                if self._was_refused(key):
                    continue
                try:
                    payload = _fetch_picture(key)
                    Gdk.Texture.new_from_bytes(GLib.Bytes.new(payload))  # is it really an image?
                    self._write_cache(self._cache_file(key), payload)
                except urllib.error.HTTPError as exc:
                    if exc.code in REFUSAL_CODES and candidate > data.FULLSCREEN_WIDTH:
                        log.info("the museum has no %s: asking for a narrower one", key)
                        self._mark_refused(key)
                        self._closing.wait(PREFETCH_PAUSE)
                        continue
                    log.info("offline copy of %s failed: %r", key, exc)
                    return
                except Exception as exc:
                    log.info("offline copy of %s failed: %r", key, exc)
                    return  # probably offline: the next attempt happens at the next start
                self._closing.wait(PREFETCH_PAUSE)
                break

    # ---- saving to disk -------------------------------------------------------

    def download(self, image_id: str, width: int, dest: Gio.File, callback) -> None:
        """Saves the picture to `dest` (width may be data.ORIGINAL).
        callback(None) on success or callback(error_message) on failure; the message is a WriteError if the picture
        was fetched but could not be written to `dest` (no room, no permission)."""

        def work():
            error = None
            try:
                payload = _fetch_for_saving(image_id, width)
            except Exception as exc:
                error = str(exc) or exc.__class__.__name__
            else:
                try:
                    dest.replace_contents(payload, None, False, Gio.FileCreateFlags.NONE, None)
                except Exception as exc:
                    error = WriteError(str(exc) or exc.__class__.__name__)
            GLib.idle_add(lambda: (callback(error), GLib.SOURCE_REMOVE)[1])

        self._pool.submit(work)

    def close(self, *_args) -> None:
        self._closing.set()
        with self._wake:
            self._wake.notify_all()
        self._pool.shutdown(wait=False, cancel_futures=True)
        self._background.shutdown(wait=False, cancel_futures=True)
        self._housekeeping.shutdown(wait=False, cancel_futures=True)
