"""VMAF, the quality search and the size estimate: app/ffmpeg/quality.py."""
import subprocess

import pytest
from helpers import HDR_INFO, MULTI, ffmpeg

from app import ffmpeg as ff

FAKE_INFO = {"duration": 100, "width": 640, "height": 480, "hdr": False, "audio_bytes": 0, "audio": [], "video_index": 0, "start": 0.0}


def _fake_scores(monkeypatch, score):
    """Make ff.score cheap: score(quality, clip number) instead of an encode and VMAF. Returns the clips it scored."""
    done = []
    monkeypatch.setattr(ff.stills, "_clip_cmd", lambda _src, _info, start, _secs, settings, _out: [settings["quality"], start])
    monkeypatch.setattr(ff.stills, "_atomic_ffmpeg", lambda out, args, _what: (done.append(args), out.write_bytes(b"x")))
    monkeypatch.setattr(ff.stills, "check_video_goes_on", lambda *_a: None)  # it would run ffprobe on "src" each time
    monkeypatch.setattr(ff.quality, "vmaf", lambda *_a: score(done[-1][0], int(done[-1][1] // 20)))
    return done


def test_vmaf_target_check():
    assert ff.check_target("90") == 90.0
    for bad in ("120", "49", "nan"):
        with pytest.raises(ValueError):
            ff.check_target(bad)
    assert ff.passes({"vmaf": 95.2, "worst": 93.1}, 95) and not ff.passes({"vmaf": 95.2, "worst": 92.9}, 95)
    assert ff.passes({"vmaf": 90.1, "worst": 88.0}, 90)
    # average only: a low clip doesn't fail it; every clip: the lowest clip must reach the target itself
    assert ff.passes({"vmaf": 95.2, "worst": 80.0}, 95, "average") and not ff.passes({"vmaf": 94.9, "worst": 94.9}, 95, "average")
    assert ff.passes({"vmaf": 96.0, "worst": 95.0}, 95, "worst") and not ff.passes({"vmaf": 97.0, "worst": 94.9}, 95, "worst")
    assert [ff.floor(95, r) for r in ff.quality.RULES] == [93, None, 95]
    # average with an allowance: no clip more than gap under the target
    assert ff.floor(95, "average", 3.5) == 91.5 and ff.floor(95, "both", 9) == 93  # only average takes one
    assert ff.passes({"vmaf": 95.2, "worst": 91.5}, 95, "average", 3.5) and not ff.passes({"vmaf": 95.2, "worst": 91.4}, 95, "average", 3.5)


def test_a_picture_is_scored_at_the_size_of_a_screen(tmp_path):
    hd, uhd = "vmaf_v1.0.16_3d0h", "vmaf_v1.0.16_1d5h_2160"
    for size, want in (((720, 480), ((1620, 1080), hd)), ((1280, 720), ((1920, 1080), hd)), ((480, 720), ((1080, 1620), hd)),
                       ((1920, 800), ((1920, 800), hd)), ((1800, 1000), ((1800, 1000), hd)), ((2560, 1440), ((2560, 1440), hd)),
                       ((3840, 1608), ((3840, 1608), uhd)), ((2160, 3840), ((2160, 3840), uhd))):
        assert ff.quality._screen(*size, 23.976) == want, size
    assert ff.quality._screen(1920, 1080, 59.94)[1] == "vmaf_v1.0.16_hfr_3d0h"
    assert ff.quality._screen(3840, 2160, 50.0)[1] == "vmaf_v1.0.16_hfr_1d5h_2160"
    assert ff.quality._screen(1920, 1080, None)[1] == hd  # no frame rate in the file
    src, clip = tmp_path / "sd.mkv", tmp_path / "clip.mkv"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=720x480:rate=24,noise=alls=6:allf=t", "-t", 3, "-c:v", "libx264", "-crf", 12, src)
    info, scores = ff.probe(src), []
    for q in (0, 40):
        ff.stills.encode_clip(src, info, 0.5, 2.0, {"encoder": "libx264", "quality": q, "preset": "ultrafast"}, clip, "clip")
        scores.append(ff.quality.vmaf(src, info, 0.5, 2.0, clip, (720, 480)))
    assert scores[0] > 97 and scores[1] < 85, scores


def test_banding_in_the_source_costs_the_encode_nothing(tmp_path):
    src, clip = tmp_path / "bands.mkv", tmp_path / "clip.mkv"
    ffmpeg("-f", "lavfi", "-i", "color=black:s=1280x720:r=24:d=2,format=yuv420p,geq=lum='40+floor(X/40)+floor(Y/90)':cb=128:cr=128",
           "-c:v", "libx264", "-preset", "ultrafast", "-crf", 1, src)
    info, scores = ff.probe(src), []
    for q in (0, 45):
        ff.stills.encode_clip(src, info, 0.0, 1.5, {"encoder": "libx264", "quality": q, "preset": "ultrafast"}, clip, "clip")
        scores.append(ff.quality.vmaf(src, info, 0.0, 1.5, clip, (1280, 720)))
    assert scores[0] > 99 and scores[1] < 90, scores  # a perfect copy scored 90


def test_estimate_math():
    samples = [(1_000_000, 4.0), (3_000_000, 4.0)]  # avg 500 KB/s
    e = ff.estimate(samples, HDR_INFO, {"mode": "copy"})
    assert e["video"] == pytest.approx(500_000 * 100)
    assert e["audio"] == pytest.approx((640_000 + 128_000) / 8 * 100)
    assert e["total"] == pytest.approx(e["video"] + e["audio"])
    e = ff.estimate(samples, HDR_INFO, {"mode": "opus", "kbps": 128})
    assert e["audio"] == pytest.approx(128_000 / 8 * 2 * 100)
    unknown = {**HDR_INFO, "audio": [{"index": 1, "bitrate": None}]}
    assert ff.estimate(samples, unknown, {"mode": "copy"})["audio"] is None
    assert ff.estimate(samples, {**unknown, "audio_bytes": 5_000}, {"mode": "copy"})["audio"] == 5_000  # measured
    assert ff.estimate([], HDR_INFO, None)["total"] is None


def test_estimate_counts_kept_audio_only():
    samples = [(500_000, 1.0)]
    e = ff.estimate(samples, MULTI, {"mode": "copy", "langs": ["eng"]})
    assert e["audio"] == pytest.approx((640_000 + 128_000) / 8 * 100)
    e = ff.estimate(samples, MULTI, {"mode": "opus", "kbps": 128, "langs": ["eng"]})
    assert e["audio"] == pytest.approx(128_000 / 8 * 2 * 100)
    unknown = {**MULTI, "audio": [{**a, "bitrate": None} for a in MULTI["audio"]], "audio_bytes": 9_000}
    assert ff.estimate(samples, unknown, {"mode": "copy", "langs": ["eng"]})["audio"] == 6_000  # 2 of 3 tracks


def test_long_file_audio_is_sampled(tmp_path, monkeypatch):
    path = tmp_path / "long.mkv"  # two tracks, neither with a bitrate tag
    ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=2:d=660", "-f", "lavfi", "-i", "anoisesrc=d=660:r=48000",
           "-map", "0", "-map", "1", "-map", "1", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
           "-b:a:0", "128k", "-b:a:1", "64k", str(path))
    info, whole = ff.probe(path), ff.probe(path)
    assert [a["bitrate"] for a in info["audio"]] == [None, None]
    ff.quality.measure_audio(path, info, tmp_path / "sampled")
    monkeypatch.setattr(ff.quality, "_sampled_audio", lambda *_a: None)  # doesn't work on this file: it's read whole
    ff.quality.measure_audio(path, whole, tmp_path / "whole")
    assert info["audio_bytes"] == pytest.approx(whole["audio_bytes"], rel=0.03) and info["audio_bytes"] != whole["audio_bytes"]


def test_long_files_get_more_clips():
    assert [ff.tune_clips({"duration": m * 60}) for m in (1, 13, 22, 45, 95, 110, 300)] == [5, 5, 7, 10, 15, 16, 16]
    assert ff.tune_clips({"duration": 6000, "clip": [60, 300]}) == 5  # a trim counts as its own length


def test_score_clips_stay_inside_the_part_a_trim_keeps():
    assert ff.score_clips({"duration": 100}) == [(8.0, 4.0), (28.0, 4.0), (48.0, 4.0), (68.0, 4.0), (88.0, 4.0)]
    assert ff.score_clips({"duration": 6000, "clip": [60, 100]})[0] == (68.0, 4.0)
    assert ff.score_clips({"duration": 3}) == [(0.0, 3)] * 5


def test_one_hard_clip_in_a_long_file_does_not_fail_it(tmp_path, monkeypatch):
    _fake_scores(monkeypatch, lambda _q, _i: next(marks))
    info, s = {**FAKE_INFO, "duration": 6600}, {"encoder": "libx264", "quality": 20}
    marks = iter([91.0, 94.0, 95.0, *[98.0] * 13])
    r = ff.score("src", info, s, tmp_path / "a")
    assert (r["worst"], r["low"], r["hardest"][0], len(r["bytes"])) == (91.0, 93.33, 0, 16)
    assert ff.passes(r, 95) and not ff.passes(r, 95, "worst") and not ff.passes(r, 95, "average", 1)
    marks = iter([91.0, 92.0, 93.0, *[98.0] * 13])
    assert not ff.passes(ff.score("src", info, s, tmp_path / "b"), 95)  # three are a hard stretch


def test_tune_finds_smallest_passing_quality(clip, tmp_path, monkeypatch):
    _root, path = clip
    monkeypatch.setattr(ff.quality, "TUNE_CLIPS", 2)
    info = ff.probe(path)
    with pytest.raises(ff.Cancelled):
        ff.tune(path, info, {"encoder": "libx264"}, tmp_path, keep_going=lambda: False)
    steps = []
    r = ff.tune(path, info, {"encoder": "libx264"}, tmp_path, on_step=steps.append)
    assert r["vmaf"] >= 95 and r["worst"] >= 93 and len(steps) <= 7
    worse = r["tried"].get(str(r["quality"] + 1))  # next worse setting either failed or was never needed
    assert worse is None or worse["vmaf"] < 95 or worse["worst"] < 93
    assert not list(tmp_path.rglob("*.mkv"))  # clips are deleted after scoring
    assert ff.tune(path, info, {"encoder": "libx264"}, tmp_path, keep_going=lambda: False) == r  # cached, no work
    # the score for the chosen setting is the one the search measured: shown instantly, no re-encode
    chosen = {"encoder": "libx264", "quality": r["quality"], "preset": "medium", "max_height": None}
    assert ff.score(path, info, chosen, tmp_path, keep_going=lambda: False)["vmaf"] == r["vmaf"]
    # a downscale is scored at source size, like a player shows it, and scores lower
    small = ff.score(path, info, {**chosen, "max_height": 480}, tmp_path)
    assert small["vmaf"] < r["vmaf"] and sum(small["bytes"]) < sum(r["bytes"])


def test_tune_from_a_nearby_quality_finds_the_same_answer(tmp_path, monkeypatch):
    done = _fake_scores(monkeypatch, lambda q, _i: 96.0 if q <= limit else 90.0)
    tries = {}
    for limit in (-1, 0, 7, 24, 50, 51):  # -1: nothing passes
        for first in (None, 0, 22, 25, 51, 999):  # 999: not one of this encoder's qualities
            r = ff.tune("src", FAKE_INFO, {"encoder": "libx264"}, tmp_path / f"{limit}_{first}", first=first)
            assert r["quality"] == (None if limit < 0 else limit), (limit, first)
            tries[limit, first] = len(r["tried"])
    assert tries[24, 25] == 2 and tries[24, 22] == 4 and max(tries.values()) <= 12
    assert done


def test_tune_stops_a_quality_once_a_clip_rules_it_out(tmp_path, monkeypatch):
    # clip 3 is the hard one: it falls under the floor (93) first, while the others still pass
    done = _fake_scores(monkeypatch, lambda q, i: 97.0 - (q > 20) * (i == 3) * 10)
    r = ff.tune("src", FAKE_INFO, {"encoder": "libx264"}, tmp_path, first=22)
    assert r["quality"] == 20 and r["worst"] == 97.0 and len(r["bytes"]) == ff.TUNE_CLIPS
    clips = {q: [int(start // 20) for quality, start in done if quality == q] for q, _ in done}
    assert clips[22] == [0, 1, 2, 3]  # stopped there
    assert clips[21] == [3]  # the clip that failed last time goes first
    assert len(clips[20]) == ff.TUNE_CLIPS
    # the average alone can rule a quality out too
    monkeypatch.setattr(ff.quality, "vmaf", lambda *_a: 60.0)
    r = ff.score("src", FAKE_INFO, {"encoder": "libx264", "quality": 40}, tmp_path,
                 can_pass=lambda r: ff.passes(r, 95, "average"))
    assert len(r["bytes"]) == 1


def test_cancelled_score_carries_on(tmp_path, monkeypatch):
    """Two pages measuring different files cancel each other on every poll: each run must still get one clip further."""
    info = {"duration": 100, "width": 640, "height": 480, "hdr": False, "video_index": 0, "start": 0.0}
    encoded = []
    monkeypatch.setattr(ff.stills, "_clip_cmd", lambda *_a: [])
    monkeypatch.setattr(ff.stills, "_atomic_ffmpeg", lambda out, *_a: (encoded.append(out.name), out.write_bytes(b"x" * len(encoded))))
    monkeypatch.setattr(ff.quality, "vmaf", lambda *_a: 90.0 + len(encoded))
    s = {"encoder": "libx264", "quality": 28}
    for n in range(1, ff.TUNE_CLIPS):
        with pytest.raises(ff.Cancelled):
            ff.score("src", info, s, tmp_path, keep_going=lambda n=n: len(encoded) < n)
        assert len(encoded) == n
    r = ff.score("src", info, s, tmp_path)
    assert len(encoded) == len(set(encoded)) == ff.TUNE_CLIPS  # no clip measured twice
    assert (r["vmaf"], r["worst"], r["bytes"]) == (93.0, 91.0, [1, 2, 3, 4, 5])
    assert not list(tmp_path.rglob("*.mkv"))


def test_vmaf_pairs_frames_across_clocks(tmp_path):
    src = tmp_path / "src.mp4"  # 29.97 fps in MP4 keeps a 1/11988 clock; the MKV clip rounds to 1 ms
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=2997/100", "-t", "8",
                    "-c:v", "libx264", "-crf", "18", str(src)], check=True)
    info = ff.probe(src)
    clip = tmp_path / "clip.mkv"
    ff.stills._atomic_ffmpeg(clip, ff.stills._clip_cmd(src, info, 2.0, 4.0, {"encoder": "libx264", "quality": 0}, clip), "encode")
    assert ff.quality.vmaf(src, info, 2.0, 4.0, clip, (320, 240)) > 97  # lossless: frames paired one off scored ~60


def test_vmaf_tonemaps_hdr(clip, tmp_path):
    hdr = tmp_path / "hdr.mkv"  # the test pattern tagged as HDR10, enough to take the HDR path
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(clip[1]), "-t", "6", "-an", "-c:v", "libx265", "-crf", "16",
                    "-pix_fmt", "yuv420p10le", "-vf", "setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc",
                    "-x265-params", "log-level=error", str(hdr)], check=True)
    info = ff.probe(hdr)
    assert info["hdr"]
    enc = tmp_path / "enc.mkv"
    s = {"encoder": "libx265", "quality": 36, "preset": "ultrafast"}
    ff.stills._atomic_ffmpeg(enc, ff.stills._clip_cmd(hdr, info, 1.0, 4.0, s, enc), "encode")
    size = (info["width"], info["height"])
    mapped, raw = ff.quality.vmaf(hdr, info, 1.0, 4.0, enc, size), ff.quality.vmaf(hdr, {**info, "hdr": False}, 1.0, 4.0, enc, size)
    assert 0 < mapped < 100 and abs(mapped - raw) > 0.5  # scored after tone mapping, not on raw PQ pixels


def test_film_grain_is_scored_without_its_grain(tmp_path, monkeypatch):
    if "libsvtav1" not in ff.detect_encoders():
        pytest.skip("no SVT-AV1")
    monkeypatch.setattr(ff.quality, "TUNE_CLIPS", 1)
    src = tmp_path / "grainy.mkv"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=2", "-vf", "noise=alls=10:allf=t", "-c:v", "libx264",
           "-preset", "ultrafast", "-crf", "8", str(src))
    info = ff.probe(src)
    base = {"encoder": "libsvtav1", "quality": 34, "preset": "10", "max_height": None, "grain": 40}
    r = ff.score(src, info, base, tmp_path / "c")
    clip = tmp_path / "clip.mkv"
    ff.stills.encode_clip(src, info, 0.0, 2.0, base, clip, "clip")
    plain = ff.quality.vmaf(src, info, 0.0, 2.0, clip, (640, 360))
    assert r["vmaf"] > plain + 1, (r, plain)  # the grain itself costs it nothing
    small = ff.score(src, info, {**base, "max_height": 240}, tmp_path / "c")
    assert small["vmaf"] < r["vmaf"] - 2  # a smaller picture still does
    assert ff.settings_key(base) != ff.settings_key({**base, "grain": 8}) != ff.settings_key({**base, "grain": None})
    assert not list((tmp_path / "c").rglob("*.mkv"))


