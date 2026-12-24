const $ = (id) => document.getElementById(id);
const state = { encoders: {}, scans: [], cwd: "", file: null, info: null, t: null, estTimer: null, view: { z: null, x: 0, y: 0 } };

function el(tag, { dataset, ...props } = {}, ...children) {
  const e = Object.assign(document.createElement(tag), props);
  Object.assign(e.dataset, dataset);
  e.append(...children);
  return e;
}

const fmtTime = (s) => {
  s = Math.floor(s);
  return `${Math.floor(s / 3600)}:${String(Math.floor(s / 60) % 60).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`;
};
const fmtSize = (b) => {
  if (b == null) return "?";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (b >= 1024 && i < u.length - 1) { b /= 1024; i++; }
  return `${b.toFixed(i > 2 ? 2 : 0)} ${u[i]}`;
};

// "620–790 MB": the unit once when both share it
const fmtRange = (a, b) => {
  const [x, y] = [fmtSize(a), fmtSize(b)];
  return x === y ? x : x.split(" ")[1] === y.split(" ")[1] ? `${x.split(" ")[0]}–${y}` : `${x}–${y}`;
};
const fmtLeft = (s) => {
  const min = Math.round(s / 60);
  return s < 60 ? `${Math.max(1, Math.round(s))} s` : min < 60 ? `${min} min` : `${Math.floor(min / 60)} h ${String(min % 60).padStart(2, "0")} min`;
};
const fmtRate = (bps) => (!bps ? "?" : bps >= 1e6 ? `${(bps / 1e6).toFixed(1)} Mbps` : `${Math.round(bps / 1e3)} kbps`);
const CODEC_NAMES = { h264: "H.264", hevc: "HEVC", av1: "AV1", vp9: "VP9", mpeg2video: "MPEG-2", truehd: "TrueHD",
  eac3: "Dolby Digital Plus", ac3: "Dolby Digital", aac: "AAC", opus: "Opus", flac: "FLAC", mp3: "MP3", dts: "DTS",
  subrip: "SRT", ass: "ASS", ssa: "SSA", hdmv_pgs_subtitle: "PGS", dvd_subtitle: "VobSub", mov_text: "MP4 text", webvtt: "WebVTT" };
const codecName = (c, profile) => (c === "dts" && profile ? profile : CODEC_NAMES[c] || c?.toUpperCase() || "?");
const CHANNELS = { 1: "mono", 2: "stereo", 6: "5.1", 8: "7.1" };

const has = (feature) => state.features?.includes(feature);
// ---------- HDR ----------
// the screen and browser show HDR, so HDR stills come as HDR10 AVIF; otherwise both are tonemapped to SDR
const hdrScreen = () => has("hdr_preview") && matchMedia("(dynamic-range: high)").matches;
const hdrMode = () => (has("tonemap") ? $("hdr-mode").value : "keep");
// the open file's encode is tonemapped to SDR: always, or chosen for it under Encoding (in Keep or Ask mode)
const tonemapOn = () => !!state.info?.hdr && (hdrMode() === "sdr" || $("hdr-choice").value === "sdr");
const tonemapParam = () => (tonemapOn() ? { tonemap: true } : {});
const stillHdr = () => (state.info?.hdr && hdrScreen() ? { hdr: true } : {});
const PX_4K = 3840 * 2160;
// seconds of tonemapping for a video, from the speed the tonemapper showed at startup
const tonemapSecs = (secs, w, h, fps) => (secs * (fps || 24) * w * h) / (state.tonemap.fps4k * PX_4K);
// seconds of a Thorough check: the speed of the last one here, or a guess (about 100 fps of 4K) until one has run
const thoroughSecs = (secs, w, h, fps) => (secs * (fps || 24) * w * h) / (state.thoroughSpeed || 100 * PX_4K);
const forFilm = (f) => `about ${fmtLeft(f(7200, 1920, 1080, 24))} for a 2-hour 1080p film and ${fmtLeft(f(7200, 3840, 2160, 24))} at 4K`;
function tonemapWarn(info) {
  const t = state.tonemap;
  const time = info ? `about ${fmtLeft(tonemapSecs(info.duration, info.width, info.height, info.fps))} for this video`
    : forFilm(tonemapSecs);
  return `Tonemapping runs on the ${t.label} here at about ${Math.round(t.fps4k)} fps of 4K: ${time}, on top of measuring and encoding, which slow down with it.`;
}
const LOST_HDR = "With Delete original on, each HDR original is deleted after tonemapping, and the SDR encode can't be turned back into HDR.";
function thoroughWarn(info) {
  const time = info ? `about ${fmtLeft(thoroughSecs(info.duration, info.width, info.height, info.fps))} for this video`
    : forFilm(thoroughSecs);
  return `Adds ${time} to each encode${state.thoroughSpeed ? ", at the speed the last thorough check ran here" : " (a guess until one has run here)"}.`;
}
const HDR_HINT = {
  keep: "HDR videos stay HDR, with their colours and HDR10 metadata, and each encode is checked for them. An open HDR video can still be tonemapped under Encoding.",
  ask: "When you open an HDR video, an HDR choice appears under Encoding; queueing a folder or an unopened file asks. Tonemapping makes an SDR version for players and TVs that show HDR too dark or washed out.",
  sdr: "Every HDR video is encoded as SDR, for players and TVs that show HDR too dark or washed out. SDR videos are encoded as usual.",
};
function showHdrMode() {
  const mode = $("hdr-mode").value;
  $("hdr-mode-hint").textContent = HDR_HINT[mode];
  const warn = mode === "keep" || !state.tonemap ? "" : [tonemapWarn(), $("delete-original").checked && LOST_HDR].filter(Boolean).join(" ");
  $("hdr-mode-warn").textContent = warn;
  $("hdr-mode-warn").hidden = !warn;
  $("hdr-choice-row").hidden = !(has("tonemap") && state.info?.hdr && mode !== "sdr");
  const sdr = $("hdr-choice").value === "sdr";
  $("hdr-choice-hint").textContent = sdr ? `The encode can't be turned back into HDR.${$("delete-original").checked ? " The HDR original is deleted after." : ""}`
    : "Tonemap if your players show it too dark or washed out.";
  $("hdr-choice-hint").classList.toggle("bad", sdr);
}
function showThorough() {
  $("thorough-warn").hidden = !$("thorough-check").checked;
  $("thorough-warn").textContent = thoroughWarn();
}
const cropOn = () => has("crop") && $("crop").checked;
const cropParam = () => (cropOn() ? { crop: true } : {});

// Settings are saved on the server (cache/prefs.json), so they survive rebuilds and are the same on every device.
// The first load copies over what this browser had saved. A server without prefs.js: this browser's storage.
const store = !window.PREFS ? localStorage : new Proxy(window.PREFS, {
  set(t, k, v) { t[k] = unsaved[k] = String(v); clearTimeout(savePrefs.t); savePrefs.t = setTimeout(savePrefs, 300); return true; },
});
let unsaved = {};
// Only what changed here: the rest may have been changed on another device since this page loaded.
// An older server replaces them all with what it's sent, so it gets them all.
function savePrefs() {
  const changed = unsaved;
  unsaved = {};
  api("/api/prefs", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(has("prefs_merge") ? changed : window.PREFS) })
    .catch((e) => { unsaved = { ...changed, ...unsaved }; toast(`Couldn't save settings: ${e.message}`); }); // sent again with the next change
}
if (window.PREFS && !Object.keys(window.PREFS).length && localStorage.length) {
  Object.assign(window.PREFS, localStorage);
  savePrefs();
}

async function api(url, opts) {
  const r = await fetch(url, opts);
  if (r.status === 401) { location.href = "/login"; throw new Error("signed out"); } // session expired
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
  return r;
}

