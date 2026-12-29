#!/usr/bin/env python3
# Deployed: /usr/local/bin/vps-update.py on the VPS, root cron 30 5 * * *. Secrets live in /opt/vps-update/ (gotify.key, kuma_push.url) — not in this repo.
"""Oracle VPS auto-updater - the VPS's answer to ArgoCD Image Updater.

Lanes
  A  AIOStreams   daily   GitHub latest release vs compose pin -> sqlite snapshot + compose
                          backup, bump tag, pull, health-gate, rollback (incl. DB restore).
  B  llm-proxy    weekly  digest-gated image refresh (litellm + postgres); health-gate plus
                          a real chat-completion probe; retag rollback to previous images.
  C  report       daily   apt pending / reboot-required / disk ride the Kuma push message.
  M  moonfin      daily   Moonfin-Client release watcher (clients are sideloaded; Gotify note on a new tag).

Notifications (Gotify, Update Sentinel lane) fire only on change or failure - silence means
boring. Every non-check run ends in a Kuma push heartbeat, so a dead updater pages on its own.

Usage:  vps-update.py [--check] [--force]
        --check  report what would happen, change nothing, no heartbeat
        --force  run the weekly lane regardless of weekday
"""
import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

CHECK = "--check" in sys.argv
FORCE = "--force" in sys.argv

AIOS_DIR = "/opt/aiostreams"
AIOS_COMPOSE = AIOS_DIR + "/compose.yaml"
AIOS_DB = AIOS_DIR + "/data/db.sqlite"
AIOS_REPO = "Viren070/AIOStreams"
AIOS_IMAGE = "ghcr.io/viren070/aiostreams"

LLM_DIR = "/opt/llm-proxy"
LLM_PROBE_MODEL = "deepseek-v4.1-flash:1214"
LLM_PROBE_ALIAS = "hermes"
LLM_IMAGES = ("ghcr.io/berriai/litellm:main-stable", "postgres:17-alpine")

GOTIFY_URL = "https://gotify.mysweetpea.cc/message"
GOTIFY_LAN = "http://192.168.20.210/message"          # traefik over NetBird, Host header supplies routing
GOTIFY_KEY = "/opt/vps-update/gotify.key"
KUMA_PUSH = "/opt/vps-update/kuma_push.url"
UA = "Mozilla/5.0 (X11; Linux x86_64) vps-update/1.0"  # Cloudflare challenges python-urllib's default UA
SNAP_KEEP = 2
LOCK_FILE = "/run/vps-update.lock"


def log(msg):
    print(f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ} {msg}", flush=True)


def sh(cmd, cwd=None, timeout=600):
    p = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()


