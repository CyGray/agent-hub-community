//! Conversation timeline, older message pagination, streaming & queued messages,
//! live interactive prompt cards, turn status footer, jump-to-latest button, and ComposerView.

#![cfg(windows)]

use crate::api::types::{Conversation, FileContent};
use crate::daemon::{DaemonHandle, DaemonSnapshot};
use crate::ui::composer::{ComposerEvent, ComposerView};
use crate::ui::file_ref::{FileRef, format_bytes};
use crate::ui::markdown::{
    TimelineCallbacks, render_activity_group, render_activity_row, render_message_card,
    render_prompt_card, render_queued_message,
};
use crate::ui::markdown_parse::{TimelineEntry, group_timeline};
use crate::ui::shared::{
    ChatCommand, DraftState, HEADLESS_TERMINAL_BLOCKED_MSG, agent_display_name,
    compute_notice_banner, is_headless_hub_turn_running,
};
use crate::ui::theme::gpui_theme::HubPalette;
use crate::ui::usage_view::render_usage_popover;
use gpui::{
    AnyElement, App, AppContext as _, Context, Entity, EventEmitter, InteractiveElement as _,
    IntoElement, ParentElement as _, Render, ScrollHandle, StatefulInteractiveElement as _,
    Styled as _, Subscription, Window, div, prelude::FluentBuilder as _, px,
};
use gpui_component::button::{Button, ButtonVariants as _};
use gpui_component::input::{Editor, EditorState, Position};
use gpui_component::scroll::ScrollableElement as _;
use gpui_component::spinner::Spinner;
use gpui_component::{IconName, Sizable as _, StyledExt as _, h_flex, v_flex};
use std::collections::HashSet;
use std::rc::Rc;
use std::sync::Arc;
use uuid::Uuid;

pub struct ChatView {
    daemon: DaemonHandle,
    snapshot: DaemonSnapshot,
    draft: Option<DraftState>,
    composer: Entity<ComposerView>,
    scroll_handle: ScrollHandle,
    auto_scroll: bool,
    last_selected_id: Option<String>,
    last_timeline_fingerprint: (usize, usize, usize, Option<String>),
    last_max_scroll_y: f32,
    expanded_activities: HashSet<String>,
    loading_older: bool,
    answering_prompt: bool,
    usage_popover_open: bool,
    usage_refreshing: bool,
    retry_banner: Option<String>,
    /// Right-hand file viewer, opened by clicking a file reference in the conversation.
    file_panel: Option<FilePanel>,
    file_editor: Option<Entity<EditorState>>,
    /// Bumped per open so a slow response for a file the user already left is dropped.
    file_seq: u64,
    _subscriptions: Vec<Subscription>,
}

const FILE_PANEL_WIDTH: f32 = 520.0;

struct FilePanel {
    reference: FileRef,
    status: FileStatus,
}

enum FileStatus {
    Loading,
    Error(String),
    Loaded(Box<FileContent>),
}

impl EventEmitter<ChatCommand> for ChatView {}

impl ChatView {
    fn timeline_fingerprint(snapshot: &DaemonSnapshot) -> (usize, usize, usize, Option<String>) {
        let msg_count = snapshot.active_messages.len();
        let last_len = snapshot
            .active_messages
            .last()
            .map(|m| m.text.len())
            .unwrap_or(0);
        let queued_count = snapshot
            .active_conversation
            .as_ref()
            .map(|c| c.queued_messages.len())
            .unwrap_or(0);
        let prompt_id = snapshot
            .active_conversation
            .as_ref()
            .and_then(|c| c.pending_prompt.as_ref().map(|p| p.id.clone()));
        (msg_count, last_len, queued_count, prompt_id)
    }

    pub fn new(daemon: DaemonHandle, window: &mut Window, cx: &mut Context<Self>) -> Self {
        let snapshot = daemon.snapshot();
        let composer = cx.new(|cx| ComposerView::new(daemon.clone(), window, cx));

        let sub = cx.subscribe(&composer, |this, _, event: &ComposerEvent, cx| match event {
            ComposerEvent::Command(cmd) => {
                cx.emit(cmd.clone());
            }
            ComposerEvent::DraftUpdated(next) => {
                this.draft = Some(next.clone());
                cx.emit(ChatCommand::DraftUpdated(next.clone()));
                cx.notify();
            }
            ComposerEvent::ToggleUsagePopover => {
                this.usage_popover_open = !this.usage_popover_open;
                if this.usage_popover_open && this.snapshot.usage.is_none() {
                    this.refresh_usage(false, cx);
                }
                cx.notify();
            }
            ComposerEvent::Error(err) => {
                this.retry_banner = Some(err.clone());
                cx.notify();
            }
        });

        let fp = Self::timeline_fingerprint(&snapshot);
        Self {
            daemon,
            last_selected_id: snapshot.selected_id.clone(),
            last_timeline_fingerprint: fp,
            last_max_scroll_y: 0.0,
            snapshot,
            draft: None,
            composer,
            scroll_handle: ScrollHandle::new(),
            auto_scroll: true,
            expanded_activities: HashSet::new(),
            loading_older: false,
            answering_prompt: false,
            usage_popover_open: false,
            usage_refreshing: false,
            retry_banner: None,
            file_panel: None,
            file_editor: None,
            file_seq: 0,
            _subscriptions: vec![sub],
        }
    }