const post = (body) => ({ method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

// Send a change, say what went wrong if it failed, and redraw the list it changed either way
async function act(failed, refresh, url, opts) {
  try {
    await api(url, opts);
  } catch (e) {
    ask({ title: failed, text: e.message, cancel: false });
  }
  refresh();
}

const pollApi = (url) => api(url, { signal: AbortSignal.timeout(30000) }); // a hung request must not stop the 2 s refresh for good

// Fill a panel's list, touching only the rows that changed. Each item is a message, or an array passed to build whose
// first value has an id.
function syncRows(list, items, build) {
  if (list.matches(":active")) return; // mouse down on a row: replacing its button now would lose the click
  const focused = document.activeElement, focusedId = list.contains(focused) ? focused.closest("li").rowId : null;
  const old = new Map([...list.children].map((li) => [li.rowKey, li]));
  const rows = items.map((x) => {
    const rowKey = JSON.stringify(x);
    const li = old.get(rowKey) ?? Object.assign(typeof x === "string" ? el("li", { className: "muted", textContent: x }) : build(...x), { rowKey, rowId: x[0].id });
    old.delete(rowKey);
    return li;
  });
  for (const li of old.values()) li.remove();
  rows.forEach((li, i) => { if (list.children[i] !== li) list.insertBefore(li, list.children[i] ?? null); });
  if (focusedId != null && !list.contains(focused)) { // its row was redrawn: keep the keyboard on the same button
    const buttons = rows.find((li) => li.rowId === focusedId)?.querySelectorAll("button") ?? [];
    [...buttons].find((b) => b.textContent === focused.textContent)?.focus();
  }
}

// ---------- settings ----------

// "1:02:03.5", "2:03" or "3.5" in seconds; null when empty, NaN when it isn't a time
function parseTime(text) {
  if (!text.trim()) return null;
  if (!/^(\d+:){0,2}\d+(\.\d+)?$/.test(text.trim())) return NaN;
  return text.trim().split(":").reduce((total, part) => total * 60 + Number(part), 0);
}
// {start, end} of two time fields, without what's empty; marks a field that isn't a time
function trimOf(startId, endId) {
  const [start, end] = [startId, endId].map((id) => {
    const t = parseTime($(id).value);
    $(id).setCustomValidity(Number.isNaN(t) ? "Write a time like 1:30" : "");
    return t || null;
  });
  return { ...(start != null && { start }), ...(end != null && { end }) };
}
for (const id of ["trim-start", "trim-end", "quick-start", "quick-end"])
  $(id).addEventListener("input", () => $(id).setCustomValidity("")); // else a corrected time stays refused
const trimParams = () => (has("trim") ? trimOf("trim-start", "trim-end") : {});
const fitMb = () => (has("fit") && $("fit-mb").valueAsNumber > 0 ? $("fit-mb").valueAsNumber : null);
const copying = () => $("encoder").value === "copy";
// nothing to sample or score: the video is copied, or its quality follows from a size limit when it runs
const unmeasured = () => copying() || fitMb() != null;

function settings() {
  const s = {
    encoder: $("encoder").value,
    quality: $("quality").value,
    preset: $("preset").value,
    audio: $("audio").value,
    kbps: $("kbps").value,
    langs: $("langs").value.trim(),
    anime: $("content").value === "auto" ? !!state.info?.anime : $("content").value === "anime",
  };
  if ($("max-height").value) s.max_height = $("max-height").value; // omitted = keep source size
  if (cropOn()) s.crop = true;
  if (tonemapOn()) s.tonemap = true;
  if (has("mp4")) s.container = $("container").value;
  return { ...s, ...trimParams() };
}
const qs = (o) => new URLSearchParams(o).toString();
// not an encode setting: it only decides which quality the recommendation picks and what counts as passing
const vmafTarget = () => {
  const t = $("vmaf-target").valueAsNumber;
  return t >= 50 && t <= 99 ? t : state.defaultTarget;
};
// what must reach the target (see ff.RULES); an older server only knows the default
const vmafRule = () => has("vmaf_rule") ? $("vmaf-rule").value : "both";
const GAP_DEFAULT = 2, GAP_MAX = 20; // ff.FLOOR_GAP, ff.MAX_GAP
// the Average rule's clip allowance: how far below the target a clip may score; null: no limit
const vmafGap = () => {
  if ($("vmaf-gap-none").checked) return null;
  const g = $("vmaf-gap").valueAsNumber;
  return g >= 0 && g <= GAP_MAX ? g : GAP_DEFAULT;
};
const ruleParams = () => {
  const rule = vmafRule(), gap = rule === "average" ? vmafGap() : null;
  return gap == null ? { rule } : { rule, gap };
};
// whether a tune or score answer was made with the rule chosen now
const sameRule = (t) => (t.rule ?? "both") === vmafRule() && (t.gap ?? null) === (ruleParams().gap ?? null);
// a short note for the queue and the measured line; empty for the default
const ruleNote = (rule, gap) => rule === "worst" ? "every clip"
  : rule !== "average" ? "" : gap == null ? "average only" : `clips up to ${gap} below`;
const HARD = "a hard stretch (dark scenes, film grain, fast action)";
function ruleInfo(rule, gap) {
  if (rule === "worst") return { hint: "Every measured clip must reach the target, so the hardest clip decides the quality of the whole file.",
    warn: "Files come out bigger: one grainy or dark clip pushes the whole file to a higher quality than the rest needs. More files fail with no setting reaching the target, or are skipped as already efficient." };
  if (rule !== "average") return { hint: "Each file's measured clips must average the target, and no clip may score more than 2 below it, so one hard scene can't hide behind easy ones.", warn: "" };
  if (gap == null) return { hint: "Only the average of the measured clips must reach the target. Files come out smaller.",
    warn: `Easy scenes lift the average, so ${HARD} can score well below the target and look visibly worse than the rest.` };
  const hint = `The measured clips must average the target, and no clip may score more than ${gap} below it.`;
  if (gap === GAP_DEFAULT) return { hint: `${hint} The same as the recommended rule.`, warn: "" };
  if (gap < GAP_DEFAULT) return { hint, warn: "Stricter than the recommended 2: files come out bigger, and more of them fail with no setting reaching the target." };
  return { hint: `${hint} Files come out smaller.`,
    warn: `A clip may score up to ${gap} below the target, so ${HARD} can look worse than the rest.${gap >= 6 ? " About 6 VMAF points is one just-noticeable difference, so most viewers could see it." : ""}` };
}
function showRule() {
  const rule = $("vmaf-rule").value;
  $("vmaf-gap-row").hidden = rule !== "average";
  $("vmaf-gap").disabled = $("vmaf-gap-none").checked;
  const { hint, warn } = ruleInfo(rule, rule === "average" ? vmafGap() : null);
  $("vmaf-rule-hint").textContent = hint;
  $("vmaf-rule-warn").textContent = warn;
  $("vmaf-rule-warn").hidden = !warn;
}

function onEncoderChange() {
  const e = state.encoders[$("encoder").value];
  Object.assign($("quality"), { min: e.qmin, max: e.qmax, value: e.qdef });
  $("quality-val").value = e.qdef;
  $("quality-hint").textContent = e.better === "higher" ? "Higher values improve quality" : "Lower values improve quality";
  const presetName = (p) => [p, e.preset_labels[p], p === e.pdef && "default"].filter(Boolean).join(" · ");
  $("preset").replaceChildren(...e.presets.map((p) => el("option", { value: p, textContent: presetName(p), selected: p === e.pdef })));
  $("preset-wrap").hidden = !e.presets.length;
  syncUnmeasured();
  onSettingsChange();
  autoPick();
}

function syncUnmeasured() {
  document.querySelector(".quality").hidden = document.querySelector(".target").hidden = unmeasured();
  for (const id of ["encoder", "preset", "audio", "kbps"]) $(id).disabled = fitMb() != null;
  for (const id of ["max-height", "content"]) $(id).disabled = copying() && fitMb() == null;
  $("motion").disabled = unmeasured();
}

let debounce;
function onSettingsChange() {
  $("quality-val").value = $("quality").value;
  const { value, min, max } = $("quality");
  $("quality").style.setProperty("--fill", `${100 * (value - min) / (max - min || 1)}%`);
  $("kbps-wrap").hidden = $("audio").value === "copy";
  if (state.info) pendingResults();
  clearTimeout(debounce);
  debounce = setTimeout(() => { if (state.t != null) showEncoded(); pollEstimate(); pollScore(); }, 400);
}

async function loadCaps() {
  const caps = await (await api("/api/capabilities")).json();
  const kind = { vaapi: "GPU", hw: "GPU", cpu: "CPU" };
  for (const e of caps.encoders) {
    state.encoders[e.name] = e;
    $("encoder").append(el("option", { value: e.name, textContent: e.kind === "copy" ? "Keep the video as it is" : `${e.codec} · ${kind[e.kind]} (${e.name})` }));
  }
  $("max-height").append(...caps.max_heights.map((h) => el("option", { value: h, textContent: `Max ${h}p` })));
  $("library").replaceChildren(...caps.libraries.map((n) => el("option", { value: n, textContent: n })));
  if (caps.libraries.includes(store.library)) $("library").value = store.library;
  state.features = caps.features || []; // the page is served live, so the API behind it may be older
  for (const [id, feature] of [["container-row", "mp4"], ["fit-row", "fit"], ["trim-row", "trim"], ["quick-open", "quick"], ["goal-row", "goals"], ["motion", "motion"]])
    $(id).hidden = !has(feature);
  $("quick-hours").textContent = caps.quick_hours ?? 24;
  $("logout").hidden = caps.login === false;
  state.watchMinutes = caps.watch_minutes ?? 30;
  showGoals();
  $("trash-row").hidden = !state.features.includes("trash");
  $("rename-row").hidden = !state.features.includes("rename");
  $("crop-row").hidden = !state.features.includes("crop");
  $("trash-days").textContent = caps.trash_days;
  state.tonemap = caps.tonemap;
  state.thoroughSpeed = caps.thorough_speed;
  $("hdr-mode-row").hidden = !has("tonemap");
  $("delete-bigger-row").hidden = !has("delete_bigger");
  showHdrMode();
  showThorough();
  state.defaultTarget = caps.vmaf_target;
  state.clips = caps.tune_clips;
  $("parallel-row").hidden = !state.features.includes("parallel");
  $("gpu-decode-row").hidden = !state.features.includes("gpu_decode");
  $("deinterlace-row").hidden = !has("deinterlace");
  refreshWatches();
  $("audio-retry-row").hidden = !state.features.includes("audio_retry");
  $("parallel").replaceChildren(...Array.from({ length: caps.max_parallel || 1 }, (_, i) => el("option", { value: i + 1, textContent: i + 1 })));
  $("vmaf-target").value = store.vmafTarget || caps.vmaf_target;
  $("vmaf-rule-row").hidden = !has("vmaf_rule");
  $("anime-model-row").hidden = !has("anime_model");
  $("prefs-tab-video").hidden = !["vmaf_rule", "tonemap", "crop", "deinterlace", "anime_model"].some(has);
  $("prefs-tab-performance").hidden = !["parallel", "gpu_decode"].some(has);
  if ($("prefs").open) refreshAnimeModel();
  if (!caps.encoders.some((e) => e.kind !== "copy")) $("encoder").prepend(el("option", { textContent: "No working encoders found", disabled: true }));
  if ($("encoder").value) onEncoderChange();
}

// ---------- file browser ----------

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS(svg.namespaceURI, "use");
  use.setAttribute("href", `#i-${name}`);
  svg.setAttribute("aria-hidden", "true");
  svg.classList.add("icon");
  svg.append(use);
  return svg;
}

function filterEntries() {
  const query = $("filter").value.trim().toLowerCase();
  let matches = 0;
  for (const row of $("entries").children) {
    row.hidden = !!query && !row.dataset.name?.includes(query);
    if (!row.hidden) matches++;
  }
  $("no-matches").hidden = matches > 0;
}
$("filter").addEventListener("input", filterEntries);

const isUpload = (path) => path.startsWith("@quick/");
const shownName = (path) => (isUpload(path) ? path.split("/").pop() : path);
const isOutput = (name) => /-encoded\.[^.]+$/.test(name);

async function browse(path) {
  state.browsing = path;
  let data;
  try {
    data = await (await api(`/api/browse?${qs({ path })}`)).json();
  } catch (e) {
    if (state.browsing === path) toast(`Couldn't open ${path}: ${e.message}`);
    return;
  }
  if (state.browsing !== path) return; // another folder was clicked meanwhile
  $("filter").value = "";
  $("no-matches").hidden = true;
  $("entries").scrollTop = 0;
  state.cwd = data.path;
  scanLabel();
  const parts = data.path ? data.path.split("/") : [];
  $("crumbs").hidden = parts.length < 2;
  $("crumbs").replaceChildren(
    ...parts.map((p, i) => el("button", { textContent: p, onclick: () => browse(parts.slice(0, i + 1).join("/")) })),
  );
  const join = (n) => (data.path ? `${data.path}/${n}` : n);
  const queueBtn = (p, label, folder = false) => el("button", { className: "q", ariaLabel: `Queue ${label}`, title: `Queue ${label}`, onclick: () => queue([p], label, folder) }, icon("plus"));
  const entry = (name, dir) => {
    const path = join(name);
    const button = el("button", { className: "name", title: name,
      onclick: () => dir ? browse(path) : openFile(path, button) },
      icon(dir ? "folder" : "film"), el("span", { textContent: name }));
    if (!dir && path === state.file) button.setAttribute("aria-current", "true");
    return el("li", { dataset: { name: name.toLowerCase() } }, button);
  };
  $("entries").replaceChildren(
    ...data.dirs.map((d) => {
      const row = entry(d, true);
      row.append(queueBtn(join(d), `folder "${d}"`, true));
      return row;
    }),
    ...data.files.map((f) => {
      const row = entry(f.name, false);
      row.append(el("small", { textContent: fmtSize(f.size) }));
      if (isOutput(f.name)) row.append(el("small", { className: "good", textContent: "encoded" }));
      else row.append(queueBtn(join(f.name), `"${f.name}"`));
      return row;
    }),
  );
  if (!data.dirs.length && !data.files.length) $("entries").append(el("li", { className: "muted", textContent: "No videos here" }));
  if (!data.dirs.length) return;
  // Folder sizes come separately: walking a big library takes a while, and the list shouldn't wait for it
  const sizes = await api(`/api/sizes?${qs({ path: data.path })}`).then((r) => r.json(), () => ({}));
  if (state.cwd !== data.path) return; // moved on meanwhile
  for (const row of $("entries").children) {
    const size = sizes[row.querySelector("button.name")?.title];
    if (size != null && !row.querySelector("small")) row.querySelector("button.q").before(el("small", { textContent: fmtSize(size) }));
  }
}

// ---------- savings finder ----------
// Scans queue on the server and run one at a time; this page lists them in the Scans panel and shows one in #scan.

const plural = (n, word) => `${n.toLocaleString()} ${word}${n === 1 ? "" : "s"}`;
function scanText(s) {
  return s.state === "running" ? (s.of ? `Checked ${s.step.toLocaleString()} of ${plural(s.of, "video")}` : "Listing videos…")
    : s.state === "queued" ? "Waiting for the scan ahead of it"
    : s.state === "failed" ? `Scan failed: ${s.error}`
    : !s.total ? "No videos to encode" : `${plural(s.total, "video")} · ≈ −${fmtSize(s.saving)}`;
}

function scanLabel() {
  const s = state.scans.find((x) => x.path === state.cwd);
  $("scan-open-label").textContent = s?.state === "running" && s.of ? `Checking ${s.step}/${s.of}…`
    : s?.state === "running" || s?.state === "queued" ? "Scan queued" : s?.state === "done" ? "Savings ready" : "Find savings";
}

async function addScan(path) {
  try {
    const s = await (await api("/api/scans", post({ path }))).json();
    state.scans = [...state.scans.filter((x) => x.path !== s.path), s]; // a fresh scan replaces the folder's old one
    showScan(s.id);
    refreshScans();
  } catch (e) {
    ask({ title: "Couldn't start the scan", text: e.message, cancel: false });
  }
}

async function removeScan(s) {
  if (s.state === "running" && !(await ask({ title: `Stop scanning ${s.path}?`, text: "What it has checked so far is kept, so scanning again is quicker.", ok: "Stop scan" }))) return;
  act("Couldn't remove it", refreshScans, `/api/scans/${s.id}`, { method: "DELETE" });
}

function toast(text, onclick) {
  const t = $("toast");
  ([...document.querySelectorAll("dialog[open]")].at(-1) ?? document.body).append(t); // an open dialog covers everything outside it
  t.textContent = text;
  t.hidden = false;
  t.onclick = () => { t.hidden = true; onclick?.(); };
  clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(() => { t.hidden = true; }, 6000);
}

let scansTurn = 0;
async function refreshScans() {
  const turn = ++scansTurn;
  let list;
  try {
    list = await (await pollApi("/api/scans")).json();
  } catch { return; } // server restarting; try again next tick
  if (turn !== scansTurn) return; // a newer refresh is on its way: this answer may lack a scan just added
  for (const s of list) {
    const was = state.scans.find((x) => x.id === s.id);
    if (was && was.state !== "done" && s.state === "done" && state.scanShown !== s.id) toast(`Savings ready for ${s.path}`, () => showScan(s.id));
  }
  state.scans = list;
  const active = list.filter((s) => s.state === "queued" || s.state === "running").length;
  const running = list.find((s) => s.state === "running");
  $("scans-toggle").hidden = !list.length && !$("scans").classList.contains("open");
  $("scans-count").textContent = !active ? "" : running?.of ? `${active} · ${Math.round((running.step / running.of) * 100)}%` : active;
  $("scans-count").hidden = !active;
  scanLabel();
  syncRows($("scan-rows"), list.length ? list.map((s) => [s]) : ["No scans. Use Find savings in the library."], (s) => el("li", { className: s.state },
    el("button", { type: "button", className: "name", textContent: s.path, title: `Show the results for ${s.path}`, onclick: () => showScan(s.id) }),
    s.state === "running" ? el("progress", { max: 1, value: s.of ? s.step / s.of : 0 }) : "",
    el("div", { className: "meta" },
      el("span", { textContent: s.state }),
      el("span", { textContent: scanText(s) }),
      el("button", { type: "button", textContent: s.state === "running" ? "Stop" : "Remove", onclick: () => removeScan(s) }))));
  if (state.scanShown) updateScanDialog();
}

function showScan(id) {
  state.scanShown = id;
  state.scanResult = null;
  $("scan-list").replaceChildren(); // until this scan's results load, nothing of the last one's can be queued
  $("scan-queue").disabled = true;
  $("scan-status").textContent = "Loading…";
  updateScanDialog();
  if (!$("scan").open) $("scan").showModal();
}

async function updateScanDialog() {
  const s = state.scans.find((x) => x.id === state.scanShown);
  if (!s) { $("scan").close(); return; } // removed, from the panel or another tab
  const done = s.state === "done";
  $("scan-title").textContent = `Biggest likely savings in ${s.path}`;
  $("scan-progress").hidden = s.state !== "running";
  $("scan-progress").value = s.of ? s.step / s.of : 0;
  $("scan-top").hidden = $("scan-queue").hidden = !done;
  $("scan-again").hidden = !done && s.state !== "failed";
  $("scan-close").textContent = done || s.state === "failed" ? "Close" : "Run in background";
  if (!done) {
    $("scan-view").hidden = true;
    $("scan-list").replaceChildren();
    $("scan-status").textContent = s.state === "failed" ? scanText(s)
      : `${scanText(s).replace(/…$/, "")}. You don't need to wait here: run it in the background and follow it in Scans.`;
    return;
  }
  if (state.scanResult?.id === s.id || state.scanLoading === s.id) return; // already shown: keep the list's scroll
  state.scanLoading = s.id;
  try {
    const r = await (await api(`/api/scans/${s.id}`)).json();
    if (state.scanShown !== s.id) return;
    state.scanResult = r;
    // a shows library has several videos per folder; a movies library about one, where Files says the same
    state.scanView = r.result.total >= 2 * r.result.groups.length ? "shows" : "files";
    renderScanList();
  } catch (e) {
    $("scan-status").textContent = `Couldn't load the results: ${e.message}`;
  } finally {
    state.scanLoading = null;
  }
}

function renderScanList() {
  const { path: folder, result: { files, groups, total, unreadable } } = state.scanResult;
  const shows = state.scanView === "shows";
  for (const b of $("scan-view").querySelectorAll("button")) b.setAttribute("aria-pressed", b.dataset.view === state.scanView);
  $("scan-view").hidden = !total;
  state.scanTargets = (shows ? groups : files).filter((x) => x.saving > 0);
  $("scan-queue").disabled = !state.scanTargets.length;
  $("scan-status").textContent = !total ? "No videos to encode here." :
    `${plural(total, "video")}${shows ? ` in ${plural(groups.length, "folder")}` : ""}${unreadable ? `, ${unreadable} unreadable` : ""}. A rough guess from bitrate and resolution: Auto quality measures each file before encoding and skips the ones that are already efficient.`;
  const saving = (x) => el("span", { className: "saving", textContent: x.saving ? `≈ −${fmtSize(x.saving)}` : "little to gain" });
  $("scan-list").replaceChildren(...(shows
    ? groups.slice(0, 200).map((g) => el("li", {},
      el("span", { className: "name", textContent: g.name, title: g.path }),
      el("small", { textContent: `${plural(g.count, "video")} · ${fmtSize(g.size)}` }),
      saving(g),
      el("button", { type: "button", textContent: "Queue", onclick: () => queue([g.path], `"${g.name}"`, !/\.(mkv|mp4|m4v|avi|mov|ts|m2ts|wmv|webm)$/i.test(g.path)) })))
    : files.map((f) => el("li", {},
      el("span", { className: "name", textContent: f.path.slice(folder.length).replace(/^\//, "") || f.path, title: f.path }),
      el("small", { textContent: `${codecName(f.codec)} · ${f.width}×${f.height} · ${fmtRate(f.bitrate)} · ${fmtSize(f.size)}` }),
      saving(f),
      el("button", { type: "button", textContent: "Queue", onclick: () => queue([f.path], `"${f.path.split("/").pop()}"`) })))));
}

$("scan-open").addEventListener("click", () => {
  if (!state.cwd) return;
  const s = state.scans.find((x) => x.path === state.cwd);
  s ? showScan(s.id) : addScan(state.cwd);
});
$("scan-again").addEventListener("click", () => {
  const s = state.scans.find((x) => x.id === state.scanShown);
  if (s) addScan(s.path);
});
$("scan-view").addEventListener("click", (e) => {
  const view = e.target.closest("button")?.dataset.view;
  if (!view || !state.scanResult) return;
  state.scanView = view;
  renderScanList();
});
$("scan-queue").addEventListener("click", () => {
  const top = state.scanTargets.slice(0, Math.max(1, $("scan-n").valueAsNumber || 20));
  const what = state.scanView === "shows" ? "folder" : "file";
  queue(top.map((x) => x.path), `the top ${top.length > 1 ? `${top.length} ${what}s` : what}`);
});
// A click on the backdrop closes a dialog. It (and the dialog's own padding) targets the dialog itself: close only outside its box
function closeOnBackdrop(d) {
  d.addEventListener("click", (e) => {
    const r = d.getBoundingClientRect();
    if (e.target === d && (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom)) d.close();
  });
}
closeOnBackdrop($("scan"));
closeOnBackdrop($("prefs")); // settings save as they change, so closing loses nothing
$("scan").addEventListener("close", () => {
  const s = state.scans.find((x) => x.id === state.scanShown);
  state.scanShown = null;
  if (s?.state === "running" || s?.state === "queued") toast("Still scanning. Follow it in Scans.", () => setDrawerOpen("scans", true));
});
$("scans-toggle").addEventListener("click", () => setDrawerOpen("scans", !$("scans").classList.contains("open")));
$("scans-close").addEventListener("click", () => { setDrawerOpen("scans", false); $("scans-toggle").focus(); });
$("watched-toggle").addEventListener("click", () => setDrawerOpen("watched", !$("watched").classList.contains("open")));
$("watched-close").addEventListener("click", () => { setDrawerOpen("watched", false); $("watched-toggle").focus(); });
$("scans-clear").addEventListener("click", async () => {
  const which = await ask({
    title: "Clear scans?",
    text: "Done removes finished and failed scans; Queued removes the ones waiting to start; All but running keeps only the scan in progress.",
    ok: "Clear done", choices: [["queued", "Queued"], ["all", "All but running"]],
  });
  if (!which) return;
  act("Couldn't clear", refreshScans, `/api/scans?which=${which === "ok" ? "done" : which}`, { method: "DELETE" });
});

// ---------- preview ----------

async function openFile(path, button) {
  state.file = path;
  state.info = null;
  state.t = null;
  $("entries").querySelector("[aria-current]")?.removeAttribute("aria-current");
  button?.setAttribute("aria-current", "true");
  document.querySelector('button[data-pane="preview"]').disabled = false;
  showPane("preview");
  document.querySelector("main").scrollTop = 0;
  stopMotion();
  $("trim-start").value = $("trim-end").value = ""; // times in the last video mean nothing in this one
  trimParams();
  $("empty").hidden = true;
  $("preview").hidden = false;
  $("preview").classList.add("reading");
  $("queue-file-wrap").hidden = true;
  $("fileinfo").textContent = "Reading file…";
  $("file-meta").textContent = "";
  $("recommend").hidden = true;
  for (const img of imgs()) {
    delete img.dataset.want;
    URL.revokeObjectURL(img.src);
    img.removeAttribute("src");
  }
  let info;
  try {
    info = await (await api(`/api/probe?${qs({ path, ...cropParam() })}`)).json();
  } catch (e) {
    if (state.file !== path) return;
    $("fileinfo").textContent = `Can't read this file: ${e.message}`;
    return;
  }
  if (state.file !== path) return;
  state.info = info;
  $("preview").classList.remove("reading");
  $("queue-file-wrap").hidden = isOutput(path) || !$("encoder").value;
  $("queue-file").lastChild.textContent = isUpload(path) ? " Back to quick convert" : " Add to queue";
  showGoals();
  state.view = { z: null, x: 0, y: 0 };
  for (const f of document.querySelectorAll(".frame")) {
    f.style.aspectRatio = `${info.width} / ${info.height}`;
    f.classList.toggle("upright", info.height > info.width);
  }
  for (const o of $("max-height").options) o.disabled = o.value !== "" && Number(o.value) >= Math.min(info.width, info.height);
  $("content").value = "auto";
  $("hdr-choice").value = "keep"; // asked again for each HDR video
  showHdrMode();
  $("content").options[0].textContent = `Auto (${$("content").options[info.anime ? 1 : 2].textContent})`; // same words as the options
  const name = shownName(path).split("/").pop();
  $("fileinfo").textContent = name;
  $("fileinfo").title = name;
  $("full-name").textContent = shownName(path);
  $("file-meta").textContent = [codecName(info.video_codec), `${info.width} × ${info.height}`,
    info.hdr && "HDR", info.fps && `${info.fps} fps`, fmtTime(info.duration)].filter(Boolean).join("  ·  ");
  pendingResults();
  $("results").hidden = !$("encoder").value;
  layoutControls();
  showDetails(info);
  autoPick(); // before the others: they wait while it measures
  showRecommendation();
  $("shots").replaceChildren(...info.times.map((t) => el("li", {},
    el("button", { onclick: () => selectShot(t), dataset: { t } },
      el("img", { loading: "lazy", alt: "", src: `/api/still/original?${qs({ path, t, thumb: true })}` }),
      el("span", { textContent: fmtTime(t) })))));
  selectShot(info.times[0]);
  if ($("encoder").value) { pollEstimate(); pollScore(); }
}

function showDetails(info) {
  // the track's own name ("English SDH", "Commentary"), unless it only repeats its language or codec
  const langName = (code) => { try { return new Intl.DisplayNames(["en"], { type: "language" }).of(code); } catch { return code; } };
  const named = (t, codec) => {
    const name = (t.title || "").trim();
    return name && ![t.lang, t.lang && langName(t.lang), codec].some((x) => x && x.toLowerCase() === name.toLowerCase()) ? name : "";
  };
  const group = (label, tracks, describe) => {
    const count = el("small", { textContent: tracks.length ? plural(tracks.length, "track") : "None" });
    if (!tracks.length) return el("p", { className: "detail-track-summary" }, label, count);
    const summary = el("summary", { className: "detail-track-summary" }, label, count, icon("next"));
    const list = el("ul", {}, ...tracks.map((t) => {
      const lang = t.lang && t.lang !== "und" ? t.lang : "no language tag";
      const codec = codecName(t.codec, t.profile);
      const description = [named(t, codec), codec, ...describe(t)].filter(Boolean).join(" · ");
      return el("li", { dataset: { stream: t.index } },
        el("span", {}, el("strong", { textContent: lang }), ` · ${description}`),
        el("small", { textContent: "Dropped", hidden: true }));
    }));
    const section = el("details", {}, summary, list);
    section.setAttribute("name", "file-detail-tracks");
    section.addEventListener("toggle", () => {
      if (section.open) summary.scrollIntoView({ block: "nearest" });
    });
    return section;
  };
  $("details-file").textContent = `${fmtSize(info.size)} · ${fmtTime(info.duration)} · ${fmtRate(info.bitrate)} overall`;
  $("details-video").textContent = [codecName(info.video_codec), info.ten_bit ? "10-bit" : "8-bit", info.hdr && "HDR",
    `${info.width}×${info.height}`, info.fps && `${info.fps} fps`, fmtRate(info.video_bitrate)].filter(Boolean).join(" · ");
  $("details-estimate-label").hidden = $("details-estimate").hidden = true;
  $("details-tracks").replaceChildren(
    group("Audio", info.audio, (a) => [CHANNELS[a.channels] || `${a.channels} ch`, a.bitrate && fmtRate(a.bitrate)]),
    group("Subtitles", info.subs, (s) => [s.forced && "forced"]),
  );
}

// Update the estimate in place so polling preserves the open track list and scroll position.
function updateDetailsEstimate(est, partial) {
  const kept = est.kept == null ? null : new Set(est.kept);
  for (const group of $("details-tracks").querySelectorAll("details")) {
    const rows = group.querySelectorAll("li");
    let droppedCount = 0;
    for (const row of rows) {
      const dropped = kept !== null && !kept.has(Number(row.dataset.stream));
      row.classList.toggle("dropped", dropped);
      row.lastElementChild.hidden = !dropped;
      if (dropped) droppedCount++;
    }
    group.querySelector("summary small").textContent = kept === null ? plural(rows.length, "track")
      : droppedCount ? `${rows.length - droppedCount} kept · ${droppedCount} dropped` : `${rows.length} kept`;
  }
  const audio = !state.info.audio.length ? "none" : est.audio == null ? "unknown" : fmtSize(est.audio);
  $("details-estimate").textContent = `Video ${fmtSize(est.video)} · Audio ${audio}${partial}`;
  $("details-estimate-label").hidden = $("details-estimate").hidden = est.total == null;
}

// For speed (GPU, the default) or For quality (CPU: same Target VMAF, smaller file, much slower); remembered per browser
function showRecommendation() {
  const r = state.info.recommended;
  const same = r.speed?.encoder === r.quality?.encoder; // no CPU encoder here: both pick the same, so no choice to show
  const goal = same || store.recGoal !== "quality" ? "speed" : "quality";
  $("rec-goal").hidden = same;
  for (const b of $("rec-goal").querySelectorAll("button")) b.setAttribute("aria-pressed", b.dataset.goal === goal);
  showRecommended(r[goal]);
}
$("rec-goal").addEventListener("click", (e) => {
  if (!e.target.dataset?.goal || !state.info) return;
  store.recGoal = e.target.dataset.goal;
  showRecommendation();
});

function showRecommended(r) {
  clearTimeout(state.tuneTimer);
  state.recommendation = r;
  $("recommend").hidden = !r;
  if (!r) return;
  const e = state.encoders[r.encoder];
  const rec = { ...r };
  const summary = () => {
    $("rec-summary").textContent = `${e.codec} on the ${e.kind === "cpu" ? "CPU" : "GPU"}, quality ${rec.quality}${rec.preset ? `, preset ${rec.preset}` : ""}${rec.anime ? ", animation" : ""}, source resolution, ${rec.audio === "copy" ? "audio copied" : `audio to ${rec.audio === "opus" ? "Opus" : "AAC"} ${rec.kbps} kbps`}`;
  };
  summary();
  $("rec-why").replaceChildren(...r.why.map((w) => el("li", { textContent: w })));
  $("rec-apply").onclick = () => {
    $("encoder").value = rec.encoder;
    onEncoderChange();
    $("quality").value = rec.quality;
    if (rec.preset) $("preset").value = rec.preset;
    $("max-height").value = rec.max_height || "";
    $("content").value = "auto"; // the recommendation used the detected content
    $("audio").value = rec.audio;
    if (rec.kbps) $("kbps").value = rec.kbps;
    onSettingsChange();
  };
  const status = (message) => $("rec-note").replaceChildren(message);
  $("rec-status").replaceChildren();
  const file = state.file;
  const poll = async () => {
    if (state.autoBusy) { // the server measures one setting per encoder at a time: asking now would cancel Auto's search
      status("Waiting for Auto quality to finish measuring…");
      state.tuneTimer = setTimeout(poll, 2000);
      return;
    }
    let t;
    try {
      t = await (await api(`/api/tune?${qs({ path: file, encoder: r.encoder, target: vmafTarget(), ...ruleParams(), anime: r.anime, ...cropParam(), ...tonemapParam() })}`)).json();
    } catch (err) {
      if (r !== state.recommendation || file !== state.file) return;
      return status(`Couldn't measure this file (${err.message}); showing the usual quality.`);
    }
    if (r !== state.recommendation || file !== state.file || t.target !== vmafTarget() || !sameRule(t)) return;
    if (t.error) return status(el("span", { className: "bad", textContent: `Measuring failed (${t.error}); showing the usual quality.` }));
    if (!t.result) {
      status(`Measuring ${state.clips} clips${e.kind === "cpu" ? " on CPU" : ""} · step ${t.step || 1}…`);
      state.tuneTimer = setTimeout(poll, 2000);
      return;
    }
    const res = t.result;
    if (res.quality == null) return status(`No setting reached VMAF ${res.target} on this file; showing the usual quality.`);
    rec.quality = res.quality;
    summary();
    const pct = Math.round((1 - t.estimate.total / t.estimate.source) * 100);
    status(pct < 10 ? el("span", { className: "bad", textContent: "Less than 10% savings. This file is already efficient." }) : "");
    $("rec-status").replaceChildren(
      `Measured on this file: VMAF ${res.vmaf.toFixed(1)} average, ${res.worst.toFixed(1)} on the worst clip (target ${t.target}${t.floor == null ? ", average only" : t.floor >= t.target ? " on every clip" : `, no clip under ${t.floor}`}) → ≈ ${fmtSize(t.estimate.total)} `,
      el("span", { className: pct >= 10 ? "good" : "bad", textContent: `(${pct >= 0 ? "−" : "+"}${Math.abs(pct)}%)` }),
    );
  };
  status(`Measuring quality on ${state.clips} clips from this file…`);
  poll();
}

async function loadImg(img, url) {
  const status = img.nextElementSibling.nextElementSibling; // after the img's clip
  const busy = img.classList.contains("loading");
  img.dataset.want = url;
  img.classList.add("loading");
  status.textContent = "Rendering…";
  if (busy) { // stepping through frames: render only the one stopped on, not each one passed
    await new Promise((r) => setTimeout(r, 300));
    if (img.dataset.want !== url) return;
  }
  try {
    const blob = await (await api(url)).blob();
    if (img.dataset.want !== url) return;
    URL.revokeObjectURL(img.src);
    img.src = URL.createObjectURL(blob);
    await img.decode().catch(() => {});
    if (img.dataset.want !== url) return;
    applyView();
    status.textContent = "";
  } catch (e) {
    if (img.dataset.want === url) status.textContent = `Failed: ${e.message}`;
  } finally {
    if (img.dataset.want === url) img.classList.remove("loading");
  }
}

function selectShot(t) {
  state.t = t;
  const index = state.info.times.indexOf(t);
  $("previous").disabled = index === 0;
  $("next").disabled = index === state.info.times.length - 1;
  $("frame-count").textContent = `${index + 1} / ${state.info.times.length}`;
  for (const b of $("shots").querySelectorAll("button")) {
    const active = Number(b.dataset.t) === t;
    b.setAttribute("aria-pressed", active);
    if (active) {
      const strip = $("shots");
      const x = b.getBoundingClientRect().left - strip.getBoundingClientRect().left;
      if (x < 0 || x + b.offsetWidth > strip.clientWidth) strip.scrollLeft += x - (strip.clientWidth - b.offsetWidth) / 2;
    }
  }
  $("split").value = 50; // a new shot starts with the slider centred
  $("panels").style.setProperty("--split", "50%");
  loadImg($("orig"), `/api/still/original?${qs({ path: state.file, t, ...stillHdr(), ...tonemapParam() })}`);
  showEncoded();
}
function stepShot(step) {
  const times = state.info.times;
  selectShot(times[times.indexOf(state.t) + step]);
}
$("previous").onclick = () => stepShot(-1);
$("next").onclick = () => stepShot(1);
$("queue-file").onclick = () => isUpload(state.file) ? $("quick").showModal() : queue([state.file], `"${state.file.split("/").pop()}"`);
$("details-open").onclick = () => {
  $("file-details").showModal();
  $("file-details-body").scrollTop = 0;
};
$("help-open").onclick = () => $("help").showModal();

function showEncoded() {
  const s = settings();
  const e = state.encoders[s.encoder];
  if (!e) {
    $("enc").nextElementSibling.nextElementSibling.textContent = "No working encoders found";
    return;
  }
  const status = $("enc").nextElementSibling.nextElementSibling;
  if (unmeasured()) {
    $("enc-label").textContent = copying() && fitMb() == null ? "the same picture, copied" : `under ${fitMb()} MB`;
    $("warning").hidden = true;
    if (copying() && fitMb() == null) return loadImg($("enc"), $("orig").dataset.want);
    delete $("enc").dataset.want;
    $("enc").removeAttribute("src");
    $("enc").classList.remove("loading");
    status.textContent = "Worked out when it encodes: quality follows from the size limit";
    return;
  }
  $("enc-label").textContent = `${e.codec} q${s.quality}${e.presets.length ? " · " + s.preset : ""}${s.max_height ? ` · ${s.max_height}p` : ""}${s.anime ? " · animation" : ""}${!s.crop ? "" : state.info.crop ? ` · cropped to ${state.info.crop[0]}×${state.info.crop[1]}` : " · no black bars"}`;
  const eight = state.info.ten_bit && !e.ten_bit && !s.tonemap;
  const warn = [
    eight && (state.info.hdr ? `This source is HDR; ${s.encoder} only does 8-bit, so HDR can't be kept and the encode will fail its check. Choose HEVC or AV1${has("tonemap") ? ", or tonemap it to SDR" : ""}.`
      : `This source is 10-bit; ${s.encoder} only does 8-bit, so banding may appear. Prefer HEVC or AV1.`),
    s.tonemap && state.tonemap && tonemapWarn(state.info),
    state.info.hdr && !hdrScreen() && "This screen or browser can't show HDR, so both previews are tonemapped to SDR automatically and may not match what an HDR TV shows.",
  ].filter(Boolean).join(" ");
  $("warning").hidden = !warn;
  $("warning").textContent = warn;
  const { audio, kbps, ...video } = s;
  loadImg($("enc"), `/api/still/encoded?${qs({ path: state.file, t: state.t, ...video, ...stillHdr() })}`);
  if (state.motion) playMotion(); // the same moment again, with the new settings or at the new frame
}

// ---------- moving preview ----------
// Both sides as short clips over the stills. The original leads and the encode is nudged to stay on the same frame.

const clips = () => [$("orig-clip"), $("enc-clip")];
let motionTurn = 0;

async function playMotion() {
  const turn = ++motionTurn;
  state.motion = true;
  $("motion").setAttribute("aria-pressed", "true");
  $("motion").lastElementChild.textContent = "Stop";
  const { audio, kbps, langs, container, start, end, ...video } = settings();
  const at = { path: state.file, t: state.t };
  const urls = [`/api/clip/original?${qs({ ...at, ...tonemapParam() })}`, `/api/clip/encoded?${qs({ ...at, ...video })}`];
  hideClips();
  const statuses = clips().map((c) => c.nextElementSibling);
  for (const s of statuses) s.textContent = "Making the clip…";
  try {
    const blobs = await Promise.all(urls.map(async (u) => (await api(u)).blob()));
    if (turn !== motionTurn) return;
    await Promise.all(clips().map((c, i) => new Promise((ok, no) => {
      c.oncanplaythrough = ok;
      c.onerror = () => no(new Error("this browser can't play the preview clip"));
      c.src = URL.createObjectURL(blobs[i]);
      c.load();
    })));
    if (turn !== motionTurn) return;
    for (const s of statuses) s.textContent = "";
    for (const c of clips()) c.hidden = false;
    applyView();
    const [lead, follow] = clips();
    const restart = () => { for (const c of clips()) { c.pause(); c.currentTime = 0; } follow.playbackRate = 1; return Promise.all(clips().map((c) => c.play())); };
    lead.onended = follow.onended = restart;
    await restart();
    const keep = () => {
      if (turn !== motionTurn) return;
      const off = lead.currentTime - follow.currentTime;
      if (Math.abs(off) > 0.25) follow.currentTime = lead.currentTime;
      else follow.playbackRate = Math.abs(off) < 0.01 ? 1 : 1 + Math.max(-0.2, Math.min(0.2, off * 3));
      requestAnimationFrame(keep);
    };
    keep();
  } catch (e) {
    if (turn !== motionTurn) return;
    stopMotion();
    toast(`Couldn't play the comparison: ${e.message}`);
  }
}
function hideClips() {
  for (const c of clips()) {
    c.onended = c.onerror = c.oncanplaythrough = null;
    c.pause();
    c.hidden = true;
    if (c.src) URL.revokeObjectURL(c.src);
    c.removeAttribute("src");
  }
}
function stopMotion() {
  motionTurn++;
  if (!state.motion) return;
  state.motion = false;
  hideClips();
  for (const [i, c] of clips().entries()) if (!imgs()[i].classList.contains("loading")) c.nextElementSibling.textContent = "";
  $("motion").setAttribute("aria-pressed", "false");
  $("motion").lastElementChild.textContent = "Play";
}
$("motion").onclick = () => (state.motion ? stopMotion() : playMotion());

function metric(label, value, note, className = "") {
  return el("div", { className: "metric" }, el("small", { textContent: label }),
    el("strong", { textContent: value, className }), el("small", { textContent: note }));
}

function pendingResults() {
  $("estimate").replaceChildren(metric("Estimated size", "Estimating…", `Source ${fmtSize(state.info.size)}`),
    metric("Savings", "—", "Awaiting estimate"));
  $("score").replaceChildren(metric("Avg. VMAF", "Measuring…", `Target ${vmafTarget()}`));
  if (fitMb() != null) $("estimate").replaceChildren(metric("Size", `Under ${fitMb()} MB`, `Source ${fmtSize(state.info.size)}`),
    metric("How", "Two passes", "H.264 on the CPU"));
  if (unmeasured()) $("score").replaceChildren(metric("Quality", copying() && fitMb() == null ? "Unchanged" : "What fits",
    copying() && fitMb() == null ? "The video is copied" : "Trim it or allow more MB for a better picture"));
}

async function pollEstimate() {
  clearTimeout(state.estTimer);
  if (!state.file || !state.info || !$("encoder").value || state.autoBusy || fitMb() != null) return;
  const file = state.file, info = state.info, key = qs(settings());
  let est;
  try {
    est = await (await api(`/api/estimate?${qs({ path: file, ...settings() })}`)).json();
  } catch (e) {
    if (file === state.file && info === state.info && key === qs(settings())) $("estimate").replaceChildren(
      el("span", { className: "bad", textContent: `Estimate failed: ${e.message}` }));
    return;
  }
  if (file !== state.file || info !== state.info || key !== qs(settings())) return;
  const pct = est.total ? Math.round((1 - est.total / est.source) * 100) : null;
  const size = est.total == null ? "Estimating…" : `≈ ${fmtSize(est.total)}`;
  const savings = pct == null ? "—" : pct === 0 ? "< 1%" : `${Math.abs(pct)}% ${pct > 0 ? "smaller" : "larger"}`;
  const smaller = est.total <= est.source;
  const delta = pct == null ? "Awaiting estimate" : `${fmtSize(Math.abs(est.source - est.total))} ${smaller ? "saved" : "extra"}`;
  const partial = est.done < est.of ? ` · ${est.done}/${est.of} samples` : "";
  $("estimate").replaceChildren(
    metric("Estimated size", size, `${est.low != null && !partial ? `Likely ${fmtRange(est.low, est.high)} · ` : ""}Source ${fmtSize(est.source)}${partial}`),
    metric("Savings", savings, delta, pct == null ? "" : smaller ? "good" : "bad"),
    est.total != null && est.audio == null && state.info.audio.length ? el("span", { className: "bad", textContent: "Audio size is unknown and excluded from the estimate." }) : "",
    est.error ? el("span", { className: "bad", textContent: est.error }) : "",
    est.losses?.length ? el("div", { className: "bad", textContent: `MP4 can't hold this video's ${est.losses.join(", ")}.${$("delete-original").checked ? " So its original is kept, even with Delete original on." : " MKV can."}` }) : "",
    est.padded ? el("div", { className: "bad", textContent: `This GPU's AV1 encoder outputs ${est.padded[0]}×${est.padded[1]} with black rows under the picture. HEVC keeps the exact size.` }) : "",
  );
  updateDetailsEstimate(est, partial);
  if (est.done < est.of && !est.error) state.estTimer = setTimeout(pollEstimate, 1000);
}

// VMAF of the current video settings, so different settings can be compared
async function pollScore() {
  clearTimeout(state.scoreTimer);
  if (!state.file || !state.info || !$("encoder").value || state.autoBusy || unmeasured()) return;
  const videoOnly = () => { const { audio, kbps, ...v } = settings(); return v; };
  const file = state.file, key = qs(videoOnly()), target = vmafTarget(), rule = qs(ruleParams());
  const current = () => file === state.file && key === qs(videoOnly()) && target === vmafTarget() && rule === qs(ruleParams());
  let t;
  try {
    t = await (await api(`/api/score?${qs({ path: file, ...videoOnly(), target, ...ruleParams() })}`)).json();
  } catch (e) {
    if (current())
      $("score").textContent = `Quality score failed: ${e.message}`;
    return;
  }
  if (!current()) return;
  if (t.error) return $("score").replaceChildren(el("span", { className: "bad", textContent: `Quality score failed: ${t.error}` }));
  if (!t.result) {
    $("score").replaceChildren(metric("Avg. VMAF", "Measuring…", `Clip ${t.step || 1} of ${state.clips}`));
    state.scoreTimer = setTimeout(pollScore, 1500);
    return;
  }
  const r = t.result, ok = t.passes;
  const score = metric("Avg. VMAF", r.vmaf.toFixed(1), `Lowest clip ${r.worst.toFixed(1)}`);
  score.querySelector("strong").append(el("span", { className: ok ? "good" : "bad",
    textContent: `${ok ? "Meets" : "Below"} ${t.target} target${ruleNote(t.rule, t.gap) ? ` (${ruleNote(t.rule, t.gap)})` : ""}` }));
  $("score").replaceChildren(score);
}

// Auto quality: the slider follows what a queued job would pick for the open file, so the preview,
// size estimate and VMAF line all show what the queue will actually do.
const autoParams = () => {
  const { encoder, preset, max_height, anime } = settings();
  return { path: state.file, encoder, preset, anime, target: vmafTarget(), ...ruleParams(), ...tonemapParam(), ...(max_height ? { max_height } : {}), ...cropParam(), ...trimParams() };
};
// While it measures (state.autoBusy) the size and VMAF wait: at the slider's old quality they'd only slow it down.
function autoDone(status) {
  state.autoBusy = false;
  $("auto-status").textContent = status;
  if (state.info) onSettingsChange(); // measures the size and VMAF now
}
let autoTurn = 0;
async function autoPick() {
  const turn = ++autoTurn;
  clearTimeout(state.autoTimer);
  const on = $("auto-quality").checked;
  $("quality").disabled = on;
  if (!on || unmeasured() || !state.file || !state.info || !$("encoder").value) return state.autoBusy ? autoDone("") : ($("auto-status").textContent = "");
  state.autoBusy = true;
  const key = qs(autoParams());
  let t, error;
  try {
    t = await (await api(`/api/tune?${key}`)).json();
  } catch (e) {
    error = e;
  }
  if (turn !== autoTurn) return; // a newer call has taken over
  if (!state.info || key !== qs(autoParams())) return autoPick(); // settings changed meanwhile
  if (error) return autoDone(`couldn't measure: ${error.message}`);
  if (t.error) return autoDone(`measuring failed: ${t.error}`);
  if (!t.result) {
    $("auto-status").textContent = `measuring… step ${t.step || 1}`;
    state.autoTimer = setTimeout(autoPick, 2000);
    return;
  }
  if (t.result.quality == null) return autoDone(`nothing reaches VMAF ${t.target}`);
  $("quality").value = t.result.quality;
  autoDone(`q${t.result.quality} for this file`);
}

// ---------- queue ----------

// The app's own dialog, in place of alert/confirm. Resolves "ok", or the value of one of the optional
// choices ([value, label] pairs); Esc or Cancel resolve "" (falsy). One at a time: a late error message must not
// take over an open question, whose OK would then answer both.
let asking = Promise.resolve();
const ask = (question) => (asking = asking.then(() => showAsk(question)));
function showAsk({ title, text = "", rows = [], warn = "", ok = "OK", choices = [], cancel = true }) {
  const d = $("confirm");
  $("confirm-title").textContent = title;
  $("confirm-text").textContent = text;
  $("confirm-text").hidden = !text;
  $("confirm-rows").replaceChildren(...rows.flatMap(([k, v]) => [el("dt", { textContent: k }), el("dd", {}, ...[v].flat())]));
  $("confirm-rows").hidden = !rows.length;
  $("confirm-warn").textContent = warn;
  $("confirm-warn").hidden = !warn;
  $("confirm-ok").textContent = ok;
  $("confirm-choices").replaceChildren(...choices.map(([value, label]) => el("button", { value, textContent: label })));
  $("confirm-cancel").hidden = !cancel;
  d.returnValue = "";
  d.showModal();
  return new Promise((done) => d.addEventListener("close", () => done(d.returnValue === "cancel" ? "" : d.returnValue), { once: true }));
}

async function queue(paths, label, folder = false) {
  if (!$("encoder").value) return;
  const s = settings();
  delete s.tonemap; // the open video's choice: tm below decides for what's queued
  const fit = fitMb();
  const auto = $("auto-quality").checked && !unmeasured(), rp = ruleParams();
  const output = $("output").value.trim();
  if (folder || paths[0] !== state.file) { delete s.start; delete s.end; } // the trim is for the open video
  const part = s.start != null || s.end != null;
  if (part && document.querySelector("#trim-row :invalid")) return ask({ title: "Check the trim times", text: "Write them like 1:30 or 0:01:30.5.", cancel: false });
  const del = $("delete-original").checked && !part && fit == null; // those leave out part of the original
  const delBad = $("delete-bad-output").checked;
  const thorough = $("thorough-check").checked;
  // the open video's own answer, or asked now for a folder or a video not opened (its HDR is known only when it runs)
  const openHdr = paths.length === 1 && paths[0] === state.file && !folder ? state.info : null;
  let tm = hdrMode() === "sdr";
  if (openHdr && hdrMode() !== "sdr") tm = tonemapOn(); // the open video's own choice, in Keep or Ask mode
  else if (hdrMode() === "ask") {
    const a = await ask({ title: "HDR videos", ok: "Keep HDR", choices: [["sdr", "Tonemap to SDR"]],
      text: `If any of ${label} is HDR, keep it HDR or tonemap it to SDR? ${tonemapWarn()}${del ? ` ${LOST_HDR}` : ""}` });
    if (!a) return;
    tm = a === "sdr";
  }
  const showHdr = has("tonemap") && (!openHdr || openHdr.hdr);
  const trash = del && has("trash") && $("trash-original").checked;
  const rename = del && !output && has("rename") && $("rename-output").checked;
  const enc = state.encoders[s.encoder];
  const cpu = enc.kind === "cpu" || fit != null;
  const watchable = folder && has("watch");
  const choice = await ask({ title: `Queue ${label}?`, ok: "Queue", rows: [
    ["Runs on", fit != null ? "CPU: H.264 (libx264), two passes" : enc.kind === "copy" ? "Nothing to encode: the video is copied" : [el("strong", { textContent: cpu ? "CPU" : "GPU" }), `: ${enc.codec} (${s.encoder})${s.preset ? `, preset ${s.preset}` : ""}`]],
    ["Quality", fit != null ? `Whatever fits in ${fit} MB per file` : copying() ? "Unchanged" : auto ? `Auto: smallest file that reaches VMAF ${vmafTarget()}${ruleNote(rp.rule, rp.gap) ? ` (${ruleNote(rp.rule, rp.gap)})` : ""}` : `q${s.quality}`],
    ["Skips", unmeasured() ? "Files already converted" : auto ? "Files that would shrink by less than 10%" : "Files that would come out bigger"],
    ...(part ? [["Part kept", `${fmtTime(s.start ?? 0)} to ${s.end != null ? fmtTime(s.end) : "the end"}`]] : []),
    ...(has("mp4") ? [["Format", s.container.toUpperCase()]] : []),
    ["Resolution", s.max_height ? `${s.max_height}p max` : "Same as source"],
    ...(showHdr ? [["HDR", tm ? (openHdr ? "Tonemapped to SDR" : "HDR videos tonemapped to SDR") : "Kept"]] : []),
    ...(has("crop") ? [["Black bars", s.crop ? "Cropped, measured per file" : "Kept"]] : []),
    ["Content", { auto: "Detected per file", anime: "Animation", live: "Live action" }[$("content").value]],
    ["Audio", fit != null ? "One track, AAC stereo" : s.audio === "copy" ? (s.container === "mp4" ? "Copied; kinds MP4 can't hold become AAC" : "Copied unchanged") : `${s.audio === "opus" ? "Opus" : "AAC"}, ${s.kbps} kbps per track`],
    ["Tracks", s.langs ? `${s.langs}, plus untagged tracks, forced subtitles and any file's only audio or subtitle language` : "All audio and subtitles"],
    ["Saved to", output ? `${output}/…` : "Next to the original"],
  ], warn: [cpu && "CPU encoding is much slower: a film can take hours.",
    auto && ruleInfo(rp.rule, rp.gap).warn,
    tm && showHdr && tonemapWarn(openHdr),
    tm && showHdr && del && LOST_HDR,
    thorough && `Thorough integrity check: ${thoroughWarn(openHdr).replace(/^Adds/, "adds")}`,
    del && `Originals are ${trash ? `moved to a trash folder for ${$("trash-days").textContent} days` : "deleted"} after each successful encode, and their hardlinks and symlinks elsewhere are pointed at the encoded file.`,
    rename && `Each encode takes its original's name (as .${s.container ?? "mkv"}).`,
    s.container === "mp4" && del && "MP4 can't hold picture subtitles, subtitle styling, fonts or cover art. An original that has any is kept.",
    $("delete-original").checked && !del && "The original is kept: this is only part of it, or a size-limited copy.",
    delBad && "Encoded files that fail the integrity check are deleted."]
    .filter(Boolean).join("\n"),
    // an older server ignores watch_only and would queue the whole folder: offered only when it says it has it
    text: watchable ? `Queue + watch also queues videos that appear in this folder later, with these same settings and file handling.${has("watch_only") ? " Watch only leaves the videos here now alone and queues just the new ones." : ""} It checks every ${plural(state.watchMinutes, "minute")}; stop it under Watched.` : "",
    choices: watchable && fit == null ? [...(has("watch_only") ? [["watch_only", "Watch only"]] : []), ["watch", "Queue + watch"]] : [] });
  if (!choice) return;
  const watch = choice === "watch" || choice === "watch_only";
  try {
    const r = await (await api(watch ? "/api/watches" : "/api/jobs", post({ paths, ...s, quality: auto ? null : Number(s.quality), kbps: Number(s.kbps),
        max_height: s.max_height ? Number(s.max_height) : null, auto_target: auto ? vmafTarget() : null, vmaf_rule: rp.rule, vmaf_gap: rp.gap ?? null,
        anime: $("content").value === "auto" ? null : $("content").value === "anime", // null: detected per file
        output: output || null, delete_original: del, delete_bad_output: delBad, thorough_check: thorough, trash, rename,
        tonemap: tm, ...(fit != null && { fit_mb: fit }), delete_bigger: !has("delete_bigger") || $("delete-bigger").checked,
        ...(choice === "watch_only" && { watch_only: true }) }))).json();
    const bad = r.bad_names ?? []; // an older backend sends none
    if (bad.length) await ask({ title: `Skipped ${plural(bad.length, "file")}`, cancel: false,
      text: `${bad.length > 1 ? "These names aren't" : "This name isn't"} UTF-8, so the queue can't take ${bad.length > 1 ? "them" : "it"}. Rename ${bad.length > 1 ? "them" : "it"}, then queue again: ${bad.slice(0, 10).join(", ")}${bad.length > 10 ? ", …" : ""}` });
    const encoded = r.already_encoded ? `${plural(r.already_encoded, "file")} already encoded` : "";
    if (watch) { toast(`Watching ${label} for new videos${r.added.length ? `; queued ${plural(r.added.length, "file")}` : ""}`); refreshWatches(); }
    if (watch && r.added.length) setQueueOpen(true);
    else if (watch) { /* nothing to queue yet is normal for a watch */ }
    else if (!r.added.length) ask({ title: "Nothing new to queue", text: encoded ? `All of them are already encoded or in the queue (${encoded}).` : "No videos here, or they're already in the queue.", cancel: false });
    else {
      setQueueOpen(true);
      if (encoded) toast(`Queued ${plural(r.added.length, "file")}; ${encoded}`);
    }
  } catch (e) {
    ask({ title: "Couldn't queue", text: e.message, cancel: false });
  }
  refreshJobs();
}

function retry(id) {
  act("Couldn't retry", refreshJobs, `/api/jobs/${id}/retry`, { method: "POST" });
}

function moveToTop(id) {
  act("Couldn't move it", refreshJobs, `/api/jobs/${id}/top`, { method: "POST" });
}

function removeJob(id) {
  act("Couldn't remove it", refreshJobs, `/api/jobs/${id}`, { method: "DELETE" });
}

// Hold/Release a waiting job, Pause/Resume a running encode
function toggleJob(id, what, on) {
  act("Couldn't change it", refreshJobs, `/api/jobs/${id}/${what}`, post({ on }));
}

async function restore(id) {
  if (!(await ask({ title: "Restore the original?", text: "The original goes back to its place from the trash. The encode stays, under its -encoded name.", ok: "Restore" }))) return;
  act("Couldn't restore", refreshJobs, `/api/jobs/${id}/restore`, { method: "POST" });
}

// The Queue panel's Show dropdown, filtered on the server (JOB_FILTERS); Copy takes the same jobs
const QUEUE_EMPTY = {
  all: "Nothing queued", running: "Nothing running", queued: "Nothing waiting to start", done: "No finished jobs",
  skipped: "No skipped jobs", failed: "No failed jobs", held: "No held or paused jobs",
};

const QUEUE_ROWS = 200; // fetching and drawing 11k rows every 2 s freezes the page; the rest are in line behind these
// Changing an open dropdown's options makes the browser rebuild its menu, which loses a click on it
const dropdownOpen = (s) => (CSS.supports("selector(:open)") ? s.matches(":open") : s === document.activeElement);
let jobsTurn = 0;
async function refreshJobs() {
  const turn = ++jobsTurn;
  const open = $("queue").classList.contains("open"); // the list can be thousands long: fetch and draw it only when shown
  const show = $("queue-filter").value;
  const search = $("queue-search").value.trim();
  try {
    const [r, listed, summed] = await Promise.all(["/api/queue",
      ...(open ? [`/api/jobs?show=${show}&q=${encodeURIComponent(search)}&limit=${QUEUE_ROWS}`, "/api/totals"] : [])].map(pollApi));
    const q = await r.json(), jobs = await listed?.json(), totals = await summed?.json(); // totals are all-time: dismissed jobs still count
    if (turn !== jobsTurn) return; // a newer refresh is on its way, maybe for another filter
    state.paused = q.paused;
    state.parallel = q.parallel || 1;
    if (document.activeElement !== $("parallel")) $("parallel").value = state.parallel;
    $("gpu-decode").checked = q.gpu_decode !== false;
    $("deinterlace").checked = q.deinterlace === true;
    if (document.activeElement !== $("audio-retry")) $("audio-retry").value = q.audio_retry || "off";
    $("queue-pause").textContent = q.paused ? "Resume all" : "Pause all";
    const hold = q.paused && q.reason ? `Paused because ${q.reason}\nRebuild or restart the container, then click Resume all.`
      : q.paused ? "Paused: no new jobs start until you click Resume all. A running job finishes." + (has("quick") ? " Quick converts still run." : "")
      : !q.in_window ? `Waiting for encode hours (${q.hours.replace(/\d+/g, (h) => `${h.padStart(2, "0")}:00`)})` : "";
    const left = q.left == null ? "" : `About ${fmtLeft(q.left)} left for ${q.left_jobs} job${q.left_jobs > 1 ? "s" : ""}`;
    $("queue-status").textContent = [hold, left].filter(Boolean).join("\n");
    $("queue-status").hidden = !hold && !left;
    const waiting = q.counts.queued + q.counts.running;
    $("queue-count").textContent = waiting ? (q.running_progress != null ? `${waiting} · ${Math.round(q.running_progress * 100)}%` : `${waiting}${hold ? " · waiting" : ""}`) : "";
    $("queue-count").hidden = !waiting;
    if (!open) return;
    const { before, after } = totals;
    $("savings").hidden = !before;
    if (before) {
      const saved = before - after;
      $("sav-before").textContent = fmtSize(before);
      $("sav-after").textContent = fmtSize(after);
      $("sav-saved").textContent = `${saved < 0 ? "−" : ""}${fmtSize(Math.abs(saved))} (${Math.round((saved / before) * 100)}%)`;
      $("sav-saved").classList.toggle("grew", saved < 0);
    }
    const firstQueued = jobs.find((j) => j.state === "queued");
    if (!dropdownOpen($("queue-filter"))) for (const o of $("queue-filter").options) o.textContent = `${o.textContent.replace(/ \(.*/, "")} (${q.counts[o.value]})`;
    const more = +listed.headers.get("X-Total") - jobs.length;
    const rows = jobs.map((j) => [j, j === firstQueued && !search, state.parallel]); // the first match may be far down the line
    if (!jobs.length) rows.push(search ? `No jobs match “${search}”` : QUEUE_EMPTY[show]);
    if (more > 0) rows.push(`and ${more} more; Copy lists them all`);
    syncRows($("jobs"), rows, (j, first, parallel) => {
      const sizes = j.state === "done"
        ? `${fmtSize(j.size_in)} → ${fmtSize(j.size_out)}${j.estimate ? ` (est. ${fmtSize(j.estimate)})` : ""}`
        : `${fmtSize(j.size_in)}${j.state === "running" && j.est_range ? ` → likely ${fmtRange(...j.est_range)}` : ""}`;
      const active = ["queued", "running", "held"].includes(j.state);
      const encoding = j.phase !== "measuring" && j.phase !== "estimating";
      const js = j.settings;
      const q = js.fit_bytes ? `under ${js.fit_bytes / 1e6} MB` : js.encoder === "copy" ? "video copied" : js.auto_target == null ? `q${js.quality}`
        : js.quality == null ? `auto (VMAF ${js.auto_target}${ruleNote(js.auto_rule, js.auto_gap) ? `, ${ruleNote(js.auto_rule, js.auto_gap)}` : ""})`
        : `auto q${js.quality}${j.vmaf ? ` (VMAF ${j.vmaf.vmaf.toFixed(1)})` : ""}`;
      const status = j.state !== "running" ? j.state
        : j.phase === "measuring" ? `measuring quality, step ${j.step || 1}`
        : j.phase === "estimating" ? "estimating size"
        : j.phase === "verifying" ? "checking the output decodes"
        : j.phase === "replacing" ? "replacing the original"
        : `${Math.round(j.progress * 100)}%${j.speed ? ` · ${j.speed.toFixed(1)}x` : ""}${j.eta != null ? ` · ${fmtLeft(j.eta)} left` : ""}`;
      const shown = !j.paused ? status : encoding ? `paused at ${Math.round(j.progress * 100)}%` : `${status} · pauses when encoding starts`;
      return el("li", { className: j.state },
        el("div", { className: "name", textContent: j.quick ? `${shownName(j.src)} (quick convert)` : j.src, title: shownName(j.src) }),
        el("progress", { max: 1, value: j.progress }),
        el("div", { className: "meta" },
          el("span", { textContent: shown }),
          el("span", { textContent: `${js.encoder === "copy" ? "" : `${js.encoder} `}${q}${js.container === "mp4" ? " MP4" : ""}${js.trim ? ` ${fmtTime(js.trim[0] ?? 0)} to ${js.trim[1] != null ? fmtTime(js.trim[1]) : "end"}` : ""}${js.max_height ? ` ${js.max_height}p` : ""}${js.anime ? " animation" : ""}${Array.isArray(js.crop) ? ` cropped ${js.crop[0]}×${js.crop[1]}` : js.crop ? " crop" : ""} · ${sizes}${j.original_deleted ? (j.trashed_until ? ` · original in trash until ${new Date(j.trashed_until * 1000).toLocaleDateString()}` : " · original deleted") : ""}${j.relinked?.length ? `, ${j.relinked.length} link${j.relinked.length > 1 ? "s" : ""} moved to the encode` : ""}`, title: j.relinked?.join("\n") || "" }),
          j.state === "done" && has("quick") ? el("button", { textContent: "Download", onclick: () => { location.href = `/api/jobs/${j.id}/download`; } }) : "",
          j.state === "failed" ? el("button", { textContent: "Retry", onclick: () => retry(j.id) }) : "",
          j.trashed_until ? el("button", { textContent: "Restore", title: "Put the original back from the trash; the encode keeps its -encoded name", onclick: () => restore(j.id) }) : "",
          j.state === "queued" && !first ? el("button", { textContent: "Top", title: "Start this one next", onclick: () => moveToTop(j.id) }) : "",
          j.state === "queued" ? el("button", { textContent: "Hold", title: "Skip this one until you release it; the next job starts instead", onclick: () => toggleJob(j.id, "hold", true) }) : "",
          j.state === "held" ? el("button", { textContent: "Release", title: "Put it back in line, in the same place", onclick: () => toggleJob(j.id, "hold", false) }) : "",
          j.state === "running" && !["verifying", "replacing"].includes(j.phase) ? el("button", { textContent: j.paused ? "Resume" : "Pause", title: j.paused ? "Carry on from the same frame" : `Freeze this encode where it is; ${parallel > 1 ? "it keeps its encode slot" : "nothing else runs"} while it's paused`, onclick: () => toggleJob(j.id, "pause", !j.paused) }) : "",
          j.state === "running" && j.phase === "replacing" ? "" : el("button", { textContent: active ? "Cancel" : "Dismiss", onclick: () => removeJob(j.id) })),
        j.error ? el("div", { className: "err", textContent: j.error, title: j.error }) : "");
    });
  } catch { /* server restarting; try again next tick */ }
}

// The Queue, Scans and Watched side panels: [toggle button, close button, refresh] each; opening one closes the others
const DRAWERS = { queue: ["queue-toggle", "queue-close", refreshJobs], scans: ["scans-toggle", "scans-close", refreshScans],
  watched: ["watched-toggle", "watched-close", refreshWatches] };
function setDrawerOpen(id, open) {
  const [toggle, close, refresh] = DRAWERS[id];
  if (open) for (const other in DRAWERS) if (other !== id && $(other).classList.contains("open")) setDrawerOpen(other, false);
  $(id).classList.toggle("open", open);
  $(id).inert = !open;
  $(toggle).setAttribute("aria-expanded", open);
  if (open) { $(close).focus(); refresh(); }
}
const setQueueOpen = (open) => setDrawerOpen("queue", open);
$("queue-toggle").addEventListener("click", () => setQueueOpen(!$("queue").classList.contains("open")));
$("queue-clear").addEventListener("click", async () => {
  const which = await ask({
    title: "Clear the queue?",
    text: "Completed removes finished, skipped, failed and cancelled jobs; Successful, Skipped and Failed remove only those. " +
      "All also removes jobs waiting to start. A running job keeps running. All but Skipped and Failed reset the totals." +
      (has("clear_keeps_trash") ? " Jobs whose original is in the trash stay, so it can be restored." : "") + (has("quick") ? " Quick converts stay too, until they are a day old." : ""),
    ok: "Clear completed", choices: [["skipped", "Skipped"], ["failed", "Failed"], ["done", "Successful"], ["all", "Clear all"]],
  });
  if (!which) return;
  act("Couldn't clear", refreshJobs, `/api/jobs?which=${which === "ok" ? "completed" : which}`, { method: "DELETE" });
});
$("queue-retry").addEventListener("click", async () => {
  try {
    const r = await (await api("/api/jobs/retry-failed", { method: "POST" })).json();
    toast(`Queued ${plural(r.retried, "failed job")} again${r.missing ? `; ${plural(r.missing, "file")} no longer there` : ""}`);
  } catch (e) {
    ask({ title: "Couldn't retry", text: e.message, cancel: false });
  }
  refreshJobs();
});
$("queue-filter").addEventListener("change", refreshJobs);
$("queue-search").addEventListener("input", () => {
  const all = !$("queue-search").value.trim();
  $("queue-hold").textContent = all ? "Hold all" : "Hold matches";
  $("queue-release").textContent = all ? "Release all" : "Release matches";
  clearTimeout(state.searchTimer);
  state.searchTimer = setTimeout(refreshJobs, 250);
});
// Hold every waiting job (or the ones the search matches) so a newer folder encodes first; Release puts them back in line
for (const id of ["queue-hold", "queue-release"]) $(id).addEventListener("click", async (e) => {
  const on = e.currentTarget.dataset.on === "true";
  try {
    const { changed } = await (await api("/api/jobs/hold", post({ on, q: $("queue-search").value.trim() }))).json();
    toast(`${on ? "Held" : "Released"} ${plural(changed, "job")}`);
  } catch (err) {
    ask({ title: "Couldn't change them", text: err.message, cancel: false });
  }
  refreshJobs();
});
$("queue-copy").addEventListener("click", async () => {
  try {
    const jobs = await (await api(`/api/jobs?show=${$("queue-filter").value}&q=${encodeURIComponent($("queue-search").value.trim())}`)).json();
    const text = jobs.map((j) => (j.error ? `${j.src} - ${j.error}` : j.src)).join("\n\n");
    if (navigator.clipboard) await navigator.clipboard.writeText(text);
    else { // plain-http LAN address: no Clipboard API there
      const t = document.body.appendChild(el("textarea", { value: text }));
      t.select(); document.execCommand("copy"); t.remove();
    }
    toast(`Copied ${plural(jobs.length, "job")}`);
  } catch (e) {
    ask({ title: "Couldn't copy", text: e.message, cancel: false });
  }
});
$("queue-pause").addEventListener("click", () => {
  act("Couldn't change it", refreshJobs, "/api/queue", post({ paused: !state.paused }));
});
$("queue-close").addEventListener("click", () => { setQueueOpen(false); $("queue-toggle").focus(); });
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape" || document.querySelector("dialog[open]")) return;
  const drawer = Object.keys(DRAWERS).find((d) => $(d).classList.contains("open"));
  if (drawer) { setDrawerOpen(drawer, false); $(DRAWERS[drawer][0]).focus(); }
  else if (document.body.classList.contains("expanded")) $("expand").click();
});
// A click outside the open panel closes it. composedPath, not contains: the click may have re-rendered the row it hit.
// Clicks in a dialog (it sits above the panel) or on the toast (it may open a panel) don't count.
document.addEventListener("click", (e) => {
  const drawer = Object.keys(DRAWERS).find((d) => $(d).classList.contains("open"));
  const path = e.composedPath();
  const inside = (n) => n === $(drawer) || n === $(DRAWERS[drawer][0]) || n.id === "toast" || n.tagName === "DIALOG";
  if (drawer && !document.querySelector("dialog[open]") && !path.some(inside)) setDrawerOpen(drawer, false);
});

// ---------- synced zoom ----------
// Both stills have the same pixel size (downscaled previews are scaled back up server-side),
// so one view {z: pixels per image pixel or null for fit, x/y: image point at panel centre} drives both.

const MAX_ZOOM = 8;
const imgs = () => [$("orig"), $("enc")];
const natural = () => imgs().find((i) => i.naturalWidth) || null;
const fitScale = (frame, img) => Math.min(frame.clientWidth / img.naturalWidth, frame.clientHeight / img.naturalHeight);

function applyView() {
  const ref = natural();
  const { z, x, y } = state.view;
  for (const img of [...imgs(), ...clips()]) {
    const frame = img.parentElement;
    const zoomed = z != null && ref && (img.tagName === "VIDEO" || img.naturalWidth);
    img.classList.toggle("zoomed", !!zoomed);
    img.classList.toggle("pixelated", !!zoomed && z >= 2);
    if (!zoomed) { img.style.cssText = ""; continue; }
    img.style.width = `${ref.naturalWidth}px`;
    img.style.height = `${ref.naturalHeight}px`;
    img.style.transform = `translate(${frame.clientWidth / 2 - x * z}px, ${frame.clientHeight / 2 - y * z}px) scale(${z})`;
  }
  const label = z == null ? "fit" : String(z);
  for (const b of $("zoombar").querySelectorAll("button")) b.setAttribute("aria-pressed", b.dataset.z === label);
}

function setView(z, x, y) {
  const ref = natural();
  if (!ref) return;
  const fit = fitScale(ref.parentElement, ref);
  if (z == null || z <= fit * 1.001) { state.view = { z: null, x: ref.naturalWidth / 2, y: ref.naturalHeight / 2 }; return applyView(); }
  z = Math.min(MAX_ZOOM, z);
  state.view = { z, x: Math.max(0, Math.min(ref.naturalWidth, x)), y: Math.max(0, Math.min(ref.naturalHeight, y)) };
  applyView();
}

// image coordinates under a pointer position inside a frame
function imagePoint(frame, mx, my) {
  const ref = natural();
  const { z, x, y } = state.view;
  if (z != null) return [x + (mx - frame.clientWidth / 2) / z, y + (my - frame.clientHeight / 2) / z];
  const f = fitScale(frame, ref);
  return [(mx - (frame.clientWidth - ref.naturalWidth * f) / 2) / f, (my - (frame.clientHeight - ref.naturalHeight * f) / 2) / f];
}
const currentZ = (frame) => state.view.z ?? fitScale(frame, natural());

for (const frame of document.querySelectorAll(".frame")) {
  frame.addEventListener("wheel", (e) => {
    if (!natural() || !e.deltaY) return; // a sideways scroll isn't a zoom
    e.preventDefault();
    const r = frame.getBoundingClientRect(), mx = e.clientX - r.left, my = e.clientY - r.top;
    const [px, py] = imagePoint(frame, mx, my);
    const z = currentZ(frame) * (e.deltaY < 0 ? 1.25 : 0.8);
    setView(z, px - (mx - frame.clientWidth / 2) / Math.min(z, MAX_ZOOM), py - (my - frame.clientHeight / 2) / Math.min(z, MAX_ZOOM));
  }, { passive: false });

  frame.addEventListener("dblclick", (e) => {
    if (!natural()) return;
    const r = frame.getBoundingClientRect();
    const [px, py] = imagePoint(frame, e.clientX - r.left, e.clientY - r.top);
    setView(state.view.z == null ? 1 : null, px, py);
  });

  let drag = null;
  frame.addEventListener("pointerdown", (e) => {
    if (state.view.z == null || e.button !== 0 || e.target === $("split")) return;
    e.preventDefault(); // otherwise the browser starts dragging the <img> itself and cancels our pointer events
    drag = { sx: e.clientX, sy: e.clientY, x: state.view.x, y: state.view.y };
    frame.setPointerCapture(e.pointerId);
    frame.classList.add("dragging");
  });
  frame.addEventListener("pointermove", (e) => {
    if (!drag) return;
    const z = state.view.z;
    setView(z, drag.x - (e.clientX - drag.sx) / z, drag.y - (e.clientY - drag.sy) / z);
  });
  const end = () => { drag = null; frame.classList.remove("dragging"); };
  frame.addEventListener("pointerup", end);
  frame.addEventListener("pointercancel", end);

  frame.addEventListener("keydown", (e) => {
    if (!natural() || e.target !== frame) return; // keys on the compare slider move the slider, not the view
    const { z, x, y } = state.view, step = 60 / (z ?? 1);
    const keys = {
      ArrowLeft: () => setView(z, x - step, y), ArrowRight: () => setView(z, x + step, y),
      ArrowUp: () => setView(z, x, y - step), ArrowDown: () => setView(z, x, y + step),
      "+": () => setView(currentZ(frame) * 1.25, x, y), "=": () => setView(currentZ(frame) * 1.25, x, y),
      "-": () => setView(currentZ(frame) * 0.8, x, y), 0: () => setView(null),
    };
    if (keys[e.key] && (z != null || !e.key.startsWith("Arrow"))) { e.preventDefault(); keys[e.key](); }
  });
}

$("zoombar").addEventListener("click", (e) => {
  const z = e.target.dataset?.z;
  if (!z || !natural()) return;
  const ref = natural();
  const keep = state.view.z != null;
  setView(z === "fit" ? null : Number(z), keep ? state.view.x : ref.naturalWidth / 2, keep ? state.view.y : ref.naturalHeight / 2);
});
new ResizeObserver(applyView).observe($("panels"));

// Keep one set of inputs and live results as the workspace switches between phone tabs.
const compact = matchMedia("(max-width: 1000px)");
function layoutControls() {
  const pane = compact.matches && state.info && document.body.dataset.pane;
  const quality = document.querySelector(".quality");
  if (pane === "preview") $("shots").after(quality);
  else $("preset-wrap").after(quality);
  if (pane === "encoding") $("settings").before($("results"));
  else $("preview").querySelector(".file-head").after($("results"));
}
compact.addEventListener("change", layoutControls);

function showPane(pane) {
  document.body.dataset.pane = pane;
  layoutControls();
  for (const b of $("mobile-nav").querySelectorAll("button")) b.setAttribute("aria-pressed", b.dataset.pane === pane);
}
for (const b of $("mobile-nav").querySelectorAll("button")) b.onclick = () => showPane(b.dataset.pane);
$("expand").onclick = () => {
  const expanded = document.body.classList.toggle("expanded");
  $("expand").setAttribute("aria-pressed", expanded);
  $("expand").title = expanded ? "Restore workspace" : "Expand preview";
  $("expand").ariaLabel = $("expand").title;
};

// Stacked: original above the encode. Slider: the encode drawn over the original, revealed right of the handle.
function setCompare(mode) {
  store.compare = mode;
  $("panels").classList.toggle("compare", mode === "slider");
  for (const b of $("viewbar").querySelectorAll("button")) b.setAttribute("aria-pressed", b.dataset.view === mode);
  applyView();
}
$("viewbar").addEventListener("click", (e) => e.target.dataset?.view && setCompare(e.target.dataset.view));
$("split").addEventListener("input", () => $("panels").style.setProperty("--split", `${$("split").value}%`));
setCompare(store.compare || "slider");

// ---------- boot ----------

$("encoder").addEventListener("change", onEncoderChange);
for (const id of ["quality", "preset", "audio", "kbps", "max-height", "content"]) $(id).addEventListener("input", onSettingsChange);
$("settings").addEventListener("submit", (e) => e.preventDefault()); // Enter in the target box would reload the page
let targetDebounce;
$("vmaf-target").addEventListener("input", () => {
  if ($("vmaf-target").valueAsNumber !== vmafTarget()) return; // ignore half-typed or out-of-range values
  store.vmafTarget = vmafTarget();
  clearTimeout(targetDebounce);
  targetDebounce = setTimeout(() => { if (state.info) { autoPick(); showRecommendation(); pollScore(); } }, 500);
});
for (const id of ["preset", "max-height", "content"]) $(id).addEventListener("input", autoPick);
$("container").value = store.container === "mp4" ? "mp4" : "mkv";
$("container").addEventListener("input", () => { store.container = $("container").value; onSettingsChange(); });
for (const id of ["trim-start", "trim-end"]) $(id).addEventListener("change", () => { trimParams(); $(id).reportValidity(); onSettingsChange(); autoPick(); });
$("fit-mb").addEventListener("input", () => { syncUnmeasured(); onSettingsChange(); autoPick(); });

// ---------- goals and presets ----------
// A goal's settings come from the server, worked out for the open video. A preset is a saved set of these controls.

const GOALS = {
  play: ["Plays anywhere", "MP4 with H.264 and AAC, up to 1080p. Copied without re-encoding if the video already qualifies."],
  small: ["Smaller, looks the same", "MP4 with HEVC, at the smallest size that reaches the target quality. Plays on most devices since 2016."],
  size: ["Fit a size limit", "For chats and email. The resolution is lowered when that looks better."],
  mp4: ["Change to MP4 only", "The picture is copied bit for bit, so it takes seconds and loses nothing."],
};
const PRESET = "preset:"; // saved with the other settings, one each; a deleted one is empty
const PRESET_FIELDS = ["encoder", "quality", "preset", "max-height", "audio", "kbps", "container", "fit-mb", "vmaf-target"];
const presets = () => Object.keys(store).filter((k) => k.startsWith(PRESET) && store[k]).map((k) => k.slice(PRESET.length)).sort();

function showGoals(chosen = "") {
  const goals = state.info?.goals ?? {};
  $("goal").replaceChildren(el("option", { value: "", textContent: "My own settings" }),
    ...Object.entries(goals).filter(([g]) => g !== "size").map(([g, s]) => el("option", { value: g, textContent: GOALS[g][0], disabled: !!s.error, title: s.error ?? "" })),
    ...presets().map((p) => el("option", { value: PRESET + p, textContent: p })));
  $("goal").value = chosen;
  $("goal-hint").textContent = GOALS[chosen]?.[1] ?? "";
  $("preset-delete").hidden = !chosen.startsWith(PRESET);
}

function setControls(values) {
  if (values.encoder && !state.encoders[values.encoder]) return toast(`This machine has no ${values.encoder} encoder.`);
  if (values.encoder) $("encoder").value = values.encoder;
  $("fit-mb").value = values["fit-mb"] ?? "";
  $("max-height").value = values["max-height"] ?? "";
  $("auto-quality").checked = values.auto ?? false;
  if (values["vmaf-target"]) $("vmaf-target").value = values["vmaf-target"];
  onEncoderChange();
  for (const id of ["quality", "preset", "audio", "kbps", "container"]) if (values[id] != null) $(id).value = values[id];
  onSettingsChange();
}

function applyGoal(goal, mb) {
  const s = state.info.goals[goal];
  if (goal === "size") return setControls({ container: "mp4", "fit-mb": mb });
  setControls({ encoder: s.encoder, audio: s.audio, kbps: s.kbps, container: s.container, "max-height": s.max_height, auto: s.auto_target != null });
  if (s.tonemap && hdrMode() !== "sdr") { $("hdr-choice").value = "sdr"; onHdrChange(); }
}

$("goal").addEventListener("change", () => {
  const goal = $("goal").value;
  if (goal.startsWith(PRESET)) setControls(JSON.parse(store[goal]));
  else if (goal) applyGoal(goal);
  showGoals(goal);
});
// changing anything by hand means it's no longer that goal or preset
$("settings").addEventListener("input", (e) => {
  if (!$("goal-row").contains(e.target) && $("goal").value) showGoals();
});
$("preset-save-open").onclick = () => {
  $("preset-save").hidden = !$("preset-save").hidden;
  if (!$("preset-save").hidden) $("preset-name").focus();
};
function savePreset() {
  const name = $("preset-name").value.trim();
  if (!name) return $("preset-name").focus();
  store[PRESET + name] = JSON.stringify({ ...Object.fromEntries(PRESET_FIELDS.map((id) => [id, $(id).value])), auto: $("auto-quality").checked });
  $("preset-name").value = "";
  $("preset-save").hidden = true;
  showGoals(PRESET + name);
  toast(`Saved “${name}”`);
}
$("preset-save-ok").onclick = savePreset;
$("preset-name").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); savePreset(); } });
$("preset-delete").onclick = async () => {
  const key = $("goal").value;
  if (!(await ask({ title: `Delete the preset “${key.slice(PRESET.length)}”?`, text: "Your settings stay as they are now.", ok: "Delete" }))) return;
  store[key] = "";
  showGoals();
};

