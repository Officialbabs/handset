//! A phone's sound on this computer's speakers, over Bluetooth: Windows takes and plays it, once a
//! program has asked for it for that device.

use std::sync::mpsc::{Receiver, RecvTimeoutError, Sender, channel};
use std::time::{Duration, Instant};

use serde_json::json;
use windows::Devices::Bluetooth::BluetoothAdapter;
use windows::Devices::Enumeration::DeviceInformation;
use windows::Foundation::TypedEventHandler;
use windows::Media::Audio::{
    AudioPlaybackConnection, AudioPlaybackConnectionOpenResultStatus as Opened, AudioPlaybackConnectionState as State,
};
use windows::core::{IInspectable, Ref, Result};

use crate::common::say;

const SOONEST: Duration = Duration::from_secs(5);
const LATEST: Duration = Duration::from_secs(300);

pub fn possible() -> bool {
    AudioPlaybackConnection::GetDeviceSelector().is_ok()
}

enum Ask {
    Wanted(bool, String),
    Closed,
    Stop(Sender<()>),
}

#[derive(Default)]
pub struct Sound {
    asks: Option<Sender<Ask>>,
}

impl Sound {
    pub fn wanted(&mut self, wanted: bool, name: &str) {
        let asks = self.asks.get_or_insert_with(|| {
            let (send, receive) = channel();
            let closed = send.clone();
            std::thread::spawn(move || run(receive, closed));
            send
        });
        let _ = asks.send(Ask::Wanted(wanted, name.into()));
    }

    pub fn stop(&mut self) {
        if let Some(asks) = self.asks.take() {
            let (done, wait) = channel();
            if asks.send(Ask::Stop(done)).is_ok() {
                let _ = wait.recv_timeout(Duration::from_secs(1));
            }
        }
    }
}

struct Open(AudioPlaybackConnection);

impl Drop for Open {
    fn drop(&mut self) {
        let _ = self.0.Close();
    }
}

/// The connection, or words for the person on why there is none.
fn open(name: &str, closed: &Sender<Ask>) -> Result<std::result::Result<Open, String>> {
    if BluetoothAdapter::GetDefaultAsync().and_then(|a| a.join()).is_err() {
        return Ok(Err("This computer has no Bluetooth.".into()));
    }
    let selector = AudioPlaybackConnection::GetDeviceSelector()?;
    let wanted = name.to_lowercase();
    let mut found: Vec<DeviceInformation> = DeviceInformation::FindAllAsyncAqsFilter(&selector)?.join()?.into_iter().collect();
    // The only one there is it, whatever it's called: a phone can have another name over Bluetooth.
    let at = found.iter().position(|info| {
        let here = info.Name().map(|n| n.to_string().to_lowercase()).unwrap_or_default();
        found.len() == 1 || !here.is_empty() && !wanted.is_empty() && (here.contains(&wanted) || wanted.contains(&here))
    });
    let Some(info) = at.map(|at| found.swap_remove(at)) else {
        return Ok(Err(format!("{name} isn't paired with this computer over Bluetooth for sound.")));
    };
    let connection = Open(AudioPlaybackConnection::TryCreateFromId(&info.Id()?)?);
    let tell = closed.clone();
    connection.0.StateChanged(&TypedEventHandler::new(
        move |sender: Ref<AudioPlaybackConnection>, _: Ref<IInspectable>| {
            if sender.ok()?.State()? == State::Closed {
                let _ = tell.send(Ask::Closed);
            }
            Ok(())
        },
    ))?;
    connection.0.StartAsync()?.join()?;
    let status = connection.0.OpenAsync()?.join()?.Status()?;
    Ok(match status {
        Opened::Success => Ok(connection),
        Opened::DeniedBySystem => Err("Windows didn't allow Handset to play the phone's sound.".into()),
        Opened::RequestTimedOut => Err(format!("{name} didn't answer. Is it near, with Bluetooth on?")),
        _ => Err(format!("Windows couldn't take {name}'s sound.")),
    })
}

fn run(asks: Receiver<Ask>, closed: Sender<Ask>) {
    let mut name: Option<String> = None; // the phone wanted
    let mut connection: Option<Open> = None;
    let mut said: Option<(bool, String)> = None;
    let mut wait = SOONEST;
    let mut due: Option<Instant> = None;
    let tell = |there: bool, why: &str, said: &mut Option<(bool, String)>| {
        let now = (there, why.to_string());
        if said.as_ref() != Some(&now) {
            say(json!({"on": "sound-in", "there": there, "why": why}));
            *said = Some(now);
        }
    };
    loop {
        let ask = match due {
            Some(due) => asks.recv_timeout(due.saturating_duration_since(Instant::now())),
            None => asks.recv().map_err(|_| RecvTimeoutError::Disconnected),
        };
        match ask {
            Ok(Ask::Wanted(true, phone)) => {
                if name.as_ref() != Some(&phone) || connection.is_none() {
                    connection = None;
                    name = Some(phone);
                    said = None;
                    wait = SOONEST;
                    due = Some(Instant::now());
                }
            }
            Ok(Ask::Wanted(false, _)) => {
                connection = None;
                name = None;
                due = None;
                said = None;
            }
            // One this thread closed itself says so too: only news while one is held.
            Ok(Ask::Closed) => {
                if connection.as_ref().is_some_and(|c| c.0.State() == Ok(State::Closed)) {
                    connection = None;
                    tell(false, "The phone's sound stopped coming over Bluetooth.", &mut said);
                    wait = SOONEST;
                    due = Some(Instant::now() + wait);
                }
            }
            Ok(Ask::Stop(done)) => {
                drop(connection.take());
                let _ = done.send(());
                return;
            }
            Err(RecvTimeoutError::Timeout) => {}
            Err(RecvTimeoutError::Disconnected) => return,
        }
        let Some(phone) = name.as_deref() else { continue };
        if connection.is_none() && due.is_some_and(|due| due <= Instant::now()) {
            let why = match open(phone, &closed) {
                Ok(Ok(opened)) => {
                    connection = Some(opened);
                    due = None;
                    tell(true, "", &mut said);
                    continue;
                }
                Ok(Err(why)) => why,
                Err(error) => format!("Windows couldn't take the phone's sound ({error})."),
            };
            tell(false, &why, &mut said);
            due = Some(Instant::now() + wait);
            wait = (wait * 2).min(LATEST);
        }
    }
}
