//! The phones' notifications, as Windows' own. Presses and dismissals are heard while this runs,
//! which is as long as the notifications stay: they're cleared as it ends.

use std::collections::HashMap;
use std::sync::{Arc, Mutex};

use serde_json::{Value, json};
use windows::Data::Xml::Dom::XmlDocument;
use windows::Foundation::TypedEventHandler;
use windows::UI::Notifications::{
    ToastActivatedEventArgs, ToastDismissalReason, ToastDismissedEventArgs, ToastFailedEventArgs, ToastNotification,
    ToastNotificationManager, ToastNotifier,
};
use windows::core::{HSTRING, IInspectable, Interface, Ref, Result};

use crate::common::{self, say};

pub const GROUP: &str = "phones";
const BUTTONS: usize = 5; // as many as a notification holds

// Held so their events still arrive; one the person dismissed leaves, so the next of its id pops up.
type Shown = Arc<Mutex<HashMap<String, ToastNotification>>>;

pub struct Notes {
    notifier: ToastNotifier,
    shown: Shown,
}

/// A tag is short, an id needn't be.
pub fn tag(id: &str) -> String {
    let mut hash = 0xcbf2_9ce4_8422_2325u64;
    for byte in id.bytes() {
        hash = (hash ^ byte as u64).wrapping_mul(0x100_0000_01b3);
    }
    format!("{hash:016x}")
}

fn escape(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for c in text.chars() {
        match c {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '"' => out.push_str("&quot;"),
            '\'' => out.push_str("&apos;"),
            // A phone's text may hold what XML can't; the whole notification would be refused.
            '\t' | '\n' | '\r' => out.push(c),
            c if (c as u32) < 0x20 || c == '\u{fffe}' || c == '\u{ffff}' => {}
            c => out.push(c),
        }
    }
    out
}

fn file_uri(path: &str) -> String {
    let path = path.replace('%', "%25").replace('#', "%23").replace('?', "%3F").replace('\\', "/");
    format!("file:///{path}")
}

fn xml(command: &Value, quiet: bool) -> String {
    let get = |key| common::text(command, key);
    let mut xml = String::from("<toast launch=\"default\" activationType=\"foreground\"");
    if common::yes(command, "urgent") {
        xml.push_str(" scenario=\"urgent\"");
    }
    xml.push_str("><visual><binding template=\"ToastGeneric\">");
    for line in [get("title"), get("text")] {
        xml.push_str(&format!("<text>{}</text>", escape(line)));
    }
    if !get("app").is_empty() {
        xml.push_str(&format!("<text placement=\"attribution\">{}</text>", escape(get("app"))));
    }
    if !get("icon").is_empty() {
        xml.push_str(&format!("<image placement=\"appLogoOverride\" src=\"{}\"/>", escape(&file_uri(get("icon")))));
    }
    xml.push_str("</binding></visual>");
    let buttons = command.get("buttons").and_then(Value::as_array);
    if let Some(buttons) = buttons.filter(|b| !b.is_empty()) {
        xml.push_str("<actions>");
        for button in buttons.iter().take(BUTTONS) {
            let part = |i| button.get(i).and_then(Value::as_str).unwrap_or("");
            xml.push_str(&format!(
                "<action content=\"{}\" arguments=\"{}\" activationType=\"foreground\"/>",
                escape(part(1)),
                escape(part(0))
            ));
        }
        xml.push_str("</actions>");
    }
    if quiet {
        xml.push_str("<audio silent=\"true\"/>");
    }
    xml.push_str("</toast>");
    xml
}

impl Notes {
    pub fn new() -> Result<Notes> {
        let id = HSTRING::from(common::app_id());
        let notifier = ToastNotificationManager::CreateToastNotifierWithId(&id)?;
        // Tried, not guessed from the version: a server without notifications fails here.
        ToastNotificationManager::History()?.GetHistoryWithId(&id)?;
        Ok(Notes { notifier, shown: Shown::default() })
    }

    pub fn show(&mut self, command: &Value) -> Result<()> {
        let id = common::text(command, "id").to_string();
        let quiet = self.shown.lock().is_ok_and(|shown| shown.contains_key(&id));
        let document = XmlDocument::new()?;
        document.LoadXml(&HSTRING::from(xml(command, quiet)))?;
        let toast = ToastNotification::CreateToastNotification(&document)?;
        toast.SetTag(&HSTRING::from(tag(&id)))?;
        toast.SetGroup(&HSTRING::from(GROUP))?;
        toast.SetSuppressPopup(quiet)?;

        let pressed = id.clone();
        toast.Activated(&TypedEventHandler::new(move |_: Ref<ToastNotification>, args: Ref<IInspectable>| {
            let button = args
                .as_ref()
                .and_then(|a| a.cast::<ToastActivatedEventArgs>().ok())
                .and_then(|a| a.Arguments().ok())
                .map(|a| a.to_string())
                .unwrap_or_default();
            let button = if button.is_empty() { "default".into() } else { button };
            say(json!({"on": "note-pressed", "id": pressed, "button": button}));
            Ok(())
        }))?;

        let (closed, shown) = (id.clone(), self.shown.clone());
        toast.Dismissed(&TypedEventHandler::new(
            move |_: Ref<ToastNotification>, args: Ref<ToastDismissedEventArgs>| {
                // Timed out is only the pop-up leaving: it's still in the list. Hidden is our doing.
                if args.ok()?.Reason()? == ToastDismissalReason::UserCanceled {
                    if let Ok(mut shown) = shown.lock() {
                        shown.remove(&closed);
                    }
                    say(json!({"on": "note-closed", "id": closed}));
                }
                Ok(())
            },
        ))?;

        toast.Failed(&TypedEventHandler::new(|_: Ref<ToastNotification>, args: Ref<ToastFailedEventArgs>| {
            common::problem("note", args.ok()?.ErrorCode()?.message());
            Ok(())
        }))?;

        self.notifier.Show(&toast)?;
        if let Ok(mut shown) = self.shown.lock() {
            shown.insert(id, toast);
        }
        Ok(())
    }

    pub fn gone(&mut self, id: &str) -> Result<()> {
        if let Ok(mut shown) = self.shown.lock() {
            shown.remove(id);
        }
        ToastNotificationManager::History()?.RemoveGroupedTagWithId(
            &HSTRING::from(tag(id)),
            &HSTRING::from(GROUP),
            &HSTRING::from(common::app_id()),
        )
    }

    pub fn clear(&mut self) {
        if let Ok(mut shown) = self.shown.lock() {
            shown.clear();
        }
        if let Ok(history) = ToastNotificationManager::History() {
            let _ = history.ClearWithId(&HSTRING::from(common::app_id()));
        }
    }
}
