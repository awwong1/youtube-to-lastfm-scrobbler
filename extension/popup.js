/**
 * ytlms — popup (server status + now-playing countdown + recent beats).
 *
 * Pure view over the chrome.storage.session state the background worker
 * writes on every beat — no fetching of its own. Two live behaviours:
 *
 *   - the "Now playing" card ticks locally (setInterval in the popup,
 *     which is a normal page context, so timers are reliable here —
 *     unlike in the service worker) showing progress toward the
 *     service's scrobble threshold; the threshold itself is computed
 *     with the policy the worker cached from GET / (same formula the
 *     service enforces: min(max_wait, max(min_played, fraction*duration)))
 *   - chrome.storage.onChanged re-renders the moment a beat lands
 *     (scrobble → card disappears, new track → new countdown)
 *
 * "Check server" asks the worker for an immediate /healthz ping (the
 * periodic chrome.alarms check runs every 30 s regardless).
 */
(() => {
  "use strict";

  const GLYPH = {
    scrobble: "✓",
    nowplaying: "NP",
    skip: "–",
    error: "!",
    link: "LNK",
    info: "●",
  };

  // Same formula as ytlms.pipeline.scrobble_threshold / content.js:
  // the service stays the authority, this just predicts it for the UI.
  function thresholdSec(policy, duration) {
    if (!policy) return null;
    if (!duration || duration <= 0) return policy.live_min_played_sec;
    return Math.min(
      policy.live_max_wait_sec,
      Math.max(policy.live_min_played_sec, policy.live_fraction * duration)
    );
  }

  function renderStatus(st) {
    const up = st.server === "up";
    const down = st.server === "down";
    document.getElementById("dot").className =
      "dot" + (up ? " up" : down ? " down" : "");
    document.getElementById("status-text").textContent =
      up ? "server up" : down ? "server down" : "server: unknown";
    document.getElementById("hint").textContent =
      down
        ? "Start it with `ytlms serve` (port 8787)."
        : "YouTube → Last.fm scrobbler";
  }

  function renderNow(pending, policy, now) {
    const card = document.getElementById("now");
    if (!pending) {
      card.classList.add("hidden");
      return;
    }
    card.classList.remove("hidden");
    const name =
      pending.artist && pending.track
        ? pending.artist + " — " + pending.track
        : pending.title || "unknown track";
    document.getElementById("now-title").textContent = name;
    const bar = document.getElementById("now-bar");
    const sub = document.getElementById("now-sub");

    const longForm =
      policy && pending.duration &&
      policy.radio_slice_long_form &&
      pending.duration > policy.max_track_duration_sec;
    if (longForm) {
      bar.classList.add("ready");
      bar.style.width = "100%";
      sub.textContent =
        "long mix — first radio slice lands on the next beat, then every ~5 min";
      return;
    }
    bar.classList.remove("ready");
    const need = thresholdSec(policy, pending.duration);
    if (need == null) {
      bar.style.width = "0%";
      sub.textContent = "playing — waiting for the scrobble beat";
      return;
    }
    const elapsed = Math.max(0, (now - pending.started_ts) / 1000);
    bar.style.width = Math.min(100, (elapsed / need) * 100) + "%";
    const remaining = Math.ceil(need - elapsed);
    if (remaining > 0) {
      sub.textContent = "scrobbles in ~" + remaining + " s";
    } else if (remaining > -180) {
      bar.classList.add("ready");
      sub.textContent = "scrobble-ready — waiting for the beat";
    } else {
      // Long overdue: the beat never came (tab closed? worker missed it?).
      sub.textContent = "no scrobble beat received — see events below";
    }
  }

  function renderEvents(events) {
    const list = document.getElementById("events");
    list.textContent = "";
    const rows = (events || []).slice(0, 12);
    if (!rows.length) {
      const p = document.createElement("div");
      p.className = "empty";
      p.textContent = "No beats yet — play a track on YouTube.";
      list.appendChild(p);
      return;
    }
    for (const ev of rows) {
      const kind = GLYPH[ev.kind] ? ev.kind : "info";
      const row = document.createElement("div");
      row.className = "ev kind-" + kind;

      const g = document.createElement("span");
      g.className = "glyph";
      g.textContent = GLYPH[kind];

      const label = document.createElement("span");
      label.className = "label";
      if (ev.label) {
        label.appendChild(document.createTextNode(ev.label));
        if (ev.detail) {
          const det = document.createElement("span");
          det.className = "detail";
          det.textContent = ev.detail;
          label.appendChild(det);
        }
      } else if (ev.detail) {
        label.textContent = ev.detail;
      }

      const t = document.createElement("span");
      t.className = "time";
      t.textContent = new Date(ev.ts).toLocaleTimeString();

      row.appendChild(g);
      row.appendChild(label);
      row.appendChild(t);
      list.appendChild(row);
    }
  }

  function renderAll(st, now) {
    renderStatus(st);
    renderNow(st.pending || null, st.policy || null, now);
    renderEvents(st.events);
  }

  let snapshot = null;

  async function load() {
    const o = await chrome.storage.session.get("ytlms");
    snapshot = o.ytlms || { server: "unknown", last: null, events: [] };
    renderAll(snapshot, Date.now());
  }

  // A beat landing (scrobble, new now-playing, server up/down) re-renders
  // instantly — the worker writes to the same storage key.
  if (chrome.storage && chrome.storage.onChanged) {
    chrome.storage.onChanged.addListener((changes, area) => {
      if (area !== "session" || !changes.ytlms) return;
      snapshot = changes.ytlms.newValue || snapshot;
      renderAll(snapshot, Date.now());
    });
  }

  // Tick the countdown locally while the popup is open.
  setInterval(() => {
    if (snapshot && !document.getElementById("now").classList.contains("hidden")) {
      renderNow(
        snapshot.pending || null,
        snapshot.policy || null,
        Date.now()
      );
    }
  }, 1000);

  document.getElementById("check").addEventListener("click", () => {
    try {
      chrome.runtime.sendMessage(
        { type: "ytlms-health-now" },
        () => void chrome.runtime.lastError
      );
    } catch {
      /* background unavailable */
    }
    setTimeout(load, 250); // give the healthz round-trip a moment to land
  });

  load();
})();
