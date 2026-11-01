//! The daily background run (`spotify-sorter.exe --background`), started by Windows Task
//! Scheduler: syncs Liked Songs only, then runs the analysis, so songs liked during the week are
//! looked up (and failed lookups retried) before the next sorting session.
//!
//! It stays out of the open app's way: it does nothing while the app is open (the app syncs and
//! analyses itself), and if the app opens mid-run, the app's sync waits on the sync lock and its
//! analysis waits on the script's own lock. Locks are OS file locks, released if a process dies.

use std::fs::{File, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::json;

use crate::db::{self, Db};
use crate::error::{AppError, AppResult};
use crate::spotify::Spotify;
use crate::{ml, sync};

pub const FLAG: &str = "--background";
const TASK_NAME: &str = "Spotify Sorter daily sync";
/// Setting key; the run is on unless this is "0".
pub const ENABLED_SETTING: &str = "background_enabled";
/// Setting key with the latest run's outcome (JSON), shown in the app.
pub const LAST_RUN_SETTING: &str = "background_last_run";
const LOG_LINES_KEPT: usize = 400;

/// Where Tauri keeps the database (app data dir + the identifier in tauri.conf.json); the
/// background run has no Tauri app to ask.
fn default_db_path() -> PathBuf {
    PathBuf::from(std::env::var("APPDATA").unwrap_or_default())
        .join("com.richardnguyen.spotifysorter")
        .join("sorter.db")
}

fn lock_path(db_path: &Path, name: &str) -> PathBuf {
    let mut p = db_path.as_os_str().to_owned();
    p.push(format!(".{name}-lock"));
    PathBuf::from(p)
}

/// An exclusive lock on `<db>.<name>-lock`, or None if another process holds it.
pub fn try_lock(db_path: &Path, name: &str) -> Option<File> {
    let file = OpenOptions::new().create(true).write(true).truncate(false).open(lock_path(db_path, name)).ok()?;
    file.try_lock().ok()?;
    Some(file)
}

/// Held by the open app for as long as it runs. A launch that loses a race with the background
/// run's brief check retries for a moment; if that still fails, the app runs anyway (the sync
/// and analysis locks keep the two apart regardless).
pub fn hold_app_lock(db_path: &Path) -> Option<File> {
    for _ in 0..20 {
        if let Some(lock) = try_lock(db_path, "app") {
            return Some(lock);
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    None
}

/// Waits for the sync lock (any Spotify sync, the app's or the background run's). A Liked
/// Songs sync takes seconds, so two minutes means something is stuck.
pub async fn sync_lock(db_path: &Path) -> AppResult<File> {
    for _ in 0..240 {
        if let Some(lock) = try_lock(db_path, "sync") {
            return Ok(lock);
        }
        tokio::time::sleep(Duration::from_millis(500)).await;
    }
    Err(AppError::msg("Another sync has been running for over two minutes; try again shortly."))
}

// ---------------------------------------------------------------- the run

/// Entry point for `--background`. Never opens a window; everything goes to the log file and
/// the LAST_RUN_SETTING setting.
pub fn run() {
    let db_path = default_db_path();
    if !db_path.exists() {
        return; // the app has never been set up
    }
    let mut log_path = db_path.as_os_str().to_owned();
    log_path.push(".background.log");
    let mut log = Log::new(PathBuf::from(log_path));
    let Some(_one_at_a_time) = try_lock(&db_path, "background") else {
        return; // the previous background run is still going
    };
    if try_lock(&db_path, "app").is_none() {
        log.line("Skipped: the app is open (it syncs and analyses itself).");
        record(&db_path, "skipped", "the app was open", &mut log);
        return;
    }
    let outcome = tauri::async_runtime::block_on(work(&db_path, &mut log));
    let (result, summary) = match outcome {
        Ok(summary) => ("ok", summary),
        Err(e) => ("error", e.to_string()),
    };
    log.line(&format!("Finished ({result}): {summary}"));
    record(&db_path, result, &summary, &mut log);
}

async fn work(db_path: &Path, log: &mut Log) -> AppResult<String> {
    let conn = db::open(db_path)?;
    let client_id = db::get_setting(&conn, "client_id")?
        .or_else(|| option_env!("SPOTIFY_CLIENT_ID").map(str::to_owned))
        .unwrap_or_default();
    let db: Db = Arc::new(Mutex::new(conn));
    let spotify = Spotify::new(client_id, db.clone());
    let mut parts = Vec::new();

    // 1. Liked Songs. Problems here don't stop the analysis (re-checks don't need Spotify).
    if !spotify.has_login().await {
        parts.push("Liked Songs not synced: not signed in to Spotify".to_owned());
    } else if let Some(left) = spotify.cooldown_left("me/tracks") {
        parts.push(format!("Liked Songs not synced: Spotify asked for a pause ({left} s left)"));
    } else {
        let _sync = sync_lock(db_path).await?;
        match sync::sync_liked(&db, &spotify).await {
            Ok(n) => parts.push(format!("{n} liked songs synced")),
            Err(AppError::NotLoggedIn) => parts.push("Liked Songs not synced: Spotify sign-in expired".to_owned()),
            Err(e) => parts.push(format!("Liked Songs not synced: {e}")),
        }
    }
    log.line(parts.last().map(String::as_str).unwrap_or_default());

    // 2. Analysis: new songs' lookups, failed-lookup retries, scoring, then re-checks.
    if !ml::available(&db) {
        parts.push("analysis skipped (not set up)".to_owned());
        return Ok(parts.join("; "));
    }
    let mut last = String::new();
    let result = ml::run(&db, db_path, false, |stage, p| {
        // Each stage's final tally, not every progress tick.
        if p.done == p.total || matches!(stage, "scored" | "done" | "error" | "wait") {
            log.line(&format!("{stage}: {}", p.message));
            last = p.message;
        }
    })
    .await;
    match result {
        Ok(()) => parts.push(format!("analysis: {last}")),
        Err(e) => parts.push(format!("analysis failed: {e}")),
    }
    Ok(parts.join("; "))
}

fn record(db_path: &Path, result: &str, summary: &str, log: &mut Log) {
    let value = json!({ "at": chrono::Local::now().to_rfc3339(), "result": result, "summary": summary });
    if let Err(e) = db::open(db_path).and_then(|c| db::set_setting(&c, LAST_RUN_SETTING, &value.to_string())) {
        log.line(&format!("Couldn't save the run's outcome: {e}"));
    }
}

/// Appends to `<db>.background.log`, keeping the last LOG_LINES_KEPT lines.
struct Log {
    path: PathBuf,
}

impl Log {
    fn new(path: PathBuf) -> Self {
        if let Ok(text) = std::fs::read_to_string(&path) {
            let lines: Vec<&str> = text.lines().collect();
            if lines.len() > LOG_LINES_KEPT {
                let _ = std::fs::write(&path, lines[lines.len() - LOG_LINES_KEPT..].join("\n") + "\n");
            }
        }
        let log = Log { path };
        log.write(&format!("--- {}", chrono::Local::now().format("%Y-%m-%d %H:%M:%S")));
        log
    }

    fn line(&mut self, text: &str) {
        self.write(&format!("{} {text}", chrono::Local::now().format("%H:%M:%S")));
    }

    fn write(&self, text: &str) {
        if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(&self.path) {
            let _ = writeln!(f, "{text}");
        }
    }
}

// ---------------------------------------------------------------- Task Scheduler

/// Registers (or with `enabled` false, removes) the daily task, pointing at this exe. Called at
/// every launch so a reinstalled or moved app never leaves the task pointing at an old path.
/// Development builds never register one (it would run the dev exe).
pub fn sync_task(enabled: bool) -> AppResult<()> {
    if cfg!(debug_assertions) || !cfg!(windows) {
        return Ok(());
    }
    if !enabled {
        if !schtasks(&["/Query", "/TN", TASK_NAME])?.status.success() {
            return Ok(()); // nothing registered
        }
        let out = schtasks(&["/Delete", "/TN", TASK_NAME, "/F"])?;
        if !out.status.success() {
            return Err(AppError::msg(format!("Couldn't remove the daily task: {}", String::from_utf8_lossy(&out.stderr).trim())));
        }
        return Ok(());
    }
    register(TASK_NAME, &std::env::current_exe()?.to_string_lossy())
}

fn register(name: &str, exe: &str) -> AppResult<()> {
    let xml = task_xml(exe);
    let file = std::env::temp_dir().join("spotify-sorter-task.xml");
    // Task Scheduler expects the XML as UTF-16 (LE with BOM), matching the declaration.
    let mut bytes = vec![0xFF, 0xFE];
    bytes.extend(xml.encode_utf16().flat_map(u16::to_le_bytes));
    std::fs::write(&file, bytes)?;
    let out = schtasks(&["/Create", "/TN", name, "/XML", &file.to_string_lossy(), "/F"]);
    let _ = std::fs::remove_file(&file);
    let out = out?;
    if !out.status.success() {
        return Err(AppError::msg(format!("Couldn't register the daily task: {}", String::from_utf8_lossy(&out.stderr).trim())));
    }
    Ok(())
}

fn schtasks(args: &[&str]) -> AppResult<std::process::Output> {
    let mut cmd = std::process::Command::new("schtasks");
    cmd.args(args);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    Ok(cmd.output()?)
}

/// Daily at about 13:00 (plus up to 30 min at random), caught up as soon as possible when the PC
/// was off or asleep; only on mains power with a network, as the signed-in Windows user (Credential
/// Manager is per user), at low priority, and stopped after an hour at most.
fn task_xml(exe: &str) -> String {
    let exe = exe.replace('&', "&amp;").replace('<', "&lt;").replace('>', "&gt;");
    format!(
        r#"<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Syncs Spotify Sorter's Liked Songs and looks up new songs' audio, lyrics and genres, so they're ready when you sort. Turn it off in the app.</Description>
  </RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>2026-01-01T13:00:00</StartBoundary>
      <RandomDelay>PT30M</RandomDelay>
      <ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>
      <Enabled>true</Enabled>
    </CalendarTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>true</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>true</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <ExecutionTimeLimit>PT1H</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{exe}</Command>
      <Arguments>{FLAG}</Arguments>
    </Exec>
  </Actions>
</Task>
"#
    )
}

#[cfg(test)]
mod tests {
    #[test]
    fn locks_exclude_each_other_and_release_on_drop() {
        let dir = std::env::temp_dir().join(format!("sorter-locks-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let db = dir.join("t.db");
        let held = super::try_lock(&db, "sync").expect("free lock");
        assert!(super::try_lock(&db, "sync").is_none(), "second holder");
        assert!(super::try_lock(&db, "app").is_some(), "locks are independent");
        drop(held);
        assert!(super::try_lock(&db, "sync").is_some(), "released on drop");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// Registers the task under a test name with the real Task Scheduler, checks what Windows
    /// stored, then deletes it. `cargo test registers_with_task_scheduler -- --ignored`
    #[test]
    #[ignore]
    fn registers_with_task_scheduler() {
        let name = "Spotify Sorter test task (safe to delete)";
        super::register(name, r"C:\Program Files\Nothing Here\never-runs.exe").expect("register");
        let out = super::schtasks(&["/Query", "/TN", name, "/XML"]).unwrap();
        let _ = super::schtasks(&["/Delete", "/TN", name, "/F"]);
        let stored = String::from_utf8_lossy(&out.stdout);
        for expected in [
            "<StartWhenAvailable>true</StartWhenAvailable>",
            "<DisallowStartIfOnBatteries>true</DisallowStartIfOnBatteries>",
            "<RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>",
            "<LogonType>InteractiveToken</LogonType>",
            "<ExecutionTimeLimit>PT1H</ExecutionTimeLimit>",
            "<Arguments>--background</Arguments>",
            "never-runs.exe</Command>",
        ] {
            assert!(stored.contains(expected), "missing {expected} in:\n{stored}");
        }
        assert!(!super::schtasks(&["/Query", "/TN", name]).unwrap().status.success(), "deleted");
    }

    #[test]
    fn task_xml_escapes_the_path() {
        let xml = super::task_xml(r"C:\Users\A&B\spotify-sorter.exe");
        assert!(xml.contains(r"<Command>C:\Users\A&amp;B\spotify-sorter.exe</Command>"));
        assert!(xml.contains("<Arguments>--background</Arguments>"));
    }
}
