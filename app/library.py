"""What the other files share: settings from the environment, the media libraries' paths, and encode settings and goals."""
import json
import os
import re
import threading
from pathlib import Path
from typing import Literal, get_args

from fastapi import HTTPException

from . import detect
from . import ffmpeg as ff

MEDIA_ROOT = Path(os.environ.get("MEDIA_ROOT", "/media")).resolve()
# MEDIA_ROOT's path outside the container, which symlinks made there lead to
HOST_ROOT = Path(os.environ.get("MOUNTS_DIR") or MEDIA_ROOT)
# Folders of MEDIA_ROOT offered as libraries; empty = all top-level ones. Settings adds and removes some (config below).
# Nothing outside these is reachable, but Settings can look for more of them anywhere under MEDIA_ROOT.
LIBRARIES = [x.strip() for x in os.environ.get("LIBRARIES", "").split(",") if x.strip()]
ENCODED_SUFFIX = "-encoded"
ORIGINAL_SUFFIX = "-original"  # a kept original whose encode took its name
CACHE_ROOT = Path(os.environ.get("CACHE_ROOT", "/cache")).resolve()
JOBS_FILE = CACHE_ROOT / "jobs.json"  # a file, so the weekly cache-folder cleanup never touches it
HISTORY_FILE = CACHE_ROOT / "history.json"  # what finished encodes saved, by day and library: never reset
TOTALS_FILE = CACHE_ROOT / "totals.json"  # all-time sizes of finished encodes: dismissing a job keeps them
QUEUE_FILE = CACHE_ROOT / "queue.json"  # paused or not, so a pause survives a restart
SCANS_FILE = CACHE_ROOT / "scans.json"  # the savings finder's scan list and per-file probe cache
SETTINGS_FILE = CACHE_ROOT / "settings.json"  # what was changed of config below; holds keys, so only its owner can read it
PREFS_FILE = CACHE_ROOT / "prefs.json"  # the page's settings, so they survive rebuilds and follow you across devices
WATCHES_FILE = CACHE_ROOT / "watches.json"  # watched folders, their queue settings and the files already seen
TRASH_FILE = CACHE_ROOT / "trash.json"  # originals moved to a trash folder, and when each is purged
DRIVES_FILE = CACHE_ROOT / "drives.json"  # folders a drive has been mounted on
TRASH_DIR = ".codec-converter-trash"


def save_json(path: Path, data, private=False):
    """Write one of the files above. In one step, so a crash midway never leaves a damaged one. Raises OSError when the
    disk is full. Hold a lock: two threads must not share the tmp file. private: only its owner can read it."""
    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    if private:
        tmp.unlink(missing_ok=True)
        tmp.touch(mode=0o600)
    tmp.write_text(json.dumps(data))
    tmp.replace(path)


def load_json(path: Path, lost: str = "starting without it"):
    """What save_json wrote, or None when there is none yet. A damaged file is kept as .corrupt, to look into, and counts
    as none; lost: what that means, for the log."""
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except ValueError:
        kept = path.with_suffix(".corrupt")
        path.replace(kept)
        print(f"{path} is corrupt, kept as {kept.name}; {lost}", flush=True)
        return None


