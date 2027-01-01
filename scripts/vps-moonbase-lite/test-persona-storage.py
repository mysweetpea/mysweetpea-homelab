"""Check the persona-storage contract that AIOStreams version bumps keep breaking.

v2.38 kept personas in userData.jellyfin.personas; v2.39+ moved them to the
top-level userData.profiles. Writing the wrong one answers 200 and is silently
dropped, which turned into "the PIN card shows a PIN that never works".

Run: python3 test-persona-storage.py
"""
import importlib.util
import json
import os
import shutil
import tempfile

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "moonbase_lite.py")


def load_module():
    """Import the service from a throwaway dir so its data/ side effects stay there."""
    tmp = tempfile.mkdtemp(prefix="moonbase-test-")
    shutil.copy(SRC, os.path.join(tmp, "moonbase_lite.py"))
    json.dump({"port": 0, "data_dir": os.path.join(tmp, "data"),
               "avatar_dir": os.path.join(tmp, "avatars")},
              open(os.path.join(tmp, "config.json"), "w"))
    spec = importlib.util.spec_from_file_location(
        "moonbase_lite", os.path.join(tmp, "moonbase_lite.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


m = load_module()

# --- _persona_list picks the key the running version owns -------------------
v239 = {"profiles": [{"id": "a", "name": "A"}]}
assert m._persona_list(v239) is v239["profiles"], "v2.39 profiles must be used"

v238 = {"jellyfin": {"personas": [{"id": "b", "name": "B"}]}}
assert m._persona_list(v238) is v238["jellyfin"]["personas"], "v2.38 fallback must be used"

fresh = {}
assert m._persona_list(fresh) == [], "empty config must yield an empty list"
assert "personas" in fresh.get("jellyfin", {}), "empty config must seed the legacy key"
print("ok  storage: profiles (v2.39) and jellyfin.personas (v2.38) both resolve")

# --- a create must reuse the durable PIN, never rotate it -------------------
m.pins_lookup = lambda pid: "545706"          # the PIN the household wrote down
m.make_avatar_png = lambda pid, name: None    # no filesystem writes in the check
captured = {}


def fake_config_request(method="GET", payload=None):
    if method == "GET":
        return {"data": {"userData": {"profiles": []}}}   # persona list looks EMPTY
    captured["payload"] = payload
    return True


m._aios_config_request = fake_config_request
ok, out = m._aios_persona_op("komal", "Komal", remove=False)
assert ok is True, out
assert out["pin"] == "545706", f"rotated the durable PIN: {out['pin']}"
written = captured["payload"]["config"]["profiles"][0]
assert written["id"] == "komal" and written["lock"] == "545706", written
print("ok  no-rotate: an empty persona list re-creates the persona with the stored PIN")

# --- an unreachable config API must be survivable ---------------------------
# The handler serves the stored PIN when the config API is down (an AIOStreams
# update recreates the container); this asserts the pieces that branch needs.
json.dump({"komal": {"name": "Komal", "pin": "545706"}},
          open(os.path.join(m.DATA_DIR, "pins.json"), "w"))
rec = m.pins_record("komal")
assert rec == {"name": "Komal", "pin": "545706"}, rec


def boom(*_a, **_k):
    raise RuntimeError("connection refused")


m._aios_config_request = boom
ok, msg = m._aios_persona_op("komal", "Komal", remove=False)
assert ok is False and "config api failed" in str(msg), (ok, msg)
print("ok  outage: a down config API reports failure and the stored PIN survives")

# --- the tag signing key must survive being deployed after the service ------
missing = os.path.join(os.path.dirname(m.DATA_DIR), "tag-missing.key")
m._TAG_KEY_PATH = missing
m._TAG_KEY = None
assert m._tag_signing_key() == "", "a missing tag.key must yield no key"
with open(missing, "w", encoding="utf-8") as fh:
    fh.write("secret-key\n")
assert m._tag_signing_key() == "secret-key", \
    "a tag.key that appears later must be picked up — the miss was cached"
print("ok  tag key: a miss is not cached, so a late deploy needs no restart")

# --- an outage must not turn every request into an upstream retry -----------
calls = {"n": 0}


def down(*_a, **_k):
    calls["n"] += 1
    raise RuntimeError("aio down")


m._service_token_get = lambda: "tok"
m._http_get_json = down
m._persona_dir.update(ts=0.0, fail_ts=0.0, primary="", map={})
m.persona_directory()
first = calls["n"]
for _ in range(5):
    m.persona_directory()
assert calls["n"] == first, "a failed directory refresh re-hit upstream on every request"
assert not m._persona_dir["primary"], "a failed refresh must fail closed"
print("ok  directory: a failed refresh backs off instead of hammering AIOStreams")

# --- DELETE /Admin/Avatar + native profile.avatar URL rotation/restore ---
m.CFG["admin_token"] = "unit-test-admin"
m.persona_directory = lambda force=False: {"primary": "primary-uid", "map": {"uid-k": "Komal"}, "ts": 1e18, "fail_ts": 0}
m._persona_dir["map"] = {"uid-k": "Komal"}
m._persona_dir["ts"] = 1e18

fake_ud = {
    "profiles": [
        {"id": "", "hidden": False, "avatar": "https://aiostreams.mysweetpea.cc/avatar.png"},
        {"id": "sweetpea", "name": "faraz", "avatar": "https://aiostreams.mysweetpea.cc/avatars/sweetpea.png"},
        {"id": "komal", "name": "Komal", "avatar": "https://aiostreams.mysweetpea.cc/avatars/komal.png"},
    ]
}
captured_puts = []


def fake_cfg_req(method="GET", payload=None):
    if method == "GET":
        return {"data": {"userData": json.loads(json.dumps(fake_ud))}}
    assert method == "PUT" and isinstance(payload, dict) and "config" in payload
    captured_puts.append(payload["config"])
    fake_ud.clear()
    fake_ud.update(json.loads(json.dumps(payload["config"])))
    return True


orig_cfg_req = m._aios_config_request
m._aios_config_request = fake_cfg_req
try:
    ok1, err1 = m._set_profile_avatar_url("faraz", "https://aiostreams.mysweetpea.cc/member-avatars/faraz.jpg?v=abc123")
    assert ok1 and err1 is None, (ok1, err1)
    pl = fake_ud["profiles"]
    assert pl[1]["avatar"].endswith("faraz.jpg?v=abc123")
    assert pl[0]["avatar"] == "https://aiostreams.mysweetpea.cc/avatar.png" and pl[2]["avatar"].endswith("/komal.png")
    orig_saved = open(os.path.join(m.DATA_DIR, "avatars-meta", "faraz.url")).read()
    assert orig_saved == "https://aiostreams.mysweetpea.cc/avatars/sweetpea.png", orig_saved

    ok2, err2 = m._set_profile_avatar_url("faraz", "https://aiostreams.mysweetpea.cc/member-avatars/faraz.jpg?v=def456")
    assert ok2 and open(os.path.join(m.DATA_DIR, "avatars-meta", "faraz.url")).read() == orig_saved
    ok3, err3 = m._set_profile_avatar_url("faraz", None)
    assert ok3 and fake_ud["profiles"][1]["avatar"] == orig_saved
    assert not os.path.exists(os.path.join(m.DATA_DIR, "avatars-meta", "faraz.url"))

    before_puts = len(captured_puts)
    ok4, _ = m._set_profile_avatar_url("nobody-exists-999", "https://example.com/x.jpg")
    assert ok4 is False and len(captured_puts) == before_puts
    print("ok  _set_profile_avatar_url: rotates URL only on target, preserves & restores original")

    av_dir = os.path.join(m.DATA_DIR, "avatars")
    os.makedirs(av_dir, exist_ok=True)
    for ext in ("png", "jpg", "webp"):
        open(os.path.join(av_dir, "komal." + ext), "wb").write(b"x" + ext.encode())
    sentinel = os.path.join(av_dir, "othermember.png")
    open(sentinel, "wb").write(b"keep")

    def call_del(query_str, token):
        h = object.__new__(m.Handler)
        h.headers = {"X-Admin-Token": token}
        h.path = "/Moonfin/Admin/Avatar?" + query_str
        out = []
        h._send = lambda code, obj, *a, **k: out.append((code, obj))
        h._sent = False
        m.Handler._route_inner(h, "DELETE")
        return out[-1]

    code_bad, body_bad = call_del("username=Komal", "wrong-token")
    assert code_bad == 403 and all(os.path.isfile(os.path.join(av_dir, "komal." + e)) for e in ("png", "jpg", "webp"))

    # Set custom avatar URL first so DELETE has something to restore
    m._set_profile_avatar_url("Komal", "https://aiostreams.mysweetpea.cc/member-avatars/komal.png?v=xyz")
    code_ok, body_ok = call_del("username=komal", "unit-test-admin")
    assert code_ok == 200 and body_ok.get("ok") is True and body_ok.get("removed") == 3, (code_ok, body_ok)
    assert all(not os.path.isfile(os.path.join(av_dir, "komal." + e)) for e in ("png", "jpg", "webp"))
    assert os.path.isfile(sentinel), "unrelated member avatar was deleted"
    assert fake_ud["profiles"][2]["avatar"] == "https://aiostreams.mysweetpea.cc/avatars/komal.png", fake_ud["profiles"][2]["avatar"]

    outside_p = os.path.join(os.path.dirname(av_dir), "outside.png")
    open(outside_p, "wb").write(b"outside")
    call_del("username=..%2foutside", "unit-test-admin")
    assert os.path.isfile(outside_p), "path traversal escaped avatars dir"
    print("ok  DELETE /Admin/Avatar: auth-gated, removes file + restores profile.avatar, blocks traversal")
finally:
    m._aios_config_request = orig_cfg_req


print("PASS persona storage")
