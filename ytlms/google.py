"""Google OAuth 2.0 (desktop loopback flow with PKCE) + YouTube Data API v3.

Why OAuth and not a plain API key: reading *public* video metadata works
either way, but the long-term target state is a per-user Google identity,
which keeps the door open to user-specific context (playlists, library) and
matches how an official client would work.

Security model:
  * The OAuth client JSON lives OUTSIDE the repository, in
    ~/.config/ytlms/ (or $GOOGLE_CLIENT_SECRET_JSON), mode 0600.
  * The token cache (refresh token + access token) is written to
    ~/.config/ytlms/google-token.json, mode 0600.
  * Only the read-only scope is ever requested: youtube.readonly.
  * Loopback redirect (http://127.0.0.1:<port>/oauth2callback) is exempt
    from registration per RFC 8252, so no redirect URI is needed in the
    Google Cloud console.
  * Secrets are never logged; errors redact them.
"""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass
from pathlib import Path

SCOPE_YOUTUBE_READONLY = "https://www.googleapis.com/auth/youtube.readonly"
YOUTUBE_API = "https://www.googleapis.com/youtube/v3"
USER_AGENT = "ytlms/0.1 (reference implementation)"

CONFIG_DIR = Path(
    os.environ.get("YTLMS_CONFIG_DIR", str(Path.home() / ".config" / "ytlms"))
)
TOKEN_FILE = Path(os.environ.get("YTLMS_GOOGLE_TOKEN", str(CONFIG_DIR / "google-token.json")))

# YouTube Data API category IDs we care about (10 = Music).
CATEGORY_NAMES = {
    "1": "Film & Video",
    "2": "Autos & Vehicles",
    "10": "Music",
    "15": "Travel & Events",
    "17": "Sports",
    "19": "Science & Tech",
    "20": "Gaming",
    "23": "Comedy",
    "24": "Entertainment",
    "25": "News & Politics",
    "26": "Howto & Style",
    "27": "Education",
    "28": "People & Blogs",
    "29": "Pets & Animals",
    "30": "Kids & Family",
    "31": "No Category",
}


class GoogleAuthError(RuntimeError):
    pass


@dataclass(frozen=True)
class ClientCredentials:
    client_id: str
    client_secret: str
    auth_uri: str
    token_uri: str
    client_type: str = "unknown"  # "installed" (Desktop app) | "web" (Web application)


def find_client_file(explicit: str | None = None) -> Path:
    """Locate the OAuth client JSON without ever printing it."""
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    env = os.environ.get("GOOGLE_CLIENT_SECRET_JSON")
    if env:
        candidates.append(env)
    for pattern in ("client_secret_*.json", "google-client*.json"):
        candidates.extend(str(p) for p in sorted(CONFIG_DIR.glob(pattern)))

    for candidate in candidates:
        path = Path(candidate).expanduser()
        if path.is_file():
            return path
    raise GoogleAuthError(
        "no Google OAuth client JSON found. Set google.credentials_json in your "
        f"config, or place client_secret_*.json in {CONFIG_DIR}"
    )


def load_client(path: str | Path) -> ClientCredentials:
    data = json.loads(Path(path).read_text())
    if "installed" in data:
        section, client_type = data["installed"], "installed"
    elif "web" in data:
        section, client_type = data["web"], "web"
    else:
        section, client_type = data, "unknown"
    client_id = section.get("client_id", "")
    client_secret = section.get("client_secret", "")
    if not client_id or not client_secret:
        raise GoogleAuthError(f"client JSON at {path} is missing client_id/client_secret")
    return ClientCredentials(
        client_id=client_id,
        client_secret=client_secret,
        auth_uri=section.get("auth_uri", "https://accounts.google.com/o/oauth2/auth"),
        token_uri=section.get("token_uri", "https://oauth2.googleapis.com/token"),
        client_type=client_type,
    )


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


# -- desktop loopback flow ---------------------------------------------------


class _CallbackResult:
    def __init__(self) -> None:
        self.code: str | None = None
        self.error: str | None = None
        self.state: str | None = None
        self.done = threading.Event()


