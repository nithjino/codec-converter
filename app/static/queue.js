// Adding to the queue, and the Queue panel.

async function queue(paths, label, folder = false) {
  if (!$("encoder").value) return toast("There's no working encoder to queue with. Reload the page to check again.");
  const plan = queuePlan(paths, label, folder);
  plan.tm = await queueTonemap(plan);
  if (plan.tm == null) return;
  const watchable = folder && has("watch");
  const choice = await ask({ title: `Queue ${label}?`, ok: "Queue", rows: queueRows(plan), warn: queueWarnings(plan),
    // an older server ignores watch_only and would queue the whole folder: offered only when it says it has it
    text: watchable ? `Queue + watch also queues videos that appear in this folder later, with these same settings and file handling.${has("watch_only") ? " Watch only leaves the videos here now alone and queues just the new ones." : ""} It checks every ${plural(state.watchMinutes, "minute")}; stop it under Watched.` : "",
    choices: watchable ? [...(has("watch_only") ? [["watch_only", "Watch only"]] : []), ["watch", "Queue + watch"]] : [],
    rules: watchable && has("watch_rules") ? {} : undefined });
  if (!choice) return;
  const watch = choice === "watch" || choice === "watch_only", rules = rulesNow();
  toast(`Adding ${label}…`, null, 600000); // a big folder takes a while to list
  try {
    const r = await (await api(watch ? "/api/watches" : "/api/jobs", post({ ...queueRequest(plan),
      ...(watch && has("watch_rules") && { rules }), ...(choice === "watch_only" && { watch_only: true }) }))).json();
    $("toast").hidden = true;
    await queueDone(r, label, choice, rules);
  } catch (e) {
    $("toast").hidden = true;
    ask({ title: "Couldn't queue", text: e.message, cancel: false });
  }
  refreshJobs();
}

// What's about to be queued: the page's settings, and what's known when it's the open video
function queuePlan(paths, label, folder) {
  const s = settings(), output = $("output").value.trim(), del = $("delete-original").checked;
  const open = paths.length === 1 && paths[0] === state.file && !folder ? state.info : null;
  const known = open && state.hdr?.key === qs(s) ? state.hdr : null; // what the server said about it with these very settings
  delete s.tonemap; // the open video's choice: queueTonemap decides for what's queued
  return { paths, label, s, output, del, open, known, enc: state.encoders[s.encoder],
    auto: $("auto-quality").checked && !copying(), rp: ruleParams(),
    // the open video's original stays: its encode would lose some of its HDR, so it's skipped (an older server encodes it)
    keeps: (del || has("hdr_skip")) && known?.losses?.length > 0,
    trash: del && has("trash") && $("trash-original").checked,
    linked: del && has("linked") ? $("linked").value : "follow",
    rename: canRename() && has("rename") && $("rename-output").checked,
    delBad: $("delete-bad-output").checked, thorough: $("thorough-check").checked,
    showHdr: has("tonemap") && (!open || open.hdr) };
}

// Whether to tonemap: always, or the open video's own choice, or asked now for a folder or a video not opened (its HDR is
// known only when it runs). null: cancelled
async function queueTonemap({ open, label, del }) {
  if (hdrMode() === "sdr") return true;
  if (open) return tonemapOn();
  if (presetSdr()) return true;
  if (hdrMode() !== "ask") return false;
  const a = await ask({ title: "HDR videos", ok: "Keep HDR", choices: [["sdr", "Tonemap to SDR"]],
    text: `If any of ${label} is HDR, keep it HDR or tonemap it to SDR? ${tonemapWarn()}${del ? ` ${LOST_HDR}` : ""}` });
  return a ? a === "sdr" : null;
}

function queueRows({ s, enc, auto, rp, output, open, known, tm, showHdr }) {
  const note = ruleNote(rp.rule, rp.gap), report = known?.report;
  return [
    ["Runs on", enc.kind === "copy" ? "Nothing to encode: the video is copied"
      : [el("strong", { textContent: enc.kind === "cpu" ? "CPU" : "GPU" }), `: ${enc.codec} (${s.encoder})${s.preset ? `, preset ${s.preset}` : ""}`]],
    ["Quality", copying() ? "Unchanged" : auto ? `Auto: smallest file that reaches VMAF ${vmafTarget()}${note ? ` (${note})` : ""}` : `q${s.quality}`],
    ["Skips", copying() ? "Files already converted" : auto ? "Files that would shrink by less than 10%" : "Files that would come out bigger"],
    ...(has("mp4") ? [["Format", s.container.toUpperCase()]] : []),
    ["Resolution", s.max_height ? `${s.max_height}p max` : "Same as source"],
    ...(report ? [["HDR", hdrLine(report)]] : !open && has("hdr_report") ? [["HDR", hdrPlan(enc, tm, s.crop || s.max_height)]]
      : showHdr ? [["HDR", tm ? "Tonemapped to SDR" : "Kept"]] : []),
    ...(has("crop") ? [["Black bars", s.crop ? "Cropped, measured per file" : "Kept"]] : []),
    ["Content", { auto: "Detected per file", anime: "Animation", live: "Live action" }[$("content").value]],
    ...(s.grain ? [["Film grain", `Removed and recreated by the player, level ${s.grain}`]] : []),
    ["Audio", s.audio !== "copy" ? `${s.audio === "opus" ? "Opus" : "AAC"}, ${s.kbps} kbps per track`
      : s.container === "mp4" ? "Copied; kinds MP4 can't hold become AAC" : "Copied unchanged"],
    ...(s.add_stereo ? [["Stereo", "A track with clearer dialogue is added to videos that only have surround"]] : []),
    ["Tracks", s.langs ? `${s.langs}, plus untagged tracks, forced subtitles and any file's only audio or subtitle language` : "All audio and subtitles"],
    ["Saved to", output ? `${output}/…` : "Next to the original"],
  ];
}

