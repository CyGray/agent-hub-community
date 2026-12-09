//! Rounded pill Composer, Draft conversation settings card, Slash command popup,
//! image attachment chips, and Groq Whisper voice recording controls.

#![cfg(windows)]

use crate::api::types::{
    AttachmentInput, BranchPreference, CreateConversationRequest, ModelOption, Project, ProjectBranches,
};
use crate::daemon::{DaemonHandle, DaemonSnapshot};
use crate::platform::audio::MicRecorder;
use crate::platform::clipboard::{pick_image_files, read_clipboard_image_png};
use crate::ui::model_picker::{default_models_for_agent, effort_label};
use crate::ui::shared::{
    AttachmentChip, AttachmentStatus, BRANCH_CUSTOM, BRANCH_DEFAULT, BRANCH_DEFAULT_SVG, BRANCH_PIN_SVG,
    BRANCH_WORKTREE, BRANCH_WORKTREE_SVG, BranchRow, ChatCommand, DraftState, agent_display_name,
    agent_icon_svg, branch_picker_rows, normalize_branch_preference, project_default_branch,
};
use crate::ui::theme::gpui_theme::HubPalette;
use crate::ui::usage_view::render_usage_donut;
use gpui::{
    AnyElement, App, AppContext as _, Context, Entity, EventEmitter, Focusable as _,
    InteractiveElement as _, IntoElement, ParentElement as _, Render, SharedString,
    StatefulInteractiveElement as _, Styled as _, Subscription, Task, Window, div,
    prelude::FluentBuilder as _, px,
};
use gpui_component::button::{Button, ButtonVariants as _};
use gpui_component::input::{Input, InputEvent, InputState, Textarea, TextareaState};
use gpui_component::{Disableable as _, Icon, IconName, Sizable as _, StyledExt as _, h_flex, v_flex};
use std::collections::HashMap;
use std::time::Duration;
use uuid::Uuid;

const REASONING_OPTIONS: &[&str] = &[
    "default", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra",
];

const CODEX_COMMANDS: &[(&str, &str, &str)] = &[
    ("/resume", "Resume selected saved session", "Hub"),
    ("/status", "Show model, access, directory, and tmux state", "Hub"),
    ("/model", "Set model for the next Hub turn", "Hub"),
    ("/reasoning", "Set reasoning effort for the next Hub turn", "Hub"),
    ("/fast", "Toggle fast mode for the next Hub turn", "Hub"),
    ("/rename", "Rename this conversation", "Hub"),
    ("/archive", "Archive this conversation", "Hub"),
    ("/stop", "Stop the current Hub turn", "Hub"),
    ("/help", "Show Codex commands", "Hub"),
    ("/compact", "Compact conversation context", "Terminal"),
    ("/usage", "Show usage limits", "Terminal"),
    ("/review", "Review the current worktree", "Terminal"),
    ("/fork", "Fork this Codex thread", "Terminal"),
    ("/new", "Start a new Codex thread", "Terminal"),
];

const NON_CODEX_COMMANDS: &[(&str, &str, &str)] = &[
    ("/model", "Set model for the current agent", "Hub"),
    ("/rename", "Rename this conversation", "Hub"),
    ("/archive", "Archive this conversation", "Hub"),
    ("/stop", "Stop the current Hub turn", "Hub"),
    ("/status", "Show conversation details", "Hub"),
    ("/help", "Show commands", "Hub"),
];

const AGENTS: &[&str] = &["codex", "agy", "cmd", "claude"];

const PAPERCLIP_SVG: &[u8] = br#"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m21.44 11.05-9.19 9.19a6 6 0 0 1-8.49-8.49l8.57-8.57A4 4 0 1 1 18 8.84l-8.59 8.57a2 2 0 0 1-2.83-2.83l8.49-8.48"/></svg>"#;

#[derive(Debug, Clone)]
pub enum ComposerEvent {
    Command(ChatCommand),
    DraftUpdated(DraftState),
    ToggleUsagePopover,
    Error(String),
}

pub struct ComposerView {
    daemon: DaemonHandle,
    snapshot: DaemonSnapshot,
    draft: Option<DraftState>,
    input_state: Entity<TextareaState>,
    attachments: HashMap<String, Vec<AttachmentChip>>,
    sending: bool,
    mic_recorder: MicRecorder,
    recording: bool,
    transcribing: bool,
    rms_bars: [f32; 8],
    rms_task: Option<Task<()>>,
    project_dropdown_open: bool,
    model_dropdown_open: bool,
    /// Branch lists per project id, loaded lazily for the draft's "Branch" field.
    branch_info: HashMap<String, BranchEntry>,
    branch_picker_open: bool,
    branch_search: Entity<InputState>,
    branch_query: String,
    _subscriptions: Vec<Subscription>,
}

#[derive(Debug, Clone, Default)]
struct BranchEntry {
    loading: bool,
    /// Set after a failed load; an empty string means "this hub has no branches endpoint".
    error: Option<String>,
    info: Option<ProjectBranches>,
}

impl EventEmitter<ComposerEvent> for ComposerView {}

impl ComposerView {
    pub fn new(daemon: DaemonHandle, window: &mut Window, cx: &mut Context<Self>) -> Self {
        let snapshot = daemon.snapshot();
        let input_state = cx.new(|cx| {
            TextareaState::new(window, cx)
                .auto_grow(1, 7)
                .submit_on_enter(true)
                .placeholder("Message your agent…")
        });

        let sub = cx.subscribe_in(&input_state, window, |this, _, event: &InputEvent, window, cx| {
            match event {
                InputEvent::Change => {
                    cx.notify();
                }
                InputEvent::PressEnter { shift, .. } => {
                    if !shift {
                        this.submit(window, cx);
                    }
                }
                _ => {}
            }
        });

        let branch_search = cx.new(|cx| {
            InputState::new(window, cx)
                .placeholder("Filter or type branch…")
                .clean_on_escape()
        });
        let branch_sub = cx.subscribe_in(
            &branch_search,
            window,
            |this, state, event: &InputEvent, _window, cx| match event {
                InputEvent::Change => {
                    this.branch_query = state.read(cx).value().to_string();
                    cx.notify();
                }
                InputEvent::PressEnter { .. } => this.pick_first_branch_row(cx),
                _ => {}
            },
        );

        Self {
            daemon,
            snapshot,
            draft: None,
            input_state,
            attachments: HashMap::new(),
            sending: false,
            mic_recorder: MicRecorder::new(),
            recording: false,
            transcribing: false,
            rms_bars: [0.15; 8],
            rms_task: None,
            project_dropdown_open: false,
            model_dropdown_open: false,
            branch_info: HashMap::new(),
            branch_picker_open: false,
            branch_search,
            branch_query: String::new(),
            _subscriptions: vec![sub, branch_sub],
        }
    }

    pub fn sync_snapshot(
        &mut self,
        snapshot: &DaemonSnapshot,
        draft: Option<&DraftState>,
        cx: &mut Context<Self>,
    ) {
        self.snapshot = snapshot.clone();
        self.draft = draft.cloned();
        self.ensure_branch_info(cx);
        cx.notify();
    }

    pub fn set_draft(&mut self, draft: Option<DraftState>, cx: &mut Context<Self>) {
        self.draft = draft;
        self.project_dropdown_open = false;
        self.model_dropdown_open = false;
        self.branch_picker_open = false;
        self.ensure_branch_info(cx);
        cx.notify();
    }

    pub fn focus_input(&self, window: &mut Window, cx: &mut Context<Self>) {
        self.input_state.focus_handle(cx).focus(window, cx);
    }

    pub fn is_sending(&self) -> bool {
        self.sending
    }

    pub fn is_recording(&self) -> bool {
        self.recording
    }

    pub fn is_transcribing(&self) -> bool {
        self.transcribing
    }

    fn active_key(&self) -> Option<String> {
        if self.draft.is_some() {
            Some("__draft__".to_string())
        } else {
            self.snapshot
                .active_conversation
                .as_ref()
                .map(|c| c.id.clone())
        }
    }

    fn current_agent(&self) -> String {
        if let Some(d) = &self.draft {
            d.agent.clone()
        } else if let Some(c) = &self.snapshot.active_conversation {
            c.agent.clone()
        } else {
            "codex".to_string()
        }
    }

    fn current_model(&self) -> Option<String> {
        if let Some(d) = &self.draft {
            d.model.clone()
        } else if let Some(c) = &self.snapshot.active_conversation {
            c.pending_settings
                .as_ref()
                .and_then(|p| p.model.clone())
                .or_else(|| c.model.clone())
                .or_else(|| {
                    c.last_turn_settings
                        .as_ref()
                        .and_then(|l| l.model.clone())
                })
        } else {
            None
        }
    }

    fn current_project_id(&self) -> Option<String> {
        if let Some(d) = &self.draft {
            if !d.project_id.is_empty() {
                return Some(d.project_id.clone());
            }
        }
        if let Some(c) = &self.snapshot.active_conversation {
            if !c.project_id.is_empty() {
                return Some(c.project_id.clone());
            }
        }
        self.snapshot
            .projects
            .iter()
            .find(|p| !p.external)
            .map(|p| p.id.clone())
    }

    fn ready_attachment_inputs(&self, key: &str) -> Vec<AttachmentInput> {
        self.attachments
            .get(key)
            .map(|list| list.iter().filter_map(AttachmentChip::to_input).collect())
            .unwrap_or_default()
    }

