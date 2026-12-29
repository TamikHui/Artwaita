"""Tests of the background download of the collection. No display needed."""

import hashlib
import gzip
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest import mock
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from gi.repository import GLib  # noqa: E402

from artwaita import data, museumsync, snapshot, sources, sync  # noqa: E402
from artwaita.catalog import Catalog  # noqa: E402
from artwaita.sync import ERROR, IDLE, OFFLINE, SYNCING, CatalogSync  # noqa: E402

PAGE = data.API_PAGE_SIZE


def pump(seconds=0.0, until=None, timeout=10.0):
    ctx = GLib.MainContext.default()
    end = time.time() + (timeout if until else seconds)
    while time.time() < end:
        while ctx.iteration(False):
            pass
        if until and until():
            return True
        time.sleep(0.005)
    return until() if until else True


def item(i: int, updated="2026-01-01", image=True, public=True) -> dict:
    return {
        "id": i,
        "title": f"Work {i}",
        "artist_display": f"Artist {i}\nFrench, 1800–1900",
        "date_display": "1888",
        "medium_display": "Oil on canvas",
        "style_title": "impressionism" if i % 2 else None,
        "place_of_origin": "France",
        "image_id": f"image-{i}" if image else None,
        "thumbnail": {"width": 400, "height": 300, "alt_text": f"Picture {i}"} if image else None,
        "is_public_domain": public,
        "updated_at": updated,
    }


