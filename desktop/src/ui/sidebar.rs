//! Sidebar matching the web shell (`polish.css` + `shell-ui.js`): serif brand, accent
//! "New chat", Recents, the project tree with an indented thread guide, and a footer
//! with the connection state and a live "N working" pill.

use std::collections::{HashMap, HashSet};

use gpui::{
    AppContext as _, Context, Entity, EventEmitter, InteractiveElement as _, IntoElement,
    ParentElement as _, Render, SharedString, StatefulInteractiveElement as _, Styled as _,
    Subscription, Window, div, hsla, prelude::FluentBuilder as _, px, svg,
};
use gpui_component::button::{Button, ButtonVariants as _};
use gpui_component::input::{Input, InputEvent, InputState};
use gpui_component::scroll::ScrollableElement as _;
use gpui_component::{Icon, IconName, Sizable as _};

use crate::api::types::{Conversation, Project};
use crate::config::{SortMode, ThemePreference};
use crate::daemon::tunnel::TunnelStatus;
use crate::daemon::{DaemonSnapshot, OFFLINE_AFTER_FAILURES};
use crate::daemon::inbox::{ThreadIndicator, indicator_of, is_archived, order_threads};
use crate::ui::shared::{
    RECENT_LIMIT, Route, SIDEBAR_PAGE_SIZE, agent_icon_svg, recent_threads, relative_age,
    sidebar_page_slice, working_count,
};
use crate::ui::theme::gpui_theme::HubPalette;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SidebarEvent {
    GoHome,
    OpenInbox,
    SelectThread(String),
    NewChat(Option<String>),
    ToggleSortMode,
    SaveProjectsPrefs {
        projects_open: bool,
        expanded_projects: Vec<String>,
    },
    ArchiveThread(String),
    RestoreThread(String),
    OpenUsage,
    CycleTheme,
    OpenSettings,
    Reconnect,
    CollapseSidebar,
    OpenSwitcher,
}

pub struct SidebarView {
    snapshot: DaemonSnapshot,
    route: Route,
    search_input: Entity<InputState>,
    search_query: String,
    show_archived: bool,
    projects_open: bool,
    expanded_projects: HashSet<String>,
    visible_projects_limit: usize,
    visible_threads_by_project: HashMap<String, usize>,
    last_daemon_prefs: Option<(bool, Vec<String>)>,
    pending_local_prefs: Option<(bool, Vec<String>)>,
    recents_open: bool,
    _subscriptions: Vec<Subscription>,
}

impl EventEmitter<SidebarEvent> for SidebarView {}

impl SidebarView {
    pub fn new(window: &mut Window, cx: &mut Context<Self>) -> Self {
        let search_input = cx.new(|cx| {
            InputState::new(window, cx)
                .placeholder("Search conversations")
                .clean_on_escape()
        });
        let sub = cx.subscribe_in(&search_input, window, |this, state, ev, _window, cx| {
            if matches!(ev, InputEvent::Change) {
                this.search_query = state.read(cx).value().to_string();
                cx.notify();
            }
        });
        Self {
            snapshot: DaemonSnapshot::default(),
            route: Route::Dashboard,
            search_input,
            search_query: String::new(),
            show_archived: false,
            projects_open: false,
            expanded_projects: HashSet::new(),
            visible_projects_limit: SIDEBAR_PAGE_SIZE,
            visible_threads_by_project: HashMap::new(),
            last_daemon_prefs: None,
            pending_local_prefs: None,
            recents_open: true,
            _subscriptions: vec![sub],
        }
    }

    pub fn sync_snapshot(
        &mut self,
        snapshot: &DaemonSnapshot,
        route: &Route,
        cx: &mut Context<Self>,
    ) {
        self.snapshot = snapshot.clone();
        self.route = route.clone();
        let mut expanded_sorted = snapshot.config.sidebar_expanded_projects.clone();
        expanded_sorted.sort();
        let incoming_prefs = (snapshot.config.sidebar_projects_open, expanded_sorted);
        if self.last_daemon_prefs.as_ref() != Some(&incoming_prefs) {
            self.last_daemon_prefs = Some(incoming_prefs.clone());
            if self.pending_local_prefs.as_ref() == Some(&incoming_prefs) {
                self.pending_local_prefs = None;
            } else if self.pending_local_prefs.is_none() {
                self.projects_open = incoming_prefs.0;
                self.expanded_projects = incoming_prefs.1.iter().cloned().collect();
            }
        }
        cx.notify();
    }

