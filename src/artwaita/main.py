"""Application entry point."""

from __future__ import annotations

import logging
import os
import sqlite3
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from . import data, i18n, sources
from .catalog import Catalog, SchemaTooNewError, default_path
from .favorites import Favorites
from .i18n import _
from .embedding import MODEL
from .images import ImageLoader
from .modelstore import ModelStore
from .museums import museum_terms
from .museumsync import MuseumSync
from .offline import FavoritesKeeper
from .preferences import PreferencesDialog
from .settings import Settings, enabled_museums
from .semantic import SemanticSearch
from .sync import CatalogSync, system_metered
from .window import ArtwaitaWindow

APP_ID = "io.github.tamikhui.Artwaita"

log = logging.getLogger("artwaita.main")

try:
    from .config import PKGDATADIR, VERSION
except ImportError:  # running straight from the source tree
    VERSION = "dev"
    PKGDATADIR = os.path.join(os.path.dirname(__file__), "..", "..", "data")


class ArtwaitaApplication(Adw.Application):
    def __init__(
        self, settings=None, catalog=None, favorites=None, loader=None, sync=None, semantic=None, museum_sync=None
    ):
        # Only what is passed in is kept here. Opening the database, reading files and starting threads waits
        # for do_startup, which GApplication runs in the first instance only: a second launch (the user
        # clicks the icon again) just asks the first to show its window and leaves, and must not do all that.
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.settings, self.catalog, self.favorites, self.loader, self.sync = settings, catalog, favorites, loader, sync
        self.semantic = semantic
        self.museum_sync = museum_sync
        self._ready = False
        self._preferences: PreferencesDialog | None = None  # the dialog that is open, if any
        self._fatal: Exception | None = None  # why the collection could not be opened: a message, not a traceback
        self.keeper: FavoritesKeeper | None = None
        self.connect("shutdown", self._on_shutdown)

    def _make_services(self) -> None:
        """Make what was not passed in (once). Called by do_startup; tests call it without a D-Bus session."""
        if self._ready or self._fatal is not None:
            return
        self._ready = True
        if self.settings is None:
            self.settings = Settings()
        i18n.set_language(self.settings.get("language"))
        if self.catalog is None:
            catalog = None
            try:
                catalog = Catalog(default_path())
                catalog.seed(os.path.join(PKGDATADIR, "artworks.json"))
            except sqlite3.Error as exc:  # a file of a newer version, a migration that failed, a locked or full disk
                log.error("the collection cannot be opened: %r", exc)  # the file itself is left exactly as it is
                if catalog is not None:
                    catalog.close()
                self._fatal, self._ready = exc, False  # nothing else is made: there is nothing to show without it
                return
            self.catalog = catalog
        # `is None`, not `or`: an empty Favorites has len() 0, is falsy, and would be swapped for the user's real file
        if self.favorites is None:
            self.favorites = Favorites()
        if self.loader is None:
            self.loader = ImageLoader()
        if self.sync is None:
            # ARTWAITA_API_BASE points the app at another server (tests, a mirror).
            self.sync = CatalogSync(
                self.catalog,
                # The big download waits for a connection that is not metered, unless the user says otherwise.
                metered=system_metered,
                metered_allowed=lambda: bool(self.settings.get("download_on_metered")),
                api_base=os.environ.get("ARTWAITA_API_BASE") or data.API_BASE,
                protected=self.favorites.ids,  # a favorite stays even if the museum withdraws the work
                # ARTWAITA_SNAPSHOT_URL="" switches the snapshot off (the API is used alone); another address points elsewhere.
                snapshot_url=os.environ.get("ARTWAITA_SNAPSHOT_URL", data.SNAPSHOT_URL),
                enabled=lambda: sources.AIC in enabled_museums(self.settings),
                crawl_fallback=False,  # the museum asks not to be scraped
            )
        if self.museum_sync is None:
            self.museum_sync = MuseumSync(
                self.catalog,
                lambda: enabled_museums(self.settings),
                snapshot_url=os.environ.get("ARTWAITA_SNAPSHOT_URL", data.SNAPSHOT_URL),
                protected=self.favorites.ids,
                metered=system_metered,
                metered_allowed=lambda: bool(self.settings.get("download_on_metered")),
            )

        if self.semantic is None:
            # Search by description: off until the user turns it on (a banner under the search field offers it).
            self.semantic = SemanticSearch(
                self.catalog,
                ModelStore(os.path.join(GLib.get_user_data_dir(), "artwaita", "models", MODEL.id)),
                enabled=lambda: bool(self.settings.get("semantic_search")),
                set_enabled=self._set_semantic_enabled,
                hold=self._indexing_held,  # not while the system saves power
                busy=lambda: self.sync.active or self.museum_sync.active,  # downloading: go on, at a third of the pace
                museums=self._indexed_museums,
                fast=lambda: bool(self.settings.get("semantic_fast")),
                metered=system_metered,
                metered_allowed=lambda: bool(self.settings.get("download_on_metered")),
            )
        self.sync.connect("state-changed", lambda *_: None if self.sync.active else self.semantic.wake())
        self.sync.connect("added", lambda *_: self.semantic.wake())  # new works get their vectors as they arrive
        self.sync.connect("removed", lambda *_: self.semantic.wake())
        self.museum_sync.connect("state-changed", lambda *_: None if self.museum_sync.active else self.semantic.wake())
        self.museum_sync.connect("added", lambda *_: self.semantic.wake())
        self.museum_sync.connect("removed", lambda *_: self.semantic.wake())
        self.keeper = FavoritesKeeper(
            self.catalog, self.favorites.ids, self.loader.prefetch, held=self._metered_and_not_allowed
        )
        self.settings.connect("changed", self._on_setting_changed)
        self.favorites.connect("changed", lambda *_: self._keep_favorites_offline())
        self.favorites.connect("save-failed", self._on_favorites_save_failed)
        self._apply_cache_settings()

        self._action("quit", lambda *_: self.quit(), ["<primary>q"])
        self._action("about", self._show_about)
        self._action("preferences", self._show_preferences, ["<primary>comma"])
        self._action("refresh-catalog", self._refresh_catalog)
        self.semantic.start()  # does nothing unless the user has turned it on, here or in an earlier session

    def _refresh_catalog(self, *_args) -> None:
        self.sync.start(force=True)
        self.museum_sync.start(force=True)

    def _indexed_museums(self) -> tuple[str, ...] | None:
        """The museums that search by description covers: those switched on. None if that is everything."""
        on = enabled_museums(self.settings)
        return on if self.catalog.narrows(on) else None

    def _on_museums_changed(self) -> None:
        if sources.AIC in enabled_museums(self.settings):
            self.sync.start()
        else:
            self.sync.suspend()
        self.museum_sync.update()
        self.semantic.museums_changed()

    def _action(self, name: str, callback, accels: list[str] | None = None) -> None:
        action = Gio.SimpleAction.new(name, None)
        action.connect("activate", callback)
        self.add_action(action)
        if accels:
            self.set_accels_for_action(f"app.{name}", accels)

    def _on_favorites_save_failed(self, _favorites) -> None:
        # The active window may be the full-screen viewer, which has no place for a toast: then the main one.
        windows = [w for w in (self.props.active_window, *self.get_windows()) if hasattr(w, "add_toast")]
        if windows:
            text = _("Couldn’t save your favorites. They will be lost when the app is closed.")
            windows[0].add_toast(Adw.Toast(title=text, use_markup=False))

    def _on_shutdown(self, *_args) -> None:
        if not self._ready:
            return
        self.sync.stop()
        self.museum_sync.stop()
        self.semantic.shutdown()
        self.loader.close()
        self.catalog.close()

    # ---- offline use --------------------------------------------------------------

    def _favorite_images(self) -> set[str]:
        return {art.image_id for art in self.catalog.get_many(self.favorites.ids()).values()}

    def _apply_cache_settings(self) -> None:
        limit = int(self.settings.get("cache_limit_mb")) * 1024 * 1024
        self.loader.configure_cache(limit, self._favorite_images)

    def _metered_and_not_allowed(self) -> bool:
        return system_metered() and not self.settings.get("download_on_metered")

    def _keep_favorites_offline(self, retry: bool = False) -> None:
        """Save the pictures of the favorites on disk, so that they open without a connection (see offline.py)."""
        self.keeper.keep(retry)

    def _set_semantic_enabled(self, value: bool) -> None:
        self.settings.set("semantic_search", value)
        self.settings.set("semantic_declined", not value)  # switched off by the user: no more invitations

    def _indexing_held(self) -> bool:
        """The vectors of the works are made on the machine's spare time: not when the system saves power."""
        try:
            return bool(Gio.PowerProfileMonitor.dup_default().get_power_saver_enabled())
        except Exception:  # no monitor: the same as not knowing
            return False

    def _on_connection_changed(self, *_args) -> None:
        self.sync.connection_changed()
        self.museum_sync.connection_changed()
        self.semantic.connection_changed()
        self._keep_favorites_offline()  # what waited for a connection that is not metered

    def _on_network_changed(self, _monitor, available: bool) -> None:
        self.sync.network_changed(available)
        self.museum_sync.network_changed(available)
        self.semantic.network_changed(available)
        if available:
            self._keep_favorites_offline(retry=True)  # pictures that could not be saved before

    # ---- settings -----------------------------------------------------------------

    def _on_setting_changed(self, _settings, key: str) -> None:
        if key == "language":
            i18n.set_language(self.settings.get("language"))
            GLib.idle_add(self._rebuild_window)  # not inside the signal of a widget that is about to go
        elif key == "cache_limit_mb":
            self._apply_cache_settings()
        elif key == "download_on_metered":
            self._on_connection_changed()
        elif key == "museums":
            self._on_museums_changed()

    def _new_window(self, state: dict | None = None) -> ArtwaitaWindow:
        window = ArtwaitaWindow(
            self,
            self.catalog,
            self.favorites,
            self.loader,
            self.sync,
            self.settings,
            semantic=self.semantic,
            museum_sync=self.museum_sync,
        )
        if state:
            window.restore_state(state)
        return window

    def _rebuild_window(self) -> bool:
        """A new language needs new widgets: open a new window in the same place and close the old one."""
        old = self.props.active_window
        reopen = self._preferences is not None  # it is shown on the old window and would be destroyed with it
        if reopen:
            self._preferences.force_close()
        window = self._new_window(old.save_state() if old else None)
        window.present()
        if old is not None:
            old.destroy()
        if reopen:
            self._open_preferences(window)  # in the new language, where the person left it
        return GLib.SOURCE_REMOVE

    # ---- lifecycle ------------------------------------------------------------------

    def do_startup(self):
        Adw.Application.do_startup(self)
        self._make_services()
        if self._fatal is not None:
            return
        provider = Gtk.CssProvider()
        provider.load_from_path(os.path.join(PKGDATADIR, "style.css"))
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )
        self.set_accels_for_action("win.toggle-search", ["<primary>f"])
        self.set_accels_for_action("win.show-gallery", ["<alt>1"])
        self.set_accels_for_action("win.show-favorites", ["<alt>2"])

    def do_activate(self):
        self._make_services()  # a no-op after do_startup
        if self._fatal is not None:
            self._show_fatal()
            return
        window = self.props.active_window
        if window is None:
            window = self._new_window()
            monitor = Gio.NetworkMonitor.get_default()
            monitor.connect("network-changed", self._on_network_changed)
            monitor.connect("notify::network-metered", self._on_connection_changed)
            self.sync.start()
            self.museum_sync.start()
            self._keep_favorites_offline()
        window.present()

    def _show_fatal(self) -> None:
        """The collection cannot be opened: a window that says why and what to do, instead of a traceback."""
        window = self.props.active_window
        if window is not None:  # activated again: show the same window
            window.present()
            return
        if isinstance(self._fatal, SchemaTooNewError):
            text = _(
                "The saved collection was made by a newer version of Artwaita. "
                "Update the app to open it. The file has not been changed."
            )
        else:
            text = (
                _("The collection file is locked or could not be updated. Close other copies of Artwaita and try again.")
                + "\n\n"
                + str(self._fatal)
            )
        page = Adw.StatusPage(
            icon_name="dialog-error-symbolic",
            title=_("Artwaita can’t open its collection"),
            description=GLib.markup_escape_text(text),  # the description is markup, the error text is not
        )
        view = Adw.ToolbarView()
        view.add_top_bar(Adw.HeaderBar())
        view.set_content(page)
        window = Adw.ApplicationWindow(application=self, title="Artwaita", default_width=480, default_height=420)
        window.set_content(view)
        window.present()

    # ---- dialogs --------------------------------------------------------------------

    def _show_preferences(self, *_args) -> None:
        self._open_preferences(self.props.active_window)

    def _open_preferences(self, window) -> None:
        if self._preferences is not None:
            return
        dialog = PreferencesDialog(
            self.settings,
            self.catalog,
            self.loader,
            self._favorite_images,
            semantic=self.semantic,
            museum_sizes=self.museum_sync.sizes,
        )
        self._preferences = dialog
        dialog.connect("closed", self._on_preferences_closed)
        dialog.present(window)

    def _on_preferences_closed(self, dialog) -> None:
        if self._preferences is dialog:
            self._preferences = None

    def _show_about(self, *_args) -> None:
        dialog = Adw.AboutDialog(
            application_name="Artwaita",
            application_icon=APP_ID,
            developer_name=_("Artwaita contributors"),
            version=VERSION,
            comments=_("Browse the art collections of museums, even without a connection."),
            copyright="© 2026 Artwaita contributors",
            license_type=Gtk.License.MIT_X11,
        )
        dialog.add_legal_section(
            _("Artwork images and data"),
            None,
            Gtk.License.CUSTOM,
            "\n\n".join(museum_terms(key) for key in enabled_museums(self.settings)),
        )
        dialog.add_legal_section("EmbeddingGemma 2", "© Google DeepMind", Gtk.License.APACHE_2_0, None)
        dialog.add_legal_section(
            _("Search libraries"),
            None,
            Gtk.License.CUSTOM,
            _("ONNX Runtime (MIT), NumPy (BSD-3-Clause) and Tokenizers (Apache-2.0) run the search on this device."),
        )
        dialog.present(self.props.active_window)


def main() -> int:
    GLib.set_application_name("Artwaita")
    GLib.set_prgname(APP_ID)
    return ArtwaitaApplication().run(sys.argv)
