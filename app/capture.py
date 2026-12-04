"""Playwright capture: graphical screenshot + frozen HTML + text copy."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import http.client
import io
import logging
import os
import socket
import threading
import time
import traceback
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from PIL import Image
from playwright.async_api import TimeoutError as PlaywrightTimeout
from playwright.async_api import async_playwright

from .config import (
    BLOCKED_HOST_SNIPPETS,
    EXTRA_HEADERS,
    GOOGLEBOT_UA,
    MAX_RESOURCE_BYTES,
    MAX_TOTAL_RESOURCE_BYTES,
    NAV_TIMEOUT_MS,
    NETWORK_IDLE_MS,
    REFERRER_BOUNCE_ORIGINS,
    REFERRER_BOUNCE_RETRY_ORIGINS,
    RENDER_WAIT_MS,
    USER_AGENT,
    VIEWPORT,
)
from . import db
from .extract import extract_article
from .freeze import freeze_html, rewrite_css
from .ingest import render_reader_jpeg
from .reader import build_reader_html
from .security import (
    _is_public_ip,
    article_match_key,
    normalize_url,
    validate_public_http_request_url,
    validate_public_http_url,
)

MAX_QUEUED_JOBS = 10
# Local Network Access checks (a page Chromium treats as public cannot reach
# loopback or private addresses) are on by default in the Chromium Playwright
# ships. Passing --enable-features here would replace Playwright's own
# --enable-features list, so the default is relied on; see the README.
CHROMIUM_ARGS = ["--disable-blink-features=AutomationControlled"]
MAX_CRAWLER_BYTES = 8 * 1024 * 1024
CRAWLER_DEADLINE_S = 30.0

jobs: dict[str, dict] = {}
job_queue: asyncio.Queue[str] | None = None
logger = logging.getLogger(__name__)

SAVE_TYPES = {
    "text/css",
    "application/font-woff",
    "application/font-woff2",
    "application/vnd.ms-fontobject",
    "application/x-font-ttf",
    "application/x-font-woff",
}

EXT_FOR_TYPE = {
    "text/css": ".css",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
    "image/avif": ".avif",
    "image/bmp": ".bmp",
    "image/x-icon": ".ico",
    "image/vnd.microsoft.icon": ".ico",
    "font/woff": ".woff",
    "font/woff2": ".woff2",
    "font/ttf": ".ttf",
    "font/otf": ".otf",
    "application/font-woff": ".woff",
    "application/font-woff2": ".woff2",
    "application/x-font-woff": ".woff",
    "application/x-font-ttf": ".ttf",
    "application/vnd.ms-fontobject": ".eot",
    "image/apng": ".png",
    "image/tiff": ".tiff",
}

CLEAN_PAGE_JS = """
() => {
  const selectors = [
    '[id*="paywall" i]', '[class*="paywall" i]',
    '.tp-modal', '.tp-backdrop', '.tp-iframe-wrapper',
    '[class*="piano-"]', '[id*="piano-"]', '#piano_inline',
    '[data-testid="paywall"]', '#gateway-content',
    '[class*="regwall" i]', '[class*="subscribe-wall" i]',
    '[class*="subscription-wall" i]',
    '#onetrust-banner-sdk', '#onetrust-consent-sdk', '#onetrust-pc-sdk',
    '.cc-window', '#cookie-banner', '[id*="sp_message_container"]',
    '.fc-consent-root', '.zephr-overlay', '[class*="zephr-"]',
    '.pelcro-prefix-modal', '[class*="gdpr-banner" i]',
    '.modal-scrollable', '[class*="fancybox-overlay"]',
    '.top-sticky-banner', '.awareness-bar',
    '[id^="StickyBannerTop"]', '[id^="MarketingModal"]',
    '[id^="BannerAdvertisement"]',
    '#onetrust-consent-sdk'
  ];
  for (const sel of selectors) {
    document.querySelectorAll(sel).forEach((el) => el.remove());
  }
  document.documentElement.style.setProperty('--nav-awareness-bar-height', '0px');
  document.documentElement.style.setProperty('--nav-ad-banner-height', '0px');
  document.documentElement.style.overflow = 'auto';
  document.body.style.overflow = 'auto';
  document.body.style.position = 'static';
  document.body.style.height = 'auto';
  document.body.style.filter = 'none';
  document.querySelectorAll('article, [itemprop="articleBody"], .article-body, .story-body, main').forEach((el) => {
    el.style.filter = 'none';
    el.style.maxHeight = 'none';
    el.style.overflow = 'visible';
  });
  document.querySelectorAll('[style*="blur"]').forEach((el) => {
    el.style.filter = 'none';
  });
}
"""

REVEAL_LEDE_JS = """
() => {
  const desc = document.querySelector('meta[property="og:description"], meta[name="description"]');
  const text = (desc && desc.getAttribute('content') || '').trim();
  if (text.length < 80) return false;
  if (document.getElementById('amber-extracted-lede')) return true;
  const host = document.querySelector('#ti-content h1, article h1, h1');
  if (!host) return false;
  const box = document.createElement('div');
  box.id = 'amber-extracted-lede';
  box.setAttribute('data-amber', 'lede');
  box.style.cssText = 'max-width:42rem;margin:1.25rem 0 2rem;font-size:1.12rem;line-height:1.65;color:inherit;';
  text.split(/\\n+/).forEach((para) => {
    const t = para.trim();
    if (!t) return;
    const p = document.createElement('p');
    p.textContent = t;
    box.appendChild(p);
  });
  const header = host.closest('header') || host;
  header.after(box);
  return true;
}
"""

DISMISS_JS = """
() => {
  const labels = ['accept', 'accept all', 'agree', 'i agree', 'got it', 'ok',
                  'allow', 'allow all', 'continue', 'i understand'];
  const clickables = document.querySelectorAll('button, [role="button"], a');
  for (const el of clickables) {
    const t = (el.innerText || el.textContent || '').trim().toLowerCase();
    if (t && t.length < 40 && labels.some((l) => t === l || t.startsWith(l))) {
      try { el.click(); } catch (e) {}
    }
  }
}
"""

# archive.today freezes the rendered page by copying getComputedStyle()
# onto every element, then dropping stylesheets. That is why their HTML
# is a wall of inline style="" and still looks right with scripts off.
INLINE_COMPUTED_CSS_JS = """
() => {
  const skip = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'LINK', 'META', 'HEAD', 'TITLE', 'BR', 'WBR']);
  const nodes = document.querySelectorAll('body *');
  for (const el of nodes) {
    if (skip.has(el.tagName)) continue;
    const cs = getComputedStyle(el);
    let css = '';
    for (let i = 0; i < cs.length; i++) {
      const prop = cs.item(i);
      if (!prop || prop.startsWith('--')) continue;
      css += prop + ':' + cs.getPropertyValue(prop) + ';';
    }
    if (css) el.setAttribute('style', css);
  }
  const htmlCs = getComputedStyle(document.documentElement);
  const bodyCs = getComputedStyle(document.body);
  const pack = (cs) => {
    let css = '';
    for (let i = 0; i < cs.length; i++) {
      const prop = cs.item(i);
      if (!prop || prop.startsWith('--')) continue;
      css += prop + ':' + cs.getPropertyValue(prop) + ';';
    }
    return css;
  };
  document.documentElement.setAttribute('style', pack(htmlCs));
  document.body.setAttribute('style', pack(bodyCs));
  document.querySelectorAll('link[rel="stylesheet"], style').forEach((n) => n.remove());
}
"""

SCROLL_JS = """
async () => {
  await new Promise((resolve) => {
    let total = 0;
    const dist = 500;
    const timer = setInterval(() => {
      window.scrollBy(0, dist);
      total += dist;
      if (total >= Math.min(document.body.scrollHeight, 12000)) {
        clearInterval(timer);
        window.scrollTo(0, 0);
        resolve();
      }
    }, 100);
  });
}
"""


def _should_block(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(snip in host or snip in url.lower() for snip in BLOCKED_HOST_SNIPPETS)


def _ext_for(content_type: str, url: str) -> str:
    """Stored extension comes from the response MIME type only.

    The URL suffix is attacker-controlled: a response typed image/x-evil from
    /a.html must not become an .html file that a browser would execute.
    """
    mime = (content_type or "").split(";")[0].strip().lower()
    return EXT_FOR_TYPE.get(mime, ".bin")


def _should_save(content_type: str) -> bool:
    mime = (content_type or "").split(";")[0].strip().lower()
    if mime in SAVE_TYPES:
        return True
    return mime.startswith("image/") or mime.startswith("font/")


def log_resource(job: dict, **entry) -> None:
    job.setdefault("resources", []).append(entry)


class _PublicRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, deadline: float):
        self._deadline = deadline

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if time.monotonic() > self._deadline:
            raise TimeoutError("crawler fetch took too long")
        url = validate_public_http_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, url)


def _check_public_peer(sock: socket.socket) -> socket.socket:
    """Refuse a connection whose peer is not a public IP, before any byte is sent.

    The URL was validated against one DNS answer; the connection may have
    resolved to another (rebinding). The peer address is what really counts.
    """
    try:
        peer_ip = sock.getpeername()[0]
        ok = _is_public_ip(peer_ip.split("%")[0])
    except (OSError, ValueError):
        ok = False
    if not ok:
        sock.close()
        raise ValueError("Private or local network URLs cannot be archived.")
    return sock


def _connect_before(address, timeout, source_address, deadline: float) -> socket.socket:
    """socket.create_connection, except each address gets only what is left of
    the fetch's budget, so a host with several silent addresses cannot hold the
    thread for N x timeout."""
    host, port = address
    err: OSError | None = None
    for family, socktype, proto, _, sockaddr in socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("crawler fetch took too long")
        sock = socket.socket(family, socktype, proto)
        try:
            sock.settimeout(min(timeout, remaining) if timeout else remaining)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            sock.settimeout(timeout)
            return sock
        except OSError as exc:
            err = exc
            sock.close()
    raise err or OSError("getaddrinfo returned no addresses")


class _PeerCheckedMixin:
    """Peer check on every new connection, and a per-fetch wall-clock budget.

    `deadline` bounds the connect; `register` receives every raw socket so a
    timer can shut it down mid-handshake or mid-headers, which a per-recv
    socket timeout cannot do against a slow drip.
    """

    def __init__(self, *args, deadline: float, register, **kwargs):
        super().__init__(*args, **kwargs)
        self.timeout = max(0.05, min(self.timeout or 10.0, deadline - time.monotonic()))

        def checked(address, timeout=None, source_address=None):
            sock = _check_public_peer(_connect_before(address, timeout, source_address, deadline))
            register(sock)
            return sock

        self._create_connection = checked


class _PublicHTTPConnection(_PeerCheckedMixin, http.client.HTTPConnection):
    pass


class _PublicHTTPSConnection(_PeerCheckedMixin, http.client.HTTPSConnection):
    pass


class _PublicHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, **conn_args):
        super().__init__()
        self._conn_args = conn_args

    def http_open(self, req):
        return self.do_open(
            functools.partial(_PublicHTTPConnection, **self._conn_args), req
        )


class _PublicHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, **conn_args):
        super().__init__()
        self._conn_args = conn_args

    def https_open(self, req):
        return self.do_open(
            functools.partial(_PublicHTTPSConnection, **self._conn_args),
            req,
            context=self._context,
        )


class FetchTooLarge(Exception):
    """A strict fetch's body passed its byte limit."""


