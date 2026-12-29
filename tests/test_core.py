import ast
import gzip
import hashlib
import http.server
import json
import os
import pathlib
import re
import sqlite3
import string
import sys
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from artwaita import catalog as catalog_module  # noqa: E402
from artwaita import data, glossary, i18n, net, sources  # noqa: E402
from artwaita.catalog import Catalog  # noqa: E402
from artwaita.favorites import Favorites  # noqa: E402
from artwaita.offline import FavoritesKeeper  # noqa: E402
from artwaita.settings import Settings, enabled_museums  # noqa: E402
from artwaita.workers import DaemonExecutor  # noqa: E402

CATALOG = os.path.join(os.path.dirname(__file__), "..", "data", "artworks.json")


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.catalog = data.load_catalog(CATALOG)

    def test_loads_all_artworks_with_unique_ids(self):
        self.assertEqual(len(self.catalog), 36)
        self.assertEqual(len({a.id for a in self.catalog}), 36)

    def test_search_is_case_and_accent_insensitive(self):
        hits = data.search(self.catalog, "VAN GOGH")
        self.assertTrue(hits)
        self.assertTrue(all("gogh" in a.artist.lower() for a in hits))
        self.assertEqual(data.fold("Saint-Rémy"), "saint-remy")
        self.assertTrue(data.search(self.catalog, "saint-remy"))

    def test_search_requires_every_word(self):
        self.assertEqual(data.search(self.catalog, "bedroom zzzz"), [])

    def test_style_filter_and_order_are_kept(self):
        hits = data.search(self.catalog, "", "Impressionism")
        self.assertEqual(len(hits), 13)
        self.assertEqual([a.id for a in hits], [a.id for a in self.catalog if a.style == "Impressionism"])

    def test_styles_sorted_by_popularity(self):
        db = Catalog()
        db.seed(CATALOG)
        styles = db.styles()
        self.assertEqual(styles[0], "Impressionism")
        self.assertEqual(styles[1], "Post-Impressionism")
        self.assertFalse(any(s[0].islower() for s in styles))

    def test_slugify(self):
        self.assertEqual(data.slugify("The Bedroom"), "the-bedroom")
        self.assertEqual(data.slugify("Café № 5 / Ünïcode"), "cafe-no-5-unicode")
        self.assertEqual(data.slugify("???"), "artwork")
        self.assertLessEqual(len(data.slugify("x" * 200)), 60)

    def test_image_url(self):
        self.assertEqual(
            data.image_url("abc", 400), f"{data.IIIF_BASE}/abc/full/400,/0/default.jpg"
        )

    def test_image_url_of_the_picture_at_its_own_size(self):
        self.assertEqual(
            data.image_url("abc", data.ORIGINAL), f"{data.IIIF_BASE}/abc/full/full/0/default.jpg"
        )
        self.assertEqual(data.SAVE_SIZE, data.ORIGINAL)
        self.assertGreater(data.SAVE_WIDTH, data.VIEW_WIDTH)  # the fallback is still a big picture
        with self.assertRaises(ValueError):
            data.image_url("abc", -1)

    def test_an_image_id_that_could_change_an_address_or_a_path_is_refused(self):
        good = "2d484387-2509-5e8e-2c43-22f9981972eb"
        self.assertTrue(data.valid_image_id(good))
        self.assertIsNotNone(data.parse_api_item({"id": 1, "title": "x", "image_id": good}))
        for bad in ("../../evil", "a/b", "a.b", "a b", "a?b", "x" * 65, "ä"):
            self.assertFalse(data.valid_image_id(bad), bad)
            self.assertIsNone(data.parse_api_item({"id": 1, "title": "x", "image_id": bad}), bad)
            with self.assertRaises(ValueError):
                data.image_url(bad, 400)


def art(art_id, title="Work", **kw) -> data.Artwork:
    fields = dict(artist="", year="", medium="", style="", origin="", image_id=f"img-{art_id}", alt="", ratio=1.0)
    fields.update(kw)
    return data.Artwork(id=art_id, title=title, **fields)


class ApiMappingTests(unittest.TestCase):
    ITEM = {
        "id": 27992,
        "title": " A Sunday on La Grande Jatte — 1884 ",
        "artist_display": "Georges Seurat\nFrench, 1859–1891",
        "date_display": "1884–86",
        "medium_display": "Oil on canvas",
        "style_title": "post-impressionism",
        "place_of_origin": "France",
        "image_id": "2d484387",
        "thumbnail": {"width": 800, "height": 400, "alt_text": "A park."},
        "is_public_domain": True,
        "updated_at": "2026-09-01T10:00:00-05:00",
    }

    def test_fields_are_mapped(self):
        a = data.parse_api_item(self.ITEM)
        self.assertEqual(a.id, 27992)
        self.assertEqual(a.title, "A Sunday on La Grande Jatte — 1884")
        self.assertEqual(a.artist, "Georges Seurat (French, 1859–1891)")
        self.assertEqual(a.style, "Post-impressionism")
        self.assertEqual((a.year, a.medium, a.origin, a.alt), ("1884–86", "Oil on canvas", "France", "A park."))
        self.assertEqual(a.ratio, 2.0)
        self.assertTrue(a.public_domain)

    def test_missing_pieces(self):
        sparse = {"id": 1, "title": "T", "image_id": "x", "artist_display": None, "thumbnail": None, "is_public_domain": None}
        a = data.parse_api_item(sparse)
        self.assertEqual((a.artist, a.year, a.style, a.ratio, a.public_domain), ("", "", "", 1.0, False))
        self.assertEqual(data.format_artist("Only a name"), "Only a name")
        self.assertEqual(data.format_artist("A\nB\n\nC"), "A (B)")

    def test_items_that_cannot_be_shown_are_skipped(self):
        self.assertIsNone(data.parse_api_item({**self.ITEM, "image_id": None}))
        self.assertIsNone(data.parse_api_item({**self.ITEM, "title": None}))
        self.assertIsNone(data.parse_api_item({**self.ITEM, "id": "abc"}))
        self.assertIsNone(data.parse_api_item({"title": "no id", "image_id": "x"}))
        self.assertEqual(data.parse_api_item({**self.ITEM, "thumbnail": {"width": 0, "height": 5}}).ratio, 1.0)

    def test_odd_types_in_an_api_record_never_raise(self):
        for field, value in (("title", 5), ("artist_display", 7), ("date_display", ["1888"]), ("style_title", {}),
                             ("thumbnail", "oops"), ("thumbnail", [1, 2]), ("updated_at", 12)):
            art = data.parse_api_item({**self.ITEM, field: value})
            if field == "title":
                self.assertIsNone(art, field)  # no usable title: skipped
            else:
                self.assertIsNotNone(art, field)  # the field alone counts as empty
        self.assertIsNone(data.parse_api_item({**self.ITEM, "image_id": 5}))
        for odd in (None, 5, "abc", [1, 2]):
            self.assertIsNone(data.parse_api_item(odd))

    def test_an_unreasonable_ratio_in_an_api_record_counts_as_1(self):
        for width, height in ((float("inf"), float("inf")), (1, 1e-300), (1e-300, 1), (float("nan"), 5)):
            art = data.parse_api_item({**self.ITEM, "thumbnail": {"width": width, "height": height}})
            self.assertEqual(art.ratio, 1.0, (width, height))

    def test_the_screen_may_come_with_a_scale_as_screen_size_does(self):
        from collections import namedtuple

        screen_size = namedtuple("ScreenSize", "width height scale")  # the shape of screen.ScreenSize
        wide = art(1, ratio=1.43)
        self.assertEqual(data.fullscreen_width(wide, screen_size(2560, 1440, 1.0)), 2400)
        self.assertEqual(data.fullscreen_width(wide, screen_size(3840, 2160, 2.0)), 3200)
        self.assertEqual(data.fullscreen_width(wide, [2560, 1440]), 2400)

    def test_only_public_domain_images_come_in_large_sizes(self):
        self.assertEqual(data.fullscreen_width(art(1)), data.FULLSCREEN_WIDTH)
        self.assertEqual(data.fullscreen_width(art(1, public_domain=False)), data.VIEW_WIDTH)

    def test_a_bigger_screen_asks_for_a_wider_picture(self):
        wide = art(1, ratio=1.43)  # a landscape print, as wide as it is high times 1.43
        self.assertEqual(data.fullscreen_width(wide, (1920, 1080)), data.FULLSCREEN_WIDTH)  # 1544 px fit: standard
        self.assertEqual(data.fullscreen_width(wide, (2560, 1440)), 2400)  # 2059 px
        self.assertEqual(data.fullscreen_width(wide, (3840, 2160)), 3200)  # 3089 px
        self.assertEqual(data.fullscreen_width(wide, (7680, 4320)), data.FULLSCREEN_STEPS[-1])  # never wider than that
        tall = art(2, ratio=0.7)  # the width is limited by the height of the screen
        self.assertEqual(data.fullscreen_width(tall, (3840, 2160)), 1686)  # 1512 px
        self.assertEqual(data.fullscreen_width(art(3, ratio=0.0), (3840, 2160)), 2400)  # a broken ratio counts as 1
        self.assertEqual(data.fullscreen_width(wide, None), data.FULLSCREEN_WIDTH)  # screen size unknown
        # A work that may be protected never gets a larger picture, whatever the screen.
        self.assertEqual(data.fullscreen_width(art(4, public_domain=False), (3840, 2160)), data.VIEW_WIDTH)

    def test_favorites_are_saved_in_the_widest_size_that_is_offered(self):
        self.assertEqual(data.offline_widths(art(1)), (data.THUMB_WIDTH, data.VIEW_WIDTH, data.OFFLINE_WIDTH))
        self.assertEqual(data.OFFLINE_WIDTH, max(data.FULLSCREEN_STEPS))
        self.assertEqual(data.offline_widths(art(1, public_domain=False)), (data.THUMB_WIDTH, data.VIEW_WIDTH))

    def test_the_detail_page_wants_the_large_picture_on_a_sharp_screen(self):
        self.assertEqual(data.page_width(art(1)), data.VIEW_WIDTH)
        self.assertEqual(data.page_width(art(1), 1.0), data.VIEW_WIDTH)
        self.assertEqual(data.page_width(art(1), 1.5), data.FULLSCREEN_WIDTH)
        self.assertEqual(data.page_width(art(1), 2.0), data.FULLSCREEN_WIDTH)
        self.assertEqual(data.page_width(art(1, public_domain=False), 2.0), data.VIEW_WIDTH)


