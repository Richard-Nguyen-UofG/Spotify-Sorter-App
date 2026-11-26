export type UnlistenFn = () => void;

export type Kind =
  | 'semester' | 'internal' | 'skimmed' | 'gold' | 'gold_all'
  | 'pool' | 'vibe' | 'exercise' | 'idea'
  | 'archive' | 'memory' | 'ignore' | 'unsorted';
export type Mood = 'positive' | 'negative';
export type Pace = 'high' | 'med' | 'low';

export interface Playlist {
  id: string;
  name: string;
  total: number;
  imageUrl: string | null;
  kind: Kind;
  mood: Mood | null;
  pace: Pace | null;
  description: string | null;
  owned: boolean;
}

export interface Artist { id: string | null; name: string }

export interface Track {
  id: string;
  uri: string;
  name: string;
  album: string | null;
  releaseDate: string | null;
  isrc: string | null;
  durationMs: number | null;
  imageUrl: string | null;
  artists: Artist[];
}

export interface QueueItem {
  track: Track;
  likedAt: string;
  staged: string[] | null;
  unlike: boolean;
}

export interface DatedTarget { name: string; playlistId: string | null }
export interface Suggestion { playlistId: string; score: number; reasons: string[] }

export interface TrackContext {
  alreadyIn: string[];
  semester: DatedTarget;
  gold: DatedTarget;
  suggestions: Suggestion[];
  audioAnalysed: boolean;
}

export interface Status {
  hasClientId: boolean;
  loggedIn: boolean;
  displayName: string | null;
  redirectUri: string;
  apiCallsToday: number;
  lastSync: string | null;
  canRevert: boolean;
  mlAvailable: boolean;
  mlRunning: boolean;
  mlTrainedAt: string | null;
  mlSongs: number;
  suggestionStats: { songs: number; top1: number; top3: number; top9: number };
  missingScopes: string[];
  cooldownSecs: number | null;
  backgroundEnabled: boolean;
  backgroundLastRun: { at: string; result: 'ok' | 'skipped' | 'error'; summary: string } | null;
  backgroundTaskError: string | null;
}

export interface Match {
  track: Track;
  score: number;
  group: 'artist' | 'sound' | 'misfit';
  reason: string;
}

export interface ExplorePick {
  trackId: string;
  mode: 'grow' | 'misfits' | 'seeds';
  source: string | null;
  group: Match['group'];
  rank: number;
  groupSize: number;
}

export interface SyncProgress { message: string; done: number; total: number }
export interface SyncSummary {
  playlists: number;
  playlistsDownloaded: number;
  playlistsToppedUp: number;
  playlistsDeferred: number;
  deferredRequests: number;
  liked: number;
  apiCalls: number;
}
export interface CommitSummary { songs: number; additions: number; unliked: number }

export interface ConnectDevice {
  id: string;
  name: string;
  type: string;
  isActive: boolean;
  volumePercent: number | null;
}

export interface PlayResult {
  started: boolean;
  deviceName: string;
  message: string;
}

interface SuperWebBridge {
  isNativeiOS: boolean;
  request(method: string, path: string, body?: string): Promise<{ status: number; body: string }>;
  openExternal(url: string): Promise<void>;
  onEvent(name: string, cb: (payload: unknown) => void): () => void;
  /** Desktop shell only: keeps the service token (there is no cookie session there). */
  setToken?(token: string): Promise<void>;
  /** Desktop shell only: signs the shell's browser storage in to Spotify, so embeds play full songs.
   * Emits `spotify-web-login` when done. */
  webLogin?(): Promise<void>;
  /** Opens Spotify's sign-in page and resolves with the redirect URL it ends on (starting with
   * `redirectPrefix`), without loading it. Rejects with `CANCELLED` if the user closes it. */
  signIn?(url: string, redirectPrefix: string): Promise<string>;
}

/** Fired on `window` after signing in through `api.signIn`, so embeds reload. */
export const SIGNED_IN_EVENT = 'spotify-signed-in';

declare global {
  interface Window {
    __superWeb?: SuperWebBridge;
  }
}

export class AuthRequiredError extends Error {
  constructor(message = 'AUTH_REQUIRED: Service token needed') {
    super(message);
  }
}

let sharedEventSource: EventSource | null = null;
const sseListeners = new Map<string, Set<(payload: unknown) => void>>();

