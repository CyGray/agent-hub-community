use crate::api::types::DesktopReleaseInfo;
use crate::api::{HubClient, HubError};
use futures_util::StreamExt as _;
use sha2::{Digest, Sha256};
use std::cmp::Ordering;
use std::fmt;
use std::fs;
use std::io::Write as _;
use std::path::{Path, PathBuf};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UpdateCheck {
    pub current_version: String,
    pub latest: DesktopReleaseInfo,
    pub update_available: bool,
}

#[derive(Debug)]
pub enum UpdateError {
    Hub(HubError),
    NotAvailable,
    InvalidManifest(String),
    Io(std::io::Error),
    SizeMismatch { expected: u64, actual: u64 },
    HashMismatch { expected: String, actual: String },
}

impl fmt::Display for UpdateError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Hub(err) => write!(f, "{err}"),
            Self::NotAvailable => write!(f, "no desktop release is available"),
            Self::InvalidManifest(msg) => write!(f, "invalid release manifest: {msg}"),
            Self::Io(err) => write!(f, "updater I/O error: {err}"),
            Self::SizeMismatch { expected, actual } => {
                write!(f, "download size mismatch: expected {expected} bytes, got {actual}")
            }
            Self::HashMismatch { expected, actual } => {
                write!(f, "SHA-256 verification failed: expected {expected}, got {actual}")
            }
        }
    }
}

impl std::error::Error for UpdateError {}

impl From<HubError> for UpdateError {
    fn from(value: HubError) -> Self {
        Self::Hub(value)
    }
}

impl From<std::io::Error> for UpdateError {
    fn from(value: std::io::Error) -> Self {
        Self::Io(value)
    }
}

pub fn parse_semver(raw: &str) -> Option<(u64, u64, u64, Option<String>)> {
    let trimmed = raw.trim().strip_prefix('v').unwrap_or(raw.trim());
    if trimmed.is_empty() {
        return None;
    }
    let core_and_build = trimmed.split('+').next().unwrap_or(trimmed);
    let (core, pre) = match core_and_build.split_once('-') {
        Some((c, p)) => (c, Some(p.to_string())),
        None => (core_and_build, None),
    };
    let mut parts = core.split('.');
    let major = parts.next()?.parse::<u64>().ok()?;
    let minor = parts.next().unwrap_or("0").parse::<u64>().ok()?;
    let patch = parts.next().unwrap_or("0").parse::<u64>().ok()?;
    if parts.next().is_some() {
        return None;
    }
    Some((major, minor, patch, pre))
}

pub fn compare_semver(current: &str, candidate: &str) -> Ordering {
    match (parse_semver(current), parse_semver(candidate)) {
        (Some((maj_a, min_a, pat_a, pre_a)), Some((maj_b, min_b, pat_b, pre_b))) => {
            (maj_a, min_a, pat_a)
                .cmp(&(maj_b, min_b, pat_b))
                .then_with(|| match (pre_a, pre_b) {
                    (None, None) => Ordering::Equal,
                    (None, Some(_)) => Ordering::Greater,
                    (Some(_), None) => Ordering::Less,
                    (Some(a), Some(b)) => a.cmp(&b),
                })
        }
        _ => current.trim().cmp(candidate.trim()),
    }
}

pub fn is_newer_version(current: &str, candidate: &str) -> bool {
    compare_semver(current, candidate) == Ordering::Less
}

pub fn current_version() -> &'static str {
    env!("CARGO_PKG_VERSION")
}

/// Hubs that predate `/api/desktop/latest` answer 404; that means "no desktop build published".
fn release_info_or_unavailable(
    res: Result<DesktopReleaseInfo, HubError>,
) -> Result<DesktopReleaseInfo, HubError> {
    match res {
        Err(HubError::Http { status: 404, .. }) => Ok(DesktopReleaseInfo::default()),
        other => other,
    }
}

pub async fn check_for_update(client: &HubClient) -> Result<UpdateCheck, HubError> {
    let latest = release_info_or_unavailable(client.get_desktop_latest().await)?;
    let current = current_version().to_string();
    let update_available = latest.available
        && latest
            .version
            .as_deref()
            .is_some_and(|v| is_newer_version(&current, v));
    Ok(UpdateCheck {
        current_version: current,
        latest,
        update_available,
    })
}

fn validate_sha256_hex(raw: &str) -> Result<String, UpdateError> {
    let normalized = raw.trim().to_ascii_lowercase();
    if normalized.len() != 64 || !normalized.chars().all(|c| c.is_ascii_hexdigit()) {
        return Err(UpdateError::InvalidManifest(
            "missing or invalid sha256 digest".to_string(),
        ));
    }
    Ok(normalized)
}

