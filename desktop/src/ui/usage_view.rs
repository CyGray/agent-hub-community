//! Composer usage donut ring, click-to-toggle Usage popover, and full
//! Usage limits modal matching `usage-ui.js` and `desktop/src/daemon/usage.rs`.

#![cfg(windows)]

use crate::api::types::{AgentUsage, UsageSnapshot, UsageWindow};
use crate::daemon::DaemonHandle;
use crate::daemon::usage::{
    UsageBasis, UsageSeverity, countdown, get_indicator, relative, severity_for_percent,
};
use crate::ui::shared::{agent_display_name, agent_icon_svg};
use crate::ui::theme::gpui_theme::HubPalette;
use chrono::Utc;
use gpui::{
    AnyElement, App, AppContext as _, Bounds, Context, Entity, InteractiveElement as _, IntoElement,
    ParentElement as _, PathBuilder, Pixels, Render, Styled as _, Task, Window, canvas, div, point,
    prelude::FluentBuilder as _, px, relative as pct_rel,
};
use gpui_component::button::{Button, ButtonVariants as _};
use gpui_component::dialog::DialogFooter;
use gpui_component::scroll::ScrollableElement as _;
use gpui_component::switch::Switch;
use gpui_component::{Icon, IconName, Sizable as _, StyledExt as _, WindowExt as _, h_flex, v_flex};
use std::time::Duration;

fn severity_color(severity: UsageSeverity, palette: &HubPalette) -> gpui::Hsla {
    match severity {
        UsageSeverity::Ok => palette.green,
        UsageSeverity::Warn => palette.yellow,
        UsageSeverity::Low => palette.red,
        UsageSeverity::Unknown => palette.muted,
    }
}

fn format_percent(pct: f64) -> String {
    let clamped = pct.clamp(0.0, 100.0);
    if (clamped - clamped.round()).abs() < 0.05 {
        format!("{}%", clamped.round() as i64)
    } else {
        format!("{:.1}%", clamped)
    }
}

fn format_amount(num: f64) -> String {
    if (num - num.round()).abs() < 0.005 {
        format!("{}", num.round() as i64)
    } else {
        format!("{:.2}", num)
    }
}

