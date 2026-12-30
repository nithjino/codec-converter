"""Reading a file: its streams, length, comb lines and seek problems, and which tracks an encode keeps."""
import functools
import hashlib
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor

from .encoders import run, shorten


def _stream_bitrate(s):
    """Bits/s of a stream from ffprobe; MKV stores it in a BPS tag. None when unknown."""
    tags = s.get("tags", {})
    for v in (s.get("bit_rate"), tags.get("BPS"), tags.get("BPS-eng")):
        if v and str(v).isdigit():
            return int(v)
    return None


@functools.lru_cache(maxsize=4096)
def _seek_lands_late(path, _key, video_index, start, t, decode_args):
    """True when a fast seek to t lands on a later frame. Some files (open-GOP x264 in old MKVs, some HEVC) index
    frames the decoder can't start from, so it drops frames up to the next real keyframe, often seconds later.
    _key: the file's file_key, so a replaced file is tested again."""
    r = run(["ffmpeg", "-hide_banner", "-nostdin", "-copyts", *decode_args, "-ss", str(t), "-i", path, "-map", f"0:{video_index}",
             "-frames:v", "1", "-vf", "showinfo", "-f", "null", "-"], timeout=60)
    m = re.search(r"pts_time:([\d.]+)", r.stderr)
    return not m or float(m[1]) - start - t > 0.25  # good seeks land within a frame (<0.05 s)


SEEK_MARGIN = 20.0  # longer than the keyframe spacing of any real encode (x264's default is 10 s)


def find_seek(src, info, t):
    """(seek to, then decode and drop) to start exactly at t. Where a seek lands late, it goes SEEK_MARGIN earlier,
    so the decoder reaches a frame it can start from before t; elsewhere straight to t. Tested at t itself: a file
    can have a few bad spots only."""
    if t <= 0 or not _seek_lands_late(str(src), file_key(src), info["video_index"], info["start"], t,
                                      tuple(info.get("decode_args", ()))):
        return t, 0.0
    pre = max(0.0, t - SEEK_MARGIN)
    return pre, t - pre


def ss_args(pre):
    """The input option that seeks to pre. None at 0: in some FLVs even -ss 0 skips to the second keyframe."""
    return ["-ss", str(pre)] if pre else []


COMB_MIN = 96  # of 128: combed scenes reach 104-128, the finest drawn detail (cobwebs) 80


def _combed(path, video_index, duration, decode_args=()):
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
        r = run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", *decode_args,
                 "-ss", f"{duration * (i + 0.5) / 12:.3f}", "-t", "5", "-i", str(path),
                 "-map", f"0:{video_index}", "-vf", vf, "-fps_mode", "passthrough", "-f", "null", "-"],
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


def side_data(path, stream):
    """The kinds of side data a video stream has, in the container or on its first frame. A light level of 0 and 0 means
    unknown and isn't counted: an MKV leaves it out."""
    r = run(["ffprobe", "-v", "error", "-select_streams", str(stream), "-read_intervals", "%+#1", "-show_entries",
             ("stream_side_data=side_data_type,max_content,max_average:"
              "frame_side_data=side_data_type,max_content,max_average"), "-of", "json", str(path)], timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"reading the HDR metadata failed: {shorten(r.stderr, 300)}")
    data = json.loads(r.stdout)
    return {sd.get("side_data_type") for x in (*data.get("streams", []), *data.get("frames", []))
            for sd in x.get("side_data_list", [])
            if sd.get("side_data_type") != LIGHT_LEVEL or sd.get("max_content") or sd.get("max_average")}


HDR10_PLUS = "HDR Dynamic Metadata SMPTE2094-40 (HDR10+)"
HDR_VIVID = "HDR Dynamic Metadata CUVA 005.1 2021 (Vivid)"
MASTERING = "Mastering display metadata"
LIGHT_LEVEL = "Content light level metadata"
_SEI = {"h264": "6", "hevc": "39"}


