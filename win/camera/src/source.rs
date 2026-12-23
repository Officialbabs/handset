//! Handset's frames out of the shared memory (its layout: lib.rs).

use std::sync::atomic::{Ordering, fence};

use windows::Win32::Foundation::{CloseHandle, HANDLE};
use windows::Win32::System::Memory::{FILE_MAP_ALL_ACCESS, MEMORY_MAPPED_VIEW_ADDRESS, MapViewOfFile, OpenFileMappingW, UnmapViewOfFile};
use windows::Win32::System::SystemInformation::GetTickCount64;
use windows_core::w;

pub const WIDTH: usize = 1280;
pub const HEIGHT: usize = 720;
pub const FRAME: usize = WIDTH * HEIGHT * 2;
const HEADER: usize = 64;
const MAGIC: u32 = u32::from_le_bytes(*b"HCAM");
const STALE_MS: u64 = 1000;

pub struct Source {
    mapping: Option<(HANDLE, *mut u8)>,
    looked: u64,
}

impl Source {
    pub fn new() -> Self {
        Source { mapping: None, looked: 0 }
    }

    /// Handset may start after the app has opened the camera: looked for again twice a second.
    fn open(&mut self, now: u64) -> Option<*mut u8> {
        if let Some((_, view)) = self.mapping {
            return Some(view);
        }
        if now - self.looked < 500 {
            return None;
        }
        self.looked = now;
        unsafe {
            let handle = OpenFileMappingW(FILE_MAP_ALL_ACCESS.0, false, w!(r"Local\HandsetCamera")).ok()?;
            let view = MapViewOfFile(handle, FILE_MAP_ALL_ACCESS, 0, 0, HEADER + 2 * FRAME).Value.cast::<u8>();
            if view.is_null() {
                let _ = CloseHandle(handle);
                return None;
            }
            self.mapping = Some((handle, view));
            Some(view)
        }
    }

    /// Says an app is watching, and puts the newest frame in `out` (black when there's none, or
    /// it's old). One overtaken while it was copied leaves `out` as it was.
    pub fn read(&mut self, out: &mut [u8]) {
        let now = unsafe { GetTickCount64() };
        let Some(view) = self.open(now) else { return black(out) };
        unsafe {
            let u32_at = |at: usize| view.add(at).cast::<u32>().read_volatile();
            let u64_at = |at: usize| view.add(at).cast::<u64>().read_volatile();
            if u32_at(0) != MAGIC || u32_at(4) != 1 || u32_at(8) as usize != WIDTH || u32_at(12) as usize != HEIGHT {
                return black(out);
            }
            view.add(32).cast::<u64>().write_volatile(now);
            let written = u64_at(24);
            if written == 0 || now.saturating_sub(written) > STALE_MS {
                return black(out);
            }
            for _ in 0..3 {
                let frames = u64_at(16);
                fence(Ordering::Acquire);
                std::ptr::copy_nonoverlapping(view.add(HEADER + (frames & 1) as usize * FRAME), out.as_mut_ptr(), FRAME);
                fence(Ordering::Acquire);
                if u64_at(16) == frames {
                    return;
                }
            }
        }
    }
}

impl Drop for Source {
    fn drop(&mut self) {
        if let Some((handle, view)) = self.mapping.take() {
            unsafe {
                let _ = UnmapViewOfFile(MEMORY_MAPPED_VIEW_ADDRESS { Value: view.cast() });
                let _ = CloseHandle(handle);
            }
        }
    }
}

/// YUY2's black, narrow range.
pub fn black(out: &mut [u8]) {
    for pair in out.chunks_exact_mut(2) {
        pair[0] = 16;
        pair[1] = 128;
    }
}
