//! `handset-desk.exe files --root FOLDER --name NAME --from URL`: a phone's files as a Cloud Files
//! folder. Windows keeps placeholders in FOLDER and asks for what a person opens; it comes from
//! Handset's WebDAV server at URL (handset/phonedav.py), and what's changed here goes back to it.
//!
//! The first line of standard input is the server's "name:password".
//! Standard output says how it went, a line of JSON each: {"event":"ready"}, "error" (why),
//! "kept" (path, why: a file left here because it never reached the phone) and "problem". When
//! standard input closes, the folder is taken away.

#![allow(unsafe_op_in_unsafe_fn)] // (the callbacks are unsafe from end to end)

use std::collections::{HashMap, HashSet};
use std::ffi::{c_void, OsStr};
use std::fs::{self, File, Metadata, OpenOptions};
use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::TcpStream;
use std::os::windows::ffi::OsStrExt;
use std::os::windows::fs::{MetadataExt, OpenOptionsExt};
use std::os::windows::io::AsRawHandle;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Mutex, OnceLock};
use std::thread;
use std::time::{Duration, Instant};

use windows::core::{GUID, PCWSTR};
use windows::Win32::Foundation::{HANDLE, NTSTATUS};
use windows::Win32::Storage::CloudFilters::*;
use windows::Win32::Storage::FileSystem::{
    GetShortPathNameW, ReadDirectoryChangesW, FILE_BASIC_INFO, FILE_NOTIFY_CHANGE_DIR_NAME, FILE_NOTIFY_CHANGE_FILE_NAME,
    FILE_NOTIFY_CHANGE_LAST_WRITE, FILE_NOTIFY_CHANGE_SIZE,
};

const PROVIDER: GUID = GUID::from_u128(0x6d0a52c4_2f5b_4b53_9a83_5a2f3d0c7e11);
const CHUNK: usize = 1 << 20; // a multiple of 4 KB, as the platform wants all but a file's end
const SETTLE: Duration = Duration::from_millis(800); // a change is sent once it's been quiet this long
// A file deleted before its contents ever came waits this long before it leaves the phone.
const DOOMED_FOR: Duration = Duration::from_secs(3);
const SWEPT_EVERY: Duration = Duration::from_secs(8); // folders looked in are listed again

const SUCCESS: NTSTATUS = NTSTATUS(0);
const FAILED: NTSTATUS = NTSTATUS(0xC0000001u32 as i32);
const DENIED: NTSTATUS = NTSTATUS(0xC0000022u32 as i32);

const ATTR_DIRECTORY: u32 = 0x10;
const ATTR_NORMAL: u32 = 0x80;
const ATTR_OFFLINE: u32 = 0x1000;
const ATTR_RECALL: u32 = 0x0040_0000; // its contents aren't here

fn say(fields: &[(&str, &str)]) {
    let mut line = String::from("{");
    for (i, (name, value)) in fields.iter().enumerate() {
        if i > 0 {
            line.push(',');
        }
        line.push_str(&format!("\"{name}\":\""));
        for c in value.chars() {
            match c {
                '"' => line.push_str("\\\""),
                '\\' => line.push_str("\\\\"),
                c if (c as u32) < 32 => line.push_str(&format!("\\u{:04x}", c as u32)),
                c => line.push(c),
            }
        }
        line.push('"');
    }
    line.push('}');
    let out = io::stdout();
    let mut out = out.lock();
    let _ = writeln!(out, "{line}");
    let _ = out.flush();
}

fn debug(what: std::fmt::Arguments) {
    if std::env::var_os("HANDSET_DEBUG").is_some() {
        eprintln!("cloud: {what}");
    }
}

// ---- The server ---------------------------------------------------------------------------------

