#!/usr/bin/env python3
"""Say which old data files of the catalog snapshot may be deleted from the release.

    gh release view catalog-snapshot --json assets \\
        | tools/prune_snapshot_assets.py --new out/manifest.json --before before/manifest.json

Each museum has its own data files (catalog-<hash> for the AIC, catalog-cma-<hash> and so on), and only those of
the museum that the new manifest is about are looked at.

Prints the names to delete, one per line. Used by .github/workflows/snapshot.yml.

An app that has read the old manifest a moment ago is about to ask for the data file that it names. If that file
is already gone, the museum's API is used instead (about 1,300 requests for that one user), so a file is kept:

* if it is the one the new manifest names;
* if it is the one the manifest that was just replaced named (`--before`): whoever read that manifest is
  still on the way to it, and it goes with the next run, a week later;
* if it is younger than `--grace-days` (default 3), so that two runs in a row do not delete each other's work.

When the manifest that was replaced cannot be read (the first run, or the download failed), nothing is deleted:
the next run does the cleaning. Keeping a file too long costs a few megabytes, deleting it too early costs
the museum 1,300 requests.
"""

from __future__ import annotations

import argparse
import datetime
import json
import re
import sys

# Same shape as snapshot.write gives them; nothing else in the release (the crawl states) is ever touched.
_HASH = r"[0-9a-f]{12}\.jsonl\.gz"
DATA_FILES = {"aic": re.compile(f"catalog-{_HASH}")}
DATA_FILES |= {key: re.compile(f"catalog-{key}-{_HASH}") for key in ("cma", "met", "rijks")}
DATA_FILE = DATA_FILES["aic"]
GRACE_DAYS = 3


def museum_of(name: object) -> str | None:
    """Whose data file `name` is, or None if it is not one."""
    if not isinstance(name, str):
        return None
    return next((key for key, pattern in DATA_FILES.items() if pattern.fullmatch(name)), None)


def manifest_file(path: str) -> str | None:
    """The data file that the manifest at `path` names, or None if there is no usable manifest."""
    try:
        with open(path, encoding="utf-8") as f:
            name = json.load(f).get("file")
    except (OSError, ValueError, AttributeError):  # missing, not JSON, or not an object
        return None
    return name if museum_of(name) else None


def _created(value: object) -> datetime.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=datetime.timezone.utc)


def stale_assets(
    assets: list[dict], keep: set[str], now: datetime.datetime, grace: datetime.timedelta, museum: str = "aic"
) -> list[str]:
    """Names of the data files of `museum` in `assets` (as `gh release view --json assets` gives them) that may go."""
    stale = []
    for asset in assets:
        name = asset.get("name") if isinstance(asset, dict) else None
        if museum_of(name) != museum or name in keep:
            continue
        created = _created(asset.get("createdAt"))
        if created is None or now - created < grace:  # no date, or a young file: when in doubt, keep it
            continue
        stale.append(name)
    return stale


def main(argv: list[str] | None = None, stdin=None, now: datetime.datetime | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--new", required=True, help="the manifest that has just been published")
    parser.add_argument("--before", required=True, help="the manifest that it replaced (may be missing)")
    parser.add_argument("--grace-days", type=float, default=GRACE_DAYS)
    args = parser.parse_args(argv)

    new = manifest_file(args.new)
    if new is None:
        print(f"{args.new}: no usable manifest, nothing is deleted", file=sys.stderr)
        return 1
    before = manifest_file(args.before)
    if before is None:
        print(f"{args.before}: the replaced manifest is not readable, nothing is deleted this time", file=sys.stderr)
        return 0
    try:
        assets = json.load(stdin or sys.stdin).get("assets")
        if not isinstance(assets, list):
            raise ValueError("no list of assets")
    except (ValueError, AttributeError) as exc:
        print(f"the list of assets is not readable ({exc}), nothing is deleted", file=sys.stderr)
        return 1
    grace = datetime.timedelta(days=args.grace_days)
    now = now or datetime.datetime.now(datetime.timezone.utc)
    for name in stale_assets(assets, {new, before}, now, grace, museum_of(new)):
        print(name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
