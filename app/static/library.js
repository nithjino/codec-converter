// The Library list on the left: folders, files and the filter.

function filterEntries() {
  const query = $("filter").value.trim().toLowerCase();
  let matches = 0;
  for (const row of $("entries").children) {
    row.hidden = !!query && !row.dataset.name?.includes(query);
    if (!row.hidden) matches++;
  }
  $("no-matches").hidden = matches > 0;
}
$("filter").addEventListener("input", filterEntries);

// The Library dropdown
function showLibraries(names) {
  $("library").replaceChildren(...names.map((n) => el("option", { value: n, textContent: n })));
  if (names.includes(store.library)) $("library").value = store.library;
  if (names.length) return;
  state.browsing = state.cwd = "";
  $("crumbs").hidden = true;
  $("entries").replaceChildren(el("li", { className: "muted", textContent: "No libraries. Add one with the plus above." }));
}

// The library a path is in: the chosen one, else the closest, since one can be inside another
function libraryOf(path) {
  const around = [...$("library").options].map((o) => o.value).filter((n) => `${path}/`.startsWith(`${n}/`));
  return around.includes($("library").value) ? $("library").value : around.sort((a, b) => b.length - a.length)[0] ?? path.split("/")[0];
}

async function browse(path) {
  state.browsing = path;
  $("entries").ariaBusy = "true"; // a sleeping drive takes seconds to answer
  let data;
  try {
    data = await (await api(`/api/browse?${qs({ path })}`)).json();
  } catch (e) {
    if (state.browsing !== path) return;
    toast(`Couldn't open ${path}: ${e.message}`);
    $("entries").ariaBusy = "false";
    if (state.cwd) $("library").value = store.library = state.library; // the list still shows this one
    return;
  }
  if (state.browsing !== path) return; // another folder was clicked meanwhile
  $("entries").ariaBusy = "false";
  $("filter").value = "";
  $("no-matches").hidden = true;
  $("entries").scrollTop = 0;
  state.cwd = data.path;
  scanLabel();
  state.library = libraryOf(data.path);
  const parts = [state.library, ...data.path.slice(state.library.length + 1).split("/").filter(Boolean)]; // its own name can have a slash
  $("crumbs").hidden = parts.length < 2;
  $("crumbs").replaceChildren(
    ...parts.map((p, i) => el("button", { textContent: p, onclick: () => browse(parts.slice(0, i + 1).join("/")) })),
  );
  const join = (n) => (data.path ? `${data.path}/${n}` : n);
  const queueBtn = (p, label, folder = false) => el("button", { className: "q", ariaLabel: `Queue ${label}`, title: `Queue ${label}`, onclick: () => queue([p], label, folder) }, icon("plus"));
  const entry = (name, dir) => {
    const path = join(name);
    const button = el("button", { className: "name", title: name,
      onclick: () => dir ? browse(path) : openFile(path, button) },
      icon(dir ? "folder" : "film"), el("span", { textContent: name }));
    if (!dir && path === state.file) button.setAttribute("aria-current", "true");
    return el("li", { dataset: { name: name.toLowerCase() } }, button);
  };
  $("entries").replaceChildren(
    ...data.dirs.map((d) => {
      const row = entry(d, true);
      row.append(queueBtn(join(d), `folder "${d}"`, true));
      return row;
    }),
    ...data.files.map((f) => {
      const row = entry(f.name, false);
      row.append(el("small", { textContent: fmtSize(f.size) }));
      if (isOutput(f.name)) row.append(el("small", { className: "good", textContent: "encoded" }));
      else if (isOriginal(f.name)) row.append(el("small", { textContent: "original" }));
      else row.append(queueBtn(join(f.name), `"${f.name}"`));
      return row;
    }),
  );
  if (!data.dirs.length && !data.files.length) $("entries").append(el("li", { className: "muted", textContent: "No videos here" }));
  if (!data.dirs.length) return;
  // Folder sizes come separately: walking a big library takes a while, and the list shouldn't wait for it
  const sizes = await api(`/api/sizes?${qs({ path: data.path })}`).then((r) => r.json(), () => ({}));
  if (state.cwd !== data.path) return; // moved on meanwhile
  for (const row of $("entries").children) {
    const size = sizes[row.querySelector("button.name")?.title];
    if (size != null && !row.querySelector("small")) row.querySelector("button.q").before(el("small", { textContent: fmtSize(size) }));
  }
}
