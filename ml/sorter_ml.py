"""Audio + lyrics suggestions for Spotify Sorter.

Reads the app's SQLite database and:
  1. fills in features for songs that don't have them yet:
     - audio: Deezer's 30 s preview (looked up by ISRC) -> MERT music embedding on the GPU
     - lyrics: LRCLIB -> multilingual sentence embedding
     - artist genres: MusicBrainz (curated genres + top community tags)
  2. for each Liked Song, finds the songs in your library that sound most alike and scores each
     filing playlist (vibe, pool, exercise, idea) by how many of those sound-alikes it holds,
  3. writes those scores to `ml_scores`, which the app blends with artist history.

Nearest neighbours beat a trained linear model in cross-validation (see `eval`), and need no
training: new filings count as soon as the playlists sync.

Progress is printed as JSON lines so the app can show it.

Usage:
  python sorter_ml.py update [--db PATH]   # features for new songs, score Liked Songs
  python sorter_ml.py eval   [--db PATH]   # cross-validated comparison with artist history
"""

import os

# Keep stdout/stderr quiet: the app reads progress from stdout as JSON lines.
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")
os.environ.setdefault("TRANSFORMERS_NO_ADVISORY_WARNINGS", "1")
_half_cpus = str(max(1, (os.cpu_count() or 4) // 2))
os.environ.setdefault("OMP_NUM_THREADS", _half_cpus)
os.environ.setdefault("MKL_NUM_THREADS", _half_cpus)

import argparse
import io
import json
import math
import queue
import random
import re
import sqlite3
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import numpy as np
import requests

# MERT-v1-95M, one middle layer: in cross-validation it beat CLAP (laion/larger_clap_music) by
# ~5 points overall and ~14 on songs by new artists; the 330M model and other layers did no better.
AUDIO_MODEL = "m-a-p/MERT-v1-95M"
AUDIO_REVISION = "12af15fef9d0ac838c3f475bfbbf26d2060dd4f5"  # pinned: the model ships its own code
AUDIO_LAYER = 4
# Stored with the embeddings; when it changes, every song's audio is re-analysed.
AUDIO_VERSION = f"{AUDIO_MODEL}@{AUDIO_REVISION[:8]}#layer{AUDIO_LAYER}"
TEXT_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
AUDIO_DIM, TEXT_DIM = 768, 384
LYRICS_WEIGHT = 1.0     # lyrics count as much as audio (best of 0–1.5 in cross-validation)
# Artist genres from MusicBrainz as a third block. On the rolling quarterly test (songs judged on
# the playlists picked when first sorted) it was the one addition that clearly helped:
# top pick +2.9, top 3 +4.1, among the 9 chips +2.3 points.
GENRE_WEIGHT = 0.6      # keep in sync with GENRE_WEIGHT in src-tauri/src/explore.rs
GENRE_MIN_SONGS = 5     # only genre tags shared by at least this many kept songs
GENRE_TOP_TAGS = 5      # community tags per artist, most-voted first
NEIGHBOURS = 120        # sound-alikes per song (best of 25/60/120 in cross-validation)
HISTORY_WEIGHT = 0.2    # keep in sync with HISTORY_WEIGHT in src-tauri/src/sorting.rs (originally 2.0)

KEEPER_KINDS = ("pool", "vibe", "exercise", "idea")
# Songs the user kept (Skimmed Internal or a real playlist): the sound-alike reference library.
# Searching only these beat searching every heard song in cross-validation (46% vs 44% on new
# artists): Internal-only songs belong to no playlist and just dilute the votes.
KEPT_KINDS = KEEPER_KINDS + ("skimmed", "gold", "gold_all")
# Every song the user has heard gets features, so the app can optionally search Internal-only ones.
HEARD_KINDS = KEPT_KINDS + ("internal", "semester")
MIN_MEMBERS = 5

# Songs Deezer/LRCLIB didn't have (and artists MusicBrainz had no genres for) get looked up again
# after a while, a few per run, since catalogues grow (new releases often get lyrics weeks later).
# The wait doubles with each miss in a row (45, 90, 180, 360 days, then yearly), so lookups that
# keep finding nothing (slowed edits, mashups) fade into the background instead of repeating forever.
# Re-checks run after Liked Songs are scored, so they never delay suggestions.
RECHECK_FIRST_DAYS = 45
RECHECK_MAX_DAYS = 365
RECHECK_PER_RUN = 50
# Lookups that failed (network trouble, server busy) are retried at most about once a day, since an
# analysis can run several times a day (after each sync and after playlist category edits). Under
# 24 h so the daily background run, which starts at a slightly different time each day, still
# retries yesterday's failures.
RETRY_ERRORS_AFTER_HOURS = 20
# A song whose lookup fails this many times in a row (e.g. a preview that won't decode, an empty
# title) is treated as a miss instead, so it joins the re-check backoff rather than retrying daily.
ERRORS_BEFORE_MISS = 3

SR = 24000  # MERT's sample rate

SCHEMA = """
CREATE TABLE IF NOT EXISTS ml_audio (
    track_id   TEXT PRIMARY KEY,
    status     TEXT NOT NULL,          -- ok | no_preview | error | stale (older audio model)
    source     TEXT,                   -- isrc | search
    embedding  BLOB,
    updated_at TEXT NOT NULL,
    misses     INTEGER NOT NULL DEFAULT 0, -- no_preview results in a row
    errors     INTEGER NOT NULL DEFAULT 0  -- failed lookups in a row
);
CREATE TABLE IF NOT EXISTS ml_lyrics (
    track_id   TEXT PRIMARY KEY,
    status     TEXT NOT NULL,          -- ok | instrumental | missing | error
    embedding  BLOB,
    updated_at TEXT NOT NULL,
    misses     INTEGER NOT NULL DEFAULT 0, -- missing results in a row
    errors     INTEGER NOT NULL DEFAULT 0  -- failed lookups in a row
);
CREATE TABLE IF NOT EXISTS ml_scores (
    track_id TEXT NOT NULL,
    target   TEXT NOT NULL,            -- playlist id, 'mood:positive', 'pace:high|med|low'
    score    REAL NOT NULL,
    PRIMARY KEY (track_id, target)
);
CREATE TABLE IF NOT EXISTS ml_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS artists (
    id         TEXT PRIMARY KEY,
    name       TEXT,
    genres     TEXT,                   -- JSON list; NULL if MusicBrainz had none
    fetched_at TEXT NOT NULL,
    misses     INTEGER NOT NULL DEFAULT 0  -- lookups in a row that found no genres
);
CREATE TABLE IF NOT EXISTS ml_genres (
    track_id  TEXT PRIMARY KEY,
    embedding BLOB NOT NULL            -- multi-hot over the current genre vocabulary
);
"""


# ----------------------------------------------------------------------------- plumbing

def emit(stage, message, done=0, total=0, **extra):
    print(json.dumps({"stage": stage, "message": message, "done": done, "total": total, **extra}), flush=True)


def now():
    return datetime.now(timezone.utc).isoformat()


def default_db():
    return os.path.join(os.environ.get("APPDATA", ""), "com.richardnguyen.spotifysorter", "sorter.db")


def connect(path):
    db = sqlite3.connect(path, timeout=30)
    db.execute("PRAGMA busy_timeout = 30000")
    db.executescript(SCHEMA)
    # Tables the app created before miss/error counting existed: each earlier miss counts as one.
    for table, column, backfill in (("ml_audio", "misses", "status = 'no_preview'"),
                                    ("ml_lyrics", "misses", "status = 'missing'"),
                                    ("artists", "misses", "genres IS NULL"),
                                    ("ml_audio", "errors", "status = 'error'"),
                                    ("ml_lyrics", "errors", "status = 'error'")):
        if column not in {r[1] for r in db.execute(f"PRAGMA table_info({table})")}:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
            db.execute(f"UPDATE {table} SET {column} = 1 WHERE {backfill}")
            db.commit()
    return db


def set_meta(db, key, value):
    db.execute("INSERT OR REPLACE INTO ml_meta (key, value) VALUES (?, ?)", (key, json.dumps(value)))
    db.commit()


class RateLimiter:
    def __init__(self, per_second):
        self.gap = 1.0 / per_second
        self.lock = threading.Lock()
        self.next = 0.0

    def wait(self):
        with self.lock:
            t = max(time.monotonic(), self.next)
            self.next = t + self.gap
        time.sleep(max(0.0, t - time.monotonic()))


SESSION = requests.Session()
# LRCLIB requires the app name, version and a homepage link (or email) in the User-Agent.
SESSION.headers["User-Agent"] = "SpotifySorter v0.1 (https://github.com/Richard-Nguyen-UofG/Spotify-Sorter-App)"
DEEZER = RateLimiter(8)      # Deezer allows 50 requests / 5 s
# LRCLIB quotes ~90 requests/min for identified clients and asks for one request at a time with
# a short pause between. In practice 75/min still drew a "wait" on most songs, so use 60/min.
LRCLIB = RateLimiter(1.0)
MUSICBRAINZ = "https://musicbrainz.org/ws/2"
MB_LIMIT = RateLimiter(0.95)  # MusicBrainz allows at most 1 request/second on average


# How often a server answered 429/503 ("slow down"); shown in progress messages.
SERVER_WAITS = defaultdict(int)


def retry_after(response, attempt):
    """Seconds to wait before retrying: the server's Retry-After plus up to 30% jitter, else backoff."""
    try:
        wait = float(response.headers.get("Retry-After", ""))
    except ValueError:
        wait = 2 ** attempt + 1
    return wait * (1 + random.uniform(0, 0.3))


def get_json(url, params=None, limiter=None, tries=5):
    """GET JSON, retrying transient failures (honouring Retry-After); None on 404."""
    for attempt in range(tries):
        if limiter:
            limiter.wait()
        try:
            r = SESSION.get(url, params=params, timeout=20)
        except requests.RequestException:
            time.sleep(2 ** attempt)
            continue
        if r.status_code == 404:
            return None
        if r.status_code in (429, 500, 502, 503, 504):
            if r.status_code in (429, 503):
                SERVER_WAITS[url.split("/")[2]] += 1
            time.sleep(retry_after(r, attempt))
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"{url} kept failing")


def norm(s):
    return re.sub(r"[^\w]+", " ", (s or "").lower()).strip()


def load_tracks(db, ids):
    out = {}
    for tid in ids:
        row = db.execute(
            "SELECT t.id, t.name, t.isrc, t.duration_ms, t.album,"
            " (SELECT artist_name FROM track_artists WHERE track_id = t.id ORDER BY position LIMIT 1)"
            " FROM tracks t WHERE t.id = ?", (tid,)).fetchone()
        if row:
            out[tid] = dict(zip(("id", "name", "isrc", "duration_ms", "album", "artist"), row))
    return out


def due_for_retry(db, table):
    """Track IDs whose last lookup failed more than RETRY_ERRORS_AFTER_HOURS ago."""
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=RETRY_ERRORS_AFTER_HOURS)).isoformat()
    return {tid for (tid,) in db.execute(f"SELECT track_id FROM {table} WHERE status = 'error' AND updated_at < ?", (cutoff,))}