def test_vmaf_pairs_frames_when_sound_starts_first(tmp_path):
    src, clip = tmp_path / "early.ts", tmp_path / "clip.mkv"  # one keyframe at the start: a seek further in decodes from there
    ffmpeg("-itsoffset", 0.3, "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25,noise=alls=12:allf=t", "-f", "lavfi",
           "-i", "sine", "-t", 8, "-map", 0, "-map", 1, "-c:v", "mpeg2video", "-q:v", 3, "-g", 300, "-c:a", "mp2", src)
    info = ff.probe(src)
    start = 2.013  # between two frames
    assert ff.find_seek(src, info, start)[1]  # the case that went wrong
    ff.stills._atomic_ffmpeg(clip, ff.stills._clip_cmd(src, info, start, 4.0, {"encoder": "libx264", "quality": 0}, clip), "encode")
    assert ff.quality.vmaf(src, info, start, 4.0, clip, (320, 240)) > 97  # paired one frame off scored ~30


def test_a_clip_at_the_start_of_an_flv(tmp_path):
    src, clip = tmp_path / "a.flv", tmp_path / "clip.mkv"  # -ss 0 went to its second keyframe, 4 s in
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25", "-f", "lavfi", "-i", "sine=r=44100", "-t", 8,
           "-c:v", "libx264", "-g", 100, "-bf", 2, "-pix_fmt", "yuv420p", "-c:a", "aac", src)
    info = ff.probe(src)
    ff.stills._atomic_ffmpeg(clip, ff.stills._clip_cmd(src, info, 0.0, 2.0, {"encoder": "libx264", "quality": 0}, clip), "encode")
    whole, first = tmp_path / "whole.png", tmp_path / "first.png"
    ffmpeg("-i", src, "-frames:v", 1, whole)
    ffmpeg("-i", clip, "-frames:v", 1, first)
    r = subprocess.run(["ffmpeg", "-i", whole, "-i", first, "-lavfi", "psnr", "-f", "null", "-"], capture_output=True, text=True, check=True)
    psnr = r.stderr.rsplit("average:", 1)[1].split()[0]
    assert psnr == "inf" or float(psnr) > 45, psnr
