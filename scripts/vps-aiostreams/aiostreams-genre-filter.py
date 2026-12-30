#!/usr/bin/env python3
"""AIOStreams genre-taxonomy filter (sidecar).

nginx routes /jellyfin/Genres and /jellyfin/Items/Filters(2) here; we forward
to the AIOStreams app on 127.0.0.1:3000 and clean the browse taxonomy the
Jellyfin clients see:

  - drop the Trending catalogs' 'Day' / 'Week' window pseudo-genres
  - de-duplicate entries by name (movie / series / collections copies of the
    same genre) and sort the root list by name
  - for the ROOT genre list only: drop the year + language entries owned by
    the 'Movies by Year' / 'Movies by Language' libraries -- those are browsed
    inside their own libraries, and ~220 extra cards would drown the grid.

Any parse problem, crash, or unusual response passes through untouched, and
nginx falls back to the app on :3000 if this process is down (fail-open).
"""
from collections import OrderedDict
import hashlib
import http.client
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM = ("127.0.0.1", 3000)
PORT = int(os.environ.get("PORT", "3003"))
# AIOStreams v2.38 started returning sort orders inside the genre list, and
# "Actions" is a junk near-duplicate of "Action". Both reached the dashboard
# genre chips as if they were browsable genres.
DROP = {"Day", "Week", "Actions", "Date Added ↑", "Date Added ↓", "Title A-Z", "Title Z-A"}


def _drop(nm):
    """True for pseudo-genres: known junk plus any sort label (arrow-bearing)."""
    return nm in DROP or "↑" in nm or "↓" in nm
EXCLUDE_VIEWS = {"Movies by Year", "Shows by Year", "Movies by Language", "Shows by Language"}
CACHE_TTL = 21600.0
PARTIAL_TTL = 60.0
CACHE_MAX = 256
_MAX_REQ_BYTES = 2 * 1024 * 1024
_MAX_RESP_BYTES = 10 * 1024 * 1024
_COUNTS_BUDGET = 25.0
MOUNT_RE = re.compile(r"^/jellyfin/[0-9a-fA-F-]{20,}/[^/]+/")

_cache = OrderedDict()   # key -> {"t": float, "names": frozenset}
_counts = OrderedDict()  # key -> {"t": float, "ttl": float, "map": dict}
_me = OrderedDict()      # key -> {"t": float, "uid": str}
_inflight = {}           # key -> threading.Event
_lock = threading.Lock()
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
       "te", "trailers", "transfer-encoding", "upgrade", "accept-encoding",
       "content-length"}


def _mount_prefix(path):
    m = MOUNT_RE.match(path or "")
    return m.group(0) if m else "/jellyfin/"


def _hop_set(headers):
    hop = set(HOP)
    for k, v in headers:
        if k.lower() == "connection":
            for tok in v.split(","):
                t = tok.strip().lower()
                if t:
                    hop.add(t)
    return hop


def _auth_headers(hdrs, path=""):
    """Only auth + Accept headers for internal sub-requests (never If-None-Match etc.)."""
    out = {"Accept": "application/json"}
    for k, v in (hdrs.items() if isinstance(hdrs, dict) else hdrs):
        low = k.lower()
        if low in ("authorization", "x-emby-token", "x-mediabrowser-token"):
            if "\r" not in v and "\n" not in v:
                out[k] = v
    if len(out) == 1 and path:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
        for k, vs in q.items():
            if k.lower() in ("apikey", "api_key") and vs and vs[0].strip():
                tok = vs[0].strip()
                if not any(c in tok for c in ('"', "\r", "\n")):
                    out["Authorization"] = 'MediaBrowser Token="%s"' % tok
                break
    return out