    pub fn sync_snapshot(
        &mut self,
        snapshot: &DaemonSnapshot,
        draft: Option<&DraftState>,
        cx: &mut Context<Self>,
    ) {
        let thread_changed = snapshot.selected_id != self.last_selected_id;
        let next_fp = Self::timeline_fingerprint(snapshot);
        let content_changed = next_fp != self.last_timeline_fingerprint;

        self.snapshot = snapshot.clone();
        self.draft = draft.cloned();
        self.last_selected_id = snapshot.selected_id.clone();
        self.last_timeline_fingerprint = next_fp;

        if thread_changed {
            self.auto_scroll = true;
            self.last_max_scroll_y = 0.0;
            self.expanded_activities.clear();
            self.retry_banner = None;
            self.usage_popover_open = false;
            // Paths resolve against the conversation's worktree, so the viewer doesn't carry over.
            self.file_panel = None;
            self.file_seq = self.file_seq.wrapping_add(1);
        }
        if (thread_changed || content_changed) && self.auto_scroll {
            self.scroll_handle.scroll_to_bottom();
        }

        let effective_draft = self.draft.clone();
        self.composer.update(cx, |comp, cx| {
            comp.sync_snapshot(snapshot, effective_draft.as_ref(), cx);
        });
        cx.notify();
    }

    pub fn set_draft(&mut self, draft: Option<DraftState>, cx: &mut Context<Self>) {
        self.draft = draft.clone();
        if draft.is_some() {
            self.usage_popover_open = false;
            self.retry_banner = None;
        }
        self.composer.update(cx, |comp, cx| {
            comp.set_draft(draft, cx);
        });
        cx.notify();
    }

    /// Opens `reference` in the file sidebar (web `HubFileViewer.open`).
    pub fn open_file(&mut self, reference: FileRef, window: &mut Window, cx: &mut Context<Self>) {
        let (task_id, project_id) = match (&self.draft, self.snapshot.active_conversation.as_ref()) {
            (None, Some(conv)) => (
                Some(conv.id.clone()),
                Some(conv.project_id.clone()).filter(|p| !p.is_empty()),
            ),
            _ => (None, None),
        };
        self.load_file(reference.clone(), reference.path.clone(), task_id, project_id, window, cx);
    }

    /// Re-requests the same reference at an exact path (the "multiple matches" picker).
    fn open_file_match(&mut self, exact_path: String, window: &mut Window, cx: &mut Context<Self>) {
        let Some(reference) = self.file_panel.as_ref().map(|p| p.reference.clone()) else {
            return;
        };
        let (task_id, project_id) = self
            .snapshot
            .active_conversation
            .as_ref()
            .map(|c| (Some(c.id.clone()), Some(c.project_id.clone()).filter(|p| !p.is_empty())))
            .unwrap_or((None, None));
        self.load_file(reference, exact_path, task_id, project_id, window, cx);
    }

    fn load_file(
        &mut self,
        reference: FileRef,
        request_path: String,
        task_id: Option<String>,
        project_id: Option<String>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        self.file_seq = self.file_seq.wrapping_add(1);
        let seq = self.file_seq;
        self.file_panel = Some(FilePanel { reference: reference.clone(), status: FileStatus::Loading });
        if self.file_editor.is_none() {
            self.file_editor = Some(cx.new(|cx| {
                let mut state = EditorState::new(window, cx).language("text");
                state.set_readonly(true, cx);
                state
            }));
        }
        cx.notify();

        let daemon = self.daemon.clone();
        cx.spawn_in(window, async move |this, cx| {
            let d = daemon.clone();
            let rx = crate::ui::spawn_daemon(&daemon, async move {
                d.read_file(&request_path, task_id.as_deref(), project_id.as_deref()).await
            });
            let result = rx.await;
            let _ = cx.update(|window, cx| {
                let _ = this.update(cx, |view, cx| view.finish_file_load(seq, reference, result, window, cx));
            });
        })
        .detach();
    }

