//! The computer's own players, followed and told to play or pause, on a thread of their own: asking
//! each what it does can take a while.

use std::sync::mpsc::{Receiver, Sender, channel};
use std::time::{Duration, Instant};

use serde_json::{Value, json};
use windows::ApplicationModel::AppInfo;
use windows::Foundation::TypedEventHandler;
use windows::Media::Control::{
    GlobalSystemMediaTransportControlsSession as Session,
    GlobalSystemMediaTransportControlsSessionManager as Manager,
    GlobalSystemMediaTransportControlsSessionPlaybackStatus as Status, MediaPropertiesChangedEventArgs,
    PlaybackInfoChangedEventArgs, SessionsChangedEventArgs, TimelinePropertiesChangedEventArgs,
};
use windows::core::{HSTRING, Ref, Result};

use crate::common::{self, say};

const SETTLE: Duration = Duration::from_millis(150); // one report for a burst of changes
const AT_MOST: Duration = Duration::from_millis(900); // and one even when they never stop

enum Ask {
    Wanted(bool),
    Command(String, String),
    Changed,
}

pub fn manager() -> Result<Manager> {
    Manager::RequestAsync()?.join()
}

pub fn possible() -> Result<()> {
    manager()?.GetSessions().map(|_| ())
}

/// The sessions, each with its id: the app's, numbered where one app has several.
pub fn sessions(manager: &Manager) -> Result<Vec<(String, Session)>> {
    let mut found: Vec<(String, Session)> = Vec::new();
    for session in manager.GetSessions()? {
        let app = session.SourceAppUserModelId()?.to_string();
        let before = found.iter().filter(|(id, _)| *id == app || id.starts_with(&format!("{app}#"))).count();
        let id = if before == 0 { app } else { format!("{app}#{}", before + 1) };
        found.push((id, session));
    }
    Ok(found)
}

fn ours(id: &str) -> bool {
    let app = id.split('#').next().unwrap_or(id);
    app.eq_ignore_ascii_case(common::app_id()) || app.to_ascii_lowercase().ends_with("handset-desk.exe")
}

fn name(app: &str) -> String {
    let known = AppInfo::GetFromAppUserModelId(&HSTRING::from(app))
        .and_then(|info| info.DisplayInfo())
        .and_then(|info| info.DisplayName())
        .map(|name| name.to_string())
        .unwrap_or_default();
    if !known.is_empty() {
        return known;
    }
    let last = app.rsplit(['\\', '!']).next().unwrap_or(app);
    last.strip_suffix(".exe").unwrap_or(last).to_string()
}

fn describe(id: &str, session: &Session) -> Value {
    let playing = session.GetPlaybackInfo().and_then(|i| i.PlaybackStatus()).is_ok_and(|s| s == Status::Playing);
    let duration = session
        .GetTimelineProperties()
        .and_then(|t| Ok((t.EndTime()?.Duration - t.StartTime()?.Duration) as f64 / 10_000_000.0))
        .unwrap_or(0.0)
        .max(0.0);
    let app = id.split('#').next().unwrap_or(id);
    json!({"id": id, "name": name(app), "playing": playing, "duration": duration})
}

#[derive(Default)]
pub struct Players {
    asks: Option<Sender<Ask>>,
}

impl Players {
    fn ask(&mut self, ask: Ask) {
        let asks = self.asks.get_or_insert_with(|| {
            let (send, receive) = channel();
            let changed = send.clone();
            std::thread::spawn(move || follow(receive, changed));
            send
        });
        let _ = asks.send(ask);
    }

    pub fn wanted(&mut self, wanted: bool) {
        self.ask(Ask::Wanted(wanted));
    }

    pub fn command(&mut self, id: &str, command: &str) {
        self.ask(Ask::Command(id.into(), command.into()));
    }
}

/// One session's changes listened for, until dropped.
struct Followed {
    session: Session,
    tokens: [i64; 3],
}

