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
6. Tizen subtitle default: AIOStreams' DefaultSubtitleStreamIndex is often an
   image PGS track or a forced track, which the TV app can't draw (sidecar
   404s and AVPlay ignores PGS). Point it at a full English TEXT track.

JSON is space-padded back to its original byte length when it shrinks so
Content-Length stays valid; any parse/upstream issue passes through
byte-for-byte.
"""
import base64
import hashlib
import http.client
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import aios_enrich

UPSTREAM = ("127.0.0.1", 3000)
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
MOONFIN_PHONE = re.compile(r'Client="Moonfin for (?:iOS|Android)"', re.I)
BITRATE_CAP = 12_000_000
# Per-class streaming ceiling: measured cold usenet read is ~1.5-2.3 MB/s.  A
# native desktop player buffers ahead and can take up to 20 Mbps; phones and
# browsers have less headroom; TVs (Tizen/webOS/Roku) stay at the 12 Mbps cap.
CLASS_BITRATE_CAP = {None: 20_000_000, "tizen": 12_000_000, "webos": 12_000_000,
                     "browser": 10_000_000, "phone": 10_000_000, "roku": 12_000_000}
UID_RE = re.compile(r"/Users/([0-9a-fA-F]{32})/Items/")
# GET /Users/<uid> and /Users/Me carry the user Configuration Smart-TV reads
# (getUserConfiguration -> readCurrentUser). See _inject_latest_excludes.
USERS_CFG_RE = re.compile(r"/Users/(?:[0-9a-fA-F]{32}|Me)$")
_VIEW_IDS = {"at": 0.0, "ids": []}
_VIEW_IDS_LOCK = threading.Lock()


def _all_view_ids(path, auth):
    """Ids of every /UserViews entry, cached 30 min (mount-lane prefix from path)."""
    now = time.time()
    with _VIEW_IDS_LOCK:
        if _VIEW_IDS["ids"] and now - _VIEW_IDS["at"] < 1800:
            return _VIEW_IDS["ids"]
    prefix = path.split("?")[0].split("/Users/")[0]
    conn = http.client.HTTPConnection(*UPSTREAM, timeout=30)
    try:
        conn.request("GET", prefix + "/UserViews",
                     headers={"Authorization": auth, "Host": "127.0.0.1"})
        resp = conn.getresponse()
        raw = resp.read()
    finally:
        conn.close()
    if resp.status != 200:
        return _VIEW_IDS["ids"]
    d = json.loads(raw)
    items = d if isinstance(d, list) else (d.get("Items") or [])
    ids = [i.get("Id") for i in items if isinstance(i, dict) and i.get("Id")]
    if ids:
        with _VIEW_IDS_LOCK:
            _VIEW_IDS.update(at=now, ids=ids)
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
    cfg["LatestItemsExcludes"] = ids
    return True
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
       "te", "trailers", "transfer-encoding", "upgrade", "accept-encoding"}

_SEASONS = {}          # series id -> (count, ts)
_SEASONS_TTL = 21600
_SEASONS_LOCK = threading.Lock()


def _is_h264(src):
    for st in src.get("MediaStreams") or []:
        if isinstance(st, dict) and st.get("Type") == "Video":
            return st.get("Codec") in ("h264", "avc1")
    return False


def _filt_obj(obj, require_h264=False, max_bitrate=None):
    if not isinstance(obj, dict):
        return False
    ms = obj.get("MediaSources")
    if not isinstance(ms, list) or not ms:
        return False
    keep = ms
    if require_h264:
        keep = [s for s in keep if _is_h264(s)]
    if max_bitrate:
        def _br(s):
            try:
                return int(s.get("Bitrate") or 0)
            except (TypeError, ValueError):
                return 0
        capped = [s for s in keep if _br(s) <= max_bitrate]
        keep = capped or keep          # never blank the list over a bitrate cap
    if keep and len(keep) < len(ms):
        obj["MediaSources"] = keep
        if isinstance(obj.get("MediaSourceCount"), int):
            obj["MediaSourceCount"] = len(keep)
        return True
    return False


def _season_count(series_id, uid, auth):
    now = time.time()
    key = (series_id, uid)   # per-user: season visibility can differ per member
    with _SEASONS_LOCK:
        hit = _SEASONS.get(key)
        if hit and now - hit[1] < _SEASONS_TTL:
            return hit[0]
    path = "/jellyfin/Shows/%s/Seasons" % series_id
    if uid:
        path += "?UserId=" + uid
    try:
        conn = http.client.HTTPConnection(*UPSTREAM, timeout=6)
        hdrs = {"Accept": "application/json"}
        if auth:
            hdrs["Authorization"] = auth
        conn.request("GET", path, headers=hdrs)
        resp = conn.getresponse()
        body = json.loads(resp.read())
        conn.close()
        n = int(body.get("TotalRecordCount") or len(body.get("Items") or []))
    except Exception as e:
        sys.stderr.write("pi-filter: seasons lookup failed %s (%s)\n" % (series_id, e))
        return None
    if n:
        with _SEASONS_LOCK:
            if len(_SEASONS) > 4000:
                _SEASONS.clear()
            _SEASONS[key] = (n, now)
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
    n = _season_count(sid, m.group(1) if m else None, auth)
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
    if not (j.get("ImageTags") or {}).get("Primary"):
        return False
    if j.get("PrimaryImageAspectRatio") == VIEW_AR:
        return False
    j["PrimaryImageAspectRatio"] = VIEW_AR
    return True


def _limited(ua, auth=""):
    """Players that must not be handed a source they cannot decode.

    Roku (DVP) chokes on 4K HEVC 10-bit MKV; browsers cannot decode HEVC at all.
    Moonfin's phone apps get the same lane: their x265 sources are the ones
    that keep restarting mid-playback on the fleet's stream log.
    """
    if ROKU.search(ua or ""):
        return True
    if MOONFIN_PHONE.search(auth or ""):
        return True
    return bool(BROWSER.search(ua or "")) and not NATIVE.search(ua or "")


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

_GENRE_MAPS = {}        # (auth, includeItemTypes) -> (ts, {name.low: genre id})
_GENRE_MAP_TTL = 21600
_GENRE_MAP_LOCK = threading.Lock()
_GENRE_SAMPLES = {}     # (auth, names, inc, sort, fields, per) -> (ts, response)
_GENRE_SAMPLE_TTL = 600
_GENRE_SAMPLE_LOCK = threading.Lock()
# Single-genre answers (the TV's Genres page asks one query per genre, and
# AIOStreams' SortBy=Random takes ~1-2s each under load). Cached per user and
# exact query so the page opens instantly once warmed; the home genre-row
# sample request prewarms the page's shape in the background.
_SINGLE_CACHE = {}      # (auth, path, canon query) -> (ts, response)
_SINGLE_TTL = 21600
_SINGLE_LOCK = threading.Lock()
_PREWARMED = {}         # (auth, names) -> ts
_PREWARM_LOCK = threading.Lock()


def _single_key(auth, path, qq):
    canon = tuple(sorted((k.lower(), tuple(v)) for k, v in qq.items()))
    return (auth, path, canon)


def _prewarm_tv_genres(page_path, auth, uid, names):
    """Warm the Genres page's per-genre queries (Limit 5, Random) in the
    background. Runs once per user per name-list; failures are ignored."""
    if not uid or not page_path or len(names) < 4 or len(names) > 40:
        return
    ck = (auth, tuple(n.lower() for n in names))
    now = time.time()
    with _PREWARM_LOCK:
        hit = _PREWARMED.get(ck)
        if hit and now - hit[0] < _SINGLE_TTL:
            return
        if len(_PREWARMED) > 50:
            _PREWARMED.clear()
        _PREWARMED[ck] = (now,)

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
            _genre_items_response(page_path + "?" + urllib.parse.urlencode(params), auth)
        except Exception:
            pass

    def run():
        with ThreadPoolExecutor(max_workers=4) as ex:
            list(ex.map(one, names))
    threading.Thread(target=run, daemon=True).start()


def _qget(q, key):
    for k, v in q.items():
        if k.lower() == key:
            return v[0] if v else ""
    return ""


def _genre_map(path, auth, q):
    inc = _qget(q, "includeitemtypes")
    ck = (auth, inc)
    now = time.time()
    with _GENRE_MAP_LOCK:
        hit = _GENRE_MAPS.get(ck)
        if hit and now - hit[0] < _GENRE_MAP_TTL:
            return hit[1]
    extra = {"UserId": _qget(q, "userid"), "IncludeItemTypes": inc,
             "Recursive": "true"}
    data = aios_enrich.upstream_json(
        aios_enrich.mount_prefix(path) + "Genres?" + urllib.parse.urlencode(extra),
        auth, timeout=20)
    out = {}
    for it in (data or {}).get("Items") or []:
        nm = it.get("Name")
        gid = it.get("Id")
        if isinstance(nm, str) and nm and gid and nm.lower() not in out:
            out[nm.lower()] = str(gid)
    if out:
        with _GENRE_MAP_LOCK:
            if len(_GENRE_MAPS) > 50:
                _GENRE_MAPS.clear()
            _GENRE_MAPS[ck] = (now, out)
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
    if not u.path.lower().endswith("/items"):
        return False
    q = urllib.parse.parse_qs(u.query)
    return bool(q.get("Genres"))


def _genre_items_response(path, auth):
    """Answer a /Items?Genres=... request through GenreIds= (None -> fall back)."""
    if not auth:
        return None
    u = urllib.parse.urlparse(path)
    q = urllib.parse.parse_qs(u.query, keep_blank_values=True)
    names = []
    for raw in q.get("Genres", []):
        for nm in raw.replace(",", "|").split("|"):
            nm = nm.strip()
            if nm and nm.lower() not in [x.lower() for x in names]:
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
        qq = {k: list(v) for k, v in q.items() if k.lower() != "genres"}
        qq["GenreIds"] = [gid]
        ck1 = _single_key(auth, u.path, qq)
        now1 = time.time()
        with _SINGLE_LOCK:
            hit = _SINGLE_CACHE.get(ck1)
            if hit and now1 - hit[0] < _SINGLE_TTL:
                return hit[1]
        data = aios_enrich.upstream_json(
            u.path + "?" + urllib.parse.urlencode(qq, doseq=True), auth, timeout=30)
        if not isinstance(data, dict) or not isinstance(data.get("Items"), list):
            return None
        for it in data["Items"]:
            _tag_genre(it, names[0], gid)
        with _SINGLE_LOCK:
            if len(_SINGLE_CACHE) > 400:
                _SINGLE_CACHE.clear()
            _SINGLE_CACHE[ck1] = (now1, data)
        return data
    # The TV's genre-row sample request: many names, one Limit for the pool.
    # Fetch a handful of titles per genre in parallel and merge them, tagging
    # each with the genre it came from so pickRepresentative can match it.
    try:
        lim = int(_qget(q, "limit") or "8")
    except Exception:
        lim = 8
    per = 8 if lim >= 8 else max(1, lim)
    ck = (auth, tuple(n.lower() for n in names),
          _qget(q, "includeitemtypes"), _qget(q, "sortby"),
          _qget(q, "fields"), per)
    now = time.time()
    with _GENRE_SAMPLE_LOCK:
        hit = _GENRE_SAMPLES.get(ck)
        if hit and now - hit[0] < _GENRE_SAMPLE_TTL:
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
        data = aios_enrich.upstream_json(
            u.path + "?" + urllib.parse.urlencode(qq, doseq=True), auth, timeout=30)
        return name, gid, (data or {}).get("Items") or []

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
        if len(_GENRE_SAMPLES) > 100:
            _GENRE_SAMPLES.clear()
        _GENRE_SAMPLES[ck] = (now, res)
    # The TV's home genre row just told us the user's genre list; warm the
    # Genres page's own per-genre queries so opening that tab is instant.
    if len(names) >= 4:
        threading.Thread(
            target=_prewarm_tv_genres,
            args=(u.path, auth, _qget(q, "userid"), names),
            daemon=True,
        ).start()
    return res


def _fix_tv_subtitles(j, path, ua):
    """Tizen: pick a full English TEXT subtitle as the default track.

    AIOStreams marks the PGS track (or a forced track) default; Moonfin's
    Tizen player maps tracks by position after dropping image codecs, so a PGS
    default cannot resolve (it asks for a .sup sidecar that 404s) and a forced
    default only shows signs/foreign lines. Prefer subrip/srt, then vtt, then
    ass; never a forced track while a full one exists.
    """
    if not isinstance(j, dict) or not TIZEN_UA.search(ua or ""):
        return False
    if not urllib.parse.urlparse(path).path.lower().endswith("/playbackinfo"):
        return False
    changed = False
    for ms in j.get("MediaSources") or []:
        if not isinstance(ms, dict):
            continue
        streams = ms.get("MediaStreams")
        if not isinstance(streams, list):
            continue
        subs = [s for s in streams
                if isinstance(s, dict) and s.get("Type") == "Subtitle"]
        if not subs:
            continue
        cands = []
        for s in subs:
            codec = str(s.get("Codec") or "").strip().lower()
            if codec not in TEXT_SUB_CODECS:
                continue
            lang = str(s.get("Language") or "").strip().lower()
            if lang not in ("eng", "en", "english"):
                continue
            cands.append((bool(s.get("IsForced")), TEXT_SUB_RANK.get(codec, 3), s))
        if not cands:
            continue
        cands.sort(key=lambda x: (x[0], x[1]))
        best = cands[0][2]
        if ms.get("DefaultSubtitleStreamIndex") != best.get("Index") or not best.get("IsDefault"):
            ms["DefaultSubtitleStreamIndex"] = best.get("Index")
            for s in subs:
                want = s is best
                if bool(s.get("IsDefault")) != want:
                    s["IsDefault"] = want
            changed = True
    return changed


# ---- per-platform direct-play capability table (resolved per request) --------
# AIOStreams ranks MediaSources by quality, so an h264 BluRay REMUX with DTS
# audio sits at [0]; Moonfin's detail screen starts on item.MediaSources[0], the
# player's getPlayMethod() answers Transcode for a codec it cannot decode,
# AIOStreams has no TranscodingUrl and buildPlaybackUrl throws "No playback URL
# available" -> Playback Error with nothing loaded until the member picks a
# version by hand.  Fix: resolve the client class from the request (UA /
# Authorization client name), drop the sources that class cannot direct-play and
# stably sort the rest so the best playable one is [0].  Never empties the list.
# Adding a platform = one row in AUDIO_OK.  Native desktop apps (mpv/media_kit)
# decode everything and are NOT in the table -> they keep the full list.
#   tizen   Samsung Tizen AVPlay: no DTS family, no TrueHD/Atmos, no FLAC-in-video,
#           no Dolby Vision decoder on any Samsung set
#   webos   LG webOS (same audio gaps; HEVC/HDR/DV fine)
#   roku    Moonfin for Roku (Roku Express 3900X measured, TV audio mode Stereo):
#           CanDecodeAudio says ONLY aac(2ch)/mp3/flac/opus/vorbis/alac/pcm.
#           NO ac3, NO eac3, NO dts, NO truehd - the player has no Dolby decoder,
#           so DD/DD+ is silent. The Roku's own DeviceProfile (PlaybackInfo body)
#           overrides this row per device; a Roku on a 5.1 TV still gets DD+.
#   phone   Moonfin iOS/Android: AAC/AC3/EAC3/MP3/Opus/Vorbis, no DTS/TrueHD, no FLAC-in-video
#   browser Moonfin web <video>: AAC/MP3/Opus/Vorbis/FLAC (no AC3/EAC3/DTS)
AUDIO_OK = {
    "tizen":   {"aac", "mp3", "ac3", "eac3", "opus", "vorbis", "pcm", "pcm_s16le", "wav"},
    "webos":   {"aac", "mp3", "ac3", "eac3", "opus", "vorbis", "pcm", "pcm_s16le", "wav"},
    "roku":    {"aac", "mp3", "mp2", "pcm", "pcm_s16le", "lpcm", "wav", "flac", "opus", "vorbis",
                "alac", "aiff"},
    "phone":   {"aac", "mp3", "ac3", "eac3", "opus", "vorbis"},
    "browser": {"aac", "mp3", "opus", "vorbis", "flac", "wav"},
}
DV_DROP = {"tizen"}                       # no Dolby Vision decoder on Samsung sets
VIDEO_OK = {"h264", "avc", "hevc", "h265", "hev1", "hvc1", "vp9", "mpeg2video", "av1"}
WEBOS = re.compile(r"Web0S|webOS", re.I)
# Moonfin Core's own client names (Authorization Client="..."): the apps whose
# player is the native AVPlayer / Media3 stack -> same audio set as the phones.
# (Windows/Linux Core use media_kit/mpv and decode everything -> full list.)
CORE_NATIVE_MOBILE = re.compile(r'Client="Moonfin for (?:iOS|Android(?: TV)?|tvOS|macOS)"', re.I)

# --- default-audio language ordering ---------------------------------------
# The TV profile pins defaultAudioLanguage=originallanguage (fallback English)
# and Samsung AVPlay plays the file's DEFAULT audio track (it ignores
# AudioStreamIndex at play start). AIOStreams' engine sort scores a stream on
# ANY language parsed from the release, so a TURG "DUAL" (Turkish default,
# English second) or FW "MULTi" (French default) release lands at [0] and the
# TV plays the dub. Resolve the title's original language from TMDB (the item
# Path carries tmdb:<id>) and rank default tracks: original > English >
# unknown > foreign dub. Unknown/foreign defaults are only demoted when a
# better-language source exists; the list is never narrowed by language.
_LANG_CANON = {}
for _canon, _codes in {
    "en": ("eng", "en", "english"), "ja": ("jpn", "ja", "japanese"),
    "fr": ("fra", "fre", "fr", "french"), "de": ("deu", "ger", "de", "german"),
    "tr": ("tur", "tr", "turkish"), "es": ("spa", "es", "spanish"),
    "it": ("ita", "it", "italian"), "pt": ("por", "pt", "portuguese"),
    "ru": ("rus", "ru", "russian"), "ko": ("kor", "ko", "korean"),
    "zh": ("zho", "chi", "zh", "chinese"), "hi": ("hin", "hi", "hindi"),
    "ar": ("ara", "ar", "arabic"), "nl": ("nld", "dut", "nl", "dutch"),
    "pl": ("pol", "pl", "polish"), "sv": ("swe", "sv", "swedish"),
    "no": ("nor", "no", "norwegian"), "da": ("dan", "da", "danish"),
    "fi": ("fin", "fi", "finnish"), "he": ("heb", "he", "hebrew"),
    "th": ("tha", "th", "thai"), "vi": ("vie", "vi", "vietnamese"),
    "id": ("ind", "id", "indonesian"), "ms": ("msa", "may", "ms", "malay"),
    "tl": ("tgl", "tl", "tagalog"), "uk": ("ukr", "uk", "ukrainian"),
    "cs": ("ces", "cze", "cs", "czech"), "hu": ("hun", "hu", "hungarian"),
    "ro": ("ron", "rum", "ro", "romanian"), "el": ("ell", "gre", "el", "greek"),
    "fa": ("fas", "per", "fa", "persian"), "ur": ("urd", "ur", "urdu"),
    "bn": ("ben", "bn", "bengali"), "ta": ("tam", "ta", "tamil"),
    "te": ("tel", "te", "telugu"), "ml": ("mal", "ml", "malayalam"),
    "kn": ("kan", "kn", "kannada"), "mr": ("mar", "mr", "marathi"),
    "gu": ("guj", "gu", "gujarati"), "pa": ("pan", "pa", "punjabi"),
    "ca": ("cat", "ca", "catalan"), "hr": ("hrv", "hr", "croatian"),
    "sr": ("srp", "sr", "serbian"), "sl": ("slv", "sl", "slovenian"),
    "bg": ("bul", "bg", "bulgarian"), "lt": ("lit", "lt", "lithuanian"),
    "lv": ("lav", "lv", "latvian"), "et": ("est", "et", "estonian"),
    "is": ("isl", "is", "icelandic"), "eu": ("eus", "baq", "eu", "basque"),
    "gl": ("glg", "gl", "galician"),
}.items():
    for _code in _codes:
        _LANG_CANON[_code] = _canon

_TMDB_KEY = None
_ORIG_CACHE = {}          # (kind, tmdb_id) -> (canonical lang, ts, ttl)
_ITEM_ORIG = {}           # Jellyfin item id -> (canonical lang, ts)
_ORIG_LOCK = threading.Lock()
_ORIG_TTL = 21600
_ORIG_MISS_TTL = 30      # a transient TMDB miss must not park the ranking for minutes
_ORIG_TRIED = {}         # item id -> last upstream prime attempt (negative cache)
_ORIG_TRIED_TTL = 600


def _norm_lang(code):
    c = str(code or "").strip().lower()
    if not c or c in ("und", "unknown", "none", "null", "zxx", "mis", "mul"):
        return ""
    return _LANG_CANON.get(c, c)


def _tmdb_key():
    global _TMDB_KEY
    if _TMDB_KEY is None:
        try:
            _TMDB_KEY = open("/opt/moonbase-lite/tmdb.key").read().strip()
        except OSError:
            _TMDB_KEY = ""
    return _TMDB_KEY


def _orig_from_tmdb(kind, tid):
    key = (kind, tid)
    now = time.time()
    with _ORIG_LOCK:
        hit = _ORIG_CACHE.get(key)
        if hit and now - hit[1] < hit[2]:
            return hit[0] or None
    keyv = _tmdb_key()
    lang = ""
    if keyv:
        try:
            u = "https://api.themoviedb.org/3/%s/%s?api_key=%s" % (kind, tid, keyv)
            with urllib.request.urlopen(u, timeout=4) as r:
                lang = _norm_lang(json.loads(r.read().decode("utf-8")).get("original_language"))
        except Exception:
            lang = ""
    with _ORIG_LOCK:
        if len(_ORIG_CACHE) > 5000:
            _ORIG_CACHE.clear()
        _ORIG_CACHE[key] = (lang, now, _ORIG_TTL if lang else _ORIG_MISS_TTL)
    return lang or None


def _orig_lang(item, item_hint=None):
    """Original language of the title for a MediaSources payload, or None.

    Detail payloads carry Path with tmdb:<id>; the PlaybackInfo response has
    only MediaSources, so its item id (from the request path) resolves the
    language cached when the detail was served.
    """
    item = item if isinstance(item, dict) else {}
    item_id = item.get("Id") or item_hint
    path = str(item.get("Path") or "")
    m = re.search(r"tmdb:(\d+)", path)
    if m:
        kind = "tv" if ("/series/" in path.lower() or item.get("SeriesName")
                        or item.get("Type") in ("Episode", "Series")) else "movie"
        lang = _orig_from_tmdb(kind, m.group(1))
        if lang:
            if item_id:
                with _ORIG_LOCK:
                    if len(_ITEM_ORIG) > 5000:
                        _ITEM_ORIG.clear()
                    _ITEM_ORIG[item_id] = (lang, time.time())
            return lang
    if item_id:
        with _ORIG_LOCK:
            hit = _ITEM_ORIG.get(item_id)
            if hit and time.time() - hit[1] < _ORIG_TTL:
                return hit[0]
    return None


def _default_audio(ms):
    audio = [s for s in (ms.get("MediaStreams") or [])
             if isinstance(s, dict) and s.get("Type") == "Audio"]
    if not audio:
        return None
    return next((s for s in audio if s.get("Index") == ms.get("DefaultAudioStreamIndex")), None) or audio[0]


# ---- client DeviceProfile: what THIS device says it can direct-play --------
# The static AUDIO_OK row below is a platform guess.  A TV's audio support is
# not really a platform fact: the Roku's DD/DD+ audio is decoded by the TV
# (HDMI passthrough) or downmixed by the Roku depending on its Digital Output
# setting, so the same Roku model is fine on one set and silent on another.
# Every Jellyfin client sends its DeviceProfile (DirectPlayProfiles: container +
# video/audio codec lists; CodecProfiles: AudioChannels / Width / Height
# limits) in the PlaybackInfo POST body, and Roku builds that profile from
# roDeviceInfo.CanDecodeAudio/CanDecodeVideo on that request.  So use the
# device's own answer when it is present (remembered per session token, since
# the detail GET has no body), and fall back to the class table otherwise.
_CAPS = {}              # token hash -> (caps, ts)
_CAPS_LOCK = threading.Lock()
_CAPS_TTL = 21600
_VID_ALIAS = {"avc1": "h264", "avc": "h264", "h265": "hevc", "hev1": "hevc", "hvc1": "hevc"}
_AUD_ALIAS = {"ec-3": "eac3", "eac-3": "eac3", "ac-3": "ac3", "dtshd": "dts", "dca": "dts"}


def _codec_alias(codec, table):
    c = str(codec or "").strip().lower()
    return table.get(c, c)


def _token_key(auth):
    m = re.search(r'Token="([^"]+)"', auth or "")
    t = m.group(1) if m else (auth or "")
    return hashlib.sha1(t.encode()).hexdigest()[:16] if t else ""


def _ci(d, key, default=None):
    """Case-insensitive dict get. BrightScript AAs are case-insensitive and a
    retry profile comes back with lowercased keys ('directplayprofiles',
    'silodirectplayprofiles') - same Roku quirk as its lowercased query args."""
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
    dpp = _ci(dp, "DirectPlayProfiles")
    if not isinstance(dpp, list) or not dpp:
        # Moonfin's retry after a failed play ("force transcode" route) sends
        # DirectPlayProfiles: [] and moves the Roku's real capability list to
        # SiloDirectPlayProfiles - same entries, keep using it as the profile.
        dpp = _ci(dp, "SiloDirectPlayProfiles")
    if not isinstance(dpp, list) or not dpp:
        return None
    conts = {}
    for p in dpp:
        if not isinstance(p, dict) or str(_ci(p, "Type") or "").lower() != "video":
            continue
        cl = str(_ci(p, "Container") or "").lower()
        if not cl:
            continue
        vset = None
        v = _ci(p, "VideoCodec")
        if isinstance(v, str) and v.strip():
            vset = {_codec_alias(x, _VID_ALIAS) for x in v.split(",") if x.strip()}
        aset = None
        a = _ci(p, "AudioCodec")
        if isinstance(a, str) and a.strip():
            aset = {_codec_alias(x, _AUD_ALIAS) for x in a.split(",") if x.strip()}
        for c in cl.split(","):
            c = c.strip()
            if not c:
                continue
            e = conts.setdefault(c, {"audio": None, "video": None})
            if vset is not None:
                e["video"] = (e["video"] | vset) if e["video"] is not None else set(vset)
            if aset is not None:
                e["audio"] = (e["audio"] | aset) if e["audio"] is not None else set(aset)
    if not conts:
        return None
    maxch, maxw, maxh = {}, {}, {}
    for cp in _ci(dp, "CodecProfiles") or []:
        if not isinstance(cp, dict):
            continue
        t = str(_ci(cp, "Type") or "").lower()
        codec = str(_ci(cp, "Codec") or "").lower()
        if not codec:
            continue
        if t in ("videoaudio", "audio"):
            codec = _codec_alias(codec, _AUD_ALIAS)
        elif t == "video":
            codec = _codec_alias(codec, _VID_ALIAS)
        else:
            continue
        for cond in _ci(cp, "Conditions") or []:
            if not isinstance(cond, dict):
                continue
            if str(_ci(cond, "Condition") or "") != "LessThanEqual":
                continue
            try:
                val = int(_ci(cond, "Value"))
            except (TypeError, ValueError):
                continue
            prop = str(_ci(cond, "Property") or "")
            if t in ("videoaudio", "audio"):
                if prop == "AudioChannels" and (codec not in maxch or val > maxch[codec]):
                    maxch[codec] = val            # loosest limit wins across profiles
            elif prop == "Width" and (codec not in maxw or val > maxw[codec]):
                maxw[codec] = val
            elif prop == "Height" and (codec not in maxh or val > maxh[codec]):
                maxh[codec] = val
    out_maxch = None
    for tp in _ci(dp, "TranscodingProfiles") or []:
        if not isinstance(tp, dict) or str(_ci(tp, "Type") or "").lower() != "video":
            continue
        try:
            v = int(_ci(tp, "MaxAudioChannels"))
        except (TypeError, ValueError):
            continue
        if out_maxch is None or v > out_maxch:
            out_maxch = v
    return {"containers": conts, "maxch": maxch, "maxw": maxw, "maxh": maxh,
            "out_maxch": out_maxch}


def _caps_from_body(req_body):
    if not req_body:
        return None
    try:
        b = json.loads(req_body if isinstance(req_body, str) else req_body.decode("utf-8", "ignore"))
    except Exception:
        return None
    if not isinstance(b, dict):
        return None
    return _profile_caps(_ci(b, "DeviceProfile"))


def _caps_store(auth, caps):
    k = _token_key(auth)
    if not caps or not k:
        return
    with _CAPS_LOCK:
        if len(_CAPS) > 400:
            _CAPS.clear()
        prev = _CAPS.get(k)
        _CAPS[k] = (caps, time.time())
    if prev is None or prev[0] != caps:
        e = caps["containers"].get("mkv") or {}
        sys.stderr.write("pi-filter: device profile %s mkv audio=%s video=%s maxch=%s out=%s\n"
                         % (k[:6], sorted(e.get("audio") or []), sorted(e.get("video") or []),
                            caps.get("maxch"), caps.get("out_maxch")))


def _caps_get(auth):
    k = _token_key(auth)
    if not k:
        return None
    with _CAPS_LOCK:
        hit = _CAPS.get(k)
    if hit and time.time() - hit[1] < _CAPS_TTL:
        return hit[0]
    return None


RESTRICTED_VIDEO = ("roku", "phone", "browser")   # H.264-lane classes: unknown video is not playable
# Measured on the Roku Express 3900X: roDeviceInfo answers CanDecodeAudio(aac, 6ch)=N (so
# Moonfin's DeviceProfile caps aac at 2), but the player decodes and downmixes AAC 5.1
# (a 6ch AAC title played for 30 min).  The profile is a false negative for AAC only.
ROKU_AAC_MAXCH = 6


def _source_playable(ms, caps, cls=None):
    """True / False from the client's DeviceProfile; None when it says nothing."""
    if not caps or not isinstance(ms, dict):
        return None
    cont = str(ms.get("Container") or "").strip().lower().split(",")[0]
    entry = caps["containers"].get(cont)
    if entry is None and cont in ("matroska", "webm"):
        entry = caps["containers"].get("mkv")
    if entry is None:
        return None if not cont else False     # container the device never listed
    streams = ms.get("MediaStreams") or []
    video = next((s for s in streams if isinstance(s, dict) and s.get("Type") == "Video"), None) or {}
    vcodec = _codec_alias(video.get("Codec"), _VID_ALIAS)
    if not vcodec:
        # AIOStreams sometimes lists a release with no codec metadata (a 4K HEVC
        # source shows up as Codec None).  A device with a codec lane cannot be
        # given an unverified video stream over a known H.264 one.
        if cls in RESTRICTED_VIDEO:
            return False
    elif entry.get("video") is not None and vcodec not in entry["video"]:
        return False
    try:
        w = int(video.get("Width") or 0)
        h = int(video.get("Height") or 0)
    except (TypeError, ValueError):
        w = h = 0
    if w and caps["maxw"].get(vcodec) and w > caps["maxw"][vcodec]:
        return False
    if h and caps["maxh"].get(vcodec) and h > caps["maxh"][vcodec]:
        return False
    dflt = _default_audio(ms)
    if not dflt:
        return True
    acodec = _codec_alias(dflt.get("Codec"), _AUD_ALIAS)
    if not acodec:
        if cls == "roku":
            return False                         # unknown audio on a no-Dolby box: last resort only
        return True                              # unknown codec: no verdict
    if entry.get("audio") is not None and acodec not in entry["audio"]:
        return False
    lim = caps["maxch"].get(acodec)
    if lim and cls == "roku" and acodec == "aac":
        lim = max(lim, ROKU_AAC_MAXCH)
    if lim:
        try:
            ch = int(dflt.get("Channels") or 0)
        except (TypeError, ValueError):
            ch = 0
        if ch > lim:
            return False
    return True


