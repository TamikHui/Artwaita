"""Favorites stored in a small JSON file in the user's data directory."""

from __future__ import annotations

import json
import logging
import os

from gi.repository import GLib, GObject

log = logging.getLogger("artwaita.favorites")


def default_path() -> str:
    return os.path.join(GLib.get_user_data_dir(), "artwaita", "favorites.json")


class Favorites(GObject.Object):
    __gsignals__ = {
        "changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        # The list could not be written: it will be lost when the app is closed. Emitted once, until a save succeeds.
        "save-failed": (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    def __init__(self, path: str | None = None):
        super().__init__()
        self._path = path or default_path()
        self._ids: list[int] = []  # newest first
        self._known: set[int] = set()  # the same ids, for is_favorite(): it is asked once per card on screen
        self._save_failed = False
        self._unreadable = False  # the file exists but could not be read: it is never overwritten
        self._load()

    def _load(self) -> None:
        try:
            with open(self._path, encoding="utf-8") as f:
                data = json.load(f)
            ids = [int(i) for i in data["favorites"]]
            self._ids = list(dict.fromkeys(ids))
            self._known = set(self._ids)
        except FileNotFoundError:
            self._ids, self._known = [], set()
        except (ValueError, KeyError, TypeError):
            # Corrupt file: keep it for inspection and start fresh.
            try:
                os.replace(self._path, self._path + ".corrupt")
            except OSError:
                pass
            self._ids, self._known = [], set()
        except OSError as exc:
            # Not corrupt, just out of reach (permissions, a disk error). Leave it alone, and do not
            # write over it later: the favorites of this session stay in memory only.
            log.warning("cannot read %s: %r", self._path, exc)
            self._ids, self._known = [], set()
            self._unreadable = True

    def _save(self) -> bool:
        if self._unreadable:
            return False
        tmp = self._path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "favorites": self._ids}, f)
                f.flush()
                os.fsync(f.fileno())  # the new content must be on disk before it replaces the old file
            os.replace(tmp, self._path)
            return True
        except OSError:
            return False

    def ids(self) -> list[int]:
        return list(self._ids)

    def __len__(self) -> int:
        return len(self._ids)

    def is_favorite(self, artwork_id: int) -> bool:
        return artwork_id in self._known

    def set_favorite(self, artwork_id: int, value: bool) -> bool:
        """Returns True if the state actually changed."""
        if value == self.is_favorite(artwork_id):
            return False
        if value:
            self._ids.insert(0, artwork_id)
            self._known.add(artwork_id)
        else:
            self._ids.remove(artwork_id)
            self._known.discard(artwork_id)
        saved = self._save()
        self.emit("changed")
        if saved:
            self._save_failed = False
        elif not self._save_failed:
            self._save_failed = True
            self.emit("save-failed")
        return True

    def toggle(self, artwork_id: int) -> bool:
        self.set_favorite(artwork_id, not self.is_favorite(artwork_id))
        return self.is_favorite(artwork_id)
