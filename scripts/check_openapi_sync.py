"""Offline OpenAPI schema generator & drift checker (zero network / zero DB connection).

Usage:
  services\\api\\.venv\\Scripts\\python.exe scripts\\check_openapi_sync.py --check
  services\\api\\.venv\\Scripts\\python.exe scripts\\check_openapi_sync.py --write
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
API_DIR = ROOT / 'services' / 'api'
OPENAPI_PATH = ROOT / 'apps' / 'web' / 'src' / 'api' / 'generated' / 'openapi.json'


def _load_offline_openapi() -> str:
    # Ensure config.py passes its URL prefix check without reading/connecting to any real DB!
    os.environ.setdefault('DATABASE_URL', 'postgresql+psycopg://offline:offline@127.0.0.1:1/offline_schema_only')
    os.environ['IMPORT_AUTO_WORKER'] = 'false'
    os.environ['CALENDAR_AUTO_REFRESH'] = 'false'
    if str(API_DIR) not in sys.path:
        sys.path.insert(0, str(API_DIR))
    from app.main import app  # noqa: PLC0415

    spec = app.openapi()
    return json.dumps(spec, ensure_ascii=False, indent=2) + '\n'


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='离线生成或校验 OpenAPI 契约（不连日常库或服务）。')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--check', action='store_true', help='校验 openapi.json 与源码一致，有差异时返回非零退出码。')
    group.add_argument('--write', action='store_true', help='从 FastAPI 源码离线重新生成 openapi.json。')
    args = parser.parse_args(argv)

    generated = _load_offline_openapi()
    if args.write:
        OPENAPI_PATH.parent.mkdir(parents=True, exist_ok=True)
        OPENAPI_PATH.write_text(generated, encoding='utf-8')
        print(f'[openapi] Wrote {OPENAPI_PATH} ({len(generated)} bytes).')
        return 0

    if not OPENAPI_PATH.is_file():
        print(f'[openapi] MISSING: {OPENAPI_PATH}', file=sys.stderr)
        return 2
    existing = OPENAPI_PATH.read_text(encoding='utf-8')
    if existing != generated:
        print(
            '[openapi] DRIFT DETECTED between FastAPI source and apps/web/src/api/generated/openapi.json. '
            'Run scripts/check_openapi_sync.py --write and apps/web npm run gen:api.',
            file=sys.stderr,
        )
        return 1
    print('[openapi] OK: openapi.json matches FastAPI source.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
