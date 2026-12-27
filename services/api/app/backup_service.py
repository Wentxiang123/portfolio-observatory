"""A0 Local consistent backup, integrity verification, isolated restore drill, and owner baseline tool.

Strict safety guarantees:
- Uses `pg_dump --format=custom --no-owner --no-acl` (MVCC consistent snapshot).
- NEVER copies, tars, or touches running PGDATA (`var/private/postgres` or any dir with `PG_VERSION`).
- NEVER copies `.env`, `auth-secret`, or `authentication/` secrets into plain backup archives;
  explicitly documents exclusions and secret protection instructions in `manifest.json`.
- Default backup directory is `var/private/backups/` (git-ignored via `/var/`).
- `drill-restore` ONLY restores into a brand-new ephemeral loopback PostgreSQL cluster
  (reusing `IsolatedPostgresCluster`, excluding `55432`/`5432`/`56329`) and a brand-new empty
  files directory; verifies `SHOW data_directory` before restoring and reconciles per-owner baselines.
- `baseline` executes strictly inside a `READ ONLY` transaction (never writes to the database).

Examples:
  services\\api\\.venv\\Scripts\\python.exe scripts\\backup_restore.py backup
  services\\api\\.venv\\Scripts\\python.exe scripts\\backup_restore.py verify --backup-dir var\\private\\backups\\backup_...
  services\\api\\.venv\\Scripts\\python.exe scripts\\backup_restore.py drill-restore --backup-dir var\\private\\backups\\backup_...
  services\\api\\.venv\\Scripts\\python.exe scripts\\backup_restore.py baseline --out var\\private\\backups\\baseline.json
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any
import uuid
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[3]
API_DIR = ROOT / 'services' / 'api'

from .pg_ephemeral import (
    FORBIDDEN_LIBPQ_ENV_VARS,
    IsolatedPostgresCluster,
    _canonical_path_key,
    find_pg_bin,
    parse_db_url,
    pick_free_loopback_port,
    read_daily_database_url,
    read_dotenv_values,
    resolve_ascii_safe_temp_root,
    validate_safe_test_database_url,
)

BJ_TZ = ZoneInfo('Asia/Shanghai')
MANIFEST_SCHEMA_VERSION = 1
DEFAULT_BACKUPS_ROOT = ROOT / 'var' / 'private' / 'backups'
DEFAULT_UPLOADS_DIR = ROOT / 'var' / 'private' / 'uploads'
DEFAULT_DATA_SOURCES_DIR = ROOT / 'data' / 'sources'
DEFAULT_SUPPLEMENTS_FILE = API_DIR / 'app' / 'data' / 'calendar_supplements.json'
DEFAULT_PGDATA_DIR = ROOT / 'var' / 'private' / 'postgres'

SETTINGS_BASELINE_PREFIXES: tuple[str, ...] = (
    'portfolio_cash:',
    'pos_actions:',
    'dca_execs:',
    'dca_plans:',
    'pnlcal:',
    'livepnl_assets:',
    'portfolio_live:',
)

EXPLICIT_EXCLUSIONS = [
    {
        'path': 'var/private/postgres/',
        'reason': '运行中的 PostgreSQL PGDATA 目录；禁止直接文件拷贝/打包，统一使用 pg_dump 一致性逻辑快照。',
    },
    {
        'path': '.env',
        'reason': '包含数据库口令等敏感密钥；禁止明文放入备份包，仅记录键名是否存在，请单独使用密码管理器/加密介质保管。',
    },
    {
        'path': 'var/private/auth-secret',
        'reason': '认证签名密钥；禁止明文备份，如需迁移请使用加密离线介质单独保管。',
    },
    {
        'path': 'var/private/authentication/',
        'reason': '本地认证私钥/TOTP 恢复材料；禁止明文备份，请使用加密离线介质单独保管。',
    },
    {
        'path': 'var/private/*.log',
        'reason': '运行日志属于可再生运维信息，不纳入数据备份。',
    },
    {
        'path': 'var/private/backups/',
        'reason': '防止递归备份旧备份包。',
    },
]


def _read_app_version() -> str:
    vf = ROOT / 'VERSION'
    try:
        if vf.exists():
            txt = vf.read_text(encoding='utf-8-sig').strip()
            if txt:
                return txt
    except OSError:
        pass
    return '2.0.0'


def _sha256_file(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with path.open('rb') as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def _strip_libpq_env(env: dict[str, str]) -> dict[str, str]:
    clean = dict(env)
    for var in FORBIDDEN_LIBPQ_ENV_VARS:
        clean.pop(var, None)
    return clean


def _pg_tool(pg_bin: Path, name: str) -> str:
    return str(pg_bin / (name + ('.exe' if os.name == 'nt' else '')))


def _is_reparse_or_symlink(path: Path) -> bool:
    """Detect POSIX symlinks and Windows junctions / reparse points without following them."""
    if path.is_symlink() or os.path.islink(path):
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return False
    attrs = getattr(st, 'st_file_attributes', 0)
    reparse_flag = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0)
    return bool(reparse_flag and (attrs & reparse_flag))


def _is_relative_to(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _assert_not_pgdata(path: Path, label: str = '路径') -> None:
    resolved = path.resolve()
    if (resolved / 'PG_VERSION').exists():
        raise RuntimeError(f'安全阻断：{label} ({resolved}) 检测到 PG_VERSION，禁止直接打包或拷贝 PGDATA！')
    if _is_relative_to(resolved, DEFAULT_PGDATA_DIR.resolve()):
        raise RuntimeError(f'安全阻断：{label} ({resolved}) 位于日常 PGDATA 目录内，禁止直接访问或打包！')


def _assert_no_dir_recursion(src_dir: Path, forbidden_dirs: list[Path], label: str) -> None:
    src_res = src_dir.resolve()
    for fdir in forbidden_dirs:
        fres = fdir.resolve()
        if src_res == fres or _is_relative_to(fres, src_res) or _is_relative_to(src_res, fres):
            raise RuntimeError(
                f'安全阻断：{label} ({src_res}) 与受保护/输出目录 ({fres}) 存在包含或重叠关系，拒绝递归备份！'
            )


def _walk_safe_files(root_dir: Path, *, forbidden_dirs: list[Path], label: str) -> list[tuple[Path, str]]:
    """Safely enumerate regular files under `root_dir`, rejecting symlinks, junctions, escapes, and recursion."""
    if not root_dir.exists():
        return []
    if _is_reparse_or_symlink(root_dir):
        raise RuntimeError(f'安全阻断：{label} 根目录本身为符号链接/联接 ({root_dir})，已拒绝。')
    if not root_dir.is_dir():
        raise RuntimeError(f'安全阻断：{label} 不是目录 ({root_dir})。')
    _assert_not_pgdata(root_dir, label)
    _assert_no_dir_recursion(root_dir, forbidden_dirs, label)

    resolved_root = root_dir.resolve()
    collected: list[tuple[Path, str]] = []
    for cur_str, dirnames, filenames in os.walk(root_dir, topdown=True, followlinks=False):
        cur_path = Path(cur_str)
        if _is_reparse_or_symlink(cur_path):
            raise RuntimeError(f'安全阻断：{label} 包含符号链接/目录联接 ({cur_path})，已拒绝。')
        cur_res = cur_path.resolve()
        if not _is_relative_to(cur_res, resolved_root):
            raise RuntimeError(f'安全阻断：{label} 目录逃逸出根目录 ({cur_path} -> {cur_res})，已拒绝。')
        _assert_not_pgdata(cur_res, label)
        for fdir in forbidden_dirs:
            fres = fdir.resolve()
            if cur_res == fres or _is_relative_to(cur_res, fres):
                raise RuntimeError(f'安全阻断：{label} 遍历进入受保护/输出目录 ({cur_res})，已拒绝递归备份！')

        dirnames.sort()
        filenames.sort()
        for dn in dirnames:
            dp = cur_path / dn
            if _is_reparse_or_symlink(dp):
                raise RuntimeError(f'安全阻断：{label} 包含符号链接/目录联接 ({dp})，已拒绝。')
            dp_res = dp.resolve()
            if not _is_relative_to(dp_res, resolved_root):
                raise RuntimeError(f'安全阻断：{label} 子目录逃逸出根目录 ({dp} -> {dp_res})，已拒绝。')
            _assert_not_pgdata(dp_res, label)

        for fn in filenames:
            fp = cur_path / fn
            if _is_reparse_or_symlink(fp):
                raise RuntimeError(f'安全阻断：{label} 包含符号链接文件 ({fp})，已拒绝。')
            fp_res = fp.resolve()
            if not _is_relative_to(fp_res, resolved_root):
                raise RuntimeError(f'安全阻断：{label} 文件逃逸出根目录 ({fp} -> {fp_res})，已拒绝。')
            if fp.name in {'.env', 'auth-secret', 'PG_VERSION'}:
                raise RuntimeError(f'安全阻断：禁止备份敏感或 PGDATA 文件 {fp}。')
            rel = fp_res.relative_to(resolved_root).as_posix()
            collected.append((fp, rel))
    collected.sort(key=lambda item: item[1])
    return collected


def _canonical_json_bytes(value: Any) -> bytes:
    def _default(obj: Any) -> str:
        if isinstance(obj, Decimal):
            return format(obj.normalize(), 'f') if obj.is_finite() else str(obj)
        return str(obj)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=_default).encode('utf-8')


def _norm_dec_str(val: Any) -> str:
    d = Decimal(str(val))
    if d == 0:
        return '0'
    return format(d.normalize(), 'f')


def _extract_setting_owner_and_currency_summary(
    prefix: str,
    key: str,
    value: Any,
    cur_acc: dict[str, dict[str, Any]],
) -> str:
    """Parse owner from a settings key and accumulate per-currency summary without leaking raw values."""
    rest = key[len(prefix):]
    if prefix in {'portfolio_cash:', 'pos_actions:', 'dca_execs:', 'dca_plans:'}:
        owner = rest.strip() or 'UNKNOWN'
    elif prefix == 'pnlcal:':
        parts = rest.split(':')
        owner = parts[0].strip() if parts and parts[0].strip() else 'UNKNOWN'
        cur = parts[1].strip().upper() if len(parts) >= 2 and parts[1].strip() else 'UNKNOWN'
        bucket = cur_acc.setdefault(cur, {'count': 0})
        bucket['count'] += 1
        return owner
    else:
        # livepnl_assets:{owner}:{YYYY-MM-DD}, portfolio_live:{owner}:{YYYY-MM-DD}
        parts = rest.split(':', 1)
        owner = parts[0].strip() if parts and parts[0].strip() else 'UNKNOWN'

    if prefix == 'portfolio_cash:' and isinstance(value, dict):
        for cur_k, amt in value.items():
            cur = str(cur_k or 'UNKNOWN').strip().upper() or 'UNKNOWN'
            bucket = cur_acc.setdefault(cur, {'count': 0, 'amount_sum': Decimal(0)})
            bucket['count'] += 1
            try:
                bucket['amount_sum'] += Decimal(str(amt))
            except Exception:
                pass
    elif prefix in {'pos_actions:', 'dca_execs:', 'dca_plans:'} and isinstance(value, dict):
        items = value.get('items')
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                cur = str(item.get('currency') or 'UNKNOWN').strip().upper() or 'UNKNOWN'
                bucket = cur_acc.setdefault(cur, {'count': 0})
                bucket['count'] += 1
                if 'amount' in item and item.get('amount') not in (None, ''):
                    try:
                        amt_d = Decimal(str(item['amount']))
                        bucket['amount_sum'] = bucket.get('amount_sum', Decimal(0)) + amt_d
                    except Exception:
                        pass
    elif prefix == 'livepnl_assets:' and isinstance(value, dict):
        assets = value.get('assets')
        if isinstance(assets, dict):
            for a_obj in assets.values():
                if not isinstance(a_obj, dict):
                    continue
                cur = str(a_obj.get('currency') or 'UNKNOWN').strip().upper() or 'UNKNOWN'
                bucket = cur_acc.setdefault(cur, {'asset_entry_count': 0, 'points_count': 0})
                bucket['asset_entry_count'] += 1
                pts = a_obj.get('points')
                if isinstance(pts, list):
                    bucket['points_count'] += len(pts)
    elif prefix == 'portfolio_live:' and isinstance(value, dict):
        per_cur = value.get('per_currency')
        pts = value.get('points')
        pts_len = len(pts) if isinstance(pts, list) else 0
        if isinstance(per_cur, dict) and per_cur:
            for cur_k in per_cur.keys():
                cur = str(cur_k or 'UNKNOWN').strip().upper() or 'UNKNOWN'
                bucket = cur_acc.setdefault(cur, {'day_count': 0, 'points_count': 0})
                bucket['day_count'] += 1
                bucket['points_count'] += pts_len
        else:
            bucket = cur_acc.setdefault('ALL', {'day_count': 0, 'points_count': 0})
            bucket['day_count'] += 1
            bucket['points_count'] += pts_len
    return owner


def _collect_settings_baseline_on_conn(conn) -> dict[str, Any]:
    """Summarize tracked settings prefixes by owner with canonical content SHA-256 digests and currency rollups."""
    summary: dict[str, Any] = {}
    for prefix in SETTINGS_BASELINE_PREFIXES:
        rows = conn.execute(
            'SELECT key, value FROM settings WHERE key LIKE %s ORDER BY key',
            (prefix + '%',),
        ).fetchall()
        prefix_hasher = hashlib.sha256()
        owner_hashers: dict[str, Any] = {}
        owner_counts: dict[str, int] = {}
        owner_currencies: dict[str, dict[str, dict[str, Any]]] = {}

        for key, value in rows:
            k_str = str(key)
            val_bytes = _canonical_json_bytes(value)
            rec_line = k_str.encode('utf-8') + b'\x00' + val_bytes + b'\n'
            prefix_hasher.update(rec_line)

            cur_acc: dict[str, dict[str, Any]] = {}
            owner = _extract_setting_owner_and_currency_summary(prefix, k_str, value, cur_acc)
            oh = owner_hashers.setdefault(owner, hashlib.sha256())
            oh.update(rec_line)
            owner_counts[owner] = owner_counts.get(owner, 0) + 1
            target_curs = owner_currencies.setdefault(owner, {})
            for cur, metrics in cur_acc.items():
                dst = target_curs.setdefault(cur, {})
                for mk, mv in metrics.items():
                    if isinstance(mv, Decimal):
                        dst[mk] = dst.get(mk, Decimal(0)) + mv
                    else:
                        dst[mk] = dst.get(mk, 0) + int(mv)

        owners_out: dict[str, Any] = {}
        for owner in sorted(owner_counts.keys()):
            by_cur_out: dict[str, dict[str, Any]] = {}
            for cur in sorted(owner_currencies.get(owner, {}).keys()):
                by_cur_out[cur] = {
                    mk: (_norm_dec_str(mv) if isinstance(mv, Decimal) else int(mv))
                    for mk, mv in sorted(owner_currencies[owner][cur].items())
                }
            owners_out[owner] = {
                'key_count': owner_counts[owner],
                'content_sha256': owner_hashers[owner].hexdigest(),
                'by_currency': by_cur_out,
            }

        summary[prefix] = {
            'key_count': len(rows),
            'content_sha256': prefix_hasher.hexdigest(),
            'owners': owners_out,
        }
    return summary


def _connect_readonly_psycopg(db_url: str, *, repeatable_snapshot: bool = False):
    """Open a read-only psycopg connection strictly via explicit parsed kwargs (no URL query redirects)."""
    import psycopg
    from sqlalchemy.engine import make_url

    if '?' in db_url or '#' in db_url:
        raise RuntimeError('安全阻断：数据库连接串禁止包含 query 或 fragment。')
    u = make_url(db_url)
    host = (u.host or '').strip().lower()
    if host not in {'127.0.0.1', 'localhost', '::1'}:
        raise RuntimeError(f'安全阻断：基线/备份脚本仅允许连接本机回环地址，已拒绝 {host!r}。')
    port = int(u.port or 5432)
    dbname = (u.database or '').strip()
    user = (u.username or '').strip()
    password = u.password or ''
    conn = psycopg.connect(
        host=host,
        port=port,
        user=user,
        password=password,
        dbname=dbname,
        connect_timeout=5,
        autocommit=True,
    )
    if repeatable_snapshot:
        conn.execute('BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY')
    else:
        conn.execute('SET default_transaction_read_only = on')
    return conn


def _collect_db_baseline_on_conn(conn) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Collect read-only DB size, alembic revision, table counts, per-owner baseline,
    settings prefix digests, and DB-referenced voucher storage keys on an existing connection/snapshot.
    """
    from psycopg import sql

    db_size_bytes = int(conn.execute('SELECT pg_database_size(current_database())').fetchone()[0])
    tables = [
        str(r[0])
        for r in conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE' "
            "ORDER BY table_name"
        ).fetchall()
    ]
    table_counts: dict[str, int] = {}
    table_cols: dict[str, set[str]] = {}
    for tbl in tables:
        cnt = int(conn.execute(sql.SQL('SELECT count(*) FROM {}').format(sql.Identifier(tbl))).fetchone()[0])
        table_counts[tbl] = cnt
        table_cols[tbl] = {
            str(r[0])
            for r in conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = %s",
                (tbl,),
            ).fetchall()
        }

    alembic_rev = None
    if 'alembic_version' in tables:
        row = conn.execute('SELECT version_num FROM alembic_version LIMIT 1').fetchone()
        alembic_rev = str(row[0]) if row else None

    owners: set[str] = set()
    owner_tables = (
        'accounts',
        'import_batches',
        'events',
        'manual_snapshots',
        'quotes',
        'reports',
        'audit_log',
        'research_jobs',
        'analytics_recalc_marks',
        'instrument_constituents',
        'profile_event_matches',
        'profile_refresh_states',
    )
    for tbl in owner_tables:
        if tbl in tables and 'owner_id' in table_cols.get(tbl, set()):
            for (oid,) in conn.execute(
                sql.SQL('SELECT DISTINCT owner_id FROM {} WHERE owner_id IS NOT NULL').format(sql.Identifier(tbl))
            ).fetchall():
                owners.add(str(oid))

    owner_baseline: dict[str, dict[str, Any]] = {}
    for oid in sorted(owners):
        entry: dict[str, Any] = {}
        for tbl in owner_tables:
            if tbl in tables and 'owner_id' in table_cols.get(tbl, set()):
                entry[f'{tbl}_count'] = int(
                    conn.execute(
                        sql.SQL('SELECT count(*) FROM {} WHERE owner_id = %s').format(sql.Identifier(tbl)),
                        (oid,),
                    ).fetchone()[0]
                )
        if 'events' in tables:
            rows = conn.execute(
                "SELECT currency, count(*), COALESCE(SUM(quantity), 0), COALESCE(SUM(fee), 0) "
                "FROM events WHERE owner_id = %s AND active = 1 GROUP BY currency ORDER BY currency",
                (oid,),
            ).fetchall()
            entry['active_events_by_currency'] = {
                str(c): {
                    'count': int(cnt),
                    'qty_sum': _norm_dec_str(qs),
                    'fee_sum': _norm_dec_str(fs),
                }
                for c, cnt, qs, fs in rows
            }
        if 'manual_snapshots' in tables:
            ms_cols = table_cols.get('manual_snapshots', set())
            if 'accounts' in tables and 'account_id' in ms_cols and {'owner_id', 'id', 'currency'} <= table_cols.get('accounts', set()):
                # Join manual_snapshots -> accounts by owner_id + account_id; keep unmatched rows explicitly!
                rows = conn.execute(
                    "SELECT COALESCE(NULLIF(UPPER(TRIM(a.currency)), ''), 'UNMATCHED') AS currency, "
                    "count(*), COALESCE(SUM(ms.value), 0), "
                    "COALESCE(SUM(CASE WHEN a.id IS NULL THEN 1 ELSE 0 END), 0) "
                    "FROM manual_snapshots ms "
                    "LEFT JOIN accounts a ON a.owner_id = ms.owner_id AND a.id = ms.account_id "
                    "WHERE ms.owner_id = %s "
                    "GROUP BY 1 ORDER BY 1",
                    (oid,),
                ).fetchall()
                unmatched_total = 0
                by_cur: dict[str, Any] = {}
                for c, cnt, vs, unm in rows:
                    unm_i = int(unm)
                    unmatched_total += unm_i
                    cur_entry: dict[str, Any] = {
                        'count': int(cnt),
                        'value_sum': _norm_dec_str(vs),
                    }
                    if unm_i > 0:
                        cur_entry['unmatched_account_count'] = unm_i
                    by_cur[str(c)] = cur_entry
                entry['manual_snapshots_by_currency'] = by_cur
                entry['manual_snapshots_unmatched_count'] = unmatched_total
            elif 'currency' in ms_cols:
                rows = conn.execute(
                    "SELECT COALESCE(NULLIF(UPPER(TRIM(currency)), ''), 'UNMATCHED'), count(*), COALESCE(SUM(value), 0) "
                    "FROM manual_snapshots WHERE owner_id = %s GROUP BY 1 ORDER BY 1",
                    (oid,),
                ).fetchall()
                entry['manual_snapshots_by_currency'] = {
                    str(c): {
                        'count': int(cnt),
                        'value_sum': _norm_dec_str(vs),
                    }
                    for c, cnt, vs in rows
                }
        owner_baseline[oid] = entry

    settings_summary: dict[str, Any] = {}
    if 'settings' in tables:
        settings_summary = _collect_settings_baseline_on_conn(conn)

    referenced_vouchers: list[dict[str, Any]] = []
    if 'import_batches' in tables and 'storage_key' in table_cols.get('import_batches', set()):
        v_rows = conn.execute(
            "SELECT id, owner_id, storage_key FROM import_batches "
            "WHERE storage_key IS NOT NULL AND TRIM(storage_key) <> '' "
            "ORDER BY id"
        ).fetchall()
        for bid, oid, sk in v_rows:
            referenced_vouchers.append({
                'kind': 'import_batch',
                'batch_id': str(bid),
                'owner_id': str(oid or ''),
                'storage_key': str(sk).strip().replace('\\', '/'),
            })
    if 'import_commit_groups' in tables:
        grp_cols = table_cols.get('import_commit_groups', set())
        if 'archived_manifest_key' in grp_cols and 'archived_attachments' in grp_cols:
            src_map: dict[str, dict[str, Any]] = {}
            if 'import_sources' in tables:
                s_cols = table_cols.get('import_sources', set())
                has_sk = 'source_kind' in s_cols
                has_ps = 'parent_source_id' in s_cols
                q_src = (
                    "SELECT id, owner_id, sha256, byte_size, "
                    + ("source_kind" if has_sk else "'file'")
                    + ", "
                    + ("parent_source_id" if has_ps else "NULL")
                    + " FROM import_sources"
                )
                for sid, soid, ssha, ssz, skind, psrc in conn.execute(q_src).fetchall():
                    src_map[str(sid)] = {
                        'owner_id': str(soid or ''),
                        'sha256': str(ssha or '').strip(),
                        'byte_size': int(ssz) if ssz is not None else None,
                        'source_kind': str(skind or 'file'),
                        'parent_source_id': str(psrc) if psrc else None,
                    }

            att_db_map: dict[str, dict[str, Any]] = {}
            if 'import_source_attachments' in tables:
                for aid, aoid, asid, ask, asha, asz in conn.execute(
                    "SELECT id, owner_id, source_id, storage_key, sha256, byte_size "
                    "FROM import_source_attachments"
                ).fetchall():
                    att_db_map[str(aid)] = {
                        'owner_id': str(aoid or ''),
                        'source_id': str(asid or ''),
                        'storage_key': str(ask or '').strip().replace('\\', '/'),
                        'sha256': str(asha or '').strip(),
                        'byte_size': int(asz) if asz is not None else None,
                    }

            has_pg = 'parent_commit_group_id' in grp_cols
            has_sum = 'summary' in grp_cols
            q_grp = (
                "SELECT id, owner_id, source_id, status, archived_manifest_key, archived_attachments, "
                + ("parent_commit_group_id" if has_pg else "NULL")
                + ", "
                + ("summary" if has_sum else "NULL")
                + " FROM import_commit_groups ORDER BY id"
            )
            g_rows = conn.execute(q_grp).fetchall()
            grp_by_id: dict[str, dict[str, Any]] = {}
            for gid, oid, sid, st, m_key, arc_atts, pgid, summ in g_rows:
                grp_by_id[str(gid)] = {
                    'owner_id': str(oid or ''),
                    'source_id': str(sid or ''),
                    'status': str(st or ''),
                    'archived_manifest_key': str(m_key or '').strip().replace('\\', '/'),
                    'archived_attachments': arc_atts if isinstance(arc_atts, list) else [],
                    'parent_commit_group_id': str(pgid) if pgid else None,
                    'summary': summ if isinstance(summ, dict) else {},
                }

            for gid, ginfo in grp_by_id.items():
                oid = ginfo['owner_id']
                sid = ginfo['source_id']
                m_key = ginfo['archived_manifest_key']
                arc_atts = ginfo['archived_attachments']
                pgid = ginfo['parent_commit_group_id']
                summ = ginfo['summary']
                sinfo = src_map.get(sid) or {}
                src_kind = sinfo.get('source_kind') or 'file'
                if sinfo and sinfo.get('owner_id') != oid:
                    raise RuntimeError(f'安全阻断：提交组 {gid} 与来源 {sid} 的 owner_id 不一致，拒绝备份。')

                expected_att_source_id = sinfo.get('parent_source_id') if src_kind == 'derived_snapshot' else sid
                if src_kind == 'derived_snapshot':
                    p_grp = grp_by_id.get(pgid or '')
                    if p_grp is None or p_grp['owner_id'] != oid:
                        raise RuntimeError(f'安全阻断：派生提交组 {gid} 绑定的父提交组缺失或 owner 不一致，拒绝备份。')
                    if m_key != p_grp['archived_manifest_key']:
                        raise RuntimeError(f'安全阻断：派生提交组 {gid} 与父提交组归档清单引用不一致，拒绝备份。')

                expected_att_tuples: list[dict[str, Any]] = []
                for item in arc_atts:
                    if not isinstance(item, dict) or not item.get('storage_key'):
                        continue
                    aid = str(item.get('attachment_id') or '').strip()
                    isk = str(item['storage_key']).strip().replace('\\', '/')
                    isha = str(item.get('sha256') or '').strip()
                    isz = int(item['byte_size']) if item.get('byte_size') is not None else None
                    if att_db_map:
                        adb = att_db_map.get(aid)
                        if adb is None:
                            raise RuntimeError(f'安全阻断：提交组 {gid} 引用的归档附件 {aid or isk} 在附件表中缺失。')
                        if adb['owner_id'] != oid or (expected_att_source_id and adb['source_id'] != expected_att_source_id):
                            raise RuntimeError(f'安全阻断：提交组 {gid} 引用的归档附件 {aid} 归属 owner/source 不匹配。')
                        if adb['storage_key'] != isk or adb['sha256'] != isha or adb['byte_size'] != isz:
                            raise RuntimeError(f'安全阻断：提交组 {gid} 引用的归档附件 {aid} 元数据与附件表不一致。')
                    expected_att_tuples.append({
                        'attachment_id': aid,
                        'storage_key': isk,
                        'sha256': isha,
                        'byte_size': isz,
                    })
                    referenced_vouchers.append({
                        'kind': 'commit_attachment',
                        'batch_id': gid,
                        'owner_id': oid,
                        'attachment_id': aid,
                        'storage_key': isk,
                        'expected_sha256': isha,
                        'expected_size': isz,
                    })

                if m_key:
                    exp_m_sha = str(summ.get('archived_manifest_sha256') or '').strip()
                    exp_m_size = summ.get('archived_manifest_byte_size')
                    if not exp_m_sha and src_kind == 'derived_snapshot' and pgid and pgid in grp_by_id:
                        psumm = grp_by_id[pgid]['summary']
                        exp_m_sha = str(psumm.get('archived_manifest_sha256') or '').strip()
                        exp_m_size = psumm.get('archived_manifest_byte_size')
                    if not exp_m_sha and src_kind == 'package':
                        exp_m_sha = str(sinfo.get('sha256') or '').strip()
                        exp_m_size = sinfo.get('byte_size')
                    referenced_vouchers.append({
                        'kind': 'commit_manifest',
                        'batch_id': gid,
                        'owner_id': oid,
                        'source_id': expected_att_source_id,
                        'storage_key': m_key,
                        'expected_sha256': exp_m_sha,
                        'expected_size': int(exp_m_size) if exp_m_size is not None else None,
                        'expected_attachments': expected_att_tuples,
                    })

    baseline = {
        'db_size_bytes': db_size_bytes,
        'alembic_revision': alembic_rev,
        'table_counts': table_counts,
        'owner_baseline': owner_baseline,
        'settings_summary': settings_summary,
    }
    return baseline, referenced_vouchers


