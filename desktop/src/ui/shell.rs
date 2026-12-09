//! Root `HubShell` view combining `SidebarView`, Topbar, `Dashboard`,
//! `InboxView`, `ChatView`, thread action menus, dialogs, and toast banner.

use std::cell::Cell;
use std::collections::HashMap;
use std::time::Duration;

use gpui::{
    App, AppContext as _, Context, Entity, FocusHandle, Focusable, InteractiveElement as _,
    IntoElement, KeyDownEvent, ParentElement as _, Render, SharedString,
    StatefulInteractiveElement as _, Styled as _, Subscription, Window, div,
    prelude::FluentBuilder as _, px, svg,
};
use gpui_component::WindowExt as _;
use gpui_component::button::{Button, ButtonVariants as _};
use gpui_component::dialog::DialogFooter;
use gpui_component::input::{Input, InputState};
use gpui_component::menu::{DropdownMenu as _, PopupMenuItem};
use gpui_component::scroll::ScrollableElement as _;
use gpui_component::{Icon, IconName, Sizable as _};

use crate::api::types::{Conversation, Project};
use crate::config::{SortMode, ThemePreference};
use crate::daemon::inbox::{is_archived, order_threads};
use crate::daemon::{DaemonHandle, DaemonSnapshot};
use crate::platform::terminal::{launch_windows_terminal, open_url_in_browser};
use crate::ui::chat_view::ChatView;
use crate::ui::inbox_view::{InboxEvent, InboxView};
use crate::ui::model_picker::open_model_picker_dialog;
use crate::ui::settings_modal::open_settings_dialog;
use crate::ui::shared::{
    ChatCommand, DraftState, HEADLESS_TERMINAL_BLOCKED_MSG, Route, agent_display_name,
    agent_icon_svg, is_headless_hub_turn_running,
};
use crate::ui::sidebar::{SidebarEvent, SidebarView};
use crate::ui::spawn_daemon;
use crate::ui::switcher::open_switcher_dialog;
use crate::ui::theme::gpui_theme::{HubPalette, apply_hub_theme};
use crate::ui::theme::next_theme_preference;
use crate::ui::usage_view::open_usage_dialog;

pub struct HubShell {
    daemon: DaemonHandle,
    snapshot: DaemonSnapshot,
    route: Route,
    draft: Option<DraftState>,
    sidebar: Entity<SidebarView>,
    inbox_view: Entity<InboxView>,
    chat_view: Entity<ChatView>,
    toast: Option<(String, u64)>,
    toast_seq: u64,
    /// Ctrl+B hides the sidebar, like the web shell.
    sidebar_collapsed: bool,
    /// Dashboard project cards showing every thread instead of the first three.
    expanded_projects: std::collections::HashSet<String>,
    focus_handle: FocusHandle,
    _subscriptions: Vec<Subscription>,
}

impl Focusable for HubShell {
    fn focus_handle(&self, _cx: &App) -> FocusHandle {
        self.focus_handle.clone()
    }
}

