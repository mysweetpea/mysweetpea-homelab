"""Open WebUI external web loader backed by Scrapling.

OWUI batches up to 20 URLs per POST as {"urls": [...]} and expects a JSON
array of {"page_content", "metadata"} documents back. Failures are dropped
(OWUI logs the missing document) so one bad URL cannot kill the batch.

Two-tier fetch: a plain HTTP fetch (Scrapling Fetcher, browser impersonation)
answers static pages in <1s; the headless browser (StealthyFetcher) is kept
only as a fallback for JS-heavy / challenged pages, capped to BROWSER_WORKERS
concurrent browsers. Results are cached in-process for CACHE_TTL_S so the
same URL across search steps is fetched once.
"""
import ipaddress
import json
import os
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from scrapling.fetchers import Fetcher, StealthyFetcher

WORKERS = int(os.environ.get("WORKERS", "4"))
BROWSER_WORKERS = int(os.environ.get("BROWSER_WORKERS", "2"))
TIMEOUT_MS = int(os.environ.get("TIMEOUT_MS", "25000"))
FAST_TIMEOUT_S = float(os.environ.get("FAST_TIMEOUT_S", "10"))
CACHE_TTL_S = int(os.environ.get("CACHE_TTL_S", "900"))
CACHE_MAX = int(os.environ.get("CACHE_MAX", "256"))
MAX_URLS = 20
CHALLENGE_MARKERS = (
    "just a moment",
    "performing security verification",
    "checking your browser",
    "attention required",
)

_BROWSER_SLOTS = threading.BoundedSemaphore(BROWSER_WORKERS)
_CACHE = {}
_CACHE_LOCK = threading.Lock()


def allowed(url):
    """http(s) only, and no private/loopback/link-local targets (SSRF guard)."""
    p = urlparse(url or "")
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    try:
        infos = socket.getaddrinfo(p.hostname, None)
    except OSError:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
            return False
    return True
    # ponytail: resolve-then-fetch leaves a small DNS-rebinding window; pin the
    # resolved IP if this ever serves callers outside the private namespace.


def _extract(page):
    md = getattr(page, "markdown", None)
    md = md() if callable(md) else md
    text = md if isinstance(md, str) and md.strip() else (page.get_all_text() or "")
    return text or ""


def _challenged(text):
    return any(m in text[:400].lower() for m in CHALLENGE_MARKERS)


def _cache_get(url):
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(url)
        if hit and hit[0] > now:
            return hit[1]
        if hit:
            _CACHE.pop(url, None)
    return None


def _cache_put(url, doc):
    with _CACHE_LOCK:
        if len(_CACHE) >= CACHE_MAX:
            for k in sorted(_CACHE, key=lambda k: _CACHE[k][0])[: max(1, CACHE_MAX // 8)]:
                _CACHE.pop(k, None)
        _CACHE[url] = (time.time() + CACHE_TTL_S, doc)


def _fast(url):
    """Plain HTTP fetch with browser-like headers; <1s for article pages.

    Returns ("ok", doc), ("drop", None) for hard 404/410 (no browser retry),
    or ("browser", None) when the headless fallback should try.
    """
    t = time.time()
    try:
        page = Fetcher.get(url, timeout=FAST_TIMEOUT_S, follow_redirects=True)
        status = getattr(page, "status", 200)
        text = _extract(page)
        if status in (404, 410):
            sys.stderr.write("fast %d %s (dropped, no browser retry)\n" % (status, url[:90]))
            return "drop", None
        if status >= 400 or len(text) < 150 or _challenged(text):
            return "browser", None
        sys.stderr.write("fast ok %s %.2fs %d chars\n" % (url[:90], time.time() - t, len(text)))
        return "ok", {"page_content": text, "metadata": {"source": url}}
    except Exception as exc:  # noqa: BLE001 - fall back to the browser
        sys.stderr.write("fast failed %s: %s\n" % (url[:90], str(exc)[:160]))
        return "browser", None


def _browser(url):
    # ponytail: one retry on a CF interstitial; full turnstile solving takes
    # ~190s, so we drop the page instead of burning the search request.
    for attempt in (0, 1):
        try:
            page = StealthyFetcher.fetch(
                url,
                headless=True,
                network_idle=True,
                wait=1000,
                timeout=TIMEOUT_MS,
                extra_flags=["--no-sandbox"],
            )
            text = _extract(page)
            if _challenged(text):
                sys.stderr.write("challenge page %s (attempt %d)\n" % (url, attempt))
                if attempt == 0:
                    time.sleep(1)
                    continue
                return None
            if not text.strip():
                return None
            return {"page_content": text, "metadata": {"source": url}}
        except Exception as exc:  # noqa: BLE001 - one bad URL must not kill the batch
            sys.stderr.write("scrape failed %s: %s\n" % (url, str(exc)[:200]))
            if attempt == 0:
                time.sleep(1)
                continue
            return None
    return None


def scrape(url):
    if not allowed(url):
        sys.stderr.write("blocked url: %s\n" % url)
        return None
    cached = _cache_get(url)
    if cached:
        return cached
    mode, doc = _fast(url)
    if mode == "browser":
        with _BROWSER_SLOTS:
            doc = _browser(url)
    if doc:
        _cache_put(url, doc)
    return doc


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send(200, {"ok": True})

    def do_POST(self):
        path = self.path.rstrip("/")
        if path not in ("", "/scrape", "/v1/scrape", "/v2/scrape"):
            return self._send(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, TypeError):
            return self._send(400, {"error": "bad request"})
        if "url" in req and "urls" not in req:
            # Firecrawl-compatible single scrape (OWUI firecrawl engine, Hermes).
            url = req.get("url")
            doc = scrape(url) if isinstance(url, str) else None
            if not doc:
                return self._send(500, {"success": False, "error": "scrape failed"})
            return self._send(200, {"success": True, "data": {
                "markdown": doc["page_content"],
                "metadata": {"sourceURL": url, "url": url},
            }})
        urls = [u for u in (req.get("urls") or []) if isinstance(u, str)][:MAX_URLS]
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            results = [r for r in pool.map(scrape, urls) if r]
        self._send(200, results)

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    sys.stderr.write(
        "scrapling-loader :%d workers=%d browser=%d timeout=%dms fast=%.0fs cache=%ds\n"
        % (port, WORKERS, BROWSER_WORKERS, TIMEOUT_MS, FAST_TIMEOUT_S, CACHE_TTL_S)
    )
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
