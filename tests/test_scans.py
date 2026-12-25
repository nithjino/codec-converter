"""The savings finder: app/scans.py."""
import json
import shutil
import threading

from helpers import (
    fresh_main,
    media_folder,
    poll,
    signed_in,
)

from app import ffmpeg as ff


def test_api_scan(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    (root / "Show" / "S01" / "bad.mkv").write_bytes(b"not a video")
    shutil.copy(clip[1], root / "Show" / "S01" / "ep2.mkv")
    shutil.copy(clip[1], root / "Show" / "loose.mkv")  # directly in the scanned folder: a group of its own
    shutil.copy(clip[1], root / "Show" / "done.mkv")
    shutil.copy(clip[1], root / "Show" / "done-encoded.mkv")  # already encoded: left out
    main = fresh_main()
    monkeypatch.setattr(main.worker, "_worker", lambda: None)
    with signed_in(main) as c:
        assert c.post("/api/scans", json={"path": "Show/S01/ep1.mkv"}).status_code == 400
        assert c.post("/api/scans", json={"path": "OtherDrive"}).status_code == 403
        sid = c.post("/api/scans", json={"path": "Show"}).json()["id"]
        s = poll(lambda: c.get(f"/api/scans/{sid}").json(), lambda s: s["state"] in ("done", "failed"))
        assert s["state"] == "done" and s["step"] == s["of"] == 4, s
        res = s["result"]
        assert res["unreadable"] == 1 and res["total"] == 3
        f = next(x for x in res["files"] if x["path"] == "Show/S01/ep1.mkv")
        assert (f["codec"], f["width"], f["height"]) == ("h264", 1280, 720) and f["saving"] >= 0
        groups = {g["name"]: g for g in res["groups"]}
        assert groups.keys() == {"S01", "loose.mkv"}
        assert (groups["S01"]["path"], groups["S01"]["count"]) == ("Show/S01", 2)
        assert (groups["S01"]["size"], groups["S01"]["saving"]) == (2 * f["size"], 2 * f["saving"])
        assert groups["loose.mkv"]["path"] == "Show/loose.mkv"
        listed = c.get("/api/scans").json()
        assert [x["id"] for x in listed] == [sid] and "result" not in listed[0] and listed[0]["total"] == 3

        # scans wait their turn; a second request for a waiting or running folder returns the same scan
        gate = threading.Event()
        real = ff.quick_info
        monkeypatch.setattr(ff, "quick_info", lambda p: (gate.wait(10), real(p))[1])
        shutil.copy(clip[1], root / "Movies" / "m.mkv")  # not checked before, so its scan waits on the gate
        a = c.post("/api/scans", json={"path": "Movies"}).json()["id"]
        b = c.post("/api/scans", json={"path": "Show/S01"}).json()["id"]
        assert c.post("/api/scans", json={"path": "Show/S01"}).json()["id"] == b
        poll(lambda: c.get(f"/api/scans/{a}").json(), lambda s: s["state"] == "running")
        assert c.get(f"/api/scans/{b}").json()["state"] == "queued"
        assert c.delete(f"/api/scans/{a}").status_code == 200  # stops the running scan and removes it
        gate.set()
        assert c.get(f"/api/scans/{a}").status_code == 404
        poll(lambda: c.get(f"/api/scans/{b}").json(), lambda s: s["state"] == "done")

        # bulk clear: done, queued, or all but the running scan
        gate.clear()
        shutil.copy(clip[1], root / "Movies" / "m2.mkv")
        run = c.post("/api/scans", json={"path": "Movies"}).json()["id"]
        poll(lambda: c.get(f"/api/scans/{run}").json(), lambda s: s["state"] == "running")
        wait = c.post("/api/scans", json={"path": "Show"}).json()["id"]  # replaces the finished Show scan
        states = lambda: {x["id"]: x["state"] for x in c.get("/api/scans").json()}
        assert states() == {b: "done", run: "running", wait: "queued"}
        assert c.delete("/api/scans", params={"which": "nope"}).status_code == 400
        c.delete("/api/scans", params={"which": "done"})
        assert states() == {run: "running", wait: "queued"}
        c.delete("/api/scans", params={"which": "queued"})
        assert states() == {run: "running"}
        again = c.post("/api/scans", json={"path": "Show"}).json()["id"]
        assert states() == {run: "running", again: "queued"}
        c.delete("/api/scans", params={"which": "all"})
        assert states() == {run: "running"}
        gate.set()


def test_scans_survive_restart(clip, tmp_path, monkeypatch):
    media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    monkeypatch.setattr(main.worker, "_worker", lambda: None)
    with signed_in(main) as c:
        sid = c.post("/api/scans", json={"path": "Show"}).json()["id"]
        before = poll(lambda: c.get(f"/api/scans/{sid}").json(), lambda s: s["state"] == "done")["result"]
    # pretend the restart cut a rerun short: it runs again, and from the cache, without probing anything
    saved = json.loads(main.library.SCANS_FILE.read_text())
    saved["scans"][0]["state"] = "running"
    main.library.SCANS_FILE.write_text(json.dumps(saved))
    main = fresh_main()
    monkeypatch.setattr(main.worker, "_worker", lambda: None)
    def probe(p):
        raise AssertionError(f"probed {p} again")  # fails the scan, with this as its error
    monkeypatch.setattr(ff, "quick_info", probe)
    with signed_in(main) as c:
        after = poll(lambda: c.get(f"/api/scans/{sid}").json(), lambda s: s["state"] in ("done", "failed"))
        assert after["state"] == "done" and after["result"] == before, after
        assert c.post("/api/scans", json={"path": "Show/S01"}).json()["id"] == sid + 1  # ids carry on
