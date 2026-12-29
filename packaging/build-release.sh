#!/usr/bin/env bash
# Builds dist/artwaita-<version>-linux-<arch>.tar.gz. Run it inside org.gnome.Sdk//51 (see release.yml): the
# compiled Python packages must match the Python of the GNOME 51 runtime.
# The tree only works from /app/extra/artwaita, where FlatPark's package unpacks it.
set -euo pipefail
cd "$(dirname "$0")/.."

prefix=/app/extra/artwaita
version=$(sed -n "s/^ *version: '\(.*\)',$/\1/p" meson.build)
arch=$(uname -m)
work=$(mktemp -d "$PWD/.release.XXXXXX")
trap 'chmod -R u+w "$work"; rm -rf "$work"' EXIT

meson setup "$work/build" --prefix="$prefix"
DESTDIR="$work/stage" meson install -C "$work/build"
tree="$work/stage$prefix"
pkg="$tree/share/artwaita"  # on sys.path already (see src/artwaita.in)

python3 -m pip install --no-deps --only-binary=:all: --no-compile --no-cache-dir \
  --target "$pkg" -r packaging/requirements-release.txt
rm -rf "$pkg/bin"
find "$tree" -name __pycache__ -type d -prune -exec rm -rf {} +
install -Dm644 LICENSE "$tree/share/licenses/artwaita/LICENSE"

mkdir -p dist
tar --sort=name --owner=0 --group=0 --numeric-owner -C "$work/stage/app/extra" \
  -czf "dist/artwaita-$version-linux-$arch.tar.gz" artwaita
ls -l dist
