"""Watched folders, and the Sonarr and Radarr webhook: app/watch.py."""
import os
import shutil
import subprocess
import time

from fastapi.testclient import TestClient
from helpers import empty_app, fresh_main, media_folder, poll, signed_in

from app import ffmpeg as ff


def test_watch_queues_only_new_files(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    s01 = root / "Show" / "S01"
    main = fresh_main()
    job = {"paths": ["Show"], "encoder": "libx264", "quality": 30, "preset": "veryfast", "max_height": 480}
    old = time.time() - 3600

    def arrive(name, *extra, settled=True):
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(clip[1]), "-c", "copy", *extra, str(s01 / name)], check=True)
        if settled:
            os.utime(s01 / name, (old, old))

    with signed_in(main) as c:
        c.post("/api/queue", json={"paused": True})  # jobs only wait, so the test just counts them
        assert c.post("/api/watches", json={**job, "paths": ["Show/S01/ep1.mkv"]}).status_code == 400
        assert c.post("/api/watches", json={**job, "encoder": "nope"}).status_code == 400
        assert not c.get("/api/watches").json()
        arrive("half.mkv", settled=False)  # still downloading when the folder is watched
        os.utime(s01 / "ep1.mkv", (old, old))
        (s01 / os.fsdecode(b"M\xe1s.mkv")).write_bytes(b"x")
        r = c.post("/api/watches", json=job).json()  # queues what's there now, in the background
        assert r["added"] == [] and r["watch"]["path"] == "Show" and "seen" not in r["watch"] and r["bad_names"] == ["Show/S01/M\ufffds.mkv"]
        poll(lambda: main.queue.jobs, bool)
        assert [j["src"] for j in main.queue.jobs] == ["Show/S01/ep1.mkv"]
        (s01 / "half.mkv").unlink()
        assert c.post("/api/watches", json=job).status_code == 409
        main.watch._watch_pass()
        assert len(main.queue.jobs) == 1
        arrive("ep2.mkv", settled=False)  # just arrived: may still be copying
        main.watch._watch_pass()
        assert len(main.queue.jobs) == 1
        os.utime(s01 / "ep2.mkv", (old, old))
        main.watch._watch_pass()
        assert [j["src"] for j in main.queue.jobs] == ["Show/S01/ep1.mkv", "Show/S01/ep2.mkv"]
        main.watch._watch_pass()  # seen: not queued twice
        arrive("ep3.mkv", "-metadata", f"{ff.probing.TAG}=libx264 q30")  # our own encode under an original's name
        main.watch._watch_pass()
        assert len(main.queue.jobs) == 2
        w = c.get("/api/watches").json()[0]
        assert w["added"] == 2 and w["error"] is None and w["last_check"], w

    main = fresh_main()  # a restart keeps the watch and what it has seen
    with signed_in(main) as c:
        main.watch._watch_pass()
        assert len(main.queue.jobs) == 2
        main.library.available.remove("libx264")
        arrive("ep4.mkv")
        main.watch._watch_pass()
        w = c.get("/api/watches").json()[0]
        assert "not available" in w["error"] and len(main.queue.jobs) == 2, w
        main.library.available.append("libx264")
        main.watch._watch_pass()  # not marked seen while it failed: queued once the encoder is back
        assert main.queue.jobs[-1]["src"] == "Show/S01/ep4.mkv" and c.get("/api/watches").json()[0]["error"] is None
        assert c.delete(f"/api/watches/{w['id']}").json() == {"ok": True}
        assert not c.get("/api/watches").json() and c.delete(f"/api/watches/{w['id']}").status_code == 404


def test_sonarr_hook_queues_a_finished_import_at_once(clip, tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch)
    assert main.watch._names_in({"series": {"path": "/tv/Show"}, "episodeFile": {"relativePath": "S01/ep.mkv", "path": "C:\\tv\\ep.mkv"},
                           "episodeFiles": [{"path": "/tv/b.mkv"}]}) == {"Show", "ep.mkv", "b.mkv"}
    with signed_in(main) as c:
        c.post("/api/queue", json={"paused": True})
        c.post("/api/watches", json={"paths": ["Show"], "encoder": "libx264", "quality": 30})
        shutil.copy(clip[1], tmp_path / "m" / "Show" / "new.mkv")  # just written, so a normal pass waits for it to settle
        main.watch._watch_pass()
        assert c.get("/api/jobs").json() == []
        assert c.post("/api/hooks/new-files", content=b"{").status_code == 400
        c.post("/api/hooks/new-files", json={"eventType": "Test", "episodeFile": {"path": "/tv/new.mkv"}})
        r = c.post("/api/hooks/new-files", json={"eventType": "Download", "episodeFile": {"path": "/tv/new.mkv"}})
        assert r.json() == {"watched_folders": 1}
        js = poll(lambda: c.get("/api/jobs").json(), bool)
        assert [j["src"] for j in js] == ["Show/new.mkv"]


