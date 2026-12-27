"""M1b formal tests: IBKR EN/ZH Activity CSV, multi-section CSV, multi-sheet XLSX & manual column mapping.

Strictly isolated ephemeral PostgreSQL schema + synthetic data only. Zero real private files touched.
"""
from __future__ import annotations

import io
import os
from pathlib import Path
from unittest.mock import patch
import uuid

from fastapi.testclient import TestClient
from openpyxl import Workbook
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from app import db as app_db
from app import main as app_main
from app.ingestion import models as ing_models
from app.ingestion import routes as ing_routes
from app.position_events import load_position_actions


@pytest.fixture
def m1b_env(tmp_path: Path):
    assert os.environ.get('TEST_DB_ISOLATED_RUNNER') == '1'
    admin_eng = create_engine(os.environ['TEST_DATABASE_URL'])
    schema = 'test_m1b_' + uuid.uuid4().hex[:10]
    with admin_eng.begin() as c:
        c.execute(text(f'CREATE SCHEMA {schema}'))
    eng = create_engine(os.environ['TEST_DATABASE_URL'] + f'?options=-csearch_path%3D{schema}')
    TestSession = sessionmaker(eng, expire_on_commit=False)
    app_db.Base.metadata.create_all(eng)
    priv = tmp_path / 'private'
    priv.mkdir(parents=True, exist_ok=True)
    owner = 'm1b_owner'
    tok = app_db.request_owner.set(owner)
    try:
        with TestSession.begin() as s:
            s.add(app_db.Account(id='ib_1', owner_id=owner, name='IBKR 主户', platform='IBKR', currency='USD'))
            s.add(app_db.Account(id='ib_2', owner_id=owner, name='IBKR 子户', platform='IBKR', currency='USD'))
        with (
            patch.object(app_main, 'Session', TestSession),
            patch.object(ing_routes, 'Session', TestSession),
            patch.object(app_main, 'PRIVATE', priv),
            patch.object(ing_routes, 'PRIVATE', priv),
            patch('app.local_mode.resolve_local_owner', return_value=owner),
            TestClient(app_main.app, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 50000)) as client,
        ):
            yield client, TestSession, owner
    finally:
        app_db.request_owner.reset(tok)
        eng.dispose()
        with admin_eng.begin() as c:
            c.execute(text(f'DROP SCHEMA IF EXISTS {schema} CASCADE'))
        admin_eng.dispose()


IBKR_EN_CSV = """Statement,Header,Field Name,Field Value
Statement,Data,BrokerName,Synthetic Interactive Brokers
Statement,Data,Period,"October 1, 2026 - October 31, 2026 EST"
Account Information,Header,Field Name,Field Value
Account Information,Data,Account,U0000001
Account Information,Data,Base Currency,USD
Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,Quantity,T. Price,Proceeds,Comm/Fee,Code,TradeID
Trades,Data,Order,Stocks,USD,AAPL,"2026-10-06, 09:35:12",10,200,-2000,-1.50,O,IB-T1
Trades,Data,Order,ETFs,USD,SPY,"2026-10-07, 10:15:00",-5,100,500,0,C,IB-T2
Trades,Data,Order,Stocks,USD,MSFT,"2026-10-08, 11:00:00",1,400,-400,,O,IB-T3
Trades,Data,Order,Stocks,USD,NVDA,"2026-10-09, 12:00:00",1,120,-120,0.25,O,IB-T4
Trades,Data,SubTotal,,Stocks,USD,AAPL,,10,,,-1.50,,
Trades,Data,Total,,Stocks,USD,,,,,,-1.50,,
Trades,Data,ClosedLot,Stocks,USD,SPY,"2026-10-07, 10:15:00",5,95,475,0,C,
Trades,Data,Order,Equity and Index Options,USD,AAPL 261016C200,"2026-10-10, 14:00:00",1,5,-500,-0.65,O,IB-OPT1
Trades,Data,Order,Forex,USD,EUR.USD,"2026-10-11, 15:00:00",1000,1.08,-1080,0,,IB-FX1
Trades,Data,Order,Stocks,USD,TSLA,"2026-10-12, 10:00:00",1,250,250,-1.00,O,IB-BADSIGN
Cash Report,Header,Currency Summary,Currency,Total
Cash Report,Data,Starting Cash,USD,5000
Cash Report,Data,Ending Cash,USD,3098.50
Cash Report,Data,Starting Cash,Base Currency Summary,5000
Mystery Section,Header,ColA,ColB
Mystery Section,Data,foo,bar
Deposits & Withdrawals,Header,Currency,Settle Date,Description,Amount
Deposits & Withdrawals,Data,USD,2026-10-05,Electronic Transfer,1000
"""

IBKR_ZH_CSV = """报表信息,Header,字段名称,字段值
报表信息,Data,经纪商,Synthetic IBKR ZH
账户信息,Header,字段名称,字段值
账户信息,Data,账户,U0000002
账户信息,Data,基础货币,USD
交易,Header,数据鉴别器,资产类别,币种,代码,日期/时间,数量,成交价,收益,佣金/费用,成交编号
交易,Data,订单,股票,USD,AAPL,"2026-10-06, 09:35:12",2,200,-400,-1.00,ZH-1
交易,Data,订单,股票,USD,MSFT,"2026-10-06, 10:00:00",-1,400,400,0,ZH-2
交易,Data,小计,,股票,USD,AAPL,,2,,,-1.00,
交易,Data,已平仓批次,股票,USD,MSFT,"2026-10-06, 10:00:00",1,380,380,0,
交易,Data,订单,期权,USD,AAPL C200,"2026-10-07, 10:00:00",1,3,-300,-0.50,ZH-OPT
现金报告,Header,货币摘要,币种,总计
现金报告,Data,期初现金,USD,1000
现金报告,Data,期末现金,USD,999
现金报告,Data,期初现金,本位币汇总,1000
"""


