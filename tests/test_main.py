import asyncio
import logging
import re
import time

import pytest
from fastapi.testclient import TestClient

from app import ab, anilist, cache, main, mapping, nyaa, seadex, torznab
from app.config import settings

# Not used as a context manager, so the lifespan (AniBridge download) never runs
client = TestClient(main.app)

ENTRY = {
    "alID": 154587,
    "expand": {"trs": [
        {"tracker": "Nyaa", "url": "https://nyaa.si/view/1", "isBest": True},
        {"tracker": "Nyaa", "url": "https://nyaa.si/view/2", "isBest": False},
    ]},
}
ENTRY_AB_ONLY = {
    "alID": 154587,
    "expand": {"trs": [{"tracker": "AB", "url": "/torrents.php?id=1&torrentid=2", "isBest": True}]},
}


def cached_ttl(prefix: str) -> float:
    """Remaining TTL of the single cache entry whose key starts with prefix."""
    [(_, expiry)] = [v for k, v in cache._cache.items() if k.startswith(prefix)]
    return expiry - time.monotonic()


# ── Pipeline outcome -> response and cache TTL ─────────────────────────────────

@pytest.mark.parametrize("entries, nyaa_ok, nyaa_failed, expected_ttl, kind", [
    (None, 0, 0, None, "error"),                 # SeaDex request failed
    ([], 0, 0, "negative", "empty"),             # no SeaDex entry
    ([ENTRY_AB_ONLY], 0, 0, "negative", "empty"),  # entry has no Nyaa torrents
    ([ENTRY], 0, 2, None, "error"),              # every Nyaa fetch failed
    ([ENTRY], 0, 0, "negative", "empty"),        # every Nyaa torrent deleted (404)
    ([ENTRY], 1, 1, "partial", "items"),         # some Nyaa fetches failed
    ([ENTRY], 2, 0, "result", "items"),          # full result
])
def test_search_outcomes(monkeypatch, make_torrent, entries, nyaa_ok, nyaa_failed, expected_ttl, kind):
    async def fake_query(ids):
        return entries

    async def fake_fetch(metas):
        return [make_torrent(nyaaId=str(i)) for i in range(nyaa_ok)], nyaa_failed

    monkeypatch.setattr(seadex, "query_seadex", fake_query)
    monkeypatch.setattr(nyaa, "fetch_all_torrents", fake_fetch)

    xml, ttl = asyncio.run(main._search_and_build([154587], "sonarr", 1, id_attrs={"tvdbid": "424536"}))

    assert ttl == {
        None: None,
        "negative": settings.negative_cache_ttl,
        "partial": main.PARTIAL_CACHE_TTL,
        "result": settings.result_cache_ttl,
    }[expected_ttl]
    if kind == "error":
        assert xml.lstrip().startswith("<?xml") and "<error " in xml
    elif kind == "empty":
        assert xml == torznab.empty_xml("sonarr")
    else:
        assert xml.count("<item>") == nyaa_ok


# ── Endpoints ──────────────────────────────────────────────────────────────────

@pytest.fixture
def fake_search(monkeypatch):
    """Replace the SeaDex/Nyaa pipeline; records each call's args and returns a fixed result."""
    calls = []
    result = {"xml": "<rss><channel><item/></channel></rss>", "ttl": 7200}

    async def fake(anilist_ids, mode, season=None, year=None, id_attrs=None):
        calls.append({"anilist_ids": anilist_ids, "season": season, "year": year, "id_attrs": id_attrs})
        return result["xml"], result["ttl"]

    monkeypatch.setattr(main, "_search_and_build", fake)
    return calls, result


@pytest.mark.parametrize("mode, param", [("sonarr", "tvdbid"), ("radarr", "tmdbid")])
def test_caps(mode, param):
    resp = client.get(f"/{mode}/api", params={"t": "caps"})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/xml")
    assert param in resp.text


@pytest.mark.parametrize("mode", ["sonarr", "radarr"])
def test_prowlarr_ping_gets_dummy_item(mode, fake_search):
    calls, _ = fake_search
    resp = client.get(f"/{mode}/api", params={"t": "search", "q": ""})
    assert resp.text.count("<item>") == 1
    assert calls == []


def test_sonarr_needs_season(fake_search):
    calls, _ = fake_search
    resp = client.get("/sonarr/api", params={"t": "tvsearch", "tvdbid": 424536})
    assert resp.text == torznab.empty_xml("sonarr")
    assert calls == []


