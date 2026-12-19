from __future__ import annotations

import asyncio
import html
import logging
import mimetypes
import os
import re
import sys
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlparse

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

MIME_BY_EXT = {
    ".css": "text/css",
    ".js": "application/javascript",
    ".mjs": "application/javascript",
    ".json": "application/json",
    ".html": "text/html",
    ".svg": "image/svg+xml",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".ico": "image/x-icon",
    ".txt": "text/plain",
}


def mime_for_filename(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext in MIME_BY_EXT:
        return MIME_BY_EXT[ext]
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or "application/octet-stream"

from . import auth, capture, db, recapture
from .db import LibraryUnavailable
from .api import (
    MAX_IMPORT_BODY_BYTES,
    _read_body_capped,
    check_import_budget,
    claim_import_slot,
    effective_status,
    record_import_bytes,
    release_import_slot,
    reserve_thumbnail,
    router as api_router,
    run_reserved_thumbnail,
)
from .config import (
    EXTRA_HOSTS,
    HOST,
    ID_ALPHABET,
    ID_LENGTH,
    PORT,
    REJECTED_EXTRA_HOSTS,
    ROOT,
    WEBAPP_DIR,
)
from .import_child import TooComplex, check_complexity, import_failure, ingest_in_child
from .ingest import original_url_from_html, screenshot_reader
from .security import normalize_url, validate_public_http_url
from .web import router as web_router

log = logging.getLogger("amber")

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

templates = Jinja2Templates(directory=str(ROOT / "templates"))
ID_RE = re.compile(rf"^[{re.escape(ID_ALPHABET)}]{{{ID_LENGTH}}}$")
RESERVED = {
    "save",
    "saving",
    "search",
    "about",
    "static",
    "api",
    "app",
    "exists",
    "saved",
    "delete",
    "favicon.ico",
    "robots.txt",
    "recapture",
}


def fmt_date(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return dt.strftime("%d %b %Y %H:%M UTC")
    except ValueError:
        return iso


def fmt_bytes(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    if size < 1024 * 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    return f"{size / (1024 * 1024 * 1024):.1f} GB"


def fmt_duration(millis: int) -> str:
    if millis < 1000:
        return f"{millis} ms"
    if millis < 60 * 1000:
        seconds = round(millis / 1000, 1)
        return f"{seconds:g} s"
    minutes, remainder = divmod(millis, 60 * 1000)
    seconds = round(remainder / 1000, 1)
    return f"{minutes}m {seconds:g}s"


def host_of(url: str | None) -> str:
    if not url:
        return ""
    host = urlparse(url).hostname or ""
    return host[4:] if host.startswith("www.") else host


templates.env.filters["fmtdate"] = fmt_date
templates.env.filters["filesize"] = fmt_bytes
templates.env.filters["duration"] = fmt_duration
templates.env.filters["host"] = host_of


def _read_capture_stats(sid: str) -> dict:
    try:
        return db.read_json(db.snap_dir(sid) / "meta.json").get("capture_stats", {})
    except (OSError, ValueError):
        return {}


def _allowed_extension_ids() -> set[str]:
    raw = os.environ.get("AMBER_EXTENSION_IDS", "")
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.configure_library_access()
    if auth.auth_disabled():
        _require_unauthenticated_loopback()
    elif auth.password_configured():
        auth.required_password()
    if db.readonly_library():
        db.require_ingest_settings()
        if not auth.auth_disabled():
            auth.required_password()
        listen = _bound_listen_host()
        if listen.lower() not in _LOOPBACK_BIND_HOSTS:
            raise RuntimeError(
                f"ingest mode listens on 127.0.0.1 (refusing {listen or '(empty)'}). "
                "Pass --host 127.0.0.1. AMBER_HOST and UVICORN_HOST are checked too."
            )
        db.prepare_scratch()
    db.init_db()
    # Captures and imports live in memory: any row still pending or capturing
    # now belongs to a process that no longer exists.
    if db.hold_instance_lock():
        db.fail_interrupted()
        if db.readonly_library():
            db.sweep_scratch()
    else:
        log.warning(
            "Another Amber process holds %s; leaving its in-flight captures alone.",
            db.lock_path(),
        )
    if not _allowed_extension_ids():
        log.warning(
            "AMBER_EXTENSION_IDS is not set: any installed Chrome extension with access to "
            "this address may POST JSON to Amber. Set it to your extension id(s) to restrict this."
        )
    if EXTRA_HOSTS:
        log.warning(
            "AMBER_ALLOWED_HOSTS: also answering to Host %s (https Origin accepted as same-origin). "
            "Expose Amber only to your own devices, for example with `tailscale serve`.",
            ", ".join(sorted(EXTRA_HOSTS)),
        )
    for entry in REJECTED_EXTRA_HOSTS:
        log.warning(
            "AMBER_ALLOWED_HOSTS: ignoring %r (use a hostname or IPv4 address, optional :port; no scheme, path or wildcard).",
            entry,
        )
    if WEBAPP_DIR is not None:
        log.warning("AMBER_WEBAPP_DIR: serving the web app from %s at /app/", WEBAPP_DIR)
    capture.job_queue = asyncio.Queue()
    worker = asyncio.create_task(capture.worker())
    yield
    worker.cancel()
    try:
        await worker
    except asyncio.CancelledError:
        pass


app = FastAPI(
    title="Amber",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "[::1]", HOST} | set(EXTRA_HOSTS)
if os.environ.get("AMBER_ALLOW_TESTSERVER"):
    ALLOWED_HOSTS.add("testserver")


def _forbidden() -> JSONResponse:
    return JSONResponse({"detail": "Cross-site requests are not allowed."}, status_code=403)


async def reject_cross_site_writes(request: Request, call_next):
    """Refuse state-changing requests that a web page on another site started.

    Browsers attach Sec-Fetch-Site to every request and Origin to every
    cross-site POST, and a web page cannot forge either. A request with neither
    (curl, scripts) is not a browser acting for another site and passes.

    GET /save?url=... is the bookmarklet's endpoint, so it stays reachable, but
    only as a top-level navigation (Sec-Fetch-Mode: navigate, Dest: document),
    whatever Sec-Fetch-Site says: <img>, fetch(), <iframe> and stylesheet GETs
    are refused, including ones from a snapshot served on this origin.
    """
    fetch_site = request.headers.get("sec-fetch-site")
    if request.method in {"GET", "HEAD"}:
        if request.url.path in {"/save", "/save/"}:
            # Speculative loads (prefetch/prerender) send navigate+document too.
            purpose = (request.headers.get("sec-purpose", "") + request.headers.get("purpose", "")).lower()
            if "prefetch" in purpose or "prerender" in purpose:
                return _forbidden()
            dest = request.headers.get("sec-fetch-dest")
            mode = request.headers.get("sec-fetch-mode")
            # Same-origin does not make it safe: the viewer serves captured and
            # imported markup on this origin, so an <img src="/save?...">, a
            # stylesheet or a CSS url() there is a same-origin subresource GET.
            # Only a top-level navigation may start a capture.
            if any(name.startswith("sec-fetch-") for name in request.headers):
                if mode != "navigate" or dest != "document":
                    return _forbidden()
            if fetch_site in {"same-origin", "same-site", "cross-site"} and dest != "document":
                return _forbidden()
        return await call_next(request)
    if request.method == "OPTIONS":
        return await call_next(request)
    # <a ping> posts with this type and header. Amber's own pages have no use
    # for it, and a captured page must not be able to fire a state-changing
    # POST (such as /saved/{id}/delete) from inside the viewer's iframe.
    if (
        request.headers.get("content-type", "").split(";")[0].strip().lower() == "text/ping"
        or "ping-to" in request.headers
    ):
        return _forbidden()
    origin = request.headers.get("origin")
    host_header = request.headers.get("host", "")
    own_origin = origin == f"http://{host_header}"
    if not own_origin and origin is not None and host_header.split(":")[0].lower() in EXTRA_HOSTS:
        # Behind `tailscale serve` the browser's origin is https://<tailnet name>.
        lowered = host_header.lower()
        own_origin = origin.lower() in {f"http://{lowered}", f"https://{lowered}"}
    if origin is not None and origin.startswith("chrome-extension://"):
        allowed_ids = _allowed_extension_ids()
        if allowed_ids and origin[len("chrome-extension://"):].split("/")[0].lower() not in allowed_ids:
            return _forbidden()
        # Only JSON, which forces a CORS preflight unless the extension holds
        # host permission for this address.
        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type != "application/json":
            return _forbidden()
    elif not (own_origin or fetch_site == "same-origin"):
        if origin is not None or fetch_site in {"cross-site", "same-site"}:
            return _forbidden()
    return await call_next(request)


# TrustedHost is added last so it runs first. Auth sits inside it: a bad Host
# is rejected before a missing cookie is. Loopback is not an authenticated user.
app.add_middleware(auth.AuthMiddleware)
app.add_middleware(BaseHTTPMiddleware, dispatch=reject_cross_site_writes)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=sorted(ALLOWED_HOSTS))
app.mount("/static", StaticFiles(directory=str(ROOT / "static")), name="static")


_LOOPBACK_BIND_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _bound_listen_host() -> str:
    """The address uvicorn will bind, from --host, UVICORN_HOST, or AMBER_HOST.

    An explicit empty ``--host`` or ``UVICORN_HOST`` is kept as empty: uvicorn
    treats that as all interfaces, so it must not fall back to AMBER_HOST.
    """
    if "UVICORN_HOST" in os.environ:
        chosen = os.environ.get("UVICORN_HOST", "")
    else:
        chosen = HOST
    argv = sys.argv[1:]
    explicit = "UVICORN_HOST" in os.environ
    for index, arg in enumerate(argv):
        if arg == "--host":
            chosen = argv[index + 1] if index + 1 < len(argv) else ""
            explicit = True
        elif arg.startswith("--host="):
            chosen = arg.split("=", 1)[1]
            explicit = True
    if explicit:
        return chosen.strip()
    return chosen


def _require_unauthenticated_loopback() -> None:
    """Refuse AMBER_READER_AUTH=off unless every configured bind host is loopback."""
    hosts = [HOST, _bound_listen_host()]
    if "AMBER_HOST" in os.environ:
        hosts.append(os.environ.get("AMBER_HOST", ""))
    for host in hosts:
        cleaned = (host or "").strip()
        if cleaned.lower() not in _LOOPBACK_BIND_HOSTS:
            shown = cleaned or "(empty)"
            raise RuntimeError(
                "AMBER_READER_AUTH=off refuses to serve unauthenticated on "
                f"{shown}. Bind 127.0.0.1, localhost, or ::1."
            )


def _safe_next(raw: str | None, default: str = "/saved") -> str:
    nxt = raw or default
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in nxt):
        return default
    if not nxt.startswith("/") or nxt.startswith("//") or "\\" in nxt:
        return default
    return nxt


@app.get("/healthz", response_class=PlainTextResponse)
async def healthz():
    return "ok"


@app.get("/login", response_class=HTMLResponse)
async def login_form(request: Request, next: str | None = None):
    if not auth.password_configured():
        return RedirectResponse(_safe_next(next, "/"), status_code=303)
    target = _safe_next(next)
    if auth.session_ok(request.cookies.get(auth.COOKIE_NAME)):
        return RedirectResponse(target, status_code=303)
    return templates.TemplateResponse(
        request,
        "login.html",
        {"next": target, "error": None},
    )


@app.post("/login")
async def login_submit(request: Request, password: str = Form(""), next: str = Form("")):
    if not auth.password_configured():
        return RedirectResponse(_safe_next(next, "/"), status_code=303)
    target = _safe_next(next)
    if not auth.password_ok(password):
        return templates.TemplateResponse(
            request,
            "login.html",
            {"next": target, "error": "That password does not match."},
            status_code=401,
        )
    response = RedirectResponse(target, status_code=303)
    auth.set_session_cookie(response, secure=auth.request_is_https(request))
    return response


@app.post("/logout")
async def logout():
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(auth.COOKIE_NAME, path="/")
    return response


@app.get("/favicon.ico")
async def favicon():
    path = ROOT / "static" / "img" / "favicon.svg"
    return FileResponse(path, media_type="image/svg+xml")


@app.get("/", response_class=HTMLResponse)
async def home(request: Request, error: str | None = None):
    return templates.TemplateResponse(
        request,
        "index.html",
        {"error": error, "recent": db.recent_snapshots(8), "saved_count": db.count_snapshots()},
    )


@app.get("/about", response_class=HTMLResponse)
async def about(request: Request):
    return templates.TemplateResponse(request, "about.html", {})


def _import_error(message: str) -> RedirectResponse:
    return RedirectResponse("/?error=" + quote(message), status_code=303)


@app.post("/import")
async def import_html(request: Request):
    # Same guards as POST /api/import: streaming body cap, in-flight and daily
    # limits, complexity pre-check and a killable child process.
    try:
        claim_import_slot()
    except HTTPException as exc:
        return _import_error(exc.detail)
    try:
        try:
            raw_body = await _read_body_capped(request, MAX_IMPORT_BODY_BYTES)
        except HTTPException as exc:
            if exc.status_code == 408:
                return _import_error("The upload took too long. Try again.")
            return _import_error("That file is too large to import (12 MB limit).")

        async def _replay():
            return {"type": "http.request", "body": raw_body, "more_body": False}

        form = await Request(request.scope, _replay).form()
        upload = form.get("file")
        url = str(form.get("url") or "").strip()
        if upload is None or not getattr(upload, "read", None):
            return _import_error("Choose an HTML file to import.")
        raw = await upload.read()
        if not raw:
            return _import_error("That file was empty.")
        try:
            check_import_budget(len(raw))
        except HTTPException as exc:
            return _import_error(exc.detail)
        # Charged before parsing and kept charged if the import fails.
        record_import_bytes(len(raw))
        html = raw.decode("utf-8", errors="replace")
        try:
            await asyncio.to_thread(check_complexity, html)
            if not url:
                url = await asyncio.to_thread(original_url_from_html, html)
            sid = await ingest_in_child(html, url, "", "")
        except TooComplex as exc:
            return _import_error(f"Page too complex to import: {exc}")
        except Exception:
            log.exception("HTML import failed")
            return _import_error("Could not turn that HTML into a snapshot.")
    finally:
        release_import_slot()
    if reserve_thumbnail():
        await run_reserved_thumbnail(sid, screenshot_reader)
    from .library_push import schedule_library_push

    schedule_library_push(sid)
    return RedirectResponse(f"/{sid}", status_code=303)


@app.api_route("/save", methods=["GET", "POST"])
async def save(request: Request):
    force = int(request.query_params.get("force") or 0)
    if request.method == "POST":
        form = await request.form()
        url = str(form.get("url") or "").strip()
        if form.get("force") not in (None, ""):
            force = int(form.get("force") or 0)
    else:
        url = (request.query_params.get("url") or "").strip()
    if not url:
        return RedirectResponse("/?error=" + quote("Paste a URL first."), status_code=303)
    try:
        clean = validate_public_http_url(url)
    except ValueError as exc:
        return RedirectResponse("/?error=" + quote(str(exc)), status_code=303)

    normalized = normalize_url(clean)
    existing = db.find_by_url(normalized)
    if existing and not force:
        return templates.TemplateResponse(
            request,
            "exists.html",
            {"url": clean, "existing": existing},
        )

    try:
        job_id = capture.enqueue_capture(clean, normalized)
    except capture.QueueFull:
        return RedirectResponse(
            "/?error=" + quote("Too many saves are already queued. Try again shortly."),
            status_code=303,
        )
    return RedirectResponse(f"/saving/{job_id}", status_code=303)


@app.get("/saving/{job_id}", response_class=HTMLResponse)
async def saving(request: Request, job_id: str):
    job = capture.jobs.get(job_id)
    if not job:
        snap = db.job_snapshot(job_id)
        if snap and snap["status"] == "complete":
            return RedirectResponse(f"/{snap.get('snapshot_id') or snap['id']}", status_code=303)
        raise HTTPException(404, "No such job")
    return templates.TemplateResponse(
        request,
        "saving.html",
        {"job": job, "job_id": job_id},
    )


@app.get("/api/jobs/{job_id}")
async def job_status(job_id: str):
    job = capture.jobs.get(job_id)
    if job and job.get("status") in {"unconfirmed", "unknown"}:
        await run_in_threadpool(db.recheck_unsettled, job_id)
        row = await run_in_threadpool(db._job_row, job_id)
        if row is not None:
            job["status"] = row["status"]
            job["error"] = row["error"]
            job["snapshot_id"] = row["snapshot_id"] or job.get("snapshot_id")
    if not job:
        await run_in_threadpool(db.recheck_unsettled, job_id)
        snap = await run_in_threadpool(db.job_snapshot, job_id) or await run_in_threadpool(
            db.get_snapshot, job_id
        )
        if not snap:
            failed = import_failure(job_id)
            if failed is None:
                raise HTTPException(404, "No such job")
            return {
                "id": job_id,
                "snapshot_id": job_id,
                "status": "failed",
                "error": failed,
                "resources": [],
                "title": None,
                "url": None,
                "final_url": None,
                "capture_stats": {},
            }
        status = effective_status(snap)
        error = snap.get("error")
        if status == "failed" and not error:
            error = "Capture was interrupted before it finished."
        published = snap.get("snapshot_id") or snap["id"]
        return {
            "id": job_id,
            "snapshot_id": published,
            "status": status,
            "error": error,
            "resources": [],
            "title": snap.get("title"),
            "url": snap.get("url"),
            "final_url": snap.get("final_url"),
            "capture_stats": _read_capture_stats(published),
        }
    return {
        "id": job["id"],
        "snapshot_id": job["snapshot_id"],
        "status": job["status"],
        "error": job.get("error"),
        "resources": job.get("resources", [])[-80:],
        "title": job.get("title"),
        "url": job.get("url"),
        "final_url": job.get("final_url"),
        "capture_stats": job["capture_stats"],
    }


@app.get("/saved", response_class=HTMLResponse)
async def saved(request: Request):
    snaps = db.recent_snapshots(500)
    return templates.TemplateResponse(
        request,
        "saved.html",
        {"snaps": snaps, "saved_count": len(snaps)},
    )


@app.post("/saved/{sid}/delete")
async def delete_saved(sid: str):
    if not ID_RE.fullmatch(sid):
        raise HTTPException(404, "Not found")
    capture.jobs.pop(sid, None)
    if not db.delete_snapshot(sid):
        raise HTTPException(404, "Not found")
    return RedirectResponse("/saved", status_code=303)


@app.post("/recapture/run")
async def recapture_run():
    """Retry due bad snapshots once. Safe to call from a timer or twice at once."""
    report = await asyncio.to_thread(recapture.run)
    return JSONResponse(report)


@app.get("/recapture")
async def recapture_status():
    report = await asyncio.to_thread(recapture.status)
    return JSONResponse(report)


@app.get("/search", response_class=HTMLResponse)
async def search(request: Request, q: str = ""):
    results = db.search_snapshots(q) if q.strip() else []
    return templates.TemplateResponse(
        request,
        "search.html",
        {"q": q, "results": results},
    )


app.include_router(api_router)
app.include_router(web_router)


_UNAVAILABLE_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Amber is unavailable</title></head>
<body><h1>Amber is unavailable</h1><p>{detail}</p></body></html>
"""


@app.exception_handler(LibraryUnavailable)
async def library_unavailable(request: Request, exc: LibraryUnavailable):
    detail = str(exc)
    accepts = request.headers.get("accept", "")
    if request.url.path.startswith("/api") or "text/html" not in accepts:
        return JSONResponse({"detail": detail}, status_code=503)
    return HTMLResponse(_UNAVAILABLE_HTML.format(detail=html.escape(detail)), status_code=503)


def _require_complete(sid: str, suffix: str = "") -> dict:
    if not ID_RE.fullmatch(sid):
        raise HTTPException(404, "Not found")
    snap = db.get_snapshot(sid)
    if not snap:
        published = db.published_job_id(sid)
        if published:
            return RedirectResponse(f"/{published}{suffix}", status_code=303)  # type: ignore[return-value]
        raise HTTPException(404, "Not found")
    if snap["status"] != "complete":
        if snap["status"] in {"pending", "capturing"}:
            return RedirectResponse(f"/saving/{sid}", status_code=303)  # type: ignore[return-value]
        raise HTTPException(404, snap.get("error") or "Snapshot failed")
    snap["capture_stats"] = _read_capture_stats(sid)
    return snap


@app.get("/{sid}", response_class=HTMLResponse)
async def snapshot(request: Request, sid: str):
    if sid in RESERVED:
        raise HTTPException(404, "Not found")
    snap = _require_complete(sid)
    if isinstance(snap, RedirectResponse):
        return snap
    return templates.TemplateResponse(
        request,
        "snapshot.html",
        {"snap": snap, "mode": "article"},
    )


@app.get("/{sid}/webpage", response_class=HTMLResponse)
async def snapshot_webpage(request: Request, sid: str):
    snap = _require_complete(sid, "/webpage")
    if isinstance(snap, RedirectResponse):
        return snap
    return templates.TemplateResponse(
        request,
        "snapshot.html",
        {"snap": snap, "mode": "webpage"},
    )


@app.get("/{sid}/screenshot", response_class=HTMLResponse)
async def snapshot_screenshot(request: Request, sid: str):
    snap = _require_complete(sid, "/screenshot")
    if isinstance(snap, RedirectResponse):
        return snap
    return templates.TemplateResponse(
        request,
        "snapshot.html",
        {"snap": snap, "mode": "screenshot"},
    )


@app.get("/{sid}/article.txt", response_class=PlainTextResponse)
async def snapshot_article_txt(sid: str):
    snap = _require_complete(sid, "/article.txt")
    if isinstance(snap, RedirectResponse):
        return snap
    path = db.snap_dir(sid) / "article.txt"
    if not path.is_file():
        raise HTTPException(404, "No article text")
    return FileResponse(path, media_type="text/plain; charset=utf-8")


@app.get("/{sid}/text", response_class=HTMLResponse)
async def snapshot_text(request: Request, sid: str):
    snap = _require_complete(sid, "/text")
    if isinstance(snap, RedirectResponse):
        return snap
    return RedirectResponse(f"/{sid}", status_code=303)


@app.get("/{sid}/reader")
async def snapshot_reader(sid: str):
    snap = _require_complete(sid, "/reader")
    if isinstance(snap, RedirectResponse):
        return snap
    path = db.snap_dir(sid) / "reader.html"
    if not path.exists():
        raise HTTPException(404, "No article extract")
    return FileResponse(
        path,
        media_type="text/html; charset=utf-8",
        headers={
            "Content-Security-Policy": (
                "default-src 'none'; style-src 'unsafe-inline'; "
                "img-src 'self' data: https:; media-src 'self' data: https:; "
                "font-src 'self' data:; connect-src 'none'; "
                "script-src 'none'; object-src 'none'; frame-src 'none'; "
                "base-uri 'none'; form-action 'none'; " + DOCUMENT_SANDBOX
            ),
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/{sid}/raw")
async def snapshot_raw(sid: str):
    snap = _require_complete(sid, "/raw")
    if isinstance(snap, RedirectResponse):
        return snap
    path = db.snap_dir(sid) / "page.html"
    if not path.exists():
        raise HTTPException(404, "Missing snapshot file")
    return FileResponse(
        path,
        media_type="text/html; charset=utf-8",
        headers={
            "Content-Security-Policy": (
                "default-src 'none'; img-src 'self' data:; "
                "style-src 'self' 'unsafe-inline'; style-src-elem 'self' 'unsafe-inline'; "
                "font-src 'self' data:; media-src 'self' data:; frame-src 'none'; script-src 'none'; "
                "object-src 'none'; base-uri 'none'; form-action 'none'; " + DOCUMENT_SANDBOX
            ),
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "SAMEORIGIN",
        },
    )


@app.get("/{sid}/image.jpg")
async def snapshot_image(sid: str):
    snap = _require_complete(sid, "/image.jpg")
    if isinstance(snap, RedirectResponse):
        return snap
    path = db.snap_dir(sid) / "screenshot.jpg"
    if not path.exists():
        raise HTTPException(404, "No screenshot")
    return FileResponse(path, media_type="image/jpeg")


@app.get("/{sid}/thumb.jpg")
async def snapshot_thumb(sid: str):
    snap = _require_complete(sid, "/thumb.jpg")
    if isinstance(snap, RedirectResponse):
        return snap
    folder = db.snap_dir(sid)
    path = folder / "thumb.jpg"
    if not path.exists():
        path = folder / "screenshot.jpg"
    if not path.exists():
        raise HTTPException(404, "No thumbnail")
    return FileResponse(path, media_type="image/jpeg")


# Stored resources are third-party bytes served on Amber's origin. Only types a
# browser renders passively are shown inline; everything else (including any
# .html/.js/.xml an older capture stored by URL suffix) is a download. The
# sandbox CSP keeps even an SVG with script from running as a document here.
_INLINE_RESOURCE_TYPES = {
    ".css": "text/css",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".bmp": "image/bmp",
    ".ico": "image/x-icon",
    ".svg": "image/svg+xml",
    ".tiff": "image/tiff",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".eot": "application/vnd.ms-fontobject",
}
RESOURCE_CSP = (
    "sandbox; default-src 'none'; img-src 'self' data:; "
    "style-src 'self' 'unsafe-inline'; font-src 'self' data:"
)
# Same sandbox the viewer iframes use (no scripts), for captured markup that
# can also be opened as a top-level page.
DOCUMENT_SANDBOX = (
    "sandbox allow-same-origin allow-popups allow-popups-to-escape-sandbox "
    "allow-top-navigation-by-user-activation"
)


@app.get("/{sid}/r/{filename}")
async def snapshot_resource(sid: str, filename: str):
    if not ID_RE.fullmatch(sid):
        raise HTTPException(404, "Not found")
    if "/" in filename or "\\" in filename or filename.startswith("."):
        raise HTTPException(400, "Bad filename")
    path = db.snap_dir(sid) / "res" / filename
    if not path.exists():
        raise HTTPException(404, "Missing resource")
    inline_type = _INLINE_RESOURCE_TYPES.get(Path(filename).suffix.lower())
    return FileResponse(
        path,
        media_type=inline_type or "application/octet-stream",
        headers={
            "Content-Disposition": "inline" if inline_type else "attachment",
            "Cache-Control": "public, max-age=31536000, immutable",
            "Content-Security-Policy": RESOURCE_CSP,
            "X-Content-Type-Options": "nosniff",
        },
    )


def run() -> None:
    import uvicorn

    uvicorn.run("app.main:app", host=HOST, port=PORT, reload=False)


if __name__ == "__main__":
    run()
