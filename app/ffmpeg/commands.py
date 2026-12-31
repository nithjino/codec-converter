"""Settings into ffmpeg arguments: the recommended encoder, video, audio, and fitting a size limit."""
import re

from . import options
from .encoders import ENCODERS, hw_input_args, source_in
from .hdr import (
    SDR_TAGS,
    dv_to_hdr10,
    hdr_blocked,
    hdr_report,
    keeps_dv,
    label,
    tonemap_args,
    tonemaps,
)
from .probing import (
    MP4_AUDIO,
    MP4_VIDEO,
    TAG,
    find_seek,
    is_mp4,
    kept_streams,
    output_streams,
    ss_args,
    stereo_source,
)
from .sizes import FIT_HEIGHTS, crop_of, out_size, padded_size, scaled_size

# Best size-for-quality first. On real films (RX 7800 XT) av1_vaapi q80 and hevc_vaapi q24 both average
# VMAF ~95 (the usual "can't tell" bar), AV1 ~20% smaller. H.264 is never recommended. GPU before CPU:
# libsvtav1 is ~30% smaller again at the same VMAF but takes hours per film.
_RECOMMEND_ORDER = ["av1_vaapi", "av1_nvenc", "av1_qsv", "hevc_vaapi", "hevc_nvenc", "hevc_qsv",
                    "hevc_videotoolbox", "libsvtav1", "libx265"]
# "For quality": the same VMAF target in a smaller file, at CPU speed. GPU encoders follow for machines without a
# working CPU encoder, so both goals always have an answer.
_QUALITY_ORDER = ["libsvtav1", "libx265", *(n for n in _RECOMMEND_ORDER if ENCODERS[n]["kind"] != "cpu")]
_CPU_WHY = {
    "libsvtav1": "AV1 on the CPU (SVT-AV1): about 30% smaller than the GPU's AV1 at the same VMAF, but many times "
                 "slower: a film can take hours.",
    "libx265": "HEVC on the CPU (x265): smaller than GPU HEVC at the same VMAF, but much slower.",
}
_LOSSLESS_AUDIO = ("truehd", "mlp", "flac", "alac", "pcm_")


# Anime and other animation: flat colour and clean lines band and smear in ways live action doesn't. Known from the
# path only. shortcut: names, not pixels; the Content menu overrides it when a file is filed somewhere unexpected.
_ANIME_PATH = re.compile(r"anime|animation|animated|cartoon|(^|/)\[[^\]/]+\][^/]*$", re.IGNORECASE)


def looks_like_anime(rel_path):
    """True for paths like Anime/..., .../Animation/... or fansub-style names: "[Group] Title - 01.mkv"."""
    return bool(_ANIME_PATH.search(rel_path))


