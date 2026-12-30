"""VMAF: scoring settings on a file, searching for the smallest quality that passes, and estimating the size."""
import json
import os
import re
import statistics
import subprocess
from pathlib import Path

from .commands import STEREO_KBPS, length, prepare
from .encoders import ENCODERS, SAMPLE_SECONDS, run, shorten, source_in
from .hdr import tonemap_filter, tonemapper_args, tonemapper_for, tonemaps
from .probing import find_seek, kept_streams, ss_args, stereo_source
from .sizes import crop_of, out_size
from .stills import clip_intact, encode_clip, lock_for, settings_key


def check_target(t):
    t = float(t)
    if not 50 <= t <= 99:  # also rejects NaN
        raise ValueError(f"VMAF target must be between 50 and 99, got {t:g}")
    return t


# 95 ≈ indistinguishable from the source for most viewers (Netflix puts ~6 VMAF points at one just-noticeable
# difference). The floor stops one bad scene (grain, dark) hiding behind a good average.
VMAF_TARGET = check_target(os.environ.get("VMAF_TARGET") or 95)  # default; the UI can pick another
FLOOR_GAP = 2
TUNE_CLIPS = 5  # at least; more in a long file (tune_clips)
SCORES = 7  # bumped when scoring changes, so old VMAF scores and quality searches aren't reused


class Cancelled(Exception):
    pass


def tune_clips(info):
    """How many clips a file is scored on: 5 up to 13 minutes, 7 for 22, 10 for 45, 15 for 95, 16 from 110.
    A longer file varies more: on 7,421 files near their target, the clips' scores typically spread (standard deviation)
    1.35 points under 15 minutes, 2.05 at 30 to 50 and 2.47 over 110. These counts keep the average about 0.6 off
    whatever the length."""
    return min(16, max(TUNE_CLIPS, round(1.5 * (length(info) / 60) ** 0.5)))


def score_clips(info):
    """[(start, seconds)] of the clips a file is scored on, spread evenly through the part a trim keeps."""
    n = tune_clips(info)
    at, dur = info.get("clip") or (0.0, info["duration"])
    one = min(SAMPLE_SECONDS, dur)
    return [(at + min(max(0.0, dur * (i + 0.5) / n - one / 2), dur - one), one) for i in range(n)]


def _screen(w, h, fps):
    """((w, h) to score a w x h picture at, model). A model judges pixels as large as its own screen shows them: 1080p,
    or 4K over 1440p. A smaller picture is scaled up to fill that screen, as a player does; at its own size, 480p scored
    up to 18 points too high. One within a tenth of the screen's size stays as it is.
    50 and 60 fps have models of their own (hfr): the plain ones score them too low. Needs libvmaf 3.2 or later."""
    long, short = max(w, h), min(w, h)
    screen, view = ((3840, 2160), "1d5h_2160") if long > 2560 or short > 1440 else ((1920, 1080), "3d0h")
    model = f"vmaf_v1.0.16_{'hfr_' if (fps or 0) > 40 else ''}{view}"
    k = min(screen[0] / long, screen[1] / short)
    return (round(w * k / 2) * 2, round(h * k / 2) * 2) if k > 1.1 else (w, h), model


# Banding (CAMBI) isn't counted. VMAF v1 takes points for it in the encode without comparing it with the source, and losing
# film grain sets it off: a grainy film at 4 Mbps lost 6 points on average and 8 on its worst clip, so Auto went for
# files 2.5 times the source's size. Without it v1 is within about a point of the older v0.6.1.
_NO_BANDING = "\\\\:cambi.cambi_max_val=0"  # added to a model's name


def _libvmaf(model):
    return f"libvmaf=shortest=1:n_threads={os.cpu_count() or 4}:model=version={model}{_NO_BANDING}"


# Recreated grain never matches the source's own, pixel by pixel, so with it VMAF drops by up to 6 points at the same
# compression, and Auto would fight it with more bytes. So such an encode is scored without its grain, against a clip
# that lost the same grain and next to nothing else: the score is then the compression's alone. On clips with known noise
# it's within half a point at light grain, about 3 points low at grain 20 and 8 at 40. Detail lost with the grain doesn't
# show in it.
_GRAIN_REF = {"quality": 4, "preset": "10"}  # a slower preset gives the same score
_NO_GRAIN = ["-c:v", "libdav1d", "-export_side_data", "film_grain"]  # the grain is reported, not drawn


