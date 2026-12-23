//! The filter and its one output pin, 1280x720 YUY2 at 30 frames a second, pushed to whatever is
//! connected from a thread of its own.

use std::ffi::c_void;
use std::mem::ManuallyDrop;
use std::sync::atomic::{AtomicBool, AtomicI64, AtomicPtr, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use windows::Win32::Foundation::{E_FAIL, E_INVALIDARG, E_NOTIMPL, E_OUTOFMEMORY, E_POINTER, RECT, S_FALSE, S_OK};
use windows::Win32::Graphics::Gdi::BITMAPINFOHEADER;
use windows::Win32::Media::DirectShow::*;
use windows::Win32::Media::IReferenceClock;
use windows::Win32::Media::KernelStreaming::*;
use windows::Win32::Media::MediaFoundation::*;
use windows::Win32::System::Com::{
    CLSCTX_INPROC_SERVER, COINIT_MULTITHREADED, CoCreateInstance, CoInitializeEx, CoTaskMemAlloc, CoTaskMemFree, CoUninitialize, IPersist_Impl,
};
use windows_core::{GUID, HRESULT, IUnknown, IUnknownImpl, Interface, OutRef, PCWSTR, PWSTR, Ref, Result, implement};

use crate::source::{FRAME, HEIGHT, Source, WIDTH, black};
use crate::{Alive, CLSID_CAMERA, register};

const INTERVAL: i64 = 10_000_000 / 30;

const MEDIA_VIDEO: GUID = GUID::from_u128(0x73646976_0000_0010_8000_00aa00389b71);
const SUBTYPE_YUY2: GUID = GUID::from_u128(0x32595559_0000_0010_8000_00aa00389b71);
const FORMAT_VIDEO: GUID = GUID::from_u128(0x05589f80_c356_11ce_bf01_00aa0055595a);
const MEMORY_ALLOCATOR: GUID = GUID::from_u128(0x1e651cc0_b199_11d0_8212_00c04fc32c45);
const PIN_SET: GUID = GUID::from_u128(0x9b00f101_1567_11d1_b3f1_00aa003761c5);
const CATEGORY_CAPTURE: GUID = GUID::from_u128(0xfb6c4281_0353_11d1_905f_0000c0cc16ba);

const ALREADY_CONNECTED: HRESULT = HRESULT(0x80040204u32 as i32);
const NOT_CONNECTED: HRESULT = HRESULT(0x80040209u32 as i32);
const NOT_FOUND: HRESULT = HRESULT(0x80040216u32 as i32);
const NOT_STOPPED: HRESULT = HRESULT(0x80040224u32 as i32);
const TYPE_NOT_ACCEPTED: HRESULT = HRESULT(0x8004022Au32 as i32);
const NO_CLOCK: HRESULT = HRESULT(0x80040213u32 as i32);
const PROP_SET_UNSUPPORTED: HRESULT = HRESULT(0x80070492u32 as i32);
const PROP_ID_UNSUPPORTED: HRESULT = HRESULT(0x80070490u32 as i32);

#[derive(Default)]
struct Inner {
    /// Not counted: the graph outlives its filters.
    graph: usize,
    clock: Option<IReferenceClock>,
    state: i32,
    peer: Option<IPin>,
    input: Option<IMemInputPin>,
    allocator: Option<IMemAllocator>,
    thread: Option<JoinHandle<()>>,
}

// The COM pointers in it are free-threaded, as DirectShow's are.
unsafe impl Send for Inner {}

/// What the filter, its pin and the streaming thread all hold.
#[derive(Default)]
struct Shared {
    inner: Mutex<Inner>,
    /// The filter, not counted (it holds the pin, the pin asks for it); null once it's gone.
    filter: AtomicPtr<c_void>,
    stop: AtomicBool,
    running: AtomicBool,
    start: AtomicI64,
}

fn filter_of(shared: &Shared) -> Option<IBaseFilter> {
    let raw = shared.filter.load(Ordering::SeqCst);
    unsafe { IBaseFilter::from_raw_borrowed(&raw).cloned() }
}

pub fn create() -> IUnknown {
    let shared = Arc::new(Shared::default());
    let pin: IPin = Pin { shared: shared.clone(), _alive: Alive::new() }.into();
    let filter: IBaseFilter = Filter { shared: shared.clone(), pin, _alive: Alive::new() }.into();
    shared.filter.store(filter.as_raw(), Ordering::SeqCst);
    filter.into()
}

// -- media types

fn header() -> VIDEOINFOHEADER {
    let all = RECT { left: 0, top: 0, right: WIDTH as i32, bottom: HEIGHT as i32 };
    VIDEOINFOHEADER {
        rcSource: all,
        rcTarget: all,
        dwBitRate: (FRAME * 8 * 30) as u32,
        dwBitErrorRate: 0,
        AvgTimePerFrame: INTERVAL,
        bmiHeader: BITMAPINFOHEADER {
            biSize: size_of::<BITMAPINFOHEADER>() as u32,
            biWidth: WIDTH as i32,
            biHeight: HEIGHT as i32,
            biPlanes: 1,
            biBitCount: 16,
            biCompression: u32::from_le_bytes(*b"YUY2"),
            biSizeImage: FRAME as u32,
            ..Default::default()
        },
    }
}

/// Our one format, the caller's to free (as DirectShow has it).
fn media_type() -> Result<*mut AM_MEDIA_TYPE> {
    unsafe {
        let format = CoTaskMemAlloc(size_of::<VIDEOINFOHEADER>()).cast::<VIDEOINFOHEADER>();
        let media = CoTaskMemAlloc(size_of::<AM_MEDIA_TYPE>()).cast::<AM_MEDIA_TYPE>();
        if format.is_null() || media.is_null() {
            return Err(E_OUTOFMEMORY.into());
        }
        format.write(header());
        media.write(AM_MEDIA_TYPE {
            majortype: MEDIA_VIDEO,
            subtype: SUBTYPE_YUY2,
            bFixedSizeSamples: true.into(),
            bTemporalCompression: false.into(),
            lSampleSize: FRAME as u32,
            formattype: FORMAT_VIDEO,
            pUnk: ManuallyDrop::new(None),
            cbFormat: size_of::<VIDEOINFOHEADER>() as u32,
            pbFormat: format.cast(),
        });
        Ok(media)
    }
}

fn delete_media_type(media: *mut AM_MEDIA_TYPE) {
    unsafe {
        if !media.is_null() {
            CoTaskMemFree(Some((*media).pbFormat.cast_const().cast()));
            ManuallyDrop::drop(&mut (*media).pUnk);
            CoTaskMemFree(Some(media.cast_const().cast()));
        }
    }
}

/// Whether a type asked for, whole or in part, is ours.
fn accepts(media: *const AM_MEDIA_TYPE) -> bool {
    let Some(media) = (unsafe { media.as_ref() }) else { return true };
    let any = GUID::zeroed();
    if (media.majortype != any && media.majortype != MEDIA_VIDEO) || (media.subtype != any && media.subtype != SUBTYPE_YUY2) {
        return false;
    }
    if media.formattype == FORMAT_VIDEO && !media.pbFormat.is_null() && media.cbFormat as usize >= size_of::<VIDEOINFOHEADER>() {
        let video = unsafe { media.pbFormat.cast::<VIDEOINFOHEADER>().read_unaligned() };
        return video.bmiHeader.biWidth == WIDTH as i32 && video.bmiHeader.biHeight.unsigned_abs() == HEIGHT as u32;
    }
    true
}

// -- the filter

#[implement(IBaseFilter, IAMFilterMiscFlags)]
struct Filter {
    shared: Arc<Shared>,
    pin: IPin,
    _alive: Alive,
}

impl Drop for Filter {
    fn drop(&mut self) {
        self.shared.filter.store(std::ptr::null_mut(), Ordering::SeqCst);
        halt(&self.shared);
        // A connection still standing holds the pin and is held by it: let go.
        let mut inner = self.shared.inner.lock().unwrap();
        let held = (inner.peer.take(), inner.input.take(), inner.allocator.take(), inner.clock.take());
        drop(inner);
        drop(held);
    }
}

/// The streaming thread ended and waited for.
fn halt(shared: &Shared) {
    shared.stop.store(true, Ordering::SeqCst);
    let (thread, allocator) = {
        let mut inner = shared.inner.lock().unwrap();
        inner.state = State_Stopped.0;
        (inner.thread.take(), inner.allocator.clone())
    };
    // Lets the thread out of a wait for a buffer.
    if let Some(allocator) = allocator {
        unsafe {
            let _ = allocator.Decommit();
        }
    }
    if let Some(thread) = thread {
        let _ = thread.join();
    }
}

/// COM pointers that are free-threaded by DirectShow's rules, carried to the thread.
struct Carried(IMemInputPin, IMemAllocator);
unsafe impl Send for Carried {}

fn begin(shared: &Arc<Shared>) -> Result<()> {
    let mut inner = shared.inner.lock().unwrap();
    if inner.thread.is_some() {
        return Ok(());
    }
    let (Some(input), Some(allocator)) = (inner.input.clone(), inner.allocator.clone()) else { return Ok(()) };
    unsafe { allocator.Commit()? };
    shared.stop.store(false, Ordering::SeqCst);
    let carried = Carried(input, allocator);
    let shared = shared.clone();
    inner.thread = Some(std::thread::spawn(move || stream(&shared, carried)));
    Ok(())
}

fn stream(shared: &Shared, carried: Carried) {
    let Carried(input, allocator) = { carried };
    let _ = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) };
    let mut source = Source::new();
    let mut frame = vec![0u8; FRAME];
    black(&mut frame);
    let period = Duration::from_nanos(1_000_000_000 / 30);
    let mut due = Instant::now();
    let mut next_time = 0i64;
    while !shared.stop.load(Ordering::SeqCst) {
        let now = Instant::now();
        if due > now {
            std::thread::sleep(due - now);
        } else if now - due > period * 3 {
            due = now; // held up: don't hurry to catch up
        }
        due += period;
        source.read(&mut frame);

        let mut sample = None;
        if unsafe { allocator.GetBuffer(&mut sample, None, None, 0) }.is_err() {
            std::thread::sleep(Duration::from_millis(5));
            continue;
        }
        let Some(sample) = sample else { continue };
        unsafe {
            let size = sample.GetSize().max(0) as usize;
            let Ok(to) = sample.GetPointer() else { continue };
            if size < FRAME {
                continue;
            }
            std::ptr::copy_nonoverlapping(frame.as_ptr(), to, FRAME);
            let _ = sample.SetActualDataLength(FRAME as i32);

            // Timed by the graph's clock while it runs, one frame after another.
            let clock = shared.inner.lock().unwrap().clock.clone();
            let mut at = next_time;
            if shared.running.load(Ordering::SeqCst) {
                if let Some(Ok(time)) = clock.map(|c| c.GetTime()) {
                    at = (time - shared.start.load(Ordering::SeqCst)).max(next_time);
                }
            }
            next_time = at + INTERVAL;
            let _ = sample.SetTime(Some(&at), Some(&next_time));
            let _ = sample.SetSyncPoint(true);
            // Refused while flushing or stopping: the loop's own flag says when to end.
            let _ = input.Receive(&sample);
        }
    }
    drop((input, allocator));
    unsafe { CoUninitialize() };
}

