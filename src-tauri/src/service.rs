//! HTTP calls to the Spotify Sorter service on the Mac mini.
//!
//! Writes change the real Spotify library, so they are sent exactly once: first find an address
//! whose health check answers, then send there and never again. Only GETs try the other address.

use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::Duration;

use reqwest::{redirect, Client, Method};

/// The home network first, then Tailscale.
const BASES: [&str; 2] = [
    "http://192.168.2.80:8899",
    "http://richards-mac-mini.tail3bb0f5.ts.net:8899",
];
const CONNECT_TIMEOUT: Duration = Duration::from_secs(3);
const HEALTH_TIMEOUT: Duration = Duration::from_secs(4);
const GET_TIMEOUT: Duration = Duration::from_secs(10 * 60);
/// A large sync or an analysis run answers only when it has finished.
const WRITE_TIMEOUT: Duration = Duration::from_secs(2 * 60 * 60);

#[derive(Debug, serde::Serialize)]
pub struct Reply {
    pub status: u16,
    pub body: String,
}

pub struct Service {
    bases: Vec<String>,
    /// The address that last answered, tried first next time.
    preferred: AtomicUsize,
    client: Client,
}

/// A client that sends each request once: no redirects, no retries, no system proxy.
pub fn client_builder() -> reqwest::ClientBuilder {
    Client::builder()
        .no_proxy()
        .redirect(redirect::Policy::none())
        .retry(reqwest::retry::never())
        .connect_timeout(CONNECT_TIMEOUT)
}

impl Default for Service {
    fn default() -> Self {
        Self::new(BASES.iter().map(|b| (*b).to_owned()).collect())
    }
}

impl Service {
    fn new(bases: Vec<String>) -> Self {
        // No idle connections are reused: a stale one is what makes the HTTP library resend.
        let client = client_builder()
            .pool_max_idle_per_host(0)
            .tcp_keepalive(Duration::from_secs(60))
            .build()
            .expect("HTTP client");
        Self { bases, preferred: AtomicUsize::new(0), client }
    }

    /// Addresses in the order to try them.
    pub fn order(&self) -> Vec<(usize, &str)> {
        let first = self.preferred.load(Ordering::Relaxed);
        let n = self.bases.len();
        (0..n).map(|i| (first + i) % n).map(|i| (i, self.bases[i].as_str())).collect()
    }

    pub fn prefer(&self, index: usize) {
        self.preferred.store(index, Ordering::Relaxed);
    }

    pub async fn request(
        &self,
        method: &str,
        path: &str,
        body: Option<String>,
        token: Option<&str>,
    ) -> Result<Reply, String> {
        let method = match method {
            "GET" => Method::GET,
            "POST" => Method::POST,
            "PUT" => Method::PUT,
            "DELETE" => Method::DELETE,
            other => return Err(format!("Unsupported method {other}")),
        };
        // Starting with "/" keeps the page from changing the host the token is sent to.
        if !path.starts_with("/api/") {
            return Err("Only the service's /api/ paths can be requested".into());
        }
        if method == Method::GET {
            self.read(path, token).await
        } else {
            self.write(method, path, body, token).await
        }
    }

    async fn send(
        &self,
        method: Method,
        url: String,
        body: Option<String>,
        token: Option<&str>,
        timeout: Duration,
    ) -> reqwest::Result<Reply> {
        let mut request = self.client.request(method, url).timeout(timeout);
        // Without a token the service answers 401, and the UI asks for one.
        if let Some(token) = token {
            request = request.bearer_auth(token);
        }
        if let Some(body) = body {
            request = request.header("Content-Type", "application/json").body(body);
        }
        let response = request.send().await?;
        let status = response.status().as_u16();
        Ok(Reply { status, body: response.text().await? })
    }

    async fn read(&self, path: &str, token: Option<&str>) -> Result<Reply, String> {
        let mut last = String::new();
        for (index, base) in self.order() {
            match self.send(Method::GET, format!("{base}{path}"), None, token, GET_TIMEOUT).await {
                Ok(reply) => {
                    self.prefer(index);
                    return Ok(reply);
                }
                Err(e) => last = e.to_string(),
            }
        }
        Err(format!("Can't reach the Mac mini at either address ({last})"))
    }

    async fn healthy(&self) -> Option<&str> {
        for (index, base) in self.order() {
            let url = format!("{base}/api/health");
            let reply = self.send(Method::GET, url, None, None, HEALTH_TIMEOUT).await;
            if reply.is_ok_and(|r| r.status == 200 && r.body.contains("spotify-sorter")) {
                self.prefer(index);
                return Some(base);
            }
        }
        None
    }