def recheck_due(checked_at, misses):
    """When a lookup that has found nothing `misses` times in a row is next due."""
    days = min(RECHECK_FIRST_DAYS * 2 ** max(misses - 1, 0), RECHECK_MAX_DAYS)
    return datetime.fromisoformat(checked_at) + timedelta(days=days)


def due_rechecks(rows, wanted):
    """Up to RECHECK_PER_RUN keys (of `wanted`) from (key, checked_at, misses) rows that are due,
    most overdue first. A re-check rewrites checked_at, so the backlog rotates through over time."""
    current = datetime.now(timezone.utc)
    due = sorted((at, key) for key, checked_at, misses in rows
                 if key in wanted and (at := recheck_due(checked_at, misses)) <= current)
    return [key for _, key in due[:RECHECK_PER_RUN]]


def stale_misses(db, table, status, ids):
    """Songs (of `ids`) marked `status` that are due a re-check."""
    rows = db.execute(f"SELECT track_id, updated_at, misses FROM {table} WHERE status = ?", (status,))
    return due_rechecks(rows, set(ids))


def store_unfound(db, table, miss_status, tid, status, extra=None):
    """Stores a lookup that found nothing usable: a miss (`miss_status`) adds to the miss count, a
    failure ('error') to the error count, and ERRORS_BEFORE_MISS failures in a row become a miss."""
    extra = extra or {}
    cols = ["track_id", "status", "embedding", "updated_at", "misses", "errors", *extra]
    values = [tid, status, None, now(), int(status == miss_status), int(status == "error"), *extra.values()]
    db.execute(
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
        " ON CONFLICT (track_id) DO UPDATE SET status = excluded.status, embedding = NULL,"
        " updated_at = excluded.updated_at, misses = misses + excluded.misses,"
        " errors = CASE WHEN excluded.status = 'error' THEN errors + 1 ELSE 0 END"
        + "".join(f", {c} = excluded.{c}" for c in extra), values)
    db.execute(f"UPDATE {table} SET status = ?, misses = misses + 1, errors = 0"
               " WHERE track_id = ? AND status = 'error' AND errors >= ?", (miss_status, tid, ERRORS_BEFORE_MISS))


