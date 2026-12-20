"""Strictly read-only batch timestamp audit tool (B0).

Inspects original voucher files (read-only), `import_batches`, `events`, and
`settings` (`pos_actions:*`) inside a PostgreSQL `REPEATABLE READ READ ONLY`
transaction.

Ground-truth rules:
- When the original voucher file exists and its SHA-256 matches `import_batches.sha256`,
  re-parses the original file and uses strictly the re-parsed row's `evidence`
  (`raw_occurred_at`, `has_explicit_tz`, `raw_local_dt`) as origin truth — NEVER
  polluted by normalized `occurred_at` stored in the DB.
- Computes `expected_utc` and `expected_attribution_date` (Beijing) from original file
  truth (plus confirmed batch/file IANA/offset TZ for naive timestamps only).
- Compares `expected_utc` vs actual persisted `events` / `pos_actions` UTC (`utc_diff_seconds`),
  catching BOTH same-day offsets (e.g. 8h shift on the same date) AND cross-day errors,
  distinguishing legitimate cross-timezone day roll (`ok_cross_day`) from wrong accounting
  (`mismatch_same_day` / `mismatch_cross_day`).
- Never substitutes `batch.created_at` or candidate `payload.rows[].occurred_at` for missing
  committed DB rows; marks them `unverifiable` with `evidence_sufficient=False`.
- Never writes to the database or modifies uploaded files. Does NOT print raw client PII.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
API_DIR = ROOT / 'services' / 'api'
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from sqlalchemy import create_engine, text  # noqa: E402

from app.adapters import parse_file  # noqa: E402
from app.statement_detector import (  # noqa: E402
    BJ_TZ,
    _extract_date_prefix,
    has_explicit_tz_marker,
    infer_row_tz_state,
    resolve_naive_local_dt_in_tz,
)


def _sha256_file(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        h = hashlib.sha256()
        with path.open('rb') as f:
            for chunk in iter(lambda: f.read(65536), b''):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _parse_dt_utc(ts: Any) -> datetime | None:
    if ts is None:
        return None
    if isinstance(ts, datetime):
        return ts.astimezone(timezone.utc) if ts.tzinfo is not None else None
    if isinstance(ts, str) and ts.strip():
        s = ts.strip()
        if not has_explicit_tz_marker(s):
            return None
        try:
            dt = datetime.fromisoformat(s.replace('Z', '+00:00').replace('z', '+00:00'))
            return dt.astimezone(timezone.utc) if dt.tzinfo is not None else None
        except ValueError:
            return None
    return None


def _fmt_bj_and_utc(ts: Any) -> tuple[datetime | None, str | None, str | None, str | None]:
    utc_dt = _parse_dt_utc(ts)
    if utc_dt is None:
        return None, None, None, None
    bj_dt = utc_dt.astimezone(BJ_TZ)
    return utc_dt, utc_dt.isoformat(), bj_dt.strftime('%Y-%m-%d %H:%M:%S +08:00'), bj_dt.strftime('%Y-%m-%d')


def _safe_parse_file_evidence(path: Path, currency: str, platform: str | None) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Read-only re-parse returning `(source_id -> {raw_occurred_at, has_explicit_tz, raw_local_dt}, file_meta)`."""
    out: dict[str, dict[str, Any]] = {}
    meta: dict[str, Any] = {}
    try:
        parsed = parse_file(path, currency, platform=platform)
    except Exception:
        return out, meta
    meta = {
        'timezone_confirmed': bool(parsed.get('timezone_confirmed')),
        'timezone_iana': parsed.get('timezone_iana'),
        'timezone_offset': parsed.get('timezone_offset'),
        'parser': (parsed.get('statement_summary') or {}).get('parser'),
    }
    for r in parsed.get('rows') or []:
        if not isinstance(r, dict):
            continue
        sid = str(r.get('source_id') or '').strip()
        if not sid:
            continue
        ev = r.get('evidence') if isinstance(r.get('evidence'), dict) else {}
        raw_oa, has_exp, raw_local = infer_row_tz_state(r, ev)
        out[sid] = {
            'raw_occurred_at': raw_oa or None,
            'has_explicit_tz': has_exp,
            'raw_local_dt': None if has_exp else raw_local,
            'parsed_occurred_at': r.get('occurred_at'),
        }
    return out, meta