def sh_argv(argv, cwd=None, timeout=600):
    p = subprocess.run(argv, shell=False, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()


def readf(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except FileNotFoundError:
        return ""


def atomic_write_bytes(path, data, mode=None, uid=None, gid=None):
    d = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        if uid is not None and gid is not None:
            os.chown(tmp, uid, gid)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def stable_vtuple(tag):
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", tag or "")
    return tuple(int(x) for x in m.groups()) if m else None


def backup_sqlite(db_path, snap_path):
    if not os.path.exists(db_path):
        raise FileNotFoundError(f"sqlite DB missing: {db_path}")
    st = os.stat(db_path)
    tmp = snap_path + ".tmp"
    src = dst = None
    try:
        src = sqlite3.connect(db_path, timeout=30)
        dst = sqlite3.connect(tmp)
        src.backup(dst)
    finally:
        if dst is not None:
            dst.close()
        if src is not None:
            src.close()
    os.chmod(tmp, st.st_mode & 0o777)
    os.chown(tmp, st.st_uid, st.st_gid)
    os.replace(tmp, snap_path)


def restore_sqlite(snap_path, db_path):
    if not os.path.exists(snap_path):
        raise FileNotFoundError(f"sqlite snapshot missing: {snap_path}")
    st = os.stat(db_path) if os.path.exists(db_path) else os.stat(snap_path)
    for suf in ("-wal", "-shm"):
        fp = db_path + suf
        if os.path.exists(fp):
            os.remove(fp)
    with open(snap_path, "rb") as fh:
        data = fh.read()
    atomic_write_bytes(db_path, data, mode=st.st_mode & 0o777, uid=st.st_uid, gid=st.st_gid)


def notify(title, message, prio=4):
    key = readf(GOTIFY_KEY)
    if not key:
        log(f"NOTIFY(no key) {title}: {message}")
        return
    body = json.dumps({"title": title, "message": message, "priority": prio}).encode()
    for url, extra in ((GOTIFY_URL, {}), (GOTIFY_LAN, {"Host": "gotify.mysweetpea.cc"})):
        req = urllib.request.Request(
            url, data=body,
            headers={"X-Gotify-Key": key, "Content-Type": "application/json", "User-Agent": UA, **extra},
        )
        try:
            urllib.request.urlopen(req, timeout=15)
            log(f"notify p{prio} via {'lan' if extra else 'public'}: {title}")
            return
        except Exception as e:
            log(f"notify via {'lan' if extra else 'public'} failed: {e}")
    log(f"NOTIFY FAILED (all transports) {title}")


def kuma_push(msg, status="up"):
    url = readf(KUMA_PUSH)
    if not url:
        return
    m = re.match(r"https://([^/]+)(/.*)", url)
    lan = f"http://192.168.20.210{m.group(2)}" if m else ""
    sep = lambda base: "&" if "?" in base else "?"
    full = lambda base: f"{base}{sep(base)}status={status}&msg={urllib.parse.quote(msg[:220])}&ping="
    for label, base, extra in (("public", url, {}), ("lan", lan, {"Host": m.group(1)} if m else {})):
        if not base:
            continue
        try:
            req = urllib.request.Request(full(base), headers={"User-Agent": UA, **extra})
            with urllib.request.urlopen(req, timeout=15):
                pass
            log(f"kuma push ok ({label}, {status})")
            return
        except Exception as e:
            # Never log `base` (it carries the push token) or a raw exception string.
            log(f"kuma push failed ({label}): {type(e).__name__}")


def vtuple(tag):
    m = re.match(r"v?(\d+)\.(\d+)\.(\d+)", tag or "")
    return tuple(int(x) for x in m.groups()) if m else None


def latest_release(repo):
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/releases/latest", headers={"User-Agent": "vps-update"}
    )
    return json.load(urllib.request.urlopen(req, timeout=20))["tag_name"]


def healthy(name, timeout=240):
    t0 = time.time()
    while time.time() - t0 < timeout:
        _, out = sh("docker inspect -f '{{.State.Health.Status}}' " + name)
        if out.strip() == "healthy":
            return True
        time.sleep(5)
    return False


def rotate_snapshots():
    snaps = sorted(
        (os.path.join(AIOS_DIR + "/data", f) for f in os.listdir(AIOS_DIR + "/data")
         if f.startswith("db.sqlite.pre-")),
        key=os.path.getmtime, reverse=True,
    )
    for old in snaps[SNAP_KEEP:]:
        os.remove(old)


# ---------------------------------------------------------------- lane A
def lane_aiostreams():
    with open(AIOS_COMPOSE, "r", encoding="utf-8") as fh:
        txt = fh.read()
    m = re.search(r"^\s*image:\s*" + re.escape(AIOS_IMAGE) + r":([\w.\-]+)(?:\s+#.*)?\s*$", txt, re.M)
    if not m:
        return "AIOStreams: image pin not found in compose - skipped"
    cur = m.group(1)
    try:
        latest = latest_release(AIOS_REPO)
    except Exception as e:
        return f"AIOStreams {cur}: release check failed ({e})"
    lt, ct = stable_vtuple(latest), stable_vtuple(cur)
    if not (lt and ct and lt > ct):
        return f"AIOStreams {cur} (latest {latest})"
    if CHECK:
        return f"AIOStreams {cur} -> {latest} (would update)"

    log(f"updating AIOStreams {cur} -> {latest}")
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    snap = f"{AIOS_DB}.pre-{latest}"
    st_c = os.stat(AIOS_COMPOSE)
    backup_sqlite(AIOS_DB, snap)
    shutil.copy2(AIOS_COMPOSE, f"{AIOS_COMPOSE}.bak-{ts}")
    atomic_write_bytes(
        AIOS_COMPOSE,
        txt.replace(f"{AIOS_IMAGE}:{cur}", f"{AIOS_IMAGE}:{latest}", 1).encode(),
        mode=st_c.st_mode & 0o777, uid=st_c.st_uid, gid=st_c.st_gid,
    )
    ok = False
    try:
        rc, _ = sh_argv(["docker", "compose", "pull", "aiostreams"], cwd=AIOS_DIR)
        if rc == 0:
            rc, _ = sh_argv(["docker", "compose", "up", "-d", "aiostreams"], cwd=AIOS_DIR)
        ok = rc == 0 and healthy("aiostreams")
        if ok:
            _, code = sh_argv(["curl", "-sf", "-o", "/dev/null", "-w", "%{http_code}",
                               "--max-time", "20", "https://aiostreams.mysweetpea.cc/"])
            ok = code.strip() == "200"
    except Exception as e:
        log(f"AIOStreams {latest} upgrade exception: {e}")
        ok = False
    if ok:
        rotate_snapshots()
        # Old AIOStreams images pile up after each pull/up (6.1G by Dec 15) and
        # the root disk is 45G; drop the now-dangling previous image.
        sh_argv(["docker", "image", "prune", "-f"])
        notify(f"VPS: AIOStreams {cur} -> {latest}",
               f"Updated, healthy, public 200. Rollback snapshot: {snap}", 4)
        return f"AIOStreams updated {cur} -> {latest}"

    log(f"{latest} failed its gate - rolling back to {cur}")
    stop_rc, stop_out = sh_argv(["docker", "compose", "stop", "aiostreams"], cwd=AIOS_DIR)
    if stop_rc != 0:
        raise RuntimeError(f"rollback aborted: stop failed ({stop_out})")
    atomic_write_bytes(AIOS_COMPOSE, txt.encode(),
                       mode=st_c.st_mode & 0o777, uid=st_c.st_uid, gid=st_c.st_gid)
    restore_sqlite(snap, AIOS_DB)
    up_rc, _ = sh_argv(["docker", "compose", "up", "-d", "aiostreams"], cwd=AIOS_DIR)
    back = up_rc == 0 and healthy("aiostreams")
    notify(f"VPS: AIOStreams {latest} FAILED - rolled back to {cur}",
           f"Health gate failed on {latest}; compose + DB restored. Old version healthy: {back}. "
           f"Pin stays on {cur} until a later release passes.", 8)
    raise RuntimeError(f"AIOStreams {latest} failed, rolled back to {cur}")


# ---------------------------------------------------------------- lane B
def image_ids(refs):
    _, out = sh('docker images --format "{{.Repository}}:{{.Tag}} {{.ID}}"')
    got = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] in refs:
            got[parts[0]] = parts[1]
    return got


