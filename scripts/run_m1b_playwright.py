"""Ephemeral isolated runner for the M1b IBKR & manual-mapping Playwright E2E suite.

- Zero possibility of touching daily ports (`55432`, `8000`, `5173`, `56329`).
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

OWNER = 'm1b_e2e_owner'


def _verify_m1b_db_state(db_url: str) -> None:
    from sqlalchemy import create_engine, text
    eng = create_engine(db_url)
    try:
        with eng.connect() as conn:
            conn.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY'))
            ro = conn.execute(text('SHOW transaction_read_only')).scalar()
            assert str(ro).lower() == 'on'

            # 1. Exact 2 seeded accounts, ZERO auto-created!
            accts = [r[0] for r in conn.execute(text("SELECT id FROM accounts WHERE owner_id = :o ORDER BY id"), {'o': OWNER})]
            assert accts == ['ib_main', 'ib_sub'], f'Unexpected accounts: {accts}'

            # 2. IBKR source stayed blocked/uncommitted with l1_certified=False
            ib_row = conn.execute(
                text(
                    "SELECT s.status, v.extractor_name, v.l1_certified "
                    "FROM import_sources s JOIN import_parse_versions v "
                    "ON v.source_id = s.id AND v.version_no = s.latest_version_no "
                    "WHERE s.owner_id = :o AND s.filename = 'ibkr_en_e2e.csv'"
                ),
                {'o': OWNER},
            ).fetchone()
            assert ib_row is not None and ib_row[0] == 'blocked' and ib_row[1] == 'ibkr_activity_csv_en' and ib_row[2] is False, ib_row

            # 3. Custom multi-section source has >=3 immutable parse versions (v1 auto, v2 mapped, v3 review) & committed!
            ms = conn.execute(
                text(
                    "SELECT id, status, latest_version_no, selected_account_id "
                    "FROM import_sources WHERE owner_id = :o AND filename = 'custom_multi_e2e.csv'"
                ),
                {'o': OWNER},
            ).fetchone()
            assert ms is not None and ms[1] == 'committed' and ms[2] >= 3 and ms[3] == 'ib_sub', ms
            vers = [r[0] for r in conn.execute(text("SELECT version_no FROM import_parse_versions WHERE source_id = :s ORDER BY version_no"), {'s': ms[0]})]
            assert vers == list(range(1, ms[2] + 1)), f'Missing immutable parse versions: {vers}'

            # 4. Exactly 1 audit ingestion_mapping recorded
            map_aud = conn.execute(text("SELECT COUNT(*) FROM audit_log WHERE owner_id = :o AND action = 'ingestion_mapping'"), {'o': OWNER}).scalar()
            assert map_aud == 1, f'Expected 1 ingestion_mapping audit, got {map_aud}'

            # 5. Strictly 2 committed record_only pos_actions, zero Events, cash/snapshot untouched!
            ev_cnt = conn.execute(text("SELECT COUNT(*) FROM events WHERE owner_id = :o"), {'o': OWNER}).scalar()
            assert ev_cnt == 0
            cash = conn.execute(text("SELECT amount FROM cash_balances WHERE owner_id = :o AND currency = 'USD'"), {'o': OWNER}).scalar()
            assert Decimal(str(cash)) == Decimal('5000')
            acts = conn.execute(text("SELECT value FROM settings WHERE key = :k"), {'k': f'pos_actions:{OWNER}'}).scalar()
            act_list = acts if isinstance(acts, list) else (acts.get('items', []) if isinstance(acts, dict) else [])
            assert {a.get('external_ref') for a in act_list} == {'MAP-1', 'MAP-2'}
            assert all(a.get('record_only') is True and not a.get('reverted') for a in act_list)
            conn.rollback()
    finally:
        eng.dispose()
    print('[m1b-e2e] Independent read-only ephemeral DB assertion PASSED.', flush=True)


def main() -> int:
    dist_dir = ROOT / 'apps' / 'web' / 'dist'
    if not (dist_dir / 'index.html').is_file():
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
        api_env['M1B_PRIVATE_DIR'] = str(private_dir)
        api_env['M1B_API_PORT'] = str(api_port)
        api_env['IMPORT_AUTO_WORKER'] = 'false'
        api_env['CALENDAR_AUTO_REFRESH'] = 'false'
        api_env['LOCAL_OWNER'] = OWNER
        api_env['ALLOWED_ORIGINS'] = f'{web_base},{api_base}'
        py = str(ROOT / 'services' / 'api' / '.venv' / 'Scripts' / 'python.exe')
        api_boot = (
            'import os, pathlib, uvicorn\n'
            'from decimal import Decimal\n'
            'from app import config, db, main, import_jobs, v3_models\n'
            'from app.ingestion import routes as ing_routes\n'
            'p = pathlib.Path(os.environ["M1B_PRIVATE_DIR"])\n'
            'p.mkdir(parents=True, exist_ok=True)\n'
            'config.PRIVATE = p; main.PRIVATE = p; import_jobs.PRIVATE = p; ing_routes.PRIVATE = p\n'
            'db.Base.metadata.create_all(db.engine)\n'
            'with db.Session.begin() as s:\n'
            '    o = os.environ["LOCAL_OWNER"]\n'
            '    s.add(db.Account(id="ib_main", owner_id=o, name="IBKR 主账户", platform="IBKR", currency="USD"))\n'
            '    s.add(db.Account(id="ib_sub", owner_id=o, name="IBKR 子账户", platform="IBKR", currency="USD"))\n'
            '    s.add(v3_models.CashBalanceRow(owner_id=o, currency="USD", amount=Decimal("5000")))\n'
            '    s.add(db.Setting(key=f"portfolio_cash:{o}", value={"USD": "5000"}))\n'
            'uvicorn.run(main.app, host="127.0.0.1", port=int(os.environ["M1B_API_PORT"]), log_level="warning")\n'
        )
        api_proc = subprocess.Popen([py, '-c', api_boot], env=api_env, cwd=ROOT / 'services' / 'api')
        _wait_http(f'{api_base}/api/health')

        handler_cls = type(
            'M1bHandler',
            (_SpaAndApiProxy,),
            {'api_base': api_base, 'do_PATCH': lambda self: self._proxy()},
        )
        handler = partial(handler_cls, directory=str(dist_dir))
        httpd = ThreadingHTTPServer(('127.0.0.1', web_port), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        _wait_http(web_base)
        print(f'[m1b-e2e] Ephemeral stack ready: pg=:{pg_port} api={api_base} web={web_base}', flush=True)

        npx = shutil.which('npx.cmd') or 'npx'
        pw_env = os.environ.copy()
        pw_env['M1B_WEB_URL'] = web_base
        pw_env['M1B_API_URL'] = api_base
        rc = subprocess.call(
            [npx, 'playwright', 'test', '--config=tests/playwright.m1b.config.ts'],
            cwd=ROOT / 'apps' / 'web',
            env=pw_env,
        )
        if rc != 0:
            return rc
        _verify_m1b_db_state(db_url)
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
