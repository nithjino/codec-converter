// The Encoding panel: what the encode controls mean, HDR, the VMAF rule, what this server can do, presets.

// ---------- HDR ----------
// the screen and browser show HDR, so HDR stills come as HDR10 AVIF; otherwise both are tonemapped to SDR
const hdrScreen = () => has("hdr_preview") && matchMedia("(dynamic-range: high)").matches;
const hdrMode = () => (has("tonemap") ? $("hdr-mode").value : "keep");
// the open file's encode is tonemapped to SDR: always, or chosen for it under Encoding (in Keep or Ask mode)
const tonemapOn = () => !!state.info?.hdr && (hdrMode() === "sdr" || $("hdr-choice").value === "sdr");
const tonemapParam = () => (tonemapOn() ? { tonemap: true } : {});
// Firefox on a Mac shows HDR video but no HDR pictures, and says so only with video-dynamic-range
const hdrVideoScreen = () => matchMedia("(dynamic-range: high), (video-dynamic-range: high)").matches;
const hdrPlay = () => !!state.info?.hdr && !tonemapOn() && has("hdr_motion") && hdrVideoScreen()
  && $("orig-clip").canPlayType('video/webm; codecs="vp09.02.51.10"') !== "";
// how the preview shows an HDR video here, when that isn't simply HDR
function hdrPreviewNote() {
  if (hdrPlay()) return `${hdrScreen() ? "" : "The still frames are shown in SDR, because HDR pictures don't work in this browser. "}Play shows real HDR, which can look washed out or too bright in some browsers. That comes from the browser: the encode isn't affected.`;
  if (hdrScreen()) return "";
  if (tonemapOn() && hdrVideoScreen()) return "The encode will be SDR, so both previews are shown in SDR.";
  return `${hdrVideoScreen() ? "This browser plays HDR video but can't show HDR pictures" : "This screen or browser can't show HDR"}, so both previews are tonemapped to SDR automatically and may not match what an HDR TV shows.`;
}
const stillHdr = () => (state.info?.hdr && hdrScreen() ? { hdr: true } : {});
// what the server says becomes of a file's HDR (ff.hdr_report), as one line: "HDR10+, HDR10 → HDR10"
const hdrLine = (r) => (!r.output ? `${r.source} → can't be encoded` : r.output === r.source ? `${r.source} (kept)` : `${r.source} → ${r.output}`);
const hdrNote = (r) => (!r ? "" : el("span", { className: "hdr-note" }, el("strong", { textContent: hdrLine(r) }),
  ...r.notes.map((n) => el("span", { className: "bad", textContent: n }))));
