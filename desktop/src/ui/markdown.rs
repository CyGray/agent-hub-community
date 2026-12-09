//! Windows GPUI message, Markdown, GitHub callout, code block, Activity, and
//! interactive Prompt card rendering.

#![cfg(windows)]

use crate::api::types::{Message, PendingPrompt, QueuedMessage};
use crate::ui::markdown_parse::{
    ActivityEntry, ActivityGroup, CalloutKind, MarkdownSegment, extract_user_display_text,
    parse_markdown_segments,
};
use crate::ui::theme::gpui_theme::HubPalette;
use gpui::{
    AnyElement, App, ClipboardItem, ElementId, InteractiveElement as _, IntoElement,
    ParentElement as _, SharedString, StatefulInteractiveElement as _, StyleRefinement, Styled as _,
    Window, div, prelude::FluentBuilder as _, px,
};
use gpui_component::button::{Button, ButtonVariants as _};
use gpui_component::text::{TextView, TextViewStyle};
use gpui_component::{ActiveTheme as _, Icon, IconName, Sizable as _, StyledExt as _, h_flex, v_flex};
use crate::ui::file_ref::{FileRef, linkify_inline_code_refs, parse_link_target};
use std::rc::Rc;
use std::sync::Arc;

const CALLOUT_NOTE_SVG: &[u8] = br#"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="8" r="7"/><path d="M8 7.5v4.5M8 4.5v.5"/></svg>"#;
const CALLOUT_TIP_SVG: &[u8] = br#"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M6 13.5h4M8 1.5v2M8 10a4 4 0 1 0-3-6.6A4 4 0 0 0 7 10v2h2v-2"/></svg>"#;
const CALLOUT_IMPORTANT_SVG: &[u8] = br#"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="8" r="7"/><path d="M8 4.5v4.5M8 11.5h.01"/></svg>"#;
const CALLOUT_WARNING_SVG: &[u8] = br#"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M8 2l6.5 11.5H1.5L8 2zM8 6v4M8 12.5h.01"/></svg>"#;
const CALLOUT_CAUTION_SVG: &[u8] = br#"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4.5 1.5h7l3 3v7l-3 3h-7l-3-3v-7l3-3zM8 5v4M8 11.5h.01"/></svg>"#;

const ACT_GIT_SVG: &[u8] = br#"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="4" cy="4" r="2"/><circle cx="12" cy="6" r="2"/><circle cx="4" cy="12" r="2"/><path d="M4 6v4M4 8c2 0 4-1 6-2"/></svg>"#;
const ACT_SEARCH_SVG: &[u8] = br#"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="6.5" cy="6.5" r="4"/><path d="M9.5 9.5l4 4"/></svg>"#;
const ACT_READ_SVG: &[u8] = br#"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M2.5 3.5A1.5 1.5 0 0 1 4 2h8a1.5 1.5 0 0 1 1.5 1.5v10.5l-3-1.5-2.5 1.5-4-2.5H4a1.5 1.5 0 0 1-1.5-1.5V3.5z"/><path d="M5 5.5h6M5 8h4"/></svg>"#;
const ACT_EDIT_SVG: &[u8] = br#"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M11 2l3 3L5 14H2v-3L11 2z"/></svg>"#;
const ACT_COMMAND_SVG: &[u8] = br#"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="3" width="12" height="10" rx="2"/><path d="M5 6.5l2 1.5-2 1.5M8.5 9.5h2.5"/></svg>"#;
const ACT_AGENT_SVG: &[u8] = br#"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="5" width="10" height="8" rx="2"/><circle cx="6" cy="9" r="1" fill="currentColor"/><circle cx="10" cy="9" r="1" fill="currentColor"/><path d="M8 2v3M5 2h6"/></svg>"#;
const ACT_TOOL_SVG: &[u8] = br#"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="8" r="3"/><path d="M8 2v1.5M8 12.5V14M2 8h1.5M12.5 8H14M3.8 3.8l1 1M11.2 11.2l1 1M3.8 12.2l1-1M11.2 4.8l1-1"/></svg>"#;

pub type OpenFileFn = Arc<dyn Fn(FileRef, &mut Window, &mut App) + Send + Sync>;

