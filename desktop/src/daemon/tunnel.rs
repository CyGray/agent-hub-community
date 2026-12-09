//! Background SSH tunnel supervisor for `localhost` / loopback Hub URLs.

use crate::config::AppConfig;
use crate::platform::terminal::validate_ssh_target;
use crate::platform::tunnel::TunnelProcess;
use futures_util::stream::{FuturesUnordered, StreamExt as _};
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tokio::net::TcpStream;
use tokio::runtime::Handle;
use tokio::sync::{Notify, watch};
use url::{Host, Url};

const INITIAL_PORT_PROBE_TIMEOUT: Duration = Duration::from_millis(120);
const STARTUP_PORT_PROBE_TIMEOUT: Duration = Duration::from_millis(80);
const STARTUP_POLL_INTERVAL: Duration = Duration::from_millis(40);
const STARTUP_DEADLINE: Duration = Duration::from_secs(15);
const STEADY_CHECK_INTERVAL: Duration = Duration::from_millis(500);

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TunnelSpec {
    pub ssh_target: String,
    pub bind_host: String,
    pub local_port: u16,
    pub remote_port: u16,
    pub probe_addrs: Vec<SocketAddr>,
}

impl TunnelSpec {
    /// Returns a tunnel spec iff `auto_ssh_tunnel` is enabled, `ssh_target` is valid,
    /// and `hub_url` points to a loopback address (`localhost`, `127.0.0.0/8`, or `[::1]`).
    pub fn from_config(cfg: &AppConfig) -> Option<Self> {
        if !cfg.auto_ssh_tunnel {
            return None;
        }
        let target = cfg.ssh_target.trim();
        if target.is_empty() || validate_ssh_target(target).is_err() {
            return None;
        }
        let trimmed_url = cfg.hub_url.trim();
        if trimmed_url.is_empty() {
            return None;
        }
        let parsed = Url::parse(trimmed_url).ok()?;
        if !matches!(parsed.scheme(), "http" | "https") {
            return None;
        }
        let local_port = parsed.port_or_known_default()?;
        let (bind_host, probe_addrs) = match parsed.host()? {
            Host::Domain(domain) if domain.eq_ignore_ascii_case("localhost") => (
                "localhost".to_string(),
                vec![
                    SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), local_port),
                    SocketAddr::new(IpAddr::V6(Ipv6Addr::LOCALHOST), local_port),
                ],
            ),
            Host::Ipv4(ip) if ip.is_loopback() => (
                ip.to_string(),
                vec![SocketAddr::new(IpAddr::V4(ip), local_port)],
            ),
            Host::Ipv6(ip) if ip.is_loopback() => (
                format!("[{ip}]"),
                vec![SocketAddr::new(IpAddr::V6(ip), local_port)],
            ),
            _ => return None,
        };
        let remote_port = cfg.tunnel_remote_port.filter(|&p| p > 0).unwrap_or(local_port);
        Some(Self {
            ssh_target: target.to_string(),
            bind_host,
            local_port,
            remote_port,
            probe_addrs,
        })
    }

    pub fn local_addr_label(&self) -> String {
        format!("{}:{}", self.bind_host, self.local_port)
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub enum TunnelStatus {
    #[default]
    Inactive,
    Connecting {
        local_addr: String,
        remote_port: u16,
        ssh_target: String,
    },
    Connected {
        local_addr: String,
        remote_port: u16,
        ssh_target: String,
    },
    External {
        local_addr: String,
        remote_port: u16,
    },
    Error {
        local_addr: String,
        remote_port: u16,
        ssh_target: String,
        message: String,
    },
}

impl TunnelStatus {
    pub fn initial_for_spec(spec: Option<&TunnelSpec>) -> Self {
        match spec {
            Some(s) => Self::Connecting {
                local_addr: s.local_addr_label(),
                remote_port: s.remote_port,
                ssh_target: s.ssh_target.clone(),
            },
            None => Self::Inactive,
        }
    }

    pub fn is_ready(&self) -> bool {
        matches!(self, Self::Connected { .. } | Self::External { .. })
    }

    pub fn is_connecting(&self) -> bool {
        matches!(self, Self::Connecting { .. })
    }

    pub fn error_message(&self) -> Option<&str> {
        match self {
            Self::Error { message, .. } => Some(message.as_str()),
            _ => None,
        }
    }

    pub fn summary_label(&self) -> Option<String> {
        match self {
            Self::Inactive => None,
            Self::Connecting {
                local_addr,
                remote_port,
                ssh_target,
            } => Some(format!(
                "Starting SSH tunnel {local_addr} -> 127.0.0.1:{remote_port} via {ssh_target}…"
            )),
            Self::Connected {
                local_addr,
                remote_port,
                ssh_target,
            } => Some(format!(
                "SSH tunnel active ({local_addr} -> 127.0.0.1:{remote_port} via {ssh_target})"
            )),
            Self::External {
                local_addr,
                remote_port,
            } => Some(format!(
                "Using existing listener on {local_addr} (port {remote_port})"
            )),
            Self::Error {
                ssh_target,
                message,
                ..
            } => Some(format!("SSH tunnel to {ssh_target} failed: {message}")),
        }
    }
}

pub fn tunnel_backoff_delay(failure_count: u32) -> Duration {
    match failure_count {
        0 => Duration::from_millis(500),
        1 => Duration::from_secs(1),
        2 => Duration::from_secs(2),
        3 => Duration::from_secs(4),
        4 => Duration::from_secs(8),
        _ => Duration::from_secs(15),
    }
}

pub async fn probe_any_open(addrs: &[SocketAddr], timeout: Duration) -> bool {
    if addrs.is_empty() {
        return false;
    }
    let mut futs = FuturesUnordered::new();
    for &addr in addrs {
        futs.push(async move {
            tokio::time::timeout(timeout, TcpStream::connect(addr))
                .await
                .is_ok_and(|res| res.is_ok())
        });
    }
    while let Some(ok) = futs.next().await {
        if ok {
            return true;
        }
    }
    false
}

fn summarize_ssh_exit(status: Option<std::process::ExitStatus>, stderr: &str) -> String {
    let clean_stderr = stderr
        .lines()
        .map(str::trim)
        .filter(|line| !line.is_empty())
        .collect::<Vec<_>>()
        .join(" | ");
    if !clean_stderr.is_empty() {
        return clean_stderr;
    }
    match status.and_then(|s| s.code()) {
        Some(code) => format!("ssh exited with code {code}"),
        None => "ssh exited unexpectedly".to_string(),
    }
}

pub struct TunnelController {
    active_child: Arc<Mutex<Option<TunnelProcess>>>,
    spec_tx: watch::Sender<Option<TunnelSpec>>,
    ready_tx: watch::Sender<bool>,
    reconnect_notify: Arc<Notify>,
    shutdown_tx: watch::Sender<bool>,
}

impl TunnelController {
    pub fn start<FStatus, FUp>(
        runtime: &Handle,
        initial_spec: Option<TunnelSpec>,
        on_status: FStatus,
        on_up: FUp,
    ) -> Self
    where
        FStatus: Fn(TunnelStatus) + Send + Sync + 'static,
        FUp: Fn() + Send + Sync + 'static,
    {
        let active_child = Arc::new(Mutex::new(None));
        let (spec_tx, spec_rx) = watch::channel(initial_spec.clone());
        let (ready_tx, _) = watch::channel(initial_spec.is_none());
        let reconnect_notify = Arc::new(Notify::new());
        let (shutdown_tx, shutdown_rx) = watch::channel(false);

        let ctx = SupervisorCtx {
            active_child: Arc::clone(&active_child),
            spec_rx,
            ready_tx: ready_tx.clone(),
            reconnect_notify: Arc::clone(&reconnect_notify),
            shutdown_rx,
            on_status: Arc::new(on_status),
            on_up: Arc::new(on_up),
        };
        runtime.spawn(run_supervisor(ctx));

        Self {
            active_child,
            spec_tx,
            ready_tx,
            reconnect_notify,
            shutdown_tx,
        }
    }

    pub fn ready_rx(&self) -> watch::Receiver<bool> {
        self.ready_tx.subscribe()
    }

    pub fn has_spec(&self) -> bool {
        self.spec_tx.borrow().is_some()
    }

    pub fn reconfigure(&self, next: Option<TunnelSpec>) {
        let _ = self.ready_tx.send(next.is_none());
        let _ = self.spec_tx.send(next);
        self.reconnect_notify.notify_one();
    }

    pub fn reconnect(&self) {
        if self.spec_tx.borrow().is_some() {
            self.kill_active_child();
            self.reconnect_notify.notify_one();
        }
    }

    pub fn shutdown(&self) {
        let _ = self.shutdown_tx.send(true);
        self.reconnect_notify.notify_waiters();
        self.kill_active_child();
    }

    fn kill_active_child(&self) {
        let taken = self
            .active_child
            .lock()
            .expect("tunnel child lock poisoned")
            .take();
        if let Some(mut child) = taken {
            child.kill_and_wait();
        }
    }
}

struct SupervisorCtx {
    active_child: Arc<Mutex<Option<TunnelProcess>>>,
    spec_rx: watch::Receiver<Option<TunnelSpec>>,
    ready_tx: watch::Sender<bool>,
    reconnect_notify: Arc<Notify>,
    shutdown_rx: watch::Receiver<bool>,
    on_status: Arc<dyn Fn(TunnelStatus) + Send + Sync>,
    on_up: Arc<dyn Fn() + Send + Sync>,
}

impl SupervisorCtx {
    fn kill_child(&self) {
        let taken = self
            .active_child
            .lock()
            .expect("tunnel child lock poisoned")
            .take();
        if let Some(mut child) = taken {
            child.kill_and_wait();
        }
    }

    fn set_status(&self, status: TunnelStatus) {
        (self.on_status)(status);
    }

    fn mark_ready(&self) {
        let _ = self.ready_tx.send(true);
    }
}

enum ControlWake {
    Shutdown,
    Reconfigured,
    Reconnect,
}

async fn wait_for_control(
    shutdown_rx: &mut watch::Receiver<bool>,
    spec_rx: &mut watch::Receiver<Option<TunnelSpec>>,
    reconnect_notify: &Notify,
) -> ControlWake {
    tokio::select! {
        _ = shutdown_rx.changed() => ControlWake::Shutdown,
        _ = spec_rx.changed() => ControlWake::Reconfigured,
        _ = reconnect_notify.notified() => ControlWake::Reconnect,
    }
}

async fn run_supervisor(mut ctx: SupervisorCtx) {
    let mut failure_count: u32 = 0;

    loop {
        if *ctx.shutdown_rx.borrow() {
            ctx.kill_child();
            return;
        }
        let spec_opt = ctx.spec_rx.borrow_and_update().clone();
        let Some(spec) = spec_opt else {
            ctx.kill_child();
            failure_count = 0;
            ctx.set_status(TunnelStatus::Inactive);
            ctx.mark_ready();
            match wait_for_control(
                &mut ctx.shutdown_rx,
                &mut ctx.spec_rx,
                &ctx.reconnect_notify,
            )
            .await
            {
                ControlWake::Shutdown => return,
                ControlWake::Reconfigured | ControlWake::Reconnect => continue,
            }
        };

        let local_addr = spec.local_addr_label();
        if probe_any_open(&spec.probe_addrs, INITIAL_PORT_PROBE_TIMEOUT).await {
            failure_count = 0;
            ctx.set_status(TunnelStatus::External {
                local_addr,
                remote_port: spec.remote_port,
            });
            ctx.mark_ready();
            (ctx.on_up)();
            match wait_for_control(
                &mut ctx.shutdown_rx,
                &mut ctx.spec_rx,
                &ctx.reconnect_notify,
            )
            .await
            {
                ControlWake::Shutdown => {
                    ctx.kill_child();
                    return;
                }
                ControlWake::Reconfigured | ControlWake::Reconnect => continue,
            }
        }

        ctx.set_status(TunnelStatus::Connecting {
            local_addr: local_addr.clone(),
            remote_port: spec.remote_port,
            ssh_target: spec.ssh_target.clone(),
        });

        let spawned = TunnelProcess::spawn(
            &spec.ssh_target,
            &spec.bind_host,
            spec.local_port,
            spec.remote_port,
        );
        let child = match spawned {
            Ok(proc) => proc,
            Err(err) => {
                tracing::warn!(error = %err, ssh_target = %spec.ssh_target, "failed to launch SSH tunnel");
                ctx.set_status(TunnelStatus::Error {
                    local_addr: local_addr.clone(),
                    remote_port: spec.remote_port,
                    ssh_target: spec.ssh_target.clone(),
                    message: err,
                });
                ctx.mark_ready();
                let delay = tunnel_backoff_delay(failure_count);
                failure_count = failure_count.saturating_add(1);
                if wait_backoff(&mut ctx, delay, &mut failure_count).await {
                    return;
                }
                continue;
            }
        };
        *ctx.active_child.lock().expect("tunnel child lock poisoned") = Some(child);

        // Poll fast while `ssh` authenticates so boot connects in ~300-700ms instead of seconds.
        let deadline = Instant::now() + STARTUP_DEADLINE;
        let mut connected = false;
        let mut startup_err: Option<String> = None;
        let mut restart_immediately = false;

        loop {
            if *ctx.shutdown_rx.borrow() {
                ctx.kill_child();
                return;
            }
            if ctx.spec_rx.has_changed().unwrap_or(false) {
                ctx.kill_child();
                failure_count = 0;
                restart_immediately = true;
                break;
            }

            let exited = {
                let mut guard = ctx.active_child.lock().expect("tunnel child lock poisoned");
                match guard.as_mut() {
                    Some(proc) => match proc.try_wait() {
                        Ok(Some(status)) => {
                            let err_text = summarize_ssh_exit(Some(status), &proc.last_stderr());
                            *guard = None;
                            Some(err_text)
                        }
                        Ok(None) => None,
                        Err(err) => {
                            *guard = None;
                            Some(format!("failed to poll ssh process: {err}"))
                        }
                    },
                    None => Some("tunnel process stopped".to_string()),
                }
            };
            if let Some(msg) = exited {
                startup_err = Some(msg);
                break;
            }

            if probe_any_open(&spec.probe_addrs, STARTUP_PORT_PROBE_TIMEOUT).await {
                connected = true;
                break;
            }
            if Instant::now() >= deadline {
                startup_err = Some("timed out waiting for SSH port forwarding".to_string());
                ctx.kill_child();
                break;
            }

            tokio::select! {
                _ = ctx.shutdown_rx.changed() => {
                    ctx.kill_child();
                    return;
                }
                _ = ctx.spec_rx.changed() => {
                    ctx.kill_child();
                    failure_count = 0;
                    restart_immediately = true;
                    break;
                }
                _ = ctx.reconnect_notify.notified() => {
                    ctx.kill_child();
                    failure_count = 0;
                    restart_immediately = true;
                    break;
                }
                _ = tokio::time::sleep(STARTUP_POLL_INTERVAL) => {}
            }
        }

        if restart_immediately {
            continue;
        }

        if !connected {
            let msg = startup_err.unwrap_or_else(|| "SSH tunnel failed to start".to_string());
            tracing::warn!(error = %msg, ssh_target = %spec.ssh_target, "SSH tunnel startup failed");
            ctx.set_status(TunnelStatus::Error {
                local_addr: local_addr.clone(),
                remote_port: spec.remote_port,
                ssh_target: spec.ssh_target.clone(),
                message: msg,
            });
            ctx.mark_ready();
            let delay = tunnel_backoff_delay(failure_count);
            failure_count = failure_count.saturating_add(1);
            if wait_backoff(&mut ctx, delay, &mut failure_count).await {
                return;
            }
            continue;
        }

        tracing::info!(
            local = %local_addr,
            remote_port = spec.remote_port,
            ssh_target = %spec.ssh_target,
            "SSH tunnel connected"
        );
        failure_count = 0;
        ctx.set_status(TunnelStatus::Connected {
            local_addr: local_addr.clone(),
            remote_port: spec.remote_port,
            ssh_target: spec.ssh_target.clone(),
        });
        ctx.mark_ready();
        (ctx.on_up)();

        // Steady-state liveness monitor.
        loop {
            tokio::select! {
                _ = ctx.shutdown_rx.changed() => {
                    ctx.kill_child();
                    return;
                }
                _ = ctx.spec_rx.changed() => {
                    ctx.kill_child();
                    failure_count = 0;
                    break;
                }
                _ = ctx.reconnect_notify.notified() => {
                    ctx.kill_child();
                    failure_count = 0;
                    break;
                }
                _ = tokio::time::sleep(STEADY_CHECK_INTERVAL) => {}
            }

            let exited = {
                let mut guard = ctx.active_child.lock().expect("tunnel child lock poisoned");
                match guard.as_mut() {
                    Some(proc) => match proc.try_wait() {
                        Ok(Some(status)) => {
                            let msg = summarize_ssh_exit(Some(status), &proc.last_stderr());
                            *guard = None;
                            Some(msg)
                        }
                        Ok(None) => None,
                        Err(err) => {
                            *guard = None;
                            Some(format!("failed to poll ssh process: {err}"))
                        }
                    },
                    None => Some("tunnel process stopped".to_string()),
                }
            };
            if let Some(msg) = exited {
                tracing::warn!(error = %msg, ssh_target = %spec.ssh_target, "SSH tunnel disconnected");
                ctx.set_status(TunnelStatus::Error {
                    local_addr: local_addr.clone(),
                    remote_port: spec.remote_port,
                    ssh_target: spec.ssh_target.clone(),
                    message: msg,
                });
                let delay = tunnel_backoff_delay(failure_count);
                failure_count = failure_count.saturating_add(1);
                if wait_backoff(&mut ctx, delay, &mut failure_count).await {
                    return;
                }
                break;
            }
        }
    }
}

/// Returns `true` if shutdown was requested while backing off.
async fn wait_backoff(ctx: &mut SupervisorCtx, delay: Duration, failure_count: &mut u32) -> bool {
    tokio::select! {
        _ = ctx.shutdown_rx.changed() => {
            ctx.kill_child();
            true
        }
        _ = ctx.spec_rx.changed() => {
            *failure_count = 0;
            false
        }
        _ = ctx.reconnect_notify.notified() => {
            *failure_count = 0;
            false
        }
        _ = tokio::time::sleep(delay) => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::net::TcpListener;

    #[test]
    fn spec_matches_loopback_urls_and_skips_remote_or_disabled() {
        let mut cfg = AppConfig {
            hub_url: "http://localhost:8787".to_string(),
            ssh_target: "operator@vps".to_string(),
            auto_ssh_tunnel: true,
            tunnel_remote_port: None,
            ..Default::default()
        };
        let spec = TunnelSpec::from_config(&cfg).expect("localhost spec");
        assert_eq!(spec.bind_host, "localhost");
        assert_eq!(spec.local_port, 8787);
        assert_eq!(spec.remote_port, 8787);
        assert_eq!(spec.probe_addrs.len(), 2);

        cfg.hub_url = "http://127.0.0.1:18787".to_string();
        cfg.tunnel_remote_port = Some(8787);
        let spec_v4 = TunnelSpec::from_config(&cfg).expect("127.0.0.1 spec");
        assert_eq!(spec_v4.bind_host, "127.0.0.1");
        assert_eq!(spec_v4.local_port, 18787);
        assert_eq!(spec_v4.remote_port, 8787);
        assert_eq!(spec_v4.probe_addrs.len(), 1);

        cfg.hub_url = "http://[::1]:8787".to_string();
        cfg.tunnel_remote_port = None;
        let spec_v6 = TunnelSpec::from_config(&cfg).expect("::1 spec");
        assert_eq!(spec_v6.bind_host, "[::1]");
        assert_eq!(spec_v6.local_port, 8787);
        assert_eq!(spec_v6.remote_port, 8787);

        cfg.hub_url = "https://hub.example.invalid".to_string();
        assert!(TunnelSpec::from_config(&cfg).is_none());

        cfg.hub_url = "http://localhost:8787".to_string();
        cfg.auto_ssh_tunnel = false;
        assert!(TunnelSpec::from_config(&cfg).is_none());

        cfg.auto_ssh_tunnel = true;
        cfg.ssh_target = "  ".to_string();
        assert!(TunnelSpec::from_config(&cfg).is_none());

        cfg.ssh_target = "-oProxyCommand=bad".to_string();
        assert!(TunnelSpec::from_config(&cfg).is_none());
    }

    #[tokio::test]
    async fn probe_any_open_detects_listening_and_closed_ports() {
        let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
        let addr = listener.local_addr().expect("addr");
        assert!(probe_any_open(&[addr], Duration::from_millis(200)).await);
        drop(listener);
        assert!(!probe_any_open(&[addr], Duration::from_millis(120)).await);
    }

    #[tokio::test]
    async fn controller_marks_external_when_port_already_open_and_inactive_on_reconfigure() {
        let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
        let addr = listener.local_addr().expect("addr");
        let cfg = AppConfig {
            hub_url: format!("http://{addr}"),
            ssh_target: "operator@vps".to_string(),
            auto_ssh_tunnel: true,
            ..Default::default()
        };
        let spec = TunnelSpec::from_config(&cfg).expect("spec");
        let latest = Arc::new(Mutex::new(TunnelStatus::Inactive));
        let latest_cb = Arc::clone(&latest);
        let up_count = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let up_cb = Arc::clone(&up_count);

        let rt = tokio::runtime::Handle::current();
        let ctrl = TunnelController::start(
            &rt,
            Some(spec),
            move |st| {
                *latest_cb.lock().unwrap() = st;
            },
            move || {
                up_cb.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            },
        );

        let mut ready = ctrl.ready_rx();
        if !*ready.borrow() {
            tokio::time::timeout(Duration::from_secs(2), ready.changed())
                .await
                .expect("ready wait")
                .expect("ready recv");
        }
        assert!(matches!(
            *latest.lock().unwrap(),
            TunnelStatus::External { .. }
        ));
        assert!(up_count.load(std::sync::atomic::Ordering::SeqCst) >= 1);

        ctrl.reconfigure(None);
        tokio::time::sleep(Duration::from_millis(50)).await;
        assert_eq!(*latest.lock().unwrap(), TunnelStatus::Inactive);
        ctrl.shutdown();
    }
}
