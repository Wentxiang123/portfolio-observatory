"""Resolve trusted asset_key from active owner's holding_view into a verified market provider target."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

from fastapi import HTTPException

from ..manual_holdings import EQUITY_MARKETS, build_holding_view
from ..market import MARKETS

SUPPORTED_ASSET_TYPES = frozenset({'stock', 'etf', 'crypto'})
DERIVATIVE_RE = re.compile(r'(?:-(?:SWAP|PERP)|_(?:SWAP|PERP)|-\d{6})$', re.I)

ALLOWED_RANGES: dict[str, tuple[str, ...]] = {
    '1d': ('1m', '5m'),
    '5d': ('5m', '15m'),
    '1mo': ('1d',),
    '6mo': ('1d',),
    '1y': ('1d',),
}
DEFAULT_INTERVAL_FOR_RANGE: dict[str, str] = {
    '1d': '1m',
    '5d': '5m',
    '1mo': '1d',
    '6mo': '1d',
    '1y': '1d',
}


@dataclass(frozen=True)
class ResolvedMarketAsset:
    asset_key: str
    symbol: str
    asset_type: str  # 'stock' | 'etf' | 'crypto'
    market: str      # 'US' | 'HK' | 'CN_SH' | 'CN_SZ' | 'JP' | 'GB' | 'MY' | 'CRYPTO'
    currency: str
    timezone: str
    provider: str    # 'yfinance' | 'akshare' | 'okx'
    provider_symbol: str
    benchmark_kind: str  # 'prev_close' | 'rolling_24h'
    holding_value: str | None
    holding_quantity: str | None
    holding_avg_cost: str | None
    holding_cost_is_estimated: bool
    holding_as_of: str | None


def validate_range_interval(range_key: str, interval_key: str | None) -> tuple[str, str]:
    r = (range_key or '1d').strip().lower()
    if r not in ALLOWED_RANGES:
        raise HTTPException(422, f'不支持的周期范围：{range_key}（仅支持 1d / 5d / 1mo / 6mo / 1y）')
    iv = (interval_key or DEFAULT_INTERVAL_FOR_RANGE[r]).strip().lower()
    if iv not in ALLOWED_RANGES[r]:
        raise HTTPException(422, f'区间 {r} 不支持粒度 {iv}（允许：{", ".join(ALLOWED_RANGES[r])}）')
    return r, iv


def _load_portfolio(session) -> dict[str, Any]:
    from ..main import snapshot
    return snapshot(session, 'all')


def resolve_asset_for_chart(session, asset_key: str) -> ResolvedMarketAsset:
    """Resolve `asset_key` strictly from the active owner's effective holdings."""
    key = (asset_key or '').strip()
    if not key:
        raise HTTPException(422, '缺少 asset_key 参数。')

    portfolio = _load_portfolio(session)
    holding_view = build_holding_view(session, portfolio)
    assets = holding_view.get('assets') or []
    asset = next((a for a in assets if a.get('key') == key), None)
    if asset is None:
        raise HTTPException(404, '未在当前组合中找到该标的，请刷新后重试。')

    asset_type = str(asset.get('asset_type') or 'other').strip().lower()
    market = str(asset.get('market') or '').strip().upper()
    currency = str(asset.get('currency') or '').strip().upper()
    symbol = str(asset.get('symbol') or '').strip().upper()
    market_symbol = str(asset.get('market_symbol') or symbol).strip().upper()

    if asset_type == 'fund' or market == 'FUND_CN':
        raise HTTPException(422, '当前版本仅支持单只股票、单只 ETF 与单个加密货币现货，场外基金暂不提供站内实时行情图。')

    if asset_type not in SUPPORTED_ASSET_TYPES:
        raise HTTPException(422, f'当前标的类型（{asset_type}）暂不支持站内实时行情图，请先在「我的组合」核对资产类型与市场。')

    if not asset.get('confirmed'):
        raise HTTPException(422, '该标的尚未确认市场与标准代码，请先在「我的组合」补充市场与代码后再查看站内行情图。')

    if DERIVATIVE_RE.search(market_symbol) or DERIVATIVE_RE.search(symbol):
        raise HTTPException(422, '当前版本仅支持现货行情，暂不支持永续/交割合约。')

    if asset_type in {'stock', 'etf'}:
        expected_cur = EQUITY_MARKETS.get(market)
        if not expected_cur:
            raise HTTPException(422, f'市场 {market or "未指定"} 暂未接入站内行情图。')
        if expected_cur != currency:
            raise HTTPException(422, f'币种校验未通过：市场 {market} 应使用 {expected_cur}，当前为 {currency}。')

        tz = MARKETS[market][1] if market in MARKETS else 'UTC'

        if market in {'CN_SH', 'CN_SZ'}:
            base = re.sub(r'\.(SS|SH|SZ)$', '', market_symbol)
            if not re.fullmatch(r'\d{6}', base):
                raise HTTPException(422, f'沪深股票/ETF 代码格式无效：{market_symbol}')
            return ResolvedMarketAsset(
                asset_key=key,
                symbol=symbol,
                asset_type=asset_type,
                market=market,
                currency=currency,
                timezone=tz,
                provider='akshare',
                provider_symbol=base,
                benchmark_kind='prev_close',
                holding_value=asset.get('value'),
                holding_quantity=asset.get('quantity'),
                holding_avg_cost=asset.get('avg_cost'),
                holding_cost_is_estimated=bool(asset.get('avg_cost_is_estimated') or asset.get('cost_is_estimated')),
                holding_as_of=asset.get('as_of'),
            )

        # yfinance for US / HK / JP / GB / MY
        if market == 'US':
            yf_sym = '-'.join(market_symbol.replace('.', '-').split())
        elif market == 'HK':
            base = market_symbol[:-3] if market_symbol.endswith('.HK') else market_symbol
            if not base.isdigit() or int(base) <= 0:
                raise HTTPException(422, f'港股代码格式无效：{market_symbol}')
            yf_sym = f'{str(int(base)).zfill(4)}.HK'
        elif market == 'JP':
            base = market_symbol[:-2] if market_symbol.endswith('.T') else market_symbol
            yf_sym = f'{base}.T'
        elif market == 'GB':
            base = market_symbol[:-2] if market_symbol.endswith('.L') else market_symbol
            yf_sym = f'{base}.L'
        elif market == 'MY':
            base = market_symbol[:-3] if market_symbol.endswith('.KL') else market_symbol
            yf_sym = f'{base}.KL'
        else:
            raise HTTPException(422, f'市场 {market} 暂未接入站内行情图。')

        return ResolvedMarketAsset(
            asset_key=key,
            symbol=symbol,
            asset_type=asset_type,
            market=market,
            currency=currency,
            timezone=tz,
            provider='yfinance',
            provider_symbol=yf_sym,
            benchmark_kind='prev_close',
            holding_value=asset.get('value'),
            holding_quantity=asset.get('quantity'),
            holding_avg_cost=asset.get('avg_cost'),
            holding_cost_is_estimated=bool(asset.get('avg_cost_is_estimated') or asset.get('cost_is_estimated')),
            holding_as_of=asset.get('as_of'),
        )

    # Crypto spot via OKX public market API
    if market != 'CRYPTO':
        raise HTTPException(422, f'加密货币现货需指定 CRYPTO 市场，当前为 {market or "未指定"}。')
    if '-' in market_symbol:
        inst_id = market_symbol
    elif '/' in market_symbol:
        inst_id = market_symbol.replace('/', '-')
    else:
        if market_symbol == currency:
            raise HTTPException(422, f'交易对无效：{market_symbol}/{currency}')
        inst_id = f'{market_symbol}-{currency}'

    parts = inst_id.split('-')
    if len(parts) != 2 or parts[1] != currency:
        raise HTTPException(422, f'现货交易对 {inst_id} 与持仓币种 {currency} 不一致。')

    return ResolvedMarketAsset(
        asset_key=key,
        symbol=symbol,
        asset_type='crypto',
        market='CRYPTO',
        currency=currency,
        timezone='Asia/Shanghai',
        provider='okx',
        provider_symbol=inst_id,
        benchmark_kind='rolling_24h',
        holding_value=asset.get('value'),
        holding_quantity=asset.get('quantity'),
        holding_avg_cost=asset.get('avg_cost'),
        holding_cost_is_estimated=bool(asset.get('avg_cost_is_estimated') or asset.get('cost_is_estimated')),
        holding_as_of=asset.get('as_of'),
    )
