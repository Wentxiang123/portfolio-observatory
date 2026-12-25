"""A4 Safe idempotent v3.0 relational backfill & parity verification CLI.

Usage:
  services\\api\\.venv\\Scripts\\python.exe scripts\\migrate_v3_relational.py --verify-only
  services\\api\\.venv\\Scripts\\python.exe scripts\\migrate_v3_relational.py --apply
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
API_DIR = ROOT / 'services' / 'api'
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description='A4 v3.0 关系型数据回填与新旧对账工具（无损保留全部旧数据）。')
    p.add_argument('--apply', action='store_true', help='执行幂等回填写入并立即核对一致性。')
    p.add_argument('--verify-only', action='store_true', help='仅只读核对新旧一致性，不写入。')
    ns = p.parse_args(argv)

    from app.config import PRIVATE
    from app.db import Session, engine
    from app.v3_parity import run_readonly_v3_parity
    from app.v3_relational import backfill_all_v3_tables, verify_v3_parity

    backups_dir = PRIVATE / 'backups'
    if ns.apply:
        with Session.begin() as s:
            backfilled = backfill_all_v3_tables(s, include_backups_dir=backups_dir)
            parity = verify_v3_parity(s, backups_dir=backups_dir)
        print(json.dumps({'ok': parity['ok'], 'backfilled': backfilled, 'parity': parity}, ensure_ascii=False, indent=2))
        return 0 if parity['ok'] else 2

    parity = run_readonly_v3_parity(engine, backups_dir=backups_dir)
    print(json.dumps({'ok': parity['ok'], 'parity': parity}, ensure_ascii=False, indent=2))
    return 0 if parity['ok'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