def tracks_needing_features(db):
    """Songs that matter for filing: anything heard, plus the current Liked Songs."""
    kinds = ",".join(f"'{k}'" for k in HEARD_KINDS)
    rows = db.execute(f"""
        SELECT DISTINCT pt.track_id FROM playlist_tracks pt JOIN playlists p ON p.id = pt.playlist_id
        WHERE p.present = 1 AND p.owned = 1 AND p.kind IN ({kinds})
        UNION SELECT track_id FROM liked""").fetchall()
    return [r[0] for r in rows]


# ----------------------------------------------------------------------------- audio

def deezer_call(url, params=None):
    for _ in range(5):
        d = get_json(url, params, DEEZER)
        err = d.get("error") if isinstance(d, dict) else None
        if err and err.get("code") == 4:  # "Quota limit exceeded": back off and retry
            time.sleep(5)
            continue
        return d
    return None


def deezer_preview(t):
    if t["isrc"]:
        d = deezer_call(f"https://api.deezer.com/track/isrc:{t['isrc']}")
        if d and not d.get("error") and d.get("preview"):
            return d["preview"], "isrc"
    d = deezer_call("https://api.deezer.com/search", {"q": f'artist:"{t["artist"]}" track:"{t["name"]}"', "limit": 10})
    want = norm(t["name"])
    for item in (d or {}).get("data", []) if isinstance(d, dict) else []:
        if not item.get("preview"):
            continue
        title = norm(item.get("title"))
        same_title = title.startswith(want[:12]) or want.startswith(title[:12])
        same_length = not t["duration_ms"] or abs(item.get("duration", 0) - t["duration_ms"] / 1000) <= 4
        if same_title and same_length:
            return item["preview"], "search"
    return None, None


