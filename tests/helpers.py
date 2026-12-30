"""What several test files use. The videos they share, clip and phone, are in conftest.py."""
import importlib
import re
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

import app
from app import ffmpeg as ff

HDR_INFO = {
    "duration": 100.0, "size": 10**9, "video_index": 0, "ten_bit": True, "hdr": True,
    "width": 3840, "height": 2160,
    "color": {"color_primaries": "bt2020", "color_transfer": "smpte2084", "color_space": "bt2020nc"},
    "audio": [{"index": 1, "bitrate": 640_000}, {"index": 2, "bitrate": 128_000}],
    "subs": [{"index": 3, "codec": "subrip"}, {"index": 4, "codec": "mov_text"}],
}

MULTI = {**HDR_INFO,
         "audio": [{"index": 1, "bitrate": 640_000, "lang": "eng"}, {"index": 2, "bitrate": 448_000, "lang": "ger"},
                   {"index": 3, "bitrate": 128_000, "lang": None}],
         "subs": [{"index": 4, "codec": "subrip", "lang": "eng"}, {"index": 5, "codec": "mov_text", "lang": "ger"},
                  {"index": 6, "codec": "subrip", "lang": "ger", "forced": True}, {"index": 7, "codec": "subrip"}]}


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *map(str, args)], check=True)


def png_size(p):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "csv=p=0", str(p)],
                       capture_output=True, text=True, check=True)
    return tuple(int(x) for x in r.stdout.strip().split(","))


def poll(get, done):
    """Call get() until done(result) and return that result; fail after ~60 s."""
    for _ in range(120):
        r = get()
        if done(r):
            return r
        time.sleep(0.5)
    pytest.fail("timed out waiting")


# ---------- starting the app ----------

def fresh_main():
    """app.main as after a restart: every file loaded again but ffmpeg and detect, which the tests patch."""
    for name in [n for n in sys.modules if re.fullmatch(r"app\.(?!ffmpeg|detect)\w+", n)]:
        del sys.modules[name]
        delattr(app, name.removeprefix("app."))
    return importlib.import_module("app.main")


def media_folder(clip, tmp_path, monkeypatch):
    """Fresh copy of the clip per test (encodes land next to it), plus a drive that isn't a library."""
    root = tmp_path / "Mounts"
    (root / "Show" / "S01").mkdir(parents=True)
    (root / "Movies").mkdir()
    (root / "OtherDrive").mkdir()
    shutil.copy(clip[1], root / "Show" / "S01" / "ep1.mkv")
    monkeypatch.setenv("MEDIA_ROOT", str(root))
    monkeypatch.setenv("LIBRARIES", "Show,Movies,Missing")
    monkeypatch.setenv("CACHE_ROOT", str(tmp_path / "cache"))
    monkeypatch.setenv("APP_USER", "admin")
    monkeypatch.setenv("APP_PASSWORD", "test")
    return root


def empty_app(tmp_path, monkeypatch, **env):
    """app.main with one empty library folder, Show, and any other setting changed by name."""
    for k, v in {"MEDIA_ROOT": tmp_path / "m", "LIBRARIES": "", "CACHE_ROOT": tmp_path / "cache", "APP_USER": "admin",
                 "APP_PASSWORD": "test", **env}.items():
        monkeypatch.setenv(k, str(v))
    (tmp_path / "m" / "Show").mkdir(parents=True, exist_ok=True)
    return fresh_main()


def login(c, user="admin", password="test"):
    return c.post("/login", data={"username": user, "password": password}, follow_redirects=False)


@contextmanager
def signed_in(main):
    """The running app, as a signed-in page sees it."""
    with TestClient(main.app) as c:
        login(c)
        yield c


def finished_jobs(c):
    """Every job, once none is waiting or running."""
    return poll(lambda: c.get("/api/jobs").json(), lambda js: all(j["state"] not in ("queued", "running") for j in js))


def fake_encode(main, monkeypatch, size, then=None):
    """Every encode writes size bytes and passes its checks; then(src) runs right after it."""
    def encode(src, dst, *a, **k):
        dst.write_bytes(b"x" * size)
        if then:
            then(src)
        return size
    monkeypatch.setattr(ff, "encode", encode)
    monkeypatch.setattr(ff, "check_output", lambda *a: [])
    monkeypatch.setattr(ff, "verify", lambda *a: None)
    monkeypatch.setattr(ff, "lost", lambda *a: [])
    monkeypatch.setattr(ff, "quick_info", lambda _p: {"duration": 20})  # the fake encode isn't a video
    monkeypatch.setattr(main.worker, "_check_size", lambda *a: None)
