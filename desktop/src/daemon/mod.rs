pub mod alerts;
pub mod inbox;
pub mod tunnel;
pub mod updater;
pub mod usage;

use crate::api::sse::{
    ConversationStreamMessage, stream_conversation_events, stream_global_events,
};
use crate::api::types::{
    AttachmentInput, Conversation, CreateConversationRequest, DesktopReleaseInfo, Message,
    ModelsCatalog, Project, SearchResponse, TerminalSnapshot, TranscribeConfig, TranscribeResult,
    UploadedAttachment, UsageSnapshot,
};
use crate::api::{Conditional, HubClient, HubError, compose_with_attachments};
use crate::config::{AppConfig, ConfigError, default_config_path};
use crate::daemon::alerts::{AlertEvent, AlertTracker};
use crate::daemon::inbox::{InboxSummary, build_inbox, completion_stamp_for_seen};
use crate::daemon::tunnel::{TunnelController, TunnelSpec, TunnelStatus};
use crate::daemon::updater::{UpdateCheck, UpdateError};
use futures_util::FutureExt as _;
use std::collections::{HashMap, HashSet};
use std::fmt;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, OnceLock, RwLock};
use std::time::{Duration, SystemTime};
use tokio::runtime::{Builder, Runtime};
use tokio::sync::{Notify, broadcast, watch};

const POLL_INTERVAL: Duration = Duration::from_secs(8);
const METADATA_REFRESH_INTERVAL: Duration = Duration::from_secs(300);
/// Minimum spacing between wake-triggered refreshes so event bursts coalesce into one fetch.
const MIN_WAKE_REFRESH_INTERVAL: Duration = Duration::from_secs(1);
/// Consecutive failed polls before the UI says "Offline" instead of "Reconnecting…".
/// One dropped request over a relayed link is normal and is retried within seconds.
pub const OFFLINE_AFTER_FAILURES: u32 = 2;
/// Delay before giving up on waiting for the initial SSH tunnel during boot.
const INITIAL_TUNNEL_WAIT: Duration = Duration::from_secs(6);
/// Wall-clock check cadence for detecting sleep/resume.
const RESUME_CHECK_INTERVAL: Duration = Duration::from_secs(5);
/// A tick that takes this much longer than scheduled means the machine was suspended
/// (or the process frozen); every pooled socket and stream is then presumed dead.
const RESUME_GAP_THRESHOLD: Duration = Duration::from_secs(20);

/// Delay before the next poll: fast retries after a failure, then the normal cadence.
pub fn poll_delay_after(consecutive_failures: u32) -> Duration {
    match consecutive_failures {
        0 => POLL_INTERVAL,
        1 => Duration::from_secs(2),
        2 => Duration::from_secs(4),
        _ => POLL_INTERVAL,
    }
}

/// True when a timer that should have fired after `expected` actually took `actual` by the
/// wall clock, by enough margin that the system must have been asleep in between.
pub fn looks_like_resume(expected: Duration, actual: Duration) -> bool {
    actual > expected + RESUME_GAP_THRESHOLD
}

#[derive(Debug)]
pub enum DaemonError {
    Runtime(std::io::Error),
    Config(ConfigError),
    Hub(HubError),
}

impl fmt::Display for DaemonError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Runtime(err) => write!(f, "daemon runtime error: {err}"),
            Self::Config(err) => write!(f, "{err}"),
            Self::Hub(err) => write!(f, "{err}"),
        }
    }
}

impl std::error::Error for DaemonError {}

impl From<ConfigError> for DaemonError {
    fn from(value: ConfigError) -> Self {
        Self::Config(value)
    }
}

impl From<HubError> for DaemonError {
    fn from(value: HubError) -> Self {
        Self::Hub(value)
    }
}

#[derive(Debug, Clone, Default)]
pub struct DaemonSnapshot {
    pub revision: u64,
    pub connected: bool,
    /// Failed `/api/conversations` polls in a row; 0 once one succeeds.
    pub consecutive_failures: u32,
    pub last_error: Option<String>,
    pub tunnel_status: TunnelStatus,
    pub config: AppConfig,
    pub projects: Vec<Project>,
    pub conversations: Vec<Conversation>,
    pub selected_id: Option<String>,
    pub active_conversation: Option<Conversation>,
    pub active_messages: Vec<Message>,
    pub active_before: Option<i64>,
    pub active_has_more: bool,
    pub active_cursor: i64,
    pub active_dev_cursor: i64,
    pub active_loading: bool,
    pub models: ModelsCatalog,
    pub usage: Option<UsageSnapshot>,
    pub transcribe_config: Option<TranscribeConfig>,
    pub update_info: Option<DesktopReleaseInfo>,
    pub inbox: InboxSummary,
    pub focused_task_id: Option<String>,
    pub window_visible: bool,
}

struct ActiveStreamGuard {
    task_id: String,
    cancel_tx: watch::Sender<bool>,
}

struct GlobalStreamGuard {
    cancel_tx: watch::Sender<bool>,
}

struct DaemonInner {
    runtime: Runtime,
    config_path: PathBuf,
    snapshot: RwLock<DaemonSnapshot>,
    revision_tx: watch::Sender<u64>,
    alerts_tx: broadcast::Sender<AlertEvent>,
    client: RwLock<Option<HubClient>>,
    /// ETag of the last `/api/conversations` body, tied to the current client.
    list_etag: Mutex<Option<String>>,
    metadata_refreshing: AtomicBool,
    wake_notify: Notify,
    alert_tracker: Mutex<AlertTracker>,
    active_stream: Mutex<Option<ActiveStreamGuard>>,
    global_stream: Mutex<Option<GlobalStreamGuard>>,
    tunnel: OnceLock<TunnelController>,
    initial_loop_started: AtomicBool,
    shutdown_tx: watch::Sender<bool>,
}

#[derive(Clone)]
pub struct DaemonHandle {
    inner: Arc<DaemonInner>,
}

impl DaemonHandle {
    pub fn start(config: AppConfig) -> Result<Self, DaemonError> {
        Self::start_with_path(config, default_config_path())
    }