def _grain_vmaf(ref, info, clip, out_size, tonemap):
    """VMAF of an encoded clip against ref, a near-lossless encode of the same frames, both without their grain."""
    (w, h), model = _screen(*out_size, fps=info["fps"])
    norm = f"{tonemap_filter(info) + ',' if info['hdr'] and not tonemap else ''}settb=AVTB,setpts=N,setsar=1,format=yuv420p10le"
    r = run(["ffmpeg", "-hide_banner", "-nostdin", *_NO_GRAIN, "-i", str(clip), *_NO_GRAIN, "-i", str(ref),
             "-lavfi", (f"[0:v]scale={w}:{h}:flags=bicubic,{norm}[d];[1:v]scale={w}:{h}:flags=bicubic,{norm}[r];"
                       f"[d][r]{_libvmaf(model)}"), "-f", "null", "-"], timeout=900)
    return _vmaf_score(r)


def _vmaf_score(r):
    """The clip's score. The source needs none of its own to compare with: against itself it scored 100 on all 59 clips
    of 26 files tried. With banding counted (_NO_BANDING) it was as low as 93."""
    m = re.search(r"VMAF score: ([\d.]+)", r.stderr)
    if not m:
        raise RuntimeError(f"VMAF failed: {shorten(r.stderr, 300)}")
    return float(m[1])


def vmaf(src, info, start, secs, clip, out_size, crop=None, tonemap=False):
    """VMAF of an encoded clip against the same seconds of the source. Both sides are decoded with the
    same accurate seek (a stream-copied reference starts on a different frame and ruins the score).
    Frames are paired by number, not timestamp: the encode re-rounds timestamps, which pairs some clips
    one frame off and scores them ~40. Both sides get the same clock first (settb): with N/FRAME_RATE/TB,
    MKV's 1 ms clock still rounds some frames just ahead of their source frame on other clocks. The reference is capped a second past the clip so decoding stops
    (without -t it decodes on to the end of the film); shortest=1 drops the extra frames.
    out_size: the intended output size; hardware padding beyond it is cropped off (it's warned about
    separately), then both sides are scaled to the screen the model is for (_screen), the way a player shows them.
    HDR: both sides are tonemapped to SDR the same way first, so VMAF scores what an SDR screen shows.
    crop: the reference is cut to the same box, so the bars neither help nor hurt the score.
    tonemap: the clip was tonemapped to SDR. The reference goes through the same tonemapper and the clip through
    none, so the score is the compression's alone: the tonemap's own look is a choice, not damage."""
    (w, h), model = _screen(*(crop[:2] if crop else (info["width"], info["height"])), fps=info["fps"])
    same = "settb=AVTB,setpts=N,setsar=1,format=yuv420p10le"
    tool = tonemapper_for(info) if tonemap and info["hdr"] else None
    dev, ref_tm = tonemapper_args(tool["name"], info) if tool else ([], None)
    norm = same if ref_tm else f"{tonemap_filter(info) + ',' if info['hdr'] else ''}{same}"
    ref = ",".join([*prepare(info, crop, ref_tm), f"scale={w}:{h}:flags=bicubic", norm])  # as the encode was, so only the compression differs
    pre, off = find_seek(src, info, start)
    r = run(["ffmpeg", "-hide_banner", "-nostdin", *dev, "-i", str(clip),
             # no sound: a filter's clock starts at an MPEG file's first stream, often the sound, but the clip's encode
             # counted from the picture, so the two were compared some frames apart
             "-an", "-sn", "-dn", *source_in(info), *ss_args(pre), "-t", str(off + secs + 1), "-i", str(src),
             "-lavfi", (f"[0:v]crop={out_size[0]}:{out_size[1]}:0:0,scale={w}:{h}:flags=bicubic,{norm}[d];"
                        f"[1:{info['video_index']}]{f'trim=start={off},' if off else ''}{ref}[r];"
                        f"[d][r]{_libvmaf(model)}"), "-f", "null", "-"], timeout=900)
    return _vmaf_score(r)


