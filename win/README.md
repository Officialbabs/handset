# handset-desk.exe

Handset's desktop helper on Windows: notifications, media controls, the computer's players, the tray
icon and Bluetooth, a line of JSON each way. The contract is `handset/desk.py`'s docstring; the modes
are in `src/main.rs`.

Build, from this folder (cargo reads `.cargo/config.toml` only from here):

    cargo build --release --locked --target x86_64-pc-windows-msvc

The program is `target\x86_64-pc-windows-msvc\release\handset-desk.exe`. `ports/probe/desk.py` tries
it on a Windows machine.