def _decode_args(video):
    """Input options without which ffmpeg can't decode this video stream, from ffprobe's JSON. When both the container and
    the video's own messages (SEI) say it's 3D, ffmpeg stops at the first frame with "File exists" (seen in 8.1 and 9.1).
    Without the messages the pictures are the same, and the container's label still reaches the output.
    shortcut: drops every message, closed captions too; drop this once ffmpeg takes the label twice."""
    kind = _SEI.get(video.get("codec_name"))
    if kind and any(sd.get("side_data_type") == "Stereo 3D" for sd in video.get("side_data_list", [])):
        return [f"-bsf:{video['index']}", f"filter_units=remove_types={kind}"]
    return []


def decode_args(path):
    """_decode_args of a file's video, for one that hasn't been probed."""
    r = run(["ffprobe", "-v", "error", "-select_streams", "V:0", "-show_streams", "-of", "json", str(path)], timeout=60)
    return [a for s in json.loads(r.stdout or "{}").get("streams", []) for a in _decode_args(s)]


PQ, HLG = "smpte2084", "arib-std-b67"


def _hdr(path, streams, video, ten_bit):
    """What kind of HDR a video is."""
    color = {k: video.get(k) for k in ("color_primaries", "color_transfer", "color_space")}
    trc = color["color_transfer"]
    def dovi(s):
        return next((sd for sd in s.get("side_data_list", []) if "dv_profile" in sd), {})
    # Blu-ray's M2TS keeps Dolby Vision in a second video track, which neither an encode nor a copy takes along
    apart = {} if dovi(video) else next((d for s in streams if s.get("codec_type") == "video" and (d := dovi(s))), {})
    dv = dovi(video) or apart
    profile, compat = dv.get("dv_profile"), dv.get("dv_bl_signal_compatibility_id")
    # no picture that plays without Dolby Vision: its colours are in Dolby's own form, and the file doesn't say so
    only = profile == 5 or (profile in (10, 20) and compat == 0)
    unlabelled = ten_bit and trc in (None, "unknown") and not dv
    side = side_data(path, video["index"]) if trc in (PQ, HLG) or unlabelled else set()
    hdr = trc in (PQ, HLG) or only
    dynamic = [*(["Dolby Vision"] if dv else []), *(["HDR10+"] if trc == PQ and HDR10_PLUS in side else []),
               *(["HDR Vivid"] if hdr and HDR_VIVID in side else [])]
    unsure = unlabelled and ("bt2020" in f"{color['color_primaries']} {color['color_space']}"
                             or bool(side & {HDR10_PLUS, HDR_VIVID, MASTERING}))
    base = {PQ: "HDR10", HLG: "HLG"}.get(trc or "", "HDR without a label" if unsure else "SDR" if dv else None)
    name = f"Dolby Vision {profile}" + (f".{compat}" if compat in (1, 2, 4) or (compat == 0 and profile != 5) else "")
    return {
        "hdr": hdr,
        # Dolby Vision without a picture underneath is converted to HDR10 before anything else sees it
        "color": {"color_primaries": "bt2020", "color_transfer": PQ, "color_space": "bt2020nc"} if only else color,
        "dv_profile": profile,
        "dv_compat": compat,  # what plays without Dolby Vision: 1 HDR10, 2 SDR, 4 HLG, 6 a Blu-ray's HDR10, 0 nothing
        "dv_only": only, "dv_apart": bool(apart),
        "dynamic_hdr": dynamic,  # HDR that changes from scene to scene, which most encodes drop
        "hdr_unsure": unsure, "mastered": MASTERING in side,
        # every format in the file, best first, for the page; empty: plain SDR
        "hdr_formats": [*([name] if dv else []), *(d for d in dynamic if d != "Dolby Vision"),
                        *([base] if base and not only else [])],
    }


def _title(s):
    """A track's name, which MP4s and MKVs keep under different tags."""
    return s.get("tags", {}).get("title") or s.get("tags", {}).get("name")


