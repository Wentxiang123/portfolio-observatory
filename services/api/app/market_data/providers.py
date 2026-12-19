"""Market data providers for single stock, ETF, and crypto spot (yfinance, AKShare + Yahoo fallback, OKX).

Key guarantees:
- Shared caches store ONLY public market data (never private `holding` or `asset_key`).
- OKX candles paginate across `candles` + `history-candles` and trim to exact requested window.
- Equity `1d`/`5d` benchmark `prev_close` uses previous trading day's close (never second-to-last minute bar).
- AKShare rate-limit errors trigger cooldown backoff and automatic verified Yahoo Finance (.SS/.SZ) fallback.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import math
import threading
import time
from typing import Any
from urllib.parse import quote as urlquote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from ..db import now
from ..market import market_state as compute_market_state
from .cache import chart_cache, snapshot_cache
from .resolver import ResolvedMarketAsset

BJ_TZ = ZoneInfo('Asia/Shanghai')
HTTP_TIMEOUT_SEC = 8
_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix='market-chart')

_akshare_lock = threading.Lock()
_akshare_cooldown_until: float = 0.0
AKSHARE_COOLDOWN_SEC = 300.0


def _akshare_in_cooldown() -> bool:
    with _akshare_lock:
        return time.monotonic() < _akshare_cooldown_until


def _trip_akshare_cooldown(seconds: float = AKSHARE_COOLDOWN_SEC) -> None:
    global _akshare_cooldown_until
    with _akshare_lock:
        _akshare_cooldown_until = max(_akshare_cooldown_until, time.monotonic() + seconds)


def _reset_akshare_cooldown() -> None:
    global _akshare_cooldown_until
    with _akshare_lock:
        _akshare_cooldown_until = 0.0


def _to_decimal(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
            return None
        d = Decimal(str(val))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not d.is_finite():
        return None
    return d


def _clean_yf_decimal(val: Any) -> Decimal | None:
    """Convert yfinance float to Decimal without IEEE-754 tail noise like 250.08999633789062."""
    d = _to_decimal(val)
    if d is None:
        return None
    return d.quantize(Decimal('0.0001')).normalize()


def _dec_str(d: Decimal | None) -> str | None:
    if d is None:
        return None
    s = format(d.normalize(), 'f')
    return '0' if s == '-0' else s


def _http_get_json(url: str, timeout: int = HTTP_TIMEOUT_SEC) -> dict[str, Any]:
    req = Request(
        url,
        headers={
            'User-Agent': 'Mozilla/5.0 PortfolioObservatory/0.4',
            'Accept': 'application/json',
        },
    )
    with urlopen(req, timeout=timeout) as resp:
        raw = resp.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            raise ValueError('行情响应超出限制')
        return json.loads(raw.decode('utf-8-sig'))


def validate_and_sort_bars(raw_bars: list[dict[str, Any]], daily: bool = False) -> list[dict[str, Any]]:
    """Validate OHLCV invariants, deduplicate by UTC epoch seconds (intraday) or market date YYYY-MM-DD (daily), and sort ascending."""
    by_time: dict[int | str, dict[str, Any]] = {}
    for b in raw_bars:
        t = b.get('time')
        if daily:
            if not isinstance(t, str) or len(t) != 10:
                continue
        else:
            if not isinstance(t, int) or t <= 0:
                continue
        o = _to_decimal(b.get('open'))
        h = _to_decimal(b.get('high'))
        lo = _to_decimal(b.get('low'))
        c = _to_decimal(b.get('close'))
        if o is None or h is None or lo is None or c is None:
            continue
        if o <= 0 or h <= 0 or lo <= 0 or c <= 0:
            continue
        hi = max(h, o, c)
        low = min(lo, o, c)
        vol = _to_decimal(b.get('volume'))
        if vol is not None and vol < 0:
            vol = None
        by_time[t] = {
            'time': t,
            'open': float(o),
            'high': float(hi),
            'low': float(low),
            'close': float(c),
            'volume': float(vol) if vol is not None else None,
        }
    return [by_time[k] for k in sorted(by_time)]


def _market_status_info(resolved: ResolvedMarketAsset) -> tuple[str, str]:
    """Return (market_state_code, market_state_label)."""
    if resolved.market == 'CRYPTO':
        return 'open', '7×24 交易中'
    try:
        label = compute_market_state(resolved.market)
    except Exception:
        label = '休市'
    if '交易中' in label:
        return 'open', label
    if '午休' in label:
        return 'lunch', label
    return 'closed', label


def _cn_yahoo_fallback_symbol(resolved: ResolvedMarketAsset) -> str | None:
    if resolved.market == 'CN_SH':
        return f'{resolved.provider_symbol}.SS'
    if resolved.market == 'CN_SZ':
        return f'{resolved.provider_symbol}.SZ'
    return None


def _fetch_yfinance_bars_for_symbol(
    yf_symbol: str,
    tz_name: str,
    range_key: str,
    interval_key: str,
    expected_currency: str | None = None,
) -> tuple[list[dict[str, Any]], str, Decimal | None, str | None]:
    """Return (bars, actual_interval, prev_close, session_date_str)."""
    import yfinance as yf

    ticker = yf.Ticker(yf_symbol)
    scale = Decimal('1')
    if expected_currency:
        try:
            fi = ticker.fast_info
            ret_cur = getattr(fi, 'currency', None) or (fi.get('currency') if isinstance(fi, dict) else None)
            if isinstance(ret_cur, str) and ret_cur.strip():
                rc = ret_cur.strip()
                if rc == 'GBp' and expected_currency == 'GBP':
                    scale = Decimal('0.01')
                elif rc.upper() != expected_currency.upper():
                    raise ValueError(f'行情币种不匹配：期望 {expected_currency}，上游返回 {rc}')
        except ValueError:
            raise
        except Exception:
            pass

    period_map = {'1d': '5d', '5d': '5d', '1mo': '1mo', '6mo': '6mo', '1y': '1y'}
    period = period_map[range_key]
    actual_interval = interval_key

    df = ticker.history(period=period, interval=actual_interval, auto_adjust=False, prepost=False)
    if (df is None or df.empty) and range_key == '1d' and actual_interval == '1m':
        actual_interval = '5m'
        df = ticker.history(period='5d', interval='5m', auto_adjust=False, prepost=False)

    if df is None or df.empty:
        raise ValueError(f'Yahoo Finance 未返回 {yf_symbol} 的历史行情')

    tz = ZoneInfo(tz_name)
    is_daily = actual_interval == '1d'
    raw_bars: list[dict[str, Any]] = []
    bars_by_local_date: dict[str, list[dict[str, Any]]] = {}

    def _scaled(v: Any) -> Any:
        if scale == Decimal('1'):
            return v
        d = _to_decimal(v)
        return (d * scale) if d is not None else v

    for idx, row in df.iterrows():
        dt = idx.to_pydatetime() if hasattr(idx, 'to_pydatetime') else idx
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        dt_utc = dt.astimezone(timezone.utc)
        local_day = dt.astimezone(tz).strftime('%Y-%m-%d')
        bar = {
            'time': local_day if is_daily else int(dt_utc.timestamp()),
            'open': _scaled(row.get('Open')),
            'high': _scaled(row.get('High')),
            'low': _scaled(row.get('Low')),
            'close': _scaled(row.get('Close')),
            'volume': row.get('Volume'),
        }
        bars_by_local_date.setdefault(local_day, []).append(bar)
        raw_bars.append(bar)

    prev_close: Decimal | None = None
    official_close: Decimal | None = None
    session_date: str | None = None
    sorted_days = sorted(bars_by_local_date.keys())

    if range_key in {'1d', '5d'} and sorted_days:
        session_date = sorted_days[-1]
        bars = validate_and_sort_bars(
            bars_by_local_date[session_date] if range_key == '1d' else raw_bars,
            daily=is_daily,
        )
        # Use unadjusted daily bar for BOTH prev_close and official session close
        try:
            daily_df = ticker.history(period='5d', interval='1d', auto_adjust=False, prepost=False)
            if daily_df is not None and not daily_df.empty:
                daily_rows = []
                for d_idx, d_row in daily_df.iterrows():
                    d_dt = d_idx.to_pydatetime() if hasattr(d_idx, 'to_pydatetime') else d_idx
                    if d_dt.tzinfo is None:
                        d_dt = d_dt.replace(tzinfo=tz)
                    d_day = d_dt.astimezone(tz).strftime('%Y-%m-%d')
                    c_val = _clean_yf_decimal(_scaled(d_row.get('Close')))
                    if c_val is not None and c_val > 0:
                        daily_rows.append((d_day, c_val))
                prior = [c for d, c in daily_rows if d < session_date]
                if prior:
                    prev_close = prior[-1]
                same_day = [c for d, c in daily_rows if d == session_date]
                if same_day:
                    official_close = same_day[-1]
        except Exception:
            prev_close = None
    else:
        bars = validate_and_sort_bars(raw_bars, daily=is_daily)
        if len(bars) >= 2:
            prev_close = _clean_yf_decimal(bars[-2]['close'])
        if bars:
            official_close = _clean_yf_decimal(bars[-1]['close'])
            session_date = str(bars[-1]['time'])

    if prev_close is None:
        try:
            fi = ticker.fast_info
            prev_close = _clean_yf_decimal(
                getattr(fi, 'previous_close', None)
                or (fi.get('previousClose') if isinstance(fi, dict) else None)
            )
        except Exception:
            prev_close = None

    return bars, actual_interval, prev_close, session_date, official_close


def _fetch_akshare_bars(
    resolved: ResolvedMarketAsset,
    range_key: str,
    interval_key: str,
) -> tuple[list[dict[str, Any]], str, Decimal | None, str | None]:
    """Fetch A-share / CN ETF bars via AKShare (Eastmoney public endpoints)."""
    import akshare as ak

    code = resolved.provider_symbol
    actual_interval = interval_key
    is_etf = resolved.asset_type == 'etf'
    tz = BJ_TZ
    now_bj = now().astimezone(tz)

    if range_key in {'1d', '5d'}:
        period_str = '1' if actual_interval == '1m' else '5'
        if is_etf:
            df = ak.fund_etf_hist_min_em(symbol=code, period=period_str, adjust='')
        else:
            df = ak.stock_zh_a_hist_min_em(symbol=code, period=period_str, adjust='')
        if (df is None or df.empty) and actual_interval == '1m':
            actual_interval = '5m'
            if is_etf:
                df = ak.fund_etf_hist_min_em(symbol=code, period='5', adjust='')
            else:
                df = ak.stock_zh_a_hist_min_em(symbol=code, period='5', adjust='')
    else:
        days_back = {'1mo': 35, '6mo': 190, '1y': 375}[range_key]
        start_str = (now_bj - timedelta(days=days_back)).strftime('%Y%m%d')
        end_str = now_bj.strftime('%Y%m%d')
        if is_etf:
            df = ak.fund_etf_hist_em(symbol=code, period='daily', start_date=start_str, end_date=end_str, adjust='')
        else:
            df = ak.stock_zh_a_hist(symbol=code, period='daily', start_date=start_str, end_date=end_str, adjust='')

    if df is None or df.empty:
        raise ValueError(f'AKShare 未返回 {code} 的历史行情')

    time_col = '时间' if '时间' in df.columns else ('日期' if '日期' in df.columns else df.columns[0])
    is_daily = actual_interval == '1d'
    raw_bars: list[dict[str, Any]] = []
    bars_by_day: dict[str, list[dict[str, Any]]] = {}

    for _, row in df.iterrows():
        t_raw = str(row.get(time_col) or '').strip()
        if not t_raw:
            continue
        try:
            if len(t_raw) == 10:
                dt = datetime.strptime(t_raw, '%Y-%m-%d').replace(hour=15, minute=0, tzinfo=tz)
            else:
                dt = datetime.fromisoformat(t_raw.replace('/', '-')).replace(tzinfo=tz)
        except ValueError:
            continue
        day_str = dt.strftime('%Y-%m-%d')
        bar = {
            'time': day_str if is_daily else int(dt.astimezone(timezone.utc).timestamp()),
            'open': row.get('开盘'),
            'high': row.get('最高'),
            'low': row.get('最低'),
            'close': row.get('收盘'),
            'volume': row.get('成交量'),
        }
        bars_by_day.setdefault(day_str, []).append(bar)
        raw_bars.append(bar)

    prev_close: Decimal | None = None
    session_date: str | None = None
    if range_key == '1d' and bars_by_day:
        sorted_days = sorted(bars_by_day.keys())
        session_date = sorted_days[-1]
        if len(sorted_days) >= 2:
            prev_bars = validate_and_sort_bars(bars_by_day[sorted_days[-2]], daily=is_daily)
            if prev_bars:
                prev_close = _to_decimal(prev_bars[-1]['close'])
        bars = validate_and_sort_bars(bars_by_day[session_date], daily=is_daily)
    elif range_key == '5d' and bars_by_day:
        keep_days = sorted(bars_by_day.keys())[-5:]
        session_date = keep_days[-1]
        combined = [b for d in keep_days for b in bars_by_day[d]]
        bars = validate_and_sort_bars(combined, daily=is_daily)
        if len(keep_days) >= 2:
            prev_bars = validate_and_sort_bars(bars_by_day[keep_days[-2]], daily=is_daily)
            if prev_bars:
                prev_close = _to_decimal(prev_bars[-1]['close'])
    else:
        bars = validate_and_sort_bars(raw_bars, daily=is_daily)
        if len(bars) >= 2:
            prev_close = _to_decimal(bars[-2]['close'])

    return bars, actual_interval, prev_close, session_date


def _fetch_okx_bars(
    resolved: ResolvedMarketAsset,
    range_key: str,
    interval_key: str,
) -> tuple[list[dict[str, Any]], str, Decimal | None, str | None]:
    """Fetch OKX spot candles with pagination and exact window trimming."""
    bar_map = {'1m': '1m', '5m': '5m', '15m': '15m', '1d': '1Dutc'}
    window_sec_map = {
        '1d': 86400,
        '5d': 5 * 86400,
        '1mo': 31 * 86400,
        '6mo': 184 * 86400,
        '1y': 366 * 86400,
    }
    max_pages_map = {'1d': 6, '5d': 6, '1mo': 1, '6mo': 1, '1y': 2}

    okx_bar = bar_map[interval_key]
    now_sec = int(now().timestamp())
    cutoff_sec = now_sec - window_sec_map[range_key]
    max_pages = max_pages_map[range_key]

    raw_bars: list[dict[str, Any]] = []
    after_ms: int | None = None

    for page in range(max_pages):
        endpoint = 'candles' if page == 0 else 'history-candles'
        url = (
            f'https://www.okx.com/api/v5/market/{endpoint}'
            f'?instId={urlquote(resolved.provider_symbol, safe="")}&bar={okx_bar}&limit=300'
        )
        if after_ms is not None:
            url += f'&after={after_ms}'
        payload = _http_get_json(url)
        if str(payload.get('code')) != '0':
            if page == 0:
                raise ValueError(f'OKX 行情错误：{payload.get("msg") or payload.get("code")}')
            break
        rows = payload.get('data') or []
        if not rows:
            break
        oldest_ms: int | None = None
        for item in rows:
            if not isinstance(item, list) or len(item) < 6:
                continue
            ts_ms = int(item[0])
            if oldest_ms is None or ts_ms < oldest_ms:
                oldest_ms = ts_ms
            raw_bars.append({
                'time': ts_ms // 1000,
                'open': item[1],
                'high': item[2],
                'low': item[3],
                'close': item[4],
                'volume': item[5],
            })
        if oldest_ms is None or (oldest_ms // 1000) <= cutoff_sec or len(rows) < 250:
            break
        after_ms = oldest_ms

    is_daily = interval_key == '1d'
    all_bars = validate_and_sort_bars(raw_bars, daily=False)
    filtered = [b for b in all_bars if int(b['time']) >= cutoff_sec] or all_bars
    if is_daily:
        daily_raw = [
            {**b, 'time': datetime.fromtimestamp(int(b['time']), timezone.utc).strftime('%Y-%m-%d')}
            for b in filtered
        ]
        bars = validate_and_sort_bars(daily_raw, daily=True)
    else:
        bars = filtered

    prev_close: Decimal | None = None
    try:
        tk = _http_get_json(f'https://www.okx.com/api/v5/market/ticker?instId={urlquote(resolved.provider_symbol, safe="")}')
        if str(tk.get('code')) == '0' and tk.get('data'):
            prev_close = _to_decimal(tk['data'][0].get('open24h'))
    except Exception:
        prev_close = None

    return bars, interval_key, prev_close, None


def _attach_owner_view(public_payload: dict[str, Any], resolved: ResolvedMarketAsset) -> dict[str, Any]:
    """Attach caller-specific asset_key & holding snapshot without mutating shared cache."""
    return {
        **public_payload,
        'asset_key': resolved.asset_key,
        'holding': {
            'value': resolved.holding_value,
            'quantity': resolved.holding_quantity,
            'avg_cost': resolved.holding_avg_cost,
            'cost_is_estimated': resolved.holding_cost_is_estimated,
            'as_of': resolved.holding_as_of,
        },
    }


def _attach_owner_snapshot(public_snap: dict[str, Any], resolved: ResolvedMarketAsset) -> dict[str, Any]:
    return {**public_snap, 'asset_key': resolved.asset_key}


def get_chart_payload(
    resolved: ResolvedMarketAsset,
    range_key: str,
    interval_key: str,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Fetch validated chart payload with public-only TTL cache and graceful fallback."""
    cache_key = (
        resolved.provider,
        resolved.market,
        resolved.asset_type,
        resolved.provider_symbol,
        resolved.currency,
        range_key,
        interval_key,
        'unadjusted',
    )
    if not force_refresh:
        fresh = chart_cache.get_fresh(cache_key)
        if fresh is not None:
            return _attach_owner_view({**fresh, 'from_cache': True}, resolved)

    m_state, m_label = _market_status_info(resolved)
    received_at = now().isoformat()

    try:
        official_close: Decimal | None = None
        if resolved.provider == 'yfinance':
            yf_res = _EXECUTOR.submit(
                _fetch_yfinance_bars_for_symbol,
                resolved.provider_symbol,
                resolved.timezone,
                range_key,
                interval_key,
                resolved.currency,
            ).result(timeout=18)
            bars, actual_interval, prev_close, session_date = yf_res[:4]
            official_close = yf_res[4] if len(yf_res) >= 5 else None
            source_label = f'Yahoo Finance (yfinance · {resolved.provider_symbol})'
            delay_label = '免费行情，可能存在延迟'
        elif resolved.provider == 'akshare':
            yf_fallback = _cn_yahoo_fallback_symbol(resolved)
            used_fallback = False
            ak_err: Exception | None = None
            if not _akshare_in_cooldown():
                try:
                    bars, actual_interval, prev_close, session_date = _EXECUTOR.submit(
                        _fetch_akshare_bars, resolved, range_key, interval_key
                    ).result(timeout=15)
                    source_label = f'东方财富 (AKShare · {resolved.provider_symbol})'
                    delay_label = '定时刷新（约 60 秒）'
                except Exception as exc:
                    ak_err = exc
                    _trip_akshare_cooldown()
            if _akshare_in_cooldown() or ak_err is not None:
                if not yf_fallback:
                    raise ak_err or ValueError('AKShare 处于限流冷却期且无可用备源')
                yf_res = _EXECUTOR.submit(
                    _fetch_yfinance_bars_for_symbol,
                    yf_fallback,
                    resolved.timezone,
                    range_key,
                    interval_key,
                    resolved.currency,
                ).result(timeout=18)
                bars, actual_interval, prev_close, session_date = yf_res[:4]
                official_close = yf_res[4] if len(yf_res) >= 5 else None
                used_fallback = True
                source_label = f'Yahoo Finance 备源 ({yf_fallback})'
                delay_label = 'AKShare 限流冷却中，已切换 Yahoo Finance 备源（免费行情，可能存在延迟）'
            _ = used_fallback
        else:
            bars, actual_interval, prev_close, session_date = _EXECUTOR.submit(
                _fetch_okx_bars, resolved, range_key, interval_key
            ).result(timeout=18)
            source_label = f'OKX 公共行情 ({resolved.provider_symbol})'
            delay_label = 'OKX 公共 WebSocket 推送 / 15 秒轮询'

        last_bar_close = (_clean_yf_decimal(bars[-1]['close']) if resolved.provider != 'okx' else _to_decimal(bars[-1]['close'])) if bars else None
        # When market is closed, use official unadjusted daily close for header & change benchmark so 1d/5d/1mo/1y match
        if m_state != 'open' and official_close is not None:
            latest_price = official_close
            price_basis = 'official_close'
        else:
            latest_price = last_bar_close
            price_basis = 'last_bar'
        if bars:
            last_t = bars[-1]['time']
            latest_time = (
                f'{last_t}T00:00:00+00:00'
                if isinstance(last_t, str)
                else datetime.fromtimestamp(int(last_t), timezone.utc).isoformat()
            )
        else:
            latest_time = None
        change: Decimal | None = None
        change_pct: Decimal | None = None
        if latest_price is not None and prev_close is not None and prev_close > 0:
            change = latest_price - prev_close
            change_pct = change / prev_close

        # Public-only payload stored in shared cache (NO asset_key, NO holding!)
        public_payload: dict[str, Any] = {
            'symbol': resolved.symbol,
            'asset_type': resolved.asset_type,
            'market': resolved.market,
            'currency': resolved.currency,
            'timezone': resolved.timezone,
            'provider': resolved.provider,
            'provider_symbol': resolved.provider_symbol,
            'source': source_label,
            'range': range_key,
            'interval': actual_interval,
            'adjusted': 'unadjusted',
            'market_state': m_state,
            'market_state_label': m_label,
            'session_date': session_date,
            'delay_label': delay_label,
            'benchmark_kind': resolved.benchmark_kind,
            'benchmark_price': _dec_str(prev_close),
            'latest_price': _dec_str(latest_price),
            'official_close': _dec_str(official_close),
            'last_minute_price': _dec_str(last_bar_close),
            'price_basis': price_basis,
            'change': _dec_str(change),
            'change_pct': _dec_str(change_pct),
            'as_of': latest_time,
            'received_at': received_at,
            'degraded': False,
            'stale_reason': None,
            'from_cache': False,
            'bars': bars,
        }
        ttl = 20.0 if range_key in {'1d', '5d'} else 180.0
        chart_cache.put(cache_key, public_payload, ttl=ttl)
        return _attach_owner_view(public_payload, resolved)
    except Exception as exc:
        stale = chart_cache.get_stale(cache_key)
        if stale is not None:
            return _attach_owner_view(
                {
                    **stale,
                    'degraded': True,
                    'stale_reason': f'上游行情暂时不可用，当前展示缓存数据：{exc}',
                    'received_at': received_at,
                    'from_cache': True,
                },
                resolved,
            )
        raise