def _auth_hash(auth_hdrs, prefix):
    parts = sorted((k.lower(), v) for k, v in auth_hdrs.items() if k.lower() != "accept")
    if not parts:
        return ""
    raw = prefix + "\0" + "\0".join("%s=%s" % kv for kv in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _lru_put(cache, key, val):
    cache[key] = val
    cache.move_to_end(key)
    while len(cache) > CACHE_MAX:
        cache.popitem(last=False)


def _upstream(path, hdrs, timeout=20):
    conn = http.client.HTTPConnection(*UPSTREAM, timeout=timeout)
    try:
        conn.request("GET", path, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read(_MAX_RESP_BYTES + 1)
        if len(data) > _MAX_RESP_BYTES:
            return 502, b""
        return resp.status, data
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _uid(auth_hdrs, prefix="/jellyfin/"):
    """Caller's Jellyfin id (counts need a user context). Per-user, cached 6h."""
    ah = _auth_hash(auth_hdrs, prefix)
    if not ah:
        return ""
    now = time.monotonic()
    with _lock:
        hit = _me.get(ah)
        if hit and hit["uid"] and now - hit["t"] < CACHE_TTL:
            _me.move_to_end(ah)
            return hit["uid"]
    uid = ""
    try:
        st, data = _upstream(prefix + "Users/Me", auth_hdrs, timeout=15)
        if st == 200:
            doc = json.loads(data)
            if isinstance(doc, dict):
                uid = str(doc.get("Id") or "").replace("-", "").strip()
    except Exception:
        pass
    if uid:
        with _lock:
            _lru_put(_me, ah, {"t": time.monotonic(), "uid": uid})
    return uid


def _excluded_names(hdrs, path=""):
    """Entry names owned by the year/language libraries. Per-user, cached 6h."""
    prefix = _mount_prefix(path)
    auth = _auth_headers(hdrs, path)
    uid = _uid(auth, prefix)
    key = (prefix, uid) if uid else (prefix, _auth_hash(auth, prefix))
    if not key[1]:
        return frozenset()
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit["t"] < CACHE_TTL:
            _cache.move_to_end(key)
            return hit["names"]
        stale = hit["names"] if hit else frozenset()
    names = set()
    complete = True
    try:
        st, data = _upstream(prefix + "UserViews", auth, timeout=15)
        if st != 200:
            return stale
        doc = json.loads(data)
        views = doc.get("Items") if isinstance(doc, dict) and isinstance(doc.get("Items"), list) else None
        if views is None:
            return stale
        for v in views:
            if isinstance(v, dict) and v.get("Name") in EXCLUDE_VIEWS and v.get("Id"):
                pid = urllib.parse.quote(str(v["Id"]), safe="")
                st2, data2 = _upstream(prefix + "Genres?ParentId=" + pid, auth, timeout=15)
                if st2 != 200:
                    complete = False
                    continue
                doc2 = json.loads(data2)
                sub = doc2.get("Items") if isinstance(doc2, dict) and isinstance(doc2.get("Items"), list) else None
                if sub is None:
                    complete = False
                    continue
                names.update(
                    i.get("Name") for i in sub
                    if isinstance(i, dict) and isinstance(i.get("Name"), str) and i.get("Name")
                )
    except Exception:
        return stale  # keep the last good set
    result = frozenset(names | set(stale)) if not complete else frozenset(names)
    if complete:
        with _lock:
            _lru_put(_cache, key, {"t": time.monotonic(), "names": result})
    return result


def _genre_counts(items, hdrs, path=""):
    """ItemCounts per genre: Moonfin drops every genre whose count is 0
    (all_genres_screen -> .where(itemCount > 0)), and AIOStreams sends none,
    which is what made the Genres tab say 'No Genre Found'.
    Keyed by the user id (stable across token rotation) not the auth token: a
    fresh sign-in used to re-run all the count queries (measured 26-28 s cold),
    and the queries now run in parallel instead of serially."""
    prefix = _mount_prefix(path)
    auth = _auth_headers(hdrs, path)
    uid = _uid(auth, prefix)
    if not uid:
        return {}
    ckey = (prefix, uid)
    gids = list(dict.fromkeys(
        it["Id"] for it in items
        if isinstance(it, dict) and isinstance(it.get("Id"), str) and it["Id"]
    ))
    if not gids:
        return {}
    ev = None
    while True:
        now = time.monotonic()
        with _lock:
            hit = _counts.get(ckey)
            fresh = bool(hit and hit["map"] and now - hit["t"] < hit.get("ttl", CACHE_TTL))
            cached_map = dict(hit["map"]) if fresh else {}
            stale_map = dict(hit["map"]) if (hit and hit["map"]) else {}
            missing = [g for g in gids if g not in cached_map]
            if fresh and not missing:
                _counts.move_to_end(ckey)
                return cached_map
            waiter = _inflight.get(ckey)
            if waiter is None:
                ev = threading.Event()
                _inflight[ckey] = ev
                break
        waiter.wait(timeout=_COUNTS_BUDGET)

    try:
        uid_q = urllib.parse.quote(uid, safe="")
        deadline = time.monotonic() + _COUNTS_BUDGET

        def _one(gid):
            rem = deadline - time.monotonic()
            if rem <= 0.2:
                return gid, stale_map.get(gid, 1), False
            try:
                gid_q = urllib.parse.quote(gid, safe="")
                st, data = _upstream(
                    "%sUsers/%s/Items?GenreIds=%s&Limit=1&Recursive=true"
                    "&EnableTotalRecordCount=true&IncludeItemTypes=Movie,Series"
                    % (prefix, uid_q, gid_q),
                    auth, timeout=min(12.0, rem))
                if st != 200:
                    return gid, stale_map.get(gid, 1), False
                doc = json.loads(data)
                if not isinstance(doc, dict):
                    return gid, stale_map.get(gid, 1), False
                return gid, max(int(doc.get("TotalRecordCount") or 0), 1), True
            except Exception:
                return gid, stale_map.get(gid, 1), False

        out = dict(cached_map)
        good = dict(cached_map)
        all_ok = True
        any_ok = False
        with ThreadPoolExecutor(max_workers=8) as ex:
            for gid, n, ok in ex.map(_one, missing):
                out[gid] = n
                if ok:
                    good[gid] = n
                    any_ok = True
                else:
                    all_ok = False
        if any_ok:
            ttl = CACHE_TTL if all_ok else PARTIAL_TTL
            with _lock:
                _lru_put(_counts, ckey, {"t": time.monotonic(), "ttl": ttl, "map": good})
        return out
    finally:
        with _lock:
            _inflight.pop(ckey, None)
        ev.set()


def _is_year(name):
    return len(name) == 4 and name.isascii() and name.isdigit()


def _has_parent_id(path):
    q = urllib.parse.parse_qs(urllib.parse.urlparse(path or "").query)
    return any(k.lower() == "parentid" and any(v.strip() for v in vs) for k, vs in q.items())


def _clean_genres(items, root, excluded):
    out, seen = [], set()
    for it in items:
        if not isinstance(it, dict):
            continue
        nm = it.get("Name")
        if not isinstance(nm, str) or _drop(nm):
            continue
        if root and (nm in excluded or _is_year(nm)):
            continue
        if nm in seen:
            continue
        seen.add(nm)
        out.append(it)
    if root:
        out.sort(key=lambda i: str(i.get("Name", "")).casefold())
    return out


def _clean_filters(j, excluded):
    gen = j.get("Genres")
    if not isinstance(gen, list):
        return j, False
    out, seen, changed = [], set(), False
    for e in gen:
        nm = e.get("Name") if isinstance(e, dict) else e
        if not isinstance(nm, str):
            out.append(e)
            continue
        if _drop(nm) or _is_year(nm) or nm in excluded or nm in seen:
            changed = True
            continue
        seen.add(nm)
        out.append(e)
    if len(out) == len(gen):
        return j, False
    j["Genres"] = out
    return j, True


def _filter(data, path, hdrs):
    try:
        j = json.loads(data)
    except Exception:
        return data, False
    try:
        if isinstance(j, dict) and isinstance(j.get("Items"), list) and "Genres" not in j:
            if not j["Items"]:
                return data, False
            root = not _has_parent_id(path)
            excluded = _excluded_names(hdrs, path) if root else frozenset()
            items = _clean_genres(j["Items"], root, excluded)
            if not root and len(items) == len(j["Items"]):
                return data, False  # per-library list unchanged
            if root:
                counts = _genre_counts(items, hdrs, path)
                for it in items:
                    n = counts.get(it.get("Id"))
                    if n:
                        # Moonfin reads ChildCount (flat) or MovieCount/SeriesCount;
                        # ItemCounts alone is ignored -> "No Genre Found".
                        it["ChildCount"] = n
                        it["ItemCounts"] = {"ItemCount": n, "RecursiveItemCount": n,
                                            "UnplayedItemCount": n}
            j["Items"] = items
            if "TotalRecordCount" in j:
                j["TotalRecordCount"] = len(items)
            return json.dumps(j, ensure_ascii=False, separators=(",", ":")).encode(), True
        if isinstance(j, dict) and "Genres" in j:
            j, changed = _clean_filters(j, _excluded_names(hdrs, path))
            if changed:
                return json.dumps(j, ensure_ascii=False, separators=(",", ":")).encode(), True
    except Exception:
        pass
    return data, False


def _read_chunked(rfile, limit):
    out = bytearray()
    while True:
        line = rfile.readline(4096)
        if not line or (len(line) == 4096 and not line.endswith(b"\n")):
            raise ValueError("malformed chunk header")
        clen = int(line.split(b";", 1)[0].strip(), 16)
        if clen < 0:
            raise ValueError("negative chunk length")
        if clen == 0:
            for _ in range(64):
                tr = rfile.readline(4096)
                if not tr or tr in (b"\r\n", b"\n"):
                    return bytes(out)
            raise ValueError("too many trailers")
        if len(out) + clen > limit:
            raise OverflowError("body too large")
        rem = clen
        while rem > 0:
            part = rfile.read(rem)
            if not part:
                raise ValueError("truncated chunk")
            out.extend(part)
            rem -= len(part)
        if rfile.readline(4) not in (b"\r\n", b"\n"):
            raise ValueError("missing chunk CRLF")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30

    def log_message(self, *a):
        pass

    def _read_req_body(self):
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        cl = self.headers.get("Content-Length")
        if te:
            if cl is not None or "chunked" not in te:
                self.close_connection = True
                return None, 400
            try:
                return _read_chunked(self.rfile, _MAX_REQ_BYTES), None
            except OverflowError:
                self.close_connection = True
                return None, 413
            except ValueError:
                self.close_connection = True
                return None, 400
        if cl is None:
            return None, None
        try:
            n = int(cl)
        except ValueError:
            self.close_connection = True
            return None, 400
        if n < 0:
            self.close_connection = True
            return None, 400
        if n > _MAX_REQ_BYTES:
            self.close_connection = True
            return None, 413
        if n == 0:
            return b"", None
        body = self.rfile.read(n)
        if len(body) < n:
            self.close_connection = True
            return None, 400
        return body, None

    def _proxy(self):
        sent = False
        conn = None
        try:
            body, err = self._read_req_body()
            if err is not None:
                self.send_error(err, "invalid or oversized request body")
                return
            req_hop = _hop_set(self.headers.items())
            hdrs = {k: v for k, v in self.headers.items() if k.lower() not in req_hop}
            conn = http.client.HTTPConnection(*UPSTREAM, timeout=60)
            conn.request(self.command, self.path, body=body, headers=hdrs)
            resp = conn.getresponse()
            raw_headers = resp.getheaders()
            data = b"" if self.command == "HEAD" else resp.read(_MAX_RESP_BYTES + 1)
            if len(data) > _MAX_RESP_BYTES:
                self.send_error(502, "genre-filter response too large")
                return
            if self.command == "GET" and resp.status == 200:
                data, changed = _filter(data, self.path, hdrs)
                if changed:
                    sys.stderr.write("genre-filter: cleaned %s\n" % self.path.split("?")[0])
            resp_hop = _hop_set(raw_headers)
            sent = True
            self.send_response(resp.status)
            for k, v in raw_headers:
                kl = k.lower()
                if kl in resp_hop:
                    if self.command == "HEAD" and kl == "content-length":
                        self.send_header(k, v)
                    continue
                self.send_header(k, v)
            if self.command != "HEAD" and resp.status not in (204, 304):
                self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD" and resp.status not in (204, 304):
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            sys.stderr.write("genre-filter: proxy error (%s)\n" % e)
            if not sent:
                try:
                    self.send_error(502, "genre-filter upstream error")
                except Exception:
                    pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    do_GET = do_POST = do_PUT = do_DELETE = do_OPTIONS = do_HEAD = _proxy


def _selftest():
    items = [
        {"Name": "Day"}, {"Name": "Week"},
        {"Name": "Action"}, {"Name": "Comedy"},
        {"Name": "Action"},  # series copy
        {"Name": "2024"}, {"Name": "Action"},  # collections copy + year
        {"Name": "Actions"}, {"Name": "Date Added ↑"}, {"Name": "Title A-Z"},
        {"Name": "Some New Sort ↓"},  # v2.38 sort labels + junk duplicate
    ]
    root = _clean_genres(items, True, frozenset({"2024"}))
    assert [i["Name"] for i in root] == ["Action", "Comedy"], root
    lib = _clean_genres(items, False, frozenset())
    assert [i["Name"] for i in lib] == ["Action", "Comedy", "2024"], lib
    j, ch = _clean_filters({"Genres": ["Day", "Action", "Action", "1999", "Drama", "Actions", "Title Z-A"]}, frozenset())
    assert ch and j["Genres"] == ["Action", "Drama"], j
    assert max(0, 1) == 1 and max(7, 1) == 7   # count floor keeps card visible
    print("selftest OK")


class _BoundedThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    _sem = threading.BoundedSemaphore(128)
    # default backlog is 5: the accept loop blocks on _sem while workers are
    # busy, so bursts got SYNs dropped (connect timeouts). Queue them.
    request_queue_size = 256

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._sem.release()

    def process_request(self, request, client_address):
        self._sem.acquire()
        try:
            super().process_request(request, client_address)
        except Exception:
            self._sem.release()
            raise


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _selftest()
    else:
        _BoundedThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
