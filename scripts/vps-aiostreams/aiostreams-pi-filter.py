#!/usr/bin/env python3
"""AIOStreams edge filter (sidecar) — two jobs:

1. Browser H.264 source filter: for browser UAs (not Moonfin/Stremio/Dart/etc.)
   every MediaSources array is reduced to H.264 entries only (when any exist).
2. Codec gate for players that crash or starve on big sources: browser UAs and
   Roku (4K HEVC 10-bit MKV kills the Roku player) get H.264-only MediaSources.
3. Bitrate cap for EVERY client: sources above BITRATE_CAP are dropped whenever a
   lighter source exists. The engine tops out around 15-20 Mbps from usenet, so a
   25-30 Mbps remux starves every player; native apps were picking exactly those.
3. Series ChildCount fix: AIOStreams puts the EPISODE total in ChildCount, but
   Jellyfin semantics are ChildCount = number of seasons (Moonfin renders it as
   "N Seasons"). For single-Series item responses we replace it with the real
   season count from /Shows/{id}/Seasons (6h cache).
4. List metadata hydration (aios_enrich): list endpoints omit Overview, Genres,
   RunTimeTicks, ratings and PremiereDate even when the client asks for them
   via Fields; the filter merges them from /Items?Ids= (cached 6h). This is
   what makes the TV's home-row descriptions, genre chips and ratings appear.
5. Genres= filter for /Items: AIOStreams ignores the Genres query parameter
   (returns the same alphabetical catalog for every genre). Resolve each name
   through /Genres, query by GenreIds, tag Genres=[name] and (for the TV's
   multi-genre sample request) merge the per-genre results.
6. Platform version & track selection (English-first ladder + DeviceProfile caps):
   verified playable English audio > English-audio hint > full English subtitles
   (text preferred) > best playable fallback. Stored ffprobe tracks from
   AIOStreams' media_info DB hydrate sources directly (bypassing AIOStreams'
   hasTrackLists skip on indexer track stubs). Unprobed top candidates get a
   rate-limited loopback probe (<=5/15s globally, <=3/req). DefaultAudioStreamIndex
   and IsDefault point at a decodable English track when present (all tracks kept
   switchable) and English subtitles are defaulted when default audio isn't English.

JSON is space-padded back to its original byte length when it shrinks so
Content-Length stays valid; any parse/upstream issue passes through
byte-for-byte.
"""
import base64
from collections import OrderedDict
import hashlib
import http.client
import subprocess
import json
import os
import re
import sqlite3
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import aios_enrich

UPSTREAM = ("127.0.0.1", 3000)
_MAX_UPSTREAM_BYTES = 16 * 1024 * 1024
BROWSER = re.compile(r"Mozilla/5\.0")
NATIVE = re.compile(r"(Moonfin|Stremio|Dart|okhttp|Dalvik|Lavf)")
ROKU = re.compile(r"Roku", re.I)
# Phones/TVs stream over the same usenet pipe as everyone else; measured cold
# throughput is ~1.5-2.3 MB/s, so a 19 Mbps 4K source can never feed them.
MOBILE_TV = re.compile(r"Roku|CFNetwork|Darwin|Dalvik|okhttp", re.I)
# Moonfin Core's phone apps. Their UA is the same "compatible; Moonfin/x.y.z"
# on every platform, so the client name in the Jellyfin Authorization header is
# what tells them apart. Phones get the same H.264-only lane as browsers and
# Roku: x265 BluRay rips restart playback far more often than H.264 (41% vs 27%
# of episode groups in the stream log), and every phone decodes H.264.
MOONFIN_PHONE = re.compile(r'Client="Moonfin (?:for )?(?:iOS|Android)"', re.I)
BITRATE_CAP = 12_000_000
# Per-class streaming ceiling: measured cold usenet read is ~1.5-2.3 MB/s.  A
# native desktop player buffers ahead and can take up to 20 Mbps; phones and
# browsers have less headroom; TVs (Tizen/webOS/Roku) stay at the 12 Mbps cap.
CLASS_BITRATE_CAP = {None: 20_000_000, "tizen": 12_000_000, "webos": 12_000_000,
                     "browser": 10_000_000, "phone": 10_000_000, "roku": 12_000_000}
_REM_GUID = r"(?:[0-9a-fA-F]{32}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
UID_RE = re.compile(r"/Users/(%s)(?:/|$)" % _REM_GUID, re.I)
# GET /Users/<uid> and /Users/Me carry the user Configuration Smart-TV reads
# (getUserConfiguration -> readCurrentUser). See _inject_latest_excludes.
USERS_CFG_RE = re.compile(r"/Users/(?:%s|Me)/?$" % _REM_GUID, re.I)
_USERS_SPLIT_RE = re.compile(r"/users/", re.I)
_VIEW_IDS = OrderedDict()   # (prefix_low, auth_key) -> (ts, ttl, [ids])
_VIEW_IDS_MAX = 128
_VIEW_IDS_LOCK = threading.Lock()


def _norm_gid(val):
    return str(val or "").replace("-", "").lower()


def _auth_key(auth, api_key=""):
    tok = ""
    if auth:
        m = re.search(r'(?i)token="([^"]+)"', auth)
        tok = m.group(1) if m else auth
    elif api_key:
        tok = api_key
    return hashlib.sha256(tok.encode("utf-8", "ignore")).hexdigest()[:16] if tok else ""


def _lru_put(cache, key, val, maxsize):
    cache[key] = val
    cache.move_to_end(key)
    while len(cache) > maxsize:
        cache.popitem(last=False)


def _all_view_ids(path, auth):
    """Ids of every /UserViews entry, cached 30 min per (prefix, auth token)."""
    now = time.time()
    prefix = _USERS_SPLIT_RE.split(path.split("?", 1)[0], 1)[0].rstrip("/")
    ck = (prefix.lower(), _auth_key(auth))
    stale = []
    with _VIEW_IDS_LOCK:
        hit = _VIEW_IDS.get(ck)
        if hit:
            if now - hit[0] < hit[1]:
                _VIEW_IDS.move_to_end(ck)
                return hit[2]
            stale = hit[2]
    conn = http.client.HTTPConnection(*UPSTREAM, timeout=10)
    hdrs = {"Host": "127.0.0.1"}
    if auth:
        hdrs["Authorization"] = auth
    try:
        conn.request("GET", prefix + "/UserViews", headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
    except Exception as e:
        sys.stderr.write("pi-filter: UserViews lookup failed (%s)\n" % e)
        with _VIEW_IDS_LOCK:
            _lru_put(_VIEW_IDS, ck, (now, 30.0, stale), _VIEW_IDS_MAX)
        return stale
    finally:
        conn.close()
    if resp.status != 200:
        with _VIEW_IDS_LOCK:
            _lru_put(_VIEW_IDS, ck, (now, 30.0, stale), _VIEW_IDS_MAX)
        return stale
    try:
        d = json.loads(raw)
    except Exception:
        return stale
    items = d if isinstance(d, list) else (d.get("Items") or [] if isinstance(d, dict) else [])
    ids = [i.get("Id") for i in items if isinstance(i, dict) and i.get("Id")]
    if ids:
        with _VIEW_IDS_LOCK:
            _lru_put(_VIEW_IDS, ck, (now, 1800.0, ids), _VIEW_IDS_MAX)
    return ids


def _inject_latest_excludes(j, path, auth):
    """Put every library into Configuration.LatestItemsExcludes on /Users/<id>.

    Smart-TV 3.1.1 runs loadLatestAndRecentlyReleased on every home load and
    fires 170 x 2 requests (Items/Latest + recently released, ~0.24 s each)
    through its 4-slot mediaServerQueue - ~6 s during which the picked rows
    wait. The household layout has no latest/recently-released rows, so
    excluding every library turns that loader into a no-op. rowLibraries() is
    the only consumer of LatestItemsExcludes in the app.
    """
    if not isinstance(j, dict) or not USERS_CFG_RE.search(path.split("?")[0]):
        return False
    cfg = j.get("Configuration")
    if not isinstance(cfg, dict) or cfg.get("LatestItemsExcludes"):
        return False
    ids = _all_view_ids(path, auth)
    if not ids:
        return False
    cfg["LatestItemsExcludes"] = list(ids)
    return True


HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
       "proxy-connection", "te", "trailers", "transfer-encoding", "upgrade",
       "accept-encoding"}

_SEASONS = OrderedDict()   # (prefix_low, series_id, user_scope) -> (count, ts, ttl)
_SEASONS_MAX = 4000
_SEASONS_TTL = 21600
_SEASONS_LOCK = threading.Lock()
_H264_CODECS = frozenset({"h264", "avc1", "avc", "x264", "h.264"})


def _is_h264(src):
    if not isinstance(src, dict):
        return False
    streams = src.get("MediaStreams")
    if not isinstance(streams, list):
        return False
    for st in streams:
        if isinstance(st, dict) and st.get("Type") == "Video":
            return str(st.get("Codec") or "").strip().lower() in _H264_CODECS
    return False


def _is_ph_source(s):
    return isinstance(s, dict) and s.get("Type") == "Placeholder"


def _filt_obj(obj, require_h264=False, max_bitrate=None, cls=None, caps=None):
    if not isinstance(obj, dict):
        return False
    ms = obj.get("MediaSources")
    if not isinstance(ms, list) or not ms:
        return False
    real_ms = [s for s in ms if not _is_ph_source(s)]
    phs = [s for s in ms if _is_ph_source(s)]
    if not real_ms:
        # Only placeholders exist: leave them untouched for lazy resolution.
        return False
    keep = real_ms
    if require_h264:
        h264_keep = [s for s in keep if _is_h264(s)]
        if h264_keep:
            keep = h264_keep
    pre_cap_keep = keep
    if max_bitrate:
        def _br(s):
            if not isinstance(s, dict):
                return 0
            try:
                br = int(s.get("Bitrate") or 0)
            except (TypeError, ValueError):
                br = 0
            if br > 0:
                return br
            try:
                size = int(s.get("Size") or 0)
                ticks = int(s.get("RunTimeTicks") or 0)
                if size > 0 and ticks > 0:
                    return int(size * 8 / (ticks / 10_000_000.0))
            except (TypeError, ValueError, ZeroDivisionError):
                pass
            return 0
        capped = [s for s in keep if _br(s) <= max_bitrate]
        # Keep verified playable English-audio releases in the (cap, ~2x cap] band too:
        # dropping every verified English version before probe/ranking forces unlabeled
        # rips to the top. Very high-bitrate remuxes above ~2x cap stay capped.
        hi_cap = max_bitrate * 2
        if cls is not None:
            eng_mid = [s for s in keep if max_bitrate < _br(s) <= hi_cap
                       and _best_en_track_in_info(_inspect_source(s), cls, caps)]
            keep_set = {id(x) for x in capped} | {id(x) for x in eng_mid}
            keep = [s for s in keep if id(s) in keep_set]
        else:
            keep = capped
        keep = keep or pre_cap_keep
    new_ms = keep + phs
    if len(new_ms) < len(ms) or [id(x) for x in new_ms] != [id(x) for x in ms]:
        obj["MediaSources"] = new_ms
        mc = obj.get("MediaSourceCount")
        if isinstance(mc, int) and not isinstance(mc, bool):
            obj["MediaSourceCount"] = len(new_ms)
        return True
    return False


def _season_count(series_id, uid, auth, prefix="/jellyfin/"):
    now = time.time()
    pfx = (prefix or "/jellyfin/").rstrip("/") + "/"
    user_scope = _norm_gid(uid) if uid else ("tok:" + _auth_key(auth))
    key = (pfx.lower(), _norm_gid(series_id), user_scope)
    with _SEASONS_LOCK:
        hit = _SEASONS.get(key)
        if hit and now - hit[1] < hit[2]:
            _SEASONS.move_to_end(key)
            return hit[0]
    path = "%sShows/%s/Seasons" % (pfx, urllib.parse.quote(str(series_id), safe=""))
    if uid:
        path += "?" + urllib.parse.urlencode({"UserId": uid})
    conn = http.client.HTTPConnection(*UPSTREAM, timeout=6)
    try:
        hdrs = {"Accept": "application/json"}
        if auth:
            hdrs["Authorization"] = auth
        conn.request("GET", path, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        if resp.status != 200:
            with _SEASONS_LOCK:
                _lru_put(_SEASONS, key, (None, now, 60.0), _SEASONS_MAX)
            return None
        body = json.loads(raw)
        if not isinstance(body, dict):
            return None
        n = int(body.get("TotalRecordCount") or len(body.get("Items") or []))
    except Exception as e:
        sys.stderr.write("pi-filter: seasons lookup failed %s (%s)\n" % (series_id, e))
        return None
    finally:
        conn.close()
    if n:
        with _SEASONS_LOCK:
            _lru_put(_SEASONS, key, (n, now, _SEASONS_TTL), _SEASONS_MAX)
    return n


def _fix_series(j, path, auth):
    """ChildCount on a Series = seasons, not episodes."""
    if not isinstance(j, dict):
        return False
    if j.get("Type") != "Series":
        return False
    cc = j.get("ChildCount")
    if not isinstance(cc, int) or cc <= 0:
        return False
    sid = j.get("Id")
    if not isinstance(sid, str):
        return False
    m = UID_RE.search(path)
    uid = m.group(1) if m else None
    if not uid:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
        uid = _qget(q, "userid") or None
    pfx = aios_enrich.mount_prefix(path) or "/jellyfin/"
    n = _season_count(sid, uid, auth, prefix=pfx)
    if not n or n == cc:
        return False
    j["ChildCount"] = n
    return True


DETAIL_BATCH_MAX = 8


def _fix_series_batch(j, path, auth):
    """Rewrite Series counts inside small Items[] batches (detail fetches).

    Moonfin renders seasonsCount only on the detail screen, and detail rows
    carry 1-3 ids; browse rows carry 25+. Skipping big rows keeps cold-cache
    lookups at 1-3 per request instead of 25.
    """
    if not isinstance(j, dict):
        return False
    items = j.get("Items")
    if not isinstance(items, list):
        return False
    series = [it for it in items
              if isinstance(it, dict) and it.get("Type") == "Series"
              and isinstance(it.get("ChildCount"), int)]
    if not series or len(series) > DETAIL_BATCH_MAX:
        return False
    changed = False
    for it in series:
        if _fix_series(it, path, auth):
            changed = True
    return changed


VIEW_AR = 0.6667   # our logo tiles are 800x1200


def _fix_view_ar(j):
    """My Media tiles: aios reports 16:9 for every view (PrimaryImageAspectRatio
    1.7777) and Moonfin refuses to draw landscape primary art on a poster tile
    (home_screen._resolveRowImageUrl: AR >= 1 -> no image), so the tiles render
    blank. Our logo art is portrait, so report the truth.
    """
    if not isinstance(j, dict):
        return False
    if j.get("Type") != "CollectionFolder":
        return False
    tags = j.get("ImageTags")
    if not isinstance(tags, dict) or not tags.get("Primary"):
        return False
    if j.get("PrimaryImageAspectRatio") == VIEW_AR:
        return False
    j["PrimaryImageAspectRatio"] = VIEW_AR
    return True

# --------------------------------------------------------------------------
# Genres= filter (AIOStreams ignores Genres on /Items)  +  genre sample merge
# --------------------------------------------------------------------------
TEXT_SUB_CODECS = {"srt", "subrip", "vtt", "webvtt", "ass", "ssa", "sub",
                   "smi", "sami", "mov_text"}
TEXT_SUB_RANK = {"subrip": 0, "srt": 0, "vtt": 1, "webvtt": 1, "ass": 2, "ssa": 2}
TIZEN_UA = re.compile(r"SMART-TV|Tizen", re.I)
# AVPlay only exposes 30 text tracks; on Tizen 4.0 a container carrying more
# glitches on every subtitle cue (video blocks + audio drops, same position on
# rewind). The Smart-TV client even slices its text-track map to 30
# (TIZEN_TEXT_TRACK_LIMIT), so sources above the cap are not offered there.
TIZEN_MAX_TEXT_TRACKS = 30

_GENRE_MAPS = OrderedDict()     # (prefix_low, uid, auth_key, inc) -> (ts, {name.low: gid})
_GENRE_MAP_TTL = 21600
_GENRE_MAP_LOCK = threading.Lock()
_GENRE_SAMPLES = OrderedDict()  # scoped sample key -> (ts, response)
_GENRE_SAMPLE_TTL = 600
_GENRE_SAMPLE_LOCK = threading.Lock()
# Single-genre answers (the TV's Genres page asks one query per genre, and
# AIOStreams' SortBy=Random takes ~1-2s each under load). Cached per user and
# exact query so the page opens instantly once warmed; the home genre-row
# sample request prewarms the page's shape in the background.
_SINGLE_CACHE = OrderedDict()   # (auth_key, path, canon query) -> (ts, response)
_SINGLE_TTL = 21600
_SINGLE_LOCK = threading.Lock()
_PREWARMED = OrderedDict()      # (auth_key, path_low, uid, names) -> (ts, ttl)
_PREWARM_LOCK = threading.Lock()


def _single_key(auth_k, path, qq):
    canon = tuple(sorted((k.lower(), tuple(v)) for k, v in qq.items()))
    return (auth_k, path, canon)


def _qget_all(q, key):
    low = key.lower()
    out = []
    for k, v in q.items():
        if k.lower() == low:
            out.extend(v)
    return out


def _prewarm_tv_genres(page_path, auth, uid, names):
    """Warm the Genres page's per-genre queries (Limit 5, Random) in the
    background. Runs once per user per name-list; failures are ignored."""
    if not uid or not page_path or len(names) < 4 or len(names) > 40:
        return
    ck = (_auth_key(auth), page_path.lower(), _norm_gid(uid), tuple(n.lower() for n in names))
    now = time.time()
    with _PREWARM_LOCK:
        hit = _PREWARMED.get(ck)
        if hit and now - hit[0] < hit[1]:
            _PREWARMED.move_to_end(ck)
            return
        _lru_put(_PREWARMED, ck, (now, 60.0), 100)  # short in-flight / failure cooldown

    def one(name):
        params = {
            "userId": uid, "Genres": name,
            "IncludeItemTypes": "Movie,Series,BoxSet",
            "ExcludeItemTypes": "Playlist,Episode,Season,Folder",
            "CollapseBoxSetItems": "true", "Recursive": "true",
            "Limit": "5", "SortBy": "Random", "EnableTotalRecordCount": "true",
            "Fields": "BackdropImageTags,ParentBackdropImageTags,ParentBackdropItemId",
        }
        try:
            return _genre_items_response(page_path + "?" + urllib.parse.urlencode(params), auth) is not None
        except Exception:
            return False

    with ThreadPoolExecutor(max_workers=4) as ex:
        ok = any(ex.map(one, names))
    if ok:
        with _PREWARM_LOCK:
            _lru_put(_PREWARMED, ck, (time.time(), _SINGLE_TTL), 100)


def _qget(q, key):
    for k, v in q.items():
        if k.lower() == key:
            return v[0] if v else ""
    return ""


def _genre_map(path, auth, q):
    inc = _qget(q, "includeitemtypes")
    uid = _qget(q, "userid")
    pfx = aios_enrich.mount_prefix(path)
    ck = (pfx.lower(), _norm_gid(uid), _auth_key(auth), inc)
    now = time.time()
    with _GENRE_MAP_LOCK:
        hit = _GENRE_MAPS.get(ck)
        if hit and now - hit[0] < _GENRE_MAP_TTL:
            _GENRE_MAPS.move_to_end(ck)
            return hit[1]
    extra = {"UserId": uid, "IncludeItemTypes": inc, "Recursive": "true"}
    data = aios_enrich.upstream_json(
        pfx + "Genres?" + urllib.parse.urlencode(extra), auth, timeout=20)
    items = data.get("Items") if isinstance(data, dict) else None
    out = {}
    for it in items or []:
        if not isinstance(it, dict):
            continue
        nm = it.get("Name")
        gid = it.get("Id")
        if isinstance(nm, str) and nm and gid and nm.lower() not in out:
            out[nm.lower()] = str(gid)
    if out:
        with _GENRE_MAP_LOCK:
            _lru_put(_GENRE_MAPS, ck, (now, out), 100)
    return out


def _tag_genre(it, name, gid):
    if not isinstance(it, dict):
        return
    genres = it.get("Genres")
    if not isinstance(genres, list):
        genres = []
    if not any(str(x).lower() == name.lower() for x in genres):
        genres = genres + [name]
    it["Genres"] = genres
    items = it.get("GenreItems")
    if not isinstance(items, list):
        items = []
    if not any(isinstance(x, dict) and str(x.get("Name", "")).lower() == name.lower()
               for x in items):
        items = items + [{"Name": name, "Id": gid}]
    it["GenreItems"] = items


def _has_genre_query(path):
    u = urllib.parse.urlparse(path)
    if not u.path.rstrip("/").lower().endswith("/items"):
        return False
    q = urllib.parse.parse_qs(u.query)
    return bool(_qget_all(q, "genres"))


def _genre_items_response(path, auth):
    """Answer a /Items?Genres=... request through GenreIds= (None -> fall back)."""
    if not auth:
        return None
    u = urllib.parse.urlparse(path)
    q = urllib.parse.parse_qs(u.query, keep_blank_values=True)
    names, seen_names = [], set()
    for raw in _qget_all(q, "genres"):
        for nm in raw.replace(",", "|").split("|"):
            nm = nm.strip()
            nl = nm.lower()
            if nm and nl not in seen_names:
                seen_names.add(nl)
                names.append(nm)
    if not names:
        return None
    try:
        gm = _genre_map(path, auth, q)
    except Exception:
        return None
    if not gm:
        return None
    if len(names) == 1:
        gid = gm.get(names[0].lower())
        if not gid:
            return None
        qq = {k: list(v) for k, v in q.items() if k.lower() not in ("genres", "genreids")}
        qq["GenreIds"] = [gid]
        ck1 = _single_key(_auth_key(auth), u.path, qq)
        now1 = time.time()
        with _SINGLE_LOCK:
            hit = _SINGLE_CACHE.get(ck1)
            if hit and now1 - hit[0] < _SINGLE_TTL:
                _SINGLE_CACHE.move_to_end(ck1)
                return hit[1]
        data = aios_enrich.upstream_json(
            u.path + "?" + urllib.parse.urlencode(qq, doseq=True), auth, timeout=30)
        if not isinstance(data, dict) or not isinstance(data.get("Items"), list):
            return None
        for it in data["Items"]:
            _tag_genre(it, names[0], gid)
        with _SINGLE_LOCK:
            _lru_put(_SINGLE_CACHE, ck1, (now1, data), 400)
        return data
    # The TV's genre-row sample request: many names, one Limit for the pool.
    # Fetch a handful of titles per genre in parallel and merge them, tagging
    # each with the genre it came from so pickRepresentative can match it.
    try:
        lim = int(_qget(q, "limit") or "8")
    except Exception:
        lim = 8
    per = 8 if lim >= 8 else max(1, lim)
    uid = _qget(q, "userid")
    ck = (_auth_key(auth), u.path.lower(), _norm_gid(uid),
          tuple(n.lower() for n in names),
          _qget(q, "includeitemtypes"), _qget(q, "sortby"),
          _qget(q, "fields"), _qget(q, "parentid"),
          _qget(q, "excludeitemtypes"), _qget(q, "collapseboxsetitems"),
          _qget(q, "recursive"), _qget(q, "filters"), per)
    now = time.time()
    with _GENRE_SAMPLE_LOCK:
        hit = _GENRE_SAMPLES.get(ck)
        if hit and now - hit[0] < _GENRE_SAMPLE_TTL:
            _GENRE_SAMPLES.move_to_end(ck)
            return hit[1]
    base = {k: list(v) for k, v in q.items()
            if k.lower() not in ("genres", "limit", "startindex", "genreids")}

    def fetch(name):
        gid = gm.get(name.lower())
        if not gid:
            return name, gid, []
        qq = {k: list(v) for k, v in base.items()}
        qq["GenreIds"] = [gid]
        qq["Limit"] = [str(per)]
        qq["StartIndex"] = ["0"]
        try:
            data = aios_enrich.upstream_json(
                u.path + "?" + urllib.parse.urlencode(qq, doseq=True), auth, timeout=20)
        except Exception:
            return name, gid, []
        items = data.get("Items") if isinstance(data, dict) else None
        return name, gid, items if isinstance(items, list) else []

    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(fetch, names))
    merged, by_id = [], {}
    for name, gid, items in results:
        for it in items:
            if not isinstance(it, dict):
                continue
            iid = it.get("Id")
            if isinstance(iid, str) and iid in by_id:
                _tag_genre(by_id[iid], name, gid)
            else:
                if isinstance(iid, str) and iid:
                    by_id[iid] = it
                _tag_genre(it, name, gid)
                merged.append(it)
    res = {"Items": merged, "TotalRecordCount": len(merged), "StartIndex": 0}
    with _GENRE_SAMPLE_LOCK:
        _lru_put(_GENRE_SAMPLES, ck, (now, res), 100)
    # The TV's home genre row just told us the user's genre list; warm the
    # Genres page's own per-genre queries so opening that tab is instant.
    if len(names) >= 4:
        threading.Thread(
            target=_prewarm_tv_genres,
            args=(u.path, auth, uid, names),
            daemon=True,
        ).start()
    return res

# ==========================================================================
# Bounded TTL + LRU cache with optional single-flight deduplication
# ==========================================================================

class _TTLCache:
    """Thread-safe bounded LRU cache with per-entry TTL (no cliff-evictions)."""

    def __init__(self, maxsize=5000):
        self._maxsize = maxsize
        self._data = OrderedDict()
        self._lock = threading.Lock()
        self._inflight = {}

    def get(self, key, default=None):
        now = time.time()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return default
            val, exp = entry
            if now >= exp:
                self._data.pop(key, None)
                return default
            self._data.move_to_end(key)
            return val

    def set(self, key, val, ttl):
        exp = time.time() + ttl
        with self._lock:
            self._data[key] = (val, exp)
            self._data.move_to_end(key)
            while len(self._data) > self._maxsize:
                self._data.popitem(last=False)

    def clear(self):
        with self._lock:
            self._data.clear()

    def get_or_load(self, key, loader, ttl, miss_ttl=None):
        """Deduplicate concurrent cold lookups for the same key."""
        sentinel = object()
        hit = self.get(key, sentinel)
        if hit is not sentinel:
            return hit
        with self._lock:
            entry = self._data.get(key)
            if entry is not None and time.time() < entry[1]:
                self._data.move_to_end(key)
                return entry[0]
            ev = self._inflight.get(key)
            leader = ev is None
            if leader:
                ev = threading.Event()
                self._inflight[key] = ev
        if not leader:
            ev.wait(timeout=10.0)
            hit = self.get(key, sentinel)
            return None if hit is sentinel else hit
        try:
            val = loader()
            use_ttl = ttl if (val or miss_ttl is None) else miss_ttl
            if use_ttl > 0:
                self.set(key, val, use_ttl)
            return val
        finally:
            with self._lock:
                self._inflight.pop(key, None)
                ev.set()


# ==========================================================================
# Precompiled patterns & platform capability constants
# ==========================================================================

TEXT_SUB_CODECS = frozenset({
    "srt", "subrip", "vtt", "webvtt", "ass", "ssa", "smi", "sami", "mov_text", "tx3g", "ttml",
})
IMAGE_SUB_CODECS = frozenset({
    "pgs", "pgssub", "hdmv_pgs_subtitle", "dvdsub", "dvd_subtitle",
    "dvbsub", "dvb_subtitle", "xsub", "vobsub", "sub",
})
TEXT_SUB_RANK = {"subrip": 0, "srt": 0, "vtt": 1, "webvtt": 1, "ass": 2, "ssa": 2}
TIZEN_UA = re.compile(r"SMART-TV|Tizen", re.I)
WEBOS = re.compile(r"Web0S|webOS", re.I)
# Separate Core phone apps (subject to H.264 lane) from Core TV/desktop native
# AVPlayer/Media3 apps (same audio limits as phones, but hardware HEVC/4K OK).
CORE_NATIVE_PHONE = re.compile(r'Client="Moonfin (?:for )?(?:iOS|Android)"', re.I)
CORE_NATIVE_TV = re.compile(r'Client="Moonfin (?:for )?(?:Android TV|tvOS|macOS)"', re.I)

TIZEN_MAX_TEXT_TRACKS = 30
ROKU_AAC_MAXCH = 6

# Subtitle / audio title classifiers
_RE_SIGNS_OR_FORCED = re.compile(
    r"(?<!non[- ])\b(?:forced|signs(?:\s*(?:&|and|\+)\s*songs)?|songs?\s*only|commentary|trivia|lyrics)\b", re.I
)
_RE_FULL_SUB = re.compile(r"\b(?:full|dialogue|dialog|complete)\b", re.I)
_RE_SDH = re.compile(r"\b(?:sdh|cc|hi|hearing[\s_-]*impaired)\b", re.I)
_RE_COMMENTARY = re.compile(r"\bcommentary\b", re.I)

# Path / header / GUID helpers (accept both 32-hex and hyphenated 36-char GUIDs)
_GUID = r"[0-9a-f]{32}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_RE_ITEM_HINT = re.compile(r"(?i)/items/(%s)(?:/|\?|$)" % _GUID)
_RE_PLAYBACKINFO = re.compile(r"(?i)^(.*/Items/)(%s)/PlaybackInfo/?$" % _GUID)
_RE_TMDB_PATH = re.compile(r"tmdb:(\d+)", re.I)
_RE_SERIES_IMDB = re.compile(r"/series/(tt\d+)/", re.I)
_RE_MOVIE_ID = re.compile(r"/movie/([^/]+)/", re.I)
_RE_TOKEN = re.compile(r'Token="([^"]+)"', re.I)
_RE_DEVICE_ID = re.compile(r'DeviceId="([^"]+)"', re.I)
_RE_EXT = re.compile(r"\.([a-z0-9]{2,4})$", re.I)
_RE_KNOWN_CONTS = frozenset({"mkv", "mp4", "m4v", "avi", "ts", "m2ts", "webm", "mov"})

_GENRE_MAPS = OrderedDict()
_GENRE_MAP_TTL = 21600
_GENRE_MAP_LOCK = threading.Lock()
_GENRE_SAMPLES = OrderedDict()
_GENRE_SAMPLE_TTL = 600
_GENRE_SAMPLE_LOCK = threading.Lock()

AUDIO_OK = {
    "tizen":     frozenset({"aac", "mp3", "ac3", "eac3", "opus", "vorbis", "pcm", "pcm_s16le", "wav"}),
    "webos":     frozenset({"aac", "mp3", "ac3", "eac3", "opus", "vorbis", "pcm", "pcm_s16le", "wav"}),
    "roku":      frozenset({"aac", "mp3", "mp2", "pcm", "pcm_s16le", "lpcm", "wav",
                            "flac", "opus", "vorbis", "alac", "aiff"}),
    "phone":     frozenset({"aac", "mp3", "ac3", "eac3", "opus", "vorbis"}),
    "native_tv": frozenset({"aac", "mp3", "ac3", "eac3", "opus", "vorbis"}),
    "browser":   frozenset({"aac", "mp3", "opus", "vorbis", "flac", "wav"}),
}
DV_DROP = frozenset({"tizen", "webos", "roku", "phone", "browser"})
VIDEO_OK = frozenset({"h264", "hevc", "vp9", "mpeg2video", "av1"})
RESTRICTED_VIDEO = frozenset({"roku", "phone", "browser"})
TV_DEFAULT_AUDIO_CLASSES = frozenset({"tizen", "webos", "roku"})

