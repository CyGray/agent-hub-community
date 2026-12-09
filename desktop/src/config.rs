use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::fmt;
use std::fs;
use std::io::Write as _;
use std::path::{Path, PathBuf};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(rename_all = "lowercase")]
pub enum ThemePreference {
    #[default]
    System,
    Dark,
    Light,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(rename_all = "lowercase")]
pub enum SortMode {
    #[default]
    Tasks,
    Recent,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default)]
pub struct AppConfig {
    pub hub_url: String,
    pub ssh_target: String,
    pub auto_ssh_tunnel: bool,
    pub tunnel_remote_port: Option<u16>,
    pub hotkey: String,
    pub voice_hotkey: String,
    pub theme: ThemePreference,
    pub launch_at_login: bool,
    pub last_conversation_id: Option<String>,
    pub sort_mode: SortMode,
    pub seen_done_stamps: HashMap<String, String>,
    pub sidebar_projects_open: bool,
    pub sidebar_expanded_projects: Vec<String>,
}

impl Default for AppConfig {
    fn default() -> Self {
        Self {
            hub_url: String::new(),
            ssh_target: String::new(),
            auto_ssh_tunnel: true,
            tunnel_remote_port: None,
            hotkey: "Ctrl+Alt+Space".to_string(),
            voice_hotkey: "Ctrl+Shift+M".to_string(),
            theme: ThemePreference::System,
            launch_at_login: false,
            last_conversation_id: None,
            sort_mode: SortMode::Tasks,
            seen_done_stamps: HashMap::new(),
            sidebar_projects_open: false,
            sidebar_expanded_projects: Vec::new(),
        }
    }
}

#[derive(Debug)]
pub enum ConfigError {
    Io(std::io::Error),
    TomlDeserialize(toml::de::Error),
    TomlSerialize(toml::ser::Error),
}

impl fmt::Display for ConfigError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Io(err) => write!(f, "config I/O error: {err}"),
            Self::TomlDeserialize(err) => write!(f, "invalid config TOML: {err}"),
            Self::TomlSerialize(err) => write!(f, "failed to serialize config TOML: {err}"),
        }
    }
}

impl std::error::Error for ConfigError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            Self::Io(err) => Some(err),
            Self::TomlDeserialize(err) => Some(err),
            Self::TomlSerialize(err) => Some(err),
        }
    }
}

impl From<std::io::Error> for ConfigError {
    fn from(value: std::io::Error) -> Self {
        Self::Io(value)
    }
}

impl From<toml::de::Error> for ConfigError {
    fn from(value: toml::de::Error) -> Self {
        Self::TomlDeserialize(value)
    }
}

impl From<toml::ser::Error> for ConfigError {
    fn from(value: toml::ser::Error) -> Self {
        Self::TomlSerialize(value)
    }
}

pub fn normalize_hub_url(url: &str) -> String {
    url.trim().trim_end_matches('/').to_string()
}

pub fn default_config_path() -> PathBuf {
    #[cfg(windows)]
    {
        if let Some(appdata) = std::env::var_os("APPDATA").filter(|v| !v.is_empty()) {
            return PathBuf::from(appdata)
                .join("agent-hub-desktop")
                .join("config.toml");
        }
        if let Some(profile) = std::env::var_os("USERPROFILE").filter(|v| !v.is_empty()) {
            return PathBuf::from(profile)
                .join("AppData")
                .join("Roaming")
                .join("agent-hub-desktop")
                .join("config.toml");
        }
        PathBuf::from("agent-hub-desktop").join("config.toml")
    }

    #[cfg(not(windows))]
    {
        if let Some(xdg) = std::env::var_os("XDG_CONFIG_HOME").filter(|v| !v.is_empty()) {
            return PathBuf::from(xdg)
                .join("agent-hub-desktop")
                .join("config.toml");
        }
        if let Some(home) = std::env::var_os("HOME").filter(|v| !v.is_empty()) {
            return PathBuf::from(home)
                .join(".config")
                .join("agent-hub-desktop")
                .join("config.toml");
        }
        PathBuf::from("agent-hub-desktop").join("config.toml")
    }
}

