//! A thin shell: the UI is the Mac mini service's web UI, and these commands back the bridge it
//! expects (desktop/bridge.ts). There is no database or Spotify client here.

mod events;
mod service;
mod sign_in;
mod token;

use std::sync::Arc;

use tauri::{AppHandle, Emitter, Manager, State};
use tauri_plugin_opener::OpenerExt;
use tokio::sync::Notify;

use service::{Reply, Service};

#[derive(Default)]
struct Shell {
    service: Service,
    token_changed: Notify,
}

#[tauri::command]
async fn api_request(
    shell: State<'_, Arc<Shell>>,
    method: String,
    path: String,
    body: Option<String>,
) -> Result<Reply, String> {
    let token = token::load()?;
    shell.service.request(&method, &path, body, token.as_deref()).await
}

#[tauri::command]
fn set_token(shell: State<'_, Arc<Shell>>, token: String) -> Result<(), String> {
    token::save(&token)?;
    shell.token_changed.notify_one();
    Ok(())
}

#[tauri::command]
fn open_external(app: AppHandle, url: String) -> Result<(), String> {
    let parsed = url::Url::parse(&url).map_err(|e| e.to_string())?;
    if !matches!(parsed.scheme(), "http" | "https" | "spotify") {
        return Err("Only web and Spotify links can be opened".into());
    }
    app.opener()
        .open_url(parsed.as_str(), None::<&str>)
        .map_err(|e| e.to_string())
}

/// Opens Spotify's own sign-in page in a small app window. The player embeds share this app's
/// browser storage, so once signed in there they play full songs instead of 30 s previews (a
/// browser where you're signed in to Spotify does the same). The window closes itself when
/// Spotify sends it on to the web player, and the main window hears `spotify-web-login`.
/// The window has no access to the app's commands (capabilities cover only "main").
/// Async on purpose: a window built from a synchronous command hangs blank on Windows.
#[tauri::command]
async fn spotify_web_login(app: AppHandle) -> Result<(), String> {
    const LABEL: &str = "spotify-web-login";
    if let Some(w) = app.get_webview_window(LABEL) {
        return w.set_focus().map_err(|e| e.to_string());
    }
    let url = "https://accounts.spotify.com/login?continue=https%3A%2F%2Fopen.spotify.com%2F"
        .parse()
        .map_err(|e: url::ParseError| e.to_string())?;
    let handle = app.clone();
    tauri::WebviewWindowBuilder::new(&app, LABEL, tauri::WebviewUrl::External(url))
        .title("Sign in to Spotify for full-length playback")
        .inner_size(480.0, 760.0)
        .on_page_load(move |window, payload| {
            let done = payload.event() == tauri::webview::PageLoadEvent::Finished
                && payload.url().host_str() == Some("open.spotify.com");
            if done {
                let _ = handle.emit("spotify-web-login", ());
                tauri::async_runtime::spawn(async move {
                    let _ = window.close();
                });
            }
        })
        .build()
        .map_err(|e| e.to_string())?;
    Ok(())
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let shell = Arc::new(Shell::default());
    tauri::Builder::default()
        .plugin(tauri_plugin_opener::init())
        .manage(shell.clone())
        .setup(move |app| {
            let handle = app.handle().clone();
            tauri::async_runtime::spawn(async move {
                events::relay(handle, &shell.service, &shell.token_changed).await;
            });
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            api_request,
            set_token,
            open_external,
            spotify_web_login,
            sign_in::spotify_sign_in
        ])
        .run(tauri::generate_context!())
        .expect("error while running Spotify Sorter");
}
