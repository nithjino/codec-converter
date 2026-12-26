// Adding to the queue, and the Queue panel.



async function queue(paths, label, folder = false) {
  if (!$("encoder").value) return toast("There's no working encoder to queue with. Reload the page to check again.");
  const s = settings();
  delete s.tonemap; // the open video's choice: tm below decides for what's queued
  const auto = $("auto-quality").checked && !copying(), rp = ruleParams();
  const output = $("output").value.trim();
  const del = $("delete-original").checked;
  const delBad = $("delete-bad-output").checked;
  const thorough = $("thorough-check").checked;
  // the open video's own answer, or asked now for a folder or a video not opened (its HDR is known only when it runs)
  const openHdr = paths.length === 1 && paths[0] === state.file && !folder ? state.info : null;
  let tm = hdrMode() === "sdr" || presetSdr();
  if (openHdr && hdrMode() !== "sdr") tm = tonemapOn(); // the open video's own choice, in Keep or Ask mode
  else if (hdrMode() === "ask" && !tm) {
    const a = await ask({ title: "HDR videos", ok: "Keep HDR", choices: [["sdr", "Tonemap to SDR"]],
      text: `If any of ${label} is HDR, keep it HDR or tonemap it to SDR? ${tonemapWarn()}${del ? ` ${LOST_HDR}` : ""}` });
    if (!a) return;
    tm = a === "sdr";
  }
  const showHdr = has("tonemap") && (!openHdr || openHdr.hdr);
  // what the server said about the open video with these very settings
  const known = openHdr && state.hdr?.key === qs(settings()) ? state.hdr : null, report = known?.report;
  const keeps = del && known?.losses?.length > 0; // the open video's original stays: its encode loses some of its HDR
  const trash = del && has("trash") && $("trash-original").checked;
  const linked = del && has("linked") ? $("linked").value : "follow";
  const rename = del && !output && has("rename") && $("rename-output").checked;
  const enc = state.encoders[s.encoder];
  const cpu = enc.kind === "cpu";
  const watchable = folder && has("watch");
  const choice = await ask({ title: `Queue ${label}?`, ok: "Queue", rows: [
    ["Runs on", enc.kind === "copy" ? "Nothing to encode: the video is copied" : [el("strong", { textContent: cpu ? "CPU" : "GPU" }), `: ${enc.codec} (${s.encoder})${s.preset ? `, preset ${s.preset}` : ""}`]],
    ["Quality", copying() ? "Unchanged" : auto ? `Auto: smallest file that reaches VMAF ${vmafTarget()}${ruleNote(rp.rule, rp.gap) ? ` (${ruleNote(rp.rule, rp.gap)})` : ""}` : `q${s.quality}`],
    ["Skips", copying() ? "Files already converted" : auto ? "Files that would shrink by less than 10%" : "Files that would come out bigger"],
    ...(has("mp4") ? [["Format", s.container.toUpperCase()]] : []),
    ["Resolution", s.max_height ? `${s.max_height}p max` : "Same as source"],
    ...(report ? [["HDR", hdrLine(report)]] : !openHdr && has("hdr_report") ? [["HDR", hdrPlan(enc, tm, s.crop || s.max_height)]]
      : showHdr ? [["HDR", tm ? "Tonemapped to SDR" : "Kept"]] : []),
    ...(has("crop") ? [["Black bars", s.crop ? "Cropped, measured per file" : "Kept"]] : []),
    ["Content", { auto: "Detected per file", anime: "Animation", live: "Live action" }[$("content").value]],
    ...(s.grain ? [["Film grain", `Removed and recreated by the player, level ${s.grain}`]] : []),
    ["Audio", s.audio === "copy" ? (s.container === "mp4" ? "Copied; kinds MP4 can't hold become AAC" : "Copied unchanged") : `${s.audio === "opus" ? "Opus" : "AAC"}, ${s.kbps} kbps per track`],
    ...(s.add_stereo ? [["Stereo", "A track with clearer dialogue is added to videos that only have surround"]] : []),
    ["Tracks", s.langs ? `${s.langs}, plus untagged tracks, forced subtitles and any file's only audio or subtitle language` : "All audio and subtitles"],
    ["Saved to", output ? `${output}/…` : "Next to the original"],
  ], warn: [cpu && "CPU encoding is much slower: a film can take hours.",
    auto && ruleInfo(rp.rule, rp.gap).warn,
    known?.error && `This video will fail: ${known.error}`,
    ...(report?.notes ?? []),
    tm && showHdr && tonemapWarn(openHdr),
    tm && showHdr && del && LOST_HDR,
    thorough && `Thorough integrity check: ${thoroughWarn(openHdr).replace(/^Adds/, "adds")}`,
    del && !keeps && `Originals are ${trash ? `moved to a trash folder for ${$("trash-days").textContent} days` : "deleted"} after each successful encode, and ${linked === "follow" ? "their hardlinks and symlinks" : "symlinks to them"} elsewhere are pointed at the encoded file.${{ follow: "", skip: " Files with other hardlinks are skipped.", wait: " Files with other hardlinks wait until those are gone." }[linked]}`,
    rename && !keeps && `Each encode takes its original's name (as .${s.container ?? "mkv"}).`,
    del && has("hdr_guard") && !copying() && !tm && (!openHdr || (known?.losses ?? openHdr.dynamic_hdr ?? []).length > 0) && (keeps ? `The original is kept, even with Delete original on, because the encode loses its ${known.losses.join(" and ")}.`
      : "An original is kept when its encode loses Dolby Vision, HDR10+ or HDR Vivid."),
    s.container === "mp4" && del && "MP4 can't hold picture subtitles, subtitle styling, fonts or cover art. An original that has any is kept.",
    delBad && "Encoded files that fail the integrity check are deleted."]
    .filter(Boolean).join("\n"),
    // an older server ignores watch_only and would queue the whole folder: offered only when it says it has it
    text: watchable ? `Queue + watch also queues videos that appear in this folder later, with these same settings and file handling.${has("watch_only") ? " Watch only leaves the videos here now alone and queues just the new ones." : ""} It checks every ${plural(state.watchMinutes, "minute")}; stop it under Watched.` : "",
    choices: watchable ? [...(has("watch_only") ? [["watch_only", "Watch only"]] : []), ["watch", "Queue + watch"]] : [],
    rules: watchable && has("watch_rules") ? {} : undefined });
  if (!choice) return;
  const watch = choice === "watch" || choice === "watch_only";
  const rules = rulesNow();
  toast(`Adding ${label}…`, null, 600000); // a big folder takes a while to list
  try {
    const r = await (await api(watch ? "/api/watches" : "/api/jobs", post({ paths, ...s, quality: auto ? null : Number(s.quality), kbps: Number(s.kbps),
        max_height: s.max_height ? Number(s.max_height) : null, auto_target: auto ? vmafTarget() : null, vmaf_rule: rp.rule, vmaf_gap: rp.gap ?? null,
        anime: $("content").value === "auto" ? null : $("content").value === "anime", // null: detected per file
        output: output || null, delete_original: del, delete_bad_output: delBad, thorough_check: thorough, trash, rename, linked,
        tonemap: tm, delete_bigger: !has("delete_bigger") || $("delete-bigger").checked,
        ...(watch && has("watch_rules") && { rules }), ...(choice === "watch_only" && { watch_only: true }) }))).json();
    $("toast").hidden = true;
    const bad = r.bad_names ?? []; // an older backend sends none
    if (bad.length) await ask({ title: `Skipped ${plural(bad.length, "file")}`, cancel: false,
      text: `${bad.length > 1 ? "These names aren't" : "This name isn't"} UTF-8, so the queue can't take ${bad.length > 1 ? "them" : "it"}. Rename ${bad.length > 1 ? "them" : "it"}, then queue again: ${bad.slice(0, 10).join(", ")}${bad.length > 10 ? ", …" : ""}` });
    const encoded = r.already_encoded ? `${plural(r.already_encoded, "file")} already encoded` : "";
    if (watch) { toast(`Watching ${label} for new videos${rulesNote(rules) && choice === "watch" ? "; videos here that match are queued in a moment" : ""}${r.added.length ? `; queued ${plural(r.added.length, "file")}` : ""}`); refreshWatches(); }
    if (watch && r.added.length) setQueueOpen(true);
    else if (watch) { /* nothing to queue yet is normal for a watch */ }
    else if (!r.added.length) ask({ title: "Nothing new to queue", text: encoded ? `All of them are already encoded or in the queue (${encoded}).` : "No videos here, or they're already in the queue.", cancel: false });
    else {
      setQueueOpen(true);
      toast(`Queued ${plural(r.added.length, "file")}${encoded ? `; ${encoded}` : ""}`);
    }
  } catch (e) {
    $("toast").hidden = true;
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
    $("queue-status").textContent = [hold, left].filter(Boolean).join("\n");
    $("queue-status").hidden = !hold && !left;
    const waiting = q.counts.queued + q.counts.running;
    $("queue-count").textContent = waiting ? (q.running_progress != null ? `${waiting} · ${Math.round(q.running_progress * 100)}%` : `${waiting}${hold ? " · waiting" : ""}`) : "";
    $("queue-count").hidden = !waiting;
    if (!open) return;
    const { before, after } = totals;
    $("savings").hidden = !before && !has("history"); // the history outlives the totals, which Clear and Reset empty
    $("sav-totals").hidden = $("sav-reset").hidden = !before;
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
          el("span", { textContent: `${js.encoder === "copy" ? "" : `${js.encoder} `}${q}${js.container === "mp4" ? " MP4" : ""}${js.grain ? ` grain ${js.grain}` : ""}${js.trim ? ` ${fmtTime(js.trim[0] ?? 0)} to ${js.trim[1] != null ? fmtTime(js.trim[1]) : "end"}` : ""}${js.max_height ? ` ${js.max_height}p` : ""}${js.anime ? " animation" : ""}${Array.isArray(js.crop) ? ` cropped ${js.crop[0]}×${js.crop[1]}` : js.crop ? " crop" : ""} · ${sizes}${j.original_deleted ? (j.trashed_until ? ` · original in trash until ${new Date(j.trashed_until * 1000).toLocaleDateString()}` : " · original deleted") : ""}${j.relinked?.length ? `, ${j.relinked.length} link${j.relinked.length > 1 ? "s" : ""} moved to the encode` : ""}`, title: j.relinked?.join("\n") || "" }),
          j.state === "done" && has("quick") ? el("button", { textContent: "Download", onclick: () => { location.href = `/api/jobs/${j.id}/download`; } }) : "",
          j.state === "failed" ? el("button", { textContent: "Retry", onclick: () => retry(j.id) }) : "",
          j.trashed_until ? el("button", { textContent: "Restore", title: "Put the original back from the trash; the encode keeps its -encoded name", onclick: () => restore(j.id) }) : "",
          j.state === "queued" && !first ? el("button", { textContent: "Top", title: "Start this one next", onclick: () => moveToTop(j.id) }) : "",
          j.state === "queued" ? el("button", { textContent: "Hold", title: "Skip this one until you release it; the next job starts instead", onclick: () => toggleJob(j.id, "hold", true) }) : "",
          j.state === "held" ? el("button", { textContent: "Release", title: "Put it back in line, in the same place", onclick: () => toggleJob(j.id, "hold", false) }) : "",
          j.state === "running" && !["verifying", "replacing"].includes(j.phase) ? el("button", { textContent: j.paused ? "Resume" : "Pause", title: j.paused ? "Carry on from the same frame" : `Freeze this encode where it is; ${parallel > 1 ? "it keeps its encode slot" : "nothing else runs"} while it's paused`, onclick: () => toggleJob(j.id, "pause", !j.paused) }) : "",
          j.state === "running" && j.phase === "replacing" ? "" : el("button", { textContent: active ? "Cancel" : "Dismiss", onclick: () => removeJob(j.id) })),
        j.hdr ? el("div", { className: "hdr-job", textContent: hdrLine(j.hdr), title: j.hdr.notes.join("\n") }) : "",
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
