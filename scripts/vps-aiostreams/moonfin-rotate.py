#!/usr/bin/env python3
"""Daily home content rows for Moonfin (synthetic playlist engine) + layout refresh.

Home content rows are served through the moonbase-lite shim as synthetic
playlists: nginx routes /Playlists/{id}/Items to the shim (moonbase_lite.py),
and the client renders one titled row per playlist via pluginDynamic entries in
homeSections. This script rebuilds, every day (rotating rows change
per 14-day bucket):

  1. /opt/moonbase-lite/data/rows.json - ordered slot list {id, name, items[]}.
     Slots: Trending Now, New Releases, Most Played (when there is data), and
     rotating feature slots (1 anime + 2 combos + 1 mood + 1 curated + 1
     wildcard). Rows are movie+series MIXED and GLOBALLY deduped so the same
     title never appears in two rows of the same home.
  2. defaults.json homeSections - the fleet layout: My Media hub first, then
     personal rows, taste rows (spliced per-user by moonfin-taste.py), engine
     rows with today's names, then genres/collections. latestmedia stays
     explicitly disabled (streamer "Recently Added" rows are retired).
  3. the nginx excludes snippet - retired to a no-op comment (latestmedia off).

Dedupe priority: narrow slots first, big generic slots (Trending, New
Releases) absorb the rest. Candidate order is rotated by the date seed so row
contents drift day to day.

ponytail: full regeneration in one pass, ~20 upstream fetches; incremental
diffing only if row churn ever matters.
"""
import fcntl
import hashlib
import json
import os
import pwd
import random
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone

DATA = "/opt/moonbase-lite/data"
ROWS = os.path.join(DATA, "rows.json")
DEFAULTS = os.path.join(DATA, "defaults.json")
SNIPPET = "/etc/nginx/snippets/aiostreams-config-excludes.snippet.conf"
BACKUP = "/root/aiostreams-config-excludes.snippet.conf.bak-rotate"
CREDS = "/root/.aiostreams-warmer-creds.json"
PINS = os.path.join(DATA, "pins.json")
STATE = "/root/.moonfin-rotate-state.json"
WARMER_STATE = "/root/.aiostreams-warmer-state.json"
LOG = "/var/log/moonfin-rotate.log"
_MAX_RESP_BYTES = 16 * 1024 * 1024

# PIN sign-in only works on the mount path; the bare lane 401s every persona
# (2026-11-08: household Most Played silently counted the owner only).
MOUNT = ""

SERVER_ID = "https://aiostreams.mysweetpea.cc/jellyfin"
TOP_N = 30      # items per row (after dedupe)
MIN_N = 8       # drop a row thinner than this
FETCH_N = 100   # candidates pulled per source view

