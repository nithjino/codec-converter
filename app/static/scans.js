// The savings finder, the health check, and the Scans panel.

// Scans queue on the server and run one at a time; this page lists them in the Scans panel and shows one in #scan.

const isHealth = (s) => s?.kind === "health"; // an older server sends no kind
const scanOf = (path, health = false) => state.scans.find((x) => x.path === path && isHealth(x) === health);

function scanText(s) {
  return s.state === "running" ? (s.of ? `Checked ${s.step.toLocaleString()} of ${plural(s.of, "video")}${s.bad ? `, ${s.bad} damaged` : ""}` : "Listing videos…")
    : s.state === "queued" ? "Waiting for the scan ahead of it"
    : s.state === "failed" ? `Scan failed: ${s.error}`
    : isHealth(s) ? `${plural(s.total, "video")} checked, ${s.bad ? `${s.bad} damaged` : "no damage found"}`
    : !s.total ? "No videos to encode" : `${plural(s.total, "video")} · ≈ −${fmtSize(s.saving)}`;
}

function scanLabel() {
  const s = scanOf(state.cwd);
  $("scan-open-label").textContent = s?.state === "running" && s.of ? `Checking ${s.step}/${s.of}…`
    : s?.state === "running" || s?.state === "queued" ? "Scan queued" : s?.state === "done" ? "Savings ready" : "Find savings";
}

async function addScan(path, more = {}) {
  try {
    const s = await (await api("/api/scans", post({ path, ...more }))).json();
    state.scans = [...state.scans.filter((x) => x.path !== s.path || isHealth(x) !== isHealth(s)), s]; // a fresh scan replaces the folder's old one
    showScan(s.id);
    refreshScans();
  } catch (e) {
    ask({ title: "Couldn't start the scan", text: e.message, cancel: false });
  }
}

async function askHealth(path) {
  const how = await ask({ title: `Check ${path} for damage?`, ok: "Quick check", choices: [["all", "Every frame"]],
    text: "Quick check reads each video through and decodes 20 short parts of it. Every frame decodes all of it: that misses nothing, but takes minutes per film, so days for a large library. Nothing is changed. It runs beside the queue and gives way to encodes." });
  if (how) addScan(path, { kind: "health", every_frame: how === "all" });
}

async function removeScan(s) {
  if (s.state === "running" && !(await ask({ title: `Stop scanning ${s.path}?`, text: isHealth(s) ? "Checking again starts from the beginning." : "What it has checked so far is kept, so scanning again is quicker.", ok: "Stop scan" }))) return;
  act("Couldn't remove it", refreshScans, `/api/scans/${s.id}`, { method: "DELETE" });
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
    if (was && was.state !== "done" && s.state === "done" && state.scanShown !== s.id) toast(isHealth(s) ? `${s.path}: ${scanText(s)}` : `Savings ready for ${s.path}`, () => showScan(s.id));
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
      el("span", { textContent: isHealth(s) ? `health check ${s.state}` : s.state }),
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
  $("scan-title").textContent = isHealth(s) ? `Damaged videos in ${s.path}` : `Biggest likely savings in ${s.path}`;
  $("scan-progress").hidden = s.state !== "running";
  $("scan-progress").value = s.of ? s.step / s.of : 0;
  $("scan-top").hidden = $("scan-queue").hidden = !done || isHealth(s);
  $("scan-again").textContent = isHealth(s) ? "Check again" : "Scan again";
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

// a video's path inside the scanned folder; whole when the folder only has a link to it
const scanName = (path, folder) => (path.startsWith(`${folder}/`) ? path.slice(folder.length + 1) : path);

function renderScanList() {
  const { path: folder, result: { files, groups, total, unreadable } } = state.scanResult;
  if (isHealth(state.scanResult)) {
    $("scan-view").hidden = true;
    $("scan-status").textContent = `${plural(total, "video")} checked${state.scanResult.every_frame ? ", every frame" : " quickly"}${unreadable ? `; ${unreadable} moved or couldn't be read` : ""}. ${files.length
      ? "These have errors, listed as ffmpeg reports them. Some still play with a glitch. For a clean one, get a new copy." : "No damage found."}`;
    $("scan-list").replaceChildren(...files.map((f) => el("li", {},
      el("span", { className: "name", textContent: scanName(f.path, folder), title: f.path }),
      el("small", { className: "bad", textContent: f.error }))));
    return;
  }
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
      el("button", { type: "button", textContent: "Queue", onclick: () => queue([g.path], `"${g.name}"`, !isVideo(g.path)) })))
    : files.map((f) => el("li", {},
      el("span", { className: "name", textContent: scanName(f.path, folder), title: f.path }),
      el("small", { textContent: `${codecName(f.codec)} · ${f.width}×${f.height} · ${fmtRate(f.bitrate)} · ${fmtSize(f.size)}` }),
      saving(f),
      el("button", { type: "button", textContent: "Queue", onclick: () => queue([f.path], `"${f.path.split("/").pop()}"`) })))));
}

$("scan-open").addEventListener("click", () => {
  if (!state.cwd) return;
  const s = scanOf(state.cwd);
  s ? showScan(s.id) : addScan(state.cwd);
});
$("health-open").addEventListener("click", () => {
  if (!state.cwd) return;
  const s = scanOf(state.cwd, true);
  s ? showScan(s.id) : askHealth(state.cwd);
});
$("scan-again").addEventListener("click", () => {
  const s = state.scans.find((x) => x.id === state.scanShown);
  if (isHealth(s)) askHealth(s.path);
  else if (s) addScan(s.path);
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

closeOnBackdrop($("scan"));

$("scan").addEventListener("close", () => {
  const s = state.scans.find((x) => x.id === state.scanShown);
  state.scanShown = null;
  if (s?.state === "running" || s?.state === "queued") toast("Still scanning. Follow it in Scans.", () => setDrawerOpen("scans", true));
});
$("scans-toggle").addEventListener("click", () => setDrawerOpen("scans", !$("scans").classList.contains("open")));
$("scans-close").addEventListener("click", () => { setDrawerOpen("scans", false); $("scans-toggle").focus(); });

$("scans-clear").addEventListener("click", async () => {
  const which = await ask({
    title: "Clear scans?",
    text: "Done removes finished and failed scans; Queued removes the ones waiting to start; All but running keeps only the scan in progress.",
    ok: "Clear done", choices: [["queued", "Queued"], ["all", "All but running"]],
  });
  if (!which) return;
  act("Couldn't clear", refreshScans, `/api/scans?which=${which === "ok" ? "done" : which}`, { method: "DELETE" });
});