class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    result: _CallbackResult  # set by the server below

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path not in ("/", "/oauth2callback"):
            self.send_error(404)
            return
        query = urllib.parse.parse_qs(parsed.query)
        self.result.code = (query.get("code") or [None])[0]
        self.result.state = (query.get("state") or [None])[0]
        self.result.error = (query.get("error") or [None])[0]
        body = (
            b"<html><body style='font-family:sans-serif'>"
            b"<h2>ytlms</h2><p>Authorization complete. You can close this tab.</p>"
            b"</body></html>"
            if self.result.code
            else b"<html><body>Authorization failed. Check the terminal for details.</body></html>"
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.result.done.set()

    def log_message(self, *args) -> None:  # keep the terminal quiet
        pass


def run_loopback_auth(
    client: ClientCredentials,
    scope: str = SCOPE_YOUTUBE_READONLY,
    port: int = 0,
    no_browser: bool = False,
    timeout_sec: float = 300.0,
) -> dict:
    """Run the full desktop OAuth flow and return the token response dict.

    Loopback redirect per Google's desktop-app docs and RFC 8252 §7.3:
      * scheme http, host 127.0.0.1
      * port   the real port we actually bind (default: OS-chosen free port)
      * path   / (root, exactly as in Google's documented example)

    This is the documented flow for a **Desktop app** type OAuth client.
    A Web application client must have this exact URI pre-registered, which
    is why `port` can be pinned here.
    """
    verifier = _b64url(secrets.token_bytes(48))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    state = secrets.token_urlsafe(16)

    # Bind first so the redirect URI uses the real, in-use port.
    result = _CallbackResult()
    handler = type("BoundCallbackHandler", (_CallbackHandler,), {"result": result})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    actual_port = server.server_address[1]
    redirect_uri = f"http://127.0.0.1:{actual_port}"

    params = {
        "response_type": "code",
        "client_id": client.client_id,
        "redirect_uri": redirect_uri,
        "scope": scope,
        "state": state,
        "access_type": "offline",
        "prompt": "consent",  # first run: force a refresh token
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    authorize_url = f"{client.auth_uri}?{urllib.parse.urlencode(params)}"

    if not no_browser:
        webbrowser.open(authorize_url)
    print("Open this URL to authorize ytlms (read-only YouTube scope):")
    print(f"  {authorize_url}\n")
    print(f"  (callback will arrive at {redirect_uri})\n")

    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    if not result.done.wait(timeout=timeout_sec):
        server.server_close()
        raise GoogleAuthError(f"timed out after {timeout_sec:.0f}s waiting for the browser callback")
    server.server_close()

    if result.error:
        raise GoogleAuthError(f"Google returned an error: {result.error}")
    if not result.code:
        raise GoogleAuthError("callback received without an authorization code")
    if result.state != state:
        raise GoogleAuthError("state mismatch in OAuth callback (possible CSRF); aborting")

    return _exchange_code(client, result.code, verifier, redirect_uri)


def _token_request(client: ClientCredentials, fields: dict) -> dict:
    data = urllib.parse.urlencode(fields).encode("ascii")
    request = urllib.request.Request(
        client.token_uri, data=data, method="POST",
        headers={"User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        # Google's error bodies never contain secrets, but redact just in case.
        detail = detail.replace(client.client_secret, "<redacted>")[:300]
        raise GoogleAuthError(f"token endpoint HTTP {exc.code}: {detail}") from None
    except urllib.error.URLError as exc:
        raise GoogleAuthError(f"cannot reach Google token endpoint: {exc.reason}") from None
    if "error" in body:
        raise GoogleAuthError(
            f"token endpoint error: {body.get('error')} {body.get('error_description', '')}"
        )
    return body


def _exchange_code(
    client: ClientCredentials, code: str, verifier: str, redirect_uri: str
) -> dict:
    return _token_request(
        client,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client.client_id,
            "client_secret": client.client_secret,
            "code_verifier": verifier,
        },
    )


def refresh_access_token(client: ClientCredentials, refresh_token: str) -> dict:
    return _token_request(
        client,
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client.client_id,
            "client_secret": client.client_secret,
        },
    )


# -- token cache -------------------------------------------------------------


def save_token(tokens: dict) -> Path:
    payload = {
        "access_token": tokens.get("access_token", ""),
        "refresh_token": tokens.get("refresh_token", ""),
        "expires_at": time.time() + int(tokens.get("expires_in", 3600)),
        "scope": tokens.get("scope", ""),
        "obtained_at": int(time.time()),
    }
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(payload, fh, indent=2)
    os.chmod(TOKEN_FILE, 0o600)
    return TOKEN_FILE


def load_token() -> dict | None:
    if not TOKEN_FILE.is_file():
        return None
    try:
        return json.loads(TOKEN_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return None


def get_access_token(
    credentials_json: str | None = None,
    client: ClientCredentials | None = None,
) -> str:
    """Return a valid access token, refreshing from cache when needed.

    Never raises with secret material in the message.
    """
    cached = load_token()
    if cached and cached.get("access_token") and cached.get("expires_at", 0) > time.time() + 60:
        return cached["access_token"]

    client = client or load_client(find_client_file(credentials_json))
    if cached and cached.get("refresh_token"):
        tokens = refresh_access_token(client, cached["refresh_token"])
        save_token(tokens)
        return tokens["access_token"]
    raise GoogleAuthError("not authorized. Run: ytlms auth google")


# -- YouTube Data API --------------------------------------------------------


def parse_iso8601_duration(value: str) -> int:
    """Parse an ISO 8601 duration like PT4M3S into seconds."""
    import re

    match = re.fullmatch(
        r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?", value or ""
    )
    if not match:
        return 0
    days, hours, minutes, seconds = match.groups()
    return (
        int(days or 0) * 86400
        + int(hours or 0) * 3600
        + int(minutes or 0) * 60
        + float(seconds or 0)
    )


def fetch_video_meta(video_id: str, credentials_json: str | None = None) -> dict:
    """Fetch authoritative metadata for one public video (1 API unit).

    Returns {video_id, title, channel, duration_sec, category_id, category}.
    On any failure raises GoogleAuthError / RuntimeError; callers should fall
    back to oEmbed/DOM data rather than failing the scrobble.
    """
    token = get_access_token(credentials_json)
    url = (
        f"{YOUTUBE_API}/videos?part=snippet,contentDetails"
        f"&id={urllib.parse.quote(video_id)}&maxResults=1"
    )
    request = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT}
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"YouTube API HTTP {exc.code}: {detail}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"cannot reach YouTube API: {exc.reason}") from None

    items = body.get("items") or []
    if not items:
        raise RuntimeError(f"video {video_id} not found (private? removed?)")
    item = items[0]
    snippet = item.get("snippet", {})
    duration_sec = int(parse_iso8601_duration(item.get("contentDetails", {}).get("duration", "")))
    category_id = str(snippet.get("categoryId", ""))
    return {
        "video_id": video_id,
        "title": snippet.get("title", ""),
        "channel": snippet.get("channelTitle", ""),
        "duration_sec": duration_sec or None,
        "category_id": category_id,
        "category": CATEGORY_NAMES.get(category_id, ""),
    }
