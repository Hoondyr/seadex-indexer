import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from html import unescape
from typing import Optional

import httpx

from . import anilist
from .config import USER_AGENT, settings
from .seadex import _count_features

logger = logging.getLogger(__name__)

BASE_URL = "https://animebytes.tv"
SEARCH_URL = f"{BASE_URL}/scrape.php"

AB_REQUEST_INTERVAL = 3.0   # minimum seconds between request starts
AB_MAX_TITLES = 4           # titles tried per SeaDex entry
AB_MAX_PAGES = 2            # result pages read per title
AB_DEADLINE = 30            # seconds one lookup call may spend
_PASSKEY_LENGTHS = (32, 48, 56)
# A trailing season / part / cour marker: AB often names every season's group
# after the series alone, so season-suffixed titles find nothing
_SEASON_SUFFIX_RE = re.compile(
    r"[\s:\-]+(?:\d+(?:st|nd|rd|th)\s+(?:season|part|cour)|(?:season|part|cour)\s+\d+)\s*$",
    re.IGNORECASE,
)

# One request at a time across all searches
_pacer_lock = asyncio.Lock()
_last_start = 0.0

class _PasskeyFilter(logging.Filter):
    """Mask the passkey wherever it appears in what httpx logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        passkey = settings.ab_passkey
        if passkey:
            message = record.getMessage()
            if passkey in message:
                record.msg = message.replace(passkey, "***")
                record.args = ()
        return True


logging.getLogger("httpx").addFilter(_PasskeyFilter())


def is_enabled() -> bool:
    """True when AB credentials are set and the passkey length is valid."""
    return bool(settings.ab_username) and len(settings.ab_passkey) in _PASSKEY_LENGTHS

_PROPERTY_SPLIT_RE = re.compile(r" \| | / ")
_DROPPED_PROPERTIES = {"freeleech", "free"}
_GROUP_PROPERTY_PREFIXES = ("softsubs", "hardsubs", "raw", "translated")
_PAREN_RE = re.compile(r"\(([^)]*)\)")


def _strip_season(title: str) -> str:
    """The title with any trailing season, part or cour markers removed."""
    while True:
        base = _SEASON_SUFFIX_RE.sub("", title)
        if base == title or not base:
            return title
        title = base


def _search_titles(titles: list[str]) -> list[str]:
    """AniList's romaji and English titles, then the same with the season stripped, then synonyms."""
    result: list[str] = []
    for title in titles[:2] + [_strip_season(t) for t in titles[:2]] + titles[2:]:
        if title.lower() not in (r.lower() for r in result):
            result.append(title)
    return result


def _parse_properties(prop: str) -> list[str]:
    """Split a torrent's property string into release-name tags."""
    parts = (" ".join(p.split()) for p in _PROPERTY_SPLIT_RE.split(unescape(prop or "")))
    return [p for p in parts if p and p.lower() not in _DROPPED_PROPERTIES]


def _release_group(meta: dict, properties: list[str]) -> str:
    """SeaDex's release group, else the group named in the subtitle property."""
    if meta.get("releaseGroup"):
        return meta["releaseGroup"]
    for prop in reversed(properties):
        if prop.lower().startswith(_GROUP_PROPERTY_PREFIXES):
            m = _PAREN_RE.search(prop)
            if m:
                return m.group(1).strip()
    return ""


def _build_title(group: dict, torrent: dict, meta: dict) -> str:
    """Build a release name the arrs can parse: [Group] Series [Year] Edition [props]."""
    properties = _parse_properties(torrent.get("Property", ""))
    release_group = _release_group(meta, properties)
    series = unescape(group.get("SeriesName") or group.get("FullName") or "").strip()

    parts = [f"[{release_group}]"] if release_group else []
    parts.append(series)
    if group.get("GroupName") == "Movie" and group.get("Year"):
        parts.append(str(group["Year"]))
    edition = unescape(((torrent.get("EditionData") or {}).get("EditionTitle") or "")).strip()
    if edition:
        parts.append(edition)
    if properties:
        parts.append("".join(f"[{p}]" for p in properties))
    return " ".join(parts)


def _factor(value) -> str:
    value = float(value or 0)
    return str(int(value)) if value.is_integer() else str(value)


