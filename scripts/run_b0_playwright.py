"""Ephemeral isolated runner for the B0 Playwright browser regression suite.

Reuses `IsolatedPostgresCluster` from `scripts/run_isolated_tests.py` so it gets:
- Random password, exclusive temp directory, `SHOW data_directory` verification,
  and safe stop that refuses deleting the directory if shutdown fails.
- Zero possibility of touching daily ports (`55432`, `8000`, `5173`, `56329`).
- Ephemeral FastAPI server with `PRIVATE` strictly redirected to the temp directory
  (`IMPORT_AUTO_WORKER=false`, `CALENDAR_AUTO_REFRESH=false`).
- Ephemeral static + `/api` proxy server serving `apps/web/dist`.
- Independent read-only DB assertion against the ephemeral PostgreSQL cluster after Playwright finishes.
"""
from __future__ import annotations

from datetime import datetime, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / 'scripts'
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from run_isolated_tests import (  # noqa: E402
    IsolatedPostgresCluster,
    _strip_libpq_env,
    find_pg_bin,
    pick_free_loopback_port,
    resolve_ascii_safe_temp_root,
)


def _wait_http(url: str, timeout_s: float = 25.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2.0) as resp:
                if resp.status < 500:
                    return
        except Exception:
            time.sleep(0.25)
    raise RuntimeError(f'Timed out waiting for {url}')


class _SpaAndApiProxy(SimpleHTTPRequestHandler):
    api_base: str = ''

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def _proxy(self) -> None:
        target = self.api_base + self.path
        length = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(length) if length > 0 else None
        handlers = {
            k: v for k, v in self.headers.items()
            if k.lower() not in {'host', 'content-length', 'connection', 'accept-encoding'}
        }
        req = urllib.request.Request(target, data=body, headers=handlers, method=self.command)
        try:
            with urllib.request.urlopen(req, timeout=30.0) as resp:
                data = resp.read()
                self.send_response(resp.status)
                for hk, hv in resp.headers.items():
                    if hk.lower() not in {'transfer-encoding', 'content-length', 'connection'}:
                        self.send_header(hk, hv)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        except urllib.error.HTTPError as err:
            data = err.read()
            self.send_response(err.code)
            for hk, hv in err.headers.items():
                if hk.lower() not in {'transfer-encoding', 'content-length', 'connection'}:
                    self.send_header(hk, hv)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith('/api/'):
            self._proxy()
            return
        if not Path(self.translate_path(self.path)).exists():
            self.path = '/index.html'
        super().do_GET()

    def do_POST(self) -> None:  # noqa: N802
        self._proxy()

    def do_PUT(self) -> None:  # noqa: N802
        self._proxy()

    def do_DELETE(self) -> None:  # noqa: N802
        self._proxy()


