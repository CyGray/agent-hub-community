//! Settings, Groq Whisper Voice API key, and Self-Update dialog.

use std::cell::Cell;
use std::rc::Rc;

use gpui::{
    App, AppContext as _, Context, Entity, Focusable as _, IntoElement, ParentElement as _,
    Render, Styled as _, Window, div, prelude::FluentBuilder as _, px,
};
use gpui_component::WindowExt as _;
use gpui_component::button::{Button, ButtonVariants as _};
use gpui_component::dialog::DialogFooter;
use gpui_component::input::{Input, InputState};
use gpui_component::switch::Switch;
use gpui_component::{Disableable as _, Icon, IconName, Sizable as _};

use crate::api::types::DesktopReleaseInfo;
use crate::config::ThemePreference;
use crate::daemon::tunnel::{TunnelSpec, TunnelStatus};
use crate::daemon::DaemonHandle;
use crate::daemon::DaemonSnapshot;
use crate::daemon::updater::{
    UpdateCheck, current_version, relaunch_after_update, swap_in_place, update_staging_dir,
};
use crate::platform::autostart::{is_autostart_enabled, set_autostart_enabled};
use crate::platform::hotkey::parse_hotkey;
use crate::ui::spawn_daemon;
use crate::ui::theme::gpui_theme::{HubPalette, apply_hub_theme};

struct SettingsView {
    daemon: DaemonHandle,
    snapshot: DaemonSnapshot,
    hub_url_input: Entity<InputState>,
    ssh_target_input: Entity<InputState>,
    tunnel_remote_port_input: Entity<InputState>,
    auto_ssh_tunnel: bool,
    hotkey_input: Entity<InputState>,
    voice_hotkey_input: Entity<InputState>,
    groq_key_input: Entity<InputState>,
    theme: ThemePreference,
    launch_at_login: bool,
    saving: bool,
    groq_busy: bool,
    update_busy: bool,
    installing_update: bool,
    update_check: Option<UpdateCheck>,
    error_message: Option<String>,
    status_message: Option<String>,
    on_toast: Rc<dyn Fn(String, &mut Window, &mut App)>,
}