def test_sonarr_calls_share_the_waiting_pass(tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch, LOGIN="off")
    passes = []
    monkeypatch.setattr(main.watch, "_check_watches", lambda _now, ready: passes.append(ready))
    with TestClient(main.app) as c:
        with main.watch._watch_lock:  # a pass is running
            for i in range(24):
                c.post("/api/hooks/new-files", json={"eventType": "Download", "episodeFile": {"path": f"/tv/{i}.mkv"}})
        poll(lambda: passes, bool)
        assert passes == [{f"{i}.mkv" for i in range(24)}]
        c.post("/api/hooks/new-files", content=b"")  # the next call starts a pass of its own
        assert poll(lambda: passes[1:], bool) == [set()]


def test_watch_only_and_stopping_a_watch(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    with signed_in(main) as c:
        c.post("/api/queue", json={"paused": True})
        job = {"paths": ["Show"], "encoder": "libx264", "quality": 30, "watch_only": True}
        assert "watch_only" in c.get("/api/capabilities").json()["features"]
        assert c.post("/api/watches", json={**job, "encoder": "nope"}).status_code == 400
        r = c.post("/api/watches", json=job).json()
        w = r["watch"]
        assert r["added"] == [] and not main.queue.jobs and w["paused"] is False  # ep1, there now, is left alone
        assert "watch_only" not in w["request"]
        assert c.post(f"/api/watches/{w['id']}", json={"paused": True}).json()["paused"] is True
        ep2 = root / "Show" / "S01" / "ep2.mkv"
        shutil.copy(clip[1], ep2)
        old = time.time() - 3600
        os.utime(ep2, (old, old))
        main.watch._watch_pass()
        assert not main.queue.jobs and c.get("/api/watches").json()[0]["last_check"] is None  # stopped: not even checked
        assert c.post(f"/api/watches/{w['id']}", json={"paused": False}).json()["paused"] is False
        main.watch._watch_pass()  # started again: what arrived meanwhile is queued, and only that
        assert [j["src"] for j in main.queue.jobs] == ["Show/S01/ep2.mkv"]
        assert c.post("/api/watches/999", json={"paused": True}).status_code == 404
        assert c.delete(f"/api/watches/{w['id']}").json() == {"ok": True} and not c.get("/api/watches").json()


def test_watch_rules_pick_what_is_queued(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    s01 = root / "Show" / "S01"
    (s01 / "ep1.mkv").unlink()
    day = 86400
    codecs = {"h264": "h264", "mpeg2": "mpeg2video", "hevc": "hevc", "young": "h264", "small": "h264"}
    monkeypatch.setattr(ff, "quick_info", lambda f: {"codec": codecs[f.stem], "tagged": False, "remuxed": False})
    for name in codecs:
        with open(s01 / f"{name}.mkv", "wb") as f:
            f.truncate(1_000_000 if name == "small" else 3_000_000)  # sparse; each its own time, for its own file key
        t = time.time() - (2 if name == "young" else 40 + len(name)) * day
        os.utime(s01 / f"{name}.mkv", (t, t))
    main = fresh_main()
    names = lambda: sorted(os.path.basename(j["src"])[:-4] for j in main.queue.jobs)
    job = {"paths": ["Show"], "encoder": "libx264", "quality": 30}
    with signed_in(main) as c:
        c.post("/api/queue", json={"paused": True})
        for bad in ({"codec": "vp6"}, {"min_gb": -1}, {"min_days": "nan"}):
            assert c.post("/api/watches", json={**job, "rules": bad}).status_code == 422
        r = c.post("/api/watches", json={**job, "rules": {"codec": "h264", "min_gb": 0.002, "min_days": 30}}).json()
        assert r["added"] == [] and r["watch"]["rules"]["codec"] == "h264" and "rules" not in r["watch"]["request"]
        poll(names, lambda n: n == ["h264"])  # picked in the background: the rest are too new, too small or another codec
        main.watch._watch_pass()
        assert names() == ["h264"]
        url = f"/api/watches/{r['watch']['id']}"
        assert c.post(url, json={"rules": {"codec": "older", "min_gb": 0.002, "min_days": 30}}).json()["paused"] is False
        poll(names, lambda n: n == ["h264", "mpeg2"])
        assert c.post(url, json={"paused": True}).json()["rules"]["codec"] == "older"  # stopping it keeps the rules
        c.post(url, json={"paused": False})
        t = time.time() - 31 * day
        os.utime(s01 / "young.mkv", (t, t))  # time passes
        main.watch._watch_pass()
        assert names() == ["h264", "mpeg2", "young"]
        c.post(url, json={"rules": {}})
        poll(names, lambda n: n == sorted(codecs))
