"""Isolated startup & health-check tests for `scripts/launch_platform.ps1` using local mock HTTP servers.

Never connects to the daily PostgreSQL database, never starts real platform services on 8000/5173,
and never opens a browser.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from uuid import uuid4

import pytest

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Windows PowerShell launcher only')

ROOT = Path(__file__).resolve().parents[1]
LAUNCH_SCRIPT = ROOT / 'scripts' / 'launch_platform.ps1'
EXPECTED_VERSION = (ROOT / 'VERSION').read_text(encoding='utf-8').strip()
EXPECTED_WEB_HTML = (ROOT / 'apps' / 'web' / 'index.html').read_text(encoding='utf-8')


def _start_mock_server(handler_cls) -> tuple[HTTPServer, threading.Thread, int]:
    srv = HTTPServer(('127.0.0.1', 0), handler_cls)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
    t.start()
    return srv, t, port


def _run_ps(ps_snippet: str, timeout: int = 20) -> subprocess.CompletedProcess[str]:
    script_escaped = str(LAUNCH_SCRIPT).replace("'", "''")
    full = f". '{script_escaped}' -FunctionsOnly\n{ps_snippet}\n"
    return subprocess.run(
        ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', full],
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=str(ROOT),
    )


def test_launcher_cold_start_retry_succeeds_after_warmup():
    """Cold start: API returns 503 twice then valid 200 JSON; Web returns 503 once then real index.html."""
    state = {'api_hits': 0, 'web_hits': 0}

    class ApiHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            state['api_hits'] += 1
            if self.path != '/api/health':
                self.send_response(404)
                self.end_headers()
                return
            if state['api_hits'] <= 2:
                self.send_response(503)
                self.end_headers()
                return
            body = json.dumps({
                'status': 'ok',
                'mode': 'local-single-user',
                'version': EXPECTED_VERSION,
                'database': 'postgresql',
            }).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    class WebHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            state['web_hits'] += 1
            if state['web_hits'] <= 1:
                self.send_response(503)
                self.end_headers()
                return
            body = EXPECTED_WEB_HTML.encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    api_srv, _, api_port = _start_mock_server(ApiHandler)
    web_srv, _, web_port = _start_mock_server(WebHandler)
    try:
        res = _run_ps(
            f"$title = Get-ExpectedWebTitle -ProjectRoot '{str(ROOT).replace(chr(39), chr(39)*2)}'\n"
            f"$r = Wait-PlatformReady -ApiPort {api_port} -WebPort {web_port} "
            f"-ExpectedVersion '{EXPECTED_VERSION}' -ExpectedWebTitle $title "
            f"-TimeoutSec 8 -PollIntervalMs 150 -HttpTimeoutMs 2000\n"
            f"Write-Output \"READY=$($r.ApiReady),$($r.WebReady)\""
        )
        assert res.returncode == 0, f'stdout={res.stdout}\nstderr={res.stderr}'
        assert 'READY=True,True' in res.stdout
    finally:
        api_srv.shutdown()
        web_srv.shutdown()


def test_launcher_rejects_wrong_services_redirects_and_other_vite_apps():
    """Wrong API (302 redirect / wrong mode) and generic Vite app (wrong title) MUST be rejected fast."""
    class RedirectApiHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header('Location', '/other')
            self.end_headers()

        def log_message(self, *args):
            pass

    class OtherViteWebHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'<!doctype html><html><head><title>Some Other Vite App</title></head><body><script type="module" src="/src/main.tsx"></script></body></html>'
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    class ValidApiHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({'status': 'ok', 'mode': 'local-single-user', 'version': EXPECTED_VERSION}).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    redir_srv, _, redir_port = _start_mock_server(RedirectApiHandler)
    other_vite_srv, _, other_vite_port = _start_mock_server(OtherViteWebHandler)
    valid_api_srv, _, valid_api_port = _start_mock_server(ValidApiHandler)
    try:
        # 1) Redirecting API (302) MUST NOT be followed and MUST fail fast when pre-existing!
        t0 = time.monotonic()
        res_api = _run_ps(
            f"$title = Get-ExpectedWebTitle -ProjectRoot '{str(ROOT).replace(chr(39), chr(39)*2)}'\n"
            f"Wait-PlatformReady -ApiPort {redir_port} -WebPort {other_vite_port} "
            f"-ExpectedVersion '{EXPECTED_VERSION}' -ExpectedWebTitle $title "
            f"-TimeoutSec 15 -PollIntervalMs 150 -ApiPreExisting $true -WebPreExisting $true"
        )
        assert res_api.returncode != 0
        assert (time.monotonic() - t0) < 10.0
        assert 'Wrong service' in (res_api.stderr + res_api.stdout)

        # 2) Generic Vite app with `src="/src/main.tsx"` but WRONG title MUST be rejected fast!
        t1 = time.monotonic()
        res_web = _run_ps(
            f"$title = Get-ExpectedWebTitle -ProjectRoot '{str(ROOT).replace(chr(39), chr(39)*2)}'\n"
            f"Wait-PlatformReady -ApiPort {valid_api_port} -WebPort {other_vite_port} "
            f"-ExpectedVersion '{EXPECTED_VERSION}' -ExpectedWebTitle $title "
            f"-TimeoutSec 15 -PollIntervalMs 150 -ApiPreExisting $true -WebPreExisting $true"
        )
        assert res_web.returncode != 0
        assert (time.monotonic() - t1) < 10.0
        assert 'Wrong service' in (res_web.stderr + res_web.stdout)
    finally:
        redir_srv.shutdown()
        other_vite_srv.shutdown()
        valid_api_srv.shutdown()


def test_launcher_detects_first_side_dying_before_second_side_ready():
    """If API becomes ready first, then dies before Web finishes booting, Wait-PlatformReady MUST fail (no false success)."""
    state = {'api_alive': True, 'web_hits': 0}

    class FlakyApiHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if not state['api_alive']:
                self.send_response(503)
                self.end_headers()
                return
            body = json.dumps({'status': 'ok', 'mode': 'local-single-user', 'version': EXPECTED_VERSION}).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    class DelayedWebHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            state['web_hits'] += 1
            if state['web_hits'] <= 2:
                self.send_response(503)
                self.end_headers()
                return
            # Right as Web becomes ready, kill API!
            state['api_alive'] = False
            body = EXPECTED_WEB_HTML.encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    api_srv, _, api_port = _start_mock_server(FlakyApiHandler)
    web_srv, _, web_port = _start_mock_server(DelayedWebHandler)
    try:
        res = _run_ps(
            f"$title = Get-ExpectedWebTitle -ProjectRoot '{str(ROOT).replace(chr(39), chr(39)*2)}'\n"
            f"Wait-PlatformReady -ApiPort {api_port} -WebPort {web_port} "
            f"-ExpectedVersion '{EXPECTED_VERSION}' -ExpectedWebTitle $title "
            f"-TimeoutSec 3 -PollIntervalMs 150 -HttpTimeoutMs 1500"
        )
        assert res.returncode != 0
        assert 'apiReady=False' in (res.stderr + res.stdout)
    finally:
        api_srv.shutdown()
        web_srv.shutdown()


def test_launcher_duplicate_mutex_exits_cleanly_without_starting_anything(tmp_path: Path):
    """Holding a unique test mutex on an isolated launcher copy causes a concurrent invocation to
    exit 0 cleanly without ever invoking setup.ps1 or touching the real launcher mutex/daily DB."""
    scripts_dir = tmp_path / 'scripts'
    scripts_dir.mkdir(parents=True, exist_ok=True)
    test_mutex = f'Local\\PortfolioObservatoryTestMutex_{uuid4().hex}'
    launcher_copy = scripts_dir / 'launch_platform.ps1'
    launcher_text = LAUNCH_SCRIPT.read_text(encoding='utf-8')
    assert 'Local\\PortfolioObservatoryLauncherMutex' in launcher_text
    launcher_copy.write_text(
        launcher_text.replace('Local\\PortfolioObservatoryLauncherMutex', test_mutex),
        encoding='utf-8',
    )
    poison_marker = tmp_path / 'setup_called.marker'
    setup_stub = scripts_dir / 'setup.ps1'
    setup_stub.write_text(
        f"Set-Content -LiteralPath '{str(poison_marker).replace(chr(39), chr(39)*2)}' -Value 'CALLED'\n"
        "throw 'SETUP_SHOULD_NOT_RUN'\n",
        encoding='utf-8',
    )

    script_escaped = str(launcher_copy).replace("'", "''")
    snippet = (
        f"$m = New-Object System.Threading.Mutex($false, '{test_mutex}')\n"
        "$locked = $m.WaitOne(2000)\n"
        "if (!$locked) { throw 'failed to acquire test mutex' }\n"
        "try {\n"
        f"  $p = Start-Process -FilePath 'powershell.exe' -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File','{script_escaped}','-NoDialog' -Wait -PassThru -WindowStyle Hidden\n"
        "  Write-Output \"DUP_EXIT=$($p.ExitCode)\"\n"
        "} finally {\n"
        "  $m.ReleaseMutex()\n"
        "  $m.Dispose()\n"
        "}\n"
    )
    res = subprocess.run(
        ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', snippet],
        capture_output=True,
        text=True,
        timeout=15,
        cwd=str(tmp_path),
    )
    assert res.returncode == 0, f'stdout={res.stdout}\nstderr={res.stderr}'
    assert 'DUP_EXIT=0' in res.stdout
    assert not poison_marker.exists()
