"""Adding, holding, retrying and clearing jobs: app/queue.py, and the trash: app/replacing.py."""
import json
import os
import shutil
import time

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from helpers import empty_app, finished_jobs, fresh_main, media_folder, poll, signed_in

from app import ffmpeg as ff


def test_in_window():
    from app.queue import in_window
    assert in_window(3, "") and in_window(23, "")
    assert in_window(1, "1-8") and in_window(7, "1-8") and not in_window(8, "1-8") and not in_window(0, "1-8")
    assert in_window(23, "22-6") and in_window(0, "22-6") and in_window(5, "22-6") and not in_window(6, "22-6")
    assert not in_window(12, "22-6")
    assert in_window(23, "0-24") and in_window(0, "0-24")
    for bad in ("1to8", "25-3", "8"):
        with pytest.raises(ValueError):
            in_window(0, bad)


def test_queue_pause_and_move_to_top(clip, tmp_path, monkeypatch):
    media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    with signed_in(main) as c:
        assert c.get("/api/queue").json() == {"paused": False, "reason": None, "parallel": 1, "gpu_decode": True, "deinterlace": False, "stream_pause": False, "watching": None, "audio_retry": None, "thorough_speed": None,
                                              "times": {k: [0, 0] for k in ("auto", "fixed", "thorough", "sampled")}, "hours": "", "in_window": True,
                                              "left": None, "left_jobs": 0, "running_progress": None, "away": [],
                                              "counts": dict.fromkeys(main.queue.JOB_FILTERS, 0)}
        assert c.post("/api/queue", json={"paused": True}).json()["paused"]
        for bad in (0, 5):
            assert c.post("/api/queue", json={"parallel": bad}).status_code == 422
        r = c.post("/api/queue", json={"parallel": 3}).json()
        assert r["parallel"] == 3 and r["paused"]  # one setting at a time: the pause stays
        job = {"paths": ["Show"], "encoder": "libx264", "quality": 30, "preset": "veryfast", "max_height": 480}
        c.post("/api/jobs", json=job)
        time.sleep(1.5)
        assert c.get("/api/jobs").json()[0]["state"] == "queued"  # paused: nothing starts
        # the order is only rearranged among waiting jobs
        main.queue.jobs[:0] = [{"id": 90, "src": "a.mkv", "state": "done"}]
        main.queue.jobs.append({"id": 91, "src": "b.mkv", "state": "queued"})
        assert c.post("/api/jobs/90/top").status_code == 409
        assert c.post("/api/jobs/99/top").status_code == 404
        assert c.post("/api/jobs/91/top").status_code == 200
        assert [j["id"] for j in c.get("/api/jobs").json()][:2] == [90, 91]
        main.queue.jobs[:] = [j for j in main.queue.jobs if j["id"] not in (90, 91)]
        main.queue.save_jobs()
    main = fresh_main()
    with signed_in(main) as c:  # the pause and the limit survive a restart
        assert c.get("/api/queue").json()["paused"] and c.get("/api/queue").json()["parallel"] == 3
        time.sleep(1.5)
        assert c.get("/api/jobs").json()[0]["state"] == "queued"
        c.post("/api/queue", json={"paused": False})
        js = finished_jobs(c)
        assert js[0]["state"] == "done", js[0]


def test_api_langs(clip, tmp_path, monkeypatch):
    media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    monkeypatch.setattr(main.worker, "job_loop", lambda: None)
    with signed_in(main) as c:
        job = {"paths": ["Show"], "encoder": "libx264", "quality": 30}
        assert c.post("/api/jobs", json={**job, "langs": "english"}).status_code == 400
        c.post("/api/jobs", json={**job, "langs": "eng, JPN"})
        assert c.get("/api/jobs").json()[0]["settings"]["audio"]["langs"] == ["eng", "jpn"]
        est = {"path": "Show/S01/ep1.mkv", "encoder": "libx264", "quality": 30}
        assert c.get("/api/estimate", params=est).json()["kept"] == [1]
        assert c.get("/api/estimate", params={**est, "langs": "jpn"}).json()["kept"] == [1]  # its only audio stays


