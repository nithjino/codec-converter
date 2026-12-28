"""HDR: what an encode keeps of it, what it drops and why, and turning it into SDR."""
import subprocess
import time

from . import options
from .encoders import ENCODERS, VAAPI_DEVICE, ToolBroken, run
from .probing import HLG, PQ
from .sizes import scaled_size

# Encodes keep HDR unless a job asks for tonemapping. The tonemapper is the first that works here, GPU first:
# VAAPI's own (Intel; AMD's driver has none), libplacebo over Vulkan (any GPU with a Vulkan driver), then the CPU.
# The same one makes the encode, the "before" still beside it and VMAF's reference, so all three show the same SDR.


def label(info):
    """[filter] that puts the file's colour label on its frames, or []. VP9, and some HEVC, has it only in the container and
    its frames come out without: ffmpeg would then convert their colours as if they were something else, and drop the
    label. Not for Dolby Vision without a picture underneath, whose frames aren't what info says until converted."""
    if info.get("dv_only"):
        return []
    c = {k: x for k, x in info["color"].items() if x not in (None, "unknown", "reserved")}
    if info["hdr"]:
        c = {"color_primaries": "bt2020", "color_space": "bt2020nc", **c}
    names = {"color_primaries": "color_primaries", "color_transfer": "color_trc", "color_space": "colorspace"}
    return ["setparams=" + ":".join(f"{o}={c[k]}" for k, o in names.items() if k in c)] if c else []


def tonemap_filter(info):
    """HDR -> SDR BT.709 filter chain. Used for the preview stills (so PNGs aren't washed out) and for VMAF,
    whose model is trained on SDR video and misjudges raw PQ/HLG pixels."""
    c = info["color"]
    return (f"zscale=tin={c['color_transfer']}:min={c.get('color_space') or 'bt2020nc'}"
            f":pin={c.get('color_primaries') or 'bt2020'}:t=linear:npl=100,format=gbrpf32le,"
            "zscale=p=bt709,tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv")


SDR_TAGS = ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]
# Tonemapped frames keep the HDR10 side data they came with, and encoders and the muxer would write it into the SDR
# file (seen with libplacebo, zscale, hevc_vaapi and libx265): a TV could switch to HDR mode for an SDR picture.
_STRIP_HDR = "sidedata=mode=delete:type=MASTERING_DISPLAY_METADATA,sidedata=mode=delete:type=CONTENT_LIGHT_LEVEL"
TONEMAPPERS = {"vaapi": "GPU (VAAPI)", "libplacebo": "GPU (Vulkan)", "cpu": "CPU"}


def tonemapper_args(name, info, vaapi_device=False):
    """(global args, filter chain) of one tonemapper: CPU frames in, 10-bit BT.709 CPU frames out.
    vaapi_device: the command already has a VAAPI filter device (a VAAPI encode)."""
    named = "".join(f"{x}," for x in label(info))
    if name == "vaapi":
        dev = [] if vaapi_device else ["-init_hw_device", f"vaapi=tm:{VAAPI_DEVICE}", "-filter_hw_device", "tm"]
        return dev, (named + "format=p010,hwupload,tonemap_vaapi=format=p010:t=bt709:m=bt709:p=bt709,hwdownload,format=p010,"
                     + _STRIP_HDR)
    if name == "libplacebo":  # makes its own Vulkan device; takes and gives CPU frames
        return [], (named + "libplacebo=tonemapping=bt.2390:colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv"
                    ":format=yuv420p10le," + _STRIP_HDR)
    return [], f"{tonemap_filter(info)},format=yuv420p10le,{_STRIP_HDR}"


def tonemapper_for(info):
    """The tonemapper this file gets, {"name", "label", "fps4k"}, or None when none here can read it. Intel's VAAPI one
    takes only HDR10 with mastering data, and only libplacebo reads Dolby Vision."""
    first = options.TONEMAP or {}
    return next((t for t in (first, first.get("also")) if t and (
        t["name"] == "libplacebo" or not info.get("dv_only") and (
            t["name"] == "cpu" or info["color"].get("color_transfer") == PQ and bool(info.get("mastered"))))), None)


def dv_to_hdr10(info):
    """[filter] that turns Dolby Vision without a picture underneath into HDR10, which goes before all others on the
    source. Checked against the same video in profile 8.1: 55 dB PSNR. [] for other files, or when it can't run here."""
    if not info.get("dv_only") or not tonemapper_for(info):
        return []
    return ["libplacebo=colorspace=bt2020nc:color_primaries=bt2020:color_trc=smpte2084:range=tv:format=yuv420p10le," + _STRIP_HDR]