// ---------- quick convert ----------
// One video at a time: {path, name, info, job}. Closing the dialog leaves an upload or a conversion running.

const quick = { step: "pick" };
function quickStep(step) {
  quick.step = step;
  for (const id of ["pick", "upload", "goals", "job"]) $(`quick-${id}`).hidden = id !== step;
  for (const p of $("quick").querySelectorAll(".quick-name")) p.textContent = quick.name ?? "";
}
function quickCount(text) {
  $("quick-count").textContent = text;
  $("quick-count").hidden = !text;
}

function uploadQuick(file) {
  if (!file) return;
  if (["upload", "job"].includes(quick.step) && quick.busy) return toast("One at a time: cancel or finish the current video first.");
  if (!$("quick").open) $("quick").showModal();
  quick.name = file.name;
  quick.busy = true;
  quickStep("upload");
  const xhr = new XMLHttpRequest(); // fetch can't report how much has been sent
  quick.xhr = xhr;
  const started = Date.now();
  xhr.upload.onprogress = (e) => {
    $("quick-upload-bar").value = e.loaded / e.total;
    const rate = e.loaded / (Date.now() - started) * 1000;
    $("quick-upload-status").textContent = e.loaded === e.total ? "Reading the video…" : `${fmtSize(e.loaded)} of ${fmtSize(e.total)} · about ${fmtLeft((e.total - e.loaded) / rate)} left`;
    quickCount(`${Math.round(e.loaded / e.total * 100)}%`);
  };
  const failed = (message) => {
    quick.busy = false;
    quickCount("");
    quickStep("pick");
    if (message) ask({ title: "Couldn't upload", text: message, cancel: false });
  };
  xhr.onload = () => {
    if (xhr.status === 401) { location.href = "/login"; return; }
    let r = {};
    try { r = JSON.parse(xhr.responseText); } catch { /* a proxy's own error page */ }
    if (xhr.status !== 200) return failed(r.detail || (xhr.status === 413 ? "A proxy in front of this app refuses files this big." : `The server answered ${xhr.status}.`));
    quick.path = r.path;
    quickGoals().catch((e) => failed(e.message));
  };
  xhr.onerror = () => failed("The connection was lost.");
  xhr.onabort = () => failed("");
  xhr.open("PUT", `/api/quick?${qs({ name: file.name })}`);
  xhr.send(file);
}

