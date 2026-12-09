//! Native Windows 10/11 toast notifications via `winrt-toast-reborn`.

use std::sync::mpsc::{self, Receiver, Sender};

use super::PlatformEvent;

/// Sets the process explicit Application User Model ID (`"AgentHub.Desktop"`)
/// and ensures the HKCU `AppUserModelId` registry entry exists on Windows.
/// No-op on non-Windows platforms.
pub fn init_app_user_model_id() {
    #[cfg(windows)]
    {
        win_impl::init_app_user_model_id();
    }
}

/// Alert classification used to tailor toast presentation.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ToastKind {
    Question,
    Approval,
    Failure,
}

/// Sends native Windows toast notifications and collects click activations
/// as [`PlatformEvent::OpenThread`].
pub struct ToastNotifier {
    tx: Sender<PlatformEvent>,
    rx: Receiver<PlatformEvent>,
}

impl Default for ToastNotifier {
    fn default() -> Self {
        Self::new()
    }
}

impl ToastNotifier {
    /// Creates a new toast notifier with an internal event queue polled via
    /// [`ToastNotifier::poll_events`].
    pub fn new() -> Self {
        let (tx, rx) = mpsc::channel();
        Self { tx, rx }
    }

    /// Shows a native Windows toast notification for `task_id`. Clicking the
    /// toast emits `PlatformEvent::OpenThread(task_id)`.
    pub fn show_toast(
        &self,
        task_id: &str,
        title: &str,
        body: &str,
        kind: ToastKind,
    ) -> Result<(), String> {
        #[cfg(windows)]
        {
            win_impl::show_toast(task_id, title, body, kind, self.tx.clone())
        }
        #[cfg(not(windows))]
        {
            let _ = (task_id, title, body, kind, &self.tx);
            Ok(())
        }
    }

    /// Drains any pending toast click activation events.
    pub fn poll_events(&self) -> Vec<PlatformEvent> {
        let mut events = Vec::new();
        while let Ok(ev) = self.rx.try_recv() {
            events.push(ev);
        }
        events
    }
}

#[cfg(windows)]
mod win_impl {
    use std::sync::mpsc::Sender;
    use std::sync::Once;

    use windows_sys::Win32::UI::Shell::SetCurrentProcessExplicitAppUserModelID;
    use winrt_toast_reborn::{register, Scenario, Text, Toast, ToastDuration, ToastManager};

    use super::super::to_wide_null;
    use super::{PlatformEvent, ToastKind};

    const APP_AUM_ID: &str = "AgentHub.Desktop";
    static REGISTER_AUM_ID: Once = Once::new();
    static PROCESS_AUM_ID: Once = Once::new();

    pub fn init_app_user_model_id() {
        PROCESS_AUM_ID.call_once(|| {
            let aumid_w = to_wide_null(APP_AUM_ID);
            let hr = unsafe { SetCurrentProcessExplicitAppUserModelID(aumid_w.as_ptr()) };
            if hr < 0 {
                tracing::warn!(
                    hr,
                    "SetCurrentProcessExplicitAppUserModelID failed for {APP_AUM_ID}"
                );
            }
        });
        ensure_registered();
    }

    fn ensure_registered() {
        REGISTER_AUM_ID.call_once(|| {
            if let Err(err) = register(APP_AUM_ID, "Agent Hub", None) {
                tracing::debug!(error = %err, "Failed to register custom AUMID; fallback remains available");
            }
        });
    }

    pub fn show_toast(
        task_id: &str,
        title: &str,
        body: &str,
        kind: ToastKind,
        tx: Sender<PlatformEvent>,
    ) -> Result<(), String> {
        ensure_registered();

        let mut toast = Toast::new();
        toast
            .tag(task_id)
            .group("agent-hub")
            .launch(task_id)
            .text1(title)
            .text2(Text::new(body));

        match kind {
            ToastKind::Approval | ToastKind::Question => {
                toast.scenario(Scenario::Reminder);
                toast.duration(ToastDuration::Long);
            }
            ToastKind::Failure => {
                toast.duration(ToastDuration::Long);
            }
        }

        let task_owned = task_id.to_string();
        let tx_primary = tx.clone();
        let primary = ToastManager::new(APP_AUM_ID).on_activated(None, move |action| {
            let target = action
                .and_then(|a| {
                    let trimmed = a.arg.trim().to_string();
                    if trimmed.is_empty() {
                        a.tag
                    } else {
                        Some(trimmed)
                    }
                })
                .unwrap_or_else(|| task_owned.clone());
            let _ = tx_primary.send(PlatformEvent::OpenThread(target));
        });

        if primary.show(&toast).is_ok() {
            return Ok(());
        }

        let task_fallback = task_id.to_string();
        let fallback =
            ToastManager::new(ToastManager::POWERSHELL_AUM_ID).on_activated(None, move |action| {
                let target = action
                    .and_then(|a| {
                        let trimmed = a.arg.trim().to_string();
                        if trimmed.is_empty() {
                            a.tag
                        } else {
                            Some(trimmed)
                        }
                    })
                    .unwrap_or_else(|| task_fallback.clone());
                let _ = tx.send(PlatformEvent::OpenThread(target));
            });

        fallback
            .show(&toast)
            .map_err(|e| format!("failed to display Windows toast notification: {e}"))
    }
}

#[cfg(test)]
mod tests {
    #[cfg(not(windows))]
    use super::*;

    #[cfg(not(windows))]
    #[test]
    fn non_windows_toast_notifier_is_noop() {
        let notifier = ToastNotifier::new();
        notifier
            .show_toast("task-1", "Needs input", "Approve command?", ToastKind::Approval)
            .expect("stub show_toast");
        assert!(notifier.poll_events().is_empty());
    }
}
