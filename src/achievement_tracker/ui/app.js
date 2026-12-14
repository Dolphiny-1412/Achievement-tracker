// Dashboard script. Sets DOM text only via textContent (never HTML string
// assignment), fetches only same-origin JSON, and sends the per-session
// X-CSRF-Token header on every POST /api/actions/* request.
"use strict";

const REFRESH_MS = 5000;
const TICK_MS = 1000;
const MAX_LOCAL_TICK_SECONDS = 15;
const STRIP_DAYS = 14;

const SOURCE_LABELS = {
  tracker_auto: "Tracker Auto",
  game_connector: "Connector",
  tracker_manual: "Manual",
  platform_import: "Platform Import",
  emulator: "Emulator",
  community: "Community",
  unknown: "Unknown",
};

const PLATFORM_LABELS = {
  steam: "Steam",
  psn: "PSN",
  retroachievements: "RetroAchievements",
  xbox: "Xbox",
  gog: "GOG",
};

const state = {
  csrfToken: null,
  activeTab: "overview",
  summary: null,
  sessions: null,
  achievements: null,
  achCatalog: [],
  achTotal: 0,
  achHasMore: false,
  achLoading: false,
  lastUnlockCount: -1,
  runningSuggestions: null,
  snapshotAtMs: 0,
  gameSearch: "",
  gameSort: "recent",
  gamesShown: 60,
  achGameFilter: "all",
  achPlatformFilter: "all",
  achSourceFilter: "all",
  achStatusFilter: "all",
  achSearch: "",
};

const ACH_PAGE_SIZE = 60;
const GAMES_PAGE_SIZE = 60;

const FOLDER_STORAGE_KEY = "achievement_tracker_extra_folder";

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (className) node.className = className;
  return node;
}

function fmtDuration(seconds) {
  const s = Math.max(0, Math.round(seconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  if (h) return `${h}h ${String(m).padStart(2, "0")}m ${String(sec).padStart(2, "0")}s`;
  if (m) return `${m}m ${String(sec).padStart(2, "0")}s`;
  return `${sec}s`;
}

function fmtProgressValue(value, unit) {
  if (unit === "seconds") return fmtDuration(value);
  return `${Math.round(value)} ${unit}`;
}

function fmtTime(iso) {
  if (!iso) return "-";
  return new Date(iso).toLocaleString();
}

function row(cells) {
  const tr = document.createElement("tr");
  for (const c of cells) {
    const td = document.createElement("td");
    if (c instanceof Node) td.appendChild(c);
    else td.textContent = String(c);
    tr.appendChild(td);
  }
  return tr;
}

function showToast(message, ok) {
  const toast = document.getElementById("toast");
  toast.textContent = message;
  toast.className = `toast ${ok ? "ok" : "err"}`;
}

function localDayKey(date) {
  return `${date.getFullYear()}-${date.getMonth() + 1}-${date.getDate()}`;
}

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

function liveExtraSeconds() {
  if (!state.summary || !state.summary.playing_now || state.summary.playing_now.length === 0) {
    return 0;
  }
  const elapsed = (Date.now() - state.snapshotAtMs) / 1000;
  return Math.max(0, Math.min(MAX_LOCAL_TICK_SECONDS, elapsed));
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
    bar.style.height = `${Math.round((d.seconds / max) * 100)}%`;
    col.title = `${d.date.toLocaleDateString()}: ${fmtDuration(d.seconds)}`;
    const barWrap = el("div", null, "bar-wrap");
    barWrap.appendChild(bar);
    col.appendChild(barWrap);
    col.appendChild(
      el("div", d.date.toLocaleDateString(undefined, { weekday: "short" }).slice(0, 2), "day-label")
    );
    return col;
  });
  strip.replaceChildren(...nodes);
}

function makeGameIconNode(iconUrl, gameName) {
  if (iconUrl) {
    const img = document.createElement("img");
    img.src = iconUrl;
    img.alt = "";
    img.loading = "lazy";
    img.className = "game-icon";
    return img;
  }
  const initial = (gameName || "?").trim().charAt(0).toUpperCase() || "?";
  return el("span", initial, "game-icon-fallback");
}

