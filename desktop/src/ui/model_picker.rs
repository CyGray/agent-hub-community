//! Model, thinking effort, and speed picker modal (`open_model_picker_dialog`).

#![cfg(windows)]

use crate::api::types::ModelOption;
use crate::daemon::{DaemonHandle, DaemonSnapshot};
use crate::ui::shared::{DraftState, agent_display_name};
use crate::ui::theme::gpui_theme::HubPalette;
use gpui::{
    App, AppContext as _, Context, Entity, InteractiveElement as _, IntoElement,
    ParentElement as _, Render, SharedString, StatefulInteractiveElement as _, Styled as _,
    Subscription, Window, div, prelude::FluentBuilder as _, px,
};
use gpui_component::button::{Button, ButtonVariants as _};
use gpui_component::dialog::DialogFooter;
use gpui_component::input::{Input, InputEvent, InputState};
use gpui_component::scroll::ScrollableElement as _;
use gpui_component::slider::{Slider, SliderEvent, SliderState, SliderValue};
use gpui_component::{Disableable as _, Icon, IconName, Sizable as _, StyledExt as _, WindowExt as _, h_flex, v_flex};
use std::collections::HashSet;
use std::rc::Rc;

pub fn effort_label(level: &str) -> &'static str {
    match level {
        "default" => "Default",
        "off" => "Off",
        "none" => "None",
        "minimal" => "Minimal",
        "low" => "Low",
        "medium" => "Medium",
        "high" => "High",
        "xhigh" => "Extra high",
        "max" => "Max",
        "ultra" => "Ultra",
        _ => "Default",
    }
}

const CANONICAL_EFFORTS: &[&str] = &[
    "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra",
];