_VID_ALIAS = {
    "avc1": "h264", "avc": "h264", "x264": "h264", "h.264": "h264",
    "h265": "hevc", "hev1": "hevc", "hvc1": "hevc", "x265": "hevc", "h.265": "hevc",
    "av01": "av1", "vp09": "vp9",
}
_AUD_ALIAS = {
    "ec-3": "eac3", "eac-3": "eac3", "ddp": "eac3", "dd+": "eac3", "e-ac-3": "eac3",
    "ac-3": "ac3", "dd": "ac3",
    "dtshd": "dts", "dts-hd": "dts", "dts-hd ma": "dts", "dca": "dts",
    "mp4a": "aac", "aac_latm": "aac",
    "mlp": "truehd",
    "mpeg": "mp3", "mpga": "mp3",
    "lpcm": "pcm", "pcm_s16le": "pcm", "pcm_s24le": "pcm", "pcm_s16be": "pcm", "pcm_f32le": "pcm",
    "pcm_s20le": "pcm", "pcm_alaw": "pcm", "pcm_mulaw": "pcm",
}
_CONT_ALIAS = {"matroska": "mkv", "m4v": "mp4"}


def _norm_guid(gid):
    return str(gid or "").replace("-", "").lower()


def _codec_alias(codec, table):
    c = str(codec or "").strip().lower()
    return table.get(c, c)


def _client_class(ua, auth):
    """Platform class for capability/ranking tables (None = native desktop mpv)."""
    ua = ua or ""
    auth = auth or ""
    if TIZEN_UA.search(ua):
        return "tizen"
    if WEBOS.search(ua):
        return "webos"
    if ROKU.search(ua):
        return "roku"
    if MOONFIN_PHONE.search(auth) or CORE_NATIVE_PHONE.search(auth):
        return "phone"
    if CORE_NATIVE_TV.search(auth):
        return "native_tv"
    if BROWSER.search(ua) and not NATIVE.search(ua):
        return "browser"
    return None


def _limited(ua, auth=""):
    """Players restricted to the H.264 lane when no DeviceProfile overrides it."""
    return _client_class(ua, auth) in ("tizen", "webos", "roku", "phone", "browser")


def _bitrate_cap(ua, auth=""):
    """Streaming ceiling for the client class (native_tv shares phone's cap if unset)."""
    cls = _client_class(ua, auth)
    if cls in CLASS_BITRATE_CAP:
        return CLASS_BITRATE_CAP[cls]
    if cls == "native_tv" and "phone" in CLASS_BITRATE_CAP:
        return CLASS_BITRATE_CAP["phone"]
    return BITRATE_CAP


# ==========================================================================
# Language canonicalization & TMDB original-language lookup
# ==========================================================================

_LANG_IGNORE = frozenset({"", "und", "unknown", "none", "null", "zxx", "mis", "mul"})
_LANG_CANON = {}
for _canon, _codes in {
    "en": ("eng", "en", "english"),
    "ja": ("jpn", "ja", "jp", "japanese"),
    "fr": ("fra", "fre", "fr", "french"),
    "de": ("deu", "ger", "de", "german"),
    "tr": ("tur", "tr", "turkish"),
    "es": ("spa", "es", "spanish", "lat", "latino"),
    "it": ("ita", "it", "italian"),
    "pt": ("por", "pt", "pb", "pob", "portuguese"),
    "ru": ("rus", "ru", "russian"),
    "ko": ("kor", "ko", "korean"),
    "zh": ("zho", "chi", "zh", "cn", "yue", "cmn", "chinese", "mandarin", "cantonese"),
    "hi": ("hin", "hi", "hindi"),
    "ar": ("ara", "ar", "arabic"),
    "nl": ("nld", "dut", "nl", "dutch"),
    "pl": ("pol", "pl", "polish"),
    "sv": ("swe", "sv", "swedish"),
    "no": ("nor", "no", "nb", "nn", "nob", "nno", "norwegian"),
    "da": ("dan", "da", "danish"),
    "fi": ("fin", "fi", "finnish"),
    "he": ("heb", "he", "iw", "hebrew"),
    "th": ("tha", "th", "thai"),
    "vi": ("vie", "vi", "vietnamese"),
    "id": ("ind", "id", "in", "indonesian"),
    "ms": ("msa", "may", "ms", "malay"),
    "tl": ("tgl", "tl", "fil", "tagalog", "filipino"),
    "uk": ("ukr", "uk", "ukrainian"),
    "cs": ("ces", "cze", "cs", "czech"),
    "hu": ("hun", "hu", "hungarian"),
    "ro": ("ron", "rum", "ro", "mo", "romanian"),
    "el": ("ell", "gre", "el", "greek"),
    "fa": ("fas", "per", "fa", "persian"),
    "ur": ("urd", "ur", "urdu"),
    "bn": ("ben", "bn", "bengali"),
    "ta": ("tam", "ta", "tamil"),
    "te": ("tel", "te", "telugu"),
    "ml": ("mal", "ml", "malayalam"),
    "kn": ("kan", "kn", "kannada"),
    "mr": ("mar", "mr", "marathi"),
    "gu": ("guj", "gu", "gujarati"),
    "pa": ("pan", "pa", "punjabi"),
    "ca": ("cat", "ca", "catalan"),
    "hr": ("hrv", "hr", "croatian"),
    "sr": ("srp", "sr", "sh", "serbian"),
    "sl": ("slv", "sl", "slovenian"),
    "bg": ("bul", "bg", "bulgarian"),
    "lt": ("lit", "lt", "lithuanian"),
    "lv": ("lav", "lv", "latvian"),
    "et": ("est", "et", "estonian"),
    "is": ("isl", "is", "icelandic"),
    "eu": ("eus", "baq", "eu", "basque"),
    "gl": ("glg", "gl", "galician"),
}.items():
    for _code in _codes:
        _LANG_CANON[_code] = _canon

_TMDB_KEY = None
_ORIG_TTL = 21600
_ORIG_MISS_TTL = 30
_ORIG_NOID_TTL = 600
_ORIG_CACHE = _TTLCache(maxsize=5000)      # (kind, id) -> canonical lang or ""
_ITEM_ORIG = _TTLCache(maxsize=5000)       # norm_item_id -> canonical lang
_ORIG_TRIED = _TTLCache(maxsize=5000)      # norm_item_id -> True (negative cache)


def _norm_lang(code):
    """Canonical ISO-639-1 code; handles BCP-47 region tags like en-US / pt-BR."""
    c = str(code or "").strip().lower()
    if c in _LANG_IGNORE:
        return ""
    hit = _LANG_CANON.get(c)
    if hit:
        return hit
    if "-" in c or "_" in c:
        base = re.split(r"[-_]", c, maxsplit=1)[0]
        if base in _LANG_IGNORE:
            return ""
        return _LANG_CANON.get(base, base)
    return c


def _tmdb_key():
    global _TMDB_KEY
    if _TMDB_KEY is None:
        try:
            _TMDB_KEY = open("/opt/moonbase-lite/tmdb.key").read().strip()
        except OSError:
            _TMDB_KEY = ""
    return _TMDB_KEY


def _tmdb_get_json(url_path):
    keyv = _tmdb_key()
    if not keyv:
        return None
    sep = "&" if "?" in url_path else "?"
    url = "https://api.themoviedb.org/3/%s%sapi_key=%s" % (url_path, sep, keyv)
    try:
        with urllib.request.urlopen(url, timeout=3.5) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def _orig_from_tmdb(kind, tid):
    def _load():
        data = _tmdb_get_json("%s/%s" % (kind, tid))
        return _norm_lang((data or {}).get("original_language")) if isinstance(data, dict) else ""

    lang = _ORIG_CACHE.get_or_load((kind, str(tid)), _load, _ORIG_TTL, miss_ttl=_ORIG_MISS_TTL)
    return lang or None


def _orig_from_imdb(imdb_id, prefer_kind=None):
    def _load():
        data = _tmdb_get_json("find/%s?external_source=imdb_id" % imdb_id)
        if not isinstance(data, dict):
            return ""
        order = ("tv_results", "movie_results") if prefer_kind == "tv" else ("movie_results", "tv_results")
        for bucket in order:
            rows = data.get(bucket) or []
            if rows and isinstance(rows[0], dict):
                got = _norm_lang(rows[0].get("original_language"))
                if got:
                    return got
        return ""

    lang = _ORIG_CACHE.get_or_load(("imdb", str(imdb_id)), _load, _ORIG_TTL, miss_ttl=_ORIG_MISS_TTL)
    return lang or None


def _orig_lang(item, item_hint=None):
    """Original language of the title for a MediaSources payload, or None.

    Resolves from tmdb:<id> in Path, ProviderIds.Tmdb (Movie/Series), or IMDb
    tt<id> (via TMDB /find), and caches by normalized Jellyfin item ID so
    Path-less PlaybackInfo requests reuse the lookup.
    """
    item = item if isinstance(item, dict) else {}
    norm_id = _norm_guid(item.get("Id") or item_hint)
    path = str(item.get("Path") or "")
    itype = str(item.get("Type") or "")
    is_tv = ("/series/" in path.lower() or bool(item.get("SeriesName"))
             or itype in ("Episode", "Series"))
    kind = "tv" if is_tv else "movie"

    lang = None
    m = _RE_TMDB_PATH.search(path)
    if m:
        lang = _orig_from_tmdb(kind, m.group(1))
    else:
        pids = item.get("ProviderIds") or {}
        if itype in ("Movie", "Series") and pids.get("Tmdb"):
            lang = _orig_from_tmdb(kind, str(pids["Tmdb"]))
        else:
            sm = _RE_SERIES_IMDB.search(path)
            imdb = sm.group(1) if sm else (
                str(pids["Imdb"]) if itype in ("Movie", "Series") and pids.get("Imdb") else None
            )
            if not imdb:
                mm = _RE_MOVIE_ID.search(path)
                if mm and mm.group(1).lower().startswith("tt"):
                    imdb = mm.group(1)
            if imdb:
                lang = _orig_from_imdb(imdb, prefer_kind=kind)

    if lang:
        if norm_id:
            _ITEM_ORIG.set(norm_id, lang, _ORIG_TTL)
        return lang
    if norm_id:
        return _ITEM_ORIG.get(norm_id)
    return None


def _has_ext_id(item):
    if not isinstance(item, dict):
        return False
    path = str(item.get("Path") or "")
    if _RE_TMDB_PATH.search(path) or _RE_SERIES_IMDB.search(path):
        return True
    mm = _RE_MOVIE_ID.search(path)
    if mm and mm.group(1).lower().startswith("tt"):
        return True
    pids = item.get("ProviderIds") or {}
    return bool(pids.get("Tmdb") or pids.get("Imdb"))


# ==========================================================================
# Client DeviceProfile parsing & per-device cache
# ==========================================================================

_CAPS_TTL = 21600
_CAPS = _TTLCache(maxsize=500)


def _token_key(auth):
    """Cache key combining Token + DeviceId (so shared tokens don't clobber caps)."""
    auth = auth or ""
    tm = _RE_TOKEN.search(auth)
    tok = tm.group(1) if tm else auth
    if not tok:
        return ""
    dm = _RE_DEVICE_ID.search(auth)
    raw = "%s|%s" % (tok, dm.group(1)) if dm else tok
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def _ci(d, key, default=None):
    """Case-insensitive dict get (BrightScript retries lowercase keys)."""
    if not isinstance(d, dict):
        return default
    if key in d:
        return d[key]
    low = key.lower()
    for k, v in d.items():
        if isinstance(k, str) and k.lower() == low:
            return v
    return default


def _profile_caps(dp):
    """Per-container direct-play caps from a Jellyfin DeviceProfile, or None."""
    if not isinstance(dp, dict):
        return None
    raw_dpp = _ci(dp, "DirectPlayProfiles")
    raw_silo = _ci(dp, "SiloDirectPlayProfiles")
    dpp = raw_dpp
    if not isinstance(dpp, list) or not dpp:
        dpp = raw_silo
    if not isinstance(dpp, list) or not dpp:
        if isinstance(raw_dpp, list) or isinstance(raw_silo, list):
            return {"containers": {}, "maxch": {}, "maxw": {}, "maxh": {}, "max_bitdepth": {},
                    "out_maxch": None, "disabled_video": set(), "disabled_ranges": {}}
        return None

    conts = {}
    for p in dpp:
        if not isinstance(p, dict) or str(_ci(p, "Type") or "").lower() != "video":
            continue
        cl = str(_ci(p, "Container") or "").strip().lower()
        c_list = [x.strip() for x in cl.split(",") if x.strip()] if cl else ["*"]

        v = _ci(p, "VideoCodec")
        vset = (
            {_codec_alias(x, _VID_ALIAS) for x in v.split(",") if x.strip()}
            if isinstance(v, str) and v.strip() else None
        )
        a = _ci(p, "AudioCodec")
        aset = (
            {_codec_alias(x, _AUD_ALIAS) for x in a.split(",") if x.strip()}
            if isinstance(a, str) and a.strip() else None
        )

        for c in c_list:
            c = _CONT_ALIAS.get(c, c)
            e = conts.get(c)
            if e is None:
                conts[c] = {
                    "video": set(vset) if vset is not None else None,
                    "audio": set(aset) if aset is not None else None,
                    "any_video": vset is None,
                    "any_audio": aset is None,
                }
            else:
                if vset is None:
                    e["any_video"] = True
                    e["video"] = None
                elif not e["any_video"]:
                    e["video"] = (e["video"] | vset) if e["video"] is not None else set(vset)
                if aset is None:
                    e["any_audio"] = True
                    e["audio"] = None
                elif not e["any_audio"]:
                    e["audio"] = (e["audio"] | aset) if e["audio"] is not None else set(aset)

    if not conts:
        return None

    # Normalize away internal flags into clean {video, audio} sets (None = any)
    clean_conts = {
        c: {"video": None if e["any_video"] else e["video"],
            "audio": None if e["any_audio"] else e["audio"]}
        for c, e in conts.items()
    }

    maxch, maxw, maxh, max_bitdepth = {}, {}, {}, {}
    disabled_video = set()
    disabled_ranges = {}
    for cp in _ci(dp, "CodecProfiles") or []:
        if not isinstance(cp, dict):
            continue
        if _ci(cp, "Container") or _ci(cp, "ApplyConditions"):
            continue
        t = str(_ci(cp, "Type") or "").lower()
        raw_codecs = str(_ci(cp, "Codec") or "").strip().lower()
        if t in ("videoaudio", "audio"):
            codecs = ([_codec_alias(x, _AUD_ALIAS) for x in raw_codecs.split(",") if x.strip()]
                      if raw_codecs else ["*"])
        elif t == "video":
            codecs = ([_codec_alias(x, _VID_ALIAS) for x in raw_codecs.split(",") if x.strip()]
                      if raw_codecs else ["*"])
        else:
            continue
        for cond in _ci(cp, "Conditions") or []:
            if not isinstance(cond, dict):
                continue
            cname = str(_ci(cond, "Condition") or "").lower()
            prop = str(_ci(cond, "Property") or "").lower()
            raw_val = _ci(cond, "Value")
            if (t == "video" and cname == "equals" and prop == "videoprofile"
                    and str(raw_val or "").strip().lower() == "none"):
                disabled_video.update(codecs)
                continue
            if (t == "video" and cname == "notequals"
                    and prop == "videorangetype" and raw_val):
                for tok in str(raw_val).split("|"):
                    tk = _range_key(tok)
                    if tk:
                        for codec in codecs:
                            disabled_ranges.setdefault(codec, set()).add(tk)
                continue
            if cname != "lessthanequal":
                continue
            try:
                val = int(raw_val)
            except (TypeError, ValueError):
                continue
            if val <= 0:
                continue
            for codec in codecs:
                if t in ("videoaudio", "audio"):
                    if prop == "audiochannels" and (codec not in maxch or val < maxch[codec]):
                        maxch[codec] = val
                elif prop == "width" and (codec not in maxw or val < maxw[codec]):
                    maxw[codec] = val
                elif prop == "height" and (codec not in maxh or val < maxh[codec]):
                    maxh[codec] = val
                elif t == "video" and prop == "videobitdepth" and (codec not in max_bitdepth or val < max_bitdepth[codec]):
                    max_bitdepth[codec] = val

    out_maxch = None
    for tp in _ci(dp, "TranscodingProfiles") or []:
        if not isinstance(tp, dict) or str(_ci(tp, "Type") or "").lower() != "video":
            continue
        try:
            v = int(_ci(tp, "MaxAudioChannels"))
        except (TypeError, ValueError):
            continue
        if v > 0 and (out_maxch is None or v < out_maxch):
            out_maxch = v

    return {
        "containers": clean_conts,
        "maxch": maxch,
        "maxw": maxw,
        "maxh": maxh,
        "max_bitdepth": max_bitdepth,
        "out_maxch": out_maxch,
        "disabled_video": disabled_video,
        "disabled_ranges": disabled_ranges,
    }


def _caps_from_body(req_body):
    if not req_body:
        return None
    try:
        b = json.loads(req_body if isinstance(req_body, str) else req_body.decode("utf-8", "ignore"))
    except Exception:
        return None
    return _profile_caps(_ci(b, "DeviceProfile")) if isinstance(b, dict) else None


def _caps_store(auth, caps, cls=None):
    tk = _token_key(auth)
    k = (tk, cls or "all")
    if not caps or not tk:
        return
    prev = _CAPS.get(k)
    _CAPS.set(k, caps, _CAPS_TTL)
    if prev != caps:
        e = caps["containers"].get("mkv") or caps["containers"].get("*") or {}
        sys.stderr.write(
            "pi-filter: device profile %s mkv audio=%s video=%s maxch=%s out=%s\n"
            % (tk[:6], sorted(e.get("audio") or []), sorted(e.get("video") or []),
               caps.get("maxch"), caps.get("out_maxch"))
        )


def _caps_get(auth, cls=None):
    tk = _token_key(auth)
    return _CAPS.get((tk, cls or "all")) if tk else None


# ==========================================================================
# Release-group trust (engine SQLite)
# ==========================================================================

_QUALITY_BONUS = {
    "bluray remux": 3, "remux": 3,
    "bluray": 2, "bdrip": 2, "brrip": 2,
    "web-dl": 1, "webrip": 1,
}
AIOS_DB = "/opt/aiostreams/data/db.sqlite"
_TRUST = {"at": 0.0, "ttl": 0.0, "groups": frozenset(), "lock": threading.Lock()}
_USENET_JUNK_SUFFIX = re.compile(
    r"(?:-(?:AsRequested|Obfuscated|Scrambled|xpost|postbot|BUYMORE|RP))+$", re.I
)
_GROUP_RE = re.compile(
    r"-([A-Za-z0-9@_]{2,24})(?:\.(?:mkv|mp4|m4v|avi|ts|m2ts|webm|mov|nzb|rar))?$", re.I
)
_NON_GROUP_TOKENS = frozenset({
    "dl", "rip", "hdr", "sdr", "10bit", "8bit", "x264", "x265", "h264", "h265",
    "hevc", "avc", "aac", "ac3", "eac3", "dts", "ddp", "remux", "bluray",
    "webrip", "web", "hd", "uhd", "proper", "repack", "internal", "multi", "dual",
    "2160p", "1080p", "720p", "480p", "4k", "eng", "jap", "jpn", "esub", "subs",
    "amzn", "nf", "dsnp", "hmax", "atvp",
})


def _group_of(name):
    s = str(name or "").strip()
    if not s:
        return ""
    s = re.sub(r"\.(?:mkv|mp4|m4v|avi|ts|m2ts|webm|mov|nzb|rar)$", "", s, flags=re.I).strip()
    # "-NanDesuKa (FUNi)" -> group token is the hyphen name before the alias
    s = re.sub(r"\s*\([A-Za-z0-9@_.-]{1,24}\)\s*$", "", s).strip()
    s = _USENET_JUNK_SUFFIX.sub("", s)
    m = _GROUP_RE.search(s)
    if not m:
        return ""
    g = m.group(1).lower()
    return "" if g in _NON_GROUP_TOKENS else g


def _trusted_groups():
    """Case-insensitive release groups with proven playback history.

    Preserves previous trust set and retries after 60s on transient SQLite lock
    errors instead of wiping trust for an hour.
    """
    now = time.time()
    with _TRUST["lock"]:
        if now - _TRUST["at"] < _TRUST["ttl"]:
            return _TRUST["groups"]
        prev = _TRUST["groups"]

    groups = None
    con = None
    try:
        con = sqlite3.connect("file:%s?mode=ro" % AIOS_DB, uri=True, timeout=3)
        con.execute("PRAGMA busy_timeout = 2000")
        ago = int((now - 30 * 86400) * 1000)
        ok, bad = {}, {}
        for fn, in con.execute(
            "SELECT filename FROM stream_sessions "
            "WHERE started_at >= ? AND bytes_served >= 200000000", (ago,)
        ):
            g = _group_of(fn)
            if g:
                ok[g] = ok.get(g, 0) + 1
        for nm, in con.execute(
            "SELECT name FROM usenet_library "
            "WHERE status='failed' AND error_code = 'archive_damaged' "
            "AND added_at >= ?", (ago,)
        ):
            g = _group_of(nm)
            if g:
                bad[g] = bad.get(g, 0) + 1
        groups = frozenset(g for g, n in ok.items() if n >= 2 and bad.get(g, 0) * 5 <= n)
    except Exception:
        groups = None
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass

    with _TRUST["lock"]:
        _TRUST["at"] = now
        if groups is not None:
            _TRUST["groups"] = groups
            _TRUST["ttl"] = 3600.0
        else:
            _TRUST["groups"] = prev
            _TRUST["ttl"] = 60.0
        return _TRUST["groups"]


# ==========================================================================
# Single-pass MediaSource feature extraction & unified playability
# ==========================================================================

def _is_text_sub_stream(s):
    """True only for a Subtitle stream with a known text codec (indexer stubs have Codec=None)."""
    if not isinstance(s, dict):
        return False
    if s.get("IsTextSubtitleStream") is False:
        return False
    codec = str(s.get("Codec") or "").strip().lower()
    return bool(codec) and codec in TEXT_SUB_CODECS


def _is_full_text_sub(s):
    """True if Subtitle stream is a non-forced, non-signs-only text track."""
    if s.get("IsForced"):
        return False
    if not _is_text_sub_stream(s):
        return False
    title = str(s.get("Title") or s.get("DisplayTitle") or "")
    if title and _RE_SIGNS_OR_FORCED.search(title) and not _RE_FULL_SUB.search(title):
        return False
    return True


def _derived_bitrate(ms):
    try:
        br = int(ms.get("Bitrate") or 0)
    except (TypeError, ValueError):
        br = 0
    if br > 0:
        return br
    try:
        size = int(ms.get("Size") or 0)
        ticks = int(ms.get("RunTimeTicks") or 0)
        if size > 0 and ticks > 0:
            return int(size * 8 / (ticks / 10_000_000.0))
    except (TypeError, ValueError, ZeroDivisionError):
        pass
    return 0


def _pick_default_audio(ms, streams=None):
    audio = [s for s in (streams if streams is not None else (ms.get("MediaStreams") or []))
             if isinstance(s, dict) and s.get("Type") == "Audio"]
    if not audio:
        return None
    idx = ms.get("DefaultAudioStreamIndex")
    if idx is not None:
        for s in audio:
            if s.get("Index") == idx:
                return s
    return next((s for s in audio if s.get("IsDefault")), None) or audio[0]


# Probed-track cache: msid -> (now, ttl, payload). Overlay real probed MediaStreams
# from our loopback probe onto offered ms dicts so detail & PlaybackInfo reuse them.
_PROBED_TRACKS = OrderedDict()
_PROBED_TRACKS_MAX = 4000
_PROBED_TRACKS_LOCK = threading.Lock()
_PROBE_TRIED = OrderedDict()
_PROBE_COOL = OrderedDict()          # transient loopback failures -> brief cooldown only, no hint demotion
_PROBE_TRIED_MAX = 4000
_PROBE_TRIED_LOCK = threading.Lock()
_PROBE_COOL_LOCK = threading.Lock()


def _ms_msid(ms):
    if not isinstance(ms, dict):
        return ""
    m = ms.get("ETag")
    if m:
        return str(m)
    ai = ms.get("aiostreams")
    if isinstance(ai, dict) and ai.get("id"):
        return str(ai["id"])
    return ""


def _cache_get(d, key, lock):
    if not key:
        return None
    now = time.monotonic()
    with lock:
        hit = d.get(key)
        if not hit:
            return None
        if now - hit[0] >= hit[1]:
            d.pop(key, None)
            return None
        d.move_to_end(key)
        return hit[2]


def _cache_put(d, key, val, ttl, cap, lock):
    if not key:
        return
    with lock:
        _lru_put(d, key, (time.monotonic(), ttl, val), cap)


def _probed_payload(ms):
    return {
        "streams": ms.get("MediaStreams"),
        "dflt_aud": ms.get("DefaultAudioStreamIndex"),
        "dflt_sub": ms.get("DefaultSubtitleStreamIndex"),
        "bitrate": ms.get("Bitrate"),
        "size": ms.get("Size"),
        "ticks": ms.get("RunTimeTicks"),
    }


# Tier 1: AIOStreams' own probed media_info store (SQLite). Many releases carry indexer
# track stubs (audioTracks entries without Language/Codec) that make AIOStreams skip both
# stored probes and play-wait probes (hasTrackLists check). Reading stored probe records
# directly restores real track languages/codecs with zero HTTP calls and zero latency.
_MI_DB = "/opt/aiostreams/data/db.sqlite"
_MI_ZDICT_B64 = "eNq1Vu9r2zAQ/VeCPm3MK5asOGm+dQulgw5K229jDMVWbK3+ISTbXTr2v+8UN429OT4XtkBCJJ2f3r17d8lPEpVFJVQhDVmRvGy8XHMv58ILEg1v5uXfGfFIXBtRqbIgK7Zg7IwvPGLVkyQruuQ+ZQGfhx7ZqAqiYHPO/UXAqEeiVOhKGktWW5FZ+cv72b9PVKa0D8J7lJucdMMrU0uPAFz0AKsvX92TqojlD7LyIa6MZQTPpyzk8Jg25VZlcC+5UklKukT8/Qv4y62os+oFeKddeKNiWUL8o4qrFHI5ZxCaSgCBSOovYbXVcD8Lzs4Xoc+Cw+fSI6JJLk+dwf1rqR0kLLT6IbPL0kCycOWubjjztUu2zEpzY1QujJIARDbVwj8/HNyKInEUq+awc6dFJP8MuzeisNu9mId9YbWMqltXLtil4aoNBsXuRQI7ooko7GSykRlZcaiSkdtLI3JHgnsgM5Qgg7viTtUGtJdN1NP+M1R1Rn0yUewAjHMUm9HwRWzeEZd3xaT+CTWpDwwGFWU+86dI6uKKaEBVm4Mjmb/kp5R91pHOg56QdEBIUKa5Oei1dKvr9mHonTQ21L/J6mfvdzSnR83dSRr3VF+X2WY3u4eDq/Xs3axdXlR5aR03yLgW+6RlkZysjKhjVbbtVxQys3tyz4trsStrJ/XizLnGilxn8nbfXHwJrdUhyo5E48r2Wd7fvQd+ny+GSFWq2gd9LPNcwnAwu30dXhYY2fBvsvMz+saC394ilIMjZSmiYEDZtUpUJbKZK82YvlaLTirX4JFidpFLoyJRdCdSyNuB9D+y4cds2mQ6/LZGdmm47hulwf6mYcHO+w4e4zDvcBD9AXH9sU/pu3bK/HMGYWdGxXnzTSf2m603bWlG7He3vuoqxN2vmhtQMEyK5FOuhTKuk3tmfMHt3L843g/HRumxS2GSufkAo6/9gsMvx+F1aTrwH4x4UpkSHaGHMM9fK9lpKOqP83vukxEAOplM6+kxLDZOJpEGAQgmk4EpgWDxSZUbAZhPJhNDu4xjhRiZDAFYTCYTPWFlQjyd1oh/6XQDmzofx2KIgRPMdGy6gasaKTlDDGwfMTLTDRxjU4IhBi4wA7PpBt4qjAxiYFNbBGC6gesHLDHMwHKDAEw3sDDInAkQA6eYtMErDJxiZBADNwoxcPCKCVzECBZi4FzsEIDpBn7AmiFADNz7dzQI8IoJnKohrN+nWTGI"
_MI_ZDICT = None
_MI_INDEX = {}                  # stem -> list of (origin, size, rk, info_bytes)
_MI_INDEX_TS = 0.0
_MI_INDEX_LOCK = threading.Lock()
_MI_DECODED = OrderedDict()     # rk -> (now, 86400, tracks_obj_or_None)
_MI_DECODED_MAX = 12000
_MI_DECODED_LOCK = threading.Lock()
_MI_DISABLE = False
_MEDIA_EXTS_RE = re.compile(r"\.(?:mkv|mp4|m4v|avi|ts|m2ts|webm|mov)$", re.I)


def _mi_zdict():
    global _MI_ZDICT
    if _MI_ZDICT is None:
        _MI_ZDICT = zlib.decompress(base64.b64decode(_MI_ZDICT_B64))
    return _MI_ZDICT


def _mi_stem(name):
    s = urllib.parse.unquote(str(name or "").strip())
    if "/" in s or "\\" in s:
        s = re.split(r"[/\\]", s)[-1]
    s = s.split("?", 1)[0]
    s = _MEDIA_EXTS_RE.sub("", s)
    return s.strip().lower()


_UL_INDEX = {}
_UL_INDEX_TS = 0.0
_UL_INDEX_LOCK = threading.Lock()


def _ul_key(name):
    """Separator-normalized release stem so underscores in filenames match spaces in usenet_library.name."""
    return re.sub(r"[._\s]+", " ", _mi_stem(name)).strip()


