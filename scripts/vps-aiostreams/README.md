# AIOStreams on the VPS

Production AIOStreams instance for the Stremio front-end. Runs as a docker
container on the Oracle VPS (public streaming lane), independent of the
home Jellyfin stack. Deployed 2026-10-13; verified `https://aiostreams.mysweetpea.cc` 200.

## Layout on the VPS

- `/opt/aiostreams/compose.yaml` - this file
- `/opt/aiostreams/.env` (chmod 600, NOT in git) - `BASE_URL`, `AIOSTREAMS_AUTH`,
  `AIOSTREAMS_AUTH_PERMISSIONS` (`sweetpea=admin`, equals format), `SECRET_KEY`,
  cache TTLs (mirrored from the former cluster instance)
- `/opt/aiostreams/data` - app data volume
- `/etc/nginx/sites-enabled/aiostreams` - TLS vhost (certbot-managed)
- DNS: `aiostreams.mysweetpea.cc` A record -> VPS IP, **MUST stay grey (DNS-only)**:
  Cloudflare BFM challenges Stremio's HTTP clients.

## Ops

```bash
cd /opt/aiostreams
sudo docker compose ps                 # status (image has built-in healthcheck)
sudo docker logs --tail 50 aiostreams  # logs
sudo docker compose pull && sudo docker compose up -d   # update (manual by design)
```

Monitored by Uptime Kuma monitor "aiostreams (vps)" (60s interval, Gotify alerts).
Restore path: re-deploy from this compose + recreate `.env` + re-import the
user config `.json` via the configure page.

## Pre-warmer (media-server clients)
`aiostreams-warmer.py` (this dir) runs on the VPS from root cron every 2h
(`13 */2 * * *`, flock-guarded) and keeps the hot client surface warm by
replaying the EXACT query shapes Moonfin + the apps send (ground truth from
client traffic): per-view `/Users/{uid}/Items/Latest` rows (Limit 15 + 60,
full Fields list), media-bar `recentlyReleased` windows + SortName count
probes over the 7 curated bar catalogs, Resume/NextUp/Upcoming + common home
rows, and batched `/Items?Ids=` metadata for detail pages (~1635 ids/run,
~24s warm). Catalog/meta TTLs are 6h, so no client ever pays a cold fetch.
The old basic warner (`/usr/local/bin/aios-warm.py` + cron.d `aios-warm`)
was retired 2026-10-14 (both renamed, superseded by this script).
- Creds: `/root/.aiostreams-warmer-creds.json` (chmod 600, config uuid+password)
- State: `/root/.aiostreams-warmer-state.json`  Log: `/var/log/aiostreams-warmer.log`
- Quirk baked in: `/Items/Latest` returns a bare JSON array; `/Items` returns `{Items:[...]}`.

