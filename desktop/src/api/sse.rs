use crate::api::types::ConversationStreamUpdate;
use crate::api::{HubClient, HubError, error_chain};
use futures_util::StreamExt as _;
use std::time::Duration;
use tokio::sync::watch;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SseEvent {
    pub event: String,
    pub data: String,
    pub id: Option<String>,
}

#[derive(Debug, Default)]
pub struct SseParser {
    line_buf: Vec<u8>,
    event_name: Option<String>,
    data_lines: Vec<String>,
    last_id: Option<String>,
    has_data: bool,
    skip_leading_lf: bool,
}

impl SseParser {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn feed(&mut self, chunk: &[u8]) -> Vec<SseEvent> {
        let mut events = Vec::new();
        for &byte in chunk {
            if self.skip_leading_lf {
                self.skip_leading_lf = false;
                if byte == b'\n' {
                    continue;
                }
            }
            if byte == b'\r' {
                self.skip_leading_lf = true;
                self.process_line(&mut events);
            } else if byte == b'\n' {
                self.process_line(&mut events);
            } else {
                self.line_buf.push(byte);
            }
        }
        events
    }

    pub fn finish(&mut self) -> Option<SseEvent> {
        let mut events = Vec::new();
        if !self.line_buf.is_empty() {
            self.process_line(&mut events);
        }
        if self.has_data {
            if let Some(ev) = self.dispatch_event() {
                events.push(ev);
            }
        }
        events.into_iter().next()
    }

    fn process_line(&mut self, out: &mut Vec<SseEvent>) {
        let line = String::from_utf8_lossy(&self.line_buf).into_owned();
        self.line_buf.clear();

        if line.is_empty() {
            if let Some(ev) = self.dispatch_event() {
                out.push(ev);
            }
            return;
        }

        // Comment / keepalive line (e.g. ": connected" or ": heartbeat")
        if line.starts_with(':') {
            return;
        }

        let (field, value) = match line.split_once(':') {
            Some((f, rest)) => (f, rest.strip_prefix(' ').unwrap_or(rest)),
            None => (line.as_str(), ""),
        };

        match field {
            "event" => {
                self.event_name = Some(value.to_string());
            }
            "data" => {
                self.has_data = true;
                self.data_lines.push(value.to_string());
            }
            "id" => {
                if !value.contains('\0') {
                    self.last_id = Some(value.to_string());
                }
            }
            "retry" => {
                // Handled by caller backoff strategy.
            }
            _ => {}
        }
    }

    fn dispatch_event(&mut self) -> Option<SseEvent> {
        let event = self
            .event_name
            .take()
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| "message".to_string());
        if !self.has_data {
            self.data_lines.clear();
            return None;
        }
        self.has_data = false;
        let data = self.data_lines.join("\n");
        self.data_lines.clear();
        Some(SseEvent {
            event,
            data,
            id: self.last_id.clone(),
        })
    }
}

pub fn backoff_delay(attempt: u32) -> Duration {
    let shift = attempt.min(5);
    let secs = (1u64 << shift).min(30);
    Duration::from_secs(secs)
}

#[derive(Debug, Clone)]
pub enum ConversationStreamMessage {
    Connected,
    Update(ConversationStreamUpdate),
    Disconnected(String),
}

/// Reads the hub's newest event id from `/api/health` so a fresh client can skip the history.
/// A hub that does not report `latest_event_id` is an error: connecting with cursor 0 would
/// replay the entire event log.
pub async fn seed_event_cursor(client: &HubClient) -> Result<i64, HubError> {
    let health = client.health().await?;
    health.latest_event_id.map(|id| id.max(0)).ok_or_else(|| {
        HubError::Decode(
            "GET /api/health: response has no latest_event_id (Hub too old for live events)"
                .to_string(),
        )
    })
}