def test_m1b_ibkr_english_activity_csv_full_semantics(m1b_env):
    client, S, owner = m1b_env
    r = client.post(
        '/api/ingestion/sources',
        files={'file': ('ibkr_en_202610.csv', IBKR_EN_CSV.encode('utf-8-sig'), 'text/csv')},
        data={'platform_hint': 'IBKR', 'currency_hint': 'USD'},
    )
    assert r.status_code == 200, r.text
    d = r.json()

    # Experimental adapter: NEVER l1_certified, NEVER auto-commit, NEVER creates Account!
    assert d['extractor_name'] == 'ibkr_activity_csv_en'
    assert d['l1_certified'] is False
    assert d['auto_commit_eligible'] is False
    assert d['verdict'] != 'pass'
    with S() as s:
        assert len(list(s.scalars(select(app_db.Account).where(app_db.Account.owner_id == owner)))) == 2

    # Dual account ambiguity + Forex + Proceeds sign contradiction + date-only blocked!
    block_codes = {b['code'] for b in d['hard_blocks']}
    assert 'account_ambiguous' in block_codes
    assert 'date_only_time' in block_codes
    assert 'extractor_issue' in block_codes  # TSLA BUY with positive Proceeds!

    by_ref = {row['external_ref']: row for row in d['rows'] if row['external_ref']}
    # BUY with negative Comm/Fee -> positive fee 1.5
    assert by_ref['IB-T1']['kind'] == 'BUY' and by_ref['IB-T1']['quantity'] == '10'
    assert by_ref['IB-T1']['fee'] == '1.5' and by_ref['IB-T1']['fee_missing'] is False
    assert by_ref['IB-T1']['has_explicit_tz'] is False and by_ref['IB-T1']['time_precision'] == 'datetime'
    # ETF SELL with negative quantity -> SELL qty=5, explicit 0 fee
    assert by_ref['IB-T2']['kind'] == 'SELL' and by_ref['IB-T2']['quantity'] == '5'
    assert by_ref['IB-T2']['fee'] == '0' and by_ref['IB-T2']['fee_missing'] is False
    # Blank fee -> fee=None, fee_missing=True (NEVER 0!)
    assert by_ref['IB-T3']['fee'] is None and by_ref['IB-T3']['fee_missing'] is True
    # Positive Comm/Fee (rebate) -> NOT inverted into fee paid, flagged warning!
    assert by_ref['IB-T4']['fee'] is None and by_ref['IB-T4']['fee_missing'] is True
    assert any('返佣' in w for w in by_ref['IB-T4']['warnings'])
    # Forex -> FX_CONVERT (single leg flagged!)
    assert by_ref['IB-FX1']['kind'] == 'FX_CONVERT'
    assert any(b['code'] == 'fx_pair_incomplete' for b in d['hard_blocks'])
    # Options & Mystery section -> unresolved (NOT forced through spot formula & NOT silently dropped!)
    unresolved_rows = [row for row in d['rows'] if row['role'] == 'unresolved']
    assert any('Equity and Index Options' in row['raw_text'] for row in unresolved_rows)
    assert any(row['section_name'] == 'Mystery Section' for row in unresolved_rows)
    # SubTotal / Total / ClosedLot / Base Currency Summary NOT counted as trade!
    assert d['coverage_counts']['verification'] >= 4
    assert d['coverage_counts']['excluded'] >= 4
    assert any('Base Currency Summary' in row['raw_text'] and row['role'] == 'excluded' for row in d['rows'])
    assert d['metadata_summary'].get('opening_balances') == {'USD': '5000'}
    assert d['metadata_summary'].get('closing_balances') == {'USD': '3098.50'}
    assert d['metadata_summary'].get('timezone_hint') == 'EST'
    # Deposits & Withdrawals date-only does NOT fabricate 15:00
    dep_rows = [row for row in d['rows'] if row['kind'] == 'DEPOSIT']
    assert len(dep_rows) == 1 and dep_rows[0]['time_precision'] == 'date' and dep_rows[0]['occurred_at_utc'] is None


