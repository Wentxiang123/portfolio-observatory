"""One-command isolated temporary PostgreSQL cluster runner for pytest.

Features:
- Spawns a brand-new ephemeral loopback PostgreSQL cluster per run (safe for concurrency).
- Exclusively creates its own temporary directory (`exist_ok=False`), verifies actual
  `SHOW data_directory` matches before creating the test database, and strips all libpq
  redirect environment variables (`PGHOSTADDR`, `PGSERVICE`, etc.).
- Never touches `.env`, the daily cluster (`var/private/postgres`, port 55432), running
  platform services (`8000` / `5173`), or reserved verification port (`56329`).
- Handles Windows Chinese/Unicode paths cleanly via 8.3 short paths or ASCII-safe fallback.
- Safe teardown with NO bare PID taskkill: stops only via `pg_ctl -D <own_data_dir>` and our
  own `Popen` handle; refuses to delete the directory or report success if stop fails.

Examples:
  services\\api\\.venv\\Scripts\\python.exe scripts\\run_isolated_tests.py
  services\\api\\.venv\\Scripts\\python.exe scripts\\run_isolated_tests.py -- tests\\test_api.py -v
  services\\api\\.venv\\Scripts\\python.exe scripts\\run_isolated_tests.py -- -k "p3" -q
"""
from __future__ import annotations

import argparse
import atexit
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from typing import Iterable
import uuid

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = ROOT / 'tests'
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from db_guard import (  # noqa: E402
    FORBIDDEN_LIBPQ_ENV_VARS,
    get_forbidden_ports,
    validate_safe_test_database_url,
)


def find_pg_bin(explicit: str | None = None) -> Path:
    """Locate PostgreSQL bin directory containing initdb, pg_ctl, and postgres."""
    exe_suffix = '.exe' if os.name == 'nt' else ''
    required = ('initdb' + exe_suffix, 'pg_ctl' + exe_suffix, 'postgres' + exe_suffix)

    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env_bin = os.environ.get('PG_BIN', '').strip()
    if env_bin:
        candidates.append(Path(env_bin))
    initdb_in_path = shutil.which('initdb' + exe_suffix)
    if initdb_in_path:
        candidates.append(Path(initdb_in_path).parent)
    if os.name == 'nt':
        pg_root = Path('C:/Program Files/PostgreSQL')
        if pg_root.exists():
            versions = sorted(pg_root.iterdir(), key=lambda p: p.name, reverse=True)
            for v in versions:
                candidates.append(v / 'bin')

    for cand in candidates:
        if cand.is_dir() and all((cand / r).exists() for r in required):
            return cand
    raise RuntimeError('未找到 PostgreSQL 可执行文件（需要 initdb / pg_ctl / postgres），请使用 --pg-bin 或设置 PG_BIN。')


def _is_ascii_path(path: Path) -> bool:
    try:
        str(path).encode('ascii')
        return True
    except UnicodeEncodeError:
        return False


def _windows_short_path(path: Path) -> Path | None:
    """Convert an existing Windows path to an ASCII-safe 8.3 short path if supported by the volume."""
    if os.name != 'nt':
        return None
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(32768)
        n = ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, len(buf))
        if n == 0 or n >= len(buf):
            return None
        short = Path(buf.value)
        return short if _is_ascii_path(short) else None
    except Exception:
        return None


def _windows_long_path(path: Path) -> Path:
    """Expand Windows 8.3 short path back to canonical long path when comparing `SHOW data_directory`."""
    if os.name != 'nt':
        return path
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(32768)
        n = ctypes.windll.kernel32.GetLongPathNameW(str(path), buf, len(buf))
        if n > 0 and n < len(buf):
            return Path(buf.value)
    except Exception:
        pass
    return path


def _canonical_path_key(path_str: str | Path) -> str:
    expanded = _windows_long_path(Path(path_str))
    try:
        resolved = os.path.realpath(str(expanded))
    except OSError:
        resolved = os.path.abspath(str(expanded))
    return os.path.normcase(os.path.normpath(resolved))