def _determine_impact_scope(
    batch_status: str,
    commit_mode: str,
    active_events: int,
    active_actions: int,
) -> str:
    if active_events > 0 and active_actions > 0:
        return 'mixed_ledger_and_record_only'
    if active_events > 0:
        return 'ledger_cash_and_positions'
    if active_actions > 0:
        return 'record_only_trades'
    if batch_status == 'retracted':
        return 'retracted_no_active_impact'
    if batch_status == 'committed':
        return 'committed_no_active_rows'
    return 'review_only_no_impact'


def audit_batches(
    *,
    db_url: str,
    uploads_dir: Path,
    batch_id: str | None = None,
    read_source_files: bool = True,
) -> dict[str, Any]:
    """Run a strictly read-only audit and return a structured JSON-serializable report."""
    engine = create_engine(db_url, pool_pre_ping=True)
    batches_out: list[dict[str, Any]] = []
    rows_total = 0
    insufficient_total = 0
    cross_day_total = 0
    mismatch_total = 0

    try:
        with engine.connect() as conn:
            conn.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY'))
            ro = conn.execute(text('SHOW transaction_read_only')).scalar()
            if str(ro).lower() != 'on':
                raise RuntimeError('Database transaction did not enter READ ONLY mode!')

            acct_map = {
                str(r['id']): {'platform': r['platform'], 'currency': r['currency']}
                for r in conn.execute(text('SELECT id, platform, currency FROM accounts')).mappings()
            }

            if batch_id:
                b_rows = list(conn.execute(
                    text(
                        'SELECT id, owner_id, account_id, filename, sha256, storage_key, status, version, payload, created_at '
                        'FROM import_batches WHERE id = :bid ORDER BY created_at ASC'
                    ),
                    {'bid': batch_id},
                ).mappings())
            else:
                b_rows = list(conn.execute(
                    text(
                        'SELECT id, owner_id, account_id, filename, sha256, storage_key, status, version, payload, created_at '
                        'FROM import_batches ORDER BY created_at ASC'
                    )
                ).mappings())

            # Load ledger events grouped by batch_id
            events_by_batch: dict[str, dict[str, dict[str, Any]]] = {}
            ev_sql = (
                'SELECT batch_id, source_id, occurred_at, kind, symbol, active, evidence FROM events'
                + (' WHERE batch_id = :bid' if batch_id else '')
            )
            ev_params = {'bid': batch_id} if batch_id else {}
            for er in conn.execute(text(ev_sql), ev_params).mappings():
                events_by_batch.setdefault(str(er['batch_id']), {})[str(er['source_id'])] = dict(er)

            # Load pos_actions across all owners from settings
            actions_by_batch: dict[str, dict[str, dict[str, Any]]] = {}
            for sr in conn.execute(
                text("SELECT key, value FROM settings WHERE key LIKE 'pos_actions:%'")
            ).mappings():
                val = sr['value']
                items = val if isinstance(val, list) else (val.get('items', []) if isinstance(val, dict) else [])
                for act in items:
                    if not isinstance(act, dict):
                        continue
                    sbid = str(act.get('source_batch_id') or '')
                    ext = str(act.get('external_ref') or '')
                    if sbid and (not batch_id or sbid == batch_id) and ext:
                        actions_by_batch.setdefault(sbid, {})[ext] = act

            for b in b_rows:
                bid = str(b['id'])
                b_status = str(b['status'])
                payload = b['payload'] if isinstance(b['payload'], dict) else {}
                acct = acct_map.get(str(b['account_id']), {'platform': None, 'currency': 'USD'})
                commit_mode = str(payload.get('commit_mode') or '')
                ev_map = events_by_batch.get(bid, {})
                act_map = actions_by_batch.get(bid, {})
                src_path = uploads_dir / str(b['storage_key'] or '')
                src_present = False
                src_sha_match: bool | None = None
                file_ev_map: dict[str, dict[str, Any]] = {}
                file_meta: dict[str, Any] = {}

                # Refuse path escapes/symlinks during read-only inspection
                try:
                    base_res = uploads_dir.resolve()
                    if src_path.is_file() and not src_path.is_symlink():
                        src_path.resolve().relative_to(base_res)
                        src_present = True
                        actual_sha = _sha256_file(src_path)
                        src_sha_match = (actual_sha == b['sha256']) if actual_sha else None
                        if read_source_files and src_sha_match:
                            file_ev_map, file_meta = _safe_parse_file_evidence(
                                src_path,
                                str(acct.get('currency') or 'USD'),
                                acct.get('platform'),
                            )
                except (OSError, ValueError):
                    src_present = False

                active_ev_cnt = sum(1 for e in ev_map.values() if int(e.get('active') or 0) == 1)
                active_act_cnt = sum(1 for a in act_map.values() if not a.get('reverted'))
                batch_scope = _determine_impact_scope(b_status, commit_mode, active_ev_cnt, active_act_cnt)

                batch_tz_spec = None
                if payload.get('timezone_confirmed'):
                    batch_tz_spec = payload.get('timezone_iana') or payload.get('timezone_offset')
                if not batch_tz_spec and file_meta.get('timezone_confirmed'):
                    batch_tz_spec = file_meta.get('timezone_iana') or file_meta.get('timezone_offset')

                batch_rows_out: list[dict[str, Any]] = []
                p_rows = payload.get('rows') or []
                for pr in p_rows:
                    if not isinstance(pr, dict):
                        continue
                    sid = str(pr.get('source_id') or '')
                    ev_row = ev_map.get(sid)
                    act_row = act_map.get(sid)
                    row_ev = pr.get('evidence') if isinstance(pr.get('evidence'), dict) else {}
                    db_ev = ev_row['evidence'] if (ev_row and isinstance(ev_row.get('evidence'), dict)) else {}
                    stored_ev = {**row_ev, **db_ev}
                    file_ev = file_ev_map.get(sid)

                    notes: list[str] = []
                    evidence_sufficient = True

                    if not src_present:
                        evidence_sufficient = False
                        notes.append('原始凭证文件缺失，无法复核原文')
                    elif src_sha_match is False:
                        evidence_sufficient = False
                        notes.append('原始凭证 SHA-256 与入库记录不一致')

                    # Ground truth: strictly prefer re-parsed hash-verified original file evidence!
                    if file_ev is not None:
                        raw_oa = file_ev['raw_occurred_at']
                        has_exp: bool | None = bool(file_ev['has_explicit_tz'])
                        raw_local = file_ev['raw_local_dt']
                        truth_source = 'source_file'
                    else:
                        if read_source_files and src_present and src_sha_match:
                            notes.append('原文件重解析未匹配到该 source_id，回退使用入库 evidence')
                            evidence_sufficient = False
                        raw_oa, inferred_exp, raw_local = infer_row_tz_state(pr, stored_ev)
                        has_exp = inferred_exp if ('has_explicit_tz' in stored_ev or stored_ev.get('raw_occurred_at') or stored_ev.get('raw_local_dt')) else None
                        truth_source = 'stored_evidence'
                        if 'has_explicit_tz' not in stored_ev:
                            evidence_sufficient = False
                            notes.append('历史记录缺少 evidence.has_explicit_tz 标记')

                    # Expected UTC strictly from origin truth (NEVER from normalized DB occurred_at!)
                    exp_dt: datetime | None = None
                    exp_utc_iso: str | None = None
                    exp_bj_time: str | None = None
                    exp_attr_date: str | None = None
                    if has_exp is True and raw_oa and has_explicit_tz_marker(raw_oa):
                        exp_dt, exp_utc_iso, exp_bj_time, exp_attr_date = _fmt_bj_and_utc(raw_oa)
                    elif has_exp is False and raw_local:
                        if batch_tz_spec:
                            resolved_iso, dst_err = resolve_naive_local_dt_in_tz(raw_local, str(batch_tz_spec))
                            if dst_err:
                                evidence_sufficient = False
                                notes.append(f'夏令时边界问题（{batch_tz_spec}）：{dst_err}')
                            elif resolved_iso:
                                exp_dt, exp_utc_iso, exp_bj_time, exp_attr_date = _fmt_bj_and_utc(resolved_iso)
                        else:
                            evidence_sufficient = False
                            notes.append('无显式时区且批次无已确认可信时区，无法计算预期 UTC')
                    else:
                        evidence_sufficient = False
                        notes.append('缺乏可信原始时间证据，无法计算预期 UTC')

                    # Actual persisted UTC strictly from `events` / `pos_actions` (NEVER substitute batch.created_at!)
                    has_persisted_row = (ev_row is not None) or (act_row is not None)
                    if ev_row is not None:
                        actual_raw = ev_row['occurred_at']
                        actual_source = 'events'
                    elif act_row is not None:
                        actual_raw = act_row.get('occurred_at')
                        actual_source = 'pos_actions'
                    else:
                        actual_raw = None
                        actual_source = 'none'

                    act_dt, act_utc_iso, act_bj_time, act_attr_date = _fmt_bj_and_utc(actual_raw) if actual_raw is not None else (None, None, None, None)

                    if ev_row is not None and int(ev_row.get('active') or 0) == 1:
                        row_scope = 'ledger_cash_and_positions'
                    elif act_row is not None and not act_row.get('reverted'):
                        row_scope = 'record_only_trades'
                    elif (ev_row is not None and int(ev_row.get('active') or 0) == 0) or (act_row is not None and act_row.get('reverted')):
                        row_scope = 'retracted_no_active_impact'
                    else:
                        row_scope = 'review_only_no_impact'

                    if b_status == 'committed' and not has_persisted_row:
                        evidence_sufficient = False
                        notes.append('批次状态为 committed 但缺失 events/pos_actions 落库记录，无法核实')

                    if stored_ev.get('dst_issue'):
                        evidence_sufficient = False
                        notes.append(f'夏令时边界问题：{stored_ev.get("dst_issue")}')
                    if payload.get('requires_timezone_confirm') and not payload.get('timezone_confirmed'):
                        evidence_sufficient = False
                        notes.append('批次尚未确认原文件时区')

                    # Compare expected vs actual UTC (or candidate UTC strictly marked when not committed)
                    compare_dt = act_dt
                    compare_attr_date = act_attr_date
                    if not has_persisted_row and b_status != 'committed':
                        cand_dt, _c_u, _c_b, cand_attr = _fmt_bj_and_utc(pr.get('occurred_at'))
                        compare_dt = cand_dt
                        compare_attr_date = cand_attr

                    utc_diff_seconds: int | None = None
                    is_date_mismatch = False
                    if exp_dt is not None and compare_dt is not None:
                        utc_diff_seconds = int(round((compare_dt - exp_dt).total_seconds()))
                        is_date_mismatch = bool(exp_attr_date and compare_attr_date and exp_attr_date != compare_attr_date)

                    orig_date = _extract_date_prefix(raw_oa or raw_local)
                    eff_attr_date = act_attr_date or exp_attr_date
                    is_cross_day = bool(orig_date and eff_attr_date and orig_date != eff_attr_date)

                    if utc_diff_seconds is not None and utc_diff_seconds != 0:
                        verdict = 'mismatch_cross_day' if is_date_mismatch else 'mismatch_same_day'
                        mismatch_total += 1
                        evidence_sufficient = False
                        notes.append(
                            f'错账告警：预期 UTC {exp_utc_iso} vs 实际 UTC {act_utc_iso or pr.get("occurred_at")}（偏差 {utc_diff_seconds}s'
                            f'{"，归属日不一致" if is_date_mismatch else "，同日偏移"}）'
                        )
                    elif not evidence_sufficient or exp_dt is None or (b_status == 'committed' and act_dt is None):
                        verdict = 'unverifiable'
                    elif is_cross_day:
                        verdict = 'ok_cross_day'
                        notes.append(f'正常跨时区换日：原文日期 {orig_date} -> 北京归属日 {eff_attr_date}')
                    else:
                        verdict = 'ok'

                    rows_total += 1
                    if not evidence_sufficient:
                        insufficient_total += 1
                    if is_cross_day:
                        cross_day_total += 1

                    batch_rows_out.append({
                        'batch_id': bid,
                        'source_id': sid,
                        'symbol': str(pr.get('symbol') or (ev_row or {}).get('symbol') or (act_row or {}).get('symbol') or ''),
                        'kind': str(pr.get('kind') or (ev_row or {}).get('kind') or (act_row or {}).get('action_type') or ''),
                        'truth_source': truth_source,
                        'raw_occurred_at': raw_oa or None,
                        'has_explicit_tz': has_exp,
                        'expected_utc': exp_utc_iso,
                        'expected_bj_time': exp_bj_time,
                        'expected_attribution_date': exp_attr_date,
                        'actual_source': actual_source,
                        'stored_utc': act_utc_iso,
                        'bj_time': act_bj_time,
                        'attribution_date': act_attr_date,
                        'utc_diff_seconds': utc_diff_seconds,
                        'is_date_mismatch': is_date_mismatch,
                        'is_cross_day': is_cross_day,
                        'verdict': verdict,
                        'impact_scope': row_scope,
                        'evidence_sufficient': evidence_sufficient,
                        'note': '；'.join(notes) if notes else 'OK',
                    })

                batches_out.append({
                    'batch_id': bid,
                    'filename': str(b['filename']),
                    'platform': acct.get('platform'),
                    'currency': acct.get('currency'),
                    'status': b_status,
                    'commit_mode': commit_mode or None,
                    'source_file_present': src_present,
                    'source_sha256_match': src_sha_match,
                    'impact_scope': batch_scope,
                    'row_count': len(batch_rows_out),
                    'rows': batch_rows_out,
                })

            conn.rollback()
    finally:
        engine.dispose()

    return {
        'read_only_verified': True,
        'batch_count': len(batches_out),
        'row_count': rows_total,
        'insufficient_evidence_count': insufficient_total,
        'mismatch_count': mismatch_total,
        'cross_day_count': cross_day_total,
        'batches': batches_out,
    }


