#!/usr/bin/env python3
"""Shared list-metadata hydration for the AIOStreams filters.

AIOStreams' Jellyfin list endpoints (/Items, /Items/Latest, /Users/<uid>/Items,
/Shows/NextUp, /UserItems/Resume) return a light item shape: Overview, Genres,
GenreItems, RunTimeTicks, ratings and PremiereDate are empty even when the
client asked for them via Fields, and DateCreated is a 2020-01-01 placeholder.
The rich item lives on /Items?Ids=..., so a filter batches those ids once and
merges the requested fields back into the list items (cached per id, 6h).

Used by aiostreams-pi-filter.py (all rows, NextUp, Latest, /Items) and
aiostreams-resume-filter.py (Continue Watching).
"""
import http.client
import json
import os
import re
import threading
import time
import urllib.parse

UPSTREAM = ("127.0.0.1", 3000)
MOUNT_RE = re.compile(r"^/jellyfin/[0-9a-fA-F-]{20,}/[^/]+/")
HYD_FIELDS = [
    "Overview", "Genres", "GenreItems", "RunTimeTicks", "OfficialRating",
    "CommunityRating", "CriticRating", "Taglines", "PremiereDate",
    "DateCreated", "ProviderIds",
]
HYD_MAP = {f.lower(): f for f in HYD_FIELDS}
CACHE_TTL = 6 * 3600
CACHE_MAX = 20000
MISS_TTL = 300          # an empty/None answer (upstream blip) is retried after 5 min

_cache = {}
_lock = threading.Lock()

# Playable-trailer overrides: {itemId: "https://www.youtube.com/watch?v=..."}
# built by moonfin-trailer-fix (trailer_fix_build.py) — TMDB's first trailer is
# often one Moonfin's YouTube resolver cannot play (VISIONOS refuses kids
# uploads, ANDROID then answers adaptive-only), and some items have none.
TRAILER_FIX_PATH = "/usr/local/share/moonfin/trailer_fix.json"
_trailer = {"mtime": None, "map": {}}
_trailer_lock = threading.Lock()


def _trailer_map():
    try:
        st = os.stat(TRAILER_FIX_PATH)
    except OSError:
        return {}
    with _trailer_lock:
        if _trailer["mtime"] != st.st_mtime:
            try:
                with open(TRAILER_FIX_PATH) as fh:
                    _trailer["map"] = json.load(fh) or {}
            except Exception:
                _trailer["map"] = {}
            _trailer["mtime"] = st.st_mtime
        return _trailer["map"]


def _apply_trailer_map(payload, fmap):
    if not fmap:
        return False
    items = _items_of(payload)
    if not items and isinstance(payload, dict) and isinstance(payload.get("Id"), str):
        items = [payload]
    if not items:
        return False
    changed = False
    for it in items:
        if not isinstance(it, dict):
            continue
        url = fmap.get(it.get("Id"))
        if not url:
            continue
        want = [{"Name": "Trailer", "Url": url}]
        if it.get("RemoteTrailers") != want:
            it["RemoteTrailers"] = want
            changed = True
    return changed


def apply_trailer_fix(payload):
    """Replace a missing/unplayable RemoteTrailers with the known-good one."""
    try:
        return _apply_trailer_map(payload, _trailer_map())
    except Exception:
        return False


def mount_prefix(path):
    """The /jellyfin/<uuid>/<token>/ prefix the request came in on (or bare)."""
    m = MOUNT_RE.match(path or "")
    return m.group(0) if m else "/jellyfin/"


def upstream_json(path, auth, timeout=20):
    """GET JSON from the AIOStreams app directly (never through a filter)."""
    conn = http.client.HTTPConnection(*UPSTREAM, timeout=timeout)
    hdrs = {"Accept": "application/json"}
    if auth:
        hdrs["Authorization"] = auth
    conn.request("GET", path, headers=hdrs)
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    if resp.status != 200:
        return None
    try:
        return json.loads(data)
    except Exception:
        return None


def _wanted(path):
    q = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
    out = set()
    for v in q.get("Fields", []):
        for f in v.split(","):
            low = f.strip().lower()
            if low in HYD_MAP:
                out.add(low)
    return out


def _missing(field, cur):
    if field == "Overview":
        return not (isinstance(cur, str) and cur.strip())
    if field in ("Genres", "GenreItems"):
        return not (isinstance(cur, list) and cur)
    if field == "DateCreated":
        return (not cur) or str(cur).startswith("2020-01-01")
    return cur in (None, "", [], {}, 0)


def _needs(item, wanted):
    for low in wanted:
        f = HYD_MAP[low]
        if f == "ProviderIds":
            p = item.get("ProviderIds")
            if not isinstance(p, dict) or not p.get("Imdb"):
                return True
            continue
        if _missing(f, item.get(f)):
            return True
    return False