    fn finish_file_load(
        &mut self,
        seq: u64,
        reference: FileRef,
        result: Result<Result<FileContent, crate::api::HubError>, tokio::sync::oneshot::error::RecvError>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if seq != self.file_seq {
            return;
        }
        let status = match result {
            Ok(Ok(file)) => FileStatus::Loaded(Box::new(file)),
            Ok(Err(crate::api::HubError::Http { message, .. })) => FileStatus::Error(message),
            Ok(Err(err)) => FileStatus::Error(err.to_string()),
            Err(_) => FileStatus::Error("The file request was interrupted.".to_string()),
        };
        if let (FileStatus::Loaded(file), Some(editor)) = (&status, self.file_editor.as_ref()) {
            let language = if file.language.trim().is_empty() { "text" } else { file.language.as_str() };
            // The hub reports line numbers for `path:12`; prefer what it parsed, else our own.
            let jump = file.line_start.or(reference.line_start).filter(|line| *line > 0);
            editor.update(cx, |state, cx| {
                state.set_highlighter(language.to_string(), cx);
                state.set_value(file.content.clone(), window, cx);
                if let Some(line) = jump {
                    state.set_cursor_position(Position::new(line - 1, 0), window, cx);
                }
            });
        }
        if let Some(panel) = self.file_panel.as_mut() {
            panel.reference = reference;
            panel.status = status;
        }
        cx.notify();
    }

    fn close_file_panel(&mut self, cx: &mut Context<Self>) {
        self.file_panel = None;
        self.file_seq = self.file_seq.wrapping_add(1);
        cx.notify();
    }

    /// Right sidebar: file name, path and line badge, the code with line numbers, a footer
    /// with language/size, and a picker when the reference matched several files.
    fn render_file_panel(&mut self, palette: &HubPalette, cx: &mut Context<Self>) -> Option<AnyElement> {
        let panel = self.file_panel.as_ref()?;
        let (title, path_line, line_badge) = match &panel.status {
            FileStatus::Loaded(file) => {
                let start = file.line_start.or(panel.reference.line_start);
                let end = file.line_end.or(panel.reference.line_end);
                let badge = start.map(|s| match end {
                    Some(e) if e != s => format!("L{s}–{e}"),
                    _ => format!("L{s}"),
                });
                let shown = if file.display_path.is_empty() { file.path.clone() } else { file.display_path.clone() };
                let name = if file.name.is_empty() { shown.clone() } else { file.name.clone() };
                (name, shown, badge)
            }
            _ => {
                let name = panel.reference.path.rsplit('/').next().unwrap_or("File").to_string();
                let badge = panel.reference.line_start.map(|s| match panel.reference.line_end {
                    Some(e) if e != s => format!("L{s}–{e}"),
                    _ => format!("L{s}"),
                });
                (name, panel.reference.path.clone(), badge)
            }
        };
        let copy_text = match &panel.status {
            FileStatus::Loaded(file) => file.path.clone(),
            _ => panel.reference.path.clone(),
        };

        let body: AnyElement = match &panel.status {
            FileStatus::Loading => v_flex()
                .size_full()
                .items_center()
                .justify_center()
                .gap(px(10.))
                .child(Spinner::new())
                .child(div().text_sm().text_color(palette.muted).child("Opening file…"))
                .into_any_element(),
            FileStatus::Error(message) => v_flex()
                .p(px(16.))
                .child(
                    div()
                        .p(px(14.))
                        .rounded(px(12.))
                        .bg(palette.danger_soft)
                        .text_sm()
                        .text_color(palette.red)
                        .child(message.clone()),
                )
                .into_any_element(),
            FileStatus::Loaded(_) => match self.file_editor.as_ref() {
                Some(editor) => div()
                    .size_full()
                    .child(Editor::new(editor).readonly(true).bordered(false).appearance(false).h_full())
                    .into_any_element(),
                None => div().into_any_element(),
            },
        };

        let matches: Vec<(String, String)> = match &panel.status {
            FileStatus::Loaded(file) => file.matches.iter().map(|m| (m.path.clone(), m.display_path.clone())).collect(),
            _ => Vec::new(),
        };
        let current_path = match &panel.status {
            FileStatus::Loaded(file) => file.path.clone(),
            _ => String::new(),
        };
        let footer = match &panel.status {
            FileStatus::Loaded(file) => {
                let mut parts = vec![
                    if file.language.is_empty() { "text".to_string() } else { file.language.clone() },
                    format!("{} lines", file.line_count),
                    format_bytes(file.size),
                ];
                if file.truncated {
                    parts.push("truncated".to_string());
                }
                let mut text = parts.join(" · ");
                text.push_str(" · read-only in the desktop app");
                Some((text, file.read_only_reason.clone().filter(|_| file.truncated)))
            }
            _ => None,
        };

        Some(
            v_flex()
                .id("file-panel")
                .w(px(FILE_PANEL_WIDTH))
                .h_full()
                .flex_shrink_0()
                .bg(palette.canvas)
                .border_l_1()
                .border_color(palette.line)
                .child(
                    v_flex()
                        .px(px(16.))
                        .pt(px(14.))
                        .pb(px(10.))
                        .gap(px(3.))
                        .border_b_1()
                        .border_color(palette.line)
                        .child(
                            h_flex()
                                .items_center()
                                .gap(px(8.))
                                .child(
                                    div()
                                        .text_size(px(11.))
                                        .font_semibold()
                                        .text_color(palette.faint)
                                        .child("FILE"),
                                )
                                .children(line_badge.map(|badge| {
                                    div()
                                        .px(px(7.))
                                        .py(px(1.))
                                        .rounded_full()
                                        .bg(palette.accent_soft)
                                        .text_size(px(11.))
                                        .text_color(palette.accent_ink)
                                        .child(badge)
                                }))
                                .child(div().flex_1())
                                .child(
                                    Button::new("file-panel-copy")
                                        .ghost()
                                        .small()
                                        .icon(IconName::Copy)
                                        .tooltip("Copy path")
                                        .on_click(cx.listener(move |_, _, _, cx| {
                                            cx.write_to_clipboard(gpui::ClipboardItem::new_string(copy_text.clone()));
                                            cx.emit(ChatCommand::ShowToast(format!("Copied path: {}", copy_text)));
                                        })),
                                )
                                .child(
                                    Button::new("file-panel-close")
                                        .ghost()
                                        .small()
                                        .icon(IconName::Close)
                                        .tooltip("Close file")
                                        .on_click(cx.listener(|this, _, _, cx| this.close_file_panel(cx))),
                                ),
                        )
                        .child(
                            div()
                                .font_family("Georgia")
                                .text_size(px(17.))
                                .text_color(palette.ink)
                                .truncate()
                                .child(title),
                        )
                        .child(
                            div()
                                .text_size(px(12.))
                                .text_color(palette.muted)
                                .truncate()
                                .child(path_line),
                        ),
                )
                .when(matches.len() > 1, |col| {
                    col.child(
                        v_flex()
                            .px(px(16.))
                            .py(px(8.))
                            .gap(px(4.))
                            .border_b_1()
                            .border_color(palette.line)
                            .child(
                                div()
                                    .text_size(px(12.))
                                    .text_color(palette.muted)
                                    .child(format!("{} files share this name. Pick one:", matches.len())),
                            )
                            .children(matches.into_iter().enumerate().map(|(index, (path, display))| {
                                let active = path == current_path;
                                let label = if display.is_empty() { path.clone() } else { display };
                                div()
                                    .id(gpui::SharedString::from(format!("file-match-{index}")))
                                    .cursor_pointer()
                                    .px(px(8.))
                                    .py(px(4.))
                                    .rounded(px(7.))
                                    .text_size(px(12.5))
                                    .truncate()
                                    .when(active, |row| row.bg(palette.accent_soft).text_color(palette.accent_ink))
                                    .when(!active, |row| {
                                        row.text_color(palette.ink).hover(|s| s.bg(palette.hover))
                                    })
                                    .on_click(cx.listener(move |this, _, window, cx| {
                                        this.open_file_match(path.clone(), window, cx);
                                    }))
                                    .child(label)
                            })),
                    )
                })
                .child(div().flex_1().min_h_0().w_full().overflow_hidden().child(body))
                .children(footer.map(|(text, warning)| {
                    v_flex()
                        .px(px(16.))
                        .py(px(8.))
                        .gap(px(2.))
                        .border_t_1()
                        .border_color(palette.line)
                        .text_size(px(11.5))
                        .text_color(palette.muted)
                        .child(text)
                        .children(warning.map(|w| div().text_color(palette.yellow).child(w)))
                }))
                .into_any_element(),
        )
    }

