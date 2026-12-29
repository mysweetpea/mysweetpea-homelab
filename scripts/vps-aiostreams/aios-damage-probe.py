#!/usr/bin/env python3
"""Fragment health probe for AIOStreams' usenet library.

The engine answers HTTP 206 with the right Content-Length but ZERO body bytes
for a RAR/7z fragment it cannot serve (damaged archive payload that still
passes the article census). Those releases stay "available" and keep being
offered first, so a player stalls mid-playback and the member sees a playback
error.

This runs from cron: it probes every fragment of releases used in the last
WINDOW seconds (plus a cheap start/middle/end probe for plain files). A
release with dead fragments is marked defective in the release blocklist and
its library row marked failed, so it is no longer offered.
"""
import argparse
import base64
import fcntl
import http.client
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from urllib.parse import urlparse

ENV_FILE = "/opt/aiostreams/.env"
DB = "/opt/aiostreams/data/db.sqlite"
STATE_FILE = "/var/lib/aios-damage-probe/state.json"
HOST, PORT = "127.0.0.1", 3000
WINDOW_S = 24 * 3600
MAX_ENTRIES = 6
MAX_PROBES = 96
PROBE_TIMEOUT = 20
LOCK_FILE = "/run/aios-damage-probe.lock"
CLEAN_TTL = 24 * 3600


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def load_state():
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            state = json.load(fh)
        if not isinstance(state, dict):
            raise ValueError("state is not an object")
        return state
    except Exception as e:
        log(f"state file unreadable ({STATE_FILE}): {e}")
        raise SystemExit(2)


def save_state(state):
    d = os.path.dirname(STATE_FILE) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".state-")  # 0o600 atomically
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, STATE_FILE)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def creds_from_env():
    env = {}
    with open(ENV_FILE) as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    for pair in re.split(r"[,\s]+", env.get("AIOSTREAMS_AUTH", "")):
        if ":" not in pair:
            continue
        if pair.startswith("base64:"):
            pair = base64.b64decode(pair[7:]).decode()
        user, pw = pair.split(":", 1)
        return user, pw
    raise SystemExit("no AIOSTREAMS_AUTH credentials in .env")


