//! "Needs you" inbox view matching `inbox-ui.js` (4 precedence groups,
//! click-to-open thread, Mark reviewed & Mark resolved buttons, Refresh).

use gpui::{
    Context, EventEmitter, InteractiveElement as _, IntoElement, ParentElement as _, Render,
    SharedString, StatefulInteractiveElement as _, Styled as _, Window, div,
    prelude::FluentBuilder as _, px, svg,
};
use gpui_component::button::{Button, ButtonVariants as _};
use gpui_component::scroll::ScrollableElement as _;
use gpui_component::{Disableable as _, Icon, IconName, Sizable as _};

use crate::daemon::DaemonSnapshot;
use crate::daemon::inbox::{InboxGroup, InboxItem, completion_stamp_for_seen, stamp_millis};
use crate::ui::shared::{agent_display_name, agent_icon_svg};
use crate::ui::theme::gpui_theme::HubPalette;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum InboxEvent {
    OpenThread(String),
    MarkReviewed {
        id: String,
        completion_stamp: String,
    },
    MarkResolved {
        id: String,
        error_signature: String,
    },
    /// Bulk actions, as on the web Needs you tab. Never offered for "Waiting on you": those
    /// are questions an agent is blocked on and need an actual answer.
    MarkAllReviewed {
        /// `(id, completion_stamp)`
        items: Vec<(String, String)>,
    },
    MarkAllResolved {
        /// `(id, error_signature)`
        items: Vec<(String, String)>,
    },
    DismissAllFinished {
        ids: Vec<String>,
    },
    Refresh,
}

pub struct InboxView {
    snapshot: DaemonSnapshot,
    /// A bulk action is running; its buttons are disabled so it can't be started twice.
    bulk_busy: bool,
}

impl EventEmitter<InboxEvent> for InboxView {}

impl InboxView {
    pub fn new(_cx: &mut Context<Self>) -> Self {
        Self {
            snapshot: DaemonSnapshot::default(),
            bulk_busy: false,
        }
    }

    pub fn set_bulk_busy(&mut self, busy: bool, cx: &mut Context<Self>) {
        self.bulk_busy = busy;
        cx.notify();
    }