def _ul_index():
    """stem -> set(status) from AIOStreams usenet_library (local read-only SQLite, 60s cache, fail-open)."""
    global _UL_INDEX, _UL_INDEX_TS
    if _MI_DISABLE:
        return {}
    now = time.monotonic()
    if now - _UL_INDEX_TS < 60.0:
        return _UL_INDEX
    if not _UL_INDEX_LOCK.acquire(blocking=False):
        return _UL_INDEX
    try:
        if time.monotonic() - _UL_INDEX_TS < 60.0:
            return _UL_INDEX
        idx = {}
        conn = sqlite3.connect("file:%s?mode=ro" % _MI_DB, uri=True, timeout=2)
        try:
            for nm, st in conn.execute("SELECT name, status FROM usenet_library"):
                st_n = _ul_key(nm)
                if len(st_n) >= 8:
                    idx.setdefault(st_n, set()).add(str(st or ""))
        finally:
            conn.close()
        _UL_INDEX = idx
        _UL_INDEX_TS = time.monotonic()
    except Exception:
        # Keep last good index (empty initially); retry after 15s backoff
        _UL_INDEX_TS = time.monotonic() - 45.0
    finally:
        _UL_INDEX_LOCK.release()
    return _UL_INDEX


def _ul_state(info):
    """'available' if cached & imported in usenet_library, 'failed' if every library row for this release failed, else None."""
    st_n = info.get("ul_stem") or ""
    if not st_n:
        return None
    sts = _ul_index().get(st_n)
    if not sts:
        return None
    if "available" in sts:
        return "available"
    if "failed" in sts and not (sts - {"failed"}):
        return "failed"
    return None


def _mi_index():
    global _MI_INDEX, _MI_INDEX_TS
    if _MI_DISABLE:
        return {}
    now = time.monotonic()
    if now - _MI_INDEX_TS < 60.0:
        return _MI_INDEX
    if not _MI_INDEX_LOCK.acquire(blocking=False):
        return _MI_INDEX
    try:
        if time.monotonic() - _MI_INDEX_TS < 60.0:
            return _MI_INDEX
        idx = {}
        conn = sqlite3.connect("file:%s?mode=ro" % _MI_DB, uri=True, timeout=2)
        try:
            cur = conn.execute("SELECT release_key, file, origin, size, info FROM media_info WHERE version = 1")
            for rk, fn, origin, size, info in cur:
                st = _mi_stem(fn)
                if len(st) < 12 or st.startswith("sample"):
                    continue
                b = info.encode() if isinstance(info, str) else bytes(info)
                lst = idx.get(st)
                if lst is None:
                    idx[st] = [(origin or "", int(size or 0), rk or "", b)]
                elif len(lst) < 8 and not any(x[2] == (rk or "") and x[0] == (origin or "") for x in lst):
                    lst.append((origin or "", int(size or 0), rk or "", b))
        finally:
            conn.close()
        _MI_INDEX = idx
        _MI_INDEX_TS = time.monotonic()
    except Exception:
        _MI_INDEX_TS = time.monotonic() - 45.0
    finally:
        _MI_INDEX_LOCK.release()
    return _MI_INDEX




def _mi_tracks_for(rk, info_bytes):
    now = time.monotonic()
    ckey = (rk, info_bytes)
    with _MI_DECODED_LOCK:
        hit = _MI_DECODED.get(ckey)
        if hit and now - hit[0] < hit[1]:
            _MI_DECODED.move_to_end(ckey)
            return hit[2]
    val = None
    try:
        if info_bytes[:1] == b"\x01":
            d = zlib.decompressobj(-15, zdict=_mi_zdict())
            raw = d.decompress(info_bytes[1:]) + d.flush()
        else:
            raw = info_bytes
        parsed = json.loads(raw.decode("utf-8"))
        if isinstance(parsed, dict) and isinstance(parsed.get("tracks"), list):
            val = (parsed["tracks"], parsed.get("bitrate"))
    except Exception:
        val = None
    entry = val if val is not None else False
    with _MI_DECODED_LOCK:
        _lru_put(_MI_DECODED, ckey, (time.monotonic(), 3600.0 if val is not None else 300.0, entry), _MI_DECODED_MAX)
    return entry


def _mi_streams_payload(ms, tracks, rec_bitrate):
    aud_t = [t for t in tracks if isinstance(t, dict) and t.get("type") == "audio"]
    if not aud_t:
        return None
    # Only overlay real probed track info (at least one audio track carries language or codec)
    if not any(t.get("language") or t.get("codec") for t in aud_t):
        return None
    aud_t.sort(key=lambda t: (t.get("index") if isinstance(t.get("index"), int) else 0))
    sub_t = sorted([t for t in tracks if isinstance(t, dict) and t.get("type") == "subtitle"],
                   key=lambda t: (t.get("index") if isinstance(t.get("index"), int) else 0))
    vrow = next((s for s in (ms.get("MediaStreams") or []) if isinstance(s, dict) and s.get("Type") == "Video"), None)
    rows_c = []
    for i_t, t in enumerate(aud_t):
        lang = str(t.get("language") or "").strip() or None
        codec = _codec_alias(t.get("codec"), _AUD_ALIAS) or None
        title = t.get("title")
        row = {
            "Type": "Audio",
            "Codec": codec,
            "Language": lang,
            "DisplayTitle": title or lang or codec or "Audio",
            "IsDefault": bool(t.get("default")),
            "IsTextSubtitleStream": False,
            "IsHearingImpaired": bool(t.get("hearingImpaired")),
        }
        ch = _channels(t.get("channels"))
        if ch > 0:
            row["Channels"] = ch
        if title:
            row["Title"] = title
        if t.get("commentary"):
            row["IsCommentary"] = True
        if t.get("original"):
            row["IsOriginal"] = True
        tidx = t.get("index") if isinstance(t.get("index"), int) else (1000 + i_t)
        rows_c.append((tidx, row))
    for i_t, t in enumerate(sub_t):
        codec = str(t.get("codec") or "").strip().lower()
        lang = str(t.get("language") or "").strip() or None
        row = {
            "Type": "Subtitle",
            "Codec": codec or None,
            "Language": lang,
            "IsForced": bool(t.get("forced")),
            "IsDefault": bool(t.get("default")),
            "IsTextSubtitleStream": codec in TEXT_SUB_CODECS,
        }
        if t.get("title"):
            row["Title"] = t["title"]
        tidx = t.get("index") if isinstance(t.get("index"), int) else (2000 + i_t)
        rows_c.append((tidx, row))
    if vrow is not None:
        rows_c.append((-1, dict(vrow)))
    rows_c.sort(key=lambda pair: pair[0])
    streams = []
    for i, (_ti, row) in enumerate(rows_c):
        row["Index"] = i
        streams.append(row)
    audio_rows = [s for s in streams if s["Type"] == "Audio"]
    dflt_a = next((s["Index"] for s in audio_rows if s.get("IsDefault")), audio_rows[0]["Index"])
    dflt_s = next((s["Index"] for s in streams if s["Type"] == "Subtitle" and s.get("IsDefault") and not s.get("IsForced")), -1)
    return {
        "streams": streams,
        "dflt_aud": dflt_a,
        "dflt_sub": dflt_s,
        "bitrate": rec_bitrate or None,
        "size": None,
        "ticks": None,
        "probe_src": True,
    }


def _mi_lookup(ms):
    if _MI_DISABLE or not isinstance(ms, dict):
        return None
    meta = ms.get("aiostreams") if isinstance(ms.get("aiostreams"), dict) else {}
    # If AIOStreams already applied full probe tracks with all audio languages present, keep them.
    if meta.get("mediaInfoQuality") == "probe":
        auds = [s for s in (ms.get("MediaStreams") or []) if isinstance(s, dict) and s.get("Type") == "Audio"]
        if auds and all(s.get("Language") for s in auds):
            return None
    stems = []
    for cand in (meta.get("filename"), ms.get("Path")):
        st = _mi_stem(cand)
        if len(st) >= 12 and not st.startswith("sample") and st not in stems:
            stems.append(st)
    if not stems:
        return None
    idx = _mi_index()
    cands = []
    for st in stems:
        for row in idx.get(st) or ():
            cands.append(row)
    if not cands:
        return None
    try:
        ms_size = int(ms.get("Size") or 0)
    except (TypeError, ValueError):
        ms_size = 0
    # Prefer local origin, then closest size to this upload.
    cands.sort(key=lambda r: (0 if r[0] == "local" else 1, abs(r[1] - ms_size) if (r[1] and ms_size) else 0))
    for _origin, _size, rk, info_bytes in cands[:4]:
        parsed = _mi_tracks_for(rk, info_bytes)
        if not parsed:
            continue
        tracks, rec_br = parsed
        p = _mi_streams_payload(ms, tracks, rec_br)
        if p is not None:
            return p
    return None


def _hydrate_ms_inplace(ms):
    if not isinstance(ms, dict):
        return False
    msid = _ms_msid(ms)
    p = _cache_get(_PROBED_TRACKS, msid, _PROBED_TRACKS_LOCK)
    if not p:
        try:
            p = _mi_lookup(ms)
        except Exception:
            p = None
        if p and msid:
            _cache_put(_PROBED_TRACKS, msid, p, 900, _PROBED_TRACKS_MAX, _PROBED_TRACKS_LOCK)
    if not p or not isinstance(p.get("streams"), list):
        return False
    if ms.get("MediaStreams") == p["streams"]:
        return False
    ms["MediaStreams"] = [dict(s) for s in p["streams"]]
    if isinstance(ms.get("aiostreams"), dict) and any(isinstance(s, dict) and s.get("Language") for s in p["streams"] if s.get("Type") == "Audio"):
        ms["aiostreams"] = dict(ms["aiostreams"], mediaInfoQuality="probe")
    for dst_k, pk in (("DefaultAudioStreamIndex", "dflt_aud"), ("DefaultSubtitleStreamIndex", "dflt_sub"),
                      ("Bitrate", "bitrate"), ("Size", "size"), ("RunTimeTicks", "ticks")):
        if p.get(pk) is not None:
            ms[dst_k] = p[pk]
    return True


def _is_full_sub_stream(s, pgs=True):
    if _is_full_text_sub(s):
        return True
    if not pgs or s.get("IsForced"):
        return False
    codec = str(s.get("Codec") or "").strip().lower()
    if codec not in IMAGE_SUB_CODECS:
        return False
    title = str(s.get("Title") or s.get("DisplayTitle") or "")
    if title and _RE_SIGNS_OR_FORCED.search(title) and not _RE_FULL_SUB.search(title):
        return False
    return True


_VF_SUB_FN = re.compile(r"\bvostfr\b|\bsubfrench\b|\bsubfr\b|\btruefrench\b", re.I)
_EN_IN_SUBS_FN = re.compile(r"(?:\b[a-z]{2,4}[ ._-]){1,4}(?:subtitles?|subs)\b|\b(?:eng|en|english)[ ._-]+sub(?:s|titles?)?\b", re.I)
_DUAL_FN = re.compile(r"\bdual\b", re.I)
_BILINGUAL_EN_FN = re.compile(
    r"\b(?:ger|deu|fre|fra|fr|spa|esp|ita|por|pol|rus|jpn|jap|kor|chi|zho)[ ._-]+eng(?:lish)?\b"
    r"|\beng(?:lish)?[ ._-]+(?:ger|deu|fre|fra|fr|spa|esp|ita|por|pol|rus|jpn|jap|kor|chi|zho)\b", re.I)
_VF_ONLY_FN = re.compile(r"\b(?:vff|vfq|vfi)\b", re.I)
_FOREIGN_LANG_FN = re.compile(
    r"\b(?:german|deutsch|ger|french|francais|français|fre|spanish|espanol|spa|"
    r"castellano|portuguese|por|italian|ita|russian|rus|turkish|tur|hindi|"
    r"korean|kor|chinese|chi|polish|dutch|swedish|vostfr|truefrench|vff|vfq|vf|dublado)\b", re.I)


def _inspect_source(ms):
    """Extract all ranking/playability fields in ONE pass over MediaStreams."""
    streams = ms.get("MediaStreams") or []
    video = None
    first_audio = None
    any_audio_lang = False
    en_tracks = []
    en_audio = False
    en_subs = False
    en_text_subs = False
    nsub = 0
    n_aud = 0
    en_sub_tag = False

    for s in streams:
        if not isinstance(s, dict):
            continue
        stype = s.get("Type")
        if stype == "Video":
            if video is None:
                video = s
        elif stype == "Audio":
            n_aud += 1
            if first_audio is None:
                first_audio = s
            lang = _norm_lang(s.get("Language"))
            if lang:
                any_audio_lang = True
            title = str(s.get("Title") or s.get("DisplayTitle") or "")
            if lang == "en" and not s.get("IsCommentary") and not (title and _RE_COMMENTARY.search(title)):
                en_audio = True
                tc = _codec_alias(s.get("Codec"), _AUD_ALIAS)
                try:
                    tch = int(s.get("Channels") or 0)
                except (TypeError, ValueError):
                    tch = 0
                en_tracks.append((s.get("Index"), tc, tch, bool(s.get("IsDefault"))))
        elif stype == "Subtitle":
            if _is_text_sub_stream(s):
                nsub += 1
            slang = _norm_lang(s.get("Language"))
            if slang == "en" and not s.get("IsForced"):
                en_sub_tag = True
                if _is_full_text_sub(s):
                    en_text_subs = True
                    en_subs = True
                elif _is_full_sub_stream(s, pgs=True):
                    en_subs = True

    dflt_audio = _pick_default_audio(ms, streams)
    dflt = dflt_audio or first_audio
    en_tracks.sort(key=lambda t: (not t[3], t[0] if isinstance(t[0], int) else 9999))
    video = video or {}
    vcodec = _codec_alias(video.get("Codec"), _VID_ALIAS)
    try:
        bit_depth = int(video.get("BitDepth") or 0)
    except (TypeError, ValueError):
        bit_depth = 0
    try:
        width = int(video.get("Width") or 0)
        height = int(video.get("Height") or 0)
    except (TypeError, ValueError):
        width = height = 0

    vr = str(video.get("VideoRangeType") or video.get("VideoRange") or "").upper()
    if vr == "UNKNOWN":
        vr = str(video.get("VideoRange") or "").upper()
    is_dv_only = (
        ("DOVI" in vr or "DOLBY" in vr)
        and "SDR" not in vr and "HDR" not in vr and "HLG" not in vr
        and "EL" not in vr and "INVALID" not in vr
    )

    acodec = _codec_alias((dflt or {}).get("Codec"), _AUD_ALIAS)
    try:
        ach = int((dflt or {}).get("Channels") or 0)
    except (TypeError, ValueError):
        ach = 0
    dflt_lang = _norm_lang((dflt or {}).get("Language"))
    is_orig = bool(dflt and dflt.get("IsOriginal"))

    raw_cont = str(ms.get("Container") or "").strip().lower()
    containers = tuple(
        _CONT_ALIAS.get(tok, tok)
        for tok in (t.strip() for t in raw_cont.split(","))
        if tok
    )

    meta = ms.get("aiostreams") if isinstance(ms.get("aiostreams"), dict) else {}
    group = str(meta.get("releaseGroup") or "").strip().lower() if meta else ""
    quality = str(meta.get("quality") or "").strip().lower() if meta else ""
    fn_src = (meta.get("filename") if meta else None) or ms.get("Name") or ""
    fn_l = str(fn_src).lower()
    fn_sp = re.sub(r"[._]+", " ", fn_l)

    if not vcodec:
        enc = str(meta.get("encode") or "").strip().lower()
        vcodec = {"xvid": "mpeg4", "divx": "mpeg4"}.get(enc, "")
        if not vcodec and enc in ("avc", "h264", "x264", "hevc", "h265", "x265", "av1", "av01"):
            vcodec = {"avc": "h264", "h264": "h264", "x264": "h264", "hevc": "hevc",
                      "h265": "hevc", "x265": "hevc", "av1": "av1", "av01": "av1"}[enc]
    if not vcodec:
        if re.search(r"\b(?:x264|h\.?264|avc)\b", fn_sp):
            vcodec = "h264"
        elif re.search(r"\b(?:x265|h\.?265|hevc)\b", fn_sp):
            vcodec = "hevc"
    if not bit_depth and ("10bit" in fn_sp or "10-bit" in fn_sp or "hi10" in fn_sp):
        bit_depth = 10
    if not acodec:
        tags = meta.get("audioTags") if isinstance(meta.get("audioTags"), list) else []
        for t in tags:
            tu = str(t or "").strip().upper()
            if not tu or tu in ("ATMOS", "UNKNOWN"):
                continue
            cand = _AUDIO_TAG_CODEC.get(tu) or _codec_alias(tu.lower(), _AUD_ALIAS)
            if cand:
                acodec = cand
                break
    tokens = [t for t in re.split(r"[._\s\[\]()]+", fn_l) if t]
    if not acodec and tokens:
        # Prefer widely-decodable lossy codecs when an unprobed filename names several.
        tok_lc = [t.lower() for t in tokens]
        for want in ("eac3", "ac3", "aac", "flac", "opus", "dts", "truehd"):
            found = False
            for tl in tok_lc:
                if want == "eac3" and (tl.startswith(("eac3", "ddp", "e-ac-3")) or tl == "dd+"):
                    found = True
                elif want == "ac3" and (tl.startswith("ac3") or (tl.startswith("dd") and not tl.startswith("ddp") and len(tl) <= 4)):
                    found = True
                elif want == "aac" and tl.startswith("aac"):
                    found = True
                elif want == "flac" and tl == "flac":
                    found = True
                elif want == "opus" and tl == "opus":
                    found = True
                elif want == "dts" and tl.startswith("dts"):
                    found = True
                elif want == "truehd" and tl == "truehd":
                    found = True
                if found:
                    acodec = want
                    break
            if acodec:
                break
    if not ach:
        achs = meta.get("audioChannels") if isinstance(meta.get("audioChannels"), list) else []
        if achs:
            ach = _channels(achs[0])
    if not ach:
        mch = re.search(r"(?<!\d)([257])\.([01])(?!\d)", fn_l)
        if mch:
            ch_a, ch_b = int(mch.group(1)), mch.group(2)
            ach = {("2", "0"): 2, ("5", "1"): 6, ("7", "1"): 8, ("2", "1"): 3, ("5", "0"): 5, ("7", "0"): 7}.get((str(ch_a), ch_b), 0)

    vostfr_fn = bool(_VF_SUB_FN.search(fn_l))
    esub_tok = bool(re.search(r"\besubs?\b", fn_sp))
    en_sub_fn_any = esub_tok or bool(re.search(r"\bvost(?:en|eng)\b|\bsubeng\b|\benglish[ .-]+subs?\b", fn_sp))
    in_subs_fn = bool(_EN_IN_SUBS_FN.search(fn_sp))

    raw_langs = meta.get("languages")
    langs = [str(x).strip().lower() for x in raw_langs] if isinstance(raw_langs, (list, tuple)) else []
    meta_codes = set()
    for l in langs:
        c = _norm_lang(l) or _norm_lang(_lang3(l))
        if c:
            meta_codes.add(c)

    foreign_fn = bool(_FOREIGN_LANG_FN.search(fn_l))
    others_bad = meta_codes - {"en", "ja"}
    dual_fn_ok = bool(_DUAL_FN.search(fn_sp)) and not vostfr_fn and not others_bad and not (foreign_fn and "en" not in meta_codes)
    meta_dual_ok = any("dual" in l for l in langs) and not vostfr_fn and not [l for l in langs if "dual" not in l and l not in ("english", "multi", "unknown", "original", "dubbed", "japanese")]
    dual_ok = (dual_fn_ok or meta_dual_ok) and not foreign_fn and not any_audio_lang

    dub_fn_ok = (not foreign_fn and not vostfr_fn and bool(re.search(r"\bdubbed\b|english[ ._\[]+dub\b|\[english[ ._-]+dub\]", fn_l)))
    meta_dub_ok = "dubbed" in langs and not foreign_fn and not vostfr_fn
    en_in_fn = bool(re.search(r"\b(?:eng|english)\b", fn_l))
    bilingual_fn = bool(_BILINGUAL_EN_FN.search(fn_l))
    strong_vf_only = bool(_VF_ONLY_FN.search(fn_l))
    # Strong unprobed EN-audio hint: explicit DUBBED tag, explicit bilingual pair (GER-ENG), or a
    # 2-language metadata list naming English (incl. indexer 'en' not from filename). 3+ language
    # Multi lists (['English','French','Japanese']) stay weak hints (hint 1) — often multi-sub only.
    strong_en_hint = (
        dub_fn_ok or meta_dub_ok or bilingual_fn
        or ("en" in meta_codes and len(meta_codes) <= 2 and (not foreign_fn or bilingual_fn or not en_in_fn))
    )
    en_audio_hint = 0
    if not en_audio and not vostfr_fn and not in_subs_fn and not strong_vf_only:
        if not esub_tok and strong_en_hint and not any_audio_lang:
            en_audio_hint = 2
        elif not any_audio_lang and (dual_ok or ("en" in meta_codes and not foreign_fn) or ("multi" in langs and not foreign_fn)):
            en_audio_hint = 1
        elif esub_tok and bilingual_fn and (dual_ok or dub_fn_ok):
            en_audio_hint = 2
    en_subs_hint = (not en_subs) and en_sub_fn_any and not vostfr_fn

    if not group:
        group = _group_of(meta.get("filename")) or _group_of(ms.get("Name"))
    if not width:
        width, height = _res_from_meta(meta or None, ms.get("Name"))
    if not dflt_lang:
        dflt_lang = _lang_from_meta(meta or None)
    if not bit_depth and isinstance(meta.get("visualTags"), list) and "10bit" in meta.get("visualTags"):
        bit_depth = 10

    return {
        "is_placeholder": ms.get("Type") == "Placeholder",
        "vcodec": vcodec,
        "bit_depth": bit_depth,
        "width": width,
        "height": height,
        "video_range_type": vr,
        "is_dv_only": is_dv_only,
        "has_audio": dflt is not None,
        "acodec": acodec,
        "ach": ach,
        "dflt_lang": dflt_lang,
        "is_orig": is_orig,
        "en_audio": en_audio,
        "en_tracks": tuple(en_tracks),
        "en_audio_hint": en_audio_hint,
        "en_subs": en_subs,
        "en_text_subs": en_text_subs,
        "en_subs_hint": en_subs_hint,
        "nsub": nsub,
        "n_aud": n_aud,
        "aud_known_lang": any_audio_lang,
        "vostfr_fn": vostfr_fn,
        "containers": containers,
        "bitrate": _derived_bitrate(ms),
        "group": group,
        "quality": quality,
        "dual_only": dual_ok,
        "en_sub_tag": en_sub_tag,
        "msid": _ms_msid(ms),
        "ul_stem": _ul_key(fn_src),
        "jpn_only_fn": (bool(re.search(r"(?:^|[._\s\[])jpn(?:$|[._\s\]])", fn_l)) and not dual_ok and "en" not in meta_codes),
    }


def _default_audio(ms):
    return _pick_default_audio(ms)


def _range_key(v):
    return re.sub(r"[^a-z0-9]", "", str(v or "").lower())


def _cap_min(mapping, key):
    vals = [mapping[k] for k in (key, "*") if k in mapping and mapping[k]]
    return min(vals) if vals else None


def _match_container_entry(containers, caps):
    """Find matching DirectPlayProfiles entry across comma-separated Container tokens."""
    cmap = caps["containers"]
    if not containers:
        if not cmap:
            return None, False
        return cmap.get("*"), True   # unknown container: don't reject unless specific check fails
    for c in containers:
        if c in cmap:
            return cmap[c], True
    if "*" in cmap:
        return cmap["*"], True
    return None, False


def _video_ok(info, cls, caps):
    """Single source of truth for video direct-playability (DV_DROP always enforced)."""
    if cls is None:
        return True
    if info["is_dv_only"] and (cls in DV_DROP or (cls == "native_tv" and caps is None)):
        return False
    vcodec = info["vcodec"]
    maxw_lim = _cap_min(caps["maxw"], vcodec) if caps is not None else None
    maxh_lim = _cap_min(caps["maxh"], vcodec) if caps is not None else None
    if (cls != "native_tv" and info["width"] >= 3800 and vcodec == "h264"
            and maxw_lim is None and maxh_lim is None):
        # Limited players (Tizen/Roku/phone/browser/Core phone) have no profile
        # saying they decode 4K H.264; keep 1080p H.264 above it.
        return False
    if (vcodec == "h264" and info.get("bit_depth", 0) > 8
            and cls in ("tizen", "webos", "roku", "phone", "browser")):
        return False
    if caps is not None:
        mb_lim = _cap_min(caps.get("max_bitdepth") or {}, vcodec)
        if mb_lim and info.get("bit_depth", 0) and info["bit_depth"] > mb_lim:
            return False
        entry, matched = _match_container_entry(info["containers"], caps)
        if not matched:
            return False
        if not vcodec:
            return False
        disabled_v = caps.get("disabled_video") or set()
        if vcodec in disabled_v or "*" in disabled_v:
            return False
        vrk = _range_key(info.get("video_range_type"))
        if vrk:
            dr = caps.get("disabled_ranges") or {}
            blocked = (dr.get(vcodec) or set()) | (dr.get("*") or set())
            if vrk in blocked:
                return False
        if entry is not None and entry["video"] is not None and vcodec not in entry["video"]:
            return False
        if info["width"] and maxw_lim and info["width"] > maxw_lim:
            return False
        if info["height"] and maxh_lim and info["height"] > maxh_lim:
            return False
        return True
    if cls in RESTRICTED_VIDEO:
        return vcodec == "h264"
    if not vcodec or vcodec not in VIDEO_OK:
        return False
    return True


def _audio_tuple_ok(acodec, ach, cls, caps, containers):
    if cls is None:
        return True
    return _audio_ok_vals(acodec, ach, containers, cls, caps)


def _audio_ok_vals(acodec, ach, containers, cls, caps):
    if cls is None:
        return True
    if not acodec:
        return cls not in RESTRICTED_VIDEO
    if caps is not None:
        entry, matched = _match_container_entry(containers, caps)
        if not matched:
            return False
        if entry is not None and entry["audio"] is not None and acodec not in entry["audio"]:
            return False
        lim = _cap_min(caps["maxch"], acodec)
        # Unknown channel count is only a risk on stereo-capped devices (e.g. Roku stereo);
        # on surround-capable TVs (maxch >= 6) the TV decodes/downmixes 5.1 normally.
        if lim and lim <= 2 and ach == 0:
            return False
        if lim and ach > lim:
            return False
        if (entry is None or entry["audio"] is None) and cls != "roku" and acodec not in AUDIO_OK.get(cls, ()):
            return False
        return True
    return acodec in AUDIO_OK.get(cls, ())


def _audio_ok(info, cls, caps):
    """Single source of truth for default-audio direct-playability."""
    return _audio_ok_vals(info["acodec"], info["ach"], info["containers"], cls, caps)


def _video_playable(ms, cls, caps):
    if not isinstance(ms, dict):
        return False
    return _video_ok(_inspect_source(ms), cls, caps)


def _fully_playable(ms, cls, caps, subs_cap=False):
    """Unified playability check (consistent with _src_rank)."""
    if not cls or not isinstance(ms, dict):
        return None
    info = _inspect_source(ms)
    if cls == "tizen" and subs_cap and info["nsub"] > TIZEN_MAX_TEXT_TRACKS:
        return False
    return _video_ok(info, cls, caps) and _audio_playable_for_rank(info, cls, caps)


# ==========================================================================
# Compliance & ranking
# ==========================================================================

def _lang_tier(info, orig_lang=None, prefer_eng=False, en_subs=False):
    """3 original, 2 English, 1 unknown, 0 foreign dub."""
    if not isinstance(info, dict) or "dflt_lang" not in info:
        # legacy shape: a single Jellyfin audio stream dict
        d = info or {}
        if d.get("IsOriginal"):
            return 3
        lang = _norm_lang(d.get("Language"))
        en_subs = en_subs or d.get("_en_subs")
        if not lang:
            return 1
        if orig_lang:
            if lang == orig_lang:
                return 3
            return 2 if lang == "en" else 0
        if lang == "en":
            return 2
        if prefer_eng:
            return 2 if en_subs else 0
        return 2
    if info["is_orig"]:
        return 3
    lang = info["dflt_lang"]
    if not lang:
        return 1
    if orig_lang:
        if lang == orig_lang:
            return 3
        return 2 if lang == "en" else 0
    if lang == "en":
        return 2
    if prefer_eng:
        return 2 if info["en_subs"] else 0
    return 2


def _en_class(info, orig_lang, _dflt=None):
    """English compliance class on a non-English title (0..4)."""
    if isinstance(info, dict) and "MediaStreams" in info:
        info = _inspect_source(info)
    lang = info["dflt_lang"]
    orig_default = bool(orig_lang) and (lang == orig_lang or info["is_orig"])
    if orig_default:
        if info.get("en_text_subs", info["en_subs"]) and info["en_audio"]:
            return 4
        if info.get("en_text_subs", info["en_subs"]):
            return 3
        return 1 if info["en_audio"] else 0
    if lang == "en":
        return 2 if info.get("en_text_subs", info["en_subs"]) else 1
    return 1 if (info["en_audio"] or info.get("en_text_subs", info["en_subs"])) else 0


def _dual_hint(info, orig_lang, lang, comp):
    return bool(
        orig_lang and orig_lang != "en" and comp == 0 and lang <= 1 and info["dual_only"]
    )


def _compliance_class(info, orig_lang, prefer_eng):
    comp = _en_class(info, orig_lang)
    lang = _lang_tier(info, orig_lang, prefer_eng)
    return 1 if _dual_hint(info, orig_lang, lang, comp) else comp


def _stream_quality_bonus(info, trusted, bitrate_cap=None):
    bonus = 2 if (info["group"] and info["group"] in trusted) else 0
    bonus += _QUALITY_BONUS.get(info["quality"], 0)
    br = info["bitrate"]
    w = info["width"]
    if bitrate_cap and br > bitrate_cap:
        bonus -= 4
    if br >= 10_000_000:
        bonus += 4
    elif br >= 6_000_000:
        bonus += 3
    elif br >= 3_000_000:
        bonus += 2
    elif br >= 1_500_000:
        bonus += 1
    elif br and w >= 1260 and br < 1_200_000:
        bonus -= 3
    if br and w >= 3800 and 1_200_000 <= br < 5_000_000:
        bonus -= 3
    return bonus


def _best_en_track_in_info(info, cls, caps):
    """True iff this source has a pointable English audio track this device can decode."""
    for _idx, tc, tch, _isd in info.get("en_tracks") or ():
        if _idx is not None and (cls is None or _audio_tuple_ok(tc, tch, cls, caps, info.get("containers"))):
            return True
    return False


def _audio_playable_for_rank(info, cls, caps):
    return _audio_ok(info, cls, caps) or _best_en_track_in_info(info, cls, caps)


def _tizen_has_incap_english(in_cap_infos, cls, caps):
    """Hybrid Tizen 30-text-track cap predicate: True when at least one playable in-cap source
    provides playable English audio OR verified full English text subtitles. Unplayable sources
    (incompatible video or audio for this device) must not veto the >30 English-audio waiver."""
    for ti in in_cap_infos:
        if not (_video_ok(ti, cls, caps) and _audio_playable_for_rank(ti, cls, caps)):
            continue
        if ti.get("en_text_subs"):
            return True
        if _best_en_track_in_info(ti, cls, caps):
            return True
    return False


