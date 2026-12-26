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
$("trash-original").addEventListener("change", () => { store.trashOriginal = $("trash-original").checked ? "1" : ""; syncFileOptions(); });
$("rename-output").checked = store.renameOutput === "1";
$("rename-output").addEventListener("change", () => { store.renameOutput = $("rename-output").checked ? "1" : ""; });
$("linked").value = ["follow", "skip", "wait"].includes(store.linked) ? store.linked : "follow";
$("linked").addEventListener("change", () => { store.linked = $("linked").value; });
function syncFileOptions() {
  $("linked").disabled = !$("delete-original").checked;
  $("trash-original").disabled = !$("delete-original").checked;
  $("trash-days-set").disabled = !$("delete-original").checked || !$("trash-original").checked;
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
  refreshConfig();
  refreshServers();
});

// The settings the server keeps for itself. Keys and the notification address never come back from it.
const hourOptions = () => Array.from({ length: 24 }, (_, h) => el("option", { value: h, textContent: `${String(h).padStart(2, "0")}:00` }));
$("hours-from").append(...hourOptions());
$("hours-to").append(...hourOptions());
$("hours-from").value = 1;
$("hours-to").value = 8;
$("timezone").append(...Intl.supportedValuesOf("timeZone").map((z) => el("option", { value: z, textContent: z.replaceAll("_", " ") })));

function showConfig(c) {
  state.config = c;
  const hours = c.encode_hours.match(/\d+/g);
  $("hours-on").checked = !!hours;
  $("hours-from").disabled = $("hours-to").disabled = !hours;
  if (hours) [$("hours-from").value, $("hours-to").value] = [Number(hours[0]), hours[1] % 24];
  if (![...$("timezone").options].some((o) => o.value === c.timezone)) $("timezone").append(el("option", { value: c.timezone, textContent: c.timezone }));
  $("timezone").value = c.timezone;
  $("clock").textContent = c.clock;
  $("watch-minutes").value = state.watchMinutes = c.watch_minutes;
  $("trash-days-set").value = $("trash-days").textContent = c.trash_days;
  $("notify-url").placeholder = c.notify ? `Set up, at ${c.notify}` : "Off";
  $("notify-off").hidden = !c.notify;
  showNotifyButton();
}
async function refreshConfig() {
  if (!has("config")) return;
  try {
    showConfig(await (await api("/api/config")).json());
  } catch (e) {
    toast(`Couldn't load settings: ${e.message}`);
  }
}
const saveConfig = async (change) => showConfig(await (await api("/api/config", post(change))).json());
async function changeConfig(change) {
  try {
    await saveConfig(change);
    refreshJobs(); // it may wait for its hours now, or no longer
  } catch (e) {
    ask({ title: "Couldn't change it", text: e.message, cancel: false });
    refreshConfig();
  }
}
const saveHours = () => changeConfig({ encode_hours: $("hours-on").checked ? `${$("hours-from").value}-${$("hours-to").value}` : "" });
for (const id of ["hours-on", "hours-from", "hours-to"]) $(id).addEventListener("change", saveHours);
$("timezone").addEventListener("change", () => changeConfig({ timezone: $("timezone").value }));
for (const [id, key] of [["watch-minutes", "watch_minutes"], ["trash-days-set", "trash_days"]]) {
  $(id).addEventListener("change", () => {
    const { valueAsNumber: n, min, max } = $(id);
    if (n >= min && n <= max) return changeConfig({ [key]: n });
    $(id).value = state.config?.[key] ?? "";
    toast(`Enter a number from ${min} to ${max}`);
  });
}

