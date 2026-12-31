"""The settings .env starts and the Settings window changes: libraries, encode hours, trash days, notifications, media servers.

The values are library.config, which the other files read when they need one. Only what was changed on the page is saved,
so the rest still follows .env. Keys and the notification address, which often holds one, are never sent to the page."""
import os
import time
import urllib.request
import zoneinfo
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from . import servers
from .library import (
    HOST_ROOT,
    MEDIA_ROOT,
    SETTINGS_FILE,
    any_folder,
    config,
    drive_away,
    libraries,
    library_names,
    load_json,
    not_utf8,
    note_drives,
    rel,
    save_json,
)
from .queue import in_window, jobs_cv
from .worker import notify_request

router = APIRouter()

_env = dict(config)
_env_tz = os.environ.get("TZ")
_saved: dict = {}  # the changed ones; under "servers", null is one that was disconnected


def _apply():
    config.update({**_env, **_saved})
    config["servers"] = {n: at for n, at in {**_env["servers"], **_saved.get("servers", {})}.items() if at}
    if tz := config["timezone"] or _env_tz:
        os.environ["TZ"] = tz
    else:
        os.environ.pop("TZ", None)
    time.tzset()


def _web(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return parts.scheme in ("http", "https") and bool(parts.hostname) and (parts.port or 1) > 0
    except ValueError:  # a port that isn't a number, half an IPv6 address
        return False


def load():
    """Check .env's values, so a mistake there stops the start with its name, then apply what was saved."""
    in_window(0, _env["encode_hours"])
    if _env["notify_url"] and not _web(_env["notify_url"]):
        raise RuntimeError("NOTIFY_URL must start with http:// or https://")
    for name, (url, key) in _env["servers"].items():
        if not _web(url) or not key:
            raise RuntimeError(f"{name.upper()}_URL must start with http:// or https://, and {name.upper()}_KEY must be set")
    _saved.update(load_json(SETTINGS_FILE, "using the settings from .env") or {})
    _apply()


def _change(new: dict):
    """Save, then apply, so a full disk leaves everything as it was."""
    with jobs_cv:
        after = {**_saved, **new}
        try:
            save_json(SETTINGS_FILE, after, private=True)
        except OSError as e:
            raise HTTPException(500, f"couldn't save: {e.strerror}") from e
        _saved.update(new)
        _apply()
        jobs_cv.notify_all()  # the encode hours may have opened


@router.get("/api/config")
def get_config():
    return {**{k: config[k] for k in ("encode_hours", "timezone", "trash_days", "watch_minutes")},
            "clock": time.strftime("%H:%M"), "notify": urlsplit(config["notify_url"]).hostname}


class Change(BaseModel):
    encode_hours: str | None = None
    timezone: str | None = None
    trash_days: float | None = Field(None, ge=1, le=365)
    watch_minutes: float | None = Field(None, ge=1, le=1440)
    notify_url: str | None = Field(None, max_length=1000)


@router.post("/api/config")
def set_config(req: Change):
    new = {k: v.strip() if isinstance(v, str) else v for k, v in req.model_dump(exclude_none=True).items()}
    try:
        in_window(0, new.get("encode_hours", ""))
        if tz := new.get("timezone"):
            zoneinfo.ZoneInfo(tz)
    except (ValueError, OSError, zoneinfo.ZoneInfoNotFoundError) as e:
        raise HTTPException(400, str(e)) from e
    if new.get("notify_url") and not _web(new["notify_url"]):
        raise HTTPException(400, "the address must start with http:// or https://")
    _change(new)
    return get_config()


@router.post("/api/config/notify-test")
def test_notification():
    if not config["notify_url"]:
        raise HTTPException(400, "no address is saved")
    try:
        urllib.request.urlopen(notify_request(config["notify_url"], "Test", "Notifications from Codec Converter work."), timeout=10).close()
    except Exception as e:
        raise HTTPException(502, servers.why_failed(e)) from e
    return {"ok": True}


@router.get("/api/libraries")
def list_libraries():
    there = libraries()
    return [{"name": n, "there": n in there, "mounted": n in there and not drive_away(n),
             "writable": os.access(MEDIA_ROOT / n, os.W_OK)} for n in library_names()]


@router.get("/api/folders")
def list_folders(path: str = ""):
    """The folders in one under MEDIA_ROOT, to choose a library from. Not linked ones, which are found at their own place."""
    d = any_folder(path)
    with os.scandir(d) as it:
        dirs = [e.name for e in it if e.is_dir(follow_symlinks=False) and not e.name.startswith(".") and not not_utf8(e.name)]
    return {"root": str(HOST_ROOT), "path": "" if d == MEDIA_ROOT else rel(d), "dirs": sorted(dirs, key=str.lower)}


class Library(BaseModel):
    path: str


@router.post("/api/libraries")
def add_library(req: Library):
    d = any_folder(req.path)
    if d == MEDIA_ROOT:
        raise HTTPException(400, "choose a folder inside this one")
    with jobs_cv:
        if (name := rel(d)) in library_names():
            raise HTTPException(409, f"{name} is already a library")
        _change({"libraries": {**config["libraries"], name: True}})
    note_drives([d])
    return list_libraries()


@router.delete("/api/libraries")
def remove_library(name: str):
    """Take a folder off the list. Its files stay, and jobs already in the queue still run."""
    with jobs_cv:
        if name not in library_names():
            raise HTTPException(404, "no such library")
        _change({"libraries": {**config["libraries"], name: False}})
    return list_libraries()


ServerName = Literal["Jellyfin", "Plex", "Sonarr", "Radarr"]


class Server(BaseModel):
    url: str = Field(max_length=1000)
    key: str = Field("", max_length=1000)  # empty: the saved one


@router.get("/api/servers")
def list_servers():
    return servers.statuses()


@router.post("/api/servers/{name}")
def connect_server(name: ServerName, req: Server):
    """Save a server's address and key, once it has answered with them."""
    url, key = req.url.strip().rstrip("/"), req.key.strip()
    if "://" not in url:
        url = f"http://{url}"
    if not _web(url):
        raise HTTPException(400, "that isn't a web address. It looks like http://192.168.1.5:8096")
    if not key:
        old, saved_key = config["servers"].get(name, ("", ""))
        if urlsplit(old)[:2] != urlsplit(url)[:2]:  # else the saved key could be sent to any machine
            raise HTTPException(400, "enter the key" + (" again, because the address changed" if old else ""))
        key = saved_key
    if not (key.isascii() and key.isprintable()):
        raise HTTPException(400, "the key has characters no key has")
    if error := servers.check(name, (url, key)):
        raise HTTPException(400, error)
    _change({"servers": {**_saved.get("servers", {}), name: [url, key]}})
    return {"ok": True}


@router.delete("/api/servers/{name}")
def disconnect_server(name: ServerName):
    _change({"servers": {**_saved.get("servers", {}), name: None}})
    return {"ok": True}