    pub fn toggle_voice_recording(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        self.composer.update(cx, |comp, cx| {
            comp.toggle_voice_recording(window, cx);
        });
    }

    pub fn focus_composer(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        self.composer.update(cx, |comp, cx| {
            comp.focus_input(window, cx);
        });
    }

    pub fn paste_image_from_clipboard(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        self.composer.update(cx, |comp, cx| {
            comp.paste_image_from_clipboard(window, cx);
        });
    }

    fn is_near_bottom(&self) -> bool {
        let max_y = self.scroll_handle.max_offset().y.as_f32();
        if max_y <= 1.0 {
            return true;
        }
        // GPUI scroll offset.y is negative when scrolled down.
        let cur_y = (-self.scroll_handle.offset().y.as_f32()).max(0.0);
        (max_y - cur_y) < 96.0
    }

    fn jump_to_latest(&mut self, cx: &mut Context<Self>) {
        self.auto_scroll = true;
        self.scroll_handle.scroll_to_bottom();
        cx.notify();
    }

    fn load_older(&mut self, cx: &mut Context<Self>) {
        if self.loading_older || !self.snapshot.active_has_more {
            return;
        }
        self.loading_older = true;
        cx.notify();

        let daemon = self.daemon.clone();
        cx.spawn(async move |this, cx| {
            let rx = crate::ui::spawn_daemon(&daemon, {
                let d = daemon.clone();
                async move { d.load_older_messages().await }
            });
            if let Ok(result) = rx.await {
                let _ = this.update(cx, |view, cx| {
                    view.loading_older = false;
                    if let Err(err) = result {
                        cx.emit(ChatCommand::ShowToast(err.to_string()));
                    }
                    cx.notify();
                });
            }
        })
        .detach();
    }