def llm_healthy():
    return healthy("llm-proxy-litellm-1", 180) and healthy("llm-proxy-db-1", 120)


def llm_probe():
    key = ""
    try:
        key = json.load(open(LLM_DIR + "/keys.json"))[LLM_PROBE_ALIAS]
    except Exception:
        for line in readf(LLM_DIR + "/.env").splitlines():
            if line.startswith("LITELLM_MASTER_KEY="):
                key = line.split("=", 1)[1].strip().strip("\"'")
    if not key:
        log("llm probe: no key found")
        return False
    body = json.dumps(
        {"model": LLM_PROBE_MODEL, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 1}
    ).encode()
    req = urllib.request.Request(
        "http://127.0.0.1:4000/v1/chat/completions",
        data=body,
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
    )
    try:
        r = json.load(urllib.request.urlopen(req, timeout=90))
        return bool(r.get("choices"))
    except Exception as e:
        log(f"llm probe failed: {e}")
        return False


def lane_llm():
    if datetime.now(timezone.utc).weekday() != 6 and not FORCE:
        return "llm-proxy: weekly lane (Sundays), skipped"
    old = image_ids(LLM_IMAGES)
    if len(old) != len(LLM_IMAGES):
        return "llm-proxy: current image refs not found - skipped"
    if CHECK:
        return "llm-proxy: would pull and compare digests"

    rc, out = sh("docker compose pull", cwd=LLM_DIR)
    if rc != 0:
        return f"llm-proxy: pull failed ({out[-160:]})"
    new = image_ids(LLM_IMAGES)
    changed = [r for r in LLM_IMAGES if new.get(r) != old.get(r)]
    if not changed:
        return "llm-proxy: images already current"
    log("llm-proxy image change: " + ", ".join(changed))
    try:
        up_rc, up_out = sh_argv(["docker", "compose", "up", "-d"], cwd=LLM_DIR)
        ok = up_rc == 0 and llm_healthy() and llm_probe()
    except Exception as e:
        log(f"llm-proxy upgrade exception: {e}")
        ok = False
    if ok:
        sh("docker image prune -f")
        notify("VPS: llm-proxy images refreshed",
               "Updated: " + ", ".join(c.split("/")[-1] for c in changed) + ". Health + model probe passed.", 4)
        return "llm-proxy updated (" + ", ".join(c.split(":")[-1] for c in changed) + ")"

    log("llm-proxy update failed its gate - restoring previous images")
    for ref, ident in old.items():
        sh_argv(["docker", "tag", ident, ref])
    sh_argv(["docker", "compose", "up", "-d", "--force-recreate", "--pull", "never"], cwd=LLM_DIR)
    back = llm_healthy() and llm_probe()
    notify("VPS: llm-proxy update FAILED - rolled back",
           "New image failed health/model probe; previous images restored (serving: " + str(back) + "). "
           "Will retry on next weekly run.", 8)
    return "llm-proxy update failed, rolled back"


# ---------------------------------------------------------------- moonfin
# Moonfin ships as sideloaded client apps (Tizen/webOS .wgt/.ipk, Roku zip,
# Core desktop/mobile): the VPS cannot install them.  This lane is a release
# watcher - a new tag fires one Gotify note, then silence until the next one.
MOONFIN_REPOS = (
    ("Smart-TV", "Moonfin-Client/Smart-TV"),
    ("Roku", "Moonfin-Client/Roku"),
    ("Core", "Moonfin-Client/Moonfin-Core"),
)
MOONFIN_STATE = "/opt/vps-update/moonfin-state.json"