    /// The bulk action for a group, if it deserves one (web `inbox-ui.js`: more than one item).
    fn bulk_action(items: &[InboxItem]) -> Option<(&'static str, InboxEvent)> {
        let group = items.first()?.group;
        let stamp_of = |item: &InboxItem| {
            item.conversation
                .completion_stamp
                .clone()
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| completion_stamp_for_seen(&item.conversation))
        };
        match group {
            InboxGroup::Review if items.len() > 1 => Some((
                "Mark all reviewed",
                InboxEvent::MarkAllReviewed {
                    items: items.iter().map(|i| (i.conversation.id.clone(), stamp_of(i))).collect(),
                },
            )),
            InboxGroup::Blocked => {
                let resolvable: Vec<(String, String)> = items
                    .iter()
                    .filter_map(|i| {
                        let sig = i.conversation.error_signature.clone().filter(|s| !s.is_empty())?;
                        Some((i.conversation.id.clone(), sig))
                    })
                    .collect();
                (resolvable.len() > 1)
                    .then_some(("Resolve all", InboxEvent::MarkAllResolved { items: resolvable }))
            }
            InboxGroup::Done if items.len() > 1 => Some((
                "Dismiss all",
                InboxEvent::DismissAllFinished {
                    ids: items.iter().map(|i| i.conversation.id.clone()).collect(),
                },
            )),
            _ => None,
        }
    }

    pub fn sync_snapshot(&mut self, snapshot: &DaemonSnapshot, cx: &mut Context<Self>) {
        self.snapshot = snapshot.clone();
        cx.notify();
    }

    fn format_relative_time(item: &InboxItem) -> String {
        let ms = stamp_millis(&item.conversation);
        if ms <= 0 {
            return String::new();
        }
        let now_ms = chrono::Utc::now().timestamp_millis();
        let secs = ((now_ms - ms) / 1000).max(0);
        if secs < 60 {
            "just now".to_string()
        } else if secs < 3600 {
            format!("{}m ago", secs / 60)
        } else if secs < 86_400 {
            format!("{}h ago", secs / 3600)
        } else {
            format!("{}d ago", secs / 86_400)
        }
    }

    fn render_item(
        &self,
        item: &InboxItem,
        p: &HubPalette,
        cx: &mut Context<Self>,
    ) -> gpui::AnyElement {
        let conv = &item.conversation;
        let id = conv.id.clone();
        let id_open = id.clone();
        let id_review = id.clone();
        let id_resolve = id.clone();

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
        let rel = Self::format_relative_time(item);
        let meta = if rel.is_empty() {
            format!("{proj} · {}", agent_display_name(&conv.agent))
        } else {
            format!("{proj} · {} · {rel}", agent_display_name(&conv.agent))
        };

        let (badge_bg, badge_fg) = match item.flag_tone.as_str() {
            "answer" | "terminal" => (p.warning_soft, p.yellow),
            "blocked" => (p.danger_soft, p.red),
            "review" | "done" => (p.success_soft, p.green),
            _ => (p.input, p.muted),
        };

        let stamp = conv
            .completion_stamp
            .clone()
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| completion_stamp_for_seen(conv));
        let err_sig = conv.error_signature.clone().unwrap_or_default();

        div()
            .id(SharedString::from(format!("inbox-item-{id}")))
            .flex()
            .flex_col()
            .gap(px(8.0))
            .p(px(14.0))
            .rounded(px(12.0))
            .bg(p.raised)
            .border_1()
            .border_color(p.line)
            .hover(|s| s.bg(p.hover))
            .cursor_pointer()
            .on_click(cx.listener(move |_, _, _, cx| {
                cx.emit(InboxEvent::OpenThread(id_open.clone()));
            }))
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap(px(10.0))
                    .child(
                        svg()
                            .data(agent_icon_svg(&conv.agent))
                            .size(px(20.0))
                            .flex_shrink_0(),
                    )
                    .child(
                        div()
                            .flex_1()
                            .min_w_0()
                            .flex()
                            .flex_col()
                            .gap(px(2.0))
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
                                            .font_weight(gpui::FontWeight::SEMIBOLD)
                                            .child(title),
                                    )
                                    .child(
                                        div()
                                            .px(px(8.0))
                                            .py(px(2.0))
                                            .rounded_full()
                                            .bg(badge_bg)
                                            .text_color(badge_fg)
                                            .text_xs()
                                            .font_weight(gpui::FontWeight::MEDIUM)
                                            .child(item.flag_text.clone()),
                                    ),
                            )
                            .child(div().text_xs().text_color(p.muted).child(meta)),
                    ),
            )
            .when(!item.detail.is_empty(), |this| {
                this.child(
                    div()
                        .text_sm()
                        .text_color(p.ink)
                        .pl(px(30.0))
                        .child(item.detail.clone()),
                )
            })
            .when(!item.options.is_empty(), |this| {
                let shown: Vec<String> = item.options.iter().take(4).cloned().collect();
                let extra = item.options.len().saturating_sub(4);
                this.child(
                    div()
                        .pl(px(30.0))
                        .flex()
                        .flex_wrap()
                        .gap(px(6.0))
                        .children(shown.into_iter().enumerate().map(|(idx, opt)| {
                            div()
                                .px(px(8.0))
                                .py(px(3.0))
                                .rounded(px(6.0))
                                .bg(p.input)
                                .border_1()
                                .border_color(p.line)
                                .text_xs()
                                .text_color(p.muted)
                                .child(format!("{}. {}", idx + 1, opt))
                        }))
                        .when(extra > 0, |row| {
                            row.child(
                                div()
                                    .px(px(6.0))
                                    .py(px(3.0))
                                    .text_xs()
                                    .text_color(p.muted)
                                    .child(format!("+{extra} more")),
                            )
                        }),
                )
            })
            .when(
                item.group == InboxGroup::Review
                    || (item.group == InboxGroup::Blocked && !err_sig.is_empty()),
                |this| {
                    this.child(
                        div()
                            .pl(px(30.0))
                            .flex()
                            .items_center()
                            .gap(px(8.0))
                            .when(item.group == InboxGroup::Review, |row| {
                                row.child(
                                    Button::new(SharedString::from(format!("review-{id}")))
                                        .small()
                                        .secondary()
                                        .label("Mark reviewed")
                                        .on_click(cx.listener(move |_, _, _, cx| {
                                            cx.stop_propagation();
                                            cx.emit(InboxEvent::MarkReviewed {
                                                id: id_review.clone(),
                                                completion_stamp: stamp.clone(),
                                            });
                                        })),
                                )
                            })
                            .when(item.group == InboxGroup::Blocked && !err_sig.is_empty(), |row| {
                                row.child(
                                    Button::new(SharedString::from(format!("resolve-{id}")))
                                        .small()
                                        .secondary()
                                        .label("Mark resolved")
                                        .on_click(cx.listener(move |_, _, _, cx| {
                                            cx.stop_propagation();
                                            cx.emit(InboxEvent::MarkResolved {
                                                id: id_resolve.clone(),
                                                error_signature: err_sig.clone(),
                                            });
                                        })),
                                )
                            }),
                    )
                },
            )
            .into_any_element()
    }

    fn render_group(
        &self,
        label: &'static str,
        hint: &'static str,
        items: &[InboxItem],
        p: &HubPalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let rendered_items: Vec<_> = items
            .iter()
            .map(|item| self.render_item(item, p, cx))
            .collect();
        let bulk = Self::bulk_action(items);
        let bulk_busy = self.bulk_busy;
        div()
            .flex()
            .flex_col()
            .gap(px(10.0))
            .mb(px(22.0))
            .child(
                div()
                    .flex()
                    .flex_col()
                    .gap(px(2.0))
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .gap(px(8.0))
                            .child(
                                div()
                                    .text_base()
                                    .font_weight(gpui::FontWeight::SEMIBOLD)
                                    .child(label),
                            )
                            .child(
                                div()
                                    .px(px(7.0))
                                    .py(px(1.0))
                                    .rounded_full()
                                    .bg(p.input)
                                    .text_xs()
                                    .text_color(p.muted)
                                    .child(items.len().to_string()),
                            )
                            .children(bulk.map(|(label, event)| {
                                div().ml_auto().child(
                                    Button::new(SharedString::from(format!("bulk-{label}")))
                                        .small()
                                        .secondary()
                                        .label(label)
                                        .disabled(bulk_busy)
                                        .on_click(cx.listener(move |_, _, _, cx| {
                                            cx.emit(event.clone());
                                        })),
                                )
                            })),
                    )
                    .child(div().text_xs().text_color(p.muted).child(hint)),
            )
            .child(
                div()
                    .flex()
                    .flex_col()
                    .gap(px(8.0))
                    .children(rendered_items),
            )
    }
}

