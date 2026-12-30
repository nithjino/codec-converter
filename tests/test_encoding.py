"""Full encodes with real ffmpeg, and the checks on their output: app/ffmpeg/encoding.py."""
import os
import re
import subprocess
from pathlib import Path

import pytest
from helpers import HDR_INFO, ffmpeg

from app import ffmpeg as ff


def _made(src, dst, settings, trim=None):
    """Encode and run every check; the output's probe."""
    s = {"quality": 30, "preset": "ultrafast", "audio": {"mode": "copy", "langs": []}, **settings}
    info = ff.trimmed(ff.probe(src), trim)
    ff.encode(src, dst, s, info, lambda _p: None, lambda _p: None)
    ff.verify(dst, ff.quick_info(dst)["duration"], keys=ff.check_output(src, info, dst, s))
    return ff.probe(dst)


def test_a_3d_label_in_both_the_file_and_the_video(tmp_path):
    """ffmpeg stops at the first frame of these with "File exists"; every step that decodes one has to get past that."""
    src = tmp_path / "sbs.mkv"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24", "-t", "6", "-c:v", "libx264", "-x264-params",
           "frame-packing=3", "-metadata:s:v", "stereo_mode=left_right", src)
    info = ff.probe(src)
    assert info["decode_args"] and not ff.health(src)
    assert ff.find_seek(src, info, 3.0) == (3.0, 0.0)
    assert ff.original_still(src, info, 3.0, tmp_path / "cache").exists()
    s = {"encoder": "libx264", "quality": 20, "preset": "ultrafast"}
    assert ff.score(src, info, s, tmp_path / "cache")["vmaf"] > 80
    # libx264 writes the label twice as well, so its own output is one of these files; so is a copy
    for encoder in ("libx264", "copy"):
        assert _made(src, tmp_path / f"{encoder}.mkv", {"encoder": encoder})["decode_args"]


def test_verify_catches_a_broken_file(clip, tmp_path):
    ff.verify(clip[1], 20)
    broken = tmp_path / "broken.mkv"
    data = clip[1].read_bytes()
    broken.write_bytes(data[: len(data) // 2] + bytes(4096) + data[len(data) // 2 + 4096:])  # zeroed in the middle
    with pytest.raises(RuntimeError, match="doesn't decode cleanly"):
        ff.verify(broken, 20)


def test_verify_a_file_with_a_long_tag(clip, tmp_path):
    """Like the cast list iTunes writes: ffmpeg can't read a tag of 1024 bytes or more back from the nut pipe."""
    tagged = tmp_path / "tagged.mkv"
    ffmpeg("-i", clip[1], "-c", "copy", "-metadata", "iTunMOVI=" + "x" * 1434, tagged)
    ff.verify(tagged, 20)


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


def test_only_the_sources_own_subtitle_complaints_are_ignored():
    errors = lambda text: ff.encoding._decode_errors(subprocess.CompletedProcess([], 0, "", text))
    pgs, video = "[pgssub @ 0x55c6a9a64980] Invalid object id 0", "[h264 @ 0x5] error while decoding MB 3 4"
    assert errors(pgs) == "" and errors(f"{pgs}\n{video}") == video
    assert errors("[matroska,webm @ 0x5] Read error") and errors("Invalid data found when processing input")


def test_verify_ignores_duplicate_audio_timestamps(tmp_path):
    """Two audio packets with the same timestamp (copied from the source) play fine; verify must pass them."""
    dup = tmp_path / "dup.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=d=2:r=25:s=64x64", "-f", "lavfi",
                    "-i", "sine=d=2", "-c:v", "libx264", "-c:a", "aac",
                    "-bsf:a", r"setts=ts=if(eq(N\,10)\,PREV_OUTPTS\,PTS)", str(dup)], check=True)
    ff.verify(dup, 2)


def test_verify_fails_a_keyframe_players_cant_start_from(tmp_path):
    # open GOP: the keyframes between the forced IDRs are recovery points that need the frames before them
    og = tmp_path / "og.mkv"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-t", 10, "-c:v", "libx264", "-x264-params",
           "open-gop=1:keyint=24:min-keyint=24:scenecut=0", "-forced-idr", 1, "-force_key_frames",
           "expr:gte(t,n_forced*5)", og)
    with pytest.raises(RuntimeError, match="as after a seek"):
        ff.verify(og, 10.0)


