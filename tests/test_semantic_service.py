"""The service of search by description (semantic.py), with a made-up model and a made-up store: what is under test is
the order of things: what is asked of whom, when, on which thread, and what happens when something goes wrong."""

from __future__ import annotations

import dataclasses
import importlib.util
import os
import sqlite3
import sys
import threading
import time
import unittest
import zlib
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from gi.repository import GLib  # noqa: E402

from artwaita import data, embedding, modelstore, net, semantic  # noqa: E402
from artwaita.catalog import Catalog  # noqa: E402

_missing_dependencies = embedding.missing_dependencies  # the real one, before any test replaces it
DEPENDENCIES = "numpy" not in _missing_dependencies()
if DEPENDENCIES:
    import numpy as np

WORKS = {
    1: ("Flowers", "Red and white flowers on a branch.", "Color woodblock print"),
    2: ("Calm Bay", "A calm blue sea with a small boat.", "Oil on canvas"),
    3: ("Lady", "Portrait of a woman in a green dress.", "Oil on canvas"),
    4: ("Evening", "Sunset over green hills.", "Oil on canvas"),
    5: ("Storm", "A stormy sea with two ships.", "Color woodblock print"),
    6: ("Monet Study", "A garden path.", "Oil on canvas"),
}
STOP = {"task", "search", "result", "query", "title", "none", "text"}


def pump(seconds=0.0, until=None, timeout=10.0):
    ctx = GLib.MainContext.default()
    end = time.time() + (timeout if until else seconds)
    while time.time() < end:
        while ctx.pending():
            ctx.iteration(False)
        if until and until():
            return True
        time.sleep(0.002)
    return bool(until and until())


def art(art_id, **kw) -> data.Artwork:
    title, alt, medium = WORKS[art_id]
    fields = dict(artist="", year="", medium=medium, style="", origin="", image_id=f"img-{art_id}", alt=alt, ratio=1.0)
    fields.update(kw)
    return data.Artwork(id=art_id, title=fields.pop("title", title), **fields)


class FakeEmbedder:
    """Texts become the sum of random vectors of their words: a text is near another that shares words with it."""

    DIM = 256

    def __init__(self, log):
        self.log = log

    def _vector(self, text):
        total = np.zeros(self.DIM, dtype=np.float32)
        for word in "".join(c if c.isalnum() else " " for c in text.lower()).split():
            if word in STOP:
                continue
            total += np.random.default_rng(zlib.crc32(word.encode())).normal(size=self.DIM).astype(np.float32)
        norm = np.linalg.norm(total)
        return total / norm if norm else total + 1.0 / np.sqrt(self.DIM)

    def embed_queries(self, texts):
        self.log.append(("query", threading.current_thread().name, list(texts)))
        return np.array([self._vector(t) for t in texts])

    def embed_documents(self, texts):
        self.log.append(("docs", threading.current_thread().name, len(texts)))
        return np.array([self._vector(t) for t in texts])


