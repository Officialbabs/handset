//! What Windows keeps about Handset: its name and icon for notifications, its Start menu shortcuts,
//! and which app a window of its belongs to. All of it this person's own: nothing asks for an
//! administrator.

use std::ffi::c_void;
use std::io::BufRead;

use windows::Win32::Foundation::{ERROR_FILE_NOT_FOUND, HWND};
use windows::Win32::Storage::EnhancedStorage::{
    PKEY_AppUserModel_ID, PKEY_AppUserModel_RelaunchCommand, PKEY_AppUserModel_RelaunchDisplayNameResource,
    PKEY_AppUserModel_RelaunchIconResource,
};
use windows::Win32::System::Com::StructuredStorage::PROPVARIANT;
use windows::Win32::System::Com::{
    CLSCTX_INPROC_SERVER, COINIT_APARTMENTTHREADED, CoCreateInstance, CoInitializeEx, IPersistFile,
};
use windows::Win32::System::Registry::{HKEY_CURRENT_USER, REG_SZ, RegDeleteTreeW, RegSetKeyValueW};
use windows::Win32::UI::Shell::PropertiesSystem::{IPropertyStore, SHGetPropertyStoreForWindow};
use windows::Win32::UI::Shell::{IShellLinkW, ShellLink};
use windows::core::{BSTR, Interface, PCWSTR, Result};

use crate::common::{self, wide};

pub fn done(result: Result<()>) -> i32 {
    match result {
        Ok(()) => 0,
        Err(_) => 1,
    }
}

fn key() -> Vec<u16> {
    wide(&format!("Software\\Classes\\AppUserModelId\\{}", common::app_id()))
}

fn keep(name: &str, value: &str) -> Result<()> {
    let (key, name, value) = (key(), wide(name), wide(value));
    unsafe {
        RegSetKeyValueW(
            HKEY_CURRENT_USER,
            PCWSTR(key.as_ptr()),
            PCWSTR(name.as_ptr()),
            REG_SZ.0,
            Some(value.as_ptr() as *const c_void),
            (value.len() * 2) as u32,
        )
        .ok()
    }
}

/// The name and icon Windows gives Handset's notifications.
pub fn register(icon: Option<&str>) -> Result<()> {
    keep("DisplayName", common::APP_NAME)?;
    match icon {
        Some(icon) => keep("IconUri", icon),
        None => Ok(()),
    }
}

pub fn forget() -> Result<()> {
    unsafe {
        let _ = windows::Win32::System::WinRT::RoInitialize(windows::Win32::System::WinRT::RO_INIT_MULTITHREADED);
    }
    let id = windows::core::HSTRING::from(common::app_id());
    if let Ok(history) = windows::UI::Notifications::ToastNotificationManager::History() {
        let _ = history.ClearWithId(&id);
    }
    let key = key();
    let gone = unsafe { RegDeleteTreeW(HKEY_CURRENT_USER, PCWSTR(key.as_ptr())) };
    if gone == ERROR_FILE_NOT_FOUND { Ok(()) } else { gone.ok() }
}

fn option<'a>(args: &'a [String], name: &str) -> Option<&'a str> {
    args.iter().position(|a| a == name).and_then(|i| args.get(i + 1)).map(String::as_str)
}

fn needed<'a>(args: &'a [String], name: &str) -> Result<&'a str> {
    option(args, name).ok_or_else(|| windows::Win32::Foundation::E_INVALIDARG.into())
}

fn set(store: &IPropertyStore, key: &windows::Win32::Foundation::PROPERTYKEY, value: &str) -> Result<()> {
    unsafe { store.SetValue(key, &PROPVARIANT::from(BSTR::from(value))) }
}

pub fn shortcut(args: &[String]) -> Result<()> {
    let to = wide(needed(args, "--to")?);
    let target = wide(needed(args, "--target")?);
    unsafe {
        CoInitializeEx(None, COINIT_APARTMENTTHREADED).ok()?;
        let link: IShellLinkW = CoCreateInstance(&ShellLink, None, CLSCTX_INPROC_SERVER)?;
        link.SetPath(PCWSTR(target.as_ptr()))?;
        if let Some(arguments) = option(args, "--args") {
            link.SetArguments(PCWSTR(wide(arguments).as_ptr()))?;
        }
        if let Some(icon) = option(args, "--icon") {
            link.SetIconLocation(PCWSTR(wide(icon).as_ptr()), 0)?;
        }
        if let Some(about) = option(args, "--about") {
            link.SetDescription(PCWSTR(wide(about).as_ptr()))?;
        }
        if let Some(id) = option(args, "--id") {
            let store: IPropertyStore = link.cast()?;
            set(&store, &PKEY_AppUserModel_ID, id)?;
            store.Commit()?;
        }
        link.cast::<IPersistFile>()?.Save(PCWSTR(to.as_ptr()), true)
    }
}

/// Each one made or not on its own: the exit code is how many weren't.
pub fn shortcuts() -> i32 {
    let mut missed = 0;
    for line in std::io::stdin().lock().lines().map_while(std::io::Result::ok) {
        let made = serde_json::from_str::<Vec<String>>(&line).is_ok_and(|args| shortcut(&args).is_ok());
        missed += i32::from(!made);
    }
    missed
}

pub fn window(args: &[String]) -> Result<()> {
    let number: usize = needed(args, "--hwnd")?.parse().map_err(|_| windows::Win32::Foundation::E_INVALIDARG)?;
    unsafe {
        CoInitializeEx(None, COINIT_APARTMENTTHREADED).ok()?;
        let store: IPropertyStore = SHGetPropertyStoreForWindow(HWND(number as *mut c_void))?;
        // What starts it again goes on first: the id is what makes Windows look.
        if let Some(command) = option(args, "--command") {
            set(&store, &PKEY_AppUserModel_RelaunchCommand, command)?;
        }
        if let Some(name) = option(args, "--name") {
            set(&store, &PKEY_AppUserModel_RelaunchDisplayNameResource, name)?;
        }
        if let Some(icon) = option(args, "--icon") {
            set(&store, &PKEY_AppUserModel_RelaunchIconResource, &format!("{icon},0"))?;
        }
        set(&store, &PKEY_AppUserModel_ID, needed(args, "--id")?)?;
        store.Commit()
    }
}
