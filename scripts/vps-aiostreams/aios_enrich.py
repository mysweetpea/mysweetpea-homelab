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
from collections import OrderedDict
import copy
import hashlib
import http.client
import json
import os
import re
import threading
import time
import urllib.parse

UPSTREAM = ("127.0.0.1", 3000)
MOUNT_RE = re.compile(r"^/jellyfin/[0-9a-fA-F-]{20,}/([^/?#]+)/")
_TOKEN_RE = re.compile(r'\bToken="?([^",\s]+)"?', re.IGNORECASE)
HYD_FIELDS = [
    "Overview", "Genres", "GenreItems", "RunTimeTicks", "OfficialRating",
    "CommunityRating", "CriticRating", "Taglines", "PremiereDate",
    "DateCreated", "ProviderIds",
]
HYD_MAP = {f.lower(): f for f in HYD_FIELDS}
CACHE_TTL = 6 * 3600
CACHE_MAX = 20000
MISS_TTL = 300          # an empty/None answer (upstream blip) is retried after 5 min
MAX_HYDRATE_CHUNKS = 5
HYDRATE_BUDGET_S = 10.0
TRAILER_RETRY_S = 5.0
_MAX_UPSTREAM_BYTES = 10 * 1024 * 1024

_cache = OrderedDict()
_lock = threading.Lock()

# Playable-trailer overrides: {itemId: "https://www.youtube.com/watch?v=..."}
# built by moonfin-trailer-fix (trailer_fix_build.py) — TMDB's first trailer is
# often one Moonfin's YouTube resolver cannot play (VISIONOS refuses kids
# uploads, ANDROID then answers adaptive-only), and some items have none.
TRAILER_FIX_PATH = "/usr/local/share/moonfin/trailer_fix.json"
_trailer = {"mtime": None, "map": {}, "failed_sig": None, "retry_at": 0.0}
_trailer_lock = threading.Lock()


def _trailer_map():
    try:
        st = os.stat(TRAILER_FIX_PATH)
    except FileNotFoundError:
        with _trailer_lock:
            _trailer["mtime"] = None
            _trailer["map"] = {}
            _trailer["failed_sig"] = None
            _trailer["retry_at"] = 0.0
        return {}
    except OSError:
        return {}
    sig = (st.st_mtime_ns, st.st_size)
    now = time.monotonic()
    with _trailer_lock:
        if _trailer["mtime"] == sig:
            return _trailer["map"]
        if _trailer["failed_sig"] == sig and now < _trailer["retry_at"]:
            return _trailer["map"]
        try:
            with open(TRAILER_FIX_PATH, "r", encoding="utf-8") as fh:
                fst = os.fstat(fh.fileno())
                read_sig = (fst.st_mtime_ns, fst.st_size)
                loaded = json.load(fh)
            if not isinstance(loaded, dict):
                raise ValueError("trailer_fix.json must be a JSON object")
            cleaned = {
                k: v.strip()
                for k, v in loaded.items()
                if isinstance(k, str) and k and isinstance(v, str)
                and v.strip().startswith(("https://", "http://"))
            }
            _trailer["map"] = cleaned
            _trailer["mtime"] = read_sig
            _trailer["failed_sig"] = None
            _trailer["retry_at"] = 0.0
        except Exception:
            _trailer["failed_sig"] = sig
            _trailer["retry_at"] = now + TRAILER_RETRY_S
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
        iid = it.get("Id")
        if not isinstance(iid, str) or not iid:
            continue
        url = fmap.get(iid)
        if not isinstance(url, str) or not url:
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
    if m and urllib.parse.unquote(m.group(1)) not in (".", ".."):
        return m.group(0)
    return "/jellyfin/"


def _cache_scope(path, auth):
    prefix = mount_prefix(path)
    if isinstance(auth, str) and auth:
        tm = _TOKEN_RE.search(auth)
        basis = tm.group(1) if tm else auth
        digest = hashlib.blake2b(basis.encode("utf-8", "replace"), digest_size=12).hexdigest()
    else:
        digest = ""
    return (prefix, digest)


def upstream_json(path, auth, timeout=20):
    """GET JSON from the AIOStreams app directly (never through a filter)."""
    if not isinstance(path, str) or "\r" in path or "\n" in path:
        return None
    if auth is not None and not isinstance(auth, str):
        return None
    if auth and ("\r" in auth or "\n" in auth):
        return None
    hdrs = {"Accept": "application/json"}
    if auth:
        hdrs["Authorization"] = auth
    conn = http.client.HTTPConnection(*UPSTREAM, timeout=timeout)
    try:
        conn.request("GET", path, headers=hdrs)
        resp = conn.getresponse()
        if resp.status != 200:
            return None
        data = resp.read(_MAX_UPSTREAM_BYTES + 1)
        if len(data) > _MAX_UPSTREAM_BYTES:
            return None
    except Exception:
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass
    try:
        return json.loads(data)
    except Exception:
        return None


