"""What the snapshot builders of the museums share: polite requests, the guard before publishing, and the state of
a crawl that takes more than one run. The file format itself is written by artwaita/snapshot.py."""

from __future__ import annotations

import argparse
import datetime
import gzip
import json
import os
import sys
import threading
import time
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src"))

from artwaita import data, net, snapshot, sources  # noqa: E402

MAX_ANSWER = 64 * 1024 * 1024
MAX_DESCRIPTION = 500  # characters: enough to search by, and the file stays small
# A snapshot with this much less than the published one means something broke, not that a museum withdrew works.
KEEP_SHARE = 0.9
TRIES = 5


class Blocked(Exception):
    """The museum keeps refusing: stop asking, keep what there is."""


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def age_days(stamp: str, now: str) -> float:
    def parse(text: str) -> datetime.datetime:
        return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))

    return (parse(now) - parse(stamp)).total_seconds() / 86400


class Fetcher:
    """GET with a ceiling on requests per second (shared by the threads that use it) and patient retries."""

    def __init__(self, per_second: float, get=net.fetch, sleep=time.sleep):
        self._every = 1.0 / per_second
        self._get, self._sleep = get, sleep
        self._lock = threading.Lock()
        self._next = 0.0

    def _wait_turn(self) -> None:
        with self._lock:
            now = time.monotonic()
            turn = max(now, self._next)
            self._next = turn + self._every
        if turn > now:
            self._sleep(turn - now)

    def __call__(self, url: str, accept: str = "application/json") -> bytes:
        """The body. A 404 is raised as it is; anything that stays wrong after TRIES attempts is Blocked."""
        for attempt in range(TRIES):
            self._wait_turn()
            wait = 2.0**attempt * 5
            try:
                return self._get(url, accept, 120, max_bytes=MAX_ANSWER)
            except urllib.error.HTTPError as exc:
                if exc.code not in (403, 429) and exc.code < 500:
                    raise
                asked = exc.headers.get("Retry-After", "") if exc.headers else ""
                if asked.isdigit():
                    wait = max(wait, min(float(asked), 600))
                problem = f"HTTP {exc.code}"
            except OSError as exc:
                problem = repr(exc)
            if attempt + 1 < TRIES:
                self._sleep(wait)
        raise Blocked(f"{url}: {problem} after {TRIES} attempts")


def text(value: object, limit: int = snapshot.MAX_TEXT) -> str:
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def record(source: str, native: int, **fields) -> dict | None:
    """One work as a line of the data file, or None if the app would refuse it."""
    art = data.Artwork(
        id=sources.make_id(sources.NUMBERS[source], native),
        source=source,
        public_domain=True,  # the builders take nothing else
        **fields,
    )
    line = snapshot.to_record(art)
    return line if snapshot.from_record(line, source) else None


def published_count(path: str | None) -> int:
    """The number of works in the manifest at `path` (the published one), 0 if there is none to be read."""
    if not path or not os.path.exists(path):
        return 0
    with open(path, encoding="utf-8") as f:
        return int(json.load(f)["count"])


def publish(records, out_dir: str, source: str, origin: str, min_count: int, previous: str | None = None) -> dict:
    """Write the snapshot of `source`, unless it looks broken."""
    works = [art for art in (snapshot.from_record(r, source) for r in records) if art]
    floor = max(min_count, int(published_count(previous) * KEEP_SHARE))
    if len(works) < floor:
        raise SystemExit(f"{source}: only {len(works)} works (at least {floor} expected): not publishing this")
    manifest = snapshot.write(works, out_dir, utc_now(), source=source, origin=origin)
    if manifest["size"] > snapshot.MAX_DOWNLOAD or manifest["count"] > snapshot.MAX_RECORDS:
        os.remove(os.path.join(out_dir, snapshot.manifest_name(source)))
        raise SystemExit(f"{source}: the snapshot is bigger than the app accepts ({manifest['size']} bytes)")
    print(f"wrote {manifest['file']}: {manifest['count']} works, {manifest['size'] / 1e6:.1f} MB")
    return manifest


# ---- the state of a crawl ----------------------------------------------------------


def load_state(path: str) -> tuple[dict, dict[int, dict]]:
    """(where the crawl stands, the records it has so far by id). Both empty if there is no state yet.

    A state that cannot be read is an error: starting over would throw away days of requests."""
    if not os.path.exists(path):
        return {}, {}
    with gzip.open(path, "rt", encoding="utf-8") as f:
        meta = json.loads(f.readline())
        records = {}
        for line in f:
            item = json.loads(line)
            records[item["i"]] = item
    return meta, records


def save_state(path: str, meta: dict, records: dict[int, dict]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    part = path + ".part"
    with gzip.open(part, "wt", encoding="utf-8", compresslevel=6) as f:
        f.write(json.dumps(meta) + "\n")
        for item in records.values():
            f.write(json.dumps(item, separators=(",", ":")) + "\n")
    os.replace(part, path)


def crawl_arguments(description: str, min_count: int) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("out", help="folder for the manifest and the data file")
    parser.add_argument("--state", required=True, help="file that carries the crawl from one run to the next")
    parser.add_argument("--previous", help="the published manifest, to refuse a snapshot that lost too much")
    parser.add_argument("--minutes", type=float, default=300, help="stop asking after this long and save the state")
    parser.add_argument("--every", type=float, default=6, help="days between passes once the first is complete")
    parser.add_argument("--min-count", type=int, default=min_count, help="refuse to write fewer works than this")
    return parser
