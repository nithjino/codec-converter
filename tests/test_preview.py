"""Browsing, stills and measuring from the page: app/preview.py."""
import os
import subprocess

import pytest
from helpers import (
    finished_jobs,
    fresh_main,
    media_folder,
    poll,
    signed_in,
)

from app import ffmpeg as ff


def test_browse_lists_only_the_libraries(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    s01 = root / "Show" / "S01"
    main = fresh_main()
    with signed_in(main) as c:
        caps = c.get("/api/capabilities").json()
        assert "libx264" in [e["name"] for e in caps["encoders"]]
        assert caps["libraries"] == ["Show", "Movies"]  # in LIBRARIES order; missing folders dropped
        assert c.get("/api/browse", params={"path": "OtherDrive"}).status_code == 403
        assert c.get("/api/browse", params={"path": "../"}).status_code == 403
        (s01 / "dead.mkv").symlink_to(tmp_path / "gone.mkv")  # a link to nothing is left out, not an error
        assert [f["name"] for f in c.get("/api/browse", params={"path": "Show/S01"}).json()["files"]] == ["ep1.mkv"]
        (s01 / "dead.mkv").unlink()
        assert c.get("/api/sizes", params={"path": "Show"}).json() == {"S01": (s01 / "ep1.mkv").stat().st_size}
        assert c.get("/api/sizes", params={"path": "../"}).status_code == 403
        # a Latin-1 name ("No Más" from an old Windows copy) is left out and named, instead of failing the request
        (root / "Movies" / os.fsdecode(b"No M\xe1s")).mkdir()
        (root / "Movies" / os.fsdecode(b"No M\xe1s.mkv")).write_bytes(b"x")
        assert c.get("/api/browse", params={"path": "Movies"}).json() == {"path": "Movies", "dirs": [], "files": []}
        assert c.get("/api/sizes", params={"path": "Movies"}).json() == {}
        r = c.post("/api/jobs", json={"paths": ["Movies"], "encoder": "libx264"}).json()
        assert r == {"added": [], "already_encoded": 0, "bad_names": ["Movies/No M\ufffds.mkv"]}


def test_open_a_video_and_see_a_still(clip, tmp_path, monkeypatch):
    media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    with signed_in(main) as c:
        p = c.get("/api/probe", params={"path": "Show/S01/ep1.mkv"}).json()
        assert len(p["times"]) == 3 and set(p["recommended"]) == {"speed", "quality"}
        r = c.get("/api/still/encoded", params={"path": "Show/S01/ep1.mkv", "t": p["times"][0],
                                                "encoder": "libx264", "quality": 30, "preset": "veryfast"})
        assert r.status_code == 200 and r.headers["content-type"] == "image/png"


EP1 = {"path": "Show/S01/ep1.mkv", "encoder": "libx264"}


def _measured(c, url, **params):
    return poll(lambda: c.get(url, params=params).json(), lambda r: r["result"] or r["error"])


def test_measuring_refuses_bad_settings(clip, tmp_path, monkeypatch):
    media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    with signed_in(main) as c:
        for bad, code in (({"encoder": "nope"}, 400), ({"target": 150}, 400), ({"rule": "nope"}, 422),
                          ({"rule": "average", "gap": 25}, 400)):
            assert c.get("/api/tune", params={**EP1, **bad}).status_code == code, bad


def test_api_tune(clip, tmp_path, monkeypatch):
    media_folder(clip, tmp_path, monkeypatch)
    monkeypatch.setattr(ff.quality, "TUNE_CLIPS", 1)
    main = fresh_main()
    with signed_in(main) as c:
        t = _measured(c, "/api/tune", **EP1)
        assert t["error"] is None and t["result"]["quality"] is not None
        assert 0 < t["estimate"]["total"] and t["estimate"]["source"] > 0 and t["passes"]
        assert t["estimate"]["audio"] > 0  # the untagged audio track was measured, not left out
        assert (t["target"], t["floor"]) == (ff.VMAF_TARGET, ff.VMAF_TARGET - 2)
        # one clip, so its score is the average and every rule picks the same quality, from the scores already measured
        wt = _measured(c, "/api/tune", **EP1, rule="worst")
        assert (wt["rule"], wt["floor"], wt["result"]["rule"]) == ("worst", ff.VMAF_TARGET, "worst")
        assert wt["result"]["quality"] == t["result"]["quality"]
        lt = _measured(c, "/api/tune", **EP1, target=80)
        assert lt["target"] == 80 and lt["result"]["quality"] > t["result"]["quality"]  # lower bar, smaller file


def test_api_score(clip, tmp_path, monkeypatch):
    media_folder(clip, tmp_path, monkeypatch)
    monkeypatch.setattr(ff.quality, "TUNE_CLIPS", 1)
    main = fresh_main()
    with signed_in(main) as c:
        s = {**EP1, "quality": 40, "preset": "veryfast"}
        sc = _measured(c, "/api/score", **s)
        assert sc["error"] is None and 0 < sc["result"]["vmaf"] < 95 and not sc["passes"]  # crf 40 looks worse
        assert sc["worst_at"] == pytest.approx(ff.probe(clip[1])["duration"] / 2, abs=0.01)  # one clip, in the middle
        lax = c.get("/api/score", params={**s, "target": 50, "rule": "average"}).json()  # cached: no new measuring
        assert (lax["floor"], lax["passes"]) == (None, lax["result"]["vmaf"] >= 50)
        gapped = c.get("/api/score", params={**s, "target": 50, "rule": "average", "gap": 4}).json()
        assert (gapped["gap"], gapped["floor"]) == (4, 46)
        assert c.get("/api/score", params={**s, "rule": "worst", "gap": 4}).json()["gap"] is None  # ignored there


def test_a_failed_measurement_is_reported_once(clip, tmp_path, monkeypatch):
    media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    calls = []
    def flaky(*_a, **_k):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("drive gone")
        return {"quality": 20, "vmaf": 96.0, "worst": 95.0, "bytes": [1000], "secs": [4.0]}
    monkeypatch.setattr(ff, "tune", flaky)
    with signed_in(main) as c:
        assert _measured(c, "/api/tune", **EP1)["error"] == "drive gone"
        assert _measured(c, "/api/tune", **EP1)["result"]["quality"] == 20  # the next request tries again


def test_api_crop(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    lb = root / "Movies" / "lb.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x544:rate=24", "-t", "12",
                    "-vf", "pad=1280:720:0:88", "-c:v", "libx264", "-crf", "18", str(lb)], check=True)
    main = fresh_main()
    with signed_in(main) as c:
        assert "crop" in c.get("/api/capabilities").json()["features"]
        assert c.get("/api/probe", params={"path": "Movies/lb.mkv"}).json()["crop"] is None  # off: not measured
        assert c.get("/api/probe", params={"path": "Movies/lb.mkv", "crop": True}).json()["crop"] == [1280, 544, 0, 88]
        video = {"path": "Movies/lb.mkv", "encoder": "libx264", "quality": 30, "preset": "veryfast", "crop": True}
        assert c.get("/api/still/encoded", params={**video, "t": 6.0}).status_code == 200
        assert c.get("/api/estimate", params=video).status_code == 200
        c.post("/api/jobs", json={"paths": ["Movies/lb.mkv"], "encoder": "libx264", "quality": 30,
                                  "preset": "veryfast", "crop": True})
        j = finished_jobs(c)[-1]
        assert j["state"] == "done" and j["settings"]["crop"] == [1280, 544, 0, 88], j
        o = ff.probe(root / j["dst"])
        assert (o["width"], o["height"]) == (1280, 544)
