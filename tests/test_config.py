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