// the same for a folder or a file not opened, whose HDR is known only when its job runs
function hdrPlan(enc, tm, cut) {
  const skips = has("hdr_skip"); // an older server encodes these without their scene-by-scene data
  if (enc.kind === "copy") return skips ? "Kept. Files with Dolby Vision in a second video track are skipped, because a copy leaves it out."
    : "Kept, apart from Dolby Vision that a file has in a second video track";
  const tools = [state.tonemap, state.tonemap?.also].filter(Boolean);
  const dv5 = tools.some((t) => t.name === "libplacebo") ? "" : " Dolby Vision 5 needs a GPU with Vulkan, so those files fail and stay as they are.";
  if (tm) return `HDR videos tonemapped to SDR.${dv5 ? ` Dolby Vision's own scene data can't be read here, so those come from the picture underneath.${dv5}` : ""}`;
  if (!enc.ten_bit) return "HDR videos stay as they are: this encoder is 8-bit and can't hold HDR. Choose HEVC or AV1, or tonemap them.";
  const noCut = enc.dv ? " Dolby Vision can't be kept with a crop or a lower resolution." : "";
  if (skips) return `HDR10 and HLG are kept. ${enc.dv && !cut ? "So is Dolby Vision 8.1, 8.4, 10.1 and 10.4. Videos with another profile, HDR10+ or HDR Vivid are skipped."
    : `Videos with Dolby Vision, HDR10+ or HDR Vivid are skipped.${noCut}`}`;
  return `HDR10 and HLG are kept. ${enc.dv && !cut ? "So is Dolby Vision 8.1, 8.4, 10.1 and 10.4; other profiles, HDR10+ and HDR Vivid become HDR10 or HLG."
    : `Dolby Vision, HDR10+ and HDR Vivid become HDR10 or HLG.${noCut}`}${dv5}`;
}
const PX_4K = 3840 * 2160;
// seconds of tonemapping for a video, from the speed the tonemapper showed at startup
const tonemapSecs = (secs, w, h, fps, t = state.tonemap) => (secs * (fps || 24) * w * h) / (t.fps4k * PX_4K);
// seconds of a Thorough check: the speed of the last one here, or a guess (about 100 fps of 4K) until one has run
const thoroughSecs = (secs, w, h, fps) => (secs * (fps || 24) * w * h) / (state.thoroughSpeed || 100 * PX_4K);
const forFilm = (f) => `about ${fmtLeft(f(7200, 1920, 1080, 24))} for a 2-hour 1080p film and ${fmtLeft(f(7200, 3840, 2160, 24))} at 4K`;
function tonemapWarn(info) {
  const t = info?.tonemapper ?? state.tonemap; // some HDR needs another tonemapper than the usual one
  const time = info ? `about ${fmtLeft(tonemapSecs(info.duration, info.width, info.height, info.fps, t))} for this video`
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
  keep: "HDR10 and HLG videos stay HDR, and each encode is checked for it. An open HDR video can still be tonemapped under Encoding.",
  ask: "When you open an HDR video, an HDR choice appears under Encoding; queueing a folder or an unopened file asks. Tonemapping makes an SDR version for players and TVs that show HDR too dark or washed out.",
  sdr: "Every HDR video is encoded as SDR, for players and TVs that show HDR too dark or washed out. SDR videos are encoded as usual.",
};
function showHdrMode() {
  const mode = $("hdr-mode").value;
  $("hdr-mode-hint").textContent = HDR_HINT[mode] + (mode === "keep" && has("hdr_report")
    ? ` libx265 and libsvtav1 also keep most Dolby Vision; ${has("hdr_skip") ? "videos whose Dolby Vision, HDR10+ or HDR Vivid would be lost are skipped" : "HDR10+ and HDR Vivid become plain HDR"}. The page says what happens to the open video.` : "");
  const warn = mode === "keep" || !state.tonemap ? "" : [tonemapWarn(), $("delete-original").checked && LOST_HDR].filter(Boolean).join(" ");
  $("hdr-mode-warn").textContent = warn;
  $("hdr-mode-warn").hidden = !warn;
  $("hdr-choice-row").hidden = !(has("tonemap") && state.info?.hdr && mode !== "sdr");
  // null: no tonemapper here can read this file; an older server doesn't say
  const cant = state.info?.tonemapper === null && !!state.info.hdr;
  $("hdr-choice").options[1].disabled = cant;
  const sdr = $("hdr-choice").value === "sdr";
  $("hdr-choice-hint").textContent = sdr ? `The encode can't be turned back into HDR.${$("delete-original").checked ? " The HDR original is deleted after." : ""}`
    : cant ? "This machine can't tonemap this kind of HDR correctly." : "Tonemap if your players show it too dark or washed out.";
  $("hdr-choice-hint").classList.toggle("bad", sdr);
}
function showThorough() {
  $("thorough-warn").hidden = !$("thorough-check").checked;
  $("thorough-warn").textContent = thoroughWarn();
}
const cropOn = () => has("crop") && $("crop").checked;
const cropParam = () => (cropOn() ? { crop: true } : {});

const canGrain = () => has("grain") && !!state.encoders[$("encoder").value]?.grain?.length;

// nothing to sample or score then
const copying = () => $("encoder").value === "copy";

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
  if (canGrain() && $("grain").value !== "0") s.grain = Number($("grain").value);
  if (tonemapOn()) s.tonemap = true;
  if (has("mp4")) s.container = $("container").value;
  if (has("add_stereo") && $("add-stereo").checked) s.add_stereo = true;
  return s;
}

// only what changes the picture: a change to anything else needn't redraw the preview or measure it again
function videoSettings() {
  const { audio, kbps, langs, container, add_stereo, ...video } = settings();
  return video;
}

// not an encode setting: it only decides which quality the recommendation picks and what counts as passing
const vmafTarget = () => {
  const t = $("vmaf-target").valueAsNumber;
  return t >= 50 && t <= 99 ? t : state.defaultTarget;
};
// what must reach the target (see ff.RULES); an older server only knows the default
const vmafRule = () => has("vmaf_rule") ? $("vmaf-rule").value : "both";
const GAP_DEFAULT = 2, GAP_MAX = 20; // ff.FLOOR_GAP, ff.MAX_GAP
// the Average rule's clip allowance: how far below the target the lowest clips may score; null: no limit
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
    warn: "Files come out bigger: one grainy or dark clip pushes the whole file to a higher quality than the rest needs. More files are skipped, because no setting reaches the target or because they're already efficient." };
  if (rule !== "average") return { hint: "Each file's measured clips must average the target, and the lowest fifth of them may average no more than 2 below it, so hard scenes can't hide behind easy ones.", warn: "" };
  if (gap == null) return { hint: "Only the average of the measured clips must reach the target. Files come out smaller.",
    warn: `Easy scenes lift the average, so ${HARD} can score well below the target and look visibly worse than the rest.` };
  const hint = `The measured clips must average the target, and the lowest fifth of them may average no more than ${gap} below it.`;
  if (gap === GAP_DEFAULT) return { hint: `${hint} The same as the recommended rule.`, warn: "" };
  if (gap < GAP_DEFAULT) return { hint, warn: "Stricter than the recommended 2: files come out bigger, and more of them are skipped because no setting reaches the target." };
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
  $("grain-row").hidden = !canGrain();
  document.querySelector(".quality").hidden = document.querySelector(".target").hidden = copying();
  for (const id of ["max-height", "content", "motion"]) $(id).disabled = copying();
  onSettingsChange();
  autoPick();
}