def recommend(info, available, anime=False, goal="speed", crop=None):
    """Settings that shrink the file without visible loss, plus the reasons, or None if nothing fits.
    goal "speed" prefers the GPU; "quality" prefers the CPU, which reaches the same VMAF in a smaller file, slowly.
    Each encoder's default quality (qdef) is its near-transparent setting."""
    usable = [n for n in (_QUALITY_ORDER if goal == "quality" else _RECOMMEND_ORDER) if n in available]
    name = next((n for n in usable if not padded_size({"encoder": n, "crop": crop}, info)), None)
    if name is None:
        return None
    e = ENCODERS[name]
    skipped = usable[:usable.index(name)]
    why = [(f"Not AV1: at {info['width']}×{info['height']} this GPU's AV1 encoder adds black rows under the picture "
            "(an RX 7000 hardware limit). HEVC keeps the exact size.")] if any(ENCODERS[n]["codec"] == "AV1" for n in skipped) else []
    why += [_CPU_WHY[name]] if goal == "quality" and name in _CPU_WHY else []
    why += [("AV1 gives the smallest files at the same quality, but older TVs and streaming sticks can't play it directly."
            if e["codec"] == "AV1" else "HEVC plays on almost any device made since 2016.")]
    if anime:
        why.append("Anime/animation (from the folder or file name): encoded in 10-bit even from an 8-bit source, "
                   "which keeps flat colour and dark gradients from banding.")
    elif info["ten_bit"] or info["hdr"]:
        why.append(f"Keeps 10-bit{' and HDR' if info['hdr'] else ''}.")
    why += (hdr_report({"encoder": name, "crop": crop}, info) or {"notes": []})["notes"]
    why.append("Keeps the source resolution; downscaling is visible on a big screen.")
    if crop:
        why.append(f"Crops the black bars: {crop[0]}×{crop[1]} of picture, no bits spent on black.")
    big = [a for a in info["audio"] if (a["codec"] or "").startswith(_LOSSLESS_AUDIO)
           or "MA" in (a["profile"] or "")]  # DTS-HD MA probes as codec "dts"
    big_bytes = sum((a["bitrate"] or 0) * info["duration"] / 8 for a in big)
    audio, kbps = "copy", None
    if big and all((a["codec"] or "").startswith(("flac", "alac", "pcm_")) for a in big):
        # no Atmos/DTS:X to lose in these, so Opus is transparent at a fraction of the size (common on anime BDs)
        ch = max(a["channels"] or 2 for a in info["audio"])
        audio, kbps = "opus", track_kbps(ch)
        why.append(f"Audio to Opus {kbps} kbps per track: the {', '.join(sorted({a['codec'] for a in big}))} tracks are "
                   "lossless but carry no Atmos/DTS:X, and Opus at this rate sounds the same at a fraction of the size.")
    elif big_bytes > 0.25 * info["size"]:
        why.append(f"Audio is copied. The lossless tracks take about {big_bytes / 1e9:.1f} GB; "
                   "re-encoding them to Opus would save most of that but drops Atmos/DTS:X.")
    else:
        why.append("Audio is copied as-is; it's a small part of the file.")
    return {"encoder": name, "quality": e["qdef"], "preset": e["pdef"], "max_height": None, "audio": audio,
            "kbps": kbps, "anime": anime, "why": why}


def screenshot_times(duration, n=None):
    """n shots, or 10 per 30 min (min 3), centred in equal slices so we skip black first/last frames."""
    n = n or max(3, round(10 * duration / 1800))
    return [round(duration * (i + 0.5) / n, 3) for i in range(n)]


def preview_times(duration):
    """The preview's frames: one a minute up to 10 minutes (min 3), 12 for 20, 15 for 30, 30 from an hour to 90 minutes,
    then 10 per 30. Apart from sample_times, where more would slow every size estimate."""
    m = duration / 60
    return screenshot_times(duration, round(max(3, min(m, 8 + m / 5), min(m / 2, 30), m / 3)))


def sample_times(info):
    """screenshot_times, inside the part a trim keeps."""
    at = info["clip"][0] if info.get("clip") else 0
    return [round(at + t, 3) for t in screenshot_times(length(info))]


# ---------- arg building ----------

def ten_bit(settings, info):
    """Whether the encode is 10-bit. 10-bit anime from an 8-bit source: no banding in flat colour. Not H.264: few
    devices play 10-bit H.264."""
    e = ENCODERS[settings["encoder"]]
    if e["kind"] == "copy":
        return info["ten_bit"]
    if info["hdr"] and not tonemaps(settings, info):  # some HDR files are 8-bit; without its colour tags it's no longer HDR
        return e["ten_bit"]
    return e["ten_bit"] and (info["ten_bit"] or (bool(settings.get("anime")) and e["codec"] != "H.264"))


# Film on TV or DVD has its frames' lines spread over neighbouring frames: fieldmatch puts them back together, with
# nothing lost. Frames it can't mend, such as ones from a video camera, it marks for bwdif, which rebuilds half the
# lines. Its marks decide, never the file's flags, which are often wrong. One frame out per frame in, at its time.
DEINT = "fieldmatch=combmatch=full:combpel=24,bwdif=mode=send_frame:deint=interlaced"


