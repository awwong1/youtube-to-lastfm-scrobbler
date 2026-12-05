"""ytlms command-line interface.

Commands:
  init                 write a sample scrobble.toml
  config               print the effective configuration (secrets masked)
  check URL            run the full pipeline without scrobbling
  scrobble URL         run the pipeline and scrobble (--dry-run to preview)
  serve                run the local intake server for thin clients
  auth google          run the desktop OAuth flow (loopback + PKCE)
  auth lastfm          run Last.fm desktop auth (token -> approve -> session key)
  extract TITLE        extract artist/track from a title (rules or local model)
  where ARTIST TRACK   which YouTube video a Last.fm scrobble came from
  version
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from urllib.parse import unquote, urlparse

from ytlms import __version__, google
from ytlms.config import Config
from ytlms.lastfm import LastFM
from ytlms.oembed import extract_video_id
from ytlms.pipeline import ScrobbleEvent, Service
from ytlms.store import Store

SAMPLE_CONFIG = """\
# ytlms configuration -- local only, never commit this file.
# Credentials can also be provided via YTLMS_API_KEY / YTLMS_SESSION_KEY.

[lastfm]
api_key = ""                  # from https://www.last.fm/api/accounts
shared_secret = ""            # the account secret; used to sign calls (api_sig)
# session_key is obtained with `ytlms auth lastfm` and cached at
# ~/.config/ytlms/lastfm-session.json (mode 0600) — or set it here.

[google]
# Leave blank to auto-discover ~/.config/ytlms/client_secret_*.json
# credentials_json = "/path/to/client_secret_....json"
# scope = "https://www.googleapis.com/auth/youtube.readonly"

[policy]
default = "scrobble"              # "scrobble" or "skip" for borderline events
require_confident_parse = true    # skip when artist/track is a low-confidence guess
min_duration_sec = 30             # ignore clips shorter than this (when known)
max_track_duration_sec = 1800     # longer -> treated as a mix, scrobbled in slices
radio_slice_sec = 300             # Last.fm radio rule: 5-minute slices
dedupe_window_sec = 90            # do not re-scrobble the same track within this
# live scrobbling: scrobble once the track has played for at least
# clamp(live_fraction * duration, live_min_played_sec, live_max_wait_sec)
live_min_played_sec = 30          # hard floor (Last.fm rejects tracks under 30 s)
live_fraction = 0.25              # fraction of the track that must have played
live_max_wait_sec = 240           # never wait longer than this for a scrobble

[extract]
backend = "rules"                 # rules | hybrid | model (hybrid recommended)
                                  # hybrid/model: uv pip install -e .[model]
# model = "unsloth/Qwen3-0.6B-GGUF:Q4_K_M"  # or "owner/repo[:QUANT]", or a .gguf path
# max_tokens = 64
# `ytlms extract --download` pre-downloads the model (~400 MiB) to
# ~/.cache/ytlms/models/

[blacklist]
video_ids = []
channels = []
title_regex = []                  # e.g. ["^.*reaction.*", ".*live chat.*"]

