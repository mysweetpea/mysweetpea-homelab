#!/usr/bin/env python3
"""AIOStreams media-server pre-warmer (v3: dynamic users, per-user tokens).

Keeps the /jellyfin endpoints Moonfin + the apps actually hit hot, replaying
their EXACT query shapes (ground truth from real client traffic):
  - resolved-layout rows: synthetic playlists + taste genre rows (per user),
    plus the UID-LESS variant older builds send (owner only; token-scoped)
  - media-bar recentlyReleased windows + SortName count probes over the 7
    curated bar catalogs (moonbase-lite seed-defaults.py mediaBarLibraryIds)
  - Resume / NextUp / Upcoming + common home rows (BoxSet, DatePlayed, history)
  - genre grid page-1 shapes + genre-chip SortBy=Random previews (top genres)
  - batched per-item metadata (/Items?Ids=) for detail pages
  - NextUp/Resume detail pages (the cold ~2s open) and EVERY BoxSet's children
    in BOTH client shapes (Recursive=true&Fields=UserData + Fields=BasicSyncInfo)

v3: users are auto-discovered from the media server's /Users list, and each
user is warmed with THEIR OWN token. The server scopes UserData by token, not
by the uid in the path - warming a persona's paths with the owner's token
would bake the owner's progress into the persona's cache entries, so personas
log in with the PIN stored at provisioning (moonbase-lite data/pins.json).

nginx keys are lane- and token-normalized (conf.d/aios-api-cache.conf), so
one warm pass covers every device/platform of a user.

Root cron: 13 * * * * flock -n /tmp/aiostreams-warmer.lock python3 /root/aiostreams-warmer.py >> /var/log/aiostreams-warmer.log 2>&1
"""
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

BASE = 'https://aiostreams.mysweetpea.cc/jellyfin'
MOONFIN_BASE = 'https://moonfin.mysweetpea.cc'  # the TVs'/Roku's host (mount rewrite in nginx)
MOUNT = ''  # per-run '/<uuid>/<encpw>' (set first in main) so edge-cache keys
            # match the apps: nginx canonicalizes mount+bare lanes to the uuid.
CREDS = '/root/.aiostreams-warmer-creds.json'
STATE = '/root/.aiostreams-warmer-state.json'
LOGFILE = '/var/log/aiostreams-warmer.log'
PINS = '/opt/moonbase-lite/data/pins.json'  # {slug: {name, pin}} written at provisioning

BUDGET_S = 600          # hard cap for the whole run
_DEADLINE = [None]      # t_start + BUDGET_S, set in main(); caps every call
_MAX_RESP_BYTES = 16 * 1024 * 1024
VIEW_LIMIT = 120         # never more than this many views
GENRE_PREWARM = 30        # genre grid page-1 prewarm: full clean-list coverage
META_BATCH = 40         # ids per /Items?Ids= call
MAX_META_BATCHES = 30   # hard cap on meta batches per run
MAX_USERS = 6           # users warmed per run (owner first)
CHILD_CAP = 200         # BoxSets hydrated per user (83 live at 2026-10-15)

# exact field/image strings Moonfin sends (from its source + access log)
F_LONG = ('DateCreated,Type,UserData,Overview,Genres,CommunityRating,CriticRating,'
          'OfficialRating,RunTimeTicks,ProductionYear,SeriesName,ParentIndexNumber,'
          'IndexNumber,Status,ImageTags,BackdropImageTags,ParentBackdropItemId,'
          'ParentBackdropImageTags,ParentThumbItemId,ParentThumbImageTag,SeriesId,'
          'SeriesPrimaryImageTag,ParentLogoItemId,ParentLogoImageTag,PrimaryImageTag,'
          'PrimaryImageAspectRatio')
F_BAR = ('Type,Genres,OfficialRating,CommunityRating,CriticRating,RunTimeTicks,'
         'ProductionYear,ImageTags,BackdropImageTags,Overview,ProviderIds')
IMG_LONG = 'Primary,Backdrop,Thumb,Banner'
IMG_BAR = 'Backdrop,Logo'

