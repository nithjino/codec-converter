// Quick convert, and dropping a video on the page.

// "1:02:03.5", "2:03" or "3.5" in seconds; null when empty, NaN when it isn't a time
function parseTime(text) {
  if (!text.trim()) return null;
  if (!/^(\d+:){0,2}\d+(\.\d+)?$/.test(text.trim())) return NaN;
  return text.trim().split(":").reduce((total, part) => total * 60 + Number(part), 0);
}
// {start, end} from Quick convert's trim, without what's empty; marks a field that isn't a time
function quickTrim() {
  const [start, end] = ["quick-start", "quick-end"].map((id) => {
    const t = parseTime($(id).value);
    $(id).setCustomValidity(Number.isNaN(t) ? "Write a time like 1:30" : "");
    return t || null;
  });
  return { ...(start != null && { start }), ...(end != null && { end }) };
}
for (const id of ["quick-start", "quick-end"])
  $(id).addEventListener("input", () => $(id).setCustomValidity("")); // else a corrected time stays refused

// One video at a time: {path, name, info, job}. Closing the dialog leaves an upload or a conversion running.

const GOALS = {
  play: ["Plays anywhere", "MP4 with H.264 and AAC, up to 1080p."],
  small: ["Smaller, looks the same", "MP4 with HEVC, at the smallest size that reaches the target quality. Plays on most devices since 2016."],
  size: ["Fit a size limit", "For chats and email. The resolution is lowered when that looks better."],
  mp4: ["Change to MP4 only", "The picture is copied bit for bit, so it takes seconds and loses nothing."],
};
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
  $("quick-meta").textContent = [fmtSize(info.size), fmtTime(info.duration), `${info.width} × ${info.height}`, codecName(info.video_codec), ...(info.hdr_formats ?? [info.hdr && "HDR"])].filter(Boolean).join("  ·  ");
  const goals = Object.entries(GOALS).filter(([g]) => g !== "size" || has("fit"));
  const first = goals.find(([g]) => !info.goals[g].error)?.[0];
  $("quick-goal-list").replaceChildren(...goals.map(([g, [title, about]]) => el("label", {},
    el("input", { type: "radio", name: "quick-goal", value: g, checked: g === first, disabled: !!info.goals[g].error }),
    el("span", {}, title, el("small", { textContent: info.goals[g].error ?? (g === "play" && info.goals.play.encoder === "copy" ? "This video's picture already does, so it's copied, not re-encoded." : about) }), hdrNote(info.goals[g].hdr)))));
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
  const trim = goal === "mp4" ? {} : quickTrim();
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
$("quick-file").accept = ["video/*", ...VIDEO_EXTS.map((x) => `.${x}`)].join();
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
  applyGoal(state.info.goals[goal]);
  showPresets();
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
