"""Starts the app: the web server, the background threads, the page's own settings and the preview cache's cleanup.

Each feature has its own file here, and README.md says which. A feature's web addresses are on its router."""
import json
import os
import re
import shutil
import threading
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import ffmpeg as ff
from . import library, login, preview, queue, quick, scans, servers, watch, worker


@asynccontextmanager
async def lifespan(_app):
    if library.LOGIN and not (library.APP_USER and library.APP_PASSWORD):  # fail closed: no login only when it's asked for
        raise RuntimeError("APP_USER and APP_PASSWORD must be set (or LOGIN=off, to use the app without signing in)")
    if library.API_TOKEN and len(library.API_TOKEN) < 16:  # guessable: nothing slows down wrong tries at it
        raise RuntimeError("API_TOKEN must be at least 16 characters, for example from: openssl rand -hex 24")
    library.available[:] = [*ff.detect_encoders(), "copy"]
    ff.options.TONEMAP = ff.detect_tonemapper()
    ff.options.AVIF_STILLS = ff.detect_avif()
    queue.in_window(0, library.ENCODE_HOURS)  # a malformed ENCODE_HOURS fails at startup, not in the worker
    if not 1 <= library.PARALLEL_JOBS <= library.MAX_PARALLEL:
        raise RuntimeError(f"PARALLEL_JOBS must be 1 to {library.MAX_PARALLEL}")
    if library.NOTIFY_URL and not re.match(r"https?://", library.NOTIFY_URL):
        raise RuntimeError("NOTIFY_URL must start with http:// or https://")
    for name, (url, key) in library.SERVERS.items():
        if not re.match(r"https?://", url) or not key:
            raise RuntimeError(f"{name.upper()}_URL must start with http:// or https://, and {name.upper()}_KEY must be set")
    queue._load_jobs()
    queue._load_totals()
    scans._load_scans()
    with suppress(FileNotFoundError, ValueError):  # none yet, or corrupt: the page's defaults
        prefs.update(json.loads(library.PREFS_FILE.read_text()))
    threading.Thread(target=_prune_loop, daemon=True).start()  # after the loads: it saves the queue, trash and watches
    for _ in range(library.MAX_PARALLEL):  # idle ones wait; queue_state["parallel"] says how many may run
        threading.Thread(target=worker._worker, daemon=True).start()
    for kind in ("savings", "health"):
        threading.Thread(target=scans._scan_worker, args=(kind,), daemon=True).start()
    threading.Thread(target=watch._watch_loop, daemon=True).start()
    if servers.PLAYERS:
        threading.Thread(target=worker._stream_loop, daemon=True).start()
    yield


app = FastAPI(lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1000)  # the queue list polled every 2 s: 1.5 MB -> ~20 KB
app.middleware("http")(login.require_login)
for feature in (login, preview, scans, queue, quick, servers, watch):
    app.include_router(feature.router)


@app.exception_handler(ValueError)
async def _bad_request(_req: Request, e: ValueError):
    return JSONResponse({"detail": str(e)}, status_code=400)


@app.exception_handler(RuntimeError)
async def _ffmpeg_failed(_req: Request, e: RuntimeError):
    return JSONResponse({"detail": str(e)}, status_code=500)


# ---------- preview cache ----------
# One folder per source file. Pruned at startup and hourly: folders unused for a week go, then the
# least recently used ones until the cache is under CACHE_MAX_GB. Folders used in the last hour stay.

CACHE_MAX_BYTES = float(os.environ.get("CACHE_MAX_GB", "5")) * 1024**3


def prune_cache(now: float | None = None):
    now = now or time.time()
    if not library.CACHE_ROOT.is_dir():
        return
    # ages first: deleting anything below would bump a folder's mtime and make it look freshly used
    dirs = [(now - d.stat().st_mtime, d) for d in library.CACHE_ROOT.iterdir() if d.is_dir() and d not in (library.ANIME_MODEL_DIR, library.QUICK_DIR)]
    for _, d in dirs:
        for f in d.rglob("*.mkv"):  # sample clips left by a crash (normally deleted right away)
            if now - f.stat().st_mtime > 3600:
                f.unlink(missing_ok=True)
    kept = []
    for age, d in dirs:
        if age > 7 * 86400:
            shutil.rmtree(d, ignore_errors=True)
        else:
            kept.append((age, sum(f.stat().st_size for f in d.rglob("*") if f.is_file()), d))
    total = sum(size for _, size, _ in kept)
    for age, size, d in sorted(kept, reverse=True):  # oldest first
        if total <= CACHE_MAX_BYTES or age < 3600:
            break
        shutil.rmtree(d, ignore_errors=True)
        total -= size