def get_snapshot_payload(resolved: ResolvedMarketAsset) -> dict[str, Any]:
    """Fetch lightweight latest price snapshot with public-only TTL cache and stale fallback."""
    cache_key = ('snap', resolved.provider, resolved.market, resolved.provider_symbol, resolved.currency)
    fresh = snapshot_cache.get_fresh(cache_key)
    if fresh is not None:
        return _attach_owner_snapshot({**fresh, 'from_cache': True}, resolved)

    m_state, m_label = _market_status_info(resolved)
    received_at = now().isoformat()

    try:
        is_degraded = False
        is_from_cache = False
        stale_reason: str | None = None
        if resolved.provider == 'okx':
            tk = _http_get_json(f'https://www.okx.com/api/v5/market/ticker?instId={urlquote(resolved.provider_symbol, safe="")}')
            if str(tk.get('code')) != '0' or not tk.get('data'):
                raise ValueError(f'OKX 快照错误：{tk.get("msg") or tk.get("code")}')
            row = tk['data'][0]
            price = _to_decimal(row.get('last'))
            prev_close = _to_decimal(row.get('open24h'))
            ts_ms = int(row.get('ts') or 0)
            as_of = datetime.fromtimestamp(ts_ms / 1000.0, timezone.utc).isoformat() if ts_ms > 0 else received_at
            source = f'OKX 公共行情 ({resolved.provider_symbol})'
            delay_label = 'OKX 公共轮询（降级模式，约 15 秒）'
        else:
            chart = get_chart_payload(resolved, '1d', '1m', force_refresh=True)
            price = _to_decimal(chart.get('latest_price'))
            prev_close = _to_decimal(chart.get('benchmark_price'))
            as_of = chart.get('as_of')
            source = chart.get('source') or resolved.provider
            delay_label = chart.get('delay_label') or '定时刷新'
            is_degraded = bool(chart.get('degraded'))
            is_from_cache = bool(chart.get('from_cache'))
            stale_reason = chart.get('stale_reason')

        change = (price - prev_close) if (price is not None and prev_close is not None and prev_close > 0) else None
        change_pct = (change / prev_close) if (change is not None and prev_close is not None and prev_close > 0) else None
        public_snap = {
            'symbol': resolved.symbol,
            'market': resolved.market,
            'currency': resolved.currency,
            'price': _dec_str(price),
            'benchmark_price': _dec_str(prev_close),
            'change': _dec_str(change),
            'change_pct': _dec_str(change_pct),
            'as_of': as_of,
            'received_at': received_at,
            'source': source,
            'market_state': m_state,
            'market_state_label': m_label,
            'delay_label': delay_label,
            'degraded': is_degraded,
            'stale_reason': stale_reason,
            'from_cache': is_from_cache,
        }
        if not is_degraded:
            ttl = 10.0 if resolved.provider == 'okx' else 45.0
            snapshot_cache.put(cache_key, public_snap, ttl=ttl)
        return _attach_owner_snapshot(public_snap, resolved)
    except Exception as exc:
        stale = snapshot_cache.get_stale(cache_key)
        if stale is not None:
            return _attach_owner_snapshot(
                {
                    **stale,
                    'degraded': True,
                    'stale_reason': f'上游行情暂时不可用，保留上次有效快照：{exc}',
                    'received_at': received_at,
                    'from_cache': True,
                },
                resolved,
            )
        return _attach_owner_snapshot(
            {
                'symbol': resolved.symbol,
                'market': resolved.market,
                'currency': resolved.currency,
                'price': None,
                'benchmark_price': None,
                'change': None,
                'change_pct': None,
                'as_of': None,
                'received_at': received_at,
                'source': resolved.provider,
                'market_state': m_state,
                'market_state_label': m_label,
                'delay_label': '上游不可用',
                'degraded': True,
                'stale_reason': str(exc),
                'from_cache': False,
            },
            resolved,
        )
