"""Evidence-based statement metadata & timezone inference module.

Implements a strictly conservative 3-layer evidence chain so high-confidence statements
can auto-confirm timezone & mode with auditable reasons, while ambiguous or conflicting
statements are always held for explicit human confirmation:

1. Explicit timezone label in headers/notes (e.g. `MYT`, `EST`, `EDT`, `UTC+08:00`).
2. Broker entity & base-currency regional clues (e.g. `Moomoo Securities Malaysia` / `MYR`).
3. Trade wall-clock timestamps cross-validated against real exchange trading sessions
   (using `America/New_York` DST-aware regular hours for US trades and HKT for HK trades).
"""
from __future__ import annotations

from datetime import datetime, time, timezone
import re
from typing import Any
from zoneinfo import ZoneInfo

NY_TZ = ZoneInfo('America/New_York')
BJ_TZ = ZoneInfo('Asia/Shanghai')

_EXPLICIT_TZ_RE = re.compile(
    r'\b(UTC(?:[+-]\d{1,2}(?::\d{2})?)?|GMT(?:[+-]\d{1,2}(?::\d{2})?)?|EST|EDT|MYT|SGT|HKT|CST|JST)\b'
)
_EXPLICIT_TZ_OFFSET_MAP = {
    'UTC': '+00:00',
    'GMT': '+00:00',
    'MYT': '+08:00',
    'SGT': '+08:00',
    'HKT': '+08:00',
    'CST': '+08:00',
    'JST': '+09:00',
    'EST': '-05:00',
    'EDT': '-04:00',
}
_MONTH_MAP = {
    'jan': '01', 'january': '01',
    'feb': '02', 'february': '02',
    'mar': '03', 'march': '03',
    'apr': '04', 'april': '04',
    'may': '05',
    'jun': '06', 'june': '06',
    'jul': '07', 'july': '07',
    'aug': '08', 'august': '08',
    'sep': '09', 'sept': '09', 'september': '09',
    'oct': '10', 'october': '10',
    'nov': '11', 'november': '11',
    'dec': '12', 'december': '12',
}
_MONTH_YEAR_RE = re.compile(
    r'\b(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|'
    r'Aug(?:ust)?|Sep(?:t|tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+(20\d{2})\b',
    re.IGNORECASE,
)


def _offset_str_to_tz(offset_str: str) -> timezone | None:
    m = re.fullmatch(r'([+-])(\d{2}):(\d{2})', offset_str.strip())
    if not m:
        return None
    sign = 1 if m.group(1) == '+' else -1
    hours, mins = int(m.group(2)), int(m.group(3))
    from datetime import timedelta
    return timezone(timedelta(hours=sign * hours, minutes=sign * mins))


def _normalize_explicit_tz(token: str) -> str | None:
    t = token.strip().upper()
    if t in _EXPLICIT_TZ_OFFSET_MAP:
        return _EXPLICIT_TZ_OFFSET_MAP[t]
    m = re.fullmatch(r'(?:UTC|GMT)([+-])(\d{1,2})(?::(\d{2}))?', t)
    if m:
        sign = m.group(1)
        hh = int(m.group(2))
        mm = int(m.group(3) or '0')
        if hh <= 14 and mm < 60:
            return f'{sign}{hh:02d}:{mm:02d}'
    return None


def _detect_explicit_tz(page_texts: list[str]) -> tuple[str | None, str | None]:
    for txt in page_texts:
        for line in (txt or '').splitlines():
            low = line.lower()
            if any(k in low for k in ('time zone', 'timezone', 'date/time', 'all times', 'times are')):
                m = _EXPLICIT_TZ_RE.search(line)
                if m:
                    tok = m.group(1)
                    off = _normalize_explicit_tz(tok)
                    if off:
                        return tok, off
    return None, None