# Jobs that run at once until it's changed in Settings. AMD RX 7000 cards have two encode engines: 2 there gives
# ~1.8x the throughput; a third gains nothing, and CPU encoders gain nothing from more than 1
PARALLEL_JOBS = int(os.environ.get("PARALLEL_JOBS") or 1)
MAX_PARALLEL = 4
SERVER_NAMES = ("Jellyfin", "Plex", "Sonarr", "Radarr")
# Settings that .env starts and the Settings window changes, while the app runs: read them where they're used. config.py
# loads and saves them.
config: dict = {
    # hours the queue may start jobs, like "1-8" (01:00-07:59) or "22-6" (past midnight); empty: any time
    "encode_hours": os.environ.get("ENCODE_HOURS", "").strip(),
    "timezone": "",  # the clock those hours go by, like "Europe/London"; empty: the server's own, which TZ sets
    # deleted originals wait this long in a hidden folder on their own drive, when a job asks for it
    "trash_days": float(os.environ.get("TRASH_DAYS") or 7),
    "watch_minutes": float(os.environ.get("WATCH_MINUTES") or 30),  # between checks of the watched folders
    # where to send "queue finished" and "encode failed": an ntfy topic, Discord webhook or Gotify URL; empty: off
    "notify_url": os.environ.get("NOTIFY_URL", "").strip(),
    "libraries": {},  # what Settings changed about LIBRARIES: {folder: True when added, False when removed}
    # told when an encode replaces a file: {name: [address, key]}, for those with an address
    "servers": {n: [url, os.environ.get(f"{n.upper()}_KEY", "").strip()] for n in SERVER_NAMES
                if (url := os.environ.get(f"{n.upper()}_URL", "").strip())}}
# The opt-in local animation detector's packages and model, set up from Settings; never pruned
ANIME_MODEL_DIR = CACHE_ROOT / "anime-model"
APP_USER = os.environ.get("APP_USER", "")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
# "off": no sign-in page, so anyone who can reach the port can use the app. Anything else keeps it, typos included
LOGIN = os.environ.get("LOGIN", "").strip().lower() != "off"
# For scripts, phone shortcuts, Sonarr and Radarr: sent as a Bearer token, an X-Api-Key header or a Basic password
API_TOKEN = os.environ.get("API_TOKEN", "").strip()
# Files dropped on the page to convert and download, each in its own folder; jobs and the page call them @quick/...
QUICK = "@quick/"
QUICK_DIR = CACHE_ROOT / "quick"
QUICK_HOURS = 24

available: list[str] = []
detector = detect.Detector(ANIME_MODEL_DIR)


def library_names() -> list[str]:
    """Every library, also one whose folder isn't there now."""
    names = LIBRARIES or sorted(c.name for c in MEDIA_ROOT.iterdir() if c.is_dir() and not c.name.startswith("."))
    changed = config["libraries"]
    return [*(n for n in names if changed.get(n, True)), *(n for n, on in changed.items() if on and n not in names)]


def libraries() -> list[str]:
    return [n for n in library_names() if (d := MEDIA_ROOT / n).is_dir() and MEDIA_ROOT in d.resolve().parents]


def any_folder(path: str) -> Path:
    """A folder under MEDIA_ROOT, or that itself, in a library or not: to choose a new library from."""
    p = (MEDIA_ROOT / path.strip("/")).resolve()
    if not p.is_relative_to(MEDIA_ROOT) or any(x.startswith(".") for x in p.relative_to(MEDIA_ROOT).parts):
        raise HTTPException(403, "only folders inside the mounted one can be used, and no hidden ones")
    if not p.is_dir():
        raise HTTPException(404, "that folder is gone. Is its drive mounted?")
    if not os.access(p, os.R_OK | os.X_OK):
        raise HTTPException(403, "the app isn't allowed to open this folder")
    return p


def _in_library(p: Path) -> bool:
    return p.is_relative_to(MEDIA_ROOT) and any(p.is_relative_to((MEDIA_ROOT / n).resolve()) for n in libraries())


def safe_path(rel: str) -> Path:
    """Resolve a browser-supplied path; it must stay inside one library (blocks .., symlink escapes
    and the other drives that share the mount), or be a quick convert's own file."""
    if rel.startswith(QUICK):
        p = media(rel).resolve()
        if not p.is_relative_to(QUICK_DIR) or len(p.relative_to(QUICK_DIR).parts) != 2:
            raise HTTPException(403, "path outside the media libraries")
        if not p.is_file():
            raise HTTPException(404, "that upload is gone: they are kept for a day")
        return p
    p = (MEDIA_ROOT / rel.lstrip("/")).resolve()
    if not _in_library(p):
        raise HTTPException(403, "path outside the media libraries")
    if not p.exists():
        raise HTTPException(404, "not found")
    return p