function ensureEventSource() {
  if (window.__superWeb || sharedEventSource) return;
  const es = new EventSource('/api/events');
  sharedEventSource = es;
  for (const evt of ['sync-progress', 'ml-progress', 'ml-scored', 'login-complete']) {
    es.addEventListener(evt, (e: MessageEvent) => {
      let parsed: unknown = null;
      try {
        parsed = JSON.parse(e.data);
      } catch {
        parsed = e.data;
      }
      const handlers = sseListeners.get(evt);
      if (handlers) {
        handlers.forEach((fn) => fn(parsed));
      }
    });
  }
  es.onerror = () => {
    // EventSource reconnects by itself after a dropped connection. It gives up
    // for good on an HTTP error (a lapsed session): then open a new one later.
    if (es.readyState === EventSource.CLOSED) sharedEventSource = null;
  };
}

function subscribe(name: string, cb: (payload: unknown) => void): Promise<UnlistenFn> {
  if (window.__superWeb) {
    const off = window.__superWeb.onEvent(name, cb);
    return Promise.resolve(off);
  }
  let set = sseListeners.get(name);
  if (!set) {
    set = new Set();
    sseListeners.set(name, set);
  }
  set.add(cb);
  ensureEventSource();
  return Promise.resolve(() => {
    set?.delete(cb);
  });
}

async function req<T>(method: string, path: string, body?: unknown): Promise<T> {
  const payload = body !== undefined ? JSON.stringify(body) : undefined;
  let status: number;
  let text: string;

  if (window.__superWeb) {
    const res = await window.__superWeb.request(method, path, payload);
    status = res.status;
    text = res.body;
  } else {
    const res = await fetch(path, {
      method,
      headers: payload ? { 'Content-Type': 'application/json' } : undefined,
      body: payload,
      credentials: 'same-origin',
    });
    status = res.status;
    text = await res.text();
  }

  let parsed: Record<string, unknown> | null = null;
  if (text.trim()) {
    try {
      parsed = JSON.parse(text) as Record<string, unknown>;
    } catch {
      parsed = null;
    }
  }

  if (status === 401) {
    throw new AuthRequiredError((parsed?.error as string) || 'Service token required');
  }
  if (status < 200 || status >= 300) {
    const msg = (parsed?.error as string) || text || `HTTP ${status}`;
    throw new Error(msg);
  }
  return (parsed as unknown as T) ?? (undefined as T);
}

