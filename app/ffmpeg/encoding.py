"""The full encode, and the checks on what came out."""
import bisect
import errno
import functools
import itertools
import json
import operator
import os
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from fractions import Fraction
from pathlib import Path

from .commands import (
    encode_cmd,
    fit,
    gpu_decodes,
    input_args,
    length,
    prepare,
    ten_bit,
    video_args,
)
from .encoders import error_text, run, shorten, source_in
from .hdr import keeps_dv, tonemapper_args, tonemapper_for, tonemaps
from .probing import (
    chapter_list,
    decode_args,
    find_seek,
    is_mp4,
    output_streams,
    probe,
    side_data,
    ss_args,
    stereo_source,
)
from .quality import Cancelled
from .sizes import crop_of, out_size
from .stills import check_ran, check_video_goes_on

CHECK_SAMPLES, CHECK_SECONDS = 20, 2  # quick integrity check


class AudioBroken(RuntimeError):
    """Only the audio is at fault, so decoding the video on the CPU won't help. verify's error when only audio decoders
    complained, as in "[mp3float @ 0x..] Header missing": frames copied from a damaged source stay damaged, and
    re-encoding the audio drops them. _check_sound's when that dropped too much."""


@functools.cache
def _decoders(kind):
    """ffmpeg's decoders of one kind: "A" audio, "S" subtitles."""
    return {l.split()[1] for l in run(["ffmpeg", "-hide_banner", "-decoders"]).stdout.splitlines()
            if l.startswith(f" {kind}") and len(l.split()) > 1}


def _audio_only(err):
    """True when every ffmpeg component named in err ("[aac @ 0x..]", "[aist#0:1/mp3 @ 0x..]",
    "[dec:mp3float @ 0x..]") is an audio stream or decoder."""
    names = {n.removeprefix("dec:") for n in re.findall(r"\[([\w#:/]+) @ 0x", err)}
    return bool(names) and all(n.startswith("aist#") or n in _decoders("A") for n in names)


COLD_STARTS, COLD_SECONDS, SEGMENT_SECONDS = 16, 3, 6


def _decode_errors(r):
    # Duplicate audio timestamps (common in MKV, copied as-is from the source) make the null muxer complain;
    # the file plays fine, so only other messages count.
    # Nor do a subtitle decoder's: none of these checks decode subtitles, so it speaks only of the first packets, which
    # ffmpeg looks at to open the file, and those are the source's own ("[pgssub @ 0x..] Invalid object id 0").
    def counts(l):
        name = re.match(r"\[(\w+) @ 0x", l)
        return ("non monotonically increasing dts" not in l and "Last message repeated" not in l
                and not (name and name[1] in _decoders("S")))
    return "\n".join(l for l in r.stderr.strip().splitlines() if counts(l))


def _packets(path, stream):
    """The packets of one stream, in file order ({"pts", "dts", "pos", "flags"}, strings), and its time base."""
    r = run(["ffprobe", "-v", "error", "-select_streams", stream, "-show_entries",
             "stream=time_base:packet=pts,dts,pos,flags", "-of", "json", str(path)], timeout=3600)
    check_ran(r, "listing the packets")
    data = json.loads(r.stdout)
    num, den = data["streams"][0]["time_base"].split("/")
    return data.get("packets", []), Fraction(int(num), int(den))


