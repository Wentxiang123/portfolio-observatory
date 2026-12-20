"""Synthetic unit tests for evidence-based statement metadata & timezone detection."""
from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
API_DIR = ROOT / 'services' / 'api'
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from app.statement_detector import detect_statement_metadata, detect_timezone_evidence  # noqa: E402


def test_explicit_timezone_label_is_high_confidence():
    res = detect_timezone_evidence(['Date/Time (All times are in EDT)'])
    assert res['confidence'] == 'high'
    assert res['source'] == 'explicit'
    assert res['offset'] == '-04:00'
    assert res['auto_confirm'] is True


def test_malaysia_entity_plus_us_dst_hours_auto_confirms_utc8():
    pages = [
        'Monthly Statement of Universal Account\nOct 2026\nBase Currency: MYR\n',
        'Moomoo Securities Malaysia Sdn. Bhd.',
    ]
    trades = [
        {'market': 'US', 'raw_local_dt': '2026/10/06 21:35:00'},
        {'market': 'US', 'raw_local_dt': '2026/10/07 23:10:00'},
    ]
    meta = detect_statement_metadata(pages, trades, trades_reconciled=True, cash_reconciled=True, cash_has_fx_exchange=True)
    assert meta['detected_platform'] == 'moomoo'
    assert meta['statement_period'] == '2026-10'
    assert meta['recommended_mode'] == 'record_only'
    tz = meta['timezone_detection']
    assert tz['confidence'] == 'high'
    assert tz['source'] == 'entity_and_market_hours'
    assert tz['offset'] == '+08:00'
    assert tz['auto_confirm'] is True


def test_us_entity_plus_ny_winter_hours_resolves_est_minus5():
    pages = ['Moomoo Financial Inc.\nNov 2026']
    trades = [
        {'market': 'US', 'raw_local_dt': '2026/11/10 10:15:00'},
        {'market': 'US', 'raw_local_dt': '2026/11/11 15:45:00'},
    ]
    res = detect_timezone_evidence(pages, trades)
    assert res['confidence'] == 'high'
    assert res['offset'] == '-05:00'
    assert res['auto_confirm'] is True


def test_conflict_between_entity_and_trade_hours_blocks_auto_confirm():
    pages = ['Moomoo Securities Malaysia\nBase Currency: MYR']
    # 10:15 cannot be US regular hours in UTC+8 (that's 22:15 ET prev day)!
    trades = [
        {'market': 'US', 'raw_local_dt': '2026/10/06 10:15:00'},
        {'market': 'US', 'raw_local_dt': '2026/10/07 14:30:00'},
    ]
    res = detect_timezone_evidence(pages, trades)
    assert res['confidence'] == 'conflict'
    assert res['auto_confirm'] is False


def test_single_trade_without_entity_clue_stays_medium_and_manual():
    res = detect_timezone_evidence(['Plain statement'], [{'market': 'US', 'raw_local_dt': '2026/10/06 22:00:00'}])
    assert res['confidence'] == 'medium'
    assert res['offset'] == '+08:00'
    assert res['auto_confirm'] is False


def test_unknown_statement_without_clues_blocks_auto_confirm():
    res = detect_timezone_evidence(['Unknown generic PDF'])
    assert res['confidence'] == 'unknown'
    assert res['auto_confirm'] is False


def test_ledger_mode_recommended_only_when_cash_reconciled_and_no_fx():
    meta = detect_statement_metadata(
        ['Moomoo Securities Malaysia\nOct 2026'],
        [{'market': 'US', 'raw_local_dt': '2026/10/06 22:00:00'}],
        trades_reconciled=True,
        cash_reconciled=True,
        cash_has_fx_exchange=False,
    )
    assert meta['recommended_mode'] == 'ledger'
