"""A5 constituent disclosure storage, CSV import, and reusable multi-layer look-through engine.

Strict invariants:
- Public US ETF snapshots come strictly from traceable static JSON (`data/etf_constituents_static.json`),
  never from issuer web scraping.
- Private CSV/JSON imports are strictly owner-isolated (`scope='private', owner_id=owner`) with
  weight bounds (`0 < w <= 1`, per-parent sum `<= 1`), duplicate-row detection, and self-loop blocking.
- Multi-layer recursion (e.g., CN feeder fund -> target ETF -> underlying stocks) enforces cycle
  blocking, max depth (`<= 4`), explicit undisclosed share tracking, and weight conservation.
- Historical point-in-time queries (`as_of`) ONLY use disclosures where `disclosed_at <= as_of`.
- `FundProxyMappingRow` is surfaced strictly as a valuation-proxy association cue and NEVER
  fabricated into actual look-through holding weights.
"""
from __future__ import annotations

from collections import defaultdict
import csv
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from functools import lru_cache
import io
import json
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import and_, delete, or_, select

from .. import daily_pnl_repo, db, manual_holdings, pnl_calendar, portfolio_insights
from ..v3_models import FundProxyMappingRow
from .schemas import (
    CALCULATION_VERSION,
    ConstituentBatchSummary,
    ConstituentDeleteRequest,
    ConstituentDeleteResponse,
    ConstituentImportRequest,
    ConstituentImportResponse,
    HoldingsSource,
    LookthroughExposureItem,
    LookthroughPathItem,
    LookthroughResponse,
    LookthroughUndisclosedItem,
    ProxyAssociationItem,
)
from .snapshot import run_readonly_analytics_session

BJ_TZ = ZoneInfo('Asia/Shanghai')
STATIC_SNAPSHOT_PATH = Path(__file__).resolve().parents[1] / 'data' / 'etf_constituents_static.json'
WEIGHT_SUM_TOLERANCE = Decimal('0.0001')
MAX_LOOKTHROUGH_DEPTH = 4
KNOWN_POOLED_US_ETFS = frozenset({
    'SPY', 'VOO', 'IVV', 'SPLG', 'QQQ', 'QQQM', 'SGOV', 'BIL', 'SHV',
    'VT', 'VTI', 'VXUS', 'VEA', 'VWO', 'SCHD', 'VIG', 'VYM', 'IWM',
    'DIA', 'TLT', 'IEF', 'SHY', 'BND', 'AGG', 'GLD', 'IAU', 'SLV',
    'IBIT', 'FBTC', 'ARKK', 'XLF', 'XLK', 'XLE', 'XLV', 'SOXX', 'SMH',
})


def _fmt_dec(val: Decimal | None, places: int | None = None) -> str | None:
    if val is None:
        return None
    if places is not None:
        q = Decimal('1').scaleb(-places)
        val = val.quantize(q, rounding=ROUND_HALF_UP)
    if val == 0:
        return '0'
    return format(val.normalize(), 'f')


def _parse_weight(raw: Any) -> Decimal:
    text = str(raw or '').strip()
    if not text:
        raise ValueError('权重不能为空。')
    is_pct = text.endswith('%')
    if is_pct:
        text = text[:-1].strip()
    try:
        d = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f'权重格式无效：{raw!r}') from exc
    if not d.is_finite():
        raise ValueError(f'权重数值无效：{raw!r}')
    if is_pct:
        d = d / Decimal('100')
    if d <= 0 or d > Decimal('1'):
        raise ValueError(f'单条权重必须位于 (0, 1]（或 (0%, 100%]），收到：{raw!r}')
    return d


def _parse_iso_date(raw: Any, label: str = '日期') -> date:
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    s = str(raw or '').strip()
    if not s:
        raise ValueError(f'{label}不能为空。')
    try:
        return date.fromisoformat(s[:10])
    except ValueError as exc:
        raise ValueError(f'{label}格式无效（需 YYYY-MM-DD）：{raw!r}') from exc


def _parse_dt_utc(raw: Any, fallback_date: date | None = None) -> datetime:
    if isinstance(raw, datetime):
        dt = raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    if isinstance(raw, date):
        return datetime(raw.year, raw.month, raw.day, 23, 59, 59, tzinfo=BJ_TZ).astimezone(timezone.utc)
    s = str(raw or '').strip()
    if not s:
        if fallback_date is not None:
            return datetime(fallback_date.year, fallback_date.month, fallback_date.day, 23, 59, 59, tzinfo=BJ_TZ).astimezone(timezone.utc)
        return datetime.now(timezone.utc)
    try:
        dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        d = _parse_iso_date(s, '披露时间')
        return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=BJ_TZ).astimezone(timezone.utc)


def _as_of_cutoff_utc(as_of: date | datetime | None) -> tuple[datetime, str]:
    now_utc = datetime.now(timezone.utc)
    if as_of is None:
        return now_utc, now_utc.isoformat()
    if isinstance(as_of, datetime):
        dt = as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
        dt_utc = dt.astimezone(timezone.utc)
        return min(dt_utc, now_utc), dt_utc.isoformat()
    # Date cutoff: end of Beijing day, clamped to now_utc so disclosures published later today never leak early
    dt_utc = datetime.combine(as_of, time(23, 59, 59), tzinfo=BJ_TZ).astimezone(timezone.utc)
    return min(dt_utc, now_utc), as_of.isoformat()


def normalize_instrument_key(raw: str) -> str:
    """Normalize a parent or child key while preserving canonical `kind:market:currency:symbol` casing."""
    text = str(raw or '').strip()
    if not text:
        return ''
    parts = [p.strip() for p in text.split(':')]
    if len(parts) == 4:
        return f'{parts[0].lower()}:{parts[1].upper()}:{parts[2].upper()}:{parts[3].upper()}'
    return text.upper()


def extract_symbol_from_key(key: str) -> str:
    parts = key.split(':')
    return parts[-1] if parts else key


@dataclass(frozen=True)
class _DisclosureEntry:
    scope: str  # 'public' | 'private'
    parent_key: str
    report_date: date
    disclosed_at: datetime
    source: str
    version: int
    children: tuple[tuple[str, str, str, Decimal], ...]  # (child_key, child_symbol, child_name, weight)
    fund_name: str | None = None
    issuer: str | None = None


@dataclass(frozen=True)
class HoldingsResolution:
    holdings: list[dict[str, Any]]
    cash: Decimal
    holdings_as_of: str
    holdings_source: HoldingsSource
    available: bool
    reason: str | None = None
    warnings: tuple[str, ...] = ()


