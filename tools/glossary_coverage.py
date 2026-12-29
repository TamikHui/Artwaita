#!/usr/bin/env python3
"""What a glossary still lacks, the most common values first (see src/artwaita/glossary.py).

    tools/glossary_coverage.py ru                    # the catalog on this computer, else the works that ship with the app
    tools/glossary_coverage.py ru path/to/catalog.db # another catalog database
    tools/glossary_coverage.py ru --top 80           # a longer list

For each kind of term: how many works are fully translated, then the untranslated values with the number of works that
show them. Translate from the top of the list and the share of works that read well grows fastest.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from collections import Counter

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from artwaita import catalog, data, glossary, i18n  # noqa: E402

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


def counts(path: str | None) -> tuple[str, dict[str, Counter]]:
    """(where the numbers come from, {kind: Counter of values})"""
    path = path or catalog.default_path()
    if os.path.exists(path):
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return path, {k: Counter(dict(db.execute(f"SELECT {k}, COUNT(*) FROM artworks GROUP BY {k}"))) for k in (*glossary.KINDS, "year")}
        finally:
            db.close()
    arts = data.load_catalog(os.path.join(ROOT, "data", "artworks.json"))
    return "the works that ship with the app", {k: Counter(getattr(a, k) for a in arts) for k in (*glossary.KINDS, "year")}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("language", help="a code such as ru or pt_BR")
    parser.add_argument("database", nargs="?", help="a catalog database (default: the app's own)")
    parser.add_argument("--top", type=int, default=30, help="how many missing values to list for each kind")
    args = parser.parse_args()

    loaded = glossary.load(args.language)
    if loaded is None:
        print(f"There is no glossary for {args.language!r}: copy src/artwaita/glossaries/ru.py to start one.", file=sys.stderr)
        return 1
    source, by_kind = counts(args.database)
    print(f"Glossary {args.language}, counted on {source}\n")
    for kind in glossary.KINDS:
        values = {v: n for v, n in by_kind[kind].items() if v}
        missing = {v: n for v, n in values.items() if loaded.translate(kind, v) is None}
        total, lacking = sum(values.values()), sum(missing.values())
        share = 100 * (total - lacking) / total if total else 100.0
        print(f"{kind}: {share:.1f}% of the works translated; {len(missing)} of {len(values)} values missing")
        for value, n in sorted(missing.items(), key=lambda item: (-item[1], item[0]))[: args.top]:
            print(f"  {n:7d}  {value}")
        print()

    # Dates are not looked up whole (see translate_date): list the worded ones that stay as the museum has them.
    i18n.set_language(args.language)
    dates = {v: n for v, n in by_kind["year"].items() if v and any(c.isalpha() for c in v)}
    missing = {v: n for v, n in dates.items() if glossary.translate_date(v) == v}
    print(f"dates with words: {len(missing)} of {len(dates)} values not translated")
    for value, n in sorted(missing.items(), key=lambda item: (-item[1], item[0]))[: args.top]:
        print(f"  {n:7d}  {value!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