export const api = {
  isNativeiOS: () => !!window.__superWeb?.isNativeiOS,
  authenticate: async (token: string) => {
    if (window.__superWeb?.setToken) {
      await window.__superWeb.setToken(token);
      return;
    }
    await req<{ ok: boolean }>('POST', '/api/auth/session', { token });
    ensureEventSource();
  },
  canWebLogin: () => !!window.__superWeb?.webLogin,
  webLogin: async () => window.__superWeb?.webLogin?.(),
  isPhone: () => !!window.__superWeb?.isNativeiOS && /iPhone|iPad|iPod/.test(navigator.userAgent),
  canSignIn: () => !!window.__superWeb?.signIn,
  /** Signs the service in to Spotify, for every device. False if cancelled. */
  signIn: async (): Promise<boolean> => {
    const bridge = window.__superWeb;
    if (!bridge?.signIn) return false;
    const { redirectUri } = await req<Status>('GET', '/api/status');
    const { authUrl } = await req<{ authUrl: string }>('POST', '/api/login/start');
    let redirect: string;
    try {
      redirect = await bridge.signIn(authUrl, redirectUri);
    } catch (e) {
      await req<void>('POST', '/api/login/cancel');
      if (errorText(e).includes('CANCELLED')) return false;
      throw e;
    }
    await req<void>('POST', '/api/login/complete', { redirectUrl: redirect });
    window.dispatchEvent(new Event(SIGNED_IN_EVENT));
    return true;
  },
  openExternal: async (url: string) => {
    if (window.__superWeb) {
      await window.__superWeb.openExternal(url);
    } else {
      window.open(url, '_blank', 'noopener,noreferrer');
    }
  },
  status: () => req<Status>('GET', '/api/status'),
  setClientId: (clientId: string) => req<void>('POST', '/api/client-id', { clientId }),
  loginStart: () => req<{ authUrl: string }>('POST', '/api/login/start'),
  cancelLogin: () => req<void>('POST', '/api/login/cancel'),
  logout: () => req<void>('POST', '/api/logout'),
  sync: (force = false, allowLarge = false) =>
    req<SyncSummary>('POST', '/api/sync', { force, allowLarge }),
  runMl: () => req<void>('POST', '/api/ml/run'),
  setBackgroundEnabled: (enabled: boolean) => req<void>('POST', '/api/background', { enabled }),
  playlists: () => req<Playlist[]>('GET', '/api/playlists'),
  updatePlaylist: ({ id, kind, mood, pace, description }: Pick<Playlist, 'id' | 'kind' | 'mood' | 'pace' | 'description'>) =>
    req<void>('PUT', `/api/playlists/${encodeURIComponent(id)}`, { kind, mood, pace, description }),
  queue: () => req<QueueItem[]>('GET', '/api/queue'),
  context: (trackId: string) => req<TrackContext>('GET', `/api/tracks/${encodeURIComponent(trackId)}/context`),
  stage: (trackId: string, playlistIds: string[], unlike: boolean, shown: string[], audioAnalysed: boolean) =>
    req<void>('POST', '/api/stage', { trackId, playlistIds, unlike, shown, audioAnalysed }),
  unstage: (trackId: string) => req<void>('DELETE', `/api/stage/${encodeURIComponent(trackId)}`),
  commit: () => req<CommitSummary>('POST', '/api/commit'),
  revertLastCommit: () => req<CommitSummary>('POST', '/api/revert-last-commit'),
  openInSpotify: async (uri: string) => {
    if (!uri.startsWith('spotify:')) throw new Error('Not a Spotify URI');
    if (window.__superWeb) {
      await window.__superWeb.openExternal(uri);
    } else {
      const parts = uri.split(':');
      const webUrl = parts.length === 3 ? `https://open.spotify.com/${parts[1]}/${parts[2]}` : uri;
      window.open(webUrl, '_blank', 'noopener,noreferrer');
    }
  },
  devices: () => req<ConnectDevice[]>('GET', '/api/devices'),
  playTrack: (uri: string, deviceId?: string) =>
    req<PlayResult>('POST', '/api/play', { uri, deviceId: deviceId ?? '' }),
  exploreGrow: (playlistId: string, includeInternal: boolean) =>
    req<Match[]>('POST', '/api/explore/grow', { playlistId, includeInternal }),
  exploreMisfits: (playlistId: string) => req<Match[]>('POST', '/api/explore/misfits', { playlistId }),
  exploreSimilar: (trackIds: string[], includeInternal: boolean) =>
    req<Match[]>('POST', '/api/explore/similar', { trackIds, includeInternal }),
  searchLibrary: (query: string) => req<Track[]>('GET', `/api/search?query=${encodeURIComponent(query)}`),
  addTracks: async (playlistId: string, trackIds: string[], picks?: ExplorePick[]) => {
    const r = await req<{ count: number }>('POST', `/api/playlists/${encodeURIComponent(playlistId)}/tracks`, { trackIds, picks });
    return r.count;
  },
  removeTracks: async (playlistId: string, trackIds: string[], picks?: ExplorePick[]) => {
    const r = await req<{ count: number }>('DELETE', `/api/playlists/${encodeURIComponent(playlistId)}/tracks`, { trackIds, picks });
    return r.count;
  },
  createPlaylist: async (name: string, trackIds: string[], picks?: ExplorePick[]) => {
    const r = await req<{ id: string }>('POST', '/api/playlists', { name, trackIds, picks });
    return r.id;
  },
};

export function onSyncProgress(cb: (p: SyncProgress) => void): Promise<UnlistenFn> {
  return subscribe('sync-progress', (p) => cb(p as SyncProgress));
}

export function onMlProgress(cb: (p: SyncProgress) => void): Promise<UnlistenFn> {
  return subscribe('ml-progress', (p) => cb(p as SyncProgress));
}

export function onMlScored(cb: () => void): Promise<UnlistenFn> {
  return subscribe('ml-scored', () => cb());
}

export function onWebLogin(cb: () => void): Promise<UnlistenFn> {
  return subscribe('spotify-web-login', () => cb());
}

export function onLoginComplete(cb: () => void): Promise<UnlistenFn> {
  return subscribe('login-complete', () => cb());
}

export function errorText(err: unknown): string {
  return typeof err === 'string' ? err : err instanceof Error ? err.message : String(err);
}

export function isLoginError(err: unknown): boolean {
  return errorText(err).startsWith('NOT_LOGGED_IN');
}

export function isAuthRequired(err: unknown): boolean {
  return err instanceof AuthRequiredError;
}
