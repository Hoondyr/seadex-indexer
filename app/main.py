import asyncio
import logging
import time
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse, Response

from . import mapping, seadex, nyaa, torznab, anilist, ab
from .cache import cache_get, cache_set, cache_clear, cache_purge_expired
from .config import settings

logging.basicConfig(
    level=settings.log_level.upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",  # same as the uvicorn loggers in run.py
)
# httpx logs every outgoing request at INFO - only show those when debugging
if settings.log_level.upper() != "DEBUG":
    logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

XML_CONTENT_TYPE = "application/rss+xml; charset=utf-8"
CAPS_CONTENT_TYPE = "application/xml; charset=utf-8"

# TTL for partial results (some Nyaa pages failed even after the retry) - long
# enough to absorb a search burst, short enough that the missing releases
# reappear on the next search cycle instead of after the full result TTL.
PARTIAL_CACHE_TTL = 900

# Retry interval when mappings failed to load - without this, a failed startup
# fetch would leave the indexer serving empty results until the daily refresh.
MAPPING_RETRY_INTERVAL = 60


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Load AniBridge mappings on startup, refresh periodically."""
    logger.info(f"SeaDex Indexer starting on port {settings.port}")
    if ab.is_enabled():
        logger.info("AB enabled")
    elif settings.ab_username or settings.ab_passkey:
        logger.error(
            "AB disabled - needs both AB_USERNAME and AB_PASSKEY, and a passkey of "
            f"32, 48 or 56 characters (got {len(settings.ab_passkey)})"
        )

    try:
        await mapping.load_mappings()
    except Exception as e:
        logger.error(f"Failed to load AniBridge mappings on startup: {e}")

    # Background refresh task
    async def refresh_loop():
        while True:
            interval = (
                settings.mapping_refresh_interval
                if mapping.is_loaded()
                else MAPPING_RETRY_INTERVAL
            )
            await asyncio.sleep(interval)
            try:
                await mapping.load_mappings()
                logger.info("AniBridge mappings refreshed")
            except Exception as e:
                logger.error(f"Mapping refresh failed: {e}")
            purged = cache_purge_expired()
            if purged:
                logger.info(f"Cache purge: {purged} expired entries removed")

    task = asyncio.create_task(refresh_loop())
    yield
    task.cancel()


app = FastAPI(title="SeaDex Indexer", lifespan=lifespan)


def xml_response(content: str, content_type: str = XML_CONTENT_TYPE) -> Response:
    return Response(content=content, media_type=content_type)


async def _resolve_anilist_ids_sonarr(tvdbid: int, season: int) -> list[int]:
    """Look up AniList IDs for a Sonarr request via AniBridge mapping."""
    ids = mapping.lookup_tvdb(tvdbid, season)
    return ids


async def _resolve_anilist_ids_radarr(
    tmdbid: Optional[int], imdbid: Optional[str],
) -> list[int]:
    """
    Look up AniList IDs for a Radarr request via AniBridge mapping.
    Tries TMDB → IMDB in order.
    """
    ids: list[int] = []

    if tmdbid:
        ids = mapping.lookup_tmdb_movie(tmdbid)

    if not ids and imdbid:
        ids = mapping.lookup_imdb_movie(imdbid)

    return ids


async def _search_and_build(anilist_ids: list[int], mode: str, season: Optional[int] = None, year: Optional[int] = None, id_attrs: Optional[dict[str, str]] = None, source: str = "nyaa") -> tuple[str, Optional[int]]:
    """
    Run the full SeaDex -> Nyaa pipeline.
    Returns (Torznab XML, cache TTL) - upstream failures return a Torznab error
    (so Prowlarr flags the indexer) with TTL None (not cached - the arrs back off
    a failing indexer themselves), genuine misses return an empty feed cached for
    negative_cache_ttl.
    """
    t0 = time.monotonic()

    entries = await seadex.query_seadex(anilist_ids)
    if entries is None:
        logger.info(f"[{mode}] anilist={anilist_ids} - SeaDex query failed, returning error (not cached)")
        return torznab.error_xml("SeaDex API request failed"), None
    if not entries:
        logger.info(f"[{mode}] anilist={anilist_ids} - no SeaDex entries found, caching {settings.negative_cache_ttl}s")
        return torznab.empty_xml(mode), settings.negative_cache_ttl

    # The AB feed runs the same pipeline with the AB extract/fetch pair
    if source == "ab":
        label, extract, fetch = "AB", seadex.extract_ab_torrents, ab.fetch_all_torrents
        error_text, missing = "All AB lookups failed", "no AB torrents found"
    else:
        label, extract, fetch = "Nyaa", seadex.extract_nyaa_torrents, nyaa.fetch_all_torrents
        error_text, missing = "All Nyaa page fetches failed", "all Nyaa torrents deleted (404)"

    nyaa_metas = extract(entries)
    if not nyaa_metas:
        logger.info(f"[{mode}] anilist={anilist_ids} - no {label} torrents in SeaDex entries, caching {settings.negative_cache_ttl}s")
        return torznab.empty_xml(mode), settings.negative_cache_ttl

    torrents, failed = await fetch(nyaa_metas)
    if not torrents and failed:
        logger.info(f"[{mode}] anilist={anilist_ids} - all {label} fetches failed, returning error (not cached)")
        return torznab.error_xml(error_text), None
    if not torrents:
        # Every torrent the entry links to was deleted from Nyaa (or not found on AB) - a genuine miss
        logger.info(f"[{mode}] anilist={anilist_ids} - {missing}, caching {settings.negative_cache_ttl}s")
        return torznab.empty_xml(mode), settings.negative_cache_ttl

    if failed:
        logger.warning(
            f"[{mode}] anilist={anilist_ids} - partial result "
            f"{len(torrents)}/{len(nyaa_metas)}, caching {PARTIAL_CACHE_TTL}s"
        )
        return torznab.build_results_xml(torrents, mode, season, year, id_attrs), PARTIAL_CACHE_TTL

    best = sum(1 for t in torrents if t["best"])
    alt = len(torrents) - best
    elapsed = time.monotonic() - t0
    logger.info(
        f"[{mode}] anilist={anilist_ids} - "
        f"{len(torrents)} results ({best} best, {alt} alt) in {elapsed:.1f}s, "
        f"caching {settings.result_cache_ttl}s"
    )

    return torznab.build_results_xml(torrents, mode, season, year, id_attrs), settings.result_cache_ttl


# ── Sonarr endpoint ────────────────────────────────────────────────────────────

@app.get("/sonarr/api")
@app.get("/sonarr/ab/api")
async def sonarr_api(
    request: Request,
    t: str = Query(default=""),
    tvdbid: Optional[int] = Query(default=None),
    season: Optional[int] = Query(default=None),
    q: Optional[str] = Query(default=None),
    cat: Optional[str] = Query(default=None),
    extended: Optional[str] = Query(default=None),
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    ep: Optional[int] = Query(default=None),
    apikey: Optional[str] = Query(default=None),
):
    source = "ab" if request.url.path.startswith("/sonarr/ab") else "nyaa"
    feed = "sonarr-ab" if source == "ab" else "sonarr"

    # Caps
    if t == "caps":
        logger.info(f"{feed} caps request")
        return xml_response(torznab.caps_xml("sonarr", source), CAPS_CONTENT_TYPE)

    if source == "ab" and not ab.is_enabled():
        return xml_response(torznab.error_xml("AB credentials not configured"))

    # Prowlarr sends t=search with an empty q to verify the indexer is reachable
    if not tvdbid and (not q or q.strip() == ""):
        logger.info(f"{feed} health check")
        return xml_response(torznab.prowlarr_test_xml("sonarr", source))

    # Real search - must have tvdbid + season
    if not tvdbid or season is None:
        logger.debug(f"{feed} rejected: tvdbid={tvdbid} season={season} ep={ep} q={q!r}")
        return xml_response(torznab.empty_xml("sonarr"))

    anilist_ids = await _resolve_anilist_ids_sonarr(tvdbid, season)
    if not anilist_ids:
        logger.info(f"{feed} tvdb={tvdbid} s={season} - no AniList mapping")
        return xml_response(torznab.empty_xml("sonarr"))

    # tvdb is in the key because the cached XML carries it as the tvdbid attr
    cache_key = f"seadex:result:{feed}:al:{anilist_ids[0]}:s{season}:tvdb{tvdbid}"
    cached = cache_get(cache_key)
    if cached:
        logger.info(f"Cache hit: {feed} anilist={anilist_ids[0]} s={season}")
        return xml_response(cached)

    logger.info(f"{feed} tvdb={tvdbid} s={season} -> anilist={anilist_ids}")
    if source == "ab":
        xml, ttl = await _search_and_build(anilist_ids, "sonarr", season, id_attrs={"tvdbid": str(tvdbid)}, source="ab")
    else:
        xml, ttl = await _search_and_build(anilist_ids, "sonarr", season, id_attrs={"tvdbid": str(tvdbid)})
    if ttl is not None:
        cache_set(cache_key, xml, ttl)
    return xml_response(xml)


# ── Radarr endpoint ────────────────────────────────────────────────────────────

@app.get("/radarr/api")
@app.get("/radarr/ab/api")
async def radarr_api(
    request: Request,
    t: str = Query(default=""),
    tmdbid: Optional[int] = Query(default=None),
    imdbid: Optional[str] = Query(default=None),
    q: Optional[str] = Query(default=None),
    cat: Optional[str] = Query(default=None),
    extended: Optional[str] = Query(default=None),
    limit: Optional[int] = Query(default=None),
    offset: Optional[int] = Query(default=None),
    apikey: Optional[str] = Query(default=None),
):
    source = "ab" if request.url.path.startswith("/radarr/ab") else "nyaa"
    feed = "radarr-ab" if source == "ab" else "radarr"

    # Caps
    if t == "caps":
        logger.info(f"{feed} caps request")
        return xml_response(torznab.caps_xml("radarr", source), CAPS_CONTENT_TYPE)

    if source == "ab" and not ab.is_enabled():
        return xml_response(torznab.error_xml("AB credentials not configured"))

    # Prowlarr sends t=search with an empty q to verify the indexer is reachable
    if not tmdbid and not imdbid and (not q or q.strip() == ""):
        logger.info(f"{feed} health check")
        return xml_response(torznab.prowlarr_test_xml("radarr", source))

    anilist_ids = await _resolve_anilist_ids_radarr(tmdbid, imdbid)
    if not anilist_ids:
        logger.info(f"{feed} tmdb={tmdbid} imdb={imdbid} - no AniList mapping")
        return xml_response(torznab.empty_xml("radarr"))

    # Radarr reads tmdbid, and imdb as the bare number without the "tt" prefix
    id_attrs: dict[str, str] = {}
    if tmdbid:
        id_attrs["tmdbid"] = str(tmdbid)
    imdb_num = imdbid.removeprefix("tt") if imdbid else ""
    if imdb_num.isdigit():
        id_attrs["imdb"] = imdb_num

    # Requested IDs are in the key because the cached XML carries them as attrs
    cache_key = f"seadex:result:{feed}:al:{anilist_ids[0]}:tmdb{tmdbid}:imdb{imdb_num}"
    cached = cache_get(cache_key)
    if cached:
        logger.info(f"Cache hit: {feed} anilist={anilist_ids[0]}")
        return xml_response(cached)

    year, year_ok = await anilist.fetch_year(anilist_ids[0])
    logger.info(f"{feed} tmdb={tmdbid} imdb={imdbid} -> anilist={anilist_ids} year={year}")
    if source == "ab":
        xml, ttl = await _search_and_build(anilist_ids, "radarr", year=year, id_attrs=id_attrs, source="ab")
    else:
        xml, ttl = await _search_and_build(anilist_ids, "radarr", year=year, id_attrs=id_attrs)
    # Titles built without the year tag (AniList lookup failed) may not be
    # recognised by Radarr - cache them briefly so the tag appears once it's back
    if ttl is not None and not year_ok and ttl > PARTIAL_CACHE_TTL:
        logger.info(f"{feed} anilist={anilist_ids[0]} - AniList year lookup failed, caching {PARTIAL_CACHE_TTL}s")
        ttl = PARTIAL_CACHE_TTL
    if ttl is not None:
        cache_set(cache_key, xml, ttl)
    return xml_response(xml)


# ── Health check ────────────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    loaded = mapping.is_loaded()
    return JSONResponse(
        {
            "status": "ok" if loaded else "unavailable",
            "mappings_loaded": loaded,
        },
        status_code=200 if loaded else 503,
    )


# ── Debug endpoint ───────────────────────────────────────────────────────────────

@app.get("/debug")
async def debug(
    tvdb: Optional[int] = None,
    season: Optional[int] = None,
    tmdb: Optional[int] = None,
    imdb: Optional[str] = None,
):
    result = {"mappings": mapping.stats()}

    if tvdb is not None and season is not None:
        result["lookup"] = {
            "type": "tvdb",
            "tvdb": tvdb,
            "season": season,
            "anilist_ids": mapping.lookup_tvdb(tvdb, season),
        }
    elif tmdb is not None:
        result["lookup"] = {
            "type": "tmdb",
            "tmdb": tmdb,
            "anilist_ids": mapping.lookup_tmdb_movie(tmdb),
        }
    elif imdb is not None:
        result["lookup"] = {
            "type": "imdb",
            "imdb": imdb,
            "anilist_ids": mapping.lookup_imdb_movie(imdb),
        }

    return result


# ── Cache clear ───────────────────────────────────────────────────────────────────

@app.post("/cache/clear")
async def clear_cache():
    count = cache_clear()
    logger.info(f"Cache cleared: {count} entries removed")
    return {"cleared": count}
