"""Manual valuations complement the transaction ledger without changing it."""
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal, localcontext
import hashlib
import re
from types import SimpleNamespace
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import HTTPException
import pandas as pd
from pydantic import AwareDatetime, BaseModel, Field, StringConstraints, field_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import aliased

from .db import Account, HoldingLink, Instrument, ManualSnapshot, ManualSubmission, Quote, Setting, now, request_owner
from .domain import compute
from . import market as market_mod
from . import market_sessions


AssetCode = Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r'^[A-Za-z0-9._:/-]{1,40}$')]
CurrencyCode = Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r'^[A-Za-z]{2,10}$')]
Money = Annotated[Decimal, Field(max_digits=60, decimal_places=24)]
Nonnegative = Annotated[Decimal, Field(ge=0, max_digits=60, decimal_places=24)]
Positive = Annotated[Decimal, Field(gt=0, max_digits=60, decimal_places=24)]
MONEY_QUANT = Decimal('0.000000000000000000000001')
MAX_STORABLE_MONEY = Decimal('9' * 36 + '.' + '9' * 24)
MARKET_HOST = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*')
UNASSIGNED_PREFIX = 'unassigned:'
UNASSIGNED_ID_PATTERN = re.compile(r'^unassigned:([A-Z]{2,10})(?::([a-f0-9]{12}))?$')
EQUITY_MARKETS = {'US': 'USD', 'HK': 'HKD', 'CN_SH': 'CNY', 'CN_SZ': 'CNY', 'JP': 'JPY', 'GB': 'GBP', 'MY': 'MYR'}
FUND_MARKETS = {'FUND_CN': 'CNY', 'US': 'USD', 'HK': 'HKD', 'JP': 'JPY', 'GB': 'GBP', 'MY': 'MYR'}
STOCK_TOKEN_SUFFIXES = ('-USD', '-USDT', '-USDC', '-SWAP', '-PERP')
RECOGNIZED_CRYPTO_ASSETS = frozenset({
    'BTC', 'ETH', 'SOL', 'BNB', 'XRP', 'ADA', 'DOGE', 'TRX',
    'TON', 'AVAX', 'DOT', 'LINK', 'LTC', 'BCH', 'ATOM', 'NEAR',
    'SUI', 'APT', 'UNI', 'AAVE', 'XLM', 'ETC', 'FIL', 'HBAR',
    'ICP', 'ARB', 'OP', 'USDT', 'USDC',
})


def unassigned_account_id(currency: str, discriminator: str | None = None) -> str:
    cur = currency.strip().upper()
    if not discriminator:
        return f'{UNASSIGNED_PREFIX}{cur}'
    slot = hashlib.sha256(discriminator.encode('utf-8')).hexdigest()[:12]
    return f'{UNASSIGNED_PREFIX}{cur}:{slot}'


def parse_unassigned_currency(account_id: str | None) -> str | None:
    if not account_id:
        return None
    match = UNASSIGNED_ID_PATTERN.fullmatch(account_id)
    return match.group(1) if match else None


def _blank_to_none(value):
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return value


class ManualInput(BaseModel):
    account_id: str | None = Field(default=None, max_length=36)
    currency: CurrencyCode | None = None
    symbol: AssetCode
    value: Nonnegative
    as_of: AwareDatetime
    profit: Money | None = None
    profit_kind: Literal['holding', 'cumulative', 'unspecified'] = 'unspecified'
    cost: Nonnegative | None = None
    unit_cost: Nonnegative | None = None
    quantity: Nonnegative | None = None
    asset_type: Literal['stock', 'etf', 'fund', 'crypto', 'other'] = 'other'
    market: str = Field(default='', max_length=30)
    market_symbol: str = Field(default='', max_length=60)
    note: str = Field(default='', max_length=300)
    expected_id: UUID | None = None
    source_choice: Literal['manual', 'ledger'] | None = None
    archived: bool = False

    @field_validator('account_id', 'currency', mode='before')
    @classmethod
    def normalize_optional_text(cls, value):
        return _blank_to_none(value)


class ManualPreview(BaseModel):
    items: list[ManualInput] = Field(min_length=1, max_length=200)


class ManualBatch(ManualPreview):
    request_id: UUID


class ManualDeleteInput(BaseModel):
    account_id: str = Field(min_length=1, max_length=36)
    symbol: AssetCode
    expected_id: UUID
    request_id: UUID | None = None

    @field_validator('account_id', mode='before')
    @classmethod
    def strip_account_id(cls, value):
        return value.strip() if isinstance(value, str) else value


class LedgerExclusionInput(BaseModel):
    account_id: str = Field(min_length=1, max_length=36)
    symbol: AssetCode
    excluded: bool = True

    @field_validator('account_id', mode='before')
    @classmethod
    def strip_account_id(cls, value):
        return value.strip() if isinstance(value, str) else value


class ManualQuoteVerifyInput(BaseModel):
    keys: list[str] = Field(default_factory=list, max_length=100)


class ManualReferenceQuoteInput(BaseModel):
    account_id: str | None = Field(default=None, max_length=36)
    symbol: AssetCode
    currency: CurrencyCode
    price: Positive
    as_of: AwareDatetime
    source: str = Field(default='手动输入', min_length=1, max_length=120)
    asset_type: Literal['stock', 'etf', 'fund', 'crypto', 'other'] = 'other'
    market: str = Field(default='', max_length=30)
    market_symbol: str = Field(default='', max_length=60)

    @field_validator('account_id', mode='before')
    @classmethod
    def normalize_account_id(cls, value):
        return _blank_to_none(value)


def manual_quote_status_key() -> str:
    owner = request_owner.get()
    return 'manual_quote_status' if owner in {None, 'legacy'} else f'manual_quote_status:{owner}'


def load_manual_quote_status(session, *, lock: bool = False) -> dict[str, dict]:
    key = manual_quote_status_key()
    if lock:
        session.execute(insert(Setting).values(key=key, value={'items': {}}).on_conflict_do_nothing(index_elements=['key']))
    query = select(Setting).where(Setting.key == key)
    if lock:
        query = query.with_for_update()
    row = session.scalar(query)
    if row is None or not isinstance(row.value, dict):
        return {}
    raw_items = row.value.get('items')
    if not isinstance(raw_items, dict):
        return {}
    return {str(k): dict(v) for k, v in raw_items.items() if isinstance(v, dict)}


def save_manual_quote_status(session, updates: dict[str, dict | None]) -> None:
    if not updates:
        return
    key = manual_quote_status_key()
    current_map = load_manual_quote_status(session, lock=True)
    setting = session.scalar(select(Setting).where(Setting.key == key).with_for_update())
    for k, v in updates.items():
        if v is None:
            current_map.pop(k, None)
        else:
            current_map[k] = v
    setting.value = {'items': current_map}


def excluded_ledger_key() -> str:
    owner = request_owner.get()
    return 'excluded_ledger_holdings' if owner in {None, 'legacy'} else f'excluded_ledger_holdings:{owner}'


def load_excluded_ledger_map(session, *, lock: bool = False) -> dict[tuple[str, str], dict]:
    key = excluded_ledger_key()
    if lock:
        session.execute(insert(Setting).values(key=key, value={'items': []}).on_conflict_do_nothing(index_elements=['key']))
    query = select(Setting).where(Setting.key == key)
    if lock:
        query = query.with_for_update()
    row = session.scalar(query)
    if row is None or not isinstance(row.value, dict):
        return {}
    raw_items = row.value.get('items')
    if not isinstance(raw_items, list):
        return {}
    result: dict[tuple[str, str], dict] = {}
    for entry in raw_items:
        if isinstance(entry, dict) and entry.get('account_id') and entry.get('symbol'):
            result[(str(entry['account_id']), str(entry['symbol']).upper())] = entry
    return result


def set_ledger_exclusion(session, body: LedgerExclusionInput, load_rows):
    acc = session.scalar(select(Account).where(Account.id == body.account_id))
    if acc is None:
        raise HTTPException(404, '账户不存在。')
    key = excluded_ledger_key()
    existing_map = load_excluded_ledger_map(session, lock=True)
    target_key = (acc.id, body.symbol)
    setting = session.scalar(select(Setting).where(Setting.key == key).with_for_update())

    if body.excluded:
        if target_key in existing_map:
            return {'excluded': True, 'already': True}
        ledger_symbols = {p['symbol'] for p in compute(load_rows(session, acc.id), {}, acc.currency)['positions']}
        if body.symbol not in ledger_symbols:
            raise HTTPException(404, '该账户当前没有该标的的账单持仓。')
        existing_map[target_key] = {
            'account_id': acc.id,
            'symbol': body.symbol,
            'excluded_at': now().isoformat(),
        }
        setting.value = {'items': [existing_map[k] for k in sorted(existing_map.keys())]}
        return {'excluded': True, 'already': False}

    if target_key not in existing_map:
        return {'excluded': False, 'already': True}
    existing_map.pop(target_key, None)
    setting.value = {'items': [existing_map[k] for k in sorted(existing_map.keys())]}
    return {'excluded': False, 'already': False}


class LinkInput(BaseModel):
    account_id: str | None = Field(default=None, max_length=36)
    currency: CurrencyCode | None = None
    symbol: AssetCode
    url: str | None = Field(default=None, max_length=450)

    @field_validator('account_id', 'currency', mode='before')
    @classmethod
    def normalize_optional_text(cls, value):
        return _blank_to_none(value)


def decimal_text(value):
    return None if value is None else format(Decimal(value), 'f')