F_GRID = ('PrimaryImageAspectRatio,SortName,Type,IsFolder,UserData,CommunityRating,OfficialRating,'
          'RunTimeTicks,ProductionYear,ImageTags,BackdropImageTags,ParentBackdropItemId,'
          'ParentBackdropImageTags,ParentThumbItemId,ParentThumbImageTag,SeriesId,SeriesPrimaryImageTag,'
          'Album,AlbumId,AlbumArtist,Artists,Genres,Studios')

BAR_CATALOGS = [
    'a2b3d475a9842e952002bbf66ada706f',  # Trending Movies
    'a26d1a33e2d56da6265981f9d902a374',  # Trending Shows
    'a2170aa89ada673e50b5011031296a24',  # Popular Movies
    'a20e1577e1543cd8707bba16912f48a4',  # Popular Shows
    'a2fca148f4525d35f81852b6596eae85',  # Netflix Movies
    'a281c33fb3bb152e71a5d1442b634258',  # Netflix Top 10 Movies (Global)
    'a2606deb6bee40c4b9566cf4edf03a96',  # Netflix Top 10 Shows (Global)
]

q = lambda s: urllib.parse.quote(s, safe='')


def log(msg):
    # stdout only: root cron redirects >> LOGFILE (writing both doubled every line)
    print(time.strftime('%Y-%m-%d %H:%M:%S ') + msg, flush=True)


def _budget_left():
    return None if _DEADLINE[0] is None else _DEADLINE[0] - time.monotonic()


def _pin_hash(pin):
    return hashlib.sha256(str(pin or '').encode('utf-8')).hexdigest()[:16]


def _is_auth_error(exc):
    return isinstance(exc, urllib.error.HTTPError) and exc.code in (401, 403)


def _read_json(path, default=None):
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            return json.load(fh)
    except Exception:
        return default