def rel(p: Path) -> str:
    if p.is_relative_to(QUICK_DIR):
        return f"{QUICK}{p.relative_to(QUICK_DIR)}"
    return str(p.relative_to(MEDIA_ROOT))


def media(path: str) -> Path:
    """The file a job's or the page's path stands for: rel's reverse."""
    return QUICK_DIR / path.removeprefix(QUICK) if path.startswith(QUICK) else MEDIA_ROOT / path


# ---------- drives that aren't mounted ----------
# The folder a drive is mounted on is still there without it, as an empty one on the drive below: what's written there is
# hidden once the drive is back. So folders are remembered from when a drive was on them.

drives: set[str] = set()
_drives_lock = threading.Lock()


def load_drives():
    drives.update(load_json(DRIVES_FILE, "drives are noticed again once they're mounted") or [])


def note_drives(paths=None):
    """Remember the mounted drives that these paths, or else the libraries, are on."""
    paths = [(MEDIA_ROOT / n).resolve() for n in libraries()] if paths is None else paths
    folders = {d for p in paths for d in (p, *p.parents) if d != MEDIA_ROOT and d.is_relative_to(MEDIA_ROOT)}
    with _drives_lock:
        if new := {rel(d) for d in folders if os.path.ismount(d)} - drives:
            drives.update(new)
            try:
                save_json(DRIVES_FILE, sorted(drives))
            except OSError as e:  # disk full etc.: they're still known until a restart
                print(f"saving the list of drives failed: {e}", flush=True)


def drives_away() -> list[str]:
    """The remembered folders whose drive isn't mounted now. One with files in it is a plain folder by now."""
    def away(d: Path):
        try:
            return not os.path.ismount(d) and not any(d.iterdir())
        except OSError:  # the folder is gone too, or the drive died
            return True
    return [d for d in sorted(drives) if away(MEDIA_ROOT / d)]


def drive_away(*paths: str, away: list[str] | None = None) -> str | None:
    """The first drive that one of these paths, as jobs have them, needs and that isn't mounted, or None."""
    return next((d for d in (drives_away() if away is None else away) if any(f"{p}/".startswith(f"{d}/") for p in paths)), None)


def encoded_path(src: Path, ext: str = ".mkv", trim=None) -> Path:
    """Output sits next to the original: Movie (2009).mkv -> Movie (2009)-encoded.mkv. A trim's name says which part."""
    part = "" if not trim else "-" + "-".join("end" if t is None else f"{t:g}s" for t in (trim[0] or 0, trim[1]))
    return src.with_name(src.stem + part + ENCODED_SUFFIX + ext)


probe_cache: dict[str, dict] = {}


def load(rel_path: str):
    src = safe_path(rel_path)
    if not src.is_file():
        raise HTTPException(400, "not a file")
    key = ff.file_key(src)
    if key not in probe_cache:
        probe_cache[key] = ff.probe(src)
    cache = CACHE_ROOT / key
    if cache.exists():
        os.utime(cache)  # mark as recently used so pruning evicts other files first
    if rel_path.startswith(QUICK):
        os.utime(src.parent)
    return src, probe_cache[key], cache


Container = Literal["mkv", "mp4"]
Rule = Literal["both", "average", "worst"]  # ff.RULES: what must reach the VMAF target


def clip_gap(rule, gap):
    """The clip allowance that applies: only the average rule has one, and there None means no limit."""
    if rule != "average" or gap is None:
        return None
    if not 0 <= gap <= ff.MAX_GAP:  # also rejects NaN
        raise HTTPException(400, f"clip allowance must be between 0 and {ff.MAX_GAP}, got {gap:g}")
    return gap


def vmaf_target(target):
    try:
        return ff.VMAF_TARGET if target is None else ff.check_target(target)
    except ValueError as e:
        raise HTTPException(400, str(e))