def test_check_output_catches_what_decodes_fine(clip, tmp_path):
    _, src = clip
    meta = tmp_path / "chapters.txt"
    meta.write_text(";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=8000\ntitle=One\n"
                    "[CHAPTER]\nTIMEBASE=1/1000\nSTART=8000\nEND=20000\ntitle=Two\n")
    with_ch = tmp_path / "ch.mkv"
    ffmpeg("-i", src, "-i", meta, "-map", "0", "-map_chapters", 1, "-c", "copy", with_ch)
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
    ffmpeg("-i", out, "-map", "0", "-map_chapters", -1, "-c", "copy", bad)
    with pytest.raises(RuntimeError, match="0 chapters"):
        ff.check_output(with_ch, info, bad, s)
    ffmpeg("-i", out, "-map", "0:v", "-c", "copy", bad)
    with pytest.raises(RuntimeError, match="0 audio"):
        ff.check_output(with_ch, info, bad, s)
    ffmpeg("-i", with_ch, "-map", "0", "-vf", "select='not(eq(n\\,30))'", "-fps_mode", "passthrough",
           "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "copy", bad)
    with pytest.raises(RuntimeError, match="479 frames, the source 480"):  # one frame dropped
        ff.check_output(with_ch, info, bad, s)
    ffmpeg("-i", with_ch, "-map", "0", "-vf", "drawbox=600:300:64:64:0x00ff00:fill:enable='eq(n,100)'",
           "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "copy", bad)
    with pytest.raises(RuntimeError, match="picture doesn't match the source's at 0:0[34]$"):  # one green block in one frame
        ff.check_output(with_ch, info, bad, s)
    with pytest.raises(RuntimeError, match="planned 10-bit"):  # a 10-bit source written as 8-bit
        ff.check_output(with_ch, {**info, "ten_bit": True}, out, {**s, "encoder": "libx265"})


def test_check_output_passes_a_late_start_and_packets_without_pictures(tmp_path):
    s = {"encoder": "libx264", "quality": 30, "preset": "ultrafast", "audio": {"mode": "copy"}}
    meta = tmp_path / "chapters.txt"
    meta.write_text(";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=1000\n"
                    "[CHAPTER]\nTIMEBASE=1/1000\nSTART=1000\nEND=4000\n")
    late = tmp_path / "late.mkv"  # starts at 0.005 s, as many Blu-ray remuxes do; the encode starts at 0
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-i", meta, "-map", "0", "-map_chapters", 1,
           "-t", 4, "-c:v", "libx264", "-g", 48, "-output_ts_offset", 0.005, late)
    cut = tmp_path / "cut.mp4"  # cut between keyframes: the packets before the cut are kept but discarded
    ffmpeg("-ss", 1.5, "-i", late, "-map_chapters", -1, "-c", "copy", cut)
    for src in (late, cut):
        info = ff.probe(src)
        out = tmp_path / f"{src.stem}.out.mkv"
        ff.encode(src, out, s, info, lambda f: None, lambda p: None)
        ff.check_output(src, info, out, s)
    assert ff.probe(late)["start"] == 0.005


def test_timing_passes_frames_closer_than_the_output_clock(tmp_path):
    # frames 10-12 come 1 and 2 microseconds after frame 9: an MKV's millisecond clock shows all four at one time
    src, out = tmp_path / "close.mp4", tmp_path / "close.out.mkv"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25", "-t", 2, "-vf",
           "settb=1/1000000,setpts='if(between(N,10,12),360000+N-9,N*40000)'", "-fps_mode", "passthrough",
           "-enc_time_base", "1:1000000", "-c:v", "libx264", "-bf", 0, "-video_track_timescale", 1000000, src)
    s = {"encoder": "libx264", "quality": 30, "preset": "ultrafast", "audio": None}
    info = ff.probe(src)
    ff.encode(src, out, s, info, lambda f: None, lambda p: None)
    ff.encoding.check_timing(src, info, out)
    # frames given one time that the source shows apart still fail
    bad = tmp_path / "bad.mkv"
    ffmpeg("-i", src, "-vf", "setpts='if(eq(N,30),PREV_OUTPTS,PTS)'", "-fps_mode", "passthrough",
           "-enc_time_base", "1:1000000", "-c:v", "libx264", "-bf", 0, bad)
    with pytest.raises(RuntimeError):
        ff.encoding.check_timing(src, info, bad)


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


