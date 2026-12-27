"""Self-contained PostgreSQL URL safety guards and ephemeral loopback cluster helpers.

Lives inside `services/api/app/` with ZERO imports from `app.config`, `app.db`, `tests/`,
or `scripts/` so `app.backup_service` works cleanly as an installable package without
mutating `sys.path` or depending on test/script directories.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_ENV_FILE = ROOT / '.env'
BLOCKED_DAILY_DB_URL = 'postgresql+psycopg://blocked_daily_db:blocked@127.0.0.1:1/pytest_daily_db_blocked'

ALLOWED_DRIVERS = frozenset({'postgresql', 'postgresql+psycopg'})
LOOPBACK_HOSTS = frozenset({'127.0.0.1', 'localhost', '::1'})
FORBIDDEN_DAILY_PORTS = frozenset({55432})
FORBIDDEN_DB_NAMES = frozenset({'', 'portfolio', 'postgres', 'template0', 'template1'})
_SAFE_DBNAME_RE = re.compile(r'^[A-Za-z0-9_]+$')

FORBIDDEN_LIBPQ_ENV_VARS = (
    'PGHOST',
    'PGHOSTADDR',
    'PGPORT',
    'PGDATABASE',
    'PGSERVICE',
    'PGSERVICEFILE',
    'PGOPTIONS',
    'PGPASSFILE',
    'PGREQUIRESSL',
    'PGSSLMODE',
    'PGUSER',
    'PGPASSWORD',
)


@dataclass(frozen=True)
class ParsedDbUrl:
    drivername: str
    user: str
    host: str
    port: int | None
    dbname: str
    has_query: bool


def _parse_with_sqlalchemy(url: str) -> tuple[ParsedDbUrl | None, str | None]:
    try:
        from sqlalchemy.engine import make_url
    except Exception as exc:
        return None, f'无法导入 sqlalchemy.engine.make_url 执行严格 URL 校验：{exc}'
    try:
        parsed = make_url(url)
    except Exception:
        return None, 'PostgreSQL 连接串格式非法，SQLAlchemy make_url 解析失败（当前值已隐藏）。'
    return (
        ParsedDbUrl(
            drivername=(parsed.drivername or '').strip().lower(),
            user=(parsed.username or '').strip(),
            host=(parsed.host or '').strip().lower(),
            port=parsed.port,
            dbname=(parsed.database or '').strip(),
            has_query=bool(parsed.query),
        ),
        None,
    )


def parse_db_url(url: str) -> ParsedDbUrl | None:
    if not isinstance(url, str) or not url.strip():
        return None
    parsed, _ = _parse_with_sqlalchemy(url.strip())
    return parsed


def read_dotenv_values(env_file: Path | None = None) -> dict[str, str]:
    path = env_file if env_file is not None else DEFAULT_ENV_FILE
    out: dict[str, str] = {}
    try:
        if not path.exists():
            return out
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith('#') or '=' not in stripped:
                continue
            key, value = stripped.split('=', 1)
            out[key.strip()] = value.strip().strip('"').strip("'")
    except OSError:
        return out
    return out


def read_daily_database_url(env_file: Path | None = None) -> str:
    return read_dotenv_values(env_file).get('DATABASE_URL', '')


def validate_safe_test_database_url(
    url: str,
    *,
    daily_url: str | None = None,
    env_file: Path | None = None,
    source_name: str = 'TEST_DATABASE_URL',
) -> tuple[bool, str]:
    if not isinstance(url, str) or not url:
        return False, f'{source_name} 为空。'
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        return False, f'{source_name} 包含空白或控制字符，已拒绝。'
    raw = url.strip()
    if not raw:
        return False, f'{source_name} 为空。'
    if raw == BLOCKED_DAILY_DB_URL:
        return False, f'{source_name} 不能使用阻断占位地址。'
    if '?' in raw:
        return False, f'{source_name} 禁止携带 query 参数（例如 ?port=...&dbname=...&service=...），已拒绝。'
    if '#' in raw:
        return False, f'{source_name} 禁止携带 fragment（#...），已拒绝。'

    parsed, parse_err = _parse_with_sqlalchemy(raw)
    if parse_err or parsed is None:
        return False, f'{source_name} 解析失败：{parse_err}'
    if parsed.has_query:
        return False, f'{source_name} 禁止携带 query 参数，已拒绝。'
    if parsed.drivername not in ALLOWED_DRIVERS:
        return False, f'{source_name} 仅允许驱动 {sorted(ALLOWED_DRIVERS)}，已拒绝 {parsed.drivername!r}。'
    if not parsed.host or ',' in parsed.host or '%' in parsed.host or '@' in parsed.host:
        return False, f'{source_name} 禁止多主机、编码分隔符或空主机，已拒绝 {parsed.host!r}。'
    if parsed.host not in LOOPBACK_HOSTS:
        return False, f'{source_name} 仅允许连接本机回环地址（127.0.0.1 / localhost / ::1），已拒绝主机 {parsed.host!r}。'
    if parsed.port is None:
        return False, f'{source_name} 必须显式指定独立测试端口（禁止省略端口以免落入默认 5432）。'
    if parsed.port <= 1024 or parsed.port > 65535:
        return False, f'{source_name} 端口必须在 1025..65535 范围内，当前为 {parsed.port}。'
    if parsed.port in FORBIDDEN_DAILY_PORTS:
        return False, f'{source_name} 禁止连接日常数据库端口 {parsed.port}（var/private/postgres）。'
    if not parsed.dbname or '%' in parsed.dbname or not _SAFE_DBNAME_RE.fullmatch(parsed.dbname):
        return False, f'{source_name} 数据库名仅允许字母/数字/下划线，当前为 {parsed.dbname!r}。'
    db_lower = parsed.dbname.lower()
    if db_lower in FORBIDDEN_DB_NAMES:
        return False, f'{source_name} 禁止使用日常或系统数据库名 {parsed.dbname!r}。'
    db_tokens = set(db_lower.split('_'))
    if not ({'test', 'pytest'} & db_tokens):
        return False, (
            f'{source_name} 数据库名必须包含独立的 "test" 或 "pytest" 词段（按 "_" 分隔），当前为 {parsed.dbname!r}。'
        )

    eff_daily = daily_url if daily_url is not None else read_daily_database_url(env_file)
    if eff_daily:
        daily_parsed = parse_db_url(eff_daily)
        if raw == eff_daily.strip():
            return False, f'{source_name} 与 .env 中的日常 DATABASE_URL 完全相同，已拒绝连接。'
        if daily_parsed is not None:
            daily_port = daily_parsed.port or 5432
            if parsed.port == daily_port and (
                parsed.host == daily_parsed.host
                or (parsed.host in LOOPBACK_HOSTS and daily_parsed.host in LOOPBACK_HOSTS)
            ):
                return False, f'{source_name} 与 .env 日常数据库使用同一集群端口 {daily_port}，已拒绝连接。'
    return True, 'ok'


def get_forbidden_ports(env_file: Path | None = None, *, extra_reserved: set[int] | None = None) -> set[int]:
    ports = set(FORBIDDEN_DAILY_PORTS) | {5432, 56329}
    if extra_reserved:
        ports.update(int(p) for p in extra_reserved)
    daily = read_daily_database_url(env_file)
    parsed = parse_db_url(daily)
    if parsed and parsed.port:
        ports.add(parsed.port)
    return ports


def find_pg_bin(explicit: str | None = None) -> Path:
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
            for v in sorted(pg_root.iterdir(), key=lambda p: p.name, reverse=True):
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


def _default_ascii_temp_root() -> Path:
    if os.name == 'nt':
        drive = os.environ.get('SystemDrive', 'C:').rstrip('\\/')
        return Path(f'{drive}\\pg_pytest_clusters')
    return Path('/tmp/pg_pytest_clusters')


def resolve_ascii_safe_temp_root(requested: str | None = None) -> tuple[Path, str | None]:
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
    return fallback, f'系统临时目录包含非 ASCII 字符（{sys_tmp}），已自动改用 {fallback}。'


def _strip_libpq_env(env: dict[str, str]) -> dict[str, str]:
    clean = dict(env)
    for var in FORBIDDEN_LIBPQ_ENV_VARS:
        clean.pop(var, None)
    return clean


def pick_free_loopback_port(forbidden: set[int] | None = None, *, max_tries: int = 100) -> int:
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
    """Lifecycle manager for an exclusively-owned ephemeral loopback PostgreSQL cluster."""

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
        self.temp_root.mkdir(parents=True, exist_ok=True)
        self.base_dir.mkdir(parents=False, exist_ok=False)
        self._created_base_dir = True

        pw_file = self.base_dir / 'init_pw.tmp'
        clean_env = _strip_libpq_env(dict(os.environ))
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
            env=_strip_libpq_env(dict(os.environ)),
            timeout=10,
            check=False,
        )
        return res.returncode == 0

    def stop(self) -> bool:
        if not self._started:
            return True
        clean_env = _strip_libpq_env(dict(os.environ))
        if (self.data_dir / 'postmaster.pid').exists():
            subprocess.run(
                [self._bin('pg_ctl'), '-D', str(self.data_dir), '-m', 'fast', '-w', '-t', '10', 'stop'],
                capture_output=True,
                env=clean_env,
                timeout=15,
                check=False,
            )
        if self._pg_ctl_is_running():
            subprocess.run(
                [self._bin('pg_ctl'), '-D', str(self.data_dir), '-m', 'immediate', '-w', '-t', '5', 'stop'],
                capture_output=True,
                env=clean_env,
                timeout=10,
                check=False,
            )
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
        if self._cleaned:
            return (not self._started), (not self._created_base_dir or not self.base_dir.exists())
        self._cleaned = True
        stopped = self.stop()
        if not stopped:
            return False, False
        if not self._created_base_dir or keep_dir:
            return True, False
        removed = _rmtree_retry(self.base_dir)
        return True, removed