    fn answer_prompt(&mut self, prompt_id: String, choice: usize, cx: &mut Context<Self>) {
        if self.answering_prompt {
            return;
        }
        let Some(conv_id) = self
            .snapshot
            .active_conversation
            .as_ref()
            .map(|c| c.id.clone())
        else {
            return;
        };

        self.answering_prompt = true;
        cx.notify();

        let daemon = self.daemon.clone();
        let request_id = Uuid::new_v4().to_string();
        cx.spawn(async move |this, cx| {
            let rx = crate::ui::spawn_daemon(&daemon, {
                let d = daemon.clone();
                async move { d.answer_prompt(&conv_id, &prompt_id, choice, &request_id).await }
            });
            if let Ok(result) = rx.await {
                let _ = this.update(cx, |view, cx| {
                    view.answering_prompt = false;
                    match result {
                        Ok(_) => {
                            view.retry_banner = None;
                            cx.emit(ChatCommand::ShowToast(format!(
                                "Answer sent: choice {}",
                                choice + 1
                            )));
                        }
                        Err(err) => {
                            view.retry_banner = Some(format!(
                                "Answer not confirmed: {err}. Check the terminal before answering again."
                            ));
                        }
                    }
                    cx.notify();
                });
            }
        })
        .detach();
    }

    fn resolve_error(&mut self, conv: &Conversation, cx: &mut Context<Self>) {
        let id = conv.id.clone();
        let sig = conv.error_signature.clone().unwrap_or_default();
        let daemon = self.daemon.clone();
        cx.spawn(async move |this, cx| {
            let rx = crate::ui::spawn_daemon(&daemon, {
                let d = daemon.clone();
                async move { d.resolve_error(&id, &sig).await }
            });
            if let Ok(result) = rx.await {
                let _ = this.update(cx, |_, cx| match result {
                    Ok(_) => cx.emit(ChatCommand::ShowToast("Error marked resolved.".to_string())),
                    Err(err) => cx.emit(ChatCommand::ShowToast(err.to_string())),
                });
            }
        })
        .detach();
    }

    fn restore_conversation(&mut self, conv_id: String, cx: &mut Context<Self>) {
        let daemon = self.daemon.clone();
        cx.spawn(async move |this, cx| {
            let rx = crate::ui::spawn_daemon(&daemon, {
                let d = daemon.clone();
                async move { d.restore_conversation(&conv_id).await }
            });
            if let Ok(result) = rx.await {
                let _ = this.update(cx, |_, cx| match result {
                    Ok(_) => cx.emit(ChatCommand::ShowToast("Conversation restored".to_string())),
                    Err(e) => cx.emit(ChatCommand::ShowToast(e.to_string())),
                });
            }
        })
        .detach();
    }

    fn resume_terminal(&mut self, conv_id: String, cx: &mut Context<Self>) {
        let blocked = self
            .snapshot
            .active_conversation
            .as_ref()
            .filter(|c| c.id == conv_id)
            .or_else(|| self.snapshot.conversations.iter().find(|c| c.id == conv_id))
            .is_some_and(is_headless_hub_turn_running);
        if blocked {
            cx.emit(ChatCommand::ShowToast(
                HEADLESS_TERMINAL_BLOCKED_MSG.to_string(),
            ));
            return;
        }
        let daemon = self.daemon.clone();
        cx.spawn(async move |this, cx| {
            let rx = crate::ui::spawn_daemon(&daemon, {
                let d = daemon.clone();
                async move { d.resume_terminal(&conv_id).await }
            });
            if let Ok(result) = rx.await {
                let _ = this.update(cx, |_, cx| match result {
                    Ok(_) => cx.emit(ChatCommand::ShowToast("Terminal resumed".to_string())),
                    Err(e) => cx.emit(ChatCommand::ShowToast(e.to_string())),
                });
            }
        })
        .detach();
    }

    fn refresh_usage(&mut self, force: bool, cx: &mut Context<Self>) {
        if self.usage_refreshing {
            return;
        }
        self.usage_refreshing = true;
        cx.notify();
        let daemon = self.daemon.clone();
        cx.spawn(async move |this, cx| {
            let rx = crate::ui::spawn_daemon(&daemon, {
                let d = daemon.clone();
                async move { d.refresh_usage(force).await }
            });
            let _ = rx.await;
            let _ = this.update(cx, |view, cx| {
                view.usage_refreshing = false;
                cx.notify();
            });
        })
        .detach();
    }

