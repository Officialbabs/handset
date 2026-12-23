//! The local network, for the systems with no service of their own that Handset can ask (Linux has
//! Avahi): what's announced on it, and announcing Handset's own, for Quick Share.
//!
//!     handset-ios network      commands on standard input, a JSON object a line, till it ends:
//!         {"op":"browse","kind":"_http._tcp"}          services of a kind, as they come and go
//!         {"op":"announce","kind","name","port","text":{key: value}}   one of this computer's
//!         {"op":"withdraw","kind","name"}
//!     and on standard output:
//!         {"event":"found","kind","name","addresses":[…],"port","text"}   again when any changes
//!         {"event":"lost","kind","name"}, {"event":"announced","name"}, {"event":"error","op","message"}
//!
//!     handset-ios networks     the IPv4 networks this computer is on: {"networks":["192.168.1.7/24"]}

use std::collections::HashMap;
use std::io::{BufRead, Write};

use mdns_sd::{IfKind, ServiceDaemon, ServiceEvent, ServiceInfo};
use serde_json::{Value, json};

use crate::Fallible;

fn tell(event: Value) {
    let mut out = std::io::stdout().lock();
    let _ = writeln!(out, "{event}").and_then(|()| out.flush());
}

/// A service's own name, out of its whole one ("Ada._http._tcp.local.").
fn own_name<'a>(whole: &'a str, kind: &str) -> &'a str {
    whole.strip_suffix(&format!(".{kind}")).unwrap_or(whole)
}

pub fn networks() -> Fallible<()> {
    let on: Vec<String> = if_addrs::get_if_addrs()?
        .into_iter()
        .filter(|i| !i.is_loopback() && !i.is_link_local())
        .filter_map(|i| match i.addr {
            if_addrs::IfAddr::V4(v4) => Some(format!("{}/{}", v4.ip, v4.prefixlen)),
            if_addrs::IfAddr::V6(_) => None,
        })
        .collect();
    tell(json!({"networks": on}));
    Ok(())
}

pub fn serve() -> Fallible<()> {
    let daemon = ServiceDaemon::new()?;
    // Seen by its own computer's other programs through the network, never through the loopback.
    let _ = daemon.disable_interface(IfKind::LoopbackV4);
    let _ = daemon.disable_interface(IfKind::LoopbackV6);
    for line in std::io::stdin().lock().lines() {
        let Ok(command) = serde_json::from_str::<Value>(&line?) else { continue };
        let op = command.get("op").and_then(Value::as_str).unwrap_or("").to_string();
        if let Err(why) = work(&daemon, &op, &command) {
            tell(json!({"event": "error", "op": op, "message": why.to_string()}));
        }
    }
    // Everything announced is taken back before it goes, so nobody finds what isn't there.
    if let Ok(gone) = daemon.shutdown() {
        let _ = gone.recv_timeout(std::time::Duration::from_secs(1));
    }
    Ok(())
}

fn work(daemon: &ServiceDaemon, op: &str, command: &Value) -> Fallible<()> {
    let word = |key: &str| command.get(key).and_then(Value::as_str).ok_or(format!("no {key}"));
    let said = word("kind")?.to_string();
    let kind = format!("{said}.local.");
    match op {
        "browse" => {
            let events = daemon.browse(&kind)?;
            std::thread::spawn(move || {
                while let Ok(event) = events.recv() {
                    match event {
                        ServiceEvent::ServiceResolved(info) => {
                            let mut addresses: Vec<String> = info.get_addresses().iter().map(|a| a.to_string()).collect();
                            addresses.sort_by_key(|a| (a.contains(':'), a.starts_with("fe80"), a.clone()));
                            let text: HashMap<&str, &str> =
                                info.get_properties().iter().map(|p| (p.key(), p.val_str())).collect();
                            tell(json!({"event": "found", "kind": said, "name": own_name(info.get_fullname(), &kind),
                                        "addresses": addresses, "port": info.get_port(), "text": text}));
                        }
                        ServiceEvent::ServiceRemoved(_, whole) => {
                            tell(json!({"event": "lost", "kind": said, "name": own_name(&whole, &kind)}));
                        }
                        ServiceEvent::SearchStopped(_) => break,
                        _ => {}
                    }
                }
            });
        }
        "announce" => {
            let name = word("name")?;
            let port = command.get("port").and_then(Value::as_u64).and_then(|p| u16::try_from(p).ok()).ok_or("no port")?;
            let text: HashMap<String, String> = command
                .get("text")
                .and_then(Value::as_object)
                .map(|t| t.iter().filter_map(|(k, v)| Some((k.clone(), v.as_str()?.to_string()))).collect())
                .unwrap_or_default();
            // A host name of its own: the computer's real one belongs to its system's own service.
            let host = format!("handset-{}.local.", uuid::Uuid::new_v4().simple());
            daemon.register(ServiceInfo::new(&kind, name, &host, "", port, text)?.enable_addr_auto())?;
            tell(json!({"event": "announced", "name": name}));
        }
        "withdraw" => {
            let whole = format!("{}.{kind}", word("name")?);
            if let Ok(done) = daemon.unregister(&whole) {
                let _ = done.recv_timeout(std::time::Duration::from_secs(1));
            }
        }
        other => return Err(format!("{other}?").into()),
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::own_name;

    #[test]
    fn a_services_own_name() {
        assert_eq!(own_name("Ada's Mac._http._tcp.local.", "_http._tcp.local."), "Ada's Mac");
        assert_eq!(own_name("odd", "_http._tcp.local."), "odd");
    }
}