def prepare(info, crop, tm):
    """The filters that come before scaling and the GPU upload: comb lines, black bars, then colours. They take CPU frames."""
    cut = [f"crop={crop[0]}:{crop[1]}:{crop[2]}:{crop[3]}"] if crop else []  # early: no work spent on the bars
    cut = [DEINT, *cut] if info.get("interlaced") else cut  # before the crop, which could shift the lines
    colour = [tm] if tm else label(info) or dv_to_hdr10(info)
    # other filters can drop the Dolby Vision data that the colours are worked out from
    return [*colour, *cut] if info.get("dv_profile") else [*cut, *colour]


def _x265_params(anime, info, name, dv):
    """An encoder's animation options, plus those that write Dolby Vision."""
    if not dv:
        return anime
    if name != "libx265":
        return [*anime, "-dolbyvision", "1"]
    # x265 writes it only with a cap on the bitrate. This one is far above what a film needs, so the quality decides
    kbps = 160_000 if min(info["width"], info["height"]) > 1080 else 40_000
    cap = f"vbv-maxrate={kbps}:vbv-bufsize={kbps}"
    return ["-x265-params", f"{anime[1]}:{cap}" if anime else cap, "-dolbyvision", "1"]


def video_args(settings, info):
    """Encoder args for the video stream. settings: {encoder, quality, preset}."""
    name = settings["encoder"]
    e = ENCODERS[name]
    if e["kind"] == "copy":
        if is_mp4(settings) and info["video_codec"] not in MP4_VIDEO:
            raise ValueError(f"MP4 can't hold {info['video_codec']} video as it is; choose an encoder to convert it")
        if info.get("clip"):
            raise ValueError("a trim can only start on any frame if the video is re-encoded; choose an encoder")
        return ["-c:v", "copy"]
    if why := hdr_blocked(settings, info):
        raise ValueError(why)
    # encoders here mark every frame progressive, so players would show the comb lines
    if info.get("interlaced") and not (
            options.DEINTERLACE or info.get("deinterlace") or settings.get("deinterlace")):
        raise ValueError("interlaced video can't be encoded: the output would show comb lines on movement. "
                         "Deinterlace in Settings, Video, removes them")
    anime = settings.get("anime")
    ten = ten_bit(settings, info)
    crop = crop_of(settings)
    size = scaled_size(info, settings.get("max_height"), crop)
    _, tm = tonemap_args(settings, info)
    cut = prepare(info, crop, tm)
    # Timestamps keep the source's own clock. Without it the encoder ticks at the stated frame rate, and a file that
    # states 15 fps but holds 30 (some old MKV remuxes) loses every other frame: choppy encodes, previews one
    # frame off, VMAF pairing the wrong frames.
    args = ["-enc_time_base", "demux"]
    if e["kind"] == "vaapi":
        # GPU-decoded frames pass format and hwupload untouched, and crop only marks the box on them; CPU-decoded
        # ones are cropped and converted here, then uploaded. scale_vaapi then cuts, converts and scales on the GPU.
        # Its size is always given: without one it passes frames through and the crop is lost.
        fmt = "p010" if ten else "nv12"
        w, h = out_size(settings, info)
        # -noautoscale: when the picture size changes mid-file, ffmpeg adds a CPU scaler after these filters, which can't
        # take GPU frames. scale_vaapi already gives every frame the one size.
        args += ["-noautoscale", "-vf",
                 ",".join([*cut, f"format={fmt}|vaapi", "hwupload", f"scale_vaapi=w={w}:h={h}:format={fmt}"])]
    else:
        if vf := cut + ([f"scale={size[0]}:{size[1]}:flags=lanczos"] if size else []):
            args += ["-vf", ",".join(vf)]
        if e["kind"] == "cpu":
            args += ["-pix_fmt", "yuv420p10le" if ten else "yuv420p"]
        else:
            args += ["-pix_fmt", "p010le" if ten else "nv12"]
    q = int(settings.get("quality", e["qdef"]))
    if not e["qmin"] <= q <= e["qmax"]:
        raise ValueError(f"quality {q} out of range for {name}")
    rate = [e["qflag"], str(q)] if not settings.get("video_kbps") else ["-b:v", f"{settings['video_kbps']}k"]
    if (grain := settings.get("grain")) and not e["grain"]:
        raise ValueError(f"{name} can't recreate film grain")
    args += ["-c:v", name, *e["extra"], *_x265_params(e["anime"] if anime else [], info, name, keeps_dv(settings, info)), *(x.format(grain) for x in e["grain"] if grain), *rate]
    preset = settings.get("preset") or e["pdef"]
    if e["presets"]:
        if preset not in e["presets"]:
            raise ValueError(f"bad preset {preset!r} for {name}")
        args += ["-preset", preset]
    if tm:
        args += SDR_TAGS
    elif ten:  # keep HDR/colour tags; without them players show washed-out or wrong colours
        for flag, key in (("-color_primaries", "color_primaries"), ("-color_trc", "color_transfer"),
                          ("-colorspace", "color_space")):
            if info["color"].get(key) not in (None, "unknown"):
                args += [flag, info["color"][key]]
    return args


