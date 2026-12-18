import asyncio
import json
import logging
import time

import httpx
import pytest

from app import ab, anilist, seadex
from app.config import USER_AGENT, settings

GIB = 1024 ** 3

# Synthetic search response - made-up content in the shape the code reads
SAMPLE = {
    "Results": 2,
    "Pagination": {"Current": 1, "Max": 1.0},
    "Matches": 2,
    "Groups": [
        {
            "ID": 900,
            "CategoryName": "Manga",
            "FullName": "Some Manga - Manga&nbsp;&nbsp;[2020]",
            "GroupName": "Manga",
            "SeriesName": "Some Manga",
            "Year": "2020",
            "Torrents": [{
                "ID": 9001, "EditionData": {"EditionTitle": "Volumes 01-02"},
                "RawDownMultiplier": 1.0, "RawUpMultiplier": 1.0,
                "Link": "https://example.invalid/torrent/9001/download/PASSKEY",
                "Property": "Translated  (Someone)", "Seeders": 1, "Leechers": 0,
                "Size": 1000, "FileCount": 1,
                "FileList": [{"filename": "v01.cbz", "size": 1000}],
                "UploadTime": "2024-01-01 00:00:00",
            }],
        },
        {
            "ID": 86576,
            "CategoryName": "Anime",
            "FullName": "Frieren: Beyond Journey&#39;s End - TV Series&nbsp;&nbsp;[2023]",
            "GroupName": "TV Series",
            "SeriesName": "Frieren: Beyond Journey&#39;s End",
            "Year": "2023",
            "Torrents": [
                {
                    "ID": 1167293, "EditionData": {"EditionTitle": ""},
                    "RawDownMultiplier": 0.0, "RawUpMultiplier": 1.0,
                    "Link": "https://example.invalid/torrent/1167293/download/PASSKEY",
                    "Property": "Blu-ray | MKV | h264 | 1080p | FLAC 2.0 | Dual Audio | Softsubs (PMR) | Freeleech",
                    "Seeders": 40, "Leechers": 2, "Size": 201648714547, "FileCount": 2,
                    "FileList": [
                        {"filename": "Frieren - 01.mkv", "size": 7 * GIB},
                        {"filename": "Frieren - 02.mkv", "size": 7 * GIB},
                    ],
                    "UploadTime": "2025-04-20 06:07:45",
                },
                {
                    "ID": 1105146, "EditionData": {"EditionTitle": ""},
                    "RawDownMultiplier": 1.0, "RawUpMultiplier": 1.0,
                    "Link": "https://example.invalid/torrent/1105146/download/PASSKEY",
                    "Property": "Web | MKV | h264 | 848x480 | AAC 2.0 | Softsubs (SubsPlease)",
                    "Seeders": 3, "Leechers": 0, "Size": 5 * GIB, "FileCount": 1,
                    "FileList": [{"filename": "Frieren - 01 (480p).mkv", "size": 5 * GIB}],
                    "UploadTime": "2024-03-22 15:35:43",
                },
            ],
        },
    ],
}
TV_GROUP = SAMPLE["Groups"][1]
PMR = TV_GROUP["Torrents"][0]
META = {"abGroupId": 86576, "abTorrentId": 1167293, "alID": 154587, "best": True,
        "tags": [], "releaseGroup": "PMR", "features": 0}


# ── Parsing and release names ──────────────────────────────────────────────────

def test_parse_properties():
    assert ab._parse_properties(PMR["Property"]) == [
        "Blu-ray", "MKV", "h264", "1080p", "FLAC 2.0", "Dual Audio", "Softsubs (PMR)",
    ]
    assert ab._parse_properties("Translated  (Kirei Cake) | Free") == ["Translated (Kirei Cake)"]


def test_release_group_fallback():
    meta = {**META, "releaseGroup": ""}
    assert ab._release_group(meta, ["Web", "Softsubs (SubsPlease)"]) == "SubsPlease"
    assert ab._release_group(meta, ["Web", "MKV"]) == ""
    assert ab._release_group(META, ["Softsubs (Other)"]) == "PMR"


def test_build_title_tv():
    assert ab._build_title(TV_GROUP, PMR, META) == (
        "[PMR] Frieren: Beyond Journey's End "
        "[Blu-ray][MKV][h264][1080p][FLAC 2.0][Dual Audio][Softsubs (PMR)]"
    )