def account_fields(account, *, account_id=None, currency=None):
    if account is not None:
        return {
            'account_id': account.id,
            'account_name': account.name,
            'platform': account.platform,
            'currency': account.currency,
            'has_source': True,
        }
    resolved_currency = currency or parse_unassigned_currency(account_id) or ''
    resolved_id = account_id or unassigned_account_id(resolved_currency)
    return {
        'account_id': resolved_id,
        'account_name': None,
        'platform': None,
        'currency': resolved_currency,
        'has_source': False,
    }


def manual_item(snapshot, account=None, *, currency=None):
    return {
        **account_fields(account, account_id=snapshot.account_id, currency=currency),
        **{field: getattr(snapshot, field) for field in (
            'id', 'symbol', 'profit_kind', 'asset_type', 'market',
            'market_symbol', 'note', 'source_choice', 'archived',
        )},
        **{field: decimal_text(getattr(snapshot, field)) for field in ('value', 'profit', 'cost', 'quantity')},
        'as_of': snapshot.as_of.isoformat(),
        'created_at': snapshot.created_at.isoformat(),
    }


def latest_snapshots(session, account_ids=None, *, symbols=None, account_prefix=None):
    ordinal = func.row_number().over(
        partition_by=(ManualSnapshot.owner_id, ManualSnapshot.account_id, ManualSnapshot.symbol),
        order_by=(ManualSnapshot.created_at.desc(), ManualSnapshot.id.desc()),
    ).label('ordinal')
    query = select(ManualSnapshot, ordinal)
    if account_ids is not None:
        query = query.where(ManualSnapshot.account_id.in_(account_ids))
    if account_prefix is not None:
        query = query.where(ManualSnapshot.account_id.like(f'{account_prefix}%'))
    if symbols is not None:
        query = query.where(ManualSnapshot.symbol.in_(symbols))
    ranked = query.subquery()
    item = aliased(ManualSnapshot, ranked)
    latest = select(item).where(ranked.c.ordinal == 1).order_by(item.account_id, item.symbol)
    return {(row.account_id, row.symbol): row for row in session.scalars(latest)}


def source_free_discriminator(asset_type, market, market_symbol, symbol, currency) -> str | None:
    kind = 'stock' if asset_type == 'etf' else (asset_type or 'other').strip().lower()
    mkt = (market or '').strip().upper()
    cur = (currency or '').strip().upper()
    sym = (symbol or '').strip().upper()
    msym = (market_symbol or '').strip().upper()
    if kind == 'other' and not mkt and not msym:
        return None
    canonical = canonical_instrument(kind, mkt, msym, sym, cur)
    if canonical is not None:
        return canonical[0]
    code = msym or sym
    return f'{kind}:{mkt}:{cur}:{code}'


def holding_history(session, account, symbol, *, account_id=None, currency=None):
    target_id = account.id if account is not None else account_id
    query = select(ManualSnapshot).where(
        ManualSnapshot.account_id == target_id, ManualSnapshot.symbol == symbol
    ).order_by(ManualSnapshot.created_at.desc(), ManualSnapshot.id.desc())
    return [manual_item(row, account, currency=currency) for row in session.scalars(query)]


def _resolve_target(account_id: str | None, currency: str | None, accounts: dict[str, Account]):
    if account_id is None:
        if currency is None:
            return None, None, 'currency', '未指定来源时请填写计价币种。'
        return unassigned_account_id(currency), currency, None, None
    if account_id in accounts:
        acc = accounts[account_id]
        if currency is not None and currency != acc.currency:
            return None, None, 'currency', '计价币种与所选账户的币种不一致。'
        return acc.id, acc.currency, None, None
    unassigned_cur = parse_unassigned_currency(account_id)
    if unassigned_cur is not None:
        if currency is not None and currency != unassigned_cur:
            return None, None, 'currency', '计价币种与未指定来源的币种不一致。'
        return account_id, unassigned_cur, None, None
    return None, None, 'account_id', '请选择现有的平台账户，或留空来源并填写计价币种。'


def resolve_link_account(session, body: LinkInput) -> str:
    if body.account_id is None:
        if body.currency is None:
            raise HTTPException(422, '未指定来源时请填写计价币种。')
        existing_sf = [
            row for (_, _), row in latest_snapshots(
                session, symbols={body.symbol}, account_prefix=UNASSIGNED_PREFIX
            ).items()
            if parse_unassigned_currency(row.account_id) == body.currency
        ]
        active_sf = [row for row in existing_sf if not row.archived]
        candidates = active_sf or existing_sf
        if len(candidates) == 1:
            return candidates[0].account_id
        if len(candidates) > 1:
            raise HTTPException(422, '该币种与代码下存在多个未指定来源仓位，请指定对应的 account_id 绑定行情链接。')
        return unassigned_account_id(body.currency)
    accounts = {}
    if parse_unassigned_currency(body.account_id) is None:
        acc = session.get(Account, body.account_id)
        if acc:
            accounts[acc.id] = acc
    resolved_id, _, field, message = _resolve_target(body.account_id, body.currency, accounts)
    if resolved_id is None:
        if field == 'account_id':
            raise HTTPException(404, '账户不存在。')
        raise HTTPException(422, message)
    return resolved_id


def validate_items(session, items, load_rows):
    real_ids = {
        item.account_id for item in items
        if item.account_id and parse_unassigned_currency(item.account_id) is None
    }
    accounts = {
        row.id: row for row in session.scalars(select(Account).where(Account.id.in_(real_ids)))
    } if real_ids else {}

    sf_symbols = {
        item.symbol for item in items
        if item.account_id is None or parse_unassigned_currency(item.account_id) is not None
    }
    existing_sf_latest = (
        latest_snapshots(session, symbols=sf_symbols, account_prefix=UNASSIGNED_PREFIX)
        if sf_symbols else {}
    )
    sf_by_cur_sym: dict[tuple[str, str], list[ManualSnapshot]] = defaultdict(list)
    occupied_sf_ids: dict[tuple[str, str], set[str]] = defaultdict(set)
    for (aid, sym), snap in existing_sf_latest.items():
        cur = parse_unassigned_currency(aid)
        if cur:
            sf_by_cur_sym[(cur, sym)].append(snap)
            occupied_sf_ids[(cur, sym)].add(aid)

    sf_expected_ids = {
        str(item.expected_id) for item in items
        if item.account_id is None and item.expected_id is not None
    }
    sf_by_id = {
        row.id: row for row in session.scalars(select(ManualSnapshot).where(ManualSnapshot.id.in_(sf_expected_ids)))
    } if sf_expected_ids else {}

    resolved_targets = []
    candidate_ids = set()
    batch_new_sf_ids: dict[tuple[str, str, str | None], str] = {}

    for item in items:
        if item.account_id is None:
            if item.currency is None:
                resolved_targets.append((None, None, 'currency', '未指定来源时请填写计价币种。'))
                continue
            cur = item.currency
            resolved_id = None
            if item.expected_id is not None:
                ref = sf_by_id.get(str(item.expected_id))
                if ref is not None and parse_unassigned_currency(ref.account_id) == cur and ref.symbol == item.symbol:
                    resolved_id = ref.account_id
            if resolved_id is None:
                disc = source_free_discriminator(
                    item.asset_type, item.market, item.market_symbol, item.symbol, cur
                )
                existing_for_key = sf_by_cur_sym.get((cur, item.symbol), [])
                matches = [
                    snap for snap in existing_for_key
                    if source_free_discriminator(
                        snap.asset_type, snap.market, snap.market_symbol, snap.symbol, cur
                    ) == disc
                ]
                if matches:
                    active_matches = [s for s in matches if not s.archived]
                    chosen = active_matches[0] if active_matches else matches[0]
                    resolved_id = chosen.account_id
                elif disc is None:
                    # Short/unclassified source-free row must not silently create a second row over active typed one(s).
                    active_existing = [s for s in existing_for_key if not s.archived]
                    if len(active_existing) == 1:
                        resolved_id = active_existing[0].account_id
                    elif len(active_existing) > 1:
                        resolved_targets.append((
                            None,
                            None,
                            'symbol',
                            '该币种与代码下已有多个未指定来源仓位，请补充资产类型/市场/行情代码，或先载入现有仓位后再更新。',
                        ))
                        continue
                if resolved_id is None:
                    batch_key = (cur, item.symbol, disc)
                    if batch_key in batch_new_sf_ids:
                        resolved_id = batch_new_sf_ids[batch_key]
                    else:
                        used = occupied_sf_ids[(cur, item.symbol)]
                        cand = unassigned_account_id(cur, disc)
                        nonce = 1
                        while cand in used:
                            cand = unassigned_account_id(cur, f'slot:{cur}:{item.symbol}:{disc or "plain"}:{nonce}')
                            nonce += 1
                        batch_new_sf_ids[batch_key] = cand
                        used.add(cand)
                        resolved_id = cand
            resolved_targets.append((resolved_id, cur, None, None))
            candidate_ids.add(resolved_id)
        else:
            resolved_id, resolved_currency, err_field, err_msg = _resolve_target(
                item.account_id, item.currency, accounts
            )
            resolved_targets.append((resolved_id, resolved_currency, err_field, err_msg))
            if resolved_id is not None:
                candidate_ids.add(resolved_id)

    previous = latest_snapshots(session, candidate_ids) if candidate_ids else {}
    excluded_ledger = set(load_excluded_ledger_map(session).keys())
    ledger_symbols = {
        aid: {
            p['symbol']
            for p in compute(load_rows(session, aid), {}, account.currency)['positions']
            if (aid, p['symbol']) not in excluded_ledger
        }
        for aid, account in accounts.items()
    }
    issues = []
    seen = set()
    resolved_ids = []
    row_has_issue = set()
    for index, (item, target) in enumerate(zip(items, resolved_targets), 1):
        resolved_id, _, err_field, err_msg = target
        resolved_ids.append(resolved_id)
        if err_field is not None:
            issues.append({'row': index, 'field': err_field, 'message': err_msg})
            row_has_issue.add(index)
            continue
        key = (resolved_id, item.symbol)
        old = previous.get(key)
        if key in seen:
            field, message = 'symbol', '此批次已有同一来源和标的的记录。'
        elif (str(item.expected_id) if item.expected_id else None) != (old.id if old else None):
            field, message = 'expected_id', '持仓版本已变更，请刷新后重新核对。'
        elif item.archived and (old is None or old.archived):
            field, message = 'archived', '只能清仓当前有效的手动持仓。'
        elif not item.archived and item.symbol in ledger_symbols.get(resolved_id, set()) and item.source_choice is None:
            field, message = 'source_choice', '该仓位已有账单持仓，请选择计入手动持仓或账单。'
        else:
            seen.add(key)
            # Validate unit_cost conversion & cost vs explicit holding profit contradictions on active saves.
            if not item.archived:
                effective_input_cost, cost_err_field, cost_err_msg = _resolve_input_cost(item)
                if cost_err_field is not None:
                    issues.append({'row': index, 'field': cost_err_field, 'message': cost_err_msg})
                    row_has_issue.add(index)
                    continue
                is_pure_choice_toggle = (
                    old is not None
                    and not old.archived
                    and Decimal(item.value) == Decimal(old.value)
                    and effective_input_cost == (Decimal(old.cost) if old.cost is not None else None)
                    and (Decimal(item.profit) if item.profit is not None else None)
                    == (Decimal(old.profit) if old.profit is not None else None)
                    and item.profit_kind == old.profit_kind
                    and item.source_choice != old.source_choice
                )
                if not is_pure_choice_toggle:
                    conflict_info = _check_cost_profit_conflict(
                        Decimal(item.value),
                        effective_input_cost,
                        Decimal(item.profit) if item.profit is not None else None,
                        item.profit_kind,
                        Decimal(item.quantity) if item.quantity is not None else None,
                    )
                    if conflict_info is not None:
                        err_f = 'profit' if conflict_info['kind'] == 'negative_implied_cost' else 'cost'
                        issues.append({'row': index, 'field': err_f, 'message': conflict_info['validation_message']})
                        row_has_issue.add(index)
                        continue
            continue
        issues.append({'row': index, 'field': field, 'message': message})
        row_has_issue.add(index)
        seen.add(key)

    # Guard against two distinct active source-free slots ending up with the same instrument discriminator.
    active_sf_discs: dict[tuple[str, str], dict[str, str | None]] = defaultdict(dict)
    for (cur, sym), snaps in sf_by_cur_sym.items():
        for snap in snaps:
            if not snap.archived:
                active_sf_discs[(cur, sym)][snap.account_id] = source_free_discriminator(
                    snap.asset_type, snap.market, snap.market_symbol, snap.symbol, cur
                )
    for index, (item, target) in enumerate(zip(items, resolved_targets), 1):
        if index in row_has_issue:
            continue
        resolved_id, cur, _, _ = target
        if not resolved_id or parse_unassigned_currency(resolved_id) is None or not cur:
            continue
        if item.archived:
            active_sf_discs[(cur, item.symbol)].pop(resolved_id, None)
    for index, (item, target) in enumerate(zip(items, resolved_targets), 1):
        if index in row_has_issue or item.archived:
            continue
        resolved_id, cur, _, _ = target
        if not resolved_id or parse_unassigned_currency(resolved_id) is None or not cur:
            continue
        disc = source_free_discriminator(
            item.asset_type, item.market, item.market_symbol, item.symbol, cur
        )
        bucket = active_sf_discs[(cur, item.symbol)]
        if any(other_aid != resolved_id and other_disc == disc for other_aid, other_disc in bucket.items()):
            issues.append({
                'row': index,
                'field': 'symbol',
                'message': '未指定来源中已存在相同币种与标的识别信息的有效仓位，请直接编辑原有记录。',
            })
        elif disc is None and previous.get((resolved_id, item.symbol)) is None and any(
            other_aid != resolved_id for other_aid in bucket
        ):
            issues.append({
                'row': index,
                'field': 'symbol',
                'message': '该币种与代码下已有未指定来源仓位，请补充资产类型/市场/行情代码，或直接更新原有仓位。',
            })
        else:
            bucket[resolved_id] = disc

    if issues:
        conflict = any(i['field'] in {'expected_id', 'source_choice'} for i in issues)
        raise HTTPException(409 if conflict else 422, detail={
            'message': '请核对标记的行后再保存。', 'issues': issues,
        })
    return ledger_symbols, resolved_ids


