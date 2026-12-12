"use strict";

const $ = (sel) => document.querySelector(sel);

const state = {
  view: "search",
  results: [],
  selected: new Set(),
  jobs: [],
  currentJobId: null,
  lastJob: null, // last rendered job detail (click handlers resolve against this)
  playingKey: null,
};

const el = {
  search: $("#view-search"),
  jobs: $("#view-jobs"),
  searchInput: $("#search-input"),
  searchStatus: $("#search-status"),
  results: $("#results"),
  resultActions: $("#result-actions"),
  importSelected: $("#import-selected"),
  jobList: $("#job-list"),
  jobDetail: $("#job-detail"),
  jobsBadge: $("#jobs-badge"),
  navSearch: $("#nav-search"),
  navJobs: $("#nav-jobs"),
  player: $("#player"),
  playerClose: $("#player-close"),
  playerInfo: $("#player-info"),
  audio: $("#audio"),
  volume: $("#volume"),
  volToggle: $("#vol-toggle"),
};

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function fmtDuration(sec) {
  if (!sec) return "";
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

function fmtBytes(n) {
  if (!n) return "";
  if (n > 1 << 20) return `${(n / (1 << 20)).toFixed(1)} MB`;
  if (n > 1024) return `${(n / 1024).toFixed(0)} KB`;
  return `${n} B`;
}

function esc(s) {
  const div = document.createElement("div");
  div.textContent = s ?? "";
  return div.innerHTML;
}

function stateLabel(s) {
  return {
    queued: "Queued",
    downloading: "Downloading…",
    tagging: "Tagging…",
    importing: "Importing…",
    awaiting_mb: "Awaiting MB match",
    awaiting_conflict: "Conflict",
    done: "Done",
    error: "Error",
    skipped: "Skipped",
  }[s] || s;
}

function elapsed(ts) {
  const s = Math.max(0, (Date.now() / 1000) - ts);
  if (s < 60) return `${Math.floor(s)}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  return `${Math.floor(s / 3600)}h ago`;
}

// ---------------------------------------------------------------------------
// Search
// ---------------------------------------------------------------------------

let searchTimer = null;
el.searchInput.addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(runSearch, 350);
});

el.searchInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter") runSearch();
});

async function runSearch() {
  const q = el.searchInput.value.trim();
  if (!q) return;
  el.searchStatus.textContent = "searching…";
  try {
    const res = await fetch(`/api/search?q=${encodeURIComponent(q)}`);
    const data = await res.json();
    state.results = data.results || [];
    state.selected.clear();
    renderResults();
    el.searchStatus.textContent = data.message || `${state.results.length} results`;
  } catch (err) {
    el.searchStatus.textContent = `search failed: ${err}`;
  }
}

function renderResults() {
  el.results.innerHTML = "";
  for (const r of state.results) {
    const tpl = $("#tmpl-card").content.cloneNode(true);
    const card = tpl.querySelector(".card");
    card.dataset.key = `${r.source}:${r.url}`;

    const img = tpl.querySelector(".card-cover img");
    if (r.cover) img.src = r.cover;
    img.alt = r.title;

    tpl.querySelector(".source-badge").textContent = r.source;
    tpl.querySelector(".card-title").textContent = r.title;
    tpl.querySelector(".card-artist").textContent = r.artist;
    const meta = [r.album, r.year, fmtDuration(r.duration)].filter(Boolean).join(" · ");
    tpl.querySelector(".card-meta").textContent = meta;

    const playBtn = tpl.querySelector(".play");
    playBtn.addEventListener("click", () => playPreview(card, r));

    tpl.querySelector(".import").addEventListener("click", () => importTracks([r]));

    const chk = tpl.querySelector(".chk input");
    chk.addEventListener("change", () => {
      if (chk.checked) state.selected.add(r.url);
      else state.selected.delete(r.url);
      el.importSelected.textContent = `Import selected (${state.selected.size})`;
      el.resultActions.classList.toggle("hidden", state.selected.size === 0);
    });

    el.results.appendChild(tpl);
  }
}

el.importSelected.addEventListener("click", () => {
  const tracks = state.results.filter((r) => state.selected.has(r.url));
  importTracks(tracks);
});

// The player bar is fixed to the bottom, so body padding (see style.css) has
// to match its height — otherwise the last row hides behind it. Published as
// a CSS var and kept in sync while the bar wraps or the window resizes.
function syncPlayerSpace() {
  const open = !el.player.classList.contains("hidden");
  const h = open ? el.player.offsetHeight : 0;
  document.documentElement.style.setProperty("--player-h", `${h}px`);
}

if ("ResizeObserver" in window) {
  new ResizeObserver(syncPlayerSpace).observe(el.player);
}
window.addEventListener("resize", syncPlayerSpace);
syncPlayerSpace();

async function playPreview(card, r) {
  const key = `${r.source}:${r.url}`;
  state.playingKey = key;
  el.player.classList.remove("hidden");
  syncPlayerSpace();
  el.playerInfo.textContent = `${r.title} — ${r.artist}`;
  const params = `url=${encodeURIComponent(r.url)}&title=${encodeURIComponent(r.title)}&artist=${encodeURIComponent(r.artist)}`;
  try {
    const res = await fetch(`/api/preview-info?${params}`);
    const info = await res.json();
    if (!info.ok) {
      el.playerInfo.textContent = `Preview unavailable: ${info.reason}`;
      return;
    }
  } catch {
    el.playerInfo.textContent = "Preview unavailable — server unreachable";
    return;
  }
  el.audio.src = `/api/preview?${params}`;
  el.audio.play().catch(() => {});
  document.querySelectorAll(".card.playing").forEach((c) => c.classList.remove("playing"));
  card.classList.add("playing");
}

el.audio.addEventListener("error", () => {
  if (state.playingKey) {
    el.playerInfo.textContent = "Preview failed mid-stream — see server log";
  }
});

// ---------------------------------------------------------------------------
// Volume (cubic curve)
// ---------------------------------------------------------------------------
// Slider 0-100 maps to gain as gain = (pos/100)^3. Perceived loudness is
// roughly logarithmic, so a cube makes the slider feel even along its whole
// travel; a linear slider spends most of its useful range in the first few
// pixels and then jumps to "too loud".
const VOL_KEY = "omnisongscraper.vol";
const VOL_DEFAULT = 80;

const sliderToGain = (pos) => (pos / 100) ** 3;
const gainToSlider = (gain) => Math.round(Math.cbrt(Math.max(0, gain)) * 100);

let muteRestore = VOL_DEFAULT;

function setVolIcon(pos) {
  el.volToggle.textContent = pos === 0 ? "🔇" : pos < 34 ? "🔈" : pos < 67 ? "🔉" : "🔊";
  el.volToggle.title = pos === 0 ? "Unmute" : "Mute";
}

function applyVolume(pos) {
  pos = Math.min(100, Math.max(0, Math.round(pos)));
  el.volume.value = pos;
  el.audio.volume = sliderToGain(pos); // silently ignored where volume is read-only (iOS)
  el.volume.style.setProperty("--vol-fill", `${pos}%`);
  setVolIcon(pos);
  if (pos > 0) {
    try { localStorage.setItem(VOL_KEY, String(pos)); } catch {}
  }
}

const storedVol = localStorage.getItem(VOL_KEY);
applyVolume(storedVol == null ? VOL_DEFAULT : Number(storedVol));

el.volume.addEventListener("input", () => applyVolume(Number(el.volume.value)));

el.volToggle.addEventListener("click", () => {
  const pos = Number(el.volume.value);
  if (pos > 0) {
    muteRestore = pos;
    applyVolume(0);
  } else {
    applyVolume(muteRestore || VOL_DEFAULT);
  }
});

// The native <audio controls> volume slider can still change the gain; mirror
// it back onto ours (position = cube root of the real gain).
el.audio.addEventListener("volumechange", () => {
  const pos = gainToSlider(el.audio.volume);
  if (Math.abs(pos - Number(el.volume.value)) <= 1) return;
  el.volume.value = pos;
  el.volume.style.setProperty("--vol-fill", `${pos}%`);
  setVolIcon(pos);
});

el.playerClose.addEventListener("click", () => {
  el.audio.pause();
  el.player.classList.add("hidden");
  syncPlayerSpace();
  document.querySelectorAll(".card.playing").forEach((c) => c.classList.remove("playing"));
});

// ---------------------------------------------------------------------------
// Import
// ---------------------------------------------------------------------------

async function importTracks(tracks) {
  const body = { tracks: tracks.map((t) => ({
    url: t.url,
    title: t.title,
    artist: t.artist,
    artists: t.artists || [],
    album: t.album,
    album_artist: t.album_artist,
    track_number: t.track_number,
    year: t.year,
    cover: t.cover,
    source: t.source,
    is_explicit: t.is_explicit,
  })) };
  const res = await fetch("/api/import", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    alert(`Import failed: ${err.detail || res.status}`);
    return;
  }
  const data = await res.json();
  state.selected.clear();
  el.resultActions.classList.add("hidden");
  showJobs();
  openJob(data.job_id);
}

// ---------------------------------------------------------------------------
// Jobs
// ---------------------------------------------------------------------------

function showJobs() {
  state.view = "jobs";
  el.search.classList.add("hidden");
  el.jobs.classList.remove("hidden");
  el.navSearch.classList.remove("active");
  el.navJobs.classList.add("active");
  pollJobs();
}

function showSearch() {
  state.view = "search";
  el.jobs.classList.add("hidden");
  el.search.classList.remove("hidden");
  el.navJobs.classList.remove("active");
  el.navSearch.classList.add("active");
}

el.navSearch.addEventListener("click", showSearch);
el.navJobs.addEventListener("click", showJobs);

async function pollJobs() {
  try {
    const res = await fetch("/api/jobs");
    const data = await res.json();
    state.jobs = data.jobs || [];
    renderJobs();
  } catch { /* server restarting */ }
}

function renderJobs() {
  const active = state.jobs.filter((j) => j.state !== "done");
  el.jobsBadge.textContent = String(active.length);
  el.jobsBadge.classList.toggle("hidden", active.length === 0);

  if (state.view !== "jobs") return;
  if (state.currentJobId != null) {
    openJob(state.currentJobId, true);
  }
  el.jobList.innerHTML = "";
  for (const j of state.jobs.slice().reverse()) {
    const card = document.createElement("div");
    card.className = "job-card";
    const done = j.done_count, total = j.total;
    const pct = total ? Math.round((done / total) * 100) : 0;
    card.innerHTML = `
      <div class="row1">
        <span class="name">${esc(j.name)}</span>
        <span class="muted">#${j.id} · ${stateLabel(j.state)} · ${done}/${total}</span>
      </div>
      <div class="progress-track"><div class="fill" style="width:${pct}%"></div></div>`;
    card.addEventListener("click", () => openJob(j.id));
    el.jobList.appendChild(card);
  }
}

async function openJob(id, silent = false) {
  state.currentJobId = id;
  try {
    const res = await fetch(`/api/jobs/${id}`);
    const job = await res.json();
    renderJobDetail(job);
  } catch (err) {
    if (!silent) alert(`Failed to load job: ${err}`);
  }
}

let candSelection = {}; // track_id -> selected candidate index
let manualCands = {}; // track_id -> candidates from manual MB search
let manualSearchState = {}; // track_id -> "idle" | "searching" | "error" | "empty"
let conflictSelection = {}; // track_id -> action

function renderJobDetail(job) {
  state.lastJob = job;
  el.jobDetail.classList.remove("hidden");
  const allDone = job.tracks.every((t) => ["done", "error", "skipped"].includes(t.state));
  el.jobDetail.innerHTML = `
    <button class="btn back" id="job-back">← Jobs</button>
    <h2>Job #${job.id}: ${esc(job.name)}</h2>
    <p class="muted">${job.done_count}/${job.total} tracks · ${elapsed(job.created_at)}</p>
    ${job.tracks.map((t) => trackHtml(job, t)).join("")}
    ${allDone ? '<button class="btn primary" id="job-close">Close</button>' : ""}`;
  $("#job-back").addEventListener("click", () => {
    state.currentJobId = null;
    el.jobDetail.classList.add("hidden");
  });
  const close = $("#job-close");
  if (close) close.addEventListener("click", () => {
    state.currentJobId = null;
    el.jobDetail.classList.add("hidden");
  });
}

function trackHtml(job, t) {
  let extra = "";
  if (t.state === "awaiting_mb") {
    extra = mbSection(job, t);
  } else if (t.state === "awaiting_conflict") {
    extra = conflictSection(job, t);
  }
  const err = t.error ? `<div class="err">${esc(t.error)}</div>` : "";
  const dest = t.result ? `<div class="dest">${esc(t.result.path)}${t.result.mb_match ? "" : ' <span style="color:var(--warn)">(no MB match — source metadata)</span>'}</div>` : "";
  return `
    <div class="track-row" data-track="${esc(t.id)}">
      <div class="row1">
        <span class="ttl">${esc(t.source.title || t.url)}</span>
        <span class="state ${esc(t.state)}">${stateLabel(t.state)}</span>
      </div>
      <div class="muted" style="font-size:12px">${esc(t.source.artist || "")}</div>
      ${err}${dest}${extra}
    </div>`;
}

function mbSection(job, t) {
  const cands = t.mb_candidates || [];
  if (!cands.length) {
    const manual = manualCands[t.id] || [];
    const st = manualSearchState[t.id] || "idle";
    let searchRow = "";
    if (st === "searching") {
      searchRow = `<p class="muted" style="margin:6px 0">Searching MusicBrainz… (can take up to a minute)</p>`;
    } else if (st === "error") {
      searchRow = `<p class="err" style="margin:6px 0">MusicBrainz search failed.</p>
        <button class="btn mb-apply" data-action="search" style="border-color:var(--err)">Retry search</button>`;
    } else if (st === "empty") {
      searchRow = `<p class="muted" style="margin:6px 0">No results found. You can still import with source metadata.</p>`;
    } else if (!manual.length) {
      searchRow = `
      <button class="btn mb-apply" data-action="search" style="border-color:var(--info)">
        Search MusicBrainz manually
      </button>`;
    }
    const candList = manual.length ? `
      ${manual.map((c, i) => `
        <label class="cand-item ${(candSelection[t.id] ?? 0) === i ? "selected" : ""}" data-i="${i}">
          <input type="radio" name="cand-${esc(t.id)}" ${(candSelection[t.id] ?? 0) === i ? "checked" : ""} style="margin-top:2px">
          <div class="meta">
            <div class="title">${esc(c.album)} <span class="muted">(${esc(c.date || "?")})</span></div>
            <div class="sub">${esc(c.artist)} · ${esc(c.title)} · ${esc(c.format || "?")} · ${c.track_count || "?"} tracks${c.status ? " · " + esc(c.status) : ""} · score ${c.score}</div>
          </div>
        </label>`).join("")}
      <div class="resolve-actions">
        <button class="btn primary mb-apply" data-action="mb">Tag with selected</button>
      </div>` : "";
    return `
    <div class="cand-list">
      <h4>No MusicBrainz match — confirm import</h4>
      <p class="muted" style="margin:6px 0">MusicBrainz couldn't find this track.
        It will be imported with source metadata (${esc(t.source.title || "")} — ${esc(t.source.artist || "")}${t.source.album ? " · " + esc(t.source.album) : ""}).
        ${job.fallback_policy ? `<span style="color:var(--warn)">Job policy: apply "${esc(job.fallback_policy)}" to all unmatched tracks.</span>` : ""}</p>
      ${searchRow}
      ${candList}
      <div class="resolve-actions">
        <button class="btn primary mb-apply" data-action="source">Import with source metadata</button>
        <button class="btn mb-apply" data-action="source" data-apply-all="1">…and apply to all remaining</button>
        <button class="btn mb-apply" data-action="skip">Skip track</button>
        <button class="btn mb-apply" data-action="skip" data-apply-all="1">…skip all remaining</button>
      </div>
    </div>`;
  }
  const selected = candSelection[t.id] ?? 0;
  const items = cands.map((c, i) => `
    <label class="cand-item ${i === selected ? "selected" : ""}" data-i="${i}">
      <input type="radio" name="cand-${esc(t.id)}" ${i === selected ? "checked" : ""} style="margin-top:2px">
      <div class="meta">
        <div class="title">${esc(c.album)} <span class="muted">(${esc(c.date || "?")})</span></div>
        <div class="sub">${esc(c.artist)} · ${esc(c.title)} · ${esc(c.format || "?")} · ${c.track_count || "?"} tracks${c.status ? " · " + esc(c.status) : ""}</div>
      </div>
    </label>`).join("");
  return `
    <div class="cand-list">
      <h4>MusicBrainz is ambiguous — choose a release</h4>
      ${items || '<p class="muted">No candidates</p>'}
      <div class="resolve-actions">
        <button class="btn primary mb-apply" data-action="mb">Use selected</button>
        <button class="btn mb-apply" data-action="source">Use source metadata</button>
        <button class="btn mb-apply" data-action="skip">Skip track</button>
      </div>
    </div>`;
}

function conflictSection(job, t) {
  const c = t.conflict || {};
  const existing = c.existing || {};
  const keys = Object.keys(existing).length ? Object.keys(existing).slice(0, 12) : ["title", "artist", "album", "albumartist"];
  const rows = keys.map((k) =>
    `<tr><td class="k">${esc(k)}</td><td>${esc(existing[k])}</td></tr>`).join("");
  return `
    <div class="conflict-box">
      <h4>Already in the library — compare and choose</h4>
      <div class="compare">
        <div class="side">
          <h5>Existing file</h5>
          <div class="muted">${esc(c.path || "")}</div>
          <table>${rows}</table>
        </div>
        <div class="side">
          <h5>New download</h5>
          <div class="muted">target: ${esc(c.dest || "")}</div>
          <div class="muted">${fmtBytes(c.new_size)}</div>
          <table>
            <tr><td class="k">title</td><td>${esc(t.source.title || "")}</td></tr>
            <tr><td class="k">artist</td><td>${esc(t.source.artist || "")}</td></tr>
            <tr><td class="k">album</td><td>${esc(t.source.album || "")}</td></tr>
            <tr><td class="k">track</td><td>${esc(t.source.track_number ?? "")}</td></tr>
            <tr><td class="k">MB match</td><td>${t.mb_match ? "yes" : "no"}</td></tr>
          </table>
        </div>
      </div>
      <div class="resolve-actions">
        <button class="btn primary conflict-apply" data-action="replace">Replace existing</button>
        <button class="btn conflict-apply" data-action="keep">Keep existing</button>
        <button class="btn conflict-apply" data-action="skip">Skip</button>
      </div>
    </div>`;
}

async function resolve(jobId, trackId, decision) {
  const res = await fetch(`/api/jobs/${jobId}/resolve`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ track_id: trackId, decision }),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    alert(`Resolution failed: ${err.detail || res.status}`);
  }
}

// Event delegation for dynamic resolution UI
document.addEventListener("click", async (e) => {
  const mbBtn = e.target.closest(".mb-apply");
  if (mbBtn) {
    const row = mbBtn.closest(".track-row");
    const job = state.lastJob;
    if (!job || job.id !== state.currentJobId) return;
    const track = job.tracks.find((t) => t.id === row.dataset.track);
    if (!track) return;
    const action = mbBtn.dataset.action;
    if (action === "search") {
      const params = new URLSearchParams({
        title: track.source.title || "",
        artist: track.source.artist || "",
        album: track.source.album || "",
        track_number: track.source.track_number || "",
        year: track.source.year || "",
      });
      manualSearchState[track.id] = "searching";
      openJob(job.id, true); // render "Searching…" immediately
      fetch(`/api/mb-search?${params}`)
        .then((res) => {
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          return res.json();
        })
        .then((data) => {
          manualCands[track.id] = data.candidates || [];
          candSelection[track.id] = 0;
          manualSearchState[track.id] = manualCands[track.id].length ? "idle" : "empty";
        })
        .catch(() => {
          manualSearchState[track.id] = "error";
        })
        .finally(() => {
          if (state.currentJobId === job.id) openJob(job.id, true);
        });
      return;
    }
    let decision = { action };
    if (mbBtn.dataset.applyAll) decision.apply_all = true;
    if (action === "mb") {
      const pool = manualCands[track.id] || track.mb_candidates || [];
      const idx = candSelection[track.id] ?? 0;
      decision.candidate = pool[idx];
    }
    await resolve(job.id, track.id, decision);
    return;
  }
  const cBtn = e.target.closest(".conflict-apply");
  if (cBtn) {
    const row = cBtn.closest(".track-row");
    const job = state.lastJob;
    if (!job || job.id !== state.currentJobId) return;
    const track = job.tracks.find((t) => t.id === row.dataset.track);
    if (!track) return;
    await resolve(job.id, track.id, { action: cBtn.dataset.action });
    return;
  }
});

document.addEventListener("change", (e) => {
  const radio = e.target.closest(".cand-item input[type=radio]");
  if (!radio) return;
  const row = radio.closest(".track-row");
  const item = radio.closest(".cand-item");
  const idx = Number(item.dataset.i);
  candSelection[row.dataset.track] = idx;
  row.querySelectorAll(".cand-item").forEach((ci, i) => ci.classList.toggle("selected", i === idx));
});

// ---------------------------------------------------------------------------
// Polling
// ---------------------------------------------------------------------------

// Deep-link support: ?q=... auto-runs a search on load (e.g. opened from
// outside with the currently playing song). Not reactive to later URL edits —
// just a one-shot seed on page load.
const urlParams = new URLSearchParams(location.search);
const urlQ = urlParams.get("q");
if (urlQ) {
  el.searchInput.value = urlQ;
  runSearch();
}

setInterval(() => {
  pollJobs();
  if (state.view === "jobs" && state.currentJobId != null) {
    openJob(state.currentJobId, true);
  }
}, 2500);

pollJobs();
