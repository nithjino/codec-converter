"""Watched folders, and the address Sonarr and Radarr call about new files.

A watch queues new videos that appear in a folder, with the queue settings in force when it was made.
A first pass right away queues the files already there, unless it's watch-only: then they are only remembered as seen.
Each pass queues only files not seen before, by ff.file_key, so a replaced file counts as new, and leaves files that may
still be arriving for a later one.
With rules, only files that match them are queued. The others aren't remembered: one can match later, once it's old
enough or the rules change."""
import itertools
import json
import re
import subprocess
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from . import ffmpeg as ff
from .library import (
    WATCHES_FILE,
    _videos_under,
    config,
    load_json,
    rel,
    safe_path,
    save_json,
)
from .queue import JobRequest, _jobs_cv, add_jobs
from .scans import _save_scans, _scan_cache, _scans_cv

router = APIRouter()

SETTLE_SECONDS = 600  # a file changed more recently may still be downloading or copying: it waits for a later pass
MODERN = ("hevc", "av1", "vp9", "vvc")  # what the "older" rule leaves alone

watches: list[dict] = []
_watch_ids = itertools.count(1)


def _save_watches():
    with _jobs_cv:  # held for the write too: two threads must not share the tmp file
        try:
            save_json(WATCHES_FILE, watches)
        except OSError as e:  # disk full etc.: they carry on in memory
            print(f"saving the watched folders failed: {e}", flush=True)


def load_watches():
    global _watch_ids
    watches[:] = load_json(WATCHES_FILE, "watch the folders again from the page") or []
    _watch_ids = itertools.count(max((w["id"] for w in watches), default=0) + 1)


class Rules(BaseModel):
    codec: Literal["any", "h264", "older"] = "any"
    min_gb: float = Field(default=0, ge=0, allow_inf_nan=False)
    min_days: float = Field(default=0, ge=0, allow_inf_nan=False)  # since the file last changed


class WatchRequest(JobRequest):
    rules: Rules = Rules()


def _codec_ok(rules: Rules, codec) -> bool:
    return rules.codec == "any" or (codec == "h264" if rules.codec == "h264" else codec not in MODERN)


def _watch_summary(w):
    return {k: v for k, v in w.items() if k != "seen"}


@router.post("/api/watches")
def add_watch(req: WatchRequest):
    """Watch a folder for new videos. Unless watch_only, a pass in the background queues what's there now: it probes the
    files first."""
    if len(req.paths) != 1 or not (d := safe_path(req.paths[0])).is_dir():
        raise HTTPException(400, "a watch needs exactly one folder")
    p = rel(d)
    if any(w["path"] == p for w in watches):
        raise HTTPException(409, f"{p} is already watched")
    r = add_jobs(req.model_copy(update={"paths": []}))  # only checks the settings: a bad request saves no watch
    seen, bad_names = [], []
    for f in _videos_under(d, bad_names):
        if req.watch_only:
            with suppress(OSError):  # vanished: nothing to remember
                seen.append(ff.file_key(f))
    with _jobs_cv:
        w = {"id": next(_watch_ids), "path": p, "request": req.model_dump(exclude={"paths", "watch_only", "rules"}),
             "rules": req.rules.model_dump(), "seen": seen,
             "created": time.time(), "last_check": None, "added": 0, "error": None, "paused": False}
        watches.append(w)
    _save_watches()
    if not req.watch_only:
        threading.Thread(target=_watch_pass, daemon=True).start()
    return {**r, "bad_names": [rel(Path(n)) for n in bad_names], "watch": _watch_summary(w)}


@router.get("/api/watches")
def list_watches():
    return [_watch_summary(w) for w in watches]


def _watch(watch_id):
    if not (w := next((x for x in watches if x["id"] == watch_id), None)):
        raise HTTPException(404, "no such watch")
    return w


class WatchState(BaseModel):
    paused: bool | None = None
    rules: Rules | None = None


@router.post("/api/watches/{watch_id}")
def set_watch(watch_id: int, req: WatchState):
    """Stop or start a watch, or change its rules. Started again, it queues what arrived while it was stopped."""
    with _jobs_cv:
        w = _watch(watch_id)
        if req.paused is not None:
            w["paused"] = req.paused
        if req.rules is not None:
            w["rules"] = req.rules.model_dump()
    _save_watches()
    if req.rules is not None:
        threading.Thread(target=_watch_pass, daemon=True).start()
    return _watch_summary(w)


@router.delete("/api/watches/{watch_id}")
def delete_watch(watch_id: int):
    with _jobs_cv:
        watches.remove(_watch(watch_id))
    _save_watches()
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
    for w in watches.copy():  # Remove can take a watch out from another thread mid-loop
        if w.get("paused"):  # watches saved before Stop existed have no "paused"
            continue
        try:
            d = safe_path(w["path"])  # 404 while its drive isn't mounted
            seen, fresh, ours = set(w["seen"]), [], []
            rules = Rules(**w.get("rules", {}))  # watches saved before rules existed have none
            for f in _videos_under(d):
                try:
                    key = ff.file_key(f)
                    st = f.stat()
                    age = now - st.st_mtime
                    if key in seen or (f.name not in ready and age < SETTLE_SECONDS):
                        continue
                    if st.st_size < rules.min_gb * 1024**3 or age < rules.min_days * 86400:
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
                if done:
                    ours.append((f, key))
                elif _codec_ok(rules, q.get("codec")):
                    fresh.append((f, key))
            r = add_jobs(JobRequest(**w["request"], paths=[rel(f) for f, _ in fresh])) if fresh else {"added": []}
            w.update(seen=[*w["seen"], *(k for _, k in (*fresh, *ours))], added=w["added"] + len(r["added"]),
                     error=None)
        except HTTPException as e:
            w["error"] = str(e.detail)
        except Exception as e:  # noqa: BLE001 - shown with the watch; the other watches still run
            w["error"] = str(e)
        w["last_check"] = now
    if watches:
        _save_watches()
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
    last = time.monotonic()  # a new watch queues its folder itself, so the first pass can wait
    while True:
        time.sleep(60)  # short, so a changed interval counts at once
        if time.monotonic() - last < config["watch_minutes"] * 60:
            continue
        last = time.monotonic()
        try:
            _watch_pass()
        except Exception as e:  # noqa: BLE001 - logged; the loop must keep running
            print(f"watch pass failed: {e}", flush=True)
