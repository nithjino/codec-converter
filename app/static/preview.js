// The open video: its details, the recommendation, and the original and encoded stills.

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
  $("queue-file-wrap").hidden = isOutput(path) || (isOriginal(path) && !isUpload(path)) || !$("encoder").value;
  $("queue-file").lastChild.textContent = isUpload(path) ? " Back to quick convert" : " Add to queue";
  state.view = { z: null, x: 0, y: 0 };
  for (const f of document.querySelectorAll(".frame")) {
    f.style.aspectRatio = `${info.width} / ${info.height}`;
    f.classList.toggle("upright", info.height > info.width);
  }
  for (const o of $("max-height").options) o.disabled = o.value !== "" && Number(o.value) >= Math.min(info.width, info.height);
  $("content").value = "auto";
  $("hdr-choice").value = presetSdr() ? "sdr" : "keep"; // asked again for each HDR video
  showHdrMode();
  $("content").options[0].textContent = `Auto (${$("content").options[info.anime ? 1 : 2].textContent})`; // same words as the options
  const name = shownName(path).split("/").pop();
  $("fileinfo").textContent = name;
  $("fileinfo").title = name;
  $("full-name").textContent = shownName(path);
  $("file-meta").textContent = [codecName(info.video_codec), `${info.width} × ${info.height}`,
    ...(info.hdr_formats ?? [info.hdr && "HDR", ...(info.dynamic_hdr ?? [])]), info.fps && `${info.fps} fps`, fmtTime(info.duration)].filter(Boolean).join("  ·  ");
  pendingResults();
  $("results").hidden = !$("encoder").value;
  layoutControls();
  showDetails(info);
  autoPick(); // before the others: they wait while it measures
  showRecommendation();
  $("shots").replaceChildren(...info.times.map(shot));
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
  $("details-video").textContent = [codecName(info.video_codec), info.ten_bit ? "10-bit" : "8-bit", ...(info.hdr_formats ?? [info.hdr && "HDR"]),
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
    showPresets(); // these are no longer the chosen preset's settings
    $("encoder").value = rec.encoder;
    onEncoderChange();
    $("quality").value = rec.quality;
    if (rec.preset) $("preset").value = rec.preset;
    $("max-height").value = rec.max_height || "";
    $("content").value = "auto"; // the recommendation used the detected content
    $("grain").value = "0";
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
      status(t.step ? `Measuring ${t.clips} clips${e.kind === "cpu" ? " on CPU" : ""} · step ${t.step}…` : "Reading the file…");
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
      `Measured on this file: VMAF ${res.vmaf.toFixed(1)} average, ${res.worst.toFixed(1)} on the worst clip (target ${t.target}${t.floor == null ? ", average only" : t.floor >= t.target ? " on every clip" : `, lowest fifth at least ${t.floor}`}) → ≈ ${fmtSize(t.estimate.total)} `,
      el("span", { className: pct >= 10 ? "good" : "bad", textContent: `(${pct >= 0 ? "−" : "+"}${Math.abs(pct)}%)` }),
    );
  };
  status("Measuring quality on clips from this file…");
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

const shot = (t) => el("li", {},
  el("button", { onclick: () => selectShot(t), dataset: { t } },
    el("img", { loading: "lazy", alt: "", src: `/api/still/original?${qs({ path: state.file, t, thumb: true })}` }),
    el("span", { textContent: fmtTime(t) })));

function showPosition() {
  const { times } = state.info, index = times.indexOf(state.t);
  $("previous").disabled = index === 0;
  $("next").disabled = index === times.length - 1;
  $("frame-count").textContent = `${index + 1} / ${times.length}`;
}

// Mark the frame from the lowest-scoring clip. at: its time; none while it isn't known.
// Up to an hour it's an extra frame at the front of the strip; in a longer video it's in time order, added if needed.
function showLowest(at) {
  const { info } = state, strip = $("shots"), front = info.duration <= 3600;
  info.shots ??= info.times; // the evenly spread ones, always there
  at = info.shots.find((t) => Math.abs(t - at) < 0.01) ?? at ?? null;
  if (front && info.shots.includes(at)) at += 0.001; // frames are told apart by time, and this one is extra
  if (at === (info.lowest ?? null)) return;
  info.lowest = at;
  // the frame being viewed stays, so changing a setting compares the same picture
  const extra = [at, state.t].filter((t) => t != null && !info.shots.includes(t));
  info.times = [...new Set([...extra, ...info.shots])];
  if (!front) info.times.sort((a, b) => a - b);
  for (const li of [...strip.children]) {
    li.querySelector(".lowest")?.remove();
    if (!info.times.includes(Number(li.firstChild.dataset.t))) li.remove();
  }
  if (at != null) {
    const after = front ? strip.firstElementChild : [...strip.children].find((li) => Number(li.firstChild.dataset.t) >= at);
    const li = Number(after?.firstChild.dataset.t) === at ? after : shot(at);
    if (li !== after) strip.insertBefore(li, after ?? null);
    li.firstChild.append(el("span", { className: "lowest", textContent: "Lowest VMAF" }));
  }
  showPosition();
}

function selectShot(t) {
  state.t = t;
  showPosition();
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
  if (copying()) {
    $("enc-label").textContent = "the same picture, copied";
    $("warning").hidden = true;
    return loadImg($("enc"), $("orig").dataset.want);
  }
  $("enc-label").textContent = `${e.codec} q${s.quality}${e.presets.length ? " · " + s.preset : ""}${s.max_height ? ` · ${s.max_height}p` : ""}${s.anime ? " · animation" : ""}${s.grain ? ` · grain ${s.grain}` : ""}${!s.crop ? "" : state.info.crop ? ` · cropped to ${state.info.crop[0]}×${state.info.crop[1]}` : " · no black bars"}`;
  const eight = state.info.ten_bit && !e.ten_bit && !s.tonemap;
  const warn = [
    eight && !(state.info.hdr && has("hdr_report")) && (state.info.hdr ? `This source is HDR; ${s.encoder} only does 8-bit, so it can't hold HDR and refuses this video. Choose HEVC or AV1${has("tonemap") ? ", or tonemap it to SDR" : ""}.`
      : `This source is 10-bit; ${s.encoder} only does 8-bit, so banding may appear. Prefer HEVC or AV1.`),
    s.tonemap && state.tonemap && tonemapWarn(state.info),
    state.info.hdr && hdrPreviewNote(),
  ].filter(Boolean).join(" ");
  $("warning").hidden = !warn;
  $("warning").textContent = warn;
  loadImg($("enc"), `/api/still/encoded?${qs({ path: state.file, t: state.t, ...videoSettings(), ...stillHdr() })}`);
  if (state.motion) playMotion(); // the same moment again, with the new settings or at the new frame
}