AUDIO_CODECS = {"opus": "libopus", "aac": "aac"}
AUDIO_KBPS = (96, 128, 192, 256, 384, 512)  # the page's audio bitrate choices


def audio_retry_settings(settings, info, codec):
    """settings with the audio re-encoded to codec, at the page's bitrate nearest the kept tracks' highest.
    Every kept audio track is re-encoded: the audio settings are one for the whole file."""
    a = settings.get("audio") or {}
    rates = [t["bitrate"] for t in kept_streams(info, a.get("langs"))[0] if t["bitrate"]]
    kbps = min(AUDIO_KBPS, key=lambda k: abs(k * 1000 - max(rates))) if rates else 192
    return {**settings, "audio": {**a, "mode": codec, "kbps": kbps}}


def track_kbps(channels):
    """A bitrate at which Opus or AAC sounds like the original."""
    return 192 if channels <= 2 else 384 if channels <= 6 else 512


STEREO_KBPS = 192
# Speech is in the centre channel, which a plain downmix buries under the rest. loudnorm evens out loud and quiet parts;
# it works at 192 kHz, hence the resample
_STEREO_MIX = ("aformat=channel_layouts=5.1,pan=stereo|FL<FC+0.6*FL+0.4*BL|FR<FC+0.6*FR+0.4*BR,"
               "loudnorm=I=-16:TP=-1.5:LRA=11,aresample=48000")


def stereo_args(settings, info):
    """(map, options) of the extra stereo track, which comes after the other audio."""
    if not (src := stereo_source(settings, info)):
        return [], []
    n = len(output_streams(settings, info)[0])
    return ["-map", f"0:{src['index']}"], [
        f"-c:a:{n}", "aac", f"-b:a:{n}", f"{STEREO_KBPS}k", f"-filter:a:{n}", _STEREO_MIX, f"-disposition:a:{n}", "0",
        f"-metadata:s:a:{n}", "title=Stereo (clear dialogue)",
        # the surround track's bitrate, which mkvmerge writes as a tag
        *(x for k in ("BPS", "BPS-eng") for x in (f"-metadata:s:a:{n}", f"{k}="))]


def audio_args(settings, info):
    a = settings.get("audio") or {"mode": "copy"}
    if a.get("mode", "copy") == "copy":
        args = ["-c:a", "copy"]
        for i, t in enumerate(kept_streams(info, a.get("langs"))[0]):
            if is_mp4(settings) and t["codec"] not in MP4_AUDIO:
                args += [f"-c:a:{i}", "aac", f"-b:a:{i}", f"{track_kbps(t.get('channels') or 2)}k"]
            elif t.get("codec") == "pcm_bluray":  # MKV can't hold it; FLAC keeps every sample
                args += [f"-c:a:{i}", "flac"]
        return args
    codec = AUDIO_CODECS[a["mode"]]
    kbps = int(a.get("kbps", 128))
    if not 32 <= kbps <= 1024:
        raise ValueError("audio bitrate out of range")
    args = ["-c:a", codec, "-b:a", f"{kbps}k"]
    if codec == "libopus":  # libopus rejects "5.1(side)" etc; normalise layouts it can map
        for i, t in enumerate(kept_streams(info, a.get("langs"))[0]):  # only ever a bigger one: 2.1 as stereo loses its bass
            args += [f"-filter:a:{i}", "aformat=channel_layouts=7.1|5.1" + ("" if (t.get("channels") or 0) > 2 else "|stereo|mono")]
    if a.get("stereo"):
        args += ["-ac", "2"]
    return args


