//! Shared UI routing, draft state, attachment chips, and cross-view event contracts
//! used by both `ui-shell` and `ui-chat` modules.

use crate::api::types::{
    AttachmentInput, BranchInfo, BranchPreference, Conversation, Project, ProjectBranches,
};

pub const BRANCH_WORKTREE: &str = "worktree";
pub const BRANCH_DEFAULT: &str = "default";
pub const BRANCH_CUSTOM: &str = "custom";
const BRANCH_LIST_LIMIT: usize = 60;

/// Valid mode plus saved custom branch; a `custom` mode without a branch falls back to a worktree.
pub fn normalize_branch_preference(pref: Option<&BranchPreference>) -> (String, Option<String>) {
    let custom = pref
        .and_then(|p| p.custom_branch.as_deref())
        .map(str::trim)
        .filter(|b| !b.is_empty())
        .map(str::to_string);
    let mut mode = match pref.map(|p| p.mode.as_str()) {
        Some(BRANCH_DEFAULT) => BRANCH_DEFAULT,
        Some(BRANCH_CUSTOM) => BRANCH_CUSTOM,
        _ => BRANCH_WORKTREE,
    };
    if mode == BRANCH_CUSTOM && custom.is_none() {
        mode = BRANCH_WORKTREE;
    }
    (mode.to_string(), custom)
}

/// Web `projectDefaultBranch`: the repo's own default, else the project's, else `main`.
pub fn project_default_branch(project: Option<&Project>, info: Option<&ProjectBranches>) -> String {
    info.and_then(|i| i.default_branch.clone())
        .or_else(|| project.and_then(|p| p.repo_default_branch.clone()))
        .or_else(|| project.and_then(|p| p.default_branch.clone()))
        .filter(|b| !b.trim().is_empty())
        .unwrap_or_else(|| "main".to_string())
}

