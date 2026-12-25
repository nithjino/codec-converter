import ast
import functools
import importlib
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import ClassVar

import pytest
from fastapi import HTTPException

import app
from app import ffmpeg as ff

# each app start asks these; the answers don't change during a run, and without a GPU they take half a minute
for _detect in ("detect_encoders", "detect_tonemapper", "detect_avif"):
    setattr(ff, _detect, functools.cache(getattr(ff, _detect)))


def _poll(get, done):
    """Call get() until done(result) and return that result; fail after ~60 s."""
    for _ in range(120):
        r = get()
        if done(r):
            return r
        time.sleep(0.5)
    pytest.fail("timed out waiting")


def _fresh_main():
    """app.main as after a restart: every file loaded again but ffmpeg and detect, which the tests patch."""
    for name in [n for n in sys.modules if re.fullmatch(r"app\.(?!ffmpeg|detect)\w+", n)]:
        del sys.modules[name]
        delattr(app, name.removeprefix("app."))
    return importlib.import_module("app.main")


def _finished(r):
    return r["result"] or r["error"]

def _login(c, user="admin", password="test"):
    return c.post("/login", data={"username": user, "password": password}, follow_redirects=False)

HDR_INFO = {
    "duration": 100.0, "size": 10**9, "video_index": 0, "ten_bit": True, "hdr": True,
    "width": 3840, "height": 2160,
    "color": {"color_primaries": "bt2020", "color_transfer": "smpte2084", "color_space": "bt2020nc"},
    "audio": [{"index": 1, "bitrate": 640_000}, {"index": 2, "bitrate": 128_000}],
    "subs": [{"index": 3, "codec": "subrip"}, {"index": 4, "codec": "mov_text"}],
}


# ---------- pure logic ----------

@pytest.mark.parametrize("duration,n", [(60, 3), (300, 3), (1800, 10), (7200, 40), (2700, 15)])
def test_screenshot_count_and_spacing(duration, n):
    ts = ff.screenshot_times(duration)
    assert len(ts) == n
    gaps = {round(b - a, 2) for a, b in itertools.pairwise(ts)}
    assert len(gaps) == 1  # evenly spaced
    assert 0 < ts[0] and ts[-1] < duration
    assert ts[0] == pytest.approx(duration - ts[-1], abs=0.01)  # same margin at both ends


def test_safe_path_blocks_escapes(tmp_path):
    from app.library import safe_path
    root = tmp_path / "media"
    (root / "show").mkdir(parents=True)
    (root / "show" / "ep.mkv").write_bytes(b"x")
    (tmp_path / "secret").write_text("s")
    (root / "link").symlink_to(tmp_path / "secret")
    root = root.resolve()
    assert safe_path("show/ep.mkv", root) == root / "show" / "ep.mkv"
    assert safe_path("/show/ep.mkv", root) == root / "show" / "ep.mkv"  # leading slash stays inside root
    for bad in ("../secret", "show/../../secret", "link"):
        with pytest.raises(HTTPException) as e:
            safe_path(bad, root)
        assert e.value.status_code == 403
    # with a library list, other drives sharing the mount (and the root itself) are off limits
    (root / "OtherDrive").mkdir()
    (root / "OtherDrive" / "x.mkv").write_bytes(b"x")
    assert safe_path("show/ep.mkv", root, ["show"]) == root / "show" / "ep.mkv"
    for bad in ("OtherDrive/x.mkv", "", "show/../OtherDrive"):
        with pytest.raises(HTTPException) as e:
            safe_path(bad, root, ["show"])
        assert e.value.status_code == 403


def test_encoded_name_next_to_original(tmp_path):
    from app.library import _videos_under, encoded_path
    d = tmp_path / "Blade (1998)"
    (d / "Blade (1998).trickplay").mkdir(parents=True)
    for n in ("Blade (1998).mkv", "Blade (1998)-encoded.mkv", "Extra.mp4", ".Blade (1998)-encoded.mkv.partial",
              "movie.nfo", "folder.jpg"):
        (d / n).write_bytes(b"x")
    assert encoded_path(d / "Blade (1998).mkv") == d / "Blade (1998)-encoded.mkv"
    assert encoded_path(d / "Extra.mp4") == d / "Extra-encoded.mkv"
    assert [f.name for f in _videos_under(d)] == ["Blade (1998).mkv", "Extra.mp4"]
    assert _videos_under(d / "Blade (1998)-encoded.mkv") == []  # never re-encode our own output
    (d / os.fsdecode(b"No M\xe1s.mkv")).write_bytes(b"x")  # Latin-1 name: can't be hashed or sent as JSON
    bad = []
    assert [f.name for f in _videos_under(d, bad)] == ["Blade (1998).mkv", "Extra.mp4"]
    assert [os.path.basename(b) for b in bad] == ["No M\ufffds.mkv"]


def test_verify_ignores_wrong_header_frame_rate(tmp_path):
    """A header saying 15 fps over 30 fps frames decodes fine; verify must not call it broken."""
    r30, odd = tmp_path / "r30.mkv", tmp_path / "odd.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=d=2:r=30000/1001:s=64x64",
                    "-c:v", "libx264", str(r30)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(r30), "-c", "copy", "-r", "15000/1001", str(odd)], check=True)
    ff.verify(odd, 2)
    odd.write_bytes(odd.read_bytes()[:len(odd.read_bytes()) // 2])  # truncated: still caught
    with pytest.raises(RuntimeError, match="doesn't decode cleanly"):
        ff.verify(odd, 2)


def test_verify_ignores_duplicate_audio_timestamps(tmp_path):
    """Two audio packets with the same timestamp (copied from the source) play fine; verify must pass them."""
    dup = tmp_path / "dup.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=d=2:r=25:s=64x64", "-f", "lavfi",
                    "-i", "sine=d=2", "-c:v", "libx264", "-c:a", "aac",
                    "-bsf:a", r"setts=ts=if(eq(N\,10)\,PREV_OUTPTS\,PTS)", str(dup)], check=True)
    ff.verify(dup, 2)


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


def test_hdr_args_keep_10bit_and_colour():
    a = ff.video_args({"encoder": "libx265", "quality": 22, "preset": "slow"}, HDR_INFO)
    assert a[a.index("-pix_fmt") + 1] == "yuv420p10le"
    assert a[a.index("-color_trc") + 1] == "smpte2084"
    assert a[a.index("-color_primaries") + 1] == "bt2020"
    assert a[a.index("-enc_time_base") + 1] == "demux"  # else files stating half their real frame rate lose frames
    v = ff.video_args({"encoder": "hevc_vaapi", "quality": 24}, HDR_INFO)
    assert v[v.index("-vf") + 1] == "format=p010|vaapi,hwupload,scale_vaapi=w=3840:h=2160:format=p010" and "CQP" in v
    assert "-noautoscale" in v  # else a picture size that changes mid-file fails the encode
    h = ff.video_args({"encoder": "h264_vaapi", "quality": 24}, HDR_INFO)  # 8-bit only encoder
    assert h[h.index("-vf") + 1].endswith("format=nv12") and "-color_trc" not in h
    assert ff.video_args({"encoder": "hevc_vaapi", "quality": 24}, {**HDR_INFO, "dv_profile": 8})  # has an HDR10 base
    with pytest.raises(ValueError, match="Dolby Vision profile 5"):
        ff.video_args({"encoder": "hevc_vaapi", "quality": 24}, {**HDR_INFO, "dv_profile": 5})


def test_gpu_decode_args(monkeypatch):
    assert "-hwaccel_output_format" in ff.encoders._hw_input_args("hevc_vaapi")  # on by default; frames stay on the GPU
    assert ff.encoders._hw_input_args("hevc_nvenc") == ff.encoders._hw_input_args("hevc_qsv") == ff.encoders._hw_input_args("libx265") == ["-hwaccel", "auto"]
    assert "-hwaccel" not in ff.encoders._hw_input_args("hevc_vaapi", decode=False)  # encoder detection: lavfi input
    monkeypatch.setattr(ff.options, "GPU_DECODE", False)
    assert ff.encoders._hw_input_args("hevc_vaapi") == ["-init_hw_device", f"vaapi=va:{ff.encoders.VAAPI_DEVICE}", "-filter_hw_device", "va"]
    assert ff.encoders._hw_input_args("hevc_nvenc") == ff.encoders._hw_input_args("libx265") == []


def test_downscale_args():
    assert ff.commands.scaled_size(HDR_INFO, None) is None
    assert ff.commands.scaled_size(HDR_INFO, 2160) is None  # never upscale
    assert ff.commands.scaled_size(HDR_INFO, 1080) == (1920, 1080)
    assert ff.commands.scaled_size({**HDR_INFO, "width": 1998, "height": 1080}, 720) == (1332, 720)  # even width
    v = ff.video_args({"encoder": "hevc_vaapi", "quality": 24, "max_height": 1080}, HDR_INFO)
    assert v[v.index("-vf") + 1] == "format=p010|vaapi,hwupload,scale_vaapi=w=1920:h=1080:format=p010"
    c = ff.video_args({"encoder": "libx265", "quality": 24, "max_height": 720}, HDR_INFO)
    assert c[c.index("-vf") + 1] == "scale=1280:720:flags=lanczos" and "yuv420p10le" in c
    assert "-vf" not in ff.video_args({"encoder": "libx265", "quality": 24}, HDR_INFO)
    assert ff.settings_key({"encoder": "libx265", "max_height": 720}) != ff.settings_key({"encoder": "libx265"})
    with pytest.raises(ValueError):
        ff.commands.scaled_size(HDR_INFO, 999)


def test_recommend():
    lossless = {**HDR_INFO, "size": 10**8, "audio": [{"index": 1, "codec": "truehd", "profile": None, "bitrate": 4_000_000}]}
    r = ff.recommend(lossless, ["libx264", "hevc_vaapi", "av1_vaapi", "libx265"])
    assert r is not None
    assert (r["encoder"], r["quality"], r["audio"], r["max_height"]) == ("av1_vaapi", 80, "copy", None)
    assert any("HDR" in w for w in r["why"]) and any("lossless" in w for w in r["why"])
    cpu = ff.recommend(HDR_INFO | {"audio": []}, ["libx265", "libx264"])
    assert cpu is not None and cpu["encoder"] == "libx265"
    assert ff.recommend(HDR_INFO, ["libx264", "h264_vaapi"]) is None  # never recommend H.264
    # RDNA3 AV1 pads to 64x16, so 1080p / 818-row films get HEVC instead
    hd = {**HDR_INFO, "width": 1920, "height": 1080, "audio": []}
    assert ff.padded_size({"encoder": "av1_vaapi"}, hd) == (1920, 1082)
    assert ff.padded_size({"encoder": "av1_vaapi"}, {**hd, "height": 818}) == (1920, 832)
    assert ff.padded_size({"encoder": "av1_vaapi", "max_height": 720}, HDR_INFO) is None  # 1280x720 is aligned
    assert ff.padded_size({"encoder": "hevc_vaapi"}, hd) is None
    r = ff.recommend(hd, ["av1_vaapi", "hevc_vaapi"])
    assert r is not None and r["encoder"] == "hevc_vaapi" and "Not AV1" in r["why"][0]
    v = ff.video_args({"encoder": "av1_vaapi", "quality": 80}, HDR_INFO)
    assert v[v.index("-q:v") + 1] == "80" and "-qp" not in v  # av1_vaapi silently ignores -qp


def test_recommend_for_quality():
    hd = {**HDR_INFO, "width": 1920, "height": 1080, "audio": []}
    gpu_and_cpu = ["av1_vaapi", "hevc_vaapi", "libsvtav1", "libx265", "libx264"]
    assert ff.recommend(hd, gpu_and_cpu)["encoder"] == "hevc_vaapi"  # pyright: ignore[reportOptionalSubscript]
    r = ff.recommend(hd, gpu_and_cpu, goal="quality")
    assert r is not None and r["encoder"] == "libsvtav1" and r["preset"] == "6"
    assert "30% smaller" in r["why"][0] and not any("Not AV1" in w for w in r["why"])  # padding is a GPU matter
    no_svt = ff.recommend(hd, ["hevc_vaapi", "libx265"], goal="quality")
    assert no_svt is not None and no_svt["encoder"] == "libx265" and "x265" in no_svt["why"][0]
    gpu_only = ff.recommend(hd, ["av1_vaapi", "hevc_vaapi"], goal="quality")
    assert gpu_only is not None and gpu_only["encoder"] == "hevc_vaapi"  # no CPU encoder: same as for speed
    assert ff.recommend(hd, ["libx264", "h264_vaapi"], goal="quality") is None  # never H.264


def test_probe_reads_track_names(tmp_path):
    path = tmp_path / "named.mkv"
    srt = tmp_path / "s.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:00,500\nhi\n")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-f", "lavfi",
                    "-i", "sine", "-i", str(srt), "-t", "1", "-map", "0", "-map", "1", "-map", "2",
                    "-c:v", "libx264", "-c:a", "aac", "-c:s", "srt",
                    "-metadata:s:a:0", "title=Commentary", "-metadata:s:s:0", "title=English SDH",
                    "-metadata:s:s:0", "language=eng", str(path)], check=True)
    info = ff.probe(path)
    assert info["audio"][0]["title"] == "Commentary"
    assert (info["subs"][0]["title"], info["subs"][0]["lang"]) == ("English SDH", "eng")


def test_progress_speed_and_time_left():
    from app.worker import _progress
    now = [0.0]
    job = {"progress": 0.0, "speed": None, "eta": None}
    on = _progress(job, duration=1000, clock=lambda: now[0])
    on(0.0)
    assert job["speed"] is None  # one sample: no rate yet
    now[0] = 10
    on(0.05)  # 5% of 1000 s in 10 s: 5x realtime, 190 s left
    assert (job["progress"], job["speed"], job["eta"]) == (0.05, 5.0, 190)
    now[0] = 65
    on(0.10)  # the first sample is over 60 s old: rate from (10, 5%) to (65, 10%) only
    assert job["speed"] == pytest.approx(0.91, abs=0.01) and job["eta"] == 990
    now[0] = 200
    on(0.11)  # after a long pause every older sample is gone: the last figures stay until the next update
    assert (job["progress"], job["eta"]) == (0.11, 990)


def test_notify_request_shapes():
    from app.worker import _notify_request
    d = _notify_request("https://discord.com/api/webhooks/1/abc", "Queue finished", "3 encoded")
    assert json.loads(d.data) == {"content": "**Queue finished**\n3 encoded"}  # pyright: ignore[reportArgumentType]
    assert d.get_header("Content-type") == "application/json" and d.get_method() == "POST"
    g = _notify_request("http://gotify.lan/message?token=T", "Encode failed", "a.mkv\nboom")
    assert json.loads(g.data) == {"title": "Encode failed", "message": "a.mkv\nboom", "priority": 5}  # pyright: ignore[reportArgumentType]
    assert g.full_url == "http://gotify.lan/message?token=T"
    n = _notify_request("https://ntfy.sh/my-encodes", "Queue finished", "Ägypten.mkv done")
    assert n.data == "Ägypten.mkv done".encode() and n.get_header("Title") == "Queue finished"
    assert n.get_header("Content-type") == "text/plain; charset=utf-8"


def test_anime():
    for path in ("Anime/Frieren/S01/ep01.mkv", "Movies/Animation/Up (2009).mkv", "Shows/Cartoons/x.mkv",
                 "Shows/Misc/[SubsPlease] Dandadan - 01 (1080p).mkv"):
        assert ff.looks_like_anime(path), path
    for path in ("Movies/Alien (1979).mkv", "Shows/Severance/S01/ep1.mkv", "Movies/Disney/Toy Story [Dzrg].mkv"):
        assert not ff.looks_like_anime(path), path
    sdr8 = {**HDR_INFO, "ten_bit": False, "hdr": False, "color": {}}
    x265 = ff.video_args({"encoder": "libx265", "quality": 20, "anime": True}, sdr8)
    assert x265[x265.index("-pix_fmt") + 1] == "yuv420p10le"  # 10-bit even from an 8-bit source
    assert "aq-mode=3" in x265[x265.index("-x265-params") + 1]
    assert "-x265-params" not in ff.video_args({"encoder": "libx265", "quality": 20}, sdr8)
    a = ff.video_args({"encoder": "hevc_vaapi", "quality": 24, "anime": True}, sdr8)
    assert a[a.index("-vf") + 1].endswith(":format=p010")  # converted on the GPU when the GPU decodes
    x264 = ff.video_args({"encoder": "libx264", "quality": 20, "anime": True}, sdr8)
    assert x264[x264.index("-tune") + 1] == "animation" and "yuv420p" in x264  # H.264 stays 8-bit
    base = {"encoder": "libx265", "quality": 20}
    assert ff.settings_key({**base, "anime": False}) == ff.settings_key(base)  # existing caches keep their keys
    assert ff.settings_key({**base, "anime": True}) != ff.settings_key(base)
    # FLAC on an anime BD: Opus, sized by channel count; TrueHD (may carry Atmos) is still copied
    flac = {**sdr8, "width": 1920, "height": 1080,
            "audio": [{"index": 1, "codec": "flac", "profile": None, "bitrate": None, "channels": 2}]}
    r = ff.recommend(flac, ["hevc_vaapi"], anime=True)
    assert r is not None and (r["audio"], r["kbps"], r["anime"]) == ("opus", 192, True)
    assert any("10-bit" in w for w in r["why"]) and any("Opus" in w for w in r["why"])
    surround = {**flac, "audio": [{**flac["audio"][0], "codec": "pcm_s24le", "channels": 6}]}
    assert ff.recommend(surround, ["hevc_vaapi"])["kbps"] == 384  # pyright: ignore[reportOptionalSubscript]
    truehd = {**flac, "audio": [{**flac["audio"][0], "codec": "truehd", "channels": 8}]}
    assert ff.recommend(truehd, ["hevc_vaapi"])["audio"] == "copy"  # pyright: ignore[reportOptionalSubscript]


def test_bad_settings_rejected():
    with pytest.raises(ValueError):
        ff.video_args({"encoder": "libx265", "quality": 99}, HDR_INFO)
    with pytest.raises(ValueError):
        ff.video_args({"encoder": "libx265", "quality": 22, "preset": "; rm -rf /"}, HDR_INFO)
    with pytest.raises(ValueError):
        ff.commands.audio_args({"audio": {"mode": "opus", "kbps": 5}}, HDR_INFO)