function renderOverview() {
  const summary = state.summary;
  if (!summary) return;

  const extra = liveExtraSeconds();
  const activeCount = summary.playing_now.length;
  const activeGameIds = new Set(summary.playing_now.map((p) => p.game_id));

  document.getElementById("mode-pill").textContent = `Mode: ${summary.mode || "installed"}`;
  const livePill = document.getElementById("live-pill");
  if (activeCount > 0) {
    livePill.textContent = `Playing (${activeCount})`;
    livePill.className = "pill live";
  } else {
    livePill.textContent = "Idle";
    livePill.className = "pill muted";
  }

  document.getElementById("total-playtime").textContent = fmtDuration(
    summary.total_playtime_seconds + extra * activeCount
  );
  document.getElementById("game-count").textContent = String(summary.games.length);
  const totalDefs = summary.total_definitions || 0;
  document.getElementById("unlock-count").textContent =
    totalDefs > 0
      ? `${summary.total_unlocks || 0} / ${totalDefs}`
      : String(summary.total_unlocks || 0);

  const gradeWrap = document.getElementById("trophy-grades");
  const grades = summary.trophy_grades || {};
  const gradeNodes = [];
  for (const [k, label] of [
    ["platinum", "Plat"],
    ["gold", "Gold"],
    ["silver", "Silver"],
    ["bronze", "Bronze"],
  ]) {
    if ((grades[k] || 0) > 0) {
      gradeNodes.push(el("span", `${label} ${grades[k]}`, `badge grade-${k}`));
    }
  }
  gradeWrap.replaceChildren(...gradeNodes);

  const playing = document.getElementById("playing-now");
  if (activeCount === 0) {
    playing.replaceChildren(el("li", "Nothing detected", "muted"));
  } else {
    playing.replaceChildren(
      ...summary.playing_now.map((p) => {
        const baseSec = (new Date(p.last_seen_at) - new Date(p.started_at)) / 1000;
        const li = el("li", null, "playing playing-row");
        li.appendChild(makeGameIconNode(p.icon, p.name));
        li.appendChild(el("span", `${p.name} — ${fmtDuration(baseSec + extra)}`));
        return li;
      })
    );
  }

  const needle = state.gameSearch.trim().toLowerCase();
  const filteredGames = summary.games.filter((g) => !needle || g.name.toLowerCase().includes(needle));
  filteredGames.sort((a, b) => {
    if (a.playing_now !== b.playing_now) return Number(b.playing_now) - Number(a.playing_now);
    if (state.gameSort === "unlocks") {
      return (b.unlock_count || 0) - (a.unlock_count || 0) || (b.achievement_total || 0) - (a.achievement_total || 0) || a.name.localeCompare(b.name);
    }
    if (state.gameSort === "playtime") {
      return (b.playtime_seconds || 0) - (a.playtime_seconds || 0) || a.name.localeCompare(b.name);
    }
    if (state.gameSort === "name") {
      return a.name.localeCompare(b.name);
    }
    // Default: recently played first, then most unlocks, then A-Z
    const la = a.last_played || "";
    const lb = b.last_played || "";
    if (la !== lb) return lb.localeCompare(la);
    if ((b.unlock_count || 0) !== (a.unlock_count || 0)) return (b.unlock_count || 0) - (a.unlock_count || 0);
    return a.name.localeCompare(b.name);
  });

  const shownGames = filteredGames.slice(0, state.gamesShown);
  const countNote = document.getElementById("games-count-note");
  countNote.textContent =
    filteredGames.length === summary.games.length
      ? `(${shownGames.length} of ${summary.games.length})`
      : `(${shownGames.length} of ${filteredGames.length} matching)`;

  const gameRows = shownGames.map((g) => {
    let status = "";
    if (g.playing_now) status = "Playing now";
    else if (g.open_session_stale) status = "Open session (monitor stopped?)";
    const pt = g.playtime_seconds + (activeGameIds.has(g.id) ? extra : 0);

    const nameCell = el("div", null, "game-cell");
    nameCell.appendChild(makeGameIconNode(g.icon, g.name));
    const link = el("button", g.name, "game-link");
    link.type = "button";
    link.addEventListener("click", () => openGameAchievements(g.id));
    nameCell.appendChild(link);
    for (const p of g.platforms || []) {
      if (PLATFORM_LABELS[p]) nameCell.appendChild(el("span", PLATFORM_LABELS[p], "badge"));
    }

    const uCount = g.unlock_count || 0;
    const tCount = g.achievement_total || 0;
    let achCell;
    if (tCount > 0) {
      const pct = Math.min(100, Math.round((uCount / tCount) * 100));
      achCell = el("div", null, "mini-progress");
      achCell.appendChild(el("div", `${uCount} / ${tCount} (${pct}%)`, "small"));
      const track = el("div", null, "progress-track");
      const fill = el("div", null, `progress-fill ${pct === 100 ? "done" : ""}`);
      fill.style.width = `${pct}%`;
      track.appendChild(fill);
      achCell.appendChild(track);
    } else {
      achCell = String(uCount);
    }

    return row([
      nameCell,
      fmtDuration(pt),
      g.session_count,
      achCell,
      fmtTime(g.last_played),
      status,
    ]);
  });
  if (gameRows.length === 0) {
    gameRows.push(row(["No matching games", "", "", "", "", ""]));
  }
  document.getElementById("games").replaceChildren(...gameRows);
  const moreGamesWrap = document.getElementById("games-more-wrap");
  const remainingGames = filteredGames.length - shownGames.length;
  moreGamesWrap.classList.toggle("hidden", remainingGames <= 0);
  if (remainingGames > 0) {
    document.getElementById("btn-games-more").textContent = `Show more games (${remainingGames} remaining)`;
  }

  if (state.sessions) {
    const sessRows = state.sessions.sessions.slice(0, 30).map((s) => {
      const isLive = !s.ended_at && activeGameIds.has(s.game_id);
      const dur = s.duration_seconds + (isLive ? extra : 0);
      return row([
        s.name,
        fmtTime(s.started_at),
        s.ended_at ? fmtTime(s.ended_at) : "(open)",
        fmtDuration(dur),
        s.end_reason || (isLive ? "live" : ""),
      ]);
    });
    if (sessRows.length === 0) {
      sessRows.push(row(["No sessions recorded yet", "", "", "", ""]));
    }
    document.getElementById("sessions").replaceChildren(...sessRows);
    renderStrip(state.sessions.sessions);
  }
}

