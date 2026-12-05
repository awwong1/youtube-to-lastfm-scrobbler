"""Decide whether a playback event should be scrobbled at all.

This is the part of the proposal that is genuinely hard and that Last.fm
would have to own centrally: YouTube is not a music service, so every event
needs a music/non-music judgment, a duration sanity check, and a
track-vs-radio decision.

The classifier is intentionally transparent: it is a weighted signal score
with a human-readable reason, not a black box. A learned model could replace
`score_event` later without changing the surrounding pipeline.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

ACTION_SCROBBLE = "scrobble"
ACTION_RADIO = "radio"  # scrobble in slices (long mixes, radio, "best of")
ACTION_SKIP = "skip"

# Signals that the content is music.
_MUSIC_MARKERS: tuple[re.Pattern, ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"official\s+(music\s+)?video",
        r"official\s+audio",
        r"lyric\s*video",
        r"\bvisualizer\b",
        r"\b(cover|remix|remastered|acoustic|instrumental)\b",
        r"\blive\s+(at|from|version)\b",
        r"\bradio\s*(mix|show)\b",
        r"\bplaylist\b",
        r"\btop\s+\d+\b",
        r"\b\d{4}s?\s+(hits|anthems|songs)\b",
    )
)

# Signals that the content is not scrobbleable music.
_NONMUSIC_MARKERS: tuple[re.Pattern, ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\breaction(s)?\b",
        r"\bvlog\b",
        r"\bgameplay\b",
        r"\btutorial\b",
        r"\bhow\s+to\b",
        r"\bpodcast\b",
        r"\bfull\s+movie\b",
        r"\bdocumentary\b",
        r"\bexplained\b",
        r"\banalysis\b",
        r"\bwatch\s+this\b",
        r"\bcompilation\s+of\s+(fail|top|funny)\b",
    )
)


@dataclass(frozen=True)
class Verdict:
    action: str  # ACTION_SCROBBLE | ACTION_RADIO | ACTION_SKIP
    reason: str
    score: int

    def __str__(self) -> str:  # pragma: no cover - debug helper
        return f"{self.action} (score={self.score}): {self.reason}"


def score_event(
    *,
    title: str,
    channel: str = "",
    source: str = "manual",
    category: str = "",
    duration_sec: int | None = None,
    is_whitelisted: bool = False,
    max_track_duration_sec: int = 1800,
    min_duration_sec: int = 30,
    radio_slice_long_form: bool = False,
) -> Verdict:
    """Score a single event. High score -> scrobble, low -> skip.

    Thresholds: score >= 2 means scrobble, score <= -1 means skip, and the
    band in between (-1 < score < 2, i.e. 0..1) is "borderline" and resolved
    by the configured policy default.
    """
    score = 0
    notes: list[str] = []

    # Context signals: where is the user listening?
    if source == "ytm":
        score += 2
        notes.append("source=YouTube Music (+2)")
    elif source in ("youtube", "yt_web", "youtube_web"):
        notes.append("source=YouTube web (0)")
    if (category or "").lower() in ("music", "youtube music"):
        score += 2
        notes.append("category=Music (+2)")

    if is_whitelisted:
        score += 5
        notes.append("whitelisted channel (+5)")

    # Content signals from the title.
    music_hits = [m.pattern for m in _MUSIC_MARKERS if m.search(title)]
    if music_hits:
        score += 1
        notes.append(f"music marker ({music_hits[0][:40]}...) (+1)")
    nonmusic_hits = [m.pattern for m in _NONMUSIC_MARKERS if m.search(title)]
    if nonmusic_hits:
        score -= 3
        notes.append(f"non-music marker ({nonmusic_hits[0][:40]}...) (-3)")

    # Duration sanity.
    if duration_sec is not None:
        if duration_sec < min_duration_sec:
            score -= 2
            notes.append(f"very short clip {duration_sec}s (-2)")
        elif duration_sec > max_track_duration_sec:
            if radio_slice_long_form:
                # Radio semantics: slice long-form per Last.fm rules.
                return Verdict(ACTION_RADIO, "long-form mix/radio "
                               f"({duration_sec}s > {max_track_duration_sec}s)", score)
            # A long YouTube video is still ONE track: scrobble it once.
            score += 1
            notes.append(f"long-form video as a single track ({duration_sec}s) (+1)")
        else:
            score += 1
            notes.append(f"track-like duration {duration_sec}s (+1)")

    if score >= 2:
        return Verdict(ACTION_SCROBBLE, "; ".join(notes) or "borderline+default", score)
    if score <= -1:
        return Verdict(ACTION_SKIP, "; ".join(notes), score)
    return Verdict(ACTION_SKIP, "; ".join(notes) + " [borderline]", score)


def resolve_borderline(verdict: Verdict, policy_default: str) -> str:
    """Apply the user's default for the borderline band (score 0..1)."""
    if "borderline" in verdict.reason and verdict.action == ACTION_SKIP:
        return ACTION_SCROBBLE if policy_default == "scrobble" else ACTION_SKIP
    return verdict.action
