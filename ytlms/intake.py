"""Local intake HTTP server: the endpoint thin clients POST playback events to.

CORS is enabled so browser userscripts (origin: music.youtube.com) can talk
to the loopback server. The server is bound to 127.0.0.1 by default.
"""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from ytlms import __version__
from ytlms.pipeline import Result, ScrobbleEvent, Service
from ytlms.lastfm import LastFMError


def make_handler(service: Service):
    class IntakeHandler(BaseHTTPRequestHandler):
        server_version = f"ytlms/{__version__}"

        # -- helpers ---------------------------------------------------------

        def _send_json(self, status: int, payload: dict) -> None:
            body = json.dumps(payload, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self._cors()
            self.end_headers()
            self.wfile.write(body)

        def _cors(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")

        def log_message(self, fmt: str, *args) -> None:  # keep quiet
            pass

        # -- verbs -------------------------------------------------------------

        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(204)
            self._cors()
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path == "/healthz":
                self._send_json(200, {"ok": True, "service": "ytlms",
                                      "version": __version__})
            elif path in ("/", "/index.json"):
                cfg = service.config
                self._send_json(200, {
                    "service": "ytlms",
                    "version": __version__,
                    "config_source": cfg.source,
                    "lastfm_configured": bool(cfg.api_key),
                    "post_endpoint": "/intake",
                    # Clients fetch this so the service stays the single
                    # authority on scrobble policy.
                    "policy": {
                        "live_min_played_sec": cfg.live_min_played_sec,
                        "live_fraction": cfg.live_fraction,
                        "live_max_wait_sec": cfg.live_max_wait_sec,
                        "max_track_duration_sec": cfg.max_track_duration_sec,
                        "radio_slice_long_form": cfg.radio_slice_long_form,
                    },
                })
            elif path == "/link":
                # What YouTube video did the user scrobble for this artist+track?
                # The last.fm content script (extension/lastfm.js) asks this, then
                # adds the returned URL to the track page using the page's own
                # CSRF token. Reuses the existing scrobble -> video map.
                params = parse_qs(urlparse(self.path).query)
                artist = (params.get("artist") or [""])[0]
                track = (params.get("track") or [""])[0]
                hits = service.store.find_video(artist, track) if artist and track else []
                video_id = hits[0].get("video_id", "") if hits else ""
                if video_id:
                    self._send_json(
                        200,
                        {
                            "yt_url": "https://youtu.be/" + video_id,
                            "video_id": video_id,
                        },
                    )
                else:
                    self._send_json(200, {})
            else:
                self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path != "/intake":
                self._send_json(404, {"error": "not found"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                data = json.loads(raw.decode("utf-8") or "{}")
                if not isinstance(data, dict):
                    raise ValueError("body must be a JSON object")
            except (json.JSONDecodeError, ValueError) as exc:
                self._send_json(400, {"error": f"bad JSON: {exc}"})
                return

            event = ScrobbleEvent(
                title=str(data.get("title", "")),
                channel=str(data.get("channel", "")),
                video_id=str(data.get("video_id", "")),
                duration_sec=_as_int(data.get("duration_sec")),
                played_sec=_as_int(data.get("played_sec")),
                category=str(data.get("category", "")),
                source=str(data.get("source", "ytm_web")),
                url=str(data.get("url", "")),
                event=str(data.get("event", "scrobble")),
            )
            if not (event.title or event.video_id or event.url):
                self._send_json(
                    400, {"error": "provide at least one of: title, video_id, url"}
                )
                return

            dry_run = bool(data.get("dry_run", False))
            try:
                result = service.handle_event(event, dry_run=dry_run)
            except LastFMError as exc:
                self._send_json(502, {"error": str(exc),
                                     "action": "lastfm-error"})
                return
            except Exception as exc:  # noqa: BLE001
                self._send_json(500, {"error": f"{type(exc).__name__}: {exc}"})
                return
            self._send_json(200, result.as_dict())

    return IntakeHandler


def _as_int(value) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def serve(service: Service, host: str = "127.0.0.1", port: int = 8787) -> None:
    server = ThreadingHTTPServer((host, port), make_handler(service))
    print(f"ytlms intake listening on http://{host}:{port}/intake (Ctrl-C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped.")
    finally:
        server.server_close()