def _decoded_frames(src, info):
    """The frames ffmpeg gives an encoder from src, as {"pts"} in the stream's time base like _packets' packets, and what
    the decoder complained of. Made by ffmpeg with the encode's own input, clock and frame options, decoding on the CPU:
    how it times and counts odd frames is never worked out here. A full decode, so slow."""
    # the audio is read too, as the encode reads it: past a damaged spot in an AVI, ffmpeg finds other packets without it
    audio = ["-map", "0:a", "-c", "copy", "-f", "null", "-"] if info["audio"] else []
    r = run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", *source_in(info), "-i", str(src),
             "-map", f"0:{info['video_index']}", "-vf", "scale=16:16,format=gray",  # tiny: only the times are used
             "-enc_time_base", "demux", "-fps_mode", "passthrough", "-f", "framecrc", "-", *audio],
            timeout=max(600, info["duration"] * 3))
    err = _decode_errors(r)
    if r.returncode != 0:
        raise RuntimeError(f"the source can't be decoded to match its frames: {shorten(err, 300) or f'ffmpeg exited {r.returncode}'}")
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
                             "-map_metadata", "-1",  # ffmpeg can't read a tag of 1024 bytes or more back from nut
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
    r.stderr = error_text(["ffmpeg"], r.returncode, r.stderr)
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
    fix = decode_args(path)
    if thorough:
        checks = [["-i", str(path), "-map", "0:a?", "-vn", *decode]]  # the audio, all of it; the video below
    elif duration < CHECK_SAMPLES * CHECK_SECONDS * 5:  # a short file decodes quickly anyway
        checks = [[*fix, "-i", str(path), "-map", "0:V", "-map", "0:a?", *decode]]  # V: video that isn't cover art
    else:
        step = (duration - CHECK_SECONDS) / (CHECK_SAMPLES - 1)
        checks = [["-i", str(path), "-map", "0:V", "-map", "0:a?", "-c", "copy", "-f", "null", "-"]]
        checks += [[*fix, "-ss", f"{i * step:.3f}", "-t", str(CHECK_SECONDS), "-i", str(path), "-map", "0:V",
                    "-map", "0:a?", *decode] for i in range(CHECK_SAMPLES)]
    for args in checks:
        r = run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", *args], timeout=max(600, duration * 3))
        err = _decode_errors(r)
        if r.returncode != 0 or err:
            if "does not contain any stream" in err:  # thorough's audio pass on a file with no audio
                continue
            raise (AudioBroken if _audio_only(err) else RuntimeError)(
                f"the output doesn't decode cleanly: {shorten(err, 300) or f'ffmpeg exited {r.returncode}'}")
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


def _quietly(args, keep_going):
    """Errors ffmpeg reports for args, run behind everything else on the CPU. keep_going is asked every second."""
    args = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", *args]
    with tempfile.TemporaryFile() as log:  # a badly damaged file can log more than a pipe holds
        p = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=log)
        try:
            os.setpriority(os.PRIO_PROCESS, p.pid, 19)  # not the nice command: the slim image has none
            while p.poll() is None:
                if not keep_going():
                    raise Cancelled
                with suppress(subprocess.TimeoutExpired):
                    p.wait(1)
        finally:
            p.kill()  # does nothing to one that has ended
            p.wait()
        log.seek(0)
        text = log.read(1_000_000).decode(errors="replace")
    r = subprocess.CompletedProcess(args, p.returncode, "", error_text(["ffmpeg"], p.returncode, text))
    return _decode_errors(r) or (f"ffmpeg exited {p.returncode}" if p.returncode else "")


def health(path, every_frame=False, keep_going=lambda: True):
    """What is wrong with a video that's already in the library, in one line, or "" when it's fine. Without every_frame,
    the file is read through and CHECK_SAMPLES short stretches are decoded, as in verify. verify itself is stricter: it
    fails seeks that only our own encodes promise."""
    try:
        info = probe(path)
        if info["duration"] > 60:  # a last frame can last a few seconds, so a short clip says nothing
            check_video_goes_on(path, info, info["duration"] * 0.95, 1)
    except (ValueError, RuntimeError, subprocess.TimeoutExpired) as e:
        return str(e)
    fix = info["decode_args"]
    streams = ["-map", "0:V", "-map", "0:a?"]
    decode = [*streams, "-fps_mode", "passthrough", "-enc_time_base", "demux", "-f", "null", "-"]
    if not every_frame and info["duration"] >= CHECK_SAMPLES * CHECK_SECONDS * 5:
        step = (info["duration"] - CHECK_SECONDS) / (CHECK_SAMPLES - 1)
        checks = [["-i", str(path), *streams, "-c", "copy", "-f", "null", "-"]]
        checks += [[*fix, "-ss", f"{i * step:.3f}", "-t", str(CHECK_SECONDS), "-i", str(path), *decode]
                   for i in range(CHECK_SAMPLES)]
        if not any(_quietly(c, keep_going) for c in checks):
            return ""
        # a seek into a healthy file can complain too, when it lands between keyframes: only a decode from the start tells
    lines = re.sub(r" @ 0x[0-9a-f]+", "", _quietly([*fix, "-i", str(path), *decode], keep_going)).splitlines()
    return "" if not lines else lines[0][:300] + (f" (and {len(lines) - 1} more)" if lines[1:] else "")


