# ytlms Chrome extension (recommended client)

The event-driven browser client for `ytlms`. Unlike a polling userscript it
detects *what changed* (track changed, playback started, threshold reached)
and posts exactly one beat when Last.fm's own "is this a scrobble?" rule is
met — so the intake server receives one well-timed event per track instead
of a 30-second heartbeat.

## What it does

- Watches the YouTube `watch` page and YouTube Music (`www.youtube.com/watch*`,
  `music.youtube.com/*`).
- **Now-playing**: posts a `now_playing` beat the moment a track starts and
  an `ended` beat when it stops, driving Last.fm's live "now playing"
  indicator on your profile (`track.updateNowPlaying` /
  `track.removeNowPlaying`).
- **Regular tracks** (≤ 30 min): posts a single beat the moment the track
  has played for the service's **live threshold** — by default 25% of its
  duration (floored at 30 s, capped at 4 min). The threshold is *fetched
  from the service* (`GET /`) so the `ytlms` config stays the single source
  of truth; each beat also reports `played_sec`, and the service holds any
  beat that arrives before its own threshold.
- **Long-form videos** (> 30 min): treated as a **single track** — one
  scrobble when the live threshold is met, exactly like any other video.
  (A beat every 30 s *while playing* only happens when the service policy
  opts into radio slicing: `radio_slice_long_form = true`.)
- **Track identity is one atomic snapshot**: both the video id and title come
  from `#movie_player.getVideoData()` — ONE object, so they flip *together*.
  That atomicity is load-bearing: the stability guard treats "pair stopped
  changing" as consistent, which only holds when both halves move as one.
  (Reading the id from the URL first — it flips at navigation commit, seconds
  before player data updates — let two captures agree on a *straddled* pair
  of new id + old title, fire a mis-attributed now-playing beat, and block
  the correct one behind it.) Atomicity is per *call*, not across time —
  during a transition `getVideoData()` flips `video_id` and `title` at
  different moments, so consecutive captures can still agree on a straddled
  pair; the settle window below closes that gap. `<h1>`/document.title and
  the URL remain fallbacks when the player API is unavailable.