def test_a_full_drive_is_not_tried_again(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(ff.encoding, "_run_encode", lambda *a: calls.append(1) or (228, "av_interleaved_write_frame(): No space left on device"))
    monkeypatch.setattr(ff.encoding, "encode_cmd", lambda *a: [])
    monkeypatch.setattr(ff.options, "GPU_DECODE", True)
    with pytest.raises(RuntimeError, match="No space left"):
        ff.encode("in.mp4", tmp_path / "out.mkv", {}, {"duration": 1}, lambda f: None, lambda p: None)
    assert len(calls) == 1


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
    (tmp_path / "f.mp4").unlink()
    calls.clear()  # the check failed after GPU decoding: the second encode must not decode the same way
    ff.encode(phone, tmp_path / "f.mp4", s, info, lambda f: None, lambda p: None, gpu_decode=False)
    assert not any(calls)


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
    ffmpeg("-stream_loop", "19", "-i", str(phone), "-c", "copy", str(long))
    with pytest.raises(ff.Outgrown, match="bigger"):
        ff.encode(long, dst, s, ff.probe(long), seen.append, lambda _p: None, stop_over=1_000_000)
    assert not list(tmp_path.glob("*x.mkv*")) and 0.5 <= seen[-1] < 0.95


@pytest.mark.parametrize(("encoder", "container"), [("libx265", "mkv"), ("libx265", "mp4"), ("libsvtav1", "mp4")])
def test_dolby_vision_reaches_the_output(tmp_path, encoder, container):
    if encoder not in ff.detect_encoders():
        pytest.skip(f"no {encoder} here")
    src = Path(__file__).parent / "dovi-p81.mp4"
    info, out = ff.probe(src), tmp_path / f"out.{container}"
    s = {"encoder": encoder, "quality": 30, "preset": {"libx265": "ultrafast", "libsvtav1": "12"}.get(encoder), "container": container}
    ff.encode(src, out, s, info, lambda f: None, lambda p: None)
    ff.check_output(src, info, out, s)
    got = ff.probe(out)
    assert (got["dv_profile"], got["dv_compat"]) == (10 if encoder == "libsvtav1" else 8, 1)
    with pytest.raises(RuntimeError, match="wasn't planned"):
        ff.check_output(src, info, out, {**s, "crop": [1920, 1080, 0, 0]})


def test_dolby_vision_5_becomes_plain_hdr10_or_sdr(tmp_path, monkeypatch):
    tool = ff.detect_tonemapper()
    monkeypatch.setattr(ff.options, "TONEMAP", tool)
    src = Path(__file__).parent / "dovi-p5.mp4"
    info = ff.probe(src)
    if not ff.tonemapper_for(info):
        pytest.skip("no Vulkan here")
    for tonemap, trc in ((False, "smpte2084"), (True, "bt709")):
        s, out = {"encoder": "libx265", "quality": 30, "preset": "ultrafast", "tonemap": tonemap}, tmp_path / f"{trc}.mkv"
        ff.encode(src, out, s, info, lambda f: None, lambda p: None)
        ff.check_output(src, info, out, s)
        got = ff.probe(out)
        assert got["color"]["color_transfer"] == trc and got["dv_profile"] is None
    copy, out = {"encoder": "copy", "container": "mp4"}, tmp_path / "copy.mp4"
    ff.encode(src, out, copy, info, lambda f: None, lambda p: None)
    ff.check_output(src, info, out, copy)


def test_tonemapped_encode_is_sdr_without_hdr10_metadata(clip, tmp_path, monkeypatch):
    monkeypatch.setattr(ff.options, "TONEMAP", {"name": "cpu", "label": "CPU", "fps4k": 24.0})
    hdr = tmp_path / "hdr.mkv"
    ffmpeg("-i", clip[1], "-t", 4, "-an", "-c:v", "libx265", "-crf", 20, "-preset", "ultrafast",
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


@pytest.mark.parametrize("ext,seconds", [("mp4", 5), ("mkv", 220)])  # 220 s: verify samples it
def test_encode_keeps_cover_art(tmp_path, ext, seconds):
    cover, plain, src, out = tmp_path / "cover.png", tmp_path / "plain.mkv", tmp_path / f"src.{ext}", tmp_path / "out.mkv"
    ffmpeg("-f", "lavfi", "-i", "color=red:size=60x90", "-frames:v", 1, cover)
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=160x120:rate=5", "-f", "lavfi", "-i", "sine", "-t", seconds,
           "-c:v", "libx264", "-c:a", "aac", plain)
    if ext == "mkv":
        font = tmp_path / "a.ttf"
        font.write_bytes(b"font")
        ffmpeg("-i", plain, "-c", "copy", "-attach", font, "-metadata:s:t:0", "mimetype=font/ttf",
               "-attach", cover, "-metadata:s:t:1", "mimetype=image/png", "-metadata:s:t:1", "filename=small_cover.png", src)
    else:
        ffmpeg("-i", plain, "-i", cover, "-map", 0, "-map", 1, "-c", "copy", "-disposition:v:1", "attached_pic", src)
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
    out.unlink()
    ff.encode(src, out, s, {**info, "covers": []}, lambda f: None, lambda p: None)
    with pytest.raises(RuntimeError, match="attachment"):  # a lost cover is reported
        ff.check_output(src, info, out, s)


def test_copied_bluray_pcm_becomes_flac(tmp_path):
    src, out = tmp_path / "a.m2ts", tmp_path / "out.mkv"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=160x120:rate=25", "-f", "lavfi", "-i", "anoisesrc=r=48000:a=0.3", "-t", 2,
           "-map", 0, "-map", 1, "-map", 1, "-c:v", "libx264", "-c:a:0", "ac3", "-c:a:1", "pcm_bluray", "-sample_fmt:a:1", "s32",
           "-ac", 2, src)
    s, info = {"encoder": "libx264", "quality": 30, "preset": "ultrafast", "audio": {"mode": "copy"}}, ff.probe(src)
    ff.encode(src, out, s, info, lambda f: None, lambda p: None)
    assert [a["codec"] for a in ff.probe(out)["audio"]] == ["ac3", "flac"]
    def samples(p):
        return ff.encoders.run(["ffmpeg", "-v", "error", "-i", str(p), "-map", "0:a:1", "-c:a", "pcm_s32le", "-f", "md5", "-"]).stdout
    assert samples(src) == samples(out) != ""


