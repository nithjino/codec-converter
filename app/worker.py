"""Runs the queue's jobs: measure, encode, check, then replace or trash the original, and send notifications."""
import collections
import json
import os
import re
import shutil
import signal
import threading
import time
import urllib.parse
import urllib.request
from contextlib import suppress
from pathlib import Path

from fastapi import HTTPException

from . import ffmpeg as ff
from . import servers
from .library import (
    CACHE_ROOT,
    MEDIA_ROOT,
    TRASH_DIR,
    _walk,
    config,
    detect_anime,
    libraries,
    media,
    rel,
    with_crop,
)
from .queue import (
    Toggle,
    _count,
    _jobs_cv,
    _links_back,
    _procs,
    _save_jobs,
    _set_estimate,
    in_window,
    jobs,
    pause_job,
    queue_state,
    trash,
)

MORE_SAMPLES = 12  # at most, for an Auto job whose estimate is too close to call
AUTO_MIN_SAVING = 0.10  # Auto jobs that would save less than this are skipped: the file is already efficient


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
    fussy = not job.get("allow_bigger")  # else it's converted however little that saves
    if fussy and est["low"] is not None and est["low"] < job["size_in"] * (1 - AUTO_MIN_SAVING) < est["high"]:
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
    if fussy and saving < AUTO_MIN_SAVING:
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


def _check_space(job, folder: Path, info):
    """Raises when the encode won't fit on its drive: ffmpeg would only find out hours later.
    shortcut: doesn't count what encodes running beside it still have to write; add theirs up if drives still fill."""
    need = job["estimate"] or job["size_in"] * ff.length(info) / info["duration"]
    need = min(need, job["settings"].get("fit_bytes", need))
    disk = shutil.disk_usage(folder)
    if disk.total and disk.free < need:  # total 0: a network mount that doesn't say
        raise RuntimeError(f"not enough free space for the encode: it needs about {need / 1024**3:.1f} GB, "
                           f"and its drive has {disk.free / 1024**3:.1f} GB")


# ---------- replacing the original: trash, hardlinks, symlinks ----------

def _drive_root(p: Path) -> Path:
    """The highest folder above p that's still on p's drive, stopping at MEDIA_ROOT."""
    dev = p.stat().st_dev
    root = p.parent
    while root != MEDIA_ROOT and root.parent.stat().st_dev == dev:
        root = root.parent
    return root


def _to_trash(job, src: Path, links: list[Path] | None = None):
    """Move src into the trash folder at the top of its own drive: a rename, never a copy.
    links: the names that were hardlinks of src and now belong to the encode, for Restore."""
    root = _drive_root(src)
    to = root / TRASH_DIR / f"{int(time.time())}-{job['id']}" / src.relative_to(root)
    entry = {"job_id": job["id"], "src": job["src"], "path": rel(to), "until": time.time() + config["trash_days"] * 86400,
             "links": [rel(p) for p in links or []]}
    with _jobs_cv:
        trash.insert(0, entry)  # first: _trash_entry must find it before one left by a crash just before the move
        job["trashed_until"] = entry["until"]
    try:
        if not _save_jobs():  # before the move: a crash right after it must not lose track of the file
            raise OSError("the list of trashed files couldn't be saved")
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


OTHER_LINKS = "it has other hardlinks, such as a torrent that may still be seeding"


def _leave_linked(job, src: Path) -> bool:
    """Whether to leave this original alone because other hardlinks share its data; then the job is skipped, or held
    until release_unlinked finds them gone. Before the encode, which would only take up more space."""
    if not job.get("delete_original") or job.get("linked", "follow") == "follow" or src.stat().st_nlink == 1:
        return False
    with _jobs_cv:
        if job["state"] == "running":  # not cancelled meanwhile
            if job["linked"] == "skip":
                job.update(state="skipped", error=f"{OTHER_LINKS}; left as it is")
            else:
                job.update(state="held", waits_for_links=True, error=f"{OTHER_LINKS}; it starts within an hour of them going")
    return True


class Bigger(Exception):
    """An encode that came out no smaller than its original: never checked, never replaces it."""