class FakeApi:
    """What the museum's /artworks answers, page by page, with 1 in 10 works lacking an image.

    It also answers requests by `ids`, and can play the museum withdrawing works."""

    def __init__(self, total=250):
        self.total = total
        self.updated: dict[int, str] = {}
        self.gone: set[int] = set()  # withdrawn: neither in the list nor known by id
        self.no_image: set[int] = set()  # still known, but their image is gone
        self.unlisted: set[int] = set()  # known by id, yet missing from the list (slipped between pages)
        self.ignore_ids = False  # answers a request by id with the plain list, as if `ids` did not exist
        self.cut_next_ids = 0  # if set: the next answer by id keeps only this many works (cut short, still "fine")
        self.requests: list[int] = []  # pages asked for
        self.id_requests: list[list[int]] = []  # works asked about by id
        self.hook = None  # hook(page): may raise to simulate a failure

    def record(self, i: int) -> dict:
        return item(i, self.updated.get(i, "2026-01-01"), image=i % 10 != 0 and i not in self.no_image)

    def payload(self, page: int) -> dict:
        listed = [i for i in range(1, self.total + 1) if i not in self.gone and i not in self.unlisted]
        ids = listed[(page - 1) * PAGE : page * PAGE]
        return {
            "pagination": {"total": len(listed), "limit": PAGE, "current_page": page, "total_pages": -(-len(listed) // PAGE)},
            "data": [self.record(i) for i in ids],
        }

    def __call__(self, url: str) -> dict:
        query = parse_qs(urlparse(url).query)
        if "ids" in query:
            asked = [int(i) for i in query["ids"][0].split(",")]
            self.id_requests.append(asked)
            if self.ignore_ids:
                return self.payload(1)
            known = [i for i in asked if 1 <= i <= self.total and i not in self.gone]
            if self.cut_next_ids:
                known, self.cut_next_ids = known[: self.cut_next_ids], 0
            return {"pagination": {"total": len(known)}, "data": [self.record(i) for i in known]}
        page = int(query["page"][0])
        self.requests.append(page)
        if self.hook:
            self.hook(page)
        return self.payload(page)


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.db = Catalog()
        self.api = FakeApi()
        self.now = 1_000_000.0
        self.syncs = []

    def tearDown(self):
        for s in self.syncs:
            s.stop()
        self.db.close()

    def make(self, **kw) -> CatalogSync:
        kw.setdefault("interval_ms", 0)
        kw.setdefault("retry_delays", (0.05,))
        s = CatalogSync(self.db, fetch=kw.pop("fetch", self.api), clock=lambda: self.now, **kw)
        self.syncs.append(s)
        return s

    def test_a_sync_that_was_stopped_does_not_start_again_and_does_not_hang(self):
        s = self.make()
        s.stop()  # for good: its worker is gone
        self.assertFalse(s.start())
        self.assertFalse(s.active)
        self.assertEqual(self.api.requests, [])

    def test_downloads_every_page_and_skips_works_without_images(self):
        s = self.make()
        added, states = [], []
        s.connect("added", lambda _s, n: added.append(n))
        s.connect("state-changed", lambda *_: states.append(s.state))
        self.assertTrue(s.start())
        self.assertEqual(s.state, SYNCING)
        self.assertTrue(pump(until=lambda: not s.active))
        self.assertEqual(self.api.requests, [1, 2, 3])
        self.assertEqual(self.db.count(), 225)  # 250 minus every tenth
        self.assertEqual(sum(added), 225)
        self.assertEqual(s.state, IDLE)
        self.assertEqual(self.db.get(1).title, "Work 1")
        self.assertEqual(self.db.get(1).artist, "Artist 1 (French, 1800–1900)")
        self.assertIsNone(self.db.get(10))
        self.assertIsNone(self.db.meta_get("sync_next_page"))
        self.assertEqual(self.db.meta_get("sync_done_at"), str(self.now))
        self.assertIn(SYNCING, states)
        # Up to date: nothing to do, and no request is made.
        self.assertFalse(self.make().start())
        self.assertEqual(self.api.requests, [1, 2, 3])

    def test_progress_is_a_fraction_of_the_pages(self):
        seen = []
        s = self.make()
        s.connect("state-changed", lambda *_: seen.append(s.fraction))
        s.start()
        pump(until=lambda: not s.active)
        fractions = [f for f in seen if f is not None]
        self.assertEqual(fractions, sorted(fractions))
        self.assertTrue(all(0 <= f < 1 for f in fractions))
        self.assertIsNone(s.fraction)  # finished: no progress to show

    def test_an_interrupted_download_continues_where_it_stopped(self):
        first = self.make(interval_ms=60_000)  # pauses a minute after each page
        first.start()
        self.assertTrue(pump(until=lambda: self.db.meta_get("sync_next_page") == "2"))
        first.stop()
        self.assertEqual(self.api.requests, [1])
        self.assertEqual(self.db.count(), 90)

        second = self.make()
        self.assertTrue(second.start())
        self.assertTrue(pump(until=lambda: not second.active))
        self.assertEqual(self.api.requests, [1, 2, 3])  # page 1 was not asked for again
        self.assertEqual(self.db.count(), 225)

    def test_a_later_check_stops_early_when_nothing_changed(self):
        self.api.total = 1000  # 10 pages
        first = self.make()
        first.start()
        self.assertTrue(pump(until=lambda: not first.active))
        self.assertEqual(len(self.api.requests), 10)

        self.now += 15 * 24 * 3600  # two weeks pass
        self.api.requests.clear()
        self.api.updated[5] = "2026-03-01"  # one work was changed on page 1
        again = self.make()
        self.assertTrue(again.start())
        self.assertEqual(again.mode, "refresh")
        self.assertIsNone(again.fraction)
        self.assertTrue(pump(until=lambda: not again.active))
        # page 1 has the change, then three quiet pages end the check
        self.assertEqual(self.api.requests, [1, 2, 3, 4])
        self.assertEqual(self.db.updated_at_of([5]), {5: "2026-03-01"})

    def test_a_forced_refresh_runs_even_when_up_to_date(self):
        s = self.make()
        s.start()
        pump(until=lambda: not s.active)
        self.api.requests.clear()
        again = self.make()
        self.assertTrue(again.start(force=True))
        pump(until=lambda: not again.active)
        self.assertEqual(self.api.requests, [1, 2, 3])  # nothing changed, but 3 pages are the whole list

    # ---- a forced refresh must not throw away an unfinished download ---------------------

    def test_a_forced_refresh_continues_an_unfinished_first_download(self):
        first = self.make(interval_ms=60_000)
        first.start()
        self.assertTrue(pump(until=lambda: self.db.meta_get("sync_next_page") == "2"))
        first.stop()
        self.assertEqual(self.api.requests, [1])

        again = self.make()
        self.assertTrue(again.start(force=True))  # the user chose Refresh Collection
        self.assertEqual(again.mode, "full")
        self.assertTrue(pump(until=lambda: not again.active))
        self.assertEqual(self.api.requests, [1, 2, 3])  # page 1 was not downloaded a second time
        self.assertEqual(self.db.count(), 225)

    def test_a_forced_refresh_starts_an_unfinished_check_again_but_a_plain_start_continues_it(self):
        self.run_pass()
        self.now += 15 * 24 * 3600
        self.db.meta_set(sync_next_page="3", sync_mode="refresh")  # a check that was cut short
        self.api.requests.clear()
        self.run_pass()
        self.assertEqual(self.api.requests, [3])  # continued
        self.db.meta_set(sync_next_page="3", sync_mode="refresh")
        self.api.requests.clear()
        self.run_pass(force=True)
        self.assertEqual(self.api.requests, [1, 2, 3])  # the user wants the latest: from the top

    # ---- works that the museum withdrew ---------------------------------------------------

    def run_pass(self, force=False, **kw) -> CatalogSync:
        s = self.make(**kw)
        self.assertTrue(s.start(force=force))
        self.assertTrue(pump(until=lambda: not s.active))
        return s

    def test_a_full_pass_that_finds_nothing_missing_asks_nothing_more(self):
        self.run_pass()
        self.assertEqual(self.api.id_requests, [])
        self.assertEqual(self.db.meta_get("sync_full_at"), str(self.now))
        self.assertIsNone(self.db.meta_get("sync_phase"))

    def test_withdrawn_works_and_works_without_an_image_are_removed_by_the_next_full_pass(self):
        self.run_pass()
        self.assertEqual(self.db.count(), 225)
        self.now += 181 * 24 * 3600
        self.api.gone = {5}  # withdrawn
        self.api.no_image = {7}  # still there, but nothing to show
        self.api.requests.clear()

        removed = []
        again = self.make()
        again.connect("removed", lambda _s, n: removed.append(n))
        self.assertTrue(again.start())
        self.assertEqual(again.mode, "full")
        self.assertTrue(pump(until=lambda: not again.active))
        self.assertEqual(self.api.requests, [1, 2, 3])
        self.assertEqual(self.api.id_requests, [[5, 7], [5, 7]])  # only the two that were not met; asked twice, as one answer is no proof
        self.assertIsNone(self.db.get(5))
        self.assertIsNone(self.db.get(7))
        self.assertEqual(self.db.count(), 223)
        self.assertEqual(sum(removed), 2)
        self.assertEqual(again.state, IDLE)
        self.assertIsNone(self.db.meta_get("sync_phase"))
        self.assertEqual(self.db.meta_get("sync_full_at"), str(self.now))
        self.assertEqual(self.db._db.execute("SELECT COUNT(*) FROM pass_seen").fetchone()[0], 0)  # tidied up

    def test_a_work_that_only_slipped_between_two_pages_is_kept(self):
        self.run_pass()
        self.now += 181 * 24 * 3600
        self.api.unlisted = {42}  # the list moved while it was being read: 42 was not on any page
        self.run_pass()
        self.assertEqual(self.api.id_requests, [[42]])  # it was asked about, and the museum still has it
        self.assertIsNotNone(self.db.get(42))
        self.assertEqual(self.db.count(), 225)

    def test_a_full_pass_of_the_aic_never_touches_another_museums_works(self):
        self.run_pass()
        other = data.Artwork(
            id=sources.make_id(1, 5), title="From Cleveland", artist="", year="", medium="", style="", origin="",
            image_id="cma-5", alt="", ratio=1.0, source="cma",
        )  # fmt: skip
        self.db.upsert([other])
        self.now += 181 * 24 * 3600
        self.api.gone = {5}
        self.assertTrue(self.make().start())
        self.assertTrue(pump(until=lambda: self.db.get(5) is None))
        self.assertEqual(self.db.get(other.id), other)
        self.assertNotIn(other.id, [i for asked in self.api.id_requests for i in asked])

    def test_a_museum_that_is_switched_off_is_set_aside_and_goes_on_where_it_was(self):
        on = [False]
        made = self.make(enabled=lambda: on[0])
        self.assertFalse(made.start())
        on[0] = True
        self.assertTrue(made.start())
        made.suspend()  # the first answer is on its way
        self.assertFalse(made.active)
        pump(0.3)
        self.assertEqual(self.db.count(), 0)
        self.assertTrue(made.start())
        self.assertTrue(pump(until=lambda: not made.active))
        self.assertEqual(self.db.count(), 225)

    def test_the_favorites_are_never_removed(self):
        self.run_pass()
        self.now += 181 * 24 * 3600
        self.api.gone = {5, 6}
        self.run_pass(protected=lambda: [5])
        self.assertEqual(self.api.id_requests, [[6], [6]])  # 5 is a favorite: not even asked about
        self.assertIsNotNone(self.db.get(5))
        self.assertIsNone(self.db.get(6))

    def test_a_favorite_added_while_the_check_runs_is_not_removed(self):
        self.run_pass()
        self.now += 181 * 24 * 3600
        self.api.gone = {5, 6}
        calls = []

        def protected():
            calls.append(1)
            return [] if len(calls) == 1 else [5]  # the first look is at the start; later the user stars 5

        self.run_pass(protected=protected)
        self.assertIsNotNone(self.db.get(5))
        self.assertIsNone(self.db.get(6))
        self.assertEqual(self.api.id_requests, [[5, 6], [6]])  # the kept work is not asked about again and again

    def test_many_works_unknown_at_once_look_like_a_failure_and_are_kept(self):
        self.run_pass()
        self.now += 181 * 24 * 3600
        self.api.gone = set(range(1, 14)) - {10}  # twelve works, and the museum knows none of them
        self.run_pass()
        self.assertEqual(len(self.api.id_requests[0]), 12)
        self.assertEqual(self.db.count(), 225)  # nothing is removed on such evidence

    def test_an_answer_cut_short_does_not_remove_the_works_it_lacks(self):
        self.run_pass()
        self.now += 181 * 24 * 3600
        self.api.unlisted = set(range(20, 60))  # slipped between pages: the check asks about them
        self.api.cut_next_ids = 3  # ...and the first answer holds only three of them, without any error
        self.run_pass()
        first, second = self.api.id_requests
        self.assertEqual(len(first), 36)  # the 40, less the four that have no image
        self.assertEqual(len(second), 33)  # asked about again: only those that were left out
        self.assertEqual(self.db.count(), 225)  # the museum still has all of them: none was removed

    def test_an_answer_that_ignores_the_question_removes_nothing_and_the_check_continues_later(self):
        self.run_pass()
        self.now += 181 * 24 * 3600
        self.api.gone = {5}
        self.api.ignore_ids = True  # the answer holds works that were not asked about
        s = self.make()
        s.start()
        self.assertTrue(pump(until=lambda: not s.active))
        self.assertEqual(s.state, ERROR)
        self.assertIsNotNone(self.db.get(5))
        self.assertEqual(self.db.meta_get("sync_phase"), "verify")

        self.api.ignore_ids = False
        self.api.requests.clear()
        self.run_pass()
        self.assertEqual(self.api.requests, [])  # the list is not read again: only the check goes on
        self.assertIsNone(self.db.get(5))
        self.assertIsNone(self.db.meta_get("sync_phase"))

    def test_a_full_pass_is_repeated_only_every_half_year(self):
        self.run_pass()
        self.now += 15 * 24 * 3600
        self.assertEqual(self.run_pass().mode, "refresh")
        self.now += 170 * 24 * 3600  # 185 days since the full pass
        self.assertEqual(self.run_pass().mode, "full")

    def test_a_catalog_of_an_older_version_counts_its_last_check_as_the_full_pass(self):
        self.run_pass()
        self.db.meta_set(sync_full_at=None)  # older versions did not note it
        self.now += 15 * 24 * 3600
        self.assertEqual(self.run_pass().mode, "refresh")

    def test_a_pass_begun_by_an_older_version_checks_nothing(self):
        first = self.make(interval_ms=60_000)
        first.start()
        self.assertTrue(pump(until=lambda: self.db.meta_get("sync_next_page") == "2"))
        first.stop()
        self.db.meta_set(sync_tracked=None)  # the older version did not note the works it met
        self.db.upsert([data.Artwork(9999, "Old", "", "", "", "", "", "old-image", "", 1.0)])
        self.run_pass()
        self.assertEqual(self.api.id_requests, [])  # otherwise 100 works of page 1 would all be asked about
        self.assertEqual(self.db.count(), 226)
        self.assertIsNotNone(self.db.get(9999))

    def test_offline_keeps_trying_and_goes_on_when_the_connection_returns(self):
        offline = {"on": True}

        def hook(page):
            if offline["on"]:
                raise urllib.error.URLError("no route to host")

        self.api.hook = hook
        s = self.make()
        s.start()
        self.assertTrue(pump(until=lambda: s.state == OFFLINE))
        self.assertTrue(s.active)
        self.assertEqual(self.db.count(), 0)
        offline["on"] = False
        self.assertTrue(pump(until=lambda: not s.active))
        self.assertEqual(s.state, IDLE)
        self.assertEqual(self.db.count(), 225)

    def test_network_changed_does_not_wait_for_the_next_retry(self):
        calls = {"n": 0}

        def hook(page):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("offline")

        self.api.hook = hook
        s = self.make(retry_delays=(600,))  # the normal retry would be ten minutes away
        s.start()
        self.assertTrue(pump(until=lambda: s.state == OFFLINE))
        s.network_changed(False)  # still no network: nothing happens
        pump(0.3)
        self.assertEqual(calls["n"], 1)
        s.network_changed(True)
        self.assertTrue(pump(until=lambda: not s.active, timeout=15))
        self.assertEqual(self.db.count(), 225)

    def test_a_huge_retry_after_is_cut_down(self):
        failures = {"left": 1}

        def busy(page):
            if failures["left"]:
                failures["left"] -= 1
                raise urllib.error.HTTPError("u", 429, "Too Many Requests", {"Retry-After": "99999999999"}, None)

        self.api.hook = busy
        with mock.patch.object(sync, "MAX_RETRY_S", 0.05):  # an hour, for the test
            s = self.make()
            s.start()
            self.assertTrue(pump(until=lambda: not s.active))
        self.assertEqual(s.state, IDLE)  # it did not even reach the timer, once: OverflowError stalled the pass
        self.assertEqual(self.db.count(), 225)

    def test_retry_after_zero_does_not_mean_at_once(self):
        stamps = []

        def busy(page):
            stamps.append(time.monotonic())
            if len(stamps) == 1:
                raise urllib.error.HTTPError("u", 429, "Too Many Requests", {"Retry-After": "0"}, None)

        self.api.hook = busy
        s = self.make(interval_ms=300)
        s.start()
        self.assertTrue(pump(until=lambda: not s.active))
        self.assertGreaterEqual(stamps[1] - stamps[0], 0.25)  # the usual pace, not a loop of requests

    def test_server_trouble_is_retried_and_a_refusal_stops_the_pass(self):
        failures = {"left": 2}

        def busy(page):
            if failures["left"]:
                failures["left"] -= 1
                raise urllib.error.HTTPError("u", 429, "Too Many Requests", {"Retry-After": "0"}, None)

        self.api.hook = busy
        s = self.make()
        states = []
        s.connect("state-changed", lambda *_: states.append(s.state))
        s.start()
        self.assertTrue(pump(until=lambda: not s.active))
        self.assertIn(ERROR, states)  # it was noticed, and then it passed
        self.assertEqual(s.state, IDLE)
        self.assertEqual(self.db.count(), 225)

        # A refusal of page 2 (as for a page that is too deep) stops the pass; the first page stays.
        db = Catalog()
        api = FakeApi()

        def refuse(page):
            if page == 2:
                raise urllib.error.HTTPError("u", 400, "Bad Request", {}, None)

        api.hook = refuse
        s2 = CatalogSync(db, fetch=api, interval_ms=0, clock=lambda: self.now)
        self.syncs.append(s2)
        s2.start()
        self.assertTrue(pump(until=lambda: s2.state == ERROR and not s2.active))
        self.assertEqual(api.requests, [1, 2])  # no endless asking
        self.assertEqual(db.count(), 90)
        self.assertEqual(db.meta_get("sync_next_page"), "2")  # the next start tries page 2 again
        api.hook = None
        s3 = CatalogSync(db, fetch=api, interval_ms=0, clock=lambda: self.now)
        self.syncs.append(s3)
        self.assertTrue(s3.start())
        self.assertTrue(pump(until=lambda: not s3.active))
        self.assertEqual(db.count(), 225)
        db.close()

    def test_answers_that_are_not_the_documented_format_end_in_an_error(self):
        def garbage(url):
            return {"data": [{"id": 1, "title": "x", "image_id": "i", "thumbnail": 5}], "pagination": {"total_pages": "many"}}

        s = self.make(fetch=garbage)
        s.start()
        self.assertTrue(pump(until=lambda: not s.active))
        self.assertEqual(s.state, ERROR)

    def test_an_empty_page_in_the_middle_is_a_hole_not_the_end(self):
        asked = []

        def holey(url):
            payload = self.api(url)
            page = int(parse_qs(urlparse(url).query)["page"][0]) if "page=" in url else 0
            asked.append(page)
            if page == 2 and asked.count(2) == 1:  # the first answer for page 2 is empty, pagination unchanged
                payload["data"] = []
            return payload

        s = self.make(fetch=holey)
        s.start()
        self.assertTrue(pump(until=lambda: not s.active))
        self.assertEqual(asked.count(2), 2)  # asked again
        self.assertEqual(self.db.count(), 225)  # nothing lost
        self.assertEqual(s.state, IDLE)

    def test_pages_that_stay_empty_end_in_an_error_and_do_not_finish_the_download(self):
        def empty_page_two(url):
            payload = self.api(url)
            if "page=2" in url:
                payload["data"] = []
            return payload

        s = self.make(fetch=empty_page_two)
        s.start()
        self.assertTrue(pump(until=lambda: not s.active))
        self.assertEqual(s.state, ERROR)
        self.assertIsNone(self.db.meta_get("sync_done_at"))  # not "done": the next start continues
        self.assertEqual(self.db.meta_get("sync_next_page"), "2")

    def test_a_missing_total_after_the_first_page_does_not_cut_the_list_short(self):
        def no_total(url):
            payload = self.api(url)
            if "page=2" in url:
                payload["pagination"] = {}
            return payload

        s = self.make(fetch=no_total)
        s.start()
        self.assertTrue(pump(until=lambda: not s.active))
        self.assertEqual(s.state, ERROR)
        self.assertIsNone(self.db.meta_get("sync_done_at"))

    def test_an_answer_of_the_wrong_shape_ends_in_an_error_instead_of_stalling(self):
        for pagination in ("many", [1, 2], 5):
            def odd(url, pagination=pagination):
                payload = self.api(url)
                payload["pagination"] = pagination
                return payload

            s = self.make(fetch=odd)
            s.start()
            self.assertTrue(pump(until=lambda: not s.active), pagination)
            self.assertEqual(s.state, ERROR, pagination)

    def test_a_record_with_odd_types_is_skipped_and_the_download_goes_on(self):
        def odd_record(url):
            payload = self.api(url)
            for rec in payload["data"]:
                if rec["id"] == 121:
                    rec["title"], rec["thumbnail"] = 5, "oops"  # would have raised AttributeError
            return payload

        s = self.make(fetch=odd_record)
        s.start()
        self.assertTrue(pump(until=lambda: not s.active))
        self.assertEqual(s.state, IDLE)
        self.assertEqual(self.db.count(), 224)  # 225 minus the one that cannot be shown

    def test_a_snapshot_download_that_was_cut_off_is_waited_for_not_given_up(self):
        from artwaita import net

        s = self.make()
        # Like a lost connection: the first time it is retried, and only a long silence ends in the API crawl.
        self.assertFalse(s._give_up_snapshot(net.TruncatedError("the connection ended after 400 of 1000 bytes")))
        self.now += sync.SNAPSHOT_PATIENCE_S
        self.assertTrue(s._give_up_snapshot(net.TruncatedError("again")))

    def test_a_single_page_without_pagination_info_finishes(self):
        def bare(url):
            return {"data": [item(1), item(2)]}

        s = self.make(fetch=bare)
        s.start()
        self.assertTrue(pump(until=lambda: not s.active))
        self.assertEqual(self.db.count(), 2)

    def test_stop_ends_everything(self):
        s = self.make(interval_ms=60_000)
        s.start()
        pump(until=lambda: self.api.requests == [1])
        s.stop()
        pump(0.2)
        self.assertEqual(self.api.requests, [1])


class HttpTests(unittest.TestCase):
    """The real request: URL, headers, compression."""

    @classmethod
    def setUpClass(cls):
        cls.api = FakeApi(total=130)
        cls.seen = []
        api, seen = cls.api, cls.seen

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}))  # names are case-insensitive
                body = gzip.compress(json.dumps(api.payload(int(parse_qs(urlparse(self.path).query)["page"][0]))).encode())
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def test_asks_politely_for_exactly_what_it_needs(self):
        db = Catalog()
        s = CatalogSync(db, api_base=f"http://127.0.0.1:{self.server.server_address[1]}/api/v1", interval_ms=0)
        s.start()
        self.assertTrue(pump(until=lambda: not s.active))
        s.stop()
        self.assertEqual(db.count(), 117)  # 130 minus every tenth
        path, headers = self.seen[0]
        query = parse_qs(urlparse(path).query)
        self.assertEqual(urlparse(path).path, "/api/v1/artworks")
        self.assertEqual(query["limit"], ["100"])
        self.assertEqual(query["fields"], [data.API_FIELDS])
        self.assertTrue(headers["aic-user-agent"].startswith("Artwaita/"))
        self.assertIn("gzip", headers["accept-encoding"])
        self.assertEqual([urlparse(p).query.split("&")[0] for p, _h in self.seen], ["page=1", "page=2"])
        db.close()

    def test_request_spacing_follows_the_museums_rule(self):
        self.assertGreaterEqual(sync.REQUEST_INTERVAL_MS, 1000)  # at most one request per second


