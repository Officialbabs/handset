//! Handset's desktop helper on Windows. Alone (or with --icon PATH) it is the desktop that
//! handset/desk.py speaks to, a line of JSON each way: its docstring is the contract. The other
//! modes do one thing, print nothing and say how it went by their exit code:
//!
//!     handset-desk.exe [--icon ICO]
//!     handset-desk.exe shortcut --to LNK --target EXE --args "..." --icon ICO --id AUMID --about TEXT
//!     handset-desk.exe shortcuts       many of them: each one's words as a JSON list on a line of its input
//!     handset-desk.exe window --hwnd N --id AUMID --name NAME --command CMDLINE --icon ICO
//!     handset-desk.exe --forget        what it wrote about itself for this person, taken off
//!
//! --test is for ports/probe/desk.py only.

#![windows_subsystem = "windows"]

mod beacon;
mod cloud;
mod common;
mod desk;
mod gatt;
mod note;
mod players;
mod playing;
mod shell;
mod sound;
mod test;
mod tray;

fn main() {
    let args: Vec<String> = std::env::args_os().skip(1).map(|a| a.to_string_lossy().into_owned()).collect();
    let code = match args.first().map(String::as_str) {
        Some("shortcut") => shell::done(shell::shortcut(&args[1..])),
        Some("shortcuts") => shell::shortcuts(),
        Some("files") => cloud::run(&args[1..]),
        Some("window") => shell::done(shell::window(&args[1..])),
        Some("--forget") => shell::done(shell::forget()),
        Some("--test") => test::run(&args[1..]),
        None | Some("--icon" | "--test-id") => desk::run(&args),
        _ => 2,
    };
    std::process::exit(code);
}
