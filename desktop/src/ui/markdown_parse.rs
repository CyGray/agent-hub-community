//! Pure Rust Markdown callout parsing, activity pairing/grouping, and
//! message text helpers. Compiles and unit-tests on both Linux and Windows.

use crate::api::types::{ActivityItem, Message};
use serde_json::Value;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CalloutKind {
    Note,
    Tip,
    Important,
    Warning,
    Caution,
}

impl CalloutKind {
    pub fn from_tag(tag: &str) -> Option<Self> {
        match tag.trim().to_ascii_uppercase().as_str() {
            "NOTE" => Some(Self::Note),
            "TIP" => Some(Self::Tip),
            "IMPORTANT" => Some(Self::Important),
            "WARNING" => Some(Self::Warning),
            "CAUTION" => Some(Self::Caution),
            _ => None,
        }
    }

    pub fn title(self) -> &'static str {
        match self {
            Self::Note => "Note",
            Self::Tip => "Tip",
            Self::Important => "Important",
            Self::Warning => "Warning",
            Self::Caution => "Caution",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum MarkdownSegment {
    Markdown(String),
    Callout { kind: CalloutKind, body: String },
}

/// Splits Markdown text into ordinary Markdown segments and GitHub-style
/// callouts (`> [!NOTE]`, `> [!TIP]`, `> [!IMPORTANT]`, `> [!WARNING]`,
/// `> [!CAUTION]`), matching `app.js`'s `markdown()` callout handling while
/// respecting fenced code blocks so quoted examples inside ``` are untouched.
pub fn parse_markdown_segments(text: &str) -> Vec<MarkdownSegment> {
    let normalized = text.replace("\r\n", "\n");
    let lines: Vec<&str> = normalized.split('\n').collect();
    let mut segments: Vec<MarkdownSegment> = Vec::new();
    let mut md_buf: Vec<String> = Vec::new();
    let mut in_fence = false;
    let mut fence_char = '`';
    let mut fence_len = 0usize;

    let flush_md = |buf: &mut Vec<String>, out: &mut Vec<MarkdownSegment>| {
        if buf.is_empty() {
            return;
        }
        let joined = buf.join("\n");
        buf.clear();
        let trimmed = joined.trim();
        if !trimmed.is_empty() {
            out.push(MarkdownSegment::Markdown(trimmed.to_string()));
        }
    };

    let mut i = 0;
    while i < lines.len() {
        let line = lines[i];
        let trimmed = line.trim_start();

        // Track fenced code blocks (` ``` ` or `~~~`).
        if !in_fence {
            if let Some((ch, len)) = detect_fence_open(trimmed) {
                in_fence = true;
                fence_char = ch;
                fence_len = len;
                md_buf.push(line.to_string());
                i += 1;
                continue;
            }
        } else {
            md_buf.push(line.to_string());
            if is_fence_close(trimmed, fence_char, fence_len) {
                in_fence = false;
            }
            i += 1;
            continue;
        }

        if is_blockquote_line(line) {
            let start = i;
            let mut quote_lines = Vec::new();
            while i < lines.len() && is_blockquote_line(lines[i]) {
                quote_lines.push(strip_blockquote_prefix(lines[i]));
                i += 1;
            }

            if let Some((kind, body)) = try_parse_callout(&quote_lines) {
                flush_md(&mut md_buf, &mut segments);
                segments.push(MarkdownSegment::Callout { kind, body });
            } else {
                for raw in &lines[start..i] {
                    md_buf.push((*raw).to_string());
                }
            }
            continue;
        }

        md_buf.push(line.to_string());
        i += 1;
    }

    flush_md(&mut md_buf, &mut segments);
    segments
}

fn detect_fence_open(trimmed: &str) -> Option<(char, usize)> {
    let first = trimmed.chars().next()?;
    if first != '`' && first != '~' {
        return None;
    }
    let count = trimmed.chars().take_while(|&c| c == first).count();
    if count >= 3 {
        Some((first, count))
    } else {
        None
    }
}

fn is_fence_close(trimmed: &str, ch: char, min_len: usize) -> bool {
    let count = trimmed.chars().take_while(|&c| c == ch).count();
    count >= min_len && trimmed[count..].trim().is_empty()
}

fn is_blockquote_line(line: &str) -> bool {
    line == ">" || line.starts_with("> ")
}

fn strip_blockquote_prefix(line: &str) -> String {
    if let Some(rest) = line.strip_prefix("> ") {
        rest.to_string()
    } else if line == ">" {
        String::new()
    } else {
        line.to_string()
    }
}

fn try_parse_callout(quote_lines: &[String]) -> Option<(CalloutKind, String)> {
    let first_non_empty = quote_lines.iter().find(|l| !l.trim().is_empty())?;
    let trimmed = first_non_empty.trim();
    if !trimmed.starts_with("[!") {
        return None;
    }
    let close_idx = trimmed.find(']')?;
    let tag = &trimmed[2..close_idx];
    let kind = CalloutKind::from_tag(tag)?;

    let mut body_lines = Vec::new();
    let mut skipped_header = false;
    for l in quote_lines {
        if !skipped_header && l.trim().starts_with("[!") {
            if let Some(idx) = l.find(']') {
                let rest = l[idx + 1..].trim();
                if !rest.is_empty() {
                    body_lines.push(rest.to_string());
                }
                skipped_header = true;
                continue;
            }
        }
        body_lines.push(l.clone());
    }

    while body_lines.first().is_some_and(|l| l.trim().is_empty()) {
        body_lines.remove(0);
    }
    while body_lines.last().is_some_and(|l| l.trim().is_empty()) {
        body_lines.pop();
    }

    Some((kind, body_lines.join("\n")))
}

/// Strips `<PROJECT_RADAR>...</PROJECT_RADAR>` wrapper if followed by user text,
/// matching `getUserMessageText()` in `app.js`.
pub fn extract_user_display_text(raw: &str) -> String {
    let lower = raw.to_ascii_lowercase();
    if let Some(start) = lower.find("<project_radar>") {
        if let Some(rel_end) = lower[start..].find("</project_radar>") {
            let end = start + rel_end + "</project_radar>".len();
            let before = raw[..start].trim();
            let after = raw[end..].trim();
            if !after.is_empty() || !before.is_empty() {
                if before.is_empty() {
                    return after.to_string();
                }
                if after.is_empty() {
                    return before.to_string();
                }
                return format!("{before}\n\n{after}");
            }
        }
    }
    raw.to_string()
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ActivityEntry {
    pub key: String,
    pub message_id: Option<i64>,
    pub classification: String,
    pub tool: String,
    pub full_tool: String,
    pub outcome: String,
    pub failed: bool,
    pub phase: String,
    pub call_id: Option<String>,
    pub formatted_input: String,
}

impl ActivityEntry {
    pub fn title(&self) -> String {
        if self.outcome.is_empty() {
            format!("{} · {}", self.classification, self.tool)
        } else {
            format!("{} · {} · {}", self.classification, self.tool, self.outcome)
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ActivityGroup {
    pub key: String,
    pub items: Vec<ActivityEntry>,
    pub latest_classification: String,
    pub latest_tool: String,
    pub any_failed: bool,
}

impl ActivityGroup {
    pub fn count(&self) -> usize {
        self.items.len()
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum TimelineEntry {
    Message(Message),
    Activity(ActivityEntry),
    ActivityGroup(ActivityGroup),
}

/// Extracts input payload from `ActivityItem` or `Message.raw`, matching `activity-ui.js`.
pub fn extract_activity_input(raw: Option<&Value>, item: Option<&ActivityItem>) -> Value {
    if let Some(act) = item {
        if !act.input.is_null() {
            return act.input.clone();
        }
    }
    let Some(raw_val) = raw else {
        return Value::Object(Default::default());
    };

    let parsed_owned;
    let obj_val = match raw_val {
        Value::String(s) => match serde_json::from_str::<Value>(s) {
            Ok(v) => {
                parsed_owned = v;
                &parsed_owned
            }
            Err(_) => return Value::String(s.clone()),
        },
        other => other,
    };

    if let Value::Object(map) = obj_val {
        let call = map.get("call").unwrap_or(obj_val);
        let payload = call
            .get("payload")
            .or_else(|| call.get("item"))
            .unwrap_or(call);
        if let Some(p_map) = payload.as_object() {
            if let Some(v) = p_map.get("arguments") {
                return v.clone();
            }
            if let Some(v) = p_map.get("input") {
                return v.clone();
            }
            if let Some(v) = p_map.get("command") {
                return serde_json::json!({ "command": v });
            }
            if let Some(v) = p_map.get("CommandLine") {
                return serde_json::json!({ "CommandLine": v });
            }
        }
        if let Some(params) = obj_val
            .get("step_update")
            .and_then(|v| v.get("tool_info"))
            .and_then(|v| v.get("parameters"))
        {
            return params.clone();
        }
        if let Some(ev_input) = obj_val.get("event").and_then(|v| v.get("input")) {
            return ev_input.clone();
        }
        let mut copy = map.clone();
        copy.remove("output");
        copy.remove("aggregated_output");
        copy.remove("result");
        copy.remove("raw_output");
        return Value::Object(copy);
    }

    obj_val.clone()
}

/// Formats `Tool: ...\nInput:\n...` matching `activity-ui.js`'s `formatToolAndInput()`.
pub fn format_activity_input(full_tool: &str, input: &Value) -> String {
    let tool_label = if full_tool.trim().is_empty() {
        "tool"
    } else {
        full_tool
    };
    let body = match input {
        Value::Null => "{}".to_string(),
        Value::String(s) if s.is_empty() => "{}".to_string(),
        Value::String(s) => match serde_json::from_str::<Value>(s) {
            Ok(parsed) => serde_json::to_string_pretty(&parsed).unwrap_or_else(|_| s.clone()),
            Err(_) => s.clone(),
        },
        other => serde_json::to_string_pretty(other).unwrap_or_else(|_| "{}".to_string()),
    };
    format!("Tool: {tool_label}\nInput:\n{body}")
}

fn build_activity_entry(msg: &Message, fallback_idx: usize) -> ActivityEntry {
    let item = msg.activity.as_ref();
    let classification = item
        .map(|a| {
            if !a.classification.is_empty() {
                a.classification.clone()
            } else if !a.category.is_empty() {
                a.category.clone()
            } else {
                "Tool".to_string()
            }
        })
        .unwrap_or_else(|| "Tool".to_string());
    let tool = item
        .map(|a| {
            if !a.tool.is_empty() {
                a.tool.clone()
            } else if !a.summary.is_empty() {
                a.summary.clone()
            } else {
                "tool".to_string()
            }
        })
        .unwrap_or_else(|| "tool".to_string());
    let full_tool = item
        .map(|a| {
            if !a.full_tool.is_empty() {
                a.full_tool.clone()
            } else if !a.tool.is_empty() {
                a.tool.clone()
            } else {
                tool.clone()
            }
        })
        .unwrap_or_else(|| tool.clone());
    let outcome = item.map(|a| a.outcome.clone()).unwrap_or_default();
    let failed = item.is_some_and(|a| a.failed);
    let phase = item.map(|a| a.phase.clone()).unwrap_or_default();
    let call_id = item
        .and_then(|a| a.call_id.clone())
        .filter(|c| !c.trim().is_empty());
    let input = extract_activity_input(msg.raw.as_ref(), item);
    let formatted_input = format_activity_input(&full_tool, &input);
    let key = msg
        .id
        .map(|id| format!("act-{id}"))
        .unwrap_or_else(|| format!("act-idx-{fallback_idx}"));

    ActivityEntry {
        key,
        message_id: msg.id,
        classification,
        tool,
        full_tool,
        outcome,
        failed,
        phase,
        call_id,
        formatted_input,
    }
}

/// Pairs adjacent `call` + `result` activity rows sharing a `call_id` and
/// collapses runs of >= 2 consecutive activities into `TimelineEntry::ActivityGroup`,
/// matching `activity-ui.js`'s `groupAdjacent()` & `processSegment()`.
pub fn group_timeline(messages: &[Message]) -> Vec<TimelineEntry> {
    let mut out = Vec::new();
    let mut segment: Vec<ActivityEntry> = Vec::new();

    let flush_segment = |seg: &mut Vec<ActivityEntry>, out: &mut Vec<TimelineEntry>| {
        if seg.is_empty() {
            return;
        }
        // Pair adjacent call + result sharing a non-empty call_id.
        let mut i = 0;
        while i + 1 < seg.len() {
            let can_pair = seg[i].call_id.is_some()
                && seg[i].call_id == seg[i + 1].call_id
                && seg[i].phase == "call"
                && seg[i + 1].phase == "result";
            if can_pair {
                let curr = seg.remove(i + 1);
                let prev = &mut seg[i];
                prev.failed = prev.failed || curr.failed;
                prev.phase = "result".to_string();
                if !curr.outcome.is_empty() {
                    prev.outcome = curr.outcome;
                }
                continue;
            }
            i += 1;
        }

        if seg.len() == 1 {
            out.push(TimelineEntry::Activity(seg.remove(0)));
        } else {
            let items = std::mem::take(seg);
            let latest = items.last().expect("non-empty activity group");
            let latest_classification = latest.classification.clone();
            let latest_tool = latest.tool.clone();
            let any_failed = items.iter().any(|item| item.failed);
            let first_key = items.first().map(|i| i.key.as_str()).unwrap_or("g");
            let last_key = latest.key.as_str();
            let key = format!("group-{first_key}-{last_key}-{}", items.len());
            out.push(TimelineEntry::ActivityGroup(ActivityGroup {
                key,
                items,
                latest_classification,
                latest_tool,
                any_failed,
            }));
        }
    };

    for (idx, msg) in messages.iter().enumerate() {
        if msg.role == "activity" {
            segment.push(build_activity_entry(msg, idx));
        } else {
            flush_segment(&mut segment, &mut out);
            out.push(TimelineEntry::Message(msg.clone()));
        }
    }
    flush_segment(&mut segment, &mut out);
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn make_activity(
        id: i64,
        classification: &str,
        tool: &str,
        phase: &str,
        call_id: Option<&str>,
        failed: bool,
        outcome: &str,
    ) -> Message {
        Message {
            id: Some(id),
            role: "activity".to_string(),
            text: String::new(),
            activity: Some(ActivityItem {
                classification: classification.to_string(),
                tool: tool.to_string(),
                full_tool: tool.to_string(),
                phase: phase.to_string(),
                call_id: call_id.map(str::to_string),
                failed,
                outcome: outcome.to_string(),
                input: json!({ "path": "src/main.rs" }),
                ..Default::default()
            }),
            ..Default::default()
        }
    }

    #[test]
    fn parses_all_five_github_callouts_and_preserves_surrounding_markdown() {
        let md = "\
Intro paragraph.

> [!NOTE]
> Useful context here.
> Second line.

> [!tip] Inline header text
> More tip details.

> [!IMPORTANT]
> Key requirement.

> [!WARNING]
> Watch out!

> [!CAUTION]
> Danger zone.

Outro paragraph.";

        let segs = parse_markdown_segments(md);
        assert_eq!(segs.len(), 7);
        assert_eq!(segs[0], MarkdownSegment::Markdown("Intro paragraph.".into()));
        assert_eq!(
            segs[1],
            MarkdownSegment::Callout {
                kind: CalloutKind::Note,
                body: "Useful context here.\nSecond line.".into()
            }
        );
        assert_eq!(
            segs[2],
            MarkdownSegment::Callout {
                kind: CalloutKind::Tip,
                body: "Inline header text\nMore tip details.".into()
            }
        );
        assert_eq!(
            segs[3],
            MarkdownSegment::Callout {
                kind: CalloutKind::Important,
                body: "Key requirement.".into()
            }
        );
        assert_eq!(
            segs[4],
            MarkdownSegment::Callout {
                kind: CalloutKind::Warning,
                body: "Watch out!".into()
            }
        );
        assert_eq!(
            segs[5],
            MarkdownSegment::Callout {
                kind: CalloutKind::Caution,
                body: "Danger zone.".into()
            }
        );
        assert_eq!(segs[6], MarkdownSegment::Markdown("Outro paragraph.".into()));
    }

    #[test]
    fn ignores_callout_syntax_inside_fenced_code_blocks_and_normal_quotes() {
        let md = "\
> Normal blockquote
> line two

```markdown
> [!NOTE]
> Inside code fence
```";
        let segs = parse_markdown_segments(md);
        assert_eq!(segs.len(), 1);
        match &segs[0] {
            MarkdownSegment::Markdown(s) => {
                assert!(s.contains("> Normal blockquote"));
                assert!(s.contains("> [!NOTE]"));
            }
            other => panic!("expected Markdown segment, got {other:?}"),
        }
    }

    #[test]
    fn pairs_call_and_result_with_same_call_id_and_groups_adjacent_activities() {
        let msgs = vec![
            Message {
                id: Some(1),
                role: "user".to_string(),
                text: "check files".to_string(),
                ..Default::default()
            },
            // Call + result pair with same call_id -> collapses to 1 activity
            make_activity(2, "Read", "read_file", "call", Some("c1"), false, ""),
            make_activity(3, "Read", "read_file", "result", Some("c1"), true, "ENOENT"),
            // Second distinct activity -> now 2 activities in segment -> ActivityGroup
            make_activity(4, "Command", "cargo test", "call", Some("c2"), false, ""),
            Message {
                id: Some(5),
                role: "assistant".to_string(),
                text: "Done".to_string(),
                ..Default::default()
            },
            // Single trailing activity stays ungrouped
            make_activity(6, "Git", "git status", "result", Some("c3"), false, "clean"),
        ];

        let timeline = group_timeline(&msgs);
        assert_eq!(timeline.len(), 4);
        assert!(matches!(timeline[0], TimelineEntry::Message(_)));
        match &timeline[1] {
            TimelineEntry::ActivityGroup(group) => {
                assert_eq!(group.count(), 2);
                assert!(group.any_failed);
                assert_eq!(group.latest_classification, "Command");
                assert_eq!(group.latest_tool, "cargo test");
                assert_eq!(group.items[0].phase, "result");
                assert!(group.items[0].failed);
                assert_eq!(group.items[0].outcome, "ENOENT");
            }
            other => panic!("expected ActivityGroup, got {other:?}"),
        }
        assert!(matches!(timeline[2], TimelineEntry::Message(_)));
        match &timeline[3] {
            TimelineEntry::Activity(entry) => {
                assert_eq!(entry.tool, "git status");
                assert!(!entry.failed);
            }
            other => panic!("expected single Activity, got {other:?}"),
        }
    }

    #[test]
    fn extracts_user_display_text_past_project_radar() {
        let raw = "<PROJECT_RADAR>\nProject: Demo\n</PROJECT_RADAR>\n\nFix the bug";
        assert_eq!(extract_user_display_text(raw), "Fix the bug");
        assert_eq!(extract_user_display_text("Plain prompt"), "Plain prompt");
    }

    #[test]
    fn formats_activity_input_from_raw_fallback() {
        let raw = json!({
            "call": {
                "payload": {
                    "CommandLine": "cargo test"
                }
            },
            "output": "ignored"
        });
        let extracted = extract_activity_input(Some(&raw), None);
        let formatted = format_activity_input("run_command", &extracted);
        assert!(formatted.starts_with("Tool: run_command\nInput:\n"));
        assert!(formatted.contains("\"CommandLine\": \"cargo test\""));
    }
}