#[derive(Clone)]
pub struct TimelineCallbacks {
    pub on_copy: Arc<dyn Fn(String, &mut Window, &mut App) + Send + Sync>,
    /// A file reference in the text was clicked: open it in the file sidebar.
    pub on_open_file: OpenFileFn,
    pub on_toggle_expand: Rc<dyn Fn(String, &mut Window, &mut App)>,
    pub on_answer_prompt: Rc<dyn Fn(String, usize, &mut Window, &mut App)>,
    pub on_open_terminal: Rc<dyn Fn(&mut Window, &mut App)>,
}

fn hub_text_view_style(palette: &HubPalette, cx: &App) -> TextViewStyle {
    let mut code_block = StyleRefinement::default()
        .bg(palette.sidebar)
        .border_1()
        .border_color(palette.line)
        .rounded(px(12.))
        .pt(px(32.))
        .pb(px(12.))
        .px(px(14.));
    code_block.overflow.x = Some(gpui::Overflow::Scroll);

    let mut table = StyleRefinement::default();
    table.overflow.x = Some(gpui::Overflow::Scroll);

    let mut style = TextViewStyle::default()
        .code_block(code_block)
        .table(table);
    style.is_dark = palette.is_dark;
    style.highlight_theme = cx.theme().highlight_theme.clone();
    style
}

fn render_rich_markdown(
    id: impl Into<ElementId>,
    md: &str,
    palette: &HubPalette,
    on_copy: Arc<dyn Fn(String, &mut Window, &mut App) + Send + Sync>,
    on_open_file: OpenFileFn,
    cx: &App,
) -> AnyElement {
    let base_id = id.into();
    let tv_style = hub_text_view_style(palette, cx);
    let dot_red = palette.dot_red;
    let dot_yellow = palette.dot_yellow;
    let dot_green = palette.dot_green;
    let muted = palette.muted;
    let border = palette.line;
    let raised = palette.raised;

    TextView::markdown(base_id.clone(), linkify_inline_code_refs(md))
        .selectable(true)
        .style(tv_style)
        .on_link_click({
            let on_copy = on_copy.clone();
            move |url, _, window, cx| {
                let raw = url.as_str();
                if raw.starts_with("http://")
                    || raw.starts_with("https://")
                    || raw.starts_with("mailto:")
                {
                    cx.open_url(raw);
                } else if let Some(file) = parse_link_target(raw) {
                    on_open_file(file, window, cx);
                } else if let Some(path) = raw.strip_prefix("file://") {
                    cx.write_to_clipboard(ClipboardItem::new_string(path.to_string()));
                    on_copy(format!("Copied path: {path}"), window, cx);
                }
            }
        })
        .code_block_actions({
            let on_copy = on_copy;
            move |block, _, _| {
                let lang = block
                    .lang()
                    .map(|l| l.to_string())
                    .filter(|l| !l.trim().is_empty())
                    .unwrap_or_else(|| "code".to_string());
                let code = block.code().to_string();
                let on_copy = on_copy.clone();
                h_flex()
                    .items_center()
                    .gap(px(8.))
                    .px(px(8.))
                    .py(px(3.))
                    .rounded(px(8.))
                    .bg(raised)
                    .border_1()
                    .border_color(border)
                    .child(
                        h_flex()
                            .items_center()
                            .gap(px(4.))
                            .child(div().size(px(8.)).rounded_full().bg(dot_red))
                            .child(div().size(px(8.)).rounded_full().bg(dot_yellow))
                            .child(div().size(px(8.)).rounded_full().bg(dot_green)),
                    )
                    .child(
                        div()
                            .text_xs()
                            .text_color(muted)
                            .font_medium()
                            .child(lang),
                    )
                    .child(
                        Button::new("copy-code-block")
                            .ghost()
                            .xsmall()
                            .icon(IconName::Copy)
                            .tooltip("Copy code")
                            .on_click(move |_, window, cx| {
                                cx.write_to_clipboard(ClipboardItem::new_string(code.clone()));
                                on_copy("Code copied".to_string(), window, cx);
                            }),
                    )
            }
        })
        .into_any_element()
}