@pytest.mark.parametrize("container", ["mkv", "mp4"])
def test_upright_phone_clips_encode_upright_and_copies_keep_the_tag(phone, tmp_path, container):
    info = ff.probe(phone)
    assert (info["width"], info["height"]) == (360, 640)
    assert not ff.gpu_decodes({"encoder": "libx264"}, info)  # the filter that turns it takes CPU frames
    out = _made(phone, tmp_path / f"e.{container}", {"encoder": "libx264", "container": container})
    assert (out["width"], out["height"], out["rotation"], out["tagged"]) == (360, 640, 0, True)
    out = _made(phone, tmp_path / f"c.{container}", {"encoder": "copy", "quality": 0, "container": container})
    assert out["rotation"] == info["rotation"] and out["remuxed"] and not out["tagged"]  # so it can still be encoded
    assert ff.sizes.scaled_size({**info, "width": 1080, "height": 1920}, 1080) is None  # upright 1080p is 1080p
    assert ff.sizes.scaled_size({**info, "width": 1080, "height": 1920}, 720) == (720, 1280)


@pytest.mark.parametrize(("codec", "ext"), [("aac", "mkv"), ("libmp3lame", "mkv"), ("ac3", "ts")])
def test_sound_lost_while_converting_fails_the_check(tmp_path, codec, ext):
    """ffmpeg leaves out audio it can't decode and still calls the encode a success."""
    good, bad = tmp_path / f"good.{ext}", tmp_path / f"bad.{ext}"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:d=12", "-f", "lavfi", "-i", "sine=d=12:r=48000", "-c:v", "libx264",
           "-c:a", codec, "-output_ts_offset", 0, good)
    opus = {"encoder": "libx264", "audio": {"mode": "opus", "kbps": 96, "langs": []}}
    _made(good, tmp_path / "good-encoded.mkv", opus)
    start = ff.probe(good)["start"]
    ffmpeg("-i", good, "-map", "0", "-c", "copy", "-copyts", "-bsf:a", f"noise=amount='between(pts*tb,{start + 4},{start + 8})'", bad)
    with pytest.raises(ff.AudioBroken, match="sound is missing from converted audio track 1"):
        _made(bad, tmp_path / "bad-encoded.mkv", opus)