def check_measurable(encoder):
    if encoder == "copy":
        raise HTTPException(400, "the video isn't re-encoded, so there is no quality to measure")


def parse_langs(langs: str) -> list[str]:
    """ "eng, jpn" -> ["eng", "jpn"]; empty keeps every track."""
    out = [x.lower() for x in re.split(r"[\s,]+", langs or "") if x]
    if bad := [x for x in out if not re.fullmatch(r"[a-z]{2,3}", x)]:
        raise HTTPException(400, f"not a language code: {bad[0]!r} (use codes like eng, jpn)")
    return out


def settings_from(encoder: str, quality: int | None, preset: str | None, audio: str = "copy", kbps: int = 128,
                  max_height: int | None = None, anime: bool = False, langs: str = "", crop: bool = False,
                  tonemap: bool = False, container: Container = "mkv", add_stereo: bool = False, grain: int = 0):
    if encoder not in available:
        raise HTTPException(400, f"encoder {encoder!r} not available")
    e = ff.ENCODERS[encoder]
    if audio not in ("copy", *ff.AUDIO_CODECS):
        raise HTTPException(400, "bad audio mode")
    if grain and not (e["grain"] and 0 < grain <= 50):
        raise HTTPException(400, f"{encoder} can't recreate film grain at {grain}")
    if max_height not in (None, *ff.MAX_HEIGHTS):
        raise HTTPException(400, "bad max_height")
    return {"encoder": encoder, "quality": e["qdef"] if quality is None else quality,
            "preset": preset or e["pdef"], "max_height": max_height,
            "audio": {"mode": audio, "kbps": kbps, "langs": parse_langs(langs),
                      **({"add_stereo": True} if add_stereo else {})},
            "anime": anime, "crop": crop, **({"tonemap": True} if tonemap else {}),  # only when set: old cache keys stay
            **({"grain": grain} if grain else {}),
            **({"container": "mp4"} if container == "mp4" else {})}


def detect_anime(src, info, cache) -> bool:
    """The local model's call when it's turned on. False when it's off, unsure or fails, as before it existed."""
    if not detector.ready():
        return False
    try:
        score = detector.score(src, info, cache)
    except Exception as e:  # noqa: BLE001 - only a hint: never fail a preview or a job over it
        print(f"animation detection failed for {src}: {e}", flush=True)
        return False
    return score is not None and score > 0.5


def with_crop(settings, src, info, cache):
    """settings with crop on resolved to this file's box ([w, h, x, y]), or None when off or there are no bars."""
    return {**settings, "crop": ff.detect_crop(src, info, cache) if settings.get("crop") else None}


def not_utf8(name: str) -> bool:
    """A name saved in another encoding, like Latin-1 "M\xe1s.mkv" from an old Windows copy: Python keeps the stray
    byte as a surrogate, which can't be hashed, put in JSON or sent to the page."""
    try:
        name.encode()
    except UnicodeEncodeError:
        return True
    return False


def walk(d: Path):
    """Every file and link under d as an os.DirEntry, which knows what it is without asking the drive again. Linked
    folders are given, not entered; hidden and unreadable folders are left out."""
    dirs: list[Path | str] = [d]
    while dirs:
        try:
            with os.scandir(dirs.pop()) as it:
                entries = [(e, e.is_dir(follow_symlinks=False)) for e in it]
        except OSError:
            continue
        for e, is_dir in entries:
            if not is_dir:
                yield e
            elif not e.name.startswith("."):
                dirs.append(e.path)


_DVD_PART = re.compile(r"(VIDEO_TS|VTS_\d\d_\d)\.VOB", re.IGNORECASE)


def is_video(name: str) -> bool:
    """A file to list and encode. Not the numbered parts of a DVD folder: its menus and index only work with all of them."""
    return Path(name).suffix.lower() in ff.VIDEO_EXTS and not _DVD_PART.fullmatch(name)


