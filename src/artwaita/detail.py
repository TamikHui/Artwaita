"""Detail page for a single artwork."""

from __future__ import annotations

import weakref

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from . import data, glossary, sources
from .data import Artwork
from .i18n import _
from .images import WriteError
from .museums import museum_name
from .screen import screen_size
from .viewer import ArtworkViewer
from .widgets import ArtImage


class _FavoritesFollower:
    """Keeps a page's star in step with the favorites, without the favorites keeping the page alive.

    The favorites live as long as the app, so a handler that holds the page would keep every page ever opened.
    This one holds it weakly, and goes when the page is hidden or when the page is gone, whichever is first
    (for example, a window that is rebuilt while a page is open never hides it)."""

    def __init__(self, favorites, page):
        self._favorites = favorites
        ref = weakref.ref(page)

        def changed(*_args):
            target = ref()
            if target is not None:
                target._sync_star()

        self._handler = favorites.connect("changed", changed)
        finalizer = weakref.finalize(page, self.stop)  # `self` does not refer to the page
        finalizer.atexit = False

    @property
    def active(self) -> bool:
        return self._handler != 0

    def stop(self) -> None:
        if self._handler:
            self._favorites.disconnect(self._handler)
            self._handler = 0


class DetailPage(Adw.NavigationPage):
    def __init__(self, art: Artwork, favorites, loader):
        super().__init__(title=art.title)
        self.art = art
        self._favorites = favorites
        self._loader = loader
        self.saving = False
        self._viewer: ArtworkViewer | None = None

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        self.star = Gtk.ToggleButton()
        self.star.connect("toggled", self._on_star_toggled)
        header.pack_end(self.star)
        self.fullscreen_button = Gtk.Button(icon_name="view-fullscreen-symbolic")
        self.fullscreen_button.set_tooltip_text(_("View Full Screen (F11)"))
        self.fullscreen_button.update_property([Gtk.AccessibleProperty.LABEL], [_("View Full Screen")])
        self.fullscreen_button.connect("clicked", lambda *_: self.open_fullscreen())
        header.pack_end(self.fullscreen_button)
        toolbar.add_top_bar(header)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        body.set_margin_top(6)
        body.set_margin_bottom(24)
        body.set_margin_start(12)
        body.set_margin_end(12)

        self.image = ArtImage(fit="contain", ratio=art.ratio)
        self.image.add_css_class("card")
        self.image.set_overflow(Gtk.Overflow.HIDDEN)
        self.image.update_property([Gtk.AccessibleProperty.LABEL], [art.alt or art.title])
        self.image.set_tooltip_text(art.alt or None)
        # On a sharp screen (a scale of 150% or 200%) the small picture would be stretched: the large one follows it.
        screen = screen_size()
        wanted = data.page_width(art, screen.scale if screen else 1.0)
        if wanted > data.VIEW_WIDTH:
            wanted = loader.display_width(art.picture, wanted)
        self.image.load(loader, art.picture, data.VIEW_WIDTH, upgrade_width=wanted if wanted > data.VIEW_WIDTH else None)
        self.image.set_cursor_from_name("zoom-in")
        click = Gtk.GestureClick(button=Gdk.BUTTON_PRIMARY)
        click.connect("released", self._on_image_clicked)
        self.image.add_controller(click)
        body.append(self.image)

        heading = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        title = Gtk.Label(label=art.title, xalign=0, wrap=True)
        title.add_css_class("title-1")
        heading.append(title)
        if art.artist:
            artist = Gtk.Label(label=art.artist, xalign=0, wrap=True)
            artist.add_css_class("dimmed")
            heading.append(artist)
        body.append(heading)

        group = Adw.PreferencesGroup()
        facts = (
            (_("Year"), glossary.translate_date(art.year), art.year),
            (_("Medium"), glossary.translate("medium", art.medium), art.medium),
            (_("Style"), glossary.translate("style", art.style), art.style),
            (_("Origin"), glossary.translate("origin", art.origin), art.origin),
        )
        for name, shown, as_published in facts:
            if shown:
                row = Adw.ActionRow(title=name, subtitle=GLib.markup_escape_text(shown), subtitle_selectable=True)
                row.add_css_class("property")
                if shown != as_published:
                    row.set_tooltip_text(as_published)  # the museum's own words
                group.add(row)
        body.append(group)

        # Side by side when there is room, one under the other on a phone (and with long translations).
        # Homogeneous: otherwise the flow box wants no more room than one button and never uses two columns.
        # A flow box asks for as many columns as max_children_per_line allows, whatever is visible, so a work
        # that cannot be saved (one button) gets one column: otherwise the lone button sits in the left half.
        self.buttons = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE,
            homogeneous=True,
            max_children_per_line=2 if art.public_domain else 1,
            column_spacing=12,
            row_spacing=12,
            halign=Gtk.Align.CENTER,
        )
        buttons = self.buttons
        self.save_button = Gtk.Button(label=_("Save Image…"))
        self.save_button.add_css_class("pill")
        self.save_button.add_css_class("suggested-action")
        self.save_button.connect("clicked", self._on_save_clicked)
        # The museum allows full-size copies of public-domain images only.
        self.save_button.set_visible(art.public_domain)
        museum = sources.SOURCES[art.source]
        name = museum_name(art.source)
        site_button = Gtk.Button(label=_("View on {site}").format(site=museum.site))
        site_button.add_css_class("pill")
        site_button.connect("clicked", self._on_site_clicked)
        buttons.append(self.save_button)
        buttons.append(site_button)
        # The flow box puts each button in a child of its own: that child must not take the keyboard
        # focus (the button does), and it must disappear together with a hidden button.
        child = buttons.get_first_child()
        while child is not None:
            child.set_focusable(False)
            child = child.get_next_sibling()
        self.save_button.get_parent().set_visible(art.public_domain)
        body.append(buttons)

        if art.public_domain:
            credit_text = _("Public domain · {museum}").format(museum=name)
        else:
            credit_text = _(
                "{museum} · This work may be protected by copyright, so its image is shown "
                "in a lower resolution and can’t be saved here."
            ).format(museum=name)
        credit = Gtk.Label(label=credit_text, wrap=True, justify=Gtk.Justification.CENTER)
        credit.add_css_class("caption")
        credit.add_css_class("dimmed")
        body.append(credit)

        clamp = Adw.Clamp(maximum_size=760, tightening_threshold=560, child=body)
        self.scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, child=clamp)
        toolbar.set_content(self.scroller)
        self.set_child(toolbar)

        self._follower = _FavoritesFollower(favorites, self)
        self.connect("hidden", self._on_hidden)
        # Focus the scroll area (arrow keys scroll). Otherwise the first selectable
        # label grabs focus and is highlighted, and focusing a button would scroll the page.
        self.connect("shown", lambda *_: self.scroller.grab_focus())
        shortcuts = Gtk.ShortcutController()
        shortcuts.add_shortcut(
            Gtk.Shortcut.new(
                Gtk.ShortcutTrigger.parse_string("F11"),
                Gtk.CallbackAction.new(lambda *_: self.open_fullscreen() or True),
            )
        )
        self.add_controller(shortcuts)
        self._sync_star()

    # ---- favorites ------------------------------------------------------------

    def _sync_star(self) -> None:
        state = self._favorites.is_favorite(self.art.id)
        if self.star.get_active() != state:
            self.star.set_active(state)
        self._update_star_look(state)

    def _update_star_look(self, state: bool) -> None:
        self.star.set_icon_name("starred-symbolic" if state else "non-starred-symbolic")
        label = _("Remove from Favorites") if state else _("Add to Favorites")
        self.star.set_tooltip_text(label)
        self.star.update_property([Gtk.AccessibleProperty.LABEL], [label])

    def _on_star_toggled(self, button) -> None:
        self._favorites.set_favorite(self.art.id, button.get_active())
        self._update_star_look(button.get_active())

    def _on_hidden(self, *_args) -> None:
        self._follower.stop()

    # ---- full screen ----------------------------------------------------------

    def _on_image_clicked(self, _gesture, n_press, x, y) -> None:
        if n_press == 1 and self.image.contains(x, y):
            self.open_fullscreen()

    def open_fullscreen(self) -> None:
        if self._viewer is not None:
            return  # already open (e.g. a double click)
        viewer = ArtworkViewer(self.get_root(), self.art, self._loader)
        viewer.connect("close-request", self._on_viewer_closed)
        self._viewer = viewer
        viewer.present()

    def _on_viewer_closed(self, *_args) -> bool:
        self._viewer = None
        return False  # let the window close

    # ---- actions --------------------------------------------------------------

    def _toast(self, text: str, button: str | None = None, callback=None, *, window=None) -> None:
        # `window` is the one that was there when the work began (a save takes up to a minute, and the person may
        # have gone back to the gallery since: the page has no root then). Failing that, the page's own root, and
        # then the window of the application that is in front.
        app = Gio.Application.get_default()
        candidates = (window, self.get_root(), app.get_active_window() if isinstance(app, Gtk.Application) else None)
        window = next((w for w in candidates if w is not None and hasattr(w, "add_toast")), None)
        if window is None:
            return
        # The text holds an artwork's title, which may have "&" or "<" in it: it is text, not Pango markup.
        toast = Adw.Toast(title=text, timeout=5, use_markup=False)
        if button and callback:
            toast.set_button_label(button)
            toast.connect("button-clicked", lambda *_: callback())
        window.add_toast(toast)

    def _on_site_clicked(self, _button) -> None:
        launcher = Gtk.UriLauncher.new(self.art.page_url)
        launcher.launch(self.get_root(), None, lambda *_: None)

    def _on_save_clicked(self, _button) -> None:
        dialog = Gtk.FileDialog(title=_("Save Image"), initial_name=f"{data.slugify(self.art.title)}.jpg")
        jpeg = Gtk.FileFilter(name=_("JPEG images"))
        jpeg.add_mime_type("image/jpeg")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(jpeg)
        dialog.set_filters(filters)
        dialog.save(self.get_root(), None, self._on_dialog_done)

    def _on_dialog_done(self, dialog, result) -> None:
        try:
            dest = dialog.save_finish(result)
        except GLib.Error:
            return  # dismissed
        self.save_to(dest)

    def save_to(self, dest: Gio.File) -> None:
        if self.saving or not self.art.public_domain:  # the museum allows full-size copies of public-domain images only
            return
        self.saving = True
        self.save_button.set_sensitive(False)
        self.save_button.set_label(_("Saving…"))
        window = self.get_root()  # the answer is told there even if this page has been left by then
        self._loader.download(
            self.art.picture, data.SAVE_SIZE, dest, lambda error: self._saved(dest, error, window)
        )

    def _saved(self, dest: Gio.File, error: str | None, window=None) -> None:
        self.saving = False
        self.save_button.set_sensitive(True)
        self.save_button.set_label(_("Save Image…"))
        if error:
            if isinstance(error, WriteError):  # the picture came, the place for it did not work: not the connection
                self._toast(
                    _("Couldn’t save the image there. Check that there is enough space and that you may write to that place."),
                    window=window,
                )
            else:
                self._toast(_("Couldn’t save the image. Check your connection and try again."), window=window)
            return

        def show_in_files():
            Gtk.FileLauncher.new(dest).open_containing_folder(window or self.get_root(), None, lambda *_: None)

        self._toast(_("Saved “{title}”").format(title=self.art.title), _("Show in Files"), show_in_files, window=window)