async function quickGoals() {
  const info = quick.info = await (await api(`/api/probe?${qs({ path: quick.path })}`)).json();
  quick.busy = false;
  quickCount("");
  $("quick-meta").textContent = [fmtSize(info.size), fmtTime(info.duration), `${info.width} × ${info.height}`, codecName(info.video_codec), info.hdr && "HDR"].filter(Boolean).join("  ·  ");
  const goals = Object.entries(GOALS).filter(([g]) => g !== "size" || has("fit"));
  const first = goals.find(([g]) => !info.goals[g].error)?.[0];
  $("quick-goal-list").replaceChildren(...goals.map(([g, [title, about]]) => el("label", {},
    el("input", { type: "radio", name: "quick-goal", value: g, checked: g === first, disabled: !!info.goals[g].error }),
    el("span", {}, title, el("small", { textContent: info.goals[g].error ?? (g === "play" && info.goals.play.encoder === "copy" ? "This video's picture already does, so it's copied, not re-encoded." : about) })))));
  $("quick-start").value = $("quick-end").value = "";
  $("quick-error").textContent = "";
  quickStep("goals");
  syncQuickGoal();
}
const quickGoal = () => $("quick-goals").elements["quick-goal"]?.value;
function syncQuickGoal() {
  $("quick-size").hidden = quickGoal() !== "size";
  $("quick-trim").hidden = quickGoal() === "mp4"; // a copy can only be cut at keyframes
  $("quick-compare").hidden = !["play", "small"].includes(quickGoal());
}
$("quick-goals").addEventListener("change", syncQuickGoal);
$("quick-size").addEventListener("click", (e) => { if (e.target.dataset?.mb) $("quick-mb").value = e.target.dataset.mb; });
$("quick-goals").addEventListener("submit", async (e) => {
  e.preventDefault();
  const goal = quickGoal();
  $("quick-error").textContent = "";
  const trim = goal === "mp4" ? {} : trimOf("quick-start", "quick-end");
  if (!$("quick-goals").reportValidity()) return;
  $("quick-go").disabled = true;
  try {
    const r = await (await api("/api/quick/convert", post({ path: quick.path, goal, ...trim, ...(goal === "size" && { size_mb: $("quick-mb").valueAsNumber }) }))).json();
    quick.job = r.job;
    quick.busy = true;
    $("quick-job-bar").removeAttribute("value");
    $("quick-job-status").textContent = "Starting…";
    $("quick-job-status").className = "";
    for (const id of ["quick-result", "quick-again", "quick-next", "quick-download"]) $(id).hidden = true;
    $("quick-cancel").hidden = $("quick-job-bar").hidden = false;
    quickStep("job");
    pollQuick();
  } catch (err) {
    $("quick-error").textContent = err.message;
  }
  $("quick-go").disabled = false;
});

