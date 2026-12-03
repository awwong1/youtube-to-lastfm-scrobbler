"""Minimal Last.fm API client (stdlib only, push-based scrobbling).

Implements exactly what this project needs:
  * auth.gettoken / auth.getsession  (for `ytlms auth lastfm`)
  * track.scrobble                   (single scrobble, incl. radio slices)
  * track.updateNowPlaying / track.removeNowPlaying  (live now-playing)

See https://www.last.fm/api/scrobbling
"""
from __future__ import annotations

import hashlib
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
    def __init__(self, api_key: str, session_key: str = "", secret: str = ""):
        if not api_key:
            raise ValueError("a Last.fm api_key is required")
        self.api_key = api_key
        self.session_key = session_key
        self.secret = secret  # API-account shared secret, for api_sig

    @staticmethod
    def sign(params: dict, secret: str) -> str:
        """API method signature per https://www.last.fm/api/authspec (S8).

        Order the call's parameters alphabetically by name, concatenate
        <name><value>, excluding `format` and `callback`; append the
        account secret; MD5.
        """
        ordered = "".join(
            f"{k}{v}"
            for k, v in sorted(params.items())
            if k not in ("format", "callback") and v is not None
        )
        return hashlib.md5((ordered + secret).encode("utf-8")).hexdigest()

    def _call(self, method: str, **params) -> dict:
        payload: dict = {
            k: v for k, v in params.items() if v is not None
        }
        payload["method"] = method
        payload["api_key"] = self.api_key
        payload["format"] = "json"
        if self.session_key:
            payload["sk"] = self.session_key
        if self.secret:
            # Authenticated calls are signed (authspec S7: sk + api_key + api_sig).
            payload["api_sig"] = self.sign(payload, self.secret)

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

        Uses `track.scrobble` (Scrobbling 2.0; the old `audio.scrobble`
        method no longer exists in the API package).

        For radio/long-form content, pass the slice's start `timestamp` and
        its `duration` (Last.fm recommends ~5-minute slices) plus a stable
        `streamid` so slices group into one "radio" entry.
        """
        return self._call(
            "track.scrobble",
            artist=artist,
            track=track,
            timestamp=timestamp,
            duration=duration,
            streamid=streamid,
        )

    def update_now_playing(
        self,
        artist: str,
        track: str,
        duration: int | None = None,
    ) -> dict:
        """Live now-playing indicator on the profile.

        Current API method (the legacy `track.update` is no longer in the
        package — verified error 3; the method moved to
        `track.updateNowPlaying`). Params per the API docs: artist, track
        (required) + album, trackNumber, mbid, duration, albumArtist.
        """
        return self._call(
            "track.updateNowPlaying",
            artist=artist,
            track=track,
            duration=duration,
        )

    def remove_now_playing(self) -> dict:
        """Clear the now-playing indicator (track ends / playback stops)."""
        return self._call("track.removeNowPlaying")

    # -- auth ---------------------------------------------------------------

    def get_token(self) -> str:
        body = self._call("auth.gettoken")
        token = (body.get("token") or {}).get("#text", "") if isinstance(
            body.get("token"), dict
        ) else str(body.get("token", ""))
        if not token:
            raise LastFMError("auth.gettoken returned no token")
        return token

    def get_session(self, token: str) -> str:
        body = self._call("auth.getsession", token=token)
        raw = body.get("session")
        # JSON: {"session": {"name": "user", "key": "<sk>"}} (per the
        # auth.getSession sample response); be tolerant of #text shapes too.
        key = ""
        if isinstance(raw, dict):
            key = str(raw.get("key") or raw.get("#text") or "")
        elif isinstance(raw, str):
            key = raw
        key = key or str(body.get("key") or "")
        if not key:
            raise LastFMError("auth.getsession returned no session key")
        return key

    def authorize_url(self, token: str) -> str:
        query = urllib.parse.urlencode({"api_key": self.api_key, "token": token})
        return f"{AUTHORIZE_URL}?{query}"
