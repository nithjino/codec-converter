"""Jellyfin, Plex, Sonarr and Radarr: app/servers.py, and pausing for a stream in app/worker.py."""
import json
import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from helpers import empty_app, fake_encode, fresh_main, media_folder, poll, signed_in

from app import ffmpeg as ff


@pytest.fixture
def fake(monkeypatch):
    """One server that answers like all four; .got lists the calls that changed something, .answers can be edited."""
    answers = {"/Library/VirtualFolders": [{"Locations": ["/data/Show", "/data/Kids"]}], "/Sessions": [],
               "/library/sections": {"MediaContainer": {"Directory": [{"key": "3", "Location": [{"path": "D:\\Media\\show"}]}]}},
               "/status/sessions": {"MediaContainer": {"size": 0}},
               "/api/v3/series": [{"id": 7, "path": "/tv/S01"}, {"id": 8, "path": "/tv/Other"}],
               "/api/v3/movie": [{"id": 9, "path": "/films/Other"}], "/api/v3/system/status": {}}
    got = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            key = self.headers.get("X-Plex-Token") or self.headers.get("X-Api-Key") or self.headers.get("Authorization", "")
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if "secret" not in key:
                self.send_response(401)
                self.end_headers()
                return
            if body or "refresh" in self.path:
                got.append((self.path, json.loads(body or "null")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(answers[self.path]).encode() if self.path in answers else b"")
        do_POST = do_GET

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    for n in ("JELLYFIN", "PLEX", "SONARR", "RADARR"):
        monkeypatch.setenv(f"{n}_URL", url + "/")
        monkeypatch.setenv(f"{n}_KEY", "secret")
    yield SimpleNamespace(got=got, answers=answers, url=url)
    server.shutdown()


def test_servers_hear_about_a_replaced_file(fake, clip, tmp_path, monkeypatch):
    media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    fake_encode(main, monkeypatch, 100)
    real = ff.probe
    monkeypatch.setattr(ff, "probe", lambda p: real(clip[1]))  # the fake encode isn't a video
    job = {"paths": ["Show"], "encoder": "libx264", "quality": 30, "output": "Movies"}
    with signed_in(main) as c:
        c.post("/api/jobs", json=job)
        poll(lambda: c.get("/api/jobs").json()[-1], lambda j: j["state"] == "done")
        assert not fake.got  # the original is still there: nothing was replaced
        (main.library.MEDIA_ROOT / "Movies" / "Show" / "S01" / "ep1-encoded.mkv").unlink()
        c.post("/api/jobs", json={**job, "delete_original": True})
        poll(lambda: len(fake.got), lambda n: n == 3)
    # each under its own path, once: "Movies/Show/S01", where the encode went, is the same folder to them
    assert sorted(fake.got, key=str) == [
        ("/Library/Media/Updated", {"Updates": [{"Path": "/data/Show/S01", "UpdateType": "Modified"}]}),
        ("/api/v3/command", {"name": "RescanSeries", "seriesId": 7}),
        ("/library/sections/3/refresh?path=D%3A%5CMedia%5Cshow%5CS01", None)]


def test_server_status(fake, tmp_path, monkeypatch):
    with signed_in(empty_app(tmp_path, monkeypatch)) as c:
        assert [(s["name"], s["ok"]) for s in c.get("/api/servers").json()] == [
            ("Jellyfin", True), ("Plex", True), ("Sonarr", True), ("Radarr", True)]
        fake.answers["/Library/VirtualFolders"] = [{"Locations": ["/data/tv"]}]
        s = c.get("/api/servers").json()[0]
        assert not s["ok"] and "none of its library folders" in s["error"]
    monkeypatch.setenv("SONARR_KEY", "wrong")
    with signed_in(fresh_main()) as c:
        assert "refused the key" in c.get("/api/servers").json()[2]["error"]
    monkeypatch.setenv("SONARR_KEY", "")
    with pytest.raises(RuntimeError, match="SONARR_KEY"), signed_in(fresh_main()):
        pass


def test_connecting_from_the_page(fake, tmp_path, monkeypatch):
    for n in ("PLEX", "SONARR", "RADARR"):
        monkeypatch.setenv(f"{n}_URL", "")
    main = empty_app(tmp_path, monkeypatch)
    sonarr = "/api/servers/Sonarr"
    with signed_in(main) as c:
        assert [bool(s["url"]) for s in c.get("/api/servers").json()] == [True, False, False, False]
        assert "refused the key" in c.post(sonarr, json={"url": fake.url, "key": "wrong"}).json()["detail"]
        assert c.post(sonarr, json={"url": "ftp://x", "key": "secret"}).status_code == 400
        assert c.post(sonarr, json={"url": fake.url}).status_code == 400  # no key yet
        assert "Sonarr" not in main.library.config["servers"]  # nothing that fails is saved
        assert c.post(sonarr, json={"url": fake.url.removeprefix("http://") + "/", "key": "secret"}).status_code == 200
        assert c.post(sonarr, json={"url": fake.url}).status_code == 200  # the same address keeps its key
        r = c.post(sonarr, json={"url": "http://127.0.0.1:1"})  # another one never gets the saved key
        assert r.status_code == 400 and "address changed" in r.json()["detail"]
        assert c.delete("/api/servers/Jellyfin").status_code == 200  # also when it came from .env
        assert "secret" not in c.get("/api/servers").text + c.get("/api/config").text
    assert main.library.SETTINGS_FILE.stat().st_mode & 0o777 == 0o600
    main = fresh_main()
    with signed_in(main):
        assert main.library.config["servers"] == {"Sonarr": [fake.url, "secret"]}


def test_who_is_watching(fake, tmp_path, monkeypatch, capsys):
    servers = empty_app(tmp_path, monkeypatch).worker.servers
    assert servers.watching() is None
    playing = {"NowPlayingItem": {"Name": "Film"}, "PlayState": {"IsPaused": False}}
    fake.answers["/Sessions"] = [{"UserName": "idle"}, playing]
    assert servers.watching() == "Jellyfin"
    fake.answers["/Sessions"] = [{**playing, "PlayState": {"IsPaused": True}}]  # left paused: the queue goes on
    assert servers.watching() is None
    fake.answers["/status/sessions"] = {"MediaContainer": {"Metadata": [{"Player": {"state": "playing"}}]}}
    assert servers.watching() == "Plex"
    fake.answers["/Sessions"] = {"not": "a list"}  # a server that answers nonsense is nobody, and logged once
    fake.answers["/status/sessions"] = {}
    assert servers.watching() is None and servers.watching() is None
    assert capsys.readouterr().out.count("Jellyfin") == 1


def test_streams_pause_the_queue(tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch)
    queue, worker = main.queue, main.worker
    on: list[str | None] = ["Jellyfin"]
    sent = []
    monkeypatch.setattr(worker.servers, "watching", lambda: on[0])
    def job(i, **more):
        queue._procs[i] = SimpleNamespace(send_signal=lambda s: sent.append((i, s)))
        return {"id": i, "src": f"{i}.mkv", "dst": f"{i}-encoded.mkv", "state": "running", "paused": False, "phase": "encoding", "progress": 0.5,
                "size_in": 1, "eta": None, **more}
    jobs = {1: job(1), 2: job(2, paused=True), 3: job(3, quick=True), 4: job(4, phase="verifying"), 5: job(5)}
    queue.jobs[:] = jobs.values()
    worker._stream_pass()
    assert not sent and worker._may_start()  # off until it's turned on
    queue.set_queue(queue.QueueState(stream_pause=True))
    worker._stream_pass()
    assert sent == [(1, signal.SIGSTOP), (5, signal.SIGSTOP)] and not worker._may_start()
    assert queue.get_queue()["watching"] == "Jellyfin"
    queue.pause_job(5, queue.Toggle(on=False))  # resumed by hand: it stays resumed
    sent.clear()
    worker._stream_pass()
    assert not sent
    on[0] = None
    worker._stream_pass()
    assert sent == [(1, signal.SIGCONT)] and worker._may_start()  # 2 was paused by hand before, so it stays paused
    assert jobs[2]["paused"] and not jobs[1]["paused"] and not worker._stream_paused
