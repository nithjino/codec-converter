"""Everything that talks to ffmpeg/ffprobe: probing, encoder detection, arg building, stills, encoding."""
import bisect
import errno
import functools
import hashlib
import itertools
import json
import os
import re
import signal
import statistics
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path

VAAPI_DEVICE = os.environ.get("VAAPI_DEVICE", "/dev/dri/renderD128")
SAMPLE_SECONDS = 4.0
VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".wmv", ".webm"}

_X26X_PRESETS = ["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"]
_QSV_PRESETS = ["veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"]
_NV_PRESETS = [f"p{i}" for i in range(1, 8)]
# Plain-words names for presets that are only numbers; slower presets give smaller files at the same quality.
_NV_LABELS = dict(zip(_NV_PRESETS, ["fastest", "faster", "fast", "medium", "slow", "slower", "slowest"], strict=True))
_SVT_BANDS = ["slowest, for testing", "very slow", "slow, smaller files", "balanced", "fast", "very fast",
              "fastest, biggest files"]
_SVT_LABELS = {str(p): _SVT_BANDS[p // 2] for p in range(14)}  # SVT-AV1 presets come in pairs: 0-1, 2-3 ... 12-13


def _enc(codec, kind, qflag, qmin, qmax, qdef, presets=None, pdef=None, ten_bit=True, better="lower", extra=(),
         pad_to=None, preset_labels=None, anime=()):
    return {"codec": codec, "kind": kind, "qflag": qflag, "qmin": qmin, "qmax": qmax, "qdef": qdef,
            "presets": presets or [], "pdef": pdef, "ten_bit": ten_bit, "better": better, "extra": list(extra),
            "pad_to": pad_to, "preset_labels": preset_labels or {}, "anime": list(anime)}


# Candidate encoders. Only those that pass a real test encode are offered (see detect_encoders).
ENCODERS = {
    "hevc_vaapi": _enc("HEVC", "vaapi", "-qp", 0, 51, 24, extra=["-rc_mode", "CQP"]),
    # av1_vaapi has no -qp option (ffmpeg silently ignores it); its CQP quality is -q:v, a 0-255 qindex
    # RDNA3 AV1 hardware can't crop: frames come out padded to 64x16 (1080p decodes as 1082 rows).
    # shortcut: assumes the VAAPI AV1 encoder is an RX 7000 card; probe the real output size if others show up.
    "av1_vaapi": _enc("AV1", "vaapi", "-q:v", 0, 255, 80, extra=["-rc_mode", "CQP"], pad_to=(64, 16)),
    "h264_vaapi": _enc("H.264", "vaapi", "-qp", 0, 51, 22, ten_bit=False, extra=["-rc_mode", "CQP"]),
    "hevc_videotoolbox": _enc("HEVC", "hw", "-q:v", 1, 100, 60, better="higher"),
    "h264_videotoolbox": _enc("H.264", "hw", "-q:v", 1, 100, 60, ten_bit=False, better="higher"),
    "hevc_nvenc": _enc("HEVC", "hw", "-cq", 0, 51, 26, _NV_PRESETS, "p5", extra=["-rc", "vbr", "-b:v", "0"], preset_labels=_NV_LABELS),
    "av1_nvenc": _enc("AV1", "hw", "-cq", 0, 51, 30, _NV_PRESETS, "p5", extra=["-rc", "vbr", "-b:v", "0"], preset_labels=_NV_LABELS),
    "h264_nvenc": _enc("H.264", "hw", "-cq", 0, 51, 23, _NV_PRESETS, "p5", ten_bit=False, extra=["-rc", "vbr", "-b:v", "0"], preset_labels=_NV_LABELS),
    "hevc_qsv": _enc("HEVC", "hw", "-global_quality", 1, 51, 24, _QSV_PRESETS, "medium"),
    "av1_qsv": _enc("AV1", "hw", "-global_quality", 1, 51, 28, _QSV_PRESETS, "medium"),
    "h264_qsv": _enc("H.264", "hw", "-global_quality", 1, 51, 23, _QSV_PRESETS, "medium", ten_bit=False),
    # anime: kokomins' x265 anime guide - aq-mode 3 spends bits on dark flat areas (banding), more b-frames and refs
    # suit long static shots, gentler psy settings suit clean line art
    "libx265": _enc("HEVC", "cpu", "-crf", 0, 51, 24, _X26X_PRESETS, "medium",
                    anime=["-x265-params", "aq-mode=3:aq-strength=0.8:bframes=8:ref=6:psy-rd=1:psy-rdoq=1"]),
    "libsvtav1": _enc("AV1", "cpu", "-crf", 0, 63, 32, [str(i) for i in range(13, -1, -1)], "6",
                     preset_labels=_SVT_LABELS),
    "libx264": _enc("H.264", "cpu", "-crf", 0, 51, 21, _X26X_PRESETS, "medium", anime=["-tune", "animation"]),
    # not an encoder: the video goes over bit for bit, to change only the container, the audio or the tracks
    "copy": _enc("Unchanged", "copy", "", 0, 0, 0),
}


# The dynamic loader's own messages: ffmpeg never ran, so every file fails the same way until the container is fixed
_CANT_START = ("symbol lookup error", "error while loading shared libraries")


class ToolBroken(Exception):
    """ffmpeg or ffprobe can't start at all. Not a RuntimeError/ValueError, so per-file handling lets it through."""


def _stderr(args, rc, stderr):
    """stderr, with a crash named: a crashed ffmpeg often prints nothing at all. Raises ToolBroken if it never ran."""
    if rc != 0 and any(m in stderr for m in _CANT_START):
        raise ToolBroken(f"{args[0]} can't start: {stderr.strip()[-300:]}")
    if rc < 0:
        stderr = f"{stderr.rstrip()}\n{args[0]} crashed: {signal.strsignal(-rc) or f'signal {-rc}'}".lstrip()
    return stderr


def run(args, timeout=None):
    # tags can be in any encoding (Shift-JIS handler names): ffmpeg prints their raw bytes
    r = subprocess.run(args, check=False, capture_output=True, text=True, errors="replace", timeout=timeout)  # callers check
    r.stderr = _stderr(args, r.returncode, r.stderr)
    return r


GPU_DECODE = True  # decode sources on the GPU too; the app sets it from Settings
DEINTERLACE = False  # encode interlaced video by removing its comb lines, instead of refusing it; also from Settings


# Before each -i of a source: only the video's own cropping. ffmpeg also applies a MOV's clean-aperture crop, but only
# when decoding on the CPU, so a GPU-decoded encode and its CPU-decoded reference came out different sizes.
SOURCE_IN = ["-apply_cropping", "codec"]


def _hw_input_args(enc, decode=True):
    """The encoder's GPU device and, when GPU_DECODE is on, GPU decoding. A source the GPU can't decode (10-bit H.264,
    MPEG-4, VC-1 on AMD) ffmpeg decodes on the CPU by itself, and video_args' filters take either kind of frame."""
    decode = decode and GPU_DECODE
    if enc == "copy":
        return []
    if ENCODERS[enc]["kind"] == "vaapi":
        return ["-init_hw_device", f"vaapi=va:{VAAPI_DEVICE}", "-filter_hw_device", "va",
                *(["-hwaccel", "vaapi", "-hwaccel_device", "va", "-hwaccel_output_format", "vaapi"] if decode else [])]
    # Every other encoder (NVENC, QSV, VideoToolbox, CPU) gets frames back in system memory, so the CPU filters still
    # work. auto takes the first GPU decoder this machine has: NVDEC, VAAPI (Intel's QSV decodes through it on Linux),
    # VideoToolbox; with none, the CPU. Halves the CPU time of decoding 1080p H.264 even for a CPU encoder.
    return ["-hwaccel", "auto"] if decode else []


def detect_encoders():
    """Names of encoders from ENCODERS that are compiled in AND actually work on this hardware."""
    try:
        listed = run(["ffmpeg", "-hide_banner", "-encoders"]).stdout
    except ToolBroken:  # the queue reports it when a job runs; the app must still start
        return []
    found = []
    for name in ENCODERS:
        if f" {name} " not in listed:
            continue
        vf = ["-vf", "format=nv12,hwupload"] if ENCODERS[name]["kind"] == "vaapi" else ["-pix_fmt", "yuv420p"]
        try:
            r = run(["ffmpeg", "-hide_banner", "-v", "error", *_hw_input_args(name, decode=False),
                     "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30", "-frames:v", "5",
                     *vf, "-c:v", name, "-f", "null", "-"], timeout=30)
            if r.returncode == 0:
                found.append(name)
        except (subprocess.TimeoutExpired, ToolBroken):
            pass
    return found


# ---------- probing ----------

def _stream_bitrate(s):
    """Bits/s of a stream from ffprobe; MKV stores it in a BPS tag. None when unknown."""
    tags = s.get("tags", {})
    for v in (s.get("bit_rate"), tags.get("BPS"), tags.get("BPS-eng")):
        if v and str(v).isdigit():
            return int(v)
    return None


@functools.lru_cache(maxsize=4096)
def _seek_lands_late(path, _key, video_index, start, t):
    """True when a fast seek to t lands on a later frame. Some files (open-GOP x264 in old MKVs, some HEVC) index
    frames the decoder can't start from, so it drops frames up to the next real keyframe, often seconds later.
    _key: the file's file_key, so a replaced file is tested again."""
    r = run(["ffmpeg", "-hide_banner", "-nostdin", "-copyts", "-ss", str(t), "-i", path, "-map", f"0:{video_index}",
             "-frames:v", "1", "-vf", "showinfo", "-f", "null", "-"], timeout=60)
    m = re.search(r"pts_time:([\d.]+)", r.stderr)
    return not m or float(m[1]) - start - t > 0.25  # good seeks land within a frame (<0.05 s)


SEEK_MARGIN = 20.0  # longer than the keyframe spacing of any real encode (x264's default is 10 s)


def _seek(src, info, t):
    """(seek to, then decode and drop) to start exactly at t. Where a seek lands late, it goes SEEK_MARGIN earlier,
    so the decoder reaches a frame it can start from before t; elsewhere straight to t. Tested at t itself: a file
    can have a few bad spots only."""
    if t <= 0 or not _seek_lands_late(str(src), file_key(src), info["video_index"], info["start"], t):
        return t, 0.0
    pre = max(0.0, t - SEEK_MARGIN)
    return pre, t - pre


COMB_MIN = 96  # of 128: combed scenes reach 104-128, the finest drawn detail (cobwebs) 80


def _combed(path, video_index, duration):
    """True when moving things show comb lines: somewhere in 12 spots of 5 s, a 16x16 block is mostly lines that
    stand out from both the line above and the one below. Measured, because the file's own flag is often wrong:
    clean film flagged interlaced, or a DVD rip that starts progressive and turns interlaced later.
    shortcut: sampled, so a short combed scene between the spots is missed; decode it all if that shows up."""
    def lines(kernel, over):
        return f"convolution=0m={kernel}:0mode=column:0rdiv=1,lut=c0=gt(val\\,{over})*255"
    vf = (f"format=gray,split=3[a][b][c];[a]{lines('-1 1 0', 9)}[up];[b]{lines('0 1 -1', 9)}[down];"
          f"[c]{lines('1 -3 4 -3 1', 54)}[both];[up][down]blend=all_mode=darken[l];[l][both]blend=all_mode=darken,"
          "scale=iw/16:ih/16:flags=area,signalstats,metadata=print:key=lavfi.signalstats.YMAX:file=-")

    def peak(i):
        r = run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-ss", f"{duration * (i + 0.5) / 12:.3f}", "-t", "5",
                 "-i", str(path), "-map", f"0:{video_index}", "-vf", vf, "-fps_mode", "passthrough", "-f", "null", "-"],
                timeout=300)
        return max(map(float, re.findall(r"YMAX=([\d.]+)", r.stdout)), default=0)
    with ThreadPoolExecutor(4) as ex:
        return max(ex.map(peak, range(12))) > COMB_MIN


