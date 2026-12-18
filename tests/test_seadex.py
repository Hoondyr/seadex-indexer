import asyncio

import httpx

from app import seadex
from app.config import USER_AGENT

GIB = 1024 ** 3


# ── Feature counting (Radarr ID attrs) ─────────────────────────────────────────

def test_single_movie_with_extras_counts_one():
    files = [
        {"name": "Movie (2016) [BD 1080p].mkv", "length": 30 * GIB},
        {"name": "Extras/NCED.mkv", "length": GIB // 4},
        {"name": "Extras/Trailer.mp4", "length": GIB // 10},
        {"name": "Movie.en.ass", "length": 100_000},
    ]
    assert seadex._count_features(files) == 1


def test_batch_counts_every_full_length_video():
    files = [{"name": f"Show - {i:02d}.mkv", "length": int(1.4 * GIB) + i} for i in range(1, 13)]
    files.append({"name": "Show - NCOP.mkv", "length": GIB // 8})
    assert seadex._count_features(files) == 12


def test_no_video_files_counts_zero():
    assert seadex._count_features([]) == 0
    assert seadex._count_features([{"name": "Subs.ass", "length": 1000}]) == 0


# ── Nyaa torrent extraction ────────────────────────────────────────────────────

def test_extract_nyaa_torrents_skips_other_trackers():
    entries = [
        {
            "alID": 154587,
            "expand": {"trs": [
                {
                    "tracker": "Nyaa",
                    "url": "https://nyaa.si/view/1961373",
                    "isBest": True,
                    "tags": ["Dual Audio"],
                    "releaseGroup": "PMR",
                    "files": [{"name": "Frieren.mkv", "length": 20 * GIB}],
                },
                {"tracker": "AB", "url": "/torrents.php?id=1&torrentid=2", "isBest": True},
                {
                    "tracker": "Nyaa",
                    "url": "https://nyaa.si/view/1998171",
                    "isBest": False,
                    "tags": None,
                    "releaseGroup": "LostYears",
                },
            ]},
        },
        {"alID": 1},  # entry without expanded torrents
    ]
    assert seadex.extract_nyaa_torrents(entries) == [
        {
            "nyaaId": "1961373",
            "viewUrl": "https://nyaa.si/view/1961373",
            "best": True,
            "tags": ["Dual Audio"],
            "releaseGroup": "PMR",
            "features": 1,
        },
        {
            "nyaaId": "1998171",
            "viewUrl": "https://nyaa.si/view/1998171",
            "best": False,
            "tags": [],
            "releaseGroup": "LostYears",
            "features": 0,
        },
    ]


# ── SeaDex API ─────────────────────────────────────────────────────────────────

def test_query_follows_pagination(mock_http):
    seen = []

    def handler(request):
        params = request.url.params
        seen.append((params["filter"], params["expand"], params["page"], request.headers["user-agent"]))
        page = int(params["page"])
        return httpx.Response(200, json={"items": [{"alID": page}], "totalPages": 2})

    mock_http(handler)
    items = asyncio.run(seadex.query_seadex([101348, 101349]))
    assert items == [{"alID": 1}, {"alID": 2}]
    assert seen == [
        ("alID=101348||alID=101349", "trs", "1", USER_AGENT),
        ("alID=101348||alID=101349", "trs", "2", USER_AGENT),
    ]


def test_query_failure_returns_none(mock_http):
    mock_http(lambda request: httpx.Response(502, text="Bad Gateway"))
    assert asyncio.run(seadex.query_seadex([1])) is None


def test_query_without_ids_skips_request(mock_http):
    def handler(request):
        raise AssertionError("no request expected")

    mock_http(handler)
    assert asyncio.run(seadex.query_seadex([])) == []


def test_extract_ab_torrents_skips_other_trackers():
    entries = [{
        "alID": 154587,
        "expand": {"trs": [
            {"tracker": "Nyaa", "url": "https://nyaa.si/view/1961373", "isBest": True},
            {"tracker": "AB", "url": "/torrents.php?id=86576&torrentid=1167293",
             "isBest": True, "tags": ["Dual Audio"], "releaseGroup": "PMR",
             "files": [{"name": "Frieren.mkv", "length": 20 * GIB}]},
            {"tracker": "AB", "url": "/torrents.php?torrentid=5&id=6", "isBest": False, "tags": None},
            {"tracker": "AB", "url": "/torrents.php?id=7"},  # no torrentid - skipped
        ]},
    }, {"alID": 1}]
    assert seadex.extract_ab_torrents(entries) == [
        {"abGroupId": 86576, "abTorrentId": 1167293, "alID": 154587, "best": True,
         "tags": ["Dual Audio"], "releaseGroup": "PMR", "features": 1},
        {"abGroupId": 6, "abTorrentId": 5, "alID": 154587, "best": False,
         "tags": [], "releaseGroup": "", "features": 0},
    ]