    pub fn start_with_path(config: AppConfig, config_path: PathBuf) -> Result<Self, DaemonError> {
        let runtime = Builder::new_multi_thread()
            .worker_threads(2)
            .thread_name("agent-hub-daemon")
            .enable_all()
            .build()
            .map_err(DaemonError::Runtime)?;

        let normalized = config.normalized();
        let initial_client = if normalized.hub_url.is_empty() {
            None
        } else {
            HubClient::new(&normalized.hub_url).ok()
        };

        let (revision_tx, _) = watch::channel(1u64);
        let (alerts_tx, _) = broadcast::channel(64);
        let (shutdown_tx, shutdown_rx) = watch::channel(false);

        let initial_spec = TunnelSpec::from_config(&normalized);
        let initial_tunnel_status = TunnelStatus::initial_for_spec(initial_spec.as_ref());
        let selected_id = normalized.last_conversation_id.clone();
        let initial_snapshot = DaemonSnapshot {
            revision: 1,
            tunnel_status: initial_tunnel_status,
            config: normalized,
            selected_id,
            ..Default::default()
        };

        let inner = Arc::new(DaemonInner {
            runtime,
            config_path,
            snapshot: RwLock::new(initial_snapshot),
            revision_tx,
            alerts_tx,
            client: RwLock::new(initial_client),
            list_etag: Mutex::new(None),
            metadata_refreshing: AtomicBool::new(false),
            wake_notify: Notify::new(),
            alert_tracker: Mutex::new(AlertTracker::new()),
            active_stream: Mutex::new(None),
            global_stream: Mutex::new(None),
            tunnel: OnceLock::new(),
            initial_loop_started: AtomicBool::new(false),
            shutdown_tx,
        });

        let weak_status = Arc::downgrade(&inner);
        let weak_up = Arc::downgrade(&inner);
        let tunnel_ctrl = TunnelController::start(
            inner.runtime.handle(),
            initial_spec,
            move |status| {
                if let Some(arc) = weak_status.upgrade() {
                    DaemonHandle { inner: arc }.apply_tunnel_status(status);
                }
            },
            move || {
                if let Some(arc) = weak_up.upgrade() {
                    if arc.initial_loop_started.load(Ordering::Acquire) {
                        DaemonHandle { inner: arc }.reset_connections();
                    }
                }
            },
        );
        let _ = inner.tunnel.set(tunnel_ctrl);

        let handle = Self { inner };
        handle.spawn_background_loops(shutdown_rx);
        Ok(handle)
    }

    pub fn runtime_handle(&self) -> tokio::runtime::Handle {
        self.inner.runtime.handle().clone()
    }

    pub fn snapshot(&self) -> DaemonSnapshot {
        self.inner
            .snapshot
            .read()
            .expect("snapshot lock poisoned")
            .clone()
    }

    pub fn consecutive_failures(&self) -> u32 {
        self.inner
            .snapshot
            .read()
            .expect("snapshot lock poisoned")
            .consecutive_failures
    }

    pub fn subscribe_revision(&self) -> watch::Receiver<u64> {
        self.inner.revision_tx.subscribe()
    }

    pub fn subscribe_alerts(&self) -> broadcast::Receiver<AlertEvent> {
        self.inner.alerts_tx.subscribe()
    }

    pub fn set_window_focus(&self, visible: bool, focused_task_id: Option<String>) {
        let mut seen_cfg: Option<AppConfig> = None;
        self.mutate_snapshot(|snap| {
            snap.window_visible = visible;
            snap.focused_task_id = if visible { focused_task_id } else { None };
            if snap.window_visible {
                if let (Some(focused), Some(conv)) = (
                    snap.focused_task_id.as_deref(),
                    snap.active_conversation.as_ref(),
                ) {
                    if conv.id == focused && mark_conversation_seen(&mut snap.config, conv) {
                        seen_cfg = Some(snap.config.clone());
                        snap.inbox =
                            build_inbox(&snap.conversations, &snap.config.seen_done_stamps);
                    }
                }
            }
        });
        if let Some(cfg) = seen_cfg {
            let _ = cfg.save_to(&self.inner.config_path);
        }
    }

    pub fn ensure_active_stream(&self) {
        let (selected_id, cursor, dev_cursor, visible) = {
            let snap = self.inner.snapshot.read().expect("snapshot lock poisoned");
            (
                snap.selected_id.clone(),
                snap.active_cursor,
                snap.active_dev_cursor,
                snap.window_visible,
            )
        };
        if !visible {
            return;
        }
        let Some(id) = selected_id else {
            return;
        };
        let already_running = {
            let guard = self
                .inner
                .active_stream
                .lock()
                .expect("active stream lock poisoned");
            guard.as_ref().is_some_and(|g| g.task_id == id)
        };
        if !already_running {
            self.start_active_stream(id, cursor, dev_cursor);
        }
    }

    pub fn clear_active_stream(&self) {
        if let Some(guard) = self
            .inner
            .active_stream
            .lock()
            .expect("active stream lock poisoned")
            .take()
        {
            let _ = guard.cancel_tx.send(true);
        }
    }

    pub fn refresh_now(&self) {
        self.inner.wake_notify.notify_one();
    }

    pub fn spawn<F>(&self, fut: F)
    where
        F: std::future::Future<Output = ()> + Send + 'static,
    {
        self.inner.runtime.spawn(fut);
    }

    pub fn shutdown(&self) {
        let _ = self.inner.shutdown_tx.send(true);
        if let Some(tunnel) = self.inner.tunnel.get() {
            tunnel.shutdown();
        }
        self.clear_active_stream();
        self.stop_global_stream();
        self.inner.wake_notify.notify_waiters();
    }

    pub fn reconnect_now(&self) {
        if let Some(tunnel) = self.inner.tunnel.get() {
            tunnel.reconnect();
        }
        self.reset_connections();
    }

    fn apply_tunnel_status(&self, status: TunnelStatus) {
        self.mutate_snapshot(|snap| {
            match &status {
                TunnelStatus::Error { message, .. } if !snap.connected => {
                    snap.last_error = Some(format!("SSH tunnel: {message}"));
                }
                TunnelStatus::Connected { .. } | TunnelStatus::External { .. } => {
                    if snap
                        .last_error
                        .as_deref()
                        .is_some_and(|e| e.starts_with("SSH tunnel:"))
                    {
                        snap.last_error = None;
                    }
                }
                _ => {}
            }
            snap.tunnel_status = status;
        });
    }

    fn current_client(&self) -> Result<HubClient, HubError> {
        let guard = self.inner.client.read().expect("client lock poisoned");
        guard.clone().ok_or_else(|| {
            HubError::InvalidUrl("Hub URL is not configured yet".to_string())
        })
    }