async function pollQuick() {
  const id = quick.job;
  let j;
  try {
    j = await (await pollApi(`/api/jobs/${id}`)).json();
  } catch (e) { // restarting, or offline for a moment
    if (id === quick.job) setTimeout(pollQuick, 3000);
    return;
  }
  if (id !== quick.job) return;
  if (["queued", "running", "held"].includes(j.state)) {
    const encoding = j.state === "running" && j.phase === "encoding";
    if (encoding) $("quick-job-bar").value = j.progress; else $("quick-job-bar").removeAttribute("value");
    $("quick-job-status").textContent = j.state === "held" ? "Held in the queue" : j.state === "queued" ? "First in line: starts when a running encode finishes"
      : j.phase === "measuring" ? "Finding the smallest size that looks the same…" : j.phase === "estimating" ? "Checking the size…"
      : j.phase === "verifying" ? "Checking every frame is there…"
      : `Converting · ${Math.round(j.progress * 100)}%${j.eta != null ? ` · ${fmtLeft(j.eta)} left` : ""}`;
    quickCount(encoding ? `${Math.round(j.progress * 100)}%` : "…");
    setTimeout(pollQuick, 700);
    return;
  }
  quick.busy = false;
  quickCount("");
  $("quick-cancel").hidden = $("quick-job-bar").hidden = true;
  $("quick-again").hidden = $("quick-next").hidden = false;
  const done = j.state === "done";
  $("quick-job-status").textContent = done ? `${fmtSize(j.size_in)} → ${fmtSize(j.size_out)}${j.vmaf ? ` · VMAF ${j.vmaf.vmaf.toFixed(1)}` : ""}${j.error ? ` · ${j.error}` : " · every check passed"}`
    : j.state === "cancelled" ? "Cancelled" : j.state === "skipped" ? `Not converted: ${j.error}` : `Failed: ${j.error}`;
  $("quick-job-status").className = done && !j.error ? "good" : j.state === "failed" || j.error && done ? "bad" : "";
  if (!done) return;
  $("quick-download").hidden = $("quick-result").hidden = false;
  $("quick-download").href = `/api/jobs/${id}/download`;
  $("quick-result").src = `/api/jobs/${id}/download?inline=1`;
  $("quick-result").onerror = () => { $("quick-result").hidden = true; }; // this browser can't play it; the download still works
  if (!$("quick").open) toast(`${quick.name} is ready to download`, () => $("quick").showModal());
}
function quickReset() {
  $("quick-result").removeAttribute("src");
  Object.assign(quick, { path: null, name: null, info: null, job: null, busy: false });
  $("quick-file").value = "";
  quickStep("pick");
}
$("quick-open").onclick = () => $("quick").showModal();
$("quick-close").onclick = () => $("quick").close();
$("quick").addEventListener("close", () => $("quick-result").pause());
$("quick-file").addEventListener("change", () => uploadQuick($("quick-file").files[0]));
$("quick-upload-cancel").onclick = () => quick.xhr.abort();
$("quick-cancel").onclick = () => act("Couldn't cancel", refreshJobs, `/api/jobs/${quick.job}`, { method: "DELETE" });
$("quick-other").onclick = $("quick-next").onclick = quickReset;
$("quick-again").onclick = () => { $("quick-result").removeAttribute("src"); quick.job = null; quickStep("goals"); syncQuickGoal(); };
$("quick-compare").onclick = async () => {
  const goal = quickGoal();
  $("quick").close();
  await openFile(quick.path);
  if (state.file !== quick.path || !state.info) return;
  applyGoal(goal);
  showGoals(goal);
};

