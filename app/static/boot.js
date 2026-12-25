// Loaded last: opens the page and keeps it up to date.

$("library").addEventListener("change", () => { store.library = $("library").value; browse($("library").value); });
loadCaps().then(() => $("library").value && browse($("library").value))
  .catch((e) => ask({ title: "Couldn't load the page", text: `${e.message}. Reload to try again.`, cancel: false }));
// The next refresh waits for the last one, so a slow server never gets a pile of them; a hidden tab doesn't ask at all
const tick = () => Promise.all(document.hidden ? [] : [refreshJobs(), refreshScans()]).finally(() => setTimeout(tick, 2000));
tick();
