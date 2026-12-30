"""When an original is deleted, trashed or kept, and the links to it: app/replacing.py."""
import functools
import io
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from helpers import (
    empty_app,
    fake_encode,
    ffmpeg,
    finished_jobs,
    fresh_main,
    media_folder,
    poll,
    signed_in,
)

from app import ffmpeg as ff


def _checking_job(root, cache, **extra):
    """A finished encode whose check a restart cut short, saved the way a killed container leaves it."""
    src, dst = root / "Show" / "S01" / "ep1.mkv", root / "Show" / "S01" / "ep1-encoded.mkv"
    settings = {"encoder": "libx264", "quality": 30, "preset": "veryfast", "max_height": 480,
                "audio": {"mode": "copy", "kbps": 128}}
    ff.encode(src, dst, settings, ff.probe(src), on_progress=lambda *a: None, set_proc=lambda p: None)
    cache.mkdir()
    job = {"id": 1, "src": "Show/S01/ep1.mkv", "dst": "Show/S01/ep1-encoded.mkv", "settings": settings,
           "state": "running", "phase": "verifying", "src_key": ff.file_key(src), "progress": 1.0, "error": None,
           "size_in": src.stat().st_size, "size_out": None, "estimate": None, "original_deleted": False,
           "delete_original": True, "delete_bad_output": True, **extra}
    (cache / "jobs.json").write_text(json.dumps([job]))
    (cache / "queue.json").write_text(json.dumps({"paused": True}))
    return src, dst


@pytest.fixture
def replacing(clip, tmp_path, monkeypatch):
    """run() encodes src to out, in another library, with Delete original on, and returns the finished job."""
    root = media_folder(clip, tmp_path, monkeypatch)
    (root / "Movies" / "Out").mkdir()
    main = fresh_main()
    with signed_in(main) as c:
        def run(**more):
            c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264", "quality": 30, "preset": "veryfast",
                                      "max_height": 480, "output": "Movies/Out", "delete_original": True, **more})
            return finished_jobs(c)[-1]
        yield SimpleNamespace(c=c, main=main, root=root, run=run, src=root / "Show" / "S01" / "ep1.mkv",
                              out=root / "Movies" / "Out" / "Show" / "S01" / "ep1-encoded.mkv")


def test_a_failed_check_keeps_the_original(replacing, monkeypatch):
    r, real = replacing, ff.probe
    with monkeypatch.context() as m:  # the output looks truncated
        m.setattr(ff, "probe", lambda p: {**real(p), "duration": 1.0} if p == r.out else real(p))
        j = r.run()
    assert j["state"] == "done" and "original kept" in j["error"] and not j["original_deleted"]
    assert r.src.exists()
    r.out.unlink()
    def broken(*_a):
        raise RuntimeError("the output doesn't decode cleanly")
    monkeypatch.setattr(ff, "verify", broken)  # right length but doesn't decode cleanly
    j = r.run()
    assert "original kept: the output doesn't decode cleanly" in j["error"] and not j["original_deleted"]
    assert r.src.exists() and r.out.exists()  # by default the encode stays too
    r.out.unlink()
    before = r.c.get("/api/totals").json()["before"]
    j = r.run(delete_original=False, delete_bad_output=True)  # asked to: the encode is deleted and the job fails, for Retry
    assert j["state"] == "failed" and j["error"].startswith("encoded file deleted:"), j
    assert not r.out.exists() and r.src.exists()
    assert r.c.get("/api/totals").json()["before"] == before  # a deleted encode saved nothing


def test_a_video_whose_dolby_vision_would_be_lost_is_skipped_unless_copied(replacing, monkeypatch):
    r, real = replacing, ff.probe
    monkeypatch.setattr(ff, "probe", lambda p: {**real(p), "dynamic_hdr": ["Dolby Vision"]})
    est = r.c.get("/api/estimate", params={"path": "Show/S01/ep1.mkv", "encoder": "copy"}).json()
    assert est["hdr_losses"] == []
    j = r.run()
    assert j["state"] == "skipped" and j["error"] == "an encode with these settings would lose its Dolby Vision", j
    assert r.src.exists() and not r.out.exists()
    j = r.run(encoder="copy", max_height=None)
    assert j["original_deleted"] and not r.src.exists(), j


def test_cancel_during_the_check_keeps_the_original(replacing, monkeypatch):
    r = replacing
    queue = r.main.queue
    monkeypatch.setattr(ff, "verify", lambda *a: queue.cancel_job(next(j["id"] for j in queue.jobs if j["state"] == "running")))
    r.run()
    poll(lambda: queue.procs, lambda p: not p)  # the worker is done with the job, not only marked cancelled
    j = r.c.get("/api/jobs").json()[-1]
    assert j["state"] == "cancelled" and not j["original_deleted"], j
    assert r.src.exists() and r.out.exists()


