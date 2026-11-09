import asyncio
import time

import httpx
import pytest

from app import nyaa
from app.config import USER_AGENT, settings

# Trimmed copy of the structure of a real nyaa.si/view/<id> page - only the
# parts the scraper reads, plus the later panel-title / data-timestamp
# elements it must not pick up instead.
PAGE = """
<div class="panel panel-success">
	<div class="panel-heading">
		<h3 class="panel-title">
			[PMR] Frieren Beyond Journey&#39;s End &#34;Remux&#34; &amp; Extras (BD 1080p) [Dual Audio]
		</h3>
	</div>
	<div class="panel-body">
		<div class="row">
			<div class="col-md-1">Date:</div>
			<div class="col-md-5" data-timestamp="1745072899">2025-04-19 14:28 UTC</div>
		</div>
		<div class="row">
			<div class="col-md-1">Seeders:</div>
			<div class="col-md-5"><span style="color: green;">105</span></div>
		</div>
		<div class="row">
			<div class="col-md-1">Leechers:</div>
			<div class="col-md-5"><span style="color: red;">14</span></div>
		</div>
		<div class="row">
			<div class="col-md-1">File size:</div>
			<div class="col-md-5">187.8 GiB</div>
		</div>
		<div class="row">
			<div class="col-md-offset-6 col-md-1">Info hash:</div>
			<div class="col-md-5"><kbd>143ED15E5E3DF072AE91ADAEB149973A887590DD</kbd></div>
		</div>
	</div>
</div>
<div class="panel panel-default">
	<div class="panel-heading">
		<h3 class="panel-title">File list</h3>
	</div>
</div>
<div class="panel panel-default">
	<h3 class="panel-title">
		Comments - 1
	</h3>
	<small data-timestamp-swap data-timestamp="1749354734">2025-06-08 03:52 UTC</small>
</div>
"""


def meta(nyaa_id, **overrides):
    m = {
        "nyaaId": nyaa_id,
        "viewUrl": f"https://nyaa.si/view/{nyaa_id}",
        "best": True,
        "tags": ["Dual Audio"],
        "releaseGroup": "PMR",
        "features": 12,
    }
    m.update(overrides)
    return m


def status_handler(codes_by_id):
    """
    Handler answering each Nyaa ID with the given status codes in order (the
    last one repeats). Returns (handler, calls) where calls counts requests per ID.
    """
    calls: dict[str, int] = {}

    def handler(request):
        nyaa_id = request.url.path.rsplit("/", 1)[-1]
        calls[nyaa_id] = calls.get(nyaa_id, 0) + 1
        codes = codes_by_id[nyaa_id]
        code = codes[min(calls[nyaa_id], len(codes)) - 1]
        return httpx.Response(code, text=PAGE if code == 200 else "error")

    return handler, calls


# ── Parsing ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text, expected", [
    ("187.8 GiB", 201648714547),
    ("1.2 TiB", 1319413953331),
    ("700.5 MiB", 734527488),
    ("12 KiB", 12288),
    ("1.5 TB", 1500000000000),
    ("2 GB", 2000000000),
    ("512 Bytes", 512),
    ("1 Byte", 1),
    ("unknown", 0),
])
def test_parse_size(text, expected):
    assert nyaa._parse_size(text) == expected


def test_scrape_view_page():
    t = nyaa._scrape_html(PAGE, "1961373", meta("1961373"))
    assert t == {
        "title": "[PMR] Frieren Beyond Journey's End \"Remux\" & Extras (BD 1080p) [Dual Audio]",
        "nyaaId": "1961373",
        "viewUrl": "https://nyaa.si/view/1961373",
        "link": "https://nyaa.si/download/1961373.torrent",
        "size": "201648714547",
        "seeders": "105",
        "peers": "119",
        "pubDate": "Sat, 19 Apr 2025 14:28:19 GMT",
        "hash": "143ed15e5e3df072ae91adaeb149973a887590dd",
        "best": True,
        "tags": ["Dual Audio"],
        "releaseGroup": "PMR",
        "features": 12,
    }


def test_scrape_decodes_entities_once():
    html = '<h3 class="panel-title">Show &amp;lt;3 &amp;amp; Friends</h3>'
    assert nyaa._scrape_html(html, "1", meta("1"))["title"] == "Show &lt;3 &amp; Friends"


