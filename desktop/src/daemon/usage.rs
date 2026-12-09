use crate::api::types::{AgentUsage, UsageSnapshot};
use chrono::{DateTime, Utc};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum UsageSeverity {
    Ok,
    Warn,
    Low,
    Unknown,
}

#[derive(Debug, Clone, PartialEq)]
pub struct UsageBasis {
    pub agent: String,
    pub agent_label: String,
    pub remaining_percent: Option<f64>,
    pub label: String,
    pub group_name: String,
    pub window_minutes: Option<i64>,
    pub resets_at: Option<String>,
    pub exceeded: bool,
    pub error: Option<String>,
    pub severity: UsageSeverity,
}

#[derive(Debug, Clone)]
struct CandidateWindow {
    group_name: String,
    key: String,
    label: String,
    remaining_percent: f64,
    window_minutes: Option<i64>,
    resets_at: Option<String>,
    exceeded: bool,
}

pub fn severity_for_percent(remaining: Option<f64>) -> UsageSeverity {
    match remaining {
        None => UsageSeverity::Unknown,
        Some(v) if !v.is_finite() => UsageSeverity::Unknown,
        Some(v) if v <= 10.0 => UsageSeverity::Low,
        Some(v) if v <= 30.0 => UsageSeverity::Warn,
        Some(_) => UsageSeverity::Ok,
    }
}

pub fn relative(iso: &str, now: DateTime<Utc>) -> String {
    let Ok(parsed) = DateTime::parse_from_rfc3339(iso.trim()) else {
        return String::new();
    };
    let time = parsed.with_timezone(&Utc);
    let secs = (now - time).num_seconds().max(0);
    if secs < 45 {
        return "just now".to_string();
    }
    let minutes = (secs as f64 / 60.0).round() as i64;
    if minutes < 60 {
        return format!("{minutes}m ago");
    }
    let hours = (minutes as f64 / 60.0).round() as i64;
    if hours < 24 {
        format!("{hours}h ago")
    } else {
        let days = (hours as f64 / 24.0).round() as i64;
        format!("{days}d ago")
    }
}

pub fn countdown(iso: &str, now: DateTime<Utc>) -> String {
    let Ok(parsed) = DateTime::parse_from_rfc3339(iso.trim()) else {
        return String::new();
    };
    let time = parsed.with_timezone(&Utc);
    let diff_ms = (time - now).num_milliseconds();
    let minutes = (diff_ms as f64 / 60_000.0).ceil() as i64;
    if minutes <= 0 {
        return "reset now".to_string();
    }
    let days = minutes / 1440;
    let hours = (minutes % 1440) / 60;
    let rest = minutes % 60;
    if days > 0 {
        if hours > 0 {
            format!("{days}d {hours}h")
        } else {
            format!("{days}d")
        }
    } else if hours > 0 {
        if rest > 0 {
            format!("{hours}h {rest}m")
        } else {
            format!("{hours}h")
        }
    } else {
        format!("{rest}m")
    }
}

fn is_five_hour_label(label: &str) -> bool {
    let lower = label.to_ascii_lowercase();
    let bytes = lower.as_bytes();
    for (idx, &b) in bytes.iter().enumerate() {
        if b == b'5' {
            let mut cursor = idx + 1;
            while cursor < bytes.len() && bytes[cursor].is_ascii_whitespace() {
                cursor += 1;
            }
            if cursor < bytes.len() && bytes[cursor] == b'-' {
                cursor += 1;
                while cursor < bytes.len() && bytes[cursor].is_ascii_whitespace() {
                    cursor += 1;
                }
            }
            if lower[cursor..].starts_with("hour") || lower[cursor..].starts_with('h') {
                return true;
            }
        }
    }
    false
}

pub fn get_agent_window_basis(entry: &AgentUsage, model: Option<&str>) -> Option<UsageBasis> {
    let mut windows = Vec::new();
    for group in &entry.groups {
        for win in &group.windows {
            if let Some(rem) = win.remaining_percent.filter(|v| v.is_finite()) {
                windows.push(CandidateWindow {
                    group_name: group.name.clone(),
                    key: win.key.clone(),
                    label: win.label.clone(),
                    remaining_percent: rem.clamp(0.0, 100.0),
                    window_minutes: win.window_minutes,
                    resets_at: win.resets_at.clone(),
                    exceeded: win.exceeded,
                });
            }
        }
    }
    if windows.is_empty() {
        return None;
    }

    let mut pool = windows;
    if let Some(m) = model.map(str::trim).filter(|s| !s.is_empty()) {
        let lower_model = m.to_ascii_lowercase();
        let matched: Vec<CandidateWindow> = pool
            .iter()
            .filter(|w| {
                let g = w.group_name.to_ascii_lowercase();
                if lower_model.contains("claude") || lower_model.contains("gpt") {
                    g.contains("claude") || g.contains("gpt")
                } else if lower_model.contains("gemini") {
                    g.contains("gemini")
                } else {
                    false
                }
            })
            .cloned()
            .collect();
        if !matched.is_empty() {
            pool = matched;
        }
    }

    let five_hour: Vec<CandidateWindow> = pool
        .iter()
        .filter(|w| {
            w.key == "5h"
                || is_five_hour_label(&w.label)
                || w.window_minutes.is_some_and(|mins| mins <= 300)
        })
        .cloned()
        .collect();

    let mut candidates = if !five_hour.is_empty() {
        five_hour
    } else {
        pool
    };

    candidates.sort_by(|a, b| {
        let dur_a = a.window_minutes.unwrap_or(999_999);
        let dur_b = b.window_minutes.unwrap_or(999_999);
        dur_a.cmp(&dur_b).then_with(|| {
            a.remaining_percent
                .partial_cmp(&b.remaining_percent)
                .unwrap_or(std::cmp::Ordering::Equal)
        })
    });

    let chosen = candidates.into_iter().next()?;
    let agent_label = if entry.label.is_empty() {
        entry.agent.clone()
    } else {
        entry.label.clone()
    };
    Some(UsageBasis {
        agent: entry.agent.clone(),
        agent_label,
        remaining_percent: Some(chosen.remaining_percent),
        label: chosen.label,
        group_name: chosen.group_name,
        window_minutes: chosen.window_minutes,
        resets_at: chosen.resets_at,
        exceeded: chosen.exceeded,
        error: None,
        severity: severity_for_percent(Some(chosen.remaining_percent)),
    })
}

