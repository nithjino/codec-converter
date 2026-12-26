"""Quick convert: app/quick.py."""
import re
import subprocess
import time

import pytest
from fastapi.testclient import TestClient
from helpers import empty_app, login, poll, signed_in

from app import ffmpeg as ff


def test_quick_convert_upload_to_download(phone, tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch)
    with TestClient(main.app) as c:
        assert c.put("/api/quick?name=a.mov", content=b"x").status_code == 401
        login(c)
        assert c.put("/api/quick?name=a.exe", content=b"x").status_code == 400
        r = c.put("/api/quick?name=a.mov", content=b"not a video")
        assert r.status_code == 400 and not list(main.library.QUICK_DIR.iterdir())  # nothing left behind
        with monkeypatch.context() as m:
            def hangs(_p):
                raise subprocess.TimeoutExpired("ffprobe", 60)
            m.setattr(main.quick, "load", hangs)
            with pytest.raises(subprocess.TimeoutExpired):
                c.put("/api/quick?name=a.mov", content=b"x")
        assert not list(main.library.QUICK_DIR.iterdir())
        path = c.put("/api/quick", params={"name": "../../My clip.MOV"}, content=phone.read_bytes()).json()["path"]
        assert re.fullmatch(r"@quick/[0-9a-f]{16}/_.._My clip.mov|@quick/[0-9a-f]{16}/[^/]*My clip.mov", path)
        assert main.library.media(path).resolve().parent.parent == main.library.QUICK_DIR
        assert c.get("/api/probe", params={"path": path}).json()["goals"]["play"]["encoder"] == "copy"
        for bad in ("@quick/../jobs.json", "@quick/../../etc/passwd", "@quick/"):
            assert c.get("/api/probe", params={"path": bad}).status_code == 403
        bad = c.post("/api/quick/convert", json={"path": path, "goal": "size", "size_mb": 0.01})
        assert bad.status_code == 400 and "too small" in bad.json()["detail"]
        c.post("/api/queue", json={"paused": True})  # the library's pause doesn't hold these
        ids = [c.post("/api/quick/convert", json={"path": path, **g}).json()["job"] for g in (
            {"goal": "play"}, {"goal": "size", "size_mb": 0.4, "start": 1, "end": 5})]
        jobs = [poll(lambda i=i: c.get(f"/api/jobs/{i}").json(), lambda j: j["state"] in ("done", "failed", "skipped")) for i in ids]
        assert [j["state"] for j in jobs] == ["done", "done"], [j["error"] for j in jobs]
        r = c.get(f"/api/jobs/{ids[1]}/download")
        assert r.status_code == 200 and len(r.content) <= 400_000 and "My%20clip.mp4" in r.headers["content-disposition"]
        assert c.get(f"/api/jobs/{ids[0]}/download?inline=1", headers={"Range": "bytes=0-9"}).status_code == 206
        tags = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags", "-of", "json",
                               str(main.library.media(jobs[0]["dst"]))], capture_output=True, text=True, check=True).stdout
        assert "37.1" not in tags and "CODEC_CONVERTER" in tags  # where it was filmed isn't sent along
        assert c.get("/api/totals").json()["before"] == 0
        main.prune_cache(time.time() + 30 * 86400)
        assert main.library.media(path).exists()  # not a preview: only purge_quick may take it
        main.quick.purge_quick()
        assert main.library.media(path).exists()
        main.quick.purge_quick(time.time() + main.library.QUICK_HOURS * 3600 + 60)
        assert not main.library.media(path).exists() and c.get("/api/jobs").json() == []


