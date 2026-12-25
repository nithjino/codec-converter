// The Watched panel.

$("watched-toggle").addEventListener("click", () => setDrawerOpen("watched", !$("watched").classList.contains("open")));
$("watched-close").addEventListener("click", () => { setDrawerOpen("watched", false); $("watched-toggle").focus(); });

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
          el("span", { textContent: `${w.paused ? "Stopped · " : ""}${r.encoder} ${q}${files ? ` · ${files}` : ""} · ${checked} · ${plural(w.added, "file")} queued since` }),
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