fn render_callout(
    id: String,
    kind: CalloutKind,
    body: &str,
    palette: &HubPalette,
    on_copy: Arc<dyn Fn(String, &mut Window, &mut App) + Send + Sync>,
    on_open_file: OpenFileFn,
    cx: &App,
) -> AnyElement {
    let (accent, svg_bytes) = match kind {
        CalloutKind::Note => (palette.callout_note, CALLOUT_NOTE_SVG),
        CalloutKind::Tip => (palette.callout_tip, CALLOUT_TIP_SVG),
        CalloutKind::Important => (palette.callout_important, CALLOUT_IMPORTANT_SVG),
        CalloutKind::Warning => (palette.callout_warning, CALLOUT_WARNING_SVG),
        CalloutKind::Caution => (palette.callout_caution, CALLOUT_CAUTION_SVG),
    };
    let bg = accent.opacity(if palette.is_dark { 0.12 } else { 0.08 });

    v_flex()
        .w_full()
        .my(px(6.))
        .px(px(14.))
        .py(px(10.))
        .rounded_r(px(8.))
        .bg(bg)
        .border_l_4()
        .border_color(accent)
        .gap(px(6.))
        .child(
            h_flex()
                .items_center()
                .gap(px(6.))
                .child(Icon::default().data(svg_bytes).small().text_color(accent))
                .child(
                    div()
                        .text_sm()
                        .font_semibold()
                        .text_color(accent)
                        .child(kind.title()),
                ),
        )
        .when(!body.trim().is_empty(), |this| {
            this.child(render_rich_markdown(
                SharedString::from(format!("{id}-body")),
                body,
                palette,
                on_copy,
                on_open_file,
                cx,
            ))
        })
        .into_any_element()
}

pub fn render_message_card(
    idx: usize,
    msg: &Message,
    palette: &HubPalette,
    callbacks: &TimelineCallbacks,
    cx: &App,
) -> AnyElement {
    if msg.role == "prompt" {
        if let Some(prompt) = &msg.prompt {
            return render_prompt_card(
                msg.id
                    .map(|id| format!("prompt-msg-{id}"))
                    .unwrap_or_else(|| format!("prompt-idx-{idx}")),
                prompt,
                msg.live,
                &msg.text,
                palette,
                callbacks,
            );
        }
    }

    match msg.role.as_str() {
        "user" => {
            let display = extract_user_display_text(&msg.text);
            let copy_text = display.clone();
            let on_copy = callbacks.on_copy.clone();
            let msg_key = msg
                .id
                .map(|id| format!("user-{id}"))
                .unwrap_or_else(|| format!("user-idx-{idx}"));

            h_flex()
                .w_full()
                .justify_end()
                .mb(px(18.))
                .child(
                    // polish.css `.message.user`: 18/18/6/18 bubble with a hairline border.
                    v_flex()
                        .max_w(px(620.))
                        .px(px(16.))
                        .py(px(10.))
                        .rounded(px(18.))
                        .rounded_br(px(6.))
                        .bg(palette.user_bubble)
                        .border_1()
                        .border_color(palette.line)
                        .text_color(palette.ink)
                        .text_size(px(15.5))
                        .line_height(gpui::relative(1.6))
                        .gap(px(4.))
                        .child(render_rich_markdown(
                            SharedString::from(msg_key.clone()),
                            &display,
                            palette,
                            callbacks.on_copy.clone(),
                            callbacks.on_open_file.clone(),
                            cx,
                        ))
                        .child(
                            h_flex().justify_end().child(
                                Button::new(SharedString::from(format!("{msg_key}-copy")))
                                    .ghost()
                                    .xsmall()
                                    .icon(IconName::Copy)
                                    .tooltip("Copy message")
                                    .on_click(move |_, window, cx| {
                                        cx.write_to_clipboard(ClipboardItem::new_string(
                                            copy_text.clone(),
                                        ));
                                        on_copy("Message copied".to_string(), window, cx);
                                    }),
                            ),
                        ),
                )
                .into_any_element()
        }
        "error" => v_flex()
            .w_full()
            .mb(px(18.))
            .px(px(14.))
            .py(px(11.))
            .rounded(px(12.))
            .bg(palette.danger_soft)
            .border_1()
            .border_color(palette.red.opacity(0.45))
            .text_color(palette.red)
            .text_sm()
            .child(msg.text.clone())
            .into_any_element(),
        _ => {
            let base_key = msg
                .id
                .map(|id| format!("assistant-{id}"))
                .unwrap_or_else(|| format!("assistant-idx-{idx}"));
            let segments = parse_markdown_segments(&msg.text);
            let copy_text = msg.text.clone();
            let on_copy = callbacks.on_copy.clone();

            v_flex()
                .w_full()
                .mb(px(22.))
                .gap(px(6.))
                .text_color(palette.ink)
                .text_size(px(15.5))
                .line_height(gpui::relative(1.7))
                .children(segments.into_iter().enumerate().map(|(seg_idx, seg)| {
                    let seg_id = format!("{base_key}-seg-{seg_idx}");
                    match seg {
                        MarkdownSegment::Markdown(md) => render_rich_markdown(
                            SharedString::from(seg_id),
                            &md,
                            palette,
                            callbacks.on_copy.clone(),
                            callbacks.on_open_file.clone(),
                            cx,
                        ),
                        MarkdownSegment::Callout { kind, body } => render_callout(
                            seg_id,
                            kind,
                            &body,
                            palette,
                            callbacks.on_copy.clone(),
                            callbacks.on_open_file.clone(),
                            cx,
                        ),
                    }
                }))
                .child(
                    h_flex().mt(px(2.)).child(
                        Button::new(SharedString::from(format!("{base_key}-copy-resp")))
                            .ghost()
                            .xsmall()
                            .icon(IconName::Copy)
                            .label("Copy response")
                            .on_click(move |_, window, cx| {
                                cx.write_to_clipboard(ClipboardItem::new_string(
                                    copy_text.clone(),
                                ));
                                on_copy("Response copied".to_string(), window, cx);
                            }),
                    ),
                )
                .into_any_element()
        }
    }
}