def probe(path):
    r = run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-show_chapters", "-of", "json", str(path)], timeout=60)
    if r.returncode != 0:
        raise ValueError(f"ffprobe failed: {r.stderr.strip()[:300]}")
    data = json.loads(r.stdout)
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    if video is None:
        raise ValueError("no video stream")
    duration = _duration(data, path)
    if duration <= 0:
        raise ValueError("unknown duration")
    videos = sum(s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic") for s in streams)
    pix = video.get("pix_fmt", "")
    ten_bit = any(x in pix for x in ("10", "12"))
    size = int(data["format"].get("size") or os.path.getsize(path))
    audio = [{"index": s["index"], "codec": s.get("codec_name"), "profile": s.get("profile"),
              "channels": s.get("channels"), "bitrate": _stream_bitrate(s), "lang": s.get("tags", {}).get("language"),
              "title": _title(s)}
             for s in streams if s.get("codec_type") == "audio"]
    bitrate = round(size * 8 / duration)
    num, _, den = (video.get("avg_frame_rate") or "0/1").partition("/")
    rotation = next((sd["rotation"] for sd in video.get("side_data_list", []) if "rotation" in sd), 0)
    # as it's shown: ffmpeg turns the picture before any filter sees it, so every size here is the upright one
    width, height = (video.get("height"), video.get("width")) if rotation % 180 else (video.get("width"), video.get("height"))
    hdr = _hdr(path, streams, video, ten_bit)
    return {
        "format": data["format"].get("format_name", ""),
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
        "ten_bit": ten_bit,
        **hdr,
        # tracks no output has, see dropped_tracks. Dolby Vision's own video track has its own rule, hdr_losses
        "more_videos": videos - 1 - hdr["dv_apart"],
        "data": _data_tracks(data),
        "picture_extras": _picture_extras(video),
        "created": data["format"].get("tags", {}).get("creation_time"),  # when a phone filmed it: ffmpeg leaves it out by itself
        **_ours(data),
        "rotation": rotation,
        # MPEG-2 (DVD, TV) can switch mid-file, and its flag tells only how it starts
        "interlaced": (video.get("field_order") in ("tt", "bb", "tb", "bt") or video.get("codec_name") == "mpeg2video")
                      and _combed(path, video["index"], duration, _decode_args(video)),
        "decode_args": _decode_args(video),
        "audio": audio,
        "audio_bytes": None,  # all audio tracks' bytes; measured by measure_audio when a track has no bitrate
        "subs": [{"index": s["index"], "codec": s.get("codec_name"), "lang": s.get("tags", {}).get("language"),
                  "title": _title(s), "forced": bool(s.get("disposition", {}).get("forced"))}
                 for s in streams if s.get("codec_type") == "subtitle"],
        "attachments": sum(s.get("codec_type") == "attachment" for s in streams),  # fonts, all copied
        # cover art: ffmpeg shows it as a one-picture video stream; encode attaches each to the output again
        "covers": [{"index": s["index"], "codec": s.get("codec_name"), "name": s.get("tags", {}).get("filename")}
                   for s in streams if s.get("codec_type") == "video" and s.get("disposition", {}).get("attached_pic")],
        "chapters": chapter_list(data),
        "start": float(data["format"].get("start_time") or 0),  # encodes start at 0, chapters moved with the picture
    }


def _picture_extras(video):
    """What a video stream holds beside the picture that ffmpeg decodes, so that only a copy of it keeps it."""
    tags, pix = video.get("tags", {}), video.get("pix_fmt", "")
    return [what for what, there in (
        # an MKV of a 3D Blu-ray, a phone's spatial video. Two eyes side by side are one picture, which encodes keep
        ("second eye (3D)", tags.get("stereo_mode") in ("block_lr", "block_rl") or "," in str(video.get("view_ids_available", ""))),
        ("transparency", tags.get("alpha_mode") == "1" or pix.startswith(("yuva", "rgba", "bgra", "argb", "abgr", "gbrap", "ya"))),
    ) if there]


def _data_tracks(data):
    """The kinds of data track worth keeping, such as gpmd, a GoPro's GPS. Not a timecode or an MP4's chapter track, which
    outputs keep in their own way, nor what only told a TV or a streaming player what's on. A track that ffprobe can't
    name has no codec_type, and counts too."""
    kinds = set()
    for s in data.get("streams", []):
        tag, codec = s.get("codec_tag_string", "["), s.get("codec_name", "unknown")
        if s.get("codec_type", "data") == "data" and tag != "tmcd" and not (tag == "text" and data.get("chapters")) and (
                codec not in ("epg", "scte_35", "timed_id3")):
            kinds.add(codec if tag.startswith("[") else tag)  # [6][0][0][0]: a TS has numbers there
    return sorted(kinds)


def chapter_list(data):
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
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    duration = _duration(data, path)
    if video is None or duration <= 0:
        raise ValueError("no video stream or unknown duration")
    num, _, den = (video.get("avg_frame_rate") or "0/1").partition("/")
    fps = int(num) / int(den) if num.isdigit() and den.isdigit() and int(den) else 24.0
    size = int(data["format"].get("size") or os.path.getsize(path))
    return {"codec": video.get("codec_name"), "width": video.get("width") or 0, "height": video.get("height") or 0,
            "fps": fps, "duration": duration, "size": size, "bitrate": round(size * 8 / duration),
            "audio_bits": sum(_stream_bitrate(s) or 0 for s in streams if s.get("codec_type") == "audio"),
            **_ours(data)}


def likely_saving(q):
    """Rough bytes an encode would save: the file minus what video at TARGET_BPP plus the known audio would take."""
    video = q["width"] * q["height"] * q["fps"] * q["duration"] * TARGET_BPP / 8
    return max(0, round(q["size"] - video - q["audio_bits"] * q["duration"] / 8))


# The codes of one language: MKVs say ger, MP4s deu, and some files de
_SAME_LANG = """eng en, jpn ja, kor ko, ger deu de, fre fra fr, spa es, ita it, por pt, rus ru, chi zho zh, dut nld nl, swe sv, nor no,
    nob nb, dan da, fin fi, pol pl, cze ces cs, slo slk sk, hun hu, tur tr, ara ar, heb he, hin hi, tha th, vie vi, ind id, ukr uk,
    rum ron ro, gre ell el, bul bg, per fas fa, may msa ms, ice isl is, alb sqi sq, arm hye hy, baq eus eu, bur mya my, geo kat ka,
    mac mkd mk, mao mri mi, tib bod bo, wel cym cy, cat ca, hrv hr, srp sr, slv sl, est et, lav lv, lit lt, tam ta, tel te, ben bn,
    urd ur"""
_LANG = {code: codes.split()[0] for codes in _SAME_LANG.split(",") for code in codes.split()}


def _lang_ok(lang, langs):
    code = (lang or "und").lower().split("-")[0]  # en-US
    return (code in ("und", "mis", "mul", "zxx", "qaa") or len(code) == 2 and code not in _LANG  # says nothing we know: kept
            or _LANG.get(code, code) in {_LANG.get(x, x) for x in langs})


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


def stereo_source(settings, info):
    """The surround track an extra stereo track is made from, or None: when it's off, nothing kept is surround, or that
    language has a stereo track already. Commentaries count as neither."""
    a = settings.get("audio") or {}
    if not a.get("add_stereo"):
        return None
    kept = [t for t in kept_streams(info, a.get("langs"))[0] if "comment" not in (t.get("title") or "").lower()]
    first = next((t for t in kept if (t.get("channels") or 0) > 2), None)
    if first and any(t.get("channels") == 2 and t.get("lang") == first.get("lang") for t in kept):
        return None
    return first


def dropped_tracks(info, settings=None):
    """What this file has that no output does, whatever the settings, in words: whole tracks, and what is in the video
    beside its picture, which only a copy keeps."""
    return [*(["extra video tracks"] if info.get("more_videos") else []),
            *(["teletext or EIA-608 subtitles"] if any(s["codec"] in NOT_IN_MKV for s in info.get("subs", [])) else []),
            *([] if (settings or {}).get("encoder") == "copy" else info.get("picture_extras", [])),
            *([f"data tracks ({', '.join(info['data'])})"] if info.get("data") else [])]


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


def file_key(path):
    st = os.stat(path)
    return hashlib.sha1(f"{path}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()[:16]
