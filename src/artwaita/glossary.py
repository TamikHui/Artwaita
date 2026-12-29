"""Names of styles, places and materials in the language of the interface.

The museums publish them in English. The catalog keeps them as published, because a filter and a search need one
spelling for each, and only what a person reads is translated, at the last moment:

    from .glossary import translate
    translate("style", "Impressionism")      # "Импрессионизм" in Russian, "Impressionism" in English

One rule keeps this easy to maintain: a value is translated completely or not at all. A glossary that lacks a single
word of "Pastel over monotype on cream laid paper" leaves the whole line in English, because a half-translated line
is worse than either. So a glossary can be small and grow: whatever it does not have yet is shown as the museum wrote it.

A language is a module in artwaita/glossaries named like its locale (`ru`, `pt_BR`; `pt_BR` falls back to `pt`).
It holds data and no code:

    STYLES = {"Impressionism": "Импрессионизм"}      # whole values, as the museum writes them
    ORIGINS = {"France": "Франция"}                  # a place, or "City, Country" made of places
    MEDIUM = {"oil": "масло", "canvas": "холст"}     # words and phrases, lower case
    MEDIUM_ON = "{surface}, {applied}"               # "oil on canvas" → "холст, масло"
    MEDIUM_AND = "{a} и {b}"                         # "wood and pigment" → "дерево и пигмент"
    DATES = {"century": "{c} век", ...}              # the words of dates, see glossaries/ru.py

Keys are compared without regard to case, accents and spacing. Every table, and both templates, may be left out.
To add a language, copy glossaries/ru.py; nothing else needs to be told about it. tools/glossary_coverage.py
lists what a glossary still lacks, the most common values first.
"""

from __future__ import annotations

import importlib
import re
from dataclasses import dataclass, field
from functools import lru_cache

from . import i18n

KINDS = ("style", "origin", "medium")
_TABLE_NAMES = {"style": "STYLES", "origin": "ORIGINS", "medium": "MEDIUM"}
_CODE = re.compile(r"[A-Za-z]{2,3}(_[A-Za-z]{2,4})?")
_ON = re.compile(r"(.+?)\s+on\s+(.+)", re.IGNORECASE)
_AND = re.compile(r"(.+?)\s+and\s+(.+)", re.IGNORECASE)


def normalize(text: str) -> str:
    """The form in which terms are compared: lower case, one space between words, a plain apostrophe."""
    return " ".join(text.casefold().replace("’", "'").split())


def _upper_first(text: str) -> str:
    return text[:1].upper() + text[1:]


