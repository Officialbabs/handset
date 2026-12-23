//! Handset's icon by the clock and its menu.

use serde_json::{Value, json};
use windows::Win32::Foundation::{HWND, LPARAM, POINT, WPARAM};
use windows::Win32::UI::Input::KeyboardAndMouse::GetDoubleClickTime;
use windows::Win32::UI::Shell::{
    NIF_ICON, NIF_MESSAGE, NIF_SHOWTIP, NIF_TIP, NIM_ADD, NIM_DELETE, NIM_MODIFY, NIM_SETVERSION,
    NOTIFYICON_VERSION_4, NOTIFYICONDATAW, Shell_NotifyIconW,
};
use windows::Win32::UI::WindowsAndMessaging::*;
use windows::core::{PCWSTR, Result};

use crate::common::{self, say, wide};
use crate::desk::TRAY;

const SELECT: u32 = WM_USER; // NIN_SELECT: clicked
const KEYSELECT: u32 = WM_USER + 1; // NIN_KEYSELECT: chosen by keyboard

struct Item {
    id: String,
    label: String,
    ticked: Option<bool>,
}

pub struct Tray {
    window: HWND,
    icon: HICON,
    words: String,
    items: Vec<Option<Item>>, // None is a line between them
    wanted: bool,
    opened: Option<std::time::Instant>,
}

fn load(path: Option<&str>) -> HICON {
    unsafe {
        if let Some(path) = path {
            let path = wide(path);
            let loaded = LoadImageW(
                None,
                PCWSTR(path.as_ptr()),
                IMAGE_ICON,
                GetSystemMetrics(SM_CXSMICON),
                GetSystemMetrics(SM_CYSMICON),
                LR_LOADFROMFILE,
            );
            if let Ok(handle) = loaded {
                return HICON(handle.0);
            }
        }
        LoadIconW(None, IDI_APPLICATION).unwrap_or_default()
    }
}

impl Tray {
    pub fn new(window: HWND, icon: Option<&str>) -> Tray {
        Tray {
            window,
            icon: load(icon),
            words: common::APP_NAME.into(),
            items: Vec::new(),
            wanted: false,
            opened: None,
        }
    }

    fn data(&self) -> NOTIFYICONDATAW {
        let mut data = NOTIFYICONDATAW {
            cbSize: size_of::<NOTIFYICONDATAW>() as u32,
            hWnd: self.window,
            uID: 1,
            uFlags: NIF_MESSAGE | NIF_ICON | NIF_TIP | NIF_SHOWTIP,
            uCallbackMessage: TRAY,
            hIcon: self.icon,
            ..Default::default()
        };
        // The last of the room stays zero; a character is never cut in half.
        let mut at = 0;
        for c in self.words.chars() {
            let mut units = [0u16; 2];
            let units = c.encode_utf16(&mut units);
            if at + units.len() > data.szTip.len() - 1 {
                break;
            }
            data.szTip[at..at + units.len()].copy_from_slice(units);
            at += units.len();
        }
        data
    }

    /// The icon added, or changed where it's there already.
    fn put(&self) -> bool {
        let mut data = self.data();
        unsafe {
            if Shell_NotifyIconW(NIM_MODIFY, &data).as_bool() {
                return true;
            }
            let added = Shell_NotifyIconW(NIM_ADD, &data).as_bool();
            if added {
                data.Anonymous.uVersion = NOTIFYICON_VERSION_4;
                let _ = Shell_NotifyIconW(NIM_SETVERSION, &data);
            }
            added
        }
    }

    pub fn show(&mut self, command: &Value) -> Result<()> {
        self.words = common::text(command, "words").to_string();
        self.items = command
            .get("items")
            .and_then(Value::as_array)
            .map(|items| {
                items
                    .iter()
                    .map(|item| {
                        let part = |i| item.get(i).and_then(Value::as_str).unwrap_or("").to_string();
                        let ticked = item.get(2).and_then(Value::as_bool);
                        let empty = item.as_array().is_none_or(|a| a.is_empty());
                        (!empty).then(|| Item { id: part(0), label: part(1), ticked })
                    })
                    .collect()
            })
            .unwrap_or_default();
        self.wanted = true;
        if !self.put() {
            // At sign-in the taskbar may not be there yet: TaskbarCreated brings us back.
            common::problem("tray", "there's no taskbar to put the icon on");
        }
        Ok(())
    }

    pub fn again(&mut self) {
        if self.wanted {
            self.put();
        }
    }

    pub fn gone(&mut self) {
        if self.wanted {
            self.wanted = false;
            unsafe {
                let _ = Shell_NotifyIconW(NIM_DELETE, &self.data());
            }
        }
    }

    /// What the icon heard; a menu to show, when that's what it asks for.
    pub fn heard(&mut self, event: u32) -> Option<Menu> {
        match event {
            SELECT | KEYSELECT | WM_LBUTTONDBLCLK => {
                // A double click says it twice over: opened once.
                let double = unsafe { GetDoubleClickTime() };
                if self.opened.is_none_or(|at| at.elapsed().as_millis() > double as u128) {
                    self.opened = Some(std::time::Instant::now());
                    say(json!({"on": "tray-pressed", "id": "open"}));
                }
                None
            }
            WM_CONTEXTMENU => self.menu().ok(),
            _ => None,
        }
    }

    fn menu(&self) -> Result<Menu> {
        let menu = Menu { menu: unsafe { CreatePopupMenu()? }, window: self.window, ids: Vec::new() };
        let mut menu = menu;
        for item in &self.items {
            unsafe {
                match item {
                    None => AppendMenuW(menu.menu, MF_SEPARATOR, 0, PCWSTR::null())?,
                    Some(item) => {
                        menu.ids.push(item.id.clone());
                        let label = wide(&item.label.replace('&', "&&"));
                        let flags = if item.ticked == Some(true) { MF_STRING | MF_CHECKED } else { MF_STRING };
                        AppendMenuW(menu.menu, flags, menu.ids.len(), PCWSTR(label.as_ptr()))?;
                    }
                }
            }
        }
        Ok(menu)
    }
}

pub struct Menu {
    menu: HMENU,
    window: HWND,
    ids: Vec<String>, // the menu's numbers, from 1
}

impl Menu {
    pub fn show(self) {
        let mut at = POINT::default();
        let chosen = unsafe {
            let _ = GetCursorPos(&mut at);
            let _ = SetForegroundWindow(self.window); // or a click elsewhere leaves the menu up
            let chosen = TrackPopupMenu(
                self.menu,
                TPM_RETURNCMD | TPM_RIGHTBUTTON,
                at.x,
                at.y,
                None,
                self.window,
                None,
            );
            let _ = PostMessageW(Some(self.window), WM_NULL, WPARAM(0), LPARAM(0));
            chosen.0 as usize
        };
        if let Some(id) = chosen.checked_sub(1).and_then(|i| self.ids.get(i)) {
            say(json!({"on": "tray-pressed", "id": id}));
        }
    }
}

impl Drop for Menu {
    fn drop(&mut self) {
        unsafe {
            let _ = DestroyMenu(self.menu);
        }
    }
}