def decode_preview(url):
    import soundfile as sf
    from scipy.signal import resample_poly

    for attempt in range(4):
        r = SESSION.get(url, timeout=30)
        if r.status_code != 429:  # the preview CDN occasionally pushes back on bursts
            break
        time.sleep(2 ** attempt + 1)
    r.raise_for_status()
    data = r.content
    # Deezer previews start with an (empty) ID3v2 tag that libsndfile won't sniff past; skip it.
    if data[:3] == b"ID3" and len(data) > 10:
        size = (data[6] << 21) | (data[7] << 14) | (data[8] << 7) | data[9]
        data = data[10 + size:]
    audio, sr = sf.read(io.BytesIO(data), dtype="float32", always_2d=True)
    audio = audio.mean(axis=1)
    if sr != SR:
        g = math.gcd(SR, sr)
        audio = resample_poly(audio, SR // g, sr // g).astype(np.float32)
    return audio


def fetch_audio(t):
    try:
        url, source = deezer_preview(t)
        if not url:
            return t["id"], None, "no_preview", None
        return t["id"], decode_preview(url), "ok", source
    except Exception as e:  # noqa: BLE001 - one bad song shouldn't stop the run
        return t["id"], None, "error", repr(e)[:200]


class AudioEmbedder:
    """MERT layer AUDIO_LAYER, averaged over the whole preview."""

    def __init__(self):
        import torch
        from transformers import AutoModel, Wav2Vec2FeatureExtractor

        self.torch = torch
        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        dtype = torch.float16 if self.device == "cuda" else torch.float32
        self.model = AutoModel.from_pretrained(
            AUDIO_MODEL, revision=AUDIO_REVISION, trust_remote_code=True).to(self.device, dtype).eval()
        self.extractor = Wav2Vec2FeatureExtractor.from_pretrained(
            AUDIO_MODEL, revision=AUDIO_REVISION, trust_remote_code=True)
        self.dtype = dtype
        # MERT's own code ignores output_hidden_states under current transformers; hook the layer.
        self.captured = None
        self.model.encoder.layers[AUDIO_LAYER].register_forward_hook(
            lambda module, inputs, output: setattr(self, "captured", output[0] if isinstance(output, tuple) else output))

    def embed(self, audios):
        torch = self.torch
        out = np.zeros((len(audios), AUDIO_DIM), np.float32)
        for i, audio in enumerate(audios):  # one at a time: previews differ slightly in length
            x = self.extractor(audio, sampling_rate=SR, return_tensors="pt")["input_values"]
            with torch.no_grad():
                self.model(x.to(self.device, self.dtype))
            out[i] = self.captured[0].float().mean(0).cpu().numpy()
        return out


def run_pool(items, fetch, consume, workers, stage, label, counts, host):
    """Fetches items on worker threads; consumes results on this thread (keeps SQLite/GPU here).

    `consume` tallies outcomes in `counts`; progress shows them plus how often `host` asked us to wait.
    """
    work = queue.Queue()
    for item in items:
        work.put(item)
    results = queue.Queue(maxsize=64)  # bounds memory: decoded previews are ~6 MB each

    def worker():
        while True:
            try:
                item = work.get_nowait()
            except queue.Empty:
                return
            results.put(fetch(item))

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(workers)]
    for th in threads:
        th.start()
    for done in range(1, len(items) + 1):
        consume(results.get())
        if done % 10 == 0 or done == len(items):
            tally = ", ".join(f"{n} {status}" for status, n in sorted(counts.items()))
            waits = SERVER_WAITS[host]
            emit(stage, f"{label} ({done}/{len(items)}): {tally}" + (f", asked to wait {waits}×" if waits else ""),
                 done, len(items), counts=dict(counts), waits=waits)
    consume(None)  # flush


def fill_audio(db, ids, rechecks=False):
    """Analyses songs with no audio yet (and failed lookups due a retry), or with `rechecks`, the
    songs Deezer had no preview for that are due a re-check."""
    stored = db.execute("SELECT value FROM ml_meta WHERE key = 'audio_model'").fetchone()
    if not stored or json.loads(stored[0]) != AUDIO_VERSION:
        # Embeddings from another model aren't comparable: re-analyse everything.
        db.execute("UPDATE ml_audio SET status = 'stale' WHERE status = 'ok'")
        set_meta(db, "audio_model", AUDIO_VERSION)
    if rechecks:
        pending = stale_misses(db, "ml_audio", "no_preview", ids)
    else:
        have = {r[0]: r[1] for r in db.execute("SELECT track_id, status FROM ml_audio")}
        retry = due_for_retry(db, "ml_audio")
        pending = [tid for tid in ids if have.get(tid) in (None, "stale") or tid in retry]
    if not pending:
        return
    tracks = list(load_tracks(db, pending).values())
    what = "re-checking previews of" if rechecks else "for"
    emit("audio", f"Loading audio model, {what} {len(tracks)} songs…", 0, len(tracks))
    embedder = AudioEmbedder()
    batch = []
    counts = defaultdict(int)

    def flush():
        if not batch:
            return
        vecs = embedder.embed([a for _, a, _ in batch])
        db.executemany(
            "INSERT OR REPLACE INTO ml_audio (track_id, status, source, embedding, updated_at) VALUES (?, 'ok', ?, ?, ?)",
            [(tid, src, v.astype(np.float32).tobytes(), now()) for (tid, _, src), v in zip(batch, vecs)])
        db.commit()
        batch.clear()

    def consume(result):
        if result is None:
            flush()
            return
        tid, audio, status, source = result
        counts[status] += 1
        if audio is None:
            store_unfound(db, "ml_audio", "no_preview", tid, status, {"source": source})
        else:
            batch.append((tid, audio, source))
            if len(batch) >= 16:
                flush()

    run_pool(tracks, fetch_audio, consume, workers=8, stage="audio",
             label="Re-checking previews" if rechecks else "Analysing audio", counts=counts, host="api.deezer.com")
    db.commit()


# ----------------------------------------------------------------------------- lyrics

TIMESTAMP = re.compile(r"^\[[^\]]*\]\s*")