pub fn render_queued_message(
    idx: usize,
    msg: &QueuedMessage,
    palette: &HubPalette,
    callbacks: &TimelineCallbacks,
    cx: &App,
) -> AnyElement {
    let status_label = match msg.queue_status.as_str() {
        "sending" => "Sending…",
        "dispatching" => "Sending now…",
        "sent" => "Sent",
        "unconfirmed" | "uncertain" => "Not confirmed",
        "failed" => "Not sent",
        _ => "Queued",
    };
    let is_warn = matches!(
        msg.queue_status.as_str(),
        "uncertain" | "unconfirmed" | "failed"
    );
    let badge_bg = if is_warn {
        palette.danger_soft
    } else {
        palette.raised
    };
    let badge_fg = if is_warn {
        palette.red
    } else {
        palette.muted
    };
    let key = format!("queued-{}-{idx}", msg.request_id);

    h_flex()
        .w_full()
        .justify_end()
        .mb(px(14.))
        .child(
            v_flex()
                .max_w(px(620.))
                .px(px(16.))
                .py(px(10.))
                .rounded(px(18.))
                .bg(palette.user_bubble.opacity(0.82))
                .border_1()
                .border_color(palette.line)
                .gap(px(6.))
                .child(
                    h_flex()
                        .items_center()
                        .gap(px(6.))
                        .child(
                            div()
                                .px(px(7.))
                                .py(px(2.))
                                .rounded(px(6.))
                                .bg(badge_bg)
                                .text_xs()
                                .font_medium()
                                .text_color(badge_fg)
                                .child(status_label),
                        )
                        .when_some(msg.error.as_ref(), |this, err| {
                            this.child(div().text_xs().text_color(palette.red).child(err.clone()))
                        }),
                )
                .child(render_rich_markdown(
                    SharedString::from(key),
                    &msg.text,
                    palette,
                    callbacks.on_copy.clone(),
                    callbacks.on_open_file.clone(),
                    cx,
                )),
        )
        .into_any_element()
}

fn activity_icon_svg(classification: &str) -> &'static [u8] {
    match classification {
        "Git" => ACT_GIT_SVG,
        "Search" => ACT_SEARCH_SVG,
        "Read" => ACT_READ_SVG,
        "Edit" => ACT_EDIT_SVG,
        "Command" | "Test" | "Build" => ACT_COMMAND_SVG,
        "Agent" => ACT_AGENT_SVG,
        _ => ACT_TOOL_SVG,
    }
}

