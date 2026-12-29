"""The preferences dialog: language, which works to show, and offline storage."""

from __future__ import annotations

import re

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GLib, Gtk

from . import i18n, sources
from . import semantic as sem
from .i18n import _, format_number, ngettext
from .museums import museum_name
from .settings import CACHE_LIMITS_MB, enabled_museums


def format_cache_size(n_bytes: int) -> str:
    """A size counted the way the cache limit is (1024 to a step): `256 MiB` and `1 GiB`, not `268.4 MB` and `1.1 GB`.

    The limits are 256 * 1024 * 1024 bytes and so on; GLib.format_size() counts in thousands and would show them
    as odd numbers, and show a full cache as bigger than its limit."""
    text = GLib.format_size_full(n_bytes, GLib.FormatSizeFlags.IEC_UNITS)
    return re.sub(r"[.,]0(?=\s)", "", text)  # "256.0 MiB" -> "256 MiB" (the separator is the one of the locale)


class PreferencesDialog(Adw.PreferencesDialog):
    def __init__(self, settings, catalog, loader, pinned, semantic=None, museum_sizes=None):
        super().__init__(title=_("Preferences"))
        self._catalog = catalog
        self._settings = settings
        self._semantic = semantic
        self._syncing_semantic = False  # the switch is being set from the state of the service, not by the user
        self._loader = loader
        self._pinned = pinned
        self._closed = False
        self.connect("closed", lambda *_: setattr(self, "_closed", True))  # an answer may come after that

        page = Adw.PreferencesPage()
        self.add(page)

        if semantic is not None:  # the first thing in the preferences; a build without the packages says so
            self._build_semantic_group(page)

        # Language: every language is named in itself.
        group = Adw.PreferencesGroup(title=_("Language"))
        self.choices = i18n.language_choices()
        self.language_row = Adw.ComboRow(title=_("Language"), model=Gtk.StringList.new([label for _code, label in self.choices]))
        codes = [code for code, _label in self.choices]
        current = settings.get("language")
        self.language_row.set_selected(codes.index(current) if current in codes else 0)
        self.language_row.connect("notify::selected", self._on_language_selected)
        group.add(self.language_row)
        page.add(group)

        self._build_museum_group(page, museum_sizes)

        group = Adw.PreferencesGroup(title=_("Collection"))
        self.public_row = Adw.SwitchRow(
            title=_("Public-domain works only"),
            subtitle=_("Hide works whose images may be protected by copyright."),
            active=bool(settings.get("public_domain_only")),
        )
        self.public_row.connect("notify::active", lambda row, _p: settings.set("public_domain_only", row.get_active()))
        group.add(self.public_row)
        self.metered_row = Adw.SwitchRow(
            title=_("Download on metered connections"),
            subtitle=_("Download the collection even when the connection is metered, such as a mobile hotspot."),
            active=bool(settings.get("download_on_metered")),
        )
        self.metered_row.connect("notify::active", lambda row, _p: settings.set("download_on_metered", row.get_active()))
        group.add(self.metered_row)
        total = catalog.count()
        saved = Adw.ActionRow(
            title=_("Saved on this device"),
            subtitle=ngettext("{n} artwork", "{n} artworks", total).format(n=format_number(total)),
        )
        group.add(saved)
        page.add(group)

        group = Adw.PreferencesGroup(
            title=_("Offline storage"),
            description=_("Pictures you have seen are kept so that they open without a connection."),
        )
        self.limit_row = Adw.ComboRow(
            title=_("Image cache size"),
            model=Gtk.StringList.new([format_cache_size(mb * 1024 * 1024) for mb in CACHE_LIMITS_MB]),
        )
        limit = settings.get("cache_limit_mb")
        self.limit_row.set_selected(CACHE_LIMITS_MB.index(limit) if limit in CACHE_LIMITS_MB else 2)
        self.limit_row.connect("notify::selected", self._on_limit_selected)
        group.add(self.limit_row)

        self.clear_row = Adw.ActionRow(title=_("Clear Image Cache"))
        self.clear_button = Gtk.Button(label=_("Clear"), valign=Gtk.Align.CENTER)
        self.clear_button.add_css_class("destructive-action")
        self.clear_button.connect("clicked", self._on_clear_clicked)
        self.clear_row.add_suffix(self.clear_button)
        group.add(self.clear_row)
        page.add(group)
        self._show_cache_size()

    # ---- museums -----------------------------------------------------------------

    def _build_museum_group(self, page, sizes) -> None:
        """`sizes(callback)` asks how much there is to download for each museum (see MuseumSync.sizes)."""
        group = Adw.PreferencesGroup(
            title=_("Museums"),
            description=_("Only the museums that are switched on are downloaded and shown. Favorites stay."),
        )
        self.museum_rows: dict[str, Adw.SwitchRow] = {}
        self.museum_group = group
        on = enabled_museums(self._settings)
        for key in sources.SOURCES:
            row = Adw.SwitchRow(title=museum_name(key), active=key in on)
            row.connect("notify::active", self._on_museum_toggled, key)
            # A museum is offered once its catalog is published (see _on_museum_size). One that is already switched
            # on, or has works on this device, is always there, so that it can be switched off.
            row.set_visible(key == sources.AIC or key in on or self._catalog_has(key))
            self.museum_rows[key] = row
            group.add(row)
        self._keep_one_museum()
        self._show_museum_group()
        page.add(group)
        if sizes is not None:
            sizes(self._on_museum_size)

    def _catalog_has(self, key: str) -> bool:
        return self._catalog.count(museums=(key,)) > 0

    def _show_museum_group(self) -> None:
        """A lone switch that cannot be moved is no choice: the group appears with the second museum."""
        # get_visible() of a row is its own flag, whether or not the group is shown
        self.museum_group.set_visible(sum(row.get_visible() for row in self.museum_rows.values()) > 1)

    def _keep_one_museum(self) -> None:
        on = enabled_museums(self._settings)
        for key, row in self.museum_rows.items():
            row.set_sensitive(on != (key,))  # the last one cannot be switched off

    def _on_museum_toggled(self, row, _pspec, key: str) -> None:
        stored = [k for k in self._settings.get("museums") if k != key]  # keeps those of a newer version
        if row.get_active():
            stored.append(key)
        if any(k in sources.SOURCES for k in stored):
            self._settings.set("museums", stored)
        self._keep_one_museum()

    def _on_museum_size(self, key: str, size: int | None, missing: bool) -> None:
        if self._closed:
            return
        if size is not None:
            self.museum_rows[key].set_visible(True)
            self._show_museum_group()
            text = _("Download: {size}").format(size=GLib.format_size(size))
        elif missing:
            text = _("Not available for download yet")
        else:
            text = _("Download size unknown")
        self.museum_rows[key].set_subtitle(text)

    # ---- search by description ---------------------------------------------------

    def _build_semantic_group(self, page) -> None:
        semantic = self._semantic
        available = semantic.available
        if available:
            description = _(
                "Describe what you want to see and find it, in any language. A model of about {size} MB is "
                "downloaded once and runs on this device, without the internet."
            ).format(size=semantic.model_megabytes)
        else:
            description = _(
                "Describe what you want to see and find it, in any language. This build doesn’t include what the "
                "model needs to run on this device."
            )
        group = Adw.PreferencesGroup(title=_("Search by description"), description=description)
        self.semantic_row = Adw.SwitchRow(
            title=_("Search by description"), active=available and semantic.enabled, sensitive=available
        )
        group.add(self.semantic_row)
        self.semantic_model_row = None
        if not available:
            page.add(group)
            return
        self.semantic_row.connect("notify::active", self._on_semantic_toggled)

        self.semantic_fast_row = Adw.SwitchRow(
            title=_("Prepare faster"),
            subtitle=_("Uses more of the processor: the computer may get warmer and louder."),
            active=self._settings.get("semantic_fast"),
        )
        self.semantic_fast_row.connect("notify::active", self._on_semantic_fast)
        group.add(self.semantic_fast_row)

        # The model is a thing on this device, like a file: it has a name, a state and a size, and can be removed.
        self.semantic_model_row = Adw.ActionRow(title=semantic.model_name, subtitle_lines=1)
        self.semantic_remove_button = Gtk.Button(label=_("Remove"), valign=Gtk.Align.CENTER)
        self.semantic_remove_button.add_css_class("destructive-action")
        self.semantic_remove_button.connect("clicked", self._on_semantic_remove)
        self.semantic_model_row.add_suffix(self.semantic_remove_button)
        group.add(self.semantic_model_row)
        page.add(group)

        handler = semantic.connect("state-changed", self._on_semantic_state)
        self._detached = False

        def detach(*_args):  # "closed" does not come if the window under the dialog is destroyed; "destroy" does
            if not self._detached:
                self._detached = True
                semantic.disconnect(handler)

        self.connect("closed", detach)
        self.connect("destroy", detach)
        self._show_semantic()

    def _on_semantic_state(self, *_args) -> None:
        if not self._closed:
            self._show_semantic()

    def _show_semantic(self) -> None:
        semantic = self._semantic
        text = semantic.status_text()
        if not text and semantic.state == sem.READY:
            text = _("Ready.")
        self.semantic_row.set_subtitle(text)
        on_disk = semantic.model_is_on_disk()
        # in thousands, like the "346 MB" that the banner names; the cache below is counted in 1024s
        size = GLib.format_size(semantic.disk_bytes())
        if semantic.model_is_complete():
            model_state = _("Downloaded · {size}").format(size=size)
        elif on_disk:
            model_state = _("Partly downloaded · {size}").format(size=size)
        else:
            model_state = _("Not downloaded · about {size} MB").format(size=semantic.model_megabytes)
        self.semantic_model_row.set_subtitle(model_state)
        self.semantic_remove_button.set_visible(on_disk)
        self.semantic_fast_row.set_visible(semantic.enabled)
        active = semantic.enabled
        if self.semantic_row.get_active() != active:  # the service switched itself (an error that turned it off)
            self._syncing_semantic = True
            self.semantic_row.set_active(active)
            self._syncing_semantic = False

    def _on_semantic_toggled(self, row, _pspec) -> None:
        if self._syncing_semantic:
            return
        if row.get_active():
            self._semantic.enable()
        else:
            self._semantic.disable()

    def _on_semantic_fast(self, row, _pspec) -> None:
        self._settings.set("semantic_fast", row.get_active())
        self._semantic.speed_changed()

    def _on_semantic_remove(self, _button) -> None:
        # Gone for good, and coming back takes a download and a long indexing: ask first.
        dialog = Adw.AlertDialog(
            heading=_("Remove the Model?"),
            body=_("The model is deleted from this device. It is downloaded again if you turn search by description back on."),
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("remove", _("Remove"))
        dialog.set_response_appearance("remove", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._on_semantic_remove_answered)
        dialog.present(self)

    def _on_semantic_remove_answered(self, _dialog, response: str) -> None:
        if response == "remove" and not self._closed and not self._detached:
            self._semantic.remove_data()
            self._show_semantic()

    def _show_cache_size(self) -> None:
        # The folder is measured in the background (it can hold tens of thousands of files): the dialog opens at
        # once and the size appears in the subtitle when it is known.
        self._loader.cache_size_async(self._on_cache_size)

    def _on_cache_size(self, size: int | None) -> None:
        if size is None or self._closed:
            return
        self.clear_row.set_subtitle(_("{size} used. Pictures of your favorites are kept.").format(size=format_cache_size(size)))

    def _on_language_selected(self, row, _pspec) -> None:
        self._settings.set("language", self.choices[row.get_selected()][0])

    def _on_limit_selected(self, row, _pspec) -> None:
        self._settings.set("cache_limit_mb", CACHE_LIMITS_MB[row.get_selected()])

    def _on_clear_clicked(self, _button) -> None:
        self.clear_button.set_sensitive(False)  # one at a time; it is back when the folder is empty
        self._loader.clear_cache_async(self._pinned(), self._on_cache_cleared)

    def _on_cache_cleared(self, _freed: int | None) -> None:
        if self._closed:
            return
        self.clear_button.set_sensitive(True)
        self._show_cache_size()