impl IPersist_Impl for Filter_Impl {
    fn GetClassID(&self) -> Result<GUID> {
        Ok(CLSID_CAMERA)
    }
}

impl IMediaFilter_Impl for Filter_Impl {
    fn Stop(&self) -> Result<()> {
        self.shared.running.store(false, Ordering::SeqCst);
        halt(&self.shared);
        Ok(())
    }

    fn Pause(&self) -> Result<()> {
        self.shared.running.store(false, Ordering::SeqCst);
        begin(&self.shared)?;
        self.shared.inner.lock().unwrap().state = State_Paused.0;
        Ok(())
    }

    fn Run(&self, start: i64) -> Result<()> {
        self.shared.start.store(start, Ordering::SeqCst);
        begin(&self.shared)?;
        self.shared.running.store(true, Ordering::SeqCst);
        self.shared.inner.lock().unwrap().state = State_Running.0;
        Ok(())
    }

    fn GetState(&self, _: u32) -> Result<FILTER_STATE> {
        Ok(FILTER_STATE(self.shared.inner.lock().unwrap().state))
    }

    fn SetSyncSource(&self, clock: Ref<'_, IReferenceClock>) -> Result<()> {
        let new = clock.cloned();
        let old = std::mem::replace(&mut self.shared.inner.lock().unwrap().clock, new);
        drop(old);
        Ok(())
    }