def fetch_lyrics(t):
    try:
        params = {"artist_name": t["artist"] or "", "track_name": t["name"], "album_name": t["album"] or ""}
        if t["duration_ms"]:
            params["duration"] = round(t["duration_ms"] / 1000)
        # /api/get only matches within ±2 s of the duration; search catches near-misses.
        d = get_json("https://lrclib.net/api/get", params, LRCLIB)
        if d is None:
            hits = get_json("https://lrclib.net/api/search",
                            {"track_name": t["name"], "artist_name": t["artist"] or ""}, LRCLIB) or []
            secs = (t["duration_ms"] or 0) / 1000
            d = next((h for h in hits if not secs or abs((h.get("duration") or 0) - secs) <= 3), None)
        if not d:
            return t["id"], "missing", None
        if d.get("instrumental"):
            return t["id"], "instrumental", None
        text = d.get("plainLyrics") or "\n".join(
            TIMESTAMP.sub("", line) for line in (d.get("syncedLyrics") or "").splitlines())
        return (t["id"], "ok", text) if text.strip() else (t["id"], "missing", None)
    except Exception:  # noqa: BLE001
        return t["id"], "error", None


class TextEmbedder:
    def __init__(self):
        import torch
        from sentence_transformers import SentenceTransformer

        self.model = SentenceTransformer(TEXT_MODEL, device="cuda" if torch.cuda.is_available() else "cpu")

    def embed(self, texts):
        # The model reads ~128 tokens at a time, so embed verses separately and average them.
        pieces, owner = [], []
        for i, text in enumerate(texts):
            lines = [l.strip() for l in text.splitlines() if l.strip()]
            for k in range(0, min(len(lines), 96), 8):
                pieces.append(" / ".join(lines[k:k + 8]))
                owner.append(i)
        vecs = self.model.encode(pieces, batch_size=64, normalize_embeddings=True, show_progress_bar=False)
        result = np.zeros((len(texts), vecs.shape[1]), np.float32)
        for row, i in zip(vecs, owner):
            result[i] += row
        n = np.linalg.norm(result, axis=1, keepdims=True)
        return result / np.where(n == 0, 1, n)


def fill_lyrics(db, ids, rechecks=False):
    """Fetches lyrics for songs that have none looked up yet (and failed lookups due a retry), or
    with `rechecks`, the songs LRCLIB didn't have that are due a re-check."""
    if rechecks:
        pending = stale_misses(db, "ml_lyrics", "missing", ids)
    else:
        have = {r[0]: r[1] for r in db.execute("SELECT track_id, status FROM ml_lyrics")}
        retry = due_for_retry(db, "ml_lyrics")
        pending = [tid for tid in ids if have.get(tid) is None or tid in retry]
    if not pending:
        return
    tracks = list(load_tracks(db, pending).values())
    what = "re-checking" if rechecks else "for"
    emit("lyrics", f"Loading lyrics model, {what} {len(tracks)} songs…", 0, len(tracks))
    embedder = TextEmbedder()
    batch = []
    counts = defaultdict(int)

    def flush():
        if not batch:
            return
        vecs = embedder.embed([text for _, text in batch])
        db.executemany(
            "INSERT OR REPLACE INTO ml_lyrics (track_id, status, embedding, updated_at) VALUES (?, 'ok', ?, ?)",
            [(tid, v.astype(np.float32).tobytes(), now()) for (tid, _), v in zip(batch, vecs)])
        db.commit()
        batch.clear()

    def consume(result):
        if result is None:
            flush()
            return
        tid, status, text = result
        counts[status] += 1
        if status == "ok":
            batch.append((tid, text))
            if len(batch) >= 16:  # small batches: results are saved as they come in
                flush()
        else:
            store_unfound(db, "ml_lyrics", "missing", tid, status)
            db.commit()

    # One worker: LRCLIB asks clients to send requests sequentially.
    run_pool(tracks, fetch_lyrics, consume, workers=1, stage="lyrics",
             label="Re-checking lyrics" if rechecks else "Fetching lyrics", counts=counts, host="lrclib.net")
    db.commit()


# ----------------------------------------------------------------------------- artist genres

def musicbrainz_genres(artist_id, name):
    """An artist's genres: found via MusicBrainz's link to its Spotify page, else an unambiguous
    exact-name match. Returns None when the artist or any genre/tag can't be found."""
    hit = get_json(f"{MUSICBRAINZ}/url", {"resource": f"https://open.spotify.com/artist/{artist_id}",
                                          "inc": "artist-rels", "fmt": "json"}, MB_LIMIT)
    linked = [r["artist"] for r in (hit or {}).get("relations", []) if r.get("artist")]
    mbid = linked[0]["id"] if linked else None
    if not mbid and name:
        found = get_json(f"{MUSICBRAINZ}/artist", {"query": f'artist:"{name}"', "limit": 3, "fmt": "json"}, MB_LIMIT) or {}
        exact = [a for a in found.get("artists", [])
                 if a.get("score", 0) >= 95 and a.get("name", "").casefold() == name.casefold()]
        mbid = exact[0]["id"] if len(exact) == 1 else None
    if not mbid:
        return None
    info = get_json(f"{MUSICBRAINZ}/artist/{mbid}", {"inc": "genres tags", "fmt": "json"}, MB_LIMIT) or {}
    genres = [g["name"] for g in sorted(info.get("genres", []), key=lambda g: -g.get("count", 0))]
    tags = [t["name"] for t in sorted(info.get("tags", []), key=lambda t: -t.get("count", 0)) if t.get("count", 0) > 0]
    combined = list(dict.fromkeys(genres + tags[:GENRE_TOP_TAGS]))
    return combined or None


