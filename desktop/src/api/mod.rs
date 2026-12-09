pub mod sse;
pub mod types;

use crate::api::types::*;
use base64::Engine as _;
use reqwest::header::{CONTENT_LENGTH, CONTENT_TYPE};
use serde::Serialize;
use serde::de::DeserializeOwned;
use serde_json::json;
use std::fmt;
use std::time::Duration;
use url::Url;

#[derive(Debug, Clone)]
pub enum HubError {
    InvalidUrl(String),
    Network(String),
    Http { status: u16, message: String },
    Decode(String),
    Serialize(String),
}

impl fmt::Display for HubError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::InvalidUrl(msg) => write!(f, "invalid Hub URL: {msg}"),
            Self::Network(msg) => write!(f, "network error: {msg}"),
            Self::Http { status, message } => write!(f, "HTTP {status}: {message}"),
            Self::Decode(msg) => write!(f, "response decode error: {msg}"),
            Self::Serialize(msg) => write!(f, "request encode error: {msg}"),
        }
    }
}

impl std::error::Error for HubError {}

/// Formats an error together with its full `source()` chain, e.g.
/// "error sending request for url (...): client error (Connect): tcp connect error: Connection refused".
pub fn error_chain(err: &(dyn std::error::Error + 'static)) -> String {
    let mut out = err.to_string();
    let mut source = err.source();
    while let Some(cause) = source {
        out.push_str(": ");
        out.push_str(&cause.to_string());
        source = cause.source();
    }
    out
}

/// Full-chain description of a reqwest error, with an actionable hint for connect failures.
fn network_error_message(err: &reqwest::Error) -> String {
    let mut msg = error_chain(err);
    if err.is_connect() {
        let target = err
            .url()
            .and_then(|url| {
                let host = url.host_str()?;
                Some(match url.port_or_known_default() {
                    Some(port) => format!("{host}:{port}"),
                    None => host.to_string(),
                })
            })
            .unwrap_or_else(|| "the Hub".to_string());
        msg.push_str(&format!(
            " - could not connect to {target} - check the Hub URL in Settings and that Tailscale (or your SSH tunnel) is connected"
        ));
    }
    msg
}

const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);
/// Longest silence tolerated on any response body. SSE streams get a heartbeat every 10 s
/// from the Hub, so 30 s means three missed heartbeats before the stream is declared dead.
const READ_TIMEOUT: Duration = Duration::from_secs(30);
const TCP_KEEPALIVE: Duration = Duration::from_secs(15);
/// Must stay below the Hub's 60 s server idle timeout.
const POOL_IDLE_TIMEOUT: Duration = Duration::from_secs(25);
/// Pause before the single retry of an idempotent GET that hit a dead pooled connection.
const STALE_RETRY_DELAY: Duration = Duration::from_millis(250);

/// True for failures that happen before any response arrives on a connection that was
/// already dead (reset, refused, closed before the message completed). Retrying those once
/// on a fresh connection is safe for idempotent requests. Timeouts are excluded: retrying
/// would double the wait.
fn is_stale_connection_error(err: &reqwest::Error) -> bool {
    if err.is_timeout() {
        return false;
    }
    if err.is_connect() {
        return true;
    }
    if !err.is_request() {
        return false;
    }
    let chain = error_chain(err).to_ascii_lowercase();
    [
        "connection reset",
        "connection closed",
        "connection aborted",
        "broken pipe",
        "closed before message completed",
        "forcibly closed",
        "unexpected eof",
        "os error 10053",
        "os error 10054",
    ]
    .iter()
    .any(|needle| chain.contains(needle))
}

/// Result of a conditional GET (`If-None-Match`).
#[derive(Debug, Clone)]
pub enum Conditional<R> {
    Modified { value: R, etag: Option<String> },
    NotModified,
}

#[derive(Debug, Clone)]
pub struct HubClient {
    base_url: String,
    http: reqwest::Client,
}

impl HubClient {
    pub fn new(base_url: impl AsRef<str>) -> Result<Self, HubError> {
        // The desktop usually reaches the Hub through a Tailscale DERP relay and goes through
        // Windows sleep/resume and Wi-Fi changes, so sockets die silently. TCP keepalive lets
        // the OS notice dead sockets, and a short idle-pool lifetime keeps us from reusing a
        // pooled connection that the relay or the Hub (60 s idle timeout) has already dropped.
        let http = reqwest::Client::builder()
            .use_rustls_tls()
            .gzip(true)
            .connect_timeout(CONNECT_TIMEOUT)
            .read_timeout(READ_TIMEOUT)
            .tcp_keepalive(TCP_KEEPALIVE)
            .pool_idle_timeout(POOL_IDLE_TIMEOUT)
            .pool_max_idle_per_host(4)
            .build()
            .map_err(|err| HubError::Network(network_error_message(&err)))?;
        Self::with_client(base_url, http)
    }