impl HubShell {
    pub fn new(
        daemon: DaemonHandle,
        initial_route: Option<Route>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> Self {
        let snapshot = daemon.snapshot();
        let route = initial_route.unwrap_or_else(|| {
            if let Some(id) = snapshot.selected_id.clone() {
                Route::Conversation(id)
            } else {
                Route::Dashboard
            }
        });

        let sidebar = cx.new(|cx| SidebarView::new(window, cx));
        let inbox_view = cx.new(InboxView::new);
        let chat_view = cx.new(|cx| ChatView::new(daemon.clone(), window, cx));

        let sub_sidebar = cx.subscribe_in(&sidebar, window, |this, _, ev, window, cx| {
            this.handle_sidebar_event(ev.clone(), window, cx);
        });
        let sub_inbox = cx.subscribe_in(&inbox_view, window, |this, _, ev, window, cx| {
            this.handle_inbox_event(ev.clone(), window, cx);
        });
        let sub_chat = cx.subscribe_in(&chat_view, window, |this, _, ev, window, cx| {
            this.handle_chat_command(ev.clone(), window, cx);
        });
        let sub_appearance = cx.observe_window_appearance(window, |this, window, cx| {
            if this.snapshot.config.theme == ThemePreference::System {
                apply_hub_theme(ThemePreference::System, Some(window), cx);
                cx.notify();
            }
        });

        let mut shell = Self {
            daemon,
            snapshot: snapshot.clone(),
            route: route.clone(),
            draft: None,
            sidebar,
            inbox_view,
            chat_view,
            toast: None,
            toast_seq: 0,
            sidebar_collapsed: false,
            expanded_projects: std::collections::HashSet::new(),
            focus_handle: cx.focus_handle(),
            _subscriptions: vec![sub_sidebar, sub_inbox, sub_chat, sub_appearance],
        };

        shell.sync_children(cx);
        if let Route::Conversation(id) = &route {
            shell.request_select_conversation(id.clone(), window, cx);
        } else {
            shell.focus_handle.focus(window, cx);
        }
        shell
    }

    pub fn focused_task_id(&self) -> Option<String> {
        match &self.route {
            Route::Conversation(id) => Some(id.clone()),
            _ => None,
        }
    }

    pub fn sync_snapshot(
        &mut self,
        snapshot: DaemonSnapshot,
        _window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        self.snapshot = snapshot;
        self.sync_children(cx);
        cx.notify();
    }

    pub fn navigate_to(&mut self, route: Route, window: &mut Window, cx: &mut Context<Self>) {
        match route {
            Route::Dashboard => {
                self.route = Route::Dashboard;
                self.draft = None;
                self.daemon.set_window_focus(true, None);
                self.focus_handle.focus(window, cx);
                self.sync_children(cx);
                cx.notify();
            }
            Route::Inbox => {
                self.route = Route::Inbox;
                self.draft = None;
                self.daemon.set_window_focus(true, None);
                self.focus_handle.focus(window, cx);
                self.sync_children(cx);
                self.daemon.refresh_now();
                cx.notify();
            }
            Route::Conversation(id) => {
                self.draft = None;
                self.route = Route::Conversation(id.clone());
                self.request_select_conversation(id, window, cx);
            }
            Route::Draft => {
                self.start_new_draft(None, window, cx);
            }
        }
    }

    pub fn toggle_voice_recording(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if !matches!(self.route, Route::Conversation(_) | Route::Draft) {
            self.start_new_draft(None, window, cx);
        }
        self.chat_view.update(cx, |chat, cx| {
            chat.toggle_voice_recording(window, cx);
        });
    }

    pub fn open_settings_dialog(
        &mut self,
        check_updates: bool,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let shell_weak = cx.entity().downgrade();
        open_settings_dialog(
            self.daemon.clone(),
            self.snapshot.clone(),
            check_updates,
            move |msg, _window, cx| {
                let _ = shell_weak.update(cx, |shell, cx| {
                    shell.show_toast(msg, cx);
                });
            },
            window,
            cx,
        );
    }

    fn sync_children(&mut self, cx: &mut Context<Self>) {
        let route = self.route.clone();
        let snap = &self.snapshot;
        let draft = self.draft.as_ref();
        self.sidebar
            .update(cx, |s, cx| s.sync_snapshot(snap, &route, cx));
        self.inbox_view
            .update(cx, |i, cx| i.sync_snapshot(snap, cx));
        self.chat_view
            .update(cx, |c, cx| c.sync_snapshot(snap, draft, cx));
    }

    fn show_toast(&mut self, message: impl Into<String>, cx: &mut Context<Self>) {
        self.toast_seq = self.toast_seq.wrapping_add(1);
        let seq = self.toast_seq;
        self.toast = Some((message.into(), seq));
        cx.notify();

        cx.spawn(async move |this, cx| {
            cx.background_executor()
                .timer(Duration::from_millis(3500))
                .await;
            let _ = this.update(cx, |shell, cx| {
                if shell.toast.as_ref().is_some_and(|(_, s)| *s == seq) {
                    shell.toast = None;
                    cx.notify();
                }
            });
        })
        .detach();
    }

    fn start_new_draft(
        &mut self,
        project_id: Option<String>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if project_id.as_deref() == Some("external") {
            self.show_toast(
                "External contains discovered sessions; choose a named project.",
                cx,
            );
            return;
        }
        let chosen_project = project_id
            .or_else(|| {
                self.snapshot
                    .projects
                    .iter()
                    .find(|p| !p.external && p.id != "external")
                    .map(|p| p.id.clone())
            })
            .unwrap_or_default();
        if chosen_project.is_empty() {
            self.show_toast("Configure Hub URL & projects before starting a chat.", cx);
            return;
        }
        let mut draft = DraftState::new(chosen_project.clone());
        // Start from the project's saved branch choice (the listing carries it) so the Branch
        // field is right on first paint instead of flipping once the branch list loads.
        if let Some(project) = self.snapshot.projects.iter().find(|p| p.id == chosen_project) {
            let default_branch = crate::ui::shared::project_default_branch(Some(project), None);
            draft.apply_branch_preference(project.branch_preference.as_ref(), &default_branch);
        }
        self.draft = Some(draft.clone());
        self.route = Route::Draft;
        self.daemon.set_window_focus(true, None);
        self.chat_view.update(cx, |chat, cx| {
            chat.set_draft(Some(draft), cx);
            chat.focus_composer(window, cx);
        });
        self.sync_children(cx);
        cx.notify();
    }

    fn discard_draft(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        self.draft = None;
        self.chat_view.update(cx, |chat, cx| {
            chat.set_draft(None, cx);
        });
        self.navigate_to(Route::Dashboard, window, cx);
    }

    fn request_select_conversation(
        &mut self,
        id: String,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        self.draft = None;
        self.route = Route::Conversation(id.clone());
        self.daemon.set_window_focus(true, Some(id.clone()));
        self.chat_view.update(cx, |chat, cx| {
            chat.set_draft(None, cx);
            chat.focus_composer(window, cx);
        });
        self.sync_children(cx);
        cx.notify();

        let daemon = self.daemon.clone();
        cx.spawn(async move |this, cx| {
            let id_inner = id.clone();
            let d = daemon.clone();
            let rx = spawn_daemon(&daemon, async move { d.select_conversation(&id_inner).await });
            if let Ok(Err(err)) = rx.await {
                let _ = this.update(cx, |shell, cx| {
                    shell.show_toast(format!("Failed to load thread: {err}"), cx);
                });
            }
        })
        .detach();
    }

    fn run_archive(&self, id: String, archive: bool, cx: &mut Context<Self>) {
        let daemon = self.daemon.clone();
        cx.spawn(async move |this, cx| {
            let d = daemon.clone();
            let rx = spawn_daemon(&daemon, async move {
                if archive {
                    d.archive_conversation(&id).await
                } else {
                    d.restore_conversation(&id).await
                }
            });
            let result = rx.await;
            let _ = this.update(cx, |shell, cx| match result {
                Ok(Ok(_)) => shell.show_toast(
                    if archive {
                        "Conversation archived"
                    } else {
                        "Conversation restored"
                    },
                    cx,
                ),
                Ok(Err(err)) => shell.show_toast(err.to_string(), cx),
                Err(_) => {}
            });
        })
        .detach();
    }

    fn launch_terminal(&mut self, id: String, cx: &mut Context<Self>) {
        let blocked = self
            .snapshot
            .active_conversation
            .as_ref()
            .filter(|c| c.id == id)
            .or_else(|| self.snapshot.conversations.iter().find(|c| c.id == id))
            .is_some_and(is_headless_hub_turn_running);
        if blocked {
            self.show_toast(HEADLESS_TERMINAL_BLOCKED_MSG, cx);
            return;
        }
        let ssh_target = self.snapshot.config.ssh_target.trim().to_string();
        if ssh_target.is_empty() {
            self.show_toast(
                "Set your SSH target (user@host) in Settings first.",
                cx,
            );
            return;
        }
        self.show_toast("Checking live terminal session…", cx);

        let daemon = self.daemon.clone();
        cx.spawn(async move |this, cx| {
            let d = daemon.clone();
            let id_inner = id.clone();
            let rx = spawn_daemon(&daemon, async move {
                let mut snap = d.fetch_terminal(&id_inner).await?;
                if !snap.available || snap.session.as_deref().unwrap_or("").is_empty() {
                    let _ = d.resume_terminal(&id_inner).await?;
                    snap = d.fetch_terminal(&id_inner).await?;
                }
                Ok::<_, crate::api::HubError>(snap)
            });

            let result = rx.await;
            let _ = this.update(cx, |shell, cx| match result {
                Ok(Ok(snap)) => {
                    if !snap.available {
                        shell.show_toast(
                            snap.message.unwrap_or_else(|| {
                                "No verified live terminal session is available.".to_string()
                            }),
                            cx,
                        );
                        return;
                    }
                    let Some(session) = snap.session.as_deref().filter(|s| !s.is_empty()) else {
                        shell.show_toast(
                            snap.message
                                .unwrap_or_else(|| "No tmux session available.".to_string()),
                            cx,
                        );
                        return;
                    };
                    match launch_windows_terminal(&ssh_target, session) {
                        Ok(()) => shell.show_toast(format!("Opened wt.exe ({session})"), cx),
                        Err(err) => shell.show_toast(err, cx),
                    }
                }
                Ok(Err(err)) => shell.show_toast(format!("Terminal error: {err}"), cx),
                Err(_) => {}
            });
        })
        .detach();
    }

    fn open_in_browser(&mut self, id: Option<String>, cx: &mut Context<Self>) {
        let base = self.snapshot.config.hub_url.trim().trim_end_matches('/');
        if base.is_empty() {
            self.show_toast("Set your Hub URL in Settings first.", cx);
            return;
        }
        let target_url = match id {
            Some(tid) => format!(
                "{base}/#task={}",
                crate::api::HubClient::encode_segment(&tid)
            ),
            None => match &self.route {
                Route::Inbox => format!("{base}/#inbox"),
                Route::Conversation(tid) => format!(
                    "{base}/#task={}",
                    crate::api::HubClient::encode_segment(tid)
                ),
                _ => format!("{base}/"),
            },
        };
        if let Err(err) = open_url_in_browser(&target_url) {
            self.show_toast(err, cx);
        }
    }

    fn open_switcher(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let shell_weak = cx.entity().downgrade();
        open_switcher_dialog(
            self.daemon.clone(),
            self.snapshot.clone(),
            move |route, window, cx| {
                let _ = shell_weak.update(cx, |shell, cx| {
                    shell.navigate_to(route, window, cx);
                });
            },
            window,
            cx,
        );
    }

    fn open_rename_dialog(&self, id: String, window: &mut Window, cx: &mut Context<Self>) {
        let current_title = self
            .snapshot
            .conversations
            .iter()
            .find(|c| c.id == id)
            .map(|c| c.title.clone())
            .unwrap_or_default();
        let input = cx.new(|cx| {
            InputState::new(window, cx)
                .placeholder("Conversation title")
                .default_value(current_title)
        });
        let input_focus = input.clone();
        let initial_focus = Cell::new(true);
        let daemon = self.daemon.clone();
        let shell_weak = cx.entity().downgrade();

        window.open_dialog(cx, move |dialog, window, cx| {
            if initial_focus.replace(false) {
                input_focus.read(cx).focus_handle(cx).focus(window, cx);
            }
            let input_submit = input.clone();
            let id_submit = id.clone();
            let daemon_submit = daemon.clone();
            let shell_submit = shell_weak.clone();

            dialog
                .title("Rename conversation")
                .w(px(420.0))
                .child(Input::new(&input))
                .footer(
                    DialogFooter::new()
                        .child(
                            Button::new("rename-cancel")
                                .secondary()
                                .label("Cancel")
                                .on_click(|_, window, cx| window.close_dialog(cx)),
                        )
                        .child(
                            Button::new("rename-save")
                                .primary()
                                .label("Save name")
                                .on_click(move |_, window, cx| {
                                    let title = input_submit.read(cx).value().trim().to_string();
                                    if title.is_empty() {
                                        return;
                                    }
                                    let d = daemon_submit.clone();
                                    let id_inner = id_submit.clone();
                                    let shell_w = shell_submit.clone();
                                    window.close_dialog(cx);
                                    cx.spawn(async move |cx| {
                                        let d_inner = d.clone();
                                        let rx = spawn_daemon(&d, async move {
                                            d_inner.rename_conversation(&id_inner, &title).await
                                        });
                                        let res = rx.await;
                                        cx.update(|cx| {
                                            let _ = shell_w.update(cx, |shell, cx| match res {
                                                Ok(Ok(_)) => {
                                                    shell.show_toast("Conversation renamed", cx)
                                                }
                                                Ok(Err(err)) => {
                                                    shell.show_toast(err.to_string(), cx)
                                                }
                                                Err(_) => {}
                                            });
                                        });
                                    })
                                    .detach();
                                }),
                        ),
                )
        });
    }

    fn open_details_dialog(&self, id: String, window: &mut Window, cx: &mut Context<Self>) {
        let Some(conv) = self
            .snapshot
            .conversations
            .iter()
            .find(|c| c.id == id)
            .cloned()
        else {
            return;
        };

        let model = conv
            .model
            .clone()
            .or_else(|| conv.last_turn_settings.as_ref().and_then(|s| s.model.clone()))
            .unwrap_or_else(|| "Agent default".to_string());
        let thinking = conv
            .reasoning_effort
            .clone()
            .unwrap_or_else(|| "Agent default".to_string());
        let speed = match conv.service_tier.as_deref() {
            Some("fast" | "priority") => "Fast",
            Some("default") => "Standard",
            _ => "Agent default",
        };
        let access = if conv.permission_mode.as_deref() == Some("yolo") {
            "YOLO"
        } else if conv.read_only == Some(true) {
            "Read-only"
        } else {
            "Workspace write"
        };
        let tmux_str = match (&conv.tmux_session, &conv.session_name) {
            (Some(s), _) if !s.is_empty() => format!(
                "{s} · {}",
                if conv.tmux_available { "live" } else { "stopped" }
            ),
            (_, Some(s)) if !s.is_empty() => format!("{s} · not started"),
            _ => "Not attached".to_string(),
        };

        let rows: Vec<(&'static str, String)> = vec![
            ("Project", conv.project_name.clone()),
            ("Agent", agent_display_name(&conv.agent).to_string()),
            ("Model", model),
            ("Thinking", thinking),
            ("Speed", speed.to_string()),
            ("Access", access.to_string()),
            (
                "Session",
                conv.native_session_id
                    .clone()
                    .unwrap_or_else(|| "Not available".to_string()),
            ),
            ("tmux", tmux_str),
            ("Status", conv.status.clone()),
        ];

        window.open_dialog(cx, move |dialog, _window, cx| {
            let p = HubPalette::current(cx);
            dialog
                .title("Conversation details")
                .w(px(460.0))
                .child(
                    div()
                        .flex()
                        .flex_col()
                        .gap(px(10.0))
                        .children(rows.iter().map(|(label, val)| {
                            div()
                                .flex()
                                .flex_col()
                                .gap(px(2.0))
                                .child(div().text_xs().text_color(p.muted).child(*label))
                                .child(div().text_sm().text_color(p.ink).child(val.clone()))
                        })),
                )
                .footer(
                    DialogFooter::new().child(
                        Button::new("details-close")
                            .secondary()
                            .label("Close")
                            .on_click(|_, window, cx| window.close_dialog(cx)),
                    ),
                )
        });
    }

    fn handle_sidebar_event(
        &mut self,
        ev: SidebarEvent,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        match ev {
            SidebarEvent::GoHome => self.navigate_to(Route::Dashboard, window, cx),
            SidebarEvent::OpenInbox => self.navigate_to(Route::Inbox, window, cx),
            SidebarEvent::SelectThread(id) => {
                self.navigate_to(Route::Conversation(id), window, cx);
            }
            SidebarEvent::NewChat(proj) => self.start_new_draft(proj, window, cx),
            SidebarEvent::ToggleSortMode => {
                let mut cfg = self.snapshot.config.clone();
                cfg.sort_mode = match cfg.sort_mode {
                    SortMode::Tasks => SortMode::Recent,
                    SortMode::Recent => SortMode::Tasks,
                };
                let daemon = self.daemon.clone();
                cx.spawn(async move |this, cx| {
                    let d = daemon.clone();
                    let rx = spawn_daemon(&daemon, async move { d.save_config(cfg).await });
                    if let Ok(Err(err)) = rx.await {
                        let _ = this.update(cx, |shell, cx| {
                            shell.show_toast(format!("Failed to save sort mode: {err}"), cx);
                        });
                    }
                })
                .detach();
            }
            SidebarEvent::SaveProjectsPrefs {
                projects_open,
                expanded_projects,
            } => {
                let mut cfg = self.snapshot.config.clone();
                cfg.sidebar_projects_open = projects_open;
                cfg.sidebar_expanded_projects = expanded_projects;
                self.snapshot.config.sidebar_projects_open = cfg.sidebar_projects_open;
                self.snapshot.config.sidebar_expanded_projects =
                    cfg.sidebar_expanded_projects.clone();
                let daemon = self.daemon.clone();
                cx.spawn(async move |this, cx| {
                    let d = daemon.clone();
                    let rx = spawn_daemon(&daemon, async move { d.save_config(cfg).await });
                    if let Ok(Err(err)) = rx.await {
                        let _ = this.update(cx, |shell, cx| {
                            shell.show_toast(format!("Failed to save sidebar preference: {err}"), cx);
                        });
                    }
                })
                .detach();
            }
            SidebarEvent::ArchiveThread(id) => self.run_archive(id, true, cx),
            SidebarEvent::RestoreThread(id) => self.run_archive(id, false, cx),
            SidebarEvent::OpenUsage => open_usage_dialog(self.daemon.clone(), window, cx),
            SidebarEvent::CycleTheme => {
                let mut cfg = self.snapshot.config.clone();
                cfg.theme = next_theme_preference(cfg.theme);
                apply_hub_theme(cfg.theme, Some(window), cx);
                let daemon = self.daemon.clone();
                cx.spawn(async move |_, _| {
                    let d = daemon.clone();
                    let _ = spawn_daemon(&daemon, async move { d.save_config(cfg).await }).await;
                })
                .detach();
            }
            SidebarEvent::OpenSettings => self.open_settings_dialog(false, window, cx),
            SidebarEvent::Reconnect => {
                self.daemon.reconnect_now();
                self.show_toast("Reconnecting to Agent Hub…", cx);
            }
            SidebarEvent::CollapseSidebar => self.toggle_sidebar(cx),
            SidebarEvent::OpenSwitcher => self.open_switcher(window, cx),
        }
    }

    fn handle_inbox_event(
        &mut self,
        ev: InboxEvent,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        match ev {
            InboxEvent::OpenThread(id) => {
                self.navigate_to(Route::Conversation(id), window, cx);
            }
            InboxEvent::MarkReviewed {
                id,
                completion_stamp,
            } => {
                let daemon = self.daemon.clone();
                cx.spawn(async move |this, cx| {
                    let d = daemon.clone();
                    let rx = spawn_daemon(&daemon, async move {
                        d.mark_reviewed(&id, &completion_stamp).await
                    });
                    let res = rx.await;
                    let _ = this.update(cx, |shell, cx| match res {
                        Ok(Ok(_)) => shell.show_toast("Result marked reviewed.", cx),
                        Ok(Err(err)) => shell.show_toast(err.to_string(), cx),
                        Err(_) => {}
                    });
                })
                .detach();
            }
            InboxEvent::MarkResolved {
                id,
                error_signature,
            } => {
                let daemon = self.daemon.clone();
                cx.spawn(async move |this, cx| {
                    let d = daemon.clone();
                    let rx = spawn_daemon(&daemon, async move {
                        d.resolve_error(&id, &error_signature).await
                    });
                    let res = rx.await;
                    let _ = this.update(cx, |shell, cx| match res {
                        Ok(Ok(_)) => shell.show_toast("Error marked resolved.", cx),
                        Ok(Err(err)) => shell.show_toast(err.to_string(), cx),
                        Err(_) => {}
                    });
                })
                .detach();
            }
            InboxEvent::MarkAllReviewed { items } => {
                self.run_inbox_bulk(items.len(), "reviewed", cx, move |d| {
                    Box::pin(async move { d.mark_all_reviewed(items).await })
                });
            }
            InboxEvent::MarkAllResolved { items } => {
                self.run_inbox_bulk(items.len(), "resolved", cx, move |d| {
                    Box::pin(async move { d.resolve_all_errors(items).await })
                });
            }
            InboxEvent::DismissAllFinished { ids } => {
                let dismissed = self.daemon.dismiss_finished(&ids);
                self.show_toast(format!("Dismissed {dismissed} finished results."), cx);
            }
            InboxEvent::Refresh => {
                self.daemon.refresh_now();
                self.show_toast("Refreshing inbox…", cx);
            }
        }
    }

    /// Runs a "mark all …" action off the UI thread, locks the bulk buttons meanwhile, and
    /// reports how many succeeded.
    fn run_inbox_bulk(
        &mut self,
        count: usize,
        past_tense: &'static str,
        cx: &mut Context<Self>,
        run: impl FnOnce(DaemonHandle) -> std::pin::Pin<Box<dyn std::future::Future<Output = crate::daemon::inbox::BulkOutcome> + Send>>
            + 'static,
    ) {
        if count == 0 {
            return;
        }
        self.inbox_view.update(cx, |view, cx| view.set_bulk_busy(true, cx));
        self.show_toast(format!("Marking {count} results {past_tense}…"), cx);
        let daemon = self.daemon.clone();
        cx.spawn(async move |this, cx| {
            let fut = run(daemon.clone());
            let rx = spawn_daemon(&daemon, fut);
            let outcome = rx.await;
            let _ = this.update(cx, |shell, cx| {
                shell.inbox_view.update(cx, |view, cx| view.set_bulk_busy(false, cx));
                match outcome {
                    Ok(outcome) => shell.show_toast(outcome.summary(past_tense), cx),
                    Err(_) => shell.show_toast("Bulk action was interrupted.", cx),
                }
            });
        })
        .detach();
    }

    fn handle_chat_command(
        &mut self,
        cmd: ChatCommand,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        match cmd {
            ChatCommand::ShowToast(msg) => self.show_toast(msg, cx),
            ChatCommand::DraftUpdated(next) => {
                self.draft = Some(next);
                cx.notify();
            }
            ChatCommand::OpenThread(id) => self.navigate_to(Route::Conversation(id), window, cx),
            ChatCommand::DiscardDraft => self.discard_draft(window, cx),
            ChatCommand::LaunchTerminal(id) => self.launch_terminal(id, cx),
            ChatCommand::OpenInBrowser(id) => self.open_in_browser(Some(id), cx),
            ChatCommand::OpenModelPicker => {
                let shell_weak = cx.entity().downgrade();
                let shell_toast = cx.entity().downgrade();
                let mut picker_snapshot = self.snapshot.clone();
                if self.draft.is_none() && picker_snapshot.active_conversation.is_none() {
                    picker_snapshot.active_conversation = self.active_conversation().cloned();
                }
                open_model_picker_dialog(
                    self.daemon.clone(),
                    picker_snapshot,
                    self.draft.clone(),
                    move |updated_draft, _window, cx| {
                        let _ = shell_weak.update(cx, |shell, cx| {
                            shell.draft = Some(updated_draft.clone());
                            shell.chat_view.update(cx, |chat, cx| {
                                chat.set_draft(Some(updated_draft), cx);
                            });
                            shell.sync_children(cx);
                        });
                    },
                    move |msg, _window, cx| {
                        let _ = shell_toast.update(cx, |shell, cx| {
                            shell.show_toast(msg, cx);
                        });
                    },
                    window,
                    cx,
                );
            }
            ChatCommand::OpenUsageModal => open_usage_dialog(self.daemon.clone(), window, cx),
            ChatCommand::OpenGroqSettings => self.open_settings_dialog(false, window, cx),
            ChatCommand::OpenRenameModal(id) => self.open_rename_dialog(id, window, cx),
            ChatCommand::OpenDetailsModal(id) => self.open_details_dialog(id, window, cx),
        }
    }

    fn handle_key_down(&mut self, ev: &KeyDownEvent, window: &mut Window, cx: &mut Context<Self>) {
        let mods = ev.keystroke.modifiers;
        let key = ev.keystroke.key.as_str();

        if mods.control && !mods.alt && !mods.shift && key.eq_ignore_ascii_case("k") {
            self.open_switcher(window, cx);
            cx.stop_propagation();
            return;
        }
        if mods.control && !mods.alt && !mods.shift && key.eq_ignore_ascii_case("b") {
            self.toggle_sidebar(cx);
            cx.stop_propagation();
            return;
        }
        if mods.control && mods.shift && !mods.alt && key.eq_ignore_ascii_case("o") {
            self.open_in_browser(None, cx);
            cx.stop_propagation();
            return;
        }
        if mods.control && mods.shift && !mods.alt && key.eq_ignore_ascii_case("m") {
            self.toggle_voice_recording(window, cx);
            cx.stop_propagation();
            return;
        }
        if mods.control
            && !mods.alt
            && !mods.shift
            && key.eq_ignore_ascii_case("v")
            && matches!(self.route, Route::Conversation(_) | Route::Draft)
            && !window.has_focused_input(cx)
            && cx.read_from_clipboard().is_some_and(|item| {
                item.entries()
                    .iter()
                    .any(|e| matches!(e, gpui::ClipboardEntry::Image(_)))
            })
        {
            self.chat_view.update(cx, |chat, cx| {
                chat.paste_image_from_clipboard(window, cx);
            });
            cx.stop_propagation();
        }
    }

    fn toggle_sidebar(&mut self, cx: &mut Context<Self>) {
        self.sidebar_collapsed = !self.sidebar_collapsed;
        cx.notify();
    }

    fn active_conversation(&self) -> Option<&Conversation> {
        match &self.route {
            Route::Conversation(id) => self
                .snapshot
                .active_conversation
                .as_ref()
                .filter(|c| &c.id == id)
                .or_else(|| self.snapshot.conversations.iter().find(|c| &c.id == id)),
            _ => None,
        }
    }

    fn render_topbar(&self, p: &HubPalette, cx: &mut Context<Self>) -> impl IntoElement {
        let active_conv = self.active_conversation().cloned();
        let (heading, subtitle) = match &self.route {
            Route::Dashboard => (
                "Projects".to_string(),
                if self.snapshot.config.hub_url.is_empty() {
                    "Configure Hub URL in Settings".to_string()
                } else if self.snapshot.connected {
                    format!(
                        "{} projects · {} threads",
                        self.snapshot.projects.len(),
                        self.snapshot.conversations.len()
                    )
                } else if let Some(tunnel_msg) = self.snapshot.tunnel_status.summary_label() {
                    tunnel_msg
                } else {
                    self.snapshot
                        .last_error
                        .clone()
                        .unwrap_or_else(|| "Connecting…".to_string())
                },
            ),
            Route::Inbox => (
                "Needs you".to_string(),
                format!("{} waiting on you", self.snapshot.inbox.actionable_count),
            ),
            Route::Draft => {
                let proj_name = self
                    .draft
                    .as_ref()
                    .and_then(|d| {
                        self.snapshot
                            .projects
                            .iter()
                            .find(|p| p.id == d.project_id)
                            .map(|p| p.name.clone())
                    })
                    .unwrap_or_else(|| "Project".to_string());
                (
                    self.draft
                        .as_ref()
                        .map(|d| d.title.clone())
                        .unwrap_or_else(|| "New conversation".to_string()),
                    format!("{proj_name} · Draft"),
                )
            }
            Route::Conversation(_) => {
                if let Some(conv) = &active_conv {
                    let title = if conv.title.trim().is_empty() {
                        "Untitled".to_string()
                    } else {
                        conv.title.clone()
                    };
                    let proj = if conv.project_name.trim().is_empty() {
                        "Project"
                    } else {
                        conv.project_name.as_str()
                    };
                    (
                        title,
                        format!(
                            "{proj} · {} · {}",
                            agent_display_name(&conv.agent),
                            conv.status
                        ),
                    )
                } else {
                    ("Conversation".to_string(), "Loading…".to_string())
                }
            }
        };

        let conv_for_menu = active_conv.clone();
        let conv_for_term = active_conv.as_ref().map(|c| c.id.clone());
        let shell_weak = cx.entity().downgrade();

        div()
            .h(px(56.0))
            .flex_shrink_0()
            .flex()
            .items_center()
            .justify_between()
            .gap(px(6.0))
            .pl(px(16.0))
            .pr(px(12.0))
            .bg(p.canvas)
            .when(self.sidebar_collapsed, |bar| {
                bar.child(
                    Button::new("topbar-show-sidebar")
                        .small()
                        .ghost()
                        .icon(Icon::new(IconName::PanelLeftOpen).small())
                        .tooltip("Show sidebar (Ctrl+B)")
                        .on_click(cx.listener(|this, _, _, cx| this.toggle_sidebar(cx))),
                )
            })
            .child(
                div()
                    .flex_1()
                    .min_w_0()
                    .flex()
                    .flex_col()
                    .child(
                        div()
                            .text_size(px(15.0))
                            .font_weight(gpui::FontWeight::SEMIBOLD)
                            .overflow_hidden()
                            .text_ellipsis()
                            .whitespace_nowrap()
                            .child(heading),
                    )
                    .when(!subtitle.is_empty(), |col| {
                        col.child(
                            div()
                                .text_size(px(11.5))
                                .text_color(p.muted)
                                .overflow_hidden()
                                .text_ellipsis()
                                .whitespace_nowrap()
                                .child(subtitle),
                        )
                    }),
            )
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap(px(6.0))
                    .child(
                        Button::new("topbar-switcher-btn")
                            .small()
                            .ghost()
                            .icon(Icon::new(IconName::Search).small())
                            .tooltip("Search and switch (Ctrl+K)")
                            .on_click(cx.listener(|this, _, window, cx| {
                                this.open_switcher(window, cx);
                            })),
                    )
                    .when_some(conv_for_term, |row, cid| {
                        row.child(
                            Button::new("topbar-terminal-btn")
                                .small()
                                .secondary()
                                .icon(Icon::new(IconName::SquareTerminal).xsmall())
                                .label("Terminal")
                                .tooltip("Launch Windows Terminal SSH tmux session")
                                .on_click(cx.listener(move |this, _, _, cx| {
                                    this.launch_terminal(cid.clone(), cx);
                                })),
                        )
                    })
                    .child(
                        Button::new("topbar-browser-btn")
                            .small()
                            .ghost()
                            .icon(Icon::new(IconName::ExternalLink).small())
                            .tooltip("Open in Browser (Ctrl+Shift+O)")
                            .on_click(cx.listener(|this, _, _, cx| {
                                this.open_in_browser(None, cx);
                            })),
                    )
                    .child(
                        Button::new("topbar-new-btn")
                            .small()
                            .ghost()
                            .icon(Icon::new(IconName::Plus).small())
                            .tooltip("New chat")
                            .on_click(cx.listener(|this, _, window, cx| {
                                this.start_new_draft(None, window, cx);
                            })),
                    )
                    .when_some(conv_for_menu, |row, conv| {
                        let cid = conv.id.clone();
                        let archived = is_archived(&conv);
                        let shell_w = shell_weak.clone();
                        row.child(
                            Button::new("topbar-thread-menu")
                                .small()
                                .ghost()
                                .icon(Icon::new(IconName::Ellipsis).small())
                                .dropdown_menu(move |menu, _window, _cx| {
                                    let cid_rename = cid.clone();
                                    let cid_arch = cid.clone();
                                    let cid_details = cid.clone();
                                    let w1 = shell_w.clone();
                                    let w2 = shell_w.clone();
                                    let w3 = shell_w.clone();
                                    let w4 = shell_w.clone();
                                    menu.item(
                                        PopupMenuItem::new("Rename").on_click(move |_, window, cx| {
                                            let _ = w1.update(cx, |s, cx| {
                                                s.open_rename_dialog(cid_rename.clone(), window, cx);
                                            });
                                        }),
                                    )
                                    .item(
                                        PopupMenuItem::new(if archived {
                                            "Restore"
                                        } else {
                                            "Archive"
                                        })
                                        .on_click(move |_, _, cx| {
                                            let _ = w2.update(cx, |s, cx| {
                                                s.run_archive(cid_arch.clone(), !archived, cx);
                                            });
                                        }),
                                    )
                                    .separator()
                                    .item(
                                        PopupMenuItem::new("Conversation details").on_click(
                                            move |_, window, cx| {
                                                let _ = w3.update(cx, |s, cx| {
                                                    s.open_details_dialog(
                                                        cid_details.clone(),
                                                        window,
                                                        cx,
                                                    );
                                                });
                                            },
                                        ),
                                    )
                                    .item(
                                        PopupMenuItem::new("Voice & Settings").on_click(
                                            move |_, window, cx| {
                                                let _ = w4.update(cx, |s, cx| {
                                                    s.open_settings_dialog(false, window, cx);
                                                });
                                            },
                                        ),
                                    )
                                }),
                        )
                    }),
            )
    }