const showNotifyButton = () => {
  const typed = $("notify-url").value.trim();
  $("notify-save").textContent = typed || !state.config?.notify ? "Save and send a test" : "Send a test";
  $("notify-save").disabled = !typed && !state.config?.notify;
};
$("notify-url").addEventListener("input", showNotifyButton);
const notifyStatus = (text, bad) => { $("notify-status").textContent = text; $("notify-status").className = bad ? "bad" : "good"; };
$("notify-save").addEventListener("click", async () => {
  const url = $("notify-url").value.trim();
  $("notify-save").disabled = true;
  notifyStatus("Sending…");
  let saved = false;
  try {
    if (url) {
      await saveConfig({ notify_url: url });
      saved = true;
      $("notify-url").value = "";
    }
    await api("/api/config/notify-test", { method: "POST" });
    notifyStatus("Sent. Check that the test message arrived.");
  } catch (e) {
    notifyStatus(`${saved ? "Saved, but the test failed" : "That didn't work"}: ${e.message}`, true);
  }
  showNotifyButton();
});
$("notify-off").addEventListener("click", async () => {
  await changeConfig({ notify_url: "" });
  notifyStatus("");
});

// Pressing Enter in a field does what its button does; it would close Settings otherwise
const onEnter = (input, button) => input.addEventListener("keydown", (e) => {
  if (e.key !== "Enter" || e.isComposing) return;
  e.preventDefault();
  button.click();
});
onEnter($("notify-url"), $("notify-save"));
onEnter($("scan-n"), $("scan-queue"));

const serverRows = {};
for (const [name, port, where] of [
  ["Jellyfin", 8096, "In Jellyfin: Dashboard, API Keys."],
  ["Plex", 32400, el("span", {}, "Your ", el("a", { href: "https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/", target: "_blank", rel: "noopener", textContent: "X-Plex-Token" }), ".")],
  ["Sonarr", 8989, "In Sonarr: Settings, General."],
  ["Radarr", 7878, "In Radarr: Settings, General."],
]) {
  const status = el("span", { className: "muted" });
  const url = el("input", { type: "text", inputMode: "url", placeholder: `http://192.168.1.5:${port}`, autocomplete: "off", autocapitalize: "off", spellcheck: false });
  // new-password: otherwise a browser fills in the password for this page, and it would be sent to that server
  const key = el("input", { type: "password", autocomplete: "new-password" });
  const message = el("small", { className: "bad" });
  message.setAttribute("role", "status");
  const connect = el("button", { type: "button", textContent: "Connect" });
  const remove = el("button", { type: "button", textContent: "Disconnect", hidden: true });
  const change = async (opts, doing) => {
    connect.disabled = remove.disabled = true;
    message.textContent = "";
    connect.textContent = doing;
    try {
      await api(`/api/servers/${name}`, opts);
      key.value = "";
      url.value = url.defaultValue = "";
      await refreshServers();
    } catch (e) {
      message.textContent = `Couldn't ${opts.method === "DELETE" ? "disconnect" : "connect"}: ${e.message}`;
    }
    connect.disabled = remove.disabled = false;
    connect.textContent = url.defaultValue ? "Save" : "Connect";
  };
  connect.addEventListener("click", () => change(post({ url: url.value, key: key.value }), "Connecting…"));
  remove.addEventListener("click", () => change({ method: "DELETE" }, "Disconnecting…"));
  onEnter(url, connect);
  onEnter(key, connect);
  serverRows[name] = (s) => {
    status.className = !s.url ? "muted" : s.ok ? "good" : "bad";
    status.textContent = !s.url ? "not connected" : s.ok ? "connected" : s.error;
    if (url.value === url.defaultValue) url.value = s.url; // not over an address being typed
    url.defaultValue = s.url;
    key.placeholder = s.url ? "Saved. Leave blank to keep it" : "";
    remove.hidden = !s.url;
    if (!connect.disabled) connect.textContent = s.url ? "Save" : "Connect";
  };
  $("server-list").append(el("details", {}, el("summary", {}, el("strong", { textContent: name }), " ", status),
    el("div", {}, el("label", { className: "field" }, "Address", url),
      el("label", { className: "field" }, name === "Plex" ? "Token" : "API key", key, el("small", {}, where)),
      el("div", { className: "gap-row" }, connect, remove), message)));
}
async function refreshServers() {
  if (!has("config")) return;
  try {
    const servers = await (await api("/api/servers")).json();
    for (const s of servers) serverRows[s.name](s);
    $("stream-pause-row").hidden = !servers.some((s) => s.url && ["Jellyfin", "Plex"].includes(s.name));
  } catch (e) {
    toast(`Couldn't check the media servers: ${e.message}`);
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