def _delete_original(job, src, dst, info):
    """Delete the source only when the finished output plays as long as it does; otherwise keep it and say why.
    Other hardlinks of the source (e.g. a sorted library) would keep its data on disk, so each is first
    swapped for a hardlink to the output: same folder and name, the output's extension. Symlinks to the source are
    pointed at the output once it has its final name. When the source is kept after all, so are its hardlinks."""
    ext, hard = dst.suffix, []
    try:
        if info.get("clip"):  # refused when it's queued too
            raise RuntimeError("the encode is only a part of it")
        if lost := ff.mp4_losses(job["settings"], info):
            raise RuntimeError(f"an MP4 can't hold its {', '.join(lost)}")
        if lost := ff.hdr_losses(job["settings"], info):
            raise RuntimeError(f"the encode doesn't have its {' and '.join(lost)}")
        if src.is_symlink():  # queued before links were resolved: deleting it would free nothing
            raise RuntimeError(f"it's a symlink to {src.resolve()}; queue that file to replace it")
        if job.get("src_key") and ff.file_key(src) != job["src_key"]:  # replaced or edited (an upgrade, a tagger)
            raise RuntimeError("it changed while it was being encoded, so the encode may be of the old file")
        got = ff.probe(dst)["duration"]
        # only shorter is a loss: a longer one means the source's header understated it, and its frames are matched
        if info["duration"] - got > max(2.0, 0.01 * info["duration"]):
            raise RuntimeError(f"output runs {got:.0f} s, source {info['duration']:.0f} s")
        if (n := src.stat().st_nlink - 1) > 0:
            if job.get("linked", "follow") != "follow":  # checked before the encode too: this one was made meanwhile
                raise RuntimeError(OTHER_LINKS)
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
                job["relinked"].append(rel(new))
                if new != p:
                    p.unlink()
                ff.sync(new.parent)
            if src.stat().st_nlink > 1:
                raise RuntimeError("a new hardlink to it appeared while relinking")
        links = _symlinks_to({src.resolve(), *hard})  # a relinked hardlink's old name resolves to itself
        if job.get("trash"):
            _to_trash(job, src, hard)
        else:
            src.unlink()
        ff.sync(src.parent)
        job["original_deleted"] = True
    except Exception as e:  # noqa: BLE001 - the encode itself succeeded; only the delete is abandoned
        job["error"] = f"original kept: {e}"
        _links_back(job, [rel(p) for p in hard if rel(p.with_suffix(ext)) in job["relinked"]], src)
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


# ---------- progress and notifications ----------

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
    """The POST for config's notify_url, shaped for the service its URL points at: Discord webhook, Gotify or ntfy."""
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
    if not (url := config["notify_url"]):
        return

    def send():
        try:
            urllib.request.urlopen(_notify_request(url, title, text), timeout=10).close()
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


# ---------- running jobs ----------

def _may_start() -> bool:
    return (not queue_state["paused"] and not queue_state["watching"]
            and in_window(time.localtime().tm_hour, config["encode_hours"]))


STREAM_SECONDS = 20
_stream_paused: set[int] = set()  # jobs paused for this stream: one the user resumes meanwhile isn't paused again


def _stream_pass():
    """Pause the queue and its running encodes while someone is watching, and carry on afterwards. Not quick converts."""
    on = servers.watching() if queue_state["stream_pause"] else None  # asked without the lock: a server can be slow
    with _jobs_cv:
        was, queue_state["watching"] = queue_state["watching"], on
        for i in [j["id"] for j in jobs if j["state"] == "running" and not j.get("quick")
                  and bool(j["paused"]) != bool(on) and (j["id"] in _stream_paused) != bool(on)]:
            with suppress(HTTPException):  # already checking its output: too late to pause, and nearly done
                pause_job(i, Toggle(on=bool(on)))
                _stream_paused.add(i)
        if was and not on:
            _stream_paused.clear()
            _jobs_cv.notify_all()


def _stream_loop():
    while True:
        try:
            _stream_pass()
        except Exception as e:  # noqa: BLE001 - logged; the loop must keep running, or a paused queue stays paused
            print(f"checking for streams failed: {e}", flush=True)
        time.sleep(STREAM_SECONDS)