pub fn default_models_for_agent(agent: &str) -> Vec<ModelOption> {
    let codex_efforts = || {
        vec![
            "low".into(),
            "medium".into(),
            "high".into(),
            "xhigh".into(),
            "max".into(),
            "ultra".into(),
        ]
    };
    let claude_efforts = || {
        vec![
            "low".into(),
            "medium".into(),
            "high".into(),
            "xhigh".into(),
            "max".into(),
        ]
    };
    let cmd_efforts = || vec!["low".into(), "medium".into(), "high".into()];
    match agent {
        "codex" => vec![
            ModelOption {
                id: "gpt-6.1-sol".into(),
                label: "GPT-6.1 Sol (Recommended)".into(),
                reasoning_efforts: codex_efforts(),
                ..Default::default()
            },
            ModelOption {
                id: "gpt-6-astra".into(),
                label: "GPT-6 Astra".into(),
                reasoning_efforts: codex_efforts(),
                ..Default::default()
            },
            ModelOption {
                id: "gpt-6-sol".into(),
                label: "GPT-6 Sol".into(),
                reasoning_efforts: codex_efforts(),
                ..Default::default()
            },
            ModelOption {
                id: "gpt-6-luna".into(),
                label: "GPT-6 Luna".into(),
                reasoning_efforts: codex_efforts(),
                ..Default::default()
            },
            ModelOption {
                id: "gpt-5.6-sol".into(),
                label: "GPT-5.6 Sol".into(),
                reasoning_efforts: codex_efforts(),
                ..Default::default()
            },
            ModelOption {
                id: "gpt-5.6-terra".into(),
                label: "GPT-5.6 Terra".into(),
                reasoning_efforts: codex_efforts(),
                ..Default::default()
            },
            ModelOption {
                id: "gpt-5.6-luna".into(),
                label: "GPT-5.6 Luna".into(),
                reasoning_efforts: codex_efforts(),
                ..Default::default()
            },
        ],
        "agy" => vec![
            ModelOption {
                id: "gemini-3.8-flash-high".into(),
                label: "Gemini 3.8 Flash (High)".into(),
                ..Default::default()
            },
            ModelOption {
                id: "gemini-3.7-flash-high".into(),
                label: "Gemini 3.7 Flash (High)".into(),
                ..Default::default()
            },
            ModelOption {
                id: "claude-sonnet-4-6".into(),
                label: "Claude Sonnet 4.6 (Thinking)".into(),
                ..Default::default()
            },
            ModelOption {
                id: "claude-opus-4-6-thinking".into(),
                label: "Claude Opus 4.6 (Thinking)".into(),
                ..Default::default()
            },
            ModelOption {
                id: "gpt-oss-120b-medium".into(),
                label: "GPT-OSS 120B (Medium)".into(),
                ..Default::default()
            },
        ],
        "cmd" | "cmdc" => vec![
            ModelOption {
                id: "claude-sonnet-5-5".into(),
                label: "Claude Sonnet 5.5 (Recommended)".into(),
                reasoning_efforts: cmd_efforts(),
                ..Default::default()
            },
            ModelOption {
                id: "claude-sonnet-5".into(),
                label: "Claude Sonnet 5".into(),
                reasoning_efforts: cmd_efforts(),
                ..Default::default()
            },
            ModelOption {
                id: "claude-sonnet-4-6".into(),
                label: "Claude Sonnet 4.6".into(),
                reasoning_efforts: cmd_efforts(),
                ..Default::default()
            },
            ModelOption {
                id: "claude-opus-5-5".into(),
                label: "Claude Opus 5.5".into(),
                reasoning_efforts: cmd_efforts(),
                ..Default::default()
            },
            ModelOption {
                id: "claude-haiku-4-5".into(),
                label: "Claude Haiku 4.5".into(),
                reasoning_efforts: cmd_efforts(),
                ..Default::default()
            },
            ModelOption {
                id: "gpt-6-astra".into(),
                label: "GPT-6 Astra".into(),
                reasoning_efforts: cmd_efforts(),
                ..Default::default()
            },
            ModelOption {
                id: "gpt-6.1-sol".into(),
                label: "GPT-6.1 Sol".into(),
                reasoning_efforts: cmd_efforts(),
                ..Default::default()
            },
        ],
        "claude" => vec![
            ModelOption {
                id: "opus".into(),
                label: "Opus (Latest)".into(),
                reasoning_efforts: claude_efforts(),
                ..Default::default()
            },
            ModelOption {
                id: "sonnet".into(),
                label: "Sonnet (Latest)".into(),
                reasoning_efforts: claude_efforts(),
                ..Default::default()
            },
            ModelOption {
                id: "haiku".into(),
                label: "Haiku (Latest)".into(),
                reasoning_efforts: claude_efforts(),
                ..Default::default()
            },
            ModelOption {
                id: "fable".into(),
                label: "Fable (Latest)".into(),
                reasoning_efforts: claude_efforts(),
                ..Default::default()
            },
        ],
        _ => Vec::new(),
    }
}

fn strip_family_suffix(label: &str) -> String {
    for suffix in [" (Low)", " (Medium)", " (High)", " (low)", " (medium)", " (high)"] {
        if let Some(prefix) = label.strip_suffix(suffix) {
            return prefix.to_string();
        }
    }
    label.to_string()
}

pub struct ModelPickerModal {
    daemon: DaemonHandle,
    snapshot: DaemonSnapshot,
    draft: Option<DraftState>,
    conversation_id: Option<String>,
    agent: String,
    archived: bool,
    busy: bool,
    terminal_live: bool,
    initial_model: Option<String>,
    initial_effort: Option<String>,
    initial_tier: Option<String>,
    selected_model: Option<String>,
    selected_effort: Option<String>,
    selected_tier: Option<String>,
    search_input: Entity<InputState>,
    effort_slider: Entity<SliderState>,
    slider_max: f32,
    loading_models: bool,
    saving: bool,
    error: Option<String>,
    on_draft_update: Rc<dyn Fn(DraftState, &mut Window, &mut App)>,
    on_toast: Rc<dyn Fn(String, &mut Window, &mut App)>,
    _subscriptions: Vec<Subscription>,
}

