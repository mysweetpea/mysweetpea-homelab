#!/usr/bin/env python3
"""Regression assertions for aios_enrich, aiostreams-resume-filter, aiostreams-genre-filter."""
import importlib.util
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aios_enrich


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(os.path.dirname(__file__), filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


resume = _load("resume_filter", "aiostreams-resume-filter.py")
genre = _load("genre_filter", "aiostreams-genre-filter.py")


# 1. aios_enrich: case-insensitive Fields, no error cache poisoning, no cache aliasing, placeholder filtering
def test_aios_enrich():
    assert aios_enrich._wanted("/Items?fields=overview,genres,datecreated") == {
        "overview", "genres", "datecreated"
    }

    calls = []
    orig_up = aios_enrich.upstream_json
    try:
        # 1a. Upstream failure (None) must NOT poison MISS_TTL cache
        aios_enrich._cache.clear()
        aios_enrich.upstream_json = lambda p, a, timeout=20: (calls.append(p), None)[1]
        pay = {"Items": [{"Id": "m1"}]}
        assert aios_enrich.hydrate_list(pay, "/Items?fields=Overview,Genres,DateCreated,ProviderIds", "Tok") is False
        assert "m1" not in aios_enrich._cache

        # 1b. Placeholders filtered; returned list deep-copied so caller mutation cannot corrupt _cache
        aios_enrich.upstream_json = lambda p, a, timeout=20: {
            "Items": [{
                "Id": "m1",
                "Overview": "Real plot",
                "Genres": ["Sci-Fi"],
                "DateCreated": "2020-01-01T00:00:00.0000000Z",  # placeholder -> must NOT be stored
                "ProviderIds": "corrupt-non-dict",              # must NOT crash merge
            }]
        }
        assert aios_enrich.hydrate_list(pay, "/Items?fields=Overview,Genres,DateCreated,ProviderIds", "Tok") is True
        assert pay["Items"][0]["Overview"] == "Real plot"
        assert "DateCreated" not in pay["Items"][0]
        pay["Items"][0]["Genres"].append("MUTATED")
        pay2 = {"Items": [{"Id": "m1"}]}
        assert aios_enrich.hydrate_list(pay2, "/Items?fields=Genres", "Tok") is True
        assert pay2["Items"][0]["Genres"] == ["Sci-Fi"]
    finally:
        aios_enrich.upstream_json = orig_up

    # 1c. _trailer_map retains last good map on corrupt write instead of blanking + advancing mtime
    with tempfile.NamedTemporaryFile("w", delete=False) as tf:
        json.dump({"id1": "https://youtu.be/ok"}, tf)
        tpath = tf.name
    orig_path = aios_enrich.TRAILER_FIX_PATH
    try:
        aios_enrich.TRAILER_FIX_PATH = tpath
        aios_enrich._trailer.update({"mtime": None, "map": {}})
        assert aios_enrich._trailer_map() == {"id1": "https://youtu.be/ok"}
        with open(tpath, "w") as fh:
            fh.write("{corrupt")
        assert aios_enrich._trailer_map() == {"id1": "https://youtu.be/ok"}
    finally:
        aios_enrich.TRAILER_FIX_PATH = orig_path
        aios_enrich._trailer.update({"mtime": None, "map": {}})
        os.unlink(tpath)


# 2. aiostreams-resume-filter: Limit over-fetch + slice, auth fallback, dedupe empty/unhashable/namespace
def test_resume_filter():
    # 2a. Over-fetch when StartIndex==0 and small Limit; skip when StartIndex>0
    up, lim = resume._overfetch_path("/jellyfin/UserItems/Resume?Limit=5&StartIndex=0&Fields=Overview")
    assert lim == 5 and "Limit=25" in up
    up2, lim2 = resume._overfetch_path("/jellyfin/UserItems/Resume?Limit=5&StartIndex=5")
    assert lim2 is None and up2.endswith("StartIndex=5")

    # 2b. _filter slices deduped items to orig_limit
    raw = json.dumps({"Items": [
        {"Type": "Episode", "Id": "a1", "SeriesId": "S1"},
        {"Type": "Episode", "Id": "a2", "SeriesId": "S1"},
        {"Type": "Movie", "Id": "m1"},
        {"Type": "Movie", "Id": "m2"},
    ], "TotalRecordCount": 4}).encode()
    out, ch = resume._filter(raw, limit=2)
    assert ch and [i["Id"] for i in json.loads(out)["Items"]] == ["a1", "m1"]

    # 2c. Empty Ids are not collapsed together; unhashable Ids do not crash _dedupe
    edge = [
        {"Type": "Movie", "Id": ""},
        {"Type": "Movie", "Id": ""},
        {"Type": "Episode", "Id": ["bad"], "SeriesId": {"bad": 1}},
        {"Type": "Series", "Id": "S1"},
        {"Type": "Episode", "Id": "e1", "SeriesId": "S1"},
    ]
    assert len(resume._dedupe(edge)) == 5

    # 2c2. Played episodes with residual progress are dropped; unplayed resume entries stay
    played = [
        {"Type": "Episode", "Id": "old", "SeriesId": "S1", "UserData": {"Played": True, "PlaybackPositionTicks": 10}},
        {"Type": "Episode", "Id": "next", "SeriesId": "S1", "UserData": {"Played": False, "PlaybackPositionTicks": 0}},
    ]
    assert [i["Id"] for i in resume._dedupe(played)] == ["next"]

    # 2d. Auth extraction supports X-Emby-Token and ?ApiKey=, rejects header injection
    assert resume._extract_auth({"X-Emby-Token": "abc"}, "/x") == 'MediaBrowser Token="abc"'
    assert resume._extract_auth({}, "/x?api_key=xyz") == 'MediaBrowser Token="xyz"'
    assert resume._extract_auth({}, '/x?ApiKey=bad"\r\nX:1') == ""


# 3. aiostreams-genre-filter: case-insensitive ParentId, no 6h error caching, missing-gid top-up
def test_genre_filter():
    # 3a. Case-insensitive ParentId + empty ParentId
    assert genre._has_parent_id("/jellyfin/Genres?parentId=lib1") is True
    assert genre._has_parent_id("/jellyfin/Genres?PARENTID=lib1") is True
    assert genre._has_parent_id("/jellyfin/Genres?ParentId=") is False
    assert genre._has_parent_id("/jellyfin/Genres") is False

    # 3b. Unicode digits not treated as years; non-dict items don't crash _clean_genres
    assert genre._is_year("2024") and not genre._is_year("²²²²")
    assert [i["Name"] for i in genre._clean_genres(["junk", {"Name": "Drama"}], True, frozenset())] == ["Drama"]

    # 3c. Failed /UserViews must NOT cache empty set for 6h; failed count probe must NOT poison 6h cache
    orig_up = genre._upstream
    try:
        genre._cache.clear()
        genre._counts.clear()
        genre._me.clear()

        def fail_views(path, hdrs, timeout=20):
            assert "If-None-Match" not in hdrs  # internal sub-requests strip client validators
            if path.endswith("Users/Me"):
                return 200, json.dumps({"Id": "u-1"}).encode()
            return 503, b""

        genre._upstream = fail_views
        hdrs = {"Authorization": "MediaBrowser Token=\"t1\"", "If-None-Match": '"etag"'}
        assert genre._excluded_names(hdrs, "/jellyfin/Genres") == frozenset()
        assert len(genre._cache) == 0  # 503 not cached

        # Count probe: g1 succeeds (count 7), g2 fails (500 -> floor 1, NOT cached as 6h)
        def partial_counts(path, hdrs, timeout=20):
            if path.endswith("Users/Me"):
                return 200, json.dumps({"Id": "u-1"}).encode()
            if "GenreIds=g1" in path:
                return 200, json.dumps({"TotalRecordCount": 7}).encode()
            return 500, b""

        genre._upstream = partial_counts
        res = genre._genre_counts([{"Id": "g1"}, {"Id": "g2"}], hdrs, "/jellyfin/Genres")
        assert res == {"g1": 7, "g2": 1}
        cached_entry = genre._counts[("/jellyfin/", "u1")]
        assert cached_entry["ttl"] == genre.PARTIAL_TTL
        assert cached_entry["map"] == {"g1": 7}  # failed g2 excluded from cache -> retried next call
    finally:
        genre._upstream = orig_up


if __name__ == "__main__":
    test_aios_enrich()
    test_resume_filter()
    test_genre_filter()
    print("all sidecar checks OK")