def test_encode_cmd_audio_and_subs():
    s = {"encoder": "libx265", "quality": 22, "preset": "medium"}
    cmd = ff.commands.encode_cmd("in.mp4", "out.mkv", s, HDR_INFO)
    assert cmd[cmd.index("-c:a") + 1] == "copy"
    assert cmd[cmd.index("-c:s:0") + 1] == "copy" and cmd[cmd.index("-c:s:1") + 1] == "srt"
    for m in ("0:0", "0:1", "0:2", "0:3", "0:4", "0:t?"):
        assert m in cmd
    cmd = ff.commands.encode_cmd("in.mkv", "out.mkv", {**s, "audio": {"mode": "opus", "kbps": 192}}, HDR_INFO)
    assert cmd[cmd.index("-c:a") + 1] == "libopus" and "192k" in cmd


MULTI = {**HDR_INFO,
         "audio": [{"index": 1, "bitrate": 640_000, "lang": "eng"}, {"index": 2, "bitrate": 448_000, "lang": "ger"},
                   {"index": 3, "bitrate": 128_000, "lang": None}],
         "subs": [{"index": 4, "codec": "subrip", "lang": "eng"}, {"index": 5, "codec": "mov_text", "lang": "ger"},
                  {"index": 6, "codec": "subrip", "lang": "ger", "forced": True}, {"index": 7, "codec": "subrip"}]}


def test_kept_streams():
    audio, subs = ff.probing.kept_streams(MULTI, ["eng"])
    assert [a["index"] for a in audio] == [1, 3]  # untagged kept: its language is unknown
    assert [s["index"] for s in subs] == [4, 6, 7]  # forced and untagged kept
    assert ff.probing.kept_streams(MULTI, []) == (MULTI["audio"], MULTI["subs"])
    captions = [{"index": 8, "codec": "dvb_teletext"}, {"index": 9, "codec": "eia_608"}]  # MKV can't hold these
    for langs in ([], ["eng"]):
        assert ff.probing.kept_streams({**MULTI, "subs": MULTI["subs"] + captions}, langs) == ff.probing.kept_streams(MULTI, langs)
    only_ger = {**MULTI, "audio": MULTI["audio"][1:2]}
    assert ff.probing.kept_streams(only_ger, ["jpn"])[0] == only_ger["audio"]  # never silent
    french = {**MULTI, "audio": [{"index": 1, "lang": "fre"}, {"index": 2, "lang": "fre"}]}
    assert ff.probing.kept_streams(french, ["eng"])[0] == french["audio"]  # a film in one other language keeps its audio
    lone = {**MULTI, "audio": [{"index": 1, "lang": "ger"}], "subs": [{"index": 4, "codec": "subrip", "lang": "ger"}]}
    assert ff.probing.kept_streams(lone, ["eng"]) == (lone["audio"], lone["subs"])  # a file's only audio and subtitle tracks stay


def test_encode_cmd_keeps_only_chosen_languages():
    s = {"encoder": "libx265", "quality": 22, "preset": "medium", "audio": {"mode": "copy", "langs": ["ger"]}}
    cmd = ff.commands.encode_cmd("in.mkv", "out.mkv", s, MULTI)
    maps = [cmd[i + 1] for i, x in enumerate(cmd) if x == "-map"]
    assert maps == ["0:0", "0:2", "0:3", "0:5", "0:6", "0:7", "0:t?"]
    # codec options follow the kept subtitles' output order: ger mov_text is now the first one
    assert cmd[cmd.index("-c:s:0") + 1] == "srt" and "-c:s:3" not in cmd


def test_estimate_counts_kept_audio_only():
    samples = [(500_000, 1.0)]
    e = ff.estimate(samples, MULTI, {"mode": "copy", "langs": ["eng"]})
    assert e["audio"] == pytest.approx((640_000 + 128_000) / 8 * 100)
    e = ff.estimate(samples, MULTI, {"mode": "opus", "kbps": 128, "langs": ["eng"]})
    assert e["audio"] == pytest.approx(128_000 / 8 * 2 * 100)
    unknown = {**MULTI, "audio": [{**a, "bitrate": None} for a in MULTI["audio"]], "audio_bytes": 9_000}
    assert ff.estimate(samples, unknown, {"mode": "copy", "langs": ["eng"]})["audio"] == 6_000  # 2 of 3 tracks


def test_parse_langs():
    from app.library import parse_langs
    assert parse_langs(" ENG, jpn  fr") == ["eng", "jpn", "fr"]
    assert parse_langs("") == []
    with pytest.raises(HTTPException):
        parse_langs("english")


def test_likely_saving():
    q = {"width": 1920, "height": 1080, "fps": 24.0, "duration": 100.0, "size": 200_000_000, "audio_bits": 640_000}
    video = 1920 * 1080 * 24 * 100 * ff.probing.TARGET_BPP / 8
    assert ff.likely_saving(q) == round(200_000_000 - video - 640_000 * 100 / 8)
    assert ff.likely_saving({**q, "size": 1_000}) == 0  # already small: nothing to gain, never negative


def test_in_window():
    from app.queue import in_window
    assert in_window(3, "") and in_window(23, "")
    assert in_window(1, "1-8") and in_window(7, "1-8") and not in_window(8, "1-8") and not in_window(0, "1-8")
    assert in_window(23, "22-6") and in_window(0, "22-6") and in_window(5, "22-6") and not in_window(6, "22-6")
    assert not in_window(12, "22-6")
    assert in_window(23, "0-24") and in_window(0, "0-24")
    for bad in ("1to8", "25-3", "8"):
        with pytest.raises(ValueError):
            in_window(0, bad)


# ---------- integration with real ffmpeg ----------

@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    root = tmp_path_factory.mktemp("media")
    (root / "Show" / "S01").mkdir(parents=True)
    path = root / "Show" / "S01" / "ep1.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "20",
                    "-c:v", "libx264", "-crf", "18", "-c:a", "aac", "-b:a", "128k", str(path)], check=True)
    return root, path


def test_detect_and_preview_and_estimate(clip, tmp_path):
    _root, path = clip
    found = ff.detect_encoders()
    assert "libx264" in found
    info = ff.probe(path)
    assert info["duration"] == pytest.approx(20, abs=0.2) and len(info["audio"]) == 1
    assert 0 < info["video_bitrate"] <= info["bitrate"] and info["fps"] == 24  # no BPS tags: falls back to overall
    assert ff._seek(path, info, 10.0) == (10.0, 0.0)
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
    assert _png_size(png) == (1280, 720) and small_bytes < nbytes
    ff.encode(path, tmp_path / "small.mkv", small, info, lambda f: None, lambda p: None)
    assert ff.probe(tmp_path / "small.mkv")["width"] == 854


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


def test_seeks_land_on_the_asked_frame(tmp_path):
    """Old open-GOP encodes mark I-frames the decoder can't start from as keyframes, so a plain fast seek lands
    seconds late (wrong preview frame) or past a short clip's end (empty clip, VMAF fails). Made here by encoding
    open-GOP x264 with a real IDR only every 5 s and stripping the recovery-point SEI that would make the rest usable."""
    og, bad = tmp_path / "og.mkv", tmp_path / "bad.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", "40",
                    "-c:v", "libx264", "-x264-params", "open-gop=1:keyint=24:min-keyint=24:scenecut=0", "-forced-idr", "1",
                    "-force_key_frames", "expr:gte(t,n_forced*5)", str(og)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(og), "-c", "copy", "-bsf:v", "filter_units=remove_types=6",
                    str(bad)], check=True)
    info = ff.probe(bad)
    assert ff._seek(bad, info, 20.0) == (20.0, 0.0)  # a real IDR: only the bad spots seek earlier

    def frame(*args):
        r = subprocess.run(["ffmpeg", "-v", "error", *args, "-frames:v", "1", "-f", "framemd5", "-"],
                           capture_output=True, text=True, check=True)
        return r.stdout.strip().splitlines()[-1].split(",")[-1]
    pre, off = ff._seek(bad, info, 18.0)
    assert frame("-ss", str(pre), "-i", str(bad), "-ss", str(off)) == frame("-i", str(bad), "-ss", "18")  # decoded from 0
    clip = tmp_path / "clip.mkv"
    ff.stills._atomic_ffmpeg(clip, ff.stills._clip_cmd(bad, info, 18.0, 4.0, {"encoder": "libx264", "quality": 30}, clip), "encode")
    n = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0",
                        str(clip)], capture_output=True, text=True, check=True).stdout.strip()
    assert int(n) == 96  # 4 s at 24 fps, not the empty clip a late seek gives
    assert ff.quality.vmaf(bad, info, 18.0, 4.0, clip, (320, 240)) > 50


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


def test_api_tune(clip, tmp_path, monkeypatch):
    _media(clip, tmp_path, monkeypatch)
    monkeypatch.setattr(ff.quality, "TUNE_CLIPS", 1)
    main = _fresh_main()
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        q = {"path": "Show/S01/ep1.mkv", "encoder": "libx264"}
        assert c.get("/api/tune", params={**q, "encoder": "nope"}).status_code == 400
        assert set(c.get("/api/probe", params={"path": q["path"]}).json()["recommended"]) == {"speed", "quality"}
        t = _poll(lambda: c.get("/api/tune", params=q).json(), _finished)
        assert t["error"] is None and t["result"]["quality"] is not None
        assert 0 < t["estimate"]["total"] and t["estimate"]["source"] > 0 and t["passes"]
        assert t["estimate"]["audio"] > 0  # the untagged audio track was measured, not left out
        assert (t["target"], t["floor"]) == (ff.VMAF_TARGET, ff.VMAF_TARGET - 2)
        assert c.get("/api/tune", params={**q, "target": 150}).status_code == 400
        assert c.get("/api/tune", params={**q, "rule": "nope"}).status_code == 422
        assert c.get("/api/tune", params={**q, "rule": "average", "gap": 25}).status_code == 400
        # one clip, so its score is the average and every rule picks the same quality, from the scores already measured
        wt = _poll(lambda: c.get("/api/tune", params={**q, "rule": "worst"}).json(), _finished)
        assert (wt["rule"], wt["floor"], wt["result"]["rule"]) == ("worst", ff.VMAF_TARGET, "worst")
        assert wt["result"]["quality"] == t["result"]["quality"]
        low = q | {"target": 80}
        lt = _poll(lambda: c.get("/api/tune", params=low).json(), _finished)
        assert lt["target"] == 80 and lt["result"]["quality"] > t["result"]["quality"]  # lower bar, smaller file
        s = {"path": q["path"], "encoder": "libx264", "quality": 40, "preset": "veryfast"}
        sc = _poll(lambda: c.get("/api/score", params=s).json(), _finished)
        assert sc["error"] is None and 0 < sc["result"]["vmaf"] < t["result"]["vmaf"]  # crf 40 looks worse
        assert sc["passes"] is (sc["result"]["vmaf"] >= 95 and sc["result"]["worst"] >= 93)
        lax = c.get("/api/score", params={**s, "target": 50, "rule": "average"}).json()  # cached: no new measuring
        assert (lax["floor"], lax["passes"]) == (None, lax["result"]["vmaf"] >= 50)
        gapped = c.get("/api/score", params={**s, "target": 50, "rule": "average", "gap": 4}).json()
        assert (gapped["gap"], gapped["floor"]) == (4, 46)
        assert c.get("/api/score", params={**s, "rule": "worst", "gap": 4}).json()["gap"] is None  # ignored there
        # a failed measurement is reported once, then the next request tries again
        real, calls = ff.tune, []
        def flaky(*a, **k):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("drive gone")
            return real(*a, **k)
        monkeypatch.setattr(ff, "tune", flaky)
        f = q | {"preset": "fast"}
        assert _poll(lambda: c.get("/api/tune", params=f).json(), _finished)["error"] == "drive gone"
        assert _poll(lambda: c.get("/api/tune", params=f).json(), _finished)["result"]["quality"] is not None


def test_api_auto_quality_job(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    monkeypatch.setattr(ff.quality, "TUNE_CLIPS", 1)
    main = _fresh_main()
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        job = {"paths": ["Show/S01/ep1.mkv"], "encoder": "libx264", "preset": "veryfast", "auto_target": 90}
        assert c.post("/api/jobs", json={**job, "auto_target": 120}).status_code == 400
        monkeypatch.setattr(main.worker, "AUTO_MIN_SAVING", 0.99)  # nothing saves 99%: skipped, not encoded
        c.post("/api/jobs", json=job)
        js = _poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] not in ("queued", "running"))
        assert js[-1]["state"] == "skipped" and "already efficient" in js[-1]["error"]
        assert not (root / "Show" / "S01" / "ep1-encoded.mkv").exists()
        real = ff.tune
        rules = []
        def miss(*a, **k):  # even the best quality misses: skipped too
            rules.append((k.get("rule"), k.get("gap")))
            return {"quality": None}
        monkeypatch.setattr(ff, "tune", miss)
        assert c.post("/api/jobs", json={**job, "vmaf_rule": "most"}).status_code == 422
        assert c.post("/api/jobs", json={**job, "vmaf_rule": "average", "vmaf_gap": -1}).status_code == 400
        c.post("/api/jobs", json={**job, "vmaf_rule": "average", "vmaf_gap": 3})
        js = _poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] not in ("queued", "running"))
        assert js[-1]["state"] == "skipped" and "reaches VMAF 90" in js[-1]["error"]
        assert rules == [("average", 3)] and (js[-1]["settings"]["auto_rule"], js[-1]["settings"]["auto_gap"]) == ("average", 3)
        monkeypatch.setattr(ff, "tune", real)
        monkeypatch.setattr(main.worker, "AUTO_MIN_SAVING", 0.0)
        c.post("/api/jobs", json=job)
        js = _poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] not in ("queued", "running"))
        j = js[-1]
        assert j["state"] == "done", j
        assert j["settings"]["quality"] is not None and j["vmaf"]["vmaf"] >= 90 and j["vmaf"]["worst"] >= 88
        assert j["settings"]["preset"] == "veryfast"  # measured with the job's own settings
        assert (root / "Show" / "S01" / "ep1-encoded.mkv").exists()


def _png_size(p):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "csv=p=0", str(p)],
                       capture_output=True, text=True, check=True)
    return tuple(int(x) for x in r.stdout.strip().split(","))


def test_vaapi_if_present(clip, tmp_path):
    _root, path = clip
    if "hevc_vaapi" not in ff.detect_encoders():
        pytest.skip("no VAAPI HEVC on this machine")
    info = {**ff.probe(path), "ten_bit": True}  # exercise the p010 path on the GPU
    small = {"encoder": "hevc_vaapi", "quality": 24, "max_height": 480}
    png, nbytes, _ = ff.sample(path, info, 10.0, small, tmp_path)
    assert nbytes > 0 and _png_size(png) == (1280, 720)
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


def _media(clip, tmp_path, monkeypatch):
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


def test_api_queue_folder(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    s01 = root / "Show" / "S01"
    main = _fresh_main()
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        assert c.get("/").status_code == 200
        assert c.get("/base.js").headers["cache-control"] == "no-cache"  # a rebuilt page never runs a cached script
        caps = c.get("/api/capabilities").json()
        assert "libx264" in [e["name"] for e in caps["encoders"]]
        assert caps["libraries"] == ["Show", "Movies"]  # in LIBRARIES order; missing folders dropped
        assert c.get("/api/browse", params={"path": "OtherDrive"}).status_code == 403
        (s01 / "dead.mkv").symlink_to(tmp_path / "gone.mkv")  # a link to nothing is left out, not an error
        assert [f["name"] for f in c.get("/api/browse", params={"path": "Show/S01"}).json()["files"]] == ["ep1.mkv"]
        (s01 / "dead.mkv").unlink()
        assert c.get("/api/browse", params={"path": "../"}).status_code == 403
        sizes = c.get("/api/sizes", params={"path": "Show"}).json()
        assert sizes == {"S01": sum(f.stat().st_size for f in (main.library.MEDIA_ROOT / "Show/S01").rglob("*") if f.is_file())}
        assert c.get("/api/sizes", params={"path": "../"}).status_code == 403
        # a Latin-1 name ("No Más" from an old Windows copy) is left out and named, instead of failing the request
        (root / "Movies" / os.fsdecode(b"No M\xe1s")).mkdir()
        (root / "Movies" / os.fsdecode(b"No M\xe1s.mkv")).write_bytes(b"x")
        assert c.get("/api/browse", params={"path": "Movies"}).json() == {"path": "Movies", "dirs": [], "files": []}
        assert c.get("/api/sizes", params={"path": "Movies"}).json() == {}
        r = c.post("/api/jobs", json={"paths": ["Movies"], "encoder": "libx264"}).json()
        assert r == {"added": [], "already_encoded": 0, "bad_names": ["Movies/No M\ufffds.mkv"]}
        shutil.rmtree(root / "Movies" / os.fsdecode(b"No M\xe1s"))
        (root / "Movies" / os.fsdecode(b"No M\xe1s.mkv")).unlink()
        p = c.get("/api/probe", params={"path": "Show/S01/ep1.mkv"}).json()
        assert len(p["times"]) == 3
        r = c.get("/api/still/encoded", params={"path": "Show/S01/ep1.mkv", "t": p["times"][0],
                                                "encoder": "libx264", "quality": 30, "preset": "veryfast"})
        assert r.status_code == 200 and r.headers["content-type"] == "image/png"
        with monkeypatch.context() as m:  # samples say the encode grows the file: skipped, not encoded
            m.setattr(ff, "sample_size", lambda *a: (10**12, 1.0))
            c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264", "quality": 30, "preset": "veryfast"})
            js = _poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] not in ("queued", "running"))
            assert js[-1]["state"] == "skipped" and "bigger than the original" in js[-1]["error"]
            assert sorted(os.listdir(s01)) == ["ep1.mkv"]
            c.delete(f"/api/jobs/{js[-1]['id']}")
        r = c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264", "quality": 30, "preset": "veryfast"})
        assert len(r.json()["added"]) == 1
        jobs = _poll(lambda: c.get("/api/jobs").json(), lambda js: js[0]["state"] not in ("queued", "running"))
        assert jobs[0]["state"] == "done", jobs[0]
        assert jobs[0]["dst"] == "Show/S01/ep1-encoded.mkv"
        assert sorted(os.listdir(s01)) == ["ep1-encoded.mkv", "ep1.mkv"]  # no partial left behind
        # queueing the folder again: the original isn't queued (output exists), the output isn't re-encoded
        before = (s01 / "ep1-encoded.mkv").stat().st_mtime_ns
        assert c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264"}).json() == {"added": [], "already_encoded": 1, "bad_names": []}
        assert (s01 / "ep1-encoded.mkv").stat().st_mtime_ns == before  # never overwritten