def score(src, info, settings, cache: Path, keep_going=lambda: True, on_step=lambda n: None, can_pass=None, first=()):
    """VMAF of these video settings on tune_clips clips spread through the file:
    {vmaf (average), worst, low (average of the lowest fifth), hardest (clips, lowest first), bytes, secs}. Cached per settings, so the quality search and the score shown
    for the user's own settings share work.
    can_pass(result): stop once it's False even if every clip left scored 100; the result then covers only the clips
    scored, which stay cached. first: the clips to score first, the likeliest to settle that."""
    d = cache / settings_key(settings, info)
    clips = score_clips(info)
    n, one = len(clips), clips[0][1]
    out = d / f"vmaf{SCORES}_{n}.json"
    size = out_size(settings, info)
    with lock_for(out):
        if clip_intact(out):
            return json.loads(out.read_text())
        d.mkdir(parents=True, exist_ok=True)
        scores, sizes = [], []
        order = [*first, *(i for i in range(n) if i not in first)]
        fifth = max(1, round(n / 5))  # one clip of 5, so the rule is about as strict on a long file's 16 as on 5
        def result(left=0):
            low = sorted([*scores, *[100] * left])[:fifth]
            return {"vmaf": round((sum(scores) + 100 * left) / (len(scores) + left), 2), "worst": round(min(scores), 2),
                    "low": round(sum(low) / fifth, 2), "hardest": [i for _, i in sorted(zip(scores, order))], "bytes": sizes, "secs": [one] * len(sizes)}
        for step, i in enumerate(order, 1):
            start, secs = clips[i]
            if not keep_going():
                raise Cancelled
            on_step(step)
            mkv, ref = d / f"vmaf_{start:.3f}.mkv", d / f"vmaf_ref_{start:.3f}.mkv"
            # kept per clip: a cancelled run carries on from it, so two pages cancelling each other both get done
            clip = d / f"vmaf{SCORES}_{start:.3f}.json"
            if not clip_intact(clip):
                try:
                    encode_clip(src, info, start, secs, settings, mkv, "VMAF encode")
                    nbytes = mkv.stat().st_size
                    if settings.get("grain"):
                        # at full size, so a smaller picture still costs points
                        whole = {**settings, **_GRAIN_REF, "max_height": None}
                        # shortcut: made again for every quality tried; keep it per search if measuring gets too slow
                        encode_clip(src, info, start, secs, whole, ref, "film grain reference")
                        vm = _grain_vmaf(ref, info, mkv, out_size(whole, info), tonemaps(settings, info))
                    else:
                        vm = vmaf(src, info, start, secs, mkv, size, crop_of(settings), tonemaps(settings, info))
                    clip.write_text(json.dumps([nbytes, vm]))
                finally:
                    mkv.unlink(missing_ok=True)
                    ref.unlink(missing_ok=True)
            nbytes, vm = json.loads(clip.read_text())
            sizes.append(nbytes)
            scores.append(vm)
            if can_pass and step < n and not can_pass(result(n - step)):
                return result()
        res = result()
        out.write_text(json.dumps(res))
    return res


AUDIO_SPOTS = 20


def _sampled_audio(src, info):
    """All audio tracks' bytes, worked out from 20 spots of 2 s, or None when a track doesn't show in them.
    A hard disk needs minutes to read all of a 13 GB film."""
    spots = ",".join(f"{info['start'] + info['duration'] * (i + 0.5) / AUDIO_SPOTS:.3f}%+2" for i in range(AUDIO_SPOTS))
    try:
        # not -select_streams a: with only the audio, ffprobe doesn't seek in an MKV but reads on through it
        r = run(["ffprobe", "-v", "error", "-read_intervals", spots, "-show_entries",
                 "packet=codec_type,stream_index,pts_time,size", "-of", "csv=p=0", str(src)], timeout=60)
    except subprocess.TimeoutExpired:
        return None
    last, tracks = {}, {}
    for kind, track, at, size, *_ in (line.split(",") for line in r.stdout.splitlines() if line.count(",") >= 3):
        if kind != "audio" or at == "N/A":
            continue
        t0, bytes0 = last.get(track, (float("inf"), 0))
        last[track] = float(at), int(size)
        # from one packet's time to the next: MKV rounds the packets' own durations, 1.6% off for AAC
        if 0 < float(at) - t0 < 1:  # more is the jump to the next spot
            b, s = tracks.get(track, (0, 0.0))
            tracks[track] = b + bytes0, s + float(at) - t0
    if r.returncode != 0 or len(tracks) != len(info["audio"]):
        return None
    return round(sum(b / s for b, s in tracks.values()) * info["duration"])


