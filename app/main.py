"""Web API + encode queue."""
import base64
import binascii
import collections
import itertools
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Literal, get_args
from urllib.parse import parse_qs

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.requests import ClientDisconnect

from . import detect
from . import ffmpeg as ff

MEDIA_ROOT = Path(os.environ.get("MEDIA_ROOT", "/media")).resolve()
# Top-level folders of MEDIA_ROOT offered as libraries; empty = all of them. Nothing outside these is reachable.
LIBRARIES = [x.strip() for x in os.environ.get("LIBRARIES", "").split(",") if x.strip()]
ENCODED_SUFFIX = "-encoded"
CACHE_ROOT = Path(os.environ.get("CACHE_ROOT", "/cache")).resolve()
JOBS_FILE = CACHE_ROOT / "jobs.json"  # a file, so the weekly cache-folder cleanup never touches it
TOTALS_FILE = CACHE_ROOT / "totals.json"  # all-time sizes of finished encodes: dismissing a job keeps them
QUEUE_FILE = CACHE_ROOT / "queue.json"  # paused or not, so a pause survives a restart
SCANS_FILE = CACHE_ROOT / "scans.json"  # the savings finder's scan list and per-file probe cache
PREFS_FILE = CACHE_ROOT / "prefs.json"  # the page's settings, so they survive rebuilds and follow you across devices
WATCHES_FILE = CACHE_ROOT / "watches.json"  # watched folders, their queue settings and the files already seen
TRASH_FILE = CACHE_ROOT / "trash.json"  # originals moved to a trash folder, and when each is purged
# Opt-in per job: deleted originals wait this long in a hidden folder on their own drive, so they can be restored
TRASH_DAYS = float(os.environ.get("TRASH_DAYS") or 7)
TRASH_DIR = ".codec-converter-trash"
# Hours the queue may start jobs, like "1-8" (01:00-07:59) or "22-6" (past midnight); empty: any time
ENCODE_HOURS = os.environ.get("ENCODE_HOURS", "").strip()
# Jobs that run at once until it's changed in Settings. AMD RX 7000 cards have two encode engines: 2 there gives
# ~1.8x the throughput; a third gains nothing, and CPU encoders gain nothing from more than 1
PARALLEL_JOBS = int(os.environ.get("PARALLEL_JOBS") or 1)
MAX_PARALLEL = 4
# Where to send "queue finished" / "encode failed" messages: an ntfy topic, Discord webhook or Gotify URL; empty: off
NOTIFY_URL = os.environ.get("NOTIFY_URL", "").strip()
# The opt-in local animation detector's packages and model, set up from Settings; never pruned
ANIME_MODEL_DIR = CACHE_ROOT / "anime-model"
APP_USER = os.environ.get("APP_USER", "")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
# "off": no sign-in page, so anyone who can reach the port can use the app. Anything else keeps it, typos included
LOGIN = os.environ.get("LOGIN", "").strip().lower() != "off"
# For scripts, phone shortcuts, Sonarr and Radarr: sent as a Bearer token, an X-Api-Key header or a Basic password
API_TOKEN = os.environ.get("API_TOKEN", "").strip()
# Files dropped on the page to convert and download, each in its own folder; jobs and the page call them @quick/...
QUICK = "@quick/"
QUICK_DIR = CACHE_ROOT / "quick"
QUICK_HOURS = 24

available: list[str] = []
detector = detect.Detector(ANIME_MODEL_DIR)


@asynccontextmanager
async def lifespan(_app):
    if LOGIN and not (APP_USER and APP_PASSWORD):  # fail closed: no login only when it's asked for
        raise RuntimeError("APP_USER and APP_PASSWORD must be set (or LOGIN=off, to use the app without signing in)")
    if API_TOKEN and len(API_TOKEN) < 16:  # guessable: nothing slows down wrong tries at it
        raise RuntimeError("API_TOKEN must be at least 16 characters, for example from: openssl rand -hex 24")
    available[:] = [*ff.detect_encoders(), "copy"]
    ff.TONEMAP = ff.detect_tonemapper()
    ff.AVIF_STILLS = ff.detect_avif()
    in_window(0, ENCODE_HOURS)  # a malformed ENCODE_HOURS fails at startup, not in the worker
    if not 1 <= PARALLEL_JOBS <= MAX_PARALLEL:
        raise RuntimeError(f"PARALLEL_JOBS must be 1 to {MAX_PARALLEL}")
    if NOTIFY_URL and not re.match(r"https?://", NOTIFY_URL):
        raise RuntimeError("NOTIFY_URL must start with http:// or https://")
    _load_jobs()
    _load_totals()
    _load_scans()
    with suppress(FileNotFoundError, ValueError):  # none yet, or corrupt: the page's defaults
        prefs.update(json.loads(PREFS_FILE.read_text()))
    threading.Thread(target=_prune_loop, daemon=True).start()  # after the loads: it saves the queue, trash and watches
    for _ in range(MAX_PARALLEL):  # idle ones wait; queue_state["parallel"] says how many may run
        threading.Thread(target=_worker, daemon=True).start()
    threading.Thread(target=_scan_worker, daemon=True).start()
    threading.Thread(target=_watch_loop, daemon=True).start()
    yield


app = FastAPI(lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1000)  # the queue list polled every 2 s: 1.5 MB -> ~20 KB


# ---------- login ----------
# Form login -> random session token in an HttpOnly cookie. Sessions live in memory, so a restart
# signs everyone out. SameSite=Lax keeps other sites from POSTing/DELETEing with the cookie.

SESSION_COOKIE = "cc_session"
SESSION_TTL = 30 * 86400
_sessions: dict[str, float] = {}
_failed_logins: list[float] = []
LOGIN_PAGE = (Path(__file__).parent / "login.html").read_text()
LOGIN_ERRORS = {1: "Wrong username or password.", 2: "Too many attempts. Wait a minute and try again."}


def _credentials_ok(user: str, password: str) -> bool:
    # both compared in constant time, no short-circuit, so timing doesn't reveal which part was wrong
    ok_user = secrets.compare_digest(user.encode(), APP_USER.encode())
    ok_password = secrets.compare_digest(password.encode(), APP_PASSWORD.encode())
    return ok_user & ok_password


def _token_ok(request: Request) -> bool:
    if not API_TOKEN or not request.url.path.startswith("/api/"):
        return False
    kind, _, value = request.headers.get("authorization", "").partition(" ")
    if kind.lower() == "basic":
        try:
            value = base64.b64decode(value).decode().partition(":")[2]
        except (binascii.Error, UnicodeDecodeError):
            return False
    return secrets.compare_digest((value or request.headers.get("x-api-key", "")).encode(), API_TOKEN.encode())


def _from_our_page(request: Request) -> bool:
    """With no login there's no cookie to keep other websites out: a page elsewhere, open in a browser on this network,
    could send changes here. Browsers say where such a request comes from; scripts and apps say nothing."""
    origin = request.headers.get("origin")
    return (request.method in ("GET", "HEAD") or not origin
            or request.headers.get("sec-fetch-site") == "same-origin"  # over HTTPS, where a proxy may have changed Host
            # shortcut: a site whose DNS is switched to this address passes (DNS rebinding); a list of allowed hosts stops it
            or urllib.parse.urlsplit(origin).netloc == request.headers.get("host"))


def _signed_in(request: Request) -> bool:
    if not LOGIN:
        return _from_our_page(request)
    token = request.cookies.get(SESSION_COOKIE, "")
    expires = _sessions.get(token)
    if expires and expires < time.time():
        _sessions.pop(token, None)
        return False
    return expires is not None


@app.middleware("http")
async def require_login(request: Request, call_next):
    """Everything except the login page needs a session: page, API calls and images."""
    if request.url.path in ("/login", "/favicon.svg") or _signed_in(request) or _token_ok(request):
        r = await call_next(request)
        if not request.url.path.startswith("/api/"):  # page, app.js, css: revalidate each load, never run stale code
            r.headers["Cache-Control"] = "no-cache"
        return r
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": "login required"}, status_code=401)
    return RedirectResponse("/login", status_code=303)


@app.get("/login")
def login_page(request: Request, error: int = 0):
    if _signed_in(request):
        return RedirectResponse("/", status_code=303)
    msg = LOGIN_ERRORS.get(error, "")
    return HTMLResponse(LOGIN_PAGE.replace("{{error}}", msg).replace("{{error_hidden}}", "" if msg else "hidden"))


@app.post("/login")
async def login(request: Request):
    now = time.time()
    _failed_logins[:] = [t for t in _failed_logins if now - t < 60]
    if len(_failed_logins) >= 10:  # crude brute-force brake: 10 wrong tries a minute, then wait
        return RedirectResponse("/login?error=2", status_code=303)
    body = b""
    async for chunk in request.stream():  # capped while reading: a chunked body has no Content-Length to check
        body += chunk
        if len(body) > 4096:
            return RedirectResponse("/login?error=1", status_code=303)
    form = parse_qs(body.decode(errors="replace"))
    if not _credentials_ok(form.get("username", [""])[0], form.get("password", [""])[0]):
        _failed_logins.append(now)
        return RedirectResponse("/login?error=1", status_code=303)
    token = secrets.token_urlsafe(32)
    _sessions[token] = now + SESSION_TTL
    r = RedirectResponse("/", status_code=303)
    r.set_cookie(SESSION_COOKIE, token, max_age=SESSION_TTL, httponly=True, samesite="lax")
    return r


@app.post("/logout")
def logout(request: Request):
    _sessions.pop(request.cookies.get(SESSION_COOKIE, ""), None)
    r = RedirectResponse("/login", status_code=303)
    r.delete_cookie(SESSION_COOKIE)
    return r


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
    if not CACHE_ROOT.is_dir():
        return
    # ages first: deleting anything below would bump a folder's mtime and make it look freshly used
    dirs = [(now - d.stat().st_mtime, d) for d in CACHE_ROOT.iterdir() if d.is_dir() and d not in (ANIME_MODEL_DIR, QUICK_DIR)]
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
        for task in (prune_cache, purge_trash, purge_quick):  # apart, so a preview file vanishing mid-scan never holds up the trash
            try:
                task()
            except Exception as e:  # noqa: BLE001 - logged; the loop must keep running, so it's tried again next hour
                print(f"{task.__name__} failed: {e}", flush=True)
        time.sleep(3600)


def libraries(root: Path = MEDIA_ROOT, names: list[str] | None = None) -> list[str]:
    names = LIBRARIES if names is None else names
    if not names:
        names = sorted(c.name for c in root.iterdir() if c.is_dir() and not c.name.startswith("."))
    return [n for n in names if "/" not in n and (root / n).is_dir()]


def _in_library(p: Path, root: Path = MEDIA_ROOT, names: list[str] | None = None) -> bool:
    return p.is_relative_to(root) and any(p.is_relative_to((root / n).resolve()) for n in libraries(root, names))


def safe_path(rel: str, root: Path = MEDIA_ROOT, names: list[str] | None = None) -> Path:
    """Resolve a browser-supplied path; it must stay inside one library (blocks .., symlink escapes
    and the other drives that share the mount), or be a quick convert's own file."""
    if rel.startswith(QUICK):
        p = media(rel).resolve()
        if not p.is_relative_to(QUICK_DIR) or len(p.relative_to(QUICK_DIR).parts) != 2:
            raise HTTPException(403, "path outside the media libraries")
        if not p.is_file():
            raise HTTPException(404, "that upload is gone: they are kept for a day")
        return p
    p = (root / rel.lstrip("/")).resolve()
    if not _in_library(p, root, names):
        raise HTTPException(403, "path outside the media libraries")
    if not p.exists():
        raise HTTPException(404, "not found")
    return p


def rel(p: Path) -> str:
    if p.is_relative_to(QUICK_DIR):
        return f"{QUICK}{p.relative_to(QUICK_DIR)}"
    return str(p.relative_to(MEDIA_ROOT))


def media(path: str) -> Path:
    """The file a job's or the page's path stands for: rel's reverse."""
    return QUICK_DIR / path.removeprefix(QUICK) if path.startswith(QUICK) else MEDIA_ROOT / path


def encoded_path(src: Path, ext: str = ".mkv", trim=None) -> Path:
    """Output sits next to the original: Movie (2009).mkv -> Movie (2009)-encoded.mkv. A trim's name says which part."""
    part = "" if not trim else "-" + "-".join("end" if t is None else f"{t:g}s" for t in (trim[0] or 0, trim[1]))
    return src.with_name(src.stem + part + ENCODED_SUFFIX + ext)