def _next_job():
    """The job to start now, or None. A quick convert, which someone is waiting for, takes the next free slot before
    anything else, also while the queue is paused or outside the encode hours. A job waits while another writes its output
    (Film.mkv and Film.mp4 both make Film-encoded.mkv); the worker that finishes that one picks it next, finds the
    output and skips it."""
    running = [j for j in jobs if j["state"] == "running"]
    busy = {j["dst"] for j in running}
    if len(running) >= queue_state["parallel"]:
        return None
    waiting = [j for j in jobs if j["state"] == "queued" and j["dst"] not in busy]
    return next((j for j in waiting if j.get("quick")), waiting[0] if waiting and _may_start() else None)


def _run_job(job):
    """One job from start to finish. Whatever goes wrong ends up on the job, never in the worker's loop."""
    _save_jobs()
    dst = media(job["dst"])
    resume = job.pop("check_only", False)
    try:
        if dst.exists() and not resume:
            job["state"] = "skipped"
            job["error"] = "output already exists"
            return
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
            return
        if not resume and _leave_linked(job, src):
            return
        info = ff.trimmed(info, job["settings"].get("trim"))
        if job["settings"].get("anime", False) is None:  # decided once and kept, so a retry encodes the same
            job["settings"] = {**job["settings"],
                               "anime": detect_anime(src, info, CACHE_ROOT / ff.file_key(src))}
        if job["settings"].get("crop") is True:  # measured once; the box is kept, so a retry encodes the same
            job["settings"] = with_crop(job["settings"], src, info, CACHE_ROOT / ff.file_key(src))
        job["hdr"] = ff.hdr_report(job["settings"], info)
        # both read once, so turning them off in Settings can't fail this job midway; not saved with the job: a retry
        # goes by the setting again
        info = {**info, "deinterlace": ff.options.DEINTERLACE}
        gpu_decode = ff.gpu_decodes(job["settings"], info)
        if resume:
            pass
        elif job["settings"].get("auto_target") is not None and job["settings"]["quality"] is None:
            _auto_quality(job, src, info)
        elif not job.get("allow_bigger"):
            _check_size(job, src, info)
        if job["state"] != "running":
            return
        dst.parent.mkdir(parents=True, exist_ok=True)  # an output folder mirrors the source tree
        if not resume:
            _check_space(job, dst.parent, info)

        def set_proc(p):
            with _jobs_cv:
                _procs[job["id"]] = p
                if job["state"] == "cancelled":  # cancelled before ffmpeg started
                    p.kill()
                elif job.get("paused"):  # paused while measuring or estimating: freeze it from the start
                    p.send_signal(signal.SIGSTOP)

        def encode_and_check(encode=True, gpu_decode=True):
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

        bad = encode_and_check(encode=not resume, gpu_decode=gpu_decode)
        if (isinstance(bad, RuntimeError) and not isinstance(bad, ff.AudioBroken) and job["state"] != "cancelled"
                and gpu_decode):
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
                return
            if not bad and job.get("delete_original"):
                job["phase"] = "replacing"  # from here Cancel is refused: it could no longer keep the original
        if isinstance(bad, Bigger):  # never replaces its original, whatever the job asked
            if job.get("delete_bigger", True):
                dst.unlink(missing_ok=True)
                job["state"] = "skipped"
                job["error"] = f"{bad}, so it was deleted; original kept"
                return
            job["error"] = f"{bad}; original kept"
        elif bad and job.get("delete_bad_output"):
            dst.unlink(missing_ok=True)
            raise RuntimeError(f"encoded file deleted: {bad}")  # failed, so it can be retried
        elif bad:
            job["error"] = f"original kept: {bad}" if job.get("delete_original") else f"check failed: {bad}"
        elif job.get("delete_original"):
            _delete_original(job, src, dst, info)
            if job["original_deleted"]:
                servers.changed([src, media(job["dst"]), *(MEDIA_ROOT / x for x in job["relinked"])])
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


def _worker():
    while True:
        with _jobs_cv:
            # outside the encode hours nothing wakes the worker when the window opens: check again each minute
            while not (job := _next_job()):
                _jobs_cv.wait(timeout=60 if config["encode_hours"] else None)
            job.update(state="running", error=None)
        _run_job(job)
