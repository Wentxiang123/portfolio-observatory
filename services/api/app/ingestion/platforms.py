"""Open platform name registry & local alias suggestions (M1a).

Design rules:
- Platform display names are completely open (any broker/exchange/custom string up to 120 chars).
- User input is strictly a HINT: it NEVER selects a certified L1 parser, timezone, market, or currency.
- Internal `platform_id` is stable lowercase slug (or `'custom:<hash>'` for arbitrary custom names).
"""
from __future__ import annotations

import hashlib
import re
from typing import Any

PLATFORM_SUGGESTIONS: list[dict[str, Any]] = [
    {
        'platform_id': 'okx',
        'display_name': 'OKX',
        'legacy_platform': 'OKX',
        'aliases': ['okx', 'okex', '欧易'],
    },
    {
        'platform_id': 'moomoo',
        'display_name': 'moomoo',
        'legacy_platform': 'moomoo',
        'aliases': ['moomoo', 'futu', '富途', '牛牛', 'moomoo securities'],
    },
    {
        'platform_id': 'alipay',
        'display_name': '支付宝',
        'legacy_platform': 'Alipay',
        'aliases': ['alipay', '支付宝', '蚂蚁财富', 'ant wealth'],
    },
    {
        'platform_id': 'ibkr',
        'display_name': 'IBKR',
        'legacy_platform': 'IBKR',
        'aliases': ['ibkr', 'ib', 'interactive brokers', '盈透', '盈透证券'],
    },
    {
        'platform_id': 'schwab',
        'display_name': 'Charles Schwab',
        'legacy_platform': 'Charles Schwab',
        'aliases': ['schwab', 'charles schwab', '嘉信', '嘉信理财'],
    },
    {
        'platform_id': 'binance',
        'display_name': 'Binance',
        'legacy_platform': 'Binance',
        'aliases': ['binance', '币安'],
    },
    {
        'platform_id': 'eastmoney',
        'display_name': '天天基金',
        'legacy_platform': '天天基金',
        'aliases': ['eastmoney', '天天基金', '东方财富'],
    },
]

_ALIAS_TO_ENTRY: dict[str, dict[str, Any]] = {}
for _entry in PLATFORM_SUGGESTIONS:
    _ALIAS_TO_ENTRY[_entry['platform_id']] = _entry
    _ALIAS_TO_ENTRY[_entry['display_name'].lower()] = _entry
    for _alias in _entry['aliases']:
        _ALIAS_TO_ENTRY[_alias.lower()] = _entry


def _clean_display(raw: str | None) -> str:
    return re.sub(r'\s+', ' ', str(raw or '').strip())[:120]


def resolve_platform_hint(raw_hint: str | None) -> dict[str, str]:
    """Resolve an open user platform hint into `(platform_id, display_name, legacy_platform)`.

    NEVER throws for unknown broker names — unknown names receive a stable `'custom:<slug>'` ID
    and preserve their exact display name (without silently mapping to `'Other'` or guessing rules!).
    """
    cleaned = _clean_display(raw_hint)
    if not cleaned:
        return {
            'platform_id': 'unknown',
            'display_name': '',
            'hint_display': '',
            'legacy_platform': '',
        }
    key = cleaned.lower()
    hit = _ALIAS_TO_ENTRY.get(key)
    if hit:
        return {
            'platform_id': hit['platform_id'],
            'display_name': hit['display_name'],
            'hint_display': cleaned,
            'legacy_platform': hit['legacy_platform'],
        }
    # Preserve arbitrary ASCII/Unicode broker names deterministically
    ascii_slug = re.sub(r'[^a-z0-9]+', '_', key).strip('_')[:24]
    short_hash = hashlib.sha256(key.encode('utf-8')).hexdigest()[:8]
    pid = f'custom_{ascii_slug}_{short_hash}' if ascii_slug else f'custom_{short_hash}'
    return {
        'platform_id': pid,
        'display_name': cleaned,
        'hint_display': cleaned,
        'legacy_platform': cleaned if len(cleaned) <= 30 else '',
    }


def suggest_platforms(query: str | None = None) -> list[dict[str, Any]]:
    q = (query or '').strip().lower()
    if not q:
        return [dict(e) for e in PLATFORM_SUGGESTIONS]
    out: list[dict[str, Any]] = []
    for e in PLATFORM_SUGGESTIONS:
        hay = ' '.join([e['platform_id'], e['display_name'], *e['aliases']]).lower()
        if q in hay:
            out.append(dict(e))
    return out