def test_opus_keeps_the_bass_of_2_1_sound(tmp_path):
    """Opus has no 2.1, and as stereo it would lose its bass channel."""
    src, out = tmp_path / "a.mkv", tmp_path / "b.mkv"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:d=3", "-f", "lavfi", "-i", "aevalsrc=0|0|0.1*sin(2*PI*60*t):d=3:s=48000:c=2.1",
           "-c:v", "libx264", "-c:a", "ac3", src)
    assert _made(src, out, {"encoder": "libx264", "audio": {"mode": "opus", "kbps": 128, "langs": []}})["audio"][0]["channels"] == 6
    r = ff.encoders.run(["ffmpeg", "-hide_banner", "-i", str(out), "-map", "0:a", "-af", "pan=mono|c0=LFE,volumedetect", "-f", "null", "-"])
    assert float(r.stderr.split("max_volume:")[1].split()[0]) > -23  # as loud as it went in: -20 dB


def test_mp4_gaps_in_sound_are_told_from_damage(tmp_path):
    """An MP4 stretches the packet before a gap over all of it: the source's own gap is fine, one from damage isn't."""
    whole, gap, bad = tmp_path / "whole.mkv", tmp_path / "gap.mp4", tmp_path / "bad.mkv"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:d=12", "-f", "lavfi", "-i", "sine=d=12:r=48000", "-c:v", "libx264",
           "-c:a", "ac3", whole)
    ffmpeg("-i", whole, "-map", "0", "-c", "copy", "-bsf:a", "noise=amount=0:drop='between(pts,4000,8000)'", gap)
    ffmpeg("-i", whole, "-map", "0", "-c", "copy", "-bsf:a", "noise=amount='between(pts,4000,8000)'", bad)
    s = {"encoder": "libx264", "container": "mp4", "audio": {"mode": "aac", "kbps": 96, "langs": []}}
    _made(gap, tmp_path / "gap-encoded.mp4", s)
    with pytest.raises(ff.AudioBroken, match="4 s of sound is missing"):
        _made(bad, tmp_path / "bad-encoded.mp4", s)


def test_closed_captions_are_kept_or_missed(tmp_path):
    raw, src, plain = tmp_path / "raw.264", tmp_path / "src.mkv", tmp_path / "plain.mkv"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:d=6", "-c:v", "libx264", "-preset", "ultrafast", "-f", "h264", raw)
    caption = b"\xb5\x00\x31GA94\x03\xc1\xff\xfc\x94\x2c\xff"  # as TV has it, in a message before every frame
    sei = b"\0\0\1\x06\x04" + bytes([len(caption)]) + caption + b"\x80"
    raw.write_bytes(re.sub(rb"\0\0\x01(?=[\x65\x41\x01\x61])", lambda m: sei + m[0], raw.read_bytes()))
    ffmpeg("-r", 30, "-i", raw, "-c", "copy", src)
    info = ff.probe(src)
    for encoder in ("libx264", "libx265"):
        s, out = {"encoder": encoder, "quality": 20, "preset": "ultrafast", "audio": None}, tmp_path / f"{encoder}.mkv"
        ff.encode(src, out, s, info, lambda f: None, lambda p: None)
        assert ff.lost(src, info, out, s) == [], encoder
    ffmpeg("-i", src, "-c:v", "libx265", "-a53cc", 0, "-x265-params", "log-level=error", plain)  # AV1 encoders can't write them
    assert ff.lost(src, info, plain, {"encoder": "libsvtav1"}) == ["closed captions"]
    assert ff.lost(src, info, plain, {"encoder": "copy"}) == []


