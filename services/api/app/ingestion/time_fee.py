"""Shared canonical time, fee, amount, and symbol helpers for M1a ingestion & trade_import.

Core invariants:
- Explicit `Z` / `±HH:MM` timestamps are immutable absolute UTC instants.
- Date-only inputs NEVER fabricate `15:00:00` — they preserve `time_precision='date'`.
- Missing / blank fees stay `None` (`fee_missing=True`, `fee_source='missing'`), NEVER coerced to `0`.
- Explicit zero fees (`'0'`, `'0.00'`, `0`) stay `Decimal(0)` (`fee_missing=False`, `fee_source='raw'`).
- Asset codes preserve internal spaces (only leading/trailing whitespace trimmed!).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import re
from typing import Any
from zoneinfo import ZoneInfo

from ..statement_detector import has_explicit_tz_marker, resolve_naive_local_dt_in_tz

_DATE_ONLY_RE = re.compile(r'^\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?$')
_COMPACT_DATE_RE = re.compile(r'^\d{8}$')
_COMPACT_DT_RE = re.compile(r'^\d{14}$')


def preserve_raw_symbol(raw: Any) -> str:
    """Trim outer whitespace ONLY — never strip internal spaces from instrument codes."""
    if raw is None:
        return ''
    return str(raw).strip().upper()


def parse_decimal_opt(raw: Any) -> Decimal | None:
    """Parse finite Decimal preserving exact precision; blank/missing returns `None` (NEVER 0)."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    if isinstance(raw, (int, float)):
        try:
            d = Decimal(str(raw))
            return d if d.is_finite() else None
        except InvalidOperation:
            return None
    s = str(raw).strip()
    if not s or s.lower() in {'-', '--', '—', 'n/a', 'na', 'null', 'none'}:
        return None
    s = s.replace(',', '').replace('$', '').replace('¥', '').replace('￥', '').replace('€', '').replace('£', '').strip()
    if s.startswith('(') and s.endswith(')'):
        s = '-' + s[1:-1].strip()
    try:
        d = Decimal(s)
        return d if d.is_finite() else None
    except InvalidOperation:
        return None


def parse_canonical_fee(raw_fee: Any, *, source_if_present: str = 'raw') -> dict[str, Any]:
    """Distinguish missing fee (`None`, `fee_missing=True`) from explicit zero (`Decimal(0)`)."""
    d = parse_decimal_opt(raw_fee)
    if d is None:
        return {
            'fee': None,
            'fee_missing': True,
            'fee_source': 'missing',
            'raw_fee': '' if raw_fee is None else str(raw_fee).strip(),
        }
    return {
        'fee': abs(d),
        'fee_missing': False,
        'fee_source': source_if_present,
        'raw_fee': str(raw_fee).strip(),
    }


def _normalize_date_text(s: str) -> str:
    t = s.replace('年', '-').replace('月', '-').replace('日', '').replace('/', '-').strip()
    parts = t.split('-')
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return f'{int(parts[0]):04d}-{int(parts[1]):02d}-{int(parts[2]):02d}'
    return t