    fn emit_projects_prefs(&mut self, cx: &mut Context<Self>) {
        let mut expanded: Vec<String> = self.expanded_projects.iter().cloned().collect();
        expanded.sort();
        self.pending_local_prefs = Some((self.projects_open, expanded.clone()));
        cx.emit(SidebarEvent::SaveProjectsPrefs {
            projects_open: self.projects_open,
            expanded_projects: expanded,
        });
    }

    fn toggle_projects_open(&mut self, cx: &mut Context<Self>) {
        self.projects_open = !self.projects_open;
        if !self.projects_open {
            self.visible_projects_limit = SIDEBAR_PAGE_SIZE;
        }
        self.emit_projects_prefs(cx);
        cx.notify();
    }

    fn toggle_project_expand(&mut self, project_id: &str, cx: &mut Context<Self>) {
        if !self.expanded_projects.remove(project_id) {
            self.expanded_projects.insert(project_id.to_string());
        } else {
            self.visible_threads_by_project.remove(project_id);
        }
        self.emit_projects_prefs(cx);
        cx.notify();
    }

    fn grouped_projects(&self) -> Vec<(Project, Vec<Conversation>)> {
        let query = self.search_query.trim().to_ascii_lowercase();
        let mut by_project: HashMap<String, Vec<Conversation>> = HashMap::new();

        for conv in &self.snapshot.conversations {
            let archived = is_archived(conv);
            if archived != self.show_archived {
                continue;
            }
            if !query.is_empty() {
                let hay_title = conv.title.to_ascii_lowercase();
                let hay_proj = conv.project_name.to_ascii_lowercase();
                let hay_agent = conv.agent.to_ascii_lowercase();
                if !hay_title.contains(&query)
                    && !hay_proj.contains(&query)
                    && !hay_agent.contains(&query)
                {
                    continue;
                }
            }
            by_project
                .entry(conv.project_id.clone())
                .or_default()
                .push(conv.clone());
        }

        let mut result = Vec::new();
        let mut seen_ids = HashSet::new();

        for proj in &self.snapshot.projects {
            seen_ids.insert(proj.id.clone());
            let threads = by_project.remove(&proj.id).unwrap_or_default();
            if !query.is_empty()
                && threads.is_empty()
                && !proj.name.to_ascii_lowercase().contains(&query)
            {
                continue;
            }
            if self.show_archived && threads.is_empty() {
                continue;
            }
            result.push((proj.clone(), threads));
        }

        for (proj_id, threads) in by_project {
            if seen_ids.contains(&proj_id) || threads.is_empty() {
                continue;
            }
            let name = threads
                .first()
                .map(|c| c.project_name.clone())
                .filter(|n| !n.is_empty())
                .unwrap_or_else(|| proj_id.clone());
            result.push((
                Project {
                    id: proj_id,
                    name,
                    ..Default::default()
                },
                threads,
            ));
        }

        result
    }

    fn render_status_indicator(
        indicator: ThreadIndicator,
        p: &HubPalette,
    ) -> impl IntoElement {
        match indicator {
            ThreadIndicator::Working => Icon::new(IconName::LoaderCircle)
                .xsmall()
                .text_color(p.green)
                .flex_shrink_0()
                .into_any_element(),
            ThreadIndicator::Pending => div()
                .size(px(6.0))
                .rounded_full()
                .bg(p.yellow)
                .flex_shrink_0()
                .into_any_element(),
            ThreadIndicator::Blocked => div()
                .size(px(6.0))
                .rounded_full()
                .bg(p.red)
                .flex_shrink_0()
                .into_any_element(),
            ThreadIndicator::Done => div()
                .size(px(6.0))
                .rounded_full()
                .bg(p.green)
                .flex_shrink_0()
                .into_any_element(),
            ThreadIndicator::Idle => div()
                .size(px(5.0))
                .rounded_full()
                .bg(hsla(p.muted.h, p.muted.s, p.muted.l, 0.45))
                .flex_shrink_0()
                .into_any_element(),
        }
    }

    /// Section header like the web's `RECENTS` / `PROJECTS` labels.
    fn section_label(text: &'static str, p: &HubPalette) -> gpui::Div {
        div()
            .text_size(px(11.0))
            .font_weight(gpui::FontWeight::SEMIBOLD)
            .text_color(p.faint)
            .child(text)
    }