ANIME_POOL = [
    ("Anime: Action & Adventure Movies", "Anime: Action & Adventure Shows"),
    ("Anime: Romance Movies", "Anime: Romance Shows"),
    ("Anime: Comedy Movies", "Anime: Comedy Shows"),
    ("Anime: Fantasy Movies", "Anime: Fantasy Shows"),
    ("Anime: Sci-Fi Movies", "Anime: Sci-Fi Shows"),
    ("Anime: Isekai Movies", "Anime: Isekai Shows"),
    ("Anime: Slice of Life Movies", "Anime: Slice of Life Shows"),
    ("Anime: Sports Movies", "Anime: Sports Shows"),
    ("Anime: Horror Movies", "Anime: Horror Shows"),
    ("Anime: Mecha Movies", "Anime: Mecha Shows"),
    ("Anime: Drama Movies", "Anime: Drama Shows"),
    ("Anime: Mystery Movies", "Anime: Mystery Shows"),
    ("Anime: Supernatural Movies", "Anime: Supernatural Shows"),
]
MOOD_POOL = [
    ("Feel-Good Movies", "Feel-Good Shows"),
    ("Dark & Gritty Movies", "Dark & Gritty Shows"),
    ("Mind-Bending Movies", "Mind-Bending Shows"),
    ("Cozy Movies", "Cozy Shows"),
    ("Epic Movies", "Epic Shows"),
]
CURATED_POOL = [
    # Critically Acclaimed + Best of All Time are FIXED anchors now (2026-10-18)
    ("Hidden Gems Movies", "Hidden Gems Shows"),
    ("Cult Classics Movies", "Cult Classics Shows"),
]
COMBO_POOL = [
    ("Action Comedy Movies", "Action Comedy Shows"),
    ("Crime Drama Movies", "Crime Drama Shows"),
    ("Dark Comedy Movies", "Dark Comedy Shows"),
    ("Family Adventure Movies", "Family Adventure Shows"),
    ("Fantasy Adventure Movies", "Fantasy Adventure Shows"),
    ("Horror Thriller Movies", "Horror Thriller Shows"),
    ("Psychological Thriller Movies", "Psychological Thriller Shows"),
    ("Romantic Comedy Movies", "Romantic Comedy Shows"),
    ("Sci-Fi Thriller Movies", "Sci-Fi Thriller Shows"),
    ("Superhero Movies", "Superhero Shows"),
]
WILDCARD_POOL = [
    ("Documentaries Movies", "Documentaries Shows"),
    ("Romance Movies", "Romance Shows"),
    ("80s Movies", "80s Shows"),
    ("90s Movies", "90s Shows"),
    ("2000s Movies", "2000s Shows"),
    # v7 genre + theme extensions (2026-10-16)
    ("Animation Movies", "Animation Shows"),
    ("Family & Kids Movies", "Family & Kids Shows"),
    ("Crime Movies", "Crime Shows"),
    ("Mystery Movies", "Mystery Shows"),
    ("History Movies", "History Shows"),
    ("War & Politics Movies", "War & Politics Shows"),
    ("Western Movies", "Western Shows"),
    ("Musical Movies", "Musical Shows"),
    ("Sports Movies", "Sports Shows"),
    ("Based on a True Story Movies", "Based on a True Story Shows"),
    ("Heists & Cons Movies", "Heists & Cons Shows"),
    ("Spies & Espionage Movies", "Spies & Espionage Shows"),
    ("Time Travel Movies", "Time Travel Shows"),
    ("Space Movies", "Space Shows"),
    ("Zombie Movies", "Zombie Shows"),
    ("Coming of Age Movies", "Coming of Age Shows"),
    ("Supernatural Movies", "Supernatural Shows"),
    ("Medical Movies", "Medical Shows"),
    ("Detective Movies", "Detective Shows"),
    ("Stand-Up Comedy", None),
    (None, "Reality TV"),
    (None, "Sitcoms"),
    # former fixed anchors -> now rotating (owner 2026-10-18: only Trending and
    # New Releases stay fixed, everything after them rotates)
    ("Action & Adventure Movies", "Action & Adventure Shows"),
    ("Horror Movies", "Horror Shows"),
    ("True Crime Movies", "True Crime Shows"),
    ("Korean Movies", "K-Dramas"),
]

DISPLAY = {"Korean": "Korean Picks", "80s": "The 80s", "90s": "The 90s",
           "2000s": "The 2000s"}

# fleet layout; "ENGINE" = today's playlist rows, spliced after favoriteepisodes
BASE_LAYOUT = ["smalllibrarytiles", "resume", "nextup",
               "sinceyouwatched1", "sinceyouwatched2", "sinceyouwatched3",
               "sinceyouwatched4", "sinceyouwatched5", "rewatch",
               "favoritemovies", "favoriteseries", "favoriteepisodes",
               "ENGINE", "genres", "collections"]

CREDS_BASE = ""


def log(msg):
    # stdout only: root cron redirects >> LOG (writing both doubled every line)
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + msg, flush=True)


def _pin_hash(pin):
    return hashlib.sha256(str(pin or "").encode("utf-8")).hexdigest()[:16]


def _read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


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


def fetch(path, token=None, data=None):
    headers = {"User-Agent": "Moonfin-Rows/1.0"}
    if token:
        headers["Authorization"] = 'MediaBrowser Token="%s"' % token
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(CREDS_BASE + path, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=25) as r:
        raw = r.read(_MAX_RESP_BYTES + 1)
    if len(raw) > _MAX_RESP_BYTES:
        raise ValueError("response too large")
    return json.loads(raw.decode("utf-8", "replace"))


def _login_retry(path, body):
    data = json.dumps(body).encode("utf-8")
    for attempt in range(3):
        try:
            return fetch(path, data=data)
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt == 2:
                raise
            try:
                wait = int(exc.headers.get("Retry-After") or (4 * (attempt + 1)))
            except ValueError:
                wait = 4 * (attempt + 1)
            time.sleep(min(max(1, wait), 30))


