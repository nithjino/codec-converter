"""The encode queue as the page sees it: adding, holding, retrying and clearing jobs, and the totals.

Jobs are saved to JOBS_FILE on every state change (not on progress ticks) and reloaded at startup. worker.py runs them."""
import itertools
import json
import os
import re
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from . import ffmpeg as ff
from .library import (
    CACHE_ROOT,
    HISTORY_FILE,
    JOBS_FILE,
    MAX_PARALLEL,
    PARALLEL_JOBS,
    QUEUE_FILE,
    TOTALS_FILE,
    TRASH_DIR,
    TRASH_FILE,
    Container,
    Rule,
    available,
    check_measurable,
    clip_gap,
    config,
    detector,
    drive_away,
    drives_away,
    encoded_path,
    load_drives,
    load_json,
    media,
    note_drives,
    probe_cache,
    rel,
    safe_path,
    save_json,
    settings_from,
    videos_under,
    vmaf_target,
)
from .preview import estimate_key, estimates

router = APIRouter()

jobs: list[dict] = []
job_ids = itertools.count(1)  # replaced at startup, so other files use queue.job_ids
jobs_cv = threading.Condition()
procs: dict[int, subprocess.Popen] = {}


def save_jobs(flush=False) -> bool:
    """Whether everything was saved. flush: onto the disk itself, so a power cut can't lose it."""
    with jobs_cv:  # held for the write too: two threads must not share the tmp file
        try:
            for path, data in ((JOBS_FILE, jobs), (TOTALS_FILE, totals), (QUEUE_FILE, queue_state), (TRASH_FILE, trash),
                               (HISTORY_FILE, history)):
                save_json(path, data)
            for path in (JOBS_FILE, TRASH_FILE, CACHE_ROOT) if flush else ():
                ff.sync(path)
        except OSError as e:  # disk full etc.: the queue carries on in memory instead of killing the worker
            print(f"saving the queue failed: {e}", flush=True)
            return False
    return True


totals = {"before": 0, "after": 0}
history: dict[str, dict[str, list[int]]] = {}  # {day, or "earlier": {library, or "": [files, bytes before, bytes after]}}
queue_state: dict = {"paused": False, "reason": None,  # why the queue paused itself
                     "parallel": PARALLEL_JOBS, "gpu_decode": True,
                     "deinterlace": False,  # off: it can leave artifacts, so interlaced videos are refused instead
                     "stream_pause": False,  # pause while someone is watching on Jellyfin or Plex
                     "watching": None,  # the server someone is watching on, while that pauses the queue
                     "audio_retry": None,  # the codec to encode the audio with when copied audio is damaged; None: don't retry
                     "thorough_speed": None,  # pixels/s the last Thorough check decoded, for the page's time estimate
                     # [seconds, jobs] measured before an encode and [seconds, source bytes] spent after it: see learn_time
                     "times": {"auto": [0, 0], "fixed": [0, 0], "thorough": [0, 0], "sampled": [0, 0]}}
trash: list[dict] = []  # {job_id, src, path, until}: apart from the jobs, so dismissing a job never orphans a file


def in_window(hour: int, spec: str) -> bool:
    """True when jobs may start at this hour. spec "1-8" is 01:00-07:59, "22-6" wraps past midnight, "" is always."""
    if not spec:
        return True
    m = re.fullmatch(r"(\d{1,2})\s*-\s*(\d{1,2})", spec)
    if not m or int(m[1]) > 23 or int(m[2]) > 24:
        raise ValueError(f"encode hours must look like 1-8 or 22-6, not {spec!r}")
    start, end = int(m[1]), int(m[2]) % 24
    return start <= hour < end if start < end else hour >= start or hour < end


def _record(day, library, files, before, after):
    e = history.setdefault(day, {}).setdefault(library, [0, 0, 0])
    e[:] = e[0] + files, e[1] + before, e[2] + after


