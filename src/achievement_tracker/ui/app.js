// Dashboard script. Sets DOM text only via textContent (never HTML string
// assignment), fetches only same-origin JSON, and sends the per-session
// X-CSRF-Token header on every POST /api/actions/* request.
"use strict";

const REFRESH_MS = 5000;
const EVENTS_POLL_MS = 3000;
const POPUP_DURATION_MS = 6000;
const TICK_MS = 1000;
const MAX_LOCAL_TICK_SECONDS = 15;
const STRIP_DAYS = 91;
const ACH_PAGE_SIZE = 60;
const GAMES_PAGE_SIZE = 80;
const FOLDER_STORAGE_KEY = "achievement_tracker_extra_folder";
const THEME_STORAGE_KEY = "achievement_tracker_theme";
const ACCENT_STORAGE_KEY = "achievement_tracker_accent";
const VALID_THEMES = new Set([
  "dark-modern",
  "modern-minimalist",
  "collectors-edition",
  "retro-archive",
  "cozy-workspace",
  "subtle-futurism",
]);
const GAME_STATUS_LABELS = {
  playing: "Playing",
  completed: "Completed",
  backlog: "Backlog",
  on_hold: "On Hold",
  dropped: "Dropped",
};
const DEVICE_LIST = [
  ["pc", "PC"],
  ["ps5", "PS5"],
  ["ps4", "PS4"],
  ["ps3", "PS3"],
  ["psvita", "PS Vita"],
  ["xbox", "Xbox"],
  ["switch", "Switch"],
  ["steam_deck", "Steam Deck"],
  ["mobile", "Mobile"],
  ["retro", "Retro"],
];
const DEVICE_LABELS = Object.fromEntries(DEVICE_LIST);
const PLAYSTATION_DEVICES = new Set(["ps5", "ps4", "ps3", "psvita"]);

const SOURCE_LABELS = {
  tracker_auto: "Tracker Auto",
  game_connector: "Connector",
  tracker_manual: "Manual",
  platform_import: "Platform Import",
  emulator: "Emulator",
  community: "Community",
  unknown: "Unknown",
};

const SOURCE_BADGE_SHORT = {
  tracker_auto: "L1",
  game_connector: "MOD",
  tracker_manual: "MAN",
  platform_import: "ACH",
  emulator: "EMU",
};

const PLATFORM_LABELS = {
  steam: "Steam",
  psn: "PSN",
  xbox: "Xbox",
  epic: "Epic",
  gog: "GOG",
  retroachievements: "RA",
  ps4: "PS4",
  ps3: "PS3",
};

function appendPlatformTags(container, platforms, unlockedPlatforms) {
  const list = Array.isArray(platforms) ? platforms.filter(Boolean) : [];
  if (list.length === 0) return;
  const earnedSet = new Set(Array.isArray(unlockedPlatforms) ? unlockedPlatforms : []);
  const multi = list.length > 1;
  const wrap = el("span", null, "plat-tags");
  for (const raw of list) {
    const p = String(raw).toLowerCase();
    const label = PLATFORM_LABELS[p] || p.toUpperCase();
    const earned = earnedSet.has(p);
    const text = multi && earned ? `${label} ✓` : label;
    const tag = el("span", text, `badge plat-${p}${earned ? " plat-earned" : ""}`);
    tag.title = earned ? `Unlocked on ${label}` : `Available on ${label}`;
    wrap.appendChild(tag);
  }
  container.appendChild(wrap);
}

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
  lastMasteredCount: -1,
  runningSuggestions: null,
  snapshotAtMs: 0,
  gameSearch: "",
  gameSort: "recent",
  libFilter: "all",
  libDeviceFilter: "all",
  libStatusFilter: "all",
  libCollectionFilter: "all",
  gamesShown: GAMES_PAGE_SIZE,
  friends: [],
  selectedFriendId: null,
  friendCompare: null,
  timelineItems: [],
  timelineTotal: 0,
  timelinePlats: 0,
  timelineHasMore: false,
  timelineGrade: "all",
  timelineGame: "all",
  customSounds: { unlock: false, platinum: false },
  buildId: null,
  reloadPending: false,
  restarting: false,
  achGameFilter: "all",
  achPlatformFilter: "all",
  achSourceFilter: "all",
  achStatusFilter: "all",
  achGradeFilter: "all",
  achHiddenFilter: "all",
  achGroupFilter: "all",
  achSortFilter: "default",
  achSearch: "",
  collapsedGroups: new Set(),
  gameRuns: [],
  activeRunId: null,
  recapPeriod: "month",
  hoyolabZzz: null,
  startupEnabled: false,
  startupSupported: false,
  settings: {
    profile_name: "",
    theme: "dark-modern",
    accent_color: "",
    keep_revealed_spoilers: true,
    show_progress_bars: true,
    sound_enabled: true,
    sound_pack: "classic",
    sound_volume: 75,
    date_format: "dd/mm/yyyy",
    combine_platform_playtime: true,
    default_ach_sort: "default",
    notification_mode: "desktop",
    notification_position: "bottom-right",
    launch_mode: "app",
    discord_rpc_enabled: false,
    discord_app_id: "",
    screen_watcher_enabled: false,
    ra_username: "",
    game_folders: [],
  },
  revealedHiddenIds: new Set(),
  rehiddenIds: new Set(),
  showAllHidden: false,
  eventsCursor: null,
  popupQueue: [],
  popupActive: false,
  popupTimer: null,
  platinumRaf: null,
  modalAch: null,
  modalHintsMaxTier: 0,
  modalHiddenRevealed: false,
};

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

function fmtDate(val) {
  if (!val) return "-";
  const d = val instanceof Date ? val : new Date(val);
  if (Number.isNaN(d.getTime())) return "-";
  const dd = String(d.getDate()).padStart(2, "0");
  const mm = String(d.getMonth() + 1).padStart(2, "0");
  const yyyy = String(d.getFullYear());
  const fmt = (state.settings && state.settings.date_format) || "dd/mm/yyyy";
  if (fmt === "mm/dd/yyyy") return `${mm}/${dd}/${yyyy}`;
  if (fmt === "yyyy-mm-dd") return `${yyyy}-${mm}-${dd}`;
  return `${dd}/${mm}/${yyyy}`;
}

function fmtTime(iso) {
  if (!iso) return "-";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "-";
  return `${fmtDate(d)}, ${d.toLocaleTimeString()}`;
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

let _toastHideTimer = null;
function showToast(message, ok) {
  const toast = document.getElementById("toast");
  toast.textContent = message;
  toast.className = `toast ${ok ? "ok" : "err"}`;
  clearTimeout(_toastHideTimer);
  _toastHideTimer = setTimeout(() => {
    toast.classList.add("hidden");
  }, 6000);
}

function playUnlockSound(grade, packOverride, volOverride) {
  if (!packOverride && state.settings && state.settings.sound_enabled === false) return;
  const rawVol =
    typeof volOverride === "number"
      ? volOverride
      : (state.settings && typeof state.settings.sound_volume === "number" ? state.settings.sound_volume : 75);
  const clampedVol = Math.max(0, Math.min(100, rawVol));
  if (clampedVol <= 0) return;
  const masterGain = Math.pow(clampedVol / 100, 1.4);
  try {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    const g = String(grade || "").toLowerCase();
    const cs = state.customSounds || { unlock: false, platinum: false };
    const customSlot = g === "platinum" && cs.platinum ? "platinum" : cs.unlock ? "unlock" : null;
    if (customSlot) {
      fetch(`/api/custom-sound/${customSlot}`, { cache: "no-store", credentials: "same-origin" })
        .then((r) => (r.ok ? r.arrayBuffer() : null))
        .then((buf) => {
          if (!buf) return;
          const ctx = new AudioCtx();
          return ctx.decodeAudioData(buf).then((decoded) => {
            const src = ctx.createBufferSource();
            src.buffer = decoded;
            const gn = ctx.createGain();
            gn.gain.value = masterGain;
            src.connect(gn);
            gn.connect(ctx.destination);
            src.onended = () => ctx.close().catch(() => {});
            src.start(0);
          });
        })
        .catch(() => {});
      return;
    }
    const ctx = new AudioCtx();
    const now = ctx.currentTime;
    const pack = String(packOverride || (state.settings && state.settings.sound_pack) || "classic").toLowerCase();
    const packProfiles = {
      classic: { wave: null, pitch: 1.0, vol: 1.0 },
      playstation: { wave: "sine", pitch: 1.26, vol: 0.95 },
      xbox: { wave: "sine", pitch: 0.84, vol: 1.1 },
      retro: { wave: "square", pitch: 1.12, vol: 0.45 },
      soft: { wave: "sine", pitch: 0.92, vol: 0.6 },
    };
    const prof = packProfiles[pack] || packProfiles.classic;

    const tone = (freq, start, dur, vol, type = "triangle", attack = 0.015) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = prof.wave || type;
      osc.frequency.setValueAtTime(freq * prof.pitch, now + start);
      const scaledVol = Math.max(0.0002, vol * prof.vol * masterGain);
      gain.gain.setValueAtTime(0.0001, now + start);
      gain.gain.exponentialRampToValueAtTime(scaledVol, now + start + attack);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + start + dur);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + start);
      osc.stop(now + start + dur + 0.03);
    };

    if (g === "platinum") {
      // Extravagant Platinum Grand Fanfare (~2.4s): ceremonial bass + shimmering arpeggio + royal Maj9 chord
      tone(261.63, 0.0, 1.35, 0.09, "sine", 0.03);      // C4 warm foundation
      tone(392.0, 0.04, 1.35, 0.07, "triangle", 0.03);  // G4 fifth
      const cascade = [523.25, 659.25, 783.99, 987.77, 1046.5, 1318.51, 1567.98, 2093.0];
      cascade.forEach((f, i) => {
        tone(f, 0.06 + i * 0.075, 0.65, 0.075, "triangle", 0.012);
        tone(f * 2, 0.06 + i * 0.075, 0.35, 0.022, "sine", 0.01);
      });
      // Triumphant final royal chord swell (C5 + G5 + D6 + E6 + B6 + C7)
      const swellAt = 0.72;
      [523.25, 783.99, 1174.66, 1318.51, 1975.53, 2093.0].forEach((f, idx) => {
        tone(f, swellAt + idx * 0.02, 1.55, idx < 2 ? 0.07 : 0.048, idx % 2 === 0 ? "triangle" : "sine", 0.04);
      });
      // Crystal sparkle accents
      [2637.02, 3135.96, 4186.01].forEach((f, i) => {
        tone(f, 1.05 + i * 0.16, 0.45, 0.02, "sine", 0.008);
      });
      setTimeout(() => ctx.close().catch(() => {}), 2800);
      return;
    }

    if (g === "gold") {
      // Rich triumphant Gold fanfare (~1.0s): warm bass + 4-note brass/bell climb + shimmer
      tone(392.0, 0.0, 0.65, 0.06, "sine", 0.02);
      const goldNotes = [523.25, 659.25, 783.99, 1046.5];
      goldNotes.forEach((f, i) => {
        tone(f, i * 0.095, 0.55, 0.085, "triangle", 0.015);
        tone(f * 2, i * 0.095, 0.3, 0.024, "sine", 0.01);
      });
      tone(1318.51, 0.32, 0.62, 0.055, "sine", 0.02);
      setTimeout(() => ctx.close().catch(() => {}), 1300);
      return;
    }

    if (g === "silver") {
      // Bright crystalline Silver 3-note arpeggio (~0.65s)
      const silverNotes = [880.0, 1108.73, 1318.51];
      silverNotes.forEach((f, i) => {
        tone(f, i * 0.09, 0.42, 0.072, "triangle", 0.012);
        tone(f * 2, i * 0.09, 0.22, 0.018, "sine", 0.01);
      });
      setTimeout(() => ctx.close().catch(() => {}), 950);
      return;
    }

    if (g === "bronze") {
      // Warm earthy Bronze 2-note chime (~0.5s)
      tone(523.25, 0.0, 0.34, 0.075, "triangle", 0.015);
      tone(659.25, 0.11, 0.38, 0.07, "sine", 0.015);
      setTimeout(() => ctx.close().catch(() => {}), 750);
      return;
    }

    // Standard ungraded achievement chime (~0.4s)
    [587.33, 880.0].forEach((f, i) => {
      tone(f, i * 0.1, 0.3, 0.075, "triangle", 0.015);
    });
    setTimeout(() => ctx.close().catch(() => {}), 700);
  } catch {
    // Audio playback is optional and ignored if blocked by browser autoplay policy.
  }
}

function stopPlatinumParticles() {
  if (state.platinumRaf) {
    cancelAnimationFrame(state.platinumRaf);
    state.platinumRaf = null;
  }
  const canvas = document.getElementById("platinum-canvas");
  if (canvas) {
    const ctx = canvas.getContext("2d");
    if (ctx) ctx.clearRect(0, 0, canvas.width, canvas.height);
  }
}

function startPlatinumParticles() {
  stopPlatinumParticles();
  const canvas = document.getElementById("platinum-canvas");
  if (!canvas) return;
  if (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  canvas.width = window.innerWidth;
  canvas.height = window.innerHeight;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;

  const colors = ["#7ee7ff", "#e0f7ff", "#a78bfa", "#fde68a", "#ffffff", "#60a5fa"];
  const cx = canvas.width / 2;
  const cy = 115;
  const particles = [];
  for (let i = 0; i < 110; i++) {
    const angle = Math.random() * Math.PI * 2;
    const speed = 2.4 + Math.random() * 7.8;
    particles.push({
      x: cx + (Math.random() - 0.5) * 180,
      y: cy + (Math.random() - 0.5) * 40,
      vx: Math.cos(angle) * speed,
      vy: Math.sin(angle) * speed - 2.2,
      size: 3 + Math.random() * 5.5,
      color: colors[i % colors.length],
      rot: Math.random() * Math.PI * 2,
      vrot: (Math.random() - 0.5) * 0.22,
      life: 1.0,
      decay: 0.006 + Math.random() * 0.007,
      shape: i % 3 === 0 ? "star" : "rect",
    });
  }

  const tick = () => {
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    let alive = 0;
    for (const p of particles) {
      if (p.life <= 0) continue;
      alive++;
      p.x += p.vx;
      p.y += p.vy;
      p.vy += 0.095;
      p.vx *= 0.992;
      p.rot += p.vrot;
      p.life -= p.decay;
      if (p.life <= 0) continue;
      ctx.save();
      ctx.globalAlpha = Math.max(0, Math.min(1, p.life));
      ctx.translate(p.x, p.y);
      ctx.rotate(p.rot);
      ctx.fillStyle = p.color;
      if (p.shape === "star") {
        ctx.beginPath();
        for (let k = 0; k < 5; k++) {
          const a = (k * 2 * Math.PI) / 5 - Math.PI / 2;
          const r1 = p.size;
          const r2 = p.size * 0.45;
          ctx.lineTo(Math.cos(a) * r1, Math.sin(a) * r1);
          ctx.lineTo(Math.cos(a + Math.PI / 5) * r2, Math.sin(a + Math.PI / 5) * r2);
        }
        ctx.closePath();
        ctx.fill();
      } else {
        ctx.fillRect(-p.size / 2, -p.size / 3, p.size, p.size * 0.65);
      }
      ctx.restore();
    }
    if (alive > 0) {
      state.platinumRaf = requestAnimationFrame(tick);
    } else {
      state.platinumRaf = null;
    }
  };
  state.platinumRaf = requestAnimationFrame(tick);
}

function dismissUnlockPopup() {
  const box = document.getElementById("unlock-popup");
  const platStage = document.getElementById("platinum-stage");
  if (state.popupTimer) {
    clearTimeout(state.popupTimer);
    state.popupTimer = null;
  }
  if (box) box.classList.add("hidden");
  if (platStage) platStage.classList.add("hidden");
  stopPlatinumParticles();
  state.popupActive = false;
  if (state.popupQueue.length > 0) {
    setTimeout(drainUnlockPopupQueue, 260);
  }
}

function showPlatinumCelebration(evt) {
  const stage = document.getElementById("platinum-stage");
  const banner = document.getElementById("platinum-banner");
  if (!stage || !banner) return;
  state.popupActive = true;

  banner.replaceChildren();
  const crest = el("div", null, "platinum-crest");
  crest.appendChild(makeAchIconNode(evt.icon, evt.source || "platform_import", true, false));
  banner.appendChild(crest);

  const body = el("div", null, "platinum-body");
  body.appendChild(el("div", "★ PLATINUM TROPHY UNLOCKED · 100% MASTERY ★", "platinum-eyebrow"));
  body.appendChild(el("div", evt.title || "Platinum Trophy", "platinum-title"));
  body.appendChild(
    el(
      "div",
      evt.description || "You conquered every challenge. Truly legendary completion!",
      "platinum-praise"
    )
  );
  const meta = el("div", null, "unlock-popup-meta");
  meta.appendChild(el("span", evt.game_name || "Mastered Game", "badge"));
  meta.appendChild(el("span", "PLATINUM", "badge grade-platinum"));
  const evtPlats =
    Array.isArray(evt.platforms) && evt.platforms.length > 0
      ? evt.platforms
      : evt.platform
        ? [evt.platform]
        : [];
  appendPlatformTags(meta, evtPlats, evt.platform ? [evt.platform] : evtPlats);
  if (typeof evt.xp === "number" && evt.xp > 0) {
    meta.appendChild(el("span", `+${evt.xp} XP`, "badge xp-pill"));
  }
  body.appendChild(meta);
  banner.appendChild(body);

  const closeBtn = el("button", "×", "unlock-popup-close");
  closeBtn.type = "button";
  closeBtn.setAttribute("aria-label", "Dismiss Platinum celebration");
  closeBtn.addEventListener("click", dismissUnlockPopup);
  banner.appendChild(closeBtn);

  stage.classList.remove("hidden");
  startPlatinumParticles();
  playUnlockSound("platinum");
  state.popupTimer = setTimeout(dismissUnlockPopup, 8500);
}

function drainUnlockPopupQueue() {
  if (state.popupActive || state.popupQueue.length === 0) return;
  const evt = state.popupQueue.shift();
  const grade = evt.grade ? String(evt.grade).toLowerCase() : "";
  if (grade === "platinum") {
    showPlatinumCelebration(evt);
    return;
  }
  const box = document.getElementById("unlock-popup");
  if (!box) return;
  state.popupActive = true;

  const posCls = `pos-${(state.settings && state.settings.notification_position) || "bottom-right"}`;
  box.className = `unlock-popup ${posCls}${grade ? ` grade-${grade}` : ""}`;
  box.replaceChildren();
  box.appendChild(makeAchIconNode(evt.icon, evt.source, true, false));

  const body = el("div", null, "unlock-popup-body");
  const eyebrowText = grade
    ? `${grade.toUpperCase()} TROPHY UNLOCKED`
    : "ACHIEVEMENT UNLOCKED";
  body.appendChild(el("div", eyebrowText, "unlock-popup-eyebrow"));
  body.appendChild(el("div", evt.title || "Achievement Unlocked", "unlock-popup-title"));
  const popupDesc = evt.how_to_earn || evt.description;
  if (popupDesc) {
    body.appendChild(el("div", popupDesc, "small muted"));
  }
  const meta = el("div", null, "unlock-popup-meta");
  meta.appendChild(el("span", evt.game_name || "Global", "badge"));
  meta.appendChild(
    el("span", SOURCE_LABELS[evt.source] || evt.source || "Tracker", `badge src-${evt.source || "tracker_auto"}`)
  );
  const evtPlats =
    Array.isArray(evt.platforms) && evt.platforms.length > 0
      ? evt.platforms
      : evt.platform
        ? [evt.platform]
        : [];
  appendPlatformTags(meta, evtPlats, evt.platform ? [evt.platform] : evtPlats);
  if (grade) {
    meta.appendChild(el("span", grade.toUpperCase(), `badge grade-${grade}`));
  }
  if (typeof evt.xp === "number" && evt.xp > 0) {
    meta.appendChild(el("span", `+${evt.xp} XP`, "badge xp-pill"));
  }
  body.appendChild(meta);
  box.appendChild(body);

  const closeBtn = el("button", "×", "unlock-popup-close");
  closeBtn.type = "button";
  closeBtn.setAttribute("aria-label", "Dismiss unlock notification");
  closeBtn.addEventListener("click", dismissUnlockPopup);
  box.appendChild(closeBtn);

  playUnlockSound(grade);
  state.popupTimer = setTimeout(dismissUnlockPopup, POPUP_DURATION_MS);
}

function enqueueUnlockPopup(evt) {
  state.popupQueue.push(evt);
  drainUnlockPopupQueue();
}

async function pollLiveUnlockEvents() {
  try {
    if (!state.eventsCursor) {
      const init = await getJson("/api/v1/events?limit=1");
      state.eventsCursor = init.generated_at;
      return;
    }
    const q = encodeURIComponent(state.eventsCursor);
    const data = await getJson(`/api/v1/events?since=${q}&limit=10`);
    if (data.cursor) state.eventsCursor = data.cursor;
    const events = data.events || [];
    if (events.length > 0) {
      const mode = (state.settings && state.settings.notification_mode) || "desktop";
      if (mode === "web") {
        for (const evt of events.slice(0, 5)) {
          enqueueUnlockPopup(evt);
        }
      }
      refresh({ forceAchievements: true });
    }
  } catch {
    // Ignore transient poll hiccups.
  }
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

function classifyNaturalAspect(w, h) {
  if (!w || !h) return "square";
  const r = w / h;
  if (r >= 1.25) return "wide";
  if (r <= 0.8) return "tall";
  return "square";
}

function makeGameIconNode(iconUrl, gameName, hero, aspect) {
  const cleanAspect = aspect === "wide" || aspect === "tall" || aspect === "square" ? aspect : "square";
  if (iconUrl) {
    const img = document.createElement("img");
    img.src = iconUrl;
    img.alt = "";
    img.loading = hero ? "eager" : "lazy";
    img.decoding = "async";
    if (hero) {
      img.className = `hero-game-icon aspect-${cleanAspect}`;
      img.addEventListener("load", () => {
        const detected = classifyNaturalAspect(img.naturalWidth, img.naturalHeight);
        img.className = `hero-game-icon aspect-${detected}`;
      });
    } else {
      img.className = "game-icon";
    }
    return img;
  }
  const initial = (gameName || "?").trim().charAt(0).toUpperCase() || "?";
  return el("span", initial, hero ? "hero-game-icon-fallback" : "game-icon-fallback");
}

function makeAchIconNode(iconUrl, source, isUnlocked, small) {
  if (iconUrl) {
    const img = document.createElement("img");
    img.src = iconUrl;
    img.alt = "";
    img.loading = "lazy";
    img.className = `${small ? "ach-icon-sm" : "ach-icon"} ${isUnlocked ? "" : "locked-img"}`;
    return img;
  }
  const tag = SOURCE_BADGE_SHORT[source] || "ACH";
  return el(
    "span",
    tag,
    `${small ? "ach-icon-sm" : "ach-icon-fallback"} src-${source || "unknown"}`
  );
}

function renderGradePills(container, grades) {
  const nodes = [];
  for (const [k, label] of [
    ["platinum", "Plat"],
    ["gold", "Gold"],
    ["silver", "Silver"],
    ["bronze", "Bronze"],
  ]) {
    if ((grades && grades[k]) > 0) {
      nodes.push(el("span", `${label} ${grades[k]}`, `badge grade-${k}`));
    }
  }
  container.replaceChildren(...nodes);
}

function applyAccentColor(hex) {
  const clean = typeof hex === "string" && /^#[0-9a-fA-F]{6}$/.test(hex.trim()) ? hex.trim().toLowerCase() : "";
  const root = document.documentElement;
  if (clean) {
    const r = parseInt(clean.slice(1, 3), 16);
    const g = parseInt(clean.slice(3, 5), 16);
    const b = parseInt(clean.slice(5, 7), 16);
    root.style.setProperty("--accent", clean);
    root.style.setProperty("--accent-soft", `rgba(${r}, ${g}, ${b}, 0.16)`);
  } else {
    root.style.removeProperty("--accent");
    root.style.removeProperty("--accent-soft");
  }
  const picker = document.getElementById("set-accent-color");
  if (picker && clean) picker.value = clean;
  for (const sw of document.querySelectorAll(".accent-swatch")) {
    const preset = (sw.dataset.accentPreset || "").toLowerCase();
    sw.classList.toggle("active", preset === clean);
  }
  try {
    if (clean) localStorage.setItem(ACCENT_STORAGE_KEY, clean);
    else localStorage.removeItem(ACCENT_STORAGE_KEY);
  } catch {
    // Ignore storage restrictions
  }
  if (state.summary && state.summary.analytics) renderAnalytics();
}

function applyTheme(name) {
  const clean = VALID_THEMES.has(name) ? name : "dark-modern";
  if (clean === "dark-modern") {
    document.documentElement.removeAttribute("data-theme");
  } else {
    document.documentElement.dataset.theme = clean;
  }
  const setTheme = document.getElementById("set-theme");
  if (setTheme && setTheme.value !== clean) setTheme.value = clean;
  try {
    localStorage.setItem(THEME_STORAGE_KEY, clean);
  } catch {
    // Ignore storage restrictions
  }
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
    let lv = 0;
    if (d.seconds > 0) {
      const ratio = d.seconds / max;
      lv = ratio >= 0.75 ? 4 : ratio >= 0.45 ? 3 : ratio >= 0.18 ? 2 : 1;
    }
    const cell = el("span", null, `hm-cell lv-${lv}`);
    cell.title = `${fmtDate(d.date)}: ${d.seconds > 0 ? fmtDuration(d.seconds) : "No playtime"}`;
    return cell;
  });
  strip.replaceChildren(...nodes);
}

function updateSidebarFilterSummary() {
  const sum = document.getElementById("sidebar-filter-summary");
  if (!sum) return;
  let active = 0;
  if (state.gameSort !== "recent") active += 1;
  if (state.libDeviceFilter !== "all") active += 1;
  if (state.libStatusFilter !== "all") active += 1;
  if (state.libCollectionFilter !== "all") active += 1;
  sum.textContent = active > 0 ? `Sort & Filter (${active})` : "Sort & Filter";
  sum.classList.toggle("has-active", active > 0);
}

function updateAchMoreFiltersSummary() {
  const sum = document.getElementById("ach-more-filters-summary");
  if (!sum) return;
  let active = 0;
  if (state.achPlatformFilter !== "all") active += 1;
  if (state.achSourceFilter !== "all") active += 1;
  if (state.achGradeFilter !== "all") active += 1;
  if (state.achHiddenFilter !== "all") active += 1;
  sum.textContent = active > 0 ? `Filters (${active})` : "Filters";
  sum.classList.toggle("has-active", active > 0);
}

function renderSidebarLibrary() {
  const summary = state.summary;
  if (!summary) return;

  const colSel = document.getElementById("lib-collection-filter");
  if (colSel) {
    const cols = Array.isArray(summary.collections) ? summary.collections : [];
    const colOpts = [(() => { const o = el("option", "All collections"); o.value = "all"; return o; })()];
    for (const c of cols) {
      const cnt = Array.isArray(c.game_ids) ? c.game_ids.length : 0;
      const o = el("option", `${c.name} (${cnt})`);
      o.value = String(c.id);
      colOpts.push(o);
    }
    colSel.replaceChildren(...colOpts);
    if (state.libCollectionFilter !== "all" && !cols.some((c) => String(c.id) === state.libCollectionFilter)) {
      state.libCollectionFilter = "all";
    }
    colSel.value = state.libCollectionFilter;
  }

  updateSidebarFilterSummary();

  const hiddenChip = document.getElementById("chip-lib-hidden");
  if (hiddenChip) {
    const hCount = summary.hidden_count || 0;
    hiddenChip.textContent = hCount > 0 ? `Hidden (${hCount})` : "Hidden";
  }

  const needle = state.gameSearch.trim().toLowerCase();
  const filtered = summary.games.filter((g) => {
    const isHidden = Boolean(g.hidden);
    const isApp = (g.category || "game") === "app";
    if (state.libFilter === "hidden") {
      if (!isHidden) return false;
    } else {
      if (isHidden) return false;
      if (state.libFilter === "apps") {
        if (!isApp) return false;
      } else if (isApp) {
        return false;
      }
    }
    if (needle && !g.name.toLowerCase().includes(needle)) return false;
    if (state.libDeviceFilter !== "all") {
      const devs = g.devices || [];
      if (state.libDeviceFilter === "playstation") {
        if (!devs.some((d) => PLAYSTATION_DEVICES.has(d))) return false;
      } else if (!devs.includes(state.libDeviceFilter)) {
        return false;
      }
    }
    if (state.libStatusFilter !== "all" && (g.status || "") !== state.libStatusFilter) return false;
    if (state.libCollectionFilter !== "all") {
      const cids = Array.isArray(g.collection_ids) ? g.collection_ids : [];
      if (!cids.includes(Number(state.libCollectionFilter))) return false;
    }
    if (state.libFilter === "steam") return (g.platforms || []).includes("steam");
    if (state.libFilter === "psn") return (g.platforms || []).includes("psn");
    if (state.libFilter === "played") return (g.playtime_seconds || 0) > 0 || (g.unlock_count || 0) > 0;
    return true;
  });

  filtered.sort((a, b) => {
    if (a.playing_now !== b.playing_now) return Number(b.playing_now) - Number(a.playing_now);
    if (state.gameSort === "unlocks") {
      return (
        (b.unlock_count || 0) - (a.unlock_count || 0) ||
        (b.achievement_total || 0) - (a.achievement_total || 0) ||
        a.name.localeCompare(b.name)
      );
    }
    if (state.gameSort === "playtime") {
      return (b.playtime_seconds || 0) - (a.playtime_seconds || 0) || a.name.localeCompare(b.name);
    }
    if (state.gameSort === "rating") {
      const ra = typeof a.user_rating === "number" ? a.user_rating : -1;
      const rb = typeof b.user_rating === "number" ? b.user_rating : -1;
      return rb - ra || (b.playtime_seconds || 0) - (a.playtime_seconds || 0) || a.name.localeCompare(b.name);
    }
    if (state.gameSort === "name") {
      return a.name.localeCompare(b.name);
    }
    const la = a.last_played || "";
    const lb = b.last_played || "";
    if (la !== lb) return lb.localeCompare(la);
    if ((b.unlock_count || 0) !== (a.unlock_count || 0)) return (b.unlock_count || 0) - (a.unlock_count || 0);
    return a.name.localeCompare(b.name);
  });

  document.getElementById("sidebar-count").textContent = String(filtered.length);
  const shown = filtered.slice(0, state.gamesShown);
  const selectedId =
    state.activeTab === "achievements" && /^\d+$/.test(state.achGameFilter)
      ? state.achGameFilter
      : null;

  const listWrap = document.getElementById("sidebar-games");
  if (shown.length === 0) {
    const emptyMsg =
      state.libFilter === "hidden"
        ? "No hidden games. Open any game and click Hide Game to tuck it away here."
        : "No matching games.";
    listWrap.replaceChildren(el("p", emptyMsg, "muted small"));
  } else {
    listWrap.replaceChildren(
      ...shown.map((g) => {
        const isSelected = selectedId === String(g.id);
        const btn = el("button", null, `lib-item ${isSelected ? "selected" : ""}`);
        btn.type = "button";
        btn.appendChild(makeGameIconNode(g.sidebar_icon || g.icon, g.name, false));

        const body = el("div", null, "lib-item-body");
        body.appendChild(el("div", g.name, "lib-item-name"));

        const sub = el("div", null, "lib-item-sub");
        if (g.playing_now) {
          sub.appendChild(el("span", null, "live-dot"));
          const isConsole = g.playing_device && g.playing_device !== "PC";
          sub.appendChild(el("span", isConsole ? `Playing on ${g.playing_device}` : "Playing now", "playing"));
        } else if ((g.achievement_total || 0) > 0) {
          const pct = Math.min(100, Math.round(((g.unlock_count || 0) / g.achievement_total) * 100));
          sub.appendChild(el("span", `${g.unlock_count || 0}/${g.achievement_total} (${pct}%)`));
        } else if ((g.playtime_seconds || 0) > 0) {
          sub.appendChild(el("span", fmtDuration(g.playtime_seconds)));
        } else {
          sub.appendChild(el("span", (g.platforms || []).map((p) => PLATFORM_LABELS[p] || p).join(" · ") || "PC"));
        }
        if (g.status && GAME_STATUS_LABELS[g.status]) {
          sub.appendChild(el("span", GAME_STATUS_LABELS[g.status], `badge status-${g.status}`));
        }
        const gDevs = g.devices || [];
        if (gDevs.length > 0 && state.libDeviceFilter !== "all") {
          sub.appendChild(
            el("span", gDevs.map((d) => DEVICE_LABELS[d] || d).join(" · "), "muted")
          );
        }
        body.appendChild(sub);
        btn.appendChild(body);

        btn.addEventListener("click", () => openGameAchievements(g.id));
        if (state.libFilter === "hidden") {
          const wrap = el("div", null, "lib-item-row");
          wrap.appendChild(btn);
          const unhideBtn = el("button", "Unhide", "btn lib-unhide-btn");
          unhideBtn.type = "button";
          unhideBtn.title = `Restore "${g.name}" to your profile`;
          unhideBtn.addEventListener("click", async () => {
            try {
              const res = await postAction("/api/actions/set-game-hidden", {
                game_id: g.id,
                hidden: false,
              });
              showToast(`Restored "${res.name}" back to your profile.`, true);
              await refresh({ forceAchievements: true });
            } catch (err) {
              showToast(err.message, false);
            }
          });
          wrap.appendChild(unhideBtn);
          return wrap;
        }
        return btn;
      })
    );
  }

  const moreWrap = document.getElementById("games-more-wrap");
  const rem = filtered.length - shown.length;
  moreWrap.classList.toggle("hidden", rem <= 0);
  if (rem > 0) {
    document.getElementById("btn-games-more").textContent = `Show more (${rem} remaining)`;
  }
}