function queueWarnings({ s, enc, auto, rp, open, known, tm, showHdr, del, keeps, trash, linked, rename, delBad, thorough }) {
  const original = `Originals are ${trash ? `moved to a trash folder for ${$("trash-days").textContent} days` : "deleted"} after each successful encode, and `
    + `${linked === "follow" ? "their hardlinks and symlinks" : "symlinks to them"} elsewhere are pointed at the encoded file.`
    + { follow: "", skip: " Files with other hardlinks are skipped.", wait: " Files with other hardlinks wait until those are gone." }[linked];
  const losesHdr = !open || (known?.losses ?? open.dynamic_hdr ?? []).length > 0;
  return [
    enc.kind === "cpu" && "CPU encoding is much slower: a film can take hours.",
    auto && ruleInfo(rp.rule, rp.gap).warn,
    known?.error && `This video will fail: ${known.error}`,
    ...(known?.report?.notes ?? []),
    tm && showHdr && tonemapWarn(open),
    tm && showHdr && del && LOST_HDR,
    thorough && `Thorough integrity check: ${thoroughWarn(open).replace(/^Adds/, "adds")}`,
    del && !keeps && original,
    rename && !keeps && `Each encode takes its original's name (as .${s.container ?? "mkv"}).${del ? "" : " The original is kept, with -original added to its name."}`,
    has("hdr_skip") && open && (keeps ? `This video will be skipped: the encode would lose its ${known.losses.join(" and ")}.`
      : !known && !copying() && !tm && losesHdr && "This video is skipped if its encode would lose Dolby Vision, HDR10+ or HDR Vivid."),
    !has("hdr_skip") && del && has("hdr_guard") && !copying() && !tm && losesHdr
      && (keeps ? `The original is kept, even with Delete original on, because the encode loses its ${known.losses.join(" and ")}.`
        : "An original is kept when its encode loses Dolby Vision, HDR10+ or HDR Vivid."),
    s.container === "mp4" && del && "MP4 can't hold picture subtitles, subtitle styling, fonts or cover art. An original that has any is kept.",
    delBad && "Encoded files that fail the integrity check are deleted.",
  ].filter(Boolean).join("\n");
}

// The server's JobRequest
function queueRequest({ paths, s, auto, rp, output, del, delBad, thorough, trash, rename, linked, tm }) {
  return { paths, ...s, quality: auto ? null : Number(s.quality), kbps: Number(s.kbps),
    max_height: s.max_height ? Number(s.max_height) : null, auto_target: auto ? vmafTarget() : null, vmaf_rule: rp.rule, vmaf_gap: rp.gap ?? null,
    anime: $("content").value === "auto" ? null : $("content").value === "anime", // null: detected per file
    output: output || null, delete_original: del, delete_bad_output: delBad, thorough_check: thorough, trash, rename, linked,
    tonemap: tm, delete_bigger: !has("delete_bigger") || $("delete-bigger").checked };
}

