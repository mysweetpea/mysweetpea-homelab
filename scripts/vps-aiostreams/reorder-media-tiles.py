#!/usr/bin/env python3
"""Reorder the My Media streamer tiles: alternate type (Movies/Shows) while
rotating services so no two neighbouring tiles share a service.

Dry-run by default; pass --apply to PUT the config (aios rate-limits config
writes ~10/hr, so exactly one call).
"""
import base64
import json
import os
import re
import sys
import tempfile
import time
import urllib.request

ORDER_TAIL = [
    "netflix-movies", "hulu-shows", "crunchyroll-movies",
    "disney-shows", "prime-movies", "hbo-shows",
    "paramount-movies", "peacock-shows", "apple-movies",
    "discovery-shows", "canal-movies",
    "netflix-shows", "hulu-movies", "crunchyroll-shows",
    "disney-movies", "prime-shows", "hbo-movies",
    "paramount-shows", "peacock-movies", "apple-shows",
    "canal-shows",
]


def atomic_write(path, data, mode=0o600):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def main():
    with open("/opt/moonbase-lite/config.json") as fh:
        cfg = json.load(fh)
    base = "http://127.0.0.1:3000"
    auth = base64.b64encode(
        f"{cfg['config_uuid']}:{cfg['config_password']}".encode()).decode()
    H = {"Authorization": f"Basic {auth}"}

    with urllib.request.urlopen(
            urllib.request.Request(base + "/api/v1/user?raw=true", headers=H), timeout=20) as resp:
        ud = json.loads(resp.read())["data"]["userData"]

    mods = ud.get("catalogModifications", [])
    prefix = None
    for m in mods:
        mid = m.get("id") or ""
        mm = re.match(r"^((?:tsg|tsf)[A-Za-z0-9]+)\.", mid)
        if mm and mid.split(".", 1)[1] in ORDER_TAIL:
            prefix = mm.group(1)
            break
    if not prefix:
        print("no known tmdb-search catalog prefix found", file=sys.stderr)
        sys.exit(1)
    ORDER = [f"{prefix}.{suffix}" for suffix in ORDER_TAIL]
    sel_ids = [m.get("id") for m in mods if m.get("id") in ORDER]
    if len(sel_ids) != len(set(sel_ids)):
        print("duplicate service catalogModification ids; refusing to rewrite", file=sys.stderr)
        sys.exit(1)
    by_id = {m["id"]: m for m in mods if m.get("id") in ORDER}
    if len(by_id) != len(ORDER):
        print(f"expected 21 service mods, found {len(by_id)}", file=sys.stderr)
        sys.exit(1)
    rest = [m for m in mods if m.get("id") not in ORDER]
    new = [by_id[i] for i in ORDER] + rest
    if len(new) != len(mods):
        print("reorder count mismatch; refusing to rewrite", file=sys.stderr)
        sys.exit(1)

    print("new head:")
    for m in new[:28]:
        print("  %s %s" % ("ON " if m.get("enabled", True) else "off", m.get("id")))
    print("total mods:", len(new), "(was", len(mods), ")")

    if "--apply" in sys.argv:
        ts = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        backup = f"/root/.aios-ud-prereorder-{ts}.json"
        atomic_write(backup, json.dumps(ud), 0o600)
        ud["catalogModifications"] = new
        body = json.dumps({"config": ud}).encode()
        req = urllib.request.Request(base + "/api/v1/user", data=body, method="PUT",
                                     headers={**H, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            status = resp.status
            text = resp.read().decode("utf-8", "replace")
        print("PUT ->", status, "backup at", backup)
        try:
            ok = json.loads(text).get("success") is not False
        except Exception:
            ok = False
        if status not in (200, 201) or not ok:
            print("PUT failed:", text[:200], file=sys.stderr)
            sys.exit(1)
    else:
        print("dry run only; add --apply to write")


if __name__ == "__main__":
    main()
