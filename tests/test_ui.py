"""Smoke test of the real window. Run under a display: xvfb-run -a python3 tests/test_ui.py"""

import dataclasses
import http.server
import os
import pathlib
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
import uuid
import urllib.error
from unittest import mock

os.environ.setdefault("GSK_RENDERER", "cairo")
# Whatever the app stores (settings, catalog, favorites, images) goes to a throwaway place, never to the user's home.
_HOME = tempfile.mkdtemp(prefix="artwaita-test-")
for _var, _dir in (("XDG_DATA_HOME", "data"), ("XDG_CONFIG_HOME", "config"), ("XDG_CACHE_HOME", "cache")):
    os.environ[_var] = os.path.join(_HOME, _dir)
os.environ["ARTWAITA_API_BASE"] = "http://127.0.0.1:9/api/v1"  # nothing listens there: the app starts offline
os.environ["ARTWAITA_SNAPSHOT_URL"] = "http://127.0.0.1:9/snapshot/manifest.json"  # the same for the snapshot
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

import artwaita.detail as detail_module  # noqa: E402
import artwaita.viewer as viewer_module  # noqa: E402
from artwaita import data, i18n, snapshot, sources  # noqa: E402
from artwaita.catalog import Catalog  # noqa: E402
from artwaita.detail import DetailPage  # noqa: E402
from artwaita.favorites import Favorites  # noqa: E402
from artwaita.images import ImageLoader  # noqa: E402
from artwaita.screen import ScreenSize  # noqa: E402
from artwaita.settings import Settings  # noqa: E402
from artwaita.sync import CatalogSync  # noqa: E402
from artwaita.viewer import CLICK_GUARD_MS, ZOOM_MAX, ZOOM_STEP, ArtworkViewer  # noqa: E402
from artwaita.window import ArtwaitaWindow  # noqa: E402

DATA_DIR = os.path.join(os.path.dirname(__file__), "..", "data")


def make_png(w=64, h=48) -> bytes:
    texture = Gdk.MemoryTexture.new(w, h, Gdk.MemoryFormat.R8G8B8, GLib.Bytes.new(b"\x70\x90\xc0" * (w * h)), w * 3)
    return texture.save_to_png_bytes().get_data()


