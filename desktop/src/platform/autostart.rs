//! Windows login auto-start registry integration
//! (`HKCU\Software\Microsoft\Windows\CurrentVersion\Run`).

use std::path::Path;

#[cfg(windows)]
const RUN_SUBKEY: &str = "Software\\Microsoft\\Windows\\CurrentVersion\\Run";
#[cfg(windows)]
const VALUE_NAME: &str = "AgentHubDesktop";

/// Formats the registry command stored under `HKCU\...\Run\AgentHubDesktop`.
pub fn format_run_command(exe_path: &Path) -> String {
    format!("\"{}\" --minimized", exe_path.display())
}

/// Checks whether Agent Hub Desktop is configured to launch at Windows login.
pub fn is_autostart_enabled() -> Result<bool, String> {
    #[cfg(windows)]
    {
        win_impl::is_autostart_enabled()
    }
    #[cfg(not(windows))]
    {
        Ok(false)
    }
}

/// Enables or disables launch at Windows login in the per-user `Run` key.
pub fn set_autostart_enabled(enabled: bool) -> Result<(), String> {
    #[cfg(windows)]
    {
        win_impl::set_autostart_enabled(enabled)
    }
    #[cfg(not(windows))]
    {
        let _ = enabled;
        Ok(())
    }
}

#[cfg(windows)]
mod win_impl {
    use windows_sys::Win32::Foundation::{ERROR_FILE_NOT_FOUND, ERROR_SUCCESS};
    use windows_sys::Win32::System::Registry::{
        RegCloseKey, RegDeleteValueW, RegOpenKeyExW, RegQueryValueExW, RegSetValueExW, HKEY,
        HKEY_CURRENT_USER, KEY_QUERY_VALUE, KEY_SET_VALUE, REG_SZ,
    };

    use super::{format_run_command, RUN_SUBKEY, VALUE_NAME};
    use super::super::to_wide_null;

    struct RegKeyGuard(HKEY);
    impl Drop for RegKeyGuard {
        fn drop(&mut self) {
            if !self.0.is_null() {
                unsafe {
                    RegCloseKey(self.0);
                }
            }
        }
    }

    pub fn is_autostart_enabled() -> Result<bool, String> {
        let subkey_w = to_wide_null(RUN_SUBKEY);
        let value_w = to_wide_null(VALUE_NAME);
        let mut hkey: HKEY = std::ptr::null_mut();

        let status = unsafe {
            RegOpenKeyExW(
                HKEY_CURRENT_USER,
                subkey_w.as_ptr(),
                0,
                KEY_QUERY_VALUE,
                &mut hkey,
            )
        };
        if status == ERROR_FILE_NOT_FOUND {
            return Ok(false);
        }
        if status != ERROR_SUCCESS {
            return Err(format!("RegOpenKeyExW failed with error {status}"));
        }
        let _guard = RegKeyGuard(hkey);

        let mut value_type: u32 = 0;
        let mut size_bytes: u32 = 0;
        let q_status = unsafe {
            RegQueryValueExW(
                hkey,
                value_w.as_ptr(),
                std::ptr::null(),
                &mut value_type,
                std::ptr::null_mut(),
                &mut size_bytes,
            )
        };

        if q_status == ERROR_FILE_NOT_FOUND {
            Ok(false)
        } else if q_status == ERROR_SUCCESS {
            Ok(size_bytes > 2)
        } else {
            Err(format!("RegQueryValueExW failed with error {q_status}"))
        }
    }

    pub fn set_autostart_enabled(enabled: bool) -> Result<(), String> {
        let subkey_w = to_wide_null(RUN_SUBKEY);
        let value_w = to_wide_null(VALUE_NAME);
        let mut hkey: HKEY = std::ptr::null_mut();

        let status = unsafe {
            RegOpenKeyExW(
                HKEY_CURRENT_USER,
                subkey_w.as_ptr(),
                0,
                KEY_SET_VALUE,
                &mut hkey,
            )
        };
        if status != ERROR_SUCCESS {
            return Err(format!("RegOpenKeyExW failed with error {status}"));
        }
        let _guard = RegKeyGuard(hkey);

        if enabled {
            let exe = std::env::current_exe()
                .map_err(|e| format!("failed to resolve current executable path: {e}"))?;
            let cmd = format_run_command(&exe);
            let cmd_w = to_wide_null(&cmd);
            let byte_len = (cmd_w.len() * std::mem::size_of::<u16>()) as u32;

            let set_status = unsafe {
                RegSetValueExW(
                    hkey,
                    value_w.as_ptr(),
                    0,
                    REG_SZ,
                    cmd_w.as_ptr().cast::<u8>(),
                    byte_len,
                )
            };
            if set_status != ERROR_SUCCESS {
                return Err(format!("RegSetValueExW failed with error {set_status}"));
            }
        } else {
            let del_status = unsafe { RegDeleteValueW(hkey, value_w.as_ptr()) };
            if del_status != ERROR_SUCCESS && del_status != ERROR_FILE_NOT_FOUND {
                return Err(format!("RegDeleteValueW failed with error {del_status}"));
            }
        }

        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use std::path::PathBuf;

    use super::*;

    #[test]
    fn formats_quoted_minimized_run_command() {
        let path = PathBuf::from(r"C:\Program Files\Agent Hub\agent-hub-desktop.exe");
        assert_eq!(
            format_run_command(&path),
            r#""C:\Program Files\Agent Hub\agent-hub-desktop.exe" --minimized"#
        );
    }

    #[test]
    fn non_windows_autostart_stubs_succeed() {
        #[cfg(not(windows))]
        {
            assert!(!is_autostart_enabled().unwrap());
            set_autostart_enabled(true).unwrap();
            set_autostart_enabled(false).unwrap();
        }
    }
}