def _detect_entity_hint(page_texts: list[str]) -> tuple[str | None, str | None]:
    """Return `(hint_key, reason)` where `hint_key` is `'+08:00'` or `'US_EASTERN'`."""
    joined = '\n'.join(page_texts or [])
    low = joined.lower()
    if 'moomoo securities malaysia' in low:
        return '+08:00', '券商主体为 Moomoo Securities Malaysia（MYT / UTC+08:00）'
    if 'moomoo financial singapore' in low or 'moomoo sg' in low:
        return '+08:00', '券商主体为 Moomoo Singapore（SGT / UTC+08:00）'
    if 'futu securities' in low:
        return '+08:00', '券商主体为 Futu Securities（HKT / UTC+08:00）'
    if 'moomoo financial inc' in low:
        return 'US_EASTERN', '券商主体为 Moomoo Financial Inc.（美东 EST/EDT）'
    if 'base currency: myr' in low:
        return '+08:00', '账户基础币种为 MYR（马来西亚林吉特，强指向 UTC+08:00）'
    if 'base currency: sgd' in low:
        return '+08:00', '账户基础币种为 SGD（新加坡元，强指向 UTC+08:00）'
    if 'base currency: hkd' in low:
        return '+08:00', '账户基础币种为 HKD（港币，强指向 UTC+08:00）'
    if 'alipay' in low or '支付宝' in joined:
        return '+08:00', '平台为支付宝（UTC+08:00）'
    return None, None