def gpu_decodes(settings, info):
    """Whether an encode decodes its source on the GPU; the tonemappers, the deinterlacer and the filter that turns a
    rotated picture upright take CPU frames."""
    return (options.GPU_DECODE and settings.get("encoder") != "copy"
            and not (tonemaps(settings, info) or info.get("dv_only") or info.get("interlaced") or info.get("rotation")))


def trimmed(info, trim):
    """info for only [start, end] seconds of the file (either may be None), as info["clip"] = (start, seconds)."""
    if not trim or not any(trim):
        return info
    start, end = max(0.0, trim[0] or 0.0), min(trim[1] or info["duration"], info["duration"])
    if not end - start >= 0.5:  # also rejects NaN
        raise ValueError(f"the trim must end after it starts, inside the video's {info['duration']:.1f} s")
    return {**info, "clip": (start, end - start)}


def length(info):
    """Seconds of video the output will have."""
    return info["clip"][1] if info.get("clip") else info["duration"]


def input_args(src, settings, info, gpu_decode):
    """Everything up to the video's -map: devices, decoding, the source, and the part of it a trim keeps."""
    copy = settings["encoder"] == "copy"
    seek, cut = [], []
    if info.get("clip"):
        start, secs = info["clip"]
        # always a second early, then cut on the way out: copied audio starts wherever the seek lands, so cut only on
        # the way in, it would play up to a keyframe's length of sound before the first picture
        pre = find_seek(src, info, max(0.0, start - 1))[0]
        seek, cut = ss_args(pre), ["-ss", str(start - pre), "-t", str(secs), "-map_chapters", "-1"]
    return [*hw_input_args(settings["encoder"], gpu_decode and gpu_decodes(settings, info)),
            *tonemap_args(settings, info)[0], *(["-fflags", "+genpts"] if copy else source_in(info)), *seek, "-i", str(src), *cut,
            "-map", f"0:{info['video_index']}"]


# Where phones write where a clip was filmed. Dropped from files made to be sent to someone
_LOCATION = ("location", "location-eng", "com.apple.quicktime.location.ISO6709")


