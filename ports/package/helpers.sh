#!/bin/sh
# Handset's own helpers, for a package, into build/parts: the one that works iPhones and looks round the
# network (ios/), and on Windows the desktop's (win/). Needs Rust; on Windows, Git's own shell.
set -e
cd "$(dirname "$0")/../.."
mkdir -p build/parts
case "$(uname -s)" in
Darwin)
    (cd ios && cargo build --release --locked)
    cp ios/target/release/handset-ios build/parts/
    ;;
*)
    target=x86_64-pc-windows-msvc
    # The C runtime goes inside them: a PC needn't have Microsoft's installed.
    export RUSTFLAGS="-C target-feature=+crt-static"
    rustup target add $target
    (cd win && cargo build --release --locked --target $target) & desk=$!
    (cd ios && cargo build --release --locked --target $target)
    wait $desk
    cp ios/target/$target/release/handset-ios.exe win/target/$target/release/handset-desk.exe build/parts/
    ;;
esac
ls -l build/parts