pub fn render_activity_row(
    entry: &ActivityEntry,
    expanded: bool,
    nested: bool,
    palette: &HubPalette,
    callbacks: &TimelineCallbacks,
) -> AnyElement {
    let key = entry.key.clone();
    let toggle = callbacks.on_toggle_expand.clone();
    let border_color = if entry.failed {
        palette.red.opacity(0.55)
    } else {
        palette.line
    };
    let bg = if nested {
        palette.canvas
    } else {
        palette.raised
    };

    v_flex()
        .w_full()
        .mb(px(if nested { 4. } else { 10. }))
        .rounded(px(10.))
        .bg(bg)
        .border_1()
        .border_color(border_color)
        .child(
            h_flex()
                .id(SharedString::from(format!("act-head-{}", entry.key)))
                .cursor_pointer()
                .items_center()
                .justify_between()
                .px(px(10.))
                .py(px(7.))
                .gap(px(8.))
                .hover(|s| s.bg(palette.hover))
                .on_click(move |_, window, cx| toggle(key.clone(), window, cx))
                .child(
                    h_flex()
                        .items_center()
                        .gap(px(7.))
                        .flex_1()
                        .min_w_0()
                        .child(
                            Icon::new(if expanded {
                                IconName::ChevronDown
                            } else {
                                IconName::ChevronRight
                            })
                            .xsmall()
                            .text_color(palette.muted),
                        )
                        .child(
                            Icon::default()
                                .data(activity_icon_svg(&entry.classification))
                                .small()
                                .text_color(palette.muted),
                        )
                        .child(
                            div()
                                .text_xs()
                                .font_semibold()
                                .text_color(palette.ink)
                                .child(entry.classification.clone()),
                        )
                        .child(
                            div()
                                .text_xs()
                                .text_color(palette.muted)
                                .truncate()
                                .child(entry.tool.clone()),
                        )
                        .when(!entry.outcome.is_empty(), |this| {
                            this.child(
                                div()
                                    .text_xs()
                                    .text_color(palette.muted)
                                    .truncate()
                                    .child(format!("· {}", entry.outcome)),
                            )
                        }),
                )
                .when(entry.failed, |this| {
                    this.child(
                        div()
                            .px(px(6.))
                            .py(px(1.))
                            .rounded(px(5.))
                            .bg(palette.danger_soft)
                            .text_xs()
                            .font_medium()
                            .text_color(palette.red)
                            .child("failed"),
                    )
                }),
        )
        .when(expanded, |this| {
            this.child(
                div()
                    .px(px(12.))
                    .py(px(9.))
                    .border_t_1()
                    .border_color(palette.line)
                    .bg(palette.sidebar)
                    .rounded_b(px(10.))
                    .text_xs()
                    .text_color(palette.ink)
                    .child(entry.formatted_input.clone()),
            )
        })
        .into_any_element()
}

