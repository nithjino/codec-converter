"""Turning settings into ffmpeg arguments, and what to recommend: app/ffmpeg/commands.py, sizes.py and hdr.py."""
import itertools

import pytest
from helpers import HDR_INFO, MULTI

from app import ffmpeg as ff

LABEL = "setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc"  # HDR_INFO's, on its frames first


@pytest.mark.parametrize("duration,n", [(60, 3), (300, 3), (1800, 10), (7200, 40), (2700, 15)])
def test_screenshot_count_and_spacing(duration, n):
    ts = ff.screenshot_times(duration)
    assert len(ts) == n
    gaps = {round(b - a, 2) for a, b in itertools.pairwise(ts)}
    assert len(gaps) == 1  # evenly spaced
    assert 0 < ts[0] and ts[-1] < duration
    assert ts[0] == pytest.approx(duration - ts[-1], abs=0.01)  # same margin at both ends


@pytest.mark.parametrize("minutes,n", [(1, 3), (5, 5), (10, 10), (15, 11), (20, 12), (22, 12), (30, 15), (45, 22), (60, 30),
                                       (61, 30), (90, 30), (120, 40), (600, 200)])
def test_preview_frame_count(minutes, n):
    assert len(ff.preview_times(minutes * 60)) == n


def test_hdr_args_keep_10bit_and_colour():
    a = ff.video_args({"encoder": "libx265", "quality": 22, "preset": "slow"}, HDR_INFO)
    assert a[a.index("-pix_fmt") + 1] == "yuv420p10le"
    assert a[a.index("-color_trc") + 1] == "smpte2084"
    assert a[a.index("-color_primaries") + 1] == "bt2020"
    assert a[a.index("-enc_time_base") + 1] == "demux"  # else files stating half their real frame rate lose frames
    v = ff.video_args({"encoder": "hevc_vaapi", "quality": 24}, HDR_INFO)
    assert v[v.index("-vf") + 1] == LABEL + ",format=p010|vaapi,hwupload,scale_vaapi=w=3840:h=2160:format=p010" and "CQP" in v
    assert "-noautoscale" in v  # else a picture size that changes mid-file fails the encode
    h = ff.video_args({"encoder": "h264_vaapi", "quality": 24}, {**HDR_INFO, "hdr": False})  # 8-bit only encoder
    assert h[h.index("-vf") + 1].endswith("format=nv12") and "-color_trc" not in h
    assert ff.video_args({"encoder": "hevc_vaapi", "quality": 24}, {**HDR_INFO, "dv_profile": 8})  # has an HDR10 base
    with pytest.raises(ValueError, match="h264_vaapi is 8-bit"):  # refused before any work, not after the encode
        ff.video_args({"encoder": "h264_vaapi", "quality": 24}, HDR_INFO)
    eight = ff.video_args({"encoder": "libx265"}, {**HDR_INFO, "ten_bit": False})  # an 8-bit HDR file keeps its tags too
    assert "smpte2084" in eight and "yuv420p10le" in eight


def test_downscale_args():
    assert ff.sizes.scaled_size(HDR_INFO, None) is None
    assert ff.sizes.scaled_size(HDR_INFO, 2160) is None  # never upscale
    assert ff.sizes.scaled_size(HDR_INFO, 1080) == (1920, 1080)
    assert ff.sizes.scaled_size({**HDR_INFO, "width": 1998, "height": 1080}, 720) == (1332, 720)  # even width
    v = ff.video_args({"encoder": "hevc_vaapi", "quality": 24, "max_height": 1080}, HDR_INFO)
    assert v[v.index("-vf") + 1] == LABEL + ",format=p010|vaapi,hwupload,scale_vaapi=w=1920:h=1080:format=p010"
    c = ff.video_args({"encoder": "libx265", "quality": 24, "max_height": 720}, HDR_INFO)
    assert c[c.index("-vf") + 1] == LABEL + ",scale=1280:720:flags=lanczos" and "yuv420p10le" in c
    plain = ff.video_args({"encoder": "libx265", "quality": 24}, HDR_INFO)
    assert plain[plain.index("-vf") + 1] == LABEL  # nothing else touches the picture
    assert ff.settings_key({"encoder": "libx265", "max_height": 720}) != ff.settings_key({"encoder": "libx265"})
    with pytest.raises(ValueError):
        ff.sizes.scaled_size(HDR_INFO, 999)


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
    assert ff.hdr_losses({"encoder": "copy"}, {**info, "dv_apart": True}) == ["Dolby Vision"]  # in a second video track


GPU, VULKAN, CPU = ({"name": n, "label": n, "fps4k": 50.0} for n in ("vaapi", "libplacebo", "cpu"))


def test_dolby_vision_is_kept_only_where_it_stays_valid():
    info = {**HDR_INFO, "dynamic_hdr": ["Dolby Vision"], "dv_profile": 8, "dv_compat": 1}
    def kept(encoder="libx265", more=None, **settings):
        return not ff.hdr_losses({"encoder": encoder, **settings}, {**info, **(more or {})})
    assert kept() and kept("libsvtav1") and kept(max_height=2160)
    assert not kept("hevc_vaapi") and not kept(max_height=1080) and not kept(crop=[3840, 1600, 0, 280])
    assert not kept(more={"dv_profile": 7, "dv_compat": 6}) and not kept(more={"dv_compat": 2}) and not kept(more={"dv_compat": 4})
    hlg = {**info["color"], "color_transfer": "arib-std-b67"}
    assert kept(more={"dv_compat": 4, "color": hlg})
    # x265 takes only its last -x265-params, so the animation tuning has to share them
    args = ff.video_args({"encoder": "libx265", "anime": True}, info)
    assert args.count("-x265-params") == 1 and "aq-mode=3" in " ".join(args) and "vbv-maxrate" in " ".join(args)