    pub fn with_client(base_url: impl AsRef<str>, http: reqwest::Client) -> Result<Self, HubError> {
        let trimmed = base_url.as_ref().trim().trim_end_matches('/');
        if trimmed.is_empty() {
            return Err(HubError::InvalidUrl("Hub URL is empty".to_string()));
        }
        let parsed = Url::parse(trimmed).map_err(|err| HubError::InvalidUrl(err.to_string()))?;
        if !matches!(parsed.scheme(), "http" | "https") || parsed.host_str().is_none() {
            return Err(HubError::InvalidUrl(
                "Hub URL must use http:// or https:// with a host".to_string(),
            ));
        }
        Ok(Self {
            base_url: trimmed.to_string(),
            http,
        })
    }

    pub fn base_url(&self) -> &str {
        &self.base_url
    }

    pub fn url_for(&self, path: &str) -> String {
        if path.starts_with('/') {
            format!("{}{}", self.base_url, path)
        } else {
            format!("{}/{}", self.base_url, path)
        }
    }

    pub fn encode_segment(segment: &str) -> String {
        url::form_urlencoded::byte_serialize(segment.as_bytes()).collect()
    }

    async fn parse_json_response<R: DeserializeOwned>(
        method: &str,
        path: &str,
        resp: reqwest::Response,
    ) -> Result<R, HubError> {
        let status = resp.status();
        let bytes = resp.bytes().await.map_err(|err| {
            let reason = if err.is_timeout() {
                "timed out reading response body"
            } else if err.is_decode() {
                "error decoding response body"
            } else {
                "error reading response body"
            };
            HubError::Network(format!(
                "{method} {path} (HTTP {}): {reason}: {}",
                status.as_u16(),
                network_error_message(&err)
            ))
        })?;
        if !status.is_success() {
            return Err(Self::extract_http_error(status.as_u16(), &bytes));
        }
        serde_json::from_slice::<R>(&bytes)
            .map_err(|err| HubError::Decode(format!("{method} {path}: {err}")))
    }

    fn extract_http_error(status: u16, body: &[u8]) -> HubError {
        if let Ok(val) = serde_json::from_slice::<serde_json::Value>(body) {
            if let Some(msg) = val.get("error").and_then(|v| v.as_str()) {
                return HubError::Http {
                    status,
                    message: msg.to_string(),
                };
            }
        }
        let text = String::from_utf8_lossy(body).trim().to_string();
        HubError::Http {
            status,
            message: if text.is_empty() {
                format!("Request failed with status {status}")
            } else {
                text
            },
        }
    }

    /// Sends a GET, retrying once on a fresh connection if the pooled one turned out dead.
    async fn send_get(
        &self,
        path: &str,
        if_none_match: Option<&str>,
    ) -> Result<reqwest::Response, HubError> {
        let build = || {
            let mut req = self
                .http
                .get(self.url_for(path))
                .timeout(Duration::from_secs(60));
            if let Some(tag) = if_none_match.filter(|t| !t.is_empty()) {
                req = req.header(reqwest::header::IF_NONE_MATCH, tag);
            }
            req
        };
        let first = build().send().await;
        let result = match first {
            Err(err) if is_stale_connection_error(&err) => {
                tracing::debug!(path, error = %error_chain(&err), "retrying GET after stale connection");
                tokio::time::sleep(STALE_RETRY_DELAY).await;
                build().send().await
            }
            other => other,
        };
        result.map_err(|err| {
            let reason = if err.is_timeout() {
                "request timed out"
            } else {
                "request failed"
            };
            HubError::Network(format!(
                "GET {path}: {reason}: {}",
                network_error_message(&err)
            ))
        })
    }

    pub async fn get_json<R: DeserializeOwned>(&self, path: &str) -> Result<R, HubError> {
        let resp = self.send_get(path, None).await?;
        Self::parse_json_response("GET", path, resp).await
    }

    /// GET with `If-None-Match`; a `304` returns [`Conditional::NotModified`] without a body.
    pub async fn get_json_conditional<R: DeserializeOwned>(
        &self,
        path: &str,
        etag: Option<&str>,
    ) -> Result<Conditional<R>, HubError> {
        let resp = self.send_get(path, etag).await?;
        if resp.status() == reqwest::StatusCode::NOT_MODIFIED {
            return Ok(Conditional::NotModified);
        }
        let etag = resp
            .headers()
            .get(reqwest::header::ETAG)
            .and_then(|v| v.to_str().ok())
            .map(str::to_string);
        let value = Self::parse_json_response("GET", path, resp).await?;
        Ok(Conditional::Modified { value, etag })
    }

