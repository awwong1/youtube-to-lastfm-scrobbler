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
- **Long-form mixes** (> 30 min): posts a beat every 30 s *while playing*, so
  the service can emit Last.fm-compliant 5-minute radio slices with a
  `streamid`.
- Track changes are detected from the player `<video>` element
  (`play`/`playing`/`timeupdate`/`ended`), the title element
  (`MutationObserver`), and same-document navigation (playlist "next"), so
  the content script keeps working across SPA navigation.
- The client stays deliberately thin: parsing, blacklists, classification,
  radio slicing, dedupe, and the live threshold all happen in the `ytlms`
  service.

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

- Manifest V3, one minimal background service worker (loopback relay only),
  no remote code, no analytics — the only network traffic is to
  `127.0.0.1:8787`.
- To sign and distribute it via the Chrome Web Store later, add an icon;
  nothing else here blocks that.
- A Tampermonkey alternative with identical logic lives at
  [`../userscript/ytm-scrobbler.user.js`](../userscript/ytm-scrobbler.user.js)
  (kept in sync with `content.js`).
