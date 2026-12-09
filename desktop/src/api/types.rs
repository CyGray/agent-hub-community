use serde::de::{self, Deserializer, Visitor};
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::fmt;

/// Accepts what the hub's SQLite-backed JSON emits for booleans: `true`/`false`, any integer
/// (non-zero is true), and the strings "true"/"false"/"0"/"1". `null` counts as false.
struct LenientBool(bool);

impl<'de> Deserialize<'de> for LenientBool {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct BoolVisitor;

        impl<'de> Visitor<'de> for BoolVisitor {
            type Value = LenientBool;

            fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                f.write_str("a boolean, 0/1, or \"true\"/\"false\"")
            }

            fn visit_bool<E: de::Error>(self, v: bool) -> Result<LenientBool, E> {
                Ok(LenientBool(v))
            }

            fn visit_i64<E: de::Error>(self, v: i64) -> Result<LenientBool, E> {
                Ok(LenientBool(v != 0))
            }

            fn visit_u64<E: de::Error>(self, v: u64) -> Result<LenientBool, E> {
                Ok(LenientBool(v != 0))
            }

            fn visit_f64<E: de::Error>(self, v: f64) -> Result<LenientBool, E> {
                Ok(LenientBool(v != 0.0))
            }

            fn visit_str<E: de::Error>(self, v: &str) -> Result<LenientBool, E> {
                match v.trim().to_ascii_lowercase().as_str() {
                    "true" | "1" => Ok(LenientBool(true)),
                    "false" | "0" => Ok(LenientBool(false)),
                    _ => Err(E::invalid_value(de::Unexpected::Str(v), &self)),
                }
            }

            fn visit_unit<E: de::Error>(self) -> Result<LenientBool, E> {
                Ok(LenientBool(false))
            }

            fn visit_none<E: de::Error>(self) -> Result<LenientBool, E> {
                Ok(LenientBool(false))
            }
        }

        deserializer.deserialize_any(BoolVisitor)
    }
}

/// For `bool` fields: see [`LenientBool`].
pub fn lenient_bool<'de, D: Deserializer<'de>>(deserializer: D) -> Result<bool, D::Error> {
    LenientBool::deserialize(deserializer).map(|v| v.0)
}

/// For `Option<bool>` fields: `null` stays `None`, everything else as [`lenient_bool`].
pub fn lenient_opt_bool<'de, D: Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<bool>, D::Error> {
    Option::<LenientBool>::deserialize(deserializer).map(|v| v.map(|b| b.0))
}

/// For `Option<i64>` fields the hub may emit as a float (e.g. `10080.0`): rounds to an integer.
pub fn lenient_opt_i64<'de, D: Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<i64>, D::Error> {
    Option::<f64>::deserialize(deserializer).map(|v| v.map(|f| f.round() as i64))
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct HealthStatus {
    #[serde(deserialize_with = "lenient_opt_bool")]
    pub ok: Option<bool>,
    pub status: Option<String>,
    pub service: Option<String>,
    pub time: Option<String>,
    pub latest_event_id: Option<i64>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct Project {
    pub id: String,
    pub name: String,
    pub path: Option<String>,
    pub default_branch: Option<String>,
    pub created_at: Option<String>,
    #[serde(deserialize_with = "lenient_bool")]
    pub external: bool,
    pub icon_url: Option<String>,
    pub repo_default_branch: Option<String>,
    /// Per-project "New conversation" branch choice saved by the hub.
    pub branch_preference: Option<BranchPreference>,
}

/// `worktree` (isolated worktree), `default` (work directly on the default branch) or
/// `custom` (work directly on `custom_branch`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct BranchPreference {
    pub mode: String,
    pub custom_branch: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct BranchInfo {
    pub name: String,
    #[serde(deserialize_with = "lenient_bool")]
    pub local: bool,
    #[serde(deserialize_with = "lenient_bool")]
    pub remote: bool,
    #[serde(deserialize_with = "lenient_bool")]
    pub is_default: bool,
    #[serde(deserialize_with = "lenient_bool")]
    pub is_current: bool,
    pub checked_out_at: Option<String>,
    /// Agent-created branches (`agent/*`, `hub-ws/*`, `worktree-*`); hidden until searched for.
    #[serde(deserialize_with = "lenient_bool")]
    pub generated: bool,
}

/// `GET /api/files?path=…&taskId=…&projectId=…`: a text file for the sidebar viewer.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct FileContent {
    /// Absolute path on the hub host.
    pub path: String,
    /// Path relative to the project/worktree root when it is inside one.
    pub display_path: String,
    pub name: String,
    pub language: String,
    pub content: String,
    pub size: u64,
    pub line_count: u64,
    #[serde(deserialize_with = "lenient_bool")]
    pub truncated: bool,
    #[serde(deserialize_with = "lenient_bool")]
    pub editable: bool,
    pub read_only_reason: Option<String>,
    pub eol: String,
    pub line_start: Option<u32>,
    pub line_end: Option<u32>,
    /// Other files with the same name when the reference was ambiguous.
    pub matches: Vec<FileMatch>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct FileMatch {
    pub path: String,
    pub display_path: String,
}

/// `GET /api/projects/{id}/branches`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct ProjectBranches {
    pub project_id: Option<String>,
    /// `None` (older hubs) is treated as a git repository.
    #[serde(deserialize_with = "lenient_opt_bool")]
    pub is_git: Option<bool>,
    pub default_branch: Option<String>,
    pub current_branch: Option<String>,
    pub preference: Option<BranchPreference>,
    pub branches: Vec<BranchInfo>,
}

