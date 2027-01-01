#!/usr/bin/env python3
"""Export catalog item ids + RemoteTrailers from AIOStreams for moonfin-trailer-fix.py."""
import glob
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

_MAX_RESP_BYTES = 16 * 1024 * 1024


def _login(lane, username, pin):
    data = json.dumps({"Username": username, "Pw": pin}).encode("utf-8")
    for attempt in range(3):
        req = urllib.request.Request(
            lane + "/Users/AuthenticateByName",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read(_MAX_RESP_BYTES))
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt == 2:
                raise
            try:
                wait = int(exc.headers.get("Retry-After") or (4 * (attempt + 1)))
            except ValueError:
                wait = 4 * (attempt + 1)
            time.sleep(min(max(1, wait), 30))
    raise RuntimeError("login failed")


def main():
    with open("/opt/moonbase-lite/config.json", "r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    aios = (cfg.get("aios_url") or "http://127.0.0.1:3000").rstrip("/")
    try:
        with open("/opt/aiostreams/.warm-encpw", "r", encoding="utf-8") as fh:
            mount_token = fh.read().strip()
    except OSError:
        mount_token = cfg.get("mount_token") or ""
    lane = "%s/jellyfin/%s/%s" % (aios, cfg.get("config_uuid"), mount_token)
    with open("/opt/moonbase-lite/data/pins.json", "r", encoding="utf-8") as fh:
        pins = json.load(fh)
    k = pins.get("komal") or next((v for v in pins.values() if isinstance(v, dict)), {})
    pin = k.get("pin") if isinstance(k, dict) else str(k)
    username = (k.get("name") if isinstance(k, dict) else None) or "Komal"
    r = _login(lane, username, pin)
    tok, uid = r["AccessToken"], r["User"]["Id"]
    hdrs = {"Authorization": 'MediaBrowser Token="%s"' % tok, "Accept": "application/json"}

    ids = set()
    with open("/opt/moonbase-lite/data/rows.json", "r", encoding="utf-8") as fh:
        rows_doc = json.load(fh)
    for row in (rows_doc.get("rows") or []):
        ids.update(i for i in (row.get("items") or []) if isinstance(i, str))
    for f in glob.glob("/opt/moonbase-lite/data/users/rows-*.json"):
        try:
            with open(f, "r", encoding="utf-8") as fh:
                doc = json.load(fh)
        except Exception:
            continue
        for row in doc.get("rows") or []:
            ids.update(i for i in (row.get("items") or []) if isinstance(i, str))
    ids = sorted(ids)
    print("fetching", len(ids), "items")
    out = {}
    uid_q = urllib.parse.quote(str(uid), safe="")
    for at in range(0, len(ids), 100):
        chunk = ids[at:at + 100]
        ids_q = ",".join(urllib.parse.quote(i, safe="") for i in chunk)
        url = lane + "/Items?Ids=" + ids_q + "&Fields=Name,ProductionYear,Type,RemoteTrailers&userId=" + uid_q
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=hdrs), timeout=60) as resp:
                raw = resp.read(_MAX_RESP_BYTES + 1)
                if len(raw) > _MAX_RESP_BYTES:
                    print("chunk err: response too large")
                    continue
                data = json.loads(raw)
        except Exception as e:
            print("chunk err", e)
            continue
        for it in data.get("Items") or []:
            if not isinstance(it, dict) or not it.get("Id"):
                continue
            out[it["Id"]] = {
                "name": it.get("Name") or "",
                "year": it.get("ProductionYear"),
                "type": it.get("Type") or "",
                "trailers": [t.get("Url") for t in (it.get("RemoteTrailers") or []) if isinstance(t, dict) and t.get("Url")],
            }
    print("got", len(out), "with trailers:", sum(1 for v in out.values() if v["trailers"]))
    if not out:
        print("no items fetched; leaving previous map untouched")
        return 1
    fd, tmp = tempfile.mkstemp(dir="/tmp", prefix=".trailer-items-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(out, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, "/tmp/trailer_items.json")
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