    fn render_dashboard(&self, p: &HubPalette, cx: &mut Context<Self>) -> impl IntoElement {
        use crate::ui::shared::{SPARK_SVG, greeting_for_hour};
        use chrono::Timelike as _;

        let seen = self.snapshot.config.seen_done_stamps.clone();
        let mut by_project: HashMap<String, Vec<Conversation>> = HashMap::new();
        for conv in &self.snapshot.conversations {
            if !is_archived(conv) {
                by_project
                    .entry(conv.project_id.clone())
                    .or_default()
                    .push(conv.clone());
            }
        }
        let latest = |threads: &[Conversation]| {
            threads
                .iter()
                .filter_map(|c| c.updated_at.clone())
                .max()
                .unwrap_or_default()
        };
        let mut cards: Vec<(Project, Vec<Conversation>)> = self
            .snapshot
            .projects
            .iter()
            .map(|proj| (proj.clone(), by_project.remove(&proj.id).unwrap_or_default()))
            .collect();
        // Most recently active first; empty projects last.
        cards.sort_by(|a, b| latest(&b.1).cmp(&latest(&a.1)));

        let needs_setup = self.snapshot.config.hub_url.trim().is_empty();
        let actionable = self.snapshot.inbox.actionable_count;
        let greeting = greeting_for_hour(chrono::Local::now().hour());
        let now = chrono::Utc::now();

        let chip = |id: &'static str, p: &HubPalette| {
            div()
                .id(id)
                .flex()
                .items_center()
                .gap(px(7.0))
                .min_h(px(32.0))
                .px(px(12.0))
                .rounded_full()
                .border_1()
                .border_color(p.line)
                .text_size(px(13.0))
                .text_color(p.ink_2)
                .cursor_pointer()
                .hover(|s| s.bg(p.hover).border_color(p.line_2).text_color(p.ink))
        };
        let kbd = |text: &'static str, p: &HubPalette| {
            div()
                .px(px(5.0))
                .rounded(px(5.0))
                .border_1()
                .border_color(p.line)
                .text_size(px(11.0))
                .text_color(p.faint)
                .child(text)
        };

        let mut columns: [Vec<gpui::AnyElement>; 2] = [Vec::new(), Vec::new()];
        for (idx, (proj, threads)) in cards.into_iter().enumerate() {
            let card = self.render_project_card(proj, threads, &seen, now, p, cx);
            columns[idx % 2].push(card.into_any_element());
        }
        let [left, right] = columns;

        div()
            .id("dashboard-scroll")
            .size_full()
            .overflow_y_scrollbar()
            .px(px(24.0))
            .pt(px(28.0))
            .pb(px(48.0))
            .child(
                div()
                    .max_w(px(980.0))
                    .mx_auto()
                    .flex()
                    .flex_col()
                    // Hero
                    .child(
                        div()
                            .mt(px(40.0))
                            .mb(px(28.0))
                            .flex()
                            .flex_col()
                            .items_center()
                            .child(
                                Icon::default()
                                    .data(SPARK_SVG)
                                    .size(px(40.0))
                                    .text_color(p.accent),
                            )
                            .child(
                                div()
                                    .mt(px(14.0))
                                    .mb(px(8.0))
                                    .font_family("Georgia")
                                    .text_size(px(38.0))
                                    .line_height(px(44.0))
                                    .text_color(p.ink)
                                    .child(greeting),
                            )
                            .child(
                                div()
                                    .mb(px(22.0))
                                    .text_size(px(14.5))
                                    .text_color(p.muted)
                                    .child("Pick up a session or hand an agent something new."),
                            )
                            .child(
                                div()
                                    .id("dash-hero-start")
                                    .w_full()
                                    .max_w(px(640.0))
                                    .min_h(px(56.0))
                                    .flex()
                                    .items_center()
                                    .gap(px(12.0))
                                    .pl(px(20.0))
                                    .pr(px(10.0))
                                    .py(px(10.0))
                                    .rounded(px(18.0))
                                    .bg(p.raised)
                                    .border_1()
                                    .border_color(p.line)
                                    .shadow_md()
                                    .cursor_pointer()
                                    .hover(|s| s.border_color(p.line_2).shadow_lg())
                                    .on_click(cx.listener(|this, _, window, cx| {
                                        this.start_new_draft(None, window, cx);
                                    }))
                                    .child(
                                        div()
                                            .flex_1()
                                            .text_size(px(15.0))
                                            .text_color(p.muted)
                                            .child("What should we work on?"),
                                    )
                                    .child(
                                        div()
                                            .size(px(36.0))
                                            .rounded(px(11.0))
                                            .bg(p.accent)
                                            .flex()
                                            .items_center()
                                            .justify_center()
                                            .child(
                                                Icon::new(IconName::ArrowUp)
                                                    .small()
                                                    .text_color(p.on_accent),
                                            ),
                                    ),
                            )
                            .child(
                                div()
                                    .mt(px(14.0))
                                    .flex()
                                    .flex_wrap()
                                    .justify_center()
                                    .gap(px(8.0))
                                    .child(
                                        chip("dash-chip-inbox", p)
                                            .on_click(cx.listener(|this, _, window, cx| {
                                                this.navigate_to(Route::Inbox, window, cx);
                                            }))
                                            .child("Needs you")
                                            .when(actionable > 0, |c| {
                                                c.child(
                                                    div()
                                                        .font_weight(gpui::FontWeight::BOLD)
                                                        .text_color(p.accent_ink)
                                                        .child(actionable.to_string()),
                                                )
                                            }),
                                    )
                                    .child(
                                        chip("dash-chip-search", p)
                                            .on_click(cx.listener(|this, _, window, cx| {
                                                this.open_switcher(window, cx);
                                            }))
                                            .child("Search")
                                            .child(kbd("Ctrl K", p)),
                                    )
                                    .child(
                                        chip("dash-chip-web", p)
                                            .on_click(cx.listener(|this, _, _, cx| {
                                                this.open_in_browser(None, cx);
                                            }))
                                            .child("Open web Hub"),
                                    ),
                            ),
                    )
                    .when(needs_setup, |this| {
                        this.child(
                            div()
                                .mb(px(20.0))
                                .p(px(16.0))
                                .rounded(px(14.0))
                                .bg(p.warning_soft)
                                .border_1()
                                .border_color(p.line)
                                .flex()
                                .items_center()
                                .justify_between()
                                .gap(px(12.0))
                                .child(
                                    div()
                                        .flex()
                                        .flex_col()
                                        .gap(px(2.0))
                                        .child(
                                            div()
                                                .text_sm()
                                                .font_weight(gpui::FontWeight::SEMIBOLD)
                                                .child("Connect to your Agent Hub server"),
                                        )
                                        .child(
                                            div()
                                                .text_xs()
                                                .text_color(p.muted)
                                                .child("Set your Hub URL (Tailscale HTTPS or http://localhost:8787) and SSH target in Settings."),
                                        ),
                                )
                                .child(
                                    Button::new("dash-open-settings")
                                        .small()
                                        .primary()
                                        .label("Open Settings")
                                        .on_click(cx.listener(|this, _, window, cx| {
                                            this.open_settings_dialog(false, window, cx);
                                        })),
                                ),
                        )
                    })
                    .child(
                        div()
                            .mb(px(12.0))
                            .text_size(px(12.0))
                            .font_weight(gpui::FontWeight::SEMIBOLD)
                            .text_color(p.faint)
                            .child("PROJECTS"),
                    )
                    .child(
                        div()
                            .flex()
                            .items_start()
                            .gap(px(16.0))
                            .child(div().flex_1().min_w_0().flex().flex_col().gap(px(16.0)).children(left))
                            .child(div().flex_1().min_w_0().flex().flex_col().gap(px(16.0)).children(right)),
                    ),
            )
    }

    /// One project card (`.project-card`): quiet surface, status stripe on the left,
    /// the first threads, and "Show N more".
    fn render_project_card(
        &self,
        proj: Project,
        threads: Vec<Conversation>,
        seen: &HashMap<String, String>,
        now: chrono::DateTime<chrono::Utc>,
        p: &HubPalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        use crate::daemon::inbox::{ThreadIndicator, indicator_of};
        use crate::ui::shared::relative_age;

        let pid = proj.id.clone();
        let pid_new = pid.clone();
        let pid_toggle = pid.clone();
        let ordered = order_threads(&threads, self.snapshot.config.sort_mode, seen);
        let indicators: Vec<ThreadIndicator> = ordered
            .iter()
            .map(|e| indicator_of(&e.conversation, seen))
            .collect();
        let working = indicators.iter().filter(|i| **i == ThreadIndicator::Working).count();
        let stripe = if indicators.contains(&ThreadIndicator::Blocked) {
            Some(p.red)
        } else if indicators.contains(&ThreadIndicator::Pending) {
            Some(p.yellow)
        } else if working > 0 {
            Some(p.green)
        } else {
            None
        };
        let total = ordered.len();
        let empty = total == 0;
        let last = threads.iter().filter_map(|c| c.updated_at.clone()).max();
        let age = relative_age(last.as_deref(), now);
        let meta = match (total, age.as_str()) {
            (0, _) => "No conversations yet".to_string(),
            (n, "") => format!("{n} conversation{}", if n == 1 { "" } else { "s" }),
            (n, "now") => format!("{n} conversation{} · just now", if n == 1 { "" } else { "s" }),
            (n, a) if a.ends_with(['m', 'h', 'd']) => {
                format!("{n} conversation{} · {a} ago", if n == 1 { "" } else { "s" })
            }
            (n, a) => format!("{n} conversation{} · {a}", if n == 1 { "" } else { "s" }),
        };
        let expanded = self.expanded_projects.contains(&pid);
        let shown = if expanded { total } else { total.min(3) };
        let hidden = total - shown;
        let can_create = !proj.external && pid != "external";
        let letter = proj
            .name
            .chars()
            .find(|c| c.is_alphanumeric())
            .map(|c| c.to_uppercase().to_string())
            .unwrap_or_default();

        div()
            .id(SharedString::from(format!("dash-card-{pid}")))
            .relative()
            .overflow_hidden()
            .flex()
            .flex_col()
            .gap(px(4.0))
            .pt(px(14.0))
            .px(px(14.0))
            .pb(px(10.0))
            .rounded(px(16.0))
            .border_1()
            .map(|card| {
                if empty {
                    card.border_dashed().border_color(p.line)
                } else {
                    card.bg(p.raised)
                        .border_color(p.line)
                        .shadow_sm()
                        .hover(|s| s.border_color(p.line_2).shadow_md())
                }
            })
            .when_some(stripe, |card, color| {
                card.child(
                    div()
                        .absolute()
                        .left_0()
                        .top_0()
                        .bottom_0()
                        .w(px(3.0))
                        .bg(color),
                )
            })
            .child(
                div()
                    .flex()
                    .items_start()
                    .gap(px(10.0))
                    .mb(px(6.0))
                    .child(
                        div()
                            .size(px(24.0))
                            .flex_shrink_0()
                            .rounded(px(7.0))
                            .bg(p.hover)
                            .flex()
                            .items_center()
                            .justify_center()
                            .text_size(px(12.0))
                            .font_weight(gpui::FontWeight::SEMIBOLD)
                            .text_color(p.muted)
                            .child(letter),
                    )
                    .child(
                        div()
                            .flex_1()
                            .min_w_0()
                            .flex()
                            .flex_col()
                            .child(
                                div()
                                    .text_size(px(15.0))
                                    .font_weight(gpui::FontWeight::SEMIBOLD)
                                    .overflow_hidden()
                                    .text_ellipsis()
                                    .whitespace_nowrap()
                                    .child(proj.name.clone()),
                            )
                            .child(div().text_size(px(12.0)).text_color(p.muted).child(meta)),
                    )
                    .when(can_create, |row| {
                        row.child(
                            Button::new(SharedString::from(format!("dash-new-{pid}")))
                                .small()
                                .ghost()
                                .icon(Icon::new(IconName::Plus).small().text_color(p.muted))
                                .tooltip("New chat in this project")
                                .on_click(cx.listener(move |this, _, window, cx| {
                                    this.start_new_draft(Some(pid_new.clone()), window, cx);
                                })),
                        )
                    }),
            )
            .when(working > 0, |card| {
                card.child(
                    div()
                        .flex()
                        .items_center()
                        .gap(px(6.0))
                        .px(px(2.0))
                        .pb(px(2.0))
                        .text_size(px(12.5))
                        .font_weight(gpui::FontWeight::SEMIBOLD)
                        .child(Icon::new(IconName::LoaderCircle).xsmall().text_color(p.green))
                        .child(format!("{working} working")),
                )
            })
            .children(ordered.into_iter().zip(indicators).take(shown).map(|(entry, indicator)| {
                let conv = entry.conversation;
                let cid = conv.id.clone();
                let title = if conv.title.trim().is_empty() {
                    "Untitled".to_string()
                } else {
                    conv.title.clone()
                };
                let attention = indicator != ThreadIndicator::Idle;
                div()
                    .id(SharedString::from(format!("dash-conv-{cid}")))
                    .flex()
                    .items_center()
                    .gap(px(9.0))
                    .min_h(px(36.0))
                    .px(px(8.0))
                    .rounded(px(9.0))
                    .cursor_pointer()
                    .text_size(px(13.5))
                    .text_color(if attention { p.ink } else { p.ink_2 })
                    .when(attention, |row| row.font_weight(gpui::FontWeight::SEMIBOLD))
                    .hover(|s| s.bg(p.hover).text_color(p.ink))
                    .on_click(cx.listener(move |this, _, window, cx| {
                        this.navigate_to(Route::Conversation(cid.clone()), window, cx);
                    }))
                    .child(
                        svg()
                            .data(agent_icon_svg(&conv.agent))
                            .size(px(16.0))
                            .flex_shrink_0(),
                    )
                    .child(
                        div()
                            .flex_1()
                            .min_w_0()
                            .overflow_hidden()
                            .text_ellipsis()
                            .whitespace_nowrap()
                            .child(title),
                    )
                    .map(|row| match indicator {
                        ThreadIndicator::Working => row.child(
                            Icon::new(IconName::LoaderCircle).xsmall().text_color(p.green),
                        ),
                        ThreadIndicator::Pending => {
                            row.child(div().size(px(6.0)).rounded_full().bg(p.yellow))
                        }
                        ThreadIndicator::Blocked => {
                            row.child(div().size(px(6.0)).rounded_full().bg(p.red))
                        }
                        ThreadIndicator::Done => {
                            row.child(div().size(px(6.0)).rounded_full().bg(p.green))
                        }
                        ThreadIndicator::Idle => row,
                    })
            }))
            .when(hidden > 0 || (expanded && total > 3), |card| {
                card.child(
                    div()
                        .id(SharedString::from(format!("dash-more-{pid}")))
                        .flex()
                        .items_center()
                        .gap(px(4.0))
                        .mt(px(2.0))
                        .px(px(8.0))
                        .py(px(6.0))
                        .rounded(px(8.0))
                        .cursor_pointer()
                        .text_size(px(12.5))
                        .font_weight(gpui::FontWeight::SEMIBOLD)
                        .text_color(p.muted)
                        .hover(|s| s.bg(p.hover).text_color(p.ink))
                        .on_click(cx.listener(move |this, _, _, cx| {
                            if !this.expanded_projects.remove(&pid_toggle) {
                                this.expanded_projects.insert(pid_toggle.clone());
                            }
                            cx.notify();
                        }))
                        .child(if hidden > 0 {
                            format!("Show {hidden} more")
                        } else {
                            "Show less".to_string()
                        })
                        .child(
                            Icon::new(if hidden > 0 {
                                IconName::ChevronDown
                            } else {
                                IconName::ChevronUp
                            })
                            .xsmall(),
                        ),
                )
            })
    }
}

