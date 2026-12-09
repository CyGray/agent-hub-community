//! Native GPUI UI layer for Agent Hub Desktop.
//!
//! Pure layout/theme helpers and markdown parsing compile on all targets;
//! interactive GPUI views and the ultra-low-RAM `WindowManager` are gated
//! behind `#[cfg(windows)]`.

pub mod file_ref;
pub mod markdown_parse;
pub mod shared;
pub mod theme;

#[cfg(windows)]
pub mod chat_view;
#[cfg(windows)]
pub mod composer;
#[cfg(windows)]
pub mod inbox_view;
#[cfg(windows)]
pub mod markdown;
#[cfg(windows)]
pub mod model_picker;
#[cfg(windows)]
pub mod settings_modal;
#[cfg(windows)]
pub mod shell;
#[cfg(windows)]
pub mod sidebar;
#[cfg(windows)]
pub mod switcher;
#[cfg(windows)]
pub mod usage_view;

#[cfg(windows)]
pub use window_manager::{WindowManager, spawn_daemon};

#[cfg(windows)]
mod window_manager {
    use std::cell::RefCell;
    use std::future::Future;
    use std::rc::Rc;
    use std::sync::mpsc::{self, Receiver};
    use tokio::sync::{broadcast, oneshot, watch};

    use gpui::{
        App, AppContext as _, Entity, TitlebarOptions, WindowBounds, WindowHandle,
        WindowId, WindowOptions, px, size,
    };
    use gpui_component::Root;

    use crate::daemon::DaemonHandle;
    use crate::daemon::alerts::AlertEvent;
    use crate::platform::autostart::{is_autostart_enabled, set_autostart_enabled};
    use crate::platform::hotkey::HotkeyController;
    use crate::platform::single_instance::{SingleInstanceHandle, WakeListenerGuard};
    use crate::platform::toast::{ToastKind, ToastNotifier};
    use crate::platform::tray::TrayController;
    use crate::platform::PlatformEvent;
    use crate::ui::shared::Route;
    use crate::ui::shell::HubShell;
    use crate::ui::theme::gpui_theme::apply_hub_theme;

    /// Bridges an async future onto the daemon's Tokio runtime and returns a
    /// `oneshot::Receiver` that can be `.await`ed inside GPUI `cx.spawn`.
    pub fn spawn_daemon<F, T>(daemon: &DaemonHandle, fut: F) -> oneshot::Receiver<T>
    where
        F: Future<Output = T> + Send + 'static,
        T: Send + 'static,
    {
        let (tx, rx) = oneshot::channel();
        daemon.spawn(async move {
            let result = fut.await;
            let _ = tx.send(result);
        });
        rx
    }

    /// Owns the single GPUI main window and native tray/hotkey/toast controllers.
    ///
    /// Closing or toggling the window destroys the GPUI `WindowHandle` and drops
    /// its DirectX GPU surface so idle resident RAM stays ~5-15 MB, while the
    /// background daemon, SSE streams, tray icon, and global hotkeys stay alive.
    pub struct WindowManager {
        daemon: DaemonHandle,
        tray: TrayController,
        hotkeys: Option<HotkeyController>,
        toasts: ToastNotifier,
        wake_rx: Receiver<PlatformEvent>,
        _wake_guard: WakeListenerGuard,
        _single_instance: SingleInstanceHandle,
        revision_rx: watch::Receiver<u64>,
        alerts_rx: broadcast::Receiver<AlertEvent>,
        window: Option<WindowHandle<Root>>,
        shell: Option<Entity<HubShell>>,
        active_summon_hotkey: String,
        active_voice_hotkey: String,
        last_autostart: bool,
    }

