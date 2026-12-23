#!/bin/sh
# What a package is made with, name, version and (for Rust's) license, as its page lists it.
#   parts.sh crates             Rust's, in Handset's helpers (where Rust is; on Windows, Git's own shell)
#   parts.sh libraries [PYTHON] Homebrew's and PyPI's on macOS, MSYS2's on Windows (in its own shell)
set -e
cd "$(dirname "$0")/../.."
mac=; [ "$(uname -s)" = Darwin ] && mac=1
case "$1" in
crates)
    if [ $mac ]; then helpers=ios; else helpers="ios win win/camera"; fi
    for helper in $helpers; do
        (cd $helper && cargo tree --quiet --locked --edges normal --no-dedupe --prefix none --format '{p} | {l}')
    done | grep -v "^handset-" | sed 's/ (proc-macro)//' | LC_ALL=C sort -u
    ;;
libraries)
    if [ $mac ]; then
        named="gtk4 libadwaita pygobject3 py3cairo librsvg gstreamer adwaita-icon-theme"
        # shellcheck disable=SC2086
        brew list --versions $named $(brew deps --union $named) | sort -u
        echo
        "${2:-python3}" -m pip list --format=freeze  # Homebrew's own Python parts too
    else
        pacman -Q | sed -n 's/^mingw-w64-ucrt-x86_64-//p'
    fi
    ;;
esac
