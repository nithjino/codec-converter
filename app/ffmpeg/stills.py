"""Stills, clips and samples for the previews, each cached by file and settings, and finding black bars."""
import hashlib
import json
import re
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import options
from .commands import DEINT, gpu_decodes, video_args
from .encoders import (
    ENCODERS,
    SAMPLE_SECONDS,
    ToolBroken,
    hw_input_args,
    run,
    shorten,
    source_in,
)
from .hdr import (
    SDR_TAGS,
    dv_to_hdr10,
    keeps_dv,
    label,
    tonemap_args,
    tonemap_filter,
    tonemapper_args,
    tonemapper_for,
    tonemaps,
)
from .probing import find_seek, ss_args
from .sizes import crop_of


def detect_avif():
    """Whether HDR10 AVIF stills can be made here (libaom-av1 is built in), for screens that show HDR."""
    with tempfile.TemporaryDirectory() as d:  # AVIF can't be written to a pipe
        try:
            return run(["ffmpeg", "-hide_banner", "-v", "error", "-f", "lavfi", "-i",
                        "testsrc2=size=64x64,format=yuv420p10le", "-frames:v", "1", *_still_out(True),
                        f"{d}/t.avif"], timeout=30).returncode == 0
        except (subprocess.TimeoutExpired, ToolBroken):
            return False


def detect_hdr_clips():
    """Whether Play can send HDR video from here (libvpx-vp9 is built in, with 10-bit)."""
    try:
        return run(["ffmpeg", "-hide_banner", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x64,format=yuv420p10le",
                    "-frames:v", "2", *_HDR_CLIP_OUT, "-f", "null", "-"], timeout=30).returncode == 0
    except (subprocess.TimeoutExpired, ToolBroken):
        return False


def display_filter(info, thumb=False, upscale_to=None, crop=None, hdr_out=False, sdr_in=False):
    """Same filter for both panels. HDR is tonemapped for display so PNGs aren't washed out, unless hdr_out (an
    HDR still for a screen that shows HDR) or sdr_in (an encode that was tonemapped already)."""
    f = [] if sdr_in else label(info)
    if info["hdr"] and not hdr_out and not sdr_in:
        f.append(tonemap_filter(info))
    if thumb:
        f.append("scale=320:-2")
    elif crop and upscale_to:  # a cropped sample goes back in its place in the full frame, so it lines up with the original
        f.append(f"scale={crop[0]}:{crop[1]}:flags=bicubic,pad={upscale_to['width']}:{upscale_to['height']}:{crop[2]}:{crop[3]}")
    elif upscale_to:  # downscaled samples are shown at source size, like a player would, so zoom lines up
        f.append(f"scale={upscale_to['width']}:{upscale_to['height']}:flags=bicubic")
    f.append("format=yuv420p10le" if hdr_out else "format=rgb24")
    return ",".join(f)


def settings_key(settings, info=None):
    v = {k: settings.get(k) for k in ("encoder", "quality", "preset", "max_height")}
    v["tb"] = "demux"  # caches from before -enc_time_base dropped frames on some files: never reuse them
    if settings.get("anime"):  # only when set, so caches made before the anime option keep their keys
        v["anime"] = True
    if settings.get("crop"):  # the box itself: a different box is a different encode
        v["crop"] = settings["crop"]
    if settings.get("tonemap"):  # which tonemapper: another one is another picture
        v["tonemap"] = ((tonemapper_for(info) if info else options.TONEMAP) or {}).get("name")
    if info and (info.get("dv_only") or keeps_dv(settings, info)):
        v["dv"] = info["dv_profile"]
    if settings.get("grain"):
        v["grain"] = settings["grain"]
    if info and info.get("video_codec") == "vp9" and label(info):  # its colours were converted wrongly before label
        v["label"] = True  # shortcut: HEVC labelled only in the container keeps old previews; key it too if they're seen
    if info and info.get("interlaced"):  # never reuse what was measured with the comb lines left in
        v["deint"] = DEINT
    if info and info.get("clip"):  # a trim is measured on its own stretch of the file
        v["clip"] = info["clip"]
    return hashlib.sha1(json.dumps(v, sort_keys=True).encode()).hexdigest()[:12]


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def lock_for(path):
    with _locks_guard:
        return _locks.setdefault(str(path), threading.Lock())