// Say what was added, and what wasn't
async function queueDone(r, label, choice, rules) {
  const bad = r.bad_names ?? [], many = bad.length > 1; // an older backend sends none
  if (bad.length) await ask({ title: `Skipped ${plural(bad.length, "file")}`, cancel: false,
    text: `${many ? "These names aren't" : "This name isn't"} UTF-8, so the queue can't take ${many ? "them" : "it"}. Rename ${many ? "them" : "it"}, then queue again: ${bad.slice(0, 10).join(", ")}${bad.length > 10 ? ", …" : ""}` });
  const added = r.added.length && plural(r.added.length, "file");
  const encoded = r.already_encoded ? `${plural(r.already_encoded, "file")} already encoded` : "";
  if (choice === "watch" || choice === "watch_only") { // nothing to queue yet is normal for a watch
    toast(`Watching ${label} for new videos${added ? `; queued ${added}`
      : choice === "watch" ? `; videos here${rulesNote(rules) ? " that match" : ""} are queued in a moment` : ""}`);
    refreshWatches();
    if (choice === "watch") setDrawerOpen("queue", true);
  } else if (added) {
    setDrawerOpen("queue", true);
    toast(`Queued ${added}${encoded ? `; ${encoded}` : ""}`);
  } else {
    ask({ title: "Nothing new to queue", text: encoded ? `All of them are already encoded or in the queue (${encoded}).` : "No videos here, or they're already in the queue.", cancel: false });
  }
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
  if (!(await ask({ title: "Restore the original?", text: "The original goes back to its place from the trash, and so do its hardlinks. The encode stays, under its -encoded name.", ok: "Restore" }))) return;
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
    showQueueState(q);
    if (!open) return;
    showSavings(totals);
    if (!dropdownOpen($("queue-filter"))) for (const o of $("queue-filter").options) o.textContent = `${o.textContent.replace(/ \(.*/, "")} (${q.counts[o.value]})`;
    const firstQueued = jobs.find((j) => j.state === "queued");
    const more = +listed.headers.get("X-Total") - jobs.length;
    const rows = jobs.map((j) => [j, j === firstQueued && !search, state.parallel]); // the first match may be far down the line
    if (!jobs.length) rows.push(search ? `No jobs match “${search}”` : QUEUE_EMPTY[show]);
    if (more > 0) rows.push(`and ${more} more; Copy lists them all`);
    syncRows($("jobs"), rows, jobRow);
  } catch { /* server restarting; try again next tick */ }
}

// The switches in Settings, the line under the panel's title, and the count on the Queue button
function showQueueState(q) {
  state.paused = q.paused;
  state.parallel = q.parallel || 1;
  if (document.activeElement !== $("parallel")) $("parallel").value = state.parallel;
  $("gpu-decode").checked = q.gpu_decode !== false;
  $("deinterlace").checked = q.deinterlace === true;
  $("stream-pause").checked = q.stream_pause === true;
  if (document.activeElement !== $("audio-retry")) $("audio-retry").value = q.audio_retry || "off";
  $("queue-pause").textContent = q.paused ? "Resume all" : "Pause all";
  const hold = q.paused && q.reason ? `Paused because ${q.reason}\nRebuild or restart the container, then click Resume all.`
    : q.paused ? "Paused: no new jobs start until you click Resume all. A running job finishes." + (has("quick") ? " Quick converts still run." : "")
    : q.watching ? `Paused while someone is watching on ${q.watching}. It carries on by itself.`
    : !q.in_window ? `Waiting for encode hours (${q.hours.replace(/\d+/g, (h) => `${h.padStart(2, "0")}:00`)})` : "";
  const left = q.left == null ? "" : `About ${fmtLeft(q.left)} left for ${q.left_jobs} job${q.left_jobs > 1 ? "s" : ""}`;
  const away = q.away?.length ? `Jobs on ${q.away.join(" and ")} wait until ${q.away.length > 1 ? "those drives are" : "that drive is"} mounted.` : "";
  $("queue-status").textContent = [hold, away, left].filter(Boolean).join("\n");
  $("queue-status").hidden = !hold && !away && !left;
  const waiting = q.counts.queued + q.counts.running;
  $("queue-count").textContent = !waiting ? "" : q.running_progress != null ? `${waiting} · ${Math.round(q.running_progress * 100)}%` : `${waiting}${hold ? " · waiting" : ""}`;
  $("queue-count").hidden = !waiting;
}

function showSavings({ before, after }) {
  $("savings").hidden = !before && !has("history"); // the history outlives the totals, which Clear and Reset empty
  $("sav-totals").hidden = $("sav-reset").hidden = !before;
  if (!before) return;
  const saved = before - after;
  $("sav-before").textContent = fmtSize(before);
  $("sav-after").textContent = fmtSize(after);
  $("sav-saved").textContent = `${saved < 0 ? "−" : ""}${fmtSize(Math.abs(saved))} (${Math.round((saved / before) * 100)}%)`;
  $("sav-saved").classList.toggle("grew", saved < 0);
}

// "42% · 3.1x · 12 min left", "skipped", or "paused at 42%"
function jobStatus(j) {
  const percent = `${Math.round(j.progress * 100)}%`;
  const status = j.state !== "running" ? j.state
    : j.phase === "measuring" ? (j.step ? `measuring quality, step ${j.step}` : "reading the file")
    : j.phase === "estimating" ? "estimating size"
    : j.phase === "verifying" ? "checking the output decodes"
    : j.phase === "replacing" ? "replacing the original"
    : `${percent}${j.speed ? ` · ${j.speed.toFixed(1)}x` : ""}${j.eta != null ? ` · ${fmtLeft(j.eta)} left` : ""}`;
  if (!j.paused) return status;
  return j.phase === "measuring" || j.phase === "estimating" ? `${status} · pauses when encoding starts` : `paused at ${percent}`;
}

