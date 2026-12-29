"""Daily PnL repository: independent legacy/v3 readers, switch routing, and strict shadow comparator.

Design invariants:
1. Legacy reader (`load_daily_pnl_range_legacy` / `load_all_daily_pnl_legacy`) reads ONLY
   `settings` rows with strict `pnlcal:{owner}:{CUR}:{YYYY-MM-DD}` keys and NEVER queries v3 tables.
2. Independent v3 reader (`load_daily_pnl_range_v3` / `load_all_daily_pnl_v3`) reads ONLY
   `daily_pnl` + `daily_pnl_assets` relational tables and NEVER queries legacy `settings`.
3. `compare_daily_pnl_datasets` compares missing/extra dates, missing values (`None` vs `0`),
   quality flags, schema/calculation/ledger versions, portfolio amounts & ledger components,
   and per-asset sets & amounts.
4. `run_readonly_daily_pnl_shadow_check` runs strictly inside a PostgreSQL
   `REPEATABLE READ READ ONLY` transaction with `autoflush=False`.
5. `load_daily_pnl_range` fixes a single read source (`legacy` or `v3`) per owner's
   `daily_pnl` B3 switch (defaulting to `legacy`, never writing shadow observations).
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import time
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.orm import Session as OrmSession

from .db import Setting, now, request_owner
from .v3_models import DailyPnlAssetRow, DailyPnlRow

BJ_TZ = ZoneInfo('Asia/Shanghai')
CAL_PREFIX = 'pnlcal'
MAX_DIFF_SAMPLES = 20

DailyPnlReadSource = Literal['legacy', 'v3']

_DECIMAL_FIELDS: tuple[str, ...] = (
    'opening_total',
    'closing_total',
    'net_flow',
    'net_pnl',
    'pnl',
    'unattributed_pnl',
    'opening_market_value',
    'closing_market_value',
    'cash_open',
    'cash_close',
    'in_transit_open',
    'in_transit_close',
)
_COMPONENT_FIELDS: tuple[str, ...] = (
    'trade_fees',
    'dividends',
    'standalone_fees',
    'withholding_tax',
)
_QUALITY_BOOL_FIELDS: tuple[str, ...] = (
    'is_provisional',
    'is_estimated',
    'has_proxy_estimate',
    'calendar_degraded',
    'settlement_allowed',
    'cash_conflict',
)
_QUALITY_INT_FIELDS: tuple[str, ...] = (
    'missing_count',
    'covered_count',
    'closed_count',
    'total_count',
)
_VERSION_FIELDS: tuple[str, ...] = (
    'schema',
    'calculation_version',
    'ledger_version',
    'fee_attribution_version',
)
_DAY_SOURCE_STR_FIELDS: tuple[str, ...] = (
    'granularity',
    'data_source',
)


def daily_pnl_setting_key(owner: str, currency: str, day_str: str) -> str:
    return f'{CAL_PREFIX}:{owner}:{currency.upper()}:{day_str}'


def _to_dec_opt(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, Decimal):
        if not val.is_finite():
            return None
        return Decimal(0) if val == 0 else val.normalize()
    if isinstance(val, (int, float)):
        try:
            d = Decimal(str(val))
            if not d.is_finite():
                return None
            return Decimal(0) if d == 0 else d.normalize()
        except InvalidOperation:
            return None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            d = Decimal(s)
            if not d.is_finite():
                return None
            return Decimal(0) if d == 0 else d.normalize()
        except InvalidOperation:
            return None
    return None


def _fmt_dec_opt(val: Any) -> str | None:
    d = _to_dec_opt(val)
    if d is None:
        return None
    return '0' if d == 0 else format(d, 'f')


def _dec_equal_opt(a: Any, b: Any) -> bool:
    """Strictly distinguish `None` (missing) from `0` (zero)."""
    da = _to_dec_opt(a)
    db = _to_dec_opt(b)
    if da is None and db is None:
        return True
    if (da is None) != (db is None):
        return False
    return da == db


def _parse_int_opt(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        s = val.strip()
        if s and (s.isdigit() or (s.startswith('-') and s[1:].isdigit())):
            return int(s)
    return None


def _parse_bool_opt(val: Any) -> bool | None:
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    return bool(val)


def _date_list(date_from: date, date_to: date) -> list[str]:
    span = (date_to - date_from).days
    if span < 0:
        return []
    return [(date_from + timedelta(days=offset)).isoformat() for offset in range(span + 1)]


def _asset_key_from_item(item: dict[str, Any]) -> str:
    return str(item.get('asset_key') or item.get('key') or item.get('symbol') or '').strip()[:160]


def _assemble_v3_daily_pnl_doc(
    main_row: DailyPnlRow,
    asset_rows: list[DailyPnlAssetRow],
) -> dict[str, Any]:
    """Reconstruct a daily PnL document strictly from `daily_pnl` + `daily_pnl_assets` rows."""
    raw_payload = main_row.payload if isinstance(main_row.payload, dict) else {}
    has_payload = bool(raw_payload)
    has_net_pnl_key = 'net_pnl' in raw_payload
    base = dict(raw_payload)
    cur = str(main_row.currency or '').upper()
    day_str = main_row.trading_date.isoformat()

    # Authoritative main-table columns always override payload duplicates (preserving None vs 0!)
    base['date'] = day_str
    base['currency'] = cur
    base['opening_total'] = _fmt_dec_opt(main_row.opening_total)
    base['closing_total'] = _fmt_dec_opt(main_row.closing_total)
    base['net_flow'] = _fmt_dec_opt(main_row.net_flow)
    if has_net_pnl_key:
        base['net_pnl'] = _fmt_dec_opt(main_row.net_pnl)
    elif has_payload:
        # Legacy pre-H2 payload without `net_pnl` key: NEVER promote price `pnl`
        # (which legacy dual-write may have copied into `main_row.net_pnl`) into `net_pnl`.
        base['net_pnl'] = None
    else:
        base['net_pnl'] = _fmt_dec_opt(main_row.net_pnl)

    # Reconstruct `assets` strictly from independent `daily_pnl_assets` child rows
    rebuilt_assets: list[dict[str, Any]] = []
    for ar in sorted(asset_rows, key=lambda r: (str(r.asset_key or ''), str(r.id or ''))):
        a_doc = dict(ar.payload) if isinstance(ar.payload, dict) else {}
        a_doc['asset_key'] = str(ar.asset_key or '')
        a_doc['symbol'] = str(ar.symbol or '')
        a_doc['pnl'] = _fmt_dec_opt(ar.pnl)
        mv_fmt = _fmt_dec_opt(ar.market_value)
        a_doc['market_value'] = mv_fmt
        if 'close_val' in a_doc:
            a_doc['close_val'] = mv_fmt
        rebuilt_assets.append(a_doc)
    base['assets'] = rebuilt_assets
    return base


def load_daily_pnl_range_legacy(
    session,
    owner: str,
    currency: str,
    date_from: date,
    date_to: date,
) -> dict[str, dict[str, Any] | None]:
    """Read legacy `pnlcal:{owner}:{CUR}:{YYYY-MM-DD}` docs strictly by exact full keys."""
    cur = currency.strip().upper()
    iso_days = _date_list(date_from, date_to)
    if not iso_days:
        return {}
    key_by_day = {d: daily_pnl_setting_key(owner, cur, d) for d in iso_days}
    rows = session.execute(
        select(Setting.key, Setting.value).where(Setting.key.in_(list(key_by_day.values())))
    )
    by_key = {k: dict(v) for k, v in rows if isinstance(v, dict)}
    return {d: by_key.get(key_by_day[d]) for d in iso_days}


def load_all_daily_pnl_legacy(
    session,
    owner: str,
    *,
    currency: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Read all legacy daily PnL docs for `owner` strictly isolated by exact parsed owner key."""
    cur_filter = currency.strip().upper() if currency else None
    if cur_filter and date_from is not None and date_to is not None:
        ranged = load_daily_pnl_range_legacy(session, owner, cur_filter, date_from, date_to)
        return {(cur_filter, d): doc for d, doc in ranged.items() if doc is not None}

    prefix = f'{CAL_PREFIX}:{owner}:{cur_filter}:' if cur_filter else f'{CAL_PREFIX}:{owner}:'
    stmt = select(Setting.key, Setting.value).where(Setting.key.startswith(prefix, autoescape=True))
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for key, val in session.execute(stmt):
        if not isinstance(val, dict):
            continue
        parts = str(key).split(':')
        if len(parts) < 4:
            continue
        parsed_day = parts[-1]
        parsed_cur = parts[-2].upper()
        parsed_owner = ':'.join(parts[1:-2])
        if parsed_owner != owner:
            continue
        if cur_filter and parsed_cur != cur_filter:
            continue
        try:
            d_obj = date.fromisoformat(parsed_day)
        except ValueError:
            continue
        if date_from is not None and d_obj < date_from:
            continue
        if date_to is not None and d_obj > date_to:
            continue
        out[(parsed_cur, parsed_day)] = dict(val)
    return out