def test_sonarr_unmapped_show(monkeypatch, fake_search):
    calls, _ = fake_search
    monkeypatch.setattr(mapping, "lookup_tvdb", lambda tvdb, season: [])
    resp = client.get("/sonarr/api", params={"t": "tvsearch", "tvdbid": 1, "season": 1})
    assert resp.text == torznab.empty_xml("sonarr")
    assert calls == []


def test_sonarr_cache_key(monkeypatch, fake_search):
    calls, _ = fake_search
    monkeypatch.setattr(mapping, "lookup_tvdb", lambda tvdb, season: [154587])

    def search(**params):
        client.get("/sonarr/api", params={"t": "tvsearch", **params})

    search(tvdbid=424536, season=1, ep=1)
    search(tvdbid=424536, season=1, ep=2)  # episode doesn't matter - cache hit
    assert len(calls) == 1
    assert calls[0]["id_attrs"] == {"tvdbid": "424536"}
    search(tvdbid=424536, season=2)        # other season
    search(tvdbid=999999, season=1)        # same AniList ID, other tvdbid attr
    assert len(calls) == 3


def test_upstream_error_not_cached(monkeypatch, fake_search):
    calls, result = fake_search
    result.update(xml=torznab.error_xml("SeaDex API request failed"), ttl=None)
    monkeypatch.setattr(mapping, "lookup_tvdb", lambda tvdb, season: [154587])

    for _ in range(2):
        resp = client.get("/sonarr/api", params={"t": "tvsearch", "tvdbid": 424536, "season": 1})
        assert "<error " in resp.text
    assert len(calls) == 2


def test_radarr_imdb_fallback(monkeypatch, fake_search):
    calls, _ = fake_search
    monkeypatch.setattr(mapping, "lookup_tmdb_movie", lambda tmdb: [])
    monkeypatch.setattr(mapping, "lookup_imdb_movie", lambda imdb: [164] if imdb == "tt0119698" else [])

    async def fake_year(anilist_id):
        return 1997, True

    monkeypatch.setattr(anilist, "fetch_year", fake_year)
    client.get("/radarr/api", params={"t": "movie", "tmdbid": 128, "imdbid": "tt0119698"})
    assert calls == [{
        "anilist_ids": [164],
        "season": None,
        "year": 1997,
        "id_attrs": {"tmdbid": "128", "imdb": "0119698"},
    }]


@pytest.mark.parametrize("year_result, expected_ttl", [
    ((1997, True), 7200),    # year known - full TTL
    ((None, True), 7200),    # AniList has no year - nothing to wait for
    ((None, False), 900),    # AniList unreachable - short TTL so the year tag appears soon
])
def test_radarr_ttl_follows_anilist_outcome(monkeypatch, fake_search, year_result, expected_ttl):
    monkeypatch.setattr(mapping, "lookup_tmdb_movie", lambda tmdb: [164])

    async def fake_year(anilist_id):
        return year_result

    monkeypatch.setattr(anilist, "fetch_year", fake_year)
    client.get("/radarr/api", params={"t": "movie", "tmdbid": 128})
    assert cached_ttl("seadex:result:radarr:") == pytest.approx(expected_ttl, abs=5)


@pytest.mark.parametrize("loaded, status", [(True, 200), (False, 503)])
def test_health(monkeypatch, loaded, status):
    monkeypatch.setattr(mapping, "is_loaded", lambda: loaded)
    resp = client.get("/health")
    assert resp.status_code == status
    assert resp.json()["mappings_loaded"] is loaded


# ── AB first, Nyaa as fallback ─────────────────────────────────────────────────

def rec(tracker, id, group="PMR", best=True, dual=False):
    url = f"https://nyaa.si/view/{id}" if tracker == "Nyaa" else f"/torrents.php?id=10&torrentid={id}"
    return {"tracker": tracker, "url": url, "releaseGroup": group, "isBest": best, "dualAudio": dual}


def entry(*records):
    return {"alID": 154587, "expand": {"trs": list(records)}}


@pytest.fixture
def ab_enabled(monkeypatch):
    monkeypatch.setattr(settings, "ab_username", "someone")
    monkeypatch.setattr(settings, "ab_passkey", "k" * 32)


