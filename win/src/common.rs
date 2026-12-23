//! What every part uses: saying a line, and the words Windows wants.

use std::io::Write;
use std::sync::OnceLock;

use serde_json::{Value, json};
use windows::core::GUID;

pub const APP_ID: &str = "io.github.Officialbabs.Handset";
pub const APP_NAME: &str = "Handset";

static ID: OnceLock<String> = OnceLock::new();

/// The id this run goes by: Handset's, except in a test that needs a second player.
pub fn app_id() -> &'static str {
    ID.get().map(String::as_str).unwrap_or(APP_ID)
}

pub fn set_app_id(id: &str) {
    let _ = ID.set(id.to_string());
}

/// One line, whole, whichever thread says it. A pipe nobody reads any more isn't an error.
pub fn say(event: Value) {
    let line = format!("{event}\n");
    let mut out = std::io::stdout().lock();
    let _ = out.write_all(line.as_bytes());
    let _ = out.flush();
}

pub fn problem(what: &str, why: impl std::fmt::Display) {
    say(json!({"on": "problem", "what": what, "why": why.to_string()}));
}

pub fn wide(text: &str) -> Vec<u16> {
    text.encode_utf16().chain([0]).collect()
}

pub fn text<'a>(command: &'a Value, key: &str) -> &'a str {
    command.get(key).and_then(Value::as_str).unwrap_or("")
}

pub fn yes(command: &Value, key: &str) -> bool {
    command.get(key).and_then(Value::as_bool).unwrap_or(false)
}

pub fn number(command: &Value, key: &str) -> f64 {
    command.get(key).and_then(Value::as_f64).unwrap_or(0.0)
}

/// Lower case and whole, as desk.py has them.
pub fn uuid(id: GUID) -> String {
    let n = id.to_u128();
    format!(
        "{:08x}-{:04x}-{:04x}-{:04x}-{:012x}",
        (n >> 96) as u32,
        (n >> 80) as u16,
        (n >> 64) as u16,
        (n >> 48) as u16,
        n & 0xffff_ffff_ffff
    )
}

pub fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

pub fn unhex(text: &str) -> Option<Vec<u8>> {
    if text.len() % 2 != 0 || !text.is_ascii() {
        return None;
    }
    (0..text.len()).step_by(2).map(|i| u8::from_str_radix(&text[i..i + 2], 16).ok()).collect()
}
