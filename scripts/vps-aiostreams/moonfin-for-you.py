#!/usr/bin/env python3
"""Per-member taste engine -> playlist rows for Moonfin.

Runs nightly on the VPS. For every user it builds, from that user's own watch
state, four rows and writes:

  /opt/moonbase-lite/data/users/rows-<sha1(uid)[:16]>.json   item lists
  /opt/moonbase-lite/data/users/<sha1(uid)[:16]>.json        home layout
                                                             (homeSections splice)

The moonbase-lite shim serves the rows file to the matching caller, so the
same playlist id returns a different list per member on every platform, no
client change.

Signals: played / resume / favorites -> genre + decade weights (recency decay).
Pool: the 27 genre listings (list shapes drop Genres) hydrated via ?Ids=.
No TMDB calls: features come from the server at one consistent granularity.

ponytail: genre+decade only. Add cast/keyword vectors if rows feel samey.

usage: moonfin-for-you.py [--dry-run] [--selftest]
"""

import argparse
import fcntl
import hashlib
import json
import math
import os
import pwd
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timezone

BASE = "https://aiostreams.mysweetpea.cc/jellyfin"
CREDS = "/root/.aiostreams-warmer-creds.json"
DATA = "/opt/moonbase-lite/data"
# shared with moonbase-lite (ubuntu); must not live in /tmp - fs.protected_regular
# blocks a root O_CREAT open of a file owned by another user in a sticky dir
_USERS_LOCK = "/opt/moonbase-lite/data/.users.lock"
_MAX_RESP_BYTES = 16 * 1024 * 1024

def _users_lock_fh():
    fd = os.open(_USERS_LOCK, os.O_CREAT | os.O_RDWR, 0o666)
    try:
        os.fchmod(fd, 0o666)
    except OSError:
        pass
    lf = os.fdopen(fd, "w")
    fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
    return lf

_MAX_GUNZIP_BYTES = 32 * 1024 * 1024
PINS = os.path.join(DATA, "pins.json")
ROWS_JSON = os.path.join(DATA, "rows.json")
LOG = "/var/log/moonfin-for-you.log"


def _mount_path():
    """PIN sign-in only works on the MOUNT path (config uuid + encpw); the bare
    lane answers 401 for every persona (2026-11-08: personas never got rows)."""
    try:
        with open("/opt/aiostreams/.warm-encpw", "r", encoding="utf-8") as fh:
            encpw = fh.read().strip()
        with open(CREDS, "r", encoding="utf-8") as fh:
            uuid = json.load(fh)["uuid"]
        return f"/{uuid}/{encpw}" if encpw else ""
    except Exception:
        return ""


MOUNT = _mount_path()

SID = "https://aiostreams.mysweetpea.cc/jellyfin"

ROW_SPEC = [
    ("msp-foryou", "Picked for You", 30),
    ("msp-because", "Because You Watched", 24),   # name completed with the seed title
    ("msp-deepcuts", "Deep Cuts for You", 24),
    ("msp-newforme", "New in Your Genres", 24),
]

F_ITEM = "Genres,ProductionYear,CommunityRating,UserData,Type,SeriesName,DateCreated"


def log(msg):
    # stdout only: root cron redirects >> LOG (writing both doubled every line)
    print("%s %s" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), msg), flush=True)