    fn GetSyncSource(&self) -> Result<IReferenceClock> {
        self.shared.inner.lock().unwrap().clock.clone().ok_or_else(|| NO_CLOCK.into())
    }
}

impl IBaseFilter_Impl for Filter_Impl {
    fn EnumPins(&self) -> Result<IEnumPins> {
        Ok(Pins { pin: self.pin.clone(), at: AtomicUsize::new(0), _alive: Alive::new() }.into())
    }

    fn FindPin(&self, id: &PCWSTR) -> Result<IPin> {
        if !id.is_null() && unsafe { id.to_string() }.is_ok_and(|id| id == "Capture") {
            Ok(self.pin.clone())
        } else {
            Err(NOT_FOUND.into())
        }
    }

    fn QueryFilterInfo(&self, info: *mut FILTER_INFO) -> Result<()> {
        if info.is_null() {
            return Err(E_POINTER.into());
        }
        let mut name = [0u16; 128];
        for (to, from) in name.iter_mut().zip(register::name().encode_utf16().take(127)) {
            *to = from;
        }
        let graph = self.shared.inner.lock().unwrap().graph as *mut c_void;
        let graph = unsafe { IFilterGraph::from_raw_borrowed(&graph).cloned() };
        unsafe { info.write(FILTER_INFO { achName: name, pGraph: ManuallyDrop::new(graph) }) };
        Ok(())
    }