def _load_history():
    history.clear()
    if (saved := load_json(HISTORY_FILE, "starting from what is known without it")) is not None:
        history.update(saved)
        return
    for j in jobs:
        if j["state"] == "done" and j["size_out"] is not None and not j.get("quick"):
            _record("earlier", j["src"].split("/")[0], 1, j["size_in"], j["size_out"])
    known = [sum(e[i] for e in history.get("earlier", {}).values()) for i in (1, 2)]
    if totals["before"] > known[0]:  # jobs cleared from the list: only their sizes are left
        _record("earlier", "", 0, totals["before"] - known[0], max(0, totals["after"] - known[1]))


def count_saved(job):
    if job.get("quick"):  # a file someone converted to send, not library space saved
        return
    totals["before"] += job["size_in"]
    totals["after"] += job["size_out"]
    _record(time.strftime("%Y-%m-%d"), job["src"].split("/")[0], 1, job["size_in"], job["size_out"])


def _load_switches():
    queue_state.update(load_json(QUEUE_FILE, "the queue isn't paused") or {})
    queue_state["watching"] = None  # asked again; without the server in .env, nothing would ever clear it
    ff.options.GPU_DECODE = queue_state["gpu_decode"]
    ff.options.DEINTERLACE = queue_state["deinterlace"]


def _load_totals():
    if (saved := load_json(TOTALS_FILE, "counting what's finished in the list")) is not None:
        totals.update(saved)
    else:
        for j in jobs:
            if j["state"] == "done" and j["size_out"] is not None:
                count_saved(j)


def _load_trash():
    trash[:] = load_json(TRASH_FILE, f"files under {TRASH_DIR} folders must be removed by hand") or []


def load_queue():
    """Everything saved about the queue, at startup."""
    load_drives()
    _load_jobs()  # asks which drives are away
    _load_switches()
    _load_totals()  # counts the jobs when there are no totals yet
    _load_history()  # starts from the jobs and the totals when there is none yet
    _load_trash()


@router.get("/api/totals")
def get_totals():
    return totals


@router.get("/api/history")
def get_history():
    with jobs_cv:  # the worker adds to it
        return json.loads(json.dumps(history))


@router.delete("/api/totals")
def reset_totals():
    with jobs_cv:
        totals.update(before=0, after=0)
    save_jobs()
    return totals


# The Queue panel's Show menu: the page fetches one of these at a time, and Copy takes the same jobs
JOB_FILTERS = {"all": lambda j: True, "running": lambda j: j["state"] == "running",
               "queued": lambda j: j["state"] == "queued", "done": lambda j: j["state"] == "done",
               "skipped": lambda j: j["state"] == "skipped", "failed": lambda j: j["state"] == "failed",
               "held": lambda j: j["state"] == "held" or bool(j.get("paused"))}


@router.get("/api/queue")
def get_queue():
    left, n = _time_left()
    gone = drives_away()
    with jobs_cv:  # counts for the queue badge and Show menu, so the page never needs every job
        counts = {name: sum(map(keep, jobs)) for name, keep in JOB_FILTERS.items()}
        running = next((j["progress"] for j in jobs if j["state"] == "running"), None)
        away = {d for j in jobs if gone and j["state"] == "queued" and (d := drive_away(j["src"], j["dst"], away=gone))}
    return {**queue_state, "away": sorted(away),  # the drives that waiting jobs need and that aren't mounted
            "hours": config["encode_hours"], "in_window": in_window(time.localtime().tm_hour, config["encode_hours"]),
            "left": left, "left_jobs": n, "counts": counts, "running_progress": running}


def time_kinds(job):
    """Which of queue_state["times"] a job's work before its encode and after it count towards."""
    s = job["settings"]
    return ("auto" if s.get("auto_target") is not None and s.get("quality") is None else "fixed",
            "thorough" if job.get("thorough_check") else "sampled")


def learn_time(kind, seconds, units):
    """Add a finished job's time to its kind's average, in which older jobs count for less and less."""
    with jobs_cv:
        s, u = queue_state["times"][kind]
        queue_state["times"][kind] = [s * 0.9 + seconds, u * 0.9 + units]


