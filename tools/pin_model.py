#!/usr/bin/env python3
"""Check the model that search by description downloads against the numbers written in src/artwaita/embedding.py.

    tools/pin_model.py            download each file of embedding.MODEL, compare its size and SHA-256 with the ones
                                  in the code, say which differ, and exit with 1 if any do
    tools/pin_model.py DIRECTORY  the same for files that are already in DIRECTORY (named as in the model)
    tools/pin_model.py --print    print the lines to paste into embedding.MODEL for the files as they are now

Run it before a release and whenever REVISION or a file in embedding.py is changed: the numbers in the code were
copied from the pages of the model on Hugging Face, and nothing but this script has seen the files themselves.
The application refuses to download a file whose checksum does not match, so a wrong number means that the feature
does not work, not that anything unsafe is installed.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from artwaita import embedding, net  # noqa: E402


def measure(path: str) -> tuple[int, str]:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return os.path.getsize(path), digest.hexdigest()


def check(spec: embedding.ModelSpec, directory: str | None, download=net.download_resumable) -> list[tuple[embedding.ModelFile, int, str, list[str]]]:
    """For every file: (the file as described, its real size, its real SHA-256, what differs). With no `directory`
    the files are fetched to a temporary one."""
    results = []
    with tempfile.TemporaryDirectory() as scratch:
        for f in spec.files:
            if directory is not None:
                path = os.path.join(directory, f.name)
            else:
                path = os.path.join(scratch, f.name)
                print(f"downloading {f.name} ({f.size:,} bytes)…", file=sys.stderr)
                download(f.url, path, 60.0, max(f.size, 1) * 2 + (64 << 20))
            size, digest = measure(path)
            wrong = []
            if size != f.size:
                wrong.append(f"size {size} (the code says {f.size})")
            if digest != f.sha256:
                wrong.append(f"sha256 {digest} (the code says {f.sha256})")
            results.append((f, size, digest, wrong))
            if directory is None:
                os.remove(path)
    return results


def main(argv: list[str] | None = None, spec: embedding.ModelSpec = embedding.MODEL) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("directory", nargs="?", help="files that are already on disk")
    parser.add_argument("--print", action="store_true", help="print the numbers for pasting instead of comparing")
    args = parser.parse_args(argv)
    results = check(spec, args.directory)
    if args.print:
        for f, size, digest, _wrong in results:
            print(f'ModelFile("{f.name}", ..., "{digest}", {size:_}),')
        return 0
    bad = 0
    for f, _size, _digest, wrong in results:
        print(f"{f.name}: " + ("ok" if not wrong else "DIFFERS: " + "; ".join(wrong)))
        bad += bool(wrong)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
