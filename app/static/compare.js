// Comparing the two sides: the moving preview, zoom, the slider and the phone layout.

// ---------- moving preview ----------
// Both sides as short clips over the stills. The original leads and the encode is nudged to stay on the same frame.

const clips = () => [$("orig-clip"), $("enc-clip")];
let motionTurn = 0;

async function playMotion() {
  const turn = ++motionTurn;
  state.motion = true;
  $("motion").setAttribute("aria-pressed", "true");
  $("motion").lastElementChild.textContent = "Stop";
  const { audio, kbps, langs, container, add_stereo, ...video } = settings();
  const at = { path: state.file, t: state.t, ...(hdrPlay() ? { hdr: true } : {}) };
  const urls = [`/api/clip/original?${qs({ ...at, ...tonemapParam() })}`, `/api/clip/encoded?${qs({ ...at, ...video })}`];
  hideClips();
  const statuses = clips().map((c) => c.nextElementSibling);
  for (const s of statuses) s.textContent = "Making the clip…";
  try {
    const blobs = await Promise.all(urls.map(async (u) => (await api(u)).blob()));
    if (turn !== motionTurn) return;
    await Promise.all(clips().map((c, i) => new Promise((ok, no) => {
      c.oncanplaythrough = ok;
      c.onerror = () => no(new Error("this browser can't play the preview clip"));
      c.src = URL.createObjectURL(blobs[i]);
      c.load();
    })));
    if (turn !== motionTurn) return;
    for (const s of statuses) s.textContent = "";
    for (const c of clips()) c.hidden = false;
    applyView();
    const [lead, follow] = clips();
    const restart = () => { for (const c of clips()) { c.pause(); c.currentTime = 0; } follow.playbackRate = 1; return Promise.all(clips().map((c) => c.play())); };
    lead.onended = follow.onended = restart;
    await restart();
    const keep = () => {
      if (turn !== motionTurn) return;
      const off = lead.currentTime - follow.currentTime;
      if (Math.abs(off) > 0.25) follow.currentTime = lead.currentTime;
      else follow.playbackRate = Math.abs(off) < 0.01 ? 1 : 1 + Math.max(-0.2, Math.min(0.2, off * 3));
      requestAnimationFrame(keep);
    };
    keep();
  } catch (e) {
    if (turn !== motionTurn) return;
    stopMotion();
    toast(`Couldn't play the comparison: ${e.message}`);
  }
}
function hideClips() {
  for (const c of clips()) {
    c.onended = c.onerror = c.oncanplaythrough = null;
    c.pause();
    c.hidden = true;
    if (c.src) URL.revokeObjectURL(c.src);
    c.removeAttribute("src");
  }
}
function stopMotion() {
  motionTurn++;
  if (!state.motion) return;
  state.motion = false;
  hideClips();
  for (const [i, c] of clips().entries()) if (!imgs()[i].classList.contains("loading")) c.nextElementSibling.textContent = "";
  $("motion").setAttribute("aria-pressed", "false");
  $("motion").lastElementChild.textContent = "Play";
}
$("motion").onclick = () => (state.motion ? stopMotion() : playMotion());

// ---------- synced zoom ----------
// Both stills have the same pixel size (downscaled previews are scaled back up server-side),
// so one view {z: pixels per image pixel or null for fit, x/y: image point at panel centre} drives both.

const MAX_ZOOM = 8;
const imgs = () => [$("orig"), $("enc")];
const natural = () => imgs().find((i) => i.naturalWidth) || null;
const fitScale = (frame, img) => Math.min(frame.clientWidth / img.naturalWidth, frame.clientHeight / img.naturalHeight);

function applyView() {
  const ref = natural();
  const { z, x, y } = state.view;
  for (const img of [...imgs(), ...clips()]) {
    const frame = img.parentElement;
    const zoomed = z != null && ref && (img.tagName === "VIDEO" || img.naturalWidth);
    img.classList.toggle("zoomed", !!zoomed);
    img.classList.toggle("pixelated", !!zoomed && z >= 2);
    if (!zoomed) { img.style.cssText = ""; continue; }
    img.style.width = `${ref.naturalWidth}px`;
    img.style.height = `${ref.naturalHeight}px`;
    img.style.transform = `translate(${frame.clientWidth / 2 - x * z}px, ${frame.clientHeight / 2 - y * z}px) scale(${z})`;
  }
  const label = z == null ? "fit" : String(z);
  for (const b of $("zoombar").querySelectorAll("button")) b.setAttribute("aria-pressed", b.dataset.z === label);
}

function setView(z, x, y) {
  const ref = natural();
  if (!ref) return;
  const fit = fitScale(ref.parentElement, ref);
  if (z == null || z <= fit * 1.001) { state.view = { z: null, x: ref.naturalWidth / 2, y: ref.naturalHeight / 2 }; return applyView(); }
  z = Math.min(MAX_ZOOM, z);
  state.view = { z, x: Math.max(0, Math.min(ref.naturalWidth, x)), y: Math.max(0, Math.min(ref.naturalHeight, y)) };
  applyView();
}