@pytest.fixture
def pipeline(monkeypatch, make_torrent):
    """
    Fake SeaDex / AB / Nyaa. Set state["entries"], state["ab_found"] (abTorrentIds
    AB has), state["ab_failed"], state["nyaa_failed"]; read the recorded calls.
    """
    state = {"entries": [], "ab_found": set(), "ab_failed": set(), "nyaa_failed": 0,
             "ab_calls": [], "nyaa_calls": []}

    async def fake_query(ids):
        return state["entries"]

    async def fake_lookup(metas):
        state["ab_calls"].append([m["abTorrentId"] for m in metas])
        found = [
            make_torrent(nyaaId=f"ab{m['abTorrentId']}", link=f"https://example.invalid/ab/{m['abTorrentId']}",
                         abTorrentId=m["abTorrentId"], minimumRatio="1")
            for m in metas if m["abTorrentId"] in state["ab_found"]
        ]
        return found, {m["abTorrentId"] for m in metas} & state["ab_failed"]

    async def fake_nyaa(metas):
        state["nyaa_calls"].append([m["nyaaId"] for m in metas])
        ok = metas[state["nyaa_failed"]:]
        return [make_torrent(nyaaId=m["nyaaId"]) for m in ok], state["nyaa_failed"]

    monkeypatch.setattr(seadex, "query_seadex", fake_query)
    monkeypatch.setattr(ab, "lookup", fake_lookup)
    monkeypatch.setattr(nyaa, "fetch_all_torrents", fake_nyaa)
    return state


def search():
    return asyncio.run(main._search_and_build([154587], "sonarr", 1, id_attrs={"tvdbid": "424536"}))


def links(xml):
    return [link.split("/")[-1] for link in re.findall(r"<item>.*?<link>([^<]+)</link>", xml, re.DOTALL)]


def test_ab_copy_replaces_nyaa(ab_enabled, pipeline):
    pipeline.update(entries=[entry(rec("Nyaa", 1), rec("AB", 2))], ab_found={2})
    xml, ttl = search()
    assert links(xml) == ["2"]
    assert pipeline["nyaa_calls"] in ([], [[]])
    assert ttl == settings.result_cache_ttl


def test_missing_on_ab_falls_back_to_nyaa(ab_enabled, pipeline):
    pipeline.update(entries=[entry(rec("Nyaa", 1), rec("AB", 2))])
    xml, ttl = search()
    assert links(xml) == ["1.torrent"]
    assert ttl == settings.result_cache_ttl


def test_ab_failure_falls_back_with_short_ttl(ab_enabled, pipeline):
    pipeline.update(entries=[entry(rec("Nyaa", 1), rec("AB", 2))], ab_failed={2})
    xml, ttl = search()
    assert links(xml) == ["1.torrent"]
    assert ttl == main.PARTIAL_CACHE_TTL


def test_split_ab_copy_needs_every_part(ab_enabled, pipeline):
    pipeline.update(entries=[entry(rec("Nyaa", 1), rec("AB", 2), rec("AB", 3))], ab_found={2})
    assert links(search()[0]) == ["1.torrent"]

    pipeline.update(ab_found={2, 3}, nyaa_calls=[])
    assert links(search()[0]) == ["2", "3"]
    assert pipeline["nyaa_calls"] in ([], [[]])


def test_ab_only_release_with_missing_part_serves_nothing(ab_enabled, pipeline):
    pipeline.update(entries=[entry(rec("AB", 2), rec("AB", 3))], ab_found={2})
    xml, ttl = search()
    assert xml == torznab.empty_xml("sonarr")
    assert ttl == settings.negative_cache_ttl

    pipeline.update(ab_failed={3})
    xml, ttl = search()
    assert "<error " in xml
    assert ttl is None


def test_mixed_releases_keep_order(ab_enabled, pipeline):
    pipeline.update(entries=[entry(
        rec("Nyaa", 1, group="A"),
        rec("AB", 2, group="B"),
        rec("Nyaa", 3, group="C"), rec("AB", 4, group="C"),
    )], ab_found={2})
    assert links(search()[0]) == ["1.torrent", "2", "3.torrent"]
    assert pipeline["nyaa_calls"] == [["1", "3"]]


def test_no_ab_records_skips_ab(monkeypatch, ab_enabled, pipeline):
    pipeline.update(entries=[entry(rec("Nyaa", 1), rec("Nyaa", 2, best=False))])
    xml_on, ttl_on = search()
    assert pipeline["ab_calls"] == []
    assert titles(xml_on) and all(t.endswith(" [Nyaa]") for t in titles(xml_on))
    monkeypatch.setattr(settings, "ab_passkey", "")
    assert search() == (xml_on.replace(" [Nyaa]", ""), ttl_on)


def test_ab_disabled_never_calls_ab(pipeline):
    pipeline.update(entries=[entry(rec("Nyaa", 1), rec("AB", 2))], ab_found={2})
    xml, ttl = search()
    assert pipeline["ab_calls"] == []
    assert links(xml) == ["1.torrent"]