def _lang_tier(dflt, orig_lang=None, prefer_eng=False, en_subs=False):
    """3 original, 2 English, 1 unknown, 0 foreign dub (TV plays the default)."""
    if dflt and dflt.get("IsOriginal"):
        return 3
    lang = _norm_lang((dflt or {}).get("Language"))
    if not lang:
        return 1
    if orig_lang:
        if lang == orig_lang:
            return 3
        return 2 if lang == "en" else 0
    if lang == "en":
        return 2
    # Without a TMDB answer, demote a foreign default only when the item has
    # English-default sources and the release carries no English text
    # subtitles: a subbed original (jpn default + eng subs) is not a "foreign
    # dub", and letting it fall under an English dub picked a 540p dub over a
    # 1080p sub anytime the original-language lookup was cold.
    if prefer_eng:
        return 2 if en_subs else 0
    return 2


def _client_class(ua, auth):
    """Platform class for the capability table (None = native desktop app)."""
    ua = ua or ""
    auth = auth or ""
    if TIZEN_UA.search(ua):
        return "tizen"
    if WEBOS.search(ua):
        return "webos"
    if ROKU.search(ua):
        return "roku"
    if MOONFIN_PHONE.search(auth) or CORE_NATIVE_MOBILE.search(auth):
        return "phone"
    if BROWSER.search(ua) and not NATIVE.search(ua):
        return "browser"
    return None