    pub async fn post_json<T: Serialize + ?Sized, R: DeserializeOwned>(
        &self,
        path: &str,
        body: &T,
    ) -> Result<R, HubError> {
        let timeout = if path.starts_with("/api/transcribe") || path.starts_with("/api/uploads") {
            Duration::from_secs(120)
        } else {
            Duration::from_secs(90)
        };
        self.post_json_with_timeout(path, body, timeout).await
    }

    pub async fn post_json_with_timeout<T: Serialize + ?Sized, R: DeserializeOwned>(
        &self,
        path: &str,
        body: &T,
        timeout: Duration,
    ) -> Result<R, HubError> {
        let payload = serde_json::to_vec(body).map_err(|err| HubError::Serialize(err.to_string()))?;
        let resp = self
            .http
            .post(self.url_for(path))
            .header(CONTENT_TYPE, "application/json")
            .header(CONTENT_LENGTH, payload.len().to_string())
            .timeout(timeout)
            .body(payload)
            .send()
            .await
            .map_err(|err| {
                let reason = if err.is_timeout() {
                    "request timed out"
                } else {
                    "request failed"
                };
                HubError::Network(format!(
                    "POST {path}: {reason}: {}",
                    network_error_message(&err)
                ))
            })?;
        Self::parse_json_response("POST", path, resp).await
    }

    pub async fn open_sse(
        &self,
        path: &str,
        last_event_id: Option<&str>,
    ) -> Result<reqwest::Response, HubError> {
        let mut req = self
            .http
            .get(self.url_for(path))
            .header("Accept", "text/event-stream");
        if let Some(id) = last_event_id.filter(|v| !v.is_empty()) {
            req = req.header("Last-Event-ID", id);
        }
        let retry = req.try_clone();
        let resp = match req.send().await {
            Err(err) if is_stale_connection_error(&err) && retry.is_some() => {
                tokio::time::sleep(STALE_RETRY_DELAY).await;
                retry.expect("checked").send().await
            }
            other => other,
        }
        .map_err(|err| HubError::Network(network_error_message(&err)))?;
        if !resp.status().is_success() {
            let status = resp.status().as_u16();
            let bytes = resp.bytes().await.unwrap_or_default();
            return Err(Self::extract_http_error(status, &bytes));
        }
        Ok(resp)
    }

    pub async fn get_bytes_stream(&self, path: &str) -> Result<reqwest::Response, HubError> {
        let resp = self
            .http
            .get(self.url_for(path))
            .timeout(Duration::from_secs(300))
            .send()
            .await
            .map_err(|err| HubError::Network(network_error_message(&err)))?;
        if !resp.status().is_success() {
            let status = resp.status().as_u16();
            let bytes = resp.bytes().await.unwrap_or_default();
            return Err(Self::extract_http_error(status, &bytes));
        }
        Ok(resp)
    }

    // --- Read endpoints ---

    pub async fn health(&self) -> Result<HealthStatus, HubError> {
        self.get_json("/api/health").await
    }

    pub async fn list_projects(&self) -> Result<Vec<Project>, HubError> {
        self.get_json("/api/projects").await
    }

    /// Reads a text file the way the web sidebar does. `task_id`/`project_id` scope how a
    /// relative path or bare file name is resolved on the hub host.
    pub async fn read_file(
        &self,
        path: &str,
        task_id: Option<&str>,
        project_id: Option<&str>,
    ) -> Result<FileContent, HubError> {
        let mut url = format!("/api/files?path={}", Self::encode_segment(path));
        for (key, value) in [("taskId", task_id), ("projectId", project_id)] {
            if let Some(value) = value.map(str::trim).filter(|v| !v.is_empty()) {
                url.push_str(&format!("&{key}={}", Self::encode_segment(value)));
            }
        }
        self.get_json(&url).await
    }

    /// Branches for the New conversation selector, plus the saved branch preference.
    pub async fn get_project_branches(&self, project_id: &str) -> Result<ProjectBranches, HubError> {
        let path = format!("/api/projects/{}/branches", Self::encode_segment(project_id));
        self.get_json(&path).await
    }

    /// `payload` follows the hub contract: `{"mode": ...}` and/or `{"customBranch": name|null}`.
    pub async fn set_project_branch_preference(
        &self,
        project_id: &str,
        payload: &serde_json::Value,
    ) -> Result<BranchPreference, HubError> {
        let path = format!(
            "/api/projects/{}/branch-preference",
            Self::encode_segment(project_id)
        );
        self.post_json(&path, payload).await
    }

    pub async fn list_conversations(&self) -> Result<ConversationsListing, HubError> {
        self.get_json("/api/conversations").await
    }