// Drop a video anywhere on the page
let dragDepth = 0;
const draggingFile = (e) => has("quick") && e.dataTransfer?.types.includes("Files");
for (const type of ["dragenter", "dragover", "dragleave", "drop"]) document.addEventListener(type, (e) => {
  if (!draggingFile(e)) return;
  e.preventDefault(); // else the browser opens the file in place of the page
  if (type === "dragenter") dragDepth++;
  if (type === "dragleave") dragDepth--;
  if (type === "drop") { dragDepth = 0; uploadQuick(e.dataTransfer.files[0]); }
  $("drop-hint").hidden = dragDepth <= 0;
});
$("vmaf-rule").value = ["both", "average", "worst"].includes(store.vmafRule) ? store.vmafRule : "both";
$("vmaf-gap").value = store.vmafGap || GAP_DEFAULT;
$("vmaf-gap-none").checked = store.vmafGapNone === "1";
showRule();
const onRuleChange = () => { showRule(); if (state.info) { autoPick(); showRecommendation(); pollScore(); } };
$("vmaf-rule").addEventListener("change", () => { store.vmafRule = $("vmaf-rule").value; onRuleChange(); });
$("vmaf-gap-none").addEventListener("change", () => { store.vmafGapNone = $("vmaf-gap-none").checked ? "1" : ""; onRuleChange(); });
let gapDebounce;
$("vmaf-gap").addEventListener("input", () => {
  if ($("vmaf-gap").valueAsNumber !== vmafGap()) return; // ignore half-typed or out-of-range values
  store.vmafGap = vmafGap();
  showRule();
  clearTimeout(gapDebounce);
  gapDebounce = setTimeout(onRuleChange, 500);
});
$("auto-quality").checked = store.autoQuality === "1";
$("auto-quality").addEventListener("change", () => {
  store.autoQuality = $("auto-quality").checked ? "1" : "";
  autoPick();
});
$("sav-reset").addEventListener("click", async () => {
  if (!(await ask({ title: "Reset totals?", text: "Before, After and Saved start again from zero. Your files and the queue aren't touched.", ok: "Reset" }))) return;
  act("Couldn't reset", refreshJobs, "/api/totals", { method: "DELETE" });
});
$("output").value = store.output || "";
$("output").addEventListener("input", () => { store.output = $("output").value.trim(); syncFileOptions(); });
$("delete-original").checked = store.deleteOriginal === "1";
$("delete-original").addEventListener("change", () => { store.deleteOriginal = $("delete-original").checked ? "1" : ""; syncFileOptions(); showHdrMode(); });
// off unless chosen, and only with Delete original: without it there's nothing to trash or rename
$("trash-original").checked = store.trashOriginal === "1";
$("trash-original").addEventListener("change", () => { store.trashOriginal = $("trash-original").checked ? "1" : ""; });
$("rename-output").checked = store.renameOutput === "1";
$("rename-output").addEventListener("change", () => { store.renameOutput = $("rename-output").checked ? "1" : ""; });
function syncFileOptions() {
  $("trash-original").disabled = !$("delete-original").checked;
  $("rename-output").disabled = !$("delete-original").checked || !!$("output").value.trim();
}
syncFileOptions();
$("delete-bad-output").checked = store.deleteBadOutput === "1"; // off unless chosen: keep the encode
$("delete-bad-output").addEventListener("change", () => { store.deleteBadOutput = $("delete-bad-output").checked ? "1" : ""; });
$("thorough-check").checked = store.thoroughCheck === "1"; // off unless chosen: quick check
$("thorough-check").addEventListener("change", () => { store.thoroughCheck = $("thorough-check").checked ? "1" : ""; showThorough(); });
$("delete-bigger").checked = store.deleteBigger !== "0"; // on unless turned off
$("delete-bigger").addEventListener("change", () => { store.deleteBigger = $("delete-bigger").checked ? "1" : "0"; });
$("hdr-mode").value = ["keep", "ask", "sdr"].includes(store.hdrMode) ? store.hdrMode : "keep";
// a new answer changes the stills, the estimate, the score and what Auto picks, for the open video at once
const onHdrChange = () => {
  showHdrMode();
  if (state.info?.hdr && state.t != null) { selectShot(state.t); autoPick(); showRecommendation(); pollEstimate(); pollScore(); }
};
$("hdr-mode").addEventListener("change", () => { store.hdrMode = $("hdr-mode").value; onHdrChange(); });
$("hdr-choice").addEventListener("change", onHdrChange);
$("crop").checked = store.crop === "1"; // off unless chosen: it changes the picture
$("crop").addEventListener("change", () => {
  store.crop = $("crop").checked ? "1" : "";
  if (state.file) openFile(state.file, $("entries").querySelector("[aria-current]")); // new box, recommendation and stills
});
$("langs").value = store.langs ?? "eng, jpn, kor"; // cleared on purpose ("") means every track
$("langs").addEventListener("change", () => { store.langs = $("langs").value.trim(); pollEstimate(); });

