"""Keeping the pictures of the favorites on disk, so that they open without a connection.

No GTK here: the catalog and the loader are handed in, which is also how the rules below are tested."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from . import data


class FavoritesKeeper:
    """Hands the pictures of the favorites to the loader, each work once.

    The pictures of a public-domain favorite are saved in sizes up to 3,200 pixels wide, which is megabytes
    per work and well past the size of the whole catalog snapshot once the favorites are many. While `held()` is true
    (a metered connection that the user has not allowed to be used for downloads) nothing is asked for and nothing is
    marked as asked, so the next call, when the connection allows it, finds everything still to do. What the
    user saw before starring a work (the grid card and the detail picture) is on disk already."""

    def __init__(
        self,
        catalog,
        ids: Callable[[], Iterable[int]],
        prefetch: Callable[[str, Iterable[int]], None],
        held: Callable[[], bool] = lambda: False,
    ):
        self._catalog = catalog
        self._ids = ids
        self._prefetch = prefetch
        self._held = held
        self._asked: set[int] = set()  # favorites whose pictures the loader was already asked to save

    def keep(self, retry: bool = False) -> None:
        """Save the pictures of the favorites that were not asked for yet.

        Only those: a click on a star must not send every favorite on another round of attempts. `retry` asks for
        all of them again (the connection is back, so what could not be saved before may be now)."""
        wanted = set(self._ids())
        self._asked &= wanted  # one that was removed and comes back is saved again
        if retry:
            self._asked.clear()
        if self._held():
            return
        fresh = [i for i in wanted if i not in self._asked]
        for art in self._catalog.get_many(fresh).values():
            self._prefetch(art.picture, data.offline_widths(art))
            self._asked.add(art.id)
