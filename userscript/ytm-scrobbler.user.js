// ==UserScript==
// @name         ytlms — YouTube to Last.fm scrobbler
// @namespace    udia.ca
// @version      0.4.0
// @description  Event-driven beats to a local ytlms intake server; the server decides (and scrobbles) what counts.
// @match        https://music.youtube.com/*
// @match        https://www.youtube.com/watch*
// @grant        none
// @run-at       document-idle
// ==/UserScript==
/**
 * Deliberately thin. ALL scrobble policy (parsing, classification,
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
 * Keep in sync with ../extension/content.js (same logic, same constants).
 *
 * Run `ytlms serve` (default port 8787) before using this script.
 */
(() => {
  "use strict";

  const BASE = "http://127.0.0.1:8787";
  const INTAKE = BASE + "/intake";
  const TICK_MS = 30000; // long-form radio heartbeat (only when the service policy opts in)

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
  };

  async function fetchPolicy() {
    if (policyFetched) return;
    try {
      const res = await fetch(BASE + "/", { cache: "no-store" });
      if (res.ok) {
        const data = await res.json();
        if (data && data.policy) {
          Object.assign(POLICY, data.policy);
          policyFetched = true;
        }
      }
    } catch {
      // server not up yet — defaults stand; the beat will be dropped anyway
    }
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

  function sourceName() {
    return location.host === "music.youtube.com" ? "ytm_web" : "youtube_web";
  }

  async function beat(reason, event = "scrobble") {
    if (!state.title) return;
    const video = document.querySelector("video");
    try {
      const res = await fetch(INTAKE, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          title: state.title,
          video_id: state.videoId,
          duration_sec: state.duration || undefined,
          played_sec: video ? Math.round(video.currentTime) : undefined,
          source: sourceName(),
          event: event,
        }),
      });
      const out = await res.json().catch(() => ({}));
      const line =
        "[ytlms] " + reason + ": " + (out.action || res.status) +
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
    if (vid && vid !== state.videoId) {
      Object.assign(state, {
        videoId: vid,
        title: currentTitle(),
        duration: 0,
        sent: false,
        long: false,
        nowPlaying: false,
      });
      stopTicks();
      fetchPolicy();
    } else {
      const t = currentTitle();
      if (t) state.title = t;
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
    // Live "now playing" indicator: exactly once per track, as soon as the
    // track is known to be playing. Checked at the end of capture() (not only
    // in the new-track branch) to cover the player-ready race, where the
    // <video> element appears after the first title capture.
    if (video && !video.paused && !state.nowPlaying) {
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
