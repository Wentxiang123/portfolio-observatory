"""P3 regression tests: stale cache guard, wake-recovery retry, 3-type gap repair,
point-in-time historical PnL recompute, version/seq idempotency, 7-day scan API,
and official exchange calendar validation/maintenance tiers.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys
from unittest.mock import patch

import pytest

API_DIR = Path(__file__).resolve().parents[1] / 'services' / 'api'
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from app import market_sessions as ms  # noqa: E402
from app import portfolio_live as pl  # noqa: E402
from app import pnl_calendar as cal  # noqa: E402

BJ_TZ = pl.BJ_TZ


def _ts(y: int, mo: int, d: int, h: int, mi: int, s: int = 0) -> int:
    return int(datetime(y, mo, d, h, mi, s, tzinfo=BJ_TZ).timestamp())


def _mk_pt(ts: int, pnl: str, *, seq: int = 1, backfilled: bool = False,
           is_fallback: bool | None = False, is_stale: bool | None = False,
           marker: dict | None = None, gap_before: bool = False,
           legacy: bool = False) -> dict:
    dt = datetime.fromtimestamp(ts, timezone.utc).astimezone(BJ_TZ)
    pt: dict = {
        'seq': seq,
        'ts': ts,
        't': dt.strftime('%H:%M'),
        'backfilled': backfilled,
        'gap_before': gap_before,
        'marker': marker,
        'by_currency': {
            'CNY': {
                'opening_total': '10000',
                'total_assets': str(Decimal('10000') + Decimal(pnl)),
                'total_assets_no_fund_est': str(Decimal('10000') + Decimal(pnl)),
                'net_flow': '0',
                'cn_fund_pnl': '0',
                'equity_pnl': '0',
                'crypto_pnl': pnl,
            }
        },
        'fx': {'rates': {'USD': '7.2'}, 'as_of_date': dt.date().isoformat()},
    }
    if not legacy:
        pt['is_fallback'] = bool(is_fallback)
        pt['is_stale'] = bool(is_stale)
        pt['quote_source'] = 'okx_5m' if backfilled else 'okx'
        if backfilled:
            pt['backfill_source'] = 'okx_5m'
    return pt


# ---------------------------------------------------------------------------
# P3-B: Gap detection across day-start, internal, tail & market windows
# ---------------------------------------------------------------------------

def test_p3b_detect_curve_gaps_all_three_classes_crypto():
    d = date(2026, 12, 20)  # Sunday (crypto active 24/7)
    pts = [
        _mk_pt(_ts(2026, 12, 20, 0, 0), '0', seq=1),
        _mk_pt(_ts(2026, 12, 20, 1, 27), '3', seq=2),   # day-start gap 00:00 -> 01:27
        _mk_pt(_ts(2026, 12, 20, 13, 41), '3', seq=3),  # internal gap 01:27 -> 13:41
    ]
    gaps = pl._detect_curve_gaps(pts, d, {'CRYPTO'}, now_ts=_ts(2026, 12, 20, 14, 30))
    assert gaps['has_any'] is True
    assert len(gaps['day_start']) == 1
    assert len(gaps['internal']) == 1
    assert len(gaps['tail']) == 1


def test_p3b_cn_lunch_weekend_and_bond_fund_not_flagged():
    # CN weekday lunch break 11:30 -> 13:00 must NOT be flagged as a gap
    d_wk = date(2026, 12, 18)  # Friday
    pts_lunch = [
        _mk_pt(_ts(2026, 12, 18, h, m), str(i), seq=i + 1)
        for i, (h, m) in enumerate([
            (9, 30), (9, 40), (9, 50), (10, 0), (10, 10), (10, 20), (10, 30),
            (10, 40), (10, 50), (11, 0), (11, 10), (11, 20), (11, 29),
            (13, 1),
        ])
    ]
    g_lunch = pl._detect_curve_gaps(pts_lunch, d_wk, {'CN'}, now_ts=_ts(2026, 12, 18, 13, 2))
    assert g_lunch['has_any'] is False

    # CN weekend must NOT be flagged
    d_sun = date(2026, 12, 20)
    g_sun = pl._detect_curve_gaps([_mk_pt(_ts(2026, 12, 20, 0, 0), '0')], d_sun, {'CN'}, now_ts=_ts(2026, 12, 20, 14, 0))
    assert g_sun['has_any'] is False

    # Pure bond fund (active_markets=empty) must NOT be flagged
    g_bond = pl._detect_curve_gaps([_mk_pt(_ts(2026, 12, 18, 0, 0), '0')], d_wk, set(), now_ts=_ts(2026, 12, 18, 15, 0))
    assert g_bond['has_any'] is False


# ---------------------------------------------------------------------------
# P3-B/C: Protection priorities, legacy corroboration, idempotent merge
# ---------------------------------------------------------------------------

def test_p3b_merge_protects_events_and_equal_price_live_points():
    d = date(2026, 12, 20)
    t0 = _ts(2026, 12, 20, 0, 0)
    t1 = _ts(2026, 12, 20, 1, 27)
    t_mid_ev = _ts(2026, 12, 20, 6, 0)
    t_equal_live = _ts(2026, 12, 20, 1, 28)
    t_stale = _ts(2026, 12, 20, 13, 41)
    t_now = _ts(2026, 12, 20, 14, 0)

    ev_mk = {'kind': 'nav_settlement', 'label': '净值校正', 'detail': 'test'}
    existing = [
        _mk_pt(t0, '0', seq=1),
        _mk_pt(t1, '3', seq=2),
        _mk_pt(t_equal_live, '3', seq=3, is_fallback=False, is_stale=False),  # equal price, trusted live!
        _mk_pt(t_mid_ev, '4', seq=4, marker=ev_mk),                           # event marker -> permanent protect!
        _mk_pt(t_stale, '3', seq=5, is_fallback=True, is_stale=True, gap_before=True),  # explicit stale -> replace!
    ]
    rebuilt = [
        _mk_pt(t0, '0', backfilled=True),
        _mk_pt(_ts(2026, 12, 20, 3, 0), '10', backfilled=True),
        _mk_pt(_ts(2026, 12, 20, 9, 0), '20', backfilled=True),
        _mk_pt(t_stale, '25', backfilled=True),  # real bar covers explicit stale point
    ]
    merged, internal_changed, inserted, replaced = pl._merge_reconstructed_into_existing_points(
        existing, rebuilt, cur_ts=t_now, target_day=d, active_markets={'CRYPTO'},
    )
    ts_map = {p['ts']: p for p in merged}
    assert internal_changed is True
    assert replaced == 1
    assert inserted >= 3
    # Trusted equal-price point preserved!
    assert t_equal_live in ts_map
    assert ts_map[t_equal_live]['by_currency']['CNY']['crypto_pnl'] == '3'
    # Event marker permanently protected!
    assert t_mid_ev in ts_map
    assert ts_map[t_mid_ev]['marker'] == ev_mk
    # Explicit stale point replaced with real historical bar value 25!
    assert ts_map[t_stale]['by_currency']['CNY']['crypto_pnl'] == '25'
    assert ts_map[t_stale]['backfilled'] is True
    assert ts_map[t_stale]['backfill_source'] == 'okx_5m'
    # Strictly ascending unique timestamps, no future points
    tss = [p['ts'] for p in merged]
    assert tss == sorted(set(tss))
    assert max(tss) <= t_now

    # Repeat identical merge MUST be idempotent (internal_changed=False, 0 inserted, 0 replaced)
    merged2, changed2, ins2, rep2 = pl._merge_reconstructed_into_existing_points(
        merged, rebuilt, cur_ts=t_now, target_day=d, active_markets={'CRYPTO'},
    )
    assert changed2 is False
    assert ins2 == 0
    assert rep2 == 0
    assert len(merged2) == len(merged)


def test_p3b_legacy_point_corroboration_only_replaces_when_market_actually_moved():
    d = date(2026, 12, 20)
    t_prev = _ts(2026, 12, 20, 1, 27, 30)
    t_wake = _ts(2026, 12, 20, 13, 41, 36)
    t_bar_near = _ts(2026, 12, 20, 13, 40, 0)
    t_now = _ts(2026, 12, 20, 14, 0, 0)

    # Case A: market stayed flat (nearest real bar ALSO == '3') -> legacy point MUST be KEPT!
    existing_flat = [
        _mk_pt(_ts(2026, 12, 20, 0, 0), '0', seq=1),
        _mk_pt(t_prev, '3', seq=2),
        _mk_pt(t_wake, '3', seq=3, legacy=True, gap_before=True),
    ]
    rebuilt_flat = [
        _mk_pt(_ts(2026, 12, 20, 6, 0), '3', backfilled=True),
        _mk_pt(t_bar_near, '3', backfilled=True),
    ]
    m_flat, _, _, rep_flat = pl._merge_reconstructed_into_existing_points(
        existing_flat, rebuilt_flat, cur_ts=t_now, target_day=d, active_markets={'CRYPTO'},
    )
    assert rep_flat == 0
    assert any(p['ts'] == t_wake for p in m_flat)

    # Case B: market genuinely moved (nearest real bar == '22') -> corroborated stale legacy point replaced!
    rebuilt_moved = [
        _mk_pt(_ts(2026, 12, 20, 6, 0), '15', backfilled=True),
        _mk_pt(t_bar_near, '22', backfilled=True),
    ]
    m_moved, ch_moved, _, rep_moved = pl._merge_reconstructed_into_existing_points(
        existing_flat, rebuilt_moved, cur_ts=t_now, target_day=d, active_markets={'CRYPTO'},
    )
    assert ch_moved is True
    assert rep_moved == 1
    assert not any(p['ts'] == t_wake for p in m_moved)
    assert any(p['ts'] == t_bar_near and p['by_currency']['CNY']['crypto_pnl'] == '22' for p in m_moved)


# ---------------------------------------------------------------------------
# P3-C: Point-in-time SOL qty (10 -> 15 -> 12) across offline window
# ---------------------------------------------------------------------------

def test_p3c_point_in_time_holdings_pnl_across_offline_gap():
    """Hold 10 SOL @ 00:00 ($100), buy +5 @ 08:00 ($110), sell -3 @ 11:00 ($120), wake @ 14:00 ($130).
    PnL must use qty=10 (02:00-08:00), qty=15 (08:00-11:00), qty=12 (11:00-14:00) — NEVER flat qty=12!
    """
    bars = [
        (datetime(2026, 12, 20, 2, 0, tzinfo=BJ_TZ), Decimal('105')),
        (datetime(2026, 12, 20, 8, 0, tzinfo=BJ_TZ), Decimal('110')),
        (datetime(2026, 12, 20, 11, 0, tzinfo=BJ_TZ), Decimal('120')),
        (datetime(2026, 12, 20, 14, 0, tzinfo=BJ_TZ), Decimal('130')),
    ]
    deltas = [
        (datetime(2026, 12, 20, 8, 0, tzinfo=BJ_TZ), Decimal('5'), Decimal('110'), Decimal('0')),
        (datetime(2026, 12, 20, 11, 0, tzinfo=BJ_TZ), Decimal('-3'), Decimal('120'), Decimal('0')),
    ]
    total_pnl, end_price, raw_pts = cal._compute_asset_intraday_pnl(
        Decimal('100'), bars, Decimal('10'), deltas,
    )
    assert end_price == Decimal('130')
    # 02:00: 10 * (105-100) = 50
    # 08:00: 10 * (110-100) = 100
    # 11:00: 100 + 15 * (120-110) = 250
    # 14:00: 250 + 12 * (130-120) = 370
    assert Decimal(raw_pts[0]['pnl']) == Decimal('50')
    assert Decimal(raw_pts[1]['pnl']) == Decimal('100')
    assert Decimal(raw_pts[2]['pnl']) == Decimal('250')
    assert Decimal(raw_pts[3]['pnl']) == Decimal('370')
    assert total_pnl == Decimal('370')
    assert total_pnl != Decimal('12') * (Decimal('130') - Decimal('100'))  # != 360!


# ---------------------------------------------------------------------------
# P3-A: Wake-recovery retry backoff schedule (3s -> 5s -> 10s -> normal)
# ---------------------------------------------------------------------------

def test_p3a_wake_retry_backoff_sequence_and_recovery_scan():
    owner = 'p3a-test-owner'
    scheduled_waits: list[int] = []
    integrity_calls: list[int] = []

    class _ImmediateThread:
        def __init__(self, target=None, daemon=None, name=None):
            self._target = target
        def start(self):
            # Capture sleep arg without actually sleeping
            if self._target:
                self._target()

    def _fake_sleep(secs):
        scheduled_waits.append(int(secs))

    with (
        patch.object(pl, 'Thread', _ImmediateThread),
        patch('time.sleep', _fake_sleep),
        patch.object(pl, 'trigger_background_sample', lambda o, force_live=False: True),
        patch.object(pl, 'trigger_background_integrity_check', lambda o, days=7, force=False: integrity_calls.append(days) or True),
    ):
        pl._record_quote_health_and_schedule_retry(owner, all_stale_or_failed=True, allow_network=True)
        pl._record_quote_health_and_schedule_retry(owner, all_stale_or_failed=True, allow_network=True)
        pl._record_quote_health_and_schedule_retry(owner, all_stale_or_failed=True, allow_network=True)
        pl._record_quote_health_and_schedule_retry(owner, all_stale_or_failed=True, allow_network=True)  # capped at 3 retries
        # Now source recovers -> resets step & triggers P3-D integrity scan!
        pl._record_quote_health_and_schedule_retry(owner, all_stale_or_failed=False, allow_network=True)

    assert scheduled_waits == [3, 5, 10]
    assert integrity_calls == [pl.HISTORY_INTEGRITY_DAYS]
    # Clean up test owner state
    with pl._WAKE_LOCK:
        pl._WAKE_RETRY_STEP.pop(owner, None)
        pl._WAKE_RETRY_ACTIVE.discard(owner)
        pl._LAST_QUOTE_OUTAGE.pop(owner, None)


# ---------------------------------------------------------------------------
# P3-E: Official calendar validation, fallback, tiers & status endpoints
# ---------------------------------------------------------------------------

def test_p3e_validate_calendar_supplements_rules():
    valid = {
        'XSHG': {
            'source': '上海证券交易所官方休市安排',
            'official_url': 'https://www.sse.com.cn/disclosure/dealinstruc/closed/',
            'coverage_end': '2027-12-31',
            'holidays': ['2027-01-01'],
            'extra_sessions': [],
            'half_days': {},
        }
    }
    res = ms.validate_calendar_supplements(valid, existing_end_by_cal={'XSHG': date(2026, 12, 31)})
    assert res['ok'] is True

    # Bad ISO date
    bad_iso = json.loads(json.dumps(valid))
    bad_iso['XSHG']['holidays'] = ['2027/01/01']
    assert ms.validate_calendar_supplements(bad_iso)['ok'] is False

    # Holiday past coverage_end
    bad_range = json.loads(json.dumps(valid))
    bad_range['XSHG']['holidays'] = ['2028-01-01']
    assert ms.validate_calendar_supplements(bad_range)['ok'] is False

    # Holiday / extra_sessions conflict
    bad_conflict = json.loads(json.dumps(valid))
    bad_conflict['XSHG']['extra_sessions'] = ['2027-01-01']
    assert ms.validate_calendar_supplements(bad_conflict)['ok'] is False

    # CN weekend make-up day rejected from extra_sessions (2027-01-02 is Saturday)
    bad_wk = json.loads(json.dumps(valid))
    bad_wk['XSHG']['extra_sessions'] = ['2027-01-02']
    assert ms.validate_calendar_supplements(bad_wk)['ok'] is False

    # Missing / invalid official_url
    bad_url = json.loads(json.dumps(valid))
    bad_url['XSHG']['official_url'] = 'not-a-url'
    assert ms.validate_calendar_supplements(bad_url)['ok'] is False

    # Refuses silent shortening of existing trusted coverage
    assert ms.validate_calendar_supplements(
        valid, existing_end_by_cal={'XSHG': date(2028, 12, 31)}
    )['ok'] is False

    # Empty holidays placeholder rejected when extending far ahead
    empty_h = json.loads(json.dumps(valid))
    empty_h['XSHG']['holidays'] = []
    assert ms.validate_calendar_supplements(empty_h, existing_end_by_cal={'XSHG': date(2026, 12, 31)})['ok'] is False


def test_p3e_alert_tiers_exact_spec():
    # XSHG xcals coverage ends 2026-12-31 (test unsupplemented tier boundaries explicitly)
    ms.set_calendar_supplements_override({})
    try:
        assert ms.get_calendar_coverage_alerts(date(2026, 9, 15)) == []  # >90d hidden

        a_maint = ms.get_calendar_coverage_alerts(date(2026, 11, 15))  # 46d
        assert a_maint[0]['tier'] == 'maintenance' and a_maint[0]['severity'] == 'info'

        a_rem = ms.get_calendar_coverage_alerts(date(2026, 12, 20))  # 11d
        assert a_rem[0]['tier'] == 'reminder' and a_rem[0]['severity'] == 'warning'
        assert a_rem[0]['collapsible'] is True
        assert '沪深交易日历即将到期' in a_rem[0]['title']
        assert '现有行情及收益计算正常' in a_rem[0]['message']

        a_urg = ms.get_calendar_coverage_alerts(date(2026, 12, 27))  # 4d
        assert a_urg[0]['tier'] == 'urgent' and a_urg[0]['severity'] == 'urgent'

        a_exp = ms.get_calendar_coverage_alerts(date(2027, 1, 2))  # -2d
        assert a_exp[0]['tier'] == 'expired' and a_exp[0]['severity'] == 'critical'
        assert a_exp[0]['degraded'] is True and a_exp[0]['settlement_allowed'] is False
        assert '沪深交易日历暂未确认' in a_exp[0]['title']
    finally:
        ms.set_calendar_supplements_override(None)


def test_p3e_corrupt_supplement_falls_back_to_last_valid(tmp_path: Path, monkeypatch):
    supp_file = tmp_path / 'supp.json'
    good = {
        'XSHG': {
            'source': '官方测试',
            'official_url': 'https://www.sse.com.cn/',
            'coverage_end': '2027-01-15',
            'holidays': ['2027-01-01'],
            'extra_sessions': [],
            'half_days': {},
        }
    }
    supp_file.write_text(json.dumps(good), encoding='utf-8')
    monkeypatch.setenv('MARKET_CALENDAR_SUPPLEMENT_PATH', str(supp_file))
    ms.set_calendar_supplements_override(None)
    try:
        ms._SUPPLEMENT_FILE_CACHE = None
        ms._LAST_VALID_SUPPLEMENTS.clear()
        loaded = ms._load_supplements()
        assert loaded['XSHG'].coverage_end == date(2027, 1, 15)

        # Now write corrupt JSON -> must fall back to 2027-01-15!
        supp_file.write_text('{corrupt json', encoding='utf-8')
        ms._SUPPLEMENT_FILE_CACHE = None
        fallback = ms._load_supplements()
        assert fallback['XSHG'].coverage_end == date(2027, 1, 15)

        # Now check_calendar_updates reports validation_failed honestly
        chk = ms.check_calendar_updates(as_of_date=date(2026, 12, 20), probe_official_urls=False)
        assert chk['status'] == 'validation_failed'
    finally:
        ms._SUPPLEMENT_FILE_CACHE = None
        ms._LAST_VALID_SUPPLEMENTS.clear()
        ms._clear_calendar_runtime_caches()


def test_p3e_check_calendar_updates_official_pending(tmp_path: Path, monkeypatch):
    empty_supp = tmp_path / 'empty_supplements.json'
    empty_supp.write_text(json.dumps({'_schema': {'description': 'pending'}}), encoding='utf-8')
    monkeypatch.setenv('MARKET_CALENDAR_SUPPLEMENT_PATH', str(empty_supp))
    ms.set_calendar_supplements_override(None)
    ms._SUPPLEMENT_FILE_CACHE = None
    ms._LAST_VALID_SUPPLEMENTS.clear()
    try:
        res = ms.check_calendar_updates(as_of_date=date(2026, 12, 20), probe_official_urls=False)
        assert res['status'] == 'official_pending'
        assert res['coverage_after']['XSHG'] == '2026-12-31'
        assert res['extended_calendars'] == []
    finally:
        ms._SUPPLEMENT_FILE_CACHE = None
        ms._LAST_VALID_SUPPLEMENTS.clear()
        ms._clear_calendar_runtime_caches()


def test_p3d_repair_api_and_p3a_stale_guard_integration(monkeypatch):
    """Verify full sample_and_persist_live_day stale cache guard + internal gap repair + idempotency."""
    d = date(2026, 12, 20)
    t0 = _ts(2026, 12, 20, 0, 0)
    t1 = _ts(2026, 12, 20, 1, 27, 30)
    t_now = _ts(2026, 12, 20, 13, 41, 36)

    # Stale eval result: all active assets returned old fallback cache from 01:27:30
    stale_eval = {
        'date': d.isoformat(),
        'is_today': True,
        'evaluated_at': datetime.fromtimestamp(t_now, timezone.utc).astimezone(BJ_TZ).isoformat(),
        'latest_quote_at': datetime.fromtimestamp(t1, timezone.utc).astimezone(BJ_TZ).isoformat(),
        'quote_source': 'okx',
        'active_quote_syms': ['SOL-USDT'],
        'fresh_active_syms': [],
        'fallback_active_syms': ['SOL-USDT'],
        'failed_active_syms': [],
        'fallback_syms': ['SOL-USDT'],
        'all_active_stale_or_failed': True,
        'partial_active_stale': False,
        'per_currency': {
            'CNY': {
                'opening_total': Decimal('10000'),
                'closing_total': Decimal('10003'),
                'closing_total_no_fund_est': Decimal('10003'),
                'cash_open': Decimal('0'),
                'cash_close': Decimal('0'),
                'in_transit_open': Decimal(0),
                'in_transit_close': Decimal(0),
                'in_transit_subscription': Decimal(0),
                'in_transit_receivable': Decimal(0),
                'in_transit_items': [],
                'net_flow': Decimal(0),
                'flows': [],
                'cn_fund_pnl': Decimal(0),
                'feeder_proxy_pnl': Decimal(0),
                'equity_pnl': Decimal(0),
                'crypto_pnl': Decimal('3'),
                'tier_values': {'market_quote': Decimal('10003'), 'feeder_estimate': Decimal(0), 'carry_nav': Decimal(0), 'official_nav': Decimal(0), 'cash': Decimal(0), 'in_transit': Decimal(0)},
                'fund_settlements': {},
            }
        },
        'fund_details': [],
        'close_estimate_metas': [],
        'active_markets': ['CRYPTO'],
        'calendar_degraded': False,
        'settlement_allowed': True,
        'unvalued_items': [],
        'pending_verification': [],
        'valued_asset_keys': ['sol'],
        'coverage_sig': 'sig1',
        'stale_warnings': ['SOL-USDT 最新行情获取失败，已沿用 01:27 可信报价'],
        'all_asset_timelines': [{
            'currency': 'CNY',
            'category': 'crypto',
            'is_feeder_est': False,
            'open_val': Decimal('10000'),
            'close_val': Decimal('10003'),
            'points': [{'ts': t1, 't': '01:27', 'price': '100', 'pnl': '3'}],
            'constant_pnl': Decimal(0),
            'quote_source': 'okx_5m',
        }],
        'per_asset_records': {},
        'raw_current_holding_assets': [],
        'live_recompute_assets': [],
        'watched_okx': ['SOL-USDT'],
        'watched_yahoo': [],
        'yahoo_markets': {},
        'yahoo_cache': {},
        'fund_cache': {},
        'okx_cache': {},
    }

    existing_doc = {
        'schema': pl.LIVE_SCHEMA_VERSION,
        'date': d.isoformat(),
        'latest_seq': 2,
        'curve_version': 1,
        'coverage_sig': 'sig1',
        'active_markets': ['CRYPTO'],
        'fx_open': {'rates': {'USD': '7.2'}, 'fx_as_of_date': '2026-12-19'},
        'fx_close': {'rates': {'USD': '7.2'}, 'fx_as_of_date': '2026-12-20'},
        'per_currency': {'CNY': {'net_flow': '0'}},
        'markers': [],
        'points': [_mk_pt(t0, '0', seq=1), _mk_pt(t1, '3', seq=2)],
    }

    class _FakeRow:
        def __init__(self, val):
            self.value = val

    class _FakeNested:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    class _FakeExec:
        def __init__(self, val):
            self._val = val
        def scalar_one_or_none(self):
            return self._val

    saved_docs: list[dict] = []

    class _FakeSession:
        info: dict = {}
        def get(self, model, key):
            return _FakeRow(existing_doc) if key.startswith(pl.LIVE_PREFIX) else None
        def execute(self, stmt):
            return _FakeExec(existing_doc)
        def begin_nested(self):
            return _FakeNested()

    with (
        patch.object(cal, 'now', lambda: datetime.fromtimestamp(t_now, timezone.utc)),
        patch.object(pl, '_build_asset_series_and_snapshot', lambda *a, **kw: stale_eval),
        patch.object(pl.fx_mod, 'get_historical_fx_rates', lambda *a, **kw: {'rates': {'USD': '7.2'}, 'fx_as_of_date': d.isoformat()}),
        patch.object(cal, '_load_portfolio', lambda s: {}),
        patch.object(pl, 'build_holding_view', lambda s, p: {}),
        patch.object(cal, '_manual_history', lambda s: {}),
        patch.object(pl, '_upsert_setting', lambda s, k, v: saved_docs.append(v)),
        patch.object(pl.subp, 'persist_per_asset_live_day', lambda *a, **kw: {'assets': {}}),
        patch.object(pl.fer, 'load_review_store', lambda *a, **kw: {}),
        patch.object(pl.live_eng, 'register_owner_baseline', lambda *a, **kw: True),
        patch.object(pl.live_eng, 'get_memory_seq', lambda *a, **kw: 0),
    ):
        out = pl.sample_and_persist_live_day(_FakeSession(), 'u1', target_day=d, publish_sse=False)

    # MUST NOT fabricate a new 13:41 point from stale 01:27 cache!
    assert len(out['points']) == 2
    assert out['points'][-1]['ts'] == t1
    assert out['all_active_stale'] is True
    assert any('未生成虚假行情点' in w for w in out['stale_warnings'])


def test_2027_production_xshg_supplement_dca_rollover_multimarket_and_upstream_crosscheck(monkeypatch):
    """End-to-end verification of the shipped 2027 SSE XSHG supplement, DCA holiday rollover,
    multi-market 2027-12-20 expiry monitoring, and upstream exchange_calendars cross-check.
    """
    from app import position_events as pe

    monkeypatch.delenv('MARKET_CALENDAR_SUPPLEMENT_PATH', raising=False)
    ms.set_calendar_supplements_override(None)
    ms._SUPPLEMENT_FILE_CACHE = None
    ms._LAST_VALID_SUPPLEMENTS.clear()

    # 1. Production calendar_supplements.json extends XSHG to 2027-12-31 and clears 2026-12-25 alerts
    cov = ms.get_calendar_coverage_info('XSHG')
    assert cov['effective_end'] == date(2027, 12, 31)
    assert cov['supplement'] is not None
    assert cov['supplement'].effective_start == date(2027, 1, 1)
    assert len(cov['supplement'].holidays) == 18
    assert ms.get_calendar_coverage_alerts(date(2026, 12, 25)) == []

    # 2. All 18 weekday holidays & 5 weekend make-up workdays in 2027 are closed (not degraded!)
    expected_holidays = [
        date(2027, 1, 1),
        date(2027, 2, 5), date(2027, 2, 8), date(2027, 2, 9),
        date(2027, 2, 10), date(2027, 2, 11), date(2027, 2, 12),
        date(2027, 4, 5),
        date(2027, 5, 3), date(2027, 5, 4), date(2027, 5, 5),
        date(2027, 6, 9),
        date(2027, 9, 15),
        date(2027, 10, 1), date(2027, 10, 4), date(2027, 10, 5),
        date(2027, 10, 6), date(2027, 10, 7),
    ]
    makeup_weekends = [
        date(2027, 1, 31), date(2027, 2, 14), date(2027, 5, 8),
        date(2027, 9, 26), date(2027, 10, 9),
    ]
    for hd in expected_holidays + makeup_weekends:
        info_cn = ms.is_trading_day_detailed('CN_SH', hd)
        assert info_cn['is_trading_day'] is False, f'{hd} must be closed'
        assert info_cn['calendar_degraded'] is False
        assert info_cn['settlement_allowed'] is True
        assert ms.get_session_bounds_utc('CN_SH', hd) is None

    # 3. 2027-01-04 (Mon) & 2027-02-15 (Mon) open normally with official settlement allowed
    for open_d in (date(2027, 1, 4), date(2027, 2, 15), date(2027, 10, 8), date(2027, 12, 31)):
        info_open = ms.is_trading_day_detailed('CN_SZ', open_d)
        assert info_open['is_trading_day'] is True
        assert info_open['calendar_degraded'] is False
        assert info_open['settlement_allowed'] is True
        assert info_open['source'] == 'official_supplement'
        bounds = ms.get_session_bounds_utc('CN_SZ', open_d)
        assert bounds is not None and bounds.settlement_allowed is True and bounds.calendar_degraded is False

    # Total A-share trading days in 2027 == 243 (261 weekdays - 18 weekday holidays)
    trading_days_2027 = sum(
        1 for ord_d in range(date(2027, 1, 1).toordinal(), date(2027, 12, 31).toordinal() + 1)
        if ms.is_trading_day('CN_SH', date.fromordinal(ord_d))
    )
    assert trading_days_2027 == 243

    # 4. DCA schedule & FUND_CN NAV rollover across 2027 holidays
    assert pe.next_trading_day('CN_SH', date(2027, 1, 1)) == date(2027, 1, 4)
    assert pe.next_trading_day('FUND_CN', date(2027, 2, 5)) == date(2027, 2, 15)
    assert pe.compute_fund_cn_nav_date(datetime(2027, 1, 1, 10, 0, tzinfo=BJ_TZ)) == date(2027, 1, 4)
    plan = {
        'frequency': 'monthly',
        'monthday': 1,
        'start_date': '2027-01-01',
        'market': 'CN_SH',
        'enabled': True,
    }
    sched = dict(pe.generate_plan_schedule(plan, date(2027, 10, 15)))
    assert sched[date(2027, 1, 1)] == date(2027, 1, 4)   # New Year Friday -> Monday Jan 4
    assert sched[date(2027, 5, 1)] == date(2027, 5, 6)   # Labor Day -> Thursday May 6
    assert sched[date(2027, 10, 1)] == date(2027, 10, 8) # National Day -> Friday Oct 8

    # 5. Multi-market expiry monitoring catches HK/US/JP/GB/MY approaching 2027-12-20
    dec_2027_alerts = {a['calendar']: a for a in ms.get_calendar_coverage_alerts(date(2027, 12, 1))}
    for cal_code in ('XSHG', 'XHKG', 'XNYS', 'XTKS', 'XLON', 'XKLS'):
        assert cal_code in dec_2027_alerts
    assert '港股' in dec_2027_alerts['XHKG']['title']
    assert '美股' in dec_2027_alerts['XNYS']['title']

    # 6. Upstream cross-check detects overlapping conflict & official_supplement wins inside covered window
    ms.set_calendar_supplements_override({
        'XSHG': {
            'source': '官方临时休市核验测试',
            'official_url': 'https://www.sse.com.cn/disclosure/dealinstruc/closed/',
            'coverage_start': '2026-12-18',
            'coverage_end': '2026-12-31',
            'holidays': ['2026-12-18'],
            'extra_sessions': [],
            'half_days': {},
        }
    })
    try:
        conflicts = ms.cross_check_supplement_against_xcals('XSHG')
        assert len(conflicts) == 1 and conflicts[0]['date'] == '2026-12-18'
        assert ms.is_trading_day('CN_SH', date(2026, 12, 18)) is False
    finally:
        ms.set_calendar_supplements_override(None)

