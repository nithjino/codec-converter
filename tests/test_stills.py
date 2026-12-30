"""Stills, clips and samples for the previews, and black bars: app/ffmpeg/stills.py."""
import subprocess

import pytest
from helpers import png_size

from app import ffmpeg as ff


def test_grow_keeps_the_picture():
    assert ff.stills._grow(140, 940, 1080, 16) == (140, 800)
    assert ff.stills._grow(141, 939, 1080, 16) == (140, 800)  # outward to a multiple of 16, even start
    assert ff.stills._grow(3, 1077, 1080, 16) == (0, 1080)  # can't grow past the frame


def test_detect_crop(clip, tmp_path):
    lb = tmp_path / "lb.mkv"  # 1280x544 picture letterboxed in 1280x720
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x544:rate=24", "-t", "12",
                    "-vf", "pad=1280:720:0:88", "-c:v", "libx264", "-crf", "18", str(lb)], check=True)
    info = ff.probe(lb)
    box = [1280, 544, 0, 88]
    assert ff.detect_crop(lb, info, tmp_path / "c") == box and info["crop"] == box
    assert ff.detect_crop(lb, ff.probe(lb), tmp_path / "c") == box  # cached
    (tmp_path / "c" / "crop.json").write_text("")  # cut off by a power cut: measured again, not a JSON error
    assert ff.detect_crop(lb, ff.probe(lb), tmp_path / "c") == box
    assert ff.detect_crop(clip[1], ff.probe(clip[1]), tmp_path / "full") is None

    s = {"encoder": "libx264", "quality": 23, "preset": "veryfast", "crop": box}
    assert ff.video_args(s, info)[ff.video_args(s, info).index("-vf") + 1] == "crop=1280:544:0:88"
    assert ff.out_size(s, info) == (1280, 544)
    assert ff.out_size({**s, "max_height": 480}, info) == (854, 362)  # shrunk like the full 720p frame would be
    assert ff.settings_key(s) != ff.settings_key({**s, "crop": None}) == ff.settings_key({**s, "crop": False})
    with pytest.raises(ValueError):
        ff.video_args({**s, "crop": True}, info)  # on, but never measured

    r = ff.score(lb, info, s, tmp_path / "c")
    assert r["vmaf"] > 90, r  # the reference is cropped the same way, or the scores would collapse
    png, _, _ = ff.sample(lb, info, 6.0, s, tmp_path / "c")
    assert png_size(png) == (1280, 720)  # put back in the full frame, so it lines up with the original still
    out = tmp_path / "out.mkv"
    ff.encode(lb, out, s, info, lambda f: None, lambda p: None)
    o = ff.probe(out)
    assert (o["width"], o["height"]) == (1280, 544) and o["tagged"]


def test_detect_and_preview_and_estimate(clip, tmp_path):
    _root, path = clip
    found = ff.detect_encoders()
    assert "libx264" in found
    info = ff.probe(path)
    assert info["duration"] == pytest.approx(20, abs=0.2) and len(info["audio"]) == 1
    assert 0 < info["video_bitrate"] <= info["bitrate"] and info["fps"] == 24  # no BPS tags: falls back to overall
    assert ff.find_seek(path, info, 10.0) == (10.0, 0.0)
    s = {"encoder": "libx264", "quality": 28, "preset": "veryfast"}
    orig = ff.original_still(path, info, 10.0, tmp_path)
    png, nbytes, secs = ff.sample(path, info, 10.0, s, tmp_path)
    assert orig.stat().st_size > 1000 and png.stat().st_size > 1000 and nbytes > 0 and secs == 4.0
    samples = [ff.sample_size(path, info, t, s, tmp_path) for t in ff.screenshot_times(info["duration"])]
    d = tmp_path / ff.settings_key(s)
    assert not list(d.glob("*.mkv"))  # sample clips are deleted once measured
    # 3 estimate samples + the viewed still at t=10; a PNG only for the viewed one
    assert len(list(d.glob("*.size"))) == 4 and len(list(d.glob("*.png"))) == 1
    assert info["audio_bytes"] is None
    ff.quality.measure_audio(path, info, tmp_path)  # the clip's AAC track has no bitrate tag: count its bytes
    assert info["audio_bytes"] == pytest.approx(128_000 / 8 * 20, rel=0.1)
    est = ff.estimate(samples, info, {"mode": "copy"})
    out = tmp_path / "full.mkv"
    size = ff.encode(path, out, {**s, "audio": {"mode": "copy"}}, info, lambda f: None, lambda p: None)
    assert est["total"] == pytest.approx(size, rel=0.25)
    assert len(ff.probe(out)["audio"]) == 1
    # downscaled: sample is 480p, but the preview PNG is scaled back to source size for side-by-side zoom
    small = {**s, "max_height": 480}
    png, small_bytes, _ = ff.sample(path, info, 10.0, small, tmp_path)
    assert png_size(png) == (1280, 720) and small_bytes < nbytes
    ff.encode(path, tmp_path / "small.mkv", small, info, lambda f: None, lambda p: None)
    assert ff.probe(tmp_path / "small.mkv")["width"] == 854