def test_hold_and_pause_jobs(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    shutil.copy(clip[1], root / "Show" / "S01" / "ep2.mkv")
    real = ff.commands.encode_cmd  # -re: encode at playback speed, so the 20 s clip is still running while paused
    monkeypatch.setattr(ff.encoding, "encode_cmd", lambda *a: [real(*a)[0], "-re", *real(*a)[1:]])
    main = fresh_main()
    with signed_in(main) as c:
        c.post("/api/queue", json={"paused": True})
        ep1, ep2 = c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264", "preset": "veryfast",
                                             "max_height": 480}).json()["added"]
        assert c.post(f"/api/jobs/{ep1}/hold", json={"on": True}).status_code == 200
        assert c.post(f"/api/jobs/{ep1}/hold", json={"on": True}).status_code == 409  # already held
        assert c.post(f"/api/jobs/{ep1}/pause", json={"on": True}).status_code == 409  # not running
        assert c.post("/api/jobs", json={"paths": ["Show/S01/ep1.mkv"], "encoder": "libx264"}).json()["added"] == []
        c.post("/api/queue", json={"paused": False})
        by_id = lambda: {j["id"]: j for j in c.get("/api/jobs").json()}
        js = poll(by_id, lambda js: js[ep2]["state"] == "running" and js[ep2]["progress"] > 0)
        assert js[ep1]["state"] == "held"  # skipped: the next job started instead
        assert c.post(f"/api/jobs/{ep2}/pause", json={"on": True}).status_code == 200
        time.sleep(1)
        frozen = by_id()[ep2]["progress"]
        with open(f"/proc/{main.queue.procs[ep2].pid}/stat") as f:
            assert f.read().split(") ")[1][0] == "T"  # stopped by SIGSTOP, not killed
        time.sleep(1.5)
        assert by_id()[ep2]["progress"] == frozen and by_id()[ep2]["paused"]
        c.post(f"/api/jobs/{ep2}/pause", json={"on": False})
        js = poll(by_id, lambda js: js[ep2]["state"] not in ("queued", "running"))
        assert js[ep2]["state"] == "done" and not js[ep2]["paused"], js[ep2]
        assert ff.probe(root / "Show" / "S01" / "ep2-encoded.mkv")["duration"] == pytest.approx(20, abs=0.5)
        c.post("/api/queue", json={"paused": True})  # so the released job doesn't start: nothing runs past the test
        assert c.post(f"/api/jobs/{ep1}/hold", json={"on": False}).status_code == 200
        assert by_id()[ep1]["state"] == "queued"  # released: back in line
        r = c.get("/api/jobs", params={"q": "EP1", "limit": 0})
        assert r.json() == [] and r.headers["X-Total"] == "1"  # any case; counted past the limit
        assert c.post("/api/jobs/hold", json={"on": True, "q": "nothing"}).json()["changed"] == 0
        assert c.post("/api/jobs/hold", json={"on": True}).json()["changed"] == 1  # only waiting jobs: ep2 is done
        assert by_id()[ep1]["state"] == "held"
        assert c.post("/api/jobs/hold", json={"on": False, "q": "s01/"}).json()["changed"] == 1
        assert by_id()[ep1]["state"] == "queued"


