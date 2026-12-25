"""Read-only system diagnostics & status snapshot (A2).

Uses canonical public APIs (`market_sessions.get_calendar_coverage_info`,
`live_quote_engine.get_engine_status`, `pnl_calendar.load_user_fund_proxies`,
`build_holding_view`) and supports any backup directory layout (`var/private/backups/*/manifest.json`).
"""
from __future__ import annotations

import json
from typing import Any

from sqlalchemy import func, select, text

from . import fx as fx_mod
from . import live_quote_engine as live_eng
from . import market_sessions
from . import pnl_calendar as cal
from .config import PRIVATE
from .db import Audit, Batch, Job, ResearchProfile, Setting, now, request_owner
from .import_jobs import QUOTE_ENGINE_LEASE_KEY
from .version import APP_VERSION

AUDIT_ACTION_LABELS: dict[str, str] = {
    'review': '核对修改',
    'commit': '确认入账',
    'commit_record_only': '仅记录交易明细',
    'retract': '撤销批次',
    'retry_batch': '重试解析',
    'delete_batch': '清理未入账批次',
    'quote': '手工估值价格',
    'confirm_holdings': '持仓一致性确认',
    'profile_bind': '资产档案绑定',
    'profile_rebind': '资产档案重绑',
    'profile_create': '创建资产档案',
    'profile_update': '更新资产档案',
    'profile_patch': '更新资产档案',
    'profile_preferences': '更新资产偏好',
    'profile_preference': '更新资产偏好',
    'backup_create': '创建本地备份',
    'v3_sync': '同步 v3 关系表快照',
    'position_action': '持仓交易操作',
    'fund_proxy': '联接基金代理设置',
    'calendar_supplement': '更新官方补充日历',
    'b3_read_switch': '切换 v3 读源开关',
}


