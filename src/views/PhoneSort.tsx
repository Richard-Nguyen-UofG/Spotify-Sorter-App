import { useState, type ReactNode } from 'react';
import { api, type Mood, type Pace, type Playlist, type QueueItem, type TrackContext } from '../api';
import { cellScores, MOODS, PACES } from '../filing';
import Player from './Player';
import { Sheet, type MenuItem, type PhoneLayout } from './PhoneMenu';

export type ChipState = 'on' | 'auto' | 'off' | 'already';

/** What the phone layouts need from Sort, which keeps all the filing logic. */
export interface PhoneSortProps {
  layout: PhoneLayout;
  menu: (extra: MenuItem[]) => ReactNode;
  playlists: Playlist[];
  queue: QueueItem[];
  current: QueueItem | null;
  ctx: TrackContext | null;
  suggestions: TrackContext['suggestions'];
  byId: Map<string, Playlist>;
  chipState: (id: string) => ChipState;
  flip: (id: string) => void;
  pickedCount: number;
  stagedCount: number;
  unlike: boolean;
  setUnlike: (v: boolean) => void;
  focus: { mood: Mood; pace: Pace } | null;
  setFocus: (f: { mood: Mood; pace: Pace } | null) => void;
  busy: boolean;
  canRevert: boolean;
  sortControl: ReactNode;
  select: (trackId: string) => void;
  step: (direction: 1 | -1) => void;
  stageAndNext: () => void;
  unstage: () => void;
  commit: () => void;
  revert: () => void;
  onError: (e: unknown) => void;
}

const PACE_LABEL: Record<Pace, string> = { high: 'High', med: 'Med', low: 'Low' };
const MOOD_LABEL: Record<Mood, string> = { positive: 'Positive', negative: 'Negative' };

type Group = 'suggested' | 'defaults' | 'mood' | 'exercise' | 'more';

