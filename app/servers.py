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

from .library import SERVER_NAMES, config, libraries, rel


def _call(name: str, path: str, body=None, at=None):
    """The server's answer from JSON, or None when it's empty. at: another (address, key) than the saved one."""
    url, key = at or config["servers"][name]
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
    if not config["servers"]:
        return
    folders = {rel(p.parent) for p in paths}

    def send():
        for name in config["servers"]:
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


PLAYERS = ("Jellyfin", "Plex")
_down: set[str] = set()  # servers that didn't answer the last time: logged once, not at every check


def watching() -> str | None:
    """The name of a server someone is watching on, or None. One that doesn't answer counts as nobody."""
    for name in [n for n in PLAYERS if n in config["servers"]]:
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


def why_failed(e: Exception) -> str:
    """What went wrong, for the page."""
    if isinstance(e, urllib.error.HTTPError):
        return "it refused the key" if e.code in (401, 403) else f"it answered {e}"
    if isinstance(e, ValueError):  # a web page, or another program's answer
        return "something answers there, but it isn't this server. Check the address and port"
    e = getattr(e, "reason", e)  # out of urllib's wrapping
    return f"no answer: {getattr(e, 'strerror', None) or e}"  # "Connection refused", without its number


def check(name: str, at=None) -> str | None:
    """Why the server can't be used, or None. at: as in _call."""
    try:
        path, kind = {"Jellyfin": ("/Library/VirtualFolders", list), "Plex": ("/library/sections", dict)}.get(
            name, ("/api/v3/system/status", dict))
        if not isinstance(_call(name, path, at=at), kind):
            raise ValueError  # noqa: TRY004 - told apart in why_failed
    except Exception as e:  # noqa: BLE001 - shown in Settings
        return why_failed(e)
    return None


def _status(name: str) -> dict:
    if name not in config["servers"]:
        return {"name": name, "url": "", "ok": False, "error": None}
    error = check(name)
    if not error and name in PLAYERS:
        try:
            if not any(_theirs(lib, root) for _, root in _roots(name) for lib in libraries()):
                error = "connected, but none of its library folders has the name of one of yours, so it can't be told about changes"
        except Exception as e:  # noqa: BLE001 - as in check
            error = why_failed(e)
    return {"name": name, "url": config["servers"][name][0], "ok": not error, "error": error}  # never the key


def statuses() -> list[dict]:
    """Every server, asked now whether it answers when it's set up."""
    with ThreadPoolExecutor(4) as pool:
        return list(pool.map(_status, SERVER_NAMES))
