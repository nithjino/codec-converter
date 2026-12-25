"""The optional animation detector: app/detect.py."""
import os
import subprocess
from typing import ClassVar

import pytest
from helpers import finished_jobs, fresh_main, media_folder, poll, signed_in

from app import ffmpeg as ff


def test_anime_model_setup_checks_the_download(tmp_path, monkeypatch):
    import hashlib
    import io

    from app import detect
    pip_calls = []

    def fake_pip(args, **_kw):
        pip_calls.append(args)
        os.makedirs(args[args.index("--target") + 1])
        return subprocess.CompletedProcess(args, 0, "", "")

    class Download(io.BytesIO):
        headers: ClassVar = {"Content-Length": "5"}
        def __enter__(self): return self
        def __exit__(self, *_): self.close()

    monkeypatch.setattr(detect.subprocess, "run", fake_pip)
    monkeypatch.setattr(detect.urllib.request, "urlopen", lambda *_a, **_k: Download(b"model"))
    d = detect.Detector(tmp_path / "anime-model")
    assert d.status["state"] == "off" and not d.ready()
    d.turn_on()
    s = poll(lambda: dict(d.status), lambda s: s["state"] != "installing")
    assert s["state"] == "failed" and "doesn't match" in s["error"] and not d.model.exists()  # wrong hash: not kept
    monkeypatch.setattr(detect, "MODEL_SHA256", hashlib.sha256(b"model").hexdigest())
    d.turn_on()
    assert poll(lambda: dict(d.status), lambda s: s["state"] != "installing")["state"] == "on" and d.ready()
    assert len(pip_calls) == 1  # the packages were already in place: only the model was fetched again
    d.turn_off()
    assert not (tmp_path / "anime-model").exists() and d.status["state"] == "off"


def test_anime_model_scores_frames(clip, tmp_path, monkeypatch):
    np = pytest.importorskip("numpy")  # only installed with the model; the test venv may not have it
    from app import detect
    _root, path = clip
    d = detect.Detector(tmp_path / "m")
    seen = []

    class Session:
        def run(self, _out, feeds):
            seen.append(feeds["pixel_values"].shape)
            return [np.tile(np.array(detect.LABELS["anime"], dtype=np.float32), (len(feeds["pixel_values"]), 1))]

    monkeypatch.setattr(d, "_load", lambda: Session())
    info = ff.probe(path)
    assert (d.score(path, info, tmp_path / "c") or 0) > 0.9
    assert seen == [(3, 3, 224, 224)]  # 20 s clip: 3 frames, each 224x224 RGB
    assert (d.score(path, info, tmp_path / "c") or 0) > 0.9 and len(seen) == 1  # cached per file


def test_api_auto_content_asks_the_local_model(clip, tmp_path, monkeypatch):
    media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()

    class Model:
        def ready(self): return True
        def score(self, *_a): return 0.9

    with signed_in(main) as c:
        assert "anime_model" in c.get("/api/capabilities").json()["features"]
        assert c.get("/api/anime-model").json()["state"] == "off"
        assert c.get("/api/probe", params={"path": "Show/S01/ep1.mkv"}).json()["anime"] is False  # off: as before
        for file in (main.library, main.queue):
            monkeypatch.setattr(file, "detector", Model())
        assert c.get("/api/probe", params={"path": "Show/S01/ep1.mkv"}).json()["anime"] is True
        c.post("/api/queue", json={"paused": True})
        c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264", "quality": 30, "preset": "veryfast"})
        assert c.get("/api/jobs").json()[-1]["settings"]["anime"] is None  # decided when the job runs
        c.post("/api/queue", json={"paused": False})
        j = finished_jobs(c)[-1]
        assert j["settings"]["anime"] is True, j
    (main.library.ANIME_MODEL_DIR / "py314").mkdir(parents=True)
    os.utime(main.library.ANIME_MODEL_DIR, (0, 0))  # untouched for decades: any other cache folder would go
    main.prune_cache()
    assert main.library.ANIME_MODEL_DIR.exists()


def test_anime_model_imports_from_its_own_folder(clip, tmp_path, monkeypatch):
    """numpy and onnxruntime live only in the model's folder: score() must put it on the path before importing either."""
    import sys

    from app import detect
    _root, path = clip
    d = detect.Detector(tmp_path / "m")
    (d.lib / "numpy").mkdir(parents=True)
    (d.lib / "numpy" / "__init__.py").write_text("raise RuntimeError('numpy from the model folder')")
    (d.lib / "onnxruntime.py").write_text("class SessionOptions: pass\nclass InferenceSession:\n    def __init__(self, *a, **k): pass\n")
    d.model.write_bytes(b"")
    monkeypatch.setattr(sys, "path", list(sys.path))  # undone after the test, with the modules below
    for m in ("numpy", "onnxruntime"):
        monkeypatch.delitem(sys.modules, m, raising=False)
    with pytest.raises(RuntimeError, match="numpy from the model folder"):
        d.score(path, ff.probe(path), tmp_path / "c")