- Track changes are detected entirely from events — YouTube's own SPA router
  (`yt-navigate-finish`, `yt-page-data-updated`), a patched
  `history.pushState`/`replaceState` (backstop for playlist "next" and
  back/forward), the player `<video>` element
  (`play`/`playing`/`timeupdate`/`ended`), and a `MutationObserver` on the
  title element. No polling loop: a one-shot confirmation timer only covers
  the arming gap when the script was injected after playback already started
  (restored session, late reload) — see [Beat state machine](#beat-state-machine).
- **Deferred `ended` classification**: YouTube *reuses* the same `<video>`
  element across autoplay transitions, and handling `ended` immediately reset
  the arming state while player data still named the finished track —
  re-firing its now-playing beat a second later (duplicate NPs; Last.fm's
  badge stuck on the previous track). So `ended` waits ~1.2 s and classifies:
  URL or player data already names another video (transition committed or in
  flight) → do nothing (the new track's NP replaces the badge); replay from
  the top → re-arm; genuine end → clear the indicator.
  A stale-node guard additionally ignores `ended` events fired by a *swapped-
  out* video node. The server also collapses duplicate `now_playing` reports
  of the same track within a 10 s window into one Last.fm call.
- **Transition settle & catch-up**: two guards for the autoplay-transition
  window, both learned from live forensics. *Settle*: a now-playing beat also
  requires `(video_id, title)` to have been quiet for 2.5 s — any change
  restarts the window — because two captures a second apart can agree on a
  straddled pair (new id + lagging old title), fire an NP attributed to the
  previous track, and block the correct one behind `nowPlaying` for the rest
  of its playback. *Catch-up*: when the URL names a different video than the
  player, a bounded chain re-captures once per second until the player catches
  up (or 10 tries elapse) — so state can never stay stuck on the finished
  track when every other event fired inside the player-data lag window.
- **Toolbar feedback**: the extension icon carries a status badge and a
  tooltip, and a popup lists the recent beats — see [Toolbar
  feedback](#toolbar-feedback-icon--badge) below.
- The client stays deliberately thin: parsing, blacklists, classification,
  radio slicing, dedupe, and the live threshold all happen in the `ytlms`
  service.

## Beat state machine

```mermaid
stateDiagram-v2
    [*] --> Disarmed
    Disarmed --> Capturing: playback starts — play/playing event,<br/>yt-navigate-finish / yt-page-data-updated,<br/>or the one-shot arm confirmation (self-heal)
    Capturing --> Capturing: (video_id, title) still changing —<br/>playlist transition in progress
    Capturing --> Live: pair stable + quiet ≥ 2.5 s (settle) →<br/>now_playing beat
    Live --> Live: long-form with opt-in radio policy only:<br/>beat every 30 s → 5-minute slices (streamid)
    Live --> Scrobbled: played ≥ min(240 s, max(30 s, 25% × duration)) →<br/>scrobble beat
    Live --> Cleared: ended beat — track ended
    Scrobbled --> Disarmed: next track
    Cleared --> Disarmed: next track
    note right of Live
        Every beat is a proposal. The server is the final
        authority: parse → classify → blacklists → dedupe →
        Last.fm. Skips are logged with a reason, never fatal.
    end note
```

- **Capturing → Live** requires the `(video_id, title)` pair to be stable
  across two consecutive captures *and* quiet for 2.5 s (the settle window;
  any id/title change restarts it). The pair comes from one atomic player
  snapshot (`getVideoData()`), but that updates in steps during a transition
  (id first, title later) — and the URL/h1 fallback path can straddle it
  outright. Live testing showed stability alone is not enough: two captures a
  second apart can agree on a straddled pair mid-transition, so the settle
  window guarantees both halves belong to the same track before the beat
  fires. A sibling bounded chain (`maybeCatchup`) covers the mirror case:
  URL moved but player data lags → re-capture once per second until they
  agree (max 10 tries), so state can never stay stuck on the finished track.
- **Self-heal**: if the content script attaches *after* playback already
  started (tab restored at launch, extension reloaded mid-track), the
  play/playing events were missed. A one-shot confirmation timer (~1 s,
  rescheduled at most once per capture) calls the same idempotent `capture()`
  path until the track arms or playback pauses — a bounded arming check,
  not a poll loop. Without it, such tracks never scrobbled at all.
- **Live → Scrobbled** uses the service's own threshold, fetched from
  `GET /`: `min(live_max_wait_sec, max(live_min_played_sec,
  live_fraction × duration))` — default `min(240 s, max(30 s, 25% ×
  duration))`. The client is a proposal; the server re-checks and holds
  anything below its own gate. Duration is normally learned from captures,
  but those go quiet once a track arms — so `timeupdate` also adopts it if a
  transition reset landed before the new video's metadata loaded (otherwise
  that track's threshold beat dies silently with no error anywhere).
- **Long-form** (above `max_track_duration_sec`) is a **single track** by
  default: one scrobble at the live threshold, like any video. Only when the
  policy opts into radio slicing (`radio_slice_long_form = true`) does it stay
  in Live with a beat every 30 s, letting the server cut 5-minute radio
  slices with a `streamid`.
- **Cleared** is the `ended` beat — it removes the now-playing indicator.
  As a backstop, the server re-asserts now-playing whenever a scrobble
  succeeds, so the profile badge always recovers.

## Prerequisite

The intake server must be running (default port 8787):

```bash
ytlms serve
```

Beats are POSTed to `http://127.0.0.1:8787/intake` with `source: "yt_ext"`.
If the server is down the extension logs a warning and drops the beat —
nothing is queued, nothing is sent anywhere else.

## Load it (unpacked, developer mode)

1. In Chrome open `chrome://extensions`.
2. Toggle **Developer mode** on (top-right).
3. Click **Load unpacked** and select this `extension/` folder
   (`manifest.json`, `content.js`, `background.js`).
4. You should see **"ytlms — YouTube to Last.fm scrobbler"** in the list.

That's it. Reload any open YouTube tab once so the content script attaches.

### Local network access (Chrome 142+)

Chrome's [Local Network Access](https://developer.chrome.com/blog/local-network-access)
(on by default since Chrome 142) gates requests *from a website* to
`127.0.0.1` behind a per-site permission. A content-script `fetch` to the
intake server would count as a *youtube.com* request — the trap.

This extension avoids it: every loopback call is relayed through
`background.js` (the service worker). Requests made by the extension itself,
with the loopback `host_permissions` declared in `manifest.json`, are
exempt — so **no manual permission step is required**.

If your Chrome build still blocks the beats (you'll see
`[ytlms] intake unreachable` in the tab console), grant local access:
`chrome://settings/content/localNetworkAccess` → add an exception for
`youtube.com` / `music.youtube.com`, or allow the prompt when it appears.
A direct content-script `fetch` remains as the automatic fallback path.

## Toolbar feedback (icon + badge)

The extension icon in the Chrome toolbar is a live status light, so you
don't need to open DevTools to see what happened to a beat:

| Badge    | Meaning                                                        |
| -------- | -------------------------------------------------------------- |
| `!` red  | server unreachable, or the last beat errored (run `ytlms serve`) |
| `✓` green| last beat scrobbled (incl. radio slices)                       |
| `NP` blue| last beat was a "now playing" start                             |
| `–` amber| last beat was skipped (classifier or dedupe)                   |
| `LNK` purple | the scrobbled video was just linked onto a Last.fm track page |
| `●` grey/green | idle (green: server up, no beats yet; grey: unknown)         |

- **Tooltip** (hover the icon): server state, the latest beat with
  artist — track, and the time.
- **Popup** (click the icon): server status, a **Now playing** card, the
  last dozen beats (glyph, track, time), and a **Check server** button
  that pings `/healthz` immediately.
- **Now-playing countdown**: while a track is playing but has not yet
  met the scrobble threshold, the popup shows a progress bar and a live
  "scrobbles in ~N s" counter. The worker records the track when its
  `now_playing` beat arrives (parsed artist — track, duration, start
  time) and clears it when the scrobble lands, the track ends, or the
  threshold beat is definitively skipped (`pending-radio` keeps it open,
  but only when radio slicing is on). The countdown uses the service's own
  policy, which the worker caches from `GET /` — same formula the service
  enforces: `min(max_wait, max(min_played, fraction × duration))`. Long
  mixes countdown like any track by default; only with
  `radio_slice_long_form = true` do they show "radio slices every ~5 min". The counter ticks locally while the popup is open and
  re-renders the moment a beat lands (`chrome.storage.onChanged`).
- The worker also pings `/healthz` every 30 s (`chrome.alarms`), so the
  icon turns red within a minute if the server goes away — and back to
  the last beat's color when it returns.
- State lives in `chrome.storage.session` (per browser session), so the
  badge survives service-worker restarts. Nothing leaves the machine;
  the only traffic is still to `127.0.0.1:8787`.
- Note: if the worker is down and a content script falls back to a direct
  fetch, that beat still lands on the server but is *not* reflected on
  the badge (the worker never saw it).

## Verify it's working

With `ytlms serve` running, play a track and open DevTools on the tab
(Console). You should see a line like:

```
[ytlms] threshold reached: scrobbled Naïka — For Gerard ok
```

`console.debug` lines (e.g. `skipped`, `deduped`) are normal — the service
explains every decision.

## Unload

`chrome://extensions` → the ytlms card → **Remove**.

## Notes

- Manifest V3, one background service worker (loopback relay + badge state
  in `chrome.storage.session`, health ping via `chrome.alarms`), no remote
  code, no analytics — the only network traffic is to `127.0.0.1:8787`.
- Permissions: `storage` (badge/event state) and `alarms` (30 s health
  check) — both local, no remote endpoints of any kind. Icons ship in
  `icons/` (16/32/48/128), so a Chrome Web Store build has nothing to
  add.
- A Tampermonkey alternative with identical logic lives at
  [`../userscript/ytm-scrobbler.user.js`](../userscript/ytm-scrobbler.user.js)
  (kept in sync with `content.js`).