def _plan_streams(settings, info):
    """How many streams of each kind the encode should have: one video, the audio and subtitles Keep languages
    keeps, with the added stereo track, and every attachment, cover art included."""
    audio, subs = output_streams(settings, info)
    return {"video": 1, "audio": len(audio) + bool(stereo_source(settings, info)), "subtitle": len(subs),
            "attachment": 0 if is_mp4(settings) else info.get("attachments", 0) + len(info.get("covers", []))}


_HDR10 = ("Mastering display metadata", "Content light level metadata")


def _hdr10_data(path, stream):
    """Which HDR10 metadata blocks a video stream has, in the container or on its first frame."""
    return side_data(path, stream) & set(_HDR10)


def check_output(src, info, dst, settings):
    """Raises unless the encode at dst is what was planned: the streams Keep languages keeps, the source's chapters,
    the planned bit depth, colours and HDR (or SDR when tonemapped), and the source's frames, each shown at its time
    and, in spots spread through the file, with the source's picture.
    Audio that was converted has sound wherever the source's has. Returns the output's keyframes for verify."""
    r = run(["ffprobe", "-v", "error", "-show_streams", "-show_chapters", "-of", "json", str(dst)], timeout=120)
    check_ran(r, "reading the output")
    data = json.loads(r.stdout)
    streams = [s for s in data.get("streams", []) if not s.get("disposition", {}).get("attached_pic")]
    got = {k: sum(s.get("codec_type") == k for s in streams) for k in ("video", "audio", "subtitle", "attachment")}
    got["attachment"] += len(data.get("streams", [])) - len(streams)  # cover art
    if got != (want := _plan_streams(settings, info)):
        diff = ", ".join(f"{got[k]} {k} (expected {want[k]})" for k in want if got[k] != want[k])
        raise RuntimeError(f"the output has {diff}")
    chapters = chapter_list(data)
    # ffmpeg moves the timeline, chapters too, to 0; a trim has none
    want = [] if info.get("clip") else [max(0.0, c - info["start"]) for c in info["chapters"]]
    if len(chapters) != len(want) or any(abs(a - b) > 0.001 for a, b in zip(chapters, want)):
        raise RuntimeError(f"the output has {len(chapters)} chapters where the source has {len(info['chapters'])}, "
                           "or they start at other times")
    v = next(s for s in streams if s.get("codec_type") == "video")
    pix = v.get("pix_fmt", "")
    copy = settings["encoder"] == "copy"
    side = {k: x for sd in v.get("side_data_list", []) for k, x in sd.items()}
    if (turn := side.get("rotation", 0)) != (info.get("rotation", 0) if copy else 0):  # an encode is already upright
        raise RuntimeError(f"the output is turned by {turn} degrees, so it would play sideways")
    dv = info.get("dv_profile") if copy and not info.get("dv_apart") else None
    if not copy and keeps_dv(settings, info):
        dv = 10 if v.get("codec_name") == "av1" else 8
    if side.get("dv_profile") != dv:
        raise RuntimeError("the output lost its Dolby Vision data" if dv else "the output is marked as Dolby Vision, which wasn't planned")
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
        if copy and info.get("dv_only"):  # tagged with nothing, like its source: the colours in info are what it's converted to
            known = {}
        want_tags = known if copy or ten else {}  # 8-bit encodes are written untagged, which players read as BT.709
        converted = info.get("dv_only") and not copy
        want_hdr10 = _hdr10_data(src, str(info["video_index"])) if info["hdr"] and not converted else set()
    if bad := {k: tags.get(k) for k, x in want_tags.items() if tags.get(k) != x}:
        raise RuntimeError(f"the output's colours are tagged {bad}, planned {want_tags}")
    if (hdr10 := _hdr10_data(dst, "v:0")) != want_hdr10:
        raise RuntimeError(f"the output's HDR10 metadata is {sorted(hdr10) or 'missing'}, planned "
                           f"{sorted(want_hdr10) or 'none'}")
    keys, shown = check_timing(src, info, dst)
    if not copy and shown:
        _check_picture(src, info, dst, settings, shown)
    _check_sound(src, info, dst, settings, [s for s in streams if s.get("codec_type") == "audio"])
    return keys