def api(method, path, cookie=None, body=None, timeout=60):
    conn = http.client.HTTPConnection(HOST, PORT, timeout=timeout)
    try:
        headers = {"Accept": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        cookies = resp.headers.get_all("Set-Cookie") or []
        set_cookie = "; ".join(c.split(";", 1)[0] for c in cookies if "=" in c.split(";", 1)[0])
        return resp.status, raw.decode("utf-8", "replace"), set_cookie
    finally:
        conn.close()


class RateLimited(SystemExit):
    pass


class Session:
    def __init__(self, state, dry_run=False):
        self.state = state
        self.dry_run = dry_run
        self.cookie = state.get("_cookie")

    def login(self):
        user, pw = creds_from_env()
        status, body, set_cookie = api("POST", "/api/v1/auth/login", body={"username": user, "password": pw})
        if status == 429:
            raise RateLimited(0)  # next cron run retries; cookie survives between runs
        if status != 200:
            raise SystemExit(f"login failed: {status} {body[:200]}")
        if not set_cookie:
            raise SystemExit("login returned 200 with no Set-Cookie")
        self.cookie = set_cookie
        self.state["_cookie"] = self.cookie
        log("logged in to aiostreams api")

    def call(self, method, path, body=None):
        if not self.cookie:
            self.login()
        status, text, _ = api(method, path, cookie=self.cookie, body=body)
        if status == 401:
            self.login()
            status, text, _ = api(method, path, cookie=self.cookie, body=body)
        if status == 429:
            raise RateLimited(0)
        return status, text


def mint_stream(sess, nzb_hash):
    status, text = sess.call("GET", f"/api/v1/dashboard/usenet/library/{nzb_hash}/play")
    if status != 200:
        log(f"mint {nzb_hash[:8]} failed: {status} {text[:160]}")
        return None
    try:
        url = json.loads(text)["data"]["url"]
    except Exception:
        log(f"mint {nzb_hash[:8]} bad json: {text[:160]}")
        return None
    if url.startswith("/"):
        return url
    u = urlparse(url)
    if (u.hostname, u.port or (443 if u.scheme == "https" else 80)) not in ((HOST, PORT), ("localhost", PORT)):
        log(f"mint {nzb_hash[:8]} unexpected host: {u.netloc}")
        return None
    return u.path + ("?" + u.query if u.query else "")


def probe_byte(sess, url, offset):
    """True = a byte came back, False = 0-byte 206 (damaged), None = unknown."""
    conn = http.client.HTTPConnection(HOST, PORT, timeout=PROBE_TIMEOUT)
    try:
        conn.request("GET", url, headers={"Cookie": sess.cookie, "Range": f"bytes={offset}-{offset}"})
        resp = conn.getresponse()
        if resp.status == 206:
            return len(resp.read(1)) == 1
        if resp.status == 416:
            return None if offset == 0 else True
        if resp.status == 429:
            raise RateLimited(0)
        return None  # 200 Range ignored, 401/403/404, 5xx -> inconclusive
    except RateLimited:
        raise
    except Exception:
        return None
    finally:
        conn.close()


def probe_offsets(layout, size):
    """Offsets to probe for an entry: every fragment start+middle, or 3 plain points."""
    frags = []
    if isinstance(layout, dict):
        target = layout.get("target") or {}
        frags = target.get("fragments") or []
        if not frags and layout.get("memberSizes"):
            off = 0
            for m in layout["memberSizes"]:
                frags.append({"offset": off, "length": m})
                off += m
    if frags:
        step = max(1, (len(frags) * 2 + MAX_PROBES - 1) // MAX_PROBES)
        offsets = []
        i = 0
        while i < len(frags) and len(offsets) < MAX_PROBES:
            f = frags[i]
            off, ln = int(f.get("offset") or 0), int(f.get("length") or 0)
            offsets.append(off)
            if ln > 1:
                offsets.append(off + ln // 2)
            i += step
        return offsets, "fragments"
    if size:
        return [0, max(0, size // 2), max(0, size - 1)], "plain"
    return [], "none"


def quarantine(sess, row, bad, probed, dry_run, kind="fragments"):
    nzb_hash, name = row["nzb_hash"], row["name"]
    # Only the per-NZB key: marking a shared release_key would also poison
    # healthy duplicate NZBs that carry the same release key.
    keys = ["nh1:" + nzb_hash]
    what = "RAR fragments damaged" if kind == "fragments" else "file payload damaged"
    reason = (f"{what}: {len(bad)}/{probed} probe points return 0 bytes "
              f"(offsets {','.join(str(b) for b in bad[:6])}{'…' if len(bad) > 6 else ''}); "
              f"articles present")
    if dry_run:
        log(f"DRY-RUN would quarantine {nzb_hash[:8]} {name[:60]} — {reason}")
        return False
    status, text = sess.call("POST", "/api/v1/dashboard/blocklist/mark",
                             body={"releases": [keys], "verdict": "defective"})
    if status != 200:
        log(f"blocklist mark {nzb_hash[:8]} failed: {status} {text[:160]}")
        return False
    st_db = os.stat(DB)
    con = sqlite3.connect(DB, timeout=30)
    try:
        cur = con.execute(
            "UPDATE usenet_library SET status='failed', error_code='archive_damaged', "
            "fail_reason=? WHERE nzb_hash=? AND status IN ('available','degraded')",
            (reason, nzb_hash),
        )
        con.commit()
        log(f"quarantine db update {nzb_hash[:8]}: rowcount={cur.rowcount}")
    except sqlite3.OperationalError as e:
        log(f"quarantine db error {nzb_hash[:8]}: {e}")
        return False
    finally:
        con.close()
        # Keep any -wal/-shm created by this root process owned by the DB user
        # so the container (opc) can keep writing.
        for suf in ("-wal", "-shm"):
            p = DB + suf
            if os.path.exists(p):
                try:
                    os.chown(p, st_db.st_uid, st_db.st_gid)
                except OSError:
                    pass
    log(f"QUARANTINED {nzb_hash[:8]} {name[:70]} — {reason}")
    return True


def candidates(now_ms, window_s, all_entries=False):
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        if all_entries:
            q = ("SELECT nzb_hash, name, size, files, release_key, last_used_at, status "
                 "FROM usenet_library WHERE status IN ('available','degraded') "
                 "AND last_used_at IS NOT NULL ORDER BY last_used_at DESC LIMIT 2000")
            rows = con.execute(q).fetchall()
        else:
            rows = con.execute(
                "SELECT nzb_hash, name, size, files, release_key, last_used_at, status "
                "FROM usenet_library WHERE status IN ('available','degraded') "
                "AND last_used_at IS NOT NULL AND last_used_at >= ? "
                "ORDER BY last_used_at DESC LIMIT 200",
                (now_ms - window_s * 1000,),
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def settled(state, row):
    prev = state.get(row["nzb_hash"]) or {}
    v = prev.get("verdict")
    if v in ("clean", "plain-clean") and prev.get("last_used_at") != (row["last_used_at"] or 0):
        # A new play bumps last_used_at on every healthy release; only re-probe
        # clean entries after a TTL so healthy rows do not burn 96 ranges/play.
        return time.time() - prev.get("at", 0) < CLEAN_TTL
    if prev.get("last_used_at") != (row["last_used_at"] or 0):
        return False
    if v == "mint-failed":                 # transient mint error: retry a few times
        return prev.get("attempts", 0) >= 3
    return v in ("clean", "defective", "plain-clean", "none")


def probe_row(sess, row, state, dry_run):
    nzb_hash = row["nzb_hash"]
    last_used = row["last_used_at"] or 0
    prev = state.get(nzb_hash) or {}
    if settled(state, row):
        return
    try:
        files = json.loads(row["files"] or "[]")
        f0 = files[0] if files and isinstance(files[0], dict) else {}
        layout = f0.get("layout")
        plain_size = int(f0.get("size") or 0) or int(row.get("size") or 0)
    except Exception:
        layout, plain_size = None, int(row.get("size") or 0)
    offsets, kind = probe_offsets(layout, plain_size)
    if not offsets:
        state[nzb_hash] = {"at": int(time.time()), "last_used_at": last_used, "verdict": "none"}
        return
    url = mint_stream(sess, nzb_hash)
    if not url:
        tries = (prev.get("attempts", 0) + 1) if prev.get("verdict") == "mint-failed" else 1
        state[nzb_hash] = {"at": int(time.time()), "last_used_at": last_used,
                           "verdict": "mint-failed", "attempts": tries}
        return
    bad, unknown, good = [], 0, 0
    for off in offsets:
        res = probe_byte(sess, url, off)
        if res is True:
            good += 1
        elif res is False:
            bad.append(off)
        else:
            unknown += 1
    verdict = "clean"
    if bad and (good == 0 or unknown > good + len(bad)):
        # No healthy baseline or mostly inconclusive: provider/engine trouble,
        # not a damaged release.  Probe again next run (not "settled").
        verdict = "inconclusive"
    elif bad:
        # One delayed confirm pass on a freshly minted stream before convicting.
        targets = bad[:3]
        time.sleep(2)
        fresh_url = mint_stream(sess, nzb_hash) or url
        confirmed = [off for off in targets if probe_byte(sess, fresh_url, off) is False]
        enough = (len(bad) == 1 and len(confirmed) == 1) or (
            len(confirmed) >= 2 and len(confirmed) * 2 >= len(bad))
        if enough:
            if quarantine(sess, row, bad, len(offsets), dry_run, kind) or dry_run:
                verdict = "defective"
            else:
                verdict = "quarantine-failed"   # blocklist mark failed: retry next run
        else:
            verdict = "clean"
    elif kind == "plain":
        verdict = "plain-clean"
    state[nzb_hash] = {
        "at": int(time.time()),
        "last_used_at": last_used,
        "verdict": verdict,
        "bad": len(bad),
        "probes": len(offsets),
        "unknown": unknown,
    }
    log(f"probed {nzb_hash[:8]} {kind} probes={len(offsets)} bad={len(bad)} "
        f"unknown={unknown} -> {verdict}")


def _selftest():
    layout = {"target": {"fragments": [{"offset": 0, "length": 100},
                                       {"offset": 100, "length": 100}]}}
    offs, kind = probe_offsets(layout, 200)
    assert kind == "fragments" and offs == [0, 50, 100, 150], offs
    offs, kind = probe_offsets(None, 1000)
    assert kind == "plain" and offs == [0, 500, 999], offs
    assert probe_offsets(None, 0) == ([], "none")
    st = {"h": {"last_used_at": 5, "verdict": "clean"}}
    assert settled(st, {"nzb_hash": "h", "last_used_at": 5}) is True
    assert settled(st, {"nzb_hash": "h", "last_used_at": 6}) is False
    assert settled(st, {"nzb_hash": "x", "last_used_at": 5}) is False
    assert settled({"h": {"last_used_at": 5, "verdict": "none"}},
                   {"nzb_hash": "h", "last_used_at": 5}) is True
    assert settled({"h": {"last_used_at": 5, "verdict": "mint-failed", "attempts": 1}},
                   {"nzb_hash": "h", "last_used_at": 5}) is False
    assert settled({"h": {"last_used_at": 5, "verdict": "mint-failed", "attempts": 3}},
                   {"nzb_hash": "h", "last_used_at": 5}) is True
    print("selftest ok")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hash", help="probe one library hash (ignores window/state)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--all", action="store_true", help="probe all library entries")
    args = ap.parse_args()
    if args.selftest:
        _selftest()
        return
    os.makedirs(os.path.dirname(LOCK_FILE), exist_ok=True)
    lock_fh = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another probe is running; exiting")
        return
    state = load_state()
    sess = Session(state, args.dry_run)
    now_ms = int(time.time() * 1000)
    try:
        if args.hash:
            con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
            try:
                con.row_factory = sqlite3.Row
                row = con.execute(
                    "SELECT nzb_hash, name, size, files, release_key, last_used_at, status "
                    "FROM usenet_library WHERE nzb_hash=?", (args.hash,)
                ).fetchone()
            finally:
                con.close()
            if not row:
                raise SystemExit("hash not found")
            probe_row(sess, dict(row), {}, args.dry_run)
        else:
            rows = candidates(now_ms, WINDOW_S, all_entries=args.all)
            done = 0
            for row in rows:
                if settled(state, row):
                    continue
                if not args.all and done >= MAX_ENTRIES:
                    break
                try:
                    probe_row(sess, row, state, args.dry_run)
                    done += 1
                except RateLimited:
                    raise
                except Exception as exc:
                    log(f"probe {row['nzb_hash'][:8]} error: {exc}")
    except RateLimited:
        log("login rate limited; will retry next run")
    if not args.dry_run:
        save_state(state)
    else:
        log("dry-run: state not saved")


if __name__ == "__main__":
    main()