pub fn render_activity_group(
    group: &ActivityGroup,
    expanded_keys: &std::collections::HashSet<String>,
    palette: &HubPalette,
    callbacks: &TimelineCallbacks,
) -> AnyElement {
    let group_expanded = expanded_keys.contains(&group.key);
    let key = group.key.clone();
    let toggle = callbacks.on_toggle_expand.clone();
    let border_color = if group.any_failed {
        palette.red.opacity(0.55)
    } else {
        palette.line
    };

    v_flex()
        .w_full()
        .mb(px(12.))
        .rounded(px(12.))
        .bg(palette.raised)
        .border_1()
        .border_color(border_color)
        .child(
            h_flex()
                .id(SharedString::from(format!("act-grp-{}", group.key)))
                .cursor_pointer()
                .items_center()
                .justify_between()
                .px(px(12.))
                .py(px(8.))
                .gap(px(8.))
                .hover(|s| s.bg(palette.hover))
                .on_click(move |_, window, cx| toggle(key.clone(), window, cx))
                .child(
                    h_flex()
                        .items_center()
                        .gap(px(7.))
                        .flex_1()
                        .min_w_0()
                        .child(
                            Icon::new(if group_expanded {
                                IconName::ChevronDown
                            } else {
                                IconName::ChevronRight
                            })
                            .xsmall()
                            .text_color(palette.muted),
                        )
                        .child(
                            Icon::default()
                                .data(if group_expanded {
                                    ACT_TOOL_SVG
                                } else {
                                    activity_icon_svg(&group.latest_classification)
                                })
                                .small()
                                .text_color(palette.muted),
                        )
                        .child(
                            div()
                                .text_xs()
                                .font_semibold()
                                .text_color(palette.ink)
                                .child(if group_expanded {
                                    "Tool calls".to_string()
                                } else {
                                    group.latest_classification.clone()
                                }),
                        )
                        .when(!group_expanded, |this| {
                            this.child(
                                div()
                                    .text_xs()
                                    .text_color(palette.muted)
                                    .truncate()
                                    .child(group.latest_tool.clone()),
                            )
                        }),
                )
                .child(
                    h_flex()
                        .items_center()
                        .gap(px(6.))
                        .when(group.any_failed, |this| {
                            this.child(
                                div()
                                    .px(px(6.))
                                    .py(px(1.))
                                    .rounded(px(5.))
                                    .bg(palette.danger_soft)
                                    .text_xs()
                                    .font_medium()
                                    .text_color(palette.red)
                                    .child("failed"),
                            )
                        })
                        .child(
                            div()
                                .px(px(7.))
                                .py(px(1.))
                                .rounded_full()
                                .bg(palette.input)
                                .text_xs()
                                .font_medium()
                                .text_color(palette.muted)
                                .child(format!("{}", group.count())),
                        ),
                ),
        )
        .when(group_expanded, |this| {
            this.child(
                v_flex()
                    .px(px(8.))
                    .pb(px(8.))
                    .pt(px(4.))
                    .border_t_1()
                    .border_color(palette.line)
                    .children(group.items.iter().map(|entry| {
                        let item_expanded = expanded_keys.contains(&entry.key);
                        render_activity_row(entry, item_expanded, true, palette, callbacks)
                    })),
            )
        })
        .into_any_element()
}

