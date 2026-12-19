"""Read-only Phase 1 portfolio insights derived from holding_view effective assets."""
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, localcontext
import re

from .manual_holdings import decimal_text

DERIVATIVE_RE = re.compile(r'(?:-(?:SWAP|PERP)|_(?:SWAP|PERP)|-\d{6})$')
CATEGORY_ORDER = ('stock', 'etf', 'fund', 'crypto', 'cash', 'unclassified')


def _is_derivative_row(row: dict) -> bool:
    for field in ('market_symbol', 'symbol'):
        raw = (row.get(field) or '').strip().upper()
        if raw and DERIVATIVE_RE.search(raw):
            return True
    return False


def _display_category(asset_type: str | None) -> str:
    kind = (asset_type or 'other').strip().lower()
    if kind in {'stock', 'etf', 'fund', 'crypto'}:
        return kind
    return 'unclassified'


def _row_crypto_tag(row: dict) -> str | None:
    if _is_derivative_row(row):
        return 'derivative'
    if (row.get('asset_type') or '').strip().lower() != 'crypto':
        return None
    note = (row.get('note') or '').lower()
    if '股票代币' in note or 'stock token' in note or 'stock_token' in note:
        return 'stock_token'
    return None


def _row_holding_pnl_status(row: dict) -> tuple[bool, str]:
    if row.get('value') is None:
        return False, '缺少估值价格'
    kind = row.get('profit_kind') or 'unspecified'
    profit = row.get('profit')
    if kind == 'holding' and profit is not None:
        if row.get('source') == 'ledger':
            return True, '账本持有浮盈亏'
        if row.get('cost_conflict'):
            return True, '优先按持仓盈亏核算（原填总成本存在冲突）'
        if row.get('cost_source') == 'derived_from_holding_profit':
            return True, '按已标注持仓盈亏核算（已反推总成本）'
        if row.get('cost') is not None:
            return True, '按成本核算持有浮盈亏'
        return True, '已标注持有盈亏'
    if kind == 'cumulative':
        return False, '仅有累计收益，暂不并入持有浮盈亏'
    if profit is None:
        return False, '缺少成本与持有盈亏'
    return False, '未注明收益口径，暂不并入持有浮盈亏'