def resolve_ascii_safe_temp_root(requested: str | None = None) -> tuple[Path, str | None]:
    """Return an ASCII-safe existing base directory for initdb/pg_ctl on Windows."""
    if requested:
        req = Path(requested).expanduser().resolve()
        req.mkdir(parents=True, exist_ok=True)
        if _is_ascii_path(req):
            return req, None
        short = _windows_short_path(req)
        if short is not None:
            return short, f'检测到非 ASCII/中文路径 {req}，已自动转换为 Windows 短路径 {short}。'
        fallback = _default_ascii_temp_root()
        fallback.mkdir(parents=True, exist_ok=True)
        return (
            fallback,
            f'检测到非 ASCII/中文路径 {req} 且当前卷未启用 8.3 短路径，已自动回退到 ASCII 临时目录 {fallback} 以确保 PostgreSQL 正常启停。',
        )

    sys_tmp = Path(tempfile.gettempdir()).resolve()
    if _is_ascii_path(sys_tmp):
        out = sys_tmp / 'pg_pytest_clusters'
        out.mkdir(parents=True, exist_ok=True)
        return out, None
    fallback = _default_ascii_temp_root()
    fallback.mkdir(parents=True, exist_ok=True)
    return (
        fallback,
        f'系统临时目录包含非 ASCII 字符（{sys_tmp}），已自动改用 {fallback}。',
    )


def _default_ascii_temp_root() -> Path:
    if os.name == 'nt':
        drive = os.environ.get('SystemDrive', 'C:').rstrip('\\/')
        return Path(f'{drive}\\pg_pytest_clusters')
    return Path('/tmp/pg_pytest_clusters')


def _strip_libpq_env(env: dict[str, str]) -> dict[str, str]:
    clean = dict(env)
    for var in FORBIDDEN_LIBPQ_ENV_VARS:
        clean.pop(var, None)
    return clean


