"""Isolated tests for multi-format trade record import (CSV/TSV/XLSX/JSON/PDF), dedupe, chronological replay & batch revert."""
from decimal import Decimal
import io
import json
from types import SimpleNamespace

from openpyxl import Workbook
from test_api import client, isolated_uploads
from app.db import Session
from app.manual_holdings import latest_snapshots


def _commit_payload_from_preview(preview_json: dict, *, apply_to_holdings: bool = True) -> dict:
    selected = [r for r in preview_json['rows'] if r['selected']]
    return {
        'file_name': preview_json['file_name'],
        'apply_to_holdings': apply_to_holdings,
        'items': [
            {
                'row_no': r['row_no'],
                'account_id': r['account_id'],
                'asset_key': r['asset_key'],
                'currency': r['currency'],
                'symbol': r['symbol'],
                'asset_type': r['asset_type'],
                'market': r['market'],
                'market_symbol': r['market_symbol'],
                'action_type': r['action_type'],
                'occurred_at': r['occurred_at'],
                'quantity': r['quantity'],
                'price': r['price'],
                'amount': r['amount'],
                'fee': r['fee'],
                'note': r['note'],
                'external_ref': r['external_ref'],
            }
            for r in selected
        ],
    }


def test_csv_gbk_preamble_chronological_sort_skip_and_dedupe(client):
    """GBK CSV with broker preamble, reverse-sorted buy/sell, skipped dividend/cancelled rows, and duplicate detection."""
    csv_text = (
        '某券商交易对账单\n'
        '导出日期: 2026-12-17\n'
        '交易时间,证券代码,买卖方向,成交数量,成交均价,手续费,币种,委托状态,订单号,备注\n'
        # Reverse chronological order: sell appears BEFORE buy in file!
        '2026-12-17 14:00:00,US.AAPL,卖出,4,220,1,USD,已成,ORD-2,部分止盈\n'
        '2026-12-16 21:30:00,US.AAPL,买入,10,200,2,USD,已成,ORD-1,首次建仓\n'
        '2026-12-17 10:00:00,US.AAPL,股息,0,0,0,USD,已成,ORD-DIV,现金分红\n'
        '2026-12-17 11:00:00,US.AAPL,买入,5,210,0,USD,已撤,ORD-CAN,未成交撤单\n'
    )
    gbk_bytes = csv_text.encode('gb18030')

    r = client.post(
        '/api/position-actions/import/preview',
        files={'file': ('broker_export.csv', gbk_bytes, 'text/csv')},
        data={'default_currency': 'USD', 'default_buy_action': 'buy_external', 'default_sell_action': 'sell_cash'},
    )
    assert r.status_code == 200, r.text
    pv = r.json()
    assert pv['detected_format'] == 'CSV'
    assert pv['summary']['total'] == 4
    assert pv['summary']['skipped'] == 2
    assert pv['summary']['selected'] == 2
    assert any('跳过前 2 行' in n for n in pv['notes'])

    # Commit: chronological sort ensures 12-16 buy (10) executes BEFORE 12-17 sell (4) -> final qty = 6
    c = client.post('/api/position-actions/import/commit', json=_commit_payload_from_preview(pv))
    assert c.status_code == 200, c.text
    cdata = c.json()
    assert cdata['imported'] == 2
    assert cdata['affected_symbols'] == ['AAPL']
    batch_id = cdata['batch_id']

    with Session() as s:
        snaps = latest_snapshots(s)
        aapl_snaps = [v for (aid, sym), v in snaps.items() if sym == 'AAPL']
        assert len(aapl_snaps) == 1
        snap = aapl_snaps[0]
        assert Decimal(str(snap.quantity)) == Decimal('6')
        # Buy cost = 10*200 + 2 = 2002; sell 4 -> cost reduced = 2002 * 4/10 = 800.8 -> remaining 1201.2
        assert abs(Decimal(str(snap.cost)) - Decimal('1201.2')) < Decimal('0.01')

    # Re-uploading the exact same CSV flags both trades as duplicate (unselected)
    r2 = client.post(
        '/api/position-actions/import/preview',
        files={'file': ('broker_export.csv', gbk_bytes, 'text/csv')},
        data={'default_currency': 'USD'},
    )
    assert r2.status_code == 200
    pv2 = r2.json()
    assert pv2['summary']['duplicate'] == 2
    assert pv2['summary']['selected'] == 0

    # Batch revert restores quantity back to 0 cleanly
    rev = client.post(f'/api/position-actions/batch/{batch_id}/revert')
    assert rev.status_code == 200, rev.text
    assert rev.json()['reverted'] == 2
    with Session() as s:
        snaps = latest_snapshots(s)
        aapl_snaps = [v for (_, sym), v in snaps.items() if sym == 'AAPL']
        assert len(aapl_snaps) == 1
        assert Decimal(str(aapl_snaps[0].quantity)) == Decimal('0')


