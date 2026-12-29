"""A list model that reads the catalog lazily, so that 130,000 works cost almost nothing.

Gtk.GridView asks for the items it shows, and only those are read from the database
(in blocks of BLOCK works, a few blocks are kept in memory).
"""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import Gio, GObject

from .catalog import Catalog
from .data import Artwork

BLOCK = 100
KEEP_BLOCKS = 12


class ArtworkItem(GObject.Object):
    """What a list item is: a thin wrapper, because only GObjects can live in a Gio.ListModel."""

    __gtype_name__ = "ArtwaitaArtworkItem"

    def __init__(self, art: Artwork):
        super().__init__()
        self.art = art


class CatalogModel(GObject.Object, Gio.ListModel):
    __gtype_name__ = "ArtwaitaCatalogModel"

    def __init__(self, catalog: Catalog):
        super().__init__()
        self._catalog = catalog
        self._query = ""
        self._style: str | None = None
        self._public_only = False
        self._museums: tuple[str, ...] | None = None  # None: no restriction
        self._blocks: dict[int, list[ArtworkItem]] = {}  # block number → items, oldest first
        self._seq = catalog.max_seq()  # everything up to this seq is counted in _count
        self._count = catalog.count()
        self._ranked: list[Artwork] | None = None  # search by description: these works, in this order
        self.generation = 0  # grows every time the list is read again: a ranking made for an older one is stale

    # ---- Gio.ListModel ------------------------------------------------------------

    def do_get_item_type(self):
        return ArtworkItem

    def do_get_n_items(self) -> int:
        return self._count

    def do_get_item(self, position: int):
        if not 0 <= position < self._count:
            return None
        if self._ranked is not None:  # the whole list is in memory (a few thousand works at most)
            return ArtworkItem(self._ranked[position]) if position < len(self._ranked) else None
        number, index = divmod(position, BLOCK)
        block = self._blocks.get(number)
        if block is None:
            arts = self._catalog.page(
                self._query, self._style, self._public_only, number * BLOCK, BLOCK, self._museums
            )
            block = [ArtworkItem(a) for a in arts]
            self._blocks[number] = block
            while len(self._blocks) > KEEP_BLOCKS:
                self._blocks.pop(next(iter(self._blocks)))
        else:
            self._blocks[number] = self._blocks.pop(number)  # most recently used goes last
        return block[index] if index < len(block) else None

    # ---- changes --------------------------------------------------------------------

    @property
    def count(self) -> int:
        return self._count

    def set_filter(
        self, query: str, style: str | None, public_only: bool, museums: tuple[str, ...] | None = None
    ) -> bool:
        """Returns True if the filter really changed (and the list was read again)."""
        if (query, style, public_only, museums) == (self._query, self._style, self._public_only, self._museums):
            return False
        self._query, self._style, self._public_only, self._museums = query, style, public_only, museums
        self.reload()
        return True

    def set_ranking(self, ids: list[int] | None) -> None:
        """List these works in this order (the result of a search by description) instead of what the words of the
        query find. None goes back to the words. A reload, and so a new filter, also goes back to the words."""
        if ids is None and self._ranked is None:
            return
        old = self._count
        self._blocks.clear()
        if ids is None:
            self._ranked = None
            self._seq = self._catalog.max_seq()  # the count below takes in everything up to here
            self._count = self._catalog.count(self._query, self._style, self._public_only, museums=self._museums)
        else:
            self._ranked = self._catalog.get_ordered(ids)  # a work that is no longer in the catalog is left out
            self._count = len(self._ranked)
        if old or self._count:
            self.items_changed(0, old, self._count)

    @property
    def ranked(self) -> bool:
        return self._ranked is not None

    def reload(self) -> None:
        """Read everything again (after the filter changed)."""
        old = self._count
        self._blocks.clear()
        self._ranked = None
        self.generation += 1
        self._seq = self._catalog.max_seq()
        self._count = self._catalog.count(self._query, self._style, self._public_only, museums=self._museums)
        if old or self._count:
            self.items_changed(0, old, self._count)

    def catch_up(self) -> None:
        """Works that were added to the end of the catalog since the last look."""
        if self._ranked is not None:
            return  # a list of the best matches does not grow while it is looked at
        seq = self._catalog.max_seq()
        if seq == self._seq:
            return
        added = self._catalog.count(self._query, self._style, self._public_only, self._seq, self._museums)
        self._seq = seq
        if not added:
            return
        old = self._count
        self._count += added
        # The block that was last (and maybe not full) must be read again.
        self._blocks.pop(old // BLOCK, None)
        self.items_changed(old, 0, added)
