import logging
import re
from datetime import datetime, timezone
from html import unescape

from .seadex import _count_features

logger = logging.getLogger(__name__)

BASE_URL = "https://animebytes.tv"

_PROPERTY_SPLIT_RE = re.compile(r" \| | / ")
_DROPPED_PROPERTIES = {"freeleech", "free"}
_GROUP_PROPERTY_PREFIXES = ("softsubs", "hardsubs", "raw", "translated")
_PAREN_RE = re.compile(r"\(([^)]*)\)")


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
        "downloadVolumeFactor": _factor(torrent.get("RawDownMultiplier")),
        "uploadVolumeFactor": _factor(torrent.get("RawUpMultiplier")),
        "minimumRatio": "1",
        "minimumSeedTime": str(259200 + 18000 * (size // 1024 ** 3)),
    }
