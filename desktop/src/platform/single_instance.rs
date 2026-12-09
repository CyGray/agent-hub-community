//! Windows single-instance named mutex and wake-existing event IPC.

use std::sync::mpsc::Sender;

use super::PlatformEvent;

#[cfg(windows)]
const MUTEX_NAME: &str = "Local\\AgentHubDesktopSingleInstance";
#[cfg(windows)]
const WAKE_EVENT_NAME: &str = "Local\\AgentHubDesktopWakeEvent";

/// Result of attempting to acquire the application single-instance lock.
#[derive(Debug)]
pub enum SingleInstanceGuard {
    /// This process is the primary resident instance and owns the OS handles.
    Primary(SingleInstanceHandle),
    /// Another instance is already running and has been signaled to wake.
    AlreadyRunning,
}

/// Owned handle to the single-instance lock and wake event.
#[derive(Debug)]
pub struct SingleInstanceHandle {
    #[cfg(windows)]
    mutex_raw: isize,
    #[cfg(windows)]
    wake_event_raw: isize,
}

/// Handle returned by [`SingleInstanceHandle::spawn_wake_listener`] that
/// stops the listener thread cleanly when dropped.
#[derive(Debug)]
pub struct WakeListenerGuard {
    #[cfg(windows)]
    stop: std::sync::Arc<std::sync::atomic::AtomicBool>,
    #[cfg(windows)]
    wake_event_raw: isize,
    #[cfg(windows)]
    thread: Option<std::thread::JoinHandle<()>>,
}

impl SingleInstanceGuard {
    /// Acquires the single-instance mutex. If an instance is already running,
    /// signals its wake event and returns `Ok(SingleInstanceGuard::AlreadyRunning)`.
    pub fn acquire() -> Result<Self, String> {
        #[cfg(windows)]
        {
            win_impl::acquire()
        }
        #[cfg(not(windows))]
        {
            Ok(Self::Primary(SingleInstanceHandle {}))
        }
    }

    /// Used by the exe relaunched after an update: waits up to `timeout` for the exiting old
    /// version to release the lock rather than waking it, then falls back to [`Self::acquire`].
    pub fn acquire_after_update(timeout: std::time::Duration) -> Result<Self, String> {
        #[cfg(windows)]
        {
            let deadline = std::time::Instant::now() + timeout;
            while std::time::Instant::now() < deadline {
                if let Some(primary) = win_impl::try_acquire_quietly()? {
                    return Ok(Self::Primary(primary));
                }
                std::thread::sleep(std::time::Duration::from_millis(200));
            }
            tracing::warn!("previous instance still running after update; handing off to it");
            win_impl::acquire()
        }
        #[cfg(not(windows))]
        {
            let _ = timeout;
            Self::acquire()
        }
    }
}

impl SingleInstanceHandle {
    /// Spawns a background thread waiting on the named Windows wake event and
    /// emits [`PlatformEvent::WakeExisting`] whenever a secondary launch signals it.
    pub fn spawn_wake_listener(&self, tx: Sender<PlatformEvent>) -> Result<WakeListenerGuard, String> {
        #[cfg(windows)]
        {
            win_impl::spawn_wake_listener(self, tx)
        }
        #[cfg(not(windows))]
        {
            let _ = tx;
            Ok(WakeListenerGuard {})
        }
    }
}

#[cfg(windows)]
impl Drop for SingleInstanceHandle {
    fn drop(&mut self) {
        unsafe {
            if self.wake_event_raw != 0 {
                windows_sys::Win32::Foundation::CloseHandle(self.wake_event_raw as _);
            }
            if self.mutex_raw != 0 {
                windows_sys::Win32::Foundation::CloseHandle(self.mutex_raw as _);
            }
        }
    }
}

#[cfg(windows)]
impl Drop for WakeListenerGuard {
    fn drop(&mut self) {
        self.stop.store(true, std::sync::atomic::Ordering::SeqCst);
        if self.wake_event_raw != 0 {
            unsafe {
                windows_sys::Win32::System::Threading::SetEvent(self.wake_event_raw as _);
            }
        }
        if let Some(handle) = self.thread.take() {
            let _ = handle.join();
        }
    }
}

#[cfg(windows)]
mod win_impl {
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::mpsc::Sender;
    use std::sync::Arc;

    use windows_sys::Win32::Foundation::{
        CloseHandle, GetLastError, ERROR_ALREADY_EXISTS, WAIT_OBJECT_0,
    };
    use windows_sys::Win32::System::Threading::{
        CreateEventW, CreateMutexW, OpenEventW, SetEvent, WaitForSingleObject, EVENT_MODIFY_STATE,
        INFINITE,
    };

    const SYNCHRONIZE: u32 = 0x0010_0000;