    /// The listing is ~70 KB gzipped and polled every few seconds; the ETag turns an
    /// unchanged poll into a bodyless `304`, which matters over a relayed link.
    pub async fn list_conversations_conditional(
        &self,
        etag: Option<&str>,
    ) -> Result<Conditional<ConversationsListing>, HubError> {
        self.get_json_conditional("/api/conversations", etag).await
    }

    pub async fn get_conversation(&self, id: &str) -> Result<Conversation, HubError> {
        let path = format!("/api/conversations/{}", Self::encode_segment(id));
        self.get_json(&path).await
    }

    pub async fn get_messages(
        &self,
        id: &str,
        before: Option<i64>,
    ) -> Result<MessagesPage, HubError> {
        let mut path = format!("/api/conversations/{}/messages", Self::encode_segment(id));
        if let Some(cursor) = before {
            path.push_str(&format!("?before={cursor}"));
        }
        self.get_json(&path).await
    }

    pub async fn search_conversations(
        &self,
        query: &str,
        project_id: Option<&str>,
        limit: usize,
    ) -> Result<SearchResponse, HubError> {
        let path = {
            let mut serializer = url::form_urlencoded::Serializer::new(String::new());
            serializer.append_pair("q", query);
            if let Some(pid) = project_id.map(str::trim).filter(|s| !s.is_empty()) {
                serializer.append_pair("projectId", pid);
            }
            let clamped_limit = limit.clamp(1, 50);
            serializer.append_pair("limit", &clamped_limit.to_string());
            format!("/api/conversations/search?{}", serializer.finish())
        };
        self.get_json(&path).await
    }

    pub async fn get_models(&self) -> Result<ModelsCatalog, HubError> {
        self.get_json("/api/models").await
    }

    pub async fn get_usage(&self, refresh: bool) -> Result<UsageSnapshot, HubError> {
        let path = if refresh {
            "/api/usage?refresh=1"
        } else {
            "/api/usage?refresh=0"
        };
        self.get_json(path).await
    }

    pub async fn get_transcribe_config(&self) -> Result<TranscribeConfig, HubError> {
        self.get_json("/api/transcribe/config").await
    }

    pub async fn get_terminal(&self, id: &str) -> Result<TerminalSnapshot, HubError> {
        let path = format!("/api/conversations/{}/terminal", Self::encode_segment(id));
        self.get_json(&path).await
    }

    pub async fn get_desktop_latest(&self) -> Result<DesktopReleaseInfo, HubError> {
        self.get_json("/api/desktop/latest").await
    }

    // --- Mutations ---

    pub async fn create_conversation(
        &self,
        req: &CreateConversationRequest,
    ) -> Result<Conversation, HubError> {
        self.post_json("/api/conversations", req).await
    }

    pub async fn send_follow_up(
        &self,
        id: &str,
        prompt: &str,
        request_id: &str,
    ) -> Result<Conversation, HubError> {
        let path = format!("/api/conversations/{}/follow-up", Self::encode_segment(id));
        let body = json!({
            "requestId": request_id,
            "prompt": prompt,
        });
        self.post_json(&path, &body).await
    }

    pub async fn answer_prompt(
        &self,
        id: &str,
        prompt_id: &str,
        choice: usize,
        request_id: &str,
    ) -> Result<Conversation, HubError> {
        let path = format!("/api/conversations/{}/answer", Self::encode_segment(id));
        let body = json!({
            "requestId": request_id,
            "promptId": prompt_id,
            "choice": choice,
        });
        self.post_json(&path, &body).await
    }

    pub async fn stop_conversation(&self, id: &str) -> Result<Conversation, HubError> {
        let path = format!("/api/conversations/{}/stop", Self::encode_segment(id));
        self.post_json(&path, &json!({})).await
    }

    pub async fn rename_conversation(
        &self,
        id: &str,
        title: &str,
    ) -> Result<Conversation, HubError> {
        let path = format!("/api/conversations/{}/rename", Self::encode_segment(id));
        self.post_json(&path, &json!({ "title": title })).await
    }

    pub async fn archive_conversation(&self, id: &str) -> Result<Conversation, HubError> {
        let path = format!("/api/conversations/{}/archive", Self::encode_segment(id));
        self.post_json(&path, &json!({})).await
    }

    pub async fn restore_conversation(&self, id: &str) -> Result<Conversation, HubError> {
        let path = format!("/api/conversations/{}/restore", Self::encode_segment(id));
        self.post_json(&path, &json!({})).await
    }