/// Renders the compact circular usage donut indicator for the composer toolbar.
pub fn render_usage_donut(
    usage: Option<&UsageSnapshot>,
    agent: &str,
    model: Option<&str>,
    palette: &HubPalette,
    on_click: impl Fn(&mut Window, &mut App) + 'static,
) -> AnyElement {
    let indicator = usage.and_then(|u| get_indicator(u, agent, model));
    let severity = indicator
        .as_ref()
        .map(|b| b.severity)
        .unwrap_or(UsageSeverity::Unknown);
    let remaining = indicator.as_ref().and_then(|b| b.remaining_percent);
    let ring_color = severity_color(severity, palette);
    let track_color = palette.line;

    let tooltip = match &indicator {
        Some(b) if b.remaining_percent.is_some() => {
            let pct = b.remaining_percent.unwrap_or(0.0);
            let mut s = format!("{} left", format_percent(pct));
            if !b.label.is_empty() {
                s.push_str(&format!(" ({})", b.label));
            }
            if !b.agent_label.is_empty() {
                s.push_str(&format!(" · {}", b.agent_label));
            }
            if let Some(resets) = &b.resets_at {
                let cd = countdown(resets, Utc::now());
                if !cd.is_empty() {
                    s.push_str(&format!(" · Resets in {cd}"));
                }
            }
            s.push_str(" · Click to view usage limits");
            s
        }
        Some(b) => {
            let err = b.error.as_deref().unwrap_or("Usage unavailable");
            format!("{}: {err} · Click to view usage limits", b.agent_label)
        }
        None => format!(
            "{} usage · Click to view usage limits",
            agent_display_name(agent)
        ),
    };

    Button::new("composer-usage-donut")
        .ghost()
        .small()
        .tooltip(tooltip)
        .on_click(move |_, window, cx| on_click(window, cx))
        .child(
            div().size(px(20.)).flex().items_center().justify_center().child(
                canvas(
                    move |_, _, _| {},
                    move |bounds: Bounds<Pixels>, _, window, _| {
                        let center = bounds.center();
                        let radius =
                            (bounds.size.width.min(bounds.size.height).as_f32() * 0.5) - 2.2;
                        if radius <= 1.0 {
                            return;
                        }
                        let mut track = PathBuilder::stroke(px(2.4));
                        let steps = 36usize;
                        for step in 0..=steps {
                            let angle = (step as f32 / steps as f32) * std::f32::consts::TAU;
                            let pt = point(
                                px(center.x.as_f32() + radius * angle.cos()),
                                px(center.y.as_f32() + radius * angle.sin()),
                            );
                            if step == 0 {
                                track.move_to(pt);
                            } else {
                                track.line_to(pt);
                            }
                        }
                        if let Ok(path) = track.build() {
                            window.paint_path(path, track_color);
                        }

                        if let Some(pct) = remaining {
                            let frac = (pct.clamp(0.0, 100.0) / 100.0) as f32;
                            if frac > 0.005 {
                                let arc_steps = ((steps as f32) * frac).ceil().max(2.0) as usize;
                                let mut arc = PathBuilder::stroke(px(2.4));
                                let start_angle = -std::f32::consts::FRAC_PI_2;
                                let sweep = std::f32::consts::TAU * frac;
                                for step in 0..=arc_steps {
                                    let t = step as f32 / arc_steps as f32;
                                    let angle = start_angle + sweep * t;
                                    let pt = point(
                                        px(center.x.as_f32() + radius * angle.cos()),
                                        px(center.y.as_f32() + radius * angle.sin()),
                                    );
                                    if step == 0 {
                                        arc.move_to(pt);
                                    } else {
                                        arc.line_to(pt);
                                    }
                                }
                                if let Ok(path) = arc.build() {
                                    window.paint_path(path, ring_color);
                                }
                            }
                        }
                    },
                )
                .size(px(20.)),
            ),
        )
        .into_any_element()
}

