//! The service token, kept in Windows Credential Manager and nowhere else.

/// Same service name as the old app's Spotify login ("refresh_token"), a different entry.
fn entry() -> keyring::Result<keyring::Entry> {
    keyring::Entry::new("spotify-sorter", "service_token")
}

pub fn load() -> Result<Option<String>, String> {
    match entry().and_then(|e| e.get_password()) {
        Ok(token) => Ok(Some(token)),
        Err(keyring::Error::NoEntry) => Ok(None),
        Err(e) => Err(format!("Couldn't read the service token from Credential Manager: {e}")),
    }
}

pub fn save(token: &str) -> Result<(), String> {
    let token = token.trim();
    if token.is_empty() || !token.chars().all(|c| c.is_ascii_graphic()) {
        return Err("That doesn't look like a service token.".into());
    }
    entry()
        .and_then(|e| e.set_password(token))
        .map_err(|e| format!("Couldn't save the service token to Credential Manager: {e}"))
}
