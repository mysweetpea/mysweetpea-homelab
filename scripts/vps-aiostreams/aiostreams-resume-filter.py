#!/usr/bin/env python3
"""AIOStreams Continue-Watching dedupe (sidecar).

nginx routes .../UserItems/Resume and .../Users/<uid>/Items/Resume here.
/UserItems/Resume is sorted by LastPlayedDate descending, and a show with
several partially-watched episodes lists EVERY one of them - which makes the
merged "Continue Watching & Next Up" home row repeat the same show 2-3 times.
We keep only the FIRST entry per series (== the most recently watched episode),
so each show gets exactly one card.

Only Episode-type items are grouped (key: SeriesId, else SeriesName, else Id);
everything else keeps its unique Id (movies/songs are never collapsed). Any
parse problem, crash, or unusual response passes through untouched, and nginx
falls back to the app on :3000 when this process is down (fail-open).
"""
import http.client
import json
import os
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import aios_enrich

UPSTREAM = ("127.0.0.1", 3000)
PORT = int(os.environ.get("PORT", "3005"))
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
       "te", "trailers", "transfer-encoding", "upgrade", "accept-encoding",
       "content-length"}
_MAX_UPSTREAM_BYTES = 10 * 1024 * 1024


def _hop_set(headers):
    hop = set(HOP)
    for k, v in headers:
        if k.lower() == "connection":
            for tok in v.split(","):
                t = tok.strip().lower()
                if t:
                    hop.add(t)
    return hop


def _extract_auth(headers, path):
    auth = headers.get("Authorization") or ""
    if auth:
        return auth
    tok = (headers.get("X-Emby-Token") or headers.get("X-MediaBrowser-Token") or "").strip()
    if not tok:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(path or "").query)
        for k, vs in q.items():
            if k.lower() in ("apikey", "api_key") and vs and vs[0].strip():
                tok = vs[0].strip()
                break
    if not tok or any(c in tok for c in ('"', "\r", "\n")):
        return ""
    return 'MediaBrowser Token="%s"' % tok


def _overfetch_path(path):
    """When StartIndex==0 and Limit is small, over-fetch so dedupe still fills Limit."""
    parts = urllib.parse.urlsplit(path or "")
    pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    orig_limit = None
    start_idx = 0
    for k, v in pairs:
        low = k.lower()
        if low == "limit" and v.isascii() and v.isdigit():
            orig_limit = int(v)
        elif low == "startindex" and v.isascii() and v.isdigit():
            start_idx = int(v)
    if orig_limit is None or orig_limit <= 0 or orig_limit >= 200 or start_idx != 0:
        return path, None
    fetch_limit = min(max(orig_limit * 3, orig_limit + 20), 200)
    new_pairs = [(k, str(fetch_limit) if k.lower() == "limit" else v) for k, v in pairs]
    new_path = urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(new_pairs), parts.fragment))
    return new_path, orig_limit


def _dedupe(items):
    out, seen = [], set()
    for it in items:
        key = None
        if isinstance(it, dict):
            # Resume can include a finished episode that still carries progress ticks.
            # Leaving it in makes the merged Continue Watching row show the series
            # twice (old played episode + next unplayed one).
            ud = it.get("UserData")
            if isinstance(ud, dict) and ud.get("Played") is True:
                continue
            if (it.get("Type") or "") == "Episode":
                sid, sname, iid = it.get("SeriesId"), it.get("SeriesName"), it.get("Id")
                if isinstance(sid, str) and sid.strip():
                    key = ("ep_id", sid.strip())
                elif isinstance(sname, str) and sname.strip():
                    key = ("ep_name", sname.strip().casefold())
                elif isinstance(iid, str) and iid.strip():
                    key = ("item", iid.strip())
            else:
                iid = it.get("Id")
                if isinstance(iid, str) and iid.strip():
                    key = ("item", iid.strip())
        if key is not None:
            if key in seen:
                continue
            seen.add(key)
        out.append(it)
    return out


