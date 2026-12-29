"""Translations without any build step: a language is a Python module in artwaita/locales.

    from .i18n import _, ngettext
    label = _("Favorites")
    text = ngettext("{n} artwork", "{n} artworks", n).format(n=format_number(n))

English is the source language: a message that has no translation is shown as written.
To add a language, copy locales/pt_BR.py, translate it and list it in LANGUAGES below.
The names of styles, places and materials are not messages: they are translated by glossary.py.
"""

from __future__ import annotations

import importlib

# Each language is named in itself, so that anyone can find theirs in any interface language.
LANGUAGES: dict[str, str] = {
    "en": "English",
    "pt_BR": "Português (Brasil)",
    "ru": "Русский",
}
SYSTEM = "system"
FALLBACK = "en"

_current = FALLBACK
_messages: dict[str, str] = {}
_plurals: dict[str, tuple[str, ...]] = {}


def detect_system_language(names: list[str] | None = None) -> str:
    """The first language of the user's list that the app has, otherwise English."""
    if names is None:
        from gi.repository import GLib

        names = list(GLib.get_language_names())
    for name in names:
        base = name.split(".")[0].split("@")[0]  # "pt_BR.UTF-8" → "pt_BR"
        lang = base.split("_")[0]
        if base in LANGUAGES:
            return base
        if lang == "pt":  # Brazilian Portuguese is the only Portuguese we have
            return "pt_BR"
        if lang in LANGUAGES:
            return lang
    return FALLBACK


def resolve(setting: str) -> str:
    """A saved setting ("system" or a code) → the code of a language that exists."""
    if setting == SYSTEM or setting not in LANGUAGES:
        return detect_system_language()
    return setting


def set_language(setting: str) -> str:
    """Makes `setting` the language of the interface; returns the code that is in use."""
    global _current, _messages, _plurals
    code = resolve(setting)
    _messages, _plurals = {}, {}
    if code != FALLBACK:
        module = importlib.import_module(f"{__package__}.locales.{code}")
        _messages, _plurals = module.MESSAGES, module.PLURALS
    _current = code
    return code


def current() -> str:
    return _current


def _(message: str) -> str:
    return _messages.get(message, message)


def _plural_index(n: int, code: str) -> int:
    if code == "ru":
        if n % 10 == 1 and n % 100 != 11:
            return 0
        if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
            return 1
        return 2
    if code == "pt_BR":
        return 0 if n in (0, 1) else 1
    return 0 if n == 1 else 1


def ngettext(one: str, other: str, n: int) -> str:
    forms = _plurals.get(one)
    if forms:
        return forms[min(_plural_index(n, _current), len(forms) - 1)]
    return one if n == 1 else other


def format_number(n: int) -> str:
    """12400 → "12,400", "12.400" or "12 400", as the language writes it."""
    text = f"{n:,}"
    if _current == "ru":
        return text.replace(",", "\u00a0")
    if _current == "pt_BR":
        return text.replace(",", ".")
    return text


def language_choices() -> list[tuple[str, str]]:
    """(setting, label) for a language chooser: "System default (…)" first, then every language by its own name."""
    system = f"{_('System default')} ({LANGUAGES[detect_system_language()]})"
    return [(SYSTEM, system), *LANGUAGES.items()]
