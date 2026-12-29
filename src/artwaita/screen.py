"""What GTK can tell about the monitor a window is on."""

from __future__ import annotations

from typing import NamedTuple

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")

from gi.repository import Gdk, Gio, Gtk


class ScreenSize(NamedTuple):
    width: int  # real pixels
    height: int  # real pixels
    scale: float  # real pixels per logical pixel (2 on a HiDPI screen)


def screen_size(window: Gtk.Window | None = None) -> ScreenSize | None:
    """The monitor of `window` (of the active window of the app if none is given), or None if GTK cannot tell.

    A window that is not on the screen yet has no monitor; the first one then stands in for it.
    Whatever goes wrong here only means that the standard picture size is used, so nothing is raised."""
    try:
        display = Gdk.Display.get_default()
        if display is None:
            return None
        if window is None:
            app = Gio.Application.get_default()
            window = app.get_active_window() if isinstance(app, Gtk.Application) else None
        surface = window.get_surface() if window is not None else None
        monitor = display.get_monitor_at_surface(surface) if surface is not None else None
        if monitor is None:
            monitor = display.get_monitors().get_item(0)
        if monitor is None:
            return None
        geometry = monitor.get_geometry()  # in logical pixels
        scale = float(monitor.get_scale()) if hasattr(monitor, "get_scale") else float(monitor.get_scale_factor())
        if geometry.width <= 0 or geometry.height <= 0 or scale <= 0:
            return None
        return ScreenSize(round(geometry.width * scale), round(geometry.height * scale), scale)
    except Exception:
        return None