def test_hardlinks_follow_the_encode(replacing, tmp_path):
    r = replacing
    outside = tmp_path / "outside.mkv"  # a hardlink the media folder can't see: it would keep the data
    os.link(r.src, outside)
    j = r.run()
    assert j["state"] == "done" and "found 0 of its 1" in j["error"] and not j["original_deleted"], j
    assert r.src.exists()
    outside.unlink()
    r.out.unlink()
    lib = r.root / "Movies" / "lib"  # a sorted library holding another name for the original
    lib.mkdir()
    os.link(r.src, lib / "ep1.mp4")
    (lib / "ep1.mkv").write_bytes(b"other")  # the name the link would become is taken: keep everything
    j = r.run()
    assert "Movies/lib/ep1.mkv already exists" in j["error"] and not j["original_deleted"], j
    assert r.src.exists() and (lib / "ep1.mp4").stat().st_ino == r.src.stat().st_ino
    (lib / "ep1.mkv").unlink()
    r.out.unlink()
    j = r.run()  # the library name is pointed at the output, then the original goes
    assert j["state"] == "done" and j["original_deleted"] and j["error"] is None, j
    assert j["relinked"] == ["Movies/lib/ep1.mkv"]
    assert not r.src.exists() and not (lib / "ep1.mp4").exists()
    assert (lib / "ep1.mkv").stat().st_ino == r.out.stat().st_ino and r.out.stat().st_nlink == 2
    assert [p.name for p in lib.iterdir()] == ["ep1.mkv"]  # no .relink temp left behind