    fn mutate_snapshot<F>(&self, f: F) -> u64
    where
        F: FnOnce(&mut DaemonSnapshot),
    {
        let next_rev = {
            let mut snap = self
                .inner
                .snapshot
                .write()
                .expect("snapshot lock poisoned");
            f(&mut snap);
            snap.revision = snap.revision.saturating_add(1);
            snap.revision
        };
        let _ = self.inner.revision_tx.send(next_rev);
        next_rev
    }

    fn spawn_background_loops(&self, mut shutdown_rx: watch::Receiver<bool>) {
        self.spawn_resume_watchdog(shutdown_rx.clone());

        let this = self.clone();
        self.inner.runtime.spawn(async move {
            // Wait briefly for the initial SSH tunnel to open so boot doesn't waste
            // seconds on Windows loopback ConnectionRefused retries before ssh finishes auth.
            if let Some(tunnel) = this.inner.tunnel.get() {
                if tunnel.has_spec() {
                    let mut ready_rx = tunnel.ready_rx();
                    if !*ready_rx.borrow() {
                        let wait_fut = async {
                            while !*ready_rx.borrow_and_update() {
                                if ready_rx.changed().await.is_err() {
                                    break;
                                }
                            }
                        };
                        tokio::select! {
                            _ = shutdown_rx.changed() => {
                                if *shutdown_rx.borrow() {
                                    return;
                                }
                            }
                            _ = tokio::time::timeout(INITIAL_TUNNEL_WAIT, wait_fut) => {}
                        }
                    }
                }
            }
            if *shutdown_rx.borrow() {
                return;
            }
            this.inner.initial_loop_started.store(true, Ordering::Release);
            this.restart_global_stream();

            let mut last_meta_refresh: Option<std::time::Instant> = None;
            let mut last_refresh_started: Option<std::time::Instant> = None;
            loop {
                if *shutdown_rx.borrow() {
                    break;
                }
                if this.current_client().is_ok() {
                    last_refresh_started = Some(std::time::Instant::now());
                    let _ = this.refresh_conversations().await;
                    let healthy = this.consecutive_failures() == 0;
                    let due_meta = last_meta_refresh
                        .is_none_or(|t| t.elapsed() >= METADATA_REFRESH_INTERVAL);
                    if due_meta && healthy {
                        last_meta_refresh = Some(std::time::Instant::now());
                        this.spawn_metadata_refresh();
                    }
                }
                let delay = poll_delay_after(this.consecutive_failures());
                let mut woken = false;
                tokio::select! {
                    _ = shutdown_rx.changed() => {
                        if *shutdown_rx.borrow() {
                            break;
                        }
                    }
                    _ = this.inner.wake_notify.notified() => { woken = true; }
                    _ = tokio::time::sleep(delay) => {}
                }
                if woken {
                    let remaining = last_refresh_started
                        .map(|t| MIN_WAKE_REFRESH_INTERVAL.saturating_sub(t.elapsed()))
                        .unwrap_or_default();
                    if !remaining.is_zero() {
                        tokio::select! {
                            _ = shutdown_rx.changed() => {
                                if *shutdown_rx.borrow() {
                                    break;
                                }
                            }
                            _ = tokio::time::sleep(remaining) => {}
                        }
                    }
                    // Wakes that arrived while waiting are covered by the refresh about to run.
                    let _ = this.inner.wake_notify.notified().now_or_never();
                }
            }
        });
    }

    /// Models, usage and voice config are slow (`/api/models` can take 10 s) and must
    /// never hold up the conversation poll, so they run on their own task.
    fn spawn_metadata_refresh(&self) {
        if self.inner.metadata_refreshing.swap(true, Ordering::AcqRel) {
            return;
        }
        let this = self.clone();
        self.inner.runtime.spawn(async move {
            let _ = this.refresh_models().await;
            let _ = this.refresh_usage(false).await;
            let _ = this.refresh_transcribe_config().await;
            this.inner.metadata_refreshing.store(false, Ordering::Release);
        });
    }

    /// Watches the wall clock; after sleep/hibernate every socket is dead, so drop the
    /// connection pool and reopen both event streams instead of waiting for timeouts.
    fn spawn_resume_watchdog(&self, mut shutdown_rx: watch::Receiver<bool>) {
        let this = self.clone();
        self.inner.runtime.spawn(async move {
            let mut last = SystemTime::now();
            loop {
                tokio::select! {
                    _ = shutdown_rx.changed() => {
                        if *shutdown_rx.borrow() {
                            break;
                        }
                    }
                    _ = tokio::time::sleep(RESUME_CHECK_INTERVAL) => {}
                }
                let now = SystemTime::now();
                let actual = now.duration_since(last).unwrap_or_default();
                last = now;
                if looks_like_resume(RESUME_CHECK_INTERVAL, actual) {
                    tracing::info!(gap_secs = actual.as_secs(), "system resume detected; reconnecting");
                    this.reconnect_now();
                }
            }
        });
    }

    /// Rebuilds the HTTP client (dropping every pooled socket) and reopens the streams.
    pub fn reset_connections(&self) {
        let hub_url = self.snapshot().config.hub_url;
        if hub_url.is_empty() {
            return;
        }
        match HubClient::new(&hub_url) {
            Ok(client) => {
                *self.inner.client.write().expect("client lock poisoned") = Some(client);
                *self.inner.list_etag.lock().expect("etag lock poisoned") = None;
            }
            Err(err) => {
                tracing::warn!(error = %err, "could not rebuild Hub client");
                return;
            }
        }
        self.restart_global_stream();
        let restart_active = self
            .inner
            .active_stream
            .lock()
            .expect("active stream lock poisoned")
            .is_some();
        if restart_active {
            self.clear_active_stream();
            self.ensure_active_stream();
        }
        self.refresh_now();
    }

    fn stop_global_stream(&self) {
        if let Some(guard) = self
            .inner
            .global_stream
            .lock()
            .expect("global stream lock poisoned")
            .take()
        {
            let _ = guard.cancel_tx.send(true);
        }
    }

