"""Ephemeral isolated runner for the B2 Playwright product UX regression suite.

Reuses `IsolatedPostgresCluster` from `scripts/run_isolated_tests.py` and the
loopback SPA+API proxy from `scripts/run_b0_playwright.py`:
- Zero possibility of touching daily ports (`55432`, `8000`, `5173`, `56329`).
- Redirects `PRIVATE` strictly to temp directory (`IMPORT_AUTO_WORKER=false`, `CALENDAR_AUTO_REFRESH=false`).
- Verifies final DB state via independent read-only REPEATABLE READ connection.
"""
from __future__ import annotations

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


def _verify_b2_db_state(db_url: str) -> None:
    from sqlalchemy import create_engine, text
    eng = create_engine(db_url)
    try:
        with eng.connect() as conn:
            conn.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY'))
            ro = conn.execute(text('SHOW transaction_read_only')).scalar()
            assert str(ro).lower() == 'on', 'Verification connection must be read-only!'

            act_row = conn.execute(text("SELECT value FROM settings WHERE key = 'pos_actions:b2_e2e_owner'")).scalar()
            acts = act_row if isinstance(act_row, list) else (act_row.get('items', []) if isinstance(act_row, dict) else [])
            reverted_ro = [a for a in acts if a.get('record_only') and a.get('reverted')]
            assert len(reverted_ro) >= 1, f'Expected retracted record_only action, got {acts}'

            in_transit_left = [a for a in acts if not a.get('reverted') and a.get('settlement_status') == 'in_transit']
            assert len(in_transit_left) == 0, f'Expected all in-transit actions settled, got {in_transit_left}'

            reverted_manual = [a for a in acts if not a.get('record_only') and a.get('reverted')]
            assert len(reverted_manual) >= 1, f'Expected >=1 reverted manual action, got {acts}'
            conn.rollback()
    finally:
        eng.dispose()
    print('[b2-e2e] Independent read-only ephemeral DB assertion PASSED.', flush=True)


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
        api_env['B2_PRIVATE_DIR'] = str(private_dir)
        api_env['B2_API_PORT'] = str(api_port)
        api_env['IMPORT_AUTO_WORKER'] = 'false'
        api_env['CALENDAR_AUTO_REFRESH'] = 'false'
        api_env['LOCAL_OWNER'] = 'b2_e2e_owner'
        api_env['ALLOWED_ORIGINS'] = f'{web_base},{api_base}'
        py = str(ROOT / 'services' / 'api' / '.venv' / 'Scripts' / 'python.exe')
        api_boot = (
            'import os, pathlib, uvicorn; '
            'from app import config, db, fx, main, import_jobs; '
            'p = pathlib.Path(os.environ["B2_PRIVATE_DIR"]); '
            'p.mkdir(parents=True, exist_ok=True); '
            'config.PRIVATE = p; main.PRIVATE = p; import_jobs.PRIVATE = p; '
            'db.Base.metadata.create_all(db.engine); '
            'stamp = db.now().isoformat(); '
            's_fx = {"base": "USD", "rates": {"USD": "1", "CNY": "7.20", "HKD": "7.80", "USDT": "1", "USDC": "1"}, '
            '"source": "E2E Synthetic FX", "as_of": stamp, "fetched_at": stamp, "stale": False, "error": None}; '
            'db.Session.begin().__enter__().merge(db.Setting(key=fx.FX_CACHE_KEY, value=s_fx)) if False else None; '
            'exec("with db.Session.begin() as _s:\\n _s.merge(db.Setting(key=fx.FX_CACHE_KEY, value=s_fx))"); '
            'uvicorn.run(main.app, host="127.0.0.1", port=int(os.environ["B2_API_PORT"]), log_level="warning")'
        )
        api_proc = subprocess.Popen([py, '-c', api_boot], env=api_env, cwd=ROOT / 'services' / 'api')
        _wait_http(f'{api_base}/api/health')

        handler_cls = type(
            'B2Handler',
            (_SpaAndApiProxy,),
            {'api_base': api_base, 'do_PATCH': lambda self: self._proxy()},
        )
        handler = partial(handler_cls, directory=str(dist_dir))
        httpd = ThreadingHTTPServer(('127.0.0.1', web_port), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        _wait_http(web_base)
        print(f'[b2-e2e] Ephemeral stack ready: pg=:{pg_port} api={api_base} web={web_base}', flush=True)

        npx = shutil.which('npx.cmd') or 'npx'
        pw_env = os.environ.copy()
        pw_env['B2_WEB_URL'] = web_base
        pw_env['B2_API_URL'] = api_base
        pw_env['B2_DB_URL'] = db_url
        pw_env['B2_PY'] = py
        pw_env.setdefault('PLAYWRIGHT_CHANNEL', 'msedge')
        res = subprocess.run(
            [npx, 'playwright', 'test', '--config', 'tests/playwright.b2.config.ts'],
            cwd=ROOT / 'apps' / 'web',
            env=pw_env,
        )
        if res.returncode == 0:
            _verify_b2_db_state(db_url)
        return res.returncode
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if api_proc is not None:
            api_proc.terminate()
            try:
                api_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                api_proc.kill()
        stopped, removed = cluster.cleanup()
        if not stopped:
            print(f'[b2-e2e] WARNING: PG stop not confirmed; refusing to delete {cluster.base_dir}', file=sys.stderr)
        elif not removed:
            print(f'[b2-e2e] WARNING: Temp dir could not be fully removed: {cluster.base_dir}', file=sys.stderr)


if __name__ == '__main__':
    raise SystemExit(main())