def test_output_folder(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    (root / "Movies" / "Out").mkdir()
    main = _fresh_main()
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        job = {"paths": ["Show"], "encoder": "libx264", "quality": 30, "preset": "veryfast", "max_height": 480}
        assert c.post("/api/jobs", json={**job, "output": "OtherDrive"}).status_code == 403  # not a library
        assert c.post("/api/jobs", json={**job, "output": "Show/S01/ep1.mkv"}).status_code == 400
        c.post("/api/jobs", json={**job, "output": "Movies/Out"})
        js = _poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] not in ("queued", "running"))
        assert js[-1]["state"] == "done", js[-1]
        assert (root / "Movies" / "Out" / "Show" / "S01" / "ep1-encoded.mkv").is_file()  # same path, mirrored
        assert sorted(os.listdir(root / "Show" / "S01")) == ["ep1.mkv"]  # nothing next to the original
        # already encoded into the output folder: not queued again
        assert c.post("/api/jobs", json={**job, "output": "Movies/Out"}).json() == {"added": [], "already_encoded": 1, "bad_names": []}
        # delete the original: only once the output's length matches it
        out = root / "Movies" / "Out" / "Show" / "S01" / "ep1-encoded.mkv"
        out.unlink()
        real = ff.probe
        with monkeypatch.context() as m:  # output looks truncated: the original is kept
            m.setattr(ff, "probe", lambda p: {**real(p), "duration": 1.0} if p == out else real(p))
            c.post("/api/jobs", json={**job, "output": "Movies/Out", "delete_original": True})
            js = _poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] not in ("queued", "running"))
        assert js[-1]["state"] == "done" and "original kept" in js[-1]["error"] and not js[-1]["original_deleted"]
        assert (root / "Show" / "S01" / "ep1.mkv").exists()
        out.unlink()
        with monkeypatch.context() as m:  # right length but doesn't decode cleanly: the original is kept
            m.setattr(ff, "verify", lambda *a: (_ for _ in ()).throw(RuntimeError("the output doesn't decode cleanly")))
            c.post("/api/jobs", json={**job, "output": "Movies/Out", "delete_original": True})
            js = _poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] not in ("queued", "running"))
        assert "original kept: the output doesn't decode cleanly" in js[-1]["error"] and not js[-1]["original_deleted"]
        assert (root / "Show" / "S01" / "ep1.mkv").exists() and out.exists()  # by default the encode stays too
        out.unlink()
        totals_before = c.get("/api/totals").json()["before"]
        with monkeypatch.context() as m:  # asked to: the failing encode is deleted and the job fails, for Retry
            m.setattr(ff, "verify", lambda *a: (_ for _ in ()).throw(RuntimeError("the output doesn't decode cleanly")))
            c.post("/api/jobs", json={**job, "output": "Movies/Out", "delete_bad_output": True})
            js = _poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] not in ("queued", "running"))
        assert js[-1]["state"] == "failed" and js[-1]["error"].startswith("encoded file deleted:"), js[-1]
        assert not out.exists() and (root / "Show" / "S01" / "ep1.mkv").exists()
        assert c.get("/api/totals").json()["before"] == totals_before  # a deleted encode saved nothing
        src = root / "Show" / "S01" / "ep1.mkv"
        with monkeypatch.context() as m:  # Cancel while the output is checked: the original is never deleted
            m.setattr(ff, "verify", lambda *a: main.queue.cancel_job(next(j["id"] for j in main.queue.jobs if j["state"] == "running")))
            c.post("/api/jobs", json={**job, "output": "Movies/Out", "delete_original": True})
            _poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] not in ("queued", "running"))
            _poll(lambda: main.queue._procs, lambda p: not p)  # the worker is done with the job, not only marked cancelled
        js = c.get("/api/jobs").json()
        assert js[-1]["state"] == "cancelled" and not js[-1]["original_deleted"], js[-1]
        assert src.exists() and out.exists()
        out.unlink()

        def run():
            c.post("/api/jobs", json={**job, "output": "Movies/Out", "delete_original": True})
            return _poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] not in ("queued", "running"))[-1]

        outside = tmp_path / "outside.mkv"  # a hardlink the media folder can't see: it would keep the data
        os.link(src, outside)
        j = run()
        assert j["state"] == "done" and "found 0 of its 1" in j["error"] and not j["original_deleted"], j
        assert src.exists()
        outside.unlink()
        out.unlink()
        lib = root / "Movies" / "lib"  # a sorted library holding another name for the original
        lib.mkdir()
        os.link(src, lib / "ep1.mp4")
        (lib / "ep1.mkv").write_bytes(b"other")  # the name the link would become is taken: keep everything
        j = run()
        assert "Movies/lib/ep1.mkv already exists" in j["error"] and not j["original_deleted"], j
        assert src.exists() and (lib / "ep1.mp4").stat().st_ino == src.stat().st_ino
        (lib / "ep1.mkv").unlink()
        out.unlink()
        j = run()  # the library name is pointed at the output, then the original goes
        assert j["state"] == "done" and j["original_deleted"] and j["error"] is None, j
        assert j["relinked"] == ["Movies/lib/ep1.mkv"]
        assert not src.exists() and not (lib / "ep1.mp4").exists()
        assert (lib / "ep1.mkv").stat().st_ino == out.stat().st_ino and out.stat().st_nlink == 2
        assert [p.name for p in lib.iterdir()] == ["ep1.mkv"]  # no .relink temp left behind