_probe_cache: dict[str, dict] = {}


def load(rel_path: str):
    src = safe_path(rel_path)
    if not src.is_file():
        raise HTTPException(400, "not a file")
    key = ff.file_key(src)
    if key not in _probe_cache:
        _probe_cache[key] = ff.probe(src)
    cache = CACHE_ROOT / key
    if cache.exists():
        os.utime(cache)  # mark as recently used so pruning evicts other files first
    if rel_path.startswith(QUICK):
        os.utime(src.parent)
    return src, _probe_cache[key], cache


def parse_langs(langs: str) -> list[str]:
    """ "eng, jpn" -> ["eng", "jpn"]; empty keeps every track."""
    out = [x.lower() for x in re.split(r"[\s,]+", langs or "") if x]
    if bad := [x for x in out if not re.fullmatch(r"[a-z]{2,3}", x)]:
        raise HTTPException(400, f"not a language code: {bad[0]!r} (use codes like eng, jpn)")
    return out


def settings_from(encoder: str, quality: int | None, preset: str | None, audio: str = "copy", kbps: int = 128,
                  max_height: int | None = None, anime: bool = False, langs: str = "", crop: bool = False,
                  tonemap: bool = False, container: str = "mkv"):
    if encoder not in available:
        raise HTTPException(400, f"encoder {encoder!r} not available")
    e = ff.ENCODERS[encoder]
    if audio not in ("copy", *ff.AUDIO_CODECS):
        raise HTTPException(400, "bad audio mode")
    if max_height not in (None, *ff.MAX_HEIGHTS):
        raise HTTPException(400, "bad max_height")
    return {"encoder": encoder, "quality": e["qdef"] if quality is None else quality,
            "preset": preset or e["pdef"], "max_height": max_height,
            "audio": {"mode": audio, "kbps": kbps, "langs": parse_langs(langs)},
            "anime": anime, "crop": crop, **({"tonemap": True} if tonemap else {}),  # only when set: old cache keys stay
            **({"container": "mp4"} if container == "mp4" else {})}


def detect_anime(src, info, cache) -> bool:
    """The local model's call when it's turned on. False when it's off, unsure or fails, as before it existed."""
    if not detector.ready():
        return False
    try:
        score = detector.score(src, info, cache)
    except Exception as e:  # noqa: BLE001 - only a hint: never fail a preview or a job over it
        print(f"animation detection failed for {src}: {e}", flush=True)
        return False
    return score is not None and score > 0.5


def with_crop(settings, src, info, cache):
    """settings with crop on resolved to this file's box ([w, h, x, y]), or None when off or there are no bars."""
    return {**settings, "crop": ff.detect_crop(src, info, cache) if settings.get("crop") else None}


# ---------- browsing / preview ----------

@app.get("/api/capabilities")
def capabilities():
    return {"encoders": [{"name": n, **ff.ENCODERS[n]} for n in available],
            "max_heights": ff.MAX_HEIGHTS, "libraries": libraries(),
            "vmaf_target": ff.VMAF_TARGET, "tune_clips": ff.TUNE_CLIPS, "trash_days": TRASH_DAYS,
            # {"name", "label", "fps4k"}: the tonemapper found at startup and its measured speed; None: none works
            "tonemap": ff.TONEMAP,
            # pixels per second a Thorough check decoded on this machine; None: not measured yet
            "thorough_speed": queue_state.get("thorough_speed"),
            # what this backend supports: the page is served live from the checkout, so it may be newer than the API
            "features": ["rename", "trash", "watch", "crop", "anime_model", "parallel", "gpu_decode", "deinterlace", "audio_retry", "watch_only", "watch_pause", "vmaf_rule", "delete_bigger", "prefs_merge", "clear_keeps_trash",
                         "mp4", "quick", "goals",
                         *(["fit", "motion"] if "libx264" in available else []),
                         *(["tonemap"] if ff.TONEMAP else []), *(["hdr_preview"] if ff.AVIF_STILLS else [])], "max_parallel": MAX_PARALLEL,
            "login": LOGIN, "quick_hours": QUICK_HOURS, "watch_minutes": WATCH_MINUTES}


@app.get("/api/browse")
def browse(path: str = ""):
    d = safe_path(path)
    if not d.is_dir():
        raise HTTPException(400, "not a directory")
    dirs, files = [], []
    for c in sorted(d.iterdir(), key=lambda c: c.name.lower()):
        if c.name.startswith(".") or _not_utf8(c.name):  # queueing the folder names those
            continue
        if c.is_dir():
            dirs.append(c.name)
        elif c.suffix.lower() in ff.VIDEO_EXTS:
            with suppress(OSError):  # a link whose target is gone: leave it out
                files.append({"name": c.name, "size": c.stat().st_size})
    return {"path": rel(d), "dirs": dirs, "files": files}


@app.get("/api/sizes")
def folder_sizes(path: str = ""):
    """Total size of everything under each subfolder of path; separate from browse because a big library
    takes a while to walk, so the list shows first and the sizes fill in."""
    d = safe_path(path)
    if not d.is_dir():
        raise HTTPException(400, "not a directory")
    sizes = {}
    for c in d.iterdir():
        if c.is_dir() and not c.name.startswith(".") and not _not_utf8(c.name):
            total = 0
            for root, _dirs, names in os.walk(c):
                for n in names:
                    with suppress(OSError):  # vanished or unreadable: leave it out
                        total += os.lstat(os.path.join(root, n)).st_size
            sizes[c.name] = total
    return sizes


@app.get("/api/probe")
def probe(path: str, crop: bool = False):
    src, info, cache = load(path)
    anime = ff.looks_like_anime(path) or detect_anime(src, info, cache)
    box = ff.detect_crop(src, info, cache) if crop else None  # only asked for: the first time takes a few seconds
    return {**info, "goals": goals(info), "crop": box, "times": ff.screenshot_times(info["duration"]), "anime": anime,
            "recommended": {goal: ff.recommend(info, available, anime, goal, box) for goal in ("speed", "quality")}}


# hdr: the screen and browser show HDR, so HDR stills come as HDR10 AVIF; tonemap: the encode is tonemapped to SDR
@app.get("/api/still/original")
def still_original(path: str, t: float, thumb: bool = False, hdr: bool = False, tonemap: bool = False):
    src, info, cache = load(path)
    return FileResponse(ff.original_still(src, info, t, cache, thumb, hdr, tonemap))


@app.get("/api/still/encoded")
def still_encoded(path: str, t: float, encoder: str, quality: int | None = None, preset: str | None = None,
                  max_height: int | None = None, anime: bool = False, crop: bool = False, hdr: bool = False,
                  tonemap: bool = False):
    src, info, cache = load(path)
    settings = with_crop(settings_from(encoder, quality, preset, max_height=max_height, anime=anime, crop=crop,
                                       tonemap=tonemap), src, info, cache)
    png, nbytes, secs = ff.sample(src, info, t, settings, cache, hdr)
    return FileResponse(png, headers={"X-Sample-Bytes": str(nbytes), "X-Sample-Seconds": str(secs)})


@app.get("/api/clip/original")
def clip_original(path: str, t: float, tonemap: bool = False):
    src, info, cache = load(path)
    return FileResponse(ff.motion(src, info, t, None, cache, tonemap))


@app.get("/api/clip/encoded")
def clip_encoded(path: str, t: float, encoder: str, quality: int | None = None, preset: str | None = None,
                 max_height: int | None = None, anime: bool = False, crop: bool = False, tonemap: bool = False):
    src, info, cache = load(path)
    settings = with_crop(settings_from(encoder, quality, preset, max_height=max_height, anime=anime, crop=crop,
                                       tonemap=tonemap), src, info, cache)
    return FileResponse(ff.motion(src, info, t, settings, cache))


# ---------- size estimate ----------
# Samples for one (file, video settings) are encoded in the background. Only the most recently
# requested estimate keeps running, so dragging the quality slider doesn't pile up work.

_estimates: dict[tuple, dict] = {}
_est_lock = threading.Lock()
_est_current: list = [None]


Container = Literal["mkv", "mp4"]


def _est_key(src, settings):
    return ff.file_key(src), ff.settings_key(settings)


def _run_estimate(key, src, info, settings, cache, times):
    st = _estimates[key]
    for t in times:
        if _est_current[0] != key:
            break
        if t in st["samples"]:
            continue
        try:
            st["samples"][t] = ff.sample_size(src, info, t, settings, cache)
        except Exception as e:  # noqa: BLE001 - any failure is shown in the UI; the thread must not die silently
            st["error"] = str(e)
            break
    st["running"] = False


@app.get("/api/estimate")
def get_estimate(path: str, encoder: str, quality: int | None = None, preset: str | None = None,
                 audio: str = "copy", kbps: int = 128, max_height: int | None = None, anime: bool = False,
                 langs: str = "", crop: bool = False, tonemap: bool = False, container: Container = "mkv"):
    src, info, cache = load(path)
    settings = with_crop(settings_from(encoder, quality, preset, audio, kbps, max_height, anime, langs, crop, tonemap,
                                       container), src, info, cache)
    more = {"losses": ff.mp4_losses(settings, info), "padded": ff.padded_size(settings, info),
            # stream indexes the output leaves in, so the page can mark the rest as dropped
            "kept": [t["index"] for t in itertools.chain(*ff.output_streams(settings, info))]}
    if encoder == "copy":  # nothing to sample: the video's bytes are the source's
        ff.video_args(settings, info)  # says why when it can't be copied like this
        return {**ff.estimate([(info["video_bitrate"] / 8, 1)], info, settings["audio"]), "done": 0, "of": 0,
                "error": None, **more}
    times = ff.sample_times(info)
    key = _est_key(src, settings)
    with _est_lock:
        st = _estimates.setdefault(key, {"samples": {}, "running": False, "error": None})
        _est_current[0] = key
        if not st["running"] and len(st["samples"]) < len(times) and not st["error"]:
            st["running"] = True
            threading.Thread(target=_run_estimate, args=(key, src, info, settings, cache, times),
                             daemon=True).start()
        if st["error"]:
            _estimates.pop(key)  # reported once below; the next request tries again (done samples are on disk)
    return {**ff.estimate(list(st["samples"].values()), info, settings["audio"]),
            "done": len(st["samples"]), "of": len(times), "error": st["error"], **more}


# ---------- VMAF: quality search and score of the current settings ----------
# One background run per key; a newer request of the same kind (another file, other settings) cancels it.

_bg: dict[tuple, dict] = {}
_bg_current: dict[str, tuple] = {}


def _background(kind, key, fn):
    """Start fn(keep_going, on_step) once per (kind, key) in a thread and return its state dict."""
    def run():
        try:
            st["result"] = fn(lambda: _bg_current.get(kind) == key, lambda n, of=None: st.update(step=n, of=of))
        except ff.Cancelled:
            pass  # result stays None, so the next request starts it again
        except Exception as e:  # noqa: BLE001 - shown in the UI instead of killing the thread silently
            st["error"] = str(e)
        st["running"] = False

    with _est_lock:
        st = _bg.setdefault((kind, key), {"running": False, "result": None, "error": None, "step": 0, "of": None})
        _bg_current[kind] = key
        if not st["running"] and st["result"] is None and not st["error"]:
            st["running"] = True
            threading.Thread(target=run, daemon=True).start()
        if st["error"]:
            _bg.pop((kind, key))  # reported once; the next request tries again
    return st


Rule = Literal["both", "average", "worst"]  # ff.RULES: what must reach the VMAF target


def _gap(rule, gap):
    """The clip allowance that applies: only the average rule has one, and there None means no limit."""
    if rule != "average" or gap is None:
        return None
    if not 0 <= gap <= ff.MAX_GAP:  # also rejects NaN
        raise HTTPException(400, f"clip allowance must be between 0 and {ff.MAX_GAP}, got {gap:g}")
    return gap


def _target(target):
    try:
        return ff.VMAF_TARGET if target is None else ff.check_target(target)
    except ValueError as e:
        raise HTTPException(400, str(e))


def _measurable(encoder):
    if encoder == "copy":
        raise HTTPException(400, "the video isn't re-encoded, so there is no quality to measure")


