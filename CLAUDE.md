# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Working in this repo

Retain all existing architecture and design decisions that are already in place. When making changes, work within the established patterns — don't introduce new abstractions, restructure modules, or change how things are wired together unless explicitly asked.

## What this is

A Torznab-compatible indexer that bridges **SeaDex** (curated anime release database at seadex.moe) with **Sonarr** and **Radarr** via Prowlarr. It exposes two endpoints (`/sonarr/api`, `/radarr/api`) that translate TVDB/TMDB/IMDB IDs → AniList IDs → SeaDex entries → Nyaa torrent metadata → Torznab XML. When AB credentials are set, the same endpoints serve each release's AB copy when AB has all of it, falling back to the Nyaa copy.

## Running locally

```bash
# Install dependencies
pip install -r requirements.txt

# Run the server (default port 3232)
python run.py
```

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

Tests live in `tests/` and never touch the network: `mock_http` (in `tests/conftest.py`) routes every `httpx.AsyncClient` the app creates through an `httpx.MockTransport`, and an autouse fixture resets the cache and the module-level Nyaa pacer per test. CI runs them before building the image - a failing test blocks the push.

## Docker

```bash
docker compose up --build
```

## Configuration

All settings are in [app/config.py](app/config.py) via `pydantic-settings`. Every field is overridable as an env var matching the field name in uppercase:

