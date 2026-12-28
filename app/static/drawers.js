// The side panels: Queue, Scans and Watched. Opening one closes the others.

// [toggle button, close button, refresh] of each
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
for (const [id, [toggle, close]] of Object.entries(DRAWERS)) {
  $(toggle).addEventListener("click", () => setDrawerOpen(id, !$(id).classList.contains("open")));
  $(close).addEventListener("click", () => { setDrawerOpen(id, false); $(toggle).focus(); });
}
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