impl ProjectBranches {
    pub fn is_git_repo(&self) -> bool {
        self.is_git != Some(false)
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct PromptOption {
    pub label: String,
    pub description: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct PromptQuestion {
    pub question: String,
    pub header: String,
    #[serde(rename = "multiSelect")]
    #[serde(deserialize_with = "lenient_bool")]
    pub multi_select: bool,
    #[serde(rename = "multiQuestion")]
    #[serde(deserialize_with = "lenient_bool")]
    pub multi_question: bool,
    pub options: Vec<PromptOption>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct PromptAnswer {
    pub question: String,
    pub answer: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct PendingPrompt {
    pub id: String,
    pub kind: String,
    #[serde(deserialize_with = "lenient_bool")]
    pub hosted: bool,
    pub reason: String,
    #[serde(deserialize_with = "lenient_bool")]
    pub terminal: bool,
    pub transport: Option<String>,
    pub question: Option<String>,
    pub summary: Option<String>,
    pub detail: Option<String>,
    pub answer: Option<String>,
    #[serde(deserialize_with = "lenient_bool")]
    pub assumed: bool,
    pub created_at: Option<String>,
    pub updated_at: Option<String>,
    pub questions: Vec<PromptQuestion>,
    pub answers: Vec<PromptAnswer>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct AttentionReason {
    #[serde(rename = "type")]
    pub kind: String,
    pub text: String,
    pub options: Vec<serde_json::Value>,
}

impl AttentionReason {
    pub fn option_labels(&self) -> Vec<String> {
        self.options
            .iter()
            .filter_map(|opt| match opt {
                serde_json::Value::String(s) => {
                    let trimmed = s.trim();
                    if trimmed.is_empty() {
                        None
                    } else {
                        Some(trimmed.to_string())
                    }
                }
                serde_json::Value::Object(map) => map
                    .get("label")
                    .or_else(|| map.get("text"))
                    .and_then(|v| v.as_str())
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .map(str::to_string),
                _ => None,
            })
            .collect()
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct QueuedMessage {
    pub id: String,
    pub queue_id: Option<i64>,
    pub order: Option<i64>,
    pub request_id: String,
    pub role: String,
    pub text: String,
    pub kind: Option<String>,
    pub queue_status: String,
    pub created_at: Option<String>,
    pub error: Option<String>,
    #[serde(deserialize_with = "lenient_bool")]
    pub queued: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct TurnSettings {
    pub model: Option<String>,
    pub reasoning_effort: Option<String>,
    pub service_tier: Option<String>,
    #[serde(deserialize_with = "lenient_opt_bool")]
    pub restart: Option<bool>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct DevState {
    pub id: Option<String>,
    #[serde(deserialize_with = "lenient_bool")]
    pub supported: bool,
    pub status: Option<String>,
    #[serde(deserialize_with = "lenient_bool")]
    pub running: bool,
    pub preview_url: Option<String>,
    pub error: Option<String>,
    pub cursor: Option<i64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct Conversation {
    pub id: String,
    pub title: String,
    pub agent: String,
    pub status: String,
    pub activity_status: Option<String>,
    pub project_id: String,
    pub project_name: String,
    pub prompt: Option<String>,
    pub summary: Option<String>,
    pub model: Option<String>,
    pub reasoning_effort: Option<String>,
    pub service_tier: Option<String>,
    pub last_turn_settings: Option<TurnSettings>,
    pub pending_settings: Option<TurnSettings>,
    pub settings_error: Option<String>,
    #[serde(deserialize_with = "lenient_opt_bool")]
    pub read_only: Option<bool>,
    pub permission_mode: Option<String>,
    pub created_at: Option<String>,
    pub updated_at: Option<String>,
    pub finished_at: Option<String>,
    pub archived_at: Option<String>,
    pub last_activity_at: Option<String>,
    pub agent_done_at: Option<String>,
    pub agent_done_summary: Option<String>,
    pub completion_stamp: Option<String>,
    pub reviewed_completion_stamp: Option<String>,
    #[serde(deserialize_with = "lenient_bool")]
    pub review_required: bool,
    pub pending_prompt: Option<PendingPrompt>,
    pub attention_reason: Option<AttentionReason>,
    pub error: Option<String>,
    pub error_signature: Option<String>,
    #[serde(deserialize_with = "lenient_bool")]
    pub error_resolved: bool,
    pub source: Option<String>,
    pub terminal_runner: Option<String>,
    #[serde(deserialize_with = "lenient_bool")]
    pub terminal_live: bool,
    #[serde(deserialize_with = "lenient_bool")]
    pub terminal_verified: bool,
    #[serde(deserialize_with = "lenient_bool")]
    pub scx: bool,
    pub scx_name: Option<String>,
    pub tmux_session: Option<String>,
    pub session_name: Option<String>,
    #[serde(deserialize_with = "lenient_bool")]
    pub tmux_available: bool,
    #[serde(deserialize_with = "lenient_bool")]
    pub can_send: bool,
    pub queued_count: usize,
    pub queued_messages: Vec<QueuedMessage>,
    pub queue_error: Option<String>,
    pub parent_task_id: Option<String>,
    pub spawn_role: Option<String>,
    pub spawn_kind: Option<String>,
    pub spawn_depth: i32,
    pub spawned_by: Option<String>,
    pub checkpoint_text: Option<String>,
    pub checkpoint_at: Option<String>,
    pub checkpoint_source: Option<String>,
    pub native_session_id: Option<String>,
    pub session_project_path: Option<String>,
    #[serde(deserialize_with = "lenient_bool")]
    pub project_assignment: bool,
    pub dev: Option<DevState>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct ConversationsListing {
    pub conversations: Vec<Conversation>,
    pub projects: Vec<Project>,
    pub failed_count: usize,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct ActivityItem {
    pub category: String,
    pub classification: String,
    pub tool: String,
    pub full_tool: String,
    pub input: serde_json::Value,
    pub summary: String,
    pub outcome: String,
    #[serde(deserialize_with = "lenient_bool")]
    pub failed: bool,
    pub group: String,
    pub paths: Vec<String>,
    pub phase: String,
    pub call_id: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct Message {
    pub id: Option<i64>,
    pub role: String,
    pub text: String,
    pub created_at: Option<String>,
    pub activity: Option<ActivityItem>,
    pub prompt: Option<PendingPrompt>,
    #[serde(deserialize_with = "lenient_bool")]
    pub live: bool,
    pub raw: Option<serde_json::Value>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct MessagesPage {
    pub messages: Vec<Message>,
    pub before: Option<i64>,
    #[serde(deserialize_with = "lenient_bool")]
    pub has_more: bool,
    pub cursor: i64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct ConversationStreamUpdate {
    pub messages: Vec<Message>,
    pub dev_logs: Vec<serde_json::Value>,
    pub cursor: i64,
    pub dev_cursor: i64,
    pub conversation: Option<Conversation>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct GlobalEventEnvelope {
    pub event: Option<serde_json::Value>,
    pub task: Option<Conversation>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct ModelOption {
    pub id: String,
    pub label: String,
    pub reasoning_efforts: Vec<String>,
    pub family: Option<String>,
    pub effort_models: HashMap<String, String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct ModelsCatalog {
    pub codex: Vec<ModelOption>,
    pub agy: Vec<ModelOption>,
    pub cmd: Vec<ModelOption>,
    pub claude: Vec<ModelOption>,
}

impl ModelsCatalog {
    pub fn for_agent(&self, agent: &str) -> &[ModelOption] {
        match agent {
            "codex" => &self.codex,
            "agy" => &self.agy,
            "cmd" | "cmdc" => &self.cmd,
            "claude" => &self.claude,
            _ => &[],
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct UsageWindow {
    pub key: String,
    pub label: String,
    #[serde(rename = "remainingPercent")]
    pub remaining_percent: Option<f64>,
    #[serde(rename = "usedPercent")]
    pub used_percent: Option<f64>,
    pub used: Option<f64>,
    pub cap: Option<f64>,
    #[serde(rename = "windowMinutes", deserialize_with = "lenient_opt_i64")]
    pub window_minutes: Option<i64>,
    #[serde(rename = "resetsAt")]
    pub resets_at: Option<String>,
    #[serde(deserialize_with = "lenient_bool")]
    pub exceeded: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct UsageGroup {
    pub name: String,
    pub windows: Vec<UsageWindow>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct AgentUsage {
    pub agent: String,
    pub label: String,
    #[serde(deserialize_with = "lenient_bool")]
    pub ok: bool,
    pub error: String,
    pub plan: String,
    pub note: String,
    #[serde(rename = "fetchedAt")]
    pub fetched_at: Option<String>,
    pub groups: Vec<UsageGroup>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct UsageSnapshot {
    pub agents: Vec<AgentUsage>,
    #[serde(rename = "fetchedAt")]
    pub fetched_at: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct SearchHit {
    pub task_id: String,
    pub title: String,
    pub project_id: String,
    pub project_name: String,
    pub source: String,
    pub message_id: Option<i64>,
    pub created_at: Option<String>,
    pub role: String,
    pub snippet: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct SearchResponse {
    pub results: Vec<SearchHit>,
    #[serde(deserialize_with = "lenient_bool")]
    pub truncated: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct TerminalSnapshot {
    pub session: Option<String>,
    #[serde(deserialize_with = "lenient_bool")]
    pub available: bool,
    pub pids: Vec<i64>,
    pub snapshot: String,
    pub message: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct UploadResult {
    pub name: String,
    pub path: String,
    pub url: String,
    pub mime: Option<String>,
    pub bytes: u64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct VisionResult {
    pub text: String,
    pub model: Option<String>,
    #[serde(deserialize_with = "lenient_bool")]
    pub described: bool,
    pub error: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct UploadedAttachment {
    pub upload: UploadResult,
    pub vision: Option<VisionResult>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct AttachmentInput {
    pub path: String,
    pub description: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct TranscribeConfig {
    #[serde(deserialize_with = "lenient_bool")]
    pub configured: bool,
    pub model: String,
    #[serde(deserialize_with = "lenient_opt_bool")]
    pub ok: Option<bool>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct TranscribeResult {
    pub text: String,
    pub model: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct DesktopReleaseInfo {
    #[serde(deserialize_with = "lenient_bool")]
    pub available: bool,
    pub version: Option<String>,
    pub filename: Option<String>,
    pub size: Option<u64>,
    pub sha256: Option<String>,
    pub updated_at: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct CreateConversationRequest {
    #[serde(rename = "requestId")]
    pub request_id: String,
    #[serde(rename = "projectId")]
    pub project_id: String,
    pub agent: String,
    pub name: Option<String>,
    pub mode: Option<String>,
    #[serde(rename = "readOnly")]
    pub read_only: bool,
    #[serde(rename = "permissionMode")]
    pub permission_mode: Option<String>,
    pub model: Option<String>,
    #[serde(rename = "reasoningEffort")]
    pub reasoning_effort: Option<String>,
    #[serde(rename = "serviceTier")]
    pub service_tier: Option<String>,
    /// `worktree` | `default` | `custom`; omitted for non-git projects.
    #[serde(rename = "branchMode", skip_serializing_if = "Option::is_none")]
    pub branch_mode: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub branch: Option<String>,
    pub prompt: String,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[derive(Debug, Deserialize)]
    struct Flags {
        #[serde(deserialize_with = "lenient_bool")]
        a: bool,
        #[serde(default, deserialize_with = "lenient_opt_bool")]
        b: Option<bool>,
    }

    fn flag(raw: &str) -> bool {
        serde_json::from_str::<Flags>(&format!(r#"{{"a":{raw}}}"#))
            .unwrap_or_else(|err| panic!("{raw}: {err}"))
            .a
    }

    #[test]
    fn lenient_bool_accepts_bools_ints_and_strings() {
        for truthy in ["true", "1", "2", "-1", "1.0", r#""true""#, r#""TRUE""#, r#""1""#] {
            assert!(flag(truthy), "{truthy} should be true");
        }
        for falsy in ["false", "0", "0.0", "null", r#""false""#, r#""0""#, r#" "False" "#] {
            assert!(!flag(falsy), "{falsy} should be false");
        }
        for bad in [r#""yes""#, r#""""#, "[]", "{}"] {
            assert!(
                serde_json::from_str::<Flags>(&format!(r#"{{"a":{bad}}}"#)).is_err(),
                "{bad} should be rejected"
            );
        }
    }

    #[test]
    fn lenient_opt_bool_keeps_null_and_missing_as_none() {
        let parse = |raw: &str| serde_json::from_str::<Flags>(raw).expect(raw).b;
        assert_eq!(parse(r#"{"a":true}"#), None);
        assert_eq!(parse(r#"{"a":true,"b":null}"#), None);
        assert_eq!(parse(r#"{"a":true,"b":0}"#), Some(false));
        assert_eq!(parse(r#"{"a":true,"b":1}"#), Some(true));
        assert_eq!(parse(r#"{"a":true,"b":"true"}"#), Some(true));
        assert_eq!(parse(r#"{"a":true,"b":false}"#), Some(false));
    }

    #[test]
    fn conversation_list_accepts_sqlite_integer_booleans() {
        // Shape of a real /api/conversations payload: `read_only` as a SQLite integer next to
        // real booleans. One such item used to fail the whole list.
        let raw = r#"{
            "conversations": [
                {"id":"sclaude-a0cc1314","title":"audit","project_id":"p1","project_name":"P One",
                 "agent":"claude","source":"terminal","status":"finished","activity_status":"idle",
                 "terminal_live":true,"session_name":"audit","can_send":true,
                 "permission_mode":"read-only","read_only":1,"review_required":1},
                {"id":"task-2","title":"other","agent":"codex","status":"running",
                 "read_only":0,"can_send":false,"terminal_live":false,"error_resolved":"0"},
                {"id":"task-3","title":"third","agent":"agy","status":"finished",
                 "read_only":null,"can_send":null}
            ],
            "projects": [{"id":"p1","name":"P One","external":1}],
            "failed_count": 1
        }"#;
        let listing: ConversationsListing = serde_json::from_str(raw).expect("parse listing");
        assert_eq!(listing.conversations.len(), 3);
        let first = &listing.conversations[0];
        assert_eq!(first.read_only, Some(true));
        assert!(first.terminal_live && first.can_send && first.review_required);
        let second = &listing.conversations[1];
        assert_eq!(second.read_only, Some(false));
        assert!(!second.can_send && !second.error_resolved);
        let third = &listing.conversations[2];
        assert_eq!(third.read_only, None);
        assert!(!third.can_send);
        assert!(listing.projects[0].external);
        assert_eq!(listing.failed_count, 1);
    }

    #[test]
    fn usage_window_accepts_float_window_minutes() {
        let raw = r#"{"key":"5h","windowMinutes":10080.0,"exceeded":0}"#;
        let win: UsageWindow = serde_json::from_str(raw).expect("parse window");
        assert_eq!(win.window_minutes, Some(10080));
        let int: UsageWindow = serde_json::from_str(r#"{"windowMinutes":300}"#).expect("int");
        assert_eq!(int.window_minutes, Some(300));
        let none: UsageWindow = serde_json::from_str(r#"{"windowMinutes":null}"#).expect("null");
        assert_eq!(none.window_minutes, None);
    }

    #[test]
    fn stream_update_accepts_integer_read_only() {
        let raw = r#"{"cursor":5,"conversation":{"id":"t1","read_only":0,"queued":1},
                      "messages":[{"id":1,"role":"agent","text":"hi","live":1}]}"#;
        let update: ConversationStreamUpdate = serde_json::from_str(raw).expect("parse update");
        assert_eq!(update.conversation.expect("conv").read_only, Some(false));
        assert!(update.messages[0].live);
    }
}