    fn restart_global_stream(&self) {
        self.stop_global_stream();
        let Ok(client) = self.current_client() else {
            return;
        };
        let (cancel_tx, cancel_rx) = watch::channel(false);
        *self
            .inner
            .global_stream
            .lock()
            .expect("global stream lock poisoned") = Some(GlobalStreamGuard { cancel_tx });

        let this = self.clone();
        let on_conn = self.clone();
        self.inner.runtime.spawn(async move {
            stream_global_events(
                client,
                0,
                cancel_rx,
                move |_ev| {
                    this.inner.wake_notify.notify_one();
                },
                move |connected, err| {
                    if connected {
                        // Events may have been missed while the stream was down.
                        on_conn.inner.wake_notify.notify_one();
                    } else if let Some(err) = err {
                        tracing::warn!(error = %err, "global event stream unavailable");
                    }
                },
            )
            .await;
        });
    }

    fn start_active_stream(&self, task_id: String, after: i64, dev_after: i64) {
        self.clear_active_stream();
        let Ok(client) = self.current_client() else {
            return;
        };
        let (cancel_tx, cancel_rx) = watch::channel(false);
        *self
            .inner
            .active_stream
            .lock()
            .expect("active stream lock poisoned") = Some(ActiveStreamGuard {
            task_id: task_id.clone(),
            cancel_tx,
        });

        let this = self.clone();
        self.inner.runtime.spawn(async move {
            let stream_task_id = task_id.clone();
            let mut drops_in_a_row: u32 = 0;
            stream_conversation_events(client, task_id, after, dev_after, cancel_rx, move |msg| {
                match msg {
                    ConversationStreamMessage::Connected => {
                        drops_in_a_row = 0;
                        this.mutate_snapshot(|snap| {
                            snap.connected = true;
                            snap.last_error = None;
                        });
                    }
                    ConversationStreamMessage::Disconnected(err) => {
                        drops_in_a_row = drops_in_a_row.saturating_add(1);
                        if !err.is_empty() {
                            tracing::warn!(error = %err, attempt = drops_in_a_row, "conversation event stream disconnected");
                            // A single drop reconnects within a second; only a stream that
                            // keeps failing is worth an error banner.
                            if drops_in_a_row >= OFFLINE_AFTER_FAILURES {
                                this.mutate_snapshot(|snap| {
                                    snap.last_error = Some(err);
                                });
                            }
                        }
                    }
                    ConversationStreamMessage::Update(update) => {
                        this.apply_stream_update(&stream_task_id, update);
                    }
                }
            })
            .await;
        });
    }

    fn apply_stream_update(
        &self,
        task_id: &str,
        update: crate::api::types::ConversationStreamUpdate,
    ) {
        let mut newly_seen_to_save: Option<AppConfig> = None;
        self.mutate_snapshot(|snap| {
            if snap.selected_id.as_deref() != Some(task_id) {
                return;
            }
            if !update.messages.is_empty() {
                merge_messages(&mut snap.active_messages, update.messages, false);
            }
            snap.active_cursor = snap.active_cursor.max(update.cursor);
            snap.active_dev_cursor = snap.active_dev_cursor.max(update.dev_cursor);
            if let Some(conv) = update.conversation {
                upsert_conversation(&mut snap.conversations, conv.clone());
                snap.active_conversation = Some(conv.clone());
                if snap.window_visible
                    && snap.focused_task_id.as_deref() == Some(conv.id.as_str())
                    && mark_conversation_seen(&mut snap.config, &conv)
                {
                    newly_seen_to_save = Some(snap.config.clone());
                }
                snap.inbox = build_inbox(&snap.conversations, &snap.config.seen_done_stamps);
            }
            snap.connected = true;
            snap.last_error = None;
        });
        if let Some(cfg) = newly_seen_to_save {
            let _ = cfg.save_to(&self.inner.config_path);
        }
    }

    fn merge_conversation_into_snapshot(&self, conv: Conversation) {
        let mut config_to_save: Option<AppConfig> = None;
        self.mutate_snapshot(|snap| {
            upsert_conversation(&mut snap.conversations, conv.clone());
            if snap.selected_id.as_deref() == Some(conv.id.as_str()) {
                snap.active_conversation = Some(conv.clone());
                if snap.window_visible
                    && snap.focused_task_id.as_deref() == Some(conv.id.as_str())
                    && mark_conversation_seen(&mut snap.config, &conv)
                {
                    config_to_save = Some(snap.config.clone());
                }
            }
            snap.inbox = build_inbox(&snap.conversations, &snap.config.seen_done_stamps);
        });
        if let Some(cfg) = config_to_save {
            let _ = cfg.save_to(&self.inner.config_path);
        }
    }

    pub async fn refresh_conversations(&self) -> Result<(), HubError> {
        let client = self.current_client()?;
        let etag = self.inner.list_etag.lock().expect("etag lock poisoned").clone();
        let result = match client.list_conversations_conditional(etag.as_deref()).await {
            Ok(Conditional::NotModified) => {
                self.mutate_snapshot(|snap| {
                    snap.connected = true;
                    snap.consecutive_failures = 0;
                    snap.last_error = None;
                });
                return Ok(());
            }
            Ok(Conditional::Modified { value, etag }) => {
                *self.inner.list_etag.lock().expect("etag lock poisoned") = etag;
                Ok(value)
            }
            Err(err) => Err(err),
        };
        match result {
            Ok(listing) => {
                let mut config_to_save: Option<AppConfig> = None;
                let (conversations, focused_id, refetch_selected) = {
                    let mut snap = self
                        .inner
                        .snapshot
                        .write()
                        .expect("snapshot lock poisoned");
                    snap.projects = listing.projects;
                    snap.conversations = listing.conversations;
                    snap.connected = true;
                    snap.consecutive_failures = 0;
                    snap.last_error = None;

                    let mut refetch_selected: Option<String> = None;
                    if let Some(selected_id) = snap.selected_id.clone() {
                        let has_active_stream = self
                            .inner
                            .active_stream
                            .lock()
                            .expect("active stream lock poisoned")
                            .as_ref()
                            .is_some_and(|g| g.task_id == selected_id);
                        if let Some(current) = snap
                            .conversations
                            .iter()
                            .find(|c| c.id == selected_id)
                            .cloned()
                        {
                            if snap.window_visible && (!has_active_stream || snap.active_conversation.is_none()) {
                                let merged = merge_listing_into_active(
                                    snap.active_conversation.as_ref(),
                                    current.clone(),
                                );
                                snap.active_conversation = Some(merged);
                            }
                            if snap.window_visible && !has_active_stream {
                                refetch_selected = Some(selected_id.clone());
                            }
                            if snap.window_visible
                                && snap.focused_task_id.as_deref() == Some(current.id.as_str())
                                && mark_conversation_seen(&mut snap.config, &current)
                            {
                                config_to_save = Some(snap.config.clone());
                            }
                        }
                    }

                    snap.inbox = build_inbox(&snap.conversations, &snap.config.seen_done_stamps);
                    snap.revision = snap.revision.saturating_add(1);
                    let _ = self.inner.revision_tx.send(snap.revision);
                    let focused = if snap.window_visible {
                        snap.focused_task_id.clone()
                    } else {
                        None
                    };
                    (snap.conversations.clone(), focused, refetch_selected)
                };

                if let Some(cfg) = config_to_save {
                    let _ = cfg.save_to(&self.inner.config_path);
                }

                if let Some(selected_id) = refetch_selected {
                    if let Ok(full_conv) = client.get_conversation(&selected_id).await {
                        self.merge_conversation_into_snapshot(full_conv);
                    }
                }

                let events = self
                    .inner
                    .alert_tracker
                    .lock()
                    .expect("alert tracker lock poisoned")
                    .observe(&conversations, focused_id.as_deref());
                for ev in events {
                    let _ = self.inner.alerts_tx.send(ev);
                }
                Ok(())
            }
            Err(err) => {
                let mut failures = 0;
                self.mutate_snapshot(|snap| {
                    snap.consecutive_failures = snap.consecutive_failures.saturating_add(1);
                    failures = snap.consecutive_failures;
                    if failures >= OFFLINE_AFTER_FAILURES {
                        snap.connected = false;
                        snap.last_error = Some(err.to_string());
                    }
                });
                tracing::warn!(error = %err, attempt = failures, "failed to refresh conversations");
                if failures == OFFLINE_AFTER_FAILURES {
                    // Two misses in a row: the pooled sockets (or an external/stale tunnel)
                    // may be dead. Re-probe/restart tunnel if needed and start from a clean pool.
                    if matches!(
                        self.snapshot().tunnel_status,
                        TunnelStatus::External { .. } | TunnelStatus::Error { .. }
                    ) {
                        if let Some(tunnel) = self.inner.tunnel.get() {
                            tunnel.reconnect();
                        }
                    }
                    self.reset_connections();
                }
                Err(err)
            }
        }
    }