def pick(pool, k, seed):
    pool = sorted(pool, key=lambda p: (p[0] or "", p[1] or ""))
    random.Random(seed).shuffle(pool)
    return pool[:k]


def display_name(mv_name):
    base = mv_name[:-7] if mv_name.endswith(" Movies") else mv_name
    return DISPLAY.get(base, base)


def pair_display(p):
    """Row title for a pool entry; entries may be single-sided (None)."""
    return display_name(p[0]) if p[0] else (p[1] or "")


def features_for(seed):
    """10 rotating pairs per bucket: 1 anime + 3 combos + 2 moods + 1 curated
    + 3 wildcards. No pair repeats inside a bucket."""
    return (pick(ANIME_POOL, 1, seed * 11 + 1) +
            pick(COMBO_POOL, 3, seed * 11 + 2) +
            pick(MOOD_POOL, 2, seed * 11 + 3) +
            pick(CURATED_POOL, 1, seed * 11 + 4) +
            pick(WILDCARD_POOL, 3, seed * 11 + 5))


def interleave(a, b):
    out = []
    for i in range(max(len(a), len(b))):
        if i < len(a):
            out.append(a[i])
        if i < len(b):
            out.append(b[i])
    return out


def build_row(ids, seen):
    picked = []
    for i in ids:
        if i in seen:
            continue
        seen.add(i)
        picked.append(i)
        if len(picked) >= TOP_N:
            break
    return picked


def view_ids(name2id, vname, token, limit=FETCH_N, max_premiere=None):
    if not vname:
        return []
    vid = name2id.get(vname)
    if not vid:
        log("WARN: view %r missing" % vname)
        return []
    try:
        path = "/Items?ParentId=%s&Limit=%d" % (urllib.parse.quote(str(vid), safe=""), limit)
        if max_premiere:
            path += "&Fields=PremiereDate&MaxPremiereDate=" + urllib.parse.quote(max_premiere, safe="")
        d = fetch(path, token=token)
        out = []
        for i in (d.get("Items") or []):
            if not i.get("Id"):
                continue
            if max_premiere:
                pd = str(i.get("PremiereDate") or "")[:10]
                if not pd or pd > max_premiere:
                    continue
            out.append(i["Id"])
        return out
    except Exception as exc:
        log("WARN: view fetch %r failed: %s" % (vname, exc))
        return []

def most_played(token, wstate=None):
    """Household top titles by summed PlayCount across users (owner + personas)."""
    counts = {}
    # Each entry: (tok, slug_or_None, uname_or_None, pin_or_None)
    token_entries = [(token, None, None, None)]
    ptoks = wstate.get("persona_tokens") if isinstance(wstate, dict) and isinstance(wstate.get("persona_tokens"), dict) else {}
    pins = _read_json(PINS, {})
    if isinstance(pins, dict):
        for slug, e in pins.items():
            if isinstance(e, dict) and e.get("pin"):
                ph = _pin_hash(e["pin"])
                cached = ptoks.get(slug)
                ptok = cached.get("token") if isinstance(cached, dict) and cached.get("pin_hash") == ph else None
                uname = e.get("name") or slug
                if not ptok:
                    try:
                        time.sleep(0.3)
                        ptok = _login_retry(MOUNT + "/Users/AuthenticateByName",
                                            {"Username": uname, "Pw": e["pin"]})["AccessToken"]
                    except Exception as exc:
                        log("mostplayed: persona login failed (%s): %s" % (slug, type(exc).__name__))
                        continue
                token_entries.append((ptok, slug, uname, e["pin"]))
    mp_path = ("/Items?Filters=IsPlayed&Recursive=true"
               "&IncludeItemTypes=Movie,Series&SortBy=DatePlayed"
               "&SortOrder=Descending&Limit=500")
    for tok, slug, uname, pin in token_entries:
        try:
            d = fetch(mp_path, token=tok)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403) and slug and pin:
                try:
                    time.sleep(0.3)
                    fresh = _login_retry(MOUNT + "/Users/AuthenticateByName",
                                         {"Username": uname, "Pw": pin})["AccessToken"]
                    d = fetch(mp_path, token=fresh)
                except Exception as exc2:
                    log("mostplayed: re-login fetch failed (%s): %s" % (slug, exc2))
                    continue
            else:
                log("mostplayed: fetch failed: %s" % exc)
                continue
        except Exception as exc:
            log("mostplayed: fetch failed: %s" % exc)
            continue
        for it in d.get("Items") or []:
            if not isinstance(it, dict):
                continue
            raw_pc = (it.get("UserData") or {}).get("PlayCount") or 0
            try:
                pc = int(raw_pc)
            except (TypeError, ValueError):
                pc = 0
            iid = it.get("Id")
            if pc > 0 and iid:
                counts[iid] = counts.get(iid, 0) + pc
    return [i for i, _ in sorted(counts.items(),
                                 key=lambda kv: (-kv[1], kv[0]))]