function renderOverview() {
  const summary = state.summary;
  if (!summary) return;

  const extra = liveExtraSeconds();
  const activeCount = summary.playing_now.length;
  const activePcCount = summary.playing_now.filter((p) => (p.source || "pc") === "pc").length;
  const activeGameIds = new Set(summary.playing_now.map((p) => p.game_id).filter((x) => x !== null && x !== undefined));

  const isConsoleDevice = (dev) => Boolean(dev && String(dev).toUpperCase() !== "PC");
  const formatPlayingLine = (p) => {
    if (p.status_text) return p.status_text;
    const pname = (summary.profile_name || (state.settings && state.settings.profile_name) || "").trim();
    const devPart = isConsoleDevice(p.device) ? ` on ${p.device}` : "";
    return pname ? `${pname} playing ${p.name}${devPart}` : `Playing ${p.name}${devPart}`;
  };

  const livePill = document.getElementById("live-pill");
  if (activeCount > 0) {
    const first = summary.playing_now[0];
    livePill.textContent =
      activeCount === 1
        ? (isConsoleDevice(first.device) ? `Playing on ${first.device}` : "Playing")
        : `Playing (${activeCount})`;
    livePill.title = summary.playing_now.map(formatPlayingLine).join(" · ");
    livePill.className = "pill live";
  } else {
    livePill.textContent = "Idle";
    livePill.title = "";
    livePill.className = "pill muted";
  }

  const ps = summary.profile_score;
  if (ps) {
    document.getElementById("xp-level").textContent = `Lv. ${ps.level}`;
    document.getElementById("xp-rank").textContent = ps.rank || "Explorer";
    document.getElementById("xp-total").textContent = `${(ps.total_xp || 0).toLocaleString()} XP`;
    document.getElementById("xp-mastery").textContent = `${ps.completed_games || 0} Mastered`;
    const pct = Math.max(0, Math.min(100, Math.round((ps.level_progress || 0) * 100)));
    document.getElementById("xp-bar-fill").style.width = `${pct}%`;
    document.getElementById("xp-next-note").textContent =
      `${(ps.xp_into_level || 0).toLocaleString()} / ${(ps.xp_for_next_level || 150).toLocaleString()} XP (${pct}%) to Level ${ps.level + 1}`;
  }

  document.getElementById("total-playtime").textContent = fmtDuration(
    summary.total_playtime_seconds + extra * activePcCount
  );
  const gCount = summary.game_count !== undefined ? summary.game_count : summary.games.length;
  document.getElementById("game-count").textContent = String(gCount);
  const wiz = document.getElementById("first-run-wizard");
  if (wiz) {
    let dismissed = false;
    try { dismissed = localStorage.getItem("at_setup_dismissed_v1") === "1"; } catch {}
    if (!dismissed && (gCount === 0 || state.wizardActive)) {
      state.wizardActive = true;
      wiz.classList.remove("hidden");
    } else if (dismissed || (gCount > 0 && !state.wizardActive)) {
      wiz.classList.add("hidden");
    }
  }
  const appNote = document.getElementById("app-count-note");
  if (appNote) {
    const aCount = summary.app_count || 0;
    const hCount = summary.hidden_count || 0;
    const noteParts = [];
    if (aCount > 0) noteParts.push(`${aCount} non-game app${aCount === 1 ? "" : "s"} separated`);
    if (hCount > 0) noteParts.push(`${hCount} hidden`);
    appNote.textContent = noteParts.join(" · ");
  }
  const totalDefs = summary.total_definitions || 0;
  document.getElementById("unlock-count").textContent =
    totalDefs > 0
      ? `${summary.total_unlocks || 0} / ${totalDefs}`
      : String(summary.total_unlocks || 0);
  renderGradePills(document.getElementById("trophy-grades"), summary.trophy_grades);

  // Prominent "Now Playing" hero banner
  const heroBanner = document.getElementById("now-playing-banner");
  const heroList = document.getElementById("playing-hero-list");
  heroBanner.classList.toggle("hidden", activeCount === 0);
  if (activeCount > 0) {
    heroList.replaceChildren(
      ...summary.playing_now.map((p) => {
        const baseSec = (new Date(p.last_seen_at) - new Date(p.started_at)) / 1000;
        const item = el("button", null, "playing-hero-item");
        item.type = "button";
        item.appendChild(makeGameIconNode(p.icon, p.name, false));
        const info = el("div", null, "ach-body");
        info.appendChild(el("div", formatPlayingLine(p), "playing-hero-name"));
        const subParts = [];
        if (isConsoleDevice(p.device)) subParts.push(p.device);
        subParts.push(fmtDuration(baseSec + extra));
        if (p.details) subParts.push(p.details);
        info.appendChild(el("div", subParts.join(" · "), "playing-hero-timer"));
        item.appendChild(info);
        if (p.game_id !== null && p.game_id !== undefined) {
          item.addEventListener("click", () => openGameAchievements(p.game_id));
        }
        return item;
      })
    );
  }

  const playing = document.getElementById("playing-now");
  if (activeCount === 0) {
    playing.replaceChildren(el("li", "Nothing detected", "muted"));
  } else {
    playing.replaceChildren(
      ...summary.playing_now.map((p) => {
        const baseSec = (new Date(p.last_seen_at) - new Date(p.started_at)) / 1000;
        const li = el("li", null, "playing playing-row");
        li.appendChild(makeGameIconNode(p.icon, p.name, false));
        li.appendChild(el("span", `${formatPlayingLine(p)} — ${fmtDuration(baseSec + extra)}`));
        return li;
      })
    );
  }

  const makeShelfCard = (u, extraTag) => {
    const isUnlocked = u.unlocked !== undefined ? Boolean(u.unlocked) : true;
    const masked = isHiddenMasked(u);
    const card = el("button", null, "recent-card");
    card.type = "button";
    card.appendChild(masked ? makeHiddenIconNode() : makeAchIconNode(u.icon, u.source, isUnlocked, true));
    const body = el("div", null, "recent-body");
    body.appendChild(el("div", masked ? hiddenPlaceholderTitle(u) : u.title, "recent-title"));
    const subParts = [u.game_name || "Global"];
    if (u.grade) subParts.push(u.grade.toUpperCase());
    if (extraTag) subParts.push(extraTag);
    body.appendChild(el("div", subParts.join(" · "), "small muted"));
    const previewDesc = masked ? null : (u.how_to_earn || u.description);
    if (previewDesc) {
      body.appendChild(el("div", previewDesc, "small muted recent-desc"));
    }
    const rPlats =
      Array.isArray(u.platforms) && u.platforms.length > 0
        ? u.platforms
        : u.platform
          ? [u.platform]
          : [];
    if (rPlats.length > 0) {
      const rMeta = el("div", null, "ach-meta");
      appendPlatformTags(rMeta, rPlats, u.unlocked_platforms || []);
      body.appendChild(rMeta);
    }
    card.appendChild(body);
    card.addEventListener("click", () => openAchievementModal(u));
    return card;
  };

  // Pinned Trophy Showcase
  const pinned = summary.pinned_showcase || [];
  const showcaseSec = document.getElementById("showcase-section");
  showcaseSec.classList.toggle("hidden", pinned.length === 0);
  if (pinned.length > 0) {
    document.getElementById("pinned-showcase").replaceChildren(
      ...pinned.map((u) =>
        makeShelfCard(
          u,
          typeof u.rarity_percent === "number" ? `${u.rarity_percent.toFixed(1)}%` : null
        )
      )
    );
  }

  // Currently Hunting Targets shelf
  const hunting = summary.hunting_targets || [];
  const huntSec = document.getElementById("hunting-section");
  if (huntSec) {
    huntSec.classList.toggle("hidden", hunting.length === 0);
    if (hunting.length > 0) {
      document.getElementById("hunting-targets-grid").replaceChildren(
        ...hunting.map((u) =>
          makeShelfCard(
            u,
            typeof u.rarity_percent === "number" ? `Hunting · ${u.rarity_percent.toFixed(1)}%` : "Hunting"
          )
        )
      );
    }
  }

  // Almost Platinum (1-5 Left) shelf
  const almostPlat = summary.almost_platinum || [];
  const almostSec = document.getElementById("almost-plat-section");
  if (almostSec) {
    almostSec.classList.toggle("hidden", almostPlat.length === 0);
    if (almostPlat.length > 0) {
      document.getElementById("almost-platinum-grid").replaceChildren(
        ...almostPlat.map((m) => {
          const card = el("button", null, "mastery-card");
          card.type = "button";
          const head = el("div", null, "mastery-head");
          head.appendChild(makeGameIconNode(m.icon, m.name, false));
          const info = el("div", null, "ach-body");
          info.appendChild(el("div", m.name, "recent-title"));
          info.appendChild(
            el(
              "div",
              `Only ${m.remaining} ${m.remaining === 1 ? "trophy" : "trophies"} left for Platinum!`,
              "small muted"
            )
          );
          head.appendChild(info);
          card.appendChild(head);
          const metaRow = el("div", null, "mastery-meta");
          metaRow.appendChild(el("span", `${m.unlock_count} / ${m.achievement_total} unlocked`));
          metaRow.appendChild(el("span", `${m.completion_percent}%`, "muted"));
          card.appendChild(metaRow);
          const track = el("div", null, "progress-track");
          const fill = el("div", null, "progress-fill done");
          fill.style.width = `${Math.min(100, Math.round(m.completion_percent))}%`;
          track.appendChild(fill);
          card.appendChild(track);
          card.addEventListener("click", () => openGameAchievements(m.id));
          return card;
        })
      );
    }
  }

  // Closest to 100% Mastery shelf
  const mastery = summary.closest_to_mastery || [];
  const masterySec = document.getElementById("mastery-section");
  masterySec.classList.toggle("hidden", mastery.length === 0);
  if (mastery.length > 0) {
    document.getElementById("closest-mastery").replaceChildren(
      ...mastery.map((m) => {
        const card = el("button", null, "mastery-card");
        card.type = "button";
        const head = el("div", null, "mastery-head");
        head.appendChild(makeGameIconNode(m.icon, m.name, false));
        const info = el("div", null, "ach-body");
        info.appendChild(el("div", m.name, "recent-title"));
        info.appendChild(
          el("div", `${m.remaining} left for +250 XP Mastery`, "small muted")
        );
        head.appendChild(info);
        card.appendChild(head);
        const metaRow = el("div", null, "mastery-meta");
        metaRow.appendChild(el("span", `${m.unlock_count} / ${m.achievement_total} unlocked`));
        metaRow.appendChild(el("span", `${m.completion_percent}%`, "muted"));
        card.appendChild(metaRow);
        const track = el("div", null, "progress-track");
        const fill = el("div", null, "progress-fill");
        fill.style.width = `${Math.min(100, Math.round(m.completion_percent))}%`;
        track.appendChild(fill);
        card.appendChild(track);
        card.addEventListener("click", () => openGameAchievements(m.id));
        return card;
      })
    );
  }

  // Rarest Unlocks shelf
  const rarest = summary.rarest_unlocks || [];
  const rarestSec = document.getElementById("rarest-section");
  rarestSec.classList.toggle("hidden", rarest.length === 0);
  if (rarest.length > 0) {
    document.getElementById("rarest-unlocks").replaceChildren(
      ...rarest.map((u) =>
        makeShelfCard(
          u,
          typeof u.rarity_percent === "number" ? `${u.rarity_percent.toFixed(1)}% rare` : null
        )
      )
    );
  }

  // Recent unlocks showcase
  const recent = summary.recent_unlocks || [];
  const recentSec = document.getElementById("recent-unlocks-section");
  recentSec.classList.toggle("hidden", recent.length === 0);
  if (recent.length > 0) {
    document.getElementById("recent-unlocks").replaceChildren(
      ...recent.map((u) => makeShelfCard(u, null))
    );
  }

  renderRecapCard();
  renderAnalytics();

  if (state.sessions) {
    const sessRows = state.sessions.sessions.slice(0, 30).map((s) => {
      const isLive = !s.ended_at && activeGameIds.has(s.game_id);
      const dur = s.duration_seconds + (isLive ? extra : 0);
      return row([
        s.name,
        fmtTime(s.started_at),
        s.ended_at ? fmtTime(s.ended_at) : isLive ? "Playing now" : "—",
        fmtDuration(dur),
      ]);
    });
    if (sessRows.length === 0) {
      sessRows.push(row(["No sessions recorded yet", "", "", ""]));
    }
    document.getElementById("sessions").replaceChildren(...sessRows);
    renderStrip(state.sessions.sessions);
  }

  renderSidebarLibrary();
  renderGameHero();
}

function renderGameHero() {
  const hero = document.getElementById("game-hero");
  const gameWrap = document.getElementById("ach-game-filter-wrap");
  const isSingleGame = Boolean(state.summary && /^\d+$/.test(state.achGameFilter));
  if (gameWrap) {
    gameWrap.classList.toggle("hidden", isSingleGame);
  }
  if (!isSingleGame) {
    hero.classList.add("hidden");
    return;
  }
  const gid = Number(state.achGameFilter);
  const game = state.summary.games.find((g) => g.id === gid);
  if (!game) {
    hero.classList.add("hidden");
    if (gameWrap) gameWrap.classList.remove("hidden");
    return;
  }
  hero.classList.remove("hidden");

  const extra = game.playing_now ? liveExtraSeconds() : 0;
  const backdrop = document.getElementById("game-hero-backdrop");
  if (backdrop) {
    if (game.hero_icon) {
      backdrop.src = game.hero_icon;
      backdrop.className = "game-hero-backdrop";
    } else if (game.icon) {
      backdrop.src = game.icon;
      backdrop.className = "game-hero-backdrop backdrop-soft";
    } else {
      backdrop.removeAttribute("src");
      backdrop.className = "game-hero-backdrop hidden";
    }
  }
  document
    .getElementById("game-hero-icon-wrap")
    .replaceChildren(makeGameIconNode(game.icon, game.name, true, game.icon_aspect));
  document.getElementById("game-hero-title").textContent = game.name;

  const platWrap = document.getElementById("game-hero-platforms");
  const platNodes = (game.platforms || []).map((p) =>
    el("span", PLATFORM_LABELS[p] || p.toUpperCase(), `badge plat-${p}`)
  );
  const activeDevLabels = (game.devices || [])
    .map((d) => DEVICE_LABELS[d] || d)
    .filter(Boolean);
  if (activeDevLabels.length > 0) {
    platNodes.push(el("span", activeDevLabels.join(" · "), "badge muted"));
  }
  if (game.status && GAME_STATUS_LABELS[game.status]) {
    platNodes.unshift(el("span", GAME_STATUS_LABELS[game.status], `badge status-${game.status}`));
  }
  if (typeof game.user_rating === "number" && game.user_rating >= 1 && game.user_rating <= 10) {
    platNodes.unshift(el("span", `★ ${game.user_rating}/10`, "badge rating-badge"));
  }
  if (game.category === "app") {
    platNodes.unshift(el("span", "App / Utility", "badge muted"));
  }
  if (game.hidden) {
    platNodes.unshift(el("span", "Hidden from profile", "badge muted"));
  }
  if (game.playing_now) {
    const isConsole = game.playing_device && String(game.playing_device).toUpperCase() !== "PC";
    platNodes.unshift(el("span", isConsole ? `Playing on ${game.playing_device}` : "Playing Now", "pill live"));
  }
  platWrap.replaceChildren(...platNodes);
  const statusSel = document.getElementById("game-hero-status");
  if (statusSel) statusSel.value = game.status || "";
  const catBtn = document.getElementById("btn-hero-category");
  if (catBtn) {
    catBtn.textContent = game.category === "app" ? "Move to Games" : "Mark as App";
    catBtn.dataset.nextCategory = game.category === "app" ? "game" : "app";
  }
  const hideBtn = document.getElementById("btn-hero-hide");
  if (hideBtn) {
    const isHid = Boolean(game.hidden);
    hideBtn.textContent = isHid ? "Unhide Game" : "Hide Game";
    hideBtn.classList.toggle("menu-item-danger", !isHid);
    hideBtn.dataset.nextHidden = isHid ? "false" : "true";
  }
  const unlinkBtn = document.getElementById("btn-hero-unlink-match");
  if (unlinkBtn) {
    const hasStoreMatch = (game.platforms || []).some((p) =>
      ["steam", "psn", "xbox", "epic", "gog", "retroachievements"].includes(String(p).toLowerCase())
    );
    unlinkBtn.classList.toggle("hidden", !hasStoreMatch);
  }
  const useSideIconBtn = document.getElementById("btn-hero-use-sidebar-icon");
  if (useSideIconBtn) {
    const canUseSide = Boolean(game.sidebar_icon && game.sidebar_icon !== game.icon);
    useSideIconBtn.classList.toggle("hidden", !canUseSide);
  }
  const clearBannerBtn = document.getElementById("btn-hero-clear-banner");
  if (clearBannerBtn) {
    clearBannerBtn.classList.toggle("hidden", !Boolean(game.hero_icon));
  }

  const statsWrap = document.getElementById("game-hero-stats");
  const statItem = (label, val) => {
    const span = el("span", null, "hero-stat");
    span.appendChild(el("strong", val));
    span.appendChild(document.createTextNode(` ${label}`));
    return span;
  };
  const statNodes = [
    statItem("playtime", fmtDuration((game.playtime_seconds || 0) + extra)),
    statItem(game.session_count === 1 ? "session" : "sessions", String(game.session_count || 0)),
  ];
  const bd = game.playtime_breakdown || {};
  const bdKeys = Object.keys(bd).filter((k) => Number(bd[k]) > 0);
  if (bdKeys.length > 0 && (bdKeys.length > 1 || bdKeys[0] !== "pc")) {
    const bdLabels = {
      psn: "PSN",
      steam: "Steam",
      epic: "Epic",
      xbox: "Xbox",
      gog: "GOG",
      switch: "Switch",
      save: "Save file",
      pc_local: "PC (local)",
      pc: "PC",
      other: "Other",
    };
    const parts = bdKeys.map((k) => `${bdLabels[k] || k.toUpperCase()} ${fmtDuration(bd[k])}`);
    statNodes.push(statItem("", `(${parts.join(" · ")})`));
  }
  if (game.last_played) {
    statNodes.push(statItem("last played", fmtTime(game.last_played)));
  }
  statsWrap.replaceChildren(...statNodes);

  const uCount = game.unlock_count || 0;
  const tCount = game.achievement_total || 0;
  const run = activeReplayRun();
  const displayUn = run ? (run.unlocked_ids || []).length : uCount;
  const pct = tCount > 0 ? Math.min(100, Math.round((displayUn / tCount) * 100)) : 0;
  document.getElementById("game-hero-completion-text").textContent = run
    ? `${displayUn} / ${tCount} re-unlocked in ${run.name} · Permanent: ${uCount}/${tCount} ✓`
    : tCount > 0
      ? `${uCount} / ${tCount} achievements unlocked`
      : `${uCount} achievements unlocked`;
  document.getElementById("game-hero-completion-pct").textContent = tCount > 0 ? `${pct}%` : "";
  const fill = document.getElementById("game-hero-progress-fill");
  fill.style.width = `${pct}%`;
  fill.className = `progress-fill ${pct === 100 && tCount > 0 ? "done" : ""}`;

  renderGradePills(document.getElementById("game-hero-grades"), game.trophy_grades);

  const heroNoteEl = document.getElementById("game-hero-note");
  if (heroNoteEl) {
    const noteText = String(game.user_notes || "").trim();
    heroNoteEl.textContent = noteText;
    heroNoteEl.classList.toggle("hidden", !noteText);
  }
  const reviewEditor = document.getElementById("hero-review-editor");
  const ratingPillsWrap = document.getElementById("game-hero-rating-pills");
  const notesInput = document.getElementById("game-hero-notes-input");
  if (reviewEditor && ratingPillsWrap) {
    const editorGameChanged = reviewEditor.dataset.gameId !== String(game.id);
    if (editorGameChanged || reviewEditor.classList.contains("hidden")) {
      reviewEditor.dataset.gameId = String(game.id);
      reviewEditor.dataset.selectedRating =
        typeof game.user_rating === "number" ? String(game.user_rating) : "";
      if (notesInput) notesInput.value = String(game.user_notes || "");
    }
    const selVal = reviewEditor.dataset.selectedRating || "";
    const pillNodes = [];
    for (let n = 1; n <= 10; n++) {
      const btn = el("button", String(n), `chip${selVal === String(n) ? " active" : ""}`);
      btn.type = "button";
      btn.title = `Rate ${n}/10`;
      btn.addEventListener("click", () => {
        reviewEditor.dataset.selectedRating = String(n);
        for (const child of ratingPillsWrap.querySelectorAll("button.chip")) {
          child.classList.toggle("active", child.textContent === String(n));
        }
      });
      pillNodes.push(btn);
    }
    const clrBtn = el("button", "Clear", "chip");
    clrBtn.type = "button";
    clrBtn.title = "Clear personal rating";
    clrBtn.addEventListener("click", () => {
      reviewEditor.dataset.selectedRating = "";
      for (const child of ratingPillsWrap.querySelectorAll("button.chip")) {
        child.classList.remove("active");
      }
    });
    pillNodes.push(clrBtn);
    ratingPillsWrap.replaceChildren(...pillNodes);
  }

  const devWrap = document.getElementById("game-hero-devices");
  if (devWrap) {
    const activeDevs = new Set(game.devices || []);
    devWrap.replaceChildren(
      ...DEVICE_LIST.map(([code, label]) => {
        const isOn = activeDevs.has(code);
        const btn = el("button", label, `chip${isOn ? " active" : ""}`);
        btn.type = "button";
        btn.title = isOn ? `Remove ${label} from played devices` : `Mark as played on ${label}`;
        btn.addEventListener("click", async () => {
          btn.disabled = true;
          const next = new Set(activeDevs);
          if (isOn) next.delete(code);
          else next.add(code);
          try {
            await postAction("/api/actions/set-game-devices", {
              game_id: game.id,
              devices: next.size > 0 ? Array.from(next) : null,
            });
            showToast(
              next.size > 0
                ? `Updated devices for "${game.name}".`
                : `Reset "${game.name}" to auto-detected devices.`,
              true
            );
            await refresh();
          } catch (err) {
            btn.disabled = false;
            showToast(err.message, false);
          }
        });
        return btn;
      })
    );
  }

  const colWrap = document.getElementById("game-hero-collections");
  if (colWrap) {
    const allCols = Array.isArray(state.summary && state.summary.collections)
      ? state.summary.collections
      : [];
    const activeColIds = new Set(Array.isArray(game.collection_ids) ? game.collection_ids : []);
    if (allCols.length === 0) {
      colWrap.replaceChildren(el("span", "No collections yet — click + New to create one.", "small muted"));
    } else {
      colWrap.replaceChildren(
        ...allCols.map((c) => {
          const isOn = activeColIds.has(c.id);
          const btn = el("button", null, `chip col-chip${isOn ? " active" : ""}`);
          btn.type = "button";
          btn.title = isOn ? `Remove "${game.name}" from ${c.name}` : `Add "${game.name}" to ${c.name}`;
          btn.appendChild(document.createTextNode(c.name));
          const delX = el("span", "×", "muted");
          delX.title = `Delete "${c.name}" collection`;
          delX.addEventListener("click", async (ev) => {
            ev.stopPropagation();
            if (!window.confirm(`Delete collection "${c.name}"? Your games will NOT be deleted.`)) return;
            try {
              await postAction("/api/actions/delete-collection", { collection_id: c.id });
              showToast(`Deleted collection "${c.name}".`, true);
              await refresh();
            } catch (err) {
              showToast(err.message, false);
            }
          });
          btn.appendChild(delX);
          btn.addEventListener("click", async () => {
            btn.disabled = true;
            const next = new Set(activeColIds);
            if (isOn) next.delete(c.id);
            else next.add(c.id);
            try {
              await postAction("/api/actions/set-game-collections", {
                game_id: game.id,
                collection_ids: Array.from(next),
              });
              showToast(
                isOn
                  ? `Removed "${game.name}" from "${c.name}".`
                  : `Added "${game.name}" to "${c.name}".`,
                true
              );
              await refresh();
            } catch (err) {
              btn.disabled = false;
              showToast(err.message, false);
            }
          });
          return btn;
        })
      );
    }
  }

  const hoyoBox = document.getElementById("game-hero-hoyolab");
  if (hoyoBox) {
    const lowName = String(game.name || "").toLowerCase();
    let hoyoKey = null;
    if (lowName.includes("zenless zone zero")) hoyoKey = "zzz";
    else if (lowName.includes("genshin impact")) hoyoKey = "genshin";
    else if (lowName.includes("honkai") && lowName.includes("star rail")) hoyoKey = "hsr";

    const hz = state.hoyolabZzz;
    const gamesMap = (hz && hz.games && typeof hz.games === "object") ? hz.games : {};
    let gData = hoyoKey ? (gamesMap[hoyoKey] || null) : null;
    if (!gData && hoyoKey === "zzz" && hz && hz.synced_at) {
      gData = hz;
    }
    const showHoyo = Boolean(hoyoKey && hz && ((gData && gData.synced_at) || hz.enabled));
    hoyoBox.classList.toggle("hidden", !showHoyo);
    if (showHoyo) {
      const titleEl = document.getElementById("game-hero-hoyolab-title");
      const statsEl = document.getElementById("game-hero-hoyolab-stats");
      if (titleEl) {
        titleEl.replaceChildren();
        titleEl.appendChild(el("strong", "HoYoLAB Battle Chronicle"));
        if (gData && gData.nickname) {
          const syncedTxt = gData.synced_at ? ` · Updated ${fmtDate(gData.synced_at)}` : "";
          titleEl.appendChild(
            el("span", ` · ${gData.nickname}${syncedTxt}`, "muted")
          );
        }
      }
      if (statsEl) {
        if (gData && gData.synced_at) {
          let pills = [];
          if (hoyoKey === "zzz") {
            pills = [
              `Inter-Knot Lv. ${gData.inter_knot_level || 0}`,
              `${(gData.achievement_count || 0).toLocaleString()} In-Game Achievements`,
              `${gData.agents_count || 0} Agents`,
              `${gData.bangboos_count || 0} Bangboos`,
              `${gData.active_days || 0} Active Days`,
            ];
          } else if (hoyoKey === "genshin") {
            pills = [
              `Adventure Rank ${gData.adventure_rank || 0}`,
              `${(gData.achievement_count || 0).toLocaleString()} In-Game Achievements`,
              `${gData.characters_count || 0} Characters`,
              ...(gData.spiral_abyss ? [`Spiral Abyss ${gData.spiral_abyss}`] : []),
              `${(gData.chests_count || 0).toLocaleString()} Chests`,
              `${gData.active_days || 0} Active Days`,
            ];
          } else if (hoyoKey === "hsr") {
            pills = [
              `Trailblaze Lv. ${gData.trailblaze_level || 0}`,
              `${(gData.achievement_count || 0).toLocaleString()} In-Game Achievements`,
              `${gData.characters_count || 0} Characters`,
              ...(gData.forgotten_hall ? [`Forgotten Hall ${gData.forgotten_hall}`] : []),
              `${gData.active_days || 0} Active Days`,
            ];
          }
          statsEl.replaceChildren(...pills.map((txt) => el("span", txt, "hero-hoyolab-stat")));
        } else {
          statsEl.replaceChildren(
            el("span", "Click Refresh Chronicle to load your HoYoLAB Battle Chronicle stats.", "small muted")
          );
        }
      }
    }
  }
}

function syncGameSelects() {
  if (!state.summary) return;
  const games = state.summary.games;

  const populate = (selectId, includeAll, includeGlobal, keepValue) => {
    const sel = document.getElementById(selectId);
    if (!sel) return;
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
      if (g.hidden && String(g.id) !== state.achGameFilter) continue;
      const o = el("option", g.hidden ? `${g.name} (Hidden)` : g.name);
      o.value = String(g.id);
      opts.push(o);
    }
    sel.replaceChildren(...opts);
    if (prev && opts.some((o) => o.value === prev)) {
      sel.value = prev;
    }
  };

  populate("ach-game-filter", true, true, true);
  populate("timeline-game-filter", true, false, true);
  populate("manual-ach-game", false, true, true);
  populate("rename-game-select", false, false, true);
  populate("merge-source-select", false, false, true);
  populate("merge-target-select", false, false, true);
  populate("watch-file-game", false, false, true);
  populate("hint-export-game", false, false, true);
  populate("playtime-game-select", false, false, true);

  const achSel = document.getElementById("ach-game-filter");
  if (achSel && state.achGameFilter) {
    achSel.value = state.achGameFilter;
  }
}

function isHiddenMasked(u) {
  if (!u || !u.is_hidden) return false;
  const isUnlocked = u.unlocked !== undefined ? Boolean(u.unlocked) : true;
  if (isUnlocked) return false; // Always automatically revealed once unlocked!
  if (state.showAllHidden) {
    return state.rehiddenIds.has(u.achievement_id);
  }
  return !state.revealedHiddenIds.has(u.achievement_id);
}

function toggleHiddenSpoiler(u) {
  if (!u || !u.achievement_id) return;
  const currentlyMasked = isHiddenMasked(u);
  if (currentlyMasked) {
    state.rehiddenIds.delete(u.achievement_id);
    state.revealedHiddenIds.add(u.achievement_id);
  } else {
    state.revealedHiddenIds.delete(u.achievement_id);
    if (state.showAllHidden) {
      state.rehiddenIds.add(u.achievement_id);
    }
  }
}

function hiddenPlaceholderTitle(u) {
  const plats = Array.isArray(u.platforms) ? u.platforms : (u.platform ? [u.platform] : []);
  return plats.includes("psn") || u.grade ? "Hidden Trophy" : "Hidden Achievement";
}

function formatEarnedHow(u) {
  if (!u || !(u.unlocked !== undefined ? Boolean(u.unlocked) : true)) return "";
  const v = String(u.verification_level || "").toLowerCase();
  const src = String(u.source || "").toLowerCase();
  const grade = String(u.grade || "").toLowerCase();
  if (v === "self_reported" || src === "tracker_manual") {
    return "Marked manually in tracker (Self-Reported · 0 XP)";
  }
  if (v === "rule_derived" && grade === "platinum") {
    return "Auto-earned Platinum via 100% verified completion";
  }
  if (src === "game_connector") {
    return "Detected from local watched file / connector";
  }
  if (src === "emulator") {
    const p = String(u.platform || "").toLowerCase();
    if (p === "ps4") return "Earned via PS4 (shadPS4) emulator";
    if (p === "ps3") return "Earned via PS3 (RPCS3) emulator";
    if (p === "retroachievements") return "Earned via RetroAchievements";
    return "Earned via emulator";
  }
  const earnedPlats =
    Array.isArray(u.unlocked_platforms) && u.unlocked_platforms.length > 0
      ? u.unlocked_platforms
      : u.platform
        ? [u.platform]
        : [];
  const names = earnedPlats
    .map((p) => {
      const k = String(p).toLowerCase();
      if (k === "psn") return "PlayStation (PSN)";
      if (k === "steam") return "Steam";
      if (k === "xbox") return "Xbox";
      if (k === "epic") return "Epic Games";
      if (k === "gog") return "GOG";
      return PLATFORM_LABELS[k] || k.toUpperCase();
    })
    .filter(Boolean);
  if (names.length > 0) {
    const noun = names.length === 1 && names[0].includes("PlayStation") ? "Verified trophy" : "Verified";
    return `Earned on ${names.join(" & ")} · ${noun}`;
  }
  return v ? `Verified (${v})` : "Unlocked";
}