def _time_for(kind, units):
    s, u = queue_state["times"][kind]
    return s / u * units if u else 0  # none finished yet: nothing to go on


def _time_after(job):
    """Seconds the job's check, and replacing its original, still take."""
    t = _time_for(time_kinds(job)[1], job["size_in"])
    if job.get("eta") is not None and job.get("phase") in ("verifying", "replacing"):  # no eta: a check yet to resume
        t = max(0, t - (time.monotonic() - job["encoded_at"]))
    return t


def _time_left():
    """(seconds, jobs) until the queue is done, or (None, 0) while nothing is encoding. Held jobs don't count.
    shortcut: assumes the queue keeps encoding at the running jobs' combined bytes/s, and that measuring and checking
    take what they took for the jobs before; per-file durations would need a probe each."""
    with jobs_cv:
        library = [j for j in jobs if not j.get("quick")]  # a quick convert's speed says nothing about the queue's
        runs = [j for j in library if j["state"] == "running" and j.get("eta") is not None]
        if not runs:
            return None, 0
        # one still being measured has its whole encode to go, like a queued one
        waiting = [j for j in library if j["state"] == "queued" or (j["state"] == "running" and j.get("eta") is None)]
        n = len(runs) + len(waiting)
        left = sum(j["size_in"] * (1 - j["progress"]) for j in runs) + sum(j["size_in"] for j in waiting)
        around = sum(_time_for(time_kinds(j)[0], 1) for j in waiting) + sum(map(_time_after, runs + waiting))
        # the measured rate, not bytes left / eta: that is 0 while a finished encode is being checked
        bytes_per_s = sum(j["size_in"] * j["rate"] for j in runs)
    return round(left / max(bytes_per_s, 1) + around / min(queue_state["parallel"], n)), n


class QueueState(BaseModel):
    paused: bool | None = None
    parallel: int | None = Field(None, ge=1, le=MAX_PARALLEL)
    gpu_decode: bool | None = None
    deinterlace: bool | None = None
    stream_pause: bool | None = None
    audio_retry: Literal["off", "opus", "aac"] | None = None  # re-encode the audio when copied audio is damaged


@router.post("/api/queue")
def set_queue(req: QueueState):
    """Pause or resume starting jobs, set how many run at once, whether they decode on the GPU and whether they
    deinterlace; a running job always finishes as it started."""
    with jobs_cv:
        if req.paused is not None:
            queue_state.update(paused=req.paused, reason=None)
        if req.parallel is not None:
            queue_state["parallel"] = req.parallel
        if req.gpu_decode is not None:
            queue_state["gpu_decode"] = ff.options.GPU_DECODE = req.gpu_decode
        if req.deinterlace is not None:
            queue_state["deinterlace"] = ff.options.DEINTERLACE = req.deinterlace
        if req.stream_pause is not None:
            queue_state["stream_pause"] = req.stream_pause
        if req.audio_retry is not None:
            queue_state["audio_retry"] = None if req.audio_retry == "off" else req.audio_retry
        jobs_cv.notify_all()
    save_jobs()
    return get_queue()


def tidy_cut_short(j):
    """For a job that a restart interrupted, once its drives are there: delete its half-written file, and see whether only
    its check was cut short."""
    j.update(check_only=False, cut_short=False)
    try:
        ff.partial_path(media(j["dst"])).unlink(missing_ok=True)
        # cut short while checking its finished encode, original untouched: check that file, don't encode again
        # (one whose files were being moved is left to replacing.finish_interrupted)
        j["check_only"] = (not j["moving"] and j.get("phase") in ("verifying", "replacing") and (media(j["dst"])).exists()
                           and ff.file_key(media(j["src"])) == j.get("src_key"))
    except OSError as e:  # e.g. its drive isn't mounted: never stop the app starting
        print(f"couldn't tidy up job {j['id']}: {e}", flush=True)