def _items_of(payload):
    if isinstance(payload, dict):
        it = payload.get("Items")
        return it if isinstance(it, list) else None
    if isinstance(payload, list):
        return payload
    return None


def hydrate_list(payload, path, auth):
    """Merge the client's requested metadata fields into a list payload.

    Returns True when the payload was modified. Never raises: a failed
    hydration leaves the payload exactly as AIOStreams sent it.
    """
    if not auth:
        return False
    try:
        wanted = _wanted(path)
        if not wanted:
            return False
        items = _items_of(payload)
        if not items:
            return False
        now = time.time()
        ids = []
        for it in items:
            if not isinstance(it, dict):
                continue
            iid = it.get("Id")
            if isinstance(iid, str) and iid and _needs(it, wanted):
                ids.append(iid)
        if not ids:
            return False
        ids = list(dict.fromkeys(ids))
        with _lock:
            to_fetch = [
                i for i in ids
                if not (_cache.get(i) and now - _cache[i][0] <=
                        (CACHE_TTL if _cache[i][1] else MISS_TTL))
            ]
        fetched = {}
        for at in range(0, len(to_fetch), 100):
            chunk = to_fetch[at:at + 100]
            qs = urllib.parse.urlencode({
                "Ids": ",".join(chunk),
                "Fields": ",".join(HYD_FIELDS),
            })
            data = upstream_json(mount_prefix(path) + "Items?" + qs, auth)
            if not isinstance(data, dict):
                continue
            for h in data.get("Items") or []:
                hid = h.get("Id")
                if isinstance(hid, str):
                    fetched[hid] = {
                        k: h.get(k) for k in HYD_FIELDS
                        if h.get(k) not in (None, "", [])
                    }
        if to_fetch:
            with _lock:
                for iid in to_fetch:
                    _cache[iid] = (now, fetched.get(iid, {}))
                if len(_cache) > CACHE_MAX:
                    _cache.clear()
        changed = False
        for it in items:
            if not isinstance(it, dict):
                continue
            hit = _cache.get(it.get("Id"))
            if not hit:
                continue
            slim = hit[1]
            for low in wanted:
                f = HYD_MAP[low]
                if f not in slim:
                    continue
                if f == "ProviderIds":
                    cur = it.get("ProviderIds") if isinstance(it.get("ProviderIds"), dict) else {}
                    merged = {**slim["ProviderIds"], **cur}
                    if merged != cur:
                        it["ProviderIds"] = merged
                        changed = True
                    continue
                if _missing(f, it.get(f)):
                    it[f] = slim[f]
                    changed = True
        return changed
    except Exception:
        return False


def selftest():
    assert mount_prefix("/jellyfin/1b3b8e30-6d93-4f69-aed3-374fb3112cdd/tok/Items?x=1") \
        == "/jellyfin/1b3b8e30-6d93-4f69-aed3-374fb3112cdd/tok/"
    assert mount_prefix("/jellyfin/Items?x=1") == "/jellyfin/"
    assert _wanted("/Items?Fields=PrimaryImageAspectRatio,Overview,Genres") == {"overview", "genres"}
    assert _wanted("/Items?Fields=UserData") == set()
    assert _missing("Overview", None) and not _missing("Overview", "hi")
    assert _missing("Genres", []) and not _missing("Genres", ["Action"])
    assert _missing("DateCreated", "2020-01-01T00:00:00.0000000Z")
    assert not _missing("DateCreated", "2026-12-11T00:00:00.000Z")
    assert _needs({"ProviderIds": {"Tmdb": "1"}}, {"providerids"})
    assert not _needs({"ProviderIds": {"Tmdb": "1", "Imdb": "tt1"}}, {"providerids"})
    # no auth -> no-op, never raises
    assert hydrate_list({"Items": [{"Id": "x"}]}, "/Items?Fields=Overview", "") is False
    # trailer fix: list item, single-item detail, untouched when absent
    m = {"a": "https://www.youtube.com/watch?v=AAAAAAAAAAA"}
    pay = {"Items": [{"Id": "a", "RemoteTrailers": [{"Name": "Trailer", "Url": "bad"}]}, {"Id": "b"}]}
    assert _apply_trailer_map(pay, m) is True
    assert pay["Items"][0]["RemoteTrailers"] == [{"Name": "Trailer", "Url": m["a"]}]
    assert _apply_trailer_map(pay, m) is False
    single = {"Id": "a", "Type": "Movie"}
    assert _apply_trailer_map(single, m) is True and single["RemoteTrailers"][0]["Url"] == m["a"]
    assert _apply_trailer_map({"Items": [{"Id": "b"}]}, m) is False
    print("aios_enrich selftest OK")


if __name__ == "__main__":
    selftest()
