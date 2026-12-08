/**
 * ytlms — YouTube → Last.fm scrobbler (event-driven content script)
 *
 * Deliberately thin: ALL scrobble policy (parsing, classification,
 * blacklists, radio slicing, dedupe, the live threshold) lives in the ytlms
 * service.
 *
 * Event model — no polling:
 *   - Track identity comes from ONE atomic snapshot: the player itself.
 *     `#movie_player.getVideoData()` returns {video_id, title} from a single
 *     object, so id and title cannot disagree — which is exactly how the old
 *     two-source reads (URL ?v= vs <h1>) drifted out of sync during mix
 *     transitions. URL/h1 remain only as fallbacks.
 *   - Track changes are detected from YouTube's own signals: its SPA router
 *     events (`yt-navigate-finish`, `yt-page-data-updated`), a patched
 *     history.pushState/replaceState (backstop for playlist "next" and
 *     back/forward), the player <video> events (play/playing/timeupdate/
 *     ended), and a MutationObserver on the title element. A stale-node
 *     guard ignores `ended` events fired by the PREVIOUS video node during
 *     transitions (they used to re-arm duplicate now-playing beats).
 *   - track starts: a now_playing beat, once the (video id, title) pair has
 *     been observed stable on two captures. Events normally supply the second
 *     observation; a one-shot confirmation timer covers the gap where none
 *     arrives (injection mid-playback) — it reschedules at most once per
 *     capture and stops as soon as the track arms or playback pauses.
 *   - transition settle: getVideoData() flips video_id and title at DIFFERENT
 *     moments, so two captures a second apart can agree on a straddled pair
 *     (new id + lagging old title) mid-transition. The beat therefore also
 *     requires both fields to have been quiet for SETTLE_MS (2.5 s); any title
 *     change restarts that window. And when the URL and the player disagree
 *     (navigation committed, player data lagging), a bounded catch-up chain
 *     re-captures once per second until the player catches up — or 10 tries
 *     elapse — so state can never stay stuck on the finished track.
 *   - regular tracks: ONE beat, fired when the track has played for the
 *     service's live threshold, fetched from GET / (single source of truth):
 *       min(live_max_wait_sec, max(live_min_played_sec, live_fraction * duration))
 *   - long-form videos (> max_track_duration_sec): ONE track, scrobbled
 *     once via the live threshold — like any other track. (A beat every
 *     30 s while playing only happens when the service policy opts into
 *     radio slicing: radio_slice_long_form = true.)
 *   - track ends: an ended beat (clears Last.fm's now-playing indicator)
 *
 * Every beat reports `played_sec`; the service — not the client — is the
 * final authority on whether the beat counts.
 *
 * Network path: all loopback calls go through the background service
 * worker (background.js). Chrome's Local Network Access (default since
 * Chrome 142) gates *page* requests to 127.0.0.1 — a content-script fetch
 * to the loopback server from youtube.com would be blocked unless the user
 * manually grants the site local-network access. Requests made by the
 * extension itself (the worker, which holds the loopback host_permissions)
 * are exempt. A direct fetch remains as a fallback for older browsers.
 *
 * Run `ytlms serve` (default port 8787) before using this extension.
 */
