"""ytlms command-line interface.

Commands:
  init                 write a sample scrobble.toml
  config               print the effective configuration (secrets masked)
  check URL            run the full pipeline without scrobbling
  scrobble URL         run the pipeline and scrobble (--dry-run to preview)
  serve                run the local intake server for thin clients
  auth google          run the desktop OAuth flow (loopback + PKCE)
  version
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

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
api_key = ""
session_key = ""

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
        lastfm = LastFM(config.api_key, config.session_key)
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
                   "session_key": _mask(cfg.session_key)},
        "google": {"credentials_json": cfg.google_credentials_json or "(auto-discover)",
                   "scope": cfg.google_scope},
        "policy": {
            "default": cfg.default,
            "require_confident_parse": cfg.require_confident_parse,
            "min_duration_sec": cfg.min_duration_sec,
            "max_track_duration_sec": cfg.max_track_duration_sec,
            "radio_slice_sec": cfg.radio_slice_sec,
            "dedupe_window_sec": cfg.dedupe_window_sec,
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


def cmd_serve(args) -> int:
    from ytlms.intake import serve

    cfg = Config.load(None)
    service = _make_service(cfg)
    serve(service, host=args.host, port=args.port)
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

    p = sub.add_parser("serve", help="run the local intake server")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8787)
    p.set_defaults(fn=cmd_serve)

    p = sub.add_parser("auth", help="authorization flows")
    auth_sub = p.add_subparsers(dest="auth_command", required=True)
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