def test_a_track_that_begins_far_into_a_recording_is_missed(tmp_path):
    src, whole = tmp_path / "a.mpg", tmp_path / "b.mpg"
    video = ["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:d=60", "-f", "lavfi", "-i", "sine=d=60"]
    rate = ["-c:v", "mpeg2video", "-b:v", "8M", "-minrate", "8M", "-maxrate", "8M", "-bufsize", "1M", "-c:a", "mp2"]
    ffmpeg(*video, *rate, whole)
    ffmpeg(*video, "-itsoffset", 20, "-f", "lavfi", "-i", "sine=f=880:d=15", "-map", 0, "-map", 1, "-map", 2, *rate, src)
    assert len(ff.probe(src)["audio"]) == 1  # not seen: ffmpeg reads the start and the end
    assert ff.lost(src, ff.probe(src), whole, {"encoder": "libx264"}) == ["audio track that begins later on"]
    assert ff.lost(whole, ff.probe(whole), whole, {"encoder": "libx264"}) == []


def test_a_hole_or_a_missing_end_is_missed(tmp_path):
    """As in a download that stalled: ffmpeg skips what it can't read."""
    src, hole, cut = tmp_path / "a.mkv", tmp_path / "hole.mkv", tmp_path / "cut.mkv"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:d=60", "-f", "lavfi", "-i", "sine=d=60", "-c:v", "libx264",
           "-preset", "ultrafast", "-c:a", "aac", src)
    data = src.read_bytes()
    n = len(data)
    hole.write_bytes(data[:n // 2] + bytes(n // 5) + data[n // 2 + n // 5:])
    cut.write_bytes(data[:-n // 100])
    s = {"encoder": "copy", "audio": None}
    for path, why in ((src, None), (hole, "picture and sound from"), (cut, "ending, because the original is cut off")):
        info, out = ff.probe(path), tmp_path / f"{path.stem}-out.mkv"
        ff.encode(path, out, s, info, lambda f: None, lambda p: None)
        found = ff.lost(path, info, out, s)
        assert (len(found) == 1 and found[0].startswith(why)) if why else not found, (path.name, found)


def test_names_and_default_flags_survive(tmp_path):
    plain, srt = tmp_path / "plain.mkv", tmp_path / "s.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n")
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:d=2", "-f", "lavfi", "-i", "sine=d=2", "-i", srt, "-map", 0, "-map", 1,
           "-map", 2, "-c:v", "libx264", "-c:a", "aac", "-metadata:s:a:0", "title=Commentary", "-metadata:s:s:0", "title=Signs",
           "-disposition:s:0", "0", plain)
    mp4 = _made(plain, tmp_path / "a.mp4", {"encoder": "copy", "container": "mp4"})
    again = [_made(tmp_path / "a.mp4", tmp_path / f"b.{c}", {"encoder": "libx264", "container": c}) for c in ("mp4", "mkv")]
    for info in (mp4, *again):  # MP4s keep them under another tag
        assert (info["audio"][0]["title"], info["subs"][0]["title"]) == ("Commentary", "Signs")
    _made(plain, tmp_path / "c.mkv", {"encoder": "libx264"})
    r = ff.encoders.run(["ffprobe", "-v", "error", "-select_streams", "s", "-show_entries", "stream_disposition=default", "-of", "csv=p=0",
                         str(tmp_path / "c.mkv")])
    assert r.stdout.strip() == "0"  # ffmpeg turns the first subtitles on by itself


def test_picture_outside_the_crop_is_missed(tmp_path):
    wide, mixed = tmp_path / "wide.mkv", tmp_path / "mixed.mkv"
    for path, full in ((wide, "0"), (mixed, "between(t,4,6)")):  # a full-frame scene of 2 s
        bars = ",".join(f"drawbox=0:{y}:640:44:black:fill:enable='not({full})'" for y in (0, 316))
        ffmpeg("-f", "lavfi", "-i", f"testsrc2=size=640x360:rate=25:d=10,{bars},negate=enable='{full}'", "-c:v", "libx264", path)
    s = {"encoder": "libx264", "crop": [640, 272, 0, 44]}
    assert ff.lost(wide, ff.probe(wide), wide, s) == []
    assert ff.lost(mixed, ff.probe(mixed), mixed, s) == ["picture outside the crop at 0:04"]


def test_the_date_a_clip_was_filmed_is_kept(tmp_path):
    src = tmp_path / "clip.mov"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:d=2", "-c:v", "libx264", "-metadata", "creation_time=2020-05-06T07:08:09Z", src)
    for container in ("mkv", "mp4"):
        out = _made(src, tmp_path / f"out.{container}", {"encoder": "libx264", "container": container})
        assert out["created"] == ff.probe(src)["created"] == "2020-05-06T07:08:09.000000Z"


def test_a_file_that_takes_the_encodes_name_meanwhile_survives(tmp_path, monkeypatch):
    dst = tmp_path / "out.mkv"
    monkeypatch.setattr(ff.encoding, "encode_cmd", lambda _src, part, *_a: ["sh", "-c", f"echo ours > '{part}'"])
    monkeypatch.setattr(ff.encoding, "sync", lambda _p: dst.write_text("theirs\n"))  # flushing a big file takes a while
    with pytest.raises(RuntimeError, match="appeared while"):
        ff.encode("in.mp4", dst, {}, {"duration": 1}, lambda f: None, lambda p: None)
    assert dst.read_text() == "theirs\n" and [p.name for p in tmp_path.iterdir()] == ["out.mkv"]


def test_mp4_converts_what_it_cannot_hold_and_says_so(tmp_path):
    srt = tmp_path / "s.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nhi\n")
    src = tmp_path / "a.mkv"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:d=4", "-f", "lavfi", "-i", "sine=d=4", "-i", str(srt), "-map", "0",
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


@pytest.fixture(scope="module")
def long_clips(tmp_path_factory):
    """Over the length where the quick check samples: open GOPs in MKV and MPEG-TS, where a seek can land between keyframes."""
    d = tmp_path_factory.mktemp("long")
    mkv, ts = d / "a.mkv", d / "a.ts"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=12:duration=210", "-f", "lavfi", "-i", "sine=duration=210", "-c:v", "libx264",
           "-preset", "ultrafast", "-bf", "2", "-x264-params", "open-gop=1:keyint=60", "-c:a", "aac", str(mkv))
    ffmpeg("-i", str(mkv), "-c", "copy", str(ts))
    return mkv, ts