pub async fn stream_global_events<F, C>(
    client: HubClient,
    mut after_cursor: i64,
    mut cancel_rx: watch::Receiver<bool>,
    mut on_event: F,
    mut on_connection: C,
) where
    F: FnMut(SseEvent) + Send,
    C: FnMut(bool, Option<String>) + Send,
{
    let mut attempt: u32 = 0;
    loop {
        if *cancel_rx.borrow() {
            break;
        }
        // A cursor of 0 makes the server replay the whole event log, so start from the
        // hub's current head instead. A failed lookup is reported and retried with backoff.
        let connect_res = tokio::select! {
            _ = cancel_rx.changed() => {
                if *cancel_rx.borrow() {
                    break;
                }
                continue;
            }
            res = async {
                let cursor = if after_cursor > 0 {
                    after_cursor
                } else {
                    seed_event_cursor(&client).await?
                };
                let path = format!("/api/events?after={}", cursor.max(0));
                let last_id = (cursor > 0).then(|| cursor.to_string());
                client
                    .open_sse(&path, last_id.as_deref())
                    .await
                    .map(|resp| (cursor, resp))
            } => res,
        };

        match connect_res {
            Ok((cursor, resp)) => {
                after_cursor = cursor;
                attempt = 0;
                on_connection(true, None);
                let mut stream = resp.bytes_stream();
                let mut parser = SseParser::new();
                loop {
                    tokio::select! {
                        _ = cancel_rx.changed() => {
                            if *cancel_rx.borrow() {
                                return;
                            }
                        }
                        chunk = stream.next() => {
                            match chunk {
                                Some(Ok(bytes)) => {
                                    for ev in parser.feed(&bytes) {
                                        if let Some(id_str) = &ev.id {
                                            if let Ok(parsed) = id_str.trim().parse::<i64>() {
                                                after_cursor = after_cursor.max(parsed);
                                            }
                                        }
                                        on_event(ev);
                                    }
                                }
                                Some(Err(err)) => {
                                    on_connection(false, Some(error_chain(&err)));
                                    break;
                                }
                                None => {
                                    on_connection(false, Some("Event stream closed".to_string()));
                                    break;
                                }
                            }
                        }
                    }
                }
            }
            Err(err) => {
                on_connection(false, Some(err.to_string()));
            }
        }

        if *cancel_rx.borrow() {
            break;
        }
        let delay = backoff_delay(attempt);
        attempt = attempt.saturating_add(1);
        tokio::select! {
            _ = cancel_rx.changed() => {
                if *cancel_rx.borrow() {
                    break;
                }
            }
            _ = tokio::time::sleep(delay) => {}
        }
    }
}