def test_build_title_movie_has_year():
    group = {"ID": 1, "GroupName": "Movie", "SeriesName": "Sword of the Stranger", "Year": "2007"}
    torrent = {**PMR, "Property": "Blu-ray | MKV | Softsubs (X)", "EditionData": None}
    title = ab._build_title(group, torrent, {**META, "releaseGroup": ""})
    assert title == "[X] Sword of the Stranger 2007 [Blu-ray][MKV][Softsubs (X)]"


def test_build_title_edition():
    torrent = {**PMR, "EditionData": {"EditionTitle": "Episodes 01-28"}}
    assert ab._build_title(TV_GROUP, torrent, META).startswith(
        "[PMR] Frieren: Beyond Journey's End Episodes 01-28 [Blu-ray]"
    )


def test_to_torrent_fields():
    t = ab._to_torrent(TV_GROUP, PMR, META)
    size = PMR["Size"]
    assert t["link"].endswith("/download/PASSKEY")
    assert t["downloadVolumeFactor"] == "0"
    assert t["uploadVolumeFactor"] == "1"
    assert t["minimumRatio"] == "1"
    assert t["minimumSeedTime"] == str(259200 + 18000 * (size // GIB))
    assert t["pubDate"] == "Sun, 20 Apr 2025 06:07:45 GMT"
    assert t["hash"] == ""
    assert t["viewUrl"] == f"{ab.BASE_URL}/torrents.php?id=86576&torrentid=1167293"
    assert t["size"] == str(size)
    assert t["seeders"] == "40"
    assert t["peers"] == "42"
    assert t["best"] is True


def test_to_torrent_bad_upload_time():
    assert ab._to_torrent(TV_GROUP, {**PMR, "UploadTime": "garbage"}, META)["pubDate"] == ""


def test_to_torrent_features_fallback():
    mapped = [{"name": f["filename"], "length": f["size"]} for f in PMR["FileList"]]
    assert ab._to_torrent(TV_GROUP, PMR, META)["features"] == seadex._count_features(mapped) == 2
    assert ab._to_torrent(TV_GROUP, PMR, {**META, "features": 3})["features"] == 3


# ── Search client ──────────────────────────────────────────────────────────────

PASSKEY = "k" * 32
TITLES = ["Sousou no Frieren", "Frieren: Beyond Journey's End", "Frieren", "Frieren TV", "Fifth"]
EMPTY = {"Groups": [], "Pagination": {"Current": 1, "Max": 1.0}}


@pytest.fixture
def ab_on(monkeypatch):
    """AB credentials set, and AniList titles served from a fake."""
    monkeypatch.setattr(settings, "ab_username", "someone")
    monkeypatch.setattr(settings, "ab_passkey", PASSKEY)
    calls = []

    async def fake_titles(anilist_id):
        calls.append(anilist_id)
        return list(TITLES), True

    monkeypatch.setattr(anilist, "fetch_titles", fake_titles)
    return calls


def responder(mock_http, *responses):
    """Serve responses in order (the last one repeats); returns the request log."""
    requests = []

    def handler(request):
        requests.append(request)
        r = responses[min(len(requests), len(responses)) - 1]
        return r if isinstance(r, httpx.Response) else httpx.Response(200, json=r)

    mock_http(handler)
    return requests


def run(metas):
    return asyncio.run(ab.fetch_all_torrents(metas))


@pytest.mark.parametrize("username, passkey, enabled", [
    ("", "k" * 32, False),
    ("someone", "", False),
    ("someone", "k" * 31, False),
    ("someone", "k" * 32, True),
    ("someone", "k" * 48, True),
    ("someone", "k" * 56, True),
])
def test_is_enabled(monkeypatch, username, passkey, enabled):
    monkeypatch.setattr(settings, "ab_username", username)
    monkeypatch.setattr(settings, "ab_passkey", passkey)
    assert ab.is_enabled() is enabled


def test_finds_torrent_on_first_title(mock_http, ab_on):
    requests = responder(mock_http, SAMPLE)
    torrents, failed = run([META])
    assert failed == 0
    assert [t["viewUrl"] for t in torrents] == [f"{ab.BASE_URL}/torrents.php?id=86576&torrentid=1167293"]
    [req] = requests
    params = dict(req.url.params)
    assert str(req.url).startswith(ab.SEARCH_URL + "?")
    assert params["type"] == "anime"
    assert params["limit"] == "50"
    assert params["searchstr"] == TITLES[0]
    assert PASSKEY in params.values()
    assert params["username"] == "someone"
    assert req.headers["user-agent"] == USER_AGENT


def test_falls_back_to_next_title(mock_http, ab_on):
    requests = responder(mock_http, EMPTY, SAMPLE)
    torrents, failed = run([META])
    assert (len(torrents), failed) == (1, 0)
    assert [r.url.params["searchstr"] for r in requests] == TITLES[:2]


def test_follows_second_page_only(mock_http, ab_on):
    page1 = {"Groups": [SAMPLE["Groups"][0]], "Pagination": {"Current": 1, "Max": 3.0}}
    requests = responder(mock_http, page1, {**SAMPLE, "Pagination": {"Current": 2, "Max": 3.0}})
    torrents, failed = run([META])
    assert (len(torrents), failed) == (1, 0)
    assert [(r.url.params["searchstr"], r.url.params["page"]) for r in requests] == [
        (TITLES[0], "1"), (TITLES[0], "2"),
    ]


def test_gives_up_after_title_and_page_caps(mock_http, ab_on):
    requests = responder(mock_http, {"Groups": [], "Pagination": {"Current": 1, "Max": 9.0}})
    assert run([META]) == ([], 0)
    assert len(requests) == min(ab.AB_MAX_TITLES, len(ab._search_titles(TITLES))) * ab.AB_MAX_PAGES


def test_not_found_is_not_failed(mock_http, ab_on):
    responder(mock_http, SAMPLE)
    assert run([{**META, "abTorrentId": 1}]) == ([], 0)


def test_error_field_counts_as_failed(mock_http, ab_on):
    requests = responder(mock_http, {"error": "Invalid passkey"})
    assert run([META]) == ([], 1)
    assert len(requests) == 2  # one retry


def test_non_json_counts_as_failed(mock_http, ab_on):
    responder(mock_http, httpx.Response(200, text="<html>maintenance</html>"))
    assert run([META]) == ([], 1)


def test_retry_then_success(mock_http, ab_on):
    responder(mock_http, httpx.Response(500), SAMPLE)
    torrents, failed = run([META])
    assert (len(torrents), failed) == (1, 0)


def test_bom_tolerated(mock_http, ab_on):
    body = b"\xef\xbb\xbf" + json.dumps(SAMPLE).encode()
    responder(mock_http, httpx.Response(200, content=body, headers={"content-type": "application/json"}))
    assert len(run([META])[0]) == 1


def test_titles_lookup_failed(mock_http, monkeypatch, ab_on):
    async def failing_titles(anilist_id):
        return [], False

    monkeypatch.setattr(anilist, "fetch_titles", failing_titles)
    requests = responder(mock_http, SAMPLE)
    assert run([META, {**META, "abTorrentId": 1105146}]) == ([], 2)
    assert requests == []



def test_titles_failure_logged_as_ab(mock_http, monkeypatch, ab_on, caplog):
    async def failing_titles(anilist_id):
        return [], False

    monkeypatch.setattr(anilist, "fetch_titles", failing_titles)
    responder(mock_http, SAMPLE)
    caplog.set_level(logging.WARNING, logger="app.ab")
    run([META])
    assert any(r.getMessage().startswith("[AB] AniList titles unavailable") for r in caplog.records)


def test_one_search_serves_several_torrents(mock_http, ab_on):
    requests = responder(mock_http, SAMPLE)
    torrents, failed = run([META, {**META, "abTorrentId": 1105146, "best": False}])
    assert (len(torrents), failed, len(requests)) == (2, 0, 1)


def test_deadline_counts_unsettled_as_failed(mock_http, monkeypatch, ab_on):
    monkeypatch.setattr(ab, "AB_DEADLINE", 0)
    requests = responder(mock_http, SAMPLE)
    assert run([META]) == ([], 1)
    assert requests == []


def test_pacer_gap(mock_http, monkeypatch, ab_on):
    monkeypatch.setattr(ab, "AB_REQUEST_INTERVAL", 0.05)
    starts = []

    def handler(request):
        starts.append(time.monotonic())
        return httpx.Response(200, json=SAMPLE)

    mock_http(handler)
    run([META, {**META, "alID": 1, "abGroupId": 999, "abTorrentId": 5}])  # second one is never found
    assert len(starts) >= 2
    assert starts[1] - starts[0] >= 0.05


def test_passkey_never_logged(mock_http, caplog, ab_on):
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="httpx")
    responder(mock_http, httpx.Response(500))
    assert run([META]) == ([], 1)
    assert PASSKEY not in caplog.text
    assert "=***" in caplog.text


def test_one_request_in_flight(mock_http, ab_on):
    in_flight, peak = [0], [0]

    async def handler(request):
        in_flight[0] += 1
        peak[0] = max(peak[0], in_flight[0])
        await asyncio.sleep(0.02)
        in_flight[0] -= 1
        return httpx.Response(200, json=SAMPLE)

    mock_http(handler)

    async def both():
        return await asyncio.gather(ab.fetch_all_torrents([META]), ab.fetch_all_torrents([{**META, "alID": 1}]))

    asyncio.run(both())
    assert peak[0] == 1


@pytest.mark.parametrize("body", [
    {"Groups": {"86576": {}}, "Pagination": {"Max": 1.0}},
    {"Groups": [{"ID": "abc", "Torrents": []}, "junk"], "Pagination": {"Max": 1.0}},
    {"Groups": [{"ID": 86576, "Torrents": [{"ID": None}]}], "Pagination": None},
])
def test_odd_response_shapes_do_not_crash(mock_http, ab_on, body):
    responder(mock_http, body)
    torrents, failed = run([META])
    assert torrents == []


def test_passkey_masked_anywhere_in_httpx_logs(caplog, ab_on):
    caplog.set_level(logging.DEBUG, logger="httpx")
    logging.getLogger("httpx").info("redirect to %s", f"https://example.invalid/torrent/1/download/{PASSKEY}")
    assert PASSKEY not in caplog.text
    assert "/download/***" in caplog.text


# ── lookup: per-torrent outcome ────────────────────────────────────────────────

def test_lookup_reports_failed_ids(mock_http, ab_on):
    responder(mock_http, {"error": "nope"})
    metas = [META, {**META, "abTorrentId": 1105146}]
    assert asyncio.run(ab.lookup(metas)) == ([], {1167293, 1105146})


def test_lookup_found_and_missing(mock_http, ab_on):
    responder(mock_http, SAMPLE)
    torrents, failed = asyncio.run(ab.lookup([META, {**META, "abTorrentId": 1}]))
    assert [t["abTorrentId"] for t in torrents] == [1167293]
    assert failed == set()


def test_lookup_deadline_marks_rest_failed(mock_http, monkeypatch, ab_on):
    monkeypatch.setattr(ab, "AB_DEADLINE", 0)
    responder(mock_http, SAMPLE)
    metas = [META, {**META, "alID": 2, "abTorrentId": 1105146}]
    assert asyncio.run(ab.lookup(metas)) == ([], {1167293, 1105146})


def test_lookup_retries_not_found_under_other_entries(mock_http, monkeypatch, ab_on):
    searched = []

    async def titles(anilist_id):
        return [f"title-{anilist_id}"], True

    monkeypatch.setattr(anilist, "fetch_titles", titles)

    def handler(request):
        searched.append(request.url.params["searchstr"])
        return httpx.Response(200, json=SAMPLE if request.url.params["searchstr"] == "title-2" else EMPTY)

    mock_http(handler)
    torrents, failed = asyncio.run(ab.lookup([{**META, "alID": 1, "altAlIDs": [2]}]))
    assert [t["abTorrentId"] for t in torrents] == [1167293]
    assert failed == set()
    assert searched == ["title-1", "title-2"]



EGYPT_GROUP = {**TV_GROUP, "ID": 23163, "SeriesName": "Frieren: Beyond Journey&#39;s End Season 2",
               "Torrents": [{**PMR, "ID": 983772}]}
EGYPT_META = {**META, "alID": 2, "abGroupId": 23163, "abTorrentId": 983772}


def test_one_search_serves_every_entry(mock_http, monkeypatch, ab_on):
    async def titles(anilist_id):
        return [f"title-{anilist_id}"], True

    monkeypatch.setattr(anilist, "fetch_titles", titles)
    requests = responder(mock_http, {**SAMPLE, "Groups": SAMPLE["Groups"] + [EGYPT_GROUP]})
    torrents, failed = asyncio.run(ab.lookup([META, EGYPT_META]))
    assert sorted(t["abTorrentId"] for t in torrents) == [983772, 1167293]
    assert failed == set()
    assert [r.url.params["searchstr"] for r in requests] == ["title-154587"]


def test_other_entries_titles_tried_without_shared_torrents(mock_http, monkeypatch, ab_on):
    async def titles(anilist_id):
        return [f"title-{anilist_id}"], True

    monkeypatch.setattr(anilist, "fetch_titles", titles)
    searched = []

    def handler(request):
        searched.append(request.url.params["searchstr"])
        if request.url.params["searchstr"] == "title-2":
            return httpx.Response(200, json={**SAMPLE, "Groups": SAMPLE["Groups"] + [EGYPT_GROUP]})
        return httpx.Response(200, json=EMPTY)

    mock_http(handler)
    torrents, failed = asyncio.run(ab.lookup([META, EGYPT_META]))
    assert sorted(t["abTorrentId"] for t in torrents) == [983772, 1167293]
    assert searched == ["title-154587", "title-2"]


def test_titles_failure_of_one_entry_does_not_fail_torrents_found_elsewhere(mock_http, monkeypatch, ab_on):
    async def titles(anilist_id):
        return ([f"title-{anilist_id}"], True) if anilist_id == 154587 else ([], False)

    monkeypatch.setattr(anilist, "fetch_titles", titles)
    responder(mock_http, {**SAMPLE, "Groups": SAMPLE["Groups"] + [EGYPT_GROUP]})
    torrents, failed = asyncio.run(ab.lookup([META, EGYPT_META]))
    assert len(torrents) == 2 and failed == set()


@pytest.mark.parametrize("title, base", [
    ("Kusuriya no Hitorigoto 2nd Season", "Kusuriya no Hitorigoto"),
    ("The Apothecary Diaries Season 2", "The Apothecary Diaries"),
    ("Some Show: Season 3", "Some Show"),
    ("Some Show 2nd Season Part 2", "Some Show"),
    ("Some Show 3rd Cour", "Some Show"),
    ("Sousou no Frieren", "Sousou no Frieren"),
    ("Season 2", "Season 2"),
    # markers the round-1 audit found AB doesn't carry
    ("Date A Live V", "Date A Live"),
    ("OBSOLETE Part II", "OBSOLETE"),
    ("Gakusen Toshi Asterisk 2", "Gakusen Toshi Asterisk"),
    ("Spice and Wolf II Specials", "Spice and Wolf"),
    ("Uchi no Maid ga Uzasugiru! OVA", "Uchi no Maid ga Uzasugiru!"),
    ("Golden Kamuy 2nd Season OVA", "Golden Kamuy"),
    ("Bakuman. 2nd Season Special", "Bakuman."),
    ("Arifureta Shokugyou de Sekai Saikyou 2nd season Special", "Arifureta Shokugyou de Sekai Saikyou"),
    ("Nine 3: Kanketsu-hen", "Nine"),
    ("SHAMAN KING (2021)", "SHAMAN KING"),
    ("Ranma 1/2 (2024) 2nd Season", "Ranma 1/2"),
    ("Girls und Panzer: Saishuushou 2", "Girls und Panzer"),
    ("Blue Exorcist: The Movie", "Blue Exorcist"),
])
def test_season_stripped_title(title, base):
    assert ab._strip_markers(ab._normalize(title)) == base


@pytest.mark.parametrize("title, cut", [
    ("Mushoku Tensei: Isekai Ittara Honki Dasu Part 2 - Eris no Goblin Toubatsu", "Mushoku Tensei"),
    ("Overlord: Ple Ple Pleiades - Nazarick Saidai no Kiki", "Overlord"),
    ("Fate/stay night: Unlimited Blade Works 2nd Season - sunny day", "Fate/stay night"),
    ("Sakamoto desu ga?: Sakamoto Deshita?", "Sakamoto desu ga?"),
    ("FAIRY TAIL × RAVE", "FAIRY TAIL"),
    ("Re:Zero kara Hajimeru Isekai Seikatsu", "Re:Zero kara Hajimeru Isekai Seikatsu"),
    ("Hunter x Hunter (2011)", "Hunter x Hunter (2011)"),
])
def test_subtitle_cut(title, cut):
    assert ab._cut_subtitle(title) == cut


@pytest.mark.parametrize("title, normal", [
    ("Space☆Dandy", "Space Dandy"),
    ("SPY×FAMILY", "SPYxFAMILY"),
    ("Frieren: Beyond Journey’s End", "Frieren: Beyond Journey's End"),
    ("Love Live! The Movie – Finale", "Love Live! The Movie - Finale"),
])
def test_normalize(title, normal):
    assert ab._normalize(title) == normal


def test_search_titles_order():
    titles = ["Mushoku Tensei: Isekai Ittara Honki Dasu Part 2 - Eris no Goblin Toubatsu",
              "Mushoku Tensei: Jobless Reincarnation Cour 2 - Eris the Goblin Slayer",
              "무직전생", "Mushoku Tensei Cour 2 Special"]
    assert ab._search_titles(titles) == [
        titles[0], titles[1],
        "Mushoku Tensei: Isekai Ittara Honki Dasu - Eris no Goblin Toubatsu",
        "Mushoku Tensei: Jobless Reincarnation - Eris the Goblin Slayer",
        "Mushoku Tensei",
    ]


def test_search_titles_skip_non_latin_synonyms():
    titles = ["Cowboy Bebop", "카우보이 비밥", "קאובוי ביבופ", "Kaubōi Bibappu"]
    assert ab._search_titles(titles) == ["Cowboy Bebop", "Kaubōi Bibappu"]


def test_title_cap_is_6():
    assert ab.AB_MAX_TITLES == 6


def test_moved_torrent_found_in_another_group(mock_http, ab_on):
    # SeaDex names group 86576, but AB moved the torrent into group 23163
    moved = {**TV_GROUP, "ID": 23163, "Torrents": [PMR]}
    responder(mock_http, {**SAMPLE, "Groups": [{**TV_GROUP, "Torrents": []}, moved]})
    torrents, failed = run([META])
    assert failed == 0
    assert [t["viewUrl"] for t in torrents] == [f"{ab.BASE_URL}/torrents.php?id=23163&torrentid=1167293"]


def test_torrent_missing_from_its_group_keeps_searching(mock_http, ab_on):
    moved = {**TV_GROUP, "ID": 23163, "Torrents": [PMR]}
    requests = responder(mock_http, {**SAMPLE, "Groups": [{**TV_GROUP, "Torrents": []}]},
                         {**SAMPLE, "Groups": [moved]})
    torrents, failed = run([META])
    assert (len(torrents), failed, len(requests)) == (1, 0, 2)


def test_deadline_scales_with_entries(mock_http, monkeypatch, ab_on):
    budgets = []
    real = ab._request

    async def spy(client, title, page, deadline):
        budgets.append(deadline - asyncio.get_running_loop().time())
        return await real(client, title, page, deadline)

    monkeypatch.setattr(ab, "_request", spy)
    responder(mock_http, EMPTY)
    asyncio.run(ab.lookup([{**META, "alID": 1}]))
    one = budgets[0]
    budgets.clear()
    asyncio.run(ab.lookup([{**META, "alID": 1}, {**META, "alID": 2, "abTorrentId": 5}]))
    two = budgets[0]
    budgets.clear()
    asyncio.run(ab.lookup([{**META, "alID": i, "abTorrentId": i} for i in range(1, 11)]))
    ten = budgets[0]
    assert ab.AB_DEADLINE - 1 < one <= ab.AB_DEADLINE
    assert 2 * ab.AB_DEADLINE - 1 < two <= 2 * ab.AB_DEADLINE
    assert ab.AB_MAX_DEADLINE - 1 < ten <= ab.AB_MAX_DEADLINE


def test_deadline_values():
    assert (ab.AB_DEADLINE, ab.AB_MAX_DEADLINE) == (45, 90)


def test_season_titles_fall_back_to_series_title(mock_http, monkeypatch, ab_on):
    # AB names every season's group after the series ("The Apothecary Diaries"),
    # so the season-suffixed AniList titles match nothing
    titles = ["Kusuriya no Hitorigoto 2nd Season", "The Apothecary Diaries Season 2",
              "Die Tagebücher der Apothekerin Season 2", "Diários de uma Apotecária 2ª Temporada"]

    async def season_titles(anilist_id):
        return list(titles), True

    monkeypatch.setattr(anilist, "fetch_titles", season_titles)
    searched = []

    def handler(request):
        searched.append(request.url.params["searchstr"])
        return httpx.Response(200, json=SAMPLE if searched[-1] == "Kusuriya no Hitorigoto" else EMPTY)

    mock_http(handler)
    torrents, failed = run([META])
    assert (len(torrents), failed) == (1, 0)
    assert searched == titles[:2] + ["Kusuriya no Hitorigoto"]
