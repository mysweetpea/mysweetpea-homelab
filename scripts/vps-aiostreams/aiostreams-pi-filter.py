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
import http.client
import json
import os
import re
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
        if st.get("Type") == "Video":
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
        capped = [s for s in keep if (s.get("Bitrate") or 0) <= max_bitrate]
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
    if ROKU.search(ua):
        return True
    if MOONFIN_PHONE.search(auth or ""):
        return True
    return bool(BROWSER.search(ua)) and not NATIVE.search(ua)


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
#   roku    Roku: AAC/MP3/AC3/EAC3/Opus/Vorbis, no DTS/TrueHD
#   phone   Moonfin iOS/Android: AAC/AC3/EAC3/MP3/Opus/Vorbis, no DTS/TrueHD, no FLAC-in-video
#   browser Moonfin web <video>: AAC/MP3/Opus/Vorbis/FLAC (no AC3/EAC3/DTS)
AUDIO_OK = {
    "tizen":   {"aac", "mp3", "ac3", "eac3", "opus", "vorbis", "pcm", "pcm_s16le", "wav"},
    "webos":   {"aac", "mp3", "ac3", "eac3", "opus", "vorbis", "pcm", "pcm_s16le", "wav"},
    "roku":    {"aac", "mp3", "ac3", "eac3", "opus", "vorbis", "pcm", "pcm_s16le", "wav"},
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
_ORIG_MISS_TTL = 600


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
            with urllib.request.urlopen(u, timeout=2) as r:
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
    audio = [s for s in (ms.get("MediaStreams") or []) if s.get("Type") == "Audio"]
    if not audio:
        return None
    return next((s for s in audio if s.get("Index") == ms.get("DefaultAudioStreamIndex")), None) or audio[0]


def _lang_tier(dflt, orig_lang=None, prefer_eng=False):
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
    # English-default sources; an all-Japanese anime list must not reorder.
    return 0 if prefer_eng else 2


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


def _src_rank(ms, cls, orig_lang=None, prefer_eng=False):
    """Sort rank for a MediaSource on a client class; None = not direct-playable."""
    streams = ms.get("MediaStreams") or []
    if cls == "tizen":
        nsub = sum(1 for s in streams if isinstance(s, dict) and s.get("Type") == "Subtitle")
        if nsub > TIZEN_MAX_TEXT_TRACKS:
            return None
    video = next((s for s in streams if s.get("Type") == "Video"), None) or {}
    dflt = _default_audio(ms)
    acodec = str((dflt or {}).get("Codec") or "").strip().lower()
    if acodec and acodec not in AUDIO_OK.get(cls, set()):
        return None
    vcodec = str(video.get("Codec") or "").strip().lower()
    if vcodec and vcodec not in VIDEO_OK:
        return None
    vr = str(video.get("VideoRangeType") or video.get("VideoRange") or "").upper()
    if cls in DV_DROP and ("DOVI" in vr or "DOLBY" in vr) and "SDR" not in vr and "HDR" not in vr:
        return None                                  # DV-only (profile 5) on a set with no decoder
    w = video.get("Width") or 0
    rank = 30 if w >= 3800 else 20 if w >= 1900 else 10 if w >= 1260 else 0
    if acodec in ("eac3", "ac3"):
        rank += 4
    elif acodec in ("aac", "mp3", "opus", "vorbis"):
        rank += 3
    elif acodec in ("pcm", "pcm_s16le", "wav", "flac"):
        rank += 2
    elif not acodec:
        rank += 1                                    # unknown codec: playable last, before nothing
    return _lang_tier(dflt, orig_lang, prefer_eng) * 1000 + rank


def _fix_media_sources(j, ua, auth="", item_hint=None):
    if not isinstance(j, dict):
        return False
    cls = _client_class(ua, auth)
    ms = j.get("MediaSources")
    if not isinstance(ms, list) or len(ms) < 2 or not all(isinstance(s, dict) for s in ms):
        return False
    langs = [_norm_lang((_default_audio(s) or {}).get("Language")) for s in ms]
    prefer_eng = "en" in langs
    orig = _orig_lang(j, item_hint) if any(l and l != "en" for l in langs) else None
    if not cls:
        # Native desktop: no capability filtering, but a foreign-default release
        # should still not be version [0] just because the engine sorted it there.
        tiers = [_lang_tier(_default_audio(s), orig, prefer_eng) for s in ms]
        if len(set(tiers)) < 2:
            return False
        keep = [s for _, s in sorted(enumerate(ms), key=lambda t: (-tiers[t[0]], t[0]))]
        if keep == ms:
            return False
        j["MediaSources"] = keep
        if isinstance(j.get("MediaSourceCount"), int):
            j["MediaSourceCount"] = len(keep)
        return True
    good = [(_src_rank(s, cls, orig, prefer_eng), i, s) for i, s in enumerate(ms)]
    good = [(r, i, s) for r, i, s in good if r is not None]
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


def _trim_unpinned_playbackinfo(j, path, req_body=None):
    """PlaybackInfo without a MediaSourceId returns only the ranked [0].

    Moonfin Smart-TV scores the list client-side when it plays from a row or
    Next Up (no MediaSourceId): EAC3 beats AC3, width beats language, so it was
    overriding the server ranking (e.g. picking a 31-subtitle Tizen-poison
    release pi-filter had demoted, or the French-default FW release). Returning
    one source makes every platform start what the server ranked first; an
    explicit MediaSourceId from the detail version picker is left untouched.
    """
    if not isinstance(j, dict):
        return False
    if not path.split("?")[0].lower().endswith("/playbackinfo"):
        return False
    ms = j.get("MediaSources")
    if not isinstance(ms, list) or len(ms) < 2:
        return False
    if _pinned_source_id(path, req_body):
        return False
    j["MediaSources"] = ms[:1]
    if isinstance(j.get("MediaSourceCount"), int):
        j["MediaSourceCount"] = 1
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
    hint_m = re.search(r"(?i)/items/([0-9a-f]{32})(?:/|\?|$)", path.split("?")[0])
    item_hint = hint_m.group(1) if hint_m else None
    if _fix_media_sources(j, ua, auth, item_hint):
        changed = True
    for _it in (j.get("Items") or []) if isinstance(j, dict) else []:
        if _fix_media_sources(_it, ua, auth):
            changed = True
    if aios_enrich.hydrate_list(j, path, auth):
        changed = True
    if aios_enrich.apply_trailer_fix(j):
        changed = True
    require_h264 = _limited(ua, auth)
    max_br = BITRATE_CAP          # every client: see (3) in the header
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
    if _trim_unpinned_playbackinfo(j, path, req_body):
        changed = True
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
            if "roku" in self.headers.get("User-Agent", "").lower():
                req_path = _roku_image_path(req_path)
            conn.request(self.command, req_path, body=body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            conn.close()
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
    roku = {"MediaSources": [_src("dts", "h264", "dts"), _src("eac3", "h264", "eac3"), _src("sd", "h264", "eac3", 1280)]}
    assert _fix_media_sources(roku, "Roku/DVP-9.10 (059.10E04111A)") is True
    assert [s["Id"] for s in roku["MediaSources"]] == ["eac3", "sd"]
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
    assert _fix_media_sources(dsk, "Mozilla/5.0 (Windows NT 10.0) compatible; Moonfin/3.1.1") is False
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
    print("selftest ok")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _selftest()
        sys.exit(0)
    ThreadingHTTPServer.daemon_threads = True
    srv = ThreadingHTTPServer(("127.0.0.1", 3001), Handler)
    sys.stderr.write("pi-filter: listening on 127.0.0.1:3001\n")
    srv.serve_forever()