// image coordinates under a pointer position inside a frame
function imagePoint(frame, mx, my) {
  const ref = natural();
  const { z, x, y } = state.view;
  if (z != null) return [x + (mx - frame.clientWidth / 2) / z, y + (my - frame.clientHeight / 2) / z];
  const f = fitScale(frame, ref);
  return [(mx - (frame.clientWidth - ref.naturalWidth * f) / 2) / f, (my - (frame.clientHeight - ref.naturalHeight * f) / 2) / f];
}
const currentZ = (frame) => state.view.z ?? fitScale(frame, natural());

for (const frame of document.querySelectorAll(".frame")) {
  frame.addEventListener("wheel", (e) => {
    if (!natural() || !e.deltaY) return; // a sideways scroll isn't a zoom
    e.preventDefault();
    const r = frame.getBoundingClientRect(), mx = e.clientX - r.left, my = e.clientY - r.top;
    const [px, py] = imagePoint(frame, mx, my);
    const z = currentZ(frame) * (e.deltaY < 0 ? 1.25 : 0.8);
    setView(z, px - (mx - frame.clientWidth / 2) / Math.min(z, MAX_ZOOM), py - (my - frame.clientHeight / 2) / Math.min(z, MAX_ZOOM));
  }, { passive: false });

  frame.addEventListener("dblclick", (e) => {
    if (!natural()) return;
    const r = frame.getBoundingClientRect();
    const [px, py] = imagePoint(frame, e.clientX - r.left, e.clientY - r.top);
    setView(state.view.z == null ? 1 : null, px, py);
  });

  let drag = null;
  frame.addEventListener("pointerdown", (e) => {
    if (state.view.z == null || e.button !== 0 || e.target === $("split")) return;
    e.preventDefault(); // otherwise the browser starts dragging the <img> itself and cancels our pointer events
    drag = { sx: e.clientX, sy: e.clientY, x: state.view.x, y: state.view.y };
    frame.setPointerCapture(e.pointerId);
    frame.classList.add("dragging");
  });
  frame.addEventListener("pointermove", (e) => {
    if (!drag) return;
    const z = state.view.z;
    setView(z, drag.x - (e.clientX - drag.sx) / z, drag.y - (e.clientY - drag.sy) / z);
  });
  const end = () => { drag = null; frame.classList.remove("dragging"); };
  frame.addEventListener("pointerup", end);
  frame.addEventListener("pointercancel", end);

  frame.addEventListener("keydown", (e) => {
    if (!natural() || e.target !== frame) return; // keys on the compare slider move the slider, not the view
    const { z, x, y } = state.view, step = 60 / (z ?? 1);
    const keys = {
      ArrowLeft: () => setView(z, x - step, y), ArrowRight: () => setView(z, x + step, y),
      ArrowUp: () => setView(z, x, y - step), ArrowDown: () => setView(z, x, y + step),
      "+": () => setView(currentZ(frame) * 1.25, x, y), "=": () => setView(currentZ(frame) * 1.25, x, y),
      "-": () => setView(currentZ(frame) * 0.8, x, y), 0: () => setView(null),
    };
    if (keys[e.key] && (z != null || !e.key.startsWith("Arrow"))) { e.preventDefault(); keys[e.key](); }
  });
}

$("zoombar").addEventListener("click", (e) => {
  const z = e.target.dataset?.z;
  if (!z || !natural()) return;
  const ref = natural();
  const keep = state.view.z != null;
  setView(z === "fit" ? null : Number(z), keep ? state.view.x : ref.naturalWidth / 2, keep ? state.view.y : ref.naturalHeight / 2);
});
new ResizeObserver(applyView).observe($("panels"));

// Keep one set of inputs and live results as the workspace switches between phone tabs.
const compact = matchMedia("(max-width: 1000px)");
function layoutControls() {
  const pane = compact.matches && state.info && document.body.dataset.pane;
  const quality = document.querySelector(".quality");
  if (pane === "preview") $("shots").after(quality);
  else $("preset-wrap").after(quality);
  if (pane === "encoding") $("settings").before($("results"));
  else $("preview").querySelector(".file-head").after($("results"));
}
compact.addEventListener("change", layoutControls);

function showPane(pane) {
  document.body.dataset.pane = pane;
  layoutControls();
  for (const b of $("mobile-nav").querySelectorAll("button")) b.setAttribute("aria-pressed", b.dataset.pane === pane);
}
for (const b of $("mobile-nav").querySelectorAll("button")) b.onclick = () => showPane(b.dataset.pane);
$("expand").onclick = () => {
  const expanded = document.body.classList.toggle("expanded");
  $("expand").setAttribute("aria-pressed", expanded);
  $("expand").title = expanded ? "Restore workspace" : "Expand preview";
  $("expand").ariaLabel = $("expand").title;
};

// Stacked: original above the encode. Slider: the encode drawn over the original, revealed right of the handle.
function setCompare(mode) {
  store.compare = mode;
  $("panels").classList.toggle("compare", mode === "slider");
  for (const b of $("viewbar").querySelectorAll("button")) b.setAttribute("aria-pressed", b.dataset.view === mode);
  applyView();
}
$("viewbar").addEventListener("click", (e) => e.target.dataset?.view && setCompare(e.target.dataset.view));
$("split").addEventListener("input", () => $("panels").style.setProperty("--split", `${$("split").value}%`));
setCompare(store.compare || "slider");
