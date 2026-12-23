//! The desktop itself: one hidden window on the main thread, which the tray's icon and the phones'
//! media controls need, and a queue of what Handset asks, filled from standard input. What can take
//! long (Bluetooth, the computer's players) has a thread of its own.

use std::cell::RefCell;
use std::collections::VecDeque;
use std::io::BufRead;
use std::sync::Mutex;
use std::sync::atomic::{AtomicU32, Ordering};

use serde_json::{Value, json};
use windows::Win32::Foundation::{HWND, LPARAM, LRESULT, WPARAM};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::System::WinRT::{RO_INIT_MULTITHREADED, RoInitialize};
use windows::Win32::UI::Shell::SetCurrentProcessExplicitAppUserModelID;
use windows::Win32::UI::WindowsAndMessaging::*;
use windows::core::{PCWSTR, w};

use crate::common::{self, say};
use crate::{beacon, gatt, note, players, playing, shell, sound, tray};

const ASKED: u32 = WM_APP;
pub const TRAY: u32 = WM_APP + 1;
const EVERY_MS: u32 = 3000; // the media controls' positions, moved on

static QUEUE: Mutex<VecDeque<Value>> = Mutex::new(VecDeque::new());
static TASKBAR: AtomicU32 = AtomicU32::new(0);

thread_local! {
    static DESK: RefCell<Option<Desk>> = const { RefCell::new(None) };
}

struct Desk {
    notes: Option<note::Notes>,
    playing: playing::Playing,
    tray: tray::Tray,
    players: players::Players,
    gatt: gatt::Gatt,
    sound: sound::Sound,
    beacon: beacon::Beacon,
}

pub fn run(args: &[String]) -> i32 {
    let value = |name: &str| args.iter().position(|a| a == name).and_then(|i| args.get(i + 1));
    if let Some(id) = value("--test-id") {
        common::set_app_id(id);
    }
    let icon = value("--icon").cloned();
    unsafe {
        let _ = RoInitialize(RO_INIT_MULTITHREADED);
        let id = common::wide(common::app_id());
        if let Err(error) = SetCurrentProcessExplicitAppUserModelID(PCWSTR(id.as_ptr())) {
            common::problem("note", error);
        }
    }
    if let Err(error) = shell::register(icon.as_deref()) {
        common::problem("note", error);
    }
    let window = match window() {
        Ok(window) => window,
        Err(error) => {
            common::problem("tray", error);
            return 1;
        }
    };

    let mut can: Vec<&str> = Vec::new();
    let notes = match note::Notes::new() {
        Ok(notes) => {
            can.extend(["note", "note-gone"]);
            Some(notes)
        }
        Err(error) => {
            common::problem("note", error);
            None
        }
    };
    match playing::possible() {
        Ok(()) => can.extend(["playing", "playing-gone"]),
        Err(error) => common::problem("playing", error),
    }
    can.push("tray");
    match players::possible() {
        Ok(()) => can.extend(["players", "player"]),
        Err(error) => common::problem("players", error),
    }
    // No Bluetooth radio isn't a problem to report: it's simply not among what can be done.
    if beacon::has_low_energy() {
        can.extend(["gatt", "gatt-write", "gatt-read", "beacon"]);
        if sound::possible() {
            can.push("sound-in");
        }
    }

    DESK.with(|desk| {
        *desk.borrow_mut() = Some(Desk {
            notes,
            playing: playing::Playing::default(),
            tray: tray::Tray::new(window, icon.as_deref()),
            players: players::Players::default(),
            gatt: gatt::Gatt::default(),
            sound: sound::Sound::default(),
            beacon: beacon::Beacon::default(),
        })
    });
    say(json!({"on": "ready", "can": can}));

    let target = window.0 as isize; // a window's handle may be posted to from any thread
    std::thread::spawn(move || read(HWND(target as *mut _)));

    let mut message = MSG::default();
    unsafe {
        SetTimer(Some(window), 1, EVERY_MS, None);
        while GetMessageW(&mut message, None, 0, 0).0 > 0 {
            let _ = TranslateMessage(&message);
            DispatchMessageW(&message);
        }
    }
    if let Some(desk) = DESK.with(|desk| desk.borrow_mut().take()) {
        desk.leave();
    }
    0
}