def main(argv: list[str] | None = None) -> int:
    from app.config import DATABASE_URL, PRIVATE

    parser = argparse.ArgumentParser(description='Read-only timestamp & impact audit for import batches.')
    parser.add_argument('--db-url', default=DATABASE_URL, help='PostgreSQL connection URL (read-only transaction enforced).')
    parser.add_argument('--uploads-dir', default=str(PRIVATE / 'uploads'), help='Path to private uploads directory.')
    parser.add_argument('--batch-id', default=None, help='Audit a single batch ID.')
    parser.add_argument('--no-parse-source', action='store_true', help='Skip re-parsing voucher files (still checks existence & SHA-256).')
    parser.add_argument('--format', choices=('table', 'json'), default='table', help='Stdout output format.')
    parser.add_argument('--out', default=None, help='Optional JSON report output file path.')
    args = parser.parse_args(argv)

    report = audit_batches(
        db_url=args.db_url,
        uploads_dir=Path(args.uploads_dir),
        batch_id=args.batch_id,
        read_source_files=not args.no_parse_source,
    )
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')

    if args.format == 'json':
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(
            f"READ_ONLY={report['read_only_verified']} | batches={report['batch_count']} | "
            f"rows={report['row_count']} | mismatches={report['mismatch_count']} | "
            f"cross_day={report['cross_day_count']} | insufficient={report['insufficient_evidence_count']}"
        )
        for b in report['batches']:
            print(
                f"\n[{b['batch_id']}] {b['filename']} | {b['platform']}/{b['currency']} | "
                f"status={b['status']} | scope={b['impact_scope']} | src_ok={b['source_file_present']}/{b['source_sha256_match']}"
            )
            for r in b['rows']:
                print(
                    f"  - {r['symbol']} {r['kind']} | [{r['verdict']}] | truth={r['truth_source']} "
                    f"raw={r['raw_occurred_at']} (exp_tz={r['has_explicit_tz']}) | "
                    f"exp_utc={r['expected_utc']} vs act_utc={r['stored_utc']} (diff={r['utc_diff_seconds']}s) | "
                    f"bj={r['bj_time']} attr={r['attribution_date']} "
                    f"{'[跨日]' if r['is_cross_day'] else ''} | scope={r['impact_scope']} | {r['note']}"
                )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