def test_quick_convert_takes_the_job_options(phone, tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch)
    monkeypatch.setattr(main.worker, "_next_job", lambda: None)  # only what is queued matters here
    with signed_in(main) as c:
        path = c.put("/api/quick?name=a.mov", content=phone.read_bytes()).json()["path"]
        send = lambda **o: c.post("/api/quick/convert", json={"path": path, **o})
        def queued(**o):
            r = send(**o)
            assert r.status_code == 200, r.text
            return c.get(f"/api/jobs/{r.json()['job']}").json()
        plain = queued(goal="small")
        assert plain["settings"]["auto_target"] == ff.VMAF_TARGET and not plain["allow_bigger"]
        assert plain["settings"]["container"] == "mp4" and plain["settings"]["encoder"] != "libx264"
        nulls = queued(goal="small", encoder=None, quality=None, auto_target=None)
        assert nulls["settings"] == plain["settings"]
        j = queued(goal="small", encoder="libx264", auto_target=90, vmaf_rule="average", vmaf_gap=3, max_height=720, audio="opus",
                   kbps=96, container="mkv", crop=True, anime=True, langs="eng", thorough_check=True, delete_bad_output=True)
        s = j["settings"]
        assert (s["encoder"], s["auto_target"], s["auto_rule"], s["auto_gap"]) == ("libx264", 90, "average", 3)
        assert s["max_height"] == 720 and s["crop"] is True and s["anime"] is True and s["no_location"]
        assert (s["audio"]["mode"], s["audio"]["kbps"], s["audio"]["langs"]) == ("opus", 96, ["eng"])
        assert j["dst"].endswith(".mkv") and j["quick"] and j["thorough_check"] and j["delete_bad_output"]
        s = queued(goal="small", encoder="libx264", quality=30)["settings"]
        assert s["quality"] == 30 and "auto_target" not in s  # not the goal's target
        assert queued(goal="play", start=0)["settings"]["encoder"] == "copy"
        j = queued(goal="play", max_height=480)  # a copied picture can't be scaled
        assert j["settings"]["encoder"] != "copy" and j["settings"]["max_height"] == 480 and j["allow_bigger"]
        assert not queued(goal="play", encoder="libx264", delete_bigger=True)["allow_bigger"]
        for bad in ({"goal": "mp4", "crop": True}, {"goal": "mp4", "end": 3}, {"goal": "play", "encoder": "copy", "quality": 20},
                    {"goal": "small", "encoder": "nope"}, {"goal": "small", "auto_target": 900}):
            assert send(**bad).status_code == 400, bad


def test_quick_jobs_take_the_next_free_slot_even_when_paused(tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch, ENCODE_HOURS="", PARALLEL_JOBS="2")
    job = lambda i, state="queued", quick=False: {"id": i, "state": state, "quick": quick, "dst": str(i)}
    pick = lambda *js: (main.queue.jobs.__setitem__(slice(None), js), (main.worker._next_job() or {}).get("id"))[1]
    assert pick(job(1, "running"), job(2, "running"), job(3), job(4, quick=True)) is None  # no slot free
    assert pick(job(1, "running"), job(3), job(4, quick=True)) == 4  # the next one is its, wherever it is in line
    assert pick(job(1, "running", True), job(3)) == 3
    for stop in (lambda: main.queue.queue_state.update(paused=True), lambda: monkeypatch.setattr(main.worker, "_may_start", lambda: False)):
        stop()  # paused, then outside the encode hours
        assert pick(job(1), job(2, quick=True), job(3, quick=True)) == 2
        assert pick(job(1)) is None


def test_bulk_actions_leave_quick_converts_alone(tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch)
    with signed_in(main) as c:
        main.queue.queue_state.update(paused=True)
        with main.queue._jobs_cv:  # held quick converts, so no worker starts them
            main.queue.jobs[:] = [{"id": i, "state": s, "quick": q, "src": f"{'@quick/a' if q else 'Show'}/{i}.mkv", "dst": str(i),
                             "size_in": 1, "progress": 0} for i, (s, q) in enumerate(
                [("queued", False), ("held", True), ("failed", True), ("done", True), ("done", False), ("skipped", False)])]
        states = lambda: {j["id"]: j["state"] for j in main.queue.jobs}
        assert c.post("/api/jobs/hold", json={"on": False}).json() == {"changed": 0}
        assert c.post("/api/jobs/retry-failed").json() == {"retried": 0, "missing": 0}
        assert c.delete("/api/jobs?which=completed").json()["ok"] and states() == {0: "queued", 1: "held", 2: "failed", 3: "done"}
        assert c.delete("/api/jobs?which=all").json()["ok"] and states() == {1: "held", 2: "failed", 3: "done"}
        assert c.delete("/api/jobs/3").json()["ok"] and 3 not in states()  # one by one still works


def test_a_broken_ffmpeg_fails_a_quick_convert_instead_of_looping(phone, tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch)
    runs = []
    def broken(*a, **k):
        runs.append(1)
        raise ff.ToolBroken("ffmpeg can't start")
    monkeypatch.setattr(main.ff, "encode", broken)
    with signed_in(main) as c:
        c.post("/api/queue", json={"paused": True})
        path = c.put("/api/quick?name=a.mov", content=phone.read_bytes()).json()["path"]
        i = c.post("/api/quick/convert", json={"path": path, "goal": "play"}).json()["job"]
        j = poll(lambda: c.get(f"/api/jobs/{i}").json(), lambda j: j["state"] not in ("queued", "running"))
        time.sleep(0.5)
        assert j["state"] == "failed" and "can't start" in j["error"] and len(runs) == 1