class FakeSnapshots:
    """Plays the host of the snapshot: `__call__` is what CatalogSync runs in its worker thread to get it."""

    def __init__(self, folder: str):
        self.folder = folder
        self.calls = 0
        self.urls: list[str] = []
        self.created = "2026-01-01T00:00:00Z"
        self.works: list[data.Artwork] = []
        self.failures: list[Exception] = []  # raised by the next calls, one each, in order
        self.cut = False  # hand out a file that stops half way

    def set_from(self, api: FakeApi, created: str | None = None) -> None:
        """The snapshot is the museum as it is now (the works with an image, as the dump would have them)."""
        listed = [i for i in range(1, api.total + 1) if i not in api.gone and i not in api.unlisted]
        self.works = [a for a in (data.parse_api_item(api.record(i)) for i in listed) if a]
        self.created = created or self.created

    def __call__(self, url: str, work_dir: str):
        self.calls += 1
        self.urls.append(url)
        if self.failures:
            raise self.failures.pop(0)
        out = os.path.join(self.folder, f"out{self.calls}")
        manifest = snapshot.write(self.works, out, self.created)
        os.makedirs(work_dir, exist_ok=True)
        path = os.path.join(work_dir, f"snapshot-{self.calls}.part")
        shutil.copy(os.path.join(out, manifest["file"]), path)
        if self.cut:
            raw = open(path, "rb").read()
            open(path, "wb").write(raw[: len(raw) * 7 // 10])
        return path, snapshot.check_manifest(manifest)


class MuseumSyncTests(unittest.TestCase):
    """The museums that come from snapshots alone (museumsync.py), with real snapshot files and no network."""

    BASE = "https://example.org/r/manifest.json"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = os.path.join(self.tmp.name, "release")
        os.makedirs(self.out)
        self.db = Catalog()
        self.addCleanup(self.db.close)
        self.now = 1_000_000.0
        self.on = ["cma"]
        self.favorites: list[int] = []
        self.metered = False
        self.downloads: list[str] = []
        self.offline = 0

    def work(self, museum, n, **kw):
        fields = dict(artist="", year="", medium="", style="S", origin="", alt="", ratio=1.0)
        fields.update(kw)
        return data.Artwork(
            id=sources.make_id(sources.NUMBERS[museum], n), title=f"{museum} {n}", source=museum,
            image_id=f"{museum}-{n}", image_path=f"{n}/{n}", **fields,
        )  # fmt: skip

    def publish(self, museum, numbers):
        snapshot.write([self.work(museum, n) for n in numbers], self.out, "2026-01-01T00:00:00Z", source=museum)

    def load(self, url, work_dir, known_sha256=""):
        def fetch(address, *_args, **_kw):
            if self.offline:
                self.offline -= 1
                raise ConnectionError("no network")
            try:
                with open(os.path.join(self.out, address.rsplit("/", 1)[1]), "rb") as f:
                    return f.read()
            except FileNotFoundError:
                raise urllib.error.HTTPError(address, 404, "Not Found", {}, None) from None

        def fetch_file(address, path, *_args):
            self.downloads.append(address.rsplit("/", 1)[1])
            payload = fetch(address)
            with open(path, "wb") as f:
                f.write(payload)
            return hashlib.sha256(payload).hexdigest(), len(payload)

        return snapshot.download(url, work_dir, fetch=fetch, fetch_file=fetch_file, known_sha256=known_sha256)

    def make(self):
        made = museumsync.MuseumSync(
            self.db, lambda: list(self.on), snapshot_url=self.BASE, protected=lambda: self.favorites,
            clock=lambda: self.now, load=self.load, work_dir=os.path.join(self.tmp.name, "work"),
            metered=lambda: self.metered, retry_delays=(0.01,),
        )  # fmt: skip
        self.addCleanup(made.stop)
        return made

    def run_sync(self, made=None, **kw):
        made = made or self.make()
        self.assertTrue(made.start(**kw))
        self.assertTrue(pump(until=lambda: not made.active))
        return made

    def numbers(self, museum="cma"):
        return sorted(sources.split_id(i)[1] for i in self.db.ids_of(museum))

    def test_a_museum_is_read_in_and_left_alone_while_its_data_is_the_same(self):
        self.publish("cma", range(1, 601))
        made = self.run_sync()
        self.assertEqual((made.state, self.numbers()), (sync.IDLE, list(range(1, 601))))
        self.assertFalse(made.start())  # not due yet
        self.now += sync.REFRESH_AFTER_S + 1
        self.run_sync()
        self.assertEqual(len(self.downloads), 1)  # the manifest names the same data: not downloaded again
        self.assertEqual(os.listdir(os.path.join(self.tmp.name, "work")), [])

    def test_withdrawn_works_go_and_favorites_stay(self):
        self.publish("cma", range(1, 11))
        self.run_sync()
        self.db.upsert([self.work("met", 1)])
        self.favorites = [sources.make_id(1, 2)]
        self.publish("cma", range(5, 11))
        self.run_sync(force=True)
        self.assertEqual(self.numbers(), [2, 5, 6, 7, 8, 9, 10])
        self.assertEqual(self.numbers("met"), [1])  # not this museum's to judge

    def test_a_snapshot_that_lost_most_of_the_works_removes_nothing(self):
        self.publish("cma", range(1, 301))
        self.run_sync()
        self.publish("cma", range(1, 11))
        self.run_sync(force=True)
        self.assertEqual(len(self.numbers()), 300)

    def test_a_museum_without_a_snapshot_is_said_to_be_missing_and_the_next_is_read(self):
        self.on = ["aic", "cma", "met"]
        self.publish("met", [1])
        made = self.run_sync()
        self.assertEqual((made.state, made.museum), (museumsync.MISSING, "cma"))
        self.assertEqual(self.numbers("met"), [1])

    def test_without_a_connection_it_tries_again(self):
        self.publish("cma", [1])
        self.offline = 2
        states = []
        made = self.make()
        made.connect("state-changed", lambda *_: states.append(made.state))
        self.run_sync(made)
        self.assertIn(sync.OFFLINE, states)
        self.assertEqual(self.numbers(), [1])

    def test_a_metered_connection_is_waited_out_unless_the_user_asks(self):
        self.publish("cma", [1])
        self.metered = True
        made = self.make()
        self.assertTrue(made.start())
        self.assertEqual(made.state, sync.PAUSED)
        self.assertEqual(self.downloads, [])
        made.start(force=True)
        self.assertTrue(pump(until=lambda: not made.active))
        self.assertEqual(self.numbers(), [1])

    def test_switching_a_museum_off_sets_its_download_aside(self):
        self.publish("cma", range(1, 2001))
        made = self.make()
        made.start()
        self.on = ["aic"]
        made.update()
        self.assertFalse(made.active)
        pump(0.3)  # the answer that was on its way is ignored
        self.assertEqual((made.state, self.numbers()), (sync.IDLE, []))


class SnapshotSyncTests(unittest.TestCase):
    """The first pass starts from a snapshot; the API only tells what changed since."""

    URL = "https://example.test/snap/manifest.json"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = os.path.join(self.tmp.name, "work")
        self.db = Catalog()
        self.api = FakeApi(total=1000)  # ten pages, 900 of them showable
        self.host = FakeSnapshots(self.tmp.name)
        self.host.set_from(self.api)
        self.now = 1_000_000.0
        self.syncs = []
        self.metered, self.allowed = False, False  # the connection, and the user's setting

    def tearDown(self):
        for s in self.syncs:
            s.stop()
        self.db.close()

    def make(self, **kw) -> CatalogSync:
        kw.setdefault("snapshot_url", self.URL)
        kw.setdefault("load_snapshot", self.host)
        kw.setdefault("metered", lambda: self.metered)
        kw.setdefault("metered_allowed", lambda: self.allowed)
        s = CatalogSync(self.db, interval_ms=0, retry_delays=(0.05,), fetch=self.api, clock=lambda: self.now,
                        work_dir=self.work, **kw)  # fmt: skip
        self.syncs.append(s)
        return s

    def run_pass(self, force=False, **kw) -> CatalogSync:
        s = self.make(**kw)
        self.assertTrue(s.start(force=force))
        self.assertTrue(pump(until=lambda: not s.active))
        return s

    def pass_seen(self) -> int:
        return self.db._db.execute("SELECT COUNT(*) FROM pass_seen").fetchone()[0]

    # ---- the first start ---------------------------------------------------------------

    def test_the_first_start_reads_the_snapshot_and_asks_the_api_only_what_changed(self):
        self.api.updated = {3: "2026-03-01", 4: "2026-03-01"}  # changed after the snapshot was made
        s = self.make()
        added, fractions = [], []
        s.connect("added", lambda _s, n: added.append(n))
        s.connect("state-changed", lambda *_: fractions.append(s.fraction))
        self.assertTrue(s.start())
        self.assertEqual(s.mode, "full")  # to the user it is still the download of the collection
        self.assertTrue(pump(until=lambda: not s.active))

        self.assertEqual(self.host.calls, 1)
        self.assertEqual(self.host.urls, [self.URL])
        self.assertEqual(self.api.requests, [1, 2, 3, 4])  # not ten pages: it stops when three in a row are as they were
        self.assertEqual(self.api.id_requests, [])
        self.assertEqual(self.db.count(), 900)
        self.assertEqual(sum(added), 900)
        self.assertEqual(self.db.get(3).updated_at, "2026-03-01")  # the change since the snapshot was applied
        self.assertEqual(self.db.get(5).updated_at, "2026-01-01")
        self.assertTrue(any(f is not None and 0 < f < 1 for f in fractions))  # the reading showed its progress
        self.assertEqual(s.state, IDLE)
        self.assertEqual(self.db.meta_get("sync_done_at"), str(self.now))
        self.assertEqual(self.db.meta_get("sync_full_at"), str(self.now))
        self.assertEqual(self.db.meta_get("snapshot_created"), "2026-01-01T00:00:00Z")
        for key in ("sync_phase", "sync_next_page", "sync_mode", "sync_tracked"):
            self.assertIsNone(self.db.meta_get(key), key)
        self.assertEqual(self.pass_seen(), 0)
        self.assertEqual(os.listdir(self.work), [])  # the downloaded file is gone

    def test_without_an_address_the_snapshot_is_never_looked_for(self):
        s = self.run_pass(snapshot_url="")
        self.assertEqual(self.host.calls, 0)
        self.assertEqual(self.api.requests, list(range(1, 11)))  # the whole list, as before
        self.assertEqual(self.db.count(), 900)
        self.assertEqual(s.state, IDLE)

    def test_without_a_snapshot_the_app_waits_instead_of_reading_the_whole_list(self):
        def missing(url, folder):
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

        s = self.make(load_snapshot=missing, crawl_fallback=False)
        s.start()
        self.assertTrue(pump(until=lambda: s.state == sync.WAITING), s.state)
        pump(0.2)
        self.assertEqual(self.api.requests, [])  # not one request to the museum
        self.assertFalse(s.active)
        self.assertTrue(s._timer)  # it looks again later
        s._load_snapshot = self.host  # published meanwhile; "the next start" or the timer finds it
        s.start()
        self.assertTrue(pump(until=lambda: s.state == IDLE), s.state)
        self.assertEqual(self.host.calls, 1)
        s.stop()

    def test_a_crawl_left_over_by_an_earlier_version_turns_to_the_snapshot(self):
        self.db.meta_set(sync_next_page="7", sync_mode="full", sync_tracked="1")
        self.run_pass(crawl_fallback=False)
        self.assertEqual(self.host.calls, 1)
        self.assertNotIn(7, self.api.requests)

    def test_the_gallery_keeps_the_works_that_ship_with_the_app_first(self):
        self.db.upsert([data.Artwork(1, "Shipped", "", "", "", "", "", "ship-1", "", 1.0)], replace=False)
        self.run_pass()
        self.assertEqual(self.db.page(offset=0, limit=2)[0].id, 1)  # still the first
        self.assertEqual(self.db.get(1).title, "Work 1")  # but now as the museum has it

    # ---- no snapshot to be had ----------------------------------------------------------

    def not_found(self):
        return urllib.error.HTTPError(self.URL, 404, "Not Found", None, None)

    def test_a_snapshot_that_is_not_there_gives_way_to_the_whole_list(self):
        self.host.failures = [self.not_found()] * 10  # no snapshot at all: a wrong address, or it was withdrawn
        s = self.run_pass()
        self.assertEqual(self.host.calls, 1 + sync.SNAPSHOT_NOT_FOUND_RETRIES)  # asked once more, then the list
        self.assertEqual(self.api.requests, list(range(1, 11)))
        self.assertEqual(self.db.count(), 900)
        self.assertIsNone(self.db.meta_get("snapshot_created"))
        self.assertEqual(s.state, IDLE)
        self.assertEqual(self.db.meta_get("sync_full_at"), str(self.now))

    def test_a_snapshot_that_is_missing_for_a_moment_is_found_on_the_second_try(self):
        """While a new snapshot is published, the manifest is not there for a second or two."""
        self.host.failures = [self.not_found()]
        s = self.make()
        states = []
        s.connect("state-changed", lambda *_: states.append(s.state))
        self.assertTrue(s.start())
        self.assertTrue(pump(until=lambda: not s.active))
        self.assertEqual(self.host.calls, 2)
        self.assertEqual(self.api.requests, [1, 2, 3])  # the snapshot was used: only what changed was asked
        self.assertEqual(self.db.count(), 900)
        self.assertEqual(self.db.meta_get("snapshot_created"), "2026-01-01T00:00:00Z")
        self.assertNotIn(ERROR, states)  # nothing is shown to the user: the wait is part of the download
        self.assertIn(SYNCING, states)
        self.assertEqual(s.state, IDLE)

    def test_a_snapshot_that_is_not_published_costs_one_quiet_wait_and_no_error(self):
        """The address of a release that does not exist: what a first start meets until the snapshot is published."""
        self.host.failures = [self.not_found()] * 10
        s = self.make()
        states = []
        s.connect("state-changed", lambda *_: states.append(s.state))
        s.start()
        self.assertTrue(pump(until=lambda: not s.active))
        self.assertEqual(self.host.calls, 2)  # one try, one more, then the list
        self.assertNotIn(ERROR, states)  # the status line never says that something went wrong
        self.assertNotIn(OFFLINE, states)
        self.assertEqual(self.db.count(), 900)

    def test_a_server_error_of_the_snapshot_host_is_still_shown_and_still_tried_three_times(self):
        self.host.failures = [urllib.error.HTTPError(self.URL, 503, "Unavailable", None, None)] * 10
        s = self.make()
        states = []
        s.connect("state-changed", lambda *_: states.append(s.state))
        s.start()
        self.assertTrue(pump(until=lambda: not s.active))
        self.assertEqual(self.host.calls, 1 + sync.SNAPSHOT_RETRIES)
        self.assertIn(ERROR, states)

    def test_other_refusals_of_the_snapshot_host_are_still_final(self):
        for code in (400, 401, 403, 410):
            with self.subTest(code=code):
                self.setUp()
                self.host.failures = [urllib.error.HTTPError(self.URL, code, "No", None, None)]
                self.run_pass()
                self.assertEqual(self.host.calls, 1)  # not asked again
                self.assertEqual(self.api.requests, list(range(1, 11)))
                self.tearDown()

    def test_a_404_on_a_page_of_the_api_is_still_not_asked_again(self):
        def refuse(page):
            raise urllib.error.HTTPError("u", 404, "Not Found", {}, None)

        self.api.hook = refuse
        s = self.run_pass(snapshot_url="")
        self.assertEqual(self.api.requests, [1])
        self.assertEqual(s.state, ERROR)
        self.assertFalse(s.active)

    def test_a_data_file_that_was_deleted_after_the_manifest_was_read_is_found_in_the_new_manifest(self):
        """The real download, with the manifest of last week and a data file that is already gone."""
        old = snapshot.write(self.host.works[:300], os.path.join(self.tmp.name, "old"), "2025-12-01T00:00:00Z")
        new = snapshot.write(self.host.works, os.path.join(self.tmp.name, "new"), "2026-01-01T00:00:00Z")
        self.assertNotEqual(old["file"], new["file"])
        manifests = [old, new]  # what the host gives, one after the other: the manifest was replaced in between
        asked = []

        def fetch(url, accept, timeout, max_bytes=0):
            asked.append(url)
            return json.dumps(manifests.pop(0)).encode()

        def fetch_file(url, dest, timeout, max_bytes):
            asked.append(url)
            if url.endswith(old["file"]):
                raise urllib.error.HTTPError(url, 404, "Not Found", None, None)  # deleted by the publication
            shutil.copy(os.path.join(self.tmp.name, "new", new["file"]), dest)
            return new["sha256"], new["size"]

        def load(url, work_dir):
            return snapshot.download(url, work_dir, fetch=fetch, fetch_file=fetch_file)

        s = self.run_pass(load_snapshot=load)
        self.assertEqual([u.rsplit("/", 1)[1] for u in asked], ["manifest.json", old["file"], "manifest.json", new["file"]])
        self.assertEqual(self.db.count(), 900)  # the new snapshot, whole
        self.assertEqual(self.api.requests, [1, 2, 3])  # and the API was only asked what changed
        self.assertEqual(self.db.meta_get("snapshot_created"), "2026-01-01T00:00:00Z")
        self.assertEqual(s.state, IDLE)

    # ---- a metered connection -----------------------------------------------------------

    def test_the_big_download_waits_on_a_metered_connection_and_goes_on_when_it_is_not(self):
        self.metered = True
        s = self.make()
        states = []
        s.connect("state-changed", lambda *_: states.append(s.state))
        self.assertTrue(s.start())
        pump(0.1)
        self.assertEqual(s.state, sync.PAUSED)
        self.assertTrue(s.active)  # the pass is kept: it takes up where it is
        self.assertEqual((self.host.calls, self.api.requests, self.db.count()), (0, [], 0))
        s.network_changed(True)  # the connection is still metered: nothing happens
        s.connection_changed()
        pump(0.1)
        self.assertEqual((s.state, self.host.calls), (sync.PAUSED, 0))
        self.assertEqual(states.count(sync.PAUSED), 1)  # said once, not at every look
        self.metered = False
        s.connection_changed()
        self.assertTrue(pump(until=lambda: not s.active))
        self.assertEqual((s.state, self.host.calls, self.db.count()), (IDLE, 1, 900))

    def test_the_setting_lets_the_download_through(self):
        self.metered, self.allowed = True, True
        self.run_pass()
        self.assertEqual((self.host.calls, self.db.count()), (1, 900))

    def test_switching_the_setting_on_wakes_a_waiting_download(self):
        self.metered = True
        s = self.make()
        s.start()
        pump(0.05)
        self.assertEqual(s.state, sync.PAUSED)
        self.allowed = True  # the user flips the switch in the preferences
        s.connection_changed()
        self.assertTrue(pump(until=lambda: not s.active))
        self.assertEqual(self.db.count(), 900)

    def test_refresh_collection_downloads_anyway(self):
        self.metered = True
        s = self.make()
        s.start()  # the start of the application
        pump(0.05)
        self.assertEqual(s.state, sync.PAUSED)
        self.assertTrue(s.start(force=True))  # the user chose Refresh Collection
        self.assertTrue(pump(until=lambda: not s.active))
        self.assertEqual((s.state, self.db.count()), (IDLE, 900))
        # and a forced start that finds nothing running goes ahead at once
        self.setUp()
        self.metered = True
        s = self.make()
        self.assertTrue(s.start(force=True))
        self.assertTrue(pump(until=lambda: not s.active))
        self.assertEqual(self.db.count(), 900)

    def test_the_answer_of_the_user_does_not_outlast_the_pass(self):
        self.metered = True
        s = self.make()
        s.start(force=True)
        self.assertTrue(pump(until=lambda: not s.active))
        self.now += sync.FULL_PASS_AFTER_S + 1  # half a year later: a full pass is due again
        self.assertTrue(s.start())  # the application's own start, not the user's
        pump(0.05)
        self.assertEqual(s.state, sync.PAUSED)

    def test_the_quick_check_is_made_on_a_metered_connection(self):
        self.run_pass()
        self.now += sync.REFRESH_AFTER_S + 1  # due for a check, long before a full pass
        self.api.requests.clear()
        self.metered = True
        s = self.make()
        self.assertTrue(s.start())
        self.assertTrue(pump(until=lambda: not s.active))
        self.assertEqual(s.state, IDLE)
        self.assertGreater(len(self.api.requests), 0)

    def test_a_pass_that_turns_metered_half_way_stops_at_the_next_page_and_goes_on_from_there(self):
        def turns_metered(page):
            if page == 2:
                self.metered = True

        self.api.hook = turns_metered
        s = self.make(snapshot_url="")  # no snapshot: the whole list, page by page
        s.start()
        self.assertTrue(pump(until=lambda: s.state == sync.PAUSED))
        self.assertEqual(self.api.requests, [1, 2])
        self.metered = False
        s.connection_changed()
        self.assertTrue(pump(until=lambda: not s.active))
        self.assertEqual(self.api.requests, list(range(1, 11)))  # nothing asked twice
        self.assertEqual(self.db.count(), 900)

    def test_system_metered_is_false_when_the_system_cannot_tell(self):
        self.assertIsInstance(sync.system_metered(), bool)
        with mock.patch("gi.repository.Gio.NetworkMonitor.get_default", side_effect=RuntimeError("no monitor")):
            self.assertFalse(sync.system_metered())

    def test_a_snapshot_that_is_not_usable_gives_way_to_the_whole_list(self):
        self.host.failures = [snapshot.SnapshotError("the download is not what the manifest describes")]
        self.run_pass()
        self.assertEqual(self.api.requests, list(range(1, 11)))
        self.assertEqual(self.db.count(), 900)

    def test_a_snapshot_that_breaks_half_way_gives_way_to_the_whole_list(self):
        self.host.cut = True  # the first batch is fine, the second runs into the end of the file
        s = self.run_pass()
        self.assertEqual(self.api.requests, list(range(1, 11)))
        self.assertEqual(self.db.count(), 900)  # what was read is true; the list completes it
        self.assertEqual(s.state, IDLE)
        self.assertEqual(os.listdir(self.work), [])
        self.assertEqual(self.pass_seen(), 0)

    def test_a_snapshot_out_of_reach_is_waited_for_not_replaced_by_half_an_hour_of_requests(self):
        self.host.failures = [urllib.error.URLError("unreachable")] * 5  # no connection, for a while
        s = self.make()
        states = []
        s.connect("state-changed", lambda *_: states.append(s.state))
        s.start()
        self.assertTrue(pump(until=lambda: not s.active))
        self.assertEqual(self.host.calls, 6)  # many more than SNAPSHOT_RETRIES
        self.assertIn(OFFLINE, states)
        self.assertEqual(self.api.requests, [1, 2, 3])  # the snapshot was used in the end
        self.assertEqual(self.db.count(), 900)

    def test_a_snapshot_host_that_is_silent_for_hours_gives_way_to_the_list(self):
        self.host.failures = [urllib.error.URLError("unreachable")] * 10
        s = self.make()

        def time_passes(*_):
            if s.state == OFFLINE:
                self.now += sync.SNAPSHOT_PATIENCE_S / 3

        s.connect("state-changed", time_passes)
        s.start()
        self.assertTrue(pump(until=lambda: not s.active))
        self.assertEqual(self.host.calls, 4)
        self.assertEqual(self.api.requests, list(range(1, 11)))
        self.assertEqual(self.db.count(), 900)

    def test_a_host_that_keeps_answering_with_errors_is_given_up(self):
        self.host.failures = [urllib.error.HTTPError(self.URL, 503, "Unavailable", None, None)] * 10
        self.run_pass()
        self.assertEqual(self.host.calls, 1 + sync.SNAPSHOT_RETRIES)
        self.assertEqual(self.api.requests, list(range(1, 11)))
        self.assertEqual(self.db.count(), 900)

    def test_a_full_disk_is_not_mistaken_for_a_missing_connection(self):
        self.host.failures = [OSError(28, "No space left on device")]
        self.run_pass()
        self.assertEqual(self.host.calls, 1)  # waiting would not help
        self.assertEqual(self.api.requests, list(range(1, 11)))
        self.assertEqual(self.db.count(), 900)

    def test_a_server_error_is_tried_again_and_the_snapshot_is_used(self):
        self.host.failures = [urllib.error.HTTPError(self.URL, 503, "Unavailable", None, None)]
        self.run_pass()
        self.assertEqual(self.host.calls, 2)
        self.assertEqual(self.api.requests, [1, 2, 3])  # nothing had changed since
        self.assertEqual(self.db.count(), 900)

    # ---- interruptions --------------------------------------------------------------------

    def test_an_interrupted_reading_starts_the_snapshot_again(self):
        first = self.make()

        def interrupt(*_):
            if self.db.count() >= 500 and first.active:
                first.stop()  # the user quits half way

        first.connect("state-changed", interrupt)
        first.start()
        self.assertTrue(pump(until=lambda: self.db.count() >= 500))
        pump(0.2)
        self.assertLess(self.db.count(), 900)
        self.assertEqual(self.db.meta_get("sync_phase"), "snapshot")

        again = self.run_pass()
        self.assertEqual(self.host.calls, 2)
        self.assertEqual(self.db.count(), 900)
        self.assertEqual(again.state, IDLE)
        self.assertEqual(self.api.requests, [1, 2, 3])

    def test_a_forced_refresh_does_not_start_over_the_check_that_follows_a_snapshot(self):
        self.db.meta_set(sync_mode="refresh", sync_next_page="3", sync_tracked="1")  # cut short after the snapshot
        self.run_pass(force=True)
        self.assertEqual(self.host.calls, 0)
        self.assertEqual(self.api.requests[0], 3)

    # ---- later full passes ------------------------------------------------------------------

    def test_a_later_full_pass_uses_a_new_snapshot_and_finds_withdrawn_works_without_reading_the_list(self):
        self.run_pass()
        self.assertEqual(self.db.count(), 900)
        self.now += 181 * 24 * 3600
        self.api.gone = {5}
        self.host.set_from(self.api, created="2026-07-01T00:00:00Z")  # the museum has withdrawn work 5
        self.api.requests.clear()

        removed = []
        again = self.make()
        again.connect("removed", lambda _s, n: removed.append(n))
        self.assertTrue(again.start())
        self.assertEqual(again.mode, "full")
        self.assertTrue(pump(until=lambda: not again.active))
        self.assertEqual(self.host.calls, 2)
        self.assertEqual(self.api.requests, [1, 2, 3])  # not the thousand requests of an old-style full pass
        self.assertEqual(self.api.id_requests, [[5], [5]])  # the one work that the snapshot lacked, asked about by id (twice)
        self.assertIsNone(self.db.get(5))
        self.assertEqual(self.db.count(), 899)
        self.assertEqual(sum(removed), 1)
        self.assertEqual(self.db.meta_get("snapshot_created"), "2026-07-01T00:00:00Z")
        self.assertEqual(self.db.meta_get("sync_full_at"), str(self.now))

    def test_a_later_full_pass_without_a_snapshot_is_put_off_not_made_by_the_api(self):
        self.run_pass()
        first_full = self.db.meta_get("sync_full_at")
        self.now += 181 * 24 * 3600
        self.api.requests.clear()
        self.host.failures = [snapshot.SnapshotError("gone")]
        s = self.run_pass()
        self.assertEqual(self.api.requests, [1, 2, 3])  # the quick check only, not ten pages
        self.assertEqual(self.api.id_requests, [])
        self.assertEqual(s.state, IDLE)
        self.assertEqual(self.db.meta_get("sync_done_at"), str(self.now))
        self.assertEqual(self.db.meta_get("sync_full_at"), first_full)  # still due
        self.assertEqual(self.db.count(), 900)

        self.now += 15 * 24 * 3600  # the next time the catalog is checked, the snapshot is looked for again
        later = self.make()
        self.assertTrue(later.start())
        self.assertEqual(later.mode, "full")
        self.assertTrue(pump(until=lambda: not later.active))
        self.assertEqual(self.host.calls, 3)
        self.assertEqual(self.db.meta_get("sync_full_at"), str(self.now))

    def test_the_favorites_survive_a_snapshot_that_lacks_them(self):
        self.run_pass()
        self.now += 181 * 24 * 3600
        self.api.gone = {5, 6}
        self.host.set_from(self.api)
        self.run_pass(protected=lambda: [5])
        self.assertEqual(self.api.id_requests, [[6], [6]])
        self.assertIsNotNone(self.db.get(5))
        self.assertIsNone(self.db.get(6))


if __name__ == "__main__":
    unittest.main()