def test_verify_catches_a_broken_file(clip, tmp_path):
    ff.verify(clip[1], 20)
    broken = tmp_path / "broken.mkv"
    data = clip[1].read_bytes()
    broken.write_bytes(data[: len(data) // 2] + bytes(4096) + data[len(data) // 2 + 4096:])  # zeroed in the middle
    with pytest.raises(RuntimeError, match="doesn't decode cleanly"):
        ff.verify(broken, 20)


def test_verify_quick_check_on_a_long_file(tmp_path):
    """Past 200 s the default check reads every packet and decodes samples; damage anywhere still fails it."""
    long = tmp_path / "long.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=24", "-f", "lavfi",
                    "-i", "sine", "-t", "250", "-c:v", "libx264", "-c:a", "aac", str(long)], check=True)
    ff.verify(long, 250)
    ff.verify(long, 250, thorough=True)
    data = long.read_bytes()
    for name, bad in (("cut.mkv", data[: len(data) // 2]),
                      ("zeroed.mkv", data[: len(data) // 3] + bytes(4096) + data[len(data) // 3 + 4096:])):
        (tmp_path / name).write_bytes(bad)
        with pytest.raises(RuntimeError, match="doesn't decode cleanly"):
            ff.verify(tmp_path / name, 250)


def test_api_scan(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    (root / "Show" / "S01" / "bad.mkv").write_bytes(b"not a video")
    shutil.copy(clip[1], root / "Show" / "S01" / "ep2.mkv")
    shutil.copy(clip[1], root / "Show" / "loose.mkv")  # directly in the scanned folder: a group of its own
    shutil.copy(clip[1], root / "Show" / "done.mkv")
    shutil.copy(clip[1], root / "Show" / "done-encoded.mkv")  # already encoded: left out
    main = _fresh_main()
    monkeypatch.setattr(main.worker, "_worker", lambda: None)
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        assert c.post("/api/scans", json={"path": "Show/S01/ep1.mkv"}).status_code == 400
        assert c.post("/api/scans", json={"path": "OtherDrive"}).status_code == 403
        sid = c.post("/api/scans", json={"path": "Show"}).json()["id"]
        s = _poll(lambda: c.get(f"/api/scans/{sid}").json(), lambda s: s["state"] in ("done", "failed"))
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
        _poll(lambda: c.get(f"/api/scans/{a}").json(), lambda s: s["state"] == "running")
        assert c.get(f"/api/scans/{b}").json()["state"] == "queued"
        assert c.delete(f"/api/scans/{a}").status_code == 200  # stops the running scan and removes it
        gate.set()
        assert c.get(f"/api/scans/{a}").status_code == 404
        _poll(lambda: c.get(f"/api/scans/{b}").json(), lambda s: s["state"] == "done")

        # bulk clear: done, queued, or all but the running scan
        gate.clear()
        shutil.copy(clip[1], root / "Movies" / "m2.mkv")
        run = c.post("/api/scans", json={"path": "Movies"}).json()["id"]
        _poll(lambda: c.get(f"/api/scans/{run}").json(), lambda s: s["state"] == "running")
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
    _media(clip, tmp_path, monkeypatch)
    main = _fresh_main()
    monkeypatch.setattr(main.worker, "_worker", lambda: None)
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        sid = c.post("/api/scans", json={"path": "Show"}).json()["id"]
        before = _poll(lambda: c.get(f"/api/scans/{sid}").json(), lambda s: s["state"] == "done")["result"]
    # pretend the restart cut a rerun short: it runs again, and from the cache, without probing anything
    saved = json.loads(main.library.SCANS_FILE.read_text())
    saved["scans"][0]["state"] = "running"
    main.library.SCANS_FILE.write_text(json.dumps(saved))
    main = _fresh_main()
    monkeypatch.setattr(main.worker, "_worker", lambda: None)
    def probe(p):
        raise AssertionError(f"probed {p} again")  # fails the scan, with this as its error
    monkeypatch.setattr(ff, "quick_info", probe)
    with TestClient(main.app) as c:
        _login(c)
        after = _poll(lambda: c.get(f"/api/scans/{sid}").json(), lambda s: s["state"] in ("done", "failed"))
        assert after["state"] == "done" and after["result"] == before, after
        assert c.post("/api/scans", json={"path": "Show/S01"}).json()["id"] == sid + 1  # ids carry on


def test_parallel_jobs_and_compressed_list(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    shutil.copy(root / "Show" / "S01" / "ep1.mkv", root / "Show" / "S01" / "ep2.mkv")
    monkeypatch.setenv("PARALLEL_JOBS", "2")
    monkeypatch.setattr(ff.options, "GPU_DECODE", True)  # restored after: the test turns it off
    monkeypatch.setattr(ff.options, "DEINTERLACE", False)  # and this on
    main = _fresh_main()
    both = threading.Barrier(2, timeout=20)  # breaks, failing the jobs, unless both encodes run at once
    def encode(src, dst, *a, **k):
        both.wait()
        dst.write_bytes(b"x")
        return 1
    monkeypatch.setattr(ff, "encode", encode)
    monkeypatch.setattr(main.worker, "_check_size", lambda *a: None)
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264", "quality": 30})
        js = _poll(lambda: c.get("/api/jobs").json(), lambda js: all(j["state"] not in ("queued", "running") for j in js))
        assert [j["state"] for j in js] == ["done", "done"], js
        # lowered in Settings: the next jobs run one at a time, without a restart
        assert c.post("/api/queue", json={"parallel": 1}).status_code == 200
        assert c.get("/api/queue").json()["gpu_decode"] and ff.options.GPU_DECODE  # on by default
        assert c.post("/api/queue", json={"gpu_decode": False}).json()["gpu_decode"] is False and not ff.options.GPU_DECODE
        assert not c.get("/api/queue").json()["deinterlace"] and not ff.options.DEINTERLACE  # off until turned on
        assert c.post("/api/queue", json={"deinterlace": True}).json()["deinterlace"] is True and ff.options.DEINTERLACE
        ff.options.DEINTERLACE = False
        main.queue._load_totals()  # as at a restart: the choice is remembered
        assert ff.options.DEINTERLACE
        busy, most = [], []
        def one_at_a_time(src, dst, *a, **k):
            busy.append(1)
            most.append(len(busy))
            time.sleep(0.5)
            busy.pop()
            dst.write_bytes(b"x")
            return 1
        monkeypatch.setattr(ff, "encode", one_at_a_time)
        for f in (root / "Show" / "S01").glob("*-encoded.mkv"):
            f.unlink()
        c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264", "quality": 30})
        js = _poll(lambda: c.get("/api/jobs").json(), lambda js: all(j["state"] not in ("queued", "running") for j in js))
        assert [j["state"] for j in js[2:]] == ["done", "done"] and max(most) == 1, (js, most)
        main.queue.jobs[:] = js[:2]
        main.queue.jobs.extend({**js[0], "id": 100 + i, "state": "done"} for i in range(20))
        r = c.get("/api/jobs", headers={"Accept-Encoding": "gzip"})
        assert r.headers["content-encoding"] == "gzip" and len(r.json()) == 22
    # two running at different speeds: the time left uses their combined rate
    main.queue.jobs[:] = [{"state": "running", "size_in": 100, "progress": 0.5, "eta": 10},
                    {"state": "running", "size_in": 100, "progress": 0.5, "eta": 50},
                    {"state": "queued", "size_in": 60}]
    assert main.queue._time_left() == (27, 3)  # 160 bytes left at 5 + 1 bytes/s


def test_same_output_never_encodes_twice_at_once(clip, tmp_path, monkeypatch):
    """ep1.mkv and ep1.mp4 both encode to ep1-encoded.mkv: even with two encodes at once they never run together,
    so the second finds the output and is skipped instead of writing into the same file."""
    root = _media(clip, tmp_path, monkeypatch)
    shutil.copy(root / "Show" / "S01" / "ep1.mkv", root / "Show" / "S01" / "ep1.mp4")
    monkeypatch.setenv("PARALLEL_JOBS", "2")
    main = _fresh_main()
    busy, most = [], []
    def encode(src, dst, *a, **k):
        busy.append(1)
        most.append(len(busy))
        time.sleep(0.5)
        busy.pop()
        dst.write_bytes(b"x")
        return 1
    monkeypatch.setattr(ff, "encode", encode)
    monkeypatch.setattr(main.worker, "_check_size", lambda *a: None)
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264", "quality": 30})
        js = _poll(lambda: c.get("/api/jobs").json(), lambda js: all(j["state"] not in ("queued", "running") for j in js))
        assert [j["state"] for j in js] == ["done", "skipped"] and max(most) == 1, (js, most)


def test_queue_pause_and_move_to_top(clip, tmp_path, monkeypatch):
    _media(clip, tmp_path, monkeypatch)
    main = _fresh_main()
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        assert c.get("/api/queue").json() == {"paused": False, "reason": None, "parallel": 1, "gpu_decode": True, "deinterlace": False, "audio_retry": None, "thorough_speed": None, "hours": "", "in_window": True,
                                              "left": None, "left_jobs": 0, "running_progress": None,
                                              "counts": dict.fromkeys(main.queue.JOB_FILTERS, 0)}
        assert c.post("/api/queue", json={"paused": True}).json()["paused"]
        for bad in (0, 5):
            assert c.post("/api/queue", json={"parallel": bad}).status_code == 422
        r = c.post("/api/queue", json={"parallel": 3}).json()
        assert r["parallel"] == 3 and r["paused"]  # one setting at a time: the pause stays
        job = {"paths": ["Show"], "encoder": "libx264", "quality": 30, "preset": "veryfast", "max_height": 480}
        c.post("/api/jobs", json=job)
        time.sleep(1.5)
        assert c.get("/api/jobs").json()[0]["state"] == "queued"  # paused: nothing starts
        # the order is only rearranged among waiting jobs
        main.queue.jobs[:0] = [{"id": 90, "src": "a.mkv", "state": "done"}]
        main.queue.jobs.append({"id": 91, "src": "b.mkv", "state": "queued"})
        assert c.post("/api/jobs/90/top").status_code == 409
        assert c.post("/api/jobs/99/top").status_code == 404
        assert c.post("/api/jobs/91/top").status_code == 200
        assert [j["id"] for j in c.get("/api/jobs").json()][:2] == [90, 91]
        main.queue.jobs[:] = [j for j in main.queue.jobs if j["id"] not in (90, 91)]
        main.queue._save_jobs()
    main = _fresh_main()
    with TestClient(main.app) as c:  # the pause and the limit survive a restart
        _login(c)
        assert c.get("/api/queue").json()["paused"] and c.get("/api/queue").json()["parallel"] == 3
        time.sleep(1.5)
        assert c.get("/api/jobs").json()[0]["state"] == "queued"
        c.post("/api/queue", json={"paused": False})
        js = _poll(lambda: c.get("/api/jobs").json(), lambda js: js[0]["state"] not in ("queued", "running"))
        assert js[0]["state"] == "done", js[0]


def test_api_langs(clip, tmp_path, monkeypatch):
    _media(clip, tmp_path, monkeypatch)
    main = _fresh_main()
    monkeypatch.setattr(main.worker, "_worker", lambda: None)
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        job = {"paths": ["Show"], "encoder": "libx264", "quality": 30}
        assert c.post("/api/jobs", json={**job, "langs": "english"}).status_code == 400
        c.post("/api/jobs", json={**job, "langs": "eng, JPN"})
        assert c.get("/api/jobs").json()[0]["settings"]["audio"]["langs"] == ["eng", "jpn"]
        est = {"path": "Show/S01/ep1.mkv", "encoder": "libx264", "quality": 30}
        assert c.get("/api/estimate", params=est).json()["kept"] == [1]
        assert c.get("/api/estimate", params={**est, "langs": "jpn"}).json()["kept"] == [1]  # its only audio stays


def test_cancel_running_job(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    s01 = root / "Show" / "S01"
    before = (s01 / "ep1.mkv").read_bytes()
    real = ff.commands.encode_cmd  # -re: encode at playback speed, so the 20 s clip is still running when cancelled
    monkeypatch.setattr(ff.encoding, "encode_cmd", lambda *a: [real(*a)[0], "-re", *real(*a)[1:]])
    main = _fresh_main()
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        jid = c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264", "preset": "veryfast"}).json()["added"][0]
        _poll(lambda: c.get("/api/jobs").json()[0], lambda j: j["state"] == "running" and j["progress"] > 0)
        assert c.delete(f"/api/jobs/{jid}").json() == {"ok": True}
        _poll(lambda: main.queue._procs, lambda p: not p)  # worker has finished cleaning up
        assert c.get("/api/jobs").json()[0]["state"] == "cancelled"
    assert os.listdir(s01) == ["ep1.mkv"]  # no partial, no output
    assert (s01 / "ep1.mkv").read_bytes() == before


def test_hold_and_pause_jobs(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    shutil.copy(clip[1], root / "Show" / "S01" / "ep2.mkv")
    real = ff.commands.encode_cmd  # -re: encode at playback speed, so the 20 s clip is still running while paused
    monkeypatch.setattr(ff.encoding, "encode_cmd", lambda *a: [real(*a)[0], "-re", *real(*a)[1:]])
    main = _fresh_main()
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        c.post("/api/queue", json={"paused": True})
        ep1, ep2 = c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264", "preset": "veryfast",
                                             "max_height": 480}).json()["added"]
        assert c.post(f"/api/jobs/{ep1}/hold", json={"on": True}).status_code == 200
        assert c.post(f"/api/jobs/{ep1}/hold", json={"on": True}).status_code == 409  # already held
        assert c.post(f"/api/jobs/{ep1}/pause", json={"on": True}).status_code == 409  # not running
        assert c.post("/api/jobs", json={"paths": ["Show/S01/ep1.mkv"], "encoder": "libx264"}).json()["added"] == []
        c.post("/api/queue", json={"paused": False})
        by_id = lambda: {j["id"]: j for j in c.get("/api/jobs").json()}
        js = _poll(by_id, lambda js: js[ep2]["state"] == "running" and js[ep2]["progress"] > 0)
        assert js[ep1]["state"] == "held"  # skipped: the next job started instead
        assert c.post(f"/api/jobs/{ep2}/pause", json={"on": True}).status_code == 200
        time.sleep(1)
        frozen = by_id()[ep2]["progress"]
        with open(f"/proc/{main.queue._procs[ep2].pid}/stat") as f:
            assert f.read().split(") ")[1][0] == "T"  # stopped by SIGSTOP, not killed
        time.sleep(1.5)
        assert by_id()[ep2]["progress"] == frozen and by_id()[ep2]["paused"]
        c.post(f"/api/jobs/{ep2}/pause", json={"on": False})
        js = _poll(by_id, lambda js: js[ep2]["state"] not in ("queued", "running"))
        assert js[ep2]["state"] == "done" and not js[ep2]["paused"], js[ep2]
        assert ff.probe(root / "Show" / "S01" / "ep2-encoded.mkv")["duration"] == pytest.approx(20, abs=0.5)
        c.post("/api/queue", json={"paused": True})  # so the released job doesn't start: nothing runs past the test
        assert c.post(f"/api/jobs/{ep1}/hold", json={"on": False}).status_code == 200
        assert by_id()[ep1]["state"] == "queued"  # released: back in line
        r = c.get("/api/jobs", params={"q": "EP1", "limit": 0})
        assert r.json() == [] and r.headers["X-Total"] == "1"  # any case; counted past the limit
        assert c.post("/api/jobs/hold", json={"on": True, "q": "nothing"}).json()["changed"] == 0
        assert c.post("/api/jobs/hold", json={"on": True}).json()["changed"] == 1  # only waiting jobs: ep2 is done
        assert by_id()[ep1]["state"] == "held"
        assert c.post("/api/jobs/hold", json={"on": False, "q": "s01/"}).json()["changed"] == 1
        assert by_id()[ep1]["state"] == "queued"


def test_time_left_and_notifications(clip, tmp_path, monkeypatch):
    _media(clip, tmp_path, monkeypatch)
    main = _fresh_main()
    sent = []
    monkeypatch.setattr(main.worker, "_notify", lambda title, text: sent.append((title, text)))
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        main.queue.queue_state["paused"] = True  # the hand-made jobs below must not start
        main.queue.jobs[:] = [{"id": 1, "state": "running", "size_in": 1000, "progress": 0.5, "eta": 100},
                        {"id": 2, "state": "queued", "size_in": 500}, {"id": 3, "state": "queued", "size_in": 1500},
                        {"id": 4, "state": "held", "size_in": 10**9}]
        # 500 bytes of source left in 100 s: 5 bytes/s, so the 2000 queued bytes take 400 s more; held jobs don't count
        q = c.get("/api/queue").json()
        assert (q["left"], q["left_jobs"]) == (500, 3)
        assert q["running_progress"] == 0.5
        assert q["counts"] == {"all": 4, "running": 1, "queued": 2, "done": 0, "skipped": 0, "failed": 0, "held": 1}
        # the Queue panel fetches one filter, one page at a time
        assert [j["id"] for j in c.get("/api/jobs?show=queued&limit=1").json()] == [2]
        assert [j["id"] for j in c.get("/api/jobs?show=queued").json()] == [2, 3]
        assert len(c.get("/api/jobs").json()) == 4
        assert c.get("/api/jobs?show=bogus").status_code == 400
        main.queue.jobs[:] = []
        assert c.get("/api/queue").json()["left"] is None
        main.queue.queue_state["paused"] = False
        job = {"paths": ["Show"], "encoder": "libx264", "quality": 30, "preset": "veryfast", "max_height": 480}
        c.post("/api/jobs", json=job)
        js = _poll(lambda: c.get("/api/jobs").json(), lambda js: js[0]["state"] not in ("queued", "running"))
        assert js[0]["state"] == "done" and js[0]["speed"] is None and js[0]["eta"] is None  # cleared when it ends
        _poll(lambda: sent, lambda s: s)
        assert sent[0][0] == "Queue finished" and sent[0][1].startswith("1 encoded · saved ")
        sent.clear()
        with monkeypatch.context() as m:
            noisy = "frame=  120 fps=30 q=28.0 size=1024kB\n" * 20 + "No space left on device"  # cause last, like ffmpeg
            m.setattr(ff, "encode", lambda *a, **k: (_ for _ in ()).throw(RuntimeError(noisy)))
            c.post("/api/jobs", json={**job, "paths": ["Show/S01/ep1-encoded.mkv"]})  # never re-queued: nothing added
            (main.library.MEDIA_ROOT / "Show/S01/ep1-encoded.mkv").unlink()
            c.post("/api/jobs", json=job)
            _poll(lambda: sent, lambda s: len(s) >= 2)
        title, text = sent[0]
        assert title == "Encode failed" and text.startswith("Show/S01/ep1.mkv\n") and text.endswith("No space left on device")
        assert len(text) == len("Show/S01/ep1.mkv\n") + 300  # trimmed from the front, so the cause survives
        assert sent[1] == ("Queue finished", "1 failed")


def test_refuses_bad_notify_url(clip, tmp_path, monkeypatch):
    _media(clip, tmp_path, monkeypatch)
    monkeypatch.setenv("NOTIFY_URL", "ftp://example.com/topic")
    main = _fresh_main()
    from fastapi.testclient import TestClient
    with pytest.raises(RuntimeError, match="NOTIFY_URL"), TestClient(main.app):
        pass


def test_queue_survives_restart(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    s01 = root / "Show" / "S01"
    cache = tmp_path / "cache"
    cache.mkdir()
    settings = {"encoder": "libx264", "quality": 30, "preset": "veryfast", "max_height": 480,
                "audio": {"mode": "copy", "kbps": 128}}
    # what a container killed mid-encode leaves behind: one running job, one finished, one queued later
    saved = [
        {"id": 7, "src": "Show/S01/ep1.mkv", "dst": "Show/S01/ep1-encoded.mkv", "settings": settings, "state": "running",
         "progress": 0.4, "error": None, "size_in": (s01 / "ep1.mkv").stat().st_size, "size_out": None, "estimate": None},
        {"id": 3, "src": "old.mkv", "dst": "old.mkv", "settings": settings, "state": "done",
         "progress": 1.0, "error": None, "size_in": 1, "size_out": 1, "estimate": None},
    ]
    (cache / "jobs.json").write_text(json.dumps(saved))
    (s01 / ".ep1-encoded.mkv.partial").write_bytes(b"half")
    main = _fresh_main()
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        jobs = _poll(lambda: {j["id"]: j for j in c.get("/api/jobs").json()}, lambda js: js[7]["state"] == "done")
        assert jobs[7]["state"] == "done" and jobs[3]["state"] == "done"
        assert ff.probe(s01 / "ep1-encoded.mkv")["height"] == 480
        assert not (s01 / ".ep1-encoded.mkv.partial").exists()
        # paused for the rest of the test: the new job never runs, so the totals below don't move
        c.post("/api/queue", json={"paused": True})
        shutil.copy(s01 / "ep1.mkv", s01 / "ep2.mkv")  # ep1 is encoded now, so it wouldn't be queued again
        new = c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264"}).json()["added"]
        assert new == [8]  # ids continue after the restored ones
        on_disk = json.loads((cache / "jobs.json").read_text())
        assert {j["id"] for j in on_disk} == {3, 7, 8}
        # totals: seeded from the finished job already listed (1 -> 1), plus the one that just finished
        out = (s01 / "ep1-encoded.mkv").stat().st_size
        want = {"before": 1 + jobs[7]["size_in"], "after": 1 + out}
        assert c.get("/api/totals").json() == want
        c.delete("/api/jobs/3")  # dismissing doesn't take it out of the totals
        assert c.get("/api/totals").json() == want
    main = _fresh_main()
    with TestClient(main.app) as c:  # and they survive a restart
        _login(c)
        assert c.get("/api/totals").json() == want
        assert c.delete("/api/totals").json() == {"before": 0, "after": 0}
    main = _fresh_main()
    with TestClient(main.app) as c:  # a reset is saved: not re-seeded from the finished jobs
        _login(c)
        assert c.get("/api/totals").json() == {"before": 0, "after": 0}
    # corrupt state file: start empty rather than crash
    (cache / "jobs.json").write_text("{not json")
    main = _fresh_main()
    with TestClient(main.app) as c:
        _login(c)
        assert c.get("/api/jobs").json() == []
    assert (cache / "jobs.corrupt").exists()


def test_restart_deletes_the_interrupted_partial(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    s01 = root / "Show" / "S01"
    cache = tmp_path / "cache"
    cache.mkdir()
    job = {"id": 1, "src": "Show/S01/ep1.mkv", "dst": "Show/S01/ep1-encoded.mkv", "settings": {}, "state": "running",
           "progress": 0.4, "error": None, "size_in": 1, "size_out": None, "estimate": None}
    (cache / "jobs.json").write_text(json.dumps([job]))
    (cache / "queue.json").write_text(json.dumps({"paused": True}))  # so the job doesn't rerun and overwrite it
    (s01 / ".ep1-encoded.mkv.partial").write_bytes(b"half")
    main = _fresh_main()
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        assert c.get("/api/jobs").json()[0]["state"] == "queued"
        assert os.listdir(s01) == ["ep1.mkv"]


def test_restart_while_checking_checks_the_encode_instead_of_encoding_again(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    s01 = root / "Show" / "S01"
    cache = tmp_path / "cache"
    cache.mkdir()
    settings = {"encoder": "libx264", "quality": 30, "preset": "veryfast", "max_height": 480,
                "audio": {"mode": "copy", "kbps": 128}}
    src, dst = s01 / "ep1.mkv", s01 / "ep1-encoded.mkv"
    ff.encode(src, dst, settings, ff.probe(src), on_progress=lambda *a: None, set_proc=lambda p: None)
    # what a container killed mid-check leaves behind: the finished encode, the job saved while verifying
    job = {"id": 1, "src": "Show/S01/ep1.mkv", "dst": "Show/S01/ep1-encoded.mkv", "settings": settings,
           "state": "running", "phase": "verifying", "src_key": ff.file_key(src), "progress": 1.0, "error": None,
           "size_in": src.stat().st_size, "size_out": None, "estimate": None}
    (cache / "jobs.json").write_text(json.dumps([job]))
    def no_encode(*a, **k):
        raise AssertionError("encoded again")
    monkeypatch.setattr(ff, "encode", no_encode)
    main = _fresh_main()
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        j = _poll(lambda: c.get("/api/jobs").json()[0], lambda j: j["state"] in ("done", "failed", "skipped"))
        assert (j["state"], j["error"]) == ("done", None)
        assert j["size_out"] == dst.stat().st_size


def test_clear_queue(clip, tmp_path, monkeypatch):
    _media(clip, tmp_path, monkeypatch)
    main = _fresh_main()
    monkeypatch.setattr(main.worker, "_worker", lambda: None)  # states stay as set below
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        states = ["done", "skipped", "failed", "cancelled", "queued", "running"]
        main.queue.jobs[:] = [{"id": i, "src": f"{i}.mkv", "state": st} for i, st in enumerate(states)]
        main.queue.totals.update(before=10, after=5)
        assert c.delete("/api/jobs", params={"which": "nope"}).status_code == 400
        c.delete("/api/jobs", params={"which": "completed"})
        assert [j["state"] for j in c.get("/api/jobs").json()] == ["queued", "running"]
        assert c.get("/api/totals").json() == {"before": 0, "after": 0}
        c.delete("/api/jobs", params={"which": "all"})
        assert [j["state"] for j in c.get("/api/jobs").json()] == ["running"]  # left to finish
        main.queue.jobs[:] = [{"id": i, "src": f"{i}.mkv", "state": st} for i, st in enumerate(states)]
        main.queue.totals.update(before=10, after=5)
        c.delete("/api/jobs", params={"which": "failed"})
        assert "failed" not in [j["state"] for j in c.get("/api/jobs").json()]
        assert c.get("/api/totals").json() == {"before": 10, "after": 5}  # failed jobs never counted
        c.delete("/api/jobs", params={"which": "skipped"})
        assert c.get("/api/totals").json() == {"before": 10, "after": 5}  # nor skipped ones
        c.delete("/api/jobs", params={"which": "done"})
        assert [j["state"] for j in c.get("/api/jobs").json()] == ["cancelled", "queued", "running"]
        assert c.get("/api/totals").json() == {"before": 0, "after": 0}


def test_symlinks_follow_the_encode(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    main = _fresh_main()
    src, dst = root / "Show" / "S01" / "ep1.mkv", root / "Show" / "S01" / "ep1-encoded.mkv"
    shutil.copy(src, dst)
    movies = root / "Movies"
    (movies / "abs.mp4").symlink_to(src)
    (movies / "rel.mp4").symlink_to(os.path.relpath(src, movies))
    (movies / "chain.mp4").symlink_to(movies / "abs.mp4")
    (tmp_path / "outside.mkv").write_bytes(b"x")
    (movies / "out.mkv").symlink_to(tmp_path / "outside.mkv")
    # a queued folder's links become the files they point to; one outside the libraries is left out
    assert main.library._videos_under(movies) == [src]
    job = {"error": None, "relinked": [], "original_deleted": False, "dst": main.library.rel(dst), "settings": {}}
    main.worker._delete_original(job, src, dst, ff.probe(src))
    assert job["original_deleted"] and job["error"] is None and not src.exists()
    for name in ("abs", "rel", "chain"):
        assert not (movies / f"{name}.mp4").is_symlink()
        assert (movies / f"{name}.mkv").resolve() == dst, name
    assert os.path.isabs(os.readlink(movies / "abs.mkv")) and not os.path.isabs(os.readlink(movies / "rel.mkv"))
    # a job queued under a link's own name keeps it: deleting the link would free nothing
    job = {"error": None, "relinked": [], "original_deleted": False, "dst": main.library.rel(dst), "settings": {}}
    main.worker._delete_original(job, movies / "abs.mkv", dst, ff.probe(dst))
    assert not job["original_deleted"] and "symlink" in job["error"] and (movies / "abs.mkv").is_symlink()


def test_retry_failed_job(clip, tmp_path, monkeypatch):
    _media(clip, tmp_path, monkeypatch)
    main = _fresh_main()
    monkeypatch.setattr(main.worker, "_worker", lambda: None)  # states stay as set below
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        main.queue.jobs[:] = [{"id": 0, "src": "a.mkv", "state": "failed", "progress": 0.6, "error": "No space left",
                         "size_out": None, "phase": "encoding", "step": 3, "original_deleted": False,
                         "settings": {"quality": 24, "auto_target": 95}},
                        {"id": 1, "src": "b.mkv", "state": "queued"},
                        {"id": 2, "src": "b.mkv", "state": "failed"},
                        {"id": 3, "src": "c.mkv", "state": "done"}]
        assert c.post("/api/jobs/9/retry").status_code == 404
        assert c.post("/api/jobs/3/retry").status_code == 409  # not failed
        assert c.post("/api/jobs/2/retry").status_code == 409  # same file already queued
        assert c.post("/api/jobs/0/retry").status_code == 200
        js = c.get("/api/jobs").json()
        assert [j["id"] for j in js] == [1, 2, 3, 0]  # back of the queue, like a re-add
        j = js[-1]
        assert (j["state"], j["progress"], j["error"], j["phase"], j["step"]) == ("queued", 0.0, None, None, 0)
        assert j["settings"]["quality"] == 24  # Auto's measured quality is kept: no second measurement


def test_login_required(clip, tmp_path, monkeypatch):
    _media(clip, tmp_path, monkeypatch)
    main = _fresh_main()
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        for url in ("/", "/base.js", "/style.css"):
            r = c.get(url, follow_redirects=False)
            assert (r.status_code, r.headers["location"]) == (303, "/login"), url
        for url in ("/api/capabilities", "/api/browse?path=Show", "/api/still/original?path=Show/S01/ep1.mkv&t=1"):
            assert c.get(url).status_code == 401, url
        assert c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264"}).status_code == 401
        page = c.get("/login")
        assert page.status_code == 200 and 'name="password"' in page.text and "Wrong" not in page.text
        for user, pw in (("admin", "wrong"), ("other", "test"), ("", ""), ("admin", "test "), ("admin", "")):
            r = _login(c, user, pw)
            assert r.headers["location"] == "/login?error=1" and "cc_session" not in c.cookies, (user, pw)
        assert "Wrong username or password." in c.get("/login?error=1").text
        # chunked (no Content-Length): still capped at 4 KB, even with the right password inside
        flood = c.post("/login", content=iter([b"username=admin&password=test&pad=", b"x" * 5000]), follow_redirects=False)
        assert flood.headers["location"] == "/login?error=1" and "cc_session" not in c.cookies
        r = _login(c)
        assert r.headers["location"] == "/" and "cc_session" in c.cookies
        assert "httponly" in r.headers["set-cookie"].lower() and "samesite=lax" in r.headers["set-cookie"].lower()
        assert c.get("/api/jobs").json() == []  # the rejected POST above queued nothing
        assert c.get("/").status_code == 200
        assert c.get("/login", follow_redirects=False).headers["location"] == "/"  # already signed in
        c.cookies.set("cc_session", "forged-token")
        assert c.get("/api/jobs").status_code == 401
        _login(c)
        assert c.post("/logout", follow_redirects=False).headers["location"] == "/login"
        assert c.get("/api/jobs").status_code == 401  # token revoked server-side, not just the cookie


def test_api_prefs_merge(clip, tmp_path, monkeypatch):
    _media(clip, tmp_path, monkeypatch)
    main = _fresh_main()
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        assert "prefs_merge" in c.get("/api/capabilities").json()["features"]
        c.put("/api/prefs", json={"deleteOriginal": "1", "compare": "slider"})
        c.put("/api/prefs", json={"deleteOriginal": ""})
        assert c.put("/api/prefs", json={"compare": "stacked"}).status_code == 200  # a page left open, unaware of the change
        assert main.prefs == json.loads(main.library.PREFS_FILE.read_text()) == {"deleteOriginal": "", "compare": "stacked"}


def test_login_brute_force_brake(clip, tmp_path, monkeypatch):
    _media(clip, tmp_path, monkeypatch)
    main = _fresh_main()
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        for _ in range(10):
            assert _login(c, "admin", "nope").headers["location"] == "/login?error=1"
        assert _login(c).headers["location"] == "/login?error=2"  # even the right password waits
        assert "Too many attempts" in c.get("/login?error=2").text


def test_cache_prune(tmp_path, monkeypatch):
    monkeypatch.setenv("CACHE_ROOT", str(tmp_path))
    main = _fresh_main()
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
    stale = make("stale", 1, 24 * 8)       # unused for over a week
    old = make("old", 3, 48)               # least recently used
    mid = make("mid", 3, 24, crash_clip=True)
    fresh = make("fresh", 3, 0.5)          # used within the hour: never evicted
    monkeypatch.setattr(main, "CACHE_MAX_BYTES", 5 * 1024 * 1024)
    main.prune_cache(now)
    assert not stale.exists() and not old.exists() and not mid.exists() and fresh.exists()
    assert (tmp_path / "jobs.json").exists() is False  # files at the top level are left alone
    (tmp_path / "jobs.json").write_text("[]")
    main.prune_cache(now)
    assert (tmp_path / "jobs.json").exists()


def test_refuses_to_start_without_credentials(clip, tmp_path, monkeypatch):
    _media(clip, tmp_path, monkeypatch)
    monkeypatch.setenv("APP_PASSWORD", "")
    main = _fresh_main()
    from fastapi.testclient import TestClient
    with pytest.raises(RuntimeError, match="APP_PASSWORD"), TestClient(main.app):
        pass


def test_replace_in_place_and_trash(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    src = root / "Show" / "S01" / "ep1.mkv"
    encoded = root / "Show" / "S01" / "ep1-encoded.mkv"
    main = _fresh_main()
    from fastapi.testclient import TestClient
    job = {"paths": ["Show"], "encoder": "libx264", "quality": 30, "preset": "veryfast", "max_height": 480}

    def run(**kw):
        assert c.post("/api/jobs", json={**job, **kw}).status_code == 200
        return _poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] not in ("queued", "running"))[-1]

    with TestClient(main.app) as c:
        _login(c)
        assert {"rename", "trash"} <= set(c.get("/api/capabilities").json()["features"])
        for bad in ({"rename": True}, {"trash": True}, {"rename": True, "delete_original": True, "output": "Movies"}):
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
        main.queue.purge_trash(time.time() + 6 * 86400)  # not due yet
        assert len(main.queue.trash) == 1
        main.queue.purge_trash(time.time() + 8 * 86400)
        assert not main.queue.trash and not any((root / main.library.TRASH_DIR).iterdir())
        assert next(x for x in c.get("/api/jobs").json() if x["id"] == j["id"])["trashed_until"] is None


def test_watch_queues_only_new_files(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    s01 = root / "Show" / "S01"
    main = _fresh_main()
    from fastapi.testclient import TestClient
    job = {"paths": ["Show"], "encoder": "libx264", "quality": 30, "preset": "veryfast", "max_height": 480}
    old = time.time() - 3600

    def arrive(name, *extra, settled=True):
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(clip[1]), "-c", "copy", *extra, str(s01 / name)], check=True)
        if settled:
            os.utime(s01 / name, (old, old))

    with TestClient(main.app) as c:
        _login(c)
        c.post("/api/queue", json={"paused": True})  # jobs only wait, so the test just counts them
        assert c.post("/api/watches", json={**job, "paths": ["Show/S01/ep1.mkv"]}).status_code == 400
        assert c.post("/api/watches", json={**job, "encoder": "nope"}).status_code == 400
        assert not c.get("/api/watches").json()
        r = c.post("/api/watches", json=job).json()  # queues what's there now
        assert len(r["added"]) == 1 and r["watch"]["path"] == "Show" and "seen" not in r["watch"]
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
        assert w["added"] == 1 and w["error"] is None and w["last_check"], w

    main = _fresh_main()  # a restart keeps the watch and what it has seen
    with TestClient(main.app) as c:
        _login(c)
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
    assert _png_size(png) == (1280, 720)  # put back in the full frame, so it lines up with the original still
    out = tmp_path / "out.mkv"
    ff.encode(lb, out, s, info, lambda f: None, lambda p: None)
    o = ff.probe(out)
    assert (o["width"], o["height"]) == (1280, 544) and o["tagged"]


def test_api_crop(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    lb = root / "Movies" / "lb.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x544:rate=24", "-t", "12",
                    "-vf", "pad=1280:720:0:88", "-c:v", "libx264", "-crf", "18", str(lb)], check=True)
    main = _fresh_main()
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        assert "crop" in c.get("/api/capabilities").json()["features"]
        assert c.get("/api/probe", params={"path": "Movies/lb.mkv"}).json()["crop"] is None  # off: not measured
        assert c.get("/api/probe", params={"path": "Movies/lb.mkv", "crop": True}).json()["crop"] == [1280, 544, 0, 88]
        video = {"path": "Movies/lb.mkv", "encoder": "libx264", "quality": 30, "preset": "veryfast", "crop": True}
        assert c.get("/api/still/encoded", params={**video, "t": 6.0}).status_code == 200
        assert c.get("/api/estimate", params=video).status_code == 200
        c.post("/api/jobs", json={"paths": ["Movies/lb.mkv"], "encoder": "libx264", "quality": 30,
                                  "preset": "veryfast", "crop": True})
        j = _poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] not in ("queued", "running"))[-1]
        assert j["state"] == "done" and j["settings"]["crop"] == [1280, 544, 0, 88], j
        o = ff.probe(root / j["dst"])
        assert (o["width"], o["height"]) == (1280, 544)


def test_non_utf8_tags_dont_break_probe_or_encode(tmp_path):
    src = tmp_path / "sjis.mp4"  # an Apple handler name in Shift-JIS, which ffmpeg prints as raw bytes
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-f", "lavfi",
                    "-i", "sine", "-t", "2", "-c:v", "libx264", "-c:a", "aac",
                    b"-metadata:s:a", b"handler_name=Apple " + "サウンド".encode("shift_jis"), str(src)], check=True)
    assert b"\x83" in subprocess.run(["ffmpeg", "-hide_banner", "-i", str(src)], capture_output=True, check=False).stderr
    info = ff.probe(src)
    dst = tmp_path / "out.mkv"
    ff.encode(src, dst, {"encoder": "libx264", "quality": 30, "preset": "veryfast", "audio": None}, info,
              lambda *a: None, lambda p: None)
    assert dst.exists()


def test_run_names_crashes_and_cant_start():
    r = ff.encoders.run(["sh", "-c", "kill -SEGV $$"])
    assert r.stderr == "sh crashed: Segmentation fault"
    with pytest.raises(ff.ToolBroken, match="can't start"):
        ff.encoders.run(["sh", "-c", "echo 'ffprobe: symbol lookup error: libx.so: undefined symbol' >&2; exit 127"])
    assert ff.encoders.run(["sh", "-c", "echo 'symbol lookup error' >&2"]).stderr  # exit 0: just text, not a broken tool


def test_api_bad_sample_skipped_and_broken_ffmpeg_pauses(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    main = _fresh_main()
    from fastapi.testclient import TestClient
    real, calls = ff.sample_size, itertools.count()

    def one_bad(*a):
        if next(calls) == 0:
            raise RuntimeError("sample encode failed: Decode error rate 0.78 exceeds maximum 0.67")
        return real(*a)

    job = {"paths": ["Show"], "encoder": "libx264", "quality": 30, "preset": "veryfast"}  # folder: estimated in the job
    with TestClient(main.app) as c:
        _login(c)
        monkeypatch.setattr(ff, "sample_size", one_bad)
        c.post("/api/jobs", json=job)
        js = _poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] not in ("queued", "running"))
        assert js[-1]["state"] in ("done", "skipped") and "Decode error" not in (js[-1]["error"] or ""), js[-1]

        def broken(_path):
            raise ff.ToolBroken("ffprobe can't start: symbol lookup error")
        monkeypatch.setattr(ff, "probe", broken)
        c.delete("/api/jobs?which=all")
        (root / "Show" / "S01" / "ep1-encoded.mkv").unlink(missing_ok=True)
        assert c.post("/api/jobs", json=job).json()["added"]
        q = _poll(lambda: c.get("/api/queue").json(), lambda q: q["paused"])
        assert "symbol lookup error" in q["reason"]
        assert c.get("/api/jobs").json()[-1]["state"] == "queued"  # kept in line for after the fix
        assert c.post("/api/queue", json={"paused": True}).json()["reason"] is None


def test_api_retry_failed(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    main = _fresh_main()
    from fastapi.testclient import TestClient

    def unreadable(_path):
        raise ValueError("ffprobe failed: Invalid data found when processing input")
    monkeypatch.setattr(ff, "probe", unreadable)
    with TestClient(main.app) as c:
        _login(c)
        c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264", "quality": 30})
        _poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] == "failed")
        c.post("/api/queue", json={"paused": True})  # so the retried job stays queued to look at
        assert c.post("/api/jobs/retry-failed").json() == {"retried": 1, "missing": 0}
        assert [j["state"] for j in c.get("/api/jobs").json()] == ["queued"]
        assert c.post("/api/jobs/retry-failed").json() == {"retried": 0, "missing": 0}  # nothing failed now
        kept, ep1 = main.queue.jobs[:], "Show/S01/ep1.mkv"
        main.queue.jobs[:] = [{"id": 1, "src": ep1, "dst": "1", "state": "failed"}, {"id": 2, "src": ep1, "dst": "2", "state": "failed"},
                        {"id": 3, "src": "other.mkv", "dst": "other-encoded.mkv", "state": "queued"}]
        assert c.post("/api/jobs/retry-failed").json() == {"retried": 1, "missing": 0}  # a file that failed twice: once
        assert [(j["id"], j["state"]) for j in main.queue.jobs] == [(2, "failed"), (3, "queued"), (1, "queued")]
        main.queue.jobs[:] = kept
        c.post("/api/queue", json={"paused": False})
        _poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] == "failed")
        (root / "Show" / "S01" / "ep1.mkv").unlink()
        assert c.post("/api/jobs/retry-failed").json() == {"retried": 0, "missing": 1}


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
    s = _poll(lambda: dict(d.status), lambda s: s["state"] != "installing")
    assert s["state"] == "failed" and "doesn't match" in s["error"] and not d.model.exists()  # wrong hash: not kept
    monkeypatch.setattr(detect, "MODEL_SHA256", hashlib.sha256(b"model").hexdigest())
    d.turn_on()
    assert _poll(lambda: dict(d.status), lambda s: s["state"] != "installing")["state"] == "on" and d.ready()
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
    _media(clip, tmp_path, monkeypatch)
    main = _fresh_main()
    from fastapi.testclient import TestClient

    class Model:
        def ready(self): return True
        def score(self, *_a): return 0.9

    with TestClient(main.app) as c:
        _login(c)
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
        j = _poll(lambda: c.get("/api/jobs").json()[-1], lambda j: j["state"] not in ("queued", "running"))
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