impl SettingsView {
    fn new(
        daemon: DaemonHandle,
        snapshot: DaemonSnapshot,
        check_updates_immediately: bool,
        on_toast: Rc<dyn Fn(String, &mut Window, &mut App)>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> Self {
        let cfg = &snapshot.config;
        let hub_url_input = cx.new(|cx| {
            InputState::new(window, cx)
                .placeholder("http://localhost:8787 or https://hub.example.invalid")
                .default_value(cfg.hub_url.clone())
        });
        let ssh_target_input = cx.new(|cx| {
            InputState::new(window, cx)
                .placeholder("user@host")
                .default_value(cfg.ssh_target.clone())
        });
        let tunnel_remote_port_input = cx.new(|cx| {
            InputState::new(window, cx)
                .placeholder("8787 (same)")
                .default_value(
                    cfg.tunnel_remote_port
                        .map(|p| p.to_string())
                        .unwrap_or_default(),
                )
        });
        let hotkey_input = cx.new(|cx| {
            InputState::new(window, cx)
                .placeholder("Ctrl+Alt+Space")
                .default_value(cfg.hotkey.clone())
        });
        let voice_hotkey_input = cx.new(|cx| {
            InputState::new(window, cx)
                .placeholder("Ctrl+Shift+M")
                .default_value(cfg.voice_hotkey.clone())
        });
        let groq_key_input = cx.new(|cx| {
            InputState::new(window, cx)
                .masked(true)
                .placeholder("gsk_...")
        });

        let autostart = is_autostart_enabled().unwrap_or(cfg.launch_at_login);
        let initial_check = snapshot.update_info.as_ref().map(|info| UpdateCheck {
            current_version: current_version().to_string(),
            latest: info.clone(),
            update_available: info.available
                && info
                    .version
                    .as_deref()
                    .is_some_and(|v| crate::daemon::updater::is_newer_version(current_version(), v)),
        });

        let mut view = Self {
            daemon,
            snapshot: snapshot.clone(),
            hub_url_input,
            ssh_target_input,
            tunnel_remote_port_input,
            auto_ssh_tunnel: cfg.auto_ssh_tunnel,
            hotkey_input,
            voice_hotkey_input,
            groq_key_input,
            theme: cfg.theme,
            launch_at_login: autostart,
            saving: false,
            groq_busy: false,
            update_busy: false,
            installing_update: false,
            update_check: initial_check,
            error_message: None,
            status_message: None,
            on_toast,
        };

        if check_updates_immediately {
            view.trigger_update_check(cx);
        }
        view
    }

    fn save_settings(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if self.saving {
            return;
        }
        let hub_url = self.hub_url_input.read(cx).value().trim().to_string();
        let ssh_target = self.ssh_target_input.read(cx).value().trim().to_string();
        let raw_remote_port = self
            .tunnel_remote_port_input
            .read(cx)
            .value()
            .trim()
            .to_string();
        let raw_hotkey = self.hotkey_input.read(cx).value().trim().to_string();
        let raw_voice = self.voice_hotkey_input.read(cx).value().trim().to_string();

        let tunnel_remote_port = if raw_remote_port.is_empty() {
            None
        } else {
            match raw_remote_port.parse::<u16>() {
                Ok(p) if p > 0 => Some(p),
                _ => {
                    self.error_message = Some(
                        "Invalid remote Hub port (leave empty or enter 1..=65535).".to_string(),
                    );
                    cx.notify();
                    return;
                }
            }
        };

        let summon = match parse_hotkey(&raw_hotkey) {
            Ok(parsed) => parsed.canonical,
            Err(err) => {
                self.error_message = Some(format!("Invalid summon hotkey: {err}"));
                cx.notify();
                return;
            }
        };
        let voice = match parse_hotkey(&raw_voice) {
            Ok(parsed) => parsed.canonical,
            Err(err) => {
                self.error_message = Some(format!("Invalid voice hotkey: {err}"));
                cx.notify();
                return;
            }
        };
        if summon == voice {
            self.error_message = Some("Summon and voice hotkeys must be different.".to_string());
            cx.notify();
            return;
        }
        if !ssh_target.is_empty() {
            if let Err(err) = crate::platform::terminal::validate_ssh_target(&ssh_target) {
                self.error_message = Some(format!("Invalid SSH target: {err}"));
                cx.notify();
                return;
            }
        }

        if let Err(err) = set_autostart_enabled(self.launch_at_login) {
            self.error_message = Some(format!("Autostart update failed: {err}"));
            cx.notify();
            return;
        }

        let mut next_cfg = self.daemon.snapshot().config;
        next_cfg.hub_url = hub_url;
        next_cfg.ssh_target = ssh_target;
        next_cfg.auto_ssh_tunnel = self.auto_ssh_tunnel;
        next_cfg.tunnel_remote_port = tunnel_remote_port;
        next_cfg.hotkey = summon;
        next_cfg.voice_hotkey = voice;
        next_cfg.theme = self.theme;
        next_cfg.launch_at_login = self.launch_at_login;

        apply_hub_theme(self.theme, Some(window), cx);

        self.saving = true;
        self.error_message = None;
        cx.notify();

        let daemon = self.daemon.clone();
        let on_toast = Rc::clone(&self.on_toast);
        cx.spawn_in(window, async move |this, cx| {
            let d = daemon.clone();
            let rx = spawn_daemon(&daemon, async move { d.save_config(next_cfg).await });
            let res = rx.await;
            let _ = cx.update(|window, cx| {
                let mut saved_ok = false;
                let _ = this.update(cx, |view, cx| {
                    view.saving = false;
                    match &res {
                        Ok(Ok(())) => {
                            view.status_message = Some("Settings saved.".to_string());
                            saved_ok = true;
                        }
                        Ok(Err(err)) => {
                            view.error_message = Some(err.to_string());
                        }
                        Err(_) => {
                            view.error_message = Some("Failed to save settings.".to_string());
                        }
                    }
                    cx.notify();
                });
                if saved_ok {
                    (on_toast)("Settings saved".to_string(), window, cx);
                    window.close_dialog(cx);
                }
            });
        })
        .detach();
    }

    fn save_groq_key(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if self.groq_busy {
            return;
        }
        let key = self.groq_key_input.read(cx).value().trim().to_string();
        if key.is_empty() {
            self.error_message = Some("Enter a Groq API key before saving.".to_string());
            cx.notify();
            return;
        }
        self.groq_busy = true;
        self.error_message = None;
        cx.notify();

        let daemon = self.daemon.clone();
        let on_toast = Rc::clone(&self.on_toast);
        let input = self.groq_key_input.clone();
        cx.spawn_in(window, async move |this, cx| {
            let d = daemon.clone();
            let rx = spawn_daemon(&daemon, async move { d.save_groq_key(&key).await });
            let res = rx.await;
            let _ = cx.update(|window, cx| {
                let mut ok = false;
                let _ = this.update(cx, |view, cx| {
                    view.groq_busy = false;
                    match res {
                        Ok(Ok(cfg)) => {
                            view.snapshot.transcribe_config = Some(cfg);
                            input.update(cx, |s, cx| s.set_value("", window, cx));
                            view.status_message = Some("Groq API key saved on server.".to_string());
                            ok = true;
                        }
                        Ok(Err(err)) => {
                            view.error_message = Some(err.to_string());
                        }
                        Err(_) => {
                            view.error_message = Some("Groq key save interrupted.".to_string());
                        }
                    }
                    cx.notify();
                });
                if ok {
                    (on_toast)("Groq API key saved".to_string(), window, cx);
                }
            });
        })
        .detach();
    }

    fn clear_groq_key(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if self.groq_busy {
            return;
        }
        self.groq_busy = true;
        self.error_message = None;
        cx.notify();

        let daemon = self.daemon.clone();
        let on_toast = Rc::clone(&self.on_toast);
        cx.spawn_in(window, async move |this, cx| {
            let d = daemon.clone();
            let rx = spawn_daemon(&daemon, async move { d.clear_groq_key().await });
            let res = rx.await;
            let _ = cx.update(|window, cx| {
                let mut ok = false;
                let _ = this.update(cx, |view, cx| {
                    view.groq_busy = false;
                    match res {
                        Ok(Ok(cfg)) => {
                            view.snapshot.transcribe_config = Some(cfg);
                            view.status_message = Some("Groq API key cleared.".to_string());
                            ok = true;
                        }
                        Ok(Err(err)) => {
                            view.error_message = Some(err.to_string());
                        }
                        Err(_) => {
                            view.error_message = Some("Groq key clear interrupted.".to_string());
                        }
                    }
                    cx.notify();
                });
                if ok {
                    (on_toast)("Groq API key cleared".to_string(), window, cx);
                }
            });
        })
        .detach();
    }

    fn trigger_update_check(&mut self, cx: &mut Context<Self>) {
        if self.update_busy {
            return;
        }
        self.update_busy = true;
        self.error_message = None;
        cx.notify();

        let daemon = self.daemon.clone();
        cx.spawn(async move |this, cx| {
            let d = daemon.clone();
            let rx = spawn_daemon(&daemon, async move { d.check_for_update().await });
            let res = rx.await;
            let _ = this.update(cx, |view, cx| {
                view.update_busy = false;
                match res {
                    Ok(Ok(check)) => {
                        view.status_message = Some(if check.update_available {
                            format!(
                                "Update v{} is available.",
                                check.latest.version.as_deref().unwrap_or("latest")
                            )
                        } else if !check.latest.available {
                            "No desktop build published on Hub yet.".to_string()
                        } else {
                            format!("Up to date (v{}).", check.current_version)
                        });
                        view.update_check = Some(check);
                    }
                    Ok(Err(err)) => {
                        view.error_message = Some(format!("Update check failed: {err}"));
                    }
                    Err(_) => {
                        view.error_message = Some("Update check failed.".to_string());
                    }
                }
                cx.notify();
            });
        })
        .detach();
    }

    fn install_update(&mut self, info: DesktopReleaseInfo, cx: &mut Context<Self>) {
        if self.installing_update {
            return;
        }
        self.installing_update = true;
        self.error_message = None;
        self.status_message = Some("Downloading & verifying SHA-256…".to_string());
        cx.notify();

        let daemon = self.daemon.clone();
        let dest = update_staging_dir();
        let expected_sha = info.sha256.clone().unwrap_or_default();
        let version = info.version.clone().unwrap_or_default();
        cx.spawn(async move |this, cx| {
            let d = daemon.clone();
            let rx = spawn_daemon(&daemon, async move {
                d.download_and_stage_update(&info, &dest).await
            });
            let res = rx.await;
            let _ = this.update(cx, |view, cx| {
                view.installing_update = false;
                match res {
                    Ok(Ok(staged_exe)) => {
                        let current_exe = match std::env::current_exe() {
                            Ok(path) => path,
                            Err(err) => {
                                view.error_message = Some(format!("Cannot locate current exe: {err}"));
                                cx.notify();
                                return;
                            }
                        };
                        tracing::info!(staged = %staged_exe.display(), target = %current_exe.display(), %version, "installing desktop update");
                        if let Err(err) = swap_in_place(&staged_exe, &current_exe, &expected_sha) {
                            tracing::error!(error = %err, target = %current_exe.display(), "desktop update swap failed");
                            view.error_message = Some(format!(
                                "Could not replace {}: {err}",
                                current_exe.display()
                            ));
                            cx.notify();
                            return;
                        }
                        if let Err(err) = relaunch_after_update(&current_exe) {
                            // The new exe is already in place; the next launch runs it.
                            tracing::error!(error = %err, "relaunch after update failed");
                            view.status_message = Some(format!(
                                "Updated to v{version}. Quit and reopen Agent Hub to finish."
                            ));
                            cx.notify();
                            return;
                        }
                        tracing::info!(%version, "desktop update installed; restarting");
                        view.daemon.shutdown();
                        // The relaunched exe is waiting for our single-instance lock; never
                        // let a slow shutdown hold it.
                        std::thread::spawn(|| {
                            std::thread::sleep(std::time::Duration::from_secs(3));
                            std::process::exit(0);
                        });
                        cx.quit();
                    }
                    Ok(Err(err)) => {
                        view.error_message = Some(format!("Update failed: {err}"));
                        cx.notify();
                    }
                    Err(_) => {
                        view.error_message = Some("Update download interrupted.".to_string());
                        cx.notify();
                    }
                }
            });
        })
        .detach();
    }

    fn render_field(label: &'static str, control: impl IntoElement, p: &HubPalette) -> impl IntoElement {
        div()
            .flex()
            .flex_col()
            .gap(px(5.0))
            .child(
                div()
                    .text_xs()
                    .font_weight(gpui::FontWeight::MEDIUM)
                    .text_color(p.muted)
                    .child(label),
            )
            .child(control)
    }
}

impl Render for SettingsView {
    fn render(&mut self, _window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let p = HubPalette::current(cx);
        let groq_configured = self
            .snapshot
            .transcribe_config
            .as_ref()
            .is_some_and(|c| c.configured);

        let update_available_info = self
            .update_check
            .as_ref()
            .filter(|c| c.update_available)
            .map(|c| c.latest.clone());

        let live_snap = self.daemon.snapshot();
        let tunnel_status = live_snap.tunnel_status.clone();
        let tunnel_applicable = TunnelSpec::from_config(&live_snap.config).is_some();
        let tunnel_status_color = match &tunnel_status {
            TunnelStatus::Connected { .. } | TunnelStatus::External { .. } => p.green,
            TunnelStatus::Connecting { .. } => p.yellow,
            TunnelStatus::Error { .. } => p.red,
            TunnelStatus::Inactive => p.muted,
        };
        let tunnel_status_text = tunnel_status.summary_label().unwrap_or_else(|| {
            if !self.auto_ssh_tunnel {
                "Auto-tunnel disabled.".to_string()
            } else {
                "Auto-activates when Hub URL uses localhost and SSH target is set.".to_string()
            }
        });

        div()
            .flex()
            .flex_col()
            .gap(px(14.0))
            .child(Self::render_field(
                "Hub URL (Tailscale HTTPS or http://localhost:8787)",
                Input::new(&self.hub_url_input).small(),
                &p,
            ))
            .child(
                div()
                    .flex()
                    .gap(px(10.0))
                    .child(
                        div()
                            .flex_1()
                            .child(Self::render_field(
                                "SSH Target (user@host for tunnel & wt.exe)",
                                Input::new(&self.ssh_target_input).small(),
                                &p,
                            )),
                    )
                    .child(
                        div()
                            .w(px(130.0))
                            .child(Self::render_field(
                                "Remote Hub Port",
                                Input::new(&self.tunnel_remote_port_input).small(),
                                &p,
                            )),
                    ),
            )
            .child(
                div()
                    .flex()
                    .items_center()
                    .justify_between()
                    .gap(px(10.0))
                    .px(px(10.0))
                    .py(px(8.0))
                    .rounded(px(8.0))
                    .bg(p.input)
                    .border_1()
                    .border_color(p.line)
                    .child(
                        div()
                            .flex_1()
                            .min_w_0()
                            .flex()
                            .flex_col()
                            .gap(px(3.0))
                            .child(
                                Switch::new("auto-tunnel-switch")
                                    .checked(self.auto_ssh_tunnel)
                                    .label("Auto-start SSH tunnel for localhost URL")
                                    .on_change(cx.listener(|this, checked, _, cx| {
                                        this.auto_ssh_tunnel = *checked;
                                        cx.notify();
                                    })),
                            )
                            .child(
                                div()
                                    .text_xs()
                                    .text_color(tunnel_status_color)
                                    .overflow_hidden()
                                    .text_ellipsis()
                                    .whitespace_nowrap()
                                    .child(tunnel_status_text),
                            ),
                    )
                    .when(tunnel_applicable, |row| {
                        row.child(
                            Button::new("tunnel-reconnect-btn")
                                .xsmall()
                                .secondary()
                                .icon(Icon::new(IconName::RefreshCw).xsmall())
                                .label("Reconnect")
                                .on_click(cx.listener(|this, _, window, cx| {
                                    this.daemon.reconnect_now();
                                    this.status_message =
                                        Some("Restarting SSH tunnel…".to_string());
                                    (this.on_toast)(
                                        "Restarting SSH tunnel…".to_string(),
                                        window,
                                        cx,
                                    );
                                    cx.notify();
                                })),
                        )
                    }),
            )
            .child(
                div()
                    .flex()
                    .gap(px(10.0))
                    .child(
                        div()
                            .flex_1()
                            .child(Self::render_field(
                                "Summon Hotkey",
                                Input::new(&self.hotkey_input).small(),
                                &p,
                            )),
                    )
                    .child(
                        div()
                            .flex_1()
                            .child(Self::render_field(
                                "Voice Hotkey",
                                Input::new(&self.voice_hotkey_input).small(),
                                &p,
                            )),
                    ),
            )
            // Theme & autostart
            .child(
                div()
                    .flex()
                    .items_center()
                    .justify_between()
                    .gap(px(12.0))
                    .child(
                        div()
                            .flex()
                            .flex_col()
                            .gap(px(5.0))
                            .child(
                                div()
                                    .text_xs()
                                    .font_weight(gpui::FontWeight::MEDIUM)
                                    .text_color(p.muted)
                                    .child("Theme"),
                            )
                            .child(
                                div()
                                    .flex()
                                    .gap(px(4.0))
                                    .child(
                                        Button::new("theme-sys")
                                            .xsmall()
                                            .map(|b| if self.theme == ThemePreference::System { b.primary() } else { b.secondary() })
                                            .label("System")
                                            .on_click(cx.listener(|this, _, _, cx| {
                                                this.theme = ThemePreference::System;
                                                cx.notify();
                                            })),
                                    )
                                    .child(
                                        Button::new("theme-dark")
                                            .xsmall()
                                            .map(|b| if self.theme == ThemePreference::Dark { b.primary() } else { b.secondary() })
                                            .label("Dark")
                                            .on_click(cx.listener(|this, _, _, cx| {
                                                this.theme = ThemePreference::Dark;
                                                cx.notify();
                                            })),
                                    )
                                    .child(
                                        Button::new("theme-light")
                                            .xsmall()
                                            .map(|b| if self.theme == ThemePreference::Light { b.primary() } else { b.secondary() })
                                            .label("Light")
                                            .on_click(cx.listener(|this, _, _, cx| {
                                                this.theme = ThemePreference::Light;
                                                cx.notify();
                                            })),
                                    ),
                            ),
                    )
                    .child(
                        div()
                            .pt(px(14.0))
                            .child(
                                Switch::new("autostart-switch")
                                    .checked(self.launch_at_login)
                                    .label("Launch at Windows login")
                                    .on_change(cx.listener(|this, checked, _, cx| {
                                        this.launch_at_login = *checked;
                                        cx.notify();
                                    })),
                            ),
                    ),
            )
            // Groq Voice Key section
            .child(
                div()
                    .p(px(12.0))
                    .rounded(px(10.0))
                    .bg(p.input)
                    .border_1()
                    .border_color(p.line)
                    .flex()
                    .flex_col()
                    .gap(px(8.0))
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .justify_between()
                            .child(
                                div()
                                    .text_xs()
                                    .font_weight(gpui::FontWeight::SEMIBOLD)
                                    .child("Voice Input (Groq Whisper)"),
                            )
                            .child(
                                div()
                                    .text_xs()
                                    .text_color(if groq_configured { p.green } else { p.muted })
                                    .child(if groq_configured {
                                        "Configured"
                                    } else {
                                        "Not configured"
                                    }),
                            ),
                    )
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .gap(px(6.0))
                            .child(
                                div()
                                    .flex_1()
                                    .child(Input::new(&self.groq_key_input).small().mask_toggle()),
                            )
                            .child(
                                Button::new("groq-save-btn")
                                    .small()
                                    .secondary()
                                    .label("Save Key")
                                    .disabled(self.groq_busy)
                                    .on_click(cx.listener(|this, _, window, cx| {
                                        this.save_groq_key(window, cx);
                                    })),
                            )
                            .when(groq_configured, |row| {
                                row.child(
                                    Button::new("groq-clear-btn")
                                        .small()
                                        .ghost()
                                        .label("Clear")
                                        .disabled(self.groq_busy)
                                        .on_click(cx.listener(|this, _, window, cx| {
                                            this.clear_groq_key(window, cx);
                                        })),
                                )
                            }),
                    ),
            )
            // Desktop Updates section
            .child(
                div()
                    .p(px(12.0))
                    .rounded(px(10.0))
                    .bg(p.input)
                    .border_1()
                    .border_color(p.line)
                    .flex()
                    .items_center()
                    .justify_between()
                    .gap(px(10.0))
                    .child(
                        div()
                            .flex()
                            .flex_col()
                            .gap(px(2.0))
                            .child(
                                div()
                                    .text_xs()
                                    .font_weight(gpui::FontWeight::SEMIBOLD)
                                    .child(format!("Desktop Client v{}", current_version())),
                            )
                            .child(
                                div()
                                    .text_xs()
                                    .text_color(p.muted)
                                    .child(if let Some(info) = &update_available_info {
                                        format!(
                                            "New release v{} ready to install",
                                            info.version.as_deref().unwrap_or("?")
                                        )
                                    } else {
                                        "Self-update via Hub /api/desktop/latest".to_string()
                                    }),
                            ),
                    )
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .gap(px(6.0))
                            .child(
                                Button::new("update-check-btn")
                                    .small()
                                    .secondary()
                                    .icon(Icon::new(IconName::RefreshCw).xsmall())
                                    .label(if self.update_busy { "Checking…" } else { "Check" })
                                    .disabled(self.update_busy || self.installing_update)
                                    .on_click(cx.listener(|this, _, _, cx| {
                                        this.trigger_update_check(cx);
                                    })),
                            )
                            .when_some(update_available_info, |row, info| {
                                row.child(
                                    Button::new("update-install-btn")
                                        .small()
                                        .primary()
                                        .label(if self.installing_update {
                                            "Installing…"
                                        } else {
                                            "Download & Install"
                                        })
                                        .disabled(self.installing_update)
                                        .on_click(cx.listener(move |this, _, _, cx| {
                                            this.install_update(info.clone(), cx);
                                        })),
                                )
                            }),
                    ),
            )
            .when_some(self.error_message.as_ref(), |this, err| {
                this.child(div().text_xs().text_color(p.red).child(err.clone()))
            })
            .when_some(self.status_message.as_ref(), |this, msg| {
                this.child(div().text_xs().text_color(p.green).child(msg.clone()))
            })
    }
}