function makeHiddenIconNode() {
  const box = el("span", "?", "ach-icon-masked");
  box.setAttribute("aria-hidden", "true");
  box.title = "Hidden achievement — artwork masked to prevent spoilers";
  return box;
}

function formatAchProgress(u) {
  const isUnlocked = u.unlocked !== undefined ? Boolean(u.unlocked) : true;
  const frac =
    typeof u.progress_fraction === "number"
      ? Math.max(0, Math.min(1, u.progress_fraction))
      : isUnlocked
        ? 1
        : 0;
  const pct = Math.round(frac * 100);
  if (u.progress_has_counter && typeof u.progress_target === "number" && u.progress_target > 1) {
    const cur = isUnlocked
      ? u.progress_target
      : Math.min(u.progress_target, Math.max(0, Number(u.progress_current || 0)));
    const curStr = Number.isInteger(cur) ? cur.toLocaleString() : cur.toFixed(1);
    const tgtStr = Number.isInteger(u.progress_target)
      ? u.progress_target.toLocaleString()
      : u.progress_target.toFixed(1);
    const unit = u.progress_unit ? ` ${u.progress_unit}` : "";
    return { pct, label: `${curStr} / ${tgtStr}${unit}`, done: isUnlocked || pct >= 100 };
  }
  return {
    pct: isUnlocked ? 100 : pct,
    label: isUnlocked ? "Completed" : "Not yet earned",
    done: isUnlocked,
  };
}

function activeReplayRun() {
  if (!/^\d+$/.test(state.achGameFilter) || !state.activeRunId) return null;
  const gid = Number(state.achGameFilter);
  return state.gameRuns.find((r) => r.id === state.activeRunId && r.game_id === gid) || null;
}

function renderRunsBar() {
  const bar = document.getElementById("game-runs-bar");
  const chipsWrap = document.getElementById("game-runs-chips");
  const actWrap = document.getElementById("game-runs-actions");
  if (!bar || !chipsWrap || !actWrap) return;
  const isSingleGame = /^\d+$/.test(state.achGameFilter);
  if (!isSingleGame || state.gameRuns.length === 0) {
    bar.classList.add("hidden");
    chipsWrap.replaceChildren();
    actWrap.replaceChildren();
    return;
  }
  bar.classList.remove("hidden");
  const gid = Number(state.achGameFilter);
  const game = state.summary && state.summary.games.find((g) => g.id === gid);
  const permUn = game ? (game.unlock_count || 0) : 0;
  const totalDef = game ? (game.achievement_total || 0) : 0;

  const chips = [];
  const allBtn = el(
    "button",
    `All-Time (${permUn}/${totalDef})`,
    `chip${state.activeRunId === null ? " active" : ""}`
  );
  allBtn.type = "button";
  allBtn.addEventListener("click", () => {
    state.activeRunId = null;
    renderRunsBar();
    renderGameHero();
    renderAchievements();
  });
  chips.push(allBtn);

  for (const r of state.gameRuns) {
    const rUn = (r.unlocked_ids || []).length;
    const statusDot = r.active ? "● " : "";
    const btn = el(
      "button",
      `${statusDot}${r.name} (${rUn}/${totalDef})`,
      `chip${state.activeRunId === r.id ? " active" : ""}`
    );
    btn.type = "button";
    btn.addEventListener("click", () => {
      state.activeRunId = r.id;
      renderRunsBar();
      renderGameHero();
      renderAchievements();
    });
    chips.push(btn);
  }
  chipsWrap.replaceChildren(...chips);

  const curRun = activeReplayRun();
  const acts = [];
  const newBtn = el("button", "+ New Run", "btn btn-tiny");
  newBtn.type = "button";
  newBtn.addEventListener("click", () => promptAndStartReplayRun(gid));
  acts.push(newBtn);

  if (curRun) {
    if (curRun.active) {
      const endBtn = el("button", "End Run", "btn btn-tiny");
      endBtn.type = "button";
      endBtn.addEventListener("click", async () => {
        endBtn.disabled = true;
        try {
          await postAction("/api/actions/end-run", { run_id: curRun.id });
          showToast(`Finished "${curRun.name}" — saved in your playthrough history.`, true);
          await loadGameRuns(gid);
        } catch (err) {
          endBtn.disabled = false;
          showToast(err.message, false);
        }
      });
      acts.push(endBtn);
    }
    const delBtn = el("button", "Delete Run", "btn btn-tiny");
    delBtn.type = "button";
    delBtn.addEventListener("click", async () => {
      if (!window.confirm(`Delete "${curRun.name}"? Your permanent All-Time unlocks and XP will NOT be touched.`)) {
        return;
      }
      delBtn.disabled = true;
      try {
        await postAction("/api/actions/delete-run", { run_id: curRun.id });
        state.activeRunId = null;
        showToast(`Deleted "${curRun.name}" (permanent unlocks untouched).`, true);
        await loadGameRuns(gid);
      } catch (err) {
        delBtn.disabled = false;
        showToast(err.message, false);
      }
    });
    acts.push(delBtn);
  }
  actWrap.replaceChildren(...acts);
}

async function loadGameRuns(gameId, { selectRunId = undefined } = {}) {
  try {
    const data = await getJson(`/api/games/${gameId}/runs`);
    if (String(gameId) !== state.achGameFilter) return;
    state.gameRuns = Array.isArray(data.runs) ? data.runs : [];
    if (selectRunId !== undefined) {
      state.activeRunId = selectRunId;
    } else if (state.activeRunId !== null && !state.gameRuns.some((r) => r.id === state.activeRunId)) {
      state.activeRunId = null;
    }
    renderRunsBar();
    renderGameHero();
    renderAchievements();
  } catch {
    state.gameRuns = [];
    state.activeRunId = null;
    renderRunsBar();
  }
}

async function promptAndStartReplayRun(gameId) {
  const nextNum = state.gameRuns.length + 2;
  const rawName = window.prompt(
    "Name this Replay Run (your permanent All-Time achievements, Platinum, and XP stay completely intact):",
    `Playthrough #${nextNum}`
  );
  if (rawName === null) return;
  try {
    const res = await postAction("/api/actions/start-run", {
      game_id: gameId,
      name: rawName.trim() || null,
    });
    const created = res.run;
    showToast(`Started "${created.name}"! Re-unlock achievements as you play — your All-Time progress stays safe.`, true);
    await loadGameRuns(gameId, { selectRunId: created.id });
  } catch (err) {
    showToast(err.message, false);
  }
}

function buildAchievementCard(u) {
  const run = activeReplayRun();
  const runUnlockedSet = run ? new Set(run.unlocked_ids || []) : null;
  const permUnlocked = u.unlocked !== undefined ? Boolean(u.unlocked) : true;
  const isUnlocked = run ? runUnlockedSet.has(u.achievement_id) : permUnlocked;
  const masked = run ? false : isHiddenMasked(u);
  const displayTitle = masked ? hiddenPlaceholderTitle(u) : u.title;
  const card = el(
    "div",
    null,
    `ach-card clickable ${isUnlocked ? "unlocked" : "locked"}${masked ? " spoiler-masked" : ""}`
  );
  card.tabIndex = 0;
  card.setAttribute("role", "button");
  card.setAttribute("aria-label", `Inspect achievement ${displayTitle || ""}`);
  card.addEventListener("click", () => openAchievementModal(u));
  card.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      openAchievementModal(u);
    }
  });
  const head = el("div", null, "ach-head");
  head.appendChild(masked ? makeHiddenIconNode() : makeAchIconNode(u.icon, u.source, isUnlocked, false));

  const body = el("div", null, "ach-body");
  body.appendChild(el("div", displayTitle, "ach-title"));
  const meta = el("div", null, "ach-meta");
  if (!/^\d+$/.test(state.achGameFilter)) {
    meta.appendChild(el("span", u.game_name || "Global", "badge"));
  }
  if (u.is_dlc) {
    const dlcBadge = el("span", "DLC", "badge dlc-badge");
    if (u.group_name) dlcBadge.title = u.group_name;
    meta.appendChild(dlcBadge);
  }
  meta.appendChild(el("span", SOURCE_LABELS[u.source] || u.source, `badge src-${u.source}`));
  const plats =
    Array.isArray(u.platforms) && u.platforms.length > 0
      ? u.platforms
      : u.platform
        ? [u.platform]
        : [];
  appendPlatformTags(meta, plats, u.unlocked_platforms || []);
  if (u.grade) {
    const gBadge = el("span", u.grade.toUpperCase(), `badge grade-${u.grade}`);
    if (u.grade_inferred) {
      gBadge.title = "Grade derived from global rarity (<10% Gold · <35% Silver · ≥35% Bronze)";
    }
    meta.appendChild(gBadge);
  }
  if (u.is_hidden) {
    meta.appendChild(el("span", "Hidden", "badge hidden-badge"));
  }
  if (u.missable) {
    const mBadge = el("span", "Missable", "badge missable-badge");
    mBadge.title = "Flagged as missable — check requirements before advancing past points of no return";
    meta.appendChild(mBadge);
  }
  if (!isUnlocked && u.hunting) {
    meta.appendChild(el("span", "Hunting ★", "badge hunting-badge"));
  }
  if (typeof u.rarity_percent === "number") {
    const pct = u.rarity_percent;
    const tier = pct < 5 ? "ultra" : pct < 15 ? "very-rare" : pct < 35 ? "rare" : "common";
    const label =
      pct < 5
        ? `Ultra Rare · ${pct.toFixed(1)}%`
        : pct < 15
          ? `Very Rare · ${pct.toFixed(1)}%`
          : pct < 35
            ? `Rare · ${pct.toFixed(1)}%`
            : `${pct.toFixed(1)}%`;
    meta.appendChild(el("span", label, `badge rarity-${tier}`));
  }
  const isSelfReported =
    isUnlocked && (u.verification_level === "self_reported" || u.source === "tracker_manual");
  if (isSelfReported) {
    meta.appendChild(el("span", "0 XP · Self-Reported", "badge xp-pill zero"));
  } else if (typeof u.xp === "number" && u.xp > 0) {
    meta.appendChild(
      el("span", isUnlocked ? `+${u.xp} XP` : `${u.xp} XP`, `badge xp-pill${isUnlocked ? "" : " locked"}`)
    );
  }
  if (run && permUnlocked) {
    meta.appendChild(el("span", "All-Time ✓", "badge alltime-badge"));
  }
  if (isUnlocked && u.verification_level && !isSelfReported && !run) {
    meta.appendChild(el("span", u.verification_level, "badge muted"));
  } else if (run && isUnlocked) {
    meta.appendChild(el("span", `Earned in ${run.name}`, "badge src-platform_import"));
  } else if (!isUnlocked) {
    meta.appendChild(el("span", run ? "Locked in run" : "Locked", "badge muted"));
  }
  body.appendChild(meta);
  if (masked) {
    body.appendChild(
      el(
        "div",
        "Hidden to avoid spoilers — click Reveal Spoiler to view, or unlock it in-game.",
        "small muted ach-spoiler-note"
      )
    );
  } else {
    if (u.description) {
      body.appendChild(el("div", u.description, "small muted"));
    }
    if (u.how_to_earn && u.how_to_earn !== u.description) {
      const howBox = el("div", null, "small ach-how-note");
      howBox.appendChild(el("span", isUnlocked ? "How earned:" : "How to earn:", "ach-how-label"));
      howBox.appendChild(document.createTextNode(u.how_to_earn));
      if (u.how_to_earn_source && u.how_to_earn_source !== "user") {
        howBox.appendChild(el("div", `Credit: ${u.how_to_earn_source}`, "ach-how-credit"));
      }
      body.appendChild(howBox);
    }
  }
  if (isUnlocked) {
    const howLine = formatEarnedHow(u);
    const timePart = u.unlocked_at ? ` · ${fmtTime(u.unlocked_at)}` : "";
    body.appendChild(el("div", `${howLine}${timePart}`, "small muted"));
  }
  if (!masked && (!state.settings || state.settings.show_progress_bars !== false)) {
    const prog = formatAchProgress(u);
    const pWrap = el("div", null, "ach-progress-wrap");
    const pHead = el("div", null, "ach-progress-head");
    pHead.appendChild(el("span", prog.label));
    pHead.appendChild(el("span", `${prog.pct}%`));
    pWrap.appendChild(pHead);
    const pTrack = el("div", null, "ach-progress-track");
    const pFill = el("div", null, `ach-progress-fill${prog.done ? " done" : ""}`);
    pFill.style.width = `${prog.pct}%`;
    pTrack.appendChild(pFill);
    pWrap.appendChild(pTrack);
    body.appendChild(pWrap);
  }
  if (run && u.achievement_id) {
    const act = el("div", null, "ach-actions");
    const runBtn = el("button", isUnlocked ? "Undo in Run" : "Re-Unlock", `btn btn-tiny${isUnlocked ? "" : " primary"}`);
    runBtn.type = "button";
    runBtn.title = isUnlocked
      ? `Undo this achievement in ${run.name} (never touches All-Time unlocks)`
      : `Re-unlock this achievement in ${run.name} (never duplicates XP or changes All-Time unlocks)`;
    runBtn.addEventListener("click", async (e) => {
      e.stopPropagation();
      runBtn.disabled = true;
      const nextUn = !isUnlocked;
      try {
        const res = await postAction("/api/actions/toggle-run-unlock", {
          run_id: run.id,
          achievement_id: u.achievement_id,
          unlocked: nextUn,
        });
        if (nextUn) {
          if (!run.unlocked_ids.includes(u.achievement_id)) run.unlocked_ids.push(u.achievement_id);
          if (res.platinum_awarded && !run.unlocked_ids.includes(res.platinum_awarded.achievement_id)) {
            run.unlocked_ids.push(res.platinum_awarded.achievement_id);
          }
          const mode = (state.settings && state.settings.notification_mode) || "desktop";
          if (mode === "web") {
            enqueueUnlockPopup({
              title: u.title,
              game_name: `${u.game_name || "Replay Run"} · ${run.name}`,
              description: u.description,
              source: u.source || "platform_import",
              grade: u.grade,
              xp: 0,
              icon: u.icon,
            });
            if (res.platinum_awarded) {
              enqueueUnlockPopup({
                title: res.platinum_awarded.title,
                game_name: `${u.game_name || "Replay Run"} · ${run.name}`,
                description: res.platinum_awarded.description || "Replay Run 100% Platinum!",
                source: "platform_import",
                grade: "platinum",
                xp: 0,
                icon: u.icon,
              });
            }
          }
          showToast(
            res.platinum_awarded
              ? `Re-unlocked "${u.title}" + Replay Platinum in ${run.name}!`
              : `Re-unlocked "${u.title}" in ${run.name}!`,
            true
          );
        } else {
          run.unlocked_ids = run.unlocked_ids.filter((id) => id !== u.achievement_id);
          showToast(`Removed "${u.title}" from ${run.name}.`, true);
        }
        renderRunsBar();
        renderGameHero();
        renderAchievements();
      } catch (err) {
        runBtn.disabled = false;
        showToast(err.message, false);
      }
    });
    act.appendChild(runBtn);
    body.appendChild(act);
  } else if (!isUnlocked && u.achievement_id) {
    const act = el("div", null, "ach-actions");
    if (u.is_hidden) {
      const revBtn = el("button", masked ? "Reveal Spoiler" : "Hide Spoiler", "btn btn-tiny");
      revBtn.type = "button";
      revBtn.title = masked
        ? "Reveal this hidden achievement's title, description, and icon"
        : "Hide this achievement's spoilers again";
      revBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        toggleHiddenSpoiler(u);
        renderAchievements();
      });
      act.appendChild(revBtn);
    }
    const huntBtn = el("button", u.hunting ? "Hunting ★" : "Hunt", `btn btn-tiny${u.hunting ? " primary" : ""}`);
    huntBtn.type = "button";
    huntBtn.title = u.hunting
      ? "Remove from Currently Hunting list"
      : "Pin to your Currently Hunting target list on Overview";
    huntBtn.addEventListener("click", async (e) => {
      e.stopPropagation();
      huntBtn.disabled = true;
      const nextH = !Boolean(u.hunting);
      try {
        await postAction("/api/actions/toggle-hunting", {
          achievement_id: u.achievement_id,
          hunting: nextH,
        });
        showToast(
          nextH
            ? `Added "${u.title}" to Currently Hunting.`
            : `Removed "${u.title}" from Currently Hunting.`,
          true
        );
        await refresh({ forceAchievements: true });
      } catch (err) {
        huntBtn.disabled = false;
        showToast(err.message, false);
      }
    });
    act.appendChild(huntBtn);
    const btn = el("button", "Unlock (0 XP)", "btn btn-tiny");
    btn.type = "button";
    btn.title = "Temporarily mark unlocked in your hub (self-reported, awards 0 XP)";
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      btn.disabled = true;
      try {
        await postAction("/api/actions/toggle-achievement", {
          achievement_id: u.achievement_id,
          unlocked: true,
        });
        showToast(`Marked "${u.title}" unlocked (Self-Reported · 0 XP).`, true);
        await refresh({ forceAchievements: true });
      } catch (err) {
        btn.disabled = false;
        showToast(err.message, false);
      }
    });
    act.appendChild(btn);
    body.appendChild(act);
  } else if (isSelfReported && u.achievement_id && u.verification_level === "self_reported") {
    const act = el("div", null, "ach-actions");
    const btn = el("button", "Undo", "btn btn-tiny");
    btn.type = "button";
    btn.title = "Revert this self-reported unlock back to Locked";
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      btn.disabled = true;
      try {
        await postAction("/api/actions/toggle-achievement", {
          achievement_id: u.achievement_id,
          unlocked: false,
        });
        showToast(`Reverted "${u.title}" back to Locked.`, true);
        await refresh({ forceAchievements: true });
      } catch (err) {
        btn.disabled = false;
        showToast(err.message, false);
      }
    });
    act.appendChild(btn);
    body.appendChild(act);
  }
  head.appendChild(body);
  card.appendChild(head);
  return card;
}

function renderHunterPanel() {
  const panel = document.getElementById("hunter-panel");
  const missWrap = document.getElementById("hunter-missable-wrap");
  const missRow = document.getElementById("hunter-missable-row");
  const sugWrap = document.getElementById("hunter-suggested-wrap");
  const sugRow = document.getElementById("hunter-suggested-row");
  if (!panel || !missWrap || !missRow || !sugWrap || !sugRow) return;
  const hs = state.achievements && state.achievements.hunter_summary;
  const isSingleGame = /^\d+$/.test(state.achGameFilter);
  if (!isSingleGame || !hs) {
    panel.classList.add("hidden");
    return;
  }
  const missables = Array.isArray(hs.missable_locked) ? hs.missable_locked : [];
  const suggested = Array.isArray(hs.suggested_next) ? hs.suggested_next : [];
  if (missables.length === 0 && suggested.length === 0) {
    panel.classList.add("hidden");
    return;
  }
  panel.classList.remove("hidden");
  const findFull = (aid) => state.achCatalog.find((x) => x.achievement_id === aid) || null;
  const makeChip = (item, extraCls) => {
    const full = findFull(item.achievement_id);
    const masked = full ? isHiddenMasked(full) : Boolean(item.is_hidden);
    const lbl = masked ? hiddenPlaceholderTitle(full || item) : item.title;
    const pctTxt = typeof item.rarity_percent === "number" ? ` · ${item.rarity_percent.toFixed(0)}%` : "";
    const btn = el("button", `${lbl}${pctTxt}`, `hunter-chip${extraCls ? ` ${extraCls}` : ""}`);
    btn.type = "button";
    btn.addEventListener("click", () => {
      if (full) openAchievementModal(full);
    });
    return btn;
  };
  missWrap.classList.toggle("hidden", missables.length === 0);
  if (missables.length > 0) {
    missRow.replaceChildren(...missables.slice(0, 6).map((m) => makeChip(m, "hunter-chip-missable")));
  }
  sugWrap.classList.toggle("hidden", suggested.length === 0);
  if (suggested.length > 0) {
    sugRow.replaceChildren(...suggested.slice(0, 4).map((s) => makeChip(s, "")));
  }
}