    pub async fn review_conversation(
        &self,
        id: &str,
        completion_stamp: &str,
    ) -> Result<Conversation, HubError> {
        let path = format!("/api/conversations/{}/review", Self::encode_segment(id));
        self.post_json(
            &path,
            &json!({
                "reviewed": true,
                "completionStamp": completion_stamp,
            }),
        )
        .await
    }

    pub async fn resolve_error(
        &self,
        id: &str,
        error_signature: &str,
    ) -> Result<Conversation, HubError> {
        let path = format!(
            "/api/conversations/{}/resolve-error",
            Self::encode_segment(id)
        );
        self.post_json(&path, &json!({ "errorSignature": error_signature }))
            .await
    }

    pub async fn set_model(&self, id: &str, model: &str) -> Result<Conversation, HubError> {
        let path = format!("/api/conversations/{}/model", Self::encode_segment(id));
        self.post_json(&path, &json!({ "model": model })).await
    }

    pub async fn set_reasoning(&self, id: &str, effort: &str) -> Result<Conversation, HubError> {
        let path = format!("/api/conversations/{}/reasoning", Self::encode_segment(id));
        self.post_json(&path, &json!({ "effort": effort })).await
    }

    pub async fn set_fast(&self, id: &str, mode: &str) -> Result<Conversation, HubError> {
        let path = format!("/api/conversations/{}/fast", Self::encode_segment(id));
        self.post_json(&path, &json!({ "mode": mode })).await
    }

    pub async fn update_settings(
        &self,
        id: &str,
        model: Option<&str>,
        reasoning_effort: Option<&str>,
        service_tier: Option<&str>,
    ) -> Result<Conversation, HubError> {
        let path = format!("/api/conversations/{}/settings", Self::encode_segment(id));
        let mut body = serde_json::Map::new();
        if let Some(m) = model {
            body.insert("model".to_string(), serde_json::Value::String(m.to_string()));
        }
        body.insert(
            "reasoningEffort".to_string(),
            match reasoning_effort {
                Some(v) => serde_json::Value::String(v.to_string()),
                None => serde_json::Value::Null,
            },
        );
        body.insert(
            "serviceTier".to_string(),
            match service_tier {
                Some(v) => serde_json::Value::String(v.to_string()),
                None => serde_json::Value::Null,
            },
        );
        self.post_json(&path, &serde_json::Value::Object(body)).await
    }

    pub async fn resume_terminal(&self, id: &str) -> Result<Conversation, HubError> {
        let path = format!(
            "/api/conversations/{}/terminal/resume",
            Self::encode_segment(id)
        );
        self.post_json(&path, &json!({})).await
    }

    pub async fn upload_image(
        &self,
        project_id: &str,
        name: &str,
        mime: &str,
        bytes: &[u8],
    ) -> Result<UploadResult, HubError> {
        let b64 = base64::engine::general_purpose::STANDARD.encode(bytes);
        let body = json!({
            "projectId": project_id,
            "name": name,
            "mime": mime,
            "data": b64,
        });
        self.post_json("/api/uploads", &body).await
    }

    pub async fn describe_image(
        &self,
        project_id: &str,
        path: &str,
    ) -> Result<VisionResult, HubError> {
        let body = json!({
            "projectId": project_id,
            "path": path,
        });
        self.post_json("/api/vision", &body).await
    }

    pub async fn transcribe_audio(
        &self,
        audio_bytes: &[u8],
        mime_type: &str,
        model: Option<&str>,
    ) -> Result<TranscribeResult, HubError> {
        let b64 = base64::engine::general_purpose::STANDARD.encode(audio_bytes);
        let body = json!({
            "audio": b64,
            "mime_type": mime_type,
            "model": model.unwrap_or("whisper-large-v3-turbo"),
        });
        self.post_json("/api/transcribe", &body).await
    }

    pub async fn save_transcribe_key(&self, api_key: &str) -> Result<TranscribeConfig, HubError> {
        self.post_json("/api/transcribe/config", &json!({ "api_key": api_key }))
            .await
    }

    pub async fn clear_transcribe_key(&self) -> Result<TranscribeConfig, HubError> {
        self.post_json("/api/transcribe/config", &json!({ "clear": true }))
            .await
    }
}

