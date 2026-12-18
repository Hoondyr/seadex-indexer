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


# ── Release pairing (AB first, Nyaa fallback) ─────────────────────────────────

def rec(tracker, id, group="PMR", best=True, dual=False):
    url = f"https://nyaa.si/view/{id}" if tracker == "Nyaa" else f"/torrents.php?id=10&torrentid={id}"
    return {"tracker": tracker, "url": url, "releaseGroup": group, "isBest": best, "dualAudio": dual}


def entry(al_id, *records):
    return {"alID": al_id, "expand": {"trs": list(records)}}


def ids(release):
    return [m["nyaaId"] for m in release["nyaa"]], [m["abTorrentId"] for m in release["ab"]]


def test_group_releases_pairs_nyaa_and_ab():
    releases = seadex.group_releases([entry(1, rec("Nyaa", 1, dual=True), rec("AB", 2, dual=True))])
    assert [ids(r) for r in releases] == [(["1"], [2])]


def test_group_releases_pairs_case_insensitively():
    releases = seadex.group_releases([entry(1, rec("Nyaa", 1, group="PMR"), rec("AB", 2, group=" pmr "))])
    assert [ids(r) for r in releases] == [(["1"], [2])]


def test_group_releases_keeps_best_alt_and_dual_audio_apart():
    releases = seadex.group_releases([entry(1, rec("Nyaa", 1, best=True), rec("AB", 2, best=False))])
    assert [ids(r) for r in releases] == [(["1"], []), ([], [2])]
    releases = seadex.group_releases([entry(1, rec("Nyaa", 1, dual=True), rec("AB", 2, dual=False))])
    assert [ids(r) for r in releases] == [(["1"], []), ([], [2])]


def test_group_releases_split_ab_copy():
    releases = seadex.group_releases([entry(1, rec("Nyaa", 1), rec("AB", 2), rec("AB", 3))])
    assert [ids(r) for r in releases] == [(["1"], [2, 3])]


def test_group_releases_empty_group_never_pairs():
    releases = seadex.group_releases([entry(1, rec("Nyaa", 1, group=""), rec("AB", 2, group=""))])
    assert [ids(r) for r in releases] == [(["1"], []), ([], [2])]


def test_group_releases_per_entry():
    releases = seadex.group_releases([entry(1, rec("Nyaa", 1)), entry(2, rec("AB", 2)), {"alID": 3}])
    assert [ids(r) for r in releases] == [(["1"], []), ([], [2])]
    assert releases[1]["ab"][0]["alID"] == 2


def test_group_releases_drops_other_trackers():
    assert seadex.group_releases([entry(1, {"tracker": "Other", "url": "x", "releaseGroup": "PMR"})]) == []


def test_group_releases_merges_release_shared_by_entries():
    shared = [rec("Nyaa", 1), rec("AB", 2)]
    releases = seadex.group_releases([entry(20474, *shared), entry(20799, *shared)])
    assert [ids(r) for r in releases] == [(["1"], [2])]
    assert releases[0]["ab"][0]["alID"] == 20474
    assert releases[0]["ab"][0]["altAlIDs"] == [20799]
