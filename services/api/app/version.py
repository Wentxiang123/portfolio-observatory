"""Single canonical application version source loaded from repo root `VERSION`."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
VERSION_FILE = ROOT / 'VERSION'
FALLBACK_VERSION = '2.0.0'


def read_app_version() -> str:
    try:
        if VERSION_FILE.exists():
            raw = VERSION_FILE.read_text(encoding='utf-8-sig').strip()
            if raw:
                return raw
    except OSError:
        pass
    return FALLBACK_VERSION


APP_VERSION = read_app_version()