pub fn render_prompt_card(
    id_prefix: String,
    prompt: &PendingPrompt,
    live: bool,
    fallback_text: &str,
    palette: &HubPalette,
    callbacks: &TimelineCallbacks,
) -> AnyElement {
    let is_permission = prompt.kind == "permission";
    let heading = if is_permission {
        "Confirmation"
    } else {
        "Question"
    };
    let border_color = if live {
        palette.yellow.opacity(0.65)
    } else {
        palette.line
    };

    let answered_summary = if !prompt.answers.is_empty() {
        prompt
            .answers
            .iter()
            .map(|a| a.answer.trim())
            .filter(|s| !s.is_empty())
            .collect::<Vec<_>>()
            .join(" · ")
    } else if !live {
        prompt.answer.clone().unwrap_or_default()
    } else {
        String::new()
    };

    let note_text = if live {
        if prompt.hosted {
            "Choosing an answer types its number into the live terminal. Answer with custom text in the terminal instead."
                .to_string()
        } else if !prompt.reason.trim().is_empty() {
            prompt.reason.clone()
        } else {
            "Answer this prompt in the terminal.".to_string()
        }
    } else if !answered_summary.is_empty() {
        let prefix = if prompt.assumed {
            "Answered automatically"
        } else {
            "Answered"
        };
        format!("{prefix} · {answered_summary}")
    } else {
        "No answer was recorded.".to_string()
    };

    v_flex()
        .w_full()
        .mb(px(16.))
        .p(px(14.))
        .rounded(px(14.))
        .bg(palette.raised)
        .border_1()
        .border_color(border_color)
        .gap(px(10.))
        .child(
            h_flex()
                .items_center()
                .justify_between()
                .child(
                    h_flex()
                        .items_center()
                        .gap(px(8.))
                        .child(
                            div()
                                .text_sm()
                                .font_semibold()
                                .text_color(palette.ink)
                                .child(heading),
                        )
                        .when(live, |this| {
                            this.child(
                                div()
                                    .px(px(7.))
                                    .py(px(2.))
                                    .rounded_full()
                                    .bg(palette.warning_soft)
                                    .text_xs()
                                    .font_semibold()
                                    .text_color(palette.yellow)
                                    .child("Waiting"),
                            )
                        }),
                ),
        )
        .when(prompt.questions.is_empty(), |this| {
            let question_text = prompt
                .summary
                .as_deref()
                .or(prompt.question.as_deref())
                .unwrap_or(fallback_text)
                .to_string();
            this.child(
                v_flex()
                    .gap(px(4.))
                    .when(!question_text.is_empty(), |box_| {
                        box_.child(div().text_sm().text_color(palette.ink).child(question_text))
                    })
                    .when_some(prompt.detail.as_ref().filter(|d| !d.is_empty()), |box_, d| {
                        box_.child(div().text_xs().text_color(palette.muted).child(d.clone()))
                    }),
            )
        })
        .children(prompt.questions.iter().enumerate().map(|(q_idx, q)| {
            let answer_for_q = prompt
                .answers
                .get(q_idx)
                .map(|a| a.answer.as_str())
                .or_else(|| {
                    if prompt.questions.len() == 1 {
                        prompt.answer.as_deref()
                    } else {
                        None
                    }
                })
                .unwrap_or("");
            let q_text = if q.question.is_empty() {
                prompt.question.clone().unwrap_or_default()
            } else {
                q.question.clone()
            };

            v_flex()
                .gap(px(6.))
                .when(!q.header.is_empty(), |box_| {
                    box_.child(
                        div()
                            .text_xs()
                            .font_semibold()
                            .text_color(palette.muted)
                            .child(q.header.clone()),
                    )
                })
                .when(!q_text.is_empty(), |box_| {
                    box_.child(div().text_sm().text_color(palette.ink).child(q_text))
                })
                .children(q.options.iter().enumerate().map(|(opt_idx, opt)| {
                    let picked = !live && !answer_for_q.is_empty() && answer_for_q == opt.label;
                    let prompt_id = prompt.id.clone();
                    let on_answer = callbacks.on_answer_prompt.clone();
                    let btn_id = SharedString::from(format!("{id_prefix}-q{q_idx}-opt{opt_idx}"));
                    let row_bg = if picked {
                        palette.success_soft
                    } else {
                        palette.input
                    };
                    let row_border = if picked {
                        palette.green.opacity(0.6)
                    } else {
                        palette.line
                    };

                    h_flex()
                        .id(btn_id)
                        .items_center()
                        .gap(px(10.))
                        .px(px(10.))
                        .py(px(8.))
                        .rounded(px(10.))
                        .bg(row_bg)
                        .border_1()
                        .border_color(row_border)
                        .when(live && prompt.hosted, |row| {
                            row.cursor_pointer()
                                .hover(|s| s.bg(palette.hover))
                                .on_click(move |_, window, cx| {
                                    on_answer(prompt_id.clone(), opt_idx, window, cx);
                                })
                        })
                        .child(
                            div()
                                .size(px(22.))
                                .flex_shrink_0()
                                .rounded(px(6.))
                                .bg(palette.raised)
                                .border_1()
                                .border_color(palette.line)
                                .flex()
                                .items_center()
                                .justify_center()
                                .text_xs()
                                .font_semibold()
                                .text_color(palette.ink)
                                .child(format!("{}", opt_idx + 1)),
                        )
                        .child(
                            v_flex()
                                .flex_1()
                                .min_w_0()
                                .gap(px(2.))
                                .child(
                                    div()
                                        .text_sm()
                                        .font_medium()
                                        .text_color(palette.ink)
                                        .child(opt.label.clone()),
                                )
                                .when(!opt.description.is_empty(), |body| {
                                    body.child(
                                        div()
                                            .text_xs()
                                            .text_color(palette.muted)
                                            .child(opt.description.clone()),
                                    )
                                }),
                        )
                        .when(picked, |row| {
                            row.child(Icon::new(IconName::Check).small().text_color(palette.green))
                        })
                }))
        }))
        .child(
            h_flex()
                .items_center()
                .justify_between()
                .gap(px(8.))
                .child(div().text_xs().text_color(palette.muted).flex_1().child(note_text))
                .when(live && !prompt.hosted && prompt.terminal, |this| {
                    let on_term = callbacks.on_open_terminal.clone();
                    this.child(
                        Button::new(SharedString::from(format!("{id_prefix}-open-term")))
                            .outline()
                            .small()
                            .icon(IconName::SquareTerminal)
                            .label("Open terminal")
                            .on_click(move |_, window, cx| on_term(window, cx)),
                    )
                }),
        )
        .into_any_element()
}
