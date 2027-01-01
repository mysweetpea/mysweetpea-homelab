#!/usr/bin/env python3
"""Taste rows for the Moonfin home — per-user genre union rows.

Signals: resume + played items (both carry Genres). Top-2 genres become
pluginDynamic genre rows ("<Genre> for You"), spliced into the user's
homeSections AFTER 'favoriteepisodes' in their moonbase-lite user file.

- Layout base = /opt/moonbase-lite/data/defaults.json homeSections (edit that
  to change the fleet row list). moonbase-lite strips homeSections from device
  settings pushes, so the stored list is authoritative (devices adopt at boot).
- aios scopes per-user data BY TOKEN: each user needs their own login. Owner
  creds = warmer creds file; personas (when provisioned) = data/pins.json.
- pluginDynamic rows carry a serverId; with multi-server OFF (current fleet
  state) the client keeps any plugin row regardless of serverId
  (home_view_model._belongsToThisServer), so one constant works for both the
  bare and mount lanes. If multi-server is ever enabled, bare-lane clients
  still match SERVER_ID.

usage: moonfin-taste.py [--dry-run] [--selftest]
cron:  root 10 7 * * *   (after moonfin-rotate.py)
"""
import argparse
import fcntl
import hashlib
import json
import os
import pwd
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timezone

BASE = "https://aiostreams.mysweetpea.cc/jellyfin"
SERVER_ID = "https://aiostreams.mysweetpea.cc/jellyfin"
DATA = "/opt/moonbase-lite/data"
CREDS = "/root/.aiostreams-warmer-creds.json"
# shared with moonbase-lite (ubuntu); must not live in /tmp - fs.protected_regular
# blocks a root O_CREAT open of a file owned by another user in a sticky dir
_USERS_LOCK = "/opt/moonbase-lite/data/.users.lock"
_FOR_YOU_IDS = {"msp-foryou", "msp-because", "msp-deepcuts", "msp-newforme"}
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

UA = "Moonfin-Taste/1.0"
MIN_SIGNALS = 3
TOP_N = 2


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def call(path, token=None, method="GET", body=None, timeout=25):
    req = urllib.request.Request(BASE + path, method=method,
                                 headers={"User-Agent": UA})
    if token:
        req.add_header("Authorization", 'MediaBrowser Token="%s"' % token)
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, data=data, timeout=timeout) as r:
        raw_b = r.read(_MAX_RESP_BYTES + 1)
    if len(raw_b) > _MAX_RESP_BYTES:
        raise ValueError("response too large")
    raw = raw_b.decode("utf-8", "replace")
    return json.loads(raw) if raw else {}


def login(name, pw):
    for attempt in range(3):
        try:
            d = call("/Users/AuthenticateByName", method="POST",
                     body={"Username": name, "Pw": pw})
            return d.get("AccessToken") or d.get("accessToken") or ""
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt == 2:
                raise
            try:
                wait = int(exc.headers.get("Retry-After") or (4 * (attempt + 1)))
            except ValueError:
                wait = 4 * (attempt + 1)
            time.sleep(min(max(1, wait), 30))


# --- signals ---------------------------------------------------------------

