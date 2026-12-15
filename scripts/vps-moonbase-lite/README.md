# moonbase-lite

Moonfin `/Moonfin/*` shim for media servers that run **AIOStreams** instead of
Jellyfin + the Moonbase plugin. One stdlib Python file, loopback-only, fronted
by nginx (`upstream moonbase_lite { 127.0.0.1:3002; 127.0.0.1:3000 backup; }` —
the backup makes it fail silent to the old 404 behaviour when the shim is down).

Serves: Ping, Defaults, Settings (scoped, Resolved, Profile push, delete,
Admin/PushDefaults, SSE Stream), Messages (read + audience filter), MDBList
ratings (proxy + cache), Themes (list/serve/upload), Notification prefs, web
stubs. Everything else 404s — clients degrade gracefully (same as no plugin).

## Files
- `moonbase_lite.py` — the service (deploy to `/opt/moonbase-lite/`)
- `config.example.json` → `config.json` (mdblist server key lives here, chmod 600)
- `seed-defaults.py` — builds `data/defaults.json` (fleet defaults) from a
  Moonfin settings export: keeps the `global` scope, strips API keys, filters
  home rows to `resume,latestmedia`, pins the theme
- `themes/` — theme JSONs served to clients (incl. `mysweetpea_obsidian`)
- `moonbase-lite.service`, `nginx-moonbase-lite-proxy.snippet.conf`
- `test-moonbase-lite.sh` — smoke matrix (needs `TOKEN` = a real device token)

## Ops
```bash
sudo -S -p '' systemctl restart moonbase-lite && journalctl -u moonbase-lite -n 20
sudo -S -p '' nginx -t && sudo -S -p '' systemctl reload nginx
python3 seed-defaults.py settings.json data/defaults.json --theme mysweetpea_obsidian
sudo -S -p '' systemctl restart moonbase-lite   # after defaults.json change (no restart needed for themes/users)
```
Data: `/opt/moonbase-lite/data/{defaults.json,users/,themes/,messages.json,notifications/,mdblist-cache.json}`

## Family personas (rollout)
Personas live in the AIOStreams user config — **`profiles` at the top level on
v2.39+**, `jellyfin.personas` on v2.38 and earlier (`{id, name, avatar?,
history, hidden?, address?, lock}` — `lock` IS the PIN, 6+ digits; the server
bcrypt-hashes it on write, so the plaintext only ever lives in `pins.json`).
`_persona_list()` reads both keys and writes back the one the running server
owns, because a PUT at the wrong key answers 200 and is silently dropped — that
is how the v2.39 bump made the dashboard mint a fresh PIN on every page load.
Instance setting `jellyfin.pinSignIn=true` is enabled, so members sign in with
their name + PIN (5 wrong tries = 15 min lockout); PINs must be 6+ digits.
Vendor note: pin-only sign-in on a *public* instance leans on the unguessable
config/address URLs — keep PINs long.

**`pins.json` is the durable record and must never be rotated by a schema
change.** `aios_persona_op` reuses `pins_lookup(pid)` before minting, so a
persona hidden by a future version is re-created with the PIN the household
already wrote down. `test-persona-storage.py` guards both rules.

## Known v1 limits
- Admin checks (PushDefaults, Admin/Themes) are best-effort: treat any valid
  device token as admin (household-trust model). Tighten if the server ever
  goes multi-tenant.
- Messages are read-only from the file `data/messages.json`; no write API.
- Seerr / Calendars / TMDb enrichment deliberately not ported (not needed on
  a catalog server; catalogs are curated in AIOStreams itself).

## Provisioning bridge (Authentik account creation -> media persona)
`POST /Moonfin/Admin/Provision` (header `X-Admin-Token: <config.admin_token>`), body
`{username, name, tier?, pin?, remove?}`:
- creates persona `{id: slug(username), name, history: own, lock: pin}` via the
  AIOStreams config API (creds in config.json: `config_uuid`, `config_password`);
  server bcrypt-hashes the PIN; returns `{success, persona, pin}` (pin once).
