import glob
import json
import urllib.request

cfg = json.load(open("/opt/moonbase-lite/config.json"))
aios = (cfg.get("aios_url") or "http://127.0.0.1:3000").rstrip("/")
lane = "%s/jellyfin/%s/%s" % (aios, cfg.get("config_uuid"), cfg.get("mount_token"))
pins = json.load(open("/opt/moonbase-lite/data/pins.json"))
k = pins.get("komal") or list(pins.values())[0]
pin = k.get("pin") if isinstance(k, dict) else str(k)
req = urllib.request.Request(lane + "/Users/AuthenticateByName",
                             data=json.dumps({"Username": "Komal", "Pw": pin}).encode(),
                             headers={"Content-Type": "application/json"}, method="POST")
r = json.loads(urllib.request.urlopen(req, timeout=15).read())
tok, uid = r["AccessToken"], r["User"]["Id"]
H = {"Authorization": 'MediaBrowser Token="%s"' % tok, "Accept": "application/json"}

ids = set()
for r in (json.load(open("/opt/moonbase-lite/data/rows.json")).get("rows") or []):
    ids.update(i for i in (r.get("items") or []) if isinstance(i, str))
for f in glob.glob("/opt/moonbase-lite/data/users/rows-*.json"):
    try:
        doc = json.load(open(f))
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
        data = json.loads(urllib.request.urlopen(urllib.request.Request(url, headers=H), timeout=60).read())
    except Exception as e:
        print("chunk err", e)
        continue
    for it in data.get("Items") or []:
        out[it.get("Id")] = {"name": it.get("Name") or "", "year": it.get("ProductionYear"),
                             "type": it.get("Type") or "", "trailers": [t.get("Url") for t in (it.get("RemoteTrailers") or []) if t.get("Url")]}
print("got", len(out), "with trailers:", sum(1 for v in out.values() if v["trailers"]))
json.dump(out, open("/tmp/trailer_items.json", "w"))