def test_everything_failed_is_error(ab_enabled, pipeline):
    pipeline.update(entries=[entry(rec("Nyaa", 1), rec("AB", 2))], ab_failed={2}, nyaa_failed=1)
    xml, ttl = search()
    assert "<error " in xml
    assert ttl is None


def test_logs_name_the_source(ab_enabled, pipeline, caplog):
    caplog.set_level(logging.INFO)
    pipeline.update(entries=[entry(rec("Nyaa", 1, group="A"), rec("AB", 2, group="B"))], ab_found={2})
    search()
    summary = [r.getMessage() for r in caplog.records if r.name == "app.main"][-1]
    assert "1 from AB" in summary and "1 from Nyaa" in summary


def test_summary_has_found_and_used_lines(ab_enabled, pipeline, caplog):
    caplog.set_level(logging.INFO, logger="app.main")
    pipeline.update(entries=[entry(rec("Nyaa", 1, group="A"), rec("Nyaa", 3, group="B"), rec("AB", 2, group="B"),
                                   rec("Nyaa", 5, group="C"), rec("AB", 4, group="C"))],
                    ab_found={2}, ab_failed={4})
    search()
    lines = [r.getMessage() for r in caplog.records if r.name == "app.main"]
    assert "[sonarr] anilist=[154587] - SeaDex lists 3 releases: 2 AB torrents (1 found on AB, 1 failed), 3 Nyaa torrents" in lines
    used = lines[-1]
    assert used.startswith("[sonarr] anilist=[154587] - using 3 results: 1 from AB, 2 from Nyaa "
                           "(2 of 3 releases on Nyaa fallback, 0 Nyaa fetches failed) in ")


def test_summary_when_nothing_served(ab_enabled, pipeline, caplog):
    caplog.set_level(logging.INFO, logger="app.main")
    pipeline.update(entries=[entry(rec("AB", 2), rec("AB", 3))], ab_found={2})
    search()
    lines = [r.getMessage() for r in caplog.records if r.name == "app.main"]
    assert "[sonarr] anilist=[154587] - SeaDex lists 1 releases: 2 AB torrents (1 found on AB, 0 failed), 0 Nyaa torrents" in lines
    assert lines[-1].startswith("[sonarr] anilist=[154587] - nothing served: 0 from AB, 0 from Nyaa (1 of 1 releases on Nyaa fallback")


@pytest.mark.parametrize("mode", ["sonarr", "radarr"])
def test_ab_routes_removed(mode):
    assert client.get(f"/{mode}/ab/api", params={"t": "caps"}).status_code == 404


def test_info_logs_each_release_source(ab_enabled, pipeline, caplog):
    caplog.set_level(logging.INFO, logger="app.main")
    pipeline.update(entries=[entry(rec("Nyaa", 1, group="A"), rec("Nyaa", 3, group="B"), rec("AB", 2, group="B"),
                                   rec("Nyaa", 5, group="C"), rec("AB", 4, group="C"))],
                    ab_found={2}, ab_failed={4})
    search()
    lines = [r.getMessage() for r in caplog.records if r.name == "app.main"]
    assert any(l.startswith("[AB] release B") for l in lines)
    assert any(l.startswith("[Nyaa] release A") and "no AB copy" in l for l in lines)
    assert any(l.startswith("[AB->Nyaa] release C") and "AB lookup failed" in l for l in lines)


def test_release_listed_in_two_entries_is_served_once(ab_enabled, pipeline):
    # One SeaDex release listed under two AniList entries (e.g. a show split into two cours)
    shared = [rec("Nyaa", 1), rec("AB", 2)]
    pipeline.update(entries=[
        {"alID": 20474, "expand": {"trs": list(shared)}},
        {"alID": 20799, "expand": {"trs": list(shared)}},
    ], ab_found={2})
    xml, ttl = search()
    assert links(xml) == ["2"]
    assert pipeline["ab_calls"] == [[2]]


def test_ab_off_release_listed_in_two_entries_is_served_once(pipeline):
    shared = [rec("Nyaa", 1)]
    pipeline.update(entries=[
        {"alID": 20474, "expand": {"trs": list(shared)}},
        {"alID": 20799, "expand": {"trs": list(shared)}},
    ])
    xml, ttl = search()
    assert links(xml) == ["1.torrent"]
    assert pipeline["nyaa_calls"] == [["1"]]


def test_ab_off_dedupe_keeps_first_order(pipeline):
    pipeline.update(entries=[
        {"alID": 1, "expand": {"trs": [rec("Nyaa", 1), rec("Nyaa", 2, group="B")]}},
        {"alID": 2, "expand": {"trs": [rec("Nyaa", 1, best=False)]}},
    ])
    assert pipeline and links(search()[0]) == ["1.torrent", "2.torrent"]
    assert pipeline["nyaa_calls"] == [["1", "2"]]