def _is_pooled_instrument(
    holding: dict[str, Any],
    h_key: str,
    h_sym: str,
    proxy_by_code: dict[str, Any],
) -> bool:
    """Return True when a holding is a pooled vehicle (ETF / mutual fund) whose underlying weights require disclosure."""
    atype = str(holding.get('asset_type') or '').strip().lower()
    cat = str(holding.get('display_category') or '').strip().lower()
    if atype in {'etf', 'fund'} or cat in {'etf', 'fund'}:
        return True
    if h_key.startswith(('etf:', 'fund:')):
        return True
    if h_sym in proxy_by_code:
        return True
    if h_sym in KNOWN_POOLED_US_ETFS:
        return True
    # CN exchange-traded funds (51xxxx / 56xxxx / 58xxxx / 159xxx)
    bare = h_sym.split('.', 1)[0]
    if len(bare) == 6 and bare.isdigit() and bare.startswith(('51', '56', '58', '159')):
        return True
    return False


@lru_cache(maxsize=1)
def load_static_constituent_catalog() -> dict[str, list[_DisclosureEntry]]:
    """Load independently verifiable single-fund static ETF snapshots from local JSON (zero scraping, zero cross-fund aliasing)."""
    if not STATIC_SNAPSHOT_PATH.exists():
        return {}
    raw = json.loads(STATIC_SNAPSHOT_PATH.read_text(encoding='utf-8'))
    by_parent: dict[str, list[_DisclosureEntry]] = defaultdict(list)
    for snap in raw.get('snapshots') or []:
        primary_parent = normalize_instrument_key(snap['parent_key'])
        primary_sym = extract_symbol_from_key(primary_parent)
        aliases = [normalize_instrument_key(a) for a in (snap.get('parent_aliases') or [])]
        for alias in aliases:
            if alias and extract_symbol_from_key(alias) != primary_sym:
                raise ValueError(
                    f'静态成分快照禁止跨基金共用权重：{primary_parent} 不得别名映射到 {alias}。'
                )
        r_date = _parse_iso_date(snap['report_date'], 'report_date')
        d_at = _parse_dt_utc(snap['disclosed_at'], r_date)
        src = str(snap['source'])
        ver = int(snap.get('version', 1))
        fund_name = str(snap.get('fund_name') or '').strip() or None
        issuer = str(snap.get('issuer') or '').strip() or None
        children = tuple(
            (
                normalize_instrument_key(c['child_key']),
                str(c.get('child_symbol') or extract_symbol_from_key(c['child_key'])).strip().upper(),
                str(c.get('child_name') or '').strip(),
                _parse_weight(c['weight']),
            )
            for c in (snap.get('constituents') or [])
        )
        for pkey in [primary_parent, *aliases]:
            if not pkey:
                continue
            by_parent[pkey].append(
                _DisclosureEntry(
                    scope='public',
                    parent_key=pkey,
                    report_date=r_date,
                    disclosed_at=d_at,
                    source=src,
                    version=ver,
                    children=children,
                    fund_name=fund_name,
                    issuer=issuer,
                )
            )
    return dict(by_parent)


def _parse_csv_rows(
    csv_text: str,
    *,
    default_parent: str | None,
    default_report_date: date | None,
    default_disclosed_at: datetime | None,
) -> list[dict[str, Any]]:
    cleaned = csv_text.lstrip('\ufeff').strip()
    if not cleaned:
        raise ValueError('CSV 内容为空。')
    reader = csv.DictReader(io.StringIO(cleaned))
    if not reader.fieldnames:
        raise ValueError('CSV 缺少表头行。')
    header_map = {str(h or '').strip().lower(): h for h in reader.fieldnames if h}

    def _pick(row: dict[str, Any], *aliases: str) -> str:
        for a in aliases:
            orig = header_map.get(a)
            if orig is not None and row.get(orig) not in (None, ''):
                return str(row[orig]).strip()
        return ''

    parsed: list[dict[str, Any]] = []
    for idx, row in enumerate(reader, start=2):
        if not any(str(v or '').strip() for v in row.values()):
            continue
        p_raw = _pick(row, 'parent_key', 'parent', 'etf_key', 'fund_key', 'parent_symbol') or (default_parent or '')
        c_raw = _pick(row, 'child_key', 'child', 'constituent_key', 'holding_key', 'child_symbol', 'symbol', 'ticker')
        c_sym = _pick(row, 'child_symbol', 'symbol', 'ticker')
        c_name = _pick(row, 'child_name', 'name', 'holding_name')
        w_raw = _pick(row, 'weight', 'weight_pct', 'ratio', 'allocation')
        rd_raw = _pick(row, 'report_date', 'as_of', 'period')
        da_raw = _pick(row, 'disclosed_at', 'published_at', 'visible_at')

        if not p_raw:
            raise ValueError(f'第 {idx} 行缺少 parent_key。')
        if not c_raw:
            raise ValueError(f'第 {idx} 行缺少 child_key / symbol。')
        if not w_raw:
            raise ValueError(f'第 {idx} 行缺少 weight。')
        rd = _parse_iso_date(rd_raw, f'第 {idx} 行 report_date') if rd_raw else default_report_date
        if rd is None:
            raise ValueError(f'第 {idx} 行缺少 report_date（且未提供默认报告期）。')
        da = _parse_dt_utc(da_raw, rd) if da_raw else (default_disclosed_at or _parse_dt_utc(None, rd))

        p_key = normalize_instrument_key(p_raw)
        c_key = normalize_instrument_key(c_raw)
        parsed.append(
            {
                'line': idx,
                'parent_key': p_key,
                'child_key': c_key,
                'child_symbol': (c_sym or extract_symbol_from_key(c_key)).upper(),
                'child_name': c_name,
                'weight': _parse_weight(w_raw),
                'report_date': rd,
                'disclosed_at': da,
            }
        )
    if not parsed:
        raise ValueError('CSV 未解析出有效成分行。')
    return parsed