def _wanted(path):
    q = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
    out = set()
    for k, vs in q.items():
        if k.lower() != "fields":
            continue
        for v in vs:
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
        s = str(cur) if cur else ""
        return (not s) or s == "2020-01-01" or s.startswith("2020-01-01T00:00:00")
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
        now = time.monotonic()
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
        scope = _cache_scope(path, auth)
        resolved = {}
        to_fetch = []
        with _lock:
            for i in ids:
                ck = (scope, i.lower())
                hit = _cache.get(ck)
                if hit and now - hit[0] <= (CACHE_TTL if hit[1] else MISS_TTL):
                    _cache.move_to_end(ck)
                    resolved[i.lower()] = hit[1]
                else:
                    to_fetch.append(i)
        fetched = {}
        succeeded_ids = []
        deadline = time.monotonic() + HYDRATE_BUDGET_S
        limit_n = min(len(to_fetch), MAX_HYDRATE_CHUNKS * 100)
        for at in range(0, limit_n, 100):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            chunk = to_fetch[at:at + 100]
            qs = urllib.parse.urlencode({
                "Ids": ",".join(chunk),
                "Limit": str(len(chunk)),
                "Fields": ",".join(HYD_FIELDS),
            })
            data = upstream_json(mount_prefix(path) + "Items?" + qs, auth, timeout=min(20.0, remaining))
            if not isinstance(data, dict):
                break  # upstream failure: stop fanning out and do NOT poison MISS_TTL cache
            raw_items = data.get("Items")
            if not isinstance(raw_items, list):
                break
            succeeded_ids.extend(chunk)
            for h in raw_items:
                if not isinstance(h, dict):
                    continue
                hid = h.get("Id")
                if isinstance(hid, str):
                    slim = {}
                    for k in HYD_FIELDS:
                        v = h.get(k)
                        if k == "ProviderIds":
                            if isinstance(v, dict):
                                clean_p = {pk: pv for pk, pv in v.items() if isinstance(pk, str) and pv not in (None, "")}
                                if clean_p:
                                    slim[k] = clean_p
                        elif not _missing(k, v):
                            slim[k] = v
                    fetched[hid.lower()] = slim
        if succeeded_ids:
            ts = time.monotonic()
            with _lock:
                for iid in succeeded_ids:
                    lk = iid.lower()
                    ck = (scope, lk)
                    slim = fetched.get(lk, {})
                    _cache[ck] = (ts, slim)
                    _cache.move_to_end(ck)
                    resolved[lk] = slim
                while len(_cache) > CACHE_MAX:
                    _cache.popitem(last=False)
        changed = False
        for it in items:
            if not isinstance(it, dict):
                continue
            iid = it.get("Id")
            if not isinstance(iid, str):
                continue
            slim = resolved.get(iid.lower())
            if not slim:
                continue
            for low in wanted:
                f = HYD_MAP[low]
                if f not in slim:
                    continue
                if f == "ProviderIds":
                    raw_cur = it.get("ProviderIds")
                    cur = raw_cur if isinstance(raw_cur, dict) else {}
                    merged = dict(cur)
                    for pk, pv in slim["ProviderIds"].items():
                        if merged.get(pk) in (None, ""):
                            merged[pk] = pv
                    if merged != cur or not isinstance(raw_cur, dict):
                        it["ProviderIds"] = merged
                        changed = True
                    continue
                if _missing(f, it.get(f)):
                    val = slim[f]
                    it[f] = copy.deepcopy(val) if isinstance(val, (list, dict)) else val
                    changed = True
        return changed
    except Exception:
        return False


def selftest():
    global upstream_json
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
    assert _apply_trailer_map({"Items": [{"Id": ["unhashable"]}]}, m) is False
    # cache scope isolates mounts/tokens; GUID case is normalized; empty ProviderIds don't clobber
    assert mount_prefix("/jellyfin/1b3b8e30-6d93-4f69-aed3-374fb3112cdd/../Items") == "/jellyfin/"
    assert mount_prefix("/jellyfin/1b3b8e30-6d93-4f69-aed3-374fb3112cdd/tok?x=/Items") == "/jellyfin/"
    assert _cache_scope("/jellyfin/1b3b8e30-6d93-4f69-aed3-374fb3112cdd/tok/Items", 'Token="abc"') == \
        _cache_scope("/jellyfin/1b3b8e30-6d93-4f69-aed3-374fb3112cdd/tok/Items", 'Token="abc"')
    assert _cache_scope("/jellyfin/1b3b8e30-6d93-4f69-aed3-374fb3112cdd/tok/Items", 'Token="abc"') != \
        _cache_scope("/jellyfin/1b3b8e30-6d93-4f69-aed3-374fb3112cdd/tok/Items", 'Token="xyz"')
    assert not _missing("DateCreated", "2020-01-01T14:23:05Z")
    orig_up = upstream_json
    try:
        _cache.clear()
        upstream_json = lambda path, auth, timeout=20: {"Items": [{
            "Id": "ABC", "Overview": "Real", "ProviderIds": {"Imdb": "tt1"},
        }]}
        payload = {"Items": [{"Id": "abc", "ProviderIds": {"Imdb": ""}}]}
        assert hydrate_list(payload, "/Items?Fields=Overview,ProviderIds", 'Token="t"') is True
        assert payload["Items"][0]["Overview"] == "Real"
        assert payload["Items"][0]["ProviderIds"] == {"Imdb": "tt1"}
        assert (_cache_scope("/Items", 'Token="t"'), "abc") in _cache
    finally:
        upstream_json = orig_up
        _cache.clear()
    print("aios_enrich selftest OK")


if __name__ == "__main__":
    selftest()