def _parse_local_dt(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip().replace('/', '-')
    for fmt in ('%Y-%m-%dT%H:%M:%S', '%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M', '%Y-%m-%d %H:%M'):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _us_regular_hit(wall_dt: datetime, candidate: str) -> tuple[bool, str | None]:
    """Return `(matches_us_regular_session, resolved_offset_str)` for `candidate` in `{'+08:00', 'US_EASTERN', '+00:00'}`."""
    if candidate == 'US_EASTERN':
        ny_dt = wall_dt.replace(tzinfo=NY_TZ)
        off_td = ny_dt.utcoffset()
        hours = int(off_td.total_seconds() // 3600) if off_td else -5
        off_str = f'{hours:+03d}:00'
    else:
        tz = _offset_str_to_tz(candidate)
        if tz is None:
            return False, None
        ny_dt = wall_dt.replace(tzinfo=tz).astimezone(NY_TZ)
        off_str = candidate
    if ny_dt.weekday() >= 5:
        return False, off_str
    t = ny_dt.time()
    # Allow a 5-minute grace around opening/closing auction ticks (09:29 - 16:05 ET)
    return (time(9, 29) <= t <= time(16, 5)), off_str


def _hk_regular_hit(wall_dt: datetime, candidate: str) -> tuple[bool, str | None]:
    if candidate == 'US_EASTERN':
        hk_dt = wall_dt.replace(tzinfo=NY_TZ).astimezone(BJ_TZ)
        off_td = wall_dt.replace(tzinfo=NY_TZ).utcoffset()
        hours = int(off_td.total_seconds() // 3600) if off_td else -5
        off_str = f'{hours:+03d}:00'
    else:
        tz = _offset_str_to_tz(candidate)
        if tz is None:
            return False, None
        hk_dt = wall_dt.replace(tzinfo=tz).astimezone(BJ_TZ)
        off_str = candidate
    if hk_dt.weekday() >= 5:
        return False, off_str
    t = hk_dt.time()
    in_am = time(9, 29) <= t <= time(12, 1)
    in_pm = time(12, 59) <= t <= time(16, 12)
    return (in_am or in_pm), off_str


def _evaluate_market_hours(trades: list[dict[str, Any]]) -> tuple[int, dict[str, int], dict[str, str]]:
    """Cross-validate trade timestamps against US & HK regular trading windows.

    Returns `(verifiable_count, hit_counts_by_candidate, resolved_offset_by_candidate)`.
    """
    candidates = ('+08:00', 'US_EASTERN', '+00:00')
    hits = {c: 0 for c in candidates}
    offsets: dict[str, str] = {'+08:00': '+08:00', '+00:00': '+00:00'}
    verifiable = 0
    for tr in trades or []:
        if not isinstance(tr, dict):
            continue
        mkt = str(tr.get('market') or '').upper()
        if not mkt and isinstance(tr.get('evidence'), dict):
            mkt = str(tr['evidence'].get('market') or '').upper()
        raw_dt = tr.get('raw_local_dt')
        if not raw_dt and isinstance(tr.get('evidence'), dict):
            raw_dt = tr['evidence'].get('raw_local_dt')
        if not raw_dt and isinstance(tr.get('occurred_at'), str):
            raw_dt = re.sub(r'(?:Z|[+-]\d{2}:\d{2})$', '', tr['occurred_at'].strip())
        wall = _parse_local_dt(raw_dt)
        if wall is None:
            continue
        if mkt == 'US':
            verifiable += 1
            for c in candidates:
                ok, off = _us_regular_hit(wall, c)
                if ok:
                    hits[c] += 1
                if c == 'US_EASTERN' and off:
                    offsets.setdefault(c, off)
        elif mkt == 'HK':
            verifiable += 1
            for c in candidates:
                ok, off = _hk_regular_hit(wall, c)
                if ok:
                    hits[c] += 1
                if c == 'US_EASTERN' and off:
                    offsets.setdefault(c, off)
    return verifiable, hits, offsets


def detect_timezone_evidence(
    page_texts: list[str],
    trades: list[dict[str, Any]] | None = None,
    *,
    fallback_offset: str = '+08:00',
) -> dict[str, Any]:
    """Infer timezone from explicit text, broker entity clues, and market trading-hours cross-checks."""
    reasons: list[str] = []
    explicit_tok, explicit_off = _detect_explicit_tz(page_texts)
    if explicit_off:
        reasons.append(f'正文显式标注时区：{explicit_tok}（{explicit_off}）')
        return {
            'offset': explicit_off,
            'confidence': 'high',
            'source': 'explicit',
            'reasons': reasons,
            'auto_confirm': True,
            'explicit_tz': explicit_tok,
            'entity_hint': None,
            'market_hours_hits': {},
            'verifiable_trades': 0,
        }

    entity_hint, entity_reason = _detect_entity_hint(page_texts)
    if entity_reason:
        reasons.append(entity_reason)

    verifiable, hits, offsets = _evaluate_market_hours(trades or [])
    perfect_matches = [c for c, n in hits.items() if verifiable > 0 and n == verifiable]

    if verifiable > 0:
        if len(perfect_matches) == 1:
            winner = perfect_matches[0]
            win_off = offsets.get(winner, fallback_offset)
            mkt_label = '东八区常规盘' if winner == '+08:00' else ('美东常规盘' if winner == 'US_EASTERN' else 'UTC 常规盘')
            reasons.append(f'交易时段校验：{hits[winner]}/{verifiable} 笔成交命中{mkt_label}窗口（{win_off}）')
            if entity_hint and entity_hint != winner:
                reasons.append(f'主体线索（{entity_hint}）与交易时段推断（{winner}）存在冲突，已暂停自动确认')
                return {
                    'offset': win_off,
                    'confidence': 'conflict',
                    'source': 'conflict',
                    'reasons': reasons,
                    'auto_confirm': False,
                    'explicit_tz': None,
                    'entity_hint': entity_hint,
                    'market_hours_hits': hits,
                    'verifiable_trades': verifiable,
                }
            if entity_hint == winner:
                return {
                    'offset': win_off,
                    'confidence': 'high',
                    'source': 'entity_and_market_hours',
                    'reasons': reasons,
                    'auto_confirm': True,
                    'explicit_tz': None,
                    'entity_hint': entity_hint,
                    'market_hours_hits': hits,
                    'verifiable_trades': verifiable,
                }
            # Pure market-hours match without entity clue: require >= 2 trades for high confidence
            conf = 'high' if verifiable >= 2 else 'medium'
            return {
                'offset': win_off,
                'confidence': conf,
                'source': 'market_hours',
                'reasons': reasons,
                'auto_confirm': conf == 'high',
                'explicit_tz': None,
                'entity_hint': None,
                'market_hours_hits': hits,
                'verifiable_trades': verifiable,
            }

        if len(perfect_matches) > 1:
            reasons.append(f'多个时区均可解释全部 {verifiable} 笔成交（{", ".join(perfect_matches)}），需人工确认')
            return {
                'offset': offsets.get(entity_hint, fallback_offset) if entity_hint else fallback_offset,
                'confidence': 'conflict',
                'source': 'conflict',
                'reasons': reasons,
                'auto_confirm': False,
                'explicit_tz': None,
                'entity_hint': entity_hint,
                'market_hours_hits': hits,
                'verifiable_trades': verifiable,
            }

        # Partial / extended-hours trades (e.g. pre-market / after-hours) -> do NOT auto-confirm!
        best_c, best_n = max(hits.items(), key=lambda kv: kv[1])
        if best_n > 0:
            reasons.append(f'仅 {best_n}/{verifiable} 笔成交命中常规盘窗口（可能含盘前/盘后成交），建议人工确认时区')
        else:
            reasons.append(f'{verifiable} 笔成交均未命中常规盘窗口，无法自动确认时区')
        return {
            'offset': offsets.get(entity_hint, fallback_offset) if entity_hint else offsets.get(best_c, fallback_offset),
            'confidence': 'medium' if (entity_hint or best_n > 0) else 'unknown',
            'source': 'entity' if entity_hint else 'none',
            'reasons': reasons,
            'auto_confirm': False,
            'explicit_tz': None,
            'entity_hint': entity_hint,
            'market_hours_hits': hits,
            'verifiable_trades': verifiable,
        }

    # No verifiable US/HK trade timestamps
    if entity_hint:
        return {
            'offset': offsets.get(entity_hint, fallback_offset),
            'confidence': 'medium',
            'source': 'entity',
            'reasons': reasons,
            'auto_confirm': False,
            'explicit_tz': None,
            'entity_hint': entity_hint,
            'market_hours_hits': {},
            'verifiable_trades': 0,
        }

    return {
        'offset': fallback_offset,
        'confidence': 'unknown',
        'source': 'none',
        'reasons': ['未找到显式时区、主体区域或可校验的交易时段线索'],
        'auto_confirm': False,
        'explicit_tz': None,
        'entity_hint': None,
        'market_hours_hits': {},
        'verifiable_trades': 0,
    }


def detect_statement_period(page_texts: list[str]) -> str | None:
    """Extract statement period like `2026-10` from headers (e.g. `Oct 2026`)."""
    for txt in page_texts[:2]:
        m = _MONTH_YEAR_RE.search(txt or '')
        if m:
            mm = _MONTH_MAP.get(m.group(1).lower())
            if mm:
                return f'{m.group(2)}-{mm}'
    return None


def detect_platform(page_texts: list[str]) -> str | None:
    joined = '\n'.join(page_texts or [])
    low = joined.lower()
    if 'monthly statement of universal account' in low or 'moomoo' in low:
        return 'moomoo'
    if 'okx' in low and ('unified' in low or 'account bill' in low or '欧易' in joined):
        return 'OKX'
    if 'alipay' in low or '支付宝' in joined:
        return 'Alipay'
    return None


def detect_statement_metadata(
    page_texts: list[str],
    trades: list[dict[str, Any]] | None = None,
    *,
    trades_reconciled: bool = False,
    cash_reconciled: bool | None = None,
    cash_has_fx_exchange: bool = False,
    fallback_offset: str = '+08:00',
) -> dict[str, Any]:
    tz_info = detect_timezone_evidence(page_texts, trades, fallback_offset=fallback_offset)
    ledger_ready = bool(trades_reconciled and cash_reconciled is True and not cash_has_fx_exchange)
    return {
        'detected_platform': detect_platform(page_texts),
        'statement_period': detect_statement_period(page_texts),
        'recommended_mode': 'ledger' if ledger_ready else 'record_only',
        'timezone_detection': tz_info,
    }