    /// Small text toggle (`.text-button`); pressed reads as accent-soft.
    fn text_toggle(
        id: &'static str,
        label: impl Into<SharedString>,
        pressed: bool,
        p: &HubPalette,
    ) -> gpui::Stateful<gpui::Div> {
        div()
            .id(id)
            .px(px(7.0))
            .py(px(3.0))
            .rounded(px(7.0))
            .cursor_pointer()
            .text_size(px(11.0))
            .font_weight(gpui::FontWeight::SEMIBOLD)
            .map(|d| {
                if pressed {
                    d.bg(p.accent_soft).text_color(p.accent_ink)
                } else {
                    d.text_color(p.muted).hover(|s| s.bg(p.hover).text_color(p.ink))
                }
            })
            .child(label.into())
    }

    /// First letter tile used when a project has no icon (`.project-fallback-icon`).
    fn project_tile(name: &str, p: &HubPalette) -> impl IntoElement {
        let letter = name
            .chars()
            .find(|c| c.is_alphanumeric())
            .map(|c| c.to_uppercase().to_string())
            .unwrap_or_else(|| "·".to_string());
        div()
            .size(px(20.0))
            .flex_shrink_0()
            .rounded(px(5.0))
            .bg(p.hover)
            .flex()
            .items_center()
            .justify_center()
            .text_size(px(11.0))
            .font_weight(gpui::FontWeight::SEMIBOLD)
            .text_color(p.muted)
            .child(letter)
    }

    fn connection_state(&self, p: &HubPalette) -> (gpui::Hsla, &'static str) {
        let snap = &self.snapshot;
        if snap.config.hub_url.is_empty() {
            (p.muted, "Setup needed")
        } else if !snap.connected && matches!(snap.tunnel_status, TunnelStatus::Error { .. }) {
            (p.red, "Tunnel error")
        } else if !snap.connected && matches!(snap.tunnel_status, TunnelStatus::Connecting { .. }) {
            (p.yellow, "Tunneling…")
        } else if snap.consecutive_failures >= OFFLINE_AFTER_FAILURES && !snap.connected {
            (p.red, "Offline")
        } else if snap.consecutive_failures > 0 {
            (p.yellow, "Reconnecting…")
        } else if snap.connected {
            (p.green, "Connected")
        } else {
            (p.yellow, "Connecting…")
        }
    }
}