    fn JoinFilterGraph(&self, graph: Ref<'_, IFilterGraph>, _: &PCWSTR) -> Result<()> {
        self.shared.inner.lock().unwrap().graph = graph.as_ref().map_or(0, |g| g.as_raw() as usize);
        Ok(())
    }

    fn QueryVendorInfo(&self) -> Result<PWSTR> {
        Err(E_NOTIMPL.into())
    }
}

impl IAMFilterMiscFlags_Impl for Filter_Impl {
    fn GetMiscFlags(&self) -> u32 {
        1 // AM_FILTER_MISC_FLAGS_IS_SOURCE
    }
}

// -- the pin

#[implement(IPin, IAMStreamConfig, IKsPropertySet, IQualityControl)]
struct Pin {
    shared: Arc<Shared>,
    _alive: Alive,
}

impl Pin_Impl {
    /// Our type offered to the other pin, and buffers agreed with it.
    fn connect_to(&self, peer: &IPin, media: *const AM_MEDIA_TYPE) -> Result<()> {
        let me: IPin = self.to_interface();
        unsafe { peer.ReceiveConnection(&me, media)? };
        let agreed = (|| unsafe {
            let input: IMemInputPin = peer.cast()?;
            let wanted = input.GetAllocatorRequirements().unwrap_or_default();
            let ask = ALLOCATOR_PROPERTIES {
                cBuffers: wanted.cBuffers.max(4),
                cbBuffer: wanted.cbBuffer.max(FRAME as i32),
                cbAlign: wanted.cbAlign.max(1),
                cbPrefix: wanted.cbPrefix.max(0),
            };
            let use_it = |allocator: IMemAllocator| -> Result<IMemAllocator> {
                if allocator.SetProperties(&ask)?.cbBuffer < FRAME as i32 {
                    return Err(E_FAIL.into());
                }
                input.NotifyAllocator(&allocator, false)?;
                Ok(allocator)
            };
            // Theirs first, as downstream filters like; else the usual memory one.
            let allocator = match input.GetAllocator().and_then(use_it) {
                Ok(allocator) => allocator,
                Err(_) => use_it(CoCreateInstance(&MEMORY_ALLOCATOR, None, CLSCTX_INPROC_SERVER)?)?,
            };
            Ok::<_, windows_core::Error>((input, allocator))
        })();
        match agreed {
            Ok((input, allocator)) => {
                let mut inner = self.shared.inner.lock().unwrap();
                inner.peer = Some(peer.clone());
                inner.input = Some(input);
                inner.allocator = Some(allocator);
                Ok(())
            }
            Err(error) => {
                unsafe {
                    let _ = peer.Disconnect();
                }
                Err(error)
            }
        }
    }
}