def encode_cmd(src, dst, settings, info, gpu_decode=True, covers=()):
    """covers: the files save_covers made of info["covers"], attached after the source's own attachments."""
    audio, subs = output_streams(settings, info)
    copy, mp4 = settings["encoder"] == "copy", is_mp4(settings)
    sub_args = []
    for i, s in enumerate(subs):  # mov_text (mp4) can't go into mkv as-is, and is the only kind that goes into mp4
        sub_args += [f"-c:s:{i}", "mov_text" if mp4 else "srt" if s["codec"] == "mov_text" else "copy"]
    # by name, since MP4's names don't reach the output by themselves
    names = [x for kind, tracks in (("a", audio), ("s", subs)) for i, t in enumerate(tracks) if t.get("title")
             for x in (f"-metadata:s:{kind}:{i}", f"title={t['title']}")]
    stereo_map, stereo = stereo_args(settings, info)
    maps = [*(x for s in audio for x in ("-map", f"0:{s['index']}")), *stereo_map,
            *(x for s in subs for x in ("-map", f"0:{s['index']}"))]
    for i, (path, c) in enumerate(zip(covers, info.get("covers", [])), info.get("attachments", 0)):
        kind = {"mjpeg": "jpeg"}.get(c["codec"], c["codec"]) or "jpeg"  # None: a format ffmpeg can't name
        sub_args += ["-attach", str(path), f"-metadata:s:t:{i}", f"mimetype=image/{kind}",
                     f"-metadata:s:t:{i}", f"filename={c['name'] or 'cover.' + kind.replace('jpeg', 'jpg')}"]
    out = (info["video_codec"] if copy else {"HEVC": "hevc"}.get(ENCODERS[settings["encoder"]]["codec"]))
    # GPU drivers write stream headers that differ from the ones ffmpeg keeps, and hvc1 keeps only ffmpeg's: the picture
    # broke on AMD. extract_extradata hands MP4 the driver's own
    bsf = ["-bsf:v", "extract_extradata"] if mp4 and out == "hevc" and not copy else []
    # faststart: a browser can play it before it's all there. use_metadata_tags: else MP4 drops our tag
    # Apple players refuse HEVC under its other name, and Dolby Vision that only plays as such has its own
    fmt = [*(["-tag:v", "dvh1" if copy and info.get("dv_only") else "hvc1"] if out == "hevc" else []),
           *(["-strict", "unofficial"] if info.get("dv_profile") else []),  # else ffmpeg leaves the Dolby Vision label out
           "-movflags", "+faststart+use_metadata_tags", "-f", "mp4"] if mp4 else ["-f", "matroska"]
    # an encode of ours that's only copied stays marked as an encode
    tag = [] if copy and info.get("tagged") else ["-metadata", f"{TAG}={settings['encoder']} q{settings.get('quality')}"]
    return ["ffmpeg", "-hide_banner", "-nostdin", "-y", *input_args(src, settings, info, gpu_decode),
            *maps, *([] if mp4 else ["-map", "0:t?"]),
            # passthrough: some DVD rips open with frames timed before the file's start, which ffmpeg otherwise drops
            *video_args(settings, info), *([] if copy else ["-fps_mode", "passthrough"]),
            *audio_args(settings, info), *names, *stereo, *sub_args, "-c:t", "copy", *tag,
            "-disposition:v:0", "+0",  # changes nothing, but stops ffmpeg making the first subtitles the default ones
            *(["-metadata", f"creation_time={info['created']}"] if info.get("created") else []),
            *(x for k in _LOCATION if settings.get("no_location") for x in ("-metadata", f"{k}=")),
            "-max_muxing_queue_size", "4096", *bsf,
            "-progress", "pipe:1", "-nostats", *fmt, str(dst)]


# ---------- fitting a size limit ----------

FIT_AUDIO = (128, 96, 64, 48)  # kbps, stereo AAC: the most that takes no more than a sixth of the limit
FIT_BPP = 0.045  # bits per pixel per frame under which H.264 falls apart: then a smaller picture looks better
FIT_MIN_KBPS = 60


def fit(settings, info, scale=1.0):
    """settings with the video bitrate, resolution and audio that make a file of settings["fit_bytes"]. scale: under
    1 when a first try came out over."""
    secs = length(info)
    total = settings["fit_bytes"] * 8 / 1000 / secs * 0.97 * scale  # 3% for the container
    audio = output_streams(settings, info)[0]
    a_kbps = next((k for k in FIT_AUDIO if k <= total / 6), FIT_AUDIO[-1]) if audio else 0
    kbps = round(total - a_kbps)
    if kbps < FIT_MIN_KBPS:
        fits = settings["fit_bytes"] * 8 / 1000 * 0.97 / (FIT_MIN_KBPS + a_kbps)
        raise ValueError(f"{settings['fit_bytes'] / 1e6:g} MB is too small for {secs:.0f} s of video. Trim it to under "
                         f"{fits:.0f} s or allow a bigger file")
    height = settings.get("max_height")
    most = round(1.5 * info["video_bitrate"] / 1000 * scale)  # more than the source has adds bytes, not detail
    if info["video_bitrate"] and most < kbps:
        kbps = max(most, FIT_MIN_KBPS)
    else:
        sizes = [height, *(h for h in FIT_HEIGHTS if h < min(info["width"], info["height"], height or 10**6))]
        def bpp(h):
            w, h = out_size({**settings, "max_height": h}, info)
            return kbps * 1000 / (w * h * (info["fps"] or 24))
        height = next((h for h in sizes if bpp(h) >= FIT_BPP), sizes[-1])
    return {**settings, "video_kbps": kbps, "max_height": height,
            "audio": {**(settings.get("audio") or {}), "mode": "aac", "kbps": a_kbps or 128, "stereo": True}}
