import asyncio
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


# ── AB endpoints ───────────────────────────────────────────────────────────────

ENTRY_AB = {
    "alID": 154587,
    "expand": {"trs": [
        {"tracker": "AB", "url": "/torrents.php?id=10&torrentid=1", "isBest": True},
        {"tracker": "AB", "url": "/torrents.php?id=10&torrentid=2", "isBest": False},
    ]},
}
ENTRY_NYAA_ONLY = {
    "alID": 154587,
    "expand": {"trs": [{"tracker": "Nyaa", "url": "https://nyaa.si/view/1", "isBest": True}]},
}


@pytest.fixture
def ab_enabled(monkeypatch):
    monkeypatch.setattr(settings, "ab_username", "someone")
    monkeypatch.setattr(settings, "ab_passkey", "k" * 32)


@pytest.fixture
def fake_ab_search(monkeypatch):
    """Like fake_search, but records the source too."""
    calls = []

    async def fake(anilist_ids, mode, season=None, year=None, id_attrs=None, source="nyaa"):
        calls.append({"anilist_ids": anilist_ids, "mode": mode, "source": source})
        return "<rss><channel><item/></channel></rss>", 7200

    monkeypatch.setattr(main, "_search_and_build", fake)
    return calls


@pytest.mark.parametrize("entries, ab_ok, ab_failed, expected_ttl, kind", [
    (None, 0, 0, None, "error"),                     # SeaDex request failed
    ([], 0, 0, "negative", "empty"),                 # no SeaDex entry
    ([ENTRY_NYAA_ONLY], 0, 0, "negative", "empty"),  # entry has no AB torrents
    ([ENTRY_AB], 0, 2, None, "error"),               # every AB lookup failed
    ([ENTRY_AB], 0, 0, "negative", "empty"),         # none found on AB
    ([ENTRY_AB], 1, 1, "partial", "items"),          # some AB lookups failed
    ([ENTRY_AB], 2, 0, "result", "items"),           # full result
])
def test_ab_search_outcomes(monkeypatch, make_torrent, entries, ab_ok, ab_failed, expected_ttl, kind):
    async def fake_query(ids):
        return entries

    async def fake_fetch(metas):
        return [make_torrent(nyaaId=str(i), minimumRatio="1") for i in range(ab_ok)], ab_failed

    async def nyaa_must_not_run(metas):
        raise AssertionError("Nyaa fetched for an AB search")

    monkeypatch.setattr(seadex, "query_seadex", fake_query)
    monkeypatch.setattr(ab, "fetch_all_torrents", fake_fetch)
    monkeypatch.setattr(nyaa, "fetch_all_torrents", nyaa_must_not_run)

    xml, ttl = asyncio.run(main._search_and_build([154587], "sonarr", 1, id_attrs={"tvdbid": "424536"}, source="ab"))

    assert ttl == {
        None: None,
        "negative": settings.negative_cache_ttl,
        "partial": main.PARTIAL_CACHE_TTL,
        "result": settings.result_cache_ttl,
    }[expected_ttl]
    if kind == "error":
        assert "<error " in xml
    elif kind == "empty":
        assert xml == torznab.empty_xml("sonarr")
    else:
        assert xml.count("<item>") == ab_ok
        assert 'name="minimumratio"' in xml


@pytest.mark.parametrize("mode", ["sonarr", "radarr"])
def test_ab_unconfigured_errors(mode, fake_ab_search):
    caps = client.get(f"/{mode}/ab/api", params={"t": "caps"})
    assert f"SeaDex AB {mode.capitalize()}" in caps.text
    for params in ({"t": "search", "q": ""}, {"t": "tvsearch", "tvdbid": 424536, "season": 1, "tmdbid": 128}):
        resp = client.get(f"/{mode}/ab/api", params=params)
        assert "<error " in resp.text
        assert "AB credentials not configured" in resp.text
    assert fake_ab_search == []


@pytest.mark.parametrize("mode", ["sonarr", "radarr"])
def test_ab_ping(mode, ab_enabled, fake_ab_search):
    resp = client.get(f"/{mode}/ab/api", params={"t": "search", "q": ""})
    assert resp.text.count("<item>") == 1
    assert "https://seadex.moe/ab/1" in resp.text
    assert fake_ab_search == []


def test_ab_sonarr_cache_key_separate(monkeypatch, ab_enabled, fake_ab_search):
    monkeypatch.setattr(mapping, "lookup_tvdb", lambda tvdb, season: [154587])
    params = {"t": "tvsearch", "tvdbid": 424536, "season": 1}
    client.get("/sonarr/api", params=params)
    client.get("/sonarr/ab/api", params=params)
    client.get("/sonarr/ab/api", params=params)  # cache hit
    assert [c["source"] for c in fake_ab_search] == ["nyaa", "ab"]
    assert "seadex:result:sonarr:al:154587:s1:tvdb424536" in cache._cache
    assert "seadex:result:sonarr-ab:al:154587:s1:tvdb424536" in cache._cache


def test_ab_radarr_cache_key_separate(monkeypatch, ab_enabled, fake_ab_search):
    monkeypatch.setattr(mapping, "lookup_tmdb_movie", lambda tmdb: [164])

    async def fake_year(anilist_id):
        return 1997, True

    monkeypatch.setattr(anilist, "fetch_year", fake_year)
    client.get("/radarr/ab/api", params={"t": "movie", "tmdbid": 128})
    assert [c["source"] for c in fake_ab_search] == ["ab"]
    assert "seadex:result:radarr-ab:al:164:tmdb128:imdb" in cache._cache