def _bitrate_cap(ua, auth=""):
    """Streaming ceiling for the client class (see CLASS_BITRATE_CAP)."""
    return CLASS_BITRATE_CAP.get(_client_class(ua, auth), BITRATE_CAP)


def _dual_audio_only(ms):
    """Release carries the "Dual Audio" marker and no per-track languages.

    The Newznab addon builds MediaStreams from the indexer's audioLanguages /
    subtitleLanguages attributes; when an indexer returns no attributes the
    payload has no per-track language (or subtitle) rows at all, and the only
    language fact is the extension's language list parsed from the release
    name ("Dual Audio").  Treated as unprobed, such a release scored class 0
    and lost to a filename-"ESub" release (Play Next picked the sub-only rip
    on the first resolve of an episode).
    """
    for s in ms.get("MediaStreams") or []:
        if isinstance(s, dict) and s.get("Type") == "Audio" and s.get("Language"):
            return False
    for l in ((ms.get("aiostreams") or {}).get("languages") or []):
        if "dual" in str(l).lower():
            return True
    return False


def _eng_tracks(ms):
    """(English audio, non-forced English text subtitles) of a MediaSource."""
    en_audio = en_subs = False
    for s in ms.get("MediaStreams") or []:
        if not isinstance(s, dict) or _norm_lang(s.get("Language")) != "en":
            continue
        if s.get("Type") == "Audio":
            en_audio = True
        elif s.get("Type") == "Subtitle" and not s.get("IsForced"):
            codec = str(s.get("Codec") or "").strip().lower()
            if s.get("IsTextSubtitleStream") is False and codec not in TEXT_SUB_CODECS:
                continue                      # image subs (PGS/DVD) do not count
            en_subs = True
    return en_audio, en_subs