/// A name as the server writes it in a path (percent-encoded).
fn encode(name: &str) -> String {
    let mut out = String::new();
    for &b in name.as_bytes() {
        if b.is_ascii_alphanumeric() || b"-._~".contains(&b) {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

fn base64(bytes: &[u8]) -> String {
    const LETTERS: &[u8] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::new();
    for piece in bytes.chunks(3) {
        let n = piece.iter().enumerate().fold(0u32, |n, (i, &b)| n | u32::from(b) << (16 - 8 * i));
        for i in 0..4 {
            out.push(if i <= piece.len() { LETTERS[(n >> (18 - 6 * i)) as usize & 63] as char } else { '=' });
        }
    }
    out
}

fn decode(text: &str) -> String {
    let bytes = text.as_bytes();
    let mut out = Vec::new();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            if let Ok(b) = u8::from_str_radix(&text[i + 1..i + 3], 16) {
                out.push(b);
                i += 3;
                continue;
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

#[derive(Clone)]
struct Item {
    segment: String, // the phone's name, encoded
    folder: bool,
    size: u64,
    modified: i64,
}

struct Reply {
    status: u16,
    headers: HashMap<String, String>,
    body: BufReader<TcpStream>,
    length: u64,
}

impl Reply {
    fn text(&mut self) -> io::Result<String> {
        let mut text = Vec::new();
        (&mut self.body).take(self.length).read_to_end(&mut text)?;
        Ok(String::from_utf8_lossy(&text).into_owned())
    }
}

struct Dav {
    host: String, // 127.0.0.1:port
    base: String, // /secret
    authorization: String,
}

impl Dav {
    fn new(url: &str, password: &str) -> Option<Dav> {
        let rest = url.strip_prefix("http://")?;
        let (host, path) = rest.split_once('/')?;
        let authorization = format!("Basic {}", base64(password.as_bytes()));
        Some(Dav { host: host.into(), base: format!("/{}", path.trim_end_matches('/')), authorization })
    }

    fn path(&self, remote: &[String]) -> String {
        let mut path = self.base.clone();
        for segment in remote {
            path.push('/');
            path.push_str(segment);
        }
        if remote.is_empty() {
            path.push('/');
        }
        path
    }

    fn request(&self, method: &str, remote: &[String], headers: &[(&str, String)], body: Option<(&mut dyn Read, u64)>) -> io::Result<Reply> {
        let stream = TcpStream::connect(&self.host)?;
        stream.set_read_timeout(Some(Duration::from_secs(900)))?;
        stream.set_write_timeout(Some(Duration::from_secs(120)))?;
        let mut out = stream.try_clone()?;
        let mut head = format!("{method} {} HTTP/1.1\r\nHost: {}\r\nConnection: close\r\n", self.path(remote), self.host);
        head.push_str(&format!("Authorization: {}\r\n", self.authorization));
        for (name, value) in headers {
            head.push_str(&format!("{name}: {value}\r\n"));
        }
        let length = body.as_ref().map(|b| b.1).unwrap_or(0);
        head.push_str(&format!("Content-Length: {length}\r\n\r\n"));
        out.write_all(head.as_bytes())?;
        if let Some((source, length)) = body {
            let sent = io::copy(&mut source.take(length), &mut out);
            // A refusal may come before all of it has gone: the answer says why.
            if let Ok(sent) = sent {
                if sent != length {
                    return Err(io::Error::other("the file got shorter while it was being sent"));
                }
            }
        }
        let mut body = BufReader::with_capacity(1 << 16, stream);
        let mut line = String::new();
        body.read_line(&mut line)?;
        let status = line.split(' ').nth(1).and_then(|s| s.parse().ok()).ok_or_else(|| io::Error::other("no answer"))?;
        let mut answered = HashMap::new();
        loop {
            line.clear();
            if body.read_line(&mut line)? == 0 || line == "\r\n" {
                break;
            }
            if let Some((name, value)) = line.split_once(':') {
                answered.insert(name.to_ascii_lowercase(), value.trim().to_string());
            }
        }
        let length = answered.get("content-length").and_then(|v| v.parse().ok()).unwrap_or(0);
        Ok(Reply { status, headers: answered, body, length })
    }

    fn status(&self, method: &str, remote: &[String], headers: &[(&str, String)]) -> u16 {
        match self.request(method, remote, headers, None) {
            Ok(reply) => reply.status,
            Err(error) => {
                debug(format_args!("{method}: {error}"));
                0
            }
        }
    }

    /// A folder's entries (depth 1), or one thing itself (depth 0); Err is the status.
    fn find(&self, remote: &[String], depth: u8) -> Result<Vec<Item>, u16> {
        let mut reply = self.request("PROPFIND", remote, &[("Depth", depth.to_string())], None).map_err(|_| 0u16)?;
        if reply.status != 207 {
            return Err(reply.status);
        }
        let text = reply.text().map_err(|_| 0u16)?;
        fn between<'a>(text: &'a str, from: &str, to: &str) -> Option<&'a str> {
            let start = text.find(from)? + from.len();
            Some(&text[start..start + text[start..].find(to)?])
        }
        let mut items = Vec::new();
        for (at, part) in text.split("<D:response>").skip(1).enumerate() {
            if at == 0 && depth == 1 {
                continue; // the folder itself
            }
            let Some(href) = between(part, "<D:href>", "</D:href>") else { continue };
            let segment = href.trim_end_matches('/').rsplit('/').next().unwrap_or("").to_string();
            items.push(Item {
                segment,
                folder: part.contains("<D:collection/>"),
                size: between(part, "<D:getcontentlength>", "</D:getcontentlength>").and_then(|v| v.parse().ok()).unwrap_or(0),
                modified: between(part, "<H:modified>", "</H:modified>").and_then(|v| v.parse().ok()).unwrap_or(0),
            });
        }
        Ok(items)
    }
}

// ---- Names --------------------------------------------------------------------------------------

/// A phone's name as Windows takes one (as handset/system/windows.py's file_name).
fn windows_name(name: &str) -> String {
    let mut kept: String = name.chars().map(|c| if "<>:\"/\\|?*".contains(c) || (c as u32) < 32 { '_' } else { c }).collect();
    kept.truncate(kept.trim_end_matches(['.', ' ']).len());
    if kept.is_empty() {
        kept = "_".into();
    }
    let stem = kept.split('.').next().unwrap_or("").to_ascii_uppercase();
    let numbered = stem.len() == 4 && (stem.starts_with("COM") || stem.starts_with("LPT")) && stem.ends_with(|c: char| ('1'..='9').contains(&c));
    if numbered || ["CON", "PRN", "AUX", "NUL"].contains(&stem.as_str()) {
        kept.insert(0, '_');
    }
    while kept.encode_utf16().count() > 240 {
        // NTFS's limit on one name; the ending is kept
        let dot = kept.rfind('.').filter(|&d| d > 0 && kept.len() - d < 12).unwrap_or(kept.len());
        let cut = kept[..dot].char_indices().last().map(|(i, _)| i).unwrap_or(0);
        kept.replace_range(cut..dot, "");
    }
    kept
}

fn numbered(name: &str, note: &str) -> String {
    match name.rfind('.').filter(|&d| d > 0) {
        Some(dot) => format!("{} ({note}){}", &name[..dot], &name[dot..]),
        None => format!("{name} ({note})"),
    }
}

/// The folder's own files and what Windows leaves in every folder: not the phone's business.
fn skipped(name: &str) -> bool {
    name.starts_with("~$") || name.eq_ignore_ascii_case("desktop.ini") || name.eq_ignore_ascii_case("thumbs.db")
}

fn join(folder: &str, name: &str) -> String {
    if folder.is_empty() { name.to_string() } else { format!("{folder}\\{name}") }
}

fn parent(rel: &str) -> &str {
    rel.rfind('\\').map(|at| &rel[..at]).unwrap_or("")
}

fn last(rel: &str) -> &str {
    rel.rfind('\\').map(|at| &rel[at + 1..]).unwrap_or(rel)
}

// ---- The folder ---------------------------------------------------------------------------------

struct State {
    root: PathBuf,
    parts: Vec<String>, // the root's path as callbacks give one: without its drive, lower case
    short: Vec<String>, // and with its short names (RUNNER~1), which some give as the path was typed
    drive: String,
    dav: Dav,
    // The names that differ here from the phone's (lower-case path here → the phone's, encoded).
    names: Mutex<HashMap<String, String>>,
    looked: Mutex<HashMap<String, Instant>>, // folders listed, and when last
    queue: Mutex<HashMap<String, Instant>>,  // changed here, to be sent when due
    cancelled: Mutex<HashSet<i64>>,
    going: Mutex<HashMap<String, Going>>, // by lower-case path: deleted here, not yet on the phone
    closing: AtomicBool,
    busy: Mutex<()>, // one sending or sweeping at a time
}

/// A file that's to leave the phone. Explorer, sending one to the Recycle Bin, marks it for
/// deletion, takes that back, and only then moves it, fetching it on the way: deleted on the phone
/// at the first word, one never opened would be lost altogether.
struct Going {
    rel: String,
    since: Instant,
    moving: bool, // the deletion was taken back: it goes once the file has left the folder
}

static STATE: OnceLock<State> = OnceLock::new();

fn state() -> &'static State {
    STATE.get().expect("set before connecting")
}

fn wide(text: impl AsRef<OsStr>) -> Vec<u16> {
    text.as_ref().encode_wide().chain([0]).collect()
}

fn handle(file: &File) -> HANDLE {
    HANDLE(file.as_raw_handle() as _)
}

fn filetime(seconds: i64) -> i64 {
    (seconds.max(0) + 11_644_473_600) * 10_000_000
}

impl State {
    fn full(&self, rel: &str) -> PathBuf {
        if rel.is_empty() { self.root.clone() } else { self.root.join(rel) }
    }

    fn remote(&self, rel: &str) -> Vec<String> {
        let names = self.names.lock().unwrap();
        let mut here = String::new();
        let mut remote = Vec::new();
        for part in rel.split('\\').filter(|p| !p.is_empty()) {
            here = join(&here, &part.to_lowercase());
            remote.push(names.get(&here).cloned().unwrap_or_else(|| encode(part)));
        }
        remote
    }

    fn name(&self, rel: &str, segment: &str) {
        let mut names = self.names.lock().unwrap();
        if segment == encode(last(rel)) {
            names.remove(&rel.to_lowercase());
        } else {
            names.insert(rel.to_lowercase(), segment.to_string());
        }
    }

    /// A folder's entries with the names they have here.
    fn list(&self, rel: &str) -> Result<Vec<(String, Item)>, u16> {
        let mut items = self.dav.find(&self.remote(rel), 1)?;
        items.retain(|i| {
            let name = decode(&i.segment);
            name != ".metadata_never_index" && !name.is_empty()
        });
        items.sort_by(|a, b| a.segment.cmp(&b.segment));
        let mut taken = HashSet::new();
        let mut named = Vec::new();
        for item in items {
            let wanted = windows_name(&decode(&item.segment));
            let mut name = wanted.clone();
            let mut n = 2;
            while !taken.insert(name.to_lowercase()) {
                name = numbered(&wanted, &n.to_string()); // "a.txt" and "A.txt" are one name here
                n += 1;
            }
            self.name(&join(rel, &name), &item.segment);
            named.push((name, item));
        }
        Ok(named)
    }

    fn later(&self, rel: &str, delay: Duration) {
        self.queue.lock().unwrap().insert(rel.to_string(), Instant::now() + delay);
    }

    /// Where a path a callback gives is under the root; None when it's elsewhere.
    fn relative(&self, drive: &str, path: &str) -> Option<String> {
        if !drive.eq_ignore_ascii_case(&self.drive) {
            return None;
        }
        let parts: Vec<&str> = path.split('\\').filter(|p| !p.is_empty()).collect();
        let under = parts.len() >= self.parts.len()
            && parts.iter().take(self.parts.len()).enumerate().all(|(i, part)| {
                let part = part.to_lowercase();
                part == self.parts[i] || self.short.get(i) == Some(&part)
            });
        if !under {
            return None;
        }
        Some(parts[self.parts.len()..].join("\\"))
    }

    /// Everything kept of a path follows it to its new one.
    fn moved(&self, old: &str, new: &str) {
        let (old_lower, new_lower) = (old.to_lowercase(), new.to_lowercase());
        let under = format!("{old_lower}\\");
        {
            let mut names = self.names.lock().unwrap();
            let gone: Vec<String> = names.keys().filter(|k| k.starts_with(&under)).cloned().collect();
            for key in gone {
                let segment = names.remove(&key).unwrap();
                names.insert(format!("{new_lower}\\{}", &key[under.len()..]), segment);
            }
            names.remove(&old_lower);
        }
        let mut looked = self.looked.lock().unwrap();
        let gone: Vec<String> = looked.keys().filter(|k| k.to_lowercase() == old_lower || k.to_lowercase().starts_with(&under)).cloned().collect();
        for key in gone {
            looked.remove(&key);
            looked.insert(format!("{new}{}", key.get(old.len()..).unwrap_or("")), Instant::now());
        }
    }
}

// ---- Placeholders -------------------------------------------------------------------------------

/// What a placeholder remembers: the phone's size and time, and the time it has here.
fn identity(size: u64, modified: i64, here: i64) -> Vec<u8> {
    format!("{size}\t{modified}\t{here}").into_bytes()
}

fn metadata_for(item: &Item) -> CF_FS_METADATA {
    let when = filetime(item.modified);
    CF_FS_METADATA {
        BasicInfo: FILE_BASIC_INFO {
            CreationTime: when,
            LastAccessTime: when,
            LastWriteTime: when,
            ChangeTime: when,
            FileAttributes: if item.folder { ATTR_DIRECTORY } else { ATTR_NORMAL },
        },
        FileSize: if item.folder { 0 } else { item.size as i64 },
    }
}

struct Made {
    name: Vec<u16>,
    id: Vec<u8>,
    item: Item,
}

fn made(name: &str, item: &Item) -> Made {
    Made { name: wide(name), id: identity(item.size, item.modified, filetime(item.modified)), item: item.clone() }
}

fn infos(made: &[Made]) -> Vec<CF_PLACEHOLDER_CREATE_INFO> {
    made.iter()
        .map(|m| CF_PLACEHOLDER_CREATE_INFO {
            RelativeFileName: PCWSTR(m.name.as_ptr()),
            FsMetadata: metadata_for(&m.item),
            FileIdentity: m.id.as_ptr() as *const c_void,
            FileIdentityLength: m.id.len() as u32,
            Flags: CF_PLACEHOLDER_CREATE_FLAG_MARK_IN_SYNC,
            ..Default::default()
        })
        .collect()
}

/// A placeholder's standing: whether it's in sync, and what it remembers. None: a plain file.
fn standing(path: &Path) -> Option<(bool, Vec<u8>)> {
    // Attributes only, and the reparse point itself: nothing's fetched by looking.
    let file = OpenOptions::new().access_mode(0x80).share_mode(7).custom_flags(0x0220_0000).open(path).ok()?;
    let mut buffer = vec![0u64; 1024];
    unsafe {
        CfGetPlaceholderInfo(handle(&file), CF_PLACEHOLDER_INFO_STANDARD, buffer.as_mut_ptr() as *mut c_void, 8192, None).ok()?;
        let info = buffer.as_ptr() as *const CF_PLACEHOLDER_STANDARD_INFO;
        let length = (*info).FileIdentityLength as usize;
        let start = std::ptr::addr_of!((*info).FileIdentity) as *const u8;
        Some(((*info).InSyncState == CF_IN_SYNC_STATE_IN_SYNC, std::slice::from_raw_parts(start, length.min(4096)).to_vec()))
    }
}

fn dehydrated(meta: &Metadata) -> bool {
    meta.file_attributes() & (ATTR_RECALL | ATTR_OFFLINE) != 0
}

/// Whether a file here holds nothing the phone doesn't: safe to remove.
fn sent(path: &Path, meta: &Metadata) -> bool {
    if meta.is_dir() {
        return false;
    }
    let Some((in_sync, id)) = standing(path) else { return false };
    if dehydrated(meta) {
        return true;
    }
    let text = String::from_utf8_lossy(&id);
    let fields: Vec<&str> = text.split('\t').collect();
    in_sync && fields.len() == 3 && fields[0] == meta.len().to_string() && fields[2] == meta.last_write_time().to_string()
}

fn writable(path: &Path, folder: bool) -> io::Result<File> {
    let mut options = OpenOptions::new();
    if folder {
        options.access_mode(0x1 | 0x2 | 0x80 | 0x100).custom_flags(0x0220_0000);
    } else {
        options.read(true).write(true).custom_flags(0x0020_0000);
    }
    options.share_mode(7).open(path)
}

/// A file or folder here marked as the phone has it.
fn settled(path: &Path, id: &[u8]) -> windows::core::Result<()> {
    let folder = path.is_dir();
    let is_placeholder = standing(path).is_some();
    let file = writable(path, folder).map_err(|e| windows::core::Error::from(e))?;
    unsafe {
        if is_placeholder {
            CfUpdatePlaceholder(handle(&file), None, Some(id.as_ptr() as *const c_void), id.len() as u32, None, CF_UPDATE_FLAG_MARK_IN_SYNC, None, None)
        } else {
            CfConvertToPlaceholder(handle(&file), Some(id.as_ptr() as *const c_void), id.len() as u32, CF_CONVERT_FLAG_MARK_IN_SYNC, None, None)
        }
    }
}

/// Removes what's here and the phone has: a file, or a folder of nothing but such.
fn remove_sent(path: &Path) -> bool {
    let Ok(meta) = fs::symlink_metadata(path) else { return true };
    if meta.is_dir() {
        let mut empty = true;
        for entry in fs::read_dir(path).into_iter().flatten().flatten() {
            empty &= remove_sent(&entry.path());
        }
        empty && fs::remove_dir(path).is_ok()
    } else {
        sent(path, &meta) && fs::remove_file(path).is_ok()
    }
}

// ---- What Windows asks --------------------------------------------------------------------------

unsafe fn text(value: PCWSTR) -> String {
    if value.is_null() { String::new() } else { String::from_utf16_lossy(value.as_wide()) }
}

unsafe fn asked(info: &CF_CALLBACK_INFO) -> Option<String> {
    state().relative(&text(info.VolumeDosName), &text(info.NormalizedPath))
}

unsafe fn ours(info: &CF_CALLBACK_INFO) -> bool {
    !info.ProcessInfo.is_null() && (*info.ProcessInfo).ProcessId == std::process::id()
}

unsafe fn operation(info: &CF_CALLBACK_INFO, kind: CF_OPERATION_TYPE) -> CF_OPERATION_INFO {
    CF_OPERATION_INFO {
        StructSize: std::mem::size_of::<CF_OPERATION_INFO>() as u32,
        Type: kind,
        ConnectionKey: info.ConnectionKey,
        TransferKey: info.TransferKey,
        RequestKey: info.RequestKey,
        ..Default::default()
    }
}

unsafe fn execute(info: &CF_CALLBACK_INFO, kind: CF_OPERATION_TYPE, size: usize, parameters: CF_OPERATION_PARAMETERS_0) -> bool {
    let operation = operation(info, kind);
    let mut all = CF_OPERATION_PARAMETERS { ParamSize: (8 + size) as u32, Anonymous: parameters };
    match CfExecute(&operation, &mut all) {
        Ok(()) => true,
        Err(error) => {
            debug(format_args!("CfExecute {}: {error}", kind.0));
            false
        }
    }
}

unsafe fn transfer(info: &CF_CALLBACK_INFO, status: NTSTATUS, placeholders: &mut [CF_PLACEHOLDER_CREATE_INFO]) {
    let count = placeholders.len() as u32;
    execute(
        info,
        CF_OPERATION_TYPE_TRANSFER_PLACEHOLDERS,
        std::mem::size_of::<CF_OPERATION_PARAMETERS_0_4>(),
        CF_OPERATION_PARAMETERS_0 {
            TransferPlaceholders: CF_OPERATION_PARAMETERS_0_4 {
                // The folder is whole once listed: left "partly there", Windows refuses to make
                // or rename anything in it. It's kept fresh by sweep().
                Flags: if status == SUCCESS {
                    CF_OPERATION_TRANSFER_PLACEHOLDERS_FLAG_DISABLE_ON_DEMAND_POPULATION
                } else {
                    CF_OPERATION_TRANSFER_PLACEHOLDERS_FLAG_NONE
                },
                CompletionStatus: status,
                PlaceholderTotalCount: count as i64,
                PlaceholderArray: if count == 0 { std::ptr::null_mut() } else { placeholders.as_mut_ptr() },
                PlaceholderCount: count,
                ..Default::default()
            },
        },
    );
}

/// A folder is looked in.
unsafe extern "system" fn fetch_placeholders(info: *const CF_CALLBACK_INFO, _: *const CF_CALLBACK_PARAMETERS) {
    let info = &*info;
    let state = state();
    let Some(rel) = asked(info) else {
        debug(format_args!("asked of a path not under the folder: {:?}", text(info.NormalizedPath)));
        return transfer(info, FAILED, &mut []);
    };
    if state.closing.load(Ordering::SeqCst) {
        return transfer(info, SUCCESS, &mut []);
    }
    debug(format_args!("listing {rel:?}"));
    match state.list(&rel) {
        Ok(items) => {
            let here = state.full(&rel);
            // (Asking after one name doesn't list the folder, which would ask here again.)
            let new: Vec<Made> = items.iter().filter(|(name, _)| fs::symlink_metadata(here.join(name)).is_err()).map(|(n, i)| made(n, i)).collect();
            transfer(info, SUCCESS, &mut infos(&new));
            state.looked.lock().unwrap().insert(rel, Instant::now());
        }
        Err(404) => transfer(info, SUCCESS, &mut []),
        Err(status) => {
            say(&[("event", "problem"), ("what", "list"), ("why", &format!("the phone didn't list a folder ({status})"))]);
            transfer(info, FAILED, &mut [])
        }
    }
}

/// A file's contents are wanted.
unsafe extern "system" fn fetch_data(info: *const CF_CALLBACK_INFO, parameters: *const CF_CALLBACK_PARAMETERS) {
    let info = &*info;
    let wanted = (*parameters).Anonymous.FetchData;
    let (start, length) = (wanted.RequiredFileOffset, wanted.RequiredLength);
    let state = state();
    state.cancelled.lock().unwrap().remove(&info.TransferKey);
    let rel = asked(info).unwrap_or_default();
    let mut done: i64 = 0;
    let send = |status: NTSTATUS, buffer: *const u8, offset: i64, length: i64| {
        execute(
            info,
            CF_OPERATION_TYPE_TRANSFER_DATA,
            std::mem::size_of::<CF_OPERATION_PARAMETERS_0_0>(),
            CF_OPERATION_PARAMETERS_0 {
                TransferData: CF_OPERATION_PARAMETERS_0_0 {
                    CompletionStatus: status,
                    Buffer: buffer as *const c_void,
                    Offset: offset,
                    Length: length,
                    ..Default::default()
                },
            },
        )
    };
    let result: Result<(), String> = (|| {
        let range = format!("bytes={start}-{}", start + length - 1);
        let mut reply = state.dav.request("GET", &state.remote(&rel), &[("Range", range)], None).map_err(|e| e.to_string())?;
        let whole = match reply.status {
            206 => reply.headers.get("content-range").and_then(|r| r.rsplit('/').next()).and_then(|n| n.parse::<i64>().ok()),
            200 if start == 0 => Some(reply.length as i64),
            _ => None,
        };
        if whole != Some(info.FileSize) {
            return Err(format!("it changed on the phone, or didn't come ({})", reply.status));
        }
        let mut buffer = vec![0u8; CHUNK];
        while done < length {
            if state.cancelled.lock().unwrap().contains(&info.TransferKey) {
                return Ok(());
            }
            let size = CHUNK.min((length - done) as usize);
            reply.body.read_exact(&mut buffer[..size]).map_err(|e| e.to_string())?;
            if !send(SUCCESS, buffer.as_ptr(), start + done, size as i64) {
                return Ok(()); // whoever asked has stopped waiting
            }
            done += size as i64;
            let _ = CfReportProviderProgress(info.ConnectionKey, info.TransferKey, info.FileSize, start + done);
        }
        Ok(())
    })();
    if let Err(why) = result {
        send(FAILED, std::ptr::null(), start + done, length - done);
        say(&[("event", "problem"), ("what", "read"), ("why", &why)]);
        state.looked.lock().unwrap().insert(parent(&rel).to_string(), Instant::now() - SWEPT_EVERY);
    }
}

unsafe extern "system" fn cancel_fetch(info: *const CF_CALLBACK_INFO, _: *const CF_CALLBACK_PARAMETERS) {
    state().cancelled.lock().unwrap().insert((*info).TransferKey);
}

unsafe fn answer_delete(info: &CF_CALLBACK_INFO, status: NTSTATUS) {
    execute(
        info,
        CF_OPERATION_TYPE_ACK_DELETE,
        std::mem::size_of::<CF_OPERATION_PARAMETERS_0_7>(),
        CF_OPERATION_PARAMETERS_0 { AckDelete: CF_OPERATION_PARAMETERS_0_7 { CompletionStatus: status, ..Default::default() } },
    );
}

unsafe fn answer_rename(info: &CF_CALLBACK_INFO, status: NTSTATUS) {
    execute(
        info,
        CF_OPERATION_TYPE_ACK_RENAME,
        std::mem::size_of::<CF_OPERATION_PARAMETERS_0_6>(),
        CF_OPERATION_PARAMETERS_0 { AckRename: CF_OPERATION_PARAMETERS_0_6 { CompletionStatus: status, ..Default::default() } },
    );
}

fn delete_there(rel: &str) -> bool {
    let status = state().dav.status("DELETE", &state().remote(rel), &[]);
    debug(format_args!("delete {rel:?}: {status}"));
    let gone = matches!(status, 200 | 204 | 404);
    if !gone {
        say(&[("event", "problem"), ("what", "delete"), ("why", &format!("the phone didn't delete {rel} ({status})"))]);
    }
    gone
}

unsafe extern "system" fn notify_delete(info: *const CF_CALLBACK_INFO, parameters: *const CF_CALLBACK_PARAMETERS) {
    let info = &*info;
    // Our own removing is of what's gone from the phone, or what's being put away.
    if ours(info) {
        return answer_delete(info, SUCCESS);
    }
    let state = state();
    let Some(rel) = asked(info).filter(|rel| !rel.is_empty()) else { return answer_delete(info, SUCCESS) };
    let key = rel.to_lowercase();
    if (*parameters).Anonymous.Delete.Flags.0 & CF_CALLBACK_DELETE_FLAG_IS_UNDELETE.0 != 0 {
        if let Some(going) = state.going.lock().unwrap().get_mut(&key) {
            (going.moving, going.since) = (true, Instant::now());
        }
        return answer_delete(info, SUCCESS);
    }
    // All here (or a folder): the phone is asked now, and can refuse. Not here yet: see Going.
    if fs::symlink_metadata(state.full(&rel)).map(|m| !m.is_dir() && dehydrated(&m)).unwrap_or(false) {
        state.going.lock().unwrap().insert(key, Going { rel, since: Instant::now(), moving: false });
        return answer_delete(info, SUCCESS);
    }
    answer_delete(info, if delete_there(&rel) { SUCCESS } else { DENIED });
}

/// The files waiting to leave the phone that now can (`all`: the folder's being put away).
fn let_go(all: bool) {
    let state = state();
    let mut ready = Vec::new();
    state.going.lock().unwrap().retain(|_, going| {
        let there = fs::symlink_metadata(state.full(&going.rel)).is_ok();
        if !there && (all || going.since.elapsed() >= DOOMED_FOR) {
            ready.push(going.rel.clone());
            return false;
        }
        // Still here long after: whatever was to take it didn't, and the phone keeps it.
        going.since.elapsed() < Duration::from_secs(if going.moving { 3600 } else { 60 })
    });
    for rel in ready {
        delete_there(&rel);
        state.looked.lock().unwrap().insert(parent(&rel).to_string(), Instant::now() - SWEPT_EVERY);
    }
}

/// Whether everything under a path is on this computer, not only its name.
fn all_here(path: &Path) -> bool {
    let Ok(meta) = fs::symlink_metadata(path) else { return false };
    if meta.is_dir() {
        let looked = state().relative_of(path).map(|rel| state().looked.lock().unwrap().contains_key(&rel)).unwrap_or(false);
        looked && fs::read_dir(path).map(|d| d.flatten().all(|e| all_here(&e.path()))).unwrap_or(false)
    } else {
        !dehydrated(&meta)
    }
}

impl State {
    fn relative_of(&self, path: &Path) -> Option<String> {
        path.strip_prefix(&self.root).ok().map(|p| p.to_string_lossy().into_owned())
    }
}

unsafe extern "system" fn notify_rename(info: *const CF_CALLBACK_INFO, parameters: *const CF_CALLBACK_PARAMETERS) {
    let info = &*info;
    let state = state();
    let wanted = (*parameters).Anonymous.Rename;
    let source = asked(info);
    let target = state.relative(&text(info.VolumeDosName), &text(wanted.TargetPath));
    let folder = wanted.Flags.0 & CF_CALLBACK_RENAME_FLAG_IS_DIRECTORY.0 != 0;
    debug(format_args!("rename {source:?} to {target:?}, ours: {}", ours(info)));
    let ok = match (&source, &target) {
        _ if ours(info) => true,
        (Some(old), Some(new)) if !old.is_empty() => {
            let from = state.remote(old);
            let mut to = state.remote(parent(new));
            // Moved and not renamed: the phone's own name goes with it.
            to.push(if last(old) == last(new) { from.last().cloned().unwrap_or_default() } else { encode(last(new)) });
            let destination = format!("http://{}{}", state.dav.host, state.dav.path(&to));
            let status = state.dav.status("MOVE", &from, &[("Destination", destination), ("Overwrite", "T".into())]);
            // 404: made here and not sent yet; it goes under its new name.
            let ok = matches!(status, 201 | 204 | 404);
            if ok {
                state.moved(old, new);
                state.name(new, to.last().unwrap());
                if status == 404 {
                    state.later(new, SETTLE);
                }
            } else {
                say(&[("event", "problem"), ("what", "rename"), ("why", &format!("the phone didn't rename {old} ({status})"))]);
            }
            ok
        }
        // Moved out of the folder (to the Recycle Bin, or anywhere else): off the phone only if all
        // of it is here to be moved. Otherwise the phone keeps it.
        (Some(old), None) if !old.is_empty() => {
            let path = state.full(old);
            if (folder && !all_here(&path)) || (!folder && !fs::symlink_metadata(&path).map(|m| !dehydrated(&m)).unwrap_or(false)) {
                debug(format_args!("moved out before it was all here: the phone keeps it"));
                true
            } else {
                state.going.lock().unwrap().remove(&old.to_lowercase());
                delete_there(old)
            }
        }
        _ => true, // moved in: the watcher sends it
    };
    answer_rename(info, if ok { SUCCESS } else { DENIED });
}

// ---- Sending what's changed here ----------------------------------------------------------------

/// A new or changed file or folder, onto the phone. False: try again later.
fn send(rel: &str, leftover: bool) -> bool {
    let state = state();
    let path = state.full(rel);
    let Ok(meta) = fs::symlink_metadata(&path) else { return true };
    if rel.is_empty() || skipped(last(rel)) {
        return true;
    }
    state.going.lock().unwrap().remove(&rel.to_lowercase()); // made again under a name that was going
    let held = standing(&path);
    if meta.is_dir() {
        if held.is_none() {
            let status = state.dav.status("MKCOL", &state.remote(rel), &[]);
            debug(format_args!("make {rel:?}: {status}"));
            if !matches!(status, 201 | 405) {
                return false;
            }
            if let Err(error) = settled(&path, &identity(0, 0, 0)) {
                debug(format_args!("convert folder {rel:?}: {error}"));
            }
            state.looked.lock().unwrap().insert(rel.to_string(), Instant::now());
            for entry in fs::read_dir(&path).into_iter().flatten().flatten() {
                state.later(&join(rel, &entry.file_name().to_string_lossy()), Duration::ZERO);
            }
        } else if held.map(|h| !h.0).unwrap_or(false) {
            if let Ok(file) = writable(&path, true) {
                unsafe {
                    let _ = CfSetInSyncState(handle(&file), CF_IN_SYNC_STATE_IN_SYNC, CF_SET_IN_SYNC_FLAG_NONE, None);
                }
            }
        }
        return true;
    }
    if dehydrated(&meta) || sent(&path, &meta) {
        return true;
    }
    if held.as_ref().map(|h| h.0).unwrap_or(false) {
        return true; // in sync: only its attributes changed
    }
    // Still being written (someone holds it for writing): later.
    if OpenOptions::new().read(true).share_mode(1 | 4).open(&path).is_err() {
        return false;
    }
    let mut remote = state.remote(rel);
    // Left from a run that stopped: the phone's own of that name isn't written over.
    if leftover && held.is_none() && state.dav.find(&remote, 0).is_ok() {
        let other = numbered(last(rel), "from this computer");
        remote.pop();
        remote.push(encode(&other));
        state.name(rel, &encode(&other));
    }
    let Ok(mut file) = OpenOptions::new().read(true).share_mode(7).open(&path) else { return false };
    let status = match state.dav.request("PUT", &remote, &[], Some((&mut file, meta.len()))) {
        Ok(reply) => reply.status,
        Err(error) => {
            debug(format_args!("send {rel:?}: {error}"));
            0
        }
    };
    drop(file);
    debug(format_args!("send {rel:?} ({} bytes): {status}", meta.len()));
    if status == 409 {
        state.later(parent(rel), Duration::ZERO);
    }
    if !matches!(status, 200 | 201 | 204) {
        say(&[("event", "problem"), ("what", "send"), ("why", &format!("{rel} hasn't reached the phone ({status})"))]);
        return false;
    }
    match fs::symlink_metadata(&path) {
        Ok(now) if now.len() == meta.len() && now.last_write_time() == meta.last_write_time() => {}
        _ => return false, // changed while it went
    }
    let there = state.dav.find(&remote, 0).ok().and_then(|i| i.first().cloned());
    let modified = there.map(|i| i.modified).unwrap_or(0);
    if let Err(error) = settled(&path, &identity(meta.len(), modified, meta.last_write_time() as i64)) {
        debug(format_args!("mark {rel:?}: {error}"));
    }
    true
}

/// What's due of what changed here.
fn send_due(now: Instant) {
    let state = state();
    let mut due: Vec<String> = {
        let mut queue = state.queue.lock().unwrap();
        let due: Vec<String> = queue.iter().filter(|(_, when)| **when <= now).map(|(rel, _)| rel.clone()).collect();
        for rel in &due {
            queue.remove(rel);
        }
        due
    };
    due.sort_by_key(|rel| rel.matches('\\').count()); // folders before what's in them
    for rel in due {
        let _one = state.busy.lock().unwrap();
        if !send(&rel, false) {
            state.later(&rel, Duration::from_secs(5));
        }
    }
}

/// A folder looked at, made to match the phone again.
fn sweep(rel: &str) {
    let state = state();
    let dir = state.full(rel);
    if !dir.is_dir() {
        state.looked.lock().unwrap().remove(rel);
        return;
    }
    // Read here first: what's sent while the phone lists isn't taken for gone.
    let here: HashMap<String, String> = fs::read_dir(&dir)
        .into_iter()
        .flatten()
        .flatten()
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .map(|name| (name.to_lowercase(), name))
        .collect();
    let Ok(items) = state.list(rel) else { return };
    let base = wide(&dir);
    let mut there = HashSet::new();
    for (name, item) in &items {
        there.insert(name.to_lowercase());
        let path = dir.join(name);
        let waiting = state.queue.lock().unwrap().contains_key(&join(rel, name))
            || state.going.lock().unwrap().contains_key(&join(rel, name).to_lowercase());
        match here.get(&name.to_lowercase()) {
            None if !waiting && fs::symlink_metadata(&path).is_err() => {
                let one = [made(name, item)];
                if let Err(error) = unsafe { CfCreatePlaceholders(PCWSTR(base.as_ptr()), &mut infos(&one), CF_CREATE_FLAG_NONE, None) } {
                    debug(format_args!("new {name:?}: {error}"));
                }
            }
            Some(_) if !item.folder && !waiting => {
                let Ok(meta) = fs::symlink_metadata(&path) else { continue };
                let Some((true, id)) = standing(&path) else { continue };
                let text = String::from_utf8_lossy(&id).into_owned();
                let known: Vec<&str> = text.split('\t').collect();
                let same = known.len() == 3 && known[0] == item.size.to_string() && known[1] == item.modified.to_string();
                if meta.is_dir() || same || !sent(&path, &meta) {
                    continue;
                }
                debug(format_args!("changed on the phone: {name:?}"));
                let metadata = metadata_for(item);
                let id = identity(item.size, item.modified, filetime(item.modified));
                if let Ok(file) = writable(&path, false) {
                    let flags = CF_UPDATE_FLAGS(CF_UPDATE_FLAG_MARK_IN_SYNC.0 | CF_UPDATE_FLAG_DEHYDRATE.0);
                    if let Err(error) = unsafe {
                        CfUpdatePlaceholder(handle(&file), Some(&metadata), Some(id.as_ptr() as *const c_void), id.len() as u32, None, flags, None, None)
                    } {
                        debug(format_args!("update {name:?}: {error}"));
                    }
                }
            }
            _ => {}
        }
    }
    for (lower, name) in &here {
        if there.contains(lower) || skipped(name) || state.queue.lock().unwrap().contains_key(&join(rel, name)) {
            continue;
        }
        let path = dir.join(name);
        if standing(&path).is_some() {
            if remove_sent(&path) {
                debug(format_args!("gone from the phone: {name:?}"));
            }
        } else {
            state.later(&join(rel, name), SETTLE); // never sent
        }
    }
}

fn work() {
    let state = state();
    while !state.closing.load(Ordering::SeqCst) {
        send_due(Instant::now());
        let_go(false);
        let next = {
            let looked = state.looked.lock().unwrap();
            looked.iter().filter(|(_, at)| at.elapsed() >= SWEPT_EVERY).min_by_key(|(_, at)| **at).map(|(rel, _)| rel.clone())
        };
        if let Some(rel) = next {
            let _one = state.busy.lock().unwrap();
            if let Some(at) = state.looked.lock().unwrap().get_mut(&rel) {
                *at = Instant::now();
            }
            sweep(&rel);
        }
        thread::sleep(Duration::from_millis(200));
    }
}

fn everything(dir: &Path, found: &mut Vec<PathBuf>) {
    for entry in fs::read_dir(dir).into_iter().flatten().flatten() {
        let path = entry.path();
        found.push(path.clone());
        if entry.file_type().map(|t| t.is_dir()).unwrap_or(false) {
            everything(&path, found);
        }
    }
}

fn watch() {
    let state = state();
    let Ok(root) = OpenOptions::new().access_mode(1).share_mode(7).custom_flags(0x0200_0000).open(&state.root) else {
        return say(&[("event", "problem"), ("what", "watch"), ("why", "changes made here won't be seen")]);
    };
    let mut buffer = vec![0u32; 16 * 1024];
    loop {
        let mut got = 0u32;
        let filter = FILE_NOTIFY_CHANGE_FILE_NAME | FILE_NOTIFY_CHANGE_DIR_NAME | FILE_NOTIFY_CHANGE_SIZE | FILE_NOTIFY_CHANGE_LAST_WRITE;
        let read = unsafe {
            ReadDirectoryChangesW(handle(&root), buffer.as_mut_ptr() as *mut c_void, 64 * 1024, true, filter, Some(&mut got), None, None)
        };
        if read.is_err() || state.closing.load(Ordering::SeqCst) {
            return;
        }
        if got == 0 {
            // Too much at once to be told: everything's looked over.
            let mut all = Vec::new();
            everything(&state.root, &mut all);
            for path in all {
                if let Some(rel) = state.relative_of(&path) {
                    state.later(&rel, SETTLE);
                }
            }
            continue;
        }
        let bytes = unsafe { std::slice::from_raw_parts(buffer.as_ptr() as *const u8, got as usize) };
        let word = |at: usize| u32::from_le_bytes(bytes[at..at + 4].try_into().unwrap());
        let mut at = 0;
        loop {
            let (next, action, length) = (word(at) as usize, word(at + 4), word(at + 8) as usize);
            let units: Vec<u16> = bytes[at + 12..at + 12 + length].chunks_exact(2).map(|c| u16::from_le_bytes([c[0], c[1]])).collect();
            if matches!(action, 1 | 3 | 5) {
                // added, changed, renamed to
                state.later(&String::from_utf16_lossy(&units), SETTLE);
            }
            if next == 0 {
                break;
            }
            at += next;
        }
    }
}

/// What a run that was killed left here: what the phone has goes, what never reached it is sent.
fn leftovers() {
    let state = state();
    let mut all = Vec::new();
    everything(&state.root, &mut all);
    if all.is_empty() {
        return;
    }
    for path in &all {
        if let (Ok(meta), Some(rel)) = (fs::symlink_metadata(path), state.relative_of(path)) {
            if !meta.is_dir() && !sent(path, &meta) && !send(&rel, true) {
                state.later(&rel, Duration::from_secs(5));
            }
        }
    }
    for entry in fs::read_dir(&state.root).into_iter().flatten().flatten() {
        remove_sent(&entry.path());
    }
}

/// The folder taken away: all that's the phone's goes, all that never reached it stays.
fn put_away() {
    let state = state();
    let until = Instant::now() + Duration::from_secs(15);
    while !state.queue.lock().unwrap().is_empty() && Instant::now() < until {
        send_due(Instant::now() + Duration::from_secs(3600));
        thread::sleep(Duration::from_millis(200));
    }
    let_go(true);
    state.closing.store(true, Ordering::SeqCst);
    let _one = state.busy.lock().unwrap();
    let mut all = Vec::new();
    everything(&state.root, &mut all);
    for path in all.iter().rev() {
        // what's in a folder before the folder
        let Ok(meta) = fs::symlink_metadata(path) else { continue };
        let name = path.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
        if meta.is_dir() {
            if fs::remove_dir(path).is_err() {
                debug(format_args!("folder kept: {name:?}"));
            }
        } else if sent(path, &meta) {
            if let Err(error) = fs::remove_file(path) {
                debug(format_args!("remove {name:?}: {error}"));
            }
        } else {
            if standing(path).is_some() {
                if let Ok(file) = writable(path, false) {
                    unsafe {
                        let _ = CfRevertPlaceholder(handle(&file), CF_REVERT_FLAG_NONE, None);
                    }
                }
            }
            say(&[("event", "kept"), ("path", &path.to_string_lossy()), ("why", "it never reached the phone")]);
        }
    }
}

// ---- The mode -----------------------------------------------------------------------------------

fn registration(root: &[u16], name: &str) -> windows::core::Result<()> {
    let provider = wide("Handset");
    let version = wide("1.0");
    let identity = name.as_bytes();
    let registration = CF_SYNC_REGISTRATION {
        StructSize: std::mem::size_of::<CF_SYNC_REGISTRATION>() as u32,
        ProviderName: PCWSTR(provider.as_ptr()),
        ProviderVersion: PCWSTR(version.as_ptr()),
        SyncRootIdentity: identity.as_ptr() as *const c_void,
        SyncRootIdentityLength: identity.len() as u32,
        ProviderId: PROVIDER,
        ..Default::default()
    };
    let mut policies = CF_SYNC_POLICIES { StructSize: std::mem::size_of::<CF_SYNC_POLICIES>() as u32, ..Default::default() };
    policies.Hydration.Primary = CF_HYDRATION_POLICY_PROGRESSIVE;
    policies.Population.Primary = CF_POPULATION_POLICY_PARTIAL;
    policies.InSync = CF_INSYNC_POLICY_TRACK_FILE_LAST_WRITE_TIME;
    let flags = CF_REGISTER_FLAGS(CF_REGISTER_FLAG_UPDATE.0 | CF_REGISTER_FLAG_MARK_IN_SYNC_ON_ROOT.0);
    unsafe { CfRegisterSyncRoot(PCWSTR(root.as_ptr()), &registration, &policies, flags) }
}

fn connect(root: &[u16]) -> windows::core::Result<CF_CONNECTION_KEY> {
    let table = [
        CF_CALLBACK_REGISTRATION { Type: CF_CALLBACK_TYPE_FETCH_PLACEHOLDERS, Callback: Some(fetch_placeholders) },
        CF_CALLBACK_REGISTRATION { Type: CF_CALLBACK_TYPE_FETCH_DATA, Callback: Some(fetch_data) },
        CF_CALLBACK_REGISTRATION { Type: CF_CALLBACK_TYPE_CANCEL_FETCH_DATA, Callback: Some(cancel_fetch) },
        CF_CALLBACK_REGISTRATION { Type: CF_CALLBACK_TYPE_NOTIFY_DELETE, Callback: Some(notify_delete) },
        CF_CALLBACK_REGISTRATION { Type: CF_CALLBACK_TYPE_NOTIFY_RENAME, Callback: Some(notify_rename) },
        CF_CALLBACK_REGISTRATION { Type: CF_CALLBACK_TYPE_NONE, Callback: None },
    ];
    let flags = CF_CONNECT_FLAGS(CF_CONNECT_FLAG_REQUIRE_PROCESS_INFO.0 | CF_CONNECT_FLAG_REQUIRE_FULL_FILE_PATH.0);
    unsafe { CfConnectSyncRoot(PCWSTR(root.as_ptr()), table.as_ptr(), None, flags) }
}

fn fail(why: &str) -> i32 {
    say(&[("event", "error"), ("why", why)]);
    1
}

pub fn run(args: &[String]) -> i32 {
    let given = |flag: &str| args.iter().position(|a| a == flag).and_then(|at| args.get(at + 1)).cloned();
    let (Some(root), Some(name), Some(url)) = (given("--root"), given("--name"), given("--from")) else {
        return fail("files needs --root, --name and --from");
    };
    // The server's name and password: the first line of input, so they're on no command line.
    let mut password = String::new();
    if io::stdin().read_line(&mut password).is_err() {
        return fail("no password was given");
    }
    let Some(dav) = Dav::new(&url, password.trim_end()) else { return fail("--from isn't an http address") };
    // The path as callbacks will give it: long names, no links.
    let root = match fs::create_dir_all(&root).and_then(|_| fs::canonicalize(&root)) {
        Ok(path) => PathBuf::from(path.to_string_lossy().trim_start_matches(r"\\?\").to_string()),
        Err(error) => return fail(&format!("the folder couldn't be made: {error}")),
    };
    let text = root.to_string_lossy().into_owned();
    let Some((drive, rest)) = text.split_once('\\') else { return fail("the folder isn't on a drive") };
    let parts = rest.split('\\').filter(|p| !p.is_empty()).map(str::to_lowercase).collect();
    let mut short = vec![0u16; 1024];
    let length = unsafe { GetShortPathNameW(PCWSTR(wide(&root).as_ptr()), Some(&mut short)) } as usize;
    let short = String::from_utf16_lossy(&short[..length.min(short.len())]);
    let short = short.split('\\').filter(|p| !p.is_empty()).skip(1).map(str::to_lowercase).collect();
    let ready = STATE.set(State {
        root: root.clone(),
        parts,
        short,
        drive: drive.to_string(),
        dav,
        names: Default::default(),
        looked: Default::default(),
        going: Default::default(),
        queue: Default::default(),
        cancelled: Default::default(),
        closing: AtomicBool::new(false),
        busy: Mutex::new(()),
    });
    if ready.is_err() {
        return fail("already running");
    }
    let wide_root = wide(&root);
    if let Err(error) = registration(&wide_root, &name) {
        return fail(&format!("Windows didn't take the folder: {error}"));
    }
    let key = match connect(&wide_root) {
        Ok(key) => key,
        Err(error) => {
            unsafe {
                let _ = CfUnregisterSyncRoot(PCWSTR(wide_root.as_ptr()));
            }
            return fail(&format!("Windows didn't connect the folder: {error}"));
        }
    };
    leftovers();
    thread::spawn(watch);
    thread::spawn(work);
    say(&[("event", "ready")]);
    // Until Handset says to stop, or is gone.
    let mut buffer = [0u8; 256];
    let mut input = io::stdin();
    while matches!(input.read(&mut buffer), Ok(n) if n > 0) {}
    put_away();
    unsafe {
        if let Err(error) = CfDisconnectSyncRoot(key) {
            debug(format_args!("disconnect: {error}"));
        }
        if let Err(error) = CfUnregisterSyncRoot(PCWSTR(wide_root.as_ptr())) {
            say(&[("event", "problem"), ("what", "unregister"), ("why", &error.to_string())]);
        }
    }
    0
}