def test_queue_survives_restart(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    s01 = root / "Show" / "S01"
    cache = tmp_path / "cache"
    cache.mkdir()
    settings = {"encoder": "libx264", "quality": 30, "preset": "veryfast", "max_height": 480,
                "audio": {"mode": "copy", "kbps": 128}}
    # what a container killed mid-encode leaves behind: one running job, one finished, one queued later
    saved = [
        {"id": 7, "src": "Show/S01/ep1.mkv", "dst": "Show/S01/ep1-encoded.mkv", "settings": settings, "state": "running",
         "progress": 0.4, "error": None, "size_in": (s01 / "ep1.mkv").stat().st_size, "size_out": None, "estimate": None},
        {"id": 3, "src": "old.mkv", "dst": "old.mkv", "settings": settings, "state": "done",
         "progress": 1.0, "error": None, "size_in": 1, "size_out": 1, "estimate": None},
    ]
    (cache / "jobs.json").write_text(json.dumps(saved))
    (s01 / ".ep1-encoded.mkv.partial").write_bytes(b"half")
    main = fresh_main()
    with signed_in(main) as c:
        jobs = poll(lambda: {j["id"]: j for j in c.get("/api/jobs").json()}, lambda js: js[7]["state"] == "done")
        assert jobs[7]["state"] == "done" and jobs[3]["state"] == "done"
        assert ff.probe(s01 / "ep1-encoded.mkv")["height"] == 480
        assert not (s01 / ".ep1-encoded.mkv.partial").exists()
        # paused for the rest of the test: the new job never runs, so the totals below don't move
        c.post("/api/queue", json={"paused": True})
        shutil.copy(s01 / "ep1.mkv", s01 / "ep2.mkv")  # ep1 is encoded now, so it wouldn't be queued again
        new = c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264"}).json()["added"]
        assert new == [8]  # ids continue after the restored ones
        on_disk = json.loads((cache / "jobs.json").read_text())
        assert {j["id"] for j in on_disk} == {3, 7, 8}
        # totals: seeded from the finished job already listed (1 -> 1), plus the one that just finished
        out = (s01 / "ep1-encoded.mkv").stat().st_size
        want = {"before": 1 + jobs[7]["size_in"], "after": 1 + out}
        assert c.get("/api/totals").json() == want
        c.delete("/api/jobs/3")  # dismissing doesn't take it out of the totals
        assert c.get("/api/totals").json() == want
    main = fresh_main()
    with signed_in(main) as c:  # and they survive a restart
        assert c.get("/api/totals").json() == want
        assert c.delete("/api/totals").json() == {"before": 0, "after": 0}
    main = fresh_main()
    with signed_in(main) as c:  # a reset is saved: not re-seeded from the finished jobs
        assert c.get("/api/totals").json() == {"before": 0, "after": 0}
    # corrupt state file: start empty rather than crash
    (cache / "jobs.json").write_text("{not json")
    main = fresh_main()
    with signed_in(main) as c:
        assert c.get("/api/jobs").json() == []
    assert (cache / "jobs.corrupt").exists()


def test_restart_deletes_the_interrupted_partial(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    s01 = root / "Show" / "S01"
    cache = tmp_path / "cache"
    cache.mkdir()
    job = {"id": 1, "src": "Show/S01/ep1.mkv", "dst": "Show/S01/ep1-encoded.mkv", "settings": {}, "state": "running",
           "progress": 0.4, "error": None, "size_in": 1, "size_out": None, "estimate": None}
    (cache / "jobs.json").write_text(json.dumps([job]))
    (cache / "queue.json").write_text(json.dumps({"paused": True}))  # so the job doesn't rerun and overwrite it
    (s01 / ".ep1-encoded.mkv.partial").write_bytes(b"half")
    main = fresh_main()
    with signed_in(main) as c:
        assert c.get("/api/jobs").json()[0]["state"] == "queued"
        assert os.listdir(s01) == ["ep1.mkv"]


def test_clear_queue(clip, tmp_path, monkeypatch):
    media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    monkeypatch.setattr(main.worker, "job_loop", lambda: None)  # states stay as set below
    with signed_in(main) as c:
        states = ["done", "skipped", "failed", "cancelled", "queued", "running"]
        main.queue.jobs[:] = [{"id": i, "src": f"{i}.mkv", "state": st} for i, st in enumerate(states)]
        main.queue.totals.update(before=10, after=5)
        assert c.delete("/api/jobs", params={"which": "nope"}).status_code == 400
        c.delete("/api/jobs", params={"which": "completed"})
        assert [j["state"] for j in c.get("/api/jobs").json()] == ["queued", "running"]
        assert c.get("/api/totals").json() == {"before": 0, "after": 0}
        c.delete("/api/jobs", params={"which": "all"})
        assert [j["state"] for j in c.get("/api/jobs").json()] == ["running"]  # left to finish
        main.queue.jobs[:] = [{"id": i, "src": f"{i}.mkv", "state": st} for i, st in enumerate(states)]
        main.queue.totals.update(before=10, after=5)
        c.delete("/api/jobs", params={"which": "failed"})
        assert "failed" not in [j["state"] for j in c.get("/api/jobs").json()]
        assert c.get("/api/totals").json() == {"before": 10, "after": 5}  # failed jobs never counted
        c.delete("/api/jobs", params={"which": "skipped"})
        assert c.get("/api/totals").json() == {"before": 10, "after": 5}  # nor skipped ones
        c.delete("/api/jobs", params={"which": "done"})
        assert [j["state"] for j in c.get("/api/jobs").json()] == ["cancelled", "queued", "running"]
        assert c.get("/api/totals").json() == {"before": 0, "after": 0}


def test_retry_failed_job(clip, tmp_path, monkeypatch):
    media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    monkeypatch.setattr(main.worker, "job_loop", lambda: None)  # states stay as set below
    with signed_in(main) as c:
        main.queue.jobs[:] = [{"id": 0, "src": "a.mkv", "state": "failed", "progress": 0.6, "error": "No space left",
                         "size_out": None, "phase": "encoding", "step": 3, "original_deleted": False,
                         "settings": {"quality": 24, "auto_target": 95}},
                        {"id": 1, "src": "b.mkv", "state": "queued"},
                        {"id": 2, "src": "b.mkv", "state": "failed"},
                        {"id": 3, "src": "c.mkv", "state": "done"}]
        assert c.post("/api/jobs/9/retry").status_code == 404
        assert c.post("/api/jobs/3/retry").status_code == 409  # not failed
        assert c.post("/api/jobs/2/retry").status_code == 409  # same file already queued
        assert c.post("/api/jobs/0/retry").status_code == 200
        js = c.get("/api/jobs").json()
        assert [j["id"] for j in js] == [1, 2, 3, 0]  # back of the queue, like a re-add
        j = js[-1]
        assert (j["state"], j["progress"], j["error"], j["phase"], j["step"]) == ("queued", 0.0, None, None, 0)
        assert j["settings"]["quality"] == 24  # Auto's measured quality is kept: no second measurement


def test_api_retry_failed(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()

    def unreadable(_path):
        raise ValueError("ffprobe failed: Invalid data found when processing input")
    monkeypatch.setattr(ff, "probe", unreadable)
    with signed_in(main) as c:
        c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264", "quality": 30})
        poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] == "failed")
        c.post("/api/queue", json={"paused": True})  # so the retried job stays queued to look at
        assert c.post("/api/jobs/retry-failed").json() == {"retried": 1, "missing": 0}
        assert [j["state"] for j in c.get("/api/jobs").json()] == ["queued"]
        assert c.post("/api/jobs/retry-failed").json() == {"retried": 0, "missing": 0}  # nothing failed now
        kept, ep1 = main.queue.jobs[:], "Show/S01/ep1.mkv"
        main.queue.jobs[:] = [{"id": 1, "src": ep1, "dst": "1", "state": "failed"}, {"id": 2, "src": ep1, "dst": "2", "state": "failed"},
                        {"id": 3, "src": "other.mkv", "dst": "other-encoded.mkv", "state": "queued"}]
        assert c.post("/api/jobs/retry-failed").json() == {"retried": 1, "missing": 0}  # a file that failed twice: once
        assert [(j["id"], j["state"]) for j in main.queue.jobs] == [(2, "failed"), (3, "queued"), (1, "queued")]
        main.queue.jobs[:] = kept
        c.post("/api/queue", json={"paused": False})
        poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] == "failed")
        (root / "Show" / "S01" / "ep1.mkv").unlink()
        assert c.post("/api/jobs/retry-failed").json() == {"retried": 0, "missing": 1}