    pub async fn select_conversation(&self, id: &str) -> Result<(), HubError> {
        let client = self.current_client()?;
        self.clear_active_stream();

        let mut config_to_save: Option<AppConfig> = None;
        self.mutate_snapshot(|snap| {
            snap.selected_id = Some(id.to_string());
            snap.active_loading = true;
            snap.active_messages.clear();
            snap.active_before = None;
            snap.active_has_more = false;
            snap.active_cursor = 0;
            snap.active_dev_cursor = 0;
            snap.active_conversation = snap
                .conversations
                .iter()
                .find(|c| c.id == id)
                .cloned();
            if snap.config.last_conversation_id.as_deref() != Some(id) {
                snap.config.last_conversation_id = Some(id.to_string());
                config_to_save = Some(snap.config.clone());
            }
        });
        if let Some(cfg) = config_to_save.take() {
            let _ = cfg.save_to(&self.inner.config_path);
        }

        let (conv_res, page_res) =
            tokio::join!(client.get_conversation(id), client.get_messages(id, None));

        match (conv_res, page_res) {
            (Ok(conv), Ok(page)) => {
                let cursor = page.cursor;
                let dev_cursor = conv.dev.as_ref().and_then(|d| d.cursor).unwrap_or(0);
                let mut seen_cfg: Option<AppConfig> = None;
                self.mutate_snapshot(|snap| {
                    if snap.selected_id.as_deref() != Some(id) {
                        return;
                    }
                    upsert_conversation(&mut snap.conversations, conv.clone());
                    snap.active_conversation = Some(conv.clone());
                    snap.active_messages = page.messages;
                    snap.active_before = page.before;
                    snap.active_has_more = page.has_more;
                    snap.active_cursor = cursor;
                    snap.active_dev_cursor = dev_cursor;
                    snap.active_loading = false;
                    snap.connected = true;
                    snap.last_error = None;
                    if snap.window_visible
                        && snap.focused_task_id.as_deref() == Some(conv.id.as_str())
                        && mark_conversation_seen(&mut snap.config, &conv)
                    {
                        seen_cfg = Some(snap.config.clone());
                    }
                    snap.inbox = build_inbox(&snap.conversations, &snap.config.seen_done_stamps);
                });
                if let Some(cfg) = seen_cfg {
                    let _ = cfg.save_to(&self.inner.config_path);
                }
                let snap_after = self.snapshot();
                if snap_after.window_visible && snap_after.selected_id.as_deref() == Some(id) {
                    self.start_active_stream(id.to_string(), cursor, dev_cursor);
                }
                Ok(())
            }
            (Err(err), _) | (_, Err(err)) => {
                tracing::warn!(error = %err, conversation = id, "failed to load conversation");
                self.mutate_snapshot(|snap| {
                    if snap.selected_id.as_deref() == Some(id) {
                        snap.active_loading = false;
                        snap.last_error = Some(err.to_string());
                    }
                });
                Err(err)
            }
        }
    }

    pub async fn load_older_messages(&self) -> Result<bool, HubError> {
        let client = self.current_client()?;
        let (id, before) = {
            let snap = self.inner.snapshot.read().expect("snapshot lock poisoned");
            (snap.selected_id.clone(), snap.active_before)
        };
        let (Some(id), Some(before_cursor)) = (id, before) else {
            return Ok(false);
        };
        let page = client.get_messages(&id, Some(before_cursor)).await?;
        let has_more = page.has_more;
        self.mutate_snapshot(|snap| {
            if snap.selected_id.as_deref() != Some(id.as_str()) {
                return;
            }
            merge_messages(&mut snap.active_messages, page.messages, true);
            snap.active_before = page.before;
            snap.active_has_more = page.has_more;
        });
        Ok(has_more)
    }

    pub async fn create_conversation(
        &self,
        req: CreateConversationRequest,
    ) -> Result<Conversation, HubError> {
        let client = self.current_client()?;
        let created = client.create_conversation(&req).await?;
        self.merge_conversation_into_snapshot(created.clone());
        let _ = self.select_conversation(&created.id).await;
        Ok(created)
    }

    pub async fn send_follow_up(
        &self,
        id: &str,
        prompt: &str,
        request_id: &str,
    ) -> Result<Conversation, HubError> {
        let client = self.current_client()?;
        let updated = client.send_follow_up(id, prompt, request_id).await?;
        self.merge_conversation_into_snapshot(updated.clone());
        Ok(updated)
    }

