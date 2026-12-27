"""Exercise the real HTTP clients against a synthetic, streaming transport."""
from datetime import date
import gzip
from pathlib import Path
import sys

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services' / 'api'))
from app import fx
from app.market_data import gateway
from app.outbound_http import OutboundHttpError

URL = 'https://api.frankfurter.dev/v1/latest?from=USD'


class Chunks(httpx.SyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks
        self.closed = False

    def __iter__(self):
        yield from self.chunks

    def close(self):
        self.closed = True


@pytest.fixture
def transport(monkeypatch):
    requests = []
    responses = []

    def handle(self, request):
        requests.append(request)
        if not responses:
            pytest.fail(f'Unexpected request to {request.url.host}')
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', handle)
    return requests, responses


def test_fx_provider_routes_and_client_isolation(transport):
    requests, responses = transport
    for _ in range(2):
        responses.append(httpx.Response(200, stream=Chunks(b'{"date":"2025-12-15","rates":{"CNY":7.1}}')))
    for _ in range(2):
        responses.append(httpx.Response(200, stream=Chunks(b'{"data":[]}')))
    assert fx._fetch_fiat_from_frankfurter()[0]['CNY'] == '7.1'
    assert fx.fetch_historical_fx_day(date(2025, 12, 15))['rates']['CNY'] == '7.1'
    assert [r.url.path for r in requests[:2]] == ['/v1/latest', '/v1/2025-12-15']
    assert all(r.url.host == 'api.frankfurter.dev' for r in requests[:2])
    assert all('authorization' not in r.headers and 'cookie' not in r.headers for r in requests)
    client = fx._get_fx_http_client()
    assert client is not gateway.get_http_client()
    assert not client.trust_env and not client.follow_redirects


@pytest.mark.parametrize('url', [
    'https://example.org/latest', 'http://api.frankfurter.dev/v1/latest',
    'https://user:pass@api.frankfurter.dev/v1/latest',
    'https://api.frankfurter.dev:8443/v1/latest', 'https://query1.finance.yahoo.com/v8/finance/chart/A',
])
def test_rejected_before_transport(transport, url):
    requests, _ = transport
    with pytest.raises(ValueError):
        fx._http_get_json(url)
    assert requests == []


@pytest.mark.parametrize('encoding', ['identity', 'gzip'])
def test_size_limit_without_content_length(transport, encoding):
    _, responses = transport
    data = b'{"rates":"' + b'x' * (2 * 1024 * 1024 + 1) + b'"}'
    stream = Chunks(gzip.compress(data) if encoding == 'gzip' else data)
    responses.append(httpx.Response(200, headers={'Content-Encoding': encoding}, stream=stream))
    with pytest.raises(ValueError):
        fx._http_get_json(URL)
    assert stream.closed


def test_limit_aborts_stream_before_reading_tail(transport):
    class Oversized(Chunks):
        def __iter__(self):
            for _ in range(34):
                yield b'x' * 65536
            pytest.fail('Continued reading after the FX response exceeded 2 MiB')

    stream = Oversized()
    transport[1].append(httpx.Response(200, stream=stream))
    with pytest.raises(ValueError):
        fx._http_get_json(URL)
    assert stream.closed


def test_disconnected_stream_is_closed_and_next_request_recovers(transport):
    class Interrupted(Chunks):
        def __iter__(self):
            yield b'{"data":'
            raise httpx.ReadError('private-marker')

    stream = Interrupted()
    transport[1].extend([httpx.Response(200, stream=stream), httpx.Response(200, stream=Chunks(b'{"ok":true}'))])
    with pytest.raises(OutboundHttpError) as failure:
        fx._http_get_json(URL, max_retries=0)
    assert stream.closed and 'private-marker' not in str(failure.value)
    assert fx._http_get_json(URL) == {'ok': True}


def test_redirect_is_never_followed_and_errors_are_redacted(transport):
    requests, responses = transport
    responses.append(httpx.Response(302, headers={'Location': 'https://example.org/private-marker'},
                                    stream=Chunks(b'private-marker')))
    with pytest.raises(OutboundHttpError) as failure:
        fx._http_get_json(URL)
    assert 'private-marker' not in str(failure.value)
    assert len(requests) == 1


def test_rate_limit_carries_retry_delay(transport):
    _, responses = transport
    responses.append(httpx.Response(429, headers={'Retry-After': '47'}, stream=Chunks(b'private-marker')))
    with pytest.raises(OutboundHttpError) as failure:
        fx._http_get_json(URL)
    assert 'private-marker' not in str(failure.value)
    assert failure.value.retry_after_sec == 47


def test_invalid_json_is_not_a_success_cache_entry(transport):
    requests, responses = transport
    url = 'https://www.okx.com/api/v5/market/ticker?instId=H5-USD'
    responses.extend([httpx.Response(200, stream=Chunks(b'<html>invalid</html>')),
                      httpx.Response(200, stream=Chunks(b'{"ok":true}'))])
    gateway.reset_gateway_state()
    try:
        with pytest.raises(ValueError):
            gateway.fetch_json(url, cache_ttl=60)
        assert gateway.fetch_json(url, cache_ttl=60) == {'ok': True}
        assert gateway.fetch_json(url, cache_ttl=60) == {'ok': True}
        assert len(requests) == 2
    finally:
        gateway.reset_gateway_state()


def test_retryable_status_closes_stream_before_retry_and_recovers(transport):
    requests, responses = transport
    first_stream = Chunks(b'service unavailable')
    responses.extend([
        httpx.Response(503, stream=first_stream),
        httpx.Response(200, stream=Chunks(b'{"ok":true}')),
    ])
    assert fx._http_get_json(URL, max_retries=1) == {'ok': True}
    assert first_stream.closed
    assert len(requests) == 2


def test_market_and_fx_domains_enforce_strict_host_separation(transport):
    requests, _ = transport
    with pytest.raises(ValueError):
        gateway.fetch_json('https://open.er-api.com/v6/latest/USD', cache_ttl=0)
    with pytest.raises(ValueError):
        gateway.fetch_json('https://api.frankfurter.dev/v1/latest?from=USD', cache_ttl=0)
    with pytest.raises(ValueError):
        fx._http_get_json('https://www.okx.com/api/v5/market/ticker?instId=BTC-USD')
    assert requests == []


def test_stateless_domain_clients_ignore_set_cookie(transport):
    requests, responses = transport
    responses.extend([
        httpx.Response(
            200,
            headers={'Set-Cookie': 'sid=leaked; Path=/; HttpOnly'},
            stream=Chunks(b'{"ok":true}'),
        ),
        httpx.Response(200, stream=Chunks(b'{"ok":true}')),
    ])
    assert fx._http_get_json(URL) == {'ok': True}
    assert fx._http_get_json(URL) == {'ok': True}
    assert len(requests) == 2
    assert all('cookie' not in r.headers for r in requests)
    assert len(fx._get_fx_http_client().cookies) == 0

