/**
 * ytlms — background service worker (loopback relay).
 *
 * Why this exists: Chrome's Local Network Access (on by default since
 * Chrome 142) treats a request from a content script as a request *from the
 * page* — so a fetch to 127.0.0.1 from youtube.com is gated behind that
 * site's local-network permission (a manual, per-site toggle users keep
 * hitting). Requests made by the extension itself are exempt, provided the
 * manifest declares the loopback host_permissions (it does).
 *
 * So the content script relays every call here:
 *   {type: "ytlms-policy"}              -> GET  http://127.0.0.1:8787/
 *   {type: "ytlms-beat", beat: {...}}   -> POST http://127.0.0.1:8787/intake
 *
 * The worker responds with the service's JSON body (policy) or
 * {status, body} (beat). On failure it responds {ok:false, error}; the
 * content script falls back to a direct fetch for older environments.
 */
"use strict";

const BASE = "http://127.0.0.1:8787";

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || typeof msg !== "object") return false;

  if (msg.type === "ytlms-policy") {
    fetch(BASE + "/", { cache: "no-store" })
      .then((res) => res.ok ? res.json() : { ok: false, status: res.status })
      .then(sendResponse)
      .catch((err) =>
        sendResponse({ ok: false, error: String((err && err.message) || err) })
      );
    return true; // respond asynchronously
  }

  if (msg.type === "ytlms-link" && msg.artist && msg.track) {
    const qs = "?artist=" + encodeURIComponent(msg.artist) +
               "&track=" + encodeURIComponent(msg.track);
    fetch(BASE + "/link" + qs, { cache: "no-store" })
      .then(async (res) => ({
        status: res.status,
        body: await res.json().catch(() => ({})),
      }))
      .then(sendResponse)
      .catch((err) =>
        sendResponse({ ok: false, error: String((err && err.message) || err) })
      );
    return true; // respond asynchronously
  }

  if (msg.type === "ytlms-beat" && msg.beat) {
    fetch(BASE + "/intake", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(msg.beat),
    })
      .then(async (res) => ({
        status: res.status,
        body: await res.json().catch(() => ({})),
      }))
      .then(sendResponse)
      .catch((err) =>
        sendResponse({ ok: false, error: String((err && err.message) || err) })
      );
    return true; // respond asynchronously
  }

  return false;
});