/// Renders the detailed Usage popover card anchored above the composer usage button.
pub fn render_usage_popover(
    usage: Option<&UsageSnapshot>,
    agent: &str,
    model: Option<&str>,
    refreshing: bool,
    palette: &HubPalette,
    on_refresh: impl Fn(&mut Window, &mut App) + 'static,
    on_close: impl Fn(&mut Window, &mut App) + 'static,
    on_open_all: impl Fn(&mut Window, &mut App) + 'static,
) -> AnyElement {
    let indicator: Option<UsageBasis> = usage.and_then(|u| get_indicator(u, agent, model));
    let agent_label = indicator
        .as_ref()
        .map(|b| b.agent_label.clone())
        .unwrap_or_else(|| agent_display_name(agent).to_string());
    let model_label = model
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("Default model")
        .to_string();
        let on_refresh = std::rc::Rc::new(on_refresh);
    let on_close = std::rc::Rc::new(on_close);
    let on_open_all = std::rc::Rc::new(on_open_all);

    let norm_agent = if agent == "cmdc" { "cmd" } else { agent };
    let agent_entry = usage.and_then(|u| u.agents.iter().find(|a| a.agent == norm_agent));
    let now = Utc::now();

    v_flex()
        .w(px(320.))
        .p(px(14.))
        .rounded(px(16.))
        .bg(palette.raised)
        .border_1()
        .border_color(palette.line)
        .shadow_lg()
        .gap(px(10.))
        .child(
            h_flex()
                .items_center()
                .justify_between()
                .gap(px(8.))
                .child(
                    h_flex()
                        .items_center()
                        .gap(px(8.))
                        .min_w_0()
                        .child(
                            Icon::default()
                                .data(agent_icon_svg(agent))
                                .size(px(18.))
                                .text_color(palette.ink),
                        )
                        .child(
                            v_flex()
                                .min_w_0()
                                .child(
                                    div()
                                        .text_sm()
                                        .font_semibold()
                                        .text_color(palette.ink)
                                        .child(agent_label),
                                )
                                .child(
                                    div()
                                        .text_xs()
                                        .text_color(palette.muted)
                                        .truncate()
                                        .child(model_label),
                                ),
                        ),
                )
                .child(
                    h_flex()
                        .items_center()
                        .gap(px(2.))
                        .child({
                            let cb = on_refresh.clone();
                            Button::new("usage-pop-refresh")
                                .ghost()
                                .xsmall()
                                .loading(refreshing)
                                .icon(IconName::RefreshCw)
                                .tooltip("Refresh usage")
                                .on_click(move |_, window, cx| cb(window, cx))
                        })
                        .child({
                            let cb = on_close.clone();
                            Button::new("usage-pop-close")
                                .ghost()
                                .xsmall()
                                .icon(IconName::Close)
                                .tooltip("Close")
                                .on_click(move |_, window, cx| cb(window, cx))
                        }),
                ),
        )
        .child(match &indicator {
            None => div()
                .py(px(10.))
                .text_xs()
                .text_color(palette.muted)
                .child("Reading usage limits…")
                .into_any_element(),
            Some(b) if b.error.is_some() || b.remaining_percent.is_none() => div()
                .p(px(10.))
                .rounded(px(10.))
                .bg(palette.input)
                .text_xs()
                .text_color(palette.muted)
                .child(
                    b.error
                        .clone()
                        .unwrap_or_else(|| "Usage limits are unavailable.".to_string()),
                )
                .into_any_element(),
            Some(b) => {
                let pct = b.remaining_percent.unwrap_or(0.0);
                let color = severity_color(b.severity, palette);
                let tag_label = if b.exceeded {
                    "Exceeded"
                } else {
                    match b.severity {
                        UsageSeverity::Low => "Low",
                        UsageSeverity::Warn => "Warn",
                        UsageSeverity::Ok => "Healthy",
                        UsageSeverity::Unknown => "Unknown",
                    }
                };
                let basis_label = if !b.label.is_empty() {
                    if !b.group_name.is_empty() {
                        format!("{} · {}", b.label, b.group_name)
                    } else {
                        b.label.clone()
                    }
                } else {
                    "5-hour limit".to_string()
                };
                let reset_text = b
                    .resets_at
                    .as_deref()
                    .map(|iso| countdown(iso, now))
                    .filter(|s| !s.is_empty())
                    .map(|cd| format!("Resets in {cd}"))
                    .unwrap_or_else(|| "Reset time unknown".to_string());

                let mut extra_rows: Vec<(String, String, String)> = Vec::new();
                if let Some(entry) = agent_entry {
                    for group in &entry.groups {
                        for win in &group.windows {
                            let Some(rem) = win.remaining_percent.filter(|v| v.is_finite()) else {
                                continue;
                            };
                            let clamped = rem.clamp(0.0, 100.0);
                            if win.label == b.label && (clamped - pct).abs() < 0.01 {
                                continue;
                            }
                            let label = if !win.label.is_empty() {
                                win.label.clone()
                            } else if !group.name.is_empty() {
                                group.name.clone()
                            } else {
                                "Window".to_string()
                            };
                            let reset = win
                                .resets_at
                                .as_deref()
                                .map(|iso| countdown(iso, now))
                                .filter(|s| !s.is_empty())
                                .map(|cd| format!("(resets in {cd})"))
                                .unwrap_or_default();
                            extra_rows.push((label, format_percent(clamped), reset));
                        }
                    }
                }

                v_flex()
                    .gap(px(8.))
                    .child(
                        v_flex()
                            .p(px(10.))
                            .rounded(px(12.))
                            .bg(palette.input)
                            .gap(px(8.))
                            .child(
                                h_flex()
                                    .items_center()
                                    .justify_between()
                                    .child(
                                        h_flex()
                                            .items_center()
                                            .gap(px(6.))
                                            .child(
                                                div()
                                                    .text_lg()
                                                    .font_bold()
                                                    .text_color(palette.ink)
                                                    .child(format_percent(pct)),
                                            )
                                            .child(
                                                div()
                                                    .px(px(6.))
                                                    .py(px(2.))
                                                    .rounded_full()
                                                    .bg(color.opacity(0.16))
                                                    .text_xs()
                                                    .font_semibold()
                                                    .text_color(color)
                                                    .child(tag_label),
                                            ),
                                    )
                                    .child(
                                        div()
                                            .text_xs()
                                            .text_color(palette.muted)
                                            .child(basis_label),
                                    ),
                            )
                            .child(
                                div()
                                    .w_full()
                                    .h(px(6.))
                                    .rounded_full()
                                    .bg(palette.line)
                                    .child(
                                        div()
                                            .h_full()
                                            .w(pct_rel((pct.clamp(2.0, 100.0) / 100.0) as f32))
                                            .rounded_full()
                                            .bg(color),
                                    ),
                            )
                            .child(div().text_xs().text_color(palette.muted).child(reset_text)),
                    )
                    .when(!extra_rows.is_empty(), |box_| {
                        box_.child(v_flex().gap(px(4.)).children(extra_rows.into_iter().map(
                            |(lbl, pct_s, rst)| {
                                h_flex()
                                    .items_center()
                                    .justify_between()
                                    .text_xs()
                                    .child(div().text_color(palette.muted).child(lbl))
                                    .child(
                                        h_flex()
                                            .gap(px(4.))
                                            .child(
                                                div()
                                                    .font_semibold()
                                                    .text_color(palette.ink)
                                                    .child(pct_s),
                                            )
                                            .when(!rst.is_empty(), |r| {
                                                r.child(div().text_color(palette.muted).child(rst))
                                            }),
                                    )
                            },
                        )))
                    })
                    .into_any_element()
            }
        })
        .child(
            h_flex().pt(px(4.)).border_t_1().border_color(palette.line).child({
                let cb = on_open_all;
                Button::new("usage-pop-all")
                    .link()
                    .xsmall()
                    .label("All agent limits & auto-refresh →")
                    .on_click(move |_, window, cx| cb(window, cx))
            }),
        )
        .into_any_element()
}

