#!/usr/bin/env python3
"""Snapshot of the Cleveland Museum of Art, from its Open Access API.

    tools/sources/cma.py out/ [--previous manifest-cma.json]

Only works with the share licence CC0 are taken: the museum gives pictures of no others. The whole list is a few
dozen requests (1000 records each), so every run reads all of it.

Checked against https://openaccess-api.clevelandart.org (the reference of version 4). Version 5 was released on
17 December 2026; its documentation could not be read when this was written. A record that does not have the
expected shape is skipped, and the guard in common.publish keeps a broken run from replacing a good snapshot.
"""

from __future__ import annotations

import argparse
import json
import urllib.parse

import common
from artwaita import data, sources

API = "https://openaccess-api.clevelandart.org/api/artworks/"
ORIGIN = "https://openaccess-api.clevelandart.org"
PAGE = 1000


def image_path(images: dict) -> str | None:
    """"<folder>/<stem>" if the web and print files are where the app will look for them."""
    web = (images.get("web") or {}).get("url") or ""
    large = (images.get("print") or {}).get("url") or ""
    prefix = sources.CMA_IMAGES + "/"
    if not web.startswith(prefix) or not web.endswith("_web.jpg"):
        return None
    stem = web[len(prefix) : -len("_web.jpg")]
    if large != f"{prefix}{stem}_print.jpg":
        return None
    path = urllib.parse.quote(stem, safe="/%()~,.+_-")
    return path if data.valid_image_path(path) else None


def work(item: dict) -> dict | None:
    try:
        native = int(item["id"])
        if item.get("share_license_status") != "CC0":
            return None
        images = item["images"]
        path = image_path(images)
        if path is None:
            return None
        web = images["web"]
        try:
            ratio = float(web["width"]) / float(web["height"])
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            ratio = 1.0
        creators = item.get("creators") or []
        culture = item.get("culture") or []
        if isinstance(culture, str):
            culture = [culture]
        return common.record(
            sources.CMA,
            native,
            title=common.text(item.get("title")),
            artist=common.text(creators[0].get("description")) if creators else "",
            year=common.text(item.get("creation_date")),
            medium=common.text(item.get("technique")),
            style=common.text(item.get("department")),  # the museum has no list of styles
            origin=common.text(culture[0]) if culture else "",
            alt=common.text(item.get("description"), common.MAX_DESCRIPTION),
            ratio=ratio if 0.01 <= ratio <= 100 else 1.0,
            image_id=f"cma-{native}",
            image_path=path,
            updated_at=common.text(item.get("updated_at")),
        )
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):
        return None


def collect(fetch) -> list[dict]:
    records: dict[int, dict] = {}
    skip = 0
    while True:
        query = urllib.parse.urlencode({"cc0": 1, "has_image": 1, "limit": PAGE, "skip": skip})
        page = json.loads(fetch(f"{API}?{query}"))["data"]
        if not page:
            return list(records.values())
        for item in page:
            made = work(item)
            if made:
                records[made["i"]] = made
        skip += len(page)
        print(f"{skip} records read, {len(records)} works", flush=True)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("out", help="folder for manifest-cma.json and the data file")
    parser.add_argument("--previous", help="the published manifest, to refuse a snapshot that lost too much")
    parser.add_argument("--min-count", type=int, default=20_000, help="refuse to write fewer works than this")
    args = parser.parse_args(argv)
    # No limit is published; one request a second is far from any.
    records = collect(common.Fetcher(1.0))
    common.publish(records, args.out, sources.CMA, ORIGIN, args.min_count, args.previous)


if __name__ == "__main__":
    main()