| Env var | Default | Description |
|---|---|---|
| `PORT` | `3232` | Uvicorn listen port |
| `RESULT_CACHE_TTL` | `7200` | Search result cache (seconds) |
| `NEGATIVE_CACHE_TTL` | `7200` | Cache for genuinely empty results — AniList IDs with no SeaDex entry (seconds) |
| `MAPPING_REFRESH_INTERVAL` | `86400` | How often to re-download AniBridge mappings (seconds) |
| `NYAA_BATCH_INTERVAL` | `1.0` | Minimum gap between Nyaa request starts (seconds) |
| `NYAA_CONCURRENCY` | `2` | Max simultaneous Nyaa fetches — start gap is enforced globally so rate never exceeds `1/NYAA_BATCH_INTERVAL` Hz |
| `LOG_LEVEL` | `INFO` | Log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) - httpx's per-request lines only show at `DEBUG` |
| `API_KEY` | `""` | Optional key - when set, `/sonarr/api`, `/radarr/api` (caps and Prowlarr's Test included) and `POST /cache/clear` require a matching `apikey` param (constant-time compare; any `apikey` value is masked in uvicorn access log lines). Wrong or missing key: Torznab error code 100 on the feeds, HTTP 401 on cache clear. `/health` and `/debug` stay open |
| `AB_USERNAME` | `""` | AB username - AB is only called when both AB settings are set (and the passkey length is valid) |
| `AB_PASSKEY` | `""` | AB passkey (32, 48 or 56 characters) |

AniBridge mappings URL is hardcoded to the latest release and is not configurable.

## Architecture

### Request pipeline

```
Sonarr/Radarr → /sonarr/api or /radarr/api
    → mapping.py  (TVDB/TMDB/IMDB → AniList ID, in-memory indexes)
    → cache check (in-memory)
    → seadex.py   (AniList ID → PocketBase API → entry records)
    → seadex.extract_nyaa_torrents()  (filter to nyaa.si URLs, extract IDs)
    → nyaa.py     (scrape each nyaa.si/view/<id> page, rate-limited)
    → torznab.py  (assemble Torznab XML with [SeaDexBest]/[SeaDexAlt] tags)
    → cache set (in-memory)
```

With AB enabled, `_search_and_build` hands off to `_build_ab_first`: `seadex.group_releases()` pairs each entry's Nyaa and AB records into releases (same release group case-insensitive, best flag and dual-audio flag; an empty group never pairs; file lists are not compared); a release SeaDex lists under several AniList entries - e.g. a batch spanning two cours - is merged into one by shared Nyaa/AB torrent ID; `ab.lookup()` checks every AB record, matching each search response against the AB torrents of all entries in the search and trying every entry's titles (each torrent's own entry first) before giving up, and a release is served from AB only if all its AB parts were found - otherwise its Nyaa torrents are fetched and served. With AB disabled the original Nyaa-only path runs, with Nyaa torrents listed under several entries kept once. Result titles end with `[AB]` or `[Nyaa]` (AB-enabled path only; the AB-off output is unchanged). Log lines are prefixed `[AB]` / `[Nyaa]`; each search logs two summary lines: what SeaDex lists per source (and how many AB torrents were found), then what was served per source.

### Module responsibilities

- **[app/mapping.py](app/mapping.py)** — Downloads the [AniBridge](https://github.com/anibridge/anibridge-mappings) `mappings.min.json` at startup and builds three in-memory reverse indexes: `(tvdb_id, season) → {anilist_ids}`, `tmdb_movie_id → {anilist_ids}`, `imdb_id → {anilist_ids}`. Refreshes on a background task every `MAPPING_REFRESH_INTERVAL` seconds (retries every 60 s while not yet loaded, e.g. after a failed startup fetch). The CPU-bound JSON parse + index build runs in `asyncio.to_thread` on local dicts, and the live indexes are swapped in atomically at the end — lookups keep hitting the old indexes during a rebuild, so `_build_indexes` must never mutate the globals in place. If any of the three new indexes comes out empty (e.g. an AniBridge schema change), `load_mappings` raises instead of swapping, so the old indexes keep serving. Only direct edges are indexed (AniList as source or target); relations that only co-occur under a third-party key (`anidb:`, `mal:`, `tmdb_show:`) are deliberately not inferred - doing so merges whole franchises (one TMDB movie resolving to dozens of AniList IDs).
- **[app/seadex.py](app/seadex.py)** — Calls the SeaDex PocketBase REST API (`/collections/entries/records`) with an OR filter on AniList IDs and `expand=trs`. Extracts Nyaa torrent references from the expanded `trs` relation, filtering to `nyaa.si/view/` URLs only.
- **[app/nyaa.py](app/nyaa.py)** — HTML-scrapes individual `nyaa.si/view/<id>` pages to get title, size, seeders, leechers, info hash, and publish date. Requests run with bounded concurrency (`NYAA_CONCURRENCY`) and a minimum gap between request starts (`NYAA_BATCH_INTERVAL`); the semaphore and pacer state are module-level, so the limit holds across concurrent searches, not just within one. Failed fetches are retried once (through the same pacer, so the rate limit holds) to keep a transient blip from caching a partial result for the full result TTL. A 404 means the torrent was deleted from Nyaa: it is skipped without a retry and not counted as a failure, so a dead SeaDex link can't make the indexer report errors.
- **[app/ab.py](app/ab.py)** — Looks up SeaDex's AB records for the AB-first pipeline; mirrors `nyaa.py` (module-level pacer, one retry, not-found is not a failure). `lookup()` returns `(torrents, failed abTorrentIds)`; `fetch_all_torrents()` wraps it as `(torrents, failed count)`. Finds each torrent by searching with the AniList titles of the entries in the search (`anilist.fetch_titles`, cached 24 h): romaji and English as they are, then the same two normalised (× to x, decorative symbols, curly quotes and a (year) tag dropped) with season / part / cour markers and trailing roman numerals, bare numbers, OVA, special, movie and final markers stripped, then cut at the first subtitle separator (`: `, ` - `, ` ~`, ` × `), then synonyms normalised and stripped; non-Latin titles are skipped. AB's search only matches when every word is in the group name, and AB files later seasons, OVAs, specials and movies under the series name alone (e.g. all Apothecary Diaries seasons are "The Apothecary Diaries"); matching stays by torrent ID, so the broad searches can't serve a wrong season. Torrent IDs are matched in any returned group, since AB sometimes moves a torrent to another group than the one SeaDex links. Bounded by title (6 per entry), page (2 per title) and time caps (45 s per entry in the search, 90 s at most). The passkey is masked in httpx logs and never logged. Design notes are kept outside the repo.
- **[app/torznab.py](app/torznab.py)** — Pure XML builders. Titles are suffixed with `[SeaDexBest]` or `[SeaDexAlt]` based on the `best` flag from SeaDex. Also handles caps responses and Prowlarr health-check pings.
- **[app/cache.py](app/cache.py)** — In-memory TTL cache backed by a plain Python dict. Synchronous. Expiry is lazy (checked on read), plus a full sweep of expired entries (`cache_purge_expired`) piggybacked on the mapping refresh loop so never-re-read keys don't accumulate. Exposes `cache_get`, `cache_set`, `cache_delete`, `cache_clear`, and `cache_purge_expired`.
- **[app/config.py](app/config.py)** — Single `Settings` instance (`settings`) imported everywhere, plus the `USER_AGENT` constant every outgoing httpx client sends.

### SeaDex API

SeaDex runs on PocketBase. We query:

```
GET https://seadex.moe/api/collections/entries/records
    ?filter=alID=101348||alID=101349
    &expand=trs
    &perPage=50
```

The response is a paginated PocketBase envelope. Only `items` is used:

```json
{
  "items": [
    {
      "alID": 19603,
      "expand": {
        "trs": [
          {
            "isBest": true,
            "releaseGroup": "FateSucks",
            "tags": ["Deband Required"],
            "tracker": "Nyaa",
            "url": "https://nyaa.si/view/1890595",
            "infoHash": "8e41a4ebf3503dc52f2a8119a3fa58c4d6b8ca78"
          },
          {
            "isBest": true,
            "tracker": "AB",
            "url": "/torrents.php?id=22758&torrentid=1139045",
            "infoHash": "<redacted>"
          }
        ]
      },
      "trs": ["08knp4fattgxv43", "wk2icdhxklmg48i"]
    }
  ]
}
```

Key fields on each torrent record in `trs`:
- `tracker` — `"Nyaa"` or `"AB"`. Nyaa entries are always used; AB entries (relative URLs, redacted infohashes) are preferred when AB is enabled.
- `url` — full URL for Nyaa (`https://nyaa.si/view/<id>`), relative path with group and torrent IDs for AB.
- `isBest` — whether SeaDex considers this the best release.
- `tags` — compatibility/warning tags (e.g. `"Deband Required"`, `"YUV444P"`).

### Nyaa scraping

Each Nyaa torrent page at `https://nyaa.si/view/<id>` is HTML-scraped. The elements we extract:

| Field | HTML source |
|---|---|
| Title | `<h3 class="panel-title">` (inner text, strip child tags) |
| File size | `File size:</div>` sibling div text (e.g. `"83.2 GiB"`) |
| Info hash | `<kbd>` containing a hex string |
| Seeders | `<span style="color: green;">` |
| Leechers | `<span style="color: red;">` |
| Publish date | First `data-timestamp` attribute (Unix seconds → RFC 2822) |

Download link is constructed as `https://nyaa.si/download/<id>.torrent` — it is never present on the page itself.

### Caching strategy

All caching is in-memory (a plain Python dict with TTL expiry in `app/cache.py`). No external dependencies.

- AniBridge mappings: held in the three in-memory index dicts, re-fetched from AniBridge on startup and every `MAPPING_REFRESH_INTERVAL` seconds.
- Search results: cached under `seadex:result:sonarr:al:<id>:s<season>:tvdb<tvdbid>` (Sonarr) or `seadex:result:radarr:al:<id>:tmdb<tmdbid>:imdb<imdb>` (Radarr). Season is included in the Sonarr key because some shows have multiple TVDB seasons mapped to the same AniList ID. The requested IDs are included because each item carries them as `tvdbid` / `tmdbid` / `imdb` torznab attrs (Sonarr/Radarr fall back to matching these against the search criteria when the release title doesn't match the series/movie), so two IDs mapping to the same AniList entry must not share a cached XML. Radarr items only get the ID attrs when the torrent has exactly one full-length video file (`features`, counted from SeaDex's `files` list by `seadex._count_features`) - otherwise an ID match would make Radarr accept a film-collection batch for whichever film was searched.
- The cache TTL depends on the outcome (`_search_and_build` in `app/main.py` returns the XML together with its TTL): full results get `RESULT_CACHE_TTL`; a genuine miss (SeaDex has no entry, no Nyaa torrents in the entry, or every linked Nyaa torrent is deleted) gets `NEGATIVE_CACHE_TTL`; a partial result (some Nyaa pages failed even after the retry - deleted 404 pages don't count) gets the hardcoded `PARTIAL_CACHE_TTL` (15 min) so missing releases reappear soon; an upstream failure (SeaDex API error, or all Nyaa fetches failed) returns a Torznab `<error>` document instead of an empty feed - so Sonarr/Radarr/Prowlarr record a failed search and flag the indexer, rather than reading it as "no results" - and is not cached at all (`_search_and_build` returns TTL `None`): the arrs back off a failing indexer themselves, and the first search after recovery goes straight through. The partial TTL is deliberately not configurable. With AB enabled, an AB lookup failure that forces a release onto its Nyaa copy also counts as partial, so the AB copy returns soon.
- AniList start years (used for Radarr title tagging): cached under `anilist:year:<id>` for 24 hours — long enough to skip repeat GraphQL calls, short enough that occasional year corrections on AniList propagate within a day. `fetch_year` returns `(year, ok)`: when the lookup fails (network error, 429, 5xx - but not a 404 or a missing year), the Radarr result is built without year tags and cached for only `PARTIAL_CACHE_TTL`, so the tags appear once AniList is back.
- Cache can be cleared at runtime via `POST /cache/clear` without restarting (pass `?apikey=` when `API_KEY` is set).
- `GET /health` returns 503 (not 200) while mappings are not loaded, so the Docker `HEALTHCHECK` marks a container that failed its AniBridge startup fetch as unhealthy.