class Handler(http.server.BaseHTTPRequestHandler):
    png = b""
    broken_ids: set = set()
    asked: list = []
    refuse_original = False  # answer 403 to a request for a picture at its own size
    fail_original_with = None  # answer with this status (429, 503...) to a request for a picture at its own size
    refuse_above = None  # answer 400 to a request for a picture wider than this
    cut_next = 0  # hang up half way through this many of the next answers (Content-Length promises the whole file)

    def do_GET(self):
        Handler.asked.append(self.path)
        if any(bad in self.path for bad in self.broken_ids):
            self.send_error(404)
            return
        if Handler.refuse_original and "/full/full/" in self.path:
            self.send_error(403)
            return
        if Handler.fail_original_with and "/full/full/" in self.path:
            self.send_error(Handler.fail_original_with)
            return
        if Handler.refuse_above is not None:
            wide = re.search(r"/full/(\d+),/", self.path)
            if wide and int(wide.group(1)) > Handler.refuse_above:
                self.send_error(400)
                return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(self.png)))
        self.end_headers()
        if Handler.cut_next > 0:
            Handler.cut_next -= 1
            self.wfile.write(self.png[: len(self.png) // 2])
            self.wfile.flush()
            self.close_connection = True
            return
        self.wfile.write(self.png)

    def log_message(self, *args):
        pass


def pump(seconds=0.0, until=None, timeout=10.0):
    ctx = GLib.MainContext.default()
    end = time.time() + (timeout if until else seconds)
    while time.time() < end:
        while ctx.iteration(False):
            pass
        if until and until():
            return True
        time.sleep(0.01)
    return until() if until else True


def any_size(test):
    """Run `test` as if the default museum served every width and the original."""

    def run(self):
        wide = dataclasses.replace(sources.SOURCES[sources.AIC], widths=sources.ANY_WIDTH, original=True)
        with mock.patch.dict(sources.SOURCES, {sources.AIC: wide}):
            test(self)

    run.__name__ = test.__name__
    return run


def unique_app_id():
    """An ID no other test has used: GTK keeps an application's D-Bus object until the object itself is freed."""
    return f"io.github.tamikhui.Test.t{uuid.uuid4().hex}"


class WindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Handler.png = make_png()
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        data.IIIF_BASE = f"http://127.0.0.1:{cls.server.server_address[1]}/iiif/2"
        # No test may reach a museum: the other museums' pictures come from the same local server.
        for name, folder in (("CMA_IMAGES", "cma"), ("MET_IMAGES", "met"), ("RIJKS_IMAGES", "rijks")):
            setattr(sources, name, f"http://127.0.0.1:{cls.server.server_address[1]}/{folder}")
        Adw.init()
        provider = Gtk.CssProvider()
        provider.load_from_path(os.path.join(DATA_DIR, "style.css"))
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        i18n.set_language("en")
        # The size of the screen the tests happen to run on must not change which pictures are asked for.
        for module in (viewer_module, detail_module):
            patcher = mock.patch.object(module, "screen_size", return_value=None)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.arts = data.load_catalog(os.path.join(DATA_DIR, "artworks.json"))
        self.db = Catalog()
        self.db.seed(os.path.join(DATA_DIR, "artworks.json"))
        self.favorites = Favorites(os.path.join(self.tmp.name, "fav.json"))
        self.settings = Settings(os.path.join(self.tmp.name, "settings.json"))
        self.loader = ImageLoader(os.path.join(self.tmp.name, "cache"))
        self.fetch = self._no_network
        self.sync = CatalogSync(self.db, interval_ms=0, retry_delays=(0.05,), fetch=lambda url: self.fetch(url))
        self.app = Adw.Application(
            application_id=unique_app_id(),
        )
        self.app.register(None)
        self.win = ArtwaitaWindow(self.app, self.db, self.favorites, self.loader, self.sync, self.settings)
        self.win.present()
        pump(0.3)

    def tearDown(self):
        self.win.destroy()
        self.sync.stop()
        self.loader.close()
        self.db.close()
        self.tmp.cleanup()

    @staticmethod
    def _no_network(url):
        raise AssertionError("the museum's API must not be used here")

    def card_for(self, grid, art_id):
        return next(c for c in grid._bound if c.art.id == art_id)

    def test_gallery_lists_everything_and_loads_images(self):
        self.assertEqual(self.win.model.count, 36)
        self.assertEqual(self.win.count_label.get_text(), "36 artworks")
        grid = self.win.gallery
        # The grid is virtual: cards exist for what is on the screen, not for every work.
        self.assertGreater(grid.card_count(), 0)
        self.assertLessEqual(grid.card_count(), 36)
        shown = lambda: [c for c in grid._bound if c.get_mapped()]  # noqa: E731
        self.assertGreater(len(shown()), 4)
        self.assertTrue(pump(until=lambda: all(c.image.state == "ready" for c in shown())))
        self.assertTrue(all(c.image.thumb.has_texture() for c in shown()))
        self.assertGreaterEqual(len(os.listdir(os.path.join(self.tmp.name, "cache"))), len(shown()))
        self.assertLess(len(shown()), grid.card_count())  # the grid keeps a few cards ready beyond the edges

    def test_a_card_asks_for_its_picture_only_while_it_can_be_seen(self):
        from artwaita.widgets import ArtworkCard

        events = []

        class Slow:
            def load(self, image_id, width, callback):
                events.append(("load", image_id))
                return lambda: events.append(("withdraw", image_id))

        card = ArtworkCard(self.favorites, Slow())
        card.bind(self.arts[0])
        self.assertEqual(events, [])  # not on the screen: nothing is asked for
        card._on_map()
        self.assertEqual(events, [("load", self.arts[0].image_id)])
        card._on_unmap()  # scrolled away before it arrived
        self.assertEqual(events[-1], ("withdraw", self.arts[0].image_id))
        card._on_map()  # and back again
        self.assertEqual([e[0] for e in events], ["load", "withdraw", "load"])
        card.bind(self.arts[1])  # recycled for another work: the old request is withdrawn
        self.assertEqual(events[-1], ("withdraw", self.arts[0].image_id))
        card.unbind()
        self.assertIsNone(card.art)

    def test_search_and_style_filter_and_empty_state(self):
        self.win.search_entry.set_text("monet")
        pump(0.5)
        expected = len(data.search(self.arts, "monet"))
        self.assertGreater(expected, 0)
        self.assertEqual(self.win.model.count, expected)
        self.assertEqual(self.win.count_label.get_text(), f"{expected} artworks")

        self.win.search_entry.set_text("zzzzzz")
        pump(0.5)
        self.assertEqual(self.win.gallery.get_visible_child_name(), "empty")
        self.assertEqual(self.win.gallery.status.get_title(), "No Results")

        self.win.gallery.clear_button.emit("clicked")
        pump(0.2)
        self.assertEqual(self.win.model.count, 36)
        self.assertEqual(self.win.search_entry.get_text(), "")

        self.win.style_dropdown.set_selected(1)  # most popular: Impressionism
        pump(0.2)
        self.assertEqual(self.win.model.count, 13)
        self.assertEqual(self.win.selected_style(), "Impressionism")

    def test_the_facts_of_a_work_are_in_the_language_of_the_interface(self):
        # arts[0] is The Bedroom: Oil on canvas / Post-Impressionism / Saint-Rémy-de-Provence
        i18n.set_language("ru")
        page = DetailPage(self.arts[0], self.favorites, self.loader)
        shown = {w.get_label() for w in _labels(page)}
        for text in ("Холст, масло", "Постимпрессионизм", "Сен-Реми-де-Прованс"):
            self.assertIn(text, shown)
        self.assertFalse({"Oil on canvas", "Post-Impressionism"} & shown)
        rows = [r for r in _rows(page) if r.get_tooltip_text()]
        self.assertEqual({r.get_tooltip_text() for r in rows}, {"Oil on canvas", "Post-Impressionism", "Saint-Rémy-de-Provence"})
        i18n.set_language("en")  # the museum's words, and no tooltip that says the same thing twice
        page = DetailPage(self.arts[0], self.favorites, self.loader)
        self.assertIn("Oil on canvas", {w.get_label() for w in _labels(page)})
        self.assertEqual([r for r in _rows(page) if r.get_tooltip_text()], [])

    def test_style_names_are_translated_but_the_filter_keeps_the_museums_name(self):
        i18n.set_language("ru")
        other = ArtwaitaWindow(self.app, self.db, self.favorites, self.loader, self.sync, self.settings)
        other.present()
        pump(0.3)
        try:
            self.assertEqual(other.style_model.get_string(1), "Импрессионизм")  # the most popular one
            other.style_dropdown.set_selected(1)
            pump(0.3)
            self.assertEqual(other.selected_style(), "Impressionism")
            self.assertEqual(other.model.count, 13)
            other.style_dropdown.set_selected(0)
            other.search_entry.set_text("холст")  # a search in Russian finds what the catalog calls "canvas"
            pump(0.4)
            self.assertGreater(other.model.count, 0)
            self.assertLess(other.model.count, 36)
        finally:
            other.destroy()

    def test_favorites_flow(self):
        self.assertEqual(self.win.favorites_grid.get_visible_child_name(), "empty")
        self.assertEqual(self.win.favorites_grid.status.get_title(), "No Favorites Yet")
        card = self.card_for(self.win.gallery, self.arts[3].id)
        card.star.set_active(True)
        pump(0.3)
        self.assertEqual(self.favorites.ids(), [card.art.id])
        self.assertEqual(self.win.favorites_grid.card_count() > 0, True)
        self.assertEqual(self.win.favorites_store.get_n_items(), 1)
        self.assertEqual(self.win.favorites_page.get_badge_number(), 1)
        self.assertEqual(card.star.get_icon_name(), "starred-symbolic")

        # Un-starring from the Favorites view updates the gallery star too.
        next(iter(self.win.favorites_grid._bound)).star.set_active(False)
        pump(0.3)
        self.assertEqual(self.favorites.ids(), [])
        self.assertFalse(self.card_for(self.win.gallery, self.arts[3].id).star.get_active())
        self.assertEqual(self.win.favorites_page.get_badge_number(), 0)

    def test_detail_page_navigation_save_and_favorite_sync(self):
        pump(0.2)
        self.win.gallery.view.emit("activate", 0)
        self.win.gallery.view.emit("activate", 0)  # a second "open" must be ignored
        self.assertEqual(self.win.nav.get_navigation_stack().get_n_items(), 2)
        pump(0.3)
        page = self.win.nav.get_visible_page()
        self.assertIsInstance(page, DetailPage)
        self.assertEqual(page.get_title(), page.art.title)
        self.assertTrue(pump(until=lambda: page.image.state == "ready"))

        page.star.set_active(True)
        self.assertTrue(self.favorites.is_favorite(page.art.id))

        dest = Gio.File.new_for_path(os.path.join(self.tmp.name, "saved.jpg"))
        page.save_to(dest)
        self.assertFalse(page.save_button.get_sensitive())
        self.assertTrue(pump(until=lambda: page.save_button.get_sensitive()))
        self.assertGreater(os.path.getsize(dest.get_path()), 0)
        self.assertEqual(page.save_button.get_label(), "Save Image…")

        self.win.nav.pop()
        pump(0.5)
        self.assertFalse(page._follower.active)  # unsubscribed from favorites

    def test_failed_image_shows_error_state_and_save_error(self):
        art = self.arts[0]
        pump(until=lambda: any(c.art.id == art.id for c in self.win.gallery._bound))
        card = self.card_for(self.win.gallery, art.id)
        self.assertTrue(pump(until=lambda: card.image.state in ("ready", "failed")))
        Handler.broken_ids = {art.image_id}
        try:
            # a fresh start for this image: nothing in memory, nothing on disk
            self.loader._memory.clear()
            cache = os.path.join(self.tmp.name, "cache")
            for name in os.listdir(cache) if os.path.isdir(cache) else []:
                os.remove(os.path.join(cache, name))
            card.bind(art)
            self.assertTrue(pump(until=lambda: card.image.state == "failed"))
            self.assertFalse(card.image.thumb.has_texture())

            page = DetailPage(art, self.favorites, self.loader)
            self.win.nav.push(page)
            pump(0.2)
            page.save_to(Gio.File.new_for_path(os.path.join(self.tmp.name, "nope.jpg")))
            self.assertTrue(pump(until=lambda: page.save_button.get_sensitive()))
            self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "nope.jpg")))
        finally:
            Handler.broken_ids = set()

    @any_size
    def test_save_asks_for_the_picture_at_its_own_size(self):
        page = DetailPage(self.arts[0], self.favorites, self.loader)
        self.win.nav.push(page)
        pump(0.2)
        Handler.asked.clear()
        dest = os.path.join(self.tmp.name, "original.jpg")
        page.save_to(Gio.File.new_for_path(dest))
        self.assertTrue(pump(until=lambda: page.save_button.get_sensitive()))
        self.assertGreater(os.path.getsize(dest), 0)
        self.assertEqual(len(Handler.asked), 1)
        self.assertIn(f"/{page.art.image_id}/full/full/0/default.jpg", Handler.asked[0])

    @any_size
    def test_a_busy_server_is_an_error_not_a_quietly_smaller_picture(self):
        page = DetailPage(self.arts[0], self.favorites, self.loader)
        self.win.nav.push(page)
        pump(0.2)
        for status in (429, 503):
            with self.subTest(status=status):
                Handler.asked.clear()
                Handler.fail_original_with = status
                dest = os.path.join(self.tmp.name, f"busy-{status}.jpg")
                try:
                    with mock.patch.object(page, "_toast") as toast:
                        page.save_to(Gio.File.new_for_path(dest))
                        self.assertTrue(pump(until=lambda: toast.called))
                finally:
                    Handler.fail_original_with = None
                self.assertFalse(os.path.exists(dest))  # nothing was saved at the lower size and called "Saved"
                self.assertEqual(len(Handler.asked), 1)  # and the smaller one was not even asked for
                self.assertIn("connection", toast.call_args.args[0])
                self.assertTrue(pump(until=lambda: page.save_button.get_sensitive()))

    def test_a_place_that_cannot_be_written_is_not_blamed_on_the_connection(self):
        page = DetailPage(self.arts[0], self.favorites, self.loader)
        self.win.nav.push(page)
        pump(0.2)
        dest = Gio.File.new_for_path(os.path.join(self.tmp.name, "no-such-folder", "x.jpg"))
        with mock.patch.object(page, "_toast") as toast:
            page.save_to(dest)
            self.assertTrue(pump(until=lambda: toast.called))
        message = toast.call_args.args[0]
        self.assertIn("enough space", message)
        self.assertNotIn("connection", message)

    def test_the_result_of_a_save_is_told_even_if_the_page_was_left(self):
        # A save takes a while; the person may go back to the gallery. The page then has no window of its own,
        # and the answer (success or failure) used to be dropped without a word.
        page = DetailPage(self.arts[0], self.favorites, self.loader)  # never pushed: get_root() is None
        self.assertIsNone(page.get_root())
        dest = Gio.File.new_for_path(os.path.join(self.tmp.name, "left.jpg"))
        for error in (None, "connection lost"):
            with self.subTest(error=error), mock.patch.object(self.win, "add_toast") as add_toast:
                page._saved(dest, error, self.win)
                self.assertTrue(add_toast.called)

    def test_saving_a_work_of_the_aic_asks_for_the_recommended_size_only(self):
        page = DetailPage(self.arts[0], self.favorites, self.loader)
        self.win.nav.push(page)
        pump(0.2)
        Handler.asked.clear()
        dest = os.path.join(self.tmp.name, "aic.jpg")
        page.save_to(Gio.File.new_for_path(dest))
        self.assertTrue(pump(until=lambda: page.save_button.get_sensitive()))
        self.assertEqual(len(Handler.asked), 1)
        self.assertIn(f"/full/{data.FULLSCREEN_WIDTH},/", Handler.asked[0])

    @any_size  # the machinery for museums that serve larger pictures than the AIC is asked for
    def test_save_falls_back_to_the_large_size_when_the_original_is_refused(self):
        page = DetailPage(self.arts[0], self.favorites, self.loader)
        self.win.nav.push(page)
        pump(0.2)
        Handler.asked.clear()
        Handler.refuse_original = True
        try:
            dest = os.path.join(self.tmp.name, "fallback.jpg")
            page.save_to(Gio.File.new_for_path(dest))
            self.assertTrue(pump(until=lambda: page.save_button.get_sensitive()))
        finally:
            Handler.refuse_original = False
        self.assertGreater(os.path.getsize(dest), 0)  # saved, with no error
        self.assertEqual(len(Handler.asked), 2)
        self.assertIn("/full/full/", Handler.asked[0])
        self.assertIn(f"/full/{data.SAVE_WIDTH},/", Handler.asked[1])

    def test_a_work_that_may_be_protected_cannot_be_saved_even_by_the_code(self):
        art = data.Artwork(id=9, title="Guarded", artist="", year="", medium="", style="", origin="",
                           image_id="g2", alt="", ratio=1.0, public_domain=False)  # fmt: skip
        page = DetailPage(art, self.favorites, self.loader)
        self.win.nav.push(page)
        pump(0.2)
        Handler.asked.clear()
        dest = os.path.join(self.tmp.name, "guarded.jpg")
        page.save_to(Gio.File.new_for_path(dest))
        pump(0.3)
        self.assertFalse(page.saving)
        self.assertFalse(os.path.exists(dest))
        self.assertFalse(any("/full/full/" in path or f"/full/{data.SAVE_WIDTH}," in path for path in Handler.asked))

    def _open_detail(self):
        self.win.gallery.view.emit("activate", 0)
        pump(0.3)
        page = self.win.nav.get_visible_page()
        self.assertIsInstance(page, DetailPage)
        self.assertTrue(pump(until=lambda: page.image.state == "ready"))
        return page

    def test_fullscreen_viewer_opens_loads_and_closes(self):
        page = self._open_detail()
        self.assertIsNone(page._viewer)

        page.fullscreen_button.emit("clicked")
        page.fullscreen_button.emit("clicked")  # a second request must not open a second window
        viewer = page._viewer
        self.assertIsInstance(viewer, ArtworkViewer)
        self.assertTrue(pump(until=lambda: viewer._full_done))
        self.assertIsNotNone(viewer.picture.get_paintable())
        self.assertFalse(viewer.error_icon.get_visible())
        self.assertEqual(viewer.get_title(), page.art.title)
        self.assertTrue(viewer.has_css_class("artwork-viewer"))

        # Nothing but the picture: no bar, no title, no buttons. (A small sign appears only when the
        # larger picture takes a noticeable time to arrive; it is not visible here.)
        for gone in ("controls", "close_button", "spinner"):
            self.assertFalse(hasattr(viewer, gone), gone)
        self.assertFalse(viewer.busy_hint.get_visible())

        # Large textures are not kept in memory; the detail-size one still is.
        self.assertNotIn((page.art.image_id, data.FULLSCREEN_WIDTH), self.loader._memory)
        self.assertIn((page.art.image_id, data.VIEW_WIDTH), self.loader._memory)

        # A click right after opening (the tail of a double click) is ignored.
        viewer._on_clicked(None, 1, 0, 0)
        pump(0.2)
        self.assertIs(page._viewer, viewer)

        # A later click on the picture leaves full screen.
        viewer._opened_at -= (CLICK_GUARD_MS + 100) * 1000
        viewer._on_clicked(None, 1, 0, 0)
        pump(0.3)
        self.assertIsNone(page._viewer)
        # And it can be opened again afterwards.
        page.open_fullscreen()
        self.assertIsNotNone(page._viewer)
        self.assertTrue(pump(until=lambda: page._viewer._full_done))
        page._viewer.close()
        pump(0.2)
        self.assertIsNone(page._viewer)

    def test_fullscreen_viewer_hides_cursor_when_idle(self):
        from artwaita.viewer import CURSOR_JITTER_PX

        def cursor(viewer):
            return viewer.picture.get_cursor().get_name()

        page = self._open_detail()
        page.open_fullscreen()
        viewer = page._viewer
        self.assertEqual(cursor(viewer), "zoom-out")
        self.assertNotEqual(viewer._hide_id, 0)  # the timer runs from the start

        viewer._on_hide_timeout()  # what the timer does when it fires
        self.assertEqual(cursor(viewer), "none")
        self.assertEqual(viewer._hide_id, 0)

        viewer._on_motion(None, 100.0, 100.0)  # the first event only tells where the pointer is
        self.assertEqual(cursor(viewer), "none")
        viewer._on_motion(None, 100.0 + CURSOR_JITTER_PX - 1, 100.0)  # a shake smaller than the threshold
        self.assertEqual(cursor(viewer), "none")
        viewer._on_motion(None, 100.0, 100.0 + CURSOR_JITTER_PX - 1)  # shakes do not add up either
        self.assertEqual(cursor(viewer), "none")

        viewer._on_motion(None, 100.0 + CURSOR_JITTER_PX, 100.0)  # a real movement brings the cursor back...
        self.assertEqual(cursor(viewer), "zoom-out")
        self.assertNotEqual(viewer._hide_id, 0)  # ...and restarts the timer

        viewer._on_hide_timeout()
        viewer._on_motion(None, 103.0, 102.0)  # shaking around the resting place
        viewer._on_motion(None, 107.0, 98.0)
        self.assertEqual(cursor(viewer), "none")
        viewer._on_motion(None, 140.0, 90.0)
        self.assertEqual(cursor(viewer), "zoom-out")

        viewer.close()
        pump(0.3)
        self.assertEqual(viewer._hide_id, 0)  # timer cancelled on leaving
        self.assertIsNone(page._viewer)

    def test_fullscreen_viewer_hides_cursor_at_once_on_key(self):
        page = self._open_detail()
        page.open_fullscreen()
        viewer = page._viewer
        viewer._on_motion(None, 50.0, 50.0)
        viewer._on_motion(None, 90.0, 50.0)
        self.assertEqual(viewer.picture.get_cursor().get_name(), "zoom-out")
        self.assertFalse(viewer._on_key_pressed(None, Gdk.KEY_a, 0, 0))
        self.assertEqual(viewer.picture.get_cursor().get_name(), "none")
        self.assertEqual(viewer._hide_id, 0)  # nothing left to wait for
        viewer._on_motion(None, 92.0, 51.0)  # the pointer did not really move
        self.assertEqual(viewer.picture.get_cursor().get_name(), "none")
        viewer._on_motion(None, 150.0, 51.0)
        self.assertEqual(viewer.picture.get_cursor().get_name(), "zoom-out")
        viewer.close()
        pump(0.3)

    def test_fullscreen_viewer_cursor_hides_by_itself(self):
        from artwaita.viewer import CURSOR_FIRST_HIDE_MS, CURSOR_HIDE_MS

        self.assertLess(CURSOR_FIRST_HIDE_MS, CURSOR_HIDE_MS)
        page = self._open_detail()
        started = time.time()
        page.open_fullscreen()
        viewer = page._viewer
        self.assertTrue(pump(until=lambda: viewer.picture.get_cursor().get_name() == "none",
                             timeout=CURSOR_HIDE_MS / 1000 + 3))
        # The first hide comes after the short delay, not after the long one.
        self.assertGreaterEqual(time.time() - started, CURSOR_FIRST_HIDE_MS / 1000 - 0.05)
        self.assertLess(time.time() - started, CURSOR_HIDE_MS / 1000 + 0.5)
        viewer.close()
        pump(0.3)

    def test_fullscreen_viewer_keys(self):
        page = self._open_detail()
        page.open_fullscreen()
        viewer = page._viewer
        self.assertFalse(viewer._on_key_pressed(None, Gdk.KEY_a, 0, 0))
        self.assertIsNotNone(page._viewer)
        self.assertTrue(viewer._on_key_pressed(None, Gdk.KEY_Escape, 0, 0))
        pump(0.3)
        self.assertIsNone(page._viewer)
        page.open_fullscreen()
        self.assertTrue(page._viewer._on_key_pressed(None, Gdk.KEY_F11, 0, 0))
        pump(0.3)
        self.assertIsNone(page._viewer)

    def test_fullscreen_viewer_keeps_preview_when_big_image_fails(self):
        page = self._open_detail()
        calls = []
        real = self.loader.load

        def load(image_id, width, callback):
            if width == data.FULLSCREEN_WIDTH:
                calls.append(width)
                callback(None)  # simulate a failed download of the large version
            else:
                real(image_id, width, callback)

        self.loader.load = load
        page.open_fullscreen()
        viewer = page._viewer
        self.assertEqual(calls, [data.FULLSCREEN_WIDTH])
        self.assertTrue(pump(until=lambda: viewer._preview_done))
        self.assertIsNotNone(viewer.picture.get_paintable())  # the preview stays
        self.assertFalse(viewer.error_icon.get_visible())
        viewer.close()
        pump(0.2)

    @any_size  # the machinery for museums that serve larger pictures than the AIC is asked for
    def test_fullscreen_viewer_asks_for_more_on_a_big_screen_and_falls_back(self):
        page = self._open_detail()
        page.art = dataclasses.replace(page.art, ratio=1.5)  # 2160 px of picture fit a 2560×1440 screen
        asked = []
        real = self.loader.load

        def load(image_id, width, callback):
            asked.append(width)
            if width == 2400:
                callback(None)  # the museum refuses the larger picture
                return None
            return real(image_id, width, callback)

        self.loader.load = load
        with mock.patch.object(viewer_module, "screen_size", return_value=ScreenSize(2560, 1440, 1.0)):
            page.open_fullscreen()
        viewer = page._viewer
        self.assertEqual(asked, [data.VIEW_WIDTH, 2400, data.FULLSCREEN_WIDTH])  # and then the standard one
        self.assertTrue(pump(until=lambda: viewer._full_done))
        self.assertIsNotNone(viewer.picture.get_paintable())
        self.assertFalse(viewer.error_icon.get_visible())
        self.assertFalse(viewer.busy_hint.get_visible())
        viewer.close()
        pump(0.2)

    def test_the_busy_sign_shows_only_while_a_large_picture_is_awaited(self):
        page = self._open_detail()
        waiting = []
        real = self.loader.load

        def load(image_id, width, callback):
            if width == data.FULLSCREEN_WIDTH:
                waiting.append(callback)  # the large picture is slow: it has not come yet
                return None
            return real(image_id, width, callback)

        self.loader.load = load
        page.open_fullscreen()
        viewer = page._viewer
        self.assertFalse(viewer.busy_hint.get_visible())  # not at once
        self.assertTrue(pump(until=lambda: viewer.busy_hint.get_visible(), timeout=3))
        waiting[0](None)  # it fails in the end: the preview stays, and the sign goes
        self.assertTrue(viewer._full_done)
        self.assertFalse(viewer.busy_hint.get_visible())
        self.assertIsNotNone(viewer.picture.get_paintable())
        viewer.close()
        pump(0.2)

    def test_fullscreen_viewer_shows_error_when_nothing_loads(self):
        Handler.broken_ids = {self.arts[0].image_id}
        try:
            self.loader._memory.clear()
            cache = os.path.join(self.tmp.name, "cache")
            for name in os.listdir(cache) if os.path.isdir(cache) else []:
                os.remove(os.path.join(cache, name))
            page = DetailPage(self.arts[0], self.favorites, self.loader)
            self.win.nav.push(page)
            pump(0.2)
            page.open_fullscreen()
            viewer = page._viewer
            self.assertTrue(pump(until=lambda: viewer._preview_done and viewer._full_done))
            self.assertIsNone(viewer.picture.get_paintable())
            self.assertTrue(viewer.error_icon.get_visible())
            viewer.close()
            pump(0.2)
        finally:
            Handler.broken_ids = set()

    def test_grid_thumbnails_show_whole_picture_in_even_cells(self):
        from artwaita.widgets import CARD_THUMB_PADDING, CARD_THUMB_SIZE

        self.assertTrue(pump(until=lambda: all(c.image.state == "ready" for c in self.win.gallery._bound if c.get_mapped())))
        pump(0.3)
        # GridView also prepares a few cards just outside the view; they have no size yet.
        cards = [c for c in self.win.gallery._bound if c.image.thumb.get_height() > 0]
        self.assertGreater(len(cards), 4)
        # Constant height for every card, whatever the picture's proportions.
        self.assertEqual({c.image.thumb.get_height() for c in cards}, {CARD_THUMB_SIZE[1]})
        self.assertGreaterEqual(min(c.image.thumb.get_width() for c in cards), CARD_THUMB_SIZE[0])

        thumb = cards[0].image.thumb
        w, h = thumb.get_width(), thumb.get_height()
        pad = CARD_THUMB_PADDING
        # Tall, wide and square pictures all stay uncropped and inside the padding.
        for tw, th in ((520, 1000), (1000, 500), (600, 600)):
            x, y, dw, dh = thumb.picture_rect(w, h, tw, th)
            self.assertAlmostEqual(dw / dh, tw / th, places=3)  # same proportions: nothing cropped
            self.assertGreaterEqual(x, pad - 1e-6)
            self.assertGreaterEqual(y, pad - 1e-6)
            self.assertLessEqual(x + dw, w - pad + 1e-6)
            self.assertLessEqual(y + dh, h - pad + 1e-6)
            self.assertAlmostEqual(x + dw / 2, w / 2)  # centred
            self.assertAlmostEqual(y + dh / 2, h / 2)

        # The detail page is unchanged: no padding, height follows the picture.
        page = self._open_detail()
        self.assertEqual(page.image.thumb._padding, 0)
        self.assertFalse(page.image.thumb._fixed)

    def _resize_to(self, width: int, height: int, reached) -> bool:
        """Ask for a size until the window has it. Under Xvfb, with no window manager, a single request for a window
        that is already on the screen is sometimes not acted on; asking again every half second is what a person
        dragging the edge does, and it does not depend on how quick the display server is."""
        for _attempt in range(20):
            self.win.set_default_size(width, height)
            if pump(until=reached, timeout=0.5):
                return True
        return False

    def test_narrow_window_has_bottom_switcher(self):
        # A wide window keeps the switcher in the header bar...
        self.assertTrue(self._resize_to(1040, 700, lambda: self.win.get_width() >= 1000))
        self.assertFalse(self.win.switcher_bar.get_reveal())
        self.assertTrue(self.win.switcher.get_visible())
        # ...a phone-sized one moves it to the bottom.
        self.assertTrue(self._resize_to(400, 700, lambda: self.win.get_width() <= 450))
        self.assertTrue(pump(until=lambda: self.win.switcher_bar.get_reveal()))
        self.assertFalse(self.win.switcher.get_visible())

    def test_detail_buttons_wrap_on_a_phone(self):
        # Russian labels are the longest: the two buttons must still fit a 360 px screen, one under the other.
        i18n.set_language("ru")
        page = self._open_detail()
        minimum, natural, _min_baseline, _nat_baseline = page.buttons.measure(Gtk.Orientation.HORIZONTAL, -1)
        self.assertLess(minimum, natural)  # it can be narrower than the two buttons side by side
        self.assertLessEqual(minimum, 360 - 2 * 12)  # the page margins are 12 px
        # A work that cannot be saved leaves no empty place beside the other button.
        self.assertTrue(page.save_button.get_parent().get_visible())

    def _open_viewer(self):
        page = self._open_detail()
        page.open_fullscreen()
        viewer = page._viewer
        self.assertTrue(pump(until=lambda: viewer._full_done))
        self.assertTrue(pump(until=lambda: viewer._fit_size() is not None))
        pump(0.3)  # let it be laid out
        return page, viewer

    def test_viewer_zoom(self):
        page, viewer = self._open_viewer()
        self.assertEqual(viewer.zoom, 1.0)
        view_w, view_h = viewer.scroller.get_width(), viewer.scroller.get_height()
        hadj, vadj = viewer.scroller.get_hadjustment(), viewer.scroller.get_vadjustment()
        self.assertLessEqual(hadj.get_upper(), view_w + 1)  # fits: nothing to scroll
        fit_w, fit_h = viewer._fit_size()

        # Enlarging around the centre keeps the centre in place.
        self.assertTrue(viewer.set_zoom(3.0))
        self.assertTrue(pump(until=lambda: abs(hadj.get_upper() - max(round(fit_w * 3), view_w)) <= 2))
        self.assertTrue(pump(until=lambda: abs(vadj.get_upper() - max(round(fit_h * 3), view_h)) <= 2))
        self.assertEqual(viewer.zoom, 3.0)
        self.assertAlmostEqual(hadj.get_value(), (hadj.get_upper() - hadj.get_page_size()) / 2, delta=3)
        self.assertAlmostEqual(vadj.get_value(), (vadj.get_upper() - vadj.get_page_size()) / 2, delta=3)

        # The limits.
        viewer.set_zoom(100)
        self.assertEqual(viewer.zoom, ZOOM_MAX)
        viewer.set_zoom(0.2)
        self.assertEqual(viewer.zoom, 1.0)
        pump(0.2)

        # Enlarging around a corner keeps that corner in place.
        viewer.set_zoom(2.0, focus=(view_w, view_h))
        self.assertTrue(pump(until=lambda: abs(hadj.get_upper() - max(round(fit_w * 2), view_w)) <= 2))
        self.assertTrue(pump(until=lambda: hadj.get_value() >= hadj.get_upper() - hadj.get_page_size() - 2))
        self.assertAlmostEqual(vadj.get_value(), vadj.get_upper() - vadj.get_page_size(), delta=2)

        viewer.close()
        pump(0.2)

    def test_viewer_zoom_keys(self):
        page, viewer = self._open_viewer()
        self.assertTrue(viewer._on_key_pressed(None, Gdk.KEY_plus, 0, 0))
        self.assertAlmostEqual(viewer.zoom, ZOOM_STEP)
        self.assertTrue(viewer._on_key_pressed(None, Gdk.KEY_plus, 0, 0))
        self.assertAlmostEqual(viewer.zoom, ZOOM_STEP**2)
        self.assertTrue(viewer._on_key_pressed(None, Gdk.KEY_minus, 0, 0))
        self.assertAlmostEqual(viewer.zoom, ZOOM_STEP)
        self.assertTrue(viewer._on_key_pressed(None, Gdk.KEY_minus, 0, 0))
        self.assertEqual(viewer.zoom, 1.0)  # no rounding dust: the picture is back to "fits"
        viewer.zoom_by(2.0)
        self.assertTrue(viewer._on_key_pressed(None, Gdk.KEY_0, 0, 0))
        self.assertEqual(viewer.zoom, 1.0)
        self.assertFalse(viewer._on_key_pressed(None, Gdk.KEY_a, 0, 0))  # other keys are not taken
        viewer.close()
        pump(0.2)

    def test_viewer_pinch_zooms_and_follows_the_fingers(self):
        page, viewer = self._open_viewer()
        view_w, view_h = viewer.scroller.get_width(), viewer.scroller.get_height()
        hadj = viewer.scroller.get_hadjustment()

        class Fingers:  # stands in for a Gtk.GestureZoom
            center = (view_w / 2, view_h / 2)
            state = None

            def get_bounding_box_center(self):
                return True, *self.center

            def set_state(self, state):
                self.state = state

        fingers = Fingers()
        viewer._on_pinch_begin(fingers, None)
        self.assertEqual(fingers.state, Gtk.EventSequenceState.CLAIMED)
        viewer._on_pinch(fingers, 2.0)
        self.assertEqual(viewer.zoom, 2.0)
        self.assertTrue(pump(until=lambda: hadj.get_upper() > view_w * 1.5))
        centred = hadj.get_value()

        fingers.center = (view_w / 2 + 100, view_h / 2)  # the fingers move to the right: the picture goes with them
        viewer._on_pinch(fingers, 2.01)
        self.assertTrue(pump(until=lambda: hadj.get_value() < centred - 50))

        # A new pinch continues from the current size.
        viewer._on_pinch_begin(fingers, None)
        viewer._on_pinch(fingers, 0.5)
        self.assertAlmostEqual(viewer.zoom, 1.0, delta=0.05)
        viewer.close()
        pump(0.2)

    def test_viewer_tap_after_zoom_and_drag(self):
        page, viewer = self._open_viewer()
        viewer._opened_at -= (CLICK_GUARD_MS + 100) * 1000
        hadj = viewer.scroller.get_hadjustment()

        # A tap on an enlarged picture first brings it back to fit; the next one leaves.
        viewer.set_zoom(2.0)
        pump(0.2)
        viewer._on_clicked(None, 1, 0, 0)
        pump(0.2)
        self.assertEqual(viewer.zoom, 1.0)
        self.assertIs(page._viewer, viewer)

        # The end of a pinch is not a tap.
        viewer._pinched_at = GLib.get_monotonic_time()
        viewer._on_clicked(None, 1, 0, 0)
        pump(0.2)
        self.assertIs(page._viewer, viewer)
        viewer._pinched_at = 0

        # Neither is the end of a mouse drag, and a drag moves an enlarged picture.
        viewer.set_zoom(3.0)
        self.assertTrue(pump(until=lambda: hadj.get_upper() > hadj.get_page_size() + 200))
        start = hadj.get_value()

        class Mouse:  # stands in for a Gtk.GestureDrag
            def get_device(self):
                return None

        mouse = Mouse()
        viewer._on_drag_begin(mouse, 0, 0)
        viewer._on_drag_update(mouse, 2, 1)  # a small shake is still a click
        self.assertFalse(viewer._moved)
        self.assertEqual(hadj.get_value(), start)
        viewer._on_drag_update(mouse, -120, 0)
        self.assertTrue(viewer._moved)
        self.assertAlmostEqual(hadj.get_value(), start + 120, delta=2)
        viewer._on_clicked(None, 1, 0, 0)
        pump(0.2)
        self.assertIs(page._viewer, viewer)
        self.assertEqual(viewer.zoom, 3.0)

        # The next press is a new click again.
        viewer._on_drag_begin(mouse, 0, 0)
        self.assertFalse(viewer._moved)
        viewer._on_clicked(None, 1, 0, 0)  # back to fit
        pump(0.2)
        viewer._on_clicked(None, 1, 0, 0)  # and out
        pump(0.3)
        self.assertIsNone(page._viewer)

    def test_icons_exist(self):
        theme = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
        for name in ("image-x-generic-symbolic", "starred-symbolic", "non-starred-symbolic",
                     "system-search-symbolic", "open-menu-symbolic", "image-missing-symbolic",
                     "view-fullscreen-symbolic"):
            self.assertTrue(theme.has_icon(name), name)

    # ---- a collection that is downloaded in the background -----------------------------------------

    def test_a_huge_collection_costs_only_the_cards_on_the_screen(self):
        self.db.upsert([
            data.Artwork(id=1_000_000 + i, title=f"Work {i}", artist="A", year="", medium="", style="", origin="",
                         image_id=f"img-{i}", alt="", ratio=1.0)
            for i in range(130_000)
        ])  # fmt: skip
        self.win.model.catch_up()
        self.win._update_count()
        self.assertEqual(self.win.count_label.get_text(), "130,036 artworks")
        pump(0.5)
        self.assertLess(self.win.gallery.card_count(), 250)  # a few dozen cards, for 130,036 works
        # Far down the list the grid still holds just a handful of cards, showing the works of that place.
        adjustment = self.win.gallery.scroller.get_vadjustment()
        adjustment.set_value(adjustment.get_upper())
        self.assertTrue(pump(until=lambda: any(c.art.id > 1_100_000 for c in self.win.gallery._bound)))
        self.assertLess(self.win.gallery.card_count(), 250)  # a few dozen cards, for 130,036 works
        self.assertLessEqual(len(self.win.model._blocks), 12)  # and only a few blocks of the list are in memory

    def test_the_download_is_shown_and_works_appear_as_they_arrive(self):
        def page(n):
            ids = range(5000 + (n - 1) * 100, 5000 + min(n * 100, 150))
            return {
                "pagination": {"total": 150, "total_pages": 2},
                "data": [
                    {"id": i, "title": f"Arrival {i}", "artist_display": None, "image_id": f"new-{i}", "is_public_domain": True}
                    for i in ids
                ],
            }

        def museum(url):
            if "ids=" in url:  # the check of works the list did not mention: the museum knows the shipped ones
                return {"data": self.museum_records(url)}
            return page(int(url.split("page=")[1].split("&")[0]))

        self.fetch = museum
        self.sync.start()
        self.assertTrue(self.win.sync_row.get_visible())
        self.assertIn("Downloading the collection…", self.win.sync_label.get_text())
        self.assertTrue(self.win.sync_spinner.get_visible())
        self.assertTrue(pump(until=lambda: not self.sync.active))
        self.assertEqual(self.win.model.count, 186)
        self.assertEqual(self.win.count_label.get_text(), "186 artworks")
        self.assertFalse(self.win.sync_row.get_visible())  # nothing to say when all is well
        # The new works can be searched at once.
        self.win.search_entry.set_text("arrival 5149")
        pump(0.4)
        self.assertEqual(self.win.model.count, 1)

    def museum_records(self, url, withdrawn=()):
        """The museum's answer to a request by id: the works shipped with the app, minus the withdrawn ones."""
        asked = [int(i) for i in url.split("ids=")[1].split("&")[0].split(",")]
        known = {a.id: a for a in self.arts if a.id not in withdrawn}
        return [
            {"id": i, "title": known[i].title, "artist_display": None, "image_id": known[i].image_id, "is_public_domain": True}
            for i in asked
            if i in known
        ]

    def test_works_the_museum_withdrew_leave_the_grid(self):
        gone = self.arts[0]

        def museum(url):
            if "ids=" in url:
                return {"data": self.museum_records(url, withdrawn={gone.id})}
            work = {"id": 5000, "title": "Arrival", "artist_display": None, "image_id": "new-5000", "is_public_domain": True}
            return {"pagination": {"total": 1, "total_pages": 1}, "data": [work]}

        self.fetch = museum
        self.assertEqual(self.win.count_label.get_text(), "36 artworks")
        self.sync.start()
        self.assertTrue(pump(until=lambda: not self.sync.active))
        self.assertEqual(self.sync.state, "idle")
        self.assertTrue(pump(until=lambda: self.win.count_label.get_text() == "36 artworks" and self.db.get(gone.id) is None))
        shown = [self.win.model.get_item(i).art.id for i in range(self.win.model.count)]
        self.assertNotIn(gone.id, shown)  # one went, one arrived
        self.assertIn(5000, shown)
        self.assertEqual(len(shown), 36)
        self.assertFalse(self.win.sync_row.get_visible())

    def test_the_first_start_fills_the_gallery_from_a_snapshot_and_shows_the_progress(self):
        works = [data.Artwork(900_000 + i, f"Snap {i}", "A", "1900", "Oil", "Cubism", "France", f"snap-{i}", "", 1.0)
                 for i in range(1200)]  # fmt: skip
        out = os.path.join(self.tmp.name, "snap")
        manifest = snapshot.write(works, out, "2026-01-01T00:00:00Z")

        def host(url, work_dir):  # what the download would give
            os.makedirs(work_dir, exist_ok=True)
            path = os.path.join(work_dir, "snapshot-1.part")
            shutil.copy(os.path.join(out, manifest["file"]), path)
            return path, snapshot.check_manifest(manifest)

        def museum(url):  # nothing has changed since the snapshot; the shipped works are still the museum's
            if "ids=" in url:
                return {"data": self.museum_records(url)}
            work = {"id": 900_000, "title": "Snap 0", "artist_display": "A", "date_display": "1900", "medium_display": "Oil",
                    "style_title": "Cubism", "place_of_origin": "France", "image_id": "snap-0", "is_public_domain": True,
                    "updated_at": ""}  # fmt: skip
            return {"pagination": {"total": 1, "total_pages": 1}, "data": [work]}

        self.fetch = museum
        # The window was built with a sync that has no snapshot; this one test gives it one.
        self.sync._snapshot_url, self.sync._load_snapshot = "https://example.test/manifest.json", host
        self.sync._work_dir = os.path.join(self.tmp.name, "work")
        texts = []
        self.sync.connect("state-changed", lambda *_: texts.append(self.win.sync_label.get_text()))
        self.sync.start()
        self.assertTrue(self.win.sync_row.get_visible())
        self.assertTrue(pump(until=lambda: not self.sync.active))
        self.assertEqual(self.sync.state, "idle")
        self.assertEqual(self.win.model.count, 36 + 1200)
        self.assertIn("1,236", self.win.count_label.get_text())
        self.assertTrue(any("Downloading the collection…" in t for t in texts))
        self.assertTrue(any("%" in t for t in texts), texts[:5])  # the reading shows how far it is
        self.assertFalse(self.win.sync_row.get_visible())

    def test_the_application_never_lets_the_sync_remove_a_favorite(self):
        from artwaita.main import ArtwaitaApplication

        self.favorites.set_favorite(self.arts[0].id, True)
        app = ArtwaitaApplication(settings=self.settings, catalog=self.db, favorites=self.favorites, loader=self.loader)
        app._make_services()  # what do_startup does
        try:
            self.assertEqual(list(app.sync._protected()), [self.arts[0].id])
        finally:
            app.sync.stop()

    def test_the_application_makes_nothing_heavy_until_it_starts(self):
        # A second launch builds the application object, asks the first instance to show its window, and leaves.
        from unittest import mock

        from artwaita import main

        with mock.patch.object(main, "Catalog") as catalog, mock.patch.object(main, "ImageLoader") as loader:
            app = main.ArtwaitaApplication(settings=self.settings, favorites=self.favorites, sync=self.sync)
            catalog.assert_not_called()  # no database opened,
            loader.assert_not_called()  # no image threads started
            app._on_shutdown()  # harmless before startup
            app._make_services()
            catalog.assert_called_once()
            loader.assert_called_once()
            app._make_services()  # once only
            catalog.assert_called_once()

    def test_a_collection_that_cannot_be_opened_is_a_message_and_not_a_traceback(self):
        import sqlite3

        from artwaita import main
        from artwaita.catalog import SchemaTooNewError

        i18n.set_language("en")
        self.addCleanup(i18n.set_language, "en")
        cases = (
            (SchemaTooNewError("version 99"), "newer version of Artwaita"),
            (sqlite3.OperationalError("database is locked <&>"), "database is locked <&>"),  # markup-like text is safe
        )
        for exc, expected in cases:
            with self.subTest(error=type(exc).__name__), mock.patch.object(main, "Catalog", side_effect=exc):
                with mock.patch.object(main, "APP_ID", unique_app_id()):
                    app = main.ArtwaitaApplication(settings=self.settings, favorites=self.favorites, sync=self.sync)
                app.register(None)  # do_startup: no services are made, and nothing is raised
                try:
                    self.assertIs(app._fatal, exc)
                    self.assertIsNone(app.loader)
                    app.activate()
                    window = app.props.active_window
                    page = window.get_content().get_content()
                    self.assertIsInstance(page, Adw.StatusPage)
                    self.assertEqual(page.get_title(), "Artwaita can’t open its collection")
                    self.assertIn(expected, page.get_description().replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&"))
                    app.activate()  # a second activation shows the same window
                    self.assertIs(app.props.active_window, window)
                    window.destroy()
                finally:
                    app._on_shutdown()  # nothing was started, so there is nothing to stop

    def test_offline_the_saved_works_stay_and_the_user_is_told(self):
        def offline(url):
            raise urllib.error.URLError("unreachable")

        self.fetch = offline
        self.sync.start()
        self.assertTrue(pump(until=lambda: self.sync.state == "offline"))
        self.assertEqual(self.win.sync_label.get_text(), "Offline. Showing the works saved on this device.")
        self.assertTrue(self.win.sync_row.get_visible())
        self.assertFalse(self.win.sync_spinner.get_visible())
        self.assertEqual(self.win.model.count, 36)
        self.assertEqual(self.win.gallery.get_visible_child_name(), "grid")

    def test_public_domain_only_setting(self):
        self.db.upsert([data.Artwork(id=7, title="Guarded", artist="", year="", medium="", style="Pop Art", origin="",
                                     image_id="g", alt="", ratio=1.0, public_domain=False)])  # fmt: skip
        self.win.model.catch_up()
        self.win.update_styles()
        self.win.refresh()
        self.assertEqual(self.win.model.count, 37)
        self.assertIn("Pop Art", self.win._styles)
        self.settings.set("public_domain_only", True)
        pump(0.3)
        self.assertEqual(self.win.model.count, 36)
        self.assertNotIn("Pop Art", self.win._styles)
        self.settings.set("public_domain_only", False)
        pump(0.3)
        self.assertEqual(self.win.model.count, 37)

    def test_a_work_that_may_be_protected_has_no_save_and_no_large_image(self):
        art = data.Artwork(id=8, title="Guarded", artist="", year="", medium="", style="", origin="",
                           image_id="g", alt="", ratio=1.0, public_domain=False)  # fmt: skip
        asked = []
        real = self.loader.load
        self.loader.load = lambda image_id, width, cb: (asked.append(width), real(image_id, width, cb))[1]
        page = DetailPage(art, self.favorites, self.loader)
        self.win.nav.push(page)
        pump(0.3)
        self.assertFalse(page.save_button.get_visible())
        credit = [w for w in _labels(page) if "copyright" in w.get_label()]
        self.assertEqual(len(credit), 1)
        self.assertIn("lower resolution", credit[0].get_label())  # the person is told why the picture is smaller
        page.open_fullscreen()
        viewer = page._viewer
        self.assertTrue(pump(until=lambda: viewer._preview_done and viewer._full_done))
        self.assertIsNotNone(viewer.picture.get_paintable())
        self.assertNotIn(data.FULLSCREEN_WIDTH, asked)
        viewer.close()
        pump(0.2)

        pd_page = DetailPage(self.arts[0], self.favorites, self.loader)
        self.assertTrue(pd_page.save_button.get_visible())
        self.assertFalse([w for w in _labels(pd_page) if "lower resolution" in w.get_label()])  # no note when it is not needed

    # ---- languages ------------------------------------------------------------------------------

    def test_the_window_speaks_the_chosen_language(self):
        self.win.stack.set_visible_child_name("favorites")
        self.win.search_button.set_active(True)
        self.win.search_entry.set_text("monet")
        pump(0.3)
        state = self.win.save_state()
        self.assertEqual((state["page"], state["query"], state["search_open"]), ("favorites", "monet", True))

        i18n.set_language("ru")
        other = ArtwaitaWindow(self.app, self.db, self.favorites, self.loader, self.sync, self.settings)
        other.restore_state(state)
        other.present()
        pump(0.3)
        try:
            self.assertEqual(other.gallery_page.get_title(), "Галерея")
            self.assertEqual(other.favorites_page.get_title(), "Избранное")
            self.assertEqual(other.stack.get_visible_child_name(), "favorites")
            self.assertEqual(other.search_entry.get_text(), "monet")
            self.assertEqual(other.style_model.get_string(0), "Все стили")
            other.search_entry.set_text("")
            pump(0.3)
            self.assertEqual(other.count_label.get_text(), "36 работ")
            other.stack.set_visible_child_name("gallery")
            self.assertEqual(other.favorites_grid.status.get_title(), "В избранном пока пусто")
        finally:
            other.destroy()
        i18n.set_language("pt_BR")
        port = ArtwaitaWindow(self.app, self.db, self.favorites, self.loader, self.sync, self.settings)
        try:
            self.assertEqual(port.count_label.get_text(), "36 obras")
            self.assertEqual(port.gallery_page.get_title(), "Galeria")
        finally:
            port.destroy()

    def test_changing_the_language_in_the_app_reopens_the_window_on_the_same_page(self):
        from artwaita import main

        with mock.patch.object(main, "APP_ID", unique_app_id()):
            app = main.ArtwaitaApplication()
        app.register(None)
        try:
            app.activate()
            pump(0.5)
            first = app.props.active_window
            self.assertEqual(i18n.current(), i18n.resolve("system"))
            self.assertEqual(app.sync.state, "offline")  # started without any connection: the saved works are enough
            first.stack.set_visible_child_name("favorites")
            first.search_entry.set_text("zz")
            for code, tab in (("ru", "Избранное"), ("pt_BR", "Favoritos"), ("en", "Favorites")):
                app.settings.set("language", code)
                pump(0.4)
                window = app.props.active_window
                self.assertIsNot(window, first)
                self.assertEqual(len(app.get_windows()), 1)  # the old window is gone
                self.assertEqual(window.favorites_page.get_title(), tab)
                self.assertEqual(window.stack.get_visible_child_name(), "favorites")
                self.assertEqual(window.search_entry.get_text(), "zz")
                first = window
            app.settings.set("language", "system")
            pump(0.3)
            self.assertEqual(i18n.current(), i18n.detect_system_language())
        finally:
            for window in list(app.get_windows()):
                window.destroy()
            app._on_shutdown()

    def test_changing_the_language_keeps_the_open_work_and_the_preferences_dialog(self):
        from artwaita import main

        with mock.patch.object(main, "APP_ID", unique_app_id()):
            app = main.ArtwaitaApplication()
        app.register(None)
        try:
            app.activate()
            pump(0.5)
            first = app.props.active_window
            art = app.catalog.page("", None, False, 0, 1)[0]
            first._open_artwork(None, art)
            app._show_preferences()
            pump(0.3)
            dialog = app._preferences
            self.assertIsNotNone(dialog)
            app.settings.set("language", "ru")
            pump(0.6)
            window = app.props.active_window
            self.assertIsNot(window, first)
            page = window.nav.get_visible_page()
            self.assertIsInstance(page, DetailPage)  # the work that was open is open again
            self.assertEqual(page.art.id, art.id)
            self.assertIsNotNone(app._preferences)  # the dialog is open again, in the new language
            self.assertIsNot(app._preferences, dialog)
            self.assertEqual(app._preferences.get_title(), "Параметры")
            self.assertEqual(app._preferences.language_row.get_selected(), [c for c, _l in app._preferences.choices].index("ru"))
            app._preferences.force_close()
            pump(0.3)
            self.assertIsNone(app._preferences)
            app.settings.set("language", "en")  # with no dialog open none is opened
            pump(0.5)
            self.assertIsNone(app._preferences)
        finally:
            for window in list(app.get_windows()):
                window.destroy()
            app._on_shutdown()

    def test_a_picture_that_is_already_in_memory_still_lets_the_larger_one_be_withdrawn(self):
        from artwaita.widgets import ArtImage

        texture = Gdk.Texture.new_from_bytes(GLib.Bytes.new(make_png()))
        withdrawn = []
        handles = {}

        class Loader:
            def load(self, image_id, width, callback):
                if width == 400:  # in memory: answers before it returns
                    callback(texture)
                    return lambda: None
                handles[width] = lambda: withdrawn.append(width)
                return handles[width]

        image = ArtImage()
        image.load(Loader(), "x", 400, upgrade_width=843)
        self.assertEqual(image.state, "ready")
        image.cancel()
        self.assertEqual(withdrawn, [843])

    def test_preferences_dialog(self):
        from artwaita.preferences import PreferencesDialog, format_cache_size
        from artwaita.settings import CACHE_LIMITS_MB

        self.favorites.set_favorite(self.arts[0].id, True)
        cache = os.path.join(self.tmp.name, "cache")
        os.makedirs(cache, exist_ok=True)
        for name in (f"{self.arts[0].image_id}-400.img", "other-400.img"):
            with open(os.path.join(cache, name), "wb") as f:
                f.write(b"x" * 1000)
        pinned = lambda: [self.arts[0].image_id]  # noqa: E731
        dialog = PreferencesDialog(self.settings, self.db, self.loader, pinned)

        labels = [dialog.language_row.get_model().get_string(i) for i in range(dialog.language_row.get_model().get_n_items())]
        self.assertEqual(labels[1:], ["English", "Português (Brasil)", "Русский"])  # each in itself
        self.assertTrue(labels[0].startswith("System default ("))
        self.assertEqual(dialog.language_row.get_selected(), 0)
        dialog.language_row.set_selected(3)
        self.assertEqual(self.settings.get("language"), "ru")
        dialog.language_row.set_selected(0)
        self.assertEqual(self.settings.get("language"), "system")

        dialog.public_row.set_active(True)
        self.assertTrue(self.settings.get("public_domain_only"))
        limits = dialog.limit_row.get_model()
        labels = [limits.get_string(i).replace("\xa0", " ") for i in range(limits.get_n_items())]  # a no-break space before the unit
        self.assertEqual(labels, ["256 MiB", "512 MiB", "1 GiB", "2 GiB", "5 GiB"])  # not 268.4 MB and 1.1 GB
        dialog.limit_row.set_selected(0)
        self.assertEqual(self.settings.get("cache_limit_mb"), CACHE_LIMITS_MB[0])

        self.assertTrue(pump(until=lambda: "KiB" in dialog.clear_row.get_subtitle()))  # the two small files, in use
        dialog.clear_button.emit("clicked")
        self.assertTrue(pump(until=lambda: dialog.clear_button.get_sensitive()))  # back when it is done
        self.assertEqual(os.listdir(cache), [f"{self.arts[0].image_id}-400.img"])  # the favorite's image stays
        self.assertTrue(pump(until=lambda: format_cache_size(1000) in dialog.clear_row.get_subtitle()))  # and the size is updated

    def test_the_preferences_never_walk_the_cache_on_the_main_thread(self):
        from artwaita.preferences import PreferencesDialog, format_cache_size

        cache = os.path.join(self.tmp.name, "alone")  # a folder of its own: the gallery fills the other one
        os.makedirs(cache)
        with open(os.path.join(cache, "other-400.img"), "wb") as f:
            f.write(b"x" * 1000)
        loader = ImageLoader(cache)
        self.addCleanup(loader.close)
        main, seen = threading.current_thread(), []
        real_size, real_clear = loader.cache_size, loader._clear_files
        loader.cache_size = lambda: (seen.append(("size", threading.current_thread())), real_size())[1]
        loader._clear_files = lambda keep: (seen.append(("clear", threading.current_thread())), real_clear(keep))[1]
        dialog = PreferencesDialog(self.settings, self.db, loader, lambda: [])
        self.assertEqual(dialog.clear_row.get_subtitle() or "", "")  # nothing yet: the dialog did not wait for it
        self.assertTrue(pump(until=lambda: format_cache_size(1000) in (dialog.clear_row.get_subtitle() or "")))
        dialog.clear_button.emit("clicked")
        self.assertFalse(dialog.clear_button.get_sensitive())  # while it works
        self.assertTrue(pump(until=lambda: dialog.clear_button.get_sensitive()))
        self.assertEqual(os.listdir(cache), [])
        self.assertTrue(pump(until=lambda: (dialog.clear_row.get_subtitle() or "").startswith(format_cache_size(0))))  # "1000 bytes" also contains "0 bytes"
        self.assertEqual([kind for kind, _thread in seen], ["size", "clear", "size"])
        self.assertTrue(all(thread is not main for _kind, thread in seen))

    def test_an_answer_that_comes_after_the_dialog_was_closed_is_ignored(self):
        from artwaita.preferences import PreferencesDialog

        gate = threading.Event()
        self.addCleanup(gate.set)
        self.loader._housekeeping.submit(gate.wait, 30)  # the folder is "measured" only when the gate opens
        dialog = PreferencesDialog(self.settings, self.db, self.loader, lambda: [])
        dialog.emit("closed")
        gate.set()
        pump(0.3)
        self.assertEqual(dialog.clear_row.get_subtitle() or "", "")

    # ---- the search model in the preferences -----------------------------------------------------

    def _semantic_service(self):
        from artwaita import modelstore
        from artwaita import semantic as sem
        store = modelstore.ModelStore(os.path.join(self.tmp.name, "model"))
        service = sem.SemanticSearch(self.db, store)
        self.addCleanup(service.shutdown)
        return service

    def test_a_build_without_the_packages_still_shows_the_feature_and_says_so(self):
        from artwaita.preferences import PreferencesDialog

        service = self._semantic_service()
        with mock.patch("artwaita.embedding.missing_dependencies", return_value=["numpy"]):
            dialog = PreferencesDialog(self.settings, self.db, self.loader, lambda: [], service)
        self.assertFalse(dialog.semantic_row.get_sensitive())
        self.assertFalse(dialog.semantic_row.get_active())
        self.assertIsNone(dialog.semantic_model_row)

    def test_the_model_is_a_row_with_a_name_a_state_and_a_size(self):
        from artwaita.preferences import PreferencesDialog

        service = self._semantic_service()
        with mock.patch("artwaita.embedding.missing_dependencies", return_value=[]):
            dialog = PreferencesDialog(self.settings, self.db, self.loader, lambda: [], service)
        self.assertTrue(dialog.semantic_row.get_sensitive())
        self.assertEqual(dialog.semantic_model_row.get_title(), "EmbeddingGemma 2")
        self.assertIn("Not downloaded", dialog.semantic_model_row.get_subtitle())
        self.assertFalse(dialog.semantic_remove_button.get_visible())  # nothing on the disk to remove
        self.assertFalse(dialog.semantic_fast_row.get_visible())  # nothing is being prepared while it is off
        dialog.semantic_fast_row.set_active(True)
        self.assertTrue(self.settings.get("semantic_fast"))
        self.settings.set("semantic_fast", False)

    # ---- the status line -------------------------------------------------------------------------

    def test_the_status_line_shows_the_collection_and_the_search_index_together(self):
        from artwaita import semantic as sem
        from artwaita.sync import ERROR, IDLE, SYNCING

        class Sync:
            state, mode, fraction, active = SYNCING, "full", 0.15, True

        class Search:
            state = sem.PREPARING

            def status_text(self):
                return "" if self.state == sem.READY else f"<{self.state}> 3%"

        real = self.win.sync, self.win.semantic
        self.addCleanup(lambda: (setattr(self.win, "sync", real[0]), setattr(self.win, "semantic", real[1])))
        self.win.sync, self.win.semantic = Sync(), Search()

        def line():
            self.win._update_sync_status()
            return self.win.sync_label.get_text()

        self.assertEqual(line(), f"Downloading the collection… 15% · <{sem.PREPARING}> 3%")
        self.assertTrue(self.win.sync_spinner.get_visible())
        for state in (sem.DOWNLOADING, sem.PAUSED, sem.ERROR):  # these still take the whole line
            self.win.semantic.state = state
            self.assertEqual(line(), f"<{state}> 3%")
        self.win.semantic.state = sem.READY
        self.assertEqual(line(), "Downloading the collection… 15%")
        self.win.semantic.state = sem.PREPARING
        self.win.sync.state = IDLE
        self.assertEqual(line(), f"<{sem.PREPARING}> 3%")
        self.win.sync.state = ERROR  # a failed download is not a running one: its message stays alone
        self.assertNotIn("·", line())

    # ---- several museums -------------------------------------------------------------------------

    def _cma_work(self, n=1, **kw):
        fields = dict(
            title="Water jar", artist="", year="", medium="", style="Edo", origin="", alt="", ratio=1.0,
            source="cma", image_id=f"cma-{n}", image_path=f"1958.{n}/1958.{n}",
        )  # fmt: skip
        fields.update(kw)
        return data.Artwork(id=sources.make_id(1, n), **fields)

    def test_the_museum_filter_appears_with_a_second_museum_and_has_its_own_styles(self):
        self.db.upsert([self._cma_work()])
        total = self.db.count()
        self.win.refresh()  # as at a start: the catalog holds works of a museum that is switched off
        self.assertFalse(self.win.museum_dropdown.get_visible())
        self.assertEqual(self.win.model.count, total - 1)  # they are not listed
        self.settings.set("museums", ["aic", "cma"])
        self.assertTrue(self.win.museum_dropdown.get_visible())
        self.assertEqual(self.win.model.count, total)
        self.win.museum_dropdown.set_selected(2)
        self.assertEqual((self.win.selected_museum(), self.win.model.count, self.win._styles), ("cma", 1, ["Edo"]))
        self.assertEqual(self.win.save_state()["museum"], "cma")
        self.settings.set("museums", ["aic"])
        self.assertIsNone(self.win.selected_museum())
        self.assertEqual(self.win.model.count, total - 1)

    def test_the_filters_fit_a_phone_with_two_museums(self):
        i18n.set_language("ru")
        self.settings.set("museums", ["aic", "met"])
        self.win.present()
        self.assertTrue(self._resize_to(360, 700, lambda: self.win.get_width() <= 400))
        self.assertTrue(pump(until=lambda: self.win.filter_box.get_orientation() == Gtk.Orientation.VERTICAL))
        self.win.museum_dropdown.set_selected(2)  # the longest name
        pump(0.2)
        self.assertLessEqual(self.win.measure(Gtk.Orientation.HORIZONTAL, -1)[0], 360)

    def test_the_page_of_another_museums_work_names_it(self):
        self.db.upsert([self._cma_work()])
        work = self.db.get(sources.make_id(1, 1))
        self.win._open_artwork(None, work)
        page = self.win.nav.get_visible_page()
        texts = []

        def walk(widget):
            if isinstance(widget, (Gtk.Label, Gtk.Button)):
                texts.append(widget.get_label() or "")
            child = widget.get_first_child()
            while child is not None:
                walk(child)
                child = child.get_next_sibling()

        walk(page)
        self.assertIn("View on clevelandart.org", texts)
        self.assertIn("Public domain · The Cleveland Museum of Art", texts)

    def test_a_museum_with_two_files_downloads_each_once(self):
        picture = self._cma_work().picture
        Handler.asked.clear()
        got = []
        for count, width in enumerate((data.THUMB_WIDTH, data.VIEW_WIDTH), 1):
            self.loader.load(picture, width, got.append)
            self.assertTrue(pump(until=lambda: len(got) == count))
        self.assertEqual(Handler.asked, ["/cma/1958.1/1958.1_web.jpg"])
        self.assertEqual(self.loader.display_width(picture, data.FULLSCREEN_WIDTH), sources.LARGE)
        self.loader.prefetch(picture, data.offline_widths(self._cma_work()))
        self.assertTrue(pump(until=lambda: self.loader.is_cached(picture, data.OFFLINE_WIDTH)))
        self.assertEqual(Handler.asked[1:], ["/cma/1958.1/1958.1_print.jpg"])

    def test_the_preferences_switch_museums_and_keep_one_on(self):
        from artwaita.preferences import PreferencesDialog

        def sizes(callback):
            callback("aic", 12_000_000, False)
            callback("cma", None, True)

        dialog = PreferencesDialog(self.settings, self.db, self.loader, lambda: [], museum_sizes=sizes)
        rows = dialog.museum_rows
        self.assertEqual(list(rows), ["aic", "cma", "met", "rijks"])
        self.assertFalse(rows["aic"].get_sensitive())  # the only one that is on
        self.assertIn("12", rows["aic"].get_subtitle())
        self.assertEqual(rows["cma"].get_subtitle(), "Not available for download yet")
        self.assertFalse(rows["cma"].get_visible())  # nothing published: not offered
        self.assertFalse(dialog.museum_group.get_visible())  # and a single museum is no choice
        rows["cma"].set_active(True)
        self.assertEqual(self.settings.get("museums"), ["aic", "cma"])
        self.assertTrue(rows["aic"].get_sensitive())
        rows["aic"].set_active(False)
        self.assertEqual(self.settings.get("museums"), ["cma"])
        self.assertFalse(rows["cma"].get_sensitive())

    def test_a_museum_is_offered_once_its_catalog_is_published_or_on_this_device(self):
        from artwaita.preferences import PreferencesDialog

        dialog = PreferencesDialog(
            self.settings, self.db, self.loader, lambda: [], museum_sizes=lambda cb: cb("met", 5_000_000, False)
        )
        shown = [key for key, row in dialog.museum_rows.items() if row.get_visible()]
        self.assertEqual(shown, ["aic", "met"])
        self.assertTrue(dialog.museum_group.get_visible())
        self.db.upsert([self._cma_work()])  # downloaded earlier; now without a connection
        dialog = PreferencesDialog(self.settings, self.db, self.loader, lambda: [])
        shown = [key for key, row in dialog.museum_rows.items() if row.get_visible()]
        self.assertEqual(shown, ["aic", "cma"])

    def test_the_status_line_names_the_museum_that_is_downloading(self):
        from artwaita.sync import IDLE, SYNCING

        class Museums:
            state, museum, fraction, active = SYNCING, "cma", 0.4, True

        class Sync:
            state, mode, fraction, active = IDLE, "full", None, False

        real = self.win.sync
        self.addCleanup(lambda: (setattr(self.win, "sync", real), setattr(self.win, "museum_sync", None)))
        self.win.sync, self.win.museum_sync = Sync(), Museums()

        def line():
            self.win._update_sync_status()
            return self.win.sync_label.get_text()

        self.assertEqual(line(), "Downloading The Cleveland Museum of Art… 40%")
        self.win.sync.state, self.win.sync.fraction = SYNCING, 0.1
        self.assertEqual(line(), "Downloading the collection… 10% · Downloading The Cleveland Museum of Art… 40%")

    # ---- the image cache -------------------------------------------------------------------------

    def test_the_image_cache_forgets_the_oldest_and_never_a_favorite(self):
        cache = os.path.join(self.tmp.name, "prune")
        os.makedirs(cache, exist_ok=True)
        loader = ImageLoader(cache)
        self.addCleanup(loader.close)
        now = time.time()
        for age, name in enumerate(("keep-400.img", "old-400.img", "mid-843.img", "new-400.img")):
            path = os.path.join(cache, name)
            with open(path, "wb") as f:
                f.write(b"x" * 1000)
            os.utime(path, (now - 1000 + age * 100, now - 1000 + age * 100))  # keep-400 is the oldest of all
        self.assertEqual(loader.cache_size(), 4000)
        self.assertEqual(loader.prune(10_000, keep=["keep"]), 0)  # room enough: nothing happens
        freed = loader.prune(3000, keep=["keep"])  # down to 90%: 2700 bytes
        self.assertEqual(freed, 2000)
        self.assertEqual(sorted(os.listdir(cache)), ["keep-400.img", "new-400.img"])

    @any_size  # the machinery for museums that serve larger pictures than the AIC is asked for
    def test_offline_copy_settles_for_a_narrower_size_the_museum_refuses_only_once(self):
        import artwaita.images as images

        images.PREFETCH_PAUSE = 0
        art = self.arts[2]
        Handler.refuse_above = data.FULLSCREEN_WIDTH  # the museum has nothing wider than the standard size
        try:
            self.loader.prefetch(art.image_id, data.offline_widths(art))
            self.assertTrue(pump(until=lambda: self.loader.is_cached(art.image_id, data.FULLSCREEN_WIDTH)))
            self.assertFalse(self.loader.is_cached(art.image_id, data.OFFLINE_WIDTH))
            # What is saved is what is used, and the refused sizes are not asked for by the viewer either.
            self.assertEqual(self.loader.display_width(art.image_id, data.OFFLINE_WIDTH), data.FULLSCREEN_WIDTH)
            # A second pass (the next start) asks the museum for nothing at all.
            Handler.asked.clear()
            self.loader.prefetch(art.image_id, data.offline_widths(art))
            pump(0.5)
            self.assertEqual([path for path in Handler.asked if f"/{art.image_id}/" in path], [])
        finally:
            Handler.refuse_above = None

    @any_size  # the machinery for museums that serve larger pictures than the AIC is asked for
    def test_a_wider_copy_on_disk_is_used_instead_of_asking_again(self):
        art = self.arts[2]
        self.loader.prefetch(art.image_id, (data.OFFLINE_WIDTH,))
        self.assertTrue(pump(until=lambda: self.loader.is_cached(art.image_id, data.OFFLINE_WIDTH)))
        for wanted in data.FULLSCREEN_STEPS:
            self.assertEqual(self.loader.display_width(art.image_id, wanted), data.OFFLINE_WIDTH)

    def test_images_of_favorites_are_saved_for_offline_use(self):
        import artwaita.images as images

        images.PREFETCH_PAUSE = 0
        art = self.arts[2]
        widths = data.offline_widths(art)
        self.loader.prefetch(art.image_id, widths)
        self.assertTrue(pump(until=lambda: all(self.loader.is_cached(art.image_id, w) for w in widths)))
        # Loading it now needs no network: stop the server's answers and ask again.
        Handler.broken_ids = {art.image_id}
        try:
            self.loader._memory.clear()
            got = []
            self.loader.load(art.image_id, data.VIEW_WIDTH, got.append)
            self.assertTrue(pump(until=lambda: got))
            self.assertIsNotNone(got[0])
        finally:
            Handler.broken_ids = set()

    def test_a_picture_cut_off_half_way_is_not_cached_and_a_big_one_is_asked_for_again(self):
        art = self.arts[1]
        cache = lambda w: os.path.join(self.tmp.name, "cache", f"{art.image_id}-{w}.img")  # noqa: E731
        # An ordinary size: one try, nothing shown, nothing kept.
        Handler.cut_next = 1
        got = []
        self.loader.load(art.image_id, data.VIEW_WIDTH, got.append)
        self.assertTrue(pump(until=lambda: got))
        self.assertIsNone(got[0])
        self.assertFalse(os.path.exists(cache(data.VIEW_WIDTH)))
        # A big one: the dropped connection is tried once more, and the whole picture is what gets cached.
        Handler.cut_next = 1
        got = []
        self.loader.load(art.image_id, data.FULLSCREEN_WIDTH, got.append)
        self.assertTrue(pump(until=lambda: got))
        self.assertIsNotNone(got[0])
        with open(cache(data.FULLSCREEN_WIDTH), "rb") as f:
            self.assertEqual(f.read(), Handler.png)

    def test_the_cache_is_pruned_while_a_prefetch_is_still_busy(self):
        cache = os.path.join(self.tmp.name, "cache")
        os.makedirs(cache, exist_ok=True)
        now = time.time()
        for age, name in enumerate(("a-400.img", "b-400.img", "c-400.img", "d-400.img")):
            path = os.path.join(cache, name)
            with open(path, "wb") as f:
                f.write(b"x" * 1000)
            os.utime(path, (now - 1000 + age * 100, now - 1000 + age * 100))
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.loader._background.submit(gate.wait, 30)  # a prefetch that takes its time
        self.loader.configure_cache(2000, lambda: ())  # asks for a pruning
        self.assertTrue(pump(until=lambda: self.loader.cache_size() <= 2000, timeout=3))

    def test_the_same_prefetch_is_queued_only_once(self):
        import artwaita.images as images

        images.PREFETCH_PAUSE = 0
        art = self.arts[2]
        widths = data.offline_widths(art)
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.loader._background.submit(gate.wait, 30)  # the line is busy: every request has to wait
        for _ in range(5):
            self.loader.prefetch(art.image_id, widths)
        self.assertEqual(len(self.loader._prefetching), 1)
        gate.set()
        self.assertTrue(pump(until=lambda: not self.loader._prefetching))
        self.assertTrue(all(self.loader.is_cached(art.image_id, w) for w in widths))

    def test_a_click_on_a_star_asks_the_loader_only_about_the_new_favorite(self):
        from artwaita.main import ArtwaitaApplication

        a, b = self.arts[0], self.arts[1]
        app = ArtwaitaApplication(settings=self.settings, catalog=self.db, favorites=self.favorites, loader=self.loader)
        with mock.patch.object(self.loader, "prefetch") as prefetch:
            app._make_services()  # what do_startup does: the "changed" signal is connected here
            try:
                asked = lambda: [call.args[0] for call in prefetch.call_args_list]  # noqa: E731
                self.favorites.set_favorite(a.id, True)
                self.assertEqual(asked(), [a.image_id])
                self.favorites.set_favorite(b.id, True)
                self.assertEqual(asked(), [a.image_id, b.image_id])  # not a again
                self.favorites.set_favorite(a.id, False)
                self.favorites.set_favorite(a.id, True)  # removed and back: saved again
                self.assertEqual(asked(), [a.image_id, b.image_id, a.image_id])
                prefetch.reset_mock()
                app._on_network_changed(None, False)  # the connection is gone: nothing to try
                self.assertEqual(prefetch.call_count, 0)
                app._on_network_changed(None, True)  # back: whatever could not be saved gets another chance
                self.assertEqual(sorted(asked()), sorted([a.image_id, b.image_id]))
            finally:
                app.sync.stop()


    def test_the_spinner_works_without_adw_spinner_and_only_spins_on_screen(self):
        from types import SimpleNamespace

        from artwaita import widgets

        with mock.patch.object(widgets, "Adw", SimpleNamespace()):  # libadwaita 1.5: there is no Adw.Spinner
            spinner = widgets.make_spinner(halign=Gtk.Align.CENTER, can_target=False)
        self.assertIsInstance(spinner, Gtk.Spinner)
        self.assertFalse(spinner.get_spinning())  # not on screen yet
        window = Gtk.Window(child=spinner)
        self.addCleanup(window.destroy)
        window.present()
        self.assertTrue(pump(until=spinner.get_spinning))
        window.set_visible(False)
        self.assertTrue(pump(until=lambda: not spinner.get_spinning()))
        if hasattr(Adw, "Spinner"):  # a newer libadwaita: the real one
            self.assertIsInstance(widgets.make_spinner(), Adw.Spinner)

    def test_nothing_but_the_helper_asks_libadwaita_for_a_spinner(self):
        # Adw.Spinner came with libadwaita 1.6; an app that names it directly does not start on 1.5.
        for name in ("window.py", "widgets.py", "viewer.py", "detail.py", "preferences.py", "main.py"):
            source = pathlib.Path(__file__).with_name("..").joinpath("src", "artwaita", name).read_text(encoding="utf-8")
            bare = [line for line in source.splitlines() if "Adw.Spinner(" in line and "return Adw.Spinner(" not in line]
            self.assertEqual(bare, [], name)


def _rows(widget):
    """Every Adw.ActionRow inside a widget."""
    found, child = [], widget.get_first_child()
    if isinstance(widget, Adw.ActionRow):
        found.append(widget)
    while child is not None:
        found.extend(_rows(child))
        child = child.get_next_sibling()
    return found


def _labels(widget):
    """Every Gtk.Label inside a widget."""
    found, child = [], widget.get_first_child()
    if isinstance(widget, Gtk.Label):
        found.append(widget)
    while child is not None:
        found.extend(_labels(child))
        child = child.get_next_sibling()
    return found


if __name__ == "__main__":
    unittest.main()