SOUND_LOST = 1.0  # seconds: a few damaged frames are no reason to keep a file


def _sound(path, indexes, video, before):
    """The tenths of a second in which each audio track has packets, by the clock ffmpeg gives an encode."""
    tracks, tb = [set() for _ in indexes], {}
    # the video is read too, as the encode reads it (see _decoded_frames)
    args = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", *before, "-i", str(path),
            *(x for i in indexes for x in ("-map", f"0:{i}")), "-c", "copy", "-f", "framecrc", "-",
            "-map", f"0:{video}", "-c", "copy", "-f", "null", "-"]
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as p:
        assert p.stdout is not None  # stdout=PIPE above
        for line in p.stdout:  # as they come: TrueHD has millions of packets
            if line.startswith("#tb "):
                i, rate = line[4:].split(":")
                tb[int(i)] = float(Fraction(rate.strip())) * 10
            elif not line.startswith("#"):
                i, dts, _, secs = map(int, line.split(",", 4)[:4])
                # at most 0.2 s, longer than any packet: an MP4 stretches the last one before a gap over all of it
                tracks[i].update(range(int(dts * tb[i]), int(dts * tb[i] + min(secs * tb[i], 2)) + 1))
    if p.returncode:
        raise RuntimeError(f"listing the sound of {Path(path).name} failed: ffmpeg exited {p.returncode}")
    return tracks


def _check_sound(src, info, dst, settings, outputs):
    """Raises when converted audio is silent where the source has sound: ffmpeg leaves out what it can't decode, still
    calls that a success, and what's left decodes cleanly. Copied audio is the source's own. outputs: its audio streams."""
    sources, _ = output_streams(settings, info)
    copied = len(sources) if (settings.get("audio") or {}).get("mode", "copy") == "copy" else 0
    if stereo := stereo_source(settings, info):
        sources = [*sources, stereo]
    pairs = [(a["index"], b["index"]) for i, (a, b) in enumerate(zip(sources, outputs, strict=True))
             if i >= copied or a["codec"] != b.get("codec_name")]  # some can't be copied into every container
    if not pairs or info.get("clip"):  # a trim never replaces its original
        return
    ours = _sound(dst, [b for _, b in pairs], "V", ["-copyts"])
    # ffmpeg's parsers throw damaged packets away, and those are the ones to count. Off only where every packet has its own
    # time: elsewhere, as in a VOB, the times would be guesses, so there less of the damage is seen
    raw = ["-fflags", "+noparse"] if info.get("format", "").startswith(("matroska", "mov", "mpegts")) else []
    theirs = _sound(src, [a for a, _ in pairs], info["video_index"], [*source_in(info), *raw])
    for n, (a, b) in enumerate(zip(theirs, ours, strict=True), 1):
        if len(lost := a - b) > SOUND_LOST * 10:
            at = max(0, min(lost)) // 10
            raise AudioBroken(f"{len(lost) / 10:.0f} s of sound is missing from converted audio track {n}, first at "
                              f"{at // 60}:{at % 60:02d}: the source's audio is probably damaged there")


SPOTS, SPOT_FRAMES, SPOT_LAG, SPOT_BACK = 20, 24, 2, 30
CELLS = 64, 36
CELL_LIMIT = 64  # of 255: good encodes reach 28 on real videos and 59 on the hardest test pattern, damage starts near 100


def _cells(before, path, vf, n):
    """n frames of a video, each shrunk to CELLS: the average brightness and colours of every cell."""
    args = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", *before, "-i", str(path), *vf[0], "-vf",
            f"{vf[1]}scale={CELLS[0]}:{CELLS[1]}:flags=area:out_range=tv,format=yuv444p", "-frames:v", str(n),
            "-fps_mode", "passthrough", "-f", "rawvideo", "-"]
    r = subprocess.run(args, check=False, capture_output=True, timeout=600)
    err = error_text(args, r.returncode, r.stderr.decode(errors="replace"))
    if r.returncode:
        raise RuntimeError(f"comparing the picture with the source's failed: {shorten(err, 300)}")
    size = CELLS[0] * CELLS[1] * 3
    return [r.stdout[i:i + size] for i in range(0, len(r.stdout) - size + 1, size)]