- idempotent (`exists: true` on repeat), `remove: true` deletes; `tier` gated by
  `config.provision_tiers` (default `["sweetpea"]`; other tiers get `skipped`).
- one automatic retry on HTTP 429 (AIOStreams write burst limiter).

Wired into n8n **Invite Code Redemption** (workflow 7MAu6rokN81F31kH): after
Set Password it calls this endpoint and the Welcome Email gains a "Your media
PIN" block (hidden when empty). Members sign in with their name + PIN on the
picker address; wrong PIN = 401; 5 wrong = 15 min lockout.

## OIDC SSO — removed (owner decision, Oct 13 2026)
Wired then removed: the AIOStreams dashboard is operator-only and the owner
prefers the local password there; members cannot use OIDC anyway (headless
clients) — their pairing is the provisioning bridge above. Env lines stripped
+ authentik provider/application/scope-mapping deleted, verified
(`/api/v1/auth/oidc/start` -> `login?error=oidc_disabled`). To restore: create
an authentik OAuth2 provider (redirect `https://aiostreams.mysweetpea.cc/api/v1/auth/oidc/callback`,
scopes incl. `groups` + a custom groups scope mapping), set the
`AIOSTREAMS_OIDC_*` env vars, recreate the container.

## Client-compat stubs + SSE cadence (added 2026-10-14)
- Stub endpoints (answer the Moonbase plugin's own "feature off" shapes, so Moonfin
  stops logging 404s / probe loops on a server that has no such features):
  `GET Games/Libraries` -> `[]`; `GET Seerr/Status` -> `{enabled:false,authenticated:false,url:null}`;
  `GET Seerr/Config` -> `{enabled:false,url:null,displayName:"Seerr",variant:"seerr",userEnabled:true}`;
  `GET AnimeMarkers/Items` -> `{enabled:false,items:{}}`; `GET AnimeMarkers/Series` -> `{enabled:false,matched:false,episodes:{},seasons:{}}`.
  Feature-OFF answers, not implementations (no Seerr/requests on this server by owner decision).
- `Settings/Stream` (SSE) holds ~22s then closes CLEANLY; clients reconnect (same cadence
  the Moonbase plugin produces on Jellyfin). Never hold it open indefinitely: the Moonfin
  web build (2.7.0) cannot read past its 30s receiveTimeout -> client error loops.

## Fleet home rows (2026-10-14)
Shim defaults enable 12 home rows (client sorts ascending by .order):
1 resume, 2 nextup, 3-5 sinceyouwatched1-3, 6 rewatch, 7 genres, 8 latestmedia,
9 collections, 10 favoritemovies, 11 favoriteepisodes, 12 playlists.
Inside the latestmedia section the rows follow catalogModifications order:
Trending/Popular first, then streaming services (popularity order), then
Collections/Marvel last (updated 2026-10-14 round 3).
`navbarAlwaysExpanded=false` (compact icon-only navbar; stock client default).
JF-parity rows impossible on this server (plugin-backed): seerr_*, radarr/sonarr_calendar, imdb_*, tmdb_*.

## Per-catalog rows + search fan-out trim (2026-10-14)
- `mergeRecentRowsByType=false` pinned in fleet defaults + the user override (Resolved verified):
  the client renders one "Recently Added <catalog>" row per library instead of merging them
  into single Movies/TV rows. This is what makes the streaming-service rows (Netflix, Hulu,
  Crunchyroll, HBO Max, ...) visible on the home page. Flip back to `true` to collapse them.
