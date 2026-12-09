use crate::api::types::Conversation;
use crate::config::SortMode;
use chrono::{DateTime, Utc};
use futures_util::StreamExt as _;
use std::collections::{HashMap, HashSet};
use std::future::Future;

/// How many bulk requests run at once. Serial is painfully slow over a relayed link, but
/// dozens at once would hammer the hub for no gain.
pub const BULK_CONCURRENCY: usize = 4;

/// Result of a "mark all …" action: every item is attempted and failures are counted, so one
/// bad conversation never leaves the rest untouched.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct BulkOutcome {
    pub succeeded: usize,
    pub failed: usize,
    pub first_error: Option<String>,
}

impl BulkOutcome {
    /// Toast text, e.g. "Marked 24 results reviewed." or "Marked 20 of 24 results reviewed. 4 failed: boom".
    pub fn summary(&self, past_tense: &str) -> String {
        let total = self.succeeded + self.failed;
        let noun = if total == 1 { "result" } else { "results" };
        if self.failed == 0 {
            return format!("Marked {} {noun} {past_tense}.", self.succeeded);
        }
        let mut text = format!(
            "Marked {} of {total} {noun} {past_tense}. {} failed",
            self.succeeded, self.failed
        );
        if let Some(err) = self.first_error.as_deref().filter(|e| !e.is_empty()) {
            text.push_str(": ");
            text.push_str(err);
        }
        text
    }
}

