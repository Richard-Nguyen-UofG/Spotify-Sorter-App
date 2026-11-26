//! Signing the service in to Spotify: Spotify's authorize page in its own window, stopped at the
//! redirect. The window shares the embeds' browser storage and has no access to the app's commands.
//!
//! Cancelling a navigation in WebView2 (Tauri's `on_navigation`) still sends its request, so the
//! redirect is held at the network layer (DevTools protocol `Fetch`) and failed there. The
//! redirect URL carries a one-time code: don't log it.

use std::sync::{Arc, Mutex};

use serde_json::{json, Value};
use tauri::webview::PlatformWebview;
use tauri::{AppHandle, Manager, Url, WebviewUrl, WebviewWindowBuilder, WindowEvent};
use tokio::sync::oneshot;
use webview2_com::Microsoft::Web::WebView2::Win32::ICoreWebView2;
use webview2_com::{
    take_pwstr, CallDevToolsProtocolMethodCompletedHandler,
    DevToolsProtocolEventReceivedEventHandler,
};
use windows_core::{HSTRING, PWSTR};

const LABEL: &str = "spotify-sign-in";
const CANCELLED: &str = "CANCELLED";

/// The first result wins: the redirect, the window closing, or a failure to set up.
#[derive(Clone)]
struct Outcome(Arc<Mutex<Option<oneshot::Sender<Result<String, String>>>>>);

impl Outcome {
    fn finish(&self, result: Result<String, String>) {
        if let Some(sender) = self.0.lock().ok().and_then(|mut s| s.take()) {
            let _ = sender.send(result);
        }
    }
}

/// Opens `url` and returns the first address starting with `redirect_prefix` that it navigates
/// to, without requesting it. Closing the window first fails with `CANCELLED`.
/// Async on purpose: a window built from a synchronous command hangs blank on Windows.
#[tauri::command]
pub async fn spotify_sign_in(
    app: AppHandle,
    url: String,
    redirect_prefix: String,
) -> Result<String, String> {
    let url = Url::parse(&url).map_err(|e| e.to_string())?;
    if url.scheme() != "https" || redirect_prefix.is_empty() {
        return Err("Sign-in needs an https page and a redirect address".into());
    }
    if let Some(w) = app.get_webview_window(LABEL) {
        w.set_focus().map_err(|e| e.to_string())?;
        return Err("The Spotify sign-in window is already open.".into());
    }
    // Blank until the redirect is being intercepted.
    let blank = Url::parse("about:blank").map_err(|e| e.to_string())?;
    let window = WebviewWindowBuilder::new(&app, LABEL, WebviewUrl::External(blank))
        .title("Sign in to Spotify")
        .inner_size(480.0, 760.0)
        .build()
        .map_err(|e| e.to_string())?;
    let (sender, receiver) = oneshot::channel();
    let outcome = Outcome(Arc::new(Mutex::new(Some(sender))));
    let closed = outcome.clone();
    window.on_window_event(move |event| {
        if matches!(event, WindowEvent::Destroyed) {
            closed.finish(Err(CANCELLED.into()));
        }
    });
    let held = outcome.clone();
    window
        .with_webview(move |webview| {
            if let Err(e) = hold_redirect(webview, url, redirect_prefix, held.clone()) {
                held.finish(Err(format!("Couldn't open the sign-in page: {e}")));
            }
        })
        .map_err(|e| e.to_string())?;
    let result = receiver.await.unwrap_or_else(|_| Err(CANCELLED.into()));
    // Already gone if the user closed it.
    let _ = window.close();
    result
}

/// Turns the interception on, then loads `url`.
fn hold_redirect(
    webview: PlatformWebview,
    url: Url,
    prefix: String,
    outcome: Outcome,
) -> windows_core::Result<()> {
    // `*` and `?` are wildcards in a Fetch pattern.
    let literal = prefix.replace('\\', "\\\\").replace('*', "\\*").replace('?', "\\?");
    let patterns = json!({
        "patterns": [{ "urlPattern": format!("{literal}*"), "resourceType": "Document" }]
    });
    // SAFETY: with_webview runs this on the thread that owns the web view, where the COM calls
    // and their handlers belong.
    unsafe {
        let core = webview.controller().CoreWebView2()?;
        let paused = outcome.clone();
        let on_paused =
            DevToolsProtocolEventReceivedEventHandler::create(Box::new(move |core, args| {
                let (Some(core), Some(args)) = (core, args) else {
                    return Ok(());
                };
                let mut json = PWSTR::null();
                args.ParameterObjectAsJson(&mut json)?;
                let event: Value = serde_json::from_str(&take_pwstr(json)).unwrap_or_default();
                // Fail it first: only requests matching the pattern are ever paused.
                let fail = json!({ "requestId": event["requestId"], "errorReason": "Aborted" });
                call(&core, "Fetch.failRequest", &fail, |_| {})?;
                match event["request"]["url"].as_str() {
                    Some(url) if url.starts_with(&prefix) => paused.finish(Ok(url.to_owned())),
                    _ => {}
                }
                Ok(())
            }));
        let mut token = 0;
        core.GetDevToolsProtocolEventReceiver(&HSTRING::from("Fetch.requestPaused"))?
            .add_DevToolsProtocolEventReceived(&on_paused, &mut token)?;
        let target = core.clone();
        call(&core, "Fetch.enable", &patterns, move |enabled| {
            let loaded =
                enabled.and_then(|()| target.Navigate(&HSTRING::from(url.as_str())));
            if let Err(e) = loaded {
                outcome.finish(Err(format!("Couldn't open the sign-in page: {e}")));
            }
        })
    }
}

/// One DevTools protocol call; `done` hears whether it worked.
///
/// # Safety
/// Must run on the web view's own thread.
unsafe fn call(
    core: &ICoreWebView2,
    method: &str,
    params: &Value,
    done: impl FnOnce(windows_core::Result<()>) + 'static,
) -> windows_core::Result<()> {
    let handler = CallDevToolsProtocolMethodCompletedHandler::create(Box::new(move |status, _| {
        done(status);
        Ok(())
    }));
    core.CallDevToolsProtocolMethod(
        &HSTRING::from(method),
        &HSTRING::from(params.to_string()),
        &handler,
    )
}