def test_a_restored_file_never_stops_the_trash_cleanup(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIA_ROOT", str(tmp_path))
    monkeypatch.setenv("CACHE_ROOT", str(tmp_path / "cache"))
    main = fresh_main()
    kept = tmp_path / main.library.TRASH_DIR / "1-1" / "x.mkv"
    kept.parent.mkdir(parents=True)
    main.queue.trash[:] = [{"job_id": 1, "src": "x.mkv", "path": main.library.rel(kept), "until": 0}]
    monkeypatch.setattr(main.replacing, "_tidy", lambda _d: main.queue.trash.clear())  # Restore takes the entry out mid-purge
    main.replacing.purge_trash()
    # and a failed prune still lets the trash be purged
    ran = []
    def stop(_s):
        raise KeyboardInterrupt
    def prune_cache():
        raise FileNotFoundError("vanished")
    monkeypatch.setattr(main, "prune_cache", prune_cache)
    monkeypatch.setattr(main.replacing, "purge_trash", lambda: ran.append(1))
    monkeypatch.setattr(main.time, "sleep", stop)
    with pytest.raises(KeyboardInterrupt):
        main._prune_loop()
    assert ran == [1]


def test_restore_after_the_folder_was_renamed(tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch)
    season = main.library.MEDIA_ROOT / "Show" / "Season 1"
    season.mkdir(parents=True)
    src = season / "a.mkv"
    src.write_bytes(b"original")
    job = {"id": 1, "src": main.library.rel(src), "dst": main.library.rel(src), "renamed": True, "state": "done",
           "original_deleted": True, "trashed_until": None, "settings": {}}
    main.queue.jobs[:] = [job]
    main.replacing._to_trash(job, src)
    src.write_bytes(b"encode")
    season.rename(season.with_name("Season 01"))
    main.replacing.restore_original(1)
    assert src.read_bytes() == b"original" and not main.queue.trash and not job["renamed"]
    assert (season.with_name("Season 01") / "a.mkv").read_bytes() == b"encode"


def test_switches_in_settings_are_remembered(tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch, LOGIN="off")
    monkeypatch.setattr(ff.options, "GPU_DECODE", True)  # restored after: the test turns it off
    monkeypatch.setattr(ff.options, "DEINTERLACE", False)  # and this on
    with TestClient(main.app) as c:
        assert c.get("/api/queue").json()["gpu_decode"] and ff.options.GPU_DECODE  # on by default
        assert c.post("/api/queue", json={"gpu_decode": False}).json()["gpu_decode"] is False and not ff.options.GPU_DECODE
        assert not c.get("/api/queue").json()["deinterlace"] and not ff.options.DEINTERLACE  # off until turned on
        assert c.post("/api/queue", json={"deinterlace": True}).json()["deinterlace"] is True and ff.options.DEINTERLACE
        ff.options.GPU_DECODE, ff.options.DEINTERLACE = True, False
        main.queue.load_queue()  # as at a restart
        assert ff.options.DEINTERLACE and not ff.options.GPU_DECODE


def test_long_job_lists_are_compressed(tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch, LOGIN="off")
    with TestClient(main.app) as c:
        main.queue.jobs[:] = [{"id": i, "src": f"{i}.mkv", "state": "done"} for i in range(50)]
        r = c.get("/api/jobs", headers={"Accept-Encoding": "gzip"})
        assert r.headers["content-encoding"] == "gzip" and len(r.json()) == 50


def test_time_left_and_filters(tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch, LOGIN="off")
    with TestClient(main.app) as c:
        main.queue.queue_state["paused"] = True  # the hand-made jobs below must not start
        main.queue.jobs[:] = [{"id": 1, "state": "running", "size_in": 1000, "progress": 0.5, "eta": 100, "rate": 0.005,
                               "settings": {}},
                              {"id": 2, "state": "queued", "size_in": 500, "settings": {}},
                              {"id": 3, "state": "queued", "size_in": 1500, "settings": {}},
                              {"id": 4, "state": "held", "size_in": 10**9}]
        # 500 bytes of source left in 100 s: 5 bytes/s, so the 2000 queued bytes take 400 s more; held jobs don't count
        q = c.get("/api/queue").json()
        assert (q["left"], q["left_jobs"]) == (500, 3)
        assert q["running_progress"] == 0.5
        assert q["counts"] == {"all": 4, "running": 1, "queued": 2, "done": 0, "skipped": 0, "failed": 0, "held": 1}
        # the Queue panel fetches one filter, one page at a time
        assert [j["id"] for j in c.get("/api/jobs?show=queued&limit=1").json()] == [2]
        assert [j["id"] for j in c.get("/api/jobs?show=queued").json()] == [2, 3]
        assert len(c.get("/api/jobs").json()) == 4
        assert c.get("/api/jobs?show=bogus").status_code == 400
        main.queue.jobs[:] = []
        assert c.get("/api/queue").json()["left"] is None
    # two running at different speeds: the time left uses their combined rate
    main.queue.jobs[:] = [{"state": "running", "size_in": 100, "progress": 0.5, "eta": 10, "rate": 0.05, "settings": {}},
                          {"state": "running", "size_in": 100, "progress": 0.5, "eta": 50, "rate": 0.01, "settings": {}},
                          {"state": "queued", "size_in": 60, "settings": {}}]
    assert main.queue._time_left() == (27, 3)  # 160 bytes left at 5 + 1 bytes/s
    # encoded and being checked: nothing left of it, but the queue still goes at the speed it had
    main.queue.jobs[:] = [{"state": "running", "size_in": 100, "progress": 1.0, "eta": 0, "rate": 0.05, "settings": {},
                           "thorough_check": True, "phase": "verifying", "encoded_at": time.monotonic() - 40},
                          {"state": "queued", "size_in": 60, "settings": {"auto_target": 95, "quality": None}}]
    assert main.queue._time_left() == (12, 2)
    # what earlier jobs took around their encodes is added: 60 s left of the first one's 100 s check, then 30 s to
    # measure the second and 12 s to check it
    main.queue.learn_time("thorough", 50, 50)
    main.queue.learn_time("auto", 30, 1)
    main.queue.learn_time("sampled", 20, 100)
    assert main.queue._time_left() == (114, 2)
    main.queue.queue_state["parallel"] = 2  # shared between the two
    assert main.queue._time_left() == (63, 2)
    main.queue.learn_time("auto", 60, 1)  # newer jobs count for more
    assert main.queue._time_for("auto", 1) == pytest.approx(87 / 1.9)


def test_restore_never_overwrites_a_file(tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch)
    src = main.library.MEDIA_ROOT / "Show" / "a.mkv"
    encoded = src.with_name("a-encoded.mkv")
    def trashed(**more):
        src.write_bytes(b"original")
        job = {"id": 1, "src": "Show/a.mkv", "dst": "Show/a-encoded.mkv", "renamed": False, "state": "done",
               "original_deleted": True, "trashed_until": None, "settings": {}, **more}
        main.queue.jobs[:] = [job]
        main.replacing._to_trash(job, src)
        return main.library.MEDIA_ROOT / main.queue.trash[0]["path"]
    def refused(match):
        with pytest.raises(HTTPException) as e:
            main.replacing.restore_original(1)
        assert e.value.status_code == 409 and match in e.value.detail

    kept = trashed()
    src.write_bytes(b"new")  # another file has the original's name now
    refused("exists again")
    assert src.read_bytes() == b"new" and kept.read_bytes() == b"original"
    src.unlink()
    main.replacing.restore_original(1)
    assert src.read_bytes() == b"original" and not main.queue.trash

    kept = trashed(dst="Show/a.mkv", renamed=True)
    src.write_bytes(b"encode")
    encoded.write_bytes(b"other")  # the name the encode would go back to is taken
    refused("a-encoded.mkv already exists")
    assert (src.read_bytes(), encoded.read_bytes(), kept.read_bytes()) == (b"encode", b"other", b"original")
    encoded.unlink()
    kept.unlink()  # or its drive isn't mounted: the encode keeps its place
    refused("missing")
    assert src.read_bytes() == b"encode"


def test_history_by_day_and_library(tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch)
    queue, cache = main.queue, main.library.CACHE_ROOT
    cache.mkdir(parents=True, exist_ok=True)

    def job(i, src, before, after, **more):
        return {"id": i, "src": src, "dst": f"{src}-encoded", "settings": {}, "state": "done", "size_in": before, "size_out": after, **more}
    # first start with a history: the jobs still listed, and what the totals know beyond them
    queue.jobs[:] = [job(1, "Show/a.mkv", 100, 40), job(2, "@quick/b.mkv", 9, 1, quick=True), job(3, "Show/c.mkv", 50, None, state="failed")]
    main.library.TOTALS_FILE.write_text(json.dumps({"before": 400, "after": 140}))
    queue.load_queue()
    assert queue.get_history() == {"earlier": {"Show": [1, 100, 40], "": [0, 300, 100]}}
    day = queue.time.strftime("%Y-%m-%d")
    queue.count_saved(job(4, "Movies/Film/d.mkv", 70, 30))
    queue.count_saved(job(5, "Movies/e.mkv", 30, 10))
    queue.count_saved(job(6, "@quick/f.mkv", 30, 10, quick=True))
    queue.reset_totals()  # saves
    want = {"earlier": {"Show": [1, 100, 40], "": [0, 300, 100]}, day: {"Movies": [2, 100, 40]}}
    assert queue.get_history() == want
    queue.history.clear()
    queue.load_queue()  # a restart: read back, not seeded again
    assert queue.get_history() == want and queue.totals == {"before": 0, "after": 0}
    main.library.HISTORY_FILE.write_text("{not json")
    queue.load_queue()  # totals were reset, so only the listed job is known
    assert queue.get_history() == {"earlier": {"Show": [1, 100, 40]}} and list(cache.glob("history.corrupt"))


def test_a_damaged_trash_list_is_kept(tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch)
    main.library.CACHE_ROOT.mkdir(parents=True)
    main.library.TRASH_FILE.write_text('[{"job_id": 1, "src": "Show/a.mkv"')
    main.queue.load_queue()
    assert main.queue.save_jobs()
    assert "Show/a.mkv" in (main.library.CACHE_ROOT / "trash.corrupt").read_text() and main.queue.trash == []
    main.library.JOBS_FILE.with_suffix(".tmp").mkdir()  # nothing can be written there
    assert not main.queue.save_jobs()


def test_only_a_finished_estimate_is_reused(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    main.library.available[:] = ["libx264"]
    src, info, _ = main.library.load("Show/S01/ep1.mkv")
    req = main.queue.JobRequest(paths=["Show"], encoder="libx264", quality=30)
    settings = main.queue.job_settings(req)
    times = ff.sample_times(info)
    samples = {times[0]: (10**9, 4.0)}  # the page is still sampling
    main.preview.estimates[main.preview.estimate_key(src, settings)] = {"samples": samples}
    new = lambda: main.queue.new_job(src, root / "Show" / "out.mkv", settings, req)
    assert new()["estimate"] is None  # the job takes its own samples
    samples.update({t: (1000, 4.0) for t in times})
    assert new()["estimate"]
