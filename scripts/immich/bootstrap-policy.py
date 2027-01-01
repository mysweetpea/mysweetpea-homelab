#!/usr/bin/env python3
"""Idempotent Immich viewer/SSO policy bootstrap (DR + drift repair).

Immich stores system-config (OAuth, passwordLogin, passkey, publicUsers, customCss,
library scan cron) ONLY in Postgres. After a fresh DB restore, Immich defaults can
re-enable password login / passkey / unlimited default quota. Run this against a
full server-config document before reopening ingress to members:

  python3 scripts/immich/bootstrap-policy.py --dry-run    # show what would change
  python3 scripts/immich/bootstrap-policy.py --apply      # write + verify

API key source: --api-key, env IMMICH_API_KEY, or (default) `kubectl -n private get
secret immich-breakglass -o jsonpath={.data.api-key}`. Works via public
https://photos.mysweetpea.cc (passes viewer proxy because /api/system-config PUT is
not a blocked asset/trash/upload route) or internal service URL.
"""
import argparse, base64, json, os, subprocess, sys, urllib.request

CANONICAL_CSS = '/* MySweetPea viewer-only web UI; the API quota remains the enforcement layer. */\nbutton[data-button-root="true"]:has(path[d^="M2 12H4V17"]) { display: none !important; }\nbutton[aria-label="Upload"],\nbutton[aria-label="Delete"],\nbutton[aria-label="Editor"],\na[href="/trash"],\nbutton[role="menuitem"]:has(svg path[d^="M9,14V8H5L12,1L19,8H15V1"]), li[role="menuitem"]:has(svg path[d^="M9,14V8H5L12,1L19,8H15V1"]) { display: none !important; }\n#virtual-timeline section:has(> button img[src*="/empty-"]) > button { display: none !important; }\n#virtual-timeline section:has(> button img[src*="/empty-"])::before {\n  content: "Photos are managed in Nextcloud.\\A Add or remove originals there; Immich is your viewer.";\n  white-space: pre-line;\n  display: block;\n  max-width: 34rem;\n  margin: 4rem auto 0;\n  padding: 1.5rem;\n  text-align: center;\n  line-height: 1.6;\n  border: 1px solid rgba(128, 128, 128, .25);\n  border-radius: 1rem;\n}\n'


def apply_policy(doc, css=CANONICAL_CSS):
    """Return (changed_keys, new_doc) from a FULL system-config document. Never sends partial docs."""
    for k in ('passwordLogin', 'oauth', 'passkey', 'server', 'theme', 'library', 'nightlyTasks'):
        if k not in doc:
            raise ValueError('document missing required section %s — refusing partial PUT' % k)
    new = json.loads(json.dumps(doc))
    changes = []

    def setv(section, key, val):
        cur = new[section].get(key)
        if cur != val:
            changes.append('%s.%s' % (section, key))
            new[section][key] = val

    setv('passwordLogin', 'enabled', False)
    setv('oauth', 'enabled', True)
    setv('oauth', 'defaultStorageQuota', 0)
    setv('oauth', 'buttonText', 'Login with Authentik')
    setv('passkey', 'enabled', False)
    setv('server', 'publicUsers', False)
    setv('theme', 'customCss', css)
    new['library'].setdefault('scan', {})['enabled'] = True
    if new['library']['scan'].get('cronExpression') != '*/30 * * * *':
        changes.append('library.scan.cronExpression')
        new['library']['scan']['cronExpression'] = '*/30 * * * *'
    if new['nightlyTasks'].get('startTime') != '09:00':
        changes.append('nightlyTasks.startTime')
        new['nightlyTasks']['startTime'] = '09:00'
    return changes, new


def selftest():
    base = {
        'passwordLogin': {'enabled': True}, 'oauth': {'enabled': False, 'defaultStorageQuota': None, 'buttonText': 'x'},
        'passkey': {'enabled': True}, 'server': {'publicUsers': True}, 'theme': {'customCss': 'bad'},
        'library': {'scan': {'enabled': True, 'cronExpression': '0 0 * * *'}},
        'nightlyTasks': {'startTime': '00:00'}, 'untouched': {'keep': 1},
    }
    ch, new = apply_policy(base)
    assert new['untouched'] == {'keep': 1} and base['passwordLogin']['enabled'] is True
    assert new['passwordLogin']['enabled'] is False and new['oauth']['enabled'] is True and new['oauth']['defaultStorageQuota'] == 0
    assert new['passkey']['enabled'] is False and new['server']['publicUsers'] is False and new['theme']['customCss'] == CANONICAL_CSS
    ch2, new2 = apply_policy(new)
    assert ch2 == [], ch2
    try:
        apply_policy({})
        raise AssertionError('partial doc accepted')
    except ValueError:
        pass
    print('selftest ok')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--url', default='https://photos.mysweetpea.cc')
    ap.add_argument('--api-key', default=os.environ.get('IMMICH_API_KEY', ''))
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--selftest', action='store_true')
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    if not a.apply and not a.dry_run:
        ap.error('pass --dry-run or --apply')
    key = a.api_key
    if not key:
        raw = subprocess.check_output(['kubectl', '-n', 'private', 'get', 'secret', 'immich-breakglass', '-o', 'json'])
        key = base64.b64decode(json.loads(raw)['data']['api-key']).decode().strip()
    base = a.url.rstrip('/')
    req = urllib.request.Request(base + '/api/system-config', headers={'x-api-key': key, 'User-Agent': 'mySweetPea-policy-bootstrap/1.0'})
    with urllib.request.urlopen(req, timeout=30) as r:
        doc = json.loads(r.read().decode())
    changes, new = apply_policy(doc)
    print('changes:', changes)
    if a.apply and changes:
        body = json.dumps(new).encode()
        req2 = urllib.request.Request(base + '/api/system-config', data=body, method='PUT',
                                      headers={'x-api-key': key, 'Content-Type': 'application/json', 'User-Agent': 'mySweetPea-policy-bootstrap/1.0'})
        with urllib.request.urlopen(req2, timeout=30) as r:
            assert r.status in (200, 204), r.status
        with urllib.request.urlopen(urllib.request.Request(base + '/api/system-config', headers={'x-api-key': key}), timeout=30) as r:
            after = json.loads(r.read().decode())
        ch_after, _ = apply_policy(after)
        assert ch_after == [], 'post-verify still has drift: %s' % ch_after
        print('applied and verified: policy clean')


if __name__ == '__main__':
    main()