pub async fn stream_conversation_events<F>(
    client: HubClient,
    task_id: String,
    mut after: i64,
    mut dev_after: i64,
    mut cancel_rx: watch::Receiver<bool>,
    mut on_message: F,
) where
    F: FnMut(ConversationStreamMessage) + Send,
{
    let mut attempt: u32 = 0;
    loop {
        if *cancel_rx.borrow() {
            break;
        }
        let path = format!(
            "/api/conversations/{}/events?after={}&devAfter={}",
            HubClient::encode_segment(&task_id),
            after.max(0),
            dev_after.max(0)
        );
        let last_id = format!("{}:{}", after.max(0), dev_after.max(0));
        let connect_res: Result<reqwest::Response, HubError> = tokio::select! {
            _ = cancel_rx.changed() => {
                if *cancel_rx.borrow() {
                    break;
                }
                continue;
            }
            res = client.open_sse(&path, Some(&last_id)) => res,
        };

        match connect_res {
            Ok(resp) => {
                attempt = 0;
                on_message(ConversationStreamMessage::Connected);
                let mut stream = resp.bytes_stream();
                let mut parser = SseParser::new();
                loop {
                    tokio::select! {
                        _ = cancel_rx.changed() => {
                            if *cancel_rx.borrow() {
                                return;
                            }
                        }
                        chunk = stream.next() => {
                            match chunk {
                                Some(Ok(bytes)) => {
                                    let mut stream_err = false;
                                    for ev in parser.feed(&bytes) {
                                        if ev.event == "stream-error" {
                                            on_message(ConversationStreamMessage::Disconnected(ev.data));
                                            stream_err = true;
                                            break;
                                        }
                                        if ev.event == "update" || ev.event == "message" {
                                            if let Ok(update) = serde_json::from_str::<ConversationStreamUpdate>(&ev.data) {
                                                after = after.max(update.cursor);
                                                dev_after = dev_after.max(update.dev_cursor);
                                                on_message(ConversationStreamMessage::Update(update));
                                            }
                                        }
                                    }
                                    if stream_err {
                                        break;
                                    }
                                }
                                Some(Err(err)) => {
                                    on_message(ConversationStreamMessage::Disconnected(error_chain(&err)));
                                    break;
                                }
                                None => {
                                    on_message(ConversationStreamMessage::Disconnected("Conversation stream closed".to_string()));
                                    break;
                                }
                            }
                        }
                    }
                }
            }
            Err(err) => {
                on_message(ConversationStreamMessage::Disconnected(err.to_string()));
            }
        }

        if *cancel_rx.borrow() {
            break;
        }
        let delay = backoff_delay(attempt);
        attempt = attempt.saturating_add(1);
        tokio::select! {
            _ = cancel_rx.changed() => {
                if *cancel_rx.borrow() {
                    break;
                }
            }
            _ = tokio::time::sleep(delay) => {}
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_multiline_data_and_crlf_and_comments() {
        let mut parser = SseParser::new();
        let ev1 = parser.feed(b": connected\r\n\r\n");
        assert!(ev1.is_empty());

        let ev2 = parser.feed(b"id: 42\r\nevent: update\r\ndata: {\"a\":1,\r\ndata: \"b\":2}\r\n\r\n");
        assert_eq!(ev2.len(), 1);
        assert_eq!(ev2[0].event, "update");
        assert_eq!(ev2[0].id.as_deref(), Some("42"));
        assert_eq!(ev2[0].data, "{\"a\":1,\n\"b\":2}");
    }

    #[test]
    fn parses_split_chunks_and_utf8_boundaries() {
        let mut parser = SseParser::new();
        let payload = "id: 7\nevent: task.updated\ndata: {\"text\":\"héllo 🚀\"}\n\n".as_bytes();
        let mut collected = Vec::new();
        for chunk in payload.chunks(3) {
            collected.extend(parser.feed(chunk));
        }
        assert_eq!(collected.len(), 1);
        assert_eq!(collected[0].event, "task.updated");
        assert_eq!(collected[0].id.as_deref(), Some("7"));
        assert_eq!(collected[0].data, "{\"text\":\"héllo 🚀\"}");
    }

    #[test]
    fn defaults_event_to_message_and_ignores_comments_mid_event() {
        let mut parser = SseParser::new();
        let out = parser.feed(b": keepalive\ndata: hello\n: mid comment\ndata: world\n\n");
        assert_eq!(out.len(), 1);
        assert_eq!(out[0].event, "message");
        assert_eq!(out[0].data, "hello\nworld");
        assert_eq!(out[0].id, None);
    }

    #[test]
    fn health_deserializes_latest_event_id() {
        let raw = r#"{"ok":true,"latest_event_id":382687,"service":"agent-hub"}"#;
        let health: crate::api::types::HealthStatus = serde_json::from_str(raw).expect("parse");
        assert_eq!(health.ok, Some(true));
        assert_eq!(health.latest_event_id, Some(382687));

        let legacy: crate::api::types::HealthStatus =
            serde_json::from_str(r#"{"ok":true}"#).expect("parse legacy");
        assert_eq!(legacy.latest_event_id, None);
    }

    async fn serve_once(
        listener: &tokio::net::TcpListener,
        response: &str,
    ) -> String {
        use tokio::io::{AsyncReadExt as _, AsyncWriteExt as _};
        let (mut stream, _) = listener.accept().await.expect("accept");
        let mut buf = vec![0u8; 4096];
        let n = stream.read(&mut buf).await.expect("read");
        stream.write_all(response.as_bytes()).await.expect("write");
        String::from_utf8_lossy(&buf[..n]).to_string()
    }

    #[tokio::test]
    async fn global_stream_seeds_cursor_from_health_instead_of_replaying() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.expect("bind");
        let addr = listener.local_addr().expect("addr");
        let (requests_tx, mut requests_rx) = tokio::sync::mpsc::unbounded_channel::<String>();

        let server = tokio::spawn(async move {
            let health = "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 42\r\nConnection: close\r\n\r\n{\"ok\":true,\"latest_event_id\":382687,\"x\":1}";
            let req = serve_once(&listener, health).await;
            requests_tx.send(req).expect("send");
            let sse = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\nid: 382688\nevent: task.updated\ndata: {}\n\n";
            let req = serve_once(&listener, sse).await;
            requests_tx.send(req).expect("send");
        });

        let client = HubClient::new(format!("http://{addr}")).expect("client");
        let (cancel_tx, cancel_rx) = watch::channel(false);
        let (events_tx, mut events_rx) = tokio::sync::mpsc::unbounded_channel::<SseEvent>();
        let stream = tokio::spawn(stream_global_events(
            client,
            0,
            cancel_rx,
            move |ev| {
                let _ = events_tx.send(ev);
            },
            |_connected, _err| {},
        ));

        let health_req = tokio::time::timeout(Duration::from_secs(5), requests_rx.recv())
            .await
            .expect("health request in time")
            .expect("health request");
        assert!(health_req.starts_with("GET /api/health "), "got: {health_req}");

        let events_req = tokio::time::timeout(Duration::from_secs(5), requests_rx.recv())
            .await
            .expect("events request in time")
            .expect("events request");
        assert!(
            events_req.starts_with("GET /api/events?after=382687 "),
            "must not connect with cursor 0, got: {events_req}"
        );
        assert!(
            events_req.to_ascii_lowercase().contains("last-event-id: 382687"),
            "got: {events_req}"
        );

        let ev = tokio::time::timeout(Duration::from_secs(5), events_rx.recv())
            .await
            .expect("event in time")
            .expect("event");
        assert_eq!(ev.id.as_deref(), Some("382688"));

        let _ = cancel_tx.send(true);
        tokio::time::timeout(Duration::from_secs(5), stream)
            .await
            .expect("stream stops")
            .expect("join");
        server.await.expect("server");
    }

    #[tokio::test]
    async fn seed_event_cursor_rejects_health_without_latest_event_id() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.expect("bind");
        let addr = listener.local_addr().expect("addr");
        let server = tokio::spawn(async move {
            let health = "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 11\r\nConnection: close\r\n\r\n{\"ok\":true}";
            serve_once(&listener, health).await;
        });
        let client = HubClient::new(format!("http://{addr}")).expect("client");
        let err = seed_event_cursor(&client).await.expect_err("no cursor available");
        assert!(err.to_string().contains("latest_event_id"), "got: {err}");
        server.await.expect("server");
    }

    #[test]
    fn backoff_caps_at_30_seconds() {
        assert_eq!(backoff_delay(0), Duration::from_secs(1));
        assert_eq!(backoff_delay(1), Duration::from_secs(2));
        assert_eq!(backoff_delay(2), Duration::from_secs(4));
        assert_eq!(backoff_delay(4), Duration::from_secs(16));
        assert_eq!(backoff_delay(5), Duration::from_secs(30));
        assert_eq!(backoff_delay(20), Duration::from_secs(30));
    }
}
