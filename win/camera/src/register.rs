//! The filter written down for this user only (HKCU\Software\Classes): its class, and its place
//! among the video input devices. Its name is what Handset put in HKCU\Software\Handset\Camera.
//! A 32-bit build's writes are turned to the 32-bit view by Windows.

use std::ffi::c_void;

use windows::Win32::Foundation::{E_FAIL, ERROR_FILE_NOT_FOUND, ERROR_SUCCESS, HMODULE, S_OK};
use windows::Win32::System::LibraryLoader::GetModuleFileNameW;
use windows::Win32::System::Registry::{HKEY_CURRENT_USER, REG_SZ, RRF_RT_REG_SZ, RegDeleteTreeW, RegGetValueW, RegSetKeyValueW};
use windows_core::{HRESULT, PCWSTR, w};

const CLASS: &str = r"Software\Classes\CLSID\{DAF84E18-D64F-4C30-BA9B-619C05E581D5}";
const DEVICE: &str = r"Software\Classes\CLSID\{860BB310-5D01-11D0-BD3B-00A0C911CE86}\Instance\{DAF84E18-D64F-4C30-BA9B-619C05E581D5}";
const CLSID_TEXT: &str = "{DAF84E18-D64F-4C30-BA9B-619C05E581D5}";

fn wide(text: &str) -> Vec<u16> {
    text.encode_utf16().chain([0]).collect()
}

/// The camera's name, as apps list it.
pub fn name() -> String {
    let mut text = [0u16; 256];
    let mut bytes = size_of_val(&text) as u32;
    let read = unsafe {
        RegGetValueW(
            HKEY_CURRENT_USER,
            w!(r"Software\Handset\Camera"),
            w!("Name"),
            RRF_RT_REG_SZ,
            None,
            Some(text.as_mut_ptr().cast::<c_void>()),
            Some(&mut bytes),
        )
    };
    let text = String::from_utf16_lossy(&text[..(bytes as usize / 2).saturating_sub(1).min(255)]);
    if read == ERROR_SUCCESS && !text.is_empty() { text } else { "Handset camera".into() }
}

fn set(key: &str, value: Option<&str>, data: &str) -> bool {
    let (key, data) = (wide(key), wide(data));
    let value = value.map(wide);
    let value = value.as_ref().map_or(PCWSTR::null(), |v| PCWSTR(v.as_ptr()));
    unsafe {
        RegSetKeyValueW(HKEY_CURRENT_USER, PCWSTR(key.as_ptr()), value, REG_SZ.0, Some(data.as_ptr().cast()), (data.len() * 2) as u32)
            == ERROR_SUCCESS
    }
}

pub fn register(module: *mut c_void) -> HRESULT {
    let mut path = [0u16; 1024];
    let length = unsafe { GetModuleFileNameW(Some(HMODULE(module)), &mut path) } as usize;
    if length == 0 || length >= path.len() {
        return E_FAIL;
    }
    let path = String::from_utf16_lossy(&path[..length]);
    let name = name();
    let server = format!(r"{CLASS}\InprocServer32");
    let ok = set(CLASS, None, &name)
        && set(&server, None, &path)
        && set(&server, Some("ThreadingModel"), "Both")
        && set(DEVICE, Some("FriendlyName"), &name)
        && set(DEVICE, Some("CLSID"), CLSID_TEXT);
    if ok { S_OK } else { E_FAIL }
}

pub fn unregister() -> HRESULT {
    let mut all = S_OK;
    for key in [DEVICE, CLASS] {
        let key = wide(key);
        let gone = unsafe { RegDeleteTreeW(HKEY_CURRENT_USER, PCWSTR(key.as_ptr())) };
        if gone != ERROR_SUCCESS && gone != ERROR_FILE_NOT_FOUND {
            all = E_FAIL;
        }
    }
    all
}