[whitelist]
channels = []                     # always scrobble; artist = channel
"""


def _print_result(result) -> int:
    print(json.dumps(result.as_dict(), indent=2))
    return 0


def _make_service(config: Config, db_path: str | None = None) -> Service:
    db = (
        Path(db_path).expanduser()
        if db_path
        else Path.home() / ".local" / "share" / "ytlms" / "ytlms.db"
    )
    db.parent.mkdir(parents=True, exist_ok=True)
    store = Store(str(db))
    lastfm = None
    if config.api_key:
        lastfm = LastFM(
            config.api_key, config.session_key, secret=config.shared_secret
        )
    return Service(config, store, lastfm)


def cmd_init(args) -> int:
    path = Path(args.path).expanduser()
    if path.exists() and not args.force:
        print(f"refusing to overwrite existing {path} (use --force)")
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SAMPLE_CONFIG)
    print(f"wrote sample config to {path}")
    return 0


def cmd_config(args) -> int:
    cfg = Config.load(args.path)
    print(json.dumps({
        "source": cfg.source or "(defaults)",
        "lastfm": {"api_key": _mask(cfg.api_key),
                   "session_key": _mask(cfg.session_key),
                   "shared_secret": _mask(cfg.shared_secret)},
        "google": {"credentials_json": cfg.google_credentials_json or "(auto-discover)",
                   "scope": cfg.google_scope},
        "policy": {
            "default": cfg.default,
            "require_confident_parse": cfg.require_confident_parse,
            "min_duration_sec": cfg.min_duration_sec,
            "max_track_duration_sec": cfg.max_track_duration_sec,
            "radio_slice_sec": cfg.radio_slice_sec,
            "radio_slice_long_form": cfg.radio_slice_long_form,
            "dedupe_window_sec": cfg.dedupe_window_sec,
            "live_min_played_sec": cfg.live_min_played_sec,
            "live_fraction": cfg.live_fraction,
            "live_max_wait_sec": cfg.live_max_wait_sec,
        },
        "extract": {
            "backend": cfg.extract_backend,
            "model": cfg.extract_model,
            "max_tokens": cfg.extract_max_tokens,
        },
        "blacklist": {
            "video_ids": sorted(cfg.blacklist_video_ids),
            "channels": sorted(cfg.blacklist_channels),
            "title_regex_patterns": len(cfg.blacklist_title_patterns),
        },
        "whitelist": {"channels": len(cfg.whitelist_channels)},
    }, indent=2))
    return 0


def _mask(secret: str) -> str:
    if not secret:
        return ""
    if len(secret) <= 8:
        return "****"
    return f"{secret[:4]}…{secret[-4:]}"


def cmd_extract(args) -> int:
    from ytlms.extract import get_extractor

    cfg = Config.load(None)
    if args.download:
        ext = get_extractor(cfg, backend="model")
        print(f"downloading/loading {cfg.extract_model} (local cache)…")
        ext.warmup()
        print("model ready (cached locally).")
        return 0
    if not args.title:
        print("error: provide a title to extract (or --download)", file=sys.stderr)
        return 2
    ext = get_extractor(cfg, backend=args.backend)
    parsed = ext.extract(args.title, args.channel or "")
    print(json.dumps({
        "backend": ext.name,
        "artist": parsed.artist,
        "track": parsed.track,
        "confidence": parsed.confidence,
        "method": parsed.method,
    }, indent=2, ensure_ascii=False))
    return 0


def cmd_check(args) -> int:
    return _run_event(args.url, dry_run=True)


def cmd_scrobble(args) -> int:
    return _run_event(args.url, dry_run=args.dry_run)


def _run_event(url: str, *, dry_run: bool) -> int:
    cfg = Config.load(None)
    service = _make_service(cfg)
    event = ScrobbleEvent(
        url=url,
        video_id=extract_video_id(url) or "",
        source="manual",
    )
    result = service.handle_event(event, dry_run=dry_run)
    return _print_result(result)


def _lastfm_track_parts(url: str) -> tuple[str, str] | None:
    """Parse a Last.fm track URL into (artist, track).

    Handles ``https://last.fm/music/{artist}/_/{track}`` (album unknown,
    the ``_`` placeholder) and ``https://last.fm/music/{artist}/{track}``;
    each segment is %-decoded and ``+`` becomes a space (Last.fm encodes
    spaces as ``+`` in track URLs).
    """
    p = urlparse(url)
    host = p.netloc.lower().removeprefix("www.").removeprefix("m.")
    if host != "last.fm":
        return None
    segs = [s for s in p.path.split("/") if s]
    if len(segs) < 2 or segs[0] != "music":
        return None
    segs = segs[1:]

    def decode(seg: str) -> str:
        return unquote(seg).replace("+", " ")

    artist = decode(segs[0])
    if len(segs) >= 3:  # artist / album / track
        track = decode(segs[2])
    elif len(segs) == 2:  # artist / track
        track = decode(segs[1])
    else:
        return None
    return artist, track


def cmd_where(args) -> int:
    """The scrobble → video map, looked up from the local store.

    ``track.scrobble`` has no field for a source URL, so the mapping lives
    here — every scrobble stores the YouTube video ID it came from.
    """
    artist = args.artist_or_url
    track = args.track or ""
    if artist.lower().startswith(("http://", "https://")):
        parts = _lastfm_track_parts(artist)
        if parts is None:
            print(
                "error: not a Last.fm track URL (expected "
                "https://last.fm/music/{artist}/_/{track})",
                file=sys.stderr,
            )
            return 2
        artist, track = parts
    if not (artist and track):
        print(
            "usage: ytlms where ARTIST TRACK   or   ytlms where LASTFM_TRACK_URL",
            file=sys.stderr,
        )
        return 2
    db = Path.home() / ".local" / "share" / "ytlms" / "ytlms.db"
    if not db.exists():
        print(f"no local ytlms database at {db} — nothing scrobbled yet",
              file=sys.stderr)
        return 1
    store = Store(str(db))
    rows = store.find_video(artist, track, limit=args.limit)
    if not rows:
        print(f"no scrobbles found for {artist!r} — {track!r}")
        return 1
    for r in rows:
        print(
            f"https://www.youtube.com/watch?v={r['video_id']}   "
            f"({r['artist']} — {r['track']})"
        )
    return 0


def cmd_serve(args) -> int:
    from ytlms.intake import serve

    cfg = Config.load(None)
    service = _make_service(cfg)
    serve(service, host=args.host, port=args.port)
    return 0


def cmd_auth_lastfm(args) -> int:
    cfg = Config.load(None)
    if not (cfg.api_key and cfg.shared_secret):
        print(
            "error: Last.fm auth needs both api_key and shared_secret.\n"
            "Set [lastfm] api_key + shared_secret in scrobble.toml, or the\n"
            "LASTFM_API_KEY / LASTFM_SHARED_SECRET environment variables.",
            file=sys.stderr,
        )
        return 2
    client = LastFM(cfg.api_key, secret=cfg.shared_secret)

    token = client.get_token()
    url = client.authorize_url(token)
    print(f"request token: {token[:6]}…  (valid 60 min, single use)")
    print(f"\nopen this URL and approve the app (as your Last.fm user):\n\n  {url}\n")
    if not args.no_browser:
        import webbrowser

        webbrowser.open(url)

    input("press Enter after you have approved in the browser…")
    session_key = client.get_session(token)

    path = Path.home() / ".config" / "ytlms" / "lastfm-session.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    import json
    import time

    path.write_text(json.dumps({
        "session_key": session_key,
        "obtained_at": int(time.time()),
    }, indent=2) + "\n")
    path.chmod(0o600)
    print(f"session key cached at {path} (mode 0600)")
    return 0


def cmd_auth_google(args) -> int:
    client = google.load_client(google.find_client_file(None))
    print(f"client: {client.client_id}  (type: {client.client_type})")
    if client.client_type == "web":
        print()
        print("WARNING: this is a 'Web application' OAuth client.")
        print("The loopback flow is documented for 'Desktop app' clients. A web")
        print("client needs the exact callback URI pre-registered in the Cloud")
        print("Console, or Google will return redirect_uri_mismatch.")
        print("Recommended: create a Desktop app client (same project) and point")
        print("ytlms at that JSON. Or pin the port with --port and register")
        print(f"http://127.0.0.1:{args.port or '(chosen)'} for this client.\n")
    tokens = google.run_loopback_auth(
        client,
        scope="https://www.googleapis.com/auth/youtube.readonly",
        port=args.port,
        no_browser=args.no_browser,
        timeout_sec=args.timeout,
    )
    path = google.save_token(tokens)
    print(f"authorized. refresh token cached at {path} (mode 0600)")
    if tokens.get("scope") != "https://www.googleapis.com/auth/youtube.readonly":
        print(f"note: granted scope: {tokens.get('scope')}")
    return 0


def cmd_version(args) -> int:
    print(f"ytlms {__version__}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ytlms",
        description="Reference YouTube -> Last.fm scrobbler.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="write a sample scrobble.toml")
    p.add_argument("--path", default="scrobble.toml")
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("config", help="print effective configuration")
    p.add_argument("--path", default=None)
    p.set_defaults(fn=cmd_config)

    p = sub.add_parser("check", help="run the pipeline without scrobbling")
    p.add_argument("url")
    p.set_defaults(fn=cmd_check)

    p = sub.add_parser("scrobble", help="run the pipeline and scrobble")
    p.add_argument("url")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_scrobble)

    p = sub.add_parser(
        "where",
        help="which YouTube video did a Last.fm scrobble come from?",
    )
    p.add_argument("artist_or_url", help="artist name, or a Last.fm track URL")
    p.add_argument("track", nargs="?", default=None, help="track name")
    p.add_argument("--limit", type=int, default=5)
    p.set_defaults(fn=cmd_where)

    p = sub.add_parser("serve", help="run the local intake server")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8787)
    p.set_defaults(fn=cmd_serve)

    p = sub.add_parser("auth", help="authorization flows")
    auth_sub = p.add_subparsers(dest="auth_command", required=True)
    l = auth_sub.add_parser(
        "lastfm",
        help="desktop auth: request token -> approve in browser -> session key",
    )
    l.add_argument("--no-browser", action="store_true")
    l.set_defaults(fn=cmd_auth_lastfm)

    g = auth_sub.add_parser(
        "google",
        help="desktop OAuth flow (loopback + PKCE); needs a Desktop app client",
    )
    g.add_argument(
        "--port",
        type=int,
        default=0,
        help="pin the loopback callback port (0 = OS-chosen free port, recommended)",
    )
    g.add_argument("--no-browser", action="store_true")
    g.add_argument("--timeout", type=float, default=300)
    g.set_defaults(fn=cmd_auth_google)

    p = sub.add_parser(
        "extract",
        help="extract artist/track from a title (rules or local model)",
    )
    p.add_argument("title", nargs="?", default=None)
    p.add_argument("--channel", default=None, help="channel name, as a hint")
    p.add_argument(
        "--backend",
        choices=["rules", "hybrid", "model"],
        default=None,
        help="override extract.backend for this call",
    )
    p.add_argument(
        "--download",
        action="store_true",
        help="pre-download/load the model and exit",
    )
    p.set_defaults(fn=cmd_extract)

    p = sub.add_parser("version", help="print version")
    p.set_defaults(fn=cmd_version)

    args = parser.parse_args(argv)
    try:
        return int(args.fn(args) or 0)
    except google.GoogleAuthError as exc:
        print(f"google auth error: {exc}", file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - top-level CLI boundary
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