    impl WindowManager {
        pub fn new(
            daemon: DaemonHandle,
            single_instance: SingleInstanceHandle,
        ) -> Result<Rc<RefCell<Self>>, String> {
            let snap = daemon.snapshot();
            let autostart = is_autostart_enabled().unwrap_or(snap.config.launch_at_login);
            let update_version = snap
                .update_info
                .as_ref()
                .filter(|u| u.available)
                .and_then(|u| u.version.clone());

            let tray = TrayController::new(
                snap.inbox.actionable_count,
                update_version.as_deref(),
                autostart,
            )?;

            let hotkeys = match HotkeyController::new(&snap.config.hotkey, &snap.config.voice_hotkey) {
                Ok(ctrl) => Some(ctrl),
                Err(err) => {
                    tracing::warn!(error = %err, "Failed to register initial global hotkeys");
                    None
                }
            };

            let toasts = ToastNotifier::new();
            let (wake_tx, wake_rx) = mpsc::channel();
            let wake_guard = single_instance.spawn_wake_listener(wake_tx)?;
            let revision_rx = daemon.subscribe_revision();
            let alerts_rx = daemon.subscribe_alerts();

            Ok(Rc::new(RefCell::new(Self {
                daemon,
                tray,
                hotkeys,
                toasts,
                wake_rx,
                _wake_guard: wake_guard,
                _single_instance: single_instance,
                revision_rx,
                alerts_rx,
                window: None,
                shell: None,
                active_summon_hotkey: snap.config.hotkey,
                active_voice_hotkey: snap.config.voice_hotkey,
                last_autostart: autostart,
            })))
        }

        pub fn open_or_focus(
            mgr: &Rc<RefCell<Self>>,
            route: Option<Route>,
            cx: &mut App,
        ) {
            let (existing_win, existing_shell, daemon) = {
                let b = mgr.borrow();
                (b.window, b.shell.clone(), b.daemon.clone())
            };

            if let Some(handle) = existing_win {
                let updated = handle.update(cx, |_, window, cx| {
                    window.activate_window();
                    if let (Some(target_route), Some(shell)) = (route.clone(), existing_shell.as_ref()) {
                        shell.update(cx, |view, cx| {
                            view.navigate_to(target_route, window, cx);
                        });
                    }
                });
                if updated.is_ok() {
                    let focused = existing_shell
                        .as_ref()
                        .and_then(|s| s.read(cx).focused_task_id());
                    let has_focus = focused.is_some();
                    daemon.set_window_focus(true, focused);
                    if has_focus {
                        daemon.ensure_active_stream();
                    }
                    return;
                }
                let mut b = mgr.borrow_mut();
                b.window = None;
                b.shell = None;
            }

            let snap = daemon.snapshot();
            let initial_route = route.or_else(|| {
                snap.selected_id
                    .clone()
                    .map(Route::Conversation)
            });
            let initial_focused = match &initial_route {
                Some(Route::Conversation(id)) => Some(id.clone()),
                _ => None,
            };
            daemon.set_window_focus(true, initial_focused);

            let bounds = WindowBounds::centered(size(px(1220.0), px(820.0)), cx);
            let opts = WindowOptions {
                window_bounds: Some(bounds),
                titlebar: Some(TitlebarOptions {
                    title: Some("Agent Hub".into()),
                    ..Default::default()
                }),
                focus: true,
                show: true,
                ..Default::default()
            };

            let created_shell: Rc<RefCell<Option<Entity<HubShell>>>> = Rc::new(RefCell::new(None));
            let created_shell_ref = Rc::clone(&created_shell);
            let daemon_for_window = daemon.clone();
            let theme_pref = snap.config.theme;

            match cx.open_window(opts, move |window, cx| {
                apply_hub_theme(theme_pref, Some(window), cx);
                let shell = cx.new(|cx| HubShell::new(daemon_for_window, initial_route, window, cx));
                *created_shell_ref.borrow_mut() = Some(shell.clone());
                cx.new(|cx| Root::new(shell, window, cx))
            }) {
                Ok(handle) => {
                    let shell_opt = created_shell.borrow_mut().take();
                    let focused = shell_opt.as_ref().and_then(|s| s.read(cx).focused_task_id());
                    {
                        let mut b = mgr.borrow_mut();
                        b.window = Some(handle);
                        b.shell = shell_opt;
                    }
                    let has_focus = focused.is_some();
                    daemon.set_window_focus(true, focused);
                    if has_focus {
                        daemon.ensure_active_stream();
                    }
                    daemon.refresh_now();
                }
                Err(err) => {
                    daemon.set_window_focus(false, None);
                    tracing::error!(error = %err, "Failed to open GPUI window");
                }
            }
        }