    pub async fn send_follow_up_with_attachments(
        &self,
        id: &str,
        text: &str,
        attachments: &[AttachmentInput],
        request_id: &str,
    ) -> Result<Conversation, HubError> {
        let composed = compose_with_attachments(text, attachments);
        self.send_follow_up(id, &composed, request_id).await
    }

    pub async fn answer_prompt(
        &self,
        id: &str,
        prompt_id: &str,
        choice: usize,
        request_id: &str,
    ) -> Result<Conversation, HubError> {
        let client = self.current_client()?;
        let updated = client.answer_prompt(id, prompt_id, choice, request_id).await?;
        self.merge_conversation_into_snapshot(updated.clone());
        Ok(updated)
    }

    pub async fn stop_conversation(&self, id: &str) -> Result<Conversation, HubError> {
        let client = self.current_client()?;
        let updated = client.stop_conversation(id).await?;
        self.merge_conversation_into_snapshot(updated.clone());
        Ok(updated)
    }

    pub async fn rename_conversation(
        &self,
        id: &str,
        title: &str,
    ) -> Result<Conversation, HubError> {
        let client = self.current_client()?;
        let updated = client.rename_conversation(id, title).await?;
        self.merge_conversation_into_snapshot(updated.clone());
        Ok(updated)
    }

    pub async fn archive_conversation(&self, id: &str) -> Result<Conversation, HubError> {
        let client = self.current_client()?;
        let updated = client.archive_conversation(id).await?;
        self.merge_conversation_into_snapshot(updated.clone());
        Ok(updated)
    }

    pub async fn restore_conversation(&self, id: &str) -> Result<Conversation, HubError> {
        let client = self.current_client()?;
        let updated = client.restore_conversation(id).await?;
        self.merge_conversation_into_snapshot(updated.clone());
        Ok(updated)
    }

    pub async fn mark_reviewed(
        &self,
        id: &str,
        completion_stamp: &str,
    ) -> Result<Conversation, HubError> {
        let client = self.current_client()?;
        let updated = client.review_conversation(id, completion_stamp).await?;
        self.merge_conversation_into_snapshot(updated.clone());
        Ok(updated)
    }

    pub async fn resolve_error(
        &self,
        id: &str,
        error_signature: &str,
    ) -> Result<Conversation, HubError> {
        let client = self.current_client()?;
        let updated = client.resolve_error(id, error_signature).await?;
        self.merge_conversation_into_snapshot(updated.clone());
        Ok(updated)
    }

    /// Marks every `(id, completion_stamp)` reviewed; each one is attempted regardless of failures.
    pub async fn mark_all_reviewed(&self, items: Vec<(String, String)>) -> inbox::BulkOutcome {
        inbox::run_bulk(items, inbox::BULK_CONCURRENCY, |(id, stamp)| async move {
            self.mark_reviewed(&id, &stamp)
                .await
                .map(|_| ())
                .map_err(|err| err.to_string())
        })
        .await
    }

    /// Resolves every `(id, error_signature)`; each one is attempted regardless of failures.
    pub async fn resolve_all_errors(&self, items: Vec<(String, String)>) -> inbox::BulkOutcome {
        inbox::run_bulk(items, inbox::BULK_CONCURRENCY, |(id, signature)| async move {
            self.resolve_error(&id, &signature)
                .await
                .map(|_| ())
                .map_err(|err| err.to_string())
        })
        .await
    }

    /// "Dismiss all" for finished results nobody opened: records them as seen (local only) and
    /// saves the config once. Returns how many were newly marked.
    pub fn dismiss_finished(&self, ids: &[String]) -> usize {
        let mut count = 0;
        let mut cfg_to_save: Option<AppConfig> = None;
        self.mutate_snapshot(|snap| {
            for conv in snap.conversations.iter().filter(|c| ids.contains(&c.id)) {
                if mark_conversation_seen(&mut snap.config, conv) {
                    count += 1;
                }
            }
            if count > 0 {
                cfg_to_save = Some(snap.config.clone());
                snap.inbox = build_inbox(&snap.conversations, &snap.config.seen_done_stamps);
            }
        });
        if let Some(cfg) = cfg_to_save {
            let _ = cfg.save_to(&self.inner.config_path);
        }
        count
    }

    pub async fn set_model(&self, id: &str, model: &str) -> Result<Conversation, HubError> {
        let client = self.current_client()?;
        let updated = client.set_model(id, model).await?;
        self.merge_conversation_into_snapshot(updated.clone());
        Ok(updated)
    }

    pub async fn set_reasoning(&self, id: &str, effort: &str) -> Result<Conversation, HubError> {
        let client = self.current_client()?;
        let updated = client.set_reasoning(id, effort).await?;
        self.merge_conversation_into_snapshot(updated.clone());
        Ok(updated)
    }

    pub async fn set_fast(&self, id: &str, mode: &str) -> Result<Conversation, HubError> {
        let client = self.current_client()?;
        let updated = client.set_fast(id, mode).await?;
        self.merge_conversation_into_snapshot(updated.clone());
        Ok(updated)
    }

    pub async fn update_settings(
        &self,
        id: &str,
        model: Option<&str>,
        reasoning_effort: Option<&str>,
        service_tier: Option<&str>,
    ) -> Result<Conversation, HubError> {
        let client = self.current_client()?;
        let updated = client
            .update_settings(id, model, reasoning_effort, service_tier)
            .await?;
        self.merge_conversation_into_snapshot(updated.clone());
        Ok(updated)
    }

    pub async fn search(
        &self,
        query: &str,
        project_id: Option<&str>,
        limit: usize,
    ) -> Result<SearchResponse, HubError> {
        let client = self.current_client()?;
        client.search_conversations(query, project_id, limit).await
    }

    pub async fn fetch_terminal(&self, id: &str) -> Result<TerminalSnapshot, HubError> {
        let client = self.current_client()?;
        client.get_terminal(id).await
    }

    pub async fn resume_terminal(&self, id: &str) -> Result<Conversation, HubError> {
        let client = self.current_client()?;
        let updated = client.resume_terminal(id).await?;
        self.merge_conversation_into_snapshot(updated.clone());
        Ok(updated)
    }