    use super::{
        PlatformEvent, SingleInstanceGuard, SingleInstanceHandle, WakeListenerGuard, MUTEX_NAME,
        WAKE_EVENT_NAME,
    };
    use super::super::to_wide_null;

    pub fn acquire() -> Result<SingleInstanceGuard, String> {
        match try_acquire_quietly()? {
            Some(handle) => Ok(SingleInstanceGuard::Primary(handle)),
            None => {
                signal_existing_instance();
                Ok(SingleInstanceGuard::AlreadyRunning)
            }
        }
    }

    /// Takes the lock if no other instance holds it; `Ok(None)` when one does.
    pub fn try_acquire_quietly() -> Result<Option<SingleInstanceHandle>, String> {
        let mutex_w = to_wide_null(MUTEX_NAME);
        let mutex = unsafe { CreateMutexW(std::ptr::null(), 0, mutex_w.as_ptr()) };
        if mutex.is_null() {
            return Err(format!(
                "CreateMutexW failed: {}",
                std::io::Error::last_os_error()
            ));
        }

        let last_err = unsafe { GetLastError() };
        if last_err == ERROR_ALREADY_EXISTS {
            unsafe { CloseHandle(mutex) };
            return Ok(None);
        }

        let event_w = to_wide_null(WAKE_EVENT_NAME);
        let wake_event = unsafe { CreateEventW(std::ptr::null(), 0, 0, event_w.as_ptr()) };
        if wake_event.is_null() {
            let err = std::io::Error::last_os_error();
            unsafe { CloseHandle(mutex) };
            return Err(format!("CreateEventW failed: {err}"));
        }

        Ok(Some(SingleInstanceHandle {
            mutex_raw: mutex as isize,
            wake_event_raw: wake_event as isize,
        }))
    }

    fn signal_existing_instance() {
        let event_w = to_wide_null(WAKE_EVENT_NAME);
        let event = unsafe { OpenEventW(EVENT_MODIFY_STATE, 0, event_w.as_ptr()) };
        if !event.is_null() {
            unsafe {
                SetEvent(event);
                CloseHandle(event);
            }
        } else {
            tracing::warn!(
                error = %std::io::Error::last_os_error(),
                "OpenEventW failed while signaling existing instance"
            );
        }
    }

    pub fn spawn_wake_listener(
        handle: &SingleInstanceHandle,
        tx: Sender<PlatformEvent>,
    ) -> Result<WakeListenerGuard, String> {
        // Open a dedicated handle for the listener thread so it stays valid
        // independently of drop order and closes cleanly when the thread exits.
        let event_w = to_wide_null(WAKE_EVENT_NAME);
        let listener_event =
            unsafe { OpenEventW(SYNCHRONIZE | EVENT_MODIFY_STATE, 0, event_w.as_ptr()) };
        if listener_event.is_null() {
            return Err(format!(
                "OpenEventW for listener failed: {}",
                std::io::Error::last_os_error()
            ));
        }
        let listener_event_raw = listener_event as isize;
        let stop = Arc::new(AtomicBool::new(false));
        let stop_clone = Arc::clone(&stop);
        let _parent_event = handle.wake_event_raw;

        let thread = std::thread::Builder::new()
            .name("agent-hub-wake-listener".to_string())
            .spawn(move || {
                loop {
                    let wait = unsafe { WaitForSingleObject(listener_event_raw as _, INFINITE) };
                    if stop_clone.load(Ordering::SeqCst) {
                        break;
                    }
                    if wait == WAIT_OBJECT_0 {
                        if tx.send(PlatformEvent::WakeExisting).is_err() {
                            break;
                        }
                    } else {
                        tracing::warn!(wait, "WaitForSingleObject returned unexpected status");
                        break;
                    }
                }
                unsafe {
                    CloseHandle(listener_event_raw as _);
                }
            })
            .map_err(|e| {
                unsafe { CloseHandle(listener_event_raw as _) };
                format!("failed to spawn wake listener thread: {e}")
            })?;

        Ok(WakeListenerGuard {
            stop,
            wake_event_raw: handle.wake_event_raw,
            thread: Some(thread),
        })
    }
}

#[cfg(test)]
mod tests {
    #[cfg(not(windows))]
    use super::*;

    #[cfg(not(windows))]
    #[test]
    fn non_windows_acquire_returns_primary() {
        let guard = SingleInstanceGuard::acquire().expect("stub acquire");
        match guard {
            SingleInstanceGuard::Primary(handle) => {
                let (tx, _rx) = std::sync::mpsc::channel();
                let _listener = handle.spawn_wake_listener(tx).expect("stub listener");
            }
            SingleInstanceGuard::AlreadyRunning => panic!("stub should be primary"),
        }
    }
}
