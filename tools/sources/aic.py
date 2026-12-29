#!/usr/bin/env python3
"""Turn the museum's data dump into the snapshot files that the app downloads (see src/artwaita/snapshot.py).

    tools/sources/aic.py artic-api-data.tar.bz2 out/

The dump (https://artic-api-data.s3.amazonaws.com/artic-api-data.tar.bz2, updated nightly) is
read as an archive or as a folder that holds `json/artworks/{id}.json`. Every file is the record
that the API gives for that work. The output folder gets `manifest.json` and a data file named
after its content. The works are put in the order of the API's own list, the most recently
updated first, so that the gallery looks the same whichever way the catalog was loaded.

Exit status 1 when the dump yields suspiciously few works: a broken dump must never replace a good
snapshot.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sys
import tarfile
from collections.abc import Iterator

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src"))

from artwaita import data, snapshot  # noqa: E402

_IN_ARCHIVE = re.compile(r"(?:^|/)json/artworks/\d+\.json$")
_IN_FOLDER = re.compile(r"\d+\.json$")
_FOLDERS = ("json/artworks", "artic-api-data/json/artworks", "artworks", ".")


def raw_records(source: str) -> Iterator[bytes]:
    """The content of every artwork file in the dump, whether it is an archive or a folder."""
    if os.path.isdir(source):
        for sub in _FOLDERS:
            folder = os.path.join(source, sub)
            if os.path.isdir(folder) and any(_IN_FOLDER.fullmatch(n) for n in os.listdir(folder)):
                for name in os.listdir(folder):
                    if _IN_FOLDER.fullmatch(name):
                        with open(os.path.join(folder, name), "rb") as f:
                            yield f.read()
                return
        raise SystemExit(f"no json/artworks folder in {source}")
    with tarfile.open(source, "r|*") as tar:  # streamed: the archive is never unpacked on disk
        for member in tar:
            if member.isfile() and _IN_ARCHIVE.search(member.name):
                f = tar.extractfile(member)
                if f:
                    yield f.read()


def build(source: str, out_dir: str, created: str, min_count: int) -> dict:
    works: dict[int, data.Artwork] = {}
    files = unreadable = unusable = 0
    for raw in raw_records(source):
        files += 1
        try:
            item = json.loads(raw)
        except ValueError:
            unreadable += 1
            continue
        if isinstance(item, dict) and isinstance(item.get("data"), dict):
            item = item["data"]  # the API's wrapper, in case a file keeps it
        art = data.parse_api_item(item) if isinstance(item, dict) else None
        if art is None or snapshot.from_record(snapshot.to_record(art)) is None:
            unusable += 1  # no image, no title, or something the app would refuse
            continue
        works[art.id] = art
    print(f"{files} files: {len(works)} works, {unusable} without an image or title, {unreadable} unreadable")
    if len(works) < min_count:
        raise SystemExit(f"only {len(works)} works (at least {min_count} expected): not publishing this")
    ordered = sorted(works.values(), key=lambda a: (a.updated_at, a.id), reverse=True)
    return snapshot.write(ordered, out_dir, created)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("dump", help="the .tar.bz2 of the museum's data dump, or a folder with json/artworks")
    parser.add_argument("out", help="folder for manifest.json and the data file")
    parser.add_argument("--created", default=None, help="time stamp for the manifest (default: now, UTC)")
    parser.add_argument("--min-count", type=int, default=50_000, help="refuse to write fewer works than this")
    args = parser.parse_args()
    created = args.created or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    manifest = build(args.dump, args.out, created, args.min_count)
    print(f"wrote {manifest['file']}: {manifest['count']} works, {manifest['size'] / 1e6:.1f} MB, sha256 {manifest['sha256'][:12]}…")


if __name__ == "__main__":
    main()