    fn turn_status_text(&self, cx: &App) -> String {
        let comp = self.composer.read(cx);
        if comp.is_transcribing() {
            return "Transcribing voice with Groq Whisper…".to_string();
        }
        if comp.is_recording() {
            return "Listening… click mic or press Ctrl+Shift+M to stop.".to_string();
        }
        if comp.is_sending() {
            return if self.draft.is_some() {
                "Starting conversation…".to_string()
            } else {
                "Sending…".to_string()
            };
        }
        let Some(conv) = &self.snapshot.active_conversation else {
            return String::new();
        };
        let queued = conv.queued_count;
        let queued_suffix = if queued > 0 {
            format!(" · {queued} queued for next turn")
        } else {
            String::new()
        };
        if conv.scx && conv.status == "waiting" {
            return "Waiting for SCX_READY…".to_string();
        }
        match conv.status.as_str() {
            "queued" | "waiting" => format!("Waiting for the agent…{queued_suffix}"),
            "running" => format!(
                "{} is working…{queued_suffix}",
                agent_display_name(&conv.agent)
            ),
            _ if queued > 0 => format!("{queued} queued for next turn"),
            _ if conv.terminal_live && conv.activity_status.as_deref() == Some("working") => {
                "Working in the terminal…".to_string()
            }
            _ => String::new(),
        }
    }

    fn render_notice_banner(&self, palette: &HubPalette, cx: &mut Context<Self>) -> Option<AnyElement> {
        if self.draft.is_some() {
            return None;
        }
        let conv = self.snapshot.active_conversation.as_ref()?;
        let banner = compute_notice_banner(conv);
        if banner.parts.is_empty() {
            return None;
        }

        let conv_id = conv.id.clone();
        let conv_for_resolve = conv.clone();

        Some(
            h_flex()
                .w_full()
                .items_center()
                .justify_between()
                .gap(px(10.))
                .px(px(12.))
                .py(px(8.))
                .mb(px(8.))
                .rounded(px(10.))
                .bg(palette.warning_soft)
                .border_1()
                .border_color(palette.yellow.opacity(0.4))
                .child(
                    div()
                        .text_xs()
                        .text_color(palette.ink)
                        .flex_1()
                        .child(banner.parts.join(" ")),
                )
                .child(
                    h_flex()
                        .gap(px(6.))
                        .when(banner.has_error_sig, |row| {
                            row.child(
                                Button::new("notice-resolve-err")
                                    .outline()
                                    .xsmall()
                                    .label("Mark resolved")
                                    .on_click(cx.listener(move |this, _, _, cx| {
                                        this.resolve_error(&conv_for_resolve, cx);
                                    })),
                            )
                        })
                        .when(banner.archived, |row| {
                            let id = conv_id.clone();
                            row.child(
                                Button::new("notice-restore")
                                    .outline()
                                    .xsmall()
                                    .label("Restore to reply")
                                    .on_click(cx.listener(move |this, _, _, cx| {
                                        this.restore_conversation(id.clone(), cx);
                                    })),
                            )
                        })
                        .when(banner.show_resume, |row| {
                            let id = conv_id.clone();
                            row.child(
                                Button::new("notice-resume-term")
                                    .outline()
                                    .xsmall()
                                    .label("Resume terminal")
                                    .on_click(cx.listener(move |this, _, _, cx| {
                                        this.resume_terminal(id.clone(), cx);
                                    })),
                            )
                        }),
                )
                .into_any_element(),
        )
    }
}