    fn can_send_message(&self, cx: &App) -> bool {
        let has_text = !self.input_state.read(cx).value().trim().is_empty();
        let has_attach = self
            .active_key()
            .map(|k| !self.ready_attachment_inputs(&k).is_empty())
            .unwrap_or(false);
        let any_uploading = self
            .active_key()
            .and_then(|k| self.attachments.get(&k))
            .is_some_and(|list| {
                list.iter()
                    .any(|c| matches!(c.status, AttachmentStatus::Uploading | AttachmentStatus::Analyzing))
            });

        if self.sending || any_uploading || (!has_text && !has_attach) {
            return false;
        }
        if let Some(d) = &self.draft {
            return !d.project_id.is_empty();
        }
        let Some(conv) = &self.snapshot.active_conversation else {
            return false;
        };
        let archived = conv.archived_at.is_some() || conv.status == "archived";
        let waiting_scx = conv.scx && conv.status == "waiting";
        let running = matches!(conv.status.as_str(), "running" | "queued" | "waiting");
        let can_queue = conv.agent != "codex" && !conv.terminal_live && (running || conv.queued_count > 0);
        !waiting_scx && !archived && (conv.agent == "codex" || conv.terminal_live || conv.can_send || can_queue)
    }

    fn models_for_agent(&self, agent: &str) -> Vec<ModelOption> {
        let cat = self.snapshot.models.for_agent(agent);
        if cat.is_empty() {
            default_models_for_agent(agent)
        } else {
            cat.to_vec()
        }
    }

    fn clear_input(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        self.input_state.update(cx, |s, cx| {
            s.set_value("", window, cx);
        });
        cx.notify();
    }

    fn set_draft_agent(&mut self, next_agent: &str, cx: &mut Context<Self>) {
        let Some(mut draft) = self.draft.clone() else {
            return;
        };
        if draft.agent != next_agent {
            draft.reasoning_effort = None;
            draft.service_tier = None;
        }
        draft.agent = next_agent.to_string();
        if next_agent == "cmd" || next_agent == "cmdc" {
            draft.access_mode = "yolo".to_string();
        } else if next_agent == "claude" && draft.access_mode != "yolo" {
            draft.access_mode = "writing".to_string();
        }
        let models = self.models_for_agent(next_agent);
        if let Some(m) = &draft.model {
            if !models.iter().any(|opt| &opt.id == m) {
                draft.model = None;
            }
        }
        self.draft = Some(draft.clone());
        cx.emit(ComposerEvent::DraftUpdated(draft));
        cx.notify();
    }

    fn set_draft_project(&mut self, project_id: String, cx: &mut Context<Self>) {
        let Some(mut draft) = self.draft.clone() else {
            return;
        };
        draft.project_id = project_id;
        self.project_dropdown_open = false;
        self.branch_picker_open = false;
        // Each project remembers its own branch choice; start from that one.
        draft.branch_user_set = false;
        let default_branch = self.default_branch_for(&draft.project_id);
        let pref = self.branch_preference_for(&draft.project_id);
        draft.apply_branch_preference(pref.as_ref(), &default_branch);
        self.draft = Some(draft.clone());
        cx.emit(ComposerEvent::DraftUpdated(draft));
        self.ensure_branch_info(cx);
        cx.notify();
    }

    fn project_by_id(&self, project_id: &str) -> Option<&Project> {
        self.snapshot.projects.iter().find(|p| p.id == project_id)
    }

    fn branch_details(&self, project_id: &str) -> Option<&ProjectBranches> {
        self.branch_info.get(project_id).and_then(|e| e.info.as_ref())
    }

    fn default_branch_for(&self, project_id: &str) -> String {
        project_default_branch(self.project_by_id(project_id), self.branch_details(project_id))
    }

    /// The hub's fresh answer when loaded, else what the project listing carried.
    fn branch_preference_for(&self, project_id: &str) -> Option<BranchPreference> {
        self.branch_details(project_id)
            .and_then(|info| info.preference.clone())
            .or_else(|| self.project_by_id(project_id).and_then(|p| p.branch_preference.clone()))
    }

    fn is_git_project(&self, project_id: &str) -> bool {
        self.branch_details(project_id).is_none_or(ProjectBranches::is_git_repo)
    }

    fn ensure_branch_info(&mut self, cx: &mut Context<Self>) {
        let Some(project_id) = self.draft.as_ref().map(|d| d.project_id.clone()) else {
            return;
        };
        if project_id.is_empty() || project_id == "external" {
            return;
        }
        let settled = self
            .branch_info
            .get(&project_id)
            .is_some_and(|e| e.loading || e.info.is_some() || e.error.is_some());
        if !settled {
            self.load_branches(project_id, cx);
        }
    }

    fn load_branches(&mut self, project_id: String, cx: &mut Context<Self>) {
        self.branch_info.entry(project_id.clone()).or_default().loading = true;
        let daemon = self.daemon.clone();
        cx.spawn(async move |this, cx| {
            let d = daemon.clone();
            let id = project_id.clone();
            let rx = crate::ui::spawn_daemon(&daemon, async move { d.project_branches(&id).await });
            let outcome = match rx.await {
                Ok(Ok(info)) => Ok(info),
                Ok(Err(crate::api::HubError::Http { status: 404, .. })) => Err(String::new()),
                Ok(Err(err)) => Err(err.to_string()),
                Err(_) => Err("Could not load branches".to_string()),
            };
            let _ = this.update(cx, |view, cx| view.finish_branch_load(project_id, outcome, cx));
        })
        .detach();
        cx.notify();
    }

    fn finish_branch_load(
        &mut self,
        project_id: String,
        outcome: Result<ProjectBranches, String>,
        cx: &mut Context<Self>,
    ) {
        let entry = self.branch_info.entry(project_id.clone()).or_default();
        entry.loading = false;
        match outcome {
            Ok(info) => {
                entry.error = None;
                entry.info = Some(info);
            }
            Err(message) => entry.error = Some(message),
        }
        if let Some(mut draft) = self.draft.clone().filter(|d| d.project_id == project_id) {
            let before = draft.clone();
            let default_branch = self.default_branch_for(&project_id);
            if !draft.branch_user_set {
                let pref = self.branch_preference_for(&project_id);
                draft.apply_branch_preference(pref.as_ref(), &default_branch);
            } else if draft.branch_mode == BRANCH_DEFAULT {
                draft.branch = Some(default_branch);
            }
            if draft != before {
                self.draft = Some(draft.clone());
                cx.emit(ComposerEvent::DraftUpdated(draft));
            }
        }
        cx.notify();
    }

    fn commit_draft(&mut self, draft: DraftState, cx: &mut Context<Self>) {
        self.draft = Some(draft.clone());
        cx.emit(ComposerEvent::DraftUpdated(draft));
        cx.notify();
    }

    /// Mirrors the web `saveProjectBranchPreference`: update the cache at once so the next
    /// draft agrees, then persist. A failed save only costs the remembered choice.
    fn save_branch_preference(&mut self, project_id: String, payload: serde_json::Value, cx: &mut Context<Self>) {
        let current = self.branch_preference_for(&project_id);
        let (_, current_custom) = normalize_branch_preference(current.as_ref());
        let next_custom = match payload.get("customBranch") {
            Some(value) => value.as_str().map(str::trim).filter(|b| !b.is_empty()).map(str::to_string),
            None => current_custom,
        };
        let next_mode = payload
            .get("mode")
            .and_then(|m| m.as_str())
            .map(str::to_string)
            .unwrap_or_else(|| if next_custom.is_some() { BRANCH_CUSTOM } else { BRANCH_WORKTREE }.to_string());
        self.set_cached_preference(&project_id, BranchPreference { mode: next_mode, custom_branch: next_custom });

        let daemon = self.daemon.clone();
        cx.spawn(async move |this, cx| {
            let d = daemon.clone();
            let id = project_id.clone();
            let rx = crate::ui::spawn_daemon(&daemon, async move { d.save_branch_preference(&id, payload).await });
            match rx.await {
                Ok(Ok(saved)) => {
                    let _ = this.update(cx, |view, cx| {
                        view.set_cached_preference(&project_id, saved);
                        cx.notify();
                    });
                }
                Ok(Err(err)) => tracing::warn!(error = %err, project = %project_id, "could not save branch preference"),
                Err(_) => {}
            }
        })
        .detach();
    }

    fn set_cached_preference(&mut self, project_id: &str, pref: BranchPreference) {
        let entry = self.branch_info.entry(project_id.to_string()).or_default();
        if let Some(info) = entry.info.as_mut() {
            info.preference = Some(pref);
        }
    }

    fn open_branch_picker(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let Some(project_id) = self.draft.as_ref().map(|d| d.project_id.clone()) else {
            return;
        };
        if self.sending || project_id.is_empty() {
            return;
        }
        self.branch_picker_open = true;
        self.project_dropdown_open = false;
        self.model_dropdown_open = false;
        self.branch_query.clear();
        self.branch_search.update(cx, |state, cx| state.set_value("", window, cx));
        let needs_load = match self.branch_info.get(&project_id) {
            None => true,
            Some(entry) => {
                !entry.loading
                    && (entry.error.is_some() || entry.info.as_ref().is_none_or(|i| i.branches.is_empty()))
            }
        };
        if needs_load {
            self.load_branches(project_id, cx);
        }
        self.branch_search.focus_handle(cx).focus(window, cx);
        cx.notify();
    }

    fn close_branch_picker(&mut self) {
        self.branch_picker_open = false;
        self.branch_query.clear();
    }

    fn pick_branch_slot(&mut self, slot: &'static str, window: &mut Window, cx: &mut Context<Self>) {
        let Some(mut draft) = self.draft.clone() else {
            return;
        };
        if self.sending {
            return;
        }
        let project_id = draft.project_id.clone();
        let default_branch = self.default_branch_for(&project_id);
        let pref = self.branch_preference_for(&project_id);
        let (_, saved_custom) = normalize_branch_preference(pref.as_ref());
        match slot {
            BRANCH_WORKTREE | BRANCH_DEFAULT => {
                self.close_branch_picker();
                draft.branch_mode = slot.to_string();
                draft.branch = (slot == BRANCH_DEFAULT).then_some(default_branch);
                draft.branch_user_set = true;
                self.commit_draft(draft, cx);
                self.save_branch_preference(project_id, serde_json::json!({ "mode": slot }), cx);
            }
            _ => match saved_custom {
                // Nothing saved yet: choosing "Pick branch" means choosing one.
                None => self.open_branch_picker(window, cx),
                Some(saved) if draft.branch_mode == BRANCH_CUSTOM => {
                    let _ = saved;
                    if self.branch_picker_open {
                        self.close_branch_picker();
                        cx.notify();
                    } else {
                        self.open_branch_picker(window, cx);
                    }
                }
                Some(saved) => {
                    self.close_branch_picker();
                    draft.branch_mode = BRANCH_CUSTOM.to_string();
                    draft.branch = Some(saved);
                    draft.branch_user_set = true;
                    self.commit_draft(draft, cx);
                    self.save_branch_preference(project_id, serde_json::json!({ "mode": BRANCH_CUSTOM }), cx);
                }
            },
        }
    }