def fill_artist_genres(db, ids, rechecks=False):
    """Looks up artists of the given songs that haven't been looked up yet, or with `rechecks`, a
    few whose last lookup found nothing and are due a re-check (MusicBrainz keeps growing)."""
    wanted = set(ids)
    artists = {}
    for aid, name, tid in db.execute("SELECT artist_id, artist_name, track_id FROM track_artists WHERE artist_id IS NOT NULL"):
        if tid in wanted:
            artists.setdefault(aid, name)
    if rechecks:
        todo = [(a, artists[a]) for a in due_rechecks(
            db.execute("SELECT id, fetched_at, misses FROM artists WHERE genres IS NULL"), artists)]
    else:
        have = {r[0] for r in db.execute("SELECT id FROM artists")}
        todo = [(a, n) for a, n in artists.items() if a not in have]
    if not todo:
        return
    counts = defaultdict(int)
    for k, (aid, name) in enumerate(todo, 1):
        try:
            genres = musicbrainz_genres(aid, name)
        except Exception:  # noqa: BLE001 - not stored, so it's tried again on a later run
            counts["error"] += 1
            continue
        counts["found" if genres else "none"] += 1
        db.execute("INSERT INTO artists (id, name, genres, fetched_at, misses) VALUES (?, ?, ?, ?, ?)"
                   " ON CONFLICT (id) DO UPDATE SET name = excluded.name, genres = excluded.genres,"
                   " fetched_at = excluded.fetched_at,"
                   " misses = CASE WHEN excluded.genres IS NULL THEN misses + 1 ELSE 0 END",
                   (aid, name, json.dumps(genres) if genres else None, now(), int(not genres)))
        db.commit()
        if k % 10 == 0 or k == len(todo):
            tally = ", ".join(f"{n} {s}" for s, n in sorted(counts.items()))
            label = "Re-checking artist genres" if rechecks else "Artist genres"
            emit("genres", f"{label} ({k}/{len(todo)}): {tally}", k, len(todo))


# ----------------------------------------------------------------------------- dataset

class Library:
    def __init__(self, db):
        self.playlists = {r[0]: dict(zip(("id", "name", "kind"), r)) for r in db.execute(
            "SELECT id, name, kind FROM playlists WHERE present = 1 AND owned = 1")}
        self.members = defaultdict(set)
        for pid, tid in db.execute("SELECT playlist_id, track_id FROM playlist_tracks"):
            if pid in self.playlists:
                self.members[pid].add(tid)
        self.audio = {tid: np.frombuffer(b, np.float32) for tid, b in db.execute(
            "SELECT track_id, embedding FROM ml_audio WHERE status = 'ok'")}
        self.lyrics = {tid: np.frombuffer(b, np.float32) for tid, b in db.execute(
            "SELECT track_id, embedding FROM ml_lyrics WHERE status = 'ok'")}
        self.artists = defaultdict(list)
        for tid, aid, pos in db.execute(
                "SELECT track_id, artist_id, position FROM track_artists WHERE artist_id IS NOT NULL"):
            self.artists[tid].append((aid, pos))
        self.isrc = dict(db.execute("SELECT id, isrc FROM tracks"))

        self.targets = [pid for pid, p in self.playlists.items()
                        if p["kind"] in KEEPER_KINDS
                        and len([t for t in self.members[pid] if t in self.audio]) >= MIN_MEMBERS]
        kept = set()
        for pid, p in self.playlists.items():
            if p["kind"] in KEPT_KINDS:
                kept |= self.members[pid]
        # Reference songs: kept songs we have audio for.
        self.universe = sorted(t for t in kept if t in self.audio)

        # Genre tags per song (union of its artists'), as multi-hot vectors over the tags shared
        # by at least GENRE_MIN_SONGS kept songs.
        artist_genres = {a: json.loads(g) for a, g in db.execute("SELECT id, genres FROM artists WHERE genres IS NOT NULL")}
        song_tags = {}
        for tid, artists in self.artists.items():
            tags = set()
            for aid, _ in artists:
                tags.update(artist_genres.get(aid, ()))
            if tags:
                song_tags[tid] = tags
        tag_counts = defaultdict(int)
        for t in self.universe:
            for g in song_tags.get(t, ()):
                tag_counts[g] += 1
        self.genre_vocab = sorted(g for g, n in tag_counts.items() if n >= GENRE_MIN_SONGS)
        index = {g: i for i, g in enumerate(self.genre_vocab)}
        self.genres = {}
        for t, tags in song_tags.items():
            v = np.zeros(len(self.genre_vocab), np.float32)
            for g in tags:
                if g in index:
                    v[index[g]] = 1
            if v.any():
                self.genres[t] = v

    def vectors(self, ids):
        """Audio embedding with the lyrics embedding (when known) mixed in, unit length.

        Each part is centred on the library average first: raw CLAP vectors all share a big
        common component (average cosine between two songs ~0.96), which makes a few "hub"
        songs look similar to everything. Mirrors VectorIndex::build in src-tauri/src/explore.rs.
        """
        genre_dim = len(self.genre_vocab)
        if not hasattr(self, "_means"):
            self._means = (np.mean(list(self.audio.values()), axis=0),
                           np.mean(list(self.lyrics.values()), axis=0) if self.lyrics else np.zeros(TEXT_DIM),
                           np.mean(list(self.genres.values()), axis=0) if self.genres else np.zeros(genre_dim))
        audio_mean, lyrics_mean, genre_mean = self._means
        X = np.zeros((len(ids), AUDIO_DIM + TEXT_DIM + genre_dim), np.float32)
        for i, t in enumerate(ids):
            a = self.audio[t] - audio_mean
            X[i, :AUDIO_DIM] = a / (np.linalg.norm(a) + 1e-9)
            if t in self.lyrics:
                l = self.lyrics[t] - lyrics_mean
                X[i, AUDIO_DIM:AUDIO_DIM + TEXT_DIM] = LYRICS_WEIGHT * l / (np.linalg.norm(l) + 1e-9)
            if genre_dim and t in self.genres:
                g = self.genres[t] - genre_mean
                X[i, AUDIO_DIM + TEXT_DIM:] = GENRE_WEIGHT * g / (np.linalg.norm(g) + 1e-9)
        return X / np.linalg.norm(X, axis=1, keepdims=True)

    def labels(self, ids):
        Y = np.zeros((len(ids), len(self.targets)), np.float32)
        index = {t: i for i, t in enumerate(ids)}
        for j, pid in enumerate(self.targets):
            for t in self.members[pid]:
                if t in index:
                    Y[index[t], j] = 1
        return Y

    def artist_history(self, train_ids, test_ids):
        """Mirror of the app's artist-history suggestion, using training songs only."""
        train = set(train_ids)
        known = defaultdict(int)
        count = defaultdict(lambda: defaultdict(int))
        target_index = {pid: j for j, pid in enumerate(self.targets)}
        for t in train:
            for aid, _ in self.artists[t]:
                known[aid] += 1
        for pid in self.targets:
            for t in self.members[pid] & train:
                for aid, _ in self.artists[t]:
                    count[aid][pid] += 1
        S = np.zeros((len(test_ids), len(self.targets)), np.float32)
        for i, t in enumerate(test_ids):
            for aid, pos in self.artists[t]:
                if not known[aid]:
                    continue
                w = 1.0 if pos == 0 else 0.3  # featured artist weight (originally 0.6)
                for pid, c in count[aid].items():
                    S[i, target_index[pid]] += w * c / (known[aid] + 1)
        return S