@dataclass(frozen=True)
class Glossary:
    tables: dict[str, dict[str, str]] = field(default_factory=dict)  # kind → normalized English → translation
    medium_on: str | None = None
    medium_and: str | None = None
    dates: dict | None = None
    paper: dict | None = None

    def translate(self, kind: str, value: str) -> str | None:
        """The translation of `value`, or None if this glossary does not have all of it."""
        if kind not in KINDS:
            raise ValueError(f"not a kind of term: {kind!r}")
        value = value.strip()
        if not value:
            return None
        found = self.tables[kind].get(normalize(value))
        if found is not None:
            return _upper_first(found) if kind == "medium" else found
        if kind == "origin":
            return self._each(value.split(","), ", ", "origin")
        if kind == "medium":
            text = self._each(value.split(";"), "; ", "medium", self._phrase)
            return _upper_first(text) if text else None
        return None

    def _each(self, parts: list[str], separator: str, kind: str, translate=None) -> str | None:
        """Every part must be translated, or none is."""
        table = self.tables[kind]
        done = [(translate(p.strip()) if translate else table.get(normalize(p))) for p in parts if p.strip()]
        return separator.join(done) if done and all(done) else None

    def _phrase(self, text: str) -> str | None:
        """A piece of a medium: a known phrase, or phrases joined by "on" or "and"."""
        found = self.tables["medium"].get(normalize(text))
        if found is not None:
            return found
        described = self._on_paper(text.strip())
        if described:
            return described
        for pattern, template, names in ((_ON, self.medium_on, ("applied", "surface")), (_AND, self.medium_and, ("a", "b"))):
            match = pattern.fullmatch(text.strip())
            if template and match:
                first, second = self._phrase(match[1]), self._phrase(match[2])
                if first and second:
                    return template.format(**dict(zip(names, (first, second))))
        return None

    def _on_paper(self, text: str) -> str | None:
        """ "Etching in brown on thin ivory laid paper": how the museum describes most prints and drawings."""
        match = self.paper and _ON_PAPER.fullmatch(normalize(text))
        if not match:
            return None
        words = self.paper
        technique, under = match["technique"], None
        if " over " in technique:
            technique, _, below = technique.partition(" over ")
            under = words["over"].get(below)
            if not under:
                return None
        ink = _INK.fullmatch(technique)
        color = None
        if ink and ink[1] in words["techniques"]:
            technique, color = ink[1], words["inks"].get(ink[2])
            if not color:
                return None
        done = words["techniques"].get(technique)
        before, after = [], []
        for word in (match["paper"] or "").split():
            if word in words["before"]:
                before.append(words["before"][word])
            elif word in words["after"]:
                after.append(words["after"][word])
            else:
                return None  # a word that is not understood: the museum's line is shown whole
        if not done:
            return None
        paper = " ".join([*before, words["paper"], *sorted(after, key=list(words["after"].values()).index)])
        parts = [done, color, under, words["on"].format(paper=paper)]
        return " ".join(part for part in parts if part)

    def terms(self) -> list[tuple[str, str]]:
        """(English, translation) of every whole term: what a search in this language can be turned back into."""
        return [(english, translated) for table in self.tables.values() for english, translated in table.items()]


def _build(module) -> Glossary:
    tables = {
        kind: {normalize(english): translated for english, translated in getattr(module, name, {}).items()}
        for kind, name in _TABLE_NAMES.items()
    }
    return Glossary(
        tables, getattr(module, "MEDIUM_ON", None), getattr(module, "MEDIUM_AND", None), getattr(module, "DATES", None),
        getattr(module, "PAPER", None),
    )


@lru_cache(maxsize=None)
def load(code: str) -> Glossary | None:
    """The glossary of a language, or None if there is none (English never has one: it is the source)."""
    if not _CODE.fullmatch(code):
        return None
    for name in dict.fromkeys((code, code.split("_")[0])):  # "pt_BR", then "pt"
        path = f"{__package__}.glossaries.{name}"
        try:
            return _build(importlib.import_module(path))
        except ModuleNotFoundError as exc:
            if exc.name != path:  # a glossary that is broken is an error; one that is missing is not
                raise
    return None


def translate(kind: str, value: str) -> str:
    """`value` in the language of the interface, or as it is if the glossary does not have all of it."""
    glossary = load(i18n.current())
    translated = glossary.translate(kind, value) if glossary else None
    return translated if translated is not None else value


_NOTE = re.compile(r"(.+?) \(([A-Za-z ]+)\)")
_ADDED = re.compile(r"([A-Za-z]+ added) (.+)")
_ON_PAPER = re.compile(r"(?P<technique>.+?) on (?P<paper>(?:[\w-]+ )*?)paper")
_INK = re.compile(r"(.+?) in ([a-z-]+)(?: ink)?")
_ERA = r"B\.?C\.?(?:E\.?)?|A\.?D\.?|C\.?E\.?"
_CENTURY = re.compile(rf"(?:(early|mid|late) )?(\d{{1,2}})(?:st|nd|rd|th)(?: century)?(?: ({_ERA}))?", re.IGNORECASE)
_YEAR = re.compile(rf"(?:(A\.D\.|AD|CE) )?(\d{{1,5}})(s)?(?: ({_ERA}))?", re.IGNORECASE)
_RANGE = re.compile(r"\s*([-–—/]|\bto\b)\s*")
_CIRCA = re.compile(r"(?:c\.|ca\.|circa|about)\s*", re.IGNORECASE)
_PERIOD = re.compile(r"(.+? (?:dynasty|period))(?: \((\d+)\s*[-–]\s*(\d+)\))?", re.IGNORECASE)


