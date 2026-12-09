//! `Ctrl+K` quick switcher modal searching projects, conversations, and live
//! backend messages via `daemon.search(query, project_id, 20)`.

use std::cell::Cell;
use std::rc::Rc;

use gpui::{
    App, AppContext as _, Context, Entity, Focusable as _, InteractiveElement as _, IntoElement,
    KeyDownEvent, ParentElement as _, Render, SharedString, StatefulInteractiveElement as _,
    Styled as _, Subscription, Window, div, prelude::FluentBuilder as _, px, svg,
};
use gpui_component::WindowExt as _;
use gpui_component::button::{Button, ButtonVariants as _};
use gpui_component::input::{Input, InputEvent, InputState};
use gpui_component::scroll::ScrollableElement as _;
use gpui_component::{Icon, IconName, Sizable as _};

use crate::api::types::SearchHit;
use crate::daemon::{DaemonHandle, DaemonSnapshot};
use crate::ui::shared::{Route, agent_display_name, agent_icon_svg};
use crate::ui::spawn_daemon;
use crate::ui::theme::gpui_theme::HubPalette;

#[derive(Debug, Clone)]
struct SwitcherRow {
    id: String,
    title: String,
    subtitle: String,
    agent: Option<String>,
    route: Route,
}

struct SwitcherView {
    daemon: DaemonHandle,
    snapshot: DaemonSnapshot,
    query_input: Entity<InputState>,
    project_filter: Option<String>,
    selected_index: usize,
    local_rows: Vec<SwitcherRow>,
    remote_hits: Vec<SearchHit>,
    searching: bool,
    search_error: Option<String>,
    search_seq: u64,
    on_select: Rc<dyn Fn(Route, &mut Window, &mut App)>,
    _subscriptions: Vec<Subscription>,
}

