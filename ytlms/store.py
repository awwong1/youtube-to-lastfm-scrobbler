"""Local SQLite state: scrobble history, dedupe, radio slicing, metadata cache.

Keeping state locally means the pipeline makes idempotency and rate-limit
decisions without extra API calls, and it survives offline. The metadata
cache is what keeps YouTube API quota usage near zero (1 unit per unique
video per TTL, not per scrobble tick).
"""
from __future__ import annotations

import sqlite3
import threading
import time

_SCHEMA = """
CREATE TABLE IF NOT EXISTS scrobbles (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    artist TEXT NOT NULL,
    track TEXT NOT NULL,
    video_id TEXT,
    duration INTEGER,
    source TEXT
);
CREATE INDEX IF NOT EXISTS idx_scrobbles_track
    ON scrobbles (artist, track, ts);

CREATE TABLE IF NOT EXISTS radio (
    key TEXT PRIMARY KEY,
    started_ts REAL NOT NULL,
    last_slice_ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS video_meta (
    video_id TEXT PRIMARY KEY,
    fetched_ts REAL NOT NULL,
    title TEXT,
    channel TEXT,
    duration_sec INTEGER,
    category_id TEXT
);
"""


class Store:
    """Thread-safe SQLite state.

    The intake server handles each request in its own thread
    (ThreadingHTTPServer), so the connection is opened with
    check_same_thread=False and every operation is serialized with a
    lock — that also keeps radio-due check-and-set atomic, which is what
    prevents double-scrobbling when two beats arrive at once.
    """

    def __init__(self, path: str = ":memory:"):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock:
            self.conn.executescript(_SCHEMA)
            self.conn.commit()

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    # -- history / dedupe ---------------------------------------------------

    def record_scrobble(
        self,
        artist: str,
        track: str,
        *,
        ts: float | None = None,
        video_id: str = "",
        duration: int | None = None,
        source: str = "",
    ) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO scrobbles (ts, artist, track, video_id, duration, source)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (ts if ts is not None else time.time(), artist, track,
                 video_id, duration, source),
            )
            self.conn.commit()

    def recent_scrobble(
        self, artist: str, track: str, window_sec: int, now: float
    ) -> bool:
        with self._lock:
            row = self.conn.execute(
                "SELECT MAX(ts) FROM scrobbles WHERE artist = ? AND track = ? AND ts > ?",
                (artist, track, now - window_sec),
            ).fetchone()
        return row is not None and row[0] is not None

    def claim_scrobble(
        self,
        artist: str,
        track: str,
        window_sec: int,
        now: float,
        *,
        video_id: str = "",
        duration: int | None = None,
        source: str = "",
    ) -> bool:
        """Atomically record a scrobble unless one already exists in the window.

        The check-and-insert happens in one statement under the lock, so
        concurrent beats (ThreadingHTTPServer, one thread per request) can
        never both win — the first caller inserts, the rest get False.
        Returns True if this caller won the claim.
        """
        with self._lock:
            cur = self.conn.execute(
                "INSERT INTO scrobbles (ts, artist, track, video_id, duration, source)"
                " SELECT ?, ?, ?, ?, ?, ?"
                " WHERE NOT EXISTS ("
                "   SELECT 1 FROM scrobbles"
                "   WHERE artist = ? AND track = ? AND ts > ?"
                ")",
                (now, artist, track, video_id, duration, source,
                 artist, track, now - window_sec),
            )
            self.conn.commit()
            return cur.rowcount == 1

    def find_video(
        self, artist: str, track: str, limit: int = 5
    ) -> list[dict]:
        """The scrobble -> video map: most recent videos for an artist+track.

        Last.fm has no field to attach a source video to a scrobble, so the
        mapping lives here. Matching is exact first, then tolerant of
        case/whitespace and partial names (the same track can arrive with
        slightly different titles).
        """
        import re

        def norm(s: str) -> str:
            return re.sub(r"\s+", " ", s or "").strip().lower()

        a, t = norm(artist), norm(track)
        with self._lock:
            rows = self.conn.execute(
                "SELECT artist, track, video_id, ts FROM scrobbles"
                " WHERE video_id IS NOT NULL AND video_id != ''"
                " ORDER BY ts DESC LIMIT 1000",
            ).fetchall()
        out: list[dict] = []
        for artist_v, track_v, video_id, ts in rows:
            an, tn = norm(artist_v), norm(track_v)
            if an == a and tn == t:
                out.append(
                    {"artist": artist_v, "track": track_v,
                     "video_id": video_id, "ts": ts}
                )
                if len(out) >= limit:
                    break
        if out:
            return out
        # Tolerant pass: one side matched exactly, the other contains it.
        for artist_v, track_v, video_id, ts in rows:
            an, tn = norm(artist_v), norm(track_v)
            if (an == a and t in tn) or (tn == t and a in an):
                out.append(
                    {"artist": artist_v, "track": track_v,
                     "video_id": video_id, "ts": ts}
                )
                if len(out) >= limit:
                    break
        return out

    def release_claim(
        self, artist: str, track: str, ts: float
    ) -> None:
        """Undo a claim whose Last.fm call failed (keeps dedupe honest)."""
        with self._lock:
            self.conn.execute(
                "DELETE FROM scrobbles WHERE ts = ? AND artist = ? AND track = ?",
                (ts, artist, track),
            )
            self.conn.commit()

    # -- radio slicing ------------------------------------------------------

    def radio_due(
        self,
        key: str,
        slice_sec: int,
        now: float,
    ) -> tuple[bool, float | None, int | None]:
        """Return (due, slice_start_ts, slice_duration_sec).

        First sighting of a mix: due immediately (slice starts now).
        Afterwards: due once `slice_sec` have elapsed since the last slice;
        the scrobble covers the elapsed window starting at the previous
        slice timestamp.
        """
        with self._lock:
            row = self.conn.execute(
                "SELECT started_ts, last_slice_ts FROM radio WHERE key = ?", (key,)
            ).fetchone()

            if row is None:
                self._set_radio(key, now, now)
                return True, now, slice_sec

            started, last_slice = row
            if now - last_slice >= slice_sec:
                self._set_radio(key, started, now)
                elapsed = int(max(1, min(now - last_slice, slice_sec * 4)))
                return True, last_slice, elapsed
            return False, None, None

    def _set_radio(self, key: str, started: float, last_slice: float) -> None:
        """Caller must hold self._lock."""
        self.conn.execute(
            "INSERT INTO radio (key, started_ts, last_slice_ts) VALUES (?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET started_ts = excluded.started_ts,"
            " last_slice_ts = excluded.last_slice_ts",
            (key, started, last_slice),
        )
        self.conn.commit()

    # -- video metadata cache -----------------------------------------------

    def get_video_meta(self, video_id: str, ttl_sec: int, now: float) -> dict | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT fetched_ts, title, channel, duration_sec, category_id"
                " FROM video_meta WHERE video_id = ?",
                (video_id,),
            ).fetchone()
        if row is None or now - row[0] > ttl_sec:
            return None
        return {
            "video_id": video_id,
            "title": row[1] or "",
            "channel": row[2] or "",
            "duration_sec": row[3],
            "category_id": row[4] or "",
        }

    def put_video_meta(self, meta: dict, now: float | None = None) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO video_meta (video_id, fetched_ts, title, channel,"
                " duration_sec, category_id) VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(video_id) DO UPDATE SET fetched_ts = excluded.fetched_ts,"
                " title = excluded.title, channel = excluded.channel,"
                " duration_sec = excluded.duration_sec,"
                " category_id = excluded.category_id",
                (
                    meta["video_id"],
                    now if now is not None else time.time(),
                    meta.get("title", ""),
                    meta.get("channel", ""),
                    meta.get("duration_sec"),
                    meta.get("category_id", ""),
                ),
            )
            self.conn.commit()