def _collect_db_baseline(db_url: str) -> dict[str, Any]:
    """Collect read-only DB size, alembic revision, table counts, and per-owner reconciliation baseline."""
    with _connect_readonly_psycopg(db_url, repeatable_snapshot=True) as conn:
        try:
            baseline, _ = _collect_db_baseline_on_conn(conn)
            return baseline
        finally:
            conn.execute('ROLLBACK')


def _collect_dotenv_key_status() -> dict[str, bool]:
    """Record ONLY whether key names exist in `.env` (never values/secrets!)."""
    vals = read_dotenv_values()
    return {k: bool(v) for k, v in sorted(vals.items()) if k}


def _validate_rel_path(rel_str: str) -> Path:
    p = Path(rel_str)
    if p.is_absolute() or '..' in p.parts:
        raise RuntimeError(f'安全阻断：manifest 中包含非法相对路径 {rel_str!r}。')
    return p


def run_backup(
    *,
    db_url: str,
    out_dir: Path | None = None,
    uploads_dir: Path = DEFAULT_UPLOADS_DIR,
    data_sources_dir: Path = DEFAULT_DATA_SOURCES_DIR,
    supplements_file: Path = DEFAULT_SUPPLEMENTS_FILE,
    pg_bin: Path | None = None,
    allow_custom_dir: bool = False,
    include_config_templates: bool = True,
) -> dict[str, Any]:
    t0 = time.monotonic()
    pg_dir = pg_bin or find_pg_bin()

    _assert_not_pgdata(uploads_dir, 'uploads_dir')
    _assert_not_pgdata(data_sources_dir, 'data_sources_dir')
    if out_dir is None:
        stamp = datetime.now(BJ_TZ).strftime('%Y%m%d_%H%M%S')
        target_dir = DEFAULT_BACKUPS_ROOT / f'backup_{stamp}_{uuid.uuid4().hex[:8]}'
    else:
        target_dir = out_dir.resolve()
        _assert_not_pgdata(target_dir, 'out_dir')
        if not allow_custom_dir and not _is_relative_to(target_dir, (ROOT / 'var' / 'private').resolve()):
            raise RuntimeError(
                f'安全阻断：备份默认仅允许写入私有目录 var/private/ 下（当前: {target_dir}），'
                f'如确需指定隔离测试目录请显式传入 --allow-custom-dir。'
            )

    forbidden_dirs = [target_dir, DEFAULT_BACKUPS_ROOT, DEFAULT_PGDATA_DIR]
    if uploads_dir.exists():
        _assert_no_dir_recursion(uploads_dir, forbidden_dirs, 'uploads_dir')
    if data_sources_dir.exists():
        _assert_no_dir_recursion(data_sources_dir, forbidden_dirs, 'data_sources_dir')

    # Pre-validate file trees BEFORE creating output directory or taking DB snapshot
    upload_items = _walk_safe_files(uploads_dir, forbidden_dirs=forbidden_dirs, label='uploads_dir')
    data_source_items = _walk_safe_files(data_sources_dir, forbidden_dirs=forbidden_dirs, label='data_sources_dir')

    if target_dir.exists() and any(target_dir.iterdir()):
        raise RuntimeError(f'安全阻断：备份目标目录非空 ({target_dir})，禁止覆盖已有备份。')
    target_dir.mkdir(parents=True, exist_ok=True)
    files_dir = target_dir / 'files'
    files_dir.mkdir(parents=True, exist_ok=True)

    # 1 & 2. Export a SINGLE REPEATABLE READ READ ONLY snapshot, collect baseline + DB-referenced vouchers,
    #        and keep that transaction OPEN until `pg_dump --snapshot=<snap>` completes!
    from sqlalchemy.engine import make_url
    u = make_url(db_url)
    dump_path = target_dir / 'database.dump'
    dump_env = _strip_libpq_env(os.environ)
    if u.password:
        dump_env['PGPASSWORD'] = u.password
    pg_dump_exe = _pg_tool(pg_dir, 'pg_dump')
    ver_res = subprocess.run([pg_dump_exe, '--version'], capture_output=True, text=True, timeout=10, check=False)
    pg_dump_version = (ver_res.stdout or ver_res.stderr or '').strip()

    dump_t0 = time.monotonic()
    with _connect_readonly_psycopg(db_url, repeatable_snapshot=True) as snap_conn:
        try:
            snap_row = snap_conn.execute('SELECT pg_export_snapshot()').fetchone()
            snapshot_id = str(snap_row[0]) if snap_row and snap_row[0] else ''
            if not snapshot_id:
                raise RuntimeError('pg_export_snapshot() 未返回有效快照标识。')

            baseline, referenced_vouchers = _collect_db_baseline_on_conn(snap_conn)

            res = subprocess.run(
                [
                    pg_dump_exe,
                    '--format=custom',
                    '--no-owner',
                    '--no-acl',
                    '--snapshot', snapshot_id,
                    '--host', (u.host or '127.0.0.1'),
                    '--port', str(u.port or 5432),
                    '--username', (u.username or ''),
                    '--dbname', (u.database or ''),
                    '--file', str(dump_path),
                ],
                capture_output=True,
                text=True,
                env=dump_env,
                timeout=300,
                check=False,
            )
            if res.returncode != 0:
                raise RuntimeError(f'pg_dump 失败 (rc={res.returncode}): {res.stderr or res.stdout}')
        finally:
            snap_conn.execute('ROLLBACK')
    dump_dur = round(time.monotonic() - dump_t0, 4)
    dump_sha, dump_bytes = _sha256_file(dump_path)

    # 3. Copy allowlisted application files (NEVER PGDATA, NEVER .env/auth secrets!)
    files_t0 = time.monotonic()
    file_entries: list[dict[str, Any]] = []
    backed_up_rels: set[str] = set()

    def _copy_entry(src: Path, rel_dst: str, category: str) -> None:
        if _is_reparse_or_symlink(src):
            raise RuntimeError(f'安全阻断：拒绝备份符号链接/联接文件 {src}。')
        if src.name in {'.env', 'auth-secret', 'PG_VERSION'}:
            raise RuntimeError(f'安全阻断：禁止备份敏感或 PGDATA 文件 {src}。')
        _assert_not_pgdata(src if src.is_dir() else src.parent, category)
        norm_rel = rel_dst.replace('\\', '/')
        dst = files_dir / _validate_rel_path(norm_rel)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        sha, sz = _sha256_file(dst)
        backed_up_rels.add(norm_rel)
        file_entries.append({
            'rel_path': norm_rel,
            'category': category,
            'size_bytes': sz,
            'sha256': sha,
        })

    for src, rel in upload_items:
        _copy_entry(src, f'uploads/{rel}', 'uploads')

    for src, rel in data_source_items:
        _copy_entry(src, f'data_sources/{rel}', 'data_sources')

    # Verify EVERY DB-referenced voucher & M2 archived manifest/attachment is included with exact size & sha256!
    entry_by_rel = {e['rel_path']: e for e in file_entries}
    missing_vouchers: list[str] = []
    corrupt_vouchers: list[str] = []
    for ref in referenced_vouchers:
        sk = ref['storage_key']
        _validate_rel_path(sk)
        expected_rel = f'uploads/{sk}'
        if expected_rel not in backed_up_rels:
            missing_vouchers.append(f"{ref['batch_id']}:{sk}")
            continue
        exp_sha = ref.get('expected_sha256')
        exp_size = ref.get('expected_size')
        entry = entry_by_rel.get(expected_rel)
        if entry is not None:
            if ref.get('kind') in {'commit_manifest', 'commit_attachment'}:
                if not exp_sha or exp_size is None:
                    corrupt_vouchers.append(f"{ref['batch_id']}:{sk}(missing_expected_hash_or_size)")
            if exp_size is not None and int(entry.get('size_bytes', -1)) != int(exp_size):
                corrupt_vouchers.append(f"{ref['batch_id']}:{sk}(size)")
            if exp_sha and str(entry.get('sha256') or '') != exp_sha:
                corrupt_vouchers.append(f"{ref['batch_id']}:{sk}(sha256)")
            if ref.get('kind') == 'commit_manifest':
                m_file = files_dir / _validate_rel_path(expected_rel)
                try:
                    m_obj = json.loads(m_file.read_text(encoding='utf-8'))
                except Exception:
                    corrupt_vouchers.append(f"{ref['batch_id']}:{sk}(invalid_json)")
                else:
                    exp_sid = str(ref.get('source_id') or '')
                    if exp_sid and str(m_obj.get('source_id') or '') != exp_sid:
                        corrupt_vouchers.append(f"{ref['batch_id']}:{sk}(source_id_mismatch)")
                    m_atts = {
                        str(a.get('attachment_id') or ''): a
                        for a in (m_obj.get('attachments') or [])
                        if isinstance(a, dict)
                    }
                    for ea in (ref.get('expected_attachments') or []):
                        ma = m_atts.get(str(ea.get('attachment_id') or ''))
                        if (
                            ma is None
                            or str(ma.get('storage_key') or '').replace('\\', '/') != str(ea.get('storage_key') or '')
                            or str(ma.get('sha256') or '') != str(ea.get('sha256') or '')
                            or int(ma.get('byte_size') or -1) != int(ea.get('byte_size') or -2)
                        ):
                            corrupt_vouchers.append(f"{ref['batch_id']}:{sk}(manifest_attachment_mismatch)")
                            break
    if missing_vouchers:
        preview = ', '.join(missing_vouchers[:10])
        raise RuntimeError(
            f'安全阻断：数据库引用的凭证文件缺失（含已归档附件），拒绝生成不完整备份：{preview}'
        )
    if corrupt_vouchers:
        preview = ', '.join(corrupt_vouchers[:10])
        raise RuntimeError(
            f'安全阻断：数据库引用的已归档附件大小或指纹不一致，拒绝生成不完整备份：{preview}'
        )

    if supplements_file.exists() and supplements_file.is_file():
        _copy_entry(supplements_file, 'config/calendar_supplements.json', 'calendar_supplement')

    if include_config_templates:
        for src, dst_rel in (
            (ROOT / 'VERSION', 'config/VERSION'),
            (ROOT / '.env.example', 'config/env.example'),
            (ROOT / 'migrations' / 'alembic.ini', 'config/alembic.ini'),
        ):
            if src.exists() and src.is_file():
                _copy_entry(src, dst_rel, 'config_template')

    files_dur = round(time.monotonic() - files_t0, 4)
    total_dur = round(time.monotonic() - t0, 4)
    files_total_bytes = sum(int(e['size_bytes']) for e in file_entries)

    manifest: dict[str, Any] = {
        'schema_version': MANIFEST_SCHEMA_VERSION,
        'app_version': _read_app_version(),
        'created_at_bj': datetime.now(BJ_TZ).isoformat(),
        'created_at_utc': datetime.now(timezone.utc).isoformat(),
        'pg_dump_version': pg_dump_version,
        'database': {
            'file': 'database.dump',
            'format': 'pg_dump_custom',
            'snapshot_id': snapshot_id,
            'snapshot_isolation': 'REPEATABLE READ READ ONLY',
            'referenced_vouchers_checked': len(referenced_vouchers),
            'sha256': dump_sha,
            'size_bytes': dump_bytes,
            **baseline,
        },
        'files': file_entries,
        'dotenv_keys_present': _collect_dotenv_key_status(),
        'exclusions': EXPLICIT_EXCLUSIONS,
        'metrics': {
            'backup_duration_sec': total_dur,
            'dump_duration_sec': dump_dur,
            'files_duration_sec': files_dur,
            'db_dump_bytes': dump_bytes,
            'files_total_bytes': files_total_bytes,
            'total_bytes': dump_bytes + files_total_bytes,
            'file_count': len(file_entries),
        },
    }
    manifest_path = target_dir / 'manifest.json'
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True).encode('utf-8')
    manifest_path.write_bytes(manifest_bytes)
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
    (target_dir / 'manifest.sha256').write_text(f'{manifest_sha}  manifest.json\n', encoding='ascii')

    return {'backup_dir': str(target_dir), 'manifest_sha256': manifest_sha, 'manifest': manifest}


