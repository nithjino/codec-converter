"""Watched folders, and the address Sonarr and Radarr call about new files.

A watch queues new videos that appear in a folder, with the queue settings in force when it was made.
Files there at the start are queued right away (like the + button), unless it's watch-only, and remembered as seen;
later passes queue only files not seen before, by ff.file_key, so a replaced file counts as new."""
import json
import os
import re
import subprocess
import threading
import time
from contextlib import suppress

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from . import ffmpeg as ff
from . import queue
from .library import _videos_under, rel, safe_path
from .queue import JobRequest, _jobs_cv, _save_jobs, add_jobs, watches
from .scans import _save_scans, _scan_cache, _scans_cv

router = APIRouter()

WATCH_MINUTES = float(os.environ.get("WATCH_MINUTES") or 30)
SETTLE_SECONDS = 600  # a file changed more recently may still be downloading or copying: it waits for a later pass


def _watch_summary(w):
    return {k: v for k, v in w.items() if k != "seen"}


@router.post("/api/watches")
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
        w = {"id": next(queue._watch_ids), "path": p, "request": req.model_dump(exclude={"paths", "watch_only"}), "seen": seen,
             "created": time.time(), "last_check": None, "added": 0, "error": None, "paused": False}
        watches.append(w)
    _save_jobs()
    return {**r, "watch": _watch_summary(w)}


@router.get("/api/watches")
def list_watches():
    return [_watch_summary(w) for w in watches]


def _watch(watch_id):
    if not (w := next((x for x in watches if x["id"] == watch_id), None)):
        raise HTTPException(404, "no such watch")
    return w


class WatchState(BaseModel):
    paused: bool


@router.post("/api/watches/{watch_id}")
def set_watch(watch_id: int, req: WatchState):
    """Stop or start a watch. Started again, it queues what arrived while it was stopped."""
    with _jobs_cv:
        w = _watch(watch_id)
        w["paused"] = req.paused
    _save_jobs()
    return _watch_summary(w)


@router.delete("/api/watches/{watch_id}")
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
    for w in list(watches):  # a copy: Remove can take a watch out from another thread mid-loop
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


@router.post("/api/hooks/new-files")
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