impl Render for InboxView {
    fn render(&mut self, _window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let p = HubPalette::current(cx);
        let inbox = &self.snapshot.inbox;
        let actionable = inbox.actionable_count;
        let watching = inbox.watching_count;

        let status_text = if actionable > 0 {
            if watching > 0 {
                format!("{actionable} waiting on you · {watching} still working")
            } else {
                format!("{actionable} waiting on you")
            }
        } else if watching > 0 {
            format!("Nothing waiting on you · {watching} still working")
        } else {
            "Nothing waiting on you.".to_string()
        };

        let empty = inbox.answer.is_empty()
            && inbox.blocked.is_empty()
            && inbox.review.is_empty()
            && inbox.done.is_empty();

        div()
            .id("inbox-root")
            .size_full()
            .overflow_y_scrollbar()
            .px(px(32.0))
            .py(px(24.0))
            .child(
                div()
                    .max_w(px(780.0))
                    .mx_auto()
                    .flex()
                    .flex_col()
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .justify_between()
                            .mb(px(6.0))
                            .child(
                                div()
                                    .font_family("Georgia")
                                    .text_size(px(26.0))
                                    .child("Waiting on you"),
                            )
                            .child(
                                Button::new("inbox-refresh-btn")
                                    .small()
                                    .secondary()
                                    .icon(Icon::new(IconName::RefreshCw).xsmall())
                                    .label("Refresh")
                                    .on_click(cx.listener(|_, _, _, cx| {
                                        cx.emit(InboxEvent::Refresh);
                                    })),
                            ),
                    )
                    .child(
                        div()
                            .text_sm()
                            .text_color(p.muted)
                            .mb(px(24.0))
                            .child(status_text),
                    )
                    .when(empty, |this| {
                        this.child(
                            div()
                                .p(px(28.0))
                                .rounded(px(14.0))
                                .bg(p.raised)
                                .border_1()
                                .border_color(p.line)
                                .text_sm()
                                .text_color(p.muted)
                                .child("Nothing needs you right now."),
                        )
                    })
                    .when(!inbox.answer.is_empty(), |this| {
                        this.child(self.render_group(
                            "Waiting on you",
                            "Answer these and the agents continue.",
                            &inbox.answer,
                            &p,
                            cx,
                        ))
                    })
                    .when(!inbox.blocked.is_empty(), |this| {
                        this.child(self.render_group(
                            "Blocked",
                            "Failed or errored turns that need a decision.",
                            &inbox.blocked,
                            &p,
                            cx,
                        ))
                    })
                    .when(!inbox.review.is_empty(), |this| {
                        this.child(self.render_group(
                            "Ready for review",
                            "Mark a result reviewed when you are done with it.",
                            &inbox.review,
                            &p,
                            cx,
                        ))
                    })
                    .when(!inbox.done.is_empty(), |this| {
                        this.child(self.render_group(
                            "Finished since you last looked",
                            "Results you have not opened yet.",
                            &inbox.done,
                            &p,
                            cx,
                        ))
                    }),
            )
    }
}
