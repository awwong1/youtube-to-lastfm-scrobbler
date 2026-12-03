// ==UserScript==
// @name         ytlms — YouTube Music → Last.fm scrobbler
// @namespace    udia.ca
// @version      0.1.0
// @description  Forwards playback events to a local ytlms intake server; the server decides (and scrobbles) what counts.
// @match        https://music.youtube.com/*
// @grant        none
// @run-at       document-idle
// ==/UserScript==
/**
 * Deliberately thin. All scrobble policy (blacklists, parsing, music
 * classification, radio slicing, dedupe) lives in the ytlms service, so
 * this client stays ~80 lines and needs no per-user configuration.
 *
 * Heartbeat model: POST a beat every 30s while a track is visible.
 *  - regular track  -> server dedupes (one scrobble per track)
 *  - long mix/radio -> server emits 5-minute slices with a streamid
 *
 * Run `ytlms serve` (default port 8787) before using this script.
 */
(function () {
  "use strict";

  const INTAKE = "http://127.0.0.1:8787/intake";
  const TICK_MS = 30000;

  function videoIdFromUrl() {
    try {
      return new URL(location.href).searchParams.get("v") || "";
    } catch {
      return "";
    }
  }

  function currentTrack() {
    // YT Music web puts the track title in the watch metadata header.
    const el =
      document.querySelector("ytm-watch-metadata-view h1") ||
      document.querySelector("h1.ytd-watch-next-secondary-results-header");
    if (el && el.textContent) return el.textContent.trim();
    // Fallback: document.title looks like "Song - Artist • YouTube Music".
    return document.title.replace(/\s*[•|]\s*YouTube Music.*$/i, "").trim() || "";
  }

  async function beat(title) {
    try {
      const res = await fetch(INTAKE, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          title,
          video_id: videoIdFromUrl(),
          source: "ytm_web",
        }),
      });
      const out = await res.json().catch(() => ({}));
      const line = `[ytlms] ${out.action || res.status}${out.reason ? " — " + out.reason : ""}`;
      if (out.action === "scrobbled" || out.action === "radio-scrobble") {
        console.info(line, out.artist, "–", out.track);
      } else {
        console.debug(line);
      }
    } catch (err) {
      console.warn("[ytlms] intake unreachable (run `ytlms serve`?):", err.message);
    }
  }

  setInterval(() => {
    const title = currentTrack();
    if (!title) return;
    beat(title);
  }, TICK_MS);
})();
