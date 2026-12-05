"""Configuration loading for ytlms.

Precedence (highest wins):
  1. Environment variables: YTLMS_API_KEY, YTLMS_SESSION_KEY, YTLMS_CONFIG
  2. Config file: $YTLMS_CONFIG, then ./scrobble.toml,
     then ~/.config/ytlms/scrobble.toml
  3. Built-in defaults (see DEFAULTS)

The config file is deliberately small and TOML-based so it can double as
the schema for a future "YouTube scrobble settings page" in an official
client: everything a user might want to tune lives here.
"""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

DEFAULTS: dict = {
    "lastfm": {"api_key": "", "session_key": "", "shared_secret": ""},
    "policy": {
        # What to do with borderline (low-signal) events: "scrobble" or "skip".
        "default": "scrobble",
        # Skip the event if we cannot resolve artist+track with confidence.
        "require_confident_parse": True,
        # Ignore clips shorter than this (only when duration is known).
        "min_duration_sec": 30,
        # Longer than this -> treat as a mix/radio and slice per Last.fm rules.
        "max_track_duration_sec": 1800,
        # Slice length for radio scrobbling (Last.fm recommends 5 minutes).
        "radio_slice_sec": 300,
        # A long video is ONE track: scrobble it once, like any other track.
        # Set true only for genuine radio/stream semantics (5-minute slices).
        "radio_slice_long_form": False,
        # Do not re-scrobble the same artist+track within this window.
        "dedupe_window_sec": 90,
        # Live scrobbling: a beat may scrobble once the track has played for
        # at least clamp(live_fraction * duration, live_min_played_sec,
        # live_max_wait_sec). 30 s is Last.fm's hard floor (shorter tracks are
        # rejected); the cap keeps long tracks live within a few minutes.
        "live_min_played_sec": 30,
        "live_fraction": 0.25,
        "live_max_wait_sec": 240,
    },
    "google": {
        # Path to the OAuth client JSON (default: ~/.config/ytlms/client_secret_*.json).
        "credentials_json": "",
        "scope": "https://www.googleapis.com/auth/youtube.readonly",
        # Re-fetch video metadata from the YouTube API after this long.
        "meta_cache_ttl_sec": 86400,
    },
    "extract": {
        # Artist/track extraction backend:
        #   rules  -- deterministic parser, zero dependencies (default)
        #   hybrid -- rules first; local model adjudicates the rest (recommended)
        #   model  -- local text model first
        # "hybrid"/"model" need the optional extra:  uv pip install -e .[model]
        # The model is a Q4_K_M GGUF run through llama.cpp (~400 MiB),
        # grammar-constrained to {"artist","track"} JSON.
        "backend": "rules",
        "model": "unsloth/Qwen3-0.6B-GGUF:Q4_K_M",
        "max_tokens": 64,
    },
    "blacklist": {
        "video_ids": [],
        "channels": [],
        "title_regex": [],
    },
    "whitelist": {
        # Channels whose videos should always scrobble (artist = channel).
        "channels": [],
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def candidate_paths() -> list[Path]:
    paths: list[Path] = []
    env = os.environ.get("YTLMS_CONFIG")
    if env:
        paths.append(Path(env).expanduser())
    paths.append(Path("scrobble.toml"))
    paths.append(Path.home() / ".config" / "ytlms" / "scrobble.toml")
    return paths


def find_config_file() -> Path | None:
    for path in candidate_paths():
        if path.is_file():
            return path
    return None


def _channel_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


@dataclass
class Config:
    # lastfm credentials
    api_key: str = ""
    session_key: str = ""
    shared_secret: str = ""

    # policy
    default: str = "scrobble"
    require_confident_parse: bool = True
    min_duration_sec: int = 30
    max_track_duration_sec: int = 1800
    radio_slice_sec: int = 300
    radio_slice_long_form: bool = False
    dedupe_window_sec: int = 90
    # Live scrobbling threshold (see DEFAULTS for the clamp rule).
    live_min_played_sec: int = 30
    live_fraction: float = 0.25
    live_max_wait_sec: int = 240

    # artist/track extraction
    extract_backend: str = "rules"
    extract_model: str = "unsloth/Qwen3-0.6B-GGUF:Q4_K_M"
    extract_max_tokens: int = 64

    # google oauth
    google_credentials_json: str = ""
    google_scope: str = "https://www.googleapis.com/auth/youtube.readonly"
    meta_cache_ttl_sec: int = 86400

    # blacklists
    blacklist_video_ids: frozenset[str] = frozenset()
    blacklist_channels: frozenset[str] = frozenset()
    blacklist_title_patterns: tuple[re.Pattern, ...] = ()

    # whitelists
    whitelist_channels: frozenset[str] = frozenset()

    # where the file was loaded from (None = defaults/env only)
    source: str | None = None

    @classmethod
    def load(cls, path: str | Path | None = None) -> "Config":
        file = Path(path).expanduser() if path else find_config_file()
        data: dict = {}
        source: str | None = None
        if file is not None and file.is_file():
            with file.open("rb") as fh:
                data = tomllib.load(fh)
            source = str(file)
        elif path is not None:
            raise FileNotFoundError(f"config file not found: {file}")

        merged = _deep_merge(DEFAULTS, data)
        lastfm = merged["lastfm"]
        google = merged.get("google", {})
        policy = merged["policy"]
        blacklist = merged["blacklist"]
        whitelist = merged["whitelist"]
        extract = merged.get("extract", {})

        def _cred(env: str, file_key: str) -> str:
            # LASTFM_* aliases are accepted alongside YTLMS_*.
            for var in (env, "LASTFM_" + env.removeprefix("YTLMS_")):
                value = os.environ.get(var, "").strip()
                if value:
                    return value
            return str(lastfm.get(file_key, "")).strip()

        api_key = _cred("YTLMS_API_KEY", "api_key")
        session_key = _cred("YTLMS_SESSION_KEY", "session_key")
        shared_secret = _cred("YTLMS_SHARED_SECRET", "shared_secret")
        if not session_key:
            # `ytlms auth lastfm` stores the session key here (mode 0600).
            session_file = Path.home() / ".config" / "ytlms" / "lastfm-session.json"
            if session_file.is_file():
                try:
                    import json

                    session_key = str(
                        json.loads(session_file.read_text()).get("session_key", "")
                    ).strip()
                except (OSError, ValueError):
                    pass

        def _keyset(names: list) -> frozenset[str]:
            return frozenset(_channel_key(str(n)) for n in names if str(n).strip())

        patterns: list[re.Pattern] = []
        for raw in blacklist.get("title_regex", []):
            try:
                patterns.append(re.compile(str(raw), re.IGNORECASE))
            except re.error as exc:
                raise ValueError(
                    f"invalid blacklist title_regex {raw!r}: {exc}"
                ) from None

        return cls(
            api_key=api_key,
            session_key=session_key,
            shared_secret=shared_secret,
            google_credentials_json=str(google.get("credentials_json", "")).strip(),
            google_scope=str(google.get("scope", "")).strip()
            or "https://www.googleapis.com/auth/youtube.readonly",
            meta_cache_ttl_sec=int(google.get("meta_cache_ttl_sec", 86400)),
            default=str(policy.get("default", "scrobble")).lower(),
            require_confident_parse=bool(
                policy.get("require_confident_parse", True)
            ),
            min_duration_sec=int(policy.get("min_duration_sec", 30)),
            max_track_duration_sec=int(policy.get("max_track_duration_sec", 1800)),
            radio_slice_sec=int(policy.get("radio_slice_sec", 300)),
            radio_slice_long_form=bool(policy.get("radio_slice_long_form", False)),
            dedupe_window_sec=int(policy.get("dedupe_window_sec", 90)),
            live_min_played_sec=int(policy.get("live_min_played_sec", 30)),
            live_fraction=float(policy.get("live_fraction", 0.25)),
            live_max_wait_sec=int(policy.get("live_max_wait_sec", 240)),
            extract_backend=str(extract.get("backend", "rules")).strip().lower(),
            extract_model=str(
                extract.get("model", "Qwen2.5-0.5B-Instruct")
            ).strip(),
            extract_max_tokens=int(extract.get("max_tokens", 96)),
            blacklist_video_ids=frozenset(
                str(v) for v in blacklist.get("video_ids", [])
            ),
            blacklist_channels=_keyset(blacklist.get("channels", [])),
            blacklist_title_patterns=tuple(patterns),
            whitelist_channels=_keyset(whitelist.get("channels", [])),
            source=source,
        )

    def is_blacklisted_channel(self, name: str) -> bool:
        return _channel_key(name) in self.blacklist_channels

    def is_whitelisted_channel(self, name: str) -> bool:
        return _channel_key(name) in self.whitelist_channels

    def title_is_blacklisted(self, title: str) -> bool:
        return any(p.search(title) for p in self.blacklist_title_patterns)