def test_encode_retries_any_failure_on_cpu_decode(tmp_path, monkeypatch):
    calls, broken = [], []
    def fake_cmd(src, dst, settings, info, gpu_decode=True, covers=()):
        calls.append(gpu_decode)
        if gpu_decode or broken:
            return ["sh", "-c", "echo 'some decoder error' >&2; exit 218"]
        return ["sh", "-c", f"echo ok > '{dst}'"]
    monkeypatch.setattr(ff.encoding, "encode_cmd", fake_cmd)
    monkeypatch.setattr(ff.options, "GPU_DECODE", True)
    assert ff.encode("in.mp4", tmp_path / "out.mkv", {}, {"duration": 1}, lambda f: None, lambda p: None) == 3
    assert calls == [True, False]
    monkeypatch.setattr(ff.options, "GPU_DECODE", False)  # already on the CPU: nothing to retry with
    calls.clear()
    broken.append(True)
    with pytest.raises(RuntimeError, match="some decoder error"):
        ff.encode("in.mp4", tmp_path / "out2.mkv", {}, {"duration": 1}, lambda f: None, lambda p: None)
    assert calls == [False]


def test_size_limit_retries_on_cpu_decode_once(phone, tmp_path, monkeypatch):
    calls = []
    def fake_run(args, *_a, **_k):
        calls.append("-hwaccel" in args)
        if args[-1] != "-":  # the second pass: over the limit the first time, so it encodes again
            (tmp_path / ".f.mp4.partial").write_bytes(b"x" * (500_000 if len(calls) < 4 else 1000))
        return (1, "decoder error") if calls[-1] else (0, "")
    monkeypatch.setattr(ff.encoding, "_run_encode", fake_run)
    monkeypatch.setattr(ff.options, "GPU_DECODE", True)
    s = {"encoder": "libx264", "container": "mp4", "fit_bytes": 400_000, "preset": "medium"}
    info = {**ff.probe(phone), "rotation": 0}  # a rotated one is never decoded on the GPU
    assert ff.encode(phone, tmp_path / "f.mp4", s, info, lambda f: None, lambda p: None) == 1000
    assert calls == [True, False, False, False, False]
    calls.clear()  # the check failed after GPU decoding: the second encode must not decode the same way
    ff.encode(phone, tmp_path / "f.mp4", s, info, lambda f: None, lambda p: None, gpu_decode=False)
    assert not any(calls)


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
    ff.stills._encode_clip("in.mp4", info, 0, 4, {}, tmp_path / "c.mkv", "sample encode")
    assert tries == [True, False]
    monkeypatch.setattr(ff.options, "GPU_DECODE", False)
    with pytest.raises(RuntimeError):
        ff.stills._encode_clip("in.mp4", info, 0, 4, {}, tmp_path / "c.mkv", "sample encode")


def test_a_video_that_stops_early_is_named(clip, tmp_path):
    _root, path = clip
    short = tmp_path / "short.mkv"  # 6 s of video under 20 s of sound, with one keyframe
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-t", "6", "-i", str(path), "-i", str(path), "-map", "0:v", "-map", "1:a",
                    "-c:v", "libx264", "-preset", "ultrafast", "-g", "999", "-c:a", "copy", str(short)], check=True)
    s = {"encoder": "libx264", "quality": 30}
    with pytest.raises(RuntimeError, match=r"the video stops at 0:05 but the file runs 0:20"):
        ff.stills._encode_clip(short, ff.probe(short), 12.0, 4.0, s, tmp_path / "c.mkv", "sample encode")
    ff.stills._encode_clip(short, ff.probe(short), 5.0, 0.5, s, tmp_path / "c.mkv", "sample encode")  # long after its one keyframe
    still = tmp_path / "still.mkv"  # a picture at 0 s and the next at 15 s: it hasn't stopped at 5 s
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(path), "-vf", "select=eq(n\\,0)+gte(t\\,15)", "-fps_mode", "passthrough",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "copy", str(still)], check=True)
    ff.stills._check_video_goes_on(still, ff.probe(still), 5.0, 4.0)


def test_a_failed_check_encodes_once_more_on_cpu_decode(clip, tmp_path, monkeypatch):
    _media(clip, tmp_path, monkeypatch)
    main = _fresh_main()
    decodes, always = [], []
    def encode(src, dst, *a, gpu_decode=True, **k):
        decodes.append(gpu_decode)
        ff.options.GPU_DECODE = False  # turned off in Settings while it runs: it still gets its CPU try
        dst.write_bytes(b"x")
        return 1
    def check(*_a):
        if decodes[-1] or always:
            raise RuntimeError("the output has 9 frames, the source 10")
        return []
    monkeypatch.setattr(ff, "encode", encode)
    monkeypatch.setattr(ff, "check_output", check)
    monkeypatch.setattr(ff, "verify", lambda *a: None)
    monkeypatch.setattr(ff, "quick_info", lambda path: {"duration": 1.0})
    monkeypatch.setattr(ff.options, "GPU_DECODE", True)
    monkeypatch.setattr(main.worker, "_check_size", lambda *a: None)
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        job = {"paths": ["Show/S01/ep1.mkv"], "encoder": "libx264", "quality": 30, "delete_bad_output": True}
        for want in ("done", "failed"):
            c.post("/api/jobs", json=job)
            js = _poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] not in ("queued", "running"))
            assert js[-1]["state"] == want and decodes == [True, False], js
            (main.library.MEDIA_ROOT / js[-1]["dst"]).unlink(missing_ok=True)
            decodes.clear()
            always.append(True)
            ff.options.GPU_DECODE = True


def test_turning_deinterlace_off_never_fails_a_running_job(tmp_path, monkeypatch):
    main = _app(tmp_path, monkeypatch, LOGIN="off")
    src = main.library.MEDIA_ROOT / "Show" / "a.mkv"
    src.write_bytes(b"x")
    monkeypatch.setattr(ff, "probe", lambda _p: {**HDR_INFO, "hdr": False, "size": 1, "interlaced": True, "tagged": False, "remuxed": False})
    monkeypatch.setattr(ff.options, "DEINTERLACE", True)
    seen = []
    def check_size(_job, _src, _info):
        ff.options.DEINTERLACE = False  # turned off in Settings just after the job started
    def encode(_src, _dst, settings, info, **_k):
        seen.append(ff.video_args(settings, info))  # raises when it's refused
        raise ff.Outgrown("far enough")
    monkeypatch.setattr(main.worker, "_check_size", check_size)
    monkeypatch.setattr(ff, "encode", encode)
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        c.post("/api/queue", json={"deinterlace": True})
        c.post("/api/jobs", json={"paths": ["Show/a.mkv"], "encoder": "libx264", "quality": 30})
        j = _poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] not in ("queued", "running"))[-1]
        assert seen and j["state"] == "skipped" and j["settings"]["deinterlace"], j


def test_values_that_change_while_running_are_never_copied():
    """from .options import GPU_DECODE keeps the value it had then. Read these through their file: options.GPU_DECODE."""
    trees = {p: ast.parse(p.read_text()) for p in Path(ff.__file__).parents[1].rglob("*.py")}
    names = {t.id for p, tree in trees.items() if p.stem == "options" for t in ast.walk(tree)
             if isinstance(t, ast.Name) and isinstance(t.ctx, ast.Store)}
    names |= {x for tree in trees.values() for n in ast.walk(tree) if isinstance(n, ast.Global) for x in n.names}
    assert {"GPU_DECODE", "_ids"} <= names
    copied = [f"{p.name}: {a.name}" for p, tree in trees.items() for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
              for a in n.names if a.name in names]
    assert not copied


def test_length_of_a_file_that_does_not_state_it(tmp_path):
    src = tmp_path / "live.mkv"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25", "-t", 3, "-c:v", "libx264", "-live", 1, src)
    assert "duration" not in json.loads(ff.encoders.run(["ffprobe", "-v", "error", "-show_format", "-of", "json", str(src)]).stdout)["format"]
    assert abs(ff.probe(src)["duration"] - 3) < 0.1 and abs(ff.quick_info(src)["duration"] - 3) < 0.1