- AIOStreams search fan-out trim (server-side; lives in the config's catalogModifications, not
  here): 34 catalogs got `disableSearch: true` — all streaming-catalogs entries, Marvel,
  collections, AniList and tmdb year/language. Cold full search dropped ~13s -> ~1s; the app's
  8s request timeout was killing the first search of every new term. Searchable set kept:
  `[tmdb.search movie, tmdb.search series, collections search]`. Pre-change config backup:
  `/tmp/aios-ud-current-copy.json` on the VPS; patched copy `/tmp/aios-ud-patched.json`.
- Do not disable search on the tmdb.search catalogs — they ARE the search sources.

## Next-episode badge: /Moonfin/Tmdb/NextEpisode (2026-10-14)
- Client feature: series pages show a "Next: Today/Tomorrow/<weekday>/<Mon D> (S2:E1)"
  badge when the series item has `ProviderIds.Tmdb` (AIOStreams items do) and the
  endpoint answers. The endpoint was unimplemented here, so the badge never appeared.
- Implemented in moonbase_lite.py: GET `/Moonfin/Tmdb/NextEpisode?tmdbId=` → mirrors the
  Moonbase plugin's TmdbNextEpisodeResponse: `{success, airDate, seasonNumber,
  episodeNumber, name}` (from TMDB `next_episode_to_air`), 6h in-memory cache,
  token-gated, reachable via root + mount routes.
- TMDB key lookup order (per request, no restart): `/opt/moonbase-lite/tmdb.key`
  (ubuntu:ubuntu, 600) → caller's resolved synced `tmdbApiKey` → `config.json`'s
  `tmdb_key`. No key → `{"success": false, "error": "No TMDB API key configured on
  the server."}` (client shows no badge; harmless).
- `detailMetadataOrderDesktop/Mobile/Tv` pinned in defaults.json with
  `upcomingEpisodeDate` first (client only renders the badge if it's in that order):
  `upcomingEpisodeDate,year,parentalRating,runtimeAndSeasons,status,genres`.
- `Tmdb/EpisodeRating` is WIRED (2026-10-15): per-episode `vote_average` from TMDB,
  response mirrors the Moonbase plugin exactly (`success, voteAverage, voteCount, name,
  airDate, seasonNumber, episodeNumber, stillPath`), 6h in-memory cache. Client reads
  only `voteAverage`. `SeasonRatings` stays unwired (zero call demand recorded).
- `Tmdb/ProductionCompanies` + `Tmdb/StudioImage/{id}` are WIRED (2026-10-15 night):
  companies + TV networks ride one list (`{id, name, hasLogo}`; networks use NEGATIVE
  ids — C# `NetworkCacheId => -id`). `hasLogo` is optimistic (logo_path present, not a
  download check). StudioImage resolves the logo via TMDB `/company|network/{id}/images`
  (png-only, language-neutral first, w500), served `image/png` w/ immutable cache;
  in-memory logo dict (restart = refetch once per company). `_caller` now also accepts
  `?ApiKey=` / `?api_key=` query tokens — image widgets cannot set headers.
- `Notifications/Register` (POST/DELETE) is an accepted no-op: the client only checks
  the HTTP status and this stack has no push delivery path (in-app Messages is the
  channel). Kills the retry queue that produced ~41 404s/day.

## Media bar pool (2026-10-14)
- `mediaBarLibraryIds` = 7 catalogs as a JSON LIST: Trending M/S, Popular M/S,
  Netflix Movies, Netflix Top 10 Movies/Shows (Global). `mediaBarExcludedGenres` =
  Reality / Talk Show / Game Show / Soap. Both are SyncedFields — edit in defaults +
  user files (seed-defaults.py pins them).
- Client mechanics: pools ~40 newest per catalog (SERIAL fetches, ~0.3s each — keep the
  list ≤7), filters (backdrop required, no BoxSets, genre filter, parental), shuffles,
  shows `mediaBarItemCount` (10) slides; fresh random cut every app launch.

## 2026-10-15 — Since-you-watched rows 4/5 fleet-wide
- `sinceYouWatchedNumRows=5` + `sinceYouWatched4/5Enabled` + the full 67-entry row list are now **PINS** entries (merged last = push-proof; devices re-push their own homeSections which otherwise shadow defaults.json). Row list source of truth: `moonbase_lite.py` PINS.
- `seed-defaults.py --keep` updated to keep `sinceyouwatched4,sinceyouwatched5`.

## 2026-10-15 — Similar+ (60-item Similar tab + "Because you watched" seeds)
- nginx: `~ "^/jellyfin/(?:[^/]+/){0,2}Items/[0-9a-fA-F]{32}/Similar$"` →
  shim `/SimilarPlus/<id>`, fail-open two ways: shim 5xx/down → `@similar_stock`
  relays the stock endpoint; no-tmdb/unknown items → the handler relays itself.
  The client calls it bare (no `/Users`) for BOTH the detail Similar tab and the
  since-you-watched rows — one interceptor covers both.
- Handler: resolves the item via the caller's token, uses its Tmdb provider id
  (episodes → their series — stock returns empty for episodes), merges TMDB
  recommendations+similar pages 1-2, dedupes, caps at 60, mints deterministic
  AIOStreams item ids (`a1 + 1201|2202 + 000000 + %06x(tmdb) + ffffffff000000`,
  live-verified — minted items resolve as full items incl. images) and serves a
  Jellyfin QueryResult. 24h in-memory cache. ponytail: minted entries carry
  static unplayed UserData.
- Smoke suite now 18 asserts (incl. SimilarPlus direct + episode→series fallback).

## 2026-10-15 late: recommendationSystemSource pinned to server
- PINS += `recommendationSystemSource: "server"` (enum local|server|online; client default = local).
- Detail-page Similar fork: server -> `/Items/{id}/Similar` (shim Similar+, 60 items); local -> client-side genre/people algorithm hard-capped at 20 (the queries seen in client logs); online -> TMDB (needs Seerr; dormant). Episodes always use /Similar.
- Mirrored into data/defaults.json, all four user-file scopes (global/desktop/mobile/tv), and seed-defaults.py. Devices adopt at app boot (~5s in); the user's own Settings toggle snaps back on next boot by design.

## 2026-10-15 late: persona PIN persistence (media-warmer support)
- `POST /Moonfin/Admin/Provision` now persists `data/pins.json` (0600): `{slug: {name, pin}}` -
  written on create (server-generated or supplied pin), removed on remove. Failure to persist
  never fails provisioning.
- Why: the media server scopes UserData by TOKEN (not by the uid in the path). The media warmer
  pre-warms each persona with its OWN token (login with this stored PIN); using any other
  account's token would bake the wrong progress into that persona's cache entries.
- A missing entry = persona not pre-warmed (graceful skip, logged by the warmer). If a member
  changes their PIN in-app, the stored pin goes stale and the warmer logs a skip for that user -
  refresh by re-provisioning the persona.

## 2026-10-15 late: Similar+ v2 - recommendations kept, similar tail hard-gated
- Symptom: "some of the media shown in Similar/recommendation lists do not really make
  sense." Measured across seeds: TMDB `recommendations` are solid (collaborative signal -
  genre-gating them would misfire: Slow Horses scores 1/2 genres for Reacher yet is a top
  rec); the noise is entirely the TMDB `similar` endpoint - for many seeds its head is
  0-20-vote foreign-drama junk (Tracker's similar head: The Demon Master 2 votes, Stock
  Price Crash 7, Reborn of The Rightful 0; One Piece: Umaru-chan-class fillers). Those
  filled positions 40-60 of every list.
- Fix (similar_plus): recommendations untouched; similar-source items are hard-gated -
  share >=2 of the seed's genres (>=1 when the seed has a single genre; empty set on
  genre-fetch failure -> vote-gate only) AND vote_count >= 30. Adult-flag items dropped;
  seed detail genres fetched once per uncached item (8s timeout, cached with the payload).
