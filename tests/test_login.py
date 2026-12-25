"""Signing in, API_TOKEN and LOGIN=off: app/login.py."""

import pytest
from fastapi.testclient import TestClient
from helpers import empty_app, fresh_main, login, media_folder, signed_in


def test_login_required(clip, tmp_path, monkeypatch):
    media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    with TestClient(main.app) as c:
        for url in ("/", "/base.js", "/style.css"):
            r = c.get(url, follow_redirects=False)
            assert (r.status_code, r.headers["location"]) == (303, "/login"), url
        for url in ("/api/capabilities", "/api/browse?path=Show", "/api/still/original?path=Show/S01/ep1.mkv&t=1"):
            assert c.get(url).status_code == 401, url
        assert c.post("/api/jobs", json={"paths": ["Show"], "encoder": "libx264"}).status_code == 401
        page = c.get("/login")
        assert page.status_code == 200 and 'name="password"' in page.text and "Wrong" not in page.text
        for user, pw in (("admin", "wrong"), ("other", "test"), ("", ""), ("admin", "test "), ("admin", "")):
            r = login(c, user, pw)
            assert r.headers["location"] == "/login?error=1" and "cc_session" not in c.cookies, (user, pw)
        assert "Wrong username or password." in c.get("/login?error=1").text
        # chunked (no Content-Length): still capped at 4 KB, even with the right password inside
        flood = c.post("/login", content=iter([b"username=admin&password=test&pad=", b"x" * 5000]), follow_redirects=False)
        assert flood.headers["location"] == "/login?error=1" and "cc_session" not in c.cookies
        r = login(c)
        assert r.headers["location"] == "/" and "cc_session" in c.cookies
        assert "httponly" in r.headers["set-cookie"].lower() and "samesite=lax" in r.headers["set-cookie"].lower()
        assert c.get("/api/jobs").json() == []  # the rejected POST above queued nothing
        assert c.get("/").status_code == 200
        assert c.get("/login", follow_redirects=False).headers["location"] == "/"  # already signed in


def test_logout_ends_the_session_on_the_server(tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch)
    with signed_in(main) as c:
        token = c.cookies["cc_session"]
        assert c.get("/api/jobs").status_code == 200
        assert c.post("/logout", follow_redirects=False).headers["location"] == "/login"
        for cookie in (token, "forged-token"):  # the old cookie again: revoked, not only deleted in the browser
            c.cookies.clear()
            c.cookies.set("cc_session", cookie)
            assert c.get("/api/jobs").status_code == 401


def test_login_off(tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch, LOGIN="off", APP_USER="", APP_PASSWORD="")
    with TestClient(main.app) as c:
        assert c.get("/", follow_redirects=False).status_code == 200
        assert c.get("/login", follow_redirects=False).headers["location"] == "/"
        assert c.get("/api/capabilities").json()["login"] is False
        assert c.delete("/api/totals", headers={"Origin": "http://testserver"}).status_code == 200
        assert c.delete("/api/totals", headers={"Origin": "http://evil.example"}).status_code == 401  # another website
        assert c.delete("/api/totals", headers={"Origin": "null"}).status_code == 401
        proxied = {"Origin": "https://codec.example", "Sec-Fetch-Site": "same-origin"}  # a proxy that changes Host
        assert c.delete("/api/totals", headers=proxied).status_code == 200
        assert c.delete("/api/totals", headers={**proxied, "Sec-Fetch-Site": "cross-site"}).status_code == 401


@pytest.mark.parametrize("env", [{"APP_PASSWORD": ""}, {"LOGIN": "offf", "APP_USER": "", "APP_PASSWORD": ""}])
def test_refuses_to_start_without_credentials(tmp_path, monkeypatch, env):  # a typo in LOGIN never opens it up
    with pytest.raises(RuntimeError, match="must be set"), TestClient(empty_app(tmp_path, monkeypatch, **env).app):
        pass


def test_login_brute_force_brake(clip, tmp_path, monkeypatch):
    media_folder(clip, tmp_path, monkeypatch)
    main = fresh_main()
    with TestClient(main.app) as c:
        for _ in range(10):
            assert login(c, "admin", "nope").headers["location"] == "/login?error=1"
        assert login(c).headers["location"] == "/login?error=2"  # even the right password waits
        assert "Too many attempts" in c.get("/login?error=2").text


def test_api_token(tmp_path, monkeypatch):
    token = "0123456789abcdef"
    main = empty_app(tmp_path, monkeypatch, API_TOKEN=token)
    with TestClient(main.app) as c:
        for ok in ({"headers": {"Authorization": f"Bearer {token}"}}, {"headers": {"X-Api-Key": token}}, {"auth": ("x", token)}):
            assert c.get("/api/queue", **ok).status_code == 200
        for bad in ({"headers": {"Authorization": "Bearer nope"}}, {"headers": {"Authorization": "Basic !!"}}, {"auth": ("x", "")}, {}):
            assert c.get("/api/queue", **bad).status_code == 401
        assert "login" in str(c.get("/", headers={"X-Api-Key": token}).url)  # the API only
    main = empty_app(tmp_path, monkeypatch, API_TOKEN="")
    with TestClient(main.app) as c:
        assert c.get("/api/queue", headers={"Authorization": "Bearer "}).status_code == 401
    with pytest.raises(RuntimeError, match="16 characters"), TestClient(empty_app(tmp_path, monkeypatch, API_TOKEN="short").app):
        pass