    async fn write(
        &self,
        method: Method,
        path: &str,
        body: Option<String>,
        token: Option<&str>,
    ) -> Result<Reply, String> {
        let Some(base) = self.healthy().await else {
            return Err("Can't reach the Mac mini at either address, so nothing was sent.".into());
        };
        self.send(method, format!("{base}{path}"), body, token, WRITE_TIMEOUT)
            .await
            .map_err(|e| {
                if e.is_connect() {
                    format!("Couldn't connect to the Mac mini, so nothing was sent ({e})")
                } else {
                    format!(
                        "Lost the Mac mini's answer after sending. The change may or may not have \
                         happened; check before trying again ({e})"
                    )
                }
            })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Read, Write};
    use std::net::TcpListener;
    use std::sync::{Arc, Mutex};

    /// A one-thread HTTP server. `answer` returns the raw response, or None to hang up.
    fn fake(
        answer: impl Fn(&str) -> Option<String> + Send + 'static,
    ) -> (String, Arc<Mutex<Vec<String>>>) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let base = format!("http://{}", listener.local_addr().unwrap());
        let seen = Arc::new(Mutex::new(Vec::new()));
        let log = seen.clone();
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let mut stream = stream.unwrap();
                let mut buf = [0u8; 4096];
                let n = stream.read(&mut buf).unwrap_or(0);
                let request = String::from_utf8_lossy(&buf[..n]).into_owned();
                let line = request.lines().next().unwrap_or_default().replace(" HTTP/1.1", "");
                log.lock().unwrap().push(line.clone());
                if let Some(response) = answer(&line) {
                    let _ = stream.write_all(response.as_bytes());
                }
            }
        });
        (base, seen)
    }

    fn http(status: &str, body: &str) -> Option<String> {
        Some(format!(
            "HTTP/1.1 {status}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        ))
    }

    fn working(line: &str) -> Option<String> {
        if line.contains("/api/health") {
            http("200 OK", r#"{"ok":true,"service":"spotify-sorter"}"#)
        } else {
            http("200 OK", "{}")
        }
    }

    /// An address nothing listens on.
    fn dead() -> String {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        format!("http://{}", listener.local_addr().unwrap())
    }

    #[tokio::test]
    async fn a_write_goes_once_to_the_address_that_answers() {
        let (base, seen) = fake(working);
        let service = Service::new(vec![dead(), base]);
        let reply = service.request("POST", "/api/commit", None, Some("t")).await.unwrap();
        assert_eq!(reply.status, 200);
        assert_eq!(*seen.lock().unwrap(), ["GET /api/health", "POST /api/commit"]);
    }

    #[tokio::test]
    async fn a_write_is_not_resent_when_the_answer_is_lost() {
        let (first, first_seen) =
            fake(|line| if line.starts_with("GET") { working(line) } else { None });
        let (second, second_seen) = fake(working);
        let service = Service::new(vec![first, second]);
        let error = service.request("POST", "/api/commit", None, None).await.unwrap_err();
        assert!(error.contains("may or may not"), "{error}");
        assert_eq!(*first_seen.lock().unwrap(), ["GET /api/health", "POST /api/commit"]);
        assert!(second_seen.lock().unwrap().is_empty());
    }

    #[tokio::test]
    async fn a_write_does_not_follow_redirects() {
        let (base, seen) = fake(|line| {
            if line.starts_with("GET") {
                working(line)
            } else {
                Some("HTTP/1.1 307 Temporary Redirect\r\nLocation: /api/again\r\nContent-Length: 0\r\n\r\n".into())
            }
        });
        let service = Service::new(vec![base]);
        let reply = service.request("DELETE", "/api/stage/x", None, None).await.unwrap();
        assert_eq!(reply.status, 307);
        assert_eq!(*seen.lock().unwrap(), ["GET /api/health", "DELETE /api/stage/x"]);
    }

    #[tokio::test]
    async fn nothing_is_written_when_no_address_is_healthy() {
        let (impostor, seen) = fake(|_| http("200 OK", "<html>router</html>"));
        let service = Service::new(vec![dead(), impostor]);
        let error = service.request("POST", "/api/commit", None, None).await.unwrap_err();
        assert!(error.contains("nothing was sent"), "{error}");
        assert_eq!(*seen.lock().unwrap(), ["GET /api/health"]);
    }

    #[tokio::test]
    async fn a_read_falls_back_to_the_other_address_and_stays_there() {
        let (base, seen) = fake(working);
        let service = Service::new(vec![dead(), base]);
        assert_eq!(service.request("GET", "/api/status", None, None).await.unwrap().status, 200);
        assert_eq!(service.order()[0].0, 1);
        assert_eq!(*seen.lock().unwrap(), ["GET /api/status"]);
    }

    #[tokio::test]
    async fn only_api_paths_are_requested() {
        let service = Service::new(vec![dead()]);
        for path in ["@example.com/api/", "//example.com", "/other"] {
            assert!(service.request("GET", path, None, Some("t")).await.is_err());
        }
    }
}
