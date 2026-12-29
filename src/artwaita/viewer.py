"""Full-screen viewer for a single artwork."""

from __future__ import annotations

import math

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, GLib, Gtk

from . import data
from .data import Artwork
from .screen import screen_size
from .widgets import make_spinner

# A click that arrives right after the window opens is the tail of the double click
# that opened it, not a request to leave.
CLICK_GUARD_MS = 400
CURSOR_FIRST_HIDE_MS = 1000  # after opening, the cursor is usually left in the middle of the picture
CURSOR_HIDE_MS = 2000  # later, the cursor disappears after this long without movement
CURSOR_JITTER_PX = 5  # smaller pointer movements (a vibrating desk) are not movements
ZOOM_MAX = 6.0  # times the size at which the whole picture fits the window
ZOOM_STEP = 1.25  # one press of + or -, one notch of Ctrl + mouse wheel
PINCH_GUARD_MS = 300  # a tap this soon after a pinch is the fingers lifting, not a request to leave
DRAG_MIN_PX = 8  # a mouse drag shorter than this is still a click
BUSY_HINT_DELAY_MS = 800  # a larger picture that takes longer than this to arrive is announced by a small sign


class ArtworkViewer(Adw.Window):
    """A black, full-screen window with nothing but the artwork, as large as it fits.

    The detail-page texture is shown at once; the larger one replaces it when it arrives.
    A click (or tap) on the picture, Esc or F11 leave. There are no bars, buttons or text,
    and the mouse cursor hides itself: after a second when the viewer opens, after two seconds
    of stillness later, and at once when a key is pressed. Only a real movement brings it back.

    The picture can be enlarged to look at details: pinch with two fingers, press + or -,
    or hold Ctrl and turn the mouse wheel. An enlarged picture is moved with a finger or by
    dragging with the mouse (or with the wheel); 0 or a tap puts it back to fit the window,
    and one more tap leaves.
    """

    def __init__(self, parent: Gtk.Window | None, art: Artwork, loader):
        super().__init__(title=art.title, modal=True, default_width=1040, default_height=740)
        if parent is not None:
            self.set_transient_for(parent)
        self.art = art
        self._closed = False
        self._cancels: list = []  # withdraw the requests for the pictures, if the viewer closes before they arrive
        self._hide_id = 0
        self._pos: tuple[float, float] | None = None  # latest pointer position
        self._anchor: tuple[float, float] | None = None  # where the pointer rests; jitter is measured from here
        self._preview_done = False
        self._full_done = False  # nothing more is on its way
        self._big_shown = False
        self._loader = loader
        self._full_width = data.FULLSCREEN_WIDTH  # what is asked for; see _on_full
        self._hint_id = 0
        self._opened_at = GLib.get_monotonic_time()
        self._zoom = 1.0
        self._zoom_base = 1.0  # the zoom when the current pinch began
        self._pinch_point: tuple[float, float] | None = None  # the part of the picture under the fingers when it began
        self._pinched_at = 0  # when the last pinch update came
        self._moved = False  # the mouse was dragged since the button went down
        self._drag_start: tuple[float, float] | None = None  # scroll position when a mouse drag began
        self._pending: tuple[float, float, float, float] | None = None  # see _apply_focus
        self._view_size = (0, 0)
        self.add_css_class("artwork-viewer")

        self.picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True, hexpand=True, vexpand=True)
        self.picture.update_property([Gtk.AccessibleProperty.LABEL], [art.alt or art.title])
        self.picture.set_cursor_from_name("zoom-out")

        # Shown only if nothing at all could be loaded; otherwise the screen stays bare.
        self.error_icon = Gtk.Image(
            icon_name="image-missing-symbolic",
            pixel_size=48,
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.CENTER,
            visible=False,
            can_target=False,
        )
        self.error_icon.add_css_class("dimmed")

        # The scrolled window is what moves an enlarged picture (fingers, wheel, touchpad) and
        # shows no scroll bars. When the picture fits, it has nothing to scroll.
        self.scroller = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.EXTERNAL,
            vscrollbar_policy=Gtk.PolicyType.EXTERNAL,
            child=self.picture,
        )
        for adjustment in (self.scroller.get_hadjustment(), self.scroller.get_vadjustment()):
            adjustment.connect("changed", self._on_adjustment_changed)

        # A small sign that a larger picture is on its way. It comes only if the wait is noticeable.
        self.busy_hint = make_spinner(
            halign=Gtk.Align.END,
            valign=Gtk.Align.END,
            margin_end=24,
            margin_bottom=24,
            visible=False,
            can_target=False,
        )
        self.busy_hint.set_size_request(24, 24)
        self.busy_hint.add_css_class("dimmed")

        overlay = Gtk.Overlay(child=self.scroller)
        overlay.add_overlay(self.error_icon)
        overlay.add_overlay(self.busy_hint)
        self.set_content(overlay)

        # The picture fills the whole window, so a click anywhere leaves full screen.
        click = Gtk.GestureClick(button=Gdk.BUTTON_PRIMARY)
        click.connect("released", self._on_clicked)
        self.picture.add_controller(click)

        # Pinch to enlarge. The gesture takes the fingers for itself while it lasts, so the
        # scrolled window does not also start moving the picture.
        pinch = Gtk.GestureZoom()
        pinch.connect("begin", self._on_pinch_begin)
        pinch.connect("scale-changed", self._on_pinch)
        self.scroller.add_controller(pinch)

        # A finger moves the picture through the scrolled window; the mouse needs this.
        drag = Gtk.GestureDrag(button=Gdk.BUTTON_PRIMARY)
        drag.connect("drag-begin", self._on_drag_begin)
        drag.connect("drag-update", self._on_drag_update)
        self.scroller.add_controller(drag)

        wheel = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL)
        wheel.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        wheel.connect("scroll", self._on_wheel)
        self.scroller.add_controller(wheel)

        # Any real pointer movement brings the cursor back; stillness hides it again.
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        overlay.add_controller(motion)

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key_pressed)
        self.add_controller(keys)

        self.connect("close-request", self._on_close_request)

        self.fullscreen()
        self._schedule_hide(CURSOR_FIRST_HIDE_MS)

        self._cancels.append(loader.load(art.picture, data.VIEW_WIDTH, self._on_preview))
        # A big screen asks for more than the standard width, so that the picture is not stretched.
        self._full_width = data.fullscreen_width(art, screen_size(parent))
        if self._full_width > data.VIEW_WIDTH:
            # A wider copy that is saved already (a favorite) is used as it is; a size the museum refuses is skipped.
            self._full_width = loader.display_width(art.picture, self._full_width)
            self._cancels.append(loader.load(art.picture, self._full_width, self._on_full))
            if not self._full_done:
                self._hint_id = GLib.timeout_add(BUSY_HINT_DELAY_MS, self._show_busy_hint)
        else:
            self._full_done = True  # not a public-domain work: the museum offers no larger size

    # ---- image ----------------------------------------------------------------

    def _on_preview(self, texture) -> None:
        self._preview_done = True
        if self._closed:
            return
        if texture is not None and not self._big_shown:
            self.picture.set_paintable(texture)
        self._update_state()

    def _on_full(self, texture) -> None:
        if texture is None and not self._closed and self._full_width > data.FULLSCREEN_WIDTH:
            # The picture made for this big screen was refused or never came; the standard one is still
            # better than the preview.
            self._full_width = data.FULLSCREEN_WIDTH
            self._cancels.append(self._loader.load(self.art.picture, self._full_width, self._on_full))
            return
        self._full_done = True
        if self._closed:
            return
        if texture is not None:
            self._big_shown = True
            self.picture.set_paintable(texture)
        self._update_state()

    def _show_busy_hint(self) -> bool:
        self._hint_id = 0
        if not self._full_done and not self._closed:
            self.busy_hint.set_visible(True)
        return GLib.SOURCE_REMOVE

    def _update_state(self) -> None:
        if self._full_done:
            self.busy_hint.set_visible(False)
        failed = self._preview_done and self._full_done and self.picture.get_paintable() is None
        self.error_icon.set_visible(failed)

    # ---- zoom -----------------------------------------------------------------

    @property
    def zoom(self) -> float:
        """1.0 when the whole picture fits the window; larger when it is enlarged."""
        return self._zoom

    def _fit_size(self) -> tuple[float, float] | None:
        """The size of the picture when it just fits the window, or None while that is not known."""
        view_w, view_h = self.scroller.get_width(), self.scroller.get_height()
        paintable = self.picture.get_paintable()
        if not view_w or not view_h or paintable is None:
            return None
        width, height = paintable.get_intrinsic_width(), paintable.get_intrinsic_height()
        if width <= 0 or height <= 0:
            return None
        scale = min(view_w / width, view_h / height)
        return width * scale, height * scale

    def _point_at(self, x: float, y: float) -> tuple[float, float]:
        """Which part of the picture (0..1 across and down) lies under a point of the window."""
        hadj, vadj = self.scroller.get_hadjustment(), self.scroller.get_vadjustment()
        return (
            (hadj.get_value() + x) / max(hadj.get_upper(), 1.0),
            (vadj.get_value() + y) / max(vadj.get_upper(), 1.0),
        )

    def set_zoom(self, zoom: float, focus: tuple[float, float] | None = None, point: tuple[float, float] | None = None) -> bool:
        """Enlarge the picture, keeping `point` of it (by default what is under `focus`) under `focus`.

        `focus` is a place in the window, by default its centre. Returns False when the picture
        is not there to be enlarged yet.
        """
        fit = self._fit_size()
        if fit is None:
            return False
        zoom = max(1.0, min(ZOOM_MAX, zoom))
        if zoom < 1.001:
            zoom = 1.0
        view_w, view_h = self.scroller.get_width(), self.scroller.get_height()
        self._view_size = (view_w, view_h)
        fx, fy = focus if focus is not None else (view_w / 2, view_h / 2)
        if point is None:
            point = self._point_at(fx, fy)
        self._zoom = zoom
        if zoom == 1.0:
            self.picture.set_size_request(-1, -1)
        else:
            self.picture.set_size_request(round(fit[0] * zoom), round(fit[1] * zoom))
        self._pending = (point[0], point[1], fx, fy)
        self._apply_focus()
        return True

    def zoom_by(self, factor: float, focus: tuple[float, float] | None = None) -> bool:
        return self.set_zoom(self._zoom * factor, focus)

    def reset_zoom(self) -> bool:
        return self.set_zoom(1.0)

    def _apply_focus(self) -> None:
        """Scroll so that the chosen part of the picture is under the chosen place.

        The scrollable size only changes when the window has been laid out again, so this
        waits until the picture has the size that was asked for, and is called again when it has.
        """
        if self._pending is None:
            return
        hadj, vadj = self.scroller.get_hadjustment(), self.scroller.get_vadjustment()
        view_w, view_h = self.scroller.get_width(), self.scroller.get_height()
        if self._zoom == 1.0:
            want_w, want_h = view_w, view_h
        else:
            request_w, request_h = self.picture.get_size_request()
            want_w, want_h = max(request_w, view_w), max(request_h, view_h)
        if abs(hadj.get_upper() - want_w) > 2 or abs(vadj.get_upper() - want_h) > 2:
            return
        px, py, fx, fy = self._pending
        self._pending = None
        hadj.set_value(px * hadj.get_upper() - fx)
        vadj.set_value(py * vadj.get_upper() - fy)

    def _on_adjustment_changed(self, *_args) -> None:
        if self._pending is not None:
            self._apply_focus()
        elif self._zoom > 1.0 and (self.scroller.get_width(), self.scroller.get_height()) != self._view_size:
            self.set_zoom(self._zoom)  # the window changed size (a phone was turned): fit again

    def _on_pinch_begin(self, gesture, _sequence) -> None:
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        self._zoom_base = self._zoom
        ok, x, y = gesture.get_bounding_box_center()
        self._pinch_point = self._point_at(x, y) if ok else None

    def _on_pinch(self, gesture, scale: float) -> None:
        self._pinched_at = GLib.get_monotonic_time()
        ok, x, y = gesture.get_bounding_box_center()
        # The part of the picture that was between the fingers stays between them, so the
        # picture also follows the fingers as they move.
        self.set_zoom(self._zoom_base * scale, (x, y) if ok else None, self._pinch_point)

    def _on_wheel(self, controller, _dx, dy) -> bool:
        if not controller.get_current_event_state() & Gdk.ModifierType.CONTROL_MASK:
            return False  # the wheel alone moves an enlarged picture
        self.zoom_by(ZOOM_STEP ** -dy, self._pos)
        return True

    def _on_drag_begin(self, gesture, _x, _y) -> None:
        self._moved = False
        self._drag_start = None
        device = gesture.get_device()
        if device is not None and device.get_source() == Gdk.InputSource.TOUCHSCREEN:
            gesture.set_state(Gtk.EventSequenceState.DENIED)  # a finger is handled by the scrolled window
            return
        self._drag_start = (self.scroller.get_hadjustment().get_value(), self.scroller.get_vadjustment().get_value())

    def _on_drag_update(self, _gesture, dx: float, dy: float) -> None:
        if self._drag_start is None:
            return
        if math.hypot(dx, dy) >= DRAG_MIN_PX:
            self._moved = True  # this was a drag, so the button going up is not a click
        if self._zoom > 1.0 and self._moved:
            self.scroller.get_hadjustment().set_value(self._drag_start[0] - dx)
            self.scroller.get_vadjustment().set_value(self._drag_start[1] - dy)

    # ---- cursor ---------------------------------------------------------------

    def _set_cursor_visible(self, visible: bool) -> None:
        self.picture.set_cursor_from_name("zoom-out" if visible else "none")

    def _schedule_hide(self, delay_ms: int = CURSOR_HIDE_MS) -> None:
        self._cancel_hide()
        self._hide_id = GLib.timeout_add(delay_ms, self._on_hide_timeout)

    def _cancel_hide(self) -> None:
        if self._hide_id:
            GLib.source_remove(self._hide_id)
            self._hide_id = 0

    def _hide_cursor(self) -> None:
        self._cancel_hide()
        self._anchor = self._pos  # from now on, movement is measured from where the pointer rests
        self._set_cursor_visible(False)

    def _on_hide_timeout(self) -> bool:
        self._hide_id = 0
        self._hide_cursor()
        return GLib.SOURCE_REMOVE

    def _on_motion(self, _controller, x: float, y: float) -> None:
        self._pos = (x, y)
        if self._anchor is None:
            self._anchor = self._pos  # the first event only tells where the pointer is
            return
        if math.hypot(x - self._anchor[0], y - self._anchor[1]) < CURSOR_JITTER_PX:
            return  # a small shake around the resting place is not a movement
        self._anchor = self._pos
        self._set_cursor_visible(True)
        self._schedule_hide()

    # ---- leaving --------------------------------------------------------------

    def _on_clicked(self, _gesture, _n_press, _x, _y) -> None:
        now = GLib.get_monotonic_time()
        if (now - self._opened_at) / 1000 < CLICK_GUARD_MS:
            return
        if self._moved or (now - self._pinched_at) / 1000 < PINCH_GUARD_MS:
            return  # the end of a drag or of a pinch
        if self._zoom > 1.0:
            self.reset_zoom()  # first the whole picture again, then out
            return
        self.close()

    def _on_key_pressed(self, _controller, keyval, _keycode, _state) -> bool:
        self._hide_cursor()  # keyboard use: the cursor is not needed
        if keyval in (Gdk.KEY_Escape, Gdk.KEY_F11):
            self.close()
            return True
        if keyval in (Gdk.KEY_plus, Gdk.KEY_equal, Gdk.KEY_KP_Add):
            self.zoom_by(ZOOM_STEP)
            return True
        if keyval in (Gdk.KEY_minus, Gdk.KEY_KP_Subtract):
            self.zoom_by(1 / ZOOM_STEP)
            return True
        if keyval in (Gdk.KEY_0, Gdk.KEY_KP_0):
            self.reset_zoom()
            return True
        return False

    def _on_close_request(self, *_args) -> bool:
        self._closed = True
        self._cancel_hide()
        if self._hint_id:
            GLib.source_remove(self._hint_id)
            self._hint_id = 0
        cancels, self._cancels = self._cancels, []
        for cancel in cancels:  # a picture that is still queued is not fetched for a window that is gone
            if cancel is not None:
                cancel()
        return False