def _with_estimate(st, info, ok, target, rule, gap):
    r = st["result"]
    est = ff.estimate(list(zip(r["bytes"], r["secs"])), info, {"mode": "copy"}) if r and ok(r) else None
    return {"running": st["running"], "step": st["step"], "error": st["error"], "result": r, "estimate": est,
            "target": target, "rule": rule, "gap": gap, "floor": ff.floor(target, rule, gap),
            "passes": bool(r and ok(r) and ff.passes(r, target, rule, gap))}


@app.get("/api/tune")
def get_tune(path: str, encoder: str, target: float | None = None, preset: str | None = None,
             max_height: int | None = None, anime: bool = False, crop: bool = False, rule: Rule = "both",
             gap: float | None = None, tonemap: bool = False):
    """Smallest-file quality for this file that meets the VMAF target, with this encoder, preset and size."""
    src, info, cache = load(path)
    base = with_crop(settings_from(encoder, None, preset, max_height=max_height, anime=anime, crop=crop,
                                   tonemap=tonemap),
                     src, info, cache)
    _measurable(encoder)
    t, g = _target(target), _gap(rule, gap)
    # one search per encoder at a time: the recommendation and Auto quality may use different encoders
    st = _background(f"tune:{encoder}", (*_est_key(src, {**base, "quality": None}), t, rule, g),
                     lambda keep, step: ff.tune(src, info, base, cache, t, keep, step, rule, g))
    return _with_estimate(st, info, lambda r: r["quality"] is not None, t, rule, g)


@app.get("/api/score")
def get_score(path: str, encoder: str, quality: int | None = None, preset: str | None = None,
              max_height: int | None = None, target: float | None = None, anime: bool = False,
              crop: bool = False, rule: Rule = "both", gap: float | None = None, tonemap: bool = False):
    """VMAF of the user's current video settings on this file; target and rule only set the pass/fail it reports."""
    src, info, cache = load(path)
    settings = with_crop(settings_from(encoder, quality, preset, max_height=max_height, anime=anime, crop=crop,
                                       tonemap=tonemap),
                         src, info, cache)
    _measurable(encoder)
    t, g = _target(target), _gap(rule, gap)
    st = _background("score", _est_key(src, settings),
                     lambda keep, step: ff.score(src, info, settings, cache, keep, step))
    return _with_estimate(st, info, lambda r: True, t, rule, g)


# ---------- savings finder ----------
# Scans wait their turn and run one at a time, oldest first, in their own worker beside the encodes.
# The scan list and the probe cache are saved to SCANS_FILE, so a restart keeps results and skips re-probing.
# shortcut: cache entries of files that changed or were deleted are never dropped; prune by path if the file
# ever gets too big (about 150 bytes a video).

_scan_cache: dict[str, dict] = {}
scans: list[dict] = []
_scan_ids = itertools.count(1)
_scans_cv = threading.Condition()
SAVE_EVERY = 200  # files; a restart mid-scan loses at most this many probes


def _save_scans():
    with _scans_cv:  # held for the dump too: the worker adds to the cache under it
        try:
            CACHE_ROOT.mkdir(parents=True, exist_ok=True)
            tmp = SCANS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps({"scans": scans, "cache": _scan_cache}))
            tmp.replace(SCANS_FILE)
        except OSError as e:  # disk full etc.: scans carry on in memory
            print(f"saving the scans failed: {e}", flush=True)


def _load_scans():
    global _scan_ids
    try:
        data = json.loads(SCANS_FILE.read_text())
    except (FileNotFoundError, ValueError):  # none yet, or corrupt: start empty, files get probed again
        return
    for s in data["scans"]:
        if s["state"] == "running":  # interrupted by the restart: run it again; checked files come from the cache
            s.update(state="queued", step=0)
    with _scans_cv:
        _scan_cache.update(data["cache"])
        scans[:] = data["scans"]
        _scan_ids = itertools.count(max((s["id"] for s in scans), default=0) + 1)


def _scan(d: Path, keep_going, on_step):
    """The videos under d ranked by likely saving (top 200), and the same totalled per first subfolder of d
    (a show, when d is a shows library); files already encoded next to them are left out."""
    files = [f for f in _videos_under(d) if not any(encoded_path(f, x).exists() for x in (".mkv", ".mp4"))]
    found, groups, unreadable = [], {}, 0
    for i, f in enumerate(files):
        if not keep_going():
            raise ff.Cancelled
        on_step(i, len(files))
        try:
            key = ff.file_key(f)
            if key not in _scan_cache:
                q = ff.quick_info(f)
                with _scans_cv:
                    _scan_cache[key] = q
                if len(_scan_cache) % SAVE_EVERY == 0:
                    _save_scans()
            q = _scan_cache[key]
        except (OSError, ValueError, subprocess.TimeoutExpired):
            unreadable += 1
            continue
        if q.get("tagged"):  # our own encode, renamed to the original's name
            continue
        found.append({"path": rel(f), "codec": q["codec"], "width": q["width"], "height": q["height"],
                      "size": q["size"], "bitrate": q["bitrate"], "saving": ff.likely_saving(q)})
        top = d / f.relative_to(d).parts[0]  # the show's folder, or the file itself when it sits directly in d
        g = groups.setdefault(top.name, {"name": top.name, "path": rel(top), "count": 0, "size": 0, "saving": 0})
        g["count"] += 1
        g["size"] += q["size"]
        g["saving"] += found[-1]["saving"]
    on_step(len(files), len(files))
    found.sort(key=lambda r: -r["saving"])
    return {"files": found[:200], "groups": sorted(groups.values(), key=lambda g: -g["saving"]),
            "total": len(found), "unreadable": unreadable}


def _scan_worker():
    while True:
        with _scans_cv:
            while not (s := next((x for x in scans if x["state"] == "queued"), None)):
                _scans_cv.wait()
            s["state"] = "running"
        try:
            # removing a scan sets it to "cancelled", which stops it at the next file
            s["result"] = _scan(MEDIA_ROOT / s["path"], lambda s=s: s["state"] == "running",
                                lambda n, of, s=s: s.update(step=n, of=of))
            s["state"] = "done"
        except ff.Cancelled:
            pass
        except Exception as e:  # noqa: BLE001 - shown in the Scans panel instead of killing the worker
            s.update(state="failed", error=str(e))
        _save_scans()


def _scan_summary(s):
    """A scan without its file lists: the Scans panel polls this every few seconds."""
    r = s["result"]
    return {**{k: v for k, v in s.items() if k != "result"},
            "total": r and r["total"], "saving": r and sum(g["saving"] for g in r["groups"])}


class ScanRequest(BaseModel):
    path: str


@app.post("/api/scans")
def add_scan(req: ScanRequest):
    """Queue a scan of a folder; one already waiting or running for it is returned instead of a second."""
    d = safe_path(req.path)
    if not d.is_dir():
        raise HTTPException(400, "not a directory")
    p = rel(d)
    with _scans_cv:
        s = next((x for x in scans if x["path"] == p and x["state"] in ("queued", "running")), None)
        if not s:
            scans[:] = [x for x in scans if x["path"] != p]  # a fresh scan replaces the folder's finished one
            s = {"id": next(_scan_ids), "path": p, "state": "queued", "step": 0, "of": None,
                 "result": None, "error": None}
            scans.append(s)
            _scans_cv.notify()
    _save_scans()
    return _scan_summary(s)


@app.get("/api/scans")
def list_scans():
    return [_scan_summary(s) for s in scans]


def _find_scan(scan_id: int):
    if not (s := next((x for x in scans if x["id"] == scan_id), None)):
        raise HTTPException(404, "no such scan")
    return s


@app.get("/api/scans/{scan_id}")
def get_scan(scan_id: int):
    return _find_scan(scan_id)


@app.delete("/api/scans/{scan_id}")
def delete_scan(scan_id: int):
    """Remove a scan; a running one stops first."""
    with _scans_cv:
        s = _find_scan(scan_id)
        s["state"] = "cancelled"
        scans.remove(s)
    _save_scans()
    return {"ok": True}


@app.delete("/api/scans")
def clear_scans(which: str):
    """Remove finished and failed scans ("done"), waiting ones ("queued") or all but the running one ("all")."""
    drop = {"done": lambda st: st in ("done", "failed"), "queued": lambda st: st == "queued",
            "all": lambda st: st != "running"}.get(which)
    if drop is None:
        raise HTTPException(400, "which must be done, queued or all")
    with _scans_cv:
        scans[:] = [s for s in scans if not drop(s["state"])]
    _save_scans()
    return {"ok": True}


# ---------- queue ----------
# Jobs are saved to JOBS_FILE on every state change (not on progress ticks) and reloaded at startup.

jobs: list[dict] = []
_ids = itertools.count(1)
_jobs_cv = threading.Condition()
_procs: dict[int, subprocess.Popen] = {}


def _save_jobs():
    with _jobs_cv:  # held for the write too: two threads must not share the tmp file
        try:
            CACHE_ROOT.mkdir(parents=True, exist_ok=True)
            for path, data in ((JOBS_FILE, jobs), (TOTALS_FILE, totals), (QUEUE_FILE, queue_state), (TRASH_FILE, trash),
                               (WATCHES_FILE, watches)):
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(data))
                tmp.replace(path)  # atomic: a crash mid-write never leaves a corrupt file
        except OSError as e:  # disk full etc.: the queue carries on in memory instead of killing the worker
            print(f"saving the queue failed: {e}", flush=True)


totals = {"before": 0, "after": 0}
queue_state: dict = {"paused": False, "reason": None, "parallel": PARALLEL_JOBS, "gpu_decode": True,
                     "deinterlace": False,  # off: it can leave artifacts, so interlaced videos are refused instead
                     "audio_retry": None,  # reason: why the queue paused itself
                     "thorough_speed": None}  # pixels/s the last Thorough check decoded, for the page's time estimate
watches: list[dict] = []
trash: list[dict] = []  # {job_id, src, path, until}: apart from the jobs, so dismissing a job never orphans a file


def in_window(hour: int, spec: str) -> bool:
    """True when jobs may start at this hour. spec "1-8" is 01:00-07:59, "22-6" wraps past midnight, "" is always."""
    if not spec:
        return True
    m = re.fullmatch(r"(\d{1,2})\s*-\s*(\d{1,2})", spec)
    if not m or int(m[1]) > 23 or int(m[2]) > 24:
        raise ValueError(f"ENCODE_HOURS must look like 1-8 or 22-6, not {spec!r}")
    start, end = int(m[1]), int(m[2]) % 24
    return start <= hour < end if start < end else hour >= start or hour < end


def _may_start() -> bool:
    return not queue_state["paused"] and in_window(time.localtime().tm_hour, ENCODE_HOURS)


def _count(job):
    if job.get("quick"):  # a file someone converted to send, not library space saved
        return
    totals["before"] += job["size_in"]
    totals["after"] += job["size_out"]


def _load_totals():
    try:
        queue_state.update(json.loads(QUEUE_FILE.read_text()))
    except (FileNotFoundError, ValueError):  # none yet, or corrupt: not paused
        pass
    ff.GPU_DECODE = queue_state["gpu_decode"]
    ff.DEINTERLACE = queue_state["deinterlace"]
    try:
        totals.update(json.loads(TOTALS_FILE.read_text()))
    except FileNotFoundError:  # first start with totals: count what's already finished in the list
        for j in jobs:
            if j["state"] == "done" and j["size_out"] is not None:
                _count(j)
    except ValueError:  # corrupt: start again from zero rather than fail to start
        pass
    global _watch_ids
    try:
        watches[:] = json.loads(WATCHES_FILE.read_text())
        _watch_ids = itertools.count(max((w["id"] for w in watches), default=0) + 1)
    except FileNotFoundError:
        pass
    except ValueError:  # corrupt: keep it for inspection; the folders can be watched again from the page
        WATCHES_FILE.rename(WATCHES_FILE.with_suffix(".corrupt"))
    try:
        trash[:] = json.loads(TRASH_FILE.read_text())
    except FileNotFoundError:
        pass
    except ValueError:  # corrupt: trashed originals stay on disk, but are no longer purged or restorable
        print(f"{TRASH_FILE} is corrupt; files under {TRASH_DIR} folders must be removed by hand", flush=True)


@app.get("/api/totals")
def get_totals():
    return totals


@app.delete("/api/totals")
def reset_totals():
    with _jobs_cv:
        totals.update(before=0, after=0)
    _save_jobs()
    return totals