def commit_manual_snapshots_in_tx(session, items: list[ManualInput], load_rows) -> list[str]:
    """Shared in-transaction validation & write for manual snapshots (caller manages tx & idempotency).

    Preserves owner input lock, expected_id & ledger conflict validation, v3 sync, and recalc invalidation.
    Flushes each inserted `ManualSnapshot` and returns the ordered list of created snapshot IDs.
    """
    from .analytics.backfill import acquire_owner_input_lock, try_record_recalc_invalidation
    from . import v3_relational as _v3r

    eff_owner = request_owner.get() or 'legacy'
    acquire_owner_input_lock(session, eff_owner)
    ledger_symbols, resolved_ids = validate_items(session, items, load_rows)
    acct_cur_map = {
        a.id: a.currency
        for a in session.scalars(
            select(Account).where(Account.id.in_({rid for rid in resolved_ids if rid and parse_unassigned_currency(rid) is None}))
        )
    } if resolved_ids else {}
    earliest_by_cur: dict[str, datetime] = {}
    created_ids: list[str] = []
    for item, resolved_id in zip(items, resolved_ids):
        fields = item.model_dump(exclude={'expected_id', 'source_choice', 'currency', 'unit_cost'})
        if not item.archived:
            effective_input_cost, _, _ = _resolve_input_cost(item)
            fields['cost'] = effective_input_cost
        fields['account_id'] = resolved_id
        choice = item.source_choice if item.symbol in ledger_symbols.get(resolved_id, set()) and not item.archived else None
        snap_row = ManualSnapshot(**fields, source_choice=choice)
        session.add(snap_row)
        session.flush()
        created_ids.append(snap_row.id)
        _v3r.sync_position_baseline_v3(session, snap_row, currency=item.currency)
        eff_cur = (
            acct_cur_map.get(resolved_id)
            or parse_unassigned_currency(resolved_id)
            or item.currency
            or ''
        ).strip().upper()
        if eff_cur and snap_row.as_of is not None:
            prev_dt = earliest_by_cur.get(eff_cur)
            if prev_dt is None or snap_row.as_of < prev_dt:
                earliest_by_cur[eff_cur] = snap_row.as_of
    if earliest_by_cur:
        for eff_cur, min_dt in earliest_by_cur.items():
            try_record_recalc_invalidation(session, eff_owner, eff_cur, min_dt, 'manual_holding_update')
    return created_ids


def save_batch(session, body, load_rows):
    from .analytics.backfill import acquire_owner_input_lock

    acquire_owner_input_lock(session, request_owner.get() or 'legacy')
    request_id = str(body.request_id)
    digest = hashlib.sha256(body.model_dump_json(exclude={'request_id'}).encode()).hexdigest()
    prior = session.scalar(select(ManualSubmission).where(ManualSubmission.request_id == request_id))
    if prior:
        if prior.digest != digest:
            raise HTTPException(409, detail={'message': '该请求编号已用于不同的内容。', 'issues': []})
        return {'saved': prior.saved, 'replayed': True}
    commit_manual_snapshots_in_tx(session, body.items, load_rows)
    session.add(ManualSubmission(request_id=request_id, digest=digest, saved=len(body.items)))
    return {'saved': len(body.items), 'replayed': False}


def delete_manual_holding(session, body: ManualDeleteInput, load_rows):
    from .analytics.backfill import acquire_owner_input_lock

    acquire_owner_input_lock(session, request_owner.get() or 'legacy')
    req_id = str(body.request_id) if body.request_id else None
    digest = hashlib.sha256(('delete:' + body.model_dump_json(exclude={'request_id'})).encode()).hexdigest()
    if req_id is not None:
        prior = session.scalar(select(ManualSubmission).where(ManualSubmission.request_id == req_id))
        if prior:
            if prior.digest != digest:
                raise HTTPException(409, detail={'message': '该请求编号已用于不同的内容。', 'issues': []})
            return {'deleted': prior.saved, 'replayed': True}

    unassigned_cur = parse_unassigned_currency(body.account_id)
    acc = None
    if unassigned_cur is None:
        acc = session.scalar(select(Account).where(Account.id == body.account_id))
        if acc is None:
            raise HTTPException(404, '账户不存在。')

    latest = latest_snapshots(session, {body.account_id}, symbols={body.symbol}).get((body.account_id, body.symbol))
    if latest is None or latest.id != str(body.expected_id):
        raise HTTPException(409, detail={
            'message': '持仓版本已变更或已被删除，请刷新后再试。',
            'issues': [{'row': 1, 'field': 'expected_id', 'message': '持仓版本已变更或已被删除，请刷新后再试。'}],
        })

    rows = list(session.scalars(select(ManualSnapshot).where(
        ManualSnapshot.account_id == body.account_id,
        ManualSnapshot.symbol == body.symbol,
    )))
    deleted_ids = [row.id for row in rows]
    deleted_dts = [row.as_of for row in rows if row.as_of is not None]
    for row in rows:
        session.delete(row)
    from . import v3_relational as _v3r
    _v3r.delete_position_baselines_v3(session, deleted_ids)
    eff_cur = (acc.currency if acc is not None else unassigned_cur) or ''
    if eff_cur and deleted_dts:
        from .analytics.backfill import try_record_recalc_invalidation

        try_record_recalc_invalidation(
            session,
            request_owner.get() or 'legacy',
            eff_cur,
            min(deleted_dts),
            'manual_holding_delete',
        )

    has_ledger = bool(
        acc is not None
        and any(p['symbol'] == body.symbol for p in compute(load_rows(session, acc.id), {}, acc.currency)['positions'])
    )
    if not has_ledger:
        link = session.scalar(select(HoldingLink).where(
            HoldingLink.account_id == body.account_id,
            HoldingLink.symbol == body.symbol,
        ))
        if link is not None:
            session.delete(link)

    if req_id is not None:
        session.add(ManualSubmission(request_id=req_id, digest=digest, saved=len(rows)))
    return {'deleted': len(rows), 'replayed': False}