# ----------------------------------------------------------------------------- sound-alikes

def neighbour_scores(ref_vectors, ref_labels, query_vectors, exclude=None, k=NEIGHBOURS):
    """For each query song: weighted share of its k most similar reference songs in each playlist.

    Similarity is cosine; weights are similarity cubed so the closest matches count most.
    `exclude[i]` is a reference row to skip (the query song itself, when it's in the library).
    """
    import torch

    dev = "cuda" if torch.cuda.is_available() else "cpu"
    ref = torch.tensor(ref_vectors, device=dev)
    lab = torch.tensor(ref_labels, device=dev)
    out = np.zeros((len(query_vectors), ref_labels.shape[1]), np.float32)
    for start in range(0, len(query_vectors), 512):
        q = torch.tensor(query_vectors[start:start + 512], device=dev)
        sim = q @ ref.T
        if exclude is not None:
            for row, col in enumerate(exclude[start:start + 512]):
                if col is not None:
                    sim[row, col] = -1
        top, idx = sim.topk(min(k, ref.shape[0]), dim=1)
        w = top.clamp(min=0) ** 3
        scores = (w.unsqueeze(2) * lab[idx]).sum(1) / (w.sum(1, keepdim=True) + 1e-9)
        out[start:start + len(q)] = scores.cpu().numpy()
    return out


def blend(neighbours, history, weight=HISTORY_WEIGHT):
    """Same blend the app uses: each source scaled to its best playlist, history weighted up."""
    def scaled(s):
        return s / (s.max(axis=1, keepdims=True) + 1e-9)
    return scaled(neighbours) + weight * scaled(history)


# ----------------------------------------------------------------------------- evaluation

def evaluate(db, folds=5):
    """Cross-validated vibe hit@3 (a correct vibe playlist in the top 3), split by whether the
    song's artist already appears in the training songs."""
    lib = Library(db)
    labeled = [t for t in lib.universe if any(t in lib.members[p] for p in lib.targets)]
    groups = defaultdict(list)  # keep single/album versions of a recording in the same fold
    for t in labeled:
        groups[lib.isrc.get(t) or t].append(t)
    keys = sorted(groups)
    np.random.default_rng(0).shuffle(keys)

    vibe_cols = np.array([lib.playlists[p]["kind"] == "vibe" for p in lib.targets])
    hits = defaultdict(list)
    for f in range(folds):
        emit("eval", f"Fold {f + 1}/{folds}", f, folds)
        test = [t for k in keys[f::folds] for t in groups[k]]
        test_set = set(test)
        train = [t for t in lib.universe if t not in test_set]
        Y_train, Y = lib.labels(train), lib.labels(test)
        history = lib.artist_history(train, test)
        neighbours = neighbour_scores(lib.vectors(train), Y_train, lib.vectors(test))
        popular = np.repeat(Y_train.mean(0, keepdims=True), len(test), axis=0)
        methods = {
            "artist history": history,
            "biggest playlists + history": blend(popular, history),
            "sound-alikes": neighbours,
            "sound-alikes + history": blend(neighbours, history),
        }
        for name, scores in methods.items():
            for i in range(len(test)):
                truth = (Y[i] > 0) & vibe_cols
                if not truth.any():
                    continue
                ranked = np.argsort(-np.where(vibe_cols, scores[i], -np.inf))
                hit = bool(scores[i][vibe_cols].max() > 0 and truth[ranked[:3]].any())
                group = "known artist" if history[i].max() > 0 else "new artist"
                hits[(name, group)].append(hit)
                hits[(name, "all")].append(hit)

    report = defaultdict(dict)
    for (name, group), values in hits.items():
        report[name][group] = round(float(np.mean(values)) * 100, 1)
    report = dict(report)
    report["_counts"] = {
        "songs_with_audio": len(lib.audio), "reference_songs": len(lib.universe),
        "labeled_songs": len(labeled), "playlists_modeled": len(lib.targets),
        "with_lyrics": len(lib.lyrics),
        "new_artist_tests": len(hits[("artist history", "new artist")]),
        "known_artist_tests": len(hits[("artist history", "known artist")]),
    }
    set_meta(db, "eval", report)
    set_meta(db, "eval_at", now())
    return report


