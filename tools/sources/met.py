#!/usr/bin/env python3
"""Snapshot of The Metropolitan Museum of Art, from its Collection API.

    tools/sources/met.py out/ --state state-met.jsonl.gz [--previous manifest-met.json]

The picture addresses are only in the record of each object, so there is one request per object, for close to half
a million objects. The museum asks for no more than 80 requests a second; this stays far below. A run stops after
--minutes and saves where it is, and the next one goes on. Only when the first pass is complete is a snapshot
written. Later passes ask only for what changed since the last one (`objects?metadataDate=`) and drop what has
left the list of all objects.

Reference: https://metmuseum.github.io
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import common
from artwaita import data, sources

API = "https://collectionapi.metmuseum.org/public/collection/v1/objects"
ORIGIN = "https://collectionapi.metmuseum.org"
CHUNK = 200  # objects between two points where the crawl can be left
SAVE_EVERY = 25  # chunks
FORMAT_CHECK = 3000  # so many objects without a single usable one: the answers are not what this expects
PER_SECOND = 10.0
WORKERS = 8


def image_path(item: dict) -> str | None:
    """"<department>/<file>" if both files are where the app will look for them."""
    large, small = item.get("primaryImage") or "", item.get("primaryImageSmall") or ""
    prefix = sources.MET_IMAGES + "/"
    if not large.startswith(prefix):
        return None
    parts = large[len(prefix) :].split("/")
    if len(parts) != 3 or parts[1] != "original" or small != f"{prefix}{parts[0]}/web-large/{parts[2]}":
        return None
    path = urllib.parse.quote(f"{parts[0]}/{parts[2]}", safe="/%()~,.+_-")
    return path if data.valid_image_path(path) else None


def _ratio(item: dict) -> float:
    """From the object's own size: the API does not give the picture's."""
    for element in item.get("measurements") or []:
        sizes = element.get("elementMeasurements") or {}
        width, height = sizes.get("Width"), sizes.get("Height")
        if isinstance(width, (int, float)) and isinstance(height, (int, float)) and width > 0 and height > 0:
            ratio = width / height
            return ratio if 0.2 <= ratio <= 5 else 1.0
    return 1.0


def work(item: dict) -> dict | None:
    try:
        native = int(item["objectID"])
        path = image_path(item)
        if item.get("isPublicDomain") is not True or path is None:
            return None
        artist = common.text(item.get("artistDisplayName"))
        bio = common.text(item.get("artistDisplayBio"))
        tags = ", ".join(common.text(t.get("term")) for t in item.get("tags") or [])
        return common.record(
            sources.MET,
            native,
            title=common.text(item.get("title")),
            artist=f"{artist} ({bio})" if artist and bio else artist,
            year=common.text(item.get("objectDate")),
            medium=common.text(item.get("medium")),
            style=common.text(item.get("department")),  # the museum has no list of styles
            origin=common.text(item.get("culture")) or common.text(item.get("country")),
            alt=tags[: common.MAX_DESCRIPTION],
            ratio=_ratio(item),
            image_id=f"met-{native}",
            image_path=path,
            updated_at=common.text(item.get("metadataDate")),
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def _one(fetch, native: int) -> tuple[int, dict | None]:
    try:
        return native, work(json.loads(fetch(f"{API}/{native}")))
    except urllib.error.HTTPError as exc:
        if exc.code != 404:  # the list names objects that the object address does not know
            raise common.Blocked(f"object {native}: HTTP {exc.code}") from exc
    except ValueError:
        pass  # one record that is not JSON
    return native, None


def crawl(fetch, state_path: str, minutes: float, every: float, workers: int = WORKERS, clock=time.monotonic):
    """Go on with the running pass, or start one. Returns (meta, records, there is something new to publish)."""
    meta, records = common.load_state(state_path)
    now = common.utc_now()
    if not meta.get("started"):
        if meta.get("complete") and common.age_days(meta["complete"], now) < every:
            print("up to date")
            return meta, records, False
        meta.update(started=now, cursor=0, asked=0, taken=0)
    end = clock() + minutes * 60
    listed = json.loads(fetch(API))["objectIDs"]
    if not listed:
        raise SystemExit("the list of objects is empty")
    everything = set(listed)
    number = sources.NUMBERS[sources.MET]
    for art_id in [i for i in records if sources.split_id(i)[1] not in everything]:
        del records[art_id]  # withdrawn
    wanted = listed
    if meta.get("complete"):
        since = meta["complete"][:10]
        wanted = json.loads(fetch(f"{API}?metadataDate={since}")).get("objectIDs") or []
    todo = sorted(i for i in wanted if i > meta["cursor"])
    done = False
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for start in range(0, len(todo), CHUNK):
                if clock() >= end:
                    break
                chunk = todo[start : start + CHUNK]
                for native, made in list(pool.map(lambda n: _one(fetch, n), chunk)):
                    art_id = sources.make_id(number, native)
                    if made:
                        records[art_id] = made
                        meta["taken"] += 1
                    else:
                        records.pop(art_id, None)
                meta["asked"] += len(chunk)
                meta["cursor"] = chunk[-1]
                if not meta.get("complete") and meta["asked"] >= FORMAT_CHECK and not meta["taken"]:
                    raise SystemExit("not one usable object: has the format changed? Nothing is saved")
                print(f"{meta['asked']} of {len(todo)} asked, {len(records)} works", flush=True)
                if (start // CHUNK + 1) % SAVE_EVERY == 0:
                    common.save_state(state_path, meta, records)
            else:
                done = True
    except common.Blocked:
        common.save_state(state_path, meta, records)
        raise
    if done:
        meta.update(complete=meta["started"], started="", cursor=0)
    common.save_state(state_path, meta, records)
    return meta, records, done


def main(argv: list[str] | None = None) -> None:
    args = common.crawl_arguments(__doc__.split("\n\n")[0], min_count=50_000).parse_args(argv)
    _meta, records, fresh = crawl(common.Fetcher(PER_SECOND), args.state, args.minutes, args.every)
    if fresh:
        common.publish(records.values(), args.out, sources.MET, ORIGIN, args.min_count, args.previous)


if __name__ == "__main__":
    main()