/// Persistent entity driving the full Usage limits modal (`open_usage_dialog`).
pub struct UsageModalView {
    daemon: DaemonHandle,
    snapshot: Option<UsageSnapshot>,
    loading: bool,
    error: Option<String>,
    auto_refresh: bool,
    auto_task: Option<Task<()>>,
}

impl UsageModalView {
    pub fn new(daemon: DaemonHandle, cx: &mut Context<Self>) -> Self {
        let initial = daemon.snapshot().usage;
        let mut this = Self {
            daemon,
            snapshot: initial,
            loading: false,
            error: None,
            auto_refresh: false,
            auto_task: None,
        };
        this.trigger_refresh(false, cx);
        this
    }

    fn trigger_refresh(&mut self, force: bool, cx: &mut Context<Self>) {
        if self.loading {
            return;
        }
        self.loading = true;
        self.error = None;
        cx.notify();

        let daemon = self.daemon.clone();
        cx.spawn(async move |this, cx| {
            let rx = crate::ui::spawn_daemon(&daemon, {
                let d = daemon.clone();
                async move { d.refresh_usage(force).await }
            });
            if let Ok(result) = rx.await {
                let _ = this.update(cx, |view, cx| {
                    view.loading = false;
                    match result {
                        Ok(data) => {
                            view.snapshot = Some(data);
                            view.error = None;
                        }
                        Err(err) => {
                            view.error = Some(err.to_string());
                        }
                    }
                    cx.notify();
                });
            }
        })
        .detach();
    }

    fn set_auto_refresh(&mut self, enabled: bool, cx: &mut Context<Self>) {
        self.auto_refresh = enabled;
        self.auto_task = None;
        if enabled {
            let task = cx.spawn(async move |this, cx| {
                loop {
                    cx.background_executor()
                        .timer(Duration::from_secs(60))
                        .await;
                    let keep_going = this
                        .update(cx, |view, cx| {
                            if view.auto_refresh {
                                view.trigger_refresh(true, cx);
                                true
                            } else {
                                false
                            }
                        })
                        .unwrap_or(false);
                    if !keep_going {
                        break;
                    }
                }
            });
            self.auto_task = Some(task);
        }
        cx.notify();
    }