## Item-image cache + HTTP/2 (2026-10-14)
Item images (posters/backdrops/logos/thumbs) are cached at nginx on a dedicated
zone (`aios_images`, 1g / 30d inactive — `nginx-aios-images-cache.zone.conf`)
via a regex location scoped to `/Items/{id}/Images/` in `nginx-aiostreams-site.conf`
(`nginx-aiostreams-images-cache.snippet.conf`). Images are public (no auth) and
immutable per `tag=` param, so the cache cannot serve stale bytes; the relay
upstream is hit once per image shape, then ~6ms HITs. Verified: MISS 33–148ms ->
HIT ~6ms, byte-identical, non-image paths unaffected. The vhost's 443 listeners
also gained HTTP/2 (multiplexes the clients' boot volley; was HTTP/1.1-only).

**Lane switch (2026-10-14, perf):** `$aios_pi_lane` map in the vhost routes
browser-class UAs (Mozilla/5.0 without Moonfin|Stremio|Dart|okhttp|Dalvik|Lavf —
mirrors `aiostreams-pi-filter.py`'s classifier exactly) through the H.264
filter; native clients go straight to :3000 (the filter passes them through
byte-identical anyway, at ~150–200ms/request of Python overhead). Measured:
native single request 272ms -> 64ms; filter CPU +0.00s during a native storm
(vs +0.02s for browsers). `X-Aios-Lane` header (debug) shows the chosen lane.

**Concurrency ceiling + rt logging (2026-10-14, perf):** the container's 1.5-core
CPU limit was CFS-throttling the client boot volley — 37 simultaneous
`Items/Latest` calls drained in ~10s server-side (matching the multi-second
stragglers visible in Moonfin's diagnostics). Raised to 2.0 cores live
(`docker update --cpus=2.0`) and persisted in `compose.yaml`: the same burst
now drains in ~1.1s (p90 884ms, nr_throttled=0). Also: the vhost now logs
`rt=`/`ut=` to `/var/log/nginx/aiostreams.access.log` (the default combined
format had no timings, which made this hunt slow — use it first for any
future latency report).

## Media-server metadata pipeline (2026-10-13 fix)
Every item with an IMDb id needs an IMDb-capable META addon: the TMDB addon
only serves `tmdb:` ids, so without Cinemeta any streaming-catalog/search item
renders as `ttXXXX` with no episodes ("no supported addon found for meta
request"). Fix applied: Cinemeta custom preset (`https://v3-cinemeta.strem.io/manifest.json`,
resources `["meta"]`) added to the user config. Config edits: GET/PUT
`/api/v1/user` with basic auth `uuid:config-password` (`{"config":{...}}`;
presets entries need `type`+`instanceId`+`enabled`+`options`). Instance settings:
login `POST /api/v1/auth/login` -> cookie -> GET/PATCH `/api/v1/dashboard/settings`.
Server name is branded via `branding.addonName` ("MySweetPea").


### PlaybackInfo browser filter (pi-filter sidecar) - added 2026-10-13
Browser clients (Chromium/Firefox-class UAs, incl. Moonfin Web) cannot direct-play HEVC
and AIOStreams never transcodes; the sidecar keeps only H.264 sources for browser UAs
(when any exist) and leaves native clients (Moonfin/Stremio/Dart UAs) byte-identical.
Filtered JSON is space-padded to the original byte length so Content-Length stays valid.
- nginx: `upstream aiostreams_pi` = 127.0.0.1:3001 primary + :3000 backup (fail-open via
  proxy_next_upstream); `location ~* /PlaybackInfo$` routes through it. See nginx-aiostreams-site.conf.
- Deploy: aiostreams-pi-filter.py -> /usr/local/bin/, aiostreams-pi-filter.service ->
  /etc/systemd/system/, `systemctl daemon-reload && systemctl enable --now aiostreams-pi-filter`.
- Test: `AIOS_UUID=<uuid> AIOS_PW=<pw> bash test-playback-filter.sh` (prints PASS/CHECK).
- Do NOT retry the njs js_body_filter route: holding response chunks deadlocks this
  nginx/njs build (r.ctx also unsupported). nginx backups must not live in sites-enabled.
- v2 (2026-10-13 late): two real-client findings baked in - (1) Moonfin sends
  mediaSourceId on EVERY PlaybackInfo call; never treat it as "user picked a version"
  (v1's guard made the filter a no-op for the actual client); (2) the version list that
  drives the client's default pick comes from the item-detail response, so item
  detail/list responses are routed through the sidecar too (3 nginx locations via
  snippets/aiostreams-pi-proxy.conf). Verified: browser PI+detail = 8 sources all H.264
  vs native 19, byte-identical padding. Probe note: the app rate-limits jellyfin logins
  per IP (~2 min window) - reuse one token and pace requests.
- v2.1 (2026-10-13): routes widened so EVERY browser play entry point is covered -
  all user-scoped Items/Shows responses + /Shows/ responses flow through the sidecar
  (continue-watching rows, show pages, lists, detail, PlaybackInfo). Classification is
  per-request by client UA: zero per-account or per-device config; any browser on any
  platform gets the best playable source first, native apps stay byte-identical.

## Genre taxonomy filter + year/language browse (2026-10-14)
`aiostreams-genre-filter.py` (this dir) runs as systemd unit `aiostreams-genre-filter`
on 127.0.0.1:3003, `upstream aiostreams_genre` = :3003 primary + :3000 backup
(fail-open twice; snippet `nginx-aiostreams-genre-proxy.snippet.conf`; vhost locations
`^/jellyfin/(?:[^/]+/){0,2}Genres$` and `.../Items/Filters2?$`). It cleans the browse
taxonomy Moonfin sees:
- drops the Trending catalogs' 'Day'/'Week' pseudo-genres (their catalog genre-extra
  is the trending WINDOW, not a genre);
- de-dupes genre entries by name (the same genre arrives 3x: movie / series /
  collections catalog copies) and sorts the root grid A-Z;
- ROOT grid only: drops the year + language entries owned by the browse libraries -
  resolved dynamically (cache 6h) by fetching `/Genres?ParentId=` for the views named
  'Movies by Year' etc. with the caller's own token, so it never hardcodes entry ids.
Root genres: 58 messy -> 27 clean. Per-library lists pass through intact (the year
grid keeps its 21 years). Selftest: `python3 .../aiostreams-genre-filter.py --selftest`.

Media-server browse catalogs (user-config, names via catalogModifications):
- Movies by Year / Shows by Year (`tmdb.year`; was disabled, re-enabled + renamed):
  genre grid = YEARS 2006-2026; picking one = a real TMDB discover query - verified
  "2019" -> Avengers: Endgame / Parasite / Joker / Toy Story 4. This is the
  browse-old-movies/shows mechanism (addon caps the year list at 21 back).
- Movies by Language / Shows by Language (`tmdb.language`): language grid per type
  (Korean etc.) - same discover mechanics.
- Star Wars: Chronological / Star Wars: Release Order (`star-wars-universe` preset,
  instance `swu`, wrapped ids `swue3b0.*`, type 'StarWars'; catalogs option = the 4
  sw-* values - Skywalker Saga + Live-Action Series register in the manifest but
  produce no browsable libraries). Marvel-style mods pattern: instanceId + 'e3b0.'
  is the generated wrapper prefix for ALL preset instances.
- DC Universe preset NOT added: its public addon (addon-dc-cq85.onrender.com) was
  503ing at add time - aios VALIDATES new preset manifests on save, so a dead host
  = USER_INVALID_CONFIG "Failed to fetch manifest". Retry when the host wakes;
  alt URL from its README (addon-dc.vercel.app) is a stale 404.
- Ops law: adding/removing catalogs or presets = PUT /api/v1/user (basic auth
  uuid:config-password), then views update in seconds; mods renames also drive the
  client's per-catalog "Recently Added X" row titles. Preset save-time manifest
  fetch means tapframe's onrender hosts may need a warm curl first.

## No-junk audit + accepted residuals (2026-10-14)
Full sweep of the aios-via-Moonfin surface: 40 views clean (no duplicate/placeholder
names, posters everywhere), root genres 27 clean on BOTH lanes (plain + persona mount
`/jellyfin/<uuid>/<encpw>/Genres` runs through the same filter), Filters 27, search +
item details complete, collection BoxSets drill to real members (Spider-Man MCU 4,
Insidious 6, Fall 3, Social Network 2), Year/Language/Star Wars content correct.
Two accepted residuals, documented so they don't get re-litigated:
1. Moonfin composes one "Recently Added <view name>" row per non-playlist/boxsets/livetv
   view, filtered only by `LatestItemsExcludes` from the user config. The home-row half of
   this is now handled server-side by the exclude injection (below, 2026-10-14); the aios
   still never persists view hiding (`POST /Users/{id}/Configuration` whitelists playback
   prefs only), so Moonfin's own library-hiding toggle remains cosmetic. Leave it.
2. 'Marvel Movies'/'Marvel Series' (marvel preset) include historical relics (1944
   Captain America serial - TMDB typo "Captian America" - and the 1977 Hulk TV movie).
   Addon data; drop those two catalogs if it ever bothers.

## Response compression (2026-10-14, perf)
The app serves every JSON response uncompressed; the aios vhost now enables gzip at
the server level (`nginx-aiostreams-site.conf`). Types: JSON/JS/CSS/SVG/text only —
images, SSE (`text/event-stream`) and streams are excluded by type, so the image
cache and the `/Moonfin/*` long-poll paths are untouched. Measured on real row
shapes: `Items/Latest Limit=60` 50,873 -> 7,159 bytes (7.1x), `Limit=15`
26,353 -> 6,493 (4.1x), browser-UA lane identical; plain-request clients still get
uncompressed bytes (per-client negotiation; the only cache on this lane is the
image cache, which never matches gzip types). Biggest win is cellular clients.
`jellyfin_time` log_format in `nginx.conf` gained `ce=$sent_http_content_encoding
gz=$gzip_ratio` so client negotiation is visible in `/var/log/nginx/aiostreams.access.log`.
Backups: `/root/aiostreams.bak-gzip-20261014`, `/root/nginx.conf.bak-gzip-20261014`.
(The media.mysweetpea.cc lane already had per-location gzip blocks — untouched.)

## Media-bar micro-cache (2026-10-14, perf)
The media bar walks 7 catalog fetches per app launch (`/Users/*/Items?...MaxPremiereDate=<ts>`,
the only request shape carrying MaxPremiereDate). Those responses are catalog metadata only -
Moonfin's bar path reads NO user state (`MediaBarSlideItem` has no userData field, verified in
Moonfin-Core) and the body is identical across timestamps (verified) - so nginx caches them for
10 min: the key strips the per-request MaxPremiereDate (`$aios_args_nots` map), uid stays in the
path (per-user entries), requests without an Authorization header bypass the cache, and every
other `/Users/*/Items` call is BYPASS / never-stored (they carry live UserData). Upstream sends
`Cache-Control: no-store`, so the snippet ignores Set-Cookie/Cache-Control/Expires/Vary.
Measured: bar fetch 46ms -> 13ms HIT; Popular Shows (the chronic ~0.7s sort) 695ms -> 12ms;
rows/kids unchanged (BYPASS); no-auth = 401 upstream. Re-proven 2026-10-15: two fetches with different fresh MaxPremiereDate ts -> same entry HIT. NOTE: nginx locations match the URI only -
the query-string gate lives in maps, never in a location regex. Files:
`nginx-aios-api-cache.zone.conf` + `nginx-aiostreams-bar-cache.snippet.conf`.
Backup: `/root/aiostreams-site.bak-barcache{,-2}-20261014`.

## Items/Latest row micro-cache (2026-10-15, perf)
The 12 marquee "Recently Added <catalog>" rows were the last uncached class - and the one
real server cost per render: the aios Node app serves them effectively SERIALLY on its
single event loop (~60-80ms each; a 12-parallel burst ramps 0.32 -> 1.02s; a quiet isolated
fetch ~20ms), stretching to 0.8-1.7s each under a full render burst (measured from a real
client diagnostic + live thread-pool probes). New vhost location
`location ~* "/Users/[^/]+/Items/Latest"` (inserted BEFORE the generic
`/Users/[^/]+/(Items|Shows)` block - first regex match wins) includes the pi-proxy snippet
plus `nginx-aios-rows-cache.snippet.conf`: zone `aios_api` reused; key = the full URL
(`"$scheme$host$uri?$args"` - row args are stable, no ts params); TTL 120s; cache_lock on;
ignores Cache-Control/Set-Cookie/Expires/Vary (upstream sends `no-store`); no-auth bypass via
the shared `$aios_bar_bypass` map; `X-Aios-Cache` header for debugging. Every other shape in
the generic location still BYPASS / never-stored (they carry live UserData). TTL=120s is
deliberate: rows carry live UserData (progress badges) - short enough to be invisible, long
enough to absorb refresh-taps and second-device loads within a session; per-item detail/state
reads stay uncached (favourite-revert class). First cold render of the day is unchanged -
this kills repeats and shrinks the burst's event-loop occupancy.
Verified (2026-10-15): rows MISS -> HIT (`rt=0.000`, `x-aios-cache: HIT`, lane header intact);
children/SWY probes still BYPASS; nginx -t + reload clean; error.log silent since reload.
Backup: `/root/aiostreams.bak-rowcache-20261015`; rollback = restore it, drop the include +
snippet, reload.

## Latest-items exclude injection (2026-10-14, perf; re-aimed + fixed 22:15 UTC)
Moonfin's home fetches one `Items/Latest` per visible catalog view - the ~37-fetch boot
wave that everything else (including the media-bar walk) queues behind. The client
skips any view listed in `LatestItemsExcludes` (zero fetches, zero rows), which the
aios server hardcodes empty. `nginx-aiostreams-config-excludes.snippet.conf` patches
the response at the edge (sub_filter) with a 25-view exclude list, KEEPING twelve marquee
rows: Trending / Popular / Netflix / Hulu / Crunchyroll / Disney+ (movies + shows each —
see the add-back note at the end of this section).
Libraries stay browsable; the media-bar pool, collections, genres and all other
sections are untouched. Boot row wave: ~37 fetches -> ~12 (each kept row ~0.2s).

TWO traps cost two failed builds - do not repeat:
1. The config source is GET /Users/Me, NOT /Users/{id}/Configuration. Moonfin's
   JellyfinUsersApi.getUserConfiguration() reads `data['Configuration']` from /Users/Me
   (code-verified in Moonfin-Core); the first build's /Users/{id}/Configuration location
   never matched a client request and was inert. The location now matches
   `~* "/Users/Me$"` (mount + bare lanes both hit it).
2. `sub_filter_types application/json` silently never matches: aios sends
   `application/json; charset=utf-8` and nginx does an exact hash lookup. Use
   `sub_filter_types *;`.

Verified (2026-10-14): /Users/Me through nginx 2249 -> 3363 bytes, `LatestItemsExcludes`
n=31 on bare AND mount lane (JSON-parse clean), MyMediaExcludes untouched [],
gzip lane decodes to the patched body, unauth = 401, Items/bar micro-cache unaffected.
Adjust kept rows via the single sub_filter line + reload; revert = remove the /Users/Me
location from the vhost. Backup: /root/aiostreams-site.bak-usersme-20261014.

Update (2026-10-14 late, owner request - add rows back + concise names):
- Excludes 31 -> 25 (kept 12 rows: + Hulu, Crunchyroll, Disney+ movies+shows). Wave ~6 -> ~12.
- Movie-row catalog names: briefly shortened to bare names (Netflix Movies -> Netflix etc.),
  then REVERTED by owner the same night - final naming stays `X Movies` / `X Shows`.
  Row titles render as "Recently Added " + view name (`l10n.latestLibraryName`, client-side;
  the prefix is NOT server-changeable - the view name is the only lever).
- TRAP: `catalogModifications` edits propagate to /UserViews ONLY after
  `sudo docker restart aiostreams` - the media-server views path caches the resolved catalog
  list in-process; the Stremio manifest endpoint rebuilds fresh and shows new names instantly
  (NOT a valid signal for /UserViews). Restart is cheap: stream caches live in the sqlite
  `cache` table and survive.
- TRAP: the sub_filter line contains the empty-array SEARCH pattern (`"LatestItemsExcludes":[]`)
  on its LEFT side - when editing the id list, parse the REPLACEMENT (right-hand quoted segment).
- Verified: /UserViews serves new names, excludes n=25 live, Hulu/Crunchyroll/Disney+ Latest
  lists return items (12 each).

## Avatar for bare-path clients (2026-10-15)
- 2.5.x builds construct user-image URLs WITHOUT the mount prefix
  (`/jellyfin/Users/<id>/Images/Primary`); AIOStreams cannot route those -> was 8x404/day.
  nginx now serves `/var/www/aiostreams/avatar.png` for that exact shape
  (`root /var/www/aiostreams; try_files /avatar.png =404;` + 1d cache). Mounted
  user-image requests are untouched (AIOStreams answers those 200 itself).


## Artwork placeholder armor (2026-10-15)

Kills the "all artwork dies mid-session" class on Moonfin builds older than the
Oct 7 fix (tag 2.7.0 = Oct 5; fix = commit a40ef7ba, upstream issue #1766).

- Mechanism: the artwork HttpClient keeps `maxConnectionsPerHost = 4`; unread
  404 bodies hold connections. FOUR artwork 404s exhausted all four slots and
  every later image died inside dart:io's queue. Log signature: `art in flight:
  156`, `headerTimeout` at exactly 20.005s, and ZERO image requests in nginx.
- The four 404s were items with no poster (bogus `w500null` Primary tags) whose
  relayed TMDB 404 page (1957B HTML) even POISONED the image cache: TMDB's
  cache headers made nginx cache the relayed 404, and cache hits skip
  error_page. Layer 1 below closes that.
- Fix layers (all in this dir's nginx files):
  1. `proxy_ignore_headers Cache-Control Expires X-Accel-Expires;` in the
     images cache snippet -> only 200s may cache (`proxy_cache_valid 200 30d`).
  2. Armor: `proxy_intercept_errors on; error_page 404 500 502 503 504 =200
     /artwork-missing.png;` -> clients never see 4xx/5xx for item artwork.
  3. `location = /artwork-missing.png` serving a 68B transparent 1x1
     (`/var/www/aiostreams/artwork-missing.png`, 1d client cache).
  4. One-time purge of poisoned entries:
     `find /var/cache/nginx/aios-images -type f -delete`
     NOTE path is `aios-images` (hyphen); zone name is `aios_images` (underscore).
- Real client-side fix: rebuild Moonfin at >= a40ef7ba (any build since Oct 7;
  HEAD as of Oct 14 includes it).
- Verified 2026-10-15: all four formerly-404 items -> 200/68B PNG; repeats
  stay un-poisoned (no cache entry for 404s); normal images MISS then HIT.
- Backups: /root/aios-images-snippet.bak-artworkarmor-20261015,
  /root/aiostreams.bak-artworkarmor-20261015.


## TMDB Search addon (tmdb-search.py) — added 2026-10-15

**Why:** searches waited on the TMDB addon's per-result enrichment: 0.7–12s typical, a
30s stall class (the "quince" incident). TMDB's own API answers the same queries in
0.04–0.12s. This addon is a ~120-line stdlib service querying TMDB directly, returning
Stremio-catalog previews with the SAME `tmdb:<id>` ids the library uses (zero
watch-state split; details/streams pipelines unchanged).

**Measured:** cold search 5–30s → 0.10–0.21s; repeats 0.04–0.07s. (2026-10-15:
zero-result floor 3.77s→0.10s; salak 33 items = 0.13s; old path: mulberry 10.6s,
huckleberry 13.9s, quince 30s stall.)

**Architecture / deployment:**
- Runs as a SECOND SERVICE in /opt/aiostreams/compose.yaml (`tmdb-search`,
  python:3.12-alpine, `command: python /app/aiostreams-tmdb-search.py`) — NOT systemd,
  because the aios container reaches it as a compose-network sibling via DNS
  (`http://tmdb-search:3010`). Host-sidecar setups CANNOT work here: this VPS's Oracle
  iptables REJECTs container→host connections (INPUT rule 10), and the aios rewrites
  any URL on its own BASE_URL origin to loopback BEFORE fetching (rewriteRequestUrl,
  core/src/utils/http.ts) — same-origin addon URLs are unreachable by design. A
  distinct origin (sibling DNS) dodges both.
- Files: script /opt/aiostreams/tmdb-search.py (mounted ro into the container);
  TMDB key = /opt/moonbase-lite/tmdb.key (mounted ro); publishes 127.0.0.1:3010 for
  the smoke suite + public debug lane.
- nginx: `location ^~ /searchaddon/ -> 127.0.0.1:3010` on the aiostreams vhost
  (debug/verification lane; the aios itself never uses it).
- aios config: preset `tsf` {name: TMDB Search, manifestUrl:
  http://tmdb-search:3010/manifest.json, resources: [catalog], timeout: 4000}.

**disableSearch TRAP:** `disableSearch: true` is a NO-OP when the catalog's search
extra is `isRequired: true` (setup.ts:645 `canDisableSearch`). Search-only catalogs
can only be removed from the search fan-out with **`enabled: false`**. Currently
disabled via enabled:false: `f87e3b0.tmdb.search` ×2 + `tcle3b0.ctmdb.search` —
search fan-out is now ONLY the tsf addon (verified: response item counts match the
addon's returns exactly).

**Ops:**
- Smoke: `bash test-tmdb-search.sh` (13 asserts: search + 21 deep catalogs + skip paging, hits 127.0.0.1:3010).
- Addon logs: `sudo docker logs tmdb-search`.
- Restart: `cd /opt/aiostreams && sudo -S -p '' docker compose up -d --force-recreate tmdb-search`.
- Rollback to old search: enabled:true + remove disableSearch on those three mods
  via the config API, restart aiostreams.
- Config API: GET/PUT https://aiostreams.mysweetpea.cc/api/v1/user, Basic auth =
  config_uuid:config_password from /opt/moonbase-lite/config.json.
- Backups: /opt/aiostreams/{.env,compose.yaml}.bak-*, /root/aiostreams.bak-tmdbsearch-20261015.
- After ANY API-side config edit: hard-refresh any open configure tab (stale tabs
  revert changes on save).

## 2026-10-15 — pi-lane response buffers + fleet rows update
- snippets/aiostreams-pi-proxy.conf: added `proxy_buffer_size 16k; proxy_buffers 8 16k; proxy_busy_buffers_size 32k;` — fixes intermittent 502 ("upstream sent too big header") on large `/Items?Ids=` batch calls.

## 2026-10-15 — deep service catalogs (tmdb-search v1.1.0) + BoxSet-children micro-cache
- tmdb-search.py v1.1.0: +21 deep per-service catalogs backed by TMDB `discover`
  (popularity sort, watch-provider filter, Stremio `skip` paging → ~1000+ titles each).
  Provider facts verified live: Paramount+ = **2303** (531 = legacy junk, 4 results),
  Prime = **9** (119 is re-keyed/empty in the US region), Canal+ needs
  `watch_region=FR` (US → 0 results). Single-segment URL form
  `/catalog/<type>/<id>.json` carries `.json` on the id segment — strip before lookup.
- Fleet wiring: the 21 old streamer catalogs (`75de3b0.nfx/amp/dnp/hbm/hlu/pmp/pcp/atp/cru/dpe/cpd`)
  were swapped in place via catalogModifications → `tsge3b0.<svc>-movies|-shows` (enabled),
  old entries appended `enabled:false` (un-referenced catalogs default-enable — they MUST
  stay referenced as disabled). Net: same names + display order, deeper content.
  `mediaBarLibraryIds` Netflix-Movies id updated in defaults.json + user file +
  seed-defaults.py. Rollback = flip the pairs back (enable old ids, disable tsfe ids).
- BoxSet-children micro-cache: `conf.d/aios-api-cache.conf` gains `$aios_is_child`
  (ParentId=`b…` + no IncludeItemTypes) + `$aios_no_meta`; bar-cache snippet bypass now
  uses `$aios_no_meta` and TTL is 120s for both shapes (children carry live UserData —
  same tradeoff as the row cache; the bar shares the location and inherits the fresher TTL).
- Similar+ (the /Items/<id>/Similar expansion from 20 → 60) is moonbase-lite side — see
  `scripts/vps-moonbase-lite/README.md`; its nginx fail-open location lives in
  `nginx-aiostreams-site.conf`.

## 2026-10-15 late: library depth cap
- `.env` += `JELLYFIN_MAX_CATALOG_ITEMS=1000` (upstream default 250 caps every catalog-backed library walk; per-request Limit clamp = min(500, max(100, V)); walk guard <=60 pages/request; 0 disables).
- Env change needs a container recreate: `cd /opt/aiostreams && docker compose up -d`.
- Verified: Prime Movies deep pages served to exactly 1000 items (start=240 -> 60 items; start=995 -> 5 items, total 1000; ~1s deep fetch warm).

### 2026-10-15 warmer: detail-page prewarm
The warmer now also pre-fetches the per-item DETAIL shape (Items/{id}?Fields=Chapters,MediaSources,...) for each user's NextUp + Resume items (cap 20/run). First open of a likely-next item: ~2s cold -> ~10ms warm.

### 2026-10-15 late — cache TTL alignment (cold boot waves fixed)
Symptom: after idle, the home boot wave (~24 `/Items/Latest` rows + ~14 bar fetches + ~50 BoxSet
children) hit the single-threaded app all at once -> 3-15s tail (last row 14.7s, bar catalog #2 14.6s
measured); media bar's serial client-side walk is worst-hit.
Root causes: edge TTLs were 120s while the warmer ran every 2h (everything expired between runs);
the warmer warmed bar shapes as `IncludeItemTypes=Movie,Series` but the client fetches `Movie` and
`Series` SEPARATELY (bar was never actually edge-cached); BoxSet children were never warmed; zone
`inactive=30m` < warm gap so even fresh entries could be swept.
Fix: warmer cron `13 */2` -> `13 *` (hourly); rows/bar/children `proxy_cache_valid 120s -> 10800s`;
`proxy_cache_path inactive=30m -> 4h`; warmer warms per-type bar shapes + all BoxSet children
(`children prewarm ok=50`). LAW (CORRECTED 2026-10-15 v3 - original claim was wrong; see v3 section at EOF): edge TTL alone does not keep entries fresh - an nginx cache HIT does NOT extend an entry's TTL (rows/children carry UserData; browse-row staleness
<=1h accepted, the live CW/NextUp rows are uncached anyway). Verified: cold MISS 45-1233ms ->
post-warm HIT 11-15ms on every shape; warmer run ~195s (was ~100s).
Backups on VPS: `*.bak-hotrows-20261015` + `/root/crontab.bak-hotrows-20261015`.

### 2026-10-15 late — cache-key token normalization (the real "still slow" root cause)
Each device/persona mints its OWN mount token (encpw) for the same config: same content, different
URL. Cache keys included it, so warmers/other devices filled caches nobody read (client boots kept
showing cs=EXPIRED/MISS). FIX: `map $uri $aios_key_uri` in aios-api-cache.zone.conf strips the encpw
segment from cache keys (uuid kept); rows/bar/images snippets key on it. The warmer additionally now
calls via a MOUNT path (`/<uuid>/<encpw>` read from .warm-encpw) — it used to call bare
`/jellyfin/Users/...`, which normalized to yet another key space. VERIFY ALWAYS WITH THE CLIENT'S
REAL TOKEN (most-frequent mount token in /var/log/nginx/aiostreams.access.log) - never the warmer's
or a fresh login's; same-token checks once "verified" a phantom cache.
`test-cache-hit-client-token.py` does exactly that. E2E: rows/bar/children/images all HIT ~12ms
under the client token; cross-token store/read proven in both directions.

### 2026-10-15 v2: cross-lane canonical keys + uid-less rows + dynamic per-user warmer
Two gaps still made certain devices/platforms slow even after token normalization:
1. **Bare lane**: older builds (the owner's iOS 2.5.x) stored the bare server URL
   `.../jellyfin` - requests without a `<uuid>/<encpw>` prefix normalized to a DIFFERENT key
   space and never matched warmed entries (rows cs=MISS/-, ~412 uid-less `/Items/Latest`
   calls/day). `$aios_key_uri` now canonicalizes BOTH lanes to `/jellyfin/<config-uuid>/<rest>`.
2. **UID-less row shape**: 2.5.x fetches rows as `/Items/Latest?ParentId=...` (no
   `/Users/<uid>/` segment); no location matched it, so it was never cached (cs=-). New
   location `~* "/Items/Latest"` gives it the rows cache; the warmer warms that shape too
   (owner only).

Warmer v3 (dynamic users): users discovered from the media server's own `/Users` list every
run (owner + personas as they are provisioned - nothing to configure), plus per-user PINs from
`/opt/moonbase-lite/data/pins.json` (written by the moonbase-lite provision API; see that
README). LAW: the media server scopes UserData by TOKEN, not by the uid in the path - warming a
persona's paths with the owner's token bakes the OWNER's progress into the personas entries
(proved: persona path + owner token returned the owner's 39s resume position). Each persona is
warmed with ITS OWN token (login with its stored PIN); personas without a stored pin are skipped
with a log line. Children prewarm now hydrates ALL BoxSets (83 today) in BOTH client shapes
(`Recursive=true&Fields=UserData` + `Fields=BasicSyncInfo`), not the first 50. Meta `/Items?Ids=`
batches stay owner-token (uncached; primes the apps internal meta cache for the owner).
Verified: cached bytes == fresh compute for both users; per-shape HITs with each users own token;
bare/mount lanes share entries; one-off `too big header` 502 on a 150-id meta batch (Oct 15
16:08Z) not reproducible (same batch replays 200, ~680B headers) - lane has 16k header buffers.
Backups on VPS: `aios-api-cache.conf.bak-keyv2-20261015`, `/root/aiostreams-site.bak-uidless-20261015`,
`/root/aiostreams-warmer.py.bak-v1-20261015` / `.bak-v2-20261015`.

### 2026-10-15 late — playback failover depth 12 (the "[AIOStreams] Failed to Download" card)
User report chain: "AIOStreams error download during playback" -> the app's notice card
(`/static/download_failed.mp4`, 307-redirected from the stream URL when a release fails usenet
availability verification) -> "still got the same error" -> deep audit.
Root cause: the failover chain = clicked + same-release variants + the NEXT N items of the ranked
list. Old shows front-load the SAME dead families on every episode (Adventure Time: EPSiLON/iVy
2010-era posts — gone or RAR-corrupt), and the chain depth was 4-6 — it exhausted INSIDE the dead
block, right before the live mid-band (Smad/PoF/DEiMOS sit at slots ~5-8).
Not a regression: zero engine lines for the show before the first card (the card had never been
served before), provider streaming fine — new content + shallow rescue, not a broken system.
FIX: `.env` += `MAX_FAILOVER_ATTEMPTS=12` (container recreate needed) + user config
`failover.maxAttempts: 12` (PUT /api/v1/user, readback verified). Chain = 13 slots.
E2E: replaying the user's exact clicks (S01E01 Slumber Party Panic + S01E04 Tree Trunks):
307 -> /api/v1/usenet/stream in <1s, real MKV bytes; member path proven with a throwaway persona
(same list, same resolve + bytes; persona removed after). Timing: <1s when dead candidates are
verdict-cached, ~5-10s on a first-ever click of a graveyard episode.
Self-heal context: dead verdicts (release blocklist) drop releases from FRESH list builds — Tree
Trunks' list went 25 -> 11 versions after verdicts + restart; the list cache is 24h
(`STREAM_CACHE_TTL`/`PIPELINE_CACHE_TTL=86400`), so failover carries the lag.
Backup on VPS: `.env.bak-deepfailover-20261015`.


### 2026-10-15 v3 - warmer bypass-read (the "went back to uncached" fix)
Symptom: a client boot 34 min after a successful warmer run saw ~25 row fetches as `cs=EXPIRED`
(0.3s-14.6s each; two 60-item walks at 12.3s/14.6s) - "went back to being uncached".
Root cause: a cache HIT does NOT extend an entry's TTL. Rows stored 20:38-21:11 by a client boot
expired at 23:38 (3h TTL); the 22:13/23:13 warmer runs logged `cs=HIT rt=0.000` (no re-store);
the next client boot at 23:47 fell into the expiry window and re-fetched everything live.
FIX: the warmer now sends `X-Aios-Warm: 1` on every request (warmer `call()` helper) and the rows +
bar snippets add `proxy_cache_bypass ... $aios_warm` (map in conf.d/aios-api-cache.conf). Bypass
READS, still STORES - every hourly warmer run re-stores fresh entries; expiry windows gone.
Verified: warmer run all-BYPASS (362x, 0 HIT); entries re-stored 23:51-23:52; replaying a
warmer-warmed row as a client request = `X-Aios-Cache: HIT`, 0.004s.
Backups: *.bak-bypasswarm-20261015 on the VPS.

## 2026-10-16 — discovery families + search intents + daily row rotation (Phase 1)

**tmdb-search.py v1.2.0**: +44 discover-backed catalogs (sub-genre / mood / curated):
- Anime hub + 10 sub-genre pairs (Action & Adventure, Romance, Comedy, Fantasy, Sci-Fi,
  Isekai, Slice of Life, Sports, Horror, Mecha — keyword ids verified live: anime=210024,
  isekai=237451, mecha=10046, slice-of-life=9914, sport=6075, horror=315058).
- Moods: Feel-Good, Dark & Gritty, Mind-Bending, Cozy, Epic.
- Curated: Critically Acclaimed, Hidden Gems, **Best of All Time** (the planned "Award
  Winners" keyword — TMDB award keywords have only ~1-3 items of coverage; vote_average.desc
  + vote_count floors is the real data), Cult Classics.
- Specials: True Crime pair, K-Dramas (series), Korean Movies.
- Search intents: category queries resolve via TMDB discover instead of literal title
  matches ("anime", "adventure anime", "k-drama", "true crime", "feel good", plain genres,
  "<genre> movies/shows" suffixes, "romantic comedy", "science fiction"...). Verified on the
  public lane: "anime" 10 junk -> Spirited Away/Doraemon/Bleach/Demon Slayer; title search
  unchanged ("the matrix" still returns The Matrix). Selftest: `python3 tmdb-search.py --selftest`.

**Fleet wiring** (config API, 2026-10-16): +44 catalogModifications entries (explicit
enabled:true; anime block after Trending/Popular, moods/curated/specials after the streamers,
before Year/Language). Views 40 -> 86. `.env` `JELLYFIN_MAX_LIBRARIES=40 -> 150` (views were
at the cap). Container recreate required for env.

**Daily rotation** (`moonfin-rotate.py`, root cron `0 7 * * *`, flock):
Writes `nginx-aiostreams-config-excludes.snippet.conf` from the LIVE /UserViews each run:
stable core (14 views: Trending/Popular/Netflix/Disney+/Hulu/Crunchyroll + Anime hub
movies+shows) stays visible; each day a date-seeded set rotates in — 2 anime sub-genre pairs
+ 1 mood pair + 1 curated pair + 1 special pair (10 views). Everything else is excluded
(62 of 86 today). nginx -t gates the reload; a bad snippet self-restores from `.bak-rotate`.
State (incl. `visible_names`) at `/root/.moonfin-rotate-state.json`; log
`/var/log/moonfin-rotate.log`. After a successful rotation the script triggers the warmer
(flock) so the new rows are warm. ⚠️ The snippet is now GENERATED — edit `moonfin-rotate.py`,
not the snippet. Verified E2E: /Users/Me LatestItemsExcludes=62 (independent fresh-login
check), feature views serve real content (Best of All Time -> Breaking Bad/Avatar/One Piece;
Anime: Fantasy -> Spirited Away...). NOTE: a draining nginx worker can serve the pre-reload
body for a few seconds — the script sleeps 5s before its own verify.

**Warmer v4** (rotation-aware): warms ONLY the views the home actually shows
(`visible_names` from the rotation state; falls back to all views when the state file is
missing), `VIEW_LIMIT 60 -> 120` as the fallback cap. Run dropped 371s/60 views ->
50s/24 views.

**Ops traps re-confirmed**: catalogModifications -> /UserViews needs a container restart
(Oct 14 trap); config PUT body `{"config": userData}`; hard-refresh any open configure tab
after API-side edits (stale tab save reverts).

**Rotation v2 (2026-10-16 evening) — mixed daily sets**: the daily feature set is now a
deliberate Netflix-style mixture — 1 anime sub-genre pair + 2 cross-genre combo pairs +
1 mood pair + 1 curated pair + 1 wildcard pair (True Crime / Korean / 80s / 90s / 2000s).
tmdb-search v1.3.0 (+26 catalogs): 10 combo pairs (Romantic Comedy, Action Comedy,
Crime Drama, Sci-Fi Thriller, Psychological Thriller, Fantasy Adventure, Family Adventure,
Horror Thriller, Dark Comedy, Superhero) + 3 decade pairs. Views 86 -> 112; mods 140;
visible 26 (14 core + 12 features); excludes 86/112. Params verified live: romcom TV =
genre 35 + romance kw 9840 (TV romance genre alone ~6 titles); sci-fi thriller TV =
10765 + thriller kw 316362; horror TV = 9648 + horror kw 315058; superhero kw 9715;
dark comedy kw 10123; psych thriller kw 12565. Search intents extended to match
(psychological thriller / dark+black comedy / superhero / crime+action comedy /
sci-fi thriller / "80s|90s|2000s").

## 2026-10-16 — Home redesign: personal rows + hub + taste (Phase 1.5)

Layout is now owned by the server in three places; devices adopt at boot and
their own homeSections pushes are DROPPED shim-side (moonbase_lite.py merges
now filter `homeSections`), so the fleet list is authoritative.

1. **Base layout** — `data/defaults.json` homeSections (16 rows):
   resume, nextup, syw1-5, rewatch, favoritemovies, **favoriteseries**,
   favoriteepisodes, playlists, genres, latestmedia, collections,
   **smalllibrarytiles** ("My Media" hub row). PINS no longer carries
   homeSections; genre-row sort is pinned fleet-wide:
   `genresRowSortBy=communityRating, genresRowSortOrder=descending,
   genresRowItemFilter=both` (client default was alphabetical — useless).
2. **Taste rows** — `moonfin-taste.py` (root cron `10 7 * * *`): per-user
   top-2 genres from resume+played items -> pluginDynamic genre rows
   ("<Genre> for You") spliced after 'playlists' in the user's file.
   Owner-only until personas exist (aios scopes user data BY TOKEN; personas
   need pins.json entries + their own login).
3. **New Releases** — tmdb-search v1.4.0 adds a rolling 8-week
   release-window pair (dates computed per request); registered as mods
   `tsge3b0.new-releases-movies/-shows` at the FRONT of the catalog array.
4. **Rotation CORE** — streamer + Popular pairs REMOVED from home
   (netflix/hulu/crunchyroll/disney/popular; still browsable via the hub).
   CORE = Trending m/s, New Releases m/s, Anime m/s; features unchanged
   (1 anime + 2 combos + 1 mood + 1 curated + 1 wildcard). visible 18/114.
5. **Most-Played row — parked**: aios supports neither playlist nor
   collection creation (POST /Playlists + /Collections -> 404), and household
   play counts are still ~zero. Future option: intercept /Playlists* at nginx
   and serve synthetic playlists from the shim (custom-titled arbitrary rows).

## 2026-10-16 (v3) — Playlist rows engine: sparse home, mixed rows, no repeats

Home content rows are now **synthetic playlists** (the "engine"), served by the
moonbase-lite shim — no more per-catalog "Recently Added X" rows (latestmedia
is disabled fleet-wide).

- **nginx**: `nginx-playlists-route.snippet.conf` routes
  `/jellyfin[/<uuid>/<tok>]/Playlists...` to the shim (bare + mount lanes).
- **shim** (`moonbase_lite.py`): serves `/Playlists` (list) and
  `/Playlists/{id}/Items` from `data/rows.json`; forwards the caller's token to
  aios `/Items?Ids=` so UserData is per-user; items returned in playlist order.
- **generator** (`moonfin-rotate.py`, rewritten; root cron `0 7 * * *`): rebuilds
  `data/rows.json` + the defaults.json layout daily. Rows are movie+series
  MIXED, GLOBALLY deduped (a title appears in at most one row per home), 30
  items each, min 8. Slots: Trending Now, New Releases, [Most Played when data
  exists], 1 anime + 2 combos + 1 mood + 1 curated + 1 wildcard (rotating,
  date-seeded, slight per-day content drift). Also retires the old
  LatestItemsExcludes snippet (comment-only).
- **taste job** (`moonfin-taste.py`): taste rows splice after
  `favoriteepisodes`, before the engine rows.
- **layout (defaults.json)**: smalllibrarytiles (My Media hub) FIRST → personal
  → taste → engine rows → genres → collections; latestmedia explicit-disabled.
- **warmer** (`aiostreams-warmer.py`): warms `/Playlists/{id}/Items` per user
  instead of per-view `/Items/Latest`.
- **mods order**: streaming-service catalogs moved to the FRONT of
  catalogModifications (Netflix → Netflix Top 10 → Prime → Disney+ → HBO Max →
  Hulu → Paramount+ → Peacock → Apple TV+ → Crunchyroll → Discovery+ → Canal+ →
  everything else), so the My Media hub + Libraries show services first.

### 2026-10-16 (v3.1) — Playlist-row edge cache (per-device)

Every playlist row was fetched TWICE per boot (first paint + the settings-apply
reload) and cold again on each relaunch; rows took 0.4-2.8s each under the boot
wave. The `/Playlists/{id}/Items` location now edge-caches at nginx (zone
`aios_api`, see `nginx-playlists-route.snippet.conf`):

- **Key** = canonical URI + args + `$http_authorization`. This path has NO
  per-user uid (unlike rows/bar/children), so the auth header is the per-user
  discriminator: entries are per-DEVICE and never shared across members (no
  UserData bleed). Verified: same token MISS->HIT (~15ms); different token
  MISSes its own entry, then HITs.
- **TTL** 1h. Warmer runs (`X-Aios-Warm: 1`) skip read AND store.
- **`proxy_buffering off` blocks cache stores** - this location was created
  with buffering off (SSE habit); stores only began after flipping it ON.
  Keep `proxy_buffering on` here.


### 2026-10-16 (v4) — mainstream taxonomy + 4 fixed rows

**tmdb-search** (86 discover catalogs / 111 total): +8 mainstream top-level
genre pairs (16 views) — Action & Adventure, Comedy, Drama, Sci-Fi & Fantasy,
Horror, Thriller, Romance, Documentaries. Views went 114 -> 130.
(Grounded in Nielsen H1-2026: top streaming titles cluster in sci-fi/fantasy,
drama, comedy, kids, romance; unscripted rising.)

**rows engine (moonfin-rotate.py)**: 8 -> 12 playlist rows. Four NEW fixed
anchor rows after Trending/New Releases/[Most Played]:
Action Fix (Action & Adventure), After Dark (Horror), True Crime Files,
K-Dramas (Korean Movies + K-Dramas). The rotating block (anime + 2 combos +
mood + curated + wildcard) is unchanged; wildcard pool rebalanced — True
Crime and Korean were promoted to permanent rows and replaced by
Documentaries + Romance (pool stays 5: those two + 80s/90s/2000s).
- NOTE: manual `moonfin-rotate.py` runs must be followed by `moonfin-taste.py`
  (the taste job re-splices taste rows onto the new defaults base and rewrites
  per-user files; the 07:00/07:10 cron pair does this automatically).

### 2026-10-16 (v5) — genre-shape edge cache + warmer genre prewarm
- `conf.d/aios-api-cache.conf`: new `$aios_genre` map — shapes carrying `GenreIds=`
  (genre grid pages, genre-chip randoms, "X for You" rows) now cache 3h like
  rows/children (same live-UserData tradeoff; the hourly warmer bounds staleness
  <=1h). Per-item detail (`Ids=`) and played-seed queries carry no GenreIds and
  still BYPASS. Verified live: grid MISS->HIT (0.11s -> 0.04s), detail/seeds BYPASS.
- `aiostreams-warmer.py`: (a) genre-row warm now replays the client-EXACT shape
  (`IncludeItemTypes=Movie,Series&ExcludeItemTypes=Episode&SortBy=CommunityRating,SortName
  &SortOrder=Descending&StartIndex=0&Limit=15&Recursive=true&Fields=F_LONG&GenreIds=...
  &EnableImageTypes=...&ImageTypeLimit=1`) — cache keys are byte-exact `$args`, the old
  simplified shape never matched; (b) new genre-grid prewarm block: page-1 of the top
  `GENRE_PREWARM=30` genres from the client's /Genres list (a cold grid query costs
  1.6-4.2s on the single-threaded app; warmed = HIT ~40ms).

### 2026-10-16 (v6) — searchable libraries + Continue Watching dedupe
- **tmdb-search v1.5.0**: every library is now searchable by name — the 8
  mainstream genre pairs, ALL anime sub-genre pairs, moods, curated, combos,
  decades, streamers (netflix / hulu / disney+ / hbo max / prime / apple tv+ /
  paramount+ / peacock / crunchyroll / discovery+ / canal+), plus "new
  releases" (rolling window, computed per request) and "trending". Suffix
  handling now RECURSES, so "slice of life shows" / "anime horror shows" /
  "netflix movies" all resolve. Two fixes: (a) `_search_term()` — segments are
  percent-decoded before parsing, so splitting on '&' truncated terms
  ("law & order" -> "law", "sci-fi & fantasy" -> "sci-fi"); the term is now
  taken from its own segment whole. (b) `anime-romance-shows` was empty — TV
  has no TMDB genre 10749; series side is now keyword 9840. Smoke suite:
  **22/22** (manifest assert updated 23 -> 111 catalogs; the deep sweep covers
  all 109 catalogs).
- **aiostreams-resume-filter.py** (NEW sidecar, port 3005, systemd unit
  `aiostreams-resume-filter`): nginx routes `.../UserItems/Resume` through it.
  It keeps ONLY the first entry per series — the list is LastPlayedDate
  descending, so first == most recently watched episode — which makes the
  merged "Continue Watching & Next Up" row show ONE card per show (was: every
  partially-watched episode). Non-episodes keep unique Ids; any parse problem
  passes through untouched; fail-open to :3000 (upstream `aiostreams_resume`
  with 3000 backup); CORS headers preserved. Verified live: 7 -> 3 items.
- **nginx**: upstream `aiostreams_resume` + location
  `~* "(useritems|users/[^/]+/items)/resume"` ->
  `snippets/aiostreams-resume-dedupe.snippet.conf`. Vhost backup:
  `/root/aiostreams-site.bak-resumededupe-20261016`.

### 2026-10-16 (v7) — taxonomy expansion (~47 new catalogs) + genre-chip prewarm
- **tmdb-search v1.6.0** — 22 genre/theme extensions + 3 anime sub-genres;
  total **158 catalogs (133 discover)**, media-server views 130 -> 177. New:
  Animation, Family & Kids, Crime, Mystery, History, War & Politics, Western,
  Musical, Reality TV, Sitcoms, Sports, Based on a True Story, Heists & Cons,
  Spies & Espionage, Time Travel, Space, Zombie, Coming of Age, Supernatural,
  Medical, Detective, Stand-Up Comedy; anime: Drama, Mystery, Supernatural.
  All keyword ids verified live against TMDB (`sitcom` 193171, `stand up
  comedy` 9716, `based on true story` 9672, `heist` 10051, `spy` 470, `time
  travel` 4379, `space` 9882, `zombie` 12377, `coming of age` 10683,
  `supernatural` 6152, `medical drama` 208788, `musical` 4344, `detective`
  703, `history` 282633; `sport` 6075 already known). Single-sided where the
  other side is thin/meaningless: Stand-Up Comedy (movies), Reality TV +
  Sitcoms (series). New search phrases: sitcoms, based on a true story, time
  travel, zombies, reality tv, stand up comedy, kids, family & kids, medical,
  detective, spies/espionage, heists, coming of age, supernatural, sports,
  musical(s), anime drama/mystery/supernatural.
- **JELLYFIN_MAX_LIBRARIES** 150 -> 250 (`/opt/aiostreams/.env`; needs a
  container recreate, not just restart).
- **moonfin-rotate.py**: WILDCARD_POOL 5 -> 27 (new pairs join the daily
  feature rotation; today's pick was already "Coming of Age"); ANIME_POOL
  10 -> 13; pools may be single-sided now — `view_ids()` returns [] for a
  missing side and `pair_display()` titles the row.
- **aiostreams-warmer.py**: genre-chip pass — the Genres row renders one
  `SortBy=Random&Limit=10` preview per genre tile (~27/rebuild, previously
  only warmed on visit); the warmer now replays the exact client args for the
  top genres every run. `/Genres` discovery fetch Limit 15 -> 40 so grid +
  chip passes cover the whole clean genre list.
- Ops: recreating the aiostreams container while the :13 warm is running =
  its children phase eats 502s from the booting app (re-warms next hour, or
  run the warmer manually once). First warm after a restart re-resolves the
  app's internal caches — ~5min once, then back to ~1min. Cache probe recipe
  (mount lane): mount token in the PATH + a real AccessToken in the
  Authorization header, then read `cs=` from the access log.

### 2026-10-16 (v1.6.1) — taxonomy accuracy audit + colloquial search terms
- **audit-taxonomy.py** (new, re-runnable): verifies every keyword/genre id
  against TMDB's official names, samples each live catalog's top items and
  checks them against the catalog's OWN filter via per-item TMDB metadata,
  and checks the playlist rows in `rows.json` against the row theme.
- **Audit results (2026-10-16)**: 27/27 keyword ids + 23/23 genre ids correct;
  18/18 sampled catalogs 100% pass (incl. the noisy keyword cats); all rows
  pass their own filters. Only finding: the row titled "Action Fix" carried
  Action&Adventure content (adventure-only titles included by design of the
  28|12 filter) -> row renamed **"Action & Adventure"** in moonfin-rotate.py.
- **tmdb-search v1.6.1**: colloquial terms `cartoon/cartoons -> animation`,
  `scary -> horror`, `funny -> comedy` (they were falling through to literal
  title search, e.g. "cartoons" returned obscure shorts, "cartoons shows" 0).
  Verified via the aios lane: "cartoons" -> Toy Story 5, Simpsons, Zootopia 2,
  Doraemon. Suite 27 -> **29/29** (intent-cartoons, intent-scary added).

### 2026-10-16 (v1.7.0) — Ghibli + Chinese families, misspell rescue, branded tiles
- **tmdb-search v1.7.0** — 161 catalogs (136 discover); media-server views
  177 -> 180. New catalogs: **Studio Ghibli** (`with_companies=10342`,
  movies; 82 live), **Chinese Dramas** (zh + `18|10749`, v50; 64 live) and
  **Chinese Movies** (zh + `18|53`, v100), mirroring the K-Dramas/Korean
  pair. Search phrases: ghibli/studio ghibli, cdrama(s)/chinese drama(s),
  chinese (+movies/films/shows/series/tv). `INTENTS["chinese"] =
  (movies, cdramas)` so a bare "chinese" query gives both sides.
- **Misspell rescue (the "Sprited Away" fix)**: TMDB search is strict — one
  misspelled token = zero results (probed live: "sprited away", "intersteller",
  "godfater", "avengars endgame" all return []). Two-stage fallback in
  `metas_for`, only on zero-result first pages: (1) `fuzzy_intent()` —
  difflib close-match over PHRASE_MAP (>=0.82) so "chines drama" -> cdramas,
  "gibli" -> ghibli, "cartons" -> animation; (2) `_fuzzy_title()` — pools TMDB
  hits for each query word plus each word's 2-char-shortened prefix (<=5
  calls), ranks by SequenceMatcher similarity vs the full query, keeps >=0.5.
  "sprited away" -> Spirited Away (the "away" pool provides the candidates),
  "intersteller" -> Interstellar (the "interstell" prefix probe).
  Verified through the real aios lane: "sprited away"/"intersteller" resolve,
  "studio ghibli"/"cdrama" return the exact families.
  ⚠️ The RESCUED result is what gets cached — caching the raw empty strict
  result first short-circuits the rescue for the next CACHE_TTL (bit once).
  Suite covers it with a repeat call (`fuzzy-sprited-away-repeat`).
  ⚠️ aios caches search-catalog responses ~6h in memory; after fixing a
  search bug, restart the aios container or the old results keep serving for
  the same term.
- **Branded My Media tiles**: aios maps a catalog's `poster` field onto the
  view's ImageTags (`packages/core/src/jellyfin/dto.ts` buildView ->
  imageTagsFor), and every Moonfin layout path falls back to
  `_resolvePrimaryImageUrl` — so ONE manifest field per catalog puts the logo
  on the tile at the next client relaunch, for every platform/member.
  `DEEP_CATALOGS` entries now carry
  `poster: https://aiostreams.mysweetpea.cc/logos/<slug>.png` (21 streamer
  tiles; all verified `logo=Y` in /UserViews + image fetch 200 PNG through
  the aios image route). Tiles are generated by `make-logos.py` (TMDB
  provider logos -> 640x360 #0B0D12 canvas via ffmpeg; Canal+ needs the FR
  provider list) and served by vhost `location ^~ /logos/`
  (files in /var/www/aiostreams/logos/, 7d cache; insert script
  `nginx-logos.py`; vhost backup /root/aiostreams.bak-logos-20261016).
  ⚠️ backups must NOT stay in sites-enabled (duplicate `upstream` emergency —
  move backup files to /root). The 6 non-tsf tiles (Netflix Top 10, New
  Releases, Trending/Top) belong to other addons and stay text-only.
- **Tile alternation**: `reorder-media-tiles.py` rebuilt the enabled streamer
  block of catalogModifications as type-alternating rounds — Netflix Movies,
  Hulu Shows, Crunchyroll Movies, Disney+ Shows, Prime Movies, HBO Max Shows,
  Paramount+ Movies, Peacock Shows, Apple TV+ Movies, Discovery+ Shows,
  Canal+ Movies, then the reverse sides — so neighbouring tiles never repeat
  a service. Dry-run by default; `--apply` PUTs the config (backup
  /tmp/aios-ud-prereorder.json). Views follow the mods order for referenced
  catalogs; takes effect on the next aios restart.
- Suite 29 -> **39/39** (intent-ghibli/cdrama/chinese-movies, cat-ghibli,
  cat-cdrama, fuzzy-sprited-away + repeat, fuzzy-intersteller,
  fuzzy-intent-cdrama, fuzzy-no-false-positive; manifest-161 asserts 161
  catalogs and the 21 poster fields).

## Series ChildCount fix + single lane (2026-10-17)

AIOStreams puts the EPISODE total in `ChildCount` on a Series item, but Jellyfin
semantics are `ChildCount` = number of seasons — Moonfin renders it as "N Seasons",
so Bob's Burgers showed "317 Seasons".

`aiostreams-pi-filter.py` now rewrites `ChildCount` on single-Series detail
responses to the real season count from `/Shows/{id}/Seasons` (6h in-memory cache).
Consequence: the UA lane switch was removed — **every client goes through the
sidecar** (`map $http_user_agent $aios_pi_lane { default "aiostreams_pi"; }`).
Natives still pass byte-identical except for this fix; browsers still get the
H.264-only MediaSources filter. Cold first-open of a big show costs up to ~1s
(season enumeration); warm is ~50ms. Self-check: `python3 aiostreams-pi-filter.py --selftest`.

Verify: `curl -sk "https://aiostreams.mysweetpea.cc/jellyfin/Users/<uid>/Items/<seriesid>?Fields=ChildCount,RecursiveItemCount" -A "Mozilla/5.0 (compatible; Moonfin/2.7.0)" -H "Authorization: MediaBrowser Token=\"$TOK\""`
-> ChildCount = seasons, RecursiveItemCount = episodes.

## Search window 20 -> 55 per catalog (2026-10-17)

`SEARCH_WINDOW = 55` + `discover_window()`: intent searches ("crime shows", "anime")
now return 55 metas per catalog per request instead of 20 (TMDB pages are 20, so a
window spans 3 pages). Windows are index-based, so skip=0 / skip=55 never overlap
or gap. Plain title searches keep 20 (TMDB rarely has more).
Verified through aios: `SearchTerm=crime shows` -> 109 items (54 movies + 55 series).
aios caches search 6h in memory - restart the `aiostreams` container after changing
search behaviour, or old results keep serving.

## My Media tile logos = 2:3, and the AR that makes them render (2026-10-18)

Moonfin's `_resolveRowImageUrl` refuses to draw landscape art on a My Media
poster tile: `PrimaryImageAspectRatio >= 1.0` returns **null**, so the tile
renders as an empty box with just the name (aios reports 1.7777 for every
view). Two halves to the fix:

1. `make-logos.py` now emits **800x1200** (2:3) tiles, logo scaled to 620x620
   so square app icons fill the poster instead of floating small.
2. `aiostreams-pi-filter.py` rewrites `PrimaryImageAspectRatio` to `0.6667`
   for `CollectionFolder` items that carry a primary image. Views now route
   through the sidecar (`location ~* "/(UserViews|Users/[^/]+/Views)$"`).

Verified: all 21 streamer views report 0.6667 and serve 800x1200 PNGs.
Purge `/var/cache/nginx/aios-images/*` after swapping tile art — the cache
is keyed on the tag, which is derived from the unchanged logo URL.

## Case-insensitive sidecar routes (2026-10-18)

Roku's client lowercases every path (`/jellyfin/items/{id}/similar`,
`/jellyfin/genres`, `/jellyfin/items?Ids=`) while Moonfin desktop/mobile send
`/Items`, `/Genres`. Every sidecar location is now `location ~*`; a
case-sensitive `~` silently skips the sidecar and the client gets stock
aiostreams output. Measured on the Roku UA before/after:

| route | before (`~`) | after (`~*`) |
|---|---|---|
| `.../similar` | 12 items (stock cap) | 41 (shim Similar+ v4) |
| `.../genres` | 244 (raw, incl. Day/Week junk) | 27 (filtered) |
| `items/{ep}?fields=MediaSources` | unfiltered, 4K HEVC offered | 17 sources, H.264 only |

Roku also addresses items without the `/Users` prefix, so a lowercase
`^/jellyfin/(?:[^/]+/){0,2}items(/|$)` lane routes that through the pi
sidecar (placed after the Similar/Images/Latest locations so those still win).

## Search window + season counts for batch rows (2026-10-18)

- `tmdb-search.py`: title search now pages TMDB like `discover_window` does
  (`_search_window`, 55/type). Intent queries were already 55; plain titles
  were stuck at 20 per type (40 visible), which is what users read as "the
  cap didn't land".
- `aiostreams-pi-filter.py`: the Series `ChildCount` (seasons) rewrite now also
  covers small `Items[]` batches. Moonfin's detail screen reads the item from
  the batch `Items?Ids=` response, so the single-item rewrite alone left
  "317 Seasons" on screen. Batches over `DETAIL_BATCH_MAX = 8` series are
  skipped on purpose: browse rows carry 25+ series and never render
  seasonsCount, so a big row would cost 25 lookups for nothing.

## Playback fixes (2026-10-18)

**Roku crash**: the Roku UA ("Roku/DVP-15.3") was not in any filter class, so it was
offered all 25 sources with the 4K HEVC 10-bit MKV first — the player dies on it.
`_limited()` now includes Roku -> H.264 only (verified 25 -> 17 sources, top = 1080p AVC).

**Mobile/TV bitrate cap**: cold usenet throughput is ~1.5-2.3 MB/s (~16 Mbps), so a
19 Mbps 4K source can never feed a phone. `MOBILE_TV` UAs (Roku/CFNetwork/Darwin/
Dalvik/okhttp) now drop sources above `BITRATE_CAP = 12 Mbps` (list is never blanked;
desktop Dart/VLC/mpv untouched). Verified iOS 25 -> 18, top = 4K HEVC 7.7 Mbps.

**Read-ahead**: `/opt/aiostreams/.env` now sets
`USENET_PERFORMANCE_PROFILE=custom` + `USENET_PREFETCH_SEGMENTS=64` +
`USENET_SEGMENT_DISK_CACHE_BYTES=4000000000` (were 32 / 2GB). A `custom` profile is
required — the `balanced`/`high` presets override the individual knobs. Re-reads of
already-fetched ranges measured 15 MB/s after the change.

## Search window 75/type (2026-10-18)
tmdb-search.py `SEARCH_WINDOW` 55 -> 75 (4 TMDB pages). Titles and intent
queries both use it; verified 75+75 = 150 on every client class.

## Self-hosted meta + persona/PIN correctness (2026-11-08)

- **tmdb-search.py v1.8.0 adds a `meta` resource.** AIOStreams was depending on
  the public `tmdb.elfhosted.com` addon for `tmdb:` meta, which started
  429-ing this VPS (~930 meta failures/day, all at warmer/burst times).
  `/meta/{movie|series}/tmdb:<id>.json` is now built straight from the TMDB API:
  full fields (genres, runtime, ratings, age rating, cast, logo, trailers,
  backdrop) and ALL episodes incl. specials. TMDB caps `append_to_response`
  at 20 resources, so a big show takes base+15 seasons then 15-season chunks
  (Simpsons: 3 calls, 898 episodes, 0.4s). Episode video ids keep the upstream
  `imdb:season:episode` form, so watch-state keys and minted item ids do NOT
  move. `idPrefixes:["tmdb:"]` is required or aios warns per call. Preset
  wiring: `tmdb-addon` is now catalog-only (its Year/Language catalogs stay);
  our custom preset has `["catalog","meta"]`. Since the switch: zero
  "all candidate addons failed" and zero idPrefix warnings. Smoke suite now
  16/16 incl. meta and all 161 catalogs.
- **Rate limiter**: `.env` gained `USER_API_RATE_LIMIT_MAX_REQUESTS=60` +
  `USER_API_RATE_LIMIT_WINDOW=5`. The dashboard's PIN card bursts 5-7 config
  reads/sec and the default 5/5s bucket 429'd the tail (95x 502/day).
  Verified 12/12 rapid reads return 200.
- **compose.yaml**: aios memory 1536M -> 2560M (host has 12 GB, was at 74%).
- **moonfin-for-you.py (new in repo) + moonfin-rotate.py**: personas sign in
  on the MOUNT path (`/<config-uuid>/<encpw>`); the bare lane 401s every
  persona, so taste rows and household Most Played silently skipped members.
  Verified: the persona now gets its own 4 taste rows + layout, and
  `persona login failed` no longer appears in the rotate log.
- **moonbase_lite.py**:
  - `/Users/Me` carries no persona marker, so `is_admin` was True for every
    caller -> any member could call `Admin/PushDefaults`/`Admin/Themes`.
    Now a cached uid->persona directory (service token, 5 min, forced refresh
    on unknown uid) decides admin = primary account only. Fail CLOSED.
  - `/Moonfin/Pin` (+ `/Pin/Verify`, `PUT`, `DELETE`, `DELETE /Users/{uid}/Pin`)
    implements the Moonfin 3.0 ServerPinService contract against pins.json +
    the aios persona lock, with a 5-strike/60s lockout. Lifecycle verified
    end-to-end with a throwaway persona (8/8): issue, verify, rotate (single
    pins entry, no id-vs-name fork), wrong-currentPin 403, clear, enabled=false.
  - `do_PUT` added (BaseHTTPRequestHandler has no default PUT -> 501).
  - Config reads now retry once on 429 (they used to be the 502 source).
  - Provisioning self-heals: an existing persona whose PIN is unrecoverable
    (removed, or pins.json lost) gets a fresh PIN instead of `pin:None`, and
    the avatar-backfill path no longer risks appending a duplicate persona.
  - codec_map.json regenerated from Moonfin 3.0 synced_fields.dart: 336 fields
    (31 new, 3 retired).
  - NEW detail-page surfaces: /Moonfin/Tmdb/Reviews (TMDB user reviews) and
    /Moonfin/Tmdb/PersonLinks (homepage + socials), with the matching Ping
    capability flags. Both verified live (Spirited Away reviews, Tom Hanks
    socials). tmdbAvailable stays FALSE on purpose: the tmdb_* home rows route
    taps to Seerr, which does not exist here.
  - Self-heal guard: Provision only rotates a PIN when pins.json parsed AND
    has no entry, never on a transient read/permission failure.
- **Known upstream timing**: AIOStreams caches the resolved config in-process
  (~5 min), so a newly provisioned persona or a rotated PIN can take up to
  ~5 min to authenticate. The PIN card already tells members to wait+retry.

## Quick Connect is switched off at the edge (2026-11-24)

Moonfin decides whether to show Quick Connect from the **server type**, not a
probe (`packages/server_core/.../feature_detector.dart`: `supportsQuickConnect =>
_isJellyfin`). So every login opens on the code screen even though AIOStreams has
nowhere to approve one. Members cannot find the password form and stall.

The vhost now answers the way a disabled Jellyfin server does:

    location ~* ".../QuickConnect/Enabled$"  { return 200 'false'; }
    location ~* ".../QuickConnect/Initiate$" { return 401 '{"Message":"QuickConnect is disabled"}'; }

Moonfin maps 401 (or any "disabled" body) to `isQcDisabled` and calls
`_selectPassword()` on first load (`lib/ui/screens/auth/login_screen.dart`), so
the login lands on username + password. The "Quick Connect" tab still exists in
the client (only a client patch removes it); tapping it now says it is disabled.

### TV list metadata, Genres= filter, Tizen subtitle default (2026-12-15)

Member report from the Samsung TV (Tizen 4.0): tiny titles/episodes, missing
descriptions, wrong subtitle track, genre cards all the same, no Favorites tab.

- **aios_enrich.py** (NEW, deploy to /usr/local/bin next to the filters): AIOStreams
  list endpoints omit Overview/Genres/RunTimeTicks/ratings/PremiereDate even when
  `Fields=` asks; only `/Items?Ids=` (and GenreIds/detail) are rich. The helper
  batches ids to `/Items?Ids=` (6h cache) and merges the requested fields back.
  Wired into pi-filter `_filter()` and resume-filter `_filter()`.
- **nginx**: added `location ~* "^/jellyfin/(?:[^/]+/){0,2}Items$"` -> pi-filter.
  Uppercase `/Items` list queries (home rows, media bar, genre sample) previously
  fell through to `location /` -> :3000.
- **pi-filter**: answers `/Items?Genres=` via `/Genres` name->id + `GenreIds=`
  (single name = paged passthrough; multi = 8 per genre merged/tagged, 10-min
  cache), because AIOStreams ignores the Genres param (all genres got the same
  alphabetical catalog = same genre thumbnail).
- **pi-filter**: on Tizen `/PlaybackInfo`, repoints `DefaultSubtitleStreamIndex`
  to the best non-forced English TEXT track (AIOStreams was marking PGS or a
  forced subrip default; Tizen cannot map PGS and forced subs show only signs).
- **moonbase_lite.py**: `SCOPE_PINS['tv']` = navbarPosition top, topNavbarStyle
  tabline, homeRowsStyle carousel, homeRowInfoOverlay true, showSyncPlayButton
  false (TV-native layout; the phone v2 push was the 22px-title regression).
  GET `/Moonfin/Settings` now merges PINS + SCOPE_PINS into each scope because the
  Smart-TV auto-pull resolves the raw envelope itself (Resolved was manual Load).

### Default-audio language ordering + usenet library recheck (2026-12-17)

Member reports: Komal's Tizen 4.0 showed Turkish/French-default versions first
(TURG `DUAL` = Turkish default + English second; FW `MULTi` = French default),
and Simrawr's Tizen 5.5 looped ~4 range requests/s for 2h on a 1.02GB FW MULTi
release whose 33-part RAR archive failed at ~251.6-316MB and ~346-471MB
(engine answered `206` then reset with 0 bytes; AVPlay retried until she gave
up).

- **pi-filter default-audio ranking** (`aiostreams-pi-filter.py`): the TV
  profile pins `defaultAudioLanguage=originallanguage` and Samsung AVPlay plays
  the container's DEFAULT track, while AIOStreams' engine sort scores any
  language parsed from the release. `_src_rank` now adds a language tier that
  dominates resolution/audio-codec rank: original (TMDB `original_language`
  parsed from the item Path `tmdb:<id>`, cached 6h; an item-id cache bridges
  the Path-less PlaybackInfo response; `IsOriginal` flag also tier 3) >
  English > unknown > foreign dub. All client classes get it; native desktop
  keeps every source (no codec filtering) but is language-ordered too; the
  list is never blanked or narrowed. Without a TMDB
  answer a foreign default is demoted only when the item has English-default
  sources (an all-Japanese anime list keeps its Japanese-first order).
  Verified live: Komal S2E3/4/5 -> playWEB English `[0]` (was TURG Turkish);
  Simrawr Brooklyn S5E1 -> ViSUM 1080p English `[0]` (was FW French MULTi);
  Death Note S1E6 -> hallowed Japanese `[0]` preserved (TMDB tv 13916 = `ja`).
  Backup `/usr/local/bin/aiostreams-pi-filter.py.bak-20261217-langrank`.
- **usenet library recheck enabled**: `/opt/aiostreams/.env` gained
  `USENET_RECHECK_SCOPE=all` (backup `.env.bak-20261217-recheck`; container
  recreate to re-read env). The built-in `usenet-library-recheck` task (every
  5 min, sample 64 articles, concurrency 2) previously skipped playback-added
  entries; degraded entries are hidden from results/resolves under the strict
  damage policy. Verified: first runs flagged
  `Hazbin.Hotel.S02E03...playWEB` degraded; manual run endpoint
  `POST /api/v1/dashboard/tasks/usenet-library-recheck/run` returns
  `checked/failed/degraded/clean/inconclusive/skipped`.
- **RAR-payload corruption is invisible to article checks**: the 33-part
  password-RAR FW MULTi release passed even a full recheck
  (`sampled:1425 total:1425 missing:0 lost:0 unplayable:0` -> `clean`) while
  stream range reads reset at RAR volume boundaries (~251.6-316MB,
  346-471MB): 206 headers then 0 bytes, which makes AVPlay retry ~4/s forever.
  Marked `defective` via `POST /api/v1/dashboard/blocklist/mark`
  (`releases: [["wd1:327bec2fead5caefb507e3985da4e8c6","nh1:305ca52d42eb9b33dccbbe4794e29579af6ad23d"]]`)
  and the library row `status='failed', error_code='archive_damaged',
  next_check_at=NULL`. Verified: Brooklyn S5E1 detail no longer lists FW
  (`MULTi` absent, 17 sources still), and the old failing `/api/v1/debrid/playback`
  URL now failovers 307 -> ViSUM and returns 206 bytes. Lesson: probe source
  ranges (0/mid/end + around any boundary) before blaming the client; a
  0-byte 206 loop in `aiostreams.access.log` + repeated `Videos/<id>/stream`
  302s is the signature.

### Tizen pixelation/audio-cut fix: >30 subtitle tracks + unpinned PlaybackInfo (2026-12-18)

Komal's Tizen 4.0 reported audio cutting out then video pixelating every
10-15s, same position on rewind. Evidence from the access log + stream_sessions:
- Every version she abandoned after ~2 min was a 1080p/720p MKV with **31-42
  embedded subtitle tracks** (playWEB/Sylix 1080p = 31, STC = 42; playWEB/sylix
  720p = 32).
- Every version she watched to the end had **<=30 subtitle tracks**: EDITH
  S2E5/6 = 30 (1080p), FLUX S2E5 = 30 (metadata shows 25), mSD 480p = 1.
- The Smart-TV client already encodes `TIZEN_TEXT_TRACK_LIMIT = 30` in
  `tizenTrackUtils.js`; AVPlay exposes at most 30 text tracks. On Tizen 4.0 a
  container carrying 31+ text tracks glitches on subtitle-cue boundaries
  (audio drop + macroblocking; rewinding reproduces the same cue).
- Full-file ffmpeg decode of playWEB/FLUX/EDITH/mSD through the engine returned
  0 decode errors; playWEB S2E5 and FLUX S2E5 have **identical video packets**
  (39895 pkts, same sizes/timestamps), so the transport/source bytes are clean
  and the failure follows the container's subtitle count.
- The same log showed Moonfin Smart-TV's unpinned play path (`selectMediaSource`
  when no MediaSourceId is sent) overriding server order: it scores EAC3 above
  AC3 and width above language, which made Simrawr's Tizen 5.5 play the
  French-default FW release again despite pi-filter ranking ViSUM first.

**pi-filter changes** (deployed 2026-12-18, backup
`/usr/local/bin/aiostreams-pi-filter.py.bak-20261218-tizsub`):
- `TIZEN_MAX_TEXT_TRACKS = 30`: `_src_rank` returns None for Tizen sources with
  >30 `MediaStreams` subtitle entries, so detail lists and ranking drop them
  when a <=30-track source exists (never blanks: if every source is over the
  cap the list is unchanged). Other classes keep all sources. **Waived** in
  `_fix_media_sources` when the cap would leave no dual-audio (compliance
  class 4) source at all — e.g. Firefly Wedding, whose dual 1080p releases all
  carry 31-33 text tracks while the in-cap sources are sub-only or a
  Japanese/Portuguese DUAL: those capped class-4 sources are ranked back in
  (`subs_cap=False`).
- `_trim_unpinned_playbackinfo`: on `/PlaybackInfo` without an explicit
  `MediaSourceId` (body or query), return only the ranked `[0]` and set
  `MediaSourceCount=1`. Pinned requests from the detail version picker keep
  the full source. This forces every client (Tizen/webOS/Roku/Core phone/desktop)
  to start the source the server ranked, instead of letting Smart-TV's local
  scoring reorder.
- Verified live (Tizen 4.0 UA, Komal token): unpinned S2E5 -> EDITH 1080p
  (30 subs), S2E6 -> EDITH 1080p (30), S2E7 -> mSD 480p (2), S2E8 -> mSD 480p
  (2); detail lists show 12/14 sources after >30-sub removals; pinned
  PlaybackInfo still returns the chosen version; Simrawr Tizen 5.5 S05E09
  unpinned -> ViSUM 1080p (14 subs; FW gone); iOS phone unpinned -> its own
  English playWEB top source (phone keeps >30-sub sources).

### Roku no-audio fix: select sources by the client's own DeviceProfile (2026-12-18)

Mama's Bedroom Roku (`Roku Express 3900X`, Roku OS 16.0.4, Moonfin for Roku 3.2.0)
played every title with video and **no audio**. Evidence:

- Access log: every play went `PlaybackInfo` -> `/api/v1/debrid/playback` ->
  `/api/v1/engine` 200/206 (tens of MB served), `/Sessions/Playing` 204 — the
  file was delivered and the Roku was playing it.
- Every source the engine offered for her titles was **E-AC-3 5.1** (some DTS-HD
  MA / TrueHD) in H.264; the few AAC releases were HEVC. ffmpeg on the streamed
  bytes: `eac3, 48000 Hz, 5.1(side), 640 kb/s`, audible signal (-31 dB mean).
- The Roku's own `roDeviceInfo` answers (read by installing the dev channel
  `roku-audiodiag/` — dev mode was already on — launching `/launch/dev`, reading
  the console on tcp/8085):
  - `GetAudioOutputChannel() = "Stereo"`
  - `CanDecodeAudio`: `aac 2=Y 6=N 8=N`, `mp3 2=Y`, `flac/opus/vorbis/alac/pcm 6=Y`;
    **`ac3 2/6/8=N`, `eac3 2/6/8=N`, `dts=N`** (also with Container "mkv")
  - `GetAudioDecodeInfo()` lists AAC/ALAC/FLAC/LPCM/MPEG/OPUS/VORBIS/WMA/WMAPRO —
    **no Dolby entry at all**
  - `CanDecodeVideo`: `mp4/mkv/ts h264=Y mpeg4 avc=Y mpeg1=Y`, `mkv vp9=Y`,
    **`hevc=N`** everywhere
  So Moonfin's `getDeviceProfile()` (built from those calls) claims no AC3/EAC3/
  DTS/TrueHD and no HEVC. AIOStreams has **no transcoder**, so a DD+/DTS H.264
  file can never produce sound on this box; the only server-side lever is to
  pick a source whose audio the device says it decodes. The old static Roku
  row in pi-filter (`AUDIO_OK["roku"]` = Tizen's, incl. eac3/ac3) overrode that.

**pi-filter changes** (deployed 2026-12-18, backups
`/usr/local/bin/aiostreams-pi-filter.py.bak-20261218-rokuprofile{,2}`):
- `_profile_caps(DeviceProfile)` -> per-container `{video, audio}` codec sets
  from `DirectPlayProfiles` + `AudioChannels`/`Width`/`Height` `LessThanEqual`
  limits from `CodecProfiles` + `MaxAudioChannels` from `TranscodingProfiles`
  (`out_maxch`). Codec aliases avc1/hvc1/ec-3 normalised.
- `_caps_from_body` reads the `DeviceProfile` every client posts in the
  `PlaybackInfo` body; `_caps_store` remembers it per auth-token hash (6 h TTL,
  400 entries) so later **detail GETs** (no body) rank with the same device;
  one journal line per new profile: `pi-filter: device profile <hash6> mkv
  audio=[...] video=[...] maxch={...} out=2`.
- `_source_playable(ms, caps)` -> True/False/None (container, video codec,
  Width/Height, audio codec, AudioChannels). `_src_rank(..., caps)` drops
  `False` sources: for Roku the profile **replaces** the static audio row
  (audio support is the TV's, not the platform's); Tizen/webOS/phone/browser
  keep their hard class lane as an upper bound (intersection). With a profile
  the Roku's H.264-only lane is lifted for detail/list filtering (the profile's
  own video codec + size limits decide), bitrate cap kept.
- `_profile_fix_playbackinfo`: if the pinned PlaybackInfo source is `False` per
  the device profile, fetch the raw item detail from upstream, re-rank with
  class+profile and substitute `MediaSources[0]` (the Roku plays
  `MediaSources[0].Path` straight from the answer — `Protocol: Http` — so no
  client change is needed). Never blanks: no playable candidate = unchanged.
- Static `AUDIO_OK["roku"]` corrected to the measured set:
  aac/mp3/mp2/pcm/lpcm/wav/flac/opus/vorbis/alac/aiff (no ac3/eac3/dts), so the
  detail list is right even before a device's first PlaybackInfo.
- Verified live with the measured profile: B99 S5E14 detail + pinned
  PlaybackInfo -> `a6d10c59…` `Brooklyn Nine-Nine S05E14 1080p ALL4 WEB-DL
  AAC2.0 H.264-FUZEER`; detail [0] is that AAC source. Heron: no playable
  source exists (all H.264 releases are DD+/DTS/TrueHD; AAC releases are
  HEVC) -> unchanged. Tizen detail unchanged (EAC3 first); desktop unchanged.

**Video fallback (2026-12-18, same day):** after the audio fix the Roku detail
list for a title with NO fully playable source (The Boy and the Heron: every
H.264 release is DD+/DTS/TrueHD, the only AAC releases are 4K HEVC) became the
3 HEVC+AAC sources (the static row kept HEVC, `_filt_obj(require_h264)` cannot
blank a list whose every entry is HEVC) -> `MediaSources[0]` = 4K HEVC
`…DV.HDR.2160p.x265.7.1.aac.VMAF96-Rosy`, bytes flowed but the 3900X cannot
decode HEVC -> stuck loading spinner. Fix: `_video_playable(ms, cls, caps)`
(profile video codec + Width/Height limits; class lane H.264 for
roku/phone/browser otherwise) now gates `_src_rank` for every class, and when
no fully-playable source exists `_fix_media_sources` falls back to the best
**video-playable** source (wrong video = spinner, wrong audio = silent).
`_profile_fix_playbackinfo` also swaps a pinned source whose video the device
cannot decode for the video-playable fallback (logged `playbackinfo swapped
a686df25 for a69c6c67 (roku)`). Verified: Heron detail -> 1080p H.264 DD+
only; pinned Rosy HEVC pin -> swapped to `a69c6c67`; B99 -> still the
H.264 AAC source; Tizen list unchanged. Backup
`/usr/local/bin/aiostreams-pi-filter.py.bak-20261218-rokuvideo`.

**Retry bodies (2026-12-18 23:52):** after a failed play Moonfin Roku retries
`PlaybackInfo` on its "force transcode" route: `DeviceProfile.DirectPlayProfiles`
is empty and the real capability list is in `SiloDirectPlayProfiles`, and
BrightScript serialises those two keys **lowercased**
(`directplayprofiles`, `silodirectplayprofiles`) — so the first retries after
the swap parsed to no profile and the app looped on the HEVC source every ~35s.
`_profile_caps` now reads DeviceProfile keys case-insensitively (`_ci`) and
falls back to `SiloDirectPlayProfiles` when DirectPlayProfiles is empty.
Verified live on the Roku: retry 23:52:36 -> profile `0df273` ->
`swapped a686df25 for a69c6c67` -> streamed
`The.Boy.and.the.Heron.2023.BluRay.1080p.DDP.5.1.x264-hallowed.mkv` ->
`/Sessions/Playing` 204 at 23:52:57 (video plays; audio still silent: DD+).

### Roku: the working release was below the 25-version cap (2026-12-19)

Question: do the indexers have a release the Roku can play (H.264 + non-Dolby
audio)? **Yes.** AIOStreams `/api/v1/search?type=movie&id=tt6587046` (admin
basic auth uuid:password) returns 169 streams for The Boy and the Heron,
including:
- `The.Boy.and.the.Heron.2023.DUBBED.720p.AMZN.WEBRip.800MB.x264-GalaxyRG`
  (a6abdfff) — H.264 + AAC 2.0 eng, 4 subs, 846 MB
- `…DUBBED.720p.AMZN.WEBRip.x264-LAMA` (a62beafd) — same
- `…1080p.TVBU.Web-DL.[TR-JA].AAC2.0.H.264-TURG` (Turkish/Japanese only),
  `…1080p.WEBRip.5.1-WORLD` (AAC 5.1 = 6ch > Roku's aac 2ch cap)
The Jellyfin detail only offers **25 versions** (`jellyfin.maxVersions` schema
default 25, env `JELLYFIN_MAX_VERSIONS`, per-user `userData.jellyfin.maxVersions`
capped by it) — `media.js offeredSources()` slices the sorted streams to that
cap — so the 720p AAC releases (positions ~52/53) never reached the Roku.

Fix, live, no restart: DB instance setting `jellyfin.maxVersions = 60`
(`settings` row `jellyfin.maxVersions` = `60` + `settings_version.version + 1`;
the `settings-sync` task reloads within 30 s — default
`SETTINGS_REFRESH_INTERVAL=30`). Detail raw 332 KB / **gzip 24 KB** at 60
sources. Tizen/iOS/desktop tops unchanged (Tizen 16 sources, [0] a69c6c67
1080p DD+; desktop 37, [0] 4K HEVC TrueHD).
Also `_src_rank`: with a Roku profile, a source whose audio codec is unknown
(`None`) is no longer treated as playable while a known-good source exists
(720p H.264 AAC beats 1080p H.264 unknown-audio; `video_only` fallback still
keeps unknown-audio sources when nothing better exists).
Verified: Roku detail -> `[a6abdfff, a62beafd]` (720p H.264 AAC 2.0); pinned
PlaybackInfo for a69c6c67 / a686df25 -> swapped to a6abdfff; stream probe 206
`video/x-matroska`, EBML header. Backup
`/usr/local/bin/aiostreams-pi-filter.py.bak-20261219-rokuunknown`.

**Dynamic source pool (2026-12-19):** the 60 cap is no longer load-bearing —
`_profile_fix_playbackinfo` now falls back to the **uncapped** stream list when
the offered versions have nothing this device can fully play:
`_search_id(item)` builds the Stremio id (`tt...` movie; `tt<s>:<season>:<ep>`
episode from `Path /series/<tt>/...`), `_search_streams()` GETs
`/api/v1/search?type=…&id=…` on the local AIOStreams with admin basic auth
(`/opt/moonbase-lite/config.json` uuid:password, 10 min cache),
`_ms_from_stream()` turns a search stream's `parsedFile` (videoIndex, encode,
audioTracks|audioTags+audioChannels, subtitleTracks) into the Jellyfin
MediaSource shape (Path = stream url, Protocol Http, md5 Id), and
`_search_pick()` ranks those with the same `_src_rank` + `_source_playable`
rules. Order: offered list fully-playable → search pick → video-only swap.
`_source_playable`/`_video_playable` now return False for a container the
device profile never listed (was None = pass). Verified: with the offered list
trimmed to Dolby/HEVC-only (simulated 25 cap), PlaybackInfo swapped to the
synthesized `The.Boy.and.the.Heron.2023.DUBBED.720p.AMZN.WEBRip.800MB.x264-GalaxyRG`
(H.264 1280 + AAC 2.0 + 4 subs, stream probe 206 video/x-matroska); episode
`tt2467372:5:14` search pick = `…1080p.ALL4.WEB-DL.AAC2.0.H.264-FUZEER`.
Backup `/usr/local/bin/aiostreams-pi-filter.py.bak-20261219-searchpick`.

**Residual:** titles whose only H.264 releases carry DD+/DTS/TrueHD stay silent
on this Roku until either a non-Dolby H.264 release exists or a server-side
audio transcode lane is built (not in the stack). The Roku's digital output is
Stereo (TV EDID stereo); `CanDecodeAudio` still says no Dolby, so the Roku has
no Dolby decoder for this setup.

## VPS nginx configs captured in this directory

Copies of the live VPS nginx files (were VPS-only until the 2026-12-18 DR audit):

- `nginx-main.conf` — `/etc/nginx/nginx.conf` (defines `log_format jellyfin_time` +
  the `authburst` limit zone; includes `modules-enabled/*` for brotli)
- `nginx-jellyfin-site.conf` — `/etc/nginx/sites-available/jellyfin`
  (`media.mysweetpea.cc` → `192.168.20.210:80` via NetBird)
- `jf-ratelimit.conf` — `/etc/nginx/conf.d/jf-ratelimit.conf` (login brute-force guard)
- `nginx-aiostreams-site.conf` — `/etc/nginx/sites-available/aiostreams` (byte-identical to live)

Generated on the VPS (do not hand-edit; regenerated by `msp-view-logos-gen.py` /
`vps-update.py`): `msp-view-logos-map.conf`, `msp-view-logos.conf`,
`aiostreams-latest-excludes.subfilter.conf`.

## Play-lane hardening from the Gemini audit (2026-12-29)

Rewrote the version-selection core around one `_inspect_source()` feature pass
plus unified `_video_ok` / `_audio_ok` / `_src_rank_info` checks (the old
`_source_playable`, `_eng_tracks`, `_dual_audio_only`, `_group_bonus` helpers are
compatibility wrappers now). Fixes:

- Dolby Vision-only check runs before the DeviceProfile branch, so a cached
  profile can no longer let DV Profile 5 through on Tizen.
- Audio codecs are aliased (`ec-3`, `ac-3`, `mp4a`, …) before `AUDIO_OK`/ranking.
- `_fix_tv_subtitles` runs after the PlaybackInfo swap and unpinned trim.
- Comma-separated containers and `CodecProfiles` codec lists are split.
- Tizen >30-subtitle fallback prefers an audio+video playable source before a
  silent video-only source.
- Non-English compliance tiers: unsubbed original-default releases rank below
  720p subbed and 1080p English dub+subs; TV default-track demotion for comp=1.
- Native desktop ranks TrueHD/DTS lossless above EAC3; tvOS/macOS/Android TV are
  `native_tv` (HEVC/4K allowed on a cold caps cache, phones stay H.264-only);
  Tizen/webOS keep the H.264 lane through `_limited`.
- Synthesized Search API MediaSources no longer fabricate `h264` when `encode`
  is missing; they carry real `IsForced`/`IsTextSubtitleStream`, container,
  visual tags and `aiostreams` metadata. `_search_pick` honors the class
  bitrate cap; single-source PlaybackInfo still reaches the Search fallback.
- `_norm_lang` handles BCP-47 and TMDB/Search codes; image subs (even with
  `IsTextSubtitleStream` unset) and English commentary audio do not count.
- `_orig_lang` reads `ProviderIds.Tmdb`/IMDb paths; `_prime_item_orig` reuses
  the fetched item (no duplicate upstream roundtrip); trust groups are
  case-insensitive and strip `-AsRequested`/`-Obfuscated`.
- Bounded LRU TTL caches with single-flight replace the `.clear()` cliffs;
  `_token_key` includes `DeviceId`.

Selftest extended with regression cases. Standalone ranking fixtures live in
`test_ranking_fixtures.py`: run `python3 -m unittest test_ranking_fixtures.py`
from this directory (compliance order, desktop resolution, Tizen 30-track
waiver, Roku unknown-video/Dolby drop + AAC keep, Tizen DV drop, trusted-group
tie-break, dual-audio hint, Tizen default-subtitle repoint). Live probe: Tizen item `b246284a`
unpinned PlaybackInfo → single source `a684a7fe` (`orig=ja`), default English
ASS subtitle. Backup `/root/aiostreams-pi-filter.py.bak-20261229-gemini`.

Not applied: the suggested AIOStreams `preferredLanguages` / `sortCriteria`
reorder — it reverses the 2026-12-15 language-order tuning, so measure it on its
own before changing the engine.

## Library catalog out of search (2026-12-30)

Searching any title also searched AIOStreams' built-in **Library** addon catalog
(`lib1a2c.aiostreams::library.aiostreams`, the usenet-downloads library — 4,330
entries). Its items come back as `Series` named after the release file
(`The.Office.US.S03E13.The.Return.Extended.1080p...`), so "The Office" returned
~20 fake series next to the real ones. Data-driven, not a code regression: The
Office episodes entered the library 2026-12-28..30.

Fix = a `catalogModifications` entry (the same switch as the brand catalogs'
`disableSearch`), applied 2026-12-30 via `PUT /api/v1/user`:

    {"id": "lib1a2c.aiostreams::library.aiostreams", "type": "library",
     "name": "AIOStreams", "disableSearch": true, "enabled": true}

- Catalog id = `lib` + sha256("AIO")[:4] + `.aiostreams::library.aiostreams`
  (preset instanceId `lib`, identifier = service shortName `AIO`); its view id
  `a2f5007d714018b77f71ae5a7916c44f` is the "AIOStreams" UserViews entry.
- Verified after: search "The Office"/"Firefly"/"Breaking Bad"/"Mandalorian"/
  "Haikyuu"/"Death Note" → 0 `/aiostreams/library/` items; IncludeItemTypes and
  excludeItemTypes shapes, Core suggestion shape and `/Search/Hints` all clean;
  the AIOStreams view still browses (library kept, just not searchable).
- Backup: `/root/aiostreams-userdata-backup-20261230-libsearch.json`.
- Not done: hiding the AIOStreams view from UserViews (catalog still enabled).

**tmdb-search backlog (same day):** the Gemini-4 bounded server (64 workers)
blocks the accept loop on its semaphore while socketserver's default listen
backlog is 5, so a search burst (199 meta requests at 16:50 UTC) read as 10 s
`ConnectTimeoutError ... tmdb-search:3010` in the aiostreams log and 97
`proxy error (timed out)` in pi-filter. `request_queue_size = 256` on
`_BoundedThreadingHTTPServer` queues the burst instead. Backup
`/root/tmdb-search.py.bak-20261230-queue`.

## Robustness round 5 (2026-12-30, after the Gemini-4 audit)

Two production jobs were down since the 2026-12-29 lock changes; both fixed:

- **moonfin-for-you failed to save for every member** (07:20 run, 8/8
  `FAILED: PermissionError ... '/tmp/moonfin-users.lock'`). Cause:
  `fs.protected_regular` (Ubuntu default) denies a root `O_CREAT` open of a
  file owned by another user (ubuntu, created by moonbase-lite) in a sticky
  world-writable dir. The shared users lock moved to
  `/opt/moonbase-lite/data/.users.lock` (ubuntu-owned, non-sticky) in
  moonbase_lite.py, moonfin-for-you.py, moonfin-taste.py.
- **moonfin-rotate never ran via cron**: root cron wrapped it in
  `flock -n /tmp/moonfin-rotate.lock` while the script now takes the same lock
  itself -> "another moonfin-rotate instance holds the lock; exiting" at 07:00.
  The cron wrapper is gone (script lock stays); backup `/root/crontab.bak-r5`.
  Manual `moonfin-rotate.py --dry-run` still works.

Hardening:
- `request_queue_size = 256` on the bounded servers (genre-filter,
  resume-filter, moonbase-lite) and on pi-filter's ThreadingHTTPServer: same
  backlog-5 accept-block SYN drop that hit tmdb-search (already fixed there).
- tmdb-search: meta 404s are negative-cached (`META_MISS_TTL` 600 s, cap 1024).
  Series 346893/345433 and movie 1187326 (dead TMDB ids) were re-fetched on
  every row load — 148/75/17 hits in the container log.
- pi-filter `_drop_search_library`: belt-and-braces for the library-in-search
  fix — when a response has `searchTerm`, drop items whose Path starts with
  `/aiostreams/library/` (decrements TotalRecordCount). A config reset that
  restores the catalog's search extra can no longer bring the release-named
  "Series" back. Selftest covers it.
- log() in aiostreams-warmer.py / moonfin-for-you.py / moonfin-rotate.py wrote
  the log file AND printed to stdout which cron redirects to the same file ->
  every line twice. stdout only now (cron line is the writer).
- deleted the stale Oct-18 `scripts/vps-moonbase-lite/moonfin-for-you.py`
  duplicate (superseded by `scripts/vps-aiostreams/moonfin-for-you.py`).

## Version-choice robustness (2026-12-30, round 6)

Ranking stayed as audited; three inputs it relied on were fragile:

- **Deterministic tie-break** (`_tie_key`): AIOStreams list order is not stable
  between requests, so equal-scoring sources were picked by array position and
  the "best" msid could flip on a re-resolve. Ties now break on bitrate desc,
  height desc, msid asc in `_fix_media_sources` (desktop + limited lanes) and
  `_search_pick`.
- **Resolution fallback** (`_res_from_meta`): sources whose MediaStreams carry
  no Width were ranked as 0px (below 480p). Width/Height now fall back to
  `aiostreams.resolution` (2160p/1080p/720p…), then a name token (incl. 4K).
  Used by `_inspect_source` and `_ms_from_stream`.
- **Language fallback** (`_lang_from_meta`): a default audio track with no
  Language took the release-level `aiostreams.languages` when the release names
  exactly one language ("Japanese" → ja); multi-language / "Dual Audio" stay
  unknown.

Fixtures: 13 → 18 (`test_ranking_fixtures.py`): tie stability in both orders,
higher-bitrate tie, meta + name resolution fallback, single vs multi-language
fallback. Live check: Tamons S01E05 Tizen detail = 26 h264 sources (VARYG top),
desktop = 4K WEBRip top (comp 3 + 2160p beats comp 4 1080p dual by 2 pts — the
documented score design, not a tie).

## English-first version selection, stored-track hydration & codec-aware probing (2026-12-31)

Live on `/usr/local/bin/aiostreams-pi-filter.py` (sha256 `883a8e7eb490ea60a11d890943b5e1fdc48eebe182feb27951f0de4f8e3a4020`). Rollback target preserved at `/usr/local/bin/aiostreams-pi-filter.py.bak-20261231-english-first` (exact pre-change `HEAD` build) and `/root/bak-20261231-english-first/`.

Root cause of "Komal's TV opens the Japanese-only version on *Maid Sama*":
- Most Newznab/indexer streams arrive with `aiostreams.languages` empty or filename-only hints and `MediaStreams` carrying `Codec=None` / `Language=None` placeholder rows. The old ranker scored **resolution first** (or gave bare `Dual` tags priority over real English subtitle tracks) and had no way to know what audio track a release actually carries — so 1080p `VOSTFR`/`SUBFRENCH` rips (`2B1C`, `AMB3R`) outranked the only English-audio copy (`[tlacatlc6]` 576p Dual AAC).
- AIOStreams `applyStoredMediaInfo` skips `probeBeforePlay` whenever `hasTrackLists` is true — which is true for every release whose indexer supplied `subtitleTracks` (e.g. `ESub` tags). Those releases never gain probed `MediaStreams` from loopback `PlaybackInfo` calls; probes return stub audio rows (`Codec=None, Language=None`) in ~0.6s.

What pi-filter now does (all in `aiostreams-pi-filter.py`):
1. **Stored-track hydration (tier 1, zero loopback calls)** — reads `media_info` directly from `/opt/aiostreams/data/db.sqlite` (`mode=ro`, 60s index TTL), keyed by release filename stem (`media_info` packed `info` uses byte `0x01` + raw deflate (`zlib`, windowBits `-15`) with AIOStreams' built-in zdict). Hydrates `MediaStreams` (`Index` numbered by position after container-track sort, matching AIOStreams `embeddedStreams`), `DefaultAudioStreamIndex`, `Bitrate`, `Size`, `RunTimeTicks` and `aiostreams.mediaInfoQuality='probe'`, into `_PROBED_TRACKS` (6h TTL). Skips `Placeholder` sources.
2. **Language-band ladder (`_lang_band_info`)** shared by `_src_rank`, `_fix_media_sources` (detail/PlaybackInfo order + dedupe of identical `(filename, Size)` addon copies) and `PlaybackInfo` selection:
   - **Band 4**: playable English audio track verified on `MediaStreams` (honors `IsDefault` flags, channel/codec checks, ignores `IsCommentary`/commentary titles).
   - **Band 3**: unprobed strong English hint only — `DUBBED` or meta English-only (`hint >= 2`).
   - **Band 2**: verified full English subtitle track on a real `MediaStreams` row (text preferred over PGS).
   - **Band 1**: remaining fallbacks — unprobed bare `Dual`/`Multi` tags (`sb=4`) first (so they still get probed first), then `ESub` filename hint / original-language audio (`sb=3`). Known non-English audio languages never receive an English hint band.
   - Tizen 30-text-track cap is only waived for **verified Band-4 English audio** when no in-cap Band-4 source exists — never for hints or subs-only (Dec 18 AVPlay >30-track pixelation).
3. **Loopback verification on unpinned `PlaybackInfo` (`_verify_unpinned_pick`)** — probes up to 3 hint/unknown candidates (budget-capped at **5 loopback probes / 15s** globally, in-flight dedupe per msid, 3s circuit breaker). Confirmed English audio -> promoted to Band 4; real English-subs -> repointed by `_fix_tv_subtitles` to English audio default + English text sub default (never forced signs-only). Explicit user picks (`MediaSourceId` != item id) are never overridden; `Id` stamped to real `ETag` msid so subsequent `/Videos/.../stream` seeks hit the exact source.
   - **Inconclusive stub probes** (`mq != 'probe'`, no audio language) get a 90s `_PROBE_COOL` cooldown ONLY — they never set `_PROBE_TRIED` or cache `_PROBED_TRACKS` (previously a stub response wrongly demoted hints for 15 min).
4. **Per-device codec safety**:
   - `_profile_caps` cache is scoped by `(token_key, client_class)` and browsers never inherit cached TV/Roku profiles — a shared token can no longer leak Roku caps into a browser's ranking.
   - `_profile_fix_playbackinfo` falls back to `_probe_codec_playable` (up to 4 candidates, hint then resolution tier then ranked order) and, when no verified-playable candidate exists, prefers a video-playable source with **unknown** audio codec over a source whose audio codec is **known undecodable** on that device (e.g. AC3 on a Roku with no Dolby decoder).
5. **Rate-limit bucket isolation** — `_loopback_conn(src_ip, timeout_s)` binds internal loopback sockets to dedicated loopback IPs so internal calls never consume client or shared `127.0.0.1` quotas:
   - `127.0.0.2` for loopback probes (`stremioStream` limit = 10/15s; self-budget 5/15s).
   - `127.0.0.3` for Search API (`_search_streams`; `streamApi` limit = 5/10s; self-budget 4/10s; non-200/429 raise `_SearchTransient` and are NEVER negative-cached).
   Real member `PlaybackInfo` traffic keeps its nginx-forwarded client IP (`X-Forwarded-For` is preserved through pi-filter; AIOStreams `trustedIps` defaults to loopback).

Measured results (real AIOStreams 2.39 pools, real loopback probes, Komal Tizen profile/UA, 103 items = Maid Sama S01E12+E13 + 101-title mix of anime episodes, movies, non-English films and brand-new sub-only episodes):
- Items returning real streams: old **91/103** -> new **96/103** (7 unreleased episodes have no non-placeholder streams at all).
- **English audio playing by default**: old **11/91 (12.1%)** -> new cold **86/96 (89.6%)** / warm **86/96 (89.6%)** (83.5% of all 103 including no-stream items).
- **English audio OR English subtitles defaulted**: old **30/91 (33.0%)** -> new cold **93/96 (96.9%)** / warm **94/96 (97.9%)**.
- Direct-playable on Tizen: **96/96 (100%)** vs old 91/91. Loopback probes needed cold: **31 total across 103 items** (21 items probed; the rest hydrated from `media_info`).
- Latency (`_filter` end-to-end): warm median **0.01s**; cold median **0.40s** (mean 1.26s; only items needing fresh loopback probing take seconds, max 13.17s outlier).
- Live HTTP checks through `:3001` and nginx (`Host: aiostreams.mysweetpea.cc`): *Maid Sama* E12 detail order = `[tlacatlc6]` Dual (eng/aac default) > `2B1C` VOSTFR > `AMB3R` SUBFRENCH (3 distinct entries); unpinned Tizen PlaybackInfo returns 1 real source, `eng` `IsDefault` audio, `Id == ETag`, stream `302 -> 206` bytes; manual pinned VOSTFR choice respected; no-dub *Bleach* S17E50 auto-defaults Japanese audio + `eng` subrip subtitles; cross-platform 8-title spot checks: iPhone **8/8** EN default & playable, desktop **8/8**, browser **8/8** codec-playable (5/8 EN audio default), non-AC3 Roku 5/8 codec-playable / 5/8 EN default (known residual below).

Known residual (honest physics limit):
- Non-AC3 Roku (`roku` class with AC3/EAC3 absent from DeviceProfile) on DD/DTS-heavy episodes (e.g. *Brooklyn Nine-Nine* S01E01/E06, *The Office* S01E06): when all h264 candidates are either DD/DTS/HEVC-only or unprobed stub rows that AIOStreams refuses to ffprobe (`hasTrackLists` true from indexer subtitles), PlaybackInfo can still land on an AC3/EAC3 source. Fixing those last cases needs either an upstream AIOStreams change (don't treat subtitle-only track lists as full `hasTrackLists` in `applyStoredMediaInfo`) or server-side audio transcoding. Left documented rather than risk wrong-codec swaps elsewhere.
- AIOStreams `userData` was left untouched (`playWait` remains 8, verified byte-identical to pre-session backup).

Tests: `--selftest` green; `scripts/vps-aiostreams/test_ranking_fixtures.py` 37 tests green (Maid Sama regression, `media_info` packed decoding + string channel counts, class-scoped caps, codec-probe swap, inconclusive-stub probe non-demotion, cap waivers, probe budget/inflight, alias pinning); `check_sidecars.py` OK; 5 OpenCodeReview passes on final hunks clean. Re-run fixture suite against `/usr/local/bin` by copying both files into a temp dir (`PYTHONPATH=/usr/local/bin python3 -m unittest test_ranking_fixtures.py`).


## Robustness follow-up from fresh 100-title simulations (2026-12-31, commit `f21a045`)

Three hardening fixes came directly out of running the algorithm on additional unseen 100-item sets
and cross-platform HTTP checks:

1. **Unprobed English hints now probed on Roku/browser/phone (`53d21e8`):** `_verify_unpinned_pick`
   used to skip candidates where `_src_rank` returned `None` — on `RESTRICTED_VIDEO` classes
   (`Codec=None` audio) that excluded every unprobed `DUBBED`/`Dual` source from loopback verification.
   Candidate gating now uses `_video_ok` and skips only **known** undecodable audio (`info['acodec']`
   and not `_audio_playable_for_rank`), never unknown `Codec=None` audio.
2. **Bitrate cap no longer discards verified English versions (`f21a045`):** `_filt_obj` used to drop
   every source above `max_bitrate` (12 Mbps on Tizen, 10 Mbps browser/phone) whenever any lower-bitrate
   source existed — deleting verified English BluRay rips before probing/ranking ran. It now also
   retains verified playable English-audio releases (`_best_en_track_in_info`) up to `2*max_bitrate`
   (24 Mbps on Tizen, 20 Mbps on browser/phone), still rejecting extreme remuxes above that. The
   bitrate fallback falls back to `pre_cap_keep` so `require_h264=True` pools never regain HEVC.
3. **Search & probe fallback semantics (`f21a045`, OCR-clean):**
   - `_search_streams` raises `_SearchTransient` (uncached) only on `429`/`5xx`/timeouts; `4xx` and
     malformed JSON return `None` so `_TTLCache.get_or_load` caches the 20s miss backoff instead of
     re-hammering `/api/v1/search` on every PlaybackInfo.
   - `_probe_codec_playable` last-resort unknown-audio fallback skips candidates already probed this
     call (`attempted_ids`), in 90s `_PROBE_COOL`, or already known in `_PROBED_TRACKS` that failed
     `_fully_playable` — so it guesses only genuinely untried candidates.

Live install sha256 after `f21a045`: `2088b7f2a0032dd1d8747db7e67b5b5e5d67b0ec424b7da403b808936b98e811`.
Fixtures: **40 tests** in `test_ranking_fixtures.py` + `--selftest` green; OCR confirm 0 findings.

### Fresh-100 simulation results (Batch 2: 100 brand-new exact-match items, 0 overlap with Batch 1)

Every item has >=5 real non-placeholder streams and exact normalized title match (no fuzzy specials
or look-alike titles). Komal Tizen 4.0 UA/profile:

| Metric | Old (pre-upgrade) | New cold | New warm |
|---|---|---|---|
| English audio default | 40/100 (40.0%) | **84/100 (84.0%)** | **83/100 (83.0%)** |
| EN-audio default on titles with verified pool English audio (90 of 100) | 40/90 (44.4%) | **84/90 (93.3%)** | **83/90 (92.2%)** |
| English audio OR English subs default | 73/100 (73.0%) | 84/100 (84.0%) | 84/100 (84.0%) |
| Non-English audio default WITH English subs | 33 | 0 | 1 |
| Playable on Tizen | 99/100 | **100/100 (100%)** | **100/100 (100%)** |
| Picked source >30 text subs (AVPlay pixelation risk) | 2 | 1 | **0** |

By category (EN audio default old -> new): ANIME 9/40 -> **35/40**, MOV_ANIM 3/8 -> **8/8**,
MOV_EN 5/10 -> 6/10, MOV_FOREIGN 0/8 -> 1/8, TV (live-action intl) 23/34 -> **34/34**.

Latency `_filter` (clean-100 Tizen): cold mean 0.10s / median 0.02s / p90 0.09s / max 2.12s;
warm mean 0.01s / median 0.01s / max 0.28s (32 probes total across cold pass).

Batch 1 (103 items incl. Maid Sama E12/E13) re-run on final build: streams 91/103 (old) -> **96/103**
(new); EN audio default on items with streams **12.1% (11/91) -> 86.5% (83/96)**; EN-aud-or-sub
33.0% -> 92.7% (89/96); playable **96/96 (100%)**; Maid Sama E12 & E13 both default to `tlacatlc6` English.

**Combined 203 unique items (0 ID overlap):** old EN-aud default **25.1%** (51/203) -> new cold **82.3%**
(167/203); EN-aud-or-sub **50.7%** -> **85.2%**; Tizen playable **99.5%** -> **100%** (196/196).

### Live HTTP cross-platform check (`:3001`, 32 stratified items x 5 platforms, 0 HTTP 429s)

| Platform | EN audio default | EN-aud-or-sub | `play=True / unknown / False` (False = known bad codec) |
|---|---|---|---|
| Tizen (UA + DP) | 26/32 (81.2%) | 27/32 (84.4%) | 30 / 2 / **0** |
| iPhone (`Client="Moonfin for iOS"`) | 26/32 (81.2%) | 27/32 (84.4%) | 31 / 1 / **0** |
| Desktop | 26/32 (81.2%) | 26/32 (81.2%) | 29 / 3 / **0** |
| Roku (`Client="Moonfin for Roku"`) | 13/32 (40.6%) | 22/32 (68.8%) | 29 / 2 / **1** |
| Browser (Firefox UA) | 14/32 (43.8%) | 23/32 (71.9%) | 29 / 2 / **1** |

### Residual ceilings (honest limits, not silent failures)

- **Unlabeled MKV audio tracks (`Language=None` tag inside container):** the main remaining non-EN-aud
  bucket on English films/anime (`Forrest Gump`, `The Matrix`, `John Wick DUAL`, `Noragami` — often
  `Dual` releases whose tracks carry no language tag). Playback still defaults to a real track, and
  TV plays it; language label is absent in metadata and AIOStreams `hasTrackLists` blocks ffprobe when
  indexers supplied subtitle tags. Fix belongs in AIOStreams `hasTrackLists` (require `audioTracks`
  rather than `subtitleTracks` for skipping ffprobe), not guessed ranking.
- **Foreign films with no English dub (`poolEN=0`) and unsubbed-only pools:** some non-English titles
  (Decision to Leave, Pan's Labyrinth, RRR) have zero verified English-audio sources and `subs_n=0`
  subtitle rows on raw pools (container subtitle rows omitted by indexers). When English audio truly
  does not exist and a full English sub track is known, `_fix_tv_subtitles` defaults it (Band 2).
- **Roku/browser EN-aud default lower than Tizen/iOS:** both still land on untagged (`Language=None`)
  audio more often because known AC3/DTS audio is filtered out for their decoders; codec playability
  remains ~99% (`play=False` 1/32 on each).

### Version selection addendum (2027-01-01): English-first ladder v2, Tizen hybrid cap, desktop sub defaults

- **English ladder order** (`_lang_band_info`): Band 4 = verified playable English audio (Tizen tie-breaks toward releases with English *text* subs over PGS-only); Band 3 = **verified full English text subtitles** on a real track; Band 2 = unprobed strong English-audio hints (`hint>=2`, still probed by `_verify_unpinned_pick` which checks `hint>0` directly and promotes verified English audio to Band 4) plus PGS-only English subs; Band 1 = remaining fallbacks (bare `Dual`/`Multi` hints then ESub/original).
  Why: on K-drama `MULTi` releases, unprobed filename/meta English hints sometimes landed on Korean/Arabic default audio with no English subtitles, beating releases that provably carried full English text subs. Verified text subs also render natively on Tizen AVPlay (PGS embedded tracks 404 on `.sup` extraction).
- **Desktop non-English audio subtitle defaults**: `_fix_tv_subtitles` now runs on desktop (`cls=None`) too, but still skips subtitle changes when default audio is already English (`dflt_lang == 'en'`). When desktop default audio is Korean/Japanese/etc., best non-forced English text sub becomes default instead of leaving `DefaultSubtitleStreamIndex = -1`.
- **Tizen hybrid 30-subtitle smart cap** (`_tizen_has_incap_english` — shared by `_fix_media_sources` and `_verify_unpinned_pick`): `>30` text-track sources are blocked from top whenever ANY in-cap (`<=30` text tracks) source provides English audio or verified English text subs. `>30` is waived **only** for verified Band-4 English-audio sources when NO in-cap source provides either. Never-blank fallback still prefers audio+video `>30` over silent `video_only`.
  Measured trade-off: on K-dramas with the ladder fix above, hard cap everywhere when English exists gives the same EN-audio-or-subs coverage as waiver (~84%) with 0 over-cap picks.
- **AIOStreams V8 heap headroom** (`compose.yaml`): image default `NODE_OPTIONS=--max-semi-space-size=8 --expose-gc` let Node default old-space to ~1.28 GB inside the 2560M cgroup limit, causing a V8 `Mark-Compact` heap OOM (SIGTRAP exit 133) during heavy concurrent resolution load (auto-recovered by Docker `unless-stopped` in ~4.1s). Compose now sets `NODE_OPTIONS: "--max-semi-space-size=8 --expose-gc --max-old-space-size=1792"` (1.75G heap inside 2560M cgroup, plenty of host RAM).