function syncGameSelects() {
  if (!state.summary) return;
  const games = state.summary.games;

  const populate = (selectId, includeAll, includeGlobal, keepValue) => {
    const sel = document.getElementById(selectId);
    const prev = keepValue ? sel.value : null;
    const opts = [];
    if (includeAll) {
      const o = el("option", "All games");
      o.value = "all";
      opts.push(o);
    }
    if (includeGlobal) {
      const o = el("option", "Global (cross-game)");
      o.value = "global";
      opts.push(o);
    }
    for (const g of games) {
      const o = el("option", g.name);
      o.value = String(g.id);
      opts.push(o);
    }
    sel.replaceChildren(...opts);
    if (prev && opts.some((o) => o.value === prev)) {
      sel.value = prev;
    }
  };

  populate("ach-game-filter", true, true, true);
  populate("manual-ach-game", false, true, true);
  populate("rename-game-select", false, false, true);
}

function renderAchievements() {
  const data = state.achievements;
  if (!data) return;

  const items = state.achCatalog;
  const note = document.getElementById("ach-count-note");
  note.textContent = `(showing ${items.length} of ${state.achTotal})`;

  const unlockWrap = document.getElementById("unlock-list");
  if (items.length === 0) {
    unlockWrap.replaceChildren(el("p", "No achievements match this filter.", "muted"));
  } else {
    unlockWrap.replaceChildren(
      ...items.map((u) => {
        const isUnlocked = u.unlocked !== undefined ? u.unlocked : true;
        const card = el("div", null, `ach-card ${isUnlocked ? "unlocked" : "locked"}`);
        const head = el("div", null, "ach-head");
        if (u.icon) {
          const img = document.createElement("img");
          img.src = u.icon;
          img.alt = u.title;
          img.loading = "lazy";
          img.className = `ach-icon ${isUnlocked ? "" : "locked-img"}`;
          head.appendChild(img);
        }
        const body = el("div", null, "ach-body");
        body.appendChild(el("div", u.title, "ach-title"));
        const meta = el("div", null, "ach-meta");
        meta.appendChild(el("span", u.game_name || "Global", "badge"));
        meta.appendChild(
          el("span", SOURCE_LABELS[u.source] || u.source, `badge src-${u.source}`)
        );
        if (u.platform && PLATFORM_LABELS[u.platform]) {
          meta.appendChild(el("span", PLATFORM_LABELS[u.platform], "badge"));
        }
        if (u.grade) {
          meta.appendChild(el("span", u.grade.toUpperCase(), `badge grade-${u.grade}`));
        }
        if (isUnlocked && u.verification_level) {
          meta.appendChild(el("span", u.verification_level, "badge muted"));
        } else if (!isUnlocked) {
          meta.appendChild(el("span", "Locked", "badge muted"));
        }
        body.appendChild(meta);
        if (u.description) body.appendChild(el("div", u.description, "small muted"));
        if (isUnlocked && u.unlocked_at) {
          body.appendChild(el("div", `Unlocked ${fmtTime(u.unlocked_at)}`, "small muted"));
        }
        head.appendChild(body);
        card.appendChild(head);
        return card;
      })
    );
  }

  const moreWrap = document.getElementById("ach-more-wrap");
  const remaining = Math.max(0, state.achTotal - items.length);
  moreWrap.classList.toggle("hidden", !state.achHasMore || remaining <= 0);
  if (state.achHasMore && remaining > 0) {
    const btn = document.getElementById("btn-ach-more");
    btn.disabled = state.achLoading;
    btn.textContent = state.achLoading
      ? "Loading..."
      : `Load more (${remaining} remaining)`;
  }

  const progress = data.progress || [];
  const progWrap = document.getElementById("progress-list");
  if (progress.length === 0) {
    progWrap.replaceChildren(el("p", "Register a game to track Layer 1 rule progress.", "muted"));
  } else {
    const sorted = [...progress].sort((a, b) => Number(a.unlocked) - Number(b.unlocked) || b.fraction - a.fraction);
    progWrap.replaceChildren(
      ...sorted.slice(0, 60).map((p) => {
        const card = el("div", null, `ach-card ${p.unlocked ? "unlocked" : ""}`);
        card.appendChild(el("div", p.title, "ach-title"));
        const meta = el("div", null, "ach-meta");
        meta.appendChild(el("span", p.game_name || "Global", "badge"));
        meta.appendChild(el("span", p.unlocked ? "Unlocked" : `${Math.round(p.fraction * 100)}%`, "badge"));
        card.appendChild(meta);
        if (p.description) card.appendChild(el("div", p.description, "small muted"));
        const track = el("div", null, "progress-track");
        const fill = el("div", null, `progress-fill ${p.unlocked ? "done" : ""}`);
        fill.style.width = `${Math.round(p.fraction * 100)}%`;
        track.appendChild(fill);
        card.appendChild(track);
        card.appendChild(
          el("div", `${fmtProgressValue(p.current, p.unit)} / ${fmtProgressValue(p.target, p.unit)}`, "small muted")
        );
        return card;
      })
    );
  }
}