class CatalogDbTests(unittest.TestCase):
    def setUp(self):
        self.db = Catalog()

    def test_seed_is_added_once_and_never_overwrites_newer_data(self):
        self.db.seed(CATALOG)
        self.assertEqual(self.db.count(), 36)
        self.db.upsert([art(27992, "Newer title")])  # the API knows better
        self.db.seed(CATALOG)  # seed again: nothing happens
        self.assertEqual(self.db.count(), 36)
        self.assertEqual(self.db.get(27992).title, "Newer title")
        # even a forced second seed must not replace API data
        self.db.meta_set(seed_version=None)
        self.db.seed(CATALOG)
        self.assertEqual(self.db.get(27992).title, "Newer title")

    def test_upsert_counts_new_rows_and_keeps_order(self):
        self.assertEqual(self.db.upsert([art(5, "Five"), art(3, "Three")]), 2)
        self.assertEqual(self.db.upsert([art(3, "Three again"), art(9, "Nine")]), 1)
        self.assertEqual([a.title for a in self.db.page()], ["Five", "Three again", "Nine"])  # first seen, first shown

    def test_search_filters_and_pages(self):
        self.db.upsert([art(i, f"Water {i}", style="Impressionism" if i % 2 else "Cubism", artist="Rémy") for i in range(1, 251)])
        self.db.upsert([art(900, "Fire", public_domain=False)])
        self.assertEqual(self.db.count("water"), 250)
        self.assertEqual(self.db.count("remy water 7"), len([i for i in range(1, 251) if "7" in str(i)]))
        self.assertEqual(self.db.count("water", style="Cubism"), 125)
        self.assertEqual(self.db.count(public_only=True), 250)
        self.assertEqual(self.db.count("fire", public_only=True), 0)
        page = self.db.page("water", offset=100, limit=100)
        self.assertEqual((len(page), page[0].id, page[-1].id), (100, 101, 200))
        self.assertEqual(len(self.db.page("water", offset=200, limit=100)), 50)
        self.assertEqual(self.db.count("100%"), 0)  # % and _ are not wildcards
        self.assertEqual(self.db.count("a_b"), 0)

    def test_count_after_a_point_finds_only_what_was_added(self):
        self.db.upsert([art(1, "Cat"), art(2, "Dog")])
        mark = self.db.max_seq()
        self.db.upsert([art(2, "Dog, renamed"), art(3, "Cat two"), art(4, "Bird")])
        self.assertEqual(self.db.count(after_seq=mark), 2)
        self.assertEqual(self.db.count("cat", after_seq=mark), 1)

    def test_styles_get_many_and_updated_at(self):
        self.db.upsert([
            art(1, style="B"), art(2, style="B"), art(3, style="A"), art(4, style="C"),
            art(5, style="C"), art(6, style=""), art(7, style="Z", public_domain=False, updated_at="2026"),
        ])  # fmt: skip
        self.assertEqual(self.db.styles(), ["B", "C", "A", "Z"])
        self.assertEqual(self.db.styles(public_only=True), ["B", "C", "A"])
        self.assertEqual(sorted(self.db.get_many([1, 7, 99])), [1, 7])
        self.assertFalse(self.db.get(7).public_domain)
        self.assertEqual(self.db.updated_at_of([7, 1, 99]), {7: "2026", 1: ""})
        many = list(range(1, 1300))  # more than SQLite takes as parameters in one go
        self.assertEqual(len(self.db.get_many(many)), 7)

    def test_data_survives_reopening_and_a_damaged_file_is_set_aside(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sub", "catalog.sqlite3")
            first = Catalog(path)
            first.upsert([art(1, "Kept")])
            first.meta_set(sync_next_page="7")
            first.close()
            again = Catalog(path)
            self.assertEqual(again.get(1).title, "Kept")
            self.assertEqual(again.meta_get("sync_next_page"), "7")
            again.close()
            for name in os.listdir(os.path.dirname(path)):
                os.remove(os.path.join(os.path.dirname(path), name))
            with open(path, "wb") as f:
                f.write(b"this is not a database" * 100)
            fresh = Catalog(path)
            self.assertEqual(fresh.count(), 0)
            fresh.upsert([art(2, "New")])
            self.assertTrue(os.path.exists(path + ".corrupt"))
            fresh.close()

    def test_works_met_by_a_pass_can_be_told_from_the_rest_and_removed(self):
        self.db.upsert([art(i, f"Work {i}") for i in range(1, 8)])
        self.assertEqual(self.db.unseen(100), [1, 2, 3, 4, 5, 6, 7])  # no pass has met anything yet
        self.db.upsert([art(1, "One, again"), art(2, "Two, again")], seen=True)
        self.db.pass_mark([3])
        self.assertEqual(self.db.unseen(100), [4, 5, 6, 7])
        self.assertEqual(self.db.unseen(2), [4, 5])  # in gallery order, at most `limit`
        self.assertEqual(self.db.remove([4, 5, 99]), 2)  # 99 was never there
        self.assertEqual(self.db.unseen(100), [6, 7])
        self.assertEqual(self.db.count(), 5)
        self.db.pass_reset()
        self.assertEqual(self.db.unseen(100), [1, 2, 3, 6, 7])

    def test_remove_takes_more_ids_than_sqlite_accepts_in_one_go(self):
        self.db.upsert([art(i) for i in range(1, 1301)])
        self.assertEqual(self.db.remove(range(1, 1301)), 1300)
        self.assertEqual(self.db.count(), 0)

    def test_a_catalog_file_of_an_older_version_gets_the_new_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "catalog.sqlite3")
            first = Catalog(path)
            first.upsert([art(1)])
            first._db.execute("DROP TABLE pass_seen")  # what a file written before the table existed lacks...
            first._db.execute("PRAGMA user_version = 0")  # ...and such a file had no version either
            first.close()
            again = Catalog(path)
            self.assertEqual(again.unseen(10), [1])
            again.close()

    def test_a_catalog_of_130000_works_stays_fast(self):
        import time

        self.db.upsert([art(i, f"Work {i}", artist=f"Artist {i % 400}", medium="Oil on canvas") for i in range(1, 130001)])
        started = time.time()
        self.assertEqual(self.db.count(), 130000)
        self.assertEqual(len(self.db.page(offset=129900, limit=100)), 100)
        self.assertGreater(self.db.count("artist 7 oil"), 0)
        self.assertLess(time.time() - started, 2.0)


