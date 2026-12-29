"""User settings in a small JSON file in the user's config directory."""

from __future__ import annotations

import json
import logging
import os

from gi.repository import GLib, GObject

from . import sources

log = logging.getLogger("artwaita.settings")

DEFAULTS: dict[str, object] = {
    "language": "system",  # "system" or a language code from i18n.LANGUAGES
    "public_domain_only": False,  # hide works whose images may be protected by copyright
    "cache_limit_mb": 1024,  # size of the on-disk image cache
    "download_on_metered": False,  # download the whole collection even over a metered connection
    "semantic_search": False,  # search by description is on (the model is downloaded when the user turns it on)
    "semantic_declined": False,  # the user turned it off: the invitation to try it is not shown again
    "semantic_fast": False,  # make the vectors without pauses and on more processors
    "museums": [sources.AIC],  # whose works are downloaded and shown; only the first by default: a quick first start
}
CACHE_LIMITS_MB = (256, 512, 1024, 2048, 5120)


def usable(key: str, value: object) -> bool:
    """A value of the right type can still be nonsense: a negative cache size would empty the cache."""
    if key == "cache_limit_mb":
        return isinstance(value, int) and 0 <= value <= 10_000_000  # 0: no limit
    if key == "museums":  # one that this version does not know is kept, but it cannot be the only one
        return all(isinstance(v, str) for v in value) and any(v in sources.SOURCES for v in value)
    return True


def default_path() -> str:
    return os.path.join(GLib.get_user_config_dir(), "artwaita", "settings.json")


def enabled_museums(settings) -> tuple[str, ...]:
    """The museums that are switched on, in their fixed order (a list of a newer version may name others)."""
    wanted = settings.get("museums")
    return tuple(key for key in sources.SOURCES if key in wanted)


class Settings(GObject.Object):
    __gsignals__ = {"changed": (GObject.SignalFlags.RUN_FIRST, None, (str,))}

    def __init__(self, path: str | None = None):
        super().__init__()
        self._path = path or default_path()
        self._values: dict[str, object] = dict(DEFAULTS)
        self._unreadable = False  # the file exists but could not be read: it is never overwritten
        self._extra: dict[str, object] = {}  # keys of other versions of the app: kept, so that going back and forth loses nothing
        self._load()

    def _load(self) -> None:
        try:
            with open(self._path, encoding="utf-8") as f:
                stored = json.load(f)
            if not isinstance(stored, dict):
                raise ValueError("not an object")
        except FileNotFoundError:
            return
        except ValueError:
            try:
                os.replace(self._path, self._path + ".corrupt")
            except OSError:
                pass
            return
        except OSError as exc:  # out of reach, not corrupt: leave it alone and do not write over it
            log.warning("cannot read %s: %r", self._path, exc)
            self._unreadable = True
            return
        for key, default in DEFAULTS.items():
            value = stored.get(key, default)
            if (
                isinstance(value, type(default))
                and not (type(default) is int and isinstance(value, bool))
                and usable(key, value)
            ):
                self._values[key] = value
        self._extra = {key: value for key, value in stored.items() if key not in DEFAULTS}

    def _save(self) -> None:
        if self._unreadable:
            return  # the settings of this session stay in memory only
        tmp = self._path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({**self._extra, **self._values}, f, indent=2)
                f.flush()
                os.fsync(f.fileno())  # the new content must be on disk before it replaces the old file
            os.replace(tmp, self._path)
        except OSError as exc:  # the setting still applies until the app is closed
            log.warning("cannot save %s: %r", self._path, exc)

    def get(self, key: str):
        return self._values[key]

    def set(self, key: str, value) -> bool:
        """Returns True if the value actually changed."""
        if key not in DEFAULTS:
            raise KeyError(key)
        wrong_type = not isinstance(value, type(DEFAULTS[key])) or (
            type(DEFAULTS[key]) is int and isinstance(value, bool)
        )
        if wrong_type or not usable(key, value):
            raise ValueError(f"{value!r} is not a usable value of {key}")
        if self._values[key] == value:
            return False
        self._values[key] = value
        self._save()
        self.emit("changed", key)
        return True