# The Queue panel's Show menu: the page fetches one of these at a time, and Copy takes the same jobs
JOB_FILTERS = {"all": lambda j: True, "running": lambda j: j["state"] == "running",
               "queued": lambda j: j["state"] == "queued", "done": lambda j: j["state"] == "done",
               "skipped": lambda j: j["state"] == "skipped", "failed": lambda j: j["state"] == "failed",
               "held": lambda j: j["state"] == "held" or bool(j.get("paused"))}


@app.get("/api/queue")
def get_queue():
    left, n = _time_left()
    with _jobs_cv:  # counts for the queue badge and Show menu, so the page never needs every job
        counts = {name: sum(map(keep, jobs)) for name, keep in JOB_FILTERS.items()}
        running = next((j["progress"] for j in jobs if j["state"] == "running"), None)
    return {**queue_state, "hours": ENCODE_HOURS, "in_window": in_window(time.localtime().tm_hour, ENCODE_HOURS),
            "left": left, "left_jobs": n, "counts": counts, "running_progress": running}


def _time_left():
    """(seconds, jobs) until the queue is done, or (None, 0) while nothing is encoding. Held jobs don't count.
    shortcut: assumes the queue keeps encoding at the running jobs' combined bytes/s and skips Auto's ~1 min
    measuring; per-file durations would need a probe each."""
    with _jobs_cv:
        library = [j for j in jobs if not j.get("quick")]  # a quick convert's speed says nothing about the queue's
        runs = [j for j in library if j["state"] == "running" and j.get("eta") is not None]
        running = sum(j["state"] == "running" for j in library)
        waiting = [j["size_in"] for j in library if j["state"] == "queued"]
    if not runs:
        return None, 0
    left = [j["size_in"] * (1 - j["progress"]) for j in runs]
    bytes_per_s = sum(b / max(j["eta"], 1) for b, j in zip(left, runs, strict=True))
    return round((sum(left) + sum(waiting)) / max(bytes_per_s, 1)), running + len(waiting)


prefs: dict[str, str] = {}
_prefs_lock = threading.Lock()


@app.get("/api/prefs.js")
def get_prefs():
    """The page's settings as a script it loads before app.js, so they're there before anything reads them."""
    return Response(f"window.PREFS = {json.dumps(prefs)};", media_type="text/javascript",
                    headers={"Cache-Control": "no-cache"})


@app.put("/api/prefs")
def put_prefs(new: dict[str, str]):
    if len(new) > 100 or any(len(k) > 50 or len(v) > 2000 for k, v in new.items()):
        raise HTTPException(400, "too many or too long settings")
    with _prefs_lock:  # held for the write too: two saves must not share the tmp file
        prefs.update(new)  # the page sends only what changed, so a page left open can't undo another device's changes
        try:
            CACHE_ROOT.mkdir(parents=True, exist_ok=True)
            tmp = PREFS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(prefs))
            tmp.replace(PREFS_FILE)
        except OSError as e:  # disk full etc.: kept in memory until the next save
            raise HTTPException(500, f"saving settings failed: {e}") from e
    return {"ok": True}


class QueueState(BaseModel):
    paused: bool | None = None
    parallel: int | None = Field(None, ge=1, le=MAX_PARALLEL)
    gpu_decode: bool | None = None
    deinterlace: bool | None = None
    audio_retry: Literal["off", "opus", "aac"] | None = None  # re-encode the audio when copied audio is damaged


@app.post("/api/queue")
def set_queue(req: QueueState):
    """Pause or resume starting jobs, set how many run at once, whether they decode on the GPU and whether they
    deinterlace; a running job always finishes as it started."""
    with _jobs_cv:
        if req.paused is not None:
            queue_state.update(paused=req.paused, reason=None)
        if req.parallel is not None:
            queue_state["parallel"] = req.parallel
        if req.gpu_decode is not None:
            queue_state["gpu_decode"] = ff.GPU_DECODE = req.gpu_decode
        if req.deinterlace is not None:
            queue_state["deinterlace"] = ff.DEINTERLACE = req.deinterlace
        if req.audio_retry is not None:
            queue_state["audio_retry"] = None if req.audio_retry == "off" else req.audio_retry
        _jobs_cv.notify_all()
    _save_jobs()
    return get_queue()


def _load_jobs():
    global _ids
    try:
        loaded = json.loads(JOBS_FILE.read_text())
    except FileNotFoundError:
        return
    except ValueError:
        JOBS_FILE.rename(JOBS_FILE.with_suffix(".corrupt"))  # keep it for inspection, start empty
        return
    for j in loaded:
        for k, v in (("relinked", []), ("rename", False), ("trash", False), ("renamed", False), ("trashed_until", None),
                     ("delete_bigger", True), ("src_key", None), ("quick", False), ("allow_bigger", False),
                     ("est_range", None)):
            j.setdefault(k, v)  # saved by a version without it
        if j["state"] == "running":  # interrupted by the restart: it starts over, so its half-written file is useless
            j.update(state="queued", progress=0.0, paused=False, speed=None, eta=None, check_only=False)
            try:  # deleted now, not when it reruns: it may be cancelled or skipped first and linger, hidden
                ff.partial_path(media(j["dst"])).unlink(missing_ok=True)
                # cut short while checking its finished encode, original untouched: check that file, don't encode again
                j["check_only"] = (j.get("phase") in ("verifying", "replacing") and (media(j["dst"])).exists()
                                   and ff.file_key(media(j["src"])) == j.get("src_key"))
            except OSError as e:  # e.g. its drive isn't mounted: never stop the app starting
                print(f"couldn't tidy up job {j['id']}: {e}", flush=True)
    with _jobs_cv:
        jobs[:] = loaded
        _ids = itertools.count(max((j["id"] for j in jobs), default=0) + 1)


class JobRequest(BaseModel):
    paths: list[str]
    encoder: str
    quality: int | None = None
    preset: str | None = None
    audio: str = "copy"
    kbps: int = 128
    max_height: int | None = None
    auto_target: float | None = None  # Auto quality: measure each file and pick quality to meet this VMAF
    vmaf_rule: Rule = "both"  # with auto_target: what must reach it (ff.RULES)
    vmaf_gap: float | None = None  # with vmaf_rule average: how far under the target a clip may score; None: no limit
    anime: bool | None = None  # None: decided per file from its path (a folder can mix anime and live action)
    output: str | None = None  # folder to mirror outputs into, by their path under MEDIA_ROOT; None: next to the original
    delete_original: bool = False  # delete the source once its encode is done and checked
    delete_bad_output: bool = False  # delete the encode if it fails the decode check; False: keep it, flagged
    rename: bool = False  # with delete_original: the encode takes the original's name (as .mkv)
    trash: bool = False  # with delete_original: move the original to a trash folder for TRASH_DAYS instead
    thorough_check: bool = False  # decode every frame and all the audio; False: read it all, decode 20 samples
    delete_bigger: bool = True  # delete an encode that came out bigger than its original (which is always kept)
    tonemap: bool = False  # HDR files are tonemapped to SDR; SDR files are encoded as usual
    langs: str = ""  # keep only these audio/subtitle languages, e.g. "eng, jpn"; empty: all tracks
    crop: bool = False  # cut off black bars, measured per file when the job starts
    container: Container = "mkv"
    fit_mb: float | None = Field(None, gt=0, le=1e6)  # make a file no bigger than this, whatever quality that allows
    start: float | None = Field(None, ge=0)  # keep only this part of the video, in seconds
    end: float | None = Field(None, gt=0)
    deinterlace: bool = False  # even with Deinterlace off in Settings
    watch_only: bool = False  # a watch that leaves the folder's current videos alone and queues only new ones


WAITING = ("queued", "running", "held")  # jobs not finished: a file in one of these isn't queued again
MORE_SAMPLES = 12  # at most, for an Auto job whose estimate is too close to call
AUTO_MIN_SAVING = 0.10  # Auto jobs that would save less than this are skipped: the file is already efficient


def _not_utf8(name: str) -> bool:
    """A name saved in another encoding, like Latin-1 "M\xe1s.mkv" from an old Windows copy: Python keeps the stray
    byte as a surrogate, which can't be hashed, put in JSON or sent to the page."""
    try:
        name.encode()
    except UnicodeEncodeError:
        return True
    return False


def _walk(d: Path):
    """Every file and link under d as an os.DirEntry, which knows what it is without asking the drive again. Linked
    folders are given, not entered; hidden and unreadable folders are left out."""
    dirs: list[Path | str] = [d]
    while dirs:
        try:
            with os.scandir(dirs.pop()) as it:
                entries = [(e, e.is_dir(follow_symlinks=False)) for e in it]
        except OSError:
            continue
        for e, is_dir in entries:
            if not is_dir:
                yield e
            elif not e.name.startswith("."):
                dirs.append(e.path)


def _videos_under(p: Path, bad: list[str] | None = None):
    """Videos to encode under p; our own -encoded outputs are never re-encoded. Names that aren't UTF-8 are
    left out, and added to bad for the page to show."""
    files = [p] if p.is_file() else sorted(
        f for e in _walk(p) if not e.name.startswith(".")
        and (e.is_symlink() or e.name.lower().endswith(tuple(ff.VIDEO_EXTS))) and (f := Path(e.path)).is_file())
    found = []
    for f in files:
        if f.is_symlink():  # the real file is the one to encode and delete; links to it move to the encode after
            f = f.resolve()
            if not _in_library(f):
                continue
        if f.suffix.lower() in ff.VIDEO_EXTS and not f.stem.endswith(ENCODED_SUFFIX):
            if _not_utf8(str(f)):
                if bad is not None:
                    bad.append(os.fsencode(f).decode(errors="replace"))
                continue
            found.append(f)
    return list(dict.fromkeys(found))  # a link and its file in the same folder: one job


def _job_settings(req: JobRequest) -> dict:
    """The encode settings a request asks for, checked."""
    settings = settings_from(req.encoder, req.quality, req.preset, req.audio, req.kbps, req.max_height,
                             langs=req.langs, crop=req.crop, tonemap=req.tonemap, container=req.container)
    if req.tonemap and not ff.TONEMAP:
        raise HTTPException(400, "this machine can't tonemap HDR to SDR")
    if req.fit_mb is not None:
        if "libx264" not in available:
            raise HTTPException(400, "a size limit needs the libx264 encoder, which doesn't work here")
        e = ff.ENCODERS["libx264"]  # two passes hit a size; the GPU encoders can only aim near it
        settings |= {"encoder": "libx264", "quality": e["qdef"], "preset": e["pdef"], "fit_bytes": int(req.fit_mb * 1e6)}
    elif req.auto_target is not None:
        _measurable(req.encoder)
        settings |= {"quality": None, "auto_target": _target(req.auto_target),  # quality is set per file
                     "auto_rule": req.vmaf_rule, "auto_gap": _gap(req.vmaf_rule, req.vmaf_gap)}
    if req.start or req.end:
        settings["trim"] = [req.start, req.end]
    if req.deinterlace:
        settings["deinterlace"] = True
    return settings


def _new_job(src: Path, dst: Path, settings, req: JobRequest) -> dict:
    est = _estimates.get(_est_key(src, settings)) if not settings.get("trim") else None
    job = {"id": None, "src": rel(src), "dst": rel(dst),  # id: given when it joins the queue
           "settings": settings, "state": "queued", "progress": 0.0, "error": None,
           "size_in": src.stat().st_size, "size_out": None, "estimate": None, "est_range": None,
           # filled in later by Auto; created now so a job never gains keys while being serialised
           "phase": None, "step": 0, "vmaf": None,
           "delete_original": req.delete_original, "delete_bad_output": req.delete_bad_output,
           "thorough_check": req.thorough_check, "delete_bigger": req.delete_bigger,
           # a copied video is as big as it was, and a file for sending may need more bytes to play everywhere
           "allow_bigger": settings["encoder"] == "copy" or "fit_bytes" in settings, "quick": False,
           "src_key": None,  # the source's size and time when its encode starts
           "original_deleted": False, "relinked": [],
           "rename": req.rename, "trash": req.trash, "renamed": False, "trashed_until": None,
           "paused": False, "speed": None, "eta": None}
    if est and est["samples"]:
        _set_estimate(job, ff.estimate(list(est["samples"].values()), _probe_cache[ff.file_key(src)], settings["audio"]))
    return job


def _set_estimate(job, est):
    job["estimate"] = est["total"]
    job["est_range"] = None if est["low"] is None else [round(est["low"]), round(est["high"])]