def import_private_constituents(
    owner: str,
    body: ConstituentImportRequest,
) -> ConstituentImportResponse:
    """Validate and persist owner-isolated private constituent disclosures (`scope='private'`)."""
    raw_rows: list[dict[str, Any]] = []
    try:
        if body.csv_text:
            raw_rows.extend(
                _parse_csv_rows(
                    body.csv_text,
                    default_parent=body.parent_key,
                    default_report_date=body.report_date,
                    default_disclosed_at=body.disclosed_at,
                )
            )
        if body.items:
            for idx, item in enumerate(body.items, start=1):
                rd = item.report_date or body.report_date
                if rd is None:
                    raise ValueError(f'第 {idx} 条记录缺少 report_date。')
                da = _parse_dt_utc(item.disclosed_at or body.disclosed_at, rd)
                p_key = normalize_instrument_key(item.parent_key)
                c_key = normalize_instrument_key(item.child_key)
                raw_rows.append(
                    {
                        'line': idx,
                        'parent_key': p_key,
                        'child_key': c_key,
                        'child_symbol': (item.child_symbol or extract_symbol_from_key(c_key)).strip().upper(),
                        'child_name': item.child_name.strip(),
                        'weight': _parse_weight(item.weight),
                        'report_date': rd,
                        'disclosed_at': da,
                    }
                )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    if not raw_rows:
        raise HTTPException(status_code=422, detail='请提供 csv_text 或 items 成分数据。')

    # Group by (parent_key, report_date), check self-loops, duplicates & total weight <= 1!
    grouped: dict[tuple[str, date], list[dict[str, Any]]] = defaultdict(list)
    duplicates: list[str] = []
    seen_pairs: set[tuple[str, str, date]] = set()
    for r in raw_rows:
        if r['parent_key'] == r['child_key']:
            raise HTTPException(status_code=422, detail=f'检测到自循环成分：{r["parent_key"]} 不能包含自身。')
        disclosed_bj_date = r['disclosed_at'].astimezone(BJ_TZ).date()
        if r['report_date'] > disclosed_bj_date:
            raise HTTPException(
                status_code=422,
                detail=(
                    f'报告期（{r["report_date"].isoformat()}）不能晚于披露时间'
                    f'（北京时间 {disclosed_bj_date.isoformat()}），已拒绝导入。'
                ),
            )
        sig = (r['parent_key'], r['child_key'], r['report_date'])
        if sig in seen_pairs:
            duplicates.append(f'{r["parent_key"]} -> {r["child_key"]} ({r["report_date"].isoformat()})')
        else:
            seen_pairs.add(sig)
        grouped[(r['parent_key'], r['report_date'])].append(r)

    if duplicates:
        raise HTTPException(
            status_code=422,
            detail=f'检测到重复成分行（请合并或去重后导入）：{", ".join(duplicates[:10])}',
        )

    warnings: list[str] = []
    batches_summary: list[ConstituentBatchSummary] = []

    with localcontext() as ctx:
        ctx.prec = 38
        for (p_key, rd), grp in sorted(grouped.items()):
            w_sum = sum((g['weight'] for g in grp), Decimal(0))
            if w_sum > Decimal('1') + WEIGHT_SUM_TOLERANCE:
                raise HTTPException(
                    status_code=422,
                    detail=f'{p_key} ({rd.isoformat()}) 权重合计 {_fmt_dec(w_sum, 6)} 超过 100%，已拒绝导入。',
                )
            undisclosed = max(Decimal(0), Decimal('1') - w_sum)
            if undisclosed > Decimal('0.0001'):
                warnings.append(
                    f'{p_key} ({rd.isoformat()}) 已披露权重合计 {_fmt_dec(w_sum * 100, 2)}%，剩余 {_fmt_dec(undisclosed * 100, 2)}% 将单列为未披露份额。'
                )
            latest_da = max(g['disclosed_at'] for g in grp)
            batches_summary.append(
                ConstituentBatchSummary(
                    scope='private',
                    parent_key=p_key,
                    report_date=rd.isoformat(),
                    disclosed_at=latest_da.isoformat(),
                    source=body.source,
                    version=body.version,
                    row_count=len(grp),
                    disclosed_weight_sum=_fmt_dec(w_sum, 6) or '0',
                    undisclosed_weight=_fmt_dec(undisclosed, 6) or '0',
                )
            )

    with db.Session.begin() as s:
        for (p_key, rd), grp in grouped.items():
            if body.replace_existing:
                s.execute(
                    delete(db.InstrumentConstituent).where(
                        db.InstrumentConstituent.scope == 'private',
                        db.InstrumentConstituent.owner_id == owner,
                        db.InstrumentConstituent.parent_key == p_key,
                        db.InstrumentConstituent.report_date == rd,
                        db.InstrumentConstituent.source == body.source,
                        db.InstrumentConstituent.version == body.version,
                    )
                )
            for g in grp:
                s.add(
                    db.InstrumentConstituent(
                        scope='private',
                        owner_id=owner,
                        parent_key=p_key,
                        child_key=g['child_key'],
                        child_symbol=g['child_symbol'],
                        child_name=g['child_name'],
                        weight=g['weight'],
                        report_date=rd,
                        disclosed_at=g['disclosed_at'],
                        source=body.source,
                        version=body.version,
                        payload={'imported_via': 'api_private_import'},
                    )
                )

    return ConstituentImportResponse(
        imported_rows=len(raw_rows),
        batches=batches_summary,
        warnings=warnings,
    )


def delete_private_constituents(owner: str, body: ConstituentDeleteRequest) -> ConstituentDeleteResponse:
    """Delete ONLY owner's own private constituent batch (never touches public rows or other owners)."""
    p_key = normalize_instrument_key(body.parent_key)
    with db.Session.begin() as s:
        res = s.execute(
            delete(db.InstrumentConstituent).where(
                db.InstrumentConstituent.scope == 'private',
                db.InstrumentConstituent.owner_id == owner,
                db.InstrumentConstituent.parent_key == p_key,
                db.InstrumentConstituent.report_date == body.report_date,
                db.InstrumentConstituent.source == body.source,
                db.InstrumentConstituent.version == body.version,
            )
        )
        deleted = int(res.rowcount or 0)
    return ConstituentDeleteResponse(deleted_rows=deleted)


def _is_disclosure_visible(entry: _DisclosureEntry, cutoff_utc: datetime) -> bool:
    """Return True only when disclosure is visible at `cutoff_utc` and its report_date is not in the future."""
    cutoff_bj_date = cutoff_utc.astimezone(BJ_TZ).date()
    disclosed_bj_date = entry.disclosed_at.astimezone(BJ_TZ).date()
    return (
        entry.disclosed_at <= cutoff_utc
        and entry.report_date <= cutoff_bj_date
        and entry.report_date <= disclosed_bj_date
    )


