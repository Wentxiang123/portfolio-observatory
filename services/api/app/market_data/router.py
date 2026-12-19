"""FastAPI routes for in-app live market charts, snapshots, and real WebSocket-backed SSE streaming."""
from __future__ import annotations

import asyncio
from contextlib import aclosing
from datetime import datetime, timezone
from decimal import Decimal
import json
import random
from typing import AsyncIterator

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from ..db import Session, now
from ..news_desk import require_active_owner
from .providers import (
    _dec_str,
    _market_status_info,
    _to_decimal,
    get_chart_payload,
    get_snapshot_payload,
)
from .resolver import ResolvedMarketAsset, resolve_asset_for_chart, validate_range_interval

router = APIRouter()

INTERVAL_SECONDS = {'1m': 60, '5m': 300, '15m': 900, '1d': 86400}

OKX_WS_ENDPOINTS: tuple[tuple[str, str], ...] = (
    ('wss://ws.okx.com:443/ws/v5/public', '443'),
    ('wss://ws.okx.com:8443/ws/v5/public', '8443'),
)

# Observable counter for verifying zero leaked upstream WebSocket connections on disconnect
active_ws_connections = 0


def parse_okx_ticker_message(
    raw: str,
    expected_inst_id: str,
    last_ts_ms: int,
) -> dict | None:
    """Strictly validate an OKX spot ticker WS frame (explicit pair, same quote, valid monotonic ts)."""
    if not raw or raw == 'pong':
        return None
    try:
        msg = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(msg, dict):
        return None
    expected = expected_inst_id.strip().upper()
    arg = msg.get('arg')
    arg_inst = ''
    if isinstance(arg, dict):
        if arg.get('channel') and arg.get('channel') != 'tickers':
            return None
        arg_inst = str(arg.get('instId') or '').strip().upper()
        if arg_inst and arg_inst != expected:
            return None
    data_list = msg.get('data')
    if not isinstance(data_list, list) or not data_list:
        return None
    item = data_list[0]
    if not isinstance(item, dict):
        return None
    inst_type = str(item.get('instType') or '').strip().upper()
    if inst_type and inst_type != 'SPOT':
        return None
    item_inst = str(item.get('instId') or '').strip().upper()
    # Require explicit trading pair on item or arg; never accept missing pair
    effective_inst = item_inst or arg_inst
    if not effective_inst or effective_inst != expected:
        return None
    price = _to_decimal(item.get('last'))
    if price is None or price <= 0:
        return None
    prev_close = _to_decimal(item.get('open24h'))
    ts_raw = item.get('ts')
    if ts_raw is None or isinstance(ts_raw, bool):
        return None
    try:
        ts_ms = int(str(ts_raw).strip())
    except (ValueError, TypeError):
        return None
    # Require valid millisecond timestamp (2000..2100); never fabricate now() for missing/invalid ts
    if ts_ms < 946_684_800_000 or ts_ms > 4_102_444_800_000 or ts_ms < last_ts_ms:
        return None
    return {
        'price': price,
        'prev_close': prev_close,
        'ts_ms': ts_ms,
        'ts_sec': ts_ms // 1000,
    }


def _sse_event(event: str, data: dict) -> str:
    return f'event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n'


def should_emit_bar_from_snapshot(snap: dict) -> bool:
    """Only emit incremental bar updates for fresh open-market snapshots; never write closed/lunch/degraded prices into minute bars."""
    return (
        snap.get('market_state') == 'open'
        and not snap.get('degraded')
        and snap.get('price') is not None
    )