def measure_audio(src, info, cache: Path):
    """Set info["audio_bytes"] when a track has no bitrate tag (common in MKVs muxed by ffmpeg), so size
    estimates and Auto's skip rule count the audio. Sampled in a long file. A short one, or one where that doesn't
    work, is read whole, so only background work calls it; the result is cached per file."""
    if info["audio_bytes"] is not None or all(a["bitrate"] is not None for a in info["audio"]):
        return
    out = cache / "audio_bytes"
    if not clip_intact(out, int):
        cache.mkdir(parents=True, exist_ok=True)
        if info["duration"] > 600 and (n := _sampled_audio(src, info)):
            out.write_text(str(n))
    if not clip_intact(out, int):
        r = run(["ffmpeg", "-hide_banner", "-nostdin", "-i", str(src), "-map", "0:a", "-c", "copy", "-f", "null", "-"],
                timeout=1800)
        m = re.search(r"audio:\s*(\d+)\s*(?:KiB|kB)", r.stderr)
        if r.returncode != 0 or not m:
            raise RuntimeError(f"measuring audio failed: {shorten(r.stderr, 300)}")
        out.write_text(str(int(m[1]) * 1024))
    info["audio_bytes"] = int(out.read_text())


# What a measured setting must reach. both: average >= target and the lowest fifth of the clips averages at least
# target - FLOOR_GAP (default); average: the same with target - gap, or the average alone when gap is None;
# worst: every clip >= target.
RULES = ("both", "average", "worst")
MAX_GAP = 20  # the largest clip allowance the UI offers; No limit is gap None


def floor(target, rule="both", gap=None):
    """The lowest score that passes, for every clip with worst and for the lowest fifth's average with the others. None when
    only the average counts."""
    if rule == "average":
        return None if gap is None else target - gap
    return {"both": target - FLOOR_GAP, "worst": target}[rule]


def passes(r, target, rule="both", gap=None):
    f = floor(target, rule, gap)
    low = r["worst"] if rule == "worst" else r.get("low", r["worst"])  # scores of 5 clips cached before low have none
    return r["vmaf"] >= target and (f is None or low >= f)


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
            "anime": base.get("anime"), "crop": base.get("crop"), "tonemap": base.get("tonemap"),
            "grain": base.get("grain")}
    # the default keeps the cache names from before rules
    rule_tag = "" if rule == "both" else f"_{rule}{gap:g}" if rule == "average" and gap is not None else f"_{rule}"
    out = cache / f"tune{SCORES}_{tune_clips(info)}_{settings_key({**base, 'quality': None}, info)}_{target:g}{rule_tag}.json"
    if clip_intact(out):
        return json.loads(out.read_text())
    qs = list(range(e["qmin"], e["qmax"] + 1, max(1, (e["qmax"] - e["qmin"]) // 50)))  # best quality first
    if e["better"] == "higher":
        qs.reverse()
    tried = {}
    lo, hi, best, step = 0, len(qs) - 1, None, 0
    guess, jump, up, hardest = qs.index(first) if first in qs else None, 1, None, []
    while lo <= hi:  # passing is monotonic: worse quality never scores higher
        mid = (lo + hi) // 2 if guess is None else guess
        step += 1
        on_step(step)
        r = tried[str(qs[mid])] = score(src, info, {**base, "quality": qs[mid]}, cache, keep_going, first=hardest,
                                        can_pass=lambda r: passes(r, target, rule, gap))
        now = r.get("hardest", [])  # scores cached by an older version have none
        hardest = [*now, *(i for i in hardest if i not in now)]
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
    if audio is not None and stereo_source({"audio": a}, info):
        audio += STEREO_KBPS * 1000 / 8 * secs
    total = video + (audio or 0) if video is not None else None
    return {"video": video, "audio": audio, "total": total, "source": info["size"],
            "low": max(0, total - spread) if spread is not None else None,
            "high": total + spread if spread is not None else None}
