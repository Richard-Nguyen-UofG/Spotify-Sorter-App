import { useEffect, useState } from 'react';
import { api, errorText, onWebLogin, SIGNED_IN_EVENT } from '../api';

export default function Player({ trackId, onError, height, compact }: {
  trackId: string;
  onError: (e: unknown) => void;
  height?: number;
  /** Phone layouts: short button labels, and the rest lives in the menu. */
  compact?: boolean;
}) {
  const [connectStatus, setConnectStatus] = useState<string | null>(null);
  const [playingBusy, setPlayingBusy] = useState(false);

  // Reload the embed once the shell's browser storage is signed in to Spotify.
  const [reload, setReload] = useState(0);

  useEffect(() => {
    const bump = () => setReload((n) => n + 1);
    const off = onWebLogin(bump);
    window.addEventListener(SIGNED_IN_EVENT, bump);
    return () => {
      window.removeEventListener(SIGNED_IN_EVENT, bump);
      void off.then((fn) => fn());
    };
  }, []);

  const playFullTrack = async () => {
    setPlayingBusy(true);
    setConnectStatus(null);
    try {
      const res = await api.playTrack(`spotify:track:${trackId}`);
      setConnectStatus(res.message);
    } catch (e) {
      const msg = errorText(e);
      if (msg.startsWith('NO_ACTIVE_DEVICE:')) {
        setConnectStatus(msg.replace('NO_ACTIVE_DEVICE: ', ''));
      } else {
        onError(e);
      }
    } finally {
      setPlayingBusy(false);
    }
  };

  return (
    <div className="player-wrap">
      <iframe
        key={reload}
        className="player"
        style={height ? { height, flex: 'none' } : undefined}
        title="Spotify player"
        src={`https://open.spotify.com/embed/track/${trackId}?theme=0`}
        allow="encrypted-media; clipboard-write"
        loading="lazy"
      />
      <div className="player-actions">
        <button className={compact ? 'ghost small' : 'small'} onClick={() => void playFullTrack()} disabled={playingBusy}>
          {playingBusy ? 'Starting…' : compact ? 'Play in Spotify app' : 'Play full song (Spotify Connect)'}
        </button>
        {!compact && (
          <button className="ghost small" onClick={() => api.openInSpotify(`spotify:track:${trackId}`).catch(onError)}>
            Open in Spotify
          </button>
        )}
        {api.canWebLogin() && (
          <button className="link" onClick={() => api.webLogin().catch(onError)}>
            Only 30 s previews? Sign in once
          </button>
        )}
        {connectStatus && <span className="muted small">{connectStatus}</span>}
      </div>
    </div>
  );
}