async function fetchAchievements({ append = false } = {}) {
  const offset = append ? state.achCatalog.length : 0;
  const params = new URLSearchParams();
  params.set("limit", String(ACH_PAGE_SIZE));
  params.set("offset", String(offset));
  if (state.achGameFilter !== "all") params.set("game_id", state.achGameFilter);
  if (state.achPlatformFilter !== "all") params.set("platform", state.achPlatformFilter);
  if (state.achSourceFilter !== "all") params.set("source", state.achSourceFilter);
  if (state.achStatusFilter !== "all") params.set("status", state.achStatusFilter);
  if (state.achSearch.trim()) params.set("q", state.achSearch.trim());

  state.achLoading = true;
  if (append) renderAchievements();
  try {
    const data = await getJson(`/api/achievements?${params.toString()}`);
    state.achievements = data;
    state.achCatalog = append ? state.achCatalog.concat(data.catalog || []) : (data.catalog || []);
    state.achTotal = data.catalog_total !== undefined ? data.catalog_total : state.achCatalog.length;
    state.achHasMore = Boolean(data.has_more);
  } finally {
    state.achLoading = false;
  }
  renderAchievements();
}

function switchTab(target) {
  state.activeTab = target;
  for (const b of document.querySelectorAll(".tab")) {
    b.classList.toggle("active", b.dataset.tab === target);
  }
  for (const panel of document.querySelectorAll(".tab-panel")) {
    panel.classList.toggle("hidden", panel.id !== `tab-${target}`);
  }
  if (target === "achievements" && !state.achievements) {
    fetchAchievements().catch((err) => showToast(err.message, false));
  }
  if (target === "manage") {
    loadPluginsStatus().catch(() => {});
  }
}

