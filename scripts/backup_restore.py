"""Thin CLI wrapper delegating backup/verify/drill-restore/baseline to `app.backup_service`.

Keeps all original symbols re-exported for backward compatibility with scripts & tests.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
API_DIR = ROOT / 'services' / 'api'
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from app.backup_service import *  # noqa: E402, F401, F403
from app.backup_service import (  # noqa: E402, F401
    _collect_db_baseline,
    _pg_tool,
    _strip_libpq_env,
    main,
)

if __name__ == '__main__':
    raise SystemExit(main())
