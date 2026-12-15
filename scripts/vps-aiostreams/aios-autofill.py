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
import http.cookiejar
import json
import re
import subprocess
import sys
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


def log(msg):
    print(time.strftime('%Y-%m-%d %H:%M:%S'), msg, flush=True)


def state_load():
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def state_save(st):
    STATE.write_text(json.dumps(st))
    STATE.chmod(0o600)


def get_json(url, headers=None, timeout=60):
    return json.loads(urllib.request.urlopen(
        urllib.request.Request(url, headers=headers or {}), timeout=timeout).read())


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
    return get_json(f'https://api.themoviedb.org/3{path}{sep}api_key={key}')


def by_imdb(imdb):
    return tmdb(f'/find/{imdb}?external_source=imdb_id')


def resolve(video_id):
    """tt… / tt…:s:e / tmdb:ID → {type,imdb,title,year,season,episode}"""
    parts = video_id.split(':')
    season = episode = None
    if parts[0].startswith('tt'):
        imdb = parts[0]
        if len(parts) == 3:
            season, episode = int(parts[1]), int(parts[2])
    elif parts[0] == 'tmdb':
        ext = tmdb(f'/movie/{parts[1]}/external_ids')
        imdb = ext.get('imdb_id')
        if not imdb:
            return None
    else:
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
    n = norm(name).replace(' ', '')
    for num, epname in want['epnames'].items():
        if num == want['episode']:
            continue
        e = epname.replace(' ', '')
        if len(e) >= 6 and e in n:
            return True
    return False


def indexers():
    c = json.loads(CONFIG_CREDS.read_text())
    auth = base64.b64encode(f"{c['uuid']}:{c['password']}".encode()).decode()
    ud = get_json(f'{BASE}/api/v1/user', {'Authorization': 'Basic ' + auth})['data']['userData']
    out = []
    for p in ud['presets']:
        if p.get('type') == 'newznab' and p.get('enabled'):
            o = p['options']['api']
            out.append({'name': p['options']['name'], 'api': o['url'], 'key': o['apiKey'].strip()})
    return out


def search(idx, params):
    url = idx['api'] + '?' + urllib.parse.urlencode(params) + '&apikey=' + idx['key'] + '&o=json&limit=100'
    try:
        d = get_json(url, {'User-Agent': 'Mozilla/5.0'}, timeout=30)
    except Exception:
        return []
    items = (d.get('channel') or {}).get('item') or []
    return [items] if isinstance(items, dict) else items


