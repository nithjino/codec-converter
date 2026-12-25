"""Sign-in: the login page, API_TOKEN, and what LOGIN=off still refuses.

Form login -> random session token in an HttpOnly cookie. Sessions live in memory, so a restart
signs everyone out. SameSite=Lax keeps other sites from POSTing/DELETEing with the cookie."""
import base64
import binascii
import secrets
import time
import urllib.parse
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .library import API_TOKEN, APP_PASSWORD, APP_USER, LOGIN

router = APIRouter()

SESSION_COOKIE = "cc_session"
SESSION_TTL = 30 * 86400
_sessions: dict[str, float] = {}
_failed_logins: list[float] = []
LOGIN_PAGE = (Path(__file__).parent / "login.html").read_text()
LOGIN_ERRORS = {1: "Wrong username or password.", 2: "Too many attempts. Wait a minute and try again."}


def _credentials_ok(user: str, password: str) -> bool:
    # both compared in constant time, no short-circuit, so timing doesn't reveal which part was wrong
    ok_user = secrets.compare_digest(user.encode(), APP_USER.encode())
    ok_password = secrets.compare_digest(password.encode(), APP_PASSWORD.encode())
    return ok_user & ok_password


def _token_ok(request: Request) -> bool:
    if not API_TOKEN or not request.url.path.startswith("/api/"):
        return False
    kind, _, value = request.headers.get("authorization", "").partition(" ")
    if kind.lower() == "basic":
        try:
            value = base64.b64decode(value).decode().partition(":")[2]
        except (binascii.Error, UnicodeDecodeError):
            return False
    return secrets.compare_digest((value or request.headers.get("x-api-key", "")).encode(), API_TOKEN.encode())


def _from_our_page(request: Request) -> bool:
    """With no login there's no cookie to keep other websites out: a page elsewhere, open in a browser on this network,
    could send changes here. Browsers say where such a request comes from; scripts and apps say nothing."""
    origin = request.headers.get("origin")
    return (request.method in ("GET", "HEAD") or not origin
            or request.headers.get("sec-fetch-site") == "same-origin"  # over HTTPS, where a proxy may have changed Host
            # shortcut: a site whose DNS is switched to this address passes (DNS rebinding); a list of allowed hosts stops it
            or urllib.parse.urlsplit(origin).netloc == request.headers.get("host"))


def _signed_in(request: Request) -> bool:
    if not LOGIN:
        return _from_our_page(request)
    token = request.cookies.get(SESSION_COOKIE, "")
    expires = _sessions.get(token)
    if expires and expires < time.time():
        _sessions.pop(token, None)
        return False
    return expires is not None


async def require_login(request: Request, call_next):
    """Everything except the login page needs a session: page, API calls and images."""
    if request.url.path in ("/login", "/favicon.svg") or _signed_in(request) or _token_ok(request):
        r = await call_next(request)
        if not request.url.path.startswith("/api/"):  # page, scripts, css: revalidate each load, never run stale code
            r.headers["Cache-Control"] = "no-cache"
        return r
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": "login required"}, status_code=401)
    return RedirectResponse("/login", status_code=303)


@router.get("/login")
def login_page(request: Request, error: int = 0):
    if _signed_in(request):
        return RedirectResponse("/", status_code=303)
    msg = LOGIN_ERRORS.get(error, "")
    return HTMLResponse(LOGIN_PAGE.replace("{{error}}", msg).replace("{{error_hidden}}", "" if msg else "hidden"))


@router.post("/login")
async def login(request: Request):
    now = time.time()
    _failed_logins[:] = [t for t in _failed_logins if now - t < 60]
    if len(_failed_logins) >= 10:  # crude brute-force brake: 10 wrong tries a minute, then wait
        return RedirectResponse("/login?error=2", status_code=303)
    body = b""
    async for chunk in request.stream():  # capped while reading: a chunked body has no Content-Length to check
        body += chunk
        if len(body) > 4096:
            return RedirectResponse("/login?error=1", status_code=303)
    form = parse_qs(body.decode(errors="replace"))
    if not _credentials_ok(form.get("username", [""])[0], form.get("password", [""])[0]):
        _failed_logins.append(now)
        return RedirectResponse("/login?error=1", status_code=303)
    token = secrets.token_urlsafe(32)
    _sessions[token] = now + SESSION_TTL
    r = RedirectResponse("/", status_code=303)
    r.set_cookie(SESSION_COOKIE, token, max_age=SESSION_TTL, httponly=True, samesite="lax")
    return r


@router.post("/logout")
def logout(request: Request):
    _sessions.pop(request.cookies.get(SESSION_COOKIE, ""), None)
    r = RedirectResponse("/login", status_code=303)
    r.delete_cookie(SESSION_COOKIE)
    return r