/// Runs `op` over `items`, at most `limit` at a time, attempting every one.
pub async fn run_bulk<T, F, Fut>(items: Vec<T>, limit: usize, op: F) -> BulkOutcome
where
    F: FnMut(T) -> Fut,
    Fut: Future<Output = Result<(), String>>,
{
    futures_util::stream::iter(items)
        .map(op)
        .buffer_unordered(limit.max(1))
        .fold(BulkOutcome::default(), |mut outcome, result| async move {
            match result {
                Ok(()) => outcome.succeeded += 1,
                Err(err) => {
                    outcome.failed += 1;
                    outcome.first_error.get_or_insert(err);
                }
            }
            outcome
        })
        .await
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ActivityStatus {
    Working,
    Pending,
    Blocked,
    Idle,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ThreadIndicator {
    Working,
    Pending,
    Blocked,
    Done,
    Idle,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum InboxGroup {
    Answer,
    Blocked,
    Review,
    Done,
}

#[derive(Debug, Clone, PartialEq)]
pub struct InboxItem {
    pub conversation: Conversation,
    pub group: InboxGroup,
    pub flag_text: String,
    pub flag_tone: String,
    pub detail: String,
    pub options: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct InboxSummary {
    pub answer: Vec<InboxItem>,
    pub blocked: Vec<InboxItem>,
    pub review: Vec<InboxItem>,
    pub done: Vec<InboxItem>,
    pub actionable_count: usize,
    pub watching_count: usize,
}

#[derive(Debug, Clone, PartialEq)]
pub struct OrderedThread {
    pub conversation: Conversation,
    pub depth: usize,
}

pub fn is_archived(t: &Conversation) -> bool {
    t.archived_at.is_some() || t.status == "archived"
}

pub fn is_subagent(t: &Conversation) -> bool {
    t.spawn_role.as_deref() == Some("subagent")
}

pub fn is_subagent_done(t: &Conversation) -> bool {
    is_subagent(t)
        && (t.agent_done_at.is_some()
            || matches!(t.status.as_str(), "finished" | "failed" | "stopped"))
}

pub fn is_hidden_subagent(t: &Conversation, by_id: &HashMap<&str, &Conversation>) -> bool {
    let mut current = Some(t);
    let mut guard = 0;
    while let Some(node) = current {
        if guard >= 20 {
            break;
        }
        guard += 1;
        if is_subagent_done(node) {
            return true;
        }
        current = node
            .parent_task_id
            .as_deref()
            .and_then(|pid| by_id.get(pid).copied());
    }
    false
}

pub fn activity_of(t: &Conversation) -> ActivityStatus {
    if let Some(status) = t.activity_status.as_deref() {
        match status {
            "working" => return ActivityStatus::Working,
            "pending" => return ActivityStatus::Pending,
            "blocked" => return ActivityStatus::Blocked,
            "idle" => return ActivityStatus::Idle,
            _ => {}
        }
    }
    match t.status.as_str() {
        "running" => ActivityStatus::Working,
        "queued" | "waiting" => ActivityStatus::Pending,
        "failed" | "blocked" => ActivityStatus::Blocked,
        _ => ActivityStatus::Idle,
    }
}

pub fn completion_stamp_for_seen(t: &Conversation) -> String {
    t.agent_done_at
        .as_deref()
        .filter(|s| !s.is_empty())
        .or_else(|| t.updated_at.as_deref().filter(|s| !s.is_empty()))
        .or_else(|| t.finished_at.as_deref().filter(|s| !s.is_empty()))
        .or_else(|| (!t.status.is_empty()).then_some(t.status.as_str()))
        .unwrap_or("")
        .to_string()
}

pub fn is_seen(t: &Conversation, seen_stamps: &HashMap<String, String>) -> bool {
    let stamp = completion_stamp_for_seen(t);
    stamp.is_empty() || seen_stamps.get(&t.id).map(String::as_str) == Some(stamp.as_str())
}

pub fn indicator_of(t: &Conversation, seen_stamps: &HashMap<String, String>) -> ThreadIndicator {
    let status = activity_of(t);
    if status == ActivityStatus::Idle
        && t.agent_done_at.is_some()
        && (!is_seen(t, seen_stamps) || t.review_required)
    {
        return ThreadIndicator::Done;
    }
    match status {
        ActivityStatus::Working => ThreadIndicator::Working,
        ActivityStatus::Pending => ThreadIndicator::Pending,
        ActivityStatus::Blocked => ThreadIndicator::Blocked,
        ActivityStatus::Idle => ThreadIndicator::Idle,
    }
}

pub fn thread_rank(t: &Conversation, seen_stamps: &HashMap<String, String>) -> u8 {
    match indicator_of(t, seen_stamps) {
        ThreadIndicator::Pending => 0,
        ThreadIndicator::Blocked => 1,
        ThreadIndicator::Working => 2,
        ThreadIndicator::Done => 3,
        ThreadIndicator::Idle => 4,
    }
}

pub fn classify(t: &Conversation, seen_stamps: &HashMap<String, String>) -> Option<InboxGroup> {
    if t.id.is_empty() || is_archived(t) || is_subagent(t) {
        return None;
    }
    let reason_type = t.attention_reason.as_ref().map(|r| r.kind.as_str());
    if t.pending_prompt.is_some()
        || matches!(reason_type, Some("question") | Some("approval"))
    {
        return Some(InboxGroup::Answer);
    }
    if activity_of(t) == ActivityStatus::Blocked {
        return Some(InboxGroup::Blocked);
    }
    if t.review_required {
        return Some(InboxGroup::Review);
    }
    if activity_of(t) == ActivityStatus::Idle
        && t.agent_done_at.is_some()
        && !is_seen(t, seen_stamps)
    {
        return Some(InboxGroup::Done);
    }
    None
}

pub fn question_of(t: &Conversation) -> String {
    if let Some(prompt) = &t.pending_prompt {
        if let Some(q) = prompt
            .questions
            .first()
            .map(|q| q.question.trim())
            .filter(|s| !s.is_empty())
        {
            return q.to_string();
        }
        if let Some(s) = prompt
            .summary
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            return s.to_string();
        }
        if let Some(q) = prompt
            .question
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            return q.to_string();
        }
    }
    t.attention_reason
        .as_ref()
        .map(|r| r.text.trim().to_string())
        .unwrap_or_default()
}

pub fn options_of(t: &Conversation) -> Vec<String> {
    if let Some(prompt) = &t.pending_prompt {
        if let Some(first_q) = prompt.questions.first() {
            if !first_q.options.is_empty() {
                return first_q
                    .options
                    .iter()
                    .map(|o| o.label.trim().to_string())
                    .filter(|s| !s.is_empty())
                    .collect();
            }
        }
    }
    t.attention_reason
        .as_ref()
        .map(|r| r.option_labels())
        .unwrap_or_default()
}

pub fn stamp_millis(t: &Conversation) -> i64 {
    let raw = t
        .updated_at
        .as_deref()
        .filter(|s| !s.is_empty())
        .or_else(|| t.finished_at.as_deref().filter(|s| !s.is_empty()))
        .or_else(|| t.created_at.as_deref().filter(|s| !s.is_empty()));
    raw.and_then(|iso| DateTime::parse_from_rfc3339(iso).ok())
        .map(|dt| dt.with_timezone(&Utc).timestamp_millis())
        .unwrap_or(0)
}

fn flag_for(t: &Conversation, group: InboxGroup) -> (&'static str, &'static str) {
    match group {
        InboxGroup::Answer => {
            if t.pending_prompt.as_ref().is_some_and(|p| p.hosted) {
                ("Answer here", "answer")
            } else {
                ("In terminal", "terminal")
            }
        }
        InboxGroup::Blocked => ("Blocked", "blocked"),
        InboxGroup::Review => ("Ready for review", "review"),
        InboxGroup::Done => ("Finished", "done"),
    }
}

pub fn build_inbox(
    conversations: &[Conversation],
    seen_stamps: &HashMap<String, String>,
) -> InboxSummary {
    let mut summary = InboxSummary::default();

    for t in conversations {
        if !is_archived(t) && !is_subagent(t) && activity_of(t) == ActivityStatus::Working {
            summary.watching_count += 1;
        }
        let Some(group) = classify(t, seen_stamps) else {
            continue;
        };
        let (flag_text, flag_tone) = flag_for(t, group);
        let detail = match group {
            InboxGroup::Done | InboxGroup::Review => t
                .summary
                .as_deref()
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .or_else(|| {
                    t.attention_reason
                        .as_ref()
                        .map(|r| r.text.trim())
                        .filter(|s| !s.is_empty())
                })
                .unwrap_or("")
                .to_string(),
            InboxGroup::Answer | InboxGroup::Blocked => question_of(t),
        };
        let options = if group == InboxGroup::Answer {
            options_of(t)
        } else {
            Vec::new()
        };
        let item = InboxItem {
            conversation: t.clone(),
            group,
            flag_text: flag_text.to_string(),
            flag_tone: flag_tone.to_string(),
            detail,
            options,
        };
        match group {
            InboxGroup::Answer => summary.answer.push(item),
            InboxGroup::Blocked => summary.blocked.push(item),
            InboxGroup::Review => summary.review.push(item),
            InboxGroup::Done => summary.done.push(item),
        }
    }

    let cmp_desc = |a: &InboxItem, b: &InboxItem| {
        stamp_millis(&b.conversation).cmp(&stamp_millis(&a.conversation))
    };
    summary.answer.sort_by(cmp_desc);
    summary.blocked.sort_by(cmp_desc);
    summary.review.sort_by(cmp_desc);
    summary.done.sort_by(cmp_desc);
    summary.actionable_count =
        summary.answer.len() + summary.blocked.len() + summary.review.len();
    summary
}

pub fn order_threads(
    threads: &[Conversation],
    sort_mode: SortMode,
    seen_stamps: &HashMap<String, String>,
) -> Vec<OrderedThread> {
    let mut sorted: Vec<Conversation> = threads.to_vec();
    match sort_mode {
        SortMode::Tasks => {
            sorted.sort_by(|a, b| {
                thread_rank(a, seen_stamps)
                    .cmp(&thread_rank(b, seen_stamps))
                    .then_with(|| stamp_millis(b).cmp(&stamp_millis(a)))
            });
        }
        SortMode::Recent => {
            sorted.sort_by(|a, b| stamp_millis(b).cmp(&stamp_millis(a)));
        }
    }

    let present: HashSet<String> = sorted.iter().map(|t| t.id.clone()).collect();
    let is_child = |t: &Conversation| -> bool {
        is_subagent(t)
            && t.parent_task_id
                .as_deref()
                .is_some_and(|pid| present.contains(pid))
    };

    let mut by_parent: HashMap<String, Vec<Conversation>> = HashMap::new();
    for t in &sorted {
        if is_child(t) {
            if let Some(pid) = &t.parent_task_id {
                by_parent.entry(pid.clone()).or_default().push(t.clone());
            }
        }
    }

    let mut ordered = Vec::with_capacity(sorted.len());
    let mut placed: HashSet<String> = HashSet::with_capacity(sorted.len());

    fn push_recursive(
        t: &Conversation,
        depth: usize,
        by_parent: &HashMap<String, Vec<Conversation>>,
        placed: &mut HashSet<String>,
        ordered: &mut Vec<OrderedThread>,
    ) {
        if !placed.insert(t.id.clone()) {
            return;
        }
        ordered.push(OrderedThread {
            conversation: t.clone(),
            depth,
        });
        if let Some(children) = by_parent.get(&t.id) {
            for child in children {
                push_recursive(child, depth + 1, by_parent, placed, ordered);
            }
        }
    }

    for t in &sorted {
        if !is_child(t) {
            push_recursive(t, 0, &by_parent, &mut placed, &mut ordered);
        }
    }
    for t in &sorted {
        push_recursive(t, 0, &by_parent, &mut placed, &mut ordered);
    }

    ordered
}

#[cfg(test)]
mod tests {
    #[tokio::test]
    async fn bulk_attempts_every_item_and_counts_failures() {
        use std::sync::Arc;
        use std::sync::atomic::{AtomicUsize, Ordering};
        let attempts = Arc::new(AtomicUsize::new(0));
        let in_flight = Arc::new(AtomicUsize::new(0));
        let peak = Arc::new(AtomicUsize::new(0));
        let ids: Vec<u32> = (0..10).collect();
        let outcome = run_bulk(ids, 3, |id| {
            let (attempts, in_flight, peak) = (attempts.clone(), in_flight.clone(), peak.clone());
            async move {
                attempts.fetch_add(1, Ordering::SeqCst);
                let now = in_flight.fetch_add(1, Ordering::SeqCst) + 1;
                peak.fetch_max(now, Ordering::SeqCst);
                tokio::time::sleep(std::time::Duration::from_millis(5)).await;
                in_flight.fetch_sub(1, Ordering::SeqCst);
                if id % 4 == 3 { Err(format!("task {id} failed")) } else { Ok(()) }
            }
        })
        .await;
        assert_eq!(attempts.load(Ordering::SeqCst), 10, "a failure must not stop the rest");
        assert_eq!((outcome.succeeded, outcome.failed), (8, 2));
        assert!(outcome.first_error.is_some());
        assert!(peak.load(Ordering::SeqCst) <= 3, "concurrency limit respected");
    }

    #[test]
    fn bulk_summary_reads_naturally() {
        let all_ok = BulkOutcome { succeeded: 24, failed: 0, first_error: None };
        assert_eq!(all_ok.summary("reviewed"), "Marked 24 results reviewed.");
        let one = BulkOutcome { succeeded: 1, failed: 0, first_error: None };
        assert_eq!(one.summary("resolved"), "Marked 1 result resolved.");
        let partial = BulkOutcome { succeeded: 20, failed: 4, first_error: Some("timed out".into()) };
        assert_eq!(
            partial.summary("reviewed"),
            "Marked 20 of 24 results reviewed. 4 failed: timed out"
        );
    }

    use super::*;
    use crate::api::types::{AttentionReason, PendingPrompt, PromptOption, PromptQuestion};

    fn base_conv(id: &str) -> Conversation {
        Conversation {
            id: id.to_string(),
            title: format!("Thread {id}"),
            agent: "codex".to_string(),
            status: "finished".to_string(),
            project_id: "proj-1".to_string(),
            project_name: "Project 1".to_string(),
            updated_at: Some("2026-11-20T01:00:00Z".to_string()),
            ..Default::default()
        }
    }

    #[test]
    fn classify_respects_precedence_and_exclusions() {
        let mut seen = HashMap::new();

        let mut archived = base_conv("arch");
        archived.archived_at = Some("2026-11-20T01:00:00Z".to_string());
        archived.review_required = true;
        assert_eq!(classify(&archived, &seen), None);

        let mut sub = base_conv("sub");
        sub.spawn_role = Some("subagent".to_string());
        sub.review_required = true;
        assert_eq!(classify(&sub, &seen), None);

        // Prompt wins over blocked and review_required
        let mut prompt_and_blocked = base_conv("t-ans");
        prompt_and_blocked.activity_status = Some("blocked".to_string());
        prompt_and_blocked.review_required = true;
        prompt_and_blocked.pending_prompt = Some(PendingPrompt {
            id: "p1".to_string(),
            kind: "question".to_string(),
            hosted: true,
            questions: vec![PromptQuestion {
                question: "Pick one?".to_string(),
                options: vec![PromptOption {
                    label: "Yes".to_string(),
                    description: String::new(),
                }],
                ..Default::default()
            }],
            ..Default::default()
        });
        assert_eq!(classify(&prompt_and_blocked, &seen), Some(InboxGroup::Answer));

        let mut attn_approval = base_conv("t-appr");
        attn_approval.attention_reason = Some(AttentionReason {
            kind: "approval".to_string(),
            text: "Approve write?".to_string(),
            options: vec![],
        });
        assert_eq!(classify(&attn_approval, &seen), Some(InboxGroup::Answer));

        let mut blocked = base_conv("t-blk");
        blocked.status = "failed".to_string();
        blocked.review_required = true;
        assert_eq!(classify(&blocked, &seen), Some(InboxGroup::Blocked));

        let mut review = base_conv("t-rev");
        review.review_required = true;
        review.agent_done_at = Some("2026-11-20T01:00:00Z".to_string());
        assert_eq!(classify(&review, &seen), Some(InboxGroup::Review));

        let mut done = base_conv("t-done");
        done.agent_done_at = Some("2026-11-20T01:00:00Z".to_string());
        assert_eq!(classify(&done, &seen), Some(InboxGroup::Done));

        seen.insert("t-done".to_string(), "2026-11-20T01:00:00Z".to_string());
        assert_eq!(classify(&done, &seen), None);

        let mut working = base_conv("t-work");
        working.status = "running".to_string();
        working.activity_status = Some("working".to_string());

        let summary = build_inbox(
            &[
                archived,
                sub,
                prompt_and_blocked,
                blocked,
                review,
                done,
                working,
            ],
            &HashMap::new(),
        );
        assert_eq!(summary.answer.len(), 1);
        assert_eq!(summary.blocked.len(), 1);
        assert_eq!(summary.review.len(), 1);
        assert_eq!(summary.done.len(), 1);
        assert_eq!(summary.actionable_count, 3);
        assert_eq!(summary.watching_count, 1);
    }

    #[test]
    fn order_threads_sorts_tasks_vs_recent_and_nests_subagents() {
        let seen = HashMap::new();
        let mut parent = base_conv("parent");
        parent.status = "finished".to_string();
        parent.updated_at = Some("2026-11-20T03:00:00Z".to_string());

        let mut child = base_conv("child");
        child.spawn_role = Some("subagent".to_string());
        child.parent_task_id = Some("parent".to_string());
        child.status = "running".to_string();
        child.updated_at = Some("2026-11-20T01:00:00Z".to_string());

        let mut urgent = base_conv("urgent");
        urgent.status = "waiting".to_string();
        urgent.activity_status = Some("pending".to_string());
        urgent.updated_at = Some("2026-11-20T02:00:00Z".to_string());

        let mut orphan = base_conv("orphan");
        orphan.spawn_role = Some("subagent".to_string());
        orphan.parent_task_id = Some("missing".to_string());
        orphan.status = "finished".to_string();
        orphan.updated_at = Some("2026-11-20T00:30:00Z".to_string());

        let threads = vec![
            parent.clone(),
            child.clone(),
            urgent.clone(),
            orphan.clone(),
        ];

        let tasks_ordered = order_threads(&threads, SortMode::Tasks, &seen);
        let ids_tasks: Vec<_> = tasks_ordered
            .iter()
            .map(|o| (o.conversation.id.as_str(), o.depth))
            .collect();
        assert_eq!(
            ids_tasks,
            vec![("urgent", 0), ("parent", 0), ("child", 1), ("orphan", 0)]
        );

        let recent_ordered = order_threads(&threads, SortMode::Recent, &seen);
        let ids_recent: Vec<_> = recent_ordered
            .iter()
            .map(|o| (o.conversation.id.as_str(), o.depth))
            .collect();
        assert_eq!(
            ids_recent,
            vec![("parent", 0), ("child", 1), ("urgent", 0), ("orphan", 0)]
        );
    }
}
