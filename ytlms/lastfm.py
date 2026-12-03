"""Minimal Last.fm API client (stdlib only, push-based scrobbling).

Implements exactly what this project needs:
  * auth.gettoken / auth.getsession  (for `ytlms auth`)
  * track.update                     (optional now-playing, unused by default)
  * audio.scrobble                   (single scrobble, incl. radio slices)

See https://www.last.fm/api/scrobbling
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

API_BASE = "https://ws.audioscrobbler.com/2.0/"
AUTHORIZE_URL = "https://www.last.fm/api/auth/"
USER_AGENT = "ytlms/0.1 (reference implementation)"


class LastFMError(RuntimeError):
    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


class LastFM:
    def __init__(self, api_key: str, session_key: str = ""):
        if not api_key:
            raise ValueError("a Last.fm api_key is required")
        self.api_key = api_key
        self.session_key = session_key

    def _call(self, method: str, **params) -> dict:
        payload: dict = {
            k: v for k, v in params.items() if v is not None
        }
        payload["method"] = method
        payload["api_key"] = self.api_key
        payload["format"] = "json"
        if self.session_key:
            payload["session_key"] = self.session_key

        data = urllib.parse.urlencode(payload).encode("utf-8")
        request = urllib.request.Request(
            API_BASE,
            data=data,
            method="POST",
            headers={"User-Agent": USER_AGENT},
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            raise LastFMError(f"HTTP {exc.code} from Last.fm: {detail}") from None
        except urllib.error.URLError as exc:
            raise LastFMError(f"network error contacting Last.fm: {exc.reason}") from None

        if isinstance(body, dict) and body.get("error"):
            raise LastFMError(
                body.get("message", "unknown Last.fm API error"),
                code=body.get("code"),
            )
        return body if isinstance(body, dict) else {}

    # -- scrobbling ---------------------------------------------------------

    def scrobble(
        self,
        artist: str,
        track: str,
        timestamp: int | None = None,
        duration: int | None = None,
        streamid: str | None = None,
    ) -> dict:
        """Scrobble a single play.

        For radio/long-form content, pass the slice's start `timestamp` and
        its `duration` (Last.fm recommends ~5-minute slices) plus a stable
        `streamid` so slices group into one "radio" entry.
        """
        return self._call(
            "audio.scrobble",
            artist=artist,
            track=track,
            timestamp=timestamp,
            duration=duration,
            streamid=streamid,
        )

    def now_playing(
        self,
        artist: str,
        track: str,
        duration: int | None = None,
        streamid: str | None = None,
    ) -> dict:
        return self._call(
            "track.update",
            artist=artist,
            track=track,
            duration=duration,
            streamid=streamid,
        )

    # -- auth ---------------------------------------------------------------

    def get_token(self) -> str:
        body = self._call("auth.gettoken")
        token = body.get("token", "")
        if not token:
            raise LastFMError("auth.gettoken returned no token")
        return token

    def get_session(self, token: str) -> str:
        body = self._call("auth.getsession", token=token)
        key = body.get("key", "")
        if not key:
            raise LastFMError("auth.getsession returned no session key")
        return key

    def authorize_url(self, token: str) -> str:
        query = urllib.parse.urlencode({"api_key": self.api_key, "token": token})
        return f"{AUTHORIZE_URL}?{query}"