@app.post("/api/jobs")
def add_jobs(req: JobRequest):
    settings = _job_settings(req)
    out = safe_path(req.output) if req.output else None
    if out and not out.is_dir():
        raise HTTPException(400, "output folder is not a directory")
    if (req.rename or req.trash) and not req.delete_original:
        raise HTTPException(400, "renaming or trashing the original needs delete_original")
    if req.rename and out:
        raise HTTPException(400, "the encode can only take the original's name when it's saved next to it")
    if (trim := settings.get("trim")) and not (len(req.paths) == 1 and safe_path(req.paths[0]).is_file()):
        raise HTTPException(400, "a trim is for one file at a time")
    if req.delete_original and (trim or req.fit_mb):  # both leave out part of the original
        raise HTTPException(400, "a trimmed or size-limited copy can't replace the original: turn off Delete original")
    ext = f".{req.container}"
    added, already_encoded, bad_names = [], 0, []
    # walked before taking the lock: a big library takes a while, and Pause, Cancel and the workers wait on it
    walked = {p: _videos_under(safe_path(p), bad_names) for p in req.paths}
    with _jobs_cv:
        active = {j["src"] for j in jobs if j["state"] in WAITING}
    new = []  # built without the lock too: each file is looked up on its drive
    for p in req.paths:
        for f in walked[p]:
            src = rel(f)
            if src in active:
                continue
            dst = encoded_path(f, ext, trim)
            dst = out / rel(dst) if out else dst
            if dst.exists():  # the worker would only skip it; leave it out instead of filling the queue
                already_encoded += 1
                continue
            # None: the worker asks the local model, which needs the file probed first
            anime = ff.looks_like_anime(src) or (None if detector.ready() else False)
            job = _new_job(f, dst, {**settings, "anime": anime if req.anime is None else req.anime}, req)
            active.add(src)
            new.append(job)
    with _jobs_cv:
        active = {j["src"] for j in jobs if j["state"] in WAITING}  # again: another request may have queued some meanwhile
        for job in new:
            if job["src"] not in active:
                job["id"] = next(_ids)
                jobs.append(job)
                added.append(job["id"])
        _jobs_cv.notify_all()
    _save_jobs()
    return {"added": added, "already_encoded": already_encoded, "bad_names": [rel(Path(n)) for n in bad_names]}


@app.get("/api/jobs")
def list_jobs(show: str = "all", q: str = "", limit: int | None = None):
    """The jobs one Show filter keeps whose path contains q (any case), in queue order; the first limit of them
    when given. X-Total says how many matched in all."""
    keep = JOB_FILTERS.get(show)
    if keep is None:
        raise HTTPException(400, f"show must be one of {', '.join(JOB_FILTERS)}")
    q = q.casefold()
    with _jobs_cv:  # json.dumps directly: FastAPI's own encoder takes ~1 s on 11k jobs
        shown = [j for j in jobs if keep(j) and (not q or q in j["src"].casefold())]
        return Response(json.dumps(shown[:limit]), media_type="application/json", headers={"X-Total": str(len(shown))})


@app.get("/api/jobs/{job_id}")
def get_job(job_id: int):
    return _job(job_id)


@app.get("/api/jobs/{job_id}/download")
def download(job_id: int, inline: bool = False):
    """A finished job's file; inline: to play on the page."""
    job = _job(job_id)
    if job["state"] != "done":
        raise HTTPException(409, "this job has no finished file")
    p = media(job["dst"])
    if not p.is_file():
        raise HTTPException(404, "the file is gone")
    name = p.name
    if job.get("quick"):
        os.utime(p.parent)  # still in use: kept another day
        name = Path(job["src"]).stem + p.suffix
    return FileResponse(p, filename=name, content_disposition_type="inline" if inline else "attachment",
                        media_type="video/mp4" if p.suffix == ".mp4" else "video/x-matroska")


@app.delete("/api/jobs")
def clear_jobs(which: str):
    """Clear finished jobs ("completed"), only successful ("done"), failed ("failed") or skipped ("skipped") ones,
    or every job not running ("all"); a running job finishes first. All but "failed" and "skipped" start the
    all-time totals again from zero: those jobs never counted toward them. A job whose original is in the trash
    stays, since only it can restore the original. So do quick converts, which go with their upload (purge_quick)."""
    drop = {"completed": lambda s: s not in WAITING, "all": lambda s: s != "running",
            "done": lambda s: s == "done", "failed": lambda s: s == "failed",
            "skipped": lambda s: s == "skipped"}.get(which)
    if drop is None:
        raise HTTPException(400, "which must be completed, done, failed, skipped or all")
    with _jobs_cv:
        in_trash = {(t["job_id"], t["src"]) for t in trash}
        jobs[:] = [j for j in jobs if j.get("quick") or not drop(j["state"]) or (j["id"], j["src"]) in in_trash]
        if which not in ("failed", "skipped"):
            totals.update(before=0, after=0)
    _save_jobs()
    return {"ok": True}


def _requeue(job):
    """A failed job back in line, at the back like a re-add. An Auto quality it already measured is kept."""
    job.update(state="queued", progress=0.0, error=None, size_out=None, phase=None, step=0,
               original_deleted=False, paused=False, speed=None, eta=None)
    jobs.append(job)


@app.post("/api/jobs/retry-failed")
def retry_failed():
    """Queue every failed job again, except quick converts and ones whose file is gone or already waiting in the queue."""
    missing = 0
    with _jobs_cv:
        active = {j["src"] for j in jobs if j["state"] in WAITING}
        again = []
        for job in [j for j in jobs if j["state"] == "failed" and not j.get("quick")]:
            if not (media(job["src"])).exists():
                missing += 1
            elif job["src"] not in active:
                active.add(job["src"])
                again.append(job)
        ids = {j["id"] for j in again}
        jobs[:] = [j for j in jobs if j["id"] not in ids]  # all at once: removing them one by one takes seconds
        for job in again:
            _requeue(job)
        retried = len(again)
        _jobs_cv.notify_all()
    _save_jobs()
    return {"retried": retried, "missing": missing}


@app.post("/api/jobs/{job_id}/retry")
def retry_job(job_id: int):
    with _jobs_cv:
        job = _job(job_id)
        if job["state"] != "failed":
            raise HTTPException(409, "only a failed job can be retried")
        if any(j["src"] == job["src"] and j["state"] in WAITING for j in jobs):
            raise HTTPException(409, "this file is already in the queue")
        jobs.remove(job)
        _requeue(job)
        _jobs_cv.notify_all()
    _save_jobs()
    return {"ok": True}


class Toggle(BaseModel):
    on: bool


@app.get("/api/anime-model")
def anime_model():
    return detector.status


@app.post("/api/anime-model")
def set_anime_model(req: Toggle):
    """Turn the local animation detector on (download and set up in the background) or off (delete it)."""
    try:
        if req.on:
            detector.turn_on()
        else:
            detector.turn_off()
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return detector.status


def _job(job_id: int) -> dict:
    job = next((j for j in jobs if j["id"] == job_id), None)
    if job is None:
        raise HTTPException(404, "no such job")
    return job


class HoldMany(BaseModel):
    on: bool
    q: str = ""


@app.post("/api/jobs/hold")
def hold_jobs(req: HoldMany):
    """Hold every waiting job whose path contains q (every one when q is empty), or release every such held one:
    set a queue aside while a newer folder encodes, then put it back in line where it was. Not quick converts."""
    q = req.q.casefold()
    with _jobs_cv:
        hit = [j for j in jobs if j["state"] == ("queued" if req.on else "held") and q in j["src"].casefold()
               and not j.get("quick")]
        for j in hit:
            j["state"] = "held" if req.on else "queued"
        _jobs_cv.notify_all()
    _save_jobs()
    return {"changed": len(hit)}


@app.post("/api/jobs/{job_id}/hold")
def hold_job(job_id: int, req: Toggle):
    """Hold a waiting job (the queue skips it and starts the next one) or release it back to its place in line."""
    with _jobs_cv:
        job = _job(job_id)
        if job["state"] != ("queued" if req.on else "held"):
            raise HTTPException(409, "only a waiting job can be held" if req.on else "this job isn't held")
        job["state"] = "held" if req.on else "queued"
        _jobs_cv.notify_all()
    _save_jobs()
    return {"ok": True}


@app.post("/api/jobs/{job_id}/pause")
def pause_job(job_id: int, req: Toggle):
    """Freeze the running job's ffmpeg in place, or let it carry on from the same frame. Asked for while Auto
    measures or the size is estimated, the encode is frozen as soon as it starts."""
    with _jobs_cv:
        job = _job(job_id)
        if job["state"] != "running" or job.get("phase") in ("verifying", "replacing"):
            raise HTTPException(409, "only a running encode can be paused")
        job["paused"] = req.on
        if p := _procs.get(job_id):
            p.send_signal(signal.SIGSTOP if req.on else signal.SIGCONT)  # a no-op once ffmpeg has exited
    _save_jobs()
    return {"ok": True}


@app.post("/api/jobs/{job_id}/top")
def job_to_top(job_id: int):
    """Move a queued job to the front of the waiting ones, so it starts next: after any quick converts."""
    with _jobs_cv:
        job = _job(job_id)
        if job["state"] != "queued":
            raise HTTPException(409, "only a waiting job can be moved")
        jobs.remove(job)
        jobs.insert(next((i for i, j in enumerate(jobs) if j["state"] == "queued"
                          and (job.get("quick") or not j.get("quick"))), len(jobs)), job)
    _save_jobs()
    return {"ok": True}


@app.delete("/api/jobs/{job_id}")
def cancel_job(job_id: int):
    with _jobs_cv:
        job = _job(job_id)
        if job["state"] in ("queued", "held"):
            job["state"] = "cancelled"
        elif job["state"] == "running":
            if job.get("phase") == "replacing":
                raise HTTPException(409, "too late to cancel: the original is being replaced")
            job["state"] = "cancelled"
            if p := _procs.get(job_id):
                p.kill()
            _jobs_cv.notify_all()  # its check may still run for a while: another worker takes the next job now
        elif _trash_entry(job):
            raise HTTPException(409, "its original is in the trash, and only this job can restore it")
        else:  # finished jobs: remove from the list
            jobs.remove(job)
    _save_jobs()
    return {"ok": True}


@app.post("/api/jobs/{job_id}/restore")
def restore_original(job_id: int):
    """Put a trashed original back, in its old folder even if that was renamed or removed since. An encode that took its
    name goes back to its -encoded name first, unless it's no longer there.
    shortcut: hardlinks and symlinks moved to the encode stay on it; restoring them would need their old names recorded."""
    with _jobs_cv:
        job = _job(job_id)
        entry = _trash_entry(job)
        if entry is None:
            raise HTTPException(409, "the original isn't in the trash")
        src, kept = media(job["src"]), MEDIA_ROOT / entry["path"]
        back = encoded_path(src, Path(job["dst"]).suffix)
        if job["renamed"] and back.exists():
            raise HTTPException(409, f"{rel(back)} already exists")
        if src.exists() and not (job["renamed"] and job["dst"] == job["src"]):
            raise HTTPException(409, f"{job['src']} exists again")
        if not kept.exists():
            raise HTTPException(409, "the trashed original is missing (is its drive mounted?)")
        try:
            if job["renamed"]:
                if (dst := media(job["dst"])).exists():
                    dst.rename(back)
                job.update(dst=rel(back), renamed=False)
            src.parent.mkdir(parents=True, exist_ok=True)
            kept.rename(src)
        except OSError as e:
            raise RuntimeError(f"couldn't restore the original: {e}") from e
        trash.remove(entry)
        job.update(original_deleted=False, trashed_until=None)
    _tidy(kept.parent)
    _save_jobs()
    return {"ok": True}


def _trash_entry(job):
    return next((t for t in trash if t["job_id"] == job["id"] and t["src"] == job["src"]), None)


def _tidy(d: Path):
    """Remove the empty folders a trashed file leaves, up to the trash folder itself."""
    while d.name != TRASH_DIR and d != MEDIA_ROOT:
        try:
            d.rmdir()
        except OSError:  # not empty, or already gone
            break
        d = d.parent