def _decay(stamp, now, missing=0.7):
    """180-day half-life recency weight so recent tastes outrank stale watches."""
    if not stamp:
        return missing
    try:
        dt = datetime.fromisoformat(str(stamp).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age_days = max(0.0, (now - dt.timestamp()) / 86400.0)
        return 0.5 ** (age_days / 180.0)
    except Exception:
        return missing


def genre_counts(token, uid, now=None):
    counts = Counter()
    seen = set()
    ok = 0
    now = now or time.time()
    sources = (
        (f"/Users/{uid}/Items/Resume?Limit=50&Fields=Genres,UserData", 0.8, 0.8),
        (f"/Items?UserId={uid}&Filters=IsPlayed&Recursive=true"
         "&IncludeItemTypes=Movie,Series&SortBy=DatePlayed"
         "&SortOrder=Descending&Fields=Genres,UserData&Limit=200", 1.0, 0.5),
        (f"/Users/{uid}/Items?Filters=IsFavorite&Recursive=true"
         "&IncludeItemTypes=Movie,Series&Fields=Genres,UserData&Limit=200", 1.2, 1.0),
    )
    for path, weight, missing_decay in sources:
        try:
            items = call(path, token).get("Items") or []
            ok += 1
        except Exception as exc:
            log("signal fetch failed %s: %s" % (path.split("?")[0], exc))
            continue
        for it in items:
            if not isinstance(it, dict):
                continue
            key = it.get("SeriesId") or it.get("Id")
            if key and key in seen:
                continue
            genres = [g for g in (it.get("Genres") or []) if isinstance(g, str) and g]
            if not genres:
                continue
            if key:
                seen.add(key)
            w = weight * _decay((it.get("UserData") or {}).get("LastPlayedDate"), now, missing=missing_decay)
            for g in genres:
                counts[g] += w
    return counts, ok


# --- layout ----------------------------------------------------------------

def taste_rows(counts, genre_ids):
    rows = []
    picks = [g for g, _ in sorted(counts.items(),
                                  key=lambda kv: (-kv[1], kv[0]))][:TOP_N]
    for i, name in enumerate(picks):
        gid = genre_ids.get(name)
        if not gid:
            log("genre id missing for %r; skipped" % name)
            continue
        rows.append({"kind": "pluginDynamic", "type": "none", "enabled": True,
                     "order": 0, "serverId": SERVER_ID,
                     "pluginSource": "genres", "pluginSection": "taste_%d" % i,
                     "pluginAdditionalData": gid,
                     "pluginDisplayText": "%s for You" % name})
    return rows


def splice(base_hs, taste):
    """Base layout + taste rows after 'favoriteepisodes', orders renumbered 1..N."""
    hs = [dict(h) for h in base_hs
          if not str(h.get("pluginSection") or "").startswith("taste_")]
    if taste:
        pos = len(hs)
        for i, h in enumerate(hs):
            if h.get("type") == "favoriteepisodes":
                pos = i + 1
                break
        hs = hs[:pos] + taste + hs[pos:]
    for i, h in enumerate(hs):
        h["order"] = i + 1
    return hs


# --- user files (mirror of moonbase_lite.py: sha1(uid)[:16]) ----------------

def user_key(uid):
    return hashlib.sha1(uid.encode("utf-8")).hexdigest()[:16]


def user_path(uid):
    return os.path.join(DATA, "users", user_key(uid) + ".json")


def pick_uid(me, cfg_uuid):
    cands = [str(me.get("Id") or ""), (cfg_uuid or "").replace("-", "")]
    for c in cands:
        if c and os.path.exists(user_path(c)):
            return c
    return cands[0]


def write_user(uid, hs):
    path = user_path(uid)
    with _users_lock_fh():
        try:
            with open(path, "r", encoding="utf-8") as fh:
                doc = json.load(fh)
            if not isinstance(doc, dict):
                raise ValueError("user settings JSON is not an object")
        except FileNotFoundError:
            doc = {}
        existing = ((doc.get("global") or {}).get("homeSections") or [])
        keep_fy = [h for h in existing if isinstance(h, dict)
                   and str(h.get("pluginAdditionalData") or "") in _FOR_YOU_IDS]
        merged = list(hs)
        if keep_fy and not any(str(h.get("pluginAdditionalData") or "") in _FOR_YOU_IDS for h in merged):
            pos = next((i + 1 for i, h in enumerate(merged) if h.get("type") == "favoriteepisodes"), len(merged))
            merged = merged[:pos] + keep_fy + merged[pos:]
            for i, h in enumerate(merged):
                h["order"] = i + 1
        for scope in ("global", "desktop", "mobile", "tv"):
            if not isinstance(doc.get(scope), dict):
                doc[scope] = {}
        for scope in ("desktop", "mobile", "tv"):
            doc[scope].pop("homeSections", None)
        doc["global"]["homeSections"] = merged
        doc["schemaVersion"] = 1
        doc["lastUpdated"] = int(time.time() * 1000)
        tmp = "%s.%d.%s.tmp" % (path, os.getpid(), os.urandom(4).hex())
        try:
            with open(tmp, "x", encoding="utf-8") as f:
                json.dump(doc, f, indent=1)
                f.flush()
                os.fsync(f.fileno())
            try:
                ub = pwd.getpwnam("ubuntu")
                os.chown(tmp, ub.pw_uid, ub.pw_gid)
            except Exception:
                pass
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()

    if a.selftest:
        base = [{"kind": "builtin", "type": t, "enabled": True, "order": i}
                for i, t in enumerate(
                    ["resume", "nextup", "favoriteepisodes", "genres"], 1)]
        counts = {"Horror": 5, "Comedy": 4, "Drama": 1}
        rows = taste_rows(counts, {"Horror": "gh", "Comedy": "gc"})
        hs = splice(base, rows)
        types = [h.get("pluginSection") or h.get("type") for h in hs]
        assert types == ["resume", "nextup", "favoriteepisodes", "taste_0",
                         "taste_1", "genres"], types
        assert [h["order"] for h in hs] == [1, 2, 3, 4, 5, 6]
        assert rows[0]["pluginDisplayText"] == "Horror for You"
        assert rows[0]["pluginAdditionalData"] == "gh"
        hs2 = splice(hs, [])  # stale taste rows removed when signals gone
        assert len(hs2) == 4 and all(h.get("pluginSection") != "taste_0" for h in hs2)
        assert taste_rows({"Mystery": 9}, {}) == []  # unknown genre skipped
        print("selftest ok")
        return

    with open(CREDS, "r", encoding="utf-8") as fh:
        cf = json.load(fh)
    token = login(cf["uuid"], cf["password"])
    if not token:
        log("login failed")
        sys.exit(1)
    me = call("/Users/Me", token)
    uid = pick_uid(me, cf.get("uuid"))
    gmap = {g["Name"]: g["Id"]
            for g in call("/Genres?Limit=400", token).get("Items") or []
            if isinstance(g, dict) and g.get("Name") and g.get("Id")}
    counts, ok_fetches = genre_counts(token, uid)
    if ok_fetches == 0:
        log("all signal fetches failed; keeping existing user layout")
        sys.exit(1)
    log("user %r signals: %s" % (me.get("Name"), counts.most_common(8)))
    with open(os.path.join(DATA, "defaults.json"), "r", encoding="utf-8") as fh:
        base = (json.load(fh) or {}).get("homeSections") or []
    rows = taste_rows(counts, gmap) if sum(counts.values()) >= MIN_SIGNALS else []
    hs = splice(base, rows)
    log("taste rows: %s" % [r["pluginDisplayText"] for r in rows])
    if a.dry_run:
        for h in hs:
            print(" ", h.get("order"), h.get("type") or h.get("pluginDisplayText"))
        return
    write_user(uid, hs)
    log("wrote %s (%d sections, %d taste rows)"
        % (user_path(uid), len(hs), len(rows)))


if __name__ == "__main__":
    main()
