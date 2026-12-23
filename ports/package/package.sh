#!/bin/sh
# Builds Handset's package on the system it's for: Handset-VERSION.dmg on macOS (Homebrew's Python and
# libraries), Handset-VERSION-Setup.exe on Windows (in MSYS2's UCRT64 shell). Into dist/.
#   package.sh [PYTHON]
set -e
cd "$(dirname "$0")/../.."
PYTHON=${1:-python3}
VERSION=$("$PYTHON" -c 'from handset import VERSION; print(VERSION)')
[ -e build/parts/handset-ios ] || [ -e build/parts/handset-ios.exe ] || sh ports/package/helpers.sh
"$PYTHON" ports/package/fetch.py build/parts
"$PYTHON" ports/package/icons.py build/parts
"$PYTHON" -m PyInstaller -y --log-level WARN --workpath build/work ports/package/handset.spec

case "$(uname -s)" in
Darwin)
    app=dist/Handset.app
    # Signed whole, by nobody in particular: macOS calls an app signed any less "damaged".
    codesign --force --deep --sign - "$app"
    codesign --verify --deep --strict "$app"
    rm -rf build/dmg && mkdir -p build/dmg && cp -R "$app" build/dmg/ && ln -s /Applications build/dmg/Applications
    # (hdiutil finds its own volume busy now and then: once more, then)
    for _ in 1 2 3; do
        hdiutil create -quiet -ov -volname Handset -srcfolder build/dmg -format ULFO "dist/Handset-$VERSION.dmg" && break
        sleep 5
    done
    ls -lh "dist/Handset-$VERSION.dmg"
    ;;
*)
    makensis -V2 "-DVERSION=$VERSION" "-DFROM=$(cygpath -w "$PWD/dist/Handset")" "-DICON=$(cygpath -w "$PWD/build/parts/handset.ico")" \
        "-DTO=$(cygpath -w "$PWD/dist/Handset-$VERSION-Setup.exe")" "$(cygpath -w "$PWD/ports/package/windows.nsi")"
    ls -lh "dist/Handset-$VERSION-Setup.exe"
    ;;
esac