def _duration(data, path):
    """Seconds, from ffprobe's JSON; an MKV that was never finalised doesn't state it: then its last packet's time."""
    if d := float(data.get("format", {}).get("duration") or 0):
        return d
    r = run(["ffprobe", "-v", "error", "-read_intervals", "9999999%", "-show_entries", "packet=pts_time", "-of", "csv=p=0",
             str(path)], timeout=60)
    return max(map(float, re.findall(r"^[\d.]+", r.stdout, re.MULTILINE)), default=0.0)


def probe(path):
    r = run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-show_chapters", "-of", "json", str(path)], timeout=60)
    if r.returncode != 0:
        raise ValueError(f"ffprobe failed: {r.stderr.strip()[:300]}")
    data = json.loads(r.stdout)
    streams = data.get("streams", [])
    video = next((s for s in streams if s["codec_type"] == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    if video is None:
        raise ValueError("no video stream")
    duration = _duration(data, path)
    if duration <= 0:
        raise ValueError("unknown duration")
    pix = video.get("pix_fmt", "")
    trc = video.get("color_transfer")
    size = int(data["format"].get("size") or os.path.getsize(path))
    audio = [{"index": s["index"], "codec": s.get("codec_name"), "profile": s.get("profile"),
              "channels": s.get("channels"), "bitrate": _stream_bitrate(s), "lang": s.get("tags", {}).get("language"),
              "title": s.get("tags", {}).get("title")}
             for s in streams if s["codec_type"] == "audio"]
    bitrate = round(size * 8 / duration)
    num, _, den = (video.get("avg_frame_rate") or "0/1").partition("/")
    rotation = next((sd["rotation"] for sd in video.get("side_data_list", []) if "rotation" in sd), 0)
    # as it's shown: ffmpeg turns the picture before any filter sees it, so every size here is the upright one
    width, height = (video.get("height"), video.get("width")) if rotation % 180 else (video.get("width"), video.get("height"))
    return {
        "duration": duration,
        "size": size,
        "bitrate": bitrate,
        # MKV remuxes often lack a video bitrate; the rest of the file minus known audio is close enough
        "video_bitrate": _stream_bitrate(video) or max(0, bitrate - sum(a["bitrate"] or 0 for a in audio)),
        "fps": round(int(num) / int(den), 3) if num.isdigit() and den.isdigit() and int(den) else None,
        "video_index": video["index"],
        "video_codec": video.get("codec_name"),
        "pix_fmt": pix,
        "width": width, "height": height,
        "ten_bit": any(x in pix for x in ("10", "12")),
        "hdr": trc in ("smpte2084", "arib-std-b67"),
        "color": {k: video.get(k) for k in ("color_primaries", "color_transfer", "color_space")},
        **_ours(data),
        "dv_profile": next((sd["dv_profile"] for sd in video.get("side_data_list", []) if "dv_profile" in sd), None),
        "rotation": rotation,
        # MPEG-2 (DVD, TV) can switch mid-file, and its flag tells only how it starts
        "interlaced": (video.get("field_order") in ("tt", "bb", "tb", "bt") or video.get("codec_name") == "mpeg2video")
                      and _combed(path, video["index"], duration),
        "audio": audio,
        "audio_bytes": None,  # all audio tracks' bytes; measured by measure_audio when a track has no bitrate
        "subs": [{"index": s["index"], "codec": s.get("codec_name"), "lang": s.get("tags", {}).get("language"),
                  "title": s.get("tags", {}).get("title"), "forced": bool(s.get("disposition", {}).get("forced"))}
                 for s in streams if s["codec_type"] == "subtitle"],
        "attachments": sum(s["codec_type"] == "attachment" for s in streams),  # fonts, all copied
        # cover art: ffmpeg shows it as a one-picture video stream; encode attaches each to the output again
        "covers": [{"index": s["index"], "codec": s.get("codec_name"), "name": s.get("tags", {}).get("filename")}
                   for s in streams if s["codec_type"] == "video" and s.get("disposition", {}).get("attached_pic")],
        "chapters": _chapters(data),
        "start": float(data["format"].get("start_time") or 0),  # encodes start at 0, chapters moved with the picture
    }


def _chapters(data):
    """Chapter start times in seconds, from ffprobe's -show_chapters JSON."""
    return [float(c["start_time"]) for c in data.get("chapters", [])]


# Global tag on every output: once an encode takes the original's name, it's the only sign it's already ours.
TAG = "CODEC_CONVERTER"


def _ours(data):
    """tagged: an encode of ours, never encoded again. remuxed: we only copied its video, so it still can be."""
    v = data["format"].get("tags", {}).get(TAG)
    return {"tagged": v is not None and not v.startswith("copy"), "remuxed": v is not None and v.startswith("copy")}


TARGET_BPP = 0.05  # shortcut: one bits/pixel/frame guess for VMAF≈95 on all content; Auto measures the real number per file


def quick_info(path):
    """What the savings finder needs, from one ffprobe: no seek checks, so it's fast enough for a whole library."""
    r = run(["ffprobe", "-v", "error", "-show_entries",
             ("stream=index,codec_type,codec_name,width,height,avg_frame_rate,bit_rate:stream_tags=BPS,BPS-eng"
              ":stream_disposition=attached_pic:format=duration,size:format_tags=" + TAG), "-of", "json", str(path)], timeout=60)
    if r.returncode != 0:
        raise ValueError(f"ffprobe failed: {r.stderr.strip()[:300]}")
    data = json.loads(r.stdout)
    streams = data.get("streams", [])
    video = next((s for s in streams if s["codec_type"] == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    duration = _duration(data, path)
    if video is None or duration <= 0:
        raise ValueError("no video stream or unknown duration")
    num, _, den = (video.get("avg_frame_rate") or "0/1").partition("/")
    fps = int(num) / int(den) if num.isdigit() and den.isdigit() and int(den) else 24.0
    size = int(data["format"].get("size") or os.path.getsize(path))
    return {"codec": video.get("codec_name"), "width": video.get("width") or 0, "height": video.get("height") or 0,
            "fps": fps, "duration": duration, "size": size, "bitrate": round(size * 8 / duration),
            "audio_bits": sum(_stream_bitrate(s) or 0 for s in streams if s["codec_type"] == "audio"),
            **_ours(data)}


def likely_saving(q):
    """Rough bytes an encode would save: the file minus what video at TARGET_BPP plus the known audio would take."""
    video = q["width"] * q["height"] * q["fps"] * q["duration"] * TARGET_BPP / 8
    return max(0, round(q["size"] - video - q["audio_bits"] * q["duration"] / 8))


def _lang_ok(lang, langs):
    return not lang or lang.lower() in ("und", *langs)


NOT_IN_MKV = ("dvb_teletext", "eia_608")  # subtitles ffmpeg can't write to MKV: one would fail the whole encode


def kept_streams(info, langs):
    """(audio, subs) to keep when only langs are wanted. Untagged tracks stay (their language is unknown), and so do
    forced subtitles and a file's only subtitle track; if no audio track matches, all audio stays (a single track,
    or a film in one other language), so the output is never silent. Subtitles MKV can't hold are always dropped."""
    subs = [s for s in info["subs"] if s.get("codec") not in NOT_IN_MKV]
    if not langs:
        return info["audio"], subs
    audio = [a for a in info["audio"] if _lang_ok(a.get("lang"), langs)] or info["audio"]
    subs = [s for s in subs if len(subs) == 1 or s.get("forced") or _lang_ok(s.get("lang"), langs)]
    return audio, subs


MP4_VIDEO = ("h264", "hevc", "av1", "vp9", "mpeg4", "mpeg2video")
MP4_AUDIO = ("aac", "ac3", "eac3", "mp3", "alac", "opus", "flac")  # copied into MP4; others become AAC
MP4_SUBS = ("subrip", "ass", "ssa", "mov_text", "webvtt", "text")  # text only: MP4 can't hold picture subtitles


def is_mp4(settings):
    return settings.get("container") == "mp4"


def output_streams(settings, info):
    """(audio, subs) the output will have: what Keep languages keeps, less what its container can't hold. A size
    limit leaves room for one audio track and no subtitles."""
    audio, subs = kept_streams(info, (settings.get("audio") or {}).get("langs"))
    if settings.get("fit_bytes"):
        return audio[:1], []
    return audio, [s for s in subs if s["codec"] in MP4_SUBS] if is_mp4(settings) else subs


def mp4_losses(settings, info):
    """What an MP4 made with these settings can't carry over from this file, in words. Nothing for MKV."""
    if not is_mp4(settings):
        return []
    audio, subs = kept_streams(info, (settings.get("audio") or {}).get("langs"))
    copied = (settings.get("audio") or {}).get("mode", "copy") == "copy"
    odd = sorted({a["codec"] for a in audio if copied and a["codec"] not in MP4_AUDIO})
    return [what for what, lost in (
        ("picture subtitles", any(s["codec"] not in MP4_SUBS for s in subs)),
        ("subtitle styling", any(s["codec"] in ("ass", "ssa") for s in subs)),
        ("attached fonts", info.get("attachments")), ("cover art", info.get("covers")),
        (f"{', '.join(odd)} audio (converted to AAC)", odd)) if lost]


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


def screenshot_times(duration):
    """10 shots per 30 min (min 3), centred in equal slices so we skip black first/last frames."""
    n = max(3, round(10 * duration / 1800))
    return [round(duration * (i + 0.5) / n, 3) for i in range(n)]


def sample_times(info):
    """screenshot_times, inside the part a trim keeps."""
    at = info["clip"][0] if info.get("clip") else 0
    return [round(at + t, 3) for t in screenshot_times(length(info))]


# ---------- arg building ----------

MAX_HEIGHTS = [2160, 1440, 1080, 720, 480]
FIT_HEIGHTS = [*MAX_HEIGHTS, 360, 240]  # a size limit may need less than the page offers


def scaled_size(info, max_height, crop=None):
    """(w, h) to downscale to, keeping aspect with even dims; None if no downscale is needed. A cropped picture
    shrinks by the factor that fits the whole frame in max_height, so "Max 1080p" stays a 1080p-class picture. An
    upright picture is measured by its width: an upright 1080p phone clip is 1080 wide."""
    side = min(info["width"], info["height"])
    if not max_height or side <= max_height:
        return None
    if max_height not in FIT_HEIGHTS:
        raise ValueError(f"bad max_height {max_height}")
    w, h = crop[:2] if crop else (info["width"], info["height"])
    return round(w * max_height / side / 2) * 2, round(h * max_height / side / 2) * 2


def crop_of(settings):
    """[w, h, x, y] of picture to keep, or None. settings["crop"] is resolved per file by detect_crop first."""
    crop = settings.get("crop")
    if crop is True:
        raise ValueError("crop is on but this file's black bars haven't been measured")
    return crop or None


def out_size(settings, info):
    """(w, h) of the encoded picture: cropped, then downscaled."""
    crop = crop_of(settings)
    return (scaled_size(info, settings.get("max_height"), crop)
            or (tuple(crop[:2]) if crop else (info["width"], info["height"])))


def padded_size(settings, info):
    """(w, h) the encoder will really output if it pads the picture with black, else None."""
    a = ENCODERS[settings["encoder"]]["pad_to"]
    w, h = out_size(settings, info)
    if not a or (w % a[0] == 0 and h % a[1] == 0):
        return None
    # measured on the RX 7800 XT: 1080 rows become 1082 (a hardware quirk, not 1088); others round up to 16
    return -(-w // a[0]) * a[0], 1082 if h == 1080 else -(-h // a[1]) * a[1]


def ten_bit(settings, info):
    """Whether the encode is 10-bit. 10-bit anime from an 8-bit source: no banding in flat colour. Not H.264: few
    devices play 10-bit H.264."""
    e = ENCODERS[settings["encoder"]]
    if e["kind"] == "copy":
        return info["ten_bit"]
    return e["ten_bit"] and (info["ten_bit"] or (bool(settings.get("anime")) and e["codec"] != "H.264"))


# Film on TV or DVD has its frames' lines spread over neighbouring frames: fieldmatch puts them back together, with
# nothing lost. Frames it can't mend, such as ones from a video camera, it marks for bwdif, which rebuilds half the
# lines. Its marks decide, never the file's flags, which are often wrong. One frame out per frame in, at its time.
DEINT = "fieldmatch=combmatch=full:combpel=24,bwdif=mode=send_frame:deint=interlaced"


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
    # Profile 5 has no HDR10 picture underneath: without its Dolby Vision metadata, which encodes drop, it plays
    # green and purple, and VMAF can't tell because it decodes the source without the metadata too
    if info.get("dv_profile") == 5:
        raise ValueError("Dolby Vision profile 5 can't be re-encoded: the output would show green and purple colours")
    # encoders here mark every frame progressive, so players would show the comb lines
    if info.get("interlaced") and not (DEINTERLACE or settings.get("deinterlace")):
        raise ValueError("interlaced video can't be encoded: the output would show comb lines on movement. "
                         "Deinterlace in Settings, Video, removes them")
    anime = settings.get("anime")
    ten = ten_bit(settings, info)
    crop = crop_of(settings)
    size = scaled_size(info, settings.get("max_height"), crop)
    cut = [f"crop={crop[0]}:{crop[1]}:{crop[2]}:{crop[3]}"] if crop else []  # early: no work spent on the bars
    cut = [DEINT, *cut] if info.get("interlaced") else cut  # before the crop, which could shift the lines
    _, tm = tonemap_args(settings, info)
    cut += [tm] if tm else []  # tonemapped before scaling and the GPU upload: the tonemappers take CPU frames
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
    args += ["-c:v", name, *e["extra"], *(e["anime"] if anime else []), *rate]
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
        args += ["-af", "aformat=channel_layouts=7.1|5.1|stereo|mono"]
    if a.get("stereo"):
        args += ["-ac", "2"]
    return args


def gpu_decodes(settings, info):
    """Whether an encode decodes its source on the GPU; the tonemappers, the deinterlacer and the filter that turns a
    rotated picture upright take CPU frames."""
    return (GPU_DECODE and settings.get("encoder") != "copy"
            and not (tonemaps(settings, info) or info.get("interlaced") or info.get("rotation")))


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


def _input_args(src, settings, info, gpu_decode):
    """Everything up to the video's -map: devices, decoding, the source, and the part of it a trim keeps."""
    copy = settings["encoder"] == "copy"
    seek, cut = [], []
    if info.get("clip"):
        start, secs = info["clip"]
        # always a second early, then cut on the way out: copied audio starts wherever the seek lands, so cut only on
        # the way in, it would play up to a keyframe's length of sound before the first picture
        pre = _seek(src, info, max(0.0, start - 1))[0]
        seek, cut = ["-ss", str(pre)], ["-ss", str(start - pre), "-t", str(secs), "-map_chapters", "-1"]
    return [*_hw_input_args(settings["encoder"], gpu_decode and gpu_decodes(settings, info)),
            *tonemap_args(settings, info)[0], *([] if copy else SOURCE_IN), *seek, "-i", str(src), *cut,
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
    maps = [x for s in (*audio, *subs) for x in ("-map", f"0:{s['index']}")]
    for i, (path, c) in enumerate(zip(covers, info.get("covers", [])), info.get("attachments", 0)):
        kind = {"mjpeg": "jpeg"}.get(c["codec"], c["codec"]) or "jpeg"  # None: a format ffmpeg can't name
        sub_args += ["-attach", str(path), f"-metadata:s:t:{i}", f"mimetype=image/{kind}",
                     f"-metadata:s:t:{i}", f"filename={c['name'] or 'cover.' + kind.replace('jpeg', 'jpg')}"]
    out = (info["video_codec"] if copy else {"HEVC": "hevc"}.get(ENCODERS[settings["encoder"]]["codec"]))
    # GPU drivers write stream headers that differ from the ones ffmpeg keeps, and hvc1 keeps only ffmpeg's: the picture
    # broke on AMD. extract_extradata hands MP4 the driver's own
    bsf = ["-bsf:v", "extract_extradata"] if mp4 and out == "hevc" and not copy else []
    # faststart: a browser can play it before it's all there. use_metadata_tags: else MP4 drops our tag
    fmt = [*(["-tag:v", "hvc1"] if out == "hevc" else []),  # Apple players refuse HEVC under its other name
           "-movflags", "+faststart+use_metadata_tags", "-f", "mp4"] if mp4 else ["-f", "matroska"]
    # an encode of ours that's only copied stays marked as an encode
    tag = [] if copy and info.get("tagged") else ["-metadata", f"{TAG}={settings['encoder']} q{settings.get('quality')}"]
    return ["ffmpeg", "-hide_banner", "-nostdin", "-y", *_input_args(src, settings, info, gpu_decode),
            *maps, *([] if mp4 else ["-map", "0:t?"]),
            # passthrough: some DVD rips open with frames timed before the file's start, which ffmpeg otherwise drops
            *video_args(settings, info), *([] if copy else ["-fps_mode", "passthrough"]),
            *audio_args(settings, info), *sub_args, "-c:t", "copy", *tag,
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


# ---------- stills & samples ----------

def _tonemap(info):
    """HDR -> SDR BT.709 filter chain. Used for the preview stills (so PNGs aren't washed out) and for VMAF,
    whose model is trained on SDR video and misjudges raw PQ/HLG pixels."""
    c = info["color"]
    return (f"zscale=tin={c['color_transfer']}:min={c.get('color_space') or 'bt2020nc'}"
            f":pin={c.get('color_primaries') or 'bt2020'}:t=linear:npl=100,format=gbrpf32le,"
            "zscale=p=bt709,tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv")


# ---------- HDR to SDR ----------
# Encodes keep HDR unless a job asks for tonemapping. The tonemapper is the first that works here, GPU first:
# VAAPI's own (Intel; AMD's driver has none), libplacebo over Vulkan (any GPU with a Vulkan driver), then the CPU.
# The same one makes the encode, the "before" still beside it and VMAF's reference, so all three show the same SDR.
SDR_TAGS = ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]
# Tonemapped frames keep the HDR10 side data they came with, and encoders and the muxer would write it into the SDR
# file (seen with libplacebo, zscale, hevc_vaapi and libx265): a TV could switch to HDR mode for an SDR picture.
_STRIP_HDR = "sidedata=mode=delete:type=MASTERING_DISPLAY_METADATA,sidedata=mode=delete:type=CONTENT_LIGHT_LEVEL"
TONEMAPPERS = {"vaapi": "GPU (VAAPI)", "libplacebo": "GPU (Vulkan)", "cpu": "CPU"}
TONEMAP = None  # what detect_tonemapper found: {"name", "label", "fps4k"}; None: this machine can't tonemap


def _tonemapper(name, info, vaapi_device=False):
    """(global args, filter chain) of one tonemapper: CPU frames in, 10-bit BT.709 CPU frames out.
    vaapi_device: the command already has a VAAPI filter device (a VAAPI encode)."""
    if name == "vaapi":
        dev = [] if vaapi_device else ["-init_hw_device", f"vaapi=tm:{VAAPI_DEVICE}", "-filter_hw_device", "tm"]
        return dev, ("format=p010,hwupload,tonemap_vaapi=format=p010:t=bt709:m=bt709:p=bt709,hwdownload,format=p010,"
                     + _STRIP_HDR)
    if name == "libplacebo":  # makes its own Vulkan device; takes and gives CPU frames
        return [], ("libplacebo=tonemapping=bt.2390:colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv"
                    ":format=yuv420p10le," + _STRIP_HDR)
    return [], f"{_tonemap(info)},format=yuv420p10le,{_STRIP_HDR}"


def tonemaps(settings, info):
    """Whether this encode turns HDR into SDR: asked for, and the file is HDR."""
    return bool(settings.get("tonemap") and info["hdr"])


def tonemap_args(settings, info):
    """(global args, filter chain) that turn this file's HDR into SDR, or ([], None) when it's kept as it is."""
    if not tonemaps(settings, info):
        return [], None
    if TONEMAP is None:
        raise ValueError("this machine can't tonemap HDR to SDR")
    return _tonemapper(TONEMAP["name"], info, ENCODERS[settings["encoder"]]["kind"] == "vaapi")


_TEST_HDR = {"hdr": True, "color": {"color_transfer": "smpte2084", "color_space": "bt2020nc", "color_primaries": "bt2020"}}


def detect_tonemapper():
    """The first tonemapper that works here, with its speed on 4K frames: {"name", "label", "fps4k"}, or None."""
    frames = 96
    # one 4K HDR10 frame made once and repeated, so making the input costs nothing next to the tonemapping
    src = ("testsrc2=size=3840x2160:rate=24,format=yuv420p10le,setparams=color_primaries=bt2020:color_trc=smpte2084"
           f":colorspace=bt2020nc,trim=end_frame=1,loop=loop={frames - 1}:size=1")
    for name, label in TONEMAPPERS.items():
        dev, chain = _tonemapper(name, _TEST_HDR)
        start = time.monotonic()
        try:
            r = run(["ffmpeg", "-hide_banner", "-v", "error", *dev, "-f", "lavfi", "-i", src, "-vf", chain,
                     "-f", "null", "-"], timeout=120)
        except (subprocess.TimeoutExpired, ToolBroken):
            continue
        if r.returncode == 0:  # startup included, so a slight underestimate
            return {"name": name, "label": label, "fps4k": round(frames / (time.monotonic() - start), 1)}
    return None


def detect_avif():
    """Whether HDR10 AVIF stills can be made here (libaom-av1 is built in), for screens that show HDR."""
    with tempfile.TemporaryDirectory() as d:  # AVIF can't be written to a pipe
        try:
            return run(["ffmpeg", "-hide_banner", "-v", "error", "-f", "lavfi", "-i",
                        "testsrc2=size=64x64,format=yuv420p10le", "-frames:v", "1", *_still_out(_TEST_HDR, True),
                        f"{d}/t.avif"], timeout=30).returncode == 0
        except (subprocess.TimeoutExpired, ToolBroken):
            return False


def display_filter(info, thumb=False, upscale_to=None, crop=None, hdr_out=False, sdr_in=False):
    """Same filter for both panels. HDR is tonemapped for display so PNGs aren't washed out, unless hdr_out (an
    HDR still for a screen that shows HDR) or sdr_in (an encode that was tonemapped already)."""
    f = []
    if info["hdr"] and not hdr_out and not sdr_in:
        f.append(_tonemap(info))
    if thumb:
        f.append("scale=320:-2")
    elif crop and upscale_to:  # a cropped sample goes back in its place in the full frame, so it lines up with the original
        f.append(f"scale={crop[0]}:{crop[1]}:flags=bicubic,pad={upscale_to['width']}:{upscale_to['height']}:{crop[2]}:{crop[3]}")
    elif upscale_to:  # downscaled samples are shown at source size, like a player would, so zoom lines up
        f.append(f"scale={upscale_to['width']}:{upscale_to['height']}:flags=bicubic")
    f.append("format=yuv420p10le" if hdr_out else "format=rgb24")
    return ",".join(f)


def file_key(path):
    st = os.stat(path)
    return hashlib.sha1(f"{path}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()[:16]


def settings_key(settings, info=None):
    v = {k: settings.get(k) for k in ("encoder", "quality", "preset", "max_height")}
    v["tb"] = "demux"  # caches from before -enc_time_base dropped frames on some files: never reuse them
    if settings.get("anime"):  # only when set, so caches made before the anime option keep their keys
        v["anime"] = True
    if settings.get("crop"):  # the box itself: a different box is a different encode
        v["crop"] = settings["crop"]
    if settings.get("tonemap"):  # which tonemapper: another one is another picture
        v["tonemap"] = (TONEMAP or {}).get("name")
    if info and info.get("interlaced"):  # never reuse what was measured with the comb lines left in
        v["deint"] = DEINT
    if info and info.get("clip"):  # a trim is measured on its own stretch of the file
        v["clip"] = info["clip"]
    return hashlib.sha1(json.dumps(v, sort_keys=True).encode()).hexdigest()[:12]


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(path):
    with _locks_guard:
        return _locks.setdefault(str(path), threading.Lock())


def _intact(path, parse=json.loads):
    """True when a cached result is there and readable. A crash or power cut can leave one empty or cut off;
    then it's measured again instead of failing every preview and job of that file."""
    try:
        parse(path.read_text())
        return True
    except (FileNotFoundError, ValueError):
        return False


def _check(r, what):
    if r.returncode != 0:
        raise RuntimeError(f"{what} failed: {r.stderr.strip()[-500:]}")


def _atomic_ffmpeg(out: Path, args, what):
    """Run ffmpeg writing to a temp file, then rename, so a crash never leaves a half file in cache."""
    tmp = out.with_name(out.stem + ".tmp" + out.suffix)
    r = run([*args[:-1], str(tmp)], timeout=600)
    if r.returncode != 0:
        tmp.unlink(missing_ok=True)
    _check(r, what)
    tmp.replace(out)


AVIF_STILLS = False  # libaom-av1 is here, so HDR stills can go to the browser as HDR10 AVIF; set at startup


def _still_out(info, hdr_out):
    """Output args of a still: HDR10 AVIF for a screen that shows HDR, otherwise none (PNG by its name)."""
    if not hdr_out:
        return []
    c = info["color"]
    return ["-c:v", "libaom-av1", "-still-picture", "1", "-cpu-used", "8", "-crf", "14",
            "-color_primaries", c.get("color_primaries") or "bt2020", "-color_trc", c["color_transfer"],
            "-colorspace", c.get("color_space") or "bt2020nc", "-f", "avif"]


def original_still(src, info, t, cache: Path, thumb=False, hdr=False, tonemap=False):
    """The source frame at t. HDR sources: as HDR10 AVIF when hdr (the screen shows HDR); otherwise tonemapped, with
    the encode's own tonemapper when tonemap (the encode beside it is SDR), so only the compression differs."""
    hdr_out = hdr and AVIF_STILLS and info["hdr"] and not thumb
    tm = tonemap and info["hdr"] and not hdr_out and not thumb
    dev, vf, name = [], display_filter(info, thumb, hdr_out=hdr_out), "_thumb.jpg" if thumb else "_hdr.avif" if hdr_out else ".png"
    if tm:
        if TONEMAP is None:
            raise ValueError("this machine can't tonemap HDR to SDR")
        dev, chain = _tonemapper(TONEMAP["name"], info)
        vf, name = f"{chain},format=rgb24", f"_tm-{TONEMAP['name']}.png"
    out = cache / f"orig_{t:.3f}{name}"
    with _lock_for(out):
        if not out.exists():
            cache.mkdir(parents=True, exist_ok=True)
            pre, off = _seek(src, info, t)
            _atomic_ffmpeg(out, ["ffmpeg", "-hide_banner", "-v", "error", "-y", *dev, *SOURCE_IN, "-ss", str(pre), "-i", str(src),
                                 *(["-ss", str(off)] if off else []), "-map", f"0:{info['video_index']}", "-frames:v", "1",
                                 "-vf", vf, *_still_out(info, hdr_out), str(out)], "still")
    return out


def _clip_cmd(src, info, start, secs, settings, out, gpu_decode=True):
    """Video-only encode of [start, start+secs) with the real settings."""
    pre, off = _seek(src, info, start)
    return ["ffmpeg", "-hide_banner", "-v", "error", "-y",
            *_hw_input_args(settings["encoder"], gpu_decode and gpu_decodes(settings, info)), *tonemap_args(settings, info)[0],
            *SOURCE_IN, "-ss", str(pre), "-i", str(src), *(["-ss", str(off)] if off else []), "-t", str(secs),
            "-map", f"0:{info['video_index']}", *video_args(settings, info),
            "-an", "-sn", "-dn", "-f", "matroska", str(out)]


def _check_video_goes_on(src, info, start, secs):
    """Raises when the video stops before start: a clip there has no frames, and encoders don't say why they fail."""
    at = info["start"] + start
    last = at
    for until in (at + secs, ""):  # then to the file's end: a still picture can last longer than the clip
        r = run(["ffprobe", "-v", "error", "-select_streams", str(info["video_index"]), "-read_intervals", f"{at}%{until}",
                 "-show_entries", "packet=pts_time,dts_time", "-of", "csv=p=0", str(src)], timeout=600)
        last = max(map(float, re.findall(r"[\d.]+", r.stdout)), default=at)
        if last >= at:
            return
    stops, runs = (f"{int(t) // 60}:{int(t) % 60:02d}" for t in (last - info["start"], info["duration"]))
    raise RuntimeError(f"the video stops at {stops} but the file runs {runs}: it's damaged or incomplete, "
                       "so it needs a better copy")


def _encode_clip(src, info, start, secs, settings, out, what):
    """Runs _clip_cmd, and once more decoding on the CPU if it fails with the GPU decoding, as encode does."""
    _check_video_goes_on(src, info, start, secs)
    try:
        _atomic_ffmpeg(out, _clip_cmd(src, info, start, secs, settings, out), what)
    except RuntimeError:
        if not gpu_decodes(settings, info):
            raise
        _atomic_ffmpeg(out, _clip_cmd(src, info, start, secs, settings, out, gpu_decode=False), what)


def _sample(src, info, t, settings, cache: Path, want_png: bool, hdr=False):
    """Encode SAMPLE_SECONDS around t with the real settings and record its size. The clip itself is
    deleted right away (it's the bulk of the disk use); only a tiny .size file and, if asked, the still stay.
    The still is HDR10 AVIF when hdr (the screen shows HDR) and the encode kept HDR."""
    sdr_in = tonemaps(settings, info)
    hdr_out = hdr and AVIF_STILLS and info["hdr"] and not sdr_in
    d = cache / settings_key(settings, info)
    mkv, size_f = d / f"s_{t:.3f}.mkv", d / f"s_{t:.3f}.size"
    png = d / (f"s_{t:.3f}_hdr.avif" if hdr_out else f"s_{t:.3f}.png")
    start = max(0.0, t - SAMPLE_SECONDS / 2)
    secs = min(SAMPLE_SECONDS, info["duration"] - start)
    with _lock_for(mkv):
        if _intact(size_f, int) and (png.exists() or not want_png):
            return png, int(size_f.read_text()), secs
        d.mkdir(parents=True, exist_ok=True)
        try:
            _encode_clip(src, info, start, secs, settings, mkv, "sample encode")
            if want_png:
                _atomic_ffmpeg(png, ["ffmpeg", "-hide_banner", "-v", "error", "-y", "-ss", str(t - start),
                                     "-i", str(mkv), "-frames:v", "1",
                                     "-vf", display_filter(info, upscale_to=info, crop=crop_of(settings),
                                                           hdr_out=hdr_out, sdr_in=sdr_in),
                                     *_still_out(info, hdr_out), str(png)],
                               "sample still")
            nbytes = mkv.stat().st_size
            size_f.write_text(str(nbytes))
        finally:
            mkv.unlink(missing_ok=True)
    return png, nbytes, secs


def sample(src, info, t, settings, cache: Path, hdr=False):
    """Encoded preview still at t. Returns (still path, sample bytes, sample seconds)."""
    return _sample(src, info, t, settings, cache, want_png=True, hdr=hdr)


def sample_size(src, info, t, settings, cache: Path):
    """(bytes, seconds) of the sample at t, for the size estimate; no PNG is made."""
    return _sample(src, info, t, settings, cache, want_png=False)[1:]


def motion(src, info, t, settings, cache: Path, tonemap=False):
    """The seconds around t as a video any browser plays: H.264, close enough to lossless that what you see is the
    encode's own work. settings None: the source's side. Both sides go through the same filters and come out the same
    size with the same frames, so they play in step. HDR is always tonemapped here."""
    start = max(0.0, t - SAMPLE_SECONDS / 2)
    secs = min(SAMPLE_SECONDS, info["duration"] - start)
    sdr_in = bool(settings) and tonemaps(settings, info)
    d = cache / settings_key(settings, info) if settings else cache
    tm = TONEMAP if tonemap and info["hdr"] and not settings else None
    out = d / f"motion_{t:.3f}{'_tm-' + tm['name'] if tm else ''}.mp4"
    with _lock_for(out):
        if out.exists():
            return out
        d.mkdir(parents=True, exist_ok=True)
        dev, vf = [], display_filter(info, upscale_to=info if settings else None, crop=crop_of(settings or {}),
                                     sdr_in=sdr_in).removesuffix("format=rgb24")
        clip = d / f"motion_{t:.3f}.mkv"
        try:
            if settings:
                _encode_clip(src, info, start, secs, settings, clip, "preview encode")
                source = ["-i", str(clip)]
            else:
                pre, off = _seek(src, info, start)
                source = [*SOURCE_IN, "-ss", str(pre), "-i", str(src), *(["-ss", str(off)] if off else []), "-t", str(secs),
                          "-map", f"0:{info['video_index']}"]
                if tm:
                    dev, chain = _tonemapper(tm["name"], info)
                    vf = f"{chain},"
            color = SDR_TAGS if info["hdr"] else [x for flag, k in (
                ("-color_primaries", "color_primaries"), ("-color_trc", "color_transfer"), ("-colorspace", "color_space"))
                if info["color"].get(k) not in (None, "unknown") for x in (flag, info["color"][k])]
            _atomic_ffmpeg(out, ["ffmpeg", "-hide_banner", "-v", "error", "-y", *dev, *source, "-vf",
                                 f"{vf}crop=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1,format=yuv420p", "-c:v", "libx264",
                                 "-preset", "ultrafast", "-crf", "12", *color, "-fps_mode", "passthrough",
                                 "-enc_time_base", "demux", "-an", "-sn", "-dn", "-movflags", "+faststart", str(out)],
                           "preview clip")
        finally:
            clip.unlink(missing_ok=True)
    return out


# ---------- black bars ----------

CROP_POINTS, CROP_FRAMES = 40, 3


def _grow(lo, hi, size, step):
    """Widen [lo, hi) outward to a multiple of step (bars stay, picture is never cut), inside [0, size), even start."""
    n = min(size, -(-(hi - lo) // step) * step)
    lo = max(0, min(lo - (n - (hi - lo)) // 2, size - n))
    return lo - lo % 2, n


def detect_crop(src, info, cache: Path):
    """[w, h, x, y] of the picture inside the black bars, or None when there are none worth cutting.
    cropdetect runs on a few frames at CROP_POINTS times; the box kept is the union of them all, so a single
    full-frame scene among them keeps the whole frame. All-black frames are ignored. Cached per file.
    shortcut: sampled, so a short full-frame scene (IMAX) between the samples can still be cut; crop is opt-in."""
    if "crop" in info:
        return info["crop"]
    out = cache / "crop.json"
    if not _intact(out):
        W, H = info["width"], info["height"]

        def box(t):
            pre, off = _seek(src, info, t)
            r = run(["ffmpeg", "-hide_banner", "-nostdin", *SOURCE_IN, "-ss", str(pre), "-i", str(src),
                     *(["-ss", str(off)] if off else []), "-map", f"0:{info['video_index']}",
                     "-frames:v", str(CROP_FRAMES), "-vf", "cropdetect=round=2:reset=0:skip=0", "-f", "null", "-"],
                    timeout=120)
            m = re.findall(r"crop=(-?\d+):(-?\d+):(-?\d+):(-?\d+)", r.stderr)
            w, h, x, y = map(int, m[-1]) if m else (0, 0, 0, 0)
            return (x, y, x + w, y + h) if w > 0 and h > 0 else None  # an all-black frame has no box

        times = [info["duration"] * (i + 0.5) / CROP_POINTS for i in range(CROP_POINTS)]
        with ThreadPoolExecutor(4) as ex:
            boxes = [b for b in ex.map(box, times) if b]
        crop = None
        if boxes:
            x, w = _grow(min(b[0] for b in boxes), max(b[2] for b in boxes), W, 8)
            y, h = _grow(min(b[1] for b in boxes), max(b[3] for b in boxes), H, 16)
            if W - w < 16:  # a few columns or rows of junk aren't worth a crop
                x, w = 0, W
            if H - h < 16:
                y, h = 0, H
            crop = None if (w, h) == (W, H) else [w, h, x, y]
        cache.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(crop))
    info["crop"] = json.loads(out.read_text())
    return info["crop"]


# ---------- per-file quality search ----------

def check_target(t):
    t = float(t)
    if not 50 <= t <= 99:  # also rejects NaN
        raise ValueError(f"VMAF target must be between 50 and 99, got {t:g}")
    return t


# 95 ≈ indistinguishable from the source for most viewers (Netflix puts ~6 VMAF points at one just-noticeable
# difference). The floor stops one bad scene (grain, dark) hiding behind a good average.
VMAF_TARGET = check_target(os.environ.get("VMAF_TARGET") or 95)  # default; the UI can pick another
FLOOR_GAP = 2
TUNE_CLIPS = 5
SCORES = 2  # bumped when scoring changes, so old VMAF scores and quality searches aren't reused


class Cancelled(Exception):
    pass


def vmaf(src, info, start, secs, clip, out_size, crop=None, tonemap=False):
    """VMAF of an encoded clip against the same seconds of the source. Both sides are decoded with the
    same accurate seek (a stream-copied reference starts on a different frame and ruins the score).
    Frames are paired by number, not timestamp: the encode re-rounds timestamps, which pairs some clips
    one frame off and scores them ~40. Both sides get the same clock first (settb): with N/FRAME_RATE/TB,
    MKV's 1 ms clock still rounds some frames just ahead of their source frame on other clocks. The reference is capped a second past the clip so decoding stops
    (without -t it decodes on to the end of the film); shortest=1 drops the extra frames.
    out_size: the intended output size; hardware padding beyond it is cropped off (it's warned about
    separately), then downscales are upscaled back to source size the way a player would show them.
    HDR: both sides are tonemapped to SDR the same way first, so VMAF scores what an SDR screen shows.
    crop: the reference is cut to the same box, so the bars neither help nor hurt the score.
    tonemap: the clip was tonemapped to SDR. The reference goes through the same tonemapper and the clip through
    none, so the score is the compression's alone: the tonemap's own look is a choice, not damage."""
    w, h = crop[:2] if crop else (info["width"], info["height"])
    cut = f"crop={crop[0]}:{crop[1]}:{crop[2]}:{crop[3]}," if crop else ""
    cut = f"{DEINT},{cut}" if info.get("interlaced") else cut  # as the encode was, so only the compression differs
    same = "settb=AVTB,setpts=N,setsar=1,format=yuv420p10le"
    dev, ref_tm = _tonemapper(TONEMAP["name"], info) if tonemap and info["hdr"] and TONEMAP else ([], None)
    norm = same if ref_tm else f"{_tonemap(info) + ',' if info['hdr'] else ''}{same}"
    ref_norm = f"{ref_tm},{same}" if ref_tm else norm
    pre, off = _seek(src, info, start)
    r = run(["ffmpeg", "-hide_banner", "-nostdin", *dev, "-i", str(clip),
             *SOURCE_IN, "-ss", str(pre), "-t", str(off + secs + 1), "-i", str(src),
             "-lavfi", (f"[0:v]crop={out_size[0]}:{out_size[1]}:0:0,scale={w}:{h}:flags=bicubic,{norm}[d];"
                        f"[1:{info['video_index']}]{f'trim=start={off},' if off else ''}{cut}{ref_norm}[r];"
                        f"[d][r]libvmaf=shortest=1:n_threads={os.cpu_count() or 4}"), "-f", "null", "-"], timeout=900)
    for line in reversed(r.stderr.splitlines()):
        if "VMAF score:" in line:
            return float(line.rsplit(":", 1)[1])
    raise RuntimeError(f"VMAF failed: {r.stderr.strip()[-300:]}")


def score(src, info, settings, cache: Path, keep_going=lambda: True, on_step=lambda n: None, can_pass=None, first=None):
    """VMAF of these video settings on TUNE_CLIPS clips spread through the file:
    {vmaf (average), worst, worst_clip, bytes, secs}. Cached per settings, so the quality search and the score shown
    for the user's own settings share work.
    can_pass(result): stop once it's False even if every clip left scored 100; the result then covers only the clips
    scored, which stay cached. first: the clip to score first, the likeliest to settle that."""
    d = cache / settings_key(settings, info)
    out = d / f"vmaf{SCORES}_{TUNE_CLIPS}.json"
    n = TUNE_CLIPS
    at, dur = info.get("clip") or (0.0, info["duration"])
    one = min(SAMPLE_SECONDS, dur)
    clips = [(at + min(max(0.0, dur * (i + 0.5) / n - one / 2), dur - one), one) for i in range(n)]
    size = out_size(settings, info)
    with _lock_for(out):
        if _intact(out):
            return json.loads(out.read_text())
        d.mkdir(parents=True, exist_ok=True)
        scores, sizes = [], []
        order = sorted(range(n), key=lambda i: i != first)
        def result(left=0):
            worst = min(scores)
            return {"vmaf": round((sum(scores) + 100 * left) / (len(scores) + left), 2), "worst": round(worst, 2),
                    "worst_clip": order[scores.index(worst)], "bytes": sizes, "secs": [one] * len(sizes)}
        for step, i in enumerate(order, 1):
            start, secs = clips[i]
            if not keep_going():
                raise Cancelled
            on_step(step)
            mkv = d / f"vmaf_{start:.3f}.mkv"
            # kept per clip: a cancelled run carries on from it, so two pages cancelling each other both get done
            clip = d / f"vmaf{SCORES}_{start:.3f}.json"
            if not _intact(clip):
                try:
                    _encode_clip(src, info, start, secs, settings, mkv, "VMAF encode")
                    nbytes = mkv.stat().st_size
                    vm = vmaf(src, info, start, secs, mkv, size, crop_of(settings), tonemaps(settings, info))
                    clip.write_text(json.dumps([nbytes, vm]))
                finally:
                    mkv.unlink(missing_ok=True)
            nbytes, vm = json.loads(clip.read_text())
            sizes.append(nbytes)
            scores.append(vm)
            if can_pass and step < n and not can_pass(result(n - step)):
                return result()
        res = result()
        out.write_text(json.dumps(res))
    return res


def measure_audio(src, info, cache: Path):
    """Set info["audio_bytes"] when a track has no bitrate tag (common in MKVs muxed by ffmpeg), so size
    estimates and Auto's skip rule count the audio. Reads the whole file, so only background work calls it;
    the result is cached per file."""
    if info["audio_bytes"] is not None or all(a["bitrate"] is not None for a in info["audio"]):
        return
    out = cache / "audio_bytes"
    if not _intact(out, int):
        r = run(["ffmpeg", "-hide_banner", "-nostdin", "-i", str(src), "-map", "0:a", "-c", "copy", "-f", "null", "-"],
                timeout=1800)
        m = re.search(r"audio:\s*(\d+)\s*(?:KiB|kB)", r.stderr)
        if r.returncode != 0 or not m:
            raise RuntimeError(f"measuring audio failed: {r.stderr.strip()[-300:]}")
        cache.mkdir(parents=True, exist_ok=True)
        out.write_text(str(int(m[1]) * 1024))
    info["audio_bytes"] = int(out.read_text())


# What a measured setting must reach. both: average >= target and no clip under target - FLOOR_GAP (default);
# average: average >= target and no clip under target - gap, or the average alone when gap is None;
# worst: every clip >= target.
RULES = ("both", "average", "worst")
MAX_GAP = 20  # the largest clip allowance the UI offers; No limit is gap None


def floor(target, rule="both", gap=None):
    """The lowest clip score that passes, or None when only the average counts."""
    if rule == "average":
        return None if gap is None else target - gap
    return {"both": target - FLOOR_GAP, "worst": target}[rule]


def passes(r, target, rule="both", gap=None):
    f = floor(target, rule, gap)
    return r["vmaf"] >= target and (f is None or r["worst"] >= f)


def tune(src, info, base, cache: Path, target=VMAF_TARGET, keep_going=lambda: True, on_step=lambda n: None,
         rule="both", gap=None, first=None):
    """Binary-search the quality for the smallest file that passes rule (with gap, for average), keeping base's
    encoder, preset and max_height. first: a quality likely near the answer, tried first; the search then widens from
    it in growing steps until the answer is between two tries. Result is cached per file, those settings, target and
    rule; clip scores are cached per setting, so another target or rule reuses what was measured."""
    measure_audio(src, info, cache)  # before the cache check: info is fresh after a restart
    encoder = base["encoder"]
    e = ENCODERS[encoder]
    base = {"encoder": encoder, "preset": base.get("preset") or e["pdef"], "max_height": base.get("max_height"),
            "anime": base.get("anime"), "crop": base.get("crop"), "tonemap": base.get("tonemap")}
    # the default keeps the cache names from before rules
    rule_tag = "" if rule == "both" else f"_{rule}{gap:g}" if rule == "average" and gap is not None else f"_{rule}"
    out = cache / f"tune{SCORES}_{settings_key({**base, 'quality': None}, info)}_{target:g}{rule_tag}.json"
    if _intact(out):
        return json.loads(out.read_text())
    qs = list(range(e["qmin"], e["qmax"] + 1, max(1, (e["qmax"] - e["qmin"]) // 50)))  # best quality first
    if e["better"] == "higher":
        qs.reverse()
    tried = {}
    lo, hi, best, step = 0, len(qs) - 1, None, 0
    guess, jump, up, worst_clip = qs.index(first) if first in qs else None, 1, None, None
    while lo <= hi:  # passing is monotonic: worse quality never scores higher
        mid = (lo + hi) // 2 if guess is None else guess
        step += 1
        on_step(step)
        r = tried[str(qs[mid])] = score(src, info, {**base, "quality": qs[mid]}, cache, keep_going, first=worst_clip,
                                        can_pass=lambda r: passes(r, target, rule, gap))
        worst_clip = r.get("worst_clip")  # scores cached by an older version have none
        if ok := passes(r, target, rule, gap):
            best, lo = qs[mid], mid + 1
        else:
            hi = mid - 1
        if guess is not None:
            up = ok if up is None else up
            guess = None if ok != up else min(mid + jump, hi) if ok else max(mid - jump, lo)
            jump *= 2
    res = {"quality": best, "target": target, "rule": rule, "gap": gap, "floor": floor(target, rule, gap),
           **(tried[str(best)] if best is not None else {}), "tried": tried}
    cache.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res))
    return res


RANGE = 1.3  # standard errors: on 4,603 finished encodes of real shows, 81% came out inside this range


def estimate(samples, info, audio_settings):
    """samples: list of (bytes, seconds). Returns sizes in bytes; audio None when a copied track has no bitrate.
    low and high: where the total lands about 4 times in 5, from how much the samples differ; None with under 3."""
    secs = length(info)
    video = spread = None
    if samples:
        video = sum(b for b, _ in samples) / sum(s for _, s in samples) * secs
    if len(samples) > 2:
        rates = [b / s for b, s in samples]
        spread = RANGE * statistics.stdev(rates) / len(rates) ** 0.5 * secs
    a = audio_settings or {"mode": "copy"}
    kept, _ = kept_streams(info, a.get("langs"))
    if a.get("mode", "copy") == "copy":
        rates = [s["bitrate"] for s in kept]
        if None not in rates:
            audio = sum(rates) / 8 * secs
        elif info.get("audio_bytes") is not None:
            # shortcut: assumes equal-size tracks; measure per track if estimates drift
            audio = info["audio_bytes"] * len(kept) / len(info["audio"]) * secs / info["duration"]
        else:
            audio = None
    else:
        audio = int(a.get("kbps", 128)) * 1000 / 8 * len(kept) * secs
    total = video + (audio or 0) if video is not None else None
    return {"video": video, "audio": audio, "total": total, "source": info["size"],
            "low": max(0, total - spread) if spread is not None else None,
            "high": total + spread if spread is not None else None}


# ---------- full encode ----------

CHECK_SAMPLES, CHECK_SECONDS = 20, 2  # quick integrity check


class AudioBroken(RuntimeError):
    """verify's error when only audio decoders complained, as in "[mp3float @ 0x..] Header missing": frames copied
    from a damaged source stay damaged, and re-encoding the audio drops them."""


@functools.cache
def _audio_decoders():
    return {l.split()[1] for l in run(["ffmpeg", "-hide_banner", "-decoders"]).stdout.splitlines()
            if l.startswith(" A") and len(l.split()) > 1}


def _audio_only(err):
    """True when every ffmpeg component named in err ("[aac @ 0x..]", "[aist#0:1/mp3 @ 0x..]",
    "[dec:mp3float @ 0x..]") is an audio stream or decoder."""
    names = {n.removeprefix("dec:") for n in re.findall(r"\[([\w#:/]+) @ 0x", err)}
    return bool(names) and all(n.startswith("aist#") or n in _audio_decoders() for n in names)


COLD_STARTS, COLD_SECONDS, SEGMENT_SECONDS = 16, 3, 6


def _decode_errors(r):
    # Duplicate audio timestamps (common in MKV, copied as-is from the source) make the null muxer complain;
    # the file plays fine, so only other messages count.
    return "\n".join(l for l in r.stderr.strip().splitlines()
                     if "non monotonically increasing dts" not in l and "Last message repeated" not in l)


def _packets(path, stream):
    """The packets of one stream, in file order ({"pts", "dts", "pos", "flags"}, strings), and its time base."""
    r = run(["ffprobe", "-v", "error", "-select_streams", stream, "-show_entries",
             "stream=time_base:packet=pts,dts,pos,flags", "-of", "json", str(path)], timeout=3600)
    _check(r, "listing the packets")
    data = json.loads(r.stdout)
    num, den = data["streams"][0]["time_base"].split("/")
    return data.get("packets", []), Fraction(int(num), int(den))


def _decoded_frames(src, info):
    """The frames ffmpeg gives an encoder from src, as {"pts"} in the stream's time base like _packets' packets, and what
    the decoder complained of. Made by ffmpeg with the encode's own input, clock and frame options, decoding on the CPU:
    how it times and counts odd frames is never worked out here. A full decode, so slow."""
    # the audio is read too, as the encode reads it: past a damaged spot in an AVI, ffmpeg finds other packets without it
    audio = ["-map", "0:a", "-c", "copy", "-f", "null", "-"] if info["audio"] else []
    r = run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", *SOURCE_IN, "-i", str(src),
             "-map", f"0:{info['video_index']}", "-vf", "scale=16:16,format=gray",  # tiny: only the times are used
             "-enc_time_base", "demux", "-fps_mode", "passthrough", "-f", "framecrc", "-", *audio],
            timeout=max(600, info["duration"] * 3))
    err = _decode_errors(r)
    if r.returncode != 0:
        raise RuntimeError(f"the source can't be decoded to match its frames: {err[-300:] or f'ffmpeg exited {r.returncode}'}")
    return [{"pts": l.split(",")[2]} for l in r.stdout.splitlines() if not l.startswith("#")], err


def _keyframes(packets, tb):
    """(byte position, seconds) of each keyframe packet."""
    return [(int(p["pos"]), float(int(p.get("pts", p.get("dts", 0))) * tb)) for p in packets
            if "K" in p.get("flags", "") and p.get("pos") is not None]


def _fresh_decode(path, key, until, end_pos=None):
    """Decode the video from the keyframe at key (byte position, seconds) up to until seconds, with a fresh decoder
    that never saw what came before: how a player starts after a seek, or a streaming player starts a segment.
    A plain seek can land a keyframe early and decode on through this one, so the packets before it are dropped
    instead. end_pos: stop before this packet. Returns the decoder's error, or ""."""
    pos, t = key
    drop = f"lt(pos\\,{pos})" + (f"+gte(pos\\,{end_pos})" if end_pos is not None else "")
    copy = subprocess.Popen(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-ss", f"{max(0.0, t - 1):.3f}",
                             "-to", f"{until + 1:.3f}", "-i", str(path), "-map", "0:v:0", "-c", "copy", "-copyts",
                             "-bsf:v", f"noise=drop={drop}", "-f", "nut", "-"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-xerror", "-err_detect", "+explode", "-i", "-",
                            "-progress", "pipe:1", "-nostats", "-fps_mode", "passthrough", "-enc_time_base", "demux",
                            "-f", "null", "-"], check=False, stdin=copy.stdout, capture_output=True,
                           text=True, errors="replace", timeout=600)
    finally:
        if copy.stdout:  # always set: stdout=PIPE
            copy.stdout.close()
        copy.wait()
    r.stderr = _stderr(["ffmpeg"], r.returncode, r.stderr)
    err = _decode_errors(r)  # what the pictures' decoder said; the null muxer's timestamp complaints aren't about them
    frames = max((int(l[6:]) for l in r.stdout.splitlines() if l.startswith("frame=") and l[6:].isdigit()), default=0)
    if r.returncode or err:
        return err.splitlines()[0] if err else f"ffmpeg exited {r.returncode}"
    return "" if frames else "no picture decoded"


def _segments(keys, duration):
    """(start key, end position or None, end seconds) of each streaming segment: one starts at the first keyframe
    at least SEGMENT_SECONDS after the last one started, as a segmenter copying the stream cuts it."""
    starts = [keys[0]]
    for k in keys[1:]:
        if k[1] - starts[-1][1] >= SEGMENT_SECONDS:
            starts.append(k)
    return [(k, nxt[0] if nxt else None, nxt[1] if nxt else duration)
            for k, nxt in zip(starts, [*starts[1:], None], strict=True)]


def verify(path, duration, thorough=False, keys=None):
    """Raises if ffmpeg exits with an error or reports any.
    Quick (default): every packet is read without decoding, which catches a cut-off file or a damaged container,
    and 20 short stretches from start to end are decoded. Thorough: every frame, each streaming segment from its
    own keyframe with a fresh decoder, and all the audio. Both: COLD_STARTS keyframes spread through the file are
    each decoded by a fresh decoder, as after a seek, strictly: any decoder error fails it.
    keys: the video's keyframes, (byte position, seconds), when the caller has listed them already."""
    if keys is None:
        keys = _keyframes(*_packets(path, "v:0"))
    # The file's own timestamps: re-timed to a header frame rate that's wrong (15 fps on 30 fps frames),
    # frames collide and ffmpeg logs "non monotonically increasing dts" on a file that decodes fine.
    decode = ["-fps_mode", "passthrough", "-enc_time_base", "demux", "-f", "null", "-"]
    if thorough:
        checks = [["-i", str(path), "-map", "0:a?", "-vn", *decode]]  # the audio, all of it; the video below
    elif duration < CHECK_SAMPLES * CHECK_SECONDS * 5:  # a short file decodes quickly anyway
        checks = [["-i", str(path), "-map", "0:V", "-map", "0:a?", *decode]]  # V: video that isn't cover art
    else:
        step = (duration - CHECK_SECONDS) / (CHECK_SAMPLES - 1)
        checks = [["-i", str(path), "-map", "0:V", "-map", "0:a?", "-c", "copy", "-f", "null", "-"]]
        checks += [["-ss", f"{i * step:.3f}", "-t", str(CHECK_SECONDS), "-i", str(path), "-map", "0:V", "-map", "0:a?",
                    *decode] for i in range(CHECK_SAMPLES)]
    for args in checks:
        r = run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", *args], timeout=max(600, duration * 3))
        err = _decode_errors(r)
        if r.returncode != 0 or err:
            if "does not contain any stream" in err:  # thorough's audio pass on a file with no audio
                continue
            raise (AudioBroken if _audio_only(err) else RuntimeError)(
                f"the output doesn't decode cleanly: {err[-300:] or f'ffmpeg exited {r.returncode}'}")
    if not keys:
        raise RuntimeError("the output's video has no keyframes, so players can't seek in it")
    picks = keys if len(keys) <= COLD_STARTS else [keys[round(i * (len(keys) - 1) / (COLD_STARTS - 1))]
                                                   for i in range(COLD_STARTS)]
    for k in picks:
        if err := _fresh_decode(path, k, min(duration, k[1] + COLD_SECONDS)):
            raise RuntimeError(f"playing from the keyframe at {k[1]:.1f} s fails, as after a seek: {err}")
    if thorough:
        segs = _segments(keys, duration)
        with ThreadPoolExecutor(4) as pool:  # each decoder is threaded too; four hide the process start-ups
            for (k, _, _), err in zip(segs, pool.map(lambda sg: _fresh_decode(path, sg[0], sg[2], sg[1]), segs),
                                      strict=True):
                if err:
                    raise RuntimeError(f"the streaming segment from {k[1]:.1f} s doesn't decode on its own: {err}")


def _plan_streams(settings, info):
    """How many streams of each kind the encode should have: one video, the audio and subtitles Keep languages
    keeps, and every attachment, cover art included."""
    audio, subs = output_streams(settings, info)
    return {"video": 1, "audio": len(audio), "subtitle": len(subs),
            "attachment": 0 if is_mp4(settings) else info.get("attachments", 0) + len(info.get("covers", []))}


_HDR10 = ("Mastering display metadata", "Content light level metadata")


def _hdr10_data(path, stream):
    """Which HDR10 metadata blocks a video stream has, in the container or on its first frame."""
    r = run(["ffprobe", "-v", "error", "-select_streams", stream, "-read_intervals", "%+#1", "-show_entries",
             "stream_side_data=side_data_type:frame_side_data=side_data_type", "-of", "json", str(path)], timeout=120)
    _check(r, "reading the HDR metadata")
    data = json.loads(r.stdout)
    found = {sd.get("side_data_type") for x in (*data.get("streams", []), *data.get("frames", []))
             for sd in x.get("side_data_list", [])}
    return found & set(_HDR10)


def check_output(src, info, dst, settings):
    """Raises unless the encode at dst is what was planned: the streams Keep languages keeps, the source's chapters,
    the planned bit depth, colours and HDR (or SDR when tonemapped), and the source's frames, each shown at its time.
    Returns the output's keyframes for verify."""
    r = run(["ffprobe", "-v", "error", "-show_streams", "-show_chapters", "-of", "json", str(dst)], timeout=120)
    _check(r, "reading the output")
    data = json.loads(r.stdout)
    streams = [s for s in data.get("streams", []) if not s.get("disposition", {}).get("attached_pic")]
    got = {k: sum(s["codec_type"] == k for s in streams) for k in ("video", "audio", "subtitle", "attachment")}
    got["attachment"] += len(data.get("streams", [])) - len(streams)  # cover art
    if got != (want := _plan_streams(settings, info)):
        diff = ", ".join(f"{got[k]} {k} (expected {want[k]})" for k in want if got[k] != want[k])
        raise RuntimeError(f"the output has {diff}")
    chapters = _chapters(data)
    # ffmpeg moves the timeline, chapters too, to 0; a trim has none
    want = [] if info.get("clip") else [max(0.0, c - info["start"]) for c in info["chapters"]]
    if len(chapters) != len(want) or any(abs(a - b) > 0.001 for a, b in zip(chapters, want)):
        raise RuntimeError(f"the output has {len(chapters)} chapters where the source has {len(info['chapters'])}, "
                           "or they start at other times")
    v = next(s for s in streams if s["codec_type"] == "video")
    pix = v.get("pix_fmt", "")
    copy = settings["encoder"] == "copy"
    side = {k: x for sd in v.get("side_data_list", []) for k, x in sd.items()}
    if (turn := side.get("rotation", 0)) != (info.get("rotation", 0) if copy else 0):  # an encode is already upright
        raise RuntimeError(f"the output is turned by {turn} degrees, so it would play sideways")
    if copy and side.get("dv_profile") != info.get("dv_profile"):
        raise RuntimeError("the output lost its Dolby Vision data")
    if copy and (v.get("codec_name"), pix) != (info["video_codec"], info["pix_fmt"]):
        raise RuntimeError(f"the output's video is {v.get('codec_name')} {pix}, not the source's")
    ten = ten_bit(settings, info)
    if not copy and ten != any(x in pix for x in ("10", "12")) or not (
            "420" in pix or pix in ("nv12", "p010le")):
        raise RuntimeError(f"the output's video is {pix}; planned {'10' if ten else '8'}-bit 4:2:0")
    tags = {k: v.get(k) for k in ("color_primaries", "color_transfer", "color_space")}
    if tonemaps(settings, info):
        want_tags, want_hdr10 = {k: "bt709" for k in tags}, set()
    else:
        known = {k: x for k, x in info["color"].items() if x not in (None, "unknown")}
        want_tags = known if copy or ten else {}  # 8-bit encodes are written untagged, which players read as BT.709
        want_hdr10 = _hdr10_data(src, str(info["video_index"])) if info["hdr"] else set()
    if bad := {k: tags.get(k) for k, x in want_tags.items() if tags.get(k) != x}:
        raise RuntimeError(f"the output's colours are tagged {bad}, planned {want_tags}")
    if (hdr10 := _hdr10_data(dst, "v:0")) != want_hdr10:
        raise RuntimeError(f"the output's HDR10 metadata is {sorted(hdr10) or 'missing'}, planned "
                           f"{sorted(want_hdr10) or 'none'}")
    return check_timing(src, info, dst)


def check_timing(src, info, dst):
    """Raises unless the output's video shows the source's frames, as many and each at its time: within one tick of
    the coarser of the two clocks, read from each file's first frame (an encode may move the whole timeline).
    Catches dropped or repeated frames and a variable frame rate forced onto one rate, which decode cleanly.
    Returns the output's keyframes."""
    def times(packets, tb):
        # sources timed only by decode timestamps (AVI) have no pts; their dts is the frame's slot
        return sorted(Fraction(int(p.get("pts", p.get("dts")))) * tb for p in packets if "pts" in p or "dts" in p)
    def same(ts):  # closer than the output's clock can show (1 ms in MKV): it gives both the same time
        return sum(y - x < b_tb for x, y in itertools.pairwise(ts))
    def mismatch(a):
        if not (clip := info.get("clip")):
            return differs(a)
        # a trim keeps the frames inside it; which side of a cut the frame on it falls depends on rounding
        first, last = (bisect.bisect_left(a, Fraction(info["start"] + t)) for t in (clip[0], sum(clip)))
        if abs(last - first - len(b)) > 1:
            return f"the output has {len(b)} frames, the source {last - first} in the part kept"
        return min((differs(a[i:i + len(b)]) for i in (first, first - 1, first + 1) if i >= 0), key=bool)
    def differs(a):
        a_same = same(a)
        if len(a) != len(b):
            return f"the output has {len(b)} frames, the source {len(a)}"
        if b_same > a_same:
            return f"{b_same - a_same} more frames than the source's share a time with the frame before"
        for i, (x, y) in enumerate(zip(a, b, strict=True)):
            if abs((x - a[0]) - (y - b[0])) > tick:
                return f"frame {i} is shown at {float(y - b[0]):.3f} s, the source's at {float(x - a[0]):.3f} s"
        return ""
    a_pk, a_tb = _packets(src, str(info["video_index"]))
    b_pk, b_tb = _packets(dst, "v:0")
    b = times(b_pk, b_tb)
    b_same = same(b)
    tick = max(a_tb, b_tb)
    if info.get("clip") and b and b[0] > 0.25:
        raise RuntimeError(f"the output's picture starts {float(b[0]):.1f} s after its sound")
    # Packets aren't always pictures, nor stamped with their picture's time (AVI's dropped-frame packets, MP4's
    # discarded ones, two packets on one time): then match the frames the source decodes to, at the times the encode
    # gave them. A full decode, so only when the packets don't match.
    if err := mismatch(times(a_pk, a_tb)):
        frames, damage = _decoded_frames(src, info)
        if err := mismatch(times(frames, a_tb)):
            raise RuntimeError(err + (f"; the source itself has decode errors: {damage[-300:]}" if damage else ""))
    return _keyframes(b_pk, b_tb)


def sync(path):
    """Flush a file, or a folder's entries, to disk: a rename or delete isn't durable until its folder is flushed,
    and the original must never go before its encode is really on the disk. Some network and FUSE filesystems
    can't flush a folder; that is let pass, a real disk error is not."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        if not Path(path).is_dir():
            raise
        return
    try:
        os.fsync(fd)
    except OSError as e:
        if not (Path(path).is_dir() and e.errno in (errno.EINVAL, errno.ENOTSUP, errno.EBADF)):
            raise
    finally:
        os.close(fd)


def partial_path(dst: Path) -> Path:
    return dst.with_name(f".{dst.name}.partial")


def save_covers(src, info, folder):
    """Each cover art picture of src as a file in folder, byte for byte."""
    out = []
    for c in info.get("covers", []):
        out.append(Path(folder) / f"cover{c['index']}")
        _check(run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-i", str(src), "-map", f"0:{c['index']}",
                    "-c", "copy", "-frames:v", "1", "-f", "image2", "-update", "1", str(out[-1])], timeout=120),
               "copying the cover art")
    return out


class Outgrown(Exception):
    """The encode was stopped: it was heading for a file no smaller than the original."""


def encode(src, dst: Path, settings, info, on_progress, set_proc, gpu_decode=True, stop_over=None):
    """Encode to a hidden .partial file next to dst; renamed only on success. Raises on failure.
    Hidden + non-video extension so Jellyfin/Plex scans never pick up a half-written file.
    stop_over: raise Outgrown once the file is clearly heading for more bytes than this."""
    with tempfile.TemporaryDirectory() as d:
        if settings.get("fit_bytes"):
            return _encode_to_fit(src, dst, settings, info, on_progress, set_proc, gpu_decode, Path(d) / "pass")
        covers = [] if is_mp4(settings) else save_covers(src, info, d)
        return _encode(src, dst, settings, info, on_progress, set_proc, gpu_decode, covers, stop_over)


def _run_encode(args, info, on_progress, set_proc, part=None, stop_over=None):
    """Runs one ffmpeg with -progress. (exit code, stderr)."""
    with tempfile.TemporaryFile("w+", errors="replace") as err:
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=err, text=True, errors="replace")
        set_proc(proc)
        assert proc.stdout is not None  # stdout=PIPE above
        for line in proc.stdout:
            if line.startswith("out_time_us="):
                us = line.split("=", 1)[1].strip()
                if us.isdigit():
                    done = min(1.0, int(us) / 1e6 / length(info))
                    on_progress(done)
                    # from halfway, and allowing the rest a quarter fewer bytes a minute: a loud opening and quiet
                    # credits must not stop an encode that would have come out smaller
                    if stop_over and part and 0.5 <= done < 1 and (
                            size := part.stat().st_size) * (1 + 0.75 * (1 - done) / done) >= stop_over:
                        proc.kill()
                        proc.wait()
                        part.unlink(missing_ok=True)
                        raise Outgrown(f"stopped at {done:.0%}: heading for about {size / done / stop_over - 1:.0%} bigger "
                                       "than the original")
        rc = proc.wait()
        err.seek(0)
        return rc, err.read()


def _failed(rc, msg):
    return RuntimeError(_stderr(["ffmpeg"], rc, msg).strip()[-800:] or f"ffmpeg exited {rc}")


def _finish(part, dst):
    sync(part)  # on the disk before it has its name, and the name before the original can go
    part.replace(dst)
    sync(dst.parent)
    return dst.stat().st_size


def _decode_tries(settings, info, gpu_decode):
    """Whether to decode on the GPU, for each try. GPU decoders fail in their own ways (one dropped to the CPU mid-file,
    which a VAAPI encoder can't take), so whatever the error, the CPU gets a try before the job fails."""
    return (True, False) if gpu_decode and gpu_decodes(settings, info) else (False,)


def _encode(src, dst, settings, info, on_progress, set_proc, gpu_decode, covers, stop_over=None):
    part = partial_path(dst)
    for on_gpu in _decode_tries(settings, info, gpu_decode):
        rc, msg = _run_encode(encode_cmd(src, part, settings, info, on_gpu, covers), info, on_progress, set_proc,
                              part, stop_over)
        if rc == 0:
            break
        part.unlink(missing_ok=True)
        if not on_gpu:
            raise _failed(rc, msg)
    return _finish(part, dst)


FIT_TRIES = 3


def _encode_to_fit(src, dst, settings, info, on_progress, set_proc, gpu_decode, log):
    """Two passes at the bitrate the size limit allows; again a little lower if the file still comes out over."""
    part, scale = partial_path(dst), 1.0
    for _ in range(FIT_TRIES):
        plan = fit(settings, info, scale)
        two = ["-passlogfile", str(log), "-pass"]
        for on_gpu in _decode_tries(settings, info, gpu_decode):
            first = ["ffmpeg", "-hide_banner", "-nostdin", "-y", *_input_args(src, plan, info, on_gpu), *video_args(plan, info),
                     "-fps_mode", "passthrough", *two, "1", "-progress", "pipe:1", "-nostats", "-f", "null", "-"]
            cmd = encode_cmd(src, part, plan, info, on_gpu)
            rc, msg = _run_encode(first, info, lambda f: on_progress(f / 2), set_proc)
            if rc == 0:
                rc, msg = _run_encode([*cmd[:-1], *two, "2", cmd[-1]], info, lambda f: on_progress((f + 1) / 2), set_proc)
            if rc == 0:
                gpu_decode = on_gpu  # a GPU that failed isn't tried again at the next size
                break
            part.unlink(missing_ok=True)
            if not on_gpu:
                raise _failed(rc, msg)
        if (size := part.stat().st_size) <= settings["fit_bytes"]:
            return _finish(part, dst)
        scale *= settings["fit_bytes"] / size * 0.97
    part.unlink(missing_ok=True)
    raise RuntimeError(f"couldn't get it under {settings['fit_bytes'] / 1e6:g} MB; allow a bigger file or trim it")