@pytest.mark.parametrize("every_frame", [False, True])
def test_health_passes_good_files(long_clips, every_frame):
    for f in long_clips:
        assert ff.health(f, every_frame) == "", f


def test_health_finds_damage(long_clips, tmp_path):
    data = bytearray(long_clips[0].read_bytes())
    cut = tmp_path / "cut.mkv"  # an incomplete download
    cut.write_bytes(data[:len(data) * 2 // 3])
    assert "the video stops at 2:" in ff.health(cut)
    short = tmp_path / "short.mkv"  # one frame, shown for a second: fine
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=1:duration=1", "-c:v", "libx264", str(short))
    assert ff.health(short) == ""
    rot = tmp_path / "rot.mkv"
    at = len(data) // 2
    data[at:at + 3000] = os.urandom(3000)
    rot.write_bytes(data)
    error = ff.health(rot, every_frame=True)
    assert error and "0x" not in error and "\n" not in error, error
    (tmp_path / "junk.mkv").write_bytes(b"not a video")
    assert "ffprobe failed" in ff.health(tmp_path / "junk.mkv")
    with pytest.raises(ff.Cancelled):
        ff.health(long_clips[0], True, lambda: False)


@pytest.mark.parametrize(("container", "mode"), [("mkv", "copy"), ("mkv", "opus"), ("mp4", "copy")])
def test_extra_stereo_track(tmp_path, container, mode):
    src, dst = tmp_path / "a.mkv", tmp_path / f"b.{container}"
    # five quiet seconds, then a tone in the centre and right only
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=12", "-f", "lavfi", "-i",
           "aevalsrc=0|0.03*sin(550*2*PI*t)*gt(t\\,5)|0.03*sin(880*2*PI*t)*gt(t\\,5)|0|0|0:c=5.1:s=48000:d=12", "-f", "lavfi", "-i", "sine=duration=12",
           "-map", "0", "-map", "1", "-map", "2", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "ac3", "-metadata:s:a:0", "language=eng",
           "-metadata:s:a:0", "BPS=448000", "-metadata:s:a:1", "title=Commentary", "-disposition:a:0", "default", str(src))
    info = ff.probe(src)
    settings = {"encoder": "libx264", "quality": 30, "preset": "ultrafast", "container": container,
                "audio": {"mode": mode, "kbps": 128, "langs": [], "add_stereo": True}}
    ff.encode(src, dst, settings, info, lambda *a: None, lambda p: None)
    ff.verify(dst, info["duration"], keys=ff.check_output(src, info, dst, settings))
    out = ff.probe(dst)["audio"]
    assert [t["channels"] for t in out] == [6, 1, 2] and out[2]["lang"] == "eng"
    if container == "mkv":
        assert "Stereo" in out[2]["title"] and out[2]["bitrate"] != 448000

    def level(track, start):
        r = subprocess.run(["ffmpeg", "-hide_banner", "-ss", str(start), "-t", "3", "-i", str(dst), "-map", f"0:a:{track}", "-af", "volumedetect",
                            "-f", "null", "-"], capture_output=True, text=True, check=True)
        return float(r.stderr.split("mean_volume: ")[1].split()[0])
    assert level(2, 1.9) < -60 and level(2, 5.1) > -45  # the tone is there, and starts where it did
    est = ff.estimate([(1000, 1)], {**info, "audio": [{**t, "bitrate": 1000} for t in info["audio"]]}, settings["audio"])
    plain = ff.estimate([(1000, 1)], {**info, "audio": [{**t, "bitrate": 1000} for t in info["audio"]]}, {**settings["audio"], "add_stereo": False})
    assert est["audio"] - plain["audio"] == pytest.approx(24_000 * info["duration"])


@pytest.mark.parametrize("name", ["a.mpg", "a.avi"])
def test_copying_video_that_lacks_some_timestamps(tmp_path, name):
    src = tmp_path / name  # these store no display time for B-frames, which MKV needs
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25", "-t", 4, "-c:v", "mpeg4" if name == "a.avi" else "mpeg2video",
           "-q:v", 4, "-bf", 2, src)
    out = _made(src, tmp_path / "out.mkv", {"encoder": "copy", "quality": None})
    assert out["duration"] == pytest.approx(4, abs=0.2)


