//! What each phone plays, among Windows' media controls: one entry a phone, each tied to a hidden
//! window of its own, which is how Windows lets a program without a player of its own have them.

use std::collections::HashMap;
use std::time::Instant;

use serde_json::{Value, json};
use windows::Foundation::{TimeSpan, TypedEventHandler};
use windows::Media::{
    MediaPlaybackStatus, MediaPlaybackType, PlaybackPositionChangeRequestedEventArgs, SystemMediaTransportControls,
    SystemMediaTransportControlsButton as Button, SystemMediaTransportControlsButtonPressedEventArgs,
    SystemMediaTransportControlsTimelineProperties,
};
use windows::Storage::StorageFile;
use windows::Storage::Streams::RandomAccessStreamReference;
use windows::Win32::Foundation::{HWND, LPARAM, LRESULT, WPARAM};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::System::WinRT::ISystemMediaTransportControlsInterop;
use windows::Win32::UI::WindowsAndMessaging::{
    CreateWindowExW, DefWindowProcW, DestroyWindow, RegisterClassW, WINDOW_EX_STYLE, WNDCLASSW, WS_OVERLAPPED,
};
use windows::core::{HSTRING, Ref, Result, factory, w};

use crate::common::{self, say};

const TICKS: f64 = 10_000_000.0; // Windows' time: 100 ns

unsafe extern "system" fn quiet(window: HWND, message: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    unsafe { DefWindowProcW(window, message, wparam, lparam) }
}