def build_portfolio_insights(holding_view: dict) -> dict:
    """Compute per-currency structure, concentration, holding P&L ranking & scenario metadata."""
    assets_all = holding_view.get('assets') or []
    groups_by_cur = {g['currency']: g for g in (holding_view.get('groups') or [])}

    assets_by_cur: dict[str, list[dict]] = defaultdict(list)
    for asset in assets_all:
        assets_by_cur[asset['currency']].append(asset)

    all_currencies = sorted(set(groups_by_cur.keys()) | set(assets_by_cur.keys()))
    currency_results = []

    with localcontext() as ctx:
        ctx.prec = 192
        for cur in all_currencies:
            group = groups_by_cur.get(cur)
            cash = Decimal(group['cash']) if group and group.get('cash') is not None else Decimal(0)
            raw_assets = assets_by_cur.get(cur, [])

            # First pass: accumulate currency valued non-cash total strictly once from asset['known_value'].
            valued_market_value = Decimal(0)
            for asset in raw_assets:
                if asset.get('known_value') is not None:
                    valued_market_value += Decimal(asset['known_value'])

            total_with_cash = valued_market_value + cash
            cash_for_weight = cash if cash > 0 else Decimal(0)
            weight_denom = valued_market_value + cash_for_weight
            weight_denom_positive = weight_denom > 0
            denom_positive = valued_market_value > 0
            cash_weight = (cash_for_weight / weight_denom) if weight_denom_positive else None

            # Currency-level accumulators
            cur_pnl_sum = Decimal(0)
            cur_pnl_covered_value = Decimal(0)
            cur_pnl_included_rows = 0
            cur_pnl_excluded_rows = 0
            cur_total_rows = 0
            cur_missing_value_rows = 0
            cur_conflict_rows = 0
            cur_needs_choice_rows = 0
            cur_cost_conflict_rows = 0
            cur_derivative_assets = 0
            cur_unclassified_assets = 0
            cur_valued_assets = 0
            cur_unvalued_assets = 0
            all_stamps: list[str] = []
            any_row_missing_stamp = False

            cat_buckets: dict[str, dict] = {}
            insight_assets = []

            for asset in raw_assets:
                rows = asset.get('rows') or []
                asset_known = Decimal(asset['known_value']) if asset.get('known_value') is not None else None
                asset_value_complete = bool(asset.get('value_complete', asset_known is not None))
                category = asset.get('display_category') or _display_category(asset.get('asset_type'))
                if category == 'unclassified':
                    cur_unclassified_assets += 1

                if asset_known is not None:
                    cur_valued_assets += 1
                    weight = asset_known / weight_denom if weight_denom_positive else None
                else:
                    cur_unvalued_assets += 1
                    weight = None

                asset_pnl_sum = Decimal(0)
                asset_pnl_covered = Decimal(0)
                asset_pnl_included = 0
                asset_pnl_excluded = 0
                asset_missing_rows = 0
                asset_is_derivative = False
                asset_crypto_tag: str | None = None
                excluded_reasons: list[str] = []
                enriched_rows = []
                row_stamps: list[str] = []

                for row in rows:
                    cur_total_rows += 1
                    if row.get('value') is None:
                        asset_missing_rows += 1
                        cur_missing_value_rows += 1
                    if row.get('conflict'):
                        cur_conflict_rows += 1
                    if row.get('needs_choice'):
                        cur_needs_choice_rows += 1
                    if row.get('cost_conflict'):
                        cur_cost_conflict_rows += 1

                    stamp = row.get('as_of')
                    if stamp:
                        row_stamps.append(stamp)
                        all_stamps.append(stamp)
                    else:
                        any_row_missing_stamp = True

                    tag = _row_crypto_tag(row)
                    if tag == 'derivative':
                        asset_is_derivative = True
                        asset_crypto_tag = 'derivative'
                    elif tag == 'stock_token' and asset_crypto_tag != 'derivative':
                        asset_crypto_tag = 'stock_token'

                    included, reason = _row_holding_pnl_status(row)
                    if included:
                        row_pnl = Decimal(row['profit'])
                        row_val = Decimal(row['value'])
                        asset_pnl_sum += row_pnl
                        asset_pnl_covered += row_val
                        asset_pnl_included += 1
                        cur_pnl_sum += row_pnl
                        cur_pnl_covered_value += row_val
                        cur_pnl_included_rows += 1
                    else:
                        asset_pnl_excluded += 1
                        cur_pnl_excluded_rows += 1
                        if reason not in excluded_reasons:
                            excluded_reasons.append(reason)

                    enriched_rows.append({
                        **row,
                        'display_category': row.get('display_category') or _display_category(row.get('asset_type')),
                        'crypto_tag': tag,
                        'holding_pnl_included': included,
                        'holding_pnl_reason': reason,
                    })

                if asset_is_derivative:
                    cur_derivative_assets += 1

                if asset_pnl_included == 0:
                    asset_pnl_status = 'none'
                    asset_holding_pnl = None
                elif asset_pnl_included == len(rows):
                    asset_pnl_status = 'full'
                    asset_holding_pnl = asset_pnl_sum
                else:
                    asset_pnl_status = 'partial'
                    asset_holding_pnl = asset_pnl_sum

                asset_pnl_coverage = (
                    asset_pnl_covered / asset_known
                    if asset_known is not None and asset_known > 0
                    else None
                )

                asset_as_of_min = min(row_stamps, key=lambda s: datetime.fromisoformat(s)) if row_stamps else None
                asset_as_of_max = max(row_stamps, key=lambda s: datetime.fromisoformat(s)) if row_stamps else None

                if asset_is_derivative:
                    scenario_eligible = False
                    scenario_reason = '衍生品/合约暂不适用首版普通多头比例测算'
                elif asset_known is None:
                    scenario_eligible = False
                    scenario_reason = '缺少估值价格，暂不可测算'
                else:
                    scenario_eligible = True
                    scenario_reason = None

                partial_valuation = asset_known is not None and not asset_value_complete

                insight_assets.append({
                    'key': asset['key'],
                    'confirmed': bool(asset.get('confirmed')),
                    'symbol': asset['symbol'],
                    'currency': cur,
                    'asset_type': asset.get('asset_type') or 'other',
                    'display_category': category,
                    'crypto_tag': asset_crypto_tag,
                    'market': asset.get('market') or '',
                    'market_symbol': asset.get('market_symbol') or '',
                    'market_url': asset.get('market_url'),
                    'value': asset.get('value'),
                    'known_value': decimal_text(asset_known),
                    'value_complete': asset_value_complete,
                    'partial_valuation': partial_valuation,
                    'missing_value_rows': asset_missing_rows,
                    'weight': decimal_text(weight),
                    'cost': asset.get('cost'),
                    'cost_is_estimated': bool(asset.get('cost_is_estimated')),
                    'quantity': asset.get('quantity'),
                    'quantity_is_estimated': bool(asset.get('quantity_is_estimated')),
                    'avg_cost': asset.get('avg_cost'),
                    'avg_cost_is_estimated': bool(asset.get('avg_cost_is_estimated')),
                    'has_cost_conflict': bool(asset.get('has_cost_conflict')),
                    'return': asset.get('return'),
                    'holding_pnl': decimal_text(asset_holding_pnl),
                    'holding_pnl_covered_value': decimal_text(asset_pnl_covered),
                    'holding_pnl_coverage': decimal_text(asset_pnl_coverage),
                    'holding_pnl_status': asset_pnl_status,
                    'holding_pnl_included_rows': asset_pnl_included,
                    'holding_pnl_excluded_rows': asset_pnl_excluded,
                    'holding_pnl_excluded_reasons': excluded_reasons,
                    'as_of_min': asset_as_of_min,
                    'as_of_max': asset_as_of_max,
                    'mixed_as_of': bool(asset.get('mixed_as_of')),
                    'row_count': len(rows),
                    'has_manual': bool(asset.get('has_manual')),
                    'has_ledger': bool(asset.get('has_ledger')),
                    'conflict_count': int(asset.get('conflict_count') or 0),
                    'needs_choice_count': int(asset.get('needs_choice_count') or 0),
                    'conflict': bool(asset.get('conflict')),
                    'needs_choice': bool(asset.get('needs_choice')),
                    'is_derivative': asset_is_derivative,
                    'scenario_eligible': scenario_eligible,
                    'scenario_ineligible_reason': scenario_reason,
                    'rows': enriched_rows,
                })

                # Category aggregation
                cat_entry = cat_buckets.setdefault(category, {
                    'category': category,
                    'valued_market_value': Decimal(0),
                    'asset_count': 0,
                    'valued_asset_count': 0,
                    'pnl_sum': Decimal(0),
                    'pnl_covered': Decimal(0),
                    'pnl_included_rows': 0,
                    'has_stock_token': False,
                })
                cat_entry['asset_count'] += 1
                if asset_known is not None:
                    cat_entry['valued_market_value'] += asset_known
                    cat_entry['valued_asset_count'] += 1
                if asset_pnl_included > 0:
                    cat_entry['pnl_sum'] += asset_pnl_sum
                    cat_entry['pnl_covered'] += asset_pnl_covered
                    cat_entry['pnl_included_rows'] += asset_pnl_included
                if asset_crypto_tag == 'stock_token':
                    cat_entry['has_stock_token'] = True

            # Sort assets: valued descending by known_value (tie-break by symbol), unvalued at end by symbol.
            insight_assets.sort(
                key=lambda a: (
                    0 if a['known_value'] is not None else 1,
                    -Decimal(a['known_value']) if a['known_value'] is not None else Decimal(0),
                    a['symbol'],
                    a['key'],
                )
            )

            valued_sorted = [a for a in insight_assets if a['known_value'] is not None]

            def _rank_entry(item: dict) -> dict:
                return {
                    'key': item['key'],
                    'symbol': item['symbol'],
                    'value': item['known_value'],
                    'weight': item['weight'],
                    'partial_valuation': item['partial_valuation'],
                }

            largest = _rank_entry(valued_sorted[0]) if valued_sorted else None
            second_largest = _rank_entry(valued_sorted[1]) if len(valued_sorted) >= 2 else None
            top3_items = valued_sorted[:3]
            top3_value = sum((Decimal(a['known_value']) for a in top3_items), Decimal(0)) if top3_items else None
            top3_weight = (top3_value / weight_denom) if (top3_value is not None and weight_denom_positive) else None

            # P&L ranking keys (sorted by holding_pnl descending, tie-break by known_value descending, symbol asc)
            pnl_ranked = [a for a in insight_assets if a['holding_pnl'] is not None]
            pnl_ranked.sort(
                key=lambda a: (
                    -Decimal(a['holding_pnl']),
                    -Decimal(a['known_value']) if a['known_value'] is not None else Decimal(0),
                    a['symbol'],
                    a['key'],
                )
            )

            # Category list sorted by valued_market_value descending, then canonical category order.
            categories = []
            for cat in cat_buckets.values():
                cat_val = cat['valued_market_value']
                cat_weight = cat_val / weight_denom if weight_denom_positive else None
                cat_pnl = cat['pnl_sum'] if cat['pnl_included_rows'] > 0 else None
                cat_cov = cat['pnl_covered'] / cat_val if cat_val > 0 else None
                categories.append({
                    'category': cat['category'],
                    'valued_market_value': decimal_text(cat_val),
                    'weight': decimal_text(cat_weight),
                    'asset_count': cat['asset_count'],
                    'valued_asset_count': cat['valued_asset_count'],
                    'holding_pnl': decimal_text(cat_pnl),
                    'holding_pnl_covered_value': decimal_text(cat['pnl_covered']),
                    'holding_pnl_coverage': decimal_text(cat_cov),
                    'has_stock_token': cat['has_stock_token'],
                })
            if cash > 0:
                categories.append({
                    'category': 'cash',
                    'valued_market_value': decimal_text(cash),
                    'weight': decimal_text(cash / weight_denom) if weight_denom_positive else None,
                    'asset_count': 1,
                    'valued_asset_count': 1,
                    'holding_pnl': None,
                    'holding_pnl_covered_value': '0',
                    'holding_pnl_coverage': None,
                    'has_stock_token': False,
                })
            categories.sort(
                key=lambda c: (
                    -Decimal(c['valued_market_value']),
                    CATEGORY_ORDER.index(c['category']) if c['category'] in CATEGORY_ORDER else 99,
                )
            )

            as_of_min = min(all_stamps, key=lambda s: datetime.fromisoformat(s)) if all_stamps else None
            as_of_max = max(all_stamps, key=lambda s: datetime.fromisoformat(s)) if all_stamps else None
            parsed_stamps = [datetime.fromisoformat(s) for s in all_stamps]
            distinct_instants = set(parsed_stamps)
            distinct_dates = {dt.date() for dt in parsed_stamps}
            mixed_as_of = len(distinct_instants) > 1 or (bool(all_stamps) and any_row_missing_stamp)
            mixed_dates = len(distinct_dates) > 1

            known_holding_pnl = cur_pnl_sum if cur_pnl_included_rows > 0 else None
            pnl_coverage = cur_pnl_covered_value / valued_market_value if denom_positive else None
            pnl_excluded_value = valued_market_value - cur_pnl_covered_value

            data_gaps = []
            if cur_missing_value_rows > 0:
                data_gaps.append({
                    'kind': 'missing_value',
                    'count': cur_missing_value_rows,
                    'message': f'有 {cur_missing_value_rows} 笔持仓缺少估值价格，未计入已估值持仓市值。',
                })
            if cur_needs_choice_rows > 0:
                data_gaps.append({
                    'kind': 'needs_choice',
                    'count': cur_needs_choice_rows,
                    'message': f'有 {cur_needs_choice_rows} 项持仓存在账单与手填冲突，当前暂按生效来源计入，建议前往「我的组合」确认。',
                })
            if cur_cost_conflict_rows > 0:
                data_gaps.append({
                    'kind': 'cost_conflict',
                    'count': cur_cost_conflict_rows,
                    'message': f'有 {cur_cost_conflict_rows} 笔手填持仓的原填总成本与持仓盈亏冲突，当前已优先按持仓盈亏核算并保留原值，建议前往「我的组合」核对。',
                })
            if cur_unclassified_assets > 0:
                data_gaps.append({
                    'kind': 'unclassified',
                    'count': cur_unclassified_assets,
                    'message': f'有 {cur_unclassified_assets} 项持仓暂列「待分类」，可在「我的组合」补充股票、ETF、场外基金或加密货币分类。',
                })
            if cur_pnl_excluded_rows > 0:
                data_gaps.append({
                    'kind': 'pnl_excluded',
                    'count': cur_pnl_excluded_rows,
                    'message': f'有 {cur_pnl_excluded_rows} 笔明细缺少持有浮盈亏（或仅含累计/未注明口径收益），未计入浮盈亏合计。',
                })
            if cur_derivative_assets > 0:
                data_gaps.append({
                    'kind': 'derivative',
                    'count': cur_derivative_assets,
                    'message': f'有 {cur_derivative_assets} 项衍生品/合约持仓，首版单资产情景模拟仅适用于普通多头。',
                })

            currency_results.append({
                'currency': cur,
                'cash': decimal_text(cash),
                'cash_weight': decimal_text(cash_weight),
                'valued_market_value': decimal_text(valued_market_value),
                'total_with_cash': decimal_text(total_with_cash),
                'complete_valuation': cur_missing_value_rows == 0,
                'total_asset_count': len(insight_assets),
                'valued_asset_count': cur_valued_assets,
                'unvalued_asset_count': cur_unvalued_assets,
                'total_row_count': cur_total_rows,
                'missing_value_rows': cur_missing_value_rows,
                'conflict_rows': cur_conflict_rows,
                'needs_choice_rows': cur_needs_choice_rows,
                'derivative_asset_count': cur_derivative_assets,
                'unclassified_asset_count': cur_unclassified_assets,
                'as_of_min': as_of_min,
                'as_of_max': as_of_max,
                'mixed_as_of': mixed_as_of,
                'mixed_dates': mixed_dates,
                'known_holding_pnl': decimal_text(known_holding_pnl),
                'pnl_covered_value': decimal_text(cur_pnl_covered_value),
                'pnl_coverage': decimal_text(pnl_coverage),
                'pnl_included_rows': cur_pnl_included_rows,
                'pnl_excluded_rows': cur_pnl_excluded_rows,
                'pnl_excluded_value': decimal_text(pnl_excluded_value),
                'concentration': {
                    'use_top3': cur_valued_assets > 3,
                    'largest': largest,
                    'second_largest': second_largest,
                    'top3_value': decimal_text(top3_value),
                    'top3_weight': decimal_text(top3_weight),
                    'top3_assets': [_rank_entry(a) for a in top3_items],
                },
                'categories': categories,
                'pnl_ranking_keys': [a['key'] for a in pnl_ranked],
                'assets': insight_assets,
                'data_gaps': data_gaps,
            })

    return {'currencies': currency_results}