    fn select_custom_branch(&mut self, name: &str, cx: &mut Context<Self>) {
        let name = name.trim();
        let Some(mut draft) = self.draft.clone().filter(|_| !name.is_empty() && !self.sending) else {
            return;
        };
        let project_id = draft.project_id.clone();
        self.close_branch_picker();
        draft.branch_mode = BRANCH_CUSTOM.to_string();
        draft.branch = Some(name.to_string());
        draft.branch_user_set = true;
        self.commit_draft(draft, cx);
        self.save_branch_preference(
            project_id,
            serde_json::json!({ "mode": BRANCH_CUSTOM, "customBranch": name }),
            cx,
        );
    }

    fn clear_custom_branch(&mut self, cx: &mut Context<Self>) {
        let Some(mut draft) = self.draft.clone().filter(|_| !self.sending) else {
            return;
        };
        let project_id = draft.project_id.clone();
        self.close_branch_picker();
        draft.branch_mode = BRANCH_WORKTREE.to_string();
        draft.branch = None;
        draft.branch_user_set = true;
        self.commit_draft(draft, cx);
        self.save_branch_preference(
            project_id,
            serde_json::json!({ "mode": BRANCH_WORKTREE, "customBranch": serde_json::Value::Null }),
            cx,
        );
    }

    fn branch_rows(&self, project_id: &str) -> Vec<BranchRow> {
        let pref = self.branch_preference_for(project_id);
        let (_, saved_custom) = normalize_branch_preference(pref.as_ref());
        let branches = self.branch_details(project_id).map(|i| i.branches.as_slice()).unwrap_or(&[]);
        branch_picker_rows(
            branches,
            &self.default_branch_for(project_id),
            saved_custom.as_deref(),
            &self.branch_query,
        )
    }

    /// Enter in the filter box takes the first row, like the web picker.
    fn pick_first_branch_row(&mut self, cx: &mut Context<Self>) {
        let Some(project_id) = self.draft.as_ref().map(|d| d.project_id.clone()) else {
            return;
        };
        if let Some(first) = self.branch_rows(&project_id).into_iter().next() {
            self.select_custom_branch(&first.name, cx);
        }
    }

    fn set_draft_access(&mut self, access_mode: &str, cx: &mut Context<Self>) {
        let Some(mut draft) = self.draft.clone() else {
            return;
        };
        draft.access_mode = access_mode.to_string();
        self.draft = Some(draft.clone());
        cx.emit(ComposerEvent::DraftUpdated(draft));
        cx.notify();
    }

    fn set_draft_model(&mut self, model: Option<String>, cx: &mut Context<Self>) {
        let Some(mut draft) = self.draft.clone() else {
            return;
        };
        draft.model = model;
        self.model_dropdown_open = false;
        self.draft = Some(draft.clone());
        cx.emit(ComposerEvent::DraftUpdated(draft));
        cx.notify();
    }