class FakeStore:
    def __init__(self, directory):
        self.directory = directory
        self.spec = embedding.MODEL
        self.complete = False
        self.downloads = 0
        self.removed = 0
        self.error: BaseException | None = None
        self.gate: threading.Event | None = None
        self.seen_cancel = False
        self.ignore_cancel = False  # a download that is too far on to stop: it finishes

    def is_complete(self):
        return self.complete

    def remaining_bytes(self):
        return 0 if self.complete else self.spec.total_bytes

    def disk_bytes(self):
        return 1000 if self.complete else 0

    def download(self, progress=None, cancelled=None, timeout=0):
        self.downloads += 1
        total = self.spec.total_bytes
        if progress:
            progress(total // 4, total)
        if self.gate is not None:
            while not self.gate.wait(0.01):
                if cancelled and cancelled():
                    self.seen_cancel = True
                    if not self.ignore_cancel:
                        raise net.Cancelled()
        if self.error is not None:
            raise self.error
        if progress:
            progress(total, total)
        self.complete = True

    def remove(self):
        self.removed += 1
        self.complete = False


def _only_numpy_matters() -> list[str]:
    """ServiceTests make the service with a fake model: onnxruntime and tokenizers are not used by them, so a
    machine that has numpy alone must run them (the service itself asks embedding.missing_dependencies)."""
    return [name for name in _missing_dependencies() if name == "numpy"]


@unittest.skipUnless(DEPENDENCIES, "numpy is needed")
class ServiceTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(embedding, "missing_dependencies", _only_numpy_matters)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.catalog = Catalog()
        self.addCleanup(self.catalog.close)
        self.catalog.upsert([art(i) for i in WORKS])
        self.store = FakeStore("/nonexistent/model")
        self.log: list = []
        self.factory_calls = 0
        self.setting = False
        self.hold = False
        self.metered = False
        self.allowed = False
        self.services: list[semantic.SemanticSearch] = []
        self.states: list[str] = []

    def tearDown(self):
        for s in self.services:
            s.shutdown()

    def factory(self, directory, spec):
        self.factory_calls += 1
        if getattr(self, "factory_error", None):
            raise self.factory_error
        return FakeEmbedder(self.log)

    def make(self, **kw) -> semantic.SemanticSearch:
        kw.setdefault("enabled", lambda: self.setting)
        kw.setdefault("set_enabled", lambda v: setattr(self, "setting", v))
        kw.setdefault("hold", lambda: self.hold)
        kw.setdefault("metered", lambda: self.metered)
        kw.setdefault("metered_allowed", lambda: self.allowed)
        kw.setdefault("embedder_factory", self.factory)
        kw.setdefault("duty", 0.0)
        kw.setdefault("batch", 2)
        kw.setdefault("poll_ms", 10)
        kw.setdefault("idle_unload_s", 60)
        s = semantic.SemanticSearch(self.catalog, self.store, **kw)
        s.connect("state-changed", lambda *_: self.states.append(s.state))
        self.services.append(s)
        return s

    def ready(self, s, timeout=10.0):
        self.assertTrue(pump(until=lambda: s.state == semantic.READY, timeout=timeout), f"stuck in {s.state}")

    # ---- off, and not available -----------------------------------------------------------------------

    def test_nothing_happens_until_the_user_asks(self):
        s = self.make()
        s.start()
        pump(0.1)
        self.assertEqual(s.state, semantic.OFF)
        self.assertEqual((self.store.downloads, self.factory_calls, self.catalog.embedding_count()), (0, 0, 0))
        self.assertFalse(s.searchable)
        self.assertFalse(s.search("red", None, False, lambda ids: None))

    def test_a_build_without_the_packages_or_the_checksums_has_no_such_feature(self):
        s = self.make()
        with mock.patch.object(embedding, "missing_dependencies", return_value=["onnxruntime"]):
            self.assertFalse(s.available)
            self.assertIn("onnxruntime", s.unavailable_reason())
            self.setting = True
            s.start()
            self.assertEqual(s.state, semantic.UNAVAILABLE)
        first = embedding.MODEL.files[0]
        self.store.spec = dataclasses.replace(embedding.MODEL, files=(dataclasses.replace(first, sha256=""), *embedding.MODEL.files[1:]))
        self.assertFalse(s.available)
        s2 = self.make()
        s2.start()
        self.assertEqual(s2.state, semantic.UNAVAILABLE)
        self.assertEqual(self.store.downloads, 0)

    def test_it_says_how_big_the_download_is(self):
        self.assertEqual(self.make().model_megabytes, 346)

    # ---- turning it on: download, preparation, ready ------------------------------------------------------

    def test_enabling_downloads_the_model_then_makes_a_vector_for_every_work(self):
        s = self.make()
        s.enable()
        self.assertTrue(self.setting)
        self.assertEqual(s.state, semantic.DOWNLOADING)
        self.ready(s)
        self.assertEqual(self.store.downloads, 1)
        self.assertEqual(self.catalog.embedding_count(), len(WORKS))
        self.assertEqual(self.catalog.meta_get("embedding_model"), embedding.MODEL.tag())
        steps = [st for i, st in enumerate(self.states) if i == 0 or st != self.states[i - 1]]
        self.assertEqual(steps, [semantic.DOWNLOADING, semantic.PREPARING, semantic.READY])  # in this order, each said once
        self.assertTrue(s.searchable)
        self.assertEqual(s.status_text(), "")

    def test_the_download_reports_its_progress(self):
        self.store.gate = threading.Event()
        s = self.make()
        s.enable()
        self.assertTrue(pump(until=lambda: s.fraction is not None and abs(s.fraction - 0.25) < 0.001, timeout=5))
        self.assertRegex(s.status_text(), r"^Downloading the search model… (24|25)%$")
        self.store.gate.set()
        self.ready(s)

    def test_the_indexing_is_done_in_steps_on_the_worker_and_not_on_the_main_thread(self):
        s = self.make(batch=2)
        s.enable()
        self.ready(s)
        docs = [e for e in self.log if e[0] == "docs"]
        self.assertEqual(sum(n for _, _, n in docs), len(WORKS))
        self.assertGreaterEqual(len(docs), 3)  # six works, two at a time
        self.assertTrue(all(thread != threading.main_thread().name for _, thread, _ in docs))
        self.assertEqual(self.factory_calls, 1)  # the model was loaded once

    def test_the_second_start_does_not_download_again_and_does_not_redo_the_vectors(self):
        s = self.make()
        s.enable()
        self.ready(s)
        s.shutdown()
        self.log.clear()
        s2 = self.make()
        s2.start()
        self.ready(s2)
        self.assertEqual((self.store.downloads, self.log), (1, []))  # nothing to embed, nothing to download
        self.assertTrue(s2.searchable)  # the vectors came from the database

    def test_the_fast_mode_does_not_pause_between_steps(self):
        self.store.complete = True
        self.setting = True
        s = self.make(duty=10_000.0, batch=1, fast=lambda: True)  # without the fast mode this would take for ever
        s.start()
        self.ready(s)
        self.assertEqual(self.catalog.embedding_count(), len(WORKS))

    def test_the_fast_mode_takes_more_threads(self):
        with mock.patch.object(semantic.os, "sched_getaffinity", lambda _pid: range(16), create=True):
            self.assertEqual(semantic.embed_threads(False), semantic.EMBED_THREADS)
            self.assertEqual(semantic.embed_threads(True), semantic.FAST_THREADS_MAX)

    def test_switching_the_speed_reloads_the_model_and_goes_on_at_once(self):
        self.store.complete = True
        self.setting = True
        quick = []
        s = self.make(duty=10_000.0, batch=1, fast=lambda: bool(quick))
        s.start()
        self.assertTrue(pump(until=lambda: self.catalog.embedding_count() >= 1, timeout=10))
        quick.append(True)
        s.speed_changed()
        self.ready(s)
        self.assertGreaterEqual(self.factory_calls, 2)

    def test_progress_of_the_preparation_is_the_share_of_works_done(self):
        self.hold = True
        s = self.make()
        self.store.complete = True
        self.setting = True
        s.start()
        self.assertEqual((s.state, s.fraction), (semantic.PREPARING, 0.0))
        self.assertIn("0%", s.status_text())
        self.hold = False
        self.ready(s)
        self.assertEqual(s.fraction, None)

    def test_an_indexing_that_is_held_back_waits_and_goes_on(self):
        self.hold = True
        self.store.complete = True
        self.setting = True
        with mock.patch.object(semantic, "HOLD_RETRY_MS", 20):
            s = self.make()
            s.start()
            pump(0.2)
            self.assertEqual((s.state, self.catalog.embedding_count(), self.log), (semantic.PREPARING, 0, []))
            self.hold = False
            self.ready(s)
        self.assertEqual(self.catalog.embedding_count(), len(WORKS))

    def test_the_indexing_goes_on_while_the_collection_downloads_but_gently(self):
        self.store.complete = True
        self.setting = True
        s = self.make(busy=lambda: True, duty=1.0)  # the collection is downloading: not held, only slower
        delays: list[float] = []
        real = s._schedule
        s._schedule = lambda name, fn, ms: (delays.append(ms), real(name, fn, ms))[1]
        s.start()
        self.ready(s)
        self.assertEqual(self.catalog.embedding_count(), len(WORKS))
        self.assertTrue(delays)

    # ---- metered connection ---------------------------------------------------------------------------------

    def test_a_download_that_the_user_did_not_just_ask_for_waits_on_a_metered_connection(self):
        self.metered = True
        self.setting = True  # asked for in an earlier session
        s = self.make()
        s.start()
        self.assertEqual(s.state, semantic.PAUSED)
        self.assertEqual(self.store.downloads, 0)
        self.assertIn("metered", s.status_text())
        s.connection_changed()  # still metered: nothing
        self.assertEqual(s.state, semantic.PAUSED)
        self.metered = False
        s.connection_changed()
        self.ready(s)

    def test_the_setting_lets_it_through_and_so_does_a_click(self):
        self.metered, self.setting = True, True
        s = self.make()
        s.start()
        self.assertEqual(s.state, semantic.PAUSED)
        self.allowed = True
        s.connection_changed()
        self.ready(s)
        self.setUp()
        self.metered = True
        s = self.make()
        s.enable()  # the user asked, with the size in front of them
        self.ready(s)

    def test_retry_goes_on_although_the_connection_is_metered(self):
        self.metered, self.setting = True, True
        s = self.make()
        s.start()
        self.assertEqual(s.state, semantic.PAUSED)
        s.retry()
        self.ready(s)

    # ---- errors --------------------------------------------------------------------------------------

    def test_a_network_error_is_an_error_that_a_returning_network_cures(self):
        self.store.error = ConnectionError("down")
        s = self.make()
        s.enable()
        self.assertTrue(pump(until=lambda: s.state == semantic.ERROR))
        self.assertEqual(s.error_kind, "download")
        self.assertIn("Check the connection", s.status_text())
        self.store.error = None
        s.network_changed(False)
        self.assertEqual(s.state, semantic.ERROR)
        s.network_changed(True)
        self.ready(s)
        self.assertEqual(self.store.downloads, 2)

    def test_other_errors_are_named_and_not_retried_by_themselves(self):
        for error, kind, words in (
            (modelstore.NotEnoughSpace("no room"), "space", "free space"),
            (modelstore.ModelCorrupt("bad sum"), "corrupt", "Remove the model"),
            (urllib_http_error(503), "download", "try again"),
        ):
            with self.subTest(kind=kind):
                self.setUp()
                self.store.error = error
                s = self.make()
                s.enable()
                self.assertTrue(pump(until=lambda: s.state == semantic.ERROR))
                self.assertEqual(s.error_kind, kind)
                self.assertIn(words, s.status_text())
                if kind != "download":
                    s.network_changed(True)  # only a failure of the network is cured by the network
                    self.assertEqual((s.state, self.store.downloads), (semantic.ERROR, 1))
                self.tearDown()

    def test_a_database_that_cannot_be_written_ends_in_an_error_instead_of_waiting_for_ever(self):
        s = self.make()
        with mock.patch.object(Catalog, "embedding_put", side_effect=sqlite3.OperationalError("database or disk is full")):
            s.enable()
            self.assertTrue(pump(until=lambda: s.state == semantic.ERROR), f"stuck in {s.state}")
        self.assertEqual(s.error_kind, "storage")
        self.assertIn("disk space", s.status_text())
        pump(0.1)
        self.assertEqual(s.state, semantic.ERROR)  # and no step is made after it

    def test_a_database_that_cannot_be_read_ends_in_an_error_too(self):
        s = self.make()
        with mock.patch.object(Catalog, "embedding_pending", side_effect=sqlite3.OperationalError("database is locked")):
            s.enable()
            self.assertTrue(pump(until=lambda: s.state == semantic.ERROR), f"stuck in {s.state}")
        self.assertEqual(s.error_kind, "storage")

    def test_a_model_that_cannot_be_loaded_stops_the_indexing_with_an_error(self):
        self.factory_error = embedding.EmbeddingError("the model cannot be loaded")
        s = self.make()
        s.enable()
        self.assertTrue(pump(until=lambda: s.state == semantic.ERROR))
        self.assertEqual(s.error_kind, "model")
        self.assertIn("Remove the model", s.status_text())
        self.assertEqual(self.catalog.embedding_count(), 0)

    def test_a_bug_in_the_download_is_an_error_not_a_crash(self):
        self.store.error = KeyError("bug")
        s = self.make()
        with self.assertLogs("artwaita.semantic", level="ERROR"):
            s.enable()
            self.assertTrue(pump(until=lambda: s.state == semantic.ERROR))

    def test_a_model_that_turns_out_not_to_be_pinned_is_unavailable(self):
        self.store.error = modelstore.ModelNotPinned("x")
        s = self.make()
        s.enable()
        self.assertTrue(pump(until=lambda: s.state == semantic.UNAVAILABLE))

    # ---- searching ----------------------------------------------------------------------------------

    def search(self, s, query, style=None, public_only=False, wait=True):
        got = []
        threads = []
        ok = s.search(query, style, public_only, lambda ids: (got.append(ids), threads.append(threading.current_thread())))
        self.assertTrue(ok)
        if wait:
            self.assertTrue(pump(until=lambda: bool(got)))
            self.assertIs(threads[0], threading.main_thread())  # the callback is on the main thread
        return got

    def indexed(self):
        s = self.make()
        s.enable()
        self.ready(s)
        return s

    def test_the_vectors_are_loaded_in_slices_and_the_index_is_searchable_only_when_whole(self):
        first = self.indexed()
        stored = self.catalog.embedding_count()
        self.assertGreater(stored, 2)
        first.shutdown()
        steps, real_step, real_batches = [], semantic.SemanticSearch._load_step, Catalog.embedding_batches

        def spy(me):
            steps.append(len(me._loading[0]))  # how many vectors the index has when the step begins
            self.assertFalse(me.searchable)  # a half-loaded index is not used
            real_step(me)

        with (
            mock.patch.object(semantic, "LOAD_SLICE_S", 0),  # one block per step
            mock.patch.object(semantic.SemanticSearch, "_load_step", spy),
            mock.patch.object(Catalog, "embedding_batches", lambda me, size=5000: real_batches(me, 1)),
        ):
            second = self.make()
            second.start()
            self.ready(second)
        self.assertEqual(steps, list(range(stored + 1)))  # one vector per step, and a last step that finds no more
        self.assertTrue(second.searchable)
        self.assertEqual(self.search(second, "red flowers")[0][0], 1)

    def test_the_vectors_are_loaded_even_while_the_indexing_is_held_back(self):
        first = self.indexed()
        first.shutdown()
        self.hold = True  # the collection is downloading: new vectors wait, but the ones made already can be searched
        second = self.make()
        second.start()
        self.assertTrue(pump(until=lambda: second.searchable))
        self.assertEqual(self.search(second, "red flowers")[0][0], 1)

    def test_a_description_finds_the_works_by_what_it_says(self):
        s = self.indexed()
        self.assertEqual(self.search(s, "red flowers")[0][0], 1)
        self.assertEqual(self.search(s, "a boat on a calm sea")[0][0], 2)
        self.assertEqual(self.search(s, "woman in green")[0][0], 3)

    def test_a_word_that_the_works_have_puts_them_first_then_the_meaning_follows(self):
        s = self.indexed()
        ids = self.search(s, "monet")[0]
        self.assertEqual(ids[0], 6)  # "Monet Study" has the word
        self.assertGreater(len(ids), 1)  # and the meaning adds the others

    def test_the_style_and_the_public_domain_filters_apply(self):
        s = self.indexed()
        self.catalog.upsert(
            [art(i, style="Japanese" if i == 1 else "Impressionism", public_domain=(i == 1)) for i in WORKS]
        )
        s.wake()
        self.ready(s)
        ids = self.search(s, "sea", style="Japanese")[0]
        self.assertEqual(ids, [1])
        ids = self.search(s, "sea", public_only=True)[0]
        self.assertEqual(ids, [1])  # the only work in the public domain
        ids = self.search(s, "sea", style="Impressionism", public_only=False)[0]
        self.assertNotIn(1, ids)
        self.assertEqual(set(ids[:2]), {2, 5})  # the words find them, and they come first

    def test_a_newer_search_makes_the_older_one_silent(self):
        s = self.indexed()
        old, new = [], []
        s.search("sea", None, False, old.append)
        s.search("flowers", None, False, new.append)
        self.assertTrue(pump(until=lambda: bool(new)))
        pump(0.1)
        self.assertEqual(old, [])
        self.assertEqual(new[0][0], 1)

    def test_a_search_while_the_indexing_is_not_done_uses_what_is_done(self):
        self.store.complete = True
        self.setting = True
        s = self.make(batch=2, duty=0.0)
        self.hold = True
        self.catalog.embedding_put([])  # nothing yet
        s.start()
        self.assertFalse(s.searchable)
        self.assertFalse(s.search("sea", None, False, lambda ids: None))  # nothing is indexed: the words only
        self.hold = False
        with mock.patch.object(semantic, "HOLD_RETRY_MS", 10):
            pump(until=lambda: s.searchable, timeout=5)
        self.assertTrue(s.searchable)

    def test_a_search_that_fails_calls_back_with_nothing(self):
        s = self.indexed()
        with mock.patch.object(FakeEmbedder, "embed_queries", side_effect=ValueError("boom")):
            with self.assertLogs("artwaita.semantic", level="ERROR"):
                got = self.search(s, "sea")
        self.assertEqual(got, [None])
        self.assertEqual(s.state, semantic.READY)  # one bad query does not end the feature

    def test_a_model_that_breaks_while_searching_is_an_error_of_the_feature(self):
        s = self.indexed()
        with mock.patch.object(FakeEmbedder, "embed_queries", side_effect=embedding.EmbeddingError("nan")):
            got = self.search(s, "sea")
        self.assertEqual(got, [None])
        self.assertEqual((s.state, s.error_kind), (semantic.ERROR, "model"))

    def test_the_query_is_embedded_on_the_worker_with_the_text_that_the_user_typed(self):
        s = self.indexed()
        self.log.clear()
        self.search(s, "red flowers")
        kind, thread, texts = self.log[-1]
        self.assertEqual((kind, texts), ("query", ["red flowers"]))
        self.assertNotEqual(thread, threading.main_thread().name)

    # ---- the catalog changes ----------------------------------------------------------------------

    def test_new_works_get_their_vectors_when_the_service_is_woken(self):
        s = self.indexed()
        self.catalog.upsert([data.Artwork(id=9, title="Late", artist="", year="", medium="", style="", origin="", image_id="x", alt="A red kite.", ratio=1.0)])
        self.assertEqual(s.state, semantic.READY)
        s.wake()
        self.assertEqual(s.state, semantic.PREPARING)
        self.ready(s)
        self.assertEqual(self.catalog.embedding_count(), len(WORKS) + 1)
        self.assertEqual(self.search(s, "red kite")[0][0], 9)

    def test_a_work_that_changed_gets_a_new_vector(self):
        s = self.indexed()
        self.catalog.upsert([art(4, alt="A red kite flying.", updated_at="2027-01-01T00:00:00Z")])
        s.wake()
        self.ready(s)
        self.assertEqual(self.search(s, "kite")[0][0], 4)

    def test_a_work_that_the_museum_withdrew_takes_its_vector_with_it(self):
        s = self.indexed()
        self.catalog.remove([3])
        self.assertEqual(self.catalog.embedding_count(), len(WORKS) - 1)
        listed = [a.id for a in self.catalog.get_ordered(self.search(s, "woman")[0])]  # the index still knows it
        self.assertNotIn(3, listed)  # but a work that is not in the catalog is not listed

    def test_vectors_that_another_model_made_are_thrown_away_and_made_again(self):
        s = self.indexed()
        s.shutdown()
        self.catalog.meta_set(embedding_model="some-other-model")
        self.log.clear()
        s2 = self.make()
        s2.start()
        self.ready(s2)
        self.assertEqual(sum(n for k, _, n in self.log if k == "docs"), len(WORKS))
        self.assertEqual(self.catalog.meta_get("embedding_model"), embedding.MODEL.tag())

    # ---- off again, removal, memory -------------------------------------------------------------------

    def test_switching_off_stops_everything_and_keeps_the_data(self):
        s = self.indexed()
        s.disable()
        self.assertEqual((s.state, self.setting), (semantic.OFF, False))
        self.assertFalse(s.search("sea", None, False, lambda ids: None))
        self.assertEqual((self.catalog.embedding_count(), self.store.removed), (len(WORKS), 0))
        self.log.clear()
        s.enable()  # no download, no new vectors: the model and the vectors are there
        self.ready(s)
        self.assertEqual((self.store.downloads, self.log), (1, []))

    def test_switching_off_in_the_middle_of_the_download_cancels_it(self):
        self.store.gate = threading.Event()
        s = self.make()
        s.enable()
        pump(until=lambda: s.fraction is not None and s.fraction > 0.2, timeout=5)
        s.disable()
        self.assertTrue(pump(until=lambda: self.store.seen_cancel, timeout=5))
        pump(0.1)
        self.assertEqual(s.state, semantic.OFF)  # the end of the cancelled job does not bring it back

    def test_a_download_that_finishes_after_it_was_switched_off_does_not_switch_it_on_again(self):
        self.store.gate = threading.Event()
        self.store.ignore_cancel = True
        s = self.make()
        s.enable()
        pump(until=lambda: s.fraction is not None and s.fraction > 0.2, timeout=5)
        s.disable()
        self.assertTrue(pump(until=lambda: self.store.seen_cancel, timeout=5))
        self.store.gate.set()  # the download goes on to the end although it was told to stop
        pump(until=lambda: self.store.complete, timeout=5)
        pump(0.2)
        self.assertEqual((s.state, self.catalog.embedding_count()), (semantic.OFF, 0))
        self.assertEqual(self.log, [])  # nothing was embedded

    def test_a_search_that_was_on_its_way_when_it_was_switched_off_is_never_called_back(self):
        s = self.indexed()
        got = []
        s.search("sea", None, False, got.append)
        s.disable()
        pump(0.2)
        self.assertEqual(got, [])

    def test_removing_deletes_the_model_and_the_vectors(self):
        s = self.indexed()
        s.remove_data()
        pump(until=lambda: self.store.removed == 1)
        self.assertEqual((s.state, self.setting, self.catalog.embedding_count()), (semantic.OFF, False, 0))
        self.assertIsNone(self.catalog.meta_get("embedding_model"))
        self.assertFalse(s.searchable)
        s.enable()  # and again from the beginning
        self.ready(s)
        self.assertEqual(self.store.downloads, 2)

    def test_the_model_leaves_the_memory_when_it_has_not_been_used_for_a_while(self):
        s = self.make(idle_unload_s=0.05)
        s.enable()
        self.ready(s)
        self.assertEqual(self.factory_calls, 1)
        pump(0.4)  # idle
        self.search(s, "sea")
        self.assertEqual(self.factory_calls, 2)  # it was loaded again for the search

    def test_the_model_is_not_dropped_while_the_indexing_is_busy(self):
        self.hold = True
        self.store.complete = True
        self.setting = True
        s = self.make(idle_unload_s=0.02)
        s.start()
        pump(0.1)
        self.assertEqual(s.state, semantic.PREPARING)  # still preparing, nothing was dropped or failed

    def test_shutdown_is_quiet_and_can_be_repeated(self):
        s = self.indexed()
        s.shutdown()
        s.shutdown()
        s.disable()  # after a shutdown: no error
        pump(0.05)


@unittest.skipUnless(
    not _missing_dependencies() and importlib.util.find_spec("onnx"),
    "numpy, onnxruntime, tokenizers and onnx (which builds the made-up model) are needed",
)
class WithTheRealModelStackTests(unittest.TestCase):
    """The service with the real ONNX Runtime and tokenizer on the made-up model of test_semantic.py: the same code that
    will run on the real one, from the files on disk to the order of the works."""

    def test_from_the_files_on_disk_to_a_ranking(self):
        import tempfile

        sys.path.insert(0, os.path.dirname(__file__))  # test_semantic is next to this file, however this one is run
        self.addCleanup(sys.path.remove, os.path.dirname(__file__))
        import test_semantic

        with tempfile.TemporaryDirectory() as folder:
            test_semantic.make_model_dir(folder)
            catalog = Catalog()
            self.addCleanup(catalog.close)
            catalog.upsert([art(i) for i in WORKS])
            store = FakeStore(folder)
            store.complete = True
            service = semantic.SemanticSearch(
                catalog, store, enabled=lambda: True, duty=0.0, batch=3, poll_ms=10  # the default factory: OnnxEmbedder
            )
            self.addCleanup(service.shutdown)
            service.start()
            self.assertTrue(pump(until=lambda: service.state == semantic.READY, timeout=30), service.state)
            self.assertEqual(catalog.embedding_count(), len(WORKS))
            got = []
            service.search("red flowers", None, False, got.append)
            self.assertTrue(pump(until=lambda: bool(got), timeout=30))
            self.assertEqual(got[0][0], 1)  # the work whose description has these words
            got.clear()
            service.search("calm sea boat", None, False, got.append)
            self.assertTrue(pump(until=lambda: bool(got), timeout=30))
            self.assertEqual(got[0][0], 2)


def urllib_http_error(code):
    import urllib.error

    return urllib.error.HTTPError("u", code, "x", None, None)


if __name__ == "__main__":
    unittest.main()
