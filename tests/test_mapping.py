import asyncio

import httpx
import pytest

from app import mapping

# Same shape as the AniBridge mappings.min.json (schema 3): source descriptor
# -> {target descriptor: {episode range: episode range}}
DATA = {
    "$meta": {"schema_version": "3.0.3", "generated_on": "2026-11-09T09:02:47Z"},
    # AniList as the source key
    "anilist:154587": {
        "mal:52991": {"1-28": "1-28"},
        "tvdb_show:424536:s1": {"1-28": "1-28"},
    },
    "anilist:164": {
        "imdb_movie:tt0119698": {"1": "1"},
        "tmdb_movie:128": {"1": "1"},
    },
    # TVDB / TMDB / IMDB as the source key
    "tvdb_show:72025:s1": {"anilist:290": {"1-13": "1-13"}},
    "tvdb_show:70973:s2": {"anilist:1225": {"1-3": "1-3"}, "anilist:1226": {"4-6": "1-3"}},
    "tmdb_movie:4935": {"anilist:431": {"1": "1"}},
    "imdb_movie:tt0347149": {"anilist:431": {"1": "1"}},
    # No AniList target - not indexed
    "tvdb_show:99999:s1": {"mal:1": {"1": "1"}},
}


@pytest.fixture
def isolated_indexes(monkeypatch):
    """Restore the live indexes after the test, whatever load_mappings swapped in."""
    for name in ("_tvdb_index", "_tmdb_movie_index", "_imdb_movie_index", "_last_refresh"):
        monkeypatch.setattr(mapping, name, getattr(mapping, name))


def serve_json(mock_http, payload, status=200):
    mock_http(lambda request: httpx.Response(status, json=payload))


def test_build_indexes_both_directions():
    tvdb, tmdb, imdb = mapping._build_indexes(DATA)
    assert tvdb == {
        ("424536", 1): {154587},
        ("72025", 1): {290},
        ("70973", 2): {1225, 1226},  # two AniList entries in one TVDB season
    }
    assert tmdb == {"128": {164}, "4935": {431}}
    assert imdb == {"tt0119698": {164}, "tt0347149": {431}}


def test_load_and_lookup(mock_http, isolated_indexes):
    serve_json(mock_http, DATA)
    asyncio.run(mapping.load_mappings())

    assert mapping.is_loaded()
    assert mapping.lookup_tvdb(424536, 1) == [154587]
    assert mapping.lookup_tvdb(70973, 2) == [1225, 1226]
    assert mapping.lookup_tvdb(424536, 2) == []
    assert mapping.lookup_tmdb_movie(128) == [164]
    assert mapping.lookup_imdb_movie("tt0347149") == [431]
    assert mapping.lookup_imdb_movie("0347149") == [431]  # without the tt prefix
    assert mapping.stats()["last_refresh"] is not None


@pytest.mark.parametrize("broken", [
    {"$meta": {"schema_version": "4.0.0"}},  # parses, but nothing to index
    {k: v for k, v in DATA.items() if not k.startswith(("tmdb", "imdb", "anilist:164"))},  # movies gone
])
def test_refresh_keeps_old_indexes_when_new_file_builds_empty(mock_http, isolated_indexes, broken):
    serve_json(mock_http, DATA)
    asyncio.run(mapping.load_mappings())

    serve_json(mock_http, broken)
    with pytest.raises(ValueError, match="empty index"):
        asyncio.run(mapping.load_mappings())

    assert mapping.lookup_tvdb(424536, 1) == [154587]
    assert mapping.lookup_tmdb_movie(128) == [164]


def test_refresh_keeps_old_indexes_on_http_error(mock_http, isolated_indexes):
    serve_json(mock_http, DATA)
    asyncio.run(mapping.load_mappings())

    serve_json(mock_http, {}, status=503)
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(mapping.load_mappings())

    assert mapping.lookup_tvdb(424536, 1) == [154587]
