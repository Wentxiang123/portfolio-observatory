"""Real PDF bytes through the local upload, review, commit and retract endpoints."""
import io
import sys
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject as N, DecodedStreamObject

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services' / 'api'))
from app import db, main, position_events
from app.ingestion.models import ImportCommitGroup


def _statement(*, supplemental=False):
    doc = PdfWriter()
    page = doc.add_blank_page(width=800, height=900)
    font = DictionaryObject({N('/Type'): N('/Font'), N('/Subtype'): N('/Type1'), N('/BaseFont'): N('/Helvetica')})
    page[N('/Resources')] = DictionaryObject({N('/Font'): DictionaryObject({N('/F1'): font})})
    lines = """Monthly Statement of Universal Account (0000) - Securities
Oct 2026
Base Currency: USD
Beginning Positions
Total Number: 0
Trades - Securities
Direction Symbol Exchange/Market Currency Date/Time Price Quantity Amount
Acme Corp 2026/10/02
Buy to Open US USD 100.00 1 100.00
ACME 10:00:00
USD Total Subtotal: 1.00 Number of Transactions: 1 Transaction Amount: 100.00 Net Transaction Amount: -101.00
USD Total
Total of Transaction Fee: 1.00 Number of Transactions: 1 Transactions Amount: 100.00 Net Transactions Amount: -101.00
Changes in Cash
USD Date/Time Type Amount Comment
- Buy Amount -100.00
Starting Cash 0.00
- Buy Fee -1.00
Ending Cash 99.00
- Sell Amount 0.00
Ending Settled Cash 99.00
- Sell Fee 0.00
Ending Unsettled Cash 0.00
2026/10/01 09:00:00 Deposit +200.00
USD Total 99.00
Ending Positions
Acme Corp US USD 1 0 1 1 104.00 104.00
ACME
Total Number: 1"""
    if supplemental:
        lines = lines.replace('99.00', '149.00').replace(
            'USD Total 149.00', '2026/10/15 09:00:00 Deposit +50.00\nUSD Total 149.00',
        )
    stream = DecodedStreamObject()
    text = '\n'.join(f'<{line.encode().hex()}> Tj T*' for line in lines.splitlines())
    stream.set_data(f'BT /F1 10 Tf 30 860 Td 16 TL\n{text}\nET'.encode())
    page[N('/Contents')] = doc._add_object(stream)
    buf = io.BytesIO()
    doc.write(buf)
    return buf.getvalue()


def test_real_moomoo_monthly_pdf(monkeypatch):
    db.Base.metadata.create_all(db.engine)
    owner, aid = str(uuid4()), str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', owner)
    client = TestClient(main.app, client=('127.0.0.1', 50000))
    with db.Session.begin() as s:
        s.add(db.Account(id=aid, owner_id=owner, name='Synthetic', platform='moomoo', currency='USD'))
    payload = _statement()

    def upload():
        res = client.post('/api/ingestion/sources', files={'file': ('synthetic.pdf', payload, 'application/pdf')},
                          data={'platform_hint': 'moomoo', 'currency_hint': 'USD'})
        assert res.status_code == 200, res.text
        return '/api/ingestion/sources/' + res.json()['id']

    original = upload()
    first = client.put(original + '/review', json={
        'selected_account_id': aid, 'selected_mode': 'record_only', 'exclude_non_trade_cashflows': True,
        'timezone_mode': 'manual_override', 'timezone_spec': 'America/New_York', 'timezone_confirmed': True,
    })
    assert first.status_code == 200, first.text
    ro = first.json()
    assert not ro['hard_blocks'], ro['hard_blocks']
    first_commit = client.post(original + '/commit', json={
        'version_no': ro['latest_version_no'], 'preview_digest': ro['preview_digest'],
        'idempotency_key': str(uuid4()),
    })
    assert first_commit.status_code == 200, first_commit.text
    assert first_commit.json()['committed_count'] == 1
    url = upload()
    assert url != original
    review = client.put(url + '/review', json={
        'selected_account_id': aid, 'selected_mode': 'ledger', 'timezone_mode': 'manual_override',
        'timezone_spec': 'America/New_York', 'timezone_confirmed': True,
    })
    assert review.status_code == 200, review.text
    data = review.json()
    assert not data['hard_blocks'], data['hard_blocks']
    assert data['balance_checks']['reconciled'] is True
    assert data['balance_checks']['positions_reconciled'] is True
    commit = client.post(url + '/commit', json={
        'version_no': data['latest_version_no'], 'preview_digest': data['preview_digest'],
        'idempotency_key': str(uuid4()),
    })
    assert commit.status_code == 200, commit.text
    gid = commit.json()['commit_group_id']
    assert upload() == url
    with db.Session() as s:
        assert not [a for a in position_events.load_position_actions(s, owner) if not a.get('reverted')]
        summary = s.get(ImportCommitGroup, gid).summary
        assert summary['statement_from'] == '2026-10-01'
        assert summary['statement_to'] == '2026-10-31'
        assert summary['coverage_status'] == 'complete'
        events = s.query(db.Event).filter_by(owner_id=owner, account_id=aid, active=1).all()
        assert sorted(e.kind for e in events if e.kind != 'OPENING') == ['BUY', 'DEPOSIT']
        assert sum(e.fee for e in events) == 1
    # A replacement export includes the same trade and original deposit, plus one missing deposit.
    payload = _statement(supplemental=True)
    supplement = upload()
    review = client.put(supplement + '/review', json={
        'selected_account_id': aid, 'selected_mode': 'ledger', 'timezone_mode': 'manual_override',
        'timezone_spec': 'America/New_York', 'timezone_confirmed': True,
    })
    assert review.status_code == 200, review.text
    data = review.json()
    assert not data['hard_blocks'], data['hard_blocks']
    result = client.post(supplement + '/commit', json={
        'version_no': data['latest_version_no'], 'preview_digest': data['preview_digest'],
        'idempotency_key': str(uuid4()),
    })
    assert result.status_code == 200, result.text
    assert result.json()['committed_count'] == 1
    with db.Session() as s:
        active = s.query(db.Event).filter_by(owner_id=owner, account_id=aid, active=1).all()
        assert sum(e.quantity for e in active if e.kind == 'DEPOSIT') == 250
        assert sum(e.quantity for e in active if e.kind == 'BUY') == 1
        assert sum(e.fee for e in active) == 1
    supplemental_gid = result.json()['commit_group_id']
    assert client.post(f'/api/ingestion/commit-groups/{supplemental_gid}/retract').status_code == 200
    assert client.post(f'/api/ingestion/commit-groups/{gid}/retract').status_code == 200
    with db.Session() as s:
        assert not s.query(db.Event).filter_by(owner_id=owner, account_id=aid, active=1).count()
        restored = [a for a in position_events.load_position_actions(s, owner) if not a.get('reverted')]
        assert len(restored) == 1 and restored[0]['record_only']