/// Branch names the hub would reject or git would treat as an option/ref namespace.
pub fn is_valid_typed_branch(raw: &str) -> bool {
    !raw.is_empty()
        && raw.len() <= 200
        && !raw.chars().any(char::is_whitespace)
        && !raw.starts_with('-')
        && !raw.starts_with("refs/")
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BranchRow {
    pub name: String,
    /// "Use “name”" row for a typed name that isn't in the list.
    pub typed: bool,
    pub tags: Vec<&'static str>,
}

/// Rows for the "Pick branch" list (web `renderBranchPicker`): without a query the
/// human-made branches except the default; with one, every branch that matches.
pub fn branch_picker_rows(
    branches: &[BranchInfo],
    default_branch: &str,
    saved_custom: Option<&str>,
    query: &str,
) -> Vec<BranchRow> {
    let raw = query.trim();
    let needle = raw.to_lowercase();
    let pool: Vec<&BranchInfo> = if needle.is_empty() {
        let human: Vec<&BranchInfo> = branches.iter().filter(|b| !b.generated).collect();
        let non_default: Vec<&BranchInfo> = human
            .iter()
            .copied()
            .filter(|b| b.name != default_branch || Some(b.name.as_str()) == saved_custom)
            .collect();
        if non_default.is_empty() { human } else { non_default }
    } else {
        branches
            .iter()
            .filter(|b| b.name.to_lowercase().contains(&needle))
            .collect()
    };
    let mut rows: Vec<BranchRow> = pool
        .into_iter()
        .take(BRANCH_LIST_LIMIT)
        .map(|b| {
            let mut tags = Vec::new();
            if Some(b.name.as_str()) == saved_custom {
                tags.push("saved");
            }
            if b.is_current {
                tags.push("current");
            } else if b.checked_out_at.is_some() {
                tags.push("worktree");
            }
            if !b.local && b.remote {
                tags.push("remote");
            }
            BranchRow { name: b.name.clone(), typed: false, tags }
        })
        .collect();
    if is_valid_typed_branch(raw) && !rows.iter().any(|r| r.name == raw) {
        rows.push(BranchRow { name: raw.to_string(), typed: true, tags: vec!["branch"] });
    }
    rows
}

#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub enum Route {
    #[default]
    Dashboard,
    Inbox,
    Conversation(String),
    Draft,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DraftState {
    pub project_id: String,
    pub agent: String,
    pub access_mode: String, // "yolo" | "read-only" | "writing"
    pub model: Option<String>,
    pub reasoning_effort: Option<String>,
    pub service_tier: Option<String>,
    pub title: String,
    /// `worktree` | `default` | `custom`, as in the web "Branch" field.
    pub branch_mode: String,
    /// Branch to work on directly; `None` for an isolated worktree.
    pub branch: Option<String>,
    /// Set once the user picks a mode, so a late preference load never overrides it.
    pub branch_user_set: bool,
}

impl DraftState {
    pub fn new(default_project_id: String) -> Self {
        Self {
            project_id: default_project_id,
            agent: "codex".to_string(),
            access_mode: "yolo".to_string(),
            model: None,
            reasoning_effort: None,
            service_tier: None,
            title: "New conversation".to_string(),
            branch_mode: BRANCH_WORKTREE.to_string(),
            branch: None,
            branch_user_set: false,
        }
    }

    /// Adopts the project's saved branch choice (web `applyProjectBranchPreference`).
    pub fn apply_branch_preference(&mut self, pref: Option<&BranchPreference>, default_branch: &str) {
        let (mode, custom) = normalize_branch_preference(pref);
        self.branch = match mode.as_str() {
            BRANCH_DEFAULT => Some(default_branch.to_string()),
            BRANCH_CUSTOM => custom,
            _ => None,
        };
        self.branch_mode = mode;
    }

    /// The `(branchMode, branch)` the hub should receive; `(None, None)` for non-git projects.
    pub fn branch_request(&self, is_git: bool, default_branch: &str) -> (Option<String>, Option<String>) {
        if !is_git {
            return (None, None);
        }
        match self.branch_mode.as_str() {
            BRANCH_DEFAULT => (
                Some(BRANCH_DEFAULT.to_string()),
                Some(self.branch.clone().unwrap_or_else(|| default_branch.to_string())),
            ),
            BRANCH_CUSTOM => match self.branch.clone().filter(|b| !b.trim().is_empty()) {
                Some(branch) => (Some(BRANCH_CUSTOM.to_string()), Some(branch)),
                None => (Some(BRANCH_WORKTREE.to_string()), None),
            },
            _ => (Some(BRANCH_WORKTREE.to_string()), None),
        }
    }

    /// One-line description shown beside the "Branch" label.
    pub fn branch_hint(&self, default_branch: &str) -> String {
        match self.branch_mode.as_str() {
            BRANCH_DEFAULT => format!("Direct on {}", self.branch.as_deref().unwrap_or(default_branch)),
            BRANCH_CUSTOM => match self.branch.as_deref() {
                Some(branch) => format!("Direct on {branch}"),
                None => format!("Isolated worktree from {default_branch}"),
            },
            _ => format!("Isolated worktree from {default_branch}"),
        }
    }

    pub fn read_only(&self) -> bool {
        self.access_mode == "read-only"
    }

    pub fn permission_mode(&self) -> Option<String> {
        match self.access_mode.as_str() {
            "yolo" => Some("yolo".to_string()),
            "writing" => Some("writing".to_string()),
            "read-only" => Some("read-only".to_string()),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AttachmentStatus {
    Uploading,
    Analyzing,
    Ready,
    Error(String),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AttachmentChip {
    pub id: String,
    pub filename: String,
    pub project_id: String,
    pub path: String,
    pub url: String,
    pub description: String,
    pub status: AttachmentStatus,
}

impl AttachmentChip {
    pub fn to_input(&self) -> Option<AttachmentInput> {
        if self.status == AttachmentStatus::Ready && !self.path.is_empty() {
            Some(AttachmentInput {
                path: self.path.clone(),
                description: (!self.description.is_empty()).then(|| self.description.clone()),
            })
        } else {
            None
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ChatCommand {
    ShowToast(String),
    DraftUpdated(DraftState),
    OpenThread(String),
    DiscardDraft,
    LaunchTerminal(String),
    OpenInBrowser(String),
    OpenModelPicker,
    OpenUsageModal,
    OpenGroqSettings,
    OpenRenameModal(String),
    OpenDetailsModal(String),
}

pub const HEADLESS_TERMINAL_BLOCKED_MSG: &str =
    "A Hub turn is currently running — wait for it to finish or stop it before opening the terminal.";

pub fn is_headless_hub_turn_running(conv: &Conversation) -> bool {
    matches!(conv.status.as_str(), "running" | "queued" | "waiting") && !conv.terminal_live
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct NoticeBannerState {
    pub parts: Vec<String>,
    pub archived: bool,
    pub has_error_sig: bool,
    pub show_resume: bool,
}

pub fn compute_notice_banner(conv: &Conversation) -> NoticeBannerState {
    let archived = conv.archived_at.is_some() || conv.status == "archived";
    let waiting = conv.scx && conv.status == "waiting";
    let running = matches!(conv.status.as_str(), "running" | "queued" | "waiting");
    let terminal_candidate = conv.source.as_deref() == Some("terminal");

    let mut parts = Vec::new();
    if archived {
        parts.push("Archived conversation.".to_string());
    } else if waiting {
        parts.push("Waiting for the SCX session to report SCX_READY.".to_string());
    } else if let Some(err) = &conv.error {
        if !err.is_empty() {
            parts.push(err.clone());
        }
    } else if let Some(att) = &conv.attention_reason {
        if att.kind == "error" && !att.text.is_empty() {
            parts.push(att.text.clone());
        }
    } else if let Some(q_err) = &conv.queue_error {
        if !q_err.is_empty() {
            parts.push(q_err.clone());
        }
    } else if conv.native_session_id.is_none() && !running && !conv.terminal_live {
        parts.push("No saved agent session is available to resume.".to_string());
    }
    let show_resume = !archived && !running && terminal_candidate && !conv.terminal_live;
    if show_resume {
        parts.push("The saved terminal is offline.".to_string());
    }

    let has_error_sig = conv
        .error_signature
        .as_ref()
        .is_some_and(|s| !s.is_empty())
        && !archived;

    NoticeBannerState {
        parts,
        archived,
        has_error_sig,
        show_resume,
    }
}

/// Embedded runner SVGs directly from the repository root so icons stay 100% synced.
pub const ICON_CODEX_SVG: &[u8] = include_bytes!("../../../icons/codex.svg");
pub const ICON_AGY_SVG: &[u8] = include_bytes!("../../../icons/agy.svg");
pub const ICON_CMD_SVG: &[u8] = include_bytes!("../../../icons/cmd.svg");
pub const ICON_CLAUDE_SVG: &[u8] = include_bytes!("../../../icons/claude.svg");
pub const ICON_HUB_SVG: &[u8] = include_bytes!("../../../icon.svg");

pub fn agent_display_name(agent: &str) -> &'static str {
    match agent {
        "codex" => "Codex",
        "agy" => "Antigravity",
        "cmd" | "cmdc" => "Command Code",
        "claude" => "Claude",
        _ => "Agent",
    }
}

pub const BRANCH_WORKTREE_SVG: &[u8] = br#"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="18" cy="18" r="3"/><circle cx="6" cy="6" r="3"/><path d="M13 6h3a2 2 0 0 1 2 2v7"/><line x1="6" y1="9" x2="6" y2="21"/></svg>"#;
pub const BRANCH_DEFAULT_SVG: &[u8] = br#"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="6" y1="3" x2="6" y2="15"/><circle cx="18" cy="6" r="3"/><circle cx="6" cy="18" r="3"/><path d="M18 9a9 9 0 0 1-9 9"/></svg>"#;
pub const BRANCH_PIN_SVG: &[u8] = br#"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 17v5"/><path d="M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z"/></svg>"#;

pub fn agent_icon_svg(agent: &str) -> &'static [u8] {
    match agent {
        "agy" => ICON_AGY_SVG,
        "cmd" | "cmdc" => ICON_CMD_SVG,
        "claude" => ICON_CLAUDE_SVG,
        _ => ICON_CODEX_SVG,
    }
}

/// The four-point star from the web home hero (`shell-ui.js` `ICONS.spark`).
pub const SPARK_SVG: &[u8] = br#"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor"><path d="M12 1.8l1.6 6.1 5.6-3-3 5.6 6.1 1.5-6.1 1.6 3 5.6-5.6-3L12 22.2l-1.6-6.1-5.6 3 3-5.6L1.7 12l6.1-1.5-3-5.6 5.6 3z"/></svg>"#;

/// Number of rows in the sidebar "Recents" section (`shell-ui.js` `RECENT_LIMIT`).
pub const RECENT_LIMIT: usize = 6;
/// Initial page size and reveal increment for sidebar lists.
pub const SIDEBAR_PAGE_SIZE: usize = 5;

/// Computes `(shown_count, next_reveal_count, remaining_count)` for incremental 5-at-a-time pagination.
pub fn sidebar_page_slice(total: usize, limit: usize, show_all: bool) -> (usize, usize, usize) {
    if show_all {
        return (total, 0, 0);
    }
    let effective_limit = limit.max(SIDEBAR_PAGE_SIZE);
    let shown = total.min(effective_limit);
    let remaining = total.saturating_sub(shown);
    let next_reveal = remaining.min(SIDEBAR_PAGE_SIZE);
    (shown, next_reveal, remaining)
}

/// Home greeting by local hour, worded exactly like the web hero.
pub fn greeting_for_hour(hour: u32) -> &'static str {
    match hour {
        0..=4 => "Burning the midnight oil",
        5..=11 => "Good morning",
        12..=17 => "Good afternoon",
        _ => "Good evening",
    }
}

fn parse_time(value: Option<&str>) -> Option<chrono::DateTime<chrono::Utc>> {
    let raw = value?.trim();
    if raw.is_empty() {
        return None;
    }
    chrono::DateTime::parse_from_rfc3339(raw)
        .map(|d| d.with_timezone(&chrono::Utc))
        .or_else(|_| {
            chrono::NaiveDateTime::parse_from_str(raw, "%Y-%m-%dT%H:%M:%S%.f")
                .or_else(|_| chrono::NaiveDateTime::parse_from_str(raw, "%Y-%m-%d %H:%M:%S%.f"))
                .map(|n| n.and_utc())
        })
        .ok()
}

/// Compact age like the web sidebar: `now`, `5m`, `3h`, `2d`, then `Nov 3`.
pub fn relative_age(value: Option<&str>, now: chrono::DateTime<chrono::Utc>) -> String {
    let Some(then) = parse_time(value) else {
        return String::new();
    };
    let minutes = (now - then).num_minutes().max(0);
    if minutes < 1 {
        return "now".to_string();
    }
    if minutes < 60 {
        return format!("{minutes}m");
    }
    let hours = minutes / 60;
    if hours < 24 {
        return format!("{hours}h");
    }
    let days = hours / 24;
    if days < 7 {
        return format!("{days}d");
    }
    then.format("%b %-d").to_string()
}

/// Latest-updated top-level conversations across every project, for "Recents".
pub fn recent_threads(
    conversations: &[crate::api::types::Conversation],
    limit: usize,
) -> Vec<crate::api::types::Conversation> {
    use crate::daemon::inbox::{is_archived, is_subagent};
    let mut rows: Vec<_> = conversations
        .iter()
        .filter(|t| !is_archived(t) && !is_subagent(t) && !t.title.trim().is_empty())
        .collect();
    rows.sort_by_key(|t| std::cmp::Reverse(parse_time(t.updated_at.as_deref())));
    rows.into_iter().take(limit).cloned().collect()
}

/// Conversations an agent is working on right now (the sidebar "N working" pill).
pub fn working_count(conversations: &[crate::api::types::Conversation]) -> usize {
    use crate::daemon::inbox::is_archived;
    conversations
        .iter()
        .filter(|t| {
            !is_archived(t)
                && (t.activity_status.as_deref() == Some("working") || t.status == "running")
        })
        .count()
}

#[cfg(test)]
mod branch_selector_tests {
    use super::*;

    fn pref(mode: &str, custom: Option<&str>) -> BranchPreference {
        BranchPreference { mode: mode.to_string(), custom_branch: custom.map(str::to_string) }
    }

    fn branch(name: &str) -> BranchInfo {
        BranchInfo { name: name.to_string(), local: true, ..Default::default() }
    }

    #[test]
    fn preference_falls_back_to_worktree_when_invalid_or_custom_has_no_branch() {
        assert_eq!(normalize_branch_preference(None), ("worktree".to_string(), None));
        assert_eq!(normalize_branch_preference(Some(&pref("bogus", None))).0, "worktree");
        assert_eq!(normalize_branch_preference(Some(&pref("custom", None))).0, "worktree");
        assert_eq!(normalize_branch_preference(Some(&pref("custom", Some("  ")))).0, "worktree");
        assert_eq!(
            normalize_branch_preference(Some(&pref("custom", Some(" dev ")))),
            ("custom".to_string(), Some("dev".to_string()))
        );
        assert_eq!(normalize_branch_preference(Some(&pref("default", None))).0, "default");
    }

    #[test]
    fn draft_adopts_saved_preference_and_builds_the_request() {
        let mut draft = DraftState::new("p".to_string());
        assert_eq!(draft.branch_request(true, "main"), (Some("worktree".into()), None));

        draft.apply_branch_preference(Some(&pref("default", None)), "trunk");
        assert_eq!((draft.branch_mode.as_str(), draft.branch.as_deref()), ("default", Some("trunk")));
        assert_eq!(
            draft.branch_request(true, "trunk"),
            (Some("default".into()), Some("trunk".into()))
        );
        assert_eq!(draft.branch_hint("trunk"), "Direct on trunk");

        draft.apply_branch_preference(Some(&pref("custom", Some("dev"))), "trunk");
        assert_eq!(draft.branch_request(true, "trunk"), (Some("custom".into()), Some("dev".into())));
        assert_eq!(draft.branch_hint("trunk"), "Direct on dev");
        // Non-git projects must not receive branch fields at all.
        assert_eq!(draft.branch_request(false, "trunk"), (None, None));

        draft.apply_branch_preference(None, "trunk");
        assert_eq!(draft.branch_hint("trunk"), "Isolated worktree from trunk");
        draft.branch_mode = "custom".to_string();
        draft.branch = None;
        assert_eq!(draft.branch_request(true, "trunk"), (Some("worktree".into()), None));
    }

    #[test]
    fn default_branch_prefers_repo_info_then_project_then_main() {
        let project = Project {
            default_branch: Some("old".to_string()),
            repo_default_branch: Some("repo".to_string()),
            ..Default::default()
        };
        let info = ProjectBranches { default_branch: Some("live".to_string()), ..Default::default() };
        assert_eq!(project_default_branch(Some(&project), Some(&info)), "live");
        assert_eq!(project_default_branch(Some(&project), None), "repo");
        let bare = Project { default_branch: Some("old".to_string()), ..Default::default() };
        assert_eq!(project_default_branch(Some(&bare), None), "old");
        assert_eq!(project_default_branch(None, None), "main");
    }

    #[test]
    fn picker_hides_default_and_generated_branches_until_searched() {
        let mut auto = branch("agent/task-1");
        auto.generated = true;
        let mut cur = branch("feature/x");
        cur.is_current = true;
        let mut wt = branch("modernize/phase-2");
        wt.checked_out_at = Some("/tmp/wt".to_string());
        let mut remote_only = branch("release");
        remote_only.local = false;
        remote_only.remote = true;
        let branches = vec![branch("main"), cur, wt, remote_only, auto];

        let rows = branch_picker_rows(&branches, "main", Some("release"), "");
        let names: Vec<&str> = rows.iter().map(|r| r.name.as_str()).collect();
        assert_eq!(names, ["feature/x", "modernize/phase-2", "release"]);
        assert_eq!(rows[0].tags, ["current"]);
        assert_eq!(rows[1].tags, ["worktree"]);
        assert_eq!(rows[2].tags, ["saved", "remote"]);

        // Searching reaches generated branches too, case-insensitively.
        let found = branch_picker_rows(&branches, "main", None, "TASK");
        assert_eq!(found.len(), 2, "match plus the typed-name row: {found:?}");
        assert_eq!(found[0].name, "agent/task-1");
        assert!(found[1].typed && found[1].name == "TASK");

        // Only the default branch exists: show it rather than an empty list.
        let only = branch_picker_rows(&[branch("main")], "main", None, "");
        assert_eq!(only.len(), 1);
    }

    #[test]
    fn typed_branch_names_reject_unsafe_input() {
        assert!(is_valid_typed_branch("feature/new-thing"));
        for bad in ["", "-rf", "refs/heads/x", "has space", "tab\there"] {
            assert!(!is_valid_typed_branch(bad), "{bad:?}");
        }
        assert!(!is_valid_typed_branch(&"a".repeat(201)));
        let rows = branch_picker_rows(&[branch("main")], "main", None, "bad name");
        assert!(rows.iter().all(|r| !r.typed));
    }
}

#[cfg(test)]
mod shell_helper_tests {
    use super::*;
    use crate::api::types::Conversation;

    fn conv(id: &str, updated: &str) -> Conversation {
        Conversation {
            id: id.to_string(),
            title: format!("t-{id}"),
            updated_at: Some(updated.to_string()),
            ..Default::default()
        }
    }

    #[test]
    fn greeting_matches_web_hours() {
        assert_eq!(greeting_for_hour(0), "Burning the midnight oil");
        assert_eq!(greeting_for_hour(4), "Burning the midnight oil");
        assert_eq!(greeting_for_hour(5), "Good morning");
        assert_eq!(greeting_for_hour(12), "Good afternoon");
        assert_eq!(greeting_for_hour(17), "Good afternoon");
        assert_eq!(greeting_for_hour(18), "Good evening");
    }

    #[test]
    fn relative_age_buckets() {
        let now = parse_time(Some("2026-11-23T12:00:00Z")).unwrap();
        assert_eq!(relative_age(Some("2026-11-23T11:59:40Z"), now), "now");
        assert_eq!(relative_age(Some("2026-11-23T11:45:00Z"), now), "15m");
        assert_eq!(relative_age(Some("2026-11-23T09:00:00+00:00"), now), "3h");
        assert_eq!(relative_age(Some("2026-11-21T12:00:00Z"), now), "2d");
        assert_eq!(relative_age(Some("2026-11-03T12:00:00Z"), now), "Nov 3");
        assert_eq!(relative_age(Some("2026-11-23T11:00:00"), now), "1h");
        assert_eq!(relative_age(None, now), "");
        assert_eq!(relative_age(Some("garbage"), now), "");
    }

    #[test]
    fn recents_skip_archived_and_subagents_and_sort_newest_first() {
        let mut archived = conv("a", "2026-11-23T11:00:00Z");
        archived.archived_at = Some("x".into());
        let mut sub = conv("s", "2026-11-23T11:30:00Z");
        sub.spawn_role = Some("subagent".into());
        let list = vec![
            conv("old", "2026-11-20T10:00:00Z"),
            archived,
            sub,
            conv("new", "2026-11-23T10:00:00Z"),
        ];
        let ids: Vec<_> = recent_threads(&list, 6).into_iter().map(|c| c.id).collect();
        assert_eq!(ids, vec!["new", "old"]);
        assert_eq!(recent_threads(&list, 1).len(), 1);
    }

    #[test]
    fn working_count_ignores_archived() {
        let mut a = conv("a", "2026-11-23T10:00:00Z");
        a.activity_status = Some("working".into());
        let mut b = conv("b", "2026-11-23T10:00:00Z");
        b.status = "running".into();
        b.archived_at = Some("x".into());
        assert_eq!(working_count(&[a, b, conv("c", "2026-11-23T10:00:00Z")]), 1);
    }

    #[test]
    fn sidebar_page_slice_reveals_five_at_a_time() {
        assert_eq!(sidebar_page_slice(0, 5, false), (0, 0, 0));
        assert_eq!(sidebar_page_slice(5, 5, false), (5, 0, 0));
        assert_eq!(sidebar_page_slice(12, 5, false), (5, 5, 7));
        assert_eq!(sidebar_page_slice(12, 10, false), (10, 2, 2));
        assert_eq!(sidebar_page_slice(12, 15, false), (12, 0, 0));
        assert_eq!(sidebar_page_slice(12, 5, true), (12, 0, 0));
    }

    #[test]
    fn notice_banner_hides_offline_terminal_while_hub_turn_runs() {
        for status in ["running", "queued", "waiting"] {
            let mut c = conv("t", "2026-11-23T12:00:00Z");
            c.status = status.into();
            c.source = Some("terminal".into());
            c.terminal_live = false;
            c.native_session_id = Some("sess-1".into());
            let banner = compute_notice_banner(&c);
            assert!(
                !banner.parts.iter().any(|p| p.contains("offline")),
                "status={status} produced offline banner: {:?}",
                banner.parts
            );
            assert!(!banner.show_resume, "status={status} showed resume button");
            assert!(is_headless_hub_turn_running(&c));
        }

        for status in ["finished", "stopped"] {
            let mut c = conv("t", "2026-11-23T12:00:00Z");
            c.status = status.into();
            c.source = Some("terminal".into());
            c.terminal_live = false;
            c.native_session_id = Some("sess-1".into());
            let banner = compute_notice_banner(&c);
            assert!(banner.parts.iter().any(|p| p == "The saved terminal is offline."));
            assert!(banner.show_resume);
            assert!(!is_headless_hub_turn_running(&c));
        }

        let mut live = conv("t", "2026-11-23T12:00:00Z");
        live.status = "finished".into();
        live.source = Some("terminal".into());
        live.terminal_live = true;
        live.native_session_id = Some("sess-1".into());
        let live_banner = compute_notice_banner(&live);
        assert!(live_banner.parts.is_empty());
        assert!(!live_banner.show_resume);

        let mut arch = conv("t", "2026-11-23T12:00:00Z");
        arch.status = "finished".into();
        arch.archived_at = Some("2026-11-23T12:01:00Z".into());
        arch.source = Some("terminal".into());
        arch.terminal_live = false;
        let arch_banner = compute_notice_banner(&arch);
        assert_eq!(arch_banner.parts, vec!["Archived conversation."]);
        assert!(arch_banner.archived);
        assert!(!arch_banner.show_resume);
    }
}
