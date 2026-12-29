#!/usr/bin/env bash
# Run inside org.gnome.Platform//51: the archive's packages and the app import on the runtime that users get.
set -euo pipefail
cd "$(dirname "$0")/.."
work=$(mktemp -d "$PWD/.smoke.XXXXXX")
trap 'chmod -R u+w "$work"; rm -rf "$work"' EXIT
tar -C "$work" -xzf dist/artwaita-*-linux-"$(uname -m)".tar.gz
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$work/artwaita/share/artwaita" \
  python3 -c "import numpy, onnxruntime, tokenizers, artwaita.main; print('smoke test ok')"
