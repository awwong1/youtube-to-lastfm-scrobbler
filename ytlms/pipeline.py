"""The pipeline: turn a raw playback event into a Last.fm scrobble decision.

This is the "brain" of the project and the part a first-party Last.fm client
would own centrally. Order of operations:

  1. Enrich  -- fill title/channel/duration/category from the YouTube Data
                API (OAuth, cached) or oEmbed (keyless) when the client only
                sent a video ID / URL.
  2. Policy  -- hard blacklists (video ID, channel, title regex).
  3. Parse   -- title -> (artist, track) with a confidence score.
  4. Classify-- music vs. non-music, track vs. radio (long-form slicing).
  5. Execute -- dedupe, then scrobble (or a radio slice) via the Last.fm API.

Every decision returns a human-readable reason; `--dry-run` executes nothing.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from ytlms import google, oembed
from ytlms.classify import ACTION_RADIO, ACTION_SCROBBLE, resolve_borderline, score_event
from ytlms.config import Config
from ytlms.extract import Extractor, get_extractor
from ytlms.lastfm import LastFM, LastFMError
from ytlms.parse import CONFIDENCE_LOW
from ytlms.store import Store

SCROBBLED = "scrobbled"
RADIO_SCROBBLE = "radio-scrobble"
PENDING_RADIO = "pending-radio"
WOULD_SCROBBLE = "would-scrobble"
WOULD_RADIO = "would-radio-scrobble"
SKIPPED = "skipped"
NOW_PLAYING = "now-playing"
NOW_PLAYING_CLEARED = "now-playing-cleared"
WOULD_NOW_PLAYING = "would-now-playing"
WOULD_CLEAR_NOW_PLAYING = "would-clear-now-playing"

# Duplicate now_playing suppression window. Two clients (extension +
# userscript in the same browser) or a double-fired beat can report the same
# track within seconds; inside this window the repeat collapses to one
# Last.fm call and one event-log row instead of a duplicate "NP" entry.
NOW_PLAYING_DEDUPE_SEC = 10.0


def scrobble_threshold(cfg: Config, duration_sec: int | None) -> int:
    """Seconds a track must have played before a beat may scrobble.

    Live-first, skip-safe: a short floor (Last.fm rejects tracks under 30 s),
    a fraction of the track so songs that are quickly skipped never count,
    and a cap so long tracks still appear live within a few minutes.

        threshold = min(max_wait, max(min_played, fraction * duration))
    """
    fraction = max(0.0, min(1.0, cfg.live_fraction))
    if not duration_sec or duration_sec <= 0:
        return int(cfg.live_min_played_sec)
    return int(
        min(
            cfg.live_max_wait_sec,
            max(cfg.live_min_played_sec, fraction * duration_sec),
        )
    )


@dataclass
class ScrobbleEvent:
    """A playback sighting from any client (userscript, CLI, official app)."""

    title: str = ""
    channel: str = ""
    video_id: str = ""
    duration_sec: int | None = None
    played_sec: int | None = None  # how far into the track the beat was sent
    category: str = ""
    source: str = "manual"  # "ytm" | "youtube" | "manual" | ...
    url: str = ""
    event: str = "scrobble"  # "scrobble" | "now_playing" | "ended"


@dataclass(frozen=True)
class Result:
    action: str
    reason: str
    artist: str = ""
    track: str = ""
    dry_run: bool = False
    meta: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "action": self.action,
            "reason": self.reason,
            "artist": self.artist,
            "track": self.track,
            "dry_run": self.dry_run,
            "meta": self.meta,
        }


class Service:
    """Binds config + state + (optional) clients into a scrobble engine."""

    def __init__(
        self,
        config: Config,
        store: Store,
        lastfm: LastFM | None = None,
        enable_google: bool = True,
        extractor: Extractor | None = None,
    ):
        self.config = config
        self.store = store
        self.lastfm = lastfm
        self.enable_google = enable_google
        self.extractor = extractor or get_extractor(config)
        # Badge backstop: remember the most recently seen video_id so a
        # scrobble can re-assert now-playing only for the track the user is
        # actually on, never a stale one that raced ahead. Guarded because the
        # intake server is threaded.
        self._latest_video_id = ""
        self._latest_lock = threading.Lock()
        # Duplicate now_playing suppression: (video_id-or-name, ts) of the
        # last accepted now-playing beat. Guarded like _latest above.
        self._last_now_playing: tuple[str, float] | None = None
        self._np_lock = threading.Lock()

    # -- now-playing badge guard --------------------------------------------

    def _mark_latest(self, video_id: str) -> None:
        """Record the most recently seen track (called for every beat)."""
        if video_id:
            with self._latest_lock:
                self._latest_video_id = video_id

    def _is_current_track(self, video_id: str) -> bool:
        """True when `video_id` is still the newest track the service has seen.

        Beats without a video_id (manual/CLI) have nothing newer to compare
        against, so they always pass. This stops a slow, in-flight scrobble
        for track N from overwriting the badge once the user has moved on to
        track N+1.
        """
        if not video_id:
            return True
        with self._latest_lock:
            return self._latest_video_id == video_id

    # -- metadata enrichment -------------------------------------------------

    def enrich(self, event: ScrobbleEvent) -> tuple[ScrobbleEvent, dict]:
        """Fill missing fields from the best available source, with cache."""
        now = time.time()
        if not event.video_id and event.url:
            event.video_id = oembed.extract_video_id(event.url) or ""

        if event.video_id:
            cached = self.store.get_video_meta(
                event.video_id, self.config.meta_cache_ttl_sec, now
            )
            if cached:
                return self._merge(event, cached), {"meta_source": "cache"}

            meta: dict | None = None
            meta_source = "oembed"
            if self.enable_google:
                try:
                    meta = google.fetch_video_meta(
                        event.video_id, self.config.google_credentials_json
                    )
                    meta_source = "google"
                except Exception:  # noqa: BLE001 - fall through to oEmbed
                    meta = None
            if meta is None:
                try:
                    meta = oembed.fetch_oembed(event.video_id)
                except RuntimeError:
                    meta = None
            if meta:
                meta.setdefault("category_id", "")
                self.store.put_video_meta(meta, now)
                return self._merge(event, meta), {"meta_source": meta_source}
        return event, {"meta_source": "client"}

    @staticmethod
    def _merge(event: ScrobbleEvent, meta: dict) -> ScrobbleEvent:
        return ScrobbleEvent(
            title=event.title or meta.get("title", ""),
            channel=event.channel or meta.get("channel", ""),
            video_id=event.video_id or meta.get("video_id", ""),
            duration_sec=event.duration_sec or meta.get("duration_sec"),
            played_sec=event.played_sec,
            category=event.category
            or google.CATEGORY_NAMES.get(meta.get("category_id", ""), ""),
            source=event.source,
            url=event.url,
            event=event.event,
        )

    # -- main entry point -----------------------------------------------------

    def handle_event(
        self, event: ScrobbleEvent, *, dry_run: bool = False, now: float | None = None
    ) -> Result:
        cfg = self.config
        now = now if now is not None else time.time()
        event, meta_info = self.enrich(event)
        self._mark_latest(event.video_id)

        # 2. Hard blacklists.
        if event.video_id and event.video_id in cfg.blacklist_video_ids:
            return Result(SKIPPED, "blacklisted video_id", dry_run=dry_run, meta=meta_info)
        if cfg.is_blacklisted_channel(event.channel):
            return Result(
                SKIPPED, f"blacklisted channel: {event.channel}",
                dry_run=dry_run, meta=meta_info,
            )
        if cfg.title_is_blacklisted(event.title):
            return Result(SKIPPED, "blacklisted title pattern", dry_run=dry_run, meta=meta_info)

        # 3. Extract (rules or local model, per extract.backend).
        parsed = self.extractor.extract(event.title, event.channel)
        if not parsed.artist:
            return Result(
                SKIPPED, f"no artist resolvable (parse: {parsed.method})",
                dry_run=dry_run, meta=meta_info,
            )
        if cfg.require_confident_parse and parsed.confidence == CONFIDENCE_LOW:
            return Result(
                SKIPPED,
                f"low-confidence parse ({parsed.method}); set "
                "require_confident_parse=false to allow",
                artist=parsed.artist, track=parsed.track,
                dry_run=dry_run, meta=meta_info,
            )

        # 4. Classify.
        verdict = score_event(
            title=event.title,
            channel=event.channel,
            source=event.source,
            category=event.category,
            duration_sec=event.duration_sec,
            is_whitelisted=cfg.is_whitelisted_channel(event.channel),
            max_track_duration_sec=cfg.max_track_duration_sec,
            min_duration_sec=cfg.min_duration_sec,
            radio_slice_long_form=cfg.radio_slice_long_form,
        )
        action = resolve_borderline(verdict, cfg.default)
        if action not in (ACTION_SCROBBLE, ACTION_RADIO):
            return Result(
                SKIPPED, verdict.reason, artist=parsed.artist, track=parsed.track,
                dry_run=dry_run, meta=meta_info,
            )

        # 5. Execute.
        if event.event == "now_playing":
            return self._now_playing(
                parsed.artist, parsed.track, event,
                dry_run=dry_run, now=now, meta=meta_info,
            )
        if event.event == "ended":
            return self._ended(event, dry_run=dry_run, now=now, meta=meta_info)
        if action == ACTION_RADIO:
            return self._radio(
                parsed.artist, parsed.track, event, dry_run=dry_run, now=now, meta=meta_info
            )
        # Live gate: the client reports how far the track had played; the
        # service (not the client) is the final authority on when a beat
        # counts. Manual beats without played_sec (CLI) are never gated.
        if event.played_sec is not None:
            need = scrobble_threshold(cfg, event.duration_sec)
            if event.played_sec < need:
                return Result(
                    SKIPPED,
                    f"below live threshold (played {event.played_sec}s, needs {need}s)",
                    artist=parsed.artist, track=parsed.track,
                    dry_run=dry_run, meta=meta_info,
                )
        meta = {**meta_info, "scrobble_after_sec": scrobble_threshold(cfg, event.duration_sec)}
        return self._track(
            parsed.artist, parsed.track, event, dry_run=dry_run, now=now, meta=meta
        )

    # -- execution paths -------------------------------------------------------

    def _track(
        self, artist: str, track: str, event: ScrobbleEvent,
        *, dry_run: bool, now: float, meta: dict,
    ) -> Result:
        cfg = self.config
        if dry_run:
            if self.store.recent_scrobble(artist, track, cfg.dedupe_window_sec, now):
                return Result(
                    SKIPPED, f"duplicate within {cfg.dedupe_window_sec}s",
                    artist=artist, track=track, dry_run=dry_run, meta=meta,
                )
            return Result(
                WOULD_SCROBBLE, "dry run; no Last.fm call made",
                artist=artist, track=track, dry_run=True, meta=meta,
            )
        self._require_client()
        # Atomic claim: exactly one of N concurrent beats can win, even though
        # the Last.fm call below is slow (the check and insert must not be
        # separated by a network round-trip).
        if not self.store.claim_scrobble(
            artist, track, cfg.dedupe_window_sec, now,
            video_id=event.video_id, duration=event.duration_sec,
            source=event.source,
        ):
            return Result(
                SKIPPED, f"duplicate within {cfg.dedupe_window_sec}s",
                artist=artist, track=track, dry_run=dry_run, meta=meta,
            )
        try:
            self.lastfm.scrobble(  # type: ignore[union-attr]
                artist, track,
                timestamp=int(now),
                duration=event.duration_sec,
            )
        except LastFMError:
            self.store.release_claim(artist, track, now)
            raise
        # Badge backstop. The "Scrobbling now" pill is a first-come, last-wins
        # marker set ONLY by a track's start-of-play `now_playing` beat and
        # cleared by an `ended` beat — a scrobble never touches it. If that
        # start-beat was missed or dropped (e.g. the server was restarting),
        # the badge would sit on the previous track. Re-assert it here, only
        # while this is still the current track; it is idempotent so it cannot
        # double up, and never fatal to an already-successful scrobble.
        if self._is_current_track(event.video_id):
            try:
                self.lastfm.update_now_playing(  # type: ignore[union-attr]
                    artist, track, duration=event.duration_sec
                )
            except LastFMError:
                pass  # best-effort: the scrobble already landed
        return Result(
            SCROBBLED, "ok", artist=artist, track=track, dry_run=False, meta=meta
        )

    def _radio(
        self, artist: str, track: str, event: ScrobbleEvent,
        *, dry_run: bool, now: float, meta: dict,
    ) -> Result:
        cfg = self.config
        key = event.video_id or f"track:{artist}|{track}"
        due, slice_start, slice_duration = self.store.radio_due(
            key, cfg.radio_slice_sec, now
        )
        if not due:
            return Result(
                PENDING_RADIO,
                f"radio: next slice due in {cfg.radio_slice_sec}s",
                artist=artist, track=track, dry_run=dry_run, meta=meta,
            )
        if dry_run:
            return Result(
                WOULD_RADIO,
                f"radio slice {slice_duration}s (dry run)",
                artist=artist, track=track, dry_run=True, meta=meta,
            )
        self._require_client()
        self.lastfm.scrobble(  # type: ignore[union-attr]
            artist, track,
            timestamp=int(slice_start),
            duration=slice_duration,
            streamid=key,
        )
        self.store.record_scrobble(
            artist, track, ts=now, video_id=key,
            duration=slice_duration, source=f"radio:{event.source}",
        )
        return Result(
            RADIO_SCROBBLE,
            f"radio slice {slice_duration}s (streamid={key})",
            artist=artist, track=track, dry_run=False, meta=meta,
        )

    def _now_playing(
        self, artist: str, track: str, event: ScrobbleEvent,
        *, dry_run: bool, now: float, meta: dict,
    ) -> Result:
        if dry_run:
            return Result(
                WOULD_NOW_PLAYING, "dry run; no Last.fm call made",
                artist=artist, track=track, dry_run=True, meta=meta,
            )
        self._require_client()
        # Duplicate suppression: the same track reported again within
        # NOW_PLAYING_DEDUPE_SEC (double-fired beat, or a second client)
        # does not need another Last.fm call — updateNowPlaying is
        # idempotent, and the badge already shows this track.
        key = event.video_id or f"{artist}|{track}"
        with self._np_lock:
            if (
                self._last_now_playing is not None
                and self._last_now_playing[0] == key
                and now - self._last_now_playing[1] < NOW_PLAYING_DEDUPE_SEC
            ):
                return Result(
                    NOW_PLAYING, "already active (duplicate suppressed)",
                    artist=artist, track=track, dry_run=False, meta=meta,
                )
            self._last_now_playing = (key, now)
        self.lastfm.update_now_playing(  # type: ignore[union-attr]
            artist, track, duration=event.duration_sec
        )
        return Result(
            NOW_PLAYING, "ok", artist=artist, track=track, dry_run=False, meta=meta
        )

    def _ended(
        self, event: ScrobbleEvent, *, dry_run: bool, now: float, meta: dict
    ) -> Result:
        if dry_run:
            return Result(
                WOULD_CLEAR_NOW_PLAYING, "dry run; no Last.fm call made",
                dry_run=True, meta=meta,
            )
        self._require_client()
        self.lastfm.remove_now_playing()  # type: ignore[union-attr]
        return Result(
            NOW_PLAYING_CLEARED, "ok", dry_run=False, meta=meta
        )

    def _require_client(self) -> None:
        if self.lastfm is None:
            raise LastFMError(
                "no Last.fm API credentials configured. Set [lastfm] api_key "
                "(and session_key) in your config, or use --dry-run."
            )
