"""Turning settings into ffmpeg arguments, and what to recommend: app/ffmpeg/commands.py."""
import itertools

import pytest
from helpers import HDR_INFO, MULTI

from app import ffmpeg as ff


@pytest.mark.parametrize("duration,n", [(60, 3), (300, 3), (1800, 10), (7200, 40), (2700, 15)])
def test_screenshot_count_and_spacing(duration, n):
    ts = ff.screenshot_times(duration)
    assert len(ts) == n
    gaps = {round(b - a, 2) for a, b in itertools.pairwise(ts)}
    assert len(gaps) == 1  # evenly spaced
    assert 0 < ts[0] and ts[-1] < duration
    assert ts[0] == pytest.approx(duration - ts[-1], abs=0.01)  # same margin at both ends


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


def test_encode_cmd_keeps_only_chosen_languages():
    s = {"encoder": "libx265", "quality": 22, "preset": "medium", "audio": {"mode": "copy", "langs": ["ger"]}}
    cmd = ff.commands.encode_cmd("in.mkv", "out.mkv", s, MULTI)
    maps = [cmd[i + 1] for i, x in enumerate(cmd) if x == "-map"]
    assert maps == ["0:0", "0:2", "0:3", "0:5", "0:6", "0:7", "0:t?"]
    # codec options follow the kept subtitles' output order: ger mov_text is now the first one
    assert cmd[cmd.index("-c:s:0") + 1] == "srt" and "-c:s:3" not in cmd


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


def test_only_a_copied_video_keeps_dynamic_hdr():
    info = {**HDR_INFO, "dynamic_hdr": ["Dolby Vision", "HDR10+"]}
    assert ff.hdr_losses({"encoder": "libx265"}, info) == ["Dolby Vision", "HDR10+"]
    assert ff.hdr_losses({"encoder": "copy"}, info) == []
    assert ff.hdr_losses({"encoder": "libx265", "tonemap": True}, info) == []  # asked to give up its HDR
    assert ff.hdr_losses({"encoder": "libx265"}, HDR_INFO) == []
    av1 = {**HDR_INFO, "dv_profile": 10}
    assert ff.video_args({"encoder": "libsvtav1"}, {**av1, "dv_compat": 1})
    with pytest.raises(ValueError, match="profile 10"):  # like profile 5: no HDR10 picture underneath
        ff.video_args({"encoder": "libsvtav1"}, {**av1, "dv_compat": 0})


def test_extra_stereo_only_where_a_language_has_none():
    def pick(*tracks, **audio):
        info = {"audio": [{"index": i, "channels": ch, "lang": lang, "title": title} for i, (ch, lang, title) in enumerate(tracks, 1)],
                "subs": []}
        t = ff.probing.stereo_source({"audio": {"add_stereo": True, **audio}}, info)
        return t and t["index"]
    assert pick((6, "eng", None)) == 1
    assert pick((6, "eng", None), add_stereo=False) is None
    assert pick((2, "eng", None)) is None and pick((1, "eng", None)) is None and pick() is None
    assert pick((8, "eng", None), (2, "eng", None)) is None
    assert pick((6, "eng", None), (2, "eng", "Director's Commentary"), (2, "ger", None)) == 1
    assert pick((6, "ger", None), (6, "eng", None), langs=["eng"]) == 2


def test_film_grain_only_where_an_encoder_can():
    info = {**HDR_INFO, "hdr": False}
    args = ff.video_args({"encoder": "libsvtav1", "quality": 30, "grain": 15}, info)
    assert args[args.index("-svtav1-params") + 1] == "film-grain=15:film-grain-denoise=1"
    assert "-svtav1-params" not in ff.video_args({"encoder": "libsvtav1", "quality": 30}, info)
    with pytest.raises(ValueError, match="film grain"):
        ff.video_args({"encoder": "libx265", "quality": 30, "grain": 15}, info)