fn is_safe_filename(name: &str) -> bool {
    !name.is_empty()
        && name != "."
        && name != ".."
        && !name.contains('/')
        && !name.contains('\\')
        && !name.contains('\0')
}

pub fn verify_bytes_digest(bytes: &[u8], expected_sha256: &str) -> Result<(), UpdateError> {
    let expected = validate_sha256_hex(expected_sha256)?;
    let mut hasher = Sha256::new();
    hasher.update(bytes);
    let actual = hex::encode(hasher.finalize());
    if actual != expected {
        return Err(UpdateError::HashMismatch { expected, actual });
    }
    Ok(())
}

pub async fn download_and_verify(
    client: &HubClient,
    info: &DesktopReleaseInfo,
    dest_dir: &Path,
) -> Result<PathBuf, UpdateError> {
    if !info.available {
        return Err(UpdateError::NotAvailable);
    }
    let expected_sha = validate_sha256_hex(info.sha256.as_deref().unwrap_or(""))?;
    let filename = info
        .filename
        .as_deref()
        .filter(|n| is_safe_filename(n))
        .unwrap_or("agent-hub-desktop.exe");

    fs::create_dir_all(dest_dir)?;
    let tmp_path = dest_dir.join(format!(".{filename}.download.{}", uuid::Uuid::new_v4()));
    let staged_path = dest_dir.join(format!("{filename}.staged"));

    let stream_res = (|| async {
        let resp = client.get_bytes_stream("/api/desktop/download").await?;
        let mut stream = resp.bytes_stream();
        let mut file = fs::File::create(&tmp_path)?;
        let mut hasher = Sha256::new();
        let mut total: u64 = 0;

        while let Some(chunk) = stream.next().await {
            let data = chunk.map_err(|err| HubError::Network(err.to_string()))?;
            file.write_all(&data)?;
            hasher.update(&data);
            total = total.saturating_add(data.len() as u64);
        }
        file.sync_all()?;
        drop(file);

        if let Some(expected_size) = info.size.filter(|&s| s > 0) {
            if total != expected_size {
                return Err(UpdateError::SizeMismatch {
                    expected: expected_size,
                    actual: total,
                });
            }
        }
        let actual_sha = hex::encode(hasher.finalize());
        if actual_sha != expected_sha {
            return Err(UpdateError::HashMismatch {
                expected: expected_sha,
                actual: actual_sha,
            });
        }
        fs::rename(&tmp_path, &staged_path)?;
        Ok(staged_path.clone())
    })()
    .await;

    if stream_res.is_err() {
        let _ = fs::remove_file(&tmp_path);
    }
    stream_res
}

/// Command-line flag the relaunched exe receives after an in-place update.
pub const AFTER_UPDATE_FLAG: &str = "--after-update";

/// Where verified downloads are staged before they are swapped in.
pub fn update_staging_dir() -> PathBuf {
    if let Some(local_app) = std::env::var_os("LOCALAPPDATA").filter(|v| !v.is_empty()) {
        return PathBuf::from(local_app)
            .join("agent-hub-desktop")
            .join("updates");
    }
    std::env::temp_dir().join("agent-hub-desktop-updates")
}

fn with_suffix(path: &Path, suffix: &str) -> PathBuf {
    let mut raw = path.as_os_str().to_os_string();
    raw.push(suffix);
    PathBuf::from(raw)
}

fn sha256_file(path: &Path) -> Result<String, UpdateError> {
    let mut file = fs::File::open(path)?;
    let mut hasher = Sha256::new();
    std::io::copy(&mut file, &mut hasher)?;
    Ok(hex::encode(hasher.finalize()))
}

/// Replaces `target` with the verified `staged` exe, even while `target` is the running process.
///
/// Windows refuses to overwrite or delete a running image but does allow renaming it, so the
/// running exe is moved aside to `<target>.old` and the new one renamed into its place. Nothing
/// waits for this process to exit, so a slow shutdown or an early relaunch cannot lose the update.
/// On any failure the original exe is left (or put back) where it was.
pub fn swap_in_place(
    staged: &Path,
    target: &Path,
    expected_sha256: &str,
) -> Result<PathBuf, UpdateError> {
    let expected = validate_sha256_hex(expected_sha256)?;
    let incoming = with_suffix(target, ".new");
    let _ = fs::remove_file(&incoming);
    // The staging dir may be on another volume than the install dir; fall back to a copy.
    if fs::rename(staged, &incoming).is_err() {
        fs::copy(staged, &incoming)?;
        let _ = fs::remove_file(staged);
    }
    let actual = match sha256_file(&incoming) {
        Ok(actual) => actual,
        Err(err) => {
            let _ = fs::remove_file(&incoming);
            return Err(err);
        }
    };
    if actual != expected {
        let _ = fs::remove_file(&incoming);
        return Err(UpdateError::HashMismatch { expected, actual });
    }

    // A previous `.old` can still be locked if an older instance is slow to exit.
    let mut retired = with_suffix(target, ".old");
    if retired.exists() && fs::remove_file(&retired).is_err() {
        retired = with_suffix(target, &format!(".old-{}", uuid::Uuid::new_v4().simple()));
    }
    if let Err(err) = fs::rename(target, &retired) {
        let _ = fs::remove_file(&incoming);
        return Err(err.into());
    }
    if let Err(err) = fs::rename(&incoming, target) {
        let _ = fs::rename(&retired, target);
        let _ = fs::remove_file(&incoming);
        return Err(err.into());
    }
    Ok(retired)
}