const prefsTabs = $("prefs").querySelector("[role=tablist]");
const prefsCompact = matchMedia("(max-width: 600px)");
const orientPrefsTabs = () => prefsTabs.setAttribute("aria-orientation", prefsCompact.matches ? "horizontal" : "vertical");
prefsCompact.addEventListener("change", orientPrefsTabs);
orientPrefsTabs();

function selectPrefsTab(tab) {
  const current = prefsTabs.querySelector('[aria-selected="true"]');
  if (current !== tab) {
    current.setAttribute("aria-selected", "false");
    current.tabIndex = -1;
    $(current.getAttribute("aria-controls")).hidden = true;
    tab.setAttribute("aria-selected", "true");
    tab.tabIndex = 0;
    $(tab.getAttribute("aria-controls")).hidden = false;
  }
  tab.focus();
}

prefsTabs.addEventListener("click", (e) => {
  const tab = e.target.closest("[role=tab]");
  if (tab) selectPrefsTab(tab);
});
prefsTabs.addEventListener("keydown", (e) => {
  const tabs = [...prefsTabs.querySelectorAll("[role=tab]:not([hidden])")];
  const index = tabs.indexOf(e.target);
  if (index < 0) return;
  const [previous, next] = prefsCompact.matches ? ["ArrowLeft", "ArrowRight"] : ["ArrowUp", "ArrowDown"];
  const target = {
    [previous]: tabs[(index + tabs.length - 1) % tabs.length],
    [next]: tabs[(index + 1) % tabs.length],
    Home: tabs[0],
    End: tabs.at(-1),
  }[e.key];
  if (!target) return;
  e.preventDefault();
  selectPrefsTab(target);
});
$("prefs-open").addEventListener("click", () => {
  $("prefs").showModal();
  prefsTabs.querySelector('[aria-selected="true"]').focus();
  refreshAnimeModel();
});