def _en_class(ms, orig_lang, dflt):
    """How well a source serves an English audience on a non-English title.

    4 original default + English audio + English subs (sub and dub, best of both)
    3 original default + English subs (sub)
    2 English default + English subs (dub with subs)
    1 English audio without subs, or a foreign default with some English
    0 non-English default without English subtitles: not compliant
    """
    en_audio, en_subs = _eng_tracks(ms)
    lang = _norm_lang((dflt or {}).get("Language"))
    orig_default = bool(orig_lang) and (
        lang == orig_lang or bool((dflt or {}).get("IsOriginal")))
    if orig_default:
        if en_subs and en_audio:
            return 4
        if en_subs:
            return 3
        return 1 if en_audio else 0
    if lang == "en":
        return 2 if en_subs else 1
    return 1 if (en_audio or en_subs) else 0


def _dual_hint(ms, orig_lang, lang, comp):
    """An unprobed "Dual Audio" release behaves like compliance class 4.

    The release's own language marker is the only language fact when the
    indexer returned no media info (see _dual_audio_only); _src_rank scores it
    lang tier 3 / class 4 / one rank point below a probed dual.
    """
    return bool(orig_lang and orig_lang != "en" and comp == 0 and lang <= 1
                and _dual_audio_only(ms))


def _compliance_class(ms, orig_lang, prefer_eng):
    """_en_class as _src_rank scores it (Dual Audio hint included)."""
    dflt = _default_audio(ms) or {}
    comp = _en_class(ms, orig_lang, dflt)
    lang = _lang_tier(dflt, orig_lang, prefer_eng, _eng_tracks(ms)[1])
    if _dual_hint(ms, orig_lang, lang, comp):
        return 4
    return comp


_QUALITY_BONUS = {"BluRay REMUX": 3, "BluRay": 2, "WEB-DL": 1, "WEBRip": 1}
AIOS_DB = "/opt/aiostreams/data/db.sqlite"   # stream_sessions + usenet_library history
_TRUST = {"at": 0.0, "groups": set(), "lock": threading.Lock()}
_GROUP_RE = re.compile(r"-([A-Za-z0-9@_]+)(?:\.(?:mkv|mp4|avi))?$", re.I)


def _group_of(name):
    m = _GROUP_RE.search(str(name or ""))
    return m.group(1) if m else ""


def _trusted_groups():
    """Release groups with proven playback history, learned from the engine DB.

    A group becomes trusted after 2+ big stream sessions in the last 30 days
    (>= 200 MB served); archive_damaged imports count against it (untrusted
    when they reach 20% of its sessions) — provider-side "missing" failures are
    retention noise and ignored.  Cached one hour; an unreadable DB means no
    trust data and no bonus.
    """
    now = time.time()
    with _TRUST["lock"]:
        if now - _TRUST["at"] < 3600:
            return _TRUST["groups"]
    groups = set()
    try:
        con = sqlite3.connect("file:%s?mode=ro" % AIOS_DB, uri=True, timeout=5)
        ago = int((now - 30 * 86400) * 1000)
        ok, bad = {}, {}
        for fn, bs in con.execute(
                "SELECT filename, bytes_served FROM stream_sessions "
                "WHERE started_at >= ? AND bytes_served >= 200000000", (ago,)):
            g = _group_of(fn)
            if g:
                ok[g] = ok.get(g, 0) + 1
        for nm, ec in con.execute(
                "SELECT name, error_code FROM usenet_library WHERE status='failed' "
                "AND error_code = 'archive_damaged'"):
            g = _group_of(str(nm).replace("-AsRequested", ""))
            if g:
                bad[g] = bad.get(g, 0) + 1
        con.close()
        groups = {g for g, n in ok.items() if n >= 2 and bad.get(g, 0) * 5 <= n}
    except Exception:
        groups = set()
    with _TRUST["lock"]:
        _TRUST["at"] = now
        _TRUST["groups"] = groups
    return groups


def _group_bonus(ms):
    meta = ms.get("aiostreams")
    g = ""
    if isinstance(meta, dict):
        g = str(meta.get("releaseGroup") or "")
        if not g:
            g = _group_of(meta.get("filename"))
    if not g:
        return 0
    return 2 if g in _trusted_groups() else 0


def _stream_quality_bonus(ms, width):
    """Tie-break inside a resolution: source quality tag + bitrate health."""
    bonus = _group_bonus(ms)
    meta = ms.get("aiostreams")
    if isinstance(meta, dict):
        bonus += _QUALITY_BONUS.get(str(meta.get("quality") or ""), 0)
    try:
        br = int(ms.get("Bitrate") or 0)
    except (TypeError, ValueError):
        br = 0
    if br >= 10_000_000:
        bonus += 4
    elif br >= 6_000_000:
        bonus += 3
    elif br >= 3_000_000:
        bonus += 2
    elif br >= 1_500_000:
        bonus += 1
    elif br and width >= 1260 and br < 1_200_000:
        bonus -= 3                            # starved HD rip (720p at 444 kbps)
    return bonus


def _video_playable(ms, cls, caps):
    """Video half of a source is playable for this client (audio ignored)."""
    video = next((s for s in (ms.get("MediaStreams") or [])
                  if isinstance(s, dict) and s.get("Type") == "Video"), None) or {}
    vcodec = _codec_alias(video.get("Codec"), _VID_ALIAS)
    if caps is not None:
        cont = str(ms.get("Container") or "").strip().lower().split(",")[0]
        entry = caps["containers"].get(cont)
        if entry is None and cont in ("matroska", "webm"):
            entry = caps["containers"].get("mkv")
        if entry is None:
            return not cont                   # container the device never listed
        if not vcodec:
            # unverified codec: a restricted class must not prefer it over a known one
            return cls not in RESTRICTED_VIDEO
        if entry.get("video") is not None and vcodec not in entry["video"]:
            return False
        try:
            w = int(video.get("Width") or 0)
            h = int(video.get("Height") or 0)
        except (TypeError, ValueError):
            w = h = 0
        if w and caps["maxw"].get(vcodec) and w > caps["maxw"][vcodec]:
            return False
        if h and caps["maxh"].get(vcodec) and h > caps["maxh"][vcodec]:
            return False
        return True
    if cls in ("roku", "phone", "browser"):
        return vcodec in ("h264", "avc1")     # known H.264 only (unknown codec = unverified)
    if vcodec and vcodec not in VIDEO_OK:
        return False
    if cls in DV_DROP:
        vr = str(video.get("VideoRangeType") or video.get("VideoRange") or "").upper()
        if ("DOVI" in vr or "DOLBY" in vr) and "SDR" not in vr and "HDR" not in vr:
            return False                     # DV-only (profile 5) on a set with no decoder
    return True


def _fully_playable(ms, cls, caps):
    """True / False: can this client play the source's video AND default audio?

    With a DeviceProfile the profile is the authority.  Without one (first
    request after a sidecar restart, or a client that sent none) fall back to
    the platform class table, so the swap path still works for every device.
    """
    if caps is not None:
        return _source_playable(ms, caps, cls) is True
    if not cls or not isinstance(ms, dict):
        return None
    dflt = _default_audio(ms)
    acodec = str((dflt or {}).get("Codec") or "").strip().lower()
    if cls in ("roku", "phone", "browser"):
        if not acodec or acodec not in AUDIO_OK.get(cls, set()):
            return False
    elif acodec and acodec not in AUDIO_OK.get(cls, set()):
        return False
    return _video_playable(ms, cls, None) is True


