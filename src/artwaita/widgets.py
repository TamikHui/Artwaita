"""Reusable widgets: thumbnail, image with loading state, card and grid."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Graphene", "1.0")
gi.require_version("Gsk", "4.0")

from gi.repository import Adw, Gio, GObject, Graphene, Gsk, Gtk, Pango

from .data import THUMB_WIDTH, Artwork
from .i18n import _

CARD_THUMB_SIZE = (240, 200)  # minimum width and constant height of the picture area in a grid card
CARD_THUMB_PADDING = 8  # space between the picture and the edge of its area


def make_spinner(**props) -> Gtk.Widget:
    """A spinner that animates whenever it is on screen.

    Adw.Spinner exists since libadwaita 1.6; on 1.5 (Ubuntu 24.04 LTS) a Gtk.Spinner does the same job, started
    when it is mapped and stopped when it is not, so that a hidden one costs nothing."""
    if hasattr(Adw, "Spinner"):
        return Adw.Spinner(**props)
    spinner = Gtk.Spinner(**props)
    spinner.connect("map", lambda s: s.start())
    spinner.connect("unmap", lambda s: s.stop())
    return spinner


class Thumbnail(Gtk.Widget):
    """Draws a texture in one of three ways, always at a size set by configuration only.

    - fit="cover":  fills a fixed area, cropping the edges.
    - fit="contain": fitted to its width, the height follows the picture's ratio.
    - fit="contain" with fixed=True: the whole picture inside a fixed area, like a
      mounted print (the rest of the area shows the .artwork-thumb background).

    `padding` keeps the picture that many pixels away from the edges.

    Gtk.Picture reports the texture size as its natural size, which makes grid
    cells uneven. This widget has a size that depends only on how it is configured.
    """

    __gtype_name__ = "ArtwaitaThumbnail"

    def __init__(
        self,
        fit: str = "cover",
        size: tuple[int, int] = (260, 180),
        ratio: float = 1.0,
        max_height: int = 460,
        fixed: bool = False,
        padding: int = 0,
    ):
        super().__init__()
        self._fit = fit
        self._fixed = fixed or fit == "cover"
        self._padding = padding
        self._size = size
        self._ratio = ratio if ratio > 0 else 1.0
        self._max_height = max_height
        self._texture = None
        self.set_overflow(Gtk.Overflow.HIDDEN)
        self.add_css_class("artwork-thumb")

    def set_texture(self, texture) -> None:
        self._texture = texture
        self.queue_draw()

    def has_texture(self) -> bool:
        return self._texture is not None

    def do_get_request_mode(self):
        if self._fixed:
            return Gtk.SizeRequestMode.CONSTANT_SIZE
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, orientation, for_size):
        if self._fixed:
            value = self._size[0 if orientation == Gtk.Orientation.HORIZONTAL else 1]
            return value, value, -1, -1
        if orientation == Gtk.Orientation.HORIZONTAL:
            return 120, 640, -1, -1
        width = for_size if for_size > 0 else 640
        height = max(120, min(self._max_height, int(width / self._ratio)))
        return height, height, -1, -1

    def picture_rect(self, w: int, h: int, tw: int, th: int) -> tuple[float, float, float, float] | None:
        """Where a tw×th texture is drawn inside a w×h widget: (x, y, width, height)."""
        pad = self._padding
        iw, ih = w - 2 * pad, h - 2 * pad
        if not (iw > 0 and ih > 0 and tw > 0 and th > 0):
            return None
        pick = max if self._fit == "cover" else min
        scale = pick(iw / tw, ih / th)
        dw, dh = tw * scale, th * scale
        return pad + (iw - dw) / 2, pad + (ih - dh) / 2, dw, dh

    def do_snapshot(self, snapshot):
        texture = self._texture
        if texture is None:
            return
        placed = self.picture_rect(self.get_width(), self.get_height(), texture.get_width(), texture.get_height())
        if placed is None:
            return
        rect = Graphene.Rect().init(*placed)
        snapshot.append_scaled_texture(texture, Gsk.ScalingFilter.TRILINEAR, rect)


class ArtImage(Gtk.Overlay):
    """A Thumbnail plus a spinner while loading and an icon if loading fails."""

    def __init__(
        self,
        fit: str = "cover",
        size: tuple[int, int] = (260, 180),
        ratio: float = 1.0,
        fixed: bool = False,
        padding: int = 0,
    ):
        super().__init__()
        self.thumb = Thumbnail(fit=fit, size=size, ratio=ratio, fixed=fixed, padding=padding)
        self.set_child(self.thumb)
        self._spinner = make_spinner(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER, can_target=False)
        self._spinner.set_size_request(24, 24)
        self._error = Gtk.Image(
            icon_name="image-missing-symbolic",
            pixel_size=32,
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.CENTER,
            visible=False,
            can_target=False,
        )
        self._error.add_css_class("dimmed")
        self.add_overlay(self._spinner)
        self.add_overlay(self._error)
        self.state = "loading"  # "loading" | "ready" | "failed"
        self._token = 0
        self._withdraw = None  # withdraws the request that is on its way

    def cancel(self) -> None:
        """Stop waiting for a picture that is on its way (it is not needed any more)."""
        self._token += 1
        if self._withdraw is not None:
            self._withdraw()
            self._withdraw = None

    def reset(self) -> None:
        """Forget the picture (and ignore a load that is still on its way)."""
        self.cancel()
        self.state = "loading"
        self.thumb.set_texture(None)
        self._error.set_visible(False)
        self._spinner.set_visible(True)

    def load(self, loader, image_id: str, width: int, upgrade_width: int | None = None) -> None:
        """Shows the picture `width` px wide; if `upgrade_width` is larger, it replaces it when it arrives
        (and if it never does, the first one stays: the picture is shown either way)."""
        self.cancel()
        token = self._token
        self.state = "loading"
        self.thumb.set_texture(None)  # a recycled card must not show the previous picture
        self._error.set_visible(False)
        self._spinner.set_visible(True)

        def upgraded(texture):
            if token != self._token:
                return
            self._withdraw = None
            if texture is not None:
                self.thumb.set_texture(texture)

        answered = False  # the loader may call back before load() returns (a picture that is in memory)

        def done(texture):
            nonlocal answered
            answered = True
            if token != self._token:
                return
            self._withdraw = None
            self._spinner.set_visible(False)
            if texture is None:
                self.state = "failed"
                self._error.set_visible(True)
            else:
                self.state = "ready"
                self.thumb.set_texture(texture)
                if upgrade_width is not None and upgrade_width > width:
                    self._withdraw = loader.load(image_id, upgrade_width, upgraded)

        withdraw = loader.load(image_id, width, done)
        if not answered:  # otherwise done() has already stored the handle of the larger picture; keep that one
            self._withdraw = withdraw


class ArtworkCard(Gtk.Overlay):
    """A card in the grid. Cards are recycled: bind() shows another work in the same widget."""

    def __init__(self, favorites, loader):
        super().__init__()
        self.art: Artwork | None = None
        self._favorites = favorites
        self._loader = loader
        self._syncing = False
        self._load_pending = False  # a picture is wanted but the card is not on the screen yet
        self.connect("map", self._on_map)
        self.connect("unmap", self._on_unmap)
        self.set_margin_start(6)
        self.set_margin_end(6)
        self.set_margin_top(6)
        self.set_margin_bottom(6)

        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        card.add_css_class("card")
        card.add_css_class("activatable")
        card.add_css_class("artwork-card")
        card.set_overflow(Gtk.Overflow.HIDDEN)  # the picture area has square corners; the card does not

        # The whole picture, never cropped, in an area of constant size so grid rows stay even.
        self.image = ArtImage(fit="contain", size=CARD_THUMB_SIZE, fixed=True, padding=CARD_THUMB_PADDING)
        self.image.thumb.set_hexpand(True)
        card.append(self.image)

        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        text.set_margin_start(12)
        text.set_margin_end(12)
        text.set_margin_top(10)
        text.set_margin_bottom(10)
        self.title = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, max_width_chars=1, hexpand=True)
        self.title.add_css_class("heading")
        self.artist = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, max_width_chars=1, hexpand=True)
        self.artist.add_css_class("caption")
        self.artist.add_css_class("dimmed")
        text.append(self.title)
        text.append(self.artist)
        card.append(text)
        self.set_child(card)

        self.star = Gtk.ToggleButton(halign=Gtk.Align.END, valign=Gtk.Align.START, margin_top=8, margin_end=8)
        self.star.add_css_class("circular")
        self.star.add_css_class("osd")
        self.star.connect("toggled", self._on_toggled)
        self.add_overlay(self.star)

    def bind(self, art: Artwork) -> None:
        self.art = art
        self.title.set_label(art.title)
        self.artist.set_label(art.artist)
        self.set_tooltip_text(f"{art.title} — {art.artist}" if art.artist else art.title)
        self.update_property([Gtk.AccessibleProperty.LABEL], [f"{art.title}, {art.artist}"])
        self.image.reset()
        self._load_pending = True
        if self.get_mapped():
            self._start_image()
        self.sync_star()

    def unbind(self) -> None:
        self.art = None
        self._load_pending = False
        self.image.reset()

    # Pictures are fetched only for cards that can be seen: the grid keeps a few extra
    # cards ready beyond the edges of the window, and those must not cost downloads.
    def _start_image(self) -> None:
        self._load_pending = False
        self.image.load(self._loader, self.art.picture, THUMB_WIDTH)

    def _on_map(self, *_args) -> None:
        if self._load_pending and self.art is not None:
            self._start_image()

    def _on_unmap(self, *_args) -> None:
        if self.art is not None and self.image.state == "loading":
            self.image.cancel()
            self._load_pending = True

    def sync_star(self) -> None:
        if self.art is None:
            return
        state = self._favorites.is_favorite(self.art.id)
        self._syncing = True
        try:
            if self.star.get_active() != state:
                self.star.set_active(state)
        finally:
            self._syncing = False
        self._update_star_look(state)

    def _update_star_look(self, state: bool) -> None:
        self.star.set_icon_name("starred-symbolic" if state else "non-starred-symbolic")
        label = _("Remove from Favorites") if state else _("Add to Favorites")
        self.star.set_tooltip_text(label)
        self.star.update_property([Gtk.AccessibleProperty.LABEL], [label])

    def _on_toggled(self, button) -> None:
        if self._syncing or self.art is None:
            return
        self._favorites.set_favorite(self.art.id, button.get_active())
        self._update_star_look(button.get_active())


class ArtworkGrid(Gtk.Stack):
    """A scrolling grid of cards, or a status page when there is nothing to show.

    The grid is virtual: only the cards that are on the screen exist, whatever the
    size of the model, which is what makes a list of 130,000 works possible.
    """

    __gsignals__ = {"open": (GObject.SignalFlags.RUN_FIRST, None, (object,))}

    def __init__(self, favorites, loader, model: Gio.ListModel):
        super().__init__()
        self._favorites = favorites
        self._loader = loader
        self._model = model
        self._bound: set[ArtworkCard] = set()

        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self._on_setup)
        factory.connect("bind", self._on_bind)
        factory.connect("unbind", self._on_unbind)
        self.view = Gtk.GridView(
            model=Gtk.NoSelection(model=model),
            factory=factory,
            min_columns=1,
            max_columns=5,
            single_click_activate=True,
        )
        self.view.add_css_class("artwork-grid")
        self.view.set_margin_start(6)
        self.view.set_margin_end(6)
        self.view.set_margin_top(0)
        self.view.set_margin_bottom(12)
        self.view.connect("activate", self._on_activate)
        # ClampScrollable keeps the grid scrollable (and so virtual) while limiting its width.
        clamp = Adw.ClampScrollable(maximum_size=1240, tightening_threshold=900, child=self.view)
        self.scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, child=clamp)
        self.add_named(self.scroller, "grid")

        self.status = Adw.StatusPage()
        self.clear_button = Gtk.Button(label=_("Clear Filters"), halign=Gtk.Align.CENTER)
        self.clear_button.add_css_class("pill")
        self.clear_button.add_css_class("suggested-action")
        self.status.set_child(self.clear_button)
        self.add_named(self.status, "empty")

        model.connect("items-changed", self._on_items_changed)
        self._update_page()

    # ---- virtual grid -----------------------------------------------------------

    def _on_setup(self, _factory, list_item) -> None:
        list_item.set_child(ArtworkCard(self._favorites, self._loader))

    def _on_bind(self, _factory, list_item) -> None:
        card = list_item.get_child()
        item = list_item.get_item()
        if item is None:
            return
        card.bind(item.art)
        self._bound.add(card)

    def _on_unbind(self, _factory, list_item) -> None:
        card = list_item.get_child()
        card.unbind()
        self._bound.discard(card)

    def _on_activate(self, _view, position: int) -> None:
        item = self._model.get_item(position)
        if item is not None:
            self.emit("open", item.art)

    # ---- state ------------------------------------------------------------------

    def _on_items_changed(self, *_args) -> None:
        self._update_page()

    def _update_page(self) -> None:
        self.set_visible_child_name("grid" if self._model.get_n_items() else "empty")

    def set_empty(self, empty: tuple[str, str, str], offer_clear: bool = False) -> None:
        """`empty` is (icon, title, description), shown when the model has no items."""
        icon, title, description = empty
        self.status.set_icon_name(icon)
        self.status.set_title(title)
        self.status.set_description(description)
        self.clear_button.set_visible(offer_clear)

    def sync_stars(self) -> None:
        for card in list(self._bound):
            card.sync_star()

    def card_count(self) -> int:
        """How many cards exist (not how many works there are)."""
        return len(self._bound)

    def scroll_to_top(self) -> None:
        if self._model.get_n_items():
            self.view.scroll_to(0, Gtk.ListScrollFlags.NONE, None)
