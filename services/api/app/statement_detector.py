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

from datetime import datetime, time, timedelta, timezone
import re
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

NY_TZ = ZoneInfo('America/New_York')
BJ_TZ = ZoneInfo('Asia/Shanghai')

_EXPLICIT_SUFFIX_RE = re.compile(r'(?:[Zz]|[+-](?:0\d|1[0-4]):?[0-5]\d)$')
_FIXED_OFFSET_RE = re.compile(r'^([+-])(0\d|1[0-4]):?([0-5]\d)$')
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
_EXPLICIT_TZ_IANA_MAP = {
    'UTC': 'UTC',
    'GMT': 'UTC',
    'MYT': 'Asia/Kuala_Lumpur',
    'SGT': 'Asia/Singapore',
    'HKT': 'Asia/Hong_Kong',
    'CST': 'Asia/Shanghai',
    'JST': 'Asia/Tokyo',
}
_ENTITY_IANA_MAP = {
    'Moomoo Securities Malaysia': 'Asia/Kuala_Lumpur',
    'Moomoo Singapore': 'Asia/Singapore',
    'Futu Securities': 'Asia/Hong_Kong',
    'Alipay': 'Asia/Shanghai',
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


def has_explicit_tz_marker(raw: str | None) -> bool:
    """Return True iff `raw` explicitly ends with `Z`/`z` or a numeric `[+-]HH:MM` / `[+-]HHMM` offset."""
    if not raw or not isinstance(raw, str):
        return False
    return bool(_EXPLICIT_SUFFIX_RE.search(raw.strip()))


def normalize_tz_spec(raw: str | None) -> tuple[str | None, str | None]:
    """Normalize an IANA timezone name or fixed UTC offset.

    Returns `(canonical_spec, kind)` where `kind` is `'iana'` or `'offset'`,
    or `(None, None)` when empty. Raises `ValueError` for invalid inputs.
    """
    if raw is None:
        return None, None
    s = raw.strip()
    if not s:
        return None, None
    if s.upper() == 'Z':
        return '+00:00', 'offset'
    if s.upper() in {'UTC', 'GMT'}:
        return 'UTC', 'iana'
    m_off = _FIXED_OFFSET_RE.fullmatch(s)
    if m_off:
        sign, hh, mm = m_off.group(1), m_off.group(2), m_off.group(3)
        return f'{sign}{hh}:{mm}', 'offset'
    try:
        ZoneInfo(s)
        return s, 'iana'
    except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
        raise ValueError(f'时区无效：{s}。请使用有效 IANA 时区（如 Asia/Shanghai、America/New_York）或偏移（如 +08:00）。') from exc


def _resolve_tzinfo(tz_spec: str):
    canon, kind = normalize_tz_spec(tz_spec)
    if canon is None:
        raise ValueError('时区不能为空。')
    if kind == 'offset':
        tz = _offset_str_to_tz(canon)
        if tz is None:
            raise ValueError(f'时区偏移无效：{tz_spec}')
        return tz, canon, kind
    return ZoneInfo(canon), canon, kind


def resolve_naive_local_dt_in_tz(raw_local_dt: str | None, tz_spec: str) -> tuple[str | None, str | None]:
    """Resolve a naive wall-clock timestamp string in an IANA or fixed-offset timezone.

    Returns `(iso_with_offset, issue)`:
    - `(iso_str, None)` when unambiguous and valid.
    - `(None, 'nonexistent')` when falling inside a DST spring-forward gap.
    - `(None, 'ambiguous')` when falling inside a DST fall-back overlap.
    - `(None, 'invalid')` when `raw_local_dt` cannot be parsed.
    """
    wall = _parse_local_dt(raw_local_dt)
    if wall is None:
        return None, 'invalid'
    tz, _canon, kind = _resolve_tzinfo(tz_spec)
    dt0 = wall.replace(tzinfo=tz, fold=0)
    if kind == 'iana':
        # Spring-forward gap check: roundtrip through UTC differs from requested wall clock
        roundtrip = dt0.astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None)
        if roundtrip != wall:
            return None, 'nonexistent'
        # Fall-back overlap check: fold=0 and fold=1 yield different UTC offsets
        dt1 = wall.replace(tzinfo=tz, fold=1)
        if dt0.utcoffset() != dt1.utcoffset():
            return None, 'ambiguous'
    return dt0.isoformat(), None


