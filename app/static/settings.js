// What happens when a control changes, and the Settings window.

closeOnBackdrop($("prefs")); // settings save as they change, so closing loses nothing

$("encoder").addEventListener("change", onEncoderChange);
for (const id of ["quality", "preset", "audio", "kbps", "max-height", "content", "grain"]) $(id).addEventListener("input", onSettingsChange);
$("settings").addEventListener("submit", (e) => e.preventDefault()); // Enter in the target box would reload the page
let targetDebounce;
$("vmaf-target").addEventListener("input", () => {
  if ($("vmaf-target").valueAsNumber !== vmafTarget()) return; // ignore half-typed or out-of-range values
  store.vmafTarget = vmafTarget();
  clearTimeout(targetDebounce);
  targetDebounce = setTimeout(() => { if (state.info) { autoPick(); showRecommendation(); pollScore(); } }, 500);
});
for (const id of ["preset", "max-height", "content", "grain"]) $(id).addEventListener("input", autoPick);
$("container").value = store.container === "mp4" ? "mp4" : "mkv";
$("container").addEventListener("input", () => { store.container = $("container").value; onSettingsChange(); });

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
  if (!(await ask({ title: "Reset totals?", text: "Before, After and Saved start again from zero. Your files, the queue and the history aren't touched.", ok: "Reset" }))) return;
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
$("linked").value = ["follow", "skip", "wait"].includes(store.linked) ? store.linked : "follow";
$("linked").addEventListener("change", () => { store.linked = $("linked").value; });
function syncFileOptions() {
  $("linked").disabled = !$("delete-original").checked;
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
$("add-stereo").checked = store.addStereo === "1";
$("add-stereo").addEventListener("change", () => { store.addStereo = $("add-stereo").checked ? "1" : ""; pollEstimate(); });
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
  refreshServers();
});

async function refreshServers() {
  if (!has("servers")) return;
  const show = (...rows) => $("server-list").replaceChildren(...rows);
  if (!$("server-list").children.length) show(el("li", { className: "muted", textContent: "Checking…" }));
  try {
    const servers = await (await api("/api/servers")).json();
    show(...servers.map((s) => el("li", {}, el("strong", { textContent: s.name }), " ",
      el("span", { className: s.ok ? "good" : "bad", textContent: s.ok ? "connected" : s.error }))));
    if (!servers.length) show(el("li", { className: "muted", textContent: "None set up." }));
  } catch (e) {
    show(el("li", { className: "bad", textContent: e.message }));
  }
}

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
$("stream-pause").addEventListener("change", () => {
  act("Couldn't change it", refreshJobs, "/api/queue", post({ stream_pause: $("stream-pause").checked }));
});
$("audio-retry").addEventListener("change", () => {
  act("Couldn't change it", refreshJobs, "/api/queue", post({ audio_retry: $("audio-retry").value }));
});
$("anime-model").addEventListener("change", () => {
  act("Couldn't change it", refreshAnimeModel, "/api/anime-model", post({ on: $("anime-model").checked }));
});
