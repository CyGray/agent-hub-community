//! Headless background SSH local port-forwarding process launcher.

use crate::platform::terminal::validate_ssh_target;
use std::io::Read as _;
use std::process::{Child, ExitStatus, Stdio};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;

const MAX_STDERR_BYTES: usize = 4096;

/// Validates `bind_host` for `-L <bind_host>:<local_port>:127.0.0.1:<remote_port>`.
pub fn validate_bind_host(host: &str) -> Result<&str, String> {
    if host.is_empty() || host.len() > 64 {
        return Err("bind host must be 1..=64 characters".to_string());
    }
    if host == "localhost"
        || host
            .bytes()
            .all(|b| b.is_ascii_hexdigit() || matches!(b, b'.' | b':' | b'[' | b']'))
    {
        return Ok(host);
    }
    Err(format!("unsupported tunnel bind host '{host}'"))
}

/// Builds validated OpenSSH CLI arguments for headless `-L` port forwarding.
pub fn build_ssh_tunnel_args(
    ssh_target: &str,
    bind_host: &str,
    local_port: u16,
    remote_port: u16,
) -> Result<Vec<String>, String> {
    let target = validate_ssh_target(ssh_target)?;
    let bind = validate_bind_host(bind_host)?;
    if local_port == 0 || remote_port == 0 {
        return Err("tunnel ports must be non-zero".to_string());
    }
    Ok(vec![
        "-N".to_string(),
        "-T".to_string(),
        "-o".to_string(),
        "BatchMode=yes".to_string(),
        "-o".to_string(),
        "ExitOnForwardFailure=yes".to_string(),
        "-o".to_string(),
        "ServerAliveInterval=15".to_string(),
        "-o".to_string(),
        "ServerAliveCountMax=3".to_string(),
        "-o".to_string(),
        "ConnectTimeout=10".to_string(),
        "-o".to_string(),
        "TCPKeepAlive=yes".to_string(),
        "-o".to_string(),
        "GSSAPIAuthentication=no".to_string(),
        "-L".to_string(),
        format!("{bind}:{local_port}:127.0.0.1:{remote_port}"),
        "--".to_string(),
        target.to_string(),
    ])
}

#[cfg(windows)]
mod win_job {
    use std::os::windows::io::AsRawHandle as _;
    use std::process::Child;
    use windows_sys::Win32::Foundation::{CloseHandle, HANDLE};
    use windows_sys::Win32::System::JobObjects::{
        AssignProcessToJobObject, CreateJobObjectW, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
        JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JobObjectExtendedLimitInformation,
        SetInformationJobObject,
    };

    /// Ensures the spawned `ssh.exe` terminates if the desktop process exits or crashes.
    pub struct JobGuard(HANDLE);

    unsafe impl Send for JobGuard {}
    unsafe impl Sync for JobGuard {}

    impl JobGuard {
        pub fn attach(child: &Child) -> Option<Self> {
            let job = unsafe { CreateJobObjectW(std::ptr::null(), std::ptr::null()) };
            if job.is_null() {
                return None;
            }
            let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = unsafe { std::mem::zeroed() };
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            let ok_info = unsafe {
                SetInformationJobObject(
                    job,
                    JobObjectExtendedLimitInformation,
                    (&raw const info).cast(),
                    std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
                )
            };
            if ok_info == 0 {
                unsafe { CloseHandle(job) };
                return None;
            }
            let ok_assign = unsafe { AssignProcessToJobObject(job, child.as_raw_handle() as HANDLE) };
            if ok_assign == 0 {
                unsafe { CloseHandle(job) };
                return None;
            }
            Some(Self(job))
        }
    }

    impl Drop for JobGuard {
        fn drop(&mut self) {
            if !self.0.is_null() {
                unsafe { CloseHandle(self.0) };
                self.0 = std::ptr::null_mut();
            }
        }
    }
}

/// Running `ssh` tunnel child process with drained stderr and automatic cleanup on drop.
pub struct TunnelProcess {
    child: Child,
    stderr_buf: Arc<Mutex<String>>,
    stderr_thread: Option<JoinHandle<()>>,
    #[cfg(windows)]
    _job: Option<win_job::JobGuard>,
}

