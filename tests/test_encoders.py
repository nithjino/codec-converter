"""Running ffmpeg, and the GPU encoders this machine has: app/ffmpeg/encoders.py."""
import re
import subprocess

import pytest
from helpers import png_size

from app import ffmpeg as ff


def test_run_names_crashes_and_cant_start():
    r = ff.encoders.run(["sh", "-c", "kill -SEGV $$"])
    assert r.stderr == ff.shorten(r.stderr, 300) == "sh crashed: Segmentation fault"
    r = ff.encoders.run(["sh", "-c", "yes noise | head -500 >&2; echo cause >&2; kill -SEGV $$"])
    short = ff.shorten(r.stderr, 20)  # the plain words come first and are never cut off, only ffmpeg's output is
    assert short.startswith("sh crashed: Segmentation fault\nDetails:\n") and short.endswith("noise\ncause")
    assert ff.shorten("only output", 6) == "output"
    with pytest.raises(ff.ToolBroken, match="can't start"):
        ff.encoders.run(["sh", "-c", "echo 'ffprobe: symbol lookup error: libx.so: undefined symbol' >&2; exit 127"])
    assert ff.encoders.run(["sh", "-c", "echo 'symbol lookup error' >&2"]).stderr  # exit 0: just text, not a broken tool


def test_gpu_decode_args(monkeypatch):
    assert "-hwaccel_output_format" in ff.encoders.hw_input_args("hevc_vaapi")  # on by default; frames stay on the GPU
    assert ff.encoders.hw_input_args("hevc_nvenc") == ff.encoders.hw_input_args("hevc_qsv") == ff.encoders.hw_input_args("libx265") == ["-hwaccel", "auto"]
    assert "-hwaccel" not in ff.encoders.hw_input_args("hevc_vaapi", decode=False)  # encoder detection: lavfi input
    monkeypatch.setattr(ff.options, "GPU_DECODE", False)
    assert ff.encoders.hw_input_args("hevc_vaapi") == ["-init_hw_device", f"vaapi=va:{ff.encoders.VAAPI_DEVICE}", "-filter_hw_device", "va"]
    assert ff.encoders.hw_input_args("hevc_nvenc") == ff.encoders.hw_input_args("libx265") == []


def test_vaapi_if_present(clip, tmp_path):
    _root, path = clip
    if "hevc_vaapi" not in ff.detect_encoders():
        pytest.skip("no VAAPI HEVC on this machine")
    info = {**ff.probe(path), "ten_bit": True}  # exercise the p010 path on the GPU
    small = {"encoder": "hevc_vaapi", "quality": 24, "max_height": 480}
    png, nbytes, _ = ff.sample(path, info, 10.0, small, tmp_path)
    assert nbytes > 0 and png_size(png) == (1280, 720)
    ff.encode(path, tmp_path / "gpu.mkv", small, info, lambda f: None, lambda p: None)
    assert (ff.probe(tmp_path / "gpu.mkv")["height"], ff.probe(tmp_path / "gpu.mkv")["ten_bit"]) == (480, True)
    if "av1_vaapi" in ff.detect_encoders():  # the quality setting must actually change the output
        sizes = [ff.sample_size(path, info, 10.0, {"encoder": "av1_vaapi", "quality": q}, tmp_path)[0] for q in (60, 200)]
        assert sizes[0] > 2 * sizes[1]


def test_gpu_decode_matches_cpu_decode(clip, tmp_path, monkeypatch):
    """Per working GPU encoder (VAAPI, NVENC, QSV, VideoToolbox) and a CPU one: a GPU-decoded encode is cropped right
    (scale_vaapi drops the crop unless given the size) and matches a CPU-decoded one, and a 10-bit H.264 source most
    GPUs can't decode falls back to the CPU in the same command."""
    _root, path = clip
    hi10 = tmp_path / "hi10.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(path), "-t", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p10le",
                    str(hi10)], check=True)
    encs = [n for n in ff.detect_encoders() if ff.ENCODERS[n]["kind"] != "cpu" and ff.ENCODERS[n]["codec"] != "AV1"]
    for enc in [*encs, "libx264"]:
        s = {"encoder": enc, "quality": ff.ENCODERS[enc]["qdef"], "crop": [1280, 544, 0, 88]}
        for src in (path, hi10):
            out = {}
            for gpu in (True, False):
                monkeypatch.setattr(ff.options, "GPU_DECODE", gpu)
                out[gpu] = tmp_path / f"{enc}_{src.stem}_{gpu}.mkv"
                ff.stills._atomic_ffmpeg(out[gpu], ff.stills._clip_cmd(src, ff.probe(src), 0.0, 2.0, s, out[gpu]), "encode")
                assert (ff.probe(out[gpu])["width"], ff.probe(out[gpu])["height"]) == (1280, 544), (enc, src, gpu)
            r = ff.encoders.run(["ffmpeg", "-hide_banner", "-i", str(out[True]), "-i", str(out[False]), "-lavfi", "[0][1]psnr",
                        "-f", "null", "-"])
            m = re.search(r"average:([\d.]+|inf)", r.stderr)
            assert m and float(m[1]) > 45, (enc, src, r.stderr[-300:])