    pub fn submit(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let raw = self.input_state.read(cx).value().to_string();
        let trimmed = raw.trim().to_string();

        if trimmed.starts_with('/') && !trimmed.contains('\n') {
            self.execute_slash_command(&trimmed, window, cx);
            return;
        }

        if !self.can_send_message(cx) {
            return;
        }

        let Some(key) = self.active_key() else {
            return;
        };
        let attach_inputs = self.ready_attachment_inputs(&key);

        if let Some(draft) = self.draft.clone() {
            let prompt = crate::api::compose_with_attachments(&raw, &attach_inputs);
            let permission_mode = if draft.read_only() {
                Some("read-only".to_string())
            } else if draft.access_mode == "yolo" {
                Some("yolo".to_string())
            } else {
                Some(match draft.agent.as_str() {
                    "codex" => "workspace-write".to_string(),
                    "agy" | "claude" => "accept-edits".to_string(),
                    _ => "auto-accept".to_string(),
                })
            };
            let draft_title = draft.title.trim().to_string();
            let (branch_mode, branch) = draft.branch_request(
                self.is_git_project(&draft.project_id),
                &self.default_branch_for(&draft.project_id),
            );
            let req = CreateConversationRequest {
                request_id: Uuid::new_v4().to_string(),
                project_id: draft.project_id.clone(),
                agent: draft.agent.clone(),
                name: None,
                mode: None,
                read_only: draft.read_only(),
                permission_mode,
                model: draft.model.clone(),
                reasoning_effort: draft.reasoning_effort.clone(),
                service_tier: draft.service_tier.clone(),
                branch_mode,
                branch,
                prompt,
            };

            self.sending = true;
            cx.notify();

            let daemon = self.daemon.clone();
            cx.spawn_in(window, async move |this, cx| {
                let rx = crate::ui::spawn_daemon(&daemon, {
                    let d = daemon.clone();
                    async move {
                        let created = d.create_conversation(req).await?;
                        if !draft_title.is_empty() && draft_title != "New conversation" {
                            if let Ok(renamed) = d.rename_conversation(&created.id, &draft_title).await {
                                return Ok::<_, crate::api::HubError>(renamed);
                            }
                        }
                        Ok::<_, crate::api::HubError>(created)
                    }
                });
                if let Ok(result) = rx.await {
                    let _ = cx.update(|window, cx| {
                        let _ = this.update(cx, |view, cx| {
                            view.sending = false;
                            match result {
                                Ok(conv) => {
                                    view.attachments.remove("__draft__");
                                    view.clear_input(window, cx);
                                    cx.emit(ComposerEvent::Command(ChatCommand::OpenThread(
                                        conv.id,
                                    )));
                                }
                                Err(err) => {
                                    cx.emit(ComposerEvent::Error(err.to_string()));
                                }
                            }
                            cx.notify();
                        });
                    });
                }
            })
            .detach();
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

        let request_id = Uuid::new_v4().to_string();
        self.sending = true;
        cx.notify();

        let daemon = self.daemon.clone();
        cx.spawn_in(window, async move |this, cx| {
            let rx = crate::ui::spawn_daemon(&daemon, {
                let d = daemon.clone();
                async move {
                    d.send_follow_up_with_attachments(&conv_id, &raw, &attach_inputs, &request_id)
                        .await
                }
            });
            if let Ok(result) = rx.await {
                let _ = cx.update(|window, cx| {
                    let _ = this.update(cx, |view, cx| {
                        view.sending = false;
                        match result {
                            Ok(_) => {
                                view.attachments.remove(&key);
                                view.clear_input(window, cx);
                            }
                            Err(err) => {
                                cx.emit(ComposerEvent::Error(err.to_string()));
                            }
                        }
                        cx.notify();
                    });
                });
            }
        })
        .detach();
    }

    fn execute_slash_command(&mut self, raw: &str, window: &mut Window, cx: &mut Context<Self>) {
        let mut parts = raw.trim().splitn(2, char::is_whitespace);
        let name = parts.next().unwrap_or("").to_ascii_lowercase();
        let arg = parts.next().unwrap_or("").trim().to_string();

        match name.as_str() {
            "/help" => {
                self.input_state.update(cx, |s, cx| s.set_value("/", window, cx));
                cx.notify();
            }
            "/status" => {
                self.clear_input(window, cx);
                if let Some(conv) = &self.snapshot.active_conversation {
                    cx.emit(ComposerEvent::Command(ChatCommand::OpenDetailsModal(
                        conv.id.clone(),
                    )));
                }
            }
            "/model" => {
                if arg.is_empty() {
                    self.input_state
                        .update(cx, |s, cx| s.set_value("/model ", window, cx));
                    cx.notify();
                } else {
                    self.apply_model_command(&arg, window, cx);
                }
            }
            "/reasoning" => {
                if arg.is_empty() {
                    self.input_state
                        .update(cx, |s, cx| s.set_value("/reasoning ", window, cx));
                    cx.notify();
                } else {
                    let low = arg.to_ascii_lowercase();
                    if !REASONING_OPTIONS.contains(&low.as_str()) {
                        cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(
                            "Usage: /reasoning default|none|minimal|low|medium|high|xhigh|max"
                                .to_string(),
                        )));
                    } else {
                        self.apply_reasoning_command(&low, window, cx);
                    }
                }
            }
            "/fast" => {
                let mode = if arg.is_empty() {
                    "toggle".to_string()
                } else {
                    arg.to_ascii_lowercase()
                };
                if !matches!(mode.as_str(), "toggle" | "on" | "off" | "default" | "reset") {
                    cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(
                        "Usage: /fast [on|off|default]".to_string(),
                    )));
                } else {
                    self.apply_fast_command(&mode, window, cx);
                }
            }
            "/rename" => {
                if arg.is_empty() {
                    self.clear_input(window, cx);
                    if let Some(conv) = &self.snapshot.active_conversation {
                        cx.emit(ComposerEvent::Command(ChatCommand::OpenRenameModal(
                            conv.id.clone(),
                        )));
                    }
                } else {
                    self.apply_rename_command(&arg, window, cx);
                }
            }
            "/archive" => {
                self.clear_input(window, cx);
                if let Some(conv_id) = self.snapshot.active_conversation.as_ref().map(|c| c.id.clone())
                {
                    let daemon = self.daemon.clone();
                    cx.spawn(async move |this, cx| {
                        let rx = crate::ui::spawn_daemon(&daemon, {
                            let d = daemon.clone();
                            async move { d.archive_conversation(&conv_id).await }
                        });
                        if let Ok(res) = rx.await {
                            let _ = this.update(cx, |_, cx| {
                                let msg = match res {
                                    Ok(_) => "Conversation archived".to_string(),
                                    Err(e) => e.to_string(),
                                };
                                cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(msg)));
                            });
                        }
                    })
                    .detach();
                }
            }
            "/stop" => {
                self.clear_input(window, cx);
                self.stop_active_turn(cx);
            }
            "/resume" => {
                if let Some(conv) = &self.snapshot.active_conversation {
                    let conv_id = conv.id.clone();
                    self.clear_input(window, cx);
                    let daemon = self.daemon.clone();
                    let req_id = Uuid::new_v4().to_string();
                    self.sending = true;
                    cx.notify();
                    cx.spawn(async move |this, cx| {
                        let rx = crate::ui::spawn_daemon(&daemon, {
                            let d = daemon.clone();
                            async move {
                                d.send_follow_up(
                                    &conv_id,
                                    "Resume this task from its saved session. Inspect current state and continue safely.",
                                    &req_id,
                                )
                                .await
                            }
                        });
                        if let Ok(res) = rx.await {
                            let _ = this.update(cx, |view, cx| {
                                view.sending = false;
                                if let Err(e) = res {
                                    cx.emit(ComposerEvent::Error(e.to_string()));
                                }
                                cx.notify();
                            });
                        }
                    })
                    .detach();
                } else {
                    cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(
                        "Select a conversation first.".to_string(),
                    )));
                }
            }
            "/usage" => {
                self.clear_input(window, cx);
                cx.emit(ComposerEvent::Command(ChatCommand::OpenUsageModal));
            }
            _ => {
                cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(format!(
                    "Use the live terminal for {name}"
                ))));
            }
        }
    }

    fn apply_model_command(&mut self, model: &str, window: &mut Window, cx: &mut Context<Self>) {
        if let Some(mut draft) = self.draft.clone() {
            draft.model = Some(model.to_string());
            self.draft = Some(draft.clone());
            self.clear_input(window, cx);
            cx.emit(ComposerEvent::DraftUpdated(draft));
            cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(format!(
                "Model set to {model}"
            ))));
            return;
        }
        let Some(conv) = &self.snapshot.active_conversation else {
            return;
        };
        if conv.terminal_live {
            cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(
                "Pause the terminal before changing Hub settings.".to_string(),
            )));
            return;
        }
        let conv_id = conv.id.clone();
        let model_owned = model.to_string();
        self.clear_input(window, cx);
        let daemon = self.daemon.clone();
        cx.spawn(async move |this, cx| {
            let m2 = model_owned.clone();
            let rx = crate::ui::spawn_daemon(&daemon, {
                let d = daemon.clone();
                let cid = conv_id.clone();
                async move { d.set_model(&cid, &m2).await }
            });
            if let Ok(res) = rx.await {
                let _ = this.update(cx, |_, cx| {
                    let msg = match res {
                        Ok(_) => format!("Model saved for next turn: {model_owned}"),
                        Err(e) => e.to_string(),
                    };
                    cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(msg)));
                });
            }
        })
        .detach();
    }

    fn apply_reasoning_command(
        &mut self,
        effort: &str,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if let Some(mut draft) = self.draft.clone() {
            draft.reasoning_effort = if effort == "default" {
                None
            } else {
                Some(effort.to_string())
            };
            self.draft = Some(draft.clone());
            self.clear_input(window, cx);
            cx.emit(ComposerEvent::DraftUpdated(draft));
            cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(format!(
                "Reasoning set to {effort}"
            ))));
            return;
        }
        let Some(conv) = &self.snapshot.active_conversation else {
            return;
        };
        if conv.terminal_live {
            cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(
                "Pause the terminal before changing Hub settings.".to_string(),
            )));
            return;
        }
        let conv_id = conv.id.clone();
        let eff_owned = effort.to_string();
        self.clear_input(window, cx);
        let daemon = self.daemon.clone();
        cx.spawn(async move |this, cx| {
            let e2 = eff_owned.clone();
            let rx = crate::ui::spawn_daemon(&daemon, {
                let d = daemon.clone();
                let cid = conv_id.clone();
                async move { d.set_reasoning(&cid, &e2).await }
            });
            if let Ok(res) = rx.await {
                let _ = this.update(cx, |_, cx| {
                    let msg = match res {
                        Ok(_) => format!("Reasoning saved for next turn: {eff_owned}"),
                        Err(e) => e.to_string(),
                    };
                    cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(msg)));
                });
            }
        })
        .detach();
    }

    fn apply_fast_command(&mut self, mode: &str, window: &mut Window, cx: &mut Context<Self>) {
        if let Some(mut draft) = self.draft.clone() {
            let next = if mode == "toggle" {
                if matches!(draft.service_tier.as_deref(), Some("fast" | "priority")) {
                    "off"
                } else {
                    "on"
                }
            } else {
                mode
            };
            draft.service_tier = match next {
                "on" => Some("fast".to_string()),
                "off" => Some("default".to_string()),
                _ => None,
            };
            self.draft = Some(draft.clone());
            self.clear_input(window, cx);
            cx.emit(ComposerEvent::DraftUpdated(draft));
            return;
        }
        let Some(conv) = &self.snapshot.active_conversation else {
            return;
        };
        if conv.terminal_live {
            cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(
                "Pause the terminal before changing Hub settings.".to_string(),
            )));
            return;
        }
        let next = if mode == "toggle" {
            if matches!(conv.service_tier.as_deref(), Some("fast" | "priority")) {
                "off"
            } else {
                "on"
            }
        } else if mode == "reset" {
            "default"
        } else {
            mode
        }
        .to_string();
        let conv_id = conv.id.clone();
        self.clear_input(window, cx);
        let daemon = self.daemon.clone();
        cx.spawn(async move |this, cx| {
            let rx = crate::ui::spawn_daemon(&daemon, {
                let d = daemon.clone();
                async move { d.set_fast(&conv_id, &next).await }
            });
            if let Ok(res) = rx.await {
                let _ = this.update(cx, |_, cx| {
                    let msg = match res {
                        Ok(updated) => match updated.service_tier.as_deref() {
                            Some("fast" | "priority") => "Saved for next turn: Fast".to_string(),
                            Some("default") => "Saved for next turn: Standard".to_string(),
                            _ => "Saved for next turn: agent default speed".to_string(),
                        },
                        Err(e) => e.to_string(),
                    };
                    cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(msg)));
                });
            }
        })
        .detach();
    }

    fn apply_rename_command(&mut self, title: &str, window: &mut Window, cx: &mut Context<Self>) {
        let trimmed = title.trim();
        if trimmed.is_empty() || trimmed.len() > 120 {
            cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(
                "Thread name must contain 1–120 characters".to_string(),
            )));
            return;
        }
        if let Some(mut draft) = self.draft.clone() {
            draft.title = trimmed.to_string();
            self.draft = Some(draft.clone());
            self.clear_input(window, cx);
            cx.emit(ComposerEvent::DraftUpdated(draft));
            return;
        }
        let Some(conv_id) = self.snapshot.active_conversation.as_ref().map(|c| c.id.clone()) else {
            return;
        };
        let next_title = trimmed.to_string();
        self.clear_input(window, cx);
        let daemon = self.daemon.clone();
        cx.spawn(async move |this, cx| {
            let rx = crate::ui::spawn_daemon(&daemon, {
                let d = daemon.clone();
                async move { d.rename_conversation(&conv_id, &next_title).await }
            });
            if let Ok(res) = rx.await {
                let _ = this.update(cx, |_, cx| {
                    let msg = match res {
                        Ok(_) => "Conversation renamed".to_string(),
                        Err(e) => e.to_string(),
                    };
                    cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(msg)));
                });
            }
        })
        .detach();
    }

    fn stop_active_turn(&mut self, cx: &mut Context<Self>) {
        let Some(conv_id) = self.snapshot.active_conversation.as_ref().map(|c| c.id.clone()) else {
            return;
        };
        self.sending = true;
        cx.notify();
        let daemon = self.daemon.clone();
        cx.spawn(async move |this, cx| {
            let rx = crate::ui::spawn_daemon(&daemon, {
                let d = daemon.clone();
                async move { d.stop_conversation(&conv_id).await }
            });
            if let Ok(res) = rx.await {
                let _ = this.update(cx, |view, cx| {
                    view.sending = false;
                    if let Err(e) = res {
                        cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(e.to_string())));
                    }
                    cx.notify();
                });
            }
        })
        .detach();
    }

    pub fn attach_images_from_picker(&mut self, _window: &mut Window, cx: &mut Context<Self>) {
        let Some(key) = self.active_key() else {
            return;
        };
        let Some(project_id) = self.current_project_id() else {
            cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(
                "Choose a project before attaching an image.".to_string(),
            )));
            return;
        };

        cx.spawn(async move |this, cx| {
            let files = cx
                .background_executor()
                .spawn(async move { pick_image_files() })
                .await;
            if files.is_empty() {
                return;
            }
            let _ = this.update(cx, |view, cx| {
                for (name, mime, bytes) in files {
                    view.start_image_upload(key.clone(), project_id.clone(), name, mime, bytes, cx);
                }
            });
        })
        .detach();
    }

    pub fn paste_image_from_clipboard(&mut self, _window: &mut Window, cx: &mut Context<Self>) {
        let Some(key) = self.active_key() else {
            return;
        };
        let Some(project_id) = self.current_project_id() else {
            return;
        };

        cx.spawn(async move |this, cx| {
            let result = cx
                .background_executor()
                .spawn(async move { read_clipboard_image_png() })
                .await;
            match result {
                Ok(Some((name, png))) => {
                    let _ = this.update(cx, |view, cx| {
                        view.start_image_upload(
                            key,
                            project_id,
                            name,
                            "image/png".to_string(),
                            png,
                            cx,
                        );
                    });
                }
                Ok(None) => {}
                Err(err) => {
                    let _ = this.update(cx, |_, cx| {
                        cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(err)));
                    });
                }
            }
        })
        .detach();
    }

    fn start_image_upload(
        &mut self,
        key: String,
        project_id: String,
        filename: String,
        mime: String,
        bytes: Vec<u8>,
        cx: &mut Context<Self>,
    ) {
        let chip_id = Uuid::new_v4().to_string();
        let chip = AttachmentChip {
            id: chip_id.clone(),
            filename: filename.clone(),
            project_id: project_id.clone(),
            path: String::new(),
            url: String::new(),
            description: String::new(),
            status: AttachmentStatus::Uploading,
        };
        self.attachments
            .entry(key.clone())
            .or_default()
            .push(chip);
        cx.notify();

        let daemon = self.daemon.clone();
        cx.spawn(async move |this, cx| {
            let rx = crate::ui::spawn_daemon(&daemon, {
                let d = daemon.clone();
                async move {
                    d.upload_and_describe_image(&project_id, &filename, &mime, &bytes)
                        .await
                }
            });
            if let Ok(result) = rx.await {
                let _ = this.update(cx, |view, cx| {
                    if let Some(list) = view.attachments.get_mut(&key) {
                        if let Some(entry) = list.iter_mut().find(|c| c.id == chip_id) {
                            match result {
                                Ok(uploaded) => {
                                    entry.path = uploaded.upload.path;
                                    entry.url = uploaded.upload.url;
                                    entry.description = uploaded
                                        .vision
                                        .filter(|v| v.described && !v.text.trim().is_empty())
                                        .map(|v| v.text.trim().to_string())
                                        .unwrap_or_default();
                                    entry.status = AttachmentStatus::Ready;
                                }
                                Err(err) => {
                                    entry.status = AttachmentStatus::Error(err.to_string());
                                }
                            }
                        }
                    }
                    cx.notify();
                });
            }
        })
        .detach();
    }

    fn remove_attachment(&mut self, key: &str, chip_id: &str, cx: &mut Context<Self>) {
        if let Some(list) = self.attachments.get_mut(key) {
            list.retain(|c| c.id != chip_id);
        }
        cx.notify();
    }

    pub fn toggle_voice_recording(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if self.transcribing {
            return;
        }
        if self.recording {
            self.stop_voice_recording(window, cx);
        } else {
            self.start_voice_recording(cx);
        }
    }

    fn start_voice_recording(&mut self, cx: &mut Context<Self>) {
        if self.snapshot.config.hub_url.trim().is_empty() {
            cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(
                "Configure your Hub URL in Settings first.".to_string(),
            )));
            return;
        }
        if self
            .snapshot
            .transcribe_config
            .as_ref()
            .is_none_or(|c| !c.configured)
        {
            cx.emit(ComposerEvent::Command(ChatCommand::OpenGroqSettings));
            cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(
                "Enter your Groq API key to enable voice input.".to_string(),
            )));
            return;
        }

        if let Err(err) = self.mic_recorder.start() {
            cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(err)));
            return;
        }

        self.recording = true;
        self.rms_bars = [0.15; 8];
        let task = cx.spawn(async move |this, cx| {
            loop {
                cx.background_executor()
                    .timer(Duration::from_millis(70))
                    .await;
                let keep = this
                    .update(cx, |view, cx| {
                        if !view.recording {
                            return false;
                        }
                        let rms = view.mic_recorder.rms_level();
                        view.rms_bars.rotate_left(1);
                        view.rms_bars[7] = (rms * 3.2).clamp(0.12, 1.0);
                        cx.notify();
                        true
                    })
                    .unwrap_or(false);
                if !keep {
                    break;
                }
            }
        });
        self.rms_task = Some(task);
        cx.notify();
    }

    fn stop_voice_recording(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        self.recording = false;
        self.rms_task = None;

        let wav = match self.mic_recorder.stop() {
            Ok(bytes) => bytes,
            Err(err) => {
                cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(err)));
                cx.notify();
                return;
            }
        };

        if wav.len() < 1600 {
            cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(
                "Recording was too short. Speak and tap again to stop.".to_string(),
            )));
            cx.notify();
            return;
        }

        self.transcribing = true;
        cx.notify();

        let daemon = self.daemon.clone();
        cx.spawn_in(window, async move |this, cx| {
            let rx = crate::ui::spawn_daemon(&daemon, {
                let d = daemon.clone();
                async move {
                    d.transcribe_audio(&wav, "audio/wav", Some("whisper-large-v3-turbo"))
                        .await
                }
            });
            if let Ok(result) = rx.await {
                let _ = cx.update(|window, cx| {
                    let _ = this.update(cx, |view, cx| {
                        view.transcribing = false;
                        match result {
                            Ok(res) => {
                                let text = res.text.trim();
                                if text.is_empty() {
                                    cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(
                                        "No speech detected.".to_string(),
                                    )));
                                } else {
                                    let current = view.input_state.read(cx).value().to_string();
                                    let next = if current.is_empty() {
                                        text.to_string()
                                    } else if current.ends_with(' ') || current.ends_with('\n') {
                                        format!("{current}{text}")
                                    } else {
                                        format!("{current} {text}")
                                    };
                                    view.input_state.update(cx, |s, cx| {
                                        s.set_value(next, window, cx);
                                    });
                                    view.focus_input(window, cx);
                                }
                            }
                            Err(err) => {
                                let msg = err.to_string();
                                let lower = msg.to_ascii_lowercase();
                                if lower.contains("401")
                                    || lower.contains("api key")
                                    || lower.contains("unauthorized")
                                {
                                    cx.emit(ComposerEvent::Command(ChatCommand::OpenGroqSettings));
                                }
                                cx.emit(ComposerEvent::Command(ChatCommand::ShowToast(msg)));
                            }
                        }
                        cx.notify();
                    });
                });
            }
        })
        .detach();
    }

    fn render_draft_card(&mut self, palette: &HubPalette, cx: &mut Context<Self>) -> Option<AnyElement> {
        let draft = self.draft.clone()?;
        let non_external: Vec<_> = self
            .snapshot
            .projects
            .iter()
            .filter(|p| !p.external)
            .cloned()
            .collect();
        let current_proj_name = non_external
            .iter()
            .find(|p| p.id == draft.project_id)
            .map(|p| p.name.clone())
            .unwrap_or_else(|| "Select project".to_string());
        let models = self.models_for_agent(&draft.agent);
        let current_model_label = draft
            .model
            .as_deref()
            .and_then(|id| models.iter().find(|m| m.id == id).map(|m| m.label.clone()))
            .or_else(|| draft.model.clone())
            .unwrap_or_else(|| "Agent default".to_string());

        let writing_label = match draft.agent.as_str() {
            "codex" => "Sandbox · project writes",
            "agy" | "claude" => "Sandbox · accept edits",
            _ => "Sandbox · auto-accept",
        };
        let access_modes = [
            ("yolo", "YOLO"),
            ("writing", writing_label),
            ("read-only", "Read-only"),
        ];

        // polish.css `.draft-settings`: an open, centred setup step (serif title, segmented
        // agent picker) sitting directly above the composer rather than a boxed form.
        let (seg_track, seg_thumb) = if palette.is_dark {
            (gpui::hsla(0., 0., 0., 0.28), gpui::Hsla::from(gpui::rgb(0x3d3d3a)))
        } else {
            (palette.hover, palette.raised)
        };
        let branch_field = self.render_branch_field(&draft, palette, cx);
        Some(
            v_flex()
                .w_full()
                .mb(px(18.))
                .px(px(6.))
                .gap(px(10.))
                .child(
                    h_flex()
                        .items_start()
                        .justify_between()
                        .gap(px(16.))
                        .mb(px(12.))
                        .child(
                            v_flex()
                                .min_w_0()
                                .gap(px(6.))
                                .child(
                                    div()
                                        .font_family("Georgia")
                                        .text_size(px(30.))
                                        .line_height(px(36.))
                                        .text_color(palette.ink)
                                        .child("New conversation"),
                                )
                                .child(
                                    div()
                                        .text_size(px(13.5))
                                        .text_color(palette.muted)
                                        .child(format!(
                                            "Pick an agent and settings for {current_proj_name}, then describe the task below."
                                        )),
                                ),
                        )
                        .child(
                            Button::new("draft-discard-btn")
                                .ghost()
                                .small()
                                .label("Discard")
                                .on_click(cx.listener(|_, _, _, cx| {
                                    cx.emit(ComposerEvent::Command(ChatCommand::DiscardDraft));
                                })),
                        ),
                )
                .child(
                    div()
                        .text_size(px(12.))
                        .font_medium()
                        .text_color(palette.muted)
                        .child("Agent"),
                )
                .child(
                    h_flex()
                        .min_h(px(44.))
                        .p(px(4.))
                        .gap(px(4.))
                        .rounded(px(13.))
                        .bg(seg_track)
                        .children(AGENTS.iter().map(|&agent| {
                            let active = draft.agent == agent;
                            div()
                                .id(SharedString::from(format!("draft-agent-pill-{agent}")))
                                .cursor_pointer()
                                .flex_1()
                                .min_h(px(36.))
                                .px(px(8.))
                                .rounded(px(10.))
                                .flex()
                                .items_center()
                                .justify_center()
                                .gap(px(7.))
                                .text_size(px(13.5))
                                .when(active, |pill| {
                                    pill.bg(seg_thumb)
                                        .shadow_sm()
                                        .font_semibold()
                                        .text_color(palette.ink)
                                })
                                .when(!active, |pill| {
                                    pill.text_color(palette.muted)
                                        .hover(|s| s.text_color(palette.ink))
                                })
                                .on_click(cx.listener(move |this, _, _, cx| {
                                    this.set_draft_agent(agent, cx);
                                }))
                                .child(
                                    gpui::svg()
                                        .data(agent_icon_svg(agent))
                                        .size(px(16.))
                                        .flex_shrink_0()
                                        .opacity(if active { 1.0 } else { 0.55 }),
                                )
                                .child(div().truncate().child(agent_display_name(agent)))
                        })),
                )
                .child(
                    h_flex()
                        .flex_wrap()
                        .items_center()
                        .gap(px(8.))
                        .child(
                            Button::new("draft-project-btn")
                                .outline()
                                .small()
                                .icon(IconName::Folder)
                                .label(current_proj_name)
                                .on_click(cx.listener(|this, _, _, cx| {
                                    this.project_dropdown_open = !this.project_dropdown_open;
                                    this.model_dropdown_open = false;
                                    cx.notify();
                                })),
                        )
                        .child(
                            h_flex()
                                .p(px(2.))
                                .gap(px(2.))
                                .rounded(px(8.))
                                .bg(palette.input)
                                .children(access_modes.into_iter().map(|(mode, label)| {
                                    let active = draft.access_mode == mode;
                                    div()
                                        .id(SharedString::from(format!("draft-acc-{mode}")))
                                        .cursor_pointer()
                                        .px(px(8.))
                                        .py(px(4.))
                                        .rounded(px(6.))
                                        .text_xs()
                                        .when(active, |b| {
                                            b.bg(palette.raised)
                                                .font_semibold()
                                                .text_color(palette.ink)
                                        })
                                        .when(!active, |b| b.text_color(palette.muted))
                                        .on_click(cx.listener(move |this, _, _, cx| {
                                            this.set_draft_access(mode, cx);
                                        }))
                                        .child(label)
                                })),
                        )
                        .child(
                            Button::new("draft-model-btn")
                                .outline()
                                .small()
                                .label(format!("Model: {current_model_label}"))
                                .on_click(cx.listener(|this, _, _, cx| {
                                    this.model_dropdown_open = !this.model_dropdown_open;
                                    this.project_dropdown_open = false;
                                    cx.notify();
                                })),
                        ),
                )
                .when(self.project_dropdown_open && !non_external.is_empty(), |card| {
                    card.child(
                        v_flex()
                            .p(px(4.))
                            .rounded(px(8.))
                            .bg(palette.input)
                            .border_1()
                            .border_color(palette.line)
                            .gap(px(2.))
                            .children(non_external.into_iter().map(|proj| {
                                let selected = proj.id == draft.project_id;
                                let pid = proj.id.clone();
                                h_flex()
                                    .id(SharedString::from(format!("draft-proj-opt-{}", proj.id)))
                                    .cursor_pointer()
                                    .items_center()
                                    .justify_between()
                                    .px(px(8.))
                                    .py(px(5.))
                                    .rounded(px(6.))
                                    .when(selected, |r| r.bg(palette.raised))
                                    .hover(|s| s.bg(palette.hover))
                                    .on_click(cx.listener(move |this, _, _, cx| {
                                        this.set_draft_project(pid.clone(), cx);
                                    }))
                                    .child(div().text_xs().text_color(palette.ink).child(proj.name))
                                    .when(selected, |r| {
                                        r.child(Icon::new(IconName::Check).xsmall().text_color(palette.ink))
                                    })
                            })),
                    )
                })
                .when(self.model_dropdown_open, |card| {
                    card.child(
                        v_flex()
                            .p(px(4.))
                            .rounded(px(8.))
                            .bg(palette.input)
                            .border_1()
                            .border_color(palette.line)
                            .gap(px(2.))
                            .child(
                                h_flex()
                                    .id("draft-model-default")
                                    .cursor_pointer()
                                    .items_center()
                                    .justify_between()
                                    .px(px(8.))
                                    .py(px(5.))
                                    .rounded(px(6.))
                                    .when(draft.model.is_none(), |r| r.bg(palette.raised))
                                    .hover(|s| s.bg(palette.hover))
                                    .on_click(cx.listener(|this, _, _, cx| {
                                        this.set_draft_model(None, cx);
                                    }))
                                    .child(div().text_xs().text_color(palette.ink).child("Agent default")),
                            )
                            .children(models.into_iter().map(|m| {
                                let selected = draft.model.as_deref() == Some(m.id.as_str());
                                let mid = m.id.clone();
                                h_flex()
                                    .id(SharedString::from(format!("draft-model-opt-{}", m.id)))
                                    .cursor_pointer()
                                    .items_center()
                                    .justify_between()
                                    .px(px(8.))
                                    .py(px(5.))
                                    .rounded(px(6.))
                                    .when(selected, |r| r.bg(palette.raised))
                                    .hover(|s| s.bg(palette.hover))
                                    .on_click(cx.listener(move |this, _, _, cx| {
                                        this.set_draft_model(Some(mid.clone()), cx);
                                    }))
                                    .child(div().text_xs().text_color(palette.ink).child(m.label))
                                    .when(selected, |r| {
                                        r.child(Icon::new(IconName::Check).xsmall().text_color(palette.ink))
                                    })
                            })),
                    )
                })
                .children(branch_field)
                .into_any_element(),
        )
    }

    /// polish.css `.draft-branch-field`: "New worktree" / `<default branch>` / "Pick branch ▾",
    /// with a one-line hint of what the choice means. Hidden for non-git projects.
    fn render_branch_field(
        &mut self,
        draft: &DraftState,
        palette: &HubPalette,
        cx: &mut Context<Self>,
    ) -> Option<AnyElement> {
        let project_id = draft.project_id.clone();
        if project_id.is_empty() || project_id == "external" || !self.is_git_project(&project_id) {
            return None;
        }
        let default_branch = self.default_branch_for(&project_id);
        let pref = self.branch_preference_for(&project_id);
        let (_, saved_custom) = normalize_branch_preference(pref.as_ref());
        let mut active = draft.branch_mode.clone();
        if active == BRANCH_CUSTOM && draft.branch.is_none() && saved_custom.is_none() {
            active = BRANCH_WORKTREE.to_string();
        }
        let custom_label = if active == BRANCH_CUSTOM {
            draft.branch.clone().or_else(|| saved_custom.clone())
        } else {
            saved_custom.clone()
        };
        let custom_set = custom_label.is_some();
        let custom_label = custom_label.unwrap_or_else(|| "Pick branch".to_string());
        let hint = draft.branch_hint(&default_branch);
        let busy = self.sending;
        let (track, thumb) = if palette.is_dark {
            (gpui::hsla(0., 0., 0., 0.28), gpui::Hsla::from(gpui::rgb(0x3d3d3a)))
        } else {
            (palette.hover, palette.raised)
        };
        let slots: [(&'static str, String, &'static [u8]); 3] = [
            (BRANCH_WORKTREE, "New worktree".to_string(), BRANCH_WORKTREE_SVG),
            (BRANCH_DEFAULT, default_branch.clone(), BRANCH_DEFAULT_SVG),
            (BRANCH_CUSTOM, custom_label, BRANCH_PIN_SVG),
        ];
        let picker = self
            .branch_picker_open
            .then(|| self.render_branch_picker(&project_id, saved_custom.as_deref(), palette, cx));

        Some(
            v_flex()
                .w_full()
                .mt(px(4.))
                .gap(px(8.))
                .child(
                    h_flex()
                        .items_center()
                        .justify_between()
                        .gap(px(12.))
                        .child(
                            div()
                                .text_size(px(12.))
                                .font_medium()
                                .text_color(palette.muted)
                                .child("Branch"),
                        )
                        .child(
                            h_flex()
                                .items_center()
                                .gap(px(6.))
                                .min_w_0()
                                .child(
                                    div()
                                        .min_w_0()
                                        .truncate()
                                        .text_size(px(12.))
                                        .text_color(palette.faint)
                                        .child(hint),
                                )
                                .when(active == BRANCH_CUSTOM, |row| {
                                    row.child(
                                        div()
                                            .id("draft-branch-change")
                                            .cursor_pointer()
                                            .px(px(6.))
                                            .rounded(px(6.))
                                            .text_size(px(12.))
                                            .text_color(palette.accent_ink)
                                            .hover(|s| s.bg(palette.hover))
                                            .on_click(cx.listener(|this, _, window, cx| {
                                                if this.branch_picker_open {
                                                    this.close_branch_picker();
                                                    cx.notify();
                                                } else {
                                                    this.open_branch_picker(window, cx);
                                                }
                                            }))
                                            .child("Change"),
                                    )
                                }),
                        ),
                )
                .child(
                    h_flex()
                        .min_h(px(40.))
                        .p(px(3.))
                        .gap(px(4.))
                        .rounded(px(12.))
                        .bg(track)
                        .when(busy, |t| t.opacity(0.6))
                        .children(slots.into_iter().map(|(slot, label, svg)| {
                            let is_active = active == slot;
                            let is_pick = slot == BRANCH_CUSTOM;
                            div()
                                .id(SharedString::from(format!("draft-branch-{slot}")))
                                .cursor_pointer()
                                .flex_1()
                                .min_w_0()
                                .min_h(px(34.))
                                .px(px(8.))
                                .rounded(px(9.))
                                .flex()
                                .items_center()
                                .justify_center()
                                .gap(px(6.))
                                .text_size(px(13.))
                                .when(is_active, |p| {
                                    p.bg(thumb).shadow_sm().font_semibold().text_color(palette.ink)
                                })
                                .when(!is_active, |p| {
                                    p.text_color(palette.muted).hover(|s| s.text_color(palette.ink))
                                })
                                .on_click(cx.listener(move |this, _, window, cx| {
                                    this.pick_branch_slot(slot, window, cx);
                                }))
                                .child(
                                    gpui::svg()
                                        .data(svg)
                                        .size(px(15.))
                                        .flex_shrink_0()
                                        .text_color(if is_active { palette.ink } else { palette.muted })
                                        .opacity(0.8),
                                )
                                .child(
                                    div()
                                        .min_w_0()
                                        .truncate()
                                        .when(is_pick && !custom_set, |l| l.opacity(0.8))
                                        .child(label),
                                )
                                .when(is_pick, |p| {
                                    p.child(
                                        div().flex_shrink_0().text_size(px(11.)).text_color(palette.muted).child("▾"),
                                    )
                                })
                        })),
                )
                .children(picker)
                .into_any_element(),
        )
    }

    /// The "Pick branch" dropdown: filter box, branch rows with tags, "Use “typed”", and a
    /// footer to forget the saved branch.
    fn render_branch_picker(
        &mut self,
        project_id: &str,
        saved_custom: Option<&str>,
        palette: &HubPalette,
        cx: &mut Context<Self>,
    ) -> AnyElement {
        let rows = self.branch_rows(project_id);
        let entry = self.branch_info.get(project_id);
        let loading = entry.is_some_and(|e| e.loading);
        let error = entry.and_then(|e| e.error.clone()).filter(|e| !e.is_empty());
        let all = self.branch_details(project_id).map(|i| i.branches.as_slice()).unwrap_or(&[]);
        let has_generated = all.iter().any(|b| b.generated);
        let query_empty = self.branch_query.trim().is_empty();
        let status: Option<String> = if loading && all.is_empty() {
            Some("Loading branches…".to_string())
        } else if let Some(err) = error {
            Some(format!("{err} — type a branch name above."))
        } else if query_empty && has_generated && !rows.is_empty() {
            Some("Showing project branches · type to search agent/* branches".to_string())
        } else if rows.is_empty() {
            Some("No matching branches".to_string())
        } else {
            None
        };
        let saved = saved_custom.map(str::to_string);

        v_flex()
            .w_full()
            .p(px(8.))
            .gap(px(6.))
            .rounded(px(12.))
            .bg(palette.elev)
            .border_1()
            .border_color(palette.line)
            .shadow_md()
            .child(Input::new(&self.branch_search))
            .children(status.map(|text| {
                div().px(px(4.)).text_xs().text_color(palette.muted).child(text)
            }))
            .child(
                v_flex()
                    .id("draft-branch-list")
                    .max_h(px(232.))
                    .overflow_y_scroll()
                    .gap(px(1.))
                    .children(rows.into_iter().enumerate().map(|(index, row)| {
                        let selected = !row.typed && saved.as_deref() == Some(row.name.as_str());
                        let name = row.name.clone();
                        let title = if row.typed {
                            format!("Use “{}”", row.name)
                        } else {
                            row.name.clone()
                        };
                        h_flex()
                            .id(SharedString::from(format!("draft-branch-opt-{index}")))
                            .cursor_pointer()
                            .items_center()
                            .justify_between()
                            .gap(px(8.))
                            .px(px(8.))
                            .py(px(6.))
                            .rounded(px(8.))
                            .when(selected, |r| r.bg(palette.accent_soft))
                            .hover(|s| s.bg(palette.hover))
                            .on_click(cx.listener(move |this, _, _, cx| {
                                this.select_custom_branch(&name, cx);
                            }))
                            .child(
                                div()
                                    .min_w_0()
                                    .truncate()
                                    .text_size(px(13.))
                                    .text_color(palette.ink)
                                    .child(title),
                            )
                            .child(h_flex().flex_shrink_0().gap(px(4.)).children(
                                row.tags.iter().map(|tag| {
                                    div()
                                        .px(px(6.))
                                        .py(px(1.))
                                        .rounded(px(6.))
                                        .bg(palette.hover)
                                        .text_size(px(10.5))
                                        .text_color(palette.muted)
                                        .child(*tag)
                                }),
                            ))
                    })),
            )
            .when(saved.is_some(), |panel| {
                panel.child(
                    h_flex().justify_end().child(
                        Button::new("draft-branch-clear")
                            .ghost()
                            .small()
                            .label("Clear saved branch")
                            .on_click(cx.listener(|this, _, _, cx| {
                                this.clear_custom_branch(cx);
                            })),
                    ),
                )
            })
            .into_any_element()
    }

    fn render_slash_menu(
        &self,
        palette: &HubPalette,
        cx: &mut Context<Self>,
    ) -> Option<AnyElement> {
        let value = self.input_state.read(cx).value().to_string();
        let trimmed = value.trim();
        let agent = self.current_agent();
        if !matches!(agent.as_str(), "codex" | "agy" | "claude")
            || !trimmed.starts_with('/')
            || trimmed.contains('\n')
        {
            return None;
        }

        let mut split = trimmed.splitn(2, char::is_whitespace);
        let cmd_prefix = split.next().unwrap_or("").to_ascii_lowercase();
        let arg_query = split.next().unwrap_or("").trim().to_ascii_lowercase();

        if cmd_prefix == "/model" {
            let matches: Vec<ModelOption> = self
                .models_for_agent(&agent)
                .into_iter()
                .filter(|m| {
                    arg_query.is_empty()
                        || format!("{} {}", m.id, m.label)
                            .to_ascii_lowercase()
                            .contains(&arg_query)
                })
                .take(8)
                .collect();
            let current = self.current_model();
            return Some(
                v_flex()
                    .w_full()
                    .mb(px(8.))
                    .p(px(6.))
                    .rounded(px(14.))
                    .bg(palette.raised)
                    .border_1()
                    .border_color(palette.line)
                    .shadow_lg()
                    .gap(px(2.))
                    .child(
                        div()
                            .px(px(8.))
                            .py(px(4.))
                            .text_xs()
                            .font_semibold()
                            .text_color(palette.muted)
                            .child(format!("{} models", agent_display_name(&agent))),
                    )
                    .children(matches.into_iter().map(|m| {
                        let is_cur = current.as_deref() == Some(m.id.as_str());
                        let mid = m.id.clone();
                        h_flex()
                            .id(SharedString::from(format!("slash-model-{}", m.id)))
                            .cursor_pointer()
                            .items_center()
                            .justify_between()
                            .px(px(8.))
                            .py(px(6.))
                            .rounded(px(8.))
                            .hover(|s| s.bg(palette.hover))
                            .on_click(cx.listener(move |this, _, window, cx| {
                                this.apply_model_command(&mid, window, cx);
                            }))
                            .child(
                                h_flex()
                                    .gap(px(8.))
                                    .child(div().text_xs().font_semibold().text_color(palette.ink).child(m.id))
                                    .child(div().text_xs().text_color(palette.muted).child(m.label)),
                            )
                            .child(
                                div()
                                    .text_xs()
                                    .text_color(palette.muted)
                                    .child(if is_cur { "Current" } else { "Select" }),
                            )
                    }))
                    .into_any_element(),
            );
        }

        if cmd_prefix == "/reasoning" {
            let matches: Vec<&str> = REASONING_OPTIONS
                .iter()
                .copied()
                .filter(|lvl| arg_query.is_empty() || lvl.contains(&arg_query))
                .collect();
            return Some(
                v_flex()
                    .w_full()
                    .mb(px(8.))
                    .p(px(6.))
                    .rounded(px(14.))
                    .bg(palette.raised)
                    .border_1()
                    .border_color(palette.line)
                    .shadow_lg()
                    .gap(px(2.))
                    .child(
                        div()
                            .px(px(8.))
                            .py(px(4.))
                            .text_xs()
                            .font_semibold()
                            .text_color(palette.muted)
                            .child("Reasoning effort"),
                    )
                    .children(matches.into_iter().map(|lvl| {
                        h_flex()
                            .id(SharedString::from(format!("slash-reason-{lvl}")))
                            .cursor_pointer()
                            .items_center()
                            .justify_between()
                            .px(px(8.))
                            .py(px(6.))
                            .rounded(px(8.))
                            .hover(|s| s.bg(palette.hover))
                            .on_click(cx.listener(move |this, _, window, cx| {
                                this.apply_reasoning_command(lvl, window, cx);
                            }))
                            .child(div().text_xs().font_semibold().text_color(palette.ink).child(lvl))
                            .child(
                                div()
                                    .text_xs()
                                    .text_color(palette.muted)
                                    .child(effort_label(lvl)),
                            )
                    }))
                    .into_any_element(),
            );
        }

        let catalog = if agent == "codex" {
            CODEX_COMMANDS
        } else {
            NON_CODEX_COMMANDS
        };
        let matches: Vec<(&str, &str, &str)> = catalog
            .iter()
            .copied()
            .filter(|(cmd, _, _)| cmd.starts_with(&cmd_prefix))
            .collect();

        Some(
            v_flex()
                .w_full()
                .mb(px(8.))
                .p(px(6.))
                .rounded(px(14.))
                .bg(palette.raised)
                .border_1()
                .border_color(palette.line)
                .shadow_lg()
                .gap(px(2.))
                .when(matches.is_empty(), |box_| {
                    box_.child(
                        div()
                            .px(px(8.))
                            .py(px(6.))
                            .text_xs()
                            .text_color(palette.muted)
                            .child("Unknown command."),
                    )
                })
                .children(matches.into_iter().map(|(cmd, desc, target)| {
                    h_flex()
                        .id(SharedString::from(format!("slash-cmd-{cmd}")))
                        .cursor_pointer()
                        .items_center()
                        .justify_between()
                        .gap(px(8.))
                        .px(px(8.))
                        .py(px(6.))
                        .rounded(px(8.))
                        .hover(|s| s.bg(palette.hover))
                        .on_click(cx.listener(move |this, _, window, cx| {
                            if matches!(cmd, "/model" | "/reasoning" | "/rename") {
                                this.input_state.update(cx, |s, cx| {
                                    s.set_value(format!("{cmd} "), window, cx);
                                });
                                this.focus_input(window, cx);
                                cx.notify();
                            } else {
                                this.execute_slash_command(cmd, window, cx);
                            }
                        }))
                        .child(
                            h_flex()
                                .gap(px(8.))
                                .min_w_0()
                                .child(
                                    div()
                                        .text_xs()
                                        .font_semibold()
                                        .text_color(palette.ink)
                                        .child(cmd),
                                )
                                .child(
                                    div()
                                        .text_xs()
                                        .text_color(palette.muted)
                                        .truncate()
                                        .child(desc),
                                ),
                        )
                        .child(div().text_xs().text_color(palette.muted).child(target))
                }))
                .into_any_element(),
        )
    }

    fn render_attachments_bar(
        &self,
        palette: &HubPalette,
        cx: &mut Context<Self>,
    ) -> Option<AnyElement> {
        let key = self.active_key()?;
        let list = self.attachments.get(&key)?.clone();
        if list.is_empty() {
            return None;
        }

        Some(
            h_flex()
                .flex_wrap()
                .gap(px(6.))
                .mb(px(8.))
                .children(list.into_iter().map(|chip| {
                    let status_label = match &chip.status {
                        AttachmentStatus::Uploading => "Uploading…".to_string(),
                        AttachmentStatus::Analyzing => "Describing…".to_string(),
                        AttachmentStatus::Ready => {
                            if chip.description.is_empty() {
                                "Attached".to_string()
                            } else {
                                "Described".to_string()
                            }
                        }
                        AttachmentStatus::Error(err) => err.clone(),
                    };
                    let is_err = matches!(chip.status, AttachmentStatus::Error(_));
                    let chip_id = chip.id.clone();
                    let k = key.clone();

                    h_flex()
                        .items_center()
                        .gap(px(6.))
                        .px(px(10.))
                        .py(px(5.))
                        .rounded(px(10.))
                        .bg(if is_err { palette.danger_soft } else { palette.raised })
                        .border_1()
                        .border_color(if is_err { palette.red.opacity(0.5) } else { palette.line })
                        .child(Icon::new(IconName::File).xsmall().text_color(palette.muted))
                        .child(
                            v_flex()
                                .child(
                                    div()
                                        .text_xs()
                                        .font_medium()
                                        .text_color(palette.ink)
                                        .child(chip.filename),
                                )
                                .child(
                                    div()
                                        .text_xs()
                                        .text_color(if is_err { palette.red } else { palette.muted })
                                        .child(status_label),
                                ),
                        )
                        .child(
                            Button::new(SharedString::from(format!("rm-attach-{}", chip.id)))
                                .ghost()
                                .xsmall()
                                .icon(IconName::Close)
                                .on_click(cx.listener(move |this, _, _, cx| {
                                    this.remove_attachment(&k, &chip_id, cx);
                                })),
                        )
                }))
                .into_any_element(),
        )
    }

    fn model_pill_label(&self) -> (String, Option<&'static str>) {
        let agent = self.current_agent();
        let model_id = self.current_model();
        let model_label = model_id
            .as_deref()
            .and_then(|id| {
                self.models_for_agent(&agent)
                    .into_iter()
                    .find(|m| m.id == id)
                    .map(|m| m.label)
            })
            .or(model_id)
            .unwrap_or_else(|| "Choose model".to_string());

        let effort = if let Some(d) = &self.draft {
            d.reasoning_effort.as_deref()
        } else {
            self.snapshot.active_conversation.as_ref().and_then(|c| {
                c.pending_settings
                    .as_ref()
                    .and_then(|p| p.reasoning_effort.as_deref())
                    .or(c.reasoning_effort.as_deref())
            })
        };
        let label = match effort {
            Some(e) if !e.is_empty() && e != "default" => {
                format!("{model_label} · {}", effort_label(e))
            }
            _ => model_label,
        };

        let pending_badge = if self.draft.is_none() {
            self.snapshot.active_conversation.as_ref().and_then(|c| {
                if c.pending_settings.is_some() {
                    Some(if c.settings_error.is_some() {
                        "Retry"
                    } else {
                        "Next turn"
                    })
                } else {
                    None
                }
            })
        } else {
            None
        };
        (label, pending_badge)
    }
}

