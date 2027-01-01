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
_REAL_MAKE_AVATAR_PNG = m.make_avatar_png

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

orig_real_av_dir = m.CFG.get("avatar_dir")
orig_real_av_base = m.CFG.get("avatar_base")
old_av_dir = m.CFG.get("avatar_dir")
old_av_base = m.CFG.get("avatar_base")
test_def_dir = os.path.join(m.DATA_DIR, "test-default-av")
os.makedirs(test_def_dir, exist_ok=True)
for s in ("komal", "sweetpea"):
    open(os.path.join(test_def_dir, s + ".png"), "wb").write(b"default-" + s.encode())
m.CFG["avatar_dir"] = test_def_dir
m.CFG["avatar_base"] = "https://aiostreams.mysweetpea.cc/avatars"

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
    orig_saved = open(os.path.join(m.DATA_DIR, "avatars-meta", "sweetpea.url")).read()
    assert orig_saved == "https://aiostreams.mysweetpea.cc/avatars/sweetpea.png", orig_saved

    ok2, err2 = m._set_profile_avatar_url("faraz", "https://aiostreams.mysweetpea.cc/member-avatars/faraz.jpg?v=def456")
    assert ok2 and open(os.path.join(m.DATA_DIR, "avatars-meta", "sweetpea.url")).read() == orig_saved
    ok3, err3 = m._set_profile_avatar_url("faraz", None)
    assert ok3 and fake_ud["profiles"][1]["avatar"] == orig_saved
    assert not os.path.exists(os.path.join(m.DATA_DIR, "avatars-meta", "sweetpea.url"))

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



# --- default identicon guarantee: unique per persona, restored even without meta / missing PNG ---
orig_make_av = m.make_avatar_png
m.make_avatar_png = _REAL_MAKE_AVATAR_PNG
m._aios_config_request = fake_cfg_req
try:
    fake_ud["profiles"].append({"id": "brandnew", "name": "BrandNew", "avatar": None})
    ok_a, err_a = m._set_profile_avatar_url("BrandNew", None)
    assert ok_a and err_a is None, (ok_a, err_a)
    pa = next(p for p in fake_ud["profiles"] if p.get("id") == "brandnew")["avatar"]
    assert pa == "https://aiostreams.mysweetpea.cc/avatars/brandnew.png", pa
    # make_avatar_png wrote a real PNG in our temp avatar_dir
    assert os.path.isfile(os.path.join(test_def_dir, "brandnew.png")), "default PNG file not generated"

    # Each persona's default URL is unique
    ok_b, _ = m._set_profile_avatar_url("Komal", None)
    pb = next(p for p in fake_ud["profiles"] if p.get("id") == "komal")["avatar"]
    assert pb != pa and pb == "https://aiostreams.mysweetpea.cc/avatars/komal.png"

    # Custom upload -> remove custom with meta missing AND default PNG missing -> regenerates default
    m._set_profile_avatar_url("BrandNew", "https://aiostreams.mysweetpea.cc/member-avatars/brandnew.jpg?v=1")
    os.remove(os.path.join(test_def_dir, "brandnew.png"))
    mp_b = os.path.join(m.DATA_DIR, "avatars-meta", "brandnew.url")
    if os.path.exists(mp_b):
        os.remove(mp_b)
    ok_c, err_c = m._set_profile_avatar_url("BrandNew", None)
    assert ok_c, err_c
    assert os.path.isfile(os.path.join(test_def_dir, "brandnew.png")), "missing default PNG not regenerated"
    assert next(p for p in fake_ud["profiles"] if p.get("id") == "brandnew")["avatar"] == pa

    # Rename-safe meta lookup: save meta under id (brandnew), rename persona display name, restore by new name
    m._set_profile_avatar_url("BrandNew", "https://aiostreams.mysweetpea.cc/member-avatars/brandnew2.jpg?v=2")
    next(p for p in fake_ud["profiles"] if p.get("id") == "brandnew")["name"] = "BrandNewRenamed"
    ok_r, err_r = m._set_profile_avatar_url("BrandNewRenamed", None)
    assert ok_r and next(p for p in fake_ud["profiles"] if p.get("id") == "brandnew")["avatar"] == pa, (ok_r, err_r)

    # remove_avatar cleans default PNG + custom files + meta
    open(os.path.join(m.DATA_DIR, "avatars", "brandnew.jpg"), "wb").write(b"custom")
    open(os.path.join(m.DATA_DIR, "avatars-meta", "brandnew.url"), "w").write("old")
    m.remove_avatar("brandnew", "BrandNew")
    assert not os.path.exists(os.path.join(test_def_dir, "brandnew.png"))
    assert not os.path.exists(os.path.join(m.DATA_DIR, "avatars", "brandnew.jpg"))
    assert not os.path.exists(os.path.join(m.DATA_DIR, "avatars-meta", "brandnew.url"))
    print("ok  default identicon guarantee: unique per persona, regenerated if missing, rename-safe, cleaned on removal")