impl Render for HubShell {
    fn render(&mut self, _window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let p = HubPalette::current(cx);

        // polish.css: the sidebar sits on the tinted base and the main column is a raised,
        // rounded sheet inset by 8 px.
        div()
            .id("hub-shell-root")
            .track_focus(&self.focus_handle)
            .on_key_down(cx.listener(Self::handle_key_down))
            .size_full()
            .relative()
            .flex()
            .bg(p.sidebar)
            .text_color(p.ink)
            .when(!self.sidebar_collapsed, |root| root.child(self.sidebar.clone()))
            .child(
                div()
                    .flex_1()
                    .min_w_0()
                    .my(px(8.0))
                    .mr(px(8.0))
                    .when(self.sidebar_collapsed, |main| main.ml(px(8.0)))
                    .flex()
                    .flex_col()
                    .rounded(px(16.0))
                    .overflow_hidden()
                    .bg(p.canvas)
                    .border_1()
                    .border_color(p.line)
                    .shadow_sm()
                    .child(self.render_topbar(&p, cx))
                    .child(
                        div()
                            .flex_1()
                            .min_h_0()
                            .w_full()
                            .map(|main| match &self.route {
                                Route::Dashboard => main.child(self.render_dashboard(&p, cx)),
                                Route::Inbox => main.child(self.inbox_view.clone()),
                                Route::Conversation(_) | Route::Draft => {
                                    main.child(self.chat_view.clone())
                                }
                            }),
                    ),
            )
            .when_some(self.toast.as_ref(), |root, (msg, _)| {
                root.child(
                    div()
                        .absolute()
                        .bottom(px(20.0))
                        .left_0()
                        .right_0()
                        .flex()
                        .justify_center()
                        .child(
                            div()
                                .px(px(14.0))
                                .py(px(8.0))
                                .rounded_full()
                                .bg(p.ink)
                                .text_color(p.canvas)
                                .text_size(px(13.0))
                                .font_weight(gpui::FontWeight::MEDIUM)
                                .shadow_lg()
                                .child(msg.clone()),
                        ),
                )
            })
    }
}