pub fn compose_with_attachments(text: &str, attachments: &[AttachmentInput]) -> String {
    if attachments.is_empty() {
        return text.to_string();
    }
    let blocks: Vec<String> = attachments
        .iter()
        .map(|attachment| {
            let desc = attachment
                .description
                .as_deref()
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .unwrap_or("(no description was produced; read the file if you need to see it)");
            format!("[Image attached: {}]\n{}", attachment.path, desc)
        })
        .collect();
    format!("{}\n\n{}", blocks.join("\n\n"), text)
        .trim()
        .to_string()
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::{AsyncReadExt as _, AsyncWriteExt as _};
    use tokio::net::TcpListener;

    /// Reads headers plus a `Content-Length` body, however the client split its writes.
    async fn read_full_request(stream: &mut tokio::net::TcpStream) -> String {
        let mut data = Vec::new();
        let mut buf = vec![0u8; 4096];
        loop {
            let n = stream.read(&mut buf).await.expect("read");
            if n == 0 {
                break;
            }
            data.extend_from_slice(&buf[..n]);
            let text = String::from_utf8_lossy(&data).to_string();
            if let Some((head, body)) = text.split_once("\r\n\r\n") {
                let len = head
                    .lines()
                    .find_map(|l| {
                        let (k, v) = l.split_once(':')?;
                        k.eq_ignore_ascii_case("content-length").then(|| v.trim().parse::<usize>().ok())?
                    })
                    .unwrap_or(0);
                if body.len() >= len {
                    return text;
                }
            }
        }
        String::from_utf8_lossy(&data).to_string()
    }

    #[test]
    fn compose_with_attachments_matches_app_js() {
        assert_eq!(compose_with_attachments("hello", &[]), "hello");

        let single = vec![AttachmentInput {
            path: "assets/upload/shot.png".to_string(),
            description: Some("A terminal window showing tests passing.".to_string()),
        }];
        assert_eq!(
            compose_with_attachments("please fix", &single),
            "[Image attached: assets/upload/shot.png]\nA terminal window showing tests passing.\n\nplease fix"
        );

        let fallback_only = vec![
            AttachmentInput {
                path: "assets/upload/a.png".to_string(),
                description: None,
            },
            AttachmentInput {
                path: "assets/upload/b.png".to_string(),
                description: Some("  ".to_string()),
            },
        ];
        assert_eq!(
            compose_with_attachments("", &fallback_only),
            "[Image attached: assets/upload/a.png]\n(no description was produced; read the file if you need to see it)\n\n[Image attached: assets/upload/b.png]\n(no description was produced; read the file if you need to see it)"
        );
    }

    #[tokio::test]
    async fn post_json_sends_explicit_content_length_and_parses_errors() {
        let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
        let addr = listener.local_addr().expect("addr");

        let server = tokio::spawn(async move {
            for idx in 0..2 {
                let (mut stream, _) = listener.accept().await.expect("accept");
                let mut buf = vec![0u8; 4096];
                let n = stream.read(&mut buf).await.expect("read");
                let raw = String::from_utf8_lossy(&buf[..n]).to_string();
                let lower = raw.to_ascii_lowercase();
                assert!(
                    lower.contains("content-type: application/json"),
                    "missing content-type in: {raw}"
                );
                assert!(
                    lower.contains("content-length:"),
                    "missing explicit content-length in: {raw}"
                );
                assert!(
                    !lower.contains("transfer-encoding: chunked"),
                    "must not be chunked: {raw}"
                );

                let resp = if idx == 0 {
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 15\r\n\r\n{\"id\":\"task-1\"}"
                } else {
                    "HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\nContent-Length: 26\r\n\r\n{\"error\":\"bad request id\"}"
                };
                stream.write_all(resp.as_bytes()).await.expect("write");
            }
        });

        let client = HubClient::new(format!("http://{addr}/")).expect("client");
        assert_eq!(client.base_url(), format!("http://{addr}"));

        let conv = client
            .send_follow_up("task-1", "hi", "req-12345678")
            .await
            .expect("follow-up ok");
        assert_eq!(conv.id, "task-1");

        let err = client
            .send_follow_up("task-1", "hi", "bad")
            .await
            .expect_err("should fail");
        match err {
            HubError::Http { status, message } => {
                assert_eq!(status, 400);
                assert_eq!(message, "bad request id");
            }
            other => panic!("unexpected error: {other:?}"),
        }

        server.await.expect("server join");
    }

    #[derive(Debug)]
    struct Layered {
        msg: &'static str,
        inner: Option<Box<Layered>>,
    }

    impl fmt::Display for Layered {
        fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
            f.write_str(self.msg)
        }
    }

    impl std::error::Error for Layered {
        fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
            self.inner.as_deref().map(|e| e as &(dyn std::error::Error + 'static))
        }
    }

    #[test]
    fn error_chain_includes_every_source() {
        let err = Layered {
            msg: "error sending request",
            inner: Some(Box::new(Layered {
                msg: "tcp connect error",
                inner: Some(Box::new(Layered {
                    msg: "Connection refused (os error 111)",
                    inner: None,
                })),
            })),
        };
        assert_eq!(
            error_chain(&err),
            "error sending request: tcp connect error: Connection refused (os error 111)"
        );
        let single = Layered { msg: "alone", inner: None };
        assert_eq!(error_chain(&single), "alone");
    }

    #[tokio::test]
    async fn connect_failure_reports_cause_and_hint() {
        // Bind then drop to get a port nothing is listening on.
        let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
        let addr = listener.local_addr().expect("addr");
        drop(listener);

        let client = HubClient::new(format!("http://{addr}")).expect("client");
        let err = client
            .get_json::<serde_json::Value>("/api/health")
            .await
            .expect_err("nothing is listening");
        let msg = err.to_string();
        assert!(matches!(err, HubError::Network(_)), "unexpected: {msg}");
        assert!(
            msg.contains(&format!("could not connect to {addr}")),
            "missing connect hint: {msg}"
        );
        assert!(msg.contains("SSH tunnel"), "missing tunnel hint: {msg}");
        assert!(msg.contains("os error"), "missing underlying cause: {msg}");
    }

    #[test]
    fn dto_deserializes_with_minimal_fields() {
        let raw = r#"{"conversations":[{"id":"t1","title":"Demo","agent":"codex","status":"running"}],"projects":[{"id":"p1","name":"Agent Hub"}]}"#;
        let listing: ConversationsListing = serde_json::from_str(raw).expect("parse listing");
        assert_eq!(listing.conversations.len(), 1);
        assert_eq!(listing.projects.len(), 1);
        assert!(!listing.conversations[0].review_required);
        assert_eq!(listing.failed_count, 0);
    }

    #[tokio::test]
    async fn update_settings_posts_expected_json_payload() {
        let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
        let addr = listener.local_addr().expect("addr");

        let server = tokio::spawn(async move {
            let (mut stream, _) = listener.accept().await.expect("accept");
            let raw = read_full_request(&mut stream).await;
            assert!(raw.starts_with("POST /api/conversations/task-9/settings HTTP/1.1"));
            let (_, body) = raw.split_once("\r\n\r\n").expect("body");
            let parsed: serde_json::Value = serde_json::from_str(body).expect("json");
            assert_eq!(parsed["model"], "gpt-6.1-sol");
            assert_eq!(parsed["reasoningEffort"], "high");
            assert!(parsed["serviceTier"].is_null());

            let resp = "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 15\r\n\r\n{\"id\":\"task-9\"}";
            stream.write_all(resp.as_bytes()).await.expect("write");
        });

        let client = HubClient::new(format!("http://{addr}")).expect("client");
        let conv = client
            .update_settings("task-9", Some("gpt-6.1-sol"), Some("high"), None)
            .await
            .expect("settings ok");
        assert_eq!(conv.id, "task-9");
        server.await.expect("server");
    }

    #[tokio::test]
    async fn get_json_accepts_gzip_and_reports_path_on_body_error() {
        let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
        let addr = listener.local_addr().expect("addr");

        let server = tokio::spawn(async move {
            // 1. Gzipped /api/conversations response when client sends Accept-Encoding: gzip.
            {
                let (mut stream, _) = listener.accept().await.expect("accept 1");
                let mut buf = vec![0u8; 4096];
                let n = stream.read(&mut buf).await.expect("read 1");
                let raw = String::from_utf8_lossy(&buf[..n]).to_ascii_lowercase();
                assert!(
                    raw.contains("accept-encoding:") && raw.contains("gzip"),
                    "client must request gzip: {raw}"
                );

                // Pre-compressed gzip payload for:
                // {"conversations":[{"id":"t-gz","title":"Gzipped","agent":"codex","status":"running"}],"projects":[]}
                const COMPRESSED: &[u8] = &[
                    0x1f, 0x8b, 0x08, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x03, 0x15, 0x8c, 0xd1,
                    0x09, 0x80, 0x30, 0x0c, 0x05, 0x77, 0x79, 0xdf, 0xba, 0x40, 0x17, 0x70, 0x08,
                    0xf1, 0xa3, 0xb4, 0xa1, 0x44, 0x24, 0x29, 0x6d, 0x2a, 0xa2, 0xb8, 0xbb, 0xf1,
                    0xf3, 0x0e, 0xee, 0x1e, 0x24, 0x95, 0x93, 0x5a, 0x8f, 0xc6, 0x2a, 0x1d, 0x61,
                    0x7d, 0xc0, 0x19, 0x01, 0x36, 0x97, 0x1b, 0x13, 0x8c, 0xed, 0x20, 0xc7, 0xe5,
                    0xe6, 0x5a, 0x29, 0xbb, 0x89, 0x85, 0xc4, 0xdc, 0x24, 0xcd, 0x74, 0x39, 0x77,
                    0x8b, 0x36, 0x3c, 0x44, 0x1b, 0x22, 0x2c, 0x05, 0xef, 0x36, 0xa1, 0x36, 0xdd,
                    0x29, 0xd9, 0xff, 0xdb, 0xde, 0x0f, 0x9c, 0x33, 0xb0, 0xc3, 0x64, 0x00, 0x00,
                    0x00,
                ];

                let header = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Encoding: gzip\r\nContent-Length: {}\r\n\r\n",
                    COMPRESSED.len()
                );
                stream.write_all(header.as_bytes()).await.expect("write header");
                stream.write_all(COMPRESSED).await.expect("write body");
            }

            // 2. Truncated body causes resp.bytes().await to fail; error must include path & status.
            {
                let (mut stream, _) = listener.accept().await.expect("accept 2");
                let mut buf = vec![0u8; 4096];
                let _ = stream.read(&mut buf).await.expect("read 2");
                let resp = "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{\"partial\":";
                stream.write_all(resp.as_bytes()).await.expect("write partial");
                drop(stream);
            }
        });

        let client = HubClient::new(format!("http://{addr}")).expect("client");
        let listing: ConversationsListing = client
            .list_conversations()
            .await
            .expect("gzipped listing ok");
        assert_eq!(listing.conversations.len(), 1);
        assert_eq!(listing.conversations[0].id, "t-gz");

        let err = client
            .get_json::<ConversationsListing>("/api/conversations")
            .await
            .expect_err("truncated body must fail");
        let msg = err.to_string();
        assert!(
            msg.contains("/api/conversations") && msg.contains("200"),
            "error must include path and HTTP status, got: {msg}"
        );

        server.await.expect("server");
    }

    #[tokio::test]
    async fn conditional_listing_sends_etag_and_handles_304() {
        let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
        let addr = listener.local_addr().expect("addr");
        let server = tokio::spawn(async move {
            let body = r#"{"conversations":[],"projects":[]}"#;
            let (mut stream, _) = listener.accept().await.expect("accept");
            let mut buf = vec![0u8; 4096];
            let n = stream.read(&mut buf).await.expect("read 1");
            let first = String::from_utf8_lossy(&buf[..n]).to_ascii_lowercase();
            assert!(!first.contains("if-none-match"), "first poll has no etag: {first}");
            let resp = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nETag: W/\"abc\"\r\nContent-Length: {}\r\n\r\n{body}",
                body.len()
            );
            stream.write_all(resp.as_bytes()).await.expect("write 1");
            // Keep-alive: the second poll reuses the same connection.
            let n = stream.read(&mut buf).await.expect("read 2");
            let second = String::from_utf8_lossy(&buf[..n]).to_ascii_lowercase();
            assert!(second.contains("if-none-match: w/\"abc\""), "got: {second}");
            stream
                .write_all(b"HTTP/1.1 304 Not Modified\r\nETag: W/\"abc\"\r\n\r\n")
                .await
                .expect("write 2");
        });

        let client = HubClient::new(format!("http://{addr}")).expect("client");
        let etag = match client.list_conversations_conditional(None).await.expect("200") {
            Conditional::Modified { etag, .. } => etag,
            Conditional::NotModified => panic!("first poll must return a body"),
        };
        assert_eq!(etag.as_deref(), Some("W/\"abc\""));
        let second = client
            .list_conversations_conditional(etag.as_deref())
            .await
            .expect("304");
        assert!(matches!(second, Conditional::NotModified));
        server.await.expect("server");
    }

    #[tokio::test]
    async fn get_retries_once_when_pooled_connection_was_dropped() {
        let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
        let addr = listener.local_addr().expect("addr");
        let server = tokio::spawn(async move {
            let body = r#"{"ok":true,"latest_event_id":5}"#;
            let resp = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}",
                body.len()
            );
            // Connection 1 answers one request, then is reset when the second arrives,
            // the way a relay or a sleeping laptop leaves a pooled socket.
            let (mut stream, _) = listener.accept().await.expect("accept 1");
            let mut buf = vec![0u8; 4096];
            let _ = stream.read(&mut buf).await.expect("read 1");
            stream.write_all(resp.as_bytes()).await.expect("write 1");
            let _ = stream.read(&mut buf).await;
            #[allow(deprecated)]
            let _ = stream.set_linger(Some(Duration::from_secs(0)));
            drop(stream);
            // Connection 2 is the retry.
            let (mut stream, _) = listener.accept().await.expect("accept 2");
            let _ = stream.read(&mut buf).await.expect("read 2");
            stream.write_all(resp.as_bytes()).await.expect("write 2");
        });

        let client = HubClient::new(format!("http://{addr}")).expect("client");
        client.health().await.expect("first");
        let health = client.health().await.expect("retried after reset");
        assert_eq!(health.latest_event_id, Some(5));
        server.await.expect("server");
    }
}