def test_audio_retry_settings_and_audio_only_errors():
    info = {"audio": [{"index": 1, "codec": "mp3", "bitrate": 160_000, "lang": None, "channels": 2},
                      {"index": 2, "codec": "aac", "bitrate": None, "lang": None, "channels": 2}], "subs": []}
    s = {"encoder": "libx264", "audio": {"mode": "copy", "kbps": 128, "langs": []}}
    assert ff.audio_retry_settings(s, info, "opus")["audio"] == {"mode": "opus", "kbps": 128, "langs": []}  # 160: 128 wins the tie
    info["audio"][1]["bitrate"] = 224_000  # the highest kept track sets it
    assert ff.audio_retry_settings(s, info, "aac")["audio"]["kbps"] == 192
    info["audio"][0]["bitrate"] = info["audio"][1]["bitrate"] = None  # unknown: the page's default
    assert ff.audio_retry_settings({"encoder": "libx264", "audio": None}, info, "aac")["audio"]["kbps"] == 192
    # a damaged MP3 track's error, as the check logged it; then AAC, DTS (decoder "dca"), and ones the audio can't fix
    assert ff.encoding._audio_only("[mp3float @ 0x561bc5bd2580] Header missing\n[aist#0:1/mp3 @ 0x55c8b843cf80] "
                          "[dec:mp3float @ 0x55c8b843e800] Error submitting packet to decoder: Invalid data")
    assert ff.encoding._audio_only("[aac @ 0x5] Number of bands (20) exceeds limit (14).")
    assert ff.encoding._audio_only("[dca @ 0x5] Invalid frame size")
    assert not ff.encoding._audio_only("[h264 @ 0x5] error while decoding MB 3 4\n[mp3float @ 0x5] Header missing")
    assert not ff.encoding._audio_only("[matroska,webm @ 0x5] Read error")
    assert not ff.encoding._audio_only("ffmpeg exited 1")


def test_damaged_audio_retries_with_chosen_codec(clip, tmp_path, monkeypatch):
    _media(clip, tmp_path, monkeypatch)
    main = _fresh_main()
    audio = []
    def encode(src, dst, settings, *a, **k):
        audio.append(settings["audio"]["mode"])
        dst.write_bytes(b"x")
        return 1
    def verify(path, *a):
        if audio[-1] == "copy":
            raise ff.AudioBroken("the output doesn't decode cleanly: [mp3float @ 0x5] Header missing")
    monkeypatch.setattr(ff, "encode", encode)
    monkeypatch.setattr(ff, "verify", verify)
    monkeypatch.setattr(ff, "check_output", lambda *a: [])  # the fake encode is one byte
    monkeypatch.setattr(ff, "quick_info", lambda path: {"duration": 1.0})
    monkeypatch.setattr(main.worker, "_check_size", lambda *a: None)
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        assert c.get("/api/queue").json()["audio_retry"] is None  # off by default
        job = {"paths": ["Show/S01/ep1.mkv"], "encoder": "libx264", "quality": 30, "delete_bad_output": True}
        c.post("/api/jobs", json=job)
        js = _poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] not in ("queued", "running"))
        assert js[-1]["state"] == "failed" and audio == ["copy"], js
        assert c.post("/api/queue", json={"audio_retry": "opus"}).json()["audio_retry"] == "opus"
        c.post("/api/jobs", json=job)
        js = _poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] not in ("queued", "running"))
        assert js[-1]["state"] == "done" and audio == ["copy", "copy", "opus"], js
        assert js[-1]["settings"]["audio"]["mode"] == "opus"
        assert c.post("/api/queue", json={"audio_retry": "off"}).json()["audio_retry"] is None


def test_watch_only_leaves_current_files(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    s01 = root / "Show" / "S01"
    main = _fresh_main()
    from fastapi.testclient import TestClient
    job = {"paths": ["Show"], "encoder": "libx264", "quality": 30, "preset": "veryfast"}
    with TestClient(main.app) as c:
        _login(c)
        c.post("/api/queue", json={"paused": True})
        assert "watch_only" in c.get("/api/capabilities").json()["features"]
        assert c.post("/api/watches", json={**job, "encoder": "nope", "watch_only": True}).status_code == 400
        r = c.post("/api/watches", json={**job, "watch_only": True}).json()
        assert r["added"] == [] and not main.queue.jobs and "watch_only" not in r["watch"]["request"]
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(clip[1]), "-c", "copy", str(s01 / "ep2.mkv")], check=True)
        old = time.time() - 3600
        os.utime(s01 / "ep2.mkv", (old, old))
        main.watch._watch_pass()  # only the new file
        assert [j["src"] for j in main.queue.jobs] == ["Show/S01/ep2.mkv"]


def test_stopped_watch_waits_until_started(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    main = _fresh_main()
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        c.post("/api/queue", json={"paused": True})
        w = c.post("/api/watches", json={"paths": ["Show"], "encoder": "libx264", "quality": 30, "watch_only": True}).json()["watch"]
        assert w["paused"] is False
        assert c.post(f"/api/watches/{w['id']}", json={"paused": True}).json()["paused"] is True
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(clip[1]), "-c", "copy", str(root / "Show" / "S01" / "ep2.mkv")], check=True)
        old = time.time() - 3600
        os.utime(root / "Show" / "S01" / "ep2.mkv", (old, old))
        main.watch._watch_pass()
        assert not main.queue.jobs and c.get("/api/watches").json()[0]["last_check"] is None  # stopped: not even checked
        assert c.post(f"/api/watches/{w['id']}", json={"paused": False}).json()["paused"] is False
        main.watch._watch_pass()  # started again: what arrived meanwhile is queued
        assert [j["src"] for j in main.queue.jobs] == ["Show/S01/ep2.mkv"]
        assert c.post("/api/watches/999", json={"paused": True}).status_code == 404
        assert c.delete(f"/api/watches/{w['id']}").json() == {"ok": True} and not c.get("/api/watches").json()


def _ffmpeg(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *map(str, args)], check=True)


def test_check_output_catches_what_decodes_fine(clip, tmp_path):
    _, src = clip
    meta = tmp_path / "chapters.txt"
    meta.write_text(";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=8000\ntitle=One\n"
                    "[CHAPTER]\nTIMEBASE=1/1000\nSTART=8000\nEND=20000\ntitle=Two\n")
    with_ch = tmp_path / "ch.mkv"
    _ffmpeg("-i", src, "-i", meta, "-map", "0", "-map_chapters", 1, "-c", "copy", with_ch)
    info = ff.probe(with_ch)
    assert info["chapters"] == [0.0, 8.0] and info["attachments"] == 0
    s = {"encoder": "libx264", "quality": 30, "preset": "veryfast", "audio": {"mode": "copy"}}
    out = tmp_path / "out.mkv"
    ff.encode(with_ch, out, s, info, lambda f: None, lambda p: None)
    keys = ff.check_output(with_ch, info, out, s)  # the real encode keeps everything
    assert keys and keys[0] == (keys[0][0], 0.0)
    ff.verify(out, info["duration"], False, keys)
    ff.verify(out, info["duration"], True, keys)
    bad = tmp_path / "bad.mkv"
    _ffmpeg("-i", out, "-map", "0", "-map_chapters", -1, "-c", "copy", bad)
    with pytest.raises(RuntimeError, match="0 chapters"):
        ff.check_output(with_ch, info, bad, s)
    _ffmpeg("-i", out, "-map", "0:v", "-c", "copy", bad)
    with pytest.raises(RuntimeError, match="0 audio"):
        ff.check_output(with_ch, info, bad, s)
    _ffmpeg("-i", with_ch, "-map", "0", "-vf", "select='not(eq(n\\,30))'", "-fps_mode", "passthrough",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "copy", bad)
    with pytest.raises(RuntimeError, match="479 frames, the source 480"):  # one frame dropped
        ff.check_output(with_ch, info, bad, s)
    with pytest.raises(RuntimeError, match="planned 10-bit"):  # a 10-bit source written as 8-bit
        ff.check_output(with_ch, {**info, "ten_bit": True}, out, {**s, "encoder": "libx265"})


def test_check_output_passes_a_late_start_and_packets_without_pictures(tmp_path):
    s = {"encoder": "libx264", "quality": 30, "preset": "ultrafast", "audio": {"mode": "copy"}}
    meta = tmp_path / "chapters.txt"
    meta.write_text(";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=1000\n"
                    "[CHAPTER]\nTIMEBASE=1/1000\nSTART=1000\nEND=4000\n")
    late = tmp_path / "late.mkv"  # starts at 0.005 s, as many Blu-ray remuxes do; the encode starts at 0
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-i", meta, "-map", "0", "-map_chapters", 1,
            "-t", 4, "-c:v", "libx264", "-g", 48, "-output_ts_offset", 0.005, late)
    cut = tmp_path / "cut.mp4"  # cut between keyframes: the packets before the cut are kept but discarded
    _ffmpeg("-ss", 1.5, "-i", late, "-map_chapters", -1, "-c", "copy", cut)
    for src in (late, cut):
        info = ff.probe(src)
        out = tmp_path / f"{src.stem}.out.mkv"
        ff.encode(src, out, s, info, lambda f: None, lambda p: None)
        ff.check_output(src, info, out, s)
    assert ff.probe(late)["start"] == 0.005


def test_timing_passes_frames_closer_than_the_output_clock(tmp_path):
    # frames 10-12 come 1 and 2 microseconds after frame 9: an MKV's millisecond clock shows all four at one time
    src, out = tmp_path / "close.mp4", tmp_path / "close.out.mkv"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25", "-t", 2, "-vf",
            "settb=1/1000000,setpts='if(between(N,10,12),360000+N-9,N*40000)'", "-fps_mode", "passthrough",
            "-enc_time_base", "1:1000000", "-c:v", "libx264", "-bf", 0, "-video_track_timescale", 1000000, src)
    s = {"encoder": "libx264", "quality": 30, "preset": "ultrafast", "audio": None}
    info = ff.probe(src)
    ff.encode(src, out, s, info, lambda f: None, lambda p: None)
    ff.encoding.check_timing(src, info, out)
    # frames given one time that the source shows apart still fail
    bad = tmp_path / "bad.mkv"
    _ffmpeg("-i", src, "-vf", "setpts='if(eq(N,30),PREV_OUTPTS,PTS)'", "-fps_mode", "passthrough",
            "-enc_time_base", "1:1000000", "-c:v", "libx264", "-bf", 0, bad)
    with pytest.raises(RuntimeError):
        ff.encoding.check_timing(src, info, bad)


def test_verify_fails_a_keyframe_players_cant_start_from(tmp_path):
    # open GOP: the keyframes between the forced IDRs are recovery points that need the frames before them
    og = tmp_path / "og.mkv"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", 10, "-c:v", "libx264", "-x264-params",
            "open-gop=1:keyint=24:min-keyint=24:scenecut=0", "-forced-idr", 1, "-force_key_frames",
            "expr:gte(t,n_forced*5)", og)
    with pytest.raises(RuntimeError, match="as after a seek"):
        ff.verify(og, 10.0)


def test_tonemapped_encode_is_sdr_without_hdr10_metadata(clip, tmp_path, monkeypatch):
    monkeypatch.setattr(ff.options, "TONEMAP", {"name": "cpu", "label": "CPU", "fps4k": 24.0})
    hdr = tmp_path / "hdr.mkv"
    _ffmpeg("-i", clip[1], "-t", 4, "-an", "-c:v", "libx265", "-crf", 20, "-preset", "ultrafast",
            "-pix_fmt", "yuv420p10le", "-x265-params", "log-level=error:hdr10=1:colorprim=bt2020:transfer=smpte2084:"
            "colormatrix=bt2020nc:master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)"
            "L(10000000,1):max-cll=1000,400", hdr)
    info = ff.probe(hdr)
    assert info["hdr"] and ff.encoding._hdr10_data(hdr, "0") == set(ff.encoding._HDR10)
    s = {"encoder": "libx265", "quality": 30, "preset": "ultrafast", "audio": None}
    keep, sdr = tmp_path / "keep.mkv", tmp_path / "sdr.mkv"
    ff.encode(hdr, keep, s, info, lambda f: None, lambda p: None)
    ff.check_output(hdr, info, keep, s)  # HDR kept: tags and HDR10 metadata carried over
    tm = {**s, "tonemap": True}
    assert ff.settings_key(tm) != ff.settings_key(s)
    ff.encode(hdr, sdr, tm, info, lambda f: None, lambda p: None)
    ff.check_output(hdr, info, sdr, tm)
    out = ff.probe(sdr)
    assert not out["hdr"] and out["color"]["color_transfer"] == "bt709" and not ff.encoding._hdr10_data(sdr, "v:0")
    with pytest.raises(RuntimeError, match="colours"):  # an HDR encode where SDR was planned
        ff.check_output(hdr, info, keep, tm)
    with pytest.raises(RuntimeError, match="colours"):
        ff.check_output(hdr, info, sdr, s)
    # scored against the source through the same tonemapper: close to the untonemapped HDR encode's score
    size = (info["width"], info["height"])
    clip_out = tmp_path / "clip.mkv"
    ff.stills._atomic_ffmpeg(clip_out, ff.stills._clip_cmd(hdr, info, 0.0, 3.0, tm, clip_out), "encode")
    assert ff.quality.vmaf(hdr, info, 0.0, 3.0, clip_out, size, tonemap=True) > 80


def _fake_encode(main, monkeypatch, size, then=None):
    def encode(src, dst, *a, **k):
        dst.write_bytes(b"x" * size)
        if then:
            then(src)
        return size
    monkeypatch.setattr(ff, "encode", encode)
    monkeypatch.setattr(ff, "check_output", lambda *a: [])
    monkeypatch.setattr(ff, "verify", lambda *a: None)
    monkeypatch.setattr(ff, "quick_info", lambda _p: {"duration": 20})  # the fake encode isn't a video
    monkeypatch.setattr(main.worker, "_check_size", lambda *a: None)


def test_bigger_encode_never_replaces_the_original(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    main = _fresh_main()
    src, dst = root / "Show" / "S01" / "ep1.mkv", root / "Show" / "S01" / "ep1-encoded.mkv"
    _fake_encode(main, monkeypatch, src.stat().st_size + 1)
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        job = {"paths": ["Show/S01/ep1.mkv"], "encoder": "libx264", "quality": 30, "delete_original": True}
        c.post("/api/jobs", json=job)  # deleted by default
        js = _poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] not in ("queued", "running"))
        assert js[-1]["state"] == "skipped" and "bigger" in js[-1]["error"] and not js[-1]["original_deleted"], js[-1]
        assert src.exists() and not dst.exists()
        assert c.get("/api/totals").json()["before"] == 0  # nothing saved, nothing counted
        c.post("/api/jobs", json={**job, "delete_bigger": False})  # kept, and so is the original
        js = _poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] not in ("queued", "running"))
        assert js[-1]["state"] == "done" and "original kept" in js[-1]["error"] and not js[-1]["original_deleted"]
        assert src.exists() and dst.exists()


def test_original_changed_during_encode_is_kept(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    main = _fresh_main()
    src = root / "Show" / "S01" / "ep1.mkv"
    _fake_encode(main, monkeypatch, 100, then=lambda p: p.open("ab").write(b"new"))  # an upgrade, a tagger
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        c.post("/api/jobs", json={"paths": ["Show/S01/ep1.mkv"], "encoder": "libx264", "quality": 30,
                                  "delete_original": True})
        js = _poll(lambda: c.get("/api/jobs").json(), lambda js: js[-1]["state"] not in ("queued", "running"))
        assert "changed while it was being encoded" in js[-1]["error"] and not js[-1]["original_deleted"], js[-1]
        assert src.exists()
        assert c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264", "tonemap": True}).status_code == (
            200 if ff.options.TONEMAP else 400)


# ---------- backend review fixes ----------

def _fake_scores(monkeypatch, score):
    """Make ff.score cheap: score(quality, clip number) instead of an encode and VMAF. Returns the clips it scored."""
    done = []
    monkeypatch.setattr(ff.stills, "_clip_cmd", lambda _src, _info, start, _secs, settings, _out: [settings["quality"], start])
    monkeypatch.setattr(ff.stills, "_atomic_ffmpeg", lambda out, args, _what: (done.append(args), out.write_bytes(b"x")))
    monkeypatch.setattr(ff.quality, "vmaf", lambda *_a: score(done[-1][0], int(done[-1][1] // 20)))
    return done


FAKE_INFO = {"duration": 100, "width": 640, "height": 480, "hdr": False, "audio_bytes": 0, "audio": [], "video_index": 0, "start": 0.0}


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


@pytest.mark.parametrize("ext,seconds", [("mkv", 5), ("mp4", 5), ("mkv", 220)])  # 220 s: verify samples it
def test_encode_keeps_cover_art(tmp_path, ext, seconds):
    cover, plain, src, out = tmp_path / "cover.png", tmp_path / "plain.mkv", tmp_path / f"src.{ext}", tmp_path / "out.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=red:size=60x90", "-frames:v", 1, cover)
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=160x120:rate=5", "-f", "lavfi", "-i", "sine", "-t", seconds,
            "-c:v", "libx264", "-c:a", "aac", plain)
    if ext == "mkv":
        font = tmp_path / "a.ttf"
        font.write_bytes(b"font")
        _ffmpeg("-i", plain, "-c", "copy", "-attach", font, "-metadata:s:t:0", "mimetype=font/ttf",
                "-attach", cover, "-metadata:s:t:1", "mimetype=image/png", "-metadata:s:t:1", "filename=small_cover.png", src)
    else:
        _ffmpeg("-i", plain, "-i", cover, "-map", 0, "-map", 1, "-c", "copy", "-disposition:v:1", "attached_pic", src)
    s = {"encoder": "libx264", "quality": 30, "preset": "ultrafast", "audio": None}
    info = ff.probe(src)
    assert len(info["covers"]) == 1 and info["attachments"] == (ext == "mkv")
    ff.encode(src, out, s, info, lambda f: None, lambda p: None)
    ff.verify(out, info["duration"], keys=ff.check_output(src, info, out, s))
    got = ff.probe(out)
    assert [c["name"] for c in got["covers"]] == ["small_cover.png" if ext == "mkv" else "cover.png"]
    assert got["attachments"] == info["attachments"]
    (tmp_path / "x").mkdir()
    assert ff.encoding.save_covers(out, got, tmp_path / "x")[0].read_bytes() == cover.read_bytes()
    ff.encode(src, out, s, {**info, "covers": []}, lambda f: None, lambda p: None)
    with pytest.raises(RuntimeError, match="attachment"):  # a lost cover is reported
        ff.check_output(src, info, out, s)


def test_copied_bluray_pcm_becomes_flac(tmp_path):
    src, out = tmp_path / "a.m2ts", tmp_path / "out.mkv"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=160x120:rate=25", "-f", "lavfi", "-i", "anoisesrc=r=48000:a=0.3", "-t", 2,
            "-map", 0, "-map", 1, "-map", 1, "-c:v", "libx264", "-c:a:0", "ac3", "-c:a:1", "pcm_bluray", "-sample_fmt:a:1", "s32",
            "-ac", 2, src)
    s, info = {"encoder": "libx264", "quality": 30, "preset": "ultrafast", "audio": {"mode": "copy"}}, ff.probe(src)
    ff.encode(src, out, s, info, lambda f: None, lambda p: None)
    assert [a["codec"] for a in ff.probe(out)["audio"]] == ["ac3", "flac"]
    def samples(p):
        return ff.encoders.run(["ffmpeg", "-v", "error", "-i", str(p), "-map", "0:a:1", "-c:a", "pcm_s32le", "-f", "md5", "-"]).stdout
    assert samples(src) == samples(out) != ""