async function refreshAnimeModel() {
  if (!has("anime_model")) return;
  try {
    const s = await (await api("/api/anime-model")).json();
    $("anime-model").checked = s.state === "on" || s.state === "installing";
    $("anime-model").disabled = s.state === "installing";
    $("anime-model-status").textContent = s.state === "installing" ? `${s.step}${s.progress != null ? ` (${Math.round(s.progress * 100)}%)` : ""}…`
      : s.state === "failed" ? `Setup failed: ${s.error}` : s.state === "on" ? "On, running locally." : "";
    if (s.state === "installing" && $("prefs").open) setTimeout(refreshAnimeModel, 1000);
  } catch (e) {
    $("anime-model-status").textContent = e.message;
  }
}
$("parallel").addEventListener("change", () => {
  act("Couldn't change it", refreshJobs, "/api/queue", post({ parallel: Number($("parallel").value) }));
});
$("gpu-decode").addEventListener("change", () => {
  act("Couldn't change it", refreshJobs, "/api/queue", post({ gpu_decode: $("gpu-decode").checked }));
});
$("deinterlace").addEventListener("change", async () => {
  await act("Couldn't change it", refreshJobs, "/api/queue", post({ deinterlace: $("deinterlace").checked }));
  onSettingsChange(); // the open video may be encodable now, or no longer
});
$("audio-retry").addEventListener("change", () => {
  act("Couldn't change it", refreshJobs, "/api/queue", post({ audio_retry: $("audio-retry").value }));
});
$("anime-model").addEventListener("change", () => {
  act("Couldn't change it", refreshAnimeModel, "/api/anime-model", post({ on: $("anime-model").checked }));
});

async function refreshWatches() {
  $("watched-toggle").hidden = !has("watch");
  if (!has("watch")) return;
  try {
    const ws = await (await api("/api/watches")).json();
    $("watched-count").textContent = ws.length;
    $("watched-count").hidden = !ws.length;
    $("watches").replaceChildren(...ws.map((w) => {
      const r = w.request;
      const q = r.auto_target != null ? `auto (VMAF ${r.auto_target}${ruleNote(r.vmaf_rule, r.vmaf_gap) ? `, ${ruleNote(r.vmaf_rule, r.vmaf_gap)}` : ""})` : `q${r.quality}`;
      const files = [r.delete_original && (r.trash ? "originals to trash" : "originals deleted"), r.rename && "renamed"].filter(Boolean).join(", ");
      const checked = w.last_check ? `checked ${new Date(w.last_check * 1000).toLocaleString()}` : "not checked yet";
      // an older server has no Stop that keeps the watch: there Stop removes it, as before
      const pausable = has("watch_pause");
      return el("li", { className: w.paused ? "held" : "" },
        el("div", { className: "name", textContent: w.path, title: w.path }),
        el("div", { className: "meta" },
          el("span", { textContent: `${w.paused ? "Stopped · " : ""}${r.encoder} ${q}${files ? ` · ${files}` : ""} · ${checked} · ${plural(w.added, "file")} queued since` }),
          ...(w.paused ? [
            el("button", { type: "button", textContent: "Start", title: `Watch ${w.path} again; videos that arrived while it was stopped are queued at the next check`, onclick: () => setWatchPaused(w, false) }),
            el("button", { type: "button", textContent: "Remove", title: `Remove ${w.path} from watched folders`, onclick: () => removeWatch(w) }),
          ] : [el("button", { type: "button", textContent: "Stop", title: `Stop watching ${w.path}`, onclick: () => (pausable ? setWatchPaused(w, true) : removeWatch(w)) })])),
        w.error ? el("div", { className: "err", textContent: w.error, title: w.error }) : "");
    }));
    if (!ws.length) $("watches").append(el("li", { className: "muted", textContent: "No watched folders. Queue a folder and choose Watch only or Queue + watch." }));
  } catch (e) {
    $("watches").replaceChildren(el("li", { className: "err", textContent: e.message }));
  }
}

function setWatchPaused(w, paused) {
  act(paused ? "Couldn't stop" : "Couldn't start", refreshWatches, `/api/watches/${w.id}`, post({ paused }));
}

async function removeWatch(w) {
  if (!(await ask({ title: `Remove ${w.path} from watched folders?`, text: "Jobs it already queued stay in the queue.", ok: "Remove" }))) return;
  act("Couldn't remove", refreshWatches, `/api/watches/${w.id}`, { method: "DELETE" });
}
$("library").addEventListener("change", () => { store.library = $("library").value; browse($("library").value); });
loadCaps().then(() => $("library").value && browse($("library").value))
  .catch((e) => ask({ title: "Couldn't load the page", text: `${e.message}. Reload to try again.`, cancel: false }));
// The next refresh waits for the last one, so a slow server never gets a pile of them; a hidden tab doesn't ask at all
const tick = () => Promise.all(document.hidden ? [] : [refreshJobs(), refreshScans()]).finally(() => setTimeout(tick, 2000));
tick();
