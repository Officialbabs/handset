//! An iPhone paired with this computer: its notification service (ANCS) and media service (AMS),
//! found, subscribed to and carried both ways as bytes; what they mean is ancs.py's and ams.py's.
//! One thread does it all, so a characteristic is never written to twice at once.

use std::sync::mpsc::{Receiver, RecvTimeoutError, Sender, channel};
use std::time::{Duration, Instant};

use serde_json::{Value, json};
use windows::Devices::Bluetooth::GenericAttributeProfile::{
    GattCharacteristic, GattCharacteristicProperties, GattClientCharacteristicConfigurationDescriptorValue as Notify,
    GattCommunicationStatus, GattDeviceService, GattSession, GattValueChangedEventArgs, GattWriteOption,
};
use windows::Devices::Bluetooth::{BluetoothCacheMode, BluetoothConnectionStatus, BluetoothLEDevice};
use windows::Devices::Enumeration::DeviceInformation;
use windows::Foundation::TypedEventHandler;
use windows::Security::Cryptography::CryptographicBuffer;
use windows::Storage::Streams::IBuffer;
use windows::core::{Array, GUID, IInspectable, Ref, Result};

use crate::common::{self, say};

const ANCS: GUID = GUID::from_u128(0x7905f431_b5ce_4e99_a40f_4b1e122d00d0);
const AMS: GUID = GUID::from_u128(0x89d3502b_0f36_433a_8ef4_c502ad55f8dc);
// Subscribed to in this order: the data source must be heard before anything is announced.
const HEARD: [GUID; 4] = [
    GUID::from_u128(0x22eac6e9_24d6_4bb5_be44_b36ace7c7bfb), // ANCS data source
    GUID::from_u128(0x9fbf120d_6301_42d9_8c58_25e699a21dbd), // ANCS notification source
    GUID::from_u128(0x9b3c81d8_57b1_4a8a_b8df_0e56f7ca51c2), // AMS remote command
    GUID::from_u128(0x2f7cabce_808d_411f_9a0c_bb92ba96c102), // AMS entity update
];
const SOONEST: Duration = Duration::from_secs(5);
const LATEST: Duration = Duration::from_secs(300);

enum Ask {
    Do(Value),
    Lost,
    Near,
    Stop(Sender<()>),
}

#[derive(Default)]
pub struct Gatt {
    asks: Option<Sender<Ask>>,
}