def build_slots(seed):
    feats = features_for(seed)
    slots = [
        {"id": "msp-critics", "name": "Critically Acclaimed",
         "views": ("Critically Acclaimed Movies", "Critically Acclaimed Shows"),
         "prio": 88, "kind": "core"},
        {"id": "msp-trending", "name": "Trending Now",
         "views": ("Trending Movies", "Trending Shows"), "prio": 90, "kind": "core"},
        {"id": "msp-bestof", "name": "Best of All Time",
         "views": ("Best of All Time Movies", "Best of All Time Shows"),
         "prio": 92, "kind": "core"},
        {"id": "msp-newreleases", "name": "New Releases",
         "views": ("New Releases Movies", "New Releases Shows"), "prio": 95, "kind": "core"},
    ]
    for i, pair in enumerate(feats, 1):
        slots.append({"id": "msp-rot%d" % i, "name": pair_display(pair),
                      "views": pair, "prio": 10 + i, "kind": "feature"})
    return slots


def build_layout(rows):
    """defaults.json homeSections: base layout + engine rows + explicit disabled latestmedia."""
    hs = []
    for t in BASE_LAYOUT:
        if t == "ENGINE":
            for r in rows:
                hs.append({"kind": "pluginDynamic", "type": "none", "enabled": True,
                           "serverId": SERVER_ID, "pluginSource": "playlists",
                           "pluginSection": "playlist",
                           "pluginAdditionalData": r["id"],
                           "pluginDisplayText": r["name"]})
        else:
            hs.append({"kind": "builtin", "type": t, "enabled": True})
    hs.append({"kind": "builtin", "type": "latestmedia", "enabled": False})
    for i, h in enumerate(hs):
        h["order"] = i + 1
    return hs


def snippet_text():
    return ("# LatestItemsExcludes injection RETIRED 2026-10-16: home rows are\n"
            "# playlist-backed now (moonfin-rotate.py rows.json + moonbase-lite shim)\n"
            "# and the latestmedia section is disabled. No-op file on purpose; the\n"
            "# server-level include in the aios vhost expects it to exist.\n")


def write_atomic(path, text, owner_ubuntu=False, mode=0o644):
    tmp = "%s.%d.%s.tmp" % (path, os.getpid(), os.urandom(4).hex())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if owner_ubuntu:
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