    fn render_window_row(&self, win: &UsageWindow, palette: &HubPalette) -> AnyElement {
        let now = Utc::now();
        let remaining = win
            .remaining_percent
            .filter(|v| v.is_finite())
            .map(|v| v.clamp(0.0, 100.0));
        let severity = severity_for_percent(remaining);
        let color = severity_color(severity, palette);
        let val_text = remaining
            .map(|v| format!("{} left", format_percent(v)))
            .unwrap_or_else(|| "Unavailable".to_string());
        let reset = win
            .resets_at
            .as_deref()
            .map(|iso| countdown(iso, now))
            .filter(|s| !s.is_empty())
            .map(|cd| format!("Resets in {cd}"))
            .unwrap_or_else(|| "No reset time reported".to_string());
        let amount = win
            .cap
            .filter(|&c| c > 0.0)
            .map(|cap| format!(" · {} of {} used", format_amount(win.used.unwrap_or(0.0)), format_amount(cap)))
            .unwrap_or_default();

        v_flex()
            .gap(px(5.))
            .child(
                h_flex()
                    .items_center()
                    .justify_between()
                    .child(
                        div()
                            .text_xs()
                            .font_medium()
                            .text_color(palette.ink)
                            .child(win.label.clone()),
                    )
                    .child(
                        div()
                            .text_xs()
                            .font_semibold()
                            .text_color(color)
                            .child(val_text),
                    ),
            )
            .child(
                div()
                    .w_full()
                    .h(px(6.))
                    .rounded_full()
                    .bg(palette.line)
                    .child(
                        div()
                            .h_full()
                            .w(pct_rel((remaining.unwrap_or(0.0) / 100.0) as f32))
                            .rounded_full()
                            .bg(color),
                    ),
            )
            .child(
                div()
                    .text_xs()
                    .text_color(palette.muted)
                    .child(format!("{reset}{amount}")),
            )
            .into_any_element()
    }

    fn render_agent_card(&self, agent: &AgentUsage, palette: &HubPalette) -> AnyElement {
        let now = Utc::now();
        let name = if agent.label.is_empty() {
            agent_display_name(&agent.agent).to_string()
        } else {
            agent.label.clone()
        };
        let mut meta_parts = Vec::new();
        if !agent.plan.is_empty() {
            meta_parts.push(agent.plan.clone());
        }
        if let Some(fetched) = agent.fetched_at.as_deref() {
            let rel = relative(fetched, now);
            if !rel.is_empty() {
                meta_parts.push(format!("updated {rel}"));
            }
        }
        let meta = meta_parts.join(" · ");

        v_flex()
            .p(px(14.))
            .rounded(px(12.))
            .bg(palette.input)
            .border_1()
            .border_color(palette.line)
            .gap(px(10.))
            .child(
                h_flex()
                    .items_center()
                    .justify_between()
                    .gap(px(8.))
                    .child(
                        h_flex()
                            .items_center()
                            .gap(px(8.))
                            .child(
                                Icon::default()
                                    .data(agent_icon_svg(&agent.agent))
                                    .size(px(16.))
                                    .text_color(palette.ink),
                            )
                            .child(
                                div()
                                    .text_sm()
                                    .font_semibold()
                                    .text_color(palette.ink)
                                    .child(name),
                            ),
                    )
                    .when(!meta.is_empty(), |h| {
                        h.child(div().text_xs().text_color(palette.muted).child(meta))
                    }),
            )
            .when(!agent.ok, |card| {
                card.child(
                    div()
                        .p(px(10.))
                        .rounded(px(8.))
                        .bg(palette.danger_soft)
                        .text_xs()
                        .text_color(palette.red)
                        .child(if agent.error.is_empty() {
                            "Usage is unavailable.".to_string()
                        } else {
                            agent.error.clone()
                        }),
                )
            })
            .when(agent.ok, |card| {
                card.children(agent.groups.iter().map(|group| {
                    v_flex()
                        .gap(px(8.))
                        .when(!group.name.is_empty(), |g| {
                            g.child(
                                div()
                                    .text_xs()
                                    .font_semibold()
                                    .text_color(palette.muted)
                                    .child(group.name.clone()),
                            )
                        })
                        .children(
                            group
                                .windows
                                .iter()
                                .map(|win| self.render_window_row(win, palette)),
                        )
                }))
            })
            .when(!agent.note.is_empty(), |card| {
                card.child(div().text_xs().text_color(palette.muted).child(agent.note.clone()))
            })
            .into_any_element()
    }
}