        pub fn toggle_window(mgr: &Rc<RefCell<Self>>, cx: &mut App) {
            let (existing_win, daemon) = {
                let b = mgr.borrow();
                (b.window, b.daemon.clone())
            };
            if let Some(handle) = existing_win {
                let closed = handle.update(cx, |_, window, _| {
                    window.remove_window();
                });
                {
                    let mut b = mgr.borrow_mut();
                    b.window = None;
                    b.shell = None;
                }
                daemon.clear_active_stream();
                daemon.set_window_focus(false, None);
                if closed.is_ok() {
                    return;
                }
            }
            Self::open_or_focus(mgr, None, cx);
        }

        pub fn on_window_closed(mgr: &Rc<RefCell<Self>>, window_id: WindowId) {
            let daemon = {
                let mut b = mgr.borrow_mut();
                if b.window.as_ref().is_some_and(|w| w.window_id() == window_id) {
                    b.window = None;
                    b.shell = None;
                    Some(b.daemon.clone())
                } else {
                    None
                }
            };
            if let Some(d) = daemon {
                d.clear_active_stream();
                d.set_window_focus(false, None);
            }
        }

        pub fn tick(mgr: &Rc<RefCell<Self>>, cx: &mut App) {
            let mut events = Vec::new();
            let mut alerts = Vec::new();
            let mut rev_changed = false;

            {
                let mut b = mgr.borrow_mut();
                events.extend(b.tray.poll_events());
                if let Some(hk) = &b.hotkeys {
                    events.extend(hk.poll_events());
                }
                events.extend(b.toasts.poll_events());
                while let Ok(ev) = b.wake_rx.try_recv() {
                    events.push(ev);
                }
                loop {
                    match b.alerts_rx.try_recv() {
                        Ok(ev) => alerts.push(ev),
                        Err(broadcast::error::TryRecvError::Lagged(_)) => continue,
                        Err(_) => break,
                    }
                }
                if b.revision_rx.has_changed().unwrap_or(false) {
                    let _ = b.revision_rx.borrow_and_update();
                    rev_changed = true;
                }
            }

            if !alerts.is_empty() {
                let b = mgr.borrow();
                for alert in alerts {
                    let kind = match alert.kind {
                        crate::daemon::alerts::AlertKind::Question => ToastKind::Question,
                        crate::daemon::alerts::AlertKind::Approval => ToastKind::Approval,
                        crate::daemon::alerts::AlertKind::Failure => ToastKind::Failure,
                    };
                    if let Err(err) =
                        b.toasts
                            .show_toast(&alert.task_id, &alert.title, &alert.body, kind)
                    {
                        tracing::debug!(error = %err, "Toast notification failed");
                    }
                }
            }

            if rev_changed {
                let (daemon, win_opt, shell_opt) = {
                    let mut b = mgr.borrow_mut();
                    let snap = b.daemon.snapshot();
                    let autostart = is_autostart_enabled().unwrap_or(b.last_autostart);
                    b.last_autostart = autostart;
                    let update_version = snap
                        .update_info
                        .as_ref()
                        .filter(|u| u.available)
                        .and_then(|u| u.version.clone());
                    let _ = b.tray.update_state(
                        snap.inbox.actionable_count,
                        update_version.as_deref(),
                        autostart,
                    );

                    if snap.config.hotkey != b.active_summon_hotkey
                        || snap.config.voice_hotkey != b.active_voice_hotkey
                    {
                        if let Some(hk) = &mut b.hotkeys {
                            match hk.update_hotkeys(&snap.config.hotkey, &snap.config.voice_hotkey) {
                                Ok(()) => {
                                    b.active_summon_hotkey = snap.config.hotkey.clone();
                                    b.active_voice_hotkey = snap.config.voice_hotkey.clone();
                                }
                                Err(err) => {
                                    tracing::warn!(error = %err, "Failed to update global hotkeys");
                                }
                            }
                        } else if let Ok(hk) =
                            HotkeyController::new(&snap.config.hotkey, &snap.config.voice_hotkey)
                        {
                            b.hotkeys = Some(hk);
                            b.active_summon_hotkey = snap.config.hotkey.clone();
                            b.active_voice_hotkey = snap.config.voice_hotkey.clone();
                        }
                    }

                    (b.daemon.clone(), b.window, b.shell.clone())
                };

                if let (Some(win), Some(shell)) = (win_opt, shell_opt) {
                    let snap = daemon.snapshot();
                    let _ = win.update(cx, |_, window, cx| {
                        shell.update(cx, |view, cx| {
                            view.sync_snapshot(snap, window, cx);
                        });
                    });
                }
            }

            for ev in events {
                Self::handle_platform_event(mgr, ev, cx);
            }
        }