impl SwitcherView {
    fn new(
        daemon: DaemonHandle,
        snapshot: DaemonSnapshot,
        on_select: Rc<dyn Fn(Route, &mut Window, &mut App)>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> Self {
        let query_input = cx.new(|cx| {
            InputState::new(window, cx)
                .placeholder("Search projects, conversations, or messages…")
        });

        let sub = cx.subscribe_in(&query_input, window, |this, state, ev, _window, cx| {
            if matches!(ev, InputEvent::Change) {
                let q = state.read(cx).value().to_string();
                this.on_query_changed(q, cx);
            }
        });

        let mut view = Self {
            daemon,
            snapshot,
            query_input,
            project_filter: None,
            selected_index: 0,
            local_rows: Vec::new(),
            remote_hits: Vec::new(),
            searching: false,
            search_error: None,
            search_seq: 0,
            on_select,
            _subscriptions: vec![sub],
        };
        view.rebuild_local_rows("");
        view
    }

    fn rebuild_local_rows(&mut self, query: &str) {
        let q = query.trim().to_ascii_lowercase();
        let mut rows = Vec::new();

        if q.is_empty() {
            rows.push(SwitcherRow {
                id: "view-dashboard".to_string(),
                title: "Dashboard".to_string(),
                subtitle: "Home · all projects".to_string(),
                agent: None,
                route: Route::Dashboard,
            });
            rows.push(SwitcherRow {
                id: "view-inbox".to_string(),
                title: format!(
                    "Needs you ({})",
                    self.snapshot.inbox.actionable_count
                ),
                subtitle: "View · waiting, blocked, review, done".to_string(),
                agent: None,
                route: Route::Inbox,
            });
        }

        for conv in &self.snapshot.conversations {
            if let Some(pid) = &self.project_filter {
                if &conv.project_id != pid {
                    continue;
                }
            }
            if !q.is_empty() {
                let matches = conv.title.to_ascii_lowercase().contains(&q)
                    || conv.project_name.to_ascii_lowercase().contains(&q)
                    || conv.agent.to_ascii_lowercase().contains(&q);
                if !matches {
                    continue;
                }
            }
            let title = if conv.title.trim().is_empty() {
                "Untitled".to_string()
            } else {
                conv.title.clone()
            };
            let proj = if conv.project_name.trim().is_empty() {
                "Project".to_string()
            } else {
                conv.project_name.clone()
            };
            rows.push(SwitcherRow {
                id: format!("conv-{}", conv.id),
                title,
                subtitle: format!("{proj} · {}", agent_display_name(&conv.agent)),
                agent: Some(conv.agent.clone()),
                route: Route::Conversation(conv.id.clone()),
            });
            if rows.len() >= 18 {
                break;
            }
        }

        self.local_rows = rows;
        let total = self.total_count();
        if total == 0 {
            self.selected_index = 0;
        } else if self.selected_index >= total {
            self.selected_index = total - 1;
        }
    }

    fn on_query_changed(&mut self, query: String, cx: &mut Context<Self>) {
        self.rebuild_local_rows(&query);
        let trimmed = query.trim().to_string();
        self.search_seq = self.search_seq.wrapping_add(1);
        let seq = self.search_seq;

        if trimmed.is_empty() {
            self.remote_hits.clear();
            self.searching = false;
            self.search_error = None;
            cx.notify();
            return;
        }

        self.searching = true;
        self.search_error = None;
        cx.notify();

        let daemon = self.daemon.clone();
        let project_id = self.project_filter.clone();
        cx.spawn(async move |this, cx| {
            let d = daemon.clone();
            let rx = spawn_daemon(&daemon, async move {
                d.search(&trimmed, project_id.as_deref(), 20).await
            });
            let result = rx.await;
            let _ = this.update(cx, |view, cx| {
                if view.search_seq != seq {
                    return;
                }
                view.searching = false;
                match result {
                    Ok(Ok(resp)) => {
                        view.remote_hits = resp.results;
                        view.search_error = None;
                    }
                    Ok(Err(err)) => {
                        view.remote_hits.clear();
                        view.search_error = Some(err.to_string());
                    }
                    Err(_) => {
                        view.remote_hits.clear();
                    }
                }
                let total = view.total_count();
                if total == 0 {
                    view.selected_index = 0;
                } else if view.selected_index >= total {
                    view.selected_index = total - 1;
                }
                cx.notify();
            });
        })
        .detach();
    }

    fn total_count(&self) -> usize {
        self.local_rows.len() + self.remote_hits.len()
    }

    fn route_at(&self, index: usize) -> Option<Route> {
        if index < self.local_rows.len() {
            return Some(self.local_rows[index].route.clone());
        }
        let hit_idx = index - self.local_rows.len();
        self.remote_hits
            .get(hit_idx)
            .map(|hit| Route::Conversation(hit.task_id.clone()))
    }

    fn activate_selected(&self, window: &mut Window, cx: &mut Context<Self>) {
        if let Some(route) = self.route_at(self.selected_index) {
            (self.on_select)(route, window, cx);
            window.close_dialog(cx);
        }
    }

    fn handle_key_down(
        &mut self,
        ev: &KeyDownEvent,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let mods = ev.keystroke.modifiers;
        let key = ev.keystroke.key.as_str();
        if mods.control && !mods.alt && !mods.shift && key.eq_ignore_ascii_case("k") {
            window.close_dialog(cx);
            cx.stop_propagation();
            return;
        }
        let total = self.total_count();
        match key {
            "down" => {
                if total > 0 {
                    self.selected_index = (self.selected_index + 1) % total;
                    cx.notify();
                }
                cx.stop_propagation();
            }
            "up" => {
                if total > 0 {
                    self.selected_index = if self.selected_index == 0 {
                        total - 1
                    } else {
                        self.selected_index - 1
                    };
                    cx.notify();
                }
                cx.stop_propagation();
            }
            "enter" => {
                self.activate_selected(window, cx);
                cx.stop_propagation();
            }
            "escape" => {
                window.close_dialog(cx);
                cx.stop_propagation();
            }
            _ => {}
        }
    }
}

impl Render for SwitcherView {
    fn render(&mut self, _window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let p = HubPalette::current(cx);
        let projects: Vec<_> = self
            .snapshot
            .projects
            .iter()
            .filter(|proj| !proj.external)
            .cloned()
            .collect();

        let status_line = if self.searching {
            "Searching messages…".to_string()
        } else if let Some(err) = &self.search_error {
            format!("Search error: {err}")
        } else if self.total_count() == 0 {
            "No matching projects, conversations, or messages.".to_string()
        } else if !self.remote_hits.is_empty() {
            format!(
                "{} local · {} message hits",
                self.local_rows.len(),
                self.remote_hits.len()
            )
        } else {
            "Choose a project, conversation, or view.".to_string()
        };

        div()
            .id("switcher-body")
            .flex()
            .flex_col()
            .gap(px(10.0))
            .on_key_down(cx.listener(Self::handle_key_down))
            .child(
                Input::new(&self.query_input)
                    .prefix(Icon::new(IconName::Search).small().text_color(p.muted))
                    .cleanable(true),
            )
            // Project filter chips
            .when(!projects.is_empty(), |this| {
                this.child(
                    div()
                        .flex()
                        .flex_wrap()
                        .gap(px(6.0))
                        .child(
                            Button::new("switcher-scope-all")
                                .xsmall()
                                .map(|b| {
                                    if self.project_filter.is_none() {
                                        b.primary()
                                    } else {
                                        b.secondary()
                                    }
                                })
                                .label("All projects")
                                .on_click(cx.listener(|this, _, _, cx| {
                                    this.project_filter = None;
                                    let q = this.query_input.read(cx).value().to_string();
                                    this.on_query_changed(q, cx);
                                })),
                        )
                        .children(projects.into_iter().take(6).map(|proj| {
                            let pid = proj.id.clone();
                            let active = self.project_filter.as_deref() == Some(pid.as_str());
                            Button::new(SharedString::from(format!("switcher-proj-{pid}")))
                                .xsmall()
                                .map(|b| if active { b.primary() } else { b.secondary() })
                                .label(proj.name)
                                .on_click(cx.listener(move |this, _, _, cx| {
                                    this.project_filter = Some(pid.clone());
                                    let q = this.query_input.read(cx).value().to_string();
                                    this.on_query_changed(q, cx);
                                }))
                        })),
                )
            })
            .child(div().text_xs().text_color(p.muted).child(status_line))
            // Results list
            .child(
                div()
                    .id("switcher-results-scroll")
                    .max_h(px(340.0))
                    .overflow_y_scrollbar()
                    .flex()
                    .flex_col()
                    .gap(px(4.0))
                    .children(self.local_rows.iter().enumerate().map(|(idx, row)| {
                        let active = idx == self.selected_index;
                        let route = row.route.clone();
                        div()
                            .id(SharedString::from(format!("sw-local-{}", row.id)))
                            .flex()
                            .items_center()
                            .gap(px(10.0))
                            .px(px(10.0))
                            .py(px(8.0))
                            .rounded(px(8.0))
                            .cursor_pointer()
                            .when(active, |s| s.bg(p.hover))
                            .hover(|s| s.bg(p.hover))
                            .on_click(cx.listener(move |this, _, window, cx| {
                                (this.on_select)(route.clone(), window, cx);
                                window.close_dialog(cx);
                            }))
                            .map(|el| {
                                if let Some(agent) = &row.agent {
                                    el.child(
                                        svg()
                                            .data(agent_icon_svg(agent))
                                            .size(px(18.0))
                                            .flex_shrink_0(),
                                    )
                                } else {
                                    el.child(
                                        Icon::new(IconName::LayoutDashboard)
                                            .small()
                                            .text_color(p.muted),
                                    )
                                }
                            })
                            .child(
                                div()
                                    .flex_1()
                                    .min_w_0()
                                    .flex()
                                    .flex_col()
                                    .child(
                                        div()
                                            .text_sm()
                                            .font_weight(gpui::FontWeight::MEDIUM)
                                            .overflow_hidden()
                                            .text_ellipsis()
                                            .whitespace_nowrap()
                                            .child(row.title.clone()),
                                    )
                                    .child(
                                        div()
                                            .text_xs()
                                            .text_color(p.muted)
                                            .overflow_hidden()
                                            .text_ellipsis()
                                            .whitespace_nowrap()
                                            .child(row.subtitle.clone()),
                                    ),
                            )
                    }))
                    .when(!self.remote_hits.is_empty(), |this| {
                        let base_idx = self.local_rows.len();
                        this.child(
                            div()
                                .pt(px(6.0))
                                .pb(px(2.0))
                                .px(px(6.0))
                                .text_size(px(10.0))
                                .font_weight(gpui::FontWeight::SEMIBOLD)
                                .text_color(p.muted)
                                .child("MESSAGE MATCHES"),
                        )
                        .children(self.remote_hits.iter().enumerate().map(|(offset, hit)| {
                            let idx = base_idx + offset;
                            let active = idx == self.selected_index;
                            let task_id = hit.task_id.clone();
                            let title = if hit.title.trim().is_empty() {
                                "Untitled".to_string()
                            } else {
                                hit.title.clone()
                            };
                            let snippet = hit.snippet.trim().replace('\n', " ");
                            div()
                                .id(SharedString::from(format!(
                                    "sw-hit-{}-{}",
                                    hit.task_id,
                                    hit.message_id.unwrap_or(offset as i64)
                                )))
                                .flex()
                                .flex_col()
                                .gap(px(2.0))
                                .px(px(10.0))
                                .py(px(8.0))
                                .rounded(px(8.0))
                                .cursor_pointer()
                                .when(active, |s| s.bg(p.hover))
                                .hover(|s| s.bg(p.hover))
                                .on_click(cx.listener(move |this, _, window, cx| {
                                    (this.on_select)(
                                        Route::Conversation(task_id.clone()),
                                        window,
                                        cx,
                                    );
                                    window.close_dialog(cx);
                                }))
                                .child(
                                    div()
                                        .flex()
                                        .items_center()
                                        .justify_between()
                                        .gap(px(8.0))
                                        .child(
                                            div()
                                                .flex_1()
                                                .min_w_0()
                                                .overflow_hidden()
                                                .text_ellipsis()
                                                .whitespace_nowrap()
                                                .text_sm()
                                                .font_weight(gpui::FontWeight::MEDIUM)
                                                .child(title),
                                        )
                                        .child(
                                            div()
                                                .text_xs()
                                                .text_color(p.muted)
                                                .child(hit.project_name.clone()),
                                        ),
                                )
                                .when(!snippet.is_empty(), |card| {
                                    card.child(
                                        div()
                                            .text_xs()
                                            .text_color(p.muted)
                                            .overflow_hidden()
                                            .text_ellipsis()
                                            .whitespace_nowrap()
                                            .child(snippet),
                                    )
                                })
                        }))
                    }),
            )
            .child(
                div()
                    .pt(px(4.0))
                    .border_t_1()
                    .border_color(p.line)
                    .text_xs()
                    .text_color(p.muted)
                    .child("↑↓ move · Enter open · Esc close · Ctrl+K"),
            )
    }
}

pub fn open_switcher_dialog(
    daemon: DaemonHandle,
    snapshot: DaemonSnapshot,
    on_select: impl Fn(Route, &mut Window, &mut App) + 'static,
    window: &mut Window,
    cx: &mut App,
) {
    let cb: Rc<dyn Fn(Route, &mut Window, &mut App)> = Rc::new(on_select);
    let view = cx.new(|cx| SwitcherView::new(daemon, snapshot, cb, window, cx));
    let query_input = view.read(cx).query_input.clone();
    let initial_focus = Cell::new(true);

    window.open_dialog(cx, move |dialog, window, cx| {
        if initial_focus.replace(false) {
            query_input.read(cx).focus_handle(cx).focus(window, cx);
        }
        dialog
            .title("Search and switch")
            .w(px(560.0))
            .child(view.clone())
    });
}
