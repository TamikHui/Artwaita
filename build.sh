#!/usr/bin/env bash
# Build and check Artwaita.
#   ./build.sh            — build and install the Flatpak for the current user (no tests)
#   ./build.sh run        — the same, then launch it right away
#   ./build.sh test       — tests only (no flatpak-builder)
#   ./build.sh check      — tests first, then build and install
#   ./build.sh dev        — start from the source tree, no build at all (needs GTK 4 + libadwaita)
#   ./build.sh meson      — plain Meson build into ./build/install (needs meson and ninja)
#   ./build.sh clean      — remove build directories
#
# Tip: drag this file into a terminal window and press Enter — the installation starts.
# Run it in a system terminal, not inside a Flatpak-packaged editor.
set -euo pipefail

APP_ID="io.github.tamikhui.Artwaita"
RUNTIME_VERSION="51"   # keep in sync with "runtime-version" in the manifest
FLATHUB_URL="https://dl.flathub.org/repo/flathub.flatpakrepo"

# Works when started by dragging the file into a terminal, through a symlink,
# or from any directory (paths with spaces and non-ASCII letters are fine).
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"

die() { echo "error: $*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

# ---- tests --------------------------------------------------------------------

run_tests() {
    have python3 || die "python3 is not installed."
    echo "==> Unit tests"
    PYTHONDONTWRITEBYTECODE=1 python3 -W ignore::DeprecationWarning -m unittest \
        tests.test_core tests.test_snapshot tests.test_sync tests.test_modelstore tests.test_semantic tests.test_semantic_service
    if python3 -c 'import gi; gi.require_version("Adw", "1")' >/dev/null 2>&1; then
        echo "==> Window tests"
        if have xvfb-run; then
            PYTHONDONTWRITEBYTECODE=1 xvfb-run -a python3 -W ignore::DeprecationWarning tests/test_ui.py
        elif [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
            PYTHONDONTWRITEBYTECODE=1 python3 -W ignore::DeprecationWarning tests/test_ui.py
        else
            echo "No display and no xvfb-run — window tests skipped."
        fi
    else
        echo "PyGObject/libadwaita not found — window tests skipped."
    fi
}

# ---- Flatpak ------------------------------------------------------------------

# Unmounts stale rofiles-fuse directories left by earlier failed builds,
# otherwise rm -rf fails with "Device or resource busy".
unmount_stale() {
    local m
    shopt -s nullglob
    for m in .flatpak-builder/rofiles/*; do
        fusermount3 -uz "$m" 2>/dev/null || fusermount -uz "$m" 2>/dev/null \
            || umount -l "$m" 2>/dev/null || true
    done
    shopt -u nullglob
}

clean_dirs() {
    unmount_stale
    rm -rf build-dir .flatpak-builder 2>/dev/null \
        || echo "Warning: could not remove everything (a rofiles mount may be left). Continuing." >&2
}

# The GNOME runtime and SDK must be installed. If they are missing, let flatpak-builder
# fetch them from Flathub (adding the Flathub remote for this user if necessary).
dependency_args() {
    local ref
    for ref in "org.gnome.Platform//$RUNTIME_VERSION" "org.gnome.Sdk//$RUNTIME_VERSION"; do
        if ! flatpak info "$ref" >/dev/null 2>&1; then
            echo "==> $ref is not installed; it will be downloaded from Flathub" >&2
            if ! flatpak remotes --user --columns=name 2>/dev/null | grep -qx flathub; then
                flatpak remote-add --user --if-not-exists flathub "$FLATHUB_URL" >&2
            fi
            echo "--install-deps-from=flathub"
            return
        fi
    done
}

# flatpak-builder as a normal program, or as the org.flatpak.Builder Flatpak.
pick_builder() {
    if have flatpak-builder; then
        BUILDER=(flatpak-builder)
        return
    fi
    if have flatpak && flatpak info org.flatpak.Builder >/dev/null 2>&1; then
        BUILDER=(flatpak run org.flatpak.Builder)
        return
    fi
    die "flatpak-builder not found. Fedora: dnf install flatpak-builder; Silverblue: rpm-ostree install flatpak-builder (or: flatpak install flathub org.flatpak.Builder); Ubuntu: apt install flatpak-builder."
}

build_flatpak() {
    have flatpak || die "flatpak is not installed."
    pick_builder
    local deps=() line
    line="$(dependency_args)"
    [ -z "$line" ] || deps=("$line")

    clean_dirs
    local log status=0
    log="$(mktemp)"
    # pipefail + tee: the builder's exit code is preserved and the output is visible at once
    "${BUILDER[@]}" --user --install --force-clean "${deps[@]}" build-dir "$APP_ID.json" 2>&1 | tee "$log" || status=$?
    if [ "$status" -ne 0 ] && grep -q "rofiles-fuse" "$log"; then
        # A common failure: FUSE is unavailable (container/Toolbox, directory permissions).
        # Retry without rofiles-fuse and with a clean state directory outside the project.
        echo "==> rofiles-fuse is unavailable, trying without it (a bit slower)"
        unmount_stale
        local state
        mkdir -p "${XDG_CACHE_HOME:-$HOME/.cache}"
        state="$(mktemp -d "${XDG_CACHE_HOME:-$HOME/.cache}/artwaita-flatpak.XXXXXX")"
        rm -rf build-dir 2>/dev/null || true
        status=0
        "${BUILDER[@]}" --disable-rofiles-fuse --state-dir="$state" --user --install --force-clean \
            "${deps[@]}" build-dir "$APP_ID.json" || status=$?
        rm -rf "$state" 2>/dev/null || true
    fi
    rm -f "$log"
    [ "$status" -eq 0 ] || { echo "Build failed (code $status)." >&2; exit "$status"; }
    echo "Done. Run: flatpak run $APP_ID"
}

# ---- no Flatpak: source tree and plain Meson ----------------------------------

# Needs PyGObject, GTK 4 and libadwaita >= 1.5 (GNOME systems ship them).
run_dev() {
    have python3 || die "python3 is not installed."
    python3 - <<'PY' >/dev/null 2>&1 || die "PyGObject, GTK 4 or libadwaita >= 1.5 is missing. Use './build.sh' (Flatpak) instead."
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw
assert (Adw.get_major_version(), Adw.get_minor_version()) >= (1, 5)
PY
    echo "==> Starting Artwaita from the source tree"
    # data/ holds the icons, so the app icon is found without installing.
    export XDG_DATA_DIRS="$PWD/data:${XDG_DATA_DIRS:-/usr/local/share:/usr/share}"
    PYTHONPATH=src exec python3 -m artwaita
}

build_meson() {
    have meson && have ninja || die "meson and ninja are required. Fedora: dnf install meson ninja-build (on Silverblue use a toolbox), Ubuntu: apt install meson ninja-build."
    local prefix="$PWD/build/install"
    echo "==> Configuring"
    if [ -d build/meson-private ]; then
        meson setup build --prefix="$prefix" --reconfigure >/dev/null
    else
        meson setup build --prefix="$prefix" >/dev/null
    fi
    echo "==> Installing to $prefix"
    meson install -C build >/dev/null
    echo "==> Running unit tests"
    meson test -C build --print-errorlogs
    echo "Done. Start it with: $prefix/bin/artwaita"
}

case "${1:-build}" in
    build) build_flatpak ;;
    run)   build_flatpak; flatpak run "$APP_ID" ;;
    check) run_tests; build_flatpak ;;
    test)  run_tests ;;
    dev)   run_dev ;;
    meson) build_meson ;;
    clean) clean_dirs; rm -rf build; find . -name __pycache__ -prune -exec rm -rf {} +; echo "Cleaned." ;;
    -h|--help|help) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//' ;;
    *)     echo "Usage: $0 [build|run|check|test|dev|meson|clean]" >&2; exit 2 ;;
esac