def _src_rank(ms, cls, orig_lang=None, prefer_eng=False, caps=None, video_only=False,
              subs_cap=True):
    """Sort rank for a MediaSource on a client class; None = not direct-playable."""
    streams = ms.get("MediaStreams") or []
    if cls == "tizen" and subs_cap:
        nsub = sum(1 for s in streams if isinstance(s, dict) and s.get("Type") == "Subtitle")
        if nsub > TIZEN_MAX_TEXT_TRACKS:
            return None
    video = next((s for s in streams if isinstance(s, dict) and s.get("Type") == "Video"), None) or {}
    dflt = _default_audio(ms)
    acodec = str((dflt or {}).get("Codec") or "").strip().lower()
    if not video_only:
        if caps is not None:
            if _source_playable(ms, caps, cls) is False:
                return None
            # Tizen/phone/browser players have fixed codec limits of their own;
            # the profile is the looser upper bound there.  Roku's audio support
            # is the TV's, not the class's, so its profile replaces the static row.
            if cls and cls != "roku" and acodec and acodec not in AUDIO_OK.get(cls, set()):
                return None
        elif cls and acodec and acodec not in AUDIO_OK.get(cls, set()):
            return None
        if cls == "roku" and not acodec:
            # unknown audio codec on a box with no Dolby decoder: only as the
            # last resort (video_only fallback), never over a known-good 720p
            # AAC release.
            return None
    if not _video_playable(ms, cls, caps):
        return None
    try:
        w = int(video.get("Width") or 0)
    except (TypeError, ValueError):
        w = 0
    rank = 30 if w >= 3800 else 20 if w >= 1900 else 10 if w >= 1260 else 0
    if acodec in ("eac3", "ac3"):
        rank += 4
    elif acodec in ("aac", "mp3", "opus", "vorbis"):
        rank += 3
    elif acodec in ("pcm", "pcm_s16le", "wav", "flac"):
        rank += 2
    elif not acodec:
        rank += 1                                    # unknown codec: playable last, before nothing
    rank += _stream_quality_bonus(ms, w)
    lang = _lang_tier(dflt, orig_lang, prefer_eng, _eng_tracks(ms)[1])
    if orig_lang and orig_lang != "en":
        # Non-English title (anime): a source without English text subtitles on a
        # non-English default is not compliant and goes below every compliant one
        # (the 720p Japanese-only rip).  Within compliant, resolution still wins
        # and the dual-audio + subs release (sub and dub) breaks ties first.
        comp = _en_class(ms, orig_lang, dflt)
        if _dual_hint(ms, orig_lang, lang, comp):
            # Indexer result without media-info: the release's own "Dual
            # Audio" marker is the only language fact.  It is the same
            # sub+dub release the probed list ranks class 4 (original
            # default, English audio and subs); score it there instead of
            # letting a filename-"ESub" only release win by default.  One
            # point below a probed dual: on a tie the indexer's track list
            # (verified English subs) stays first.
            lang, comp, rank = 3, 4, rank - 1
        return ((1 if comp >= 1 else 0) * 100000 + lang * 10000 + rank
                + (0, 2, 4, 5, 6)[comp])
    return lang * 10000 + rank


def _fix_media_sources(j, ua, auth="", item_hint=None, caps=None):
    if not isinstance(j, dict):
        return False
    cls = _client_class(ua, auth)
    ms = j.get("MediaSources")
    if not isinstance(ms, list) or len(ms) < 2 or not all(isinstance(s, dict) for s in ms):
        return False
    langs = [_norm_lang((_default_audio(s) or {}).get("Language")) for s in ms]
    prefer_eng = "en" in langs
    # Every source whose default audio is not a known English track can be a
    # non-English title — ask for the original language even when the defaults
    # are all English or unknown (an anime list that happens to hold only dubs
    # and unknown-language releases still needs the compliance gate; skipping
    # the lookup there let a 540p English dub win over the 1080p subbed release).
    orig = _orig_lang(j, item_hint) if any(l != "en" for l in langs) else None
    if not cls:
        # Native desktop: no capability filtering, but the same ranking decides
        # [0] (English compliance on non-English titles, resolution, quality,
        # bitrate) instead of leaving the engine's order.
        scored = []
        for i, s in enumerate(ms):
            r = None
            try:
                r = _src_rank(s, None, orig, prefer_eng, None)
            except Exception:
                r = None
            if r is None:
                r = _lang_tier(_default_audio(s), orig, prefer_eng) * 10000
            scored.append((-r, i, s))
        keep = [s for _, _, s in sorted(scored)]
        if keep == ms:
            return False
        j["MediaSources"] = keep
        if isinstance(j.get("MediaSourceCount"), int):
            j["MediaSourceCount"] = len(keep)
        return True
    good = [(_src_rank(s, cls, orig, prefer_eng, caps), i, s) for i, s in enumerate(ms)]
    good = [(r, i, s) for r, i, s in good if r is not None]
    if (cls == "tizen" and orig and orig != "en"
            and not any(_compliance_class(s, orig, prefer_eng) == 4 for _, _, s in good)):
        # The 30-text-track cap is a Tizen 4.0 AVPlay hazard, not a rule: when it
        # removes every dual-audio (sub+dub) release — Firefly Wedding's dual
        # 1080p releases all carry 31-33 text tracks — put those back in the
        # ranking instead of falling back to a sub-only / Portuguese DUAL rip.
        unc = [(_src_rank(s, cls, orig, prefer_eng, caps, subs_cap=False), i, s)
               for i, s in enumerate(ms)]
        good = good + [x for x in unc
                       if x[0] is not None
                       and _compliance_class(x[2], orig, prefer_eng) == 4]
    if not good:
        # nothing the client can fully play: prefer the best source whose VIDEO
        # it can play.  A wrong video codec is a stuck loading spinner; a wrong
        # audio track is only silent (Roku 3900X: H.264 + DD+ vs 4K HEVC + AAC).
        alt = [(_src_rank(s, cls, orig, prefer_eng, caps, video_only=True), i, s)
               for i, s in enumerate(ms)]
        good = [x for x in alt if x[0] is not None]
    if not good:
        return False
    keep = [s for _, _, s in sorted(good, key=lambda t: (-t[0], t[1]))]
    if keep == ms:
        return False
    j["MediaSources"] = keep
    if isinstance(j.get("MediaSourceCount"), int):
        j["MediaSourceCount"] = len(keep)
    return True


def _pinned_source_id(path, req_body):
    """True when the request explicitly asks for one MediaSource."""
    m = re.search(r"(?i)mediasourceid=([^&]+)", path or "")
    if m and m.group(1):
        return True
    if req_body:
        try:
            b = json.loads(req_body)
            if isinstance(b, dict):
                return any(str(k).lower() == "mediasourceid" and v for k, v in b.items())
        except Exception:
            pass
        return "mediasourceid" in req_body.decode("utf-8", "ignore").lower()
    return False


_MSID_SEEN = {}                 # mediaSourceId -> (item id, filename, release hash)
_MSID_SEEN_MAX = 20000
_MSID_SEEN_LOCK = threading.Lock()

_PLAYING = {}                   # item id -> last stream request (monotonic s)
_PLAYING_TTL = 120.0


def _playing_note(item):
    with _MSID_SEEN_LOCK:
        _PLAYING[str(item).lower()] = time.monotonic()
        if len(_PLAYING) > 500:
            for k, v in sorted(_PLAYING.items(), key=lambda kv: kv[1])[:100]:
                _PLAYING.pop(k, None)


def _is_playing(item):
    with _MSID_SEEN_LOCK:
        t = _PLAYING.get(str(item).lower())
    return bool(t and time.monotonic() - t < _PLAYING_TTL)


def _msid_note(j, item_hint=None):
    """Remember which release each mediaSourceId stands for.

    AIOStreams replaces an item's playback memo whenever the pipeline runs
    again (a detail GET past jellyfin.streamCacheTtl — 180 s — or a Fresh
    PlaybackInfo) and its stream picker only looks in the CURRENT memo: a
    stream URL the client kept from the previous list answers 404 "No
    playable stream".  The TV re-opens that URL for every seek / skip, so
    scrubbing dies until the URL resolves again.
    """
    if not isinstance(j, dict):
        return
    rows = []

    def _take(it, iid):
        for s in it.get("MediaSources") or []:
            if not isinstance(s, dict):
                continue
            ex = s.get("aiostreams") or {}
            fn = str(ex.get("filename") or "")
            msid = str(s.get("ETag") or ex.get("id") or s.get("Id") or "").strip().lower()
            if msid and fn:
                rows.append((msid, (str(iid or ""), fn, str(ex.get("release") or ""))))

    if isinstance(j.get("MediaSources"), list):
        _take(j, item_hint or j.get("Id"))
    for it in j.get("Items") or []:
        if isinstance(it, dict) and isinstance(it.get("MediaSources"), list):
            _take(it, it.get("Id"))
    if not rows:
        return
    with _MSID_SEEN_LOCK:
        for msid, key in rows:
            _MSID_SEEN[msid] = key
        while len(_MSID_SEEN) > _MSID_SEEN_MAX:
            _MSID_SEEN.pop(next(iter(_MSID_SEEN)), None)


def _msid_match(sources, fn, rel):
    """The msid of the same release in a freshly resolved source list."""
    for s in sources or []:
        if not isinstance(s, dict):
            continue
        ex = s.get("aiostreams") or {}
        sid = str(s.get("ETag") or ex.get("id") or s.get("Id") or "").strip().lower()
        if not sid:
            continue
        if rel and str(ex.get("release") or "") == rel:
            return sid
        if fn and str(ex.get("filename") or "") == fn:
            return sid
    return None


def _stream_msid_fix(path, ua, auth):
    """Redirect a stream URL whose mediaSourceId a memo re-resolve dropped.

    Fetches the item again (which re-resolves the memo) and matches the
    release the old msid stood for by release hash / filename.  Returns the
    Location (same URL, new mediaSourceId + Tag) or None.
    """
    p0, _, q = (path or "").partition("?")
    m = re.search(r"(?i)^(.*/)(?:Videos|Items)/[0-9a-f]{32}/(?:stream|original)", p0)
    qm = re.search(r"(?i)(?:^\||&)mediasourceid=([0-9a-f]{32})", "|" + q)
    if not m or not qm or "mspmsid=" in q:
        return None
    old = qm.group(1).lower()
    with _MSID_SEEN_LOCK:
        key = _MSID_SEEN.get(old)
    if not key or not key[1] or not re.match(r"^[0-9a-f]{32}$", key[0]):
        return None
    iid, fn, rel = key
    raw = _upstream_item_json(m.group(1) + "Items/", iid, auth, ua)
    if not isinstance(raw, dict):
        return None
    new = _msid_match(raw.get("MediaSources"), fn, rel)
    if not new or new == old:
        return None
    q2 = re.sub(r"(?i)(mediasourceid=)[0-9a-f]{32}", lambda mm: mm.group(1) + new, q)
    q2 = re.sub(r"(?i)(tag=)[0-9a-f]{32}", lambda mm: mm.group(1) + new, q2)
    return p0 + "?" + q2 + "&mspmsid=1"