pub fn get_indicator(
    snapshot: &UsageSnapshot,
    agent: &str,
    model: Option<&str>,
) -> Option<UsageBasis> {
    let normalized = if agent == "cmdc" { "cmd" } else { agent };
    let entry = snapshot.agents.iter().find(|a| a.agent == normalized)?;
    let agent_label = if entry.label.is_empty() {
        normalized.to_string()
    } else {
        entry.label.clone()
    };
    if !entry.ok {
        return Some(UsageBasis {
            agent: normalized.to_string(),
            agent_label,
            remaining_percent: None,
            label: String::new(),
            group_name: String::new(),
            window_minutes: None,
            resets_at: None,
            exceeded: false,
            error: Some(if entry.error.is_empty() {
                "Usage is unavailable.".to_string()
            } else {
                entry.error.clone()
            }),
            severity: UsageSeverity::Unknown,
        });
    }
    get_agent_window_basis(entry, model)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::api::types::{UsageGroup, UsageWindow};
    use chrono::TimeZone as _;

    #[test]
    fn basis_prefers_5h_window_and_filters_by_model_family() {
        let entry = AgentUsage {
            agent: "agy".to_string(),
            label: "Antigravity".to_string(),
            ok: true,
            groups: vec![
                UsageGroup {
                    name: "Gemini 3.8".to_string(),
                    windows: vec![UsageWindow {
                        key: "5h".to_string(),
                        label: "5-hour".to_string(),
                        remaining_percent: Some(85.0),
                        window_minutes: Some(300),
                        ..Default::default()
                    }],
                },
                UsageGroup {
                    name: "Claude / GPT".to_string(),
                    windows: vec![
                        UsageWindow {
                            key: "weekly".to_string(),
                            label: "Weekly".to_string(),
                            remaining_percent: Some(90.0),
                            window_minutes: Some(10080),
                            ..Default::default()
                        },
                        UsageWindow {
                            key: "5h".to_string(),
                            label: "5-hour".to_string(),
                            remaining_percent: Some(25.0),
                            window_minutes: Some(300),
                            ..Default::default()
                        },
                    ],
                },
            ],
            ..Default::default()
        };

        let snapshot = UsageSnapshot {
            agents: vec![entry],
            fetched_at: None,
        };

        let claude = get_indicator(&snapshot, "agy", Some("claude-sonnet-4-6")).expect("basis");
        assert_eq!(claude.remaining_percent, Some(25.0));
        assert_eq!(claude.group_name, "Claude / GPT");
        assert_eq!(claude.severity, UsageSeverity::Warn);

        let gemini = get_indicator(&snapshot, "agy", Some("gemini-3.8-flash-high")).expect("basis");
        assert_eq!(gemini.remaining_percent, Some(85.0));
        assert_eq!(gemini.severity, UsageSeverity::Ok);
    }

    #[test]
    fn indicator_handles_cmdc_alias_and_error_entry() {
        let snapshot = UsageSnapshot {
            agents: vec![AgentUsage {
                agent: "cmd".to_string(),
                label: "Command Code".to_string(),
                ok: false,
                error: "Not signed in".to_string(),
                ..Default::default()
            }],
            fetched_at: None,
        };
        let basis = get_indicator(&snapshot, "cmdc", None).expect("error basis");
        assert_eq!(basis.agent, "cmd");
        assert_eq!(basis.remaining_percent, None);
        assert_eq!(basis.severity, UsageSeverity::Unknown);
        assert_eq!(basis.error.as_deref(), Some("Not signed in"));
    }

    #[test]
    fn countdown_and_relative_formatting_match_usage_ui() {
        let now = Utc.with_ymd_and_hms(2026, 11, 20, 12, 0, 0).unwrap();
        assert_eq!(relative("2026-11-20T11:59:30Z", now), "just now");
        assert_eq!(relative("2026-11-20T11:55:00Z", now), "5m ago");
        assert_eq!(relative("2026-11-20T09:00:00Z", now), "3h ago");
        assert_eq!(relative("2026-11-18T12:00:00Z", now), "2d ago");

        assert_eq!(countdown("2026-11-20T11:59:00Z", now), "reset now");
        assert_eq!(countdown("2026-11-20T12:45:00Z", now), "45m");
        assert_eq!(countdown("2026-11-20T14:30:00Z", now), "2h 30m");
        assert_eq!(countdown("2026-11-21T15:00:00Z", now), "1d 3h");
    }

    #[test]
    fn severity_thresholds() {
        assert_eq!(severity_for_percent(None), UsageSeverity::Unknown);
        assert_eq!(severity_for_percent(Some(0.0)), UsageSeverity::Low);
        assert_eq!(severity_for_percent(Some(10.0)), UsageSeverity::Low);
        assert_eq!(severity_for_percent(Some(10.1)), UsageSeverity::Warn);
        assert_eq!(severity_for_percent(Some(30.0)), UsageSeverity::Warn);
        assert_eq!(severity_for_percent(Some(30.1)), UsageSeverity::Ok);
    }
}
