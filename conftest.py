"""Root pytest bootstrap: isolates DATABASE_URL/.env strictly BEFORE importing any `app` module.

Placed at the repository root so running `pytest` on ANY path (including `tmp/*.py`
or standalone probes outside `tests/`) automatically enforces daily-DB isolation.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

_ROOT = Path(__file__).resolve().parent
_TESTS_DIR = _ROOT / 'tests'
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from db_guard import BLOCKED_DAILY_DB_URL, install_pytest_db_isolation  # noqa: E402

_EFF_URL, _ISOLATION_MODE, _ISOLATION_NOTICE = install_pytest_db_isolation()


def pytest_configure(config):
    global _EFF_URL, _ISOLATION_MODE, _ISOLATION_NOTICE
    _EFF_URL, _ISOLATION_MODE, _ISOLATION_NOTICE = install_pytest_db_isolation()
    if _ISOLATION_NOTICE:
        os.environ.setdefault('PYTEST_DB_ISOLATION_NOTICE', _ISOLATION_NOTICE)


def pytest_report_header(config):
    if _ISOLATION_MODE == 'blocked' and os.environ.get('DATABASE_URL') == BLOCKED_DAILY_DB_URL:
        return '[db-isolation] 已阻断日常 .env 数据库连接（纯单测可用；集成测试请用 scripts/run_isolated_tests.py）'
    return '[db-isolation] 已启用显式专用测试数据库隔离模式'
