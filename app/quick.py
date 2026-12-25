"""Quick convert: a file dropped on the page, converted for a goal, downloaded, and deleted after QUICK_HOURS."""
import os
import re
import secrets
import shutil
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from pydantic import BaseModel, Field
from starlette.requests import ClientDisconnect

from . import ffmpeg as ff
from . import queue
from .library import (
    _PLAY_ORDER,
    QUICK,
    QUICK_DIR,
    QUICK_HOURS,
    Goal,
    available,
    goal_settings,
    load,
    rel,
)
from .queue import (
    WAITING,
    JobRequest,
    _job_settings,
    _jobs_cv,
    _new_job,
    _save_jobs,
    jobs,
)

router = APIRouter()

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


@router.put("/api/quick")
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


@router.post("/api/quick/convert")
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
        job["id"] = next(queue._ids)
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