class SchemaVersionTests(unittest.TestCase):
    """The file knows its own version; an old one is brought up, a newer one is never touched."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, "catalog.sqlite3")

    def raw(self, sql, *params):
        db = sqlite3.connect(self.path)
        try:
            with db:
                return db.execute(sql, params).fetchall()
        finally:
            db.close()

    def make_old_file(self, *rows):
        """A file as the app wrote it before there was a version: tables and data, no user_version, no fingerprint."""
        first = Catalog(self.path)
        first.upsert(rows)
        first.close()
        self.raw("PRAGMA user_version = 0")
        self.raw("DELETE FROM meta WHERE key = ?", catalog_module._FINGERPRINT_KEY)

    def test_the_list_of_steps_and_the_version_always_agree(self):
        self.assertEqual(len(catalog_module._MIGRATIONS), catalog_module.SCHEMA_VERSION, "a step added, or the version bumped?")

    def test_the_columns_of_the_table_are_the_ones_the_code_reads(self):
        db = Catalog()
        names = [row[1] for row in db._db.execute("PRAGMA table_info(artworks)")]
        wanted = [c.strip() for c in catalog_module._COLUMNS.split(",")]
        self.assertTrue(set(wanted) <= set(names), f"missing: {set(wanted) - set(names)}")
        self.assertIn("search_text", names)

    def test_a_new_file_gets_the_version_and_a_file_of_it_is_opened_without_writing(self):
        db = Catalog(self.path)
        db.close()
        self.assertEqual(self.raw("PRAGMA user_version"), [(catalog_module.SCHEMA_VERSION,)])
        holder = sqlite3.connect(self.path, timeout=0)  # a reader needs no write lock to start
        self.addCleanup(holder.close)
        holder.execute("BEGIN IMMEDIATE")  # another process that is writing
        with mock.patch.object(catalog_module, "BUSY_TIMEOUT_S", 0.05):
            Catalog(self.path).close()  # must not wait for the lock: nothing to do
        holder.rollback()

    def test_a_file_from_before_the_versions_is_taken_over_with_its_data(self):
        self.make_old_file(art(1, "Rémy's boat"), art(2, "Other"))
        db = Catalog(self.path)
        self.assertEqual(self.raw("PRAGMA user_version"), [(catalog_module.SCHEMA_VERSION,)])
        self.assertEqual(db.count(), 2)
        self.assertEqual(db.count("remy"), 1)
        self.assertEqual(db.meta_get(catalog_module._FINGERPRINT_KEY), catalog_module.search_fingerprint())
        db.close()

    def test_the_steps_run_in_order_once_and_only_from_the_stored_version(self):
        calls = []
        base = catalog_module.SCHEMA_VERSION

        def next_one(db):
            calls.append(base + 1)
            db.execute("ALTER TABLE artworks ADD COLUMN note TEXT")

        def after_it(db):
            calls.append(base + 2)
            db.execute("UPDATE artworks SET note = 'x'")

        first = Catalog(self.path)
        first.upsert([art(1)])
        first.close()
        steps = [*catalog_module._MIGRATIONS, next_one, after_it]
        with mock.patch.object(catalog_module, "_MIGRATIONS", steps), mock.patch.object(
            catalog_module, "SCHEMA_VERSION", base + 2
        ):
            Catalog(self.path).close()
            self.assertEqual(calls, [base + 1, base + 2])  # the file was at `base`: the steps before are not run again
            self.assertEqual(self.raw("SELECT note FROM artworks"), [("x",)])
            self.assertEqual(self.raw("PRAGMA user_version"), [(base + 2,)])
            Catalog(self.path).close()
            self.assertEqual(calls, [base + 1, base + 2])  # at the version: nothing to do

    def test_a_failing_step_rolls_everything_back_and_the_file_stays_where_it_is(self):
        base = catalog_module.SCHEMA_VERSION
        first = Catalog(self.path)
        first.upsert([art(1, "Kept")])
        first.close()

        def broken(db):
            db.execute("CREATE TABLE half_done (x)")
            db.execute("ALTER TABLE no_such_table ADD COLUMN y")

        steps = [*catalog_module._MIGRATIONS, broken]
        with mock.patch.object(catalog_module, "_MIGRATIONS", steps), mock.patch.object(
            catalog_module, "SCHEMA_VERSION", base + 1
        ):
            with self.assertRaises(catalog_module.MigrationError):
                Catalog(self.path)
        self.assertFalse(os.path.exists(self.path + ".corrupt"))  # a bug of ours is not damage of the file
        self.assertEqual(self.raw("SELECT name FROM sqlite_master WHERE name = 'half_done'"), [])
        self.assertEqual(self.raw("PRAGMA user_version"), [(base,)])
        again = Catalog(self.path)  # and the app of the old version still works with it
        self.assertEqual(again.get(1).title, "Kept")
        again.close()

    def test_a_file_of_a_newer_app_is_refused_and_not_touched(self):
        first = Catalog(self.path)
        first.upsert([art(1, "Kept")])
        first.close()
        self.raw("PRAGMA user_version = 99")
        with self.assertRaises(catalog_module.SchemaTooNewError):
            Catalog(self.path)
        self.assertFalse(os.path.exists(self.path + ".corrupt"))
        self.assertEqual(self.raw("PRAGMA user_version"), [(99,)])
        self.assertEqual(self.raw("SELECT title FROM artworks"), [("Kept",)])
        self.assertFalse(catalog_module.is_damage(catalog_module.SchemaTooNewError("x")))

    def test_a_changed_fold_makes_search_text_again_and_only_then(self):
        first = Catalog(self.path)
        first.upsert([art(1, "Rémy")])
        first.close()
        self.assertEqual(self.raw("SELECT search_text FROM artworks")[0][0].split()[0], "remy")
        with mock.patch.object(data, "fold", lambda text: text.casefold()):  # a fold that keeps the accents
            with mock.patch.object(Catalog, "_rebuild_search_text", wraps=Catalog._rebuild_search_text) as rebuild:
                Catalog(self.path).close()
                self.assertEqual(rebuild.call_count, 1)
                Catalog(self.path).close()
                self.assertEqual(rebuild.call_count, 1)  # the second start finds it done
            self.assertEqual(self.raw("SELECT search_text FROM artworks")[0][0].split()[0], "rémy")
        Catalog(self.path).close()  # the old fold is back: the column follows
        self.assertEqual(self.raw("SELECT search_text FROM artworks")[0][0].split()[0], "remy")

    def test_a_changed_set_of_fields_is_noticed_too(self):
        first = Catalog(self.path)
        first.upsert([art(1, "Cat")])
        first.close()
        before = catalog_module.search_fingerprint()
        with mock.patch.object(data.Artwork, "search_text", property(lambda self: data.fold(self.title))):
            self.assertNotEqual(catalog_module.search_fingerprint(), before)

    def test_search_text_is_made_again_in_batches_of_every_work(self):
        self.make_old_file(*[art(i, f"Wörk {i}") for i in range(1, 26)])
        with mock.patch.object(catalog_module, "SEARCH_BATCH", 10):
            db = Catalog(self.path)
        self.assertEqual(db.count("work"), 25)
        db.close()


class TrigramIndexTests(unittest.TestCase):
    """The FTS5 trigram index must find exactly what the LIKE search finds, and stay in step with the table."""

    TITLES = [
        "Water Lilies", "The Bedroom", "Rémy's 100% boat", "Under_score and \"quoted\" words", "Café Terrace at Night",
        "Pop Art Portrait", "Impressionist harbour", "Ñandú study", "Waterlily pond", "A B C", "Zürich Œuvre",
    ]
    QUERIES = [
        "water", "wat", "lilies water", "100%", "_score", "quoted", "\"quoted\"", "remy", "REMY", "cafe terrace", "ab",
        "pop art", "harbor", "harbour", "nandu", "zurich", "oeuvre", "pond lily", "a", "o", "xyz", "water xyz", "impressionism",
        "импрессионизм", "ночь", "кувшинки",
    ]

    def setUp(self):
        if not catalog_module._fts_supported(sqlite3.connect(":memory:")):
            self.skipTest("this SQLite has no FTS5 trigram index")
        self.catalog = Catalog()
        self.catalog.upsert([art(i + 1, t, style="Impressionism" if i % 2 else "") for i, t in enumerate(self.TITLES)])
        self.assertTrue(self.catalog._fts)

    def ids(self, query, indexed=True, **kw):
        self.catalog._fts = indexed
        try:
            return sorted(self.catalog.ids_matching(query, **kw))
        finally:
            self.catalog._fts = True

    def test_the_index_finds_what_like_finds(self):
        for language in ("en", "ru"):
            with mock.patch.object(i18n, "current", return_value=language):
                for query in self.QUERIES:
                    with self.subTest(language=language, query=query):
                        self.assertEqual(self.ids(query), self.ids(query, indexed=False))
                        self.assertEqual(self.catalog.count(query), len(self.ids(query, indexed=False)))

    def test_it_finds_something_where_it_should(self):
        self.assertEqual(len(self.ids("water")), 2)  # "Water Lilies" and "Waterlily pond"
        self.assertEqual(len(self.ids("100%")), 1)
        self.assertEqual(len(self.ids("quoted")), 1)

    def test_the_index_follows_a_change_a_replace_and_a_removal(self):
        self.catalog.upsert([art(1, "Haystacks at Giverny")])  # replaces "Water Lilies"
        self.assertEqual(self.ids("haystacks"), [1])
        self.assertEqual(self.ids("lilies"), [])
        self.catalog.upsert([art(1, "Haystacks at Giverny")])  # the same work again: nothing changes
        self.assertEqual(self.ids("haystacks"), [1])
        self.catalog.remove([1])
        self.assertEqual(self.ids("haystacks"), [])
        self.catalog.upsert([art(1, "Haystacks at Giverny")], replace=False)
        self.assertEqual(self.ids("haystacks"), [1])
        self.catalog._db.execute("INSERT INTO artworks_fts (artworks_fts, rank) VALUES ('integrity-check', 1)")  # no error

    def test_with_the_style_and_the_public_domain_filter(self):
        self.assertEqual(self.ids("water", style="Impressionism"), self.ids("water", indexed=False, style="Impressionism"))
        self.assertEqual(self.catalog.count("water", "Impressionism", True), len(self.ids("water", indexed=False, style="Impressionism")))

    def test_a_file_of_the_version_before_gets_the_index_with_its_works(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "catalog.sqlite3")
        old = Catalog(path)
        old.upsert([art(1, "Water Lilies"), art(2, "The Bedroom")])
        old.close()
        raw = sqlite3.connect(path)
        raw.executescript(
            "DROP TRIGGER artworks_fts_insert; DROP TRIGGER artworks_fts_delete; DROP TRIGGER artworks_fts_update;"
            "DROP TABLE artworks_fts; PRAGMA user_version = 2;"
        )
        raw.close()
        reopened = Catalog(path)
        self.addCleanup(reopened.close)
        self.assertTrue(reopened._fts)
        self.assertEqual(reopened.ids_matching("lilies"), [1])

    def test_without_fts5_the_search_still_works_with_like(self):
        with mock.patch.object(catalog_module, "_fts_supported", return_value=False):
            plain = Catalog()
        plain.upsert([art(1, "Water Lilies"), art(2, "The Bedroom")])
        self.assertFalse(plain._fts)
        self.assertEqual(plain.ids_matching("lilies"), [1])
        self.assertEqual(plain.ids_matching("bedroom"), [2])


class SourceTests(unittest.TestCase):
    """The ids of the works of several museums (sources.py)."""

    def test_the_ids_of_all_aic_works_are_unchanged(self):
        shipped = os.path.join(os.path.dirname(__file__), "..", "data", "artworks.json")
        with open(shipped, encoding="utf-8") as f:
            raw = [int(item["sourceId"]) for item in json.load(f)]
        self.assertEqual([a.id for a in data.load_catalog(shipped)], raw)
        for native in [*raw, 1, 10**6, sources.MAX_NATIVE_ID]:
            self.assertEqual(sources.make_id(0, native), native)
            self.assertEqual(sources.split_id(native), (0, native))
            parsed = data.parse_api_item({"id": native, "title": "T", "image_id": "abc"})
            self.assertEqual(parsed.id, native)

    def test_museums_never_share_an_id_and_every_id_fits_the_database(self):
        ids = [sources.make_id(n, 42) for n in sources.NUMBERS.values()]
        self.assertEqual(len(set(ids)), len(sources.NUMBERS))
        for number in sources.NUMBERS.values():
            top = sources.make_id(number, sources.MAX_NATIVE_ID)
            self.assertLess(top, 2**63)
            self.assertEqual(sources.split_id(top), (number, sources.MAX_NATIVE_ID))

    def test_a_work_cannot_claim_a_museum_its_id_does_not_belong_to(self):
        for art_id, museum in ((sources.make_id(1, 5), "aic"), (5, "cma"), (5, "nowhere")):
            with self.assertRaises(ValueError):
                art(art_id, source=museum)

    def test_numbers_that_cannot_be_an_id_are_refused(self):
        for number, native in ((0, 0), (0, -1), (0, sources.MAX_NATIVE_ID + 1), (4, 1), (-1, 1)):
            with self.assertRaises(ValueError):
                sources.make_id(number, native)
        for bad in (0, -5, sources.MAX_NATIVE_ID + 1):
            self.assertIsNone(data.parse_api_item({"id": bad, "title": "T", "image_id": "abc"}))

    def test_the_aic_description_matches_the_addresses_the_app_uses(self):
        aic = sources.SOURCES[sources.AIC]
        work = art(28560, "The Bedroom")
        self.assertEqual(aic.page_url(work), "https://www.artic.edu/artworks/28560")
        self.assertEqual(work.page_url, aic.page_url(work))
        self.assertEqual(aic.image_url(work, 400), data.image_url(work.image_id, 400))
        self.assertEqual(aic.widths, (data.THUMB_WIDTH, data.VIEW_WIDTH, data.FULLSCREEN_WIDTH))
        # nothing wider than the museum recommends, and not the original
        self.assertEqual([aic.fit(w) for w in (0, 2400, 3200)], [data.FULLSCREEN_WIDTH] * 3)

    def test_every_museum_has_its_own_addresses_and_widths(self):
        def work(museum, image_id, path=""):
            return art(sources.make_id(sources.NUMBERS[museum], 45734), source=museum, image_id=image_id, image_path=path)

        cma = work("cma", "cma-45734", "1958.31/1958.31")
        met = work("met", "met-45734", "as/DP251139.jpg")
        rijks = work("rijks", "rijks-PJEZO")
        cdn = "https://openaccess-cdn.clevelandart.org/1958.31/1958.31"
        self.assertEqual(data.image_url(cma.picture, data.THUMB_WIDTH), f"{cdn}_web.jpg")
        self.assertEqual(data.image_url(cma.picture, data.ORIGINAL), f"{cdn}_print.jpg")
        crd = "https://images.metmuseum.org/CRDImages/as"
        self.assertEqual(data.image_url(met.picture, data.VIEW_WIDTH), f"{crd}/web-large/DP251139.jpg")
        self.assertEqual(data.image_url(met.picture, data.FULLSCREEN_WIDTH), f"{crd}/original/DP251139.jpg")
        self.assertEqual(data.image_url(rijks.picture, 400), "https://iiif.micr.io/PJEZO/full/400,/0/default.jpg")
        self.assertEqual(data.image_url(rijks.picture, 0), "https://iiif.micr.io/PJEZO/full/max/0/default.jpg")
        self.assertEqual(cma.page_url, "https://clevelandart.org/art/1958.31")
        self.assertEqual(met.page_url, "https://www.metmuseum.org/art/collection/search/45734")
        self.assertEqual(rijks.page_url, "https://id.rijksmuseum.nl/45734")
        fit = sources.SOURCES["cma"].fit
        self.assertEqual([fit(w) for w in (0, 400, 843, 1686, 3200)], [0, 843, 843, 3200, 3200])
        with self.assertRaises(ValueError):
            data.image_url(sources.ImageRef("met-1", "met", "../x.jpg"), 400)
        # The reference is the image id wherever a picture is only named: cache files and the pinned favorites.
        self.assertEqual((cma.picture, hash(cma.picture)), ("cma-45734", hash("cma-45734")))


class SeveralMuseumsCatalogTests(unittest.TestCase):
    """Schema 4: the museum and the picture path of every work."""

    def test_a_file_of_version_3_gains_the_columns_in_place(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "catalog.sqlite3")
        with mock.patch.object(catalog_module, "SCHEMA_VERSION", 3):
            raw = sqlite3.connect(path)
            self.addCleanup(raw.close)
            for step in catalog_module._MIGRATIONS[:3]:
                step(raw)
            raw.execute("PRAGMA user_version = 3")
            raw.execute(
                "INSERT INTO artworks (id, title, artist, year, medium, style, origin, image_id, alt, ratio,"
                " public_domain, updated_at, search_text) VALUES (28560,'The Bedroom','','','','','','abc','',1,1,'u',"
                "'the bedroom')"
            )
            raw.execute("INSERT INTO embeddings (id, updated_at, vec) VALUES (28560, 'u', x'00')")
            raw.commit()
            before = raw.execute("SELECT rootpage FROM sqlite_master WHERE name = 'artworks'").fetchone()
            raw.close()
        db = Catalog(path)
        self.addCleanup(db.close)
        work = db.get(28560)
        self.assertEqual((work.source, work.image_path, work.title), ("aic", "", "The Bedroom"))
        self.assertEqual(db.embedding_count(), 1)
        self.assertEqual(db.ids_matching("bedroom"), [28560])
        self.assertEqual(db._db.execute("PRAGMA user_version").fetchone()[0], 4)
        self.assertEqual(db._db.execute("SELECT rootpage FROM sqlite_master WHERE name = 'artworks'").fetchone(), before)
        self.assertIn("artworks_source", [r[1] for r in db._db.execute("PRAGMA index_list(artworks)")])

    def test_works_of_another_museum_are_kept_as_they_are_and_are_no_part_of_the_aic_pass(self):
        db = Catalog()
        self.addCleanup(db.close)
        other = art(sources.make_id(3, 200107928), "Night Watch", source="rijks", image_id="rijks-PJEZO", image_path="a/b")
        db.upsert([art(1), other])
        self.assertEqual(db.get(other.id), other)
        self.assertEqual(db.ids_matching("watch"), [other.id])
        self.assertEqual(db.unseen(10), [1])
        self.assertEqual(db.unseen(10, "rijks"), [other.id])
        db.embedding_put([(other.id, "", b"x")])
        self.assertEqual(list(db.embedding_batches()), [[(other.id, b"x")]])
        self.assertEqual(db.remove([other.id]), 1)
        self.assertEqual(db.embedding_count(), 0)


class MuseumFilterTests(unittest.TestCase):
    def setUp(self):
        self.db = Catalog()
        self.addCleanup(self.db.close)
        self.aic = art(1, "Water lilies", style="Impressionism")
        self.cma = art(sources.make_id(1, 1), "Water jar", style="Edo", source="cma", image_id="cma-1", image_path="1/1")
        self.db.upsert([self.aic, self.cma])

    def test_every_listing_can_be_narrowed_to_some_museums(self):
        db = self.db
        self.assertEqual([a.id for a in db.page(museums=("cma",))], [self.cma.id])
        self.assertEqual(db.count("water", museums=("aic",)), 1)
        self.assertEqual(db.count("water"), 2)
        self.assertEqual(db.styles(museums=("cma",)), ["Edo"])
        self.assertEqual(db.ids_matching("water", museums=("cma",)), [self.cma.id])
        self.assertEqual(db.ids_matching(museums=()), [])
        self.assertEqual([a.id for _seq, a in db.embedding_pending(0, 9, ("aic",))], [1])
        db.embedding_put([(1, "", b"x"), (self.cma.id, "", b"y")])
        self.assertEqual((db.embedding_count(), db.embedding_count(("cma",))), (2, 1))

    def test_it_is_known_whether_leaving_museums_out_changes_anything(self):
        self.assertTrue(self.db.narrows(("aic",)))
        self.assertFalse(self.db.narrows(("aic", "cma")))

    def test_the_setting_starts_with_the_aic_and_keeps_what_it_does_not_know(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "settings.json")
        self.assertEqual(enabled_museums(Settings(path)), ("aic",))
        for stored, shown in ((["met", "louvre", "cma"], ("cma", "met")), (["louvre"], ("aic",)), ([], ("aic",)), ("cma", ("aic",))):
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"museums": stored}, f)
            self.assertEqual(enabled_museums(Settings(path)), shown, stored)


class FavoritesKeeperTests(unittest.TestCase):
    """The pictures of the favorites are saved once each, and not at all while the connection is held back."""

    def setUp(self):
        self.catalog = Catalog()
        self.addCleanup(self.catalog.close)
        self.catalog.upsert([art(1, "Open", public_domain=True), art(2, "Closed", public_domain=False), art(3, "Other")])
        self.ids: set[int] = {1, 2}
        self.asked: list[tuple[str, tuple[int, ...]]] = []
        self.held = False
        self.keeper = FavoritesKeeper(
            self.catalog, lambda: self.ids, lambda image, widths: self.asked.append((image, tuple(widths))), lambda: self.held
        )

    def images(self):
        return sorted(image for image, _widths in self.asked)

    def test_each_favorite_is_asked_for_once_in_the_sizes_that_it_may_have(self):
        self.keeper.keep()
        self.keeper.keep()
        self.assertEqual(self.images(), ["img-1", "img-2"])
        widths = dict(self.asked)
        self.assertEqual(widths["img-1"], (data.THUMB_WIDTH, data.VIEW_WIDTH, data.OFFLINE_WIDTH))  # public domain: the big one too
        self.assertEqual(widths["img-2"], (data.THUMB_WIDTH, data.VIEW_WIDTH))

    def test_a_new_star_asks_for_that_work_only_and_retry_asks_for_all_again(self):
        self.keeper.keep()
        self.asked.clear()
        self.ids.add(3)
        self.keeper.keep()
        self.assertEqual(self.images(), ["img-3"])
        self.asked.clear()
        self.keeper.keep(retry=True)  # the connection is back
        self.assertEqual(self.images(), ["img-1", "img-2", "img-3"])

    def test_a_favorite_that_was_removed_and_comes_back_is_asked_for_again(self):
        self.keeper.keep()
        self.ids.discard(2)
        self.keeper.keep()
        self.asked.clear()
        self.ids.add(2)
        self.keeper.keep()
        self.assertEqual(self.images(), ["img-2"])

    def test_nothing_is_asked_for_while_the_connection_is_held_back_and_all_of_it_when_it_is_not(self):
        self.held = True
        self.keeper.keep()
        self.ids.add(3)
        self.keeper.keep()  # a star on the hotspot
        self.assertEqual(self.asked, [])
        self.held = False  # Wi-Fi, or the user lets the downloads through
        self.keeper.keep()
        self.assertEqual(self.images(), ["img-1", "img-2", "img-3"])  # nothing was marked as done meanwhile

    def test_what_was_asked_before_the_hold_is_not_asked_again_after_it(self):
        self.keeper.keep()
        self.asked.clear()
        self.held = True
        self.keeper.keep()
        self.held = False
        self.keeper.keep()
        self.assertEqual(self.asked, [])

    def test_a_retry_while_held_asks_for_nothing_now_and_for_everything_later(self):
        self.keeper.keep()
        self.asked.clear()
        self.held = True
        self.keeper.keep(retry=True)
        self.assertEqual(self.asked, [])
        self.held = False
        self.keeper.keep()
        self.assertEqual(self.images(), ["img-1", "img-2"])

    def test_a_work_that_is_not_in_the_catalog_yet_is_tried_again_later(self):
        self.ids.add(99)
        self.keeper.keep()
        self.catalog.upsert([art(99, "Late")])
        self.asked.clear()
        self.keeper.keep()
        self.assertEqual(self.images(), ["img-99"])


class EmbeddingCatalogTests(unittest.TestCase):
    """What the catalog keeps for search by description: a vector per work, and nothing that outlives its work."""

    def setUp(self):
        self.db = Catalog()
        self.addCleanup(self.db.close)
        self.db.upsert([art(i, f"Work {i}", updated_at=f"v{i}") for i in range(1, 8)])

    def test_every_work_is_pending_until_it_has_a_vector(self):
        pending = self.db.embedding_pending(0, 100)
        self.assertEqual([a.id for _seq, a in pending], list(range(1, 8)))
        self.db.embedding_put([(a.id, a.updated_at, b"x") for _seq, a in pending[:3]])
        self.assertEqual([a.id for _seq, a in self.db.embedding_pending(0, 100)], [4, 5, 6, 7])
        self.assertEqual(self.db.embedding_count(), 3)

    def test_pending_goes_on_from_a_place_in_the_catalog_and_in_small_steps(self):
        first = self.db.embedding_pending(0, 2)
        self.assertEqual([a.id for _s, a in first], [1, 2])
        after = first[-1][0]
        second = self.db.embedding_pending(after, 2)
        self.assertEqual([a.id for _s, a in second], [3, 4])
        self.assertEqual(self.db.embedding_pending(self.db.max_seq(), 2), [])
        self.assertEqual(self.db.embedding_pending(0, 0), [])

    def test_a_work_that_changed_after_its_vector_was_made_is_pending_again(self):
        self.db.embedding_put([(a.id, a.updated_at, b"x") for _s, a in self.db.embedding_pending(0, 100)])
        self.assertEqual(self.db.embedding_pending(0, 100), [])
        self.db.upsert([art(3, "Work 3 changed", updated_at="v3-newer")])
        self.assertEqual([a.id for _s, a in self.db.embedding_pending(0, 100)], [3])
        self.db.upsert([art(4, "Same stamp, other title", updated_at="v4")])  # the museum's stamp is the judge
        self.assertEqual([a.id for _s, a in self.db.embedding_pending(0, 100)], [3])

    def test_a_vector_is_replaced_not_doubled(self):
        self.db.embedding_put([(1, "v1", b"old")])
        self.db.embedding_put([(1, "v1", b"new")])
        self.assertEqual(self.db.embedding_count(), 1)
        self.assertEqual([blob for block in self.db.embedding_batches() for _i, blob in block], [b"new"])

    def test_vectors_are_read_in_blocks_in_the_order_of_the_ids(self):
        self.db.embedding_put([(i, f"v{i}", bytes([i])) for i in (5, 2, 7, 1)])
        blocks = list(self.db.embedding_batches(size=3))
        self.assertEqual([[i for i, _ in b] for b in blocks], [[1, 2, 5], [7]])
        self.assertEqual(blocks[0][0], (1, b"\x01"))

    def test_a_work_that_the_museum_withdraws_takes_its_vector_with_it(self):
        self.db.embedding_put([(i, f"v{i}", b"x") for i in range(1, 8)])
        self.db.remove([2, 3])
        self.assertEqual([i for block in self.db.embedding_batches() for i, _ in block], [1, 4, 5, 6, 7])

    def test_updating_a_work_does_not_lose_its_vector(self):
        self.db.embedding_put([(2, "v2", b"x")])
        self.db.upsert([art(2, "Work 2, new title", updated_at="v2")])
        self.assertEqual(self.db.embedding_count(), 1)

    def test_clear_empties_the_vectors_and_only_the_vectors(self):
        self.db.embedding_put([(1, "v1", b"x")])
        self.db.embedding_clear()
        self.assertEqual((self.db.embedding_count(), self.db.count()), (0, 7))

    def test_ids_matching_is_what_the_gallery_would_list(self):
        self.db.upsert([art(1, "Water Lilies", style="Impressionism", public_domain=True),
                        art(2, "Water Lilies II", style="Impressionism", public_domain=False)])
        self.assertEqual(sorted(self.db.ids_matching("water")), [1, 2])
        self.assertEqual(self.db.ids_matching("water", public_only=True), [1])
        self.assertEqual(sorted(self.db.ids_matching("water", "Impressionism")), [1, 2])
        self.assertEqual(self.db.ids_matching("water", "Cubism"), [])
        self.assertEqual(len(self.db.ids_matching("")), 7)
        self.assertEqual(sorted(self.db.ids_matching("")), sorted(a.id for a in self.db.page("", None, False, 0, 100)))

    def test_get_ordered_keeps_the_order_asked_for_and_skips_what_is_not_there(self):
        self.assertEqual([a.id for a in self.db.get_ordered([5, 99, 2, 7])], [5, 2, 7])
        self.assertEqual(self.db.get_ordered([]), [])

    def test_a_file_of_the_version_before_the_vectors_is_brought_up_with_its_data(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "c.sqlite3")
            first = Catalog(path)
            first.upsert([art(1, "Kept")])
            first.close()
            raw = sqlite3.connect(path)
            raw.execute("DROP TRIGGER artworks_forget_vector")
            raw.execute("DROP TABLE embeddings")
            raw.execute("PRAGMA user_version = 1")  # a file that the application of the last version made
            raw.commit()
            raw.close()
            again = Catalog(path)
            self.assertEqual(again.get(1).title, "Kept")
            self.assertEqual(again.embedding_count(), 0)
            again.embedding_put([(1, "", b"x")])
            again.remove([1])
            self.assertEqual(again.embedding_count(), 0)  # and the trigger is there again
            again.close()


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "cfg", "settings.json")

    def tearDown(self):
        self.dir.cleanup()

    def test_defaults_change_signal_and_persistence(self):
        s = Settings(self.path)
        self.assertEqual((s.get("language"), s.get("public_domain_only")), ("system", False))
        seen = []
        s.connect("changed", lambda _s, key: seen.append(key))
        self.assertTrue(s.set("language", "ru"))
        self.assertFalse(s.set("language", "ru"))
        s.set("public_domain_only", True)
        self.assertEqual(seen, ["language", "public_domain_only"])
        again = Settings(self.path)
        self.assertEqual((again.get("language"), again.get("public_domain_only")), ("ru", True))
        with self.assertRaises(KeyError):
            s.set("nope", 1)

    def test_the_keys_of_another_version_survive_a_save(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            json.dump({"language": "ru", "from_the_future": {"a": [1, 2]}}, f)
        s = Settings(self.path)
        s.set("public_domain_only", True)
        with open(self.path) as f:
            saved = json.load(f)
        self.assertEqual(saved["from_the_future"], {"a": [1, 2]})
        self.assertEqual((saved["language"], saved["public_domain_only"]), ("ru", True))

    def test_a_setting_that_cannot_be_saved_is_logged_and_still_applies(self):
        s = Settings(self.path)
        with mock.patch("os.makedirs", side_effect=PermissionError("read-only")), self.assertLogs(
            "artwaita.settings", "WARNING"
        ) as logs:
            self.assertTrue(s.set("language", "pt_BR"))
        self.assertEqual(s.get("language"), "pt_BR")
        self.assertIn("cannot save", logs.output[0])

    def test_a_metered_connection_is_not_used_for_the_big_download_unless_the_user_says_so(self):
        s = Settings(self.path)
        self.assertIs(s.get("download_on_metered"), False)
        s.set("download_on_metered", True)
        self.assertIs(Settings(self.path).get("download_on_metered"), True)
        with open(self.path, "w") as f:
            json.dump({"download_on_metered": "yes"}, f)
        self.assertIs(Settings(self.path).get("download_on_metered"), False)  # not a bool: the default

    def test_wrong_types_and_corrupt_files_fall_back_to_defaults(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            json.dump({"language": 5, "public_domain_only": "yes", "cache_limit_mb": True}, f)
        s = Settings(self.path)
        self.assertEqual((s.get("language"), s.get("public_domain_only"), s.get("cache_limit_mb")), ("system", False, 1024))
        with open(self.path, "w") as f:
            f.write("{broken")
        self.assertEqual(Settings(self.path).get("language"), "system")
        self.assertTrue(os.path.exists(self.path + ".corrupt"))

    def test_the_file_is_flushed_to_disk_before_it_replaces_the_old_one(self):
        s = Settings(self.path)
        order = []
        real_fsync, real_replace = os.fsync, os.replace
        with mock.patch("os.fsync", side_effect=lambda fd: (order.append("fsync"), real_fsync(fd))[1]), mock.patch(
            "os.replace", side_effect=lambda a, b: (order.append("replace"), real_replace(a, b))[1]
        ):
            s.set("language", "ru")
        self.assertEqual(order, ["fsync", "replace"])

    def test_a_failed_flush_keeps_the_old_file_and_the_setting_still_applies(self):
        s = Settings(self.path)
        s.set("language", "ru")
        with mock.patch("os.fsync", side_effect=OSError(5, "I/O error")):
            self.assertTrue(s.set("language", "pt_BR"))
        self.assertEqual(s.get("language"), "pt_BR")
        self.assertEqual(Settings(self.path).get("language"), "ru")


class LanguageTests(unittest.TestCase):
    def tearDown(self):
        i18n.set_language("en")

    def test_system_language_is_the_first_one_we_have_otherwise_english(self):
        detect = i18n.detect_system_language
        self.assertEqual(detect(["ru_RU.UTF-8", "ru_RU", "ru", "C"]), "ru")
        self.assertEqual(detect(["pt_BR.UTF-8", "pt_BR", "pt", "C"]), "pt_BR")
        self.assertEqual(detect(["pt_PT", "pt", "C"]), "pt_BR")  # the only Portuguese we have
        self.assertEqual(detect(["de_DE", "de", "ru", "C"]), "ru")  # the first one we have, not the first one listed
        self.assertEqual(detect(["de_DE.UTF-8", "de", "C"]), "en")
        self.assertEqual(detect(["C"]), "en")
        self.assertEqual(detect([]), "en")
        self.assertEqual(i18n.resolve("ru"), "ru")
        self.assertIn(i18n.resolve("klingon"), i18n.LANGUAGES)
        self.assertEqual(i18n.resolve("system"), i18n.detect_system_language())

    def test_languages_are_named_in_themselves(self):
        self.assertEqual(i18n.LANGUAGES, {"en": "English", "pt_BR": "Português (Brasil)", "ru": "Русский"})
        i18n.set_language("ru")
        choices = dict(i18n.language_choices())
        self.assertTrue(choices["system"].startswith("Системный ("))
        self.assertEqual([choices[c] for c in ("en", "pt_BR", "ru")], ["English", "Português (Brasil)", "Русский"])
        i18n.set_language("pt_BR")
        self.assertTrue(dict(i18n.language_choices())["system"].startswith("Padrão do sistema ("))

    def test_translation_and_fallback(self):
        i18n.set_language("ru")
        self.assertEqual(i18n._("Favorites"), "Избранное")
        self.assertEqual(i18n._("Not a known message"), "Not a known message")
        i18n.set_language("en")
        self.assertEqual(i18n._("Favorites"), "Favorites")
        self.assertEqual(i18n.set_language("pt_BR"), "pt_BR")
        self.assertEqual(i18n._("Favorites"), "Favoritos")

    def test_plurals(self):
        def words(code, n):
            i18n.set_language(code)
            return i18n.ngettext("{n} artwork", "{n} artworks", n).format(n=n)

        self.assertEqual([words("en", n) for n in (0, 1, 2)], ["0 artworks", "1 artwork", "2 artworks"])
        self.assertEqual([words("pt_BR", n) for n in (0, 1, 2, 5)], ["0 obra", "1 obra", "2 obras", "5 obras"])
        self.assertEqual(
            [words("ru", n) for n in (0, 1, 2, 4, 5, 11, 12, 14, 21, 22, 25, 101, 111)],
            ["0 работ", "1 работа", "2 работы", "4 работы", "5 работ", "11 работ", "12 работ", "14 работ",
             "21 работа", "22 работы", "25 работ", "101 работа", "111 работ"],
        )  # fmt: skip

    def test_numbers_are_written_the_way_each_language_does(self):
        i18n.set_language("en")
        self.assertEqual(i18n.format_number(132747), "132,747")
        i18n.set_language("pt_BR")
        self.assertEqual(i18n.format_number(132747), "132.747")
        i18n.set_language("ru")
        self.assertEqual(i18n.format_number(132747), "132\u00a0747")

    def test_every_message_in_the_code_is_translated_and_nothing_is_left_over(self):
        import ast
        import importlib
        import pathlib

        src = pathlib.Path(__file__).resolve().parent.parent / "src" / "artwaita"
        used, plurals = {"System default"}, set()  # the latter is used by i18n.language_choices()
        for path in src.glob("*.py"):
            if path.name == "i18n.py":
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    if node.func.id == "_" and node.args and isinstance(node.args[0], ast.Constant):
                        used.add(node.args[0].value)
                    if node.func.id == "ngettext":
                        plurals.add(node.args[0].value)
        self.assertGreater(len(used), 40)
        for code in (c for c in i18n.LANGUAGES if c != "en"):
            module = importlib.import_module(f"artwaita.locales.{code}")
            self.assertEqual(sorted(used - set(module.MESSAGES)), [], f"{code}: untranslated")
            self.assertEqual(sorted(set(module.MESSAGES) - used), [], f"{code}: not used any more")
            self.assertEqual(set(module.PLURALS), plurals)
            for message, text in module.MESSAGES.items():
                # placeholders must survive translation
                for token in ("{title}", "{percent}", "{size}", "{n}"):
                    self.assertEqual(token in message, token in text, f"{code}: {message!r}")
                self.assertTrue(text.strip())


DATA_DIR = os.path.join(os.path.dirname(__file__), "..", "data")
GLOSSARY_DIR = os.path.join(os.path.dirname(__file__), "..", "src", "artwaita", "glossaries")
SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "src")
TABLES = {"STYLES", "ORIGINS", "MEDIUM"}


def glossary_codes() -> list[str]:
    return sorted(n[:-3] for n in os.listdir(GLOSSARY_DIR) if n.endswith(".py") and n != "__init__.py")


class InstallListTests(unittest.TestCase):
    """What is on disk in src/artwaita/ must be what the installation puts in place."""

    def setUp(self):
        with open(os.path.join(SRC_DIR, "meson.build"), encoding="utf-8") as f:
            self.meson = f.read()

    def test_every_module_is_in_the_list_of_the_installation(self):
        package = os.path.join(SRC_DIR, "artwaita")
        modules = sorted(n for n in os.listdir(package) if n.endswith(".py"))
        missing = [name for name in modules if f"'artwaita/{name}'" not in self.meson]
        self.assertEqual(missing, [], "listed in src/meson.build? (install_data)")
        stale = [m for m in re.findall(r"'artwaita/([\w]+\.py)'", self.meson) if m not in modules]
        self.assertEqual(stale, [], "listed, but not there")

    def test_the_folders_of_languages_are_installed_whole(self):
        for folder in ("locales", "glossaries"):  # a new language needs no entry anywhere
            self.assertIn(f"install_subdir('artwaita/{folder}'", self.meson)
            self.assertNotIn(f"'artwaita/{folder}/", self.meson)  # and no single file of them is listed


class GlossaryTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(i18n.set_language, "en")
        i18n.set_language("ru")

    def test_a_language_without_a_glossary_shows_what_the_museum_wrote(self):
        i18n.set_language("en")  # English is the source: no glossary, no cost
        self.assertIsNone(glossary.load("en"))
        self.assertEqual(glossary.translate("style", "Impressionism"), "Impressionism")
        self.assertEqual(glossary.translate("medium", "Oil on canvas"), "Oil on canvas")
        for code in ("xx", "../ru", "ru/../x", "", "r"):  # nor can a code be made to load something else
            self.assertIsNone(glossary.load(code), code)

    def test_a_region_falls_back_to_its_language(self):
        self.assertEqual(glossary.load("ru_RU").tables, glossary.load("ru").tables)
        self.assertIsNone(glossary.load("pt_BR"))  # no Portuguese glossary yet: the museum's words are shown

    def test_style_and_origin(self):
        self.assertEqual(glossary.translate("style", "Impressionism"), "Импрессионизм")
        self.assertEqual(glossary.translate("style", "  post-IMPRESSIONISM "), "Постимпрессионизм")  # case, spaces
        self.assertEqual(glossary.translate("origin", "Saint-Rémy-de-Provence"), "Сен-Реми-де-Прованс")
        self.assertEqual(glossary.translate("origin", "Paris, France"), "Париж, Франция")  # a place made of places
        self.assertEqual(glossary.translate("style", ""), "")

    def test_a_medium_is_put_together_in_the_order_of_the_language(self):
        translate = lambda value: glossary.translate("medium", value)  # noqa: E731
        self.assertEqual(translate("Oil on canvas"), "Холст, масло")
        self.assertEqual(translate("Wood and pigment"), "Дерево и пигмент")
        self.assertEqual(translate("Oil on paper on canvas"), "Холст, бумага, масло")
        self.assertEqual(translate("Color woodblock print; oban"), "Цветная гравюра на дереве; обан")
        self.assertEqual(translate("Basalt"), "Базальт")

    def test_a_value_is_translated_completely_or_not_at_all(self):
        for kind, value in (
            ("medium", "Oil on unobtainium"),  # one word is missing: nothing is changed, not even "oil"
            ("medium", "Color woodblock print; unobtainium"),
            ("medium", "Etching and drypoint on crinkled lining fabric"),
            ("origin", "Paris, Atlantis"),
            ("style", "Unobtainium"),
        ):
            self.assertEqual(glossary.translate(kind, value), value)
        with self.assertRaises(ValueError):
            glossary.translate("colour", "red")

    def test_every_glossary_is_well_formed(self):
        self.assertIn("ru", glossary_codes())
        for code in glossary_codes():
            loaded = glossary.load(code)
            self.assertIsNotNone(loaded, code)
            for kind, table in loaded.tables.items():
                for english, translated in table.items():
                    self.assertEqual(english, glossary.normalize(english), f"{code}: {english!r}")
                    self.assertTrue(translated.strip() and translated == translated.strip(), f"{code}: {english!r}")
            # A template must have the places that the engine fills in, and no others.
            for template, names in ((loaded.medium_on, {"applied", "surface"}), (loaded.medium_and, {"a", "b"})):
                if template:
                    self.assertEqual({f[1] for f in string.Formatter().parse(template) if f[1]}, names, code)

    def test_no_term_is_listed_twice(self):
        # A dict literal keeps the last of two equal keys without a word, which hides a mistake in a long table.
        for code in glossary_codes():
            path = os.path.join(GLOSSARY_DIR, f"{code}.py")
            for node in ast.parse(pathlib.Path(path).read_text(encoding="utf-8")).body:
                if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") in TABLES:
                    keys = [glossary.normalize(k.value) for k in node.value.keys]
                    repeated = sorted({k for k in keys if keys.count(k) > 1})
                    self.assertEqual(repeated, [], f"{code}: {node.targets[0].id}")

    def test_a_medium_that_the_museum_writes_with_a_comma_and_one_with_a_semicolon_both_read_well(self):
        loaded = glossary.load("ru")
        self.assertEqual(loaded.translate("medium", "Color woodblock print, surimono"), "Цветная гравюра на дереве, суримоно")
        self.assertEqual(loaded.translate("medium", "Color woodblock print; surimono"), "Цветная гравюра на дереве; суримоно")
        self.assertEqual(loaded.translate("medium", "Color woodblock print; oban"), "Цветная гравюра на дереве; обан")
        # and what the glossary does not know is still left alone, whole, rather than half translated
        self.assertIsNone(loaded.translate("medium", "Color woodblock print, unobtainium"))

    def test_the_works_that_ship_with_the_app_read_well_in_russian(self):
        # The Russian glossary is kept complete for them, so that a new work in the sample cannot be forgotten.
        loaded = glossary.load("ru")
        for work in data.load_catalog(os.path.join(DATA_DIR, "artworks.json")):
            for kind in glossary.KINDS:
                value = getattr(work, kind)
                if value:
                    self.assertIsNotNone(loaded.translate(kind, value), f"{kind}: {value!r}")


class TranslatedSearchTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(i18n.set_language, "en")
        self.works = [
            art(1, "Bedroom", medium="Oil on canvas", style="Post-Impressionism", origin="France"),
            art(2, "Haystack", medium="Oil on panel", style="Impressionism", origin="France"),
            art(3, "Vase", medium="Porcelain", style="Georgian", origin="England"),
        ]
        self.db = Catalog()
        self.db.upsert(self.works)
        self.addCleanup(self.db.close)

    def ids(self, query):
        return [a.id for a in self.db.page(query)], [a.id for a in data.search(self.works, query)]

    def test_in_english_nothing_is_added(self):
        i18n.set_language("en")
        self.assertEqual(data.search_variants("canvas"), ["canvas"])
        self.assertEqual(self.ids("холст"), ([], []))

    def test_a_russian_word_is_looked_for_in_english_too(self):
        i18n.set_language("ru")
        self.assertIn("canvas", data.search_variants("холст"))
        self.assertIn("impressionism", data.search_variants("импрессионизм"))
        self.assertEqual(self.ids("холст"), ([1], [1]))
        self.assertEqual(self.ids("импрессионизм"), ([1, 2], [1, 2]))  # as "impressionism" finds both
        self.assertEqual(self.ids("постимп"), ([1], [1]))  # the beginning of a word is enough
        self.assertEqual(self.ids("франция масло"), ([1, 2], [1, 2]))  # words still have to agree
        self.assertEqual(self.ids("франция фарфор"), ([], []))
        self.assertEqual(self.ids("georgian"), ([3], [3]))  # English still works

    def test_a_short_beginning_and_a_flood_of_matches_are_held_back(self):
        i18n.set_language("ru")
        self.assertEqual(data.search_variants("хо"), ["хо"])
        self.assertLessEqual(len(data.search_variants("ск")), 1)
        self.assertLessEqual(len(data.search_variants("пос")), data.MAX_VARIANTS + 1)


class FavoritesTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "sub", "favorites.json")

    def tearDown(self):
        self.dir.cleanup()

    def test_toggle_persists_and_emits_once(self):
        fav = Favorites(self.path)
        events = []
        fav.connect("changed", lambda *_: events.append(1))
        self.assertTrue(fav.toggle(5))
        self.assertTrue(fav.toggle(7))
        self.assertFalse(fav.toggle(5))
        self.assertEqual(len(events), 3)
        self.assertFalse(fav.set_favorite(5, False))  # no-op: no event
        self.assertEqual(len(events), 3)
        again = Favorites(self.path)
        self.assertEqual(again.ids(), [7])
        self.assertEqual(len(again), 1)

    def test_newest_first(self):
        fav = Favorites(self.path)
        for i in (1, 2, 3):
            fav.set_favorite(i, True)
        self.assertEqual(fav.ids(), [3, 2, 1])

    def test_corrupt_file_is_set_aside(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            f.write("{not json")
        fav = Favorites(self.path)
        self.assertEqual(fav.ids(), [])
        self.assertTrue(os.path.exists(self.path + ".corrupt"))
        fav.set_favorite(1, True)
        with open(self.path) as f:
            self.assertEqual(json.load(f)["favorites"], [1])

    def test_the_file_is_flushed_to_disk_before_it_replaces_the_old_one(self):
        fav = Favorites(self.path)
        order = []
        real_fsync, real_replace = os.fsync, os.replace
        with mock.patch("os.fsync", side_effect=lambda fd: (order.append("fsync"), real_fsync(fd))[1]), mock.patch(
            "os.replace", side_effect=lambda a, b: (order.append("replace"), real_replace(a, b))[1]
        ):
            fav.set_favorite(1, True)
        self.assertEqual(order, ["fsync", "replace"])

    def test_a_failed_flush_keeps_the_old_file_and_reports_it(self):
        fav = Favorites(self.path)
        fav.set_favorite(1, True)
        failures = []
        fav.connect("save-failed", lambda *_: failures.append(1))
        with mock.patch("os.fsync", side_effect=OSError(5, "I/O error")):
            fav.set_favorite(2, True)
        self.assertEqual(failures, [1])
        self.assertEqual(Favorites(self.path).ids(), [1])


class DamageHandlingTests(unittest.TestCase):
    """A file that is only out of reach must be left alone; only a damaged one is set aside."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = os.path.join(self._tmp.name, "sub")
        os.makedirs(self.dir)

    def test_a_locked_catalog_is_not_mistaken_for_a_damaged_one(self):
        path = os.path.join(self.dir, "catalog.sqlite3")
        first = Catalog(path)
        first.upsert([art(1, "Kept")])
        first.close()
        holder = sqlite3.connect(path, timeout=0)  # another process that holds the file
        self.addCleanup(holder.close)
        holder.execute("PRAGMA locking_mode = EXCLUSIVE")
        holder.execute("BEGIN EXCLUSIVE")
        with mock.patch.object(catalog_module, "BUSY_TIMEOUT_S", 0.05):
            with self.assertRaises(sqlite3.OperationalError):
                Catalog(path)
        self.assertFalse(os.path.exists(path + ".corrupt"))
        self.assertTrue(os.path.exists(path))
        holder.rollback()
        holder.close()
        again = Catalog(path)
        self.assertEqual(again.get(1).title, "Kept")  # nothing was lost
        again.close()

    def test_a_damaged_catalog_leaves_its_wal_files_behind(self):
        path = os.path.join(self.dir, "catalog.sqlite3")
        for suffix, junk in (("", b"this is not a database" * 100), ("-wal", b"STALE" * 50), ("-shm", b"STALE" * 50)):
            with open(path + suffix, "wb") as f:
                f.write(junk)
        fresh = Catalog(path)
        self.assertEqual(fresh.count(), 0)
        fresh.upsert([art(2, "New")])
        fresh.close()
        self.assertTrue(os.path.exists(path + ".corrupt"))
        for suffix in ("-wal", "-shm"):
            if os.path.exists(path + suffix):
                with open(path + suffix, "rb") as f:
                    self.assertNotIn(b"STALE", f.read())
        self.assertEqual(Catalog(path).get(2).title, "New")

    def test_an_unreadable_favorites_file_is_left_alone_and_never_overwritten(self):
        path = os.path.join(self.dir, "favorites.json")
        with open(path, "w") as f:
            json.dump({"version": 1, "favorites": [3, 4]}, f)
        with mock.patch("artwaita.favorites.open", side_effect=PermissionError(13, "denied"), create=True):
            fav = Favorites(path)
        self.assertEqual(fav.ids(), [])
        self.assertFalse(os.path.exists(path + ".corrupt"))
        self.assertTrue(fav.set_favorite(9, True))  # works for this session...
        with open(path) as f:
            self.assertEqual(json.load(f)["favorites"], [3, 4])  # ...but the file is untouched
        self.assertEqual(Favorites(path).ids(), [3, 4])  # and it is fine once it can be read again

    def test_unreadable_settings_are_left_alone_and_never_overwritten(self):
        path = os.path.join(self.dir, "settings.json")
        with open(path, "w") as f:
            json.dump({"language": "ru"}, f)
        with mock.patch("artwaita.settings.open", side_effect=PermissionError(13, "denied"), create=True):
            s = Settings(path)
        self.assertEqual(s.get("language"), "system")
        self.assertFalse(os.path.exists(path + ".corrupt"))
        s.set("public_domain_only", True)
        with open(path) as f:
            self.assertEqual(json.load(f), {"language": "ru"})
        self.assertEqual(Settings(path).get("language"), "ru")


class SmallGuardsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_a_nonsense_cache_size_is_not_accepted_from_the_file_or_from_code(self):
        path = os.path.join(self.tmp.name, "settings.json")
        with open(path, "w") as f:
            json.dump({"cache_limit_mb": -1, "language": "ru"}, f)
        settings = Settings(path)
        self.assertEqual(settings.get("cache_limit_mb"), 1024)  # the default, not -1
        self.assertEqual(settings.get("language"), "ru")  # the rest of the file still counts
        for bad in (-5, True, 2.5, "big"):
            with self.assertRaises(ValueError):
                settings.set("cache_limit_mb", bad)
        self.assertTrue(settings.set("cache_limit_mb", 0))  # 0: no limit, as before
        with self.assertRaises(ValueError):
            settings.set("public_domain_only", 1)

    def test_favorites_know_their_members_and_say_when_they_cannot_be_saved(self):
        path = os.path.join(self.tmp.name, "f.json")
        favorites = Favorites(path)
        failures, changes = [], []
        favorites.connect("save-failed", lambda *_: failures.append(1))
        favorites.connect("changed", lambda *_: changes.append(1))
        favorites.set_favorite(7, True)
        self.assertTrue(favorites.is_favorite(7))
        self.assertEqual((failures, len(changes)), ([], 1))
        with mock.patch("artwaita.favorites.os.replace", side_effect=OSError("disk full")):
            favorites.set_favorite(8, True)
            favorites.set_favorite(9, True)
            self.assertEqual(len(failures), 1)  # said once, not at every star
            self.assertEqual(favorites.ids(), [9, 8, 7])  # and the session goes on
            favorites.set_favorite(8, False)
            self.assertFalse(favorites.is_favorite(8))
            self.assertTrue(favorites.is_favorite(9))
        favorites.set_favorite(10, True)  # saved again: a later failure is news again
        with mock.patch("artwaita.favorites.os.replace", side_effect=OSError("disk full")):
            favorites.set_favorite(11, True)
        self.assertEqual(len(failures), 2)

    def test_a_redirect_from_https_to_http_is_refused_and_others_are_followed(self):
        handler = net._NoDowngrade()
        request = lambda url: urllib.request.Request(url)  # noqa: E731
        with self.assertRaises(urllib.error.HTTPError):
            handler.redirect_request(request("https://a.example/x"), None, 302, "Found", {}, "http://b.example/y")
        followed = handler.redirect_request(request("https://a.example/x"), None, 302, "Found", {}, "https://b.example/y")
        self.assertEqual(followed.full_url, "https://b.example/y")
        followed = handler.redirect_request(request("http://a.example/x"), None, 302, "Found", {}, "https://b.example/y")
        self.assertEqual(followed.full_url, "https://b.example/y")  # up is fine; so is http to http (tests, mirrors)


