"""The encoders this app knows, which of them work on this machine, and run(), which starts ffmpeg and ffprobe."""
import os
import signal
import subprocess

from . import options

VAAPI_DEVICE = os.environ.get("VAAPI_DEVICE", "/dev/dri/renderD128")
SAMPLE_SECONDS = 4.0
# Only containers that hold films. Not .m2v (a bare stream, no length or sound), .iso, .dat or .trp: those are mostly
# parts of games and discs, which a folder job would break.
VIDEO_EXTS = {".mkv", ".mk3d", ".webm", ".mp4", ".m4v", ".f4v", ".mov", ".qt", ".3gp", ".3g2", ".avi", ".divx",
              ".wmv", ".asf", ".flv", ".mpg", ".mpeg", ".mpe", ".vob", ".ts", ".m2ts", ".mts", ".m2t", ".tp",
              ".ogv", ".ogm", ".rm", ".rmvb", ".mxf", ".dv", ".wtv"}

_X26X_PRESETS = ["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"]
_QSV_PRESETS = ["veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"]
_NV_PRESETS = [f"p{i}" for i in range(1, 8)]
# Plain-words names for presets that are only numbers; slower presets give smaller files at the same quality.
_NV_LABELS = dict(zip(_NV_PRESETS, ["fastest", "faster", "fast", "medium", "slow", "slower", "slowest"], strict=True))
_SVT_BANDS = ["slowest, for testing", "very slow", "slow, smaller files", "balanced", "fast", "very fast",
              "fastest, biggest files"]
_SVT_LABELS = {str(p): _SVT_BANDS[p // 2] for p in range(14)}  # SVT-AV1 presets come in pairs: 0-1, 2-3 ... 12-13


def _enc(codec, kind, qflag, qmin, qmax, qdef, presets=None, pdef=None, ten_bit=True, better="lower", extra=(),
         pad_to=None, preset_labels=None, anime=(), grain=(), dv=False):
    return {"codec": codec, "kind": kind, "qflag": qflag, "qmin": qmin, "qmax": qmax, "qdef": qdef,
            "presets": presets or [], "pdef": pdef, "ten_bit": ten_bit, "better": better, "extra": list(extra),
            "pad_to": pad_to, "preset_labels": preset_labels or {}, "anime": list(anime), "grain": list(grain),
            "dv": dv}  # ffmpeg can write Dolby Vision with it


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
    "libx265": _enc("HEVC", "cpu", "-crf", 0, 51, 24, _X26X_PRESETS, "medium", dv=True, extra=["-a53cc", "1"],  # captions: off by default
                    anime=["-x265-params", "aq-mode=3:aq-strength=0.8:bframes=8:ref=6:psy-rd=1:psy-rdoq=1"]),
    "libsvtav1": _enc("AV1", "cpu", "-crf", 0, 63, 32, [str(i) for i in range(13, -1, -1)], "6",
                     preset_labels=_SVT_LABELS, dv=True,
                     # the grain is taken out before compressing, and players put grain like it back
                     grain=["-svtav1-params", "film-grain={}:film-grain-denoise=1"]),
    "libx264": _enc("H.264", "cpu", "-crf", 0, 51, 21, _X26X_PRESETS, "medium", anime=["-tune", "animation"]),
    # not an encoder: the video goes over bit for bit, to change only the container, the audio or the tracks
    "copy": _enc("Unchanged", "copy", "", 0, 0, 0),
}


# The dynamic loader's own messages: ffmpeg never ran, so every file fails the same way until the container is fixed
_CANT_START = ("symbol lookup error", "error while loading shared libraries")


class ToolBroken(Exception):
    """ffmpeg or ffprobe can't start at all. Not a RuntimeError/ValueError, so per-file handling lets it through."""


_DETAILS = "\nDetails:\n"  # between what went wrong in plain words and ffmpeg's own output


def error_text(args, rc, stderr):
    """stderr, with what went wrong in plain words before it when that's known. A crash is always named: a crashed ffmpeg
    often prints nothing at all. Raises ToolBroken if it never ran."""
    if rc != 0 and any(m in stderr for m in _CANT_START):
        raise ToolBroken(f"{args[0]} can't start: {stderr.strip()[-300:]}")
    why = []
    if rc < 0:
        why.append(f"{args[0]} crashed: {signal.strsignal(-rc) or f'signal {-rc}'}")
    if rc != 0 and "without AV_FRAME_DATA_DOVI_METADATA" in stderr:
        why.append("Some frames of this file have no Dolby Vision data, so it can't be kept. "
                   "An encoder that doesn't write Dolby Vision makes an encode without it")
    if rc != 0 and "Output file is empty" in stderr:  # only with -abort_on empty_output
        why.append("Not one frame came out of this part of the video: the file is probably damaged or incomplete, "
                   "so it needs a better copy")
    return _DETAILS.join(filter(None, ["\n".join(why), stderr.strip()])) if why else stderr


def shorten(text, n):
    """The last n characters of ffmpeg's output, where the cause usually is, with error_text's plain words still before it."""
    why, details, output = text.strip().rpartition(_DETAILS)
    return why + details + output[-n:]


def run(args, timeout=None):
    # tags can be in any encoding (Shift-JIS handler names): ffmpeg prints their raw bytes
    r = subprocess.run(args, check=False, capture_output=True, text=True, errors="replace", timeout=timeout)  # callers check
    r.stderr = error_text(args, r.returncode, r.stderr)
    return r


# Before each -i of a source: only the video's own cropping. ffmpeg also applies a MOV's clean-aperture crop, but only
# when decoding on the CPU, so a GPU-decoded encode and its CPU-decoded reference came out different sizes.
SOURCE_IN = ["-apply_cropping", "codec"]


def source_in(info):
    """The input options every decode of a source gets."""
    return [*SOURCE_IN, *info.get("decode_args", ())]


def hw_input_args(enc, decode=True):
    """The encoder's GPU device and, when GPU_DECODE is on, GPU decoding. A source the GPU can't decode (10-bit H.264,
    MPEG-4, VC-1 on AMD) ffmpeg decodes on the CPU by itself, and video_args' filters take either kind of frame."""
    decode = decode and options.GPU_DECODE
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
            r = run(["ffmpeg", "-hide_banner", "-v", "error", *hw_input_args(name, decode=False),
                     "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30", "-frames:v", "5",
                     *vf, "-c:v", name, "-f", "null", "-"], timeout=30)
            if r.returncode == 0:
                found.append(name)
        except (subprocess.TimeoutExpired, ToolBroken):
            pass
    return found
