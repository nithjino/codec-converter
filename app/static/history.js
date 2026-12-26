// Space saved over time and by library, opened from the Queue panel.

const DAY = 864e5;
const dayMs = (d) => Date.parse(`${d}T00:00Z`); // days are kept in UTC here, so a clock change never makes one 23 hours long
const dateText = (ms, more) => new Date(ms).toLocaleDateString(undefined, { timeZone: "UTC", ...more });
const savedText = (r) => `${r.before < r.after ? "−" : ""}${fmtSize(Math.abs(r.before - r.after))}`;
const addTo = (r, [files, before, after]) => { r.files += files; r.before += before; r.after += after; };

// One column a day up to a month, a week up to about seven months, then a month
function historyPeriods(days, today) {
  const dates = Object.keys(days).map(dayMs);
  const end = Math.max(today, ...dates), start = Math.min(end - 13 * DAY, ...dates), n = (end - start) / DAY + 1;
  const unit = n <= 31 ? "day" : n <= 217 ? "week" : "month";
  const startOf = (ms) => {
    const d = new Date(ms);
    return unit === "day" ? ms : unit === "week" ? ms - ((d.getUTCDay() + 6) % 7) * DAY : Date.UTC(d.getUTCFullYear(), d.getUTCMonth());
  };
  const periods = new Map();
  for (let ms = start; ms <= end; ms += DAY) {
    const at = startOf(ms);
    if (!periods.has(at)) periods.set(at, { at, files: 0, before: 0, after: 0,
      short: dateText(at, unit === "month" ? { month: "short", year: "2-digit" } : { day: "numeric", month: "short" }),
      name: unit === "month" ? dateText(at, { month: "long", year: "numeric" }) : `${unit === "week" ? "Week of " : ""}${dateText(at, { day: "numeric", month: "long", year: "numeric" })}` });
  }
  for (const [day, libs] of Object.entries(days)) for (const e of Object.values(libs)) addTo(periods.get(startOf(dayMs(day))), e);
  return [...periods.values()];
}

// Gridline values up to max: 1, 2 or 5 times a power of ten, of the unit fmtSize shows
function historyTicks(max) {
  let unit = 1;
  while (max / unit >= 1024) unit *= 1024;
  const rough = max / unit / 4, ten = 10 ** Math.floor(Math.log10(rough));
  const step = Math.max(unit > 1 ? 0 : 1, [1, 2, 5, 10].find((m) => m * ten >= rough) * ten) * unit;
  return Array.from({ length: Math.ceil(max / step) }, (_, i) => (i + 1) * step);
}

function historyTable(table, first, rows) {
  table.replaceChildren(
    el("thead", {}, el("tr", {}, ...[first, "Files", "Before", "After", "Saved"].map((t) => el("th", { scope: "col", textContent: t })))),
    el("tbody", {}, ...rows.map((r) => el("tr", {}, el("th", { scope: "row", textContent: r.name }),
      ...[r.files ? r.files.toLocaleString() : "—", fmtSize(r.before), fmtSize(r.after), savedText(r)].map((t) => el("td", { textContent: t }))))));
}

function showHistory(data) {
  const { earlier = {}, ...days } = data, libs = {}, all = { files: 0, before: 0, after: 0 }, old = { files: 0, before: 0, after: 0 };
  for (const e of Object.values(earlier)) addTo(old, e);
  for (const day of Object.values(data)) {
    for (const [name, e] of Object.entries(day)) {
      addTo(libs[name] ??= { name: name || "Not recorded", files: 0, before: 0, after: 0 }, e);
      addTo(all, e);
    }
  }
  const say = (r, when) => $("history-readout").replaceChildren(el("strong", { textContent: savedText(r) }),
    ` ${when}${r.files ? `, from ${plural(r.files, "file")}` : ""}`);
  const total = () => (all.before ? say(all, "in all") : $("history-readout").replaceChildren("No finished encodes yet."));
  total();
  const now = new Date(), dated = Object.keys(days).length > 0;
  const periods = dated ? historyPeriods(days, Date.UTC(now.getFullYear(), now.getMonth(), now.getDate())) : [];
  const ticks = dated ? historyTicks(Math.max(1, ...periods.map((p) => p.before - p.after))) : [];
  const top = ticks.at(-1), every = Math.ceil(periods.length / (innerWidth <= 600 ? 4 : 7));
  $("history-chart").replaceChildren(
    ...ticks.map((t) => el("div", { className: "tick", style: `bottom:${(t / top) * 100}%` }, el("span", { textContent: fmtSize(t).replace(/\.0+ /, " ") }))),
    ...periods.map((p, i) => {
      const b = el("button", { type: "button" }, el("i", { style: `height:${(Math.max(0, p.before - p.after) / top) * 100}%` }),
        (periods.length - 1 - i) % every ? "" : el("span", { textContent: p.short })); // counted from the newest, which always has its label
      b.setAttribute("aria-label", `${p.name}: ${savedText(p)}, ${plural(p.files, "file")}`);
      b.onpointerenter = b.onfocus = () => say(p, `· ${p.name}`);
      b.onpointerleave = b.onblur = total;
      return b;
    }));
  $("history-note").hidden = !old.before;
  $("history-note").textContent = dated ? `${savedText(old)} was saved before dates were kept, so it isn't in the chart.`
    : "All of this was saved before dates were kept. The chart starts with the next finished encode.";
  historyTable($("history-libraries"), "Library", Object.values(libs).sort((a, b) => (b.before - b.after) - (a.before - a.after)));
  $("history-libraries").hidden = !all.before;
  $("history-more").hidden = !dated;
  historyTable($("history-periods"), "When", periods.filter((p) => p.before).reverse());
}

$("history-open").addEventListener("click", async () => {
  try {
    showHistory(await (await api("/api/history")).json());
    $("history").showModal();
  } catch (e) {
    ask({ title: "Couldn't load the history", text: e.message, cancel: false });
  }
});
closeOnBackdrop($("history"));
