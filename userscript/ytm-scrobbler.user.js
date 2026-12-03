// ==UserScript==
// @name         ytlms — YouTube to Last.fm scrobbler
// @namespace    udia.ca
// @version      0.2.0
// @description  Event-driven beats to a local ytlms intake server; the server decides (and scrobbles) what counts.
// @match        https://music.youtube.com/*
// @match        https://www.youtube.com/watch*
// @grant        none
// @run-at       document-idle
// ==UserScript==
/**
 * Deliberately thin. ALL scrobble policy (parsing, classification,
 * blacklists, radio slicing, dedupe) lives in the ytlms service.
 *
 * Event model (no blind polling):
 *   - track change detected via the player <video> (play/playing) and the
 *     title element (MutationObserver) / location change
 *   - regular tracks: ONE beat, fired exactly when Last.fm's own rule is
 *     met — track ≥ 30 s AND played ≥ half its duration or 4 minutes
 *     (whichever is earlier)
 *   - long-form mixes (> 30 min): a beat every 30 s WHILE PLAYING, so the
 *     service can emit 5-minute radio slices with a streamid
 *
 * Keep in sync with ../extension/content.js (same logic, same constants).
 *
 * Run `ytlms serve` (default port 8787) before using this script.
 */
(() => {
  "use strict";

  const INTAKE = "http://127.0.0.1:8787/intake";
  const LONG_FORM_SEC = 1800; // must match the service's max_track_duration_sec
  const TICK_MS = 30000; // long-form heartbeat while playing

  const state = {
    videoId: "",
    title: "",
    duration: 0, // seconds, from the <video> element
    sent: false, // threshold beat already sent for this track
    long: false, // long-form mode (radio ticks)
    timer: null,
  };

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

  async function beat(reason) {
    if (!state.title) return;
    try {
      const res = await fetch(INTAKE, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          title: state.title,
          video_id: state.videoId,
          duration_sec: state.duration || undefined,
          source: sourceName(),
        }),
      });
      const out = await res.json().catch(() => ({}));
      const line =
        "[ytlms] " + reason + ": " + (out.action || res.status) +
        (out.artist ? " " + out.artist + " — " + (out.track || "") : "") +
        (out.reason ? " " + out.reason : "");
      if (out.action === "scrobbled" || out.action === "radio-scrobble") {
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

  /**
   * Last.fm "when is a scrobble a scrobble": the track must be longer than
   * 30 seconds, and played for at least half its duration, or 4 minutes,
   * whichever occurs earlier.
   */
  function thresholdSec(duration) {
    return Math.min(duration / 2, 240);
  }

  function onProgress() {
    const video = document.querySelector("video");
    if (!video || video.paused || !state.duration || state.long || state.sent) {
      return;
    }
    if (
      state.duration >= 30 &&
      video.currentTime >= thresholdSec(state.duration)
    ) {
      state.sent = true;
      beat("threshold reached");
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
      });
      stopTicks();
    } else {
      const t = currentTitle();
      if (t) state.title = t;
    }

    const video = document.querySelector("video");
    if (video && isFinite(video.duration) && video.duration > 0) {
      state.duration = Math.round(video.duration);
      if (state.duration > LONG_FORM_SEC && !state.long) {
        state.long = true;
        beat("long-form start");
        state.timer = setInterval(() => {
          const v = document.querySelector("video");
          if (v && !v.paused) beat("long-form tick");
        }, TICK_MS);
      }
    }
  }

  function attach(video) {
    video.addEventListener("play", capture, { passive: true });
    video.addEventListener("playing", capture, { passive: true });
    video.addEventListener("timeupdate", onProgress, { passive: true });
    video.addEventListener("ended", () => {
      state.sent = true;
      stopTicks();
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
      }
    }, 1000);

    capture();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init, { once: true });
  } else {
    init();
  }
})();
