/**
 * ytlms — background service worker (loopback relay + toolbar feedback).
 *
 * Why the relay exists: Chrome's Local Network Access (on by default since
 * Chrome 142) treats a request from a content script as a request *from the
 * page* — so a fetch to 127.0.0.1 from youtube.com is gated behind that
 * site's local-network permission. Requests made by the extension itself
 * (the service worker, which holds the loopback host_permissions in the
 * manifest) are exempt.
 *
 * Relay messages (content scripts -> worker -> loopback):
 *   {type: "ytlms-policy"}              -> GET  http://127.0.0.1:8787/
 *   {type: "ytlms-beat", beat: {...}}   -> POST http://127.0.0.1:8787/intake
 *   {type: "ytlms-link", artist, track} -> GET  http://127.0.0.1:8787/link?...
 *
 * Feedback (this worker is the ONE place every outcome flows through, so
 * the toolbar action icon is the one place you can see them at a glance):
 *
 *   {type: "ytlms-status", kind, label, detail}
 *       Sent by lastfm.js after the same-origin +link/youtube POST so the
 *       icon also reflects link results (that call never passes through
 *       the worker — it is same-origin in the page).
 *   {type: "ytlms-health-now"}
 *       Sent by the popup's "Check server" button for an immediate healthz.
 *
 * Badge semantics (text + color on the action icon):
 *   server down      "!"  red        (always wins — you can't scrobble offline)
 *   scrobble         "✓"  green
 *   now-playing      "NP" blue
 *   skipped          "–"  amber
 *   error            "!"  red
 *   video linked     "LNK" purple
 *   info / idle      "●"  grey or green
 *
 * The tooltip (chrome.action.setTitle) carries the same facts in prose.
 *
 * MV3 service workers are terminated and restarted at will, so no state
 * lives in memory: server status + a short event log persist in
 * chrome.storage.session (per browser session) and the badge is re-applied
 * on every worker start. The periodic health check uses chrome.alarms
 * (not setInterval, which does not survive SW termination).
 */
"use strict";

const BASE = "http://127.0.0.1:8787";
const STORE_KEY = "ytlms";
const EVENT_CAP = 25;
const HEALTH_ALARM = "ytlms-health";
const HEALTH_PERIOD_MIN = 0.5; // 30 s (chrome.alarms minimum period)

const BADGES = {
  scrobble: { text: "✓", color: "#2E7D32" },
  nowplaying: { text: "NP", color: "#1565C0" },
  skip: { text: "–", color: "#B26A00" },
  error: { text: "!", color: "#C62828" },
  link: { text: "LNK", color: "#6A1B9A" },
  info: { text: "●", color: "#757575" },
};

/* ------------------------------------------------------------------ */
/* state + badge                                                       */
/* ------------------------------------------------------------------ */

async function getState() {
  const o = await chrome.storage.session.get(STORE_KEY);
  return o[STORE_KEY] || { server: "unknown", last: null, events: [] };
}

async function setState(st) {
  await chrome.storage.session.set({ [STORE_KEY]: st });
}

function titleFor(st) {
  const server =
    st.server === "up" ? "server up" :
    st.server === "down" ? "server DOWN" : "server: unknown";
  const e = st.last;
  if (e && (e.label || e.detail)) {
    const when = new Date(e.ts).toLocaleTimeString();
    const glyph = (BADGES[e.kind] || BADGES.info).text;
    return "ytlms · " + server + " · " + glyph + " " + (e.label || e.detail) + " · " + when;
  }
  return "ytlms · " + server;
}

async function applyBadge() {
  const st = await getState();
  let badge = BADGES.info;
  if (st.server === "down") {
    badge = BADGES.error;
  } else if (st.last) {
    badge = BADGES[st.last.kind] || BADGES.info;
  } else if (st.server === "up") {
    badge = { text: "●", color: "#2E7D32" }; // server up, nothing yet
  }
  await chrome.action.setBadgeText({ text: badge.text });
  await chrome.action.setBadgeBackgroundColor({ color: badge.color });
  await chrome.action.setTitle({ title: titleFor(st) });
}

async function setServer(server) {
  const st = await getState();
  if (st.server !== server) {
    st.server = server;
    await setState(st);
  }
  await applyBadge();
}

async function record(kind, label, detail) {
  const st = await getState();
  const ev = { kind, label: label || "", detail: detail || "", ts: Date.now() };
  st.last = ev;
  st.events = [ev].concat(st.events || []).slice(0, EVENT_CAP);
  await setState(st);
  await applyBadge();
}

async function healthCheck() {
  let up = false;
  try {
    const res = await fetch(BASE + "/healthz", { cache: "no-store" });
    up = res.ok;
  } catch {
    up = false;
  }
  await setServer(up ? "up" : "down");
}

/* ------------------------------------------------------------------ */
/* outcome mapping                                                     */
/* ------------------------------------------------------------------ */

function nameOf(body) {
  if (!body) return "";
  if (body.artist) return body.artist + (body.track ? " — " + body.track : "");
  return body.track || "";
}

const POLICY_KEYS = [
  "live_min_played_sec",
  "live_fraction",
  "live_max_wait_sec",
  "max_track_duration_sec",
  "radio_slice_long_form",
];

function policyFrom(data) {
  const p = data && data.policy;
  if (!p) return null;
  const out = { ts: Date.now() };
  for (const k of POLICY_KEYS) {
    if (typeof p[k] === "number" || typeof p[k] === "boolean") out[k] = p[k];
  }
  return out;
}

