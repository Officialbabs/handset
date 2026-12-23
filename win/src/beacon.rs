//! A Bluetooth advertisement with one service's data, for Quick Share's phones to wake to.

use serde_json::Value;
use windows::Devices::Bluetooth::Advertisement::{
    BluetoothLEAdvertisementDataSection, BluetoothLEAdvertisementPublisher,
    BluetoothLEAdvertisementPublisherStatus as Status, BluetoothLEAdvertisementPublisherStatusChangedEventArgs,
};
use windows::Devices::Bluetooth::{BluetoothAdapter, BluetoothError};
use windows::Foundation::TypedEventHandler;
use windows::Security::Cryptography::CryptographicBuffer;
use windows::core::{Ref, Result};

use crate::common;

const SERVICE_DATA: u8 = 0x16;

pub fn has_low_energy() -> bool {
    BluetoothAdapter::GetDefaultAsync()
        .and_then(|a| a.join())
        .and_then(|a| a.IsLowEnergySupported())
        .unwrap_or(false)
}

#[derive(Default)]
pub struct Beacon {
    publisher: Option<BluetoothLEAdvertisementPublisher>,
}

impl Beacon {
    pub fn asked(&mut self, command: &Value) -> Result<()> {
        self.stop();
        if !common::yes(command, "wanted") {
            return Ok(());
        }
        let uuid = u16::from_str_radix(common::text(command, "uuid"), 16);
        let data = common::unhex(common::text(command, "data"));
        let (Ok(uuid), Some(data)) = (uuid, data) else {
            common::problem("beacon", "not a service and its data");
            return Ok(());
        };
        let section: Vec<u8> = uuid.to_le_bytes().into_iter().chain(data).collect();
        let publisher = BluetoothLEAdvertisementPublisher::new()?;
        publisher.Advertisement()?.DataSections()?.Append(&BluetoothLEAdvertisementDataSection::Create(
            SERVICE_DATA,
            &CryptographicBuffer::CreateFromByteArray(&section)?,
        )?)?;
        // Start() only asks; a radio that's off or a refusal arrives here.
        publisher.StatusChanged(&TypedEventHandler::new(
            |_: Ref<BluetoothLEAdvertisementPublisher>,
             args: Ref<BluetoothLEAdvertisementPublisherStatusChangedEventArgs>| {
                let args = args.ok()?;
                if args.Status()? == Status::Aborted {
                    let why = match args.Error()? {
                        BluetoothError::RadioNotAvailable => "Bluetooth is off, or there's none".to_string(),
                        other => format!("Windows stopped it ({other:?})"),
                    };
                    common::problem("beacon", why);
                }
                Ok(())
            },
        ))?;
        publisher.Start()?;
        self.publisher = Some(publisher);
        Ok(())
    }

    pub fn stop(&mut self) {
        if let Some(publisher) = self.publisher.take() {
            let _ = publisher.Stop();
        }
    }
}