impl IPin_Impl for Pin_Impl {
    fn Connect(&self, peer: Ref<'_, IPin>, media: *const AM_MEDIA_TYPE) -> Result<()> {
        let peer = peer.ok()?.clone();
        {
            let inner = self.shared.inner.lock().unwrap();
            if inner.peer.is_some() {
                return Err(ALREADY_CONNECTED.into());
            }
            if inner.state != State_Stopped.0 {
                return Err(NOT_STOPPED.into());
            }
        }
        if !accepts(media) {
            return Err(TYPE_NOT_ACCEPTED.into());
        }
        let ours = media_type()?;
        let done = self.connect_to(&peer, ours);
        delete_media_type(ours);
        done
    }

    fn ReceiveConnection(&self, _: Ref<'_, IPin>, _: *const AM_MEDIA_TYPE) -> Result<()> {
        Err(E_FAIL.into()) // an output pin connects, it isn't connected to
    }

    fn Disconnect(&self) -> Result<()> {
        let mut inner = self.shared.inner.lock().unwrap();
        if inner.state != State_Stopped.0 {
            return Err(NOT_STOPPED.into());
        }
        let held = (inner.peer.take(), inner.input.take(), inner.allocator.take());
        drop(inner);
        if held.0.is_some() { Ok(()) } else { Err(windows_core::Error::from_hresult(S_FALSE)) }
    }

    fn ConnectedTo(&self) -> Result<IPin> {
        self.shared.inner.lock().unwrap().peer.clone().ok_or_else(|| NOT_CONNECTED.into())
    }

    fn ConnectionMediaType(&self, to: *mut AM_MEDIA_TYPE) -> Result<()> {
        if to.is_null() {
            return Err(E_POINTER.into());
        }
        if self.shared.inner.lock().unwrap().peer.is_none() {
            unsafe { std::ptr::write_bytes(to, 0, 1) };
            return Err(NOT_CONNECTED.into());
        }
        let media = media_type()?;
        unsafe {
            // Moved into the caller's: only the outer block is ours to free.
            std::ptr::copy_nonoverlapping(media, to, 1);
            CoTaskMemFree(Some(media.cast_const().cast()));
        }
        Ok(())
    }

    fn QueryPinInfo(&self, info: *mut PIN_INFO) -> Result<()> {
        if info.is_null() {
            return Err(E_POINTER.into());
        }
        let mut name = [0u16; 128];
        for (to, from) in name.iter_mut().zip("Capture".encode_utf16()) {
            *to = from;
        }
        unsafe { info.write(PIN_INFO { pFilter: ManuallyDrop::new(filter_of(&self.shared)), dir: PINDIR_OUTPUT, achName: name }) };
        Ok(())
    }

    fn QueryDirection(&self) -> Result<PIN_DIRECTION> {
        Ok(PINDIR_OUTPUT)
    }

