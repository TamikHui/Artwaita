#!/usr/bin/env python3
"""Check that the app can really read the catalog snapshot that it is pointed at.

    tools/check_snapshot_url.py --repository owner/name

If the snapshot cannot be reached, every new user silently falls back to the museum's API:
about 1,300 requests each, which the museum asks everyone not to do. Nothing in the app
shows it, so this check runs in CI (after the snapshot is published, and when the address changes).

Two things are checked:

* the address in `data.SNAPSHOT_URL` is the one that this repository publishes to (the release
  tagged `catalog-snapshot`);
* the snapshot behind it downloads with the app's own code (`snapshot.download`: manifest, size,
  SHA-256) and every record in it is read without a refusal.

Exit status 1, with a message, when either fails.
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from artwaita import data, snapshot  # noqa: E402

RELEASE_TAG = "catalog-snapshot"  # keep in sync with .github/workflows/snapshot.yml
MIN_COUNT = 50_000  # the same floor as tools/build_snapshot.py
MIN_COUNTS = {"aic": MIN_COUNT, "cma": 20_000, "met": 50_000, "rijks": 50_000}  # as in tools/sources/


def expected_url(repository: str) -> str:
    return f"https://github.com/{repository}/releases/download/{RELEASE_TAG}/manifest.json"


def check_address(url: str, repository: str) -> str | None:
    """None if `url` is where `repository` publishes the snapshot, otherwise what is wrong."""
    expected = expected_url(repository)
    if url.lower() == expected.lower():  # GitHub's owner and repository names are not case-sensitive
        return None
    return (
        f"the app reads the snapshot from {url}, but {repository} publishes it at {expected}: "
        "set SNAPSHOT_URL in src/artwaita/data.py to the second address"
    )


def verify(url: str, min_count: int = MIN_COUNT, museum: str = "aic") -> str:
    """Download the snapshot the way the app does and read all of it. Returns a one-line summary.

    Raises snapshot.SnapshotError (not usable) or OSError (not reachable)."""
    with tempfile.TemporaryDirectory() as work:
        path, manifest = snapshot.download(url, work)
        reader = snapshot.Reader(path, museum)
        try:
            if reader.count != manifest["count"]:
                raise snapshot.SnapshotError("the header and the manifest disagree on the count")
            total = 0
            while batch := reader.read_batch(5000):
                total += len(batch)
            if reader.skipped:
                raise snapshot.SnapshotError(f"the app would refuse {reader.skipped} of the records")
        finally:
            reader.close()
    if total < min_count:
        raise snapshot.SnapshotError(f"only {total} works (at least {min_count} expected)")
    return f"{manifest['file']}: {total} works, {manifest['size'] / 1e6:.1f} MB, made {manifest['created']}"


def fail(message: str) -> None:
    prefix = "::error::" if os.environ.get("GITHUB_ACTIONS") else "error: "
    print(prefix + message, file=sys.stderr)
    raise SystemExit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", ""), help="owner/name that publishes the snapshot")
    parser.add_argument("--url", default=data.SNAPSHOT_URL, help="the address to check (default: the one in the app)")
    parser.add_argument("--museum", choices=sorted(MIN_COUNTS), default="aic", help="whose snapshot to read")
    parser.add_argument("--min-count", type=int, help="default: the museum's floor")
    parser.add_argument("--attempts", type=int, default=4, help="tries, for a release that was published a moment ago")
    parser.add_argument("--wait", type=float, default=15, help="seconds between tries")
    args = parser.parse_args()

    if args.repository:
        problem = check_address(args.url, args.repository)
        if problem:
            fail(problem)
    url = snapshot.manifest_url(args.url, args.museum)  # the other museums' lie beside the AIC's
    min_count = MIN_COUNTS[args.museum] if args.min_count is None else args.min_count
    for attempt in range(1, args.attempts + 1):
        try:
            print(f"ok: {verify(url, min_count, args.museum)}")
            return
        except (snapshot.SnapshotError, OSError, ValueError) as exc:
            print(f"attempt {attempt} of {args.attempts}: {exc!r}", file=sys.stderr)
            if attempt == args.attempts:
                fail(f"the snapshot at {url} cannot be used by the app: {exc}")
            time.sleep(args.wait)


if __name__ == "__main__":
    main()
