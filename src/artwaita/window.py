"""Main window: gallery and favorites views, search and navigation."""

from __future__ import annotations

import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GObject, Gio, Gtk

from . import data, glossary
from . import semantic as sem
from .detail import DetailPage
from .i18n import _, format_number, ngettext
from .model import ArtworkItem, CatalogModel
from .museums import museum_name
from .museumsync import MISSING
from .settings import enabled_museums
from .sync import ERROR, OFFLINE, PAUSED, SYNCING, WAITING
from .widgets import ArtworkGrid, make_spinner

# Adw.ShortcutsDialog appeared in libadwaita 1.8; older versions simply have no such menu item.
HAS_SHORTCUTS_DIALOG = hasattr(Adw, "ShortcutsDialog")

STYLES_REFRESH_S = 10  # how often the list of styles is rebuilt while the collection is downloading


class ArtwaitaWindow(Adw.ApplicationWindow):
    def __init__(self, application, catalog, favorites, loader, sync, settings, semantic=None, museum_sync=None):
        super().__init__(application=application, title="Artwaita", default_width=1040, default_height=740)
        self.semantic = semantic  # search by description; None where the application has none
        self._semantic_key = None  # what the last request for a ranking was made for
        self._was_searchable = False
        self.catalog = catalog
        self.favorites = favorites
        self.loader = loader
        self.sync = sync
        self.museum_sync = museum_sync  # the museums that come from snapshots alone
        self.settings = settings
        self._museum_keys: tuple[str, ...] = ()  # what the museum dropdown lists after "All Museums"
        self.model = CatalogModel(catalog)
        self.favorites_store = Gio.ListStore.new(ArtworkItem)
        self._styles: list[str] = []
        self._styles_updated = 0.0
        self._updating_styles = False
        self._connections: list[tuple[GObject.Object, int]] = []
        self.set_size_request(360, 294)

        self._build_ui()
        self._build_actions()
        self._build_breakpoint()

        self._connect(favorites, "changed", self._on_favorites_changed)
        self._connect(sync, "added", self._on_sync_added)
        self._connect(sync, "removed", self._on_sync_removed)
        self._connect(sync, "state-changed", self._on_sync_state)
        self._connect(settings, "changed", self._on_setting_changed)
        if museum_sync is not None:
            self._connect(museum_sync, "added", self._on_sync_added)
            self._connect(museum_sync, "removed", self._on_sync_removed)
            self._connect(museum_sync, "state-changed", self._on_sync_state)
        if semantic is not None:
            self._connect(semantic, "state-changed", self._on_semantic_state)
        self.connect("destroy", self._disconnect_all)

        self.update_museums()
        self.update_styles()
        self.refresh()
        self._update_sync_status()

    def _connect(self, obj: GObject.Object, signal: str, callback) -> None:
        self._connections.append((obj, obj.connect(signal, callback)))

    def _disconnect_all(self, *_args) -> None:
        for obj, handler in self._connections:
            obj.disconnect(handler)
        self._connections.clear()

    # ---- construction ---------------------------------------------------------

    def _build_ui(self) -> None:
        # Gallery page: style filter + count, then the grid.
        self.gallery = ArtworkGrid(self.favorites, self.loader, self.model)
        self.gallery.connect("open", self._open_artwork)
        self.gallery.clear_button.connect("clicked", self._clear_filters)

        self.style_model = Gtk.StringList.new([_("All Styles")])
        self.style_dropdown = Gtk.DropDown(
            model=self.style_model,
            enable_search=True,
            expression=Gtk.PropertyExpression.new(Gtk.StringObject, None, "string"),
        )
        self.style_dropdown.set_tooltip_text(_("Filter by style"))
        self.style_dropdown.connect("notify::selected", self._on_style_selected)
        self.museum_model = Gtk.StringList.new([_("All Museums")])
        self.museum_dropdown = Gtk.DropDown(model=self.museum_model, visible=False)
        self.museum_dropdown.set_tooltip_text(_("Filter by museum"))
        self.museum_dropdown.connect("notify::selected", self._on_museum_selected)
        self.count_label = Gtk.Label(hexpand=True, xalign=1)
        self.count_label.add_css_class("dimmed")
        filter_row = Gtk.Box(spacing=12)
        filter_row.set_margin_start(12)
        filter_row.set_margin_end(12)
        filter_row.set_margin_top(6)
        filter_row.set_margin_bottom(6)
        # On a narrow window the two filters stand one above the other (see _build_breakpoint).
        self.filter_box = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER)
        self.filter_box.append(self.museum_dropdown)
        self.filter_box.append(self.style_dropdown)
        filter_row.append(self.filter_box)
        filter_row.append(self.count_label)

        # What the download of the collection is doing, shown only when there is something to say.
        self.sync_spinner = make_spinner()  # animates whenever it is visible
        self.sync_label = Gtk.Label(xalign=0, wrap=True, hexpand=True)
        self.sync_label.add_css_class("caption")
        self.sync_label.add_css_class("dimmed")
        self.sync_row = Gtk.Box(spacing=8, visible=False)
        self.sync_row.set_margin_start(12)
        self.sync_row.set_margin_end(12)
        self.sync_row.set_margin_bottom(6)
        self.sync_row.append(self.sync_spinner)
        self.sync_row.append(self.sync_label)

        top = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        top.append(filter_row)
        top.append(self.sync_row)
        gallery_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        gallery_page.append(Adw.Clamp(maximum_size=1240, tightening_threshold=900, child=top))
        self.gallery.set_vexpand(True)
        gallery_page.append(self.gallery)

        self.favorites_grid = ArtworkGrid(self.favorites, self.loader, self.favorites_store)
        self.favorites_grid.connect("open", self._open_artwork)

        self.stack = Adw.ViewStack()
        self.gallery_page = self.stack.add_titled_with_icon(gallery_page, "gallery", _("Gallery"), "image-x-generic-symbolic")
        self.favorites_page = self.stack.add_titled_with_icon(
            self.favorites_grid, "favorites", _("Favorites"), "starred-symbolic"
        )

        # Header bar.
        self.switcher = Adw.ViewSwitcher(stack=self.stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        self.search_button = Gtk.ToggleButton(icon_name="system-search-symbolic", tooltip_text=_("Search (Ctrl+F)"))
        menu = Gio.Menu()
        collection = Gio.Menu()
        collection.append(_("Refresh Collection"), "app.refresh-catalog")
        collection.append(_("Preferences"), "app.preferences")
        menu.append_section(None, collection)
        app_section = Gio.Menu()
        if HAS_SHORTCUTS_DIALOG:
            app_section.append(_("Keyboard Shortcuts"), "win.show-shortcuts")
        app_section.append(_("About Artwaita"), "app.about")
        app_section.append(_("Quit"), "app.quit")
        menu.append_section(None, app_section)
        menu_button = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu, primary=True, tooltip_text=_("Main Menu"))
        # On a narrow window the switcher moves to the bottom bar; the header then shows the name of the app.
        self.window_title = Adw.WindowTitle(title="Artwaita", visible=False)
        title_box = Gtk.Box(halign=Gtk.Align.CENTER)
        title_box.append(self.switcher)
        title_box.append(self.window_title)
        header = Adw.HeaderBar(title_widget=title_box)
        header.pack_start(self.search_button)
        header.pack_end(menu_button)

        # Search bar.
        self.search_entry = Gtk.SearchEntry(placeholder_text=_("Search title, artist, style…"), hexpand=True)
        self.search_entry.connect("search-changed", lambda *_: self.refresh())
        self.search_bar = Gtk.SearchBar(child=Adw.Clamp(maximum_size=560, child=self.search_entry))
        self.search_bar.connect_entry(self.search_entry)
        self.search_button.bind_property(
            "active", self.search_bar, "search-mode-enabled", GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE
        )

        self.switcher_bar = Adw.ViewSwitcherBar(stack=self.stack)
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        toolbar.add_top_bar(self.search_bar)
        # The invitation to try search by description: under the search field, where the user is when it matters.
        self.semantic_banner = Adw.Banner(title="", revealed=False)
        self.semantic_banner.connect("button-clicked", self._on_semantic_banner)
        self.search_bar.connect("notify::search-mode-enabled", lambda *_: self._update_semantic_banner())
        toolbar.add_top_bar(self.semantic_banner)
        toolbar.set_content(self.stack)
        toolbar.add_bottom_bar(self.switcher_bar)
        self.search_bar.set_key_capture_widget(toolbar)

        self.nav = Adw.NavigationView()
        self.nav.add(Adw.NavigationPage(child=toolbar, title="Artwaita", tag="main"))
        self.toasts = Adw.ToastOverlay(child=self.nav)
        self.set_content(self.toasts)
        self._update_semantic_banner()  # the invitation is there from the first moment, not once a search is opened

    def _build_actions(self) -> None:
        def add(name, callback):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", callback)
            self.add_action(action)

        add("toggle-search", lambda *_: self.search_button.set_active(not self.search_button.get_active()))
        add("show-gallery", lambda *_: self.stack.set_visible_child_name("gallery"))
        add("show-favorites", lambda *_: self.stack.set_visible_child_name("favorites"))
        if HAS_SHORTCUTS_DIALOG:
            add("show-shortcuts", lambda *_: self._show_shortcuts())

    def _show_shortcuts(self) -> None:
        def section(title, *items):
            result = Adw.ShortcutsSection.new(title)
            for item in items:
                result.add(item)
            return result

        by_action = Adw.ShortcutsItem.new_from_action  # the key is read from the action, so it is always up to date
        by_key = Adw.ShortcutsItem.new
        dialog = Adw.ShortcutsDialog()
        dialog.add(
            section(
                _("General"),
                by_action(_("Search"), "win.toggle-search"),
                by_action(_("Show Gallery"), "win.show-gallery"),
                by_action(_("Show Favorites"), "win.show-favorites"),
                by_action(_("Preferences"), "app.preferences"),
                by_action(_("Quit"), "app.quit"),
            )
        )
        dialog.add(
            section(
                _("Artwork"),
                by_key(_("View Full Screen"), "F11"),
                by_key(_("Leave Full Screen"), "Escape"),
                by_key(_("Zoom In"), "plus"),
                by_key(_("Zoom Out"), "minus"),
                by_key(_("Fit to Window"), "0"),
            )
        )
        dialog.present(self)

    def _build_breakpoint(self) -> None:
        # Narrow windows (phones): move the view switcher to the bottom.
        breakpoint_ = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 550sp"))
        breakpoint_.add_setter(self.switcher_bar, "reveal", True)
        breakpoint_.add_setter(self.switcher, "visible", False)
        breakpoint_.add_setter(self.window_title, "visible", True)
        breakpoint_.add_setter(self.filter_box, "orientation", Gtk.Orientation.VERTICAL)
        self.add_breakpoint(breakpoint_)

    # ---- state that survives a change of language -------------------------------

    def save_state(self) -> dict:
        return {
            "page": self.stack.get_visible_child_name(),
            "query": self.search_entry.get_text(),
            "style": self.selected_style(),
            "museum": self.selected_museum(),
            "search_open": self.search_button.get_active(),
            "artwork": self.open_artwork(),
        }

    def open_artwork(self):
        """The work whose page is on top, or None."""
        page = self.nav.get_visible_page()
        return page.art if isinstance(page, DetailPage) else None

    def restore_state(self, state: dict) -> None:
        self.stack.set_visible_child_name(state.get("page") or "gallery")
        museum = state.get("museum")
        if museum in self._museum_keys:
            self.museum_dropdown.set_selected(self._museum_keys.index(museum) + 1)
        style = state.get("style")
        if style in self._styles:
            self.style_dropdown.set_selected(self._styles.index(style) + 1)
        self.search_button.set_active(bool(state.get("search_open")))
        self.search_entry.set_text(state.get("query") or "")
        self.refresh()
        if state.get("artwork") is not None:
            self._open_artwork(None, state["artwork"])

    # ---- behaviour ------------------------------------------------------------

    def selected_style(self) -> str | None:
        index = self.style_dropdown.get_selected()
        if index == Gtk.INVALID_LIST_POSITION or index == 0 or index > len(self._styles):
            return None
        return self._styles[index - 1]

    def public_only(self) -> bool:
        return bool(self.settings.get("public_domain_only"))

    # ---- museums ----------------------------------------------------------------------

    def selected_museum(self) -> str | None:
        index = self.museum_dropdown.get_selected()
        if index == Gtk.INVALID_LIST_POSITION or index == 0 or index > len(self._museum_keys):
            return None
        return self._museum_keys[index - 1]

    def shown_museums(self) -> tuple[str, ...] | None:
        """The museums whose works the gallery lists; None if nothing has to be left out."""
        if self.selected_museum():
            return (self.selected_museum(),)
        on = enabled_museums(self.settings)
        return on if self.catalog.narrows(on) else None

    def update_museums(self) -> None:
        """The dropdown lists the museums that are switched on; with one there is nothing to choose."""
        keys = enabled_museums(self.settings)
        selected = self.selected_museum()
        self._updating_styles = True
        try:
            self._museum_keys = keys
            names = [museum_name(key) for key in keys]
            self.museum_model.splice(0, self.museum_model.get_n_items(), [_("All Museums"), *names])
            self.museum_dropdown.set_selected(keys.index(selected) + 1 if selected in keys else 0)
            self.museum_dropdown.set_visible(len(keys) > 1)
        finally:
            self._updating_styles = False

    def _on_museum_selected(self, *_args) -> None:
        if not self._updating_styles:
            self.update_styles()  # every museum has its own names for styles
            self.refresh()

    def update_styles(self) -> None:
        """Bring the style list up to date with the catalog, keeping the selection."""
        styles = self.catalog.styles(self.public_only(), self.shown_museums())
        self._styles_updated = time.monotonic()
        if styles == self._styles:
            return
        selected = self.selected_style()
        self._updating_styles = True
        try:
            self._styles = styles
            labels = [glossary.translate("style", style) for style in styles]  # the filter itself keeps the English name
            self.style_model.splice(0, self.style_model.get_n_items(), [_("All Styles"), *labels])
            self.style_dropdown.set_selected(styles.index(selected) + 1 if selected in styles else 0)
        finally:
            self._updating_styles = False
        if selected and selected not in styles:
            self.refresh()

    def _on_style_selected(self, *_args) -> None:
        if not self._updating_styles:
            self.refresh()

    def refresh(self) -> None:
        query = self.search_entry.get_text()
        style = self.selected_style()

        if self.model.set_filter(query, style, self.public_only(), self.shown_museums()):
            self.gallery.scroll_to_top()
        if query.strip() or style or self.selected_museum():
            empty = ("system-search-symbolic", _("No Results"), _("Try a different search or style."))
        else:
            empty = ("image-x-generic-symbolic", _("No Artworks"), _("The collection is empty."))
        self.gallery.set_empty(empty, offer_clear=True)
        self._update_count()
        self._request_ranking(query, style)

        by_id = self.catalog.get_many(self.favorites.ids())
        saved = data.search([by_id[i] for i in self.favorites.ids() if i in by_id], query)
        if query.strip():
            fav_empty = ("system-search-symbolic", _("No Results"), _("None of your favorites match this search."))
        else:
            fav_empty = ("starred-symbolic", _("No Favorites Yet"), _("Tap the star on an artwork to keep it here."))
        self.favorites_grid.set_empty(fav_empty)
        self.favorites_store.splice(0, self.favorites_store.get_n_items(), [ArtworkItem(a) for a in saved])
        self.favorites_page.set_badge_number(len(self.favorites))

    # ---- search by description ----------------------------------------------------------

    def _request_ranking(self, query: str, style: str | None) -> None:
        """Ask for the works that fit the meaning of the query. What the words find is shown at once; the ranking
        replaces it when it arrives (the first one after a start takes a moment: the model is loaded)."""
        if self.semantic is None:
            return
        words = query.strip()
        museums = self.shown_museums()
        key = (words, style, self.public_only(), museums, self.model.generation)
        if key == self._semantic_key:
            return
        self._semantic_key = key
        if not words:
            return

        def deliver(ids) -> None:
            if ids is None or key != self._semantic_key:
                return  # failed, or the user has typed something else since
            self.model.set_ranking(ids)
            self.gallery.scroll_to_top()
            self._update_count()

        self.semantic.search(words, style, self.public_only(), deliver, museums)

    def _on_semantic_state(self, *_args) -> None:
        self._update_sync_status()
        self._update_semantic_banner()
        searchable = self.semantic.searchable
        if searchable != self._was_searchable:
            self._was_searchable = searchable
            if searchable:
                self._semantic_key = None  # a query that was typed before the first vectors existed is asked again
            else:
                self.model.set_ranking(None)
            self.refresh()

    def _update_semantic_banner(self) -> None:
        s = self.semantic
        show = (
            s is not None
            and s.available
            and (
                (s.state == sem.OFF and not self.settings.get("semantic_declined"))
                or s.state in (sem.ERROR, sem.PAUSED)
            )
        )
        if show:
            if s.state == sem.OFF:
                title = _("New: search by description. Say what you want to see, in any language.")
                label = _("Turn On ({size} MB)").format(size=s.model_megabytes)
            else:
                title = s.status_text()
                label = _("Try Again") if s.state == sem.ERROR else _("Download Now")
            self.semantic_banner.set_title(title)
            self.semantic_banner.set_button_label(label)
        self.semantic_banner.set_revealed(bool(show))

    def _on_semantic_banner(self, *_args) -> None:
        if self.semantic.state == sem.OFF:
            self.semantic.enable()
        else:
            self.semantic.retry()

    def _update_count(self) -> None:
        n = self.model.count
        self.count_label.set_text(ngettext("{n} artwork", "{n} artworks", n).format(n=format_number(n)))

    def _clear_filters(self, *_args) -> None:
        self.search_entry.set_text("")
        self.style_dropdown.set_selected(0)
        self.museum_dropdown.set_selected(0)
        self.refresh()

    def _on_favorites_changed(self, *_args) -> None:
        self.gallery.sync_stars()
        self.refresh()

    def _on_setting_changed(self, _settings, key: str) -> None:
        if key == "public_domain_only":
            self.update_styles()
            self.refresh()
        elif key == "museums":
            self.update_museums()
            self.update_styles()
            self.refresh()
            self._update_sync_status()

    # ---- the download of the collection ---------------------------------------------

    def _on_sync_added(self, _sync, _new: int) -> None:
        self.model.catch_up()
        self._update_count()
        if time.monotonic() - self._styles_updated > STYLES_REFRESH_S:
            self.update_styles()

    def _on_sync_removed(self, _sync, _gone: int) -> None:
        """Works that the museum withdrew left the catalog: read the list again."""
        self.model.reload()
        self.update_styles()
        self.refresh()

    def _on_sync_state(self, *_args) -> None:
        self._update_sync_status()
        if not self.sync.active and not (self.museum_sync and self.museum_sync.active):
            self.update_styles()

    def _update_sync_status(self) -> None:
        sync = self.sync
        text, busy = "", False
        if sync.state == SYNCING:
            busy = True
            fraction = sync.fraction
            if sync.mode == "refresh":
                text = _("Checking for new works…")
            elif fraction is None:
                text = _("Downloading the collection…")
            else:
                text = _("Downloading the collection… {percent}%").format(percent=int(fraction * 100))
        elif sync.state == WAITING:
            text = _("The full collection can’t be downloaded yet. Trying again later.")
        elif sync.state == PAUSED:
            text = _("Paused on a metered connection. Choose Refresh Collection to download now.")
        elif sync.state == OFFLINE:
            text = _("Offline. Showing the works saved on this device.")
        elif sync.state == ERROR:
            text = _("Couldn’t update the collection. Showing the works saved on this device.")
        downloading = sync.state == SYNCING
        museum_text = self._museum_status_text()
        if museum_text:
            museums = self.museum_sync
            downloading = downloading or museums.state == SYNCING
            busy = busy or museums.state == SYNCING
            if not text:
                text = museum_text
            elif museums.state == SYNCING and sync.state == SYNCING:
                text = _("{first} · {second}").format(first=text, second=museum_text)
        semantic = self.semantic
        if semantic is not None and semantic.state in (sem.DOWNLOADING, sem.PAUSED, sem.ERROR) and semantic.status_text():
            # The person has just asked for the model: what happens to it is not left behind the collection's progress.
            text, busy = semantic.status_text(), semantic.state == sem.DOWNLOADING
        elif downloading and semantic is not None and semantic.state == sem.PREPARING:
            # Both take minutes and run side by side: neither should look as if it had not started.
            text = _("{first} · {second}").format(first=text, second=semantic.status_text())
        elif not text and semantic is not None:  # nothing to say about the collection: the search model may have
            text = semantic.status_text()
            busy = semantic.state in (sem.DOWNLOADING, sem.PREPARING)
        self.sync_label.set_text(text)
        self.sync_spinner.set_visible(busy)
        self.sync_row.set_visible(bool(text))

    def _museum_status_text(self) -> str:
        museums = self.museum_sync
        if museums is None or not museums.museum:
            return ""
        name = museum_name(museums.museum)
        if museums.state == SYNCING:
            fraction = museums.fraction
            if fraction is None:
                return _("Downloading {museum}…").format(museum=name)
            return _("Downloading {museum}… {percent}%").format(museum=name, percent=int(fraction * 100))
        if museums.state == PAUSED:
            return _("Paused on a metered connection. Choose Refresh Collection to download now.")
        if museums.state == OFFLINE:
            return _("Offline. Showing the works saved on this device.")
        if museums.state == MISSING:
            return _("{museum} isn’t available for download yet.").format(museum=name)
        if museums.state == ERROR:
            return _("Couldn’t download {museum}.").format(museum=name)
        return ""

    # ---- navigation -------------------------------------------------------------

    def _open_artwork(self, _grid, art) -> None:
        if self.nav.get_visible_page().get_tag() != "main":
            return  # already showing an artwork (e.g. a double click)
        self.nav.push(DetailPage(art, self.favorites, self.loader))

    def add_toast(self, toast: Adw.Toast) -> None:
        self.toasts.add_toast(toast)