def _load_jobs():
    global job_ids
    if (loaded := load_json(JOBS_FILE, "the queue starts empty")) is None:
        return
    for j in loaded:
        for k, v in (("relinked", []), ("rename", False), ("trash", False), ("renamed", False), ("trashed_until", None),
                     ("delete_bigger", True), ("src_key", None), ("quick", False), ("allow_bigger", False),
                     ("est_range", None), ("linked", "follow"), ("waits_for_links", False), ("moving", None),
                     ("rate", None), ("encoded_at", None), ("cut_short", False)):
            j.setdefault(k, v)  # saved by a version without it
        if j["state"] == "running":  # interrupted by the restart: it starts over, so its half-written file is useless
            j.update(state="queued", progress=0.0, paused=False, speed=None, eta=None, check_only=False)
            if not j["moving"] and drive_away(j["src"], j["dst"]):
                j["cut_short"] = True  # the worker tidies up once the drive is there
            else:  # now, not when it reruns: it may be cancelled or skipped first, and the file linger, hidden
                tidy_cut_short(j)
    with jobs_cv:
        jobs[:] = loaded
        job_ids = itertools.count(max((j["id"] for j in jobs), default=0) + 1)


class EncodeOptions(BaseModel):
    """What a library job and a quick convert can both ask for."""
    quality: int | None = None
    preset: str | None = None
    audio: str = "copy"
    kbps: int = 128
    max_height: int | None = None
    auto_target: float | None = None  # Auto quality: measure each file and pick quality to meet this VMAF
    vmaf_rule: Rule = "both"  # with auto_target: what must reach it (ff.RULES)
    vmaf_gap: float | None = None  # with vmaf_rule average: how far under the target a clip may score; None: no limit
    anime: bool | None = None  # None: decided per file from its path (a folder can mix anime and live action)
    delete_bad_output: bool = False  # delete the encode if it fails the decode check; False: keep it, flagged
    thorough_check: bool = False  # decode every frame and all the audio; False: read it all, decode 20 samples
    delete_bigger: bool = True  # delete an encode that came out bigger than its original (which is always kept)
    tonemap: bool = False  # HDR files are tonemapped to SDR; SDR files are encoded as usual
    langs: str = ""  # keep only these audio/subtitle languages, e.g. "eng, jpn"; empty: all tracks
    add_stereo: bool = False  # add a stereo mix with clearer dialogue to files that only have surround
    grain: int = 0  # film grain taken out and recreated by the player, 1 to 50; 0: encoded like any detail
    crop: bool = False  # cut off black bars, measured per file when the job starts
    container: Container = "mkv"
    start: float | None = Field(None, ge=0)  # keep only this part of the video, in seconds
    end: float | None = Field(None, gt=0)
    deinterlace: bool = False  # even with Deinterlace off in Settings


class JobRequest(EncodeOptions):
    paths: list[str]
    encoder: str
    output: str | None = None  # folder to mirror outputs into, by their path under MEDIA_ROOT; None: next to the original
    delete_original: bool = False  # delete the source once its encode is done and checked
    rename: bool = False  # the encode takes the original's name (as .mkv); an original that's kept becomes X-original
    trash: bool = False  # with delete_original: move the original to a trash folder for config's trash_days instead
    # with delete_original, when the original has other hardlinks, such as a torrent that's still seeding: point them at
    # the encode, skip the file, or hold the job until they are gone
    linked: Literal["follow", "skip", "wait"] = "follow"
    fit_mb: float | None = Field(None, gt=0, le=1e6)  # make a file no bigger than this, whatever quality that allows
    watch_only: bool = False  # a watch that leaves the folder's current videos alone and queues only new ones


WAITING = ("queued", "running", "held")  # jobs not finished: a file in one of these isn't queued again