async function loadPluginsStatus() {
  const wrap = document.getElementById("plugin-list");
  if (!wrap) return;
  const data = await getJson("/api/plugins-status");
  const plugins = data.plugins || [];
  if (plugins.length === 0) {
    wrap.replaceChildren(el("p", "No plugins available.", "muted small"));
    return;
  }
  wrap.replaceChildren(
    ...plugins.map((p) => {
      const item = el("div", null, "plugin-row");
      const left = el("div", null, "ach-body");
      left.appendChild(el("div", p.name, "ach-title"));
      const meta = el("div", null, "ach-meta");
      meta.appendChild(el("span", p.enabled ? "Enabled" : "Disabled", `badge ${p.enabled ? "src-platform_import" : "muted"}`));
      if (p.secret_name) {
        meta.appendChild(
          el("span", p.secret_configured ? "Secret configured" : "Secret not set", "badge muted")
        );
      }
      left.appendChild(meta);
      item.appendChild(left);

      const btn = el("button", p.enabled ? "Disable" : "Enable", "btn");
      btn.type = "button";
      btn.addEventListener("click", async () => {
        btn.disabled = true;
        try {
          await postAction("/api/actions/toggle-plugin", {
            plugin_id: p.id,
            enabled: !p.enabled,
          });
          showToast(`${p.name} ${!p.enabled ? "enabled" : "disabled"}.`, true);
          await loadPluginsStatus();
        } catch (err) {
          btn.disabled = false;
          showToast(err.message, false);
        }
      });
      item.appendChild(btn);
      return item;
    })
  );
}

function openGameAchievements(gameId) {
  state.achGameFilter = String(gameId);
  const sel = document.getElementById("ach-game-filter");
  if (sel) sel.value = String(gameId);
  switchTab("achievements");
  fetchAchievements().catch((err) => showToast(err.message, false));
}

async function getJson(url) {
  const res = await fetch(url, { cache: "no-store", credentials: "same-origin" });
  if (!res.ok) throw new Error(`${url}: HTTP ${res.status}`);
  return res.json();
}

async function ensureCsrfToken() {
  if (!state.csrfToken) {
    const data = await getJson("/api/csrf");
    state.csrfToken = data.csrf_token;
  }
  return state.csrfToken;
}

