"""M2 comprehensive isolated regression suite (Section 3 & Section 7 A).

Covers:
- Batch 4: Offline OCR weights missing safe degradation, 16MP pre-allocation PDF render planner &
  invalid dimension rejection, long image whitespace slicing, separated det/rec/unread boxes.
- Batch 5: Package creation, attachment upload/budgets, SVG & forged MIME rejection, safe original
  attachment serving (`nosniff`, inline image, attachment PDF, cross-owner isolation), dedicated
  single-concurrency OCR extraction slot, 202 async enqueue, progress without parse version, cancel
  to draft, late/cancelled result fencing, lease-expiry recovery, and non-blocking alongside `research_jobs`.
- Batch 6: Multi-image overlap detection & resolution (`same_row`, `two_trades`, `uncertain` hard block),
  reordering invalidates old `preview_digest` (409).
- Batch 7: Pure & derived `manual_snapshot` commit/retract, real-account-only (`unassigned` refused),
  single-currency USD/HKD filtering, 120-char non-UUID idempotency key with zero `ManualSubmission` rows,
  parent/child retract order, subsequent manual edit guard, live ledger conflict recompute on retract,
  draft attachment expiry cleanup vs shared preservation, and backup failure when archived attachment is deleted.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import io
from pathlib import Path
import threading
import time
from uuid import uuid4

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from app import backup_service, config, db, main, research_jobs as rjobs
from app.ingestion import ocr_parser, ocr_runner, ocr_slot, packages
from app.ingestion.models import (
    ImportCommitGroup,
    ImportExtractionJob,
    ImportParseVersion,
    ImportSource,
    ImportSourceAttachment,
)


def _make_png_bytes(width: int = 120, height: int = 80, color: tuple[int, int, int] = (240, 240, 240)) -> bytes:
    buf = io.BytesIO()
    Image.new('RGB', (width, height), color=color).save(buf, format='PNG')
    return buf.getvalue()


@pytest.fixture
def m2_env(monkeypatch, tmp_path):
    db.Base.metadata.create_all(db.engine)
    owner = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', owner)
    priv = tmp_path / 'private'
    priv.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, 'PRIVATE', priv)
    import app.ingestion.routes as ing_routes
    monkeypatch.setattr(ing_routes, 'PRIVATE', priv)
    client = TestClient(main.app, client=('127.0.0.1', 50000))
    try:
        yield client, owner, priv
    finally:
        with db.Session.begin() as s:
            for job in s.query(ImportExtractionJob).filter(
                ImportExtractionJob.owner_id == owner,
                ImportExtractionJob.status.in_(['queued', 'running']),
            ).all():
                job.status = 'cancelled'
                job.lease_until = None


# ---------------------------------------------------------------------------
# Batch 4: PDF 16MP pre-allocation planner, invalid dims, long image slicing, missing weights
# ---------------------------------------------------------------------------


def test_m2_pdf_pixel_budget_scales_before_allocation_and_rejects_invalid_dims():
    # Oversized 5000pt x 5000pt page at 200 DPI would be > 190MP -> scaled strictly <= 16MP BEFORE allocation
    plan = ocr_runner.compute_safe_pdf_render_plan(5000.0, 5000.0)
    assert plan['ok'] is True
    assert plan['pixels'] <= ocr_runner.MAX_PDF_PAGE_PIXELS
    assert plan['dpi'] < 200.0

    # Non-positive / NaN / Inf dimensions -> rejected without allocation
    for bad_w, bad_h in [(0.0, 100.0), (-10.0, 100.0), (float('nan'), 100.0), (100.0, float('inf'))]:
        bad = ocr_runner.compute_safe_pdf_render_plan(bad_w, bad_h)
        assert bad['ok'] is False
        assert bad['error_code'] == 'invalid_pdf_page_dimensions'

    # Exhausted package budget -> rejected
    exhausted = ocr_runner.compute_safe_pdf_render_plan(612.0, 792.0, remaining_budget_pixels=0)
    assert exhausted['ok'] is False
    assert exhausted['error_code'] == 'pdf_package_pixel_budget_exhausted'


def test_m2_offline_weights_missing_degrades_safely_without_download(monkeypatch, tmp_path):
    import importlib.util
    worker_path = Path(__file__).resolve().parents[1] / 'services' / 'ocr' / 'worker.py'
    spec = importlib.util.spec_from_file_location('m2_ocr_worker_mod', worker_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)

    empty_dir = tmp_path / 'no_weights'
    empty_dir.mkdir()
    monkeypatch.setattr(mod, '_candidate_weight_dirs', lambda: [empty_dir])
    info = mod.check_offline_weights()
    assert info['ok'] is False
    assert info['weights_available'] is False
    assert info['code'] == 'ocr_weights_missing'

    # Long image whitespace slicing produces overlapping slices covering full height
    slices = mod.plan_long_image_slices(1000, 4000, [255.0] * 4000)
    assert len(slices) >= 2
    assert slices[0][0] == 0 and slices[-1][1] == 4000
    assert slices[1][0] < slices[0][1]  # overlap preserved


# ---------------------------------------------------------------------------
# Batch 5: Packages, SVG/forged MIME rejection, safe original, async 202 slot, cancel/fencing, non-blocking
# ---------------------------------------------------------------------------


def test_m2_package_upload_security_original_viewer_and_cross_owner_isolation(m2_env, monkeypatch):
    client, owner, priv = m2_env
    pkg = client.post('/api/ingestion/packages', json={'title': 'Synth Pkg', 'currency_hint': 'USD'}).json()
    src_id = pkg['id']

    # 1. Reject SVG and forged PNG (SVG bytes renamed .png)
    r_svg = client.post(
        f'/api/ingestion/sources/{src_id}/attachments',
        files={'file': ('evil.svg', b'<svg xmlns="http://www.w3.org/2000/svg"></svg>', 'image/svg+xml')},
    )
    assert r_svg.status_code == 422

    r_forged = client.post(
        f'/api/ingestion/sources/{src_id}/attachments',
        files={'file': ('fake.png', b'<svg>not a png</svg>', 'image/png')},
    )
    assert r_forged.status_code == 422

    # 2. Valid PNG upload -> served inline with X-Content-Type-Options: nosniff
    png_bytes = _make_png_bytes()
    r_ok = client.post(
        f'/api/ingestion/sources/{src_id}/attachments',
        files={'file': ('fill1.png', png_bytes, 'image/png')},
    )
    assert r_ok.status_code == 200, r_ok.text
    att_id = r_ok.json()['attachment']['id']

    orig = client.get(f'/api/ingestion/sources/{src_id}/attachments/{att_id}/original')
    assert orig.status_code == 200
    assert orig.headers['content-type'].startswith('image/png')
    assert orig.headers['x-content-type-options'] == 'nosniff'
    assert 'inline' in orig.headers['content-disposition']
    assert orig.content == png_bytes

    # 3. Cross-owner access strictly blocked (404)
    monkeypatch.setenv('LOCAL_OWNER', str(uuid4()))
    other_resp = client.get(f'/api/ingestion/sources/{src_id}/attachments/{att_id}/original')
    assert other_resp.status_code == 404
    monkeypatch.setenv('LOCAL_OWNER', owner)


def test_m2_async_slot_cancel_late_result_fenced_and_does_not_block_research_jobs(m2_env):
    client, owner, priv = m2_env
    pkg = client.post('/api/ingestion/packages', json={'title': 'Async Slot Pkg', 'currency_hint': 'USD'}).json()
    src_id = pkg['id']
    r_att = client.post(
        f'/api/ingestion/sources/{src_id}/attachments',
        files={'file': ('p1.png', _make_png_bytes(), 'image/png')},
    )
    att_id = r_att.json()['attachment']['id']

    # Progress works even when latest_version_no == 0
    prog0 = client.get(f'/api/ingestion/sources/{src_id}/progress')
    assert prog0.status_code == 200 and prog0.json()['status'] == 'idle'

    # Enqueue extraction -> 202
    r202 = client.post(f'/api/ingestion/sources/{src_id}/extract')
    assert r202.status_code == 202
    gen1 = r202.json()['generation']

    # Repeated click on same manifest deduplicates
    r202_dup = client.post(f'/api/ingestion/sources/{src_id}/extract')
    assert r202_dup.status_code == 202 and r202_dup.json()['deduplicated'] is True

    # Mutating attachments while extracting is blocked (409)
    r_block = client.delete(f'/api/ingestion/sources/{src_id}/attachments/{att_id}')
    assert r_block.status_code == 409

    # Run OCR in background thread with synthetic slow 10-page stub; cancel mid-way & verify late result never publishes,
    # AND verify a concurrent `research_jobs` job completes immediately without waiting!
    started_evt = threading.Event()
    release_evt = threading.Event()

    def _slow_ocr(attachments, *, max_package_render_pixels, on_page_result, cancel_check):
        started_evt.set()
        release_evt.wait(timeout=5.0)
        # Simulate late result arriving AFTER user cancelled!
        return {
            'ok': True,
            'cancelled': False,
            'timed_out': False,
            'weights_available': True,
            'pages': [
                {
                    'attachment_id': att_id,
                    'page_no': i,
                    'status': 'ok',
                    'orig_width': 120,
                    'orig_height': 80,
                    'rec_items': [{'text': '2026-11-10T10:00:00Z BUY AAPL 1 @ 100 fee 1 USD', 'confidence': 0.99, 'polygon': [[0, 0], [50, 0], [50, 20], [0, 20]]}],
                    'unread_boxes': [],
                }
                for i in range(1, 11)
            ],
            'failed_pages': [],
        }

    t_ocr = threading.Thread(
        target=lambda: ocr_slot.run_one_extraction_job(private_dir=priv, source_id_filter=src_id, ocr_exec_fn=_slow_ocr)
    )
    t_ocr.start()
    assert started_evt.wait(timeout=3.0)

    # While OCR slot is occupied by the 10-page job, enqueue & run a research_jobs FX job -> completes immediately!
    rjob, _ = rjobs.enqueue_analytics_backfill_job(owner, currency='USD', date_from='2026-11-01', date_to='2026-11-01', fetch_prices=False)
    assert rjobs.run_research_job_once(job_id_filter=rjob.id) is True
    assert rjobs.get_research_job(owner, rjob.id).status in {'succeeded', 'failed', 'partial'}

    # Cancel extraction -> returns source to 'draft', NOT 'cancelled'!
    rcan = client.post(f'/api/ingestion/sources/{src_id}/extract/cancel')
    assert rcan.status_code == 200 and rcan.json()['source_status'] == 'draft'

    # Release slow OCR subprocess -> late result MUST be fenced out (latest_version_no stays 0!)
    release_evt.set()
    t_ocr.join(timeout=5.0)
    detail = client.get(f'/api/ingestion/sources/{src_id}').json()
    assert detail['status'] == 'draft'
    assert detail['latest_version_no'] == 0
    assert detail['extract_generation'] == gen1


# ---------------------------------------------------------------------------
# Batch 6: Multi-image overlap resolution (same_row vs two_trades vs uncertain) & reorder invalidates preview
# ---------------------------------------------------------------------------


def test_m2_multi_image_overlap_and_reorder_invalidates_preview(m2_env):
    client, owner, priv = m2_env
    pkg = client.post('/api/ingestion/packages', json={'title': 'Overlap Pkg', 'currency_hint': 'USD'}).json()
    src_id = pkg['id']
    a1 = client.post(f'/api/ingestion/sources/{src_id}/attachments', files={'file': ('s1.png', _make_png_bytes(100, 80, (250, 250, 250)), 'image/png')}).json()['attachment']['id']
    a2 = client.post(f'/api/ingestion/sources/{src_id}/attachments', files={'file': ('s2.png', _make_png_bytes(100, 80, (240, 240, 240)), 'image/png')}).json()['attachment']['id']

    client.post(f'/api/ingestion/sources/{src_id}/extract')

    def _overlap_ocr(attachments, *, max_package_render_pixels, on_page_result, cancel_check):
        line_same = '2026-11-10T10:00:00Z BUY AAPL 5 @ 200 fee 1 USD'
        line_dup_real = '2026-11-10T10:00:00Z BUY MSFT 2 @ 400 fee 1 USD'
        return {
            'ok': True,
            'cancelled': False,
            'timed_out': False,
            'weights_available': True,
            'pages': [
                {
                    'attachment_id': a1,
                    'page_no': 1,
                    'status': 'ok',
                    'orig_width': 100,
                    'orig_height': 80,
                    'rec_items': [
                        {'text': line_same, 'confidence': 0.98, 'polygon': [[0, 10], [90, 10], [90, 25], [0, 25]]},
                        {'text': line_dup_real, 'confidence': 0.98, 'polygon': [[0, 40], [90, 40], [90, 55], [0, 55]]},
                    ],
                    'unread_boxes': [],
                },
                {
                    'attachment_id': a2,
                    'page_no': 1,
                    'status': 'ok',
                    'orig_width': 100,
                    'orig_height': 80,
                    'rec_items': [
                        {'text': line_same, 'confidence': 0.98, 'polygon': [[0, 10], [90, 10], [90, 25], [0, 25]]},
                        {'text': line_dup_real, 'confidence': 0.98, 'polygon': [[0, 40], [90, 40], [90, 55], [0, 55]]},
                    ],
                    'unread_boxes': [],
                },
            ],
            'failed_pages': [],
        }

    assert ocr_slot.run_one_extraction_job(private_dir=priv, source_id_filter=src_id, ocr_exec_fn=_overlap_ocr) is True
    det = client.get(f'/api/ingestion/sources/{src_id}').json()
    assert det['status'] == 'blocked'
    cands = det['overlap_candidates']
    assert len(cands) == 2

    # Resolve first as same_row (deduped to 1), second as two_trades (both same-minute fills kept!)
    r1 = client.post(f'/api/ingestion/sources/{src_id}/overlaps/resolve', json={'candidate_id': cands[0]['id'], 'resolution': 'same_row'})
    assert r1.status_code == 200 and r1.json()['unresolved_count'] == 1
    r2 = client.post(f'/api/ingestion/sources/{src_id}/overlaps/resolve', json={'candidate_id': cands[1]['id'], 'resolution': 'two_trades'})
    assert r2.status_code == 200 and r2.json()['unresolved_count'] == 0
    old_digest = r2.json()['preview_digest']

    # Reorder attachments -> bumps manifest_version -> committing with old_digest MUST return 409!
    reo = client.put(f'/api/ingestion/sources/{src_id}/attachments/reorder', json={'attachment_ids': [a2, a1]})
    assert reo.status_code == 200
    r_stale = client.post(
        f'/api/ingestion/sources/{src_id}/commit',
        json={
            'version_no': 1,
            'preview_digest': old_digest,
            'idempotency_key': 'k_' + 'x' * 100,
        },
    )
    assert r_stale.status_code == 409


# ---------------------------------------------------------------------------
# Batch 7: manual_snapshot single-currency, 120-char non-UUID idem, retract conflict recompute,
#          derived snapshot & parent/child retract order, cleanup & backup failure on missing attachment
# ---------------------------------------------------------------------------


def test_m2_snapshot_commit_single_currency_idempotency_retract_and_backup_verification(m2_env, tmp_path):
    client, owner, priv = m2_env
    # Seed a real USD account
    with db.Session.begin() as s:
        usd_acct_id = str(uuid4())
        s.add(db.Account(id=usd_acct_id, owner_id=owner, name='IBKR USD', platform='IBKR', currency='USD'))

    pkg = client.post('/api/ingestion/packages', json={'title': 'MultiCcy Snapshot', 'currency_hint': 'USD'}).json()
    src_id = pkg['id']
    a_v1 = client.post(f'/api/ingestion/sources/{src_id}/attachments', files={'file': ('old.png', _make_png_bytes(80, 80, (200, 200, 200)), 'image/png')}).json()['attachment']['id']
    a_v2 = client.post(f'/api/ingestion/sources/{src_id}/attachments', files={'file': ('final.png', _make_png_bytes(80, 80, (220, 220, 220)), 'image/png')}).json()['attachment']['id']
    # Remove v1 before extracting/committing v2
    assert client.delete(f'/api/ingestion/sources/{src_id}/attachments/{a_v1}').status_code == 200

    assert client.post(f'/api/ingestion/sources/{src_id}/extract').status_code == 202

    def _snap_ocr(attachments, *, max_package_render_pixels, on_page_result, cancel_check):
        return {
            'ok': True,
            'cancelled': False,
            'timed_out': False,
            'weights_available': True,
            'pages': [{
                'attachment_id': a_v2,
                'page_no': 1,
                'status': 'ok',
                'orig_width': 80,
                'orig_height': 80,
                'rec_items': [
                    {'text': '持仓 AAPL 数量 10 股 市值 2250 USD 2026-11-20T16:00:00+08:00', 'confidence': 0.99, 'polygon': [[0, 0], [80, 0], [80, 20], [0, 20]]},
                    {'text': '持仓 0700 数量 100 股 市值 40000 HKD 2026-11-20T16:00:00+08:00', 'confidence': 0.99, 'polygon': [[0, 25], [80, 25], [80, 45], [0, 45]]},
                ],
                'unread_boxes': [],
            }],
            'failed_pages': [],
        }

    assert ocr_slot.run_one_extraction_job(private_dir=priv, source_id_filter=src_id, ocr_exec_fn=_snap_ocr) is True

    # Configure manual_snapshot mode + real USD account via review (initially without excluding HKD row 1)
    rev0 = client.put(
        f'/api/ingestion/sources/{src_id}/review',
        json={
            'selected_account_id': usd_acct_id,
            'selected_mode': 'manual_snapshot',
            'snapshot_currency': 'USD',
            'excluded_row_indices': [],
        },
    )
    assert rev0.status_code == 200, rev0.text
    det0 = rev0.json()
    digest0 = det0['preview_digest']
    vno0 = det0['latest_version_no']

    # Cross-currency mixed commit (not excluding HKD row index 1) MUST be rejected (422)!
    r_mix = client.post(
        f'/api/ingestion/sources/{src_id}/commit',
        json={
            'version_no': vno0,
            'preview_digest': digest0,
            'idempotency_key': 'mix-reject-key',
            'mode': 'manual_snapshot',
            'account_id': usd_acct_id,
            'snapshot_currency': 'USD',
            'excluded_row_indices': [],
        },
    )
    assert r_mix.status_code == 422

    # Tampering excluded_row_indices or snapshot_currency using the SAME preview_digest MUST fail (409)!
    r_tamper_excl = client.post(
        f'/api/ingestion/sources/{src_id}/commit',
        json={
            'version_no': vno0,
            'preview_digest': digest0,
            'idempotency_key': 'tamper-excl-key',
            'mode': 'manual_snapshot',
            'account_id': usd_acct_id,
            'snapshot_currency': 'USD',
            'excluded_row_indices': [1],
        },
    )
    assert r_tamper_excl.status_code == 409
    r_tamper_cur = client.post(
        f'/api/ingestion/sources/{src_id}/commit',
        json={
            'version_no': vno0,
            'preview_digest': digest0,
            'idempotency_key': 'tamper-cur-key',
            'mode': 'manual_snapshot',
            'account_id': usd_acct_id,
            'snapshot_currency': 'HKD',
            'excluded_row_indices': [],
        },
    )
    assert r_tamper_cur.status_code == 409

    # Bind snapshot_currency='USD', excluded_row_indices=[1], and edit market value / tz timestamp / source_choice in review!
    rev = client.put(
        f'/api/ingestion/sources/{src_id}/review',
        json={
            'selected_account_id': usd_acct_id,
            'selected_mode': 'manual_snapshot',
            'snapshot_currency': 'USD',
            'excluded_row_indices': [1],
            'row_edits': [
                {
                    'row_index': 0,
                    'gross_amount': '2300.50',
                    'occurred_at': '2026-11-20T16:30:00+08:00',
                    'source_choice': 'manual',
                }
            ],
        },
    )
    assert rev.status_code == 200, rev.text
    det = rev.json()
    digest = det['preview_digest']
    vno = det['latest_version_no']
    assert digest != digest0

    # Concurrent manual snapshot drift (expected_id changed after review) MUST fail commit with 409!
    with db.Session.begin() as s:
        s.add(
            db.ManualSnapshot(
                owner_id=owner,
                account_id=usd_acct_id,
                symbol='AAPL',
                value=Decimal('2100'),
                profit=None,
                profit_kind='unspecified',
                cost=None,
                quantity=Decimal('10'),
                asset_type='stock',
                market='US',
                market_symbol='AAPL',
                note='prior manual edit',
                as_of=datetime(2026, 11, 19, 8, 0, tzinfo=timezone.utc),
                source_choice=None,
                archived=False,
            )
        )
    r_drift = client.post(
        f'/api/ingestion/sources/{src_id}/commit',
        json={
            'version_no': vno,
            'preview_digest': digest,
            'idempotency_key': 'drift-reject-key',
            'mode': 'manual_snapshot',
            'account_id': usd_acct_id,
            'snapshot_currency': 'USD',
            'excluded_row_indices': [1],
        },
    )
    assert r_drift.status_code == 409

    # Re-save review to capture the updated expected_id, then commit with a 120-char non-UUID idempotency key!
    rev2 = client.put(
        f'/api/ingestion/sources/{src_id}/review',
        json={
            'selected_account_id': usd_acct_id,
            'selected_mode': 'manual_snapshot',
            'snapshot_currency': 'USD',
            'excluded_row_indices': [1],
        },
    )
    assert rev2.status_code == 200, rev2.text
    det2 = rev2.json()
    digest = det2['preview_digest']
    vno = det2['latest_version_no']

    idem_120 = 'm2_non_uuid_key_' + ('a' * 104)
    assert len(idem_120) == 120
    r_snap = client.post(
        f'/api/ingestion/sources/{src_id}/commit',
        json={
            'version_no': vno,
            'preview_digest': digest,
            'idempotency_key': idem_120,
            'mode': 'manual_snapshot',
            'account_id': usd_acct_id,
            'snapshot_currency': 'USD',
            'excluded_row_indices': [1],
        },
    )
    assert r_snap.status_code == 200, r_snap.text
    body1 = r_snap.json()
    assert body1['write_mode'] == 'manual_snapshot'
    assert body1['batch_id'] is None
    assert len(body1['snapshot_ids']) == 1
    grp_id = body1['commit_group_id']

    # Retry with exact same 120-char non-UUID key returns same group & ZERO ManualSubmission rows!
    r_snap2 = client.post(
        f'/api/ingestion/sources/{src_id}/commit',
        json={
            'version_no': vno,
            'preview_digest': digest,
            'idempotency_key': idem_120,
            'mode': 'manual_snapshot',
            'account_id': usd_acct_id,
            'snapshot_currency': 'USD',
            'excluded_row_indices': [1],
        },
    )
    assert r_snap2.status_code == 200 and r_snap2.json()['already_committed'] is True
    assert r_snap2.json()['commit_group_id'] == grp_id
    with db.Session() as s:
        assert s.query(db.ManualSubmission).filter_by(owner_id=owner).count() == 0
        # v1 (removed before commit) is expired, v2 is archived!
        att1 = s.get(ImportSourceAttachment, a_v1)
        att2 = s.get(ImportSourceAttachment, a_v2)
        grp_row = s.get(ImportCommitGroup, grp_id)
        assert att1.storage_status == 'expired'
        assert att2.storage_status == 'archived'
        assert grp_row.archived_manifest_key
        assert grp_row.summary.get('archived_manifest_sha256')
        assert grp_row.summary.get('archived_manifest_byte_size')
        assert (priv / 'uploads' / grp_row.archived_manifest_key).is_file()
        assert (priv / 'uploads' / att2.archived_storage_key).is_file()

    # Retract snapshot group -> restores prior manual snapshot & repeat retract is idempotent no-op!
    ret1 = client.post(f'/api/ingestion/commit-groups/{grp_id}/retract')
    assert ret1.status_code == 200 and ret1.json()['already_retracted'] is False
    ret2 = client.post(f'/api/ingestion/commit-groups/{grp_id}/retract')
    assert ret2.status_code == 200 and ret2.json()['already_retracted'] is True


def test_m2_real_ocr_subprocess_smoke_and_kv_card_timestamp_parse(tmp_path):
    """Real CPU subprocess smoke test on a synthetic two-column key-value trade confirmation PNG."""
    from PIL import ImageDraw

    img = Image.new('RGB', (720, 420), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    lines = [
        'Trade confirmation FILLED',
        'Symbol       DEMO',
        'Side         BUY',
        'Quantity     100',
        'Price        12.34',
        'Currency     USD',
        'Commission   1.25',
        'Time         2026-11-20 10:00:00 -05:00',
    ]
    y = 20
    for ln in lines:
        draw.text((24, y), ln, fill=(0, 0, 0))
        y += 42
    png_path = tmp_path / 'kv_trade_demo.png'
    img.save(png_path, format='PNG')

    # Verify check_ocr_weights_offline never leaks absolute model directories
    w_info = ocr_runner.check_ocr_weights_offline()
    assert 'det_model_dir' not in w_info and 'rec_model_dir' not in w_info

    # Run REAL subprocess (zero network, CPU-only, enable_mkldnn=False, stderr=DEVNULL)
    res = ocr_runner.run_ocr_extraction_subprocess(
        [{'attachment_id': 'att_smoke_1', 'path': str(png_path)}],
        timeout_sec=90.0,
    )
    assert res['ok'] is True, res
    assert len(res['pages']) == 1

    # Also verify kv card parser parses the exact two-column layout & converts raw timestamp to UTC
    parsed = ocr_parser.parse_ocr_pages_to_candidates(
        [
            {
                'attachment_id': 'att_smoke_1',
                'page_no': 1,
                'status': 'ok',
                'orig_width': 720,
                'orig_height': 420,
                'rec_items': [
                    {'text': ln, 'confidence': 0.99, 'polygon': [[20, 20 + i * 40], [500, 20 + i * 40], [500, 45 + i * 40], [20, 45 + i * 40]]}
                    for i, ln in enumerate(lines)
                ],
                'unread_boxes': [],
            }
        ]
    )
    assert len(parsed['rows']) == 1
    row = parsed['rows'][0]
    assert row['symbol'] == 'DEMO'
    assert row['kind'] == 'BUY'
    assert row['quantity'] == Decimal('100')
    assert row['price'] == Decimal('12.34')
    assert row['fee'] == Decimal('1.25')
    assert row['trade_currency'] == 'USD'
    assert row['occurred_at_utc'] == datetime(2026, 11, 20, 15, 0, 0, tzinfo=timezone.utc)


def test_m2_stale_worker_cannot_cancel_new_worker_lease(m2_env):
    """When lease expires and a new worker claims the job, late finish of old worker MUST NOT mark job cancelled."""
    client, owner, priv = m2_env
    pkg = client.post('/api/ingestion/packages', json={'title': 'Lease Fence Pkg', 'currency_hint': 'USD'}).json()
    src_id = pkg['id']
    client.post(f'/api/ingestion/sources/{src_id}/attachments', files={'file': ('p.png', _make_png_bytes(), 'image/png')})
    client.post(f'/api/ingestion/sources/{src_id}/extract')

    def _stale_worker_stub(attachments, *, max_package_render_pixels, on_page_result, cancel_check):
        # Simulate another worker taking over with a brand-new lease_token while this worker was stalled
        with db.Session.begin() as s:
            j = s.query(ImportExtractionJob).filter_by(source_id=src_id, owner_id=owner).one()
            j.lease_token = 'new_worker_token_xyz'
            j.lease_owner = 'new-worker'
            j.lease_until = db.now() + timedelta(seconds=180)
        return {'ok': True, 'cancelled': False, 'timed_out': False, 'weights_available': True, 'pages': [], 'failed_pages': []}

    assert ocr_slot.run_one_extraction_job(private_dir=priv, source_id_filter=src_id, ocr_exec_fn=_stale_worker_stub) is True
    with db.Session() as s:
        j = s.query(ImportExtractionJob).filter_by(source_id=src_id, owner_id=owner).one()
        # New worker's running lease MUST remain untouched!
        assert j.status == 'running'
        assert j.lease_token == 'new_worker_token_xyz'


def test_m2_two_column_y_jitter_sorts_by_x_within_line():
    """Two-column OCR boxes with slight Y jitter must group by Y first, then sort by X within each line."""
    # Right-column values ('DEMO', 'USD', 'BUY', '100') sit 2-3px higher than left-column keys!
    rec_items = [
        {'text': 'Trade confirmation FILLED', 'confidence': 0.99, 'polygon': [[30, 20], [340, 20], [340, 44], [30, 44]]},
        {'text': 'Symbol', 'confidence': 0.98, 'polygon': [[30, 72], [110, 72], [110, 94], [30, 94]]},
        {'text': 'DEMO', 'confidence': 0.99, 'polygon': [[260, 70], [330, 70], [330, 92], [260, 92]]},
        {'text': 'Side', 'confidence': 0.98, 'polygon': [[30, 112], [90, 112], [90, 134], [30, 134]]},
        {'text': 'BUY', 'confidence': 0.99, 'polygon': [[260, 109], [310, 109], [310, 131], [260, 131]]},
        {'text': 'Quantity', 'confidence': 0.98, 'polygon': [[30, 152], [120, 152], [120, 174], [30, 174]]},
        {'text': '100', 'confidence': 0.99, 'polygon': [[260, 150], [310, 150], [310, 172], [260, 172]]},
        {'text': 'Price', 'confidence': 0.98, 'polygon': [[30, 192], [95, 192], [95, 214], [30, 214]]},
        {'text': '12.34', 'confidence': 0.99, 'polygon': [[260, 190], [320, 190], [320, 212], [260, 212]]},
        {'text': 'Currency', 'confidence': 0.98, 'polygon': [[30, 233], [130, 233], [130, 255], [30, 255]]},
        {'text': 'USD', 'confidence': 0.99, 'polygon': [[260, 230], [310, 230], [310, 252], [260, 252]]},
        {'text': 'Commission', 'confidence': 0.98, 'polygon': [[30, 272], [140, 272], [140, 294], [30, 294]]},
        {'text': '1.25', 'confidence': 0.99, 'polygon': [[260, 270], [310, 270], [310, 292], [260, 292]]},
        {'text': 'Time', 'confidence': 0.98, 'polygon': [[30, 312], [90, 312], [90, 334], [30, 334]]},
        {'text': '2026-11-20 10:00:00 -05:00', 'confidence': 0.99, 'polygon': [[260, 310], [520, 310], [520, 332], [260, 332]]},
    ]

    grouped = ocr_parser._group_rec_items_into_lines(rec_items)
    texts = [g['text'] for g in grouped]
    assert 'Symbol DEMO' in texts
    assert 'Currency USD' in texts
    assert 'Side BUY' in texts

    parsed = ocr_parser.parse_ocr_pages_to_candidates(
        [{'attachment_id': 'att_yjitter', 'page_no': 1, 'status': 'ok', 'rec_items': rec_items, 'unread_boxes': []}]
    )
    assert len(parsed['rows']) == 1
    row = parsed['rows'][0]
    assert row['role'] == 'trade'
    assert row['symbol'] == 'DEMO'
    assert row['kind'] == 'BUY'
    assert row['quantity'] == Decimal('100')
    assert row['price'] == Decimal('12.34')
    assert row['trade_currency'] == 'USD'
    assert row['fee'] == Decimal('1.25')
    assert row['occurred_at_utc'] == datetime(2026, 11, 20, 15, 0, 0, tzinfo=timezone.utc)


def test_m2_multiple_kv_cards_and_non_executed_cards():
    """Multiple KV cards on one page must split card-by-card; cancelled/non-filled cards must NEVER become trades."""
    def _mk_page(lines: list[str]) -> dict:
        return {
            'attachment_id': 'att_multi_kv',
            'page_no': 1,
            'status': 'ok',
            'rec_items': [
                {'text': ln, 'confidence': 0.98, 'polygon': [[20, 20 + i * 32], [460, 20 + i * 32], [460, 42 + i * 32], [20, 42 + i * 32]]}
                for i, ln in enumerate(lines)
            ],
            'unread_boxes': [],
        }

    # 1) Two FILLED KV cards on one page -> 2 separate trade rows (second card NOT dropped)
    two_cards = ocr_parser.parse_ocr_pages_to_candidates([
        _mk_page([
            'Trade confirmation FILLED',
            'Symbol DEMO',
            'Side BUY',
            'Quantity 10',
            'Price 100',
            'Currency USD',
            'Commission 1.00',
            'Time 2026-11-20 10:00:00 -05:00',
            'Trade confirmation FILLED',
            'Symbol DEMO2',
            'Side SELL',
            'Quantity 5',
            'Price 120',
            'Currency USD',
            'Commission 0.50',
            'Time 2026-11-21 10:00:00 -05:00',
        ])
    ])
    trades = [r for r in two_cards['rows'] if r['role'] == 'trade']
    assert len(trades) == 2
    assert [(t['symbol'], t['kind'], t['quantity']) for t in trades] == [
        ('DEMO', 'BUY', Decimal('10')),
        ('DEMO2', 'SELL', Decimal('5')),
    ]

    # 2) Two repeated KV cards without headers -> still split by repeated Symbol key
    no_hdr = ocr_parser.parse_ocr_pages_to_candidates([
        _mk_page([
            'Symbol AAA',
            'Side BUY',
            'Quantity 2',
            'Price 50',
            'Currency USD',
            'Symbol BBB',
            'Side SELL',
            'Quantity 3',
            'Price 60',
            'Currency USD',
        ])
    ])
    no_hdr_trades = [r for r in no_hdr['rows'] if r['role'] == 'trade']
    assert len(no_hdr_trades) == 2
    assert {t['symbol'] for t in no_hdr_trades} == {'AAA', 'BBB'}

    # 3) Mixed page: 1 FILLED card + 1 CANCELLED card + 1 Chinese 已撤单 card -> only 1 trade, 2 excluded ORDERs
    mixed = ocr_parser.parse_ocr_pages_to_candidates([
        _mk_page([
            'Trade confirmation FILLED',
            'Symbol OK1',
            'Side BUY',
            'Quantity 10',
            'Price 100',
            'Currency USD',
            'Time 2026-11-20 10:00:00 -05:00',
            'Order confirmation CANCELLED',
            'Symbol CXL1',
            'Side BUY',
            'Quantity 10',
            'Price 100',
            'Currency USD',
            '成交确认',
            'Symbol CXL2',
            'Side SELL',
            'Status 已撤单',
            'Quantity 8',
            'Price 99',
        ])
    ])
    mixed_trades = [r for r in mixed['rows'] if r['role'] == 'trade']
    mixed_excluded = [r for r in mixed['rows'] if r['role'] == 'excluded' and r['kind'] == 'ORDER']
    assert len(mixed_trades) == 1
    assert mixed_trades[0]['symbol'] == 'OK1'
    assert len(mixed_excluded) == 2
    assert {r['symbol'] for r in mixed_excluded} == {'CXL1', 'CXL2'}
    assert all(r['included'] is False for r in mixed_excluded)

    # 4) UNFILLED / NOT FILLED / unknown status card must NEVER be converted to trade
    unfilled = ocr_parser.parse_ocr_pages_to_candidates([
        _mk_page([
            'Trade confirmation',
            'Status UNFILLED',
            'Symbol NOPE',
            'Side BUY',
            'Quantity 10',
            'Price 100',
            'Currency USD',
        ])
    ])
    assert not any(r['role'] == 'trade' for r in unfilled['rows'])
    assert any(r['role'] == 'excluded' and r['kind'] == 'ORDER' for r in unfilled['rows'])


def test_m2_long_image_slice_overlap_dedup_by_orig_coords():
    """Long-image slice overlap boxes at the same original-image coordinates must be deduplicated."""
    from services.ocr import worker as ocr_worker

    # Slice 0 covers y=[0, 1600], Slice 1 covers y=[1480, 3080]
    # Box A (y=1520..1550) appears in BOTH Slice 0 (conf 0.91) and Slice 1 (conf 0.99)
    # Box B (y=1590..1600) is a clipped 10px edge fragment in Slice 0 (unread/low-conf),
    #   while Slice 1 has the full clean box (y=1590..1618, conf 0.97)
    # Box C (y=400..430) is unique to Slice 0; Box D (y=2100..2130) is unique to Slice 1.
    poly_c = [[20.0, 400.0], [400.0, 400.0], [400.0, 430.0], [20.0, 430.0]]
    poly_a0 = [[20.0, 1520.0], [420.0, 1520.0], [420.0, 1550.0], [20.0, 1550.0]]
    poly_a1 = [[22.0, 1521.0], [419.0, 1521.0], [419.0, 1551.0], [22.0, 1551.0]]
    poly_b_clip = [[20.0, 1590.0], [380.0, 1590.0], [380.0, 1600.0], [20.0, 1600.0]]
    poly_b_full = [[20.0, 1590.0], [380.0, 1590.0], [380.0, 1618.0], [20.0, 1618.0]]
    poly_d = [[20.0, 2100.0], [400.0, 2100.0], [400.0, 2130.0], [20.0, 2130.0]]

    slice0 = (
        [{'box_index': 0, 'polygon': poly_c}, {'box_index': 1, 'polygon': poly_a0}, {'box_index': 2, 'polygon': poly_b_clip}],
        [
            {'rec_index': 0, 'polygon': poly_c, 'text': 'BUY AAPL 10 @ 100 USD', 'confidence': 0.98, 'low_confidence': False},
            {'rec_index': 1, 'polygon': poly_a0, 'text': 'BUY MSFT 5 @ 200 USD', 'confidence': 0.91, 'low_confidence': False},
            {'rec_index': 2, 'polygon': poly_b_clip, 'text': 'BUY', 'confidence': 0.35, 'low_confidence': True},
        ],
        [
            {'rec_index': 2, 'polygon': poly_b_clip, 'text': 'BUY', 'confidence': 0.35, 'low_confidence': True},
        ],
    )
    slice1 = (
        [{'box_index': 0, 'polygon': poly_a1}, {'box_index': 1, 'polygon': poly_b_full}, {'box_index': 2, 'polygon': poly_d}],
        [
            {'rec_index': 0, 'polygon': poly_a1, 'text': 'BUY MSFT 5 @ 200 USD', 'confidence': 0.99, 'low_confidence': False},
            {'rec_index': 1, 'polygon': poly_b_full, 'text': 'BUY NVDA 2 @ 150 USD', 'confidence': 0.97, 'low_confidence': False},
            {'rec_index': 2, 'polygon': poly_d, 'text': 'SELL TSLA 1 @ 300 USD', 'confidence': 0.96, 'low_confidence': False},
        ],
        [],
    )

    det, rec, unread = ocr_worker.dedupe_sliced_ocr_results([slice0, slice1])
    assert len(det) == 4
    assert len(rec) == 4
    assert [r['text'] for r in rec] == [
        'BUY AAPL 10 @ 100 USD',
        'BUY MSFT 5 @ 200 USD',
        'BUY NVDA 2 @ 150 USD',
        'SELL TSLA 1 @ 300 USD',
    ]
    # Overlap box A kept higher-confidence slice 1 version
    assert rec[1]['confidence'] == 0.99
    # Clipped unread fragment from slice 0 was superseded by full clean read in slice 1
    assert unread == []


def test_m2_e2e_mixed_package_parent_child_derived_snapshot_chain(m2_env):
    """Real parent/child chain: mixed package commits trades -> derives child manual_snapshot ->
    commits child -> parent retract is blocked (409) until child is retracted -> then parent retracts cleanly."""
    client, owner, priv = m2_env
    with db.Session.begin() as s:
        usd_acct_id = str(uuid4())
        s.add(db.Account(id=usd_acct_id, owner_id=owner, name='Mixed USD', platform='IBKR', currency='USD'))

    pkg = client.post('/api/ingestion/packages', json={'title': 'Mixed Parent Pkg', 'currency_hint': 'USD'}).json()
    parent_src_id = pkg['id']
    a_id = client.post(
        f'/api/ingestion/sources/{parent_src_id}/attachments',
        files={'file': ('mixed.png', _make_png_bytes(100, 100, (240, 240, 240)), 'image/png')},
    ).json()['attachment']['id']
    assert client.post(f'/api/ingestion/sources/{parent_src_id}/extract').status_code == 202

    def _mixed_ocr(attachments, *, max_package_render_pixels, on_page_result, cancel_check):
        return {
            'ok': True,
            'cancelled': False,
            'timed_out': False,
            'weights_available': True,
            'pages': [{
                'attachment_id': a_id,
                'page_no': 1,
                'status': 'ok',
                'orig_width': 100,
                'orig_height': 100,
                'rec_items': [
                    {'text': '2026-11-20 10:00:00-05:00 BUY DEMO 100 @ 12.34 fee 1.25 USD', 'confidence': 0.99, 'polygon': [[0, 0], [100, 0], [100, 20], [0, 20]]},
                    {'text': '持仓 DEMO 数量 100 股 市值 1250 USD 2026-11-20T16:00:00-05:00', 'confidence': 0.99, 'polygon': [[0, 30], [100, 30], [100, 50], [0, 50]]},
                ],
                'unread_boxes': [],
            }],
            'failed_pages': [],
        }

    assert ocr_slot.run_one_extraction_job(private_dir=priv, source_id_filter=parent_src_id, ocr_exec_fn=_mixed_ocr) is True

    # Exclude snapshot row index 1 when committing parent trade in record_only mode
    rev_p = client.put(
        f'/api/ingestion/sources/{parent_src_id}/review',
        json={
            'selected_account_id': usd_acct_id,
            'selected_mode': 'record_only',
            'row_edits': [{'row_index': 1, 'included': False}],
        },
    )
    assert rev_p.status_code == 200, rev_p.text
    det_p = rev_p.json()
    assert det_p['hard_blocks'] == []
    c_p = client.post(
        f'/api/ingestion/sources/{parent_src_id}/commit',
        json={
            'version_no': det_p['latest_version_no'],
            'preview_digest': det_p['preview_digest'],
            'idempotency_key': 'mixed-parent-commit-1',
            'mode': 'record_only',
            'account_id': usd_acct_id,
        },
    )
    assert c_p.status_code == 200, c_p.text
    parent_grp_id = c_p.json()['commit_group_id']

    # Derive child manual_snapshot draft from committed parent group
    drv = client.post(f'/api/ingestion/commit-groups/{parent_grp_id}/derive-snapshot', json={'currency_hint': 'USD'})
    assert drv.status_code == 200, drv.text
    child_det = drv.json()
    child_src_id = child_det['id']
    assert child_det['source_kind'] == 'derived_snapshot'
    assert child_det['parent_commit_group_id'] == parent_grp_id
    # Child can read parent's archived attachment via safe original viewer
    r_view = client.get(f'/api/ingestion/sources/{child_src_id}/attachments/{a_id}/original')
    assert r_view.status_code == 200

    # Review & commit child snapshot (real USD account, bound snapshot_currency & excluded_row_indices=[])
    rev_c = client.put(
        f'/api/ingestion/sources/{child_src_id}/review',
        json={
            'selected_account_id': usd_acct_id,
            'selected_mode': 'manual_snapshot',
            'snapshot_currency': 'USD',
            'excluded_row_indices': [],
        },
    )
    assert rev_c.status_code == 200, rev_c.text
    det_c = rev_c.json()
    c_child = client.post(
        f'/api/ingestion/sources/{child_src_id}/commit',
        json={
            'version_no': det_c['latest_version_no'],
            'preview_digest': det_c['preview_digest'],
            'idempotency_key': 'mixed-child-snap-1',
            'mode': 'manual_snapshot',
            'account_id': usd_acct_id,
            'snapshot_currency': 'USD',
            'excluded_row_indices': [],
        },
    )
    assert c_child.status_code == 200, c_child.text
    child_grp_id = c_child.json()['commit_group_id']

    # Parent retract MUST be blocked (409) while child snapshot group is still committed!
    r_parent_blocked = client.post(f'/api/ingestion/commit-groups/{parent_grp_id}/retract')
    assert r_parent_blocked.status_code == 409

    # Retract child first, then parent succeeds!
    assert client.post(f'/api/ingestion/commit-groups/{child_grp_id}/retract').status_code == 200
    assert client.post(f'/api/ingestion/commit-groups/{parent_grp_id}/retract').status_code == 200


def test_m2_e2e_real_ocr_nonzero_fee_trade_review_commit_retract(m2_env):
    """End-to-end real CPU OCR -> run_one_extraction_job -> review -> commit -> retract with non-zero fee
    (verifies net_amount is None when absent in raw text so no false net_mismatch)."""
    from PIL import ImageDraw, ImageFont

    client, owner, priv = m2_env
    with db.Session.begin() as s:
        usd_acct_id = str(uuid4())
        s.add(db.Account(id=usd_acct_id, owner_id=owner, name='RealOCR USD', platform='IBKR', currency='USD'))

    # Render crisp synthetic single-line trade screenshot with non-zero fee
    img = Image.new('RGB', (1100, 140), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype('arial.ttf', 28)
    except Exception:
        font = ImageFont.load_default()
    draw.text((28, 48), '2026-11-20 10:00:00-05:00 BUY DEMO 100 @ 12.34 fee 1.25 USD', fill=(0, 0, 0), font=font)
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    png_bytes = buf.getvalue()

    pkg = client.post('/api/ingestion/packages', json={'title': 'RealOCR Trade Fee', 'currency_hint': 'USD'}).json()
    src_id = pkg['id']
    assert client.post(
        f'/api/ingestion/sources/{src_id}/attachments',
        files={'file': ('trade_fee.png', png_bytes, 'image/png')},
    ).status_code == 200
    assert client.post(f'/api/ingestion/sources/{src_id}/extract').status_code == 202

    # Run REAL CPU OCR worker subprocess via ocr_slot!
    assert ocr_slot.run_one_extraction_job(private_dir=priv, source_id_filter=src_id) is True

    det = client.get(f'/api/ingestion/sources/{src_id}').json()
    trade_rows = [r for r in det['rows'] if r['role'] == 'trade']
    assert len(trade_rows) == 1, det
    tr = trade_rows[0]
    assert tr['symbol'] == 'DEMO'
    assert tr['kind'] == 'BUY'
    assert Decimal(str(tr['quantity'])) == Decimal('100')
    assert Decimal(str(tr['price'])) == Decimal('12.34')
    assert Decimal(str(tr['fee'])) == Decimal('1.25')
    assert Decimal(str(tr['gross_amount'])) == Decimal('1234')
    assert tr['net_amount'] is None  # NEVER fake gross as net!

    # Review & commit in record_only mode -> ZERO net_mismatch hard blocks!
    rev = client.put(
        f'/api/ingestion/sources/{src_id}/review',
        json={'selected_account_id': usd_acct_id, 'selected_mode': 'record_only'},
    )
    assert rev.status_code == 200, rev.text
    det_r = rev.json()
    assert not any(b.get('code') == 'net_mismatch' for b in det_r['hard_blocks']), det_r['hard_blocks']
    assert det_r['hard_blocks'] == [], det_r['hard_blocks']

    c_res = client.post(
        f'/api/ingestion/sources/{src_id}/commit',
        json={
            'version_no': det_r['latest_version_no'],
            'preview_digest': det_r['preview_digest'],
            'idempotency_key': 'real-ocr-fee-commit-1',
            'mode': 'record_only',
            'account_id': usd_acct_id,
        },
    )
    assert c_res.status_code == 200, c_res.text
    grp_id = c_res.json()['commit_group_id']

    # Retract cleanly!
    ret = client.post(f'/api/ingestion/commit-groups/{grp_id}/retract')
    assert ret.status_code == 200 and ret.json().get('ok') is True


def test_m2_backup_verifies_manifest_hash_size_owner_derived_and_retracted_tamper(tmp_path):
    """Item 1: Isolated dedicated PG cluster backup + verify + drill_restore for parent/derived/retracted
    commit groups; verifies archived_manifest sha256/size, attachment linkage, owner, and tamper/deletion detection."""
    import json
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    pg_bin = backup_service.find_pg_bin()
    ascii_root, _ = backup_service.resolve_ascii_safe_temp_root(None)
    port = backup_service.pick_free_loopback_port()
    src_cluster = backup_service.IsolatedPostgresCluster(pg_bin=pg_bin, temp_root=ascii_root, port=port)
    uploads_dir = tmp_path / 'uploads'
    uploads_dir.mkdir(parents=True, exist_ok=True)

    try:
        src_url = src_cluster.start()
        eng = create_engine(src_url, future=True)
        try:
            db.Base.metadata.create_all(eng)
            owner = str(uuid4())
            acct_id = str(uuid4())
            p_src_id = str(uuid4())
            c_src_id = str(uuid4())
            att_id = str(uuid4())
            p_pv_id = str(uuid4())
            c_pv_id = str(uuid4())
            p_grp_id = str(uuid4())
            c_grp_id = str(uuid4())

            att_bytes = _make_png_bytes(90, 90, (210, 210, 210))
            att_sha = hashlib.sha256(att_bytes).hexdigest()
            att_key = f'{p_src_id}_{att_id}.png'
            (uploads_dir / att_key).write_bytes(att_bytes)

            m_obj = {
                'schema': 'm2_package_manifest_v1',
                'source_id': p_src_id,
                'manifest_version': 1,
                'package_fingerprint': att_sha,
                'attachments': [{
                    'attachment_id': att_id,
                    'filename': 'm.png',
                    'suffix': '.png',
                    'mime_type': 'image/png',
                    'byte_size': len(att_bytes),
                    'sha256': att_sha,
                    'storage_key': att_key,
                    'sort_order': 0,
                    'page_count': 1,
                }],
            }
            m_bytes = json.dumps(m_obj, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
            m_sha = hashlib.sha256(m_bytes).hexdigest()
            m_key = f'{p_src_id}_manifest_v1.json'
            (uploads_dir / m_key).write_bytes(m_bytes)

            arc_atts = [{
                'attachment_id': att_id,
                'storage_key': att_key,
                'sha256': att_sha,
                'byte_size': len(att_bytes),
                'filename': 'm.png',
                'mime_type': 'image/png',
            }]

            LocalSession = sessionmaker(bind=eng, future=True)
            with LocalSession.begin() as s:
                s.add(db.Account(id=acct_id, owner_id=owner, name='Bak USD', platform='IBKR', currency='USD'))
                s.flush()
                s.add(ImportSource(
                    id=p_src_id, owner_id=owner, source_kind='package', filename='BakPkg', suffix='.json',
                    sha256=m_sha, byte_size=len(m_bytes), storage_key=m_key, storage_available=True,
                    package_manifest_version=1, package_fingerprint=att_sha, extract_generation=1,
                    status='retracted', latest_version_no=1, selected_mode='record_only', selected_account_id=acct_id,
                ))
                s.flush()
                s.add(ImportSourceAttachment(
                    id=att_id, owner_id=owner, source_id=p_src_id, filename='m.png', suffix='.png',
                    mime_type='image/png', byte_size=len(att_bytes), sha256=att_sha,
                    storage_key=att_key, archived_storage_key=att_key, storage_status='archived',
                    sort_order=0, active_in_manifest=True, page_count=1,
                ))
                s.add(ImportParseVersion(
                    id=p_pv_id, owner_id=owner, source_id=p_src_id, version_no=1,
                    extractor_layer='L2', extractor_name='m2_ocr_package', rule_version='m2.1',
                    verdict='review', l1_certified=False, preview_digest='sha256:p1',
                ))
                s.flush()
                s.add(ImportCommitGroup(
                    id=p_grp_id, owner_id=owner, source_id=p_src_id, parse_version_id=p_pv_id,
                    account_id=acct_id, batch_id=None, write_mode='record_only', status='retracted',
                    idempotency_key='bak-p-1', preview_digest='sha256:p1', created_account=False,
                    archived_manifest_key=m_key, archived_attachments=arc_atts,
                    summary={'archived_manifest_sha256': m_sha, 'archived_manifest_byte_size': len(m_bytes)},
                ))
                s.flush()
                s.add(ImportSource(
                    id=c_src_id, owner_id=owner, source_kind='derived_snapshot', filename='BakPkg(派生)', suffix='.json',
                    sha256='0' * 64, byte_size=len(m_bytes), storage_key=m_key, storage_available=True,
                    package_manifest_version=1, package_fingerprint='0' * 64,
                    parent_source_id=p_src_id, parent_parse_version_id=p_pv_id, parent_commit_group_id=p_grp_id,
                    status='retracted', latest_version_no=1, selected_mode='manual_snapshot', selected_account_id=acct_id,
                ))
                s.flush()
                s.add(ImportParseVersion(
                    id=c_pv_id, owner_id=owner, source_id=c_src_id, version_no=1,
                    extractor_layer='L2', extractor_name='derived_snapshot', rule_version='m2.1',
                    verdict='review', l1_certified=False, preview_digest='sha256:c1',
                ))
                s.flush()
                s.add(ImportCommitGroup(
                    id=c_grp_id, owner_id=owner, source_id=c_src_id, parse_version_id=c_pv_id,
                    account_id=acct_id, batch_id=None, write_mode='manual_snapshot', status='retracted',
                    idempotency_key='bak-c-1', preview_digest='sha256:c1', created_account=False,
                    archived_manifest_key=m_key, archived_attachments=arc_atts, parent_commit_group_id=p_grp_id,
                    summary={'archived_manifest_sha256': m_sha, 'archived_manifest_byte_size': len(m_bytes)},
                ))
        finally:
            eng.dispose()

        # 1) Full backup + verify + isolated drill_restore succeeds even after retract & preserves manifest/attachment hashes!
        b_out = tmp_path / 'bak_ok'
        b_ok = backup_service.run_backup(
            db_url=src_url,
            out_dir=b_out,
            uploads_dir=uploads_dir,
            data_sources_dir=tmp_path / 'no_ds',
            supplements_file=tmp_path / 'no_sup.json',
            allow_custom_dir=True,
        )
        assert backup_service.verify_backup(b_out)['ok'] is True
        fmap = {f['rel_path']: f for f in b_ok['manifest']['files']}
        assert fmap[f'uploads/{m_key}']['sha256'] == m_sha
        assert fmap[f'uploads/{att_key}']['sha256'] == att_sha

        restored_dir = tmp_path / 'restored_files'
        drill = backup_service.drill_restore(backup_dir=b_out, restore_files_dir=restored_dir, keep_restored_files=True)
        assert drill['ok'] is True
        assert hashlib.sha256((restored_dir / 'uploads' / m_key).read_bytes()).hexdigest() == m_sha
        assert hashlib.sha256((restored_dir / 'uploads' / att_key).read_bytes()).hexdigest() == att_sha

        # 2) Tamper archived manifest JSON on disk (even after retract) -> next backup MUST FAIL!
        m_path = uploads_dir / m_key
        m_path.write_bytes(m_bytes + b' ')
        with pytest.raises(RuntimeError, match='大小或指纹不一致'):
            backup_service.run_backup(
                db_url=src_url,
                out_dir=tmp_path / 'bak_tamper_manifest',
                uploads_dir=uploads_dir,
                data_sources_dir=tmp_path / 'no_ds',
                supplements_file=tmp_path / 'no_sup.json',
                allow_custom_dir=True,
            )
        m_path.write_bytes(m_bytes)

        # 3) Delete archived attachment on disk -> next backup MUST FAIL!
        (uploads_dir / att_key).unlink()
        with pytest.raises(RuntimeError, match='凭证文件缺失'):
            backup_service.run_backup(
                db_url=src_url,
                out_dir=tmp_path / 'bak_missing_att',
                uploads_dir=uploads_dir,
                data_sources_dir=tmp_path / 'no_ds',
                supplements_file=tmp_path / 'no_sup.json',
                allow_custom_dir=True,
            )
    finally:
        src_cluster.cleanup(keep_dir=False)


def test_m2_duplicate_ordered_fingerprint_blocked_incl_concurrent_and_cancelled_allowed(m2_env):
    """Item 2: same owner + different package + same ordered fingerprint blocked (incl. concurrent),
    citing existing package; allowed once the earlier package is cancelled."""
    from concurrent.futures import ThreadPoolExecutor

    client, owner, priv = m2_env
    png = _make_png_bytes(64, 64, (123, 145, 167))
    p1 = client.post('/api/ingestion/packages', json={'title': 'DupPkg A'}).json()['id']
    p2 = client.post('/api/ingestion/packages', json={'title': 'DupPkg B'}).json()['id']
    assert client.post(f'/api/ingestion/sources/{p1}/attachments', files={'file': ('same.png', png, 'image/png')}).status_code == 200
    assert client.post(f'/api/ingestion/sources/{p2}/attachments', files={'file': ('same.png', png, 'image/png')}).status_code == 200

    # Concurrent enqueue on both packages -> strictly 1 succeeds, 1 raises CommitConflictError citing existing package!
    def _enq(sid: str):
        tok = db.request_owner.set(owner)
        try:
            with db.Session.begin() as s:
                return ('ok', ocr_slot.enqueue_package_extraction(s, sid, private_dir=priv))
        except Exception as exc:
            return ('err', str(exc))
        finally:
            db.request_owner.reset(tok)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_enq, p1)
        f2 = pool.submit(_enq, p2)
        res_list = [f1.result(), f2.result()]

    oks = [r for r in res_list if r[0] == 'ok']
    errs = [r for r in res_list if r[0] == 'err']
    assert len(oks) == 1 and len(errs) == 1, res_list
    winner_id = oks[0][1]['source_id']
    loser_id = p2 if winner_id == p1 else p1
    assert winner_id in errs[0][1]

    # Cancel winner's extraction and cancel winner package -> now loser package is ALLOWED to extract!
    assert client.post(f'/api/ingestion/sources/{winner_id}/extract/cancel').status_code == 200
    assert client.post(f'/api/ingestion/sources/{winner_id}/cancel').status_code == 200
    r_retry = client.post(f'/api/ingestion/sources/{loser_id}/extract')
    assert r_retry.status_code == 202, r_retry.text


def test_m2_partial_and_overlap_blocks_survive_review_and_failed_reextract_blocks_old_version(m2_env):
    """Item 3: partial_pages_failed & pending overlap survive PUT /review; failed/cancelled re-extract
    blocks old version commit & review wash; package cannot use plain /reparse or /mapping."""
    client, owner, priv = m2_env
    with db.Session.begin() as s:
        usd_acct_id = str(uuid4())
        s.add(db.Account(id=usd_acct_id, owner_id=owner, name='Guard USD', platform='IBKR', currency='USD'))

    pkg = client.post('/api/ingestion/packages', json={'title': 'Guard Pkg', 'currency_hint': 'USD'}).json()
    src_id = pkg['id']
    a1 = client.post(f'/api/ingestion/sources/{src_id}/attachments', files={'file': ('p1.png', _make_png_bytes(80, 80, (10, 20, 30)), 'image/png')}).json()['attachment']['id']
    a2 = client.post(f'/api/ingestion/sources/{src_id}/attachments', files={'file': ('p2.png', _make_png_bytes(80, 80, (40, 50, 60)), 'image/png')}).json()['attachment']['id']

    # Plain reparse & mapping MUST be rejected for packages (422)
    assert client.post(f'/api/ingestion/sources/{src_id}/reparse').status_code == 422
    assert client.put(
        f'/api/ingestion/sources/{src_id}/mapping',
        json={'section_mappings': [{'section_id': 's1', 'mapping': {}}]},
    ).status_code == 422

    # 1) Partial page failure + pending overlap -> MUST survive PUT /review!
    assert client.post(f'/api/ingestion/sources/{src_id}/extract').status_code == 202

    def _partial_overlap_ocr(attachments, *, max_package_render_pixels, on_page_result, cancel_check):
        return {
            'ok': True, 'cancelled': False, 'timed_out': False, 'weights_available': True,
            'pages': [
                {
                    'attachment_id': a1, 'page_no': 1, 'status': 'ok', 'orig_width': 80, 'orig_height': 80,
                    'rec_items': [{'text': '2026-11-20 10:00:00-05:00 BUY DEMO 10 @ 10 USD', 'confidence': 0.99, 'polygon': [[0, 0], [80, 0], [80, 20], [0, 20]]}],
                    'unread_boxes': [],
                },
                {
                    'attachment_id': a2, 'page_no': 1, 'status': 'ok', 'orig_width': 80, 'orig_height': 80,
                    'rec_items': [{'text': '2026-11-20 10:00:00-05:00 BUY DEMO 10 @ 10 USD', 'confidence': 0.99, 'polygon': [[0, 0], [80, 0], [80, 20], [0, 20]]}],
                    'unread_boxes': [],
                },
                {
                    'attachment_id': a2, 'page_no': 2, 'status': 'failed',
                    'error_code': 'pdf_page_pixel_budget_exceeded', 'error_message': '页像素超限',
                },
            ],
            'failed_pages': [{'attachment_id': a2, 'page_no': 2, 'error_code': 'pdf_page_pixel_budget_exceeded'}],
        }

    assert ocr_slot.run_one_extraction_job(private_dir=priv, source_id_filter=src_id, ocr_exec_fn=_partial_overlap_ocr) is True
    rev1 = client.put(f'/api/ingestion/sources/{src_id}/review', json={'selected_account_id': usd_acct_id, 'selected_mode': 'record_only'})
    assert rev1.status_code == 200, rev1.text
    hb_codes = {b['code'] for b in rev1.json()['hard_blocks']}
    assert 'ocr_partial_pages_failed' in hb_codes
    assert 'unresolved_image_overlap' in hb_codes

    # 2) Clean gen-2 extraction succeeds -> then gen-3 re-extraction FAILS -> old gen-2 MUST NOT commit or wash via review!
    assert client.post(f'/api/ingestion/sources/{src_id}/extract').status_code == 202

    def _clean_ocr(attachments, *, max_package_render_pixels, on_page_result, cancel_check):
        return {
            'ok': True, 'cancelled': False, 'timed_out': False, 'weights_available': True,
            'pages': [{
                'attachment_id': a1, 'page_no': 1, 'status': 'ok', 'orig_width': 80, 'orig_height': 80,
                'rec_items': [{'text': '2026-11-20 10:00:00-05:00 BUY DEMO 10 @ 10 fee 0.50 USD', 'confidence': 0.99, 'polygon': [[0, 0], [80, 0], [80, 20], [0, 20]]}],
                'unread_boxes': [],
            }],
            'failed_pages': [],
        }

    assert ocr_slot.run_one_extraction_job(private_dir=priv, source_id_filter=src_id, ocr_exec_fn=_clean_ocr) is True
    rev_ok = client.put(f'/api/ingestion/sources/{src_id}/review', json={'selected_account_id': usd_acct_id, 'selected_mode': 'record_only'}).json()
    assert rev_ok['hard_blocks'] == []
    old_vno = rev_ok['latest_version_no']
    old_digest = rev_ok['preview_digest']

    # Start gen-3 re-extraction and cancel it -> old gen-2 MUST be blocked on BOTH /review and /commit (409)!
    assert client.post(f'/api/ingestion/sources/{src_id}/extract').status_code == 202
    assert client.post(f'/api/ingestion/sources/{src_id}/extract/cancel').status_code == 200
    assert client.put(f'/api/ingestion/sources/{src_id}/review', json={'selected_account_id': usd_acct_id, 'selected_mode': 'record_only'}).status_code == 409
    assert client.post(
        f'/api/ingestion/sources/{src_id}/commit',
        json={'version_no': old_vno, 'preview_digest': old_digest, 'idempotency_key': 'stale-gen-cancel', 'mode': 'record_only', 'account_id': usd_acct_id},
    ).status_code == 409

    # Start gen-4 re-extraction and let it FAIL -> old gen-2 MUST ALSO be blocked on BOTH /review and /commit (409)!
    assert client.post(f'/api/ingestion/sources/{src_id}/extract').status_code == 202
    assert ocr_slot.run_one_extraction_job(
        private_dir=priv,
        source_id_filter=src_id,
        ocr_exec_fn=lambda *a, **kw: {'ok': False, 'cancelled': False, 'timed_out': False, 'error_code': 'ocr_crash', 'error_message': 'boom', 'pages': [], 'failed_pages': []},
    ) is True
    assert client.put(f'/api/ingestion/sources/{src_id}/review', json={'selected_account_id': usd_acct_id, 'selected_mode': 'record_only'}).status_code == 409
    assert client.post(
        f'/api/ingestion/sources/{src_id}/commit',
        json={'version_no': old_vno, 'preview_digest': old_digest, 'idempotency_key': 'stale-gen-fail', 'mode': 'record_only', 'account_id': usd_acct_id},
    ).status_code == 409


def test_m2_positions_header_not_parsed_as_symbol_s():
    """Item 4: standalone 'Positions' / 'Holdings' header lines must NEVER parse as symbol 'S'."""
    parsed = ocr_parser.parse_ocr_pages_to_candidates([
        {
            'attachment_id': 'att_pos_hdr',
            'page_no': 1,
            'status': 'ok',
            'rec_items': [
                {'text': 'Positions', 'confidence': 0.99, 'polygon': [[10, 10], [120, 10], [120, 30], [10, 30]]},
                {'text': 'Holdings', 'confidence': 0.99, 'polygon': [[10, 40], [120, 40], [120, 60], [10, 60]]},
                {'text': '持仓明细', 'confidence': 0.99, 'polygon': [[10, 70], [120, 70], [120, 90], [10, 90]]},
                {'text': '持仓 AAPL 数量 10 股 市值 2250 USD 2026-11-20T16:00:00+08:00', 'confidence': 0.99, 'polygon': [[10, 110], [420, 110], [420, 132], [10, 132]]},
            ],
            'unread_boxes': [],
        }
    ])
    assert not any(r.get('symbol') == 'S' for r in parsed['rows']), parsed['rows']
    assert len(parsed['rows']) == 1
    assert parsed['rows'][0]['symbol'] == 'AAPL'
    assert parsed['rows'][0]['kind'] == 'HOLDING_SNAPSHOT'

    # Long currency codes (USDT / USDC) must NOT be truncated to USD
    parsed_crypto = ocr_parser.parse_ocr_pages_to_candidates([
        {
            'attachment_id': 'att_ccy_long',
            'page_no': 1,
            'status': 'ok',
            'rec_items': [
                {'text': '2026-11-20 10:00:00+00:00 BUY SOL 10 @ 150 fee 1.5 USDT', 'confidence': 0.99, 'polygon': [[10, 10], [420, 10], [420, 30], [10, 30]]},
                {'text': '持仓 ETH 数量 2 股 市值 6000 USDC 2026-11-20T16:00:00+00:00', 'confidence': 0.99, 'polygon': [[10, 40], [420, 40], [420, 60], [10, 60]]},
            ],
            'unread_boxes': [],
        }
    ])
    assert parsed_crypto['rows'][0]['trade_currency'] == 'USDT'
    assert parsed_crypto['rows'][1]['trade_currency'] == 'USDC'


def test_m2_hybrid_pdf_with_long_header_and_embedded_image_not_skipped(tmp_path):
    """Hybrid PDF page with >=40-char text header AND embedded raster image MUST NOT skip bitmap OCR."""
    import pypdfium2 as pdfium
    from PIL import ImageDraw, ImageFont
    from services.ocr import worker as ocr_worker

    # Build a crisp raster screenshot containing a trade line
    img = Image.new('RGB', (900, 120), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype('arial.ttf', 26)
    except Exception:
        font = ImageFont.load_default()
    draw.text((20, 40), '2026-11-20 10:00:00-05:00 BUY DEMO 100 @ 12.34 USD', fill=(0, 0, 0), font=font)
    img_buf = io.BytesIO()
    img.save(img_buf, format='JPEG', quality=95)
    jpeg_bytes = img_buf.getvalue()

    # Construct a minimal valid 1-page hybrid PDF: >=40-char text header + embedded JPEG image XObject (/Im0 Do)
    header_txt = 'Brokerage Monthly Statement Header - Account Summary Page 1 of 1'
    content_stream = f'BT /F1 12 Tf 40 740 Td ({header_txt}) Tj ET\nq 520 0 0 70 40 620 cm /Im0 Do Q\n'.encode('ascii')
    objs: list[bytes] = [
        b'1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n',
        b'2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n',
        b'3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> /XObject << /Im0 5 0 R >> >> /Contents 6 0 R >>\nendobj\n',
        b'4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n',
        (
            f'5 0 obj\n<< /Type /XObject /Subtype /Image /Width 900 /Height 120 /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length {len(jpeg_bytes)} >>\nstream\n'.encode('ascii')
            + jpeg_bytes
            + b'\nendstream\nendobj\n'
        ),
        (
            f'6 0 obj\n<< /Length {len(content_stream)} >>\nstream\n'.encode('ascii')
            + content_stream
            + b'endstream\nendobj\n'
        ),
    ]
    pdf_out = bytearray(b'%PDF-1.4\n')
    offsets = [0]
    for o in objs:
        offsets.append(len(pdf_out))
        pdf_out.extend(o)
    xref_pos = len(pdf_out)
    pdf_out.extend(f'xref\n0 {len(objs) + 1}\n0000000000 65535 f \n'.encode('ascii'))
    for off in offsets[1:]:
        pdf_out.extend(f'{off:010d} 00000 n \n'.encode('ascii'))
    pdf_out.extend(f'trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n'.encode('ascii'))

    pdf_path = tmp_path / 'hybrid_header_scan.pdf'
    pdf_path.write_bytes(bytes(pdf_out))

    # Verify pypdfium2 sees BOTH >=40-char text layer AND embedded image object
    doc = pdfium.PdfDocument(str(pdf_path))
    try:
        pg = doc[0]
        try:
            tp = pg.get_textpage()
            try:
                assert len((tp.get_text_range() or '').strip()) >= 40
            finally:
                tp.close()
            assert ocr_worker._pdf_page_has_image_objects(pg, pdfium) is True
        finally:
            pg.close()
    finally:
        doc.close()

    # Run real CPU OCR subprocess -> MUST NOT skip as pdf_text_layer; MUST run OCR as pdf_hybrid_ocr!
    res = ocr_runner.run_ocr_extraction_subprocess(
        [{'attachment_id': 'att_hybrid_1', 'path': str(pdf_path)}],
        timeout_sec=90.0,
    )
    assert res['ok'] is True, res
    assert len(res['pages']) == 1
    p0 = res['pages'][0]
    assert p0['mode'] == 'pdf_hybrid_ocr'
    assert p0.get('has_embedded_images') is True
    all_text = ' '.join(str(r.get('text') or '') for r in (p0.get('rec_items') or []))
    assert 'DEMO' in all_text.upper()


def test_m2_exclusive_hardlink_no_overwrite_concurrent_collision_and_rollback(tmp_path):
    """Exclusive os.link placement never overwrites concurrent files, reuses identical content without
    registering rollback unlink, and rejects differing content."""
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import ExitStack
    from app.ingestion.committer import CommitConflictError
    from app.ingestion.packages import _write_verified_file_atomic
    from app.ingestion.snapshot_commit import _archive_file_no_overwrite

    src_dir = tmp_path / 'src'
    dst_dir = tmp_path / 'dst'
    src_dir.mkdir()
    dst_dir.mkdir()

    blob_a = b'identical-voucher-bytes-v1'
    sha_a = hashlib.sha256(blob_a).hexdigest()
    src_a = src_dir / 'a.png'
    src_a.write_bytes(blob_a)

    # 1) Concurrent same-content writes via _write_verified_file_atomic -> all succeed cleanly, no temp leftovers
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(_write_verified_file_atomic, dst_dir, 'same_att.png', blob_a, sha_a) for _ in range(4)]
        paths = [f.result() for f in futs]
    assert all(p == dst_dir / 'same_att.png' for p in paths)
    assert (dst_dir / 'same_att.png').read_bytes() == blob_a
    assert not list(dst_dir.glob('.tmp_*'))

    # 2) Pre-existing identical file in uploads -> _archive_file_no_overwrite reuses it AND rollback MUST NOT delete it!
    arc_dir = tmp_path / 'uploads'
    arc_dir.mkdir()
    pre = arc_dir / 'k1.png'
    pre.write_bytes(blob_a)
    with ExitStack() as rb:
        _archive_file_no_overwrite(src_a, arc_dir, 'k1.png', len(blob_a), sha_a, rb)
    # ExitStack exited (simulating rollback) -> pre-existing file MUST still exist!
    assert pre.is_file() and pre.read_bytes() == blob_a

    # 3) Different-content collision -> MUST raise CommitConflictError and leave original file untouched!
    blob_b = b'different-conflicting-bytes-v2'
    sha_b = hashlib.sha256(blob_b).hexdigest()
    src_b = src_dir / 'b.png'
    src_b.write_bytes(blob_b)
    with pytest.raises(CommitConflictError):
        with ExitStack() as rb:
            _archive_file_no_overwrite(src_b, arc_dir, 'k1.png', len(blob_b), sha_b, rb)
    assert pre.is_file() and pre.read_bytes() == blob_a


def test_m2_snapshot_retract_recomputes_live_event_conflict_appeared_and_disappeared(m2_env):
    """Retracting a manual_snapshot recomputes live Event holdings under lock:
    - Case A: live Event disappears -> restored prior snapshot clears source_choice to None.
    - Case B: new live Event appears while prior snapshot had no source_choice -> retract blocked (409)."""
    from app.manual_holdings import latest_snapshots

    client, owner, priv = m2_env
    with db.Session.begin() as s:
        acct_a = str(uuid4())
        acct_b = str(uuid4())
        s.add(db.Account(id=acct_a, owner_id=owner, name='ConflictVanish USD', platform='IBKR', currency='USD'))
        s.add(db.Account(id=acct_b, owner_id=owner, name='ConflictAppear USD', platform='IBKR', currency='USD'))
        # Case A setup: active Event BUY AAPL + prior manual snapshot with source_choice='manual'
        bat_a = db.Batch(id=str(uuid4()), owner_id=owner, account_id=acct_a, filename='a.csv', sha256='1' * 64, storage_key='a.csv', status='committed', version=2, payload={})
        s.add(bat_a)
        s.flush()
        s.add(db.Event(
            id=str(uuid4()), owner_id=owner, account_id=acct_a, batch_id=bat_a.id, source_id='ev_a_open',
            occurred_at=datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc),
            kind='OPENING', symbol='USD', currency='USD', quantity=Decimal('5000'), price=Decimal('1'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={},
        ))
        ev_a_id = str(uuid4())
        s.add(db.Event(
            id=ev_a_id, owner_id=owner, account_id=acct_a, batch_id=bat_a.id, source_id='ev_a_1',
            occurred_at=datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc),
            kind='BUY', symbol='AAPL', currency='USD', quantity=Decimal('10'), price=Decimal('100'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={},
        ))
        s.add(db.ManualSnapshot(
            owner_id=owner, account_id=acct_a, symbol='AAPL', value=Decimal('1000'), profit=None,
            profit_kind='unspecified', cost=None, quantity=Decimal('10'), asset_type='stock',
            market='US', market_symbol='AAPL', note='prior_a', as_of=datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc),
            source_choice='manual', archived=False,
        ))
        # Case B setup: NO Event yet + prior manual snapshot with source_choice=None
        s.add(db.ManualSnapshot(
            owner_id=owner, account_id=acct_b, symbol='MSFT', value=Decimal('2000'), profit=None,
            profit_kind='unspecified', cost=None, quantity=Decimal('5'), asset_type='stock',
            market='US', market_symbol='MSFT', note='prior_b', as_of=datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc),
            source_choice=None, archived=False,
        ))

    def _commit_snap_pkg(acct_id: str, sym: str, val: str, idem: str, color: tuple[int, int, int]) -> str:
        pkg = client.post('/api/ingestion/packages', json={'title': f'Snap {sym}', 'currency_hint': 'USD'}).json()
        sid = pkg['id']
        aid = client.post(f'/api/ingestion/sources/{sid}/attachments', files={'file': (f'{sym}.png', _make_png_bytes(60, 60, color), 'image/png')}).json()['attachment']['id']
        assert client.post(f'/api/ingestion/sources/{sid}/extract').status_code == 202
        assert ocr_slot.run_one_extraction_job(
            private_dir=priv, source_id_filter=sid,
            ocr_exec_fn=lambda *a, **kw: {
                'ok': True, 'cancelled': False, 'timed_out': False, 'weights_available': True,
                'pages': [{
                    'attachment_id': aid, 'page_no': 1, 'status': 'ok', 'orig_width': 60, 'orig_height': 60,
                    'rec_items': [{'text': f'持仓 {sym} 数量 10 股 市值 {val} USD 2026-11-20T16:00:00+00:00', 'confidence': 0.99, 'polygon': [[0, 0], [60, 0], [60, 20], [0, 20]]}],
                    'unread_boxes': [],
                }],
                'failed_pages': [],
            },
        ) is True
        rv = client.put(f'/api/ingestion/sources/{sid}/review', json={'selected_account_id': acct_id, 'selected_mode': 'manual_snapshot', 'snapshot_currency': 'USD', 'excluded_row_indices': []}).json()
        cm = client.post(f'/api/ingestion/sources/{sid}/commit', json={'version_no': rv['latest_version_no'], 'preview_digest': rv['preview_digest'], 'idempotency_key': idem, 'mode': 'manual_snapshot', 'account_id': acct_id, 'snapshot_currency': 'USD', 'excluded_row_indices': []})
        assert cm.status_code == 200, cm.text
        return cm.json()['commit_group_id']

    grp_a = _commit_snap_pkg(acct_a, 'AAPL', '1200', 'retract-ev-vanish-1', (180, 180, 180))
    grp_b = _commit_snap_pkg(acct_b, 'MSFT', '2200', 'retract-ev-appear-1', (190, 190, 190))

    # Case A: deactivate Event on acct_a -> live conflict vanished -> retract MUST clear source_choice to None!
    with db.Session.begin() as s:
        ev = s.get(db.Event, ev_a_id)
        ev.active = 0
    ret_a = client.post(f'/api/ingestion/commit-groups/{grp_a}/retract')
    assert ret_a.status_code == 200, ret_a.text
    tok = db.request_owner.set(owner)
    try:
        with db.Session() as s:
            latest_a = latest_snapshots(s).get((acct_a, 'AAPL'))
            assert latest_a is not None
            assert latest_a.value == Decimal('1000')
            assert latest_a.source_choice is None
    finally:
        db.request_owner.reset(tok)

    # Case B: insert NEW active Event BUY MSFT on acct_b -> new conflict appeared & prior had no source_choice -> 409!
    with db.Session.begin() as s:
        bat_b = db.Batch(id=str(uuid4()), owner_id=owner, account_id=acct_b, filename='b.csv', sha256='2' * 64, storage_key='b.csv', status='committed', version=2, payload={})
        s.add(bat_b)
        s.flush()
        s.add(db.Event(
            id=str(uuid4()), owner_id=owner, account_id=acct_b, batch_id=bat_b.id, source_id='ev_b_open',
            occurred_at=datetime(2026, 11, 21, 9, 0, tzinfo=timezone.utc),
            kind='OPENING', symbol='USD', currency='USD', quantity=Decimal('5000'), price=Decimal('1'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={},
        ))
        s.add(db.Event(
            id=str(uuid4()), owner_id=owner, account_id=acct_b, batch_id=bat_b.id, source_id='ev_b_1',
            occurred_at=datetime(2026, 11, 21, 10, 0, tzinfo=timezone.utc),
            kind='BUY', symbol='MSFT', currency='USD', quantity=Decimal('5'), price=Decimal('400'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={},
        ))
    ret_b = client.post(f'/api/ingestion/commit-groups/{grp_b}/retract')
    assert ret_b.status_code == 409


def test_m2_overlap_resolve_immutable_new_version_and_terminal_409(m2_env):
    """Overlap resolution must clone into a NEW ImportParseVersion (old pv & rows untouched)
    and reject committed / retracted / cancelled sources with 409 without mutating status."""
    from app.ingestion.models import ImportSourceRow

    client, owner, priv = m2_env
    with db.Session.begin() as s:
        usd_acct_id = str(uuid4())
        s.add(db.Account(id=usd_acct_id, owner_id=owner, name='OvImm USD', platform='IBKR', currency='USD'))

    pkg = client.post('/api/ingestion/packages', json={'title': 'Overlap Immutable Pkg', 'currency_hint': 'USD'}).json()
    src_id = pkg['id']
    a1 = client.post(f'/api/ingestion/sources/{src_id}/attachments', files={'file': ('ov1.png', _make_png_bytes(80, 80, (11, 22, 33)), 'image/png')}).json()['attachment']['id']
    a2 = client.post(f'/api/ingestion/sources/{src_id}/attachments', files={'file': ('ov2.png', _make_png_bytes(80, 80, (44, 55, 66)), 'image/png')}).json()['attachment']['id']
    assert client.post(f'/api/ingestion/sources/{src_id}/extract').status_code == 202

    assert ocr_slot.run_one_extraction_job(
        private_dir=priv,
        source_id_filter=src_id,
        ocr_exec_fn=lambda *a, **kw: {
            'ok': True, 'cancelled': False, 'timed_out': False, 'weights_available': True,
            'pages': [
                {
                    'attachment_id': a1, 'page_no': 1, 'status': 'ok', 'orig_width': 80, 'orig_height': 80,
                    'rec_items': [{'text': '2026-11-20 10:00:00-05:00 BUY DEMO 10 @ 10.00 fee 0.50 USD', 'confidence': 0.99, 'polygon': [[0, 0], [80, 0], [80, 20], [0, 20]]}],
                    'unread_boxes': [],
                },
                {
                    'attachment_id': a2, 'page_no': 1, 'status': 'ok', 'orig_width': 80, 'orig_height': 80,
                    'rec_items': [{'text': '2026-11-20 10:00:00-05:00 BUY DEMO 10 @ 10.00 fee 0.50 USD', 'confidence': 0.99, 'polygon': [[0, 0], [80, 0], [80, 20], [0, 20]]}],
                    'unread_boxes': [],
                },
            ],
            'failed_pages': [],
        },
    ) is True

    det1 = client.get(f'/api/ingestion/sources/{src_id}').json()
    assert det1['latest_version_no'] == 1
    cand_id = det1['overlap_candidates'][0]['id']

    # Resolve overlap -> MUST create version_no=2 while version_no=1 & its rows remain 100% immutable!
    r_res = client.post(f'/api/ingestion/sources/{src_id}/overlaps/resolve', json={'candidate_id': cand_id, 'resolution': 'same_row'})
    assert r_res.status_code == 200, r_res.text
    assert r_res.json()['version_no'] == 2

    with db.Session() as s:
        pv1 = s.query(ImportParseVersion).filter_by(source_id=src_id, version_no=1).one()
        pv2 = s.query(ImportParseVersion).filter_by(source_id=src_id, version_no=2).one()
        assert pv1.metadata_summary['overlap_candidates'][0]['resolution'] == 'pending'
        assert pv2.metadata_summary['overlap_candidates'][0]['resolution'] == 'same_row'
        r1_rows = s.query(ImportSourceRow).filter_by(parse_version_id=pv1.id).order_by(ImportSourceRow.row_index).all()
        r2_rows = s.query(ImportSourceRow).filter_by(parse_version_id=pv2.id).order_by(ImportSourceRow.row_index).all()
        assert r1_rows[1].included is True and r1_rows[1].role == 'trade'
        assert r2_rows[1].included is False and r2_rows[1].role == 'excluded'

    # Review & commit -> then /overlaps/resolve on COMMITTED source MUST return 409 & keep status='committed'!
    rv = client.put(f'/api/ingestion/sources/{src_id}/review', json={'selected_account_id': usd_acct_id, 'selected_mode': 'record_only'}).json()
    cm = client.post(
        f'/api/ingestion/sources/{src_id}/commit',
        json={'version_no': rv['latest_version_no'], 'preview_digest': rv['preview_digest'], 'idempotency_key': 'ov-imm-commit', 'mode': 'record_only', 'account_id': usd_acct_id},
    )
    assert cm.status_code == 200, cm.text
    grp_id = cm.json()['commit_group_id']

    r_comm = client.post(f'/api/ingestion/sources/{src_id}/overlaps/resolve', json={'candidate_id': cand_id, 'resolution': 'two_trades'})
    assert r_comm.status_code == 409
    assert client.get(f'/api/ingestion/sources/{src_id}').json()['status'] == 'committed'

    # Retract -> /overlaps/resolve on RETRACTED source MUST return 409 & keep status='retracted'!
    assert client.post(f'/api/ingestion/commit-groups/{grp_id}/retract').status_code == 200
    r_ret = client.post(f'/api/ingestion/sources/{src_id}/overlaps/resolve', json={'candidate_id': cand_id, 'resolution': 'two_trades'})
    assert r_ret.status_code == 409
    assert client.get(f'/api/ingestion/sources/{src_id}').json()['status'] == 'retracted'

    # Cancelled source -> /overlaps/resolve MUST return 409 & keep status='cancelled'!
    pkg2 = client.post('/api/ingestion/packages', json={'title': 'Overlap Cancel Pkg', 'currency_hint': 'USD'}).json()
    sid2 = pkg2['id']
    assert client.post(f'/api/ingestion/sources/{sid2}/cancel').status_code == 200
    r_can = client.post(f'/api/ingestion/sources/{sid2}/overlaps/resolve', json={'candidate_id': cand_id, 'resolution': 'two_trades'})
    assert r_can.status_code == 409
    assert client.get(f'/api/ingestion/sources/{sid2}').json()['status'] == 'cancelled'