(() => {
  "use strict";

  const BASE = "http://127.0.0.1:8787";
  const INTAKE = BASE + "/intake";
  const TICK_MS = 30000; // long-form radio heartbeat (only when the service policy opts in)
  const BG_TIMEOUT_MS = 4000; // worker relay timeout -> direct-fetch fallback
  const ARM_CONFIRM_MS = 1000; // one-shot stability confirmation while arming
  const ENDED_CONFIRM_MS = 1200; // deferred ended classification (end vs replay vs transition)
  const SETTLE_MS = 2500; // quiet time after an id/title change before NP may fire
  const CATCHUP_TRIES = 10; // bounded transition catch-up chain length

  /**
   * Ask the background service worker to make a loopback request.
   * Resolves to the worker's response object, or null when the worker
   * is unavailable / times out (callers fall back to a direct fetch).
   */
  function bgRequest(type, extra = {}) {
    return new Promise((resolve) => {
      let settled = false;
      const finish = (value) => {
        if (!settled) {
          settled = true;
          resolve(value);
        }
      };
      setTimeout(() => finish(null), BG_TIMEOUT_MS);
      try {
        const result = chrome.runtime.sendMessage({ type, ...extra });
        if (result && typeof result.then === "function") {
          result
            .then((res) => finish(res))
            .catch(() => finish(null));
        } else if (chrome.runtime.lastError) {
          finish(null);
        } else {
          finish(result);
        }
      } catch {
        finish(null);
      }
    });
  }

  // Fallbacks mirror the service defaults; the real policy is fetched once.
  const POLICY = {
    live_min_played_sec: 30,
    live_fraction: 0.25,
    live_max_wait_sec: 240,
    max_track_duration_sec: 1800,
    radio_slice_long_form: false, // opt-in radio slicing; default: one track per video
  };
  let policyFetched = false;

  const state = {
    videoId: "",
    title: "",
    duration: 0, // seconds, from the <video> element
    sent: false, // threshold beat already sent for this track
    long: false, // long-form mode (radio ticks)
    nowPlaying: false, // now-playing beat already sent for this track
    timer: null,
    // Now-playing stability guard. The player snapshot is atomic, but the
    // URL/h1 fallback path can still straddle a transition, and even the
    // player's own data updates in two steps (id first, title a frame
    // later). We only fire now_playing once the same pair has been observed
    // on two consecutive captures — that waits out the transition window.
    lastPair: "", // `${videoId}\u0000${title}` seen on the previous capture
    stablePair: false, // true when the current pair equals lastPair
    changedAt: 0, // ms timestamp of the last id or title change (settle window)
  };

  let observedTitleEl = null; // title element currently under observation
  let lastVideoNode = null; // <video> node we have listeners attached to
  let armTimer = null; // pending one-shot stability confirmation

  async function fetchPolicy() {
    if (policyFetched) return;
    let data = null;
    const relay = await bgRequest("ytlms-policy");
    if (relay && relay.policy) data = relay;
    if (!data) {
      // Fallback: direct fetch (older Chrome, or worker unavailable).
      try {
        const res = await fetch(BASE + "/", { cache: "no-store" });
        if (res.ok) data = await res.json();
      } catch {
        data = null;
      }
    }
    if (data && data.policy) {
      Object.assign(POLICY, data.policy);
      policyFetched = true;
    }
    // else: server not up yet — defaults stand; the beat will be dropped
  }

  function videoIdFromUrl() {
    try {
      return new URL(location.href).searchParams.get("v") || "";
    } catch {
      return "";
    }
  }

  function cleanTitle(t) {
    // Both the h1 on youtube.com watch pages and document.title may carry a
    // trailing "… - YouTube" / "… • YouTube Music" suffix — strip it in BOTH
    // branches (a previous version only stripped the fallback, which put
    // polluted track names into scrobbles).
    return (t || "")
      .replace(/\s+[•|–-]\s+YouTube( Music)?\s*$/i, "")
      .trim();
  }

  function titleElement() {
    return (
      document.querySelector("ytm-watch-metadata-view h1") ||
      document.querySelector("h1.ytd-watch-next-secondary-results-header")
    );
  }

  function currentTitle() {
    const el = titleElement();
    return cleanTitle((el && el.textContent) || document.title);
  }

  /**
   * Snapshot of what the player is actually playing.
   *
   * BOTH fields come from getVideoData() when available — ONE object, so id
   * and title flip together. That atomicity is load-bearing: the stability
   * guard waits for a pair to stop changing across captures, which only
   * means "consistent" when both halves move as one. (Reading the id from
   * the URL first — which flips at navigation commit, seconds before player
   * data updates — let two consecutive captures agree on a STRADDLED pair
   * (new id + old title), fire a mis-attributed now_playing beat, and then
   * block the correct one behind nowPlaying=true. The URL is still used by
   * the deferred-ended check to recognize a committed transition.)
   *
   * h1/document.title and the URL remain fallbacks when the player API is
   * unavailable (older builds, music.youtube.com quirks).
   */
  function playerSnapshot() {
    let data = null;
    try {
      const player = document.querySelector("#movie_player");
      if (player && typeof player.getVideoData === "function") {
        data = player.getVideoData();
      }
    } catch {
      /* player mid-swap — fall through to the URL/h1 path */
    }
    const vid = (data && data.video_id) || videoIdFromUrl() || "";
    const title = cleanTitle((data && data.title) || currentTitle());
    return { vid, title };
  }

  async function beat(reason, event = "scrobble") {
    if (!state.title) return;
    const video = document.querySelector("video");
    const payload = {
      title: state.title,
      video_id: state.videoId,
      duration_sec: state.duration || undefined,
      played_sec: video ? Math.round(video.currentTime) : undefined,
      source: "yt_ext",
      event: event,
    };
    try {
      // Preferred path: the service worker (exempt from page-level
      // local-network gating in Chrome 138+).
      let out = null;
      let status = null;
      const relay = await bgRequest("ytlms-beat", { beat: payload });
      if (relay && relay.body) {
        out = relay.body;
        status = relay.status;
      }
      // Fallback: direct fetch (older Chrome, or worker unavailable).
      if (!out) {
        const res = await fetch(INTAKE, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify(payload),
        });
        out = await res.json().catch(() => ({}));
        status = res.status;
      }
      const line =
        "[ytlms] " + reason + ": " + (out.action || status) +
        (out.artist ? " " + out.artist + " — " + (out.track || "") : "") +
        (out.reason ? " " + out.reason : "");
      if (out.action === "scrobbled" || out.action === "radio-scrobble"
          || out.action === "now-playing") {
        console.info(line);
      } else {
        console.debug(line);
      }
    } catch (err) {
      console.warn("[ytlms] intake unreachable (run `ytlms serve`?):", err.message);
    }
  }

  function stopTicks() {
    if (state.timer) {
      clearInterval(state.timer);
      state.timer = null;
    }
  }

  /** The service's live threshold, from the fetched policy. */
  function thresholdSec(duration) {
    if (!duration || duration <= 0) return POLICY.live_min_played_sec;
    return Math.min(
      POLICY.live_max_wait_sec,
      Math.max(POLICY.live_min_played_sec, POLICY.live_fraction * duration)
    );
  }

  function onProgress() {
    const video = document.querySelector("video");
    if (!video || video.paused) return;
    // Duration is normally set by capture(), but captures go quiet once the
    // track arms — and a transition reset can land before the new video's
    // metadata has loaded (duration NaN), leaving state.duration at 0 and
    // silently killing this track's threshold beat. Adopt it here instead:
    // timeupdate is the one signal guaranteed to keep firing while playing.
    if (!state.duration && isFinite(video.duration) && video.duration > 0) {
      state.duration = Math.round(video.duration);
    }
    if (!state.duration || state.long || state.sent) return;
    if (
      state.duration >= POLICY.live_min_played_sec &&
      video.currentTime >= thresholdSec(state.duration)
    ) {
      state.sent = true;
      beat("live threshold reached");
    }
  }

  /** Observe the title element — re-observing when navigation replaces it. */
  function observeTitle() {
    const el = titleElement();
    if (!el || el === observedTitleEl) return;
    observedTitleEl = el;
    new MutationObserver(() => capture()).observe(el, {
      childList: true,
      characterData: true,
      subtree: true,
    });
  }

  /**
   * One-shot stability confirmation — the only timer in the detection path.
   * The stability guard needs a second observation of the same pair before
   * the now-playing beat fires; events normally supply it, but if none
   * arrives (script injected mid-playback, quiet DOM) this covers the gap.
   * It reschedules at most once per capture and stops as soon as the track
   * arms or playback pauses — a bounded arming check, not a poll loop.
   */
  function scheduleArmCheck() {
    if (armTimer) return;
    armTimer = setTimeout(() => {
      armTimer = null;
      const video = document.querySelector("video");
      if (video && !video.paused && !state.nowPlaying) capture();
    }, ARM_CONFIRM_MS);
  }

  let catchup = null; // bounded transition catch-up chain ({timer, tries}) or null

  /**
   * Bounded catch-up for committed transitions. YouTube flips the URL at
   * navigation commit while getVideoData() can lag it by a second or more —
   * and every capture trigger (play, router events, title observer) may fire
   * inside that lag window, leaving state naming the finished track with no
   * further event to correct it (the stuck-badge failure mode). When the URL
   * and the player disagree, re-capture once per second until the player's
   * video id catches up — or CATCHUP_TRIES elapse. Event-anchored: only ever
   * started from a capture that observed the disagreement; never a poll loop.
   */
  function maybeCatchup() {
    if (catchup) return;
    const urlVid = videoIdFromUrl();
    if (!urlVid) return;
    const snap = playerSnapshot();
    if (!snap.vid || snap.vid === urlVid) return; // caught up, or no player data
    catchup = { timer: null, tries: 0 };
    const step = () => {
      if (!catchup) return;
      catchup.timer = null;
      capture(); // resets state once the player's vid flips
      const u = videoIdFromUrl();
      const s = playerSnapshot();
      const caughtUp = !u || !s.vid || s.vid === u;
      if (caughtUp || ++catchup.tries >= CATCHUP_TRIES) {
        catchup = null; // done — events take over from here
        return;
      }
      catchup.timer = setTimeout(step, 1000);
    };
    catchup.timer = setTimeout(step, 1000);
  }

  function capture() {
    observeTitle(); // the <h1> can be replaced during navigation
    const snap = playerSnapshot();
    if (snap.vid && snap.vid !== state.videoId) {
      // New track, confirmed by the player's own video id (authoritative).
      Object.assign(state, {
        videoId: snap.vid,
        title: snap.title,
        duration: 0,
        sent: false,
        long: false,
        nowPlaying: false,
        lastPair: "",
        stablePair: false,
        changedAt: Date.now(),
      });
      stopTicks();
      fetchPolicy();
    } else if (snap.title && snap.title !== state.title) {
      // Title moved under a known id. Benign in the player-ready race (the
      // label appears after the id was set); also the transition straddle —
      // getVideoData() flips video_id and title at DIFFERENT moments, so a
      // pair can look stable while one half still belongs to the old track.
      // Remember it, mark the pair unstable, and restart the settle window:
      // now-eligible only once both fields stop changing for SETTLE_MS.
      state.title = snap.title;
      state.stablePair = false;
      state.changedAt = Date.now();
    }

    const video = document.querySelector("video");
    if (video && video !== lastVideoNode) {
      // Same-document navigation can swap the video node; attach listeners
      // to the live one. Stale nodes keep their listeners but their `ended`
      // events are ignored (see attach()).
      lastVideoNode = video;
      attach(video);
    }
    if (video && isFinite(video.duration) && video.duration > 0) {
      state.duration = Math.round(video.duration);
      // Long-form radio ticks are opt-in: only when the service policy says
      // so. By default a long video is ONE track — scrobbled once via the
      // live threshold, exactly like a short one.
      if (
        POLICY.radio_slice_long_form &&
        state.duration > POLICY.max_track_duration_sec &&
        !state.long
      ) {
        state.long = true;
        beat("long-form start");
        state.timer = setInterval(() => {
          const v = document.querySelector("video");
          if (v && !v.paused) beat("long-form tick");
        }, TICK_MS);
      }
    }

    // Live "now playing" indicator: exactly once per track, but ONLY when the
    // (video id, title) pair is stable (unchanged since the previous capture),
    // the media is actually playing, and both fields are present. Requiring
    // stability is the root-cause guard: it prevents firing a beat whose title
    // and video id belong to different tracks, which is what produced
    // mis-attributed "now playing" badges on the fallback path.
    const pair = state.videoId + "\u0000" + state.title;
    state.stablePair = pair === state.lastPair;
    state.lastPair = pair;
    if (
      video && !video.paused && !state.nowPlaying &&
      state.videoId && state.title && state.stablePair &&
      Date.now() - state.changedAt >= SETTLE_MS
    ) {
      // Settle window: the id and title must BOTH have been quiet for
      // SETTLE_MS. Two captures a second apart can otherwise agree on a
      // straddled pair (new video_id + lagging old title) mid-transition,
      // fire an NP attributed to the previous track, and then block the
      // correct one behind nowPlaying=true for the rest of its playback.
      state.nowPlaying = true;
      beat("track started", "now_playing");
    } else if (video && !video.paused && !state.nowPlaying) {
      scheduleArmCheck();
    }

    maybeCatchup(); // URL/player disagreement → bounded re-capture chain
  }

  function attach(video) {
    video.addEventListener("play", capture, { passive: true });
    video.addEventListener("playing", capture, { passive: true });
    video.addEventListener("timeupdate", onProgress, { passive: true });
    video.addEventListener("ended", () => {
      // Stale-node guard: during mix transitions the PREVIOUS video node can
      // fire `ended` after the new track has already started. Only the live
      // node's ended event means anything.
      if (video !== document.querySelector("video")) return;
      // Deferred classification. YouTube REUSES the same <video> element
      // across autoplay transitions, and getVideoData() lags the switch —
      // handling `ended` immediately reset nowPlaying while the snapshot
      // still named the finished track, re-firing its now_playing beat a
      // second later (duplicate NPs; Last.fm's badge stuck on the previous
      // track). So wait one beat and classify by what the world looks like:
      setTimeout(() => {
        const snap = playerSnapshot();
        const cur = document.querySelector("video");
        const urlVid = videoIdFromUrl();
        if (
          (snap.vid && snap.vid !== state.videoId) ||
          (urlVid && urlVid !== state.videoId)
        ) {
          // A transition is committed or in flight — the URL flips at
          // navigation commit even while player data still names the old
          // track. The new track's now_playing beat will replace the badge;
          // nothing to clear, nothing to re-arm. But if every other capture
          // trigger already fired inside the lag window, nothing else would
          // ever correct state — so start the bounded catch-up chain here.
          maybeCatchup();
          return;
        }
        if (cur === video && !video.paused && video.currentTime < 5) {
          // Replay from the top: re-arm so the badge comes back.
          state.nowPlaying = false;
          capture();
          return;
        }
        // Genuine end: clear Last.fm's indicator and disarm the threshold
        // beat for this track.
        state.sent = true;
        stopTicks();
        state.nowPlaying = false;
        beat("track ended", "ended");
      }, ENDED_CONFIRM_MS);
    }, { passive: true });
  }

  /**
   * Backstop for URL changes when YouTube's router events don't fire
   * (playlist "next", back/forward). The event-based replacement for the old
   * 1 s location.href poll.
   */
  function patchHistory() {
    const fire = () => capture();
    for (const name of ["pushState", "replaceState"]) {
      const orig = history[name].bind(history);
      history[name] = function (...args) {
        const out = orig(...args);
        fire();
        return out;
      };
    }
    window.addEventListener("popstate", fire);
  }

  function init() {
    const video = document.querySelector("video");
    if (video) {
      lastVideoNode = video;
      attach(video);
    }

    // YouTube's own SPA router events: the authoritative "navigation done"
    // signal for same-document transitions (playlist autoplay, next track).
    // They fire after the URL and page data have settled.
    document.addEventListener("yt-navigate-finish", () => capture());
    document.addEventListener("yt-page-data-updated", () => capture());

    patchHistory();
    observeTitle();

    fetchPolicy();
    capture();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init, { once: true });
  } else {
    init();
  }
})();