# ----------------------------------------------------------------------------- scoring

def score_liked(db):
    lib = Library(db)
    if len(lib.universe) < 50 or not lib.targets:
        emit("score", "Not enough analysed songs yet")
        return
    # Explore (Rust) builds the same vectors; it needs each song's genre tags over this vocabulary.
    db.execute("DELETE FROM ml_genres")
    db.executemany("INSERT INTO ml_genres (track_id, embedding) VALUES (?, ?)",
                   [(t, v.astype(np.float32).tobytes()) for t, v in lib.genres.items()])
    liked = [tid for (tid,) in db.execute("SELECT track_id FROM liked") if tid in lib.audio]
    db.execute("DELETE FROM ml_scores")
    if liked:
        emit("score", f"Comparing {len(liked)} liked songs with {len(lib.universe)} of yours…")
        position = {t: i for i, t in enumerate(lib.universe)}
        scores = neighbour_scores(lib.vectors(lib.universe), lib.labels(lib.universe), lib.vectors(liked),
                                  exclude=[position.get(t) for t in liked])
        db.executemany(
            "INSERT INTO ml_scores (track_id, target, score) VALUES (?, ?, ?)",
            [(tid, pid, float(scores[i, j]))
             for i, tid in enumerate(liked) for j, pid in enumerate(lib.targets) if scores[i, j] > 0])
    db.commit()
    set_meta(db, "trained_at", now())
    set_meta(db, "reference_songs", len(lib.universe))
    # What produced these scores; the app copies it into each suggestion_log row so real-use
    # accuracy can be compared across setting changes.
    set_meta(db, "scoring", {
        "audio_model": AUDIO_VERSION, "text_model": TEXT_MODEL, "lyrics_weight": LYRICS_WEIGHT,
        "genre_weight": GENRE_WEIGHT, "genre_vocab": len(lib.genre_vocab), "neighbours": NEIGHBOURS,
        "reference_songs": len(lib.universe), "targets": len(lib.targets)})
    # "scored" tells the app to reload suggestions now, while the run goes on to re-checks.
    emit("scored", f"Scored {len(liked)} liked song{'s' if len(liked) != 1 else ''}", len(liked), len(liked))


# ----------------------------------------------------------------------------- main

def acquire_lock(db_path):
    """One analysis at a time (the app runs one after every sync); returns None if taken."""
    handle = open(db_path + ".ml-lock", "a+")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["update", "eval"])
    parser.add_argument("--db", default=default_db())
    parser.add_argument("--skip-lyrics", action="store_true")
    # The app passes this so that, if the background run is analysing, it waits and then scores
    # (quickly, as that run did the lookups) instead of ending with nothing to show.
    parser.add_argument("--wait-for-lock", action="store_true")
    args = parser.parse_args()

    lock = acquire_lock(args.db)
    if lock is None and args.wait_for_lock:
        emit("wait", "Waiting for the background analysis to finish…")
        while lock is None:
            time.sleep(2)
            lock = acquire_lock(args.db)
    if lock is None:
        emit("done", "Another audio analysis is already running")
        return

    db = connect(args.db)
    ids = tracks_needing_features(db)
    # Genres only matter for the reference library (kept songs) and the songs being sorted.
    kinds = ",".join(f"'{k}'" for k in KEPT_KINDS)
    genre_ids = [r[0] for r in db.execute(f"""
        SELECT DISTINCT pt.track_id FROM playlist_tracks pt JOIN playlists p ON p.id = pt.playlist_id
        WHERE p.present = 1 AND p.owned = 1 AND p.kind IN ({kinds})
        UNION SELECT track_id FROM liked""")]

    def fill(rechecks):
        fill_audio(db, ids, rechecks)
        if not args.skip_lyrics:
            fill_lyrics(db, ids, rechecks)
        fill_artist_genres(db, genre_ids, rechecks)

    fill(rechecks=False)
    if args.command == "eval":
        fill(rechecks=True)
        report = evaluate(db)
        emit("done", "Evaluation finished", report=report)
    else:
        # Score first so new songs' suggestions don't wait on re-checks; what those find is used
        # from the next run on (rescoring now would reset whatever is ticked in Sort).
        score_liked(db)
        fill(rechecks=True)
        emit("done", "Suggestions updated")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        emit("error", f"{type(e).__name__}: {e}")
        sys.exit(1)