def purge_trash(now: float | None = None):
    """Delete trashed originals whose time is up. One on a drive that isn't mounted waits for the next run."""
    now = now or time.time()
    with _jobs_cv:
        due = [t for t in trash if t["until"] <= now]
    for t in due:
        p = MEDIA_ROOT / t["path"]
        if not (MEDIA_ROOT / t["path"].split(TRASH_DIR)[0] / TRASH_DIR).is_dir():
            continue  # its drive isn't mounted: unlinking "nothing" would forget a file that's still there
        try:
            p.unlink(missing_ok=True)
        except OSError as e:
            print(f"couldn't purge {t['path']}: {e}", flush=True)
            continue
        _tidy(p.parent)
        with _jobs_cv:
            if t not in trash:  # restored meanwhile
                continue
            trash.remove(t)
            if job := next((j for j in jobs if j["id"] == t["job_id"] and j["src"] == t["src"]), None):
                job["trashed_until"] = None
    if due:
        _save_jobs()


# ---------- goals and quick convert ----------
# A goal is what the file is for; the settings follow from it and the file. The Encoding panel offers them for library
# files, and quick convert for files dropped on the page.

Goal = Literal["play", "small", "size", "mp4"]
_PLAY_ORDER = ["h264_nvenc", "h264_qsv", "h264_videotoolbox", "h264_vaapi", "libx264"]
# HEVC before AV1: these files are for other people's devices, and phones from before 2023 can't play AV1
_SMALL_ORDER = ["hevc_nvenc", "hevc_qsv", "hevc_vaapi", "hevc_videotoolbox", "libx265", "av1_nvenc", "av1_qsv", "libsvtav1"]


def goal_settings(goal: Goal, info, size_mb: float | None = None) -> dict:
    """The JobRequest fields that reach a goal for this file. ValueError says why it can't be reached."""
    video, side = info["video_codec"], min(info["width"], info["height"])
    channels = max((a["channels"] or 2 for a in info["audio"]), default=2)
    audio = ({"audio": "copy"} if all(a["codec"] in ("aac", "mp3") for a in info["audio"])
             else {"audio": "aac", "kbps": ff.track_kbps(channels)})
    base = {"container": "mp4", **audio, **({"deinterlace": True} if info["interlaced"] else {})}
    if goal == "mp4":
        if video not in ff.MP4_VIDEO:
            raise ValueError(f"MP4 can't hold {video} video unchanged. Plays anywhere converts it")
        return {"container": "mp4", "audio": "copy", "encoder": "copy"}
    if goal == "small":
        if not (name := next((n for n in _SMALL_ORDER if n in available), None)):
            raise ValueError("no HEVC or AV1 encoder works on this machine")
        return {**base, "encoder": name, "auto_target": ff.VMAF_TARGET}
    if goal == "size":
        if not size_mb:
            raise ValueError("say how many MB the file may take")
        out = {**base, "encoder": "libx264", "fit_mb": size_mb}
    elif video == "h264" and info["pix_fmt"] in ("yuv420p", "yuvj420p") and side <= 1080 and not info["interlaced"]:
        return {**base, "encoder": "copy"}  # already plays anywhere: only the container and audio may not
    else:
        if not (name := next((n for n in _PLAY_ORDER if n in available), None)):
            raise ValueError("no H.264 encoder works on this machine")
        out = {**base, "encoder": name, **({"max_height": 1080} if side > 1080 else {})}
    if info["hdr"]:  # H.264 is 8-bit, which can't show HDR
        if not ff.TONEMAP:
            raise ValueError("this video is HDR, and this machine can't tonemap it to SDR")
        out["tonemap"] = True
    return out


def goals(info) -> dict:
    out = {}
    for g in get_args(Goal):
        try:
            out[g] = goal_settings(g, info, 10)
        except ValueError as e:
            out[g] = {"error": str(e)}
    return out


QUICK_EXTS = ff.VIDEO_EXTS | {".3gp", ".mpg", ".mpeg", ".vob", ".flv", ".ogv", ".mts", ".wmv", ".asf"}
QUICK_FREE = 2 * 1024**3  # left free on the cache drive, which the queue is saved on too


class QuickRequest(BaseModel):
    path: str
    goal: Goal
    size_mb: float | None = Field(None, gt=0, le=1e5)
    start: float | None = Field(None, ge=0)
    end: float | None = Field(None, gt=0)


def _room_for(size: int):
    if shutil.disk_usage(QUICK_DIR).free < size + QUICK_FREE:
        raise HTTPException(507, "not enough free space on the server's cache drive for this file")


@app.put("/api/quick")
async def upload(request: Request, name: str):
    """Take a video as the request's body."""
    name = re.sub(r"[\x00-\x1f/\\]", "_", name).lstrip(".")
    stem, ext = os.path.splitext(name)
    stem = stem.encode()[:150].decode(errors="ignore") or "video"
    if ext.lower() not in QUICK_EXTS:
        raise HTTPException(400, f"not a video file this app knows: {ext or name}")
    QUICK_DIR.mkdir(parents=True, exist_ok=True)
    size = request.headers.get("content-length", "")
    _room_for(2 * int(size) if size.isdigit() else 0)  # the file and its result
    folder = QUICK_DIR / secrets.token_hex(8)
    folder.mkdir()
    dst = folder / f"{stem}{ext.lower()}"
    try:
        with dst.open("wb") as f:
            got = checked = 0
            async for chunk in request.stream():
                await run_in_threadpool(f.write, chunk)
                got += len(chunk)
                if got - checked > 256 * 1024**2:  # a chunked body doesn't say its size first
                    checked = got
                    _room_for(got)
        path = rel(dst)
        try:
            await run_in_threadpool(load, path)
        except ValueError as e:
            raise HTTPException(400, f"ffmpeg can't read this as a video: {e}") from e
        return {"path": path}
    except BaseException as e:  # whatever it was, an ffprobe timeout too: don't keep the file for a day
        shutil.rmtree(folder, ignore_errors=True)
        if isinstance(e, ClientDisconnect):  # upload cancelled: nobody is left to read this
            return Response(status_code=499)
        raise


@app.post("/api/quick/convert")
def quick_convert(req: QuickRequest):
    """Convert an uploaded file, ahead of the library's jobs."""
    if not req.path.startswith(QUICK):
        raise HTTPException(400, "not an uploaded file")
    src, info, _ = load(req.path)
    job_req = JobRequest(paths=[req.path], **goal_settings(req.goal, info, req.size_mb), start=req.start, end=req.end)
    settings = _job_settings(job_req)
    part = ff.trimmed(info, settings.get("trim"))  # says what's wrong now, not when the job runs
    if part.get("clip") and settings["encoder"] == "copy":  # a cut on any frame needs an encode
        if req.goal == "mp4":
            raise ValueError("trimming needs the video converted: choose Plays anywhere")
        settings["encoder"] = next((n for n in _PLAY_ORDER if n in available), None)
        if not settings["encoder"]:
            raise ValueError("no H.264 encoder works on this machine")
        settings |= {"quality": ff.ENCODERS[settings["encoder"]]["qdef"], "preset": ff.ENCODERS[settings["encoder"]]["pdef"]}
    if settings.get("fit_bytes"):
        ff.fit(settings, part)
    settings["no_location"] = True  # these files are for sending: don't tell where a phone clip was filmed
    # its own name each time, so the same upload can be converted for two goals
    job = _new_job(src, src.with_name(f"{src.stem}-{secrets.token_hex(3)}.{job_req.container}"),
                   {**settings, "anime": False}, job_req)
    job.update(quick=True, allow_bigger=req.goal != "small")
    with _jobs_cv:
        job["id"] = next(_ids)
        at = next((i for i, j in enumerate(jobs) if j["state"] == "queued" and not j.get("quick")), len(jobs))
        jobs.insert(at, job)
        _jobs_cv.notify_all()
    _save_jobs()
    return {"path": req.path, "job": job["id"]}


def purge_quick(now: float | None = None):
    """Delete uploads nobody has used for QUICK_HOURS, with their results and jobs."""
    now = now or time.time()
    if not QUICK_DIR.is_dir():
        return
    for d in list(QUICK_DIR.iterdir()):
        mine = f"{QUICK}{d.name}/"
        with _jobs_cv:
            if now - d.stat().st_mtime < QUICK_HOURS * 3600 or any(
                    j["state"] in WAITING and j["src"].startswith(mine) for j in jobs):
                continue
            jobs[:] = [j for j in jobs if not j["src"].startswith(mine)]
        shutil.rmtree(d, ignore_errors=True)
        _save_jobs()


# ---------- watched folders ----------
# A watch queues new videos that appear in a folder, with the queue settings in force when it was made.
# Files there at the start are queued right away (like the + button), unless it's watch-only, and remembered as seen;
# later passes queue only files not seen before, by ff.file_key, so a replaced file counts as new.

WATCH_MINUTES = float(os.environ.get("WATCH_MINUTES") or 30)
SETTLE_SECONDS = 600  # a file changed more recently may still be downloading or copying: it waits for a later pass
_watch_ids = itertools.count(1)


def _watch_summary(w):
    return {k: v for k, v in w.items() if k != "seen"}


@app.post("/api/watches")
def add_watch(req: JobRequest):
    """Queue a folder now, unless watch_only, and watch it for new videos."""
    if len(req.paths) != 1 or not (d := safe_path(req.paths[0])).is_dir():
        raise HTTPException(400, "a watch needs exactly one folder")
    p = rel(d)
    if any(w["path"] == p for w in watches):
        raise HTTPException(409, f"{p} is already watched")
    seen = []
    for f in _videos_under(d):
        with suppress(OSError):  # vanished: nothing to remember
            seen.append(ff.file_key(f))
    # validates the settings too, with no paths for watch_only: a bad request saves no watch
    r = add_jobs(req.model_copy(update={"paths": []}) if req.watch_only else req)
    with _jobs_cv:
        w = {"id": next(_watch_ids), "path": p, "request": req.model_dump(exclude={"paths", "watch_only"}), "seen": seen,
             "created": time.time(), "last_check": None, "added": 0, "error": None, "paused": False}
        watches.append(w)
    _save_jobs()
    return {**r, "watch": _watch_summary(w)}


@app.get("/api/watches")
def list_watches():
    return [_watch_summary(w) for w in watches]


def _watch(watch_id):
    if not (w := next((x for x in watches if x["id"] == watch_id), None)):
        raise HTTPException(404, "no such watch")
    return w


class WatchState(BaseModel):
    paused: bool


@app.post("/api/watches/{watch_id}")
def set_watch(watch_id: int, req: WatchState):
    """Stop or start a watch. Started again, it queues what arrived while it was stopped."""
    with _jobs_cv:
        w = _watch(watch_id)
        w["paused"] = req.paused
    _save_jobs()
    return _watch_summary(w)


@app.delete("/api/watches/{watch_id}")
def delete_watch(watch_id: int):
    with _jobs_cv:
        watches.remove(_watch(watch_id))
    _save_jobs()
    return {"ok": True}


_watch_lock = threading.Lock()  # the loop and Sonarr's calls: two passes at once would each queue the same files


def _watch_pass():
    with _watch_lock:
        _check_watches(time.time(), set())


_hook_names: set[str] | None = None  # files named by calls whose pass hasn't started yet; None: no pass is waiting
_hook_lock = threading.Lock()


def _hook_pass():
    global _hook_names
    with _watch_lock:
        with _hook_lock:  # taken only now: calls that came while it waited are answered by this pass
            names, _hook_names = _hook_names or set(), None
        _check_watches(time.time(), names)


def _check_watches(now, ready: set[str]):
    """Queue the new, settled videos of every watched folder. Our own encodes (tagged) are only remembered.
    ready: names of files known to be complete, which needn't settle first."""
    probed = False
    for w in list(watches):  # noqa: PERF101 - a copy: Remove can take a watch out from another thread mid-loop
        if w.get("paused"):  # watches saved before Stop existed have no "paused"
            continue
        try:
            d = safe_path(w["path"])  # 404 while its drive isn't mounted
            seen, fresh, ours = set(w["seen"]), [], []
            for f in _videos_under(d):
                try:
                    key = ff.file_key(f)
                    if key in seen or (f.name not in ready and now - f.stat().st_mtime < SETTLE_SECONDS):
                        continue
                    if key not in _scan_cache:  # the savings finder's probe cache: one quick ffprobe per file
                        q = ff.quick_info(f)
                        with _scans_cv:
                            _scan_cache[key] = q
                        probed = True
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    continue  # unreadable for now (e.g. still being written): tried again next pass
                q = _scan_cache[key]
                # a file whose video we only copied can still be encoded, but not copied again and again
                done = q.get("tagged") or (q.get("remuxed") and w["request"]["encoder"] == "copy")
                (ours if done else fresh).append((f, key))
            r = add_jobs(JobRequest(**w["request"], paths=[rel(f) for f, _ in fresh])) if fresh else {"added": []}
            w.update(seen=[*w["seen"], *(k for _, k in (*fresh, *ours))], added=w["added"] + len(r["added"]),
                     error=None)
        except HTTPException as e:
            w["error"] = str(e.detail)
        except Exception as e:  # noqa: BLE001 - shown with the watch; the other watches still run
            w["error"] = str(e)
        w["last_check"] = now
    if watches:
        _save_jobs()
    if probed:
        _save_scans()