let debounce;
function onSettingsChange() {
  $("grain-hint").hidden = $("grain").value === "0";
  $("quality-val").value = $("quality").value;
  const { value, min, max } = $("quality");
  $("quality").style.setProperty("--fill", `${100 * (value - min) / (max - min || 1)}%`);
  $("kbps-wrap").hidden = $("audio").value === "copy";
  if (state.info) pendingResults();
  clearTimeout(debounce);
  debounce = setTimeout(() => { if (state.t != null) showEncoded(); pollEstimate(); pollScore(); }, 400);
}

// what the page shows only when the server has a feature
const SHOWN_WITH = {
  mp4: ["container-row"], quick: ["quick-open"], goals: ["goal-row"], motion: ["motion"], trash: ["trash-row"], history: ["history-open"],
  add_stereo: ["add-stereo-row"], linked: ["linked-row"], health: ["health-open"], rename: ["rename-row"], crop: ["crop-row"],
  tonemap: ["hdr-mode-row"], delete_bigger: ["delete-bigger-row"], parallel: ["parallel-row"], gpu_decode: ["gpu-decode-row"],
  deinterlace: ["deinterlace-row"], audio_retry: ["audio-retry-row"], vmaf_rule: ["vmaf-rule-row"], anime_model: ["anime-model-row"],
  config: ["prefs-tab-schedule", "prefs-tab-servers", "trash-days-row"],
};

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
  for (const [feature, ids] of Object.entries(SHOWN_WITH)) for (const id of ids) $(id).hidden = !has(feature);
  syncFileOptions();
  $("quick-hours").textContent = caps.quick_hours ?? 24;
  $("logout").hidden = caps.login === false;
  state.watchMinutes = caps.watch_minutes ?? 30;
  showPresets();
  $("trash-days").textContent = caps.trash_days;
  state.tonemap = caps.tonemap;
  state.thoroughSpeed = caps.thorough_speed;
  showHdrMode();
  showThorough();
  state.defaultTarget = caps.vmaf_target;
  refreshWatches();
  $("parallel").replaceChildren(...Array.from({ length: caps.max_parallel || 1 }, (_, i) => el("option", { value: i + 1, textContent: i + 1 })));
  $("vmaf-target").value = store.vmafTarget || caps.vmaf_target;
  $("prefs-tab-video").hidden = !["vmaf_rule", "tonemap", "crop", "deinterlace", "anime_model"].some(has);
  $("prefs-tab-performance").hidden = !["parallel", "gpu_decode"].some(has);
  if ($("prefs").open) refreshAnimeModel();
  if (!caps.encoders.some((e) => e.kind !== "copy")) $("encoder").prepend(el("option", { textContent: "No working encoders found", disabled: true }));
  if ($("encoder").value) onEncoderChange();
}

// ---------- presets ----------
// Built-in ones work for any video or folder, with the first encoder in their list that this machine has. They use
// HEVC before AV1: RX 7000 cards add black rows to 1080p AV1. A saved one is a set of these controls.

