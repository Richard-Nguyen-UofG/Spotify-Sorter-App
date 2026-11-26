# Spotify Sorter (desktop shell)

A Windows window onto the Spotify Sorter service on the Mac mini, for a weekly Liked Songs
routine: file each finished song into the right playlists and unlike it, in one batch, with undo.

Built with [Tauri 2](https://tauri.app). The service (in the iOS-Super-App repo,
`Services/SpotifySorter`, design in `docs/modules/SPOTIFY-SORTER.md`) holds the database, the
Spotify login, syncing, the daily job and the audio/lyrics analysis. This app has none of them:
it needs the Mac mini to be reachable.

## Where the code is

| Folder | What |
|---|---|
| `src/` | A copy of the service's web UI. **Never edit it here**; change it on the Mac and re-copy |
| `desktop/` | The desktop entry and the `window.__superWeb` bridge the UI expects |
| `src-tauri/` | The commands behind the bridge: HTTP, events, token, links, Spotify sign-in |

`npm run sync-ui` replaces `src/` with
`mac-mini:GitHub/SuperHub/iOS-Super-App/Services/SpotifySorter/web/src` (the working tree, over
SSH; set `SPOTIFY_SORTER_UI` to copy from elsewhere). Then rebuild.

## Setup

1. Install [Rust](https://rustup.rs) and Node.js 20+.
2. `npm install`
3. `npm run package`, then run the installer in `src-tauri/target/release/bundle/nsis`.
4. On first launch, paste the service token (`spotify-sorter-srv token` on the Mac mini).

| Command | What it does |
|---|---|
| `npm run app` | Runs the app in development mode (talks to the real service) |
| `npm run package` | Builds the Windows installer |
| `npm run sync-ui` | Re-copies the shared UI from the Mac mini |
| `npm run typecheck` | Type-checks the frontend |
| `npm test` | Runs the Rust tests |

## How it talks to the service

- Addresses: `http://192.168.2.80:8899`, then `http://richards-mac-mini.tail3bb0f5.ts.net:8899`
  (the second is unused here: this PC is on the Mac mini's network and doesn't need Tailscale).
- The token is kept in Windows Credential Manager (`spotify-sorter`, `service_token`).
- Writes change the real Spotify library, so each is sent exactly once, to an address whose
  `/api/health` just answered, with a 2-hour timeout. Only reads try the other address. A write
  whose answer was lost may have happened.
- Progress arrives over `GET /api/events`, which reconnects by itself.

## Spotify sign-ins

- The **service's** sign-in (about every six months, one for every device): when the app shows
  **Sign in to Spotify**, it opens Spotify's page in its own window, stops the redirect before it is
  requested (`src-tauri/src/sign_in.rs`), and hands that URL to the service (`POST /api/login/complete`). The window shares the
  embedded player's browser storage. Setting the Client ID on a new install still needs a browser
  that reaches the service as `localhost`:
  `ssh -L 8899:127.0.0.1:8899 -L 8898:127.0.0.1:8898 mac-mini`, then `http://localhost:8899`.
- **Only 30 s previews? Sign in once** (under the player) signs this app's own browser storage in
  to Spotify, so the embedded player plays full songs.

## Before the move

Up to commit `812bf3a` this was a standalone app with its own SQLite database, Spotify client,
daily Task Scheduler task and Python analysis. Its database is left in
`%APPDATA%\com.richardnguyen.spotifysorter\sorter.db` as a backup.
