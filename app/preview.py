"""Browsing the libraries and trying settings on one file: stills, clips, the size estimate and VMAF."""
import itertools
import os
import threading
from contextlib import suppress
from typing import Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from . import ffmpeg as ff
from .library import (
    _is_video,
    _not_utf8,
    available,
    detect_anime,
    goals,
    load,
    rel,
    safe_path,
    settings_from,
    with_crop,
)

router = APIRouter()


@router.get("/api/browse")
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
        elif _is_video(c.name):
            with suppress(OSError):  # a link whose target is gone: leave it out
                files.append({"name": c.name, "size": c.stat().st_size})
    return {"path": rel(d), "dirs": dirs, "files": files}


@router.get("/api/sizes")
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


@router.get("/api/probe")
def probe(path: str, crop: bool = False):
    src, info, cache = load(path)
    anime = ff.looks_like_anime(path) or detect_anime(src, info, cache)
    box = ff.detect_crop(src, info, cache) if crop else None  # only asked for: the first time takes a few seconds
    return {**info, "tonemapper": ff.tonemapper_for(info) if info["hdr"] else None, "goals": goals(info), "crop": box, "times": ff.screenshot_times(info["duration"]), "anime": anime,
            "recommended": {goal: ff.recommend(info, available, anime, goal, box) for goal in ("speed", "quality")}}


# hdr: the screen and browser show HDR, so HDR stills come as HDR10 AVIF and clips as 10-bit VP9; tonemap: the encode is tonemapped to SDR
@router.get("/api/still/original")
def still_original(path: str, t: float, thumb: bool = False, hdr: bool = False, tonemap: bool = False):
    src, info, cache = load(path)
    return FileResponse(ff.original_still(src, info, t, cache, thumb, hdr, tonemap))


@router.get("/api/still/encoded")
def still_encoded(path: str, t: float, encoder: str, quality: int | None = None, preset: str | None = None,
                  max_height: int | None = None, anime: bool = False, crop: bool = False, hdr: bool = False,
                  tonemap: bool = False,
                  grain: int = 0):
    src, info, cache = load(path)
    settings = with_crop(settings_from(encoder, quality, preset, max_height=max_height, anime=anime, crop=crop,
                                       tonemap=tonemap, grain=grain), src, info, cache)
    png, nbytes, secs = ff.sample(src, info, t, settings, cache, hdr)
    return FileResponse(png, headers={"X-Sample-Bytes": str(nbytes), "X-Sample-Seconds": str(secs)})


@router.get("/api/clip/original")
def clip_original(path: str, t: float, tonemap: bool = False, hdr: bool = False):
    src, info, cache = load(path)
    return FileResponse(ff.motion(src, info, t, None, cache, tonemap, hdr))


@router.get("/api/clip/encoded")
def clip_encoded(path: str, t: float, encoder: str, quality: int | None = None, preset: str | None = None,
                 max_height: int | None = None, anime: bool = False, crop: bool = False, tonemap: bool = False,
                 grain: int = 0, hdr: bool = False):
    src, info, cache = load(path)
    settings = with_crop(settings_from(encoder, quality, preset, max_height=max_height, anime=anime, crop=crop,
                                       tonemap=tonemap, grain=grain), src, info, cache)
    return FileResponse(ff.motion(src, info, t, settings, cache, hdr=hdr))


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


@router.get("/api/estimate")
def get_estimate(path: str, encoder: str, quality: int | None = None, preset: str | None = None,
                 audio: str = "copy", kbps: int = 128, max_height: int | None = None, anime: bool = False,
                 langs: str = "", crop: bool = False, tonemap: bool = False, container: Container = "mkv",
                 add_stereo: bool = False, grain: int = 0):
    src, info, cache = load(path)
    settings = with_crop(settings_from(encoder, quality, preset, audio, kbps, max_height, anime, langs, crop, tonemap,
                                       container, add_stereo, grain), src, info, cache)
    more = {"losses": ff.mp4_losses(settings, info), "hdr_losses": ff.hdr_losses(settings, info),
            "hdr": ff.hdr_report(settings, info),
            "padded": ff.padded_size(settings, info),
            # stream indexes the output leaves in, so the page can mark the rest as dropped
            "kept": [t["index"] for t in itertools.chain(*ff.output_streams(settings, info))]}
    ff.video_args(settings, info)  # says why when it can't be encoded or copied like this, before any work
    if encoder == "copy":  # nothing to sample: the video's bytes are the source's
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


@router.get("/api/tune")
def get_tune(path: str, encoder: str, target: float | None = None, preset: str | None = None,
             max_height: int | None = None, anime: bool = False, crop: bool = False, rule: Rule = "both",
             gap: float | None = None, tonemap: bool = False,
             grain: int = 0):
    """Smallest-file quality for this file that meets the VMAF target, with this encoder, preset and size."""
    src, info, cache = load(path)
    base = with_crop(settings_from(encoder, None, preset, max_height=max_height, anime=anime, crop=crop,
                                   tonemap=tonemap, grain=grain),
                     src, info, cache)
    _measurable(encoder)
    t, g = _target(target), _gap(rule, gap)
    # one search per encoder at a time: the recommendation and Auto quality may use different encoders
    st = _background(f"tune:{encoder}", (*_est_key(src, {**base, "quality": None}), t, rule, g),
                     lambda keep, step: ff.tune(src, info, base, cache, t, keep, step, rule, g))
    return _with_estimate(st, info, lambda r: r["quality"] is not None, t, rule, g)


@router.get("/api/score")
def get_score(path: str, encoder: str, quality: int | None = None, preset: str | None = None,
              max_height: int | None = None, target: float | None = None, anime: bool = False,
              crop: bool = False, rule: Rule = "both", gap: float | None = None, tonemap: bool = False,
              grain: int = 0):
    """VMAF of the user's current video settings on this file; target and rule only set the pass/fail it reports."""
    src, info, cache = load(path)
    settings = with_crop(settings_from(encoder, quality, preset, max_height=max_height, anime=anime, crop=crop,
                                       tonemap=tonemap, grain=grain),
                         src, info, cache)
    _measurable(encoder)
    t, g = _target(target), _gap(rule, gap)
    st = _background("score", _est_key(src, settings),
                     lambda keep, step: ff.score(src, info, settings, cache, keep, step))
    return _with_estimate(st, info, lambda r: True, t, rule, g)