def clip_intact(path, parse=json.loads):
    """True when a cached result is there and readable. A crash or power cut can leave one empty or cut off;
    then it's measured again instead of failing every preview and job of that file."""
    try:
        parse(path.read_text())
        return True
    except (FileNotFoundError, ValueError):
        return False


def check_ran(r, what):
    if r.returncode != 0:
        raise RuntimeError(f"{what} failed: {shorten(r.stderr, 500)}")


def _atomic_ffmpeg(out: Path, args, what):
    """Run ffmpeg writing to a temp file, then rename, so a crash never leaves a half file in cache."""
    tmp = out.with_name(out.stem + ".tmp" + out.suffix)
    r = run([*args[:-1], str(tmp)], timeout=600)
    if r.returncode != 0:
        tmp.unlink(missing_ok=True)
    check_ran(r, what)
    tmp.replace(out)


def _still_out(hdr_out):
    """Output args of a still: HDR10 AVIF for a screen that shows HDR, otherwise none (PNG by its name)."""
    if not hdr_out:
        return []
    return ["-c:v", "libaom-av1", "-still-picture", "1", "-cpu-used", "8", "-crf", "14", "-f", "avif"]


# an HDR clip for Play: 10-bit VP9, as YouTube sends HDR to browsers
_HDR_CLIP_OUT = ["-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-row-mt", "1", "-tile-columns", "2",
                 "-crf", "8", "-b:v", "0"]


def original_still(src, info, t, cache: Path, thumb=False, hdr=False, tonemap=False):
    """The source frame at t. HDR sources: as HDR10 AVIF when hdr (the screen shows HDR); otherwise tonemapped, with
    the encode's own tonemapper when tonemap (the encode beside it is SDR), so only the compression differs."""
    hdr_out = hdr and options.AVIF_STILLS and info["hdr"] and not thumb
    tm = tonemap and info["hdr"] and not hdr_out and not thumb
    dev, vf, name = [], display_filter(info, thumb, hdr_out=hdr_out), "_thumb.jpg" if thumb else "_hdr.avif" if hdr_out else ".png"
    if tm:
        if not (tool := tonemapper_for(info)):
            raise ValueError("this machine can't tonemap this video's HDR to SDR")
        dev, chain = tonemapper_args(tool["name"], info)
        vf, name = f"{chain},format=rgb24", f"_tm-{tool['name']}.png"
    elif fix := dv_to_hdr10(info):
        vf, name = ",".join([*fix, vf]), f"_dv{name}"  # its own name: stills made before this had green and purple colours
    out = cache / f"orig_{t:.3f}{name}"
    with lock_for(out):
        if not out.exists():
            cache.mkdir(parents=True, exist_ok=True)
            pre, off = find_seek(src, info, t)
            _atomic_ffmpeg(out, ["ffmpeg", "-hide_banner", "-v", "error", "-y", *dev, *source_in(info), *ss_args(pre), "-i", str(src),
                                 *(["-ss", str(off)] if off else []), "-map", f"0:{info['video_index']}", "-frames:v", "1",
                                 "-vf", vf, *_still_out(hdr_out), str(out)], "still")
    return out


def _clip_cmd(src, info, start, secs, settings, out, gpu_decode=True):
    """Video-only encode of [start, start+secs) with the real settings."""
    pre, off = find_seek(src, info, start)
    # H.264 encoders write a 3D video's label into the video as well, and ffmpeg can't decode that: see probing._decode_args
    once = ["-bsf:v", "filter_units=remove_types=6"] if ENCODERS[settings["encoder"]]["codec"] == "H.264" else []
    # -abort_on: where nothing decodes, ffmpeg calls a file with no frames a success, and VMAF or a size estimate then used it
    return ["ffmpeg", "-hide_banner", "-v", "error", "-y", "-abort_on", "empty_output",
            *hw_input_args(settings["encoder"], gpu_decode and gpu_decodes(settings, info)), *tonemap_args(settings, info)[0],
            *source_in(info), *ss_args(pre), "-i", str(src), *(["-ss", str(off)] if off else []), "-t", str(secs),
            "-map", f"0:{info['video_index']}", *video_args(settings, info),
            *once, "-an", "-sn", "-dn", "-f", "matroska", str(out)]


def check_video_goes_on(src, info, start, secs):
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