def parse_canonical_timestamp(
    raw_dt: Any,
    *,
    raw_date: Any = None,
    raw_clock: Any = None,
    tz_spec: str | None = None,
) -> dict[str, Any]:
    """Parse timestamps without fabricating `15:00` for date-only inputs or altering explicit offsets.

    Returns dict with:
      - `raw_occurred_at`: exact text representation
      - `has_explicit_tz`: bool
      - `raw_local_dt`: wall-clock string ONLY when naive datetime without explicit tz
      - `time_precision`: `'datetime' | 'date' | 'unknown'`
      - `occurred_at_utc`: timezone-aware UTC `datetime` or `None`
      - `date_value`: `YYYY-MM-DD` when `time_precision == 'date'` (or `None`)
      - `dst_issue`: `'ambiguous' | 'nonexistent' | 'invalid' | None`
    """
    # Handle Excel native date/datetime objects cleanly
    if isinstance(raw_dt, datetime):
        if raw_dt.tzinfo is not None:
            raw_txt = raw_dt.isoformat()
            return {
                'raw_occurred_at': raw_txt,
                'has_explicit_tz': True,
                'raw_local_dt': '',
                'time_precision': 'datetime',
                'occurred_at_utc': raw_dt.astimezone(timezone.utc),
                'date_value': None,
                'dst_issue': None,
            }
        raw_local = raw_dt.replace(microsecond=0).isoformat()
        resolved_iso, dst_err = resolve_naive_local_dt_in_tz(raw_local, tz_spec) if tz_spec else (None, None)
        return {
            'raw_occurred_at': raw_local,
            'has_explicit_tz': False,
            'raw_local_dt': raw_local,
            'time_precision': 'datetime',
            'occurred_at_utc': datetime.fromisoformat(resolved_iso).astimezone(timezone.utc) if resolved_iso else None,
            'date_value': None,
            'dst_issue': dst_err,
        }

    if isinstance(raw_dt, date) and not isinstance(raw_dt, datetime):
        clock_s = str(raw_clock or '').strip()
        if clock_s:
            return parse_canonical_timestamp(f'{raw_dt.isoformat()}T{clock_s}', tz_spec=tz_spec)
        ds = raw_dt.isoformat()
        return {
            'raw_occurred_at': ds,
            'has_explicit_tz': False,
            'raw_local_dt': '',
            'time_precision': 'date',
            'occurred_at_utc': None,
            'date_value': ds,
            'dst_issue': None,
        }

    # Combine raw_dt / raw_date / raw_clock into text
    dt_s = '' if raw_dt is None else (raw_dt.isoformat() if isinstance(raw_dt, (date, datetime)) else str(raw_dt).strip())
    date_s = '' if raw_date is None else (raw_date.isoformat() if isinstance(raw_date, (date, datetime)) else str(raw_date).strip())
    clock_s = '' if raw_clock is None else (raw_clock.isoformat() if hasattr(raw_clock, 'isoformat') else str(raw_clock).strip())
    if dt_s:
        combined = f'{dt_s} {clock_s}'.strip() if (clock_s and len(dt_s) <= 10) else dt_s
    elif date_s:
        combined = f'{date_s} {clock_s}'.strip() if clock_s else date_s
    else:
        return {
            'raw_occurred_at': '',
            'has_explicit_tz': False,
            'raw_local_dt': '',
            'time_precision': 'unknown',
            'occurred_at_utc': None,
            'date_value': None,
            'dst_issue': None,
        }

    # Unix epoch seconds / milliseconds
    if re.fullmatch(r'\d+(\.\d+)?', combined):
        if _COMPACT_DATE_RE.fullmatch(combined):
            try:
                d = datetime.strptime(combined, '%Y%m%d').date()
                return {
                    'raw_occurred_at': combined,
                    'has_explicit_tz': False,
                    'raw_local_dt': '',
                    'time_precision': 'date',
                    'occurred_at_utc': None,
                    'date_value': d.isoformat(),
                    'dst_issue': None,
                }
            except ValueError:
                pass
        elif _COMPACT_DT_RE.fullmatch(combined):
            try:
                dt_obj = datetime.strptime(combined, '%Y%m%d%H%M%S')
                raw_local = dt_obj.isoformat()
                resolved_iso, dst_err = resolve_naive_local_dt_in_tz(raw_local, tz_spec) if tz_spec else (None, None)
                return {
                    'raw_occurred_at': combined,
                    'has_explicit_tz': False,
                    'raw_local_dt': raw_local,
                    'time_precision': 'datetime',
                    'occurred_at_utc': datetime.fromisoformat(resolved_iso).astimezone(timezone.utc) if resolved_iso else None,
                    'date_value': None,
                    'dst_issue': dst_err,
                }
            except ValueError:
                pass
        num = float(combined)
        if num > 1_000_000_000_000:
            utc_dt = datetime.fromtimestamp(num / 1000.0, tz=timezone.utc)
            return {
                'raw_occurred_at': combined,
                'has_explicit_tz': True,
                'raw_local_dt': '',
                'time_precision': 'datetime',
                'occurred_at_utc': utc_dt,
                'date_value': None,
                'dst_issue': None,
            }
        if num > 1_000_000_000:
            utc_dt = datetime.fromtimestamp(num, tz=timezone.utc)
            return {
                'raw_occurred_at': combined,
                'has_explicit_tz': True,
                'raw_local_dt': '',
                'time_precision': 'datetime',
                'occurred_at_utc': utc_dt,
                'date_value': None,
                'dst_issue': None,
            }
        if 20000 <= num <= 80000:
            base = datetime(1899, 12, 30)
            dt_obj = base + timedelta(days=num)
            if abs(num - int(num)) < 1e-9:
                ds = dt_obj.date().isoformat()
                return {
                    'raw_occurred_at': combined,
                    'has_explicit_tz': False,
                    'raw_local_dt': '',
                    'time_precision': 'date',
                    'occurred_at_utc': None,
                    'date_value': ds,
                    'dst_issue': None,
                }
            raw_local = dt_obj.replace(microsecond=0).isoformat()
            resolved_iso, dst_err = resolve_naive_local_dt_in_tz(raw_local, tz_spec) if tz_spec else (None, None)
            return {
                'raw_occurred_at': combined,
                'has_explicit_tz': False,
                'raw_local_dt': raw_local,
                'time_precision': 'datetime',
                'occurred_at_utc': datetime.fromisoformat(resolved_iso).astimezone(timezone.utc) if resolved_iso else None,
                'date_value': None,
                'dst_issue': dst_err,
            }

    # Date-only string check (NEVER fabricate 15:00!)
    if _DATE_ONLY_RE.fullmatch(combined):
        norm_d = _normalize_date_text(combined)
        try:
            d = date.fromisoformat(norm_d)
            return {
                'raw_occurred_at': combined,
                'has_explicit_tz': False,
                'raw_local_dt': '',
                'time_precision': 'date',
                'occurred_at_utc': None,
                'date_value': d.isoformat(),
                'dst_issue': None,
            }
        except ValueError:
            pass

    # Explicit timezone marker (Z or ±HH:MM / ±HHMM): immutable absolute instant!
    # Normalize IBKR comma-separated wall-clock (`2026-07-08, 10:10:00`) ONLY for parsing;
    # `raw_occurred_at` always preserves `combined` verbatim!
    iso_cand = re.sub(r'(\d{4}[-/]\d{1,2}[-/]\d{1,2})\s*,\s*(\d{1,2}:\d{2})', r'\1 \2', combined)
    iso_cand = iso_cand.replace('年', '-').replace('月', '-').replace('日', ' ').replace('/', '-')
    iso_cand = re.sub(r'\s+', ' ', iso_cand).strip()
    if has_explicit_tz_marker(iso_cand):
        try:
            parsed = datetime.fromisoformat(iso_cand.replace('Z', '+00:00').replace('z', '+00:00').replace(' ', 'T', 1))
            if parsed.tzinfo is not None:
                return {
                    'raw_occurred_at': combined,
                    'has_explicit_tz': True,
                    'raw_local_dt': '',
                    'time_precision': 'datetime',
                    'occurred_at_utc': parsed.astimezone(timezone.utc),
                    'date_value': None,
                    'dst_issue': None,
                }
        except ValueError:
            pass

    # Explicit abbreviated TZ tokens like EST/EDT/UTC/GMT at end
    eff_tz = tz_spec
    text_clean = iso_cand
    if re.search(r'\b(EST|EDT)\b$', text_clean, re.IGNORECASE):
        m_abbr = re.search(r'\b(EST|EDT)\b$', text_clean, re.IGNORECASE)
        assert m_abbr is not None
        abbr = m_abbr.group(1).upper()
        off = '-05:00' if abbr == 'EST' else '-04:00'
        stripped = re.sub(r'\s*\b(EST|EDT)\b$', '', text_clean, flags=re.IGNORECASE).strip()
        try:
            naive = datetime.fromisoformat(stripped.replace(' ', 'T', 1))
            resolved_iso, dst_err = resolve_naive_local_dt_in_tz(naive.isoformat(), off)
            if resolved_iso:
                return {
                    'raw_occurred_at': combined,
                    'has_explicit_tz': True,
                    'raw_local_dt': '',
                    'time_precision': 'datetime',
                    'occurred_at_utc': datetime.fromisoformat(resolved_iso).astimezone(timezone.utc),
                    'date_value': None,
                    'dst_issue': dst_err,
                }
        except ValueError:
            pass
    elif re.search(r'\b(UTC|GMT)\b$', text_clean, re.IGNORECASE):
        stripped = re.sub(r'\s*\b(UTC|GMT)\b$', '', text_clean, flags=re.IGNORECASE).strip()
        try:
            naive = datetime.fromisoformat(stripped.replace(' ', 'T', 1))
            return {
                'raw_occurred_at': combined,
                'has_explicit_tz': True,
                'raw_local_dt': '',
                'time_precision': 'datetime',
                'occurred_at_utc': naive.replace(tzinfo=timezone.utc),
                'date_value': None,
                'dst_issue': None,
            }
        except ValueError:
            pass

    # Naive wall-clock datetime: normalize format and optionally resolve with explicit tz_spec
    naive_norm = text_clean.replace(' ', 'T', 1)
    # Pad single-digit month/day if present
    m_ymd = re.match(r'^(\d{4})-(\d{1,2})-(\d{1,2})(T.+)$', naive_norm)
    if m_ymd:
        naive_norm = f'{int(m_ymd.group(1)):04d}-{int(m_ymd.group(2)):02d}-{int(m_ymd.group(3)):02d}{m_ymd.group(4)}'
    try:
        dt_naive = datetime.fromisoformat(naive_norm)
    except ValueError:
        return {
            'raw_occurred_at': combined,
            'has_explicit_tz': False,
            'raw_local_dt': '',
            'time_precision': 'unknown',
            'occurred_at_utc': None,
            'date_value': None,
            'dst_issue': 'invalid',
        }
    raw_local_str = dt_naive.isoformat()
    resolved_iso = None
    dst_err = None
    if eff_tz:
        resolved_iso, dst_err = resolve_naive_local_dt_in_tz(raw_local_str, eff_tz)
    return {
        'raw_occurred_at': combined,
        'has_explicit_tz': False,
        'raw_local_dt': raw_local_str,
        'time_precision': 'datetime',
        'occurred_at_utc': datetime.fromisoformat(resolved_iso).astimezone(timezone.utc) if resolved_iso else None,
        'date_value': None,
        'dst_issue': dst_err,
    }


def tz_label_from_spec(tz_spec: str | None) -> ZoneInfo | None:
    if not tz_spec:
        return None
    try:
        return ZoneInfo(tz_spec)
    except Exception:
        return None
