// Dashboard script. Text is only ever set via textContent (no HTML string
// assignment), so a game name can never inject markup. Fetches only
// same-origin JSON.
"use strict";

const REFRESH_MS = 5000;
const STRIP_DAYS = 14;

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (className) node.className = className;
  return node;
}

function fmtDuration(seconds) {
  const s = Math.round(seconds);
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (h) return `${h}h ${String(m).padStart(2, "0")}m`;
  if (m) return `${m}m ${String(s % 60).padStart(2, "0")}s`;
  return `${s}s`;
}

function fmtTime(iso) {
  if (!iso) return "-";
  return new Date(iso).toLocaleString();
}

function replaceRows(tbody, rows) {
  tbody.replaceChildren(...rows);
}

function row(cells) {
  const tr = document.createElement("tr");
  for (const c of cells) tr.appendChild(c instanceof Node ? wrapTd(c) : el("td", c));
  return tr;
}

function wrapTd(node) {
  const td = document.createElement("td");
  td.appendChild(node);
  return td;
}

function localDayKey(date) {
  return `${date.getFullYear()}-${date.getMonth() + 1}-${date.getDate()}`;
}

// Split each session across local-day boundaries so a session crossing
// midnight counts toward both days.
function perDaySeconds(sessions) {
  const totals = new Map();
  for (const s of sessions) {
    let start = new Date(s.started_at);
    const stop = new Date(s.ended_at || s.last_seen_at || s.started_at);
    while (start < stop) {
      const nextMidnight = new Date(start.getFullYear(), start.getMonth(), start.getDate() + 1);
      const segmentEnd = stop < nextMidnight ? stop : nextMidnight;
      const key = localDayKey(start);
      totals.set(key, (totals.get(key) || 0) + (segmentEnd - start) / 1000);
      start = segmentEnd;
    }
  }
  return totals;
}

function renderStrip(sessions) {
  const totals = perDaySeconds(sessions);
  const today = new Date();
  const days = [];
  for (let i = STRIP_DAYS - 1; i >= 0; i--) {
    const d = new Date(today.getFullYear(), today.getMonth(), today.getDate() - i);
    days.push({ date: d, seconds: totals.get(localDayKey(d)) || 0 });
  }
  const max = Math.max(3600, ...days.map((d) => d.seconds));
  const strip = document.getElementById("strip");
  const nodes = days.map((d) => {
    const col = el("div", null, "day");
    const bar = el("div", null, "bar");
    // Setting style via the CSSOM is allowed under style-src 'self'.
    bar.style.height = `${Math.round((d.seconds / max) * 100)}%`;
    col.title = `${d.date.toLocaleDateString()}: ${fmtDuration(d.seconds)}`;
    const barWrap = el("div", null, "bar-wrap");
    barWrap.appendChild(bar);
    col.appendChild(barWrap);
    col.appendChild(el("div", d.date.toLocaleDateString(undefined, { weekday: "short" }).slice(0, 2), "day-label"));
    return col;
  });
  strip.replaceChildren(...nodes);
}

function renderSummary(summary) {
  document.getElementById("total-playtime").textContent = fmtDuration(summary.total_playtime_seconds);
  document.getElementById("game-count").textContent = summary.games.length;

  const playing = document.getElementById("playing-now");
  if (summary.playing_now.length === 0) {
    playing.replaceChildren(el("li", "Nothing detected", "muted"));
  } else {
    playing.replaceChildren(
      ...summary.playing_now.map((p) => el("li", `${p.name} (since ${fmtTime(p.started_at)})`, "playing"))
    );
  }

  replaceRows(
    document.getElementById("games"),
    summary.games.map((g) => {
      let status = "";
      if (g.playing_now) status = "Playing now";
      else if (g.open_session_stale) status = "Open session (monitor not running?)";
      return row([g.name, fmtDuration(g.playtime_seconds), g.session_count, fmtTime(g.last_played), status]);
    })
  );
}

function renderSessions(data) {
  replaceRows(
    document.getElementById("sessions"),
    data.sessions.slice(0, 30).map((s) =>
      row([
        s.name,
        fmtTime(s.started_at),
        s.ended_at ? fmtTime(s.ended_at) : "(open)",
        fmtDuration(s.duration_seconds),
        s.end_reason || "",
      ])
    )
  );
  renderStrip(data.sessions);
}

async function getJson(url) {
  const res = await fetch(url, { cache: "no-store", credentials: "same-origin" });
  if (!res.ok) throw new Error(`${url}: HTTP ${res.status}`);
  return res.json();
}

async function refresh() {
  const status = document.getElementById("status");
  try {
    const [summary, sessions] = await Promise.all([
      getJson("/api/summary"),
      getJson(`/api/sessions?days=${STRIP_DAYS + 1}`),
    ]);
    renderSummary(summary);
    renderSessions(sessions);
    status.textContent = `Updated ${new Date().toLocaleTimeString()}`;
  } catch (err) {
    status.textContent = `Could not load data: ${err.message}`;
  }
}

refresh();
setInterval(refresh, REFRESH_MS);
