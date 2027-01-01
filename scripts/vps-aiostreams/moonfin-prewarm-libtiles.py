#!/usr/bin/env python3
"""Pre-warm the library-tile cache (both shapes) for every member.

Replays the exact Smart-TV boot shapes (from the 23:22 nginx log) so the next
TV launch is all HITs: 170 libraries x 2 shapes per user, 3h TTL entries in
the aios_api zone (served stale + refreshed in background after that).
"""
import fcntl
import hashlib
import http.client
import importlib.util
import json
import os
import socket
import ssl
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import quote

HOST = "moonfin.mysweetpea.cc"
F64 = (
    "DateCreated%2CPremiereDate%2CPrimaryImageAspectRatio%2COfficialRating%2COverview%2C"
    "Genres%2CGenreItems%2CProductionYear%2CRunTimeTicks%2CCommunityRating%2CCriticRating%2C"
    "ProviderIds%2CImageTags%2CBackdropImageTags%2CParentBackdropImageTags%2CParentBackdropItemId%2C"
    "ParentThumbItemId%2CParentLogoItemId%2CParentLogoImageTag%2CSeriesPrimaryImageTag%2C"
    "ParentPrimaryImageTag%2CSeriesName%2CSeriesId%2CParentIndexNumber%2CIndexNumber%2C"
    "UserData%2CAlbumArtist%2CAlbumId%2CAlbumPrimaryImageTag"
)
WARMER_PATH = "/root/aiostreams-warmer.py"
WARMER_STATE = "/root/.aiostreams-warmer-state.json"
CFG_PATH = "/opt/moonbase-lite/config.json"
ENCPW_PATH = "/opt/aiostreams/.warm-encpw"
PINS_PATH = "/opt/moonbase-lite/data/pins.json"

_SSL_CTX = ssl.create_default_context()


class SNIConn(http.client.HTTPSConnection):
    def __init__(self, timeout=60):
        super().__init__("127.0.0.1", 443, timeout=timeout, context=_SSL_CTX)
        self._sni = HOST

    def connect(self):
        sock = socket.create_connection(("127.0.0.1", 443), self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self._sni)
        except Exception:
            sock.close()
            raise


def get(path, token):
    c = SNIConn()
    try:
        c.request("GET", path, headers={
            "Host": HOST,
            "Authorization": 'MediaBrowser Token="%s"' % token,
            "X-Aios-Warm": "1",
            "User-Agent": "Mozilla/5.0 (SMART-TV; LINUX; Tizen 5.0) AppleWebKit/537.36",
        })
        r = c.getresponse()
        body = r.read()
        return r.status, r.getheader("X-Aios-Cache"), len(body)
    finally:
        c.close()


def _read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def _pin_hash(pin):
    return hashlib.sha256(str(pin or "").encode("utf-8")).hexdigest()[:16]


def _match_persona_slug(pins, name):
    low = str(name or "").strip().lower()
    if not low or not isinstance(pins, dict):
        return None
    for s, e in pins.items():
        if not isinstance(e, dict):
            continue
        if str(e.get("name") or "").strip().lower() == low or str(s).strip().lower() == low:
            return s
    return None


def _build_urls(uid, vids, now_iso):
    uid_q = quote(str(uid), safe="")
    now_q = quote(now_iso, safe=".")
    urls = []
    for vid in vids:
        vid_q = quote(str(vid), safe="")
        urls.append(
            "/Items/Latest?userId=%s&ParentId=%s&Limit=64&Fields=%s&ImageTypeLimit=1&GroupItems=true"
            % (uid_q, vid_q, F64)
        )
        urls.append(
            "/Items?userId=%s&IncludeItemTypes=Movie,Series&Recursive=true&ParentId=%s&Limit=16"
            "&Fields=%s&ImageTypeLimit=1&SortBy=PremiereDate&SortOrder=Descending"
            "&MaxPremiereDate=%s&Filters=IsUnplayed"
            % (uid_q, vid_q, F64, now_q)
        )
    return urls