- E2E: Tracker 39 recs + 5 tight sims (tail now Sopranos/Dexter/Shark; junk gone), movie
  seed 48, episode>series seed 51; no fallback log lines. Edge has no proxy_cache on the
  Similar location - the shim restart flushes the 24h in-memory cache. Smoke asserts
  relaxed 40 -> 20 (18/18 pass).
- ponytail: fixed thresholds (`_SIM_MIN_VOTES=30`, sim_min_ov) - loosen if a whole genre
  class ever vanishes.

## 2026-10-15 late: Similar+ posters - minted image tags (fixes random blank posters)
- Symptom: some Similar-grid items showed NO poster (blank card), randomly per item; a few
  ids stayed blank while others recovered. Root cause: the app's image route resolves the
  echoed `tag` FIRST (`decodeImageTag` -> URL -> relay) and only falls back to a slow, flaky
  item-rebuild + metahub when the tag is invalid. Our minted entries shipped
  `ImageTags.Primary: "tmdb"` (a literal, not a tag) -> every poster depended on the rebuild
  path, which intermittently 404s per item (observed ut~0.005s; one id stayed 404 for hours
  while other ids in the same burst served fine). The edge armor turns the 404 into a
  68-byte transparent PNG -> invisible blank card (never cached; cs=MISS every time).