def _load_db_disclosures_readonly(
    session,
    owner: str,
    cutoff_utc: datetime,
    parent_key_filter: str | None = None,
) -> dict[str, list[_DisclosureEntry]]:
    """Query `instrument_constituents` strictly filtered by visibility (`disclosed_at <= cutoff_utc`, `report_date <= cutoff_bj_date`) & owner."""
    cutoff_bj_date = cutoff_utc.astimezone(BJ_TZ).date()
    stmt = select(db.InstrumentConstituent).where(
        db.InstrumentConstituent.disclosed_at <= cutoff_utc,
        db.InstrumentConstituent.report_date <= cutoff_bj_date,
        or_(
            db.InstrumentConstituent.scope == 'public',
            and_(
                db.InstrumentConstituent.scope == 'private',
                db.InstrumentConstituent.owner_id == owner,
            ),
        ),
    )
    if parent_key_filter:
        stmt = stmt.where(db.InstrumentConstituent.parent_key == normalize_instrument_key(parent_key_filter))

    rows = list(session.scalars(stmt).all())
    grouped: dict[tuple[str, str, date, str, int], list[db.InstrumentConstituent]] = defaultdict(list)
    for r in rows:
        grouped[(r.scope, r.parent_key, r.report_date, r.source, r.version)].append(r)

    by_parent: dict[str, list[_DisclosureEntry]] = defaultdict(list)
    for (sc, pk, rd, src, ver), grp in grouped.items():
        latest_da = max(r.disclosed_at for r in grp)
        children = tuple(
            (r.child_key, r.child_symbol or extract_symbol_from_key(r.child_key), r.child_name or '', Decimal(r.weight))
            for r in sorted(grp, key=lambda x: (-Decimal(x.weight), x.child_key))
        )
        entry = _DisclosureEntry(
            scope=sc,
            parent_key=pk,
            report_date=rd,
            disclosed_at=latest_da,
            source=src,
            version=ver,
            children=children,
        )
        if _is_disclosure_visible(entry, cutoff_utc):
            by_parent[pk].append(entry)
    return dict(by_parent)


def _candidate_parent_keys(parent_key: str) -> list[str]:
    """Build ordered lookup aliases for `parent_key` (canonical key -> sibling kind/market -> bare symbol)."""
    keys = [parent_key]
    parts = parent_key.split(':')
    if len(parts) == 4:
        kind, mkt, cur, sym = parts
        if kind in {'stock', 'etf'}:
            alt_kind = 'etf' if kind == 'stock' else 'stock'
            keys.append(f'{alt_kind}:{mkt}:{cur}:{sym}')
        if mkt == 'FUND_CN':
            keys.append(f'{kind}:CN:{cur}:{sym}')
        elif mkt == 'CN' and kind == 'fund':
            keys.append(f'fund:FUND_CN:{cur}:{sym}')
        if sym:
            keys.append(sym)
    return list(dict.fromkeys(keys))


def _select_best_disclosure(
    parent_key: str,
    db_map: dict[str, list[_DisclosureEntry]],
    static_map: dict[str, list[_DisclosureEntry]],
    cutoff_utc: datetime,
) -> _DisclosureEntry | None:
    """Select the single point-in-time disclosure for `parent_key`:
    owner private > DB public > static snapshot, preferring latest (disclosed_at, report_date, version).
    """
    candidates: list[_DisclosureEntry] = []
    for k in _candidate_parent_keys(parent_key):
        for e in db_map.get(k, ()):
            if _is_disclosure_visible(e, cutoff_utc):
                candidates.append(e)
        for e in static_map.get(k, ()):
            if _is_disclosure_visible(e, cutoff_utc):
                candidates.append(e)

    if not candidates:
        return None

    def _rank(e: _DisclosureEntry):
        # Private owner override beats public DB, which beats static snapshot
        tier = 2 if e.scope == 'private' else (0 if e.source.startswith('static_snapshot:') else 1)
        exact_match = 2 if e.parent_key == parent_key else (1 if ':' in e.parent_key else 0)
        return (tier, exact_match, e.disclosed_at, e.report_date, e.version)

    return max(candidates, key=_rank)


def list_visible_constituents(
    owner: str,
    *,
    parent_key: str | None = None,
    as_of: date | datetime | None = None,
) -> list[ConstituentBatchSummary]:
    """List visible constituent disclosure batches (private + public + static) strictly read-only."""
    cutoff_utc, _ = _as_of_cutoff_utc(as_of)
    static_map = load_static_constituent_catalog()

    def _run(session) -> list[ConstituentBatchSummary]:
        db_map = _load_db_disclosures_readonly(session, owner, cutoff_utc, parent_key)
        seen_sigs: set[tuple[str, str, date, str, int]] = set()
        out: list[ConstituentBatchSummary] = []

        def _append_entry(e: _DisclosureEntry) -> None:
            sig = (e.scope, e.parent_key, e.report_date, e.source, e.version)
            if sig in seen_sigs:
                return
            seen_sigs.add(sig)
            w_sum = sum((c[3] for c in e.children), Decimal(0))
            undis = max(Decimal(0), Decimal('1') - w_sum)
            out.append(
                ConstituentBatchSummary(
                    scope='private' if e.scope == 'private' else 'public',
                    parent_key=e.parent_key,
                    fund_name=e.fund_name,
                    issuer=e.issuer,
                    report_date=e.report_date.isoformat(),
                    disclosed_at=e.disclosed_at.isoformat(),
                    source=e.source,
                    version=e.version,
                    row_count=len(e.children),
                    disclosed_weight_sum=_fmt_dec(w_sum, 6) or '0',
                    undisclosed_weight=_fmt_dec(undis, 6) or '0',
                )
            )

        for entries in db_map.values():
            for e in entries:
                _append_entry(e)
        norm_filter = normalize_instrument_key(parent_key) if parent_key else None
        for pk, entries in static_map.items():
            if norm_filter and pk != norm_filter:
                continue
            for e in entries:
                if _is_disclosure_visible(e, cutoff_utc):
                    _append_entry(e)

        out.sort(key=lambda b: (0 if b.scope == 'private' else 1, b.parent_key, b.report_date), reverse=False)
        return out

    return run_readonly_analytics_session(owner, _run)


def _is_strict_int(val: Any) -> bool:
    """Return True only for genuine `int` values (rejects `bool`, `str`, `float`, `None`)."""
    return type(val) is int