fn window() -> windows::core::Result<HWND> {
    unsafe {
        TASKBAR.store(RegisterWindowMessageW(w!("TaskbarCreated")), Ordering::Relaxed);
        let instance = GetModuleHandleW(None)?.into();
        let class = WNDCLASSW {
            lpfnWndProc: Some(heard),
            hInstance: instance,
            lpszClassName: w!("HandsetDesk"),
            ..Default::default()
        };
        RegisterClassW(&class);
        // A top-level window, never shown: a message-only one doesn't hear of a new taskbar.
        CreateWindowExW(
            WINDOW_EX_STYLE(0),
            w!("HandsetDesk"),
            w!("Handset"),
            WS_OVERLAPPED,
            0,
            0,
            0,
            0,
            None,
            None,
            Some(instance),
            None,
        )
    }
}

fn read(window: HWND) {
    let ask = |command: Value| {
        if let Ok(mut queue) = QUEUE.lock() {
            queue.push_back(command);
        }
        unsafe {
            let _ = PostMessageW(Some(window), ASKED, WPARAM(0), LPARAM(0));
        }
    };
    let mut input = std::io::stdin().lock();
    let mut line = Vec::new();
    loop {
        line.clear();
        match input.read_until(b'\n', &mut line) {
            Ok(0) | Err(_) => break,
            Ok(_) => {}
        }
        if let Ok(command) = serde_json::from_slice::<Value>(&line) {
            ask(command);
        }
    }
    ask(json!({"do": "quit"}));
}

fn next() -> Option<Value> {
    QUEUE.lock().ok()?.pop_front()
}

unsafe extern "system" fn heard(window: HWND, message: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    match message {
        ASKED => {
            while let Some(command) = next() {
                if common::text(&command, "do") == "quit" {
                    unsafe {
                        let _ = EndMenu(); // the tray's menu would keep the loop otherwise
                        PostQuitMessage(0);
                    }
                    break;
                }
                DESK.with(|desk| {
                    if let Ok(mut desk) = desk.try_borrow_mut()
                        && let Some(desk) = desk.as_mut()
                    {
                        desk.asked(&command);
                    }
                });
            }
        }
        TRAY => {
            // The menu runs its own loop: nothing of the desk's is held meanwhile.
            let event = (lparam.0 as u32) & 0xffff;
            let menu = DESK.with(|desk| {
                let mut desk = desk.try_borrow_mut().ok()?;
                desk.as_mut()?.tray.heard(event)
            });
            if let Some(menu) = menu {
                menu.show();
            }
        }
        WM_TIMER => DESK.with(|desk| {
            if let Ok(mut desk) = desk.try_borrow_mut()
                && let Some(desk) = desk.as_mut()
            {
                desk.playing.tick();
            }
        }),
        other if other != 0 && other == TASKBAR.load(Ordering::Relaxed) => DESK.with(|desk| {
            if let Ok(mut desk) = desk.try_borrow_mut()
                && let Some(desk) = desk.as_mut()
            {
                desk.tray.again();
            }
        }),
        _ => return unsafe { DefWindowProcW(window, message, wparam, lparam) },
    }
    LRESULT(0)
}

impl Desk {
    fn asked(&mut self, command: &Value) {
        let kind = common::text(command, "do");
        let done = match kind {
            "note" => self.notes.as_mut().map_or(Ok(()), |notes| notes.show(command)),
            "note-gone" => self.notes.as_mut().map_or(Ok(()), |notes| notes.gone(common::text(command, "id"))),
            "playing" => self.playing.show(command),
            "playing-gone" => {
                self.playing.gone(common::text(command, "id"));
                Ok(())
            }
            "tray" => self.tray.show(command),
            "players" => {
                self.players.wanted(common::yes(command, "wanted"));
                Ok(())
            }
            "player" => {
                self.players.command(common::text(command, "id"), common::text(command, "command"));
                Ok(())
            }
            "gatt" | "gatt-write" | "gatt-read" => {
                self.gatt.asked(command);
                Ok(())
            }
            "sound-in" => {
                self.sound.wanted(common::yes(command, "wanted"), common::text(command, "name"));
                Ok(())
            }
            "beacon" => self.beacon.asked(command),
            _ => Ok(()),
        };
        if let Err(error) = done {
            common::problem(kind, error);
        }
    }

    /// Everything of Handset's taken off the desktop.
    fn leave(mut self) {
        self.tray.gone();
        self.playing.all_gone();
        if let Some(mut notes) = self.notes.take() {
            notes.clear();
        }
        self.beacon.stop();
        self.gatt.stop();
        self.sound.stop();
    }
}