impl AppConfig {
    pub fn normalized(&self) -> Self {
        let mut copy = self.clone();
        copy.normalize_in_place();
        copy
    }

    pub fn normalize_in_place(&mut self) {
        self.hub_url = normalize_hub_url(&self.hub_url);
        self.ssh_target = self.ssh_target.trim().to_string();
        if self.tunnel_remote_port == Some(0) {
            self.tunnel_remote_port = None;
        }
        if self.hotkey.trim().is_empty() {
            self.hotkey = "Ctrl+Alt+Space".to_string();
        } else {
            self.hotkey = self.hotkey.trim().to_string();
        }
        if self.voice_hotkey.trim().is_empty() {
            self.voice_hotkey = "Ctrl+Shift+M".to_string();
        } else {
            self.voice_hotkey = self.voice_hotkey.trim().to_string();
        }
        if let Some(last) = &self.last_conversation_id {
            let trimmed = last.trim();
            if trimmed.is_empty() {
                self.last_conversation_id = None;
            } else if trimmed.len() != last.len() {
                self.last_conversation_id = Some(trimmed.to_string());
            }
        }
        let mut seen_projects = std::collections::HashSet::new();
        self.sidebar_expanded_projects = self
            .sidebar_expanded_projects
            .iter()
            .map(|id| id.trim())
            .filter(|id| !id.is_empty() && seen_projects.insert((*id).to_string()))
            .map(str::to_string)
            .collect();
    }

    pub fn load() -> Result<Self, ConfigError> {
        Self::load_from(&default_config_path())
    }

    pub fn save(&self) -> Result<(), ConfigError> {
        self.save_to(&default_config_path())
    }

    pub fn load_from(path: &Path) -> Result<Self, ConfigError> {
        match fs::read_to_string(path) {
            Ok(raw) => {
                let mut cfg: Self = toml::from_str(&raw)?;
                cfg.normalize_in_place();
                Ok(cfg)
            }
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => Ok(Self::default()),
            Err(err) => Err(ConfigError::Io(err)),
        }
    }

    pub fn save_to(&self, path: &Path) -> Result<(), ConfigError> {
        let normalized = self.normalized();
        let encoded = toml::to_string_pretty(&normalized)?;
        if let Some(parent) = path.parent().filter(|p| !p.as_os_str().is_empty()) {
            fs::create_dir_all(parent)?;
        }

        let file_name = path
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("config.toml");
        let tmp_name = format!(".{file_name}.tmp.{}", uuid::Uuid::new_v4());
        let tmp_path = match path.parent() {
            Some(parent) if !parent.as_os_str().is_empty() => parent.join(tmp_name),
            _ => PathBuf::from(tmp_name),
        };

        let write_result = (|| -> Result<(), std::io::Error> {
            let mut file = fs::File::create(&tmp_path)?;
            file.write_all(encoded.as_bytes())?;
            file.sync_all()?;
            drop(file);
            fs::rename(&tmp_path, path)?;
            Ok(())
        })();

        if write_result.is_err() {
            let _ = fs::remove_file(&tmp_path);
        }
        write_result?;
        Ok(())
    }