def infer_row_tz_state(row: dict[str, Any], orig_evidence: dict[str, Any] | None = None) -> tuple[str, bool, str | None]:
    """Determine `(raw_occurred_at, has_explicit_tz, raw_local_dt)` conservatively for any row.

    Precedence rule (conflict-safe):
    - An explicit timezone suffix (`Z`/`±HH:MM`/`±HHMM`) in original text (`evidence.raw_occurred_at`
      or `evidence.raw_local_dt`, or `row['occurred_at']` when no original text exists) ALWAYS
      overrides conflicting `has_explicit_tz=False` or leftover `raw_local_dt`.
    - Only when original text has NO explicit timezone suffix is the row treated as naive.
    """
    ev = orig_evidence if isinstance(orig_evidence, dict) else (row.get('evidence') if isinstance(row.get('evidence'), dict) else {})
    row_oa = str(row.get('occurred_at') or '').strip()
    ev_raw_oa = ev.get('raw_occurred_at') if isinstance(ev.get('raw_occurred_at'), str) and ev.get('raw_occurred_at').strip() else None
    ev_raw_local = ev.get('raw_local_dt') if isinstance(ev.get('raw_local_dt'), str) and ev.get('raw_local_dt').strip() else None

    # 1. Original text explicit suffix ALWAYS wins over conflicting flags / leftover raw_local_dt!
    if ev_raw_oa and has_explicit_tz_marker(ev_raw_oa):
        return ev_raw_oa.strip(), True, None
    if ev_raw_local and has_explicit_tz_marker(ev_raw_local):
        return (ev_raw_oa or ev_raw_local).strip(), True, None

    # 2. If we have original naive text (no explicit suffix), treat as naive even if `occurred_at` was normalized later.
    if ev_raw_oa:
        raw_local = (ev_raw_local or ev_raw_oa).strip()
        return ev_raw_oa.strip(), False, raw_local
    if ev_raw_local:
        return ev_raw_local.strip(), False, ev_raw_local.strip()

    # 3. No original text fields in evidence (legacy pre-B0 row): inspect `row['occurred_at']`.
    if has_explicit_tz_marker(row_oa):
        return row_oa, True, None
    return row_oa, False, (row_oa or None)