def _bucket_epoch(ts_sec: int, interval: str) -> int:
    step = INTERVAL_SECONDS.get(interval, 60)
    return (ts_sec // step) * step


def parse_epoch_seconds(ts_raw: object) -> int | None:
    """Parse int/float/numeric-string timestamps (seconds or milliseconds) safely."""
    if ts_raw is None or isinstance(ts_raw, bool):
        return None
    try:
        val = int(float(str(ts_raw).strip()))
    except (ValueError, TypeError):
        return None
    if val <= 0:
        return None
    if val >= 10_000_000_000:
        val //= 1000
    # Sanity bounds: year 2000 .. year 2100
    if val < 946_684_800 or val > 4_102_444_800:
        return None
    return val


def is_valid_yfinance_ws_message(msg: dict, expected_symbol: str, last_ts_sec: int) -> tuple[bool, int | None]:
    """Validate symbol, regular-market hours, and monotonic timestamp for yfinance PricingData."""
    if not isinstance(msg, dict):
        return False, None
    msg_id = str(msg.get('id') or '').strip().upper()
    if msg_id and msg_id != expected_symbol.strip().upper():
        return False, None
    mh = msg.get('market_hours')
    if mh is not None:
        mh_str = str(mh).strip().upper()
        if mh_str not in {'1', 'REGULAR_MARKET'}:
            return False, None
    ts_sec = parse_epoch_seconds(msg.get('time'))
    if ts_sec is None or ts_sec < last_ts_sec:
        return False, None
    return True, ts_sec


async def _stream_okx_ws_endpoint(
    request: Request,
    resolved: ResolvedMarketAsset,
    interval: str,
    ws_url: str,
    port_label: str,
    *,
    silence_ping_sec: float = 12.0,
    no_data_timeout_sec: float = 25.0,
) -> AsyncIterator[str]:
    """Stream OKX spot tickers from one WebSocket endpoint with keepalive, silence timeout & clean release."""
    global active_ws_connections
    import websockets

    sub_msg = json.dumps({
        'op': 'subscribe',
        'args': [{'channel': 'tickers', 'instId': resolved.provider_symbol}],
    })
    async with websockets.connect(
        ws_url,
        open_timeout=6,
        close_timeout=2,
        ping_interval=20,
        ping_timeout=10,
    ) as ws:
        active_ws_connections += 1
        try:
            await ws.send(sub_msg)
            yield _sse_event('status', {
                'connected': True,
                'mode': 'websocket',
                'endpoint': port_label,
                'asset_key': resolved.asset_key,
                'provider': 'okx',
                'source': f'OKX 公共 WebSocket ({port_label} · {resolved.provider_symbol})',
                'degraded': False,
                'received_at': now().isoformat(),
            })
            last_ts_ms = 0
            loop = asyncio.get_running_loop()
            last_data_mono = loop.time()

            while not await request.is_disconnected():
                remaining = no_data_timeout_sec - (loop.time() - last_data_mono)
                if remaining <= 0:
                    raise TimeoutError(f'OKX WebSocket ({port_label}) 超过 {int(no_data_timeout_sec)} 秒无有效行情，触发切换重连')
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=min(silence_ping_sec, remaining))
                except asyncio.TimeoutError:
                    if loop.time() - last_data_mono >= no_data_timeout_sec:
                        raise TimeoutError(f'OKX WebSocket ({port_label}) 超过 {int(no_data_timeout_sec)} 秒无有效行情，触发切换重连')
                    # Send OKX application-level ping keepalive
                    try:
                        await ws.send('ping')
                    except Exception as ping_exc:
                        raise ConnectionError(f'OKX WebSocket ({port_label}) 心跳失败：{ping_exc}') from ping_exc
                    yield _sse_event('heartbeat', {'ts': now().isoformat()})
                    continue

                if isinstance(raw, bytes):
                    raw = raw.decode('utf-8', errors='ignore')
                parsed = parse_okx_ticker_message(raw, resolved.provider_symbol, last_ts_ms)
                if parsed is None:
                    # Re-check absolute deadline even when receiving nonstop pong / invalid frames
                    if loop.time() - last_data_mono >= no_data_timeout_sec:
                        raise TimeoutError(f'OKX WebSocket ({port_label}) 超过 {int(no_data_timeout_sec)} 秒无有效行情，触发切换重连')
                    continue

                last_ts_ms = parsed['ts_ms']
                last_data_mono = loop.time()
                price: Decimal = parsed['price']
                prev_close: Decimal | None = parsed['prev_close']
                ts_sec: int = parsed['ts_sec']
                as_of = datetime.fromtimestamp(ts_sec, timezone.utc).isoformat()
                received_at = now().isoformat()
                change = (price - prev_close) if (prev_close is not None and prev_close > 0) else None
                change_pct = (change / prev_close) if (change is not None and prev_close is not None and prev_close > 0) else None

                yield _sse_event('quote', {
                    'asset_key': resolved.asset_key,
                    'symbol': resolved.symbol,
                    'market': resolved.market,
                    'currency': resolved.currency,
                    'price': _dec_str(price),
                    'benchmark_price': _dec_str(prev_close),
                    'change': _dec_str(change),
                    'change_pct': _dec_str(change_pct),
                    'as_of': as_of,
                    'received_at': received_at,
                    'source': f'OKX 公共 WebSocket ({port_label} · {resolved.provider_symbol})',
                    'market_state': 'open',
                    'market_state_label': '7×24 交易中',
                    'delay_label': f'OKX {port_label} 实时推送',
                    'degraded': False,
                    'stale_reason': None,
                })
                yield _sse_event('bar', {
                    'asset_key': resolved.asset_key,
                    'interval': interval,
                    'time': _bucket_epoch(ts_sec, interval),
                    'price': float(price),
                    'as_of': as_of,
                })
        finally:
            active_ws_connections = max(0, active_ws_connections - 1)


