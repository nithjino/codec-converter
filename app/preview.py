"""Browsing the libraries and trying settings on one file: stills, clips, the size estimate and VMAF."""
import itertools
import os
import threading
from contextlib import suppress
from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse

from . import ffmpeg as ff
from .library import (
    Container,
    Rule,
    available,
    check_measurable,
    clip_gap,
    detect_anime,
    goals,
    is_video,
    load,
    not_utf8,
    rel,
    safe_path,
    settings_from,
    vmaf_target,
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
        if c.name.startswith(".") or not_utf8(c.name):  # queueing the folder names those
            continue
        if c.is_dir():
            dirs.append(c.name)
        elif is_video(c.name):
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
        if c.is_dir() and not c.name.startswith(".") and not not_utf8(c.name):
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


@dataclass
class VideoOptions:
    """The encode settings that change the picture: what every preview and measurement below asks for."""
    encoder: str
    quality: int | None = None
    preset: str | None = None
    max_height: int | None = None
    anime: bool = False
    crop: bool = False
    tonemap: bool = False
    grain: int = 0


Video = Annotated[VideoOptions, Depends()]


def _open(path, video: VideoOptions, **audio):
    """(file, its details, its cache folder, the encode settings for it)."""
    src, info, cache = load(path)
    return src, info, cache, with_crop(settings_from(**vars(video), **audio), src, info, cache)


# hdr: the screen and browser show HDR, so HDR stills come as HDR10 AVIF and clips as 10-bit VP9; tonemap: the encode is tonemapped to SDR
@router.get("/api/still/original")
def still_original(path: str, t: float, thumb: bool = False, hdr: bool = False, tonemap: bool = False):
    src, info, cache = load(path)
    return FileResponse(ff.original_still(src, info, t, cache, thumb, hdr, tonemap))


@router.get("/api/still/encoded")
def still_encoded(path: str, t: float, video: Video, hdr: bool = False):
    src, info, cache, settings = _open(path, video)
    png, nbytes, secs = ff.sample(src, info, t, settings, cache, hdr)
    return FileResponse(png, headers={"X-Sample-Bytes": str(nbytes), "X-Sample-Seconds": str(secs)})


@router.get("/api/clip/original")
def clip_original(path: str, t: float, tonemap: bool = False, hdr: bool = False):
    src, info, cache = load(path)
    return FileResponse(ff.motion(src, info, t, None, cache, tonemap, hdr))


@router.get("/api/clip/encoded")
def clip_encoded(path: str, t: float, video: Video, hdr: bool = False):
    src, info, cache, settings = _open(path, video)
    return FileResponse(ff.motion(src, info, t, settings, cache, hdr=hdr))


# ---------- size estimate ----------
# Samples for one (file, video settings) are encoded in the background. Only the most recently
# requested estimate keeps running, so dragging the quality slider doesn't pile up work.

estimates: dict[tuple, dict] = {}
_est_lock = threading.Lock()
_est_current: list = [None]


def estimate_key(src, settings):
    return ff.file_key(src), ff.settings_key(settings)


def _run_estimate(key, src, info, settings, cache, times):
    st = estimates[key]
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
def get_estimate(path: str, video: Video, audio: str = "copy", kbps: int = 128, langs: str = "",
                 container: Container = "mkv", add_stereo: bool = False):
    src, info, cache, settings = _open(path, video, audio=audio, kbps=kbps, langs=langs, container=container,
                                       add_stereo=add_stereo)
    more = {"losses": ff.mp4_losses(settings, info), "hdr_losses": ff.hdr_losses(settings, info),
            "dropped": ff.dropped_tracks(info, settings),
            "hdr": ff.hdr_report(settings, info),
            "padded": ff.padded_size(settings, info),
            # stream indexes the output leaves in, so the page can mark the rest as dropped
            "kept": [t["index"] for t in itertools.chain(*ff.output_streams(settings, info))]}
    ff.video_args(settings, info)  # says why when it can't be encoded or copied like this, before any work
    if video.encoder == "copy":  # nothing to sample: the video's bytes are the source's
        return {**ff.estimate([(info["video_bitrate"] / 8, 1)], info, settings["audio"]), "done": 0, "of": 0,
                "error": None, **more}
    times = ff.sample_times(info)
    key = estimate_key(src, settings)
    with _est_lock:
        st = estimates.setdefault(key, {"samples": {}, "running": False, "error": None})
        _est_current[0] = key
        if not st["running"] and len(st["samples"]) < len(times) and not st["error"]:
            st["running"] = True
            threading.Thread(target=_run_estimate, args=(key, src, info, settings, cache, times),
                             daemon=True).start()
        if st["error"]:
            estimates.pop(key)  # reported once below; the next request tries again (done samples are on disk)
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


def _with_estimate(st, info, ok, target, rule, gap):
    r = st["result"]
    worst_at = None  # the middle of the lowest clip: a still there is encoded from that clip
    if r and r.get("hardest"):  # none when no quality passed
        start, secs = ff.score_clips(info)[r["hardest"][0]]
        worst_at = round(start + secs / 2, 3)
    est = ff.estimate(list(zip(r["bytes"], r["secs"])), info, {"mode": "copy"}) if r and ok(r) else None
    return {"running": st["running"], "step": st["step"], "error": st["error"], "result": r, "estimate": est,
            "clips": ff.tune_clips(info),
            "worst_at": worst_at,
            "target": target, "rule": rule, "gap": gap, "floor": ff.floor(target, rule, gap),
            "passes": bool(r and ok(r) and ff.passes(r, target, rule, gap))}


@router.get("/api/tune")
def get_tune(path: str, video: Video, target: float | None = None, rule: Rule = "both", gap: float | None = None):
    """Smallest-file quality for this file that meets the VMAF target, with this encoder, preset and size."""
    src, info, cache, base = _open(path, video)
    check_measurable(video.encoder)
    t, g = vmaf_target(target), clip_gap(rule, gap)
    # one search per encoder at a time: the recommendation and Auto quality may use different encoders
    st = _background(f"tune:{video.encoder}", (*estimate_key(src, {**base, "quality": None}), t, rule, g),
                     lambda keep, step: ff.tune(src, info, base, cache, t, keep, step, rule, g))
    return _with_estimate(st, info, lambda r: r["quality"] is not None, t, rule, g)


@router.get("/api/score")
def get_score(path: str, video: Video, target: float | None = None, rule: Rule = "both", gap: float | None = None):
    """VMAF of the user's current video settings on this file; target and rule only set the pass/fail it reports."""
    src, info, cache, settings = _open(path, video)
    check_measurable(video.encoder)
    t, g = vmaf_target(target), clip_gap(rule, gap)
    st = _background("score", estimate_key(src, settings),
                     lambda keep, step: ff.score(src, info, settings, cache, keep, step))
    return _with_estimate(st, info, lambda r: True, t, rule, g)