finally:
    m.CFG["avatar_dir"] = orig_real_av_dir
    m.CFG["avatar_base"] = orig_real_av_base
    m._aios_config_request = orig_cfg_req
    m.make_avatar_png = orig_make_av

# --- Similar+ v6 + redaction + in-memory mdblist cache ---
assert m._redact_secrets("err https://api.themoviedb.org/3/tv/1?api_key=SECRET123&page=1") == \
    "err https://api.themoviedb.org/3/tv/1?api_key=***&page=1"
assert m._redact_secrets("err https://api.mdblist.com/tmdb/movie/1/?apikey=MDB999") == \
    "err https://api.mdblist.com/tmdb/movie/1/?apikey=***"
assert m._sim_quality_bonus({"vote_average": 8.5, "vote_count": 2000}) > \
    m._sim_quality_bonus({"vote_average": 5.5, "vote_count": 50})

orig_http_get = m._http_get_json
orig_tmdb_key = m.tmdb_key
try:
    m.tmdb_key = lambda: "test-key"
    m._SIM_CACHE.clear()
    seen_discover_urls = []

    def fake_get_ja_live(url, hdrs, timeout=8):
        if "/Users/" in url:
            return {"Type": "Movie", "ServerId": "s1", "ProviderIds": {"Tmdb": "346"}}
        if "/movie/346?" in url:
            # Seven Samurai: Japanese live-action (Action=28, Drama=18; NOT Animation=16)
            return {"genres": [{"id": 28}, {"id": 18}], "keywords": {"keywords": []},
                    "production_companies": [], "original_language": "ja"}
        if "/movie/346/recommendations" in url:
            return {"results": [{"id": 1001, "title": "Yojimbo", "original_language": "ja",
                                 "genre_ids": [28, 18], "vote_count": 900, "vote_average": 8.1, "popularity": 40}]}
        if "/movie/346/similar" in url:
            return {"results": []}
        if "/discover/movie?" in url:
            seen_discover_urls.append(url)
            return {"results": [{"id": 1002, "title": "Harakiri", "original_language": "ja",
                                 "genre_ids": [28, 18], "vote_count": 800, "vote_average": 8.4, "popularity": 50}],
                    "total_pages": 1}
        return {"production_companies": [], "keywords": {"keywords": []}}

    m._http_get_json = fake_get_ja_live
    payload, err = m.similar_plus('MediaBrowser Token="t"', {"id": "u1"}, "item-seven-samurai")
    assert err is None and payload and len(payload["Items"]) == 2, (payload, err)
    assert seen_discover_urls and "with_genres=16" not in seen_discover_urls[0], seen_discover_urls
    assert "with_genres=18%7C28" in seen_discover_urls[0], seen_discover_urls
    # Recs outrank discover fill even when discover fill has higher popularity
    assert payload["Items"][0]["Name"] == "Yojimbo", payload["Items"]

    # Empty seed_genres (detail fetch failed) must fall back to vote-gate only on /similar
    m._SIM_CACHE.clear()

    def fake_get_no_seed_genres(url, hdrs, timeout=8):
        if "/Users/" in url:
            return {"Type": "Movie", "ServerId": "s1", "ProviderIds": {"Tmdb": "500"}}
        if "/movie/500?" in url:
            raise RuntimeError("transient seed detail outage")
        if "/movie/500/recommendations" in url:
            return {"results": []}
        if "/movie/500/similar" in url:
            return {"results": [
                {"id": 2001, "title": "Good Similar", "genre_ids": [18], "vote_count": 120, "vote_average": 7.5},
                {"id": 2002, "title": "Low Vote Junk", "genre_ids": [18], "vote_count": 5, "vote_average": 8.0},
            ]}
        return {}

    m._http_get_json = fake_get_no_seed_genres
    payload2, err2 = m.similar_plus('MediaBrowser Token="t"', {"id": "u1"}, "item-no-genres")
    assert err2 is None and [i["Name"] for i in payload2["Items"]] == ["Good Similar"], (payload2, err2)

    # In-memory mdblist cache avoids disk re-read on hit and redacts errors
    md_calls = [0]

    def fake_mdblist(url, hdrs, timeout=15):
        md_calls[0] += 1
        return {"ratings": [{"source": "imdb", "value": 8.2}]}

    m._http_get_json = fake_mdblist
    r1, e1 = m.mdblist_ratings("movie", "999", "SECRET_MDB")
    r2, e2 = m.mdblist_ratings("movie", "999", "SECRET_MDB")
    assert e1 is None and e2 is None and r1 == r2 and md_calls[0] == 1, (r1, r2, md_calls)
    print("ok  similar_plus v6 (ja live-action, empty-genre fallback, rec priority), redaction, mdblist mem cache")
finally:
    m._http_get_json = orig_http_get
    m.tmdb_key = orig_tmdb_key
    m._SIM_CACHE.clear()

print("PASS persona storage")
