/**
 * ytlms — YouTube → Last.fm scrobbler (event-driven content script)
 *
 * Deliberately thin: ALL scrobble policy (parsing, classification,
 * blacklists, radio slicing, dedupe, the live threshold) lives in the ytlms
 * service.
 *
 * Event model (no blind polling):
 *   - track change detected via the player <video> (play/playing) and the
 *     title element (MutationObserver) / location change
 *   - track starts: a now_playing beat (Last.fm's live "now playing" indicator)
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
    // Now-playing stability guard. During a playlist transition the DOM <h1>
    // and the URL ?v= update at different moments, so the (video id, title)
    // pair can briefly disagree. We only fire now_playing once the same pair
    // has been observed on two consecutive captures — that waits out the
    // transition window and guarantees the pair is consistent.
    lastPair: "", // `${videoId}\u0000${title}` seen on the previous capture
    stablePair: false, // true when the current pair equals lastPair
  };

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

  function videoId() {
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
    if (!video || video.paused || !state.duration || state.long || state.sent) {
      return;
    }
    if (
      state.duration >= POLICY.live_min_played_sec &&
      video.currentTime >= thresholdSec(state.duration)
    ) {
      state.sent = true;
      beat("live threshold reached");
    }
  }

  function capture() {
    const vid = videoId();
    const title = currentTitle();
    if (vid && vid !== state.videoId) {
      // New track, confirmed by the URL video id (the authoritative signal).
      Object.assign(state, {
        videoId: vid,
        title: title, // DOM may not have caught up yet; that's fine
        duration: 0,
        sent: false,
        long: false,
        nowPlaying: false,
        lastPair: "",
        stablePair: false,
      });
      stopTicks();
      fetchPolicy();
    } else if (title && title !== state.title) {
      // Title-only change while the video id is unchanged. This happens in
      // the benign player-ready race (label appears after the video id was
      // set) AND in a transition where the DOM has already flipped to the
      // next track but the URL still names the current one. In both cases we
      // remember the label but mark the pair unstable: it only becomes
      // now-eligible once it stops changing.
      state.title = title;
      state.stablePair = false;
    }

    const video = document.querySelector("video");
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
    // mis-attributed "now playing" badges.
    const pair = state.videoId + "\u0000" + state.title;
    state.stablePair = pair === state.lastPair;
    state.lastPair = pair;
    if (
      video && !video.paused && !state.nowPlaying &&
      state.videoId && state.title && state.stablePair
    ) {
      state.nowPlaying = true;
      beat("track started", "now_playing");
    }
  }

  function attach(video) {
    video.addEventListener("play", capture, { passive: true });
    video.addEventListener("playing", capture, { passive: true });
    video.addEventListener("timeupdate", onProgress, { passive: true });
    video.addEventListener("ended", () => {
      state.sent = true;
      state.nowPlaying = false;
      stopTicks();
      beat("track ended", "ended");
    }, { passive: true });
  }

  function init() {
    const video = document.querySelector("video");
    if (video) attach(video);

    // Title changes (SPA navigation keeps this script alive).
    const mo = new MutationObserver(() => capture());
    const el = titleElement();
    if (el) mo.observe(el, { childList: true, characterData: true, subtree: true });

    // Same-document navigation (playlist "next") can swap the video node.
    let lastHref = location.href;
    let lastVideo = video;
    setInterval(() => {
      const v = document.querySelector("video");
      if (location.href !== lastHref) {
        lastHref = location.href;
        capture();
      } else if (v && v !== lastVideo) {
        lastVideo = v;
        attach(v);
        capture();
      } else if (v && !v.paused && !state.nowPlaying) {
        // Self-heal: if the play/playing events were missed (the script was
        // injected after playback started — session restore, extension
        // loaded after the tab, slow injection), capture() is idempotent
        // and its stability guard prevents a premature beat, so keep
        // capturing until the track arms. Without this the script sits
        // disarmed forever on a playing video.
        capture();
      }
    }, 1000);

    fetchPolicy();
    capture();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init, { once: true });
  } else {
    init();
  }
})();