def test_m1b_ibkr_chinese_activity_csv(m1b_env):
    client, _S, _owner = m1b_env
    r = client.post(
        '/api/ingestion/sources',
        files={'file': ('ibkr_zh_202610.csv', IBKR_ZH_CSV.encode('utf-8-sig'), 'text/csv')},
        data={'platform_hint': '盈透证券', 'currency_hint': 'USD'},
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert d['extractor_name'] == 'ibkr_activity_csv_zh'
    assert d['l1_certified'] is False
    assert d['auto_commit_eligible'] is False
    by_ref = {row['external_ref']: row for row in d['rows'] if row['external_ref']}
    assert by_ref['ZH-1']['kind'] == 'BUY' and by_ref['ZH-1']['fee'] == '1'
    assert by_ref['ZH-2']['kind'] == 'SELL' and by_ref['ZH-2']['quantity'] == '1' and by_ref['ZH-2']['fee'] == '0'
    assert d['metadata_summary'].get('opening_balances') == {'USD': '1000'}
    assert d['metadata_summary'].get('closing_balances') == {'USD': '999'}
    assert any(row['role'] == 'unresolved' and '期权' in row['raw_text'] for row in d['rows'])
    assert any(row['role'] == 'excluded' and '本位币汇总' in row['raw_text'] for row in d['rows'])


def test_m1b_multi_section_csv_ambiguous_mapping_and_version_invalidation(m1b_env):
    client, S, owner = m1b_env
    # Section 1 has preamble + ambiguous columns (Amount & Total) + custom Chinese columns
    # Section 2 is a note/auxiliary section that user will mark skip_section=True
    multi_csv = (
        '导出说明：自定义券商 A\n'
        '流水号,成交时刻柱,业务码,股票简码,计价币,股数,单价,Amount,Total,佣金\n'
        'M-1,2026-10-06T10:00:00+08:00,BUY,AAPL,USD,1,200,200,201,1\n'
        'M-2,2026-10-06T11:00:00+08:00,SELL,MSFT,USD,1,400,400,399,1\n'
        '\n'
        '备注区\n'
        '说明列A,说明列B\n'
        'foo,bar\n'
    )
    r_fields = client.get('/api/ingestion/mapping-fields')
    assert r_fields.status_code == 200
    assert any(x['key'] == 'symbol' for x in r_fields.json()['items'])

    r_up = client.post(
        '/api/ingestion/sources',
        files={'file': ('custom_multi.csv', multi_csv.encode('utf-8'), 'text/csv')},
        data={'platform_hint': 'CustomBroker', 'currency_hint': 'USD'},
    )
    assert r_up.status_code == 200, r_up.text
    d1 = r_up.json()
    sid = d1['id']
    assert len(d1['sections']) == 2
    assert d1['sections'][0]['header_row'] == 2
    assert d1['sections'][0]['ignored_preamble_rows'] == 1
    assert any(a['canonical'] == 'gross_amount' for a in d1['sections'][0]['ambiguous_columns'])
    assert any(w['code'] == 'ambiguous_column_mapping' for w in d1['warnings'])
    old_digest = d1['preview_digest']
    old_ver = d1['latest_version_no']

    # Reject invalid field key & fake source column (anti-tampering!)
    assert client.put(
        f'/api/ingestion/sources/{sid}/mapping',
        json={'section_mappings': [{'section_id': 'sec_1', 'mapping': {'bad_key': '股票简码'}}]},
    ).status_code == 422
    assert client.put(
        f'/api/ingestion/sources/{sid}/mapping',
        json={'section_mappings': [{'section_id': 'sec_1', 'mapping': {'symbol': 'NON_EXISTENT_COL'}}]},
    ).status_code == 422
    assert client.put(
        f'/api/ingestion/sources/{sid}/mapping',
        json={'section_mappings': [{'section_id': 'sec_99', 'mapping': {'symbol': '股票简码'}}]},
    ).status_code == 422

    # Apply valid manual mapping directly from ORIGINAL file -> creates v2, invalidates v1 preview_digest!
    r_map = client.put(
        f'/api/ingestion/sources/{sid}/mapping',
        json={
            'section_mappings': [
                {
                    'section_id': 'sec_1',
                    'header_row': 2,
                    'skip_section': False,
                    'mapping': {
                        'external_ref': '流水号',
                        'occurred_at': '成交时刻柱',
                        'kind': '业务码',
                        'symbol': '股票简码',
                        'currency': '计价币',
                        'quantity': '股数',
                        'price': '单价',
                        'gross_amount': 'Amount',
                        'net_amount': 'Total',
                        'fee': '佣金',
                    },
                },
                {'section_id': 'sec_2', 'skip_section': True, 'mapping': {}},
            ],
            'edit_reason': '映射自定义列名并跳过备注分段',
        },
    )
    assert r_map.status_code == 200, r_map.text
    d2 = r_map.json()
    assert d2['latest_version_no'] == old_ver + 1
    assert d2['preview_digest'] != old_digest
    assert d2['extractor_name'] == 'manual_mapped_table'
    assert d2['l1_certified'] is False
    assert d2['auto_commit_eligible'] is False
    assert d2['coverage_counts']['trade'] == 2
    assert d2['coverage_counts']['excluded'] >= 1  # sec_2 preserved as excluded, NOT dropped!

    # Reject mapping the same source column to two different canonical fields!
    assert client.put(
        f'/api/ingestion/sources/{sid}/mapping',
        json={'section_mappings': [{'section_id': 'sec_1', 'mapping': {'quantity': '单价', 'price': '单价'}}]},
    ).status_code == 422

    # Check exact locator row numbers (row 3 & row 4 in original CSV!)
    m_rows = {row['external_ref']: row for row in d2['rows'] if row['external_ref']}
    assert m_rows['M-1']['locator']['row'] == 3 and m_rows['M-1']['locator']['header_row'] == 2
    assert m_rows['M-2']['locator']['row'] == 4

    # Old v1 preview_digest is strictly invalidated (409)!
    r_stale = client.post(
        f'/api/ingestion/sources/{sid}/commit',
        json={'version_no': old_ver, 'preview_digest': old_digest, 'idempotency_key': 'idem_old_map'},
    )
    assert r_stale.status_code == 409

    # Bind account -> commit record_only succeeds!
    r_rev = client.put(f'/api/ingestion/sources/{sid}/review', json={'selected_account_id': 'ib_1', 'selected_mode': 'record_only'})
    assert r_rev.status_code == 200
    d3 = r_rev.json()
    assert not d3['hard_blocks'], d3['hard_blocks']
    r_com = client.post(
        f'/api/ingestion/sources/{sid}/commit',
        json={'version_no': d3['latest_version_no'], 'preview_digest': d3['preview_digest'], 'idempotency_key': 'idem_map_ok', 'mode': 'record_only'},
    )
    assert r_com.status_code == 200 and r_com.json()['committed_count'] == 2
    with S() as s:
        assert len(load_position_actions(s, owner)) == 2


def test_m1b_multi_sheet_xlsx_formula_preservation_and_mapping(m1b_env):
    client, _S, _owner = m1b_env
    wb = Workbook()
    ws1 = wb.active
    ws1.title = '美股成交'
    ws1.append(['说明：合成测试 XLSX'])
    ws1.append(['订单号', '时间', '方向', '代码', '币种', '数量', '单价', '费用', '自定义公式列'])
    ws1.append(['X-1', '2026-10-06T10:00:00Z', 'BUY', 'AAPL', 'USD', 2, 200, 1, '=1+1'])
    ws2 = wb.create_sheet('附加说明')
    ws2.append(['说明字段', '内容'])
    ws2.append(['备注', '仅参考'])
    buf = io.BytesIO()
    wb.save(buf)

    r_up = client.post(
        '/api/ingestion/sources',
        files={'file': ('multi.xlsx', buf.getvalue(), 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')},
        data={'platform_hint': 'CustomXlsx', 'currency_hint': 'USD'},
    )
    assert r_up.status_code == 200, r_up.text
    d = r_up.json()
    assert len(d['sections']) == 2
    assert d['sections'][0]['sheet'] == '美股成交' and d['sections'][0]['header_row'] == 2
    assert d['sections'][1]['sheet'] == '附加说明'
    # Formula preserved verbatim (NOT executed!) and flagged!
    assert d['metadata_summary'].get('formula_cells') == 1
    x1 = next(row for row in d['rows'] if row['external_ref'] == 'X-1')
    assert x1['locator']['sheet'] == '美股成交' and x1['locator']['row'] == 3
    assert '=1+1' in x1['raw_text']
    assert any('公式' in w for w in x1['warnings'])


def test_m1b_earliest_header_no_swallow_dup_cols_and_tamper_guards(m1b_env):
    client, _S, _owner = m1b_env

    # 1. 1-row 6-col table immediately followed by wider 7-col header (zero blank line!) -> MUST keep BOTH rows!
    two_tables_csv = (
        'Symbol,Side,Quantity,Price,Currency,Timestamp\n'
        'X,BUY,1,25,USD,2026-04-02T10:25:00Z\n'
        'Side,Symbol,Quantity,Price,Currency,Fee,Timestamp\n'
        'SELL,X,1,30,USD,1,2026-06-02T10:25:00Z\n'
    )
    r_tt = client.post(
        '/api/ingestion/sources',
        files={'file': ('two_tables.csv', two_tables_csv.encode('utf-8'), 'text/csv')},
    )
    assert r_tt.status_code == 200, r_tt.text
    d_tt = r_tt.json()
    assert len(d_tt['sections']) == 2
    t_rows = [r for r in d_tt['rows'] if r['role'] == 'trade']
    assert [(r['symbol'], r['kind'], r['locator']['row']) for r in t_rows] == [
        ('X', 'BUY', 2),
        ('X', 'SELL', 4),
    ]

    # 2. Duplicate identical column headers (`Price`, `Price`) -> disambiguated & flagged ambiguous!
    dup_hdr_csv = (
        'Timestamp,Symbol,Side,Quantity,Price,Price,Currency,Fee\n'
        '2026-04-02T10:25:00Z,AAPL,BUY,1,200,201,USD,0\n'
    )
    r_dh = client.post(
        '/api/ingestion/sources',
        files={'file': ('dup_hdr.csv', dup_hdr_csv.encode('utf-8'), 'text/csv')},
    )
    assert r_dh.status_code == 200, r_dh.text
    d_dh = r_dh.json()
    assert 'Price (2)' in d_dh['sections'][0]['headers']
    assert any('duplicate_header:Price' in a['canonical'] for a in d_dh['sections'][0]['ambiguous_columns'])

    # 3. IBKR Activity CSV cannot bypass專屬 rules via generic PUT /mapping!
    r_ib = client.post(
        '/api/ingestion/sources',
        files={'file': ('ib_nomap.csv', IBKR_EN_CSV.encode('utf-8'), 'text/csv')},
        data={'platform_hint': 'IBKR'},
    )
    assert r_ib.status_code == 200
    ib_id = r_ib.json()['id']
    assert client.put(
        f'/api/ingestion/sources/{ib_id}/mapping',
        json={'section_mappings': [{'section_id': 'ibkr_1', 'mapping': {}}]},
    ).status_code == 422

    # 4. Tampered original file on disk rejected by SHA-256 / byte_size integrity check (409)!
    raw_src = 'WhenX,WhatX,DirX,UnitsX,CostX,FeeX,CurX\n2026-10-02T05:06:07Z,MSFT,BUY,2,3,0,USD\n'
    r_m = client.post('/api/ingestion/sources', files={'file': ('tamper.csv', raw_src.encode('utf-8'), 'text/csv')})
    assert r_m.status_code == 200
    m_id = r_m.json()['id']
    for fp in (ing_routes.PRIVATE / 'ingestion').rglob('*'):
        if fp.is_file() and fp.read_bytes() == raw_src.encode('utf-8'):
            fp.write_bytes(raw_src.replace('MSFT', 'NVDA').encode('utf-8'))
    assert client.put(
        f'/api/ingestion/sources/{m_id}/mapping',
        json={'section_mappings': [{'section_id': 'sec_1', 'mapping': {'symbol': 'WhatX'}}]},
    ).status_code == 409
    assert client.post(f'/api/ingestion/sources/{m_id}/reparse').status_code == 409


REAL_ZH_IBKR_ACTIVITY_CSV = """报表信息,Header,字段名称,字段值
报表信息,Data,BrokerName,Interactive Brokers Synthetic
报表信息,Data,Title,活动账单
报表信息,Data,Period,"十月 1, 2026 - 十月 31, 2026"
报表信息,Data,WhenGenerated,"2026-11-01, 02:15:00"
账户信息,Header,字段名称,字段值
账户信息,Data,账户,U8888888
账户信息,Data,账户类型,个人
账户信息,Data,基础货币,USD
净资产值,Header,资产分类,前期总额,当前多头,当前空头,当前总额,变更
净资产值,Data,现金,0,399.48,0,399.48,399.48
净资产值,Data,股票,0,710,0,710,710
净资产值,Total,,0,1109.48,0,1109.48,1109.48
净资产值变更,Header,字段名称,字段值
净资产值变更,Data,期初资产净值,0
净资产值变更,Data,按市值计算,9.50
净资产值变更,Data,存款和取款,1000
净资产值变更,Data,股息,1.00
净资产值变更,Data,代扣税,-0.01
净资产值变更,Data,佣金,-1.51
净资产值变更,Data,期末资产净值,1008.98
按市值计算的表现总结,Header,资产分类,代码,前期数量,数量,前期价格,当前价格,按市值计算的损益,交易,持仓,佣金,总计
按市值计算的表现总结,Data,股票,AAPL,0,1,0,205,10,10,0,-1.01,8.99
按市值计算的表现总结,Total,,,,,,10,10,0,-1.51,8.49
已实现和未实现的表现总结,Header,资产分类,代码,成本调整,已实现盈利,已实现亏损,已实现总计,未实现盈利,未实现亏损,未实现总计,总计
已实现和未实现的表现总结,Data,股票,AAPL,0,98.99,0,98.99,4.50,0,4.50,103.49
已实现和未实现的表现总结,Total,,,0,98.99,0,98.99,4.50,0,4.50,103.49
现金报告,Header,货币总结,货币,总数,证券,期货
现金报告,Data,期初现金,基础货币总结,9999,9999,0
现金报告,Data,期末现金,基础货币总结,9999,9999,0
现金报告,Data,期初现金,USD,0,0,0
现金报告,Data,存款,USD,1000,1000,0
现金报告,Data,股息,USD,1.00,1.00,0
现金报告,Data,代扣税,USD,-0.01,-0.01,0
现金报告,Data,交易销售收入,USD,-600,-600,0
现金报告,Data,佣金,USD,-1.51,-1.51,0
现金报告,Data,期末现金,USD,399.48,399.48,0
未平仓持仓,Header,DataDiscriminator,资产分类,货币,代码,数量,乘数,成本价格,成本基础,收盘价格,价值,未实现损益,代码
未平仓持仓,Data,Summary,股票,USD,AAPL,1,1,200.50,200.50,205,205,4.50,
未平仓持仓,Total,,,,,200.50,,205,4.50,
交易,Header,DataDiscriminator,资产分类,货币,代码,日期/时间,数量,交易价格,收盘价格,收益,佣金/税,基础,已实现的损益,按市值计算的损益,代码
交易,Data,Order,股票,USD,AAPL,"2026-10-06, 09:35:12",1,200,205,-200,-0.50,200.50,0,5,O
交易,Data,Order,股票,USD,AAPL,"2026-10-06, 09:35:12",1,200,205,-200,-0.50,200.50,0,5,O
交易,SubTotal,,股票,USD,AAPL,,2,,,-400,-1.00,401.00,0,10,
交易,Data,Order,股票,USD,AAPL,"2026-10-07, 10:15:00",-1,300,298,300,-0.01,-200.50,99.49,-2,C
交易,Data,Order,股票,USD,VOO,"2026-10-08, 11:20:00",1,500,505,-500,-0.50,500.50,0,5,O
交易,Total,,股票,USD,,,,,,-600,-1.51,500.50,99.49,18,
存款和取款,Header,货币,结算日期,描述,金额
存款和取款,Data,USD,2026-10-05,电子资金转账,1000
存款和取款,Data,总数,,,1000
股息,Header,货币,日期,描述,金额
股息,Data,USD,2026-10-15,VOO(US9229083632) 现金股息 USD 1.00 每股 (普通股息),1.00
股息,Data,总数,,,1.00
代扣税,Header,货币,日期,描述,金额,代码
代扣税,Data,USD,2026-10-15,VOO(US9229083632) 现金股息 USD 1.00 每股 - US 税,-0.01,
代扣税,Data,总数,,,-0.01,
代扣税,Data,总数（以基础货币计）,,,-0.01,
应计股息的变化,Header,资产分类,货币,代码,日期,除息日,支付日,数量,税,费用,总金额,净金额,代码
应计股息的变化,Data,股票,USD,VOO,2026-10-15,2026-10-01,2026-10-15,1,-0.01,0,1.00,0.99,Re
应计股息的变化,Total,,,,,,,,-0.01,0,1.00,0.99,
金融产品信息,Header,资产分类,代码,描述,Conid,证券ID,底层代码,上市交易所,乘数,类型,代码
金融产品信息,Data,股票,AAPL,APPLE INC,265598,US0378331005,AAPL,NASDAQ,1,COMMON,
金融产品信息,Data,股票,VOO,VANGUARD S&P 500 ETF,136155102,US9229083632,VOO,ARCA,1,ETF,
代码,Header,代码,含义
代码,Data,O,开仓
代码,Data,C,平仓
代码,Data,Re,股息应计冲回
注释/法律注释,Header,代码,描述
注释/法律注释,Data,1,"固定收益证券交易成本信息可按需提供。"
注释/法律注释,Data,2,"交易执行时间以东部时间显示。"
"""


def test_m1b_real_chinese_ibkr_format_dup_code_no_tradeid_tax_and_record_only(m1b_env):
    client, S, owner = m1b_env
    r = client.post(
        '/api/ingestion/sources',
        files={'file': ('ibkr_real_zh_shape.csv', REAL_ZH_IBKR_ACTIVITY_CSV.encode('utf-8-sig'), 'text/csv')},
        data={'platform_hint': '盈透证券', 'currency_hint': 'USD'},
    )
    assert r.status_code == 200, r.text
    d = r.json()
    sid = d['id']

    # 1. Experimental format: NEVER auto-certified, NEVER auto-confirmed timezone, ZERO unresolved rows!
    assert d['extractor_name'] == 'ibkr_activity_csv_zh'
    assert d['l1_certified'] is False
    assert d['auto_commit_eligible'] is False
    assert d['timezone_confirmed'] is False
    assert d['coverage_counts']['unresolved'] == 0, [x for x in d['rows'] if x['role'] == 'unresolved']

    # 2. All 8 Chinese informational/summary sections land strictly in verification or excluded (NEVER trade/unresolved!)
    info_sections = {
        '代码', '注释/法律注释', '净资产值变更', '按市值计算的表现总结',
        '已实现和未实现的表现总结', '未平仓持仓', '金融产品信息', '应计股息的变化',
    }
    info_rows = [row for row in d['rows'] if row['section_name'] in info_sections]
    assert len(info_rows) >= 12
    assert all(row['role'] in {'verification', 'excluded'} and not row['included'] for row in info_rows)

    # 3. Timezone hint extracted from 注释/法律注释 ("交易执行时间以东部时间显示。") without auto-confirming!
    meta = d['metadata_summary']
    assert meta.get('timezone_hint') == 'America/New_York'
    assert meta.get('timezone_hint_iana') == 'America/New_York'
    assert '交易执行时间以东部时间显示' in (meta.get('timezone_hint_evidence') or '')
    assert any('America/New_York' in n for n in d['notes'])

    # 4. Cash Report: 基础货币总结 excluded; ONLY real USD opening/closing kept!
    assert meta.get('opening_balances') == {'USD': '0'}
    assert meta.get('closing_balances') == {'USD': '399.48'}
    base_sum_rows = [row for row in d['rows'] if '基础货币总结' in row['raw_text']]
    assert len(base_sum_rows) == 2 and all(row['role'] == 'excluded' for row in base_sum_rows)

    # 5. Duplicate `代码` columns + NO TradeID + SubTotal/Total in 2nd column:
    #    - 1st `代码` = symbol (AAPL, AAPL, AAPL, VOO), NEVER overwritten by 2nd `代码` (O, O, C, O)!
    #    - All 4 stock/ETF trades kept (2 identical same-second AAPL buys NOT swallowed)!
    #    - `交易,SubTotal` and `交易,Total` in column 2 classified as verification (SUBTOTAL)!
    trade_sec_rows = [row for row in d['rows'] if row['section_name'] == '交易']
    equity_trades = [row for row in trade_sec_rows if row['role'] == 'trade']
    trade_subtotals = [row for row in trade_sec_rows if row['role'] == 'verification']
    assert len(equity_trades) == 4
    assert len(trade_subtotals) == 2 and all(row['kind'] == 'SUBTOTAL' for row in trade_subtotals)
    assert [row['symbol'] for row in equity_trades] == ['AAPL', 'AAPL', 'AAPL', 'VOO']
    assert [row['kind'] for row in equity_trades] == ['BUY', 'BUY', 'SELL', 'BUY']
    assert [row['raw_data'].get('code') for row in equity_trades] == ['O', 'O', 'C', 'O']
    assert equity_trades[0]['raw_data'].get('basis') == '200.50'
    assert equity_trades[2]['raw_data'].get('realized_pnl') == '99.49'
    assert equity_trades[0]['raw_data'].get('mtm_pnl') == '5'
    assert all(row['external_ref'] == '' for row in equity_trades)
    assert all(row['occurred_at_utc'] is None and row['has_explicit_tz'] is False for row in equity_trades)

    # 6. 存款和取款 / 股息 / 代扣税:
    #    - Pure dates preserved (`time_precision == 'date'`, `occurred_at_utc is None`), NEVER fabricated 15:00/00:00!
    #    - NOT auto-excluded (`role == 'trade'`, `included is True`)!
    #    - `总数` / `总数（以基础货币计）` rows classified as verification, NOT double-counted!
    #    - `代扣税` takes `金额` strictly by column name!
    cf_trades = [row for row in d['rows'] if row['role'] == 'trade' and row['section_name'] in {'存款和取款', '股息', '代扣税'}]
    assert len(cf_trades) == 3
    assert all(row['included'] is True and row['time_precision'] == 'date' and row['occurred_at_utc'] is None for row in cf_trades)
    tax_row = next(row for row in cf_trades if row['section_name'] == '代扣税')
    assert tax_row['kind'] == 'FEE' and tax_row['quantity'] == '0.01' and tax_row['raw_data']['raw_amount_signed'] == '-0.01'
    cf_summaries = [row for row in d['rows'] if row['section_name'] in {'存款和取款', '股息', '代扣税'} and row['role'] == 'verification']
    assert len(cf_summaries) == 4

    # Verify reordered 代扣税 columns (`货币,日期,代码,金额,描述`) STILL read `金额` strictly by column name!
    reordered_tax_csv = (
        '报表信息,Header,字段名称,字段值\n'
        '报表信息,Data,Title,活动账单\n'
        '账户信息,Header,字段名称,字段值\n'
        '账户信息,Data,账户,U8888888\n'
        '代扣税,Header,货币,日期,代码,金额,描述\n'
        '代扣税,Data,USD,2026-10-15,Re,-2.35,VOO US Tax\n'
    )
    r_ro_tax = client.post(
        '/api/ingestion/sources',
        files={'file': ('tax_col_order.csv', reordered_tax_csv.encode('utf-8'), 'text/csv')},
    )
    assert r_ro_tax.status_code == 200
    ro_tax_row = next(x for x in r_ro_tax.json()['rows'] if x['role'] == 'trade')
    assert ro_tax_row['quantity'] == '2.35' and ro_tax_row['raw_data']['code'] == 'Re'

    # 7. Strict `ledger` guard: omitting even tiny -0.01 代扣税 (within 0.02 USD tolerance!) MUST hard-block (`strict_ledger_incomplete`)!
    dep_row = next(row for row in cf_trades if row['section_name'] == '存款和取款')
    div_row = next(row for row in cf_trades if row['section_name'] == '股息')
    r_incomplete_ledger = client.put(
        f'/api/ingestion/sources/{sid}/review',
        json={
            'selected_account_id': 'ib_1',
            'selected_mode': 'ledger',
            'timezone_mode': 'manual_override',
            'timezone_spec': 'America/New_York',
            'timezone_confirmed': True,
            'row_edits': [
                {'row_index': dep_row['row_index'], 'occurred_at': '2026-10-05T09:00:00-04:00'},
                {'row_index': div_row['row_index'], 'occurred_at': '2026-10-15T09:00:00-04:00'},
                {'row_index': tax_row['row_index'], 'included': False, 'reason': '试图漏记代扣税'},
            ],
        },
    )
    assert r_incomplete_ledger.status_code == 200
    d_inc = r_incomplete_ledger.json()
    assert any(b['code'] == 'strict_ledger_incomplete' for b in d_inc['hard_blocks'])
    assert client.post(
        f'/api/ingestion/sources/{sid}/commit',
        json={'version_no': d_inc['latest_version_no'], 'preview_digest': d_inc['preview_digest'], 'idempotency_key': 'idem_inc_ledger', 'mode': 'ledger'},
    ).status_code == 422

    # 8. Mandatory timezone confirmation: choosing America/New_York WITHOUT `timezone_confirmed=True` MUST block!
    r_unconf_tz = client.put(
        f'/api/ingestion/sources/{sid}/review',
        json={
            'selected_account_id': 'ib_1',
            'selected_mode': 'record_only',
            'timezone_mode': 'manual_override',
            'timezone_spec': 'America/New_York',
            'timezone_confirmed': False,
            'row_edits': [
                {'row_index': dep_row['row_index'], 'included': False},
                {'row_index': div_row['row_index'], 'included': False},
                {'row_index': tax_row['row_index'], 'included': False},
            ],
        },
    )
    assert r_unconf_tz.status_code == 200
    d_unconf = r_unconf_tz.json()
    assert any(b['code'] == 'timezone_unconfirmed' for b in d_unconf['hard_blocks'])
    assert client.post(
        f'/api/ingestion/sources/{sid}/commit',
        json={'version_no': d_unconf['latest_version_no'], 'preview_digest': d_unconf['preview_digest'], 'idempotency_key': 'idem_unconf_tz', 'mode': 'record_only'},
    ).status_code == 422

    # 9. Explicit user selection of ONLY stock/ETF trades + confirmed America/New_York -> `record_only` commits all 4 trades!
    r_ready = client.put(
        f'/api/ingestion/sources/{sid}/review',
        json={
            'selected_account_id': 'ib_1',
            'selected_mode': 'record_only',
            'timezone_mode': 'manual_override',
            'timezone_spec': 'America/New_York',
            'timezone_confirmed': True,
        },
    )
    assert r_ready.status_code == 200
    d_ready = r_ready.json()
    assert not d_ready['hard_blocks'], d_ready['hard_blocks']
    assert d_ready['l1_certified'] is False
    assert d_ready['auto_commit_eligible'] is False
    assert d_ready['verdict'] == 'review'

    # EDT (UTC-4) check: 2026-10-06 09:35:12 America/New_York == 2026-10-06T13:35:12+00:00!
    ready_equities = [row for row in d_ready['rows'] if row['role'] == 'trade' and row['included']]
    assert len(ready_equities) == 4
    assert ready_equities[0]['occurred_at_utc'] == '2026-10-06T13:35:12+00:00'

    r_commit = client.post(
        f'/api/ingestion/sources/{sid}/commit',
        json={
            'version_no': d_ready['latest_version_no'],
            'preview_digest': d_ready['preview_digest'],
            'idempotency_key': 'idem_zh_ro_ok',
            'mode': 'record_only',
        },
    )
    assert r_commit.status_code == 200, r_commit.text
    com = r_commit.json()
    assert com['committed_count'] == 4

    with S() as s:
        acts = load_position_actions(s, owner)
        assert len(acts) == 4
        assert [a['symbol'] for a in acts] == ['AAPL', 'AAPL', 'AAPL', 'VOO']
        bat = s.get(app_db.Batch, com['batch_id'])
        assert bat is not None and bat.storage_key
        # Committed voucher MUST also exist in `PRIVATE / 'uploads'` for backup_service.py verification!
        assert (ing_routes.PRIVATE / 'uploads' / bat.storage_key).is_file()


def test_m1b_0006_migration_orm_zero_drift():
    """Verify explicit 0006 Alembic migration DDL matches ORM `app.ingestion.models` with ZERO schema diffs."""
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    import importlib.util

    mig_0006_path = Path(__file__).resolve().parents[1] / 'migrations' / 'versions' / '0006_m1a_ingestion.py'
    spec6 = importlib.util.spec_from_file_location('mig_0006', mig_0006_path)
    assert spec6 and spec6.loader
    mig_0006 = importlib.util.module_from_spec(spec6)
    spec6.loader.exec_module(mig_0006)

    mig_0011_path = Path(__file__).resolve().parents[1] / 'migrations' / 'versions' / '0011_m2_ingestion_packages.py'
    spec11 = importlib.util.spec_from_file_location('mig_0011', mig_0011_path)
    assert spec11 and spec11.loader
    mig_0011 = importlib.util.module_from_spec(spec11)
    spec11.loader.exec_module(mig_0011)

    admin_eng = create_engine(os.environ['TEST_DATABASE_URL'])
    schema = 'test_m1b_mig_' + uuid.uuid4().hex[:10]
    m1_m2_tables = {
        'import_sources',
        'import_parse_versions',
        'import_source_rows',
        'import_commit_groups',
        'import_commit_items',
        'import_source_attachments',
        'import_extraction_jobs',
    }
    with admin_eng.begin() as c:
        c.execute(text(f'CREATE SCHEMA {schema}'))
    eng = create_engine(os.environ['TEST_DATABASE_URL'] + f'?options=-csearch_path%3D{schema}')
    try:
        # Create pre-0006 tables first (excluding all 7 M1+M2 tables), then run 0006 x2 + 0011 x2 explicitly
        pre_tables = [t for name, t in app_db.Base.metadata.tables.items() if name not in m1_m2_tables]
        app_db.Base.metadata.create_all(eng, tables=pre_tables)
        with eng.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig_0006.upgrade()
                mig_0006.upgrade()
                mig_0011.upgrade()
                mig_0011.upgrade()

        with eng.connect() as conn:
            mc = MigrationContext.configure(
                conn,
                opts={
                    'compare_type': True,
                    'include_object': lambda obj, name, type_, reflected, compare_to: (
                        (name in m1_m2_tables) if type_ == 'table' else (getattr(getattr(obj, 'table', None), 'name', None) in m1_m2_tables)
                    ),
                },
            )
            diffs = compare_metadata(mc, app_db.Base.metadata)
            assert diffs == [], f'0006+0011 migrations drifted from ORM: {diffs}'
    finally:
        eng.dispose()
        with admin_eng.begin() as c:
            c.execute(text(f'DROP SCHEMA IF EXISTS {schema} CASCADE'))
        admin_eng.dispose()


def test_voucher_rollback_and_original_integrity(m1b_env):
    from sqlalchemy import event
    client, sessions, _ = m1b_env
    url = '/api/ingestion/sources'
    blob = (b'external_ref,occurred_at,kind,symbol,currency,quantity,price,fee\n'
            b'R1,2026-11-01T10:20:00Z,BUY,AMD,USD,1,200,0\n')
    draft = client.post(url, files={'file': ('test.csv', blob, 'text/csv')}).json()
    url += '/' + draft['id']
    d = client.put(url + '/review', json={'selected_account_id': 'ib_1', 'selected_mode': 'record_only'}).json()
    assert not d['hard_blocks']
    payload = dict(version_no=d['latest_version_no'], preview_digest=d['preview_digest'],
                   mode='record_only', idempotency_key='test-voucher')
    source, = (ing_routes.PRIVATE / 'ingestion').glob('*.csv')
    dest = ing_routes.PRIVATE / 'uploads' / source.name
    source.write_bytes(blob.replace(b'AMD', b'XYZ'))
    assert client.post(url + '/commit', json=payload).status_code == 409
    assert not dest.exists()
    source.write_bytes(blob)

    def fail_commit(session):
        if not session.in_nested_transaction() and dest.exists():
            assert dest.read_bytes() == blob
            raise RuntimeError('forced rollback')

    event.listen(sessions, 'before_commit', fail_commit)
    try:
        with pytest.raises(RuntimeError, match='forced rollback'):
            client.post(url + '/commit', json=payload)
        assert not dest.exists()
        dest.write_bytes(blob)
        with pytest.raises(RuntimeError, match='forced rollback'):
            client.post(url + '/commit', json=payload)
        assert dest.read_bytes() == blob
    finally:
        event.remove(sessions, 'before_commit', fail_commit)
    assert client.post(url + '/commit', json=payload).status_code == 200
    assert dest.read_bytes() == blob



def test_m1b_ibkr_single_currency_base_summary_and_cashflow_helpers(m1b_env):
    """Sanitized single-currency Chinese IBKR statement:
    - Base Currency Summary maps to USD ONLY when statement is strictly single-currency.
    - Date-only cashflows remain hard-blocked by default, unlock via explicit settlement confirmation
      for ledger mode, and can be excluded in one click for record_only mode.
    """
    from decimal import Decimal
    client, _sessions, _ = m1b_env
    csv_text = '\n'.join([
        'Statement,Header,域名称,域值',
        'Statement,Data,BrokerName,Interactive Brokers LLC',
        'Statement,Data,Title,活动账单',
        '账户信息,Header,域名称,域值',
        '账户信息,Data,账户,U99990001',
        '账户信息,Data,基础货币,USD',
        '现金报告,Header,货币总结,货币,总数,证券,期货',
        '现金报告,Data,期初现金,基础货币总结,0,0,0',
        '现金报告,Data,存款,基础货币总结,100,100,0',
        '现金报告,Data,交易（买入）,基础货币总结,-50,-50,0',
        '现金报告,Data,佣金,基础货币总结,-0.5,-0.5,0',
        '现金报告,Data,股息,基础货币总结,0.2,0.2,0',
        '现金报告,Data,代扣税款,基础货币总结,-0.06,-0.06,0',
        '现金报告,Data,期末现金,基础货币总结,49.64,49.64,0',
        '交易,Header,DataDiscriminator,资产分类,货币,代码,日期/时间,数量,交易价格,收盘价格,收益,佣金/税,基础,已实现的损益,按市值计算的损益,代码',
        '交易,Data,Order,股票,USD,BRK B,"2026-10-23, 09:30:06",0.1,500,501,-50,-0.5,50.5,0,0.1,O',
        '存款和取款,Header,货币,结算日期,描述,金额',
        '存款和取款,Data,USD,2026-10-20,电子资金转账,100',
        '股息,Header,货币,日期,描述,金额',
        '股息,Data,USD,2026-12-04,BRK B 现金红利,0.2',
        '代扣税,Header,货币,日期,描述,金额,代码',
        '代扣税,Data,USD,2026-12-04,BRK B 预扣税,-0.06,',
        '注释/法律注释,Header,类型,注',
        '注释/法律注释,Data,注释,交易执行时间以东部时间显示。',
    ])
    blob = csv_text.encode('utf-8-sig')

    # 1. Ledger mode path: single-currency balance reconciles to 49.64 USD once date-only cashflows confirmed
    r1 = client.post('/api/ingestion/sources', files={'file': ('ibkr_single_zh.csv', blob, 'text/csv')})
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1['balance_checks']['reconciled'] is True
    assert Decimal(d1['balance_checks']['currencies']['USD']['diff']) == Decimal('0')
    block_codes = {b['code'] for b in d1['hard_blocks']}
    assert 'date_only_time' in block_codes

    # Cannot confirm date-only cashflows without confirming timezone first!
    r_no_tz = client.put(f"/api/ingestion/sources/{d1['id']}/review", json={
        'selected_account_id': 'ib_1',
        'selected_mode': 'ledger',
        'confirm_date_only_cashflows': True,
    })
    assert r_no_tz.status_code == 422

    # Confirm America/New_York + date-only cashflow settlement dates -> 0 hard blocks & ledger commit passes!
    r_rev = client.put(f"/api/ingestion/sources/{d1['id']}/review", json={
        'selected_account_id': 'ib_1',
        'selected_mode': 'ledger',
        'timezone_mode': 'manual_override',
        'timezone_spec': 'America/New_York',
        'timezone_confirmed': True,
        'confirm_date_only_cashflows': True,
    })
    assert r_rev.status_code == 200
    d_rev = r_rev.json()
    assert d_rev['hard_blocks'] == []
    assert d_rev['balance_checks']['reconciled'] is True
    buy_row = next(r for r in d_rev['rows'] if r['kind'] == 'BUY')
    assert buy_row['occurred_at_utc'].startswith('2026-10-23T13:30:06')

    r_com = client.post(f"/api/ingestion/sources/{d1['id']}/commit", json={
        'version_no': d_rev['latest_version_no'],
        'preview_digest': d_rev['preview_digest'],
        'idempotency_key': 'ibkr-single-ledger-1',
        'mode': 'ledger',
    })
    assert r_com.status_code == 200
    grp_id = r_com.json()['commit_group_id']
    assert client.post(f'/api/ingestion/commit-groups/{grp_id}/retract', json={}).status_code == 200

    # 2. record_only mode path: one-click exclude_non_trade_cashflows clears all 3 cashflow rows cleanly
    r2 = client.post('/api/ingestion/sources', files={'file': ('ibkr_single_zh_ro.csv', blob + b'\n', 'text/csv')})
    assert r2.status_code == 200
    d2 = r2.json()
    r_ro = client.put(f"/api/ingestion/sources/{d2['id']}/review", json={
        'selected_account_id': 'ib_1',
        'selected_mode': 'record_only',
        'timezone_mode': 'manual_override',
        'timezone_spec': 'America/New_York',
        'timezone_confirmed': True,
        'exclude_non_trade_cashflows': True,
    })
    assert r_ro.status_code == 200
    d_ro = r_ro.json()
    assert d_ro['hard_blocks'] == []
    assert d_ro['impact_preview']['included_trade_count'] == 1
    assert client.post(f"/api/ingestion/sources/{d2['id']}/commit", json={
        'version_no': d_ro['latest_version_no'],
        'preview_digest': d_ro['preview_digest'],
        'idempotency_key': 'ibkr-single-ro-1',
        'mode': 'record_only',
    }).status_code == 200