def _filter(data, path="", auth="", limit=None):
    """Resume payload -> deduped + hydrated payload. Returns (bytes, changed)."""
    try:
        j = json.loads(data)
    except Exception:
        return data, False
    if not (isinstance(j, dict) and isinstance(j.get("Items"), list) and j["Items"]):
        return data, False
    changed = False
    try:
        items = _dedupe(j["Items"])
        if limit is not None and len(items) > limit:
            items = items[:limit]
        if len(items) != len(j["Items"]):
            j["Items"] = items
            changed = True
        # Keep the upstream TotalRecordCount: the dedupe is page-local, and
        # presenting the shortened page length as the total hides later series.
    except Exception:
        pass
    # List payloads omit Overview/Genres/ratings; merge them back for the row.
    if aios_enrich.hydrate_list(j, path, auth):
        changed = True
    if aios_enrich.apply_trailer_fix(j):
        changed = True
    if not changed:
        return data, False
    try:
        return json.dumps(j, ensure_ascii=False, separators=(",", ":")).encode(), True
    except Exception:
        return data, False


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30

    def log_message(self, *a):
        pass

    def _proxy(self):
        sent = False
        conn = None
        try:
            req_hop = _hop_set(self.headers.items())
            hdrs = {k: v for k, v in self.headers.items() if k.lower() not in req_hop}
            up_path, orig_limit = (
                _overfetch_path(self.path) if self.command == "GET" else (self.path, None)
            )
            conn = http.client.HTTPConnection(*UPSTREAM, timeout=60)
            conn.request(self.command, up_path, headers=hdrs)
            resp = conn.getresponse()
            raw_headers = resp.getheaders()
            data = b"" if self.command == "HEAD" else resp.read(_MAX_UPSTREAM_BYTES + 1)
            oversized = len(data) > _MAX_UPSTREAM_BYTES
            if self.command == "GET" and resp.status == 200 and not oversized:
                auth = _extract_auth(self.headers, self.path)
                data, changed = _filter(data, self.path, auth, limit=orig_limit)
                if changed:
                    sys.stderr.write("resume-filter: deduped %s\n" % self.path.split("?")[0])
            elif oversized:
                self.send_error(502, "resume-filter response too large")
                return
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
            sys.stderr.write("resume-filter: proxy error (%s)\n" % e)
            if not sent:
                try:
                    self.send_error(502, "resume-filter upstream error")
                except Exception:
                    pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    do_GET = do_HEAD = _proxy


def _selftest():
    items = [
        {"Type": "Movie", "Id": "m1", "Name": "Ocean"},
        {"Type": "Episode", "Id": "e3", "SeriesName": "Classroom of the Elite", "IndexNumber": 3},
        {"Type": "Episode", "Id": "c2", "SeriesName": "Chowder", "IndexNumber": 2},
        {"Type": "Episode", "Id": "c3", "SeriesName": "Chowder", "IndexNumber": 3},
        {"Type": "Episode", "Id": "e2", "SeriesName": "Classroom of the Elite", "IndexNumber": 2},
        {"Type": "Episode", "Id": "e1", "SeriesName": "Classroom of the Elite", "IndexNumber": 1},
        {"Type": "Episode", "Id": "c1", "SeriesName": "Chowder", "IndexNumber": 1},
    ]
    out = _dedupe(items)
    assert [i["Id"] for i in out] == ["m1", "e3", "c2"], out
    # SeriesId wins when present (future-proofing)
    out2 = _dedupe([{"Type": "Episode", "Id": "x", "SeriesId": "A", "SeriesName": "X"},
                    {"Type": "Episode", "Id": "y", "SeriesId": "A", "SeriesName": "X"}])
    assert [i["Id"] for i in out2] == ["x"]
    # finished episodes with leftover progress ticks are not Continue Watching
    out3 = _dedupe([
        {"Type": "Episode", "Id": "done", "SeriesId": "D", "UserData": {"Played": True, "PlaybackPositionTicks": 1}},
        {"Type": "Episode", "Id": "live", "SeriesId": "L", "UserData": {"Played": False, "PlaybackPositionTicks": 1}},
    ])
    assert [i["Id"] for i in out3] == ["live"]
    # payload shape: dedupe the page, preserve the upstream TotalRecordCount
    body = json.dumps({"Items": items, "TotalRecordCount": 7, "StartIndex": 0}).encode()
    out, changed = _filter(body)
    assert changed
    d = json.loads(out)
    assert len(d["Items"]) == 3 and d["TotalRecordCount"] == 7, d["TotalRecordCount"]
    # untouched when nothing collapses
    solo = json.dumps({"Items": [items[0]], "TotalRecordCount": 1}).encode()
    _, changed2 = _filter(solo)
    assert not changed2
    # non-JSON / odd shapes untouched
    _, c3 = _filter(b"not json")
    assert not c3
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