def _write_secret_json(path, doc):
    tmp = '%s.%d.%s.tmp' % (path, os.getpid(), os.urandom(4).hex())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            json.dump(doc, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def call(path, token=None, timeout=90, method='GET', body=None, base=None):
    rem = _budget_left()
    if rem is not None:
        if rem < 1.0:
            raise TimeoutError('run budget exhausted')
        timeout = min(timeout, rem)
    hdr = {'X-Aios-Warm': '1', 'Authorization': 'MediaBrowser Token="%s"' % token} if token else {'X-Aios-Warm': '1', 'Authorization': 'MediaBrowser'}
    data = json.dumps(body).encode() if body is not None else None
    if data:
        hdr['Content-Type'] = 'application/json'
    req = urllib.request.Request((base or (BASE + MOUNT)) + path, data=data, headers=hdr, method=method)
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw_b = resp.read(_MAX_RESP_BYTES + 1)
    if len(raw_b) > _MAX_RESP_BYTES:
        raise ValueError('response too large')
    raw = raw_b.decode('utf-8', 'replace')
    return (json.loads(raw) if raw.strip() else {}), time.monotonic() - t0


def _login_call(body):
    for attempt in range(3):
        try:
            return call('/Users/AuthenticateByName', method='POST', body=body, timeout=30)
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt == 2:
                raise
            try:
                wait = int(exc.headers.get('Retry-After') or (4 * (attempt + 1)))
            except ValueError:
                wait = 4 * (attempt + 1)
            rem = _budget_left()
            if rem is not None and rem < 2.0:
                raise
            time.sleep(min(max(1, wait), 30, (rem - 1.0) if rem is not None else 30))


def items_of(d):
    """Jellyfin quirk: /Items returns {Items:[...]} but /Items/Latest and
    /UserViews-style endpoints may return a bare JSON array."""
    return d if isinstance(d, list) else (d or {}).get('Items', [])


def auth():
    creds = _read_json(CREDS) or {}
    d, _ = _login_call({'Username': creds['uuid'], 'Pw': creds['password']})
    return d['AccessToken'], d['User']['Id']


def _get_uid(token):
    d, _ = call('/Users/Me', token)
    return d.get('Id') if isinstance(d, dict) else None


def discover_users(token, owner_uid):
    """Owner + every persona the media server knows (personas appear in
    /Users as soon as they are provisioned - no config to touch)."""
    users = [{'id': owner_uid, 'name': 'owner'}]
    try:
        d, _ = call('/Users', token, timeout=30)
        for u in items_of(d):
            u2 = u.get('Id') if isinstance(u, dict) else None
            if u2 and u2 != owner_uid and not any(x['id'] == u2 for x in users):
                users.append({'id': u2, 'name': u.get('Name') or u2})
    except Exception as exc:
        log('  WARN: /Users discovery failed (%s)' % type(exc).__name__)
    return users


def _match_persona_slug(pins, name):
    """Match a /Users display name against pins.json by display name or slug key."""
    low = str(name or '').strip().lower()
    if not low or not isinstance(pins, dict):
        return None
    for s, e in pins.items():
        if not isinstance(e, dict):
            continue
        if str(e.get('name') or '').strip().lower() == low or str(s).strip().lower() == low:
            return s
    return None


def _rotate_and_cap_targets(targets, hour, max_users=MAX_USERS):
    """Keep owner first, rotate personas hourly so every member gets turns even
    when household size exceeds max_users, then apply the per-run cap."""
    if len(targets) > 2:
        rot = hour % (len(targets) - 1)
        targets = [targets[0]] + targets[1 + rot:] + targets[1:1 + rot]
    return targets[:max_users]


def _dedupe_similar_seeds(detail_items, limit=10):
    """Deduplicate Similar+ warm targets by SeriesId (else item Id) so multiple
    episodes of the same show do not consume multiple Similar+ warm slots."""
    out = []
    seen_series = set()
    for it in detail_items:
        if not isinstance(it, dict):
            continue
        iid = it.get('Id')
        if not iid:
            continue
        key = it.get('SeriesId') or iid
        if key in seen_series:
            continue
        seen_series.add(key)
        out.append(iid)
        if len(out) >= limit:
            break
    return out


def login_persona(slug, pin):
    d, _ = _login_call({'Username': slug, 'Pw': pin})
    return d['AccessToken']


def main():
    t_start = time.monotonic()
    _DEADLINE[0] = t_start + BUDGET_S
    ok = bad = meta_ok = meta_bad = 0
    global MOUNT
    try:
        creds = _read_json(CREDS) or {}
        cuuid = creds.get('uuid') or creds.get('config_uuid') or \
                (_read_json('/opt/moonbase-lite/config.json') or {}).get('config_uuid')
        with open('/opt/aiostreams/.warm-encpw', 'r', encoding='utf-8') as fh:
            encpw = fh.read().strip()
        if cuuid and encpw:
            MOUNT = '/%s/%s' % (cuuid, encpw)
    except Exception as exc:
        log('  WARN: mount path unavailable (%s) - warming bare paths' % type(exc).__name__)
    log('  mount: %s' % ('(mount)' if MOUNT else '(bare)'))

    state = _read_json(STATE, {})
    if not isinstance(state, dict):
        state = {}
    token = state.get('token')
    ptoks = state.get('persona_tokens') if isinstance(state.get('persona_tokens'), dict) else {}
    if not token:
        token, _ = auth()
    try:
        views, _ = call('/UserViews', token)
    except Exception as exc:
        if _is_auth_error(exc):
            token, _ = auth()  # token rejected
            views, _ = call('/UserViews', token)
        else:
            raise

    rows_doc = _read_json('/opt/moonbase-lite/data/rows.json', {})
    slots = (rows_doc.get('rows') if isinstance(rows_doc, dict) else None) or []
    uid = _get_uid(token)
    if not uid:
        log('ERROR: /Users/Me returned no owner id')
        sys.exit(1)
    users = discover_users(token, uid)
    pins = _read_json(PINS, {})
    if not isinstance(pins, dict):
        pins = {}

    targets = [(uid, token, 'owner')]
    new_ptoks = {}
    for u in users[1:]:
        if (_budget_left() or 0) < 2.0:
            break
        slug = _match_persona_slug(pins, u.get('name'))
        if not slug or not pins[slug].get('pin'):
            log('  skip %s (%s): no stored pin' % ((u.get('id') or '?')[:8], u.get('name')))
            continue
        ph = _pin_hash(pins[slug]['pin'])
        cached = ptoks.get(slug)
        ptok = cached.get('token') if isinstance(cached, dict) and cached.get('pin_hash') == ph else None
        if ptok:
            try:
                call('/Users/Me', ptok, timeout=15)
            except Exception as exc:
                if _is_auth_error(exc):
                    ptok = None
        try:
            if not ptok:
                time.sleep(0.3)
                ptok = login_persona(slug, pins[slug]['pin'])
            new_ptoks[slug] = {'token': ptok, 'pin_hash': ph}
            targets.append((u['id'], ptok, u.get('name')))
        except Exception as exc:
            log('  skip %s (%s): login failed (%s)' % ((u.get('id') or '?')[:8], u.get('name'), type(exc).__name__))
    targets = _rotate_and_cap_targets(targets, datetime.now(timezone.utc).hour, MAX_USERS)

    # Snapshot active sessions once with owner token so any household member's
    # active playback protects that item from detail re-resolution.
    playing = set()
    try:
        sd, _ = call('/Sessions?ActiveWithinSeconds=1800', token, timeout=20)
        for _s in (sd if isinstance(sd, list) else items_of(sd)):
            _np = (_s or {}).get('NowPlayingItem') or {}
            if isinstance(_np, dict) and _np.get('Id'):
                playing.add(_np['Id'])
    except Exception as exc:
        log('  FAIL sessions: %s' % type(exc).__name__)
    log('warm start: %d slots, %d user(s) to warm of %d found, budget %ds'
        % (len(slots), len(targets), len(users), BUDGET_S))

    meta_ids = []

    def warm(utok, path, label, base=None):
        nonlocal ok, bad
        try:
            d, _ = call(path, utok, base=base)
            ok += 1
            for i in items_of(d):
                if i.get('Id'):
                    meta_ids.append(i.get('Id'))
        except Exception as exc:
            bad += 1
            log('  FAIL %s: %s (%s)' % (label, path.split('?')[0], type(exc).__name__))

    for uix, (uid, utok, uname) in enumerate(targets):
        rem_total = _budget_left()
        if rem_total is None or rem_total < 2.0:
            log('budget hit before user %s' % uid[:8])
            break
        u_deadline = time.monotonic() + (rem_total / (len(targets) - uix))

        def _u_over(dl=u_deadline):
            rem = _budget_left()
            return time.monotonic() >= dl or (rem is not None and rem < 1.5)
        owner = (uix == 0)
        log('  user %s%s' % (uid[:8], ' (owner)' if owner else ' (%s)' % uname))
        t_user = time.monotonic()

        # content rows: read the LIVE resolved layout (playlist engine + genre rows)
        # so the warmer follows exactly what clients render, per user.
        layout = []
        try:
            prof, _ = call('/Moonfin/Settings/Resolved/desktop', utok, timeout=60)
            hs = prof.get('homeSections') if isinstance(prof, dict) else None
            layout = [h for h in (hs if isinstance(hs, list) else [])
                      if isinstance(h, dict) and h.get('enabled')]
        except Exception as exc:
            log('  FAIL resolved layout: %s' % type(exc).__name__)
        if not layout:
            layout = [{'pluginSource': 'playlists', 'pluginAdditionalData': r.get('id'),
                       'pluginDisplayText': r.get('name')} for r in slots]
        for h in layout:
            if _u_over():
                break
            src = h.get('pluginSource')
            data = (h.get('pluginAdditionalData') or '').strip()
            if src == 'playlists' and data:
                warm(utok, '/Playlists/%s/Items?Limit=500' % q(data),
                     'row %s' % (h.get('pluginDisplayText') or data))
            elif src == 'genres' and data:
                warm(utok, '/Users/%s/Items?IncludeItemTypes=%s&ExcludeItemTypes=Episode'
                     '&SortBy=CommunityRating%%2CSortName&SortOrder=Descending&StartIndex=0&Limit=15'
                     '&Recursive=true&Fields=%s&GenreIds=%s&EnableImageTypes=%s&ImageTypeLimit=1'
                     % (q(uid), q('Movie,Series'), q(F_LONG), q(data), q('Primary,Backdrop,Thumb,Banner')),
                     'genre row %s' % (h.get('pluginDisplayText') or data))

        # genre-grid prewarm: page 1 of the top genres from the client's Genres row
        # (tapping a genre tile = exactly this paged query; 3h edge cache, refilled hourly)
        try:
            gr, _ = call('/Genres?UserId=%s&SortBy=CommunityRating%%2CSortName&SortOrder=Descending'
                         '&Limit=40&Recursive=true&Fields=ItemCounts%%2CPrimaryImageAspectRatio'
                         '&IncludeItemTypes=%s' % (q(uid), q('Movie,Series')), utok, timeout=60)
            gids = [i.get('Id') for i in items_of(gr) if i.get('Id')][:GENRE_PREWARM]
        except Exception as exc:
            gids = []
            log('  FAIL genre list: %s' % type(exc).__name__)
        for gid in gids:
            if _u_over():
                break
            warm(utok, '/Users/%s/Items?IncludeItemTypes=%s&ExcludeItemTypes=%s'
                 '&SortBy=SortName&SortOrder=Ascending&StartIndex=0&Limit=75&Recursive=true'
                 '&Fields=%s&GenreIds=%s&CollapseBoxSetItems=true&EnableImageTypes=%s&ImageTypeLimit=1'
                 % (q(uid), q('Movie,Series,BoxSet'), q('Playlist,Episode,Season,Folder'),
                    q(F_GRID), q(gid), q('Primary,Backdrop,Thumb,Banner')),
                 'genre grid %s' % gid[:8])
        # genre-chip thumbnails: the Genres row renders one SortBy=Random preview
        # per genre tile (exact client args; previously only warmed on visit)
        for gid in gids:
            if _u_over():
                break
            warm(utok, '/Users/%s/Items?IncludeItemTypes=%s&ExcludeItemTypes=Episode'
                 '&SortBy=Random&SortOrder=Ascending&Limit=10&Recursive=true'
                 '&Fields=%s&GenreIds=%s&EnableImageTypes=%s&ImageTypeLimit=1'
                 % (q(uid), q('Movie,Series'), q(F_LONG), q(gid), q('Primary,Backdrop,Thumb,Banner')),
                 'genre chip %s' % gid[:8])

        # media-bar pool: recentlyReleased windows + SortName count probes
        maxpremiere = q(datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'))
        for vid in BAR_CATALOGS:
            if _u_over():
                break
            for itypes in ('Movie', 'Series'):
                if _u_over():
                    break
                warm(utok, '/Users/%s/Items?ParentId=%s&Recursive=true&IncludeItemTypes=%s&Limit=40&Fields=%s'
                     '&EnableImageTypes=%s&SortBy=PremiereDate&SortOrder=Descending&MaxPremiereDate=%s'
                     % (q(uid), q(vid), q(itypes), q(F_BAR), q(IMG_BAR), maxpremiere), 'bar %s %s' % (vid[:12], itypes))
            if _u_over():
                break
            warm(utok, '/Users/%s/Items?ParentId=%s&Recursive=true&IncludeItemTypes=%s&SortBy=SortName'
                 '&SortOrder=Ascending&Limit=1&EnableTotalRecordCount=true'
                 % (q(uid), q(vid), q('Movie,Series')), 'bar-count %s' % vid[:12])

        # Roku media-bar "recently released" pool: the Roku app queries /Items/
        # with the uid in the query, lowercase arg names and today's date window,
        # on the moonfin host - a cache key of its own (different host + uri), and
        # each library takes 3-5 s cold on the Roku's first home load. Replay the
        # Roku's exact shape so its launch finds them warm.
        roku_fields = q('Overview,People,Genres,CommunityRating,CriticRating,OfficialRating,'
                        'ProductionYear,RunTimeTicks,ChildCount,ProviderIds,RemoteTrailers')
        for vid in BAR_CATALOGS:
            if _u_over():
                break
            warm(utok,
                 '/Items/?excludeitemtypes=BoxSet%%2CCollectionFolder&fields=%s&filters=IsUnplayed'
                 '&hasbackdrop=true&includeitemtypes=Movie%%2CSeries&limit=40&maxpremieredate=%s'
                 '&parentid=%s&persontypes=Actor%%2CGuestStar&recursive=true&sortby=PremiereDate'
                 '&sortorder=Descending&userid=%s'
                 % (roku_fields, maxpremiere, q(vid), q(uid)),
                 'roku-bar %s' % vid[:12], base=MOONFIN_BASE)

        # Resume / NextUp / Upcoming + common home rows (exact client shapes)
        cutoff = q((datetime.now(timezone.utc) - timedelta(days=90)).isoformat().replace('+00:00', 'Z'))
        extras = (
            '/UserItems/Resume?MediaTypes=Video&Limit=15&Fields=%s&EnableImageTypes=%s&ImageTypeLimit=1' % (q(F_LONG), q(IMG_LONG)),
            '/Shows/NextUp?UserId=%s&Limit=15&Fields=%s&EnableResumable=false&NextUpDateCutoff=%s&EnableImageTypes=%s&ImageTypeLimit=1' % (q(uid), q(F_LONG), cutoff, q(IMG_LONG)),
            '/Shows/Upcoming?userId=%s&Limit=24' % q(uid),
            '/Users/%s/Items?IncludeItemTypes=BoxSet&Limit=50&Recursive=true&Fields=%s' % (q(uid), q(F_LONG)),
            '/Users/%s/Items?IncludeItemTypes=%s&SortBy=DatePlayed&SortOrder=Descending&Limit=30&Recursive=true&Fields=%s' % (q(uid), q('Movie,Episode'), q(F_LONG)),
            '/Users/%s/Items?IncludeItemTypes=Episode&SortBy=DatePlayed&SortOrder=Descending&Limit=100&Recursive=true&Fields=%s&Filters=IsPlayed' % (q(uid), q('SeriesId,UserData')),
            '/Items/Latest?Limit=40',
            '/Users/%s/Items?IncludeItemTypes=Movie&SortBy=ProductionYear%%2CSortName&SortOrder=Descending&Limit=30&Recursive=true' % q(uid),
            '/Users/%s/Items?IncludeItemTypes=Series&SortBy=ProductionYear%%2CSortName&SortOrder=Descending&Limit=30&Recursive=true' % q(uid),
        )
        for path in extras:
            if _u_over():
                break
            warm(utok, path, 'extra')

        # detail-page prewarm: the items the user most likely opens next
        # (NextUp + Resume) in the EXACT Moonfin detail shape = the cold ~2s call
        detail_fields = ('Chapters,MediaSources,MediaStreams,People,Overview,Genres,UserData,'
                         'RecursiveItemCount,ChildCount,ParentLogoItemId,ParentLogoImageTag,DateCreated')
        detail_items = []
        for dp in ('/Shows/NextUp?UserId=%s&Limit=10&Fields=UserData' % q(uid),
                   '/UserItems/Resume?MediaTypes=Video&Limit=10'):
            if _u_over():
                break
            try:
                dd, _ = call(dp, utok, timeout=60)
                detail_items += [i for i in items_of(dd) if isinstance(i, dict) and i.get('Id')]
            except Exception as exc:
                log('  FAIL detail-seed %s: %s' % (dp.split('?')[0], type(exc).__name__))
        seen_d = set()
        uniq_detail_items = []
        for it in detail_items:
            iid = it['Id']
            if iid not in seen_d:
                seen_d.add(iid)
                uniq_detail_items.append(it)
        detail_ids = [it['Id'] for it in uniq_detail_items[:20]]
        # Never re-resolve an item someone is playing right now: a detail GET
        # past the memo TTL replaces the memo and its mediaSourceIds, and the
        # player re-opens its stream URL on every seek -> 404 mid-playback.
        if playing:
            detail_ids = [i for i in detail_ids if i not in playing]
        det_ok = det_bad = 0
        for iid in detail_ids:
            if _u_over():
                break
            try:
                call('/Users/%s/Items/%s?Fields=%s' % (q(uid), q(iid), q(detail_fields)), utok, timeout=60)
                det_ok += 1
            except Exception:
                det_bad += 1
        log('  detail prewarm: ok=%d fail=%d' % (det_ok, det_bad))

        # Similar+ prewarm: the Similar tab is a 1.5-4.3s TMDB compute that the
        # shim caches per item for 24h. Prime the titles this user opens next
        # (deduplicated by SeriesId so multiple episodes of one show don't waste slots).
        sim_ok = sim_bad = 0
        sim_seeds = _dedupe_similar_seeds(
            [it for it in uniq_detail_items if it['Id'] not in playing], limit=10
        )
        for iid in sim_seeds:
            if _u_over():
                break
            try:
                call('/Items/%s/Similar?Limit=20&bypass=moonfin' % q(iid), utok, timeout=90)
                sim_ok += 1
            except Exception:
                sim_bad += 1
        log('  similar prewarm: ok=%d fail=%d' % (sim_ok, sim_bad))

        # collections-row children: EVERY BoxSet in BOTH client shapes
        # (collections row hydration + the light BasicSyncInfo re-sync pass)
        try:
            if _u_over():
                raise TimeoutError('user slice exhausted')
            bx, _ = call('/Users/%s/Items?IncludeItemTypes=BoxSet&Limit=500&Recursive=true&Fields=%s'
                         % (q(uid), q(F_LONG)), utok, timeout=120)
            box_ids = [i.get('Id') for i in items_of(bx) if i.get('Id')][:CHILD_CAP]
        except Exception:
            box_ids = []
        ch_ok = ch_bad = 0
        for bid in box_ids:
            if _u_over():
                break
            for cargs in ('Recursive=true&Fields=UserData', 'Fields=BasicSyncInfo'):
                if _u_over():
                    break
                try:
                    call('/Users/%s/Items?ParentId=%s&%s' % (q(uid), q(bid), cargs), utok, timeout=60)
                    ch_ok += 1
                except Exception:
                    ch_bad += 1
        log('  children prewarm: ok=%d fail=%d (%d BoxSets x2 shapes)' % (ch_ok, ch_bad, len(box_ids)))
        log('  user %s done in %ds' % (uid[:8], time.monotonic() - t_user))

    # dedupe, then warm item metadata in batches (owner token; /Items?Ids= is
    # uncached - this only primes the app's internal meta cache for the owner)
    seen = set()
    uniq = [i for i in meta_ids if not (i in seen or seen.add(i))]
    batches = 0
    for x in range(0, len(uniq), META_BATCH):
        if batches >= MAX_META_BATCHES or (_budget_left() or 0) < 1.5:
            break
        batch = uniq[x:x + META_BATCH]
        try:
            call('/Items?Ids=' + ','.join(q(b) for b in batch), token, timeout=120)
            meta_ok += 1
        except Exception:
            meta_bad += 1
        batches += 1

    dur = time.monotonic() - t_start
    log('warm done in %.0fs: users=%d rows ok=%d fail=%d | meta batches ok=%d fail=%d | unique ids=%d'
        % (dur, len(targets), ok, bad, meta_ok, meta_bad, len(uniq)))
    _write_secret_json(STATE, {
        'token': token,
        'persona_tokens': new_ptoks,
        'last': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
        'slots': len(slots), 'users': len(targets), 'ids': len(uniq), 'dur': round(dur, 1),
    })

    if ok == 0:
        log('WARN: zero rows warmed this run')
        sys.exit(1)


def _selftest():
    pins = {'komal': {'name': 'Komal', 'pin': '123456'}, 'alex_j': {'name': 'Alex', 'pin': '654321'}}
    assert _match_persona_slug(pins, 'komal') == 'komal'
    assert _match_persona_slug(pins, 'KOMAL') == 'komal'
    assert _match_persona_slug(pins, 'alex_j') == 'alex_j'
    assert _match_persona_slug(pins, 'missing') is None

    # Rotation happens BEFORE MAX_USERS cap so members past index MAX_USERS still get turns
    all_t = [('owner', 't0', 'owner')] + [('u%d' % i, 't%d' % i, 'U%d' % i) for i in range(1, 9)]
    seen_ids = set()
    for hr in range(8):
        picked = _rotate_and_cap_targets(all_t, hr, max_users=4)
        assert picked[0][0] == 'owner' and len(picked) == 4, picked
        seen_ids.update(x[0] for x in picked[1:])
    assert seen_ids == {'u%d' % i for i in range(1, 9)}, seen_ids

    # Similar+ seed deduplication collapses multiple episodes of the same series
    seeds = _dedupe_similar_seeds([
        {'Id': 'ep1', 'SeriesId': 's1'},
        {'Id': 'ep2', 'SeriesId': 's1'},
        {'Id': 'm1'},
        {'Id': 'ep3', 'SeriesId': 's2'},
    ], limit=10)
    assert seeds == ['ep1', 'm1', 'ep3'], seeds
    print('selftest OK')


if __name__ == '__main__':
    if '--selftest' in sys.argv:
        _selftest()
    else:
        main()