def titles(xml):
    return re.findall(r"<title><!\[CDATA\[(.*?)\]\]></title>", xml)


def test_ab_first_results_name_their_source(ab_enabled, pipeline):
    pipeline.update(entries=[entry(rec("Nyaa", 1, group="A"), rec("AB", 2, group="B"))], ab_found={2})
    assert [t.rsplit(" ", 1)[-1] for t in titles(search()[0])] == ["[Nyaa]", "[AB]"]


def test_ab_off_titles_have_no_source_tag(pipeline):
    pipeline.update(entries=[entry(rec("Nyaa", 1))])
    [title] = titles(search()[0])
    assert title.endswith("[SeaDexBest]")


# ── Optional API key ──────────────────────────────────────────────────────────

KEY = "s3cret-key"
FEED_REQUESTS = [
    ("/sonarr/api", {"t": "caps"}),
    ("/sonarr/api", {"t": "search", "q": ""}),
    ("/sonarr/api", {"t": "tvsearch", "tvdbid": "424536", "season": "1"}),
    ("/radarr/api", {"t": "caps"}),
    ("/radarr/api", {"t": "search", "q": ""}),
    ("/radarr/api", {"t": "movie", "tmdbid": "283984"}),
]


@pytest.mark.parametrize("path, params", FEED_REQUESTS[::3])
@pytest.mark.parametrize("apikey", [None, "anything"])
def test_api_key_unset_allows_any(path, params, apikey):
    sent = {**params, **({"apikey": apikey} if apikey else {})}
    assert "<caps>" in client.get(path, params=sent).text


@pytest.mark.parametrize("path, params", FEED_REQUESTS)
@pytest.mark.parametrize("apikey", [None, "", "wrong"])
def test_api_key_rejects_wrong_or_missing(monkeypatch, path, params, apikey):
    monkeypatch.setattr(settings, "api_key", KEY)
    sent = {**params, **({"apikey": apikey} if apikey is not None else {})}
    resp = client.get(path, params=sent)
    assert resp.status_code == 200
    assert '<error code="100" description="Incorrect user credentials"/>' in resp.text
    assert KEY not in resp.text


@pytest.mark.parametrize("path", ["/sonarr/api", "/radarr/api"])
def test_api_key_correct_allows(monkeypatch, path):
    monkeypatch.setattr(settings, "api_key", KEY)
    assert "<caps>" in client.get(path, params={"t": "caps", "apikey": KEY}).text
    ping = client.get(path, params={"t": "search", "q": "", "apikey": KEY}).text
    assert "<item>" in ping and "<error" not in ping


def test_api_key_checked_before_cache(monkeypatch):
    monkeypatch.setattr(settings, "api_key", KEY)
    monkeypatch.setattr(mapping, "lookup_tvdb", lambda tvdbid, season: [154587])
    cache.cache_set("seadex:result:sonarr:al:154587:s1:tvdb424536", "<rss>cached</rss>", 600)
    params = {"t": "tvsearch", "tvdbid": "424536", "season": "1"}
    assert "cached" not in client.get("/sonarr/api", params={**params, "apikey": "wrong"}).text
    assert "cached" in client.get("/sonarr/api", params={**params, "apikey": KEY}).text


def test_cache_clear_needs_key(monkeypatch):
    monkeypatch.setattr(settings, "api_key", KEY)
    cache.cache_set("k", "v", 600)
    assert client.post("/cache/clear").status_code == 401
    assert client.post("/cache/clear", params={"apikey": "wrong"}).status_code == 401
    assert cache.cache_get("k") == "v"
    resp = client.post("/cache/clear", params={"apikey": KEY})
    assert resp.status_code == 200 and resp.json() == {"cleared": 1}


def test_cache_clear_open_without_key():
    assert client.post("/cache/clear").status_code == 200


def test_health_and_debug_open_with_key(monkeypatch):
    monkeypatch.setattr(settings, "api_key", KEY)
    assert client.get("/health").status_code != 401
    assert client.get("/debug").status_code == 200


def test_access_log_masks_apikey():
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 0, '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:5000", "GET", "/sonarr/api?t=caps&apikey=s3cret-key&cat=5070", "1.1", 200), None,
    )
    assert main._ApiKeyFilter().filter(record)
    assert "s3cret-key" not in record.getMessage()
    assert "apikey=***&cat=5070" in record.getMessage()