// "hevc_vaapi auto q24 (VMAF 95.3) 1080p"
function jobSettings({ settings: s, vmaf }) {
  const note = ruleNote(s.auto_rule, s.auto_gap);
  const quality = s.fit_bytes ? `under ${s.fit_bytes / 1e6} MB`
    : s.encoder === "copy" ? "video copied"
    : s.auto_target == null ? `q${s.quality}`
    : s.quality == null ? `auto (VMAF ${s.auto_target}${note ? `, ${note}` : ""})`
    : `auto q${s.quality}${vmaf ? ` (VMAF ${vmaf.vmaf.toFixed(1)})` : ""}`;
  return [s.encoder !== "copy" && s.encoder, quality, s.container === "mp4" && "MP4", s.grain && `grain ${s.grain}`,
    s.trim && `${fmtTime(s.trim[0] ?? 0)} to ${s.trim[1] != null ? fmtTime(s.trim[1]) : "end"}`,
    s.max_height && `${s.max_height}p`, s.anime && "animation",
    Array.isArray(s.crop) ? `cropped ${s.crop[0]}×${s.crop[1]}` : s.crop && "crop"].filter(Boolean).join(" ");
}

// "2.10 GB → 479 MB (est. 646 MB) · original deleted"
function jobSizes(j) {
  const sizes = j.state === "done" ? ` → ${fmtSize(j.size_out)}${j.estimate ? ` (est. ${fmtSize(j.estimate)})` : ""}`
    : j.state === "running" && j.est_range ? ` → likely ${fmtRange(...j.est_range)}` : "";
  const original = !j.original_deleted ? (j.renamed ? " · original renamed to -original" : "")
    : j.trashed_until ? ` · original in trash until ${new Date(j.trashed_until * 1000).toLocaleDateString()}` : " · original deleted";
  const links = j.relinked?.length ? `, ${j.relinked.length} link${j.relinked.length > 1 ? "s" : ""} moved to the encode` : "";
  return `${fmtSize(j.size_in)}${sizes}${original}${links}`;
}

// first: next in line; parallel: how many run at once
function jobButtons(j, first, parallel) {
  const button = (textContent, onclick, title = "") => el("button", { textContent, title, onclick });
  const running = j.state === "running";
  return [
    j.state === "done" && has("quick") && button("Download", () => { location.href = `/api/jobs/${j.id}/download`; }),
    j.state === "failed" && button("Retry", () => retry(j.id)),
    j.trashed_until && button("Restore", () => restore(j.id), "Put the original back from the trash; the encode keeps its -encoded name"),
    j.state === "queued" && !first && button("Top", () => moveToTop(j.id), "Start this one next"),
    j.state === "queued" && button("Hold", () => toggleJob(j.id, "hold", true), "Skip this one until you release it; the next job starts instead"),
    j.state === "held" && button("Release", () => toggleJob(j.id, "hold", false), "Put it back in line, in the same place"),
    running && !["verifying", "replacing"].includes(j.phase) && button(j.paused ? "Resume" : "Pause", () => toggleJob(j.id, "pause", !j.paused),
      j.paused ? "Carry on from the same frame" : `Freeze this encode where it is; ${parallel > 1 ? "it keeps its encode slot" : "nothing else runs"} while it's paused`),
    !(running && j.phase === "replacing") && button(["queued", "running", "held"].includes(j.state) ? "Cancel" : "Dismiss", () => removeJob(j.id)),
  ].filter(Boolean);
}

function jobRow(j, first, parallel) {
  return el("li", { className: j.state },
    el("div", { className: "name", textContent: j.quick ? `${shownName(j.src)} (quick convert)` : j.src, title: shownName(j.src) }),
    el("progress", { max: 1, value: j.progress }),
    el("div", { className: "meta" },
      el("span", { textContent: jobStatus(j) }),
      el("span", { textContent: `${jobSettings(j)} · ${jobSizes(j)}`, title: j.relinked?.join("\n") || "" }),
      ...jobButtons(j, first, parallel)),
    j.hdr ? el("div", { className: "hdr-job", textContent: hdrLine(j.hdr), title: j.hdr.notes.join("\n") }) : "",
    j.error ? el("div", { className: "err", textContent: j.error, title: j.error }) : "");
}

$("sav-reset").addEventListener("click", async () => {
  if (!(await ask({ title: "Reset totals?", text: "Before, After and Saved start again from zero. Your files, the queue and the history aren't touched.", ok: "Reset" }))) return;
  act("Couldn't reset", refreshJobs, "/api/totals", { method: "DELETE" });
});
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