async def _stream_okx_ws(
    request: Request,
    resolved: ResolvedMarketAsset,
    interval: str,
) -> AsyncIterator[str]:
    """Try OKX 443 first, then 8443 backup; raise only if all WS endpoints fail."""
    last_exc: Exception | None = None
    for idx, (ws_url, port_label) in enumerate(OKX_WS_ENDPOINTS):
        if await request.is_disconnected():
            return
        try:
            async with aclosing(_stream_okx_ws_endpoint(request, resolved, interval, ws_url, port_label)) as inner:
                async for ev in inner:
                    yield ev
            return
        except Exception as exc:
            last_exc = exc
            if idx + 1 < len(OKX_WS_ENDPOINTS) and not await request.is_disconnected():
                next_port = OKX_WS_ENDPOINTS[idx + 1][1]
                yield _sse_event('status', {
                    'connected': True,
                    'mode': 'reconnecting',
                    'degraded': True,
                    'error': f'OKX WebSocket ({port_label}) 断开，正在切换备选 {next_port}：{exc}',
                    'received_at': now().isoformat(),
                })
    if last_exc is not None:
        raise last_exc


async def _stream_yfinance_ws(
    request: Request,
    resolved: ResolvedMarketAsset,
    interval: str,
) -> AsyncIterator[str]:
    """Real yfinance AsyncWebSocket stream during regular trading hours."""
    import yfinance as yf

    queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=64)

    async def on_message(msg: dict) -> None:
        if not isinstance(msg, dict):
            return
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        await queue.put(msg)

    async with yf.AsyncWebSocket(verbose=False) as ws:
        await ws.subscribe([resolved.provider_symbol])
        listen_task = asyncio.create_task(ws.listen(on_message))
        yield _sse_event('status', {
            'connected': True,
            'mode': 'websocket',
            'asset_key': resolved.asset_key,
            'provider': 'yfinance',
            'degraded': False,
            'received_at': now().isoformat(),
        })
        last_ts_sec = 0
        no_data_timeouts = 0
        try:
            while not await request.is_disconnected():
                if listen_task.done():
                    exc = listen_task.exception()
                    if exc:
                        raise exc
                    break
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                    no_data_timeouts = 0
                except asyncio.TimeoutError:
                    no_data_timeouts += 1
                    yield _sse_event('heartbeat', {'ts': now().isoformat()})
                    # Re-check market state or reconnect if silent for 90s during open session
                    if no_data_timeouts >= 6:
                        raise TimeoutError('Yahoo WebSocket 长时间无数据，触发重连')
                    continue
                ok, ts_sec = is_valid_yfinance_ws_message(msg, resolved.provider_symbol, last_ts_sec)
                if not ok or ts_sec is None:
                    continue
                price = _to_decimal(msg.get('price'))
                if price is None or price <= 0:
                    continue
                last_ts_sec = ts_sec
                as_of = datetime.fromtimestamp(ts_sec, timezone.utc).isoformat()
                received_at = now().isoformat()
                change = _to_decimal(msg.get('change'))
                change_pct_raw = _to_decimal(msg.get('change_percent'))
                change_pct = (change_pct_raw / Decimal('100')) if change_pct_raw is not None else None

                yield _sse_event('quote', {
                    'asset_key': resolved.asset_key,
                    'symbol': resolved.symbol,
                    'market': resolved.market,
                    'currency': resolved.currency,
                    'price': _dec_str(price),
                    'change': _dec_str(change),
                    'change_pct': _dec_str(change_pct),
                    'as_of': as_of,
                    'received_at': received_at,
                    'source': f'Yahoo Finance WebSocket ({resolved.provider_symbol})',
                    'market_state': 'open',
                    'market_state_label': '常规交易中',
                    'delay_label': 'Yahoo 推送（免费源，延迟未知）',
                    'degraded': False,
                    'stale_reason': None,
                })
                yield _sse_event('bar', {
                    'asset_key': resolved.asset_key,
                    'interval': interval,
                    'time': _bucket_epoch(ts_sec, interval),
                    'price': float(price),
                    'as_of': as_of,
                })
        finally:
            listen_task.cancel()
            try:
                await listen_task
            except (asyncio.CancelledError, Exception):
                pass


