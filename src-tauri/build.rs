fn main() {
    // Listing the commands makes each one need a permission, granted only to the main window
    // (capabilities/default.json), so the Spotify sign-in windows can't call any of them.
    let commands = &[
        "api_request",
        "set_token",
        "open_external",
        "spotify_web_login",
        "spotify_sign_in",
    ];
    let attributes = tauri_build::Attributes::new()
        .app_manifest(tauri_build::AppManifest::new().commands(commands));
    tauri_build::try_build(attributes).expect("tauri build script failed")
}