export default function PhoneSort(p: PhoneSortProps) {
  const [queueOpen, setQueueOpen] = useState(false);
  const [open, setOpen] = useState<Group | null>(null);
  const [tab, setTab] = useState<Group>('suggested');
  const [allOpen, setAllOpen] = useState(false);

  const { ctx, current, byId } = p;
  const track = current?.track;
  const ofKind = (kind: Playlist['kind']) => p.playlists.filter((x) => x.kind === kind);

  const chip = (pl: Playlist | undefined, note?: string) => {
    if (!pl) return null;
    const state = p.chipState(pl.id);
    return (
      <button key={pl.id} className={`phone-chip ${state}`} disabled={state === 'already'} onClick={() => p.flip(pl.id)}>
        <span>{pl.name}</span>
        {(state === 'auto' || note) && <small>{state === 'auto' ? 'auto' : note}</small>}
      </button>
    );
  };

  const queueList = (
    <ul className="phone-queue">
      {p.queue.map((q) => (
        <li key={q.track.id}>
          <button className={q.track.id === track?.id ? 'current' : ''}
            onClick={() => { p.select(q.track.id); setQueueOpen(false); }}>
            {q.track.imageUrl ? <img src={q.track.imageUrl} alt="" /> : <span className="art-blank" />}
            <span className="queue-text">
              <span className="ellipsis">{q.track.name}</span>
              <span className="ellipsis muted small">{q.track.artists.map((a) => a.name).join(', ')}</span>
            </span>
            {q.staged && <span className="staged-mark">✓ {q.staged.length}</span>}
          </button>
        </li>
      ))}
    </ul>
  );

  const extra: MenuItem[] = [];
  if (current?.staged) extra.push({ label: 'Unstage this song', onClick: p.unstage });
  if (p.canRevert) extra.push({ label: 'Undo last commit', confirm: 'Tap again to undo', onClick: p.revert, disabled: p.busy });
  if (track) extra.push({ label: 'Open in Spotify', onClick: () => { api.openInSpotify(track.uri).catch(p.onError); } });

  const commitButton = (
    <button onClick={p.commit} disabled={p.busy || p.stagedCount === 0}>
      {p.busy ? 'Working…' : `Commit ${p.stagedCount}`}
    </button>
  );

  if (p.queue.length === 0) {
    return (
      <div className="phone-sort">
        <div className="phone-head"><strong>Liked Songs</strong><div className="spacer" />{p.menu(extra)}</div>
        <div className="empty">
          <h2>Liked Songs is empty</h2>
          <p className="muted">Nothing to sort. Like some songs in Spotify, then sync.</p>
        </div>
      </div>
    );
  }

  const suggested = () => (
    <div className={p.layout === 'queue' ? 'phone-wrap' : p.layout === 'tabs' ? 'phone-col' : 'phone-two'}>
      {p.suggestions.length === 0 && <span className="muted small">No suggestions for this song yet. Pick a mood and pace.</span>}
      {p.suggestions.map((s) => chip(byId.get(s.playlistId), p.layout === 'queue' ? undefined : s.reasons[0]))}
    </div>
  );

  const defaults = () => ctx && (
    <div className="phone-wrap">
      {ctx.semester.playlistId
        ? chip(byId.get(ctx.semester.playlistId))
        : <span className="tag warn">No “{ctx.semester.name}” playlist. Create it in Spotify, then sync.</span>}
      {ofKind('internal').map((x) => chip(x))}
      {ofKind('skimmed').map((x) => chip(x))}
      {ctx.gold.playlistId ? chip(byId.get(ctx.gold.playlistId)) : <span className="tag">No “{ctx.gold.name}” playlist yet</span>}
      {ofKind('gold_all').map((x) => chip(x))}
    </div>
  );

  const mood = () => {
    if (!ctx) return null;
    const scores = cellScores(byId, ctx);
    const max = Math.max(0.0001, ...scores.map((s) => s.score));
    return (
      <>
        <div className="phone-mood">
          <span />
          {PACES.map((pace) => <span key={pace} className="muted small">{PACE_LABEL[pace]}</span>)}
          {MOODS.map((m) => [
            <span key={m} className="muted small">{MOOD_LABEL[m]}</span>,
            ...PACES.map((pace) => {
              const score = scores.find((c) => c.mood === m && c.pace === pace)?.score ?? 0;
              const count = p.playlists.filter((x) => x.kind === 'vibe' && x.mood === m && x.pace === pace).length;
              const focused = p.focus?.mood === m && p.focus.pace === pace;
              return (
                <button key={`${m}-${pace}`} className={`cell ${m}${focused ? ' focus' : ''}`} disabled={count === 0}
                  onClick={() => p.setFocus(focused ? null : { mood: m, pace })}>
                  <span className="cell-bar" style={{ width: `${(score / max) * 100}%` }} />
                  <span className="cell-text">{count}</span>
                </button>
              );
            }),
          ])}
        </div>
        {p.focus && (
          <div className="phone-wrap">
            {ofKind('pool').filter((x) => x.mood === p.focus!.mood).map((x) => chip(x))}
            {p.playlists.filter((x) => x.kind === 'vibe' && x.mood === p.focus!.mood && x.pace === p.focus!.pace).map((x) => chip(x))}
          </div>
        )}
      </>
    );
  };

  const exercise = () => <div className="phone-wrap">{ofKind('exercise').map((x) => chip(x))}</div>;

  const more = () => (
    <div className="phone-wrap">
      {ofKind('pool').map((x) => chip(x))}
      {ofKind('idea').map((x) => chip(x))}
      {p.playlists.filter((x) => x.kind === 'vibe' && (!x.mood || !x.pace)).map((x) => chip(x))}
      {ofKind('unsorted').filter((x) => x.owned).map((x) => chip(x))}
    </div>
  );

  const groups: { id: Group; label: string; body: () => ReactNode }[] = [
    { id: 'defaults', label: 'Semester and Gold', body: defaults },
    { id: 'mood', label: 'Mood × pace', body: mood },
    { id: 'exercise', label: 'Exercise', body: exercise },
    { id: 'more', label: 'More playlists', body: more },
  ];

  const pickedIn = (id: Group) => {
    if (!ctx) return 0;
    const kinds: Record<string, Playlist['kind'][]> = {
      defaults: ['semester', 'internal', 'skimmed', 'gold', 'gold_all'],
      mood: ['vibe', 'pool'],
      exercise: ['exercise'],
      more: ['idea', 'unsorted'],
    };
    return p.playlists.filter((x) => kinds[id]?.includes(x.kind) && ['on', 'auto'].includes(p.chipState(x.id))).length;
  };

  const card = (height: number) => track && (
    <>
      <Player trackId={track.id} onError={p.onError} height={height} compact />
      {ctx && ctx.alreadyIn.length > 0 && (
        <span className="muted small">Already in {ctx.alreadyIn.map((id) => byId.get(id)?.name).filter(Boolean).join(', ')}</span>
      )}
    </>
  );

  const actions = (
    <div className="phone-actions">
      <label className="check">
        <input type="checkbox" checked={p.unlike} onChange={(e) => p.setUnlike(e.target.checked)} />
        Unlike after filing
      </label>
      <div className="phone-buttons">
        <button className="ghost" onClick={() => p.step(1)}>Skip</button>
        <button onClick={p.stageAndNext} disabled={!ctx || (p.pickedCount === 0 && !p.unlike)}>
          {current?.staged ? 'Update' : 'Stage'} &amp; next · {p.pickedCount}
        </button>
      </div>
    </div>
  );

  const position = p.queue.findIndex((q) => q.track.id === track?.id) + 1;

  return (
    <div className={`phone-sort layout-${p.layout}`}>
      <div className="phone-head">
        {p.layout === 'one' && <button className="ghost" onClick={() => setQueueOpen(true)}>Queue · {p.queue.length}</button>}
        {p.layout === 'tabs' && (
          <div className="phone-stepper">
            <button className="ghost round" aria-label="Previous song" onClick={() => p.step(-1)}>‹</button>
            <button className="link" onClick={() => setQueueOpen(true)}>{position} of {p.queue.length}</button>
            <button className="ghost round" aria-label="Next song" onClick={() => p.step(1)}>›</button>
          </div>
        )}
        {p.layout === 'queue' && <><strong>Liked Songs</strong>{p.sortControl}</>}
        <div className="spacer" />
        {commitButton}
        {p.menu(extra)}
      </div>

      {p.layout === 'one' && (
        <div className="phone-body">
          {card(80)}
          {ctx ? (
            <>
              <span className="phone-label">Suggested</span>
              {suggested()}
              <div className="phone-groups">
                {groups.map((g) => (
                  <div key={g.id}>
                    <button className="phone-group" aria-expanded={open === g.id} onClick={() => setOpen(open === g.id ? null : g.id)}>
                      <span>{g.label}</span>
                      <span className="muted">{pickedIn(g.id) > 0 ? `${pickedIn(g.id)} picked ` : ''}{open === g.id ? '▾' : '›'}</span>
                    </button>
                    {open === g.id && <div className="phone-group-body">{g.body()}</div>}
                  </div>
                ))}
              </div>
            </>
          ) : <span className="muted">Loading…</span>}
        </div>
      )}

      {p.layout === 'tabs' && (
        <>
          <div className="phone-fixed">{card(80)}</div>
          <div className="phone-seg phone-tabs">
            {([['suggested', 'Suggested'], ['mood', 'Mood'], ['defaults', 'Defaults'], ['more', 'All']] as [Group, string][]).map(([id, label]) => (
              <button key={id} className={tab === id ? 'active' : ''} onClick={() => setTab(id)}>{label}</button>
            ))}
          </div>
          <div className="phone-body">
            {!ctx ? <span className="muted">Loading…</span>
              : tab === 'suggested' ? suggested()
              : tab === 'mood' ? mood()
              : tab === 'defaults' ? defaults()
              : <><span className="phone-label">Exercise</span>{exercise()}<span className="phone-label">Everything else</span>{more()}</>}
          </div>
        </>
      )}

      {p.layout === 'queue' && (
        <>
          <div className="phone-queue-top">{queueList}</div>
          <div className="phone-body phone-panel">
            {card(80)}
            {ctx ? suggested() : <span className="muted">Loading…</span>}
            <button className="ghost" onClick={() => setAllOpen(true)}>All playlists ›</button>
          </div>
        </>
      )}

      {actions}

      {queueOpen && (
        <Sheet title="Liked Songs" onClose={() => setQueueOpen(false)}>
          {p.sortControl}
          {queueList}
        </Sheet>
      )}
      {allOpen && (
        <Sheet title="All playlists" onClose={() => setAllOpen(false)}>
          {groups.map((g) => (
            <div key={g.id} className="phone-col">
              <span className="phone-label">{g.label}</span>
              {g.body()}
            </div>
          ))}
        </Sheet>
      )}
    </div>
  );
}