impl Render for ChatView {
    fn render(&mut self, _window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let palette = HubPalette::current(cx);
        let file_panel = self.render_file_panel(&palette, cx);
        let entity = cx.entity().clone();
        let active_conv = self.snapshot.active_conversation.as_ref();
        let active_id = active_conv.map(|c| c.id.clone());

        let callbacks = TimelineCallbacks {
            on_copy: Arc::new({
                let entity = entity.downgrade();
                move |msg, _, cx| {
                    let _ = entity.update(cx, |_, cx| {
                        cx.emit(ChatCommand::ShowToast(msg));
                    });
                }
            }),
            on_open_file: Arc::new({
                let entity = entity.downgrade();
                move |file, window, cx| {
                    let _ = entity.update(cx, |view, cx| view.open_file(file, window, cx));
                }
            }),
            on_toggle_expand: Rc::new({
                let entity = entity.clone();
                move |key, _, cx| {
                    entity.update(cx, |view, cx| {
                        if !view.expanded_activities.remove(&key) {
                            view.expanded_activities.insert(key);
                        }
                        cx.notify();
                    });
                }
            }),
            on_answer_prompt: Rc::new({
                let entity = entity.clone();
                move |prompt_id, choice, _, cx| {
                    entity.update(cx, |view, cx| {
                        view.answer_prompt(prompt_id, choice, cx);
                    });
                }
            }),
            on_open_terminal: Rc::new({
                let entity = entity.clone();
                let id = active_id.clone();
                move |_, cx| {
                    if let Some(tid) = &id {
                        entity.update(cx, |_, cx| {
                            cx.emit(ChatCommand::LaunchTerminal(tid.clone()));
                        });
                    }
                }
            }),
        };

        let timeline_entries = if self.draft.is_some() {
            Vec::new()
        } else {
            group_timeline(&self.snapshot.active_messages)
        };

        let mut queued_sorted = active_conv
            .map(|c| c.queued_messages.clone())
            .unwrap_or_default();
        queued_sorted.sort_by_key(|q| q.order.unwrap_or(i64::MAX));

        let pending_prompt = if self.draft.is_none() {
            active_conv.and_then(|c| c.pending_prompt.clone())
        } else {
            None
        };

        let error_text = self
            .retry_banner
            .clone()
            .or_else(|| self.snapshot.last_error.clone());
        let turn_status = self.turn_status_text(cx);
        let cur_max_y = self.scroll_handle.max_offset().y.as_f32();
        let near_bottom = self.is_near_bottom();
        if (cur_max_y - self.last_max_scroll_y).abs() < 1.0 && !near_bottom {
            // Viewport height didn't grow, yet scroll is away from bottom -> user dragged scrollbar up.
            self.auto_scroll = false;
        }
        self.last_max_scroll_y = cur_max_y;
        let show_jump = !self.auto_scroll && !near_bottom;

        let usage_agent = self
            .draft
            .as_ref()
            .map(|d| d.agent.clone())
            .or_else(|| active_conv.map(|c| c.agent.clone()))
            .unwrap_or_else(|| "codex".to_string());
        let usage_model = self
            .draft
            .as_ref()
            .and_then(|d| d.model.clone())
            .or_else(|| active_conv.and_then(|c| c.model.clone()));

        let main_column = v_flex()
            .size_full()
            .relative()
            .bg(palette.canvas)
            .child(
                div()
                    .id("chat-timeline-scroll")
                    .track_scroll(&self.scroll_handle)
                    .flex_1()
                    .min_h_0()
                    .w_full()
                    .overflow_y_scrollbar()
                    .on_scroll(cx.listener(|this, _, _, cx| {
                        this.auto_scroll = this.is_near_bottom();
                        cx.notify();
                    }))
                    .child(
                        // polish.css `.message-column`: 768 px column; the header is in the
                        // flow now, so no top offset for an overlaid bar.
                        v_flex()
                            .w_full()
                            .max_w(px(768.))
                            .mx_auto()
                            .px(px(32.))
                            .pt(px(20.))
                            .pb(px(24.))
                            .when_some(error_text, |col, err| {
                                col.child(
                                    h_flex()
                                        .w_full()
                                        .items_center()
                                        .justify_between()
                                        .gap(px(10.))
                                        .px(px(12.))
                                        .py(px(9.))
                                        .mb(px(12.))
                                        .rounded(px(10.))
                                        .bg(palette.danger_soft)
                                        .border_1()
                                        .border_color(palette.red.opacity(0.45))
                                        .child(
                                            div()
                                                .text_xs()
                                                .text_color(palette.red)
                                                .flex_1()
                                                .child(err),
                                        )
                                        .child(
                                            h_flex()
                                                .gap(px(6.))
                                                .child(
                                                    Button::new("chat-retry-refresh")
                                                        .outline()
                                                        .xsmall()
                                                        .label("Retry")
                                                        .on_click(cx.listener(|this, _, _, cx| {
                                                            this.retry_banner = None;
                                                            this.daemon.refresh_now();
                                                            cx.notify();
                                                        })),
                                                )
                                                .child(
                                                    Button::new("chat-retry-dismiss")
                                                        .ghost()
                                                        .xsmall()
                                                        .icon(IconName::Close)
                                                        .on_click(cx.listener(|this, _, _, cx| {
                                                            this.retry_banner = None;
                                                            cx.notify();
                                                        })),
                                                ),
                                        ),
                                )
                            })
                            .when(self.snapshot.active_has_more && self.draft.is_none(), |col| {
                                col.child(
                                    h_flex().w_full().justify_center().mb(px(14.)).child(
                                        Button::new("load-older-btn")
                                            .outline()
                                            .small()
                                            .loading(self.loading_older)
                                            .label(if self.loading_older {
                                                "Loading older messages…"
                                            } else {
                                                "Load older messages"
                                            })
                                            .on_click(cx.listener(|this, _, _, cx| {
                                                this.load_older(cx);
                                            })),
                                    ),
                                )
                            })
                            .when(
                                self.snapshot.active_loading
                                    && timeline_entries.is_empty()
                                    && self.draft.is_none(),
                                |col| {
                                    col.child(
                                        h_flex()
                                            .w_full()
                                            .justify_center()
                                            .py(px(36.))
                                            .gap(px(8.))
                                            .child(Spinner::new())
                                            .child(
                                                div()
                                                    .text_sm()
                                                    .text_color(palette.muted)
                                                    .child("Loading messages…"),
                                            ),
                                    )
                                },
                            )
                            .when(
                                !self.snapshot.active_loading
                                    && timeline_entries.is_empty()
                                    && queued_sorted.is_empty()
                                    && pending_prompt.is_none(),
                                |col| {
                                    col.child(
                                        v_flex()
                                            .w_full()
                                            .py(px(48.))
                                            .items_center()
                                            .gap(px(6.))
                                            .child(
                                                div()
                                                    .text_base()
                                                    .font_semibold()
                                                    .text_color(palette.ink)
                                                    .child(if self.draft.is_some() {
                                                        "Start a new conversation"
                                                    } else {
                                                        "No messages yet"
                                                    }),
                                            )
                                            .child(
                                                div()
                                                    .text_xs()
                                                    .text_color(palette.muted)
                                                    .child(if self.draft.is_some() {
                                                        "Choose a project, agent, and model below, then send your prompt."
                                                    } else {
                                                        "Send a message below to continue this conversation."
                                                    }),
                                            ),
                                    )
                                },
                            )
                            .children(timeline_entries.iter().enumerate().map(|(idx, entry)| {
                                match entry {
                                    TimelineEntry::Message(msg) => {
                                        render_message_card(idx, msg, &palette, &callbacks, cx)
                                    }
                                    TimelineEntry::Activity(act) => render_activity_row(
                                        act,
                                        self.expanded_activities.contains(&act.key),
                                        false,
                                        &palette,
                                        &callbacks,
                                    ),
                                    TimelineEntry::ActivityGroup(group) => render_activity_group(
                                        group,
                                        &self.expanded_activities,
                                        &palette,
                                        &callbacks,
                                    ),
                                }
                            }))
                            .when(self.draft.is_none(), |col| {
                                col.children(queued_sorted.iter().enumerate().map(|(idx, q)| {
                                    render_queued_message(idx, q, &palette, &callbacks, cx)
                                }))
                            })
                            .when_some(pending_prompt, |col, prompt| {
                                col.child(render_prompt_card(
                                    format!("live-prompt-{}", prompt.id),
                                    &prompt,
                                    true,
                                    "",
                                    &palette,
                                    &callbacks,
                                ))
                            }),
                    ),
            )
            .when(show_jump, |this| {
                this.child(
                    div()
                        .absolute()
                        .bottom(px(150.))
                        .right(px(28.))
                        .child(
                            Button::new("jump-to-latest-btn")
                                .secondary()
                                .small()
                                .rounded(gpui_component::button::ButtonRounded::Size(px(999.)))
                                .icon(IconName::ArrowDown)
                                .label("Latest")
                                .on_click(cx.listener(|this, _, _, cx| {
                                    this.jump_to_latest(cx);
                                })),
                        ),
                )
            })
            .when(self.usage_popover_open, |this| {
                let refresh_entity = entity.clone();
                let close_entity = entity.clone();
                let open_all_entity = entity.clone();
                this.child(
                    div()
                        .absolute()
                        .bottom(px(116.))
                        .left(px(28.))
                        .child(render_usage_popover(
                            self.snapshot.usage.as_ref(),
                            &usage_agent,
                            usage_model.as_deref(),
                            self.usage_refreshing,
                            &palette,
                            move |_, cx| {
                                refresh_entity.update(cx, |v, cx| v.refresh_usage(true, cx));
                            },
                            move |_, cx| {
                                close_entity.update(cx, |v, cx| {
                                    v.usage_popover_open = false;
                                    cx.notify();
                                });
                            },
                            move |_, cx| {
                                open_all_entity.update(cx, |v, cx| {
                                    v.usage_popover_open = false;
                                    cx.emit(ChatCommand::OpenUsageModal);
                                    cx.notify();
                                });
                            },
                        )),
                )
            })
            .child(
                v_flex()
                    .w_full()
                    .max_w(px(832.))
                    .mx_auto()
                    .px(px(32.))
                    .pb(px(16.))
                    .pt(px(4.))
                    .when_some(self.render_notice_banner(&palette, cx), |box_, banner| {
                        box_.child(banner)
                    })
                    .child(self.composer.clone())
                    .when(!turn_status.is_empty(), |box_| {
                        // `.turn-status::before`: an accent dot ahead of the status line.
                        box_.child(
                            h_flex()
                                .items_center()
                                .gap(px(8.))
                                .pt(px(6.))
                                .px(px(8.))
                                .text_size(px(13.))
                                .text_color(palette.muted)
                                .child(div().size(px(8.)).flex_shrink_0().rounded_full().bg(palette.accent))
                                .child(turn_status),
                        )
                    }),
            );

        h_flex()
            .size_full()
            .bg(palette.canvas)
            .child(div().flex_1().min_w_0().h_full().child(main_column))
            .children(file_panel)
    }
}
