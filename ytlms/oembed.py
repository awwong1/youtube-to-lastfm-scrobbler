"""Keyless YouTube metadata via oEmbed (fallback when Google API is unavailable).

oEmbed gives us the title and channel name for any public video without any
API key or OAuth. It does not include duration, so the track-vs-radio
decision falls back to policy defaults in that case. This keeps the project
usable for people who do not want to set up Google credentials at all.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = "ytlms/0.1 (reference implementation)"
_OEMBED_URL = "https://www.youtube.com/oembed"

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def extract_video_id(url_or_id: str) -> str | None:
    """Accept a raw 11-char ID or any common YouTube URL shape."""
    value = (url_or_id or "").strip()
    if _VIDEO_ID_RE.match(value):
        return value
    if " " in value:
        return None
    parsed = urllib.parse.urlparse(value if "//" in value else f"https://{value}")
    host = parsed.netloc.lower().removeprefix("www.").removeprefix("music.")
    if host not in ("youtube.com", "youtu.be"):
        return None
    if host == "youtu.be":
        candidate = parsed.path.lstrip("/").split("/")[0]
    else:
        candidate = (parsed.query.split("&")[0] or "").removeprefix("v=")
        if parsed.path.startswith("/embed/"):
            candidate = parsed.path.split("/")[2]
        elif parsed.path.startswith("/shorts/"):
            candidate = parsed.path.split("/")[2]
        elif parsed.path.startswith("/v/"):
            candidate = parsed.path.split("/")[2]
    return candidate if _VIDEO_ID_RE.match(candidate or "") else None


def fetch_oembed(video_id: str) -> dict:
    """Fetch {title, channel} for a public video without credentials."""
    params = urllib.parse.urlencode(
        {"format": "json", "url": f"https://www.youtube.com/watch?v={video_id}"}
    )
    request = urllib.request.Request(
        f"{_OEMBED_URL}?{params}", headers={"User-Agent": USER_AGENT}
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            body = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError) as exc:
        raise RuntimeError(f"oEmbed lookup failed: {exc}") from None
    return {
        "video_id": video_id,
        "title": body.get("title", ""),
        "channel": body.get("author_name", ""),
        "duration_sec": None,
        "category_id": "",
    }
