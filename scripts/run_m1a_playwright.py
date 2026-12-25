"""Ephemeral isolated runner for the M1a IngestionWorkbench Playwright E2E suite.

- Zero possibility of touching daily ports (`55432`, `8000`, `5173`, `56329`).
- Seeds dual same-platform/currency accounts (`IBKR` USD), 1 manual snapshot (`AAPL`), and
  1 cash balance (`USD 5000`) to prove zero unintended mutation across bad files, cancel,
  `record_only` commit, and retract.
- Verifies final DB state via independent read-only `REPEATABLE READ READ ONLY` connection.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from functools import partial
from http.server import ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / 'scripts'
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from run_b0_playwright import _SpaAndApiProxy, _wait_http  # noqa: E402
from run_isolated_tests import (  # noqa: E402
    IsolatedPostgresCluster,
    _strip_libpq_env,
    find_pg_bin,
    pick_free_loopback_port,
    resolve_ascii_safe_temp_root,
)

OWNER = 'm1a_e2e_owner'


def _verify_m1a_db_state(db_url: str) -> None:
    from sqlalchemy import create_engine, text
    eng = create_engine(db_url)
    try:
        with eng.connect() as conn:
            conn.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY'))
            ro = conn.execute(text('SHOW transaction_read_only')).scalar()
            assert str(ro).lower() == 'on', 'Verification connection must be read-only!'

            # 1. Exact accounts count: only the 2 seeded accounts, ZERO orphan accounts created!
            accts = list(conn.execute(text("SELECT id, platform, currency FROM accounts WHERE owner_id = :o ORDER BY id"), {'o': OWNER}))
            assert [r[0] for r in accts] == ['ibkr_main', 'ibkr_sub'], f'Unexpected accounts: {accts}'

            # 2. Zero ledger Event rows created
            ev_cnt = conn.execute(text("SELECT COUNT(*) FROM events WHERE owner_id = :o"), {'o': OWNER}).scalar()
            assert ev_cnt == 0, f'Expected 0 events, got {ev_cnt}'

            # 3. Cash balance (both v3 table & legacy setting) & manual snapshot completely untouched!
            cash = conn.execute(text("SELECT amount FROM cash_balances WHERE owner_id = :o AND currency = 'USD'"), {'o': OWNER}).scalar()
            assert cash is not None and Decimal(str(cash)) == Decimal('5000'), f'Cash mutated: {cash}'
            cash_s = conn.execute(text("SELECT value FROM settings WHERE key = :k"), {'k': f'portfolio_cash:{OWNER}'}).scalar()
            assert isinstance(cash_s, dict) and Decimal(str(cash_s.get('USD'))) == Decimal('5000'), f'Legacy cash mutated: {cash_s}'
            snap = conn.execute(
                text("SELECT quantity, value FROM manual_snapshots WHERE owner_id = :o AND symbol = 'AAPL' ORDER BY created_at DESC LIMIT 1"),
                {'o': OWNER},
            ).fetchone()
            assert snap is not None and Decimal(str(snap[0])) == Decimal('5') and Decimal(str(snap[1])) == Decimal('1000'), f'Snapshot mutated: {snap}'

            # 4. Sources: cancelled draft + retracted combined source (corrupt PDF created ZERO source!)
            srcs = {
                r[0]: (r[1], r[2], r[3])
                for r in conn.execute(
                    text("SELECT filename, status, selected_account_id, active_commit_group_id FROM import_sources WHERE owner_id = :o"),
                    {'o': OWNER},
                )
            }
            assert set(srcs.keys()) == {'cancel_me.csv', 'm1a_combined_e2e.csv'}, f'Unexpected sources: {srcs}'
            assert srcs['cancel_me.csv'][0] == 'cancelled' and srcs['cancel_me.csv'][2] is None
            assert srcs['m1a_combined_e2e.csv'][0] == 'retracted' and srcs['m1a_combined_e2e.csv'][1] == 'ibkr_sub'
            grp_id = srcs['m1a_combined_e2e.csv'][2]
            assert grp_id

            # 5. Commit group & items all retracted/reverted
            grp_status = conn.execute(text("SELECT status FROM import_commit_groups WHERE id = :g"), {'g': grp_id}).scalar()
            assert grp_status == 'retracted'
            item_statuses = [r[0] for r in conn.execute(text("SELECT status FROM import_commit_items WHERE commit_group_id = :g"), {'g': grp_id})]
            assert len(item_statuses) == 2 and all(st == 'reverted' for st in item_statuses), f'Bad item statuses: {item_statuses}'

            # 6. Latest parse version rows: immutable UTC, date-only NOT fabricated 15:00, missing fee IS NULL!
            pv_id = conn.execute(
                text(
                    "SELECT id FROM import_parse_versions WHERE source_id = ("
                    "  SELECT id FROM import_sources WHERE owner_id = :o AND filename = 'm1a_combined_e2e.csv'"
                    ") ORDER BY version_no DESC LIMIT 1"
                ),
                {'o': OWNER},
            ).scalar()
            rows = list(conn.execute(
                text(
                    "SELECT external_ref, role, fee, fee_missing, time_precision, occurred_at_utc, has_explicit_tz "
                    "FROM import_source_rows WHERE parse_version_id = :p"
                ),
                {'p': pv_id},
            ))
            roles = {}
            by_ref = {}
            for ext_ref, role, fee, fee_miss, prec, utc_dt, has_exp in rows:
                roles[role] = roles.get(role, 0) + 1
                if ext_ref:
                    by_ref[ext_ref] = (fee, fee_miss, prec, utc_dt, has_exp)
            assert roles == {'trade': 3, 'verification': 1, 'excluded': 1}, f'Unexpected coverage buckets: {roles}'
            assert by_ref['REF-1'][3].astimezone(timezone.utc) == datetime(2026, 10, 6, 2, 0, tzinfo=timezone.utc)
            assert by_ref['REF-1'][4] is True
            assert by_ref['REF-2'][0] is None and by_ref['REF-2'][1] is True
            assert by_ref['REF-DATE'][2] == 'date' and by_ref['REF-DATE'][3] is None

            # 7. pos_actions: both REF-1 & REF-2 kept (no minute-merge!), both reverted, REF-2 fee is None!
            acts = conn.execute(text("SELECT value FROM settings WHERE key = :k"), {'k': f'pos_actions:{OWNER}'}).scalar()
            act_list = acts if isinstance(acts, list) else (acts.get('items', []) if isinstance(acts, dict) else [])
            assert len(act_list) == 2, f'Expected 2 actions, got {act_list}'
            act_by_ref = {a.get('external_ref'): a for a in act_list}
            assert set(act_by_ref.keys()) == {'REF-1', 'REF-2'}
            assert all(a.get('reverted') is True and a.get('record_only') is True for a in act_list)
            assert act_by_ref['REF-2']['fee'] is None and act_by_ref['REF-2']['fee_missing'] is True
            assert act_by_ref['REF-1']['fee'] == '1' and act_by_ref['REF-1']['fee_missing'] is False
            conn.rollback()
    finally:
        eng.dispose()
    print('[m1a-e2e] Independent read-only ephemeral DB assertion PASSED.', flush=True)


def main() -> int:
    dist_dir = ROOT / 'apps' / 'web' / 'dist'
    if not (dist_dir / 'index.html').is_file():
        print('Building apps/web/dist first...', flush=True)
        npm = shutil.which('npm.cmd') or 'npm'
        subprocess.run([npm, 'run', 'build'], cwd=ROOT / 'apps' / 'web', check=True)

    pg_bin = find_pg_bin()
    base_tmp, _note = resolve_ascii_safe_temp_root()
    pg_port = pick_free_loopback_port()
    cluster = IsolatedPostgresCluster(pg_bin=pg_bin, temp_root=base_tmp, port=pg_port)
    api_proc = None
    httpd = None

    try:
        db_url = cluster.start()
        pg_port = cluster.port
        api_port = pick_free_loopback_port({pg_port})
        web_port = pick_free_loopback_port({pg_port, api_port})
        private_dir = cluster.base_dir / 'private'
        private_dir.mkdir(parents=True, exist_ok=True)

        api_base = f'http://127.0.0.1:{api_port}'
        web_base = f'http://127.0.0.1:{web_port}'

        api_env = _strip_libpq_env(os.environ.copy())
        api_env['PYTHONPATH'] = str(ROOT / 'services' / 'api')
        api_env['DATABASE_URL'] = db_url
        api_env['M1A_PRIVATE_DIR'] = str(private_dir)
        api_env['M1A_API_PORT'] = str(api_port)
        api_env['IMPORT_AUTO_WORKER'] = 'false'
        api_env['CALENDAR_AUTO_REFRESH'] = 'false'
        api_env['LOCAL_OWNER'] = OWNER
        api_env['ALLOWED_ORIGINS'] = f'{web_base},{api_base}'
        py = str(ROOT / 'services' / 'api' / '.venv' / 'Scripts' / 'python.exe')
        api_boot = (
            'import os, pathlib, uvicorn\n'
            'from datetime import datetime, timezone\n'
            'from decimal import Decimal\n'
            'from app import config, db, main, import_jobs, v3_models\n'
            'from app.ingestion import routes as ing_routes\n'
            'p = pathlib.Path(os.environ["M1A_PRIVATE_DIR"])\n'
            'p.mkdir(parents=True, exist_ok=True)\n'
            'config.PRIVATE = p; main.PRIVATE = p; import_jobs.PRIVATE = p; ing_routes.PRIVATE = p\n'
            'db.Base.metadata.create_all(db.engine)\n'
            'with db.Session.begin() as s:\n'
            '    o = os.environ["LOCAL_OWNER"]\n'
            '    s.add(db.Account(id="ibkr_main", owner_id=o, name="IBKR 主账户", platform="IBKR", currency="USD"))\n'
            '    s.add(db.Account(id="ibkr_sub", owner_id=o, name="IBKR 子账户", platform="IBKR", currency="USD"))\n'
            '    s.add(v3_models.CashBalanceRow(owner_id=o, currency="USD", amount=Decimal("5000")))\n'
            '    s.add(db.Setting(key=f"portfolio_cash:{o}", value={"USD": "5000"}))\n'
            '    s.add(db.ManualSnapshot(owner_id=o, account_id="ibkr_main", symbol="AAPL", value=Decimal("1000"), '
            'profit=Decimal("100"), cost=Decimal("900"), quantity=Decimal("5"), profit_kind="total", '
            'asset_type="stock", market="US", market_symbol="AAPL", note="seed", archived=False, '
            'as_of=datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)))\n'
            'uvicorn.run(main.app, host="127.0.0.1", port=int(os.environ["M1A_API_PORT"]), log_level="warning")\n'
        )
        api_proc = subprocess.Popen([py, '-c', api_boot], env=api_env, cwd=ROOT / 'services' / 'api')
        _wait_http(f'{api_base}/api/health')

        handler_cls = type(
            'M1aHandler',
            (_SpaAndApiProxy,),
            {'api_base': api_base, 'do_PATCH': lambda self: self._proxy()},
        )
        handler = partial(handler_cls, directory=str(dist_dir))
        httpd = ThreadingHTTPServer(('127.0.0.1', web_port), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        _wait_http(web_base)
        print(f'[m1a-e2e] Ephemeral stack ready: pg=:{pg_port} api={api_base} web={web_base}', flush=True)

        npx = shutil.which('npx.cmd') or 'npx'
        pw_env = os.environ.copy()
        pw_env['M1A_WEB_URL'] = web_base
        pw_env['M1A_API_URL'] = api_base
        rc = subprocess.call(
            [npx, 'playwright', 'test', '--config=tests/playwright.m1a.config.ts'],
            cwd=ROOT / 'apps' / 'web',
            env=pw_env,
        )
        if rc != 0:
            return rc
        _verify_m1a_db_state(db_url)
        return 0
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if api_proc is not None:
            api_proc.terminate()
            try:
                api_proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                api_proc.kill()
        cluster.stop()


if __name__ == '__main__':
    raise SystemExit(main())