def test_motion_clips_match_frame_for_frame(phone, tmp_path):
    info = ff.probe(phone)
    a = ff.motion(phone, info, 3.0, None, tmp_path)
    b = ff.motion(phone, info, 3.0, {"encoder": "libx264", "quality": 40, "preset": "ultrafast", "max_height": 240}, tmp_path)
    pa, pb = ff.probe(a), ff.probe(b)
    assert (pa["width"], pa["height"]) == (pb["width"], pb["height"]) == (360, 640)  # scaled back up, so they line up
    assert len(ff.encoding._packets(a, "v:0")[0]) == len(ff.encoding._packets(b, "v:0")[0]) == 120
    assert not list(tmp_path.rglob("*.mkv"))


def test_clip_encodes_retry_on_cpu_decode(tmp_path, monkeypatch):
    tries, info = [], {"video_index": 0, "start": 0.0, "duration": 4.0}
    def clip_cmd(*_a, gpu_decode=True):
        return [gpu_decode]
    def run_it(_out, args, _what):
        tries.append(args[0])
        if args[0]:
            raise RuntimeError("the GPU can't decode this")
    monkeypatch.setattr(ff.stills, "_clip_cmd", clip_cmd)
    monkeypatch.setattr(ff.stills, "_atomic_ffmpeg", run_it)
    monkeypatch.setattr(ff.options, "GPU_DECODE", True)
    ff.stills.encode_clip("in.mp4", info, 0, 4, {}, tmp_path / "c.mkv", "sample encode")
    assert tries == [True, False]
    monkeypatch.setattr(ff.options, "GPU_DECODE", False)
    with pytest.raises(RuntimeError):
        ff.stills.encode_clip("in.mp4", info, 0, 4, {}, tmp_path / "c.mkv", "sample encode")


def test_a_video_that_stops_early_is_named(clip, tmp_path):
    _root, path = clip
    short = tmp_path / "short.mkv"  # 6 s of video under 20 s of sound, with one keyframe
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-t", "6", "-i", str(path), "-i", str(path), "-map", "0:v", "-map", "1:a",
                    "-c:v", "libx264", "-preset", "ultrafast", "-g", "999", "-c:a", "copy", str(short)], check=True)
    s = {"encoder": "libx264", "quality": 30}
    with pytest.raises(RuntimeError, match=r"the video stops at 0:05 but the file runs 0:20"):
        ff.stills.encode_clip(short, ff.probe(short), 12.0, 4.0, s, tmp_path / "c.mkv", "sample encode")
    ff.stills.encode_clip(short, ff.probe(short), 5.0, 0.5, s, tmp_path / "c.mkv", "sample encode")  # long after its one keyframe
    still = tmp_path / "still.mkv"  # a picture at 0 s and the next at 15 s: it hasn't stopped at 5 s
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(path), "-vf", "select=eq(n\\,0)+gte(t\\,15)", "-fps_mode", "passthrough",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "copy", str(still)], check=True)
    ff.stills.check_video_goes_on(still, ff.probe(still), 5.0, 4.0)
    with pytest.raises(RuntimeError, match="Not one frame came out"):  # ffmpeg alone calls the empty clip a success
        ff.stills.encode_clip(still, ff.probe(still), 5.0, 4.0, s, tmp_path / "empty.mkv", "sample encode")
    assert not (tmp_path / "empty.mkv").exists()


def test_motion_clips_keep_hdr_for_a_browser_that_plays_it(tmp_path, monkeypatch):
    src = tmp_path / "hlg.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", ("testsrc2=size=320x180:rate=24,format=yuv420p10le,"
                    "setparams=color_primaries=bt2020:color_trc=arib-std-b67:colorspace=bt2020nc"), "-t", "4",
                    "-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=error", str(src)], check=True)
    info, s = ff.probe(src), {"encoder": "libx265", "quality": 30, "preset": "ultrafast", "max_height": None}
    monkeypatch.setattr(ff.options, "HDR_CLIPS", True)
    a, b = (ff.motion(src, info, 2.0, x, tmp_path / "c", hdr=True) for x in (None, s))
    for clip in (a, b):
        p = ff.probe(clip)
        assert clip.suffix == ".webm" and p["hdr"] and p["ten_bit"] and p["color"]["color_transfer"] == "arib-std-b67"
        assert len(ff.encoding._packets(clip, "v:0")[0]) == 96
    sdr = ff.motion(src, info, 2.0, None, tmp_path / "c")  # another browser asks for the same moment: its own file
    assert sdr.suffix == ".mp4" and not ff.probe(sdr)["hdr"]
    monkeypatch.setattr(ff.options, "HDR_CLIPS", False)
    assert ff.motion(src, info, 2.0, None, tmp_path / "c", hdr=True) == sdr