pub fn open_settings_dialog(
    daemon: DaemonHandle,
    snapshot: DaemonSnapshot,
    check_updates_immediately: bool,
    on_toast: impl Fn(String, &mut Window, &mut App) + 'static,
    window: &mut Window,
    cx: &mut App,
) {
    let toast_cb: Rc<dyn Fn(String, &mut Window, &mut App)> = Rc::new(on_toast);
    let view = cx.new(|cx| {
        SettingsView::new(
            daemon,
            snapshot,
            check_updates_immediately,
            toast_cb,
            window,
            cx,
        )
    });
    let hub_url_input = view.read(cx).hub_url_input.clone();
    let initial_focus = Cell::new(true);

    window.open_dialog(cx, move |dialog, window, cx| {
        if initial_focus.replace(false) {
            hub_url_input.read(cx).focus_handle(cx).focus(window, cx);
        }
        let view_for_save = view.clone();
        dialog
            .title("Settings & Updates")
            .w(px(540.0))
            .child(view.clone())
            .footer(
                DialogFooter::new()
                    .child(
                        Button::new("settings-cancel-btn")
                            .secondary()
                            .label("Close")
                            .on_click(|_, window, cx| {
                                window.close_dialog(cx);
                            }),
                    )
                    .child(
                        Button::new("settings-save-btn")
                            .primary()
                            .label("Save Settings")
                            .on_click(move |_, window, cx| {
                                view_for_save.update(cx, |v, cx| {
                                    v.save_settings(window, cx);
                                });
                            }),
                    ),
            )
    });
}
