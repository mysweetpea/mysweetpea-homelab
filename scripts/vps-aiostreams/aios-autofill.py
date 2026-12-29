#!/usr/bin/env python3
"""AIOStreams gap filler.

For every item the media server logged as "no playable streams" in the last day,
check whether it really has no sources; if so, search the enabled newznab
indexers for an alternate release whose NAME parses (S/E + matching title), add
the best one to the usenet library under a canonical name, and wait for the
engine to verify it. The library matches on name, so this is what makes a
misnamed or missing release playable.

Usage: aios-autofill.py [--dry-run]
Exit: 0 ok. Writes /var/log/aios-autofill.log via cron redirection.
"""
import base64
import fcntl
import http.cookiejar
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from difflib import SequenceMatcher
from pathlib import Path

BASE = 'https://aiostreams.mysweetpea.cc'
STATE = Path('/root/.aios-autofill-state.json')
CREDS = Path('/root/.aios-autofill-creds.json')          # {"username","password"} (dashboard)
CONFIG_CREDS = Path('/root/.aiostreams-warmer-creds.json')  # {"uuid","password"} (config API)
TMDB_KEY = Path('/opt/moonbase-lite/tmdb.key')
MOUNT = Path('/opt/aiostreams/.warm-encpw')
COOKIES = Path('/root/.aios-autofill-cookies.txt')
RETRY_DAYS = 7
MAX_ITEMS = 8
MAX_TRIES = 3
NOISE = re.compile(r'\b(ISO|BDMV|REMUX-ISO)\b', re.I)
RES_RANK = {'2160p': 5, '1080p': 4, '720p': 3, '576p': 2, '480p': 1}
LOCK_FILE = '/run/aios-autofill.lock'


def atomic_write(path, content, mode=0o600):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix='.%s-' % path.name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, str(path))
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def log(msg):
    print(time.strftime('%Y-%m-%d %H:%M:%S'), msg, flush=True)


def state_load():
    try:
        return json.loads(STATE.read_text())
    except FileNotFoundError:
        return {}
    except Exception as e:
        log(f'state unreadable: {e}')
        return {}


def state_save(st):
    atomic_write(STATE, json.dumps(st), 0o600)


def save_jar(jar):
    fd, tmp = tempfile.mkstemp(dir=str(COOKIES.parent), prefix='.%s-' % COOKIES.name)
    os.close(fd)
    try:
        jar.save(tmp, ignore_discard=True, ignore_expires=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, str(COOKIES))
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def get_json(url, headers=None, timeout=60):
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=timeout) as r:
        return json.loads(r.read())


def opener():
    """Cookie jar persisted to disk so we log in rarely (dashboard rate-limits logins)."""
    jar = http.cookiejar.MozillaCookieJar(str(COOKIES))
    try:
        jar.load(ignore_discard=True, ignore_expires=True)
    except Exception:
        pass
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar)), jar


def logged_in(op):
    r = api(op, '/api/v1/dashboard/usenet/stats?window=24h', timeout=30)
    if isinstance(r, dict) and r.get('status') == 429:
        raise RuntimeError('dashboard stats 429 (skip login)')
    return isinstance(r, dict) and (r.get('success') is True or 'data' in r)


def api(op, path, data=None, method=None, timeout=150):
    h = {'Content-Type': 'application/json'} if data is not None else {}
    req = urllib.request.Request(f'{BASE}{path}',
                                 data=json.dumps(data).encode() if data is not None else None,
                                 headers=h, method=method)
    try:
        return json.loads(op.open(req, timeout=timeout).read())
    except urllib.error.HTTPError as e:
        return {'status': e.code, 'body': e.read()[:200].decode(errors='replace')}
    except Exception as e:  # HTML login page / network blip -> caller treats as "not logged in"
        return {'status': 0, 'body': str(e)[:120]}


def no_stream_ids(since='26h'):
    """videoIds the server logged as having no playable streams."""
    p = subprocess.run(['docker', 'logs', 'aiostreams', '--since', since],
                       capture_output=True, text=True)
    if p.returncode != 0:
        log(f'docker logs failed: {p.stderr.strip()[:120]}')
        return []
    ids = []
    for line in (p.stdout + p.stderr).splitlines():
        if '"no playable streams"' not in line:
            continue
        m = re.search(r'"videoId":"([^"]+)"', line)
        if m and m.group(1) not in ids:
            ids.append(m.group(1))
    return ids


