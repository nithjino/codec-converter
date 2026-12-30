// The numbers above the preview: estimated size, VMAF, and the quality Auto picks.

function metric(label, value, note, className = "") {
  return el("div", { className: "metric" }, el("small", { textContent: label }),
    el("strong", { textContent: value, className }), el("small", { textContent: note }));
}

function pendingResults() {
  $("estimate").replaceChildren(metric("Estimated size", "Estimating…", `Source ${fmtSize(state.info.size)}`),
    metric("Savings", "—", "Awaiting estimate"));
  pendingScore();
}

function pendingScore() {
  $("score").replaceChildren(metric("Avg. VMAF", "Measuring…", `Target ${vmafTarget()}`));
  if (copying()) $("score").replaceChildren(metric("Quality", "Unchanged", "The video is copied"));
}

async function pollEstimate() {
  clearTimeout(state.estTimer);
  if (!state.file || !state.info || !$("encoder").value || state.autoBusy) return;
  const file = state.file, info = state.info, key = qs(settings());
  let est;
  try {
    est = await (await api(`/api/estimate?${qs({ path: file, ...settings() })}`)).json();
  } catch (e) {
    if (file !== state.file || info !== state.info || key !== qs(settings())) return;
    state.hdr = info.hdr && { key, error: e.message };
    $("estimate").replaceChildren(el("span", { className: "bad", textContent: `Estimate failed: ${e.message}` }));
    return;
  }
  if (file !== state.file || info !== state.info || key !== qs(settings())) return;
  state.hdr = est.hdr && { key, report: est.hdr, losses: est.hdr_losses }; // for the queue's confirmation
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
    hdrNote(est.hdr),
    est.dropped?.length ? el("div", { className: "bad", textContent: `Encodes leave out this video's ${est.dropped.join(" and ")}.${$("delete-original").checked ? " So its original is kept, even with Delete original on." : ""}` }) : "",
    !est.hdr && est.hdr_losses?.length ? el("div", { className: "bad", textContent: `An encode can't keep this video's ${est.hdr_losses.join(" and ")}.` }) : "", // an older server
    est.hdr_losses?.length && has("hdr_skip") ? el("div", { className: "bad", textContent: `The queue skips this video, because the encode would lose its ${est.hdr_losses.join(" and ")}.` })
      : est.hdr_losses?.length && $("delete-original").checked ? el("div", { className: "bad", textContent: `The original is kept, even with Delete original on, because the encode loses its ${est.hdr_losses.join(" and ")}.` }) : "",
    est.padded ? el("div", { className: "bad", textContent: `This GPU's AV1 encoder outputs ${est.padded[0]}×${est.padded[1]} with black rows under the picture. HEVC keeps the exact size.` }) : "",
  );
  updateDetailsEstimate(est, partial);
  if (est.done < est.of && !est.error) state.estTimer = setTimeout(pollEstimate, 1000);
}

// VMAF of the current video settings, so different settings can be compared
async function pollScore() {
  clearTimeout(state.scoreTimer);
  if (!state.file || !state.info || !$("encoder").value) return;
  if (state.autoBusy || copying()) { pendingScore(); return showLowest(); }
  const file = state.file, key = qs(videoSettings()), target = vmafTarget(), rule = qs(ruleParams());
  const current = () => file === state.file && key === qs(videoSettings()) && target === vmafTarget() && rule === qs(ruleParams());
  let t;
  try {
    t = await (await api(`/api/score?${qs({ path: file, ...videoSettings(), target, ...ruleParams() })}`)).json();
  } catch (e) {
    if (current()) {
      showLowest();
      $("score").textContent = `Quality score failed: ${e.message}`;
    }
    return;
  }
  if (!current()) return;
  showLowest(t.worst_at);
  if (t.error) return $("score").replaceChildren(el("span", { className: "bad", textContent: `Quality score failed: ${t.error}` }));
  if (!t.result) {
    $("score").replaceChildren(metric("Avg. VMAF", "Measuring…", `Clip ${t.step || 1} of ${t.clips}`));
    state.scoreTimer = setTimeout(pollScore, 1500);
    return;
  }
  const r = t.result, ok = t.passes;
  const score = metric("Avg. VMAF", r.vmaf.toFixed(1), `Lowest clip ${r.worst.toFixed(1)}`);
  score.querySelector("strong").append(el("span", { className: ok ? "good" : "bad",
    textContent: `${ok ? "Meets" : "Below"} ${t.target} target${ruleNote(t.rule, t.gap) ? ` (${ruleNote(t.rule, t.gap)})` : ""}` }));
  if (t.worst_at != null) score.lastElementChild.replaceChildren(el("button", { className: "text", title: "Show this clip's frame",
    textContent: `Lowest clip ${r.worst.toFixed(1)}`, onclick: () => { showPane("preview"); selectShot(state.info.lowest); } }));
  $("score").replaceChildren(score);
}

// Auto quality: the slider follows what a queued job would pick for the open file, so the preview,
// size estimate and VMAF line all show what the queue will actually do.
const autoParams = () => {
  const { encoder, preset, max_height, anime, grain } = settings();
  return { path: state.file, encoder, preset, anime, target: vmafTarget(), ...ruleParams(), ...tonemapParam(), ...(max_height ? { max_height } : {}), ...(grain ? { grain } : {}), ...cropParam() };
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
  if (!on || copying() || !state.file || !state.info || !$("encoder").value) return state.autoBusy ? autoDone("") : ($("auto-status").textContent = "");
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
    $("auto-status").textContent = t.step ? `measuring… step ${t.step}` : "reading the file…"; // before step 1 it sizes up the audio
    state.autoTimer = setTimeout(autoPick, 2000);
    return;
  }
  if (t.result.quality == null) return autoDone(`nothing reaches VMAF ${t.target}`);
  $("quality").value = t.result.quality;
  autoDone(`q${t.result.quality} for this file`);
}
