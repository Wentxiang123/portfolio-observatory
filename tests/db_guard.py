"""Import-time PostgreSQL isolation guard for pytest (zero app imports).

Uses SQLAlchemy `make_url` so URL parsing matches the exact driver/engine semantics
and blocks query/fragment overrides (e.g. `?port=55432&dbname=portfolio`), multi-host
strings, non-allowed drivers, and libpq `PG*` redirect environment variables.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
from typing import Mapping, MutableMapping

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ENV_FILE = ROOT / '.env'

# Valid-syntax PostgreSQL URL pointing to unroutable loopback port 1 so:
# 1. `app.config` passes its `DATABASE_URL.startswith('postgresql')` check (pure unit tests work).
# 2. Any accidental real DB connection fails immediately with connection refused instead of hitting daily DB.
BLOCKED_DAILY_DB_URL = 'postgresql+psycopg://blocked_daily_db:blocked@127.0.0.1:1/pytest_daily_db_blocked'

ALLOWED_DRIVERS = frozenset({'postgresql', 'postgresql+psycopg'})
LOOPBACK_HOSTS = frozenset({'127.0.0.1', 'localhost', '::1'})
FORBIDDEN_DAILY_PORTS = frozenset({55432})
FORBIDDEN_DB_NAMES = frozenset({'', 'portfolio', 'postgres', 'template0', 'template1'})
_SAFE_DBNAME_RE = re.compile(r'^[A-Za-z0-9_]+$')

# libpq environment variables that could silently redirect connections away from the validated URL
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
    """Parse PostgreSQL URL strictly using SQLAlchemy `make_url`."""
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
    """Read key=value entries from project .env strictly read-only (never mutates os.environ)."""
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
    """Read DATABASE_URL from project .env strictly read-only (never mutates os.environ)."""
    return read_dotenv_values(env_file).get('DATABASE_URL', '')


def find_forbidden_libpq_env_vars(
    environ: Mapping[str, str],
    *,
    env_file: Path | None = None,
) -> list[str]:
    """Detect any libpq redirect variable set in process env OR project .env."""
    dotenv = read_dotenv_values(env_file) if env_file is None or env_file.exists() else {}
    hits: list[str] = []
    for var in FORBIDDEN_LIBPQ_ENV_VARS:
        if environ.get(var, '').strip():
            hits.append(var)
        elif dotenv.get(var, '').strip():
            hits.append(f'.env:{var}')
    return hits


def validate_safe_test_database_url(
    url: str,
    *,
    daily_url: str | None = None,
    env_file: Path | None = None,
    source_name: str = 'TEST_DATABASE_URL',
) -> tuple[bool, str]:
    """Strictly validate that `url` targets ONLY an isolated, loopback, dedicated test database.

    Uses SQLAlchemy `make_url` and rejects:
    - Non-allowed drivers (only `postgresql` and `postgresql+psycopg`).
    - Any query string (`?...`) or fragment (`#...`) that could override host/port/dbname/service.
    - Percent-encoded separators, whitespace, control characters, or multi-host comma syntax.
    - Non-loopback hosts, omitted ports, privileged ports (<= 1024), or port 55432 / daily `.env` port.
    - Database names not matching `^[A-Za-z0-9_]+$`, missing `test`, or matching daily/system DB names.
    """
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
            f'{source_name} 数据库名必须包含独立的 "test" 或 "pytest" 词段（按 "_" 分隔，'
            f'例如 portfolio_test / pytest_ci），禁止 latest/contest 等误匹配，当前为 {parsed.dbname!r}。'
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
    """Return ports that the ephemeral test cluster must never bind to."""
    ports = set(FORBIDDEN_DAILY_PORTS) | {5432, 56329}
    if extra_reserved:
        ports.update(int(p) for p in extra_reserved)
    daily = read_daily_database_url(env_file)
    parsed = parse_db_url(daily)
    if parsed and parsed.port:
        ports.add(parsed.port)
    return ports


def decide_pytest_database_url(
    environ: Mapping[str, str],
    *,
    env_file: Path | None = None,
) -> tuple[str, str, str | None]:
    """Decide the DATABASE_URL pytest must install before importing any `app` module.

    Raises `RuntimeError` immediately if:
    - `TEST_DATABASE_URL` is explicitly set to an unsafe target or libpq redirect env vars exist.
    - `TEST_DB_ISOLATED_RUNNER=1` with unsafe `DATABASE_URL` or libpq redirect env vars.
    """
    explicit_test_url = environ.get('TEST_DATABASE_URL', '').strip()
    from_runner = environ.get('TEST_DB_ISOLATED_RUNNER', '').strip() == '1'
    existing_db_url = environ.get('DATABASE_URL', '').strip()

    if explicit_test_url or from_runner:
        redirect_vars = find_forbidden_libpq_env_vars(environ, env_file=env_file)
        if redirect_vars:
            raise RuntimeError(
                f'[测试数据库安全阻断] 检测到可能重定向连接的 libpq 环境变量：{", ".join(redirect_vars)}，'
                f'请先移除后再运行测试。'
            )

    if explicit_test_url:
        ok, reason = validate_safe_test_database_url(
            explicit_test_url, env_file=env_file, source_name='TEST_DATABASE_URL'
        )
        if not ok:
            raise RuntimeError(f'[测试数据库安全阻断] {reason}')
        return explicit_test_url, 'test_db', None

    if from_runner:
        ok, reason = validate_safe_test_database_url(
            existing_db_url, env_file=env_file, source_name='DATABASE_URL (isolated runner)'
        )
        if not ok:
            raise RuntimeError(f'[测试数据库安全阻断] {reason}')
        return existing_db_url, 'test_db', None

    if existing_db_url and existing_db_url != BLOCKED_DAILY_DB_URL:
        return (
            BLOCKED_DAILY_DB_URL,
            'blocked',
            '检测到未设置 TEST_DATABASE_URL 的外部 DATABASE_URL，已自动阻断并隔离日常数据库；'
            '如需连接专用测试库，请显式设置 TEST_DATABASE_URL 或使用 scripts/run_isolated_tests.py。',
        )

    return (
        BLOCKED_DAILY_DB_URL,
        'blocked',
        '未指定 TEST_DATABASE_URL，已阻断 .env 日常数据库连接；纯单元测试可正常运行，'
        '数据库集成测试请运行 scripts/run_isolated_tests.py。',
    )


def neutralize_dotenv_libpq_vars(
    environ: MutableMapping[str, str],
    *,
    env_file: Path | None = None,
) -> list[str]:
    """Ensure late `.env` loading via `os.environ.setdefault` in `app.config` cannot inject PG* vars."""
    dotenv = read_dotenv_values(env_file)
    neutralized: list[str] = []
    for var in FORBIDDEN_LIBPQ_ENV_VARS:
        if var in environ or var in dotenv:
            environ[var] = ''
            neutralized.append(var)
    return neutralized


def install_pytest_db_isolation(
    environ: MutableMapping[str, str] | None = None,
    *,
    env_file: Path | None = None,
) -> tuple[str, str, str | None]:
    """Install database isolation into `os.environ` BEFORE any `app.*` import occurs."""
    env = os.environ if environ is None else environ
    eff_url, mode, notice = decide_pytest_database_url(env, env_file=env_file)
    if mode == 'blocked':
        neutralize_dotenv_libpq_vars(env, env_file=env_file)
    env['DATABASE_URL'] = eff_url
    env['PYTEST_DB_ISOLATION_MODE'] = mode
    return eff_url, mode, notice
