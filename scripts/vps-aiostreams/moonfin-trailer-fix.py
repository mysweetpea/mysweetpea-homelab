#!/usr/bin/env python3
"""Build Moonfin's trailer fix map.

Moonfin's trailer preview resolves the first YouTube link in RemoteTrailers
with two innertube clients (VISIONOS, then ANDROID) and only accepts a stream
when the answer carries an HLS/DASH manifest or a muxed (audio+video) format.
Many TMDB trailers fail that: VISIONOS refuses kids/family uploads ("This video
is not available") and ANDROID then answers with adaptive-only formats, so the
preview silently shows nothing. Items with no RemoteTrailers at all behave the
same way.

This script checks every catalog trailer the way the client does, and for the
ones that fail (or are missing) searches YouTube for the title's trailer and
picks the first result the client can actually play. Output: {itemId: url}.

Runs from a residential IP: YouTube answers datacenter IPs with
"Sign in to confirm you're not a bot".
"""
import json
import re
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

SRC = "/tmp/sv/src/services/youtubeTrailer.js"
ITEMS = sys.argv[1] if len(sys.argv) > 1 else "/home/mysweetpea/.hermes/cache/scratch/trailer_items.json"
OUT = sys.argv[2] if len(sys.argv) > 2 else "/home/mysweetpea/.hermes/cache/scratch/trailer_fix.json"
UA = "Mozilla/5.0 (SMART-TV; LINUX; Tizen 4.0) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 TV Safari/537.36"

src = open(SRC).read()
m = re.search(r"apiKey:\s*'([^']+)'", src)
API_KEY = m.group(1) if m else ""
CLIENTS = [
    {"name": "VISIONOS", "version": "1.02", "needsVisitor": True,
     "extra": {"deviceMake": "Apple", "deviceModel": "RealityDevice17,1", "osName": "visionOS", "osVersion": "26.5.23O471"}},
    {"name": "ANDROID", "version": "20.10.41", "apiKey": API_KEY, "platform": "MOBILE",
     "extra": {"deviceMake": "Google", "deviceModel": "Pixel 5", "osName": "Android", "osVersion": "11", "androidSdkVersion": "30"}},
]


def _post(url, payload):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "text/plain;charset=UTF-8", "Accept": "*/*", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=9) as r:
            return json.loads(r.read())
    except Exception:
        return None


def _stream_usable(data):
    """Mirror extractInnertubeStream: hls/dash manifest or a muxed format."""
    if not data:
        return False
    if (data.get("playabilityStatus") or {}).get("status") != "OK":
        return False
    sd = data.get("streamingData") or {}
    if sd.get("hlsManifestUrl") or sd.get("dashManifestUrl"):
        return True
    for f in sd.get("formats") or []:
        mime = (f.get("mimeType") or "").lower()
        if f.get("url") and ("mp4a" in mime or "opus" in mime or "vorbis" in mime or "audio" in mime):
            return True
    return False


_visitor = [""]
_visitor_lock = threading.Lock()


def _player(video_id, client, visitor=""):
    ctx = {"clientName": client["name"], "clientVersion": client["version"], "hl": "en", "gl": "US"}
    ctx.update(client.get("extra") or {})
    if client.get("platform"):
        ctx["platform"] = client["platform"]
    if visitor:
        ctx["visitorData"] = visitor
    key = ("key=%s&" % client["apiKey"]) if client.get("apiKey") else ""
    return _post("https://www.youtube.com/youtubei/v1/player?%sprettyPrint=false" % key,
                 {"videoId": video_id, "context": {"client": ctx}, "contentCheckOk": True, "racyCheckOk": True})


def _resolvable(video_id):
    """True when the app's two-client hunt would return a playable stream."""
    for client in CLIENTS:
        if client.get("needsVisitor"):
            with _visitor_lock:
                sent = _visitor[0]
            data = _player(video_id, client, sent)
            if not _stream_usable(data):
                fresh = (data or {}).get("responseContext", {}).get("visitorData") if isinstance(data, dict) else None
                if fresh and fresh != sent:
                    with _visitor_lock:
                        _visitor[0] = fresh
                    data = _player(video_id, client, fresh)
            if _stream_usable(data):
                return True
        else:
            if _stream_usable(_player(video_id, client)):
                return True
    return False


def _search_ids(query, limit=6):
    data = _post("https://www.youtube.com/youtubei/v1/search?prettyPrint=false", {
        "context": {"client": {"clientName": "WEB", "clientVersion": "2.20260101.00.00", "hl": "en", "gl": "US"}},
        "query": query, "params": "EgIQAQ%3D%3D",
    })
    if not data:
        return []
    ids = []

    def walk(node):
        if isinstance(node, dict):
            vr = node.get("videoRenderer")
            if isinstance(vr, dict) and isinstance(vr.get("videoId"), str):
                ids.append(vr["videoId"])
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(data)
    seen = []
    for i in ids:
        if i not in seen:
            seen.append(i)
    return seen[:limit]


_yt_cache = {}
_yt_lock = threading.Lock()


def _resolvable_cached(vid):
    with _yt_lock:
        if vid in _yt_cache:
            return _yt_cache[vid]
    r = _resolvable(vid)
    with _yt_lock:
        _yt_cache[vid] = r
    return r


def yt_id(url):
    if not url:
        return None
    m = re.search(r"(?:youtube\.com/(?:watch\?.*v=|embed/|shorts/|v/)|youtu\.be/)([A-Za-z0-9_-]{11})", url)
    return m.group(1) if m else None


def fix_item(item):
    ids = [(u, yt_id(u)) for u in item.get("trailers") or []]
    ids = [(u, i) for (u, i) in ids if i]
    for u, i in ids:
        if _resolvable_cached(i):
            # The client reads RemoteTrailers in order; only the first one matters.
            if ids and ids[0][1] == i:
                return None
            return u
    # No playable link in RemoteTrailers: search, like the Plex fallback does.
    q = " ".join(str(x) for x in (item.get("name"), item.get("year"), "trailer") if x)
    for cand in _search_ids(q):
        if _resolvable_cached(cand):
            return "https://www.youtube.com/watch?v=" + cand
    return None


def main():
    items = json.load(open(ITEMS))
    todo = sorted(items.items())
    print("items:", len(todo), "(with trailers:", sum(1 for _, v in todo if v.get("trailers")), ")")
    out = {}
    stats = {"checked": 0, "bad_first": 0, "fixed_from_list": 0, "fixed_by_search": 0, "no_fix": 0, "ok_first": 0}
    lock = threading.Lock()

    def one(pair):
        iid, item = pair
        first = item.get("trailers") or []
        first_id = yt_id(first[0]) if first else None
        first_ok = bool(first_id and _resolvable_cached(first_id))
        res = fix_item(item)
        with lock:
            stats["checked"] += 1
            if first_ok and not res:
                stats["ok_first"] += 1
            elif res and res in first:
                stats["fixed_from_list"] += 1
                out[iid] = res
            elif res:
                stats["fixed_by_search"] += 1
                out[iid] = res
            else:
                stats["no_fix"] += 1
        return None

    with ThreadPoolExecutor(max_workers=8) as ex:
        for _ in ex.map(one, todo):
            pass
    print("stats:", stats)
    print("fixes:", len(out))
    json.dump(out, open(OUT, "w"), indent=0)
    print("written", OUT)


if __name__ == "__main__":
    main()
