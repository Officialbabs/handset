//! What ports/probe/desk.py looks at from another process: the notifications Windows keeps, the
//! media sessions it lists (ours among them) and a window's app id.

use std::ffi::c_void;

use serde_json::json;
use windows::Win32::Foundation::HWND;
use windows::Win32::Storage::EnhancedStorage::{
    PKEY_AppUserModel_ID, PKEY_AppUserModel_RelaunchCommand, PKEY_AppUserModel_RelaunchDisplayNameResource,
    PKEY_AppUserModel_RelaunchIconResource,
};
use windows::Win32::System::WinRT::{RO_INIT_MULTITHREADED, RoInitialize};
use windows::Win32::UI::Shell::PropertiesSystem::{IPropertyStore, SHGetPropertyStoreForWindow};
use windows::UI::Notifications::ToastNotificationManager;
use windows::core::{HSTRING, Result};

use crate::common::{self, say};
use crate::players;

pub fn run(args: &[String]) -> i32 {
    unsafe {
        let _ = RoInitialize(RO_INIT_MULTITHREADED);
    }
    let arg = |i: usize| args.get(i).map(String::as_str).unwrap_or("");
    let done = match arg(0) {
        "history" => history(),
        "sessions" => sessions(),
        "press" => press(arg(1), arg(2), arg(3)),
        "window" => window(arg(1)),
        _ => return 2,
    };
    match done {
        Ok(()) => 0,
        Err(error) => {
            common::problem("test", error);
            1
        }
    }
}

fn history() -> Result<()> {
    let mut toasts = Vec::new();
    for toast in ToastNotificationManager::History()?.GetHistoryWithId(&HSTRING::from(common::app_id()))? {
        toasts.push(json!({
            "tag": toast.Tag()?.to_string(),
            "group": toast.Group()?.to_string(),
            "xml": toast.Content()?.GetXml()?.to_string(),
        }));
    }
    say(json!({"toasts": toasts}));
    Ok(())
}

fn sessions() -> Result<()> {
    let mut found = Vec::new();
    for (id, session) in players::sessions(&players::manager()?)? {
        let about = session.TryGetMediaPropertiesAsync()?.join()?;
        let line = session.GetTimelineProperties()?;
        let info = session.GetPlaybackInfo()?;
        let can = info.Controls()?;
        found.push(json!({
            "id": id,
            "title": about.Title()?.to_string(),
            "artist": about.Artist()?.to_string(),
            "album": about.AlbumTitle()?.to_string(),
            "art": about.Thumbnail().is_ok(),
            "status": info.PlaybackStatus()?.0,
            "position": line.Position()?.Duration as f64 / 1e7,
            "duration": line.EndTime()?.Duration as f64 / 1e7,
            "can": {"next": can.IsNextEnabled()?, "previous": can.IsPreviousEnabled()?,
                    "seek": can.IsPlaybackPositionEnabled()?},
        }));
    }
    say(json!({"sessions": found}));
    Ok(())
}

/// A button of the session titled so, pressed as Windows' own controls press it.
fn press(title: &str, what: &str, place: &str) -> Result<()> {
    for (_, session) in players::sessions(&players::manager()?)? {
        if session.TryGetMediaPropertiesAsync()?.join()?.Title()?.to_string() != title {
            continue;
        }
        let took = match what {
            "play" => session.TryPlayAsync()?.join()?,
            "pause" => session.TryPauseAsync()?.join()?,
            "next" => session.TrySkipNextAsync()?.join()?,
            "previous" => session.TrySkipPreviousAsync()?.join()?,
            _ => {
                let ticks = (place.parse::<f64>().unwrap_or(0.0) * 1e7) as i64;
                session.TryChangePlaybackPositionAsync(ticks)?.join()?
            }
        };
        say(json!({"took": took}));
        return Ok(());
    }
    say(json!({"took": null}));
    Ok(())
}

fn window(number: &str) -> Result<()> {
    let number: usize = number.parse().unwrap_or(0);
    let store: IPropertyStore = unsafe { SHGetPropertyStoreForWindow(HWND(number as *mut c_void))? };
    let get = |key| unsafe { store.GetValue(key).map(|v| v.to_string()).unwrap_or_default() };
    say(json!({
        "id": get(&PKEY_AppUserModel_ID),
        "command": get(&PKEY_AppUserModel_RelaunchCommand),
        "name": get(&PKEY_AppUserModel_RelaunchDisplayNameResource),
        "icon": get(&PKEY_AppUserModel_RelaunchIconResource),
    }));
    Ok(())
}
