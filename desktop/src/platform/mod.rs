//! Native OS integration layer for Agent Hub Desktop.
//!
//! Pure helpers (parsers, validators, WAV encoder, RGBA->PNG encoder, tray icon
//! badge renderer) compile and are unit-tested unconditionally on both Linux and
//! Windows. Windows-specific OS calls are gated behind `#[cfg(windows)]` with
//! compiling no-op/stub implementations under `#[cfg(not(windows))]`.

pub mod audio;
pub mod autostart;
pub mod clipboard;
pub mod hotkey;
pub mod single_instance;
pub mod terminal;
pub mod toast;
pub mod tray;
pub mod tunnel;

pub use toast::init_app_user_model_id;

/// Events emitted by native platform integrations (tray, hotkeys, toasts,
/// single-instance wake listener) to the UI/application loop.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PlatformEvent {
    ToggleWindow,
    OpenThread(String),
    OpenInbox,
    CheckUpdate,
    ToggleAutostart,
    VoiceToggle,
    Quit,
    WakeExisting,
}

/// Commands sent from the application/daemon loop to the platform integration
/// layer.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TrayCommand {
    UpdateState {
        attention_count: usize,
        update_version: Option<String>,
        autostart_enabled: bool,
    },
    SetHotkeys {
        summon: String,
        voice: String,
    },
    ShowToast {
        task_id: String,
        title: String,
        body: String,
        kind: toast::ToastKind,
    },
    Quit,
}

/// Converts a Rust string slice into a null-terminated UTF-16 buffer suitable
/// for Windows `*W` Win32 APIs.
#[cfg_attr(not(windows), allow(dead_code))]
pub(crate) fn to_wide_null(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wide_null_encodes_ascii_and_unicode() {
        assert_eq!(to_wide_null("AB"), vec![65, 66, 0]);
        assert_eq!(to_wide_null(""), vec![0]);
        let emoji = to_wide_null("🚀");
        assert_eq!(emoji, vec![0xD83D, 0xDE80, 0]);
    }
}
