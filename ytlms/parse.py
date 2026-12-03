"""Parse a YouTube video title into (artist, track) with a confidence score.

YouTube video titles are the only reliable metadata we get from a web client
without a YouTube Data API key, so this module is the workhorse. The goal is
*precision over recall*: when we are unsure, we report low confidence and let
the pipeline skip the event (configurable) rather than scrobble garbage.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

CONFIDENCE_HIGH = "high"
CONFIDENCE_MEDIUM = "medium"
CONFIDENCE_LOW = "low"

# Trailing qualifiers that carry no musical meaning and can be dropped.
# Applied repeatedly, right to left, until nothing matches.
_TRAILING_TAGS: tuple[re.Pattern, ...] = (
    re.compile(r"[\(\[{]\s*(?:official\s+)?(?:music|audio|visualizer)?\s*video\s*[\)\]}]$", re.I),
    re.compile(r"[\(\[{]\s*official\s+(?:music\s+)?(?:lyric\s+video|audio|video|lyrics?)\s*[\)\]}]$", re.I),
    re.compile(
        r"[\(\[{]\s*(?:lyric\s+video|lyrics?|audio|visualizer|surround|5\.1"
        r"|(?:4k|hd)\s+remaster(?:ed)?|remaster(?:ed)?|remix(?:ed)?|(?:4k|hd))"
        r"\s*[\)\]}]$",
        re.I,
    ),
    re.compile(r"\s*[-–—|]\s*(?:official\s+)?(?:music|audio|video|lyrics?|4k|hd|visualizer)\s*$", re.I),
    # Any bracketed qualifier that *starts* with "official" is a production
    # tag, not part of the track name: (Official Visualizer), (Official
    # Live), [Official Video], (official hd), (Official 4K Remastered),
    # (Official). Version qualifiers like (Acoustic) or [Explicit] are kept
    # -- they are part of the track's identity on Last.fm.
    re.compile(r"[\(\[\{]\s*official(?:[\s\-–—:.][a-z0-9]+){0,3}\s*[\)\]\}]$", re.I),
)

# Separators that split "Artist - Title". Order matters (common first).
_SPLIT_SEPARATORS: tuple[str, ...] = (" - ", " – ", " — ", " | ")

_MAX_ARTIST_LEN = 80


@dataclass(frozen=True)
class Parsed:
    artist: str
    track: str
    confidence: str  # CONFIDENCE_HIGH | CONFIDENCE_MEDIUM | CONFIDENCE_LOW
    method: str  # human-readable explanation of how we got here

    @property
    def confident(self) -> bool:
        return self.confidence in (CONFIDENCE_HIGH, CONFIDENCE_MEDIUM)


def clean_title(raw: str) -> str:
    """Strip decorative suffixes and normalize whitespace."""
    title = re.sub(r"\s+", " ", raw or "").strip()
    for _ in range(5):
        changed = False
        for pattern in _TRAILING_TAGS:
            new = pattern.sub("", title).rstrip(" -–—|").strip()
            if new != title and new:
                title, changed = new, True
        if not changed:
            break
    return title


def _channel_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def parse_title(raw_title: str, channel: str | None = None) -> Parsed:
    """Resolve (artist, track) from a video title, using the channel as a hint.

    Confidence rules:
      high   -- title splits on "Artist - Title" and the artist part matches
                the channel name (the two independent sources agree).
      medium -- title splits cleanly on a separator, or the channel name is
                used as the artist with the title as the track.
      low    -- no separator and no channel; we only have the raw title.
    """
    title = clean_title(raw_title)
    channel = (channel or "").strip()

    for separator in _SPLIT_SEPARATORS:
        if separator not in title:
            continue
        left, right = title.split(separator, 1)
        left = left.strip(" -–—|").strip()
        right = right.strip(" -–—|").strip()
        if not left or len(right) < 2 or len(left) > _MAX_ARTIST_LEN:
            continue
        if channel and _channel_key(left) == _channel_key(channel):
            return Parsed(left, right, CONFIDENCE_HIGH, "split + channel match")
        return Parsed(left, right, CONFIDENCE_MEDIUM, f"split on {separator!r}")

    if channel:
        if not title:
            return Parsed(channel, "", CONFIDENCE_MEDIUM, "channel only")
        return Parsed(channel, title, CONFIDENCE_MEDIUM, "channel as artist")

    if title:
        return Parsed("", title, CONFIDENCE_LOW, "title only, no channel")
    return Parsed("", (raw_title or "").strip(), CONFIDENCE_LOW, "empty")
