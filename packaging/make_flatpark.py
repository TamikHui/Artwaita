#!/usr/bin/env python3
"""Writes FlatPark's package directory (registry/<id>/) for the release archives in --dist."""

import argparse
import datetime
import hashlib
import pathlib
import re
import shutil

APP_ID = "io.github.tamikhui.Artwaita"
ROOT = pathlib.Path(__file__).resolve().parent.parent


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=pathlib.Path, required=True)
    parser.add_argument("--out", type=pathlib.Path, required=True)
    args = parser.parse_args()

    version = re.search(r"version: '([^']+)'", (ROOT / "meson.build").read_text()).group(1)
    out = args.out / APP_ID
    shutil.copytree(ROOT / "packaging/flatpark", out, dirs_exist_ok=True)

    manifest = out / f"{APP_ID}.yml"
    text = manifest.read_text()
    for arch in ("x86_64", "aarch64"):
        data = (args.dist / f"artwaita-{version}-linux-{arch}.tar.gz").read_bytes()
        text = text.replace(f"@SHA256_{arch}@", hashlib.sha256(data).hexdigest())
        text = text.replace(f"@SIZE_{arch}@", str(len(data)))
    manifest.write_text(text.replace("@VERSION@", version))

    data_dir = ROOT / "data"
    shutil.copy(data_dir / f"{APP_ID}.desktop", out)
    shutil.copy(data_dir / f"icons/hicolor/512x512/apps/{APP_ID}.png", out)
    shutil.copy(data_dir / f"icons/hicolor/symbolic/apps/{APP_ID}-symbolic.svg", out)
    metainfo = (data_dir / f"{APP_ID}.metainfo.xml").read_text()
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    metainfo = re.sub(rf'(<release version="{re.escape(version)}" date=")[^"]+', rf"\g<1>{today}", metainfo)
    note = "      <p>This package installs the official release archive unmodified.</p>\n    </description>"
    (out / f"{APP_ID}.metainfo.xml").write_text(metainfo.replace("    </description>", note, 1))
    print(out)


if __name__ == "__main__":
    main()