        fn handle_platform_event(mgr: &Rc<RefCell<Self>>, event: PlatformEvent, cx: &mut App) {
            match event {
                PlatformEvent::ToggleWindow => Self::toggle_window(mgr, cx),
                PlatformEvent::WakeExisting => Self::open_or_focus(mgr, None, cx),
                PlatformEvent::OpenInbox => Self::open_or_focus(mgr, Some(Route::Inbox), cx),
                PlatformEvent::OpenThread(id) => {
                    Self::open_or_focus(mgr, Some(Route::Conversation(id)), cx);
                }
                PlatformEvent::VoiceToggle => {
                    Self::open_or_focus(mgr, None, cx);
                    let (win_opt, shell_opt) = {
                        let b = mgr.borrow();
                        (b.window, b.shell.clone())
                    };
                    if let (Some(win), Some(shell)) = (win_opt, shell_opt) {
                        let _ = win.update(cx, |_, window, cx| {
                            shell.update(cx, |view, cx| {
                                view.toggle_voice_recording(window, cx);
                            });
                        });
                    }
                }
                PlatformEvent::CheckUpdate => {
                    Self::open_or_focus(mgr, None, cx);
                    let (win_opt, shell_opt) = {
                        let b = mgr.borrow();
                        (b.window, b.shell.clone())
                    };
                    if let (Some(win), Some(shell)) = (win_opt, shell_opt) {
                        let _ = win.update(cx, |_, window, cx| {
                            shell.update(cx, |view, cx| {
                                view.open_settings_dialog(true, window, cx);
                            });
                        });
                    }
                }
                PlatformEvent::ToggleAutostart => {
                    let next = !is_autostart_enabled().unwrap_or(false);
                    if let Err(err) = set_autostart_enabled(next) {
                        tracing::warn!(error = %err, "Failed to toggle autostart");
                        return;
                    }
                    let daemon = {
                        let mut b = mgr.borrow_mut();
                        b.last_autostart = next;
                        let snap = b.daemon.snapshot();
                        let update_version = snap
                            .update_info
                            .as_ref()
                            .filter(|u| u.available)
                            .and_then(|u| u.version.clone());
                        let _ = b.tray.update_state(
                            snap.inbox.actionable_count,
                            update_version.as_deref(),
                            next,
                        );
                        b.daemon.clone()
                    };
                    let mut cfg = daemon.snapshot().config;
                    cfg.launch_at_login = next;
                    let d = daemon.clone();
                    daemon.spawn(async move {
                        let _ = d.save_config(cfg).await;
                    });
                }
                PlatformEvent::Quit => {
                    let daemon = mgr.borrow().daemon.clone();
                    daemon.shutdown();
                    cx.quit();
                }
            }
        }
    }
}
