/**
 * ytlms — Last.fm companion (YouTube link adder)
 *
 * Runs on last.fm track pages (/music/{artist}/_/{track}). Last.fm has no
 * public-API method to attach a source video to a track, so the "Add YouTube
 * video" action is a web-session call that (a) needs the user's logged-in
 * cookies and (b) needs a CSRF token issued for THIS page (tokens are bound
 * to the page they were served on, and page GETs are bot-challenged). Both
 * are satisfied by doing the call right here, in the user's own browser.
 *
 * Flow on a track page load:
 *   1. read the artist + track from the URL (/music/{artist}/_/{track})
 *   2. ask the ytlms server (loopback, via the background worker so it is
 *      Local-Network-Access-safe) which YouTube video was scrobbled for it
 *   3. if there is one, POST it to this page's +link/youtube endpoint using
 *      the page's own csrfmiddlewaretoken (same-origin, so it carries the
 *      user's session cookies automatically)
 *
 * Re-adding the same link is idempotent, so running this on every visit is
 * harmless. Nothing here stores credentials; the user's existing Last.fm
 * browser session does the work.
 */
(() => {
  "use strict";

  const BG_TIMEOUT_MS = 4000;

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
          result.then((res) => finish(res)).catch(() => finish(null));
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

  function trackFromUrl() {
    // /music/{artist}/_/{track}  ->  ["music", artist, "_", track, ...]
    const parts = location.pathname.split("/").filter(Boolean);
    if (parts[0] !== "music" || parts.length < 4) return null;
    let artist = "",
      track = "";
    try {
      artist = decodeURIComponent(parts[1]);
    } catch {
      /* keep "" */
    }
    try {
      track = decodeURIComponent(parts[3]);
    } catch {
      /* keep "" */
    }
    return artist && track ? { artist, track } : null;
  }

  function csrfToken() {
    const input = document.querySelector('input[name="csrfmiddlewaretoken"]');
    if (input && input.value) return input.value;
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.content : "";
  }

  /**
   * Report the link outcome to the background worker so the toolbar badge
   * reflects it. This POST is same-origin (it never passes through the
   * relay), so the worker would otherwise be blind to it.
   */
  function report(kind, label, detail) {
    try {
      chrome.runtime.sendMessage(
        { type: "ytlms-status", kind: kind, label: label, detail: detail },
        () => void chrome.runtime.lastError // swallow "no receiver"
      );
    } catch {
      /* background unavailable — icon just won't update */
    }
  }

  async function addLink() {
    const t = trackFromUrl();
    if (!t) return; // not a track page

    const res = await bgRequest("ytlms-link", {
      artist: t.artist,
      track: t.track,
    });
    const ytUrl = res && res.body ? res.body.yt_url : null;
    if (!ytUrl) return; // no scrobbled video for this track

    const token = csrfToken();
    if (!token) {
      console.debug("[ytlms] last.fm page has no CSRF token yet; skipping");
      return;
    }

    const endpoint = location.pathname + "/+link/youtube?is_modal=True";
    const body = new URLSearchParams();
    body.set("csrfmiddlewaretoken", token);
    body.set("url", ytUrl);
    body.set("ajax", "1");

    const label = t.artist + " — " + t.track;
    try {
      const r = await fetch(endpoint, {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "content-type":
            "application/x-www-form-urlencoded; charset=UTF-8",
          "x-requested-with": "XMLHttpRequest",
        },
        body: body.toString(),
      });
      const text = await r.text();
      const ok =
        r.ok && !/Join Last\.fm|We encountered a problem/i.test(text);
      console.info(
        "[ytlms] YouTube link for " +
          t.artist +
          " — " +
          t.track +
          ": " +
          (ok ? "added " + ytUrl : "skipped (http " + r.status + ")")
      );
      if (ok) {
        report("link", label, "linked " + ytUrl);
      } else {
        report("error", label, "link rejected (http " + r.status + ")");
      }
    } catch (err) {
      console.warn("[ytlms] last.fm link add failed:", err.message);
      report("error", label, "link POST failed: " + err.message);
    }
  }

  addLink();
})();