impl Render for SidebarView {
    fn render(&mut self, _window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let p = HubPalette::current(cx);
        let actionable = self.snapshot.inbox.actionable_count;
        let groups = self.grouped_projects();
        let sort_mode = self.snapshot.config.sort_mode;
        let theme_pref = self.snapshot.config.theme;
        let is_inbox = matches!(self.route, Route::Inbox);
        let selected_id = match &self.route {
            Route::Conversation(id) => Some(id.clone()),
            _ => None,
        };
        let seen = self.snapshot.config.seen_done_stamps.clone();
        let now = chrono::Utc::now();

        let theme_icon = match theme_pref {
            ThemePreference::System => IconName::Palette,
            ThemePreference::Dark => IconName::Moon,
            ThemePreference::Light => IconName::Sun,
        };
        let theme_tooltip = match theme_pref {
            ThemePreference::System => "Theme: System (click to cycle)",
            ThemePreference::Dark => "Theme: Dark (click to cycle)",
            ThemePreference::Light => "Theme: Light (click to cycle)",
        };

        let (conn_color, conn_label) = self.connection_state(&p);
        let working = working_count(&self.snapshot.conversations);
        let healthy = conn_label == "Connected";
        let show_recents = !self.show_archived && self.search_query.trim().is_empty();
        let recents = if show_recents {
            recent_threads(&self.snapshot.conversations, RECENT_LIMIT)
        } else {
            Vec::new()
        };
        let recents_open = self.recents_open;

        div()
            .id("sidebar-root")
            .w(px(272.0))
            .h_full()
            .flex_shrink_0()
            .flex()
            .flex_col()
            .px(px(10.0))
            .py(px(10.0))
            .text_color(p.ink)
            // Brand + collapse
            .child(
                div()
                    .flex()
                    .items_center()
                    .justify_between()
                    .gap(px(4.0))
                    .mb(px(8.0))
                    .min_h(px(40.0))
                    .child(
                        div()
                            .id("sidebar-brand")
                            .px(px(8.0))
                            .py(px(4.0))
                            .rounded(px(10.0))
                            .cursor_pointer()
                            .hover(|s| s.bg(p.hover))
                            .on_click(cx.listener(|_, _, _, cx| {
                                cx.emit(SidebarEvent::GoHome);
                            }))
                            .font_family("Georgia")
                            .text_size(px(19.0))
                            .font_weight(gpui::FontWeight::MEDIUM)
                            .child("Agent Hub"),
                    )
                    .child(
                        Button::new("sidebar-collapse-btn")
                            .small()
                            .ghost()
                            .icon(Icon::new(IconName::PanelLeftClose).small().text_color(p.muted))
                            .tooltip("Hide sidebar (Ctrl+B)")
                            .on_click(cx.listener(|_, _, _, cx| {
                                cx.emit(SidebarEvent::CollapseSidebar);
                            })),
                    ),
            )
            // New chat: a nav row with an accent "+" disc
            .child(
                div()
                    .id("sidebar-new-chat")
                    .flex()
                    .items_center()
                    .gap(px(10.0))
                    .min_h(px(38.0))
                    .px(px(10.0))
                    .py(px(7.0))
                    .rounded(px(10.0))
                    .cursor_pointer()
                    .hover(|s| s.bg(p.hover))
                    .on_click(cx.listener(|_, _, _, cx| {
                        cx.emit(SidebarEvent::NewChat(None));
                    }))
                    .child(
                        div()
                            .size(px(22.0))
                            .flex_shrink_0()
                            .rounded_full()
                            .bg(p.accent)
                            .flex()
                            .items_center()
                            .justify_center()
                            .child(Icon::new(IconName::Plus).xsmall().text_color(p.on_accent)),
                    )
                    .child(
                        div()
                            .text_size(px(14.0))
                            .font_weight(gpui::FontWeight::SEMIBOLD)
                            .child("New chat"),
                    ),
            )
            // Search: quiet until hovered
            .child(
                div()
                    .my(px(2.0))
                    .px(px(4.0))
                    .rounded(px(10.0))
                    .hover(|s| s.bg(p.hover))
                    .child(
                        Input::new(&self.search_input)
                            .appearance(false)
                            .prefix(Icon::new(IconName::Search).small().text_color(p.muted))
                            .cleanable(true),
                    ),
            )
            // Needs you
            .child(
                div()
                    .id("sidebar-inbox-entry")
                    .flex()
                    .items_center()
                    .justify_between()
                    .min_h(px(38.0))
                    .px(px(10.0))
                    .rounded(px(10.0))
                    .cursor_pointer()
                    .when(is_inbox, |s| s.bg(p.raised).shadow_sm())
                    .hover(|s| s.bg(p.hover))
                    .on_click(cx.listener(|_, _, _, cx| {
                        cx.emit(SidebarEvent::OpenInbox);
                    }))
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .gap(px(10.0))
                            .child(Icon::new(IconName::Inbox).small().text_color(if actionable > 0 { p.ink } else { p.muted }))
                            .child(
                                div()
                                    .text_size(px(14.0))
                                    .font_weight(gpui::FontWeight::SEMIBOLD)
                                    .child("Needs you"),
                            ),
                    )
                    .when(actionable > 0, |this| {
                        this.child(
                            div()
                                .min_w(px(20.0))
                                .px(px(6.0))
                                .py(px(1.0))
                                .rounded_full()
                                .bg(p.accent)
                                .text_color(p.on_accent)
                                .text_size(px(11.0))
                                .font_weight(gpui::FontWeight::BOLD)
                                .flex()
                                .justify_center()
                                .child(actionable.to_string()),
                        )
                    }),
            )
            // Recents
            .when(!recents.is_empty(), |this| {
                this.child(
                    div()
                        .flex()
                        .flex_col()
                        .mt(px(14.0))
                        .flex_shrink_0()
                        .child(
                            div()
                                .id("sidebar-recents-toggle")
                                .flex()
                                .items_center()
                                .gap(px(4.0))
                                .min_h(px(26.0))
                                .px(px(10.0))
                                .rounded(px(7.0))
                                .cursor_pointer()
                                .on_click(cx.listener(|this, _, _, cx| {
                                    this.recents_open = !this.recents_open;
                                    cx.notify();
                                }))
                                .child(Self::section_label("RECENTS", &p))
                                .when(!recents_open, |row| {
                                    row.child(
                                        Icon::new(IconName::ChevronRight)
                                            .xsmall()
                                            .text_color(p.faint),
                                    )
                                }),
                        )
                        .when(recents_open, |col| {
                            col.child(div().flex().flex_col().pt(px(2.0)).children(
                                recents.into_iter().map(|conv| {
                                    let cid = conv.id.clone();
                                    let is_active = selected_id.as_deref() == Some(cid.as_str());
                                    let indicator = indicator_of(&conv, &seen);
                                    let age = relative_age(conv.updated_at.as_deref(), now);
                                    div()
                                        .id(SharedString::from(format!("recent-{cid}")))
                                        .flex()
                                        .items_center()
                                        .gap(px(9.0))
                                        .min_h(px(32.0))
                                        .px(px(10.0))
                                        .py(px(5.0))
                                        .rounded(px(9.0))
                                        .cursor_pointer()
                                        .text_size(px(13.5))
                                        .map(|row| {
                                            if is_active {
                                                row.bg(p.raised).shadow_sm().text_color(p.ink)
                                            } else {
                                                row.text_color(p.ink_2)
                                                    .hover(|s| s.bg(p.hover).text_color(p.ink))
                                            }
                                        })
                                        .on_click(cx.listener(move |_, _, _, cx| {
                                            cx.emit(SidebarEvent::SelectThread(cid.clone()));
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
                                                .child(conv.title.clone()),
                                        )
                                        .when(indicator != ThreadIndicator::Idle, |row| {
                                            row.child(Self::render_status_indicator(indicator, &p))
                                        })
                                        .child(
                                            div()
                                                .flex_shrink_0()
                                                .text_size(px(11.0))
                                                .text_color(p.faint)
                                                .child(age),
                                        )
                                }),
                            ))
                        }),
                )
            })
            // PROJECTS label + Sort / Archived toggles
            .child({
                let searching = !self.search_query.trim().is_empty();
                let projects_open = searching || self.show_archived || self.projects_open;
                let total_projects = groups.len();
                div()
                    .flex()
                    .items_center()
                    .justify_between()
                    .mt(px(14.0))
                    .min_h(px(26.0))
                    .pl(px(4.0))
                    .pr(px(6.0))
                    .pb(px(4.0))
                    .child(
                        div()
                            .id("sidebar-projects-toggle")
                            .flex()
                            .items_center()
                            .gap(px(4.0))
                            .px(px(6.0))
                            .py(px(3.0))
                            .rounded(px(7.0))
                            .cursor_pointer()
                            .hover(|s| s.bg(p.hover))
                            .on_click(cx.listener(|this, _, _, cx| {
                                this.toggle_projects_open(cx);
                            }))
                            .child(Self::section_label("PROJECTS", &p))
                            .when(!projects_open && total_projects > 0, |row| {
                                row.child(
                                    div()
                                        .text_size(px(11.0))
                                        .text_color(p.faint)
                                        .child(total_projects.to_string()),
                                )
                            })
                            .child(
                                Icon::new(if projects_open {
                                    IconName::ChevronDown
                                } else {
                                    IconName::ChevronRight
                                })
                                .xsmall()
                                .text_color(p.faint),
                            ),
                    )
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .gap(px(2.0))
                            .child(
                                Self::text_toggle(
                                    "sidebar-sort-btn",
                                    match sort_mode {
                                        SortMode::Tasks => "Sort: Tasks",
                                        SortMode::Recent => "Sort: Recent",
                                    },
                                    false,
                                    &p,
                                )
                                .on_click(cx.listener(|_, _, _, cx| {
                                    cx.emit(SidebarEvent::ToggleSortMode);
                                })),
                            )
                            .child(
                                Self::text_toggle("sidebar-archived-btn", "Archived", self.show_archived, &p)
                                    .on_click(cx.listener(|this, _, _, cx| {
                                        this.show_archived = !this.show_archived;
                                        cx.notify();
                                    })),
                            ),
                    )
            })
            // Projects / threads tree
            .child({
                let searching = !self.search_query.trim().is_empty();
                let projects_open = searching || self.show_archived || self.projects_open;
                let total_projects = groups.len();
                let (shown_projects, next_projects_reveal, remaining_projects) =
                    sidebar_page_slice(total_projects, self.visible_projects_limit, searching);
                let show_less_projects =
                    !searching && self.visible_projects_limit > SIDEBAR_PAGE_SIZE && total_projects > SIDEBAR_PAGE_SIZE;

                div()
                    .id("sidebar-projects-scroll")
                    .flex_1()
                    .min_h_0()
                    .overflow_y_scrollbar()
                    .flex()
                    .flex_col()
                    .pt(px(2.0))
                    .pb(px(10.0))
                    .when(projects_open && total_projects == 0, |this| {
                        this.child(
                            div()
                                .px(px(10.0))
                                .py(px(16.0))
                                .text_xs()
                                .text_color(p.muted)
                                .child(if self.show_archived {
                                    "No archived conversations."
                                } else if searching {
                                    "No matching conversations."
                                } else if self.snapshot.config.hub_url.is_empty() {
                                    "Configure your Hub URL in Settings to connect."
                                } else {
                                    "No conversations yet."
                                }),
                        )
                    })
                    .when(projects_open, |scroll| {
                        scroll
                            .children(groups.into_iter().take(shown_projects).map(|(project, threads)| {
                                let pid = project.id.clone();
                                let pid_for_toggle = pid.clone();
                                let pid_for_new = pid.clone();
                                let pid_for_more = pid.clone();
                                let is_collapsed = !searching && !self.expanded_projects.contains(&pid);
                                let ordered = order_threads(&threads, sort_mode, &seen);
                                let count = ordered.len();
                                let thread_limit = self
                                    .visible_threads_by_project
                                    .get(&pid)
                                    .copied()
                                    .unwrap_or(SIDEBAR_PAGE_SIZE);
                                let (shown_threads, next_threads_reveal, remaining_threads) =
                                    sidebar_page_slice(count, thread_limit, searching);
                                let any_working = ordered.iter().any(|e| {
                                    indicator_of(&e.conversation, &seen) == ThreadIndicator::Working
                                });
                                let can_create = !project.external && pid != "external";
                                let hdr_group = SharedString::from(format!("proj-hdr-{pid}"));

                                div()
                                    .id(SharedString::from(format!("proj-group-{pid}")))
                                    .flex()
                                    .flex_col()
                                    .mb(px(1.0))
                                    .child(
                                        div()
                                            .id(SharedString::from(format!("proj-hdr-{pid}")))
                                            .group(hdr_group.clone())
                                            .flex()
                                            .items_center()
                                            .gap(px(8.0))
                                            .min_h(px(36.0))
                                            .pl(px(10.0))
                                            .pr(px(8.0))
                                            .rounded(px(9.0))
                                            .cursor_pointer()
                                            .hover(|s| s.bg(p.hover))
                                            .on_click(cx.listener(move |this, _, _, cx| {
                                                this.toggle_project_expand(&pid_for_toggle, cx);
                                            }))
                                            .child(Self::project_tile(&project.name, &p))
                                            .child(
                                                div()
                                                    .flex_1()
                                                    .min_w_0()
                                                    .overflow_hidden()
                                                    .text_ellipsis()
                                                    .whitespace_nowrap()
                                                    .text_size(px(14.0))
                                                    .text_color(if is_collapsed { p.ink_2 } else { p.ink })
                                                    .child(project.name.clone()),
                                            )
                                            .when(any_working, |row| {
                                                row.child(
                                                    Icon::new(IconName::LoaderCircle)
                                                        .xsmall()
                                                        .text_color(p.green),
                                                )
                                            })
                                            .child(
                                                div()
                                                    .text_size(px(11.5))
                                                    .text_color(p.faint)
                                                    .group_hover(hdr_group.clone(), |s| s.opacity(0.0))
                                                    .child(count.to_string()),
                                            )
                                            .when(can_create, |this| {
                                                this.child(
                                                    div()
                                                        .id(SharedString::from(format!("proj-new-{pid}")))
                                                        .size(px(24.0))
                                                        .flex()
                                                        .items_center()
                                                        .justify_center()
                                                        .rounded(px(7.0))
                                                        .opacity(0.0)
                                                        .group_hover(hdr_group.clone(), |s| s.opacity(1.0))
                                                        .hover(|s| s.bg(p.press))
                                                        .on_click(cx.listener(move |_, _, _, cx| {
                                                            cx.stop_propagation();
                                                            cx.emit(SidebarEvent::NewChat(Some(
                                                                pid_for_new.clone(),
                                                            )));
                                                        }))
                                                        .child(
                                                            Icon::new(IconName::Plus)
                                                                .xsmall()
                                                                .text_color(p.muted),
                                                        ),
                                                )
                                            })
                                            .child(
                                                Icon::new(if is_collapsed {
                                                    IconName::ChevronRight
                                                } else {
                                                    IconName::ChevronDown
                                                })
                                                .xsmall()
                                                .text_color(p.faint),
                                            ),
                                    )
                                    .when(!is_collapsed && count > 0, |this| {
                                        this.child(
                                            div()
                                                .flex()
                                                .flex_col()
                                                .ml(px(19.0))
                                                .pl(px(10.0))
                                                .pt(px(2.0))
                                                .pb(px(6.0))
                                                .border_l_1()
                                                .border_color(p.line)
                                                .children(ordered.into_iter().take(shown_threads).map(|entry| {
                                                    let conv = entry.conversation;
                                                    let cid = conv.id.clone();
                                                    let cid_select = cid.clone();
                                                    let cid_action = cid.clone();
                                                    let is_active = selected_id.as_deref() == Some(cid.as_str());
                                                    let indicator = indicator_of(&conv, &seen);
                                                    let title = if conv.title.trim().is_empty() {
                                                        "Untitled".to_string()
                                                    } else {
                                                        conv.title.clone()
                                                    };
                                                    let indent = px((entry.depth.min(4) as f32) * 14.0);
                                                    let archived = is_archived(&conv);
                                                    let row_group = SharedString::from(format!("row-{cid}"));

                                                    div()
                                                        .id(SharedString::from(format!("thread-row-{cid}")))
                                                        .group(row_group.clone())
                                                        .flex()
                                                        .items_center()
                                                        .gap(px(8.0))
                                                        .min_h(px(32.0))
                                                        .pl(px(10.0) + indent)
                                                        .pr(px(6.0))
                                                        .py(px(5.0))
                                                        .rounded(px(9.0))
                                                        .cursor_pointer()
                                                        .text_size(px(13.5))
                                                        .map(|row| {
                                                            if is_active {
                                                                row.bg(p.raised).shadow_sm().text_color(p.ink)
                                                            } else {
                                                                row.text_color(p.ink_2)
                                                                    .hover(|s| s.bg(p.hover).text_color(p.ink))
                                                            }
                                                        })
                                                        .on_click(cx.listener(move |_, _, _, cx| {
                                                            cx.emit(SidebarEvent::SelectThread(
                                                                cid_select.clone(),
                                                            ));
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
                                                        .when(indicator != ThreadIndicator::Idle, |row| {
                                                            row.child(Self::render_status_indicator(indicator, &p))
                                                        })
                                                        .child(
                                                            div()
                                                                .id(SharedString::from(format!(
                                                                    "thread-arch-{cid}"
                                                                )))
                                                                .opacity(0.0)
                                                                .group_hover(row_group, |s| s.opacity(1.0))
                                                                .p(px(3.0))
                                                                .rounded(px(6.0))
                                                                .hover(|s| s.bg(p.press))
                                                                .on_click(cx.listener(move |_, _, _, cx| {
                                                                    cx.stop_propagation();
                                                                    if archived {
                                                                        cx.emit(SidebarEvent::RestoreThread(
                                                                            cid_action.clone(),
                                                                        ));
                                                                    } else {
                                                                        cx.emit(SidebarEvent::ArchiveThread(
                                                                            cid_action.clone(),
                                                                        ));
                                                                    }
                                                                }))
                                                                .child(
                                                                    Icon::new(if archived {
                                                                        IconName::RotateCw
                                                                    } else {
                                                                        IconName::Close
                                                                    })
                                                                    .xsmall()
                                                                    .text_color(p.muted),
                                                                ),
                                                        )
                                                }))
                                                .when(remaining_threads > 0, |col| {
                                                    col.child(
                                                        div()
                                                            .id(SharedString::from(format!("proj-more-{pid}")))
                                                            .flex()
                                                            .items_center()
                                                            .justify_between()
                                                            .px(px(10.0))
                                                            .py(px(5.0))
                                                            .mt(px(2.0))
                                                            .rounded(px(7.0))
                                                            .cursor_pointer()
                                                            .text_size(px(12.0))
                                                            .font_weight(gpui::FontWeight::SEMIBOLD)
                                                            .text_color(p.muted)
                                                            .hover(|s| s.bg(p.hover).text_color(p.ink))
                                                            .on_click(cx.listener(move |this, _, _, cx| {
                                                                let entry = this
                                                                    .visible_threads_by_project
                                                                    .entry(pid_for_more.clone())
                                                                    .or_insert(SIDEBAR_PAGE_SIZE);
                                                                *entry = entry.saturating_add(SIDEBAR_PAGE_SIZE);
                                                                cx.notify();
                                                            }))
                                                            .child(format!("Show {next_threads_reveal} more"))
                                                            .child(
                                                                div()
                                                                    .text_size(px(11.0))
                                                                    .text_color(p.faint)
                                                                    .child(format!("{remaining_threads} left")),
                                                            ),
                                                    )
                                                }),
                                        )
                                    })
                            }))
                            .when(remaining_projects > 0 || show_less_projects, |scroll| {
                                scroll.child(
                                    div()
                                        .flex()
                                        .items_center()
                                        .justify_between()
                                        .gap(px(4.0))
                                        .mt(px(4.0))
                                        .px(px(4.0))
                                        .when(remaining_projects > 0, |row| {
                                            row.child(
                                                div()
                                                    .id("sidebar-projects-more")
                                                    .flex_1()
                                                    .flex()
                                                    .items_center()
                                                    .justify_between()
                                                    .px(px(8.0))
                                                    .py(px(6.0))
                                                    .rounded(px(8.0))
                                                    .cursor_pointer()
                                                    .text_size(px(12.5))
                                                    .font_weight(gpui::FontWeight::SEMIBOLD)
                                                    .text_color(p.muted)
                                                    .hover(|s| s.bg(p.hover).text_color(p.ink))
                                                    .on_click(cx.listener(|this, _, _, cx| {
                                                        this.visible_projects_limit = this
                                                            .visible_projects_limit
                                                            .saturating_add(SIDEBAR_PAGE_SIZE);
                                                        cx.notify();
                                                    }))
                                                    .child(format!("Show {next_projects_reveal} more"))
                                                    .child(
                                                        div()
                                                            .text_size(px(11.0))
                                                            .text_color(p.faint)
                                                            .child(format!("{remaining_projects} left")),
                                                    ),
                                            )
                                        })
                                        .when(show_less_projects, |row| {
                                            row.child(
                                                div()
                                                    .id("sidebar-projects-less")
                                                    .px(px(8.0))
                                                    .py(px(6.0))
                                                    .rounded(px(8.0))
                                                    .cursor_pointer()
                                                    .text_size(px(12.0))
                                                    .font_weight(gpui::FontWeight::SEMIBOLD)
                                                    .text_color(p.faint)
                                                    .hover(|s| s.bg(p.hover).text_color(p.ink))
                                                    .on_click(cx.listener(|this, _, _, cx| {
                                                        this.visible_projects_limit = SIDEBAR_PAGE_SIZE;
                                                        cx.notify();
                                                    }))
                                                    .child("Show less"),
                                            )
                                        }),
                                )
                            })
                    })
            })
            // Footer: connection + live activity left, utilities right
            .child(div().h(px(1.0)).mx(px(6.0)).mt(px(4.0)).bg(p.line))
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap(px(2.0))
                    .pt(px(8.0))
                    .px(px(4.0))
                    .child(
                        div()
                            .id("sidebar-conn-pill")
                            .flex()
                            .items_center()
                            .gap(px(7.0))
                            .px(px(if working > 0 && healthy { 6.0 } else { 8.0 }))
                            .py(px(4.0))
                            .rounded_full()
                            .cursor_pointer()
                            .hover(|s| s.bg(p.hover))
                            .on_click(cx.listener(|this, _, _, cx| {
                                if this.snapshot.config.hub_url.is_empty() {
                                    cx.emit(SidebarEvent::OpenSettings);
                                } else {
                                    cx.emit(SidebarEvent::Reconnect);
                                }
                            }))
                            .child(div().size(px(7.0)).rounded_full().bg(conn_color))
                            // A healthy connection shrinks to its dot when the working pill
                            // needs the room; problems stay spelled out.
                            .when(!(working > 0 && healthy), |row| {
                                row.child(
                                    div()
                                        .text_size(px(12.0))
                                        .text_color(p.muted)
                                        .whitespace_nowrap()
                                        .child(conn_label),
                                )
                            }),
                    )
                    .when(working > 0, |row| {
                        row.child(
                            div()
                                .flex()
                                .items_center()
                                .gap(px(6.0))
                                .pl(px(7.0))
                                .pr(px(9.0))
                                .py(px(3.0))
                                .rounded_full()
                                .bg(p.accent_soft)
                                .text_color(p.accent_ink)
                                .text_size(px(11.5))
                                .font_weight(gpui::FontWeight::SEMIBOLD)
                                .whitespace_nowrap()
                                .child(Icon::new(IconName::LoaderCircle).xsmall().text_color(p.accent_ink))
                                .child(format!("{working} working")),
                        )
                    })
                    .child(div().flex_1())
                    .child(
                        Button::new("sidebar-usage-btn")
                            .small()
                            .ghost()
                            .icon(Icon::new(IconName::ChartPie).small().text_color(p.muted))
                            .tooltip("Usage limits")
                            .on_click(cx.listener(|_, _, _, cx| {
                                cx.emit(SidebarEvent::OpenUsage);
                            })),
                    )
                    .child(
                        Button::new("sidebar-theme-btn")
                            .small()
                            .ghost()
                            .icon(Icon::new(theme_icon).small().text_color(p.muted))
                            .tooltip(theme_tooltip)
                            .on_click(cx.listener(|_, _, _, cx| {
                                cx.emit(SidebarEvent::CycleTheme);
                            })),
                    )
                    .child(
                        Button::new("sidebar-settings-btn")
                            .small()
                            .ghost()
                            .icon(Icon::new(IconName::Settings).small().text_color(p.muted))
                            .tooltip("Settings & Updates")
                            .on_click(cx.listener(|_, _, _, cx| {
                                cx.emit(SidebarEvent::OpenSettings);
                            })),
                    ),
            )
    }
}