impl Followed {
    fn new(session: Session, changed: &Sender<Ask>) -> Result<Followed> {
        let (a, b, c) = (changed.clone(), changed.clone(), changed.clone());
        let tokens = [
            session.PlaybackInfoChanged(&TypedEventHandler::new(
                move |_: Ref<Session>, _: Ref<PlaybackInfoChangedEventArgs>| {
                    let _ = a.send(Ask::Changed);
                    Ok(())
                },
            ))?,
            session.MediaPropertiesChanged(&TypedEventHandler::new(
                move |_: Ref<Session>, _: Ref<MediaPropertiesChangedEventArgs>| {
                    let _ = b.send(Ask::Changed);
                    Ok(())
                },
            ))?,
            session.TimelinePropertiesChanged(&TypedEventHandler::new(
                move |_: Ref<Session>, _: Ref<TimelinePropertiesChangedEventArgs>| {
                    let _ = c.send(Ask::Changed);
                    Ok(())
                },
            ))?,
        ];
        Ok(Followed { session, tokens })
    }
}

impl Drop for Followed {
    fn drop(&mut self) {
        let _ = self.session.RemovePlaybackInfoChanged(self.tokens[0]);
        let _ = self.session.RemoveMediaPropertiesChanged(self.tokens[1]);
        let _ = self.session.RemoveTimelinePropertiesChanged(self.tokens[2]);
    }
}

struct Following {
    manager: Manager,
    token: i64,
    followed: Vec<Followed>,
}

impl Drop for Following {
    fn drop(&mut self) {
        let _ = self.manager.RemoveSessionsChanged(self.token);
    }
}

fn start(changed: &Sender<Ask>) -> Result<Following> {
    let manager = manager()?;
    let tell = changed.clone();
    let token = manager.SessionsChanged(&TypedEventHandler::new(
        move |_: Ref<Manager>, _: Ref<SessionsChangedEventArgs>| {
            let _ = tell.send(Ask::Changed);
            Ok(())
        },
    ))?;
    Ok(Following { manager, token, followed: Vec::new() })
}

/// What there is, listened to afresh: a list that changed may hold other sessions.
fn look(following: &mut Following, changed: &Sender<Ask>) -> Result<Value> {
    let others: Vec<_> = sessions(&following.manager)?.into_iter().filter(|(id, _)| !ours(id)).collect();
    let list: Vec<Value> = others.iter().map(|(id, session)| describe(id, session)).collect();
    following.followed.clear();
    for (_, session) in others {
        following.followed.push(Followed::new(session, changed)?);
    }
    Ok(Value::Array(list))
}

fn command(id: &str, command: &str) -> Result<bool> {
    for (found, session) in sessions(&manager()?)? {
        if found == id {
            return match command {
                "play" => session.TryPlayAsync()?.join(),
                "pause" => session.TryPauseAsync()?.join(),
                _ => Ok(true),
            };
        }
    }
    Ok(false)
}

fn follow(asks: Receiver<Ask>, changed: Sender<Ask>) {
    let mut following: Option<Following> = None;
    let mut last = Value::Null;
    let mut due: Option<(Instant, Instant)> = None; // when to report, and by when at the latest
    loop {
        let next = match due {
            Some((when, _)) => asks.recv_timeout(when.saturating_duration_since(Instant::now())).ok(),
            None => match asks.recv() {
                Ok(ask) => Some(ask),
                Err(_) => return,
            },
        };
        match next {
            Some(Ask::Wanted(true)) => {
                if following.is_none() {
                    match start(&changed) {
                        Ok(started) => following = Some(started),
                        Err(error) => common::problem("players", error),
                    }
                }
                last = Value::Null; // asked, so told, changed or not
                let now = Instant::now();
                due = Some((now, now));
            }
            Some(Ask::Wanted(false)) => {
                following = None;
                due = None;
            }
            Some(Ask::Command(id, what)) => match command(&id, &what) {
                Ok(true) => {}
                Ok(false) => common::problem("player", format!("{id} didn't {what}")),
                Err(error) => common::problem("player", error),
            },
            Some(Ask::Changed) if following.is_some() => {
                let now = Instant::now();
                let by = due.map_or(now + AT_MOST, |(_, by)| by);
                due = Some(((now + SETTLE).min(by), by));
            }
            _ => {}
        }
        if due.is_some_and(|(when, _)| when <= Instant::now()) {
            due = None;
            if let Some(following) = following.as_mut() {
                match look(following, &changed) {
                    Ok(list) => {
                        if list != last {
                            say(json!({"on": "players", "players": list}));
                            last = list;
                        }
                    }
                    Err(error) => common::problem("players", error),
                }
            }
        }
    }
}