def job_settings(req: JobRequest) -> dict:
    """The encode settings a request asks for, checked."""
    settings = settings_from(req.encoder, req.quality, req.preset, req.audio, req.kbps, req.max_height,
                             langs=req.langs, crop=req.crop, tonemap=req.tonemap, container=req.container,
                             add_stereo=req.add_stereo and req.fit_mb is None,  # a size limit has room for one track
                             grain=req.grain if req.fit_mb is None else 0)  # and is always x264
    if req.tonemap and not ff.options.TONEMAP:
        raise HTTPException(400, "this machine can't tonemap HDR to SDR")
    if req.fit_mb is not None:
        if "libx264" not in available:
            raise HTTPException(400, "a size limit needs the libx264 encoder, which doesn't work here")
        e = ff.ENCODERS["libx264"]  # two passes hit a size; the GPU encoders can only aim near it
        settings |= {"encoder": "libx264", "quality": e["qdef"], "preset": e["pdef"], "fit_bytes": int(req.fit_mb * 1e6)}
    elif req.auto_target is not None:
        check_measurable(req.encoder)
        settings |= {"quality": None, "auto_target": vmaf_target(req.auto_target),  # quality is set per file
                     "auto_rule": req.vmaf_rule, "auto_gap": clip_gap(req.vmaf_rule, req.vmaf_gap)}
    if req.start or req.end:
        settings["trim"] = [req.start, req.end]
    if req.deinterlace:
        settings["deinterlace"] = True
    return settings


def new_job(src: Path, dst: Path, settings, req: JobRequest) -> dict:
    est = estimates.get(estimate_key(src, settings)) if not settings.get("trim") else None
    job = {"id": None, "src": rel(src), "dst": rel(dst),  # id: given when it joins the queue
           "settings": settings, "state": "queued", "progress": 0.0, "error": None,
           "size_in": src.stat().st_size, "size_out": None, "estimate": None, "est_range": None,
           # filled in later by Auto; created now so a job never gains keys while being serialised
           "phase": None, "step": 0, "vmaf": None,
           "hdr": None,  # what becomes of its HDR (ff.hdr_report), known once it starts
           "delete_original": req.delete_original, "delete_bad_output": req.delete_bad_output,
           "thorough_check": req.thorough_check, "delete_bigger": req.delete_bigger,
           # a copied video is as big as it was, and a file for sending may need more bytes to play everywhere
           "allow_bigger": settings["encoder"] == "copy" or "fit_bytes" in settings, "quick": False,
           "src_key": None,  # the source's size and time when its encode starts
           "original_deleted": False, "relinked": [],
           "linked": req.linked, "waits_for_links": False,  # the second: held by the worker, not by the user
           "rename": req.rename, "trash": req.trash, "renamed": False, "trashed_until": None,
           "moving": None,  # what replacing.py is about to move, until it's all done
           "cut_short": False,  # by a restart, and not tidied up yet: its drive wasn't mounted
           "paused": False, "speed": None, "eta": None, "rate": None,
           "encoded_at": None}  # time.monotonic() when its encode ended and the check began
    if est:
        info, samples = probe_cache[ff.file_key(src)], list(est["samples"].values())
        if len(samples) >= len(ff.sample_times(info)):  # still sampling: a few spots could skip the file, so the job takes its own
            set_estimate(job, ff.estimate(samples, info, settings["audio"]))
    return job


def set_estimate(job, est):
    job["estimate"] = est["total"]
    job["est_range"] = None if est["low"] is None else [round(est["low"]), round(est["high"])]