def test_each_file_gets_a_tonemapper_that_can_read_it(monkeypatch):
    hdr10, only = {**HDR_INFO, "mastered": True}, {**HDR_INFO, "dv_profile": 5, "dv_only": True}
    hlg = {**HDR_INFO, "color": {**HDR_INFO["color"], "color_transfer": "arib-std-b67"}}
    def names(found):
        monkeypatch.setattr(ff.options, "TONEMAP", found)
        return [(ff.tonemapper_for(i) or {}).get("name") for i in (hdr10, HDR_INFO, hlg, only)]
    assert names({**GPU, "also": VULKAN}) == ["vaapi", "libplacebo", "libplacebo", "libplacebo"]
    assert names({**GPU, "also": CPU}) == ["vaapi", "cpu", "cpu", None]
    assert names(GPU) == ["vaapi", None, None, None]
    assert names(None) == [None] * 4
    for s in ({"encoder": "libx265"}, {"encoder": "libx265", "tonemap": True}):  # green and purple, HDR or SDR
        with pytest.raises(ValueError, match="green and purple"):
            ff.video_args(s, only)
    monkeypatch.setattr(ff.options, "TONEMAP", VULKAN)
    args = ff.video_args({"encoder": "libx265", "crop": [3840, 1600, 0, 280]}, only)
    assert args[args.index("-vf") + 1].startswith("libplacebo=")  # first: a crop could drop the data it reads


def test_the_page_is_told_what_becomes_of_hdr(monkeypatch):
    def told(info, encoder="hevc_vaapi", tool=VULKAN, **settings):
        monkeypatch.setattr(ff.options, "TONEMAP", tool)
        r = ff.hdr_report({"encoder": encoder, **settings}, {**HDR_INFO, **info})
        return r["output"], " ".join(r["notes"])
    assert ff.hdr_report({"encoder": "libx265"}, {**HDR_INFO, "hdr": False}) is None
    assert told({"hdr_formats": ["HDR10"]}) == ("HDR10", "")
    dv = {"hdr_formats": ["Dolby Vision 8.1", "HDR10+", "HDR10"], "dynamic_hdr": ["Dolby Vision", "HDR10+"], "dv_profile": 8, "dv_compat": 1}
    out, why = told(dv)
    assert out == "HDR10" and "hevc_vaapi can't write it" in why and "HDR10+ is dropped" in why
    out, why = told(dv, "libsvtav1")
    assert out == "Dolby Vision 10.1, HDR10" and "Dolby Vision is dropped" not in why and "HDR10+ is dropped" in why
    assert "full size" in told(dv, "libx265", max_height=720)[1]
    assert told(dv, "copy") == ("Dolby Vision 8.1, HDR10+, HDR10", "")
    assert "can't read Dolby Vision" in told(dv, tool=CPU, tonemap=True)[1]
    assert "can't read Dolby Vision" not in told(dv, tonemap=True)[1]
    only = {"hdr_formats": ["Dolby Vision 5"], "dynamic_hdr": ["Dolby Vision"], "dv_profile": 5, "dv_only": True}
    assert told(only)[0] == "HDR10" and "converted to HDR10" in told(only)[1]
    assert told(only, tool=CPU)[0] is None and told({"hdr_formats": ["HDR10"]}, "h264_vaapi")[0] is None
    assert "H.264" in told({"hdr_formats": ["HDR10"]}, "libx264")[1]
    unsure = {"hdr": False, "hdr_unsure": True, "hdr_formats": ["HDR without a label"]}
    assert "isn't tonemapped" in told(unsure, tonemap=True)[1]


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


def test_a_language_has_several_codes():
    ok = ff.probing._lang_ok
    assert all(ok(code, ["ger"]) for code in ("ger", "deu", "de", "de-AT", "GER", "und", "mul", None)) and ok("ger", ["de"])
    assert not any(ok(code, ["ger"]) for code in ("eng", "en", "dut"))


def test_film_grain_only_where_an_encoder_can():
    info = {**HDR_INFO, "hdr": False}
    args = ff.video_args({"encoder": "libsvtav1", "quality": 30, "grain": 15}, info)
    assert args[args.index("-svtav1-params") + 1] == "film-grain=15:film-grain-denoise=1"
    assert "-svtav1-params" not in ff.video_args({"encoder": "libsvtav1", "quality": 30}, info)
    with pytest.raises(ValueError, match="film grain"):
        ff.video_args({"encoder": "libx265", "quality": 30, "grain": 15}, info)


def test_label_names_only_what_the_file_says():
    def of(hdr=False, **color):
        return ff.hdr.label({"hdr": hdr, "color": {"color_primaries": None, "color_transfer": None, "color_space": None, **color}})
    assert of() == of(color_primaries="reserved", color_space="unknown") == []  # setparams refuses "reserved"
    assert of(color_space="smpte170m", color_transfer="bt709") == ["setparams=color_trc=bt709:colorspace=smpte170m"]
    assert of(True, color_transfer="smpte2084") == ["setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc"]
    assert ff.hdr.label({"hdr": True, "dv_only": True, "color": {"color_transfer": "smpte2084"}}) == []