def verify_backup(backup_dir: Path, *, pg_bin: Path | None = None) -> dict[str, Any]:
    """Verify manifest integrity, dump readability (`pg_restore --list`), and all file SHA-256 checksums."""
    bdir = backup_dir.resolve()
    manifest_path = bdir / 'manifest.json'
    if not manifest_path.exists():
        raise RuntimeError(f'校验失败：缺少 manifest.json ({manifest_path})。')

    manifest_sha_path = bdir / 'manifest.sha256'
    actual_manifest_sha, _ = _sha256_file(manifest_path)
    if manifest_sha_path.exists():
        expected_manifest_sha = manifest_sha_path.read_text(encoding='ascii').strip().split()[0].lower()
        if actual_manifest_sha.lower() != expected_manifest_sha:
            raise RuntimeError(
                f'校验失败：manifest.json SHA-256 不匹配（期望 {expected_manifest_sha}，实际 {actual_manifest_sha}）。'
            )

    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    errors: list[str] = []

    # 1. Verify database dump checksum & archive listability
    db_info = manifest.get('database') or {}
    dump_rel = _validate_rel_path(str(db_info.get('file') or 'database.dump'))
    dump_path = bdir / dump_rel
    if not dump_path.exists():
        errors.append(f'缺少数据库备份文件：{dump_path}')
    else:
        actual_sha, actual_size = _sha256_file(dump_path)
        if actual_size != int(db_info.get('size_bytes') or -1):
            errors.append(f'database.dump 大小不匹配（期望 {db_info.get("size_bytes")}，实际 {actual_size}）')
        if actual_sha.lower() != str(db_info.get('sha256') or '').lower():
            errors.append('database.dump SHA-256 校验失败（文件可能损坏或被篡改）')
        pg_dir = pg_bin or find_pg_bin()
        res = subprocess.run(
            [_pg_tool(pg_dir, 'pg_restore'), '--list', str(dump_path)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if res.returncode != 0:
            errors.append(f'pg_restore --list 无法读取备份归档：{res.stderr or res.stdout}')

    # 2. Verify every application file checksum & size
    files_dir = bdir / 'files'
    checked_files = 0
    for item in manifest.get('files') or []:
        rel = _validate_rel_path(str(item['rel_path']))
        fpath = files_dir / rel
        if not fpath.exists():
            errors.append(f'缺少应用文件：{rel}')
            continue
        fsha, fsz = _sha256_file(fpath)
        if fsz != int(item['size_bytes']):
            errors.append(f'文件大小不匹配：{rel}（期望 {item["size_bytes"]}，实际 {fsz}）')
        if fsha.lower() != str(item['sha256']).lower():
            errors.append(f'文件 SHA-256 校验失败：{rel}')
        checked_files += 1

    if errors:
        raise RuntimeError('备份完整性校验失败：\n- ' + '\n- '.join(errors))

    return {
        'ok': True,
        'backup_dir': str(bdir),
        'manifest_sha256': actual_manifest_sha,
        'checked_files': checked_files,
        'app_version': manifest.get('app_version'),
        'alembic_revision': db_info.get('alembic_revision'),
    }


def drill_restore(
    *,
    backup_dir: Path,
    restore_files_dir: Path | None = None,
    pg_bin: Path | None = None,
    temp_root: str | None = None,
    keep_restored_files: bool = False,
) -> dict[str, Any]:
    """Restore backup strictly into a brand-new ephemeral isolated cluster and empty directory,
    then reconcile table counts, per-owner baselines, and file checksums.
    """
    pg_dir = pg_bin or find_pg_bin()
    t0 = time.monotonic()
    verify_res = verify_backup(backup_dir, pg_bin=pg_dir)
    manifest = json.loads((backup_dir / 'manifest.json').read_text(encoding='utf-8'))

    if restore_files_dir is not None:
        files_target = restore_files_dir.resolve()
        _assert_not_pgdata(files_target, 'restore_files_dir')
        try:
            files_target.relative_to(DEFAULT_UPLOADS_DIR.resolve())
            raise RuntimeError('安全阻断：恢复演练目标目录不能位于日常 uploads 目录内！')
        except ValueError:
            pass
        if files_target.exists() and any(files_target.iterdir()):
            raise RuntimeError(f'安全阻断：恢复演练目标目录必须为空（当前非空: {files_target}）。')
        files_target.mkdir(parents=True, exist_ok=True)
        owns_files_dir = False
    else:
        files_target = Path(tempfile.mkdtemp(prefix='restore_drill_files_'))
        owns_files_dir = True

    ascii_root, _ = resolve_ascii_safe_temp_root(temp_root)
    port = pick_free_loopback_port()
    cluster = IsolatedPostgresCluster(pg_bin=pg_dir, temp_root=ascii_root, port=port)
    stopped = False
    removed = False
    try:
        db_url = cluster.start()
        ok, reason = validate_safe_test_database_url(db_url, source_name='restore drill cluster URL')
        if not ok:
            raise RuntimeError(reason)

        # Verify actual connected data_directory matches our brand-new cluster BEFORE restoring!
        import psycopg
        with psycopg.connect(
            host='127.0.0.1',
            port=cluster.port,
            user=cluster.user,
            password=cluster.password,
            dbname=cluster.dbname,
            connect_timeout=5,
            autocommit=True,
        ) as conn:
            actual_dd = str(conn.execute('SHOW data_directory').fetchone()[0])
            if _canonical_path_key(actual_dd) != _canonical_path_key(cluster.data_dir):
                raise RuntimeError('安全阻断：恢复目标 data_directory 与本次新建隔离集群不一致！')

        # 1. Restore database dump
        db_t0 = time.monotonic()
        dump_path = backup_dir / manifest['database']['file']
        rest_env = _strip_libpq_env(os.environ)
        rest_env['PGPASSWORD'] = cluster.password
        res = subprocess.run(
            [
                _pg_tool(pg_dir, 'pg_restore'),
                '--no-owner',
                '--no-acl',
                '--exit-on-error',
                '--host', '127.0.0.1',
                '--port', str(cluster.port),
                '--username', cluster.user,
                '--dbname', cluster.dbname,
                str(dump_path),
            ],
            capture_output=True,
            text=True,
            env=rest_env,
            timeout=300,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f'pg_restore 失败 (rc={res.returncode}): {res.stderr or res.stdout}')
        db_restore_dur = round(time.monotonic() - db_t0, 4)

        # 2. Restore application files into brand-new empty directory & re-hash
        f_t0 = time.monotonic()
        src_files_root = backup_dir / 'files'
        restored_files = 0
        for item in manifest.get('files') or []:
            rel = _validate_rel_path(str(item['rel_path']))
            src = src_files_root / rel
            dst = files_target / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            sha, sz = _sha256_file(dst)
            if sz != int(item['size_bytes']) or sha.lower() != str(item['sha256']).lower():
                raise RuntimeError(f'恢复后文件校验失败：{rel}')
            restored_files += 1
        files_restore_dur = round(time.monotonic() - f_t0, 4)

        # 3. Strict reconciliation against manifest baseline (table counts + per-owner holdings/cash/events)
        restored_baseline = _collect_db_baseline(db_url)
        orig_db = manifest['database']
        mismatches: list[str] = []
        if restored_baseline['alembic_revision'] != orig_db.get('alembic_revision'):
            mismatches.append(
                f'alembic_revision 不一致（原={orig_db.get("alembic_revision")}，恢复={restored_baseline["alembic_revision"]}）'
            )
        if restored_baseline['table_counts'] != orig_db.get('table_counts'):
            mismatches.append(
                f'table_counts 不一致（原={orig_db.get("table_counts")}，恢复={restored_baseline["table_counts"]}）'
            )
        if restored_baseline['owner_baseline'] != orig_db.get('owner_baseline'):
            mismatches.append('owner_baseline 不一致（按 owner 的持仓/事件/现金基准核对未通过）')
        if restored_baseline['settings_summary'] != orig_db.get('settings_summary'):
            mismatches.append(
                f'settings_summary 不一致（原={orig_db.get("settings_summary")}，恢复={restored_baseline["settings_summary"]}）'
            )
        if mismatches:
            raise RuntimeError('恢复演练对账失败：\n- ' + '\n- '.join(mismatches))

        return {
            'ok': True,
            'verified': verify_res,
            'reconciled_owners': sorted(restored_baseline['owner_baseline'].keys()),
            'restored_files': restored_files,
            'table_counts': restored_baseline['table_counts'],
            'metrics': {
                'total_restore_sec': round(time.monotonic() - t0, 4),
                'db_restore_sec': db_restore_dur,
                'files_restore_sec': files_restore_dur,
                'restored_db_size_bytes': restored_baseline['db_size_bytes'],
            },
        }
    finally:
        stopped, removed = cluster.cleanup(keep_dir=False)
        if owns_files_dir and not keep_restored_files:
            shutil.rmtree(files_target, ignore_errors=True)
        if not stopped:
            raise RuntimeError(f'警告：隔离恢复集群未能确认停止，保留目录 {cluster.base_dir}！')


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description='A0 本地一致性备份、完整性校验、隔离恢复演练与基准采集工具。')
    sub = p.add_subparsers(dest='cmd', required=True)

    pb = sub.add_parser('backup', help='执行 pg_dump 一致性全备 + 应用文件备份 + manifest/SHA-256。')
    pb.add_argument('--db-url', default=None, help='源数据库 URL（默认只读读取 .env DATABASE_URL）。')
    pb.add_argument('--out-dir', default=None, help='备份输出目录（默认 var/private/backups/backup_*）。')
    pb.add_argument('--uploads-dir', default=str(DEFAULT_UPLOADS_DIR), help='上传/原始凭证目录。')
    pb.add_argument('--data-sources-dir', default=str(DEFAULT_DATA_SOURCES_DIR), help='原始数据源文件目录（data/sources）。')
    pb.add_argument('--supplements-file', default=str(DEFAULT_SUPPLEMENTS_FILE), help='补充交易日历 JSON。')
    pb.add_argument('--pg-bin', default=None, help='PostgreSQL bin 目录。')
    pb.add_argument('--allow-custom-dir', action='store_true', help='允许将备份写入 var/private 之外的指定目录（测试用）。')

    pv = sub.add_parser('verify', help='校验 manifest.sha256、pg_restore --list 与全部文件 SHA-256。')
    pv.add_argument('--backup-dir', required=True, help='备份目录。')
    pv.add_argument('--pg-bin', default=None, help='PostgreSQL bin 目录。')

    pd = sub.add_parser('drill-restore', help='仅恢复到新建隔离临时集群与新空目录，并按 owner 核对基准。')
    pd.add_argument('--backup-dir', required=True, help='备份目录。')
    pd.add_argument('--restore-files-dir', default=None, help='新空文件恢复目录（默认自动临时创建并在结束后删除）。')
    pd.add_argument('--pg-bin', default=None, help='PostgreSQL bin 目录。')
    pd.add_argument('--temp-root', default=None, help='临时集群父目录。')
    pd.add_argument('--keep-restored-files', action='store_true', help='保留临时恢复文件目录用于人工核查。')

    pbase = sub.add_parser('baseline', help='以严格 READ ONLY 事务采集数据库容量与按 owner 业务基准。')
    pbase.add_argument('--db-url', default=None, help='源数据库 URL（默认只读读取 .env DATABASE_URL）。')
    pbase.add_argument('--out', default=None, help='输出 JSON 文件路径（省略则打印到 stdout）。')
    return p


def main(argv: list[str] | None = None) -> int:
    ns = _build_parser().parse_args(argv)
    if ns.cmd == 'backup':
        db_url = ns.db_url or read_daily_database_url()
        if not db_url:
            raise RuntimeError('未找到数据库 URL，请配置 .env 或显式传入 --db-url。')
        res = run_backup(
            db_url=db_url,
            out_dir=Path(ns.out_dir) if ns.out_dir else None,
            uploads_dir=Path(ns.uploads_dir),
            data_sources_dir=Path(ns.data_sources_dir),
            supplements_file=Path(ns.supplements_file),
            pg_bin=find_pg_bin(ns.pg_bin),
            allow_custom_dir=ns.allow_custom_dir,
        )
        print(json.dumps({
            'ok': True,
            'backup_dir': res['backup_dir'],
            'manifest_sha256': res['manifest_sha256'],
            'metrics': res['manifest']['metrics'],
        }, ensure_ascii=False, indent=2))
        return 0

    if ns.cmd == 'verify':
        res = verify_backup(Path(ns.backup_dir), pg_bin=find_pg_bin(ns.pg_bin))
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if ns.cmd == 'drill-restore':
        res = drill_restore(
            backup_dir=Path(ns.backup_dir),
            restore_files_dir=Path(ns.restore_files_dir) if ns.restore_files_dir else None,
            pg_bin=find_pg_bin(ns.pg_bin),
            temp_root=ns.temp_root,
            keep_restored_files=ns.keep_restored_files,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if ns.cmd == 'baseline':
        db_url = ns.db_url or read_daily_database_url()
        if not db_url:
            raise RuntimeError('未找到数据库 URL，请配置 .env 或显式传入 --db-url。')
        res = _collect_db_baseline(db_url)
        txt = json.dumps(res, ensure_ascii=False, indent=2, sort_keys=True)
        if ns.out:
            out_p = Path(ns.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(txt, encoding='utf-8')
            print(json.dumps({'ok': True, 'out': str(out_p)}, ensure_ascii=False))
        else:
            print(txt)
        return 0

    return 1