@router.post("/api/jobs")
def add_jobs(req: JobRequest):
    settings = job_settings(req)
    out = safe_path(req.output) if req.output else None
    if out and not out.is_dir():
        raise HTTPException(400, "output folder is not a directory")
    if out and (d := drive_away(rel(out))):
        raise HTTPException(409, f"the output folder's drive, {d}, isn't mounted")
    if req.trash and not req.delete_original:
        raise HTTPException(400, "trashing the original needs delete_original")
    if req.rename and out:
        raise HTTPException(400, "the encode can only take the original's name when it's saved next to it")
    if (trim := settings.get("trim")) and not (len(req.paths) == 1 and safe_path(req.paths[0]).is_file()):
        raise HTTPException(400, "a trim is for one file at a time")
    if (req.delete_original or req.rename) and (trim or req.fit_mb):  # both leave out part of the original
        raise HTTPException(400, "a trimmed or size-limited copy can't replace the original or take its name")
    ext = f".{req.container}"
    added, already_encoded, bad_names = [], 0, []
    # walked before taking the lock: a big library takes a while, and Pause, Cancel and the workers wait on it
    walked = {p: videos_under(safe_path(p), bad_names) for p in req.paths}
    note_drives({f.parent for files in walked.values() for f in files} | ({out} if out else set()))
    with jobs_cv:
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
            job = new_job(f, dst, {**settings, "anime": anime if req.anime is None else req.anime}, req)
            active.add(src)
            new.append(job)
    with jobs_cv:
        active = {j["src"] for j in jobs if j["state"] in WAITING}  # again: another request may have queued some meanwhile
        for job in new:
            if job["src"] not in active:
                job["id"] = next(job_ids)
                jobs.append(job)
                added.append(job["id"])
        jobs_cv.notify_all()
    save_jobs()
    return {"added": added, "already_encoded": already_encoded, "bad_names": [rel(Path(n)) for n in bad_names]}


@router.get("/api/jobs")
def list_jobs(show: str = "all", q: str = "", limit: int | None = None):
    """The jobs one Show filter keeps whose path contains q (any case), in queue order; the first limit of them
    when given. X-Total says how many matched in all."""
    keep = JOB_FILTERS.get(show)
    if keep is None:
        raise HTTPException(400, f"show must be one of {', '.join(JOB_FILTERS)}")
    q = q.casefold()
    with jobs_cv:  # json.dumps directly: FastAPI's own encoder takes ~1 s on 11k jobs
        shown = [j for j in jobs if keep(j) and (not q or q in j["src"].casefold())]
        return Response(json.dumps(shown[:limit]), media_type="application/json", headers={"X-Total": str(len(shown))})


@router.get("/api/jobs/{job_id}")
def get_job(job_id: int):
    return find_job(job_id)


@router.get("/api/jobs/{job_id}/download")
def download(job_id: int, inline: bool = False):
    """A finished job's file; inline: to play on the page."""
    job = find_job(job_id)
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


@router.delete("/api/jobs")
def clear_jobs(which: str):
    """Clear finished jobs ("completed"), only successful ("done"), failed ("failed") or skipped ("skipped") ones,
    or every job not running ("all"); a running job finishes first. All but "failed" and "skipped" start the
    all-time totals again from zero: those jobs never counted toward them. A job whose original is in the trash
    stays, since only it can restore the original. So does one whose files a crash left half moved, and quick converts,
    which go with their upload (purge_quick)."""
    drop = {"completed": lambda s: s not in WAITING, "all": lambda s: s != "running",
            "done": lambda s: s == "done", "failed": lambda s: s == "failed",
            "skipped": lambda s: s == "skipped"}.get(which)
    if drop is None:
        raise HTTPException(400, "which must be completed, done, failed, skipped or all")
    with jobs_cv:
        in_trash = {(t["job_id"], t["src"]) for t in trash}
        jobs[:] = [j for j in jobs if j.get("quick") or j.get("moving") or not drop(j["state"]) or (j["id"], j["src"]) in in_trash]
        if which not in ("failed", "skipped"):
            totals.update(before=0, after=0)
    save_jobs()
    return {"ok": True}


def _requeue(job):
    """A failed job back in line, at the back like a re-add. An Auto quality it already measured is kept."""
    job.update(state="queued", progress=0.0, error=None, size_out=None, phase=None, step=0,
               original_deleted=False, paused=False, speed=None, eta=None)
    jobs.append(job)


@router.post("/api/jobs/retry-failed")
def retry_failed():
    """Queue every failed job again, except quick converts and ones whose file is gone or already waiting in the queue."""
    missing = 0
    with jobs_cv:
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
        jobs_cv.notify_all()
    save_jobs()
    return {"retried": retried, "missing": missing}


