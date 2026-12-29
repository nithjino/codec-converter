// Shared by every other file: finding and making elements, formatting, saved settings, calls to the server, messages.

const $ = (id) => document.getElementById(id);
const state = { encoders: {}, scans: [], cwd: "", file: null, info: null, t: null, estTimer: null, view: { z: null, x: 0, y: 0 } };

function el(tag, { dataset, ...props } = {}, ...children) {
  const e = Object.assign(document.createElement(tag), props);
  Object.assign(e.dataset, dataset);
  // Text as nodes, not strings: the Wipr ad blocker replaces append() with one that crashes on a string
  e.append(...children.map((c) => (c instanceof Node ? c : document.createTextNode(c))));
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

// Pressing Enter in a field does what its button does; in a dialog it would press the first one, or close it
const onEnter = (input, button) => input.addEventListener("keydown", (e) => {
  if (e.key !== "Enter" || e.isComposing) return;
  e.preventDefault();
  button.click();
});

const qs = (o) => new URLSearchParams(o).toString();

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS(svg.namespaceURI, "use");
  use.setAttribute("href", `#i-${name}`);
  svg.setAttribute("aria-hidden", "true");
  svg.classList.add("icon");
  svg.append(use);
  return svg;
}

const isUpload = (path) => path.startsWith("@quick/");
const shownName = (path) => (isUpload(path) ? path.split("/").pop() : path);
// the server's ff.VIDEO_EXTS
const VIDEO_EXTS = "mkv mk3d webm mp4 m4v f4v mov qt 3gp 3g2 avi divx wmv asf flv mpg mpeg mpe vob ts m2ts mts m2t tp ogv ogm rm rmvb mxf dv wtv".split(" ");
const isVideo = (name) => VIDEO_EXTS.includes(name.split(".").pop().toLowerCase());
const isOutput = (name) => /-encoded\.[^.]+$/.test(name);
const isOriginal = (name) => /-original\.[^.]+$/.test(name); // kept when its encode took its name

const plural = (n, word) => `${n.toLocaleString()} ${word}${n === 1 ? "" : "s"}`;

function toast(text, onclick, ms = 6000) {
  const t = $("toast");
  ([...document.querySelectorAll("dialog[open]")].at(-1) ?? document.body).append(t); // an open dialog covers everything outside it
  t.textContent = text;
  t.hidden = false;
  t.onclick = () => { t.hidden = true; onclick?.(); };
  clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(() => { t.hidden = true; }, ms);
}

// A click on the backdrop closes a dialog. It (and the dialog's own padding) targets the dialog itself: close only outside
// its box, and only when the press began there too, so selecting text in a field and letting go outside doesn't close it
function closeOnBackdrop(d) {
  const outside = (e) => {
    const r = d.getBoundingClientRect();
    return e.target === d && (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom);
  };
  let pressed = false;
  d.addEventListener("pointerdown", (e) => { pressed = outside(e); });
  d.addEventListener("click", (e) => { if (pressed && outside(e)) d.close(); });
}
for (const id of ["file-details", "help", "quick"]) closeOnBackdrop($(id));

// The app's own dialog, in place of alert/confirm. Resolves "ok", or the value of one of the optional
// choices ([value, label] pairs); Esc or Cancel resolve "" (falsy). One at a time: a late error message must not
// take over an open question, whose OK would then answer both.
let asking = Promise.resolve();
const ask = (question) => (asking = asking.then(() => showAsk(question)));
function showAsk({ title, text = "", rows = [], warn = "", ok = "OK", choices = [], cancel = true, rules }) {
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
  $("confirm-rules").hidden = !rules;
  $("rule-codec").value = rules?.codec ?? "any";
  $("rule-gb").value = rules?.min_gb || "";
  $("rule-days").value = rules?.min_days || "";
  d.returnValue = "";
  d.showModal();
  $("confirm-body").scrollTop = 0;
  return new Promise((done) => d.addEventListener("close", () => done(d.returnValue === "cancel" ? "" : d.returnValue), { once: true }));
}
