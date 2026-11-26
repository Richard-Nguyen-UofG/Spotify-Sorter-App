//! Relays the service's server-sent events (GET /api/events) to the page, reconnecting.

use std::time::Duration;

use tauri::{AppHandle, Emitter};
use tokio::sync::Notify;

use crate::service::{client_builder, Service};
use crate::token;

const RELAYED: [&str; 4] = ["sync-progress", "ml-progress", "ml-scored", "login-complete"];
/// The service sends a ping every 25 s, so a longer silence means the connection is gone.
const SILENCE_LIMIT: Duration = Duration::from_secs(70);

/// Runs for the life of the app. `token_changed` drops the connection to start over.
pub async fn relay(app: AppHandle, service: &Service, token_changed: &Notify) {
    loop {
        let wait = match token::load() {
            Ok(Some(token)) => tokio::select! {
                connected = stream(&app, service, &token) => Duration::from_secs(if connected { 1 } else { 5 }),
                _ = token_changed.notified() => continue,
            },
            _ => Duration::from_secs(60),
        };
        tokio::select! {
            _ = tokio::time::sleep(wait) => {}
            _ = token_changed.notified() => {}
        }
    }
}

/// Reads one connection until it ends. Returns whether it ever connected.
async fn stream(app: &AppHandle, service: &Service, token: &str) -> bool {
    let Ok(client) = client_builder().read_timeout(SILENCE_LIMIT).build() else {
        return false;
    };
    for (index, base) in service.order() {
        let request = client.get(format!("{base}/api/events")).bearer_auth(token);
        let Ok(mut response) = request.send().await else {
            continue;
        };
        if !response.status().is_success() {
            continue;
        }
        service.prefer(index);
        let mut parser = Parser::default();
        while let Ok(Some(chunk)) = response.chunk().await {
            for (name, data) in parser.push(&chunk) {
                if RELAYED.contains(&name.as_str()) {
                    let payload = serde_json::from_str(&data)
                        .unwrap_or(serde_json::Value::String(data));
                    let _ = app.emit(&name, payload);
                }
            }
        }
        return true;
    }
    false
}

/// Splits a server-sent event stream into (event, data) pairs; chunks can end anywhere.
#[derive(Default)]
struct Parser {
    buffer: Vec<u8>,
    event: String,
    data: Vec<String>,
}

impl Parser {
    fn push(&mut self, chunk: &[u8]) -> Vec<(String, String)> {
        self.buffer.extend_from_slice(chunk);
        let mut events = Vec::new();
        while let Some(end) = self.buffer.iter().position(|&b| b == b'\n') {
            let line: Vec<u8> = self.buffer.drain(..=end).collect();
            let line = String::from_utf8_lossy(&line);
            let line = line.trim_end_matches(['\r', '\n']);
            if line.is_empty() {
                let event = std::mem::take(&mut self.event);
                let data = std::mem::take(&mut self.data);
                if !event.is_empty() && !data.is_empty() {
                    events.push((event, data.join("\n")));
                }
            } else if let Some((field, value)) = line.split_once(':') {
                let value = value.strip_prefix(' ').unwrap_or(value);
                match field {
                    "event" => self.event = value.to_owned(),
                    "data" => self.data.push(value.to_owned()),
                    _ => {} // comments (": ping") and fields we don't use
                }
            }
        }
        events
    }
}

#[cfg(test)]
mod tests {
    use super::Parser;

    #[test]
    fn parses_events_split_across_chunks_and_ignores_pings() {
        let mut parser = Parser::default();
        let stream = ": connected\n\nevent: sync-progress\ndata: {\"message\":\"Élan\"}\n\n: ping\n\nevent: ml-scored\r\ndata: {}\r\n\r\n";
        let mut events = Vec::new();
        for byte in stream.as_bytes() {
            events.extend(parser.push(&[*byte]));
        }
        assert_eq!(
            events,
            [
                ("sync-progress".to_owned(), "{\"message\":\"Élan\"}".to_owned()),
                ("ml-scored".to_owned(), "{}".to_owned()),
            ]
        );
    }
}