def tonemaps(settings, info):
    """Whether this encode turns HDR into SDR: asked for, and the file is HDR."""
    return bool(settings.get("tonemap") and info["hdr"])


def keeps_dv(settings, info):
    """Whether this encode carries the Dolby Vision data over. Only with an HDR10 or HLG picture underneath: ffmpeg writes
    profile 7's data still pointing at the enhancement layer it left out. Only at full size: the data says where the
    black bars are, in pixels."""
    under = {1: PQ, 4: HLG}.get(info.get("dv_compat"))
    return bool(ENCODERS[settings["encoder"]]["dv"] and info.get("dv_profile") in (8, 10) and not info.get("dv_apart")
                and under and info["color"].get("color_transfer") == under and not tonemaps(settings, info)
                and not settings.get("crop") and not scaled_size(info, settings.get("max_height")))


def hdr_losses(settings, info):
    """The scene-by-scene HDR data (Dolby Vision, HDR10+, HDR Vivid) this encode drops. Not for a tonemapped encode,
    which was asked to give up all of its HDR."""
    if settings.get("encoder") == "copy":
        return ["Dolby Vision"] if info.get("dv_apart") else []
    return [] if tonemaps(settings, info) else [
        d for d in info.get("dynamic_hdr", []) if d != "Dolby Vision" or not keeps_dv(settings, info)]


def hdr_blocked(settings, info):
    """Why this file's HDR can't be encoded with these settings, or None. Refused before any work: each of these would
    otherwise come out with wrong colours."""
    if settings["encoder"] == "copy" or not info["hdr"]:
        return None
    if info.get("dv_only") and not tonemapper_for(info):
        return (f"Dolby Vision profile {info['dv_profile']} has no picture that plays without Dolby Vision, and converting it "
                "needs a GPU with Vulkan, which this machine doesn't have. An encode, HDR or SDR, would show green and "
                "purple colours, so it's refused. Keep the video as it is works")
    if tonemaps(settings, info):
        return None if tonemapper_for(info) else "this machine can't tonemap this video's HDR to SDR"
    if not ENCODERS[settings["encoder"]]["ten_bit"]:
        return (f"{settings['encoder']} is 8-bit and can't hold HDR: colours would be wrong. Choose HEVC or AV1"
                f"{', or tonemap to SDR' if tonemapper_for(info) else ''}")
    return None


def _why_no_dv(settings, info):
    """Why the encode can't carry this file's Dolby Vision over, and what plays instead."""
    profile, compat, e = info.get("dv_profile"), info.get("dv_compat"), ENCODERS[settings["encoder"]]
    if info.get("dv_only"):
        return (f"Dolby Vision profile {profile} has no picture that plays without Dolby Vision, so it's converted to HDR10. "
                "The colours stay right, but the scene-by-scene data is gone.")
    under = "SDR" if not info["hdr"] else "HLG" if info["color"].get("color_transfer") == HLG else "HDR10"
    rest = f"The encode is the {under} picture underneath."
    if info.get("dv_apart") or profile in (4, 7):
        return f"Dolby Vision is dropped: this kind keeps part of it in a second layer, which encodes can't carry. {rest}"
    if profile not in (8, 10) or compat not in (1, 4):
        return f"Dolby Vision is dropped: no encoder here can write this profile. {rest}"
    if not e["dv"]:
        can = [n for n in ENCODERS if ENCODERS[n]["dv"]]
        return f"Dolby Vision is dropped: {settings['encoder']} can't write it, only {' and '.join(can)} can. {rest}"
    return ("Dolby Vision is dropped: its data describes the whole picture at full size, so it can't be kept with a crop or a "
            f"lower resolution. {rest}")