def _parse_dec_opt(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def _check_settled_daily_doc(doc: dict[str, Any]) -> str | None:
    """Return a rejection code if `doc` is conflicted, unsettled, provisional, or contains unsettled in-transit balances."""
    st = str(doc.get('status') or '').strip().lower()
    missing_cnt = int(doc.get('missing_count') or 0)
    if bool(doc.get('cash_conflict')):
        return 'cash_conflict'
    if doc.get('settlement_allowed') is False or bool(doc.get('calendar_degraded')):
        return 'settlement_not_allowed'
    if bool(doc.get('is_provisional')) or bool(doc.get('has_proxy_estimate')) or st == 'provisional':
        return 'unsettled_historical_snapshot'
    if doc.get('pending_verification'):
        return 'unsettled_historical_snapshot'
    in_transit_close = _parse_dec_opt(doc.get('in_transit_close'))
    if (in_transit_close is not None and in_transit_close > Decimal('0.000001')) or bool(doc.get('in_transit_items')):
        return 'in_transit_unsettled'
    if missing_cnt > 0 or st not in {'final', 'closed'}:
        return 'incomplete_historical_snapshot'
    return None


def _extract_holdings_from_daily_doc(
    doc: dict[str, Any],
    currency: str,
) -> tuple[bool, list[dict[str, Any]], Decimal, str | None]:
    """Extract complete point-in-time holdings & closing cash from a verified settled daily_pnl doc.

    Strict invariants:
    - Refuses conflicted, unsettled, provisional, calendar-degraded, or in-transit docs.
    - Refuses legacy fine-settlement records lacking explicit closing `market_value` on ANY asset
      (even when opening `quantity` is 0, so same-day buys are NEVER misclassified as cash!).
    - Refuses summary mismatches between per-asset `market_value` sum, `closing_market_value`,
      `cash_close`, and `closing_total`.
    """
    settle_err = _check_settled_daily_doc(doc)
    if settle_err is not None:
        return False, [], Decimal(0), settle_err

    closing_total = _parse_dec_opt(doc.get('closing_total'))
    if closing_total is None or closing_total < 0:
        return False, [], Decimal(0), 'missing_closing_total'

    raw_assets = doc.get('assets')
    if not isinstance(raw_assets, list):
        return False, [], Decimal(0), 'missing_assets_list'

    holdings: list[dict[str, Any]] = []
    mkt_sum = Decimal(0)
    for item in raw_assets:
        if not isinstance(item, dict):
            return False, [], Decimal(0), 'invalid_asset_entry'
        st = str(item.get('status') or '').strip().lower()
        if st not in {'ok', 'closed', ''}:
            return False, [], Decimal(0), 'unsettled_asset_entry'

        raw_mv = item.get('market_value')
        mv = _parse_dec_opt(raw_mv)
        if mv is None:
            # Missing closing market_value (e.g. legacy fine settlement with opening quantity only) ->
            # NEVER assume 0 or skip when opening quantity == 0; force read-only replay or degrade!
            return False, [], Decimal(0), 'missing_asset_market_value'
        if mv < 0:
            return False, [], Decimal(0), 'negative_asset_market_value'
        if mv <= Decimal('0.00000001'):
            continue

        akey = str(item.get('asset_key') or '').strip()
        sym = str(item.get('symbol') or extract_symbol_from_key(akey)).strip().upper()
        if not akey:
            atype_raw = str(item.get('asset_type') or 'stock').strip().lower()
            mkt_raw = str(item.get('market') or 'US').strip().upper()
            akey = f'{atype_raw}:{mkt_raw}:{currency}:{sym}'
        holdings.append(
            {
                'key': akey,
                'symbol': sym,
                'name': str(item.get('name') or '').strip(),
                'asset_type': str(item.get('asset_type') or '').strip().lower(),
                'display_category': str(item.get('display_category') or item.get('asset_type') or '').strip().lower(),
                'market': str(item.get('market') or '').strip().upper(),
                'known_value': _fmt_dec(mv, 8) or '0',
            }
        )
        mkt_sum += mv

    summary_tol = Decimal('0.02')
    doc_closing_mv = _parse_dec_opt(doc.get('closing_market_value'))
    if doc_closing_mv is not None and abs(mkt_sum - doc_closing_mv) > summary_tol:
        return False, [], Decimal(0), 'summary_mismatch'

    doc_cash_close = _parse_dec_opt(doc.get('cash_close'))
    if doc_cash_close is not None:
        if doc_cash_close < -summary_tol:
            return False, [], Decimal(0), 'cash_conflict'
        if abs((mkt_sum + doc_cash_close) - closing_total) > summary_tol:
            return False, [], Decimal(0), 'summary_mismatch'
        cash = Decimal(0) if abs(doc_cash_close) < Decimal('0.000001') else doc_cash_close
    else:
        cash = closing_total - mkt_sum
        if cash < -summary_tol:
            return False, [], Decimal(0), 'summary_mismatch'
        if abs(cash) < Decimal('0.000001'):
            cash = Decimal(0)

    return True, holdings, cash, None


def resolve_holdings_for_as_of(
    session,
    owner: str,
    *,
    currency: str,
    as_of: date | datetime | None = None,
) -> HoldingsResolution:
    """Load holdings strictly aligned with `as_of`:
    - `as_of is None` or `as_of == today_bj`: current portfolio snapshot.
    - `as_of > today_bj` (or future datetime): 422 rejected (no future queries).
    - `as_of < today_bj`: verified settled daily calendar doc or pure read-only historical replay on `as_of`;
      NEVER substitutes current holdings when historical holdings are unrecoverable, conflicted, unsettled,
      or missing closing market-value evidence!
    """
    from . import backfill as bf

    cur = currency.upper()
    today_bj = pnl_calendar.bj_today()
    now_utc = datetime.now(timezone.utc)
    target_day: date | None
    if as_of is None:
        target_day = None
    elif isinstance(as_of, datetime):
        dt = as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
        dt_utc = dt.astimezone(timezone.utc)
        if dt_utc > now_utc:
            raise HTTPException(
                status_code=422,
                detail=f'as_of 时间（{dt_utc.isoformat()}）不能晚于当前时间。',
            )
        target_day = dt_utc.astimezone(BJ_TZ).date()
    else:
        target_day = as_of

    if target_day is not None and target_day > today_bj:
        raise HTTPException(
            status_code=422,
            detail=f'as_of 日期（{target_day.isoformat()}）不能晚于当前日期（{today_bj.isoformat()}）。',
        )

    if target_day is None or target_day == today_bj:
        from .. import main as app_main

        tok = db.request_owner.set(owner)
        try:
            snap = app_main.portfolio_snapshot(session)
            hv = manual_holdings.build_holding_view(session, snap)
            ins = portfolio_insights.build_portfolio_insights(hv)
        finally:
            db.request_owner.reset(tok)

        cur_obj = next((c for c in (ins.get('currencies') or []) if c.get('currency') == cur), None)
        holdings = list(cur_obj.get('assets') or []) if cur_obj else []
        cash = Decimal(str(cur_obj.get('cash') or '0')) if cur_obj else Decimal(0)
        return HoldingsResolution(
            holdings=holdings,
            cash=cash,
            holdings_as_of=today_bj.isoformat(),
            holdings_source='current_portfolio',
            available=True,
        )

    # Historical point-in-time path (`target_day < today_bj`)
    cur_iv, cur_lv, _mr = bf.compute_owner_input_version(session, owner)
    marks = bf._active_recalc_marks(session, owner, cur)
    earliest_mark = min((m.earliest_affected_date for m in marks), default=None)

    read_source = daily_pnl_repo.resolve_daily_pnl_read_source(session, owner)
    _src_used, day_docs = daily_pnl_repo.load_daily_pnl_range(
        session,
        owner,
        cur,
        target_day,
        target_day,
        source=read_source,
    )
    iso_day = target_day.isoformat()
    cal_doc = day_docs.get(iso_day)
    saw_stale_cal = False
    saw_incomplete_cal = False
    hard_block_err: str | None = None

    if isinstance(cal_doc, dict):
        doc_schema = cal_doc.get('schema')
        doc_cv = cal_doc.get('calculation_version')
        doc_lv = cal_doc.get('ledger_version')
        doc_iv = cal_doc.get('input_version')

        schema_ok = _is_strict_int(doc_schema) and doc_schema == pnl_calendar.CALENDAR_SCHEMA_VERSION
        cv_ok = _is_strict_int(doc_cv) and doc_cv == CALCULATION_VERSION
        lv_ok = (cur_lv is None and doc_lv is None) or (
            cur_lv is not None and _is_strict_int(doc_lv) and doc_lv == cur_lv
        )
        iv_ok = (doc_iv is None) or (isinstance(doc_iv, str) and doc_iv == cur_iv)
        mark_ok = earliest_mark is None or target_day < earliest_mark
        version_current = bool(schema_ok and cv_ok and lv_ok and iv_ok and mark_ok)

        if not version_current:
            saw_stale_cal = True
        else:
            ok_extract, h_list, h_cash, extract_err = _extract_holdings_from_daily_doc(cal_doc, cur)
            if ok_extract:
                return HoldingsResolution(
                    holdings=h_list,
                    cash=h_cash,
                    holdings_as_of=iso_day,
                    holdings_source='daily_calendar',
                    available=True,
                )
            if extract_err in {
                'cash_conflict',
                'settlement_not_allowed',
                'unsettled_historical_snapshot',
                'in_transit_unsettled',
                'summary_mismatch',
            }:
                hard_block_err = extract_err
            else:
                saw_incomplete_cal = True

    if hard_block_err is not None:
        warn_map = {
            'cash_conflict': f'{iso_day} 的历史日结存在现金反推冲突，已拒绝生成历史穿透，未用当前持仓替代历史结果。',
            'settlement_not_allowed': f'{iso_day} 的历史日结处于未允许结算/日历降级状态，已拒绝生成历史穿透，未用当前持仓替代历史结果。',
            'unsettled_historical_snapshot': f'{iso_day} 的历史日结尚未正式结算（含暂估/代理估值/待核对项），已拒绝生成历史穿透，未用当前持仓替代历史结果。',
            'in_transit_unsettled': f'{iso_day} 存在未结在途资产/应收款，不可将其误算为现金或已结算持仓，已拒绝生成历史穿透，未用当前持仓替代历史结果。',
            'summary_mismatch': f'{iso_day} 的历史日结标的市值、现金与期末总值汇总不一致，已拒绝生成历史穿透，未用当前持仓替代历史结果。',
        }
        return HoldingsResolution(
            holdings=[],
            cash=Decimal(0),
            holdings_as_of=iso_day,
            holdings_source='unavailable',
            available=False,
            reason=hard_block_err,
            warnings=(warn_map[hard_block_err],),
        )

    # Secondary read-only fallback: pure timeline replay strictly up to `target_day` using cached prices
    replay_res = bf.replay_daily_close_range(
        session,
        owner,
        cur,
        target_day,
        target_day,
        input_version=cur_iv,
        ledger_version=cur_lv,
        include_fx_check=False,
    )
    r_doc = (replay_res.get('docs_by_day') or {}).get(iso_day)
    if isinstance(r_doc, dict):
        ok_extract, h_list, h_cash, _r_err = _extract_holdings_from_daily_doc(r_doc, cur)
        if ok_extract:
            return HoldingsResolution(
                holdings=h_list,
                cash=h_cash,
                holdings_as_of=iso_day,
                holdings_source='historical_replay',
                available=True,
            )
        saw_incomplete_cal = True

    # NEVER fall back to current holdings for a historical `as_of`!
    if saw_stale_cal:
        reason = 'stale_historical_snapshot'
        warn = (
            f'{iso_day} 的历史日历记录已过期（账本或手填已变更），且当前无法仅凭已缓存历史价格重放该日持仓；'
            '已停止生成历史穿透，未用当前持仓替代历史结果。'
        )
    elif saw_incomplete_cal:
        reason = 'missing_historical_valuation'
        warn = (
            f'{iso_day} 缺少完整的历史持仓期末市值证据（旧精细日结缺期末市值或当日缺价），且只读重放无法恢复；'
            '未用当前持仓替代历史结果，请先补齐历史日线或重算日历后再查看历史穿透。'
        )
    else:
        reason = 'historical_holdings_unrecoverable'
        warn = (
            f'无法恢复 {iso_day} 的历史持仓（仅存在更晚时点的当前持仓或缺少历史期初锚点），'
            '未用当前持仓替代历史结果。'
        )
    return HoldingsResolution(
        holdings=[],
        cash=Decimal(0),
        holdings_as_of=iso_day,
        holdings_source='unavailable',
        available=False,
        reason=reason,
        warnings=(warn,),
    )


def resolve_lookthrough_for_holdings(
    session,
    owner: str,
    *,
    currency: str,
    holdings: list[dict[str, Any]],
    cash: Decimal,
    as_of: date | datetime | None = None,
    max_depth: int = MAX_LOOKTHROUGH_DEPTH,
    holdings_as_of: str = '',
    holdings_source: HoldingsSource = 'current_portfolio',
    historical_holdings_available: bool = True,
    historical_holdings_reason: str | None = None,
    extra_warnings: tuple[str, ...] = (),
) -> LookthroughResponse:
    """Pure read-only look-through resolver on an open read-only session (reusable by A5 scenario & N3 news)."""
    cur = currency.upper()
    depth_limit = max(1, min(MAX_LOOKTHROUGH_DEPTH, int(max_depth)))
    cutoff_utc, as_of_str = _as_of_cutoff_utc(as_of)
    eff_holdings_as_of = holdings_as_of or as_of_str

    if not historical_holdings_available:
        return LookthroughResponse(
            currency=cur,
            as_of=as_of_str,
            holdings_as_of=eff_holdings_as_of,
            holdings_source=holdings_source,
            historical_holdings_available=False,
            historical_holdings_reason=historical_holdings_reason or 'historical_holdings_unrecoverable',
            max_depth=depth_limit,
            status='unavailable',
            valued_market_value='0',
            cash='0',
            total_with_cash='0',
            known_exposure_value='0',
            undisclosed_value='0',
            known_exposure_ratio=None,
            undisclosed_ratio=None,
            weight_conserved=True,
            warnings=list(extra_warnings),
        )

    db_map = _load_db_disclosures_readonly(session, owner, cutoff_utc)
    static_map = load_static_constituent_catalog()

    # Load owner's FundProxyMappingRow strictly as valuation-proxy cue (NEVER as actual weight!)
    proxy_rows = list(
        session.scalars(
            select(FundProxyMappingRow).where(
                FundProxyMappingRow.owner_id == owner,
                FundProxyMappingRow.enabled.is_(True),
            )
        ).all()
    )
    proxy_by_code = {str(p.fund_code or '').strip().upper(): p for p in proxy_rows if p.fund_code}

    exposures_acc: dict[str, dict[str, Any]] = {}
    undisclosed_items: list[LookthroughUndisclosedItem] = []
    disclosures_used_map: dict[tuple[str, str, date, str, int], ConstituentBatchSummary] = {}
    expanded_parents: set[str] = set()
    proxy_associations: list[ProxyAssociationItem] = []
    cycles_detected: list[str] = []
    depth_limited_keys: list[str] = []
    warnings: list[str] = list(extra_warnings)

    def _record_disclosure(e: _DisclosureEntry) -> None:
        sig = (e.scope, e.parent_key, e.report_date, e.source, e.version)
        if sig not in disclosures_used_map:
            w_sum = sum((c[3] for c in e.children), Decimal(0))
            undis = max(Decimal(0), Decimal('1') - w_sum)
            disclosures_used_map[sig] = ConstituentBatchSummary(
                scope='private' if e.scope == 'private' else 'public',
                parent_key=e.parent_key,
                fund_name=e.fund_name,
                issuer=e.issuer,
                report_date=e.report_date.isoformat(),
                disclosed_at=e.disclosed_at.isoformat(),
                source=e.source,
                version=e.version,
                row_count=len(e.children),
                disclosed_weight_sum=_fmt_dec(w_sum, 6) or '0',
                undisclosed_weight=_fmt_dec(undis, 6) or '0',
            )

    def _add_exposure(
        key: str,
        symbol: str,
        name: str,
        val: Decimal,
        *,
        is_direct: bool,
        path_item: LookthroughPathItem,
    ) -> None:
        slot = exposures_acc.get(key)
        if slot is None:
            slot = {
                'key': key,
                'symbol': symbol,
                'name': name,
                'direct_value': Decimal(0),
                'lookthrough_value': Decimal(0),
                'paths': [],
            }
            exposures_acc[key] = slot
        if name and not slot['name']:
            slot['name'] = name
        if is_direct:
            slot['direct_value'] += val
        else:
            slot['lookthrough_value'] += val
        slot['paths'].append(path_item)

    with localcontext() as ctx:
        ctx.prec = 64
        valued_market_value = Decimal(0)
        total_undisclosed = Decimal(0)

        for h in holdings:
            raw_val = h.get('known_value')
            if raw_val is None:
                continue
            h_val = Decimal(str(raw_val))
            if h_val <= 0:
                continue
            valued_market_value += h_val

            h_key = normalize_instrument_key(h['key'])
            h_sym = str(h.get('symbol') or extract_symbol_from_key(h_key)).strip().upper()
            h_name = str(h.get('name') or '').strip()

            top_disclosure = _select_best_disclosure(h_key, db_map, static_map, cutoff_utc)
            # Check FundProxyMappingRow cue for this holding (by symbol or fund code)
            proxy_row = proxy_by_code.get(h_sym)
            if proxy_row is not None:
                proxy_associations.append(
                    ProxyAssociationItem(
                        fund_code=proxy_row.fund_code,
                        holding_key=h_key,
                        holding_symbol=h_sym,
                        proxy_symbol=proxy_row.proxy_symbol,
                        proxy_ratio=_fmt_dec(Decimal(proxy_row.ratio), 4) if proxy_row.ratio is not None else None,
                        label=proxy_row.label or '',
                        has_actual_disclosure=top_disclosure is not None,
                    )
                )

            if top_disclosure is None:
                if _is_pooled_instrument(h, h_key, h_sym, proxy_by_code):
                    # Pooled ETF/fund without its own verifiable disclosure -> explicitly 100% unknown/undisclosed share!
                    total_undisclosed += h_val
                    undisclosed_items.append(
                        LookthroughUndisclosedItem(
                            parent_key=h_key,
                            parent_symbol=h_sym,
                            undisclosed_weight='1',
                            undisclosed_value=_fmt_dec(h_val, 6) or '0',
                            reason='缺少该基金/ETF 的独立成分披露（按 100% 未知份额单列，未借用其他基金权重）',
                            report_date=None,
                            disclosed_at=None,
                            source=None,
                        )
                    )
                    continue
                # Non-pooled direct instrument (single stock / crypto / bond) -> 100% known direct exposure
                _add_exposure(
                    h_key,
                    h_sym,
                    h_name,
                    h_val,
                    is_direct=True,
                    path_item=LookthroughPathItem(
                        holding_key=h_key,
                        holding_symbol=h_sym,
                        chain=[h_key],
                        effective_weight='1',
                        value=_fmt_dec(h_val, 6) or '0',
                        is_direct=True,
                    ),
                )
                continue

            # Recursive DFS expansion with cycle blocking & depth limiting
            expanded_parents.add(h_key)

            def _expand(
                node_key: str,
                node_sym: str,
                node_val: Decimal,
                cum_weight: Decimal,
                chain: list[str],
                active_set: set[str],
                depth: int,
                disclosure: _DisclosureEntry,
            ) -> None:
                nonlocal total_undisclosed
                _record_disclosure(disclosure)
                used_weight = Decimal(0)

                for c_key, c_sym, c_name, c_w in disclosure.children:
                    child_val = node_val * c_w
                    child_cum_w = cum_weight * c_w
                    if c_key in active_set:
                        cyc = ' -> '.join([*chain, c_key])
                        if cyc not in cycles_detected:
                            cycles_detected.append(cyc)
                            warnings.append(f'检测到成分循环引用（{cyc}），已阻断递归并将该分支保留为未披露份额。')
                        # Leave this cyclic share in undisclosed so principal is conserved without double counting!
                        continue

                    used_weight += c_w
                    next_chain = [*chain, c_key]
                    child_disc = _select_best_disclosure(c_key, db_map, static_map, cutoff_utc)

                    if child_disc is not None:
                        if depth >= depth_limit:
                            if c_key not in depth_limited_keys:
                                depth_limited_keys.append(c_key)
                                warnings.append(f'{c_key} 已达到最大穿透深度（{depth_limit} 层），保留该层作为叶节点。')
                            _add_exposure(
                                c_key,
                                c_sym,
                                c_name,
                                child_val,
                                is_direct=False,
                                path_item=LookthroughPathItem(
                                    holding_key=h_key,
                                    holding_symbol=h_sym,
                                    chain=next_chain,
                                    effective_weight=_fmt_dec(child_cum_w, 8) or '0',
                                    value=_fmt_dec(child_val, 6) or '0',
                                    is_direct=False,
                                    report_date=disclosure.report_date.isoformat(),
                                    disclosed_at=disclosure.disclosed_at.isoformat(),
                                    source=disclosure.source,
                                ),
                            )
                        else:
                            expanded_parents.add(c_key)
                            _expand(
                                c_key,
                                c_sym,
                                child_val,
                                child_cum_w,
                                next_chain,
                                active_set | {c_key},
                                depth + 1,
                                child_disc,
                            )
                    else:
                        _add_exposure(
                            c_key,
                            c_sym,
                            c_name,
                            child_val,
                            is_direct=False,
                            path_item=LookthroughPathItem(
                                holding_key=h_key,
                                holding_symbol=h_sym,
                                chain=next_chain,
                                effective_weight=_fmt_dec(child_cum_w, 8) or '0',
                                value=_fmt_dec(child_val, 6) or '0',
                                is_direct=False,
                                report_date=disclosure.report_date.isoformat(),
                                disclosed_at=disclosure.disclosed_at.isoformat(),
                                source=disclosure.source,
                            ),
                        )

                rem_w = max(Decimal(0), Decimal('1') - used_weight)
                if rem_w > Decimal('0.00000001'):
                    rem_val = node_val * rem_w
                    total_undisclosed += rem_val
                    undisclosed_items.append(
                        LookthroughUndisclosedItem(
                            parent_key=node_key,
                            parent_symbol=node_sym,
                            undisclosed_weight=_fmt_dec(rem_w, 6) or '0',
                            undisclosed_value=_fmt_dec(rem_val, 6) or '0',
                            reason='循环阻断或披露权重不足 100%' if cycles_detected else '披露成分权重未达 100%（剩余未披露份额）',
                            report_date=disclosure.report_date.isoformat(),
                            disclosed_at=disclosure.disclosed_at.isoformat(),
                            source=disclosure.source,
                        )
                    )

            _expand(
                h_key,
                h_sym,
                h_val,
                Decimal('1'),
                [h_key],
                {h_key},
                1,
                top_disclosure,
            )

        total_with_cash = valued_market_value + cash
        weight_denom = valued_market_value + (cash if cash > 0 else Decimal(0))
        known_exposure_val = sum(
            (slot['direct_value'] + slot['lookthrough_value'] for slot in exposures_acc.values()),
            Decimal(0),
        )
        weight_conserved = abs((known_exposure_val + total_undisclosed) - valued_market_value) <= Decimal('0.01')

        exposures_out: list[LookthroughExposureItem] = []
        for slot in sorted(
            exposures_acc.values(),
            key=lambda s: (-(s['direct_value'] + s['lookthrough_value']), s['key']),
        ):
            tot_v = slot['direct_value'] + slot['lookthrough_value']
            w_port = (tot_v / weight_denom) if weight_denom > 0 else None
            exposures_out.append(
                LookthroughExposureItem(
                    key=slot['key'],
                    symbol=slot['symbol'],
                    name=slot['name'],
                    direct_value=_fmt_dec(slot['direct_value'], 6) or '0',
                    lookthrough_value=_fmt_dec(slot['lookthrough_value'], 6) or '0',
                    total_value=_fmt_dec(tot_v, 6) or '0',
                    weight_of_portfolio=_fmt_dec(w_port, 6),
                    is_expanded_leaf=True,
                    paths=slot['paths'],
                )
            )

        known_ratio = (known_exposure_val / valued_market_value) if valued_market_value > 0 else None
        undis_ratio = (total_undisclosed / valued_market_value) if valued_market_value > 0 else None
        status = 'unavailable' if valued_market_value <= 0 and cash <= 0 else (
            'partial' if (cycles_detected or depth_limited_keys or total_undisclosed > 0) else 'complete'
        )

    return LookthroughResponse(
        currency=cur,
        as_of=as_of_str,
        holdings_as_of=eff_holdings_as_of,
        holdings_source=holdings_source,
        historical_holdings_available=True,
        historical_holdings_reason=None,
        max_depth=depth_limit,
        status=status,
        valued_market_value=_fmt_dec(valued_market_value, 6) or '0',
        cash=_fmt_dec(cash, 6) or '0',
        total_with_cash=_fmt_dec(total_with_cash, 6) or '0',
        known_exposure_value=_fmt_dec(known_exposure_val, 6) or '0',
        undisclosed_value=_fmt_dec(total_undisclosed, 6) or '0',
        known_exposure_ratio=_fmt_dec(known_ratio, 6),
        undisclosed_ratio=_fmt_dec(undis_ratio, 6),
        weight_conserved=weight_conserved,
        exposures=exposures_out,
        undisclosed_items=undisclosed_items,
        disclosures_used=sorted(
            disclosures_used_map.values(),
            key=lambda b: (b.parent_key, b.report_date),
        ),
        expanded_parent_keys=sorted(expanded_parents),
        proxy_associations=proxy_associations,
        cycles_detected=cycles_detected,
        depth_limited_keys=depth_limited_keys,
        warnings=warnings,
    )


def query_lookthrough(
    owner: str,
    *,
    currency: str,
    as_of: date | datetime | None = None,
    max_depth: int = MAX_LOOKTHROUGH_DEPTH,
) -> LookthroughResponse:
    """Execute read-only portfolio look-through for `owner` in `currency` using point-in-time aligned holdings."""
    cur = currency.upper()

    def _run(session) -> LookthroughResponse:
        h_res = resolve_holdings_for_as_of(session, owner, currency=cur, as_of=as_of)
        return resolve_lookthrough_for_holdings(
            session,
            owner,
            currency=cur,
            holdings=h_res.holdings,
            cash=h_res.cash,
            as_of=as_of,
            max_depth=max_depth,
            holdings_as_of=h_res.holdings_as_of,
            holdings_source=h_res.holdings_source,
            historical_holdings_available=h_res.available,
            historical_holdings_reason=h_res.reason,
            extra_warnings=h_res.warnings,
        )

    return run_readonly_analytics_session(owner, _run)
