/**
 * ytlms — popup (server status + recent event log).
 *
 * Reads the same chrome.storage.session state the background worker
 * writes on every beat, so the popup is a pure view: no fetching, no
 * state of its own. "Check server" asks the worker for an immediate
 * /healthz ping (the periodic chrome.alarms check runs every 30 s).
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

  function render(st) {
    const dot = document.getElementById("dot");
    const up = st.server === "up";
    const down = st.server === "down";
    dot.className = "dot" + (up ? " up" : down ? " down" : "");
    document.getElementById("status-text").textContent =
      up ? "server up" : down ? "server down" : "server: unknown";
    document.getElementById("hint").textContent =
      down
        ? "Start it with `ytlms serve` (port 8787)."
        : "YouTube → Last.fm scrobbler";

    const list = document.getElementById("events");
    list.textContent = "";
    const events = (st.events || []).slice(0, 12);
    if (!events.length) {
      const p = document.createElement("div");
      p.className = "empty";
      p.textContent = "No beats yet — play a track on YouTube.";
      list.appendChild(p);
      return;
    }
    for (const ev of events) {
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

  async function load() {
    const o = await chrome.storage.session.get("ytlms");
    render(o.ytlms || { server: "unknown", last: null, events: [] });
  }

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
