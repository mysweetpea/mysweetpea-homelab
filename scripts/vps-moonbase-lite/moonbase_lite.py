#!/usr/bin/env python3
"""moonbase-lite: Moonfin /Moonfin/* shim for AIOStreams media servers.

Serves the subset of the Moonbase plugin surface that Moonfin clients call,
for servers that run AIOStreams instead of Jellyfin+Moonbase. Stdlib only.

Endpoints (all under /Moonfin/):
  GET  Ping                        -> feature flags + fleet default profile
  GET  Defaults                    -> fleet default profile (flat)
  GET  Settings                    -> caller's scoped settings object
  GET  Settings/Resolved/{scope}   -> flat merged profile (defaults<-global<-scope)
  POST Settings/Profile/{scope}    -> merge a flat profile into a scope
  POST Settings                    -> merge a full scoped object (legacy client path)
  DELETE Settings                  -> reset caller's scopes
  DELETE Settings/Profile/{scope}  -> reset one scope
  POST Admin/PushDefaults          -> merge fleet defaults into all user files
  POST Admin/Themes               -> save a theme JSON (admin)
  GET  Themes                      -> array of full theme JSONs
  GET  Themes/{id}                 -> one theme JSON
  GET  Messages                    -> {items:[...]} filtered for the caller
  POST Notifications/Prefs        -> store per-user notification prefs
  GET  Settings/Stream            -> SSE: settingsUpdated / themesChanged + heartbeats
  GET  Web/loader.js, Web/config.json -> web-client stubs
  GET  Tmdb/NextEpisode           -> TMDB next_episode_to_air (needs tmdb.key)
  GET  Tmdb/EpisodeRating         -> TMDB episode vote_average (needs tmdb.key)
  POST/DELETE Notifications/Register -> accepted no-op (no push delivery here)
  GET  Tmdb/ProductionCompanies   -> companies+networks [{id,name,hasLogo}] (needs tmdb.key)
  GET  Tmdb/StudioImage/{id}      -> PNG logo bytes (negative id = TV network)
  GET  Tmdb/Reviews             -> TMDB user reviews (Moonfin 3.0 detail pages)
  GET  Tmdb/PersonLinks         -> person homepage + social links
  GET/PUT/DELETE Pin            -> app-lock PINs (Moonfin 3.0, 4-12 digits, per uid)
  POST Pin/Verify               -> check the app-lock PIN (5-strike/60s lockout)
  DELETE Users/{uid}/Pin        -> self or admin: clear a forgotten app PIN

Auth: the client's Authorization header (or ?ApiKey= query token, for image
widgets that cannot set headers) is validated against the AIOStreams
server's /Users/Me (loopback). Results cached 10 min. Network failure to
AIOStreams = fail open (single-user homelab; nginx fronts this anyway).

State lives in DATA_DIR (default /opt/moonbase-lite/data):
  defaults.json          flat fleet profile
  users/<key>.json       {schemaVersion, global:{}, desktop:{}, mobile:{}, tv:{}}
  messages.json          [ {id,title,body,color,delivery,audience,targetUserIds,
                            actionLabel,actionUrl,startUtc,endUtc,createdUtc} ]
  notifications/<key>.json
  themes/<id>.json       full theme JSONs served to clients
  mdblist-cache.json     upstream cache

# ponytail: single-user/household scale, in-memory SSE registry, file-per-user
# JSON; swap for SQLite if any of that ever grows teeth.
"""
from __future__ import annotations

import base64
import fcntl
from collections import OrderedDict
import hashlib
import hmac
import json
import math
import os
import queue
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(BASE, "config.json")
DEFAULT_CFG = {
    "port": 3002,
    "aios_url": "http://127.0.0.1:3000",
    "mdblist_key": "",
    "server_url": "https://aiostreams.mysweetpea.cc/jellyfin",
    "version": "moonbase-lite-1.0",
    "avatar_dir": "/var/www/aiostreams/avatars",
    "avatar_base": "https://aiostreams.mysweetpea.cc/avatars",
}
CFG = dict(DEFAULT_CFG)
if os.path.exists(CFG_PATH):
    try:
        with open(CFG_PATH, "r", encoding="utf-8") as _cfg_fh:
            _loaded_cfg = json.load(_cfg_fh)
        if isinstance(_loaded_cfg, dict):
            CFG.update(_loaded_cfg)
    except Exception as exc:  # keep booting on a broken config
        print(f"config.json unreadable ({exc}); using defaults", flush=True)

DATA_DIR = CFG.get("data_dir") or os.path.join(BASE, "data")
for sub in ("users", "notifications", "themes"):
    os.makedirs(os.path.join(DATA_DIR, sub), exist_ok=True)

SCOPES = ("global", "desktop", "mobile", "tv")
SCHEMA_VERSION = 1
_io_lock = threading.RLock()
_settings_lock = threading.Lock()   # settings read-modify-write transactions
_config_lock = threading.Lock()     # aios config GET->modify->PUT transactions
_app_pin_lock = threading.Lock()    # app-pin read-modify-write
_pin_fails_lock = threading.Lock()  # lockout counters
_subscribers: "list[queue.Queue]" = []
_subs_lock = threading.Lock()
_MAX_SSE = 200
_auth_cache: "OrderedDict[str, tuple[float, dict | None]]" = OrderedDict()
_auth_cache_lock = threading.Lock()
_AUTH_CACHE_MAX = 2000
_PLAYLIST_ITEMS_RE = re.compile(r"(?:^|/)Playlists/([^/]+)/Items$")
_rows_lock = threading.Lock()
_USER_ROWS_MAX = 256
_rows_cache: dict = {"mtime": None, "doc": None}
_user_rows_cache: "OrderedDict[str, tuple]" = OrderedDict()
_MAX_UPSTREAM_AVATAR = 5 * 1024 * 1024
_LANG_TAG_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,2}$")


# --------------------------------------------------------------------------
# storage helpers
# --------------------------------------------------------------------------
def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default
    except Exception:
        return default