def pick_free_loopback_port(forbidden: set[int] | None = None, *, max_tries: int = 100) -> int:
    """Bind an ephemeral free port on 127.0.0.1 excluding forbidden/daily/reserved ports."""
    blocked = set(get_forbidden_ports())
    if forbidden:
        blocked.update(int(p) for p in forbidden)
    for _ in range(max_tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(('127.0.0.1', 0))
            port = int(sock.getsockname()[1])
        if port not in blocked and port > 1024:
            return port
    raise RuntimeError('无法分配可用的本机独立测试端口。')


def _rmtree_retry(path: Path, *, attempts: int = 8, delay_sec: float = 0.25) -> bool:
    for i in range(attempts):
        if not path.exists():
            return True
        try:
            shutil.rmtree(path)
            return True
        except Exception:
            if i == attempts - 1:
                return not path.exists()
            time.sleep(delay_sec * (i + 1))
    return not path.exists()


class IsolatedPostgresCluster:
    """Lifecycle manager for a single exclusively-owned ephemeral loopback PostgreSQL cluster."""

    def __init__(
        self,
        *,
        pg_bin: Path,
        temp_root: Path,
        port: int,
        user: str = 'pytest_owner',
        dbname: str | None = None,
        cluster_id: str | None = None,
    ) -> None:
        cid = cluster_id or f'{os.getpid()}_{uuid.uuid4().hex[:8]}'
        self.cluster_id = cid
        self.pg_bin = pg_bin
        self.temp_root = temp_root
        self.base_dir = temp_root / f'pgtest_{cid}'
        self.data_dir = self.base_dir / 'data'
        self.log_file = self.base_dir / 'postgres.log'
        self.port = int(port)
        self.user = user
        self.password = secrets.token_hex(24)
        self.dbname = dbname or f'portfolio_test_{uuid.uuid4().hex[:8]}'
        self.url = f'postgresql+psycopg://{self.user}:{self.password}@127.0.0.1:{self.port}/{self.dbname}'
        self._exe = '.exe' if os.name == 'nt' else ''
        self._created_base_dir = False
        self._started = False
        self._cleaned = False
        self._proc: subprocess.Popen | None = None

    def _bin(self, name: str) -> str:
        return str(self.pg_bin / f'{name}{self._exe}')

    def start(self, *, wait_sec: float = 15.0) -> str:
        ok, reason = validate_safe_test_database_url(self.url, source_name='ephemeral cluster URL')
        if not ok:
            raise RuntimeError(reason)

        # Exclusive directory creation: never reuse or later delete a pre-existing directory!
        self.temp_root.mkdir(parents=True, exist_ok=True)
        self.base_dir.mkdir(parents=False, exist_ok=False)
        self._created_base_dir = True

        pw_file = self.base_dir / 'init_pw.tmp'
        clean_env = _strip_libpq_env(os.environ)
        try:
            pw_file.write_text(self.password, encoding='ascii')
            init_cmd = [
                self._bin('initdb'),
                '-D', str(self.data_dir),
                '-U', self.user,
                '--encoding=UTF8',
                '--locale=C',
                '--auth=scram-sha-256',
                f'--pwfile={pw_file}',
            ]
            res = subprocess.run(init_cmd, capture_output=True, text=True, env=clean_env, timeout=60, check=False)
            if res.returncode != 0:
                raise RuntimeError(f'initdb 失败 (rc={res.returncode}): {res.stderr or res.stdout}')
        finally:
            pw_file.unlink(missing_ok=True)

        conf_path = self.data_dir / 'postgresql.conf'
        with conf_path.open('a', encoding='utf-8') as f:
            f.write(
                f"\nlisten_addresses = '127.0.0.1'\n"
                f"port = {self.port}\n"
                f"fsync = off\n"
                f"synchronous_commit = off\n"
                f"full_page_writes = off\n"
                f"max_connections = 50\n"
            )

        log_fh = self.log_file.open('ab')
        try:
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == 'nt' else 0
            self._proc = subprocess.Popen(
                [self._bin('postgres'), '-D', str(self.data_dir), '-h', '127.0.0.1', '-p', str(self.port)],
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                env=clean_env,
                creationflags=creationflags,
            )
            self._started = True
        finally:
            log_fh.close()

        self._wait_ready_verify_and_create_db(wait_sec=wait_sec)
        return self.url

    def _verify_data_directory_matches(self, conn) -> None:
        """Abort immediately if the connected PostgreSQL server is NOT our newly created cluster."""
        actual_row = conn.execute('SHOW data_directory').fetchone()
        actual_dir = str(actual_row[0]) if actual_row else ''
        if not actual_dir or _canonical_path_key(actual_dir) != _canonical_path_key(self.data_dir):
            raise RuntimeError(
                f'安全校验失败：实际连接的 data_directory ({actual_dir!r}) '
                f'与本次新建集群目录 ({str(self.data_dir)!r}) 不一致，已中止 CREATE DATABASE。'
            )

    def _wait_ready_verify_and_create_db(self, *, wait_sec: float) -> None:
        import psycopg
        from psycopg import sql

        deadline = time.monotonic() + wait_sec
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            if self._proc is not None and self._proc.poll() is not None:
                log_tail = ''
                if self.log_file.exists():
                    log_tail = self.log_file.read_text(encoding='utf-8', errors='replace')[-1500:]
                raise RuntimeError(f'临时 PostgreSQL 进程提前退出 (rc={self._proc.returncode})。\n{log_tail}')
            try:
                # Explicit keyword args prevent libpq URL query/env redirection.
                with psycopg.connect(
                    host='127.0.0.1',
                    port=self.port,
                    user=self.user,
                    password=self.password,
                    dbname='postgres',
                    connect_timeout=2,
                    autocommit=True,
                ) as conn:
                    self._verify_data_directory_matches(conn)
                    exists = conn.execute(
                        'SELECT 1 FROM pg_database WHERE datname = %s', (self.dbname,)
                    ).fetchone()
                    if not exists:
                        conn.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(self.dbname)))
                    return
            except RuntimeError:
                raise
            except Exception as exc:
                last_err = exc
                time.sleep(0.2)
        raise RuntimeError(f'临时 PostgreSQL 在 {wait_sec:.0f}s 内未就绪：{last_err}')

    def _pg_ctl_is_running(self) -> bool:
        if not (self.data_dir / 'postmaster.pid').exists():
            return False
        res = subprocess.run(
            [self._bin('pg_ctl'), '-D', str(self.data_dir), 'status'],
            capture_output=True,
            env=_strip_libpq_env(os.environ),
            timeout=10,
            check=False,
        )
        return res.returncode == 0

    def stop(self) -> bool:
        """Stop ONLY our own cluster via `pg_ctl -D <own_data_dir>` and our `Popen` handle.

        Returns True iff the cluster is confirmed stopped; NEVER kills arbitrary bare PIDs.
        """
        if not self._started:
            return True
        clean_env = _strip_libpq_env(os.environ)
        # 1. Graceful fast stop via pg_ctl targeting strictly our exclusive data_dir
        if (self.data_dir / 'postmaster.pid').exists():
            subprocess.run(
                [self._bin('pg_ctl'), '-D', str(self.data_dir), '-m', 'fast', '-w', '-t', '10', 'stop'],
                capture_output=True,
                env=clean_env,
                timeout=15,
                check=False,
            )
        # 2. Immediate stop if pg_ctl still reports running
        if self._pg_ctl_is_running():
            subprocess.run(
                [self._bin('pg_ctl'), '-D', str(self.data_dir), '-m', 'immediate', '-w', '-t', '5', 'stop'],
                capture_output=True,
                env=clean_env,
                timeout=10,
                check=False,
            )
        # 3. Wait/terminate/kill strictly our own Popen handle (if still alive)
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    try:
                        self._proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        pass

        proc_dead = (self._proc is None) or (self._proc.poll() is not None)
        ctl_stopped = not self._pg_ctl_is_running()
        stopped = proc_dead and ctl_stopped
        if stopped:
            self._started = False
        return stopped

    def cleanup(self, *, keep_dir: bool = False) -> tuple[bool, bool]:
        """Stop cluster and remove ONLY our exclusively-created directory if stop succeeded.

        Returns `(stopped, removed)`.
        """
        if self._cleaned:
            return (not self._started), (not self._created_base_dir or not self.base_dir.exists())
        self._cleaned = True
        stopped = self.stop()
        if not stopped:
            # Never delete data_dir or report success while our postgres process is still running!
            return False, False
        if not self._created_base_dir or keep_dir:
            return True, False
        removed = _rmtree_retry(self.base_dir)
        return True, removed