const GPU_HEVC = ["hevc_nvenc", "hevc_qsv", "hevc_vaapi", "hevc_videotoolbox", "libx265"];
const BUILT_IN = {
  movies: { name: "Movies and shows", hint: "HEVC at the smallest size that looks the same (VMAF 95). Audio is copied.",
    encoders: GPU_HEVC, auto: true, "vmaf-target": 95, audio: "copy", container: "mkv" },
  smallest: { name: "Movies and shows, smallest files", hint: "Looks the same, about 30% smaller again, but a film can take hours: AV1 on the CPU.",
    encoders: ["libsvtav1", "libx265"], auto: true, "vmaf-target": 95, audio: "copy", container: "mkv" },
  archive: { name: "Best quality", hint: "HEVC closer to the original (VMAF 97), for films you care about. Files are bigger.",
    encoders: GPU_HEVC, auto: true, "vmaf-target": 97, audio: "copy", container: "mkv" },
  saver: { name: "Save space", hint: "HEVC at VMAF 90 with Opus audio. Softer on a big screen, fine on a laptop. Atmos and DTS:X are lost.",
    encoders: GPU_HEVC, auto: true, "vmaf-target": 90, audio: "opus", kbps: 192, container: "mkv" },
  anywhere: { name: "Plays anywhere", hint: "MP4 with H.264 and AAC, up to 1080p, for old TVs, browsers and sharing. HDR becomes SDR.",
    encoders: ["h264_nvenc", "h264_qsv", "h264_vaapi", "h264_videotoolbox", "libx264"], "max-height": 1080, "vmaf-target": 95, audio: "aac", kbps: 256, container: "mp4", sdr: true },
  phone: { name: "Phone or tablet", hint: "Small 720p MP4 with HEVC and AAC, for taking videos with you.",
    encoders: GPU_HEVC, "max-height": 720, "vmaf-target": 95, audio: "aac", kbps: 128, container: "mp4" },
  remux: { name: "Change to MP4 only", hint: "The picture is copied bit for bit, so it takes seconds and loses nothing.",
    encoders: ["copy"], audio: "copy", container: "mp4" },
};
const SAVED = "preset:"; // kept with the other settings, one each; a deleted one is empty
const PRESET_FIELDS = ["encoder", "quality", "preset", "max-height", "audio", "kbps", "container", "vmaf-target", "grain"];
const savedPresets = () => Object.keys(store).filter((k) => k.startsWith(SAVED) && store[k]).map((k) => k.slice(SAVED.length)).sort();
const encoderFor = (p) => p.encoders.find((e) => state.encoders[e]);
const presetSdr = () => has("tonemap") && !!BUILT_IN[$("goal").value]?.sdr; // for folders too, whose HDR isn't known yet

function showPresets(chosen = "") {
  const group = (label, options) => (options.length ? [el("optgroup", { label }, ...options)] : []);
  $("goal").replaceChildren(el("option", { value: "", textContent: "Custom settings" }),
    ...group("Built in", Object.entries(BUILT_IN).filter(([, p]) => encoderFor(p)).map(([k, p]) => el("option", { value: k, textContent: p.name }))),
    ...group("Saved", savedPresets().map((p) => el("option", { value: SAVED + p, textContent: p }))));
  $("goal").value = chosen;
  $("goal-hint").textContent = BUILT_IN[chosen]?.hint ?? "";
  $("preset-delete").hidden = !chosen.startsWith(SAVED);
}

function setControls(values) {
  if (!state.encoders[values.encoder]) return toast(`This machine has no ${values.encoder} encoder.`);
  $("encoder").value = values.encoder;
  $("max-height").value = values["max-height"] ?? "";
  $("auto-quality").checked = values.auto ?? false;
  $("grain").value = values.grain ?? "0";
  if (values["vmaf-target"]) $("vmaf-target").value = values["vmaf-target"];
  if (values.sdr != null && state.info?.hdr) { $("hdr-choice").value = values.sdr ? "sdr" : "keep"; onHdrChange(); }
  onEncoderChange();
  for (const id of ["quality", "preset", "audio", "kbps", "container"]) if (values[id] != null) $(id).value = values[id];
  onSettingsChange();
}

// What the server worked out for one uploaded video, to compare before converting it
function applyGoal(s) {
  setControls({ encoder: s.encoder, audio: s.audio, kbps: s.kbps, container: s.container, "max-height": s.max_height,
    auto: s.auto_target != null, "vmaf-target": s.auto_target, sdr: !!s.tonemap });
}

$("goal").addEventListener("change", () => {
  const key = $("goal").value, p = BUILT_IN[key];
  if (p) setControls({ sdr: false, ...p, encoder: encoderFor(p) });
  else if (key) setControls(JSON.parse(store[key]));
  showPresets(key);
});
// changing anything by hand means it's no longer that preset
$("settings").addEventListener("input", (e) => {
  if (!$("goal-row").contains(e.target) && $("goal").value) showPresets();
});
$("preset-save-open").onclick = () => {
  $("preset-save").hidden = !$("preset-save").hidden;
  if (!$("preset-save").hidden) $("preset-name").focus();
};
function savePreset() {
  const name = $("preset-name").value.trim();
  if (!name) return $("preset-name").focus();
  store[SAVED + name] = JSON.stringify({ ...Object.fromEntries(PRESET_FIELDS.map((id) => [id, $(id).value])), auto: $("auto-quality").checked });
  $("preset-name").value = "";
  $("preset-save").hidden = true;
  showPresets(SAVED + name);
  toast(`Saved “${name}”`);
}
$("preset-save-ok").onclick = savePreset;
onEnter($("preset-name"), $("preset-save-ok"));
$("preset-delete").onclick = async () => {
  const key = $("goal").value;
  if (!(await ask({ title: `Delete the preset “${key.slice(SAVED.length)}”?`, text: "Your settings stay as they are now.", ok: "Delete" }))) return;
  store[key] = "";
  showPresets();
};
