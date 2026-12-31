"""Runs the queue's jobs: measure, encode, check, then have the original replaced (replacing.py), and send notifications."""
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
from functools import partial
from pathlib import Path

from fastapi import HTTPException

from . import ffmpeg as ff
from . import servers
from .library import (
    CACHE_ROOT,
    MEDIA_ROOT,
    config,
    detect_anime,
    drive_away,
    drives_away,
    media,
    with_crop,
)
from .queue import (
    Toggle,
    count_saved,
    in_window,
    jobs,
    jobs_cv,
    learn_time,
    pause_job,
    procs,
    queue_state,
    save_jobs,
    set_estimate,
    tidy_cut_short,
    time_kinds,
)
from .replacing import delete_original, leave_linked, replace_lock, set_aside

MORE_SAMPLES = 12  # at most, for an Auto job whose estimate is too close to call
AUTO_MIN_SAVING = 0.10  # Auto jobs that would save less than this are skipped: the file is already efficient


def _auto_quality(job, src, info):
    """Measure this file and set the job's quality to the smallest file that meets its VMAF target.
    Skips the job when that would barely shrink the file."""
    s, t = job["settings"], job["settings"]["auto_target"]
    job["phase"] = "measuring"
    folder = os.path.dirname(job["src"])
    with jobs_cv:  # files in one folder mostly end up near the same quality: start from the last one measured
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
    set_estimate(job, est)
    job["phase"] = "encoding"
    saving = 1 - job["estimate"] / job["size_in"]
    if fussy and saving < AUTO_MIN_SAVING:
        job["state"] = "skipped"
        job["error"] = f"would only save {saving:.0%} at VMAF {t:g}: already efficient"
        return
    job["settings"] = {**s, "quality": r["quality"]}
    save_jobs()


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
        set_estimate(job, ff.estimate(samples, info, s["audio"]))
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


class Bigger(Exception):
    """An encode that came out no smaller than its original: never checked, never replaces it."""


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
            job["rate"] = rate  # for the queue's time left; only read while eta is set
            job["speed"] = round(rate * duration, 2)
            job["eta"] = round((1 - f) / rate)
    return on_progress


def notify_request(url: str, title: str, text: str) -> urllib.request.Request:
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
            urllib.request.urlopen(notify_request(url, title, text), timeout=10).close()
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
        _notify("Encode failed", f"{job['src']}\n{ff.shorten(job['error'] or '', 300)}")
    with jobs_cv:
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
    with jobs_cv:
        was, queue_state["watching"] = queue_state["watching"], on
        for i in [j["id"] for j in jobs if j["state"] == "running" and not j.get("quick")
                  and bool(j["paused"]) != bool(on) and (j["id"] in _stream_paused) != bool(on)]:
            with suppress(HTTPException):  # already checking its output: too late to pause, and nearly done
                pause_job(i, Toggle(on=bool(on)))
                _stream_paused.add(i)
        if was and not on:
            _stream_paused.clear()
            jobs_cv.notify_all()


def stream_loop():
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
    output and skips it. A job also waits while a drive it needs isn't mounted, and the ones after it go first."""
    running = [j for j in jobs if j["state"] == "running"]
    busy = {j["dst"] for j in running}
    if len(running) >= queue_state["parallel"]:
        return None
    waiting = [j for j in jobs if j["state"] == "queued" and j["dst"] not in busy and not j.get("moving")]
    if quick := next((j for j in waiting if j.get("quick")), None):
        return quick
    if not waiting or not _may_start():
        return None
    away = drives_away()
    return next((j for j in waiting if not (away and drive_away(j["src"], j["dst"], away=away))), None)


def _prepare(job, dst: Path, resume: bool):
    """(file, its details, whether to decode it on the GPU) for a job whose encode should go ahead, its settings decided.
    None when it shouldn't: the job then says why. resume: dst is finished, and only its check was cut short."""
    if dst.exists() and not resume:
        job.update(state="skipped", error="output already exists")
        return None
    # the output folder itself must be there: made anew on the drive below, the encode would be hidden or gone later
    if not (out := dst.parents[len(Path(job["src"]).parts) - 1]).is_dir():
        raise RuntimeError(f"the output folder {out.name} is gone. Is its drive mounted?")
    src = media(job["src"])
    if not resume:  # a resumed check keeps the key of the file it encoded
        job["src_key"] = ff.file_key(src)  # before the probe: a change after this keeps the original
    info = ff.probe(src)
    job["size_in"] = info["size"]  # it may have been replaced while the job waited
    copy = job["settings"]["encoder"] == "copy"
    # our own encode under the original's name, or a copy already made; a dropped file is converted regardless
    if not job.get("quick") and (info["remuxed"] if copy else info["tagged"]):
        job.update(state="skipped", error=f"already {'converted' if copy else 'encoded'} by codec-converter")
        return None
    if not resume and leave_linked(job, src):
        return None
    info = ff.trimmed(info, job["settings"].get("trim"))
    if job["settings"].get("anime", False) is None:  # decided once and kept, so a retry encodes the same
        job["settings"] = {**job["settings"], "anime": detect_anime(src, info, CACHE_ROOT / ff.file_key(src))}
    if job["settings"].get("crop") is True:  # measured once; the box is kept, so a retry encodes the same
        job["settings"] = with_crop(job["settings"], src, info, CACHE_ROOT / ff.file_key(src))
    # a dropped file is converted regardless; a finished encode is kept, and so is its original (replacing.py)
    if not resume and not job.get("quick") and (lost := ff.hdr_losses(job["settings"], info)):
        job.update(state="skipped", error=f"an encode with these settings would lose its {' and '.join(lost)}")
        return None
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
        return None
    if d := drive_away(job["src"], job["dst"]):  # gone while this measured, which can take long
        raise RuntimeError(f"the drive {d} isn't mounted any more")
    dst.parent.mkdir(parents=True, exist_ok=True)  # an output folder mirrors the source tree
    if not resume:
        _check_space(job, dst.parent, info)
    return src, info, gpu_decode


