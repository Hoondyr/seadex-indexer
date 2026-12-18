import logging
from typing import Optional

import httpx

from .cache import cache_get, cache_set
from .config import USER_AGENT

logger = logging.getLogger(__name__)

_GRAPHQL_URL = "https://graphql.anilist.co"
# Start years rarely change (occasional corrections) - cache for 24 hours
_YEAR_CACHE_TTL = 86400
_QUERY = """
query ($id: Int) {
  Media(id: $id, type: ANIME) {
    startDate { year }
  }
}
"""


async def fetch_year(anilist_id: int) -> tuple[Optional[int], bool]:
    """
    Return (start year, ok) for an AniList entry. ok is False only when the
    lookup failed (AniList unreachable, rate limited, bad response) - a
    genuinely missing year or an unknown ID is (None, True).
    """
    cache_key = f"anilist:year:{anilist_id}"
    cached = cache_get(cache_key)
    if cached is not None:
        logger.debug(f"AniList year cache hit for {anilist_id}: {cached}")
        return int(cached), True

    try:
        async with httpx.AsyncClient(timeout=10, headers={"User-Agent": USER_AGENT}) as client:
            resp = await client.post(
                _GRAPHQL_URL,
                json={"query": _QUERY, "variables": {"id": anilist_id}},
            )
            if resp.status_code == 404:
                logger.info(f"AniList has no entry {anilist_id} (404) - no year tag")
                return None, True
            resp.raise_for_status()
            data = resp.json()
            year = data["data"]["Media"]["startDate"]["year"]
    except Exception as e:
        logger.warning(f"AniList year fetch failed for {anilist_id}: {e!r}")
        return None, False

    if year is not None:
        cache_set(cache_key, str(year), _YEAR_CACHE_TTL)
    logger.debug(f"AniList year for {anilist_id}: {year}")
    return year, True


_TITLES_QUERY = """
query ($id: Int) {
  Media(id: $id, type: ANIME) {
    title { romaji english }
    synonyms
  }
}
"""


async def fetch_titles(anilist_id: int) -> tuple[list[str], bool]:
    """
    Return (titles, ok) for an AniList entry, used as AB search terms: romaji,
    English, then synonyms, de-duplicated case-insensitively. ok is False only
    when the lookup failed - an unknown ID is ([], True).
    """
    cache_key = f"anilist:titles:{anilist_id}"
    cached = cache_get(cache_key)
    if cached is not None:
        logger.debug(f"AniList titles cache hit for {anilist_id}")
        return cached.split("\n"), True

    try:
        async with httpx.AsyncClient(timeout=10, headers={"User-Agent": USER_AGENT}) as client:
            resp = await client.post(
                _GRAPHQL_URL,
                json={"query": _TITLES_QUERY, "variables": {"id": anilist_id}},
            )
            if resp.status_code == 404:
                logger.info(f"AniList has no entry {anilist_id} (404) - no titles")
                return [], True
            resp.raise_for_status()
            media = resp.json()["data"]["Media"]
            candidates = [media["title"].get("romaji"), media["title"].get("english")]
            candidates += media.get("synonyms") or []
    except Exception as e:
        logger.warning(f"AniList titles fetch failed for {anilist_id}: {e!r}")
        return [], False

    titles: list[str] = []
    seen: set[str] = set()
    for title in candidates:
        title = (title or "").strip()
        if title and title.lower() not in seen:
            seen.add(title.lower())
            titles.append(title)

    if titles:
        cache_set(cache_key, "\n".join(titles), _YEAR_CACHE_TTL)
    logger.debug(f"AniList titles for {anilist_id}: {titles}")
    return titles, True