def _extract_date_prefix(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    m = re.match(r'\s*(\d{4})[-/](\d{2})[-/](\d{2})', raw)
    if not m:
        return None
    return f'{m.group(1)}-{m.group(2)}-{m.group(3)}'


def build_timestamp_view(row: dict[str, Any], *, dst_issue: str | None = None) -> dict[str, Any]:
    """Return a rich auditable timestamp summary for preview/review/audit UI."""
    ev = row.get('evidence') if isinstance(row.get('evidence'), dict) else {}
    raw_oa, has_exp, raw_local = infer_row_tz_state(row, ev)
    oa = str(row.get('occurred_at') or '').strip()
    utc_iso = None
    bj_display = None
    attribution_date = None
    is_cross_day = False
    eff_dst = dst_issue or (ev.get('dst_issue') if isinstance(ev.get('dst_issue'), str) else None)

    if oa and has_explicit_tz_marker(oa) and not eff_dst:
        try:
            dt = datetime.fromisoformat(oa.replace('Z', '+00:00').replace('z', '+00:00'))
            if dt.tzinfo is not None:
                utc_dt = dt.astimezone(timezone.utc)
                bj_dt = dt.astimezone(BJ_TZ)
                utc_iso = utc_dt.isoformat()
                bj_display = bj_dt.strftime('%Y-%m-%d %H:%M:%S +08:00')
                attribution_date = bj_dt.strftime('%Y-%m-%d')
                orig_date = _extract_date_prefix(raw_oa) or _extract_date_prefix(raw_local)
                if orig_date and orig_date != attribution_date:
                    is_cross_day = True
        except ValueError:
            pass

    return {
        'source_id': str(row.get('source_id') or ''),
        'symbol': str(row.get('symbol') or ''),
        'kind': str(row.get('kind') or ''),
        'raw_occurred_at': raw_oa,
        'has_explicit_tz': has_exp,
        'raw_local_dt': None if has_exp else raw_local,
        'utc_iso': utc_iso,
        'bj_display': bj_display,
        'attribution_date': attribution_date,
        'is_cross_day': is_cross_day,
        'dst_issue': eff_dst,
    }


def _offset_str_to_tz(offset_str: str) -> timezone | None:
    m = re.fullmatch(r'([+-])(\d{2}):(\d{2})', offset_str.strip())
    if not m:
        return None
    sign = 1 if m.group(1) == '+' else -1
    hours, mins = int(m.group(2)), int(m.group(3))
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


def _us_regular_hit(wall_dt: datetime, candidate: str) -> tuple[bool, str | None, str | None]:
    """Return `(matches_us_regular_session, resolved_offset_str, dst_issue)`."""
    if candidate == 'US_EASTERN':
        iso, dst_issue = resolve_naive_local_dt_in_tz(wall_dt.strftime('%Y-%m-%dT%H:%M:%S'), 'America/New_York')
        if dst_issue:
            return False, None, dst_issue
        ny_dt = datetime.fromisoformat(iso)
        off_td = ny_dt.utcoffset()
        hours = int(off_td.total_seconds() // 3600) if off_td else -5
        off_str = f'{hours:+03d}:00'
    else:
        tz = _offset_str_to_tz(candidate)
        if tz is None:
            return False, None, None
        ny_dt = wall_dt.replace(tzinfo=tz).astimezone(NY_TZ)
        off_str = candidate
    if ny_dt.weekday() >= 5:
        return False, off_str, None
    t = ny_dt.time()
    # Allow a 5-minute grace around opening/closing auction ticks (09:29 - 16:05 ET)
    return (time(9, 29) <= t <= time(16, 5)), off_str, None


def _hk_regular_hit(wall_dt: datetime, candidate: str) -> tuple[bool, str | None, str | None]:
    if candidate == 'US_EASTERN':
        iso, dst_issue = resolve_naive_local_dt_in_tz(wall_dt.strftime('%Y-%m-%dT%H:%M:%S'), 'America/New_York')
        if dst_issue:
            return False, None, dst_issue
        ny_dt = datetime.fromisoformat(iso)
        hk_dt = ny_dt.astimezone(BJ_TZ)
        off_td = ny_dt.utcoffset()
        hours = int(off_td.total_seconds() // 3600) if off_td else -5
        off_str = f'{hours:+03d}:00'
    else:
        tz = _offset_str_to_tz(candidate)
        if tz is None:
            return False, None, None
        hk_dt = wall_dt.replace(tzinfo=tz).astimezone(BJ_TZ)
        off_str = candidate
    if hk_dt.weekday() >= 5:
        return False, off_str, None
    t = hk_dt.time()
    in_am = time(9, 29) <= t <= time(12, 1)
    in_pm = time(12, 59) <= t <= time(16, 12)
    return (in_am or in_pm), off_str, None


def _evaluate_market_hours(trades: list[dict[str, Any]]) -> tuple[int, dict[str, int], dict[str, str], list[dict[str, str]]]:
    """Cross-validate naive trade timestamps against US & HK regular trading windows.

    Returns `(verifiable_count, hit_counts_by_candidate, resolved_offset_by_candidate, us_dst_issues)`.
    """
    candidates = ('+08:00', 'US_EASTERN', '+00:00')
    hits = {c: 0 for c in candidates}
    offsets: dict[str, str] = {'+08:00': '+08:00', '+00:00': '+00:00'}
    us_dst_issues: list[dict[str, str]] = []
    verifiable = 0
    for tr in trades or []:
        if not isinstance(tr, dict):
            continue
        ev = tr.get('evidence') if isinstance(tr.get('evidence'), dict) else {}
        if ev.get('has_explicit_tz') is True:
            continue
        mkt = str(tr.get('market') or ev.get('market') or '').upper()
        raw_dt = tr.get('raw_local_dt') or ev.get('raw_local_dt')
        if not raw_dt and isinstance(tr.get('occurred_at'), str) and not has_explicit_tz_marker(tr['occurred_at']):
            raw_dt = tr['occurred_at'].strip()
        wall = _parse_local_dt(raw_dt)
        if wall is None:
            continue
        if mkt == 'US':
            verifiable += 1
            for c in candidates:
                ok, off, dst_issue = _us_regular_hit(wall, c)
                if ok:
                    hits[c] += 1
                if c == 'US_EASTERN' and off:
                    offsets.setdefault(c, off)
                if c == 'US_EASTERN' and dst_issue:
                    us_dst_issues.append({
                        'source_id': str(tr.get('source_id') or ''),
                        'raw_local_dt': str(raw_dt),
                        'dst_issue': dst_issue,
                    })
        elif mkt == 'HK':
            verifiable += 1
            for c in candidates:
                ok, off, dst_issue = _hk_regular_hit(wall, c)
                if ok:
                    hits[c] += 1
                if c == 'US_EASTERN' and off:
                    offsets.setdefault(c, off)
                if c == 'US_EASTERN' and dst_issue:
                    us_dst_issues.append({
                        'source_id': str(tr.get('source_id') or ''),
                        'raw_local_dt': str(raw_dt),
                        'dst_issue': dst_issue,
                    })
    return verifiable, hits, offsets, us_dst_issues


def _iana_for_candidate(candidate: str | None, page_texts: list[str]) -> str | None:
    if candidate == 'US_EASTERN':
        return 'America/New_York'
    if candidate == '+00:00':
        return 'UTC'
    if candidate == '+08:00':
        joined = '\n'.join(page_texts or []).lower()
        if 'moomoo securities malaysia' in joined or 'base currency: myr' in joined:
            return 'Asia/Kuala_Lumpur'
        if 'moomoo financial singapore' in joined or 'moomoo sg' in joined or 'base currency: sgd' in joined:
            return 'Asia/Singapore'
        if 'futu securities' in joined or 'base currency: hkd' in joined:
            return 'Asia/Hong_Kong'
        return 'Asia/Shanghai'
    return None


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
        explicit_iana = _EXPLICIT_TZ_IANA_MAP.get(explicit_tok.upper()) if explicit_tok else None
        reasons.append(f'正文显式标注时区：{explicit_tok}（{explicit_off}）')
        return {
            'offset': explicit_off,
            'iana': explicit_iana or explicit_off,
            'confidence': 'high',
            'source': 'explicit',
            'reasons': reasons,
            'auto_confirm': True,
            'explicit_tz': explicit_tok,
            'entity_hint': None,
            'market_hours_hits': {},
            'verifiable_trades': 0,
            'dst_issues': [],
        }

    entity_hint, entity_reason = _detect_entity_hint(page_texts)
    if entity_reason:
        reasons.append(entity_reason)

    verifiable, hits, offsets, us_dst_issues = _evaluate_market_hours(trades or [])
    perfect_matches = [c for c, n in hits.items() if verifiable > 0 and n == verifiable]

    if verifiable > 0:
        if len(perfect_matches) == 1:
            winner = perfect_matches[0]
            win_off = offsets.get(winner, fallback_offset)
            win_iana = _iana_for_candidate(winner, page_texts) or win_off
            mkt_label = '东八区常规盘' if winner == '+08:00' else ('美东常规盘' if winner == 'US_EASTERN' else 'UTC 常规盘')
            reasons.append(f'交易时段校验：{hits[winner]}/{verifiable} 笔成交命中{mkt_label}窗口（{win_iana} / {win_off}）')
            if winner == 'US_EASTERN' and us_dst_issues:
                reasons.append(f'检测到 {len(us_dst_issues)} 笔交易落入美东夏令时切换歧义/不存在时段，已暂停自动确认。')
                return {
                    'offset': win_off,
                    'iana': win_iana,
                    'confidence': 'conflict',
                    'source': 'dst_boundary',
                    'reasons': reasons,
                    'auto_confirm': False,
                    'explicit_tz': None,
                    'entity_hint': entity_hint,
                    'market_hours_hits': hits,
                    'verifiable_trades': verifiable,
                    'dst_issues': us_dst_issues,
                }
            if entity_hint and entity_hint != winner:
                reasons.append(f'主体线索（{entity_hint}）与交易时段推断（{winner}）存在冲突，已暂停自动确认')
                return {
                    'offset': win_off,
                    'iana': win_iana,
                    'confidence': 'conflict',
                    'source': 'conflict',
                    'reasons': reasons,
                    'auto_confirm': False,
                    'explicit_tz': None,
                    'entity_hint': entity_hint,
                    'market_hours_hits': hits,
                    'verifiable_trades': verifiable,
                    'dst_issues': [],
                }
            if entity_hint == winner:
                return {
                    'offset': win_off,
                    'iana': win_iana,
                    'confidence': 'high',
                    'source': 'entity_and_market_hours',
                    'reasons': reasons,
                    'auto_confirm': True,
                    'explicit_tz': None,
                    'entity_hint': entity_hint,
                    'market_hours_hits': hits,
                    'verifiable_trades': verifiable,
                    'dst_issues': [],
                }
            # Pure market-hours match without entity clue: require >= 2 trades for high confidence
            conf = 'high' if verifiable >= 2 else 'medium'
            return {
                'offset': win_off,
                'iana': win_iana,
                'confidence': conf,
                'source': 'market_hours',
                'reasons': reasons,
                'auto_confirm': conf == 'high',
                'explicit_tz': None,
                'entity_hint': None,
                'market_hours_hits': hits,
                'verifiable_trades': verifiable,
                'dst_issues': [],
            }

        if len(perfect_matches) > 1:
            reasons.append(f'多个时区均可解释全部 {verifiable} 笔成交（{", ".join(perfect_matches)}），需人工确认')
            ent_iana = _iana_for_candidate(entity_hint, page_texts) if entity_hint else None
            return {
                'offset': offsets.get(entity_hint, fallback_offset) if entity_hint else fallback_offset,
                'iana': ent_iana or fallback_offset,
                'confidence': 'conflict',
                'source': 'conflict',
                'reasons': reasons,
                'auto_confirm': False,
                'explicit_tz': None,
                'entity_hint': entity_hint,
                'market_hours_hits': hits,
                'verifiable_trades': verifiable,
                'dst_issues': us_dst_issues,
            }

        # Partial / extended-hours trades (e.g. pre-market / after-hours / DST edge) -> do NOT auto-confirm!
        best_c, best_n = max(hits.items(), key=lambda kv: kv[1])
        if best_n > 0:
            reasons.append(f'仅 {best_n}/{verifiable} 笔成交命中常规盘窗口（可能含盘前/盘后成交），建议人工确认时区')
        else:
            reasons.append(f'{verifiable} 笔成交均未命中常规盘窗口，无法自动确认时区')
        if entity_hint == 'US_EASTERN' and us_dst_issues:
            reasons.append(f'检测到 {len(us_dst_issues)} 笔交易落入美东夏令时切换歧义/不存在时段，已暂停自动确认。')
        eff_cand = entity_hint if entity_hint else (best_c if best_n > 0 else None)
        return {
            'offset': offsets.get(eff_cand, fallback_offset) if eff_cand else fallback_offset,
            'iana': _iana_for_candidate(eff_cand, page_texts) or fallback_offset,
            'confidence': 'conflict' if (entity_hint == 'US_EASTERN' and us_dst_issues) else ('medium' if (entity_hint or best_n > 0) else 'unknown'),
            'source': 'dst_boundary' if (entity_hint == 'US_EASTERN' and us_dst_issues) else ('entity' if entity_hint else 'none'),
            'reasons': reasons,
            'auto_confirm': False,
            'explicit_tz': None,
            'entity_hint': entity_hint,
            'market_hours_hits': hits,
            'verifiable_trades': verifiable,
            'dst_issues': us_dst_issues if entity_hint == 'US_EASTERN' else [],
        }

    # No verifiable US/HK trade timestamps
    if entity_hint:
        return {
            'offset': offsets.get(entity_hint, fallback_offset),
            'iana': _iana_for_candidate(entity_hint, page_texts) or fallback_offset,
            'confidence': 'medium',
            'source': 'entity',
            'reasons': reasons,
            'auto_confirm': False,
            'explicit_tz': None,
            'entity_hint': entity_hint,
            'market_hours_hits': {},
            'verifiable_trades': 0,
            'dst_issues': [],
        }

    return {
        'offset': fallback_offset,
        'iana': fallback_offset,
        'confidence': 'unknown',
        'source': 'none',
        'reasons': ['未找到显式时区、主体区域或可校验的交易时段线索'],
        'auto_confirm': False,
        'explicit_tz': None,
        'entity_hint': None,
        'market_hours_hits': {},
        'verifiable_trades': 0,
        'dst_issues': [],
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