def test_videos_under_skips_hidden_and_follows_file_links(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIA_ROOT", str(tmp_path))
    monkeypatch.setenv("LIBRARIES", "")
    main = _fresh_main()
    d = tmp_path / "Lib"
    for f in ("b/2.MKV", "b c/1.mp4", ".hidden/x.mkv", "b/.y.mkv", "b/notes.txt", "a-encoded.mkv"):
        (d / f).parent.mkdir(parents=True, exist_ok=True)
        (d / f).write_bytes(b"x")
    (d / "a-link").symlink_to(d / "b c" / "1.mp4")  # no video ending of its own
    (d / "loop.mkv").symlink_to(d / "loop.mkv")
    (d / "gone.mkv").symlink_to(d / "nothing.mkv")
    (d / "dir").symlink_to(d / "b")
    assert main.library._videos_under(d) == [d / "b c" / "1.mp4", d / "b" / "2.MKV"]
    assert main.worker._symlinks_to({d / "b c" / "1.mp4"}) == [(d / "a-link", d / "b c" / "1.mp4")]


def test_a_restored_file_never_stops_the_trash_cleanup(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIA_ROOT", str(tmp_path))
    monkeypatch.setenv("CACHE_ROOT", str(tmp_path / "cache"))
    main = _fresh_main()
    kept = tmp_path / main.library.TRASH_DIR / "1-1" / "x.mkv"
    kept.parent.mkdir(parents=True)
    main.queue.trash[:] = [{"job_id": 1, "src": "x.mkv", "path": main.library.rel(kept), "until": 0}]
    monkeypatch.setattr(main.queue, "_tidy", lambda _d: main.queue.trash.clear())  # Restore takes the entry out mid-purge
    main.queue.purge_trash()
    # and a failed prune still lets the trash be purged
    ran = []
    def stop(_s):
        raise KeyboardInterrupt
    def prune_cache():
        raise FileNotFoundError("vanished")
    monkeypatch.setattr(main, "prune_cache", prune_cache)
    monkeypatch.setattr(main.queue, "purge_trash", lambda: ran.append(1))
    monkeypatch.setattr(main.time, "sleep", stop)
    with pytest.raises(KeyboardInterrupt):
        main._prune_loop()
    assert ran == [1]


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


def test_an_avi_longer_than_its_header_says_is_checked_and_replaced(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    src = root / "Movies" / "short.avi"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25", "-t", 24, "-c:v", "mpeg4", "-q:v", 2, src)
    data = bytearray(src.read_bytes())
    for at in (data.index(b"avih") + 24, data.index(b"strh") + 40):  # the frame counts: 10 s of the 24
        data[at:at + 4] = (250).to_bytes(4, "little")
    src.write_bytes(data)
    assert ff.probe(src)["duration"] == 10
    main = _fresh_main()
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        # its encode has a keyframe at 20 s, past the header's end, which is checked as after a seek
        c.post("/api/jobs", json={"paths": ["Movies/short.avi"], "encoder": "libx264", "quality": 30,
                                  "delete_original": True, "delete_bad_output": True})
        j = _poll(lambda: c.get("/api/jobs").json()[0], lambda j: j["state"] not in ("queued", "running"))
        assert (j["state"], j["error"], j["original_deleted"]) == ("done", None, True)
        assert ff.probe(root / j["dst"])["duration"] == 24


def test_a_source_replaced_before_a_resumed_check_is_kept(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    src, dst = _checking_job(root, tmp_path / "cache")
    main = _fresh_main()
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        os.utime(src, (1, 1))  # same pictures, so the check passes, but another file
        c.post("/api/queue", json={"paused": False})
        j = _poll(lambda: c.get("/api/jobs").json()[0], lambda j: j["state"] not in ("queued", "running"))
        assert j["state"] == "done" and "changed while it was being encoded" in j["error"]
        assert src.exists() and dst.exists() and not j["original_deleted"]


def test_ffmpeg_breaking_mid_check_keeps_the_encode_and_late_cancel_is_refused(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    src, dst = _checking_job(root, tmp_path / "cache", phase="replacing")  # restarted even later: checked again too
    main = _fresh_main()
    from fastapi.testclient import TestClient
    real = ff.check_output
    def broken(*_a):
        raise ff.ToolBroken("ffmpeg can't start: symbol lookup error")
    monkeypatch.setattr(ff, "check_output", broken)
    replacing, go = threading.Event(), threading.Event()
    links = main.worker._symlinks_to
    monkeypatch.setattr(main.worker, "_symlinks_to", lambda t: (replacing.set(), go.wait(30), links(t))[2])
    with TestClient(main.app) as c:
        _login(c)
        c.post("/api/queue", json={"paused": False})
        q = _poll(lambda: c.get("/api/queue").json(), lambda q: q["paused"] and q["reason"])
        assert "symbol lookup error" in q["reason"]
        assert c.get("/api/jobs").json()[0]["state"] == "queued" and dst.exists() and src.exists()
        monkeypatch.setattr(ff, "check_output", real)
        c.post("/api/queue", json={"paused": False})
        assert replacing.wait(60)
        assert c.delete("/api/jobs/1").status_code == 409  # the original is about to go
        assert c.post("/api/jobs/1/pause", json={"on": True}).status_code == 409
        go.set()
        j = _poll(lambda: c.get("/api/jobs").json()[0], lambda j: j["state"] not in ("queued", "running"))
        assert (j["state"], j["error"], j["original_deleted"]) == ("done", None, True) and dst.exists()


def test_a_source_replaced_while_queued_is_judged_by_its_new_size(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    main = _fresh_main()
    src = root / "Show" / "S01" / "ep1.mkv"
    small = tmp_path / "small.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(src), "-t", "1", "-c", "copy", str(small)], check=True)
    new = small.stat().st_size
    assert new + 1 < src.stat().st_size
    _fake_encode(main, monkeypatch, new + 1)  # smaller than the file that was queued, bigger than the one there now
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        c.post("/api/queue", json={"paused": True})
        c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264", "quality": 30, "delete_original": True})
        shutil.copy(small, src)
        c.post("/api/queue", json={"paused": False})
        j = _poll(lambda: c.get("/api/jobs").json()[0], lambda j: j["state"] not in ("queued", "running"))
    assert (j["state"], j["size_in"], j["original_deleted"]) == ("skipped", new, False) and src.stat().st_size == new, j


def test_cancelling_a_check_starts_the_next_job(clip, tmp_path, monkeypatch):
    root = _media(clip, tmp_path, monkeypatch)
    shutil.copy(clip[1], root / "Show" / "S01" / "ep2.mkv")
    main = _fresh_main()
    _fake_encode(main, monkeypatch, 100)
    go = threading.Event()
    monkeypatch.setattr(ff, "verify", lambda *_a: go.wait(60))  # a long Thorough check
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264", "quality": 30})
        try:
            _poll(lambda: c.get("/api/jobs").json()[0], lambda j: j["phase"] == "verifying")
            c.delete("/api/jobs/1")
            _poll(lambda: c.get("/api/jobs").json()[1], lambda j: j["state"] == "running")  # the old check still runs
        finally:
            go.set()


def test_trash_is_recorded_before_the_move(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIA_ROOT", str(tmp_path / "m"))
    monkeypatch.setenv("CACHE_ROOT", str(tmp_path / "cache"))
    main = _fresh_main()
    src = main.library.MEDIA_ROOT / "Movies" / "a.mkv"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"x")
    job = {"id": 1, "src": "Movies/a.mkv", "trashed_until": None}
    (main.library.MEDIA_ROOT / main.library.TRASH_DIR).write_bytes(b"")  # a file in the way: the move fails and nothing is recorded
    with pytest.raises(RuntimeError, match="couldn't move it"):
        main.worker._to_trash(job, src)
    assert src.exists() and not main.queue.trash and job["trashed_until"] is None
    (main.library.MEDIA_ROOT / main.library.TRASH_DIR).unlink()
    monkeypatch.setattr(ff, "sync", lambda _p: (_ for _ in ()).throw(KeyboardInterrupt))  # killed right after the move
    with pytest.raises(KeyboardInterrupt):
        main.worker._to_trash(job, src)
    saved = json.loads(main.library.TRASH_FILE.read_text())
    assert not src.exists() and (main.library.MEDIA_ROOT / saved[0]["path"]).read_bytes() == b"x"


def test_interlaced_videos_are_refused_unless_deinterlaced(tmp_path, monkeypatch):
    def make(name, *args):
        subprocess.run(["ffmpeg", "-v", "error", *args, str(tmp_path / name)], check=True)
        return ff.probe(tmp_path / name)
    lavfi = ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25", "-t", "2"]
    plain = make("plain.mp4", *lavfi, "-c:v", "libx264", "-pix_fmt", "yuv420p")
    mpeg2 = ["-c:v", "mpeg2video", "-q:v", "3", "-flags", "+ildct+ilme"]
    # two moments woven into each frame, as an interlaced camera films
    interlaced = make("interlaced.ts", *lavfi, "-vf", "scroll=h=0.02,tinterlace=interleave_top,setfield=tff", *mpeg2)
    unflagged = make("unflagged.ts", *lavfi, "-vf", "scroll=h=0.02,tinterlace=interleave_top,setfield=prog",
                     "-c:v", "mpeg2video", "-q:v", "3")
    clean = make("clean.ts", *lavfi, "-vf", "setfield=tff", *mpeg2)  # flagged, but no comb lines
    s = {"encoder": "libx264", "quality": 24, "preset": "medium"}
    assert ff.video_args(s, plain) and ff.video_args(s, clean)
    for info, why in ((interlaced, "interlaced"), (unflagged, "interlaced")):
        with pytest.raises(ValueError, match=why):
            ff.video_args(s, info)
    assert ff.settings_key(s, plain) == ff.settings_key(s) != ff.settings_key(s, interlaced)
    monkeypatch.setattr(ff.options, "DEINTERLACE", True)  # turned on in Settings
    assert ff.commands.DEINT not in str(ff.video_args(s, plain)) and ff.commands.DEINT not in str(ff.video_args(s, clean))
    for name, info in (("interlaced", interlaced), ("unflagged", unflagged)):
        src, out = tmp_path / f"{name}.ts", tmp_path / f"{name}.mkv"
        ff.encode(src, out, {**s, "audio": {"mode": "copy"}}, info, on_progress=lambda *a: None, set_proc=lambda p: None)
        assert not ff.probing._combed(out, 0, 1)
        ff.encoding.check_timing(src, info, out)  # every frame kept, at its time
        # the reference is deinterlaced too: against the combed source this scores far lower
        clip = tmp_path / f"{name}_clip.mkv"
        subprocess.run(ff.stills._clip_cmd(src, info, 0, 1, s, clip), check=True)
        assert ff.quality.vmaf(src, info, 0, 1, clip, (320, 240)) > ff.quality.vmaf(src, {**info, "interlaced": False}, 0, 1, clip, (320, 240)) + 5


def test_frames_timed_before_the_files_start_are_kept(tmp_path):
    """A DVD rip cut at an open GOP: its first packet, which sets the file's start, is shown after the next two."""
    whole, src, out = tmp_path / "whole.mkv", tmp_path / "src.mkv", tmp_path / "out.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25", "-t", "4", "-c:v",
                    "mpeg2video", "-bf", "2", "-g", "12", str(whole)], check=True)
    key = [p for p in ff.encoding._packets(whole, "v:0")[0] if "K" in p["flags"]][2]
    shift = int(key["pts"]) - 80
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(whole), "-c", "copy", "-copyts", "-avoid_negative_ts", "disabled",
                    "-bsf:v", f"noise=drop=lt(pos\\,{key['pos']}),setts=pts=PTS-{shift}:dts=DTS-{shift}", str(src)],
                   check=True)
    data = bytearray(src.read_bytes())
    data[data.index(b"\0\0\1\xb8") + 7] |= 0x40  # closed GOP, as on the discs: the decoder shows those two frames
    src.write_bytes(data)
    info = ff.probe(src)
    pts = [int(p["pts"]) for p in ff.encoding._packets(src, "v:0")[0]]
    assert min(pts) < pts[0] == info["start"] * 1000  # the file really is one of these
    settings = {"encoder": "libx264", "quality": 30, "preset": "ultrafast", "audio": {"mode": "copy"}}
    ff.encode(src, out, settings, info, on_progress=lambda *a: None, set_proc=lambda p: None)
    assert len(ff.encoding._packets(out, "v:0")[0]) == len(pts)
    ff.encoding.check_timing(src, info, out)


# ---------- MP4, copies, rotation, trims, size limits ----------

@pytest.fixture(scope="module")
def phone(tmp_path_factory):
    """A 6 s upright phone clip: stored sideways with a rotation tag, AAC audio, and where it was filmed."""
    d = tmp_path_factory.mktemp("phone")
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:d=6,noise=alls=20:allf=t", "-f", "lavfi", "-i", "sine=d=6",
            "-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac", str(d / "flat.mov"))
    _ffmpeg("-display_rotation:v:0", "90", "-i", str(d / "flat.mov"), "-c", "copy", "-metadata", "location=+37.1-122.1/",
            str(d / "phone.mov"))
    return d / "phone.mov"


def _made(src, dst, settings, trim=None):
    """Encode and run every check; the output's probe."""
    s = {"quality": 30, "preset": "ultrafast", "audio": {"mode": "copy", "langs": []}, **settings}
    info = ff.trimmed(ff.probe(src), trim)
    ff.encode(src, dst, s, info, lambda _p: None, lambda _p: None)
    ff.verify(dst, ff.quick_info(dst)["duration"], keys=ff.check_output(src, info, dst, s))
    return ff.probe(dst)


@pytest.mark.parametrize("container", ["mkv", "mp4"])
def test_upright_phone_clips_encode_upright_and_copies_keep_the_tag(phone, tmp_path, container):
    info = ff.probe(phone)
    assert (info["width"], info["height"]) == (360, 640)
    assert not ff.gpu_decodes({"encoder": "libx264"}, info)  # the filter that turns it takes CPU frames
    out = _made(phone, tmp_path / f"e.{container}", {"encoder": "libx264", "container": container})
    assert (out["width"], out["height"], out["rotation"], out["tagged"]) == (360, 640, 0, True)
    out = _made(phone, tmp_path / f"c.{container}", {"encoder": "copy", "quality": 0, "container": container})
    assert out["rotation"] == info["rotation"] and out["remuxed"] and not out["tagged"]  # so it can still be encoded
    assert ff.commands.scaled_size({**info, "width": 1080, "height": 1920}, 1080) is None  # upright 1080p is 1080p
    assert ff.commands.scaled_size({**info, "width": 1080, "height": 1920}, 720) == (720, 1280)


def test_mp4_converts_what_it_cannot_hold_and_says_so(tmp_path):
    srt = tmp_path / "s.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nhi\n")
    src = tmp_path / "a.mkv"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:d=4", "-f", "lavfi", "-i", "sine=d=4", "-i", str(srt), "-map", "0",
            "-map", "1", "-map", "2", "-c:v", "libx264", "-c:a", "pcm_s16le", "-c:s", "ass", "-attach", str(srt),
            "-metadata:s:t", "mimetype=text/plain", str(src))
    s = {"encoder": "libx265", "container": "mp4"}
    out = _made(src, tmp_path / "a.mp4", s)
    assert [a["codec"] for a in out["audio"]] == ["aac"] and [x["codec"] for x in out["subs"]] == ["mov_text"]
    assert ff.mp4_losses(s, ff.probe(src)) == ["subtitle styling", "attached fonts", "pcm_s16le audio (converted to AAC)"]
    assert ff.mp4_losses({**s, "container": "mkv"}, ff.probe(src)) == []
    tag = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_tag_string", "-select_streams", "v", "-of",
                          "csv=p=0", str(tmp_path / "a.mp4")], capture_output=True, text=True, check=True).stdout.strip()
    assert tag == "hvc1"  # Apple players refuse hev1
    with pytest.raises(ValueError, match="can't hold vp8"):
        ff.video_args({"encoder": "copy", "container": "mp4"}, {**ff.probe(src), "video_codec": "vp8"})


@pytest.mark.parametrize("container", ["mkv", "mp4"])
def test_trim_keeps_exactly_its_frames(clip, phone, tmp_path, container):
    dst = tmp_path / f"t.{container}"
    out = _made(phone, dst, {"encoder": "libx264", "container": container}, [1.5, 4.0])
    assert out["duration"] == pytest.approx(2.5, abs=0.15)  # copied audio starts with the picture, not at a keyframe
    info = ff.trimmed(ff.probe(phone), [1.5, 4.5])  # the wrong part: caught
    with pytest.raises(RuntimeError, match="frames"):
        ff.encoding.check_timing(phone, info, dst)
    for bad in ([4, 3], [100, None]):
        with pytest.raises(ValueError, match="trim"):
            ff.trimmed(info, bad)
    with pytest.raises(ValueError, match="re-encoded"):
        ff.video_args({"encoder": "copy"}, info)


def test_size_limit_is_kept(phone, tmp_path):
    s = {"encoder": "libx264", "container": "mp4", "fit_bytes": 400_000, "preset": "medium"}
    _made(phone, tmp_path / "f.mp4", s)
    assert 250_000 < (tmp_path / "f.mp4").stat().st_size <= 400_000
    info = ff.probe(phone)
    small = ff.fit({**s, "fit_bytes": 120_000}, {**info, "width": 1920, "height": 1080})
    assert small["max_height"] < 480 and small["audio"]["stereo"]
    big = ff.fit({**s, "fit_bytes": 10**9}, info)  # no bloating: about the source's own bitrate
    assert big["video_kbps"] <= 1.5 * info["video_bitrate"] / 1000 + 1 and big["max_height"] is None
    with pytest.raises(ValueError, match="too small for 6 s"):
        ff.fit({**s, "fit_bytes": 20_000}, info)


