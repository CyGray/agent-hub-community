use crate::config::default_config_path;
use std::fs::{self, File, OpenOptions};
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use tracing_subscriber::EnvFilter;
use tracing_subscriber::layer::SubscriberExt as _;
use tracing_subscriber::util::SubscriberInitExt as _;

const MAX_LOG_BYTES: u64 = 5 * 1024 * 1024;

/// `logs/agent-hub-desktop.log` next to `config.toml`.
pub fn default_log_path() -> PathBuf {
    default_config_path()
        .parent()
        .map(Path::to_path_buf)
        .unwrap_or_default()
        .join("logs")
        .join("agent-hub-desktop.log")
}

/// Moves an oversized log to `<name>.1` (replacing any previous one) so it starts fresh.
fn rotate_if_large(path: &Path, max_bytes: u64) {
    let too_big = fs::metadata(path).is_ok_and(|meta| meta.len() > max_bytes);
    if !too_big {
        return;
    }
    let mut rotated = path.as_os_str().to_os_string();
    rotated.push(".1");
    let rotated = PathBuf::from(rotated);
    let _ = fs::remove_file(&rotated);
    let _ = fs::rename(path, &rotated);
}

fn open_log_file(path: &Path) -> std::io::Result<File> {
    if let Some(dir) = path.parent() {
        fs::create_dir_all(dir)?;
    }
    rotate_if_large(path, MAX_LOG_BYTES);
    OpenOptions::new().create(true).append(true).open(path)
}

/// Installs the global tracing subscriber: stdout plus a log file. Never panics; if the file
/// cannot be opened only stdout is used.
pub fn init() {
    let filter =
        EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info"));
    let stdout_layer = tracing_subscriber::fmt::layer();
    let file_layer = match open_log_file(&default_log_path()) {
        Ok(file) => Some(
            tracing_subscriber::fmt::layer()
                .with_ansi(false)
                .with_writer(Mutex::new(file)),
        ),
        Err(err) => {
            eprintln!("could not open log file: {err}");
            None
        }
    };
    let _ = tracing_subscriber::registry()
        .with(filter)
        .with(stdout_layer)
        .with(file_layer)
        .try_init();
    tracing::info!(version = env!("CARGO_PKG_VERSION"), "agent-hub-desktop starting");
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_dir(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "agent-hub-log-test-{name}-{}",
            uuid::Uuid::new_v4()
        ));
        fs::create_dir_all(&dir).expect("create temp dir");
        dir
    }

    #[test]
    fn log_path_sits_under_config_dir_logs() {
        let path = default_log_path();
        assert!(path.ends_with(Path::new("logs").join("agent-hub-desktop.log")));
        assert_eq!(
            path.parent().and_then(Path::parent),
            default_config_path().parent()
        );
    }

    #[test]
    fn oversized_log_is_rotated_and_small_log_is_kept() {
        let dir = temp_dir("rotate");
        let log = dir.join("agent-hub-desktop.log");
        let rotated = dir.join("agent-hub-desktop.log.1");

        fs::write(&log, b"small").expect("write");
        rotate_if_large(&log, 10);
        assert!(log.exists() && !rotated.exists());

        fs::write(&log, b"definitely larger than ten bytes").expect("write");
        fs::write(&rotated, b"stale").expect("write stale");
        rotate_if_large(&log, 10);
        assert!(!log.exists());
        assert_eq!(
            fs::read(&rotated).expect("read rotated"),
            b"definitely larger than ten bytes"
        );

        let file = open_log_file(&log).expect("reopen after rotation");
        drop(file);
        assert!(log.exists());
        let _ = fs::remove_dir_all(&dir);
    }
}