/// Best-effort removal of what earlier updates left behind: retired `<exe>.old*` copies, a
/// half-written `<exe>.new`, and staged downloads or the PowerShell helper used up to v0.1.3.
pub fn cleanup_update_leftovers(target: &Path, staging_dir: &Path) {
    if let (Some(dir), Some(name)) = (target.parent(), target.file_name()) {
        let name = name.to_string_lossy().to_string();
        if let Ok(entries) = fs::read_dir(dir) {
            for entry in entries.flatten() {
                let file = entry.file_name().to_string_lossy().to_string();
                let leftover = file == format!("{name}.new")
                    || file.strip_prefix(&format!("{name}.old")).is_some_and(|rest| {
                        rest.is_empty() || rest.starts_with('-')
                    });
                if leftover {
                    let _ = fs::remove_file(entry.path());
                }
            }
        }
    }
    if let Ok(entries) = fs::read_dir(staging_dir) {
        for entry in entries.flatten() {
            let file = entry.file_name().to_string_lossy().to_string();
            if file.ends_with(".staged")
                || file.ends_with(".ps1")
                || (file.starts_with('.') && file.contains(".download."))
            {
                let _ = fs::remove_file(entry.path());
            }
        }
    }
}

/// Starts the freshly swapped-in exe. It waits for this process to release the single-instance
/// lock instead of handing off to it.
pub fn relaunch_after_update(target: &Path) -> Result<(), UpdateError> {
    let mut cmd = std::process::Command::new(target);
    cmd.arg(AFTER_UPDATE_FLAG);
    if let Some(dir) = target.parent() {
        cmd.current_dir(dir);
    }
    cmd.spawn()?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::{AsyncReadExt as _, AsyncWriteExt as _};
    use tokio::net::TcpListener;

    #[test]
    fn http_404_means_no_desktop_build_published() {
        let missing = HubError::Http {
            status: 404,
            message: "Not found".to_string(),
        };
        let info = release_info_or_unavailable(Err(missing)).expect("404 is not an error");
        assert!(!info.available);
        assert_eq!(info.version, None);

        let server_error = HubError::Http {
            status: 500,
            message: "boom".to_string(),
        };
        assert!(matches!(
            release_info_or_unavailable(Err(server_error)),
            Err(HubError::Http { status: 500, .. })
        ));
        assert!(matches!(
            release_info_or_unavailable(Err(HubError::Network("down".to_string()))),
            Err(HubError::Network(_))
        ));
    }

    #[tokio::test]
    async fn check_for_update_treats_404_from_old_hub_as_unavailable() {
        let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
        let addr = listener.local_addr().expect("addr");
        let server = tokio::spawn(async move {
            let (mut stream, _) = listener.accept().await.expect("accept");
            let mut buf = vec![0u8; 4096];
            let n = stream.read(&mut buf).await.expect("read");
            let raw = String::from_utf8_lossy(&buf[..n]).to_string();
            assert!(raw.starts_with("GET /api/desktop/latest HTTP/1.1"), "got: {raw}");
            let body = "{\"error\":\"Not found\"}";
            let resp = format!(
                "HTTP/1.1 404 Not Found\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                body.len()
            );
            stream.write_all(resp.as_bytes()).await.expect("write");
        });

        let client = HubClient::new(format!("http://{addr}")).expect("client");
        let check = check_for_update(&client).await.expect("404 handled");
        assert!(!check.latest.available);
        assert!(!check.update_available);
        server.await.expect("server");
    }

    #[test]
    fn semver_comparison_handles_v_prefix_and_prerelease() {
        assert!(is_newer_version("0.1.0", "0.1.1"));
        assert!(is_newer_version("0.1.0", "v0.2.0"));
        assert!(is_newer_version("0.1.0-alpha", "0.1.0"));
        assert!(!is_newer_version("0.2.0", "0.1.9"));
        assert!(!is_newer_version("0.1.0", "0.1.0"));
    }

    #[tokio::test]
    async fn download_and_verify_checks_sha256_and_rejects_tampered_payload() {
        let payload = b"fake-windows-pe-binary-payload";
        let good_sha = hex::encode(Sha256::digest(payload));

        let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
        let addr = listener.local_addr().expect("addr");

        let server = tokio::spawn(async move {
            for _ in 0..2 {
                let (mut stream, _) = listener.accept().await.expect("accept");
                let mut buf = [0u8; 1024];
                let _ = stream.read(&mut buf).await;
                let header = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nContent-Length: {}\r\n\r\n",
                    payload.len()
                );
                stream.write_all(header.as_bytes()).await.unwrap();
                stream.write_all(payload).await.unwrap();
            }
        });

        let client = HubClient::new(format!("http://{addr}")).expect("client");
        let dir = std::env::temp_dir().join(format!("agent-hub-updater-{}", uuid::Uuid::new_v4()));

        let good_info = DesktopReleaseInfo {
            available: true,
            version: Some("0.2.0".to_string()),
            filename: Some("agent-hub-desktop.exe".to_string()),
            size: Some(payload.len() as u64),
            sha256: Some(good_sha),
            updated_at: None,
        };
        let staged = download_and_verify(&client, &good_info, &dir)
            .await
            .expect("verified download");
        assert!(staged.exists());

        let bad_info = DesktopReleaseInfo {
            sha256: Some("0".repeat(64)),
            ..good_info
        };
        let err = download_and_verify(&client, &bad_info, &dir)
            .await
            .expect_err("must reject sha256 mismatch");
        assert!(matches!(err, UpdateError::HashMismatch { .. }));

        server.await.expect("server");
        let _ = fs::remove_dir_all(&dir);
    }

    fn scratch_dir() -> PathBuf {
        let dir = std::env::temp_dir().join(format!("agent-hub-swap-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(&dir).expect("mkdir");
        dir
    }

    #[test]
    fn swap_in_place_moves_running_exe_aside_and_installs_the_new_one() {
        let dir = scratch_dir();
        let target = dir.join("agent-hub-desktop.exe");
        let staged = dir.join("staging").join("agent-hub-desktop.exe.staged");
        fs::create_dir_all(staged.parent().unwrap()).unwrap();
        fs::write(&target, b"old build").unwrap();
        fs::write(&staged, b"new build").unwrap();
        // A retired copy from an earlier update must not block this one.
        fs::write(dir.join("agent-hub-desktop.exe.old"), b"older build").unwrap();

        let sha = hex::encode(Sha256::digest(b"new build"));
        let retired = swap_in_place(&staged, &target, &sha).expect("swap");

        assert_eq!(fs::read(&target).unwrap(), b"new build");
        assert_eq!(fs::read(&retired).unwrap(), b"old build");
        assert!(!staged.exists());
        assert!(!dir.join("agent-hub-desktop.exe.new").exists());

        cleanup_update_leftovers(&target, &dir.join("staging"));
        assert!(!retired.exists());
        assert_eq!(fs::read(&target).unwrap(), b"new build");
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn swap_in_place_keeps_the_current_exe_when_the_copy_is_corrupt() {
        let dir = scratch_dir();
        let target = dir.join("agent-hub-desktop.exe");
        let staged = dir.join("agent-hub-desktop.exe.staged");
        fs::write(&target, b"old build").unwrap();
        fs::write(&staged, b"tampered").unwrap();

        let sha = hex::encode(Sha256::digest(b"new build"));
        let err = swap_in_place(&staged, &target, &sha).expect_err("hash mismatch");
        assert!(matches!(err, UpdateError::HashMismatch { .. }));
        assert_eq!(fs::read(&target).unwrap(), b"old build");
        assert!(!dir.join("agent-hub-desktop.exe.new").exists());
        assert!(!dir.join("agent-hub-desktop.exe.old").exists());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn cleanup_leaves_unrelated_files_alone() {
        let dir = scratch_dir();
        let target = dir.join("agent-hub-desktop.exe");
        fs::write(&target, b"current").unwrap();
        fs::write(dir.join("agent-hub-desktop.exe.old-1a2b"), b"x").unwrap();
        fs::write(dir.join("agent-hub-desktop.exe.oldish"), b"keep").unwrap();
        fs::write(dir.join("notes.txt"), b"keep").unwrap();
        fs::write(dir.join("apply-agent-hub-update.ps1"), b"x").unwrap();

        cleanup_update_leftovers(&target, &dir);
        assert!(target.exists());
        assert!(!dir.join("agent-hub-desktop.exe.old-1a2b").exists());
        assert!(dir.join("agent-hub-desktop.exe.oldish").exists());
        assert!(dir.join("notes.txt").exists());
        assert!(!dir.join("apply-agent-hub-update.ps1").exists());
        let _ = fs::remove_dir_all(&dir);
    }
}