- Fix: mint real tags in the shim (`image_tag(poster_path)`) using the app's own codec
  (`packages/core/src/jellyfin/images.ts`): `tag = HMAC-SHA256(secret, "jellyfin-image:"+body)[:11] + body`,
  `body = "2" + b64url("w500" + poster_path)` ("2" = the image.tmdb.org host prefix). The app
  then relays the poster bytes directly, no rebuild. Items without a TMDB `poster_path` get
  NO Primary tag (client skips the fetch instead of hitting the armor).
- Provisioning: `SECRET_KEY` from `/opt/aiostreams/.env` is copied to
  `/opt/moonbase-lite/tag.key` (ubuntu:ubuntu 600) because the shim runs as ubuntu and the
  .env is root:600. **If the aios SECRET_KEY rotates, re-copy to tag.key and restart
  moonbase-lite** or tags silently stop validating (blanks return). One-liner in git history
  of this file; smoke now asserts tags != "tmdb".
- Verified: forged tag on the then-broken id -> 200 + real JPEG; after deploy all 46 items of
  a live list carry valid tags (0 missing / 0 stale) and all 5 target posters stream through
  the public lane (JPEG magic checked). Smoke: 19 asserts.

## 2026-10-16: Similar+ v3 - scored relevance (the "Spirited Away shows Barbie" fix)
- Symptom: the Similar tab for Spirited Away led with DVD-fluff (Barbie: A Fairy Secret,
  Sleeping Beauty, Hotel Transylvania, Twitches, Monster High). Data probe showed the junk
  came from the RECOMMENDATIONS feed (v2 left it untouched) and that v2's genre gate cannot
  help: inside Animation/Family/Fantasy everything shares all three genres by construction.
- Fix (similar_plus): relevance is SCORED, not gated. One parallel TMDB detail call per
  candidate (`append_to_response=keywords`, ThreadPoolExecutor(8), pool 80 = recs 40 + gated
  similars 40) adds keyword ids + production companies + collection id; score =
  same-studio 2.0 + same-collection 2.5 + 0.5 per shared keyword (cap 3) + same-language 0.5
  + 0.3 * genre-fit; rows sorted (score, popularity) desc, then capped at 60. The v2 genre
  gate stays for the similar tail. Total per fresh seed: ~85 TMDB calls, ~2s cold, 24h cache.
- Measured (Spirited Away, tmdb 129): head = Kiki's / Earwig / Boy and the Beast / Howl's /
  Totoro / Momo / Mary / Wonderland / Mononoke / Madoka (12/12 legit Ghibli+anime; was
  ~8/20 with junk at positions 3,6-8); Barbie/Twitches/Halloweentown sank past 13.
  Series seed -> anime lineup; Interstellar -> space/sci-fi lineup (Planet of the Apes,
  Mission to Mars, Project Hail Mary, Arrival...). Public lane (mount shape) identical.