impl Render for ComposerView {
    fn render(&mut self, _window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let palette = HubPalette::current(cx);
        let agent = self.current_agent();
        let model = self.current_model();
        let (model_label, pending_badge) = self.model_pill_label();

        let conv = self.snapshot.active_conversation.as_ref();
        let running = conv.is_some_and(|c| matches!(c.status.as_str(), "running" | "queued" | "waiting"));
        let terminal_live = conv.is_some_and(|c| c.terminal_live);
        let can_send = self.can_send_message(cx);

        let entity_for_paste = cx.entity().clone();

        v_flex()
            .w_full()
            .when_some(self.render_draft_card(&palette, cx), |this, card| this.child(card))
            .when_some(self.render_slash_menu(&palette, cx), |this, menu| this.child(menu))
            .when_some(self.render_attachments_bar(&palette, cx), |this, bar| {
                this.child(bar)
            })
            .child(
                // polish.css composer: floating card with a soft shadow.
                v_flex()
                    .w_full()
                    .px(px(12.))
                    .pt(px(12.))
                    .pb(px(10.))
                    .rounded(px(22.))
                    .bg(palette.input)
                    .border_1()
                    .border_color(palette.line)
                    .shadow_md()
                    .gap(px(6.))
                    .child(
                        Textarea::new(&self.input_state)
                            .appearance(false)
                            .bordered(false)
                            .on_paste(move |item, window, cx| {
                                let has_image = item
                                    .entries()
                                    .iter()
                                    .any(|e| matches!(e, gpui::ClipboardEntry::Image(_)));
                                if has_image {
                                    entity_for_paste.update(cx, |view, cx| {
                                        view.paste_image_from_clipboard(window, cx);
                                    });
                                    true
                                } else {
                                    false
                                }
                            }),
                    )
                    .child(
                        h_flex()
                            .items_center()
                            .justify_between()
                            .gap(px(8.))
                            .child(
                                h_flex()
                                    .items_center()
                                    .gap(px(6.))
                                    .child(
                                        Button::new("composer-attach-btn")
                                            .ghost()
                                            .small()
                                            .icon(Icon::default().data(PAPERCLIP_SVG))
                                            .tooltip("Attach image")
                                            .on_click(cx.listener(|this, _, window, cx| {
                                                this.attach_images_from_picker(window, cx);
                                            })),
                                    )
                                    .child(
                                        h_flex()
                                            .id("composer-model-pill")
                                            .cursor_pointer()
                                            .items_center()
                                            .gap(px(6.))
                                            .px(px(10.))
                                            .py(px(4.))
                                            .rounded_full()
                                            .bg(palette.raised)
                                            .border_1()
                                            .border_color(palette.line)
                                            .hover(|s| s.bg(palette.hover))
                                            .on_click(cx.listener(|_, _, _, cx| {
                                                cx.emit(ComposerEvent::Command(
                                                    ChatCommand::OpenModelPicker,
                                                ));
                                            }))
                                            .child(
                                                Icon::default()
                                                    .data(agent_icon_svg(&agent))
                                                    .size(px(14.))
                                                    .text_color(palette.ink),
                                            )
                                            .child(
                                                div()
                                                    .text_xs()
                                                    .font_medium()
                                                    .text_color(palette.ink)
                                                    .max_w(px(210.))
                                                    .truncate()
                                                    .child(model_label),
                                            )
                                            .when_some(pending_badge, |pill, badge| {
                                                pill.child(
                                                    div()
                                                        .px(px(5.))
                                                        .py(px(1.))
                                                        .rounded_full()
                                                        .bg(palette.warning_soft)
                                                        .text_xs()
                                                        .text_color(palette.yellow)
                                                        .child(badge),
                                                )
                                            }),
                                    )
                                    .child({
                                        let entity = cx.entity().clone();
                                        render_usage_donut(
                                            self.snapshot.usage.as_ref(),
                                            &agent,
                                            model.as_deref(),
                                            &palette,
                                            move |_, cx| {
                                                entity.update(cx, |_, cx| {
                                                    cx.emit(ComposerEvent::ToggleUsagePopover);
                                                });
                                            },
                                        )
                                    }),
                            )
                            .child(
                                h_flex()
                                    .items_center()
                                    .gap(px(6.))
                                    .when(self.recording, |row| {
                                        row.child(
                                            h_flex()
                                                .items_center()
                                                .gap(px(2.))
                                                .h(px(18.))
                                                .px(px(6.))
                                                .rounded_full()
                                                .bg(palette.danger_soft)
                                                .children(self.rms_bars.iter().map(|&amp| {
                                                    let bar_h = (amp * 14.0).clamp(3.0, 14.0);
                                                    div()
                                                        .w(px(2.5))
                                                        .h(px(bar_h))
                                                        .rounded_full()
                                                        .bg(palette.red)
                                                })),
                                        )
                                    })
                                    .child(
                                        Button::new("composer-mic-btn")
                                            .with_variant(if self.recording {
                                                gpui_component::button::ButtonVariant::Danger
                                            } else {
                                                gpui_component::button::ButtonVariant::Ghost
                                            })
                                            .small()
                                            .loading(self.transcribing)
                                            .icon(IconName::Mic)
                                            .tooltip(if self.recording {
                                                "Stop recording"
                                            } else if self.transcribing {
                                                "Transcribing voice with Groq…"
                                            } else {
                                                "Voice input (Ctrl+Shift+M)"
                                            })
                                            .on_click(cx.listener(|this, _, window, cx| {
                                                this.toggle_voice_recording(window, cx);
                                            })),
                                    )
                                    .when(running && !terminal_live && self.draft.is_none(), |row| {
                                        row.child(
                                            Button::new("composer-stop-btn")
                                                .outline()
                                                .small()
                                                .disabled(self.sending)
                                                .icon(IconName::Square)
                                                .tooltip("Stop current turn")
                                                .on_click(cx.listener(|this, _, _, cx| {
                                                    this.stop_active_turn(cx);
                                                })),
                                        )
                                    })
                                    .child(
                                        Button::new("composer-send-btn")
                                            .primary()
                                            .small()
                                            .rounded(gpui_component::button::ButtonRounded::Size(
                                                px(11.),
                                            ))
                                            .loading(self.sending)
                                            .disabled(!can_send)
                                            .icon(IconName::ArrowUp)
                                            .tooltip(if self.draft.is_some() {
                                                "Start conversation"
                                            } else {
                                                "Send message"
                                            })
                                            .on_click(cx.listener(|this, _, window, cx| {
                                                this.submit(window, cx);
                                            })),
                                    ),
                            ),
                    ),
            )
    }
}