def tmdb(path):
    key = TMDB_KEY.read_text().strip()
    sep = '&' if '?' in path else '?'
    url = f'https://api.themoviedb.org/3{path}{sep}api_key={key}'
    for attempt in range(3):
        try:
            return get_json(url)
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            raise
    return None


def by_imdb(imdb):
    return tmdb(f'/find/{imdb}?external_source=imdb_id')


def resolve(video_id):
    """tt… / tt…:s:e / tmdb:ID[:s:e] → {type,imdb,title,year,season,episode}"""
    parts = video_id.split(':')
    season = episode = None
    try:
        if parts[0].startswith('tt'):
            imdb = parts[0]
            if len(parts) == 3:
                season, episode = int(parts[1]), int(parts[2])
        elif parts[0] == 'tmdb':
            if len(parts) == 4:
                season, episode = int(parts[2]), int(parts[3])
                ext = tmdb(f'/tv/{parts[1]}/external_ids')
            elif len(parts) == 2:
                ext = tmdb(f'/movie/{parts[1]}/external_ids')
            else:
                return None
            imdb = (ext or {}).get('imdb_id')
            if not imdb:
                return None
        else:
            return None
    except (ValueError, TypeError):
        return None

    found = by_imdb(imdb)
    if season is not None:
        shows = found.get('tv_results') or []
        if not shows:
            return None
        s = shows[0]
        return {'type': 'series', 'imdb': imdb, 'title': s['name'],
                'year': (s.get('first_air_date') or '')[:4],
                'season': season, 'episode': episode,
                'epnames': season_names(s['id'], season)}
    movies = found.get('movie_results') or []
    if not movies:
        return None
    m = movies[0]
    return {'type': 'movie', 'imdb': imdb, 'title': m['title'],
            'year': (m.get('release_date') or '')[:4]}


def season_names(tmdb_id, season):
    """{episode_number: normalized title} for one season."""
    try:
        d = tmdb(f'/tv/{tmdb_id}/season/{season}')
    except Exception:
        return {}
    return {e['episode_number']: norm(e.get('name') or '') for e in d.get('episodes', [])
            if e.get('name')}


def wrong_episode(name, want):
    """True when the release names a DIFFERENT episode of the same season."""
    if not want.get('epnames'):
        return False
    n = f" {norm(name)} "
    title_norm = norm(want.get('title') or '')
    for num, epname in want['epnames'].items():
        if num == want['episode'] or len(epname) < 6 or epname in title_norm:
            continue
        if f" {epname} " in n:
            return True
    return False


def indexers():
    c = json.loads(CONFIG_CREDS.read_text())
    auth = base64.b64encode(f"{c['uuid']}:{c['password']}".encode()).decode()
    ud = get_json(f'{BASE}/api/v1/user?raw=true', {'Authorization': 'Basic ' + auth})['data']['userData']
    out = []
    for p in ud['presets']:
        if p.get('type') == 'newznab' and p.get('enabled'):
            o = p['options']['api']
            out.append({'name': p['options']['name'], 'api': o['url'], 'key': o['apiKey'].strip()})
    return out


def search(idx, params):
    sep = '&' if '?' in idx['api'] else '?'
    url = (idx['api'] + sep + urllib.parse.urlencode(params) + '&apikey=' +
           urllib.parse.quote(idx['key']) + '&o=json&limit=100')
    try:
        d = get_json(url, {'User-Agent': 'Mozilla/5.0'}, timeout=30)
    except Exception as e:
        log(f"  search {idx['name']} err: {str(e)[:100]}")
        return None
    items = (d.get('channel') or {}).get('item') or []
    return [items] if isinstance(items, dict) else items


def parse_name(name):
    n = name.replace('_', ' ')
    season = episode = None
    for pat, kind in ((r'\bS(\d{1,2})\s*E\s*(\d{1,3})\b', 'se'),
                      (r'\b(\d{1,2})x(\d{2,3})\b', 'se'),
                      (r'\bS(\d{1,2})\b', 's')):
        m = re.search(pat, n, re.I)
        if m:
            season = int(m.group(1))
            episode = int(m.group(2)) if kind == 'se' else None
            break
    r = re.search(r'\b(2160p|1080p|720p|576p|480p)\b', n, re.I)
    cut = re.split(r'\bS\d{1,2}(?:[E.]\d{1,3})?\b|\b\d{1,2}x\d{2,3}\b|(?<=.)\b(?:19|20)\d{2}\b(?=\s*[. _-]*(?:2160p|1080p|720p|576p|480p|WEB|BluRay|HDTV|REMUX|HEVC|x264|x265))',
                   n, maxsplit=1, flags=re.I)[0]
    title = re.sub(r'[\.\[\]\(\)\-_]+', ' ', cut).strip()
    return {'title': title, 'season': season, 'episode': episode,
            'res': r.group(1).lower() if r else None}