def _tizen_hybrid_select(real_pool, cls, orig, caps, rank_fn):
    """Single source of truth for hybrid Tizen 30-text-track cap on a pool (pass post-_filt_obj pool).
    In-cap English audio or verified English text subs present (playable) -> only in-cap sources allowed.
    Otherwise -> in-cap sources plus Band-4 (>30) verified English-audio sources, ranked together.
    Never returns an empty list when real_pool has non-placeholder items."""
    if not real_pool or cls != "tizen":
        return list(real_pool)
    nonph = [m for m in real_pool if isinstance(m, dict) and not _is_ph_source(m)]
    phs = [m for m in real_pool if isinstance(m, dict) and _is_ph_source(m)]
    if not nonph:
        return list(real_pool)
    orig_order = {id(m): i for i, m in enumerate(nonph)}

    def _skey(m):
        r = rank_fn(m, False)
        return (-r if r is not None else float("inf"), _tie_key(_inspect_source(m), m), orig_order.get(id(m), 0))

    in_cap_ranked = [m for m in nonph if rank_fn(m, True) is not None]
    in_cap_all = [m for m in nonph if _inspect_source(m).get("nsub", 0) <= TIZEN_MAX_TEXT_TRACKS]
    if _tizen_has_incap_english([_inspect_source(m) for m in in_cap_all], cls, caps):
        sel = in_cap_ranked or in_cap_all
    else:
        in_ids = {id(m) for m in in_cap_ranked}
        over_en = [m for m in nonph
                   if id(m) not in in_ids
                   and _inspect_source(m).get("nsub", 0) > TIZEN_MAX_TEXT_TRACKS
                   and rank_fn(m, False) is not None
                   and _best_en_track_in_info(_inspect_source(m), cls, caps)]
        sel = (in_cap_ranked + over_en) if (in_cap_ranked or over_en) else nonph
    return sorted(sel, key=_skey) + phs


def _lang_band_info(info, cls, orig_lang=None, caps=None):
    """English-first ladder -> (band, sub_band, bonus).

    Band 4: pointable English audio track on MediaStreams (tagged Language=en; bonus +10 on
            English-originals). On English-originals (non-Roku) strong unprobed English-audio
            hints (hint>=2) share Band 4 with bonus 0 so resolution/bitrate break ties against
            lower-tier claims (1080p GER-ENG hint beats starved 576p claim; tagged EN still wins
            same-tier ties via its bonus).
    Band 3: full English TEXT subtitles on a real track (Codec required; Codec=None indexer stubs
            never count here).
    Band 2: unprobed strong English-audio hints on non-English originals (hint>=2, sb 3, +4 small
            tie-break when an EN subtitle tag row is also present) and real PGS/image-only English
            subs (sb 1).
    Band 1: remaining fallbacks — bare Dual/Multi hints (sb 4), English default / original default /
            ESub hints (sb 3), unknown audio (sb 2), known foreign default (sb 1).

    Unprobed hints are still probed on PlaybackInfo by _verify_unpinned_pick (which checks hint>0,
    not band number) and promote to band 4 when a real English audio track is found; they must not
    outrank a source that provably carries full English text subtitles.
    """
    if _best_en_track_in_info(info, cls, caps):
        bonus = (6 if info["dflt_lang"] == "en" else 0) + (3 if (cls == "tizen" and info.get("en_text_subs")) else 0)
        # On English originals, claimed-EN shares Band 4 with strong hints below it (tiny +10 tie-break),
        # so a 1080p bilingual hint beats a starved 576p claim while tagged EN wins same-tier ties.
        return 4, 0, (bonus + 10 if orig_lang == "en" else bonus)
    orig_def = bool(orig_lang) and orig_lang != "en" and (
        info["dflt_lang"] == orig_lang or (orig_lang == "ja" and info.get("is_orig")))
    if info["en_subs"] and info.get("en_text_subs"):
        return 3, 2, ((12 if orig_def else 0) + (4 if cls == "tizen" else 0))
    hint = (info.get("en_audio_hint") or 0) if (not info["en_audio"] and not info.get("aud_known_lang")) else 0
    if hint and info.get("msid") and _cache_get(_PROBE_TRIED, info["msid"], _PROBE_TRIED_LOCK):
        hint = 0  # probe already tested this release and could not confirm English audio
    if hint >= 2 and not info.get("vostfr_fn"):
        # +4 small tie-break for sources that also carry an EN subtitle row tag (correlates with real dual rips)
        sub_b = 4 if info.get("en_sub_tag") else 0
        if orig_lang == "en" and cls != "roku":
            return 4, 0, sub_b
        return 2, 3, sub_b
    # Unprobed eng sub tag on an explicitly original-language-tagged audio track (jpn audio + eng sub tag):
    # place with PGS/image sub tier (Band 2 sb 1) so it stays above bare original-audio rips lacking EN subs.
    if orig_def and info["dflt_lang"] == orig_lang and info.get("en_sub_tag") and not info.get("en_text_subs"):
        return 2, 1, 12
    if info["en_subs"]:
        return 2, 1, (12 if orig_def else 0)
    if hint == 1 and not info.get("vostfr_fn"):
        return 1, 4, 0
    orig_def = bool(orig_lang) and orig_lang != "en" and (
        info["dflt_lang"] == orig_lang or (orig_lang == "ja" and info.get("is_orig")))
    if info["dflt_lang"] == "en" or orig_def or info.get("en_subs_hint"):
        sb = 3
    elif not orig_lang or not info["dflt_lang"]:
        sb = 2
    else:
        sb = 1
    return 1, sb, (-3 if info.get("vostfr_fn") else (-2 if info.get("jpn_only_fn") else 0))


def _src_rank_info(info, cls, orig_lang=None, prefer_eng=False, caps=None,
                   video_only=False, subs_cap=True, trusted=frozenset(),
                   bitrate_cap=None):
    """Numeric rank for an inspected MediaSource; None = not direct-playable."""
    if info.get("is_placeholder"):
        return None
    if cls == "tizen" and subs_cap and info["nsub"] > TIZEN_MAX_TEXT_TRACKS:
        return None
    if not _video_ok(info, cls, caps):
        return None
    if not video_only and not _audio_playable_for_rank(info, cls, caps):
        return None

    band, sub_band, bonus = _lang_band_info(info, cls, orig_lang, caps)
    w = info["width"]
    rank = 30 if w >= 3800 else 20 if w >= 1900 else 10 if w >= 1260 else 0

    acodec = info["acodec"]
    if cls is None:
        if acodec in ("truehd", "dts"):
            rank += 5
        elif acodec in ("eac3", "ac3", "flac", "pcm", "wav"):
            rank += 4
        elif acodec in ("aac", "opus", "vorbis", "mp3"):
            rank += 3
        elif acodec:
            rank += 2
        else:
            rank += 1
    else:
        if acodec and not _audio_ok_vals(acodec, info.get("ach", 0), info.get("containers") or (), cls, caps):
            # Known undecodable audio on this class (e.g. EAC3 on non-Dolby Roku, TrueHD on Tizen):
            # in video_only fallback prefer untagged Codec=None audio (which probing may prove AAC)
            # over audio we know will be silent on the device.
            rank -= 12
        elif acodec in ("eac3", "ac3"):
            rank += 4
        elif acodec in ("aac", "mp3", "opus", "vorbis"):
            rank += 3
        elif acodec in ("pcm", "wav", "flac", "alac", "aiff", "mp2"):
            rank += 2
        elif not acodec:
            rank += 1

    rank += _stream_quality_bonus(info, trusted or frozenset(), bitrate_cap=bitrate_cap)
    rank += bonus
    # Soft preference for NZBs already imported ('available') in AIOStreams' usenet library (+6), and push
    # known-'failed' ones below every non-failed source of the SAME (band, sub_band). Both maps are strictly
    # increasing (positive slopes, no flattening) and stay inside sub_band's [0, 50000) stride, so band and
    # sub_band (language/hint/Tizen tiers) never move.
    base = band * 1_000_000 + sub_band * 50_000
    _uls = _ul_state(info)
    if _uls == "failed":
        return base + (max(-200, min(200, rank)) + 200) * 4
    if _uls == "available":
        rank += 6
    return base + 5_000 + max(-200, min(200, rank))


def _src_rank(ms, cls, orig_lang=None, prefer_eng=False, caps=None,
              video_only=False, subs_cap=True):
    return _src_rank_info(
        _inspect_source(ms), cls, orig_lang, prefer_eng, caps,
        video_only=video_only, subs_cap=subs_cap, trusted=_trusted_groups(),
    )


def _fix_media_sources(j, ua, auth="", item_hint=None, caps=None):
    if not isinstance(j, dict):
        return False
    raw_ms = j.get("MediaSources")
    if not isinstance(raw_ms, list) or not all(isinstance(s, dict) for s in raw_ms):
        return False
    hydrated = False
    for _s_h in raw_ms:
        if _hydrate_ms_inplace(_s_h):
            hydrated = True
    ph = [s for s in raw_ms if s.get("Type") == "Placeholder"]
    ms = [s for s in raw_ms if s.get("Type") != "Placeholder"]
    if len(ms) < 2:
        if raw_ms != ms + ph and ms:
            j["MediaSources"] = ms + ph
            if isinstance(j.get("MediaSourceCount"), int):
                j["MediaSourceCount"] = len(j["MediaSources"])
            return True
        return hydrated

    cls = _client_class(ua, auth)
    br_cap = _bitrate_cap(ua, auth)
    infos = [_inspect_source(s) for s in ms]
    prefer_eng = any(info["dflt_lang"] == "en" for info in infos)
    orig = _orig_lang(j, item_hint) if any(info["dflt_lang"] != "en" for info in infos) else None
    trusted = _trusted_groups()

    if cls is None:
        scored = [
            (-_src_rank_info(info, None, orig, prefer_eng, None, trusted=trusted,
                              bitrate_cap=br_cap), _tie_key(info, s), i, s)
            for i, (s, info) in enumerate(zip(ms, infos, strict=True))
        ]
        keep = [t[3] for t in sorted(scored)] + ph
        changed = hydrated or keep != raw_ms
        if changed:
            j["MediaSources"] = keep
            if isinstance(j.get("MediaSourceCount"), int):
                j["MediaSourceCount"] = len(keep)
        return changed

    def _collect(video_only=False, subs_cap=True):
        out = []
        for i, (s, info) in enumerate(zip(ms, infos, strict=True)):
            r = _src_rank_info(
                info, cls, orig, prefer_eng, caps,
                video_only=video_only, subs_cap=subs_cap, trusted=trusted,
                bitrate_cap=br_cap,
            )
            if r is not None:
                out.append((r, i, s, info))
        return out

    good = _collect(video_only=False, subs_cap=True)
    # Hybrid Tizen >30 handling runs once post-_filt_obj; here only rank in-cap first and avoid
    # letting >30 beat in-cap audio+video. Keep Tizen loud-before-silent + generic fallbacks unchanged.
    if not good and cls == "tizen":
        good = _collect(video_only=False, subs_cap=False)

    # Final fallback: best video-playable source (wrong video = spinner; wrong audio = silent)
    if not good:
        good = _collect(video_only=True, subs_cap=True)
    if not good and cls == "tizen":
        good = _collect(video_only=True, subs_cap=False)
    if not good:
        return hydrated

    ordered_keep = [s for _, _, s, _ in sorted(good, key=lambda t: (-t[0], _tie_key(t[3], t[2]), t[1]))]
    # Retain unprobed unknown-audio candidates (Codec=None on stub MediaStreams) in the tail so
    # PlaybackInfo _verify_unpinned_pick can still probe them — otherwise having one known-audio
    # Japanese source in `good` silently deletes every unprobed Dual/DUBBED candidate before probing.
    keep_ids_pre = {id(x) for x in ordered_keep}
    tail_unknown = []
    for idx_u, (s_u, info_u) in enumerate(zip(ms, infos, strict=True)):
        if id(s_u) in keep_ids_pre:
            continue
        if info_u.get("is_placeholder") or info_u.get("acodec") or info_u.get("en_audio"):
            continue
        if not _video_ok(info_u, cls, caps):
            continue
        if cls == "tizen" and info_u.get("nsub", 0) > TIZEN_MAX_TEXT_TRACKS:
            continue
        r_vu = _src_rank_info(info_u, cls, orig, prefer_eng, caps, video_only=True, subs_cap=True,
                              trusted=trusted, bitrate_cap=br_cap) or 0
        tail_unknown.append((r_vu, idx_u, s_u, info_u))
    tail_unknown.sort(key=lambda t: (-t[0], _tie_key(t[3], t[2]), t[1]))
    ordered_keep = ordered_keep + [t[2] for t in tail_unknown]
    if cls == "tizen":
        # Keep >30 text-track sources at the BOTTOM of the list rather than deleting them here so
        # downstream _filt_obj evaluates H.264/bitrate survival on the full pool; hybrid cap is
        # enforced once, after _filt_obj, right before unpinned PlaybackInfo trimming.
        placed_ids = {id(x) for x in ordered_keep}
        over_tail = []
        for idx_o, (s_o, info_o) in enumerate(zip(ms, infos, strict=True)):
            if id(s_o) in placed_ids or info_o.get("is_placeholder") or info_o.get("nsub", 0) <= TIZEN_MAX_TEXT_TRACKS:
                continue
            ro = _src_rank_info(info_o, cls, orig, prefer_eng, caps, video_only=False, subs_cap=False,
                                trusted=trusted, bitrate_cap=br_cap)
            if ro is not None:
                over_tail.append((ro, idx_o, s_o, info_o))
        over_tail.sort(key=lambda t: (-t[0], _tie_key(t[3], t[2]), t[1]))
        ordered_keep = ordered_keep + [t[2] for t in over_tail]
    seen_rel = set()
    dedup_keep = []
    for _s_k in ordered_keep:
        _meta_k = _s_k.get("aiostreams") if isinstance(_s_k.get("aiostreams"), dict) else {}
        _fn_k = str(_meta_k.get("filename") or "").split("\n", 1)[0].strip().lower()
        _rkey = (_fn_k, _s_k.get("Size")) if _fn_k else ("", _s_k.get("Id"), id(_s_k))
        if _rkey in seen_rel:
            continue
        seen_rel.add(_rkey)
        dedup_keep.append(_s_k)
    keep = dedup_keep + ph
    changed = hydrated or keep != raw_ms
    if changed:
        j["MediaSources"] = keep
        if isinstance(j.get("MediaSourceCount"), int):
            j["MediaSourceCount"] = len(keep)
    return changed


# ==========================================================================
# Tizen default subtitle fix (runs AFTER swap & trim)
# ==========================================================================

def _fix_tv_subtitles(j, path, ua, cls=None, caps=None, auth=""):
    """PlaybackInfo track defaults: point default audio at a playable English track when present;
    on Tizen set English text (or PGS) subs default for subbed sources and subs-off/forced for dubs;
    on Moonfin desktop clients (cls None) set English text subs default ONLY when default audio is non-English.
    Generic clients (Lavf probes, non-Moonfin players) are never subtitle-rewritten."""
    if not isinstance(j, dict):
        return False
    if not path.split("?", 1)[0].rstrip("/").lower().endswith("/playbackinfo"):
        return False
    is_tizen = bool(TIZEN_UA.search(ua or ""))
    is_desktop = (
        (cls is None and (
            re.search(r'Client="Moonfin for (?:Windows|Linux|Desktop)"', auth or "", re.I) is not None
            or (not auth and "Moonfin/" in (ua or ""))))
        or re.search(r'Client="Moonfin (?:for )?macOS"', auth or "", re.I) is not None
    )
    changed = False
    for ms in j.get("MediaSources") or []:
        if not isinstance(ms, dict) or ms.get("Type") == "Placeholder":
            continue
        streams = ms.get("MediaStreams")
        if not isinstance(streams, list):
            continue
        auds = [s for s in streams if isinstance(s, dict) and s.get("Type") == "Audio"]
        subs = [s for s in streams if isinstance(s, dict) and s.get("Type") == "Subtitle"]

        info = _inspect_source(ms)
        chosen_a = None
        cur_a = _pick_default_audio(ms, streams)
        ordered_auds = ([cur_a] + [a for a in auds if a is not cur_a]) if cur_a is not None else auds
        for a in ordered_auds:
            if a.get("Index") is None:
                continue
            title = str(a.get("Title") or a.get("DisplayTitle") or "")
            if _norm_lang(a.get("Language")) != "en" or a.get("IsCommentary") or (title and _RE_COMMENTARY.search(title)):
                continue
            ac = _codec_alias(a.get("Codec"), _AUD_ALIAS)
            try:
                ach_a = int(a.get("Channels") or 0)
            except (TypeError, ValueError):
                ach_a = 0
            if _audio_tuple_ok(ac, ach_a, cls, caps, info["containers"]):
                chosen_a = a
                break
        if chosen_a is not None:
            tidx = chosen_a.get("Index")
            if ms.get("DefaultAudioStreamIndex") != tidx or any(
                    bool(s.get("IsDefault")) != (s is chosen_a) for s in auds):
                ms["DefaultAudioStreamIndex"] = tidx
                for s in auds:
                    s["IsDefault"] = s is chosen_a
                changed = True

        if not (is_tizen or is_desktop) or not subs:
            continue

        dflt_lang = _norm_lang((_pick_default_audio(ms) or {}).get("Language"))
        best = None
        if dflt_lang == "en":
            if not is_tizen:
                continue
            forced = [s for s in subs if s.get("IsForced") and _norm_lang(s.get("Language")) == "en"]
            if forced:
                best = forced[0]
                want_sub_idx = best.get("Index")
            else:
                want_sub_idx = -1
            if ms.get("DefaultSubtitleStreamIndex") != want_sub_idx or any(
                    bool(s.get("IsDefault")) != (s is best) for s in subs):
                ms["DefaultSubtitleStreamIndex"] = want_sub_idx
                for s in subs:
                    s["IsDefault"] = s is best
                changed = True
            continue

        cands = []
        for idx_pos, s in enumerate(subs):
            if s.get("IsTextSubtitleStream") is False:
                continue
            codec = str(s.get("Codec") or "").strip().lower()
            if not codec:
                if s.get("IsTextSubtitleStream") is not True:
                    continue
                codec_rank = 3
            else:
                if codec in IMAGE_SUB_CODECS or codec not in TEXT_SUB_CODECS:
                    continue
                codec_rank = TEXT_SUB_RANK.get(codec, 3)
            if _norm_lang(s.get("Language")) != "en":
                continue
            title = str(s.get("Title") or s.get("DisplayTitle") or "")
            is_signs = bool(title and _RE_SIGNS_OR_FORCED.search(title) and not _RE_FULL_SUB.search(title))
            if s.get("IsForced") or is_signs:
                continue
            is_sdh = bool(title and _RE_SDH.search(title))
            cands.append((is_sdh, codec_rank, idx_pos, s))
        if cands:
            cands.sort(key=lambda x: (x[0], x[1], x[2]))
            best = cands[0][3]
        else:
            for s in subs:
                if (_is_full_sub_stream(s, pgs=True) and not _is_text_sub_stream(s)
                        and _norm_lang(s.get("Language")) == "en"):
                    title = str(s.get("Title") or s.get("DisplayTitle") or "")
                    if title and _RE_SDH.search(title):
                        continue
                    best = s
                    break
        if best is None:
            continue
        if best.get("Index") is not None:
            if (ms.get("DefaultSubtitleStreamIndex") != best.get("Index")
                    or not best.get("IsDefault")
                    or any(bool(s.get("IsDefault")) and s is not best for s in subs)):
                ms["DefaultSubtitleStreamIndex"] = best.get("Index")
                for s in subs:
                    s["IsDefault"] = s is best
                changed = True
    return changed


_PROBE_BUDGET_LOCK = threading.Lock()
_PROBE_CALLS = []
_PROBE_RATE_MAX = 5               # per 15 s (AIOStreams stremioStream default is 10/15 s)
_PROBE_RATE_WIN = 15.0
_PROBE_INFLIGHT_LOCK = threading.Lock()
_PROBE_INFLIGHT = set()


def _probe_budget_take():
    now = time.monotonic()
    with _PROBE_BUDGET_LOCK:
        while _PROBE_CALLS and now - _PROBE_CALLS[0] >= _PROBE_RATE_WIN:
            _PROBE_CALLS.pop(0)
        if len(_PROBE_CALLS) >= _PROBE_RATE_MAX:
            return False
        _PROBE_CALLS.append(now)
        return True


def _loopback_conn(src_ip, timeout_s):
    """HTTPConnection to AIOStreams bound to a dedicated loopback source IP so internal
    calls get isolated per-IP rate-limit buckets and never consume client quota."""
    conn = http.client.HTTPConnection(*UPSTREAM, timeout=timeout_s)
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.settimeout(timeout_s)
        s.bind((src_ip, 0))
        s.connect(UPSTREAM)
        conn.sock = s
    except OSError:
        s.close()
    return conn