def test_scrape_page_without_title():
    assert nyaa._scrape_html("<html><body>Not a torrent</body></html>", "1", meta("1")) is None


# ── Fetching, retries and 404s ─────────────────────────────────────────────────

def test_all_pages_fetched(mock_http):
    handler, calls = status_handler({"1": [200], "2": [200]})
    mock_http(handler)
    torrents, failed = asyncio.run(nyaa.fetch_all_torrents([meta("1"), meta("2")]))
    assert sorted(t["nyaaId"] for t in torrents) == ["1", "2"]
    assert failed == 0
    assert calls == {"1": 1, "2": 1}


def test_deleted_torrent_skipped_without_retry(mock_http):
    handler, calls = status_handler({"1": [200], "2": [404]})
    mock_http(handler)
    torrents, failed = asyncio.run(nyaa.fetch_all_torrents([meta("1"), meta("2")]))
    assert [t["nyaaId"] for t in torrents] == ["1"]
    assert failed == 0
    assert calls == {"1": 1, "2": 1}


def test_server_error_retried_once_then_counted(mock_http):
    handler, calls = status_handler({"1": [200], "2": [500]})
    mock_http(handler)
    torrents, failed = asyncio.run(nyaa.fetch_all_torrents([meta("1"), meta("2")]))
    assert [t["nyaaId"] for t in torrents] == ["1"]
    assert failed == 1
    assert calls == {"1": 1, "2": 2}


def test_transient_error_recovers_on_retry(mock_http):
    handler, calls = status_handler({"1": [503, 200]})
    mock_http(handler)
    torrents, failed = asyncio.run(nyaa.fetch_all_torrents([meta("1")]))
    assert len(torrents) == 1 and failed == 0
    assert calls == {"1": 2}


def test_deleted_on_retry_is_not_a_failure(mock_http):
    handler, calls = status_handler({"1": [503, 404]})
    mock_http(handler)
    torrents, failed = asyncio.run(nyaa.fetch_all_torrents([meta("1")]))
    assert torrents == [] and failed == 0


def test_network_error_counts_as_failure(mock_http):
    def handler(request):
        raise httpx.ConnectError("connection refused")

    mock_http(handler)
    torrents, failed = asyncio.run(nyaa.fetch_all_torrents([meta("1")]))
    assert torrents == [] and failed == 1


def test_unparseable_page_counts_as_failure(mock_http):
    mock_http(lambda request: httpx.Response(200, text="<html>maintenance</html>"))
    torrents, failed = asyncio.run(nyaa.fetch_all_torrents([meta("1")]))
    assert torrents == [] and failed == 1


def test_user_agent_sent(mock_http):
    seen = []

    def handler(request):
        seen.append(request.headers["user-agent"])
        return httpx.Response(200, text=PAGE)

    mock_http(handler)
    asyncio.run(nyaa.fetch_all_torrents([meta("1")]))
    assert seen == [USER_AGENT]


# ── Rate limiting across concurrent searches ───────────────────────────────────

def _two_concurrent_searches():
    async def run():
        await asyncio.gather(
            nyaa.fetch_all_torrents([meta(str(i)) for i in range(3)]),
            nyaa.fetch_all_torrents([meta(str(i)) for i in range(3, 6)]),
        )

    asyncio.run(run())


def test_request_gap_shared_across_searches(mock_http, monkeypatch):
    interval = 0.2
    monkeypatch.setattr(settings, "nyaa_batch_interval", interval)
    starts: list[float] = []

    def handler(request):
        starts.append(time.monotonic())
        return httpx.Response(200, text=PAGE)

    mock_http(handler)
    _two_concurrent_searches()

    starts.sort()
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    assert len(starts) == 6
    # Slack for coarse timers (Windows) - a per-search pacer would give ~0 gaps
    assert min(gaps) >= interval * 0.8, gaps


def test_concurrency_cap_shared_across_searches(mock_http):
    state = {"in_flight": 0, "peak": 0}

    async def handler(request):
        state["in_flight"] += 1
        state["peak"] = max(state["peak"], state["in_flight"])
        await asyncio.sleep(0.05)
        state["in_flight"] -= 1
        return httpx.Response(200, text=PAGE)

    mock_http(handler)
    _two_concurrent_searches()
    assert state["peak"] == settings.nyaa_concurrency