def lane_moonfin():
    try:
        with open(MOONFIN_STATE, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        if not isinstance(state, dict):
            state = {}
    except FileNotFoundError:
        state = {}
    except Exception as e:
        log(f"moonfin state read failed: {e}")
        state = {}
    news, dirty = [], False
    for name, repo in MOONFIN_REPOS:
        try:
            latest = latest_release(repo)
        except Exception:
            news.append(f"{name} check failed")
            continue
        seen = state.get(repo)
        if seen is None or not vtuple(seen) or not vtuple(latest):
            state[repo] = latest
            dirty = dirty or seen != latest
        elif vtuple(latest) > vtuple(seen):
            news.append(f"{name} {seen} -> {latest}")
            if not CHECK:
                notify(f"Moonfin {name} {latest} released",
                       f"Was {seen}. Sideloaded TV/Roku/desktop apps do not self-update - "
                       f"reinstall from the dashboard downloads.", 4)
            state[repo] = latest
            dirty = True
    if dirty and not CHECK:
        os.makedirs(os.path.dirname(MOONFIN_STATE), exist_ok=True)
        atomic_write_bytes(MOONFIN_STATE, json.dumps(state, indent=1).encode())
    cur = ", ".join(f"{n} {state.get(r, '?')}" for n, r in MOONFIN_REPOS)
    return "Moonfin: " + ("; ".join(news) if news else "no new releases (" + cur + ")")


# ---------------------------------------------------------------- lane C
def lane_report():
    _, apt = sh("apt-get -s -q upgrade 2>/dev/null | grep -c '^Inst'")
    reboot = "reboot pending" if os.path.exists("/var/run/reboot-required") else "no reboot"
    _, disk = sh("df --output=pcent / | tail -1")
    return f"apt {apt.strip() or '?'} pending, {reboot}, disk {disk.strip()}"


def refresh_logo_map():
    """Keep the brand-view nginx map in sync with the live catalog ids.

    The map (msp-view-logos-gen.py) keys on AIOStreams view ids, which carry
    the tmdb-search preset's instanceId - re-adding the addon changes them.
    Rewrites the map + snippet from the live userData and reloads nginx only
    when the files actually changed.
    """
    gen = "/opt/aiostreams/msp-view-logos-gen.py"
    files = ("/etc/nginx/conf.d/msp-view-logos-map.conf",
             "/etc/nginx/snippets/msp-view-logos.conf")
    if not os.path.exists(gen):
        return "logo map: generator missing"
    if CHECK:
        return "logo map: check mode, not run"
    before = {}
    for p in files:
        try:
            with open(p, "rb") as fh:
                before[p] = fh.read()
        except FileNotFoundError:
            before[p] = None
    rc, out = sh_argv(["/usr/bin/python3", gen], timeout=120)
    if rc != 0:
        notify("VPS: logo-map generator failed", out[-200:], 6)
        raise RuntimeError(f"logo map: generator failed: {out[-200:]}")
    if all(((open(p, "rb").read() if os.path.exists(p) else None) == before[p]) for p in files):
        return "logo map: unchanged"
    rc, out = sh_argv(["nginx", "-t"], timeout=30)
    if rc == 0:
        rc, out = sh_argv(["systemctl", "reload", "nginx"], timeout=30)
    if rc != 0:
        for p, raw in before.items():
            if raw is not None:
                atomic_write_bytes(p, raw)
            elif os.path.exists(p):
                os.remove(p)
        notify("VPS: logo-map nginx test/reload failed (reverted)", out[-200:], 8)
        raise RuntimeError(f"logo map: nginx reload failed (reverted): {out[-200:]}")
    return "logo map: refreshed (nginx reloaded)"


def main():
    os.makedirs(os.path.dirname(LOCK_FILE), exist_ok=True)
    with open(LOCK_FILE, "w") as lock_fh:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another vps-update instance is running; exiting")
            return
        results, had_err = [], False
        for name, fn in (("AIOStreams", lane_aiostreams), ("llm-proxy", lane_llm),
                         ("moonfin", lane_moonfin), ("logo-map", refresh_logo_map),
                         ("report", lane_report)):
            try:
                r = fn()
                log(f"{name}: {r}")
                results.append(r)
            except Exception as e:
                had_err = True
                log(f"{name}: FAILED/CRASHED {e}")
                results.append(f"{name}: {e}")
                if not CHECK:
                    notify(f"VPS: {name} lane failed", str(e), 8)
        if not CHECK:
            kuma_push(" | ".join(results), status="down" if had_err else "up")


if __name__ == "__main__":
    main()
