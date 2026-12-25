"""The settings .env starts and the Settings window changes: encode hours, trash days, notifications, media servers.

The values are library.config, which the other files read when they need one. Only what was changed on the page is saved,
so the rest still follows .env. Keys and the notification address, which often holds one, are never sent to the page."""
import json
import os
import time
import urllib.request
import zoneinfo
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from . import servers
from .library import CACHE_ROOT, SETTINGS_FILE, config
from .queue import _jobs_cv, in_window
from .worker import _notify_request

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
    try:
        _saved.update(json.loads(SETTINGS_FILE.read_text()))
    except FileNotFoundError:
        pass
    except ValueError:  # corrupt: keep it for inspection, and go by .env
        SETTINGS_FILE.rename(SETTINGS_FILE.with_suffix(".corrupt"))
        print(f"{SETTINGS_FILE} is corrupt; using the settings from .env", flush=True)
    _apply()


def _change(new: dict):
    """Save, then apply, so a full disk leaves everything as it was."""
    with _jobs_cv:
        after = {**_saved, **new}
        try:
            CACHE_ROOT.mkdir(parents=True, exist_ok=True)
            tmp = SETTINGS_FILE.with_suffix(".tmp")
            tmp.unlink(missing_ok=True)
            tmp.touch(mode=0o600)
            tmp.write_text(json.dumps(after))
            tmp.replace(SETTINGS_FILE)
        except OSError as e:
            raise HTTPException(500, f"couldn't save: {e.strerror}") from e
        _saved.update(new)
        _apply()
        _jobs_cv.notify_all()  # the encode hours may have opened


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
        urllib.request.urlopen(_notify_request(config["notify_url"], "Test", "Notifications from Codec Converter work."), timeout=10).close()
    except Exception as e:
        raise HTTPException(502, servers._why(e)) from e
    return {"ok": True}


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
