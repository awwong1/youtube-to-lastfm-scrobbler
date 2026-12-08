<p align="center">
  <img src="assets/logo.png" alt="ytlms — YouTube to last.fm scrobbler" width="520"/>
</p>

# ytlms — a reference YouTube → Last.fm scrobbler

<p align="center">
  <a href="assets/demo.mp4" title="▶ Watch the 55-second demo">
    <img src="assets/demo-poster.png"
         alt="▶ ytlms in action — click to play the 55-second demo"
         width="720"/>
  </a>
</p>

<i>▶ <b>Watch the demo</b> (55 s, click the image) — a real session end to end:
a track starts on YouTube Music, the toolbar badge follows each beat, the
now-playing indicator goes live on the Last.fm profile, and the scrobble
lands.</i>

A working reference implementation of what a first-party “YouTube scrobble
source” for Last.fm would look like. Built in response to
[“YouTube as a Scrobble Source” on the Last.fm support forum](https://support.last.fm/t/youtube-as-a-scrobble-source/121322).

**MIT-licensed. Python 3.11+. Zero runtime dependencies (stdlib only).**

## Purpose

**Why.** Last.fm has no first-party scrobble source for YouTube, even though
YouTube is where much of the world listens to music. The community thread
[“YouTube as a Scrobble Source”](https://support.last.fm/t/youtube-as-a-scrobble-source/121322)
asked Last.fm for an official answer; this repository is the answer in code.

**What it is.** A working, end-to-end reference implementation of a YouTube →
Last.fm scrobbler: thin clients on the user’s device (a YouTube Music
userscript, a CLI, a local intake server) plus a small central pipeline that
makes the hard decisions — extracting artist/track from a video title with
confidence scoring (rules by default, optionally adjudicated by a ~400 MiB
local LLM), filtering non-music, applying per-user blacklists, and — only
when you opt in — cutting long mixes into Last.fm-compliant 5-minute radio
slices with `streamid` (by default a long video is **one track**, scrobbled
once).

**Who it’s for.**
- **Last.fm** — a concrete, testable proposal of what a first-party YouTube
  scrobble source would look like and cost to own (the policy layer).
- **Anyone who listens on YouTube** — a working scrobbler you can run today,
  with a read-only Google OAuth token and your Last.fm credentials.
- **The community** — a baseline to fork, extend, or hold Last.fm’s answer to
  when one comes.

## Why this project exists

Scrobbling from YouTube is possible today (e.g. via the Web Scrobbler
extension), but the hard part — *what should count as a scrobble, and how do
we get artist/track out of a video title* — is left to every individual user.
That is where data-quality risk lives: 8-hour mixes, vlogs, unknown artists,
`“Artist – Title”` vs `“Song (Cover by Someone)”`.

`ytlms` moves that decision logic out of the user and into a small,
testable, centrally-owned pipeline:

```
 thin clients (any platform)                the brain (one place)
 ┌─────────────┐   ┌─────────────┐         ┌──────────────────────────────┐
 │ Chrome ext. │   │ CLI:        │         │  ytlms service               │
 │ + userscript├───┤ ytlms       ├────┐    │  1 enrich  (YouTube API/OAuth│
 └─────────────┘   │ scrobble    │    │    │     or keyless oEmbed,      │
                   └─────────────┘    ├────┤     cached)                 │
 ┌─────────────┐                      │    │  2 policy  (blacklists)      │
 │ future:     │                      ▼    │  3 parse   (artist/track +   │
 │ Android/    │             ┌─────────────┴─┐  confidence)               │
 │ iOS/official│             │ POST /intake  │  4 classify (music?,       │
 └─────────────┘             │ (loopback)    │  track vs radio)           │
                             └───────────────┘  5 execute (dedupe,        │
                                               Last.fm scrobble/radio)   │
                                               └────────────┬─────────────┘
                                                            ▼
                                                     Last.fm API
```

The clients are a couple of hundred lines of dumb code; the policy,
parsing, classification, radio slicing, and dedupe all live in the service.
That is the shape of the feature: small, bounded, and mostly about *policy*,
which is exactly the part a first-party client could own.

A real beat captured from a live YouTube Music session (dry-run): the
pipeline resolves the playing video to `Naïka — For Gerard` and reports
`would-scrobble` with a machine-readable reason.

<p align="center">
  <img src="assets/screenshots/ytm-live.png" alt="Live capture: Naïka — For Gerard on YouTube Music, resolved by ytlms" width="720"/>
</p>

## What it does today

- **Decision pipeline** (`ytlms/pipeline.py`): enrich → blacklists →
  artist/track parsing with **confidence scoring** (low-confidence events are
  *skipped, not guessed*) → transparent music/non-music classification →
  **Last.fm radio rules** for long mixes (opt-in 5-minute slices with
  `streamid`; by default a long video is one track).
- **Google OAuth (desktop, PKCE + loopback)** for authoritative metadata:
  exact title, channel, duration, category (`videos.list`, 1 API unit,
  cached 24h). Requests the **read-only scope only**. Works with zero Google
  setup too, via keyless [oEmbed](https://www.youtube.com/oembed) fallback.
- **Config file = the “YouTube settings page”** I proposed in the forum
  thread: what counts, what’s blacklisted, how strict parsing is
  ([sample](ytlms/cli.py) — `ytlms init`).
- **Thin clients**:
  - a **Chrome extension** (Manifest V3, the recommended client —
    [extension/](extension/)): *event-driven* beats — one beat exactly when
    Last.fm's scrobble threshold is met (`≥ 30 s` played, `≥ half or 4 min`).
    A long mix is **one track** — a single scrobble, like any video (30-second
    radio-slice ticks only when the policy opts in). No blind polling: track
    identity comes from one atomic player snapshot (`getVideoData()`), gated
    by a 2.5 s settle window so id and title can't fire a mis-attributed
    now-playing beat mid-transition, plus a bounded catch-up chain when the
    URL outruns player data — and track changes ride YouTube's own router
    events. The toolbar icon is a live
    status light — badge shows server health and the last beat's outcome
    (scrobbled / now-playing / skipped / linked / error), with a popup
    listing recent beats. The content script self-arms within a few seconds
    regardless of when it was injected (even a tab restored at browser
    startup) — see the [beat state machine](extension/README.md#beat-state-machine).
  - a **Tampermonkey userscript** with identical logic for other
    browsers/engines
    ([userscript/ytm-scrobbler.user.js](userscript/ytm-scrobbler.user.js))
  - a CLI, and a loopback intake server.
- **Live scrobbling**: the client sends exactly one beat the moment the
  track crosses the live threshold, and the service is the final authority
  (each beat reports `played_sec`; beats below the threshold are held).
  Default: a track scrobbles after **25% of its duration has played**
  (floored at 30 s — Last.fm's hard minimum — and capped at 4 min so long
  tracks stay live). All three knobs are configurable.
  The client also sends `now_playing` / `ended` beats, so Last.fm's
  **now-playing indicator** (the profile's live badge) is set the moment a
  track starts and cleared when it ends — via `track.updateNowPlaying` /
  `track.removeNowPlaying`. (The legacy `track.update` name is no longer in
  the API package; the method moved — verified by signed probe.)
- **71 tests**, hermetic (loopback only), covering parsing,
  classification, radio slicing, dedupe, blacklists, thread-safety of the
  intake store (including a concurrency regression test), the live
  threshold gate (unit + end-to-end over the real HTTP handler), the
  now-playing / ended beat paths, the scrobble→video lookup, Last.fm
  `api_sig` signing against the documented test vector, and the full
  pipeline.

## Build and setup

**Prerequisites** (all free, all local):

- **macOS or Linux** with **Python 3.11+** (developed and tested on 3.14)
- **[uv](https://docs.astral.sh/uv/)** — `brew install uv`, or
  `curl -LsSf https://astral.sh/uv/install.sh | sh`
- A **Last.fm API account** — [last.fm/api/account/create](https://www.last.fm/api/account/create)
  gives you an `api_key` and a **shared secret** (both are required)
- *(recommended)* a Google Cloud **Desktop app** OAuth client (step 3)

### 1. Install

```bash
git clone git@github.com:awwong1/youtube-to-lastfm-scrobbler.git
cd youtube-to-lastfm-scrobbler
uv venv
uv pip install -e .            # zero runtime dependencies (stdlib only)

# sanity check: 71 hermetic tests — no network, no credentials
uv run python -m unittest discover -s tests -v
```

### 2. Configure Last.fm credentials

```bash
uv run ytlms init              # writes ./scrobble.toml
                               # (or elsewhere: ytlms init --path PATH --force)
```

```toml
# scrobble.toml
[lastfm]
api_key = "…"                  # from your Last.fm API account
shared_secret = "…"            # signs every call (api_sig)
```

Then obtain a session key — a browser window opens for consent:

```bash
uv run ytlms auth lastfm       # cached at ~/.config/ytlms/lastfm-session.json (0600)
```

(Prefer environment variables? `LASTFM_API_KEY` / `LASTFM_SHARED_SECRET` /
`LASTFM_SESSION_KEY` work too — the config file is optional.)

Check exactly what the service will use (secrets masked):

```bash
uv run ytlms config
```

### 3. (Recommended) Google OAuth — authoritative metadata

1. In the [Google Cloud Console](https://console.cloud.google.com/apis/credentials)
   create an **OAuth client ID → Desktop app**.
   (A *Web application* client also works if you register the exact
   loopback callback URI; Desktop is the simplest.)
2. Move the downloaded `client_secret_….json` to `~/.config/ytlms/`
   (mode `0600`). It is auto-discovered — no config line needed.
3. Run the flow — **only the `youtube.readonly` scope is requested**:

```bash
uv run ytlms auth google       # PKCE + loopback; token cached in ~/.config/ytlms/
```

Without this step, `ytlms` still works via keyless
[oEmbed](https://www.youtube.com/oembed) — it just has less metadata
(no duration, no category), which weakens the radio-slicing decision.

### 4. (Optional) Local model for hard titles

The default parser is deterministic and dependency-free. For track-first
names (`Folded - Kehlani (…)`), covers, and leftover production tags,
the **hybrid** backend adds a small local LLM — Qwen3-0.6B, Q4_K_M,
run through llama.cpp (~400 MiB, CPU- or GPU-class laptop fine) — with
grammar-constrained output, so it can *only* emit
`{"artist":"…","track":"…"}` JSON:

```bash
uv pip install -e .[model]     # llama-cpp-python. Apple Silicon: prebuilt
                               # Metal wheel, no compiler. Elsewhere it may
                               # build from source (cmake + C++ toolchain).
uv run ytlms extract --download   # pre-fetches weights → ~/.cache/ytlms/models/
```

Enable it in `scrobble.toml`:

```toml
[extract]
backend = "hybrid"             # rules first; the model adjudicates the rest
```

Try it (no scrobbling involved):

```bash
uv run ytlms extract "Folded - Kehlani (90's R&B Remix)" --channel "Ho11is" --backend hybrid
# → artist "Kehlani", track "Folded (90's R&B Remix)"
```

### 5. Run it

```bash
uv run ytlms serve --port 8787   # binds 127.0.0.1 only
 curl -s http://127.0.0.1:8787/healthz
```

Then install a client — **Chrome extension (recommended)**:

1. `chrome://extensions` → switch on **Developer mode** (top-right).
2. **Load unpacked** → select the `extension/` folder in this repo.
3. Play music on YouTube Music. Beats are relayed through the extension's
   service worker, so on Chrome 142+ (Local Network Access on by default)
   no manual permission is needed — if your build still blocks them,
   grant the site **Local network access** (details in
   [extension/README.md](extension/README.md)).

…or the **Tampermonkey userscript** — install
[userscript/ytm-scrobbler.user.js](userscript/ytm-scrobbler.user.js) from
its raw URL; same beats, same server. (The userscript runs in the page's
context, so on Chrome 142+ you grant the site **Local network access**
once — `chrome://settings/content/localNetworkAccess`.)

Then just listen: the now-playing badge appears on your
[Last.fm profile](https://www.last.fm) within seconds of a track starting,
each track scrobbles once its live threshold is crossed (25% played,
floored at 30 s, capped at 4 min), and a long mix is **one track** — a
single scrobble, not a flood of slices (radio slicing is opt-in:
`policy.radio_slice_long_form`).

### 6. CLI-only usage

```bash
uv run ytlms check "https://www.youtube.com/watch?v=…"     # dry run — nothing sent
uv run ytlms scrobble "https://www.youtube.com/watch?v=…"  # actually scrobble
uv run ytlms where "Kehlani (90's R&B Remix)"              # which video was that?
```

Every decision prints a machine- and human-readable reason, e.g.:

```json
{
  "action": "scrobbled",
  "reason": "ok",
  "artist": "Daft Punk",
  "track": "Get Lucky",
  "meta": { "meta_source": "google" }
}
```

## The scrobble → video map

`track.scrobble` has **no field to attach a source URL** — the Last.fm
record can't point back at the YouTube video. `ytlms` keeps that mapping
locally instead: every scrobble stores the YouTube video ID it came from,
and `ytlms where` looks it up on demand (exact match first, then a
tolerant pass over case/whitespace and partial names):

```bash
$ ytlms where Folded "Kehlani (90's R&B Remix)"
https://www.youtube.com/watch?v=bKmpSL0i-Oo   (Folded — Kehlani (90's R&B Remix))

# or paste the Last.fm track URL directly:
$ ytlms where "https://www.last.fm/music/Folded/_/Kehlani+(90%27s+R&B+Remix)"
https://www.youtube.com/watch?v=bKmpSL0i-Oo   (Folded — Kehlani (90's R&B Remix))
```

### Auto-linking the video on the Last.fm track page

Last.fm also lets a logged-in user attach a source video to a track page
("Add YouTube video"), but there is **no public-API method** for it — it is a
web-session call that needs your logged-in cookies *and* a CSRF token that is
issued per page and bound to that page (and page GETs are bot-challenged). So
this is done from the browser, not the server.

The extension ships a small Last.fm companion (`extension/lastfm.js`) that runs
on `last.fm/music/…` track pages. On load it:

1. reads the artist + track from the URL,
2. asks the server `GET /link?artist=…&track=…` (which reuses the scrobble →
   video map above) for the scrobbled `youtu.be` URL,
3. if there is one, POSTs it to that page's `+link/youtube` endpoint using the
   page's **own** `csrfmiddlewaretoken` — same-origin, so it rides your existing
   Last.fm session automatically.

Re-adding the same link is idempotent, so it is safe on every visit. **No
credentials are stored anywhere** — the user's own browser session does the
work. Just visit a scrobbled track page (e.g. from your profile's Recent
Tracks) and its YouTube video gets linked.

## Configuration reference

| key | default | meaning |
|---|---|---|
| `lastfm.api_key` / `shared_secret` | — | Last.fm API credentials (or `LASTFM_API_KEY` / `LASTFM_SHARED_SECRET`); `shared_secret` signs every call (`api_sig`) |
| `lastfm.session_key` | from `ytlms auth lastfm` | Last.fm session key (or `LASTFM_SESSION_KEY`); cached at `~/.config/ytlms/lastfm-session.json` |
| `google.credentials_json` | auto-discover `~/.config/ytlms/client_secret_*.json` | OAuth client JSON |
| `google.scope` | `youtube.readonly` | only the read-only scope is requested |
| `policy.default` | `scrobble` | what to do with borderline (low-signal) events |
| `policy.require_confident_parse` | `true` | skip when artist/track is a low-confidence guess |
| `policy.max_track_duration_sec` | `1800` | longer → treated as a long-form video (one track by default) |
| `policy.radio_slice_long_form` | `false` | opt-in radio semantics: slice long-form videos into 5-minute scrobbles |
| `policy.radio_slice_sec` | `300` | slice length when radio slicing is on (Last.fm radio rule: 5 minutes) |
| `policy.dedupe_window_sec` | `90` | don’t re-scrobble the same track within this window |
| `policy.live_min_played_sec` | `30` | live floor (Last.fm rejects tracks under 30 s) |
| `policy.live_fraction` | `0.25` | live: fraction of the track that must have played before it scrobbles |
| `policy.live_max_wait_sec` | `240` | live: never wait longer than this for the scrobble to appear |
| `extract.backend` | `rules` | artist/track extraction: `rules` (default, zero-dep), `hybrid` (recommended), or `model` — the local LLM is Qwen3-0.6B Q4_K_M via llama.cpp, grammar-constrained to `{"artist","track"} JSON` (needs `uv pip install -e .[model]`; `ytlms extract --download` pre-fetches the ~400 MiB weights) |
| `blacklist.video_ids/channels/title_regex` | empty | hard skips, checked first |
| `whitelist.channels` | empty | always scrobble; artist = channel |

## Security model

- OAuth client JSON, Last.fm session key, and token cache live **outside the
  repository** (`~/.config/ytlms/`, mode `0600`); all patterns are
  gitignored.
- Only the `youtube.readonly` scope is ever requested — a scrobbler should
  never be able to mutate your YouTube account.
- OAuth uses the **loopback redirect** documented for Desktop app clients
  (RFC 8252 §7.3): `http://127.0.0.1:<port>`, OS-chosen free port, PKCE,
  state validation, `prompt=consent` for the initial refresh token. A
  Web-application client can also be used if its exact callback URI is
  registered (`ytlms auth google --port 8787` + register
  `http://127.0.0.1:8787`); `ytlms auth google` warns if it detects a
  web-type client.
- Last.fm writes are signed with `api_sig` (MD5 over sorted params + the
  account `shared_secret`); the session key is only ever sent to
  `ws.audioscrobbler.com`.
- The intake server binds to `127.0.0.1` only; clients (extension,
  userscript) only ever talk to that loopback URL.
- Secrets are never logged; token-endpoint errors redact the client secret.

## Tests

```bash
uv run python -m unittest discover -s tests -v
```

## Roadmap

- Artist/track extraction: implemented — deterministic rules plus an optional
  local Qwen3-0.6B (Q4_K_M, llama.cpp) backend with grammar-constrained JSON
  output; the hybrid policy uses the model only where the rules are not
  double-confirmed. Remaining: broader model evaluation and fine-tuning
- Android/iOS clients via the same `/intake` contract (media-session hooks)
- A learned music/non-music classifier behind `classify.py` (the interface
  is already isolated for this)
- Per-channel rules and “only scrobble from these playlists”
- A Chrome Web Store–signed build of the (already working, unpacked)
  extension

## What I’d ask of Last.fm

1. Treat *“first-party scrobble client with per-user policy (blacklists,
   parse strictness)”* as a feature request with a real decision — yes, no,
   or not-now are all fine.
2. If it’s a no, one sentence of *why* (data quality? ToS? resourcing?) so
   the community can focus on the right gap.

This repository exists to show that the interesting 90% — parsing,
classification, policy, radio handling — is well-bounded and testable, and
that the clients around it are trivially thin.

## License

[MIT](LICENSE) © Alex Wong