    pub async fn upload_and_describe_image(
        &self,
        project_id: &str,
        filename: &str,
        mime: &str,
        bytes: &[u8],
    ) -> Result<UploadedAttachment, HubError> {
        let client = self.current_client()?;
        let upload = client.upload_image(project_id, filename, mime, bytes).await?;
        // Vision description is best effort: failure keeps the uploaded path.
        let vision = client.describe_image(project_id, &upload.path).await.ok();
        Ok(UploadedAttachment { upload, vision })
    }

    pub async fn transcribe_audio(
        &self,
        wav_bytes: &[u8],
        mime_type: &str,
        model: Option<&str>,
    ) -> Result<TranscribeResult, HubError> {
        let client = self.current_client()?;
        client.transcribe_audio(wav_bytes, mime_type, model).await
    }

    pub async fn refresh_transcribe_config(&self) -> Result<TranscribeConfig, HubError> {
        let client = self.current_client()?;
        let cfg = client.get_transcribe_config().await?;
        self.mutate_snapshot(|snap| {
            snap.transcribe_config = Some(cfg.clone());
        });
        Ok(cfg)
    }

    pub async fn save_groq_key(&self, api_key: &str) -> Result<TranscribeConfig, HubError> {
        let client = self.current_client()?;
        let cfg = client.save_transcribe_key(api_key).await?;
        self.mutate_snapshot(|snap| {
            snap.transcribe_config = Some(cfg.clone());
        });
        Ok(cfg)
    }

    pub async fn clear_groq_key(&self) -> Result<TranscribeConfig, HubError> {
        let client = self.current_client()?;
        let cfg = client.clear_transcribe_key().await?;
        self.mutate_snapshot(|snap| {
            snap.transcribe_config = Some(cfg.clone());
        });
        Ok(cfg)
    }

    pub async fn refresh_usage(&self, force: bool) -> Result<UsageSnapshot, HubError> {
        let client = self.current_client()?;
        let usage = client.get_usage(force).await?;
        self.mutate_snapshot(|snap| {
            snap.usage = Some(usage.clone());
        });
        Ok(usage)
    }

    pub async fn refresh_models(&self) -> Result<ModelsCatalog, HubError> {
        let client = self.current_client()?;
        let models = client.get_models().await?;
        self.mutate_snapshot(|snap| {
            snap.models = models.clone();
        });
        Ok(models)
    }

    pub async fn check_for_update(&self) -> Result<UpdateCheck, HubError> {
        let client = self.current_client()?;
        let check = updater::check_for_update(&client).await?;
        self.mutate_snapshot(|snap| {
            snap.update_info = Some(check.latest.clone());
        });
        Ok(check)
    }

    pub async fn read_file(
        &self,
        path: &str,
        task_id: Option<&str>,
        project_id: Option<&str>,
    ) -> Result<crate::api::types::FileContent, HubError> {
        let client = self.current_client()?;
        client.read_file(path, task_id, project_id).await
    }

    pub async fn project_branches(
        &self,
        project_id: &str,
    ) -> Result<crate::api::types::ProjectBranches, HubError> {
        let client = self.current_client()?;
        client.get_project_branches(project_id).await
    }

    pub async fn save_branch_preference(
        &self,
        project_id: &str,
        payload: serde_json::Value,
    ) -> Result<crate::api::types::BranchPreference, HubError> {
        let client = self.current_client()?;
        client.set_project_branch_preference(project_id, &payload).await
    }

    pub async fn download_and_stage_update(
        &self,
        info: &DesktopReleaseInfo,
        dest_dir: &Path,
    ) -> Result<PathBuf, UpdateError> {
        let client = self.current_client()?;
        updater::download_and_verify(&client, info, dest_dir).await
    }

    pub async fn save_config(&self, next: AppConfig) -> Result<(), DaemonError> {
        let normalized = next.normalized();
        let (hub_changed, tunnel_changed) = {
            let current = self.inner.snapshot.read().expect("snapshot lock poisoned");
            let old_spec = TunnelSpec::from_config(&current.config);
            let new_spec = TunnelSpec::from_config(&normalized);
            (
                current.config.hub_url != normalized.hub_url,
                old_spec != new_spec,
            )
        };
        let next_spec = TunnelSpec::from_config(&normalized);
        let next_client = if normalized.hub_url.is_empty() {
            None
        } else {
            Some(HubClient::new(&normalized.hub_url)?)
        };

        normalized.save_to(&self.inner.config_path)?;
        if hub_changed {
            *self.inner.client.write().expect("client lock poisoned") = next_client;
            *self.inner.list_etag.lock().expect("etag lock poisoned") = None;
        }
        if tunnel_changed {
            if let Some(tunnel) = self.inner.tunnel.get() {
                tunnel.reconfigure(next_spec.clone());
            }
        }
        self.mutate_snapshot(|snap| {
            snap.config = normalized;
            if tunnel_changed {
                snap.tunnel_status = TunnelStatus::initial_for_spec(next_spec.as_ref());
            }
            snap.inbox = build_inbox(&snap.conversations, &snap.config.seen_done_stamps);
        });
        if tunnel_changed && next_spec.is_some() {
            self.clear_active_stream();
            self.stop_global_stream();
        } else if hub_changed || tunnel_changed {
            self.clear_active_stream();
            self.restart_global_stream();
            self.refresh_now();
        }
        Ok(())
    }
}

fn merge_listing_into_active(
    prev: Option<&Conversation>,
    mut incoming: Conversation,
) -> Conversation {
    if let Some(previous) = prev.filter(|p| p.id == incoming.id) {
        if incoming.queued_messages.is_empty() && !previous.queued_messages.is_empty() && incoming.queued_count > 0 {
            incoming.queued_messages = previous.queued_messages.clone();
        }
        if incoming.checkpoint_text.is_none() {
            incoming.checkpoint_text = previous.checkpoint_text.clone();
        }
        if incoming.dev.is_none() {
            incoming.dev = previous.dev.clone();
        }
        if incoming.prompt.is_none() {
            incoming.prompt = previous.prompt.clone();
        }
        if incoming.session_project_path.is_none() {
            incoming.session_project_path = previous.session_project_path.clone();
        }
    }
    incoming
}

fn mark_conversation_seen(config: &mut AppConfig, conv: &Conversation) -> bool {
    if conv.agent_done_at.is_none() {
        return false;
    }
    let stamp = completion_stamp_for_seen(conv);
    config.mark_seen(&conv.id, &stamp)
}

