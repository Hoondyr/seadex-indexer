import asyncio

import httpx

from app import anilist
from app.config import USER_AGENT


def year_response(year):
    return httpx.Response(200, json={"data": {"Media": {"startDate": {"year": year}}}})


def test_year_fetched_then_cached(mock_http):
    calls = []

    def handler(request):
        calls.append(request.headers["user-agent"])
        return year_response(1997)

    mock_http(handler)
    assert asyncio.run(anilist.fetch_year(164)) == (1997, True)
    assert asyncio.run(anilist.fetch_year(164)) == (1997, True)
    assert calls == [USER_AGENT]  # second call served from cache


def test_missing_year_is_not_a_failure(mock_http):
    mock_http(lambda request: year_response(None))
    assert asyncio.run(anilist.fetch_year(1)) == (None, True)


def test_unknown_id_is_not_a_failure(mock_http):
    mock_http(lambda request: httpx.Response(
        404, json={"errors": [{"message": "Not Found.", "status": 404}], "data": {"Media": None}},
    ))
    assert asyncio.run(anilist.fetch_year(999999999)) == (None, True)


def test_rate_limited_is_a_failure(mock_http):
    mock_http(lambda request: httpx.Response(429, json={"errors": [{"message": "Too Many Requests."}]}))
    assert asyncio.run(anilist.fetch_year(164)) == (None, False)


def test_network_error_is_a_failure(mock_http):
    def handler(request):
        raise httpx.ConnectTimeout("timed out")

    mock_http(handler)
    assert asyncio.run(anilist.fetch_year(164)) == (None, False)