def norm(s):
    return re.sub(r'[^a-z0-9 ]', '', s.lower()).strip()


def pick(pairs, want):
    out, seen = [], set()
    for idx, it in pairs:
        name = it.get('title') or ''
        if NOISE.search(name):
            continue
        p = parse_name(name)
        if not p['title']:
            continue
        title_ok = SequenceMatcher(None, norm(p['title']), norm(want['title'])).ratio() >= 0.85
        if not title_ok:
            title_ok = norm(name).startswith(norm(want['title']) + ' ')
        if not title_ok:
            continue
        if want['type'] == 'series':
            if p['season'] != want['season'] or p['episode'] != want['episode']:
                continue
        if want['type'] == 'series' and wrong_episode(name, want):
            continue
        guid = None
        attrs = it.get('attr') or []
        if isinstance(attrs, dict):
            attrs = [attrs]
        for a in attrs:
            if not isinstance(a, dict):
                continue
            at = a.get('@attributes') or {}
            if at.get('name') == 'guid':
                guid = at.get('value') or a.get('value')
        if not guid:
            continue
        key = norm(name)
        if key in seen:
            continue
        seen.add(key)
        try:
            size = int(it.get('size') or 0)
        except (TypeError, ValueError):
            size = 0
        out.append({'name': name, 'guid': guid, 'api': idx['api'], 'key': idx['key'],
                    'res': p['res'], 'rank': RES_RANK.get(p['res'], 0),
                    'size': size})
    out.sort(key=lambda c: (c['rank'], c['size']), reverse=True)
    return out


def streams_for(want):
    c = json.loads(CONFIG_CREDS.read_text())
    vid = c['uuid']
    enc = MOUNT.read_text().strip()
    vid_id = f"{want['imdb']}:{want['season']}:{want['episode']}" if want['type'] == 'series' else want['imdb']
    url = f'{BASE}/stremio/{vid}/{enc}/stream/{want["type"]}/{vid_id}.json'
    try:
        with urllib.request.urlopen(urllib.request.Request(
                url, headers={'User-Agent': 'AIOStreams/autofill'}), timeout=120) as r:
            return len(json.loads(r.read()).get('streams') or [])
    except Exception as e:
        log(f'  stream probe failed: {e}')
        return None


def library_state(op, hsh):
    """Find the engine library row for hsh across pages (limit=100)."""
    for offset in range(0, 1000, 100):
        rows = api(op, f'/api/v1/dashboard/engine/library?kind=usenet&limit=100&offset={offset}')
        if not isinstance(rows, dict) or rows.get('status') == 429:
            return None
        items = (rows.get('data') or {}).get('items', [])
        ent = [e for e in items if e.get('id') == hsh]
        if ent:
            return ent[0].get('state')
        if len(items) < 100:
            break
    return None


def canonical(want, cand):
    ep = f"S{want['season']:02d}E{want['episode']:02d} " if want['type'] == 'series' else ''
    return re.sub(r'\s+', ' ', f"{want['title']} {ep}{cand.get('res') or ''} WEB-DL").strip()


def selftest():
    want = {'type': 'series', 'title': 'The Care Bears', 'season': 1, 'episode': 1,
            'epnames': {1: 'camp', 2: 'the birthday', 3: 'braces'}}
    def item(title):
        return ({'api': 'x', 'key': 'y'},
                {'title': title, 'size': '100',
                 'attr': [{'@attributes': {'name': 'guid', 'value': title}}]})
    pairs = [item('The.Care.Bears.1988.S01E01.the.birthday.720p.WEB-DL'),
             item('The.Care.Bears.1988.S01E02.camp.720p.WEB-DL'),
             item('The.Care.Bears.S01E01.Camp.1080p.WEB-DL')]
    got = [c['name'] for c in pick(pairs, want)]
    assert 'The.Care.Bears.1988.S01E01.the.birthday.720p.WEB-DL' not in got, got
    assert 'The.Care.Bears.1988.S01E02.camp.720p.WEB-DL' not in got, got
    assert 'The.Care.Bears.S01E01.Camp.1080p.WEB-DL' in got, got
    print('selftest ok:', got)