class InjectedObjectsTests(unittest.TestCase):
    def test_an_empty_favorites_is_falsy_so_main_must_not_test_it_with_or(self):
        favorites = Favorites(os.path.join(tempfile.mkdtemp(), "f.json"))
        self.assertFalse(favorites)  # len() is 0
        # main.py needs GTK and libadwaita, so it is read, not imported: `x or Favorites()` would replace an
        # empty store that was passed in with one on the user's real file.
        source = open(os.path.join(os.path.dirname(__file__), "..", "src", "artwaita", "main.py")).read()
        self.assertNotRegex(source, r"\bor (Favorites|Settings|ImageLoader|CatalogSync)\(")


class FetchLimitTests(unittest.TestCase):
    """net.fetch against a small local server that answers as told."""

    @classmethod
    def setUpClass(cls):
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                kind = self.path.strip("/")
                if kind == "plain":
                    body, headers = b"p" * 1000, {}
                elif kind == "gzip":
                    body, headers = gzip.compress(b"g" * 1000), {"Content-Encoding": "gzip"}
                elif kind == "bomb":  # 100 MB of zeros in about 100 KB
                    body, headers = gzip.compress(bytes(100 << 20), 9), {"Content-Encoding": "gzip"}
                elif kind == "cut":
                    body, headers = gzip.compress(os.urandom(5000))[:-200], {"Content-Encoding": "gzip"}
                else:
                    body, headers = b"", {}
                self.send_response(200)
                for name, value in headers.items():
                    self.send_header(name, value)
                if kind == "liar":  # says it is huge, sends nothing
                    self.send_header("Content-Length", str(10 << 30))
                else:
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def get(self, kind, **kw):
        return net.fetch(f"{self.base}/{kind}", "*/*", 10, **kw)

    def test_ordinary_answers_pass_plain_or_gzip(self):
        self.assertEqual(self.get("plain"), b"p" * 1000)
        self.assertEqual(self.get("gzip"), b"g" * 1000)

    def test_an_answer_over_the_limit_is_refused(self):
        with self.assertRaises(ValueError):
            self.get("plain", max_bytes=999)
        with self.assertRaises(ValueError):
            self.get("liar")  # refused on its Content-Length, before a byte is read

    def test_a_small_gzip_that_unpacks_to_a_huge_body_is_refused(self):
        with self.assertRaises(ValueError):
            self.get("bomb", max_bytes=1 << 20)

    def test_a_cut_off_gzip_is_an_error_not_a_short_body(self):
        with self.assertRaises(EOFError):
            self.get("cut")


