"""B1 Read-only, consistent-snapshot, owner-isolated content-level v3 parity engine.

Guarantees:
- Never writes, repairs, or backfills any data.
- `run_readonly_v3_parity(engine, ...)` runs strictly inside a PostgreSQL
  `REPEATABLE READ READ ONLY` transaction (verified via `SHOW transaction_read_only`).
- `verify_v3_parity(session, ...)` stays backward compatible with existing callers
  and `POST /api/system/v3-sync` uncommitted transaction checks.
- Row-by-row business-key comparison across ALL A4.1-A4.6 domains:
  ledger_events, pos_actions, dca_plans, dca_executions, position_baselines,
  cash_balances, fund_proxy_mappings, fx_snapshots (+ fx_rates),
  portfolio_curve_days, portfolio_curve_points, asset_curve_points,
  daily_pnl (+ daily_pnl_assets), backup_records, job_runs.
- Decimal precision normalization while strictly distinguishing `None` (missing) from `0` (zero).
- Detects missing, extra, equal-sum offsetting mutations, cross-day swaps, empty dict wipes,
  FX rate changes, version/seq mismatches, and missing-table / query exceptions.
- Three-state result: `'pass' | 'diff' | 'unverified'` — missing tables, exceptions,
  skipped domains, or unaligned versions can NEVER report `'pass'` (`ok=True`).
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session as SqlSession

from . import valuation_core as vc
from .db import Account, Event, Job, ManualSnapshot, Setting, now
from .v3_models import (
    AssetCurvePointRow,
    BackupRecordRow,
    CashBalanceRow,
    DailyPnlAssetRow,
    DailyPnlRow,
    DcaExecutionRow,
    DcaPlanRow,
    FundProxyMappingRow,
    FxRateRow,
    FxSnapshotRow,
    JobRunRow,
    PortfolioCurveDayRow,
    PortfolioCurvePointRow,
    PositionBaselineRow,
    TransactionLegRow,
    TransactionRow,
)

MAX_SAMPLES_PER_DOMAIN = 20
MAX_TOTAL_DIFFS = 100

UNSUPPORTED_FIELDS: dict[str, list[str]] = {
    'portfolio_curve_points': [
        'cashflow / cost / valuation_mode 仅保留在旧文档或 by_currency 聚合内，尚无独立规范列',
    ],
    'asset_curve_points': [
        '逐点 quote_source / quantity / cashflow / cost 尚无独立规范列',
    ],
    'transactions': [
        'legacy pos_actions 无原生的 reversal_of 外键链',
    ],
    'job_runs': [
        'legacy jobs 仅保留最新 attempts 与状态，不保存历史 attempt 起止时间戳与 error_summary',
    ],
    'daily_pnl': [
        'valuation_mode 与缺失标记仅保留在 payload JSON 内，尚无独立规范列',
    ],
}


_STRICT_ISO_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def parse_strict_iso_date(val: Any) -> date:
    """Strictly parse `YYYY-MM-DD` (rejects compact `20261220`, ISO week `2026-W51-7`, etc.)."""
    s = str(val or '').strip()
    if not _STRICT_ISO_DATE_RE.fullmatch(s):
        raise ValueError(f'非法日期格式：{val}（须严格为 YYYY-MM-DD）')
    return date.fromisoformat(s)


def _det_id(prefix: str, raw: str, length: int = 28) -> str:
    return f'{prefix}_{hashlib.sha256(raw.encode("utf-8")).hexdigest()[:length]}'


def _fx_snapshot_id(fx_obj: dict[str, Any]) -> str:
    canon = json.dumps(fx_obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return 'fx_' + hashlib.sha256(canon.encode('utf-8')).hexdigest()[:16]


def _norm_dec(val: Decimal) -> Decimal:
    return Decimal(0) if val == 0 else val.normalize()


def _fmt_dec(val: Decimal) -> str:
    return '0' if val == 0 else format(val.normalize(), 'f')


def _to_dec_opt(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, Decimal):
        return None if not val.is_finite() else _norm_dec(val)
    if isinstance(val, (int, float)):
        try:
            d = Decimal(str(val))
            return None if not d.is_finite() else _norm_dec(d)
        except InvalidOperation:
            return None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            d = Decimal(s)
            return None if not d.is_finite() else _norm_dec(d)
        except InvalidOperation:
            return None
    return None


def _fmt_val(val: Any) -> Any:
    if isinstance(val, Decimal):
        return _fmt_dec(val)
    if isinstance(val, datetime):
        return val.astimezone(timezone.utc).isoformat() if val.tzinfo else val.isoformat()
    if isinstance(val, date):
        return val.isoformat()
    return val


def _dt_utc_key(dt: Any) -> str | None:
    if dt is None:
        return None
    if isinstance(dt, str):
        dt = vc.parse_iso_bj(dt)
    if not isinstance(dt, datetime):
        return None
    if dt.tzinfo is None:
        return dt.isoformat()
    return dt.astimezone(timezone.utc).replace(microsecond=dt.microsecond).isoformat()


def _dec_equal_opt(a: Any, b: Any) -> tuple[bool, Decimal | None]:
    """Compare two optional decimals strictly distinguishing `None` (missing) from `0` (zero)."""
    da = _to_dec_opt(a)
    db = _to_dec_opt(b)
    if da is None and db is None:
        return True, None
    if (da is None) != (db is None):
        return False, None
    assert da is not None and db is not None
    if da == db:
        return True, None
    return False, _norm_dec(db - da)


# Only fields with explicit amount / quantity / rate / price / PnL semantics coerce numeric strings via Decimal.
# String identifiers (symbol, code, fund_code, account_id, external_ref, order_id, etc.) ALWAYS preserve raw text!
_NUMERIC_PAYLOAD_KEYS: frozenset[str] = frozenset({
    'amount', 'quantity', 'qty', 'price', 'unit_price', 'fee', 'tax', 'cost',
    'value', 'val', 'market_value', 'pnl', 'net_pnl', 'opening_total', 'closing_total',
    'net_flow', 'cash_delta', 'cash_change', 'gross_amount', 'net_amount',
    'confirmed_quantity', 'confirmed_price', 'confirmed_amount', 'ratio',
    'close_val', 'open_val', 'prev_close', 'avg_cost', 'total', 'total_value',
    'realized_pnl', 'unrealized_pnl', 'dividend', 'interest', 'commission',
    'principal', 'balance', 'settled_amount', 'fx_rate', 'rate', 'weight',
    'nav', 'estimate_nav', 'shares', 'units', 'cash', 'cashflow', 'inflow', 'outflow',
    'total_fee', 'fees', 'market_val', 'holding_value', 'profit', 'return_amount',
    'cumulative_pnl', 'day_pnl', 'today_pnl', 'base_cost', 'cost_basis',
})


def _diff_json_value(a: Any, b: Any, path: str = '', *, _field_name: str | None = None) -> list[tuple[str, Any, Any, str | None]]:
    """Deep structural comparison that preserves None vs 0 and keeps string identifiers verbatim."""
    out: list[tuple[str, Any, Any, str | None]] = []
    if a is None or b is None:
        if a is None and b is None:
            return out
        return [(path or '<root>', _fmt_val(a), _fmt_val(b), None)]
    if isinstance(a, bool) or isinstance(b, bool):
        if type(a) is not type(b) or a != b:
            return [(path or '<root>', a, b, None)]
        return out
    if isinstance(a, dict) and isinstance(b, dict):
        all_keys = sorted(set(a.keys()) | set(b.keys()), key=str)
        for k in all_keys:
            sub_path = f'{path}.{k}' if path else str(k)
            if k not in a:
                out.append((sub_path, '<missing>', _fmt_val(b[k]), None))
            elif k not in b:
                out.append((sub_path, _fmt_val(a[k]), '<missing>', None))
            else:
                out.extend(_diff_json_value(a[k], b[k], sub_path, _field_name=str(k).lower()))
        return out
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out.append((f'{path}.length' if path else 'length', len(a), len(b), str(len(b) - len(a))))
        for idx, (ea, eb) in enumerate(zip(a, b)):
            out.extend(_diff_json_value(ea, eb, f'{path}[{idx}]'))
        return out
    allow_str_dec = bool(_field_name and _field_name in _NUMERIC_PAYLOAD_KEYS)
    is_num_a = isinstance(a, (int, float, Decimal))
    is_num_b = isinstance(b, (int, float, Decimal))
    if (is_num_a and is_num_b) or (allow_str_dec and (is_num_a or isinstance(a, str)) and (is_num_b or isinstance(b, str))):
        da = _to_dec_opt(a)
        db = _to_dec_opt(b)
        if da is not None and db is not None:
            if da != db:
                return [(path or '<root>', _fmt_dec(da), _fmt_dec(db), _fmt_dec(db - da))]
            return out
    if type(a) is not type(b) or str(a) != str(b):
        return [(path or '<root>', _fmt_val(a), _fmt_val(b), None)]
    return out


def _is_undefined_table_error(exc: BaseException) -> bool:
    orig = getattr(exc, 'orig', None)
    if orig is not None and type(orig).__name__ == 'UndefinedTable':
        return True
    msg = str(exc).lower()
    return 'undefinedtable' in msg or 'does not exist' in msg


def _is_dec_token(val: Any) -> bool:
    return isinstance(val, dict) and set(val.keys()) == {'__v3_dec__'}


def _is_escaped_dict(val: Any) -> bool:
    return isinstance(val, dict) and set(val.keys()) == {'__v3_dict__'}


def _is_nonfinite_token(val: Any) -> bool:
    return isinstance(val, dict) and set(val.keys()) == {'__v3_nonfinite__'}


def _canon_json_for_digest(obj: Any, *, field_name: str | None = None) -> Any:
    """Canonicalize JSON values ONCE for deterministic SHA-256 hashing.

    - Preserves `None` vs `0` and `bool` vs `int`.
    - Normalizes actual numeric types (`Decimal`, `int`, `float`) via Decimal.
    - Normalizes numeric `str` values ONLY for explicit amount/numeric field names so
      string identifiers like stock code `'000001'` vs `'1'` always preserve raw text.
    - Escapes user dicts that collide with internal marker keys.
    """
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, dict):
        norm_dict = {
            str(k): _canon_json_for_digest(v, field_name=str(k).lower())
            for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))
        }
        if set(norm_dict.keys()) in ({'__v3_dec__'}, {'__v3_dict__'}, {'__v3_nonfinite__'}):
            return {'__v3_dict__': norm_dict}
        return norm_dict
    if isinstance(obj, list):
        return [_canon_json_for_digest(x) for x in obj]
    if isinstance(obj, Decimal):
        return {'__v3_dec__': _fmt_dec(obj)} if obj.is_finite() else {'__v3_nonfinite__': str(obj)}
    if isinstance(obj, (int, float)):
        d = _to_dec_opt(obj)
        return {'__v3_dec__': _fmt_dec(d)} if d is not None else {'__v3_nonfinite__': str(obj)}
    if isinstance(obj, str):
        if field_name and field_name in _NUMERIC_PAYLOAD_KEYS:
            d = _to_dec_opt(obj)
            if d is not None:
                return {'__v3_dec__': _fmt_dec(d)}
        return obj
    return str(obj)


def _payload_digest(obj: Any) -> str:
    norm = _canon_json_for_digest(obj if obj is not None else {})
    raw = json.dumps(norm, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return 'sha256:' + hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]


def _walk_norm_diff_paths(na: Any, nb: Any, prefix: str, limit: int) -> list[str]:
    """Recurse over ALREADY-canonicalized values (never re-normalizing!) and return ONLY field paths."""
    if limit <= 0 or na == nb:
        return []
    if _is_dec_token(na) or _is_dec_token(nb) or _is_nonfinite_token(na) or _is_nonfinite_token(nb):
        return [prefix or '<root>']
    is_dict_a = isinstance(na, dict)
    is_dict_b = isinstance(nb, dict)
    if is_dict_a and is_dict_b:
        da = na['__v3_dict__'] if _is_escaped_dict(na) else na
        db = nb['__v3_dict__'] if _is_escaped_dict(nb) else nb
        out: list[str] = []
        for k in sorted(set(da.keys()) | set(db.keys())):
            if len(out) >= limit:
                break
            p = f'{prefix}.{k}' if prefix else k
            if k not in da or k not in db:
                out.append(p)
            elif da[k] != db[k]:
                sub = _walk_norm_diff_paths(da[k], db[k], p, limit - len(out))
                out.extend(sub if sub else [p])
        return out
    if isinstance(na, list) and isinstance(nb, list):
        out = []
        if len(na) != len(nb):
            out.append(f'{prefix}.length' if prefix else 'length')
        for idx, (ea, eb) in enumerate(zip(na, nb)):
            if len(out) >= limit:
                break
            if ea != eb:
                p = f'{prefix}[{idx}]'
                sub = _walk_norm_diff_paths(ea, eb, p, limit - len(out))
                out.extend(sub if sub else [p])
        return out
    return [prefix or '<root>']


def _payload_diff_paths(a: Any, b: Any, prefix: str = '', limit: int = 8) -> list[str]:
    """Return ONLY differing key paths (never raw sensitive values!) for concise safe diagnostics.

    Normalizes `a` and `b` strictly ONCE before recursing so numeric values can never trigger recursion.
    """
    na = _canon_json_for_digest(a if a is not None else {})
    nb = _canon_json_for_digest(b if b is not None else {})
    return _walk_norm_diff_paths(na, nb, prefix, limit)


def _cmp_payload(col: '_ParityCollector', domain: str, key: Any, field: str, legacy_obj: Any, v3_obj: Any) -> None:
    """Compare dual-written JSON payload by canonical digest; leak ONLY field paths + digests."""
    da = _payload_digest(legacy_obj)
    db = _payload_digest(v3_obj)
    if da != db:
        paths = _payload_diff_paths(legacy_obj, v3_obj)
        col.add_diff(
            domain,
            check=f'{domain}_payload_mismatch',
            kind='field_mismatch',
            key=key,
            field=f'{field} [{", ".join(paths)}]' if paths else field,
            legacy=da,
            v3=db,
        )


def _digest_obj(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, default=_fmt_val, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]


class _ParityCollector:
    def __init__(self, *, max_per_domain: int = MAX_SAMPLES_PER_DOMAIN, max_total: int = MAX_TOTAL_DIFFS) -> None:
        self.max_per_domain = max_per_domain
        self.max_total = max_total
        self.diffs: list[dict[str, Any]] = []
        self.total_diff_count = 0
        self.truncated_diff_count = 0
        self.domains: dict[str, dict[str, Any]] = {}

    def ensure_domain(self, domain: str) -> dict[str, Any]:
        if domain not in self.domains:
            self.domains[domain] = {
                'status': 'pass',
                'checked': 0,
                'diff_count': 0,
                'unverified_reason': None,
                'unsupported_fields': UNSUPPORTED_FIELDS.get(domain, []),
            }
        return self.domains[domain]

    def add_checked(self, domain: str, n: int) -> None:
        self.ensure_domain(domain)['checked'] += int(n)

    def add_diff(
        self,
        domain: str,
        *,
        check: str,
        kind: str,
        key: Any,
        field: str = '',
        legacy: Any = None,
        v3: Any = None,
        delta: Any = None,
    ) -> None:
        d = self.ensure_domain(domain)
        d['status'] = 'diff'
        d['diff_count'] += 1
        self.total_diff_count += 1
        if len([x for x in self.diffs if x.get('domain') == domain]) >= self.max_per_domain or len(self.diffs) >= self.max_total:
            self.truncated_diff_count += 1
            return
        entry: dict[str, Any] = {
            'check': check,
            'domain': domain,
            'kind': kind,
            'key': key,
            'legacy': _fmt_val(legacy),
            'v3': _fmt_val(v3),
        }
        if field:
            entry['field'] = field
        if delta is not None:
            entry['delta'] = _fmt_val(delta)
        self.diffs.append(entry)

    def mark_unverified(self, domain: str, reason: str, *, kind: str = 'error') -> None:
        d = self.ensure_domain(domain)
        if d['status'] != 'diff':
            d['status'] = 'unverified'
        d['unverified_reason'] = reason
        # Surface in diffs only if table/error prevented verification
        self.diffs.append({
            'check': f'{domain}_{kind}',
            'domain': domain,
            'kind': kind,
            'key': domain,
            'legacy': None,
            'v3': None,
            'reason': reason,
        })

    def cmp_field(
        self,
        domain: str,
        key: Any,
        field: str,
        legacy: Any,
        v3: Any,
        *,
        is_decimal: bool = False,
        is_datetime: bool = False,
        check_prefix: str | None = None,
    ) -> None:
        prefix = check_prefix or f'{domain}_field_mismatch'
        if is_decimal:
            ok, delta = _dec_equal_opt(legacy, v3)
            if not ok:
                self.add_diff(
                    domain,
                    check=prefix,
                    kind='field_mismatch',
                    key=key,
                    field=field,
                    legacy=_to_dec_opt(legacy),
                    v3=_to_dec_opt(v3),
                    delta=delta,
                )
            return
        if is_datetime:
            la = _dt_utc_key(legacy)
            vb = _dt_utc_key(v3)
            if la != vb:
                self.add_diff(domain, check=prefix, kind='field_mismatch', key=key, field=field, legacy=la, v3=vb)
            return
        if legacy != v3:
            self.add_diff(domain, check=prefix, kind='field_mismatch', key=key, field=field, legacy=legacy, v3=v3)


def _run_domain(session, col: _ParityCollector, domain: str, fn) -> None:
    col.ensure_domain(domain)
    try:
        if hasattr(session, 'begin_nested'):
            with session.begin_nested():
                fn()
        else:
            fn()
    except ProgrammingError as exc:
        kind = 'missing_table' if _is_undefined_table_error(exc) else 'error'
        col.mark_unverified(domain, f'{type(exc).__name__}: {str(exc)[:200]}', kind=kind)
    except Exception as exc:
        col.mark_unverified(domain, f'{type(exc).__name__}: {str(exc)[:200]}', kind='error')


def verify_v3_parity(
    session,
    *,
    owner_filter: str | None = None,
    target_dates: set[str] | list[str] | None = None,
    scope: str = 'full',
    backups_dir: Path | None = None,
    read_only_verified: bool = False,
) -> dict[str, Any]:
    """Read-only, owner-isolated, row-by-row content parity verification across A4.1-A4.6."""
    allowed_scopes = {'full', 'incremental', 'close_day'}
    req_scope = str(scope or 'full').strip().lower()
    if req_scope not in allowed_scopes:
        return {
            'ok': False,
            'status': 'unverified',
            'scope': req_scope,
            'target_dates': None,
            'checked_at': now().isoformat(),
            'read_only_verified': bool(read_only_verified),
            'total_diff_count': 0,
            'truncated_diff_count': 0,
            'unverified_domains': ['scope'],
            'unsupported_fields': UNSUPPORTED_FIELDS,
            'domains': {'scope': {'status': 'unverified', 'checked': 0, 'diff_count': 0, 'unverified_reason': f'非法对账范围 scope={req_scope!r}，仅支持 full/incremental/close_day', 'unsupported_fields': []}},
            'digest_summary': {},
            'diffs': [{'check': 'invalid_scope', 'domain': 'scope', 'kind': 'error', 'key': 'scope', 'legacy': sorted(allowed_scopes), 'v3': req_scope, 'reason': '非法 scope'}],
            'counts': {},
            'daily_pnl_sum_by_currency': {},
            'active_events_qty_by_currency': {},
            'active_events_fee_by_currency': {},
        }

    eff_scope = req_scope
    if target_dates is not None and eff_scope == 'full':
        eff_scope = 'incremental'

    date_filter_strs: set[str] | None = None
    date_filter_objs: set[date] | None = None
    if eff_scope in {'incremental', 'close_day'}:
        raw_dates = [str(d).strip() for d in (target_dates or []) if d is not None and str(d).strip()]
        bad_dates: list[str] = []
        parsed_dates: set[date] = set()
        valid_strs: set[str] = set()
        for ds in raw_dates:
            try:
                parsed_dates.add(parse_strict_iso_date(ds))
                valid_strs.add(ds)
            except ValueError:
                bad_dates.append(ds)
        if not raw_dates or bad_dates:
            reason = (
                f'范围 {eff_scope} 缺少有效的 target_dates'
                if not raw_dates
                else f'存在非法日期：{", ".join(bad_dates)}'
            )
            return {
                'ok': False,
                'status': 'unverified',
                'scope': eff_scope,
                'target_dates': sorted(raw_dates) if raw_dates else [],
                'checked_at': now().isoformat(),
                'read_only_verified': bool(read_only_verified),
                'total_diff_count': 0,
                'truncated_diff_count': 0,
                'unverified_domains': ['target_dates'],
                'unsupported_fields': UNSUPPORTED_FIELDS,
                'domains': {'target_dates': {'status': 'unverified', 'checked': 0, 'diff_count': 0, 'unverified_reason': reason, 'unsupported_fields': []}},
                'digest_summary': {},
                'diffs': [{'check': 'invalid_target_dates', 'domain': 'target_dates', 'kind': 'error', 'key': 'target_dates', 'legacy': 'YYYY-MM-DD', 'v3': raw_dates, 'reason': reason}],
                'counts': {},
                'daily_pnl_sum_by_currency': {},
                'active_events_qty_by_currency': {},
                'active_events_fee_by_currency': {},
            }
        date_filter_strs = valid_strs
        date_filter_objs = parsed_dates

    eff_backups_dir = backups_dir

    col = _ParityCollector()
    counts: dict[str, int] = {
        'events': 0,
        'transactions_ledger': 0,
        'transactions_actions': 0,
        'position_baselines': 0,
        'cash_balances': 0,
        'dca_plans': 0,
        'dca_executions': 0,
        'fund_proxy_mappings': 0,
        'fx_snapshots': 0,
        'fx_rates': 0,
        'portfolio_curve_days': 0,
        'portfolio_curve_points': 0,
        'asset_curve_points': 0,
        'daily_pnl': 0,
        'daily_pnl_assets': 0,
        'backup_records': 0,
        'job_runs': 0,
    }
    daily_pnl_sum_by_cur: dict[str, Decimal] = {}
    active_ev_qty_by_cur: dict[str, Decimal] = {}
    active_ev_fee_by_cur: dict[str, Decimal] = {}
    digest_summary: dict[str, dict[str, str]] = {'main_curve': {}, 'asset_curve': {}, 'daily_pnl': {}}

    # SQL-scoped settings & accounts lookup inside the same consistent snapshot (NEVER load full table on incremental!)
    acct_q = select(Account)
    if owner_filter:
        acct_q = acct_q.where(Account.owner_id == owner_filter)
    accounts_map: dict[str, Account] = {a.id: a for a in session.scalars(acct_q)}

    setting_q = select(Setting)
    if eff_scope == 'incremental' and date_filter_strs:
        clauses = []
        if owner_filter:
            for ds in sorted(date_filter_strs):
                clauses.append(Setting.key == f'portfolio_live:{owner_filter}:{ds}')
                clauses.append(Setting.key == f'livepnl_assets:{owner_filter}:{ds}')
                clauses.append(Setting.key.like(f'pnlcal:{owner_filter}:%:{ds}'))
        else:
            for ds in sorted(date_filter_strs):
                clauses.append(Setting.key.like(f'portfolio_live:%:{ds}'))
                clauses.append(Setting.key.like(f'livepnl_assets:%:{ds}'))
                clauses.append(Setting.key.like(f'pnlcal:%:{ds}'))
        setting_q = setting_q.where(or_(*clauses))
    elif eff_scope == 'close_day' and date_filter_strs:
        clauses = []
        if owner_filter:
            for prefix in ('portfolio_cash:', 'pos_actions:', 'dca_plans:', 'dca_execs:', 'fund_proxy:'):
                clauses.append(Setting.key == f'{prefix}{owner_filter}')
            for ds in sorted(date_filter_strs):
                clauses.append(Setting.key == f'portfolio_live:{owner_filter}:{ds}')
                clauses.append(Setting.key == f'livepnl_assets:{owner_filter}:{ds}')
                clauses.append(Setting.key.like(f'pnlcal:{owner_filter}:%:{ds}'))
        else:
            for prefix in ('portfolio_cash:%', 'pos_actions:%', 'dca_plans:%', 'dca_execs:%', 'fund_proxy:%'):
                clauses.append(Setting.key.like(prefix))
            for ds in sorted(date_filter_strs):
                clauses.append(Setting.key.like(f'portfolio_live:%:{ds}'))
                clauses.append(Setting.key.like(f'livepnl_assets:%:{ds}'))
                clauses.append(Setting.key.like(f'pnlcal:%:{ds}'))
        setting_q = setting_q.where(or_(*clauses))
    elif owner_filter:
        clauses = [
            Setting.key == f'portfolio_cash:{owner_filter}',
            Setting.key == f'pos_actions:{owner_filter}',
            Setting.key == f'dca_plans:{owner_filter}',
            Setting.key == f'dca_execs:{owner_filter}',
            Setting.key == f'fund_proxy:{owner_filter}',
            Setting.key == 'fx_rates_cache',
            Setting.key.like('fx_hist:%'),
            Setting.key.like(f'portfolio_live:{owner_filter}:%'),
            Setting.key.like(f'livepnl_assets:{owner_filter}:%'),
            Setting.key.like(f'pnlcal:{owner_filter}:%'),
        ]
        setting_q = setting_q.where(or_(*clauses))
    else:
        setting_q = setting_q.where(
            or_(
                Setting.key.like('portfolio_cash:%'),
                Setting.key.like('pos_actions:%'),
                Setting.key.like('dca_plans:%'),
                Setting.key.like('dca_execs:%'),
                Setting.key.like('fund_proxy:%'),
                Setting.key == 'fx_rates_cache',
                Setting.key.like('fx_hist:%'),
                Setting.key.like('portfolio_live:%'),
                Setting.key.like('livepnl_assets:%'),
                Setting.key.like('pnlcal:%'),
            )
        )
    all_settings = list(session.scalars(setting_q))

    legacy_cash: dict[tuple[str, str], Any] = {}
    legacy_pa_by_owner: dict[str, list[dict[str, Any]]] = {}
    legacy_dp_by_owner: dict[str, list[dict[str, Any]]] = {}
    legacy_de_by_owner: dict[str, list[dict[str, Any]]] = {}
    legacy_fp_by_owner: dict[str, dict[str, dict[str, Any]]] = {}
    legacy_pl_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    legacy_la_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    legacy_cal_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    legacy_fx_refs: dict[str, dict[str, Any]] = {}

    def _register_fx(fx_obj: Any) -> str | None:
        if not isinstance(fx_obj, dict):
            return None
        rates = fx_obj.get('rates')
        if not isinstance(rates, dict) or not rates:
            return None
        as_of = str(fx_obj.get('as_of_date') or fx_obj.get('fx_as_of_date') or '')
        source = str(fx_obj.get('source') or '')
        is_est = bool(fx_obj.get('is_estimated'))
        sid = _fx_snapshot_id({'rates': rates, 'as_of_date': as_of, 'is_estimated': is_est})
        legacy_fx_refs.setdefault(sid, {
            'id': sid,
            'as_of_date': as_of[:20],
            'source': source[:80],
            'is_estimated': is_est,
            'rates': {str(k).upper()[:20]: v for k, v in rates.items() if _to_dec_opt(v) is not None and (_to_dec_opt(v) or Decimal(0)) > 0},
        })
        return sid

    for st in all_settings:
        key = str(st.key)
        val = st.value if isinstance(st.value, dict) else {}
        if key.startswith('portfolio_cash:'):
            owner = key[len('portfolio_cash:'):]
            if owner_filter and owner != owner_filter:
                continue
            for c, v in val.items():
                legacy_cash[(owner, str(c).upper())] = v
        elif key.startswith('pos_actions:'):
            owner = key[len('pos_actions:'):]
            if owner_filter and owner != owner_filter:
                continue
            legacy_pa_by_owner[owner] = [x for x in (val.get('items') or []) if isinstance(x, dict)]
        elif key.startswith('dca_plans:'):
            owner = key[len('dca_plans:'):]
            if owner_filter and owner != owner_filter:
                continue
            legacy_dp_by_owner[owner] = [x for x in (val.get('items') or []) if isinstance(x, dict) and x.get('id')]
        elif key.startswith('dca_execs:'):
            owner = key[len('dca_execs:'):]
            if owner_filter and owner != owner_filter:
                continue
            legacy_de_by_owner[owner] = [x for x in (val.get('items') or []) if isinstance(x, dict) and x.get('id')]
        elif key.startswith('fund_proxy:'):
            owner = key[len('fund_proxy:'):]
            if owner_filter and owner != owner_filter:
                continue
            raw_items = val.get('items') if isinstance(val.get('items'), dict) else {}
            legacy_fp_by_owner[owner] = {str(fc)[:30]: cfg for fc, cfg in raw_items.items() if isinstance(cfg, dict)}
        elif key.startswith('fx_hist:') or key == 'fx_rates_cache':
            if eff_scope != 'incremental':
                _register_fx(val)
        elif key.startswith('portfolio_live:'):
            parts = key.split(':')
            if len(parts) < 3:
                continue
            day_str = parts[-1]
            owner = ':'.join(parts[1:-1])
            if owner_filter and owner != owner_filter:
                continue
            if date_filter_strs and day_str not in date_filter_strs:
                continue
            legacy_pl_by_key[(owner, day_str)] = val
            _register_fx(val.get('fx_open'))
            _register_fx(val.get('fx_close'))
        elif key.startswith('livepnl_assets:'):
            parts = key.split(':')
            if len(parts) < 3:
                continue
            day_str = parts[-1]
            owner = ':'.join(parts[1:-1])
            if owner_filter and owner != owner_filter:
                continue
            if date_filter_strs and day_str not in date_filter_strs:
                continue
            legacy_la_by_key[(owner, day_str)] = val
        elif key.startswith('pnlcal:'):
            parts = key.split(':')
            if len(parts) < 4:
                continue
            day_str = parts[-1]
            cur = parts[-2].upper()
            owner = ':'.join(parts[1:-2])
            if owner_filter and owner != owner_filter:
                continue
            if date_filter_strs and day_str not in date_filter_strs:
                continue
            legacy_cal_by_key[(owner, cur, day_str)] = val

    # 1. Ledger events vs transactions + transaction_legs
    def _chk_ledger_events() -> None:
        ev_stmt = select(Event)
        tx_stmt = select(TransactionRow).where(TransactionRow.source_type == 'ledger')
        if owner_filter:
            ev_stmt = ev_stmt.where(Event.owner_id == owner_filter)
            tx_stmt = tx_stmt.where(TransactionRow.owner_id == owner_filter)
        ev_rows = list(session.scalars(ev_stmt))
        tx_rows = list(session.scalars(tx_stmt))
        counts['events'] = len(ev_rows)
        counts['transactions_ledger'] = len(tx_rows)

        tx_by_key = {(t.owner_id, t.idempotency_key): t for t in tx_rows}
        tx_ids = [t.id for t in tx_rows]
        legs_by_tx: dict[str, dict[str, list[TransactionLegRow]]] = {}
        if tx_ids:
            for leg in session.scalars(select(TransactionLegRow).where(TransactionLegRow.transaction_id.in_(tx_ids))):
                legs_by_tx.setdefault(leg.transaction_id, {}).setdefault(leg.leg_type, []).append(leg)

        ev_by_key: dict[tuple[str, str], Event] = {}
        from .v3_relational import ledger_event_idem_key
        for ev in ev_rows:
            idem = ledger_event_idem_key(ev.account_id, ev.source_id)
            k = (ev.owner_id, idem)
            ev_by_key[k] = ev
            if ev.active:
                q = vc.to_decimal(ev.quantity) or Decimal(0)
                s_q = -q if ev.kind == 'SELL' else q
                active_ev_qty_by_cur[ev.currency] = active_ev_qty_by_cur.get(ev.currency, Decimal(0)) + s_q
                fee = vc.to_decimal(ev.fee) or Decimal(0)
                if fee != 0:
                    fcur = ev.fee_currency or ev.currency
                    active_ev_fee_by_cur[fcur] = active_ev_fee_by_cur.get(fcur, Decimal(0)) + fee

        col.add_checked('ledger_events', max(len(ev_by_key), len(tx_by_key)))
        for k, ev in sorted(ev_by_key.items()):
            tx = tx_by_key.get(k)
            bkey = {'owner': ev.owner_id, 'account_id': ev.account_id, 'source_id': ev.source_id}
            if tx is None:
                col.add_diff('ledger_events', check='events_missing_in_v3', kind='missing_in_v3', key=bkey, legacy=ev.kind, v3=None)
                continue
            exp_status = 'active' if ev.active else 'reverted'
            col.cmp_field('ledger_events', bkey, 'account_id', ev.account_id, tx.account_id)
            col.cmp_field('ledger_events', bkey, 'status', exp_status, tx.status)
            col.cmp_field('ledger_events', bkey, 'transaction_type', str(ev.kind or '').lower()[:32], tx.transaction_type)
            col.cmp_field('ledger_events', bkey, 'occurred_at', ev.occurred_at, tx.occurred_at, is_datetime=True)
            col.cmp_field('ledger_events', bkey, 'effective_at', ev.occurred_at, tx.effective_at, is_datetime=True)
            col.cmp_field('ledger_events', bkey, 'settled_at', ev.occurred_at, tx.settled_at, is_datetime=True)
            col.cmp_field('ledger_events', bkey, 'source_batch_id', ev.batch_id, tx.source_batch_id)
            col.cmp_field('ledger_events', bkey, 'external_ref', ev.source_id, tx.external_ref)
            col.cmp_field('ledger_events', bkey, 'record_only', False, bool(tx.record_only))
            _cmp_payload(col, 'ledger_events', bkey, 'payload', ev.evidence if isinstance(ev.evidence, dict) else {}, tx.payload if isinstance(tx.payload, dict) else {})

            tx_legs = legs_by_tx.get(tx.id, {})
            for extra_lt, extra_list in sorted(tx_legs.items()):
                if extra_lt not in {'asset', 'fee'}:
                    col.add_diff('ledger_events', check='event_unexpected_leg_type', kind='extra_in_v3', key=bkey, field=f'leg:{extra_lt}', legacy=0, v3=len(extra_list))
            qty = vc.to_decimal(ev.quantity) or Decimal(0)
            px = vc.to_decimal(ev.price) or Decimal(0)
            fee = vc.to_decimal(ev.fee) or Decimal(0)
            s_qty = -qty if ev.kind == 'SELL' else qty
            a_legs = tx_legs.get('asset') or []
            if len(a_legs) == 0:
                col.add_diff('ledger_events', check='event_asset_leg_missing', kind='missing_in_v3', key=bkey, field='leg:asset', legacy=s_qty, v3=None)
            else:
                if len(a_legs) > 1:
                    col.add_diff('ledger_events', check='event_asset_leg_duplicate', kind='duplicate_leg', key=bkey, field='leg:asset', legacy=1, v3=len(a_legs))
                a_leg = a_legs[0]
                col.cmp_field('ledger_events', bkey, 'asset.account_id', ev.account_id, a_leg.account_id)
                col.cmp_field('ledger_events', bkey, 'asset.effective_at', ev.occurred_at, a_leg.effective_at, is_datetime=True)
                col.cmp_field('ledger_events', bkey, 'asset.symbol', ev.symbol, a_leg.instrument_symbol)
                col.cmp_field('ledger_events', bkey, 'asset.currency', ev.currency, a_leg.currency)
                col.cmp_field('ledger_events', bkey, 'asset.quantity', s_qty, a_leg.quantity, is_decimal=True)
                col.cmp_field('ledger_events', bkey, 'asset.unit_price', px, a_leg.unit_price, is_decimal=True)
                col.cmp_field('ledger_events', bkey, 'asset.amount', qty * px, a_leg.amount, is_decimal=True)

            f_legs = tx_legs.get('fee') or []
            if fee != 0:
                fcur = ev.fee_currency or ev.currency
                if len(f_legs) == 0:
                    col.add_diff('ledger_events', check='event_fee_leg_missing', kind='missing_in_v3', key=bkey, field='leg:fee', legacy=fee, v3=None)
                else:
                    if len(f_legs) > 1:
                        col.add_diff('ledger_events', check='event_fee_leg_duplicate', kind='duplicate_leg', key=bkey, field='leg:fee', legacy=1, v3=len(f_legs))
                    f_leg = f_legs[0]
                    col.cmp_field('ledger_events', bkey, 'fee.account_id', ev.account_id, f_leg.account_id)
                    col.cmp_field('ledger_events', bkey, 'fee.effective_at', ev.occurred_at, f_leg.effective_at, is_datetime=True)
                    col.cmp_field('ledger_events', bkey, 'fee.currency', fcur, f_leg.currency)
                    col.cmp_field('ledger_events', bkey, 'fee.quantity', fee, f_leg.quantity, is_decimal=True)
                    col.cmp_field('ledger_events', bkey, 'fee.amount', fee, f_leg.amount, is_decimal=True)
            elif len(f_legs) > 0:
                col.add_diff('ledger_events', check='event_fee_leg_extra', kind='extra_in_v3', key=bkey, field='leg:fee', legacy=0, v3=len(f_legs))

        for k, tx in sorted(tx_by_key.items()):
            if k not in ev_by_key:
                col.add_diff('ledger_events', check='events_extra_in_v3', kind='extra_in_v3', key={'owner': k[0], 'idem': k[1]}, legacy=None, v3=tx.transaction_type)

    # 2. pos_actions vs transactions(source_type!='ledger') + legs
    def _chk_pos_actions() -> None:
        tx_stmt = select(TransactionRow).where(TransactionRow.source_type != 'ledger')
        if owner_filter:
            tx_stmt = tx_stmt.where(TransactionRow.owner_id == owner_filter)
        tx_rows = list(session.scalars(tx_stmt))
        counts['transactions_actions'] = len(tx_rows)
        tx_by_key = {(t.owner_id, t.idempotency_key): t for t in tx_rows}
        tx_ids = [t.id for t in tx_rows]
        legs_by_tx: dict[str, dict[str, list[TransactionLegRow]]] = {}
        if tx_ids:
            for leg in session.scalars(select(TransactionLegRow).where(TransactionLegRow.transaction_id.in_(tx_ids))):
                legs_by_tx.setdefault(leg.transaction_id, {}).setdefault(leg.leg_type, []).append(leg)

        legacy_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for owner, items in legacy_pa_by_owner.items():
            for idx, act in enumerate(items):
                aid = str(act.get('id') or f'pa_{idx}')
                idem = f'pa:{aid}'[:160]
                legacy_by_key[(owner, idem)] = act

        col.add_checked('pos_actions', max(len(legacy_by_key), len(tx_by_key)))
        for k, act in sorted(legacy_by_key.items()):
            owner, idem = k
            bkey = {'owner': owner, 'action_id': idem}
            tx = tx_by_key.get(k)
            if tx is None:
                col.add_diff('pos_actions', check='pos_actions_missing_in_v3', kind='missing_in_v3', key=bkey, legacy=act.get('action_type'), v3=None)
                continue
            is_rev = bool(act.get('reverted'))
            is_ro = bool(act.get('record_only'))
            exp_status = 'reverted' if is_rev else ('in_transit' if act.get('settlement_status') == 'in_transit' else 'active')
            exp_src = 'record_only' if is_ro else ('dca' if act.get('dca_plan_id') else 'pos_action')
            exp_acc = str(act.get('account_id') or '')[:60] or None
            exp_batch = str(act.get('source_batch_id') or '')[:60] or None
            exp_ref = str(act.get('external_ref') or '')[:200] or None
            occ_dt = vc.parse_iso_bj(act.get('occurred_at') or act.get('created_at'))
            col.cmp_field('pos_actions', bkey, 'status', exp_status, tx.status)
            col.cmp_field('pos_actions', bkey, 'transaction_type', str(act.get('action_type') or 'unknown')[:32], tx.transaction_type)
            col.cmp_field('pos_actions', bkey, 'source_type', exp_src, tx.source_type)
            col.cmp_field('pos_actions', bkey, 'account_id', exp_acc, tx.account_id)
            col.cmp_field('pos_actions', bkey, 'source_batch_id', exp_batch, tx.source_batch_id)
            col.cmp_field('pos_actions', bkey, 'external_ref', exp_ref, tx.external_ref)
            col.cmp_field('pos_actions', bkey, 'record_only', is_ro, bool(tx.record_only))
            col.cmp_field('pos_actions', bkey, 'occurred_at', occ_dt, tx.occurred_at, is_datetime=True)
            col.cmp_field('pos_actions', bkey, 'effective_at', occ_dt, tx.effective_at, is_datetime=True)
            _cmp_payload(col, 'pos_actions', bkey, 'payload', act, tx.payload if isinstance(tx.payload, dict) else {})

            tx_legs = legs_by_tx.get(tx.id, {})
            for extra_lt, extra_list in sorted(tx_legs.items()):
                if extra_lt not in {'asset', 'fee'}:
                    col.add_diff('pos_actions', check='pos_action_unexpected_leg_type', kind='extra_in_v3', key=bkey, field=f'leg:{extra_lt}', legacy=0, v3=len(extra_list))
            qty = vc.to_decimal(act.get('quantity')) or Decimal(0)
            px = vc.to_decimal(act.get('price'))
            amt = vc.to_decimal(act.get('amount')) or (qty * (px or Decimal(0)))
            fee = vc.to_decimal(act.get('fee')) or Decimal(0)
            a_legs = tx_legs.get('asset') or []
            if len(a_legs) == 0:
                col.add_diff('pos_actions', check='pos_action_asset_leg_missing', kind='missing_in_v3', key=bkey, field='leg:asset', legacy=qty, v3=None)
            else:
                if len(a_legs) > 1:
                    col.add_diff('pos_actions', check='pos_action_asset_leg_duplicate', kind='duplicate_leg', key=bkey, field='leg:asset', legacy=1, v3=len(a_legs))
                a_leg = a_legs[0]
                col.cmp_field('pos_actions', bkey, 'asset.account_id', exp_acc, a_leg.account_id)
                col.cmp_field('pos_actions', bkey, 'asset.effective_at', occ_dt, a_leg.effective_at, is_datetime=True)
                col.cmp_field('pos_actions', bkey, 'asset.symbol', str(act.get('symbol') or '')[:60], a_leg.instrument_symbol)
                col.cmp_field('pos_actions', bkey, 'asset.currency', str(act.get('currency') or '').upper()[:20], a_leg.currency)
                col.cmp_field('pos_actions', bkey, 'asset.quantity', qty, a_leg.quantity, is_decimal=True)
                col.cmp_field('pos_actions', bkey, 'asset.unit_price', px, a_leg.unit_price, is_decimal=True)
                col.cmp_field('pos_actions', bkey, 'asset.amount', amt, a_leg.amount, is_decimal=True)

            f_legs = tx_legs.get('fee') or []
            if fee != 0:
                fcur = str(act.get('fee_currency') or act.get('currency') or '').upper()[:20]
                if len(f_legs) == 0:
                    col.add_diff('pos_actions', check='pos_action_fee_leg_missing', kind='missing_in_v3', key=bkey, field='leg:fee', legacy=fee, v3=None)
                else:
                    if len(f_legs) > 1:
                        col.add_diff('pos_actions', check='pos_action_fee_leg_duplicate', kind='duplicate_leg', key=bkey, field='leg:fee', legacy=1, v3=len(f_legs))
                    f_leg = f_legs[0]
                    col.cmp_field('pos_actions', bkey, 'fee.account_id', exp_acc, f_leg.account_id)
                    col.cmp_field('pos_actions', bkey, 'fee.effective_at', occ_dt, f_leg.effective_at, is_datetime=True)
                    col.cmp_field('pos_actions', bkey, 'fee.currency', fcur, f_leg.currency)
                    col.cmp_field('pos_actions', bkey, 'fee.amount', fee, f_leg.amount, is_decimal=True)
            elif len(f_legs) > 0:
                col.add_diff('pos_actions', check='pos_action_fee_leg_extra', kind='extra_in_v3', key=bkey, field='leg:fee', legacy=0, v3=len(f_legs))

        for k, tx in sorted(tx_by_key.items()):
            if k not in legacy_by_key:
                col.add_diff('pos_actions', check='pos_actions_extra_in_v3', kind='extra_in_v3', key={'owner': k[0], 'action_id': k[1]}, legacy=None, v3=tx.transaction_type)

    # 3. DCA Plans & Executions
    def _chk_dca_plans() -> None:
        q = select(DcaPlanRow)
        if owner_filter:
            q = q.where(DcaPlanRow.owner_id == owner_filter)
        v3_by_id = {r.id: r for r in session.scalars(q)}
        counts['dca_plans'] = len(v3_by_id)
        leg_by_id: dict[str, tuple[str, dict[str, Any]]] = {}
        for owner, items in legacy_dp_by_owner.items():
            for item in items:
                pid = _det_id('dp', f'{owner}:{item["id"]}')
                leg_by_id[pid] = (owner, item)
        col.add_checked('dca_plans', max(len(leg_by_id), len(v3_by_id)))
        for pid, (owner, item) in sorted(leg_by_id.items()):
            bkey = {'owner': owner, 'plan_id': str(item.get('id'))}
            row = v3_by_id.get(pid)
            if row is None:
                col.add_diff('dca_plans', check='dca_plan_missing_in_v3', kind='missing_in_v3', key=bkey, legacy=item.get('symbol'), v3=None)
                continue
            exp_status = 'active' if item.get('enabled', True) else 'paused'
            col.cmp_field('dca_plans', bkey, 'symbol', str(item.get('symbol') or '')[:60], row.symbol)
            col.cmp_field('dca_plans', bkey, 'currency', str(item.get('currency') or '').upper()[:20], row.currency)
            col.cmp_field('dca_plans', bkey, 'amount', item.get('amount'), row.amount, is_decimal=True)
            col.cmp_field('dca_plans', bkey, 'status', exp_status, row.status)
            _cmp_payload(col, 'dca_plans', bkey, 'payload', item, row.payload if isinstance(row.payload, dict) else {})
        for pid, row in sorted(v3_by_id.items()):
            if pid not in leg_by_id:
                col.add_diff('dca_plans', check='dca_plan_extra_in_v3', kind='extra_in_v3', key={'owner': row.owner_id, 'id': pid}, legacy=None, v3=row.symbol)

    def _chk_dca_execs() -> None:
        q = select(DcaExecutionRow)
        if owner_filter:
            q = q.where(DcaExecutionRow.owner_id == owner_filter)
        v3_by_id = {r.id: r for r in session.scalars(q)}
        counts['dca_executions'] = len(v3_by_id)
        leg_by_id: dict[str, tuple[str, dict[str, Any]]] = {}
        for owner, items in legacy_de_by_owner.items():
            for item in items:
                eid = _det_id('de', f'{owner}:{item["id"]}')
                leg_by_id[eid] = (owner, item)
        col.add_checked('dca_executions', max(len(leg_by_id), len(v3_by_id)))
        for eid, (owner, item) in sorted(leg_by_id.items()):
            bkey = {'owner': owner, 'exec_id': str(item.get('id'))}
            row = v3_by_id.get(eid)
            if row is None:
                col.add_diff('dca_executions', check='dca_exec_missing_in_v3', kind='missing_in_v3', key=bkey, legacy=item.get('symbol'), v3=None)
                continue
            occ_dt = vc.parse_iso_bj(item.get('confirmed_at') or item.get('deducted_at') or item.get('occurred_at'))
            col.cmp_field('dca_executions', bkey, 'plan_id', str(item.get('plan_id') or '')[:80] or None, row.plan_id)
            col.cmp_field('dca_executions', bkey, 'action_id', str(item.get('action_id') or '')[:80] or None, row.action_id)
            col.cmp_field('dca_executions', bkey, 'symbol', str(item.get('symbol') or '')[:60], row.symbol)
            col.cmp_field('dca_executions', bkey, 'currency', str(item.get('currency') or '').upper()[:20], row.currency)
            col.cmp_field('dca_executions', bkey, 'status', str(item.get('status') or 'pending')[:24], row.status)
            col.cmp_field('dca_executions', bkey, 'amount', item.get('amount'), row.amount, is_decimal=True)
            col.cmp_field('dca_executions', bkey, 'confirmed_quantity', item.get('confirmed_quantity'), row.confirmed_quantity, is_decimal=True)
            col.cmp_field('dca_executions', bkey, 'confirmed_price', item.get('confirmed_price'), row.confirmed_price, is_decimal=True)
            col.cmp_field('dca_executions', bkey, 'scheduled_date', str(item.get('scheduled_date') or '')[:20] or None, row.scheduled_date)
            col.cmp_field('dca_executions', bkey, 'effective_date', str(item.get('effective_date') or '')[:20] or None, row.effective_date)
            col.cmp_field('dca_executions', bkey, 'occurred_at', occ_dt, row.occurred_at, is_datetime=True)
            _cmp_payload(col, 'dca_executions', bkey, 'payload', item, row.payload if isinstance(row.payload, dict) else {})
        for eid, row in sorted(v3_by_id.items()):
            if eid not in leg_by_id:
                col.add_diff('dca_executions', check='dca_exec_extra_in_v3', kind='extra_in_v3', key={'owner': row.owner_id, 'id': eid}, legacy=None, v3=row.symbol)

    # 4. Position baselines vs manual_snapshots
    def _chk_baselines() -> None:
        ms_q = select(ManualSnapshot)
        pb_q = select(PositionBaselineRow)
        if owner_filter:
            ms_q = ms_q.where(ManualSnapshot.owner_id == owner_filter)
            pb_q = pb_q.where(PositionBaselineRow.owner_id == owner_filter)
        ms_by_id = {r.id: r for r in session.scalars(ms_q)}
        pb_by_id = {r.id: r for r in session.scalars(pb_q)}
        counts['position_baselines'] = len(pb_by_id)
        col.add_checked('position_baselines', max(len(ms_by_id), len(pb_by_id)))
        for mid, ms in sorted(ms_by_id.items()):
            bkey = {'owner': ms.owner_id, 'id': mid, 'symbol': ms.symbol}
            pb = pb_by_id.get(mid)
            if pb is None:
                col.add_diff('position_baselines', check='baseline_missing_in_v3', kind='missing_in_v3', key=bkey, legacy=ms.value, v3=None)
                continue
            acct = accounts_map.get(ms.account_id)
            exp_cur = str(acct.currency if acct else '').upper()
            col.cmp_field('position_baselines', bkey, 'account_id', ms.account_id, pb.account_id)
            col.cmp_field('position_baselines', bkey, 'symbol', ms.symbol, pb.symbol)
            col.cmp_field('position_baselines', bkey, 'currency', exp_cur, pb.currency)
            col.cmp_field('position_baselines', bkey, 'asset_type', ms.asset_type, pb.asset_type)
            col.cmp_field('position_baselines', bkey, 'market', ms.market, pb.market)
            col.cmp_field('position_baselines', bkey, 'quantity', ms.quantity, pb.quantity, is_decimal=True)
            col.cmp_field('position_baselines', bkey, 'cost', ms.cost, pb.cost, is_decimal=True)
            col.cmp_field('position_baselines', bkey, 'value', ms.value, pb.value, is_decimal=True)
            col.cmp_field('position_baselines', bkey, 'profit', ms.profit, pb.profit, is_decimal=True)
            col.cmp_field('position_baselines', bkey, 'profit_kind', ms.profit_kind, pb.profit_kind)
            col.cmp_field('position_baselines', bkey, 'archived', bool(ms.archived), bool(pb.archived))
            col.cmp_field('position_baselines', bkey, 'as_of', ms.as_of, pb.as_of, is_datetime=True)
        for pid, pb in sorted(pb_by_id.items()):
            if pid not in ms_by_id:
                col.add_diff('position_baselines', check='baseline_extra_in_v3', kind='extra_in_v3', key={'owner': pb.owner_id, 'id': pid, 'symbol': pb.symbol}, legacy=None, v3=pb.value)

    # 5. Cash balances
    def _chk_cash() -> None:
        q = select(CashBalanceRow)
        if owner_filter:
            q = q.where(CashBalanceRow.owner_id == owner_filter)
        v3_cash = {(r.owner_id, r.currency): r.amount for r in session.scalars(q)}
        counts['cash_balances'] = len(v3_cash)
        leg_valid = {k: v for k, v in legacy_cash.items() if _to_dec_opt(v) is not None}
        col.add_checked('cash_balances', max(len(leg_valid), len(v3_cash)))
        for k, amt in sorted(leg_valid.items()):
            bkey = {'owner': k[0], 'currency': k[1]}
            if k not in v3_cash:
                col.add_diff('cash_balances', check='cash_missing_in_v3', kind='missing_in_v3', key=bkey, legacy=_to_dec_opt(amt), v3=None)
                continue
            col.cmp_field('cash_balances', bkey, 'amount', amt, v3_cash[k], is_decimal=True)
        for k, amt in sorted(v3_cash.items()):
            if k not in leg_valid:
                col.add_diff('cash_balances', check='cash_extra_in_v3', kind='extra_in_v3', key={'owner': k[0], 'currency': k[1]}, legacy=None, v3=_to_dec_opt(amt))

    # 6. Fund proxy mappings
    def _chk_fund_proxies() -> None:
        q = select(FundProxyMappingRow)
        if owner_filter:
            q = q.where(FundProxyMappingRow.owner_id == owner_filter)
        v3_fp = {(r.owner_id, r.fund_code): r for r in session.scalars(q)}
        counts['fund_proxy_mappings'] = len(v3_fp)
        leg_fp = {(owner, fcode): cfg for owner, items in legacy_fp_by_owner.items() for fcode, cfg in items.items()}
        col.add_checked('fund_proxy_mappings', max(len(leg_fp), len(v3_fp)))
        for k, cfg in sorted(leg_fp.items()):
            bkey = {'owner': k[0], 'fund_code': k[1]}
            row = v3_fp.get(k)
            if row is None:
                col.add_diff('fund_proxy_mappings', check='fund_proxy_missing_in_v3', kind='missing_in_v3', key=bkey, legacy=cfg.get('proxy_symbol'), v3=None)
                continue
            col.cmp_field('fund_proxy_mappings', bkey, 'proxy_symbol', str(cfg.get('proxy_symbol') or '')[:60], row.proxy_symbol)
            col.cmp_field('fund_proxy_mappings', bkey, 'ratio', cfg.get('ratio'), row.ratio, is_decimal=True)
            col.cmp_field('fund_proxy_mappings', bkey, 'label', str(cfg.get('label') or '')[:160], row.label)
            col.cmp_field('fund_proxy_mappings', bkey, 'enabled', bool(cfg.get('enabled', True)), bool(row.enabled))
            _cmp_payload(col, 'fund_proxy_mappings', bkey, 'payload', cfg, row.payload if isinstance(row.payload, dict) else {})
        for k, row in sorted(v3_fp.items()):
            if k not in leg_fp:
                col.add_diff('fund_proxy_mappings', check='fund_proxy_extra_in_v3', kind='extra_in_v3', key={'owner': k[0], 'fund_code': k[1]}, legacy=None, v3=row.proxy_symbol)

    # 7. Portfolio curve days & points (+ collect referenced FX snapshots for step 8!)
    def _chk_main_curves() -> None:
        q_days = select(PortfolioCurveDayRow)
        if owner_filter:
            q_days = q_days.where(PortfolioCurveDayRow.owner_id == owner_filter)
        if date_filter_objs:
            q_days = q_days.where(PortfolioCurveDayRow.trading_date.in_(date_filter_objs))
        v3_days = list(session.scalars(q_days))
        counts['portfolio_curve_days'] = len(v3_days)
        v3_day_by_key = {(d.owner_id, d.trading_date.isoformat()): d for d in v3_days}
        day_ids = [d.id for d in v3_days]
        v3_pts_by_day: dict[str, dict[int, PortfolioCurvePointRow]] = {}
        if day_ids:
            for pt in session.scalars(select(PortfolioCurvePointRow).where(PortfolioCurvePointRow.curve_day_id.in_(day_ids))):
                v3_pts_by_day.setdefault(pt.curve_day_id, {})[int(pt.ts)] = pt
        counts['portfolio_curve_points'] = sum(len(m) for m in v3_pts_by_day.values())

        all_day_keys = sorted(set(legacy_pl_by_key.keys()) | set(v3_day_by_key.keys()))
        col.add_checked('portfolio_curve_days', len(all_day_keys))
        for dk in all_day_keys:
            owner, day_str = dk
            leg_doc = legacy_pl_by_key.get(dk)
            v3_day = v3_day_by_key.get(dk)
            bkey = {'owner': owner, 'date': day_str}
            if leg_doc is not None and v3_day is None:
                col.add_diff('portfolio_curve_days', check='curve_day_missing_in_v3', kind='missing_in_v3', key=bkey, legacy=leg_doc.get('curve_version'), v3=None)
                continue
            if leg_doc is None and v3_day is not None:
                # NOTE: An asset-only curve day row can exist legitimately if `livepnl_assets` exists without `portfolio_live`!
                if dk not in legacy_la_by_key:
                    col.add_diff('portfolio_curve_days', check='curve_day_extra_in_v3', kind='extra_in_v3', key=bkey, legacy=None, v3=v3_day.curve_version)
                continue
            assert leg_doc is not None and v3_day is not None
            exp_cv = int(leg_doc.get('curve_version') or 1)
            exp_seq = int(leg_doc.get('latest_seq') or 0)
            exp_cov = 'degraded' if leg_doc.get('calendar_degraded') else 'ok'
            if exp_cv != int(v3_day.curve_version):
                col.add_diff('portfolio_curve_days', check='curve_version_unaligned', kind='version_unaligned', key=bkey, field='curve_version', legacy=exp_cv, v3=v3_day.curve_version)
            if exp_seq != int(v3_day.latest_seq):
                col.add_diff('portfolio_curve_days', check='curve_seq_unaligned', kind='version_unaligned', key=bkey, field='latest_seq', legacy=exp_seq, v3=v3_day.latest_seq)
            exp_fx_open = _register_fx(leg_doc.get('fx_open'))
            exp_fx_close = _register_fx(leg_doc.get('fx_close'))
            col.cmp_field('portfolio_curve_days', bkey, 'fx_open_snapshot_id', exp_fx_open, v3_day.fx_open_snapshot_id)
            col.cmp_field('portfolio_curve_days', bkey, 'fx_close_snapshot_id', exp_fx_close, v3_day.fx_close_snapshot_id)
            col.cmp_field('portfolio_curve_days', bkey, 'coverage_status', exp_cov, v3_day.coverage_status)

            # Compare EVERY point in this day by `(owner, date, ts)`
            raw_fx_dict = leg_doc.get('fx_dict') if isinstance(leg_doc.get('fx_dict'), dict) else {}
            leg_pts: dict[int, dict[str, Any]] = {}
            for p in leg_doc.get('points') or []:
                if isinstance(p, dict) and p.get('ts') is not None:
                    leg_pts[int(p['ts'])] = p
            v3_pts = v3_pts_by_day.get(v3_day.id, {})
            all_ts = sorted(set(leg_pts.keys()) | set(v3_pts.keys()))
            col.add_checked('portfolio_curve_points', len(all_ts))
            digest_summary['main_curve'][f'{owner}:{day_str}'] = _digest_obj(
                [(ts, leg_pts[ts].get('by_currency'), leg_pts[ts].get('seq'), leg_pts[ts].get('marker')) for ts in sorted(leg_pts)]
            )

            for ts_int in all_ts:
                pkey = {'owner': owner, 'date': day_str, 'ts': ts_int}
                lp = leg_pts.get(ts_int)
                vp = v3_pts.get(ts_int)
                if lp is not None and vp is None:
                    col.add_diff('portfolio_curve_points', check='curve_point_missing_in_v3', kind='missing_in_v3', key=pkey, legacy=lp.get('by_currency'), v3=None)
                    continue
                if lp is None and vp is not None:
                    col.add_diff('portfolio_curve_points', check='curve_point_extra_in_v3', kind='extra_in_v3', key=pkey, legacy=None, v3=vp.by_currency)
                    continue
                assert lp is not None and vp is not None
                col.cmp_field('portfolio_curve_points', pkey, 'seq', int(lp.get('seq') or 0), int(vp.seq))
                col.cmp_field('portfolio_curve_points', pkey, 'backfilled', bool(lp.get('backfilled')), bool(vp.backfilled))

                exp_qflags = {'is_fallback': bool(lp.get('is_fallback')), 'is_stale': bool(lp.get('is_stale'))}
                act_qflags = vp.quality_flags if isinstance(vp.quality_flags, dict) else {}
                for qf_path, qf_l, qf_v, qf_d in _diff_json_value(exp_qflags, act_qflags, 'quality_flags'):
                    col.add_diff('portfolio_curve_points', check='curve_point_quality_mismatch', kind='field_mismatch', key=pkey, field=qf_path, legacy=qf_l, v3=qf_v, delta=qf_d)

                fx_obj = lp.get('fx')
                if not isinstance(fx_obj, dict):
                    ref = lp.get('fx_ref')
                    fx_obj = raw_fx_dict.get(ref) if isinstance(ref, str) else None
                exp_fx_id = _register_fx(fx_obj)
                col.cmp_field('portfolio_curve_points', pkey, 'fx_snapshot_id', exp_fx_id, vp.fx_snapshot_id)

                exp_bc = lp.get('by_currency') or {}
                act_bc = vp.by_currency if isinstance(vp.by_currency, dict) else {}
                for bc_path, bc_l, bc_v, bc_d in _diff_json_value(exp_bc, act_bc, 'by_currency'):
                    col.add_diff('portfolio_curve_points', check='curve_point_by_currency_mismatch', kind='field_mismatch', key=pkey, field=bc_path, legacy=bc_l, v3=bc_v, delta=bc_d)

                exp_m = lp.get('marker')
                act_m = vp.marker
                for m_path, m_l, m_v, m_d in _diff_json_value(exp_m, act_m, 'marker'):
                    col.add_diff('portfolio_curve_points', check='curve_point_marker_mismatch', kind='field_mismatch', key=pkey, field=m_path, legacy=m_l, v3=m_v, delta=m_d)

    # 8. Per-asset curve points
    def _chk_asset_curves() -> None:
        q_days = select(PortfolioCurveDayRow)
        if owner_filter:
            q_days = q_days.where(PortfolioCurveDayRow.owner_id == owner_filter)
        if date_filter_objs:
            q_days = q_days.where(PortfolioCurveDayRow.trading_date.in_(date_filter_objs))
        v3_days = list(session.scalars(q_days))
        day_meta_by_id = {d.id: (d.owner_id, d.trading_date.isoformat()) for d in v3_days}
        day_ids = list(day_meta_by_id.keys())
        v3_map: dict[tuple[str, str, str, int], AssetCurvePointRow] = {}
        if day_ids:
            for ap in session.scalars(select(AssetCurvePointRow).where(AssetCurvePointRow.curve_day_id.in_(day_ids))):
                owner, day_str = day_meta_by_id[ap.curve_day_id]
                v3_map[(owner, day_str, ap.asset_key, int(ap.ts))] = ap
        counts['asset_curve_points'] = len(v3_map)

        leg_map: dict[tuple[str, str, str, int], tuple[dict[str, Any], dict[str, Any]]] = {}
        for (owner, day_str), val in legacy_la_by_key.items():
            for akey, aobj in (val.get('assets') or {}).items():
                if not isinstance(aobj, dict):
                    continue
                ak = str(akey)[:160]
                for pt in aobj.get('points') or []:
                    if isinstance(pt, dict) and pt.get('ts') is not None:
                        leg_map[(owner, day_str, ak, int(pt['ts']))] = (aobj, pt)
            digest_summary['asset_curve'][f'{owner}:{day_str}'] = _digest_obj(
                sorted(
                    (ak, ts, pt.get('val'), pt.get('pnl'))
                    for (ow, ds, ak, ts), (_ao, pt) in leg_map.items()
                    if ow == owner and ds == day_str
                )
            )

        all_keys = sorted(set(leg_map.keys()) | set(v3_map.keys()))
        col.add_checked('asset_curve_points', len(all_keys))
        for k in all_keys:
            owner, day_str, akey, ts_int = k
            bkey = {'owner': owner, 'date': day_str, 'asset_key': akey, 'ts': ts_int}
            lp = leg_map.get(k)
            vp = v3_map.get(k)
            if lp is not None and vp is None:
                col.add_diff('asset_curve_points', check='asset_point_missing_in_v3', kind='missing_in_v3', key=bkey, legacy=lp[1].get('pnl'), v3=None)
                continue
            if lp is None and vp is not None:
                col.add_diff('asset_curve_points', check='asset_point_extra_in_v3', kind='extra_in_v3', key=bkey, legacy=None, v3=vp.pnl)
                continue
            assert lp is not None and vp is not None
            aobj, pt = lp
            col.cmp_field('asset_curve_points', bkey, 'symbol', str(aobj.get('symbol') or '')[:60], vp.symbol)
            col.cmp_field('asset_curve_points', bkey, 'currency', str(aobj.get('currency') or '').upper()[:20], vp.currency)
            # NEVER coerce missing `val` / `pnl` (None) to Decimal(0)!
            col.cmp_field('asset_curve_points', bkey, 'market_value', pt.get('val'), vp.market_value, is_decimal=True)
            col.cmp_field('asset_curve_points', bkey, 'pnl', pt.get('pnl'), vp.pnl, is_decimal=True)
            col.cmp_field('asset_curve_points', bkey, 'is_trade', bool(pt.get('is_trade')), bool(vp.is_trade))
            col.cmp_field('asset_curve_points', bkey, 'backfilled', bool(pt.get('backfilled')), bool(vp.backfilled))

    # 9. FX Snapshots & per-currency rates (SQL-scoped to referenced snapshot IDs!)
    def _chk_fx() -> None:
        ref_ids = sorted(legacy_fx_refs.keys())
        total_snaps = int(session.execute(select(func.count()).select_from(FxSnapshotRow)).scalar() or 0)
        counts['fx_snapshots'] = total_snaps
        if eff_scope in {'incremental', 'close_day'}:
            all_snaps = list(session.scalars(select(FxSnapshotRow).where(FxSnapshotRow.id.in_(ref_ids)))) if ref_ids else []
            all_rates = list(session.scalars(select(FxRateRow).where(FxRateRow.snapshot_id.in_(ref_ids)))) if ref_ids else []
            counts['fx_rates'] = len(all_rates)
        else:
            all_snaps = list(session.scalars(select(FxSnapshotRow).where(FxSnapshotRow.id.in_(ref_ids)))) if ref_ids else []
            all_rates = list(session.scalars(select(FxRateRow).where(FxRateRow.snapshot_id.in_(ref_ids)))) if ref_ids else []
            counts['fx_rates'] = int(session.execute(select(func.count()).select_from(FxRateRow)).scalar() or 0)

        snap_by_id = {s.id: s for s in all_snaps}
        rates_by_snap: dict[str, dict[str, Decimal]] = {}
        for r in all_rates:
            d = _to_dec_opt(r.rate)
            if d is not None:
                rates_by_snap.setdefault(r.snapshot_id, {})[str(r.currency).upper()] = d

        col.add_checked('fx_snapshots', len(legacy_fx_refs))
        for sid, exp in sorted(legacy_fx_refs.items()):
            bkey = {'snapshot_id': sid}
            v3_snap = snap_by_id.get(sid)
            if v3_snap is None:
                col.add_diff('fx_snapshots', check='fx_snapshot_missing_in_v3', kind='missing_in_v3', key=bkey, legacy=exp['as_of_date'], v3=None)
                continue
            col.cmp_field('fx_snapshots', bkey, 'as_of_date', exp['as_of_date'], v3_snap.as_of_date)
            col.cmp_field('fx_snapshots', bkey, 'is_estimated', bool(exp['is_estimated']), bool(v3_snap.is_estimated))
            exp_rates = exp['rates']
            act_rates = rates_by_snap.get(sid, {})
            for cur in sorted(set(exp_rates.keys()) | set(act_rates.keys())):
                rkey = {'snapshot_id': sid, 'currency': cur}
                if cur not in exp_rates:
                    col.add_diff('fx_snapshots', check='fx_rate_extra_in_v3', kind='extra_in_v3', key=rkey, legacy=None, v3=act_rates[cur])
                elif cur not in act_rates:
                    col.add_diff('fx_snapshots', check='fx_rate_missing_in_v3', kind='missing_in_v3', key=rkey, legacy=exp_rates[cur], v3=None)
                else:
                    col.cmp_field('fx_snapshots', rkey, 'rate', exp_rates[cur], act_rates[cur], is_decimal=True, check_prefix='fx_rate_mismatch')

        col.ensure_domain('fx_snapshots')['extra_historical_snapshots_count'] = max(0, total_snaps - len(snap_by_id))

    # 10. Daily PnL & Daily PnL Assets
    def _chk_daily_pnl() -> None:
        q_pnl = select(DailyPnlRow)
        q_ast = select(DailyPnlAssetRow)
        if owner_filter:
            q_pnl = q_pnl.where(DailyPnlRow.owner_id == owner_filter)
            q_ast = q_ast.where(DailyPnlAssetRow.owner_id == owner_filter)
        if date_filter_objs:
            q_pnl = q_pnl.where(DailyPnlRow.trading_date.in_(date_filter_objs))
            q_ast = q_ast.where(DailyPnlAssetRow.trading_date.in_(date_filter_objs))
        v3_pnl_rows = list(session.scalars(q_pnl))
        v3_ast_rows = list(session.scalars(q_ast))
        counts['daily_pnl'] = len(v3_pnl_rows)
        counts['daily_pnl_assets'] = len(v3_ast_rows)

        v3_pnl_by_key = {(r.owner_id, r.currency, r.trading_date.isoformat()): r for r in v3_pnl_rows}
        v3_ast_by_key = {(r.owner_id, r.currency, r.trading_date.isoformat(), r.asset_key): r for r in v3_ast_rows}
        for r in v3_pnl_rows:
            if r.net_pnl is not None:
                daily_pnl_sum_by_cur[r.currency] = daily_pnl_sum_by_cur.get(r.currency, Decimal(0)) + (vc.to_decimal(r.net_pnl) or Decimal(0))

        leg_ast_by_key: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        all_cal_keys = sorted(set(legacy_cal_by_key.keys()) | set(v3_pnl_by_key.keys()))
        col.add_checked('daily_pnl', len(all_cal_keys))
        for k in all_cal_keys:
            owner, cur, day_str = k
            bkey = {'owner': owner, 'currency': cur, 'date': day_str}
            val = legacy_cal_by_key.get(k)
            vr = v3_pnl_by_key.get(k)
            if val is not None and vr is None:
                col.add_diff('daily_pnl', check='daily_pnl_missing_in_v3', kind='missing_in_v3', key=bkey, legacy=val.get('net_pnl', val.get('pnl')), v3=None)
                continue
            if val is None and vr is not None:
                col.add_diff('daily_pnl', check='daily_pnl_extra_in_v3', kind='extra_in_v3', key=bkey, legacy=None, v3=vr.net_pnl)
                continue
            assert val is not None and vr is not None
            exp_net_pnl = val.get('net_pnl') if val.get('net_pnl') is not None else val.get('pnl')
            col.cmp_field('daily_pnl', bkey, 'opening_total', val.get('opening_total'), vr.opening_total, is_decimal=True)
            col.cmp_field('daily_pnl', bkey, 'closing_total', val.get('closing_total'), vr.closing_total, is_decimal=True)
            col.cmp_field('daily_pnl', bkey, 'net_flow', val.get('net_flow'), vr.net_flow, is_decimal=True)
            col.cmp_field('daily_pnl', bkey, 'net_pnl', exp_net_pnl, vr.net_pnl, is_decimal=True)
            _cmp_payload(col, 'daily_pnl', bkey, 'payload', val, vr.payload if isinstance(vr.payload, dict) else {})
            digest_summary['daily_pnl'][f'{owner}:{cur}:{day_str}'] = _digest_obj(
                [val.get('opening_total'), val.get('closing_total'), val.get('net_flow'), exp_net_pnl]
            )
            for a_item in val.get('assets') or []:
                if not isinstance(a_item, dict):
                    continue
                akey = str(a_item.get('asset_key') or a_item.get('key') or a_item.get('symbol') or '')[:160]
                if akey:
                    leg_ast_by_key[(owner, cur, day_str, akey)] = a_item

        all_ast_keys = sorted(set(leg_ast_by_key.keys()) | set(v3_ast_by_key.keys()))
        col.add_checked('daily_pnl_assets', len(all_ast_keys))
        for ak in all_ast_keys:
            owner, cur, day_str, akey = ak
            bkey = {'owner': owner, 'currency': cur, 'date': day_str, 'asset_key': akey}
            la = leg_ast_by_key.get(ak)
            va = v3_ast_by_key.get(ak)
            if la is not None and va is None:
                col.add_diff('daily_pnl_assets', check='daily_pnl_asset_missing_in_v3', kind='missing_in_v3', key=bkey, legacy=la.get('pnl'), v3=None)
                continue
            if la is None and va is not None:
                col.add_diff('daily_pnl_assets', check='daily_pnl_asset_extra_in_v3', kind='extra_in_v3', key=bkey, legacy=None, v3=va.pnl)
                continue
            assert la is not None and va is not None
            exp_mv = la.get('close_val') if la.get('close_val') is not None else la.get('market_value')
            col.cmp_field('daily_pnl_assets', bkey, 'symbol', str(la.get('symbol') or '')[:60], va.symbol)
            col.cmp_field('daily_pnl_assets', bkey, 'pnl', la.get('pnl'), va.pnl, is_decimal=True)
            col.cmp_field('daily_pnl_assets', bkey, 'market_value', exp_mv, va.market_value, is_decimal=True)
            _cmp_payload(col, 'daily_pnl_assets', bkey, 'payload', la, va.payload if isinstance(va.payload, dict) else {})

    # 11. Job runs (current job attempts)
    def _chk_job_runs() -> None:
        all_jr = list(session.scalars(select(JobRunRow)))
        counts['job_runs'] = len(all_jr)
        jr_by_key = {(r.job_id, int(r.attempt)): r for r in all_jr}
        leg_jobs = [j for j in session.scalars(select(Job)) if (j.attempts or 0) > 0]
        col.add_checked('job_runs', len(leg_jobs))
        for j in leg_jobs:
            k = (str(j.id)[:60], int(j.attempts))
            bkey = {'job_id': k[0], 'attempt': k[1]}
            vr = jr_by_key.get(k)
            if vr is None:
                col.add_diff('job_runs', check='job_run_missing_in_v3', kind='missing_in_v3', key=bkey, legacy=str(j.status), v3=None)
                continue
            col.cmp_field('job_runs', bkey, 'status', str(j.status)[:24], vr.status)

    # 12. Backup records (strictly validated against real manifests on disk — NEVER leak host dir or false-pass!)
    def _chk_backup_records() -> None:
        all_br = list(session.scalars(select(BackupRecordRow)))
        counts['backup_records'] = len(all_br)
        br_by_id = {r.id: r for r in all_br}

        if eff_backups_dir is None:
            if len(all_br) > 0:
                col.mark_unverified(
                    'backup_records',
                    f'未传入 backups_dir，无法核验数据库中的 {len(all_br)} 条备份记录',
                    kind='missing_backup_dir',
                )
            return

        if not eff_backups_dir.exists() or not eff_backups_dir.is_dir():
            if len(all_br) > 0:
                col.mark_unverified(
                    'backup_records',
                    f'备份目录不可用或不存在（{eff_backups_dir}），无法核验 {len(all_br)} 条备份记录',
                    kind='missing_backup_dir',
                )
            return

        manifests = sorted(eff_backups_dir.glob('*/manifest.json'))
        seen_manifest_ids: set[str] = set()
        col.add_checked('backup_records', max(len(manifests), len(all_br)))
        for mpath in manifests:
            rec_id = mpath.parent.name[:80]
            seen_manifest_ids.add(rec_id)
            bkey = {'backup_id': rec_id}
            try:
                raw_bytes = mpath.read_bytes()
                mdata = json.loads(raw_bytes.decode('utf-8'))
            except Exception as exc:
                col.mark_unverified('backup_records', f'无法读取备份清单 {rec_id}: {type(exc).__name__}')
                continue
            sha_p = mpath.parent / 'manifest.sha256'
            if not sha_p.exists():
                col.mark_unverified('backup_records', f'备份 {rec_id} 缺少 manifest.sha256 校验文件')
                continue
            msha = sha_p.read_text(encoding='ascii').strip().split()[0][:64]
            actual_sha = hashlib.sha256(raw_bytes).hexdigest()
            # If sidecar was written for manifest.json itself and mismatches content, flag integrity mismatch
            if 'manifest.json' in sha_p.read_text(encoding='ascii', errors='ignore') and actual_sha != msha:
                col.add_diff('backup_records', check='backup_manifest_sha_mismatch', kind='field_mismatch', key=bkey, field='manifest_file_sha256', legacy=msha, v3=actual_sha)
            metrics = mdata.get('metrics') or {}
            db_info = mdata.get('database') or {}
            vr = br_by_id.get(rec_id)
            if vr is None:
                col.add_diff('backup_records', check='backup_record_missing_in_v3', kind='missing_in_v3', key=bkey, legacy=msha, v3=None)
                continue
            col.cmp_field('backup_records', bkey, 'app_version', str(mdata.get('app_version') or '')[:32], vr.app_version)
            col.cmp_field('backup_records', bkey, 'alembic_revision', str(db_info.get('alembic_revision') or '')[:64], vr.alembic_revision)
            col.cmp_field('backup_records', bkey, 'manifest_sha256', msha, vr.manifest_sha256)
            col.cmp_field('backup_records', bkey, 'total_bytes', int(metrics.get('total_bytes') or 0), int(vr.total_bytes))
            col.cmp_field('backup_records', bkey, 'file_count', int(metrics.get('file_count') or 0), int(vr.file_count))

        # Every DB backup record MUST have a corresponding manifest on disk!
        for rec_id, vr in sorted(br_by_id.items()):
            if rec_id not in seen_manifest_ids:
                col.add_diff(
                    'backup_records',
                    check='backup_manifest_missing_on_disk',
                    kind='extra_in_v3',
                    key={'backup_id': rec_id},
                    legacy=None,
                    v3=vr.manifest_sha256,
                )

    # Execute checks (in incremental mode, restrict strictly to date-scoped curve/FX/calendar domains!)
    if eff_scope != 'incremental':
        _run_domain(session, col, 'ledger_events', _chk_ledger_events)
        _run_domain(session, col, 'pos_actions', _chk_pos_actions)
        _run_domain(session, col, 'dca_plans', _chk_dca_plans)
        _run_domain(session, col, 'dca_executions', _chk_dca_execs)
        _run_domain(session, col, 'position_baselines', _chk_baselines)
        _run_domain(session, col, 'cash_balances', _chk_cash)
        _run_domain(session, col, 'fund_proxy_mappings', _chk_fund_proxies)
    _run_domain(session, col, 'portfolio_curve_days', _chk_main_curves)
    _run_domain(session, col, 'asset_curve_points', _chk_asset_curves)
    _run_domain(session, col, 'fx_snapshots', _chk_fx)
    _run_domain(session, col, 'daily_pnl', _chk_daily_pnl)
    if eff_scope != 'incremental':
        _run_domain(session, col, 'job_runs', _chk_job_runs)
        _run_domain(session, col, 'backup_records', _chk_backup_records)

    # Propagate curve-day unverified status to points domain if curve_days failed to read
    if col.domains.get('portfolio_curve_days', {}).get('status') == 'unverified':
        col.ensure_domain('portfolio_curve_points')['status'] = 'unverified'
        col.ensure_domain('portfolio_curve_points')['unverified_reason'] = col.domains['portfolio_curve_days'].get('unverified_reason')
    if col.domains.get('daily_pnl', {}).get('status') == 'unverified':
        col.ensure_domain('daily_pnl_assets')['status'] = 'unverified'
        col.ensure_domain('daily_pnl_assets')['unverified_reason'] = col.domains['daily_pnl'].get('unverified_reason')

    # Date-scoped checks with ZERO data anywhere must return `'unverified'`, NEVER false `'pass'`!
    if eff_scope in {'incremental', 'close_day'}:
        date_checked_total = sum(
            int((col.domains.get(dm) or {}).get('checked') or 0)
            for dm in ('portfolio_curve_days', 'portfolio_curve_points', 'asset_curve_points', 'fx_snapshots', 'daily_pnl', 'daily_pnl_assets')
        )
        if date_checked_total == 0:
            col.mark_unverified(
                'date_scope',
                f'日期 {sorted(date_filter_strs or [])} 无任何曲线/汇率/日历数据可供核验',
                kind='no_data',
            )

    # Three-state overall verdict (NEVER return `ok=True` when any domain is diff or unverified!)
    unverified_domains = sorted(k for k, v in col.domains.items() if v.get('status') == 'unverified')
    has_diff = any(v.get('status') == 'diff' for v in col.domains.values()) or col.total_diff_count > 0
    if has_diff:
        overall_status = 'diff'
        ok = False
    elif unverified_domains:
        overall_status = 'unverified'
        ok = False
    else:
        overall_status = 'pass'
        ok = True

    return {
        'ok': ok,
        'status': overall_status,
        'scope': eff_scope,
        'target_dates': sorted(date_filter_strs) if date_filter_strs else None,
        'checked_at': now().isoformat(),
        'read_only_verified': bool(read_only_verified),
        'total_diff_count': col.total_diff_count,
        'truncated_diff_count': col.truncated_diff_count,
        'unverified_domains': unverified_domains,
        'unsupported_fields': UNSUPPORTED_FIELDS,
        'domains': col.domains,
        'digest_summary': digest_summary,
        'diffs': col.diffs,
        'counts': counts,
        'daily_pnl_sum_by_currency': {k: _fmt_dec(v) for k, v in sorted(daily_pnl_sum_by_cur.items())},
        'active_events_qty_by_currency': {k: _fmt_dec(v) for k, v in sorted(active_ev_qty_by_cur.items())},
        'active_events_fee_by_currency': {k: _fmt_dec(v) for k, v in sorted(active_ev_fee_by_cur.items())},
    }


def run_readonly_v3_parity(
    engine,
    *,
    owner_filter: str | None = None,
    target_dates: set[str] | list[str] | None = None,
    scope: str = 'full',
    backups_dir: Path | None = None,
) -> dict[str, Any]:
    """Execute `verify_v3_parity` strictly inside a PostgreSQL `REPEATABLE READ READ ONLY` snapshot."""
    with engine.connect() as conn:
        conn.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY'))
        ro = conn.execute(text('SHOW transaction_read_only')).scalar()
        if str(ro).lower() != 'on':
            return {
                'ok': False,
                'status': 'unverified',
                'scope': scope,
                'target_dates': sorted(str(d)[:10] for d in target_dates) if target_dates else None,
                'checked_at': now().isoformat(),
                'read_only_verified': False,
                'total_diff_count': 0,
                'truncated_diff_count': 0,
                'unverified_domains': ['all'],
                'unsupported_fields': UNSUPPORTED_FIELDS,
                'domains': {'all': {'status': 'unverified', 'checked': 0, 'diff_count': 0, 'unverified_reason': 'transaction_read_only_not_enabled', 'unsupported_fields': []}},
                'digest_summary': {},
                'diffs': [{'check': 'read_only_snapshot_failed', 'domain': 'all', 'kind': 'error', 'key': 'transaction', 'legacy': 'on', 'v3': str(ro)}],
                'counts': {},
                'daily_pnl_sum_by_currency': {},
                'active_events_qty_by_currency': {},
                'active_events_fee_by_currency': {},
            }
        try:
            sess = SqlSession(bind=conn, expire_on_commit=False)
            try:
                return verify_v3_parity(
                    sess,
                    owner_filter=owner_filter,
                    target_dates=target_dates,
                    scope=scope,
                    backups_dir=backups_dir,
                    read_only_verified=True,
                )
            finally:
                sess.close()
        finally:
            conn.rollback()