def main():
    if '--selftest' in sys.argv:
        selftest()
        return 0
    dry = '--dry-run' in sys.argv
    os.makedirs(os.path.dirname(LOCK_FILE), exist_ok=True)
    lock_fh = open(LOCK_FILE, 'w')
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log('another autofill run is active; exiting')
        return 0
    st = state_load()
    creds = json.loads(CREDS.read_text())
    op, jar = opener()
    try:
        logged = logged_in(op)
    except RuntimeError as e:
        log(str(e))
        return 0
    if not logged:
        r = api(op, '/api/v1/auth/login',
                {'username': creds['username'], 'password': creds['password']})
        if r.get('status') == 429:
            log('dashboard login 429; retry next cron')
            return 0
        if not r.get('success'):
            log(f'dashboard login failed: {str(r)[:160]}')
            return 1
        save_jar(jar)

    explicit = [a for a in sys.argv[1:] if not a.startswith('--')]
    cutoff = time.time() - RETRY_DAYS * 86400
    if explicit:
        todo = explicit
    else:
        todo = [v for v in no_stream_ids()
                if not st.get(v, {}).get('fixed') and st.get(v, {}).get('tried', 0) < cutoff]
    log(f'{len(todo)} candidate(s)')
    if not todo:
        return 0

    idx = indexers()
    for vid in todo[:MAX_ITEMS]:
        want = resolve(vid)
        if not want:
            st[vid] = {'tried': time.time(), 'why': 'unresolved'}
            log(f'{vid}: could not resolve metadata — skip')
            if not dry:
                state_save(st)
            continue
        n = streams_for(want)
        if n is None:
            log(f'{vid}: stream probe failed — retry next run')
            continue
        if n:
            st[vid] = {'tried': time.time(), 'fixed': True, 'why': f'{n} streams available'}
            log(f"{vid}: {want['title']} already has {n} streams — skip")
            if not dry:
                state_save(st)
            continue
        label = f"{want['title']}" + (f" S{want['season']:02d}E{want['episode']:02d}" if want['type'] == 'series' else '')
        log(f'{vid}: {label} — 0 streams, searching alternates')

        pool, search_errs = [], 0
        for ix in idx:
            if want['type'] == 'series':
                qs = [{'t': 'tvsearch', 'q': want['title'], 'season': want['season'], 'ep': want['episode']},
                      {'t': 'search', 'q': f"{want['title']} S{want['season']:02d}E{want['episode']:02d}"}]
            else:
                qs = [{'t': 'movie', 'q': want['title']},
                      {'t': 'search', 'q': f"{want['title']} {want['year']}"}]
            for q in qs:
                got = search(ix, q)
                if got is None:
                    search_errs += 1
                    continue
                pool += [(ix, it) for it in got]
        picks = pick(pool, want)
        picks.sort(key=lambda c: (c['rank'], c['size']), reverse=True)
        picks = picks[:MAX_TRIES]
        log(f'  {len(pool)} results, usable: ' + (', '.join(p['name'][:48] for p in picks) or 'none'))
        if not picks:
            if not dry and search_errs < len(idx):
                st[vid] = {'tried': time.time(), 'why': 'no usable alternate'}
                state_save(st)
            elif search_errs:
                log(f'  search errors ({search_errs}); not marking {vid} tried')
            continue
        if dry:
            st[vid] = {'tried': time.time(), 'why': 'dry-run'}
            continue

        fixed = False
        for cand in picks:
            url = cand['api'] + '?t=get&id=' + urllib.parse.quote(cand['guid']) + '&apikey=' + cand['key']
            r = api(op, '/api/v1/dashboard/usenet/library', {'url': url, 'name': canonical(want, cand)})
            hsh = (r.get('data') or {}).get('nzbHash')
            if not hsh:
                log('  add rejected: ' + re.sub(r'apikey=[^&\s"\']+', 'apikey=***', str(r))[:200])
                continue
            status = None
            for _ in range(14):
                time.sleep(5)
                status = library_state(op, hsh) or status
                if status in ('ready', 'failed', 'degraded'):
                    break
            log(f"  {cand['name'][:55]} → {status}")
            if status == 'ready':
                fixed = True
                break
        st[vid] = {'tried': time.time(), 'fixed': fixed,
                   'why': 'added alternate' if fixed else 'no working alternate'}
        if not dry:
            state_save(st)
        log(f'{vid}: {"FIXED" if fixed else "still broken"}')

    return 0


if __name__ == '__main__':
    sys.exit(main())