def _check_picture(src, info, dst, settings, shown):
    """Raises when a stretch of the output shows another picture than the source: garbage that decodes cleanly, such as
    green, smeared or black frames from a GPU. Compared as small pictures, where compression and film grain average out.
    shown: check_timing's times of each frame. shortcut: SPOTS short stretches, so damage between them is missed; compare
    every frame if that shows up."""
    a, b = shown
    tool = tonemapper_for(info) if tonemaps(settings, info) else None
    dev, tm = tonemapper_args(tool["name"], info) if tool else ([], None)
    ref = "".join(f"{f}," for f in prepare(info, crop_of(settings), tm))
    w, h = out_size(settings, info)
    fix = decode_args(dst)

    def between(times, i):  # just before frame i, clear of either clock's rounding
        return max(0.0, float(times[i - 1] + times[i]) / 2) if i else 0.0

    def worst(i, back):
        """The largest difference of any cell, in the source's best alignment. back: decode from this much earlier."""
        first = max(0, i - SPOT_LAG)  # an AVI's frames can come out a frame or two from where its packets say
        t = between(a, first)
        pre, off = (max(0.0, t - back), min(t, back)) if back else find_seek(src, info, t)
        x = _cells([*dev, *source_in(info), *ss_args(pre)], src,
                   (["-map", f"0:{info['video_index']}"], (f"trim=start={off}," if off else "") + ref), SPOT_FRAMES + 2 * SPOT_LAG)
        t = between(b, i)
        pre, off = max(0.0, t - back), min(t, back)
        y = _cells([*fix, *(["-seek_timestamp", "1"] if pre else []), *ss_args(pre)], dst,
                   (["-map", "0:v:0"], (f"trim=start={off}," if off else "") + f"crop={w}:{h}:0:0,"), SPOT_FRAMES)
        found = []
        for lag in range(i - first - SPOT_LAG, i - first + SPOT_LAG + 1):
            pairs = list(zip(x[max(0, lag):], y[max(0, -lag):], strict=False))
            if len(pairs) * 2 >= len(y) > 0:
                found.append(max(max(map(abs, map(operator.sub, p, q))) for p, q in pairs))
        return min(found, default=256)

    def check(i):
        # again from further back: some sources only decode right from well before the spot
        if worst(i, 0) > CELL_LIMIT and worst(i, SPOT_BACK) > CELL_LIMIT:
            return float(b[i])
        return None

    last = max(0, len(b) - SPOT_FRAMES)
    with ThreadPoolExecutor(4) as pool:
        bad = [t for t in pool.map(check, sorted({last * k // (SPOTS - 1) for k in range(SPOTS)})) if t is not None]
    if bad:
        at = ", ".join(f"{int(t) // 60}:{int(t) % 60:02d}" for t in bad[:5])
        raise RuntimeError(f"the picture doesn't match the source's at {at}{' and later' if len(bad) > 5 else ''}")


def _captions(path, stream, start, duration):
    """Whether a video's own messages hold closed captions, at any of 10 spots."""
    spots = ",".join(f"{start + duration * k / 10:.3f}%+#10" for k in range(10))
    r = run(["ffprobe", "-v", "error", "-select_streams", stream, "-read_intervals", spots,
             "-show_entries", "frame_side_data=side_data_type", "-of", "csv=p=0", str(path)], timeout=600)
    return "Closed Captions" in r.stdout


CROP_SLACK = 8  # pixels of picture past a crop's edge that may be junk


def _cut_by_crop(src, info, crop):
    """The time in seconds of a picture that reaches outside the crop, or None. Looks at every keyframe: a new scene starts
    with one, so this finds the short full-frame scenes that detect_crop's few spots miss."""
    r = run(["ffmpeg", "-hide_banner", "-nostdin", "-skip_frame", "nokey", *source_in(info), "-i", str(src),
             "-map", f"0:{info['video_index']}", "-vf", "cropdetect=round=2:reset=0:skip=0", "-fps_mode", "passthrough",
             "-f", "null", "-"], timeout=max(3600, info["duration"]))
    check_ran(r, "looking for picture outside the crop")
    w, h, x, y = crop
    for t, *box in re.findall(r" t:([\d.]+).* crop=(\d+):(\d+):(\d+):(\d+)", r.stderr):
        bw, bh, bx, by = map(int, box)
        if min(bx - x, by - y, x + w - bx - bw, y + h - by - bh) < -CROP_SLACK:
            return float(t)
    return None


def lost(src, info, dst, settings):
    """What an encode that passed its checks still doesn't have of its source, in words. Only for when the original is about
    to go: it reads all of a recording, or of a video that was cropped."""
    found = []
    if info.get("format", "").startswith(("mpeg", "flv")):  # a track can begin anywhere, and ffmpeg looks only at both ends
        r = run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "warning", "-i", str(src), "-map", f"0:{info['video_index']}",
                 "-c", "copy", "-f", "null", "-"], timeout=max(3600, info["duration"]))
        check_ran(r, "looking for more tracks")
        found += [f"{kind} track that begins later on" for kind in sorted(set(re.findall(r"New (audio|subtitle|video) stream", r.stderr)))]
    r = run(["ffprobe", "-v", "error", "-select_streams", str(info["video_index"]), "-read_intervals", "9999999",  # only its end
             "-show_entries", "packet=pts", "-of", "csv=p=0", str(src)], timeout=600)
    if re.search("ended prematurely|partial file", r.stderr):  # a download that isn't finished, say
        found.append("ending, because the original is cut off")
    if info.get("video_codec") in ("h264", "hevc", "mpeg2video") and settings.get("encoder") != "copy" and (
            _captions(src, str(info["video_index"]), info["start"], info["duration"])
            and not _captions(dst, "v:0", 0, info["duration"])):
        found.append("closed captions")
    # a hole in the file, as in a stalled download, takes picture and sound away together. Neither alone says much: a still
    # picture can last long, and sound can pause
    played = sorted(set().union(*_sound(dst, ["v:0", *(f"a:{n}" for n in range(len(probe(dst)["audio"])))], "V", ["-copyts"])))
    a, b = max(itertools.pairwise(played), key=lambda g: g[1] - g[0], default=(0, 0))
    if b - a > SOUND_LOST * 10:
        a, b = a // 10, b // 10
        found.append(f"picture and sound from {a // 60}:{a % 60:02d} to {b // 60}:{b % 60:02d}, where ffmpeg found none in the original")
    if (crop := crop_of(settings)) and (t := _cut_by_crop(src, info, crop)) is not None:
        found.append(f"picture outside the crop at {int(t) // 60}:{int(t) % 60:02d}")
    return found


def check_timing(src, info, dst):
    """Raises unless the output's video shows the source's frames, as many and each at its time: within one tick of
    the coarser of the two clocks, read from each file's first frame (an encode may move the whole timeline).
    Catches dropped or repeated frames and a variable frame rate forced onto one rate, which decode cleanly.
    Returns the output's keyframes, and for _check_picture each frame's time in the source (counted from the file's
    start) and in the output, or None for a trim."""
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
    a = [t - Fraction(info["start"]) for t in times(a_pk, a_tb)]
    if err := mismatch(times(a_pk, a_tb)):
        frames, damage = _decoded_frames(src, info)
        a = times(frames, a_tb)  # ffmpeg counts these from the file's start already
        if err := mismatch(a):
            raise RuntimeError(err + (f"; the source itself has decode errors: {damage[-300:]}" if damage else ""))
    return _keyframes(b_pk, b_tb), None if info.get("clip") else (a, b)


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
        # -ss: ffmpeg hands over the picture first but still reads on to the end of the file, 13 GB for a 20 KB cover
        check_ran(run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-ss", str(info["duration"]), "-i", str(src),
                    "-map", f"0:{c['index']}", "-c", "copy", "-frames:v", "1", "-f", "image2", "-update", "1", str(out[-1])], timeout=120),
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
    return RuntimeError(shorten(error_text(["ffmpeg"], rc, msg), 800) or f"ffmpeg exited {rc}")


def _finish(part, dst):
    sync(part)  # on the disk before it has its name, and the name before the original can go. It can take a while
    if dst.exists():  # it wasn't there when the encode started, so it's someone else's
        part.unlink()
        raise RuntimeError(f"{dst.name} appeared while this was being encoded; it was left as it is")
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
        if not on_gpu or "No space left on device" in msg:  # a full drive is as full for the CPU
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
            first = ["ffmpeg", "-hide_banner", "-nostdin", "-y", *input_args(src, plan, info, on_gpu), *video_args(plan, info),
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
