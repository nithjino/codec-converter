"""Scans of a folder: the savings finder (which videos would shrink most) and the health check (which are damaged).

Scans wait their turn and run one at a time, oldest first, in their own worker beside the encodes. Each kind has a
worker of its own: checking a library can take days.
The scan list and the probe cache are saved to SCANS_FILE, so a restart keeps results and skips re-probing."""
import itertools
import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from . import ffmpeg as ff
from .library import (
    CACHE_ROOT,
    MEDIA_ROOT,
    SCANS_FILE,
    _videos_under,
    encoded_path,
    rel,
    safe_path,
)

router = APIRouter()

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
        s.setdefault("kind", "savings")  # saved before the health check existed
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
        # the show's folder, or the file itself when it sits directly in d, or elsewhere and d only has a link to it
        top = d / f.relative_to(d).parts[0] if f.is_relative_to(d) else f
        g = groups.setdefault(top, {"name": top.name, "path": rel(top), "count": 0, "size": 0, "saving": 0})
        g["count"] += 1
        g["size"] += q["size"]
        g["saving"] += found[-1]["saving"]
    on_step(len(files), len(files))
    found.sort(key=lambda r: -r["saving"])
    return {"files": found[:200], "groups": sorted(groups.values(), key=lambda g: -g["saving"]),
            "total": len(found), "unreadable": unreadable}


def _health_scan(s, keep_going, on_step):
    """The damaged videos under the scan's folder, our own encodes included."""
    files = _videos_under(MEDIA_ROOT / s["path"], encoded=True)
    # {file key: what's wrong, or ""}: kept only until the scan ends, so a restart carries on. Not for the next scan: a
    # drive going bad damages files without changing their size or date.
    checked = s.setdefault("checked", {})
    bad, unreadable, saved = [], 0, time.monotonic()
    for i, f in enumerate(files):
        if not keep_going():
            raise ff.Cancelled
        on_step(i, len(files))
        try:
            key = ff.file_key(f)
            if key not in checked:
                error = ff.health(f, s["every_frame"], keep_going)
                f.stat()  # moved or replaced meanwhile, or its drive went away: that isn't damage
                with _scans_cv:
                    checked[key] = error
        except OSError:
            unreadable += 1
            continue
        if checked[key]:
            bad.append({"path": rel(f), "error": checked[key]})
        if time.monotonic() - saved > 60:
            _save_scans()
            saved = time.monotonic()
    on_step(len(files), len(files))
    return {"files": bad, "groups": [], "total": len(files) - unreadable, "unreadable": unreadable}


def _scan_worker(kind):
    while True:
        with _scans_cv:
            while not (s := next((x for x in scans if x["state"] == "queued" and x["kind"] == kind), None)):
                _scans_cv.wait()
            s["state"] = "running"
        try:
            # removing a scan sets it to "cancelled", which stops it at the next file
            keep_going, on_step = lambda s=s: s["state"] == "running", lambda n, of, s=s: s.update(step=n, of=of)
            s["result"] = (_health_scan(s, keep_going, on_step) if kind == "health"
                           else _scan(MEDIA_ROOT / s["path"], keep_going, on_step))
            with _scans_cv:
                s.pop("checked", None)
                if s["state"] == "running":
                    s["state"] = "done"
        except ff.Cancelled:
            pass
        except Exception as e:  # noqa: BLE001 - shown in the Scans panel instead of killing the worker
            s.update(state="failed", error=str(e))
        _save_scans()


def _scan_summary(s):
    """A scan without its file lists: the Scans panel polls this every few seconds."""
    r = s["result"]
    with _scans_cv:  # the worker adds to it
        bad = len(r["files"]) if r else sum(map(bool, s.get("checked", {}).values()))
    return {**{k: v for k, v in s.items() if k not in ("result", "checked")}, "bad": bad if s["kind"] == "health" else None,
            "total": r and r["total"], "saving": r and sum(g["saving"] for g in r["groups"])}


class ScanRequest(BaseModel):
    path: str
    kind: Literal["savings", "health"] = "savings"
    every_frame: bool = False  # for health: slow, but misses nothing


@router.post("/api/scans")
def add_scan(req: ScanRequest):
    """Queue a scan of a folder; one of its kind already waiting or running for it is returned instead of a second."""
    d = safe_path(req.path)
    if not d.is_dir():
        raise HTTPException(400, "not a directory")
    p = rel(d)
    with _scans_cv:
        s = next((x for x in scans if (x["path"], x["kind"]) == (p, req.kind) and x["state"] in ("queued", "running")), None)
        if not s:
            scans[:] = [x for x in scans if (x["path"], x["kind"]) != (p, req.kind)]  # a fresh scan replaces the folder's finished one
            s = {"id": next(_scan_ids), "path": p, "kind": req.kind, "every_frame": req.every_frame, "state": "queued",
                 "step": 0, "of": None, "result": None, "error": None}
            scans.append(s)
            _scans_cv.notify_all()  # both workers wait on it
    _save_scans()
    return _scan_summary(s)


@router.get("/api/scans")
def list_scans():
    return [_scan_summary(s) for s in scans]


def _find_scan(scan_id: int):
    if not (s := next((x for x in scans if x["id"] == scan_id), None)):
        raise HTTPException(404, "no such scan")
    return s


@router.get("/api/scans/{scan_id}")
def get_scan(scan_id: int):
    return {k: v for k, v in _find_scan(scan_id).items() if k != "checked"}


@router.delete("/api/scans/{scan_id}")
def delete_scan(scan_id: int):
    """Remove a scan; a running one stops first."""
    with _scans_cv:
        s = _find_scan(scan_id)
        s["state"] = "cancelled"
        scans.remove(s)
    _save_scans()
    return {"ok": True}


@router.delete("/api/scans")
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