def test_hardlinks_stay_when_the_original_does(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    src = (root / "Show" / "S01" / "ep1.mkv").rename(root / "Show" / "S01" / "ep1.mp4")
    dst = src.with_name("ep1-encoded.mkv")
    shutil.copy(src, dst)
    links = [root / "Movies" / "a.mp4", root / "Movies" / "b.mkv"]  # one is renamed for the encode, one keeps its name
    for p in links:
        os.link(src, p)
    def job():
        return {"id": 1, "src": "Show/S01/ep1.mp4", "dst": main.library.rel(dst), "settings": {}, "error": None, "relinked": [],
                "original_deleted": False, "trash": True, "trashed_until": None}
    def kept(j, why):
        assert why in j["error"] and not j["original_deleted"] and j["relinked"] == [] and not main.queue.trash, j
        assert src.stat().st_nlink == 3 and all(p.samefile(src) for p in links) and not (root / "Movies" / "a.mkv").exists()
    (root / main.library.TRASH_DIR).write_bytes(b"")  # a file in the way: the trash folder can't be made
    j = job()
    main.replacing.delete_original(j, src, dst, ff.probe(src))
    kept(j, "couldn't move it to the trash")
    (root / main.library.TRASH_DIR).unlink()
    monkeypatch.setattr(main.replacing, "save_jobs", lambda **_k: False)  # a full disk: Restore couldn't find it after a restart
    j = job()
    main.replacing.delete_original(j, src, dst, ff.probe(src))
    kept(j, "couldn't be saved")


def test_linked_originals_can_be_skipped_or_wait(replacing, monkeypatch):
    r, queue = replacing, replacing.main.queue
    fake_encode(r.main, monkeypatch, 100)
    monkeypatch.setattr(ff, "probe", functools.cache(ff.probe))
    torrent = r.root / "Movies" / "torrent.mkv"
    os.link(r.src, torrent)
    j = r.run(linked="skip")
    assert j["state"] == "skipped" and "still be seeding" in j["error"] and not r.out.exists(), j
    j = r.run(linked="wait")  # returns once no job is queued or running
    assert j["state"] == "held" and j["waits_for_links"] and not r.out.exists() and torrent.samefile(r.src), j
    r.main.replacing.release_unlinked()
    assert queue.find_job(j["id"])["state"] == "held"  # still linked
    torrent.unlink()
    r.c.post("/api/queue", json={"paused": True})
    for on in (False, True):  # released, then held by hand: only the user releases it now
        r.c.post(f"/api/jobs/{j['id']}/hold", json={"on": on})
    r.main.replacing.release_unlinked()
    assert queue.find_job(j["id"])["state"] == "held"
    queue.find_job(j["id"])["waits_for_links"] = True
    r.main.replacing.release_unlinked()
    assert queue.find_job(j["id"])["state"] == "queued" and queue.find_job(j["id"])["error"] is None


def test_a_link_made_during_the_encode_keeps_the_original(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    src, dst = root / "Show" / "S01" / "ep1.mkv", root / "Show" / "S01" / "ep1-encoded.mkv"
    shutil.copy(src, dst)
    os.link(src, root / "Movies" / "torrent.mkv")
    job = {"error": None, "relinked": [], "original_deleted": False, "dst": main.library.rel(dst), "settings": {}, "linked": "skip"}
    main.replacing.delete_original(job, src, dst, ff.probe(src))
    assert "seeding" in job["error"] and src.exists() and (root / "Movies" / "torrent.mkv").samefile(src)


def test_an_encode_that_lost_hdr10_plus_never_replaces_its_original(clip, tmp_path, monkeypatch):
    """Such a video is skipped before its encode, but one finished before that rule can still be checked after a restart."""
    root = media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    src, dst = root / "Show" / "S01" / "ep1.mkv", root / "Show" / "S01" / "ep1-encoded.mkv"
    shutil.copy(src, dst)
    job = {"error": None, "relinked": [], "original_deleted": False, "dst": main.library.rel(dst), "settings": {"encoder": "libx265"}}
    main.replacing.delete_original(job, src, dst, {**ff.probe(src), "dynamic_hdr": ["HDR10+"]})
    assert "doesn't have its HDR10+" in job["error"] and src.exists() and not job["original_deleted"]


@pytest.mark.parametrize("name", ["a.mp4", "hard.mp4", "hard.mkv"])  # the original, its hardlink, that one's new name
def test_an_upgrade_that_arrives_while_replacing_survives(tmp_path, monkeypatch, name):
    monkeypatch.setattr(ff, "probe", lambda _p: {"duration": 20})
    monkeypatch.setattr(ff, "lost", lambda *a: [])
    main = empty_app(tmp_path, monkeypatch)
    show = main.library.MEDIA_ROOT / "Show"
    src, dst = show / "a.mp4", show / "a-encoded.mkv"
    src.write_bytes(b"original")
    dst.write_bytes(b"encode")
    os.link(src, show / "hard.mp4")
    plan = main.replacing._plan
    def upgraded(*a, **k):
        plan(*a, **k)
        (show / "new").write_bytes(b"upgrade")
        (show / "new").replace(show / name)
    monkeypatch.setattr(main.replacing, "_plan", upgraded)
    job = {"error": None, "relinked": [], "original_deleted": False, "dst": main.library.rel(dst), "settings": {},
           "src_key": ff.file_key(src)}
    main.replacing.delete_original(job, src, dst, {"duration": 20})
    assert (show / name).read_bytes() == b"upgrade" and "original kept" in job["error"] and not job["original_deleted"]
    assert b"original" in [p.read_bytes() for p in show.iterdir()]


def test_a_hardlink_without_a_video_extension_keeps_its_name(tmp_path, monkeypatch):
    monkeypatch.setattr(ff, "probe", lambda _p: {"duration": 20})
    monkeypatch.setattr(ff, "lost", lambda *a: [])
    main = empty_app(tmp_path, monkeypatch)
    show = main.library.MEDIA_ROOT / "Show"
    src, dst = show / "a.mp4", show / "a-encoded.mkv"
    src.write_bytes(b"original")
    dst.write_bytes(b"encode")
    for name in ("Show.S01E01.1080p", "b.mp4"):
        os.link(src, show / name)
    job = {"error": None, "relinked": [], "original_deleted": False, "dst": main.library.rel(dst), "settings": {},
           "src_key": ff.file_key(src)}
    main.replacing.delete_original(job, src, dst, {"duration": 20})
    assert sorted(p.name for p in show.iterdir()) == ["Show.S01E01.1080p", "a-encoded.mkv", "b.mkv"], job
    assert {p.read_bytes() for p in show.iterdir()} == {b"encode"}


def test_an_original_with_a_second_video_track_is_kept(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    src, dst = root / "Movies" / "two.mkv", root / "Movies" / "two-encoded.mkv"
    ffmpeg("-i", clip[1], "-map", "0:v", "-map", "0:v", "-c", "copy", src)
    shutil.copy(clip[1], dst)
    job = {"error": None, "relinked": [], "original_deleted": False, "dst": main.library.rel(dst), "settings": {}}
    main.replacing.delete_original(job, src, dst, ff.probe(src))
    assert "extra video tracks" in job["error"] and src.exists() and not job["original_deleted"]


def test_cancelling_a_job_a_crash_cut_short_keeps_its_original(tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch)
    show = main.library.MEDIA_ROOT / "Show"
    src, dst = show / "a.mkv", show / "a-encoded.mkv"
    src.write_bytes(b"original")
    dst.write_bytes(b"encode")
    job = {"id": 1, "src": "Show/a.mkv", "dst": "Show/a-encoded.mkv", "state": "queued", "error": None, "relinked": [],
           "src_key": ff.file_key(src), "moving": {"size": 6, "links": [], "hard": [], "kept": None}}
    main.queue.jobs[:] = [job]
    main.queue.cancel_job(1)  # before its drive was mounted
    main.replacing.finish_interrupted()
    assert job["state"] == "cancelled" and job["moving"] is None and src.exists()


def test_a_removal_that_cannot_be_flushed_still_counts(tmp_path, monkeypatch):
    monkeypatch.setattr(ff, "probe", lambda _p: {"duration": 20})
    monkeypatch.setattr(ff, "lost", lambda *a: [])
    main = empty_app(tmp_path, monkeypatch)
    show = main.library.MEDIA_ROOT / "Show"
    src, dst = show / "a.mkv", show / "a-encoded.mkv"
    src.write_bytes(b"original")
    dst.write_bytes(b"encode")
    def failing(_p):
        if not src.exists():
            raise OSError("I/O error")
    monkeypatch.setattr(ff, "sync", failing)
    job = {"id": 1, "src": "Show/a.mkv", "dst": "Show/a-encoded.mkv", "settings": {}, "error": None, "relinked": [],
           "original_deleted": False, "trash": True, "rename": True, "renamed": False, "trashed_until": None}
    main.replacing.delete_original(job, src, dst, {"duration": 20})
    assert job["original_deleted"] and job["renamed"] and src.read_bytes() == b"encode" and "kept" not in job["error"]


@pytest.mark.parametrize("rename", [False, True])
def test_restore_brings_hardlinks_back(clip, tmp_path, monkeypatch, rename):
    root = media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    s01, movies = root / "Show" / "S01", root / "Movies"
    src = (s01 / "ep1.mkv").rename(s01 / "ep1.mp4")  # another ending than the encode's, so the links are renamed too
    dst = s01 / "ep1-encoded.mkv"
    shutil.copy(src, dst)
    data = src.stat().st_ino
    for n in ("a.mp4", "b.mp4"):
        os.link(src, movies / n)
    job = {"id": 1, "src": "Show/S01/ep1.mp4", "dst": main.library.rel(dst), "settings": {}, "state": "done", "error": None,
           "relinked": [], "original_deleted": False, "trash": True, "rename": rename, "renamed": False, "trashed_until": None}
    main.queue.jobs[:] = [job]
    main.replacing.delete_original(job, src, dst, ff.probe(src))
    assert job["error"] is None and sorted(job["relinked"]) == ["Movies/a.mkv", "Movies/b.mkv"]
    (movies / "b.mkv").unlink()
    (movies / "b.mkv").write_bytes(b"something else")  # replaced since: not ours to touch
    main.replacing.restore_original(1)
    assert src.stat().st_ino == data and (movies / "a.mp4").stat().st_ino == data and not (movies / "a.mkv").exists()
    assert (movies / "b.mkv").read_bytes() == b"something else" and not (movies / "b.mp4").exists()
    assert dst.exists() and job["relinked"] == ["Movies/b.mkv"]


def test_symlinks_follow_the_encode(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    src, dst = root / "Show" / "S01" / "ep1.mkv", root / "Show" / "S01" / "ep1-encoded.mkv"
    shutil.copy(src, dst)
    movies = root / "Movies"
    (movies / "abs.mp4").symlink_to(src)
    (movies / "rel.mp4").symlink_to(os.path.relpath(src, movies))
    (movies / "chain.mp4").symlink_to(movies / "abs.mp4")
    (tmp_path / "outside.mkv").write_bytes(b"x")
    (movies / "out.mkv").symlink_to(tmp_path / "outside.mkv")
    # a queued folder's links become the files they point to; one outside the libraries is left out
    assert main.library.videos_under(movies) == [src]
    job = {"error": None, "relinked": [], "original_deleted": False, "dst": main.library.rel(dst), "settings": {}}
    main.replacing.delete_original(job, src, dst, ff.probe(src))
    assert job["original_deleted"] and job["error"] is None and not src.exists()
    for name in ("abs", "rel", "chain"):
        assert not (movies / f"{name}.mp4").is_symlink()
        assert (movies / f"{name}.mkv").resolve() == dst, name
    assert os.path.isabs(os.readlink(movies / "abs.mkv")) and not os.path.isabs(os.readlink(movies / "rel.mkv"))
    # a job queued under a link's own name keeps it: deleting the link would free nothing
    job = {"error": None, "relinked": [], "original_deleted": False, "dst": main.library.rel(dst), "settings": {}}
    main.replacing.delete_original(job, movies / "abs.mkv", dst, ff.probe(dst))
    assert not job["original_deleted"] and "symlink" in job["error"] and (movies / "abs.mkv").is_symlink()


def test_symlinks_survive_a_new_extension(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    monkeypatch.setenv("MOUNTS_DIR", "/host/media")  # where the media folder is outside the container
    main = fresh_main()
    s01, other = root / "Show" / "S01", root / "OtherDrive"  # the second isn't a library
    src, dst = (s01 / "ep1.mkv").rename(s01 / "ep1.mp4"), s01 / "ep1-encoded.mkv"
    shutil.copy(src, dst)
    assert main.replacing._symlinks_to({src}) == []  # an earlier search doesn't hide links made after it
    links = {other / "rel": "../Show/S01/ep1", root / "Movies" / "host": "/host/media/Show/S01/ep1",
             root / "Movies" / "chain": "/host/media/Movies/host"}
    for link, to in links.items():
        link.with_suffix(".mp4").symlink_to(f"{to}.mp4")
    (other / "latest").symlink_to(src)  # no video ending: it keeps its name
    job = {"id": 1, "src": "Show/S01/ep1.mp4", "dst": main.library.rel(dst), "settings": {}, "state": "done", "error": None,
           "relinked": [], "original_deleted": False, "trash": True, "rename": True, "renamed": False, "trashed_until": None}
    main.queue.jobs[:] = [job]

    def leads_to(ext):
        assert (other / "latest").resolve() == s01 / f"ep1{ext}"
        for link in links:
            assert main.replacing._leads_to(link.with_suffix(ext)) == s01 / f"ep1{ext}", link
            assert not link.with_suffix({".mkv": ".mp4", ".mp4": ".mkv"}[ext]).is_symlink()
        assert os.readlink(root / "Movies" / f"host{ext}") == f"/host/media/Show/S01/ep1{ext}"

    main.replacing.delete_original(job, src, dst, ff.probe(src))
    assert job["renamed"] and job["error"] is None and len(job["relinked"]) == 4, job
    leads_to(".mkv")
    main.replacing.restore_original(1)
    assert job["error"] is None and job["relinked"] == [] and dst.exists(), job
    leads_to(".mp4")


def test_a_kept_name_needs_no_symlink_search(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    src, dst = root / "Show" / "S01" / "ep1.mkv", root / "Show" / "S01" / "ep1-encoded.mkv"
    shutil.copy(src, dst)
    (root / "Movies" / "link.mkv").symlink_to(src)
    monkeypatch.setattr(main.replacing, "walk", lambda _d: pytest.fail("searched"))
    job = {"error": None, "relinked": [], "original_deleted": False, "rename": True, "renamed": False,
           "dst": main.library.rel(dst), "settings": {}}
    main.replacing.delete_original(job, src, dst, ff.probe(src))
    assert job["renamed"] and job["error"] is None and (root / "Movies" / "link.mkv").resolve() == src


def test_replace_in_place_and_trash(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    src = root / "Show" / "S01" / "ep1.mkv"
    encoded = root / "Show" / "S01" / "ep1-encoded.mkv"
    main = fresh_main()
    job = {"paths": ["Show"], "encoder": "libx264", "quality": 30, "preset": "veryfast", "max_height": 480}

    def run(**kw):
        assert c.post("/api/jobs", json={**job, **kw}).status_code == 200
        return finished_jobs(c)[-1]

    with signed_in(main) as c:
        assert {"rename", "trash"} <= set(c.get("/api/capabilities").json()["features"])
        for bad in ({"trash": True}, {"rename": True, "output": "Movies"}, {"rename": True, "fit_mb": 5}):
            assert c.post("/api/jobs", json={**job, **bad}).status_code == 400, bad
        original = src.read_bytes()
        j = run(delete_original=True, rename=True, trash=True)
        assert j["state"] == "done" and j["renamed"] and j["dst"] == "Show/S01/ep1.mkv" and j["error"] is None, j
        assert ff.probe(src)["tagged"] and not encoded.exists()  # the encode holds the original's name
        trashed = root / main.queue.trash[0]["path"]
        assert trashed.read_bytes() == original and trashed.is_relative_to(root / main.library.TRASH_DIR)
        assert j["trashed_until"] > time.time() + 6 * 86400  # TRASH_DAYS defaults to 7
        assert c.delete(f"/api/jobs/{j['id']}").status_code == 409  # only this job can restore it: it stays
        for which in ("completed", "done", "all"):
            c.delete(f"/api/jobs?which={which}")
            assert j["id"] in [x["id"] for x in c.get("/api/jobs").json()], which
        assert run()["error"] == "already encoded by codec-converter"  # queued again: it's ours, so skipped

        assert c.post(f"/api/jobs/{j['id']}/restore").status_code == 200
        assert src.read_bytes() == original and ff.probe(encoded)["tagged"]  # encode back under its -encoded name
        assert not main.queue.trash and not any((root / main.library.TRASH_DIR).iterdir())  # no empty folders left behind
        j = next(x for x in c.get("/api/jobs").json() if x["id"] == j["id"])
        assert not j["original_deleted"] and j["trashed_until"] is None and j["dst"] == "Show/S01/ep1-encoded.mkv"
        assert c.post(f"/api/jobs/{j['id']}/restore").status_code == 409

        encoded.unlink()
        j = run(delete_original=True, rename=True)  # no trash: deleted at once, as before
        assert j["original_deleted"] and j["renamed"] and j["trashed_until"] is None and not main.queue.trash, j
        assert ff.probe(src)["tagged"] and not any((root / main.library.TRASH_DIR).iterdir())

        mp4 = root / "Movies" / "m.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(clip[1]), "-c", "copy", str(mp4)], check=True)
        (root / "Movies" / "m.mkv").write_bytes(b"other")  # the name the encode would take is taken
        j = run(paths=["Movies/m.mp4"], delete_original=True, rename=True, trash=True)
        assert j["original_deleted"] and not j["renamed"] and j["dst"] == "Movies/m-encoded.mkv", j
        assert j["error"] == "kept the -encoded name: Movies/m.mkv already exists"
        assert (root / "Movies" / "m.mkv").read_bytes() == b"other" and not mp4.exists()
        main.replacing.purge_trash(time.time() + 6 * 86400)  # not due yet
        assert len(main.queue.trash) == 1
        main.replacing.purge_trash(time.time() + 8 * 86400)
        assert not main.queue.trash and not any((root / main.library.TRASH_DIR).iterdir())
        assert next(x for x in c.get("/api/jobs").json() if x["id"] == j["id"])["trashed_until"] is None


def test_a_kept_original_gives_its_name_to_the_encode(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    show, main = root / "Show" / "S01", fresh_main()
    src, encoded, kept = show / "ep1.mkv", show / "ep1-encoded.mkv", show / "ep1-original.mkv"
    original = src.read_bytes()

    def run(path, **kw):
        c.post("/api/jobs", json={"paths": [path], "encoder": "libx264", "quality": 30, "preset": "veryfast",
                                  "max_height": 480, "rename": True, **kw})
        return finished_jobs(c)[-1]

    with signed_in(main) as c:
        kept.write_bytes(b"other")  # the original's new name is taken: nothing moves
        j = run("Show")
        assert j["error"] == "kept the -encoded name: Show/S01/ep1-original.mkv already exists" and not j["renamed"], j
        assert src.read_bytes() == original and encoded.exists() and kept.read_bytes() == b"other"
        kept.unlink()
        encoded.unlink()

        j = run("Show")
        assert j["renamed"] and not j["original_deleted"] and j["dst"] == "Show/S01/ep1.mkv" and j["error"] is None, j
        assert kept.read_bytes() == original and ff.probe(src)["tagged"] and not encoded.exists()
        assert main.library.videos_under(root / "Show") == [src]  # the original isn't encoded again

        mp4, link = root / "Movies" / "m.mp4", root / "Movies" / "link.mp4"
        ffmpeg("-i", clip[1], "-c", "copy", mp4)
        link.symlink_to("m.mp4")
        (root / "Movies" / "m.mkv").write_bytes(b"other")  # the encode's new name is taken: the original gets its own back
        j = run("Movies/m.mp4")
        assert j["error"] == "kept the -encoded name: Movies/m.mkv already exists" and not j["renamed"], j
        assert mp4.exists() and not (root / "Movies" / "m-original.mp4").exists() and link.resolve() == mp4
        (root / "Movies" / "m.mkv").unlink()
        (root / "Movies" / "m-encoded.mkv").unlink()
        j = run("Movies/m.mp4")
        assert j["dst"] == "Movies/m.mkv" and (root / "Movies" / "m-original.mp4").exists() and not mp4.exists(), j
        assert (root / "Movies" / "link.mkv").resolve() == root / "Movies" / "m.mkv"  # the link plays the encode


def test_trash_is_recorded_before_the_move(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIA_ROOT", str(tmp_path / "m"))
    monkeypatch.setenv("CACHE_ROOT", str(tmp_path / "cache"))
    main = fresh_main()
    src = main.library.MEDIA_ROOT / "Movies" / "a.mkv"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"x")
    job = {"id": 1, "src": "Movies/a.mkv", "trashed_until": None}
    (main.library.MEDIA_ROOT / main.library.TRASH_DIR).write_bytes(b"")  # a file in the way: the move fails and nothing is recorded
    with pytest.raises(RuntimeError, match="couldn't move it"):
        main.replacing._to_trash(job, src)
    assert src.exists() and not main.queue.trash and job["trashed_until"] is None
    (main.library.MEDIA_ROOT / main.library.TRASH_DIR).unlink()
    def killed_after_the_move(_p):
        if not src.exists():
            raise KeyboardInterrupt
    monkeypatch.setattr(ff, "sync", killed_after_the_move)
    with pytest.raises(KeyboardInterrupt):
        main.replacing._to_trash(job, src)
    saved = json.loads(main.library.TRASH_FILE.read_text())
    assert not src.exists() and (main.library.MEDIA_ROOT / saved[0]["path"]).read_bytes() == b"x"
    # an older entry of the same job, whose move never happened, runs out: Restore stays
    main.queue.jobs[:] = [job]
    main.queue.trash.append({**main.queue.trash[0], "path": f"{main.library.TRASH_DIR}/0-1/Movies/a.mkv", "until": 1})
    main.replacing.purge_trash()
    assert len(main.queue.trash) == 1 and job["trashed_until"]


def test_an_original_the_drive_cannot_read_to_its_end_is_kept(clip, tmp_path, monkeypatch):
    """ffmpeg takes a read error for the end of the file, and calls that a success."""
    root = media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    src, dst = root / "Show" / "S01" / "ep1.mkv", root / "Show" / "S01" / "ep1-encoded.mkv"
    shutil.copy(src, dst)
    info, real = ff.probe(src), Path.open
    class Failing(io.BytesIO):
        def read(self, *_a):
            raise OSError(5, "Input/output error")
    monkeypatch.setattr(Path, "open", lambda p, *a, **k: Failing() if p == src else real(p, *a, **k))
    job = {"error": None, "relinked": [], "original_deleted": False, "dst": main.library.rel(dst), "settings": {}}
    main.replacing.delete_original(job, src, dst, info)
    assert src.exists() and not job["original_deleted"] and "Input/output error" in job["error"]


@pytest.mark.parametrize("how", ["delete", "trash", "keep"])
@pytest.mark.parametrize("ext", [".mp4", ".mkv"])
def test_a_crash_while_replacing_is_settled_at_startup(tmp_path, monkeypatch, how, ext):
    """Killed before each change to the files in turn: after a restart the job ends as if nothing had happened."""
    monkeypatch.setattr(ff, "probe", lambda _p: {"duration": 20})
    monkeypatch.setattr(ff, "lost", lambda *a: [])
    names, step = ("rename", "replace", "unlink", "link", "symlink"), 0
    real = {n: getattr(os, n) for n in names}
    while True:
        step += 1
        m = tmp_path / str(step)
        main = empty_app(m, monkeypatch)
        show = main.library.MEDIA_ROOT / "Show"
        src, dst, final = show / f"a{ext}", show / "a-encoded.mkv", show / "a.mkv"
        src.write_bytes(b"original")
        dst.write_bytes(b"encode")
        os.link(src, show / f"hard{ext}")
        (show / f"link{ext}").symlink_to(src.name)
        (show / f"tohard{ext}").symlink_to(f"hard{ext}")
        job = {"id": 1, "src": main.library.rel(src), "dst": main.library.rel(dst), "settings": {}, "state": "running",
               "phase": "replacing", "progress": 1.0, "error": None, "size_in": 8, "size_out": 6, "relinked": [],
               "original_deleted": False, "delete_original": how != "keep", "trash": how == "trash", "rename": True,
               "renamed": False, "trashed_until": None, "src_key": ff.file_key(src), "moving": None}
        main.queue.jobs[:] = [job]
        main.queue.save_jobs()

        def replace(main, job, src=src, dst=dst):
            if how == "keep":
                main.replacing.set_aside(job, src, dst)
            else:
                main.replacing.delete_original(job, src, dst, {"duration": 20})

        left = [step]
        def dies(name, left=left):
            def f(*a, **k):
                left[0] -= 1
                if left[0] == 0:
                    raise KeyboardInterrupt
                return real[name](*a, **k)
            return f
        for n in names:
            monkeypatch.setattr(os, n, dies(n))
        crashed = False
        try:
            replace(main, job)
        except KeyboardInterrupt:
            crashed = True
        for n in names:
            monkeypatch.setattr(os, n, real[n])
        if not crashed:
            assert step > 5
            return
        main = fresh_main()
        main.queue.load_queue()
        main.replacing.finish_interrupted()
        job = main.queue.jobs[0]
        if job["state"] == "queued":  # the original was still there: the worker checks the encode and replaces it again
            assert job["check_only"] and src.read_bytes() == b"original" and dst.read_bytes() == b"encode", (step, job)
            replace(main, job)
        assert job["error"] is None and job["renamed"] and final.read_bytes() == b"encode" and not dst.exists(), (step, job)
        assert (show / "link.mkv").read_bytes() == b"encode", step
        for name in ("hard", "tohard"):  # a kept original keeps its hardlinks
            assert (show / f"{name}{ext if how == 'keep' else '.mkv'}").read_bytes() == (
                b"original" if how == "keep" else b"encode"), (step, name)
        assert not list(show.glob(".*.relink")), step
        if how == "keep":
            assert (show / f"a-original{ext}").read_bytes() == b"original"
        elif how == "trash":
            assert (main.library.MEDIA_ROOT / main.replacing.trash_entry(job)["path"]).read_bytes() == b"original"


def test_bigger_encode_never_replaces_the_original(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    src, dst = root / "Show" / "S01" / "ep1.mkv", root / "Show" / "S01" / "ep1-encoded.mkv"
    fake_encode(main, monkeypatch, src.stat().st_size + 1)
    with signed_in(main) as c:
        job = {"paths": ["Show/S01/ep1.mkv"], "encoder": "libx264", "quality": 30, "delete_original": True}
        c.post("/api/jobs", json=job)  # deleted by default
        js = finished_jobs(c)
        assert js[-1]["state"] == "skipped" and "bigger" in js[-1]["error"] and not js[-1]["original_deleted"], js[-1]
        assert src.exists() and not dst.exists()
        assert c.get("/api/totals").json()["before"] == 0  # nothing saved, nothing counted
        c.post("/api/jobs", json={**job, "delete_bigger": False})  # kept, and so is the original
        js = finished_jobs(c)
        assert js[-1]["state"] == "done" and "original kept" in js[-1]["error"] and not js[-1]["original_deleted"]
        assert src.exists() and dst.exists()


def test_original_changed_during_encode_is_kept(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    src = root / "Show" / "S01" / "ep1.mkv"
    fake_encode(main, monkeypatch, 100, then=lambda p: p.open("ab").write(b"new"))  # an upgrade, a tagger
    with signed_in(main) as c:
        c.post("/api/jobs", json={"paths": ["Show/S01/ep1.mkv"], "encoder": "libx264", "quality": 30,
                                  "delete_original": True})
        js = finished_jobs(c)
        assert "changed while it was being encoded" in js[-1]["error"] and not js[-1]["original_deleted"], js[-1]
        assert src.exists()
        assert c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264", "tonemap": True}).status_code == (
            200 if ff.options.TONEMAP else 400)


def test_a_source_replaced_while_queued_is_judged_by_its_new_size(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    src = root / "Show" / "S01" / "ep1.mkv"
    small = tmp_path / "small.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(src), "-t", "1", "-c", "copy", str(small)], check=True)
    new = small.stat().st_size
    assert new + 1 < src.stat().st_size
    fake_encode(main, monkeypatch, new + 1)  # smaller than the file that was queued, bigger than the one there now
    with signed_in(main) as c:
        c.post("/api/queue", json={"paused": True})
        c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264", "quality": 30, "delete_original": True})
        shutil.copy(small, src)
        c.post("/api/queue", json={"paused": False})
        j = finished_jobs(c)[0]
    assert (j["state"], j["size_in"], j["original_deleted"]) == ("skipped", new, False) and src.stat().st_size == new, j


def test_a_source_replaced_before_a_resumed_check_is_kept(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    src, dst = _checking_job(root, tmp_path / "cache")
    main = fresh_main()
    with signed_in(main) as c:
        os.utime(src, (1, 1))  # same pictures, so the check passes, but another file
        c.post("/api/queue", json={"paused": False})
        j = finished_jobs(c)[0]
        assert j["state"] == "done" and "changed while it was being encoded" in j["error"]
        assert src.exists() and dst.exists() and not j["original_deleted"]


def test_a_check_cut_short_runs_again_without_encoding_again(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    src, dst = _checking_job(root, tmp_path / "cache", phase="replacing")  # restarted even later: checked again too
    def no_encode(*_a, **_k):
        raise AssertionError("encoded again")
    monkeypatch.setattr(ff, "encode", no_encode)
    main = fresh_main()
    real = ff.check_output
    def broken(*_a):
        raise ff.ToolBroken("ffmpeg can't start: symbol lookup error")
    monkeypatch.setattr(ff, "check_output", broken)
    replacing, go = threading.Event(), threading.Event()
    links = main.replacing._symlinks_to
    monkeypatch.setattr(main.replacing, "_symlinks_to", lambda t: (replacing.set(), go.wait(30), links(t))[2])
    with signed_in(main) as c:
        c.post("/api/queue", json={"paused": False})
        q = poll(lambda: c.get("/api/queue").json(), lambda q: q["paused"] and q["reason"])
        assert "symbol lookup error" in q["reason"]
        assert c.get("/api/jobs").json()[0]["state"] == "queued" and dst.exists() and src.exists()
        monkeypatch.setattr(ff, "check_output", real)
        c.post("/api/queue", json={"paused": False})
        assert replacing.wait(60)
        assert c.delete("/api/jobs/1").status_code == 409  # the original is about to go
        assert c.post("/api/jobs/1/pause", json={"on": True}).status_code == 409
        go.set()
        j = finished_jobs(c)[0]
        assert (j["state"], j["error"], j["original_deleted"]) == ("done", None, True)
        assert j["size_out"] == dst.stat().st_size


def test_an_avi_longer_than_its_header_says_is_checked_and_replaced(clip, tmp_path, monkeypatch):
    root = media_folder(clip, tmp_path, monkeypatch)
    src = root / "Movies" / "short.avi"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25", "-t", 24, "-c:v", "mpeg4", "-q:v", 2, src)
    data = bytearray(src.read_bytes())
    for at in (data.index(b"avih") + 24, data.index(b"strh") + 40):  # the frame counts: 10 s of the 24
        data[at:at + 4] = (250).to_bytes(4, "little")
    src.write_bytes(data)
    assert ff.probe(src)["duration"] == 10
    main = fresh_main()
    with signed_in(main) as c:
        # its encode has a keyframe at 20 s, past the header's end, which is checked as after a seek
        c.post("/api/jobs", json={"paths": ["Movies/short.avi"], "encoder": "libx264", "quality": 30,
                                  "delete_original": True, "delete_bad_output": True})
        j = finished_jobs(c)[0]
        assert (j["state"], j["error"], j["original_deleted"]) == ("done", None, True)
        assert ff.probe(root / j["dst"])["duration"] == 24


def test_mp4_never_replaces_an_original_it_cannot_hold(clip, tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch)
    show = tmp_path / "m" / "Show"
    srt = tmp_path / "s.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nhi\n")
    ffmpeg("-i", str(clip[1]), "-i", str(srt), "-map", "0", "-map", "1", "-c", "copy", "-c:s", "ass", str(show / "ass.mkv"))
    shutil.copy(clip[1], show / "plain.mkv")
    req = {"paths": ["Show"], "encoder": "libx264", "quality": 40, "preset": "ultrafast", "container": "mp4", "audio": "aac",
           "delete_original": True, "rename": True}
    with signed_in(main) as c:
        assert c.post("/api/jobs", json={**req, "paths": ["Show/plain.mkv"], "end": 2}).status_code == 400  # a part
        assert c.post("/api/jobs", json={**req, "fit_mb": 5}).status_code == 400
        c.post("/api/jobs", json=req)
        js = finished_jobs(c)
    by = {j["src"]: j for j in js}
    assert by["Show/plain.mkv"]["original_deleted"] and (show / "plain.mp4").exists(), by["Show/plain.mkv"]["error"]
    assert "subtitle styling" in by["Show/ass.mkv"]["error"] and (show / "ass.mkv").exists()