async function postAction(url, body) {
  const token = await ensureCsrfToken();
  const res = await fetch(url, {
    method: "POST",
    credentials: "same-origin",
    headers: {
      "Content-Type": "application/json",
      "X-CSRF-Token": token,
    },
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({ error: `HTTP ${res.status}` }));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

async function refresh({ forceAchievements = false } = {}) {
  const status = document.getElementById("status");
  try {
    const [summary, sessions] = await Promise.all([
      getJson("/api/summary"),
      getJson(`/api/sessions?days=${STRIP_DAYS + 1}`),
    ]);
    const unlocksChanged = (summary.total_unlocks || 0) !== state.lastUnlockCount;
    state.lastUnlockCount = summary.total_unlocks || 0;
    state.summary = summary;
    state.sessions = sessions;
    state.snapshotAtMs = Date.now();
    syncGameSelects();
    renderOverview();
    if (state.activeTab === "achievements" && (forceAchievements || unlocksChanged || !state.achievements)) {
      await fetchAchievements();
    }
    status.textContent = `Synced ${new Date().toLocaleTimeString()} (local-only, CSRF enabled)`;
  } catch (err) {
    status.textContent = `Could not load data: ${err.message}`;
  }
}

function renderRunningSuggestions() {
  const wrap = document.getElementById("running-suggestions");
  if (state.runningSuggestions === null) {
    wrap.replaceChildren();
    return;
  }
  if (state.runningSuggestions.length === 0) {
    wrap.replaceChildren(el("p", "No unregistered running games detected right now.", "muted small"));
    return;
  }
  wrap.replaceChildren(
    ...state.runningSuggestions.map((s) => {
      const item = el("div", null, "suggest-row");
      const info = el("div", null, "suggest-info");
      info.appendChild(el("div", s.suggested_title, "ach-title"));
      const detail = `${s.process_name} · title via ${s.title_source} · ${s.install_dir || s.exe_path}`;
      info.appendChild(el("div", detail, "small muted"));
      item.appendChild(info);

      const btn = el("button", "Track Game", "btn primary");
      btn.type = "button";
      btn.addEventListener("click", async () => {
        btn.disabled = true;
        try {
          const res = await postAction("/api/actions/add-game", {
            name: s.suggested_title,
            install_dir: s.install_dir || null,
            exe_path: s.install_dir ? null : s.exe_path,
            with_helper_exclusions: Boolean(s.install_dir),
          });
          showToast(`Now tracking "${res.name}" — will appear in Playing now shortly!`, true);
          state.runningSuggestions = state.runningSuggestions.filter((x) => x !== s);
          renderRunningSuggestions();
          await refresh();
        } catch (err) {
          btn.disabled = false;
          showToast(err.message, false);
        }
      });
      item.appendChild(btn);
      return item;
    })
  );
}

async function detectRunningGames() {
  const folderInput = document.getElementById("extra-games-folder");
  const folder = folderInput.value.trim();
  try {
    if (folder) localStorage.setItem(FOLDER_STORAGE_KEY, folder);
    else localStorage.removeItem(FOLDER_STORAGE_KEY);
  } catch (_e) {
    // Ignore storage restrictions
  }
  const query = folder ? `?folder=${encodeURIComponent(folder)}` : "";
  const btn = document.getElementById("btn-detect-running");
  btn.disabled = true;
  try {
    const data = await getJson(`/api/running-suggestions${query}`);
    state.runningSuggestions = data.suggestions || [];
    renderRunningSuggestions();
    if (state.runningSuggestions.length > 0) {
      showToast(`Found ${state.runningSuggestions.length} unregistered running game(s).`, true);
    }
  } catch (err) {
    showToast(`Could not scan running games: ${err.message}`, false);
  } finally {
    btn.disabled = false;
  }
}

function wireEvents() {
  // Tabs
  for (const btn of document.querySelectorAll(".tab")) {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  }

  document.getElementById("game-search").addEventListener("input", (e) => {
    state.gameSearch = e.target.value;
    state.gamesShown = GAMES_PAGE_SIZE;
    renderOverview();
  });
  document.getElementById("game-sort").addEventListener("change", (e) => {
    state.gameSort = e.target.value;
    state.gamesShown = GAMES_PAGE_SIZE;
    renderOverview();
  });
  document.getElementById("btn-games-more").addEventListener("click", () => {
    state.gamesShown += GAMES_PAGE_SIZE;
    renderOverview();
  });

  const folderInput = document.getElementById("extra-games-folder");
  try {
    const saved = localStorage.getItem(FOLDER_STORAGE_KEY);
    if (saved) folderInput.value = saved;
  } catch (_e) {
    // Ignore storage restrictions
  }
  document.getElementById("btn-detect-running").addEventListener("click", detectRunningGames);

  const reloadAchievements = () => {
    fetchAchievements().catch((err) => showToast(err.message, false));
  };
  let searchTimer = null;
  document.getElementById("ach-search").addEventListener("input", (e) => {
    state.achSearch = e.target.value;
    clearTimeout(searchTimer);
    searchTimer = setTimeout(reloadAchievements, 180);
  });
  document.getElementById("ach-game-filter").addEventListener("change", (e) => {
    state.achGameFilter = e.target.value;
    reloadAchievements();
  });
  document.getElementById("ach-platform-filter").addEventListener("change", (e) => {
    state.achPlatformFilter = e.target.value;
    reloadAchievements();
  });
  document.getElementById("ach-source-filter").addEventListener("change", (e) => {
    state.achSourceFilter = e.target.value;
    reloadAchievements();
  });
  document.getElementById("ach-status-filter").addEventListener("change", (e) => {
    state.achStatusFilter = e.target.value;
    reloadAchievements();
  });
  document.getElementById("btn-ach-more").addEventListener("click", () => {
    fetchAchievements({ append: true }).catch((err) => showToast(err.message, false));
  });

  const runEvaluate = async () => {
    try {
      const res = await postAction("/api/actions/evaluate", {});
      showToast(
        res.unlocked_count > 0
          ? `Unlocked ${res.unlocked_count} new achievement(s)!`
          : "Evaluated rules: no new unlocks.",
        true
      );
      await refresh({ forceAchievements: true });
    } catch (err) {
      showToast(err.message, false);
    }
  };
  document.getElementById("btn-evaluate").addEventListener("click", runEvaluate);
  document.getElementById("btn-evaluate-manage").addEventListener("click", runEvaluate);

  document.getElementById("btn-backup").addEventListener("click", async () => {
    try {
      const res = await postAction("/api/actions/backup", {});
      const msg = `Backup created: ${res.filename} (${res.size_bytes} bytes)`;
      document.getElementById("backup-info").textContent = msg;
      showToast(msg, true);
    } catch (err) {
      showToast(err.message, false);
    }
  });

  const runLibraryScan = async (doAdd) => {
    const form = document.getElementById("form-scan-library");
    const fd = new FormData(form);
    const info = document.getElementById("scan-info");
    info.textContent = doAdd ? "Scanning and registering games..." : "Scanning...";
    try {
      const res = await postAction("/api/actions/scan-library", {
        steam: fd.get("steam") !== null,
        epic: fd.get("epic") !== null,
        folder: (fd.get("folder") || "").toString().trim() || null,
        add: doAdd,
        by_folder: true,
      });
      const msg = doAdd
        ? `Found ${res.found} game(s): registered ${res.added} new, ${res.already_registered} already tracked.`
        : `Preview found ${res.found} game(s) (${res.skipped} skipped). Click "Scan & Register" to add them.`;
      info.textContent = msg;
      showToast(msg, true);
      if (doAdd) await refresh({ forceAchievements: true });
    } catch (err) {
      info.textContent = err.message;
      showToast(err.message, false);
    }
  };
  document.getElementById("btn-scan-preview").addEventListener("click", () => runLibraryScan(false));
  document.getElementById("form-scan-library").addEventListener("submit", (e) => {
    e.preventDefault();
    runLibraryScan(true);
  });

  document.getElementById("btn-steam-local").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    const info = document.getElementById("sync-info");
    btn.disabled = true;
    info.textContent = "Reading local Steam appcache/stats files offline...";
    try {
      const res = await postAction("/api/actions/import-steam-local", {});
      const msg = `Local Steam sync: ${res.synced_games} game(s), ${res.definitions} achievements, ${res.newly_unlocked} newly unlocked (${res.already_unlocked} already unlocked).`;
      info.textContent = msg;
      showToast(msg, true);
      await refresh({ forceAchievements: true });
    } catch (err) {
      info.textContent = err.message;
      showToast(err.message, false);
    } finally {
      btn.disabled = false;
    }
  });

  document.getElementById("btn-sync-game-icons").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    const info = document.getElementById("sync-info");
    btn.disabled = true;
    info.textContent = "Extracting & caching game icons...";
    try {
      const res = await postAction("/api/actions/sync-game-icons", { offline: false });
      const totalNew =
        (res.extracted_exe || 0) +
        (res.from_steam_cache || 0) +
        (res.downloaded || 0) +
        (res.from_trophy_fallback || 0);
      const msg = `Game icons synced: ${totalNew} new (${res.already_set} already set, ${res.failed} missing).`;
      info.textContent = msg;
      showToast(msg, true);
      await refresh();
    } catch (err) {
      info.textContent = err.message;
      showToast(err.message, false);
    } finally {
      btn.disabled = false;
    }
  });

  document.getElementById("btn-sync-icons").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    const info = document.getElementById("sync-info");
    btn.disabled = true;
    info.textContent = "Caching missing achievement icons...";
    try {
      const res = await postAction("/api/actions/sync-icons", { limit: 200 });
      const msg = `Icons cached: ${res.downloaded} downloaded, ${res.already_cached} already cached, ${res.failed} failed.`;
      info.textContent = msg;
      showToast(msg, true);
      await refresh({ forceAchievements: true });
    } catch (err) {
      info.textContent = err.message;
      showToast(err.message, false);
    } finally {
      btn.disabled = false;
    }
  });

  document.getElementById("form-add-game").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    try {
      const res = await postAction("/api/actions/add-game", {
        name: fd.get("name"),
        process_name: fd.get("process_name") || null,
        install_dir: fd.get("install_dir") || null,
        exe_path: fd.get("exe_path") || null,
        alias: fd.get("alias") || null,
      });
      e.target.reset();
      showToast(`Added game "${res.name}" (id ${res.game_id})`, true);
      await refresh();
    } catch (err) {
      showToast(err.message, false);
    }
  });

  document.getElementById("form-manual-ach").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const rawGid = fd.get("game_id");
    try {
      const res = await postAction("/api/actions/manual-achievement", {
        game_id: rawGid === "global" ? null : Number(rawGid),
        title: fd.get("title"),
        description: fd.get("description") || null,
      });
      e.target.reset();
      showToast(
        res.created
          ? `Recorded manual achievement "${res.title}" (self_reported)`
          : `Achievement "${res.title}" was already unlocked.`,
        true
      );
      await refresh();
    } catch (err) {
      showToast(err.message, false);
    }
  });

  document.getElementById("form-rename-game").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    try {
      const res = await postAction("/api/actions/rename-game", {
        game_id: Number(fd.get("game_id")),
        new_name: fd.get("new_name"),
      });
      e.target.reset();
      showToast(`Renamed game to "${res.name}"`, true);
      await refresh();
    } catch (err) {
      showToast(err.message, false);
    }
  });
}

wireEvents();
ensureCsrfToken().catch(() => {});
const initialGame = new URLSearchParams(window.location.search).get("game");
if (initialGame && /^\d+$/.test(initialGame)) {
  state.achGameFilter = initialGame;
  switchTab("achievements");
}
refresh();
setInterval(refresh, REFRESH_MS);
setInterval(() => {
  if (liveExtraSeconds() > 0) renderOverview();
}, TICK_MS);
