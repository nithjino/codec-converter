"""Running a job: when it's skipped, retried, cancelled or fails, and notifications: app/worker.py."""
import itertools
import json
import os
import shutil
import threading
import time

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from helpers import (
    HDR_INFO,
    empty_app,
    fake_encode,
    finished_jobs,
    fresh_main,
    media_folder,
    poll,
    signed_in,
)

from app import ffmpeg as ff


def test_a_folder_is_encoded_once(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    s01 = root / "Show" / "S01"
    main = fresh_main()
    with signed_in(main) as c:
        job = {"paths": ["Show"], "encoder": "libx264", "quality": 30, "preset": "veryfast"}
        with monkeypatch.context() as m:  # samples say the encode grows the file: skipped, not encoded
            m.setattr(ff, "sample_size", lambda *a: (10**12, 1.0))
            c.post("/api/jobs", json=job)
            j = finished_jobs(c)[-1]
            assert j["state"] == "skipped" and "bigger than the original" in j["error"]
            assert sorted(os.listdir(s01)) == ["ep1.mkv"]
            c.delete(f"/api/jobs/{j['id']}")
        assert len(c.post("/api/jobs", json=job).json()["added"]) == 1
        j = finished_jobs(c)[0]
        assert (j["state"], j["dst"]) == ("done", "Show/S01/ep1-encoded.mkv"), j
        assert sorted(os.listdir(s01)) == ["ep1-encoded.mkv", "ep1.mkv"]  # no partial left behind
        # queueing the folder again: the original isn't queued (output exists), the output isn't re-encoded
        before = (s01 / "ep1-encoded.mkv").stat().st_mtime_ns
        assert c.post("/api/jobs", json=job).json() == {"added": [], "already_encoded": 1, "bad_names": []}
        assert (s01 / "ep1-encoded.mkv").stat().st_mtime_ns == before  # never overwritten


def test_jobs_wait_for_a_drive_that_is_not_mounted(tmp_path, monkeypatch):
    mounted = set()
    monkeypatch.setattr(os.path, "ismount", lambda p: str(p) in mounted)
    main = empty_app(tmp_path, monkeypatch)
    root = main.library.MEDIA_ROOT
    (root / "Out").mkdir()  # never a drive: empty, but in use
    mounted.add(str(root / "Show"))
    main.library.note_drives()
    src, dst = root / "Show" / "a.mkv", root / "Show" / "a-encoded.mkv"
    src.write_bytes(b"original")
    dst.write_bytes(b"encode")
    job = lambda i, src, dst, **k: {"id": i, "src": src, "dst": dst, "settings": {}, "state": "queued", "error": None,
                                    "size_in": 8, "size_out": None, "estimate": None, "progress": 0.0, **k}
    saved = [job(1, "Show/a.mkv", "Show/a-encoded.mkv", state="running", phase="verifying", src_key=ff.file_key(src)),
             job(2, "Out/b.mkv", "Show/Out/b-encoded.mkv"), job(3, "Out/c.mkv", "Out/c-encoded.mkv")]
    main.library.save_json(main.library.JOBS_FILE, saved)

    mounted.clear()  # a restart before the drive is mounted: its folder is there, but empty
    (root / "Show").rename(tmp_path / "drive")
    (root / "Show").mkdir()
    main = fresh_main()
    main.queue.load_queue()
    assert main.library.drives_away() == ["Show"] and main.queue.get_queue()["away"] == ["Show"]
    assert main.worker._next_job()["id"] == 3  # the one that needs no missing drive
    main.queue.jobs.pop()
    assert main.worker._next_job() is None and [j["state"] for j in main.queue.jobs] == ["queued"] * 2
    main.library.available[:] = ["libx264"]
    with pytest.raises(HTTPException, match="isn't mounted"):  # else encodes land in the empty folder
        main.queue.add_jobs(main.queue.JobRequest(paths=["Out"], encoder="libx264", output="Show"))

    (root / "Show").rmdir()
    (tmp_path / "drive").rename(root / "Show")
    mounted.add(str(root / "Show"))
    first = main.worker._next_job()
    assert first["id"] == 1 and first["cut_short"] and main.queue.get_queue()["away"] == []
    main.queue.tidy_cut_short(first)
    assert first["check_only"] and not first["cut_short"]  # only its check was cut short: not encoded again

    mounted.clear()  # a plain folder by now, with files in it
    assert main.library.drives_away() == []


def test_an_output_folder_whose_drive_went_away_is_not_made_anew(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    (root / "Movies" / "Out").mkdir()
    main = fresh_main()
    with signed_in(main) as c:
        c.post("/api/queue", json={"paused": True})
        c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264", "output": "Movies/Out"})
        (root / "Movies" / "Out").rmdir()
        c.post("/api/queue", json={"paused": False})
        j = finished_jobs(c)[-1]
    assert j["state"] == "failed" and "output folder Out is gone" in j["error"] and not (root / "Movies" / "Out").exists(), j


def test_output_folder(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    (root / "Movies" / "Out").mkdir()
    main = fresh_main()
    with signed_in(main) as c:
        job = {"paths": ["Show"], "encoder": "libx264", "quality": 30, "preset": "veryfast", "max_height": 480}
        assert c.post("/api/jobs", json={**job, "output": "OtherDrive"}).status_code == 403  # not a library
        assert c.post("/api/jobs", json={**job, "output": "Show/S01/ep1.mkv"}).status_code == 400
        c.post("/api/jobs", json={**job, "output": "Movies/Out"})
        j = finished_jobs(c)[-1]
        assert j["state"] == "done", j
        assert (root / "Movies" / "Out" / "Show" / "S01" / "ep1-encoded.mkv").is_file()  # same path, mirrored
        assert sorted(os.listdir(root / "Show" / "S01")) == ["ep1.mkv"]  # nothing next to the original
        # already encoded into the output folder: not queued again
        assert c.post("/api/jobs", json={**job, "output": "Movies/Out"}).json() == {"added": [], "already_encoded": 1, "bad_names": []}


def test_parallel_jobs(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    shutil.copy(root / "Show" / "S01" / "ep1.mkv", root / "Show" / "S01" / "ep2.mkv")
    monkeypatch.setenv("PARALLEL_JOBS", "2")
    main = fresh_main()
    both = threading.Barrier(2, timeout=20)  # breaks, failing the jobs, unless both encodes run at once
    def encode(src, dst, *a, **k):
        both.wait()
        dst.write_bytes(b"x")
        return 1
    monkeypatch.setattr(ff, "encode", encode)
    monkeypatch.setattr(main.worker, "_check_size", lambda *a: None)
    with signed_in(main) as c:
        c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264", "quality": 30})
        js = finished_jobs(c)
        assert [j["state"] for j in js] == ["done", "done"], js
        # lowered in Settings: the next jobs run one at a time, without a restart
        assert c.post("/api/queue", json={"parallel": 1}).status_code == 200
        busy, most = [], []
        def one_at_a_time(src, dst, *a, **k):
            busy.append(1)
            most.append(len(busy))
            time.sleep(0.5)
            busy.pop()
            dst.write_bytes(b"x")
            return 1
        monkeypatch.setattr(ff, "encode", one_at_a_time)
        for f in (root / "Show" / "S01").glob("*-encoded.mkv"):
            f.unlink()
        c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264", "quality": 30})
        js = finished_jobs(c)
        assert [j["state"] for j in js[2:]] == ["done", "done"] and max(most) == 1, (js, most)


def test_notifications(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    sent = []
    monkeypatch.setattr(main.worker, "_notify", lambda title, text: sent.append((title, text)))
    with signed_in(main) as c:
        job = {"paths": ["Show"], "encoder": "libx264", "quality": 30, "preset": "veryfast", "max_height": 480}
        c.post("/api/jobs", json=job)
        j = finished_jobs(c)[0]
        assert j["state"] == "done" and j["speed"] is None and j["eta"] is None  # cleared when it ends
        poll(lambda: sent, lambda s: s)
        assert sent[0][0] == "Queue finished" and sent[0][1].startswith("1 encoded · saved ")
        times = main.queue.queue_state["times"]  # for the time left: one job's measuring, and the check of its bytes
        assert times["fixed"][1] == 1 and times["sampled"][1] == j["size_in"] and times["sampled"][0] > 0
        assert times["auto"] == times["thorough"] == [0, 0]
        sent.clear()
        noisy = "frame=  120 fps=30 q=28.0 size=1024kB\n" * 20 + "No space left on device"  # cause last, like ffmpeg
        monkeypatch.setattr(ff, "encode", lambda *a, **k: (_ for _ in ()).throw(RuntimeError(noisy)))
        assert c.post("/api/jobs", json={**job, "paths": ["Show/S01/ep1-encoded.mkv"]}).json()["added"] == []  # our own encode
        (root / "Show/S01/ep1-encoded.mkv").unlink()
        c.post("/api/jobs", json=job)
        poll(lambda: sent, lambda s: len(s) >= 2)
        title, text = sent[0]
        assert title == "Encode failed" and text.startswith("Show/S01/ep1.mkv\n") and text.endswith("No space left on device")
        assert len(text) == len("Show/S01/ep1.mkv\n") + 300  # trimmed from the front, so the cause survives
        assert sent[1] == ("Queue finished", "1 failed")


def test_progress_speed_and_time_left():
    from app.worker import _progress
    now = [0.0]
    job = {"progress": 0.0, "speed": None, "eta": None}
    on = _progress(job, duration=1000, clock=lambda: now[0])
    on(0.0)
    assert job["speed"] is None  # one sample: no rate yet
    now[0] = 10
    on(0.05)  # 5% of 1000 s in 10 s: 5x realtime, 190 s left
    assert (job["progress"], job["speed"], job["eta"]) == (0.05, 5.0, 190)
    now[0] = 65
    on(0.10)  # the first sample is over 60 s old: rate from (10, 5%) to (65, 10%) only
    assert job["speed"] == pytest.approx(0.91, abs=0.01) and job["eta"] == 990
    now[0] = 200
    on(0.11)  # after a long pause every older sample is gone: the last figures stay until the next update
    assert (job["progress"], job["eta"]) == (0.11, 990)


def test_notify_request_shapes():
    from app.worker import notify_request
    d = notify_request("https://discord.com/api/webhooks/1/abc", "Queue finished", "3 encoded")
    assert json.loads(d.data) == {"content": "**Queue finished**\n3 encoded"}  # pyright: ignore[reportArgumentType]
    assert d.get_header("Content-type") == "application/json" and d.get_method() == "POST"
    g = notify_request("http://gotify.lan/message?token=T", "Encode failed", "a.mkv\nboom")
    assert json.loads(g.data) == {"title": "Encode failed", "message": "a.mkv\nboom", "priority": 5}  # pyright: ignore[reportArgumentType]
    assert g.full_url == "http://gotify.lan/message?token=T"
    n = notify_request("https://ntfy.sh/my-encodes", "Queue finished", "Ägypten.mkv done")
    assert n.data == "Ägypten.mkv done".encode() and n.get_header("Title") == "Queue finished"
    assert n.get_header("Content-type") == "text/plain; charset=utf-8"


def test_refuses_bad_notify_url(clip, tmp_path, monkeypatch):
    media_folder(clip, tmp_path, monkeypatch)
    monkeypatch.setenv("NOTIFY_URL", "ftp://example.com/topic")
    main = fresh_main()
    with pytest.raises(RuntimeError, match="NOTIFY_URL"), TestClient(main.app):
        pass


def test_api_auto_quality_job(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    monkeypatch.setattr(ff.quality, "TUNE_CLIPS", 1)
    main = fresh_main()
    with signed_in(main) as c:
        job = {"paths": ["Show/S01/ep1.mkv"], "encoder": "libx264", "preset": "veryfast", "auto_target": 90}
        assert c.post("/api/jobs", json={**job, "auto_target": 120}).status_code == 400
        monkeypatch.setattr(main.worker, "AUTO_MIN_SAVING", 0.99)  # nothing saves 99%: skipped, not encoded
        c.post("/api/jobs", json=job)
        js = finished_jobs(c)
        assert js[-1]["state"] == "skipped" and "already efficient" in js[-1]["error"]
        assert not (root / "Show" / "S01" / "ep1-encoded.mkv").exists()
        real = ff.tune
        rules = []
        def miss(*a, **k):  # even the best quality misses: skipped too
            rules.append((k.get("rule"), k.get("gap")))
            return {"quality": None}
        monkeypatch.setattr(ff, "tune", miss)
        assert c.post("/api/jobs", json={**job, "vmaf_rule": "most"}).status_code == 422
        assert c.post("/api/jobs", json={**job, "vmaf_rule": "average", "vmaf_gap": -1}).status_code == 400
        c.post("/api/jobs", json={**job, "vmaf_rule": "average", "vmaf_gap": 3})
        js = finished_jobs(c)
        assert js[-1]["state"] == "skipped" and "reaches VMAF 90" in js[-1]["error"]
        assert rules == [("average", 3)] and (js[-1]["settings"]["auto_rule"], js[-1]["settings"]["auto_gap"]) == ("average", 3)
        monkeypatch.setattr(ff, "tune", real)
        monkeypatch.setattr(main.worker, "AUTO_MIN_SAVING", 0.0)
        c.post("/api/jobs", json=job)
        js = finished_jobs(c)
        j = js[-1]
        assert j["state"] == "done", j
        assert j["settings"]["quality"] is not None and j["vmaf"]["vmaf"] >= 90 and j["vmaf"]["worst"] >= 88
        assert j["settings"]["preset"] == "veryfast"  # measured with the job's own settings
        assert (root / "Show" / "S01" / "ep1-encoded.mkv").exists()


def test_same_output_never_encodes_twice_at_once(clip, tmp_path, monkeypatch):
    """ep1.mkv and ep1.mp4 both encode to ep1-encoded.mkv: even with two encodes at once they never run together,
    so the second finds the output and is skipped instead of writing into the same file."""
    root = media_folder(clip, tmp_path, monkeypatch)
    shutil.copy(root / "Show" / "S01" / "ep1.mkv", root / "Show" / "S01" / "ep1.mp4")
    monkeypatch.setenv("PARALLEL_JOBS", "2")
    main = fresh_main()
    busy, most = [], []
    def encode(src, dst, *a, **k):
        busy.append(1)
        most.append(len(busy))
        time.sleep(0.5)
        busy.pop()
        dst.write_bytes(b"x")
        return 1
    monkeypatch.setattr(ff, "encode", encode)
    monkeypatch.setattr(main.worker, "_check_size", lambda *a: None)
    with signed_in(main) as c:
        c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264", "quality": 30})
        js = finished_jobs(c)
        assert [j["state"] for j in js] == ["done", "skipped"] and max(most) == 1, (js, most)


def test_cancel_running_job(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    s01 = root / "Show" / "S01"
    before = (s01 / "ep1.mkv").read_bytes()
    real = ff.commands.encode_cmd  # -re: encode at playback speed, so the 20 s clip is still running when cancelled
    monkeypatch.setattr(ff.encoding, "encode_cmd", lambda *a: [real(*a)[0], "-re", *real(*a)[1:]])
    main = fresh_main()
    with signed_in(main) as c:
        jid = c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264", "preset": "veryfast"}).json()["added"][0]
        poll(lambda: c.get("/api/jobs").json()[0], lambda j: j["state"] == "running" and j["progress"] > 0)
        assert c.delete(f"/api/jobs/{jid}").json() == {"ok": True}
        poll(lambda: main.queue.procs, lambda p: not p)  # worker has finished cleaning up
        assert c.get("/api/jobs").json()[0]["state"] == "cancelled"
    assert os.listdir(s01) == ["ep1.mkv"]  # no partial, no output
    assert (s01 / "ep1.mkv").read_bytes() == before


def test_cancelling_a_check_starts_the_next_job(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    shutil.copy(clip[1], root / "Show" / "S01" / "ep2.mkv")
    main = fresh_main()
    fake_encode(main, monkeypatch, 100)
    go = threading.Event()
    monkeypatch.setattr(ff, "verify", lambda *_a: go.wait(60))  # a long Thorough check
    with signed_in(main) as c:
        c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264", "quality": 30})
        try:
            poll(lambda: c.get("/api/jobs").json()[0], lambda j: j["phase"] == "verifying")
            c.delete("/api/jobs/1")
            poll(lambda: c.get("/api/jobs").json()[1], lambda j: j["state"] == "running")  # the old check still runs
        finally:
            go.set()


def test_api_bad_sample_skipped_and_broken_ffmpeg_pauses(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    real, calls = ff.sample_size, itertools.count()

    def one_bad(*a):
        if next(calls) == 0:
            raise RuntimeError("sample encode failed: Decode error rate 0.78 exceeds maximum 0.67")
        return real(*a)

    job = {"paths": ["Show"], "encoder": "libx264", "quality": 30, "preset": "veryfast"}  # folder: estimated in the job
    with signed_in(main) as c:
        monkeypatch.setattr(ff, "sample_size", one_bad)
        c.post("/api/jobs", json=job)
        js = finished_jobs(c)
        assert js[-1]["state"] in ("done", "skipped") and "Decode error" not in (js[-1]["error"] or ""), js[-1]

        def broken(_path):
            raise ff.ToolBroken("ffprobe can't start: symbol lookup error")
        monkeypatch.setattr(ff, "probe", broken)
        c.delete("/api/jobs?which=all")
        (root / "Show" / "S01" / "ep1-encoded.mkv").unlink(missing_ok=True)
        assert c.post("/api/jobs", json=job).json()["added"]
        q = poll(lambda: c.get("/api/queue").json(), lambda q: q["paused"])
        assert "symbol lookup error" in q["reason"]
        assert c.get("/api/jobs").json()[-1]["state"] == "queued"  # kept in line for after the fix
        assert c.post("/api/queue", json={"paused": True}).json()["reason"] is None


def test_a_failed_check_encodes_once_more_on_cpu_decode(clip, tmp_path, monkeypatch):
    media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    decodes, always = [], []
    def encode(src, dst, *a, gpu_decode=True, **k):
        decodes.append(gpu_decode)
        ff.options.GPU_DECODE = False  # turned off in Settings while it runs: it still gets its CPU try
        dst.write_bytes(b"x")
        return 1
    def check(*_a):
        if decodes[-1] or always:
            raise RuntimeError("the output has 9 frames, the source 10")
        return []
    monkeypatch.setattr(ff, "encode", encode)
    monkeypatch.setattr(ff, "check_output", check)
    monkeypatch.setattr(ff, "verify", lambda *a: None)
    monkeypatch.setattr(ff, "quick_info", lambda path: {"duration": 1.0})
    monkeypatch.setattr(ff.options, "GPU_DECODE", True)
    monkeypatch.setattr(main.worker, "_check_size", lambda *a: None)
    with signed_in(main) as c:
        job = {"paths": ["Show/S01/ep1.mkv"], "encoder": "libx264", "quality": 30, "delete_bad_output": True}
        for want in ("done", "failed"):
            c.post("/api/jobs", json=job)
            js = finished_jobs(c)
            assert js[-1]["state"] == want and decodes == [True, False], js
            (main.library.MEDIA_ROOT / js[-1]["dst"]).unlink(missing_ok=True)
            decodes.clear()
            always.append(True)
            ff.options.GPU_DECODE = True


def test_turning_deinterlace_off_spares_the_running_job_but_not_its_retry(tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch, LOGIN="off")
    src = main.library.MEDIA_ROOT / "Show" / "a.mkv"
    src.write_bytes(b"x")
    monkeypatch.setattr(ff, "probe", lambda _p: {**HDR_INFO, "hdr": False, "size": 1, "interlaced": True, "tagged": False, "remuxed": False})
    monkeypatch.setattr(ff.options, "DEINTERLACE", True)
    seen = []
    def check_size(_job, _src, _info):
        ff.options.DEINTERLACE = False  # turned off in Settings just after the job started
    def encode(_src, _dst, settings, info, **_k):
        seen.append(ff.video_args(settings, info))  # raises when it's refused
        raise RuntimeError("far enough")
    monkeypatch.setattr(main.worker, "_check_size", check_size)
    monkeypatch.setattr(ff, "encode", encode)
    with TestClient(main.app) as c:
        c.post("/api/queue", json={"deinterlace": True})
        c.post("/api/jobs", json={"paths": ["Show/a.mkv"], "encoder": "libx264", "quality": 30})
        j = finished_jobs(c)[-1]
        assert len(seen) == 1 and j["error"] == "far enough", j
        c.post(f"/api/jobs/{j['id']}/retry")
        j = finished_jobs(c)[-1]
        assert len(seen) == 1 and "interlaced video can't be encoded" in j["error"], j


def test_damaged_audio_retries_with_chosen_codec(clip, tmp_path, monkeypatch):
    media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    audio = []
    def encode(src, dst, settings, *a, **k):
        audio.append(settings["audio"]["mode"])
        dst.write_bytes(b"x")
        return 1
    def verify(path, *a):
        if audio[-1] == "copy":
            raise ff.AudioBroken("the output doesn't decode cleanly: [mp3float @ 0x5] Header missing")
    monkeypatch.setattr(ff, "encode", encode)
    monkeypatch.setattr(ff, "verify", verify)
    monkeypatch.setattr(ff, "check_output", lambda *a: [])  # the fake encode is one byte
    monkeypatch.setattr(ff, "quick_info", lambda path: {"duration": 1.0})
    monkeypatch.setattr(main.worker, "_check_size", lambda *a: None)
    with signed_in(main) as c:
        assert c.get("/api/queue").json()["audio_retry"] is None  # off by default
        job = {"paths": ["Show/S01/ep1.mkv"], "encoder": "libx264", "quality": 30, "delete_bad_output": True}
        c.post("/api/jobs", json=job)
        js = finished_jobs(c)
        assert js[-1]["state"] == "failed" and audio == ["copy"], js
        assert c.post("/api/queue", json={"audio_retry": "opus"}).json()["audio_retry"] == "opus"
        c.post("/api/jobs", json=job)
        js = finished_jobs(c)
        assert js[-1]["state"] == "done" and audio == ["copy", "copy", "opus"], js
        assert js[-1]["settings"]["audio"]["mode"] == "opus"
        assert c.post("/api/queue", json={"audio_retry": "off"}).json()["audio_retry"] is None


def test_a_file_converted_to_play_anywhere_may_grow(tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch)
    monkeypatch.setattr(ff, "tune", lambda *a, **k: {"quality": 20, "vmaf": 95, "worst": 94, "bytes": [1000] * 3, "secs": [1.0] * 3})
    info = {**HDR_INFO, "size": 100}
    for allow, state in ((True, "running"), (False, "skipped")):
        job = {"state": "running", "src": "Show/a.mkv", "size_in": 100, "allow_bigger": allow, "error": None,
               "settings": {"encoder": "libx264", "quality": None, "auto_target": 95, "audio": {"mode": "copy"}}}
        main.worker._auto_quality(job, __file__, info)
        assert job["state"] == state and (job["settings"]["quality"] == 20) == allow, job


def test_a_full_drive_fails_the_job_before_the_encode(tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch)
    disk = lambda free, total=10**12: monkeypatch.setattr(main.worker.shutil, "disk_usage", lambda _p: shutil._ntuple_diskusage(total, 0, free))
    check = lambda info={}, **job: main.worker._check_space({"estimate": None, "size_in": 1000, "settings": {}, **job}, tmp_path, {"duration": 100, **info})
    disk(500)
    with pytest.raises(RuntimeError, match="not enough free space"):
        check()
    check(estimate=400)
    check({"clip": (0, 40)})  # only a part of the file
    check(settings={"fit_bytes": 300})
    disk(0, total=0)  # a network mount that doesn't say
    check()