def _roman(number: int) -> str:
    out = ""
    for value, letters in ((10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")):
        while number >= value:
            out, number = out + letters, number - value
    return out


def _era(words: dict, text: str, era: str | None) -> str:
    if not era:
        return text
    return words["bce" if era.upper().startswith("B") else "ce"].format(x=text)


def _centuries(words: dict, text: str) -> str | None:
    """ "11th-14th century", "late 18th century", "3rd century BCE". """
    if "century" not in text.lower():
        return None
    matches = [_CENTURY.fullmatch(part) for part in _RANGE.split(text)[::2]]
    if len(matches) > 2 or not all(matches):
        return None
    sides = [((m[1] or "").lower(), _roman(int(m[2])), m[3]) for m in matches]
    if len(sides) == 1:
        qualifier, number, era = sides[0]
        return _era(words, words[qualifier or "century"].format(c=number), era)
    (q1, c1, e1), (q2, c2, e2) = sides
    if not q1 and not q2 and not e1:
        return _era(words, words["centuries"].format(a=c1, b=c2), e2)
    first, second = (words[q or "century"].format(c=c) for q, c in ((q1, c1), (q2, c2)))
    return f"{_era(words, first, e1)} – {_era(words, second, e2)}"


def _years(words: dict, text: str) -> str | None:
    """ "1890", "1890/95", "1890s", "500 B.C.–A.D. 200". """
    parts = _RANGE.split(text)
    for i in range(0, len(parts), 2):
        match = _YEAR.fullmatch(parts[i])
        if not match:
            return None
        year = words["decade"].format(x=match[2]) if match[3] else match[2]
        parts[i] = _era(words, year, match[1] or match[4])
    parts[1::2] = ["/" if sep == "/" else "–" for sep in parts[1::2]]
    return "".join(parts)


def _date_part(words: dict, text: str) -> str | None:
    text = re.sub(r"\b(early|mid|late)-", r"\1 ", text.strip(), flags=re.IGNORECASE)
    if text.lower() == "n.d.":
        return words["nd"]
    for prefix in ("published", "printed"):
        if text.lower().startswith(prefix + " "):
            rest = _date_part(words, text[len(prefix) + 1 :].removeprefix("in "))
            return words[prefix].format(x=rest) if rest else None
    match = _CIRCA.match(text)
    if match:
        rest = _date_part(words, text[match.end() :])
        template = words["circa_century" if "century" in text.lower() else "circa"]
        return template.format(x=rest) if rest else None
    note = _NOTE.fullmatch(text)
    if note:  # "1972 (original demolished)"
        rest, said = _date_part(words, note[1]), words["notes"].get(normalize(note[2]))
        if rest and said:
            return f"{rest} ({said})"
    added = _ADDED.fullmatch(text)
    if added and normalize(added[1]) in words["added"]:
        rest = _date_part(words, added[2])
        return words["added"][normalize(added[1])].format(x=rest) if rest else None
    period = _PERIOD.fullmatch(text)
    if period:
        name = words["periods"].get(normalize(period[1]))
        if not name:
            return None
        return f"{name} ({period[2]}–{period[3]})" if period[2] else name
    return _centuries(words, text) or _years(words, text)


def translate_date(value: str) -> str:
    """The museum's date in the language of the interface; as published if any part of it is not understood."""
    glossary = load(i18n.current())
    if not glossary or not glossary.dates or not value.strip():
        return value
    pieces = re.split(r"(\s*\n\s*|\s*[,;]\s*|\s+or\s+)", value.strip())
    for i in range(0, len(pieces), 2):
        pieces[i] = _date_part(glossary.dates, pieces[i])
        if pieces[i] is None:
            return value
    pieces[1::2] = [glossary.dates["or"] if p.strip() == "or" else p for p in pieces[1::2]]
    return "".join(pieces)


def terms(code: str | None = None) -> list[tuple[str, str]]:
    glossary = load(code or i18n.current())
    return glossary.terms() if glossary else []