// Actions that end the "pending scrobble" window for the current track:
// the scrobble landed, the track is done, or the threshold beat got a
// definitive skip. (pending-radio deliberately does NOT end it — the mix
// is still accumulating and a later tick will land the slice.)
const FINAL_ACTIONS = new Set([
  "scrobbled", "radio-scrobble", "would-scrobble", "would-radio-scrobble",
  "skipped", "now-playing-cleared", "would-clear-now-playing",
]);

async function trackPending(beat, body) {
  if (beat.event === "now_playing") {
    // Track is playing and its scrobble beat has not happened yet. The
    // popup uses started_ts + duration + the cached policy to show a live
    // countdown to the service's own threshold.
    const st = await getState();
    st.pending = {
      artist: (body && body.artist) || "",
      track: (body && body.track) || "",
      title: beat.title || "",
      started_ts: Date.now(),
      duration: beat.duration_sec || null,
    };
    await setState(st);
    return;
  }
  const action = (body && body.action) || "";
  if (action === "pending-radio") return; // still accumulating — keep open
  if (beat.event === "ended" || FINAL_ACTIONS.has(action)) {
    const st = await getState();
    if (st.pending) {
      st.pending = null;
      await setState(st);
    }
  }
}

function beatOutcome(status, body) {
  body = body && typeof body === "object" ? body : {};
  if (status >= 400) {
    return { kind: "error", label: body.error || "HTTP " + status };
  }
  const name = nameOf(body);
  switch (body.action) {
    case "scrobbled":
    case "radio-scrobble":
    case "would-scrobble":
    case "would-radio-scrobble":
      return { kind: "scrobble", label: name };
    case "now-playing":
    case "would-now-playing":
      return { kind: "nowplaying", label: name };
    case "skipped":
      return { kind: "skip", label: name, detail: body.reason || "" };
    case "pending-radio":
      return { kind: "info", label: name, detail: "radio slice accumulating" };
    case "now-playing-cleared":
    case "would-clear-now-playing":
      return { kind: "info", label: name, detail: "now-playing cleared" };
    case "lastfm-error":
      return { kind: "error", label: name || "Last.fm error", detail: body.reason || "" };
    default:
      return {
        kind: "info",
        label: name || (body.action || "beat"),
        detail: body.reason || "",
      };
  }
}

/* ------------------------------------------------------------------ */
/* message relays                                                      */
/* ------------------------------------------------------------------ */

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || typeof msg !== "object") return false;

  if (msg.type === "ytlms-policy") {
    fetch(BASE + "/", { cache: "no-store" })
      .then(async (res) => {
        if (!res.ok) {
          await setServer("down");
          return { ok: false, status: res.status };
        }
        await setServer("up");
        const data = await res.json().catch(() => ({}));
        const p = policyFrom(data);
        if (p) {
          // Cache the service's scrobble policy so the popup can show the
          // same threshold the service enforces (single source of truth:
          // it came from GET /, not a client-side copy).
          const st = await getState();
          st.policy = p;
          await setState(st);
        }
        return data;
      })
      .then(sendResponse)
      .catch(async (err) => {
        await setServer("down");
        sendResponse({ ok: false, error: String((err && err.message) || err) });
      });
    return true; // respond asynchronously
  }

  if (msg.type === "ytlms-link" && msg.artist && msg.track) {
    const qs = "?artist=" + encodeURIComponent(msg.artist) +
               "&track=" + encodeURIComponent(msg.track);
    fetch(BASE + "/link" + qs, { cache: "no-store" })
      .then(async (res) => {
        const body = await res.json().catch(() => ({}));
        await setServer(res.status < 500 ? "up" : "down");
        // No event here: the meaningful outcome is the page-side +link POST,
        // which lastfm.js reports via "ytlms-status".
        return { status: res.status, body };
      })
      .then(sendResponse)
      .catch(async (err) => {
        await setServer("down");
        sendResponse({ ok: false, error: String((err && err.message) || err) });
      });
    return true; // respond asynchronously
  }

  if (msg.type === "ytlms-beat" && msg.beat) {
    fetch(BASE + "/intake", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(msg.beat),
    })
      .then(async (res) => {
        const body = await res.json().catch(() => ({}));
        await setServer(res.status < 500 ? "up" : "down");
        const out = beatOutcome(res.status, body);
        await record(out.kind, out.label, out.detail);
        await trackPending(msg.beat, body);
        return { status: res.status, body };
      })
      .then(sendResponse)
      .catch(async (err) => {
        await setServer("down");
        await record(
          "error",
          "intake unreachable",
          String((err && err.message) || err) + " — run `ytlms serve`"
        );
        sendResponse({ ok: false, error: String((err && err.message) || err) });
      });
    return true; // respond asynchronously
  }

  if (msg.type === "ytlms-status" && msg.kind) {
    record(msg.kind, msg.label || "", msg.detail || "")
      .then(() => sendResponse({ ok: true }))
      .catch(() => sendResponse({ ok: false }));
    return true; // respond asynchronously
  }

  if (msg.type === "ytlms-health-now") {
    healthCheck()
      .then(() => sendResponse({ ok: true }))
      .catch(() => sendResponse({ ok: false }));
    return true; // respond asynchronously
  }

  return false;
});

/* ------------------------------------------------------------------ */
/* lifecycle                                                           */
/* ------------------------------------------------------------------ */

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm && alarm.name === HEALTH_ALARM) healthCheck();
});

function createHealthAlarm() {
  chrome.alarms.create(HEALTH_ALARM, { periodInMinutes: HEALTH_PERIOD_MIN });
}

chrome.runtime.onInstalled.addListener(() => {
  createHealthAlarm();
  healthCheck();
});

chrome.runtime.onStartup.addListener(() => {
  createHealthAlarm();
  healthCheck();
});

// Service worker (re)start: the badge must not depend on in-memory state —
// re-apply it from chrome.storage.session (persists for the browser session).
applyBadge();