def test_estimate_range_and_stopping_an_encode_that_outgrows(phone, tmp_path):
    e = ff.estimate([(100, 1), (110, 1), (90, 1)], HDR_INFO, {"mode": "opus", "kbps": 128})
    assert e["low"] < e["total"] < e["high"] and e["high"] - e["total"] == pytest.approx(ff.quality.RANGE * 10 / 3**0.5 * 100)
    assert ff.estimate([(100, 1)], HDR_INFO, None)["low"] is None
    dst, seen = tmp_path / "x.mkv", []
    s = {"encoder": "libx264", "quality": 5, "preset": "ultrafast", "audio": {"mode": "copy"}}
    long = tmp_path / "long.mkv"
    _ffmpeg("-stream_loop", "19", "-i", str(phone), "-c", "copy", str(long))
    with pytest.raises(ff.Outgrown, match="bigger"):
        ff.encode(long, dst, s, ff.probe(long), seen.append, lambda _p: None, stop_over=1_000_000)
    assert not list(tmp_path.glob("*x.mkv*")) and 0.5 <= seen[-1] < 0.95


def test_motion_clips_match_frame_for_frame(phone, tmp_path):
    info = ff.probe(phone)
    a = ff.motion(phone, info, 3.0, None, tmp_path)
    b = ff.motion(phone, info, 3.0, {"encoder": "libx264", "quality": 40, "preset": "ultrafast", "max_height": 240}, tmp_path)
    pa, pb = ff.probe(a), ff.probe(b)
    assert (pa["width"], pa["height"]) == (pb["width"], pb["height"]) == (360, 640)  # scaled back up, so they line up
    assert len(ff.encoding._packets(a, "v:0")[0]) == len(ff.encoding._packets(b, "v:0")[0]) == 120
    assert not list(tmp_path.rglob("*.mkv"))


# ---------- goals, quick convert, token, hook, no login ----------

def _app(tmp_path, monkeypatch, **env):
    for k, v in {"MEDIA_ROOT": tmp_path / "m", "LIBRARIES": "", "CACHE_ROOT": tmp_path / "cache", "APP_USER": "admin",
                 "APP_PASSWORD": "test", **env}.items():
        monkeypatch.setenv(k, str(v))
    (tmp_path / "m" / "Show").mkdir(parents=True, exist_ok=True)
    return _fresh_main()


def test_goal_settings(tmp_path, monkeypatch):
    main = _app(tmp_path, monkeypatch)
    main.library.available[:] = ["hevc_vaapi", "h264_vaapi", "libx264", "copy"]
    info = {"video_codec": "h264", "pix_fmt": "yuv420p", "width": 1920, "height": 1080, "interlaced": False, "hdr": False,
            "audio": [{"codec": "aac", "channels": 2}]}
    assert main.library.goal_settings("play", info) == {"container": "mp4", "audio": "copy", "encoder": "copy"}
    four_k = main.library.goal_settings("play", {**info, "width": 3840, "height": 2160, "audio": [{"codec": "dts", "channels": 6}]})
    assert four_k == {"container": "mp4", "audio": "aac", "kbps": 384, "encoder": "h264_vaapi", "max_height": 1080}
    assert main.library.goal_settings("play", {**info, "interlaced": True})["deinterlace"]
    assert main.library.goal_settings("small", info)["encoder"] == "hevc_vaapi"
    monkeypatch.setattr(ff.options, "TONEMAP", None)
    with pytest.raises(ValueError, match="tonemap"):
        main.library.goal_settings("play", {**info, "hdr": True, "pix_fmt": "yuv420p10le"})
    with pytest.raises(ValueError, match="vp8"):
        main.library.goal_settings("mp4", {**info, "video_codec": "vp8"})


def test_quick_convert_upload_to_download(phone, tmp_path, monkeypatch):
    main = _app(tmp_path, monkeypatch)
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        assert c.put("/api/quick?name=a.mov", content=b"x").status_code == 401
        _login(c)
        assert c.put("/api/quick?name=a.exe", content=b"x").status_code == 400
        r = c.put("/api/quick?name=a.mov", content=b"not a video")
        assert r.status_code == 400 and not list(main.library.QUICK_DIR.iterdir())  # nothing left behind
        with monkeypatch.context() as m:
            def hangs(_p):
                raise subprocess.TimeoutExpired("ffprobe", 60)
            m.setattr(main.quick, "load", hangs)
            with pytest.raises(subprocess.TimeoutExpired):
                c.put("/api/quick?name=a.mov", content=b"x")
        assert not list(main.library.QUICK_DIR.iterdir())
        path = c.put("/api/quick", params={"name": "../../My clip.MOV"}, content=phone.read_bytes()).json()["path"]
        assert re.fullmatch(r"@quick/[0-9a-f]{16}/_.._My clip.mov|@quick/[0-9a-f]{16}/[^/]*My clip.mov", path)
        assert main.library.media(path).resolve().parent.parent == main.library.QUICK_DIR
        assert c.get("/api/probe", params={"path": path}).json()["goals"]["play"]["encoder"] == "copy"
        for bad in ("@quick/../jobs.json", "@quick/../../etc/passwd", "@quick/"):
            assert c.get("/api/probe", params={"path": bad}).status_code == 403
        bad = c.post("/api/quick/convert", json={"path": path, "goal": "size", "size_mb": 0.01})
        assert bad.status_code == 400 and "too small" in bad.json()["detail"]
        c.post("/api/queue", json={"paused": True})  # the library's pause doesn't hold these
        ids = [c.post("/api/quick/convert", json={"path": path, **g}).json()["job"] for g in (
            {"goal": "play"}, {"goal": "size", "size_mb": 0.4, "start": 1, "end": 5})]
        jobs = [_poll(lambda i=i: c.get(f"/api/jobs/{i}").json(), lambda j: j["state"] in ("done", "failed", "skipped")) for i in ids]
        assert [j["state"] for j in jobs] == ["done", "done"], [j["error"] for j in jobs]
        r = c.get(f"/api/jobs/{ids[1]}/download")
        assert r.status_code == 200 and len(r.content) <= 400_000 and "My%20clip.mp4" in r.headers["content-disposition"]
        assert c.get(f"/api/jobs/{ids[0]}/download?inline=1", headers={"Range": "bytes=0-9"}).status_code == 206
        tags = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags", "-of", "json",
                               str(main.library.media(jobs[0]["dst"]))], capture_output=True, text=True, check=True).stdout
        assert "37.1" not in tags and "CODEC_CONVERTER" in tags  # where it was filmed isn't sent along
        assert c.get("/api/totals").json()["before"] == 0
        main.prune_cache(time.time() + 30 * 86400)
        assert main.library.media(path).exists()  # not a preview: only purge_quick may take it
        main.quick.purge_quick()
        assert main.library.media(path).exists()
        main.quick.purge_quick(time.time() + main.library.QUICK_HOURS * 3600 + 60)
        assert not main.library.media(path).exists() and c.get("/api/jobs").json() == []


def test_quick_jobs_take_the_next_free_slot_even_when_paused(tmp_path, monkeypatch):
    main = _app(tmp_path, monkeypatch, ENCODE_HOURS="", PARALLEL_JOBS="2")
    job = lambda i, state="queued", quick=False: {"id": i, "state": state, "quick": quick, "dst": str(i)}
    pick = lambda *js: (main.queue.jobs.__setitem__(slice(None), js), (main.worker._next_job() or {}).get("id"))[1]
    assert pick(job(1, "running"), job(2, "running"), job(3), job(4, quick=True)) is None  # no slot free
    assert pick(job(1, "running"), job(3), job(4, quick=True)) == 4  # the next one is its, wherever it is in line
    assert pick(job(1, "running", True), job(3)) == 3
    for stop in (lambda: main.queue.queue_state.update(paused=True), lambda: monkeypatch.setattr(main.worker, "_may_start", lambda: False)):
        stop()  # paused, then outside ENCODE_HOURS
        assert pick(job(1), job(2, quick=True), job(3, quick=True)) == 2
        assert pick(job(1)) is None


def test_bulk_actions_leave_quick_converts_alone(tmp_path, monkeypatch):
    main = _app(tmp_path, monkeypatch)
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        _login(c)
        main.queue.queue_state.update(paused=True)
        with main.queue._jobs_cv:  # held quick converts, so no worker starts them
            main.queue.jobs[:] = [{"id": i, "state": s, "quick": q, "src": f"{'@quick/a' if q else 'Show'}/{i}.mkv", "dst": str(i),
                             "size_in": 1, "progress": 0} for i, (s, q) in enumerate(
                [("queued", False), ("held", True), ("failed", True), ("done", True), ("done", False), ("skipped", False)])]
        states = lambda: {j["id"]: j["state"] for j in main.queue.jobs}
        assert c.post("/api/jobs/hold", json={"on": False}).json() == {"changed": 0}
        assert c.post("/api/jobs/retry-failed").json() == {"retried": 0, "missing": 0}
        assert c.delete("/api/jobs?which=completed").json()["ok"] and states() == {0: "queued", 1: "held", 2: "failed", 3: "done"}
        assert c.delete("/api/jobs?which=all").json()["ok"] and states() == {1: "held", 2: "failed", 3: "done"}
        assert c.delete("/api/jobs/3").json()["ok"] and 3 not in states()  # one by one still works


def test_a_broken_ffmpeg_fails_a_quick_convert_instead_of_looping(phone, tmp_path, monkeypatch):
    main = _app(tmp_path, monkeypatch)
    from fastapi.testclient import TestClient
    runs = []
    def broken(*a, **k):
        runs.append(1)
        raise ff.ToolBroken("ffmpeg can't start")
    monkeypatch.setattr(main.ff, "encode", broken)
    with TestClient(main.app) as c:
        _login(c)
        c.post("/api/queue", json={"paused": True})
        path = c.put("/api/quick?name=a.mov", content=phone.read_bytes()).json()["path"]
        i = c.post("/api/quick/convert", json={"path": path, "goal": "play"}).json()["job"]
        j = _poll(lambda: c.get(f"/api/jobs/{i}").json(), lambda j: j["state"] not in ("queued", "running"))
        time.sleep(0.5)
        assert j["state"] == "failed" and "can't start" in j["error"] and len(runs) == 1


def test_mp4_never_replaces_an_original_it_cannot_hold(clip, tmp_path, monkeypatch):
    main = _app(tmp_path, monkeypatch)
    from fastapi.testclient import TestClient
    show = tmp_path / "m" / "Show"
    srt = tmp_path / "s.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nhi\n")
    _ffmpeg("-i", str(clip[1]), "-i", str(srt), "-map", "0", "-map", "1", "-c", "copy", "-c:s", "ass", str(show / "ass.mkv"))
    shutil.copy(clip[1], show / "plain.mkv")
    req = {"paths": ["Show"], "encoder": "libx264", "quality": 40, "preset": "ultrafast", "container": "mp4", "audio": "aac",
           "delete_original": True, "rename": True}
    with TestClient(main.app) as c:
        _login(c)
        assert c.post("/api/jobs", json={**req, "paths": ["Show/plain.mkv"], "end": 2}).status_code == 400  # a part
        assert c.post("/api/jobs", json={**req, "fit_mb": 5}).status_code == 400
        c.post("/api/jobs", json=req)
        js = _poll(lambda: c.get("/api/jobs").json(), lambda js: all(j["state"] not in ("queued", "running") for j in js))
    by = {j["src"]: j for j in js}
    assert by["Show/plain.mkv"]["original_deleted"] and (show / "plain.mp4").exists(), by["Show/plain.mkv"]["error"]
    assert "subtitle styling" in by["Show/ass.mkv"]["error"] and (show / "ass.mkv").exists()


def test_api_token(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    token = "0123456789abcdef"
    main = _app(tmp_path, monkeypatch, API_TOKEN=token)
    with TestClient(main.app) as c:
        for ok in ({"headers": {"Authorization": f"Bearer {token}"}}, {"headers": {"X-Api-Key": token}}, {"auth": ("x", token)}):
            assert c.get("/api/queue", **ok).status_code == 200
        for bad in ({"headers": {"Authorization": "Bearer nope"}}, {"headers": {"Authorization": "Basic !!"}}, {"auth": ("x", "")}, {}):
            assert c.get("/api/queue", **bad).status_code == 401
        assert "login" in str(c.get("/", headers={"X-Api-Key": token}).url)  # the API only
    main = _app(tmp_path, monkeypatch, API_TOKEN="")
    with TestClient(main.app) as c:
        assert c.get("/api/queue", headers={"Authorization": "Bearer "}).status_code == 401
    with pytest.raises(RuntimeError, match="16 characters"), TestClient(_app(tmp_path, monkeypatch, API_TOKEN="short").app):
        pass


def test_login_off(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    main = _app(tmp_path, monkeypatch, LOGIN="off", APP_USER="", APP_PASSWORD="")
    with TestClient(main.app) as c:
        assert c.get("/", follow_redirects=False).status_code == 200
        assert c.get("/login", follow_redirects=False).headers["location"] == "/"
        assert c.get("/api/capabilities").json()["login"] is False
        assert c.delete("/api/totals", headers={"Origin": "http://testserver"}).status_code == 200
        assert c.delete("/api/totals", headers={"Origin": "http://evil.example"}).status_code == 401  # another website
        assert c.delete("/api/totals", headers={"Origin": "null"}).status_code == 401
        proxied = {"Origin": "https://codec.example", "Sec-Fetch-Site": "same-origin"}  # a proxy that changes Host
        assert c.delete("/api/totals", headers=proxied).status_code == 200
        assert c.delete("/api/totals", headers={**proxied, "Sec-Fetch-Site": "cross-site"}).status_code == 401
    with pytest.raises(RuntimeError, match="must be set"), TestClient(  # a typo never opens it up
            _app(tmp_path, monkeypatch, LOGIN="offf", APP_USER="", APP_PASSWORD="").app):
        pass


def test_sonarr_hook_queues_a_finished_import_at_once(clip, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    main = _app(tmp_path, monkeypatch)
    assert main.watch._names_in({"series": {"path": "/tv/Show"}, "episodeFile": {"relativePath": "S01/ep.mkv", "path": "C:\\tv\\ep.mkv"},
                           "episodeFiles": [{"path": "/tv/b.mkv"}]}) == {"Show", "ep.mkv", "b.mkv"}
    with TestClient(main.app) as c:
        _login(c)
        c.post("/api/queue", json={"paused": True})
        c.post("/api/watches", json={"paths": ["Show"], "encoder": "libx264", "quality": 30})
        shutil.copy(clip[1], tmp_path / "m" / "Show" / "new.mkv")  # just written, so a normal pass waits for it to settle
        main.watch._watch_pass()
        assert c.get("/api/jobs").json() == []
        assert c.post("/api/hooks/new-files", content=b"{").status_code == 400
        c.post("/api/hooks/new-files", json={"eventType": "Test", "episodeFile": {"path": "/tv/new.mkv"}})
        r = c.post("/api/hooks/new-files", json={"eventType": "Download", "episodeFile": {"path": "/tv/new.mkv"}})
        assert r.json() == {"watched_folders": 1}
        js = _poll(lambda: c.get("/api/jobs").json(), bool)
        assert [j["src"] for j in js] == ["Show/new.mkv"]


def test_startup_cleanup_waits_for_the_saved_queue(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    main = _app(tmp_path, monkeypatch, LOGIN="off")
    old = main.library.QUICK_DIR / "old"
    old.mkdir(parents=True)
    os.utime(old, (0, 0))  # its cleanup saves the queue, the trash and the watches
    entry = {"job_id": 1, "src": "Show/a.mkv", "path": f"Show/{main.library.TRASH_DIR}/1-1/a.mkv", "until": time.time() + 9e5}
    main.library.TRASH_FILE.write_text(json.dumps([entry]))
    main.library.QUEUE_FILE.write_text(json.dumps({"paused": True}))
    load = main.queue._load_jobs
    monkeypatch.setattr(main.queue, "_load_jobs", lambda: (time.sleep(0.5), load()))  # a long queue takes a while to read
    with TestClient(main.app):
        _poll(old.exists, lambda there: not there)
        assert main.queue.trash == [entry] and main.queue.queue_state["paused"]


def test_restore_after_the_folder_was_renamed(tmp_path, monkeypatch):
    main = _app(tmp_path, monkeypatch)
    season = main.library.MEDIA_ROOT / "Show" / "Season 1"
    season.mkdir(parents=True)
    src = season / "a.mkv"
    src.write_bytes(b"original")
    job = {"id": 1, "src": main.library.rel(src), "dst": main.library.rel(src), "renamed": True, "state": "done",
           "original_deleted": True, "trashed_until": None, "settings": {}}
    main.queue.jobs[:] = [job]
    main.worker._to_trash(job, src)
    src.write_bytes(b"encode")
    season.rename(season.with_name("Season 01"))
    main.queue.restore_original(1)
    assert src.read_bytes() == b"original" and not main.queue.trash and not job["renamed"]
    assert (season.with_name("Season 01") / "a.mkv").read_bytes() == b"encode"


def test_symlink_search_is_shared_and_rechecks_each_link(tmp_path, monkeypatch):
    main = _app(tmp_path, monkeypatch)
    show = main.library.MEDIA_ROOT / "Show"
    show.mkdir(parents=True, exist_ok=True)
    for n in "ab":
        (show / f"{n}.mkv").write_bytes(b"x")
        (show / f"{n}-link.mkv").symlink_to(show / f"{n}.mkv")
    walks, walk = [], main.library._walk
    monkeypatch.setattr(main.worker, "_walk", lambda d: walks.append(d) or walk(d))
    assert main.worker._symlinks_to({show / "a.mkv"}) == [(show / "a-link.mkv", show / "a.mkv")]
    (show / "b-link.mkv").unlink()  # gone since the search
    assert main.worker._symlinks_to({show / "b.mkv"}) == []
    once = len(walks)
    monkeypatch.setattr(main.worker, "_links", (time.monotonic() - main.worker.LINKS_SECONDS - 1, []))  # an hour later
    assert main.worker._symlinks_to({show / "a.mkv"}) and len(walks) == 2 * once


def test_sonarr_calls_share_the_waiting_pass(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    main = _app(tmp_path, monkeypatch, LOGIN="off")
    passes = []
    monkeypatch.setattr(main.watch, "_check_watches", lambda _now, ready: passes.append(ready))
    with TestClient(main.app) as c:
        with main.watch._watch_lock:  # a pass is running
            for i in range(24):
                c.post("/api/hooks/new-files", json={"eventType": "Download", "episodeFile": {"path": f"/tv/{i}.mkv"}})
        _poll(lambda: passes, bool)
        assert passes == [{f"{i}.mkv" for i in range(24)}]
        c.post("/api/hooks/new-files", content=b"")  # the next call starts a pass of its own
        assert _poll(lambda: passes[1:], bool) == [set()]
