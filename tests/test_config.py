"""app/config.py: the settings .env starts and the Settings window changes."""
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from helpers import empty_app, fresh_main, signed_in


@pytest.fixture(autouse=True)
def same_clock(monkeypatch):
    """The app sets the process's time zone: put it back."""
    monkeypatch.setenv("TZ", "UTC")
    yield
    monkeypatch.undo()
    time.tzset()


def test_settings_change_while_running_and_stay(tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch, TRASH_DAYS="3", WATCH_MINUTES="45")
    with signed_in(main) as c:
        assert c.get("/api/config").json()["trash_days"] == 3
        now = time.gmtime().tm_hour
        c.post("/api/config", json={"encode_hours": f"{(now + 2) % 24}-{(now + 3) % 24}"})
        assert not c.get("/api/queue").json()["in_window"] and not main.worker._may_start()
        c.post("/api/config", json={"timezone": "Etc/GMT-2"})  # two hours ahead: inside them there
        assert c.get("/api/queue").json()["in_window"]
        assert c.post("/api/config", json={"trash_days": 14}).json()["trash_days"] == 14
        for bad in ({"encode_hours": "late"}, {"timezone": "Mars/Base"}, {"timezone": "../x"}, {"notify_url": "ftp://x/y"}):
            assert c.post("/api/config", json=bad).status_code == 400
        assert c.post("/api/config", json={"trash_days": 0}).status_code == 422
    monkeypatch.setenv("WATCH_MINUTES", "50")
    with signed_in(fresh_main()) as c:
        kept = c.get("/api/config").json()
        assert (kept["trash_days"], kept["timezone"]) == (14, "Etc/GMT-2")
        assert kept["watch_minutes"] == 50  # never changed on the page: still .env's


def test_libraries_are_added_and_removed_while_running_and_stay(tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch, LIBRARIES="Show")
    root = tmp_path / "m"
    for d in ("New/Films/Old", "New/.hidden", "Show/in"):
        (root / d).mkdir(parents=True)
    (tmp_path / "outside").mkdir()
    (root / "New" / "link").symlink_to(tmp_path / "outside")
    names = lambda c: [x["name"] for x in c.get("/api/libraries").json()]
    add = lambda c, path: c.post("/api/libraries", json={"path": path}).status_code
    with signed_in(main) as c:
        assert c.get("/api/browse", params={"path": "New/Films"}).status_code == 403
        assert c.get("/api/folders").json()["dirs"] == ["New", "Show"]
        assert c.get("/api/folders", params={"path": "New"}).json()["dirs"] == ["Films"]  # not the hidden or linked one
        assert add(c, "New/Films") == 200
        assert c.get("/api/browse", params={"path": "New/Films"}).json()["dirs"] == ["Old"]
        assert c.get("/api/browse", params={"path": "New"}).status_code == 403  # only what was added
        for bad, code in {"New/Films": 409, "": 400, "..": 403, "New/../..": 403, "New/link": 403, "New/.hidden": 403, "no": 404}.items():
            assert add(c, bad) == code, bad
        assert c.get("/api/folders", params={"path": "../"}).status_code == 403
        assert c.delete("/api/libraries", params={"name": "Show"}).status_code == 200
        assert c.get("/api/browse", params={"path": "Show"}).status_code == 403 and (root / "Show" / "in").is_dir()
    monkeypatch.setenv("LIBRARIES", "Show,Late")  # what .env gains later is still added
    (root / "Late").mkdir()
    with signed_in(fresh_main()) as c:
        assert names(c) == ["Late", "New/Films"] == c.get("/api/capabilities").json()["libraries"]
        for n in names(c):
            c.delete("/api/libraries", params={"name": n})
        assert names(c) == []  # none, not all of them
        assert c.get("/api/browse", params={"path": "Late"}).status_code == 403
        assert add(c, "Show") == 200 and names(c) == ["Show"]


def test_notification_address(tmp_path, monkeypatch):
    got = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            got.append(self.path)
            self.send_response(200 if len(got) == 1 else 500)
            self.end_headers()

        def log_message(self, format, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with signed_in(empty_app(tmp_path, monkeypatch, NOTIFY_URL="")) as c:
        assert c.post("/api/config/notify-test").status_code == 400
        r = c.post("/api/config", json={"notify_url": f"http://127.0.0.1:{server.server_port}/private-topic"})
        assert r.json()["notify"] == "127.0.0.1" and "private-topic" not in r.text + c.get("/api/config").text
        assert c.post("/api/config/notify-test").status_code == 200 and got == ["/private-topic"]
        assert c.post("/api/config/notify-test").status_code == 502
        assert c.post("/api/config", json={"notify_url": ""}).json()["notify"] is None
    server.shutdown()