class TruncatedBodyTests(unittest.TestCase):
    """A server that hangs up half way must not give a short body that looks like a whole one."""

    @classmethod
    def setUpClass(cls):
        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                kind = self.path.strip("/")
                self.send_response(200)
                if kind == "short":  # promises 1000 bytes, sends 400, hangs up
                    self.send_header("Content-Length", "1000")
                    self.end_headers()
                    self.wfile.write(b"s" * 400)
                elif kind == "chunked-cut":  # one chunk of 100 bytes, then nothing: no closing chunk
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    self.wfile.write(b"64\r\n" + b"c" * 100 + b"\r\n")
                elif kind == "gzip-whole":
                    body = gzip.compress(b"g" * 1000)
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:  # "whole"
                    self.send_header("Content-Length", "1000")
                    self.end_headers()
                    self.wfile.write(b"w" * 1000)
                self.wfile.flush()
                self.close_connection = True

        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dest = os.path.join(self.tmp.name, "file")

    def fetch(self, kind):
        return net.fetch(f"{self.base}/{kind}", "*/*", 10)

    def download(self, kind):
        return net.download(f"{self.base}/{kind}", self.dest, 10, 1 << 20)

    def test_a_body_that_stops_short_of_its_content_length_is_an_error(self):
        with self.assertRaises(net.TruncatedError):
            self.fetch("short")
        with self.assertRaises(net.TruncatedError):
            self.download("short")

    def test_a_chunked_answer_without_its_last_chunk_is_an_error(self):
        with self.assertRaises(net.TruncatedError):
            self.fetch("chunked-cut")
        with self.assertRaises(net.TruncatedError):
            self.download("chunked-cut")

    def test_it_counts_as_a_dropped_connection_for_everyone_who_retries(self):
        self.assertTrue(issubclass(net.TruncatedError, ConnectionError))
        self.assertTrue(issubclass(net.TruncatedError, OSError))

    def test_whole_answers_still_pass(self):
        self.assertEqual(self.fetch("whole"), b"w" * 1000)
        self.assertEqual(self.fetch("gzip-whole"), b"g" * 1000)  # Content-Length is the packed size
        digest, size = self.download("whole")
        self.assertEqual(size, 1000)
        self.assertEqual(digest, hashlib.sha256(b"w" * 1000).hexdigest())


class AtomicWriteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "abc-400.img")

    def test_the_file_is_written_whole_and_no_temporary_file_is_left(self):
        net.write_atomic(self.path, b"x" * 1000)
        net.write_atomic(self.path, b"y" * 500)  # replaces
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), b"y" * 500)
        self.assertEqual(os.listdir(self.tmp.name), ["abc-400.img"])

    def test_a_failed_write_leaves_the_old_file_and_no_temporary_file(self):
        net.write_atomic(self.path, b"old")
        with mock.patch("artwaita.net.os.replace", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                net.write_atomic(self.path, b"new")
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), b"old")
        self.assertEqual(os.listdir(self.tmp.name), ["abc-400.img"])

    def test_many_writers_of_the_same_file_never_leave_a_torn_one(self):
        payload = bytes(range(256)) * 4096  # 1 MB: long enough for writes to overlap
        seen_bad, stop = [], threading.Event()

        def write():
            for _ in range(30):
                net.write_atomic(self.path, payload)

        def read():
            while not stop.is_set():
                try:
                    with open(self.path, "rb") as f:
                        content = f.read()
                except FileNotFoundError:
                    continue
                if content != payload:
                    seen_bad.append(len(content))

        reader = threading.Thread(target=read)
        writers = [threading.Thread(target=write) for _ in range(4)]
        reader.start()
        for w in writers:
            w.start()
        for w in writers:
            w.join()
        stop.set()
        reader.join()
        self.assertEqual(seen_bad, [])
        self.assertEqual(os.listdir(self.tmp.name), ["abc-400.img"])

    def test_only_stale_temporary_files_are_swept(self):
        old = os.path.join(self.tmp.name, ".left-by-a-crash.tmp")
        old_style = os.path.join(self.tmp.name, "abc-400.img.1234.tmp")
        fresh = os.path.join(self.tmp.name, ".being-written.tmp")
        image = os.path.join(self.tmp.name, "abc-400.img")
        for path in (old, old_style, fresh, image):
            with open(path, "wb") as f:
                f.write(b"x")
        long_ago = time.time() - 2 * 3600
        os.utime(old, (long_ago, long_ago))
        os.utime(old_style, (long_ago, long_ago))
        self.assertEqual(net.remove_stale_temp(self.tmp.name), 2)
        self.assertEqual(sorted(os.listdir(self.tmp.name)), [".being-written.tmp", "abc-400.img"])
        self.assertEqual(net.remove_stale_temp(os.path.join(self.tmp.name, "missing")), 0)