def load_daily_pnl_range_v3(
    session,
    owner: str,
    currency: str,
    date_from: date,
    date_to: date,
) -> dict[str, dict[str, Any] | None]:
    """Read v3 `daily_pnl` + `daily_pnl_assets` rows strictly for one `(owner, currency, range)`."""
    cur = currency.strip().upper()
    iso_days = _date_list(date_from, date_to)
    if not iso_days:
        return {}

    main_rows = list(
        session.scalars(
            select(DailyPnlRow).where(
                DailyPnlRow.owner_id == owner,
                DailyPnlRow.currency == cur,
                DailyPnlRow.trading_date >= date_from,
                DailyPnlRow.trading_date <= date_to,
            )
        )
    )
    asset_rows = list(
        session.scalars(
            select(DailyPnlAssetRow).where(
                DailyPnlAssetRow.owner_id == owner,
                DailyPnlAssetRow.currency == cur,
                DailyPnlAssetRow.trading_date >= date_from,
                DailyPnlAssetRow.trading_date <= date_to,
            )
        )
    )
    assets_by_day: dict[str, list[DailyPnlAssetRow]] = defaultdict(list)
    for ar in asset_rows:
        assets_by_day[ar.trading_date.isoformat()].append(ar)

    docs_by_day: dict[str, dict[str, Any]] = {}
    for mr in main_rows:
        d_str = mr.trading_date.isoformat()
        docs_by_day[d_str] = _assemble_v3_daily_pnl_doc(mr, assets_by_day.get(d_str, []))
    return {d: docs_by_day.get(d) for d in iso_days}