impl ModelPickerModal {
    pub fn new(
        daemon: DaemonHandle,
        snapshot: DaemonSnapshot,
        draft: Option<DraftState>,
        on_draft_update: Rc<dyn Fn(DraftState, &mut Window, &mut App)>,
        on_toast: Rc<dyn Fn(String, &mut Window, &mut App)>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> Self {
        let (agent, archived, busy, terminal_live, conv_id, model, effort, tier, settings_err) =
            if let Some(d) = &draft {
                (
                    d.agent.clone(),
                    false,
                    false,
                    false,
                    None,
                    d.model.clone(),
                    d.reasoning_effort.clone(),
                    d.service_tier.clone(),
                    None,
                )
            } else if let Some(conv) = &snapshot.active_conversation {
                let pending = conv.pending_settings.as_ref();
                let m = pending
                    .and_then(|p| p.model.clone())
                    .or_else(|| conv.model.clone())
                    .or_else(|| {
                        conv.last_turn_settings
                            .as_ref()
                            .and_then(|l| l.model.clone())
                    });
                let e = pending
                    .and_then(|p| p.reasoning_effort.clone())
                    .or_else(|| conv.reasoning_effort.clone());
                let t = pending
                    .and_then(|p| p.service_tier.clone())
                    .or_else(|| conv.service_tier.clone());
                let is_archived = conv.archived_at.is_some() || conv.status == "archived";
                let is_busy = matches!(conv.status.as_str(), "running" | "queued" | "waiting")
                    || matches!(
                        conv.activity_status.as_deref(),
                        Some("working") | Some("pending")
                    );
                (
                    conv.agent.clone(),
                    is_archived,
                    is_busy,
                    conv.terminal_live,
                    Some(conv.id.clone()),
                    m,
                    e,
                    t,
                    conv.settings_error.clone(),
                )
            } else {
                (
                    "codex".to_string(),
                    false,
                    false,
                    false,
                    None,
                    None,
                    None,
                    None,
                    None,
                )
            };

        let search_input = cx.new(|cx| InputState::new(window, cx).placeholder("Filter models…"));
        let effort_slider = cx.new(|_| SliderState::new().min(0.0).max(1.0).step(1.0).default_value(0.0));

        let mut modal = Self {
            daemon,
            snapshot,
            draft,
            conversation_id: conv_id,
            agent,
            archived,
            busy,
            terminal_live,
            initial_model: model.clone(),
            initial_effort: effort.clone(),
            initial_tier: tier.clone(),
            selected_model: model,
            selected_effort: effort,
            selected_tier: tier,
            search_input: search_input.clone(),
            effort_slider: effort_slider.clone(),
            slider_max: 1.0,
            loading_models: false,
            saving: false,
            error: settings_err,
            on_draft_update,
            on_toast,
            _subscriptions: Vec::new(),
        };

        modal.sync_slider_to_state(window, cx);

        let s1 = cx.subscribe(&search_input, |_, _, event: &InputEvent, cx| {
            if matches!(event, InputEvent::Change) {
                cx.notify();
            }
        });
        let s2 = cx.subscribe_in(&effort_slider, window, |this, _, event: &SliderEvent, _window, cx| {
            let val = match event {
                SliderEvent::Change(v) | SliderEvent::Release(v) => v,
            };
            let idx = match val {
                SliderValue::Single(x) => x.round().max(0.0) as usize,
                SliderValue::Range(_, x) => x.round().max(0.0) as usize,
            };
            let levels = this.efforts_for_selected();
            if let Some(level) = levels.get(idx).cloned() {
                this.apply_effort_value(&level, cx);
            }
        });
        modal._subscriptions.push(s1);
        modal._subscriptions.push(s2);

        if modal.snapshot.models.for_agent(&modal.agent).is_empty() {
            modal.reload_models(window, cx);
        }

        modal
    }

    fn available_models(&self) -> Vec<ModelOption> {
        let catalog = self.snapshot.models.for_agent(&self.agent);
        let mut options = if catalog.is_empty() {
            default_models_for_agent(&self.agent)
        } else {
            catalog.to_vec()
        };
        if let Some(current) = &self.selected_model {
            let exists = options.iter().any(|m| {
                &m.id == current || m.effort_models.values().any(|v| v == current)
            });
            if !exists {
                options.insert(
                    0,
                    ModelOption {
                        id: current.clone(),
                        label: current.clone(),
                        ..Default::default()
                    },
                );
            }
        }
        let mut seen_families = HashSet::new();
        options
            .into_iter()
            .filter(|m| match &m.family {
                Some(fam) if !fam.is_empty() => seen_families.insert(fam.clone()),
                _ => true,
            })
            .collect()
    }

    fn selected_catalog_model(&self) -> Option<ModelOption> {
        let selected = self.selected_model.as_deref()?;
        let catalog = self.snapshot.models.for_agent(&self.agent);
        let list = if catalog.is_empty() {
            default_models_for_agent(&self.agent)
        } else {
            catalog.to_vec()
        };
        list.into_iter()
            .find(|m| m.id == selected || m.effort_models.values().any(|v| v == selected))
    }

    fn efforts_for_selected(&self) -> Vec<String> {
        if let Some(model) = self.selected_catalog_model() {
            if !model.effort_models.is_empty() {
                if !model.reasoning_efforts.is_empty() {
                    return model.reasoning_efforts;
                }
                let mut levels: Vec<String> = CANONICAL_EFFORTS
                    .iter()
                    .filter(|lvl| model.effort_models.contains_key(**lvl))
                    .map(|lvl| (*lvl).to_string())
                    .collect();
                if levels.is_empty() {
                    levels = model.effort_models.keys().cloned().collect();
                }
                return levels;
            }
            let mut levels = vec!["default".to_string()];
            levels.extend(model.reasoning_efforts);
            return levels;
        }
        if self.agent == "agy" {
            return vec!["default".into()];
        }
        let catalog = self.snapshot.models.for_agent(&self.agent);
        let list = if catalog.is_empty() {
            default_models_for_agent(&self.agent)
        } else {
            catalog.to_vec()
        };
        let available: HashSet<&str> = list
            .iter()
            .flat_map(|m| m.reasoning_efforts.iter().map(String::as_str))
            .collect();
        let mut levels = vec!["default".to_string()];
        for lvl in CANONICAL_EFFORTS {
            if available.contains(lvl) {
                levels.push((*lvl).to_string());
            }
        }
        if levels.len() == 1 {
            match self.agent.as_str() {
                "codex" => levels.extend(
                    ["low", "medium", "high", "xhigh", "max", "ultra"]
                        .into_iter()
                        .map(str::to_string),
                ),
                "claude" => levels.extend(
                    ["low", "medium", "high", "xhigh", "max"]
                        .into_iter()
                        .map(str::to_string),
                ),
                _ => {}
            }
        }
        levels
    }

    fn current_effort(&self) -> String {
        if let Some(model) = self.selected_catalog_model() {
            if !model.effort_models.is_empty() {
                if let Some(sel) = &self.selected_model {
                    if let Some((k, _)) = model.effort_models.iter().find(|(_, v)| *v == sel) {
                        return k.clone();
                    }
                }
                return "default".to_string();
            }
        }
        self.selected_effort
            .clone()
            .unwrap_or_else(|| "default".to_string())
    }

    fn sync_slider_to_state(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let levels = self.efforts_for_selected();
        let current = self.current_effort();
        let idx = levels.iter().position(|l| l == &current).unwrap_or(0) as f32;
        let max_idx = (levels.len().saturating_sub(1)).max(1) as f32;
        let max_changed = (self.slider_max - max_idx).abs() > 0.01;
        self.slider_max = max_idx;
        self.effort_slider.update(cx, |slider, cx| {
            if max_changed {
                *slider = SliderState::new()
                    .min(0.0)
                    .max(max_idx)
                    .step(1.0)
                    .default_value(idx);
                slider.set_value(idx, window, cx);
            } else if (slider.value().end() - idx).abs() > 0.01 {
                slider.set_value(idx, window, cx);
            }
        });
    }

    fn select_model(&mut self, model_id: Option<String>, window: &mut Window, cx: &mut Context<Self>) {
        if self.saving || self.archived {
            return;
        }
        let prev_effort = self.current_effort();
        match model_id {
            Some(id) => {
                let catalog = self.snapshot.models.for_agent(&self.agent);
                let list = if catalog.is_empty() {
                    default_models_for_agent(&self.agent)
                } else {
                    catalog.to_vec()
                };
                if let Some(target) = list.into_iter().find(|m| m.id == id) {
                    if !target.effort_models.is_empty() {
                        let already_in_family = self
                            .selected_model
                            .as_deref()
                            .is_some_and(|sel| target.effort_models.values().any(|v| v == sel));
                        if !already_in_family {
                            let resolved = target
                                .effort_models
                                .get(&prev_effort)
                                .cloned()
                                .unwrap_or(id);
                            self.selected_model = Some(resolved);
                        }
                        self.selected_effort = None;
                        self.sync_slider_to_state(window, cx);
                        cx.notify();
                        return;
                    }
                }
                self.selected_model = Some(id);
            }
            None => {
                self.selected_model = None;
            }
        }
        let levels = self.efforts_for_selected();
        let cur = self.current_effort();
        if !levels.contains(&cur) {
            self.selected_effort = None;
        }
        self.sync_slider_to_state(window, cx);
        cx.notify();
    }

    fn apply_effort_value(&mut self, level: &str, cx: &mut Context<Self>) -> bool {
        if self.saving || self.archived {
            return false;
        }
        if let Some(model) = self.selected_catalog_model() {
            if !model.effort_models.is_empty() {
                if let Some(mapped) = model.effort_models.get(level) {
                    self.selected_model = Some(mapped.clone());
                }
                self.selected_effort = None;
                cx.notify();
                return true;
            }
        }
        self.selected_effort = if level == "default" {
            None
        } else {
            Some(level.to_string())
        };
        cx.notify();
        true
    }

    fn set_effort(&mut self, level: &str, window: &mut Window, cx: &mut Context<Self>) {
        if self.apply_effort_value(level, cx) {
            self.sync_slider_to_state(window, cx);
        }
    }

    fn set_speed_tier(&mut self, tier: Option<String>, cx: &mut Context<Self>) {
        if self.saving || self.archived {
            return;
        }
        self.selected_tier = tier;
        cx.notify();
    }

    fn reload_models(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if self.loading_models {
            return;
        }
        self.loading_models = true;
        self.error = None;
        cx.notify();

        let daemon = self.daemon.clone();
        cx.spawn_in(window, async move |this, cx| {
            let rx = crate::ui::spawn_daemon(&daemon, {
                let d = daemon.clone();
                async move { d.refresh_models().await }
            });
            if let Ok(result) = rx.await {
                let _ = cx.update(|window, cx| {
                    let _ = this.update(cx, |modal, cx| {
                        modal.loading_models = false;
                        match result {
                            Ok(catalog) => {
                                modal.snapshot.models = catalog;
                                modal.error = None;
                                modal.sync_slider_to_state(window, cx);
                            }
                            Err(err) => {
                                modal.error = Some(err.to_string());
                            }
                        }
                        cx.notify();
                    });
                });
            }
        })
        .detach();
    }

    pub fn can_confirm(&self) -> bool {
        !self.saving
            && !self.archived
            && !self.loading_models
            && (self.draft.is_some() || self.selected_model.is_some())
    }

    pub fn is_saving(&self) -> bool {
        self.saving
    }

    pub fn confirm(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if !self.can_confirm() {
            return;
        }

        if let Some(mut draft) = self.draft.clone() {
            draft.model = self.selected_model.clone();
            draft.reasoning_effort = self.selected_effort.clone();
            draft.service_tier = self.selected_tier.clone();
            (self.on_draft_update)(draft, window, cx);
            window.close_dialog(cx);
            (self.on_toast)("Draft settings updated".to_string(), window, cx);
            return;
        }

        let Some(conv_id) = self.conversation_id.clone() else {
            window.close_dialog(cx);
            return;
        };

        let model_changed = self.selected_model != self.initial_model;
        let effort_changed = self.selected_effort != self.initial_effort;
        let tier_changed = self.agent == "codex" && self.selected_tier != self.initial_tier;
        if !model_changed && !effort_changed && !tier_changed {
            window.close_dialog(cx);
            return;
        }

        let next_model = self.selected_model.clone();
        let next_effort = self.selected_effort.clone();
        let next_tier = if self.agent == "codex" {
            self.selected_tier.clone()
        } else {
            None
        };

        self.saving = true;
        self.error = None;
        cx.notify();

        let daemon = self.daemon.clone();
        let on_toast = self.on_toast.clone();
        cx.spawn_in(window, async move |this, cx| {
            let rx = crate::ui::spawn_daemon(&daemon, {
                let d = daemon.clone();
                async move {
                    let updated = d
                        .update_settings(
                            &conv_id,
                            next_model.as_deref(),
                            next_effort.as_deref(),
                            next_tier.as_deref(),
                        )
                        .await
                        .map_err(|e| e.to_string())?;
                    Ok::<Option<crate::api::types::Conversation>, String>(Some(updated))
                }
            });

            if let Ok(result) = rx.await {
                let _ = cx.update(|window, cx| {
                    match result {
                        Ok(updated) => {
                            let err_msg = updated.as_ref().and_then(|c| c.settings_error.clone());
                            if let Some(err) = err_msg {
                                let _ = this.update(cx, |m, cx| {
                                    m.saving = false;
                                    m.error = Some(err);
                                    cx.notify();
                                });
                            } else {
                                let toast = if updated
                                    .as_ref()
                                    .is_some_and(|c| c.pending_settings.is_some())
                                {
                                    "Saved for next turn".to_string()
                                } else {
                                    "Model settings updated".to_string()
                                };
                                window.close_dialog(cx);
                                on_toast(toast, window, cx);
                            }
                        }
                        Err(err) => {
                            let _ = this.update(cx, |m, cx| {
                                m.saving = false;
                                m.error = Some(err);
                                cx.notify();
                            });
                        }
                    }
                });
            }
        })
        .detach();
    }
}

impl Render for ModelPickerModal {
    fn render(&mut self, _window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let palette = HubPalette::current(cx);
        let query = self.search_input.read(cx).value().to_lowercase();
        let query = query.trim().to_string();

        let models: Vec<ModelOption> = self
            .available_models()
            .into_iter()
            .filter(|m| {
                if query.is_empty() {
                    true
                } else {
                    format!("{} {}", m.id, m.label)
                        .to_lowercase()
                        .contains(&query)
                }
            })
            .collect();

        let levels = self.efforts_for_selected();
        let current_effort = self.current_effort();
        let speed_mode = match self.selected_tier.as_deref() {
            Some("fast") | Some("priority") => "on",
            Some("default") => "off",
            _ => "default",
        };

        let status_text = if self.archived {
            "Restore this conversation to change settings."
        } else if self.saving {
            "Applying settings…"
        } else if self.busy {
            "Current turn continues. Changes apply next turn."
        } else if self.terminal_live {
            "Keeps this conversation. Restarts the agent to apply."
        } else {
            "Applies to your next turn."
        };

        v_flex()
            .w_full()
            .gap(px(12.))
            .child(
                h_flex()
                    .items_center()
                    .justify_between()
                    .child(
                        div()
                            .text_xs()
                            .font_semibold()
                            .text_color(palette.muted)
                            .child(agent_display_name(&self.agent)),
                    )
                    .child(
                        Button::new("model-picker-reload")
                            .ghost()
                            .xsmall()
                            .loading(self.loading_models)
                            .icon(IconName::RefreshCw)
                            .label("Reload")
                            .on_click(cx.listener(|this, _, window, cx| {
                                this.reload_models(window, cx);
                            })),
                    ),
            )
            .child(Input::new(&self.search_input).cleanable(true))
            .child(
                div()
                    .id("model-picker-list")
                    .max_h(px(220.))
                    .overflow_y_scrollbar()
                    .rounded(px(10.))
                    .border_1()
                    .border_color(palette.line)
                    .bg(palette.input)
                    .p(px(4.))
                    .child(if models.is_empty() && !(self.draft.is_some() && (query.is_empty() || "agent default".contains(&query))) {
                        div()
                            .p(px(14.))
                            .text_xs()
                            .text_color(palette.muted)
                            .child(if self.loading_models {
                                "Loading models…"
                            } else if !query.is_empty() {
                                "No matching models."
                            } else {
                                "Models unavailable. Reload to retry."
                            })
                            .into_any_element()
                    } else {
                        let show_agent_default = self.draft.is_some()
                            && (query.is_empty() || "agent default".contains(&query));
                        let default_selected = self.selected_model.is_none();
                        v_flex()
                            .gap(px(2.))
                            .when(show_agent_default, |col| {
                                col.child(
                                    h_flex()
                                        .id("mp-model-agent-default")
                                        .cursor_pointer()
                                        .items_center()
                                        .justify_between()
                                        .px(px(10.))
                                        .py(px(7.))
                                        .rounded(px(8.))
                                        .when(default_selected, |row| row.bg(palette.raised))
                                        .hover(|s| s.bg(palette.hover))
                                        .on_click(cx.listener(|this, _, window, cx| {
                                            this.select_model(None, window, cx);
                                        }))
                                        .child(
                                            v_flex()
                                                .min_w_0()
                                                .child(
                                                    div()
                                                        .text_sm()
                                                        .font_medium()
                                                        .text_color(palette.ink)
                                                        .truncate()
                                                        .child("Agent default"),
                                                )
                                                .child(
                                                    div()
                                                        .text_xs()
                                                        .text_color(palette.muted)
                                                        .truncate()
                                                        .child("Use the agent's configured default model"),
                                                ),
                                        )
                                        .when(default_selected, |row| {
                                            row.child(
                                                Icon::new(IconName::Check)
                                                    .small()
                                                    .text_color(palette.ink),
                                            )
                                        }),
                                )
                            })
                            .children(models.into_iter().map(|model| {
                                let is_selected = self.selected_model.as_deref()
                                    == Some(model.id.as_str())
                                    || model
                                        .effort_models
                                        .values()
                                        .any(|v| self.selected_model.as_deref() == Some(v.as_str()));
                                let display_label = if model.family.is_some() {
                                    strip_family_suffix(&model.label)
                                } else if model.label.is_empty() {
                                    model.id.clone()
                                } else {
                                    model.label.clone()
                                };
                                let subtitle_id = if is_selected && !model.effort_models.is_empty() {
                                    self.selected_model.clone().unwrap_or_else(|| model.id.clone())
                                } else {
                                    model.id.clone()
                                };
                                let model_id = model.id.clone();

                                h_flex()
                                    .id(SharedString::from(format!("mp-model-{}", model.id)))
                                    .cursor_pointer()
                                    .items_center()
                                    .justify_between()
                                    .px(px(10.))
                                    .py(px(7.))
                                    .rounded(px(8.))
                                    .when(is_selected, |row| row.bg(palette.raised))
                                    .hover(|s| s.bg(palette.hover))
                                    .on_click(cx.listener(move |this, _, window, cx| {
                                        this.select_model(Some(model_id.clone()), window, cx);
                                    }))
                                    .child(
                                        v_flex()
                                            .min_w_0()
                                            .child(
                                                div()
                                                    .text_sm()
                                                    .font_medium()
                                                    .text_color(palette.ink)
                                                    .truncate()
                                                    .child(display_label),
                                            )
                                            .child(
                                                div()
                                                    .text_xs()
                                                    .text_color(palette.muted)
                                                    .truncate()
                                                    .child(subtitle_id),
                                            ),
                                    )
                                    .when(is_selected, |row| {
                                        row.child(
                                            Icon::new(IconName::Check)
                                                .small()
                                                .text_color(palette.ink),
                                        )
                                    })
                            }))
                            .into_any_element()
                    }),
            )
            .when(levels.len() >= 2, |this| {
                this.child(
                    v_flex()
                        .gap(px(6.))
                        .child(
                            h_flex()
                                .items_center()
                                .justify_between()
                                .child(
                                    div()
                                        .text_xs()
                                        .font_semibold()
                                        .text_color(palette.muted)
                                        .child("Thinking effort"),
                                )
                                .child(
                                    div()
                                        .text_xs()
                                        .font_semibold()
                                        .text_color(palette.ink)
                                        .child(effort_label(&current_effort)),
                                ),
                        )
                        .child(
                            h_flex()
                                .w_full()
                                .h(px(24.))
                                .items_center()
                                .child(
                                    Slider::new(&self.effort_slider)
                                        .disabled(self.saving || self.archived),
                                ),
                        )
                        .child(
                            h_flex()
                                .flex_wrap()
                                .gap(px(4.))
                                .children(levels.iter().map(|lvl| {
                                    let active = lvl == &current_effort;
                                    let lvl_owned = lvl.clone();
                                    Button::new(SharedString::from(format!("mp-effort-{lvl}")))
                                        .with_variant(if active {
                                            gpui_component::button::ButtonVariant::Primary
                                        } else {
                                            gpui_component::button::ButtonVariant::Ghost
                                        })
                                        .xsmall()
                                        .disabled(self.saving || self.archived)
                                        .label(effort_label(lvl))
                                        .on_click(cx.listener(move |this, _, window, cx| {
                                            this.set_effort(&lvl_owned, window, cx);
                                        }))
                                })),
                        ),
                )
            })
            .when(self.agent == "codex", |this| {
                let segments = [
                    ("default", "Default", None),
                    ("off", "Standard", Some("default".to_string())),
                    ("on", "Fast", Some("fast".to_string())),
                ];
                this.child(
                    v_flex()
                        .gap(px(6.))
                        .child(
                            div()
                                .text_xs()
                                .font_semibold()
                                .text_color(palette.muted)
                                .child("Speed"),
                        )
                        .child(
                            h_flex()
                                .p(px(3.))
                                .gap(px(3.))
                                .rounded(px(10.))
                                .bg(palette.input)
                                .children(segments.into_iter().map(|(key, label, tier)| {
                                    let active = speed_mode == key;
                                    div()
                                        .id(SharedString::from(format!("mp-speed-{key}")))
                                        .cursor_pointer()
                                        .flex_1()
                                        .py(px(6.))
                                        .rounded(px(7.))
                                        .flex()
                                        .items_center()
                                        .justify_center()
                                        .text_xs()
                                        .when(active, |el| {
                                            el.bg(palette.raised)
                                                .font_semibold()
                                                .text_color(palette.ink)
                                        })
                                        .when(!active, |el| el.text_color(palette.muted))
                                        .on_click(cx.listener(move |this, _, _, cx| {
                                            this.set_speed_tier(tier.clone(), cx);
                                        }))
                                        .child(label)
                                })),
                        ),
                )
            })
            .when_some(self.error.as_ref(), |this, err| {
                this.child(
                    div()
                        .text_xs()
                        .text_color(palette.red)
                        .child(err.clone()),
                )
            })
            .child(div().text_xs().text_color(palette.muted).child(status_text))
    }
}

/// Opens the Model/Effort/Speed Picker modal dialog, matching `ui-shell`'s required contract.
pub fn open_model_picker_dialog(
    daemon: DaemonHandle,
    snapshot: DaemonSnapshot,
    draft: Option<DraftState>,
    on_draft_update: impl Fn(DraftState, &mut Window, &mut App) + 'static,
    on_toast: impl Fn(String, &mut Window, &mut App) + 'static,
    window: &mut Window,
    cx: &mut App,
) {
    let on_draft = Rc::new(on_draft_update);
    let on_toast = Rc::new(on_toast);
    let view: Entity<ModelPickerModal> = cx.new(|cx| {
        ModelPickerModal::new(
            daemon,
            snapshot,
            draft,
            on_draft,
            on_toast,
            window,
            cx,
        )
    });

    window.open_dialog(cx, move |dialog, _, cx| {
        let modal = view.read(cx);
        let saving = modal.is_saving();
        let can_confirm = modal.can_confirm();
        let confirm_view = view.clone();

        dialog
            .title("Model & Reasoning")
            .width(px(480.))
            .overlay_closable(!saving)
            .keyboard(!saving)
            .child(view.clone())
            .footer(
                DialogFooter::new()
                    .child(
                        Button::new("mp-cancel")
                            .outline()
                            .disabled(saving)
                            .label("Cancel")
                            .on_click(|_, window, cx| {
                                window.close_dialog(cx);
                            }),
                    )
                    .child(
                        Button::new("mp-confirm")
                            .primary()
                            .loading(saving)
                            .disabled(!can_confirm)
                            .label(if saving { "Applying…" } else { "Confirm" })
                            .on_click(move |_, window, cx| {
                                confirm_view.update(cx, |m, cx| m.confirm(window, cx));
                            }),
                    ),
            )
    });
}