def encode_clip(src, info, start, secs, settings, out, what):
    """Runs _clip_cmd, and once more decoding on the CPU if it fails with the GPU decoding, as encode does."""
    check_video_goes_on(src, info, start, secs)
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
    hdr_out = hdr and options.AVIF_STILLS and info["hdr"] and not sdr_in
    d = cache / settings_key(settings, info)
    mkv, size_f = d / f"s_{t:.3f}.mkv", d / f"s_{t:.3f}.size"
    png = d / (f"s_{t:.3f}_hdr.avif" if hdr_out else f"s_{t:.3f}.png")
    start = max(0.0, t - SAMPLE_SECONDS / 2)
    secs = min(SAMPLE_SECONDS, info["duration"] - start)
    with lock_for(mkv):
        if clip_intact(size_f, int) and (png.exists() or not want_png):
            return png, int(size_f.read_text()), secs
        d.mkdir(parents=True, exist_ok=True)
        try:
            encode_clip(src, info, start, secs, settings, mkv, "sample encode")
            if want_png:
                _atomic_ffmpeg(png, ["ffmpeg", "-hide_banner", "-v", "error", "-y", "-ss", str(t - start),
                                     "-i", str(mkv), "-frames:v", "1",
                                     "-vf", display_filter(info, upscale_to=info, crop=crop_of(settings),
                                                           hdr_out=hdr_out, sdr_in=sdr_in),
                                     *_still_out(hdr_out), str(png)],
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


def motion(src, info, t, settings, cache: Path, tonemap=False, hdr=False):
    """The seconds around t as a video any browser plays: H.264, close enough to lossless that what you see is the
    encode's own work. settings None: the source's side. Both sides go through the same filters and come out the same
    size with the same frames, so they play in step. HDR is tonemapped, unless hdr (the browser plays HDR video) and
    the encode keeps it: then it's 10-bit VP9."""
    start = max(0.0, t - SAMPLE_SECONDS / 2)
    secs = min(SAMPLE_SECONDS, info["duration"] - start)
    sdr_in = bool(settings) and tonemaps(settings, info)
    d = cache / settings_key(settings, info) if settings else cache
    tm = tonemapper_for(info) if tonemap and info["hdr"] and not settings else None
    fix = [] if settings or tm else dv_to_hdr10(info)
    hdr_out = hdr and options.HDR_CLIPS and info["hdr"] and not sdr_in and not tm
    out = d / f"motion_{t:.3f}{'_tm-' + tm['name'] if tm else '_dv' if fix else ''}{'_hdr.webm' if hdr_out else '.mp4'}"
    with lock_for(out):
        if out.exists():
            return out
        d.mkdir(parents=True, exist_ok=True)
        dev, vf = [], display_filter(info, upscale_to=info if settings else None, crop=crop_of(settings or {}),
                                     hdr_out=hdr_out, sdr_in=sdr_in).removesuffix("format=yuv420p10le" if hdr_out else "format=rgb24")
        vf = ",".join([*fix, vf])
        clip = d / f"motion_{t:.3f}.mkv"
        try:
            if settings:
                encode_clip(src, info, start, secs, settings, clip, "preview encode")
                source = ["-i", str(clip)]
            else:
                pre, off = find_seek(src, info, start)
                source = [*source_in(info), *ss_args(pre), "-i", str(src), *(["-ss", str(off)] if off else []), "-t", str(secs),
                          "-map", f"0:{info['video_index']}"]
                if tm:
                    dev, chain = tonemapper_args(tm["name"], info)
                    vf = f"{chain},"
            color = SDR_TAGS if info["hdr"] else [x for flag, k in (
                ("-color_primaries", "color_primaries"), ("-color_trc", "color_transfer"), ("-colorspace", "color_space"))
                if info["color"].get(k) not in (None, "unknown") for x in (flag, info["color"][k])]
            codec = _HDR_CLIP_OUT if hdr_out else ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "12", *color,
                                                         "-movflags", "+faststart"]
            _atomic_ffmpeg(out, ["ffmpeg", "-hide_banner", "-v", "error", "-y", *dev, *source, "-vf",
                                 f"{vf}crop=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1,format=yuv420p{'10le' if hdr_out else ''}",
                                 *codec, "-fps_mode", "passthrough", "-enc_time_base", "demux", "-an", "-sn", "-dn", str(out)],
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
    if not clip_intact(out):
        W, H = info["width"], info["height"]

        def box(t):
            pre, off = find_seek(src, info, t)
            r = run(["ffmpeg", "-hide_banner", "-nostdin", *source_in(info), *ss_args(pre), "-i", str(src),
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
