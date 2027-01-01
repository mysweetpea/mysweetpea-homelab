#!/usr/bin/env python3
"""Build moonbase-lite defaults.json (fleet DUS) from a Moonfin user settings file.

Keeps the 'global' scope, strips per-user API keys, filters home rows to
media-server-backed types, pins the theme.
usage: seed-defaults.py <settings.json> <out.json> [--theme ID] [--keep t1,t2]
"""
import argparse, json, os, tempfile

STRIP = ("seerrApiKey", "tmdbApiKey", "mdblistApiKey")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("out")
    ap.add_argument("--theme", default="mysweetpea_obsidian")
    ap.add_argument("--keep", default="resume,nextup,sinceyouwatched1,sinceyouwatched2,sinceyouwatched3,sinceyouwatched4,sinceyouwatched5,rewatch,favoritemovies,favoriteseries,favoriteepisodes,playlists,genres,latestmedia,collections,smalllibrarytiles")
    a = ap.parse_args()
    with open(a.src, "r", encoding="utf-8") as fh:
        doc = json.load(fh)
    g = dict(doc.get("global") or {})
    for k in STRIP:
        g.pop(k, None)
    keep = [t.strip() for t in a.keep.split(",") if t.strip()]
    hs = g.get("homeSections")
    if isinstance(hs, list):
        # keep-list order wins; order numbers normalize to 1..N (client sorts ascending).
        by_type = {h.get("type"): h for h in hs if isinstance(h, dict)}
        out = []
        for i, t in enumerate(keep):
            h = dict(by_type.get(t) or {"kind": "builtin", "type": t})
            h["enabled"] = True
            h["order"] = i + 1
            out.append(h)
        g["homeSections"] = out
    if a.theme:
        g["customThemeId"] = a.theme
        g["visualTheme"] = "custom"
    # Media bar walks these catalogs one-by-one on every load; all 33 = ~8s of
    # serial fetches. Point it at five hero-worthy catalogs instead (~1.3s).
    # View ids are stable hashes of (catalog id, type) from the manifest.
    # The media bar pools ~40 newest titles from each of these catalogs, filters,
    # then shows a random cut. Keep this list high-signal (Netflix Top 10 = the
    # actual current Netflix chart; Trending/Popular = broad buzz; Netflix = curated).
    # Must be a JSON LIST (client applies strictly typed values; a CSV string is
    # silently skipped). 7 catalogs, updated 2026-10-14.
    if "mediaBarLibraryIds" in g:
        g["mediaBarLibraryIds"] = [
            "a2b3d475a9842e952002bbf66ada706f",  # Trending Movies
            "a26d1a33e2d56da6265981f9d902a374",  # Trending Shows
            "a2170aa89ada673e50b5011031296a24",  # Popular Movies
            "a20e1577e1543cd8707bba16912f48a4",  # Popular Shows
            "a2fca148f4525d35f81852b6596eae85",  # Netflix Movies
            "a281c33fb3bb152e71a5d1442b634258",  # Netflix Top 10 Movies (Global)
            "a2606deb6bee40c4b9566cf4edf03a96",  # Netflix Top 10 Shows (Global)
        ]
    # Keep broadcast junk out of the hero carousel.
    if "mediaBarExcludedGenres" in g:
        g["mediaBarExcludedGenres"] = ["Reality", "Talk Show", "Game Show", "Soap"]
    # Compact icon-only top navbar (client stock default; labels expand on demand).
    g["navbarAlwaysExpanded"] = False
    # One "Recently Added <catalog>" home row per library (Netflix/Hulu/... rows),
    # instead of merging them into single Movies/TV rows (owner request 2026-10-14).
    g["mergeRecentRowsByType"] = False
    # No Moonbase plugin on the AIOStreams side: keep Seerr surfaces dark.
    g["seerrEnabled"] = False
    g["jellyseerrEnabled"] = False
    g["displaySeerrRows"] = False
    # Owner fleet policy, 2026-10-14 (mirror of moonbase_lite.py PINS — keep in
    # sync): episode rows show a frame from that episode, recommendations from
    # the server, CW row landscape-thumb so the stills actually render.
    g["homeImageUseSeriesImage"] = False
    g["homeImageTypeContinueWatching"] = "thumb"
    g["sinceYouWatchedSource"] = "server"
    g["recommendationSystemSource"] = "server"
    g["mediaBarMode"] = "moonfin"
    g["displayPlaylistsRows"] = True
    g["displayGenresRows"] = True
    out_dir = os.path.dirname(os.path.abspath(a.out)) or "."
    fd, tmp = tempfile.mkstemp(dir=out_dir, prefix=".defaults-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(g, fh, ensure_ascii=False, separators=(",", ":"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, a.out)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    print(f"wrote {a.out}: {len(g)} fields, "
          f"{len(g.get('homeSections', []))} home rows, theme={g.get('customThemeId')}")


if __name__ == "__main__":
    main()
