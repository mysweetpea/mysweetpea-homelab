import glob
import json
import os
import sys
import tempfile
import urllib.request

with open("/opt/moonbase-lite/config.json") as fh:
    cfg = json.load(fh)
aios = (cfg.get("aios_url") or "http://127.0.0.1:3000").rstrip("/")
try:
    with open("/opt/aiostreams/.warm-encpw") as fh:
        mount_token = fh.read().strip()
except OSError:
    mount_token = cfg.get("mount_token") or ""
lane = "%s/jellyfin/%s/%s" % (aios, cfg.get("config_uuid"), mount_token)
with open("/opt/moonbase-lite/data/pins.json") as fh:
    pins = json.load(fh)
k = pins.get("komal") or next((v for v in pins.values() if isinstance(v, dict)), {})
pin = k.get("pin") if isinstance(k, dict) else str(k)
username = (k.get("name") if isinstance(k, dict) else None) or "Komal"
req = urllib.request.Request(lane + "/Users/AuthenticateByName",
                             data=json.dumps({"Username": username, "Pw": pin}).encode(),
                             headers={"Content-Type": "application/json"}, method="POST")
with urllib.request.urlopen(req, timeout=15) as resp:
    r = json.loads(resp.read())
tok, uid = r["AccessToken"], r["User"]["Id"]
H = {"Authorization": 'MediaBrowser Token="%s"' % tok, "Accept": "application/json"}

ids = set()
with open("/opt/moonbase-lite/data/rows.json") as fh:
    rows_doc = json.load(fh)
for r in (rows_doc.get("rows") or []):
    ids.update(i for i in (r.get("items") or []) if isinstance(i, str))
for f in glob.glob("/opt/moonbase-lite/data/users/rows-*.json"):
    try:
        with open(f) as fh:
            doc = json.load(fh)
    except Exception:
        continue
    for r in doc.get("rows") or []:
        ids.update(i for i in (r.get("items") or []) if isinstance(i, str))
ids = sorted(ids)
print("fetching", len(ids), "items")
out = {}
for at in range(0, len(ids), 100):
    chunk = ids[at:at + 100]
    url = lane + "/Items?Ids=" + ",".join(chunk) + "&Fields=Name,ProductionYear,Type,RemoteTrailers&userId=" + uid
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=H), timeout=60) as resp:
            data = json.loads(resp.read())
    except Exception as e:
        print("chunk err", e)
        continue
    for it in data.get("Items") or []:
        out[it.get("Id")] = {"name": it.get("Name") or "", "year": it.get("ProductionYear"),
                             "type": it.get("Type") or "", "trailers": [t.get("Url") for t in (it.get("RemoteTrailers") or []) if t.get("Url")]}
print("got", len(out), "with trailers:", sum(1 for v in out.values() if v["trailers"]))
if not out:
    print("no items fetched; leaving previous map untouched")
    sys.exit(1)
fd, tmp = tempfile.mkstemp(dir="/tmp", prefix=".trailer-items-")
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(out, fh)
    os.replace(tmp, "/tmp/trailer_items.json")
except Exception:
    if os.path.exists(tmp):
        os.remove(tmp)
    raise