def save_link(session, body: LinkInput, resolved_account_id: str | None = None):
    target_account_id = resolved_account_id or resolve_link_account(session, body)
    url = (body.url or '').strip() or None
    if url:
        try:
            parts = urlsplit(url)
            host = (parts.hostname or '').rstrip('.').lower()
            valid = (
                parts.scheme == 'https' and MARKET_HOST.fullmatch(host)
                and not host.endswith(('.localhost', '.local', '.internal', '.lan', '.home.arpa'))
                and parts.username is None and parts.password is None
                and parts.port in (None, 443) and '?' not in url and '#' not in url
                and not any(c.isspace() or ord(c) < 32 or c == '\\' for c in url)
            )
        except ValueError:
            valid = False
        if not valid:
            raise HTTPException(422, '请填写不含登录信息、查询参数或片段的公开 HTTPS 行情链接。')
    existing = session.scalar(select(HoldingLink).where(
        HoldingLink.account_id == target_account_id, HoldingLink.symbol == body.symbol
    ))
    if existing and url:
        existing.url = url
    elif existing:
        session.delete(existing)
    elif url:
        session.add(HoldingLink(account_id=target_account_id, symbol=body.symbol, url=url))
    return {'market_url': url}


def _cost_mismatch_tolerance(implied_cost: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 192
        mag = abs(implied_cost)
        if mag < Decimal('1'):
            return max(Decimal('0.0001'), mag * Decimal('0.005'))
        return max(Decimal('0.02'), mag * Decimal('0.002'))


def _quantize_derived(val: Decimal | None) -> Decimal | None:
    if val is None:
        return None
    if val == 0:
        return Decimal('0')
    with localcontext() as ctx:
        ctx.prec = 192
        mag = abs(val)
        if mag >= Decimal('0.0001'):
            return val.quantize(Decimal('0.00000001')).normalize()
        if mag >= Decimal('1e-12'):
            return val.quantize(Decimal('0.000000000001')).normalize()
        rounded_24 = val.quantize(MONEY_QUANT)
        return rounded_24.normalize() if rounded_24 != 0 else val.normalize()


def _format_compact_decimal(val: Decimal) -> str:
    with localcontext() as ctx:
        ctx.prec = 192
        if val == 0:
            return '0'
        if abs(val) < Decimal('0.0001'):
            text = format(val.normalize(), 'f').rstrip('0').rstrip('.')
            return text or '0'
        text = format(val.quantize(Decimal('0.0001')), 'f').rstrip('0').rstrip('.')
        return text or '0'


def _resolve_input_cost(item: ManualInput) -> tuple[Decimal | None, str | None, str | None]:
    with localcontext() as ctx:
        ctx.prec = 192
        entered_cost = Decimal(item.cost) if item.cost is not None else None
        entered_unit = Decimal(item.unit_cost) if item.unit_cost is not None else None
        entered_qty = Decimal(item.quantity) if item.quantity is not None else None
        if entered_unit is None:
            return entered_cost, None, None
        if entered_qty is None or entered_qty <= 0:
            return None, 'quantity', '按单位成本录入时请填写大于 0 的持有数量，以便换算为总成本。'
        raw_product = entered_unit * entered_qty
        if raw_product > MAX_STORABLE_MONEY:
            return (
                None,
                'cost',
                '按单位成本与数量换算的总成本超出系统可存储范围（最多 36 位整数、24 位小数），请核对输入。',
            )
        converted = raw_product.quantize(MONEY_QUANT)
        if converted > MAX_STORABLE_MONEY:
            return (
                None,
                'cost',
                '按单位成本与数量换算的总成本超出系统可存储范围（最多 36 位整数、24 位小数），请核对输入。',
            )
        if raw_product > 0 and converted == 0:
            return (
                None,
                'cost',
                '按单位成本与数量换算的总成本过小（超出 24 位小数精度被舍为零），请核对输入或直接填写总成本。',
            )
        if entered_cost is not None:
            tol = _cost_mismatch_tolerance(converted)
            if abs(entered_cost - converted) > tol:
                return (
                    None,
                    'cost',
                    f'同时填写了总成本与单位成本且换算不一致（{entered_unit} × {entered_qty} ≈ {_format_compact_decimal(converted)}），请只保留一种成本口径或核对数值。',
                )
            return entered_cost, None, None
        return converted, None, None


def _check_cost_profit_conflict(
    value: Decimal,
    entered_cost: Decimal | None,
    profit: Decimal | None,
    profit_kind: str,
    quantity: Decimal | None,
) -> dict | None:
    if profit_kind != 'holding' or profit is None:
        return None
    with localcontext() as ctx:
        ctx.prec = 192
        implied_cost = value - profit
        if implied_cost < 0:
            msg = '持仓盈亏大于当前市值（会推算出负的总成本），请核对市值与盈亏口径。'
            return {
                'kind': 'negative_implied_cost',
                'implied_cost': None,
                'suspected_unit_cost': False,
                'message': msg,
                'validation_message': msg,
            }
        if entered_cost is None:
            return None
        tol = _cost_mismatch_tolerance(implied_cost)
        if abs(entered_cost - implied_cost) <= tol:
            return None
        suspected_unit = False
        if quantity is not None and quantity > 0:
            product = entered_cost * quantity
            unit_tol = (
                max(Decimal('0.05'), abs(implied_cost) * Decimal('0.01'))
                if abs(implied_cost) >= Decimal('1')
                else max(Decimal('0.001'), abs(implied_cost) * Decimal('0.01'))
            )
            if abs(product - implied_cost) <= unit_tol:
                suspected_unit = True
        implied_str = _format_compact_decimal(implied_cost)
        entered_str = _format_compact_decimal(entered_cost)
        if suspected_unit:
            qty_str = _format_compact_decimal(quantity)
            return {
                'kind': 'unit_cost_suspected',
                'implied_cost': implied_cost,
                'suspected_unit_cost': True,
                'message': (
                    f'原填总成本 {entered_str} 疑似单位成本（{entered_str} × {qty_str} ≈ {implied_str}），'
                    f'与「市值 − 持仓盈亏」推算总成本 {implied_str} 冲突；已优先按持仓盈亏核算并保留原值。'
                ),
                'validation_message': (
                    f'总成本 {entered_str} 与「市值 − 持仓盈亏」推算总成本 {implied_str} 明显矛盾，'
                    f'疑似误填了单位成本（{entered_str} × {qty_str} ≈ {implied_str}）；'
                    f'请改填总成本 {implied_str}、切换为「单位成本」换算，或清空总成本仅保留持仓盈亏。'
                ),
            }
        return {
            'kind': 'cost_profit_mismatch',
            'implied_cost': implied_cost,
            'suspected_unit_cost': False,
            'message': (
                f'原填总成本 {entered_str} 与「市值 − 持仓盈亏」推算总成本 {implied_str} 冲突；'
                f'已优先按持仓盈亏核算并保留原值。'
            ),
            'validation_message': (
                f'填写的总成本 {entered_str} 与「市值 − 持仓盈亏」推算总成本 {implied_str} 明显矛盾；'
                f'请核对修正，或清空总成本仅保留持仓盈亏。'
            ),
        }


def evaluate_reference_quote(
    quote_row: Quote | None,
    asset_type: str,
    market_code: str,
    currency: str,
    status_entry: dict | None = None,
    *,
    stamp: datetime | None = None,
) -> dict | None:
    stamp = stamp or now()
    err = (status_entry or {}).get('error')
    checked_at = (status_entry or {}).get('checked_at')
    if quote_row is None:
        if not err:
            return None
        return {
            'price': None,
            'currency': currency,
            'as_of': None,
            'source': None,
            'delay_label': None,
            'market_state': None,
            'freshness': '获取失败，未用于估算与对账',
            'stale': True,
            'manual_entry': False,
            'error': err,
            'checked_at': checked_at,
        }

    extra = quote_row.extra or {}
    manual_entry = bool(extra.get('manual_entry'))
    mkt = (market_code or extra.get('market') or '').strip().upper()
    kind = (asset_type or extra.get('asset_type') or 'other').strip().lower()
    state = None
    stale = False
    freshness = '参考价有效'

    if quote_row.as_of > stamp + timedelta(minutes=5):
        stale = True
        freshness = '参考价时间晚于当前时间，未用于估算与对账'
    elif kind in {'stock', 'etf'} and mkt in market_mod.MARKETS:
        probe = SimpleNamespace(asset_type=kind, market=mkt, error=None)
        state = market_mod.market_state(probe, stamp)
        sess = market_sessions.get_session_info(mkt, stamp)
        if sess.get('is_anomaly'):
            stale = True
        else:
            expected = stamp if sess.get('is_open') else (sess.get('session_end_utc') or sess.get('session_close_utc'))
            stale = (expected is None) or (quote_row.as_of < expected - timedelta(minutes=30))
        is_open_state = bool(sess.get('is_open'))
        if manual_entry:
            if stale:
                freshness = '手动参考价已过期（早于最近交易日收盘），未用于估算与对账'
            elif is_open_state:
                freshness = '手动输入参考价 · 交易时段有效'
            else:
                freshness = '手动输入参考价 · 休市/最近交易日有效'
        else:
            if stale:
                freshness = '参考行情已过期（早于最近交易日收盘），未用于估算与对账'
            elif is_open_state:
                freshness = '交易时段参考行情'
            else:
                freshness = '休市 · 最近交易日收盘参考'
    elif kind == 'fund':
        stale = stamp - quote_row.as_of > timedelta(days=7)
        freshness = (
            '净值参考已过期，未用于估算与对账' if stale
            else ('手动输入参考净值' if manual_entry else '已公布日终净值参考')
        )
    elif kind == 'crypto':
        max_age = timedelta(hours=24) if manual_entry else timedelta(minutes=5)
        stale = stamp - quote_row.as_of > max_age
        freshness = (
            '参考行情已过期，未用于估算与对账' if stale
            else ('手动输入参考价' if manual_entry else '近期现货参考行情')
        )
    else:
        stale = stamp - quote_row.as_of > timedelta(days=7)
        freshness = '手动参考价已过期，未用于估算与对账' if stale else '手动输入参考价'

    return {
        'price': decimal_text(quote_row.price),
        'currency': quote_row.currency,
        'as_of': quote_row.as_of.isoformat(),
        'source': quote_row.source,
        'delay_label': extra.get('delay_label') or ('手动输入参考价' if manual_entry else '参考行情'),
        'market_state': state,
        'freshness': freshness,
        'stale': stale,
        'manual_entry': manual_entry,
        'error': err,
        'checked_at': checked_at,
    }


def manual_valuation(record, ref_quote: dict | None = None) -> dict:
    with localcontext() as ctx:
        ctx.prec = 192
        return _manual_valuation_impl(record, ref_quote)


def _manual_valuation_impl(record, ref_quote: dict | None = None) -> dict:
    value = Decimal(record.value)
    entered_cost = Decimal(record.cost) if record.cost is not None else None
    entered_qty = Decimal(record.quantity) if record.quantity is not None else None
    reported_profit = Decimal(record.profit) if record.profit is not None else None
    reported_kind = record.profit_kind

    conflict_info = None
    if reported_kind == 'holding' and reported_profit is not None:
        # Explicit holding P&L takes priority over conflicting or missing total cost.
        profit = reported_profit
        profit_kind = 'holding'
        implied_cost = value - reported_profit
        conflict_info = _check_cost_profit_conflict(value, entered_cost, reported_profit, reported_kind, entered_qty)
        if implied_cost < 0:
            effective_cost = entered_cost
            cost_source = 'entered' if entered_cost is not None else 'none'
            cost_is_estimated = False
            roi = None
        elif entered_cost is None or conflict_info is not None:
            effective_cost = implied_cost
            cost_source = 'derived_from_holding_profit'
            cost_is_estimated = True
            roi = profit / effective_cost if effective_cost > 0 else None
        else:
            effective_cost = entered_cost
            cost_source = 'entered'
            cost_is_estimated = False
            roi = profit / effective_cost if effective_cost > 0 else None
    elif entered_cost is not None:
        effective_cost = entered_cost
        cost_source = 'entered'
        cost_is_estimated = False
        profit = value - entered_cost
        profit_kind = 'holding'
        roi = profit / entered_cost if entered_cost > 0 else None
    else:
        # Cumulative or unspecified profit must NEVER be treated as holding P&L or used to derive cost.
        effective_cost = None
        cost_source = 'none'
        cost_is_estimated = False
        profit = reported_profit
        profit_kind = reported_kind
        roi = None

    # Quantity estimation (when missing) or quote reconciliation (when entered). Never overwrite entered quantity.
    ref_price = (
        Decimal(ref_quote['price'])
        if ref_quote and ref_quote.get('price') is not None
        else None
    )
    ref_reliable = bool(ref_quote and not ref_quote.get('stale') and ref_price is not None and ref_price > 0)
    reconciliation = None

    if entered_qty is not None:
        effective_qty = entered_qty
        quantity_source = 'entered'
        quantity_is_estimated = False
        if entered_qty > 0 and ref_price is not None and ref_price > 0:
            if ref_reliable:
                quote_val = ref_price * entered_qty
                val_diff = value - quote_val
                val_diff_pct = (val_diff / quote_val) if quote_val > 0 else None
                implied_price = _quantize_derived(value / entered_qty)
                abs_pct = abs(val_diff_pct) if val_diff_pct is not None else Decimal('0')
                if abs_pct <= Decimal('0.01'):
                    rec_status = 'aligned'
                    rec_msg = '与参考行情基本一致'
                elif abs_pct <= Decimal('0.05'):
                    rec_status = 'minor_diff'
                    rec_msg = '与参考行情存在轻微偏差（可能由估值时点或盘后波动引起）'
                else:
                    rec_status = 'mismatch'
                    rec_msg = '与参考行情偏差较大，请核对市值、数量或价格时间'
                reconciliation = {
                    'status': rec_status,
                    'reference_price': decimal_text(ref_price),
                    'reference_as_of': ref_quote.get('as_of'),
                    'reference_source': ref_quote.get('source'),
                    'quote_value': decimal_text(_quantize_derived(quote_val)),
                    'value_diff': decimal_text(_quantize_derived(val_diff)),
                    'value_diff_pct': decimal_text(_quantize_derived(val_diff_pct)),
                    'implied_price': decimal_text(implied_price),
                    'message': rec_msg,
                }
            else:
                reconciliation = {
                    'status': 'stale_quote',
                    'reference_price': decimal_text(ref_price),
                    'reference_as_of': ref_quote.get('as_of'),
                    'reference_source': ref_quote.get('source'),
                    'quote_value': None,
                    'value_diff': None,
                    'value_diff_pct': None,
                    'implied_price': decimal_text(_quantize_derived(value / entered_qty)),
                    'message': '参考行情已过期，未执行市值对账',
                }
    elif ref_reliable:
        effective_qty = _quantize_derived(value / ref_price) if value > 0 else Decimal('0')
        quantity_source = 'estimated_from_quote'
        quantity_is_estimated = True
    else:
        effective_qty = None
        quantity_source = 'none'
        quantity_is_estimated = False

    avg_cost = (
        _quantize_derived(effective_cost / effective_qty)
        if effective_cost is not None and effective_qty is not None and effective_qty > 0
        else None
    )
    avg_cost_is_estimated = bool(avg_cost is not None and (cost_is_estimated or quantity_is_estimated))

    return {
        'value': decimal_text(value),
        'cost': decimal_text(effective_cost),
        'entered_cost': decimal_text(entered_cost),
        'cost_source': cost_source,
        'cost_is_estimated': cost_is_estimated,
        'quantity': decimal_text(effective_qty),
        'entered_quantity': decimal_text(entered_qty),
        'quantity_source': quantity_source,
        'quantity_is_estimated': quantity_is_estimated,
        'avg_cost': decimal_text(avg_cost),
        'avg_cost_is_estimated': avg_cost_is_estimated,
        'profit': decimal_text(profit),
        'return': decimal_text(roi),
        'profit_kind': profit_kind,
        'cost_conflict': conflict_info is not None,
        'cost_conflict_kind': conflict_info['kind'] if conflict_info else None,
        'cost_conflict_message': conflict_info['message'] if conflict_info else None,
        'quote_reconciliation': reconciliation,
    }


def _collect_verifiable_manual_targets(session, filter_keys: set[str] | None = None) -> list[dict]:
    accounts = {item.id: item for item in session.scalars(select(Account))}
    snapshots = {
        key: row for key, row in latest_snapshots(session).items()
        if not row.archived and (key[0] in accounts or parse_unassigned_currency(key[0]) is not None)
    }
    instruments = {(i.account_id, i.symbol): i for i in session.scalars(select(Instrument))}
    targets_by_key: dict[str, dict] = {}
    for key, manual in snapshots.items():
        account = accounts.get(key[0])
        currency = account.currency if account is not None else parse_unassigned_currency(key[0])
        if not currency:
            continue
        asset_type, market_code, market_symbol = _resolve_metadata(manual, instruments.get(key), True)
        if asset_type not in {'stock', 'etf'}:
            continue
        canonical = canonical_instrument(asset_type, market_code, market_symbol, key[1], currency)
        if canonical is None:
            continue
        canonical_key, canonical_code = canonical
        if filter_keys and canonical_key not in filter_keys:
            continue
        if canonical_key not in targets_by_key:
            targets_by_key[canonical_key] = {
                'canonical_key': canonical_key,
                'symbol': key[1],
                'provider_symbol': canonical_code,
                'asset_type': asset_type,
                'market': market_code,
                'currency': currency,
            }
    return [targets_by_key[k] for k in sorted(targets_by_key.keys())]


def verify_manual_quotes(session_factory, filter_keys: list[str] | None = None) -> dict:
    """Actively fetch stock/ETF reference quotes for manual holdings (including source-free). Never called on dashboard read."""
    key_set = {k.strip() for k in (filter_keys or []) if k and k.strip()} or None
    with session_factory() as s:
        targets = _collect_verifiable_manual_targets(s, key_set)
    if not targets:
        return {
            'checked': 0,
            'updated': 0,
            'failed': 0,
            'results': [],
            'message': '当前没有可联网核验的股票或 ETF 手填持仓（请确认已标注品种为股票/ETF 及所属市场）。',
        }

    fetched: list[tuple[dict, dict | None, str | None]] = []
    for target in targets:
        probe = SimpleNamespace(
            asset_type=target['asset_type'],
            market=target['market'],
            provider_symbol=target['provider_symbol'],
            currency=target['currency'],
            error=None,
        )
        try:
            data = market_mod.fetch_quote(probe)
            fetched.append((target, data, None))
        except ValueError as exc:
            fetched.append((target, None, str(exc)))
        except Exception as exc:
            fetched.append((target, None, f'行情服务暂不可用（{type(exc).__name__}），可稍后重试或手动输入参考价。'))

    results = []
    updated = 0
    failed = 0
    status_updates: dict[str, dict | None] = {}
    stamp = now()
    with session_factory.begin() as s:
        existing_quotes = _load_latest_reference_quotes(s)
        for target, data, err in fetched:
            ckey = target['canonical_key']
            if err is not None or data is None:
                failed += 1
                msg = err or '行情获取失败，可稍后重试或手动输入参考价。'
                status_updates[ckey] = {'error': msg, 'checked_at': stamp.isoformat()}
                results.append({
                    'canonical_key': ckey,
                    'symbol': target['symbol'],
                    'currency': target['currency'],
                    'ok': False,
                    'error': msg,
                })
                continue

            prior_q = existing_quotes.get(ckey)
            if prior_q is not None and data['as_of'] < prior_q.as_of:
                failed += 1
                msg = '数据源返回价格早于已存最新参考价，已保留较新价格。'
                status_updates[ckey] = {'error': msg, 'checked_at': stamp.isoformat()}
                results.append({
                    'canonical_key': ckey,
                    'symbol': target['symbol'],
                    'currency': target['currency'],
                    'ok': False,
                    'error': msg,
                })
                continue

            extra = {
                **data['extra'],
                'canonical_key': ckey,
                'provider_symbol': target['provider_symbol'],
                'market': target['market'],
                'manual_reference_only': True,
                'retrieved_at': stamp.isoformat(),
            }
            if prior_q is None or prior_q.as_of != data['as_of'] or Decimal(prior_q.price) != Decimal(data['price']) or not (prior_q.extra or {}).get('manual_reference_only'):
                q_row = Quote(
                    symbol=target['provider_symbol'],
                    currency=target['currency'],
                    price=data['price'],
                    as_of=data['as_of'],
                    source=data['source'],
                    instrument_id=None,
                    extra=extra,
                )
                s.add(q_row)
            else:
                q_row = prior_q
            status_updates[ckey] = None
            updated += 1
            evaluated = evaluate_reference_quote(
                q_row, target['asset_type'], target['market'], target['currency'], None, stamp=stamp
            )
            results.append({
                'canonical_key': ckey,
                'symbol': target['symbol'],
                'currency': target['currency'],
                'ok': True,
                'price': decimal_text(data['price']),
                'as_of': data['as_of'].isoformat(),
                'source': data['source'],
                'stale': bool(evaluated['stale']) if evaluated else False,
                'freshness': evaluated['freshness'] if evaluated else '',
            })
        save_manual_quote_status(s, status_updates)

    return {
        'checked': len(targets),
        'updated': updated,
        'failed': failed,
        'results': results,
    }


def save_manual_reference_quote(session, body: ManualReferenceQuoteInput) -> dict:
    stamp = now()
    if body.as_of > stamp + timedelta(minutes=5):
        raise HTTPException(422, '参考价时间不能晚于当前时间。')
    canonical = canonical_instrument(body.asset_type, body.market, body.market_symbol, body.symbol, body.currency)
    if canonical is not None:
        ref_key, code = canonical
    else:
        if not body.account_id:
            raise HTTPException(422, '未识别标准市场代码时，请指定对应持仓记录。')
        unassigned_cur = parse_unassigned_currency(body.account_id)
        if unassigned_cur is None:
            acc = session.scalar(select(Account).where(Account.id == body.account_id))
            if acc is None:
                raise HTTPException(404, '账户不存在。')
            if acc.currency != body.currency:
                raise HTTPException(422, '参考价币种与持仓币种不一致。')
        elif unassigned_cur != body.currency:
            raise HTTPException(422, '参考价币种与持仓币种不一致。')
        ref_key = f'unconfirmed:{body.account_id}:{body.symbol}'
        code = body.symbol

    src_text = body.source.strip()
    source_label = src_text if src_text.startswith('手工参考价') else f'手工参考价：{src_text}'
    q_row = Quote(
        symbol=code,
        currency=body.currency,
        price=body.price,
        as_of=body.as_of,
        source=source_label,
        instrument_id=None,
        extra={
            'canonical_key': ref_key,
            'market': body.market.strip().upper(),
            'asset_type': body.asset_type,
            'manual_reference_only': True,
            'manual_entry': True,
            'delay_label': '手动输入参考价',
            'retrieved_at': stamp.isoformat(),
        },
    )
    session.add(q_row)
    save_manual_quote_status(session, {ref_key: None})
    evaluated = evaluate_reference_quote(q_row, body.asset_type, body.market, body.currency, None, stamp=stamp)
    return {
        'canonical_key': ref_key,
        'reference_quote': evaluated,
    }


def _load_latest_reference_quotes(session) -> dict[str, Quote]:
    instruments_by_id = {i.id: i for i in session.scalars(select(Instrument))}
    latest_by_key: dict[str, Quote] = {}
    query = select(Quote).order_by(
        Quote.as_of.desc(),
        Quote.extra['retrieved_at'].as_string().desc().nulls_last(),
    )
    for q in session.scalars(query):
        extra = q.extra or {}
        if extra.get('retired_mapping'):
            continue
        ref_key = None
        if extra.get('manual_reference_only') and extra.get('canonical_key'):
            ref_key = str(extra['canonical_key'])
        elif q.instrument_id and q.instrument_id in instruments_by_id:
            inst = instruments_by_id[q.instrument_id]
            canon = canonical_instrument(inst.asset_type, inst.market, inst.provider_symbol, inst.symbol, inst.currency)
            if canon is not None and inst.currency == q.currency:
                ref_key = canon[0]
        if ref_key and ref_key not in latest_by_key:
            latest_by_key[ref_key] = q
    return latest_by_key


def canonical_instrument(asset_type, market, market_symbol, symbol, currency):
    """Return (canonical_key, canonical_code) only for confirmed, unambiguous instruments."""
    kind = 'stock' if asset_type == 'etf' else (asset_type or 'other').strip().lower()
    mkt = (market or '').strip().upper()
    cur = (currency or '').strip().upper()
    raw = (market_symbol or symbol or '').strip().upper()
    if not raw or not mkt or not cur:
        return None

    if kind == 'stock':
        if EQUITY_MARKETS.get(mkt) != cur:
            return None
        if '/' in raw or raw.endswith(STOCK_TOKEN_SUFFIXES):
            return None
        if mkt == 'US':
            code = re.sub(r'[\s.]+', '-', raw)
            if not re.fullmatch(r'[A-Z][A-Z0-9-]{0,19}', code) or code.endswith(STOCK_TOKEN_SUFFIXES):
                return None
            return f'stock:US:{cur}:{code}', code
        if mkt == 'HK':
            base = raw[:-3] if raw.endswith('.HK') else raw
            if not re.fullmatch(r'\d{1,5}', base):
                return None
            num = int(base)
            if num <= 0:
                return None
            padded = str(num).zfill(4)
            return f'stock:HK:{cur}:{padded}.HK', f'{padded}.HK'
        if mkt == 'CN_SH':
            base = raw[:-3] if raw.endswith(('.SS', '.SH')) else raw
            if not re.fullmatch(r'\d{6}', base):
                return None
            return f'stock:CN_SH:{cur}:{base}.SS', f'{base}.SS'
        if mkt == 'CN_SZ':
            base = raw[:-3] if raw.endswith('.SZ') else raw
            if not re.fullmatch(r'\d{6}', base):
                return None
            return f'stock:CN_SZ:{cur}:{base}.SZ', f'{base}.SZ'
        if mkt == 'JP':
            base = raw[:-2] if raw.endswith('.T') else raw
            if not re.fullmatch(r'\d{4}', base):
                return None
            return f'stock:JP:{cur}:{base}.T', f'{base}.T'
        if mkt == 'GB':
            base = raw[:-2] if raw.endswith('.L') else raw
            if not re.fullmatch(r'[A-Z0-9]{1,6}', base):
                return None
            return f'stock:GB:{cur}:{base}.L', f'{base}.L'
        if mkt == 'MY':
            base = raw[:-3] if raw.endswith('.KL') else raw
            if not re.fullmatch(r'[A-Z0-9]{4,8}', base):
                return None
            return f'stock:MY:{cur}:{base}.KL', f'{base}.KL'
        return None

    if kind == 'fund':
        if FUND_MARKETS.get(mkt) != cur:
            return None
        if mkt == 'FUND_CN':
            if not re.fullmatch(r'\d{6}', raw):
                return None
            return f'fund:FUND_CN:{cur}:{raw}', raw
        if re.fullmatch(r'[A-Z0-9.-]{1,20}', raw) and not raw.endswith(STOCK_TOKEN_SUFFIXES):
            return f'fund:{mkt}:{cur}:{raw}', raw
        return None

    if kind == 'crypto':
        if mkt != 'CRYPTO':
            return None
        if raw.endswith(('-SWAP', '-PERP', '_SWAP', '_PERP')) or re.search(r'-\d{6}$', raw):
            return None
        pair = re.fullmatch(r'([A-Z0-9]{1,20})[-/]([A-Z0-9]{2,10})', raw)
        if pair:
            base, quote = pair.group(1), pair.group(2)
            if quote != cur or base == cur or base not in RECOGNIZED_CRYPTO_ASSETS:
                return None
            return f'crypto:CRYPTO:{cur}:{base}', base
        if re.fullmatch(r'[A-Z0-9]{1,20}', raw) and raw != cur and raw in RECOGNIZED_CRYPTO_ASSETS:
            return f'crypto:CRYPTO:{cur}:{raw}', raw
        return None

    return None


def _display_category(asset_type: str | None) -> str:
    kind = (asset_type or 'other').strip().lower()
    if kind in {'stock', 'etf', 'fund', 'crypto'}:
        return kind
    return 'unclassified'


def _types_compatible(a: str, b: str) -> bool:
    return a == b or {a, b} == {'stock', 'etf'}


def _aggregate_assets(positions):
    buckets = defaultdict(list)
    canonical_codes = {}
    for pos in positions:
        key = pos['instrument_key']
        buckets[key].append(pos)
        if pos.get('canonical_code'):
            canonical_codes[key] = pos['canonical_code']

    assets = []
    for key, rows in buckets.items():
        first = rows[0]
        confirmed = bool(first['instrument_confirmed'])
        currency = first['currency']
        distinct_symbols = {r['symbol'] for r in rows}
        display_symbol = first['symbol'] if len(distinct_symbols) == 1 else canonical_codes.get(key, first['symbol'])
        market_symbols = {r['market_symbol'] for r in rows if r.get('market_symbol')}
        display_market_symbol = (
            next(iter(market_symbols)) if len(market_symbols) == 1
            else canonical_codes.get(key, first['market_symbol'])
        )

        known_values = [Decimal(r['value']) for r in rows if r['value'] is not None]
        value_complete = len(known_values) == len(rows)
        total_value = sum(known_values, Decimal(0)) if value_complete else None
        known_value = sum(known_values, Decimal(0)) if known_values else None

        all_qty = all(r['quantity'] is not None for r in rows)
        total_qty = sum((Decimal(r['quantity']) for r in rows), Decimal(0)) if all_qty else None
        qty_is_estimated = bool(all_qty and any(r.get('quantity_is_estimated') for r in rows))

        all_cost = all(r['cost'] is not None for r in rows)
        total_cost = sum((Decimal(r['cost']) for r in rows), Decimal(0)) if all_cost else None
        cost_is_estimated = bool(all_cost and any(r.get('cost_is_estimated') for r in rows))

        avg_cost = (
            _quantize_derived(total_cost / total_qty)
            if total_cost is not None and total_qty is not None and total_qty > 0
            else None
        )
        avg_cost_is_estimated = bool(avg_cost is not None and (cost_is_estimated or qty_is_estimated))

        if len(rows) == 1:
            total_profit = first['profit']
            total_return = first['return']
            profit_kind = first['profit_kind']
        elif all(r['profit_kind'] == 'holding' and r['profit'] is not None for r in rows) or (value_complete and all_cost):
            from .holding_timeline import compute_holding_pnl_and_return
            total_profit, total_return, profit_kind = compute_holding_pnl_and_return(
                rows=rows,
                total_value=total_value,
                total_cost=total_cost,
                value_complete=value_complete,
                all_cost=all_cost,
            )
        else:
            total_return = None
            kinds = {r['profit_kind'] for r in rows}
            all_profit = all(r['profit'] is not None for r in rows)
            if all_profit and len(kinds) == 1:
                only_kind = next(iter(kinds))
                if only_kind in {'holding', 'cumulative'}:
                    total_profit = decimal_text(sum((Decimal(r['profit']) for r in rows), Decimal(0)))
                    profit_kind = only_kind
                else:
                    total_profit = None
                    profit_kind = 'unspecified'
            else:
                total_profit = None
                profit_kind = 'mixed' if len(kinds) > 1 else (next(iter(kinds)) if len(kinds) == 1 else 'unspecified')

        stamps = [r['as_of'] for r in rows if r.get('as_of')]
        latest_as_of = max(stamps, key=lambda s: datetime.fromisoformat(s)) if stamps else None
        distinct_stamps = {datetime.fromisoformat(s) for s in stamps}
        mixed_as_of = len(distinct_stamps) > 1 or (len(stamps) != len(rows) and len(rows) > 1)

        if len(rows) == 1:
            market_url = first['market_url']
        else:
            custom_urls = {r['market_url'] for r in rows if r.get('market_url')}
            market_url = next(iter(custom_urls)) if len(custom_urls) == 1 else None

        conflict_count = sum(1 for r in rows if r['conflict'])
        needs_choice_count = sum(1 for r in rows if r['needs_choice'])
        source_summaries = []
        seen_sources = set()
        for r in rows:
            src_key = (r['account_id'], r['source'])
            if src_key in seen_sources:
                continue
            seen_sources.add(src_key)
            source_summaries.append({
                'account_id': r['account_id'],
                'account_name': r['account_name'],
                'platform': r['platform'],
                'has_source': r['has_source'],
                'source': r['source'],
            })

        row_types = {r['asset_type'] for r in rows}
        if 'etf' in row_types and row_types <= {'stock', 'etf'}:
            agg_asset_type = 'etf'
        else:
            agg_asset_type = first['asset_type']

        has_cost_conflict = any(r.get('cost_conflict') for r in rows)
        has_quote_reconciliation_issue = any(
            (r.get('quote_reconciliation') or {}).get('status') == 'mismatch' for r in rows
        )
        ref_quotes = [r['reference_quote'] for r in rows if r.get('reference_quote')]
        shared_ref_quote = ref_quotes[0] if ref_quotes else None

        assets.append({
            'key': key,
            'confirmed': confirmed,
            'symbol': display_symbol,
            'currency': currency,
            'asset_type': agg_asset_type,
            'display_category': _display_category(agg_asset_type),
            'market': first['market'],
            'market_symbol': display_market_symbol,
            'market_url': market_url,
            'value': decimal_text(total_value),
            'known_value': decimal_text(known_value),
            'value_complete': value_complete,
            'cost': decimal_text(total_cost),
            'cost_is_estimated': cost_is_estimated,
            'quantity': decimal_text(total_qty),
            'quantity_is_estimated': qty_is_estimated,
            'avg_cost': decimal_text(avg_cost),
            'avg_cost_is_estimated': avg_cost_is_estimated,
            'profit': total_profit,
            'return': total_return,
            'profit_kind': profit_kind,
            'as_of': latest_as_of,
            'mixed_as_of': mixed_as_of,
            'row_count': len(rows),
            'has_manual': any(r['source'] == 'manual' for r in rows),
            'has_ledger': any(r['source'] == 'ledger' for r in rows),
            'conflict_count': conflict_count,
            'needs_choice_count': needs_choice_count,
            'conflict': conflict_count > 0,
            'needs_choice': needs_choice_count > 0,
            'has_cost_conflict': has_cost_conflict,
            'has_quote_reconciliation_issue': has_quote_reconciliation_issue,
            'reference_quote': shared_ref_quote,
            'sources': source_summaries,
            'rows': rows,
        })

    assets.sort(key=lambda a: (a['currency'], a['symbol'], a['key']))
    return assets


def _resolve_metadata(manual, instrument, use_manual):
    inst_type = instrument.asset_type if instrument else 'other'
    inst_market = instrument.market if instrument else ''
    inst_symbol = instrument.provider_symbol if instrument else ''

    if use_manual and manual is not None:
        asset_type = manual.asset_type if manual.asset_type != 'other' else inst_type
        market = manual.market or (inst_market if instrument and _types_compatible(asset_type, inst_type) else '')
        market_symbol = manual.market_symbol or (
            inst_symbol if instrument and _types_compatible(asset_type, inst_type) and market == inst_market else ''
        )
        return asset_type, market, market_symbol

    if instrument is not None:
        return inst_type, inst_market, inst_symbol

    if manual is not None and (manual.asset_type != 'other' or manual.market or manual.market_symbol):
        return manual.asset_type, manual.market, manual.market_symbol

    return 'other', '', ''


class CashBalanceInput(BaseModel):
    currency: str = Field(pattern=r'^[A-Z]{3,8}$')
    amount: str | None = Field(pattern=r'^[0-9]{1,18}(?:[.][0-9]{1,12})?$')
    expected: str | None


def cash_key():
    owner = request_owner.get()
    if not owner or owner in {'__no_owner__', '__anonymous__'}:
        raise HTTPException(403, '缺少当前用户。')
    return 'portfolio_cash:' + owner


def save_cash_balance(session, body: CashBalanceInput):
    key = cash_key()
    from .analytics.backfill import acquire_owner_input_lock

    acquire_owner_input_lock(session, key[len('portfolio_cash:'):])
    session.execute(insert(Setting).values(key=key, value={}).on_conflict_do_nothing(index_elements=['key']))
    record = session.scalar(select(Setting).where(Setting.key == key).with_for_update())
    values = dict(record.value)
    if values.get(body.currency) != body.expected:
        raise HTTPException(409, '现金已在其他窗口更新，请刷新后再编辑。')
    if body.amount is None:
        values.pop(body.currency, None)
    else:
        values[body.currency] = decimal_text(Decimal(body.amount))
    record.value = values
    from . import v3_relational as _v3r
    _v3r.sync_cash_balance_v3(session, key[len('portfolio_cash:'):], body.currency, values.get(body.currency))
    from .analytics.backfill import try_record_recalc_invalidation
    try_record_recalc_invalidation(session, key[len('portfolio_cash:'):], body.currency, now(), 'manual_cash_update')
    return {'currency': body.currency, 'amount': values.get(body.currency)}


def build_holding_view(session, portfolio):
    accounts = {item.id: item for item in session.scalars(select(Account))}
    snapshots = {
        key: row for key, row in latest_snapshots(session).items()
        if key[0] in accounts or parse_unassigned_currency(key[0]) is not None
    }
    ledger = {(p['source_account_id'], p['symbol']): p for p in portfolio['positions']}
    excluded_map = load_excluded_ledger_map(session)
    effective_ledger = {key: row for key, row in ledger.items() if key not in excluded_map}
    instruments = {(i.account_id, i.symbol): i for i in session.scalars(select(Instrument))}
    links = {(i.account_id, i.symbol): i.url for i in session.scalars(select(HoldingLink))}
    ref_quotes_by_key = _load_latest_reference_quotes(session)
    quote_status_map = load_manual_quote_status(session)
    eval_stamp = now()
    active = {key: row for key, row in snapshots.items() if not row.archived}
    groups = defaultdict(lambda: {'cash': Decimal(0), 'market_value': Decimal(0), 'complete': True, 'count': 0, 'asset_count': 0})
    positions = []
    excluded_ledger_items = []
    with localcontext() as ctx:
        ctx.prec = 192
        for group in portfolio['groups']:
            groups[group['currency']]['cash'] = Decimal(group['cash'])
        # Pair same-account manual/ledger rows that represent the same confirmed canonical instrument
        # (e.g., manual `BRK-B` vs IBKR ledger `BRK B` both resolving to `stock:US:USD:BRK-B`)
        # so they trigger source-conflict arbitration instead of silently double-counting!
        ledger_by_acct_canon: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
        for lkey in sorted(effective_ledger.keys()):
            l_acct = accounts.get(lkey[0])
            l_cur = l_acct.currency if l_acct is not None else parse_unassigned_currency(lkey[0])
            if not l_cur:
                continue
            l_inst = instruments.get(lkey)
            l_atype, l_mkt, l_msym = _resolve_metadata(None, l_inst, False)
            l_canon = canonical_instrument(l_atype, l_mkt, l_msym, lkey[1], l_cur)
            if l_canon is not None:
                ledger_by_acct_canon[(lkey[0], l_canon[0])].append(lkey)

        alias_manual_to_ledger: dict[tuple[str, str], tuple[str, str]] = {}
        alias_ledger_to_manual: dict[tuple[str, str], tuple[str, str]] = {}
        for mkey in sorted(active.keys()):
            if mkey in effective_ledger:
                continue
            m_acct = accounts.get(mkey[0])
            m_cur = m_acct.currency if m_acct is not None else parse_unassigned_currency(mkey[0])
            if not m_cur:
                continue
            m_row = active[mkey]
            m_inst = instruments.get(mkey)
            m_atype, m_mkt, m_msym = _resolve_metadata(m_row, m_inst, True)
            m_canon = canonical_instrument(m_atype, m_mkt, m_msym, mkey[1], m_cur)
            if m_canon is None:
                continue
            cands = ledger_by_acct_canon.get((mkey[0], m_canon[0])) or []
            if len(cands) == 1 and cands[0] not in active and cands[0] not in alias_ledger_to_manual:
                alias_manual_to_ledger[mkey] = cands[0]
                alias_ledger_to_manual[cands[0]] = mkey

        for key in sorted(effective_ledger.keys() | active.keys()):
            if key in alias_manual_to_ledger:
                continue
            account = accounts.get(key[0])
            currency = account.currency if account is not None else parse_unassigned_currency(key[0])
            if not currency:
                continue
            paired_mkey = alias_ledger_to_manual.get(key)
            manual = active.get(paired_mkey) if paired_mkey is not None else active.get(key)
            imported = effective_ledger.get(key)
            instrument = instruments.get(key) or (instruments.get(paired_mkey) if paired_mkey is not None else None)
            conflict = manual is not None and imported is not None
            choice = manual.source_choice if conflict else None
            use_manual = manual is not None and (imported is None or choice == 'manual')
            eff_sym = (paired_mkey[1] if (use_manual and paired_mkey is not None) else key[1])
            asset_type, market, market_symbol = _resolve_metadata(manual, instrument, use_manual)
            canonical = canonical_instrument(asset_type, market, market_symbol, eff_sym, currency)
            if canonical is not None:
                instrument_key, canonical_code = canonical
                instrument_confirmed = True
            else:
                instrument_key = f'unconfirmed:{key[0]}:{eff_sym}'
                canonical_code = None
                instrument_confirmed = False

            if use_manual:
                raw_ref_q = ref_quotes_by_key.get(instrument_key)
                if raw_ref_q is not None and raw_ref_q.currency != currency:
                    raw_ref_q = None
                ref_quote = evaluate_reference_quote(
                    raw_ref_q,
                    asset_type,
                    market,
                    currency,
                    quote_status_map.get(instrument_key),
                    stamp=eval_stamp,
                )
                val_info = manual_valuation(manual, ref_quote)
                quote_verifiable = bool(instrument_confirmed and asset_type in {'stock', 'etf'} and market in market_mod.MARKETS)
                values = {
                    **val_info,
                    'as_of': manual.as_of.isoformat(),
                    'reported_profit': decimal_text(manual.profit),
                    'reported_profit_kind': manual.profit_kind,
                    'note': manual.note,
                    'quote_source': ref_quote['source'] if ref_quote else None,
                    'quote_price': ref_quote['price'] if ref_quote else None,
                    'quote_delay_label': ref_quote['delay_label'] if ref_quote else None,
                    'quote_freshness': ref_quote['freshness'] if ref_quote else None,
                    'quote_nav_date': None,
                    'reference_quote': ref_quote,
                    'quote_verifiable': quote_verifiable,
                }
            else:
                quote = imported.get('quote') or {}
                values = {
                    **{field: imported[field] for field in ('value', 'cost', 'quantity', 'return')},
                    'entered_cost': imported['cost'],
                    'cost_source': 'ledger',
                    'cost_is_estimated': False,
                    'entered_quantity': imported['quantity'],
                    'quantity_source': 'ledger',
                    'quantity_is_estimated': False,
                    'avg_cost': imported.get('average_cost'),
                    'avg_cost_is_estimated': False,
                    'profit': imported['pnl'], 'profit_kind': 'holding',
                    'cost_conflict': False,
                    'cost_conflict_kind': None,
                    'cost_conflict_message': None,
                    'quote_reconciliation': None,
                    'reference_quote': None,
                    'quote_verifiable': False,
                    'as_of': quote.get('as_of'),
                    'note': manual.note if manual else '',
                    'quote_source': quote.get('source'),
                    'quote_price': quote.get('price'),
                    'quote_delay_label': quote.get('delay_label'),
                    'quote_freshness': quote.get('freshness'),
                    'quote_nav_date': quote.get('nav_date'),
                }

            positions.append({
                **account_fields(account, account_id=key[0], currency=currency), **values, 'symbol': eff_sym,
                'source': 'manual' if use_manual else 'ledger', 'manual_id': manual.id if manual else None,
                'source_choice': choice, 'conflict': conflict, 'needs_choice': conflict and choice is None,
                'asset_type': asset_type, 'display_category': _display_category(asset_type),
                'market': market, 'market_symbol': market_symbol,
                'market_url': links.get(key) or (links.get(paired_mkey) if paired_mkey is not None else None),
                'instrument_key': instrument_key,
                'instrument_confirmed': instrument_confirmed,
                'canonical_code': canonical_code,
            })
            group = groups[currency]
            group['count'] += 1
            if values['value'] is None:
                group['complete'] = False
            else:
                group['market_value'] += Decimal(values['value'])

        for key in sorted(ledger.keys() & excluded_map.keys()):
            account = accounts.get(key[0])
            if account is None:
                continue
            imported = ledger[key]
            instrument = instruments.get(key)
            quote = imported.get('quote') or {}
            asset_type, market, market_symbol = _resolve_metadata(None, instrument, False)
            excluded_ledger_items.append({
                **account_fields(account),
                'symbol': key[1],
                'value': imported['value'],
                'cost': imported['cost'],
                'quantity': imported['quantity'],
                'profit': imported['pnl'],
                'return': imported['return'],
                'as_of': quote.get('as_of'),
                'quote_source': quote.get('source'),
                'quote_price': quote.get('price'),
                'quote_delay_label': quote.get('delay_label'),
                'quote_freshness': quote.get('freshness'),
                'quote_nav_date': quote.get('nav_date'),
                'asset_type': asset_type,
                'display_category': _display_category(asset_type),
                'market': market,
                'market_symbol': market_symbol,
                'market_url': links.get(key),
                'excluded_at': excluded_map[key].get('excluded_at'),
                'has_manual_override': key in active,
            })

        assets = _aggregate_assets(positions)
        for asset in assets:
            groups[asset['currency']]['asset_count'] += 1

        overrides = session.get(Setting, cash_key()) if request_owner.get() else None
        balances = overrides.value if overrides else {}
        for currency in set(groups) | set(balances):
            group = groups[currency]
            group['ledger_cash'] = decimal_text(group['cash'])
            group['manual_cash'] = balances.get(currency)
            if group['manual_cash'] is not None:
                group['cash'] = Decimal(group['manual_cash'])
        totals = [
            {
                **group, 'currency': currency, 'cash': decimal_text(group['cash']),
                'market_value': decimal_text(group['market_value']),
                'total_value': decimal_text(group['cash'] + group['market_value']),
            }
            for currency, group in sorted(groups.items())
        ]
    return {
        'assets': assets,
        'positions': positions,
        'groups': totals,
        'manual_items': [
            manual_item(row, accounts.get(row.account_id), currency=parse_unassigned_currency(row.account_id))
            for row in snapshots.values()
        ],
        'excluded_ledger_items': excluded_ledger_items,
    }
