"""Reading a file's details, and picking the tracks to keep: app/ffmpeg/probing.py."""
import json
import subprocess
from pathlib import Path

from helpers import (
    MULTI,
    ffmpeg,
)

from app import ffmpeg as ff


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


def test_a_track_ffprobe_cannot_name_breaks_nothing(tmp_path, monkeypatch):
    src, real = tmp_path / "a.mkv", ff.probing.run
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25", "-t", 2, "-c:v", "libx264", src)
    def run(args, **k):
        r = real(args, **k)
        if "json" in args and "streams" in (data := json.loads(r.stdout)):
            r.stdout = json.dumps({**data, "streams": [{"index": 1}, *data["streams"]]})
        return r
    monkeypatch.setattr(ff.probing, "run", run)
    assert ff.probe(src)["video_codec"] == ff.quick_info(src)["codec"] == "h264"


def test_length_of_a_file_that_does_not_state_it(tmp_path):
    src = tmp_path / "live.mkv"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25", "-t", 3, "-c:v", "libx264", "-live", 1, src)
    assert "duration" not in json.loads(ff.encoders.run(["ffprobe", "-v", "error", "-show_format", "-of", "json", str(src)]).stdout)["format"]
    assert abs(ff.probe(src)["duration"] - 3) < 0.1 and abs(ff.quick_info(src)["duration"] - 3) < 0.1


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


def test_likely_saving():
    q = {"width": 1920, "height": 1080, "fps": 24.0, "duration": 100.0, "size": 200_000_000, "audio_bits": 640_000}
    video = 1920 * 1080 * 24 * 100 * ff.probing.TARGET_BPP / 8
    assert ff.likely_saving(q) == round(200_000_000 - video - 640_000 * 100 / 8)
    assert ff.likely_saving({**q, "size": 1_000}) == 0  # already small: nothing to gain, never negative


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
    assert ff.find_seek(bad, info, 20.0) == (20.0, 0.0)  # a real IDR: only the bad spots seek earlier

    def frame(*args):
        r = subprocess.run(["ffmpeg", "-v", "error", *args, "-frames:v", "1", "-f", "framemd5", "-"],
                           capture_output=True, text=True, check=True)
        return r.stdout.strip().splitlines()[-1].split(",")[-1]
    pre, off = ff.find_seek(bad, info, 18.0)
    assert frame("-ss", str(pre), "-i", str(bad), "-ss", str(off)) == frame("-i", str(bad), "-ss", "18")  # decoded from 0
    clip = tmp_path / "clip.mkv"
    ff.stills._atomic_ffmpeg(clip, ff.stills._clip_cmd(bad, info, 18.0, 4.0, {"encoder": "libx264", "quality": 30}, clip), "encode")
    n = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0",
                        str(clip)], capture_output=True, text=True, check=True).stdout.strip()
    assert int(n) == 96  # 4 s at 24 fps, not the empty clip a late seek gives
    assert ff.quality.vmaf(bad, info, 18.0, 4.0, clip, (320, 240)) > 50


def test_probe_finds_dynamic_hdr(tmp_path, monkeypatch):
    """HDR10+ sits on the frames, so only an HDR10 (PQ) file is searched for it."""
    from app.ffmpeg import probing
    hdr, sdr = tmp_path / "hdr.mkv", tmp_path / "sdr.mkv"
    pq = "setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc"
    for out, vf in ((hdr, pq), (sdr, "null")):
        ffmpeg("-f", "lavfi", "-i", f"testsrc2=d=1:s=320x180:r=10,format=yuv420p10le,{vf}", "-c:v", "libx265",
               "-x265-params", "log-level=none", out)
    assert ff.probe(hdr)["dynamic_hdr"] == []
    monkeypatch.setattr(probing, "side_data", lambda *a: {probing.HDR10_PLUS, "Mastering display metadata"})
    assert ff.probe(hdr)["dynamic_hdr"] == ["HDR10+"]
    found = ff.probe(sdr)
    assert found["dynamic_hdr"] == [] and found["hdr_unsure"]  # HDR data but no label: said, not guessed


def test_a_light_level_of_zero_is_not_counted(monkeypatch):
    """An MKV leaves it out, which failed good encodes of files that have one."""
    from app.ffmpeg import probing

    def found(content, average):
        out = json.dumps({"streams": [{}], "frames": [{"side_data_list": [
            {"side_data_type": probing.MASTERING},
            {"side_data_type": probing.LIGHT_LEVEL, "max_content": content, "max_average": average}]}]})
        monkeypatch.setattr(probing, "run", lambda *a, **k: subprocess.CompletedProcess([], 0, out, ""))
        return probing.side_data("x.mkv", 0)
    assert found(0, 0) == {probing.MASTERING}
    assert found(1000, 400) == found(1000, 0) == found(0, 400) == {probing.MASTERING, probing.LIGHT_LEVEL}


def test_probe_names_dolby_vision_profiles():
    """The two dovi files are ffmpeg's own test samples (fate-suite.ffmpeg.org/mov): 10 black frames each."""
    here = Path(__file__).parent
    five, eight = ff.probe(here / "dovi-p5.mp4"), ff.probe(here / "dovi-p81.mp4")
    assert five["hdr"] and five["dv_only"] and five["hdr_formats"] == ["Dolby Vision 5"]  # its own tags say nothing
    assert not eight["dv_only"] and eight["hdr_formats"] == ["Dolby Vision 8.1", "HDR10"]


def test_data_tracks_that_no_output_has_are_named():
    def kinds(*streams, **more):
        return ff.probing._data_tracks({"streams": [
            {"codec_type": "data", "codec_tag_string": tag, "codec_name": codec} for tag, codec in streams], **more})
    assert kinds(("gpmd", "bin_data"), ("KLVA", "klv"), ("[6][0][0][0]", "bin_data")) == ["KLVA", "bin_data", "gpmd"]
    assert kinds(("tmcd", "unknown"), ("text", "bin_data"), ("[134][0][0][0]", "scte_35"), chapters=[{}]) == []
    assert ff.probing._data_tracks({"streams": [{"index": 2}]}) == ["unknown"]  # ffprobe can't tell what it is
    assert ff.dropped_tracks({"more_videos": 1, "data": ["gpmd"]}) == ["extra video tracks", "data tracks (gpmd)"]
    assert ff.dropped_tracks({"subs": [{"codec": "subrip"}, {"codec": "dvb_teletext"}]}) == ["teletext or EIA-608 subtitles"]


def test_what_a_video_holds_beside_its_picture_is_named():
    extras = ff.probing._picture_extras
    assert extras({"tags": {"stereo_mode": "block_lr"}}) == extras({"view_ids_available": "1,0"}) == ["second eye (3D)"]
    assert extras({"tags": {"alpha_mode": "1"}}) == extras({"pix_fmt": "yuva444p10le"}) == ["transparency"]
    assert extras({"tags": {"stereo_mode": "left_right"}, "pix_fmt": "yuv420p10le", "view_ids_available": ""}) == []
    info = {"picture_extras": ["transparency"]}
    assert ff.dropped_tracks(info, {"encoder": "libx265"}) == ["transparency"] and ff.dropped_tracks(info, {"encoder": "copy"}) == []
