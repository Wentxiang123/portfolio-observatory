"""Safety & lifecycle regression tests for A0-3 isolated test PostgreSQL guard and runner."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / 'scripts'
TESTS_DIR = ROOT / 'tests'
for p in (str(SCRIPTS_DIR), str(TESTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, str(p))

import db_guard  # noqa: E402
import run_isolated_tests as runner  # noqa: E402


# ---------------------------------------------------------------------------
# URL validation & fail-closed guard rules (SQLAlchemy make_url aligned)
# ---------------------------------------------------------------------------

def test_rejects_daily_env_port_remote_and_non_test_db():
    daily = 'postgresql+psycopg://portfolio_owner:secret@127.0.0.1:55432/portfolio'

    assert db_guard.validate_safe_test_database_url(daily, daily_url=daily)[0] is False
    assert db_guard.validate_safe_test_database_url(
        'postgresql+psycopg://u:p@127.0.0.1:55432/portfolio_test', daily_url=daily
    )[0] is False
    custom_daily = 'postgresql+psycopg://u:p@127.0.0.1:55999/prod_app'
    assert db_guard.validate_safe_test_database_url(
        'postgresql+psycopg://u:p@localhost:55999/portfolio_test', daily_url=custom_daily
    )[0] is False
    assert db_guard.validate_safe_test_database_url(
        'postgresql+psycopg://u:p@10.0.0.5:56399/portfolio_test', daily_url=daily
    )[0] is False
    assert db_guard.validate_safe_test_database_url(
        'postgresql+psycopg://u:p@127.0.0.1/portfolio_test', daily_url=daily
    )[0] is False
    for bad_db in ('portfolio', 'postgres', 'template0', 'template1', 'my_app', 'latest', 'contest', 'attest', 'portfolio_latest'):
        assert db_guard.validate_safe_test_database_url(
            f'postgresql+psycopg://u:p@127.0.0.1:56399/{bad_db}', daily_url=daily
        )[0] is False
    assert db_guard.validate_safe_test_database_url(
        db_guard.BLOCKED_DAILY_DB_URL, daily_url=daily
    )[0] is False


def test_rejects_query_fragment_multihost_drivers_and_bad_dbname():
    daily = 'postgresql+psycopg://portfolio_owner:secret@127.0.0.1:55432/portfolio'

    # Query-parameter override attacks (the exact bypass caught in review!)
    for sneaky in (
        'postgresql+psycopg://u:p@127.0.0.1:56399/portfolio_test?port=55432&dbname=portfolio',
        'postgresql+psycopg://u:p@127.0.0.1:56399/portfolio_test?host=127.0.0.1',
        'postgresql+psycopg://u:p@127.0.0.1:56399/portfolio_test?service=prod',
        'postgresql+psycopg://u:p@127.0.0.1:56399/portfolio_test?',
        'postgresql+psycopg://u:p@127.0.0.1:56399/portfolio_test#frag',
        'postgresql+psycopg://u:p@127.0.0.1,127.0.0.2:56399/portfolio_test',
        'postgresql+psycopg://u:p@127.0.0.1%2C10.0.0.1:56399/portfolio_test',
        'postgresql+psycopg2://u:p@127.0.0.1:56399/portfolio_test',
        'postgresql+asyncpg://u:p@127.0.0.1:56399/portfolio_test',
        'postgresql+psycopg://u:p@127.0.0.1:56399/portfolio-test',
        'postgresql+psycopg://u:p@127.0.0.1:56399/portfolio_test%3Fport=55432',
        'postgresql+psycopg://u:p@127.0.0.1:80/portfolio_test',
        'postgresql+psycopg://u:p@127.0.0.1:56399/portfolio_test\n',
    ):
        ok, _ = db_guard.validate_safe_test_database_url(sneaky, daily_url=daily)
        assert ok is False, f'should have rejected: {sneaky!r}'


def test_allows_explicit_dedicated_loopback_test_db():
    daily = 'postgresql+psycopg://portfolio_owner:secret@127.0.0.1:55432/portfolio'
    ok, msg = db_guard.validate_safe_test_database_url(
        'postgresql+psycopg://pytest_owner:pw@127.0.0.1:56329/portfolio_test', daily_url=daily
    )
    assert ok is True and msg == 'ok'

    ok_std, _ = db_guard.validate_safe_test_database_url(
        'postgresql://pytest_owner:pw@localhost:58123/test_isolated_1234', daily_url=daily
    )
    assert ok_std is True

    ok_pytest_tok, _ = db_guard.validate_safe_test_database_url(
        'postgresql+psycopg://pytest_owner:pw@127.0.0.1:58124/portfolio_pytest_1', daily_url=daily
    )
    assert ok_pytest_tok is True


def test_rejects_libpq_redirect_env_vars_and_dotenv_late_load(tmp_path: Path):
    env_file = tmp_path / '.env'
    env_file.write_text(
        'DATABASE_URL=postgresql+psycopg://owner:pw@127.0.0.1:55432/portfolio\n'
        'PGHOSTADDR=10.0.0.9\n'
        'PGSERVICE=prod\n',
        encoding='utf-8',
    )
    safe_test_url = 'postgresql+psycopg://u:p@127.0.0.1:56399/portfolio_test'

    # Explicit TEST_DATABASE_URL rejected when PGHOSTADDR/PGSERVICE present in process env
    for bad_var, bad_val in (('PGHOSTADDR', '127.0.0.1'), ('PGSERVICE', 'daily'), ('PGPORT', '55432'), ('PGDATABASE', 'portfolio')):
        with pytest.raises(RuntimeError, match='libpq'):
            db_guard.decide_pytest_database_url(
                {'TEST_DATABASE_URL': safe_test_url, bad_var: bad_val},
                env_file=tmp_path / 'empty.env',
            )

    # Also rejected when PGHOSTADDR/PGSERVICE appear in .env!
    with pytest.raises(RuntimeError, match=r'\.env:PGHOSTADDR'):
        db_guard.decide_pytest_database_url({'TEST_DATABASE_URL': safe_test_url}, env_file=env_file)

    # In blocked mode, late `.env` loading via setdefault is neutralized!
    target_env: dict[str, str] = {}
    db_guard.install_pytest_db_isolation(target_env, env_file=env_file)
    assert target_env['DATABASE_URL'] == db_guard.BLOCKED_DAILY_DB_URL
    assert target_env['PGHOSTADDR'] == ''
    assert target_env['PGSERVICE'] == ''


def test_root_conftest_isolates_standalone_tmp_probe_before_app_import():
    """Running pytest on a standalone file under an exclusive dir in `tmp/` (outside `tests/`)
    must load root `conftest.py` and block `.env` / `55432` BEFORE `app.config` imports.
    """
    import tempfile
    tmp_base = ROOT / 'tmp'
    tmp_base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='root_conftest_probe_', dir=str(tmp_base)) as td:
        probe = Path(td) / 'test_probe_root_conftest_isolation.py'
        probe.write_text(
            "import os\n"
            "from app import config\n"
            "def test_root_conftest_isolated():\n"
            "    assert os.environ['DATABASE_URL'].startswith('postgresql+psycopg://blocked_daily_db:')\n"
            "    assert config.DATABASE_URL == os.environ['DATABASE_URL']\n"
            "    assert ':55432/' not in config.DATABASE_URL\n",
            encoding='utf-8',
        )
        env = dict(os.environ)
        env.pop('TEST_DATABASE_URL', None)
        env.pop('TEST_DB_ISOLATED_RUNNER', None)
        env['DATABASE_URL'] = 'postgresql+psycopg://portfolio_owner:x@127.0.0.1:55432/portfolio'
        proc = subprocess.run(
            [sys.executable, '-m', 'pytest', str(probe), '-q'],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert '1 passed' in proc.stdout


def test_subprocess_pytest_refuses_query_override_and_daily_url():
    for bad in (
        'postgresql+psycopg://portfolio_owner:x@127.0.0.1:55432/portfolio',
        'postgresql+psycopg://u:p@127.0.0.1:56399/portfolio_test?port=55432&dbname=portfolio',
    ):
        env = dict(os.environ)
        env['TEST_DATABASE_URL'] = bad
        proc = subprocess.run(
            [sys.executable, '-m', 'pytest', 'tests/test_domain.py', '-q'],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode != 0
        combined = (proc.stdout or '') + (proc.stderr or '')
        assert '安全阻断' in combined


# ---------------------------------------------------------------------------
# Runner safety: exclusive dir, data_directory check, safe stop, Chinese paths
# ---------------------------------------------------------------------------

def test_ephemeral_port_excludes_daily_and_reserved_ports():
    forbidden = db_guard.get_forbidden_ports()
    assert 55432 in forbidden
    assert 5432 in forbidden
    assert 56329 in forbidden
    ports = [runner.pick_free_loopback_port() for _ in range(10)]
    for p in ports:
        assert p not in forbidden
        assert p > 1024


def test_chinese_path_resolves_to_ascii_safe_temp_root(tmp_path: Path):
    cn_dir = tmp_path / '中文测试路径_独立集群'
    resolved, notice = runner.resolve_ascii_safe_temp_root(str(cn_dir))
    assert resolved.exists()
    str(resolved).encode('ascii')
    assert notice is not None and '中文' in notice


def test_exclusive_dir_never_deletes_preexisting_directory(tmp_path: Path):
    pg_bin = tmp_path / 'bin'
    pg_bin.mkdir()
    port = runner.pick_free_loopback_port()
    existing = tmp_path / 'pgtest_fixed_collide'
    existing.mkdir()
    sentinel = existing / 'keep_me.txt'
    sentinel.write_text('precious', encoding='utf-8')

    c = runner.IsolatedPostgresCluster(
        pg_bin=pg_bin, temp_root=tmp_path, port=port, cluster_id='fixed_collide'
    )
    with pytest.raises(FileExistsError):
        c.start()
    stopped, removed = c.cleanup(keep_dir=False)
    assert stopped is True
    assert removed is False
    assert sentinel.exists() and sentinel.read_text(encoding='utf-8') == 'precious'


def test_verify_data_directory_rejects_mismatch(tmp_path: Path):
    pg_bin = tmp_path / 'bin'
    pg_bin.mkdir()
    c = runner.IsolatedPostgresCluster(
        pg_bin=pg_bin, temp_root=tmp_path, port=runner.pick_free_loopback_port()
    )

    class _FakeCur:
        def fetchone(self):
            return (str(tmp_path / 'wrong_other_cluster'),)

    class _FakeConn:
        def execute(self, sql):
            return _FakeCur()

    with pytest.raises(RuntimeError, match='data_directory'):
        c._verify_data_directory_matches(_FakeConn())


def test_stop_failure_refuses_to_delete_dir_or_report_success(tmp_path: Path):
    pg_bin = tmp_path / 'bin'
    pg_bin.mkdir()
    created_cluster_holder: list[runner.IsolatedPostgresCluster] = []
    orig_cls = runner.IsolatedPostgresCluster

    class _UnstoppableCluster(orig_cls):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created_cluster_holder.append(self)

        def start(self, *, wait_sec: float = 15.0) -> str:
            self.base_dir.mkdir(parents=False, exist_ok=False)
            self._created_base_dir = True
            self._started = True
            return self.url

        def stop(self) -> bool:
            return False  # simulate pg_ctl / proc refusing to stop

    def _fake_run(cmd, **kw):
        class _R:
            returncode = 0
        return _R()

    with (
        patch.object(runner, 'IsolatedPostgresCluster', _UnstoppableCluster),
        patch.object(runner, 'find_pg_bin', lambda _=None: pg_bin),
        patch.object(runner.subprocess, 'run', _fake_run),
    ):
        rc = runner.run_with_isolated_postgres(['tests/test_domain.py'], temp_root_arg=str(tmp_path))

    assert rc != 0
    assert created_cluster_holder and created_cluster_holder[0].base_dir.exists()


def test_concurrent_cluster_ids_and_ports_are_unique(tmp_path: Path):
    pg_bin = tmp_path / 'bin'
    pg_bin.mkdir()

    def _make(_i: int) -> tuple[str, str, int]:
        port = runner.pick_free_loopback_port()
        c = runner.IsolatedPostgresCluster(pg_bin=pg_bin, temp_root=tmp_path, port=port)
        return c.cluster_id, c.dbname, c.port

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_make, range(6)))

    assert len({r[0] for r in results}) == 6
    assert len({r[1] for r in results}) == 6


def test_initdb_uses_scram_sha_256():
    import ast
    src = (SCRIPTS_DIR / 'run_isolated_tests.py').read_text(encoding='utf-8')
    assert '--auth=scram-sha-256' in src
    # Verify NO executable string literal or identifier invokes taskkill (docstring comments allowed)
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and 'taskkill' in node.id.lower():
            raise AssertionError(f'unexpected identifier {node.id}')
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            val = node.value.strip().lower()
            if val == 'taskkill' or val == 'taskkill.exe':
                raise AssertionError(f'unexpected executable literal {node.value!r}')


def test_real_isolated_cluster_cleans_up_on_pytest_failure(tmp_path: Path):
    """Spawn a real ephemeral PG cluster (never 55432 / 56329), record its own `data_directory`
    after `SELECT 1` succeeds, fail intentionally, and assert `rc == 1` plus that exact own
    cluster directory is removed (concurrency-safe: no global temp dir diffing).
    """
    pg_bin = runner.find_pg_bin()
    cn_root = tmp_path / '中文父目录'
    record_file = tmp_path / 'own_data_dir.txt'

    failing_test = tmp_path / 'test_force_fail.py'
    failing_test.write_text(
        "import os, pathlib, psycopg\n"
        "def test_connect_and_fail():\n"
        "    url = os.environ['TEST_DATABASE_URL'].replace('postgresql+psycopg://', 'postgresql://')\n"
        "    assert ':55432/' not in url and ':56329/' not in url\n"
        "    with psycopg.connect(url) as conn:\n"
        "        assert conn.execute('SELECT 1').fetchone()[0] == 1\n"
        "        data_dir = str(conn.execute('SHOW data_directory').fetchone()[0])\n"
        f"    pathlib.Path({str(record_file)!r}).write_text(data_dir, encoding='utf-8')\n"
        "    raise AssertionError('intentional failure to test cleanup')\n",
        encoding='utf-8',
    )
    rc = runner.run_with_isolated_postgres(
        [str(failing_test), '-q'],
        pg_bin_arg=str(pg_bin),
        temp_root_arg=str(cn_root),
    )
    assert rc == 1
    assert record_file.exists(), 'child test did not reach SELECT 1 / record its data_directory'
    own_data_dir = Path(record_file.read_text(encoding='utf-8').strip())
    assert own_data_dir.name == 'data'
    assert not own_data_dir.exists()
    assert not own_data_dir.parent.exists()