def test_a_label_only_in_the_container_is_kept(tmp_path):
    """VP9 has no field for the kind of HDR, and some HEVC leaves it out: the frames come out unlabelled."""
    raw, src, out = tmp_path / "raw.mkv", tmp_path / "src.mkv", tmp_path / "out.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24,format=yuv420p10le", "-t", "2",
                    "-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-crf", "10", "-b:v", "0", str(raw)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(raw), "-c", "copy", "-color_primaries", "bt2020", "-color_trc", "smpte2084",
                    "-colorspace", "bt2020nc", str(src)], check=True)
    info = ff.probe(src)
    assert info["hdr"]
    s = {"encoder": "libx265", "quality": 14, "preset": "ultrafast", "audio": {"mode": "copy"}}
    ff.encode(src, out, s, info, lambda f: None, lambda p: None)
    ff.check_output(src, info, out, s)
    assert ff.probe(out)["color"] == info["color"]
    same = "settb=AVTB,setpts=N,setparams=color_primaries=unknown:color_trc=unknown:colorspace=unknown"
    r = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(out), "-i", str(raw), "-lavfi",
                        f"[0:v]{same}[a];[1:v]{same}[b];[a][b]psnr", "-f", "null", "-"], check=True, capture_output=True, text=True)
    assert float(r.stderr.rsplit("average:", 1)[-1].split()[0]) > 35  # 27 when ffmpeg converted the colours
