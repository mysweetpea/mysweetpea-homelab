"""Pre-warm the library-tile cache (both shapes) for every member.

Replays the exact Smart-TV boot shapes (from the 23:22 nginx log) so the next
TV launch is all HITs: 170 libraries x 2 shapes per user, 3h TTL entries in
the aios_api zone (served stale + refreshed in background after that).
"""
import fcntl, json, os, socket, ssl, sys, time, http.client
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import quote
import importlib.util

spec = importlib.util.spec_from_file_location("warmer", "/root/aiostreams-warmer.py")
w = importlib.util.module_from_spec(spec); spec.loader.exec_module(w)
cfg = json.load(open("/opt/moonbase-lite/config.json"))
w.MOUNT = "/%s/%s" % (cfg["config_uuid"], open("/opt/aiostreams/.warm-encpw").read().strip())
pins = json.load(open("/opt/moonbase-lite/data/pins.json"))

HOST = "moonfin.mysweetpea.cc"
F64 = "DateCreated%2CPremiereDate%2CPrimaryImageAspectRatio%2COfficialRating%2COverview%2CGenres%2CGenreItems%2CProductionYear%2CRunTimeTicks%2CCommunityRating%2CCriticRating%2CProviderIds%2CImageTags%2CBackdropImageTags%2CParentBackdropImageTags%2CParentBackdropItemId%2CParentThumbItemId%2CParentLogoItemId%2CParentLogoImageTag%2CSeriesPrimaryImageTag%2CParentPrimaryImageTag%2CSeriesName%2CSeriesId%2CParentIndexNumber%2CIndexNumber%2CUserData%2CAlbumArtist%2CAlbumId%2CAlbumPrimaryImageTag"


class SNIConn(http.client.HTTPSConnection):
    def __init__(self, timeout=60):
        ctx = ssl.create_default_context()
        super().__init__("127.0.0.1", 443, timeout=timeout, context=ctx)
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


def login(slug, pin):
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
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another prewarm run is active; exiting", flush=True)
        return 1
    owner_tok, owner_uid = w.auth()
    tok = owner_tok
    views, _ = w.call("/UserViews", tok)
    vids = [v.get("Id") for v in w.items_of(views) if v.get("Id")]
    print("views:", len(vids), flush=True)
    users = w.discover_users(tok, owner_uid)
    targets = [(owner_uid, owner_tok, "owner")]
    for u in users:
        if u.get("id") == owner_uid:
            continue
        slug = next((s for s, e in pins.items() if isinstance(e, dict) and e.get("name") == u.get("name")), None)
        if not slug or not pins[slug].get("pin"):
            print("skip (no pin):", u.get("name"), flush=True); continue
        t = login(slug, pins[slug]["pin"])
        if t:
            targets.append((u["id"], t, u.get("name")))
    print("users:", [(t[2], t[0][:8]) for t in targets], flush=True)

    stats = {"MISS": 0, "HIT": 0, "STALE": 0, "BYPASS": 0, "other": 0, "err": 0}

    for uid, token, name in targets:
        now = quote(datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z", safe=".")
        urls = []
        for vid in vids:
            urls.append("/Items/Latest?userId=%s&ParentId=%s&Limit=64&Fields=%s&ImageTypeLimit=1&GroupItems=true" % (uid, vid, F64))
            urls.append("/Items?userId=%s&IncludeItemTypes=Movie,Series&Recursive=true&ParentId=%s&Limit=16&Fields=%s&ImageTypeLimit=1&SortBy=PremiereDate&SortOrder=Descending&MaxPremiereDate=%s&Filters=IsUnplayed" % (uid, vid, F64, now))
        t0 = time.time()
        bad = []
        def one(p):
            try:
                return get(p, token)
            except Exception as exc:
                return ("ERR", str(exc)[:60], 0)
        with ThreadPoolExecutor(max_workers=10) as ex:
            for res in ex.map(one, urls):
                st, cache, n = res
                if st == 200:
                    stats[cache if cache in ("MISS", "HIT", "STALE", "BYPASS") else "other"] += 1
                else:
                    stats["err"] += 1
                    if len(bad) < 3:
                        bad.append((st, cache))
        print("%-10s %3d reqs in %.1fs, bad=%s" % (name, len(urls), time.time() - t0, bad), flush=True)
    print("stats:", stats, flush=True)
    return 1 if stats["err"] else 0


if __name__ == "__main__":
    sys.exit(main())