def _load_warmer():
    spec = importlib.util.spec_from_file_location("warmer", WARMER_PATH)
    w = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(w)
    cfg = _read_json(CFG_PATH, {}) or {}
    try:
        with open(ENCPW_PATH, "r", encoding="utf-8") as fh:
            encpw = fh.read().strip()
    except OSError:
        encpw = ""
    if cfg.get("config_uuid") and encpw:
        w.MOUNT = "/%s/%s" % (cfg["config_uuid"], encpw)
    return w


def login(w, slug, pin):
    try:
        return w.login_persona(slug, pin)
    except Exception as exc:
        print("  login %s failed: %s" % (slug, str(exc)[:100]), flush=True)
        return None


def main():
    lock_path = "/run/moonfin-prewarm-libtiles.lock"
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    lock_fh = open(lock_path, "w")
    try:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another prewarm run is active; exiting", flush=True)
            return 1

        w = _load_warmer()
        pins = _read_json(PINS_PATH, {})
        if not isinstance(pins, dict):
            pins = {}
        wstate = _read_json(WARMER_STATE, {})
        ptoks = wstate.get("persona_tokens") if isinstance(wstate, dict) and isinstance(wstate.get("persona_tokens"), dict) else {}

        owner_tok, owner_uid = w.auth()
        views, _ = w.call("/UserViews", owner_tok)
        vids = [v.get("Id") for v in w.items_of(views) if v.get("Id")]
        print("views:", len(vids), flush=True)
        users = w.discover_users(owner_tok, owner_uid)
        targets = [(owner_uid, owner_tok, "owner")]
        for u in users:
            if u.get("id") == owner_uid:
                continue
            slug = _match_persona_slug(pins, u.get("name"))
            if not slug or not pins[slug].get("pin"):
                print("skip (no pin):", u.get("name"), flush=True)
                continue
            ph = _pin_hash(pins[slug]["pin"])
            cached = ptoks.get(slug)
            tok = cached.get("token") if isinstance(cached, dict) and cached.get("pin_hash") == ph else None
            if tok:
                try:
                    w.call("/Users/Me", tok, timeout=15)
                except Exception as exc:
                    if w._is_auth_error(exc):
                        tok = None
            if not tok:
                time.sleep(0.3)
                tok = login(w, slug, pins[slug]["pin"])
            if tok:
                targets.append((u["id"], tok, u.get("name")))
        print("users:", [(t[2], t[0][:8]) for t in targets], flush=True)

        stats = {"MISS": 0, "HIT": 0, "STALE": 0, "BYPASS": 0, "other": 0, "err": 0}
        for uid, token, name in targets:
            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
            urls = _build_urls(uid, vids, now_iso)
            t0 = time.time()
            bad = []

            def one(p, tok=token):
                try:
                    return get(p, tok)
                except Exception as exc:
                    return ("ERR", str(exc)[:60], 0)

            with ThreadPoolExecutor(max_workers=10) as ex:
                for st, cache, _n in ex.map(one, urls):
                    if st == 200:
                        stats[cache if cache in ("MISS", "HIT", "STALE", "BYPASS") else "other"] += 1
                    else:
                        stats["err"] += 1
                        if len(bad) < 3:
                            bad.append((st, cache))
            print("%-10s %3d reqs in %.1fs, bad=%s" % (name, len(urls), time.time() - t0, bad), flush=True)
        print("stats:", stats, flush=True)
        return 1 if stats["err"] else 0
    finally:
        try:
            lock_fh.close()
        except OSError:
            pass


def _selftest():
    pins = {"komal": {"name": "Komal", "pin": "123456"}}
    assert _match_persona_slug(pins, "KOMAL") == "komal"
    assert _match_persona_slug(pins, "komal") == "komal"
    assert _match_persona_slug(pins, "nobody") is None
    urls = _build_urls("u 1", ["v/1", "v2"], "2027-01-01T00:00:00.000Z")
    assert len(urls) == 4
    assert "userId=u%201&ParentId=v%2F1" in urls[0], urls[0]
    assert "MaxPremiereDate=2027-01-01T00%3A00%3A00.000Z" in urls[1], urls[1]
    print("selftest OK")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _selftest()
        sys.exit(0)
    sys.exit(main())