def _trim_unpinned_playbackinfo(j, path, req_body=None):
    """PlaybackInfo without a MediaSourceId returns only the ranked [0].

    Moonfin Smart-TV scores the list client-side when it plays from a row or
    Next Up (no MediaSourceId): EAC3 beats AC3, width beats language, so it was
    overriding the server ranking (e.g. picking a 31-subtitle Tizen-poison
    release pi-filter had demoted, or the French-default FW release). Returning
    one source makes every platform start what the server ranked first; an
    explicit MediaSourceId from the detail version picker is left untouched.

    The single source is also re-stamped with its real msid (ETag) when
    AIOStreams handed it out under the item-id alias: a stream request with
    mediaSourceId=<itemId> is read back as "no pin" and the engine re-picks by
    its own list order (again after any memo re-resolve), which need not be the
    source ranked here.
    """
    if not isinstance(j, dict):
        return False
    p0 = path.split("?")[0]
    if not p0.lower().endswith("/playbackinfo"):
        return False
    ms = j.get("MediaSources")
    if not isinstance(ms, list) or not ms:
        return False
    if _pinned_source_id(path, req_body):
        return False
    changed = False
    if len(ms) > 1:
        j["MediaSources"] = ms = ms[:1]
        if isinstance(j.get("MediaSourceCount"), int):
            j["MediaSourceCount"] = 1
        changed = True
    src = ms[0]
    if isinstance(src, dict):
        m = re.search(r"(?i)/items/([0-9a-f]{32})(?:/|\?|$)", p0)
        item_id = m.group(1).lower() if m else None
        msid = src.get("ETag")
        if not msid and isinstance(src.get("aiostreams"), dict):
            msid = src["aiostreams"].get("id")
        sid = str(src.get("Id") or "")
        if msid and (not sid or (item_id and sid.lower() == item_id)):
            src["Id"] = str(msid)
            changed = True
    return changed


