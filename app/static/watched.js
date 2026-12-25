// The Watched panel.

$("watched-toggle").addEventListener("click", () => setDrawerOpen("watched", !$("watched").classList.contains("open")));
$("watched-close").addEventListener("click", () => { setDrawerOpen("watched", false); $("watched-toggle").focus(); });

// Enter in a field would press the dialog's first button, Cancel
$("confirm-rules").addEventListener("keydown", (e) => { if (e.key === "Enter" && e.target.tagName === "INPUT") e.preventDefault(); });
const rulesNow = () => ({ codec: $("rule-codec").value, min_gb: Number($("rule-gb").value), min_days: Number($("rule-days").value) });
const rulesNote = (r) => [{ h264: "H.264", older: "older than HEVC" }[r?.codec], r?.min_gb && `${r.min_gb} GB or more`,
  r?.min_days && `unchanged for ${plural(r.min_days, "day")}`].filter(Boolean).join(", ");

async function editRules(w) {
  if (!(await ask({ title: `Rules for ${w.path}`, ok: "Save", rules: w.rules ?? {},
    text: "Videos already queued stay in the queue. The folder is checked again when you save." }))) return;
  act("Couldn't change the rules", refreshWatches, `/api/watches/${w.id}`, post({ rules: rulesNow() }));
}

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
          el("span", { textContent: `${w.paused ? "Stopped · " : ""}${r.encoder} ${q}${files ? ` · ${files}` : ""}${rulesNote(w.rules) ? ` · only ${rulesNote(w.rules)}` : ""} · ${checked} · ${plural(w.added, "file")} queued since` }),
          has("watch_rules") ? el("button", { type: "button", textContent: "Rules", title: `Choose which videos in ${w.path} are queued`, onclick: () => editRules(w) }) : "",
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