def http(url, token=None, method="GET", body=None, timeout=90):
    hdr = {"Accept-Encoding": "gzip"}
    if token:
        hdr["Authorization"] = 'MediaBrowser Token="%s"' % token
    data = json.dumps(body).encode() if body is not None else None
    if data:
        hdr["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdr, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(_MAX_RESP_BYTES + 1)
    if len(raw) > _MAX_RESP_BYTES:
        raise ValueError("response too large")
    if raw[:2] == b"\x1f\x8b":
        dobj = zlib.decompressobj(16 + zlib.MAX_WBITS)
        raw = dobj.decompress(raw, _MAX_GUNZIP_BYTES + 1)
        if len(raw) > _MAX_GUNZIP_BYTES or dobj.unconsumed_tail:
            raise ValueError("decompressed response too large")
    return json.loads(raw.decode("utf-8", "replace"))


def q(s):
    return urllib.parse.quote(s, safe="")


def items_of(doc):
    if isinstance(doc, list):   # /Users answers a bare array
        return doc
    return (doc or {}).get("Items") or []


def login(username, password):
    for attempt in range(3):
        try:
            d = http(BASE + MOUNT + "/Users/AuthenticateByName", method="POST",
                     body={"Username": username, "Pw": password}, timeout=30)
            return d["AccessToken"], d["User"]["Id"]
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt == 2:
                raise
            try:
                wait = int(exc.headers.get("Retry-After") or (4 * (attempt + 1)))
            except ValueError:
                wait = 4 * (attempt + 1)
            time.sleep(min(max(1, wait), 30))


# --- taste -------------------------------------------------------------------

def _to_float(val, default=0.0):
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _to_year(val):
    if isinstance(val, bool):
        return 0
    if isinstance(val, int):
        return val
    try:
        s = str(val or "").strip()
        return int(s) if s.isascii() and s.isdigit() else 0
    except Exception:
        return 0


def _decay(stamp, now, missing=1.0):
    """Played 6 months ago counts half as much as played today."""
    if not stamp:
        return missing
    try:
        dt = datetime.fromisoformat(str(stamp).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        t = dt.timestamp()
    except Exception:
        return missing
    age_days = max(0.0, (now - t) / 86400.0)
    return 0.5 ** (age_days / 180.0)


def taste_profile(played, resume, favorites, now=None):
    """-> {'genres': {g: w}, 'decades': {d: w}, 'types': {t: w}} normalized 0..1."""
    now = now or time.time()
    g, dec, types = {}, {}, {}
    seen_played_series = set()
    seen_resume_series = set()

    def add(item, weight, missing_decay=1.0):
        d = _decay(((item.get("UserData") or {}).get("LastPlayedDate")), now, missing=missing_decay)
        genres = [name for name in (item.get("Genres") or []) if isinstance(name, str) and name]
        for name in genres:
            g[name] = g.get(name, 0.0) + weight * d
        yr = _to_year(item.get("ProductionYear"))
        has_yr = 1900 < yr < 2100
        if has_yr:
            k = (yr // 10) * 10
            dec[k] = dec.get(k, 0.0) + weight * d
        itype = item.get("Type")
        if itype in ("Movie", "Series"):
            types[itype] = types.get(itype, 0.0) + weight * d
        elif itype == "Episode":
            types["Series"] = types.get("Series", 0.0) + weight * d
        return bool(genres or has_yr)

    for it in played:
        if it.get("Type") == "Episode" and it.get("SeriesId"):
            sid = it["SeriesId"]
            if sid in seen_played_series:
                continue
            if add(it, 1.0, missing_decay=0.5):
                seen_played_series.add(sid)
            continue
        add(it, 1.0, missing_decay=0.5)
    for it in resume:
        if it.get("Type") == "Episode" and it.get("SeriesId"):
            sid = it["SeriesId"]
            if sid in seen_resume_series:
                continue
            if add(it, 0.7, missing_decay=0.7):
                seen_resume_series.add(sid)
            continue
        add(it, 0.7, missing_decay=0.7)
    for it in favorites:
        add(it, 1.2, missing_decay=1.0)

    def norm(d):
        if not d:
            return {}
        top = max(d.values())
        return {k: v / top for k, v in d.items()} if top else {}

    return {"genres": norm(g), "decades": norm(dec), "types": norm(types)}


def score_item(item, taste, global_ids, played_ids):
    """Taste fit 0..1 plus decade, rating, and media-type nudges. Played excluded."""
    iid = item.get("Id")
    if not iid or iid in played_ids:
        return None
    genres = [x for x in (item.get("Genres") or []) if isinstance(x, str) and x]
    if not genres:
        return None
    gw = taste["genres"]
    vals = [gw.get(x, 0.0) for x in genres]
    mean_fit = sum(vals) / float(len(vals))
    max_fit = max(vals)
    # Blend mean and peak genre affinity so 3-genre matches aren't penalized
    # relative to single-genre titles while still rewarding overall genre fit.
    fit = 0.65 * mean_fit + 0.35 * max_fit
    if fit <= 0.0:
        return 0.0
    yr = _to_year(item.get("ProductionYear"))
    dmatch = 0.0
    if yr:
        dmatch = taste["decades"].get((yr // 10) * 10, 0.0)
    tmatch = (taste.get("types") or {}).get(item.get("Type"), 0.0)
    rating = _to_float(item.get("CommunityRating"), 0.0)
    rfac = max(0.0, min(1.0, (rating - 6.5) / 3.5)) if rating else 0.0
    return fit + 0.15 * dmatch + 0.15 * rfac + 0.05 * tmatch


def _diversify_ranked(cands, max_per_primary=4):
    """Softly spread primary genres across a row once a genre exceeds
    max_per_primary picks, so one dominant genre doesn't monopolize all slots."""
    primary_counts = {}
    head = []
    overflow = []
    for s, it in cands:
        genres = it.get("Genres") or []
        key = genres[0] if genres else ""
        cnt = primary_counts.get(key, 0)
        if key and cnt >= max_per_primary:
            overflow.append((s - 0.08 * (cnt - max_per_primary + 1), it))
        else:
            head.append((s, it))
        if key:
            primary_counts[key] = cnt + 1
    overflow.sort(key=lambda p: p[0], reverse=True)
    return head + overflow


def jaccard(a, b):
    a, b = set(a or []), set(b or [])
    return len(a & b) / float(len(a | b)) if (a or b) else 0.0


def build_rows(taste, pool, played_ids, seed_item, global_ids, new_ids, limit_map):
    """-> [{'id','name','items'}] in ROW_SPEC order, deduped across rows."""
    used = set()
    sizes = dict(limit_map)
    rows = []

    scored = []
    score_map = {}
    for it in pool:
        s = score_item(it, taste, global_ids, played_ids)
        if s is not None and s > 0.0:
            scored.append((s, it))
            score_map[it["Id"]] = s
    scored.sort(key=lambda p: p[0], reverse=True)

    def take(cands, rid, name, cap):
        out = []
        for _, it in cands:
            iid = it.get("Id")
            if not iid or iid in used or iid in played_ids:
                continue
            used.add(iid)
            out.append(iid)
            if len(out) >= cap:
                break
        if out:
            rows.append({"id": rid, "name": name, "items": out})
        return out

    # 1. Picked for You - taste ranking with movie/series interleave + genre diversity
    movies = [(s, i) for s, i in scored if i.get("Type") == "Movie"]
    series = [(s, i) for s, i in scored if i.get("Type") == "Series"]
    mixed = []
    for a, b in zip(movies, series, strict=False):
        mixed += [a, b]
    mixed += movies[len(series):] + series[len(movies):]
    # Reserve New Releases for the New-for-Me row instead of spending them here.
    mixed = _diversify_ranked([p for p in mixed if p[1].get("Id") not in new_ids])
    take(mixed, "msp-foryou", "Picked for You", sizes["msp-foryou"])

    # 2. Because You Watched <seed> - nearest neighbours of the latest finish
    if seed_item:
        sg = seed_item.get("Genres") or []
        seed_exclude = {x for x in (seed_item.get("Id"), seed_item.get("SeriesId")) if x}
        near = [p for p in sorted(
            ((jaccard(sg, it.get("Genres")), it) for it in pool if it.get("Id") not in seed_exclude),
            key=lambda p: (p[0], score_map.get(p[1].get("Id"), 0.0), _to_float(p[1].get("CommunityRating"))),
            reverse=True) if p[0] > 0 and p[1].get("Id") not in new_ids]
        name = "Because You Watched %s" % (seed_item.get("SeriesName") or seed_item.get("Name") or "It")
        take(near, "msp-because", name, sizes["msp-because"])

    # 3. Deep Cuts - good taste fit that the rotation rows never surface
    deep = [(s, i) for s, i in scored
            if i.get("Id") not in global_ids
            and _to_float(i.get("CommunityRating")) >= 7.0]
    take(deep, "msp-deepcuts", "Deep Cuts for You", sizes["msp-deepcuts"])

    # 4. New in Your Genres - recent releases that match taste (top up with
    # recent-year pool items if the global new-releases row is thin in user genres)
    fresh = []
    fresh_ids = set()
    for it in pool:
        if it.get("Id") in new_ids:
            s = score_item(it, taste, global_ids, played_ids) or 0.0
            if s > 0.0:
                fresh.append((s, it))
                fresh_ids.add(it["Id"])
    fresh.sort(key=lambda p: (_to_year(p[1].get("ProductionYear")), p[0]), reverse=True)
    if len(fresh) < sizes["msp-newforme"]:
        recent_floor = datetime.now(timezone.utc).year - 1
        extra_fresh = [
            (s, it) for s, it in scored
            if it.get("Id") not in fresh_ids and _to_year(it.get("ProductionYear")) >= recent_floor
        ]
        extra_fresh.sort(key=lambda p: (_to_year(p[1].get("ProductionYear")), p[0]), reverse=True)
        fresh.extend(extra_fresh)
    take(fresh, "msp-newforme", "New in Your Genres", sizes["msp-newforme"])

    return rows


# --- data --------------------------------------------------------------------

def fetch_user_state(token, uid):
    played = items_of(http("%s/Users/%s/Items?Filters=IsPlayed&Recursive=true"
                           "&IncludeItemTypes=Movie,Series,Episode&SortBy=DatePlayed"
                           "&SortOrder=Descending&Limit=400&Fields=%s"
                           % (BASE, uid, q(F_ITEM)), token))
    resume = items_of(http("%s/UserItems/Resume?MediaTypes=Video&Limit=60&Fields=%s"
                           % (BASE, q(F_ITEM)), token))
    favs = items_of(http("%s/Users/%s/Items?Filters=IsFavorite&Recursive=true"
                         "&IncludeItemTypes=Movie,Series&Limit=200&Fields=%s"
                         % (BASE, uid, q(F_ITEM)), token))
    return played, resume, favs


def build_pool(token, uid, taste, extra_ids=()):
    """Loved-genre listings + the rotation rows -> ids, hydrated in batches.

    Listing shapes drop Genres; the ?Ids= batch shape carries them, so the
    listing is only used to discover ids (and to tag deep-cut candidates).
    ponytail: 6 genre queries (each ~2-4s on the single-threaded app). Widen if
    members complain the pool feels small.
    """
    wanted = [g for g in sorted(taste["genres"], key=taste["genres"].get,
                                reverse=True)[:6] if taste["genres"].get(g, 0) > 0]
    genres = [g for g in items_of(http(
        "%s/Genres?UserId=%s&Limit=40&IncludeItemTypes=Movie,Series&Fields=ItemCounts"
        % (BASE, uid), token)) if (g.get("Name") in wanted)]
    ids = [i for i in extra_ids if isinstance(i, str)]
    tag = {}
    for g in genres:
        gid, gname = g.get("Id"), g.get("Name")
        if not gid or not gname:
            continue
        try:
            doc = http("%s/Users/%s/Items?GenreIds=%s&Recursive=true"
                       "&IncludeItemTypes=Movie,Series&Limit=100&Fields=%s"
                       % (BASE, uid, q(gid), q(F_ITEM)), token)
        except Exception as exc:
            log("    genre %s failed: %s" % (gname, type(exc).__name__))
            continue
        for it in items_of(doc):
            iid = it.get("Id")
            if not iid:
                continue
            if iid not in tag:
                tag[iid] = set()
                ids.append(iid)
            tag[iid].add(gname)
    pool, seen = [], set()
    for x in range(0, len(ids), 100):
        chunk = ids[x:x + 100]
        try:
            doc = http("%s/Items?Ids=%s&Fields=%s"
                       % (BASE, ",".join(q(i) for i in chunk), q(F_ITEM)), token)
        except Exception as exc:
            log("    hydrate batch failed: %s" % type(exc).__name__)
            continue
        for it in items_of(doc):
            iid = it.get("Id")
            if not iid or iid in seen:
                continue
            seen.add(iid)
            if not it.get("Genres"):
                it["Genres"] = sorted(tag.get(iid) or [])
            pool.append(it)
    return pool


def global_row_ids():
    try:
        with open(ROWS_JSON, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except Exception:
        return set(), set()
    rows = doc.get("rows") if isinstance(doc, dict) and isinstance(doc.get("rows"), list) else []
    all_ids = {i for r in rows if isinstance(r, dict) for i in (r.get("items") or []) if isinstance(i, str)}
    new_ids = {i for r in rows if isinstance(r, dict) and r.get("id") == "msp-newreleases"
               for i in (r.get("items") or []) if isinstance(i, str)}
    return all_ids, new_ids


# --- layout ------------------------------------------------------------------

def user_key(uid):
    return hashlib.sha1(uid.encode("utf-8")).hexdigest()[:16]


def settings_path(uid):
    return os.path.join(DATA, "users", user_key(uid) + ".json")


def rows_path(uid):
    return os.path.join(DATA, "users", "rows-" + user_key(uid) + ".json")


def splice_home(base_hs, rows):
    """Insert our rows after 'favoriteepisodes' (where the old taste rows sat)."""
    ours = {"msp-foryou", "msp-because", "msp-deepcuts", "msp-newforme"}
    hs = [dict(h) for h in base_hs
          if str(h.get("pluginSection") or "") not in ("taste_0", "taste_1")
          and str(h.get("pluginAdditionalData") or "") not in ours]
    add = [{"kind": "pluginDynamic", "type": "none", "enabled": True,
            "serverId": SID, "pluginSource": "playlists",
            "pluginSection": "playlist", "pluginAdditionalData": r["id"],
            "pluginDisplayText": r["name"]} for r in rows]
    pos = len(hs)
    for i, h in enumerate(hs):
        if h.get("type") == "favoriteepisodes":
            pos = i + 1
            break
    hs = hs[:pos] + add + hs[pos:]
    for i, h in enumerate(hs):
        h["order"] = i + 1
    return hs


def _chown(path):
    try:
        ub = pwd.getpwnam("ubuntu")
        os.chown(path, ub.pw_uid, ub.pw_gid)
    except Exception:
        pass


def _atomic(path, doc):
    tmp = "%s.%d.%s.tmp" % (path, os.getpid(), os.urandom(4).hex())
    try:
        with open(tmp, "x", encoding="utf-8") as f:
            json.dump(doc, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        _chown(tmp)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _purge_playlist_cache(cache_dir="/var/cache/nginx/aios_api"):
    removed = 0
    if not os.path.isdir(cache_dir):
        return 0
    for root, _, files in os.walk(cache_dir):
        for fn in files:
            fp = os.path.join(root, fn)
            try:
                with open(fp, "rb") as fh:
                    head = fh.read(8192)
                if b"Playlists/" in head:
                    os.remove(fp)
                    removed += 1
            except OSError:
                pass
    return removed


def write_rows(uid, rows):
    _atomic(rows_path(uid), {"generated": int(time.time()), "rows": rows})


def write_layout(uid, rows):
    path = settings_path(uid)
    with _users_lock_fh():
        try:
            with open(path, "r", encoding="utf-8") as fh:
                doc = json.load(fh)
            if not isinstance(doc, dict):
                raise ValueError("user settings JSON is not an object")
        except FileNotFoundError:
            doc = {}
        # The fleet layout (moonfin-rotate.py -> defaults.json) is authoritative:
        # it carries the current rotating row ids, which change shape between
        # releases. Fall back to the user's own copy only if defaults is missing.
        fleet = []
        try:
            with open(os.path.join(DATA, "defaults.json"), "r", encoding="utf-8") as fh:
                d_doc = json.load(fh)
            fleet = d_doc.get("homeSections") if isinstance(d_doc, dict) and isinstance(d_doc.get("homeSections"), list) else []
        except Exception:
            fleet = []
        base = fleet or ((doc.get("global") or {}).get("homeSections") or [])
        for scope in ("global", "desktop", "mobile", "tv"):
            if not isinstance(doc.get(scope), dict):
                doc[scope] = {}
        for scope in ("desktop", "mobile", "tv"):
            doc[scope].pop("homeSections", None)
        doc["global"]["homeSections"] = splice_home(base, rows)
        doc["schemaVersion"] = 1
        doc["lastUpdated"] = int(time.time() * 1000)
        _atomic(path, doc)


# --- main --------------------------------------------------------------------

def run(dry_run=False):
    global MOUNT
    MOUNT = _mount_path()
    if not MOUNT:
        log("WARN: mount path unavailable - persona logins will likely 401")
    with open(CREDS, "r", encoding="utf-8") as fh:
        creds = json.load(fh)
    owner_user = creds.get("uuid") or creds.get("config_uuid")
    owner_pw = creds.get("password")
    owntok, owner_uid = login(owner_user, owner_pw)
    pins = {}
    try:
        with open(PINS, "r", encoding="utf-8") as fh:
            pins = json.load(fh)
        if not isinstance(pins, dict):
            pins = {}
    except Exception:
        pass
    users = items_of(http(BASE + "/Users", owntok))
    gids, newids = global_row_ids()
    log("run start: %d users, pool rows global=%d news=%d, dry=%s"
        % (len(users), len(gids), len(newids), dry_run))

    for u in users:
        uid, name = u.get("Id"), (u.get("Name") or "")
        if not uid:
            continue
        try:
            if uid == owner_uid:
                token = owntok
            else:
                if not name:
                    log("  %-18s skip: empty name" % uid[:8])
                    continue
                entry = next((v for k, v in pins.items()
                              if isinstance(v, dict) and (
                                  (v.get("name") or "").lower() == name.lower() or
                                  k.lower() == name.lower())), None)
                pin = entry.get("pin") if entry else None
                if not pin:
                    log("  %-18s skip: no pin on file" % name)
                    continue
                time.sleep(0.3)
                token, _ = login(name, pin)
            played, resume, favs = fetch_user_state(token, uid)
            if not (played or resume or favs):
                # Confirmed empty (not a fetch failure): clear stale personal rows
                # and fall back to the fleet layout instead of leaving old ones.
                log("  %-18s no watch history: clearing personal rows (fleet layout)" % name)
                if not dry_run:
                    write_rows(uid, [])
                    write_layout(uid, [])
                continue
            taste = taste_profile(played, resume, favs)
            pool = build_pool(token, uid, taste, gids)
            played_ids = set()
            for src in (played, resume):
                for i in src:
                    if isinstance(i, dict):
                        if i.get("Id"):
                            played_ids.add(i["Id"])
                        if i.get("SeriesId"):
                            played_ids.add(i["SeriesId"])
            seed = (
                next((i for i in played if i.get("Genres")), None)
                or next((i for i in resume if i.get("Genres")), None)
                or next((i for i in favs if i.get("Genres")), None)
            )
            limits = {rid: cap for rid, _, cap in ROW_SPEC}
            rows = build_rows(taste, pool, played_ids, seed, gids, newids, limits)
            log("  %-18s taste=%s pool=%d rows=%s" % (
                name, ",".join(sorted(taste["genres"], key=taste["genres"].get,
                                      reverse=True)[:4]) or "-",
                len(pool), [(r["id"], len(r["items"])) for r in rows]))
            if dry_run:
                continue
            write_rows(uid, rows)
            write_layout(uid, rows)
        except Exception as exc:
            log("  %-18s FAILED: %s: %s" % (name, type(exc).__name__, exc))
    # Drop the nginx row micro-cache (aios_api, 3600s per device) so members see
    # today's rows on their next launch instead of yesterday's cached bodies.
    if not dry_run:
        try:
            log("row cache purge: %d playlist entries" % _purge_playlist_cache())
        except Exception as exc:
            log("row cache purge skipped: %s" % exc)
    log("run done")


# --- selftest ----------------------------------------------------------------

def _selftest():
    now = time.time()
    today = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    played = [{"Name": "Alien", "Type": "Movie", "Genres": ["Horror", "Science Fiction"],
               "ProductionYear": 1979, "UserData": {"LastPlayedDate": today}},
              {"Name": "Aliens", "Type": "Movie", "Genres": ["Horror", "Science Fiction"],
               "ProductionYear": 1986, "UserData": {"LastPlayedDate": today}}]
    taste = taste_profile(played, [], [])
    assert taste["genres"]["Horror"] == 1.0, taste
    assert taste["decades"][1970] == 1.0

    pool = [
        {"Id": "h1", "Type": "Movie", "Genres": ["Horror"], "ProductionYear": 1980,
         "CommunityRating": 8.1},
        {"Id": "r1", "Type": "Movie", "Genres": ["Romance"], "ProductionYear": 1980,
         "CommunityRating": 8.1},
        {"Id": "p1", "Type": "Movie", "Genres": ["Horror"], "ProductionYear": 1980,
         "CommunityRating": 8.1},   # already played
        {"Id": "d1", "Type": "Series", "Genres": ["Horror", "Thriller"],
         "ProductionYear": 1981, "CommunityRating": 7.4},
        {"Id": "d2", "Type": "Series", "Genres": ["Horror"], "ProductionYear": 1985,
         "CommunityRating": 7.9},
        {"Id": "n1", "Type": "Movie", "Genres": ["Horror"], "ProductionYear": 2026,
         "CommunityRating": 6.9},
    ]
    seed = {"Name": "Alien", "Genres": ["Horror", "Science Fiction"]}
    limits = {rid: 1 for rid, _, _ in ROW_SPEC}   # one item each: forces the split
    rows = build_rows(taste, pool, {"p1"}, seed, {"h1"}, {"n1"}, limits)
    by_id = {r["id"]: r for r in rows}
    seen = [i for r in rows for i in r["items"]]
    assert "p1" not in seen, "played items must never appear: %s" % seen
    assert len(seen) == len(set(seen)), "rows must not repeat items: %s" % seen
    assert by_id["msp-foryou"]["items"][0] == "h1", by_id["msp-foryou"]
    assert by_id["msp-because"]["name"] == "Because You Watched Alien"
    # Episodes label the series, not the episode ("Food Truck" -> We Bare Bears)
    ep_seed = {"Name": "Food Truck", "SeriesName": "We Bare Bears", "Type": "Episode",
               "Genres": ["Horror", "Science Fiction"]}
    ep_rows = {r["id"]: r for r in build_rows(taste, pool, {"p1"}, ep_seed,
                                              {"h1"}, {"n1"}, limits)}
    assert ep_rows["msp-because"]["name"] == "Because You Watched We Bare Bears", ep_rows["msp-because"]
    # because-row only carries shared-genre neighbours, never the romance odd-one-out
    assert "r1" not in by_id["msp-because"]["items"], by_id["msp-because"]
    assert by_id["msp-newforme"]["items"] == ["n1"], by_id["msp-newforme"]
    hs = splice_home([{"type": "resume", "order": 1},
                      {"type": "favoriteepisodes", "order": 2},
                      {"type": "genres", "order": 3},
                      {"type": "pluginDynamic", "pluginSection": "taste_0"}], rows)
    kinds = [h.get("pluginAdditionalData") or h.get("pluginSection") or h.get("type")
             for h in hs]
    assert "taste_0" not in kinds, "old taste rows must be stripped: %s" % kinds
    assert kinds[:2] == ["resume", "favoriteepisodes"], kinds
    assert [h["order"] for h in hs] == list(range(1, len(hs) + 1)), hs

    # Episode with empty metadata must not suppress a later episode of the same series
    ep_taste = taste_profile([
        {"Type": "Episode", "SeriesId": "s1", "Genres": []},
        {"Type": "Episode", "SeriesId": "s1", "Genres": ["Comedy"], "ProductionYear": 2024},
    ], [], [], now=now)
    assert ep_taste["genres"].get("Comedy") == 1.0, ep_taste

    # Seed item is excluded from msp-because even if unplayed (e.g. chosen from favorites)
    fav_seed = {"Id": "d1", "Name": "Dark Show", "Genres": ["Horror", "Thriller"]}
    fav_rows = {r["id"]: r for r in build_rows(taste, pool, {"p1"}, fav_seed, {"h1"}, {"n1"}, limits)}
    assert "d1" not in fav_rows["msp-because"]["items"], fav_rows["msp-because"]

    print("selftest OK: %d rows, %d items, layout splice correct" %
          (len(rows), len(seen)))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        _selftest()
    else:
        run(dry_run=a.dry_run)