impl Gatt {
    pub fn asked(&mut self, command: &Value) {
        let asks = self.asks.get_or_insert_with(|| {
            let (send, receive) = channel();
            let lost = send.clone();
            std::thread::spawn(move || Worker::new(lost).run(receive));
            send
        });
        let _ = asks.send(Ask::Do(command.clone()));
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

struct Link {
    device: BluetoothLEDevice,
    session: GattSession,
    services: Vec<GattDeviceService>,
    chars: Vec<GattCharacteristic>,
    listened: Vec<(GattCharacteristic, i64)>,
    tokens: (i64, i64),
}

impl Drop for Link {
    fn drop(&mut self) {
        let _ = self.device.RemoveConnectionStatusChanged(self.tokens.0);
        let _ = self.device.RemoveGattServicesChanged(self.tokens.1);
        for (characteristic, token) in &self.listened {
            let _ = characteristic.RemoveValueChanged(*token);
        }
        for service in &self.services {
            let _ = service.Close();
        }
        let _ = self.session.SetMaintainConnection(false);
        let _ = self.session.Close();
        let _ = self.device.Close();
    }
}

/// An iPhone that's away: Windows is asked to connect to it when it can, and says when it has.
struct Watch {
    device: BluetoothLEDevice,
    session: GattSession,
    token: i64,
}

impl Watch {
    /// Only for a paired device Windows remembers as having the notification service.
    fn new(id: &windows::core::HSTRING, asks: &Sender<Ask>) -> Result<Option<Watch>> {
        let device = BluetoothLEDevice::FromIdAsync(id)?.join()?;
        let known = device.GetGattServicesForUuidWithCacheModeAsync(ANCS, BluetoothCacheMode::Cached)?.join()?;
        if known.Services()?.Size()? == 0 {
            return Ok(None);
        }
        let session = GattSession::FromDeviceIdAsync(&device.BluetoothDeviceId()?)?.join()?;
        session.SetMaintainConnection(true)?;
        let near = asks.clone();
        let token = device.ConnectionStatusChanged(&TypedEventHandler::new(
            move |device: Ref<BluetoothLEDevice>, _: Ref<IInspectable>| {
                if device.ok()?.ConnectionStatus()? == BluetoothConnectionStatus::Connected {
                    let _ = near.send(Ask::Near);
                }
                Ok(())
            },
        ))?;
        Ok(Some(Watch { device, session, token }))
    }
}

impl Drop for Watch {
    fn drop(&mut self) {
        let _ = self.device.RemoveConnectionStatusChanged(self.token);
        let _ = self.session.SetMaintainConnection(false);
        let _ = self.session.Close();
        let _ = self.device.Close();
    }
}

fn bytes(buffer: &IBuffer) -> Result<Vec<u8>> {
    let mut array = Array::<u8>::new();
    CryptographicBuffer::CopyToByteArray(buffer, &mut array)?;
    Ok(array.to_vec())
}

fn address(n: u64) -> String {
    let b = n.to_be_bytes();
    b[2..].iter().map(|b| format!("{b:02X}")).collect::<Vec<_>>().join(":")
}

/// One paired device, if it has either service and is near.
fn link(id: &windows::core::HSTRING, lost: &Sender<Ask>) -> Result<Option<Link>> {
    let device = BluetoothLEDevice::FromIdAsync(id)?.join()?;
    let session = GattSession::FromDeviceIdAsync(&device.BluetoothDeviceId()?)?.join()?;
    let mut link = Link { device, session, services: Vec::new(), chars: Vec::new(), listened: Vec::new(), tokens: (0, 0) };
    // Kept by Windows from here: it connects again itself when the phone is back.
    link.session.SetMaintainConnection(true)?;
    for uuid in [ANCS, AMS] {
        let found = link.device.GetGattServicesForUuidWithCacheModeAsync(uuid, BluetoothCacheMode::Uncached)?.join()?;
        if found.Status()? != GattCommunicationStatus::Success {
            continue;
        }
        for service in found.Services()? {
            let chars = service.GetCharacteristicsWithCacheModeAsync(BluetoothCacheMode::Uncached)?.join()?;
            if chars.Status()? == GattCommunicationStatus::Success {
                link.chars.extend(chars.Characteristics()?);
            }
            link.services.push(service);
        }
    }
    if link.chars.is_empty() {
        return Ok(None);
    }

    for uuid in HEARD {
        let Some(characteristic) = link.chars.iter().find(|c| c.Uuid() == Ok(uuid)).cloned() else {
            continue;
        };
        if !characteristic.CharacteristicProperties()?.contains(GattCharacteristicProperties::Notify) {
            continue;
        }
        let name = common::uuid(uuid);
        let token = characteristic.ValueChanged(&TypedEventHandler::new(
            move |_: Ref<GattCharacteristic>, args: Ref<GattValueChangedEventArgs>| {
                let data = bytes(&args.ok()?.CharacteristicValue()?)?;
                say(json!({"on": "gatt-value", "char": name, "data": common::hex(&data)}));
                Ok(())
            },
        ))?;
        link.listened.push((characteristic.clone(), token));
        let done = characteristic.WriteClientCharacteristicConfigurationDescriptorWithResultAsync(Notify::Notify)?.join()?;
        if done.Status()? != GattCommunicationStatus::Success {
            common::problem("gatt", format!("couldn't subscribe to {}: {:?}", common::uuid(uuid), done.Status()?));
            return Ok(None);
        }
    }
    if link.listened.is_empty() {
        return Ok(None);
    }

    let gone = lost.clone();
    link.tokens.0 = link.device.ConnectionStatusChanged(&TypedEventHandler::new(
        move |device: Ref<BluetoothLEDevice>, _: Ref<IInspectable>| {
            if device.ok()?.ConnectionStatus()? == BluetoothConnectionStatus::Disconnected {
                let _ = gone.send(Ask::Lost);
            }
            Ok(())
        },
    ))?;
    let changed = lost.clone();
    link.tokens.1 = link.device.GattServicesChanged(&TypedEventHandler::new(
        move |_: Ref<BluetoothLEDevice>, _: Ref<IInspectable>| {
            let _ = changed.send(Ask::Lost);
            Ok(())
        },
    ))?;
    Ok(Some(link))
}

fn find(lost: &Sender<Ask>, away: &mut Vec<Watch>) -> Result<Option<Link>> {
    let paired = BluetoothLEDevice::GetDeviceSelectorFromPairingState(true)?;
    let found = DeviceInformation::FindAllAsyncAqsFilter(&paired)?.join()?;
    away.clear();
    for info in found {
        let id = info.Id()?;
        // One that's away, or isn't a phone, doesn't keep the next from being tried.
        if let Ok(Some(link)) = link(&id, lost) {
            away.clear();
            return Ok(Some(link));
        }
        if let Ok(Some(watch)) = Watch::new(&id, lost) {
            away.push(watch);
        }
    }
    Ok(None)
}

struct Worker {
    lost: Sender<Ask>,
    wanted: bool,
    link: Option<Link>,
    away: Vec<Watch>,
    wait: Duration,
    due: Option<Instant>,
}

impl Worker {
    fn new(lost: Sender<Ask>) -> Worker {
        Worker { lost, wanted: false, link: None, away: Vec::new(), wait: SOONEST, due: None }
    }

    fn run(mut self, asks: Receiver<Ask>) {
        loop {
            let ask = match self.due {
                Some(due) => asks.recv_timeout(due.saturating_duration_since(Instant::now())),
                None => asks.recv().map_err(|_| RecvTimeoutError::Disconnected),
            };
            match ask {
                Ok(Ask::Do(command)) => self.asked(&command),
                Ok(Ask::Lost) => {
                    if self.link.take().is_some() {
                        say(json!({"on": "gatt-gone", "why": "the phone went out of reach"}));
                        self.wait = SOONEST;
                        self.due = Some(Instant::now() + self.wait);
                    }
                }
                Ok(Ask::Near) => {
                    if self.wanted && self.link.is_none() {
                        self.due = Some(Instant::now());
                    }
                }
                Ok(Ask::Stop(done)) => {
                    drop(self.link.take());
                    self.away.clear();
                    let _ = done.send(());
                    return;
                }
                Err(RecvTimeoutError::Timeout) => {}
                Err(RecvTimeoutError::Disconnected) => return,
            }
            if self.wanted && self.link.is_none() && self.due.is_some_and(|due| due <= Instant::now()) {
                self.look();
            }
        }
    }

    fn look(&mut self) {
        match find(&self.lost, &mut self.away) {
            Ok(Some(link)) => {
                let chars: Vec<String> = link.chars.iter().filter_map(|c| c.Uuid().ok()).map(common::uuid).collect();
                let name = link.device.Name().map(|n| n.to_string()).unwrap_or_default();
                let at = link.device.BluetoothAddress().map(address).unwrap_or_default();
                self.link = Some(link);
                self.due = None;
                self.wait = SOONEST;
                say(json!({"on": "gatt-here", "address": at, "name": name, "chars": chars}));
                return;
            }
            Ok(None) => {}
            Err(error) => common::problem("gatt", error),
        }
        self.due = Some(Instant::now() + self.wait);
        self.wait = (self.wait * 2).min(LATEST);
    }

    fn asked(&mut self, command: &Value) {
        match common::text(command, "do") {
            "gatt" => {
                let wanted = common::yes(command, "wanted");
                if wanted && !self.wanted {
                    self.wait = SOONEST;
                    self.due = Some(Instant::now());
                }
                if !wanted {
                    self.due = None;
                    self.link = None;
                    self.away.clear();
                }
                self.wanted = wanted;
            }
            kind => {
                let done = self.transfer(kind == "gatt-write", command);
                let token = command.get("token").cloned().unwrap_or(Value::Null);
                let (ok, data) = match done {
                    Ok(Some(data)) => (true, data),
                    Ok(None) => (false, Vec::new()),
                    Err(error) => {
                        common::problem(kind, error);
                        (false, Vec::new())
                    }
                };
                say(json!({"on": "gatt-done", "token": token, "ok": ok, "data": common::hex(&data)}));
            }
        }
    }

    /// A write (with a response) or a read (from the phone, not Windows' memory of it); None where
    /// it couldn't be.
    fn transfer(&self, write: bool, command: &Value) -> Result<Option<Vec<u8>>> {
        let wanted = common::text(command, "char");
        let Some(characteristic) = self.link.as_ref().and_then(|link| {
            link.chars.iter().find(|c| c.Uuid().map(common::uuid).is_ok_and(|u| u == wanted))
        }) else {
            return Ok(None);
        };
        if write {
            let Some(data) = common::unhex(common::text(command, "data")) else { return Ok(None) };
            let buffer = CryptographicBuffer::CreateFromByteArray(&data)?;
            let done = characteristic
                .WriteValueWithResultAndOptionAsync(&buffer, GattWriteOption::WriteWithResponse)?
                .join()?;
            Ok((done.Status()? == GattCommunicationStatus::Success).then(Vec::new))
        } else {
            let read = characteristic.ReadValueWithCacheModeAsync(BluetoothCacheMode::Uncached)?.join()?;
            if read.Status()? != GattCommunicationStatus::Success {
                return Ok(None);
            }
            Ok(Some(bytes(&read.Value()?)?))
        }
    }
}