def main():
    global CREDS_BASE, MOUNT
    dry = "--dry-run" in sys.argv
    lock_fh = open("/tmp/moonfin-rotate.lock", "w")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another moonfin-rotate instance holds the lock; exiting")
        return 75
    # 14-day buckets (owner 2026-10-18): the feature rows should drift every
    # ~2 weeks, not daily. The job still runs daily so new releases keep flowing
    # into the fixed rows; only the rotating selection is pinned to the bucket.
    _epoch = date(2026, 1, 5)
    env_seed = os.environ.get("ROTATE_SEED")
    if env_seed is not None and env_seed.strip():
        try:
            seed = int(env_seed.strip())
        except ValueError:
            log("ABORT: invalid ROTATE_SEED %r" % env_seed)
            return 1
    else:
        seed = (datetime.now(timezone.utc).date() - _epoch).days // 14 + 1
    creds = _read_json(CREDS)
    if not isinstance(creds, dict):
        log("ABORT: unreadable credentials file")
        return 1
    CREDS_BASE = creds["base"].rstrip("/")
    try:
        with open("/opt/aiostreams/.warm-encpw", "r", encoding="utf-8") as fh:
            _encpw = fh.read().strip()
        MOUNT = f"/{creds['uuid']}/{_encpw}" if _encpw else ""
    except OSError:
        MOUNT = ""
    if not MOUNT:
        log("WARN: mount path unavailable - persona logins will likely 401")
    wstate = _read_json(WARMER_STATE, {})
    tok = wstate.get("token") if isinstance(wstate, dict) else None
    if tok:
        try:
            fetch("/Users/Me", token=tok)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                tok = None
        except Exception:
            pass
    if not tok:
        tok = _login_retry(MOUNT + "/Users/AuthenticateByName",
                           {"Username": creds["uuid"], "Pw": creds["password"]})["AccessToken"]
    name2id = {v.get("Name"): v.get("Id")
               for v in fetch("/UserViews", token=tok).get("Items", [])
               if isinstance(v, dict) and v.get("Name")}

    slots = build_slots(seed)
    mp = most_played(tok, wstate)
    mp_slot = {"id": "msp-mostplayed", "name": "Most Played in Our Garden",
               "views": None, "prio": 60, "kind": "core"}

    order = sorted(slots, key=lambda s: s["prio"])  # narrow first, generic last
    if len(mp) >= MIN_N:
        idx = next((i for i, s in enumerate(order) if s["kind"] == "core"),
                   len(order))
        order.insert(idx, mp_slot)

    seen = set()
    built = {}
    for s in order:
        if s["views"] is None:
            ids = mp
        else:
            mv, tv = s["views"]
            cap = datetime.now(timezone.utc).date().isoformat() if s["id"] in ("msp-trending", "msp-newreleases") else None
            ids = interleave(view_ids(name2id, mv, tok, max_premiere=cap), view_ids(name2id, tv, tok, max_premiere=cap))
        if s["kind"] == "feature" and ids:
            off = (seed * 31 + s["prio"]) % min(17, len(ids))
            ids = ids[off:] + ids[:off]
        built[s["id"]] = build_row(ids, seen)

    # display order: Trending, New Releases, [Most Played], then the features
    display = [s for s in slots if s["kind"] == "core"]
    if len(mp) >= MIN_N:
        display.insert(1, mp_slot)
    display += [s for s in slots if s["kind"] == "fixed"]
    display += [s for s in slots if s["kind"] == "feature"]

    rows = []
    for s in display:
        items = built.get(s["id"]) or []
        if len(items) < MIN_N:
            log("drop row %r: only %d items after dedupe" % (s["name"], len(items)))
            continue
        rows.append({"id": s["id"], "name": s["name"], "items": items})

    log("seed=%s rows:" % seed)
    for r in rows:
        log("  %-26s %3d items" % (r["name"], len(r["items"])))

    layout = build_layout(rows)
    if dry:
        print(json.dumps({"rows": [{k: (v if k != "items" else len(v))
                                   for k, v in r.items()} for r in rows]}, indent=1))
        return 0

    # Upstream-failure guard: never replace a good home with an empty/partial
    # one. Every core row (Trending, New Releases) must have real content;
    # otherwise keep the last good files and try again next run.
    core_ids = [s["id"] for s in slots if s["kind"] == "core"]
    present = {r["id"]: len(r["items"]) for r in rows}
    missing = [c for c in core_ids if present.get(c, 0) < MIN_N]
    if missing:
        log("ABORT: core rows empty/missing %r (upstream failure?) - keeping last good home" % missing)
        return 1

    doc = _read_json(DEFAULTS)
    if not isinstance(doc, dict):
        log("ABORT: defaults.json missing or not an object")
        return 1
    doc["homeSections"] = layout

    had_snippet = False
    prev_snippet = None
    try:
        with open(SNIPPET, "r", encoding="utf-8") as fh:
            prev_snippet = fh.read()
        had_snippet = True
        write_atomic(BACKUP, prev_snippet)
    except OSError:
        pass
    write_atomic(SNIPPET, snippet_text())
    t = subprocess.run(["nginx", "-t"], capture_output=True, text=True, timeout=30)
    if t.returncode != 0:
        log("nginx -t FAILED, restoring previous snippet: %s" % t.stderr.strip()[-300:])
        try:
            if had_snippet and prev_snippet is not None:
                write_atomic(SNIPPET, prev_snippet)
            elif not had_snippet and os.path.exists(SNIPPET):
                os.remove(SNIPPET)
        except OSError:
            pass
        return 1
    write_atomic(ROWS, json.dumps({"generated": time.time(), "seed": seed,
                                   "rows": rows}, indent=1), owner_ubuntu=True)
    write_atomic(DEFAULTS, json.dumps(doc, indent=1), owner_ubuntu=True)
    subprocess.run(["systemctl", "reload", "nginx"], check=True, timeout=30)

    # New rows must reach devices on their next launch: the nginx row micro-cache
    # (aios_api, 3600s per device) would otherwise keep serving yesterday's row
    # bodies until the TTL runs out.
    try:
        purged = _purge_playlist_cache()
        log("row cache purge: %d playlist entries" % purged)
    except Exception as exc:
        log("row cache purge skipped: %s" % exc)

    write_atomic(STATE, json.dumps({
        "seed": seed,
        "slots": [{k: v for k, v in r.items() if k != "items"} for r in rows],
        "counts": {r["id"]: len(r["items"]) for r in rows}, "ts": time.time(),
    }, indent=1))

    rt = _read_json(ROWS, {})
    got = {r["id"]: len(r["items"]) for r in (rt.get("rows") or [])}
    ok = all(got.get(r["id"]) == len(r["items"]) for r in rows)
    log("verify: rows.json %d rows %s" % (len(got), "OK" if ok else "MISMATCH"))

    proc = None
    try:
        proc = subprocess.Popen(
            ["flock", "-n", "-E", "75", "/tmp/aiostreams-warmer.lock",
             "/usr/bin/python3", "/root/aiostreams-warmer.py"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            start_new_session=True,
        )
        _, err = proc.communicate(timeout=660)
        if proc.returncode == 75:
            log("warmer lock already held; skipped")
        elif proc.returncode != 0:
            log("warmer exited rc=%s: %s" % (
                proc.returncode, (err or b"").decode("utf-8", "replace").strip()[-300:]))
    except subprocess.TimeoutExpired:
        if proc is not None:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.communicate()
        log("warmer timed out after 660s; process group terminated")
    except Exception as exc:
        log("warmer trigger skipped: %s" % exc)
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        f1, f2 = features_for(20261016), features_for(20261016)
        assert f1 == f2 and len(f1) == 10, "features must be deterministic, 10 pairs"
        assert len(set(map(str, f1))) == 10, "no duplicate pairs in a bucket"
        assert display_name("Anime: Slice of Life Movies") == "Anime: Slice of Life"
        assert display_name("Korean Movies") == "Korean Picks"
        assert display_name("80s Movies") == "The 80s"
        assert display_name("True Crime Movies") == "True Crime"
        assert interleave(["a1", "a2"], ["b1"]) == ["a1", "b1", "a2"]
        seen = set()
        assert build_row(["x", "y", "x", "z"], seen) == ["x", "y", "z"]
        assert seen == {"x", "y", "z"}
        slots = build_slots(20261016)
        fake_rows = [{"id": s["id"], "name": s["name"], "items": ["i" + s["id"]]}
                     for s in slots]
        layout = build_layout(fake_rows)
        types = [h.get("pluginAdditionalData") or h.get("type") for h in layout]
        assert types.index("smalllibrarytiles") == 0, "hub row must be first"
        assert types[-1] == "latestmedia" and layout[-1]["enabled"] is False
        assert [h["order"] for h in layout] == list(range(1, len(layout) + 1))
        i_fav = types.index("favoriteepisodes")
        i_eng = types.index("msp-trending")
        i_gen = types.index("genres")
        assert i_fav < i_eng < i_gen, "engine rows must sit between favorites and genres"
        assert len(ANIME_POOL) == 13 and len(COMBO_POOL) == 10
        assert len(MOOD_POOL) == 5 and len(CURATED_POOL) == 2 and len(WILDCARD_POOL) == 31
        assert pair_display((None, "Sitcoms")) == "Sitcoms"
        assert pair_display(("Stand-Up Comedy", None)) == "Stand-Up Comedy"
        assert len(slots) == 14, len(slots)   # 4 fixed + 10 rotating
        assert [x["id"] for x in slots if x["kind"] == "core"] == \
            ["msp-critics", "msp-trending", "msp-bestof", "msp-newreleases"]
        assert [x["id"] for x in slots if x["kind"] == "feature"] == \
            ["msp-rot%d" % i for i in range(1, 11)], [x["id"] for x in slots]
        assert len(features_for(21)) == 10 and features_for(21) != features_for(22)
        print("selftest ok")
        sys.exit(0)
    sys.exit(main())