def videos_under(p: Path, bad: list[str] | None = None, encoded=False):
    """Videos to encode under p; our own -encoded outputs and the -original files they replaced are never
    encoded again, so they're only listed on request. Names that aren't UTF-8 are left out, and added to bad for the page to show."""
    files = [p] if p.is_file() else sorted(
        f for e in walk(p) if not e.name.startswith(".")
        and (e.is_symlink() or e.name.lower().endswith(tuple(ff.VIDEO_EXTS))) and (f := Path(e.path)).is_file())
    found = []
    for f in files:
        if f.is_symlink():  # the real file is the one to encode and delete; links to it move to the encode after
            f = f.resolve()
            if not _in_library(f):
                continue
        if is_video(f.name) and (encoded or not f.stem.endswith((ENCODED_SUFFIX, ORIGINAL_SUFFIX))):
            if not_utf8(str(f)):
                if bad is not None:
                    bad.append(os.fsencode(f).decode(errors="replace"))
                continue
            found.append(f)
    return list(dict.fromkeys(found))  # a link and its file in the same folder: one job


# ---------- goals ----------
# A goal is what the file is for; the settings follow from it and the file. The Encoding panel offers them for library
# files, and quick convert for files dropped on the page.

Goal = Literal["play", "small", "size", "mp4"]
PLAY_ORDER = ["h264_nvenc", "h264_qsv", "h264_videotoolbox", "h264_vaapi", "libx264"]
# HEVC before AV1: these files are for other people's devices, and phones from before 2023 can't play AV1
_SMALL_ORDER = ["hevc_nvenc", "hevc_qsv", "hevc_vaapi", "hevc_videotoolbox", "libx265", "av1_nvenc", "av1_qsv", "libsvtav1"]


def goal_settings(goal: Goal, info, size_mb: float | None = None) -> dict:
    """The JobRequest fields that reach a goal for this file. ValueError says why it can't be reached."""
    video, side = info["video_codec"], min(info["width"], info["height"])
    channels = max((a["channels"] or 2 for a in info["audio"]), default=2)
    audio = ({"audio": "copy"} if all(a["codec"] in ("aac", "mp3") for a in info["audio"])
             else {"audio": "aac", "kbps": ff.track_kbps(channels)})
    base = {"container": "mp4", **audio, **({"deinterlace": True} if info["interlaced"] else {})}
    if goal == "mp4":
        if video not in ff.MP4_VIDEO:
            raise ValueError(f"MP4 can't hold {video} video unchanged. Plays anywhere converts it")
        return {"container": "mp4", "audio": "copy", "encoder": "copy"}
    if goal == "small":
        if not (name := next((n for n in _SMALL_ORDER if n in available), None)):
            raise ValueError("no HEVC or AV1 encoder works on this machine")
        return {**base, "encoder": name, "auto_target": ff.VMAF_TARGET}
    if goal == "size":
        if not size_mb:
            raise ValueError("say how many MB the file may take")
        out = {**base, "encoder": "libx264", "fit_mb": size_mb}
    elif video == "h264" and info["pix_fmt"] in ("yuv420p", "yuvj420p") and side <= 1080 and not info["interlaced"]:
        return {**base, "encoder": "copy"}  # already plays anywhere: only the container and audio may not
    else:
        if not (name := next((n for n in PLAY_ORDER if n in available), None)):
            raise ValueError("no H.264 encoder works on this machine")
        out = {**base, "encoder": name, **({"max_height": 1080} if side > 1080 else {})}
    if info["hdr"]:  # H.264 is 8-bit, which can't show HDR
        if not ff.tonemapper_for(info):
            raise ValueError("this video is HDR, and this machine can't tonemap it to SDR")
        out["tonemap"] = True
    return out


def goals(info) -> dict:
    out = {}
    for g in get_args(Goal):
        try:
            s = goal_settings(g, info, 10)
            out[g] = {**s, "hdr": ff.hdr_report(s, info)}
        except ValueError as e:
            out[g] = {"error": str(e)}
    return out
