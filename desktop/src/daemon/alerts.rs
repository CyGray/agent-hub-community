use crate::api::types::Conversation;
use crate::daemon::inbox::{is_archived, is_subagent};
use sha2::{Digest, Sha256};
use std::collections::{HashSet, VecDeque};

const MAX_SEEN: usize = 4096;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AlertKind {
    Question,
    Approval,
    Failure,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AlertEvent {
    pub key: String,
    pub task_id: String,
    pub kind: AlertKind,
    pub title: String,
    pub body: String,
}

#[derive(Debug)]
pub struct AlertTracker {
    baseline_pending: bool,
    seen_order: VecDeque<String>,
    seen_set: HashSet<String>,
}

impl Default for AlertTracker {
    fn default() -> Self {
        Self::new()
    }
}

impl AlertTracker {
    pub fn new() -> Self {
        Self {
            baseline_pending: true,
            seen_order: VecDeque::new(),
            seen_set: HashSet::new(),
        }
    }

    pub fn observe(
        &mut self,
        conversations: &[Conversation],
        focused_task_id: Option<&str>,
    ) -> Vec<AlertEvent> {
        let candidate_events: Vec<AlertEvent> = conversations
            .iter()
            .filter_map(build_alert_candidate)
            .collect();

        if self.baseline_pending {
            for ev in candidate_events {
                self.remember(ev.key);
            }
            self.baseline_pending = false;
            return Vec::new();
        }

        let mut emitted = Vec::new();
        for ev in candidate_events {
            if !self.remember(ev.key.clone()) {
                continue;
            }
            if focused_task_id == Some(ev.task_id.as_str()) {
                continue;
            }
            emitted.push(ev);
        }
        emitted
    }

    fn remember(&mut self, key: String) -> bool {
        if self.seen_set.contains(&key) {
            return false;
        }
        while self.seen_order.len() >= MAX_SEEN {
            if let Some(oldest) = self.seen_order.pop_front() {
                self.seen_set.remove(&oldest);
            }
        }
        self.seen_set.insert(key.clone());
        self.seen_order.push_back(key);
        true
    }
}

fn sha256_hex(input: &str) -> String {
    let mut hasher = Sha256::new();
    hasher.update(input.as_bytes());
    hex::encode(hasher.finalize())
}

fn valid_task_id(id: &str) -> bool {
    !id.is_empty() && id.len() <= 160 && !id.chars().any(|c| (c as u32) < 32)
}

fn build_alert_candidate(task: &Conversation) -> Option<AlertEvent> {
    if !valid_task_id(&task.id) || is_archived(task) || is_subagent(task) {
        return None;
    }

    if let Some(prompt) = &task.pending_prompt {
        if matches!(prompt.kind.as_str(), "question" | "permission") {
            let kind = if prompt.kind == "permission" {
                AlertKind::Approval
            } else {
                AlertKind::Question
            };
            let kind_str = match kind {
                AlertKind::Approval => "approval",
                AlertKind::Question => "question",
                AlertKind::Failure => "failure",
            };
            let sig = [!prompt.id.is_empty(), true]
                .into_iter()
                .next()
                .and_then(|_| {
                    if !prompt.id.is_empty() {
                        Some(prompt.id.as_str())
                    } else {
                        prompt
                            .created_at
                            .as_deref()
                            .filter(|s| !s.is_empty())
                            .or_else(|| prompt.updated_at.as_deref().filter(|s| !s.is_empty()))
                    }
                })
                .unwrap_or("active");
            let key = sha256_hex(&format!("{}:{}:{}", task.id, kind_str, sig));
            let title = match kind {
                AlertKind::Approval => "Agent Hub: approval needed",
                AlertKind::Question => "Agent Hub: question waiting",
                AlertKind::Failure => "Agent Hub: task failed",
            };
            return Some(AlertEvent {
                key,
                task_id: task.id.clone(),
                kind,
                title: title.to_string(),
                body: "An agent is waiting for your input.".to_string(),
            });
        }
    }

    if let Some(reason) = &task.attention_reason {
        if matches!(reason.kind.as_str(), "question" | "approval") {
            let kind = if reason.kind == "approval" {
                AlertKind::Approval
            } else {
                AlertKind::Question
            };
            let sig_part = task
                .updated_at
                .as_deref()
                .filter(|s| !s.is_empty())
                .unwrap_or(reason.text.as_str());
            let key = sha256_hex(&format!("{}:{}:{}", task.id, reason.kind, sig_part));
            let title = if kind == AlertKind::Approval {
                "Agent Hub: approval needed"
            } else {
                "Agent Hub: question waiting"
            };
            return Some(AlertEvent {
                key,
                task_id: task.id.clone(),
                kind,
                title: title.to_string(),
                body: "An agent is waiting for your input.".to_string(),
            });
        }
    }

    let failed = task.status == "failed"
        || task.activity_status.as_deref() == Some("blocked")
        || task
            .attention_reason
            .as_ref()
            .is_some_and(|r| r.kind == "error");

    if !failed {
        return None;
    }

    let fingerprint: String = task
        .error_signature
        .as_deref()
        .filter(|s| !s.is_empty())
        .or_else(|| task.updated_at.as_deref().filter(|s| !s.is_empty()))
        .unwrap_or("failed")
        .chars()
        .take(160)
        .collect();
    let key = sha256_hex(&format!("{}:failure:{}", task.id, fingerprint));
    Some(AlertEvent {
        key,
        task_id: task.id.clone(),
        kind: AlertKind::Failure,
        title: "Agent Hub: task failed".to_string(),
        body: "An agent task failed. Open Agent Hub to review it.".to_string(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::api::types::PendingPrompt;

    fn conv(id: &str) -> Conversation {
        Conversation {
            id: id.to_string(),
            title: format!("Task {id}"),
            status: "finished".to_string(),
            updated_at: Some("2026-11-20T01:00:00Z".to_string()),
            ..Default::default()
        }
    }

    #[test]
    fn baseline_seeding_suppresses_initial_alerts_and_emits_only_new_transitions() {
        let mut tracker = AlertTracker::new();

        let mut existing = conv("t1");
        existing.status = "failed".to_string();
        let initial = tracker.observe(&[existing.clone()], None);
        assert!(initial.is_empty(), "baseline must not emit");

        // Repeating the same state does not emit.
        let repeat = tracker.observe(&[existing], None);
        assert!(repeat.is_empty());

        // New question on t2 emits.
        let mut q = conv("t2");
        q.pending_prompt = Some(PendingPrompt {
            id: "prompt-1".to_string(),
            kind: "question".to_string(),
            ..Default::default()
        });
        let alerts = tracker.observe(&[q.clone()], None);
        assert_eq!(alerts.len(), 1);
        assert_eq!(alerts[0].task_id, "t2");
        assert_eq!(alerts[0].kind, AlertKind::Question);

        // Same prompt is deduplicated.
        assert!(tracker.observe(&[q], None).is_empty());
    }

    #[test]
    fn suppresses_alert_when_window_is_focused_on_same_task_and_skips_subagents() {
        let mut tracker = AlertTracker::new();
        assert!(tracker.observe(&[], None).is_empty());

        let mut sub = conv("sub-1");
        sub.spawn_role = Some("subagent".to_string());
        sub.status = "failed".to_string();

        let mut focused = conv("t-focus");
        focused.pending_prompt = Some(PendingPrompt {
            id: "p-focus".to_string(),
            kind: "permission".to_string(),
            ..Default::default()
        });

        let mut unfocused = conv("t-other");
        unfocused.pending_prompt = Some(PendingPrompt {
            id: "p-other".to_string(),
            kind: "permission".to_string(),
            ..Default::default()
        });

        let emitted = tracker.observe(&[sub, focused.clone(), unfocused], Some("t-focus"));
        assert_eq!(emitted.len(), 1);
        assert_eq!(emitted[0].task_id, "t-other");
        assert_eq!(emitted[0].kind, AlertKind::Approval);

        // Unfocusing later does not re-emit the prompt the user already saw while focused.
        let later = tracker.observe(&[focused], None);
        assert!(later.is_empty());
    }
}