def load_all_daily_pnl_v3(
    session,
    owner: str,
    *,
    currency: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Read all v3 `daily_pnl` + `daily_pnl_assets` docs for `owner` (NEVER touches `settings`)."""
    cur_filter = currency.strip().upper() if currency else None
    q_main = select(DailyPnlRow).where(DailyPnlRow.owner_id == owner)
    q_ast = select(DailyPnlAssetRow).where(DailyPnlAssetRow.owner_id == owner)
    if cur_filter:
        q_main = q_main.where(DailyPnlRow.currency == cur_filter)
        q_ast = q_ast.where(DailyPnlAssetRow.currency == cur_filter)
    if date_from is not None:
        q_main = q_main.where(DailyPnlRow.trading_date >= date_from)
        q_ast = q_ast.where(DailyPnlAssetRow.trading_date >= date_from)
    if date_to is not None:
        q_main = q_main.where(DailyPnlRow.trading_date <= date_to)
        q_ast = q_ast.where(DailyPnlAssetRow.trading_date <= date_to)

    main_rows = list(session.scalars(q_main))
    asset_rows = list(session.scalars(q_ast))
    assets_by_key: dict[tuple[str, str], list[DailyPnlAssetRow]] = defaultdict(list)
    for ar in asset_rows:
        assets_by_key[(str(ar.currency or '').upper(), ar.trading_date.isoformat())].append(ar)

    out: dict[tuple[str, str], dict[str, Any]] = {}
    for mr in main_rows:
        k = (str(mr.currency or '').upper(), mr.trading_date.isoformat())
        out[k] = _assemble_v3_daily_pnl_doc(mr, assets_by_key.get(k, []))

    # Surface orphan child rows (assets present in `daily_pnl_assets` with no parent `daily_pnl` row)
    for k, orphan_assets in sorted(assets_by_key.items()):
        if k not in out:
            cur, day_str = k
            out[k] = {
                'date': day_str,
                'currency': cur,
                '_orphan_assets_only': True,
                'assets': [
                    {
                        'asset_key': str(ar.asset_key or ''),
                        'symbol': str(ar.symbol or ''),
                        'pnl': _fmt_dec_opt(ar.pnl),
                        'market_value': _fmt_dec_opt(ar.market_value),
                    }
                    for ar in sorted(orphan_assets, key=lambda r: (str(r.asset_key or ''), str(r.id or '')))
                ],
            }
    return out


def resolve_daily_pnl_read_source(session, owner: str) -> DailyPnlReadSource:
    """Resolve the single fixed read source for `daily_pnl` (`legacy` by default, `v3` only when explicitly switched)."""
    from .v3_read_shadow import get_b3_read_switches

    mode = get_b3_read_switches(session, owner).get('daily_pnl', 'legacy')
    return 'v3' if mode == 'v3' else 'legacy'


def load_daily_pnl_range(
    session,
    owner: str,
    currency: str,
    date_from: date,
    date_to: date,
    *,
    source: DailyPnlReadSource | None = None,
) -> tuple[DailyPnlReadSource, dict[str, dict[str, Any] | None]]:
    """Read a single-currency date range from ONE fixed source (`legacy` or `v3`) without side effects."""
    eff_source: DailyPnlReadSource = source if source in {'legacy', 'v3'} else resolve_daily_pnl_read_source(session, owner)
    if eff_source == 'v3':
        return 'v3', load_daily_pnl_range_v3(session, owner, currency, date_from, date_to)
    return 'legacy', load_daily_pnl_range_legacy(session, owner, currency, date_from, date_to)


def compare_daily_pnl_datasets(
    legacy_docs: dict[tuple[str, str], dict[str, Any]],
    v3_docs: dict[tuple[str, str], dict[str, Any]],
) -> dict[str, Any]:
    """Compare legacy vs v3 daily PnL datasets across dates, amounts, nulls, quality, versions, and assets."""
    diffs: list[dict[str, Any]] = []
    total_diff_count = 0

    def add_diff(entry: dict[str, Any]) -> None:
        nonlocal total_diff_count
        total_diff_count += 1
        if len(diffs) < MAX_DIFF_SAMPLES:
            diffs.append(entry)

    all_keys = sorted(set(legacy_docs.keys()) | set(v3_docs.keys()))
    for cur, day_str in all_keys:
        bkey = f'{cur}:{day_str}'
        ldoc = legacy_docs.get((cur, day_str))
        vdoc = v3_docs.get((cur, day_str))

        if ldoc is not None and vdoc is None:
            add_diff({
                'kind': 'missing_in_v3',
                'key': bkey,
                'field': 'day',
                'legacy': ldoc.get('net_pnl', ldoc.get('pnl')),
                'v3': None,
            })
            continue
        if ldoc is None and vdoc is not None:
            add_diff({
                'kind': 'extra_in_v3',
                'key': bkey,
                'field': 'day',
                'legacy': None,
                'v3': vdoc.get('net_pnl', vdoc.get('pnl')),
            })
            continue

        assert ldoc is not None and vdoc is not None
        if vdoc.get('_orphan_assets_only'):
            add_diff({
                'kind': 'orphan_assets_in_v3',
                'key': bkey,
                'field': 'daily_pnl',
                'legacy': ldoc.get('status'),
                'v3': 'missing_parent_row',
            })
            continue

        # 1. Amounts & strict missing-value (None vs 0) comparison
        for fld in _DECIMAL_FIELDS:
            l_val = ldoc.get(fld)
            v_val = vdoc.get(fld)
            if not _dec_equal_opt(l_val, v_val):
                add_diff({
                    'kind': 'amount_mismatch',
                    'key': bkey,
                    'field': fld,
                    'legacy': _fmt_dec_opt(l_val),
                    'v3': _fmt_dec_opt(v_val),
                })

        # 2. Ledger components (dividends, trade_fees, standalone_fees, withholding_tax)
        l_comps = ldoc.get('ledger_components') if isinstance(ldoc.get('ledger_components'), dict) else None
        v_comps = vdoc.get('ledger_components') if isinstance(vdoc.get('ledger_components'), dict) else None
        if (l_comps is None) != (v_comps is None):
            add_diff({
                'kind': 'field_mismatch',
                'key': bkey,
                'field': 'ledger_components',
                'legacy': 'present' if l_comps is not None else None,
                'v3': 'present' if v_comps is not None else None,
            })
        elif l_comps is not None and v_comps is not None:
            for cfld in _COMPONENT_FIELDS:
                if not _dec_equal_opt(l_comps.get(cfld), v_comps.get(cfld)):
                    add_diff({
                        'kind': 'amount_mismatch',
                        'key': bkey,
                        'field': f'ledger_components.{cfld}',
                        'legacy': _fmt_dec_opt(l_comps.get(cfld)),
                        'v3': _fmt_dec_opt(v_comps.get(cfld)),
                    })

        # 3. Quality flags & counts
        l_status = str(ldoc.get('status') or '').strip().lower()
        v_status = str(vdoc.get('status') or '').strip().lower()
        if l_status != v_status:
            add_diff({
                'kind': 'quality_mismatch',
                'key': bkey,
                'field': 'status',
                'legacy': l_status,
                'v3': v_status,
            })
        for bfld in _QUALITY_BOOL_FIELDS:
            if _parse_bool_opt(ldoc.get(bfld)) != _parse_bool_opt(vdoc.get(bfld)):
                add_diff({
                    'kind': 'quality_mismatch',
                    'key': bkey,
                    'field': bfld,
                    'legacy': _parse_bool_opt(ldoc.get(bfld)),
                    'v3': _parse_bool_opt(vdoc.get(bfld)),
                })
        for ifld in _QUALITY_INT_FIELDS:
            if _parse_int_opt(ldoc.get(ifld)) != _parse_int_opt(vdoc.get(ifld)):
                add_diff({
                    'kind': 'quality_mismatch',
                    'key': bkey,
                    'field': ifld,
                    'legacy': _parse_int_opt(ldoc.get(ifld)),
                    'v3': _parse_int_opt(vdoc.get(ifld)),
                })

        # 4. Version & source metadata (schema, calculation_version, ledger_version, fee_attribution_version, granularity, data_source)
        for vfld in _VERSION_FIELDS:
            if _parse_int_opt(ldoc.get(vfld)) != _parse_int_opt(vdoc.get(vfld)):
                add_diff({
                    'kind': 'version_mismatch',
                    'key': bkey,
                    'field': vfld,
                    'legacy': _parse_int_opt(ldoc.get(vfld)),
                    'v3': _parse_int_opt(vdoc.get(vfld)),
                })
        for sfld in _DAY_SOURCE_STR_FIELDS:
            l_s = ldoc.get(sfld) if sfld in ldoc else None
            v_s = vdoc.get(sfld) if sfld in vdoc else None
            l_norm = str(l_s).strip() if isinstance(l_s, str) else l_s
            v_norm = str(v_s).strip() if isinstance(v_s, str) else v_s
            if (sfld in ldoc) != (sfld in vdoc) or l_norm != v_norm:
                add_diff({
                    'kind': 'field_mismatch',
                    'key': bkey,
                    'field': sfld,
                    'legacy': l_norm if sfld in ldoc else '<missing>',
                    'v3': v_norm if sfld in vdoc else '<missing>',
                })

        # 5. Asset set & per-asset amounts/nulls/quality
        leg_assets: dict[str, dict[str, Any]] = {}
        for item in ldoc.get('assets') or []:
            if isinstance(item, dict):
                ak = _asset_key_from_item(item)
                if ak:
                    leg_assets[ak] = item
        v3_assets: dict[str, dict[str, Any]] = {}
        for item in vdoc.get('assets') or []:
            if isinstance(item, dict):
                ak = _asset_key_from_item(item)
                if ak:
                    v3_assets[ak] = item

        for ak in sorted(set(leg_assets.keys()) | set(v3_assets.keys())):
            akey = f'{bkey}:{ak}'
            la = leg_assets.get(ak)
            va = v3_assets.get(ak)
            if la is not None and va is None:
                add_diff({
                    'kind': 'asset_missing_in_v3',
                    'key': akey,
                    'field': 'assets',
                    'legacy': la.get('pnl'),
                    'v3': None,
                })
                continue
            if la is None and va is not None:
                add_diff({
                    'kind': 'asset_extra_in_v3',
                    'key': akey,
                    'field': 'assets',
                    'legacy': None,
                    'v3': va.get('pnl'),
                })
                continue
            assert la is not None and va is not None

            if str(la.get('symbol') or '')[:60] != str(va.get('symbol') or '')[:60]:
                add_diff({
                    'kind': 'asset_field_mismatch',
                    'key': akey,
                    'field': 'symbol',
                    'legacy': str(la.get('symbol') or '')[:60],
                    'v3': str(va.get('symbol') or '')[:60],
                })
            if not _dec_equal_opt(la.get('pnl'), va.get('pnl')):
                add_diff({
                    'kind': 'asset_amount_mismatch',
                    'key': akey,
                    'field': 'pnl',
                    'legacy': _fmt_dec_opt(la.get('pnl')),
                    'v3': _fmt_dec_opt(va.get('pnl')),
                })
            l_mv = la.get('close_val') if la.get('close_val') is not None else la.get('market_value')
            v_mv = va.get('market_value') if va.get('market_value') is not None else va.get('close_val')
            if not _dec_equal_opt(l_mv, v_mv):
                add_diff({
                    'kind': 'asset_amount_mismatch',
                    'key': akey,
                    'field': 'market_value',
                    'legacy': _fmt_dec_opt(l_mv),
                    'v3': _fmt_dec_opt(v_mv),
                })
            if not _dec_equal_opt(la.get('quantity'), va.get('quantity')):
                add_diff({
                    'kind': 'asset_amount_mismatch',
                    'key': akey,
                    'field': 'quantity',
                    'legacy': _fmt_dec_opt(la.get('quantity')),
                    'v3': _fmt_dec_opt(va.get('quantity')),
                })
            if str(la.get('status') or '').strip().lower() != str(va.get('status') or '').strip().lower():
                add_diff({
                    'kind': 'asset_quality_mismatch',
                    'key': akey,
                    'field': 'status',
                    'legacy': la.get('status'),
                    'v3': va.get('status'),
                })
            if _parse_bool_opt(la.get('is_estimated')) != _parse_bool_opt(va.get('is_estimated')):
                add_diff({
                    'kind': 'asset_quality_mismatch',
                    'key': akey,
                    'field': 'is_estimated',
                    'legacy': _parse_bool_opt(la.get('is_estimated')),
                    'v3': _parse_bool_opt(va.get('is_estimated')),
                })
            if str(la.get('valuation_tier') or '') != str(va.get('valuation_tier') or ''):
                add_diff({
                    'kind': 'asset_quality_mismatch',
                    'key': akey,
                    'field': 'valuation_tier',
                    'legacy': la.get('valuation_tier'),
                    'v3': va.get('valuation_tier'),
                })
            # 6. 8.0 Fee attribution fields (strictly distinguish missing vs null vs 0 / [])
            for a_str_fld in ('fee_basis',):
                l_pres = a_str_fld in la
                v_pres = a_str_fld in va
                l_v = la.get(a_str_fld)
                v_v = va.get(a_str_fld)
                if l_pres != v_pres or (str(l_v).strip() if isinstance(l_v, str) else l_v) != (str(v_v).strip() if isinstance(v_v, str) else v_v):
                    add_diff({
                        'kind': 'asset_fee_mismatch',
                        'key': akey,
                        'field': a_str_fld,
                        'legacy': l_v if l_pres else '<missing>',
                        'v3': v_v if v_pres else '<missing>',
                    })
            if ('fee_attribution_version' in la) != ('fee_attribution_version' in va) or _parse_int_opt(la.get('fee_attribution_version')) != _parse_int_opt(va.get('fee_attribution_version')):
                add_diff({
                    'kind': 'asset_fee_mismatch',
                    'key': akey,
                    'field': 'fee_attribution_version',
                    'legacy': _parse_int_opt(la.get('fee_attribution_version')) if 'fee_attribution_version' in la else '<missing>',
                    'v3': _parse_int_opt(va.get('fee_attribution_version')) if 'fee_attribution_version' in va else '<missing>',
                })
            for a_dec_fld in ('embedded_cash_fee', 'separate_ledger_cash_fee'):
                l_pres = a_dec_fld in la
                v_pres = a_dec_fld in va
                if l_pres != v_pres or not _dec_equal_opt(la.get(a_dec_fld), va.get(a_dec_fld)):
                    add_diff({
                        'kind': 'asset_fee_mismatch',
                        'key': akey,
                        'field': a_dec_fld,
                        'legacy': _fmt_dec_opt(la.get(a_dec_fld)) if l_pres else '<missing>',
                        'v3': _fmt_dec_opt(va.get(a_dec_fld)) if v_pres else '<missing>',
                    })
            l_ev_pres = 'fee_evidence_keys' in la
            v_ev_pres = 'fee_evidence_keys' in va
            l_ev = sorted(str(x) for x in la['fee_evidence_keys']) if (l_ev_pres and isinstance(la.get('fee_evidence_keys'), list)) else la.get('fee_evidence_keys')
            v_ev = sorted(str(x) for x in va['fee_evidence_keys']) if (v_ev_pres and isinstance(va.get('fee_evidence_keys'), list)) else va.get('fee_evidence_keys')
            if l_ev_pres != v_ev_pres or l_ev != v_ev:
                add_diff({
                    'kind': 'asset_fee_mismatch',
                    'key': akey,
                    'field': 'fee_evidence_keys',
                    'legacy': l_ev if l_ev_pres else '<missing>',
                    'v3': v_ev if v_ev_pres else '<missing>',
                })

    return {
        'ok': total_diff_count == 0,
        'status': 'pass' if total_diff_count == 0 else 'diff',
        'diff_count': total_diff_count,
        'diffs': diffs,
        'total_legacy': len(legacy_docs),
        'total_v3': len(v3_docs),
    }


def run_readonly_daily_pnl_shadow_check(
    engine,
    owner: str,
    *,
    currency: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> dict[str, Any]:
    """Execute a strict `REPEATABLE READ READ ONLY` parallel legacy-vs-v3 daily_pnl comparison."""
    token = request_owner.set(owner)
    try:
        with engine.connect() as conn:
            conn = conn.execution_options(isolation_level='REPEATABLE READ', postgresql_readonly=True)
            with conn.begin():
                ro_flag = conn.execute(text('SHOW transaction_read_only')).scalar()
                if str(ro_flag or '').lower() != 'on':
                    raise RuntimeError(f'Expected READ ONLY transaction, got {ro_flag!r}')
                iso_flag = conn.execute(text('SHOW transaction_isolation')).scalar()
                if str(iso_flag or '').lower() != 'repeatable read':
                    raise RuntimeError(f'Expected REPEATABLE READ isolation, got {iso_flag!r}')

                with OrmSession(bind=conn, autoflush=False, expire_on_commit=False) as s:
                    t0 = time.perf_counter()
                    leg_docs = load_all_daily_pnl_legacy(
                        s,
                        owner,
                        currency=currency,
                        date_from=date_from,
                        date_to=date_to,
                    )
                    legacy_ms = (time.perf_counter() - t0) * 1000.0

                    t1 = time.perf_counter()
                    v3_docs = load_all_daily_pnl_v3(
                        s,
                        owner,
                        currency=currency,
                        date_from=date_from,
                        date_to=date_to,
                    )
                    v3_ms = (time.perf_counter() - t1) * 1000.0
    finally:
        request_owner.reset(token)

    cmp_res = compare_daily_pnl_datasets(leg_docs, v3_docs)
    return {
        **cmp_res,
        'domain': 'daily_pnl',
        'read_only_verified': True,
        'legacy_ms': round(legacy_ms, 3),
        'v3_ms': round(v3_ms, 3),
        'checked_at': now().astimezone(BJ_TZ).isoformat(),
    }