fn upsert_conversation(list: &mut Vec<Conversation>, conv: Conversation) {
    if let Some(existing) = list.iter_mut().find(|item| item.id == conv.id) {
        *existing = conv;
    } else {
        list.insert(0, conv);
    }
}

fn merge_messages(existing: &mut Vec<Message>, incoming: Vec<Message>, prepend: bool) {
    let mut index_by_id: HashMap<i64, usize> = HashMap::new();
    for (idx, msg) in existing.iter().enumerate() {
        if let Some(id) = msg.id {
            index_by_id.insert(id, idx);
        }
    }

    if prepend {
        let mut seen_new = HashSet::new();
        let mut to_prepend = Vec::new();
        for msg in incoming {
            if let Some(id) = msg.id {
                if let Some(&idx) = index_by_id.get(&id) {
                    existing[idx] = msg;
                    continue;
                }
                if !seen_new.insert(id) {
                    continue;
                }
            }
            to_prepend.push(msg);
        }
        if !to_prepend.is_empty() {
            to_prepend.append(existing);
            *existing = to_prepend;
        }
    } else {
        for msg in incoming {
            if let Some(id) = msg.id {
                if let Some(&idx) = index_by_id.get(&id) {
                    existing[idx] = msg;
                } else {
                    index_by_id.insert(id, existing.len());
                    existing.push(msg);
                }
            } else {
                existing.push(msg);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn poll_retries_fast_after_a_failure_then_backs_off() {
        assert_eq!(poll_delay_after(0), POLL_INTERVAL);
        assert_eq!(poll_delay_after(1), Duration::from_secs(2));
        assert_eq!(poll_delay_after(2), Duration::from_secs(4));
        assert_eq!(poll_delay_after(9), POLL_INTERVAL);
    }

    #[test]
    fn resume_detection_ignores_scheduler_jitter() {
        let tick = Duration::from_secs(5);
        assert!(!looks_like_resume(tick, Duration::from_secs(6)));
        assert!(!looks_like_resume(tick, Duration::from_secs(24)));
        assert!(looks_like_resume(tick, Duration::from_secs(26)));
        assert!(looks_like_resume(tick, Duration::from_secs(3600)));
    }

    use super::*;

    #[test]
    fn merge_messages_dedups_and_preserves_order() {
        let mut msgs = vec![
            Message {
                id: Some(10),
                role: "user".to_string(),
                text: "old".to_string(),
                ..Default::default()
            },
            Message {
                id: Some(11),
                role: "assistant".to_string(),
                text: "reply".to_string(),
                ..Default::default()
            },
        ];

        merge_messages(
            &mut msgs,
            vec![
                Message {
                    id: Some(8),
                    role: "user".to_string(),
                    text: "earlier".to_string(),
                    ..Default::default()
                },
                Message {
                    id: Some(10),
                    role: "user".to_string(),
                    text: "old-updated".to_string(),
                    ..Default::default()
                },
            ],
            true,
        );
        assert_eq!(msgs.len(), 3);
        assert_eq!(msgs[0].id, Some(8));
        assert_eq!(msgs[1].text, "old-updated");
        assert_eq!(msgs[2].id, Some(11));

        merge_messages(
            &mut msgs,
            vec![Message {
                id: Some(12),
                role: "assistant".to_string(),
                text: "next".to_string(),
                ..Default::default()
            }],
            false,
        );
        assert_eq!(msgs.len(), 4);
        assert_eq!(msgs[3].id, Some(12));
    }

    #[test]
    fn daemon_starts_and_updates_revision_on_focus_and_shutdown() {
        let dir = std::env::temp_dir().join(format!("agent-hub-daemon-{}", uuid::Uuid::new_v4()));
        let cfg_path = dir.join("config.toml");
        let handle = DaemonHandle::start_with_path(AppConfig::default(), cfg_path).expect("start");
        let rev0 = handle.snapshot().revision;
        handle.set_window_focus(true, Some("task-1".to_string()));
        let snap = handle.snapshot();
        assert!(snap.revision > rev0);
        assert!(snap.window_visible);
        assert_eq!(snap.focused_task_id.as_deref(), Some("task-1"));
        handle.shutdown();
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn seen_stamps_only_mark_when_visible_and_focused_on_same_task() {
        let dir = std::env::temp_dir().join(format!("agent-hub-daemon-seen-{}", uuid::Uuid::new_v4()));
        let cfg_path = dir.join("config.toml");
        let handle = DaemonHandle::start_with_path(AppConfig::default(), cfg_path).expect("start");

        let done_conv = Conversation {
            id: "task-done".to_string(),
            status: "finished".to_string(),
            agent_done_at: Some("2026-11-20T01:00:00Z".to_string()),
            ..Default::default()
        };

        handle.mutate_snapshot(|snap| {
            snap.selected_id = Some("task-done".to_string());
            snap.window_visible = false;
            snap.focused_task_id = None;
        });
        handle.merge_conversation_into_snapshot(done_conv.clone());
        assert!(!handle.snapshot().config.seen_done_stamps.contains_key("task-done"));

        // Visible, but focused on a different task -> still must not mark seen.
        handle.set_window_focus(true, Some("other-task".to_string()));
        handle.merge_conversation_into_snapshot(done_conv.clone());
        assert!(!handle.snapshot().config.seen_done_stamps.contains_key("task-done"));

        // Visible and focused on task-done -> marks seen!
        handle.set_window_focus(true, Some("task-done".to_string()));
        assert_eq!(
            handle
                .snapshot()
                .config
                .seen_done_stamps
                .get("task-done")
                .map(String::as_str),
            Some("2026-11-20T01:00:00Z")
        );

        handle.shutdown();
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn merge_listing_into_active_preserves_detail_fields_and_queued_messages() {
        use crate::api::types::QueuedMessage;
        let prev = Conversation {
            id: "t1".to_string(),
            checkpoint_text: Some("Checkpoint".to_string()),
            queued_count: 1,
            queued_messages: vec![QueuedMessage {
                id: "q1".to_string(),
                text: "queued".to_string(),
                ..Default::default()
            }],
            ..Default::default()
        };
        let listing_item = Conversation {
            id: "t1".to_string(),
            status: "running".to_string(),
            queued_count: 1,
            ..Default::default()
        };
        let merged = merge_listing_into_active(Some(&prev), listing_item);
        assert_eq!(merged.status, "running");
        assert_eq!(merged.checkpoint_text.as_deref(), Some("Checkpoint"));
        assert_eq!(merged.queued_messages.len(), 1);
    }
}