def parse_name(name):
    n = name.replace('_', ' ')
    season = episode = None
    for pat, kind in ((r'\bS(\d{1,2})\s*[E.]\s*(\d{1,3})\b', 'se'),
                      (r'\b(\d{1,2})x(\d{2,3})\b', 'se'),
                      (r'\bS(\d{1,2})\b', 's')):
        m = re.search(pat, n, re.I)
        if m:
            season = int(m.group(1))
            episode = int(m.group(2)) if kind == 'se' else None
            break
    r = re.search(r'\b(2160p|1080p|720p|576p|480p)\b', n, re.I)
    cut = re.split(r'\bS\d{1,2}(?:[E.]\d{1,3})?\b|\b\d{1,2}x\d{2,3}\b|\b(?:19|20)\d{2}\b',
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
        if not p['title'] or SequenceMatcher(None, norm(p['title']), norm(want['title'])).ratio() < 0.85:
            continue
        if want['type'] == 'series':
            if p['season'] != want['season']:
                continue
            if p['episode'] is not None and p['episode'] != want['episode']:
                continue
        if want['type'] == 'series' and wrong_episode(name, want):
            continue
        guid = None
        for a in it.get('attr') or []:
            at = a.get('@attributes') or {}
            if at.get('name') == 'guid':
                guid = at.get('value') or a.get('value')
        if not guid:
            continue
        key = norm(name)[:60]
        if key in seen:
            continue
        seen.add(key)
        out.append({'name': name, 'guid': guid, 'api': idx['api'], 'key': idx['key'],
                    'res': p['res'], 'rank': RES_RANK.get(p['res'], 0),
                    'size': int(it.get('size') or 0)})
    out.sort(key=lambda c: (c['rank'], c['size']), reverse=True)
    return out


def streams_for(want):
    c = json.loads(CONFIG_CREDS.read_text())
    vid = c['uuid']
    enc = MOUNT.read_text().strip()
    vid_id = f"{want['imdb']}:{want['season']}:{want['episode']}" if want['type'] == 'series' else want['imdb']
    url = f'{BASE}/stremio/{vid}/{enc}/stream/{want["type"]}/{vid_id}.json'
    try:
        return len(get_json(url, {'User-Agent': 'AIOStreams/autofill'}, timeout=120).get('streams') or [])
    except Exception as e:
        log(f'  stream probe failed: {e}')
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
    st = state_load()
    creds = json.loads(CREDS.read_text())
    op, jar = opener()
    if not logged_in(op):
        r = api(op, '/api/v1/auth/login', {'username': creds['username'], 'password': creds['password']})
        if not r.get('success'):
            time.sleep(300)  # dashboard rate-limits logins; cron retries in <=30 min anyway
            r = api(op, '/api/v1/auth/login', {'username': creds['username'], 'password': creds['password']})
        if not r.get('success'):
            log(f'dashboard login failed: {r}')
            return 1
        jar.save(ignore_discard=True, ignore_expires=True)
        COOKIES.chmod(0o600)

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
            continue
        n = streams_for(want)
        if n:
            st[vid] = {'tried': time.time(), 'fixed': True, 'why': f'{n} streams available'}
            log(f"{vid}: {want['title']} already has {n} streams — skip")
            continue
        label = f"{want['title']}" + (f" S{want['season']:02d}E{want['episode']:02d}" if want['type'] == 'series' else '')
        log(f'{vid}: {label} — 0 streams, searching alternates')

        pool = []
        for ix in idx:
            if want['type'] == 'series':
                qs = [{'t': 'tvsearch', 'q': want['title'], 'season': want['season'], 'ep': want['episode']},
                      {'t': 'search', 'q': f"{want['title']} S{want['season']:02d}E{want['episode']:02d}"}]
            else:
                qs = [{'t': 'movie', 'q': want['title']},
                      {'t': 'search', 'q': f"{want['title']} {want['year']}"}]
            for q in qs:
                pool += [(ix, it) for it in search(ix, q)]
        picks = pick(pool, want)
        picks.sort(key=lambda c: (c['rank'], c['size']), reverse=True)
        picks = picks[:MAX_TRIES]
        log(f'  {len(pool)} results, usable: ' + (', '.join(p['name'][:48] for p in picks) or 'none'))
        if not picks or dry:
            if picks:
                st[vid] = {'tried': time.time(), 'why': 'dry-run'}
            continue

        fixed = False
        for cand in picks:
            url = cand['api'] + '?t=get&id=' + urllib.parse.quote(cand['guid']) + '&apikey=' + cand['key']
            r = api(op, '/api/v1/dashboard/usenet/library', {'url': url, 'name': canonical(want, cand)})
            hsh = (r.get('data') or {}).get('nzbHash')
            if not hsh:
                log(f'  add rejected: {r}')
                continue
            status = None
            for _ in range(14):
                time.sleep(5)
                # AIOStreams v2.39+: the usenet library list moved to the engine
                # library page ({kind,id,name,size,state,...}; id = nzbHash).
                rows = api(op, '/api/v1/dashboard/engine/library?kind=usenet&limit=100')
                items = (rows.get('data') or {}).get('items', [])
                ent = [e for e in items if e.get('id') == hsh]
                status = ent[0].get('state') if ent else status
                if status in ('ready', 'failed', 'degraded'):
                    break
            log(f"  {cand['name'][:55]} → {status}")
            if status == 'ready':
                fixed = True
                break
        st[vid] = {'tried': time.time(), 'fixed': fixed,
                   'why': 'added alternate' if fixed else 'no working alternate'}
        log(f'{vid}: {"FIXED" if fixed else "still broken"}')

    if not dry:
        state_save(st)
    return 0


if __name__ == '__main__':
    sys.exit(main())
