import { useEffect, useState } from 'react';
import { api, errorText, onLoginComplete, type Status } from '../api';

export default function Login({ status, onChanged }: { status: Status; onChanged: () => Promise<void> }) {
  const [clientId, setClientId] = useState('');
  const [busy, setBusy] = useState(false);
  const [authUrl, setAuthUrl] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const off = onLoginComplete(() => {
      setBusy(false);
      setAuthUrl(null);
      void onChanged();
    });
    return () => void off.then((fn) => fn());
  }, [onChanged]);

  const saveClientId = async () => {
    setError(null);
    try {
      await api.setClientId(clientId);
      await onChanged();
    } catch (e) {
      setError(errorText(e));
    }
  };

  const login = async () => {
    setBusy(true);
    setError(null);
    try {
      const { authUrl: url } = await api.loginStart();
      setAuthUrl(url);
      await api.openExternal(url);
    } catch (e) {
      setBusy(false);
      setError(errorText(e));
    }
  };

  const cancel = async () => {
    setBusy(false);
    setAuthUrl(null);
    await api.cancelLogin().catch(() => {});
  };

  return (
    <div className="login">
      <div className="login-card">
        <h1>Spotify Sorter</h1>
        <p className="muted">File your finished Liked Songs into the right playlists, then unlike them in one go.</p>

        {api.canSignIn() && status.hasClientId ? (
          <>
            <p>Sign in once, here or on your other device. It covers both.</p>
            <button disabled={busy} onClick={() => {
              setBusy(true);
              setError(null);
              api.signIn()
                .then(async (done) => { if (done) await onChanged(); })
                .catch((e) => setError(errorText(e)))
                .finally(() => setBusy(false));
            }}>
              {busy ? 'Signing in…' : 'Sign in to Spotify'}
            </button>
          </>
        ) : api.isNativeiOS() ? (
          // The sign-in redirects to 127.0.0.1, which on the phone isn't the Mac mini.
          <>
            <p>
              The Mac mini isn't signed in to Spotify. Sign in once from a computer: open the Spotify Sorter
              page there (see the setup notes), then come back and reload.
            </p>
            <button className="ghost" onClick={() => void onChanged()}>Check again</button>
          </>
        ) : !status.hasClientId ? (
          <>
            <label className="field">
              <span>Spotify Client ID</span>
              <input value={clientId} onChange={(e) => setClientId(e.target.value)} placeholder="From developer.spotify.com/dashboard" />
            </label>
            <button onClick={saveClientId} disabled={!clientId.trim()}>Save</button>
          </>
        ) : (
          <>
            <ol className="steps">
              <li>
                In your Spotify Developer Dashboard app, make sure this Redirect URI is saved: <code>{status.redirectUri}</code>
              </li>
              <li>
                Click Connect in a browser on the Mac mini (or one with SSH forwards to ports 8899 and 8898), approve Spotify's page, and the service keeps the login.
              </li>
            </ol>
            {busy ? (
              <div className="login-wait">
                <span className="muted">Waiting for callback on {status.redirectUri}…</span>
                <button className="ghost" onClick={cancel}>Cancel</button>
              </div>
            ) : (
              <button onClick={login}>Connect with Spotify</button>
            )}
            {authUrl && (
              <p className="muted small">
                If no browser opened automatically, open this link on the Mac mini:{' '}
                <code>{authUrl}</code>
              </p>
            )}
          </>
        )}
        {error && <p className="error-text">{error}</p>}
      </div>
    </div>
  );
}