impl TunnelProcess {
    pub fn spawn(
        ssh_target: &str,
        bind_host: &str,
        local_port: u16,
        remote_port: u16,
    ) -> Result<Self, String> {
        let args = build_ssh_tunnel_args(ssh_target, bind_host, local_port, remote_port)?;
        let mut child = spawn_ssh_command(&args)?;

        let stderr_buf = Arc::new(Mutex::new(String::new()));
        let stderr_thread = child.stderr.take().map(|mut err_pipe| {
            let buf_ref = Arc::clone(&stderr_buf);
            std::thread::Builder::new()
                .name("agent-hub-ssh-stderr".to_string())
                .spawn(move || {
                    let mut chunk = [0u8; 1024];
                    loop {
                        match err_pipe.read(&mut chunk) {
                            Ok(0) | Err(_) => break,
                            Ok(n) => {
                                let text = String::from_utf8_lossy(&chunk[..n]);
                                if let Ok(mut guard) = buf_ref.lock() {
                                    guard.push_str(&text);
                                    if guard.len() > MAX_STDERR_BYTES {
                                        let drop_at = guard.len() - MAX_STDERR_BYTES;
                                        let mut idx = drop_at;
                                        while !guard.is_char_boundary(idx) {
                                            idx += 1;
                                        }
                                        guard.drain(..idx);
                                    }
                                }
                            }
                        }
                    }
                })
                .ok()
        }).flatten();

        #[cfg(windows)]
        let job = win_job::JobGuard::attach(&child);

        Ok(Self {
            child,
            stderr_buf,
            stderr_thread,
            #[cfg(windows)]
            _job: job,
        })
    }

    pub fn try_wait(&mut self) -> Result<Option<ExitStatus>, std::io::Error> {
        self.child.try_wait()
    }

    pub fn last_stderr(&self) -> String {
        self.stderr_buf
            .lock()
            .map(|s| s.trim().to_string())
            .unwrap_or_default()
    }

    pub fn kill_and_wait(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        if let Some(handle) = self.stderr_thread.take() {
            let _ = handle.join();
        }
    }
}

impl Drop for TunnelProcess {
    fn drop(&mut self) {
        self.kill_and_wait();
    }
}

fn configure_cmd(bin: &str, args: &[String]) -> std::process::Command {
    let mut cmd = std::process::Command::new(bin);
    cmd.args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::piped());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt as _;
        use windows_sys::Win32::System::Threading::CREATE_NO_WINDOW;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    cmd
}

fn spawn_ssh_command(args: &[String]) -> Result<Child, String> {
    #[cfg(windows)]
    {
        match configure_cmd("ssh.exe", args).spawn() {
            Ok(child) => Ok(child),
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
                let fallback = r"C:\Windows\System32\OpenSSH\ssh.exe";
                configure_cmd(fallback, args)
                    .spawn()
                    .map_err(|e| format!("failed to start ssh.exe: {e}"))
            }
            Err(err) => Err(format!("failed to start ssh.exe: {err}")),
        }
    }
    #[cfg(not(windows))]
    {
        configure_cmd("ssh", args)
            .spawn()
            .map_err(|e| format!("failed to start ssh: {e}"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn builds_headless_ssh_tunnel_args_safely() {
        let args = build_ssh_tunnel_args("operator@vps.example", "localhost", 8787, 8787).unwrap();
        assert_eq!(args[0], "-N");
        assert_eq!(args[1], "-T");
        assert!(args.windows(2).any(|w| w == ["-o", "BatchMode=yes"]));
        assert!(args.windows(2).any(|w| w == ["-o", "ExitOnForwardFailure=yes"]));
        assert!(args.windows(2).any(|w| w == ["-L", "localhost:8787:127.0.0.1:8787"]));
        assert_eq!(&args[args.len() - 2..], &["--", "operator@vps.example"]);
    }

    #[test]
    fn rejects_invalid_ssh_targets_and_ports() {
        assert!(build_ssh_tunnel_args("-oProxyCommand=evil", "localhost", 8787, 8787).is_err());
        assert!(build_ssh_tunnel_args("operator@vps;id", "localhost", 8787, 8787).is_err());
        assert!(build_ssh_tunnel_args("operator@vps", "evil.example.com", 8787, 8787).is_err());
        assert!(build_ssh_tunnel_args("operator@vps", "localhost", 0, 8787).is_err());
        assert!(build_ssh_tunnel_args("operator@vps", "localhost", 8787, 0).is_err());
    }
}
