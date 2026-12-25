"""Jellyfin, Plex, Sonarr and Radarr: told when an encode replaces a file, and asked whether someone is watching.

They mount the libraries under other paths than ours, so folders are matched by name: their library folder /data/Movies
is our Movies. A wrong match only makes a server look at a folder it already knows."""
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import APIRouter

from .library import SERVERS, libraries, rel

router = APIRouter()


def _call(name: str, path: str, body=None):
    """The server's answer from JSON, or None when it's empty."""
    url, key = SERVERS[name]
    auth = {"Jellyfin": {"Authorization": f'MediaBrowser Token="{key}"'}, "Plex": {"X-Plex-Token": key}}
    req = urllib.request.Request(url.rstrip("/") + path, data=None if body is None else json.dumps(body).encode(), headers={
        "Accept": "application/json", "Content-Type": "application/json", **auth.get(name, {"X-Api-Key": key})})
    with urllib.request.urlopen(req, timeout=10) as r:
        text = r.read()
    return json.loads(text) if text.strip() else None


def _roots(name: str) -> list[tuple[str, str]]:
    """(section, folder) of each library folder Jellyfin or Plex has."""
    if name == "Jellyfin":
        return [("", p) for lib in _call(name, "/Library/VirtualFolders") or [] for p in lib.get("Locations", [])]
    sections = (_call(name, "/library/sections") or {}).get("MediaContainer", {}).get("Directory", [])
    return [(s["key"], loc["path"]) for s in sections for loc in s.get("Location", [])]


def _theirs(ours: str, root: str) -> str | None:
    """Our folder "Movies/Film" as a server sees it under its library folder "/data/Movies": "/data/Movies/Film".
    None when no folder of ours has the root's name."""
    sep = "\\" if "\\" in root else "/"
    root = root.rstrip(sep)
    parts = ours.split("/")
    at = next((i for i, p in enumerate(parts) if p.casefold() == root.split(sep)[-1].casefold()), None)
    return None if at is None else sep.join([root, *parts[at + 1:]])


def _tell(name: str, folders: set[str]):
    if name in ("Sonarr", "Radarr"):
        kind, command, field = (("series", "RescanSeries", "seriesId") if name == "Sonarr"
                                else ("movie", "RescanMovie", "movieId"))
        names = {part.casefold() for f in folders for part in f.split("/")}
        for item in _call(name, f"/api/v3/{kind}") or []:
            if item["path"].replace("\\", "/").rstrip("/").split("/")[-1].casefold() in names:
                _call(name, "/api/v3/command", {"name": command, field: item["id"]})
        return
    found = sorted({(section, theirs) for section, root in _roots(name) for f in folders if (theirs := _theirs(f, root))})
    if name == "Jellyfin" and found:
        _call(name, "/Library/Media/Updated", {"Updates": [{"Path": p, "UpdateType": "Modified"} for _, p in found]})
    elif name == "Plex":
        for section, p in found:
            _call(name, f"/library/sections/{section}/refresh?{urllib.parse.urlencode({'path': p})}")


def changed(paths: list[Path]):
    """Tell every server to look at these files' folders again. In the background, and only logged when it fails: a
    server that's down never holds up the queue, and finds the change in its own next scan."""
    if not SERVERS:
        return
    folders = {rel(p.parent) for p in paths}

    def send():
        for name in SERVERS:
            try:
                _tell(name, folders)
            except Exception as e:  # noqa: BLE001 - see above
                print(f"telling {name} about a change failed: {e}", flush=True)
    threading.Thread(target=send, daemon=True).start()


def _playing(name: str) -> bool:
    """Whether anything is playing on it. Paused doesn't count: a film left paused would stop the queue for good."""
    if name == "Jellyfin":
        return any(s.get("NowPlayingItem") and not s.get("PlayState", {}).get("IsPaused") for s in _call(name, "/Sessions") or [])
    sessions = (_call(name, "/status/sessions") or {}).get("MediaContainer", {}).get("Metadata", [])
    return any(s.get("Player", {}).get("state") != "paused" for s in sessions)


PLAYERS = [n for n in SERVERS if n in ("Jellyfin", "Plex")]
_down: set[str] = set()  # servers that didn't answer the last time: logged once, not at every check


def watching() -> str | None:
    """The name of a server someone is watching on, or None. One that doesn't answer counts as nobody."""
    for name in PLAYERS:
        try:
            playing = _playing(name)
        except Exception as e:  # noqa: BLE001 - whatever is wrong with it, the queue must go on
            if name not in _down:
                print(f"asking {name} who is watching failed: {e}", flush=True)
            _down.add(name)
            continue
        _down.discard(name)
        if playing:
            return name
    return None


def _status(name: str) -> dict:
    try:
        if name in PLAYERS:
            matched = any(_theirs(lib, root) for _, root in _roots(name) for lib in libraries())
            return {"name": name, "ok": matched, "error": None if matched else
                    "connected, but none of its library folders has the name of one of yours, so it can't be told about changes"}
        _call(name, "/api/v3/system/status")
    except Exception as e:  # noqa: BLE001 - shown in Settings
        # "Connection refused", without urllib's wrapping; an HTTP error's reason would lose its number
        why = e if isinstance(e, urllib.error.HTTPError) else getattr(e, "reason", e)
        return {"name": name, "ok": False, "error": str(why)}
    return {"name": name, "ok": True, "error": None}


@router.get("/api/servers")
def list_servers():
    """Each server set up in .env, asked now whether it answers."""
    with ThreadPoolExecutor(4) as pool:
        return list(pool.map(_status, SERVERS))
