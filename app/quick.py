"""Quick convert: a file dropped on the page, converted for a goal, downloaded, and deleted after QUICK_HOURS."""
import os
import re
import secrets
import shutil
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from pydantic import Field
from starlette.requests import ClientDisconnect

from . import ffmpeg as ff
from . import queue
from .library import (
    PLAY_ORDER,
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
    EncodeOptions,
    JobRequest,
    job_settings,
    jobs,
    jobs_cv,
    new_job,
    save_jobs,
)

router = APIRouter()

QUICK_FREE = 2 * 1024**3  # left free on the cache drive, which the queue is saved on too
# options that a copied picture can't have; nor can it be trimmed
RE_ENCODES = {"quality", "preset", "auto_target", "max_height", "grain", "crop"}


class QuickRequest(EncodeOptions):
    """The goal picks the settings for the file; any option sent as well replaces the goal's choice."""
    path: str
    goal: Goal
    size_mb: float | None = Field(None, gt=0, le=1e5)
    encoder: str | None = None


def _room_for(size: int):
    if shutil.disk_usage(QUICK_DIR).free < size + QUICK_FREE:
        raise HTTPException(507, "not enough free space on the server's cache drive for this file")


@router.put("/api/quick")
async def upload(request: Request, name: str):
    """Take a video as the request's body."""
    name = re.sub(r"[\x00-\x1f/\\]", "_", name).lstrip(".")
    stem, ext = os.path.splitext(name)
    stem = stem.encode()[:150].decode(errors="ignore") or "video"
    if ext.lower() not in ff.VIDEO_EXTS:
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
    given = req.model_dump(exclude_unset=True, exclude_none=True, exclude={"path", "goal", "size_mb"})
    wanted = {**goal_settings(req.goal, info, req.size_mb), **given}
    if "quality" in given and "auto_target" not in given:
        wanted.pop("auto_target", None)  # or the goal's own target would win over the quality asked for
    if wanted["encoder"] == "copy" and (req.start or req.end or req.model_dump(include=RE_ENCODES, exclude_defaults=True)):
        if req.goal == "mp4" or req.encoder:
            raise ValueError("trimming or changing the picture needs the video converted: choose Plays anywhere")
        wanted["encoder"] = next((n for n in PLAY_ORDER if n in available), None)
        if not wanted["encoder"]:
            raise ValueError("no H.264 encoder works on this machine")
    job_req = JobRequest(paths=[req.path], **wanted)
    settings = job_settings(job_req)
    part = ff.trimmed(info, settings.get("trim"))  # says what's wrong now, not when the job runs
    if settings.get("fit_bytes"):
        ff.fit(settings, part)
    settings["no_location"] = True  # these files are for sending: don't tell where a phone clip was filmed
    # its own name each time, so the same upload can be converted for two goals
    job = new_job(src, src.with_name(f"{src.stem}-{secrets.token_hex(3)}.{job_req.container}"),
                   {**settings, "anime": bool(req.anime)}, job_req)
    job.update(quick=True, allow_bigger=job["allow_bigger"] or (req.goal != "small" and not given.get("delete_bigger")))
    with jobs_cv:
        job["id"] = next(queue.job_ids)
        at = next((i for i, j in enumerate(jobs) if j["state"] == "queued" and not j.get("quick")), len(jobs))
        jobs.insert(at, job)
        jobs_cv.notify_all()
    save_jobs()
    return {"path": req.path, "job": job["id"]}


def purge_quick(now: float | None = None):
    """Delete uploads nobody has used for QUICK_HOURS, with their results and jobs."""
    now = now or time.time()
    if not QUICK_DIR.is_dir():
        return
    for d in [d for d in QUICK_DIR.iterdir() if re.fullmatch("[0-9a-f]{16}", d.name)]:  # any other may be the user's own
        mine = f"{QUICK}{d.name}/"
        with jobs_cv:
            if now - d.stat().st_mtime < QUICK_HOURS * 3600 or any(
                    j["state"] in WAITING and j["src"].startswith(mine) for j in jobs):
                continue
            jobs[:] = [j for j in jobs if not j["src"].startswith(mine)]
        shutil.rmtree(d, ignore_errors=True)
        save_jobs()