- Minted-id trap: hand-assembling the deterministic id drops zeros (129 => a1120100...0081);
  ALWAYS mint via `moonbase_lite._mint_item_id(tmdb, "movie"|"series")`.
- Smoke: +`similarplus-relevance-ghibli` (>=3 Ghibli/anime picks in first 8, no
  Barbie/Monster High/Twitches/Hotel Transylvania in first 10). Needs `TOKEN=` env
  (`sudo env TOKEN=$TOKEN bash test-moonbase-lite.sh`).
- ponytail: weights are fixed constants; keyword hit-count caps at 3 so a generic
  keyword soup (Twitches k4) can't outrank studio/anime signals. If a class still nags,
  next lever = keyword rarity weighting (IDF via per-keyword discover counts).

## 2026-10-17: Similar+ v4 - anime language gate + discover fill (the still-junk fix)
- Symptom: v3 sank the junk but did not remove it - the tab still showed Sleeping Beauty /
  Hotel Transylvania / Epic / Tooth Fairy Tale / Barbie / Monster High at slots 13-48,
  because the Western animation/family tail scores 0.3-1.0 but carries huge popularity,
  and the anime candidate pool runs out at ~21.
- Fix (similar_plus, after the recs/similar collection loop): if seed original_language
  == "ja", keep ja candidates ONLY (drop, don't sink), then backfill with one TMDB
  discover call (with_original_language=ja, with_genres=16, sort popularity.desc,
  vote_count.gte=250, page 1) up to pool cap; fill items are scored by the same pass.
- Measured (Spirited Away 129, cold): 48 items (21 anime + 27 Western junk)
  -> 37 items, 100% ja/anime. Head: Kiki's / Earwig / Castle in the Sky / Boy and the
  Beast / Howl's / Mononoke; fill added Ponyo, The Boy and the Heron, Mugen Train,
  Your Name., Chainsaw Man Reze, Look Back, Perfect Blue, Akira.
- Smoke: similarplus-relevance-ghibli strengthened - junk names banned from the ENTIRE
  list (not just head), >=25 items, and a popular-anime fill title must be present.
- ponytail: gate is ja-only by design; extend the rule to other seed languages only if a
  non-anime class gets reported. Red Turtle-class ja-studio co-pros (en/fr language) are
  dropped by the gate - acceptable.

## Per-scope pins (2026-10-17)

`SCOPE_PINS` in `moonbase_lite.py` is merged AFTER the user file (device pushes
cannot undo it). Currently: `mobile` -> `navbarPosition=bottom` + `showGenresButton=true`.
Reason: the top nav pill is a horizontally scrolling row, so on a phone the Genres
button sat off-screen; the bottom bar fits Home/Search/Genres/Favorites/Settings
inline (client `maxInline = 5`). Desktop/tv scopes stay `top`.

## Per-member rows (2026-10-18)

`moonfin-for-you.py` (VPS `/root`, cron `20 7 * * *`) builds four rows from each
member's own watch state and writes:

```
data/users/rows-<sha1(uid)[:16]>.json    item lists per row id
data/users/<sha1(uid)[:16]>.json         homeSections splice (after favorites)
```

Row ids: `msp-foryou` (taste ranking), `msp-because` (neighbours of the latest
finish, named "Because You Watched <title>"), `msp-deepcuts` (good fit that the
rotation rows never surface), `msp-newforme` (recent releases in loved genres).

The shim resolves `_user_rows_doc(uid)` before the shared `rows.json`, so the
same playlist id returns a different list per member on every platform with no
client change. Members with no watch history, or personas without a PIN on
file, are skipped (their layout and the shared rows stay untouched).

Signals: played/resume/favorites -> genre + decade weights with a 180-day
half-life. Pool: the member's top-6 genre listings plus the rotation rows,
hydrated through `?Ids=` (list shapes drop `Genres`, batch shapes carry them).
No TMDB calls. `--selftest` covers scoring, row splitting, dedupe and splice.

The warmer prewarms `Similar+` for each member's NextUp/Resume top 10, so the
Similar tab opens at ~0.01s instead of a 1.5-4.3s TMDB compute.

### Quick Connect: Moonfin-Core in-app approver (2026-12-15)

Moonfin-Core (desktop/mobile) has its own Quick Connect UI:
- login screen Quick Connect (same 3-call contract as the TV), and
- an in-app "Quick Connect" approver dialog (user menu / bottom-nav hub) which
  posts `POST /QuickConnect/Authorize?code=<6 digits>&userId=<uid>` with the
  signed-in member's token and expects a bare JSON `true`.

The shim gained `/QuickConnect/Authorize` (authenticated, inside `_dispatch`):
looks the pending record up by code, resolves the approver persona via
`_qc_approver_name()` (token identity, `userId` param ignored), marks the record
approved and returns `true`. Errors: 404 unknown/expired, 403 no persona with
`{"message": ...}` (the app displays it). `POST /QuickConnect/Connect` (dashboard
approval) now shares `_qc_approver_name` and is idempotent on an already-approved
record. E2E verified: Initiate → Authorize`true` → poll Authenticated → 
AuthenticateWithQuickConnect minted Komal's session → `/Users/Me` 200.

### TV audio default: original language + English (2026-12-15)

`SCOPE_PINS['tv']` also sets `defaultAudioLanguage: "originallanguage"`,
`fallbackAudioLanguage: "eng"` and `defaultSubtitleLanguage: "eng"` so every TV
starts anime on the original (Japanese) audio track with English subtitles and
falls back to English; members switch to the English dub from the player's
audio menu. AIOStreams marks the original audio stream `IsOriginal`, which the
TV's `selectPreferredAudioStream` ("originallanguage") and Moonfin-Core's
`audio_track_logic.dart` both match. Delivered via the same GET `/Settings` +
Resolved pin merge as the other TV pins.

### Fleet design pins per scope (2026-12-15)

`SCOPE_PINS` now carries all three device scopes (merged after the user file
and exposed through GET `/Settings`, so device pushes cannot undo them):

- **tv** — Netflix-style home: `mediaBarMode: banner` (wide banner card across
  the top, first row visible below — replaces the full-screen hero),
  `homeRowsStyle: carousel`, `topNavbarStyle: tabline`, `posterSize: large`,
  `homeRowInfoOverlay: true`; audio `originallanguage` + English fallback/subs.
- **desktop** — AIOStreams-style: `navbarPosition: left` + `sidebarStyle:
  classic` (collapsing labelled rail), `posterSize: extraLarge`,
  `desktopUiScale: large`, `homeRowsStyle: v2`, `fullScreenRows: true`,
  Obsidian glass theme, indigo 85% navbar / 80% media bar.
- **mobile** — Netflix-style phone home: `navbarPosition: bottom` +
  `bottomNavbarStyle: dock`, `homeRowsStyle: v2`, `mediaBarMode: moonfin`,
  `posterSize: large`, `mergeContinueWatchingNextUp: true` (one Continue
  Watching row), Obsidian glass.
- **All three scopes**: `mediaPreviewMode: trailer` + `episodePreviewEnabled:
  true`. AIOStreams does no HLS transcode (`/Videos/<id>/master.m3u8` → 501),
  which is what Smart-TV and iOS card previews request; the item's
  `RemoteTrailers` (YouTube, populated by AIOStreams from TMDB) play through the
  client's trailer path instead. `/Videos/<id>/stream` is a 302 direct-play
  redirect (Core desktop media previews can use it), so trailer mode is the one
  preview that works on every platform.