    fn QueryId(&self) -> Result<PWSTR> {
        let id: Vec<u16> = "Capture\0".encode_utf16().collect();
        unsafe {
            let to = CoTaskMemAlloc(id.len() * 2).cast::<u16>();
            if to.is_null() {
                return Err(E_OUTOFMEMORY.into());
            }
            std::ptr::copy_nonoverlapping(id.as_ptr(), to, id.len());
            Ok(PWSTR(to))
        }
    }

    fn QueryAccept(&self, media: *const AM_MEDIA_TYPE) -> HRESULT {
        if !media.is_null() && accepts(media) { S_OK } else { S_FALSE }
    }

    fn EnumMediaTypes(&self) -> Result<IEnumMediaTypes> {
        Ok(Types { at: AtomicUsize::new(0), _alive: Alive::new() }.into())
    }

    fn QueryInternalConnections(&self, _: OutRef<'_, IPin>, _: *mut u32) -> Result<()> {
        Err(E_NOTIMPL.into())
    }

    fn EndOfStream(&self) -> Result<()> {
        Err(E_FAIL.into())
    }

    fn BeginFlush(&self) -> Result<()> {
        Err(E_FAIL.into())
    }

    fn EndFlush(&self) -> Result<()> {
        Err(E_FAIL.into())
    }

    fn NewSegment(&self, _: i64, _: i64, _: f64) -> Result<()> {
        Ok(())
    }
}

impl IAMStreamConfig_Impl for Pin_Impl {
    fn SetFormat(&self, media: *const AM_MEDIA_TYPE) -> Result<()> {
        // One format: agreeing to it is all there is to set. Another frame rate is let be.
        if accepts(media) { Ok(()) } else { Err(TYPE_NOT_ACCEPTED.into()) }
    }

    fn GetFormat(&self) -> Result<*mut AM_MEDIA_TYPE> {
        media_type()
    }

    fn GetNumberOfCapabilities(&self, count: *mut i32, size: *mut i32) -> Result<()> {
        if count.is_null() || size.is_null() {
            return Err(E_POINTER.into());
        }
        unsafe {
            *count = 1;
            *size = size_of::<VIDEO_STREAM_CONFIG_CAPS>() as i32;
        }
        Ok(())
    }

    fn GetStreamCaps(&self, index: i32, media: *mut *mut AM_MEDIA_TYPE, caps: *mut u8) -> Result<()> {
        if media.is_null() || caps.is_null() {
            return Err(E_POINTER.into());
        }
        if index != 0 {
            return Err(if index < 0 { E_INVALIDARG.into() } else { windows_core::Error::from_hresult(S_FALSE) });
        }
        let size = windows::Win32::Foundation::SIZE { cx: WIDTH as i32, cy: HEIGHT as i32 };
        let mut all: VIDEO_STREAM_CONFIG_CAPS = unsafe { std::mem::zeroed() };
        all.guid = FORMAT_VIDEO;
        all.InputSize = size;
        all.MinCroppingSize = size;
        all.MaxCroppingSize = size;
        all.MinOutputSize = size;
        all.MaxOutputSize = size;
        all.MinFrameInterval = INTERVAL;
        all.MaxFrameInterval = INTERVAL;
        all.MinBitsPerSecond = (FRAME * 8 * 30) as i32;
        all.MaxBitsPerSecond = (FRAME * 8 * 30) as i32;
        unsafe {
            *media = media_type()?;
            caps.cast::<VIDEO_STREAM_CONFIG_CAPS>().write_unaligned(all);
        }
        Ok(())
    }
}

impl IKsPropertySet_Impl for Pin_Impl {
    fn Set(&self, _: *const GUID, _: u32, _: *const c_void, _: u32, _: *const c_void, _: u32) -> Result<()> {
        Err(E_NOTIMPL.into())
    }