def _fetch(
    url: str,
    headers: dict[str, str],
    deadline: float,
    max_bytes: int,
    *,
    strict: bool = False,
    socket_timeout: float = 10.0,
    on_response=None,
    on_first_chunk=None,
) -> bytes:
    """GET an already-validated public URL within one wall-clock budget
    covering connect, TLS, headers and body.

    The connected peer is checked on every connection (redirects included),
    redirects are re-validated and proxies are ignored. A body past
    `max_bytes` is silently cut, or raises FetchTooLarge when `strict`.
    `on_response(resp)` and `on_first_chunk(bytes)` may raise to stop early.
    `socket_timeout` is how long one connect or read may stall; `deadline`
    still bounds the whole fetch.
    """
    req = urllib.request.Request(url, headers=headers)
    expired = threading.Event()
    lock = threading.Lock()
    shutdowns: list[socket.socket] = []

    def register(sock: socket.socket) -> None:
        # A duplicate descriptor survives TLS wrapping (which detaches `sock`)
        # and shutdown() on it ends the same connection.
        dup = socket.socket(fileno=os.dup(sock.fileno()))
        with lock:
            shutdowns.append(dup)
            late = expired.is_set()
        if late:
            _shutdown(dup)

    def _shutdown(sock: socket.socket) -> None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def expire() -> None:
        expired.set()
        with lock:
            for sock in shutdowns:
                _shutdown(sock)

    timer = threading.Timer(max(0.0, deadline - time.monotonic()), expire)
    timer.daemon = True
    timer.start()
    # No ProxyHandler: the peer check must see the publisher, not a proxy.
    opener = urllib.request.OpenerDirector()
    conn_args = {"deadline": deadline, "register": register}
    for handler in (
        urllib.request.UnknownHandler(),
        _PublicHTTPHandler(**conn_args),
        _PublicHTTPSHandler(**conn_args),
        _PublicRedirectHandler(deadline),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    chunks: list[bytes] = []
    received = 0
    limit = max_bytes + 1 if strict else max_bytes
    try:
        with opener.open(req, timeout=socket_timeout) as resp:
            if on_response is not None:
                on_response(resp)
            while received < limit:
                if expired.is_set() or time.monotonic() > deadline:
                    raise TimeoutError("crawler fetch took too long")
                chunk = resp.read1(min(65536, limit - received))
                if not chunk:
                    break
                if on_first_chunk is not None and not chunks:
                    on_first_chunk(chunk)
                chunks.append(chunk)
                received += len(chunk)
            if strict and received > max_bytes:
                raise FetchTooLarge()
            # A socket cut by the deadline reads as a quiet end of file; a body
            # that promised more bytes than arrived is a truncated fetch.
            if expired.is_set() or (received < limit and getattr(resp, "length", None)):
                raise TimeoutError("crawler fetch took too long")
    except Exception as exc:
        if expired.is_set() and not isinstance(exc, TimeoutError):
            raise TimeoutError("crawler fetch took too long") from exc
        raise
    finally:
        timer.cancel()
        with lock:
            for sock in shutdowns:
                sock.close()
    return b"".join(chunks)


def _http_get(url: str, user_agent: str, deadline: float | None = None) -> str:
    """Fetch HTML within one wall-clock budget covering connect, TLS, headers and body."""
    if deadline is None:
        deadline = time.monotonic() + CRAWLER_DEADLINE_S
    body = _fetch(
        validate_public_http_url(url),
        {
            "User-Agent": user_agent,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://www.google.com/",
        },
        deadline,
        MAX_CRAWLER_BYTES,
    )
    return body.decode("utf-8", errors="replace")


async def fetch_crawler_html(url: str) -> str | None:
    # One budget for both user-agent attempts together.
    deadline = time.monotonic() + CRAWLER_DEADLINE_S
    for ua in (GOOGLEBOT_UA, USER_AGENT):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            html = await asyncio.wait_for(
                asyncio.to_thread(_http_get, url, ua, deadline), remaining + 0.5
            )
        except Exception:
            continue
        if html and len(html) > 2000 and "Attention Required" not in html:
            return html
    return None


def require_bounce_origin(origin: str) -> str:
    if origin not in REFERRER_BOUNCE_ORIGINS:
        raise ValueError("bounce origin is not allowlisted")
    return origin


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def extra_headers_for_visit(*, bounce: bool) -> dict[str, str]:
    """Pin Google Referer only on the first (direct) visit.

    Playwright extra_http_headers override the click-through Referer, so a
    bounce context that still carries EXTRA_HEADERS would send Google on
    every retry — including x.com.
    """
    if not bounce:
        return dict(EXTRA_HEADERS)
    return {k: v for k, v in EXTRA_HEADERS.items() if k.lower() != "referer"}


def bounce_origins_for(*urls: str) -> tuple[str, ...]:
    """Retry origins whose host is not the article. You cannot bounce a site off itself."""
    skip = {_host(u) for u in urls if u}
    skip.discard("")
    return tuple(origin for origin in REFERRER_BOUNCE_RETRY_ORIGINS if _host(origin) not in skip)


def intercept_bounce_host(req_url: str, bounce_origin: str | None, *, landed: bool) -> bool:
    """Stub/abort the bounce host only until the click-through starts."""
    if not bounce_origin or landed:
        return False
    return _host(req_url) == _host(bounce_origin)


def _richer_article(candidate: dict, current: dict) -> bool:
    # Word-count-only win is safe only while paywalled ⇔ word_count < 80
    # (article_is_paywalled). Prefer not-paywalled if that invariant diverges.
    if candidate.get("paywalled") is False and current.get("paywalled") is True:
        return True
    if candidate.get("paywalled") is True and current.get("paywalled") is False:
        return False
    return (candidate.get("word_count") or 0) > (current.get("word_count") or 0)


def _merge_crawler_article(article: dict, crawler_article: dict) -> dict:
    if _richer_article(crawler_article, article):
        for key in ("dek", "author", "author_image", "published_at", "site_name", "title"):
            if article.get(key) and not crawler_article.get(key):
                crawler_article[key] = article[key]
        return crawler_article
    for key in ("dek", "author", "author_image", "published_at"):
        if not article.get(key) and crawler_article.get(key):
            article[key] = crawler_article[key]
    return article


BOUNCE_STUB_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="referrer" content="origin">
  <title>Amber</title>
</head>
<body><p>Amber referrer bounce</p></body>
</html>
"""


@dataclass
class _Visit:
    html: str
    article: dict
    final_url: str
    title: str
    http_status: int | None
    resource_map: dict[str, str]
    resource_bodies: dict[str, tuple[bytes, str]]
    page: Any
    context: Any
    bounce_origin: str | None = None
    blocked_resources: int = 0

    async def close(self) -> None:
        try:
            await self.context.close()
        except Exception:
            pass


def empty_capture_stats() -> dict[str, int]:
    return {
        "blocked_resources": 0,
        "saved_resources": 0,
        "bytes_saved": 0,
        "duration_ms": 0,
    }


def _capture_stats(visit: _Visit, duration_ms: int = 0) -> dict[str, int]:
    return {
        "blocked_resources": visit.blocked_resources,
        "saved_resources": len(visit.resource_bodies),
        "bytes_saved": sum(len(body) for body, _ in visit.resource_bodies.values()),
        "duration_ms": duration_ms,
    }


def _elapsed_ms(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)


async def _settle_page(page) -> None:
    try:
        await page.wait_for_load_state("networkidle", timeout=NETWORK_IDLE_MS)
    except PlaywrightTimeout:
        pass
    try:
        await page.evaluate(DISMISS_JS)
    except Exception:
        pass
    await page.wait_for_timeout(400)
    try:
        await page.evaluate(CLEAN_PAGE_JS)
    except Exception:
        pass
    try:
        await page.evaluate(SCROLL_JS)
    except Exception:
        pass
    await page.wait_for_timeout(RENDER_WAIT_MS)
    try:
        await page.evaluate(CLEAN_PAGE_JS)
    except Exception:
        pass
    try:
        await page.evaluate(REVEAL_LEDE_JS)
    except Exception:
        pass
    await page.evaluate("window.scrollTo(0, 0)")
    await page.wait_for_timeout(200)
    try:
        await page.evaluate(INLINE_COMPUTED_CSS_JS)
    except Exception:
        pass
    await page.wait_for_timeout(100)


async def _goto_article(page, url: str, bounce_origin: str | None, *, on_bounce_landed=None):
    """Land on the article.

    A direct ``page.goto`` is an address-bar navigation (``Sec-Fetch-Site:
    none``). Chromium may still attach EXTRA_HEADERS Referer and fill
    ``document.referrer``, but Piano-style meters treat that as a typed URL.
    A bounce lands on an allowlisted origin, then clicks through so the
    article request is a real cross-site navigation with that referrer.
    """
    if bounce_origin is None:
        return await page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
    origin = require_bounce_origin(bounce_origin)
    await page.goto(origin, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
    if on_bounce_landed is not None:
        on_bounce_landed()
    await page.evaluate(
        """(href) => {
          let a = document.getElementById('amber-bounce');
          if (!a) {
            a = document.createElement('a');
            a.id = 'amber-bounce';
            document.body.appendChild(a);
          }
          a.setAttribute('href', href);
          a.textContent = 'continue';
        }""",
        url,
    )
    async with page.expect_navigation(
        wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS
    ) as info:
        await page.click("#amber-bounce")
    return await info.value


async def _require_public_page_url(page) -> None:
    try:
        await asyncio.to_thread(validate_public_http_url, page.url)
    except ValueError as exc:
        raise RuntimeError(f"Redirected to a blocked address: {exc}") from exc


async def _reject_private_navigation_peer(response) -> None:
    """Fail closed when a real network document came from a non-public peer.

    Skip when ``response`` is missing. Call this on the navigation
    ``_goto_article`` returns: a direct ``page.goto``, or the post-click
    article response after a bounce. Do not apply it to the bounce stub.
    That document is ``route.fulfill``'d locally and often has no
    ``server_addr``; failing closed there would break metered paywall retries.
    """
    if response is None:
        return
    try:
        server_addr = await response.server_addr()
        peer_ip = server_addr.get("ipAddress") if server_addr else None
        if peer_ip and _is_public_ip(peer_ip):
            return
    except Exception:
        pass
    raise RuntimeError(
        "Redirected to a blocked address: Private or local network URLs cannot be archived."
    )


async def _capture_visit(
    browser,
    job: dict,
    url: str,
    *,
    bounce_origin: str | None = None,
) -> _Visit:
    url = await asyncio.to_thread(validate_public_http_url, url)
    if bounce_origin is not None:
        bounce_origin = require_bounce_origin(bounce_origin)

    context = await browser.new_context(
        user_agent=USER_AGENT,
        viewport=VIEWPORT,
        locale="en-US",
        java_script_enabled=True,
        bypass_csp=True,
        service_workers="block",
        extra_http_headers=extra_headers_for_visit(bounce=bounce_origin is not None),
    )
    resource_map: dict[str, str] = {}
    resource_bodies: dict[str, tuple[bytes, str]] = {}
    total_bytes = 0
    blocked_resources = 0
    bounce_landed = False

    def _mark_bounce_landed() -> None:
        nonlocal bounce_landed
        bounce_landed = True

    async def on_route(route):
        nonlocal blocked_resources
        req_url = route.request.url
        if intercept_bounce_host(req_url, bounce_origin, landed=bounce_landed):
            if route.request.resource_type == "document":
                await route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body=BOUNCE_STUB_HTML,
                    headers={"Referrer-Policy": "origin"},
                )
                return
            await route.abort()
            return
        if _should_block(req_url):
            blocked_resources += 1
            await route.abort()
            return
        try:
            # Resolve outside the event loop. Playwright does not route later
            # HTTP redirect hops; this guards each request it does expose.
            await asyncio.to_thread(validate_public_http_request_url, req_url)
        except ValueError:
            blocked_resources += 1
            await route.abort()
            return
        await route.continue_()

    async def on_response(response):
        nonlocal total_bytes, blocked_resources
        req_url = response.url
        status = response.status
        ctype = response.headers.get("content-type", "")
        try:
            declared = int(response.headers.get("content-length", "0"))
        except ValueError:
            declared = 0
        mime = (ctype or "").split(";")[0]
        if status >= 400 or not _should_save(ctype):
            # Not stored, so the body is never pulled into this process.
            log_resource(job, url=req_url, status=status, mime=mime, size=declared)
            return
        # Chunked or understated Content-Length: ask the browser for the real
        # transferred size (after the response finishes) before fetching a body.
        try:
            sizes = await asyncio.wait_for(response.request.sizes(), 30)
            wire_size = int(sizes.get("responseBodySize") or 0)
        except Exception:
            blocked_resources += 1
            log_resource(job, url=req_url, status=status, mime=mime, size=declared)
            return
        if max(declared, wire_size) > MAX_RESOURCE_BYTES:
            blocked_resources += 1
            log_resource(job, url=req_url, status=status, mime=mime, size=max(declared, wire_size))
            return
        try:
            body = await response.body()
        except Exception:
            body = b""
        size = len(body)
        log_resource(job, url=req_url, status=status, mime=mime, size=size)
        if not body:
            return
        try:
            server_addr = await response.server_addr()
            peer_ip = server_addr.get("ipAddress") if server_addr else None
            if not peer_ip or not _is_public_ip(peer_ip):
                blocked_resources += 1
                return
        except Exception:
            blocked_resources += 1
            return
        if size > MAX_RESOURCE_BYTES or total_bytes + size > MAX_TOTAL_RESOURCE_BYTES:
            blocked_resources += 1
            return
        digest = hashlib.sha256(body).hexdigest()[:16]
        filename = digest + _ext_for(ctype, req_url)
        if filename not in resource_bodies:
            resource_bodies[filename] = (body, (ctype or "application/octet-stream").split(";")[0])
            total_bytes += size
        resource_map[req_url] = filename
        try:
            request_url = response.request.url
            if request_url != req_url:
                resource_map[request_url] = filename
        except Exception:
            pass

    try:
        await context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        await context.route("**/*", on_route)
        page = await context.new_page()
        page.on("response", on_response)
        log_resource(job, url=url, status=0, mime="navigation", size=0)
        response = await _goto_article(
            page, url, bounce_origin, on_bounce_landed=_mark_bounce_landed
        )
        http_status = response.status if response else None
        await _require_public_page_url(page)
        await _reject_private_navigation_peer(response)
        await _settle_page(page)
        final_url = page.url
        await _require_public_page_url(page)
        title = await page.title()
        html = await page.content()
        article = extract_article(html, final_url)
    except PlaywrightTimeout as exc:
        await context.close()
        raise RuntimeError(f"Timed out loading {url}") from exc
    except BaseException:
        await context.close()
        raise

    return _Visit(
        html=html,
        article=article,
        final_url=final_url,
        title=title,
        http_status=http_status,
        resource_map=resource_map,
        resource_bodies=resource_bodies,
        page=page,
        context=context,
        bounce_origin=bounce_origin,
        blocked_resources=blocked_resources,
    )


class QueueFull(Exception):
    """Too many captures are already waiting; try again shortly."""


def in_flight_job(url: str, *, same_url_only: bool = False) -> dict | None:
    """A queued or capturing job for this article.

    ``same_url_only`` matches the capture URL, not the article match key.
    Gift saves need that. The match key drops the gift token, so a paywall
    capture of the canonical article would otherwise count as this job.
    """
    if same_url_only:
        want = normalize_url(url)
        for job in jobs.values():
            if job["status"] not in {"queued", "capturing"}:
                continue
            if normalize_url(job["url"]) == want:
                return job
        return None
    key = article_match_key(url)
    if not key:
        return None
    for job in jobs.values():
        if job["status"] not in {"queued", "capturing"}:
            continue
        if key in (article_match_key(job["url"]), article_match_key(job.get("final_url"))):
            return job
    return None


def _should_referrer_retry(job: dict, article: dict) -> bool:
    """Whether a short capture should be retried from an allowlisted referrer.

    A gift save sets ``skip_referrer_bounce``. Those retries are extra anonymous
    visits and can spend a gift link's redemptions. The signed-in browser
    fallback is the better second try.
    """
    return bool(article.get("paywalled")) and not job.get("skip_referrer_bounce")


def note_skip_referrer_bounce(job_id: str) -> None:
    """A gift save joined this job. Leave referrer-bounce retries off.

    A later ordinary save does not clear the flag.
    """
    job = jobs.get(job_id)
    if job is not None:
        job["skip_referrer_bounce"] = True


def enqueue_capture(
    url: str,
    url_normalized: str,
    *,
    skip_referrer_bounce: bool = False,
) -> str:
    """Create a snapshot row and queue its capture; returns the job (= snapshot) id.

    Synchronous on purpose: the in-flight check and the enqueue cannot be split
    by another request. A URL already queued or capturing returns that job's id
    instead of a second capture. Raises QueueFull past MAX_QUEUED_JOBS waiting.

    ``skip_referrer_bounce`` is set only by a gift-candidate save. It is not read
    from the request body. Joining an in-flight job sets the flag on that job
    and never clears a flag a gift save already set. A gift save joins only a
    job that is already capturing that same unlock URL. Joining by article
    match key would reuse a canonical paywall capture, never fetch the gift,
    and turn off that capture's referrer retries.
    """
    assert job_queue is not None
    existing = in_flight_job(url, same_url_only=skip_referrer_bounce)
    if existing:
        if skip_referrer_bounce:
            existing["skip_referrer_bounce"] = True
        return existing["id"]
    if job_queue.qsize() >= MAX_QUEUED_JOBS:
        raise QueueFull
    if db.readonly_library():
        from .library_import import allocate_dell_id, scratch_contains

        scratch_taken = scratch_contains(db.scratch_dir())

        def _taken(candidate: str) -> bool:
            return scratch_taken(candidate) or db.job_id_taken(candidate)

        sid = allocate_dell_id(db.DATA_DIR, scratch_has=_taken)
    else:
        sid = db.allocate_id()
    db.begin_capture(sid, url, url_normalized)
    job = {
        "id": sid,
        "snapshot_id": sid,
        "url": url,
        "status": "queued",
        "resources": [],
        "error": None,
        "title": None,
        "final_url": None,
        "capture_stats": empty_capture_stats(),
    }
    if skip_referrer_bounce:
        job["skip_referrer_bounce"] = True
    jobs[sid] = job
    job_queue.put_nowait(sid)
    return sid


async def worker() -> None:
    assert job_queue is not None
    while True:
        job_id = await job_queue.get()
        try:
            await run_job(job_id)
        except Exception as exc:
            from .library_import import UnconfirmedPush

            job = jobs.get(job_id)
            # Exception messages can include publisher URLs or HTTP headers.
            # Keep the useful stack and type without logging those payloads.
            logger.error(
                "Capture failed snapshot=%s (%s)\n%s",
                job.get("snapshot_id") if job else job_id,
                type(exc).__name__,
                "".join(traceback.format_tb(exc.__traceback__)),
            )
            if job:
                started = job.pop("_capture_started", None)
                if started is not None:
                    stats = job.setdefault("capture_stats", empty_capture_stats())
                    stats["duration_ms"] = _elapsed_ms(started)
                job["status"] = "unconfirmed" if isinstance(exc, UnconfirmedPush) else "failed"
                job["error"] = str(exc)
                db.fail_capture(
                    job["id"],
                    job.get("snapshot_id") or job["id"],
                    str(exc)[:500],
                    keep_scratch=isinstance(exc, UnconfirmedPush),
                )
        finally:
            job_queue.task_done()


async def run_job(job_id: str) -> None:
    job = jobs[job_id]
    sid = job["snapshot_id"]
    url = job["url"]
    started = time.perf_counter()
    job["_capture_started"] = started
    job["capture_stats"] = empty_capture_stats()
    job["status"] = "capturing"
    db.mark_capture(sid, status="capturing")

    folder = db.capture_folder(sid)
    res_dir = folder / "res"
    folder.mkdir(parents=True, exist_ok=True)
    res_dir.mkdir(parents=True, exist_ok=True)

    visit: _Visit | None = None
    retried = False

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=CHROMIUM_ARGS,
        )
        try:
            visit = await _capture_visit(browser, job, url)
            job["final_url"] = visit.final_url
            job["capture_stats"] = _capture_stats(visit, _elapsed_ms(started))
            article = visit.article
            crawler_html = await fetch_crawler_html(visit.final_url or url)
            if crawler_html:
                crawler_article = extract_article(crawler_html, visit.final_url or url)
                article = _merge_crawler_article(article, crawler_article)
                visit.article = article

            if _should_referrer_retry(job, article):
                for origin in bounce_origins_for(url, visit.final_url):
                    retried = True
                    try:
                        attempt = await _capture_visit(
                            browser, job, url, bounce_origin=origin
                        )
                    except Exception as exc:
                        logger.warning(
                            "Referrer retry failed snapshot=%s origin=%s (%s)",
                            sid,
                            origin,
                            type(exc).__name__,
                        )
                        continue
                    if _richer_article(attempt.article, visit.article):
                        await visit.close()
                        visit = attempt
                    else:
                        await attempt.close()
                    if not visit.article.get("paywalled"):
                        break

            job["final_url"] = visit.final_url
            job["capture_stats"] = _capture_stats(visit, _elapsed_ms(started))
            article = visit.article
            if retried:
                article["referrer_retried"] = True
            html = visit.html
            final_url = visit.final_url
            title = visit.title
            http_status = visit.http_status
            resource_map = visit.resource_map
            resource_bodies = visit.resource_bodies
            bounce_used = visit.bounce_origin
            reader = build_reader_html(article, url)
            try:
                if article.get("paywalled"):
                    # The reader is rebuilt from page markup, so it is rendered
                    # in an offline, script-free context, never in the visit.
                    screenshot = await render_reader_jpeg(browser, reader)
                else:
                    screenshot = await visit.page.screenshot(full_page=True, type="jpeg", quality=82)
            except Exception:
                screenshot = await visit.page.screenshot(full_page=False, type="jpeg", quality=82)
        finally:
            if visit is not None:
                await visit.close()
            await browser.close()

    saved_bytes = 0
    for filename, (body, _ctype) in resource_bodies.items():
        target = res_dir / filename
        if filename.endswith(".css"):
            css_url = next((u for u, n in resource_map.items() if n == filename), final_url)
            try:
                text = body.decode("utf-8", errors="replace")
                text = await asyncio.to_thread(rewrite_css, text, css_url, resource_map, sid)
                saved_bytes += target.write_bytes(text.encode("utf-8"))
                continue
            except Exception:
                pass
        saved_bytes += target.write_bytes(body)

    frozen = await asyncio.to_thread(freeze_html, html, final_url, resource_map, sid)

    (folder / "page.html").write_text(frozen, encoding="utf-8")
    (folder / "reader.html").write_text(reader, encoding="utf-8")
    (folder / "article.html").write_text(article.get("article_html") or "", encoding="utf-8")
    (folder / "article.txt").write_text(article.get("article_text") or "", encoding="utf-8")
    (folder / "screenshot.jpg").write_bytes(screenshot)

    try:
        im = Image.open(io.BytesIO(screenshot))
        im.thumbnail((480, 360))
        im.convert("RGB").save(folder / "thumb.jpg", "JPEG", quality=70)
    except Exception:
        pass

    capture_stats = _capture_stats(visit, _elapsed_ms(started))
    capture_stats["bytes_saved"] = saved_bytes
    job["capture_stats"] = capture_stats
    job["final_url"] = final_url

    meta = {
        "id": sid,
        "url": url,
        "final_url": final_url,
        "http_status": http_status,
        "title": article.get("title") or title,
        "site_name": article.get("site_name"),
        "author": article.get("author"),
        "published_at": article.get("published_at"),
        "description": article.get("description"),
        "word_count": article.get("word_count"),
        "dek": article.get("dek"),
        "author_image": article.get("author_image"),
        "paywalled": article.get("paywalled"),
        "referrer_retried": bool(retried),
        "referrer_bounce": bounce_used,
        "resources": resource_map,
        "capture_stats": capture_stats,
        "created_at": db.now_iso(),
    }
    db.write_json(folder / "meta.json", meta)
    # extract_article always sets paywalled (app/extract.py). Default mode
    # keeps the previous `1 if flag else 0` rule. Ingest mode fills a missing
    # flag from the word count before the push.
    if db.readonly_library():
        stored_paywalled = 1 if db.paywalled_bool(meta.get("paywalled"), meta.get("word_count")) else 0
    else:
        stored_paywalled = 1 if meta.get("paywalled") else 0
    db.mark_capture(
        sid,
        final_url=final_url,
        title=meta["title"],
        site_name=meta["site_name"],
        author=meta["author"],
        published_at=meta["published_at"],
        description=meta["description"],
        http_status=http_status,
        word_count=meta["word_count"],
        paywalled=stored_paywalled,
        status="complete",
        error=None,
    )
    if db.readonly_library():

        def _track(active: str, bound=job) -> None:
            bound["snapshot_id"] = active
            try:
                db.update_job(bound["id"], snapshot_id=active)
            except Exception as exc:
                logger.error("job id for %s failed (%s)", bound["id"], type(exc).__name__)

        final = await asyncio.to_thread(db.publish_capture, sid, on_id=_track)
        job["snapshot_id"] = final
        try:
            db.finish_job(job["id"], final)
        except Exception:
            try:
                db.finish_job(job["id"], final)
            except Exception as exc:
                logger.error("job record for %s failed (%s)", job["id"], type(exc).__name__)
        for gone in {sid, final}:
            try:
                db.discard_scratch(gone)
            except Exception as exc:
                logger.error("scratch cleanup for %s failed (%s)", gone, type(exc).__name__)
    job["status"] = "complete"
    job["title"] = meta["title"]
    job.pop("_capture_started", None)
    if not db.readonly_library():
        # The screenshot is already in snaps/<id>/. Push now; hourly backfill
        # catches a Dell-PLX that was down. No-op until AMBER_INGEST_URL is set.
        from .library_push import schedule_library_push

        schedule_library_push(sid)


async def fetch_document(url: str, *, skip_referrer_bounce: bool = False) -> dict:
    """Capture one public page the way /save does, without writing a snapshot.

    Validates the URL, loads it in Chromium, and applies the same crawler merge
    and referrer bounce as a save. Raises ValueError when the URL is rejected
    as local or private, and RuntimeError when a redirect lands on one.
    `skip_referrer_bounce` is for a gift or unlock URL, matching a gift save.
    """
    url = await asyncio.to_thread(validate_public_http_url, url)
    job = {
        "id": "recapture",
        "snapshot_id": "recapture",
        "url": url,
        "status": "capturing",
        "resources": [],
        "error": None,
        "title": None,
        "final_url": None,
        "capture_stats": empty_capture_stats(),
        "skip_referrer_bounce": skip_referrer_bounce,
    }
    started = time.perf_counter()
    visit: _Visit | None = None
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=CHROMIUM_ARGS)
        try:
            visit = await _capture_visit(browser, job, url)
            job["final_url"] = visit.final_url
            article = visit.article
            crawler_html = await fetch_crawler_html(visit.final_url or url)
            if crawler_html:
                crawler_article = extract_article(crawler_html, visit.final_url or url)
                article = _merge_crawler_article(article, crawler_article)
                visit.article = article
            if _should_referrer_retry(job, article):
                for origin in bounce_origins_for(url, visit.final_url):
                    try:
                        attempt = await _capture_visit(
                            browser, job, url, bounce_origin=origin
                        )
                    except Exception as exc:
                        logger.warning(
                            "Referrer retry failed recapture origin=%s (%s)",
                            origin,
                            type(exc).__name__,
                        )
                        continue
                    if _richer_article(attempt.article, visit.article):
                        await visit.close()
                        visit = attempt
                    else:
                        await attempt.close()
                    if not visit.article.get("paywalled"):
                        break
            article = visit.article
            screenshot = None
            try:
                screenshot = await visit.page.screenshot(
                    full_page=True, type="jpeg", quality=82
                )
            except Exception:
                screenshot = None
            return {
                "html": visit.html,
                "article": article,
                "final_url": visit.final_url,
                "title": article.get("title") or visit.title,
                "http_status": visit.http_status,
                "screenshot": screenshot,
                "duration_ms": _elapsed_ms(started),
                "resource_map": dict(visit.resource_map),
                "resource_bodies": dict(visit.resource_bodies),
            }
        finally:
            if visit is not None:
                await visit.close()
            await browser.close()
