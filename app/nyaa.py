import asyncio
import logging
import math
import re
from datetime import datetime, timezone
from html import unescape
from typing import Optional

import httpx

from .config import USER_AGENT, settings

logger = logging.getLogger(__name__)

# Checked in order with a substring match, so "Bytes" must come before "Byte"
_SIZE_UNITS = {
    "TiB": 1099511627776,
    "GiB": 1073741824,
    "MiB": 1048576,
    "KiB": 1024,
    "TB": 1000000000000,
    "GB": 1000000000,
    "MB": 1000000,
    "KB": 1000,
    "Bytes": 1,
    "Byte": 1,
}

# Returned by _fetch_one when Nyaa answers 404 - the torrent was deleted, so it
# is skipped instead of retried or counted as a failed fetch (otherwise a dead
# SeaDex link would flag the indexer as failing on every search for that show).
_GONE = object()

# Rate-limit state shared by every search, so concurrent searches (Sonarr and
# Radarr at once, queued series searches) together stay within the limit.
_sem = asyncio.Semaphore(settings.nyaa_concurrency)
_pacer_lock = asyncio.Lock()
_last_start = 0.0


def _parse_size(size_str: str) -> int:
    """Convert '83.2 GiB' -> bytes as int."""
    size_str = size_str.strip()
    for unit, multiplier in _SIZE_UNITS.items():
        if unit in size_str:
            try:
                num = float(size_str.replace(unit, "").strip())
                return math.floor(num * multiplier)
            except ValueError:
                pass
    return 0


def _scrape_html(html: str, nyaa_id: str, meta: dict) -> Optional[dict]:
    """Extract torrent metadata from a Nyaa view page."""
    # Title
    title_match = re.search(r'<h3 class="panel-title">\s*([\s\S]+?)\s*</h3>', html)
    if not title_match:
        return None
    title = re.sub(r"<[^>]+>", "", title_match.group(1)).strip()
    title = unescape(title)

    # File size
    size_match = re.search(
        r"File size:</div>\s*<div[^>]*>([\s\S]*?)</div>", html
    )
    size_bytes = _parse_size(size_match.group(1)) if size_match else 0

    # Info hash
    hash_match = re.search(r"<kbd>([a-fA-F0-9]+)</kbd>", html)
    info_hash = hash_match.group(1).lower() if hash_match else ""

    # Seeders (green) / leechers (red)
    seeders_match = re.search(r'<span style="color: green;">(\d+)</span>', html)
    leechers_match = re.search(r'<span style="color: red;">(\d+)</span>', html)
    seeders = int(seeders_match.group(1)) if seeders_match else 0
    leechers = int(leechers_match.group(1)) if leechers_match else 0

    # Publish date from first data-timestamp attribute
    ts_match = re.search(r'data-timestamp="(\d+)"', html)
    pub_date = ""
    if ts_match:
        dt = datetime.fromtimestamp(int(ts_match.group(1)), tz=timezone.utc)
        pub_date = dt.strftime("%a, %d %b %Y %H:%M:%S GMT")

    return {
        "title": title,
        "nyaaId": nyaa_id,
        "viewUrl": meta["viewUrl"],
        "link": f"https://nyaa.si/download/{nyaa_id}.torrent",
        "size": str(size_bytes),
        "seeders": str(seeders),
        "peers": str(seeders + leechers),
        "pubDate": pub_date,
        "hash": info_hash,
        "best": meta["best"],
        "tags": meta.get("tags", []),
        "releaseGroup": meta.get("releaseGroup", ""),
        "features": meta.get("features", 0),
    }


async def _fetch_one(meta: dict, client: httpx.AsyncClient) -> object:
    """
    Acquire rate-limit slot then fetch and parse one Nyaa page.
    Returns the torrent dict, _GONE if Nyaa answered 404, or None on failure.
    """
    global _last_start
    nyaa_id = meta["nyaaId"]
    url = f"https://nyaa.si/view/{nyaa_id}"

    async with _sem:
        # Enforce minimum gap between request starts globally
        async with _pacer_lock:
            now = asyncio.get_event_loop().time()
            wait = (_last_start + settings.nyaa_batch_interval) - now
            if wait > 0:
                await asyncio.sleep(wait)
            _last_start = asyncio.get_event_loop().time()

        logger.debug(f"[Nyaa] fetching page: {url}")
        try:
            resp = await client.get(url)
            if resp.status_code == 404:
                logger.warning(f"[Nyaa] torrent {nyaa_id} not found (404) - deleted from Nyaa, skipping")
                return _GONE
            resp.raise_for_status()
            result = _scrape_html(resp.text, nyaa_id, meta)
            if result:
                logger.debug(
                    f"[Nyaa] scraped /{nyaa_id}: title={result['title']!r} "
                    f"size={result['size']} seeders={result['seeders']} "
                    f"hash={result['hash'][:8] + '...' if result['hash'] else 'none'}"
                )
            return result
        except httpx.HTTPStatusError as e:
            logger.warning(f"[Nyaa] HTTP error for {nyaa_id}: {e.response.status_code}")
            return None
        except Exception as e:
            logger.warning(f"[Nyaa] fetch failed for {nyaa_id}: {e}")
            return None


async def fetch_all_torrents(metas: list[dict]) -> tuple[list[dict], int]:
    """
    Fetch Nyaa torrent pages with bounded concurrency and a global rate limit
    on request starts. Up to nyaa_concurrency fetches run in parallel across
    all searches, and no two requests start less than nyaa_batch_interval
    seconds apart.
    Failed fetches are retried once through the same pacer, so a transient
    blip doesn't leave a partial result cached without its missing releases.
    Deleted torrents (404) are skipped - not retried, not counted as failed.
    Returns (torrents, number of fetches still failed after the retry).
    """
    async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers={"User-Agent": USER_AGENT}) as client:
        tasks = [_fetch_one(meta, client) for meta in metas]
        raw = await asyncio.gather(*tasks)

        failed = [meta for meta, r in zip(metas, raw) if r is None]
        if failed:
            logger.info(f"[Nyaa] retrying {len(failed)} failed fetches")
            retry_tasks = [_fetch_one(meta, client) for meta in failed]
            retry_raw = await asyncio.gather(*retry_tasks)
            raw = [r for r in raw if r is not None] + retry_raw

    results = [r for r in raw if isinstance(r, dict)]
    gone = sum(1 for r in raw if r is _GONE)
    failed_count = sum(1 for r in raw if r is None)

    summary = f"[Nyaa] fetched {len(results)}/{len(metas)} torrent pages"
    if gone or failed_count:
        summary += f" ({gone} deleted, {failed_count} failed)"
    logger.info(summary)
    return results, failed_count