def _pub_date(upload_time: str) -> str:
    try:
        dt = datetime.strptime(upload_time or "", "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return ""
    return dt.strftime("%a, %d %b %Y %H:%M:%S GMT")


def _to_torrent(group: dict, torrent: dict, meta: dict) -> dict:
    """Convert one search result into the torrent dict torznab consumes."""
    size = int(torrent.get("Size") or 0)
    seeders = int(torrent.get("Seeders") or 0)
    leechers = int(torrent.get("Leechers") or 0)
    features = meta.get("features", 0)
    if not features:
        files = torrent.get("FileList") or []
        features = _count_features([{"name": f.get("filename", ""), "length": f.get("size") or 0} for f in files])

    return {
        "title": _build_title(group, torrent, meta),
        "viewUrl": f"{BASE_URL}/torrents.php?id={group['ID']}&torrentid={torrent['ID']}",
        "link": torrent.get("Link", ""),
        "size": str(size),
        "seeders": str(seeders),
        "peers": str(seeders + leechers),
        "pubDate": _pub_date(torrent.get("UploadTime", "")),
        "hash": "",
        "best": meta["best"],
        "tags": meta.get("tags", []),
        "releaseGroup": meta.get("releaseGroup", ""),
        "features": features,
        "abTorrentId": meta["abTorrentId"],
        "downloadVolumeFactor": _factor(torrent.get("RawDownMultiplier")),
        "uploadVolumeFactor": _factor(torrent.get("RawUpMultiplier")),
        "minimumRatio": "1",
        "minimumSeedTime": str(259200 + 18000 * (size // 1024 ** 3)),
    }


async def _request(client: httpx.AsyncClient, title: str, page: int, deadline: float) -> object:
    """One paced search request. Returns the response dict, None on failure, or _DEADLINE."""
    global _last_start
    loop = asyncio.get_running_loop()
    async with _pacer_lock:  # held for the whole request: one in flight
        wait = max(0.0, _last_start + AB_REQUEST_INTERVAL - loop.time())
        if loop.time() + wait >= deadline:
            return _DEADLINE
        if wait:
            await asyncio.sleep(wait)
        _last_start = loop.time()
        return await _send(client, title, page)


async def _send(client: httpx.AsyncClient, title: str, page: int) -> Optional[dict]:
    params = {
        "username": settings.ab_username,
        "torrent_pass": settings.ab_passkey,
        "type": "anime",
        "searchstr": title,
        "limit": "50",
        "page": str(page),
    }
    try:
        resp = await client.get(SEARCH_URL, params=params)
        if resp.status_code != 200:
            logger.warning(f"[AB] search failed for {title!r} page {page}: HTTP {resp.status_code}")
            return None
        data = json.loads(resp.content.decode("utf-8-sig"))
    except Exception as e:
        logger.warning(f"[AB] search failed for {title!r} page {page}: {type(e).__name__}")
        return None
    if not isinstance(data, dict) or data.get("error") or not isinstance(data.get("Groups") or [], list):
        logger.warning(f"[AB] search for {title!r} returned an error response")
        return None
    return data


_DEADLINE = object()


def _as_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1


async def _search(client: httpx.AsyncClient, title: str, page: int, deadline: float) -> Optional[dict]:
    """Search once, retrying a failure once through the pacer. None if it still failed."""
    for attempt in range(2):
        data = await _request(client, title, page, deadline)
        if data is _DEADLINE:
            logger.warning(f"[AB] search for {title!r} skipped - search deadline reached")
            return None
        if data is not None:
            return data
    return None


def _match(data: dict, wanted: dict[int, dict]) -> list[dict]:
    """Pull every wanted torrent out of one search response (removing it from wanted)."""
    found: list[dict] = []
    for group in data.get("Groups") or []:
        if not isinstance(group, dict):
            continue
        group_id = _as_int(group.get("ID"))
        group_metas = [m for m in wanted.values() if m["abGroupId"] == group_id]
        if not group_metas:
            continue
        by_id = {_as_int(t.get("ID")): t for t in group.get("Torrents") or [] if isinstance(t, dict)}
        for meta in group_metas:
            del wanted[meta["abTorrentId"]]
            torrent = by_id.get(meta["abTorrentId"])
            if torrent is None:
                logger.info(f"[AB] torrent {meta['abTorrentId']} not in its group - skipping")
                continue
            found.append(_to_torrent(group, torrent, meta))
    return found


async def fetch_all_torrents(metas: list[dict]) -> tuple[list[dict], int]:
    """lookup() with the failures counted, matching nyaa.fetch_all_torrents."""
    torrents, failed = await lookup(metas)
    return torrents, len(failed)


async def lookup(metas: list[dict]) -> tuple[list[dict], set[int]]:
    """
    Look up SeaDex's AB torrents, searching by the AniList titles of every
    entry in the search (each torrent's own entry first) until all are found.
    Every response is matched against all torrents still wanted, so a search
    with one entry's titles can find another entry's torrents.
    Requests are paced globally and the whole call is bounded by AB_DEADLINE.
    Returns (torrents found, abTorrentIds whose lookup failed); anything in
    neither is not on AB.
    """
    deadline = asyncio.get_running_loop().time() + AB_DEADLINE
    wanted: dict[int, dict] = {}
    order: list[int] = []
    for meta in metas:
        wanted.setdefault(meta["abTorrentId"], meta)
        for al_id in [meta["alID"], *meta.get("altAlIDs", [])]:
            if al_id not in order:
                order.append(al_id)
    total = len(wanted)

    results: list[dict] = []
    failed: set[int] = set()
    titles_failed: set[int] = set()
    searched: set[str] = set()
    async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers={"User-Agent": USER_AGENT}) as client:
        for al_id in order:
            if not wanted:
                break
            titles, ok = await anilist.fetch_titles(al_id)
            if not ok:
                own = sum(1 for m in wanted.values() if m["alID"] == al_id)
                logger.warning(f"[AB] AniList titles unavailable for anilist={al_id} - {own} lookups failed")
                titles_failed.add(al_id)
                continue
            aborted = False
            for title in _search_titles(titles)[:AB_MAX_TITLES]:
                if title.lower() in searched:
                    continue
                searched.add(title.lower())
                for page in range(1, AB_MAX_PAGES + 1):
                    data = await _search(client, title, page, deadline)
                    if data is None:
                        aborted = True
                        break
                    results.extend(_match(data, wanted))
                    max_pages = _as_int((data.get("Pagination") or {}).get("Max")) or 1
                    if not wanted or page >= max_pages:
                        break
                if aborted or not wanted:
                    break
            if aborted:
                failed |= set(wanted)
                wanted.clear()
                break

    for torrent_id, meta in wanted.items():
        if meta["alID"] in titles_failed:
            failed.add(torrent_id)
    not_found = len(wanted) - len(failed & set(wanted))
    if not_found:
        logger.info(f"[AB] {not_found} torrents not found")

    summary = f"[AB] found {len(results)}/{total} torrents"
    if failed:
        summary += f" ({len(failed)} failed)"
    logger.info(summary)
    return results, failed