def _write_json(path, data, check_existing=True):
    tmp = "%s.%d.%d.%s.tmp" % (path, os.getpid(), threading.get_ident(), secrets.token_hex(4))
    with _io_lock:
        try:
            with open(tmp, "x", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
                fh.flush()
                os.fsync(fh.fileno())
            if check_existing:
                try:
                    with open(path, "r", encoding="utf-8") as fh:
                        json.load(fh)
                except FileNotFoundError:
                    pass
                except (json.JSONDecodeError, UnicodeDecodeError):
                    bak = "%s.corrupt-%d-%s" % (path, int(time.time()), secrets.token_hex(4))
                    try:
                        # Hardlink keeps path readable until os.replace swaps it atomically.
                        os.link(path, bak)
                        print("WARN backing up unparseable %s -> %s" % (path, bak), flush=True)
                    except Exception as exc:
                        raise RuntimeError("refusing to overwrite unparseable %s: %s" % (path, exc)) from exc
            os.replace(tmp, path)
            parent = os.path.dirname(path) or "."
            try:
                dfd = os.open(parent, os.O_RDONLY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
            except OSError:
                pass
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def _user_key(uid: str) -> str:
    if not isinstance(uid, str) or not uid:
        raise ValueError("invalid uid")
    return hashlib.sha1(uid.encode("utf-8")).hexdigest()[:16]


def user_path(uid: str) -> str:
    return os.path.join(DATA_DIR, "users", _user_key(uid) + ".json")


def load_user(uid: str) -> dict:
    doc = _read_json(user_path(uid), None)
    if not isinstance(doc, dict):
        doc = {"schemaVersion": SCHEMA_VERSION}
    for scope in SCOPES:
        if not isinstance(doc.get(scope), dict):
            doc[scope] = {}
    return doc


# Shared with moonfin-for-you.py / moonfin-taste.py (root cron). NOT in /tmp:
# fs.protected_regular makes a root O_CREAT open of a file owned by another
# user (ubuntu) fail with EACCES in a sticky world-writable dir, so the 07:20
# job could not take this lock. The data dir is ubuntu-owned and not sticky.
_USERS_LOCK = os.path.join(DATA_DIR, ".users.lock")


def _users_lock_fh():
    fd = os.open(_USERS_LOCK, os.O_CREAT | os.O_RDWR, 0o666)
    try:
        os.fchmod(fd, 0o666)
    except OSError:
        pass
    lf = os.fdopen(fd, "w")
    fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
    return lf


def save_user(uid: str, doc: dict):
    doc["schemaVersion"] = SCHEMA_VERSION
    doc["lastUpdated"] = int(time.time() * 1000)
    with _io_lock:
        try:
            with _users_lock_fh():
                _write_json(user_path(uid), doc)
        except OSError:
            _write_json(user_path(uid), doc)


def merge_flat(dst: dict, src: dict) -> dict:
    # null means "inherit", so nulls never overwrite (matches Moonbase merge).
    if not isinstance(src, dict):
        return dst
    for k, v in src.items():
        if v is not None:
            dst[k] = v
    return dst


def load_defaults() -> dict:
    d = _read_json(os.path.join(DATA_DIR, "defaults.json"), {})
    return d if isinstance(d, dict) else {}


# Fleet-wide policy pins: merged LAST, on top of defaults + user scopes, so a
# device profile push can never revert them for anyone (owner directive
# 2026-10-14: episode rows show the episode's own still/frame, not series art;
# recommendations come from the server). Mirror of these values lives in
# seed-defaults.py — keep both in sync.
PINS = {
    # Episodes show their own Primary image (a frame from that episode).
    "homeImageUseSeriesImage": False,
    # CW row must be thumb-type or the client substitutes series art for episodes.
    "homeImageTypeContinueWatching": "thumb",
    # "Since you watched" recs from the server's /Items/{id}/Similar (verified on aios).
    "sinceYouWatchedSource": "server",
    "sinceYouWatchedNumRows": 5,
    "sinceYouWatched4Enabled": True,
    "sinceYouWatched5Enabled": True,
    # Similar tab + syw rows: server /Similar (60 items) instead of client-side 20-cap local algo.
    "recommendationSystemSource": "server",
    "genresRowSortBy": "communityRating",
    "genresRowSortOrder": "descending",
    "genresRowItemFilter": "both",
    # Client gates pluginDynamic playlist/genre rows on these toggles too
    # (home_view_model visibleConfigs filter) - without them rows are
    # dropped BEFORE any fetch. Root cause of the no-rows bug 2026-10-16.
    "displayPlaylistsRows": True,
    "displayGenresRows": True,

    # Classic Moonfin media bar style instead of the Aya style (owner directive).
    "mediaBarMode": "moonfin",
}

# Per-scope pins, merged AFTER the user file so device pushes cannot undo them.
# Phones get the bottom nav bar: the top pill is a horizontally scrolling row,
# so on a narrow screen Genres/Favorites sit off-screen (owner report 2026-10-17).
# Bottom bar fits Home/Search/Genres/Favorites/Settings inline (maxInline = 5).
# TVs get the TV-native layout: carousel rows (66px focused title, 26px
# episode name, overview panel) because the phone's v2 modern rows draw 22px
# titles the Samsung TV member could not read at 10ft, and a labelled text tab
# bar (Home/Genres/Favorites/Libraries/Settings + Search) because the icon-only
# top pill is tiny and pushes Favorites out of view. Watch Parties is hidden on
# TV to keep the tab row short.
# 2026-12-15 fleet design pass (owner direction):
#   TV      Netflix-style home: the banner media bar (wide card across the top,
#           rows visible below) instead of the full-screen hero everyone asked
#           to shrink; hover/focus preview = trailer (media clips hit AIOStreams'
#           501 master.m3u8 because it does no HLS transcode).
#   Desktop AIOStreams-style: labelled left sidebar; larger home-row artwork
#           (extraLarge); Obsidian glass; hover preview = trailer.
#   Mobile  Netflix-style phone home: full-bleed billboard (moonfin bar ~55% of
#           the screen), portrait poster rows, one merged Continue Watching row,
#           bottom dock pill; preview = trailer (iOS uses master.m3u8 -> 501).
SCOPE_PINS = {
    "tv": {
        "navbarPosition": "top",
        "topNavbarStyle": "tabline",
        "homeRowsStyle": "carousel",
        "homeRowInfoOverlay": True,
        "showSyncPlayButton": False,
        "posterSize": "large",
        # Netflix-style home: wide banner card, first row visible underneath.
        "mediaBarMode": "banner",
        # Focus/hover preview plays the title's YouTube trailer; the media
        # preview path (master.m3u8) is 501 on the AIOStreams mount.
        "mediaPreviewMode": "trailer",
        "episodePreviewEnabled": True,
        # All members are English speakers who want the anime sub experience:
        # start on the title's original audio (AIOStreams flags the original
        # track IsOriginal), fall back to English, subtitles English. Members
        # can still switch to the English dub in the player's track menu.
        "defaultAudioLanguage": "originallanguage",
        "fallbackAudioLanguage": "eng",
        "defaultSubtitleLanguage": "eng",
        # Roku: keep the diagnostic tail + send the crash report to the server on
        # the launch after a crash (POST /ClientLog/Document -> captured on the
        # VPS). Without these a BrightScript crash leaves no trace to read.
        "diagnosticLoggingEnabled": True,
        "crashReportsEnabled": True,
    },
    "desktop": {
        # AIOStreams-style labelled sidebar instead of the icon-only top bar.
        "navbarPosition": "left",
        "sidebarStyle": "classic",
        # Home-row artwork was too small on desktop scopes (owner report).
        "posterSize": "extraLarge",
        "desktopUiScale": "large",
        "homeRowsStyle": "v2",
        "fullScreenRows": True,
        "visualTheme": "glass",
        "customThemeId": "mysweetpea_obsidian",
        # Focus/hover preview = the title's trailer; media clips are 501 here.
        "mediaPreviewMode": "trailer",
        "episodePreviewEnabled": True,
        # Normalise stale desktop scopes back to the family look.
        "mediaBarMode": "moonfin",
        "mediaBarOpacity": 80,
        "mediaBarIntervalMs": 12000,
        "mediaBarSourceType": "recentlyReleased",
        "mediaBarRowPeek": False,
        "navbarOpacity": 85,
        "navbarColor": "indigo",
        "homeRowInfoOverlay": False,
        "hideHomeMediaDescription": False,
        "displayGenresRows": True,
        "displayPlaylistsRows": True,
        "displayRewatchRow": True,
        "displayFavoritesRows": False,
        "displaySinceYouWatchedRows": True,
    },
    "mobile": {
        "navbarPosition": "bottom",
        "bottomNavbarStyle": "dock",
        "showGenresButton": True,
        # 2.5.x has no "server" option for recommendationSystemSource (enum is
        # local|online), so the server pin is silently skipped and the Similar
        # tab uses the client-side 20-item algo. "online" makes the client try
        # Seerr/TMDb (both absent -> empty) and fall through to
        # /Items/{id}/Similar, which is the shim's v4 list. 2.7.x keeps "server".
        "recommendationSystemSource": "online",
        # Netflix-style phone home: billboard hero (~55% of the screen),
        # portrait poster rows, one merged Continue Watching row, bottom dock.
        "homeRowsStyle": "v2",
        "mediaBarMode": "moonfin",
        "posterSize": "large",
        "desktopUiScale": "large",
        "mergeContinueWatchingNextUp": True,
        "homeImageTypeContinueWatching": "thumb",
        "homeRowInfoOverlay": False,
        "visualTheme": "glass",
        "customThemeId": "mysweetpea_obsidian",
        # iOS preview uses HLS (master.m3u8 -> 501 on AIOStreams); trailers work.
        "mediaPreviewMode": "trailer",
        "episodePreviewEnabled": True,
        "mediaBarOpacity": 80,
        "mediaBarIntervalMs": 12000,
        "navbarOpacity": 85,
        "navbarColor": "indigo",
        "displayGenresRows": True,
        "displayPlaylistsRows": True,
        "displayRewatchRow": True,
        "displayFavoritesRows": False,
        "displaySinceYouWatchedRows": True,
    },
}


# Smart-TV matches a picked row's serverId against the server it is signed
# into with plain string equality (utils/pickedRows.isActiveServerRow), and
# Core compares normalized base URLs the same way. The layout written by Core
# stamps the mount host on every plugin row, while a TV may sign in at the
# short alias, the bare aiostreams host, or a /jellyfin/<uuid>/<encpw> mount
# URL. A single hard-coded alias only matches the clients on that alias, so
# the row serverId is derived from the request itself (Host header + the path
# prefix the client used before /Moonfin/) and rewritten to that on every
# read. Layout edits still flow through because sections stay derived from
# global/defaults.
TV_ROW_SERVER = "https://moonfin.mysweetpea.cc"
ROW_SERVER_HOSTS = ("moonfin.mysweetpea.cc", "aiostreams.mysweetpea.cc")


def _row_server_for_request(host, orig_uri) -> str:
    """Base URL the requesting client is signed in at (scheme+host+prefix)."""
    host = (host or "").strip().split(":")[0].strip().lower()
    if host not in ROW_SERVER_HOSTS:
        return TV_ROW_SERVER
    prefix = ""
    path = re.split(r"[?#]", orig_uri or "", maxsplit=1)[0]
    m = re.search(r"/moonfin(?:/|$)", path, re.I)
    if m and m.start() > 0:
        cand = path[:m.start()].rstrip("/")
        if (cand.startswith("/") and not cand.startswith("//")
                and "\\" not in cand
                and not re.search(r"[\s\x00-\x1f\x7f]", cand)
                and ".." not in cand.split("/")):
            prefix = cand
    return "https://" + host + prefix


def _tv_alias_sections(sections, row_server=TV_ROW_SERVER):
    if not isinstance(sections, list) or not sections:
        return sections
    out = []
    for s in sections:
        if isinstance(s, dict):
            sid = s.get("serverId")
            if isinstance(sid, str):
                sid_host = (urllib.parse.urlparse(sid).hostname or "").lower()
                if sid_host in ROW_SERVER_HOSTS:
                    s = dict(s)
                    s["serverId"] = row_server or TV_ROW_SERVER
        out.append(s)
    return out


def _tv_home_sections(doc: dict, row_server=TV_ROW_SERVER):
    glob = doc.get("global") if isinstance(doc, dict) else None
    secs = glob.get("homeSections") if isinstance(glob, dict) else None
    if not isinstance(secs, list) or not secs:
        secs = (load_defaults() or {}).get("homeSections")
    return _tv_alias_sections(secs, row_server)


def resolve_profile(uid: str, scope: str, row_server: str = "") -> dict:
    out: dict = {}
    merge_flat(out, load_defaults())
    doc = load_user(uid)
    merge_flat(out, doc.get("global", {}))
    if scope in ("desktop", "mobile", "tv"):
        merge_flat(out, doc.get(scope, {}))
    merge_flat(out, PINS)
    merge_flat(out, SCOPE_PINS.get(scope, {}))
    if (scope == "tv" or row_server) and isinstance(out.get("homeSections"), list) and out["homeSections"]:
        out["homeSections"] = _tv_alias_sections(out["homeSections"], row_server)
    return out


def load_messages() -> list:
    m = _read_json(os.path.join(DATA_DIR, "messages.json"), [])
    return m if isinstance(m, list) else []


# --------------------------------------------------------------------------
# auth: validate caller token against AIOStreams /Users/Me
# --------------------------------------------------------------------------
def _http_get_json(url: str, headers: dict, timeout: int = 8):
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _auth_cache_put(key: str, exp: float, user):
    with _auth_cache_lock:
        _auth_cache[key] = (exp, user)
        _auth_cache.move_to_end(key)
        while len(_auth_cache) > _AUTH_CACHE_MAX:
            _auth_cache.popitem(last=False)


def whoami(auth_header: str):
    """-> (user_dict|None, ok). FAIL CLOSED: any upstream error rejects the
    caller (per-user settings/PINs and credential-bearing files must never be
    reachable through a shared 'anonymous'). Upstream errors are NOT cached,
    so the next request retries immediately; definitive 401/403/404 are."""
    if not isinstance(auth_header, str) or not auth_header or "\r" in auth_header or "\n" in auth_header:
        return None, False
    key = hashlib.sha256(auth_header.encode("utf-8", "ignore")).hexdigest()
    now = time.monotonic()
    with _auth_cache_lock:
        hit = _auth_cache.get(key)
        if hit and now < hit[0]:
            _auth_cache.move_to_end(key)
            return hit[1], hit[1] is not None
    url = CFG["aios_url"].rstrip("/") + "/jellyfin/Users/Me"
    try:
        data = _http_get_json(url, {"Authorization": auth_header})
        if not isinstance(data, dict):
            return None, False
        uid = str(data.get("Id") or data.get("id") or "")
        if not uid:
            return None, False
        user = {"id": uid,
                "name": data.get("Name") or data.get("name") or "",
                "persona": bool(data.get("Persona") or data.get("persona"))}
        _auth_cache_put(key, now + 600.0, user)
        return user, True
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            _auth_cache_put(key, now + 600.0, None)
        elif exc.code == 404:
            _auth_cache_put(key, now + 30.0, None)
        else:
            print(f"whoami upstream {exc.code}; rejecting (not cached)", flush=True)
        return None, False
    except ValueError:
        _auth_cache_put(key, now + 30.0, None)
        return None, False
    except Exception as exc:
        print(f"whoami unreachable ({exc}); rejecting (not cached)", flush=True)
        return None, False


# --------------------------------------------------------------------------
# persona directory: uid -> persona display name, primary uid, admin detection
# --------------------------------------------------------------------------
_persona_dir = {"ts": 0.0, "fail_ts": 0.0, "map": {}, "primary": ""}
_persona_dir_lock = threading.Lock()
_persona_refresh_lock = threading.Lock()
_service_token = {"ts": 0.0, "fail_ts": 0.0, "tok": ""}
_service_token_lock = threading.Lock()
_pin_fails = {}
_PIN_FAILS_MAX = 2000


def _service_token_get():
    with _service_token_lock:
        now = time.monotonic()
        if _service_token["tok"] and now - _service_token["ts"] < 3000.0:
            return _service_token["tok"]
        if _service_token["fail_ts"] and now - _service_token["fail_ts"] < 30.0:
            return ""
    uuid = CFG.get("config_uuid")
    pw = CFG.get("config_password")
    if not uuid or not pw:
        return ""
    body = json.dumps({"Username": uuid, "Pw": pw}).encode()
    req = urllib.request.Request(
        CFG["aios_url"].rstrip("/") + "/jellyfin/Users/AuthenticateByName",
        data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        tok = data.get("AccessToken") if isinstance(data, dict) else None
        if not isinstance(tok, str) or not tok:
            raise ValueError("missing AccessToken in AuthenticateByName response")
    except Exception:
        with _service_token_lock:
            _service_token["fail_ts"] = time.monotonic()
        raise
    with _service_token_lock:
        _service_token.update(ts=time.monotonic(), fail_ts=0.0, tok=tok)
    return tok


# --------------------------------------------------------------------------
# Quick Connect — TV sign-in without typing a PIN on a remote.
# Flow: the TV POSTs Initiate and shows the Code; a signed-in device POSTs
# Connect with that code; the TV polls Authenticate and gets a session.
# Pending requests live in memory only, expire in 5 minutes and are single-use,
# so a shim restart just invalidates them (nothing worth persisting).
_QC = {}
_QC_LOCK = threading.Lock()
_QC_TTL = 300
_QC_MAX = 200
# Where a Quick Connect code is approved: the dashboard's member page (OIDC
# login, then one tap). Sent as VerificationUri/VerificationUriComplete on
# Initiate (the device-code extras Moonfin clients read): Core's QR, the
# "open this link" line and the Tizen QR (which builds <server>/web/#/quickconnect
# itself) all end up there.
QC_APPROVE_URL = "https://dashboard.mysweetpea.cc/quickconnect"

def _qc_find_secret(secret):
    """Look up a pending Quick Connect request by its secret ONLY (never code)."""
    if not isinstance(secret, str) or not secret:
        return None, None
    with _QC_LOCK:
        _qc_purge()
        for s, v in _QC.items():
            if hmac.compare_digest(s, secret):
                return s, v
    return None, None


def _qc_find_code(code):
    """Look up a pending Quick Connect request by its 6-digit code ONLY."""
    if not isinstance(code, str) or not code:
        return None, None
    with _QC_LOCK:
        _qc_purge()
        for s, v in _QC.items():
            if hmac.compare_digest(v["code"], code):
                return s, v
    return None, None



def _qc_purge():
    now = time.time()
    for k in [k for k, v in _QC.items() if v["exp"] < now]:
        _QC.pop(k, None)


def _qc_new():
    with _QC_LOCK:
        _qc_purge()
        if len(_QC) >= _QC_MAX:
            oldest = min(_QC.items(), key=lambda kv: kv[1]["born"])[0]
            _QC.pop(oldest, None)
        taken = {v["code"] for v in _QC.values()}
        code = None
        for _ in range(100):
            c = "%06d" % secrets.randbelow(1000000)
            if c not in taken:
                code = c
                break
        if code is None:
            raise RuntimeError("quickconnect code pool exhausted")
        secret = secrets.token_hex(16)
        now = time.time()
        _QC[secret] = {"code": code, "uid": None, "name": None,
                       "exp": now + _QC_TTL, "born": now}
        return secret, code


def _qc_find(key, allow_code=True):
    """Look a pending request up by secret, or by the code the TV displays."""
    if not isinstance(key, str) or not key:
        return None, None
    with _QC_LOCK:
        _qc_purge()
        for s, v in _QC.items():
            if hmac.compare_digest(s, key):
                return s, v
        if allow_code:
            for s, v in _QC.items():
                if hmac.compare_digest(v["code"], key):
                    return s, v
    return None, None


def _qc_approver_name(caller, uid):
    """The persona that will own the session an approval mints."""
    name = caller.get("persona") if isinstance(caller, dict) else ""
    if isinstance(name, str) and name:
        return name
    # A token that resolves to the PRIMARY account has no persona; check the
    # directory by uid (covers a persona provisioned since the cached snapshot).
    # Refuse rather than sign the new device in as the service account.
    try:
        d = persona_directory(force=True)
        if not d.get("primary"):
            return ""
        for puid, pname in (d.get("map") or {}).items():
            if puid == uid:
                return str(pname or "")
    except Exception:
        pass
    return ""


def _http_post_json(url, payload, headers=None, timeout=8):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8") or "{}")


def _qc_session(name):
    """Mint a Jellyfin session for an approved Quick Connect request.

    The primary account reuses the service token. A persona authenticates with
    its PIN on the MOUNT lane — the bare lane rejects persona+PIN, the same rule
    Moonfin's own PIN screen follows — so the shim reproduces exactly what the
    TV would have sent, minus the typing.
    """
    base = CFG["aios_url"].rstrip("/")
    if not isinstance(name, str):
        return None
    if not name:
        try:
            tok = _service_token_get()
            if not tok:
                return None
            me = _http_get_json(base + "/jellyfin/Users/Me",
                                {"Authorization": 'MediaBrowser Token="%s"' % tok})
            if not isinstance(me, dict) or not me.get("Id"):
                return None
            return {"AccessToken": tok, "User": me}
        except Exception as exc:
            print("quickconnect: primary mint failed: %s" % exc, flush=True)
            return None
    pin = str((pins_record(name) or {}).get("pin") or "")
    if not pin:
        print("quickconnect: no PIN on file for %r" % name, flush=True)
        return None
    uuid_seg = str(CFG.get("config_uuid") or "")
    tok_seg = str(CFG.get("mount_token") or "")
    lane = base + ("/jellyfin/%s/%s" % (
                       urllib.parse.quote(uuid_seg, safe=""),
                       urllib.parse.quote(tok_seg, safe=""))
                   if (uuid_seg and tok_seg) else "/jellyfin")
    hdr = ('MediaBrowser Token="", Client="Moonfin", Device="Quick Connect", '
           'DeviceId="quickconnect", Version="1"')
    # AIOStreams rate-limits logins per source IP, and every persona sign-in
    # arrives from this host, so a 429 here is normal traffic — retry briefly
    # instead of failing the member's approval.
    for attempt in range(3):
        try:
            res = _http_post_json(lane + "/Users/AuthenticateByName",
                                  {"Username": name, "Pw": pin},
                                  {"Authorization": hdr})
            if isinstance(res, dict) and isinstance(res.get("AccessToken"), str) and res["AccessToken"]:
                return res
            return None
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < 2:
                time.sleep(2 + attempt * 3)
                continue
            print("quickconnect: mint failed: HTTP %s" % exc.code, flush=True)
            return None
        except Exception as exc:
            print("quickconnect: mint failed: %s" % exc, flush=True)
            return None


def _set_profile_avatar_url(target_name, new_url):
    """Set or restore this persona's native AIOStreams profile.avatar URL.

    AIOStreams derives PrimaryImageTag = hash(profile.avatar) on /Users and
    /Users/Public, and serves /Users/<uid>/Images/Primary from it. Rotating the URL
    with ?v=<content-hash> rotates PrimaryImageTag so every client refetches.

    Default (new_url=None) always lands on this persona's unique generated
    AIOStreams identicon (make_avatar_png -> /avatars/<id>.png), never a broken
    URL — even if no backup existed or the PNG file was removed. Under _config_lock.
    -> (ok, error)
    """
    try:
        with _config_lock:
            user_data = _aios_user_data(_aios_config_request("GET"))
            plist = _persona_list(user_data)
            if not isinstance(plist, list):
                return False, "profiles list missing"
            low = str(target_name or "").strip().lower()
            prof = next((p for p in plist if isinstance(p, dict)
                         and str(p.get("name") or "").strip().lower() == low), None)
            if prof is None:
                prof = next((p for p in plist if isinstance(p, dict)
                             and str(p.get("id") or "").strip().lower() == low), None)
            if prof is None:
                return False, "matching profile not found"
            id_slug = _avatar_slug(str(prof.get("id") or ""))[:64]
            name_slug = _avatar_slug(target_name)[:64]
            mdir = os.path.join(DATA_DIR, "avatars-meta")
            meta_paths = []
            for s in (id_slug, name_slug):
                if s:
                    p = os.path.join(mdir, s + ".url")
                    if p not in meta_paths:
                        meta_paths.append(p)
            if new_url is None:
                orig = None
                for mp in meta_paths:
                    if orig is None and os.path.isfile(mp):
                        try:
                            orig = open(mp, encoding="utf-8").read().strip() or None
                        except OSError:
                            orig = None
                for mp in meta_paths:
                    try:
                        os.remove(mp)
                    except OSError:
                        pass
                prof_name = str(prof.get("name") or target_name or prof.get("id") or "")
                av_dir = str(CFG.get("avatar_dir") or "/var/www/aiostreams/avatars")
                restored = None
                if orig:
                    m_loc = re.search(r"/avatars/([A-Za-z0-9_-]{1,64})\.png$", orig)
                    if m_loc and not os.path.isfile(os.path.join(av_dir, m_loc.group(1) + ".png")):
                        restored = make_avatar_png(m_loc.group(1), prof_name)
                    else:
                        restored = orig
                if not restored:
                    pid_for_av = str(prof.get("id") or target_name)
                    restored = make_avatar_png(pid_for_av, prof_name)
                if not restored:
                    return False, "default avatar generation failed"
                prof["avatar"] = restored
            else:
                cur_av = str(prof.get("avatar") or "")
                if cur_av and "/member-avatars/" not in cur_av:
                    target_mp = next((p for p in meta_paths if p), None)
                    if target_mp and not any(os.path.isfile(p) for p in meta_paths):
                        try:
                            os.makedirs(mdir, exist_ok=True)
                            with open(target_mp, "w", encoding="utf-8") as fh:
                                fh.write(cur_av)
                        except OSError:
                            pass
                prof["avatar"] = new_url
            _aios_config_request("PUT", {"config": user_data})
        return True, None
    except Exception as exc:
        return False, str(exc)


def _avatar_slug(name):
    return re.sub(r"[^a-z0-9_-]+", "_", (name or "").strip().lower()).strip("_")


def _avatar_name_for_uid(uid):
    """uid -> display name, straight out of the persona directory."""
    d = persona_directory()
    return str((d.get("map") or {}).get(uid) or "")


def _persona_snapshot():
    with _persona_dir_lock:
        return {
            "ts": _persona_dir["ts"],
            "fail_ts": _persona_dir["fail_ts"],
            "map": dict(_persona_dir["map"]),
            "primary": _persona_dir["primary"],
        }


def _persona_invalidate():
    with _persona_dir_lock:
        _persona_dir["ts"] = 0.0


def persona_directory(force=False):
    """uid -> persona name, plus the primary account's uid, cached 5 min.

    /Users/Me has NO persona marker, so the uid map from /Users is the only
    reliable way to tell a persona from the primary account. Fail CLOSED:
    when the directory is unavailable nobody is an admin.
    """
    now = time.monotonic()
    snap = _persona_snapshot()
    if not force and snap["primary"] and now - snap["ts"] < 300.0:
        return snap
    # A failed refresh leaves primary=None, so the guard above never
    # short-circuits — without this backoff EVERY request during an AIOStreams
    # outage re-hits /Users and /Users/Me. Stay failed-closed, retry in 30s.
    if not force and not snap["primary"] and snap["fail_ts"] and now - snap["fail_ts"] < 30.0:
        return snap
    with _persona_refresh_lock:
        now = time.monotonic()
        snap = _persona_snapshot()
        if not force and snap["primary"] and now - snap["ts"] < 300.0:
            return snap
        if not force and not snap["primary"] and snap["fail_ts"] and now - snap["fail_ts"] < 30.0:
            return snap
        try:
            tok = _service_token_get()
            if not tok:
                raise ValueError("no service token")
            auth = {"Authorization": 'MediaBrowser Token="%s"' % tok}
            base = CFG["aios_url"].rstrip("/")
            users = _http_get_json(base + "/jellyfin/Users", auth)
            me = _http_get_json(base + "/jellyfin/Users/Me", auth)
            if not isinstance(me, dict):
                raise ValueError("unexpected /Users/Me shape")
            primary = str(me.get("Id") or "")
            if not primary:
                raise ValueError("empty primary uid")
            user_rows = users.get("Items") if isinstance(users, dict) else users
            if not isinstance(user_rows, list):
                raise ValueError("unexpected /Users shape")
            m = {}
            for u in user_rows:
                if not isinstance(u, dict):
                    continue
                uid = str(u.get("Id") or "")
                if uid and uid != primary:
                    m[uid] = str(u.get("Name") or "")
            with _persona_dir_lock:
                _persona_dir.update(ts=time.monotonic(), fail_ts=0.0, map=m, primary=primary)
        except Exception as exc:
            # Names may stay cached for display, but a failed refresh must not
            # retain admin privileges: fail closed until a fresh snapshot succeeds.
            with _persona_dir_lock:
                _persona_dir["primary"] = None
                _persona_dir["fail_ts"] = time.monotonic()
            print("persona directory refresh failed: %s" % exc, flush=True)
        return _persona_snapshot()


def _pin_lock_remaining(pid):
    with _pin_fails_lock:
        rec = _pin_fails.get(pid)
        if not rec:
            return 0
        count, _first, last = rec
        if count < 5:
            return 0
        rem = 60.0 - (time.monotonic() - last)
        if rem <= 0:
            return 0
        return int(rem) + (1 if rem > int(rem) else 0)


def _pin_fail(pid):
    with _pin_fails_lock:
        now = time.monotonic()
        count, first, _last = _pin_fails.get(pid, (0, now, now))
        if now - first > 600.0:
            count, first = 0, now
        _pin_fails[pid] = (count + 1, first, now)
        if len(_pin_fails) > _PIN_FAILS_MAX:
            for k in [k for k, v in _pin_fails.items() if now - v[2] > 600.0]:
                _pin_fails.pop(k, None)
            if len(_pin_fails) > _PIN_FAILS_MAX:
                for k, _ in sorted(_pin_fails.items(), key=lambda kv: kv[1][2])[:200]:
                    _pin_fails.pop(k, None)


def _pin_clear_fails(pid):
    with _pin_fails_lock:
        _pin_fails.pop(pid, None)


# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# SSE broadcast
# --------------------------------------------------------------------------
def broadcast(event: dict):
    payload = "data: " + json.dumps(event) + "\n\n"
    with _subs_lock:
        subs = list(_subscribers)
    for q in subs:
        try:
            q.put_nowait(payload)
        except Exception:
            pass


# --------------------------------------------------------------------------
# mdblist
# --------------------------------------------------------------------------
def tmdb_key():
    """Server-side TMDB v3 key: /opt/moonbase-lite/tmdb.key (read per request so
    it can be dropped in without a restart), else config.json tmdb_key."""
    try:
        with open(os.path.join(BASE, "tmdb.key"), "r", encoding="utf-8") as fh:
            val = fh.read().strip()
            if val:
                return val
    except OSError:
        pass
    return CFG.get("tmdb_key") or ""


_ASCII_DIGITS_RE = re.compile(r"^[0-9]+$")
_SECRET_QS_RE = re.compile(r"(?i)((?:api_?key|token)=)[^&\s'\"]+")
_CACHE_LOCK = threading.Lock()
_TMDB_ERR_TTL = 60.0
_TMDB_LOGO_MAX_BYTES = 2 * 1024 * 1024


def _redact_secrets(msg) -> str:
    return _SECRET_QS_RE.sub(r"\1***", str(msg))


def _ttl_get(cache: OrderedDict, key):
    now = time.monotonic()
    with _CACHE_LOCK:
        hit = cache.get(key)
        if hit is not None:
            exp, val = hit
            if now < exp:
                cache.move_to_end(key)
                return True, val
            cache.pop(key, None)
    return False, None


def _ttl_put(cache: OrderedDict, key, val, ttl: float, maxsize: int):
    exp = time.monotonic() + ttl
    with _CACHE_LOCK:
        cache[key] = (exp, val)
        cache.move_to_end(key)
        while len(cache) > maxsize:
            cache.popitem(last=False)


_TMDB_NEXT_CACHE = OrderedDict()
_TMDB_NEXT_TTL = 6 * 3600  # matches the Moonbase plugin's NextEpisode cache


# ---- tmdb: user reviews + person external links (Moonfin 3.0) -------------
_REV_CACHE = OrderedDict()
_PERSON_CACHE = OrderedDict()


def tmdb_reviews(tmdb_id, mtype, language, key):
    """TMDB user reviews, shaped exactly like Moonfin 3.0 parseTmdbReviews."""
    kind = "tv" if mtype == "tv" else "movie"
    ck = (kind, tmdb_id, str(language or ""))
    ok, cached = _ttl_get(_REV_CACHE, ck)
    if ok:
        return cached
    url = ("https://api.themoviedb.org/3/%s/%d/reviews?api_key=%s&page=1"
           % (kind, int(tmdb_id), urllib.parse.quote(str(key), safe="")))
    if language:
        url += "&language=" + urllib.parse.quote(str(language), safe="")
    try:
        data = _http_get_json(url, {}, timeout=10)
        if not isinstance(data, dict):
            raise ValueError("unexpected TMDB reviews shape")
    except Exception as exc:
        return {"reviews": [], "error": _redact_secrets(exc)}
    out = []
    results = data.get("results") if isinstance(data.get("results"), list) else []
    for r in results[:10]:
        if not isinstance(r, dict):
            continue
        content = r.get("content") or ""
        if not content:
            continue
        det = r.get("author_details") if isinstance(r.get("author_details"), dict) else {}
        avatar = det.get("avatar_path")
        avatar_url = None
        if isinstance(avatar, str) and avatar:
            if avatar.startswith("/http"):
                cand = avatar[1:]
                if cand.startswith(("https://", "http://")):
                    avatar_url = cand
            elif avatar.startswith("/") and not avatar.startswith("//"):
                avatar_url = "https://image.tmdb.org/t/p/w45" + avatar
        out.append({
            "author": r.get("author") or "",
            "rating": det.get("rating"),
            "content": content,
            "createdAt": r.get("created_at"),
            "avatarUrl": avatar_url,
            "url": r.get("url"),
        })
    doc = {"reviews": out}
    _ttl_put(_REV_CACHE, ck, doc, 21600, 1000)
    return doc


def tmdb_person_links(tmdb_id, key):
    """Person homepage + socials, Moonfin 3.0 TmdbPersonAccounts shape."""
    ok, cached = _ttl_get(_PERSON_CACHE, tmdb_id)
    if ok:
        return cached
    url = ("https://api.themoviedb.org/3/person/%d?api_key=%s&append_to_response=external_ids"
           % (int(tmdb_id), urllib.parse.quote(str(key), safe="")))
    try:
        d = _http_get_json(url, {}, timeout=10)
        if not isinstance(d, dict):
            raise ValueError("unexpected TMDB person shape")
    except Exception as exc:
        return {"error": _redact_secrets(exc)}
    ext = d.get("external_ids") if isinstance(d.get("external_ids"), dict) else {}
    doc = {
        "imdbId": ext.get("imdb_id"),
        "homepage": d.get("homepage"),
        "instagram": ext.get("instagram_id"),
        "twitter": ext.get("twitter_id"),
        "facebook": ext.get("facebook_id"),
        "tiktok": ext.get("tiktok_id"),
        "youtube": ext.get("youtube_id"),
    }
    doc = {k: v for k, v in doc.items() if v}
    _ttl_put(_PERSON_CACHE, tmdb_id, doc, 21600, 1000)
    return doc


def tmdb_next_episode(tmdb_id: str, key: str) -> dict:
    ok, cached = _ttl_get(_TMDB_NEXT_CACHE, tmdb_id)
    if ok:
        return cached
    url = ("https://api.themoviedb.org/3/tv/%s?api_key=%s"
           % (urllib.parse.quote(tmdb_id, safe=""), urllib.parse.quote(key, safe="")))
    ttl = _TMDB_NEXT_TTL
    try:
        data = _http_get_json(url, {"User-Agent": "Moonfin/1.0"}, timeout=8)
        if not isinstance(data, dict):
            raise ValueError("unexpected TMDB tv shape")
        nxt = data.get("next_episode_to_air")
        if isinstance(nxt, dict):
            result = {"success": True, "airDate": nxt.get("air_date"),
                      "seasonNumber": nxt.get("season_number"),
                      "episodeNumber": nxt.get("episode_number"),
                      "name": nxt.get("name")}
        else:
            result = {"success": False, "error": "No upcoming episode"}
    except urllib.error.HTTPError as exc:
        result = {"success": False, "error": f"TMDB fetch failed: {_redact_secrets(exc)}"}
        ttl = 3600 if exc.code == 404 else _TMDB_ERR_TTL
    except Exception as exc:
        result = {"success": False, "error": f"TMDB fetch failed: {_redact_secrets(exc)}"}
        ttl = _TMDB_ERR_TTL
    _ttl_put(_TMDB_NEXT_CACHE, tmdb_id, result, ttl, 1000)
    return result


_TMDB_EP_CACHE = OrderedDict()
_TMDB_EP_TTL = 6 * 3600  # same freshness class as NextEpisode


def tmdb_episode_rating(tmdb_id: str, season: int, episode: int, key: str) -> dict:
    ck = "%s:%d:%d" % (tmdb_id, season, episode)
    ok, cached = _ttl_get(_TMDB_EP_CACHE, ck)
    if ok:
        return cached
    url = ("https://api.themoviedb.org/3/tv/%s/season/%d/episode/%d?api_key=%s"
           % (urllib.parse.quote(tmdb_id, safe=""), season, episode,
              urllib.parse.quote(key, safe="")))
    ttl = _TMDB_EP_TTL
    try:
        data = _http_get_json(url, {"User-Agent": "Moonfin/1.0"}, timeout=8)
        if not isinstance(data, dict):
            raise ValueError("unexpected TMDB episode shape")
        result = {"success": True,
                  "voteAverage": data.get("vote_average"),
                  "voteCount": data.get("vote_count"),
                  "name": data.get("name"),
                  "airDate": data.get("air_date"),
                  "seasonNumber": data.get("season_number"),
                  "episodeNumber": data.get("episode_number"),
                  "stillPath": data.get("still_path")}
    except urllib.error.HTTPError as exc:
        result = {"success": False, "error": f"TMDB fetch failed: {_redact_secrets(exc)}"}
        ttl = 3600 if exc.code == 404 else _TMDB_ERR_TTL
    except Exception as exc:
        result = {"success": False, "error": f"TMDB fetch failed: {_redact_secrets(exc)}"}
        ttl = _TMDB_ERR_TTL
    _ttl_put(_TMDB_EP_CACHE, ck, result, ttl, 2000)
    return result


_TMDB_SEASON_CACHE = OrderedDict()


def tmdb_season_ratings(tmdb_id: str, season: int, key: str) -> dict:
    """All episode scores of one season in one TMDB call (TV season screen)."""
    ck = "%s:%d" % (tmdb_id, season)
    ok, cached = _ttl_get(_TMDB_SEASON_CACHE, ck)
    if ok:
        return cached
    url = ("https://api.themoviedb.org/3/tv/%s/season/%d?api_key=%s"
           % (urllib.parse.quote(tmdb_id, safe=""), season,
              urllib.parse.quote(key, safe="")))
    ttl = _TMDB_EP_TTL
    try:
        data = _http_get_json(url, {"User-Agent": "Moonfin/1.0"}, timeout=8)
        if not isinstance(data, dict):
            raise ValueError("unexpected TMDB season shape")
        eps = []
        ep_rows = data.get("episodes") if isinstance(data.get("episodes"), list) else []
        for ep in ep_rows:
            if not isinstance(ep, dict) or ep.get("episode_number") is None:
                continue
            eps.append({"episodeNumber": ep.get("episode_number"),
                        "voteAverage": ep.get("vote_average"),
                        "voteCount": ep.get("vote_count"),
                        "name": ep.get("name"),
                        "airDate": ep.get("air_date"),
                        "stillPath": ep.get("still_path")})
        result = {"success": True, "seasonNumber": data.get("season_number"),
                  "name": data.get("name"), "episodes": eps}
    except urllib.error.HTTPError as exc:
        result = {"success": False, "error": f"TMDB fetch failed: {_redact_secrets(exc)}"}
        ttl = 3600 if exc.code == 404 else _TMDB_ERR_TTL
    except Exception as exc:
        result = {"success": False, "error": f"TMDB fetch failed: {_redact_secrets(exc)}"}
        ttl = _TMDB_ERR_TTL
    _ttl_put(_TMDB_SEASON_CACHE, ck, result, ttl, 1000)
    return result


_TMDB_CO_CACHE = OrderedDict()
_TMDB_CO_TTL = 6 * 3600
_TMDB_LOGO_CACHE = OrderedDict()  # companyId -> (exp, bytes|None); logos are tiny
# ponytail: in-memory logo cache; a restart just re-fetches once per company.


def tmdb_production_companies(tmdb_id: str, mtype: str, key: str) -> dict:
    if mtype not in ("movie", "tv"):
        return {"success": False, "error": "invalid media type"}
    ck = "%s:%s" % (mtype, tmdb_id)
    ok, cached = _ttl_get(_TMDB_CO_CACHE, ck)
    if ok:
        return cached
    url = ("https://api.themoviedb.org/3/%s/%s?api_key=%s"
           % (mtype, urllib.parse.quote(tmdb_id, safe=""),
              urllib.parse.quote(key, safe="")))
    ttl = _TMDB_CO_TTL
    try:
        data = _http_get_json(url, {"User-Agent": "Moonfin/1.0"}, timeout=8)
        if not isinstance(data, dict):
            raise ValueError("unexpected TMDB companies shape")
        companies = []
        for c in (data.get("production_companies") or [] if isinstance(data.get("production_companies"), list) else []):
            if isinstance(c, dict) and c.get("id") and str(c.get("name") or "").strip():
                companies.append({"id": c["id"], "name": c["name"],
                                  "hasLogo": bool(c.get("logo_path"))})
        for n in (data.get("networks") or [] if isinstance(data.get("networks"), list) else []):
            if isinstance(n, dict) and n.get("id") and str(n.get("name") or "").strip():
                companies.append({"id": -n["id"], "name": n["name"],
                                  "hasLogo": bool(n.get("logo_path"))})
        result = {"success": True, "companies": companies}
    except urllib.error.HTTPError as exc:
        result = {"success": False, "error": f"TMDB fetch failed: {_redact_secrets(exc)}"}
        ttl = 3600 if exc.code == 404 else _TMDB_ERR_TTL
    except Exception as exc:
        result = {"success": False, "error": f"TMDB fetch failed: {_redact_secrets(exc)}"}
        ttl = _TMDB_ERR_TTL
    _ttl_put(_TMDB_CO_CACHE, ck, result, ttl, 1000)
    return result


def tmdb_studio_image(company_id: int, key: str):
    """-> PNG bytes or None. Resolves the logo via TMDB /images (stateless; the
    C# plugin instead carries logo_path from the title's detail response)."""
    ok, cached = _ttl_get(_TMDB_LOGO_CACHE, company_id)
    if ok:
        return cached
    real = -company_id if company_id < 0 else company_id
    kind = "network" if company_id < 0 else "company"
    payload = None
    ttl = 3600
    try:
        data = _http_get_json(
            "https://api.themoviedb.org/3/%s/%d/images?api_key=%s"
            % (kind, real, urllib.parse.quote(key, safe="")),
            {"User-Agent": "Moonfin/1.0"}, timeout=8)
        raw_logos = data.get("logos") if isinstance(data, dict) and isinstance(data.get("logos"), list) else []
        logos = [l for l in raw_logos
                 if isinstance(l, dict)
                 and isinstance(l.get("file_path"), str)
                 and l["file_path"].startswith("/")
                 and not l["file_path"].startswith("//")
                 and l["file_path"].lower().endswith(".png")]
        logos.sort(key=lambda l: l.get("iso_639_1") is not None)  # neutral first
        if logos:
            req = urllib.request.Request(
                "https://image.tmdb.org/t/p/w500" + logos[0]["file_path"],
                headers={"User-Agent": "Moonfin/1.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = resp.read(_TMDB_LOGO_MAX_BYTES + 1)
            if body and len(body) <= _TMDB_LOGO_MAX_BYTES:
                payload = body
                ttl = 12 * 3600
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            ttl = _TMDB_ERR_TTL
        print(f"studio image fetch failed for {company_id}: {_redact_secrets(exc)}", flush=True)
    except Exception as exc:
        ttl = _TMDB_ERR_TTL
        print(f"studio image fetch failed for {company_id}: {_redact_secrets(exc)}", flush=True)
    _ttl_put(_TMDB_LOGO_CACHE, company_id, payload, ttl, 500)
    return payload


_mdblist_lock = threading.Lock()
_mdblist_mem = {"path": None, "mtime_ns": None, "data": {}}
_MDBLIST_MAX = 2000


def _prune_mdblist_cache(cache: dict, now: float):
    for k in [k for k, v in cache.items()
              if not isinstance(v, dict)
              or now - float(v.get("ts") or 0) >= (21600 if v.get("ok") else 1800)]:
        cache.pop(k, None)
    if len(cache) > _MDBLIST_MAX:
        ordered = sorted(cache.items(), key=lambda kv: float(kv[1].get("ts") or 0))
        for k, _ in ordered[:len(cache) - _MDBLIST_MAX]:
            cache.pop(k, None)


def _load_mdblist_cache_locked(cache_path: str) -> dict:
    try:
        st = os.stat(cache_path)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None
    if _mdblist_mem["path"] == cache_path and _mdblist_mem["mtime_ns"] == sig:
        return _mdblist_mem["data"]
    loaded = _read_json(cache_path, {}) if sig is not None else {}
    if not isinstance(loaded, dict):
        loaded = {}
    _mdblist_mem["path"] = cache_path
    _mdblist_mem["mtime_ns"] = sig
    _mdblist_mem["data"] = loaded
    return loaded


def mdblist_ratings(mtype: str, tmdb_id: str, api_key: str):
    if mtype not in ("movie", "show", "tv"):
        return [], "invalid media type"
    cache_path = os.path.join(DATA_DIR, "mdblist-cache.json")
    ck = f"{mtype}:{tmdb_id}"
    now = time.time()
    with _mdblist_lock:
        cache = _load_mdblist_cache_locked(cache_path)
        hit = cache.get(ck)
        if isinstance(hit, dict) and now - float(hit.get("ts") or 0) < (21600 if hit.get("ok") else 1800):
            ratings = hit.get("ratings")
            return (list(ratings) if isinstance(ratings, list) else []), None
    url = ("https://api.mdblist.com/tmdb/%s/%s/?apikey=%s"
           % (urllib.parse.quote(mtype, safe=""), urllib.parse.quote(str(tmdb_id), safe=""),
              urllib.parse.quote(str(api_key), safe="")))
    try:
        data = _http_get_json(url, {"User-Agent": "Moonfin/1.0"}, timeout=15)
        if not isinstance(data, dict):
            raise ValueError("unexpected mdblist response shape")
        ratings = data.get("ratings")
        if not isinstance(ratings, list):
            ratings = []
        entry = {"ts": time.time(), "ok": True, "ratings": ratings}
        err = None
    except Exception as exc:
        ratings = []
        entry = {"ts": time.time(), "ok": False, "ratings": []}
        err = f"mdblist fetch failed: {_redact_secrets(exc)}"
    with _mdblist_lock:
        cache = _load_mdblist_cache_locked(cache_path)
        cache[ck] = entry
        _prune_mdblist_cache(cache, time.time())
        try:
            _write_json(cache_path, cache, check_existing=False)
            st = os.stat(cache_path)
            _mdblist_mem["mtime_ns"] = (st.st_mtime_ns, st.st_size)
        except Exception:
            pass
    return ratings, err


# --------------------------------------------------------------------------
# member avatars: deterministic identicon PNGs (stdlib only, no fonts)
# --------------------------------------------------------------------------
AVATAR_PALETTE = [
    (139, 126, 246), (69, 214, 200), (122, 160, 215), (168, 140, 235),
    (92, 190, 160), (215, 170, 110), (170, 150, 240), (100, 205, 190),
]


# --------------------------------------------------------------------------
# Similar+ (2026-10-15): expand the 20-item /Items/{id}/Similar with merged
# TMDB recommendations (episodes borrow their series' - stock returns empty).
# v2 (2026-10-15): the "similar" TAIL is keyword noise; hard-gated to genre-tight
# fillers with >=30 votes. Recommendations were left untouched.
# v3 (2026-10-16): the untouched recommendations feed CARRIED the junk (Barbie:
# A Fairy Secret, Sleeping Beauty, Monster High... for a Spirited Away seed -
# genre overlap is useless inside Animation/Family/Fantasy where everything
# shares all three). Relevance is now SCORED, not gated: one parallel TMDB
# detail call per candidate adds keyword ids + production companies + collection
# id; score = same-studio 2.0 + same-collection 2.5 + 0.5/keyword overlap (cap 3)
# + same-language 0.5 + genre-fit 0.3; rows sorted (score, popularity) desc, then
# capped at 60. Measured on Spirited Away: Ghibli/anime picks land 2.0-4.3,
# the DVD-fluff lands 0.3-1.0. Unknown titles get MINTED item ids from
# AIOStreams' deterministic scheme (live-verified 2026-10-15):
#   movie  = "a1" + "1201" + "000000" + %06x(tmdb) + "ffffffff000000"
#   series = "a1" + "2202" + "000000" + %06x(tmdb) + "ffffffff000000"
# ponytail: pool 80 = recs 40 + gated similars 40; detail fetches capped by the
# pool, 24h cache absorbs the first-hit cost (~2s). Loosen weights if a genre
# class vanishes (verify via test-moonbase-lite.sh similarplus-relevance-*).
# v4 (2026-10-17): score-sinking wasn't enough — the Western animation/family
# dump tail (Sleeping Beauty / Hotel Transylvania / Epic / Barbie class) still
# filled slots 13-48 because it scores 0.3-1.0 but the anime pool runs out at
# ~21. Language gate: an anime seed (original_language=ja) keeps ja candidates
# ONLY; a TMDB discover fill (popular ja animation, votes>=250) backfills the
# volume the gate removes. ponytail: ja-only; extend the rule to other
# languages only if a non-anime seed class gets reported.
_SIM_CACHE = OrderedDict()  # item_id -> (exp, payload)
_SIM_TTL = 86400
_SIM_MAX = 150
_SIM_POOL = 300      # candidates collected before scoring (recs + similar)
_SIM_MIN_VOTES = 30  # similar-tail filler below this many TMDB votes = junk farm
_SIM_TMDB = "https://api.themoviedb.org/3"
_SIM_DETAIL_BUDGET = 12.0


def _safe_int_id(val):
    if isinstance(val, bool) or val is None:
        return 0
    if isinstance(val, int):
        return val if val > 0 else 0
    s = str(val).strip()
    return int(s) if _ASCII_DIGITS_RE.match(s) else 0


def _mint_item_id(tmdb_id: int, mtype: str):
    if not (0 < tmdb_id < 0x1000000):
        return None
    tag = "1201" if mtype == "movie" else "2202"
    return "a1" + tag + "000000" + ("%06x" % tmdb_id) + "ffffffff000000"


_TAG_KEY_PATH = "/opt/moonbase-lite/tag.key"
_TAG_KEY = None
_TAG_KEY_LOCK = threading.Lock()


def _tag_signing_key():
    """aios SECRET_KEY (copied to tag.key at deploy; see README) used to sign image tags."""
    global _TAG_KEY
    with _TAG_KEY_LOCK:
        if _TAG_KEY:
            return _TAG_KEY
        try:
            with open(_TAG_KEY_PATH, "r", encoding="utf-8") as fh:
                val = fh.read().strip()
        except OSError:
            # Do NOT cache the miss: tag.key is deployed after the service in a
            # rebuild, and caching "" made every poster tag-less until a restart.
            return ""
        if not val:
            return ""
        _TAG_KEY = val
        return val


def image_tag(poster_path, size="w500"):
    """Mint an AIOStreams image tag carrying the TMDB poster URL.

    The app's image route returns decodeImageTag(tag) verbatim (relayed, no
    item rebuild), so grid posters never depend on the flaky rebuild/metahub
    path. Mirrors core/src/jellyfin/images.ts: body = code ('2' = tmdb) +
    b64url(rest); tag = HMAC-SHA256(secret, 'jellyfin-image:'+body)[:11] + body.
    """
    key = _tag_signing_key()
    if not poster_path or not key:
        return None
    rest = "%s%s" % (size, poster_path)
    body = "2" + base64.urlsafe_b64encode(rest.encode()).rstrip(b"=").decode()
    sig = base64.urlsafe_b64encode(
        hmac.new(key.encode(), ("jellyfin-image:" + body).encode(),
                 hashlib.sha256).digest()).rstrip(b"=").decode()[:11]
    return sig + body


def _tmdb_results(mtype: str, tmdb_id: int, kind: str, page: int, key: str):
    url = "%s/%s/%d/%s?%s" % (_SIM_TMDB, mtype, tmdb_id, kind,
                              urllib.parse.urlencode({"page": page, "api_key": key}))
    try:
        d = _http_get_json(url, {}, timeout=8)
        res = d.get("results") if isinstance(d, dict) else None
        return res if isinstance(res, list) else []
    except Exception:
        return []


def _kw_ids(d):
    if not isinstance(d, dict):
        return set()
    kw = d.get("keywords")
    if not isinstance(kw, dict):
        return set()
    items = kw.get("keywords") or kw.get("results") or []  # TV uses 'results'
    if not isinstance(items, list):
        return set()
    return {k.get("id") for k in items if isinstance(k, dict) and k.get("id")}


def _tmdb_seed_signals(mtype: str, tmdb_id: int, key: str):
    """Seed's (genre ids, keyword ids, company ids, collection id, language).
    All-empty on failure -> the relevance pass degrades to source order."""
    try:
        d = _http_get_json("%s/%s/%d?%s" % (_SIM_TMDB, mtype, tmdb_id,
                           urllib.parse.urlencode({"api_key": key,
                                                   "append_to_response": "keywords"})),
                           {}, timeout=8)
        if not isinstance(d, dict):
            return set(), set(), set(), None, None
        kws = _kw_ids(d)
        cos_raw = d.get("production_companies")
        cos = {c.get("id") for c in cos_raw if isinstance(c, dict) and c.get("id")} if isinstance(cos_raw, list) else set()
        coll_obj = d.get("belongs_to_collection")
        coll = coll_obj.get("id") if isinstance(coll_obj, dict) else None
        genres_raw = d.get("genres")
        genres = ({g["id"] for g in genres_raw
                   if isinstance(g, dict) and isinstance(g.get("id"), int) and not isinstance(g.get("id"), bool)}
                  if isinstance(genres_raw, list) else set())
        return genres, kws, cos, coll, d.get("original_language")
    except Exception:
        return set(), set(), set(), None, None


_SIM_INFLIGHT = {}
_SIM_INFLIGHT_LOCK = threading.Lock()


def _sim_quality_bonus(m: dict) -> float:
    """Gentle Bayesian quality tie-breaker (0.0..0.35) so high-rated matches
    beat low-rated popularity spikes without overpowering relevance signals."""
    try:
        va = float(m.get("vote_average") or 0.0)
        vc = float(m.get("vote_count") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if not (math.isfinite(va) and math.isfinite(vc)) or va <= 0.0 or vc <= 0.0:
        return 0.0
    # Shrink toward prior 6.0 with weight 100 votes; map 6.0..8.5 -> 0.0..0.35.
    bayes = (va * vc + 6.0 * 100.0) / (vc + 100.0)
    return max(0.0, min(0.35, (bayes - 6.0) / 2.5 * 0.35))


def similar_plus(auth_header: str, caller: dict, item_id: str):
    """-> (payload | None, err | None). None payload = caller falls back to stock."""
    ev = None
    while True:
        ok, cached = _ttl_get(_SIM_CACHE, item_id)
        if ok:
            return cached, None
        with _SIM_INFLIGHT_LOCK:
            waiter = _SIM_INFLIGHT.get(item_id)
            if waiter is None:
                ev = threading.Event()
                _SIM_INFLIGHT[item_id] = ev
                break
        waiter.wait(timeout=_SIM_DETAIL_BUDGET + 10.0)
        ok, cached = _ttl_get(_SIM_CACHE, item_id)
        if ok:
            return cached, None
        # Previous flight failed or timed out without caching; retry once cleanly.
        break

    try:
        return _similar_plus_compute(auth_header, caller, item_id)
    finally:
        if ev is not None:
            with _SIM_INFLIGHT_LOCK:
                if _SIM_INFLIGHT.get(item_id) is ev:
                    _SIM_INFLIGHT.pop(item_id, None)
            ev.set()


def _similar_plus_compute(auth_header: str, caller: dict, item_id: str):
    key = tmdb_key()
    uid = (caller.get("id") or "") if isinstance(caller, dict) else ""
    if not key or not uid:
        return None, ("no tmdb key" if not key else "no uid")
    base = CFG["aios_url"].rstrip("/") + "/jellyfin"
    hdrs = {"Authorization": auth_header}

    def _item(iid, fields):
        return _http_get_json("%s/Users/%s/Items/%s?Fields=%s"
                              % (base, urllib.parse.quote(uid, safe=""),
                                 urllib.parse.quote(iid, safe=""), fields),
                              hdrs, timeout=10)

    try:
        item = _item(item_id, "ProviderIds,SeriesId,Type")
    except Exception as exc:
        return None, "item fetch failed: %s" % _redact_secrets(exc)
    if not isinstance(item, dict):
        return None, "unexpected item shape"
    itype = item.get("Type")
    mtype = None
    tmdb_id = None
    if itype == "Episode":
        mtype = "tv"
        if item.get("SeriesId"):
            try:
                tmdb_id = (_item(item["SeriesId"], "ProviderIds").get("ProviderIds") or {}).get("Tmdb")
            except Exception:
                pass
    elif itype in ("Series", "Movie"):
        mtype = "tv" if itype == "Series" else "movie"
        tmdb_id = (item.get("ProviderIds") or {}).get("Tmdb")
    if not mtype or not _ASCII_DIGITS_RE.match(str(tmdb_id or "")):
        return None, "no tmdb id (%s)" % itype
    seed = int(tmdb_id)
    seed_genres, seed_kws, seed_cos, seed_coll, seed_lang = _tmdb_seed_signals(mtype, seed, key)
    sim_min_ov = 2 if len(seed_genres) >= 2 else 1
    seen = {seed}
    rows = []
    for kind in ("recommendations", "similar"):
        for page in (1, 2, 3, 4, 5, 6):
            batch = _tmdb_results(mtype, seed, kind, page, key)
            if not batch:
                break
            for m in batch:
                if not isinstance(m, dict):
                    continue
                mid = _safe_int_id(m.get("id"))
                if not mid or mid in seen or m.get("adult"):
                    continue
                if kind == "similar":
                    # hard gate (see header comment): similar is keyword noise;
                    # keep only genre-tight fillers with real audience votes.
                    # When seed_genres fetch failed (empty set), fall back to vote-gate only.
                    gids = m.get("genre_ids") if isinstance(m.get("genre_ids"), list) else []
                    if (seed_genres and len({g for g in gids if isinstance(g, int)} & seed_genres) < sim_min_ov) \
                            or (m.get("vote_count") or 0) < _SIM_MIN_VOTES:
                        continue
                seen.add(mid)
                cand = dict(m)
                cand["_src"] = kind
                rows.append(cand)
                if len(rows) >= _SIM_POOL:
                    break
            if len(rows) >= _SIM_POOL:
                break
        if len(rows) >= _SIM_POOL:
            break

    # v4/v6 language gate: Japanese seeds keep ja candidates only so Western
    # family/animation fluff cannot flood the tail. Anime seeds (genre 16)
    # backfill with ja animation; live-action ja seeds backfill with their own
    # genres instead of polluting dramas/samurai films with anime.
    if seed_lang == "ja":
        rows = [r for r in rows if r.get("original_language") == "ja"]
        if len(rows) < _SIM_MAX:  # backfill: recs/similar feeds are narrow for ja
            is_anime = (not seed_genres) or (16 in seed_genres)
            ja_params = {
                "api_key": key,
                "with_original_language": "ja",
                "sort_by": "popularity.desc",
                "vote_count.gte": 250,
            }
            if is_anime:
                ja_params["with_genres"] = "16"
            elif seed_genres:
                ja_params["with_genres"] = "|".join(str(x) for x in sorted(seed_genres)[:2])
            try:
                for dpage in range(1, 11):
                    if len(rows) >= _SIM_MAX:
                        break
                    ja_params["page"] = dpage
                    disc = _http_get_json(
                        "%s/discover/%s?%s" % (_SIM_TMDB, mtype, urllib.parse.urlencode(ja_params)),
                        {}, timeout=8)
                    batch = disc.get("results") if isinstance(disc, dict) and isinstance(disc.get("results"), list) else []
                    if not batch:
                        break
                    for m in batch:
                        if len(rows) >= _SIM_MAX:
                            break
                        if not isinstance(m, dict):
                            continue
                        mid = _safe_int_id(m.get("id"))
                        if not mid or mid in seen or m.get("adult") \
                                or (m.get("vote_count") or 0) < 250:
                            continue
                        seen.add(mid)
                        cand = dict(m)
                        cand["_fill"] = True
                        rows.append(cand)
                    if dpage >= int(disc.get("total_pages") or 0):
                        break
            except Exception:
                pass

    # v5 fill (2026-10-18): recs+similar alone cap out well below _SIM_MAX
    # (TMDB recs are ~2 pages, the similar feed is vote/genre gated), so top up
    # with same-genre popular titles. Fill rows carry _fill so the scoring pass
    # sinks them below anything with a real signal — popularity alone must not
    # outrank a genuine recommendation.
    if len(rows) < _SIM_MAX and seed_genres and seed_lang != "ja":
        try:
            g = "|".join(str(x) for x in sorted(seed_genres)[:2])
            for dpage in range(1, 7):
                if len(rows) >= _SIM_MAX:
                    break
                disc = _http_get_json(
                    "%s/discover/%s?%s" % (_SIM_TMDB, mtype, urllib.parse.urlencode(
                        {"api_key": key, "with_genres": g,
                         "sort_by": "popularity.desc",
                         "vote_count.gte": 250, "page": dpage})),
                    {}, timeout=8)
                batch = disc.get("results") if isinstance(disc, dict) and isinstance(disc.get("results"), list) else []
                if not batch:
                    break
                for m in batch:
                    if len(rows) >= _SIM_MAX:
                        break
                    if not isinstance(m, dict):
                        continue
                    mid = _safe_int_id(m.get("id"))
                    if not mid or mid in seen or m.get("adult") \
                            or (m.get("vote_count") or 0) < 250:
                        continue
                    seen.add(mid)
                    cand = dict(m)
                    cand["_fill"] = True
                    rows.append(cand)
                if dpage >= int(disc.get("total_pages") or 0):
                    break
        except Exception:
            pass

    # v3/v6 relevance pass: score every candidate with one parallel TMDB detail
    # call (keywords + companies + collection), enforcing _SIM_DETAIL_BUDGET.
    if not rows:
        # Upstream outage or genuinely empty: fall back to stock /Similar and
        # never cache an outage as an empty 24h result.
        return None, "no candidates"
    if rows and (seed_kws or seed_cos or seed_genres):
        deadline = time.monotonic() + _SIM_DETAIL_BUDGET

        def _cand_signals(r):
            rem = deadline - time.monotonic()
            if rem <= 0.25:
                return (r.get("id"), set(), set(), None)
            try:
                d = _http_get_json(
                    "%s/%s/%d?%s" % (_SIM_TMDB, mtype, _safe_int_id(r.get("id")),
                                     urllib.parse.urlencode(
                                         {"api_key": key,
                                          "append_to_response": "keywords"})),
                    {}, timeout=max(0.5, min(8.0, rem)))
                if not isinstance(d, dict):
                    return (r.get("id"), set(), set(), None)
                cos_raw = d.get("production_companies")
                coll_obj = d.get("belongs_to_collection")
                return (r.get("id"),
                        _kw_ids(d),
                        {c.get("id") for c in cos_raw if isinstance(c, dict) and c.get("id")} if isinstance(cos_raw, list) else set(),
                        coll_obj.get("id") if isinstance(coll_obj, dict) else None)
            except Exception:
                return (r.get("id"), set(), set(), None)

        with ThreadPoolExecutor(max_workers=8) as ex:
            sig = {s[0]: s[1:] for s in ex.map(_cand_signals, rows)}
        for r in rows:
            kws, cos, coll = sig.get(r.get("id"), (set(), set(), None))
            kov = len(kws & seed_kws) if seed_kws else 0
            r["_score"] = (
                (2.0 if seed_cos and (cos & seed_cos) else 0.0)
                + (2.5 if seed_coll and coll == seed_coll else 0.0)
                + 0.5 * min(kov, 3)
                + (0.5 if seed_lang and r.get("original_language") == seed_lang else 0.0)
                + (0.3 * len(set(r.get("genre_ids") or []) & seed_genres) / len(seed_genres)
                   if seed_genres else 0.0)
                + (0.35 if r.get("_src") == "recommendations" else 0.0)
                + _sim_quality_bonus(r)
                - (0.6 if r.get("_fill") else 0.0))
        rows.sort(key=lambda r: (r.get("_score") or 0.0, r.get("popularity") or 0),
                  reverse=True)
    rows = rows[:_SIM_MAX]
    items = []
    for m in rows:
        name = m.get("title") or m.get("name")
        tid = _safe_int_id(m.get("id"))
        minted = _mint_item_id(tid, mtype)
        if not name or not minted:
            continue
        rel = str(m.get("release_date") or m.get("first_air_date") or "")
        tag = image_tag(m.get("poster_path"))
        btag = image_tag(m.get("backdrop_path"), "original") if m.get("backdrop_path") else None
        entry = {"Id": minted, "Name": name, "SortName": name,
                 "ServerId": item.get("ServerId") or "",
                 "Type": "Movie" if mtype == "movie" else "Series",
                 "ImageTags": ({"Primary": tag} if tag else {}),
                 "BackdropImageTags": ([btag] if btag else []),
                 "PrimaryImageAspectRatio": 0.6666667,
                 "ProviderIds": {"Tmdb": str(tid)},
                 "UserData": {"Played": False, "PlayCount": 0,
                              "PlaybackPositionTicks": 0, "IsFavorite": False}}
        if len(rel) >= 4 and _ASCII_DIGITS_RE.match(rel[:4]):
            entry["ProductionYear"] = int(rel[:4])
        if m.get("overview"):
            entry["Overview"] = m["overview"]
        try:
            if m.get("vote_average"):
                va = float(m["vote_average"])
                if math.isfinite(va):
                    entry["CommunityRating"] = round(va, 1)
        except Exception:
            pass
        items.append(entry)
    payload = {"Items": items, "TotalRecordCount": len(items), "StartIndex": 0}
    _ttl_put(_SIM_CACHE, item_id, payload, _SIM_TTL, 200)
    return payload, None


def _png_rgba(w: int, h: int, px: bytearray) -> bytes:
    import struct
    import zlib

    raw = b"".join(b"\x00" + bytes(px[y * w * 4:(y + 1) * w * 4]) for y in range(h))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9))
            + chunk(b"IEND", b""))


_SAFE_AVATAR_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_pins_lock = threading.Lock()


def _safe_avatar_path(slug: str):
    d = str(CFG.get("avatar_dir") or "")
    if not d or not isinstance(slug, str) or not _SAFE_AVATAR_SLUG_RE.match(slug):
        return None, None
    real_d = os.path.realpath(d)
    path = os.path.realpath(os.path.join(real_d, slug + ".png"))
    if not path.startswith(real_d + os.sep):
        return None, None
    return real_d, path


def make_avatar_png(slug: str, display: str) -> str | None:
    """Deterministic 5x5 identicon per member -> public URL, or None. Never raises."""
    try:
        base = str(CFG.get("avatar_base") or "").rstrip("/")
        d, path = _safe_avatar_path(slug)
        if not path or not base:
            return None
        os.makedirs(d, exist_ok=True)
        if not os.path.exists(path):
            h = hashlib.sha256(("msp:" + (slug or display or "x")).encode()).digest()
            color = bytes(AVATAR_PALETTE[h[0] % len(AVATAR_PALETTE)]) + b"\xff"
            bg = bytes((12, 15, 20, 255))
            size, slot, gap, pad = 256, 44, 3, 18
            img = bytearray(size * size * 4)
            for i in range(0, len(img), 4):
                img[i:i + 4] = bg
            bits = int.from_bytes(h[1:4], "big")
            for gy in range(5):
                for gx in range(5):
                    col = gx if gx < 3 else 4 - gx
                    if (bits >> (gy * 3 + col)) & 1:
                        x0 = pad + gx * slot + gap
                        y0 = pad + gy * slot + gap
                        for yy in range(y0, y0 + slot - 2 * gap):
                            rowbase = (yy * size + x0) * 4
                            for xx in range(slot - 2 * gap):
                                j = rowbase + xx * 4
                                img[j:j + 4] = color
            data = _png_rgba(size, size, img)
            tmp = "%s.%d.%d.%s.tmp" % (path, os.getpid(), threading.get_ident(), secrets.token_hex(4))
            try:
                with open(tmp, "xb") as fh:
                    fh.write(data)
                os.replace(tmp, path)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        return base + "/" + slug + ".png"
    except Exception as exc:  # cosmetic; provisioning must never break on it
        print(f"avatar generation failed for {slug}: {exc}", flush=True)
        return None


def remove_avatar(slug: str, name: str = "") -> None:
    try:
        _d, path = _safe_avatar_path(slug)
        if path:
            os.remove(path)
    except OSError:
        pass
    # Also clear custom dashboard avatar + saved default-URL pointer so a future
    # persona reusing this name never inherits a deleted member's face.
    adir = os.path.join(DATA_DIR, "avatars")
    mdir = os.path.join(DATA_DIR, "avatars-meta")
    for s in {_avatar_slug(slug), _avatar_slug(name)}:
        if s and _SAFE_AVATAR_SLUG_RE.match(s):
            for ext in ("png", "jpg", "webp"):
                try:
                    os.remove(os.path.join(adir, s + "." + ext))
                except OSError:
                    pass
            try:
                os.remove(os.path.join(mdir, s + ".url"))
            except OSError:
                pass


# --------------------------------------------------------------------------
# AIOStreams config API: personas
# --------------------------------------------------------------------------
def _write_secret_json(path: str, data, indent=None):
    tmp = "%s.%d.%d.%s.tmp" % (path, os.getpid(), threading.get_ident(), secrets.token_hex(4))
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        try:
            fh = os.fdopen(fd, "w", encoding="utf-8")
        except Exception:
            os.close(fd)
            raise
        with fh:
            json.dump(data, fh, indent=indent)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        parent = os.path.dirname(path) or "."
        try:
            dfd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def pins_record(pid):
    """The pins.json record for a persona: {name, pin} or None."""
    if not isinstance(pid, str) or not pid.strip():
        return None
    try:
        pins = _read_json(os.path.join(DATA_DIR, "pins.json"), {})
        rec = pins.get(pid) if isinstance(pins, dict) else None
        if rec is None and isinstance(pins, dict):
            # personas are addressed by display name on /Users; pins.json is
            # keyed by slug id, so fall back to a case-insensitive name match
            k = pid.strip().lower()
            rec = next((v for v in pins.values() if isinstance(v, dict) and
                        str(v.get("name") or "").strip().lower() == k), None)
        return rec if isinstance(rec, dict) else None
    except Exception:
        return None


def pins_lookup(pid):
    """Read a stored persona PIN back out of pins.json (0600).

    The dashboard's "generate pin" button calls Provision on every visit, so
    the shim must be able to hand back the PIN it already issued - otherwise
    the second visit reports pin:None and the member is locked out of a
    persona that still requires that PIN.
    """
    return (pins_record(pid) or {}).get("pin")


def pins_file_ok():
    """True when the PIN record is safe to act on.

    A MISSING file means 'nothing recorded yet' — nothing to lose, so self-heal
    must proceed (fresh deploy over personas that already exist in AIOStreams).
    Only an existing-but-unreadable file blocks the write; that is the case
    where rotating would destroy a PIN someone wrote down.
    """
    path = os.path.join(DATA_DIR, "pins.json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return isinstance(json.load(fh), dict)
    except FileNotFoundError:
        return True
    except Exception:
        return False


def _app_pins_path():
    return os.path.join(DATA_DIR, "app_pins.json")


def _app_pins_read():
    path = _app_pins_path()
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as fh:
        pins = json.load(fh)   # malformed -> raises; never silently erased
    if not isinstance(pins, dict):
        raise ValueError("app_pins.json is not a JSON object")
    return pins


def _app_pin_get(uid):
    v = _app_pins_read().get(uid)
    return str(v) if isinstance(v, str) and v else None


def _app_pins_write(pins):
    _write_secret_json(_app_pins_path(), pins)


def _app_pin_set(uid, pin):
    with _app_pin_lock:
        pins = _app_pins_read()
        pins[uid] = str(pin)
        _app_pins_write(pins)


def _app_pin_delete(uid):
    with _app_pin_lock:
        pins = _app_pins_read()
        if uid in pins:
            del pins[uid]
            _app_pins_write(pins)


def pins_update(pid, name, pin):
    """Best-effort persistence of persona PINs for the media warmer (0600).

    The warmer (root cron on this host) logs in as each persona and primes
    that persona's edge-cache entries with ITS OWN token - the media server
    scopes UserData by token, so warming a persona's paths with any other
    account's token bakes the wrong progress into the cache. Never fails
    provisioning; a persona without a stored pin is simply not pre-warmed.
    """
    try:
        path = os.path.join(DATA_DIR, "pins.json")
        with _pins_lock:
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    pins = json.load(fh)
            except FileNotFoundError:
                pins = {}
            if not isinstance(pins, dict):
                print("pins.json is not a JSON object; refusing overwrite", flush=True)
                return
            if pin:
                pins[pid] = {"name": name or pid, "pin": str(pin)}
            else:
                pins.pop(pid, None)
            _write_secret_json(path, pins, indent=1)
    except Exception as exc:
        print(f"pins persistence failed ({exc})", flush=True)


def _aios_config_auth():
    import base64 as _b64
    uuid = CFG.get("config_uuid")
    pw = CFG.get("config_password")
    if not uuid or not pw:
        return None
    return "Basic " + _b64.b64encode(f"{uuid}:{pw}".encode()).decode()


def _aios_config_request(method="GET", payload=None):
    """GET/PUT /api/v1/user with one retry on the user-api rate-limit bucket.

    The dashboard's PIN card used to 502 whenever a burst exceeded the
    default 5 req/5s bucket; the ceiling is raised server-side AND retried
    here so a busy moment never shows a member an error page.
    """
    auth = _aios_config_auth()
    if not auth:
        raise RuntimeError("config credentials not configured")
    base = CFG["aios_url"].rstrip("/")
    hdrs = {"Authorization": auth, "User-Agent": "moonbase-lite/1.0"}
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    if data:
        hdrs["Content-Type"] = "application/json"
    last_exc = None
    for _attempt in (1, 2):
        req = urllib.request.Request(base + "/api/v1/user", data=data,
                                     headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
            return json.loads(raw.decode("utf-8")) if method == "GET" else True
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code == 429:
                time.sleep(3 if method == "GET" else 5)
                continue
            raise
    raise last_exc


def _aios_user_data(data):
    root = data.get("data") if isinstance(data, dict) else None
    if not isinstance(root, dict):
        root = None
    user_data = (root.get("userData") or root.get("config")) if root else None
    if user_data is None and isinstance(data, dict):
        user_data = data.get("userData") or data.get("config")
    if not isinstance(user_data, dict):
        raise RuntimeError("unexpected config response shape")
    return user_data


def _persona_list(user_data):
    """Where THIS AIOStreams version keeps personas.

    v2.38 and earlier: userData.jellyfin.personas
    v2.39 and later:   userData.profiles — a TOP-LEVEL list. `lock` is still
                       the plaintext PIN on write; the server bcrypt-hashes it.

    A PUT that writes a key the running version does not own answers 200 and
    then silently drops it. That is exactly how a version bump became "the PIN
    card keeps showing a PIN that never works" (2026-12-10): the shim could not
    see any personas, so it minted a fresh PIN on every load, overwrote
    pins.json with it, and the server ignored the write. Read both keys, write
    back to whichever one this version actually owns.
    """
    if isinstance(user_data.get("profiles"), list):
        return user_data["profiles"]
    jf = user_data.get("jellyfin")
    if not isinstance(jf, dict):
        jf = {}
        user_data["jellyfin"] = jf
    return jf.setdefault("personas", [])


def aios_persona_op(pid: str, name: str, remove: bool, _valid_pin: str = None, rename: bool = False):
    # Whole GET->modify->PUT is a transaction: concurrent provisioning must not
    # drop personas or unrelated config changes.
    with _config_lock:
        return _aios_persona_op(pid, name, remove, _valid_pin, rename)


def _aios_persona_op(pid: str, name: str, remove: bool, _valid_pin: str = None, rename: bool = False):
    """Add, rename or remove a persona in the AIOStreams user config. -> (ok, dict)"""
    if not isinstance(pid, str) or not pid.strip():
        return False, "invalid persona id"
    try:
        user_data = _aios_user_data(_aios_config_request("GET"))
        personas = _persona_list(user_data)
        if not isinstance(personas, list):
            return False, "personas not a list"
        existing = next((p for p in personas if isinstance(p, dict) and p.get("id") == pid), None)
        renamed = None
        if remove:
            if existing is None:
                return False, "persona not found"
            personas.remove(existing)
            pin = None
        else:
            if existing is not None:
                changed = False
                # Display-name sync: the dashboard's profile form renames the
                # persona so Moonfin's Who's-watching tile and the sign-in name
                # follow it. A taken name is NOT an error here — signing in
                # resolves a persona by name, so two identical names would
                # collide; the old label is kept and provisioning still
                # succeeds (renamed=false tells the caller it did not land).
                new_name = (name or "").strip()[:32]
                if rename and new_name and existing.get("name") != new_name:
                    if any(isinstance(p, dict) and p is not existing
                           and str(p.get("name") or "").strip().lower() == new_name.lower()
                           for p in personas):
                        renamed = False
                    else:
                        existing["name"] = new_name
                        changed = True
                        renamed = True
                if not existing.get("avatar"):
                    avatar_url = make_avatar_png(pid, name or pid)
                    if avatar_url:
                        existing["avatar"] = avatar_url
                        changed = True
                pin = pins_lookup(pid)
                if not pin:
                    # Persona exists but no PIN recoverable -> issue a fresh one
                    # and persist it (self-heal). Never rotate on an unreadable
                    # pins.json (a transient read failure must not change a PIN).
                    if not pins_file_ok():
                        return False, "pins.json unreadable; not rotating the lock"
                    pin = _valid_pin or "".join(secrets.choice("0123456789") for _ in range(6))
                    existing["lock"] = pin
                    changed = True
                if not changed:
                    out = {"success": True, "exists": True, "persona": pid, "pin": pin,
                           "name": existing.get("name") or pid}
                    if renamed is not None:
                        out["renamed"] = renamed
                    return True, out
            else:
                if rename:
                    return False, "persona not found"
                # A schema change that hides the persona list must never rotate a
                # PIN the household already wrote down: reuse the durable one.
                pin = _valid_pin or pins_lookup(pid) or "".join(
                    secrets.choice("0123456789") for _ in range(6))
                entry_name = (name or "").strip()[:32] or pid
                # Never create a duplicate label: the second member would be
                # unresolvable at sign-in. Fall back to the unique username.
                if any(isinstance(p, dict) and str(p.get("name") or "").strip().lower() == entry_name.lower()
                       for p in personas):
                    entry_name = pid
                entry = {"id": pid, "name": entry_name, "history": "own", "lock": pin}
                avatar_url = make_avatar_png(pid, name or pid)
                if avatar_url:
                    entry["avatar"] = avatar_url
                personas.append(entry)
        _aios_config_request("PUT", {"config": user_data})
        if remove:
            remove_avatar(pid, str(existing.get("name") or "") if isinstance(existing, dict) else "")
        out = {"success": True, "persona": pid, "pin": pin,
               "name": (existing.get("name") if existing is not None else entry.get("name")) or pid}
        if renamed is not None:
            out["renamed"] = renamed
        return True, out
    except Exception as exc:
        return False, f"config api failed: {exc}"


# --------------------------------------------------------------------------
# request handler
# --------------------------------------------------------------------------
class _CIQuery(dict):
    """parse_qs result with case-insensitive .get(): the Roku app lowercases
    query names (tmdbid=, episode=), the Core apps send camelCase (tmdbId=);
    the routes below read one spelling."""

    def __init__(self, pairs):
        super().__init__(pairs)
        self._ci = {str(k).lower(): v for k, v in pairs.items()}

    def get(self, key, default=None):
        v = dict.get(self, key)
        if v is not None:
            return v
        return self._ci.get(str(key).lower(), default)


def _read_chunked_body(rfile, limit: int) -> bytes:
    out = bytearray()
    while True:
        line = rfile.readline(4096)
        if not line or (len(line) == 4096 and not line.endswith(b"\n")):
            raise ValueError("malformed chunk header")
        chunk_len = int(line.split(b";", 1)[0].strip(), 16)
        if chunk_len < 0:
            raise ValueError("negative chunk length")
        if chunk_len == 0:
            for _ in range(64):
                tr = rfile.readline(4096)
                if not tr or tr in (b"\r\n", b"\n"):
                    return bytes(out)
            raise ValueError("too many trailers")
        if len(out) + chunk_len > limit:
            raise OverflowError("body too large")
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
    server_version = "moonbase-lite"
    timeout = 30

    def log_message(self, fmt, *args):  # quieter logs, still useful
        msg = fmt % args
        # never write credential query values into the request log
        msg = re.sub(r"(?i)([?&](?:apikey|api_key|secret)=)[^&\s]+", r"\1<redacted>", msg)
        sys.stderr.write("%s %s\n" % (self.address_string(), msg))

    # -- plumbing ----------------------------------------------------------
    def _send(self, code: int, obj, ctype="application/json", cache="no-store"):
        body = obj if isinstance(obj, bytes) else json.dumps(
            obj, ensure_ascii=False).encode("utf-8")
        ctype = re.sub(r"[\r\n]+", " ", str(ctype or "application/octet-stream")).strip()
        cache = re.sub(r"[\r\n]+", " ", str(cache or "no-store")).strip()
        self._sent = True
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _read_raw_body(self, limit: int = 2_000_000):
        """-> (bytes, status_err_code_or_None, err_msg_or_None)."""
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        cl_hdr = self.headers.get("Content-Length")
        if te:
            if cl_hdr is not None or "chunked" not in te:
                self.close_connection = True
                return b"", 400, "invalid transfer framing"
            try:
                return _read_chunked_body(self.rfile, limit), None, None
            except OverflowError:
                self.close_connection = True
                return b"", 413, "body too large"
            except ValueError as exc:
                self.close_connection = True
                return b"", 400, str(exc)
        if cl_hdr is None:
            return b"", None, None
        try:
            n = int(cl_hdr)
        except ValueError:
            self.close_connection = True
            return b"", 400, "invalid Content-Length"
        if n < 0:
            self.close_connection = True
            return b"", 400, "invalid Content-Length"
        if n > limit:
            self.close_connection = True
            return b"", 413, "body too large"
        if n == 0:
            return b"", None, None
        raw = self.rfile.read(n)
        if len(raw) < n:
            self.close_connection = True
            return b"", 400, "truncated body"
        return raw, None, None

    def _read_body(self, limit: int = 2_000_000):
        raw, err_code, _ = self._read_raw_body(limit)
        if err_code or not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _read_body_strict(self, limit: int = 2_000_000):
        """(dict, None) on success; (None, error) on malformed/non-object JSON."""
        raw, err_code, err_msg = self._read_raw_body(limit)
        if err_code:
            return None, err_msg
        if not raw:
            return None, "empty body"
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            return None, "invalid JSON"
        if not isinstance(data, dict):
            return None, "body must be an object"
        return data, None

    def _row_server(self):
        """Base URL this request's client is signed in at (see _row_server_for_request)."""
        return _row_server_for_request(self.headers.get("Host"), self.headers.get("X-Msp-Orig"))

    def _caller(self):
        auth = self.headers.get("Authorization", "")
        if not auth:
            # image widgets cannot set headers; clients append the token in the query
            q = _CIQuery(urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query))
            tok = (q.get("ApiKey") or q.get("api_key") or [""])[0].strip()
            if tok and any(c in tok for c in ('"', "\r", "\n")):
                self._send(401, {"error": "A valid user token is required"})
                return None, False
            if tok:
                auth = 'MediaBrowser Token="%s"' % tok
        user, ok = whoami(auth)
        uid = (user or {}).get("id") or ""
        if not ok or not uid:
            self._send(401, {"error": "A valid user token is required"})
            return None, False
        d = persona_directory()
        is_admin = bool(d["primary"]) and uid == d["primary"]
        persona = None if is_admin else d["map"].get(uid)
        now_m = time.monotonic()
        can_retry = not d.get("fail_ts") or now_m - d["fail_ts"] >= 30.0
        if not is_admin and persona is None and can_retry and now_m - d["ts"] > 15.0:
            # uid missing from the snapshot: a persona provisioned since the
            # last refresh (new members' PINs must work immediately, not in 5 min)
            d = persona_directory(force=True)
            is_admin = bool(d["primary"]) and uid == d["primary"]
            persona = None if is_admin else d["map"].get(uid)
        return {"id": uid, "admin": is_admin, "persona": persona, "user": user, "auth": auth}, True

    # -- Similar+ (2026-10-15) ---------------------------------------------
    def _similar_plus_route(self, path, query):
        caller, ok = self._caller()
        if not ok:
            return
        item_id = (path[len("/SimilarPlus/"):] or "").strip("/").split("/")[0]
        if len(item_id) != 32 or any(c not in "0123456789abcdefABCDEF" for c in item_id):
            self._send(404, {"error": "not found"})
            return
        auth = caller["auth"]
        payload, err = similar_plus(auth, caller, item_id)
        if payload is not None:
            self._send(200, payload)
            return
        print("similar+: fallback for %s (%s)" % (item_id, err), flush=True)
        url = (CFG["aios_url"].rstrip("/") + "/jellyfin/Items/%s/Similar"
               % urllib.parse.quote(item_id, safe=""))
        if query:
            url += "?" + urllib.parse.urlencode(query, doseq=True)
        try:
            req = urllib.request.Request(url, headers={"Authorization": auth})
            with urllib.request.urlopen(req, timeout=15) as resp:
                self._send(getattr(resp, "status", 200),
                           json.loads(resp.read().decode("utf-8", "replace")))
        except urllib.error.HTTPError as exc:
            try:
                self._send(exc.code, json.loads(exc.read().decode("utf-8", "replace")))
            except Exception:
                self._send(exc.code, {"error": "similar upstream error"})
        except Exception as exc:
            self._send(502, {"error": "similar unavailable: %s" % exc})

    # -- routing -----------------------------------------------------------
    # ---- synthetic playlist rows (home content engine, 2026-10-16) --------

    def _rows_doc(self) -> dict:
        path = os.path.join(DATA_DIR, "rows.json")
        try:
            st = os.stat(path)
        except OSError:
            return {"rows": []}
        sig = (st.st_mtime_ns, st.st_size)
        with _rows_lock:
            if _rows_cache["mtime"] == sig and isinstance(_rows_cache["doc"], dict):
                return _rows_cache["doc"]
        try:
            with open(path, "r", encoding="utf-8") as f:
                doc = json.load(f)
            if not isinstance(doc, dict):
                raise ValueError("rows.json is not an object")
            with _rows_lock:
                _rows_cache["doc"] = doc
                _rows_cache["mtime"] = sig
            return doc
        except Exception as exc:
            print("rows.json read failed: %s" % exc, flush=True)
        with _rows_lock:
            return _rows_cache["doc"] if isinstance(_rows_cache["doc"], dict) else {"rows": []}

    def _user_rows_doc(self, uid: str) -> dict:
        """Per-member rows (moonfin-for-you.py). No file -> {} -> shared rows."""
        if not uid:
            return {}
        key = _user_key(uid)
        path = os.path.join(DATA_DIR, "users", "rows-" + key + ".json")
        try:
            st = os.stat(path)
        except OSError:
            return {}
        sig = (st.st_mtime_ns, st.st_size)
        with _rows_lock:
            hit = _user_rows_cache.get(path)
            if hit and hit[0] == sig and isinstance(hit[1], dict):
                _user_rows_cache.move_to_end(path)
                return hit[1]
        try:
            with open(path, "r", encoding="utf-8") as f:
                doc = json.load(f)
            if not isinstance(doc, dict):
                return {}
            with _rows_lock:
                _user_rows_cache[path] = (sig, doc)
                _user_rows_cache.move_to_end(path)
                while len(_user_rows_cache) > _USER_ROWS_MAX:
                    _user_rows_cache.popitem(last=False)
            return doc
        except Exception as exc:
            print("user rows read failed (%s): %s" % (path, exc), flush=True)
            return {}

    def _playlist_items(self, pid: str, query: dict):
        caller, ok = self._caller()
        if not ok:
            return
        pid = urllib.parse.unquote(pid)
        u_rows = self._user_rows_doc(caller.get("id") or "").get("rows")
        row = next((r for r in (u_rows if isinstance(u_rows, list) else [])
                    if isinstance(r, dict) and r.get("id") == pid), None)
        if row is None:
            s_rows = self._rows_doc().get("rows")
            row = next((r for r in (s_rows if isinstance(s_rows, list) else [])
                        if isinstance(r, dict) and r.get("id") == pid), None)
        if row is None:
            self._send(404, {"error": "unknown playlist"})
            return
        ids = [i for i in (row.get("items") or []) if isinstance(i, str) and i][:100]
        items = []
        if ids:
            qs = [(k, v) for k, vs in query.items() if k.lower() != "ids" for v in vs]
            url = (CFG["aios_url"].rstrip("/") + "/jellyfin/Items?Ids=" +
                   ",".join(urllib.parse.quote(i, safe="") for i in ids))
            if qs:
                url += "&" + urllib.parse.urlencode(qs)
            auth = caller["auth"]
            try:
                data = _http_get_json(url, {"Authorization": auth}, timeout=20)
                raw_items = data.get("Items") if isinstance(data, dict) and isinstance(data.get("Items"), list) else []
                by_id = {}
                for it in raw_items:
                    if not isinstance(it, dict):
                        continue
                    iid = str(it.get("Id") or it.get("id") or "")
                    if iid:
                        by_id[iid] = it
                items = [by_id[i] for i in ids if i in by_id]
            except Exception as exc:
                print("playlist items upstream failed (%s): %s" % (pid, exc), flush=True)
        self._trailer_fix(items)
        self._send(200, {"Items": items, "TotalRecordCount": len(items),
                         "StartIndex": 0})

    @staticmethod
    def _trailer_fix(items):
        """Swap unplayable/missing RemoteTrailers for the known-good link.

        Playlist rows come straight from AIOStreams (not through pi-filter),
        so the shared trailer fix map has to be applied here too. Best effort:
        any failure leaves the items as AIOStreams sent them.
        """
        try:
            if "/usr/local/bin" not in sys.path:
                sys.path.append("/usr/local/bin")
            import aios_enrich
            aios_enrich.apply_trailer_fix({"Items": items})
        except Exception:
            pass

    def _avatar_route(self, uid):
        uid = urllib.parse.unquote(uid or "")
        name = _avatar_name_for_uid(uid)
        slug = _avatar_slug(name)[:64]
        if slug and _SAFE_AVATAR_SLUG_RE.match(slug):
            adir = os.path.join(DATA_DIR, "avatars")
            for ext, ctype in (("png", "image/png"), ("jpg", "image/jpeg"),
                               ("webp", "image/webp")):
                path = os.path.join(adir, slug + "." + ext)
                try:
                    if os.path.isfile(path):
                        with open(path, "rb") as fh:
                            data = fh.read()
                        self._send(200, data, ctype=ctype,
                                   cache="private, max-age=300")
                        return
                except OSError:
                    continue
        # No dashboard picture yet: hand the request to AIOStreams, which
        # serves its own generated avatar (initials on a gradient). Falling back
        # to a generic logo here would *replace* a working picture with the same
        # one for everyone - that regression is why this passthrough exists.
        p0 = urllib.parse.urlparse(self.path).path
        if (not self.path.startswith("/") or self.path.startswith("//")
                or "\r" in self.path or "\n" in self.path
                or ".." in p0.split("/")):
            self._send(400, {"error": "invalid path"})
            return
        try:
            req = urllib.request.Request(CFG["aios_url"].rstrip("/") + self.path)
            for h in ("Authorization", "Accept"):
                v = self.headers.get(h)
                if v and "\r" not in v and "\n" not in v:
                    req.add_header(h, v)
            with urllib.request.urlopen(req, timeout=15) as r:
                body = r.read(_MAX_UPSTREAM_AVATAR + 1)
                ctype = r.headers.get("content-type") or "application/octet-stream"
            if len(body) > _MAX_UPSTREAM_AVATAR:
                self._send(502, {"error": "image too large"})
                return
            self._send(200, body, ctype=ctype, cache="private, max-age=300")
        except urllib.error.HTTPError as exc:
            self._send(exc.code, {"error": "no image"})
        except Exception:
            self._send(404, {"error": "no image"})

    def _playlist_list(self):
        caller, ok = self._caller()
        if not ok:
            return
        # Per-user rows first, then shared-only rows (same resolution as items).
        u_raw = self._user_rows_doc(caller.get("id") or "").get("rows")
        s_raw = self._rows_doc().get("rows")
        user_rows = [r for r in (u_raw if isinstance(u_raw, list) else []) if isinstance(r, dict)]
        shared = [r for r in (s_raw if isinstance(s_raw, list) else []) if isinstance(r, dict)]
        seen = {r.get("id") for r in user_rows}
        rows = list(user_rows) + [r for r in shared if r.get("id") not in seen]
        items = [{"Id": r.get("id"), "Name": r.get("name"), "Type": "Playlist",
                  "MediaType": "Video", "ChildCount": len(r.get("items") or []),
                  "RecursiveItemCount": len(r.get("items") or [])}
                 for r in rows if r.get("items")]
        self._send(200, {"Items": items, "TotalRecordCount": len(items),
                         "StartIndex": 0})

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_PUT(self):
        self._route("PUT")

    def do_DELETE(self):
        self._route("DELETE")

    def _route(self, method: str):
        self._sent = False
        try:
            self._route_inner(method)
        except Exception as exc:
            import traceback
            traceback.print_exc()
            if not self._sent:
                self._send(500, {"error": f"shim error: {exc}"})

    def _route_inner(self, method: str):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = _CIQuery(urllib.parse.parse_qs(parsed.query))
        if path.startswith("/SimilarPlus/"):
            if method != "GET":
                return self._send(405, {"error": "GET only"})
            self._similar_plus_route(path, query)
            return
        # Profile pictures. AIOStreams 404s for every persona (it only has an
        # image for the config account), which is why TV avatars came out blank.
        m = re.search(r"/Users/([^/]+)/Images/Primary$", path)
        if m:
            if method != "GET":
                return self._send(405, {"error": "GET only"})
            self._avatar_route(m.group(1))
            return
        m = _PLAYLIST_ITEMS_RE.search(path)
        if m:
            if method != "GET":
                return self._send(405, {"error": "GET only"})
            self._playlist_items(m.group(1), query)
            return
        if path.endswith("/Playlists"):
            if method != "GET":
                return self._send(405, {"error": "GET only"})
            self._playlist_list()
            return
        if path != "/Moonfin" and not path.startswith("/Moonfin/"):
            self._send(404, {"error": "not found"})
            return
        rel = path[len("/Moonfin"):] or "/"

        # ---- unauthenticated-ish web stubs ---------------------------------
        if rel == "/Web/loader.js":
            self._send(200, b"/* moonbase-lite: no web runtime customization */\n",
                       ctype="application/javascript")
            return
        # Rating/provider logos (tmdb.svg, imdb.svg, rt-fresh.svg ...). Clients
        # paint these as <img>, which sends no Authorization header — that is why
        # they used to 401 and the badges came out blank.
        if rel.startswith("/Assets/") and method == "GET":
            name = rel[len("/Assets/"):]
            apath = os.path.join(BASE, "assets", name)
            if re.fullmatch(r"[A-Za-z0-9_-]{1,64}\.svg", name):
                try:
                    if os.path.isfile(apath):
                        with open(apath, "rb") as fh:
                            data = fh.read()
                        self._send(200, data, ctype="image/svg+xml",
                                   cache="public, max-age=604800, immutable")
                        return
                except OSError:
                    pass
            self._send(404, {"error": "no such asset"})
            return

        # Dashboard pushes a member's picture here; keyed by display name so
        # neither side needs a persona-id map.
        if rel == "/Admin/Avatar" and method == "POST":
            want = str(CFG.get("admin_token") or "")
            got = self.headers.get("X-Admin-Token") or ""
            if not want or not secrets.compare_digest(got, want):
                self._send(403, {"error": "admin token required"})
                return
            body, err = self._read_body_strict(limit=750_000)
            if body is None:
                self._send(413 if err == "body too large" else 400, {"error": err})
                return
            name = str(body.get("username") or "").strip()
            b64 = re.sub(r"\s+", "", str(body.get("data") or ""))
            ext = {"image/png": "png", "image/jpeg": "jpg", "image/jpg": "jpg",
                   "image/webp": "webp"}.get(str(body.get("mime") or "image/png").lower())
            # Land the file on the right persona even when the dashboard's
            # display name is a variant: "Faraz Khan" vs persona "Faraz".
            names = persona_directory().get("map") or {}
            low = name.lower()
            resolved = ""
            for pname in names.values():
                if str(pname).lower() == low:
                    resolved = str(pname)
                    break
            if not resolved:
                head = low.split(" ")[0]
                for pname in names.values():
                    if str(pname).lower().split(" ")[0] == head:
                        resolved = str(pname)
                        break
            slug = _avatar_slug(resolved or name)[:64]
            if not slug or not _SAFE_AVATAR_SLUG_RE.match(slug) or not b64 or not ext:
                self._send(400, {"error": "username, data and mime are required"})
                return
            if len(b64) > 700_000:
                self._send(413, {"error": "image too large (max 512KB)"})
                return
            try:
                raw = base64.b64decode(b64, validate=True)
            except Exception:
                self._send(400, {"error": "invalid image data"})
                return
            if not raw or len(raw) > 512 * 1024:
                self._send(413, {"error": "image too large (max 512KB)"})
                return
            adir = os.path.join(DATA_DIR, "avatars")
            os.makedirs(adir, exist_ok=True)
            target = os.path.join(adir, slug + "." + ext)
            tmp = "%s.%d.%d.%s.tmp" % (target, os.getpid(), threading.get_ident(), secrets.token_hex(4))
            try:
                with open(tmp, "xb") as fh:
                    fh.write(raw)
                os.replace(tmp, target)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            for old in ("png", "jpg", "webp"):
                if old != ext:
                    try:
                        os.remove(os.path.join(adir, slug + "." + old))
                    except OSError:
                        pass
            public_url = ("https://aiostreams.mysweetpea.cc/member-avatars/%s.%s?v=%s"
                          % (slug, ext, hashlib.sha256(raw).hexdigest()[:12]))
            ok_cfg, err_cfg = _set_profile_avatar_url(resolved or name, public_url)
            if not ok_cfg:
                self._send(502, {"ok": False,
                                 "error": "profile avatar URL update failed: %s" % err_cfg})
                return
            self._send(200, {"ok": True, "name": resolved or name,
                             "bytes": len(raw), "profileAvatar": True})
            return

        # Dashboard removes a member's custom picture here so TVs fall back to
        # AIOStreams' generated initials again instead of keeping a stale face.
        if rel == "/Admin/Avatar" and method == "DELETE":
            want = str(CFG.get("admin_token") or "")
            got = self.headers.get("X-Admin-Token") or ""
            if not want or not secrets.compare_digest(got, want):
                self._send(403, {"error": "admin token required"})
                return
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query or "")
            name = str((qs.get("username") or [""])[0]).strip()
            names = persona_directory().get("map") or {}
            low = name.lower()
            resolved = ""
            for pname in names.values():
                if str(pname).lower() == low:
                    resolved = str(pname)
                    break
            slug = _avatar_slug(resolved or name)[:64]
            removed = 0
            if slug and _SAFE_AVATAR_SLUG_RE.match(slug):
                adir = os.path.join(DATA_DIR, "avatars")
                for ext in ("png", "jpg", "webp"):
                    try:
                        os.remove(os.path.join(adir, slug + "." + ext))
                        removed += 1
                    except OSError:
                        pass
            if slug and _SAFE_AVATAR_SLUG_RE.match(slug) and (resolved or name):
                ok_cfg, err_cfg = _set_profile_avatar_url(resolved or name, None)
                if not ok_cfg:
                    self._send(502, {"ok": False, "removed": removed,
                                     "error": "profile avatar restore failed: %s" % err_cfg})
                    return
            self._send(200, {"ok": True, "removed": removed, "slug": slug,
                             "profileAvatar": True})
            return

        if rel == "/Web/config.json":
            self._send(200, {"defaultServerUrl": CFG["server_url"],
                             "forcedServerUrl": None})
            return

        if rel == "/QuickConnect/Enabled":
            self._send(200, b"true", ctype="application/json")
            return
        if rel == "/QuickConnect/Initiate" and method == "POST":
            secret, code = _qc_new()
            print("qc initiate secret=%s code=%s pending=%d"
                  % (secret[:8], code, len(_QC)), flush=True)
            self._send(200, {"Secret": secret, "Code": code,
                             "Authenticated": False, "AppName": None,
                             "VerificationUri": QC_APPROVE_URL,
                             "VerificationUriComplete": QC_APPROVE_URL + "?code=" + code})
            return
        if rel == "/QuickConnect/Connect" and method == "GET":
            key = (query.get("Secret") or [""])[0]
            found, rec = _qc_find_secret(key)
            if rec is None:
                # Unknown/expired (shim restarted, window passed): telling the
                # client Expired makes it mint a fresh code by itself instead of
                # polling a dead secret forever.
                print("qc poll %s unknown -> expired" % (key or "?")[:8], flush=True)
                self._send(200, {"Authenticated": False, "Expired": True})
                return
            with _QC_LOCK:
                rec["exp"] = min(rec.get("born", time.time()) + 3600,
                                 time.time() + _QC_TTL)
                rec["polls"] = rec.get("polls", 0) + 1
                polls = rec["polls"]
                approved = bool(rec.get("uid") and rec.get("name"))
                code = rec["code"]
            if polls % 6 == 1:
                print("qc poll %s approved=%s code=%s"
                      % (key[:8], approved, code), flush=True)
            self._send(200, {"Authenticated": approved})
            return

        if rel == "/QuickConnect/AuthenticateWithSecret" and method == "POST":
            # POST /Users/AuthenticateWithQuickConnect {Secret} — Jellyfin's
            # hand-off. Mints the session once, then the record is gone.
            body, err = self._read_body_strict()
            if body is None:
                self._send(400, {"error": err})
                return
            key = str(body.get("Secret") or body.get("secret") or "")
            found, rec = _qc_find_secret(key)
            if rec is None:
                print("qc authenticate %s REFUSED (approved=%s)"
                      % (key[:8], bool(rec and rec.get("uid"))), flush=True)
                self._send(401, {"error": "not approved"})
                return
            with _QC_LOCK:
                rec = _QC.get(found)
                name = rec.get("name") if (rec and rec.get("uid") and not rec.get("claiming")) else ""
                if name:
                    rec["claiming"] = True
            if not name:
                print("qc authenticate %s REFUSED (approved=%s)"
                      % (key[:8], bool(rec and rec.get("uid") and rec.get("name"))), flush=True)
                self._send(401, {"error": "not approved"})
                return
            sess = _qc_session(name)
            if not sess:
                with _QC_LOCK:
                    if found in _QC:
                        _QC[found]["claiming"] = False
                print("qc authenticate %s mint failed" % key[:8], flush=True)
                self._send(401, {"error": "sign-in failed"})
                return
            with _QC_LOCK:
                _QC.pop(found, None)
            print("qc authenticate %s OK name=%s" % (key[:8], name), flush=True)
            self._send(200, sess)
            return

        if rel == "/QuickConnect/Authenticate" and method == "GET":
            key = (query.get("secret") or [""])[0]
            found, rec = _qc_find_secret(key)
            if rec is None:
                self._send(404, {})
                return
            with _QC_LOCK:
                rec = _QC.get(found)
                name = rec.get("name") if (rec and rec.get("uid") and not rec.get("claiming")) else ""
                if name:
                    rec["claiming"] = True
            if not name:
                self._send(404, {})
                return
            sess = _qc_session(name)
            if not sess:
                with _QC_LOCK:
                    if found in _QC:
                        _QC[found]["claiming"] = False
                self._send(404, {})
                return
            with _QC_LOCK:
                _QC.pop(found, None)
            self._send(200, sess)
            return

        # token-authenticated provisioning (called by n8n during account creation)
        if rel == "/Admin/Provision":
            self._provision(method)
            return

        # admin: tell every connected client the settings changed. Core apps
        # watch the settings stream and re-pull Settings/Resolved/<profile> on
        # a settingsUpdated event (plugin_sync_service.dart), so a layout edit
        # made straight in the shim's data files reaches every open app without
        # waiting for a relaunch. The Smart-TV client only pulls at launch, so
        # it still needs an app restart. Token-gated like the other admin routes.
        if rel == "/Admin/BroadcastSettings" and method == "POST":
            want = str(CFG.get("admin_token") or "")
            got = self.headers.get("X-Admin-Token", "")
            if not want or not secrets.compare_digest(got, want):
                self._send(403, {"error": "admin token required"})
                return
            with _subs_lock:
                n = len(_subscribers)
            broadcast({"type": "settingsUpdated", "scopes": list(SCOPES)})
            self._send(200, {"success": True, "subscribers": n})
            return

        caller, ok = self._caller()
        if not ok:
            return
        self._dispatch(method, rel, query, caller)

    def _dispatch(self, method, rel, query, caller):
        uid = caller["id"]

        # ---- Quick Connect: approval from a signed-in device ----------------
        if rel == "/QuickConnect/Connect" and method == "POST":
            key = (query.get("secret") or query.get("Secret") or [""])[0]
            found, rec = _qc_find(key)
            if not rec:
                return self._send(404, {"error": "unknown or expired code"})
            name = _qc_approver_name(caller, uid)
            if not name:
                print("qc approve %s REFUSED: approver has no persona" % key[:6], flush=True)
                return self._send(403, {"error": "no media profile for this account"})
            with _QC_LOCK:
                rec = _QC.get(found)
                if not rec or rec["exp"] < time.time():
                    return self._send(404, {"error": "unknown or expired code"})
                if rec.get("uid"):
                    return self._send(200, {"Authenticated": True})
                rec["name"] = name
                rec["uid"] = uid
                code = rec["code"]
            print("qc approve matched_secret=%s matched_code=%s name=%s"
                  % ((found or "")[:8], code, name), flush=True)
            return self._send(200, {"Authenticated": True})

        # Moonfin apps (Core desktop/mobile) approve with
        # POST /QuickConnect/Authorize?code=<6 digits>&userId=<their uid> and
        # require the bare boolean answer. The token picks the persona; the
        # userId parameter is ignored.
        if rel == "/QuickConnect/Authorize" and method == "POST":
            code = str((query.get("code") or query.get("Code") or [""])[0]).strip()
            found, rec = _qc_find_code(code)
            if not rec:
                return self._send(404, {"error": "unknown or expired code"})
            name = _qc_approver_name(caller, uid)
            if not name:
                print("qc authorize %s REFUSED: approver has no persona" % code, flush=True)
                return self._send(403, {"message": "This account cannot authorize Quick Connect"})
            with _QC_LOCK:
                rec = _QC.get(found)
                if not rec or rec["exp"] < time.time():
                    return self._send(404, {"error": "unknown or expired code"})
                if rec.get("uid"):
                    return self._send(200, True)
                rec["name"] = name
                rec["uid"] = uid
            print("qc authorize code=%s name=%s caller=%s"
                  % (code, name, uid[:8]), flush=True)
            return self._send(200, True)

        # ---- server-side PINs (Moonfin 3.0 ServerPinService) --------------
        if rel in ("/Pin", "/Pin/Verify") or re.fullmatch(r"/Users/[^/]+/Pin", rel):
            self._pin_routes(method, rel, caller)
            return

        # ---- ping / defaults ----------------------------------------------
        if method == "GET" and rel == "/Ping":
            defaults = load_defaults()
            resp = {
                "installed": True,
                "version": CFG["version"],
                "settingsSyncEnabled": True,
                "serverName": "MySweetPea",
                "seerrEnabled": False,
                "seerrUrl": None,
                "jellyseerrEnabled": False,
                "jellyseerrUrl": None,
                "mdblistAvailable": bool(CFG.get("mdblist_key")),
                "tmdbAvailable": bool(tmdb_key()),
                "tmdbThumbsSupported": False,
                "tmdbDetailsSupported": False,
                "tmdbPersonLinksSupported": bool(tmdb_key()),
                "tmdbReviewsSupported": bool(tmdb_key()),
                "messagesSupported": True,
                "recommendationsSupported": False,
                "defaultSettings": defaults or None,
            }
            self._send(200, resp)
            return

        if method == "GET" and rel == "/Defaults":
            self._send(200, load_defaults())
            return

        # ---- graceful stubs: no AIOStreams-side backing --------------------
        # Same "feature off" shapes the Moonbase plugin returns when a feature
        # is disabled; stops client error logs and probe loops on this server.
        if method == "GET" and rel == "/Games/Libraries":
            self._send(200, [])
            return
        if method == "GET" and rel == "/Seerr/Status":
            self._send(200, {"enabled": False, "authenticated": False, "url": None})
            return
        if method == "GET" and rel == "/Seerr/Config":
            self._send(200, {"enabled": False, "url": None, "displayName": "Seerr",
                             "variant": "seerr", "userEnabled": True})
            return
        if method == "GET" and rel == "/AnimeMarkers/Items":
            self._send(200, {"enabled": False, "items": {}})
            return
        if method == "GET" and rel == "/AnimeMarkers/Series":
            self._send(200, {"enabled": False, "matched": False,
                             "episodes": {}, "seasons": {}})
            return
        # Feature-off stubs for the Smart-TV extras (kill the 404 retry loops):
        # WatchParty asks /Config before showing the party buttons; PosterBadges
        # is read by Settings; the Seerr arr-calendar probes fire when a member
        # opens a series page without a Seerr backend.
        if method == "GET" and rel == "/WatchParty/Config":
            self._send(200, {"enabled": False})
            return
        if method == "GET" and rel == "/PosterBadges/Items":
            self._send(200, {"enabled": False, "version": "0", "items": {}})
            return
        if method == "GET" and rel in ("/Seerr/Sonarr/Calendar", "/Seerr/Radarr/Calendar"):
            self._send(200, [])
            return
        if method == "GET" and rel in ("/Seerr/Api/settings/sonarr", "/Seerr/Api/settings/radarr"):
            self._send(200, [])
            return
        # Seerr's public settings + the caller's Seerr account are asked on
        # detail screens even with the feature off (Roku SeerrUtils): a 404
        # there logs an error per screen. Answer the feature-off shapes.
        if method == "GET" and rel == "/Seerr/Api/settings/public":
            self._send(200, {"initialized": True, "title": "Seerr",
                             "movie4kEnabled": False, "series4kEnabled": False})
            return
        if method == "GET" and rel == "/Seerr/Api/auth/me":
            self._send(200, {"id": 0, "displayName": "", "settings": {}})
            return
        # The search screen asks Seerr for its own results on every query even
        # with the feature off; an empty page beats a 404 per keystroke.
        if method == "GET" and rel == "/Seerr/Api/search":
            try:
                page = int((query.get("page") or ["1"])[0])
            except ValueError:
                page = 1
            self._send(200, {"page": page, "totalPages": 0, "totalResults": 0,
                             "results": []})
            return

        # ---- tmdb: next episode to air (needs tmdb.key or config tmdb_key) ---
        if method == "GET" and rel == "/Tmdb/NextEpisode":
            tmdb_id = (query.get("tmdbId") or [""])[0].strip()
            if not _ASCII_DIGITS_RE.match(tmdb_id):
                self._send(400, {"error": "tmdbId required"})
                return
            resolved = resolve_profile(uid, "mobile")
            key = str(resolved.get("tmdbApiKey") or "").strip() or tmdb_key()
            if not key:
                self._send(200, {"success": False,
                                 "error": "No TMDB API key configured on the server."})
                return
            self._send(200, tmdb_next_episode(tmdb_id, key))
            return

        # ---- tmdb: per-episode rating (mirrors Moonbase Tmdb/EpisodeRating) --
        if method == "GET" and rel == "/Tmdb/EpisodeRating":
            tmdb_id = (query.get("tmdbId") or [""])[0].strip()
            season = (query.get("season") or [""])[0].strip()
            episode = (query.get("episode") or [""])[0].strip()
            if not (_ASCII_DIGITS_RE.match(tmdb_id) and _ASCII_DIGITS_RE.match(season)
                    and _ASCII_DIGITS_RE.match(episode)):
                self._send(400, {"error": "tmdbId, season and episode required"})
                return
            resolved = resolve_profile(uid, "mobile")
            key = str(resolved.get("tmdbApiKey") or "").strip() or tmdb_key()
            if not key:
                self._send(200, {"success": False,
                                 "error": "No TMDB API key configured on the server."})
                return
            self._send(200, tmdb_episode_rating(tmdb_id, int(season), int(episode), key))
            return

        # ---- tmdb: per-season episode ratings (TV season page) --------------
        if method == "GET" and rel == "/Tmdb/SeasonRatings":
            tmdb_id = (query.get("tmdbId") or [""])[0].strip()
            season = (query.get("season") or [""])[0].strip()
            if not (_ASCII_DIGITS_RE.match(tmdb_id) and _ASCII_DIGITS_RE.match(season)):
                self._send(400, {"error": "tmdbId and season required"})
                return
            resolved = resolve_profile(uid, "mobile")
            key = str(resolved.get("tmdbApiKey") or "").strip() or tmdb_key()
            if not key:
                self._send(200, {"success": False,
                                 "error": "No TMDB API key configured on the server."})
                return
            self._send(200, tmdb_season_ratings(tmdb_id, int(season), key))
            return

        # ---- tmdb: production companies + studio logo images ---------------
        if method == "GET" and rel == "/Tmdb/ProductionCompanies":
            tmdb_id = (query.get("tmdbId") or [""])[0].strip()
            mtype = ("tv" if (query.get("type") or [""])[0].strip().lower() == "tv"
                     else "movie")
            if not _ASCII_DIGITS_RE.match(tmdb_id):
                self._send(400, {"error": "tmdbId required"})
                return
            resolved = resolve_profile(uid, "mobile")
            key = str(resolved.get("tmdbApiKey") or "").strip() or tmdb_key()
            if not key:
                self._send(200, {"success": False,
                                 "error": "No TMDB API key configured on the server."})
                return
            self._send(200, tmdb_production_companies(tmdb_id, mtype, key))
            return

        if method == "GET" and rel.startswith("/Tmdb/StudioImage/"):
            try:
                company_id = int(rel.split("/", 3)[-1])
            except ValueError:
                self._send(400, {"error": "companyId required"})
                return
            resolved = resolve_profile(uid, "mobile")
            key = str(resolved.get("tmdbApiKey") or "").strip() or tmdb_key()
            logo = tmdb_studio_image(company_id, key) if key else None
            if logo:
                self._send(200, logo, ctype="image/png",
                           cache="public, max-age=31536000, immutable")
            else:
                self._send(404, {"error": "no logo"})
            return

        # ---- tmdb: user reviews (Moonfin 3.0 detail pages) -----------------
        if method == "GET" and rel == "/Tmdb/Reviews":
            tmdb_id = (query.get("tmdbId") or [""])[0].strip()
            mtype = (query.get("type") or ["movie"])[0].strip().lower()
            language = (query.get("language") or [""])[0].strip()
            if not _ASCII_DIGITS_RE.match(tmdb_id):
                self._send(400, {"error": "tmdbId required"})
                return
            if language and not _LANG_TAG_RE.match(language):
                language = ""
            resolved = resolve_profile(uid, "mobile")
            key = str(resolved.get("tmdbApiKey") or "").strip() or tmdb_key()
            if not key:
                self._send(200, {"reviews": []})
                return
            self._send(200, tmdb_reviews(int(tmdb_id), mtype, language, key))
            return

        # ---- tmdb: person external links (person detail pages) -------------
        if method == "GET" and rel == "/Tmdb/PersonLinks":
            tmdb_id = (query.get("tmdbId") or [""])[0].strip()
            if not _ASCII_DIGITS_RE.match(tmdb_id):
                self._send(400, {"error": "tmdbId required"})
                return
            resolved = resolve_profile(uid, "mobile")
            key = str(resolved.get("tmdbApiKey") or "").strip() or tmdb_key()
            if not key:
                self._send(200, {})
                return
            self._send(200, tmdb_person_links(int(tmdb_id), key))
            return

        # ---- settings -------------------------------------------------------
        if rel == "/Settings/Stream" and method == "GET":
            self._sse()
            return

        if rel == "/Settings" and method == "GET":
            # Expose the effective per-scope profiles: device/fleet pins win over
            # the stored scope, exactly as resolve_profile() does. Clients that
            # auto-pull Settings (the Smart-TV app's syncOnLogin) read these
            # scopes directly instead of /Settings/Resolved/<scope>, so without
            # this merge SCOPE_PINS never reached them.
            doc = load_user(uid)
            row_server = self._row_server()
            for sc in SCOPES:
                base = doc.get(sc) if isinstance(doc.get(sc), dict) else {}
                merged = dict(base)
                merge_flat(merged, PINS)
                merge_flat(merged, SCOPE_PINS.get(sc, {}))
                if isinstance(merged.get("homeSections"), list):
                    merged["homeSections"] = _tv_alias_sections(merged["homeSections"], row_server)
                doc[sc] = merged
            tv_secs = _tv_home_sections(doc, row_server)
            if tv_secs:
                doc["tv"]["homeSections"] = tv_secs
                # Also give the device scopes the sections layout. A device whose
                # sync profile was switched to Mobile/Desktop (Settings -> Sync
                # profile) would otherwise resolve Home from that scope's
                # homeRowOrder, which cannot name plugin rows (they come back as
                # "none"), so the custom rows silently vanish on that device.
                # homeRowsFromProfile() takes homeSections first when present.
                for _sc in ("mobile", "desktop"):
                    if not isinstance((doc.get(_sc) or {}).get("homeSections"), list) or not doc[_sc]["homeSections"]:
                        doc[_sc]["homeSections"] = tv_secs
            self._send(200, doc)
            return

        if rel in ("/Settings", "/settings") and method == "POST":
            body, err = self._read_body_strict()
            if body is None:
                return self._send(400, {"error": err})
            payload = body.get("settings") if "settings" in body else (
                body.get("Settings") if "Settings" in body else body)
            if not isinstance(payload, dict):
                return self._send(400, {"error": "settings must be an object"})
            with _settings_lock:
                doc = load_user(uid)
                touched = []
                for key in list(payload.keys()):
                    low = key.lower()
                    if low in SCOPES and isinstance(payload[key], dict):
                        merge_flat(doc[low], {k: v for k, v in payload[key].items() if k.lower() != "homesections"})
                        touched.append(low)
                    elif low in ("hiddencontentbaselines", "syncenabled"):
                        doc[low] = payload[key]
                save_user(uid, doc)
            broadcast({"type": "settingsUpdated", "userId": uid,
                       "scopes": touched or ["global"]})
            self._send(200, {"success": True})
            return

        if rel in ("/Settings", "/settings") and method == "DELETE":
            doc = {"schemaVersion": SCHEMA_VERSION}
            for scope in SCOPES:
                doc[scope] = {}
            # Same lock as every other settings write: an unguarded reset can
            # land between a concurrent POST's load and save and lose it.
            with _settings_lock:
                save_user(uid, doc)
            broadcast({"type": "settingsUpdated", "userId": uid, "scopes": list(SCOPES)})
            self._send(200, {"success": True})
            return

        if rel.startswith("/Settings/Resolved/") and method == "GET":
            parts = rel.split("/")
            scope = parts[3].lower() if len(parts) == 4 else ""
            if scope not in SCOPES:
                self._send(404, {"error": "unknown scope"})
                return
            resolved = resolve_profile(uid, scope, self._row_server())
            if not resolved and not load_defaults():
                self._send(404, {"error": "No settings found"})
                return
            self._send(200, resolved)
            return

        if rel.startswith("/Settings/Profile/") and method == "POST":
            parts = rel.split("/")
            scope = parts[3].lower() if len(parts) == 4 else ""
            if scope not in SCOPES:
                self._send(404, {"error": "unknown scope"})
                return
            body, err = self._read_body_strict()
            if body is None:
                return self._send(400, {"error": err})
            flat = body["profile"] if "profile" in body else body.get("Profile", {})
            if not isinstance(flat, dict):
                self._send(400, {"error": "profile must be an object"})
                return
            try:
                print("PROFILE PUSH scope=%s genres=%r navpos=%r fav=%r keys=%d %s"
                      % (scope, flat.get("showGenresButton"), flat.get("navbarPosition"),
                         flat.get("showFavoritesButton"), len(flat),
                         ",".join(sorted(flat.keys())[:12])), flush=True)
            except Exception:
                pass
            with _settings_lock:
                doc = load_user(uid)
                merge_flat(doc[scope], {k: v for k, v in flat.items() if k.lower() != "homesections"})
                save_user(uid, doc)
            broadcast({"type": "settingsUpdated", "userId": uid, "scopes": [scope]})
            self._send(200, {"success": True, "profile": scope})
            return

        if rel.startswith("/Settings/Profile/") and method == "DELETE":
            parts = rel.split("/")
            scope = parts[3].lower() if len(parts) == 4 else ""
            if scope not in SCOPES:
                self._send(404, {"error": "unknown scope"})
                return
            with _settings_lock:
                doc = load_user(uid)
                doc[scope] = {}
                save_user(uid, doc)
            broadcast({"type": "settingsUpdated", "userId": uid, "scopes": [scope]})
            self._send(200, {"success": True})
            return

        # admin: push defaults into every user file
        if rel == "/Admin/PushDefaults" and method == "POST":
            if not caller["admin"]:
                self._send(403, {"error": "admin required"})
                return
            body = self._read_body()
            overwrite = bool(body.get("overwrite"))
            defaults = load_defaults()
            users_dir = os.path.join(DATA_DIR, "users")
            count = 0
            with _settings_lock:
                for name in os.listdir(users_dir):
                    # rows-*.json are generated content rows, not settings.
                    if not name.endswith(".json") or name.startswith("rows-"):
                        continue
                    fp = os.path.join(users_dir, name)
                    doc = _read_json(fp, None)
                    if not isinstance(doc, dict):
                        continue
                    for scope in SCOPES:
                        if overwrite or not doc.get(scope):
                            doc[scope] = dict(defaults) if overwrite else merge_flat(
                                doc.get(scope) or {}, defaults)
                        else:
                            merge_flat(doc[scope], defaults)
                    _write_json(fp, doc)
                    count += 1
            broadcast({"type": "settingsUpdated", "scopes": list(SCOPES)})
            self._send(200, {"success": True, "users": count})
            return

        # ---- themes ----------------------------------------------------------
        if rel == "/Themes" and method == "GET":
            themes = []
            tf = os.path.join(DATA_DIR, "themes")
            for name in sorted(os.listdir(tf)):
                if name.endswith(".json"):
                    t = _read_json(os.path.join(tf, name), None)
                    if isinstance(t, dict):
                        themes.append(t)
            self._send(200, themes)
            return

        if rel.startswith("/Themes/") and method == "GET":
            tid = rel.split("/", 2)[-1]
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", tid):
                return self._send(400, {"error": "invalid theme id"})
            t = _read_json(os.path.join(DATA_DIR, "themes", tid + ".json"), None)
            if t is None:
                self._send(404, {"error": "theme not found"})
                return
            self._send(200, t)
            return

        if rel == "/Admin/Themes" and method == "POST":
            if not caller["admin"]:
                self._send(403, {"error": "admin required"})
                return
            theme, err = self._read_body_strict()
            if theme is None:
                return self._send(400, {"error": err})
            tid = str(theme.get("id") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", tid):
                return self._send(400, {"error": "invalid theme id"})
            _write_json(os.path.join(DATA_DIR, "themes", tid + ".json"), theme)
            broadcast({"type": "themesChanged"})
            self._send(200, {"success": True, "id": tid})
            return

        # ---- messages --------------------------------------------------------
        if rel == "/Messages" and method == "GET":
            now_ms = time.time() * 1000
            is_admin = caller["admin"]
            items = []
            for m in load_messages():
                if not isinstance(m, dict):
                    continue
                start = m.get("startUtc")
                end = m.get("endUtc")
                if start and _parse_ms(start, default=float("inf")) > now_ms:
                    continue
                if end and _parse_ms(end, default=0.0) < now_ms:
                    continue
                aud = str(m.get("audience") or "all").lower()
                if aud == "admins" and not is_admin:
                    continue
                if aud == "users":
                    targets = m.get("targetUserIds") or []
                    if (not isinstance(targets, list) or uid not in targets) and not is_admin:
                        continue
                items.append({k: v for k, v in m.items() if k != "targetUserIds"})
            self._send(200, {"items": items})
            return

        # ---- notification prefs ----------------------------------------------
        if rel == "/Notifications/Prefs":
            prefs_path = os.path.join(DATA_DIR, "notifications", _user_key(uid) + ".json")
            if method == "POST":
                prefs, err = self._read_body_strict()
                if prefs is None:
                    return self._send(400, {"error": err})
                _write_json(prefs_path, prefs)
                self._send(200, {"success": True})
                return
            if method == "GET":
                self._send(200, _read_json(prefs_path, {}))
                return

        # ---- push registration: accepted no-op (no delivery path here) ------
        if rel == "/Notifications/Register" and method in ("POST", "DELETE"):
            _ = self._read_body()  # drain so keep-alive stays in sync
            self._send(200, {"success": True})
            return

        # ---- mdblist -----------------------------------------------------------
        if rel == "/MdbList/Ratings" and method == "GET":
            mtype = (query.get("type") or ["movie"])[0].strip().lower()
            tmdb_id = (query.get("tmdbId") or [""])[0].strip()
            profile = (query.get("profile") or ["mobile"])[0].lower()
            if not _ASCII_DIGITS_RE.match(tmdb_id):
                self._send(400, {"error": "tmdbId required"})
                return
            resolved = resolve_profile(uid, profile if profile in SCOPES else "mobile")
            key = str(resolved.get("mdblistApiKey") or "").strip() or str(CFG.get("mdblist_key") or "")
            if not key:
                self._send(200, {"success": False, "error": "MDBList not configured"})
                return
            ratings, err = mdblist_ratings(mtype, tmdb_id, key)
            want = resolved.get("mdblistRatingSources")
            if isinstance(want, list) and want:
                wanted = {str(s).lower() for s in want}
                ratings = [r for r in ratings
                           if isinstance(r, dict) and str(r.get("source", "")).lower() in wanted]
            if err:
                self._send(200, {"success": False, "error": err})
                return
            self._send(200, {"success": True, "ratings": ratings})
            return

        self._send(404, {"error": "not found"})

    # -- app-lock PINs (Moonfin 3.0 ServerPinService) -------------------------
    def _pin_routes(self, method, rel, caller):
        uid = caller["id"]
        other = re.fullmatch(r"/Users/([^/]+)/Pin", rel)
        if other:
            if method != "DELETE":
                return self._send(405, {"error": "DELETE only"})
            target_uid = urllib.parse.unquote(other.group(1))
            # Self-service: a member who just signed in may clear their own
            # forgotten app PIN; admins may clear anyone's.
            if not caller["admin"] and uid != target_uid:
                return self._send(403, {"error": "admin required"})
            _app_pin_delete(target_uid)
            _pin_clear_fails(target_uid)
            return self._send(200, {"success": True})

        if rel == "/Pin" and method == "GET":
            return self._send(200, {"enabled": _app_pin_get(uid) is not None})

        if rel == "/Pin/Verify" and method == "POST":
            current = _app_pin_get(uid)
            if current is None:
                return self._send(404, {"error": "No PIN is set"})
            remaining = _pin_lock_remaining(uid)
            if remaining:
                return self._send(429, {"retryAfterSeconds": remaining})
            body, err = self._read_body_strict()
            if body is None:
                return self._send(400, {"error": err})
            entered = str(body.get("pin") or "")
            if hmac.compare_digest(entered, current):
                _pin_clear_fails(uid)
                return self._send(200, {"valid": True})
            _pin_fail(uid)
            remaining = _pin_lock_remaining(uid)
            if remaining:
                return self._send(429, {"retryAfterSeconds": remaining})
            return self._send(200, {"valid": False})

        if rel == "/Pin" and method in ("PUT", "DELETE"):
            body = self._read_body()
            supplied = str(body.get("currentPin") or "")
            current = _app_pin_get(uid)
            remaining = _pin_lock_remaining(uid)
            if remaining:
                return self._send(429, {"retryAfterSeconds": remaining})
            if current is not None and not hmac.compare_digest(supplied, current):
                _pin_fail(uid)
                remaining = _pin_lock_remaining(uid)
                if remaining:
                    return self._send(429, {"retryAfterSeconds": remaining})
                return self._send(403, {"error": "The current PIN is wrong"})
            if method == "PUT":
                new = str(body.get("pin") or "")
                if not re.fullmatch(r"[0-9]{4,12}", new):
                    return self._send(400, {"error": "pin must be 4-12 digits"})
                _app_pin_set(uid, new)
            else:
                _app_pin_delete(uid)
            _pin_clear_fails(uid)
            return self._send(200, {"success": True})

        return self._send(404, {"error": "not found"})

    # -- provisioning ----------------------------------------------------------
    def _provision(self, method):
        if method != "POST":
            self._send(405, {"error": "POST only"})
            return
        want = str(CFG.get("admin_token") or "")
        got = self.headers.get("X-Admin-Token", "")
        if not want or not secrets.compare_digest(got, want):
            self._send(403, {"error": "admin token required"})
            return
        body, err = self._read_body_strict()
        if body is None:
            self._send(413 if err == "body too large" else 400, {"error": err})
            return
        username = str(body.get("username") or "").strip().lower()
        name = str(body.get("name") or username).strip()
        remove = bool(body.get("remove"))
        pid = re.sub(r"[^a-z0-9_-]", "-", username).strip("-")[:32]
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", pid or ""):
            self._send(400, {"error": "invalid username"})
            return
        pin = str(body.get("pin") or "").strip()
        if pin and not re.fullmatch(r"[0-9]{6}", pin):
            self._send(400, {"error": "pin must be exactly 6 digits"})
            return
        tier = str(body.get("tier") or "").strip().lower()
        allowed = [str(t).strip().lower() for t in CFG.get("provision_tiers", ["sweetpea"])]
        if not remove and tier and tier not in allowed:
            self._send(200, {"success": True, "skipped": "tier", "tier": tier})
            return
        ok, result = aios_persona_op(pid, name, remove, pin or None, bool(body.get("rename")))
        if not ok and not remove:
            # An AIOStreams update recreates the container, so the config API is
            # unreachable for a few seconds. The persona and its PIN outlive the
            # update in pins.json, so keep the address + PIN on the card instead
            # of showing members an error page.
            rec = pins_record(pid)
            if rec and rec.get("pin"):
                print("provision: config api unavailable (%s); serving stored pin for %s"
                      % (result, pid), flush=True)
                self._send(200, {"success": True, "persona": pid, "pin": rec["pin"],
                                 "name": rec.get("name") or name, "stale": True})
                return
        if ok and isinstance(result, dict):
            _persona_invalidate()
            if remove:
                pins_update(pid, None, None)
            elif result.get("pin"):
                # Persist the CANONICAL name (truncated/unique-fallback applied
                # by the persona op), not the raw request: the media warmer
                # matches pins.json names against /Users names exactly.
                pins_update(pid, result.get("name") or name, result["pin"])
        self._send(200 if ok else 502, result if isinstance(result, dict) else {"error": result})

    # -- SSE -----------------------------------------------------------------
    def _sse(self):
        q: queue.Queue = queue.Queue(maxsize=64)
        with _subs_lock:
            if len(_subscribers) >= _MAX_SSE:
                return self._send(503, {"error": "too many stream subscribers"})
            _subscribers.append(q)
        try:
            self._sent = True
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b'data: {"type":"connected"}\n\n')
            self.wfile.flush()
            # Bounded hold (~22s), then a clean close; clients reconnect on
            # finish (same cadence the Moonbase plugin produces on Jellyfin).
            # Client stream transports that cap a connection below their 30s
            # receive timeout get a clean end-of-stream instead of timeout
            # errors when the server closes first.
            deadline = time.monotonic() + 22.0
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                try:
                    frame = q.get(timeout=max(0.1, min(5.0, rem)))
                    self.wfile.write(frame.encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    pass
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with _subs_lock:
                if q in _subscribers:
                    _subscribers.remove(q)


def _parse_ms(value, default: float = 0.0) -> float:
    """Accept epoch-ms numbers or ISO-8601 strings."""
    if isinstance(value, (int, float)):
        return float(value)
    try:
        s = str(value).strip().replace("Z", "+00:00")
        import datetime
        return datetime.datetime.fromisoformat(s).timestamp() * 1000
    except Exception:
        return default


class _BoundedThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    _sem = threading.BoundedSemaphore(256)
    # default backlog is 5: the accept loop blocks on _sem while workers are
    # busy, so bursts got SYNs dropped (connect timeouts). Queue them.
    request_queue_size = 256

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._sem.release()

    def process_request(self, request, client_address):
        self._sem.acquire()
        try:
            super().process_request(request, client_address)
        except Exception:
            self._sem.release()
            raise


def main():
    addr = ("127.0.0.1", int(CFG["port"]))
    srv = _BoundedThreadingHTTPServer(addr, Handler)
    print(f"moonbase-lite listening on {addr[0]}:{addr[1]} (data={DATA_DIR})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