    fn Get(&self, set: *const GUID, id: u32, _: *const c_void, _: u32, data: *mut c_void, size: u32, returned: *mut u32) -> Result<()> {
        if set.is_null() || unsafe { *set } != PIN_SET {
            return Err(PROP_SET_UNSUPPORTED.into());
        }
        if id != 0 {
            return Err(PROP_ID_UNSUPPORTED.into());
        }
        unsafe {
            if !returned.is_null() {
                *returned = size_of::<GUID>() as u32;
            }
            if data.is_null() {
                return if returned.is_null() { Err(E_POINTER.into()) } else { Ok(()) };
            }
            if (size as usize) < size_of::<GUID>() {
                return Err(E_INVALIDARG.into());
            }
            data.cast::<GUID>().write_unaligned(CATEGORY_CAPTURE);
        }
        Ok(())
    }

    fn QuerySupported(&self, set: *const GUID, id: u32) -> Result<u32> {
        if set.is_null() || unsafe { *set } != PIN_SET {
            return Err(PROP_SET_UNSUPPORTED.into());
        }
        if id != 0 {
            return Err(PROP_ID_UNSUPPORTED.into());
        }
        Ok(1) // KSPROPERTY_SUPPORT_GET
    }
}

impl IQualityControl_Impl for Pin_Impl {
    fn Notify(&self, _: Ref<'_, IBaseFilter>, _: &Quality) -> Result<()> {
        Ok(()) // a live camera: late frames are the reader's to drop
    }

    fn SetSink(&self, _: Ref<'_, IQualityControl>) -> Result<()> {
        Ok(())
    }
}

// -- the two lists DirectShow walks

#[implement(IEnumPins)]
struct Pins {
    pin: IPin,
    at: AtomicUsize,
    _alive: Alive,
}

impl IEnumPins_Impl for Pins_Impl {
    fn Next(&self, count: u32, out: *mut Option<IPin>, fetched: *mut u32) -> HRESULT {
        if out.is_null() || (count != 1 && fetched.is_null()) {
            return E_POINTER;
        }
        let gave = if count > 0 && self.at.compare_exchange(0, 1, Ordering::SeqCst, Ordering::SeqCst).is_ok() {
            unsafe { out.write(Some(self.pin.clone())) };
            1
        } else {
            0
        };
        if !fetched.is_null() {
            unsafe { *fetched = gave };
        }
        if gave == count { S_OK } else { S_FALSE }
    }

    fn Skip(&self, count: u32) -> Result<()> {
        self.at.fetch_add(count as usize, Ordering::SeqCst);
        Ok(())
    }

    fn Reset(&self) -> Result<()> {
        self.at.store(0, Ordering::SeqCst);
        Ok(())
    }

    fn Clone(&self) -> Result<IEnumPins> {
        Ok(Pins { pin: self.pin.clone(), at: AtomicUsize::new(self.at.load(Ordering::SeqCst)), _alive: Alive::new() }.into())
    }
}

#[implement(IEnumMediaTypes)]
struct Types {
    at: AtomicUsize,
    _alive: Alive,
}

impl IEnumMediaTypes_Impl for Types_Impl {
    fn Next(&self, count: u32, out: *mut *mut AM_MEDIA_TYPE, fetched: *mut u32) -> HRESULT {
        if out.is_null() || (count != 1 && fetched.is_null()) {
            return E_POINTER;
        }
        let mut gave = 0;
        if count > 0 && self.at.compare_exchange(0, 1, Ordering::SeqCst, Ordering::SeqCst).is_ok() {
            let Ok(media) = media_type() else { return E_OUTOFMEMORY };
            unsafe { out.write(media) };
            gave = 1;
        }
        if !fetched.is_null() {
            unsafe { *fetched = gave };
        }
        if gave == count { S_OK } else { S_FALSE }
    }

    fn Skip(&self, count: u32) -> Result<()> {
        self.at.fetch_add(count as usize, Ordering::SeqCst);
        Ok(())
    }

    fn Reset(&self) -> Result<()> {
        self.at.store(0, Ordering::SeqCst);
        Ok(())
    }

    fn Clone(&self) -> Result<IEnumMediaTypes> {
        Ok(Types { at: AtomicUsize::new(self.at.load(Ordering::SeqCst)), _alive: Alive::new() }.into())
    }
}
