"""Starting the app, saved settings, clearing old previews: app/main.py."""
import json
import os
import re
import time

from fastapi.testclient import TestClient
from helpers import empty_app, fresh_main, media_folder, poll, signed_in


def test_api_prefs_merge(clip, tmp_path, monkeypatch):
    media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    with signed_in(main) as c:
        assert "prefs_merge" in c.get("/api/capabilities").json()["features"]
        c.put("/api/prefs", json={"deleteOriginal": "1", "compare": "slider"})
        c.put("/api/prefs", json={"deleteOriginal": ""})
        assert c.put("/api/prefs", json={"compare": "stacked"}).status_code == 200  # a page left open, unaware of the change
        assert main.prefs == json.loads(main.library.PREFS_FILE.read_text()) == {"deleteOriginal": "", "compare": "stacked"}


def test_cache_prune(tmp_path, monkeypatch):
    monkeypatch.setenv("CACHE_ROOT", str(tmp_path))
    main = fresh_main()
    now = time.time()
    def make(name, mb, age_h, crash_clip=False):
        d = tmp_path / name
        d.mkdir()
        (d / "x.png").write_bytes(b"0" * mb * 1024 * 1024)
        if crash_clip:  # a sample clip a crash left behind; deleting it must not make "mid" look fresh
            (d / "s_1.000.mkv").write_bytes(b"x")
            os.utime(d / "s_1.000.mkv", (now - 7200, now - 7200))
        os.utime(d, (now - age_h * 3600, now - age_h * 3600))
        return d
    stale = make("a" * 16, 1, 24 * 8)       # unused for over a week
    old = make("b" * 16, 3, 48)               # least recently used
    mid = make("c" * 16, 3, 24, crash_clip=True)
    theirs = make("Films", 3, 24 * 8, crash_clip=True)  # not ours: CACHE_DIR may be a folder with other things in it
    fresh = make("d" * 16, 3, 0.5)          # used within the hour: never evicted
    monkeypatch.setattr(main, "CACHE_MAX_BYTES", 5 * 1024 * 1024)
    main.prune_cache(now)
    assert not stale.exists() and not old.exists() and not mid.exists() and fresh.exists()
    assert len(list(theirs.iterdir())) == 2
    assert (tmp_path / "jobs.json").exists() is False  # files at the top level are left alone
    (tmp_path / "jobs.json").write_text("[]")
    main.prune_cache(now)
    assert (tmp_path / "jobs.json").exists()


def test_startup_cleanup_waits_for_the_saved_queue(tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch, LOGIN="off")
    old = main.library.QUICK_DIR / "0123456789abcdef"
    old.mkdir(parents=True)
    (theirs := old.with_name("holiday")).mkdir()  # not an upload's folder
    os.utime(theirs, (0, 0))
    os.utime(old, (0, 0))  # its cleanup saves the queue and the trash
    entry = {"job_id": 1, "src": "Show/a.mkv", "path": f"Show/{main.library.TRASH_DIR}/1-1/a.mkv", "until": time.time() + 9e5}
    main.library.TRASH_FILE.write_text(json.dumps([entry]))
    main.library.QUEUE_FILE.write_text(json.dumps({"paused": True}))
    load = main.queue._load_jobs
    monkeypatch.setattr(main.queue, "_load_jobs", lambda: (time.sleep(0.5), load()))  # a long queue takes a while to read
    with TestClient(main.app):
        poll(old.exists, lambda there: not there)
        assert theirs.exists()
        assert main.queue.trash == [entry] and main.queue.queue_state["paused"]


def test_pages_are_never_run_from_the_browser_cache(tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch, LOGIN="off")
    with TestClient(main.app) as c:
        assert c.get("/").status_code == 200
        for script in re.findall(r'<script src="([^"]+)"', c.get("/").text):  # every one the page asks for is there
            r = c.get(f"/{script.lstrip('/')}")
            assert (r.status_code, r.headers["cache-control"]) == (200, "no-cache"), script


def test_anime_model_is_turned_on_and_off_from_settings(tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch, LOGIN="off")
    d = main.library.detector
    monkeypatch.setattr(d, "_install", lambda: None)  # nothing is downloaded: the setup never ends
    with TestClient(main.app) as c:
        assert c.get("/api/anime-model").json()["state"] == "off"
        assert c.post("/api/anime-model", json={"on": True}).json()["state"] == "installing"
        assert c.post("/api/anime-model", json={"on": False}).status_code == 409  # not in the middle of the setup
        d.root.mkdir(parents=True)
        d.status["state"] = "on"
        assert c.post("/api/anime-model", json={"on": False}).json()["state"] == "off" and not d.root.exists()