def hdr_report(settings, info):
    """What becomes of this file's HDR, for the page and the queue: {"source", "output", "notes"}, or None for plain SDR.
    notes: whatever isn't kept or could look different, in words. For settings hdr_blocked refuses, output is None."""
    if not (formats := info.get("hdr_formats") or (["HDR"] if info["hdr"] else [])):
        return None
    source, lost = ", ".join(formats), hdr_losses(settings, info)
    def report(output, *notes):
        return {"source": source, "output": output, "notes": [n for n in notes if n]}
    if why := hdr_blocked(settings, info):
        return report(None, why)
    unsure = info.get("hdr_unsure") and (
        "This file looks like HDR but doesn't say which kind, so it's treated as SDR" + (
            " and isn't tonemapped" if settings.get("tonemap") else "") + ". It can look washed out, as the original does on a "
        "player that goes by the label.")
    if settings["encoder"] == "copy":
        if lost:
            return report(", ".join(formats[1:]), "Dolby Vision is dropped: this file keeps it in a second video track, which "
                          "a copy leaves out.")
        return report(source, unsure)
    scenes = [d for d in info.get("dynamic_hdr", []) if d != "Dolby Vision"]
    if tonemaps(settings, info):
        reads_dv = (tonemapper_for(info) or {}).get("name") == "libplacebo" and not info.get("dv_apart")
        return report("SDR",
                      info.get("dv_profile") and not reads_dv and
                      "The tonemapper here can't read Dolby Vision, so the SDR version is made from the picture underneath. "
                      "Some scenes can come out brighter or darker than Dolby Vision shows them.",
                      info.get("dv_profile") == 7 and reads_dv and
                      "The SDR version is made without Dolby Vision's second layer, so highlights can differ a little.",
                      scenes and f"Tonemapping doesn't follow the scene-by-scene {' and '.join(scenes)} data, so some scenes "
                      f"can come out brighter or darker than on an {' or '.join(scenes)} TV.")
    kept = [f for f in formats if not f.startswith("Dolby Vision") and f not in lost]
    if keeps_dv(settings, info):  # AV1 has its own number for the same thing
        kept.insert(0, f"Dolby Vision {10 if ENCODERS[settings['encoder']]['codec'] == 'AV1' else 8}.{info['dv_compat']}")
    rest = "HLG" if info["color"].get("color_transfer") == HLG else "HDR10"
    return report(", ".join(kept) or "HDR10", "Dolby Vision" in lost and _why_no_dv(settings, info),
                  (gone := [d for d in scenes if d in lost]) and
                  f"{' and '.join(gone)} is dropped: no encoder here can write it. TVs show the encode as "
                  f"{'Dolby Vision or ' if keeps_dv(settings, info) else ''}{rest}, without its scene-by-scene adjustments.",
                  ENCODERS[settings["encoder"]]["codec"] == "H.264" and info["hdr"] and
                  "Hardly any TV, phone or browser plays HDR in H.264: choose HEVC or AV1, or tonemap to SDR.",
                  unsure)


def tonemap_args(settings, info):
    """(global args, filter chain) that turn this file's HDR into SDR, or ([], None) when it's kept as it is."""
    if not tonemaps(settings, info):
        return [], None
    if not (t := tonemapper_for(info)):
        raise ValueError(hdr_blocked(settings, info))
    return tonemapper_args(t["name"], info, ENCODERS[settings["encoder"]]["kind"] == "vaapi")


_TEST_HDR = {"hdr": True, "color": {"color_transfer": "smpte2084", "color_space": "bt2020nc", "color_primaries": "bt2020"}}


def detect_tonemapper():
    """The first tonemapper that works here, with its speed on 4K frames, as options.TONEMAP describes it, or None."""
    vaapi = None
    frames = 96
    # one 4K HDR10 frame made once and repeated, so making the input costs nothing next to the tonemapping
    src = ("testsrc2=size=3840x2160:rate=24,format=yuv420p10le,setparams=color_primaries=bt2020:color_trc=smpte2084"
           f":colorspace=bt2020nc,trim=end_frame=1,loop=loop={frames - 1}:size=1")
    for name, label in TONEMAPPERS.items():
        dev, chain = tonemapper_args(name, _TEST_HDR)
        start = time.monotonic()
        try:
            r = run(["ffmpeg", "-hide_banner", "-v", "error", *dev, "-f", "lavfi", "-i", src, "-vf", chain,
                     "-f", "null", "-"], timeout=120)
        except (subprocess.TimeoutExpired, ToolBroken):
            continue
        if r.returncode == 0:  # startup included, so a slight underestimate
            found = {"name": name, "label": label, "fps4k": round(frames / (time.monotonic() - start), 1)}
            if name != "vaapi":
                return {**vaapi, "also": found} if vaapi else found
            vaapi = found  # it reads only plain HDR10, so there has to be one for the rest
    return vaapi