def _verify_ephemeral_db_state(db_url: str) -> None:
    """Independent read-only DB assertion verifying exact UTC values & isolation inside temp PG."""
    from sqlalchemy import create_engine, text
    eng = create_engine(db_url)
    try:
        with eng.connect() as conn:
            conn.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY'))
            ro = conn.execute(text('SHOW transaction_read_only')).scalar()
            assert str(ro).lower() == 'on', 'Verification connection must be read-only!'

            ev_rows = {
                r['source_id']: r['occurred_at'].astimezone(timezone.utc)
                for r in conn.execute(text('SELECT source_id, occurred_at FROM events WHERE active = 1')).mappings()
            }
            assert ev_rows.get('pw-dep-z') == datetime(2026, 10, 6, 1, 0, tzinfo=timezone.utc), f'Unexpected pw-dep-z: {ev_rows}'
            assert ev_rows.get('pw-buy-bj') == datetime(2026, 10, 6, 2, 0, tzinfo=timezone.utc), f'Unexpected pw-buy-bj: {ev_rows}'
            assert ev_rows.get('pw-buy-edt') == datetime(2026, 10, 7, 2, 0, tzinfo=timezone.utc), f'Unexpected pw-buy-edt: {ev_rows}'
            assert ev_rows.get('pw-auto-dep') == datetime(2026, 10, 9, 1, 0, tzinfo=timezone.utc), f'Unexpected pw-auto-dep: {ev_rows}'
            assert ev_rows.get('pw-auto-buy') == datetime(2026, 10, 9, 2, 0, tzinfo=timezone.utc), f'Unexpected pw-auto-buy: {ev_rows}'
            assert 'pw-sell-bad' not in ev_rows, f'Unowned sell should NOT be posted: {ev_rows}'
            assert len(ev_rows) == 5, f'Expected exactly 5 active events, got {len(ev_rows)}: {ev_rows}'

            act_row = conn.execute(text("SELECT value FROM settings WHERE key = 'pos_actions:b0_e2e_owner'")).scalar()
            acts = act_row if isinstance(act_row, list) else (act_row.get('items', []) if isinstance(act_row, dict) else [])
            active_tsla = [a for a in acts if a.get('symbol') == 'TSLA' and not a.get('reverted')]
            reverted_tsla = [a for a in acts if a.get('symbol') == 'TSLA' and a.get('reverted')]
            assert len(active_tsla) == 1, f'Expected 1 active TSLA pos_action, got {len(active_tsla)}'
            assert len(reverted_tsla) == 1, f'Expected 1 reverted TSLA pos_action, got {len(reverted_tsla)}'
            conn.rollback()
    finally:
        eng.dispose()
    print('[b0-e2e] Independent read-only ephemeral DB assertion PASSED.', flush=True)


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
    private_dir: Path | None = None
    api_proc = None
    httpd = None
    pg_stopped = False

    try:
        db_url = cluster.start()
        pg_port = cluster.port
        api_port = pick_free_loopback_port({pg_port})
        web_port = pick_free_loopback_port({pg_port, api_port})
        private_dir = cluster.base_dir / 'private'
        private_dir.mkdir(parents=True, exist_ok=True)

        api_base = f'http://127.0.0.1:{api_port}'
        web_base = f'http://127.0.0.1:{web_port}'

        # Start ephemeral FastAPI with PRIVATE strictly redirected into temp dir
        api_env = _strip_libpq_env(os.environ.copy())
        api_env['PYTHONPATH'] = str(ROOT / 'services' / 'api')
        api_env['DATABASE_URL'] = db_url
        api_env['B0_PRIVATE_DIR'] = str(private_dir)
        api_env['B0_API_PORT'] = str(api_port)
        api_env['IMPORT_AUTO_WORKER'] = 'false'
        api_env['CALENDAR_AUTO_REFRESH'] = 'false'
        api_env['LOCAL_OWNER'] = 'b0_e2e_owner'
        api_env['ALLOWED_ORIGINS'] = f'{web_base},{api_base}'
        py = str(ROOT / 'services' / 'api' / '.venv' / 'Scripts' / 'python.exe')
        api_boot = (
            'import os, pathlib, uvicorn; '
            'from app import config, db, main, import_jobs; '
            'p = pathlib.Path(os.environ["B0_PRIVATE_DIR"]); '
            'p.mkdir(parents=True, exist_ok=True); '
            'config.PRIVATE = p; main.PRIVATE = p; import_jobs.PRIVATE = p; '
            'db.Base.metadata.create_all(db.engine); '
            'uvicorn.run(main.app, host="127.0.0.1", port=int(os.environ["B0_API_PORT"]), log_level="warning")'
        )
        api_proc = subprocess.Popen([py, '-c', api_boot], env=api_env, cwd=ROOT / 'services' / 'api')
        _wait_http(f'{api_base}/api/health')

        # Start ephemeral static + /api proxy server serving apps/web/dist
        handler_cls = type('B0Handler', (_SpaAndApiProxy,), {'api_base': api_base})
        handler = partial(handler_cls, directory=str(dist_dir))
        httpd = ThreadingHTTPServer(('127.0.0.1', web_port), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        _wait_http(web_base)
        print(f'[b0-e2e] Ephemeral stack ready: pg=:{pg_port} api={api_base} web={web_base}', flush=True)

        npx = shutil.which('npx.cmd') or 'npx'
        pw_env = os.environ.copy()
        pw_env['B0_WEB_URL'] = web_base
        pw_env['B0_API_URL'] = api_base
        pw_env.setdefault('PLAYWRIGHT_CHANNEL', 'msedge')
        res = subprocess.run(
            [npx, 'playwright', 'test', '--config', 'tests/playwright.b0.config.ts'],
            cwd=ROOT / 'apps' / 'web',
            env=pw_env,
        )
        if res.returncode == 0:
            _verify_ephemeral_db_state(db_url)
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
            print(f'[b0-e2e] WARNING: PG stop not confirmed; refusing to delete {cluster.base_dir}', file=sys.stderr)
        elif not removed:
            print(f'[b0-e2e] WARNING: Temp dir could not be fully removed: {cluster.base_dir}', file=sys.stderr)


if __name__ == '__main__':
    raise SystemExit(main())