    pub fn mark_seen(&mut self, task_id: &str, stamp: &str) -> bool {
        if task_id.is_empty() || stamp.is_empty() {
            return false;
        }
        if self.seen_done_stamps.get(task_id).map(String::as_str) == Some(stamp) {
            return false;
        }
        self.seen_done_stamps
            .insert(task_id.to_string(), stamp.to_string());
        true
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_dir(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "agent-hub-config-test-{name}-{}",
            uuid::Uuid::new_v4()
        ));
        fs::create_dir_all(&dir).expect("create temp dir");
        dir
    }

    #[test]
    fn missing_config_returns_defaults() {
        let dir = temp_dir("missing");
        let path = dir.join("config.toml");
        let cfg = AppConfig::load_from(&path).expect("load missing");
        assert_eq!(cfg, AppConfig::default());
        assert_eq!(cfg.hotkey, "Ctrl+Alt+Space");
        assert_eq!(cfg.voice_hotkey, "Ctrl+Shift+M");
        assert!(cfg.auto_ssh_tunnel);
        assert_eq!(cfg.tunnel_remote_port, None);
        assert_eq!(cfg.theme, ThemePreference::System);
        assert_eq!(cfg.sort_mode, SortMode::Tasks);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn save_and_load_roundtrip_and_trims_hub_url() {
        let dir = temp_dir("roundtrip");
        let path = dir.join("nested").join("config.toml");
        let mut cfg = AppConfig {
            hub_url: "  https://hub.example.ts.net///  ".to_string(),
            ssh_target: "operator@hub".to_string(),
            auto_ssh_tunnel: false,
            tunnel_remote_port: Some(18787),
            hotkey: "Ctrl+Alt+H".to_string(),
            voice_hotkey: "Ctrl+Shift+V".to_string(),
            theme: ThemePreference::Dark,
            launch_at_login: true,
            last_conversation_id: Some("task-123".to_string()),
            sort_mode: SortMode::Recent,
            seen_done_stamps: HashMap::new(),
            sidebar_projects_open: true,
            sidebar_expanded_projects: vec![
                "proj-a".to_string(),
                "  proj-a  ".to_string(),
                "".to_string(),
                "proj-b".to_string(),
            ],
        };
        assert!(cfg.mark_seen("task-1", "2026-11-20T00:00:00Z"));
        assert!(!cfg.mark_seen("task-1", "2026-11-20T00:00:00Z"));

        cfg.save_to(&path).expect("save config");
        let loaded = AppConfig::load_from(&path).expect("load config");
        assert_eq!(loaded.hub_url, "https://hub.example.ts.net");
        assert_eq!(loaded.ssh_target, "operator@hub");
        assert!(!loaded.auto_ssh_tunnel);
        assert_eq!(loaded.tunnel_remote_port, Some(18787));
        assert_eq!(loaded.hotkey, "Ctrl+Alt+H");
        assert_eq!(loaded.voice_hotkey, "Ctrl+Shift+V");
        assert_eq!(loaded.theme, ThemePreference::Dark);
        assert!(loaded.launch_at_login);
        assert_eq!(loaded.last_conversation_id.as_deref(), Some("task-123"));
        assert_eq!(loaded.sort_mode, SortMode::Recent);
        assert!(loaded.sidebar_projects_open);
        assert_eq!(
            loaded.sidebar_expanded_projects,
            vec!["proj-a".to_string(), "proj-b".to_string()]
        );
        assert_eq!(
            loaded.seen_done_stamps.get("task-1").map(String::as_str),
            Some("2026-11-20T00:00:00Z")
        );

        // Overwrite atomically and confirm no temp files remain.
        let mut updated = loaded.clone();
        updated.theme = ThemePreference::Light;
        updated.save_to(&path).expect("overwrite config");
        let reloaded = AppConfig::load_from(&path).expect("reload config");
        assert_eq!(reloaded.theme, ThemePreference::Light);

        let entries: Vec<_> = fs::read_dir(path.parent().unwrap())
            .unwrap()
            .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
            .collect();
        assert_eq!(entries, vec!["config.toml".to_string()]);

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn partial_toml_uses_defaults_for_missing_fields() {
        let dir = temp_dir("partial");
        let path = dir.join("config.toml");
        fs::write(&path, "hub_url = \"https://example.ts.net/\"\n").expect("write partial");
        let loaded = AppConfig::load_from(&path).expect("load partial");
        assert_eq!(loaded.hub_url, "https://example.ts.net");
        assert!(loaded.auto_ssh_tunnel);
        assert_eq!(loaded.tunnel_remote_port, None);
        assert_eq!(loaded.hotkey, "Ctrl+Alt+Space");
        assert_eq!(loaded.voice_hotkey, "Ctrl+Shift+M");
        assert_eq!(loaded.theme, ThemePreference::System);
        assert_eq!(loaded.sort_mode, SortMode::Tasks);
        assert!(!loaded.sidebar_projects_open);
        assert!(loaded.sidebar_expanded_projects.is_empty());
        let _ = fs::remove_dir_all(&dir);
    }
}