fn hidden_window() -> Result<HWND> {
    unsafe {
        let instance = GetModuleHandleW(None)?.into();
        let class = WNDCLASSW {
            lpfnWndProc: Some(quiet),
            hInstance: instance,
            lpszClassName: w!("HandsetMedia"),
            ..Default::default()
        };
        RegisterClassW(&class); // again is refused, harmlessly
        CreateWindowExW(
            WINDOW_EX_STYLE(0),
            w!("HandsetMedia"),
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

fn controls(window: HWND) -> Result<SystemMediaTransportControls> {
    let interop = factory::<SystemMediaTransportControls, ISystemMediaTransportControlsInterop>()?;
    unsafe { interop.GetForWindow(window) }
}

pub fn possible() -> Result<()> {
    let window = hidden_window()?;
    let found = controls(window).map(|_| ());
    unsafe {
        let _ = DestroyWindow(window);
    }
    found
}

struct Entry {
    window: HWND,
    controls: SystemMediaTransportControls,
    playing: bool,
    duration: f64,
    position: f64,
    told: Instant,
    phone: String,
    seek: Option<i64>, // listened for only while the phone can: that's what Windows goes by
    art: String,
}

impl Entry {
    fn new(id: &str) -> Result<Entry> {
        let window = hidden_window()?;
        let controls = controls(window)?;

        let phone = id.to_string();
        controls.ButtonPressed(&TypedEventHandler::new(
            move |_: Ref<SystemMediaTransportControls>,
                  args: Ref<SystemMediaTransportControlsButtonPressedEventArgs>| {
                let command = match args.ok()?.Button()? {
                    Button::Play => "play",
                    Button::Pause => "pause",
                    Button::Next => "next",
                    Button::Previous => "previous",
                    _ => return Ok(()),
                };
                say(json!({"on": "media", "id": phone, "command": command, "place": 0}));
                Ok(())
            },
        ))?;
        Ok(Entry {
            phone: id.to_string(),
            seek: None,
            window,
            controls,
            playing: false,
            duration: 0.0,
            position: 0.0,
            told: Instant::now(),
            art: String::new(),
        })
    }

    fn seekable(&mut self, can: bool) -> Result<()> {
        if can && self.seek.is_none() {
            let phone = self.phone.clone();
            self.seek = Some(self.controls.PlaybackPositionChangeRequested(&TypedEventHandler::new(
                move |_: Ref<SystemMediaTransportControls>, args: Ref<PlaybackPositionChangeRequestedEventArgs>| {
                    let place = args.ok()?.RequestedPlaybackPosition()?.Duration as f64 / TICKS;
                    say(json!({"on": "media", "id": phone, "command": "seek", "place": place}));
                    Ok(())
                },
            ))?);
        } else if !can && let Some(token) = self.seek.take() {
            self.controls.RemovePlaybackPositionChangeRequested(token)?;
        }
        Ok(())
    }

    fn update(&mut self, command: &Value) -> Result<()> {
        let get = |key| common::text(command, key);
        self.playing = common::yes(command, "playing");
        self.duration = common::number(command, "duration").max(0.0);
        self.position = common::number(command, "position").max(0.0);
        self.told = Instant::now();
        self.seekable(common::yes(command, "can_seek"))?;

        let c = &self.controls;
        c.SetIsEnabled(true)?;
        c.SetIsPlayEnabled(true)?;
        c.SetIsPauseEnabled(true)?;
        c.SetIsNextEnabled(common::yes(command, "can_next"))?;
        c.SetIsPreviousEnabled(common::yes(command, "can_previous"))?;

        let shows = c.DisplayUpdater()?;
        shows.ClearAll()?;
        shows.SetType(MediaPlaybackType::Music)?;
        let music = shows.MusicProperties()?;
        music.SetTitle(&HSTRING::from(get("title")))?;
        // With nothing else to say whose it is, the phone's name stands where the artist would.
        let artist = if get("artist").is_empty() { get("name") } else { get("artist") };
        music.SetArtist(&HSTRING::from(artist))?;
        music.SetAlbumTitle(&HSTRING::from(get("album")))?;
        self.art = get("art").to_string();
        if !self.art.is_empty() {
            // A picture that's gone costs the picture, not the entry.
            let picture = StorageFile::GetFileFromPathAsync(&HSTRING::from(self.art.replace('/', "\\")))
                .and_then(|file| file.join())
                .and_then(|file| RandomAccessStreamReference::CreateFromFile(&file));
            match picture {
                Ok(picture) => shows.SetThumbnail(&picture)?,
                Err(error) => common::problem("playing", format!("its picture: {error}")),
            }
        }
        shows.Update()?;
        c.SetPlaybackStatus(if self.playing { MediaPlaybackStatus::Playing } else { MediaPlaybackStatus::Paused })?;
        self.timeline()
    }

    fn timeline(&self) -> Result<()> {
        let span = |seconds: f64| TimeSpan { Duration: (seconds * TICKS) as i64 };
        let moved = if self.playing { self.told.elapsed().as_secs_f64() } else { 0.0 };
        let mut position = self.position + moved;
        if self.duration > 0.0 {
            position = position.min(self.duration);
        }
        let line = SystemMediaTransportControlsTimelineProperties::new()?;
        line.SetStartTime(span(0.0))?;
        line.SetEndTime(span(self.duration))?;
        // Nowhere to seek to, where the phone can't: the bar shows, and doesn't move under a finger.
        let (from, to) = if self.seek.is_some() { (0.0, self.duration) } else { (position, position) };
        line.SetMinSeekTime(span(from))?;
        line.SetMaxSeekTime(span(to))?;
        line.SetPosition(span(position))?;
        self.controls.UpdateTimelineProperties(&line)
    }

    fn leave(self) {
        let _ = self.controls.SetPlaybackStatus(MediaPlaybackStatus::Closed);
        let _ = self.controls.SetIsEnabled(false);
        unsafe {
            let _ = DestroyWindow(self.window);
        }
    }
}

#[derive(Default)]
pub struct Playing {
    phones: HashMap<String, Entry>,
}

impl Playing {
    pub fn show(&mut self, command: &Value) -> Result<()> {
        let id = common::text(command, "id");
        if common::text(command, "title").is_empty() {
            self.gone(id); // the desk shows no player without a title
            return Ok(());
        }
        if !self.phones.contains_key(id) {
            self.phones.insert(id.to_string(), Entry::new(id)?);
        }
        match self.phones.get_mut(id) {
            Some(entry) => entry.update(command),
            None => Ok(()),
        }
    }

    pub fn tick(&mut self) {
        for entry in self.phones.values().filter(|e| e.playing) {
            if let Err(error) = entry.timeline() {
                common::problem("playing", error);
            }
        }
    }

    pub fn gone(&mut self, id: &str) {
        if let Some(entry) = self.phones.remove(id) {
            entry.leave();
        }
    }

    pub fn all_gone(&mut self) {
        for (_, entry) in self.phones.drain() {
            entry.leave();
        }
    }
}
