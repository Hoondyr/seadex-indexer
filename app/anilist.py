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