def _set_proc(job, p):
    with jobs_cv:
        procs[job["id"]] = p
        if job["state"] == "cancelled":  # cancelled before ffmpeg started
            p.kill()
        elif job.get("paused"):  # paused while measuring or estimating: freeze it from the start
            p.send_signal(signal.SIGSTOP)


def _encode(job, src: Path, dst: Path, info, gpu_decode: bool):
    """Make dst. Returns Bigger when it came out no smaller than the original, else None."""
    job["phase"] = "encoding"
    fussy = not job.get("allow_bigger")
    try:
        job["size_out"] = ff.encode(src, dst, job["settings"], info, on_progress=_progress(job, ff.length(info)),
                                    set_proc=partial(_set_proc, job), gpu_decode=gpu_decode,
                                    stop_over=job["size_in"] if fussy and job.get("delete_bigger", True) else None)
    except ff.Outgrown as e:
        return Bigger(str(e))
    return None


def _check(job, src: Path, dst: Path, info):
    """The error a finished encode's checks failed with, or None. A bigger encode isn't checked."""
    job["progress"], job["encoded_at"] = 1.0, time.monotonic()
    if not job.get("allow_bigger") and job["size_out"] >= job["size_in"]:
        return Bigger(f"the encode came out {job['size_out'] / job['size_in'] - 1:.0%} bigger than the original")
    job["phase"] = "verifying"
    save_jobs()  # with the settings this encode used: a restart from here checks it instead of encoding again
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


def _encode_and_check(job, src: Path, dst: Path, info, gpu_decode: bool, resume: bool):
    """What's wrong with the encode, or None. A failed check gets another try where that can help: decoding on the CPU,
    then with the audio converted."""
    def attempt():
        return _encode(job, src, dst, info, gpu_decode) or _check(job, src, dst, info)

    if resume:
        job["size_out"] = dst.stat().st_size
        bad = _check(job, src, dst, info)
    else:
        bad = attempt()
    if (isinstance(bad, RuntimeError) and not isinstance(bad, ff.AudioBroken) and job["state"] != "cancelled"
            and gpu_decode):
        gpu_decode = False  # the checks decode on the CPU, and the GPU may have decoded a frame differently
        dst.unlink(missing_ok=True)
        bad = attempt()
    codec = queue_state["audio_retry"]
    if (isinstance(bad, ff.AudioBroken) and codec and job["state"] != "cancelled"
            and (job["settings"].get("audio") or {}).get("mode", "copy") == "copy"):
        dst.unlink(missing_ok=True)
        job["settings"] = ff.audio_retry_settings(job["settings"], info, codec)  # a retry encodes the same
        bad = attempt()
    return bad


def _finish(job, src: Path, dst: Path, info, bad):
    """Keep or delete the encode, and replace the original when that was asked and nothing is wrong."""
    with jobs_cv:
        if job["state"] == "cancelled":  # cancelled while checking: keep the output and the original
            return
        if not bad and (job.get("delete_original") or job.get("rename")):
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
    elif job.get("delete_original") or job.get("rename"):
        with replace_lock:
            if job.get("delete_original"):
                delete_original(job, src, dst, info)
            else:
                set_aside(job, src, dst)
        if job["original_deleted"] or job.get("renamed"):
            servers.changed([src, media(job["dst"]), *(MEDIA_ROOT / x for x in job["relinked"])])
    with jobs_cv:
        count_saved(job)
        job.update(state="done", moving=None)


def _run_job(job):
    """One job from start to finish. Whatever goes wrong ends up on the job, never in the worker's loop."""
    save_jobs()
    dst = media(job["dst"])
    if job.get("cut_short"):
        with jobs_cv:
            tidy_cut_short(job)
    resume = job.pop("check_only", False)
    began, (before, after) = time.monotonic(), time_kinds(job)  # now: measuring gives an Auto job its quality
    try:
        if ready := _prepare(job, dst, resume):
            src, info, gpu_decode = ready
            learn = not job.get("quick")  # a quick convert says nothing about the queue's jobs
            if learn and not resume:
                learn_time(before, time.monotonic() - began, 1)
            bad = _encode_and_check(job, src, dst, info, gpu_decode, resume)
            _finish(job, src, dst, info, bad)
            if learn and not bad and job["state"] == "done":
                learn_time(after, time.monotonic() - job["encoded_at"], job["size_in"])
    except ff.ToolBroken as e:  # every job would fail the same way: stop the queue, keep this job in line
        with jobs_cv:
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
        procs.pop(job["id"], None)
        save_jobs()
        _after_job(job)


def job_loop():
    while True:
        with jobs_cv:
            # nothing wakes the worker when the encode hours begin or a drive is mounted: check again each minute
            while not (job := _next_job()):
                jobs_cv.wait(timeout=60)
            job.update(state="running", error=None)
        _run_job(job)
