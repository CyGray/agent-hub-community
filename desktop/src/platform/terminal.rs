//! Safe Windows Terminal (`wt.exe`) SSH tmux launcher and browser URL opener.

/// Validates a tmux session name against `^[A-Za-z0-9][A-Za-z0-9._-]{0,159}$`.
pub fn validate_tmux_session(name: &str) -> Result<&str, String> {
    if name.is_empty() || name.len() > 160 {
        return Err("tmux session name must be 1..=160 characters".to_string());
    }
    let mut bytes = name.bytes();
    let first = bytes.next().unwrap();
    if !first.is_ascii_alphanumeric() {
        return Err(format!("invalid tmux session name '{name}'"));
    }
    if !bytes.all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-')) {
        return Err(format!("invalid tmux session name '{name}'"));
    }
    Ok(name)
}

/// Validates an SSH target (e.g. `user@host` or `devbox.ts.net`), rejecting
/// whitespace, leading `-`, control characters, and shell metacharacters.
pub fn validate_ssh_target(target: &str) -> Result<&str, String> {
    if target.is_empty() || target.len() > 255 {
        return Err("SSH target must be 1..=255 characters".to_string());
    }
    if target.starts_with('-') {
        return Err("SSH target cannot start with '-'".to_string());
    }
    for ch in target.chars() {
        if ch.is_whitespace() || ch.is_control() {
            return Err(format!("SSH target '{target}' contains whitespace or control characters"));
        }
        if matches!(
            ch,
            ';' | '&'
                | '|'
                | '$'
                | '`'
                | '<'
                | '>'
                | '('
                | ')'
                | '{'
                | '}'
                | '['
                | ']'
                | '*'
                | '?'
                | '!'
                | '~'
                | '#'
                | '\''
                | '"'
                | '\\'
        ) {
            return Err(format!("SSH target '{target}' contains forbidden character '{ch}'"));
        }
    }
    Ok(target)
}

/// Validates and builds the `wt.exe` argv slice for attaching to a remote tmux session.
pub fn build_wt_ssh_args(ssh_target: &str, session: &str) -> Result<Vec<String>, String> {
    let target = validate_ssh_target(ssh_target)?;
    let session = validate_tmux_session(session)?;
    Ok(vec![
        "ssh".to_string(),
        "-t".to_string(),
        target.to_string(),
        format!("tmux attach-session -t ={session}"),
    ])
}

/// Validates that a URL uses an `http://` or `https://` scheme and contains no
/// control characters.
pub fn validate_http_url(url: &str) -> Result<&str, String> {
    let trimmed = url.trim();
    if trimmed.is_empty() || trimmed.chars().any(char::is_control) {
        return Err("URL is empty or contains control characters".to_string());
    }
    let parsed = url::Url::parse(trimmed).map_err(|e| format!("invalid URL '{trimmed}': {e}"))?;
    match parsed.scheme() {
        "http" | "https" => Ok(trimmed),
        other => Err(format!("unsupported URL scheme '{other}' (expected http or https)")),
    }
}

/// Launches Windows Terminal (`wt.exe`) directly (never via `cmd /c`), falling
/// back to `ssh.exe` if `wt.exe` is not installed.
pub fn launch_windows_terminal(ssh_target: &str, session: &str) -> Result<(), String> {
    let args = build_wt_ssh_args(ssh_target, session)?;

    #[cfg(windows)]
    {
        match std::process::Command::new("wt.exe").args(&args).spawn() {
            Ok(_) => Ok(()),
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
                // `args[0]` is `"ssh"`, so pass `args[1..]` directly to `ssh.exe`.
                std::process::Command::new("ssh.exe")
                    .args(&args[1..])
                    .spawn()
                    .map(|_| ())
                    .map_err(|e| format!("failed to spawn fallback ssh.exe: {e}"))
            }
            Err(err) => Err(format!("failed to spawn wt.exe: {err}")),
        }
    }
    #[cfg(not(windows))]
    {
        let _ = args;
        Err("Windows Terminal launch is only supported on Windows".to_string())
    }
}

/// Validates an `http://` or `https://` URL and opens it in the user's default
/// Windows browser via `ShellExecuteW`.
pub fn open_url_in_browser(url: &str) -> Result<(), String> {
    let validated = validate_http_url(url)?;

    #[cfg(windows)]
    {
        use windows_sys::Win32::UI::Shell::ShellExecuteW;
        use windows_sys::Win32::UI::WindowsAndMessaging::SW_SHOWNORMAL;

        let op_w = super::to_wide_null("open");
        let url_w = super::to_wide_null(validated);
        let result = unsafe {
            ShellExecuteW(
                std::ptr::null_mut(),
                op_w.as_ptr(),
                url_w.as_ptr(),
                std::ptr::null(),
                std::ptr::null(),
                SW_SHOWNORMAL,
            )
        };
        if (result as isize) <= 32 {
            return Err(format!(
                "ShellExecuteW failed to open URL (code {})",
                result as isize
            ));
        }
        Ok(())
    }
    #[cfg(not(windows))]
    {
        let _ = validated;
        Err("ShellExecuteW browser launch is only supported on Windows".to_string())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validates_tmux_session_names() {
        assert_eq!(validate_tmux_session("hub-task_1.0").unwrap(), "hub-task_1.0");
        assert!(validate_tmux_session("").is_err());
        assert!(validate_tmux_session("-bad").is_err());
        assert!(validate_tmux_session(".bad").is_err());
        assert!(validate_tmux_session("bad;rm -rf /").is_err());
        assert!(validate_tmux_session("bad space").is_err());
        assert!(validate_tmux_session(&"a".repeat(161)).is_err());
        assert!(validate_tmux_session(&"a".repeat(160)).is_ok());
    }

    #[test]
    fn validates_ssh_targets() {
        assert_eq!(
            validate_ssh_target("operator@hub.example.invalid").unwrap(),
            "operator@hub.example.invalid"
        );
        assert_eq!(validate_ssh_target("100.64.0.12").unwrap(), "100.64.0.12");
        assert!(validate_ssh_target("").is_err());
        assert!(validate_ssh_target("-oProxyCommand=evil").is_err());
        assert!(validate_ssh_target("host name").is_err());
        assert!(validate_ssh_target("host;id").is_err());
        assert!(validate_ssh_target("host$(whoami)").is_err());
        assert!(validate_ssh_target("host`id`").is_err());
        assert!(validate_ssh_target("host|cat").is_err());
    }

    #[test]
    fn builds_wt_ssh_args_safely() {
        let args = build_wt_ssh_args("fixture-f22b9bc8e2@example.test", "agent_42").unwrap();
        assert_eq!(
            args,
            vec![
                "ssh",
                "-t",
                "fixture-f22b9bc8e2@example.test",
                "tmux attach-session -t =agent_42"
            ]
        );
        assert!(build_wt_ssh_args("-bad", "agent_42").is_err());
        assert!(build_wt_ssh_args("operator@hub", "bad$session").is_err());
    }

    #[test]
    fn validates_http_urls() {
        assert_eq!(
            validate_http_url("https://hub.ts.net/thread/123").unwrap(),
            "https://hub.ts.net/thread/123"
        );
        assert!(validate_http_url("http://localhost:8080").is_ok());
        assert!(validate_http_url("javascript:alert(1)").is_err());
        assert!(validate_http_url("file:///C:/Windows/System32/cmd.exe").is_err());
        assert!(validate_http_url("").is_err());
    }
}
