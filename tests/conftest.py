import asyncio

import httpx
import pytest

from app import ab, cache, nyaa
from app.config import settings


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch):
    """
    Empty cache and a fresh Nyaa pacer for every test. The module-level asyncio
    primitives bind to the first event loop that waits on them, and each test
    runs its own loop via asyncio.run. No pacing delay unless a test sets one.
    """
    cache.cache_clear()
    monkeypatch.setattr(nyaa, "_sem", asyncio.Semaphore(settings.nyaa_concurrency))
    monkeypatch.setattr(nyaa, "_pacer_lock", asyncio.Lock())
    monkeypatch.setattr(nyaa, "_last_start", 0.0)
    monkeypatch.setattr(settings, "nyaa_batch_interval", 0.0)
    monkeypatch.setattr(ab, "_pacer_lock", asyncio.Lock())
    monkeypatch.setattr(ab, "_last_start", 0.0)
    monkeypatch.setattr(ab, "AB_REQUEST_INTERVAL", 0.0)
    yield
    cache.cache_clear()


@pytest.fixture
def mock_http(monkeypatch):
    """
    Route every httpx.AsyncClient the app creates through MockTransport.
    Call it with a handler: request -> httpx.Response (sync or async).
    """
    real_client = httpx.AsyncClient

    def install(handler):
        def client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_client(*args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", client)

    return install


@pytest.fixture
def make_torrent():
    """Factory for scraped-torrent dicts as nyaa.fetch_all_torrents returns them."""

    def make(**overrides):
        nyaa_id = overrides.pop("nyaaId", "1961373")
        torrent = {
            "title": "[PMR] Frieren Beyond Journey's End (BD Remux 1080p AVC FLAC AAC) [Dual Audio]",
            "nyaaId": nyaa_id,
            "viewUrl": f"https://nyaa.si/view/{nyaa_id}",
            "link": f"https://nyaa.si/download/{nyaa_id}.torrent",
            "size": "201648714547",
            "seeders": "105",
            "peers": "119",
            "pubDate": "Sat, 19 Apr 2025 14:28:19 GMT",
            "hash": "143ed15e5e3df072ae91adaeb149973a887590dd",
            "best": True,
            "tags": [],
            "releaseGroup": "PMR",
            "features": 1,
        }
        torrent.update(overrides)
        return torrent

    return make