def _prune_loop():
    while True:
        # apart, so a preview file vanishing mid-scan never holds up the trash
        for task in (prune_cache, queue.purge_trash, queue.release_unlinked, quick.purge_quick):
            try:
                task()
            except Exception as e:  # noqa: BLE001 - logged; the loop must keep running, so it's tried again next hour
                print(f"{task.__name__} failed: {e}", flush=True)
        time.sleep(3600)


# ---------- what the page needs to know, and its settings ----------

@app.get("/api/capabilities")
def capabilities():
    return {"encoders": [{"name": n, **ff.ENCODERS[n]} for n in library.available],
            "max_heights": ff.MAX_HEIGHTS, "libraries": library.libraries(),
            "vmaf_target": ff.VMAF_TARGET, "tune_clips": ff.TUNE_CLIPS, "trash_days": library.TRASH_DAYS,
            # {"name", "label", "fps4k"}: the tonemapper found at startup and its measured speed; None: none works
            "tonemap": ff.options.TONEMAP,
            # pixels per second a Thorough check decoded on this machine; None: not measured yet
            "thorough_speed": queue.queue_state.get("thorough_speed"),
            # what this backend supports: the page is served live from the checkout, so it may be newer than the API
            "features": ["rename", "trash", "watch", "crop", "anime_model", "parallel", "gpu_decode", "deinterlace", "audio_retry", "watch_only", "watch_pause", "vmaf_rule", "delete_bigger", "prefs_merge", "clear_keeps_trash",
                         "mp4", "quick", "goals", "hdr_guard", "history", "grain", "add_stereo", "health", "watch_rules", "linked", "servers", *(["stream_pause"] if servers.PLAYERS else []),
                         *(["fit", "motion"] if "libx264" in library.available else []),
                         *(["tonemap"] if ff.options.TONEMAP else []), *(["hdr_preview"] if ff.options.AVIF_STILLS else [])], "max_parallel": library.MAX_PARALLEL,
            "login": library.LOGIN, "quick_hours": library.QUICK_HOURS, "watch_minutes": watch.WATCH_MINUTES}


prefs: dict[str, str] = {}
_prefs_lock = threading.Lock()


@app.get("/api/prefs.js")
def get_prefs():
    """The page's settings as a script it loads before its other ones, so they're there before anything reads them."""
    return Response(f"window.PREFS = {json.dumps(prefs)};", media_type="text/javascript",
                    headers={"Cache-Control": "no-cache"})


@app.put("/api/prefs")
def put_prefs(new: dict[str, str]):
    if len(new) > 100 or any(len(k) > 50 or len(v) > 2000 for k, v in new.items()):
        raise HTTPException(400, "too many or too long settings")
    with _prefs_lock:  # held for the write too: two saves must not share the tmp file
        prefs.update(new)  # the page sends only what changed, so a page left open can't undo another device's changes
        try:
            library.CACHE_ROOT.mkdir(parents=True, exist_ok=True)
            tmp = library.PREFS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(prefs))
            tmp.replace(library.PREFS_FILE)
        except OSError as e:  # disk full etc.: kept in memory until the next save
            raise HTTPException(500, f"saving settings failed: {e}") from e
    return {"ok": True}


@app.get("/api/anime-model")
def anime_model():
    return library.detector.status


@app.post("/api/anime-model")
def set_anime_model(req: queue.Toggle):
    """Turn the local animation detector on (download and set up in the background) or off (delete it)."""
    try:
        if req.on:
            library.detector.turn_on()
        else:
            library.detector.turn_off()
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return library.detector.status


app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="static")