@router.get('/api/market/chart')
def get_market_chart(
    asset_key: str = Query(..., description='Confirmed asset_key from holding_view'),
    range_key: str = Query(default='1d', alias='range'),
    interval: str | None = Query(default=None),
    refresh: bool = Query(default=False),
):
    require_active_owner()
    r, iv = validate_range_interval(range_key, interval)
    with Session() as s:
        resolved = resolve_asset_for_chart(s, asset_key)
    try:
        return get_chart_payload(resolved, r, iv, force_refresh=refresh)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(502, f'获取行情历史失败：{exc}') from exc


@router.get('/api/market/snapshot')
def get_market_snapshot(
    asset_key: str = Query(..., description='Confirmed asset_key from holding_view'),
):
    require_active_owner()
    with Session() as s:
        resolved = resolve_asset_for_chart(s, asset_key)
    return get_snapshot_payload(resolved)


@router.get('/api/market/stream')
async def stream_market_updates(
    request: Request,
    asset_key: str = Query(..., description='Confirmed asset_key from holding_view'),
    interval: str = Query(default='1m'),
):
    """SSE stream: real WebSocket for OKX & open-market yfinance, explicit polling fallback otherwise."""
    require_active_owner()
    with Session() as s:
        resolved = resolve_asset_for_chart(s, asset_key)

    base_poll_sec = 15 if resolved.provider == 'okx' else 60

    async def event_generator() -> AsyncIterator[str]:
        m_state, _ = _market_status_info(resolved)

        # 1. Try real upstream WebSocket first when applicable (with automatic reconnect on drop)
        if resolved.provider == 'okx':
            ws_attempts = 0
            while not await request.is_disconnected() and ws_attempts < 2:
                ws_attempts += 1
                try:
                    async with aclosing(_stream_okx_ws(request, resolved, interval)) as stream:
                        async for ev in stream:
                            yield ev
                    if await request.is_disconnected():
                        return
                except Exception as exc:
                    if ws_attempts < 2 and not await request.is_disconnected():
                        yield _sse_event('status', {
                            'connected': True,
                            'mode': 'reconnecting',
                            'degraded': True,
                            'error': f'OKX 推送中断，正在重连 443：{exc}',
                            'received_at': now().isoformat(),
                        })
                        await asyncio.sleep(1.5)
                        continue
                    yield _sse_event('status', {
                        'connected': True,
                        'mode': 'polling',
                        'degraded': True,
                        'error': f'OKX WebSocket (443/8443) 暂不可用，已降级为 15 秒快照轮询并定期重连：{exc}',
                        'received_at': now().isoformat(),
                    })
                    break
        elif resolved.provider == 'yfinance' and m_state == 'open':
            try:
                async with aclosing(_stream_yfinance_ws(request, resolved, interval)) as stream:
                    async for ev in stream:
                        yield ev
                return
            except Exception as exc:
                yield _sse_event('status', {
                    'connected': True,
                    'mode': 'polling',
                    'degraded': True,
                    'error': f'Yahoo 实时推送不可用，已降级为 60 秒快照轮询：{exc}',
                    'received_at': now().isoformat(),
                })
        else:
            yield _sse_event('status', {
                'connected': True,
                'mode': 'closed' if m_state != 'open' else 'polling',
                'degraded': False,
                'asset_key': resolved.asset_key,
                'provider': resolved.provider,
                'received_at': now().isoformat(),
            })

        # 2. Fallback polling loop with exponential backoff, market-closed respect & periodic WS retry
        backoff = 1
        poll_cycles = 0
        while not await request.is_disconnected():
            poll_cycles += 1
            # Periodically retry real WebSocket (OKX every 3 cycles ~45s, yfinance every 5 cycles)
            retry_every = 3 if resolved.provider == 'okx' else 5
            if poll_cycles % retry_every == 0:
                cur_state, _ = _market_status_info(resolved)
                if resolved.provider == 'okx':
                    try:
                        async with aclosing(_stream_okx_ws(request, resolved, interval)) as stream:
                            async for ev in stream:
                                yield ev
                        if await request.is_disconnected():
                            return
                    except Exception as exc:
                        yield _sse_event('status', {
                            'connected': True,
                            'mode': 'polling',
                            'degraded': True,
                            'error': f'OKX 定时重连 WebSocket 失败，继续 15 秒轮询保底：{exc}',
                            'received_at': now().isoformat(),
                        })
                elif resolved.provider == 'yfinance' and cur_state == 'open':
                    try:
                        async with aclosing(_stream_yfinance_ws(request, resolved, interval)) as stream:
                            async for ev in stream:
                                yield ev
                        if await request.is_disconnected():
                            return
                    except Exception as exc:
                        yield _sse_event('status', {
                            'connected': True,
                            'mode': 'polling',
                            'degraded': True,
                            'error': f'Yahoo 定时重连 WebSocket 失败，继续 60 秒轮询保底：{exc}',
                            'received_at': now().isoformat(),
                        })
            try:
                snap = await asyncio.to_thread(get_snapshot_payload, resolved)
                yield _sse_event('quote', snap)
                if should_emit_bar_from_snapshot(snap):
                    ts_sec = int(datetime.fromisoformat(snap['as_of'].replace('Z', '+00:00')).timestamp()) if snap.get('as_of') else int(now().timestamp())
                    yield _sse_event('bar', {
                        'asset_key': resolved.asset_key,
                        'interval': interval,
                        'time': _bucket_epoch(ts_sec, interval),
                        'price': float(snap['price']),
                        'as_of': snap.get('as_of'),
                    })
                if snap.get('degraded'):
                    wait_sec = min(60, backoff) + random.uniform(0, 1.5)
                    backoff = min(60, backoff * 2)
                else:
                    backoff = 1
                    wait_sec = 120 if snap.get('market_state') == 'closed' else base_poll_sec
            except Exception as exc:
                yield _sse_event('status', {
                    'connected': True,
                    'mode': 'polling',
                    'degraded': True,
                    'error': str(exc),
                    'received_at': now().isoformat(),
                })
                wait_sec = min(60, backoff) + random.uniform(0, 1.5)
                backoff = min(60, backoff * 2)

            elapsed = 0.0
            while elapsed < wait_sec:
                if await request.is_disconnected():
                    return
                step = min(15.0, wait_sec - elapsed)
                await asyncio.sleep(step)
                elapsed += step
                if elapsed < wait_sec:
                    yield _sse_event('heartbeat', {'ts': now().isoformat()})

    return StreamingResponse(
        event_generator(),
        media_type='text/event-stream',
        headers={
            'Cache-Control': 'no-cache, no-transform',
            'Connection': 'keep-alive',
            'X-Accel-Buffering': 'no',
        },
    )