def _resolve_python_exe() -> str:
    venv_py = ROOT / 'services' / 'api' / '.venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    return str(venv_py) if venv_py.exists() else sys.executable


def _parse_args(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    if '--' in argv:
        split_idx = argv.index('--')
        own_argv = argv[:split_idx]
        pytest_args = argv[split_idx + 1:]
    else:
        own_argv = argv
        pytest_args = []
    parser = argparse.ArgumentParser(
        description='启动独立本机临时 PostgreSQL 测试集群、运行 pytest 并可靠收尾（绝不触碰日常库与 56329）。'
    )
    parser.add_argument('--pg-bin', default=None, help='PostgreSQL bin 目录（默认自动发现）。')
    parser.add_argument('--temp-root', default=None, help='临时集群父目录（非 ASCII/中文路径自动处理）。')
    parser.add_argument('--keep-on-fail', action='store_true', help='仅在调试失败时保留临时目录（默认始终删除）。')
    parser.add_argument('--timeout', type=float, default=None, help='pytest 子进程超时秒数（可选）。')
    ns, extra = parser.parse_known_args(own_argv)
    return ns, pytest_args + extra


def run_with_isolated_postgres(
    pytest_args: Iterable[str],
    *,
    pg_bin_arg: str | None = None,
    temp_root_arg: str | None = None,
    keep_on_fail: bool = False,
    timeout: float | None = None,
) -> int:
    pg_bin = find_pg_bin(pg_bin_arg)
    temp_root, notice = resolve_ascii_safe_temp_root(temp_root_arg)
    if notice:
        print(f'[isolated-pg] {notice}', file=sys.stderr, flush=True)

    port = pick_free_loopback_port()
    cluster = IsolatedPostgresCluster(pg_bin=pg_bin, temp_root=temp_root, port=port)

    rc = 1
    atexit.register(lambda: cluster.cleanup(keep_dir=False))

    def _on_signal(signum, frame):
        cluster.cleanup(keep_dir=False)
        raise SystemExit(128 + signum)

    old_handlers = {}
    for sig_name in ('SIGINT', 'SIGTERM', 'SIGBREAK'):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                old_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _on_signal)
            except (ValueError, OSError):
                pass

    try:
        db_url = cluster.start()
        print(
            f'[isolated-pg] 已启动独立临时集群: 127.0.0.1:{cluster.port}/{cluster.dbname} '
            f'(dir={cluster.base_dir})',
            flush=True,
        )
        child_env = _strip_libpq_env(os.environ)
        child_env['TEST_DATABASE_URL'] = db_url
        child_env['DATABASE_URL'] = db_url
        child_env['TEST_DB_ISOLATED_RUNNER'] = '1'
        child_env['PYTEST_TEST_PORT'] = str(cluster.port)
        child_env['PYTHONUTF8'] = '1'

        cmd = [_resolve_python_exe(), '-m', 'pytest', *list(pytest_args)]
        proc = subprocess.run(cmd, cwd=str(ROOT), env=child_env, timeout=timeout, check=False)
        rc = int(proc.returncode)
    except subprocess.TimeoutExpired:
        print(f'[isolated-pg] pytest 运行超过 {timeout}s 超时，正在清理临时集群…', file=sys.stderr, flush=True)
        rc = 124
    except KeyboardInterrupt:
        print('[isolated-pg] 收到中断信号，正在清理临时集群…', file=sys.stderr, flush=True)
        rc = 130
    finally:
        keep_dir = bool(keep_on_fail and rc != 0)
        stopped, removed = cluster.cleanup(keep_dir=keep_dir)
        for sig, handler in old_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
        if not stopped:
            print(
                f'[isolated-pg] 错误：临时 PostgreSQL 停止失败，已保留目录且未视为成功: {cluster.base_dir}',
                file=sys.stderr,
                flush=True,
            )
            if rc == 0:
                rc = 1
        elif keep_dir:
            print(f'[isolated-pg] 服务已停止；按 --keep-on-fail 保留调试目录: {cluster.base_dir}', flush=True)
        elif not cluster._created_base_dir:
            pass
        elif removed:
            print(f'[isolated-pg] 已停止并彻底清理临时集群目录: {cluster.base_dir}', flush=True)
        else:
            print(f'[isolated-pg] 警告：服务已停止，但临时目录未能完全删除: {cluster.base_dir}', file=sys.stderr, flush=True)

    return rc


def main(argv: list[str] | None = None) -> int:
    ns, pytest_args = _parse_args(sys.argv[1:] if argv is None else argv)
    return run_with_isolated_postgres(
        pytest_args,
        pg_bin_arg=ns.pg_bin,
        temp_root_arg=ns.temp_root,
        keep_on_fail=ns.keep_on_fail,
        timeout=ns.timeout,
    )


if __name__ == '__main__':
    raise SystemExit(main())