def _read_latest_backup_summary() -> dict[str, Any]:
    backups_dir = PRIVATE / 'backups'
    if not backups_dir.exists():
        return {'available': False, 'count': 0, 'latest': None}
    # Support BOTH default `backup_*/manifest.json` AND custom layouts like `a0-*/manifest.json`!
    manifests = sorted(
        backups_dir.glob('*/manifest.json'),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not manifests:
        return {'available': False, 'count': 0, 'latest': None}
    latest_path = manifests[0]
    try:
        data = json.loads(latest_path.read_text(encoding='utf-8'))
        metrics = data.get('metrics') or {}
        db_info = data.get('database') or {}
        return {
            'available': True,
            'count': len(manifests),
            'latest': {
                'id': latest_path.parent.name,
                'app_version': data.get('app_version'),
                'created_at_bj': data.get('created_at_bj'),
                'alembic_revision': db_info.get('alembic_revision'),
                'total_bytes': metrics.get('total_bytes'),
                'file_count': metrics.get('file_count'),
                'has_manifest_sha256': (latest_path.parent / 'manifest.sha256').exists(),
            },
        }
    except Exception:
        return {'available': False, 'count': len(manifests), 'latest': None, 'error': '读取最新备份清单失败'}


def build_system_status(
    session,
    owner: str | None = None,
    *,
    holding_view: dict[str, Any] | None = None,
) -> dict[str, Any]:
    eff_owner = owner or request_owner.get() or 'legacy'
    cur_now = now()

    # 1. Database metadata (SAVEPOINT-guarded so missing alembic_version never aborts transaction!)
    db_size_bytes = 0
    alembic_rev = None
    try:
        with session.begin_nested():
            db_size_bytes = int(session.execute(text('SELECT pg_database_size(current_database())')).scalar() or 0)
    except Exception:
        pass
    try:
        with session.begin_nested():
            row_rev = session.execute(text('SELECT version_num FROM alembic_version LIMIT 1')).fetchone()
            alembic_rev = str(row_rev[0]) if row_rev else None
    except Exception:
        pass

    # 2. Import jobs & batches strictly scoped to `eff_owner`!
    job_counts: dict[str, int] = {'queued': 0, 'running': 0, 'done': 0, 'failed': 0}
    for st, cnt in session.execute(
        select(Job.status, func.count(Job.id))
        .join(Batch, Job.batch_id == Batch.id)
        .where(Batch.owner_id == eff_owner)
        .group_by(Job.status)
    ).all():
        job_counts[str(st)] = int(cnt)
    expired_leases = int(
        session.execute(
            select(func.count(Job.id))
            .join(Batch, Job.batch_id == Batch.id)
            .where(Batch.owner_id == eff_owner, Job.status == 'running', Job.lease_until < cur_now)
        ).scalar() or 0
    )
    batch_counts: dict[str, int] = {}
    for st, cnt in session.execute(
        select(Batch.status, func.count(Batch.id))
        .where(Batch.owner_id == eff_owner)
        .group_by(Batch.status)
    ).all():
        batch_counts[str(st)] = int(cnt)

    # 3. Quote engine lease & public live-engine thread status
    lease_row = session.get(Setting, QUOTE_ENGINE_LEASE_KEY)
    qw_row = session.get(Setting, 'quote_worker')
    lease_val = lease_row.value if (lease_row and isinstance(lease_row.value, dict)) else {}
    qw_val = qw_row.value if (qw_row and isinstance(qw_row.value, dict)) else {}
    eng_stat = live_eng.get_engine_status()

    # 4. Calendar coverage via canonical `get_calendar_coverage_info(cal_code)` & alerts
    today_bj = market_sessions.now().astimezone(market_sessions.BJ_TZ).date()
    cal_alerts = market_sessions.get_calendar_coverage_alerts(today_bj)
    cal_coverage: dict[str, str] = {}
    cal_details: list[dict[str, Any]] = []
    for mkt in ('CN_SH', 'US', 'HK', 'JP', 'GB', 'MY'):
        if mkt not in market_sessions.MARKETS:
            continue
        cal_code = market_sessions.MARKETS[mkt][0]
        info = market_sessions.get_calendar_coverage_info(cal_code)
        eff_end = info.get('effective_end')
        xcals_end = info.get('xcals_last')
        supp = info.get('supplement')
        if eff_end is not None:
            cal_coverage[mkt] = eff_end.isoformat()
        cal_details.append({
            'market': mkt,
            'calendar': cal_code,
            'label': market_sessions.CALENDAR_DISPLAY_LABELS.get(cal_code, cal_code),
            'coverage_end': eff_end.isoformat() if eff_end is not None else None,
            'xcals_coverage_end': xcals_end.isoformat() if xcals_end is not None else None,
            'days_remaining': (eff_end - today_bj).days if eff_end is not None else None,
            'has_official_supplement': supp is not None,
            'supplement_source': supp.source if supp is not None else None,
            'official_url': supp.official_url if supp is not None else None,
        })
    cal_conflicts = market_sessions.cross_check_all_supplements_against_xcals()

    # 5. FX cache status
    fx_info: dict[str, Any] = {'available': False}
    try:
        fx_doc = fx_mod.load_cached_fx_rates(session) if hasattr(fx_mod, 'load_cached_fx_rates') else None
        if not fx_doc:
            fx_row = session.get(Setting, 'fx_rates_cache')
            fx_doc = fx_row.value if (fx_row and isinstance(fx_row.value, dict)) else None
        if isinstance(fx_doc, dict):
            rates = fx_doc.get('rates') or {}
            fx_info = {
                'available': bool(rates),
                'source': fx_doc.get('source'),
                'as_of_date': fx_doc.get('as_of_date') or fx_doc.get('fx_as_of_date'),
                'updated_at': fx_doc.get('updated_at'),
                'currency_count': len(rates),
            }
    except Exception:
        pass

    # 6. Active holding quote mappings (strictly from `holding_view`, NEVER historical snapshots!)
    quote_mappings: list[dict[str, Any]] = []
    if isinstance(holding_view, dict):
        for p in holding_view.get('positions') or []:
            quote_mappings.append({
                'source': str(p.get('source') or 'holding'),
                'symbol': str(p.get('symbol') or ''),
                'currency': str(p.get('currency') or '').upper(),
                'market': str(p.get('market') or ''),
                'provider_symbol': str(p.get('market_symbol') or p.get('provider_symbol') or p.get('symbol') or ''),
                'enabled': True,
                'checked_at': p.get('as_of'),
                'error': p.get('quote_error') or None,
            })

    # Canonical feeder proxy mappings via `pnl_calendar.load_user_fund_proxies`
    proxy_items = cal.load_user_fund_proxies(session, eff_owner)

    # 7. Recent audit log scoped to `eff_owner` with Chinese labels & readable target names
    raw_audits = list(
        session.scalars(
            select(Audit).where(Audit.owner_id == eff_owner).order_by(Audit.created_at.desc()).limit(30)
        )
    )
    batch_name_by_id: dict[str, str] = {}
    profile_label_by_id: dict[str, str] = {}
    if raw_audits:
        try:
            with session.begin_nested():
                for b_row in session.scalars(select(Batch).where(Batch.owner_id == eff_owner)):
                    batch_name_by_id[str(b_row.id)] = str(b_row.filename or b_row.id)
        except Exception:
            pass
        try:
            with session.begin_nested():
                for p_row in session.scalars(select(ResearchProfile).where(ResearchProfile.owner_id == eff_owner)):
                    code = str(p_row.raw_symbol or p_row.canonical_code or '').strip()
                    name = str(p_row.display_name or '').strip()
                    profile_label_by_id[str(p_row.id)] = f'{code} · {name}' if (code and name and code != name) else (name or code or str(p_row.id))
        except Exception:
            pass

    def _resolve_audit_target_label(act_name: str, raw_target: str) -> str:
        t = str(raw_target or '')
        if not t:
            return '—'
        if act_name in {'profile_bind', 'profile_rebind', 'profile_create', 'profile_patch', 'profile_preference'}:
            return profile_label_by_id.get(t, t)
        if act_name in {'review', 'commit', 'commit_record_only', 'retract', 'retry_batch', 'delete_batch'}:
            return batch_name_by_id.get(t, t)
        if t == 'all':
            return '全部账户'
        if t == eff_owner:
            return '当前工作空间'
        return profile_label_by_id.get(t) or batch_name_by_id.get(t) or t

    audit_rows = [
        {
            'created_at': a.created_at.isoformat() if a.created_at else '',
            'action': a.action,
            'action_label': AUDIT_ACTION_LABELS.get(a.action, a.action),
            'target': a.target,
            'target_label': _resolve_audit_target_label(a.action, a.target),
        }
        for a in raw_audits
    ]

    from .v3_parity_tracker import get_parity_monitor_status
    return {
        'version': APP_VERSION,
        'checked_at': cur_now.isoformat(),
        'database': {
            'status': 'ok',
            'alembic_revision': alembic_rev,
            'size_bytes': db_size_bytes,
        },
        'jobs': {
            'counts': job_counts,
            'expired_leases': expired_leases,
            'batches': batch_counts,
        },
        'engine': {
            'quote_lease_holder': lease_val.get('holder') or '',
            'quote_lease_kind': lease_val.get('kind') or '',
            'quote_lease_until': lease_val.get('lease_until'),
            'quote_worker_heartbeat': qw_val.get('heartbeat'),
            'live_engine_running': bool(eng_stat.get('running')),
            'live_engine_threads': eng_stat.get('active_threads') or [],
        },
        'calendar': {
            'coverage_end': cal_coverage,
            'alerts': cal_alerts,
            'details': cal_details,
            'upstream_conflicts': cal_conflicts,
        },
        'fx': fx_info,
        'mappings': {
            'quotes': quote_mappings,
            'fund_proxies': proxy_items,
        },
        'backup': _read_latest_backup_summary(),
        'audit': audit_rows,
        'v3_parity_monitor': get_parity_monitor_status(eff_owner),
    }