def _upstream_item_json(prefix, item_id, auth, ua):
    """Raw item detail straight from AIOStreams (no class filtering applied)."""
    conn = http.client.HTTPConnection(*UPSTREAM, timeout=15)
    try:
        hdrs = {"Accept": "application/json", "User-Agent": ua or ""}
        if auth:
            hdrs["Authorization"] = auth
        conn.request("GET", prefix + item_id + "?Fields=MediaSources,MediaStreams", headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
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


def _prime_item_orig(path, item_id, auth, ua):
    """Warm _ITEM_ORIG for a PlaybackInfo the detail GET has never primed.

    The PlaybackInfo response carries no Path/Id, so _orig_lang() can only read
    _ITEM_ORIG — filled when a detail GET for that item was filtered in this
    process (and its TMDB lookup succeeded). Play Next / autoplay, "play from
    the episode list" and resume cards fire PlaybackInfo before any detail GET:
    with a cold cache the English-compliance ranking is skipped and the wrong
    version wins (Spy x Family S3E5 on Tizen: VARYG DUAL AAC instead of Kitsune
    DDP2). Fetch the item once from upstream to learn its tmdb Path.
    """
    now = time.time()
    with _ORIG_LOCK:
        hit = _ITEM_ORIG.get(item_id)
        if hit and now - hit[1] < _ORIG_TTL:
            return
        if now - _ORIG_TRIED.get(item_id, 0) < _ORIG_TRIED_TTL:
            return
        if len(_ORIG_TRIED) > 5000:
            _ORIG_TRIED.clear()
        _ORIG_TRIED[item_id] = now
    m = re.match(r"(?i)^(.*/Items/)([0-9a-f]{32})/PlaybackInfo$", path.split("?")[0])
    if not m:
        return
    item = _upstream_item_json(m.group(1), item_id, auth, ua)
    if isinstance(item, dict):
        try:
            got = _orig_lang(item, item_id)
            sys.stderr.write("pi-filter: prime %s -> %s\n" % (item_id[:8], got or "miss"))
        except Exception:
            pass


# ---- the uncapped stream list: AIOStreams Search API ------------------------
# The Jellyfin detail only offers `jellyfin.maxVersions` versions (default 25;
# set to 60 on this VPS), so a release that WOULD play can sit past the cut
# (The Boy and the Heron: the 720p H.264+AAC dub was #52).  When the offered
# list has nothing this device can fully play, ask the Search API for the whole
# stream list of the title and pick from that - no magic cap to tune.
_SEARCH_ID = {}     # item id -> (ts, (kind, sid) or None)
_SEARCH = {}        # "kind|sid" -> (ts, [streams])
_SEARCH_LOCK = threading.Lock()
_SEARCH_TTL = 600
_ADMIN_BASIC = None
_CFG_FILE = "/opt/moonbase-lite/config.json"

_LANG3 = {"english": "eng", "japanese": "jpn", "spanish": "spa", "latino": "spa",
          "french": "fra", "german": "deu", "italian": "ita", "portuguese": "por",
          "korean": "kor", "chinese": "zho", "mandarin": "zho", "cantonese": "yue",
          "hindi": "hin", "tamil": "tam", "telugu": "tel", "russian": "rus",
          "arabic": "ara", "dutch": "nld", "polish": "pol", "turkish": "tur",
          "swedish": "swe", "norwegian": "nor", "danish": "dan", "finnish": "fin",
          "czech": "ces", "greek": "ell", "hebrew": "heb", "thai": "tha",
          "vietnamese": "vie", "indonesian": "ind", "ukrainian": "ukr",
          "romanian": "ron", "hungarian": "hun", "bulgarian": "bul"}
_CH_COUNT = {"1.0": 1, "2.0": 2, "2": 2, "3.0": 3, "5.1": 6, "6.0": 6, "6": 6,
             "7.1": 8, "8.0": 8}
_RES_DIM = {"2160p": (3840, 2160), "1080p": (1920, 1080), "720p": (1280, 720),
            "480p": (854, 480), "360p": (640, 360)}


def _lang3(name):
    s = str(name or "").strip().lower()
    if not s:
        return ""
    first = s.split()[0]
    return _LANG3.get(s) or _LANG3.get(first) or first[:3]


def _channels(v):
    if isinstance(v, int):
        return v
    try:
        return int(v)
    except (TypeError, ValueError):
        return _CH_COUNT.get(str(v or "").strip(), 0)


def _admin_basic():
    global _ADMIN_BASIC
    if _ADMIN_BASIC is not None:
        return _ADMIN_BASIC
    try:
        cfg = json.load(open(_CFG_FILE))
        u, p = cfg.get("config_uuid"), cfg.get("config_password")
        _ADMIN_BASIC = ("Basic " + base64.b64encode(("%s:%s" % (u, p)).encode()).decode()) if u and p else ""
    except Exception:
        _ADMIN_BASIC = ""
    return _ADMIN_BASIC


def _search_id(item):
    """(kind, Stremio id) for the Search API from a Jellyfin item detail."""
    if not isinstance(item, dict):
        return None
    pids = item.get("ProviderIds") or {}
    path = str(item.get("Path") or "")
    if str(item.get("Type") or "") == "Episode":
        m = re.search(r"/series/(tt\d+)/", path)
        sid = (pids.get("Imdb") or (m.group(1) if m else None))
        se, ep = item.get("ParentIndexNumber"), item.get("IndexNumber")
        if sid and se is not None and ep is not None:
            return "series", "%s:%s:%s" % (sid, se, ep)
        return None
    imdb = pids.get("Imdb")
    if imdb:
        return "movie", str(imdb)
    if pids.get("Tmdb"):
        return "movie", "tmdb:%s" % pids["Tmdb"]
    m = re.search(r"/movie/([^/]+)/", path)
    return ("movie", m.group(1)) if m else None


def _search_streams(kind, sid):
    key = "%s|%s" % (kind, sid)
    with _SEARCH_LOCK:
        hit = _SEARCH.get(key)
    if hit and time.time() - hit[0] < _SEARCH_TTL:
        return hit[1]
    auth = _admin_basic()
    if not auth:
        return None
    q = urllib.parse.urlencode({"type": kind, "id": sid})
    conn = http.client.HTTPConnection(*UPSTREAM, timeout=25)
    try:
        conn.request("GET", "/api/v1/search?" + q,
                     headers={"Authorization": auth, "Accept": "application/json"})
        resp = conn.getresponse()
        raw = resp.read()
    except Exception:
        return None
    finally:
        conn.close()
    if resp.status != 200:
        return None
    try:
        res = (json.loads(raw).get("data") or {}).get("results") or []
    except Exception:
        return None
    with _SEARCH_LOCK:
        if len(_SEARCH) > 200:
            _SEARCH.clear()
        _SEARCH[key] = (time.time(), res)
    return res


def _ms_from_stream(s):
    """Jellyfin MediaSource shape for a Search API stream (parsedFile -> streams)."""
    if not isinstance(s, dict) or not s.get("url"):
        return None
    if s.get("type") not in (None, "usenet"):
        return None
    p = s.get("parsedFile") or {}
    fn = str(s.get("filename") or "")
    enc = str(p.get("encode") or "").lower()
    vcodec = {"avc": "h264", "h264": "h264", "x264": "h264",
              "hevc": "hevc", "h265": "hevc", "x265": "hevc"}.get(enc, enc or "h264")
    w, h = _RES_DIM.get(str(p.get("resolution") or ""), (0, 0))
    streams = [{"Type": "Video", "Index": int(p.get("videoIndex") or 0), "Codec": vcodec,
                "Width": w, "Height": h, "IsDefault": True, "IsForced": False,
                "IsTextSubtitleStream": False, "VideoRange": "SDR", "VideoRangeType": "SDR",
                "DisplayTitle": ("%s %s" % (p.get("resolution") or "", vcodec.upper())).strip()}]
    default_idx = None
    for t in p.get("audioTracks") or []:
        if not isinstance(t, dict):
            continue
        try:
            idx = int(t.get("index") or 0)
        except (TypeError, ValueError):
            continue
        if idx <= 0:
            continue
        codec = str(t.get("codec") or "").lower()
        ch = t.get("channels")
        d = {"Type": "Audio", "Index": idx, "Codec": codec, "Language": _lang3(t.get("lang")),
             "Channels": _channels(ch), "ChannelLayout": str(ch or ""),
             "IsDefault": bool(t.get("default")), "IsForced": False,
             "IsTextSubtitleStream": False,
             "DisplayTitle": ("%s %s %s" % (t.get("lang") or "", codec.upper(), ch or "")).strip()}
        if t.get("default") and default_idx is None:
            default_idx = idx
        streams.append(d)
    if not any(x["Type"] == "Audio" for x in streams):
        # older probe rows carry only audioTags/audioChannels (no audioTracks)
        tags = p.get("audioTags") or []
        if tags:
            tag = str(tags[0]).strip().upper()
            codec = {"AAC": "aac", "DD+": "eac3", "EAC3": "eac3", "DD": "ac3", "AC3": "ac3",
                     "DTS": "dts", "DTS-HD": "dts", "DTS-HD MA": "dts", "TRUEHD": "truehd",
                     "FLAC": "flac", "OPUS": "opus", "MP3": "mp3", "PCM": "pcm"}.get(tag, tag.lower())
            chs = p.get("audioChannels") or []
            langs = p.get("languages") or []
            streams.append({"Type": "Audio", "Index": 1, "Codec": codec, "Language": _lang3(langs[0]) if langs else "",
                            "Channels": _channels(chs[0]) if chs else 0,
                            "ChannelLayout": str(chs[0]) if chs else "", "IsDefault": True,
                            "IsForced": False, "IsTextSubtitleStream": False,
                            "DisplayTitle": ("%s %s %s" % (langs[0] if langs else "", codec.upper(),
                                                          chs[0] if chs else "")).strip()})
            default_idx = 1
    if default_idx is None:
        aud = [x for x in streams if x["Type"] == "Audio"]
        if aud:
            default_idx = aud[0]["Index"]
            aud[0]["IsDefault"] = True
    for t in p.get("subtitleTracks") or []:
        if not isinstance(t, dict):
            continue
        try:
            idx = int(t.get("index") or 0)
        except (TypeError, ValueError):
            continue
        if idx <= 0:
            continue
        streams.append({"Type": "Subtitle", "Index": idx,
                        "Codec": str(t.get("codec") or "subrip").lower(),
                        "Language": _lang3(t.get("lang")), "IsDefault": bool(t.get("default")),
                        "IsForced": False, "IsTextSubtitleStream": True,
                        "DeliveryMethod": "Embed", "Title": str(t.get("title") or ""),
                        "DisplayTitle": ("%s - %s" % (t.get("lang") or "",
                                                      t.get("title") or "")).strip(" -")})
    dur = p.get("duration")
    try:
        ticks = int(float(dur) * 10000000) if dur else int(s.get("duration") or 0) * 10000
    except (TypeError, ValueError):
        ticks = 0
    try:
        bitrate = int(s.get("bitrate") or 0)
    except (TypeError, ValueError):
        bitrate = 0
    try:
        size = int(s.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    return {"Id": hashlib.md5(str(s.get("url")).encode()).hexdigest(),
            "Name": fn, "Path": s.get("url"), "Protocol": "Http",
            "Container": "mp4" if fn.lower().endswith(".mp4") else "mkv",
            "Bitrate": bitrate or None, "Size": size or None,
            "RunTimeTicks": ticks or None, "DefaultAudioStreamIndex": default_idx,
            "SupportsDirectPlay": True, "SupportsDirectStream": False,
            "IsRemote": True, "VideoType": "VideoFile", "MediaStreams": streams}


def _search_pick(item, caps, cls):
    """Best stream in the title's FULL (uncapped) list that this device plays."""
    sid = _search_id(item)
    if not sid:
        return None
    streams = _search_streams(*sid)
    if not streams:
        return None
    cands = [m for m in (_ms_from_stream(s) for s in streams) if m]
    if not cands:
        return None
    langs = [_norm_lang((_default_audio(m) or {}).get("Language")) for m in cands]
    prefer_eng = "en" in langs
    orig = _orig_lang(item, item.get("Id"))
    ranked = [(_src_rank(m, cls, orig, prefer_eng, caps), i, m) for i, m in enumerate(cands)]
    ranked = [x for x in ranked if x[0] is not None and _fully_playable(x[2], cls, caps) is True]
    if not ranked:
        return None
    ranked.sort(key=lambda t: (-t[0], t[1]))
    return ranked[0][2]


def _profile_fix_playbackinfo(j, path, ua, auth, caps):
    """Swap a pinned source this device cannot direct-play for one it can.

    The Roku player plays MediaSources[0].Path straight from the PlaybackInfo
    answer, so the swap changes the stream it opens without any client change.
    The candidates come from the item's own MediaSources (raw, then re-ranked
    with the same class rules + this device's profile).  If nothing the profile
    accepts exists, the answer is left alone (never blank a playable list).
    """
    if not isinstance(j, dict):
        return False
    p0 = path.split("?")[0]
    if not p0.lower().endswith("/playbackinfo"):
        return False
    ms = j.get("MediaSources")
    if not isinstance(ms, list) or not ms:
        return False
    cls = _client_class(ua, auth)
    if cls is None:
        return False
    if _fully_playable(ms[0], cls, caps) is not False:
        return False
    m = re.match(r"(?i)^(.*/Items/)([0-9a-f]{32})/PlaybackInfo$", p0)
    if not m:
        return False
    prefix, item_id = m.group(1), m.group(2)
    item = _upstream_item_json(prefix, item_id, auth, ua)
    if not isinstance(item, dict):
        return False
    if not isinstance(item.get("MediaSources"), list) or len(item["MediaSources"]) < 2:
        return False
    _fix_media_sources(item, ua, auth, item_id, caps=caps)
    require_h264 = _limited(ua, auth) and cls != "roku"
    _filt_obj(item, require_h264, _bitrate_cap(ua, auth))
    cands = item.get("MediaSources") or []
    picked = None
    via = ""
    if cands and _fully_playable(cands[0], cls, caps) is True:
        picked = cands[0]
    if picked is None:
        # the offered version list has nothing this device can fully play:
        # look in the full uncapped stream list for the title
        picked = _search_pick(item, caps, cls)
        if picked is not None:
            via = " via search"
    if picked is None and cands and not (_video_playable(ms[0], cls, caps) or not _video_playable(cands[0], cls, caps)):
        # last resort: no playable-audio release anywhere; still avoid handing
        # the box a source whose VIDEO it cannot decode (4K HEVC on a 3900X)
        picked = cands[0]
    if picked is None:
        return False
    j["MediaSources"] = [picked]
    if isinstance(j.get("MediaSourceCount"), int):
        j["MediaSourceCount"] = 1
    _ce = (caps or {}).get("containers", {}).get("mkv") or {}
    sys.stderr.write("pi-filter: playbackinfo swapped %s for %s (%s%s) caps[video=%s audio=%s maxch=%s]\n"
                     % ((ms[0].get("Id") or "")[:8], (picked.get("Id") or "")[:8], cls, via,
                        sorted(_ce.get("video") or []), sorted(_ce.get("audio") or []),
                        (caps or {}).get("maxch")))
    return True


def _filter(data, ua, path, auth, req_body=None):
    try:
        j = json.loads(data)
    except Exception:
        return data, False
    if isinstance(j, list) and path.split("?")[0].lower().endswith("additionalparts"):
        # Jellyfin answers a QueryResult ({Items, TotalRecordCount}); AIOStreams
        # sends a bare array. The Roku player calls chainLookup(parts, "Items")
        # -> rootPath.LookupCI on an roArray -> runtime error &hf4
        # ("Member function not found ... in roArray") and the channel dies.
        # Wrap it so every client sees the Jellyfin shape.
        j = {"Items": j, "TotalRecordCount": len(j)}
        changed = True
    else:
        changed = False
    if _fix_series(j, path, auth):
        changed = True
    if _fix_series_batch(j, path, auth):
        changed = True
    if _inject_latest_excludes(j, path, auth):
        changed = True
    if _fix_view_ar(j):
        changed = True
    for _it in (j.get("Items") or []) if isinstance(j, dict) else []:
        if _fix_view_ar(_it):
            changed = True
    if _fix_tv_subtitles(j, path, ua):
        changed = True
    caps = _caps_from_body(req_body)
    if caps:
        _caps_store(auth, caps)
    else:
        caps = _caps_get(auth)
    hint_m = re.search(r"(?i)/items/([0-9a-f]{32})(?:/|\?|$)", path.split("?")[0])
    item_hint = hint_m.group(1) if hint_m else None
    if item_hint and path.split("?")[0].lower().endswith("/playbackinfo"):
        _prime_item_orig(path, item_hint, auth, ua)
    if _fix_media_sources(j, ua, auth, item_hint, caps=caps):
        changed = True
    for _it in (j.get("Items") or []) if isinstance(j, dict) else []:
        if _fix_media_sources(_it, ua, auth, caps=caps):
            changed = True
    if aios_enrich.hydrate_list(j, path, auth):
        changed = True
    if aios_enrich.apply_trailer_fix(j):
        changed = True
    require_h264 = _limited(ua, auth)
    if require_h264 and caps is not None and _client_class(ua, auth) == "roku":
        require_h264 = False        # the Roku profile's own video codec/size limits decide
    max_br = _bitrate_cap(ua, auth)   # per-class ceiling: see CLASS_BITRATE_CAP
    if require_h264 or max_br:
        if isinstance(j, dict):
            if _filt_obj(j, require_h264, max_br):
                changed = True
            for it in j.get("Items") or []:
                if _filt_obj(it, require_h264, max_br):
                    changed = True
        elif isinstance(j, list):
            for it in j:
                if _filt_obj(it, require_h264, max_br):
                    changed = True
    if _profile_fix_playbackinfo(j, path, ua, auth, caps):
        changed = True
    if _trim_unpinned_playbackinfo(j, path, req_body):
        changed = True
    _msid_note(j, item_hint)
    if isinstance(j, dict) and path.split("?")[0].lower().endswith("/playbackinfo"):
        _top = (j.get("MediaSources") or [None])[0]
        if isinstance(_top, dict):
            _fn = ((_top.get("aiostreams") or {}).get("filename") or _top.get("Name") or "")
            sys.stderr.write("pi-filter: pick %s%s orig=%s top=%s %s\n" % (
                item_hint[:8] if item_hint else "-",
                " pinned" if _pinned_source_id(path, req_body) else "",
                _orig_lang(j, item_hint) or "-",
                str(_top.get("Id") or "")[:8],
                str(_fn).split("\n")[0][:72]))
    if not changed:
        return data, False
    out = json.dumps(j, ensure_ascii=False, separators=(",", ":")).encode()
    if len(out) < len(data):
        out += b" " * (len(data) - len(out))
    return out, True


def _roku_image_path(path):
    """Clamp artwork dimensions for phones/TVs named Roku: the app asks for
    1920x1080 backdrops on a 720p-class box (console warns 'texture larger than
    the UI resolution'); 1280x720 is a quarter of the pixels. Only the size
    args change; the Tag and every other param pass through untouched."""
    if "/Images/" not in path:
        return path
    for name, cap in (("maxwidth", 1280), ("maxheight", 720)):
        def _sub(m, cap=cap):
            try:
                return "%s%s" % (m.group(1), min(int(m.group(2)), cap))
            except ValueError:
                return m.group(0)
        path = re.sub(r"(?i)(\b%s=)(\d+)" % name, _sub, path)
    return path


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _proxy(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else None
            hdrs = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
            auth = self.headers.get("Authorization", "")
            if self.command == "POST" and self.path.split("?")[0].lower().endswith("clientlog/document"):
                # Moonfin client crash reports / diagnostic logs (Roku posts the
                # tail saved before its last crash on the next launch). Keep the
                # body for review instead of handing it to AIOStreams.
                try:
                    d = "/home/ubuntu/moonfin-clientlog"
                    os.makedirs(d, exist_ok=True)
                    fn = os.path.join(d, time.strftime("%Y%m%d-%H%M%S") + "-clientlog.txt")
                    with open(fn, "wb") as f:
                        f.write(body or b"")
                    sys.stderr.write("pi-filter: saved clientlog %s (%d bytes)\n" % (fn, n))
                except Exception as e:
                    sys.stderr.write("pi-filter: clientlog save failed (%s)\n" % e)
                self.send_response(204)
                self.end_headers()
                return
            if self.command == "GET" and re.search(r"(?i)/items/[0-9a-f]{32}/collections$", self.path.split("?")[0]):
                # Jellyfin answers {Items:[...]} with the collections holding the
                # item. AIOStreams answers nothing, and the app then lists EVERY
                # BoxSet (limit=500, recursive) to work out membership - a slow
                # fallback on every detail page. Answer the Jellyfin shape.
                data = b'{"Items":[],"TotalRecordCount":0}'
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
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(data)
                    return
            conn = http.client.HTTPConnection(*UPSTREAM, timeout=60)
            req_path = self.path
            _vm = re.search(r"(?i)/Videos/([0-9a-f]{32})/", req_path)
            if _vm:
                _playing_note(_vm.group(1))
            if "roku" in self.headers.get("User-Agent", "").lower():
                req_path = _roku_image_path(req_path)
            if (self.command == "POST" and body
                    and req_path.split("?")[0].lower().endswith("/playbackinfo")
                    and not _pinned_source_id(req_path, body)
                    and not _is_playing((re.search(r"(?i)/Items/([0-9a-f]{32})/playbackinfo",
                                                   req_path.split("?")[0]) or [None, ""])[1])):
                # AIOStreams reuses a PlaybackInfo memo for up to 4 h (detail
                # GETs re-resolve after streamCacheTtl, 30 min): Play Next
                # could be served a list produced hours earlier while opening
                # the episode detail gave a fresh one.  "Fresh" makes the
                # PlaybackInfo apply the same freshness rule as the detail.
                try:
                    bj = json.loads(body)
                    if isinstance(bj, dict) and bj.get("Fresh") is None and bj.get("Refresh") is None:
                        bj["Fresh"] = True
                        body = json.dumps(bj).encode()
                        for k in list(hdrs):
                            if k.lower() == "content-length":
                                hdrs[k] = str(len(body))
                except Exception:
                    pass
            conn.request(self.command, req_path, body=body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            conn.close()
            if resp.status == 404 and b"No playable stream" in data:
                # A memo re-resolve dropped the mediaSourceId this stream URL
                # still names; point the client at the same release's new id.
                loc = _stream_msid_fix(self.path, self.headers.get("User-Agent", ""), auth)
                if loc:
                    sys.stderr.write("pi-filter: stream msid re-pointed (%s)\n" % loc.split("&mspmsid=")[0][-64:])
                    self.send_response(302)
                    self.send_header("Location", loc)
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            if resp.status == 200:
                data, changed = _filter(
                    data,
                    self.headers.get("User-Agent", ""),
                    self.path,
                    auth,
                    body,
                )
                if changed:
                    sys.stderr.write("pi-filter: rewrote %s\n" % self.path.split("?")[0])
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
            sys.stderr.write("pi-filter: proxy error (%s)\n" % e)
            try:
                self.send_error(502, "pi-filter upstream error")
            except Exception:
                pass

    do_GET = do_POST = do_PUT = do_DELETE = do_OPTIONS = do_HEAD = _proxy


def _selftest():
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
    # other UAs / other endpoints are untouched
    assert _fix_tv_subtitles(pi, "/jellyfin/u/t/Items/x/PlaybackInfo", "Mozilla/5.0") is False
    assert _fix_tv_subtitles(pi, "/jellyfin/u/t/Items", tizen) is False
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
    mix = {"MediaSources": [_cap_src("unk1080", "h264", "", 6, 1920), _cap_src("aac720", "h264", "aac", 2, 1280)]}
    assert _fix_media_sources(mix, "Roku/DVP-16.0 (16.0.4.853-51)", caps=pcaps) is True
    assert [s["Id"] for s in mix["MediaSources"]] == ["aac720"], [s["Id"] for s in mix["MediaSources"]]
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
    for _nm in ('Client="Moonfin for iOS"', 'Client="Moonfin for Android"',
                'Client="Moonfin for Android TV"', 'Client="Moonfin for tvOS"', 'Client="Moonfin for macOS"'):
        assert _client_class("Mozilla/5.0", _nm) == "phone", _nm
    assert _client_class("Mozilla/5.0 (Web0S; Linux/SmartTV)", "") == "webos"
    assert _client_class("Roku/DVP-9.10", "") == "roku"
    assert _client_class("Mozilla/5.0 (X11; Linux) Firefox/135.0", 'Client="Moonfin for Web"') == "browser"
    dsk = {"MediaSources": [_src("a", "h264", "dts"), _src("b", "h264", "eac3")]}
    assert _fix_media_sources(dsk, "Mozilla/5.0 (Windows NT 10.0) compatible; Moonfin/3.1.1") is True
    assert [s["Id"] for s in dsk["MediaSources"]] == ["b", "a"]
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
        waive = {"MediaSources": [_src_subs("in3", 15), _dual_src("capped4", 31)]}
        assert _fix_media_sources(waive, tizen) is True
        assert waive["MediaSources"][0]["Id"] == "capped4", [s["Id"] for s in waive["MediaSources"]]
        keepcap = {"MediaSources": [_dual_src("capped4b", 31),
                                     _dual_src("incap4", 15, br=20_000_000)]}
        assert _fix_media_sources(keepcap, tizen) is True
        assert keepcap["MediaSources"][0]["Id"] == "incap4", [s["Id"] for s in keepcap["MediaSources"]]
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
    globals()["_upstream_item_json"] = lambda prefix, iid, auth, ua: (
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
    _VIEW_IDS.update(at=time.time(), ids=["a2" + "0" * 30])
    ubody = json.dumps({"Id": "x", "Configuration": {"LatestItemsExcludes": [], "AudioLanguages": []}}).encode()
    uout, uch = _filter(ubody, "Mozilla/5.0", "/jellyfin/u/t/Users/" + "a" * 32, "")
    assert uch and b'"LatestItemsExcludes":["a2' in uout, uout[:200]
    # already-set lists and other paths are left alone
    ubody2 = json.dumps({"Id": "x", "Configuration": {"LatestItemsExcludes": ["z"]}}).encode()
    assert _filter(ubody2, "Mozilla/5.0", "/jellyfin/u/t/Users/" + "a" * 32, "")[1] is False
    _VIEW_IDS.update(at=0.0, ids=[])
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
    # AAC 5.1 plays on the Roku (player downmixes) even though its profile caps aac at 2
    assert _source_playable(_unk("a51", "h264", 1920, "aac", 6), pcaps, "roku") is True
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
    assert (_src_rank(_udual, "tizen", "ja", False)
            > _src_rank(_esub, "tizen", "ja", False))
    assert (_src_rank(_anime_src("d", ["jpn", "eng"], [("eng", "subrip")]), "tizen", "ja", True)
            > _src_rank(_anime_src("s", ["jpn"], [("eng", "subrip")]), "tizen", "ja", True)
            > _src_rank(_anime_src("ds", ["eng"], [("eng", "subrip")]), "tizen", "ja", True)
            > _src_rank(_anime_src("dn", ["eng"], []), "tizen", "ja", True)
            > _src_rank(_anime_src("n", ["jpn"], []), "tizen", "ja", True))
    # resolution still beats the dual-audio bonus inside the compliant band
    assert (_src_rank(_anime_src("s1080", ["jpn"], [("eng", "subrip")], w=1920), "tizen", "ja", True)
            > _src_rank(_anime_src("d720", ["jpn", "eng"], [("eng", "subrip")], w=1280), "tizen", "ja", True))
    # TMDB miss: a subbed original is not a foreign dub — the 1080p sub must
    # beat a 540p English dub instead of being demoted under it
    assert (_src_rank(_anime_src("sub1080", ["jpn"], [("eng", "subrip")], w=1920), "tizen", None, True)
            > _src_rank(_anime_src("dub540", ["eng"], [("eng", "subrip")], w=960), "tizen", None, True))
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
    assert _group_of("Bluey.2018.S01E08.1080p.BluRay.h264-REACTANT") == "REACTANT"
    assert _group_of("no.group.here") == ""
    _t_groups, _t_at = _TRUST["groups"], _TRUST["at"]
    _TRUST["groups"], _TRUST["at"] = {"Kitsune"}, time.time()
    try:
        gs = _anime_src("grp", ["eng"], [])
        gs["aiostreams"]["releaseGroup"] = "Kitsune"
        assert _group_bonus(gs) == 2
        gs["aiostreams"]["releaseGroup"] = "NoSuchGroup"
        assert _group_bonus(gs) == 0
    finally:
        _TRUST["groups"], _TRUST["at"] = _t_groups, _t_at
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
        assert [s["Id"] for s in an["MediaSources"]] == ["d", "s", "dn", "n"], [s["Id"] for s in an["MediaSources"]]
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
    assert _MSID_SEEN.get("1" * 32) == ("d" * 32, "Show.S01E06.DUAL.mkv", "relhash")
    assert _msid_match([_other, _new], "Show.S01E06.DUAL.mkv", "relhash") == "2" * 32
    assert _msid_match([_other], "Show.S01E06.DUAL.mkv", "relhash") is None
    assert _msid_match([_new], "", "relhash") == "2" * 32      # release hash wins
    print("selftest ok")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _selftest()
        sys.exit(0)
    ThreadingHTTPServer.daemon_threads = True
    srv = ThreadingHTTPServer(("127.0.0.1", 3001), Handler)
    sys.stderr.write("pi-filter: listening on 127.0.0.1:3001\n")
    srv.serve_forever()