def _names_in(data) -> set[str]:
    """File names under any "path" or "relativePath" in a webhook's JSON: Sonarr's and Radarr's are shaped differently
    and change between versions. Names only, since their folders are mounted elsewhere than ours."""
    if isinstance(data, list):
        return set().union(*map(_names_in, data))
    if not isinstance(data, dict):
        return set()
    found = set().union(*(_names_in(v) for v in data.values()))
    return found | {re.split(r"[\\/]", v)[-1] for k, v in data.items() if k in ("path", "relativePath") and isinstance(v, str)}


@app.post("/api/hooks/new-files")
async def new_files(request: Request):
    """Check the watched folders now instead of at the next interval. Files the body names are taken as complete."""
    global _hook_names
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > 1_000_000:
            raise HTTPException(413, "too long")
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        raise HTTPException(400, "not JSON") from None
    if not (isinstance(data, dict) and data.get("eventType") == "Test"):  # Sonarr's Test button names made-up files
        with _hook_lock:  # a season's import sends one call an episode: they share the pass that's still waiting
            waiting = _hook_names is not None
            _hook_names = (_hook_names or set()) | _names_in(data)
        if not waiting:
            threading.Thread(target=_hook_pass, daemon=True).start()
    return {"watched_folders": sum(not w.get("paused") for w in watches)}


def _watch_loop():
    while True:
        time.sleep(max(60, WATCH_MINUTES * 60))  # a new watch queues its folder itself, so the first pass can wait
        try:
            _watch_pass()
        except Exception as e:  # noqa: BLE001 - logged; the loop must keep running
            print(f"watch pass failed: {e}", flush=True)


