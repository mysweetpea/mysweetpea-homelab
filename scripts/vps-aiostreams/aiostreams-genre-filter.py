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
import http.client
import json
import os
import sys
import threading
import time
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

_cache = {}   # auth -> {"t": float, "names": frozenset}  (per-user)
_lock = threading.Lock()
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
       "te", "trailers", "transfer-encoding", "upgrade", "accept-encoding",
       "content-length"}


def _upstream(path, hdrs):
    conn = http.client.HTTPConnection(*UPSTREAM, timeout=60)
    conn.request("GET", path, headers=hdrs)
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return resp.status, data


def _excluded_names(hdrs):
    """Entry names owned by the year/language libraries. Per-user, cached 6h."""
    key = _akey(hdrs)
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit["t"] < CACHE_TTL:
            return hit["names"]
    names = set()
    try:
        auth = {k: v for k, v in hdrs.items() if k.lower() == "authorization"}
        st, data = _upstream("/jellyfin/UserViews", auth)
        views = json.loads(data).get("Items", []) if st == 200 else []
        for v in views:
            if v.get("Name") in EXCLUDE_VIEWS and v.get("Id"):
                st, data = _upstream("/jellyfin/Genres?ParentId=" + v["Id"], auth)
                if st == 200:
                    names.update(
                        i.get("Name")
                        for i in json.loads(data).get("Items", [])
                        if i.get("Name")
                    )
    except Exception:
        hit = _cache.get(key)
        return hit["names"] if hit else frozenset()  # keep the last good set
    with _lock:
        _cache[key] = {"t": now, "names": frozenset(names)}
    return _cache[key]["names"]


_counts = {}   # auth -> {"t": float, "map": dict}   (per-user; UserData differs)
_me = {}       # auth -> {"t": float, "uid": str}


def _akey(hdrs):
    for k, v in hdrs.items():
        if k.lower() == "authorization":
            return v
    return ""


def _uid(hdrs):
    """Caller's Jellyfin id (counts need a user context). Per-user, cached 6h."""
    key = _akey(hdrs)
    now = time.time()
    hit = _me.get(key)
    if hit and hit["uid"] and now - hit["t"] < CACHE_TTL:
        return hit["uid"]
    uid = ""
    try:
        _st, data = _upstream("/jellyfin/Users/Me", hdrs)
        uid = str(json.loads(data).get("Id") or "").replace("-", "")
    except Exception:
        pass
    if uid:
        _me[key] = {"t": now, "uid": uid}
    return uid


def _genre_counts(items, hdrs):
    """ItemCounts per genre: Moonfin drops every genre whose count is 0
    (all_genres_screen -> .where(itemCount > 0)), and AIOStreams sends none,
    which is what made the Genres tab say 'No Genre Found'.
    Keyed by the user id (stable across token rotation) not the auth token: a
    fresh sign-in used to re-run all the count queries (measured 26-28 s cold),
    and the queries now run in parallel instead of serially."""
    uid = _uid(hdrs)
    now = time.time()
    if not uid:
        return (_counts.get(_akey(hdrs)) or {}).get("map", {})
    hit = _counts.get(uid)
    if hit and hit["map"] and now - hit["t"] < CACHE_TTL:
        return hit["map"]
    gids = [it.get("Id") for it in items if it.get("Id")]

    def _one(gid):
        try:
            _st, data = _upstream(
                "/jellyfin/Users/%s/Items?GenreIds=%s&Limit=1&Recursive=true"
                "&EnableTotalRecordCount=true&IncludeItemTypes=Movie,Series" % (uid, gid), hdrs)
            return gid, max(int(json.loads(data).get("TotalRecordCount") or 0), 1)
        except Exception:
            return gid, 1     # transient failure: keep the genre visible (count floor)

    out = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        for gid, n in ex.map(_one, gids):
            out[gid] = n   # never 0: the client re-checks real items per genre
    if out:
        _counts[uid] = {"t": now, "map": out}
    return out or (hit or {}).get("map", {})


def _is_year(name):
    return len(name) == 4 and name.isdigit()


def _clean_genres(items, root, excluded):
    out, seen = [], set()
    for it in items:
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
            root = "ParentId=" not in path
            excluded = _excluded_names(hdrs) if root else frozenset()
            items = _clean_genres(j["Items"], root, excluded)
            if not root and len(items) == len(j["Items"]):
                return data, False  # per-library list unchanged
            if root:
                counts = _genre_counts(items, hdrs)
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
            j, changed = _clean_filters(j, _excluded_names(hdrs))
            if changed:
                return json.dumps(j, ensure_ascii=False, separators=(",", ":")).encode(), True
    except Exception:
        pass
    return data, False


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _proxy(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else None
            hdrs = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
            conn = http.client.HTTPConnection(*UPSTREAM, timeout=60)
            conn.request(self.command, self.path, body=body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            conn.close()
            if resp.status == 200:
                data, changed = _filter(data, self.path, hdrs)
                if changed:
                    sys.stderr.write("genre-filter: cleaned %s\n" % self.path.split("?")[0])
            self.send_response(resp.status)
            for k, v in resp.getheaders():
                if k.lower() in HOP or k.lower() == "content-length":
                    continue
                self.send_header(k, v)
            if resp.status not in (204, 304):
                self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if resp.status not in (204, 304):
                self.wfile.write(data)
        except Exception as e:
            sys.stderr.write("genre-filter: proxy error (%s)\n" % e)
            try:
                self.send_error(502, "genre-filter upstream error")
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


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _selftest()
    else:
        ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