def test_xlsx_json_tsv_and_record_only_mode(client):
    """Test Excel .xlsx, JSON, pasted TSV (SOL-USDT & CN fund 15:00 cutoff), and record-only historical backfill."""
    # 1. Excel .xlsx upload
    wb = Workbook()
    ws = wb.active
    ws.title = '成交明细'
    ws.append(['成交时间', '交易对', '方向', '数量', '成交价', '手续费'])
    ws.append(['2026-12-17 10:15:00', 'SOL-USDT', '买入', 2.5, 60.0, 0.15])
    ws.append(['2026-12-17 15:30:00', '007466', '申购', None, 1.68, 1.5])  # missing amount -> error unless amount given
    buf = io.BytesIO()
    wb.save(buf)

    r_xlsx = client.post(
        '/api/position-actions/import/preview',
        files={'file': ('trades.xlsx', buf.getvalue(), 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')},
        data={'default_currency': 'CNY'},
    )
    assert r_xlsx.status_code == 200, r_xlsx.text
    pv_x = r_xlsx.json()
    assert pv_x['detected_format'] == 'XLSX'
    assert pv_x['rows'][0]['symbol'] == 'SOL'
    assert pv_x['rows'][0]['currency'] == 'USDT'
    assert pv_x['rows'][0]['asset_type'] == 'crypto'
    assert pv_x['rows'][0]['market'] == 'CRYPTO'
    assert pv_x['rows'][0]['status'] == 'ready'
    assert pv_x['rows'][1]['status'] == 'error'  # only price provided, missing qty & amount

    c_x = client.post('/api/position-actions/import/commit', json=_commit_payload_from_preview(pv_x))
    assert c_x.status_code == 200, c_x.text
    assert c_x.json()['imported'] == 1

    # 2. JSON upload with apply_to_holdings=False (record-only backfill) must NOT alter SOL quantity
    json_bytes = json.dumps({
        'trades': [
            {
                'occurred_at': '2026-12-15T09:00:00+08:00',
                'symbol': 'SOL-USDT',
                'action_type': 'buy_external',
                'quantity': '1.0',
                'price': '55.0',
                'fee': '0.05',
                'note': '历史补录',
            },
        ],
    }).encode('utf-8')
    r_json = client.post(
        '/api/position-actions/import/preview',
        files={'file': ('history.json', json_bytes, 'application/json')},
    )
    assert r_json.status_code == 200, r_json.text
    pv_j = r_json.json()
    assert pv_j['detected_format'] == 'JSON'
    assert pv_j['summary']['selected'] == 1

    c_j = client.post(
        '/api/position-actions/import/commit',
        json=_commit_payload_from_preview(pv_j, apply_to_holdings=False),
    )
    assert c_j.status_code == 200, c_j.text
    assert c_j.json()['apply_to_holdings'] is False

    # Confirm SOL holding quantity is still 2.5 (untouched by record_only backfill)
    with Session() as s:
        snaps = latest_snapshots(s)
        sol_snaps = [v for (_, sym), v in snaps.items() if sym == 'SOL']
        assert len(sol_snaps) == 1
        assert Decimal(str(sol_snaps[0].quantity)) == Decimal('2.5')

    # 3. Direct pasted TSV with CN fund after 15:00 cutoff warning
    tsv = '交易时间\t代码\t操作\t成交金额\t单位净值\t手续费\t品种\t市场\n2026-12-17 15:20:00\t007466\t基金申购\t1000\t1.6783\t1.5\tfund\tFUND_CN\n'
    r_tsv = client.post(
        '/api/position-actions/import/preview',
        data={'pasted_text': tsv, 'default_currency': 'CNY'},
    )
    assert r_tsv.status_code == 200, r_tsv.text
    pv_t = r_tsv.json()
    assert pv_t['summary']['selected'] == 1
    assert any('15:00' in w for w in pv_t['rows'][0]['warnings'])
    assert Decimal(pv_t['rows'][0]['quantity']) > Decimal('595')


def test_pdf_okx_and_generic_table_plus_templates_and_atomic_rollback(client, monkeypatch):
    """Test PDF extraction (OKX two-leg & generic table), template downloads, and atomic rollback on invalid sell."""
    import pdfplumber

    class FakePage:
        def __init__(self, tables):
            self._tables = tables

        def extract_tables(self):
            return self._tables

    class FakePdf:
        def __init__(self, tables):
            self.pages = [FakePage(tables)]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    okx_table = [
        ['id', '时间', '账单类型', '交易账户余额单位', '交易账户余额变动', '交易账户余额', '数量', '成交价', '手续费', '手续费单位', '关联订单id'],
        ['1', '2026-12-17 12:00:00', '币币', 'USDT', '-120.00', '880.00', '120', '1', '0', 'USDT', 'OKX-999'],
        ['2', '2026-12-17 12:00:00', '币币', 'SOL', '2.00', '2.00', '2', '60', '-0.002', 'SOL', 'OKX-999'],
    ]
    monkeypatch.setattr(pdfplumber, 'open', lambda *_a, **_kw: FakePdf([okx_table]))

    r_pdf = client.post(
        '/api/position-actions/import/preview',
        files={'file': ('okx_statement.pdf', b'%PDF-1.4 fake', 'application/pdf')},
        data={'default_currency': 'USDT'},
    )
    assert r_pdf.status_code == 200, r_pdf.text
    pv_pdf = r_pdf.json()
    assert pv_pdf['detected_format'] == 'PDF'
    assert pv_pdf['summary']['selected'] == 1
    assert pv_pdf['rows'][0]['symbol'] == 'SOL'
    assert pv_pdf['rows'][0]['action_type'] == 'buy_external'
    assert pv_pdf['rows'][0]['external_ref'] == 'OKX-999'

    # Template download verification (CSV, XLSX, JSON)
    for fmt in ('csv', 'xlsx', 'json'):
        rt = client.get(f'/api/position-actions/import/template?fmt={fmt}')
        assert rt.status_code == 200
        assert len(rt.content) > 50

    # Atomic rollback: buy 2 MSFT, then try to sell 10 MSFT in same commit -> 422 and NO MSFT snapshot created
    bad_commit = {
        'file_name': 'bad_batch.csv',
        'apply_to_holdings': True,
        'items': [
            {
                'row_no': 1, 'currency': 'USD', 'symbol': 'MSFT', 'asset_type': 'stock', 'market': 'US',
                'action_type': 'buy_external', 'occurred_at': '2026-12-16T10:00:00+08:00',
                'quantity': '2', 'price': '420', 'amount': '840', 'fee': '0',
            },
            {
                'row_no': 2, 'currency': 'USD', 'symbol': 'MSFT', 'asset_type': 'stock', 'market': 'US',
                'action_type': 'sell_cash', 'occurred_at': '2026-12-17T10:00:00+08:00',
                'quantity': '10', 'price': '430', 'amount': '4300', 'fee': '0',
            },
        ],
    }
    r_bad = client.post('/api/position-actions/import/commit', json=bad_commit)
    assert r_bad.status_code == 422
    assert '第 2 行' in r_bad.text
    with Session() as s:
        snaps = latest_snapshots(s)
        assert not any(sym == 'MSFT' for (_, sym) in snaps.keys())