def _auto_quality(job, src, info):
    """Measure this file and set the job's quality to the smallest file that meets its VMAF target.
    Skips the job when that would barely shrink the file."""
    s, t = job["settings"], job["settings"]["auto_target"]
    job["phase"] = "measuring"
    folder = os.path.dirname(job["src"])
    with _jobs_cv:  # files in one folder mostly end up near the same quality: start from the last one measured
        near = next((j["settings"]["quality"] for j in reversed(jobs)
                     if j["settings"].get("auto_target") == t and j["settings"]["encoder"] == s["encoder"]
                     and j["settings"]["quality"] is not None and os.path.dirname(j["src"]) == folder), None)
    r = ff.tune(src, info, s, CACHE_ROOT / ff.file_key(src), t,
                keep_going=lambda: job["state"] != "cancelled", on_step=lambda n: job.__setitem__("step", n),
                rule=s.get("auto_rule", "both"), gap=s.get("auto_gap"), first=near)  # jobs queued before rules have none
    if r["quality"] is None:
        job["state"] = "skipped"
        job["error"] = f"no {s['encoder']} quality setting reaches VMAF {t:g} on this file"
        return
    job["vmaf"] = {"vmaf": r["vmaf"], "worst": r["worst"]}
    samples = list(zip(r["bytes"], r["secs"]))
    est = ff.estimate(samples, info, s["audio"])
    if est["low"] is not None and est["low"] < job["size_in"] * (1 - AUTO_MIN_SAVING) < est["high"]:
        # too close to call: sample more spots, which costs seconds, before encoding or skipping the whole file
        job["phase"] = "estimating"
        times = ff.sample_times(info)
        for at in times[::-(-len(times) // MORE_SAMPLES)]:
            if job["state"] == "cancelled":
                return
            with suppress(RuntimeError):  # a damaged spot: the others still count
                samples.append(ff.sample_size(src, info, at, {**s, "quality": r["quality"]}, CACHE_ROOT / ff.file_key(src)))
        est = ff.estimate(samples, info, s["audio"])
    _set_estimate(job, est)
    job["phase"] = "encoding"
    saving = 1 - job["estimate"] / job["size_in"]
    if saving < AUTO_MIN_SAVING:
        job["state"] = "skipped"
        job["error"] = f"would only save {saving:.0%} at VMAF {t:g}: already efficient"
        return
    job["settings"] = {**s, "quality": r["quality"]}
    _save_jobs()


def _check_size(job, src, info):
    """Skips the job when its encode is estimated to come out no smaller than the source."""
    s = job["settings"]
    if job["estimate"] is None:  # folders are queued without an estimate: sample the file now
        job["phase"] = "estimating"
        samples, times = [], ff.sample_times(info)
        bad = RuntimeError("no sample point would encode")
        for t in times:
            if job["state"] == "cancelled":
                return
            try:
                samples.append(ff.sample_size(src, info, t, s, CACHE_ROOT / ff.file_key(src)))
            except RuntimeError as e:  # a damaged stretch of the file: estimate from the points that decode
                bad = e
        if len(samples) < len(times) / 2:  # most of it won't decode, or the encoder itself fails: not the file's spots
            raise bad
        _set_estimate(job, ff.estimate(samples, info, s["audio"]))
    job["phase"] = "encoding"
    if job["estimate"] >= job["size_in"]:
        job["state"] = "skipped"
        job["error"] = f"estimated output is {job['estimate'] / job['size_in'] - 1:.0%} bigger than the original"


def _drive_root(p: Path) -> Path:
    """The highest folder above p that's still on p's drive, stopping at MEDIA_ROOT."""
    dev = p.stat().st_dev
    root = p.parent
    while root != MEDIA_ROOT and root.parent.stat().st_dev == dev:
        root = root.parent
    return root


def _to_trash(job, src: Path):
    """Move src into the trash folder at the top of its own drive: a rename, never a copy."""
    root = _drive_root(src)
    to = root / TRASH_DIR / f"{int(time.time())}-{job['id']}" / src.relative_to(root)
    entry = {"job_id": job["id"], "src": job["src"], "path": rel(to), "until": time.time() + TRASH_DAYS * 86400}
    with _jobs_cv:
        trash.insert(0, entry)  # first: _trash_entry must find it before one left by a crash just before the move
        job["trashed_until"] = entry["until"]
    _save_jobs()  # before the move: a crash right after it must not lose track of the file
    try:
        to.parent.mkdir(parents=True, exist_ok=True)
        src.rename(to)
    except OSError as e:
        with _jobs_cv:
            trash.remove(entry)
            job["trashed_until"] = None
        raise RuntimeError(f"couldn't move it to the trash: {e}") from e
    ff.sync(to.parent)


def _other_links(src: Path) -> list[Path]:
    """Every other name of src's file, found by inode on src's drive under MEDIA_ROOT."""
    st = src.stat()
    found, dirs = [], [_drive_root(src)]
    while dirs and len(found) < st.st_nlink - 1:  # stop once every link is found
        try:
            with os.scandir(dirs.pop()) as it:
                for e in it:
                    s = e.stat(follow_symlinks=False)
                    if s.st_dev != st.st_dev:
                        continue  # another drive: hardlinks can't cross it
                    if e.is_dir(follow_symlinks=False):
                        dirs.append(Path(e.path))
                    elif s.st_ino == st.st_ino and Path(e.path) != src:
                        found.append(Path(e.path))
        except OSError:
            continue  # unreadable folder: a link inside it stays unfound, which keeps the original
    return found


LINKS_SECONDS = 3600
_links: tuple[float, list[Path]] | None = None  # when the libraries were last searched for symlinks, and those found
_links_lock = threading.Lock()  # two jobs finishing together share one search


def _library_links() -> list[Path]:
    """Every symlink in the libraries. shortcut: remembered for LINKS_SECONDS, because a search can take minutes on a
    big library, so a link made since then is missed and left pointing at nothing; watch the folders if that shows up."""
    global _links
    with _links_lock:
        now = time.monotonic()
        if _links is None or now - _links[0] > LINKS_SECONDS:
            _links = now, [Path(e.path) for n in libraries() for e in _walk(MEDIA_ROOT / n) if e.is_symlink()]
        return _links[1]


def _symlinks_to(targets: set[Path]) -> list[tuple[Path, Path]]:
    """(link, target) for each symlink in the libraries that leads to one of targets, directly or through other links."""
    found = []
    for p in _library_links():
        with suppress(OSError, RuntimeError):  # a broken or looping link
            if p.is_symlink() and (t := p.resolve()) in targets:
                found.append((p, t))
    return found


def _repoint(job, links: list[tuple[Path, Path]], moved: dict[Path, Path], final: Path):
    """Point each symlink that led to the deleted original (or to a hardlink of it, now renamed per moved) at the
    encode: same folder and name, the encode's extension, and an absolute or relative target like the link had."""
    for p, was in links:
        to = moved.get(was, final)
        if to == was:  # the encode took that very name: the link already works
            continue
        new = p.with_suffix(final.suffix)
        try:
            if new != p and (new.exists() or new.is_symlink()):
                raise RuntimeError(f"{rel(new)} already exists")
            target = str(to) if os.path.isabs(os.readlink(p)) else os.path.relpath(to, p.parent)
            tmp = new.with_name(f".{new.name}.relink")
            tmp.unlink(missing_ok=True)
            tmp.symlink_to(target)
            tmp.replace(new)  # atomic: the name never goes missing
            if new != p:
                p.unlink()
            job["relinked"].append(rel(new))
        except (OSError, RuntimeError) as e:  # the encode is fine; this link still points at the deleted original
            job["error"] = "; ".join(filter(None, [job["error"], f"symlink {rel(p)} not updated: {e}"]))


class Bigger(Exception):
    """An encode that came out no smaller than its original: never checked, never replaces it."""


def _delete_original(job, src, dst, info):
    """Delete the source only when the finished output plays as long as it does; otherwise keep it and say why.
    Other hardlinks of the source (e.g. a sorted library) would keep its data on disk, so each is first
    swapped for a hardlink to the output: same folder and name, the output's extension. Symlinks to the source are
    pointed at the output once it has its final name."""
    ext = dst.suffix
    try:
        if info.get("clip"):  # refused when it's queued too
            raise RuntimeError("the encode is only a part of it")
        if lost := ff.mp4_losses(job["settings"], info):
            raise RuntimeError(f"an MP4 can't hold its {', '.join(lost)}")
        if src.is_symlink():  # queued before links were resolved: deleting it would free nothing
            raise RuntimeError(f"it's a symlink to {src.resolve()}; queue that file to replace it")
        if job.get("src_key") and ff.file_key(src) != job["src_key"]:  # replaced or edited (an upgrade, a tagger)
            raise RuntimeError("it changed while it was being encoded, so the encode may be of the old file")
        got = ff.probe(dst)["duration"]
        hard = []
        # only shorter is a loss: a longer one means the source's header understated it, and its frames are matched
        if info["duration"] - got > max(2.0, 0.01 * info["duration"]):
            raise RuntimeError(f"output runs {got:.0f} s, source {info['duration']:.0f} s")
        if (n := src.stat().st_nlink - 1) > 0:
            hard = _other_links(src)
            if len(hard) != n:
                raise RuntimeError(f"found {len(hard)} of its {n} other hardlink(s) under the media folder")
            if dst.stat().st_dev != src.stat().st_dev:
                raise RuntimeError("it has other hardlinks and the output is on another drive, so they can't point at it")
            if taken := [p for p in hard if p.with_suffix(ext) != p and p.with_suffix(ext).exists()]:
                raise RuntimeError(f"{rel(taken[0].with_suffix(ext))} already exists")
            for p in hard:
                new = p.with_suffix(ext)
                tmp = new.with_name(f".{new.name}.relink")
                tmp.unlink(missing_ok=True)
                os.link(dst, tmp)
                tmp.replace(new)  # atomic: the name never goes missing
                if new != p:
                    p.unlink()
                ff.sync(new.parent)
                job["relinked"].append(rel(new))
            if src.stat().st_nlink > 1:
                raise RuntimeError("a new hardlink to it appeared while relinking")
        links = _symlinks_to({src.resolve(), *hard})  # a relinked hardlink's old name resolves to itself
        if job.get("trash"):
            _to_trash(job, src)
        else:
            src.unlink()
        ff.sync(src.parent)
        job["original_deleted"] = True
    except Exception as e:  # noqa: BLE001 - the encode itself succeeded; only the delete is abandoned
        job["error"] = f"original kept: {e}"
        return
    if job.get("rename"):
        final = src.with_suffix(ext)
        try:
            if final.exists():  # e.g. the source was X.mp4 and an X.mkv is there too
                raise RuntimeError(f"{rel(final)} already exists")
            dst.rename(final)  # same inode, so relinked hardlinks still point at the encode
            ff.sync(final.parent)
            job.update(dst=rel(final), renamed=True)
        except Exception as e:  # noqa: BLE001 - the encode is fine under its -encoded name
            job["error"] = f"kept the -encoded name: {e}"
    _repoint(job, links, {p: p.with_suffix(ext) for p in hard}, media(job["dst"]))


def _progress(job, duration, clock=time.monotonic):
    """on_progress for ff.encode: the job's progress, plus speed (x realtime) and seconds left from the last minute
    of progress rather than since the start, so a pause doesn't skew them for long after Resume."""
    samples = collections.deque()

    def on_progress(f):
        now = clock()
        job["progress"] = f
        samples.append((now, f))
        while now - samples[0][0] > 60:
            samples.popleft()
        t0, f0 = samples[0]
        if now > t0 and f > f0:
            rate = (f - f0) / (now - t0)  # fraction of the file per second
            job["speed"] = round(rate * duration, 2)
            job["eta"] = round((1 - f) / rate)
    return on_progress


def _notify_request(url: str, title: str, text: str) -> urllib.request.Request:
    """The POST for NOTIFY_URL, shaped for the service its URL points at: Discord webhook, Gotify or ntfy."""
    headers = {"User-Agent": "codec-converter"}  # Discord refuses urllib's default agent
    if re.search(r"//(www\.)?discord(app)?\.com/api/webhooks/", url):
        body, headers["Content-Type"] = json.dumps({"content": f"**{title}**\n{text}"}), "application/json"
    elif urllib.parse.urlsplit(url).path.rstrip("/").endswith("/message"):  # Gotify: .../message?token=...
        body = json.dumps({"title": title, "message": text, "priority": 5})
        headers["Content-Type"] = "application/json"
    else:  # ntfy topic; titles are fixed ASCII, so they're safe in a header, and file names go in the body
        body, headers["Content-Type"], headers["Title"] = text, "text/plain; charset=utf-8", title
    return urllib.request.Request(url, data=body.encode(), headers=headers, method="POST")


def _notify(title: str, text: str):
    """Send in the background: a slow or dead notification server never holds up the queue."""
    if not NOTIFY_URL:
        return

    def send():
        try:
            urllib.request.urlopen(_notify_request(NOTIFY_URL, title, text), timeout=10).close()
        except Exception as e:  # noqa: BLE001 - only logged: a notification is never worth stopping for
            print(f"notification failed: {e}", flush=True)
    threading.Thread(target=send, daemon=True).start()


_batch = {"done": 0, "skipped": 0, "failed": 0, "before": 0, "after": 0}  # since the last "Queue finished"


def _after_job(job):
    """Count a finished job and notify: failures and kept originals at once, a summary when the queue runs dry.
    Nothing per successful encode, so a big folder doesn't send hundreds of messages. Cancelled jobs count nowhere."""
    state = job["state"] if not job.get("quick") else None  # someone is watching a quick convert on the page
    if state in ("done", "skipped", "failed"):
        _batch[state] += 1
    if state == "done":
        _batch["before"] += job["size_in"]
        _batch["after"] += job["size_out"] or 0
        if (job["error"] or "").startswith("original kept"):
            _notify("Original kept", f"{job['src']}\n{job['error']}")
    elif state == "failed":
        # the end, not the start: ffmpeg prints the actual cause last
        _notify("Encode failed", f"{job['src']}\n{(job['error'] or '')[-300:]}")
    with _jobs_cv:
        if any(j["state"] in ("queued", "running") for j in jobs) or not any(_batch[k] for k in ("done", "skipped", "failed")):
            return
        b = dict(_batch)
        _batch.update(done=0, skipped=0, failed=0, before=0, after=0)
    parts = [f"{b[k]} {label}" for k, label in (("done", "encoded"), ("skipped", "skipped"), ("failed", "failed")) if b[k]]
    saved = b["before"] - b["after"]
    if b["done"]:
        parts[-1] += f" · {'saved' if saved >= 0 else 'grew by'} {abs(saved) / 1024**3:.1f} GB"
    _notify("Queue finished", ", ".join(parts))


def _next_job():
    """The job to start now, or None. A quick convert, which someone is waiting for, takes the next free slot before
    anything else, also while the queue is paused or outside ENCODE_HOURS. A job waits while another writes its output
    (Film.mkv and Film.mp4 both make Film-encoded.mkv); the worker that finishes that one picks it next, finds the
    output and skips it."""
    running = [j for j in jobs if j["state"] == "running"]
    busy = {j["dst"] for j in running}
    if len(running) >= queue_state["parallel"]:
        return None
    waiting = [j for j in jobs if j["state"] == "queued" and j["dst"] not in busy]
    return next((j for j in waiting if j.get("quick")), waiting[0] if waiting and _may_start() else None)


def _worker():
    while True:
        with _jobs_cv:
            # outside ENCODE_HOURS nothing wakes the worker when the window opens: check again each minute
            while not (job := _next_job()):
                _jobs_cv.wait(timeout=60 if ENCODE_HOURS else None)
            job["state"] = "running"
        _save_jobs()
        dst = media(job["dst"])
        resume = job.pop("check_only", False)
        try:
            if dst.exists() and not resume:
                job["state"] = "skipped"
                job["error"] = "output already exists"
                continue
            src = media(job["src"])
            if not resume:  # a resumed check keeps the key of the file it encoded
                job["src_key"] = ff.file_key(src)  # before the probe: a change after this keeps the original
            info = ff.probe(src)
            job["size_in"] = info["size"]  # it may have been replaced while the job waited
            copy = job["settings"]["encoder"] == "copy"
            # our own encode under the original's name, or a copy already made; a dropped file is converted regardless
            if not job.get("quick") and (info["remuxed"] if copy else info["tagged"]):
                job["state"] = "skipped"
                job["error"] = f"already {'converted' if copy else 'encoded'} by codec-converter"
                continue
            info = ff.trimmed(info, job["settings"].get("trim"))
            if job["settings"].get("anime", False) is None:  # decided once and kept, so a retry encodes the same
                job["settings"] = {**job["settings"],
                                   "anime": detect_anime(src, info, CACHE_ROOT / ff.file_key(src))}
            if job["settings"].get("crop") is True:  # measured once; the box is kept, so a retry encodes the same
                job["settings"] = with_crop(job["settings"], src, info, CACHE_ROOT / ff.file_key(src))
            if resume:
                pass
            elif job["settings"].get("auto_target") is not None and job["settings"]["quality"] is None:
                _auto_quality(job, src, info)
            elif not job.get("allow_bigger"):
                _check_size(job, src, info)
            if job["state"] != "running":
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)  # an output folder mirrors the source tree
            def set_proc(p, job=job):  # job bound now: the loop rebinds it later
                with _jobs_cv:
                    _procs[job["id"]] = p
                    if job["state"] == "cancelled":  # cancelled before ffmpeg started
                        p.kill()
                    elif job.get("paused"):  # paused while measuring or estimating: freeze it from the start
                        p.send_signal(signal.SIGSTOP)

            def encode_and_check(job=job, src=src, dst=dst, info=info, set_proc=set_proc, encode=True, gpu_decode=True):
                """The encode, then its checks: the error it failed with, or None. A bigger encode isn't checked."""
                job["phase"] = "encoding"
                fussy = not job.get("allow_bigger")
                try:
                    job["size_out"] = (ff.encode(src, dst, job["settings"], info, on_progress=_progress(job, ff.length(info)),
                                                 set_proc=set_proc, gpu_decode=gpu_decode,
                                                 stop_over=job["size_in"] if fussy and job.get("delete_bigger", True) else None)
                                       if encode else dst.stat().st_size)
                except ff.Outgrown as e:
                    return Bigger(str(e))
                job["progress"] = 1.0
                if fussy and job["size_out"] >= job["size_in"]:
                    return Bigger(f"the encode came out {job['size_out'] / job['size_in'] - 1:.0%} bigger than the original")
                job["phase"] = "verifying"
                _save_jobs()  # with the settings this encode used: a restart from here checks it instead of encoding again
                try:
                    keys = ff.check_output(src, info, dst, job["settings"])
                    started = time.monotonic()
                    # the output's own length: an AVI's header can state less than the file holds
                    ff.verify(dst, ff.quick_info(dst)["duration"], job.get("thorough_check", False), keys)
                    # this machine's real speed, for the page's time estimate; a short clip mostly times start-ups
                    if job.get("thorough_check") and ff.length(info) >= 300:
                        w, h = ff.out_size(job["settings"], info)
                        queue_state["thorough_speed"] = round(
                            ff.length(info) * (info["fps"] or 24) * w * h / max(1.0, time.monotonic() - started))
                except ff.ToolBroken:  # says nothing about the encode: the queue pauses and this check runs again
                    raise
                except Exception as e:  # noqa: BLE001 - a timeout counts as failing the check too
                    return e
                return None

            bad = encode_and_check(encode=not resume)
            gpu_decode = True
            if (isinstance(bad, RuntimeError) and not isinstance(bad, ff.AudioBroken) and job["state"] != "cancelled"
                    and ff.gpu_decodes(job["settings"], info)):
                gpu_decode = False  # the checks decode on the CPU, and the GPU may have decoded a frame differently
                dst.unlink(missing_ok=True)
                bad = encode_and_check(gpu_decode=False)
            retry = queue_state["audio_retry"]
            if (isinstance(bad, ff.AudioBroken) and retry and job["state"] != "cancelled"
                    and (job["settings"].get("audio") or {}).get("mode", "copy") == "copy"):
                dst.unlink(missing_ok=True)
                job["settings"] = ff.audio_retry_settings(job["settings"], info, retry)  # a retry encodes the same
                bad = encode_and_check(gpu_decode=gpu_decode)
            with _jobs_cv:
                if job["state"] == "cancelled":  # cancelled while checking: keep the output and the original
                    continue
                if not bad and job.get("delete_original"):
                    job["phase"] = "replacing"  # from here Cancel is refused: it could no longer keep the original
            if isinstance(bad, Bigger):  # never replaces its original, whatever the job asked
                if job.get("delete_bigger", True):
                    dst.unlink(missing_ok=True)
                    job["state"] = "skipped"
                    job["error"] = f"{bad}, so it was deleted; original kept"
                    continue
                job["error"] = f"{bad}; original kept"
            elif bad and job.get("delete_bad_output"):
                dst.unlink(missing_ok=True)
                raise RuntimeError(f"encoded file deleted: {bad}")  # failed, so it can be retried
            elif bad:
                job["error"] = f"original kept: {bad}" if job.get("delete_original") else f"check failed: {bad}"
            elif job.get("delete_original"):
                _delete_original(job, src, dst, info)
            with _jobs_cv:
                _count(job)
                job["state"] = "done"
        except ff.ToolBroken as e:  # every job would fail the same way: stop the queue, keep this job in line
            with _jobs_cv:
                if job.get("quick") and job["state"] != "cancelled":  # a pause doesn't hold these: it would rerun forever
                    job.update(state="failed", error=str(e))
                elif job["state"] != "cancelled":
                    # finished encode, unfinished check: check it again instead of skipping it as "already exists"
                    job.update(state="queued", check_only=job.get("phase") == "verifying")
                queue_state.update(paused=True, reason=str(e))
            _notify("Queue paused", f"{e}\nRebuild or restart the container, then click Resume all.")
        except Exception as e:  # noqa: BLE001 - one bad file must not stop the queue; the error is on the job
            if job["state"] != "cancelled":
                job["state"] = "failed"
                job["error"] = str(e)
        finally:
            job["paused"] = False
            job["speed"] = job["eta"] = None
            _procs.pop(job["id"], None)
            _save_jobs()
            _after_job(job)


app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="static")