function renderAchievements() {
  const data = state.achievements;
  if (!data) return;

  renderGameHero();
  renderRunsBar();
  renderHunterPanel();
  renderSidebarLibrary();

  const items = state.achCatalog;
  const note = document.getElementById("ach-count-note");
  note.textContent = `(showing ${items.length} of ${state.achTotal})`;

  // Base Game vs DLC / Chapter filter bar when a single game has DLC groups
  const groupBar = document.getElementById("ach-group-bar");
  const groups = Array.isArray(data.groups) ? data.groups : [];
  const hasMultipleGroups = /^\d+$/.test(state.achGameFilter) && groups.length > 1;
  if (groupBar) {
    groupBar.classList.toggle("hidden", !hasMultipleGroups);
    if (hasMultipleGroups) {
      const totalUn = groups.reduce((acc, g) => acc + (g.unlocked || 0), 0);
      const totalAll = groups.reduce((acc, g) => acc + (g.total || 0), 0);
      const baseGrp = groups.find((g) => !g.is_dlc);
      const dlcGrps = groups.filter((g) => g.is_dlc);
      const dlcUn = dlcGrps.reduce((acc, g) => acc + (g.unlocked || 0), 0);
      const dlcAll = dlcGrps.reduce((acc, g) => acc + (g.total || 0), 0);

      const makeChip = (val, label) => {
        const b = el("button", label, `chip${state.achGroupFilter === val ? " active" : ""}`);
        b.type = "button";
        b.addEventListener("click", () => {
          state.achGroupFilter = val;
          fetchAchievements().catch((err) => showToast(err.message, false));
        });
        return b;
      };

      const chips = [makeChip("all", `All (${totalUn}/${totalAll})`)];
      if (baseGrp) {
        chips.push(makeChip("base", `Base Game (${baseGrp.unlocked}/${baseGrp.total})`));
      }
      if (dlcAll > 0) {
        chips.push(makeChip("dlc", `DLC & Chapters (${dlcUn}/${dlcAll})`));
      }
      for (const dg of dlcGrps) {
        chips.push(makeChip(dg.id, `${dg.name} (${dg.unlocked}/${dg.total})`));
      }
      groupBar.replaceChildren(...chips);
    } else {
      groupBar.replaceChildren();
    }
  }

  const unlockWrap = document.getElementById("unlock-list");
  if (items.length === 0) {
    unlockWrap.className = "ach-grid";
    unlockWrap.replaceChildren(el("p", "No achievements match this filter.", "muted"));
  } else if (hasMultipleGroups && state.achSortFilter === "default") {
    // Group visually into Base Game + each DLC / Chapter section with per-section progress bar!
    unlockWrap.className = "ach-groups-container";
    const bucketMap = new Map();
    for (const u of items) {
      const gidKey = u.group_id || "default";
      if (!bucketMap.has(gidKey)) {
        bucketMap.set(gidKey, {
          id: gidKey,
          name: u.group_name || (u.is_dlc ? `DLC ${gidKey}` : "Base Game"),
          is_dlc: Boolean(u.is_dlc),
          items: [],
        });
      }
      bucketMap.get(gidKey).items.push(u);
    }
    const sections = [];
    for (const grp of bucketMap.values()) {
      const secKey = `${state.achGameFilter}:${grp.id}`;
      const collapsed = state.collapsedGroups.has(secKey);
      const sec = el("div", null, "ach-group-section");
      const unCount = grp.items.filter((x) => x.unlocked !== false).length;
      const totCount = grp.items.length;
      const pct = totCount > 0 ? Math.round((unCount / totCount) * 100) : 0;

      const hdr = el("button", null, "ach-group-header");
      hdr.type = "button";
      const left = el("div", null, "ach-group-title-row");
      left.appendChild(el("span", collapsed ? "▸" : "▾", "muted"));
      left.appendChild(
        el("span", grp.is_dlc ? "DLC" : "BASE GAME", `badge ${grp.is_dlc ? "dlc-badge" : "base-badge"}`)
      );
      left.appendChild(el("span", grp.name, "ach-group-title"));
      hdr.appendChild(left);

      const right = el("div", null, "ach-group-stats");
      right.appendChild(el("span", `${unCount} / ${totCount} (${pct}%)`));
      const bar = el("div", null, "ach-group-mini-bar");
      const fill = el("div", null, `ach-progress-fill${pct === 100 ? " done" : ""}`);
      fill.style.width = `${pct}%`;
      bar.appendChild(fill);
      right.appendChild(bar);
      hdr.appendChild(right);

      hdr.addEventListener("click", () => {
        if (state.collapsedGroups.has(secKey)) state.collapsedGroups.delete(secKey);
        else state.collapsedGroups.add(secKey);
        renderAchievements();
      });
      sec.appendChild(hdr);

      if (!collapsed) {
        const grid = el("div", null, "ach-grid");
        grid.replaceChildren(...grp.items.map(buildAchievementCard));
        sec.appendChild(grid);
      }
      sections.push(sec);
    }
    unlockWrap.replaceChildren(...sections);
  } else {
    unlockWrap.className = "ach-grid";
    unlockWrap.replaceChildren(...items.map(buildAchievementCard));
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

async function postAction(url, body, _retried = false) {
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
  if (res.status === 403 && !_retried && /csrf/i.test(String(data.error || ""))) {
    state.csrfToken = null;
    return postAction(url, body, true);
  }
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

async function fetchAchievements({ append = false } = {}) {
  const offset = append ? state.achCatalog.length : 0;
  const isSingleGame = /^\d+$/.test(state.achGameFilter);
  const params = new URLSearchParams();
  params.set("limit", String(isSingleGame ? 500 : ACH_PAGE_SIZE));
  params.set("offset", String(offset));
  if (state.achGameFilter !== "all") params.set("game_id", state.achGameFilter);
  if (state.achPlatformFilter !== "all") params.set("platform", state.achPlatformFilter);
  if (state.achSourceFilter !== "all") params.set("source", state.achSourceFilter);
  if (state.achStatusFilter !== "all") params.set("status", state.achStatusFilter);
  if (state.achGradeFilter !== "all") params.set("grade", state.achGradeFilter);
  if (state.achHiddenFilter !== "all") params.set("hidden", state.achHiddenFilter);
  if (isSingleGame && state.achGroupFilter !== "all") params.set("group", state.achGroupFilter);
  if (state.achSortFilter !== "default") params.set("sort", state.achSortFilter);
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

function closeAchievementModal() {
  const closingAch = state.modalAch;
  state.modalAch = null;
  state.modalHintsMaxTier = 0;
  state.modalHiddenRevealed = false;
  const backdrop = document.getElementById("ach-modal-backdrop");
  if (backdrop) backdrop.classList.add("hidden");
  const hintForm = document.getElementById("form-modal-hint");
  if (hintForm) hintForm.classList.add("hidden");
  const howForm = document.getElementById("form-modal-how");
  if (howForm) howForm.classList.add("hidden");
  if (
    closingAch &&
    closingAch.is_hidden &&
    !closingAch.unlocked &&
    state.settings &&
    state.settings.keep_revealed_spoilers === false
  ) {
    state.revealedHiddenIds.delete(closingAch.achievement_id);
    if (state.showAllHidden) {
      state.rehiddenIds.add(closingAch.achievement_id);
    }
    renderAchievements();
  }
}

function renderModalHints(view) {
  const listWrap = document.getElementById("ach-modal-hints-list");
  const ctrlWrap = document.getElementById("ach-modal-hints-controls");
  if (!listWrap || !ctrlWrap) return;

  const hints = view.hints || [];
  const avail = view.available_tiers || [];
  const revealed = view.revealed_max_tier || 0;

  if (hints.length === 0) {
    if (avail.length > 0) {
      listWrap.replaceChildren(
        el("p", `${avail.length} spoiler-free hint tier(s) available — reveal one step at a time.`, "small muted")
      );
    } else {
      listWrap.replaceChildren(
        el("p", "No hints saved for this achievement yet. Add a personal spoiler-free tip anytime.", "small muted")
      );
    }
  } else {
    listWrap.replaceChildren(
      ...hints.map((h) => {
        const box = el("div", null, "hint-item");
        box.appendChild(el("div", `Tier ${h.tier} · ${h.label}`, "ach-modal-label"));
        box.appendChild(el("div", h.text, "small"));
        return box;
      })
    );
  }

  const nextTier = avail.find((t) => t > revealed);
  ctrlWrap.replaceChildren();
  if (nextTier !== undefined) {
    const btn = el("button", `Reveal Tier ${nextTier} Hint`, "btn btn-tiny primary");
    btn.type = "button";
    btn.addEventListener("click", () => {
      loadModalHints(view.achievement_id, nextTier);
    });
    ctrlWrap.appendChild(btn);
  }
}

async function loadModalHints(achievementId, maxTier) {
  if (!achievementId) return;
  const listWrap = document.getElementById("ach-modal-hints-list");
  try {
    const view = await getJson(`/api/achievements/${achievementId}/hints?max_tier=${maxTier}`);
    if (!state.modalAch || state.modalAch.achievement_id !== achievementId) return;
    state.modalHintsMaxTier = view.revealed_max_tier || 0;
    renderModalHints(view);
  } catch (err) {
    if (listWrap) listWrap.replaceChildren(el("p", `Could not load hints: ${err.message}`, "small muted"));
  }
}

function renderAchievementModal() {
  const u = state.modalAch;
  if (!u) return;
  const isUnlocked = u.unlocked !== undefined ? Boolean(u.unlocked) : true;
  const isSelfReported =
    isUnlocked && (u.verification_level === "self_reported" || u.source === "tracker_manual");
  const maskHidden = Boolean(isHiddenMasked(u));

  document
    .getElementById("ach-modal-icon")
    .replaceChildren(maskHidden ? makeHiddenIconNode() : makeAchIconNode(u.icon, u.source, isUnlocked, false));
  document.getElementById("ach-modal-game").textContent = u.game_name || "Global Achievement";
  document.getElementById("ach-modal-title").textContent = maskHidden
    ? hiddenPlaceholderTitle(u)
    : u.title || "Achievement";

  const badges = document.getElementById("ach-modal-badges");
  badges.replaceChildren();
  badges.appendChild(
    el("span", SOURCE_LABELS[u.source] || u.source || "Tracker", `badge src-${u.source || "unknown"}`)
  );
  const plats =
    Array.isArray(u.platforms) && u.platforms.length > 0
      ? u.platforms
      : u.platform
        ? [u.platform]
        : [];
  appendPlatformTags(badges, plats, u.unlocked_platforms || []);
  if (u.grade) {
    const gBadge = el("span", u.grade.toUpperCase(), `badge grade-${u.grade}`);
    if (u.grade_inferred) {
      gBadge.title = "Grade derived from global rarity (<10% Gold · <35% Silver · ≥35% Bronze)";
    }
    badges.appendChild(gBadge);
  }
  if (isSelfReported) {
    badges.appendChild(el("span", "0 XP · Self-Reported", "badge xp-pill zero"));
  } else if (typeof u.xp === "number" && u.xp > 0) {
    badges.appendChild(
      el("span", isUnlocked ? `+${u.xp} XP` : `${u.xp} XP`, `badge xp-pill${isUnlocked ? "" : " locked"}`)
    );
  }
  if (u.is_hidden) {
    badges.appendChild(el("span", "Hidden", "badge muted"));
  }
  if (u.missable) {
    badges.appendChild(el("span", "Missable", "badge rarity-very-rare"));
  }

  // Description (with spoiler mask + reveal/hide toggle for locked hidden achievements)
  const descEl = document.getElementById("ach-modal-desc");
  const revealBtn = document.getElementById("btn-reveal-hidden");
  if (u.is_hidden && !isUnlocked) {
    revealBtn.classList.remove("hidden");
    revealBtn.textContent = maskHidden ? "Reveal Spoiler" : "Hide Spoiler";
  } else {
    revealBtn.classList.add("hidden");
  }
  if (maskHidden) {
    descEl.textContent = "Hidden achievement details masked to prevent spoilers. Click Reveal Spoiler to view, or unlock it in-game.";
  } else {
    descEl.textContent = u.description || "No official description provided for this achievement.";
  }

  // How to Earn / How It Was Earned section (strictly hidden while spoiler-masked!)
  const howSec = document.getElementById("ach-modal-how-section");
  const earnedViaEl = document.getElementById("ach-modal-earned-via");
  const howTextEl = document.getElementById("ach-modal-how-text");
  const howSrcEl = document.getElementById("ach-modal-how-source");
  const howInputEl = document.getElementById("modal-how-input");
  const howFetchBtn = document.getElementById("btn-modal-fetch-guide");
  if (howSec) {
    howSec.classList.toggle("hidden", maskHidden);
    if (!maskHidden) {
      if (earnedViaEl) {
        if (isUnlocked) {
          const viaText = formatEarnedHow(u);
          const whenText = u.unlocked_at ? ` on ${fmtTime(u.unlocked_at)}` : "";
          earnedViaEl.textContent = `${viaText}${whenText}`;
          earnedViaEl.classList.remove("hidden");
        } else {
          earnedViaEl.textContent = "";
          earnedViaEl.classList.add("hidden");
        }
      }
      if (howTextEl) {
        howTextEl.textContent =
          u.how_to_earn ||
          (u.description
            ? `Official requirement: ${u.description}`
            : "No walkthrough note yet — click Fetch Guide or Edit Note to add how this achievement is earned.");
      }
      if (howSrcEl) {
        if (u.how_to_earn && u.how_to_earn_source) {
          howSrcEl.textContent =
            u.how_to_earn_source === "user"
              ? "Saved personal note (stored locally)"
              : `Credit: ${u.how_to_earn_source} (cached locally for offline viewing)`;
        } else {
          howSrcEl.textContent =
            "Click Load Guide to look up walkthroughs (with uploader credit + missable flags), or Edit Note to write your own.";
        }
      }
      if (howInputEl) {
        howInputEl.value = u.how_to_earn || "";
      }
      if (howFetchBtn) {
        howFetchBtn.classList.toggle("hidden", !u.game_id);
      }
    }
  }

  // Progress bar in modal (hidden while spoiler-masked)
  const progSec = document.getElementById("ach-modal-progress-section");
  if (progSec) {
    const showProg = !maskHidden && (!state.settings || state.settings.show_progress_bars !== false);
    progSec.classList.toggle("hidden", !showProg);
    if (showProg) {
      const prog = formatAchProgress(u);
      const pTxt = document.getElementById("ach-modal-progress-text");
      const pFill = document.getElementById("ach-modal-progress-fill");
      if (pTxt) pTxt.textContent = `${prog.label} (${prog.pct}%)`;
      if (pFill) {
        pFill.style.width = `${prog.pct}%`;
        pFill.className = `progress-fill${prog.done ? " done" : ""}`;
      }
    }
  }

  // Unlock rate (global synced rate + local tracker profile rate)
  const pctEl = document.getElementById("ach-modal-rarity-pct");
  const fillEl = document.getElementById("ach-modal-rarity-fill");
  const noteEl = document.getElementById("ach-modal-rarity-note");
  const localEl = document.getElementById("ach-modal-local-rate");

  const localPct = isUnlocked ? 100 : 0;
  localEl.textContent = isUnlocked ? "Your profile: Unlocked" : "Your profile: Not unlocked yet";

  if (typeof u.rarity_percent === "number") {
    const pct = Math.max(0, Math.min(100, u.rarity_percent));
    const tierLabel =
      pct < 5 ? "Ultra Rare" : pct < 15 ? "Very Rare" : pct < 35 ? "Rare" : "Common";
    pctEl.textContent = `${pct.toFixed(1)}% · ${tierLabel}`;
    fillEl.style.width = `${Math.max(2, Math.round(pct))}%`;
    fillEl.className = `progress-fill${pct < 15 ? " done" : ""}`;
    noteEl.textContent = `${pct.toFixed(1)}% of players unlocked this achievement.`;
  } else {
    pctEl.textContent = isUnlocked ? "Unlocked" : "Locked";
    fillEl.style.width = `${localPct}%`;
    fillEl.className = `progress-fill${isUnlocked ? " done" : ""}`;
    noteEl.textContent =
      "No global unlock percentage synced yet. Click \"Sync Everything\" in Manage & Sync.";
  }

  // Metadata details grid
  const metaGrid = document.getElementById("ach-modal-meta");
  const addCell = (label, val) => {
    const cell = el("div", null, "ach-modal-meta-cell");
    cell.appendChild(el("span", label, "ach-modal-label"));
    cell.appendChild(el("span", val, "ach-modal-meta-val"));
    metaGrid.appendChild(cell);
  };
  const VERIFICATION_LABELS = {
    platform_verified: "Verified (Platform)",
    connector_reported: "Verified (Local Save)",
    rule_derived: "Auto-Earned",
    self_reported: "Manual (0 XP)",
  };
  metaGrid.replaceChildren();
  addCell("Status", isUnlocked ? "Unlocked" : "Locked");
  addCell("Unlocked At", isUnlocked && u.unlocked_at ? fmtTime(u.unlocked_at) : "—");
  addCell(
    "Verification",
    isUnlocked ? (VERIFICATION_LABELS[u.verification_level] || "Verified") : "Not yet unlocked"
  );

  // Footer action buttons
  const footer = document.getElementById("ach-modal-actions");
  footer.replaceChildren();
  const run = activeReplayRun();
  const modalIsUnlocked = run
    ? (run.unlocked_ids || []).includes(u.achievement_id)
    : isUnlocked;
  if (u.game_id !== null && u.game_id !== undefined && String(u.game_id) !== state.achGameFilter) {
    const goBtn = el("button", "View Game", "btn");
    goBtn.type = "button";
    goBtn.addEventListener("click", () => {
      const gid = u.game_id;
      closeAchievementModal();
      openGameAchievements(gid);
    });
    footer.appendChild(goBtn);
  }
  if (run && u.achievement_id) {
    const runBtn = el("button", modalIsUnlocked ? "Undo in Run" : "Re-Unlock", `btn${modalIsUnlocked ? "" : " primary"}`);
    runBtn.type = "button";
    runBtn.title = modalIsUnlocked
      ? `Undo this achievement in ${run.name} (never touches All-Time unlocks)`
      : `Re-unlock this achievement in ${run.name} (never duplicates XP or changes All-Time unlocks)`;
    runBtn.addEventListener("click", async () => {
      runBtn.disabled = true;
      const nextUn = !modalIsUnlocked;
      try {
        const res = await postAction("/api/actions/toggle-run-unlock", {
          run_id: run.id,
          achievement_id: u.achievement_id,
          unlocked: nextUn,
        });
        if (nextUn) {
          if (!run.unlocked_ids.includes(u.achievement_id)) run.unlocked_ids.push(u.achievement_id);
          if (res.platinum_awarded && !run.unlocked_ids.includes(res.platinum_awarded.achievement_id)) {
            run.unlocked_ids.push(res.platinum_awarded.achievement_id);
          }
          const mode = (state.settings && state.settings.notification_mode) || "desktop";
          if (mode === "web") {
            enqueueUnlockPopup({
              title: u.title,
              game_name: `${u.game_name || "Replay Run"} · ${run.name}`,
              description: u.description,
              source: u.source || "platform_import",
              grade: u.grade,
              xp: 0,
              icon: u.icon,
            });
            if (res.platinum_awarded) {
              enqueueUnlockPopup({
                title: res.platinum_awarded.title,
                game_name: `${u.game_name || "Replay Run"} · ${run.name}`,
                description: res.platinum_awarded.description || "Replay Run 100% Platinum!",
                source: "platform_import",
                grade: "platinum",
                xp: 0,
                icon: u.icon,
              });
            }
          }
          showToast(
            res.platinum_awarded
              ? `Re-unlocked "${u.title}" + Replay Platinum in ${run.name}!`
              : `Re-unlocked "${u.title}" in ${run.name}!`,
            true
          );
        } else {
          run.unlocked_ids = run.unlocked_ids.filter((id) => id !== u.achievement_id);
          showToast(`Removed "${u.title}" from ${run.name}.`, true);
        }
        renderRunsBar();
        renderGameHero();
        renderAchievements();
        renderAchievementModal();
      } catch (err) {
        runBtn.disabled = false;
        showToast(err.message, false);
      }
    });
    footer.appendChild(runBtn);
  } else if (!isUnlocked && u.achievement_id) {
    const huntBtn = el("button", u.hunting ? "Stop Hunting" : "Hunt Target", "btn");
    huntBtn.type = "button";
    huntBtn.addEventListener("click", async () => {
      huntBtn.disabled = true;
      const nextH = !Boolean(u.hunting);
      try {
        await postAction("/api/actions/toggle-hunting", {
          achievement_id: u.achievement_id,
          hunting: nextH,
        });
        u.hunting = nextH;
        renderAchievementModal();
        showToast(
          nextH
            ? `Added "${u.title}" to Currently Hunting.`
            : `Removed "${u.title}" from Currently Hunting.`,
          true
        );
        await refresh({ forceAchievements: true });
      } catch (err) {
        huntBtn.disabled = false;
        showToast(err.message, false);
      }
    });
    footer.appendChild(huntBtn);
    const unlockBtn = el("button", "Unlock (0 XP)", "btn");
    unlockBtn.type = "button";
    unlockBtn.addEventListener("click", async () => {
      unlockBtn.disabled = true;
      try {
        await postAction("/api/actions/toggle-achievement", {
          achievement_id: u.achievement_id,
          unlocked: true,
        });
        u.unlocked = true;
        u.verification_level = "self_reported";
        u.unlocked_at = new Date().toISOString();
        u.xp = 0;
        renderAchievementModal();
        showToast(`Marked "${u.title}" unlocked (Self-Reported · 0 XP).`, true);
        await refresh({ forceAchievements: true });
      } catch (err) {
        unlockBtn.disabled = false;
        showToast(err.message, false);
      }
    });
    footer.appendChild(unlockBtn);
  } else if (isSelfReported && u.achievement_id && u.verification_level === "self_reported") {
    const undoBtn = el("button", "Undo Self-Reported", "btn");
    undoBtn.type = "button";
    undoBtn.addEventListener("click", async () => {
      undoBtn.disabled = true;
      try {
        await postAction("/api/actions/toggle-achievement", {
          achievement_id: u.achievement_id,
          unlocked: false,
        });
        u.unlocked = false;
        u.verification_level = null;
        u.unlocked_at = null;
        renderAchievementModal();
        showToast(`Reverted "${u.title}" back to Locked.`, true);
        await refresh({ forceAchievements: true });
      } catch (err) {
        undoBtn.disabled = false;
        showToast(err.message, false);
      }
    });
    footer.appendChild(undoBtn);
  }
  if (u.achievement_id) {
    const pinBtn = el("button", u.pinned ? "Unpin Showcase" : "Pin to Showcase", "btn");
    pinBtn.type = "button";
    pinBtn.addEventListener("click", async () => {
      pinBtn.disabled = true;
      const nextPinned = !Boolean(u.pinned);
      try {
        await postAction("/api/actions/toggle-pin", {
          achievement_id: u.achievement_id,
          pinned: nextPinned,
        });
        u.pinned = nextPinned;
        renderAchievementModal();
        showToast(
          nextPinned
            ? `Pinned "${u.title}" to your Trophy Showcase.`
            : `Removed "${u.title}" from your Trophy Showcase.`,
          true
        );
        await refresh({ forceAchievements: true });
      } catch (err) {
        pinBtn.disabled = false;
        showToast(err.message, false);
      }
    });
    footer.appendChild(pinBtn);
  }
  const doneBtn = el("button", "Close", "btn primary");
  doneBtn.type = "button";
  doneBtn.addEventListener("click", closeAchievementModal);
  footer.appendChild(doneBtn);
}

function openAchievementModal(u) {
  state.modalAch = { ...u };
  state.modalHintsMaxTier = 0;
  state.modalHiddenRevealed = false;
  const hintForm = document.getElementById("form-modal-hint");
  if (hintForm) hintForm.classList.add("hidden");
  const howForm = document.getElementById("form-modal-how");
  if (howForm) howForm.classList.add("hidden");
  renderAchievementModal();
  const backdrop = document.getElementById("ach-modal-backdrop");
  if (backdrop) backdrop.classList.remove("hidden");
  if (u.achievement_id) {
    loadModalHints(u.achievement_id, 0);
  }
}

function switchTab(target) {
  state.activeTab = target;
  for (const b of document.querySelectorAll(".tab")) {
    b.classList.toggle("active", b.dataset.tab === target);
  }
  for (const panel of document.querySelectorAll(".tab-panel")) {
    panel.classList.toggle("hidden", panel.id !== `tab-${target}`);
  }
  renderSidebarLibrary();
  if (target === "achievements") {
    renderGameHero();
    if (!state.achievements) {
      fetchAchievements().catch((err) => showToast(err.message, false));
    }
  }
  if (target === "timeline") {
    fetchTimeline({ append: false }).catch((err) => showToast(err.message, false));
  }
  if (target === "manage") {
    loadPluginsStatus().catch(() => {});
    loadWatchers().catch(() => {});
    loadPsnLookupConfig().catch(() => {});
    loadValorantStatus().catch(() => {});
    loadHoyolabZzzStatus().catch(() => {});
    loadUserSettings().catch(() => {});
  }
  if (target === "settings") {
    loadUserSettings().catch(() => {});
    loadStartupStatus().catch(() => {});
    loadCustomSoundsStatus().catch(() => {});
  }
}

function openGameAchievements(gameId) {
  if (state.settings && state.settings.keep_revealed_spoilers === false) {
    state.revealedHiddenIds.clear();
  }
  const devEditor = document.getElementById("hero-devices-editor");
  if (devEditor) devEditor.classList.add("hidden");
  const colEditor = document.getElementById("hero-collections-editor");
  if (colEditor) colEditor.classList.add("hidden");
  const moreMenu = document.getElementById("hero-more-menu");
  if (moreMenu) moreMenu.open = false;
  state.achGameFilter = String(gameId);
  state.achGroupFilter = "all";
  state.gameRuns = [];
  state.activeRunId = null;
  renderRunsBar();
  const sel = document.getElementById("ach-game-filter");
  if (sel) sel.value = String(gameId);
  switchTab("achievements");
  fetchAchievements().catch((err) => showToast(err.message, false));
  loadGameRuns(gameId);
}

async function loadPsnLookupConfig() {
  const input = document.getElementById("psn-lookup-handles");
  const info = document.getElementById("psn-lookup-info");
  if (!input) return;
  try {
    const data = await getJson("/api/psn-lookup-config");
    const handles = Array.isArray(data.lookup_handles) ? data.lookup_handles : [];
    input.value = handles.join(", ");
    if (info) {
      info.textContent =
        handles.length > 0
          ? `Active auto-lookup handles: ${handles.join(", ")} (plus your PSN account & friends).`
          : "Using your own PSN account & friends list (add optional public PSN Online IDs above to expand coverage).";
    }
  } catch {
    // Ignore when offline or unavailable
  }
}

async function loadValorantStatus() {
  const nameIn = document.getElementById("val-name");
  const tagIn = document.getElementById("val-tag");
  const regSel = document.getElementById("val-region");
  const info = document.getElementById("valorant-info");
  if (!nameIn) return;
  try {
    const data = await getJson("/api/valorant-status");
    if (data.name && !nameIn.value) nameIn.value = data.name;
    if (data.tag && !tagIn.value) tagIn.value = data.tag;
    if (data.region && regSel) regSel.value = data.region;
    const st = data.stats || {};
    if (info) {
      if ((st.matches || 0) > 0) {
        info.textContent =
          `Tracked ${st.matches} match(es): ${st.kills || 0} kills · ${st.headshots || 0} HS · ` +
          `${(st.damage || 0).toLocaleString()} dmg · ${st.ability_casts || 0} abilities · ` +
          `${st.ultimate_casts || 0} ults.`;
      } else if (!data.enabled || !data.secret_configured) {
        info.textContent =
          "Enable the VALORANT plugin above and set valorant_api_key to auto-track PC match trophies.";
      } else {
        info.textContent = "Ready — enter your Riot Name, Tag, and Region and click Sync VALORANT Matches.";
      }
    }
  } catch {
    // Ignore when unavailable
  }
}

function applyUserSettings(s, { applySort = false } = {}) {
  if (!s || typeof s !== "object") return;
  state.settings = { ...state.settings, ...s };
  if (s.theme) applyTheme(s.theme);
  if ("accent_color" in s) applyAccentColor(s.accent_color || "");
  if (applySort && s.default_ach_sort) {
    state.achSortFilter = s.default_ach_sort;
    const sortSel = document.getElementById("ach-sort-filter");
    if (sortSel) sortSel.value = s.default_ach_sort;
  }
  const setVal = (id, val) => {
    const node = document.getElementById(id);
    if (node) node.value = val;
  };
  const setChk = (id, val) => {
    const node = document.getElementById(id);
    if (node) node.checked = Boolean(val);
  };
  setVal("set-profile-name", state.settings.profile_name || "");
  setVal("set-theme", state.settings.theme || "dark-modern");
  setVal("set-launch-mode", state.settings.launch_mode || "app");
  setVal("set-date-format", state.settings.date_format || "dd/mm/yyyy");
  setVal("set-default-sort", state.settings.default_ach_sort || "default");
  setVal("set-notification-mode", state.settings.notification_mode || "desktop");
  setVal("set-notification-position", state.settings.notification_position || "bottom-right");
  setVal("set-sound-pack", state.settings.sound_pack || "classic");
  const svol = typeof state.settings.sound_volume === "number" ? state.settings.sound_volume : 75;
  setVal("set-sound-volume", String(svol));
  const svolLbl = document.getElementById("set-sound-volume-val");
  if (svolLbl) svolLbl.textContent = `${svol}%`;
  setVal("set-discord-app-id", state.settings.discord_app_id || "");
  const raUserIn = document.getElementById("ra-username");
  if (raUserIn && state.settings.ra_username && !raUserIn.value) {
    raUserIn.value = state.settings.ra_username;
  }
  setChk("set-keep-spoilers", state.settings.keep_revealed_spoilers !== false);
  setChk("set-show-progress", state.settings.show_progress_bars !== false);
  setChk("set-sound-enabled", state.settings.sound_enabled !== false);
  setChk("set-combine-playtime", state.settings.combine_platform_playtime !== false);
  setChk("set-discord-rpc-enabled", Boolean(state.settings.discord_rpc_enabled));
  setChk("set-screen-watcher", Boolean(state.settings.screen_watcher_enabled));
  renderSavedGameFolders();
}

function renderSavedGameFolders() {
  const wrap = document.getElementById("saved-game-folders");
  if (!wrap) return;
  const dirs = Array.isArray(state.settings && state.settings.game_folders)
    ? state.settings.game_folders
    : [];
  if (dirs.length === 0) {
    wrap.replaceChildren();
    return;
  }
  wrap.replaceChildren(
    ...dirs.map((dir) => {
      const row = el("div", null, "plugin-row");
      const left = el("div", null, "ach-body");
      left.appendChild(el("div", dir, "muted watcher-path"));
      row.appendChild(left);
      const delBtn = el("button", "Remove", "btn small-btn");
      delBtn.type = "button";
      delBtn.addEventListener("click", async () => {
        delBtn.disabled = true;
        try {
          const res = await postAction("/api/actions/remove-game-folder", { directory: dir });
          state.settings.game_folders = res.game_folders || [];
          renderSavedGameFolders();
          showToast(`Removed saved folder: ${dir}`, true);
        } catch (err) {
          delBtn.disabled = false;
          showToast(err.message, false);
        }
      });
      row.appendChild(delBtn);
      return row;
    })
  );
}

async function loadUserSettings({ applySort = false } = {}) {
  try {
    const data = await getJson("/api/settings");
    applyUserSettings(data, { applySort });
  } catch {
    // Keep defaults if unavailable
  }
}

async function loadVisualRules() {
  const list = document.getElementById("visual-rules-list");
  if (!list) return;
  try {
    const data = await getJson("/api/screen-watcher");
    const rules = Array.isArray(data.rules) ? data.rules : [];
    if (rules.length === 0) {
      list.replaceChildren(el("p", "No visual triggers configured yet.", "small muted"));
      return;
    }
    const rows = rules.map((r) => {
      const box = el("div", null, "row-gap");
      const phrasesTxt = (r.all_phrases || []).join(" + ");
      const ctxTxt = (r.context_phrases || []).length ? ` (after: ${r.context_phrases.join(" / ")})` : "";
      const tag = r.builtin ? "Built-in" : "Custom";
      box.appendChild(el("span", tag, r.builtin ? "badge muted" : "badge src-game_connector"));
      box.appendChild(
        el("span", `${r.game} → ${r.achievement_title}: "${phrasesTxt}"${ctxTxt} [${r.zone}]`, "small")
      );
      if (!r.builtin) {
        const del = el("button", "Remove", "btn btn-tiny");
        del.type = "button";
        del.addEventListener("click", async () => {
          del.disabled = true;
          try {
            await postAction("/api/actions/remove-visual-rule", { rule_id: r.id });
            showToast(`Removed visual trigger for "${r.achievement_title}".`, true);
            await loadVisualRules();
          } catch (err) {
            del.disabled = false;
            showToast(err.message, false);
          }
        });
        box.appendChild(del);
      }
      return box;
    });
    list.replaceChildren(...rows);
  } catch (_e) {
    // Non-fatal
  }
}

async function loadStartupStatus() {
  const btn = document.getElementById("btn-toggle-startup");
  const restartBtn = document.getElementById("btn-restart-app");
  const info = document.getElementById("startup-status-info");
  if (!btn) return;
  try {
    const data = await getJson("/api/startup-status");
    if (restartBtn) {
      restartBtn.classList.toggle("hidden", !Boolean(data.restart_supported));
    }
    state.startupSupported = Boolean(data.supported);
    state.startupEnabled = Boolean(data.enabled);
    if (!state.startupSupported) {
      btn.disabled = true;
      btn.textContent = "Start with Windows (Windows Only)";
      if (info) info.textContent = "Windows auto-start is only available on Windows.";
      return;
    }
    btn.disabled = false;
    btn.textContent = state.startupEnabled
      ? "Disable Start with Windows (System Tray)"
      : "Enable Start with Windows (System Tray)";
    if (info) {
      info.textContent = state.startupEnabled
        ? "Enabled — launches silently into your Windows system tray when you sign in."
        : "Disabled — enable to auto-launch the tracker in the Windows system tray on login.";
    }
  } catch {
    // Ignore if unavailable
  }
}

function _formatHoyolabSummaryText(gamesMap, fallbackZzz) {
  const parts = [];
  const zzz = (gamesMap && gamesMap.zzz && gamesMap.zzz.synced_at ? gamesMap.zzz : null) ||
    (fallbackZzz && fallbackZzz.synced_at ? fallbackZzz : null);
  const gi = gamesMap && gamesMap.genshin && gamesMap.genshin.synced_at ? gamesMap.genshin : null;
  const hsr = gamesMap && gamesMap.hsr && gamesMap.hsr.synced_at ? gamesMap.hsr : null;
  if (zzz) {
    parts.push(`ZZZ (Lv.${zzz.inter_knot_level || 0} · ${zzz.achievement_count || 0} ach)`);
  }
  if (gi) {
    parts.push(`Genshin (AR ${gi.adventure_rank || 0} · ${gi.achievement_count || 0} ach)`);
  }
  if (hsr) {
    parts.push(`HSR (TB ${hsr.trailblaze_level || 0} · ${hsr.achievement_count || 0} ach)`);
  }
  return parts.join(" | ");
}

async function loadHoyolabZzzStatus() {
  try {
    const data = await getJson("/api/hoyolab-status");
    state.hoyolabZzz = data;
    const info = document.getElementById("hoyolab-zzz-info");
    const txt = _formatHoyolabSummaryText(data && data.games, data);
    if (info && txt) {
      info.textContent = `HoYoLAB Chronicle synced: ${txt}.`;
    }
    renderGameHero();
  } catch (_e) {
    // Non-fatal if endpoint unavailable
  }
}

async function syncHoyolabZzzNow(triggerBtn, idleLabel) {
  const info = document.getElementById("hoyolab-zzz-info");
  if (triggerBtn) {
    triggerBtn.disabled = true;
    triggerBtn.textContent = "Syncing HoYoLAB...";
  }
  if (info) info.textContent = "Fetching ZZZ, Genshin Impact & Honkai: Star Rail Battle Chronicle from HoYoLAB...";
  try {
    const res = await postAction("/api/actions/sync-hoyolab", {});
    state.hoyolabZzz = {
      enabled: true,
      games: res.games || {},
      uid: res.uid,
      server: res.server,
      nickname: res.nickname,
      inter_knot_level: res.inter_knot_level,
      achievement_count: res.achievement_count,
      active_days: res.active_days,
      agents_count: res.agents_count,
      bangboos_count: res.bangboos_count,
      world_level_name: res.world_level_name || "",
      synced_at: res.synced_at || new Date().toISOString(),
    };
    const txt = _formatHoyolabSummaryText(res.games, state.hoyolabZzz);
    const msg = txt ? `HoYoLAB synced: ${txt}.` : "HoYoLAB Battle Chronicle synced.";
    if (info) info.textContent = msg;
    renderGameHero();
    showToast(msg, true);
  } catch (err) {
    if (info) info.textContent = err.message;
    showToast(err.message, false);
  } finally {
    if (triggerBtn) {
      triggerBtn.disabled = false;
      triggerBtn.textContent = idleLabel;
    }
  }
}

async function loadPluginsStatus() {
  const data = await getJson("/api/plugins-status");
  const plugins = data.plugins || [];
  for (const p of plugins) {
    const badge = document.getElementById(`acct-badge-${p.id}`);
    const connected = Boolean(p.enabled && p.secret_configured);
    const who = p.account_label ? String(p.account_label).trim() : "";
    if (badge) {
      if (connected) {
        badge.textContent = who ? `Connected · ${who} ✓` : "Connected ✓";
        badge.title = who ? `Signed in as ${who}` : "Connected";
        badge.className = "badge src-platform_import";
      } else if (p.id === "steam" && p.enabled) {
        badge.textContent = "Public Lists ✓";
        badge.title = "Steam Public Catalog enabled (no login needed)";
        badge.className = "badge src-platform_import";
      } else if (p.secret_configured) {
        badge.textContent = who ? `${who} (paused)` : "Key saved (paused)";
        badge.title = who ? `Saved account: ${who}` : "Key saved";
        badge.className = "badge muted";
      } else {
        badge.textContent = "Not connected";
        badge.title = "";
        badge.className = "badge muted";
      }
    }
    if (p.id === "steam") {
      const keylessBtn = document.getElementById("btn-enable-steam-keyless");
      if (keylessBtn) {
        keylessBtn.classList.toggle("hidden", Boolean(p.enabled));
      }
    }
    const disBtn = document.getElementById(`btn-disconnect-${p.id}`);
    if (disBtn) {
      disBtn.classList.toggle("hidden", !(p.secret_configured || p.enabled));
    }
  }
}

function exportTrophyCardPng() {
  const s = state.summary;
  if (!s) {
    showToast("Wait for dashboard data to load first.", false);
    return;
  }
  const ps = s.profile_score || { level: 1, rank: "Explorer", total_xp: 0, completed_games: 0, level_progress: 0 };
  const grades = s.trophy_grades || { platinum: 0, gold: 0, silver: 0, bronze: 0 };
  const cs = getComputedStyle(document.documentElement);
  const bg = cs.getPropertyValue("--bg").trim() || "#090c12";
  const panel = cs.getPropertyValue("--panel").trim() || "#131a26";
  const line = cs.getPropertyValue("--line-bright").trim() || "#30405b";
  const text = cs.getPropertyValue("--text").trim() || "#eaf0f8";
  const muted = cs.getPropertyValue("--muted").trim() || "#8a97ad";
  const accent = cs.getPropertyValue("--accent").trim() || "#4fa3ff";
  const good = cs.getPropertyValue("--good").trim() || "#3ee28a";

  const canvas = document.createElement("canvas");
  canvas.width = 960;
  canvas.height = 500;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;

  const roundRect = (x, y, w, h, r) => {
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.arcTo(x + w, y, x + w, y + h, r);
    ctx.arcTo(x + w, y + h, x, y + h, r);
    ctx.arcTo(x, y + h, x, y, r);
    ctx.arcTo(x, y, x + w, y, r);
    ctx.closePath();
  };

  ctx.fillStyle = bg;
  ctx.fillRect(0, 0, canvas.width, canvas.height);

  roundRect(24, 24, 912, 452, 20);
  ctx.fillStyle = panel;
  ctx.fill();
  ctx.strokeStyle = line;
  ctx.lineWidth = 2;
  ctx.stroke();

  const cardHeader =
    state.settings && state.settings.profile_name
      ? `${String(state.settings.profile_name).toUpperCase()} · ACHIEVEMENT TRACKER PROFILE`
      : "UNIVERSAL PORTABLE ACHIEVEMENT TRACKER · LOCAL PROFILE";
  ctx.fillStyle = accent;
  ctx.font = "700 15px Segoe UI, system-ui, sans-serif";
  ctx.fillText(cardHeader, 56, 66);

  roundRect(56, 86, 112, 82, 14);
  ctx.fillStyle = bg;
  ctx.fill();
  ctx.strokeStyle = accent;
  ctx.lineWidth = 2;
  ctx.stroke();
  ctx.fillStyle = text;
  ctx.font = "800 32px Segoe UI, system-ui, sans-serif";
  ctx.textAlign = "center";
  ctx.fillText(`Lv.${ps.level}`, 112, 138);
  ctx.textAlign = "left";

  ctx.fillStyle = text;
  ctx.font = "800 30px Segoe UI, system-ui, sans-serif";
  ctx.fillText(String(ps.rank || "Explorer"), 190, 118);
  ctx.fillStyle = good;
  ctx.font = "700 18px Segoe UI, system-ui, sans-serif";
  ctx.fillText(
    `${(ps.total_xp || 0).toLocaleString()} XP  ·  ${ps.completed_games || 0} Mastered Games`,
    190,
    146
  );
  roundRect(190, 158, 710, 10, 5);
  ctx.fillStyle = bg;
  ctx.fill();
  const barW = Math.max(12, Math.round(710 * Math.max(0, Math.min(1, ps.level_progress || 0))));
  roundRect(190, 158, barW, 10, 5);
  ctx.fillStyle = accent;
  ctx.fill();

  const kpis = [
    ["TOTAL PLAYTIME", fmtDuration(s.total_playtime_seconds || 0)],
    ["LIBRARY", `${s.game_count !== undefined ? s.game_count : (s.games || []).length} Games`],
    ["ACHIEVEMENTS", `${(s.total_unlocks || 0).toLocaleString()} / ${(s.total_definitions || 0).toLocaleString()}`],
    ["TROPHIES", `P:${grades.platinum || 0}  G:${grades.gold || 0}  S:${grades.silver || 0}  B:${grades.bronze || 0}`],
  ];
  kpis.forEach(([lbl, val], idx) => {
    const x = 56 + idx * 214;
    roundRect(x, 196, 200, 82, 12);
    ctx.fillStyle = bg;
    ctx.fill();
    ctx.strokeStyle = line;
    ctx.lineWidth = 1;
    ctx.stroke();
    ctx.fillStyle = muted;
    ctx.font = "700 12px Segoe UI, system-ui, sans-serif";
    ctx.fillText(lbl, x + 14, 222);
    ctx.fillStyle = text;
    ctx.font = "700 20px Segoe UI, system-ui, sans-serif";
    ctx.fillText(val, x + 14, 256);
  });

  const highlights = (s.pinned_showcase && s.pinned_showcase.length > 0 ? s.pinned_showcase : s.rarest_unlocks || []).slice(0, 4);
  const sectionTitle =
    s.pinned_showcase && s.pinned_showcase.length > 0 ? "PINNED TROPHY SHOWCASE" : "RAREST VERIFIED UNLOCKS";
  ctx.fillStyle = muted;
  ctx.font = "700 13px Segoe UI, system-ui, sans-serif";
  ctx.fillText(sectionTitle, 56, 316);

  if (highlights.length === 0) {
    ctx.fillStyle = muted;
    ctx.font = "500 16px Segoe UI, system-ui, sans-serif";
    ctx.fillText("Pin your favorite trophies or sync achievements to showcase them here.", 56, 356);
  } else {
    highlights.forEach((h, idx) => {
      const col = idx % 2;
      const rowIdx = Math.floor(idx / 2);
      const x = 56 + col * 432;
      const y = 330 + rowIdx * 62;
      roundRect(x, y, 416, 52, 10);
      ctx.fillStyle = bg;
      ctx.fill();
      ctx.strokeStyle = line;
      ctx.stroke();
      ctx.fillStyle = text;
      ctx.font = "700 15px Segoe UI, system-ui, sans-serif";
      const title = String(h.title || "").slice(0, 36);
      ctx.fillText(title, x + 14, y + 23);
      ctx.fillStyle = muted;
      ctx.font = "500 12px Segoe UI, system-ui, sans-serif";
      const sub = [
        String(h.game_name || "Global").slice(0, 26),
        typeof h.rarity_percent === "number" ? `${h.rarity_percent.toFixed(1)}% rare` : (h.grade ? h.grade.toUpperCase() : ""),
        h.xp > 0 ? `+${h.xp} XP` : "",
      ]
        .filter(Boolean)
        .join(" · ");
      ctx.fillText(sub, x + 14, y + 41);
    });
  }

  ctx.fillStyle = muted;
  ctx.font = "500 12px Segoe UI, system-ui, sans-serif";
  ctx.fillText(`Generated locally on ${fmtDate(new Date())} · No account required`, 56, 464);

  canvas.toBlob((blob) => {
    if (!blob) return;
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "achievement-tracker-trophy-card.png";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    showToast("Downloaded offline Trophy Card PNG.", true);
  }, "image/png");
}

function renderFriendsList() {
  const wrap = document.getElementById("friends-list");
  if (!wrap) return;
  const list = Array.isArray(state.friends) ? state.friends : [];
  if (list.length === 0) {
    wrap.replaceChildren(
      el(
        "span",
        "No friends imported yet. Click Export My Profile to share yours, or Import Friend's Profile to compare.",
        "small muted"
      )
    );
    return;
  }
  wrap.replaceChildren(
    ...list.map((f) => {
      const isSel = state.selectedFriendId === f.id;
      const btn = el(
        "button",
        `${f.display_name} · Lv.${f.level} · ${f.platinums} Plat`,
        `friend-pill${isSel ? " active" : ""}`
      );
      btn.type = "button";
      btn.addEventListener("click", () => {
        if (state.selectedFriendId === f.id && state.friendCompare) {
          state.selectedFriendId = null;
          state.friendCompare = null;
          renderFriendsList();
          renderFriendCompare();
        } else {
          openFriendCompare(f.id);
        }
      });
      return btn;
    })
  );
}

function renderFriendCompare() {
  const box = document.getElementById("friend-compare-view");
  if (!box) return;
  const cmp = state.friendCompare;
  if (!cmp) {
    box.classList.add("hidden");
    box.replaceChildren();
    return;
  }
  box.classList.remove("hidden");
  const me = cmp.me || {};
  const fr = cmp.friend || {};
  const ms = cmp.mutual_summary || {};
  const mutual = Array.isArray(cmp.mutual_games) ? cmp.mutual_games : [];

  const nodes = [];
  const head = el("div", null, "friend-compare-head");
  const titleWrap = el("div", null);
  titleWrap.appendChild(
    el("strong", `${me.display_name || "You"} vs ${fr.display_name || "Friend"}`)
  );
  titleWrap.appendChild(
    el(
      "div",
      `${ms.mutual_games_count || 0} mutual game(s) · You lead ${ms.me_leads || 0} · ${fr.display_name || "Friend"} leads ${ms.friend_leads || 0} · Tied ${ms.tied || 0}`,
      "small muted"
    )
  );
  head.appendChild(titleWrap);

  const headBtns = el("div", null, "filters");
  const delBtn = el("button", "Remove Friend", "btn btn-tiny");
  delBtn.type = "button";
  delBtn.addEventListener("click", async () => {
    if (!window.confirm(`Remove "${fr.display_name}" from your comparison list?`)) return;
    delBtn.disabled = true;
    try {
      await postAction("/api/actions/delete-friend", { friend_id: cmp.friend_id });
      state.selectedFriendId = null;
      state.friendCompare = null;
      showToast(`Removed "${fr.display_name}".`, true);
      await loadFriends();
      renderFriendCompare();
    } catch (err) {
      delBtn.disabled = false;
      showToast(err.message, false);
    }
  });
  const closeBtn = el("button", "Close", "btn btn-tiny");
  closeBtn.type = "button";
  closeBtn.addEventListener("click", () => {
    state.selectedFriendId = null;
    state.friendCompare = null;
    renderFriendsList();
    renderFriendCompare();
  });
  headBtns.appendChild(delBtn);
  headBtns.appendChild(closeBtn);
  head.appendChild(headBtns);
  nodes.push(head);

  const grid = el("div", null, "friend-compare-grid");
  const addStat = (label, myVal, frVal, myNum, frNum) => {
    const card = el("div", null, "friend-stat-card");
    card.appendChild(el("div", label, "small muted"));
    const vals = el("div", null, "friend-stat-vals");
    const myCls = myNum > frNum ? "leader-me" : "";
    const frCls = frNum > myNum ? "leader-friend" : "";
    vals.appendChild(el("span", `You: ${myVal}`, myCls));
    vals.appendChild(el("span", `${fr.display_name || "Friend"}: ${frVal}`, frCls));
    card.appendChild(vals);
    grid.appendChild(card);
  };
  addStat("Level", `Lv.${me.level || 1}`, `Lv.${fr.level || 1}`, Number(me.level || 1), Number(fr.level || 1));
  addStat(
    "Total XP",
    (me.total_xp || 0).toLocaleString(),
    (fr.total_xp || 0).toLocaleString(),
    Number(me.total_xp || 0),
    Number(fr.total_xp || 0)
  );
  addStat(
    "Platinums",
    String(me.platinums || 0),
    String(fr.platinums || 0),
    Number(me.platinums || 0),
    Number(fr.platinums || 0)
  );
  addStat(
    "Unlocked",
    (me.total_unlocked || 0).toLocaleString(),
    (fr.total_unlocked || 0).toLocaleString(),
    Number(me.total_unlocked || 0),
    Number(fr.total_unlocked || 0)
  );
  addStat(
    "Mastered Games",
    String(me.completed_games || 0),
    String(fr.completed_games || 0),
    Number(me.completed_games || 0),
    Number(fr.completed_games || 0)
  );
  nodes.push(grid);

  if (mutual.length === 0) {
    nodes.push(el("p", "No mutual games found yet between these two profiles.", "small muted"));
  } else {
    const tWrap = el("div", null, "table-wrap");
    const tbl = document.createElement("table");
    const thead = document.createElement("thead");
    const htr = document.createElement("tr");
    for (const h of ["Mutual Game", "You", fr.display_name || "Friend", "Leader"]) {
      htr.appendChild(el("th", h));
    }
    thead.appendChild(htr);
    tbl.appendChild(thead);
    const tbody = document.createElement("tbody");
    for (const g of mutual.slice(0, 60)) {
      const myCell = el("span", `${g.my_unlocked}/${g.my_total} (${g.my_percent}%)${g.my_platinum ? " ★" : ""}`);
      if (g.leader === "me") myCell.className = "leader-me";
      if (typeof g.my_rating === "number") {
        myCell.appendChild(el("span", `★${g.my_rating}/10`, "friend-rating-tag"));
      }
      const frCell = el("span", `${g.friend_unlocked}/${g.friend_total} (${g.friend_percent}%)${g.friend_platinum ? " ★" : ""}`);
      if (g.leader === "friend") frCell.className = "leader-friend";
      if (typeof g.friend_rating === "number") {
        frCell.appendChild(el("span", `★${g.friend_rating}/10`, "friend-rating-tag"));
      }
      const leadTxt = g.leader === "me" ? "You" : g.leader === "friend" ? (fr.display_name || "Friend") : "Tied";
      const leadCls = g.leader === "me" ? "badge src-platform_import" : g.leader === "friend" ? "badge grade-gold" : "badge muted";
      const nameWrap = el("div", null);
      nameWrap.appendChild(el("div", g.name));
      const diffParts = [];
      if (Array.isArray(g.only_me_sample) && g.only_me_sample.length > 0) {
        diffParts.push(`Only you: ${g.only_me_sample.slice(0, 2).join(", ")}`);
      }
      if (Array.isArray(g.only_friend_sample) && g.only_friend_sample.length > 0) {
        diffParts.push(`Only ${fr.display_name || "them"}: ${g.only_friend_sample.slice(0, 2).join(", ")}`);
      }
      if (diffParts.length > 0) {
        nameWrap.appendChild(el("div", diffParts.join(" · "), "small muted"));
      }
      tbody.appendChild(row([nameWrap, myCell, frCell, el("span", leadTxt, leadCls)]));
    }
    tbl.appendChild(tbody);
    tWrap.appendChild(tbl);
    nodes.push(tWrap);
  }
  box.replaceChildren(...nodes);
}

async function loadFriends() {
  try {
    const data = await getJson("/api/friends");
    state.friends = Array.isArray(data.friends) ? data.friends : [];
    renderFriendsList();
  } catch {
    // Non-fatal if unavailable
  }
}

async function openFriendCompare(friendId) {
  try {
    const cmp = await getJson(`/api/friends/${friendId}/compare`);
    state.selectedFriendId = friendId;
    state.friendCompare = cmp;
    renderFriendsList();
    renderFriendCompare();
  } catch (err) {
    showToast(err.message, false);
  }
}

function renderCustomSoundsStatus() {
  const cs = state.customSounds || { unlock: false, platinum: false };
  const uStat = document.getElementById("custom-unlock-wav-status");
  const uClr = document.getElementById("btn-clear-custom-unlock");
  if (uStat) uStat.textContent = cs.unlock ? "Custom .wav active ✓" : "Using sound pack";
  if (uClr) uClr.classList.toggle("hidden", !cs.unlock);
  const pStat = document.getElementById("custom-platinum-wav-status");
  const pClr = document.getElementById("btn-clear-custom-platinum");
  if (pStat) pStat.textContent = cs.platinum ? "Custom .wav active ✓" : "Using sound pack";
  if (pClr) pClr.classList.toggle("hidden", !cs.platinum);
}

async function loadCustomSoundsStatus() {
  try {
    const data = await getJson("/api/custom-sounds");
    state.customSounds = {
      unlock: Boolean(data.unlock),
      platinum: Boolean(data.platinum),
    };
    renderCustomSoundsStatus();
  } catch {
    // Non-fatal
  }
}

function renderTimeline() {
  const feed = document.getElementById("timeline-feed");
  const note = document.getElementById("timeline-count-note");
  const moreWrap = document.getElementById("timeline-more-wrap");
  if (!feed) return;
  if (note) {
    note.textContent = `(${state.timelineTotal.toLocaleString()} logged · ${state.timelinePlats} Platinum${state.timelinePlats === 1 ? "" : "s"})`;
  }
  const items = state.timelineItems || [];
  if (items.length === 0) {
    feed.replaceChildren(el("p", "No unlocked achievements match this filter yet.", "muted small"));
  } else {
    const groups = new Map();
    for (const item of items) {
      const k = item.month_key || "unknown";
      if (!groups.has(k)) {
        groups.set(k, { label: item.month_label || k, items: [] });
      }
      groups.get(k).items.push(item);
    }
    const sections = [];
    for (const grp of groups.values()) {
      const sec = el("div", null, "timeline-month");
      const head = el("div", null, "timeline-month-head");
      head.appendChild(el("span", grp.label));
      head.appendChild(el("span", `${grp.items.length} earned`, "small muted"));
      sec.appendChild(head);
      const list = el("div", null, "timeline-list");
      for (const u of grp.items) {
        const rowBtn = el("button", null, "timeline-item");
        rowBtn.type = "button";
        rowBtn.appendChild(makeAchIconNode(u.icon, u.source, true, true));
        const body = el("div", null, "timeline-item-body");
        body.appendChild(el("div", u.title, "ach-title"));
        const meta = el("div", null, "ach-meta");
        meta.appendChild(el("span", u.game_name || "Global", "badge"));
        if (u.grade) meta.appendChild(el("span", u.grade.toUpperCase(), `badge grade-${u.grade}`));
        if (typeof u.rarity_percent === "number") {
          meta.appendChild(el("span", `${u.rarity_percent.toFixed(1)}%`, "badge muted"));
        }
        if (typeof u.xp === "number" && u.xp > 0) {
          meta.appendChild(el("span", `+${u.xp} XP`, "badge xp-pill"));
        }
        body.appendChild(meta);
        rowBtn.appendChild(body);
        rowBtn.appendChild(el("div", fmtTime(u.unlocked_at), "timeline-item-when"));
        rowBtn.addEventListener("click", () => openAchievementModal(u));
        list.appendChild(rowBtn);
      }
      sec.appendChild(list);
      sections.push(sec);
    }
    feed.replaceChildren(...sections);
  }
  if (moreWrap) {
    moreWrap.classList.toggle("hidden", !state.timelineHasMore);
  }
}

async function fetchTimeline({ append = false } = {}) {
  const offset = append ? state.timelineItems.length : 0;
  const params = new URLSearchParams();
  params.set("limit", "100");
  params.set("offset", String(offset));
  if (state.timelineGrade !== "all") params.set("grade", state.timelineGrade);
  if (state.timelineGame !== "all") params.set("game_id", state.timelineGame);
  const data = await getJson(`/api/timeline?${params.toString()}`);
  const fresh = Array.isArray(data.items) ? data.items : [];
  state.timelineItems = append ? state.timelineItems.concat(fresh) : fresh;
  state.timelineTotal = data.total || state.timelineItems.length;
  state.timelinePlats = data.platinum_count || 0;
  state.timelineHasMore = Boolean(data.has_more);
  renderTimeline();
}

function renderAnalytics() {
  const sec = document.getElementById("analytics-section");
  const kpiWrap = document.getElementById("analytics-kpis");
  const canvas = document.getElementById("analytics-monthly-canvas");
  const devWrap = document.getElementById("analytics-device-bars");
  if (!sec || !state.summary || !state.summary.analytics) return;
  const an = state.summary.analytics;
  const months = Array.isArray(an.monthly_unlocks) ? an.monthly_unlocks : [];
  const devs = Array.isArray(an.by_device) ? an.by_device : [];
  const hasAny = (an.started_games || 0) > 0 || devs.length > 0 || months.some((m) => m.unlocks > 0);
  sec.classList.toggle("hidden", !hasAny);
  if (!hasAny) return;

  if (kpiWrap) {
    const items = [
      ["Avg Completion", `${Number(an.avg_completion_percent || 0).toFixed(1)}%`],
      ["Current Streak", `${an.current_streak_days || 0}d`],
      ["Best Streak", `${an.longest_streak_days || 0}d`],
      ["Started / Mastered", `${an.started_games || 0} / ${an.completed_games || 0}`],
    ];
    kpiWrap.replaceChildren(
      ...items.map(([k, v]) => {
        const box = el("div", null, "recap-kpi");
        box.appendChild(el("div", k, "recap-kpi-label"));
        box.appendChild(el("div", v, "recap-kpi-val"));
        return box;
      })
    );
  }

  if (canvas && months.length > 0) {
    const ctx = canvas.getContext("2d");
    if (ctx) {
      const cs = getComputedStyle(document.documentElement);
      const bg = (cs.getPropertyValue("--bg") || "#0b0f17").trim();
      const accent = (cs.getPropertyValue("--accent") || "#4fa3ff").trim();
      const good = (cs.getPropertyValue("--good") || "#34d399").trim();
      const muted = (cs.getPropertyValue("--muted") || "#8e9db5").trim();
      const line = (cs.getPropertyValue("--line") || "#243045").trim();
      const w = canvas.width;
      const h = canvas.height;
      ctx.fillStyle = bg;
      ctx.fillRect(0, 0, w, h);

      const maxVal = Math.max(1, ...months.map((m) => m.unlocks || 0));
      const padL = 16;
      const padR = 16;
      const padT = 22;
      const padB = 28;
      const plotW = w - padL - padR;
      const plotH = h - padT - padB;
      const step = plotW / months.length;
      const barW = Math.max(12, step * 0.58);

      ctx.strokeStyle = line;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(padL, padT + plotH);
      ctx.lineTo(w - padR, padT + plotH);
      ctx.stroke();

      months.forEach((m, idx) => {
        const val = m.unlocks || 0;
        const bh = val > 0 ? Math.max(4, Math.round((val / maxVal) * plotH)) : 2;
        const x = padL + idx * step + (step - barW) / 2;
        const y = padT + plotH - bh;
        ctx.fillStyle = (m.platinums || 0) > 0 ? good : (val > 0 ? accent : line);
        ctx.fillRect(x, y, barW, bh);
        if (val > 0) {
          ctx.fillStyle = muted;
          ctx.font = "600 10px Segoe UI, system-ui, sans-serif";
          ctx.textAlign = "center";
          ctx.fillText(String(val), x + barW / 2, y - 5);
        }
        ctx.fillStyle = muted;
        ctx.font = "500 11px Segoe UI, system-ui, sans-serif";
        ctx.textAlign = "center";
        ctx.fillText(String(m.label || ""), x + barW / 2, h - 9);
      });
      ctx.textAlign = "left";
    }
  }

  if (devWrap) {
    if (devs.length === 0) {
      devWrap.replaceChildren(el("p", "No device playtime recorded yet.", "small muted"));
    } else {
      const maxHrs = Math.max(1, ...devs.map((d) => Number(d.hours || 0)));
      devWrap.replaceChildren(
        ...devs.map((d) => {
          const r = el("div", null, "device-bar-row");
          const head = el("div", null, "device-bar-head");
          head.appendChild(el("strong", d.device));
          head.appendChild(
            el("span", `${d.hours}h · ${(d.unlocks || 0).toLocaleString()} unlocks`, "muted")
          );
          r.appendChild(head);
          const track = el("div", null, "progress-track");
          const fill = el("div", null, "progress-fill");
          const pct = Math.max(4, Math.min(100, Math.round((Number(d.hours || 0) / maxHrs) * 100)));
          fill.style.width = `${pct}%`;
          track.appendChild(fill);
          r.appendChild(track);
          return r;
        })
      );
    }
  }
}

function renderRecapCard() {
  const sec = document.getElementById("recap-section");
  if (!sec || !state.summary || !state.summary.recap) return;
  const period = state.recapPeriod === "year" ? "year" : "month";
  const rec = state.summary.recap[period];
  if (!rec) {
    sec.classList.add("hidden");
    return;
  }
  sec.classList.remove("hidden");
  const lbl = document.getElementById("recap-period-label");
  if (lbl) lbl.textContent = rec.label || (period === "year" ? "This Year" : "This Month");
  const btnM = document.getElementById("btn-recap-month");
  const btnY = document.getElementById("btn-recap-year");
  if (btnM) btnM.classList.toggle("active", period === "month");
  if (btnY) btnY.classList.toggle("active", period === "year");

  const statsWrap = document.getElementById("recap-stats");
  if (statsWrap) {
    const kpis = [
      ["Achievements", String(rec.unlocks_count || 0)],
      ["Verified XP", `+${(rec.xp_earned || 0).toLocaleString()}`],
      ["Platinums", String(rec.platinums || 0)],
      ["Session Time", fmtDuration(rec.playtime_seconds || 0)],
    ];
    statsWrap.replaceChildren(
      ...kpis.map(([k, v]) => {
        const box = el("div", null, "recap-kpi");
        box.appendChild(el("div", k, "recap-kpi-label"));
        box.appendChild(el("div", v, "recap-kpi-val"));
        return box;
      })
    );
  }

  const topWrap = document.getElementById("recap-top-games");
  if (topWrap) {
    const tops = rec.top_games || [];
    if (tops.length === 0) {
      topWrap.replaceChildren(el("p", "No activity recorded in this period yet.", "muted small"));
    } else {
      topWrap.replaceChildren(
        ...tops.map((g, idx) => {
          const r = el("div", null, "recap-game-row");
          r.appendChild(el("span", `#${idx + 1} ${g.name}`, "small"));
          const parts = [];
          if (g.unlocks > 0) parts.push(`${g.unlocks} unlocked`);
          if (g.playtime_seconds > 0) parts.push(fmtDuration(g.playtime_seconds));
          r.appendChild(el("span", parts.join(" · ") || "Active", "small muted"));
          r.addEventListener("click", () => openGameAchievements(g.game_id));
          return r;
        })
      );
    }
  }

  const rareWrap = document.getElementById("recap-rarest");
  if (rareWrap) {
    const ru = rec.rarest_unlock;
    if (!ru) {
      rareWrap.replaceChildren(el("p", "Unlock achievements with synced rarity % to highlight your rarest earn.", "muted small"));
    } else {
      const nodes = [
        el("div", ru.title, "ach-title"),
        el("div", ru.game_name || "Global", "small muted"),
        el(
          "div",
          `${Number(ru.rarity_percent).toFixed(1)}% rare${ru.grade ? ` · ${String(ru.grade).toUpperCase()}` : ""}${ru.xp ? ` · +${ru.xp} XP` : ""}`,
          "badge rarity-very-rare"
        ),
      ];
      rareWrap.replaceChildren(...nodes);
    }
  }
}

function exportRecapCardPng() {
  if (!state.summary || !state.summary.recap) {
    showToast("Wait for dashboard data to load first.", false);
    return;
  }
  const period = state.recapPeriod === "year" ? "year" : "month";
  const rec = state.summary.recap[period];
  if (!rec) return;

  const cs = getComputedStyle(document.documentElement);
  const bg = (cs.getPropertyValue("--bg") || "#0b0f17").trim();
  const panel = (cs.getPropertyValue("--panel") || "#131926").trim();
  const line = (cs.getPropertyValue("--line-bright") || "#2e3d59").trim();
  const text = (cs.getPropertyValue("--text") || "#e8eef7").trim();
  const muted = (cs.getPropertyValue("--muted") || "#8e9db5").trim();
  const accent = (cs.getPropertyValue("--accent") || "#4fa3ff").trim();
  const good = (cs.getPropertyValue("--good") || "#34d399").trim();

  const canvas = document.createElement("canvas");
  canvas.width = 960;
  canvas.height = 540;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;

  const roundRect = (x, y, w, h, r) => {
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.arcTo(x + w, y, x + w, y + h, r);
    ctx.arcTo(x + w, y + h, x, y + h, r);
    ctx.arcTo(x, y + h, x, y, r);
    ctx.arcTo(x, y, x + w, y, r);
    ctx.closePath();
  };

  ctx.fillStyle = bg;
  ctx.fillRect(0, 0, canvas.width, canvas.height);

  roundRect(24, 24, 912, 492, 20);
  ctx.fillStyle = panel;
  ctx.fill();
  ctx.strokeStyle = line;
  ctx.lineWidth = 2;
  ctx.stroke();

  const who =
    state.settings && state.settings.profile_name
      ? `${String(state.settings.profile_name).toUpperCase()} · GAMING RECAP`
      : "ACHIEVEMENT TRACKER · GAMING RECAP";
  ctx.fillStyle = accent;
  ctx.font = "700 15px Segoe UI, system-ui, sans-serif";
  ctx.fillText(who, 56, 68);

  ctx.fillStyle = text;
  ctx.font = "800 34px Segoe UI, system-ui, sans-serif";
  ctx.fillText(String(rec.label || (period === "year" ? "Year in Review" : "Monthly Recap")), 56, 112);

  const kpis = [
    ["ACHIEVEMENTS", String(rec.unlocks_count || 0)],
    ["VERIFIED XP", `+${(rec.xp_earned || 0).toLocaleString()}`],
    ["PLATINUMS", String(rec.platinums || 0)],
    ["SESSION TIME", fmtDuration(rec.playtime_seconds || 0)],
  ];
  kpis.forEach(([lbl, val], idx) => {
    const x = 56 + idx * 218;
    roundRect(x, 138, 204, 86, 12);
    ctx.fillStyle = bg;
    ctx.fill();
    ctx.strokeStyle = line;
    ctx.lineWidth = 1;
    ctx.stroke();
    ctx.fillStyle = muted;
    ctx.font = "700 12px Segoe UI, system-ui, sans-serif";
    ctx.fillText(lbl, x + 14, 166);
    ctx.fillStyle = idx === 1 ? good : text;
    ctx.font = "800 24px Segoe UI, system-ui, sans-serif";
    ctx.fillText(val, x + 14, 204);
  });

  // Left: Top Games
  ctx.fillStyle = muted;
  ctx.font = "700 13px Segoe UI, system-ui, sans-serif";
  ctx.fillText("TOP GAMES", 56, 266);
  const tops = rec.top_games || [];
  if (tops.length === 0) {
    ctx.fillStyle = muted;
    ctx.font = "500 15px Segoe UI, system-ui, sans-serif";
    ctx.fillText("No games recorded in this period yet.", 56, 304);
  } else {
    tops.slice(0, 3).forEach((g, idx) => {
      const y = 280 + idx * 62;
      roundRect(56, y, 470, 52, 10);
      ctx.fillStyle = bg;
      ctx.fill();
      ctx.strokeStyle = line;
      ctx.stroke();
      ctx.fillStyle = accent;
      ctx.font = "800 16px Segoe UI, system-ui, sans-serif";
      ctx.fillText(`#${idx + 1}`, 72, y + 32);
      ctx.fillStyle = text;
      ctx.font = "700 15px Segoe UI, system-ui, sans-serif";
      ctx.fillText(String(g.name || "").slice(0, 28), 108, y + 25);
      ctx.fillStyle = muted;
      ctx.font = "500 12px Segoe UI, system-ui, sans-serif";
      const meta = [
        g.unlocks > 0 ? `${g.unlocks} unlocked` : "",
        g.playtime_seconds > 0 ? fmtDuration(g.playtime_seconds) : "",
      ].filter(Boolean).join(" · ");
      ctx.fillText(meta || "Active", 108, y + 43);
    });
  }

  // Right: Rarest Unlock
  ctx.fillStyle = muted;
  ctx.font = "700 13px Segoe UI, system-ui, sans-serif";
  ctx.fillText("RAREST VERIFIED UNLOCK", 552, 266);
  roundRect(552, 280, 352, 176, 12);
  ctx.fillStyle = bg;
  ctx.fill();
  ctx.strokeStyle = accent;
  ctx.lineWidth = 1.5;
  ctx.stroke();
  const ru = rec.rarest_unlock;
  if (!ru) {
    ctx.fillStyle = muted;
    ctx.font = "500 15px Segoe UI, system-ui, sans-serif";
    ctx.fillText("No verified rare unlocks yet.", 572, 330);
  } else {
    ctx.fillStyle = accent;
    ctx.font = "800 28px Segoe UI, system-ui, sans-serif";
    ctx.fillText(`${Number(ru.rarity_percent).toFixed(1)}% RARE`, 572, 326);
    ctx.fillStyle = text;
    ctx.font = "700 18px Segoe UI, system-ui, sans-serif";
    ctx.fillText(String(ru.title || "").slice(0, 30), 572, 362);
    ctx.fillStyle = muted;
    ctx.font = "500 14px Segoe UI, system-ui, sans-serif";
    ctx.fillText(String(ru.game_name || "Global").slice(0, 34), 572, 390);
    ctx.fillStyle = good;
    ctx.font = "700 14px Segoe UI, system-ui, sans-serif";
    const badgeTxt = [
      ru.grade ? String(ru.grade).toUpperCase() : "",
      ru.xp ? `+${ru.xp} XP` : "",
    ].filter(Boolean).join(" · ");
    if (badgeTxt) ctx.fillText(badgeTxt, 572, 424);
  }

  ctx.fillStyle = muted;
  ctx.font = "500 12px Segoe UI, system-ui, sans-serif";
  ctx.fillText(`Generated locally on ${fmtDate(new Date())} · Universal Portable Achievement Tracker`, 56, 492);

  canvas.toBlob((blob) => {
    if (!blob) return;
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `gaming-recap-${period}.png`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    showToast(`Downloaded ${rec.label || period} Gaming Recap PNG.`, true);
  }, "image/png");
}

async function loadWatchers() {
  const wrap = document.getElementById("watcher-list");
  const emuWrap = document.getElementById("emu-watch-dirs");
  const scanInstChk = document.getElementById("chk-scan-install-dirs");
  const appidWrap = document.getElementById("appid-dir-list");
  const data = await getJson("/api/watchers");
  if (scanInstChk) {
    scanInstChk.checked = Boolean(data.scan_install_dirs);
  }
  if (appidWrap) {
    const adirs = data.appid_dirs || [];
    if (adirs.length === 0) {
      appidWrap.replaceChildren(el("p", "No AppID folders watched yet.", "muted small"));
    } else {
      appidWrap.replaceChildren(
        ...adirs.map((d) => {
          const r = el("div", null, "plugin-row");
          const left = el("div", null, "ach-body");
          left.appendChild(el("span", "AppID Folder", "badge src-game_connector"));
          left.appendChild(el("div", d, "muted watcher-path"));
          r.appendChild(left);
          const rmBtn = el("button", "Remove", "btn small-btn");
          rmBtn.type = "button";
          rmBtn.addEventListener("click", async () => {
            rmBtn.disabled = true;
            try {
              await postAction("/api/actions/remove-appid-dir", { directory: d });
              showToast("Removed watched AppID folder.", true);
              await loadWatchers();
            } catch (err) {
              rmBtn.disabled = false;
              showToast(err.message, false);
            }
          });
          r.appendChild(rmBtn);
          return r;
        })
      );
    }
  }
  if (emuWrap) {
    const emuNodes = [];
    for (const d of data.shadps4_dirs || []) {
      const r = el("div", null, "plugin-row");
      const left = el("div", null, "ach-body");
      left.appendChild(el("span", "shadPS4 (PS4)", "badge plat-ps4"));
      left.appendChild(el("div", d, "muted watcher-path"));
      r.appendChild(left);
      emuNodes.push(r);
    }
    for (const d of data.rpcs3_dirs || []) {
      const r = el("div", null, "plugin-row");
      const left = el("div", null, "ach-body");
      left.appendChild(el("span", "RPCS3 (PS3)", "badge plat-ps3"));
      left.appendChild(el("div", d, "muted watcher-path"));
      r.appendChild(left);
      emuNodes.push(r);
    }
    if (emuNodes.length > 0) {
      emuWrap.replaceChildren(...emuNodes);
    } else {
      emuWrap.replaceChildren();
    }
  }
  if (!wrap) return;
  const watchers = data.file_watchers || [];
  if (watchers.length === 0) {
    wrap.replaceChildren(el("p", "No local achievement files watched yet.", "muted small"));
    return;
  }
  wrap.replaceChildren(
    ...watchers.map((w) => {
      const row = el("div", null, "plugin-row");
      const left = el("div", null, "ach-body");
      left.appendChild(el("div", w.game, "ach-title"));
      const meta = el("div", null, "ach-meta");
      meta.appendChild(el("span", w.format, "badge src-game_connector"));
      meta.appendChild(
        el("span", w.exists ? "File found" : "Waiting for file", `badge ${w.exists ? "src-platform_import" : "muted"}`)
      );
      left.appendChild(meta);
      left.appendChild(el("div", w.file_path, "muted watcher-path"));
      row.appendChild(left);

      const actions = el("div", null, "watcher-actions");
      const syncBtn = el("button", "Sync", "btn small-btn");
      syncBtn.type = "button";
      syncBtn.addEventListener("click", async () => {
        syncBtn.disabled = true;
        try {
          const res = await postAction("/api/actions/sync-watch-file", { id: w.id });
          const msg = res.exists
            ? `${res.game}: ${res.definitions_seen} seen, ${res.newly_unlocked} newly unlocked, ${res.already_unlocked} already unlocked.`
            : `${res.game}: file not found yet.`;
          showToast(msg, res.exists);
          await refresh({ forceAchievements: true });
          await loadWatchers();
        } catch (err) {
          showToast(err.message, false);
        } finally {
          syncBtn.disabled = false;
        }
      });
      const delBtn = el("button", "Remove", "btn small-btn");
      delBtn.type = "button";
      delBtn.addEventListener("click", async () => {
        delBtn.disabled = true;
        try {
          await postAction("/api/actions/remove-watch-file", { id: w.id });
          showToast(`Removed watcher for ${w.game}.`, true);
          await loadWatchers();
        } catch (err) {
          delBtn.disabled = false;
          showToast(err.message, false);
        }
      });
      actions.appendChild(syncBtn);
      actions.appendChild(delBtn);
      row.appendChild(actions);
      return row;
    })
  );
}

async function refresh({ forceAchievements = false } = {}) {
  const status = document.getElementById("status");
  try {
    const [summary, sessions] = await Promise.all([
      getJson("/api/summary"),
      getJson(`/api/sessions?days=${STRIP_DAYS + 1}`),
    ]);
    if (summary && summary.build_id) {
      if (state.buildId && state.buildId !== summary.build_id) {
        const modal = document.getElementById("ach-modal");
        const modalOpen = Boolean(modal && !modal.classList.contains("hidden"));
        const activeTag = document.activeElement ? document.activeElement.tagName : "";
        const isTyping = activeTag === "INPUT" || activeTag === "TEXTAREA";
        if (!modalOpen && !isTyping) {
          showToast("Tracker updated — refreshing automatically...", true);
          window.setTimeout(() => window.location.reload(), 450);
          return;
        }
        state.reloadPending = true;
      } else {
        state.buildId = summary.build_id;
      }
    }
    if (state.reloadPending) {
      const modal = document.getElementById("ach-modal");
      const modalOpen = Boolean(modal && !modal.classList.contains("hidden"));
      const activeTag = document.activeElement ? document.activeElement.tagName : "";
      const isTyping = activeTag === "INPUT" || activeTag === "TEXTAREA";
      if (!modalOpen && !isTyping) {
        window.location.reload();
        return;
      }
    }
    const prevUnlocks = state.lastUnlockCount;
    const curUnlocks = summary.total_unlocks || 0;
    const unlocksChanged = curUnlocks !== prevUnlocks;
    if (
      prevUnlocks >= 0 &&
      curUnlocks > prevUnlocks &&
      ((state.settings && state.settings.notification_mode) || "desktop") === "web"
    ) {
      const diff = curUnlocks - prevUnlocks;
      const latest = (summary.recent_unlocks || [])[0];
      const msg = latest
        ? `Achievement unlocked: "${latest.title}" (${latest.game_name || "Global"})`
        : `${diff} new achievement(s) unlocked!`;
      showToast(msg, true);
    }
    const prevMastered = state.lastMasteredCount;
    const curMastered = (summary.profile_score && summary.profile_score.completed_games) || 0;
    if (prevMastered >= 0 && curMastered > prevMastered) {
      enqueueUnlockPopup({
        title: "100% Game Mastery Achieved!",
        game_name: "Completionist Milestone",
        description: "Every achievement conquered — +250 XP Mastery Bonus awarded!",
        source: "platform_import",
        grade: "platinum",
        xp: 250,
        icon: null,
      });
    }
    state.lastMasteredCount = curMastered;
    state.lastUnlockCount = curUnlocks;
    state.summary = summary;
    state.sessions = sessions;
    state.snapshotAtMs = Date.now();
    syncGameSelects();
    renderOverview();
    if (state.activeTab === "achievements" && (forceAchievements || unlocksChanged || !state.achievements)) {
      await fetchAchievements();
    }
    status.textContent = `Updated ${new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;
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

      const btn = el("button", "Track Game", "btn primary small-btn");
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
  for (const btn of document.querySelectorAll(".tab")) {
    btn.addEventListener("click", () => {
      if (btn.dataset.tab === "achievements") {
        state.achGameFilter = "all";
        const sel = document.getElementById("ach-game-filter");
        if (sel) sel.value = "all";
        switchTab("achievements");
        fetchAchievements().catch((err) => showToast(err.message, false));
      } else {
        switchTab(btn.dataset.tab);
      }
    });
  }

  document.getElementById("btn-view-all-unlocks").addEventListener("click", () => {
    state.achGameFilter = "all";
    state.achStatusFilter = "unlocked";
    document.getElementById("ach-game-filter").value = "all";
    document.getElementById("ach-status-filter").value = "unlocked";
    switchTab("achievements");
    fetchAchievements().catch((err) => showToast(err.message, false));
  });

  // Close popovers ("More" menu & "Filters" popover) on outside click or Escape
  const heroMoreMenu = document.getElementById("hero-more-menu");
  const achMoreFilters = document.getElementById("ach-more-filters");
  document.addEventListener("click", (e) => {
    if (heroMoreMenu && heroMoreMenu.open && !heroMoreMenu.contains(e.target)) {
      heroMoreMenu.open = false;
    }
    if (achMoreFilters && achMoreFilters.open && !achMoreFilters.contains(e.target)) {
      achMoreFilters.open = false;
    }
  });
  if (heroMoreMenu) {
    heroMoreMenu.addEventListener("click", (e) => {
      if (e.target.closest(".menu-item")) {
        heroMoreMenu.open = false;
      }
    });
  }

  const btnHeroRateNotes = document.getElementById("btn-hero-rate-notes");
  const reviewEditorEl = document.getElementById("hero-review-editor");
  if (btnHeroRateNotes && reviewEditorEl) {
    btnHeroRateNotes.addEventListener("click", () => {
      reviewEditorEl.classList.toggle("hidden");
      const moreMenu = document.getElementById("hero-more-menu");
      if (moreMenu) moreMenu.open = false;
      if (!reviewEditorEl.classList.contains("hidden")) {
        const ta = document.getElementById("game-hero-notes-input");
        if (ta) ta.focus();
      }
    });
  }
  const btnHeroReviewDone = document.getElementById("btn-hero-review-done");
  if (btnHeroReviewDone && reviewEditorEl) {
    btnHeroReviewDone.addEventListener("click", () => {
      reviewEditorEl.classList.add("hidden");
    });
  }
  const btnHeroReviewSave = document.getElementById("btn-hero-review-save");
  if (btnHeroReviewSave && reviewEditorEl) {
    btnHeroReviewSave.addEventListener("click", async () => {
      if (!/^\d+$/.test(state.achGameFilter)) return;
      const gid = Number(state.achGameFilter);
      const rawRating = reviewEditorEl.dataset.selectedRating || "";
      const ratingVal = rawRating ? Number(rawRating) : null;
      const ta = document.getElementById("game-hero-notes-input");
      const notesVal = ta ? ta.value : "";
      btnHeroReviewSave.disabled = true;
      try {
        await postAction("/api/actions/set-game-review", {
          game_id: gid,
          rating: ratingVal,
          notes: notesVal,
        });
        reviewEditorEl.classList.add("hidden");
        showToast(
          ratingVal ? `Saved rating (${ratingVal}/10) & notes.` : "Saved game review & notes.",
          true
        );
        await refresh();
      } catch (err) {
        showToast(err.message, false);
      } finally {
        btnHeroReviewSave.disabled = false;
      }
    });
  }

  const btnHeroEditDevs = document.getElementById("btn-hero-edit-devices");
  const devEditor = document.getElementById("hero-devices-editor");
  if (btnHeroEditDevs && devEditor) {
    btnHeroEditDevs.addEventListener("click", () => {
      devEditor.classList.toggle("hidden");
    });
  }
  const btnHeroDevsDone = document.getElementById("btn-hero-devices-done");
  if (btnHeroDevsDone && devEditor) {
    btnHeroDevsDone.addEventListener("click", () => {
      devEditor.classList.add("hidden");
    });
  }

  const btnHeroCols = document.getElementById("btn-hero-collections");
  const colEditor = document.getElementById("hero-collections-editor");
  if (btnHeroCols && colEditor) {
    btnHeroCols.addEventListener("click", () => {
      colEditor.classList.toggle("hidden");
    });
  }
  const btnHeroColsDone = document.getElementById("btn-hero-collections-done");
  if (btnHeroColsDone && colEditor) {
    btnHeroColsDone.addEventListener("click", () => {
      colEditor.classList.add("hidden");
    });
  }
  const btnHeroNewCol = document.getElementById("btn-hero-new-collection");
  if (btnHeroNewCol) {
    btnHeroNewCol.addEventListener("click", async () => {
      if (!/^\d+$/.test(state.achGameFilter)) return;
      const gid = Number(state.achGameFilter);
      const rawName = window.prompt(
        "Create a new custom collection (e.g. Co-op, Soulsborne, Platinum Hunt):"
      );
      if (!rawName || !rawName.trim()) return;
      try {
        const res = await postAction("/api/actions/create-collection", {
          name: rawName.trim(),
        });
        const newCol = res.collection;
        const game = state.summary && state.summary.games.find((g) => g.id === gid);
        const curIds = Array.isArray(game && game.collection_ids) ? game.collection_ids : [];
        if (newCol && newCol.id) {
          await postAction("/api/actions/set-game-collections", {
            game_id: gid,
            collection_ids: Array.from(new Set([...curIds, newCol.id])),
          });
        }
        showToast(`Created collection "${newCol ? newCol.name : rawName.trim()}" and added this game.`, true);
        await refresh();
      } catch (err) {
        showToast(err.message, false);
      }
    });
  }

  const btnHeroSyncGame = document.getElementById("btn-hero-sync-game");
  if (btnHeroSyncGame) {
    btnHeroSyncGame.addEventListener("click", async () => {
      if (!/^\d+$/.test(state.achGameFilter)) return;
      const gid = Number(state.achGameFilter);
      btnHeroSyncGame.disabled = true;
      btnHeroSyncGame.textContent = "Syncing...";
      try {
        const res = await postAction("/api/actions/sync-game", { game_id: gid });
        const parts = [];
        if (res.newly_unlocked > 0) parts.push(`${res.newly_unlocked} newly unlocked`);
        if (res.save_files_synced > 0) parts.push(`${res.save_files_synced} save file(s) synced`);
        if (res.save_playtime_updated) parts.push("save playtime synced");
        if (res.steam_definitions > 0) parts.push(`${res.steam_definitions} Steam achievements`);
        if (res.psn_definitions > 0) parts.push(`${res.psn_definitions} PSN trophies`);
        if (res.guides_matched > 0) parts.push(`${res.guides_matched} guides`);
        if (res.game_icon_updated) parts.push("cover art updated");
        if (res.icons_downloaded > 0) parts.push(`${res.icons_downloaded} achievement icons`);
        let msg =
          parts.length > 0
            ? `Synced "${res.game_name}": ${parts.join(", ")}.`
            : `"${res.game_name}" is already up to date.`;
        if (res.steam_privacy_blocked) {
          msg += " Note: Steam blocked online unlocks — set Steam Profile → Privacy Settings → 'Game details' to Public.";
        }
        showToast(msg, !res.steam_privacy_blocked || res.newly_unlocked > 0);
        await refresh({ forceAchievements: true });
      } catch (err) {
        showToast(err.message, false);
      } finally {
        btnHeroSyncGame.disabled = false;
        btnHeroSyncGame.textContent = "Sync Game";
      }
    });
  }

  // Sidebar library search, platform chips, sort, and "/" shortcut
  const searchInput = document.getElementById("game-search");
  searchInput.addEventListener("input", (e) => {
    state.gameSearch = e.target.value;
    state.gamesShown = GAMES_PAGE_SIZE;
    renderSidebarLibrary();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "/" && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) {
      e.preventDefault();
      searchInput.focus();
    }
  });
  for (const chip of document.querySelectorAll("[data-lib-filter]")) {
    chip.addEventListener("click", () => {
      state.libFilter = chip.dataset.libFilter;
      state.gamesShown = GAMES_PAGE_SIZE;
      for (const c of document.querySelectorAll("[data-lib-filter]")) {
        c.classList.toggle("active", c === chip);
      }
      renderSidebarLibrary();
    });
  }
  document.getElementById("game-sort").addEventListener("change", (e) => {
    state.gameSort = e.target.value;
    state.gamesShown = GAMES_PAGE_SIZE;
    renderSidebarLibrary();
  });
  document.getElementById("lib-device-filter").addEventListener("change", (e) => {
    state.libDeviceFilter = e.target.value;
    state.gamesShown = GAMES_PAGE_SIZE;
    renderSidebarLibrary();
  });
  document.getElementById("lib-status-filter").addEventListener("change", (e) => {
    state.libStatusFilter = e.target.value;
    state.gamesShown = GAMES_PAGE_SIZE;
    renderSidebarLibrary();
  });
  const libColFilter = document.getElementById("lib-collection-filter");
  if (libColFilter) {
    libColFilter.addEventListener("change", (e) => {
      state.libCollectionFilter = e.target.value;
      state.gamesShown = GAMES_PAGE_SIZE;
      renderSidebarLibrary();
    });
  }
  const setThemeSel = document.getElementById("set-theme");
  if (setThemeSel) {
    setThemeSel.addEventListener("change", (e) => {
      applyTheme(e.target.value);
    });
  }
  const setAccentInp = document.getElementById("set-accent-color");
  for (const sw of document.querySelectorAll(".accent-swatch")) {
    sw.addEventListener("click", () => {
      const hex = sw.dataset.accentPreset || "";
      state.settings.accent_color = hex;
      applyAccentColor(hex);
    });
  }
  if (setAccentInp) {
    setAccentInp.addEventListener("input", (e) => {
      state.settings.accent_color = e.target.value;
      applyAccentColor(e.target.value);
    });
  }
  const btnResetAccent = document.getElementById("btn-reset-accent");
  if (btnResetAccent) {
    btnResetAccent.addEventListener("click", () => {
      state.settings.accent_color = "";
      applyAccentColor("");
    });
  }
  document.getElementById("btn-export-card").addEventListener("click", exportTrophyCardPng);
  document.getElementById("btn-hero-sync-psn").addEventListener("click", async (e) => {
    if (!/^\d+$/.test(state.achGameFilter)) return;
    const gid = Number(state.achGameFilter);
    const btn = e.currentTarget;
    btn.disabled = true;
    btn.textContent = "Searching PSN...";
    try {
      let res = await postAction("/api/actions/fetch-psn-catalog", {
        game_id: gid,
        cache_icons: true,
      });
      if (!res.matched) {
        const manualNp = window.prompt(
          "Could not auto-resolve a PSN Trophy ID from PlayStation Store + your account/friends/lookup profiles. Paste an NPWR ID (e.g. NPWR15587_00) to link manually:"
        );
        if (manualNp && manualNp.trim()) {
          btn.textContent = "Fetching PSN...";
          res = await postAction("/api/actions/fetch-psn-catalog", {
            game_id: gid,
            np_communication_id: manualNp.trim(),
            cache_icons: true,
          });
        }
      }
      if (res.matched) {
        showToast(
          `Loaded ${res.definitions_imported} PSN trophies (${res.np_communication_id}, ${res.icons_downloaded} icons cached).`,
          res.definitions_imported > 0
        );
        await refresh({ forceAchievements: true });
      } else {
        showToast(
          "Could not match PSN trophies automatically. Add optional PSN lookup handles in Manage & Sync or paste an NPWR ID.",
          false
        );
      }
    } catch (err) {
      showToast(err.message, false);
    } finally {
      btn.disabled = false;
      btn.textContent = "Sync PSN Trophies";
    }
  });
  document.getElementById("btn-hero-sync-steam").addEventListener("click", async (e) => {
    if (!/^\d+$/.test(state.achGameFilter)) return;
    const gid = Number(state.achGameFilter);
    const btn = e.currentTarget;
    btn.disabled = true;
    btn.textContent = "Fetching...";
    try {
      let res = await postAction("/api/actions/match-steam-catalog", {
        game_id: gid,
        cache_icons: true,
      });
      if (res.definitions_imported === 0 && res.unmatched > 0) {
        const manualVal = window.prompt(
          "Could not auto-match this title on Steam. Paste EITHER its Steam store name (e.g. Drunken Goddess Reflux) OR numeric Steam AppID (e.g. 1748620):"
        );
        if (manualVal && manualVal.trim()) {
          const cleanVal = manualVal.trim();
          const payload = /^\d+$/.test(cleanVal)
            ? { game_id: gid, steam_app_id: cleanVal, cache_icons: true }
            : { game_id: gid, search_title: cleanVal, cache_icons: true };
          res = await postAction("/api/actions/match-steam-catalog", payload);
        }
      }
      const msg =
        res.definitions_imported > 0
          ? `Loaded ${res.definitions_imported} Steam achievement(s) (${res.icons_downloaded} icons cached).`
          : res.unmatched > 0
            ? "Could not match this game on Steam automatically."
            : "This Steam AppID has 0 achievements (or is already synced).";
      showToast(msg, res.definitions_imported > 0);
      await refresh({ forceAchievements: true });
    } catch (err) {
      showToast(err.message, false);
    } finally {
      btn.disabled = false;
      btn.textContent = "Sync Steam List";
    }
  });
  document.getElementById("btn-hero-fetch-guide").addEventListener("click", async (e) => {
    if (!/^\d+$/.test(state.achGameFilter)) return;
    const gid = Number(state.achGameFilter);
    const btn = e.currentTarget;
    btn.disabled = true;
    btn.textContent = "Fetching Guide...";
    try {
      const res = await postAction("/api/actions/fetch-game-guides", { game_id: gid });
      if (res.matched > 0 || res.missable_marked > 0) {
        const missNote = res.missable_marked > 0 ? `, ${res.missable_marked} missable flagged` : "";
        showToast(
          `Cached requirements for ${res.matched} achievement(s)${missNote} · Credit: ${res.source_label || "Guide"}.`,
          true
        );
        await refresh({ forceAchievements: true });
      } else {
        showToast(
          `No matching PowerPyx or Steam Community guide found for "${res.game_name}". You can still add personal notes in any achievement card.`,
          false
        );
      }
    } catch (err) {
      showToast(err.message, false);
    } finally {
      btn.disabled = false;
      btn.textContent = "Load Unlock Guide";
    }
  });
  document.getElementById("btn-hero-link-file").addEventListener("click", async (e) => {
    if (!/^\d+$/.test(state.achGameFilter)) return;
    const gid = Number(state.achGameFilter);
    const game = state.summary && state.summary.games.find((g) => g.id === gid);
    const label = game ? game.name : `Game #${gid}`;
    const btn = e.currentTarget;
    btn.disabled = true;
    btn.textContent = "Searching...";
    try {
      let chosenPath = null;
      try {
        const found = await postAction("/api/actions/find-game-achievement-file", { game_id: gid });
        if (found.files && found.files.length > 0) {
          const top = found.files[0];
          const okAuto = window.confirm(
            `Found local achievement file for ${label}:\n${top.file_path}\n\nClick OK to link & sync it now, or Cancel to pick a different file.`
          );
          if (okAuto) chosenPath = top.file_path;
        }
      } catch (_err) {
        // Fall through to native file picker / prompt
      }
      if (!chosenPath) {
        btn.textContent = "Choose File...";
        try {
          const browsed = await postAction("/api/actions/browse-achievement-file", {
            title: `Select achievement file for ${label}`,
          });
          if (browsed && browsed.file_path) {
            chosenPath = browsed.file_path;
          } else if (browsed && browsed.supported) {
            return; // User cancelled native Windows file dialog
          }
        } catch (_err) {
          // Non-Windows or dialog unavailable -> fallback prompt
        }
      }
      if (!chosenPath) {
        const rawPath = window.prompt(
          `Paste the full path to ${label}'s local achievement file (achievements.json, achievements.ini, or achievements.txt):`
        );
        if (!rawPath || !rawPath.trim()) return;
        chosenPath = rawPath.trim();
      }
      btn.textContent = "Linking...";
      const res = await postAction("/api/actions/add-watch-file", {
        game_id: gid,
        file_path: chosenPath,
        format: "auto",
        sync: true,
      });
      const msg = res.exists
        ? `Linked & synced ${res.game} (${res.format}): ${res.newly_unlocked} newly unlocked, ${res.already_unlocked} already unlocked.`
        : `Linked ${res.game} (${res.format}) — waiting for file to appear.`;
      showToast(msg, true);
      await loadWatchers();
      await refresh({ forceAchievements: true });
    } catch (err) {
      showToast(err.message, false);
    } finally {
      btn.disabled = false;
      btn.textContent = "Link Save File";
    }
  });
  document.getElementById("btn-hero-set-icon").addEventListener("click", () => {
    if (!/^\d+$/.test(state.achGameFilter)) return;
    const inp = document.getElementById("hero-icon-file");
    if (inp) {
      inp.value = "";
      inp.click();
    }
  });
  const btnHeroSetBanner = document.getElementById("btn-hero-set-banner");
  if (btnHeroSetBanner) {
    btnHeroSetBanner.addEventListener("click", () => {
      if (!/^\d+$/.test(state.achGameFilter)) return;
      const inp = document.getElementById("hero-banner-file");
      if (inp) {
        inp.value = "";
        inp.click();
      }
    });
  }
  const btnHeroClearBanner = document.getElementById("btn-hero-clear-banner");
  if (btnHeroClearBanner) {
    btnHeroClearBanner.addEventListener("click", async () => {
      if (!/^\d+$/.test(state.achGameFilter)) return;
      const gid = Number(state.achGameFilter);
      btnHeroClearBanner.disabled = true;
      try {
        await postAction("/api/actions/set-game-icon", {
          game_id: gid,
          clear_hero: true,
        });
        showToast("Cleared custom hero banner.", true);
        await refresh();
      } catch (err) {
        showToast(err.message, false);
      } finally {
        btnHeroClearBanner.disabled = false;
      }
    });
  }
  const heroBannerInput = document.getElementById("hero-banner-file");
  if (heroBannerInput) {
    heroBannerInput.addEventListener("change", (e) => {
      if (!/^\d+$/.test(state.achGameFilter)) return;
      const gid = Number(state.achGameFilter);
      const input = e.currentTarget;
      const file = input.files && input.files[0];
      if (!file) return;
      if (file.size > 2 * 1024 * 1024) {
        showToast("Hero banner must be 2 MB or smaller (PNG, JPEG, WebP, or GIF).", false);
        input.value = "";
        return;
      }
      const reader = new FileReader();
      reader.onload = async () => {
        try {
          await postAction("/api/actions/set-game-icon", {
            game_id: gid,
            target: "hero",
            data_base64: String(reader.result || ""),
          });
          showToast("Updated custom hero banner.", true);
          await refresh();
        } catch (err) {
          showToast(err.message, false);
        } finally {
          input.value = "";
        }
      };
      reader.onerror = () => {
        showToast("Could not read selected banner image.", false);
        input.value = "";
      };
      reader.readAsDataURL(file);
    });
  }
  const btnHeroUseSideIcon = document.getElementById("btn-hero-use-sidebar-icon");
  if (btnHeroUseSideIcon) {
    btnHeroUseSideIcon.addEventListener("click", async () => {
      if (!/^\d+$/.test(state.achGameFilter)) return;
      const gid = Number(state.achGameFilter);
      btnHeroUseSideIcon.disabled = true;
      try {
        await postAction("/api/actions/set-game-icon", {
          game_id: gid,
          use_sidebar_icon: true,
        });
        showToast("Updated cover to use the sidebar icon.", true);
        await refresh({ forceAchievements: false });
      } catch (err) {
        showToast(err.message, false);
      } finally {
        btnHeroUseSideIcon.disabled = false;
      }
    });
  }
  document.getElementById("hero-icon-file").addEventListener("change", (e) => {
    if (!/^\d+$/.test(state.achGameFilter)) return;
    const gid = Number(state.achGameFilter);
    const input = e.currentTarget;
    const file = input.files && input.files[0];
    if (!file) return;
    if (file.size > 2 * 1024 * 1024) {
      showToast("Cover icon must be 2 MB or smaller (PNG, JPEG, WebP, or GIF).", false);
      input.value = "";
      return;
    }
    const reader = new FileReader();
    reader.onload = async () => {
      try {
        await postAction("/api/actions/set-game-icon", {
          game_id: gid,
          data_base64: String(reader.result || ""),
        });
        showToast("Updated custom cover icon.", true);
        await refresh({ forceAchievements: true });
      } catch (err) {
        showToast(err.message, false);
      } finally {
        input.value = "";
      }
    };
    reader.onerror = () => {
      showToast("Could not read selected image file.", false);
      input.value = "";
    };
    reader.readAsDataURL(file);
  });
  document.getElementById("btn-hero-category").addEventListener("click", async (e) => {
    if (!/^\d+$/.test(state.achGameFilter)) return;
    const gid = Number(state.achGameFilter);
    const nextCat = e.currentTarget.dataset.nextCategory || "app";
    try {
      const res = await postAction("/api/actions/set-game-category", {
        game_id: gid,
        category: nextCat,
      });
      showToast(
        nextCat === "app"
          ? `Moved "${res.name}" to Apps (excluded from game counts & playtime).`
          : `Moved "${res.name}" back to Games.`,
        true
      );
      await refresh({ forceAchievements: true });
    } catch (err) {
      showToast(err.message, false);
    }
  });
  const btnHeroStartRun = document.getElementById("btn-hero-start-run");
  if (btnHeroStartRun) {
    btnHeroStartRun.addEventListener("click", () => {
      if (!/^\d+$/.test(state.achGameFilter)) return;
      promptAndStartReplayRun(Number(state.achGameFilter));
    });
  }
  const btnHeroRename = document.getElementById("btn-hero-rename-game");
  if (btnHeroRename) {
    btnHeroRename.addEventListener("click", async () => {
      if (!/^\d+$/.test(state.achGameFilter)) return;
      const gid = Number(state.achGameFilter);
      const cur = (state.games || []).find((g) => g.id === gid);
      const curName = cur ? cur.name : "";
      const menu = document.getElementById("hero-more-menu");
      if (menu) menu.open = false;
      const nextName = window.prompt("Enter the correct game name:", curName);
      if (!nextName || !nextName.trim() || nextName.trim() === curName) return;
      try {
        const res = await postAction("/api/actions/rename-game", {
          game_id: gid,
          new_name: nextName.trim(),
        });
        showToast(`Renamed to "${res.name}".`, true);
        await refresh({ forceAchievements: true });
      } catch (err) {
        showToast(err.message, false);
      }
    });
  }
  const btnHeroMerge = document.getElementById("btn-hero-merge-game");
  if (btnHeroMerge) {
    btnHeroMerge.addEventListener("click", () => {
      if (!/^\d+$/.test(state.achGameFilter)) return;
      const gid = String(state.achGameFilter);
      switchTab("manage");
      const moreTools = document.querySelector(".advanced-tools");
      if (moreTools) moreTools.open = true;
      const srcSel = document.getElementById("merge-source-select");
      if (srcSel) {
        srcSel.value = gid;
        srcSel.scrollIntoView({ behavior: "smooth", block: "center" });
      }
      showToast("Pick the main game to keep under Merge Duplicate Games, then click Merge Games.", true);
    });
  }
  const btnHeroUnlink = document.getElementById("btn-hero-unlink-match");
  if (btnHeroUnlink) {
    btnHeroUnlink.addEventListener("click", async () => {
      if (!/^\d+$/.test(state.achGameFilter)) return;
      const gid = Number(state.achGameFilter);
      const game = state.summary && state.summary.games.find((g) => g.id === gid);
      const label = game ? game.name : `Game #${gid}`;
      const ok = window.confirm(
        `Unlink Steam/PSN store data from "${label}"?\n\nThis removes the mismatched store achievements and cover art (your playtime and sessions are kept) and stops future scans from auto-matching the wrong store game.`
      );
      if (!ok) return;
      try {
        const res = await postAction("/api/actions/unlink-platform-match", {
          game_id: gid,
          disable_auto_match: true,
        });
        showToast(
          `Unlinked store match from "${res.name}" (${res.achievements_removed} mismatched achievements cleared).`,
          true
        );
        await refresh({ forceAchievements: true });
      } catch (err) {
        showToast(err.message, false);
      }
    });
  }
  const heroHideBtn = document.getElementById("btn-hero-hide");
  if (heroHideBtn) {
    heroHideBtn.addEventListener("click", async (e) => {
      if (!/^\d+$/.test(state.achGameFilter)) return;
      const gid = Number(state.achGameFilter);
      const nextHidden = e.currentTarget.dataset.nextHidden === "true";
      try {
        const res = await postAction("/api/actions/set-game-hidden", {
          game_id: gid,
          hidden: nextHidden,
        });
        if (nextHidden) {
          showToast(
            `Hid "${res.name}" from your profile & achievements. Restore it anytime under Library → Hidden.`,
            true
          );
          state.achGameFilter = "all";
          const sel = document.getElementById("ach-game-filter");
          if (sel) sel.value = "all";
          switchTab("overview");
        } else {
          showToast(`Restored "${res.name}" back to your profile.`, true);
        }
        await refresh({ forceAchievements: true });
      } catch (err) {
        showToast(err.message, false);
      }
    });
  }
  document.getElementById("btn-classify-apps").addEventListener("click", async () => {
    try {
      const res = await postAction("/api/actions/classify-apps", {});
      const msg =
        res.count > 0
          ? `Moved ${res.count} app(s)/launcher(s) to Apps: ${res.reclassified.join(", ")}.`
          : "No additional non-game apps or launchers found in Games.";
      document.getElementById("backup-info").textContent = msg;
      showToast(msg, true);
      await refresh();
    } catch (err) {
      showToast(err.message, false);
    }
  });
  const btnTestOcr = document.getElementById("btn-test-screen-ocr");
  if (btnTestOcr) {
    btnTestOcr.addEventListener("click", async () => {
      const info = document.getElementById("screen-watcher-info");
      btnTestOcr.disabled = true;
      btnTestOcr.textContent = "Testing OCR...";
      if (info) info.textContent = "Running 1-shot offline Windows OCR check in RAM...";
      try {
        const res = await postAction("/api/actions/test-screen-ocr", {});
        const msg = res.ok
          ? `Offline Windows OCR ready (${res.language}) — scanned in ${res.elapsed_ms} ms (${res.chars_detected} chars visible).`
          : (res.error || "Windows OCR is unavailable.");
        if (info) info.textContent = msg;
        showToast(msg, Boolean(res.ok));
      } catch (err) {
        if (info) info.textContent = err.message;
        showToast(err.message, false);
      } finally {
        btnTestOcr.disabled = false;
        btnTestOcr.textContent = "Test Offline OCR";
      }
    });
  }

  const formAddVr = document.getElementById("form-add-visual-rule");
  if (formAddVr) {
    formAddVr.addEventListener("submit", async (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      try {
        const res = await postAction("/api/actions/add-visual-rule", {
          game: String(fd.get("game") || "").trim(),
          achievement_title: String(fd.get("achievement_title") || "").trim(),
          phrases: String(fd.get("phrases") || "").trim(),
          context_phrases: String(fd.get("context_phrases") || "").trim(),
          zone: String(fd.get("zone") || "any").trim(),
        });
        e.target.reset();
        showToast(`Added visual trigger for "${res.rule.achievement_title}".`, true);
        await loadVisualRules();
      } catch (err) {
        showToast(err.message, false);
      }
    });
  }

  const btnRestartApp = document.getElementById("btn-restart-app");
  if (btnRestartApp) {
    btnRestartApp.addEventListener("click", async () => {
      btnRestartApp.disabled = true;
      btnRestartApp.textContent = "Restarting...";
      state.restarting = true;
      showToast("Restarting background tracker — reconnecting automatically...", true);
      try {
        await postAction("/api/actions/restart-app", {});
      } catch (_err) {
        // Expected if socket closes mid-response
      }
      // Wait up to 10s for the fresh background process to bind and respond, then reload
      const started = Date.now();
      const pollBack = async () => {
        try {
          const resp = await fetch("/api/v1/health", { cache: "no-store" });
          if (resp.ok) {
            window.location.reload();
            return;
          }
        } catch (_e) {}
        if (Date.now() - started < 10000) {
          window.setTimeout(pollBack, 350);
        } else {
          state.restarting = false;
          btnRestartApp.disabled = false;
          btnRestartApp.textContent = "Restart Background App";
          showToast("Background tracker took longer than expected — refresh the page to reconnect.", false);
        }
      };
      window.setTimeout(pollBack, 650);
    });
  }

  document.getElementById("btn-toggle-startup").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    const nextEnabled = !state.startupEnabled;
    try {
      const res = await postAction("/api/actions/set-startup", { enabled: nextEnabled });
      state.startupEnabled = Boolean(res.enabled);
      showToast(
        state.startupEnabled
          ? "Enabled Start with Windows (System Tray)."
          : "Disabled Start with Windows.",
        true
      );
      await loadStartupStatus();
    } catch (err) {
      btn.disabled = false;
      showToast(err.message, false);
    }
  });
  document.getElementById("game-hero-status").addEventListener("change", async (e) => {
    if (!/^\d+$/.test(state.achGameFilter)) return;
    const gid = Number(state.achGameFilter);
    const val = e.target.value || null;
    try {
      await postAction("/api/actions/set-game-status", { game_id: gid, status: val });
      showToast(val ? `Status set to ${GAME_STATUS_LABELS[val] || val}.` : "Cleared game status.", true);
      await refresh();
    } catch (err) {
      showToast(err.message, false);
    }
  });
  const btnAutoFindAppid = document.getElementById("btn-auto-find-appid-dirs");
  const permBox = document.getElementById("device-scan-permission");
  const btnPermConfirm = document.getElementById("btn-device-scan-confirm");
  const btnPermCancel = document.getElementById("btn-device-scan-cancel");
  const scanResultsWrap = document.getElementById("device-scan-results");

  function renderDeviceScanResults(res) {
    if (!scanResultsWrap) return;
    const matched = res.matched_files || [];
    const unmatched = res.unmatched_files || [];
    if (matched.length === 0 && unmatched.length === 0) {
      scanResultsWrap.replaceChildren();
      scanResultsWrap.classList.add("hidden");
      return;
    }
    const nodes = [];
    if (matched.length > 0) {
      nodes.push(el("div", `Auto-linked & synced (${matched.length})`, "small muted"));
      for (const m of matched) {
        const card = el("div", "", "device-scan-card");
        const head = el("div", "", "device-scan-card-head");
        head.append(
          el("strong", m.game_name || m.folder_hint, "small"),
          el(
            "span",
            `${m.unlocked_count}/${m.entries_total} unlocked` +
              (m.newly_unlocked > 0 ? ` · +${m.newly_unlocked} new` : ""),
            "badge"
          )
        );
        card.append(head, el("div", m.path, "device-scan-path"));
        nodes.push(card);
      }
    }
    if (unmatched.length > 0) {
      nodes.push(
        el(
          "div",
          `Found on PC — choose a game to link (${unmatched.length})`,
          "small muted"
        )
      );
      const gamesSorted = [...(state.games || [])]
        .filter((g) => (g.category || "game") !== "app" && !g.hidden)
        .sort((a, b) => a.name.localeCompare(b.name));
      for (const u of unmatched) {
        const card = el("div", "", "device-scan-card");
        const head = el("div", "", "device-scan-card-head");
        const when = u.modified_at ? ` · updated ${fmtDate(u.modified_at)}` : "";
        head.append(
          el("strong", u.folder_hint || "Achievement file", "small"),
          el("span", `${u.unlocked_count}/${u.entries_total} unlocked${when}`, "badge")
        );
        const linkRow = el("div", "", "device-scan-link-row");
        const sel = document.createElement("select");
        sel.className = "input compact-select";
        sel.setAttribute("aria-label", `Choose game for ${u.folder_hint || u.path}`);
        const opt0 = document.createElement("option");
        opt0.value = "";
        opt0.textContent = "Choose a game...";
        sel.append(opt0);
        for (const g of gamesSorted) {
          const opt = document.createElement("option");
          opt.value = g.name;
          opt.textContent = g.name;
          sel.append(opt);
        }
        const btnLink = el("button", "Link & Sync", "btn small-btn primary");
        btnLink.type = "button";
        const rowStatus = el("span", "", "small muted");
        btnLink.addEventListener("click", async () => {
          const chosen = sel.value;
          if (!chosen) {
            showToast("Pick a game from the dropdown first.", false);
            return;
          }
          btnLink.disabled = true;
          btnLink.textContent = "Linking...";
          try {
            const lr = await postAction("/api/actions/add-watch-file", {
              game: chosen,
              file_path: u.path,
              format: u.format || "auto",
              sync: true,
            });
            const lmsg = `Linked to ${chosen} (${lr.newly_unlocked} newly unlocked, ${lr.definitions_seen} entries).`;
            rowStatus.textContent = lmsg;
            btnLink.textContent = "Linked ✓";
            sel.disabled = true;
            showToast(lmsg, true);
            await loadWatchers();
            await refresh({ forceAchievements: true });
          } catch (err) {
            btnLink.disabled = false;
            btnLink.textContent = "Link & Sync";
            showToast(err.message, false);
          }
        });
        linkRow.append(sel, btnLink, rowStatus);
        card.append(head, el("div", u.path, "device-scan-path"), linkRow);
        nodes.push(card);
      }
    }
    scanResultsWrap.replaceChildren(...nodes);
    scanResultsWrap.classList.remove("hidden");
  }

  if (btnAutoFindAppid) {
    btnAutoFindAppid.addEventListener("click", () => {
      if (permBox) {
        permBox.classList.remove("hidden");
      }
    });
  }
  if (btnPermCancel && permBox) {
    btnPermCancel.addEventListener("click", () => {
      permBox.classList.add("hidden");
    });
  }
  if (btnPermConfirm) {
    btnPermConfirm.addEventListener("click", async () => {
      const info = document.getElementById("appid-dir-info");
      if (permBox) permBox.classList.add("hidden");
      if (btnAutoFindAppid) {
        btnAutoFindAppid.disabled = true;
        btnAutoFindAppid.textContent = "Scanning PC...";
      }
      if (info) {
        info.textContent =
          "Scanning AppData, LocalAppData, LocalLow, ProgramData, Documents, Saved Games, and game folders...";
      }
      try {
        const res = await postAction("/api/actions/scan-device-achievement-files", {
          permission_granted: true,
        });
        const total = res.total_found || 0;
        const matched = res.matched_count || 0;
        const unmatched = res.unmatched_count || 0;
        let msg;
        if (total === 0) {
          msg = "No local achievement files found in standard Windows or game folders.";
        } else {
          msg =
            `Found ${total} achievement file(s): ${matched} auto-linked (${res.total_newly_unlocked} newly unlocked)` +
            (unmatched > 0 ? `, ${unmatched} ready to link below.` : ".");
        }
        if (info) info.textContent = msg;
        renderDeviceScanResults(res);
        showToast(msg, total > 0);
        await loadWatchers();
        if (res.total_newly_unlocked > 0) await refresh({ forceAchievements: true });
      } catch (err) {
        if (info) info.textContent = err.message;
        showToast(err.message, false);
      } finally {
        if (btnAutoFindAppid) {
          btnAutoFindAppid.disabled = false;
          btnAutoFindAppid.textContent = "Scan PC for Achievement Files";
        }
      }
    });
  }
  const chkScanInstall = document.getElementById("chk-scan-install-dirs");
  if (chkScanInstall) {
    chkScanInstall.addEventListener("change", async () => {
      const enabled = Boolean(chkScanInstall.checked);
      const info = document.getElementById("appid-dir-info");
      chkScanInstall.disabled = true;
      try {
        const res = await postAction("/api/actions/set-watcher-options", {
          scan_install_dirs: enabled,
          sync: enabled,
        });
        const msg = enabled
          ? `Install-folder scanning enabled (${res.games_synced} game(s) synced, ${res.total_newly_unlocked} newly unlocked).`
          : "Disabled automatic install-folder achievement scanning.";
        if (info) info.textContent = msg;
        showToast(msg, true);
        if (enabled && res.total_newly_unlocked > 0) {
          await refresh({ forceAchievements: true });
        }
      } catch (err) {
        chkScanInstall.checked = !enabled;
        if (info) info.textContent = err.message;
        showToast(err.message, false);
      } finally {
        chkScanInstall.disabled = false;
      }
    });
  }
  document.getElementById("form-appid-dir").addEventListener("submit", async (e) => {
    e.preventDefault();
    const info = document.getElementById("appid-dir-info");
    const dir = String(document.getElementById("appid-dir-path").value || "").trim();
    info.textContent = "Scanning AppID subfolders and syncing matching games...";
    try {
      const res = await postAction("/api/actions/add-appid-dir", { directory: dir, sync: true });
      document.getElementById("appid-dir-path").value = "";
      const msg = res.exists
        ? `Watching AppID folder: synced ${res.games_synced} matching game(s), ${res.total_newly_unlocked} newly unlocked.`
        : "Saved AppID folder (waiting for directory to appear).";
      info.textContent = msg;
      showToast(msg, true);
      await loadWatchers();
      await refresh({ forceAchievements: true });
    } catch (err) {
      info.textContent = err.message;
      showToast(err.message, false);
    }
  });
  document.getElementById("btn-export-hints").addEventListener("click", async () => {
    const gid = Number(document.getElementById("hint-export-game").value);
    const info = document.getElementById("hint-pack-info");
    if (!gid) return;
    try {
      const pack = await getJson(`/api/hints/export?game_id=${gid}`);
      const blob = new Blob([JSON.stringify(pack, null, 2) + "\n"], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `hints-game-${gid}.json`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      info.textContent = `Exported hint pack for ${pack.game || "game"} (${(pack.achievements || []).length} entries).`;
      showToast("Downloaded hint pack JSON.", true);
    } catch (err) {
      info.textContent = err.message;
      showToast(err.message, false);
    }
  });
  document.getElementById("btn-import-hints").addEventListener("click", async () => {
    const fileInput = document.getElementById("hint-import-file");
    const info = document.getElementById("hint-pack-info");
    const file = fileInput.files && fileInput.files[0];
    if (!file) {
      showToast("Choose a .json hint pack file first.", false);
      return;
    }
    try {
      const raw = await file.text();
      const pack = JSON.parse(raw);
      const res = await postAction("/api/actions/import-hints", { pack });
      const msg = `Imported hints for ${res.game_name}: ${res.hints_written} hint(s) written (${res.achievements_matched} matched, ${res.achievements_unmatched} unmatched).`;
      info.textContent = msg;
      fileInput.value = "";
      showToast(msg, true);
    } catch (err) {
      info.textContent = err.message;
      showToast(err.message, false);
    }
  });

  document.getElementById("btn-games-more").addEventListener("click", () => {
    state.gamesShown += GAMES_PAGE_SIZE;
    renderSidebarLibrary();
  });

  const folderInput = document.getElementById("extra-games-folder");
  try {
    const saved = localStorage.getItem(FOLDER_STORAGE_KEY);
    if (saved) folderInput.value = saved;
  } catch (_e) {
    // Ignore storage restrictions
  }
  const btnRecapMonth = document.getElementById("btn-recap-month");
  const btnRecapYear = document.getElementById("btn-recap-year");
  const btnExportRecap = document.getElementById("btn-export-recap");
  if (btnRecapMonth) {
    btnRecapMonth.addEventListener("click", () => {
      state.recapPeriod = "month";
      renderRecapCard();
  renderAnalytics();
    });
  }
  if (btnRecapYear) {
    btnRecapYear.addEventListener("click", () => {
      state.recapPeriod = "year";
      renderRecapCard();
  renderAnalytics();
    });
  }
  if (btnExportRecap) {
    btnExportRecap.addEventListener("click", exportRecapCardPng);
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
    state.achGroupFilter = "all";
    reloadAchievements();
  });
  document.getElementById("ach-platform-filter").addEventListener("change", (e) => {
    state.achPlatformFilter = e.target.value;
    updateAchMoreFiltersSummary();
    reloadAchievements();
  });
  document.getElementById("ach-source-filter").addEventListener("change", (e) => {
    state.achSourceFilter = e.target.value;
    updateAchMoreFiltersSummary();
    reloadAchievements();
  });
  document.getElementById("ach-status-filter").addEventListener("change", (e) => {
    state.achStatusFilter = e.target.value;
    reloadAchievements();
  });
  document.getElementById("ach-grade-filter").addEventListener("change", (e) => {
    state.achGradeFilter = e.target.value;
    updateAchMoreFiltersSummary();
    reloadAchievements();
  });
  document.getElementById("ach-hidden-filter").addEventListener("change", (e) => {
    state.achHiddenFilter = e.target.value;
    updateAchMoreFiltersSummary();
    reloadAchievements();
  });
  const btnResetAchFilters = document.getElementById("btn-ach-reset-filters");
  if (btnResetAchFilters) {
    btnResetAchFilters.addEventListener("click", () => {
      state.achPlatformFilter = "all";
      state.achSourceFilter = "all";
      state.achGradeFilter = "all";
      state.achHiddenFilter = "all";
      document.getElementById("ach-platform-filter").value = "all";
      document.getElementById("ach-source-filter").value = "all";
      document.getElementById("ach-grade-filter").value = "all";
      document.getElementById("ach-hidden-filter").value = "all";
      updateAchMoreFiltersSummary();
      if (achMoreFilters) achMoreFilters.open = false;
      reloadAchievements();
    });
  }
  document.getElementById("ach-sort-filter").addEventListener("change", (e) => {
    state.achSortFilter = e.target.value;
    reloadAchievements();
  });
  document.getElementById("btn-ach-more").addEventListener("click", () => {
    fetchAchievements({ append: true }).catch((err) => showToast(err.message, false));
  });

  const btnExportSnap = document.getElementById("btn-export-profile-snapshot");
  if (btnExportSnap) {
    btnExportSnap.addEventListener("click", async () => {
      btnExportSnap.disabled = true;
      try {
        const snap = await getJson("/api/profile-snapshot");
        const slug = String(snap.display_name || "player")
          .toLowerCase()
          .replace(/[^a-z0-9]+/g, "-")
          .replace(/^-|-$/g, "") || "player";
        const blob = new Blob([JSON.stringify(snap, null, 2) + "\n"], { type: "application/json" });
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = `${slug}-trophy-snapshot.json`;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
        showToast("Exported your Profile Snapshot — safe to share with friends (zero passwords or file paths).", true);
      } catch (err) {
        showToast(err.message, false);
      } finally {
        btnExportSnap.disabled = false;
      }
    });
  }
  const btnImportFriend = document.getElementById("btn-import-friend-snapshot");
  const friendFileInp = document.getElementById("friend-snapshot-file");
  if (btnImportFriend && friendFileInp) {
    btnImportFriend.addEventListener("click", () => {
      friendFileInp.value = "";
      friendFileInp.click();
    });
    friendFileInp.addEventListener("change", async (e) => {
      const input = e.currentTarget;
      const file = input.files && input.files[0];
      if (!file) return;
      if (file.size > 2 * 1024 * 1024) {
        showToast("Snapshot file must be 2 MB or smaller.", false);
        input.value = "";
        return;
      }
      try {
        const text = await file.text();
        const parsed = JSON.parse(text);
        const res = await postAction("/api/actions/import-friend", { snapshot: parsed });
        const fr = res.friend;
        showToast(`Imported ${fr.display_name}'s profile (Lv.${fr.level}, ${fr.platinums} Platinums)!`, true);
        await loadFriends();
        await openFriendCompare(fr.id);
      } catch (err) {
        showToast(err.message, false);
      } finally {
        input.value = "";
      }
    });
  }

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

  const btnImportOldData = document.getElementById("btn-import-old-data");
  if (btnImportOldData) {
    btnImportOldData.addEventListener("click", async () => {
      const info = document.getElementById("backup-info");
      btnImportOldData.disabled = true;
      try {
        const picked = await postAction("/api/actions/browse-folder", {
          title: "Select your PREVIOUS Achievement Tracker folder (or its data folder)",
        });
        if (!picked || !picked.folder_path) return;
        const ok = window.confirm(
          `Import your games, achievements, settings, and cached icons from:\n${picked.folder_path}\n\nA safety backup of your current database will be saved first.`
        );
        if (!ok) return;
        if (info) info.textContent = "Importing and upgrading your previous tracker data...";
        const res = await postAction("/api/actions/import-old-data", {
          source_folder: picked.folder_path,
        });
        const msg = `Imported previous data (schema v${res.schema_version}): ${res.configs_copied} config file(s) and ${res.icons_copied} cached icon(s) migrated!`;
        if (info) info.textContent = msg;
        showToast(msg, true);
        await loadUserSettings({ applySort: true });
        await loadFriends();
        await refresh({ forceAchievements: true });
      } catch (err) {
        if (info) info.textContent = err.message;
        showToast(err.message, false);
      } finally {
        btnImportOldData.disabled = false;
      }
    });
  }

  const runLibraryScan = async (doAdd) => {
    const form = document.getElementById("form-scan-library");
    const fd = new FormData(form);
    const info = document.getElementById("scan-info");
    const newWrap = document.getElementById("scan-new-games");
    info.textContent = doAdd ? "Scanning for games..." : "Scanning...";
    if (newWrap) newWrap.replaceChildren();
    try {
      const res = await postAction("/api/actions/scan-library", {
        steam: fd.get("steam") !== null,
        epic: fd.get("epic") !== null,
        xbox: fd.get("xbox") !== null,
        ubisoft: fd.get("ubisoft") !== null,
        battlenet: fd.get("battlenet") !== null,
        gog: fd.get("gog") !== null,
        riot: fd.get("riot") !== null,
        folder: (fd.get("folder") || "").toString().trim() || null,
        add: doAdd,
        by_folder: true,
      });
      const addedList = Array.isArray(res.added_games) ? res.added_games : [];
      const extraDef =
        doAdd && res.definitions_imported > 0
          ? ` Auto-loaded ${res.definitions_imported} achievements.`
          : "";
      const extraMerged =
        doAdd && res.duplicates_merged > 0
          ? ` Auto-merged ${res.duplicates_merged} duplicate${res.duplicates_merged === 1 ? "" : "s"}.`
          : "";
      let msg;
      if (!doAdd) {
        msg = `Found ${res.found} game(s) (${res.skipped} skipped).`;
      } else if (addedList.length > 0) {
        const previewNames = addedList.slice(0, 5).map((g) => g.name).join(", ");
        const moreSuffix = addedList.length > 5 ? ` + ${addedList.length - 5} more` : "";
        msg = `Added ${addedList.length} new game${addedList.length === 1 ? "" : "s"}: ${previewNames}${moreSuffix} (${res.already_registered} already in library).${extraDef}${extraMerged}`;
      } else {
        msg = `Scan complete — no new games found (${res.already_registered} already in library).${extraMerged}`;
      }
      info.textContent = msg;
      showToast(msg, true);
      if (newWrap && addedList.length > 0) {
        newWrap.replaceChildren(
          ...addedList.map((g) => {
            const btn = el("button", null, "lib-item");
            btn.type = "button";
            const body = el("div", null, "lib-item-body");
            body.appendChild(el("div", g.name, "lib-item-name"));
            const sub = el("div", null, "lib-item-sub");
            sub.appendChild(el("span", "New", "badge src-platform_import"));
            if (g.launcher) {
              sub.appendChild(el("span", g.launcher, "badge muted"));
            }
            sub.appendChild(el("span", "Click to open", "muted"));
            body.appendChild(sub);
            btn.appendChild(body);
            btn.addEventListener("click", () => openGameAchievements(g.game_id));
            return btn;
          })
        );
      }
      if (doAdd) {
        const inp = document.getElementById("scan-custom-folder");
        if (inp) inp.value = "";
        await loadUserSettings();
        await refresh({ forceAchievements: true });
      }
    } catch (err) {
      info.textContent = err.message;
      showToast(err.message, false);
    }
  };
  document.getElementById("form-scan-library").addEventListener("submit", (e) => {
    e.preventDefault();
    runLibraryScan(true);
  });

  const btnSyncAll = document.getElementById("btn-sync-all");
  if (btnSyncAll) {
    btnSyncAll.addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      const info = document.getElementById("sync-info");
      btn.disabled = true;
      btn.textContent = "Syncing Library...";
      info.textContent = "Syncing local saves, Steam (offline & online), PSN, RetroAchievements, GOG, playtime, and art...";
      try {
        const res = await postAction("/api/actions/sync-all", {});
        const parts = [];
        if (res.local_saves_new > 0) parts.push(`${res.local_saves_new} new local save/emulator unlock(s)`);
        if (res.gog_new > 0) parts.push(`${res.gog_new} new GOG unlock(s)`);
        if (res.steam_games_created > 0) parts.push(`${res.steam_games_created} Steam game(s) added`);
        if (res.steam_local_new > 0) parts.push(`${res.steam_local_new} new Steam unlock(s)`);
        if (res.psn_games_created > 0) parts.push(`${res.psn_games_created} PSN game(s) added`);
        if (res.psn_new > 0) parts.push(`${res.psn_new} new PSN trophies`);
        if (res.ra_new > 0) parts.push(`${res.ra_new} new RetroAchievements`);
        if (res.xbox_games_created > 0) parts.push(`${res.xbox_games_created} Xbox game(s) added`);
        if (res.xbox_new > 0) parts.push(`${res.xbox_new} new Xbox achievements`);
        if (res.playtime_steam_hours > 0 || res.playtime_psn_hours > 0) {
          parts.push(`playtime synced`);
        }
        if (res.rarity_updated > 0) parts.push(`${res.rarity_updated} unlock rates`);
        if (res.metadata_updated > 0) parts.push(`${res.metadata_updated} descriptions/DLC groups`);
        const artCount = (res.game_icons_new || 0) + (res.icons_downloaded || 0);
        if (artCount > 0) parts.push(`${artCount} new icon(s)/covers`);
        if (res.duplicates_merged > 0) {
          parts.push(`${res.duplicates_merged} duplicate(s) merged`);
        }
        let msg =
          parts.length > 0
            ? `Sync complete: ${parts.join(", ")}.`
            : "Sync complete — everything is already up to date.";
        if (res.steam_privacy_blocked > 0) {
          msg += ` Note: Steam blocked online unlocks for ${res.steam_privacy_blocked} game(s) — set Steam Profile → Privacy Settings → 'Game details' to Public.`;
        }
        info.textContent = msg;
        showToast(msg, true);
        await refresh({ forceAchievements: true });
      } catch (err) {
        info.textContent = err.message;
        showToast(err.message, false);
      } finally {
        btn.disabled = false;
        btn.textContent = "Sync Everything";
      }
    });
  }

  document.getElementById("btn-match-catalog").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    const info = document.getElementById("sync-info");
    btn.disabled = true;
    info.textContent = "Finding missing Steam achievement lists across your library...";
    try {
      const res = await postAction("/api/actions/match-steam-catalog", {
        cache_icons: true,
      });
      const msg =
        res.definitions_imported === 0 && res.steam_online_enabled === false && res.checked > 0
          ? `Checked ${res.checked} game(s) offline (0 new lists). Click "Enable Steam Lists (No Login)" under Connected Accounts → Steam (no Steam Guard needed).`
          : `Catalog match: checked ${res.checked} game(s), linked ${res.matched_appids}, ` +
            `imported ${res.definitions_imported} achievements, ` +
            `${res.icons_downloaded} icons cached (${res.unmatched} unmatched).`;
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

  document.getElementById("form-platform-playtime").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const rawH = String(fd.get("hours") ?? "").trim();
    const rawM = String(fd.get("minutes") ?? "").trim();
    if (!rawH && !rawM) {
      showToast("Enter hours and/or minutes first.", false);
      return;
    }
    const hrs = rawH ? Number(rawH) : 0;
    const mins = rawM ? Number(rawM) : 0;
    if (!Number.isFinite(hrs) || hrs < 0 || !Number.isFinite(mins) || mins < 0) {
      showToast("Hours and minutes must be 0 or greater.", false);
      return;
    }
    try {
      const res = await postAction("/api/actions/set-platform-playtime", {
        game_id: Number(fd.get("game_id")),
        platform: String(fd.get("platform") || "epic"),
        hours: hrs,
        minutes: mins,
      });
      document.getElementById("playtime-hours-input").value = "";
      document.getElementById("playtime-minutes-input").value = "";
      const savedSec = res.playtime_seconds !== undefined ? res.playtime_seconds : (hrs * 3600 + mins * 60);
      showToast(
        `Saved ${fmtDuration(savedSec)} ${res.platform.toUpperCase()} playtime for "${res.name}".`,
        true
      );
      await refresh();
    } catch (err) {
      showToast(err.message, false);
    }
  });

  document.getElementById("form-user-settings").addEventListener("submit", async (e) => {
    e.preventDefault();
    const info = document.getElementById("settings-info");
    const payload = {
      profile_name: String(document.getElementById("set-profile-name").value || "").trim(),
      theme: String(document.getElementById("set-theme").value || "dark-modern"),
      launch_mode: String((document.getElementById("set-launch-mode") && document.getElementById("set-launch-mode").value) || "app"),
      accent_color: String((state.settings && state.settings.accent_color) || ""),
      date_format: String(document.getElementById("set-date-format").value || "dd/mm/yyyy"),
      default_ach_sort: String(document.getElementById("set-default-sort").value || "default"),
      notification_mode: String(document.getElementById("set-notification-mode").value || "desktop"),
      notification_position: String(document.getElementById("set-notification-position").value || "bottom-right"),
      keep_revealed_spoilers: Boolean(document.getElementById("set-keep-spoilers").checked),
      show_progress_bars: Boolean(document.getElementById("set-show-progress").checked),
      sound_enabled: Boolean(document.getElementById("set-sound-enabled").checked),
      sound_pack: String((document.getElementById("set-sound-pack") && document.getElementById("set-sound-pack").value) || "classic"),
      sound_volume: Number((document.getElementById("set-sound-volume") && document.getElementById("set-sound-volume").value) ?? 75),
      combine_platform_playtime: Boolean(document.getElementById("set-combine-playtime").checked),
      discord_rpc_enabled: Boolean(document.getElementById("set-discord-rpc-enabled") && document.getElementById("set-discord-rpc-enabled").checked),
      discord_app_id: String((document.getElementById("set-discord-app-id") && document.getElementById("set-discord-app-id").value) || "").trim(),
      screen_watcher_enabled: Boolean(document.getElementById("set-screen-watcher") && document.getElementById("set-screen-watcher").checked),
    };
    try {
      const res = await postAction("/api/actions/save-settings", payload);
      applyUserSettings(res.settings, { applySort: true });
      if (info) info.textContent = "Settings saved.";
      showToast("Saved user settings.", true);
      await refresh({ forceAchievements: true });
    } catch (err) {
      if (info) info.textContent = err.message;
      showToast(err.message, false);
    }
  });

  const soundVolInp = document.getElementById("set-sound-volume");
  const soundVolLbl = document.getElementById("set-sound-volume-val");
  if (soundVolInp && soundVolLbl) {
    soundVolInp.addEventListener("input", () => {
      soundVolLbl.textContent = `${soundVolInp.value}%`;
    });
  }
  const btnPreviewSound = document.getElementById("btn-preview-sound-pack");
  if (btnPreviewSound) {
    btnPreviewSound.addEventListener("click", async () => {
      const sel = document.getElementById("set-sound-pack");
      const pack = String((sel && sel.value) || "classic");
      const vol = Number((soundVolInp && soundVolInp.value) ?? 75);
      const mode = String((document.getElementById("set-notification-mode") && document.getElementById("set-notification-mode").value) || "desktop");
      if (mode === "web") {
        playUnlockSound("gold", pack, vol);
      } else {
        try {
          await postAction("/api/actions/preview-sound", {
            grade: "gold",
            sound_pack: pack,
            sound_volume: vol,
          });
        } catch {
          playUnlockSound("gold", pack, vol);
        }
      }
    });
  }

  const wireCustomWav = (slot, uploadBtnId, clearBtnId, fileInputId) => {
    const upBtn = document.getElementById(uploadBtnId);
    const clrBtn = document.getElementById(clearBtnId);
    const inp = document.getElementById(fileInputId);
    if (upBtn && inp) {
      upBtn.addEventListener("click", () => {
        inp.value = "";
        inp.click();
      });
      inp.addEventListener("change", (e) => {
        const input = e.currentTarget;
        const file = input.files && input.files[0];
        if (!file) return;
        if (file.size > 2 * 1024 * 1024) {
          showToast("Custom .wav file must be 2 MB or smaller.", false);
          input.value = "";
          return;
        }
        const reader = new FileReader();
        reader.onload = async () => {
          try {
            const res = await postAction("/api/actions/set-custom-sound", {
              slot,
              data_base64: String(reader.result || ""),
            });
            state.customSounds = res.status || state.customSounds;
            renderCustomSoundsStatus();
            showToast(`Saved custom ${slot} sound (.wav)! Click Preview to hear it.`, true);
          } catch (err) {
            showToast(err.message, false);
          } finally {
            input.value = "";
          }
        };
        reader.readAsDataURL(file);
      });
    }
    if (clrBtn) {
      clrBtn.addEventListener("click", async () => {
        clrBtn.disabled = true;
        try {
          const res = await postAction("/api/actions/set-custom-sound", { slot, clear: true });
          state.customSounds = res.status || state.customSounds;
          renderCustomSoundsStatus();
          showToast(`Cleared custom ${slot} sound (back to sound pack).`, true);
        } catch (err) {
          showToast(err.message, false);
        } finally {
          clrBtn.disabled = false;
        }
      });
    }
  };
  wireCustomWav("unlock", "btn-upload-custom-unlock", "btn-clear-custom-unlock", "custom-unlock-wav-file");
  wireCustomWav("platinum", "btn-upload-custom-platinum", "btn-clear-custom-platinum", "custom-platinum-wav-file");

  const tlGradeSel = document.getElementById("timeline-grade-filter");
  if (tlGradeSel) {
    tlGradeSel.addEventListener("change", (e) => {
      state.timelineGrade = e.target.value;
      fetchTimeline({ append: false }).catch((err) => showToast(err.message, false));
    });
  }
  const tlGameSel = document.getElementById("timeline-game-filter");
  if (tlGameSel) {
    tlGameSel.addEventListener("change", (e) => {
      state.timelineGame = e.target.value;
      fetchTimeline({ append: false }).catch((err) => showToast(err.message, false));
    });
  }
  const btnTlMore = document.getElementById("btn-timeline-more");
  if (btnTlMore) {
    btnTlMore.addEventListener("click", () => {
      fetchTimeline({ append: true }).catch((err) => showToast(err.message, false));
    });
  }

  const formRaSync = document.getElementById("form-ra-sync");
  if (formRaSync) {
    formRaSync.addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = document.getElementById("btn-sync-ra");
      const info = document.getElementById("ra-connect-info");
      const user = String((document.getElementById("ra-username") && document.getElementById("ra-username").value) || "").trim();
      if (!user) {
        showToast("Enter your RetroAchievements username first.", false);
        return;
      }
      if (btn) {
        btn.disabled = true;
        btn.textContent = "Syncing RA...";
      }
      if (info) info.textContent = `Syncing recently played RetroAchievements games for ${user}...`;
      try {
        const res = await postAction("/api/actions/import-ra", {
          username: user,
          cache_icons: true,
        });
        const msg =
          `RetroAchievements (${res.username}): ${res.games_synced} game(s) (${res.games_created} new), ` +
          `${res.definitions_seen} achievements (${res.newly_unlocked} newly unlocked, ${res.icons_downloaded} icons cached).`;
        if (info) info.textContent = msg;
        showToast(msg, true);
        await loadPluginsStatus();
        await refresh({ forceAchievements: true });
      } catch (err) {
        if (info) info.textContent = err.message;
        showToast(err.message, false);
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.textContent = "Sync RetroAchievements";
        }
      }
    });
  }

  document.getElementById("form-watch-file").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const info = document.getElementById("watch-file-info");
    info.textContent = "Saving watcher and syncing file...";
    try {
      const res = await postAction("/api/actions/add-watch-file", {
        game_id: Number(fd.get("game_id")),
        file_path: String(fd.get("file_path") || "").trim(),
        format: String(fd.get("format") || "auto"),
        sync: true,
      });
      document.getElementById("watch-file-path").value = "";
      const msg = res.exists
        ? `Watching ${res.game} (${res.format}): ${res.definitions_seen} seen, ${res.newly_unlocked} newly unlocked, ${res.already_unlocked} already unlocked.`
        : `Watching ${res.game} (${res.format}) — file not created yet; will sync automatically as soon as it appears.`;
      info.textContent = msg;
      showToast(msg, true);
      await loadWatchers();
      await refresh({ forceAchievements: true });
    } catch (err) {
      info.textContent = err.message;
      showToast(err.message, false);
    }
  });

  document.getElementById("form-shadps4").addEventListener("submit", async (e) => {
    e.preventDefault();
    const info = document.getElementById("emu-info");
    const dir = String(document.getElementById("shadps4-dir").value || "").trim();
    info.textContent = "Scanning shadPS4 trophy folders...";
    try {
      const res = await postAction("/api/actions/import-shadps4", {
        directory: dir || null,
        watch: Boolean(dir),
      });
      const msg =
        res.catalogs_found > 0
          ? `shadPS4: ${res.catalogs_found} game(s) synced, ${res.total_newly_unlocked} newly unlocked${res.watching ? " (live watch enabled)" : ""}.`
          : `shadPS4: no TROP.XML catalogs found${res.watching ? " yet (folder saved for live watching)" : ""}.`;
      info.textContent = msg;
      showToast(msg, true);
      await loadWatchers();
      await refresh({ forceAchievements: true });
    } catch (err) {
      info.textContent = err.message;
      showToast(err.message, false);
    }
  });

  document.getElementById("form-rpcs3").addEventListener("submit", async (e) => {
    e.preventDefault();
    const info = document.getElementById("emu-info");
    const dir = String(document.getElementById("rpcs3-dir").value || "").trim();
    info.textContent = "Scanning RPCS3 trophy folders...";
    try {
      const res = await postAction("/api/actions/import-rpcs3", {
        directory: dir,
        watch: true,
      });
      const msg =
        res.catalogs_found > 0
          ? `RPCS3: ${res.catalogs_found} game(s) synced, ${res.total_newly_unlocked} newly unlocked (live watch enabled).`
          : "RPCS3: no TROPCONF.SFM catalogs found yet (folder saved for live watching).";
      info.textContent = msg;
      showToast(msg, true);
      await loadWatchers();
      await refresh({ forceAchievements: true });
    } catch (err) {
      info.textContent = err.message;
      showToast(err.message, false);
    }
  });

  document.getElementById("btn-gog-local").addEventListener("click", async () => {
    const btn = document.getElementById("btn-gog-local");
    const info = document.getElementById("emu-info");
    btn.disabled = true;
    info.textContent = "Reading local GOG Galaxy database...";
    try {
      const res = await postAction("/api/actions/import-gog-local", {});
      const msg = `GOG Galaxy: ${res.games_synced} game(s) (${res.games_created} new), ${res.definitions_seen} achievements, ${res.newly_unlocked} newly unlocked.`;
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

  const btnAutoMerge = document.getElementById("btn-auto-merge-dupes");
  if (btnAutoMerge) {
    btnAutoMerge.addEventListener("click", async () => {
      const info = document.getElementById("merge-info");
      btnAutoMerge.disabled = true;
      if (info) info.textContent = "Scanning library for duplicate games...";
      try {
        const res = await postAction("/api/actions/auto-merge-duplicates", {});
        let msg;
        if (res.games_removed > 0) {
          const preview = (res.merged_pairs || [])
            .slice(0, 4)
            .map((p) => `${p.source} → ${p.target}`)
            .join(", ");
          const more = (res.merged_pairs || []).length > 4 ? ` + ${res.merged_pairs.length - 4} more` : "";
          msg = `Auto-merged ${res.games_removed} duplicate game${res.games_removed === 1 ? "" : "s"}: ${preview}${more}.`;
        } else {
          msg = "No duplicate games found — your library is already clean.";
        }
        if (info) info.textContent = msg;
        showToast(msg, true);
        if (res.games_removed > 0) {
          await refresh({ forceAchievements: true });
        }
      } catch (err) {
        if (info) info.textContent = err.message;
        showToast(err.message, false);
      } finally {
        btnAutoMerge.disabled = false;
      }
    });
  }

  const btnUndoMerge = document.getElementById("btn-undo-last-merge");
  if (btnUndoMerge) {
    btnUndoMerge.addEventListener("click", async () => {
      const ok = window.confirm(
        "Restore your library to right before your last merge? Any edits made after that merge will be reverted."
      );
      if (!ok) return;
      const info = document.getElementById("merge-info");
      btnUndoMerge.disabled = true;
      try {
        await postAction("/api/actions/undo-last-merge", {});
        const msg = "Undid the last merge and restored your library.";
        if (info) info.textContent = msg;
        showToast(msg, true);
        await refresh({ forceAchievements: true });
      } catch (err) {
        if (info) info.textContent = err.message;
        showToast(err.message, false);
      } finally {
        btnUndoMerge.disabled = false;
      }
    });
  }

  document.getElementById("form-merge-games").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const info = document.getElementById("merge-info");
    try {
      const res = await postAction("/api/actions/merge-games", {
        source_id: Number(fd.get("source_id")),
        target_id: Number(fd.get("target_id")),
      });
      const msg = `Merged "${res.source_name}" into "${res.target_name}" (${res.sessions_moved} sessions, ${res.achievements_moved} achievements moved).${res.can_undo ? " You can click Undo Last Merge if needed." : ""}`;
      if (info) info.textContent = msg;
      showToast(msg, true);
      await refresh({ forceAchievements: true });
    } catch (err) {
      if (info) info.textContent = err.message;
      showToast(err.message, false);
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
          ? `Added custom achievement "${res.title}".`
          : `Achievement "${res.title}" was already unlocked.`,
        true
      );
      await refresh({ forceAchievements: true });
    } catch (err) {
      showToast(err.message, false);
    }
  });

  document.getElementById("ach-modal-close").addEventListener("click", closeAchievementModal);
  document.getElementById("ach-modal-backdrop").addEventListener("click", (e) => {
    if (e.target === e.currentTarget) closeAchievementModal();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (state.modalAch) closeAchievementModal();
      else if (state.popupActive) dismissUnlockPopup();
      else {
        if (heroMoreMenu && heroMoreMenu.open) heroMoreMenu.open = false;
        if (achMoreFilters && achMoreFilters.open) achMoreFilters.open = false;
      }
    }
  });
  document.getElementById("btn-toggle-hidden-spoilers").addEventListener("click", (e) => {
    state.showAllHidden = !state.showAllHidden;
    state.revealedHiddenIds.clear();
    state.rehiddenIds.clear();
    const btn = e.currentTarget;
    btn.classList.toggle("active", state.showAllHidden);
    btn.setAttribute("aria-pressed", String(state.showAllHidden));
    btn.textContent = state.showAllHidden ? "Hide Spoilers" : "Reveal Hidden";
    renderAchievements();
    if (state.modalAch) renderAchievementModal();
  });
  document.getElementById("btn-reveal-hidden").addEventListener("click", () => {
    if (state.modalAch) {
      toggleHiddenSpoiler(state.modalAch);
    }
    renderAchievementModal();
    renderAchievements();
  });
  document.getElementById("btn-toggle-how-form").addEventListener("click", () => {
    document.getElementById("form-modal-how").classList.toggle("hidden");
  });
  document.getElementById("btn-modal-fetch-guide").addEventListener("click", async (e) => {
    if (!state.modalAch || !state.modalAch.game_id) return;
    const btn = e.currentTarget;
    const srcEl = document.getElementById("ach-modal-how-source");
    const targetAid = state.modalAch.achievement_id;
    const gid = state.modalAch.game_id;
    btn.disabled = true;
    btn.textContent = "Fetching...";
    if (srcEl) srcEl.textContent = `Searching online trophy guides for ${state.modalAch.game_name || "this game"}...`;
    try {
      const res = await postAction("/api/actions/fetch-game-guides", {
        game_id: gid,
        achievement_id: targetAid,
      });
      if (state.modalAch && state.modalAch.achievement_id === targetAid) {
        if (res.achievement_missable) {
          state.modalAch.missable = true;
        }
        if (res.achievement_how_to_earn) {
          state.modalAch.how_to_earn = res.achievement_how_to_earn;
          state.modalAch.how_to_earn_source = res.achievement_how_to_earn_source;
          renderAchievementModal();
        } else if (srcEl) {
          if (res.achievement_missable) renderAchievementModal();
          srcEl.textContent =
            res.matched > 0
              ? `Matched ${res.matched} other achievement(s) (${res.source_label || "guide"}), but no separate entry for this one — click Edit Note to write your own.`
              : `No matching PowerPyx or Steam Community guide found for "${res.game_name}". Click Edit Note to add your own.`;
        }
      }
      if (res.matched > 0 || res.missable_marked > 0) {
        const missNote = res.missable_marked > 0 ? ` (${res.missable_marked} missable)` : "";
        showToast(
          `Loaded guide for ${res.matched} achievement(s)${missNote} in ${res.game_name} · Credit: ${res.source_label || "Guide"}.`,
          true
        );
      } else {
        showToast(
          `No PowerPyx or Steam Community guide found for "${res.game_name}". Click Edit Note to write your own.`,
          false
        );
      }
      await refresh({ forceAchievements: true });
    } catch (err) {
      if (srcEl) srcEl.textContent = `Could not fetch guide: ${err.message}`;
      showToast(err.message, false);
    } finally {
      btn.disabled = false;
      btn.textContent = "Load Guide";
    }
  });
  document.getElementById("form-modal-how").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.modalAch || !state.modalAch.achievement_id) return;
    const text = String(document.getElementById("modal-how-input").value || "").trim();
    try {
      const res = await postAction("/api/actions/set-how-to-earn", {
        achievement_id: state.modalAch.achievement_id,
        text: text || null,
      });
      state.modalAch.how_to_earn = res.how_to_earn;
      state.modalAch.how_to_earn_source = res.how_to_earn_source;
      document.getElementById("form-modal-how").classList.add("hidden");
      renderAchievementModal();
      showToast(res.how_to_earn ? "Saved how-to-earn description." : "Cleared custom description.", true);
      await refresh({ forceAchievements: true });
    } catch (err) {
      showToast(err.message, false);
    }
  });
  document.getElementById("btn-clear-how").addEventListener("click", async () => {
    if (!state.modalAch || !state.modalAch.achievement_id) return;
    try {
      await postAction("/api/actions/set-how-to-earn", {
        achievement_id: state.modalAch.achievement_id,
        text: null,
      });
      state.modalAch.how_to_earn = null;
      state.modalAch.how_to_earn_source = null;
      document.getElementById("modal-how-input").value = "";
      document.getElementById("form-modal-how").classList.add("hidden");
      renderAchievementModal();
      showToast("Cleared how-to-earn description.", true);
      await refresh({ forceAchievements: true });
    } catch (err) {
      showToast(err.message, false);
    }
  });
  document.getElementById("btn-toggle-hint-form").addEventListener("click", () => {
    document.getElementById("form-modal-hint").classList.toggle("hidden");
  });
  document.getElementById("form-modal-hint").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.modalAch || !state.modalAch.achievement_id) return;
    const tier = Number(document.getElementById("modal-hint-tier").value);
    const text = String(document.getElementById("modal-hint-text").value || "").trim();
    if (!text) return;
    try {
      await postAction("/api/actions/set-hint", {
        achievement_id: state.modalAch.achievement_id,
        tier,
        hint_text: text,
      });
      document.getElementById("modal-hint-text").value = "";
      document.getElementById("form-modal-hint").classList.add("hidden");
      showToast(`Saved Tier ${tier} hint.`, true);
      await loadModalHints(state.modalAch.achievement_id, Math.max(state.modalHintsMaxTier, tier));
    } catch (err) {
      showToast(err.message, false);
    }
  });

  document.getElementById("form-psn-lookup").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = document.getElementById("psn-lookup-handles");
    const info = document.getElementById("psn-lookup-info");
    try {
      const res = await postAction("/api/actions/set-psn-lookup-handles", {
        handles: String(input.value || ""),
      });
      const list = res.lookup_handles || [];
      input.value = list.join(", ");
      const msg =
        list.length > 0
          ? `Saved ${list.length} PSN auto-lookup handle(s): ${list.join(", ")}.`
          : "Cleared custom PSN auto-lookup handles (using your PSN account & friends only).";
      if (info) info.textContent = msg;
      showToast(msg, true);
    } catch (err) {
      if (info) info.textContent = err.message;
      showToast(err.message, false);
    }
  });

  document.getElementById("btn-match-psn-catalog").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    const info = document.getElementById("psn-lookup-info");
    btn.disabled = true;
    btn.textContent = "Matching PSN...";
    if (info) info.textContent = "Auto-matching played games without PSN trophies (this may take a moment)...";
    try {
      const res = await postAction("/api/actions/match-psn-catalog", {
        played_only: true,
        cache_icons: true,
      });
      const msg =
        `PSN Auto-Match: checked ${res.checked} game(s), matched ${res.matched}, ` +
        `imported ${res.definitions_imported} trophies, ${res.icons_downloaded} icons cached (${res.unmatched} unmatched).`;
      if (info) info.textContent = msg;
      showToast(msg, res.matched > 0 || res.checked === 0);
      await refresh({ forceAchievements: true });
    } catch (err) {
      if (info) info.textContent = err.message;
      showToast(err.message, false);
    } finally {
      btn.disabled = false;
      btn.textContent = "Auto-Match PSN Trophies (Played Games)";
    }
  });

  document.getElementById("form-valorant-sync").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = document.getElementById("btn-sync-valorant");
    const info = document.getElementById("valorant-info");
    const name = String(document.getElementById("val-name").value || "").trim();
    const tag = String(document.getElementById("val-tag").value || "").trim().replace(/^#/, "");
    const region = String(document.getElementById("val-region").value || "eu").trim().toLowerCase();
    btn.disabled = true;
    btn.textContent = "Syncing VALORANT...";
    if (info) info.textContent = "Fetching recent VALORANT matches...";
    try {
      const res = await postAction("/api/actions/sync-valorant", {
        name: name || null,
        tag: tag || null,
        region,
        size: 10,
      });
      const st = res.stats || {};
      const msg =
        `VALORANT (${res.riot_id}): ${res.new_matches_processed} new match(es), ` +
        `${res.newly_unlocked} trophy unlocked (${st.matches || 0} matches tracked: ` +
        `${st.headshots || 0} HS, ${(st.damage || 0).toLocaleString()} dmg).`;
      if (info) info.textContent = msg;
      showToast(msg, true);
      await refresh({ forceAchievements: true });
    } catch (err) {
      if (info) info.textContent = err.message;
      showToast(err.message, false);
    } finally {
      btn.disabled = false;
      btn.textContent = "Sync VALORANT Matches";
    }
  });

  const wireAccountConnect = (formId, pluginId, fieldMap, infoId, label) => {
    const form = document.getElementById(formId);
    if (form) {
      form.addEventListener("submit", async (e) => {
        e.preventDefault();
        const fd = new FormData(e.target);
        const secretsObj = {};
        for (const [fieldName, secretName] of Object.entries(fieldMap)) {
          const val = String(fd.get(fieldName) || "").trim();
          if (val) secretsObj[secretName] = val;
        }
        if (Object.keys(secretsObj).length === 0) {
          showToast(`Paste your ${label} key first.`, false);
          return;
        }
        const info = document.getElementById(infoId);
        try {
          const res = await postAction("/api/actions/save-account-secret", {
            plugin_id: pluginId,
            secrets: secretsObj,
            enable_plugin: true,
          });
          e.target.reset();
          const whoSuffix = res.account_label ? ` as "${res.account_label}"` : "";
          const msg = res.secret_configured
            ? `Signed in to ${label}${whoSuffix}! Your key is saved encrypted in Windows Credential Manager.`
            : `Saved partial ${label} credentials. Fill in the remaining field to finish connecting.`;
          if (info) info.textContent = msg;
          showToast(msg, true);
          await loadPluginsStatus();
          if (pluginId === "hoyolab") await loadHoyolabZzzStatus();
        } catch (err) {
          if (info) info.textContent = err.message;
          showToast(err.message, false);
        }
      });
    }
    const disBtn = document.getElementById(`btn-disconnect-${pluginId}`);
    if (disBtn) {
      disBtn.addEventListener("click", async () => {
        const info = document.getElementById(infoId);
        disBtn.disabled = true;
        try {
          await postAction("/api/actions/delete-account-secret", {
            plugin_id: pluginId,
            disable_plugin: true,
          });
          const msg = `Disconnected ${label} and removed its saved key from Windows Credential Manager.`;
          if (info) info.textContent = msg;
          showToast(msg, true);
          await loadPluginsStatus();
        } catch (err) {
          showToast(err.message, false);
        } finally {
          disBtn.disabled = false;
        }
      });
    }
  };

  wireAccountConnect("form-connect-psn", "psn", { psn_npsso: "psn_npsso" }, "psn-lookup-info", "PlayStation");
  wireAccountConnect("form-connect-steam", "steam", { steam_api_key: "steam_api_key" }, "steam-connect-info", "Steam");
  wireAccountConnect(
    "form-connect-valorant",
    "valorant",
    { valorant_api_key: "valorant_api_key" },
    "valorant-info",
    "VALORANT"
  );
  wireAccountConnect(
    "form-connect-hoyolab",
    "hoyolab",
    { hoyolab_ltuid: "hoyolab_ltuid", hoyolab_ltoken: "hoyolab_ltoken" },
    "hoyolab-zzz-info",
    "HoYoLAB"
  );
  wireAccountConnect("form-connect-ra", "retroachievements", { ra_api_key: "ra_api_key" }, "ra-connect-info", "RetroAchievements");
  wireAccountConnect("form-connect-xbox", "xbox", { xbox_api_key: "xbox_api_key" }, "xbox-connect-info", "Xbox / Game Pass");

  const wireBrowseFolder = (btnId, inputId, dialogTitle) => {
    const btn = document.getElementById(btnId);
    if (!btn) return;
    btn.addEventListener("click", async () => {
      btn.disabled = true;
      try {
        const res = await postAction("/api/actions/browse-folder", { title: dialogTitle });
        if (res.folder_path) {
          const inp = document.getElementById(inputId);
          if (inp) inp.value = res.folder_path;
        }
      } catch (err) {
        showToast(err.message, false);
      } finally {
        btn.disabled = false;
      }
    });
  };
  const btnBrowseScan = document.getElementById("btn-browse-scan-folder");
  if (btnBrowseScan) {
    btnBrowseScan.addEventListener("click", async () => {
      btnBrowseScan.disabled = true;
      try {
        const res = await postAction("/api/actions/browse-folder", { title: "Choose a Games folder to save" });
        if (res.folder_path) {
          const saved = await postAction("/api/actions/add-game-folder", { directory: res.folder_path });
          state.settings.game_folders = saved.game_folders || [];
          renderSavedGameFolders();
          showToast(`Saved game folder: ${res.folder_path}. Click Scan for Games anytime to scan all saved folders.`, true);
        }
      } catch (err) {
        showToast(err.message, false);
      } finally {
        btnBrowseScan.disabled = false;
      }
    });
  }
  wireBrowseFolder("btn-browse-appid-folder", "appid-dir-path", "Choose a local achievement saves folder");

  const wireBrowserSignIn = (btnId, provider, infoId, label) => {
    const btn = document.getElementById(btnId);
    if (!btn) return;
    const origText = btn.textContent;
    btn.addEventListener("click", async () => {
      const info = document.getElementById(infoId);
      btn.disabled = true;
      btn.textContent = `Waiting for ${label} sign-in...`;
      if (info) info.textContent = `Sign in inside the ${label} popup window that just opened. It will close automatically when connected.`;
      try {
        const res = await postAction("/api/actions/browser-signin", { provider });
        if (res.cancelled || !res.connected) {
          if (info) info.textContent = `${label} sign-in was closed before finishing.`;
          return;
        }
        const whoSuffix = res.account_label ? ` as "${res.account_label}"` : "";
        const msg = `Signed in to ${label}${whoSuffix}! Your session is saved encrypted in Windows Credential Manager — click Sync next.`;
        if (info) info.textContent = msg;
        showToast(msg, true);
        await loadPluginsStatus();
        if (provider === "hoyolab") await loadHoyolabZzzStatus();
      } catch (err) {
        if (info) info.textContent = err.message;
        showToast(err.message, false);
      } finally {
        btn.disabled = false;
        btn.textContent = origText;
      }
    });
  };
  wireBrowserSignIn("btn-signin-psn", "psn", "psn-lookup-info", "PlayStation");
  wireBrowserSignIn("btn-signin-steam", "steam", "steam-connect-info", "Steam");
  wireBrowserSignIn("btn-signin-hoyolab", "hoyolab", "hoyolab-zzz-info", "HoYoLAB");

  const btnSteamKeyless = document.getElementById("btn-enable-steam-keyless");
  if (btnSteamKeyless) {
    btnSteamKeyless.addEventListener("click", async () => {
      const info = document.getElementById("steam-connect-info");
      btnSteamKeyless.disabled = true;
      try {
        await postAction("/api/actions/toggle-plugin", { plugin_id: "steam", enabled: true });
        const msg =
          "Steam Public Catalog enabled (no login or Steam Guard needed)! Click Find Missing Achievement Lists or Sync Game on any game.";
        if (info) info.textContent = msg;
        showToast(msg, true);
        await loadPluginsStatus();
      } catch (err) {
        if (info) info.textContent = err.message;
        showToast(err.message, false);
      } finally {
        btnSteamKeyless.disabled = false;
      }
    });
  }

  const btnImportPsnAll = document.getElementById("btn-import-psn-all");
  if (btnImportPsnAll) {
    btnImportPsnAll.addEventListener("click", async () => {
      const info = document.getElementById("psn-lookup-info");
      btnImportPsnAll.disabled = true;
      btnImportPsnAll.textContent = "Syncing PSN Account...";
      if (info) info.textContent = "Syncing all PlayStation trophies, icons, and playtime — this may take a minute...";
      try {
        const res = await postAction("/api/actions/import-psn", { cache_icons: true });
        const msg =
          `PlayStation sync complete: ${res.games_synced} game(s) (${res.games_created} new), ` +
          `${res.trophies_seen} trophies (${res.newly_unlocked} newly unlocked, ${res.icons_downloaded} icons cached).`;
        if (info) info.textContent = msg;
        showToast(msg, true);
        await refresh({ forceAchievements: true });
      } catch (err) {
        if (info) info.textContent = err.message;
        showToast(err.message, false);
      } finally {
        btnImportPsnAll.disabled = false;
        btnImportPsnAll.textContent = "Sync My PSN Trophies & Playtime";
      }
    });
  }

  const btnImportSteamOnline = document.getElementById("btn-import-steam-online");
  if (btnImportSteamOnline) {
    btnImportSteamOnline.addEventListener("click", async () => {
      const info = document.getElementById("steam-connect-info");
      btnImportSteamOnline.disabled = true;
      btnImportSteamOnline.textContent = "Syncing Steam Online...";
      if (info) info.textContent = "Syncing online Steam achievements, playtime, and icons...";
      try {
        const res = await postAction("/api/actions/import-steam", { cache_icons: true });
        const addedNote = res.games_created > 0 ? ` (${res.games_created} new)` : "";
        let msg =
          `Steam online sync complete: ${res.synced_games} game(s)${addedNote}, ` +
          `${res.definitions} achievements (${res.newly_unlocked} newly unlocked).`;
        if (res.privacy_blocked > 0) {
          const fallbackNote =
            res.local_fallback_games > 0
              ? ` Used local Steam cache for ${res.local_fallback_games} installed game(s).`
              : "";
          msg +=
            ` Steam blocked online unlock data for ${res.privacy_blocked} game(s) because ` +
            `Steam Profile → Privacy Settings → 'Game details' is not set to Public.${fallbackNote}`;
        }
        if (info) info.textContent = msg;
        showToast(msg, !(res.privacy_blocked > 0 && res.newly_unlocked === 0));
        await refresh({ forceAchievements: true });
      } catch (err) {
        if (info) info.textContent = err.message;
        showToast(err.message, false);
      } finally {
        btnImportSteamOnline.disabled = false;
        btnImportSteamOnline.textContent = "Sync Steam Online Achievements";
      }
    });
  }

  const btnSyncHoyo = document.getElementById("btn-sync-hoyolab-zzz");
  if (btnSyncHoyo) {
    btnSyncHoyo.addEventListener("click", () => syncHoyolabZzzNow(btnSyncHoyo, "Sync HoYoLAB Chronicle"));
  }

  const btnSyncXbox = document.getElementById("btn-sync-xbox");
  if (btnSyncXbox) {
    btnSyncXbox.addEventListener("click", async () => {
      const info = document.getElementById("xbox-connect-info");
      btnSyncXbox.disabled = true;
      btnSyncXbox.textContent = "Syncing Xbox...";
      if (info) info.textContent = "Syncing Xbox & PC Game Pass achievements via OpenXBL...";
      try {
        const res = await postAction("/api/actions/import-xbox", { cache_icons: true });
        const who = res.gamertag ? ` (${res.gamertag})` : "";
        const msg =
          `Xbox sync complete${who}: ${res.titles_synced}/${res.titles_seen} title(s)` +
          `${res.games_created > 0 ? ` (${res.games_created} new)` : ""}, ` +
          `+${res.newly_unlocked} newly unlocked (${res.already_unlocked} already unlocked).`;
        if (info) info.textContent = msg;
        showToast(msg, true);
        await loadPluginsStatus();
        await refresh({ forceAchievements: true });
      } catch (err) {
        if (info) info.textContent = err.message;
        showToast(err.message, false);
      } finally {
        btnSyncXbox.disabled = false;
        btnSyncXbox.textContent = "Sync Xbox Achievements";
      }
    });
  }

  // First-Run Setup Wizard controls (visible on brand-new 0-game installs)
  const wizCard = document.getElementById("first-run-wizard");
  const wizDismiss = document.getElementById("btn-wizard-dismiss");
  const wizScanGames = document.getElementById("btn-wizard-scan-games");
  const wizPickFolder = document.getElementById("btn-wizard-pick-folder");
  const wizSteamKeyless = document.getElementById("btn-wizard-steam-keyless");
  const wizSignInSteam = document.getElementById("btn-wizard-signin-steam");
  const wizSignInPsn = document.getElementById("btn-wizard-signin-psn");
  const wizScanSaves = document.getElementById("btn-wizard-scan-saves");
  const wizFinish = document.getElementById("btn-wizard-finish");
  const wizInfo1 = document.getElementById("wizard-step1-info");
  const wizInfo2 = document.getElementById("wizard-step2-info");
  const wizInfo3 = document.getElementById("wizard-step3-info");

  function closeSetupWizard() {
    state.wizardActive = false;
    try { localStorage.setItem("at_setup_dismissed_v1", "1"); } catch {}
    if (wizCard) wizCard.classList.add("hidden");
  }
  if (wizDismiss) {
    wizDismiss.addEventListener("click", closeSetupWizard);
  }
  if (wizScanGames) {
    wizScanGames.addEventListener("click", async () => {
      wizScanGames.disabled = true;
      wizScanGames.textContent = "Scanning...";
      if (wizInfo1) wizInfo1.textContent = "Scanning Steam, Epic, Xbox, Ubisoft, Battle.net, GOG, Riot & common folders...";
      try {
        const res = await postAction("/api/actions/scan-library", {
          steam: true, epic: true, xbox: true, ubisoft: true, battlenet: true, gog: true, riot: true,
          add: true, by_folder: true,
        });
        const msg = `Found ${res.found} game(s), added ${res.added} new!`;
        if (wizInfo1) wizInfo1.textContent = msg;
        showToast(msg, true);
        await refresh({ forceAchievements: true });
      } catch (err) {
        if (wizInfo1) wizInfo1.textContent = err.message;
        showToast(err.message, false);
      } finally {
        wizScanGames.disabled = false;
        wizScanGames.textContent = "Scan PC for Games";
      }
    });
  }
  if (wizPickFolder) {
    wizPickFolder.addEventListener("click", async () => {
      wizPickFolder.disabled = true;
      try {
        const picked = await postAction("/api/actions/browse-folder", { title: "Choose your Games folder" });
        if (picked && picked.path) {
          if (wizInfo1) wizInfo1.textContent = `Scanning ${picked.path}...`;
          const res = await postAction("/api/actions/scan-library", {
            folder: picked.path, add: true, by_folder: true, common_folders: false,
          });
          const msg = `Added ${res.added} game(s) from ${picked.path}!`;
          if (wizInfo1) wizInfo1.textContent = msg;
          showToast(msg, true);
          await refresh({ forceAchievements: true });
        }
      } catch (err) {
        if (wizInfo1) wizInfo1.textContent = err.message;
        showToast(err.message, false);
      } finally {
        wizPickFolder.disabled = false;
      }
    });
  }
  if (wizSteamKeyless) {
    wizSteamKeyless.addEventListener("click", async () => {
      wizSteamKeyless.disabled = true;
      try {
        await postAction("/api/actions/toggle-plugin", { plugin_id: "steam", enabled: true });
        const msg = "Steam achievement lists enabled (no login needed)!";
        if (wizInfo2) wizInfo2.textContent = msg;
        showToast(msg, true);
        await loadPluginsStatus();
      } catch (err) {
        if (wizInfo2) wizInfo2.textContent = err.message;
        showToast(err.message, false);
      } finally {
        wizSteamKeyless.disabled = false;
      }
    });
  }
  if (wizSignInSteam) {
    wizSignInSteam.addEventListener("click", async () => {
      wizSignInSteam.disabled = true;
      if (wizInfo2) wizInfo2.textContent = "Opening Steam sign-in window...";
      try {
        const res = await postAction("/api/actions/browser-signin", { provider: "steam" });
        const msg = res.connected
          ? `Connected Steam${res.account_label ? ` (${res.account_label})` : ""}!`
          : "Steam sign-in cancelled.";
        if (wizInfo2) wizInfo2.textContent = msg;
        showToast(msg, Boolean(res.connected));
        await loadPluginsStatus();
      } catch (err) {
        if (wizInfo2) wizInfo2.textContent = err.message;
        showToast(err.message, false);
      } finally {
        wizSignInSteam.disabled = false;
      }
    });
  }
  if (wizSignInPsn) {
    wizSignInPsn.addEventListener("click", async () => {
      wizSignInPsn.disabled = true;
      if (wizInfo2) wizInfo2.textContent = "Opening PlayStation sign-in window...";
      try {
        const res = await postAction("/api/actions/browser-signin", { provider: "psn" });
        const msg = res.connected
          ? `Connected PlayStation${res.account_label ? ` (${res.account_label})` : ""}!`
          : "PlayStation sign-in cancelled.";
        if (wizInfo2) wizInfo2.textContent = msg;
        showToast(msg, Boolean(res.connected));
        await loadPluginsStatus();
      } catch (err) {
        if (wizInfo2) wizInfo2.textContent = err.message;
        showToast(err.message, false);
      } finally {
        wizSignInPsn.disabled = false;
      }
    });
  }
  if (wizScanSaves) {
    wizScanSaves.addEventListener("click", () => {
      switchTab("manage");
      const perm = document.getElementById("device-scan-permission");
      if (perm) {
        perm.classList.remove("hidden");
        perm.scrollIntoView({ behavior: "smooth", block: "center" });
      }
    });
  }
  if (wizFinish) {
    wizFinish.addEventListener("click", async () => {
      wizFinish.disabled = true;
      wizFinish.textContent = "Syncing...";
      if (wizInfo3) wizInfo3.textContent = "Syncing achievements, playtime, and artwork...";
      try {
        await postAction("/api/actions/sync-all", {});
        closeSetupWizard();
        showToast("Setup complete — your library is ready!", true);
        await refresh({ forceAchievements: true });
      } catch (err) {
        if (wizInfo3) wizInfo3.textContent = err.message;
        showToast(err.message, false);
      } finally {
        wizFinish.disabled = false;
        wizFinish.textContent = "Finish & Sync Everything";
      }
    });
  }
  const btnHeroSyncHoyo = document.getElementById("btn-hero-sync-hoyolab");
  if (btnHeroSyncHoyo) {
    btnHeroSyncHoyo.addEventListener("click", () =>
      syncHoyolabZzzNow(btnHeroSyncHoyo, "Refresh Chronicle")
    );
  }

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

try {
  applyTheme(localStorage.getItem(THEME_STORAGE_KEY) || "dark-modern");
  const savedAccent = localStorage.getItem(ACCENT_STORAGE_KEY) || "";
  if (savedAccent) applyAccentColor(savedAccent);
} catch {
  applyTheme("dark-modern");
}
wireEvents();
ensureCsrfToken().catch(() => {});
loadUserSettings({ applySort: true }).then(() => {
  renderOverview();
  if (state.activeTab === "achievements") renderAchievements();
});
loadHoyolabZzzStatus();
loadFriends();
loadCustomSoundsStatus();
loadVisualRules();
const initialGame = new URLSearchParams(window.location.search).get("game");
if (initialGame && /^\d+$/.test(initialGame)) {
  state.achGameFilter = initialGame;
  switchTab("achievements");
}
refresh();
pollLiveUnlockEvents();
setInterval(() => refresh(), REFRESH_MS);
setInterval(() => pollLiveUnlockEvents(), EVENTS_POLL_MS);
setInterval(() => {
  if (liveExtraSeconds() > 0) renderOverview();
}, TICK_MS);