impl Render for UsageModalView {
    fn render(&mut self, _window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let palette = HubPalette::current(cx);
        let now = Utc::now();

        let status_text = if self.loading {
            "Refreshing usage limits…".to_string()
        } else if let Some(err) = &self.error {
            err.clone()
        } else if let Some(fetched) = self.snapshot.as_ref().and_then(|s| s.fetched_at.as_deref()) {
            let rel = relative(fetched, now);
            if rel.is_empty() {
                "Remaining 5-hour and weekly limits for every agent.".to_string()
            } else {
                format!("Updated {rel}")
            }
        } else {
            "Remaining 5-hour and weekly limits for every agent.".to_string()
        };

        v_flex()
            .w_full()
            .gap(px(12.))
            .child(
                h_flex()
                    .items_center()
                    .justify_between()
                    .gap(px(10.))
                    .child(
                        div()
                            .text_xs()
                            .text_color(if self.error.is_some() {
                                palette.red
                            } else {
                                palette.muted
                            })
                            .flex_1()
                            .child(status_text),
                    )
                    .child(
                        h_flex()
                            .items_center()
                            .gap(px(10.))
                            .child(
                                Switch::new("usage-modal-auto-refresh")
                                    .checked(self.auto_refresh)
                                    .label("Auto-refresh")
                                    .on_change(cx.listener(|this, checked, _, cx| {
                                        this.set_auto_refresh(*checked, cx);
                                    })),
                            )
                            .child(
                                Button::new("usage-modal-refresh")
                                    .outline()
                                    .small()
                                    .loading(self.loading)
                                    .icon(IconName::RefreshCw)
                                    .label("Refresh")
                                    .on_click(cx.listener(|this, _, _, cx| {
                                        this.trigger_refresh(true, cx);
                                    })),
                            ),
                    ),
            )
            .child(
                div()
                    .id("usage-modal-scroll")
                    .max_h(px(420.))
                    .overflow_y_scrollbar()
                    .child(match &self.snapshot {
                        Some(data) if !data.agents.is_empty() => v_flex()
                            .gap(px(10.))
                            .children(
                                data.agents
                                    .iter()
                                    .map(|agent| self.render_agent_card(agent, &palette)),
                            )
                            .into_any_element(),
                        Some(_) => div()
                            .py(px(24.))
                            .text_sm()
                            .text_color(palette.muted)
                            .child("No agent usage was returned.")
                            .into_any_element(),
                        None if self.loading => v_flex()
                            .gap(px(10.))
                            .children((0..2).map(|_| {
                                div()
                                    .h(px(88.))
                                    .rounded(px(12.))
                                    .bg(palette.input)
                                    .border_1()
                                    .border_color(palette.line)
                            }))
                            .into_any_element(),
                        None => div()
                            .py(px(24.))
                            .text_sm()
                            .text_color(palette.muted)
                            .child(
                                self.error
                                    .clone()
                                    .unwrap_or_else(|| "Usage is unavailable.".to_string()),
                            )
                            .into_any_element(),
                    }),
            )
    }
}

/// Opens the full Usage limits modal dialog, matching `ui-shell`'s required contract.
pub fn open_usage_dialog(daemon: DaemonHandle, window: &mut Window, cx: &mut App) {
    let view: Entity<UsageModalView> = cx.new(|cx| UsageModalView::new(daemon, cx));
    window.open_dialog(cx, move |dialog, _, _| {
        dialog
            .title("Usage Limits")
            .width(px(620.))
            .child(view.clone())
            .footer(
                DialogFooter::new().child(
                    Button::new("usage-modal-close")
                        .primary()
                        .label("Close")
                        .on_click(|_, window, cx| {
                            window.close_dialog(cx);
                        }),
                ),
            )
    });
}
