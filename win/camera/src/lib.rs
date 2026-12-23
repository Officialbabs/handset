//! A phone's camera as a webcam on Windows: a DirectShow capture source that shows the frames
//! Handset writes into shared memory (handset/wincam.py), black while nothing comes.
//!
//! DirectShow, not Media Foundation's virtual camera: its filter registers for one user, with no
//! administrator. Apps that list cameras through DirectShow see it; those that only ask Windows'
//! frame server (the Camera app) don't.
//!
//! The shared memory, `Local\HandsetCamera`, all little-endian (wincam.py has the same):
//!
//!     0  u32  magic "HCAM"        4  u32  version (1)
//!     8  u32  width              12  u32  height
//!    16  u64  frames written     the newest is in slot (frames & 1)
//!    24  u64  when it was written (GetTickCount64, ms)
//!    32  u64  watched: when a filter last streamed (same clock), 0 before any
//!    40  ..   nothing, up to 64
//!    64  slot 0, then slot 1: width * height * 2 bytes each, YUY2
//!
//! The writer fills the slot that isn't the newest, then counts it; a reader takes the newest and
//! looks at the count again, so a frame is never shown half written.

#![cfg(windows)]
#![allow(non_snake_case)]

mod filter;
mod register;
mod source;

use std::ffi::c_void;
use std::sync::atomic::{AtomicIsize, AtomicPtr, Ordering};

use windows::Win32::Foundation::{CLASS_E_CLASSNOTAVAILABLE, CLASS_E_NOAGGREGATION, E_POINTER, HINSTANCE, S_FALSE, S_OK};
use windows::Win32::System::Com::{IClassFactory, IClassFactory_Impl};
use windows_core::{BOOL, GUID, HRESULT, IUnknown, Interface, Ref, implement};

/// The filter's class.
pub const CLSID_CAMERA: GUID = GUID::from_u128(0xdaf84e18_d64f_4c30_ba9b_619c05e581d5);

/// What of ours is alive, so the DLL stays while any is.
static LIVE: AtomicIsize = AtomicIsize::new(0);
static MODULE: AtomicPtr<c_void> = AtomicPtr::new(std::ptr::null_mut());

pub struct Alive;

impl Alive {
    pub fn new() -> Self {
        LIVE.fetch_add(1, Ordering::SeqCst);
        Alive
    }
}

impl Drop for Alive {
    fn drop(&mut self) {
        LIVE.fetch_sub(1, Ordering::SeqCst);
    }
}

#[unsafe(no_mangle)]
extern "system" fn DllMain(module: HINSTANCE, reason: u32, _: *mut c_void) -> BOOL {
    if reason == 1 {
        MODULE.store(module.0, Ordering::SeqCst);
    }
    true.into()
}

#[implement(IClassFactory)]
struct Factory {
    _alive: Alive,
}

impl IClassFactory_Impl for Factory_Impl {
    fn CreateInstance(&self, outer: Ref<'_, IUnknown>, iid: *const GUID, out: *mut *mut c_void) -> windows_core::Result<()> {
        if out.is_null() {
            return Err(E_POINTER.into());
        }
        unsafe { *out = std::ptr::null_mut() };
        if !outer.is_null() {
            return Err(CLASS_E_NOAGGREGATION.into());
        }
        let filter = filter::create();
        unsafe { filter.query(iid, out).ok() }
    }

    fn LockServer(&self, lock: BOOL) -> windows_core::Result<()> {
        LIVE.fetch_add(if lock.as_bool() { 1 } else { -1 }, Ordering::SeqCst);
        Ok(())
    }
}

#[unsafe(no_mangle)]
unsafe extern "system" fn DllGetClassObject(class: *const GUID, iid: *const GUID, out: *mut *mut c_void) -> HRESULT {
    if class.is_null() || iid.is_null() || out.is_null() {
        return E_POINTER;
    }
    unsafe {
        *out = std::ptr::null_mut();
        if *class != CLSID_CAMERA {
            return CLASS_E_CLASSNOTAVAILABLE;
        }
        let factory: IClassFactory = Factory { _alive: Alive::new() }.into();
        factory.query(iid, out)
    }
}

#[unsafe(no_mangle)]
extern "system" fn DllCanUnloadNow() -> HRESULT {
    if LIVE.load(Ordering::SeqCst) > 0 { S_FALSE } else { S_OK }
}

#[unsafe(no_mangle)]
extern "system" fn DllRegisterServer() -> HRESULT {
    register::register(MODULE.load(Ordering::SeqCst))
}

#[unsafe(no_mangle)]
extern "system" fn DllUnregisterServer() -> HRESULT {
    register::unregister()
}