@router.post("/api/jobs/{job_id}/retry")
def retry_job(job_id: int):
    with jobs_cv:
        job = find_job(job_id)
        if job["state"] != "failed":
            raise HTTPException(409, "only a failed job can be retried")
        if any(j["src"] == job["src"] and j["state"] in WAITING for j in jobs):
            raise HTTPException(409, "this file is already in the queue")
        jobs.remove(job)
        _requeue(job)
        jobs_cv.notify_all()
    save_jobs()
    return {"ok": True}


class Toggle(BaseModel):
    on: bool


def find_job(job_id: int) -> dict:
    job = next((j for j in jobs if j["id"] == job_id), None)
    if job is None:
        raise HTTPException(404, "no such job")
    return job


def trash_entry(job):
    return next((t for t in trash if t["job_id"] == job["id"] and t["src"] == job["src"]), None)


class HoldMany(BaseModel):
    on: bool
    q: str = ""


@router.post("/api/jobs/hold")
def hold_jobs(req: HoldMany):
    """Hold every waiting job whose path contains q (every one when q is empty), or release every such held one:
    set a queue aside while a newer folder encodes, then put it back in line where it was. Not quick converts."""
    q = req.q.casefold()
    with jobs_cv:
        hit = [j for j in jobs if j["state"] == ("queued" if req.on else "held") and q in j["src"].casefold()
               and not j.get("quick")]
        for j in hit:
            j.update(state="held" if req.on else "queued", waits_for_links=False)
        jobs_cv.notify_all()
    save_jobs()
    return {"changed": len(hit)}


@router.post("/api/jobs/{job_id}/hold")
def hold_job(job_id: int, req: Toggle):
    """Hold a waiting job (the queue skips it and starts the next one) or release it back to its place in line."""
    with jobs_cv:
        job = find_job(job_id)
        if job["state"] != ("queued" if req.on else "held"):
            raise HTTPException(409, "only a waiting job can be held" if req.on else "this job isn't held")
        job.update(state="held" if req.on else "queued", waits_for_links=False)
        jobs_cv.notify_all()
    save_jobs()
    return {"ok": True}


@router.post("/api/jobs/{job_id}/pause")
def pause_job(job_id: int, req: Toggle):
    """Freeze the running job's ffmpeg in place, or let it carry on from the same frame. Asked for while Auto
    measures or the size is estimated, the encode is frozen as soon as it starts."""
    with jobs_cv:
        job = find_job(job_id)
        if job["state"] != "running" or job.get("phase") in ("verifying", "replacing"):
            raise HTTPException(409, "only a running encode can be paused")
        job["paused"] = req.on
        if p := procs.get(job_id):
            p.send_signal(signal.SIGSTOP if req.on else signal.SIGCONT)  # a no-op once ffmpeg has exited
    save_jobs()
    return {"ok": True}


@router.post("/api/jobs/{job_id}/top")
def job_to_top(job_id: int):
    """Move a queued job to the front of the waiting ones, so it starts next: after any quick converts."""
    with jobs_cv:
        job = find_job(job_id)
        if job["state"] != "queued":
            raise HTTPException(409, "only a waiting job can be moved")
        jobs.remove(job)
        jobs.insert(next((i for i, j in enumerate(jobs) if j["state"] == "queued"
                          and (job.get("quick") or not j.get("quick"))), len(jobs)), job)
    save_jobs()
    return {"ok": True}


@router.delete("/api/jobs/{job_id}")
def cancel_job(job_id: int):
    with jobs_cv:
        job = find_job(job_id)
        if job["state"] in ("queued", "held"):
            job["state"] = "cancelled"
        elif job["state"] == "running":
            if job.get("phase") == "replacing":
                raise HTTPException(409, "too late to cancel: the original is being replaced")
            job["state"] = "cancelled"
            if p := procs.get(job_id):
                p.kill()
            jobs_cv.notify_all()  # its check may still run for a while: another worker takes the next job now
        elif trash_entry(job):
            raise HTTPException(409, "its original is in the trash, and only this job can restore it")
        else:  # finished jobs: remove from the list
            jobs.remove(job)
    save_jobs()
    return {"ok": True}