class WorkerTests(unittest.TestCase):
    def test_jobs_run_and_report_their_result_or_their_error(self):
        pool = DaemonExecutor(max_workers=2)
        self.addCleanup(pool.shutdown)
        self.assertEqual(pool.submit(lambda a, b: a + b, 1, 2).result(timeout=5), 3)
        with self.assertRaises(ZeroDivisionError):
            pool.submit(lambda: 1 / 0).result(timeout=5)

    def test_shutdown_cancels_waiting_jobs_and_refuses_new_ones(self):
        pool = DaemonExecutor(max_workers=1)
        started, release = threading.Event(), threading.Event()
        running = pool.submit(lambda: (started.set(), release.wait(5)))
        self.assertTrue(started.wait(5))
        waiting = pool.submit(lambda: "never")
        pool.shutdown(wait=False, cancel_futures=True)
        release.set()
        self.assertTrue(waiting.cancelled())
        running.result(timeout=5)  # the job that had begun is left to finish
        with self.assertRaises(RuntimeError):
            pool.submit(lambda: None)

    def test_a_job_still_running_does_not_keep_the_process_from_exiting(self):
        code = (
            "import sys, time; sys.path.insert(0, %r)\n"
            "from artwaita.workers import DaemonExecutor\n"
            "pool = DaemonExecutor(); pool.submit(time.sleep, 30); time.sleep(0.2)\n"
            "pool.shutdown(wait=False, cancel_futures=True)\n"
        ) % os.path.join(os.path.dirname(__file__), "..", "src")
        started = time.monotonic()
        subprocess.run([sys.executable, "-c", code], check=True, timeout=20)
        self.assertLess(time.monotonic() - started, 5)  # ThreadPoolExecutor would wait the 30 seconds


class AppIconTest(unittest.TestCase):
    """The icons that data/meson.build installs: all there, the size their folder says, and with a transparent
    background (colour type 6 is RGBA). The header is read by hand so that the test needs no imaging library."""

    SIZES = (32, 48, 64, 128, 256, 512)

    def test_sizes_and_alpha(self):
        import struct
        root = pathlib.Path(__file__).resolve().parent.parent / "data" / "icons" / "hicolor"
        for size in self.SIZES:
            with self.subTest(size=size):
                head = (root / f"{size}x{size}" / "apps" / "io.github.tamikhui.Artwaita.png").read_bytes()[:26]
                self.assertEqual(head[:8], b"\x89PNG\r\n\x1a\n")
                width, height, _depth, colour_type = struct.unpack(">IIBB", head[16:26])
                self.assertEqual((width, height), (size, size))
                self.assertEqual(colour_type, 6)


class DateTests(unittest.TestCase):
    def test_dates_are_translated_completely_or_not_at_all(self):
        from artwaita import glossary, i18n

        before = i18n.current()
        self.addCleanup(i18n.set_language, before)
        i18n.set_language("ru")
        cases = {
            "11th-14th century": "XI–XIV века",
            "19th century": "XIX век",
            "late 18th century": "конец XVIII века",
            "mid-18th century": "середина XVIII века",
            "late 18th–early 19th century": "конец XVIII века – начало XIX века",
            "3rd century BCE": "III век до н. э.",
            "1877": "1877",
            "1890/95": "1890/95",
            "c. 1890–95": "ок. 1890–95",
            "1890s": "1890-е",
            "500 B.C.–A.D. 200": "500 до н. э.–200 н. э.",
            "1888, published 1890": "1888, опубликовано: 1890",
            "n.d.": "без даты",
            "Chola period, about 12th century": "период Чола, примерно XII век",
            "1884–86, border added 1888–89": "1884–86, кайма добавлена: 1888–89",
            "1893/94 (original built)\n1972 (original demolished)": "1893/94 (оригинал построен)\n1972 (оригинал снесён)",
            "Ming dynasty (1368–1644), 15th century": "династия Мин (1368–1644), XV век",
            "1890, reworked later": "1890, reworked later",
        }
        self.assertEqual({k: glossary.translate_date(k) for k in cases}, cases)
        i18n.set_language("en")
        self.assertEqual(glossary.translate_date("19th century"), "19th century")


class PaperTests(unittest.TestCase):
    def test_prints_and_drawings_are_described_whole_or_not_at_all(self):
        from artwaita import glossary

        ru = glossary.load("ru")
        cases = {
            "Wood-block print in black ink on thin ivory Japanese paper":
                "Ксилография чёрной краской на тонкой японской бумаге цвета слоновой кости",
            "Etching with drypoint in black on ivory laid paper":
                "Офорт с сухой иглой чёрной краской на бумаге верже цвета слоновой кости",
            "Watercolor over graphite on cream wove paper": "Акварель поверх графита на кремовой веленевой бумаге",
            "Etching on heavy ivory laid paper": "Офорт на плотной бумаге верже цвета слоновой кости",
            "Etching on crinkled paper": None,
            "Etching in violet on paper": None,
        }
        self.assertEqual({k: ru.translate("medium", k) for k in cases}, cases)


if __name__ == "__main__":
    unittest.main()