def _upstream_probe_pi(path, msid, auth, ua, api_key="", req_body=None, timeout_s=12):
    """Loopback pinned PlaybackInfo so AIOStreams playWait probes msid and returns real tracks."""
    p0 = (path or "").split("?", 1)[0]
    if not p0.startswith("/") or p0.startswith("//") or "\r" in p0 or "\n" in p0:
        return None, 0.0
    body = {
        "MediaSourceId": str(msid),
        "IsPlayback": True,
        "EnableDirectPlay": True,
        "EnableDirectStream": True,
        "EnableTranscoding": False,
        "EnableRequiredHttpHeaders": True,
        "EnableUsenet": True,
        "EnableTorrents": False,
        "EnableYouTube": False,
    }
    if req_body:
        try:
            rb = json.loads(req_body) if isinstance(req_body, (bytes, str)) else None
            if isinstance(rb, dict) and isinstance(rb.get("DeviceProfile"), dict):
                body["DeviceProfile"] = rb["DeviceProfile"]
        except Exception:
            pass
    target = p0
    if not auth and api_key:
        target += "?api_key=" + urllib.parse.quote(str(api_key), safe="")
    hdrs = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": ua or "Moonfin-probe",
    }
    if auth:
        hdrs["Authorization"] = auth
    payload = json.dumps(body).encode()
    hdrs["Content-Length"] = str(len(payload))
    t0 = time.monotonic()
    conn = _loopback_conn("127.0.0.2", timeout_s)
    try:
        conn.request("POST", target, body=payload, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
    except Exception:
        return None, time.monotonic() - t0
    finally:
        conn.close()
    dt = time.monotonic() - t0
    if resp.status != 200:
        return None, dt
    try:
        d = json.loads(raw)
    except Exception:
        return None, dt
    mss = [m for m in (d.get("MediaSources") or []) if isinstance(m, dict)] if isinstance(d, dict) else []
    if not mss:
        return None, dt
    sm = _norm_guid(msid)
    for m in mss:
        if _norm_guid(_ms_msid(m)) == sm or _norm_guid(m.get("Id")) == sm:
            return m, dt
    if len(mss) == 1 and mss[0].get("Type") != "Placeholder":
        return mss[0], dt
    return None, dt


# --------------------------------------------------------------------------
# Direct ffprobe fallback for stub-track releases.
# AIOStreams hasTrackLists() returns True for audioTracks rows with NO codec and
# NO language (synthesized from indexer tags), which makes AIOStreams skip BOTH
# stored media_info hydration and ffprobe. pi-filter reads stored media_info itself,
# and for the remaining unprobed stub rows runs the AIOStreams ffprobe binary copied
# to the host (unprivileged user `ubuntu`, loopback engine URLs only, hard timeout,
# small global budget + concurrency cap + per-msid cooldown) and caches tracks 6h.
# --------------------------------------------------------------------------
_FFP_BIN = "/usr/local/lib/aiostreams-ffprobe/ffprobe"
_FFP_ENABLE = True
_FFP_TIMEOUT_S = 10
_FFP_PROBE_TTL = 21600          # 6h
_FFP_COOL = OrderedDict()
_FFP_COOL_MAX = 2000
_FFP_COOL_LOCK = threading.Lock()
_FFP_CALLS = []
_FFP_BUDGET_LOCK = threading.Lock()
_FFP_SEM = threading.Semaphore(2)
_FFP_BUDGET_N = 4               # max 4 direct ffprobes per 20s across all requests
_FFP_BUDGET_WIN = 20.0


def _ffp_budget_take():
    now = time.monotonic()
    with _FFP_BUDGET_LOCK:
        while _FFP_CALLS and now - _FFP_CALLS[0] > _FFP_BUDGET_WIN:
            _FFP_CALLS.pop(0)
        if len(_FFP_CALLS) >= _FFP_BUDGET_N:
            return False
        _FFP_CALLS.append(now)
        return True


def _ffp_stream_url(item_path, msid, auth="", timeout=4.0, api_key=""):
    """Resolve /Videos/<id>/stream.mkv redirect chain on loopback 127.0.0.1:3000 only.
    Returns final http://127.0.0.1:3000 URL or None. Never follows off-loopback hosts."""
    m_it = re.search(r"/Items/([^/?]+)", item_path, re.I)
    if not m_it:
        return None
    iid = m_it.group(1)
    m_pref = re.search(r"(/jellyfin/[0-9a-fA-F-]{36}/[^/]+)", item_path)
    pref = m_pref.group(1) if m_pref else ""
    cur_path = f"{pref}/Videos/{iid}/stream.mkv?Static=true&mediaSourceId={urllib.parse.quote(str(msid), safe='')}"
    if api_key and not auth:
        cur_path += "&" + urllib.parse.urlencode({"api_key": api_key})
    for _hop in range(6):
        c = http.client.HTTPConnection("127.0.0.1", 3000, timeout=timeout)
        try:
            hdrs = {"Range": "bytes=0-0", "User-Agent": "pi-filter-ffprobe"}
            if auth:
                hdrs["Authorization"] = auth
            c.request("GET", cur_path, headers=hdrs)
            r = c.getresponse()
            st = r.status
            loc = r.getheader("Location")
            r.read(32)
        except Exception:
            return None
        finally:
            try:
                c.close()
            except Exception:
                pass
        if st in (301, 302, 303, 307, 308) and loc:
            try:
                nxt = urllib.parse.urljoin("http://127.0.0.1:3000" + cur_path, loc)
                nxt = nxt.replace("https://aiostreams.mysweetpea.cc/", "http://127.0.0.1:3000/", 1)
                nxt = nxt.replace("http://localhost:3000/", "http://127.0.0.1:3000/", 1)
                sp = urllib.parse.urlsplit(nxt)
                host_ok = sp.hostname == "127.0.0.1"
                port = sp.port or 3000
            except ValueError:
                return None
            if not host_ok or port != 3000:
                # Only loopback:3000 engine/debrid URLs are safe for local ffprobe.
                return None
            cur_path = (sp.path or "/") + (("?" + sp.query) if sp.query else "")
            continue
        if st in (200, 206) and cur_path:
            return "http://127.0.0.1:3000" + cur_path
        return None
    return None


def _ffprobe_direct(msid, m, item_path, auth=""):
    """Probe one stub-audio candidate directly via host ffprobe binary. Returns True if real
    tracks cached, False if ffprobe ran/failed to yield tracks, None if skipped (budget/cool)."""
    if not _FFP_ENABLE or not msid or not isinstance(m, dict):
        return None
    if not os.path.isfile(_FFP_BIN) or not os.access(_FFP_BIN, os.X_OK):
        return None
    if _cache_get(_FFP_COOL, msid, _FFP_COOL_LOCK):
        return None
    if _cache_get(_PROBED_TRACKS, msid, _PROBED_TRACKS_LOCK):
        return None
    if not _FFP_SEM.acquire(blocking=False):
        return None
    if not _ffp_budget_take():
        _FFP_SEM.release()
        return None
    try:
        api_key = _query_api_key(item_path)
        url = _ffp_stream_url(item_path, msid, auth, api_key=api_key)
        if not url:
            _cache_put(_FFP_COOL, msid, True, 60.0, _FFP_COOL_MAX, _FFP_COOL_LOCK)
            return False
        if api_key and "api_key=" not in url.lower():
            sep = "&" if "?" in url else "?"
            url = url + sep + urllib.parse.urlencode({"api_key": api_key})
        cmd = [
            _FFP_BIN, "-v", "error",
            "-analyzeduration", "3000000", "-probesize", "10000000",
            "-show_entries",
            "stream=index,codec_type,codec_name,channels:stream_tags=language,title:stream_disposition=default,comment,forced",
            "-of", "json",
        ]
        if auth:
            safe_auth = re.sub(r"[\r\n]+", " ", str(auth)).strip()
            cmd += ["-headers", "Authorization: " + safe_auth + "\r\n"]
        cmd.append(url)
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=_FFP_TIMEOUT_S,
                               env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"})
        except subprocess.TimeoutExpired:
            _cache_put(_FFP_COOL, msid, True, 180.0, _FFP_COOL_MAX, _FFP_COOL_LOCK)
            sys.stderr.write("pi-filter: direct ffprobe timeout msid=%s\n" % msid[:8])
            return False
        except Exception as ex:
            _cache_put(_FFP_COOL, msid, True, 120.0, _FFP_COOL_MAX, _FFP_COOL_LOCK)
            sys.stderr.write("pi-filter: direct ffprobe err msid=%s (%s)\n" % (msid[:8], ex))
            return False
        if r.returncode != 0 or not r.stdout:
            _cache_put(_FFP_COOL, msid, True, 120.0, _FFP_COOL_MAX, _FFP_COOL_LOCK)
            sys.stderr.write("pi-filter: direct ffprobe rc=%s msid=%s\n" % (r.returncode, msid[:8]))
            return False
        try:
            data = json.loads(r.stdout)
        except Exception:
            _cache_put(_FFP_COOL, msid, True, 60.0, _FFP_COOL_MAX, _FFP_COOL_LOCK)
            return False
        pgs_codec = "pgssub" if "pgssub" in IMAGE_SUB_CODECS else next(iter(IMAGE_SUB_CODECS), "pgssub")
        sub_map = {
            "hdmv_pgs_subtitle": pgs_codec, "pgssub": pgs_codec,
            "subrip": "subrip", "srt": "subrip", "ass": "ass", "ssa": "ass",
            "webvtt": "webvtt", "vtt": "webvtt", "mov_text": "mov_text",
            "dvd_subtitle": "dvdsub", "dvb_subtitle": "dvbsub",
        }
        tracks = []
        for st in data.get("streams") or []:
            if not isinstance(st, dict):
                continue
            ctype = st.get("codec_type")
            tags = st.get("tags") or {}
            disp = st.get("disposition") or {}
            idx = st.get("index")
            idx = idx if isinstance(idx, int) else len(tracks)
            title = tags.get("title")
            lang = str(tags.get("language") or "").strip() or None
            if ctype == "audio":
                rows_c = {
                    "type": "audio", "codec": st.get("codec_name"), "language": lang,
                    "index": idx, "default": disp.get("default") == 1, "title": title,
                    "commentary": bool(disp.get("comment") == 1 or (title and _RE_COMMENTARY.search(str(title)))),
                }
                ch = _channels(st.get("channels"))
                if ch > 0:
                    rows_c["channels"] = ch
                tracks.append(rows_c)
            elif ctype == "subtitle":
                cn = str(st.get("codec_name") or "").lower()
                tracks.append({
                    "type": "subtitle", "codec": sub_map.get(cn, cn), "language": lang,
                    "index": idx, "default": disp.get("default") == 1,
                    "forced": disp.get("forced") == 1, "title": title,
                })
        payload = _mi_streams_payload(m, tracks, m.get("Bitrate"))
        if not payload:
            _cache_put(_FFP_COOL, msid, True, 300.0, _FFP_COOL_MAX, _FFP_COOL_LOCK)
            return False
        _cache_put(_PROBED_TRACKS, msid, payload, _FFP_PROBE_TTL, _PROBED_TRACKS_MAX, _PROBED_TRACKS_LOCK)
        _hydrate_ms_inplace(m)
        with _PROBE_COOL_LOCK:
            _PROBE_COOL.pop(msid, None)
        with _PROBE_TRIED_LOCK:
            _PROBE_TRIED.pop(msid, None)
        return True
    finally:
        _FFP_SEM.release()


def _verify_unpinned_pick(j, path, ua, auth, req_body, caps):
    """Unpinned PlaybackInfo: when top pick is only an English-audio HINT, loopback-probe up to
    3 candidates (5/15s budget, single-flight, circuit-break on slow prober queue) until one is
    confirmed to have playable English audio. Never blanks the source list."""
    if not isinstance(j, dict) or _pinned_source_id(path, req_body):
        return False
    ms = j.get("MediaSources")
    if not isinstance(ms, list) or not ms or not all(isinstance(x, dict) for x in ms):
        return False
    real_ms = [m for m in ms if m.get("Type") != "Placeholder"]
    if not real_ms:
        return False
    cls = _client_class(ua, auth)
    br_cap = _bitrate_cap(ua, auth)
    im = _RE_ITEM_HINT.search(path or "")
    orig = _orig_lang(j, im.group(1) if im else None)
    info0 = _inspect_source(real_ms[0])
    # Early-return when Band 4 rests on an explicit English audio track; do NOT short-circuit
    # when Band 4 was reached only via an unprobed English-audio hint (en_tracks empty).
    if info0["en_tracks"] and _lang_band_info(info0, cls, orig, caps)[0] == 4:
        return False

    def _rank(m, subs_cap=True):
        return _src_rank_info(_inspect_source(m), cls, orig, False, caps, subs_cap=subs_cap,
                              trusted=_trusted_groups(), bitrate_cap=br_cap)

    foreign_auds = ("fr", "de", "es", "it", "pt", "tr", "pl", "ru", "nl", "hi", "ar")
    cands = []
    for pos, m in enumerate(real_ms):
        info = _inspect_source(m)
        if info["en_audio"] or info.get("is_placeholder"):
            continue
        msid = _ms_msid(m)
        if not msid:
            continue
        if _cache_get(_PROBE_TRIED, msid, _PROBE_TRIED_LOCK) or _cache_get(_PROBE_COOL, msid, _PROBE_COOL_LOCK):
            continue
        _pc = _cache_get(_PROBED_TRACKS, msid, _PROBED_TRACKS_LOCK)
        if _pc and any(isinstance(s, dict) and s.get("Language") for s in (_pc.get("streams") or []) if s.get("Type") == "Audio"):
            continue
        # Probe candidates whose audio is UNKNOWN too — _src_rank returns None for Codec=None
        # on Roku/browser/phone (RESTRICTED_VIDEO), yet loopback probing is how we learn codecs.
        # Never probe known-undecodable audio or video we cannot decode.
        if not _video_ok(info, cls, caps):
            continue
        if info["acodec"] and not _audio_playable_for_rank(info, cls, caps):
            continue
        if cls == "tizen" and info["nsub"] > TIZEN_MAX_TEXT_TRACKS:
            continue
        is_hint = (info.get("en_audio_hint") or 0) > 0
        clean_unknown = (not info.get("aud_known_lang") and info.get("dflt_lang") not in foreign_auds
                         and not info.get("vostfr_fn"))
        if not (is_hint or clean_unknown):
            continue
        if info["en_audio_hint"] >= 2:
            p_pri = 0
        elif info.get("dual_only") and info["en_audio_hint"] == 1:
            p_pri = 1
        elif info.get("en_audio_hint") == 1:
            p_pri = 2
        elif orig == "en" and clean_unknown:
            p_pri = 2   # English-original movie/show with unlabelled audio: very likely English
        elif info.get("jpn_only_fn"):
            p_pri = 4
        else:
            p_pri = 3
        cands.append((p_pri, pos, m, msid))

    def _probe_one(m, msid):
        """Probe one candidate at most once if budget/inflight allows -> (ok_en, probed_ok, dt, executed)."""
        with _PROBE_INFLIGHT_LOCK:
            if msid in _PROBE_INFLIGHT:
                return False, False, 0.0, False
            if not _probe_budget_take():
                return False, False, 0.0, False
            _PROBE_INFLIGHT.add(msid)
        try:
            pms, dt = _upstream_probe_pi(path, msid, auth, ua, _query_api_key(path), req_body)
        finally:
            with _PROBE_INFLIGHT_LOCK:
                _PROBE_INFLIGHT.discard(msid)
        if not isinstance(pms, dict):
            _cache_put(_PROBE_COOL, msid, True, 90, 2000, _PROBE_COOL_LOCK)
            return False, False, dt, True
        mq = ((pms.get("aiostreams") or {}).get("mediaInfoQuality") if isinstance(pms.get("aiostreams"), dict) else None)
        streams = pms.get("MediaStreams") or []
        has_real_lang = any(isinstance(s, dict) and s.get("Type") == "Audio" and _norm_lang(s.get("Language")) for s in streams)
        if mq == "probe" or has_real_lang:
            _cache_put(_PROBED_TRACKS, msid, _probed_payload(pms), 21600, _PROBED_TRACKS_MAX, _PROBED_TRACKS_LOCK)
            _hydrate_ms_inplace(m)
            info_m = _inspect_source(m)
            r_m = _rank(m, subs_cap=True)
            if r_m is not None and _best_en_track_in_info(info_m, cls, caps):
                return True, True, dt, True
            return False, True, dt, True
        # Inconclusive: AIOStreams returned placeholder audio rows (no codec, no language) without
        # running ffprobe. Brief cooldown only — do NOT demote English hints as "probed non-English".
        _cache_put(_PROBE_COOL, msid, True, 90, 2000, _PROBE_COOL_LOCK)
        return False, False, dt, True

    def _needs_ffp(mm):
        inf_m = _inspect_source(mm)
        return (not inf_m.get("acodec")) and (not inf_m.get("en_audio"))

    changed = False
    tried_this_req = 0
    ffp_req_left = 2
    ffp_seen = set()
    if cands:
        cands.sort(key=lambda x: (x[0], x[1]))
        for _p, _pos, m, msid in cands[:8]:
            if tried_this_req >= 3 and ffp_req_left <= 0:
                break
            ok_en, probed_ok, dt, executed = False, False, 0.0, False
            if tried_this_req < 3:
                ok_en, probed_ok, dt, executed = _probe_one(m, msid)
                if executed:
                    tried_this_req += 1
            if not ok_en and not probed_ok and ffp_req_left > 0 and msid and msid not in ffp_seen and _needs_ffp(m):
                ffp_seen.add(msid)
                ffp_req_left -= 1
                res_f = _ffprobe_direct(msid, m, path, auth)
                if res_f is not None:
                    changed = True
                    if res_f:
                        probed_ok = True
                        ok_en = _best_en_track_in_info(_inspect_source(m), cls, caps)
            if not executed and not probed_ok:
                continue
            changed = True
            if ok_en:
                break
            if not probed_ok and dt > 3.0 and ffp_req_left <= 0:
                # Prober busy / slow: circuit-break further loopback probes.
                break

    # Re-sort surviving sources with the newly learned tracks applied so a probed
    # non-English candidate drops below English-sub-only candidates.
    orig_order = {id(m): i for i, m in enumerate(real_ms)}

    def _sort_key(m):
        r = _rank(m, subs_cap=False)
        return (-r if r is not None else float("inf"), _tie_key(_inspect_source(m), m), orig_order.get(id(m), 0))

    def _ordered_cap(real_pool):
        if cls == "tizen":
            return _tizen_hybrid_select(real_pool, cls, orig, caps, lambda m, sc: _rank(m, subs_cap=sc))
        return sorted(real_pool, key=_sort_key)

    ordered_real = _ordered_cap(real_ms)

    # Subtitle fallback discovery: if our best remaining pick lacks English audio and lacks
    # known English sub language on its rows, one probe can reveal real subtitle languages.
    top_now = ordered_real[0]
    if top_now.get("Type") != "Placeholder":
        ti = _inspect_source(top_now)
        msid_t = _ms_msid(top_now)
        if (not ti["en_audio"] and not ti["en_subs"] and tried_this_req < 3
                and msid_t and not _cache_get(_PROBE_TRIED, msid_t, _PROBE_TRIED_LOCK)
                and not _cache_get(_PROBE_COOL, msid_t, _PROBE_COOL_LOCK)
                and not _cache_get(_PROBED_TRACKS, msid_t, _PROBED_TRACKS_LOCK)):
            _ok_en2, _pok2, _dt2, ex2 = _probe_one(top_now, msid_t)
            if ex2:
                tried_this_req += 1
                changed = True
                # re-check if this fallback actually had English audio after all
                if _best_en_track_in_info(_inspect_source(top_now), cls, caps):
                    ordered_real = _ordered_cap(real_ms)
        # Direct ffprobe on top stub-audio source when still no codec known (bounded 1 per req here)
        ti2 = _inspect_source(top_now)
        if (not ti2.get("acodec") and not ti2.get("en_audio") and msid_t
                and _needs_ffp(top_now) and msid_t not in ffp_seen):
            ffp_seen.add(msid_t)
            res_t = _ffprobe_direct(msid_t, top_now, path, auth)
            if res_t:
                changed = True
                ordered_real = _ordered_cap(real_ms)

    ph_tail = [m for m in j.get("MediaSources") or [] if isinstance(m, dict) and m.get("Type") == "Placeholder"]
    new_list = ordered_real + ph_tail
    if new_list != j.get("MediaSources"):
        j["MediaSources"] = new_list
        changed = True
    return changed


# ==========================================================================
# Unpinned PlaybackInfo trimming
# ==========================================================================

def _trim_unpinned_playbackinfo(j, path, req_body=None):
    """Unpinned PlaybackInfo returns only ranked [0], re-stamped with real ETag msid."""
    if not isinstance(j, dict):
        return False
    p0 = path.split("?", 1)[0]
    if not p0.rstrip("/").lower().endswith("/playbackinfo"):
        return False
    ms = j.get("MediaSources")
    if not isinstance(ms, list) or not ms:
        return False
    if _pinned_source_id(path, req_body):
        return False
    nonph = [m for m in ms if isinstance(m, dict) and m.get("Type") != "Placeholder"]
    if not nonph:
        return False
    changed = nonph[0] is not ms[0] or len(ms) > 1
    if changed:
        j["MediaSources"] = ms = [nonph[0]]
        if isinstance(j.get("MediaSourceCount"), int):
            j["MediaSourceCount"] = 1
        changed = True
    src = ms[0]
    if isinstance(src, dict):
        m = _RE_ITEM_HINT.search(p0)
        item_id = _norm_guid(m.group(1)) if m else None
        msid = src.get("ETag")
        if not msid and isinstance(src.get("aiostreams"), dict):
            msid = src["aiostreams"].get("id")
        sid = str(src.get("Id") or "")
        if msid and (not sid or (item_id and _norm_guid(sid) == item_id)):
            src["Id"] = str(msid)
            changed = True
    return changed


# ==========================================================================
# Cold-cache orig-language prime + uncapped Search API fallback
# ==========================================================================

def _query_api_key(path):
    _, _, q = (path or "").partition("?")
    for k, v in urllib.parse.parse_qsl(q, keep_blank_values=True):
        if k.lower() == "api_key" and v:
            return v
    return ""


def _prime_item_orig(path, item_id, auth, ua, api_key=""):
    """Warm _ITEM_ORIG for a cold PlaybackInfo; returns fetched item (or None) for reuse."""
    norm_id = _norm_guid(item_id)
    if _ITEM_ORIG.get(norm_id) is not None or _ORIG_TRIED.get(norm_id):
        return None
    m = _RE_PLAYBACKINFO.match(path.split("?", 1)[0])
    if not m:
        return None
    item = _upstream_item_json(m.group(1), m.group(2), auth, ua, api_key=api_key)
    if not isinstance(item, dict):
        _ORIG_TRIED.set(norm_id, True, _ORIG_MISS_TTL)
        return None
    try:
        got = _orig_lang(item, norm_id)
        if not got:
            # Long negative-cache only when item genuinely lacks TMDB/IMDb IDs;
            # short retry window when TMDB failed transiently.
            _ORIG_TRIED.set(norm_id, True, _ORIG_MISS_TTL if _has_ext_id(item) else _ORIG_NOID_TTL)
        sys.stderr.write("pi-filter: prime %s -> %s\n" % (norm_id[:8], got or "miss"))
    except Exception:
        _ORIG_TRIED.set(norm_id, True, _ORIG_MISS_TTL)
    return item


_SEARCH_TTL = 600
_SEARCH_MISS_TTL = 20
_SEARCH = _TTLCache(maxsize=250)
_ADMIN_BASIC = None
_ADMIN_BASIC_AT = 0.0
_CFG_FILE = "/opt/moonbase-lite/config.json"

_LANG3 = {
    "english": "eng", "japanese": "jpn", "spanish": "spa", "latino": "spa",
    "french": "fra", "german": "deu", "italian": "ita", "portuguese": "por",
    "korean": "kor", "chinese": "zho", "mandarin": "zho", "cantonese": "yue",
    "hindi": "hin", "tamil": "tam", "telugu": "tel", "russian": "rus",
    "arabic": "ara", "dutch": "nld", "polish": "pol", "turkish": "tur",
    "swedish": "swe", "norwegian": "nor", "danish": "dan", "finnish": "fin",
    "czech": "ces", "greek": "ell", "hebrew": "heb", "thai": "tha",
    "vietnamese": "vie", "indonesian": "ind", "ukrainian": "ukr",
    "romanian": "ron", "hungarian": "hun", "bulgarian": "bul",
    "malay": "msa", "tagalog": "tgl", "filipino": "fil",
    "slovak": "slk", "croatian": "hrv", "serbian": "srp",
}
_LANG3_IGNORE = frozenset({
    "unknown", "und", "undetermined", "none", "null", "dual", "multi",
    "original", "dubbed", "zxx", "mis", "mul",
})
_CH_COUNT = {
    "1.0": 1, "2.0": 2, "2": 2, "3.0": 3, "5.1": 6, "6.0": 6, "6": 6, "7.1": 8, "8.0": 8,
}
_RES_DIM = {
    "2160p": (3840, 2160), "1080p": (1920, 1080), "720p": (1280, 720),
    "480p": (854, 480), "360p": (640, 360),
}
_RE_RES_NAME = re.compile(r"\b(2160p|4k|1080p|720p|480p|360p)\b", re.I)
_RES_TOKENS = {"4k": "2160p"}
_META_LANG_IGNORE = frozenset({
    "dual audio", "dual", "multi", "multi-subs", "multi subs", "unknown", "und",
    "original", "dubbed", "",
})


def _res_from_meta(meta, name=""):
    """(w, h) when MediaStreams lack Width: aiostreams.resolution, then name token."""
    dim = _RES_DIM.get(str((meta or {}).get("resolution") or "").strip().lower())
    if not dim:
        m = _RE_RES_NAME.search(str(name or ""))
        if m:
            tok = m.group(1).lower()
            dim = _RES_DIM.get(_RES_TOKENS.get(tok, tok))
    return dim or (0, 0)


def _lang_from_meta(meta):
    """Default-track language for single-language releases whose track has none."""
    raw = (meta or {}).get("languages")
    if not isinstance(raw, (list, tuple)):
        return ""
    names = [str(x).strip().lower() for x in raw if str(x).strip()]
    names = [n for n in names if n not in _META_LANG_IGNORE]
    if len(names) != 1:
        return ""
    return _norm_lang(names[0])


def _tie_key(info, ms):
    """Deterministic order for equal scores: AIOStreams list order is not stable
    between requests, so bitrate, height and msid decide instead of position."""
    return (-info["bitrate"], -info["height"], str((ms or {}).get("Id") or ""))
_AUDIO_TAG_CODEC = {
    "AAC": "aac", "DD+": "eac3", "EAC3": "eac3", "DDP": "eac3",
    "DD": "ac3", "AC3": "ac3", "DTS": "dts", "DTS-HD": "dts", "DTS-HD MA": "dts",
    "TRUEHD": "truehd", "FLAC": "flac", "OPUS": "opus",
    "MP3": "mp3", "PCM": "pcm", "LPCM": "pcm",
}


def _lang3(name):
    s = str(name or "").strip().lower()
    if not s:
        return ""
    if s in _LANG3_IGNORE:
        return ""
    if "portuguese" in s:
        return "por"
    first = s.split()[0]
    if first in _LANG3_IGNORE:
        return ""
    return _LANG3.get(s) or _LANG3.get(first) or first[:3]


def _channels(v):
    if isinstance(v, int):
        return v
    try:
        return int(v)
    except (TypeError, ValueError):
        return _CH_COUNT.get(str(v or "").strip(), 0)


def _admin_basic():
    global _ADMIN_BASIC, _ADMIN_BASIC_AT
    if _ADMIN_BASIC:
        return _ADMIN_BASIC
    if _ADMIN_BASIC == "" and time.monotonic() - _ADMIN_BASIC_AT < 60.0:
        return ""
    try:
        with open(_CFG_FILE) as f:
            cfg = json.load(f)
        u, p = cfg.get("config_uuid"), cfg.get("config_password")
        _ADMIN_BASIC = (
            "Basic " + base64.b64encode(("%s:%s" % (u, p)).encode()).decode()
        ) if u and p else ""
    except Exception:
        _ADMIN_BASIC = ""
    _ADMIN_BASIC_AT = time.monotonic()
    return _ADMIN_BASIC


def _search_id(item):
    if not isinstance(item, dict):
        return None
    pids = item.get("ProviderIds") or {}
    path = str(item.get("Path") or "")
    if str(item.get("Type") or "") == "Episode":
        m = _RE_SERIES_IMDB.search(path)
        sid = m.group(1) if m else None
        if not sid:
            tm = _RE_TMDB_PATH.search(path)
            if tm:
                sid = "tmdb:%s" % tm.group(1)
        se, ep = item.get("ParentIndexNumber"), item.get("IndexNumber")
        if sid and se is not None and ep is not None:
            return "series", "%s:%s:%s" % (sid, se, ep)
        return None
    if pids.get("Imdb"):
        return "movie", str(pids["Imdb"])
    if pids.get("Tmdb"):
        return "movie", "tmdb:%s" % pids["Tmdb"]
    m = _RE_MOVIE_ID.search(path)
    if m:
        return "movie", m.group(1)
    tm = _RE_TMDB_PATH.search(path)
    return ("movie", "tmdb:%s" % tm.group(1)) if tm else None


class _SearchTransient(Exception):
    pass


_SEARCH_CALLS = []


def _search_budget_take():
    now = time.monotonic()
    with _PROBE_BUDGET_LOCK:
        while _SEARCH_CALLS and now - _SEARCH_CALLS[0] >= 10.0:
            _SEARCH_CALLS.pop(0)
        if len(_SEARCH_CALLS) >= 4:  # upstream limit is 5 per 10s; keep margin
            return False
        _SEARCH_CALLS.append(now)
        return True


def _search_streams(kind, sid):
    key = "%s|%s" % (kind, sid)
    auth = _admin_basic()
    if not auth:
        return None

    def _load():
        if not _search_budget_take():
            raise _SearchTransient()
        q = urllib.parse.urlencode({"type": kind, "id": sid})
        conn = _loopback_conn("127.0.0.3", 25)
        try:
            conn.request("GET", "/api/v1/search?" + q,
                         headers={"Authorization": auth, "Accept": "application/json"})
            resp = conn.getresponse()
            raw = resp.read(_MAX_UPSTREAM_BYTES + 1)
            if len(raw) > _MAX_UPSTREAM_BYTES:
                raise _SearchTransient()
        except _SearchTransient:
            raise
        except Exception as exc:
            raise _SearchTransient() from exc
        finally:
            conn.close()
        if resp.status != 200:
            if resp.status == 429 or resp.status >= 500:
                raise _SearchTransient()
            return None
        try:
            return (json.loads(raw).get("data") or {}).get("results") or []
        except Exception:
            return None

    try:
        return _SEARCH.get_or_load(key, _load, _SEARCH_TTL, miss_ttl=_SEARCH_MISS_TTL)
    except _SearchTransient:
        return None


_RE_DV_TAG = re.compile(r"\bDV\d*\b")


def _visual_range(p):
    tags = {str(t).strip().upper() for t in (p.get("visualTags") or []) if t}
    if not tags:
        return "", ""
    has_dv = any(_RE_DV_TAG.search(t) or "DOVI" in t or "DOLBY" in t for t in tags)
    has_hdr10p = any("HDR10+" in t or "HDR10PLUS" in t for t in tags)
    has_hlg = any("HLG" in t for t in tags)
    has_hdr10 = any("HDR10" in t for t in tags)
    has_hdr = any(("HDR" in t and "NOHDR" not in t and "NON-HDR" not in t) or "HLG" in t for t in tags)
    if has_dv and has_hdr:
        if has_hdr10p:
            return "HDR", "DOVIWithHDR10Plus"
        if has_hlg and not has_hdr10:
            return "HDR", "DOVIWithHLG"
        return "HDR", "DOVIWithHDR10"
    if has_dv:
        return "HDR", "DOVI"
    if has_hdr10p:
        return "HDR", "HDR10Plus"
    if has_hlg and not has_hdr10:
        return "HDR", "HLG"
    if has_hdr:
        return "HDR", "HDR10"
    return "SDR", "SDR"


def _ms_from_stream(s):
    """Jellyfin MediaSource shape for a Search API stream (no fabricated codecs)."""
    if not isinstance(s, dict) or not s.get("url"):
        return None
    if s.get("type") not in (None, "usenet"):
        return None
    p = s.get("parsedFile") or {}
    fn = str(s.get("filename") or "")
    enc = str(p.get("encode") or "").strip().lower()
    # Never fabricate "h264" when encode is unknown: restricted clients must
    # see unknown video as unverified rather than safe H.264.
    vcodec = _codec_alias(enc, _VID_ALIAS) if enc else ""
    w, h = _res_from_meta(p, fn)
    vrange, vrtype = _visual_range(p)
    try:
        v_idx = int(p.get("videoIndex") or 0)
    except (TypeError, ValueError):
        v_idx = 0
    if v_idx < 0:
        v_idx = 0
    used_idx = {v_idx}

    streams = [{
        "Type": "Video", "Index": v_idx, "Codec": vcodec,
        "Width": w, "Height": h, "IsDefault": True, "IsForced": False,
        "IsTextSubtitleStream": False, "VideoRange": vrange, "VideoRangeType": vrtype,
        "DisplayTitle": ("%s %s" % (p.get("resolution") or "", vcodec.upper())).strip(),
    }]

    default_idx = None
    for t in p.get("audioTracks") or []:
        if not isinstance(t, dict) or t.get("index") is None:
            continue
        try:
            idx = int(t["index"])
        except (TypeError, ValueError):
            continue
        if idx < 0:
            continue
        if idx in used_idx:
            idx = 0
            while idx in used_idx:
                idx += 1
        used_idx.add(idx)
        codec = _codec_alias(t.get("codec"), _AUD_ALIAS)
        ch = t.get("channels")
        d = {
            "Type": "Audio", "Index": idx, "Codec": codec, "Language": _lang3(t.get("lang")),
            "Channels": _channels(ch), "ChannelLayout": str(ch or ""),
            "IsDefault": bool(t.get("default")), "IsForced": False,
            "IsTextSubtitleStream": False,
            "Title": str(t.get("title") or ""),
            "DisplayTitle": ("%s %s %s" % (t.get("lang") or "", codec.upper(), ch or "")).strip(),
        }
        if t.get("default") and default_idx is None:
            default_idx = idx
        streams.append(d)

    if not any(x["Type"] == "Audio" for x in streams):
        tags = p.get("audioTags") or []
        if tags:
            upper_tags = [str(x).strip().upper() for x in tags if x]
            concrete = [t for t in upper_tags if t != "ATMOS"]
            tag = concrete[0] if concrete else upper_tags[0]
            codec = _AUDIO_TAG_CODEC.get(tag, "" if tag == "ATMOS" else _codec_alias(tag, _AUD_ALIAS))
            chs = p.get("audioChannels") or []
            langs = p.get("languages") or []
            a_idx = 1 if v_idx == 0 else 0
            if a_idx in used_idx:
                a_idx = 0
                while a_idx in used_idx:
                    a_idx += 1
            used_idx.add(a_idx)
            streams.append({
                "Type": "Audio", "Index": a_idx, "Codec": codec,
                "Language": _lang3(langs[0]) if langs else "",
                "Channels": _channels(chs[0]) if chs else 0,
                "ChannelLayout": str(chs[0]) if chs else "",
                "IsDefault": True, "IsForced": False, "IsTextSubtitleStream": False,
                "DisplayTitle": ("%s %s %s" % (
                    langs[0] if langs else "", codec.upper(), chs[0] if chs else ""
                )).strip(),
            })
            default_idx = a_idx

    if default_idx is None:
        aud = [x for x in streams if x["Type"] == "Audio"]
        if aud:
            default_idx = aud[0]["Index"]
            aud[0]["IsDefault"] = True

    for t in p.get("subtitleTracks") or []:
        if not isinstance(t, dict) or t.get("index") is None:
            continue
        try:
            idx = int(t["index"])
        except (TypeError, ValueError):
            continue
        if idx < 0:
            continue
        if idx in used_idx:
            idx = 0
            while idx in used_idx:
                idx += 1
        used_idx.add(idx)
        sub_codec = str(t.get("codec") or "").strip().lower()
        is_text = sub_codec in TEXT_SUB_CODECS
        streams.append({
            "Type": "Subtitle", "Index": idx,
            "Codec": sub_codec,
            "Language": _lang3(t.get("lang")),
            "IsDefault": bool(t.get("default")),
            "IsForced": bool(t.get("forced")),
            "IsTextSubtitleStream": is_text,
            "DeliveryMethod": "Embed",
            "Title": str(t.get("title") or ""),
            "DisplayTitle": ("%s - %s" % (t.get("lang") or "", t.get("title") or "")).strip(" -"),
        })

    dur = p.get("duration")
    try:
        if isinstance(dur, str) and ":" in dur:
            parts = [float(x) for x in dur.strip().split(":")]
            dur_sec = sum(v * (60 ** i) for i, v in enumerate(reversed(parts)))
        else:
            dur_sec = float(dur) if dur else (float(s.get("duration") or 0) / 1000.0)
        ticks = int(dur_sec * 10_000_000) if dur_sec > 0 else 0
    except (TypeError, ValueError):
        dur_sec = 0.0
        ticks = 0
    try:
        size = int(s.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    try:
        bitrate = int(s.get("bitrate") or 0)
    except (TypeError, ValueError):
        bitrate = 0
    if not bitrate and size > 0 and dur_sec > 0:
        bitrate = int(size * 8 / dur_sec)

    em = _RE_EXT.search(fn)
    ext = em.group(1).lower() if em else ""
    cont = _CONT_ALIAS.get(ext, ext) if ext in _RE_KNOWN_CONTS else "mkv"

    _syn_id = hashlib.md5(str(s.get("url")).encode()).hexdigest()
    return {
        "Id": _syn_id,
        "ETag": _syn_id,
        "Name": fn, "Path": s.get("url"), "Protocol": "Http",
        "Container": cont,
        "Bitrate": bitrate or None, "Size": size or None,
        "RunTimeTicks": ticks or None, "DefaultAudioStreamIndex": default_idx,
        "SupportsDirectPlay": True, "SupportsDirectStream": False,
        "IsRemote": True, "VideoType": "VideoFile",
        "MediaStreams": streams,
        "aiostreams": {
            "filename": fn,
            "releaseGroup": p.get("releaseGroup") or "",
            "quality": p.get("quality") or "",
            "languages": p.get("languages") or [],
        },
    }


def _search_pick(item, caps, cls, max_br=0):
    """Best fully-playable stream in the title's uncapped Search list."""
    sid = _search_id(item)
    if not sid:
        return None
    streams = _search_streams(*sid)
    if not streams:
        return None
    cands = [m for m in (_ms_from_stream(s) for s in streams) if m]
    if not cands:
        return None

    infos = [_inspect_source(m) for m in cands]
    prefer_eng = any(info["dflt_lang"] == "en" for info in infos)
    orig = _orig_lang(item, item.get("Id"))
    trusted = _trusted_groups()

    def _rank_all(subs_cap=True):
        out = []
        for i, (m, info) in enumerate(zip(cands, infos, strict=True)):
            r = _src_rank_info(
                info, cls, orig, prefer_eng, caps,
                video_only=False, subs_cap=subs_cap, trusted=trusted,
                bitrate_cap=max_br or None,
            )
            if r is not None:
                out.append((r, i, m, info))
        return out

    # Rank full pool (subs_cap=False), apply max_br narrowing FIRST on full candidates, then hybrid cap.
    ranked = _rank_all(subs_cap=False)
    if not ranked:
        return None
    if max_br:
        within = [x for x in ranked if 0 < x[3]["bitrate"] <= max_br]
        if not within:
            within = [x for x in ranked if not x[3]["bitrate"]]
        if within:
            ranked = within

    if cls == "tizen":
        in_cap_infos = [x[3] for x in ranked if x[3].get("nsub", 0) <= TIZEN_MAX_TEXT_TRACKS]
        if _tizen_has_incap_english(in_cap_infos, cls, caps):
            ranked = [x for x in ranked if x[3].get("nsub", 0) <= TIZEN_MAX_TEXT_TRACKS]
        else:
            _over_ok = [x for x in ranked if x[3].get("nsub", 0) <= TIZEN_MAX_TEXT_TRACKS or _best_en_track_in_info(x[3], cls, caps)]
            ranked = _over_ok or ranked  # never blank _search_pick when >30 non-English pools are all that exist
    if not ranked:
        return None

    ranked.sort(key=lambda t: (-t[0], _tie_key(t[3], t[2]), t[1]))
    return ranked[0][2]


def _probe_codec_playable(cands, cls, caps, path, auth, ua, api_key, req_body, max_br=0, max_probe=4):
    """Probe up to max_probe video-playable sources with unknown/uncertain audio codecs
    (indexer entries often carry Codec=None even when the file has AAC) and return the
    first one that proves fully direct-playable on this device, else None."""
    if not cls or not isinstance(cands, list):
        return None
    ordered = []
    for idx, m in enumerate(cands):
        if not isinstance(m, dict) or m.get("Type") == "Placeholder":
            continue
        info = _inspect_source(m)
        if not _video_ok(info, cls, caps):
            continue
        if _fully_playable(m, cls, caps, subs_cap=False) is True:
            continue
        # Never spend probes on audio codecs already known incompatible.
        if info["acodec"] and not _audio_playable_for_rank(info, cls, caps):
            continue
        br = info["bitrate"]
        if max_br and br and br > max_br:
            continue
        hint = info.get("en_audio_hint") or 0
        # Prefer English hints, then higher resolution tier, preserving ranked pool order
        # (never drop to tiny SD rips just to chase an unverified codec guess).
        w_tier = 2 if info["width"] >= 1900 else (1 if info["width"] >= 1260 else 0)
        ordered.append((0 if hint >= 1 else 1, -w_tier, idx, m))
    ordered.sort(key=lambda t: (t[0], t[1], t[2]))
    tried = 0
    attempted_ids = set()
    for _pri, _wt, _idx, m in ordered:
        if tried >= max_probe:
            break
        attempted_ids.add(id(m))
        msid = _ms_msid(m)
        if not msid:
            continue
        if _cache_get(_PROBE_TRIED, msid, _PROBE_TRIED_LOCK) or _cache_get(_PROBE_COOL, msid, _PROBE_COOL_LOCK):
            continue
        if not _cache_get(_PROBED_TRACKS, msid, _PROBED_TRACKS_LOCK):
            with _PROBE_INFLIGHT_LOCK:
                if msid in _PROBE_INFLIGHT:
                    continue
                if not _probe_budget_take():
                    tried = max_probe  # budget exhausted -> stop probing, run last-resort fallback
                    break
                _PROBE_INFLIGHT.add(msid)
            try:
                pms, dt = _upstream_probe_pi(path, msid, auth, ua, api_key, req_body)
            finally:
                with _PROBE_INFLIGHT_LOCK:
                    _PROBE_INFLIGHT.discard(msid)
            tried += 1
            if not isinstance(pms, dict):
                _cache_put(_PROBE_COOL, msid, True, 90, 2000, _PROBE_COOL_LOCK)
                continue
            streams = pms.get("MediaStreams") or []
            mq = (pms.get("aiostreams") or {}).get("mediaInfoQuality") if isinstance(pms.get("aiostreams"), dict) else None
            has_real_lang = any(isinstance(s, dict) and s.get("Type") == "Audio" and _norm_lang(s.get("Language")) for s in streams)
            if mq != "probe" and not has_real_lang:
                _cache_put(_PROBE_COOL, msid, True, 90, 2000, _PROBE_COOL_LOCK)
                continue
            _cache_put(_PROBED_TRACKS, msid, _probed_payload(pms), 21600, _PROBED_TRACKS_MAX, _PROBED_TRACKS_LOCK)
        _hydrate_ms_inplace(m)
        if _fully_playable(m, cls, caps, subs_cap=False) is True:
            return m
    # Last resort: a video-playable source with UNKNOWN audio codec (often AAC) beats a
    # source whose audio codec is KNOWN to be undecodable on this device (guaranteed silent).
    for _pri, _wt, _idx, m in ordered:
        if id(m) in attempted_ids:
            continue
        inf2 = _inspect_source(m)
        if inf2["acodec"]:
            continue
        if inf2.get("aud_known_lang") and not inf2.get("en_audio"):
            continue
        msid_f = _ms_msid(m)
        if _cache_get(_PROBE_TRIED, msid_f, _PROBE_TRIED_LOCK) or _cache_get(_PROBE_COOL, msid_f, _PROBE_COOL_LOCK):
            continue
        if _cache_get(_PROBED_TRACKS, msid_f, _PROBED_TRACKS_LOCK):
            continue  # already-known tracks that failed _fully_playable above
        if _video_ok(inf2, cls, caps):
            return m
    return None


def _profile_fix_playbackinfo(j, path, ua, auth, caps, primed_item=None, req_body=None):
    """Swap a pinned/top source this device cannot direct-play for one it can.
    Explicit user MediaSourceId picks are NEVER swapped (manual version selection is sacred)."""
    if not isinstance(j, dict):
        return False
    if _pinned_source_id(path, req_body):
        return False
    p0 = path.split("?", 1)[0]
    if not p0.rstrip("/").lower().endswith("/playbackinfo"):
        return False
    ms = j.get("MediaSources")
    if not isinstance(ms, list) or not ms:
        return False
    cls = _client_class(ua, auth)
    if cls is None:
        return False
    if _fully_playable(ms[0], cls, caps, subs_cap=False) is not False:
        return False

    m = _RE_PLAYBACKINFO.match(p0)
    if not m:
        return False
    prefix, raw_item_id = m.group(1), m.group(2)
    api_key = _query_api_key(path)
    item = primed_item if isinstance(primed_item, dict) else _upstream_item_json(prefix, raw_item_id, auth, ua, api_key=api_key)
    if not isinstance(item, dict):
        return False

    max_br = _bitrate_cap(ua, auth)
    cands = []
    if isinstance(item.get("MediaSources"), list) and item["MediaSources"]:
        if len(item["MediaSources"]) >= 2:
            _fix_media_sources(item, ua, auth, raw_item_id, caps=caps)
        require_h264 = _limited(ua, auth) and caps is None
        _filt_obj(item, require_h264, max_br, cls=cls, caps=caps)
        cands = item.get("MediaSources") or []

    picked = None
    via = ""
    cands_br = _derived_bitrate(cands[0]) if cands else 0
    if (cands and _fully_playable(cands[0], cls, caps, subs_cap=False) is True
            and (not max_br or cands_br <= max_br)):
        picked = cands[0]
    if picked is None:
        picked = _search_pick(item, caps, cls, max_br=max_br)
        if picked is not None:
            via = " via search"
    if picked is None and cands and _fully_playable(cands[0], cls, caps, subs_cap=False) is True:
        picked = cands[0]
    if picked is None:
        picked = _probe_codec_playable(cands, cls, caps, path, auth, ua, api_key, req_body, max_br=max_br)
        if picked is not None:
            via = " via codec probe"
    if picked is None:
        return False

    j["MediaSources"] = [picked]
    if isinstance(j.get("MediaSourceCount"), int):
        j["MediaSourceCount"] = 1
    _ce = (caps or {}).get("containers", {}).get("mkv") or {}
    sys.stderr.write(
        "pi-filter: playbackinfo swapped %s for %s (%s%s) caps[video=%s audio=%s maxch=%s]\n"
        % ((ms[0].get("Id") or "")[:8], (picked.get("Id") or "")[:8], cls, via,
           sorted(_ce.get("video") or []), sorted(_ce.get("audio") or []),
           (caps or {}).get("maxch"))
    )
    return True


# ==========================================================================
# Request dispatcher
# ==========================================================================

_SEARCH_Q_RE = re.compile(r"(?:^|&)searchterm=[^&]", re.I)
_LIBRARY_PATH_PREFIX = "/aiostreams/library/"


def _drop_search_library(j, path):
    """AIOStreams' built-in Library catalog (usenet downloads, named after the
    release file) is searchable by default and its items come back as 'Series'
    in every search. The fix is a catalogModification disableSearch; if a config
    reset ever brings it back, strip its items out of search responses here."""
    if "?" not in path:
        return False
    q = path.split("?", 1)[1]
    # global searches carry no parentId; a catalog-scoped search (browsing a
    # view and typing) is left alone
    if not _SEARCH_Q_RE.search(q) or re.search(r"(?:^|&)parentid=", q, re.I):
        return False
    if not isinstance(j, dict) or not isinstance(j.get("Items"), list):
        return False
    items = j["Items"]
    keep = [it for it in items
            if not (isinstance(it, dict) and str(it.get("Path") or "").startswith(_LIBRARY_PATH_PREFIX))]
    if len(keep) == len(items):
        return False
    j["Items"] = keep
    if isinstance(j.get("TotalRecordCount"), int):
        j["TotalRecordCount"] = max(0, j["TotalRecordCount"] - (len(items) - len(keep)))
    return True


def _filter(data, ua, path, auth, req_body=None):
    try:
        j = json.loads(data)
    except Exception:
        return data, False

    p0 = path.split("?", 1)[0]
    p0_low = p0.rstrip("/").lower()
    is_playbackinfo = p0_low.endswith("/playbackinfo")

    if isinstance(j, list) and p0_low.endswith("additionalparts"):
        j = {"Items": j, "TotalRecordCount": len(j)}
        changed = True
    else:
        changed = False

    if _drop_search_library(j, path):
        changed = True
    if _fix_series(j, path, auth):
        changed = True
    if _fix_series_batch(j, path, auth):
        changed = True
    if _inject_latest_excludes(j, path, auth):
        changed = True
    if _fix_view_ar(j):
        changed = True
    if isinstance(j, dict):
        for _it in j.get("Items") or []:
            if _fix_view_ar(_it):
                changed = True

    cls = _client_class(ua, auth)
    caps = _caps_from_body(req_body)
    if caps:
        if caps.get("containers"):
            _caps_store(auth, caps, cls=cls)
    elif cls != "browser":
        caps = _caps_get(auth, cls=cls)
    else:
        caps = None

    hint_m = _RE_ITEM_HINT.search(p0)
    item_hint = hint_m.group(1) if hint_m else None
    primed_item = None
    if item_hint and is_playbackinfo:
        primed_item = _prime_item_orig(path, item_hint, auth, ua, api_key=_query_api_key(path))

    if _fix_media_sources(j, ua, auth, item_hint, caps=caps):
        changed = True
    if isinstance(j, dict):
        for _it in j.get("Items") or []:
            if _fix_media_sources(_it, ua, auth, caps=caps):
                changed = True

    if aios_enrich.hydrate_list(j, path, auth):
        changed = True
    if aios_enrich.apply_trailer_fix(j):
        changed = True

    require_h264 = _limited(ua, auth) and caps is None
    max_br = _bitrate_cap(ua, auth)
    if require_h264 or max_br:
        if isinstance(j, dict):
            if _filt_obj(j, require_h264, max_br, cls=cls, caps=caps):
                changed = True
            for it in j.get("Items") or []:
                if _filt_obj(it, require_h264, max_br, cls=cls, caps=caps):
                    changed = True
        elif isinstance(j, list):
            for it in j:
                if _filt_obj(it, require_h264, max_br, cls=cls, caps=caps):
                    changed = True

    if _profile_fix_playbackinfo(j, path, ua, auth, caps, primed_item=primed_item, req_body=req_body):
        changed = True
    if is_playbackinfo and _verify_unpinned_pick(j, path, ua, auth, req_body, caps):
        changed = True
    if is_playbackinfo and not _pinned_source_id(path, req_body) and _client_class(ua, auth) == "tizen":
        _ms_pre = j.get("MediaSources") or []
        if isinstance(_ms_pre, list) and _ms_pre:
            _br_t = _bitrate_cap(ua, auth)
            _orig_t = _orig_lang(j, item_hint)
            _sel_t = _tizen_hybrid_select(
                _ms_pre, "tizen", _orig_t, caps,
                lambda m, sc: _src_rank_info(_inspect_source(m), "tizen", _orig_t, False, caps, subs_cap=sc,
                                             trusted=_trusted_groups(), bitrate_cap=_br_t))
            if _sel_t and _sel_t != _ms_pre:
                j["MediaSources"] = _sel_t
                if isinstance(j.get("MediaSourceCount"), int):
                    j["MediaSourceCount"] = len(_sel_t)
                changed = True
    if _trim_unpinned_playbackinfo(j, path, req_body):
        changed = True
    # Run track-default selection AFTER swap & trim so swapped sources are
    # fixed too and only the surviving source(s) are scanned.
    if is_playbackinfo and _fix_tv_subtitles(j, path, ua, cls=_client_class(ua, auth), caps=caps, auth=auth):
        changed = True

    _msid_note(j, item_hint)
    if isinstance(j, dict) and is_playbackinfo:
        _top = (j.get("MediaSources") or [None])[0]
        if isinstance(_top, dict):
            _fn = ((_top.get("aiostreams") or {}).get("filename") or _top.get("Name") or "")
            sys.stderr.write(
                "pi-filter: pick %s%s orig=%s top=%s %s\n"
                % (item_hint[:8] if item_hint else "-",
                   " pinned" if _pinned_source_id(path, req_body) else "",
                   (_ITEM_ORIG.get(_norm_guid(item_hint)) if item_hint else None) or "-",
                   str(_top.get("Id") or "")[:8],
                   str(_fn).split("\n")[0][:72])
            )

    if not changed:
        return data, False
    out = json.dumps(j, ensure_ascii=False, separators=(",", ":")).encode()
    if len(out) < len(data):
        out += b" " * (len(data) - len(out))
    return out, True


# ---------------------------------------------------------------------------
# Compat helpers used by the embedded selftest / older probes.
# ---------------------------------------------------------------------------


def _source_playable(ms, caps, cls=None):
    """Caps-only playability check (same shape as the old helper)."""
    if not caps or not isinstance(ms, dict):
        return None
    info = _inspect_source(ms)
    if info["is_dv_only"] and cls in DV_DROP:
        return False
    entry, matched = _match_container_entry(info["containers"], caps)
    if not matched:
        return False
    if info["vcodec"]:
        if entry is not None and entry["video"] is not None and info["vcodec"] not in entry["video"]:
            return False
        disabled_v = caps.get("disabled_video") or set()
        if info["vcodec"] in disabled_v or "*" in disabled_v:
            return False
        vrk = _range_key(info.get("video_range_type"))
        if vrk:
            dr = caps.get("disabled_ranges") or {}
            if vrk in ((dr.get(info["vcodec"]) or set()) | (dr.get("*") or set())):
                return False
    elif cls in RESTRICTED_VIDEO:
        return False
    lim_w = _cap_min(caps["maxw"], info["vcodec"])
    if info["width"] and lim_w and info["width"] > lim_w:
        return False
    lim_h = _cap_min(caps["maxh"], info["vcodec"])
    if info["height"] and lim_h and info["height"] > lim_h:
        return False
    if not info["has_audio"]:
        return True
    if not info["acodec"]:
        return cls not in RESTRICTED_VIDEO
    if entry is not None and entry["audio"] is not None and info["acodec"] not in entry["audio"]:
        return False
    lim = _cap_min(caps["maxch"], info["acodec"])
    if lim and info["ach"] == 0:
        return False
    if lim and info["ach"] > lim:
        return False
    if (entry is None or entry["audio"] is None) and cls and cls != "roku" and info["acodec"] not in AUDIO_OK.get(cls, ()):
        return False
    return True


def _eng_tracks(ms):
    info = _inspect_source(ms)
    return info["en_audio"], info.get("en_text_subs", info["en_subs"])


def _dual_audio_only(ms):
    return _inspect_source(ms)["dual_only"]


def _group_bonus(ms):
    info = _inspect_source(ms)
    groups = {str(g).lower() for g in _trusted_groups()}
    return 2 if info["group"] and info["group"] in groups else 0

_NON_PIN_VALUES = frozenset({"", "null", "none", "undefined"})


def _pinned_source_id(path, req_body):
    """True when the request explicitly asks for a MediaSource other than the item itself
    (AIOStreams locate() treats MediaSourceId == itemId as unpinned)."""
    m_iid = _RE_ITEM_HINT.search(path or "")
    iid = _norm_guid(m_iid.group(1)) if m_iid else None

    def _is_real_pin(v):
        vs = str(v or "").strip().lower()
        if vs in _NON_PIN_VALUES:
            return False
        if iid and _norm_guid(vs) == iid:
            return False
        return True

    _, _, q = (path or "").partition("?")
    if q:
        for k, v in urllib.parse.parse_qsl(q, keep_blank_values=True):
            if k.lower() == "mediasourceid" and _is_real_pin(v):
                return True
    if req_body:
        try:
            b = json.loads(req_body)
        except Exception:
            txt = req_body.decode("utf-8", "ignore") if isinstance(req_body, (bytes, bytearray)) else str(req_body)
            for k, v in urllib.parse.parse_qsl(txt, keep_blank_values=True):
                if k.lower() == "mediasourceid" and _is_real_pin(v):
                    return True
            return False
        if isinstance(b, dict):
            for k, v in b.items():
                if str(k).lower() == "mediasourceid" and v is not None and _is_real_pin(v):
                    return True
    return False


_MSID_SEEN = OrderedDict()      # msid_low -> (norm_item_id, filename, release hash, ts)
_MSID_PATH = OrderedDict()       # (norm_item_id, msid_low) -> (safe_path_url, monotonic_ts)
_MSID_PATH_MAX = 20000
_MSID_PATH_TTL = 21600.0
_MSID_PATH_LOCK = threading.Lock()
_MSID_SEEN_MAX = 20000
_MSID_SEEN_TTL = 21600.0
_MSID_SEEN_LOCK = threading.Lock()

_PLAYING = {}                   # norm_item_id -> last stream request (monotonic s)
_PLAYING_TTL = 120.0
_PLAYING_LOCK = threading.Lock()


def _playing_note(item):
    now = time.monotonic()
    key = _norm_gid(item)
    if not key:
        return
    with _PLAYING_LOCK:
        _PLAYING[key] = now
        if len(_PLAYING) > 500:
            expired = [k for k, v in _PLAYING.items() if now - v >= _PLAYING_TTL]
            for k in expired:
                _PLAYING.pop(k, None)
            if len(_PLAYING) > 500:
                for k, _ in sorted(_PLAYING.items(), key=lambda kv: kv[1])[:100]:
                    _PLAYING.pop(k, None)


def _is_playing(item):
    key = _norm_gid(item)
    if not key:
        return False
    with _PLAYING_LOCK:
        t = _PLAYING.get(key)
    return bool(t and time.monotonic() - t < _PLAYING_TTL)


def _msid_note(j, item_hint=None):
    if not isinstance(j, dict):
        return
    rows = []
    now = time.monotonic()

    def _take(it, iid):
        norm_iid = _norm_gid(iid)
        for s in it.get("MediaSources") or []:
            if not isinstance(s, dict):
                continue
            raw_ex = s.get("aiostreams")
            ex = raw_ex if isinstance(raw_ex, dict) else {}
            fn = str(ex.get("filename") or "")
            rel = str(ex.get("release") or "")
            msid = str(s.get("ETag") or ex.get("id") or s.get("Id") or "").strip().lower()
            # Skip item-id alias so one key cannot collide across releases.
            if msid and (fn or rel) and (not norm_iid or msid != norm_iid):
                rows.append(((norm_iid, msid), (norm_iid, fn, rel, now)))
            # Record safe direct Path for EVERY id key this source answers to (ETag, Id, aiostreams.id)
            # so /Videos?mediaSourceId= requests for synthetic or stale-memo ids can still 302 to a
            # working AIOStreams stream URL instead of 404ing.
            raw_p = s.get("Path")
            sp_ok = _safe_stream_path_url(raw_p)
            if sp_ok:
                pkeys = {msid} if msid else set()
                for cand_k in (s.get("Id"), s.get("ETag"), ex.get("id")):
                    ck = str(cand_k or "").strip().lower()
                    if ck and ck != norm_iid:
                        pkeys.add(ck)
                with _MSID_PATH_LOCK:
                    for pk in pkeys:
                        _lru_put(_MSID_PATH, (norm_iid, pk), (sp_ok, now), _MSID_PATH_MAX)

    if isinstance(j.get("MediaSources"), list):
        _take(j, item_hint or j.get("Id"))
    for it in j.get("Items") or []:
        if isinstance(it, dict) and isinstance(it.get("MediaSources"), list):
            _take(it, it.get("Id"))
    if not rows:
        return
    with _MSID_SEEN_LOCK:
        for msid_key, key in rows:
            _lru_put(_MSID_SEEN, msid_key, key, _MSID_SEEN_MAX)


def _msid_match(sources, fn, rel):
    """The msid of the same release in a freshly resolved source list."""
    valid = []
    for s in sources or []:
        if not isinstance(s, dict):
            continue
        raw_ex = s.get("aiostreams")
        ex = raw_ex if isinstance(raw_ex, dict) else {}
        sid = str(s.get("ETag") or ex.get("id") or s.get("Id") or "").strip()
        if sid:
            valid.append((sid, ex))
    if rel:
        for sid, ex in valid:
            if str(ex.get("release") or "") == rel:
                return sid
    if fn:
        for sid, ex in valid:
            if str(ex.get("filename") or "") == fn:
                return sid
    return None


def _safe_stream_path_url(u):
    """Allowlist Path URLs we permit redirecting stream clients to: relative AIOStreams paths or
    known AIOStreams loopback/public hosts only (never arbitrary external hosts)."""
    if not isinstance(u, str) or not u or "\r" in u or "\n" in u:
        return None
    if u.startswith("/") and not u.startswith("//"):
        return u
    try:
        sp = urllib.parse.urlsplit(u)
    except ValueError:
        return None
    if sp.scheme not in ("http", "https") or sp.hostname not in ("aiostreams.mysweetpea.cc", "127.0.0.1", "localhost"):
        return None
    if sp.scheme == "http" and sp.hostname != "127.0.0.1" and sp.hostname != "localhost":
        return None
    # Prefer canonical public HTTPS form for 127.0.0.1/localhost so external clients can also follow
    if sp.hostname in ("127.0.0.1", "localhost"):
        return "https://aiostreams.mysweetpea.cc" + (sp.path or "/") + (("?" + sp.query) if sp.query else "")
    return u


def _stream_path_fallback(path):
    """Last-resort 302 target for a stale/synthetic mediaSourceId: stored Path for that id.
    Only used after _stream_msid_fix found no replacement msid in a fresh item pool."""
    p0, _, q = (path or "").partition("?")
    if not p0.startswith("/") or "\r" in p0 or "\n" in p0:
        return None
    m = re.search(r"(?i)/(?:Videos|Items)/(%s)/(?:stream(?:\.[a-z0-9]+)?|original)" % _REM_GUID, p0)
    if not m:
        return None
    url_iid = _norm_gid(m.group(1))
    old = ""
    for k, v in urllib.parse.parse_qsl(q, keep_blank_values=True):
        if k.lower() == "mediasourceid":
            old = v.strip().lower()
            break
    if not old:
        return None
    now = time.monotonic()
    with _MSID_PATH_LOCK:
        hit = _MSID_PATH.get((url_iid, old))
        if hit and now - hit[1] >= _MSID_PATH_TTL:
            _MSID_PATH.pop((url_iid, old), None)
            hit = None
    if not hit:
        return None
    return _safe_stream_path_url(hit[0])


def _stream_msid_fix(path, ua, auth):
    """Redirect a stream URL whose mediaSourceId a memo re-resolve dropped.

    Fetches the item again (which re-resolves the memo) and matches the
    release the old msid stood for by release hash / filename.  Returns the
    Location (same URL, new mediaSourceId + Tag) or None.
    """
    p0, _, q = (path or "").partition("?")
    if not p0.startswith("/") or p0.startswith("//") or "\r" in p0 or "\n" in p0:
        return None
    m = re.search(
        r"(?i)^(.*/)(?:Videos|Items)/(%s)/(?:stream(?:\.[a-z0-9]+)?|original)(?:/|$)" % _REM_GUID,
        p0,
    )
    if not m:
        return None
    params = urllib.parse.parse_qsl(q, keep_blank_values=True)
    if any(k.lower() == "mspmsid" for k, _ in params):
        return None
    old = ""
    api_key = ""
    for k, v in params:
        kl = k.lower()
        if kl == "mediasourceid" and not old:
            old = v.strip().lower()
        elif kl in ("api_key", "apikey") and not api_key:
            api_key = v
    if not old:
        return None
    url_iid = _norm_gid(m.group(2))
    with _MSID_SEEN_LOCK:
        skey = (url_iid, old)
        key = _MSID_SEEN.get(skey)
        if key and time.monotonic() - key[3] >= _MSID_SEEN_TTL:
            _MSID_SEEN.pop(skey, None)
            key = None
        elif key:
            _MSID_SEEN.move_to_end(skey)
    if not key or not (key[1] or key[2]) or key[0] != url_iid:
        return None
    iid, fn, rel = key[0], key[1], key[2]
    raw = _upstream_item_json(m.group(1) + "Items/", m.group(2), auth, ua, api_key=api_key)
    if not isinstance(raw, dict):
        return None
    _msid_note(raw, iid)
    new = _msid_match(raw.get("MediaSources"), fn, rel)
    if not new or new.lower() == old or "\r" in new or "\n" in new:
        return None
    new_params = []
    for k, v in params:
        kl = k.lower()
        if kl == "mediasourceid" and v.strip().lower() == old:
            new_params.append((k, new))
        elif kl == "tag" and v.strip().lower() == old:
            new_params.append((k, new))
        else:
            new_params.append((k, v))
    new_params.append(("mspmsid", "1"))
    loc = p0 + "?" + urllib.parse.urlencode(new_params, doseq=True)
    if "\r" in loc or "\n" in loc:
        return None
    return loc


def _upstream_item_json(prefix, item_id, auth, ua, api_key=""):
    """Raw item detail straight from AIOStreams (no class filtering applied)."""
    if not prefix.startswith("/") or prefix.startswith("//"):
        return None
    conn = http.client.HTTPConnection(*UPSTREAM, timeout=15)
    try:
        hdrs = {"Accept": "application/json", "User-Agent": ua or ""}
        if auth:
            hdrs["Authorization"] = auth
        qs = {"Fields": "MediaSources,MediaStreams,Path,ProviderIds"}
        if not auth and api_key:
            qs["api_key"] = api_key
        target = prefix + urllib.parse.quote(str(item_id), safe="") + "?" + urllib.parse.urlencode(qs)
        conn.request("GET", target, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read(_MAX_UPSTREAM_BYTES + 1)
        if len(raw) > _MAX_UPSTREAM_BYTES:
            return None
    except Exception:
        return None
    finally:
        conn.close()
    if resp.status != 200:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def _roku_image_path(path):
    """Clamp artwork dimensions for phones/TVs named Roku: the app asks for
    1920x1080 backdrops on a 720p-class box (console warns 'texture larger than
    the UI resolution'); 1280x720 is a quarter of the pixels. Only the size
    args change; the Tag and every other param pass through untouched."""
    p0, sep, q = path.partition("?")
    if not sep or "/images/" not in p0.lower():
        return path
    for name, cap in (("maxwidth", 1280), ("maxheight", 720)):
        def _sub(m, cap=cap):
            try:
                return "%s%s%s" % (m.group(1), m.group(2), min(int(m.group(3)), cap))
            except ValueError:
                return m.group(0)
        q = re.sub(r"(?i)(^|&)(%s=)(\d+)" % name, _sub, q)
    return p0 + sep + q


_MAX_REQ_BODY = 2 * 1024 * 1024
_MAX_CLIENTLOG_BYTES = 4 * 1024 * 1024
_MAX_CLIENTLOG_FILES = 100
_CLIENTLOG_DIR = "/home/ubuntu/moonfin-clientlog"
_PLAYING_PATH_RE = re.compile(
    r"(?i)/(?:Videos|Items)/(%s)/(?:stream(?:\.[a-z0-9]+)?|original|master\.m3u8|main\.m3u8)(?:/|$)" % _REM_GUID
)
_PI_ITEM_RE = re.compile(r"(?i)/Items/(%s)/playbackinfo/?$" % _REM_GUID)
_COLLECTIONS_RE = re.compile(r"(?i)/items/%s/collections/?$" % _REM_GUID)


def _hop_headers(headers):
    hop = set(HOP)
    for val in headers.get_all("Connection") or ():
        for tok in val.split(","):
            tok = tok.strip().lower()
            if tok:
                hop.add(tok)
    return hop


def _read_chunked(rfile, limit):
    out = bytearray()
    while True:
        line = rfile.readline(4096)
        if not line or (len(line) == 4096 and not line.endswith(b"\n")):
            raise ValueError("bad chunk size line")
        size_tok = line.split(b";", 1)[0].strip()
        if size_tok.startswith(b"+"):
            raise ValueError("invalid chunk size sign")
        chunk_len = int(size_tok, 16)
        if chunk_len < 0:
            raise ValueError("negative chunk size")
        if chunk_len == 0:
            for _ in range(64):
                tr = rfile.readline(4096)
                if len(tr) == 4096 and not tr.endswith(b"\n"):
                    raise ValueError("trailer line too long")
                if not tr or tr in (b"\r\n", b"\n"):
                    return bytes(out)
            raise ValueError("too many trailers")
        if len(out) + chunk_len > limit:
            raise OverflowError("body exceeds limit")
        rem = chunk_len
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

    def _proxy(self):
        sent_headers = False
        conn = None
        try:
            p0 = self.path.split("?", 1)[0]
            p0_low = p0.rstrip("/").lower()
            is_clientlog = self.command == "POST" and p0_low.endswith("/clientlog/document")
            limit = _MAX_CLIENTLOG_BYTES if is_clientlog else _MAX_REQ_BODY

            te = (self.headers.get("Transfer-Encoding") or "").lower()
            cl_hdr = self.headers.get("Content-Length")
            if te:
                if cl_hdr is not None:
                    self.close_connection = True
                    self.send_error(400, "Conflicting framing headers")
                    return
                if "chunked" not in te:
                    self.close_connection = True
                    self.send_error(501, "Unsupported Transfer-Encoding")
                    return
                try:
                    body = _read_chunked(self.rfile, limit)
                except OverflowError:
                    self.close_connection = True
                    self.send_error(413, "Payload too large")
                    return
                except ValueError:
                    self.close_connection = True
                    self.send_error(400, "Malformed chunked body")
                    return
                n = len(body)
            else:
                try:
                    n = int(cl_hdr) if cl_hdr is not None else 0
                except ValueError:
                    self.close_connection = True
                    self.send_error(400, "Invalid Content-Length")
                    return
                if n < 0:
                    self.close_connection = True
                    self.send_error(400, "Invalid Content-Length")
                    return
                if n > limit:
                    self.close_connection = True
                    self.send_error(413, "Payload too large")
                    return
                body = self.rfile.read(n) if n else None
                if n and (body is None or len(body) < n):
                    self.close_connection = True
                    return

            req_hop = _hop_headers(self.headers)
            req_hop.add("expect")
            hdrs = {k: v for k, v in self.headers.items() if k.lower() not in req_hop}
            if te and body is not None:
                hdrs["Content-Length"] = str(len(body))
            auth = self.headers.get("Authorization", "")
            if is_clientlog:
                # Moonfin client crash reports / diagnostic logs (Roku posts the
                # tail saved before its last crash on the next launch). Keep the
                # body for review instead of handing it to AIOStreams.
                try:
                    os.makedirs(_CLIENTLOG_DIR, mode=0o700, exist_ok=True)
                    fn = os.path.join(
                        _CLIENTLOG_DIR,
                        "%s-%s-clientlog.txt" % (time.strftime("%Y%m%d-%H%M%S"), os.urandom(4).hex()),
                    )
                    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                    fd = os.open(fn, flags, 0o600)
                    with os.fdopen(fd, "wb") as f:
                        f.write(body or b"")
                    existing = sorted(f for f in os.listdir(_CLIENTLOG_DIR) if f.endswith("-clientlog.txt"))
                    for old_fn in existing[:-_MAX_CLIENTLOG_FILES]:
                        try:
                            os.unlink(os.path.join(_CLIENTLOG_DIR, old_fn))
                        except OSError:
                            pass
                    sys.stderr.write("pi-filter: saved clientlog %s (%d bytes)\n" % (fn, n))
                except Exception as e:
                    sys.stderr.write("pi-filter: clientlog save failed (%s)\n" % e)
                sent_headers = True
                self.send_response(204)
                self.end_headers()
                return
            if self.command == "GET" and _COLLECTIONS_RE.search(p0):
                # Jellyfin answers {Items:[...]} with the collections holding the
                # item. AIOStreams answers nothing, and the app then lists EVERY
                # BoxSet (limit=500, recursive) to work out membership - a slow
                # fallback on every detail page. Answer the Jellyfin shape.
                data = b'{"Items":[],"TotalRecordCount":0}'
                sent_headers = True
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return
            if self.command == "GET" and _has_genre_query(self.path):
                # AIOStreams ignores ?Genres= on /Items; answer via GenreIds=.
                gj = _genre_items_response(self.path, auth)
                if gj is not None:
                    data = json.dumps(gj, ensure_ascii=False,
                                      separators=(",", ":")).encode()
                    sent_headers = True
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(data)
                    return
            req_path = self.path
            if self.command == "GET":
                _vm = _PLAYING_PATH_RE.search(p0)
                if _vm:
                    _playing_note(_vm.group(1))
            if "roku" in self.headers.get("User-Agent", "").lower():
                req_path = _roku_image_path(req_path)
            _pm = _PI_ITEM_RE.search(p0)
            if (self.command == "POST" and body
                    and _pm
                    and not _pinned_source_id(req_path, body)
                    and not _is_playing(_pm.group(1))):
                # AIOStreams reuses a PlaybackInfo memo for up to 4 h (detail
                # GETs re-resolve after streamCacheTtl, 30 min): Play Next
                # could be served a list produced hours earlier while opening
                # the episode detail gave a fresh one.  "Fresh" makes the
                # PlaybackInfo apply the same freshness rule as the detail.
                try:
                    bj = json.loads(body)
                    if isinstance(bj, dict) and not any(
                        str(k).lower() in ("fresh", "refresh") for k in bj
                    ):
                        bj["Fresh"] = True
                        body = json.dumps(bj, ensure_ascii=False).encode()
                        for k in list(hdrs):
                            if k.lower() == "content-length":
                                del hdrs[k]
                        hdrs["Content-Length"] = str(len(body))
                except Exception:
                    pass
            conn = http.client.HTTPConnection(*UPSTREAM, timeout=60)
            conn.request(self.command, req_path, body=body, headers=hdrs)
            resp = conn.getresponse()
            resp_hop = _hop_headers(resp.headers)
            ct = (resp.getheader("Content-Type") or "").lower()
            ce = (resp.getheader("Content-Encoding") or "").lower()
            upstream_cl = resp.getheader("Content-Length")
            stream_passthrough = (
                self.command != "HEAD"
                and resp.status in (200, 206)
                and (resp.status == 206 or ct.startswith(("video/", "audio/", "image/")))
            )
            if stream_passthrough:
                sent_headers = True
                self.send_response_only(resp.status, resp.reason)
                for k, v in resp.getheaders():
                    if k.lower() in resp_hop or k.lower() == "content-length":
                        continue
                    self.send_header(k, v)
                if upstream_cl is not None:
                    self.send_header("Content-Length", upstream_cl)
                else:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                return
            data = b"" if self.command == "HEAD" else resp.read()
            if resp.status == 404 and self.command == "GET" and len(data) <= 65536 and (
                    b"no playable stream" in data.lower() or b"stream" in data.lower()
                    or re.search(r"(?i)/(?:Videos|Items)/[0-9a-f]{32}/(?:stream|original)", p0)):
                # A memo re-resolve dropped the mediaSourceId (or it is a search-derived id):
                # 1) point at the same release's fresh msid, 2) else 302 to its stored direct Path.
                loc = (_stream_msid_fix(self.path, self.headers.get("User-Agent", ""), auth)
                       or _stream_path_fallback(self.path))
                if loc:
                    sys.stderr.write("pi-filter: stream msid re-pointed (%s)\n" % loc.split("&mspmsid=")[0][-64:])
                    sent_headers = True
                    self.send_response(302)
                    self.send_header("Location", loc)
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            if (resp.status == 200 and self.command != "HEAD"
                    and not ce and ("json" in ct or not ct)):
                data, changed = _filter(
                    data,
                    self.headers.get("User-Agent", ""),
                    self.path,
                    auth,
                    body,
                )
                if changed:
                    sys.stderr.write("pi-filter: rewrote %s\n" % p0)
            sent_headers = True
            self.send_response_only(resp.status, resp.reason)
            for k, v in resp.getheaders():
                if k.lower() in resp_hop or k.lower() == "content-length":
                    continue
                self.send_header(k, v)
            no_body = resp.status in (204, 304) or (100 <= resp.status < 200)
            if not no_body:
                if self.command == "HEAD":
                    if upstream_cl is not None:
                        self.send_header("Content-Length", upstream_cl)
                else:
                    self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if not no_body and self.command != "HEAD":
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as e:
            self.close_connection = True
            sys.stderr.write("pi-filter: proxy error (%s)\n" % e)
            if not sent_headers:
                try:
                    self.send_error(502, "pi-filter upstream error")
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
    globals()["_MI_DISABLE"] = True
    # _fix_series only rewrites Series dicts; everything else passes through.
    assert _fix_series({"Type": "Movie", "ChildCount": 3}, "/x", "") is False
    assert _fix_series_batch({"Items": []}, "/x", "") is False
    assert _fix_view_ar({"Type": "Movie", "ImageTags": {"Primary": "x"}}) is False
    assert _fix_view_ar({"Type": "CollectionFolder", "ImageTags": {"Primary": "x"},
                         "PrimaryImageAspectRatio": 1.7777}) is True
    assert _fix_series_batch(
        {"Items": [{"Type": "Series", "ChildCount": 317, "Id": "a"}] * 9},
        "/x", "") is False  # big rows skipped (no lookups)
    assert _fix_series({"Type": "Series", "ChildCount": 0, "Id": "a"}, "/x", "") is False
    # _filter returns original bytes when nothing changes
    raw = b'{"Type":"Movie","Id":"a"}'
    assert _filter(raw, "Mozilla/5.0", "/x", "")[0] == raw
    # source filter keeps h264 only, preserves length
    body = json.dumps({"MediaSources": [
        {"MediaStreams": [{"Type": "Video", "Codec": "hevc"}]},
        {"MediaStreams": [{"Type": "Video", "Codec": "h264"}]},
    ]}).encode()
    out, ch = _filter(body, "Mozilla/5.0", "/x", "")
    assert ch and len(out) == len(body) and b"hevc" not in out
    # Roku is a limited class too (4K HEVC crashes the player)
    assert _limited("Roku/DVP-15.3 (15.3.4.2402-51)")
    assert MOBILE_TV.search("Moonfin/30000149 CFNetwork/3860.700.2 Darwin/25.6.0")
    assert not MOBILE_TV.search("Mozilla/5.0 (compatible; Moonfin/2.7.0)")
    assert not _limited("Mozilla/5.0 (compatible; Moonfin/2.7.0)")
    assert not _limited("Lavf/62.12.100")
    # Moonfin phones (Core iOS/Android) are limited by client name, not UA;
    # Windows/TV Core builds and Tizen keep HEVC-capable sources.
    ios_hdr = 'MediaBrowser Client="Moonfin for iOS", Device="iPhone", DeviceId="x", Version="3.1.1", Token="t"'
    and_hdr = 'MediaBrowser Client="Moonfin for Android", Device="Pixel", DeviceId="x", Version="3.1.1", Token="t"'
    win_hdr = 'MediaBrowser Client="Moonfin for Windows", Device="PC", DeviceId="x", Version="3.1.1", Token="t"'
    core_ua = "Mozilla/5.0 (compatible; Moonfin/3.1.1)"
    assert _limited(core_ua, ios_hdr) and _limited(core_ua, and_hdr)
    assert not _limited(core_ua, win_hdr)
    # The Tizen TV's WebKit UA is a browser UA, so it was already limited.
    assert _limited("Mozilla/5.0 (SMART-TV; LINUX; Tizen 4.0)")
    # native UA keeps sources that carry no Bitrate
    out2, ch2 = _filter(body, "Moonfin/2.7.0", "/x", "")
    assert not ch2 and out2 == body
    # bitrate cap applies to native clients too, and never blanks the list
    big = json.dumps({"MediaSources": [
        {"Bitrate": 31000000, "MediaStreams": [{"Type": "Video", "Codec": "h264"}]},
        {"Bitrate": 6000000, "MediaStreams": [{"Type": "Video", "Codec": "h264"}]},
    ]}).encode()
    out3, ch3 = _filter(big, "Lavf/62.12.100", "/x", "")
    assert ch3 and b"31000000" not in out3 and len(out3) == len(big)
    only_big = json.dumps({"MediaSources": [
        {"Bitrate": 31000000, "MediaStreams": [{"Type": "Video", "Codec": "h264"}]},
    ]}).encode()
    out4, ch4 = _filter(only_big, "Lavf/62.12.100", "/x", "")
    assert not ch4 and out4 == only_big
    # genre tagging (Genres= filter response items)
    g = {"Name": "X"}
    _tag_genre(g, "Action", "g1")
    _tag_genre(g, "Action", "g1")
    assert g["Genres"] == ["Action"] and g["GenreItems"] == [{"Name": "Action", "Id": "g1"}]
    assert _has_genre_query("/jellyfin/u/t/Items?Genres=Action|Horror&userId=x")
    assert not _has_genre_query("/jellyfin/u/t/Items?Genres=&userId=x")
    assert not _has_genre_query("/jellyfin/u/t/Items/Latest?Genres=Action")
    # Tizen PlaybackInfo: PGS default is repointed at the English text track
    tizen = "Mozilla/5.0 (SMART-TV; LINUX; Tizen 4.0) AppleWebKit/537.36"
    pi = {"MediaSources": [{"DefaultSubtitleStreamIndex": 4, "MediaStreams": [
        {"Type": "Subtitle", "Index": 4, "Codec": "pgssub", "Language": "eng", "IsDefault": True},
        {"Type": "Subtitle", "Index": 5, "Codec": "ass", "Language": "eng", "IsForced": True},
        {"Type": "Subtitle", "Index": 6, "Codec": "ass", "Language": "eng", "IsForced": False},
        {"Type": "Subtitle", "Index": 7, "Codec": "subrip", "Language": "eng", "IsForced": False},
        {"Type": "Subtitle", "Index": 8, "Codec": "subrip", "Language": "spa", "IsForced": False},
    ]}]}
    assert _fix_tv_subtitles(pi, "/jellyfin/u/t/Items/x/PlaybackInfo", tizen) is True
    ms = pi["MediaSources"][0]
    assert ms["DefaultSubtitleStreamIndex"] == 7
    assert [bool(s.get("IsDefault")) for s in ms["MediaStreams"]].count(True) == 1
    # other UAs / other endpoints are untouched (fresh fixture — never reuse mutated Tizen object)
    _pi_fresh = {"MediaSources": [{"DefaultAudioStreamIndex": 1, "DefaultSubtitleStreamIndex": -1, "MediaStreams": [
        {"Type": "Audio", "Index": 1, "Codec": "aac", "Language": "jpn", "IsDefault": True},
        {"Type": "Subtitle", "Index": 3, "Codec": "subrip", "Language": "eng", "IsDefault": False},
    ]}]}
    import copy as _copy
    _pi_before = _copy.deepcopy(_pi_fresh)
    assert _fix_tv_subtitles(_pi_fresh, "/jellyfin/u/t/Items/x/PlaybackInfo", "Lavf/62.12.100") is False
    assert _pi_fresh == _pi_before, "Lavf UA must never be subtitle-rewritten"
    assert _fix_tv_subtitles(_pi_fresh, "/jellyfin/u/t/Items/x/PlaybackInfo", "Mozilla/5.0") is False
    assert _fix_tv_subtitles(_pi_fresh, "/jellyfin/u/t/Items", tizen) is False
    # per-platform MediaSources: drop what the class cannot decode, best playable first
    def _src(sid, vcodec, acodec, w=1920, vr="SDR"):
        streams = [{"Type": "Video", "Index": 0, "Codec": vcodec, "Width": w, "VideoRangeType": vr}]
        if acodec is not None:
            streams.append({"Type": "Audio", "Index": 1, "Codec": acodec})
        return {"Id": sid, "DefaultAudioStreamIndex": 1, "MediaStreams": streams}
    tvsrc = {"MediaSourceCount": 6, "MediaSources": [
        _src("dts0", "h264", "dts"), _src("dts1", "h264", "dts"),
        _src("eac3", "h264", "eac3"), _src("web", "h264", None),
        _src("sd", "h264", "eac3", 1280), _src("dv", "h264", "eac3", 1920, "DOVI"),
    ]}
    assert _fix_media_sources(tvsrc, tizen) is True
    assert [s["Id"] for s in tvsrc["MediaSources"]] == ["eac3", "web", "sd"], [s["Id"] for s in tvsrc["MediaSources"]]
    assert tvsrc["MediaSourceCount"] == 3, tvsrc["MediaSourceCount"]
    roku = {"MediaSources": [_src("dts", "h264", "dts"), _src("eac3", "h264", "eac3"), _src("aac", "h264", "aac"), _src("sd", "h264", "aac", 1280)]}
    assert _fix_media_sources(roku, "Roku/DVP-9.10 (059.10E04111A)") is True
    assert [s["Id"] for s in roku["MediaSources"]] == ["aac", "sd"]
    # the client's own DeviceProfile overrides the Roku row (the TV, not the
    # platform, decides whether DD+ 5.1 decodes): no eac3 here, aac capped at 2
    prof_dp = {"DirectPlayProfiles": [
                   {"Type": "Video", "Container": "mkv,webm", "VideoCodec": "h264,hevc", "AudioCodec": "aac,mp3"},
                   {"Type": "Video", "Container": "mp4", "VideoCodec": "h264", "AudioCodec": "aac"}],
               "CodecProfiles": [
                   {"Type": "VideoAudio", "Codec": "aac", "Conditions": [
                       {"Condition": "LessThanEqual", "Property": "AudioChannels", "Value": "2"}]},
                   {"Type": "Video", "Codec": "hevc", "Conditions": [
                       {"Condition": "LessThanEqual", "Property": "Width", "Value": "1920"}]}]}
    pcaps = _caps_from_body(json.dumps({"DeviceProfile": prof_dp}).encode())
    assert pcaps and pcaps["containers"]["mkv"]["audio"] == {"aac", "mp3"}
    silo_dp = dict(prof_dp); silo_dp["DirectPlayProfiles"] = []
    silo_dp["SiloDirectPlayProfiles"] = prof_dp["DirectPlayProfiles"]
    assert _caps_from_body(json.dumps({"DeviceProfile": silo_dp}).encode())["containers"]["mkv"]["audio"] == {"aac", "mp3"}
    # Moonfin's retry profile comes back with lowercased DirectPlay keys
    low_dp = {"directplayprofiles": [], "silodirectplayprofiles": prof_dp["DirectPlayProfiles"],
              "codecprofiles": prof_dp["CodecProfiles"]}
    lc = _caps_from_body(json.dumps({"deviceprofile": low_dp}).encode())
    assert lc and lc["containers"]["mkv"]["audio"] == {"aac", "mp3"} and lc["maxch"]["aac"] == 2
    assert pcaps["maxch"]["aac"] == 2 and pcaps["maxw"]["hevc"] == 1920
    def _cap_src(sid, vc, ac, ch=6, w=1920):
        return {"Id": sid, "Container": "mkv", "DefaultAudioStreamIndex": 1, "MediaStreams": [
            {"Type": "Video", "Index": 0, "Codec": vc, "Width": w},
            {"Type": "Audio", "Index": 1, "Codec": ac, "Channels": ch}]}
    assert _source_playable(_cap_src("e", "h264", "eac3"), pcaps) is False
    assert _source_playable(_cap_src("a", "h264", "aac", 2), pcaps) is True
    assert _source_playable(_cap_src("a6", "h264", "aac", 6), pcaps) is False
    assert _source_playable(_cap_src("h4k", "hevc", "aac", 2, 3840), pcaps) is False
    prof = {"MediaSources": [_cap_src("eac3", "h264", "eac3"), _cap_src("aac", "h264", "aac", 2)]}
    assert _fix_media_sources(prof, "Roku/DVP-16.0 (16.0.4.853-51)", caps=pcaps) is True
    assert [s["Id"] for s in prof["MediaSources"]] == ["aac"]
    # nothing fully playable: prefer the H.264 source over a 4K HEVC one
    # (wrong video = stuck loading spinner; wrong audio = just silent)
    fb = {"MediaSources": [_cap_src("hevc4k", "hevc", "aac", 8, 3840), _cap_src("h264dd", "h264", "eac3")]}
    assert _fix_media_sources(fb, "Roku/DVP-16.0 (16.0.4.853-51)") is True
    assert [s["Id"] for s in fb["MediaSources"]] == ["h264dd"]
    fb2 = {"MediaSources": [_cap_src("hevc4k", "hevc", "aac", 8, 3840), _cap_src("h264dd", "h264", "eac3")]}
    assert _fix_media_sources(fb2, "Roku/DVP-16.0 (16.0.4.853-51)", caps=pcaps) is True
    assert [s["Id"] for s in fb2["MediaSources"]] == ["h264dd"]
    # unknown-audio 1080p must not beat a known-good 720p AAC source on Roku
    # (unknown-audio video-playable candidates stay behind known-good sources so PlaybackInfo probing can try them)
    mix = {"MediaSources": [_cap_src("unk1080", "h264", "", 6, 1920), _cap_src("aac720", "h264", "aac", 2, 1280)]}
    assert _fix_media_sources(mix, "Roku/DVP-16.0 (16.0.4.853-51)", caps=pcaps) is True
    assert mix["MediaSources"][0]["Id"] == "aac720", [s["Id"] for s in mix["MediaSources"]]
    # Search API stream -> MediaSource (uncapped fallback for titles whose
    # playable release sits past the version cap)
    sm = {"type": "usenet", "url": "https://x/y", "filename": "Movie.720p.WEBRip.x264-GRP",
          "size": 1000, "bitrate": 900000, "duration": 60000,
          "parsedFile": {"resolution": "720p", "encode": "AVC", "videoIndex": 0, "duration": 6000.0,
                         "audioTracks": [{"index": 1, "lang": "English", "codec": "aac", "channels": "2.0", "default": True}],
                         "subtitleTracks": [{"index": 2, "lang": "English", "codec": "subrip", "title": "SDH"}]}}
    ms1 = _ms_from_stream(sm)
    assert ms1 and ms1["Container"] == "mkv" and ms1["Protocol"] == "Http"
    assert ms1["DefaultAudioStreamIndex"] == 1 and ms1["RunTimeTicks"] == 60000000000
    assert [(x["Type"], x["Codec"], x.get("Channels")) for x in ms1["MediaStreams"]] == [
        ("Video", "h264", None), ("Audio", "aac", 2), ("Subtitle", "subrip", None)]
    sm2 = {"type": "usenet", "url": "https://x/z", "filename": "Ep.1080p.WEB-DL.AAC2.0.H.264-G",
           "size": 1, "bitrate": 1, "duration": 1,
           "parsedFile": {"resolution": "1080p", "encode": "AVC", "audioTags": ["AAC"],
                          "audioChannels": ["2.0"], "languages": ["English"], "duration": 1.0}}
    ms2 = _ms_from_stream(sm2)
    assert [(x["Type"], x["Codec"], x.get("Channels")) for x in ms2["MediaStreams"]] == [("Video", "h264", None), ("Audio", "aac", 2)]
    assert _search_id({"Type": "Movie", "ProviderIds": {"Imdb": "tt1"}, "Path": "/x"}) == ("movie", "tt1")
    assert _search_id({"Type": "Episode", "ProviderIds": {}, "ParentIndexNumber": 5, "IndexNumber": 14,
                       "Path": "/aiostreams/series/tt2467372/Season 5/x.mkv"}) == ("series", "tt2467372:5:14")
    web = {"MediaSources": [_src("eac3", "h264", "eac3"), _src("aac", "h264", "aac")]}
    assert _fix_media_sources(web, "Mozilla/5.0 (X11; Linux x86_64) Firefox/135.0") is True
    assert [s["Id"] for s in web["MediaSources"]] == ["aac"]
    ph = {"MediaSources": [_src("a", "h264", "dts"), _src("b", "h264", "eac3")]}
    assert _fix_media_sources(ph, "Mozilla/5.0", 'Client="Moonfin for iOS"') is True
    assert [s["Id"] for s in ph["MediaSources"]] == ["b"]
    for _nm in ('Client="Moonfin for iOS"', 'Client="Moonfin for Android"'):
        assert _client_class("Mozilla/5.0", _nm) == "phone", _nm
    for _nm in ('Client="Moonfin for Android TV"', 'Client="Moonfin for tvOS"', 'Client="Moonfin for macOS"'):
        assert _client_class("Mozilla/5.0", _nm) == "native_tv", _nm
    assert _client_class("Mozilla/5.0 (Web0S; Linux/SmartTV)", "") == "webos"
    assert _client_class("Roku/DVP-9.10", "") == "roku"
    assert _client_class("Mozilla/5.0 (X11; Linux) Firefox/135.0", 'Client="Moonfin for Web"') == "browser"
    dsk = {"MediaSources": [_src("a", "h264", "dts"), _src("b", "h264", "eac3")]}
    assert _fix_media_sources(dsk, "Mozilla/5.0 (Windows NT 10.0) compatible; Moonfin/3.1.1") is False
    assert [s["Id"] for s in dsk["MediaSources"]] == ["a", "b"]
    allbad = {"MediaSources": [_src("a", "h264", "dts"), _src("b", "h264", "truehd")]}
    assert _fix_media_sources(allbad, tizen) is False and len(allbad["MediaSources"]) == 2
    # default-audio language ordering: TV plays the container's default track,
    # so a Turkish/French-default dub must not outrank an English-default source.
    def _src_lang(sid, lang, w=1920):
        return {"Id": sid, "DefaultAudioStreamIndex": 1, "MediaStreams": [
            {"Type": "Video", "Index": 0, "Codec": "h264", "Width": w, "VideoRangeType": "SDR"},
            {"Type": "Audio", "Index": 1, "Codec": "eac3", "Language": lang, "IsDefault": True},
        ]}
    assert _lang_tier(_default_audio(_src_lang("tur", "tur")), "en", True) == 0
    assert _lang_tier(_default_audio(_src_lang("eng", "eng")), "en", True) == 3
    assert _lang_tier(_default_audio(_src_lang("fra", "fra")), "en", True) == 0
    assert _lang_tier(_default_audio(_src_lang("jpn", "jpn")), "ja", True) == 3
    assert _lang_tier(_default_audio(_src_lang("eng", "eng")), "ja", True) == 2
    assert _lang_tier(_default_audio(_src_lang("unk", None)), "en", True) == 1
    assert _lang_tier(_default_audio(_src_lang("jpn", "jpn")), None, False) == 2
    assert _lang_tier(_default_audio(_src_lang("fra", "fra")), None, False) == 2
    assert _norm_lang("eng") == "en" and _norm_lang("fra") == "fr" and _norm_lang(None) == ""
    langmix = {"MediaSources": [_src_lang("tur", "tur"), _src_lang("eng", "eng")]}
    assert _fix_media_sources(langmix, tizen) is True
    assert [s["Id"] for s in langmix["MediaSources"]] == ["eng", "tur"]
    jponly = {"MediaSources": [_src_lang("jpn", "jpn"), _src_lang("jpn2", "jpn")]}
    assert _fix_media_sources(jponly, tizen) is False
    desk = {"MediaSources": [_src_lang("tur", "tur", 3840), _src_lang("eng", "eng", 1280)]}
    assert _fix_media_sources(desk, "Moonfin/3.1.1") is True
    assert [s["Id"] for s in desk["MediaSources"]] == ["eng", "tur"]
    # Tizen AVPlay: >30 embedded text tracks glitch on every subtitle cue;
    # those sources are dropped when a <=30-track source exists.
    def _src_subs(sid, nsub):
        q = _src_lang(sid, "eng")
        q["MediaStreams"] += [{"Type": "Subtitle", "Index": 2 + i,
                               "Codec": "subrip", "Language": "eng"} for i in range(nsub)]
        return q
    sub30 = _src_subs("s30", 30)
    sub31 = _src_subs("s31", 31)
    assert _src_rank(sub30, "tizen", "en", True) is not None
    assert _src_rank(sub31, "tizen", "en", True) is None
    assert _src_rank(sub31, "phone", "en", True) is not None
    assert _src_rank(sub31, "tizen", "en", True, subs_cap=False) is not None
    # The cap is waived only when it would drop every dual-audio (class 4)
    # release: Firefly Wedding's dual 1080p releases carry 31-33 text tracks
    # and the in-cap sources are sub-only / Portuguese-DUAL rips.
    def _dual_src(sid, nsub, br=8_000_000):
        q = _src_lang(sid, "jpn")
        q["Bitrate"] = br
        q["MediaStreams"].append({"Type": "Audio", "Index": 2, "Codec": "aac", "Language": "eng"})
        q["MediaStreams"] += [{"Type": "Subtitle", "Index": 3 + i, "Codec": "ass",
                               "Language": "eng", "IsTextSubtitleStream": True}
                              for i in range(nsub)]
        return q
    _so = _orig_lang
    globals()["_orig_lang"] = lambda item, hint=None: "ja"
    try:
        _sub_in = _src_lang("in_sub", "jpn")
        _sub_in["MediaStreams"] += [{"Type": "Subtitle", "Index": 2 + i, "Codec": "subrip",
                                     "Language": "eng", "IsTextSubtitleStream": True} for i in range(15)]
        # Hybrid Tizen 30-sub smart cap (pre-order + post-_filt_obj hybrid select):
        def _hyb(pool):
            _d = {"MediaSources": list(pool)}
            _fix_media_sources(_d, tizen)
            _pre = [x["Id"] for x in _d["MediaSources"]]
            _post = [x["Id"] for x in _tizen_hybrid_select(
                _d["MediaSources"], "tizen", "ja", None,
                lambda m, sc: _src_rank(m, "tizen", "ja", False, None, subs_cap=sc))]
            return _pre, _post
        _pre1, _post1 = _hyb([_sub_in, _dual_src("capped4", 31)])
        assert _pre1[0] == "in_sub" and "capped4" in _pre1, _pre1
        assert _post1 == ["in_sub"], _post1
        _pre2, _post2 = _hyb([_src_subs("in_eng15", 15), _dual_src("capped_en", 31)])
        assert _post2 == ["in_eng15"], _post2
        _pre3, _post3 = _hyb([_src_lang("no_en_in", "jpn"), _dual_src("only_en_over", 31)])
        assert _post3[0] == "only_en_over", _post3
        _pre4, _post4 = _hyb([_dual_src("capped4b", 31), _dual_src("incap4", 15, br=20_000_000)])
        assert _pre4[0] == "incap4" and _post4[0] == "incap4", (_pre4, _post4)
    finally:
        globals()["_orig_lang"] = _so
    # PlaybackInfo with no MediaSourceId returns only the ranked [0]; a
    # pinned MediaSourceId (detail version picker) keeps the full list.
    pi2 = {"MediaSources": [_src_lang("a", "eng"), _src_lang("b", "eng")], "MediaSourceCount": 2}
    raw2 = json.dumps(pi2).encode()
    tz = "Mozilla/5.0 (SMART-TV; LINUX; Tizen 4.0) AppleWebKit/537.36"
    out5, ch5 = _filter(raw2, tz, "/Items/x/PlaybackInfo", "", b"{}")
    assert ch5 and [s["Id"] for s in json.loads(out5)["MediaSources"]] == ["a"], out5
    out6, ch6 = _filter(raw2, tz, "/Items/x/PlaybackInfo", "", b'{"MediaSourceId":"b"}')
    assert not ch6 and out6 == raw2
    out7, ch7 = _filter(raw2, tz, "/Items/x/PlaybackInfo?MediaSourceId=b", "", None)
    assert not ch7 and out7 == raw2
    detail, ch8 = _filter(raw2, tz, "/Items/x", "", None)
    assert not ch8 and detail == raw2
    # the trimmed source's item-id alias is re-stamped with its msid (ETag) so
    # the stream request pins the ranked source instead of re-picking by order
    pi3 = {"MediaSources": [{"Id": "a" * 32, "ETag": "msid1"}, {"Id": "b", "ETag": "msid2"}]}
    out9, ch9 = _filter(json.dumps(pi3).encode(), tz, "/Items/" + "a" * 32 + "/PlaybackInfo", "", b"{}")
    got9 = json.loads(out9)["MediaSources"]
    assert ch9 and len(got9) == 1 and got9[0]["Id"] == "msid1", got9
    # a PlaybackInfo with no cached original language is primed from upstream
    # once (negative cache stops a repeat hit for an item with no tmdb Path)
    _calls = []
    _saved_up = _upstream_item_json
    globals()["_upstream_item_json"] = lambda prefix, iid, auth, ua, api_key="": (
        _calls.append(iid), {"Id": iid, "Path": ""})[1]
    try:
        _ITEM_ORIG.clear(); _ORIG_TRIED.clear()
        _prime_item_orig("/jellyfin/u/t/Items/" + "c" * 32 + "/PlaybackInfo", "c" * 32, "", tz)
        _prime_item_orig("/jellyfin/u/t/Items/" + "c" * 32 + "/PlaybackInfo", "c" * 32, "", tz)
        assert _calls == ["c" * 32], _calls
    finally:
        globals()["_upstream_item_json"] = _saved_up
        _ITEM_ORIG.clear(); _ORIG_TRIED.clear()
    # LatestItemsExcludes injection on /Users/<id> + /Users/Me (latest-loader no-op)
    assert USERS_CFG_RE.search("/jellyfin/u/t/Users/" + "a" * 32)
    assert USERS_CFG_RE.search("/Users/Me")
    assert not USERS_CFG_RE.search("/jellyfin/u/t/UserViews")
    _VIEW_IDS.clear()
    _VIEW_IDS[("/jellyfin/u/t", "")] = (time.time(), 1800.0, ["a2" + "0" * 30])
    ubody = json.dumps({"Id": "x", "Configuration": {"LatestItemsExcludes": [], "AudioLanguages": []}}).encode()
    uout, uch = _filter(ubody, "Mozilla/5.0", "/jellyfin/u/t/Users/" + "a" * 32, "")
    assert uch and b'"LatestItemsExcludes":["a2' in uout, uout[:200]
    # already-set lists and other paths are left alone
    ubody2 = json.dumps({"Id": "x", "Configuration": {"LatestItemsExcludes": ["z"]}}).encode()
    assert _filter(ubody2, "Mozilla/5.0", "/jellyfin/u/t/Users/" + "a" * 32, "")[1] is False
    _VIEW_IDS.clear()
    # AdditionalParts: AIOStreams bare array -> Jellyfin QueryResult (Roku chainLookup crash)
    ap_out, ap_ch = _filter(b"[]", "Mozilla/5.0", "/jellyfin/u/t/Videos/" + "a" * 32 + "/AdditionalParts", "")
    assert ap_ch and json.loads(ap_out) == {"Items": [], "TotalRecordCount": 0}, ap_out
    ap_out2, ap_ch2 = _filter(b'[{"Id":"x"}]', "Mozilla/5.0", "/Videos/" + "a" * 32 + "/AdditionalParts?UserId=1", "")
    assert ap_ch2 and json.loads(ap_out2)["Items"] == [{"Id": "x"}], ap_out2
    # Roku artwork clamp: only oversized dimensions change, other args untouched
    assert _roku_image_path("/Items/x/Images/Backdrop?maxHeight=1080&maxWidth=1920&quality=90&Tag=aB") == \
        "/Items/x/Images/Backdrop?maxHeight=720&maxWidth=1280&quality=90&Tag=aB"
    assert _roku_image_path("/items/x/images/Primary?maxheight=240&maxwidth=427") == \
        "/items/x/images/Primary?maxheight=240&maxwidth=427"
    assert _roku_image_path("/Items/x/Images/Backdrop?tag=z&maxwidth=1920") == \
        "/Items/x/Images/Backdrop?tag=z&maxwidth=1280"
    # Unknown video/audio codecs (AIOStreams sometimes omits them) must never be
    # ranked as playable for a restricted class: a 4K HEVC source with Codec None
    # used to outrank a real 1080p H.264 one (a69d7a20 in a 29-source list).
    def _unk(sid, vc, w, ac=None, ch=6):
        return {"Id": sid, "Container": "mkv", "DefaultAudioStreamIndex": 1, "MediaStreams": [
            {"Type": "Video", "Index": 0, "Codec": vc, "Width": w, "Height": 2160 if w > 2000 else 1080},
            {"Type": "Audio", "Index": 1, "Codec": ac, "Channels": ch}]}
    assert _source_playable(_unk("u", None, 3840, None, 6), pcaps, "roku") is False
    assert _fully_playable(_unk("u", None, 3840, None, 6), "roku", pcaps) is False
    assert _fully_playable(_unk("u", None, 3840, None, 6), "roku", None) is False
    assert _video_playable(_unk("u", None, 3840, "aac", 2), "roku", pcaps) is False
    # Stereo Roku: AAC 5.1 is rejected when its DeviceProfile caps aac at 2
    assert _source_playable(_unk("a51", "h264", 1920, "aac", 6), pcaps, "roku") is False
    assert _source_playable(_unk("a2", "h264", 1920, "aac", 2), pcaps, "roku") is True
    # with a codec-less 4K HEVC entry + a real 1080p H.264 entry, H.264 must win
    amb = {"MediaSources": [_unk("unk4k", None, 3840, None, 6), _unk("h264", "h264", 1920, "eac3", 6)]}
    assert _fix_media_sources(amb, "Roku/DVP-16.0 (16.0.4.853-51)", "", None, caps=pcaps) is True
    assert [s["Id"] for s in amb["MediaSources"]] == ["h264"], [s["Id"] for s in amb["MediaSources"]]
    # swap path works from the class table when no DeviceProfile was sent
    assert _fully_playable(_unk("h", "h264", 1920, "eac3", 6), "tizen", None) is True
    assert _fully_playable(_unk("h", "h264", 1920, "eac3", 6), "roku", None) is False
    assert _fully_playable(_unk("a", "h264", 1280, "aac", 2), "roku", None) is True
    # --- English-compliance ranking for non-English titles + quality/bitrate ---
    def _anime_src(sid, langs, subs=(), w=1920, br=8_000_000, quality="WEB-DL"):
        streams = [{"Type": "Video", "Index": 0, "Codec": "h264", "Width": w, "VideoRangeType": "SDR"}]
        for i, lg in enumerate(langs):
            streams.append({"Type": "Audio", "Index": 1 + i, "Codec": "aac", "Language": lg,
                            "IsDefault": i == 0})
        for j, (lg, codec) in enumerate(subs):
            streams.append({"Type": "Subtitle", "Index": 10 + j, "Codec": codec, "Language": lg,
                            "IsTextSubtitleStream": codec in TEXT_SUB_CODECS})
        return {"Id": sid, "DefaultAudioStreamIndex": 1, "Bitrate": br, "Container": "mkv",
                "aiostreams": {"quality": quality}, "MediaStreams": streams}
    def _ecls(src, orig="ja"):
        return _en_class(src, orig, _default_audio(src))
    assert _eng_tracks(_anime_src("d", ["jpn", "eng"], [("eng", "subrip")], br=0)) == (True, True)
    assert _eng_tracks(_anime_src("p", ["jpn"], [("eng", "hdmv_pgs_subtitle")], br=0)) == (False, False)
    assert _ecls(_anime_src("d", ["jpn", "eng"], [("eng", "subrip")], br=0)) == 4
    assert _ecls(_anime_src("s", ["jpn"], [("eng", "subrip")], br=0)) == 3
    assert _ecls(_anime_src("ds", ["eng"], [("eng", "subrip")], br=0)) == 2
    assert _ecls(_anime_src("dn", ["eng"], [], br=0)) == 1
    assert _ecls(_anime_src("na", ["jpn", "eng"], [], br=0)) == 1
    assert _ecls(_anime_src("n", ["jpn"], [], br=0)) == 0
    assert _ecls(_anime_src("pgs", ["jpn"], [("eng", "hdmv_pgs_subtitle")], br=0)) == 0
    # unprobed "Dual Audio" indexer result (no per-track languages, no subtitle
    # rows): the release's own language marker scores it as the sub+dub release
    # instead of class 0 under a filename-"ESub" only rip
    _udual = _anime_src("ud", [None], [], w=1920, br=8_600_000)
    _udual["aiostreams"]["languages"] = ["Dual Audio"]
    assert _dual_audio_only(_udual) is True
    assert _dual_audio_only(_anime_src("probed", ["jpn", "eng"], [], br=0)) is False
    assert _ecls(_udual) == 0
    _esub = _anime_src("es", ["jpn"], [("eng", "subrip")], w=1920, br=4_300_000)
    # English-first ladder: verified English subs beat an unprobed bare Dual tag;
    # unprobed Dual tags beat mere filename-only hints and unsubbed foreign rips.
    assert (_src_rank(_esub, "tizen", "ja", False)
            > _src_rank(_udual, "tizen", "ja", False))
    _udonly = _anime_src("udonly", [None], [], w=1920, br=8_600_000)
    _udonly["aiostreams"]["languages"] = ["Dual Audio"]
    _udual_esub_only = _anime_src("esonly", [None], [], w=1920, br=4_000_000)
    _udual_esub_only["aiostreams"] = {"languages": ["Unknown"], "filename": "Show.S01E01.1080p.ESub-WEB.mkv"}
    assert (_src_rank(_udonly, "tizen", "ja", False)
            > _src_rank(_udual_esub_only, "tizen", "ja", False))
    _r = lambda s: _src_rank(s, "tizen", "ja", True)
    assert _r(_anime_src("ds", ["eng"], [("eng", "subrip")])) > _r(_anime_src("s", ["jpn"], [("eng", "subrip")]))
    assert _r(_anime_src("d", ["jpn", "eng"], [("eng", "subrip")])) > _r(_anime_src("s", ["jpn"], [("eng", "subrip")]))
    assert _r(_anime_src("dn", ["eng"], [])) > _r(_anime_src("s", ["jpn"], [("eng", "subrip")]))
    assert _r(_anime_src("s", ["jpn"], [("eng", "subrip")])) > _r(_anime_src("n", ["jpn"], []))
    assert (_src_rank(_anime_src("d720", ["jpn", "eng"], [("eng", "subrip")], w=1280), "tizen", "ja", True)
            > _src_rank(_anime_src("s1080", ["jpn"], [("eng", "subrip")], w=1920), "tizen", "ja", True))
    assert (_src_rank(_anime_src("dub540", ["eng"], [("eng", "subrip")], w=960), "tizen", None, True)
            > _src_rank(_anime_src("sub1080", ["jpn"], [("eng", "subrip")], w=1920), "tizen", None, True))
    assert _lang_tier(_default_audio(_anime_src("no", ["jpn"], [])), None, True, False) == 0
    # orig is asked for even when every default is eng/unknown (anime dub list)
    _called2 = []
    _saved_orig2 = _orig_lang
    globals()["_orig_lang"] = lambda item, hint=None: (_called2.append(item.get("Id")), None)[1]
    try:
        _unk2 = {"MediaSources": [_anime_src("u", [None], [("eng", "subrip")], w=1920),
                                  _anime_src("e", ["eng"], [], w=1280)]}
        _fix_media_sources(_unk2, "Mozilla/5.0 (SMART-TV; LINUX; Tizen 4.0)")
        assert _called2, "orig lookup skipped for unknown-default sources"
    finally:
        globals()["_orig_lang"] = _saved_orig2
    # starved HD rip (444 kbps 720p) loses to a healthy 720p; BluRay beats WEBRip
    assert (_src_rank(_anime_src("g", ["eng"], [("eng", "subrip")], w=1280, br=2_500_000), "tizen", None, True)
            > _src_rank(_anime_src("t", ["eng"], [("eng", "subrip")], w=1280, br=444_682), "tizen", None, True))
    assert (_src_rank(_anime_src("blu", ["eng"], [], quality="BluRay"), "tizen", None, True)
            > _src_rank(_anime_src("web", ["eng"], [], quality="WEBRip"), "tizen", None, True))
    # release-group trust comes from the engine DB (patched here)
    assert _group_of("Death.Note.S01E14.x264-hallowed.mkv") == "hallowed"
    assert _group_of("Bluey.2018.S01E08.1080p.BluRay.h264-REACTANT") == "reactant"
    assert _group_of("no.group.here") == ""
    _t_groups, _t_at, _t_ttl = _TRUST["groups"], _TRUST["at"], _TRUST["ttl"]
    _TRUST["groups"], _TRUST["at"], _TRUST["ttl"] = {"kitsune"}, time.time(), 3600
    try:
        gs = _anime_src("grp", ["eng"], [])
        gs["aiostreams"]["releaseGroup"] = "Kitsune"
        assert _group_bonus(gs) == 2
        gs["aiostreams"]["releaseGroup"] = "NoSuchGroup"
        assert _group_bonus(gs) == 0
    finally:
        _TRUST["groups"], _TRUST["at"], _TRUST["ttl"] = _t_groups, _t_at, _t_ttl
    # per-class bandwidth ceiling
    assert _bitrate_cap(tizen) == 12_000_000
    assert _bitrate_cap("Lavf/62.12.100") == 20_000_000
    assert _bitrate_cap("Roku/DVP-16.0 (16.0.4.853-51)") == 12_000_000
    assert _bitrate_cap("Mozilla/5.0 (X11; Linux) Firefox/135.0") == 10_000_000
    # full list through the real sorter: an anime list with a known original
    _saved_orig = _orig_lang
    globals()["_orig_lang"] = lambda item, hint=None: "ja"
    try:
        an = {"MediaSources": [
            _anime_src("n", ["jpn"], [], w=1920),
            _anime_src("dn", ["eng"], [], w=1280),
            _anime_src("s", ["jpn"], [("eng", "subrip")], w=1920),
            _anime_src("d", ["jpn", "eng"], [("eng", "subrip")], w=1920),
        ]}
        assert _fix_media_sources(an, tizen) is True
        assert [s["Id"] for s in an["MediaSources"]] == ["d", "dn", "s", "n"], [s["Id"] for s in an["MediaSources"]]
        dk = {"MediaSources": [_anime_src("n", ["jpn"], [], w=1920), _anime_src("dn", ["eng"], [], w=1280)]}
        assert _fix_media_sources(dk, "Lavf/62.12.100") is True
        assert [s["Id"] for s in dk["MediaSources"]] == ["dn", "n"], [s["Id"] for s in dk["MediaSources"]]
    finally:
        globals()["_orig_lang"] = _saved_orig
    # a memo re-resolve replaces msids: the 404 stream URL is re-pointed at the
    # same release in the fresh list (release hash first, then filename)
    _old = {"Id": "a" * 32, "ETag": "1" * 32,
            "aiostreams": {"filename": "Show.S01E06.DUAL.mkv", "release": "relhash"}}
    _new = {"Id": "b" * 32, "ETag": "2" * 32,
            "aiostreams": {"filename": "Show.S01E06.DUAL.mkv", "release": "relhash"}}
    _other = {"Id": "c" * 32, "ETag": "3" * 32,
              "aiostreams": {"filename": "Other.S01E06.mkv", "release": "zzz"}}
    _msid_note({"Id": "d" * 32, "MediaSources": [_old]})
    _seen = _MSID_SEEN.get(("d" * 32, "1" * 32))
    assert _seen and _seen[:3] == ("d" * 32, "Show.S01E06.DUAL.mkv", "relhash") and len(_seen) == 4
    assert _msid_match([_other, _new], "Show.S01E06.DUAL.mkv", "relhash") == "2" * 32
    assert _msid_match([_other], "Show.S01E06.DUAL.mkv", "relhash") is None
    assert _msid_match([_new], "", "relhash") == "2" * 32      # release hash wins
    # --- regressions from the Gemini audit (Dec 29 2026) ---
    # 1. DV-only stays dropped on Tizen even when a cached DeviceProfile allows h264.
    _dv_caps = {"Id": "dv", "Container": "mkv", "DefaultAudioStreamIndex": 1, "MediaStreams": [
        {"Type": "Video", "Index": 0, "Codec": "h264", "Width": 1920, "VideoRangeType": "DOVI"},
        {"Type": "Audio", "Index": 1, "Codec": "aac", "Channels": 2}]}
    assert _fully_playable(_dv_caps, "tizen", pcaps) is False
    assert _video_playable(_dv_caps, "tizen", pcaps) is False
    # 2. ec-3 / ac-3 / mp4a audio aliases must survive Tizen/webOS/phone/browser gates.
    _ec3 = {"Id": "ec3", "Container": "mkv", "DefaultAudioStreamIndex": 1, "MediaStreams": [
        {"Type": "Video", "Index": 0, "Codec": "h264", "Width": 1920},
        {"Type": "Audio", "Index": 1, "Codec": "ec-3", "Language": "eng", "Channels": 6}]}
    assert _inspect_source(_ec3)["acodec"] == "eac3"
    assert _fully_playable(_ec3, "tizen", None) is True
    _aac_en = {"Id": "ae", "Container": "mkv", "DefaultAudioStreamIndex": 1, "MediaStreams": [
        {"Type": "Video", "Index": 0, "Codec": "h264", "Width": 1920},
        {"Type": "Audio", "Index": 1, "Codec": "aac", "Language": "eng", "Channels": 6}]}
    assert _src_rank(_ec3, "tizen", "en", True) > _src_rank(_aac_en, "tizen", "en", True)
    # 3. Tizen >30-subtitle fallback picks an audio-playable EAC3 source over a silent DTS one.
    def _subs_src(sid, acodec, nsub, w=1920):
        q = {"Id": sid, "Container": "mkv", "DefaultAudioStreamIndex": 1, "MediaStreams": [
            {"Type": "Video", "Index": 0, "Codec": "h264", "Width": w},
            {"Type": "Audio", "Index": 1, "Codec": acodec, "Channels": 6}]}
        q["MediaStreams"] += [{"Type": "Subtitle", "Index": 2 + i, "Codec": "subrip",
                               "Language": "eng", "IsTextSubtitleStream": True} for i in range(nsub)]
        return q
    _silent = _subs_src("silent", "dts", 5)
    _loud = _subs_src("loud", "eac3", 31)
    _fb3 = {"MediaSources": [_silent, _loud]}
    assert _fix_media_sources(_fb3, tizen) is True
    assert _fb3["MediaSources"][0]["Id"] == "loud", [s["Id"] for s in _fb3["MediaSources"]]
    # 4. English-first: a dual rip with English audio sits above a sub-only rip
    #    and below an English-default dub at the same resolution.
    _unsubbed = _anime_src("c1", ["jpn", "eng"], [], w=1920)
    _sub720 = _anime_src("c3", ["jpn"], [("eng", "subrip")], w=1280)
    _dub1080 = _anime_src("c2", ["eng"], [("eng", "subrip")], w=1920)
    assert _src_rank(_unsubbed, "tizen", "ja", True) > _src_rank(_sub720, "tizen", "ja", True)
    assert _src_rank(_unsubbed, "tizen", "ja", True) < _src_rank(_dub1080, "tizen", "ja", True)
    # 5. Native desktop: TrueHD / DTS lossless outrank EAC3 at the same resolution.
    def _dsrc(sid, acodec):
        return {"Id": sid, "Container": "mkv", "DefaultAudioStreamIndex": 1, "MediaStreams": [
            {"Type": "Video", "Index": 0, "Codec": "h264", "Width": 1920},
            {"Type": "Audio", "Index": 1, "Codec": acodec, "Language": "eng", "Channels": 8}]}
    assert _src_rank(_dsrc("thd", "truehd"), None, "en", True) > _src_rank(_dsrc("e3", "eac3"), None, "en", True)
    # 6. Comma-separated containers and multi-codec CodecProfiles.
    _dp_multi = {"DirectPlayProfiles": [
        {"Type": "Video", "Container": "mp4", "VideoCodec": "h264", "AudioCodec": "aac"}],
        "CodecProfiles": [
        {"Type": "Video", "Codec": "h264,hevc", "Conditions": [
            {"Condition": "LessThanEqual", "Property": "Width", "Value": "1920"}]}]}
    _mcaps = _caps_from_body(json.dumps({"DeviceProfile": _dp_multi}).encode())
    _mov_ms = {"Id": "mov", "Container": "mov,mp4,m4a,3gp,3g2,mj2", "DefaultAudioStreamIndex": 1,
               "MediaStreams": [{"Type": "Video", "Index": 0, "Codec": "h264", "Width": 1920},
                                {"Type": "Audio", "Index": 1, "Codec": "aac", "Channels": 2}]}
    assert _fully_playable(_mov_ms, "roku", _mcaps) is True
    assert _mcaps["maxw"].get("hevc") == 1920
    # 7. Search API synthesized sources: no fabricated h264, real IsForced/text flags,
    #    m4v->mp4 container, and metadata carried through.
    _sm3 = {"type": "usenet", "url": "https://x/u", "filename": "Movie.2024.1080p.WEB-DL.H.265-NOGRP.m4v",
            "size": 1000, "bitrate": 5000000, "duration": 6000,
            "parsedFile": {"resolution": "1080p", "audioTags": ["DDP"], "audioChannels": ["5.1"],
                           "languages": ["English"],
                           "subtitleTracks": [{"index": 2, "lang": "English", "codec": "subrip",
                                               "title": "Signs & Songs", "forced": True}]}}
    _ms3 = _ms_from_stream(_sm3)
    _v3 = [x for x in _ms3["MediaStreams"] if x["Type"] == "Video"][0]
    _s3 = [x for x in _ms3["MediaStreams"] if x["Type"] == "Subtitle"][0]
    assert _v3["Codec"] == "" and _ms3["Container"] == "mp4"
    assert _s3["IsForced"] is True and _s3["IsTextSubtitleStream"] is True
    assert _ms3["aiostreams"]["filename"].endswith("NOGRP.m4v")
    assert _fully_playable(_ms3, "roku", None) is False
    assert _eng_tracks(_ms3)[1] is False       # forced signs track is not full English subs
    # 8. BCP-47 region tags and TMDB/Search language codes canonicalize.
    assert _norm_lang("en-US") == "en" and _norm_lang("pt-BR") == "pt"
    assert _norm_lang("zh-Hans") == "zh" and _norm_lang("nb") == "no" and _norm_lang("fil") == "tl"
    # 9. Image subs with IsTextSubtitleStream unset, and English commentary audio, don't count.
    _pgs2 = _anime_src("pgs2", ["jpn"], [("eng", "hdmv_pgs_subtitle")], br=0)
    for _st in _pgs2["MediaStreams"]:
        if _st["Type"] == "Subtitle":
            _st.pop("IsTextSubtitleStream", None)
    assert _eng_tracks(_pgs2) == (False, False)
    _comm = _anime_src("comm", ["jpn"], [], br=0)
    _comm["MediaStreams"].append({"Type": "Audio", "Index": 3, "Codec": "aac", "Language": "eng",
                                   "Title": "Audio Commentary"})
    assert _eng_tracks(_comm) == (False, False)
    # 10. Tizen subtitle fix runs AFTER the PlaybackInfo swap: a swapped source whose
    #     AIOStreams default is PGS must still get the full English text track.
    _swap_item = {"Id": "d" * 32, "Path": "", "MediaSources": [
        {"Id": "dts0", "Container": "mkv", "DefaultAudioStreamIndex": 1, "MediaStreams": [
            {"Type": "Video", "Index": 0, "Codec": "h264", "Width": 1920},
            {"Type": "Audio", "Index": 1, "Codec": "dts", "Channels": 6}]},
        {"Id": "h264e", "Container": "mkv", "DefaultAudioStreamIndex": 1,
         "DefaultSubtitleStreamIndex": 4, "MediaStreams": [
             {"Type": "Video", "Index": 0, "Codec": "h264", "Width": 1920},
             {"Type": "Audio", "Index": 1, "Codec": "eac3", "Channels": 6},
             {"Type": "Subtitle", "Index": 4, "Codec": "pgssub", "Language": "eng", "IsDefault": True},
             {"Type": "Subtitle", "Index": 5, "Codec": "subrip", "Language": "eng"}]}]}
    _pj = {"MediaSources": [_swap_item["MediaSources"][0]], "MediaSourceCount": 1}
    _saved_up3 = _upstream_item_json
    globals()["_upstream_item_json"] = lambda prefix, iid, auth, ua, api_key="": _swap_item
    try:
        _pout, _pch = _filter(json.dumps(_pj).encode(), tizen,
                              "/jellyfin/u/t/Items/" + "d" * 32 + "/PlaybackInfo", "", b"{}")
        _pms = json.loads(_pout)["MediaSources"][0]
        assert _pms["Id"] == "h264e" and _pms["DefaultSubtitleStreamIndex"] == 5, _pms
        assert not any(x.get("IsDefault") for x in _pms["MediaStreams"]
                       if x["Type"] == "Subtitle" and x["Index"] == 4), _pms
    finally:
        globals()["_upstream_item_json"] = _saved_up3
    # 11. Roku single-source PlaybackInfo still reaches the uncapped Search fallback;
    #     _search_pick honors the class bitrate cap.
    _saved_sp3 = _search_pick
    globals()["_search_pick"] = lambda item, caps, cls, max_br=0: {"Id": "found", "Path": "https://f"}
    try:
        _rpi = {"MediaSources": [_src("hevc0", "hevc", "aac", 3840)]}
        _rokupath = "/Items/" + "e" * 32 + "/PlaybackInfo"
        assert _profile_fix_playbackinfo(_rpi, _rokupath, "Roku/DVP-16.0 (16.0.4.853-51)", "", None,
                                         primed_item={"Id": "e" * 32, "Path": "",
                                                      "MediaSources": [_src("hevc0", "hevc", "aac", 3840)]}) is True
        assert _rpi["MediaSources"][0]["Id"] == "found"
    finally:
        globals()["_search_pick"] = _saved_sp3
    _saved_ss3, _saved_ol3 = _search_streams, _orig_lang
    globals()["_orig_lang"] = lambda item, hint=None: None
    globals()["_search_streams"] = lambda kind, sid: [
        {"type": "usenet", "url": "https://a/hi", "filename": "X.1080p.WEB-DL.AAC2.0.H.264-G.mkv",
         "size": 10, "bitrate": 15_000_000, "duration": 1000,
         "parsedFile": {"resolution": "1080p", "encode": "AVC", "audioTags": ["AAC"],
                        "audioChannels": ["2.0"], "languages": ["English"], "duration": 1000.0}},
        {"type": "usenet", "url": "https://a/lo", "filename": "X.1080p.WEB-DL.AAC2.0.H.264-G2.mkv",
         "size": 10, "bitrate": 4_000_000, "duration": 1000,
         "parsedFile": {"resolution": "1080p", "encode": "AVC", "audioTags": ["AAC"],
                        "audioChannels": ["2.0"], "languages": ["English"], "duration": 1000.0}}]
    try:
        _pick_br = _search_pick({"Type": "Movie", "ProviderIds": {"Imdb": "tt9"}, "Path": "",
                                  "Id": "9" * 32}, None, "browser", max_br=10_000_000)
        assert _pick_br and _pick_br["Path"] == "https://a/lo", _pick_br
    finally:
        globals()["_search_streams"], globals()["_orig_lang"] = _saved_ss3, _saved_ol3
    # 2026-12-29 edge fixture pack: TMDB-only episode ids, release-group junk
    # suffixes, Dual-Audio hint guards, 4K H.264 limited-client cap, PGS tracks
    # excluded from the Tizen text cap, IsDefault audio fallback, signs-only
    # subtitle default, and stream-index collisions.
    assert _search_id({"Type": "Episode", "ProviderIds": {}, "ParentIndexNumber": 1, "IndexNumber": 1,
                       "Path": "/aiostreams/series/tmdb:61617/Season 1/x.mkv"}) == ("series", "tmdb:61617:1:1")
    assert _group_of("Asobi.Asobase.Workshop.Of.Fun.S01E01.1080p.WEB.x264.1-ANiURL-Obfuscated.mkv") == "aniurl"
    assert _group_of("Death Note - S01E01 - ENG UNCUT 540p WEB H.264 -NanDesuKa (FUNi)") == "nandesuka"
    _d1 = {"Id": "x", "aiostreams": {"languages": ["Dual Audio", "Portuguese"], "filename": "x.mkv"},
           "MediaStreams": [{"Type": "Video", "Index": 0, "Codec": "h264", "Width": 1920},
                            {"Type": "Audio", "Index": 1, "Codec": "aac", "Channels": 2}]}
    assert _dual_audio_only(_d1) is False
    _d2 = {"Id": "y", "aiostreams": {"languages": ["DUAL"], "filename": "Movie.GERMAN.DUAL.1080p.mkv"},
           "MediaStreams": [{"Type": "Video", "Index": 0, "Codec": "h264", "Width": 1920},
                            {"Type": "Audio", "Index": 1, "Codec": "aac", "Channels": 2}]}
    assert _dual_audio_only(_d2) is False
    _4k = {"Id": "p", "Container": "mp4", "DefaultAudioStreamIndex": 1, "MediaStreams": [
        {"Type": "Video", "Index": 0, "Codec": "h264", "Width": 3840, "Height": 2160, "VideoRangeType": "SDR"},
        {"Type": "Audio", "Index": 1, "Codec": "aac", "Channels": 2, "Language": "eng"}]}
    for _c in ("tizen", "roku", "phone", "browser"):
        assert _video_playable(_4k, _c, None) is False, _c
    _pgs = {"Id": "pgs", "DefaultAudioStreamIndex": 1, "MediaStreams": [
        {"Type": "Video", "Index": 0, "Codec": "h264", "Width": 1920},
        {"Type": "Audio", "Index": 1, "Codec": "eac3", "Channels": 2, "Language": "eng"}] +
        [{"Type": "Subtitle", "Index": i + 2, "Codec": "pgssub", "Language": "eng"} for i in range(31)]}
    assert _src_rank(_pgs, "tizen", "en", True) is not None
    _da = {"Id": "da", "MediaStreams": [
        {"Type": "Video", "Index": 0, "Codec": "h264", "Width": 1920},
        {"Type": "Audio", "Index": 1, "Codec": "aac", "Language": "jpn"},
        {"Type": "Audio", "Index": 2, "Codec": "aac", "Language": "eng", "IsDefault": True}]}
    assert (_default_audio(_da) or {}).get("Language") == "eng"
    _sg = {"MediaSources": [{"Id": "s", "DefaultSubtitleStreamIndex": -1, "MediaStreams": [
        {"Type": "Video", "Index": 0, "Codec": "h264"}, {"Type": "Audio", "Index": 1, "Codec": "eac3"},
        {"Type": "Subtitle", "Index": 2, "Codec": "ass", "Language": "eng", "Title": "Signs & Songs"}]}]}
    assert _fix_tv_subtitles(_sg, "/Items/" + "a" * 32 + "/PlaybackInfo", tizen) is False
    assert _sg["MediaSources"][0]["DefaultSubtitleStreamIndex"] == -1
    _col = {"type": "usenet", "url": "https://x/col", "filename": "M.1080p.WEB-DL.AAC2.0.H.264-G.mkv",
            "parsedFile": {"resolution": "1080p", "encode": "AVC", "audioTracks": [
                {"index": 0, "lang": "English", "codec": "aac", "channels": "2.0", "default": True}]}}
    _cm = _ms_from_stream(_col)
    assert _cm and len({x["Index"] for x in _cm["MediaStreams"]}) == 2
    # search must not return AIOStreams library releases (Path /aiostreams/library/)
    _srch = {"Items": [{"Id": "a", "Path": "/aiostreams/library/x/The.Office.S03E13"},
                       {"Id": "b", "Path": "/aiostreams/library/x/Other"},
                       {"Id": "c", "Path": "/media/The Office"}],
             "TotalRecordCount": 3}
    assert _drop_search_library(_srch, "/Items?searchTerm=The%20Office") is True
    assert [x["Id"] for x in _srch["Items"]] == ["c"] and _srch["TotalRecordCount"] == 1
    _browse = {"Items": [{"Id": "a", "Path": "/aiostreams/library/x/The.Office.S03E13"}],
               "TotalRecordCount": 1}
    assert _drop_search_library(_browse, "/Items?parentId=a2f5007d714018b77f71ae5a7916c44f") is False
    assert _drop_search_library(_browse, "/Items?searchTerm=office&parentId=a2f5007d714018b77f71ae5a7916c44f") is False
    assert len(_browse["Items"]) == 1
    print("selftest ok")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _selftest()
        sys.exit(0)
    # socketserver's default listen backlog is 5: with nginx opening a fresh
    # connection per request (no upstream keepalive), a burst overflowed it and
    # dropped SYNs. Queue instead (same fix as tmdb-search 2026-12-30).
    ThreadingHTTPServer.daemon_threads = True
    ThreadingHTTPServer.request_queue_size = 256
    srv = ThreadingHTTPServer(("127.0.0.1", 3001), Handler)
    sys.stderr.write("pi-filter: listening on 127.0.0.1:3001\n")
    srv.serve_forever()
