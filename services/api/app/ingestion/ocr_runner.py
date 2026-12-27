"""M2 API-side controlled OCR subprocess runner & offline weights checker.

Strict invariants:
- Fixed invocation of `services/ocr/.venv/Scripts/python.exe` + `services/ocr/worker.py`.
- Hidden short-lived subprocess on Windows (`CREATE_NO_WINDOW`), zero DB/network/model-key access.
- Never holds a database transaction while waiting on the OCR subprocess.
- Supports cooperative cancellation & hard timeout with guaranteed child process cleanup.
- Supports deterministic injection (`ocr_exec_fn`) for isolated tests without real weights.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import queue
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[4]
OCR_DIR = ROOT / 'services' / 'ocr'
OCR_WORKER_SCRIPT = OCR_DIR / 'worker.py'
OCR_VENV_PYTHON = (
    OCR_DIR / '.venv' / 'Scripts' / 'python.exe'
    if os.name == 'nt'
    else OCR_DIR / '.venv' / 'bin' / 'python'
)

MAX_PDF_PAGE_PIXELS = 16_000_000
DEFAULT_TARGET_DPI = 200.0
MIN_SAFE_DPI = 36.0
DEFAULT_PACKAGE_PIXEL_BUDGET = 80_000_000
DEFAULT_OCR_TIMEOUT_SEC = 180.0


def _subprocess_env() -> dict[str, str]:
    """Minimal sanitized environment with network proxies & hub downloads disabled."""
    keep_keys = {'PATH', 'SYSTEMROOT', 'TEMP', 'TMP', 'USERPROFILE', 'HOME', 'PADDLE_OCR_MODEL_DIR', 'WINDIR'}
    env = {k: v for k, v in os.environ.items() if k.upper() in keep_keys}
    env['PYTHONIOENCODING'] = 'utf-8'
    env['PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK'] = 'True'
    env['DISABLE_MODEL_SOURCE_CHECK'] = 'True'
    env['HF_HUB_OFFLINE'] = '1'
    env['TRANSFORMERS_OFFLINE'] = '1'
    env['MODELSCOPE_CACHE_OFFLINE'] = '1'
    env['NO_PROXY'] = '*'
    return env


def _creationflags() -> int:
    if os.name == 'nt':
        return int(getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000))
    return 0


def compute_safe_pdf_render_plan(
    width_pt: float,
    height_pt: float,
    *,
    target_dpi: float = DEFAULT_TARGET_DPI,
    max_page_pixels: int = MAX_PDF_PAGE_PIXELS,
    remaining_budget_pixels: int = DEFAULT_PACKAGE_PIXEL_BUDGET,
) -> dict[str, Any]:
    """Mirror of worker's pre-allocation PDF pixel budget planner (pure Python, zero bitmap allocation)."""
    if (
        not isinstance(width_pt, (int, float))
        or not isinstance(height_pt, (int, float))
        or not math.isfinite(width_pt)
        or not math.isfinite(height_pt)
        or width_pt <= 0.0
        or height_pt <= 0.0
    ):
        return {
            'ok': False,
            'error_code': 'invalid_pdf_page_dimensions',
            'error_message': 'PDF 页面物理尺寸非法（非正或非有限），已跳过渲染并转人工复核。',
        }
    eff_limit = min(int(max_page_pixels), int(remaining_budget_pixels))
    if eff_limit <= 0:
        return {
            'ok': False,
            'error_code': 'pdf_package_pixel_budget_exhausted',
            'error_message': '整包渲染像素预算已耗尽，请拆包后重试。',
        }
    dpi = float(target_dpi)
    scale = dpi / 72.0
    w_px = math.ceil(width_pt * scale)
    h_px = math.ceil(height_pt * scale)
    pixels = w_px * h_px
    if pixels > eff_limit:
        max_scale = math.sqrt((eff_limit * 0.96) / (width_pt * height_pt))
        dpi = min(dpi, max_scale * 72.0)
        for _ in range(8):
            if dpi < MIN_SAFE_DPI:
                break
            scale = dpi / 72.0
            w_px = math.ceil(width_pt * scale)
            h_px = math.ceil(height_pt * scale)
            pixels = w_px * h_px
            if pixels <= eff_limit:
                break
            dpi *= 0.92
    if dpi < MIN_SAFE_DPI or w_px <= 0 or h_px <= 0 or (w_px * h_px) > eff_limit:
        return {
            'ok': False,
            'error_code': 'pdf_page_pixel_budget_exceeded',
            'error_message': 'PDF 页面尺寸过大，无法在 1600 万像素及整包预算内安全缩放，请拆分或转人工复核。',
        }
    return {
        'ok': True,
        'dpi': round(dpi, 4),
        'width_px': int(w_px),
        'height_px': int(h_px),
        'pixels': int(w_px * h_px),
        'scale_x': float(w_px) / float(width_pt),
        'scale_y': float(h_px) / float(height_pt),
    }


def check_ocr_weights_offline(*, timeout_sec: float = 20.0) -> dict[str, Any]:
    """Check offline OCR weights via the isolated OCR venv (never downloads weights)."""
    if not OCR_VENV_PYTHON.is_file():
        return {
            'ok': False,
            'weights_available': False,
            'code': 'ocr_venv_missing',
            'message': '未找到独立 OCR Python 环境（services/ocr/.venv），已降级为人工核对模式。',
        }
    if not OCR_WORKER_SCRIPT.is_file():
        return {
            'ok': False,
            'weights_available': False,
            'code': 'ocr_worker_missing',
            'message': '未找到受控 OCR 执行脚本，已降级为人工核对模式。',
        }
    try:
        proc = subprocess.run(
            [str(OCR_VENV_PYTHON), str(OCR_WORKER_SCRIPT), '--check-weights'],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=timeout_sec,
            env=_subprocess_env(),
            creationflags=_creationflags(),
        )
    except subprocess.TimeoutExpired:
        return {
            'ok': False,
            'weights_available': False,
            'code': 'ocr_check_timeout',
            'message': '离线 OCR 权重检查超时，已安全降级为人工核对模式。',
        }
    except OSError as exc:
        return {
            'ok': False,
            'weights_available': False,
            'code': 'ocr_spawn_failed',
            'message': f'无法启动受控 OCR 进程（{type(exc).__name__}），已降级为人工核对模式。',
        }

    for line in (proc.stdout or '').splitlines():
        line_s = line.strip()
        if not line_s.startswith('{'):
            continue
        try:
            data = json.loads(line_s)
            if isinstance(data, dict) and 'weights_available' in data:
                return data
        except json.JSONDecodeError:
            continue
    return {
        'ok': False,
        'weights_available': False,
        'code': 'ocr_check_invalid_output',
        'message': '离线 OCR 权重检查未返回有效结构化结果，已安全降级为人工核对模式。',
    }


def run_ocr_extraction_subprocess(
    attachments: list[dict[str, Any]],
    *,
    max_package_render_pixels: int = DEFAULT_PACKAGE_PIXEL_BUDGET,
    timeout_sec: float = DEFAULT_OCR_TIMEOUT_SEC,
    on_page_result: Callable[[dict[str, Any]], None] | None = None,
    on_heartbeat: Callable[[], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    ocr_exec_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute one controlled CPU OCR subprocess for a frozen attachment list (NO DB transaction held).

    Returns `{ok, cancelled, timed_out, weights_available, pages, failed_pages, error_code, error_message}`.
    """
    if ocr_exec_fn is not None:
        return ocr_exec_fn(
            attachments,
            max_package_render_pixels=max_package_render_pixels,
            on_page_result=on_page_result,
            cancel_check=cancel_check,
        )

    if not OCR_VENV_PYTHON.is_file() or not OCR_WORKER_SCRIPT.is_file():
        return {
            'ok': False,
            'cancelled': False,
            'timed_out': False,
            'weights_available': False,
            'pages': [],
            'failed_pages': [],
            'error_code': 'ocr_runtime_missing',
            'error_message': '本地 OCR 运行环境未就绪，已安全降级为人工核对模式。',
        }

    manifest_payload = {
        'max_package_render_pixels': int(max_package_render_pixels),
        'attachments': [
            {
                'attachment_id': str(a['attachment_id']),
                'path': str(a['path']),
            }
            for a in attachments
        ],
    }

    pages: list[dict[str, Any]] = []
    failed_pages: list[dict[str, Any]] = []
    weights_available = False
    done_seen = False

    with tempfile.NamedTemporaryFile(
        mode='w',
        encoding='utf-8',
        suffix='.json',
        prefix='m2_ocr_manifest_',
        delete=False,
    ) as tf:
        json.dump(manifest_payload, tf, ensure_ascii=False)
        manifest_path = Path(tf.name)

    proc: subprocess.Popen[str] | None = None
    reader_thread: threading.Thread | None = None
    try:
        proc = subprocess.Popen(
            [str(OCR_VENV_PYTHON), str(OCR_WORKER_SCRIPT), '--manifest', str(manifest_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding='utf-8',
            errors='replace',
            env=_subprocess_env(),
            creationflags=_creationflags(),
        )
        line_q: queue.Queue[str | None] = queue.Queue()

        def _read_stdout(stream) -> None:
            try:
                for ln in stream:
                    line_q.put(ln)
            except Exception:
                pass
            finally:
                line_q.put(None)

        assert proc.stdout is not None
        reader_thread = threading.Thread(target=_read_stdout, args=(proc.stdout,), daemon=True)
        reader_thread.start()

        deadline = time.monotonic() + max(5.0, float(timeout_sec))
        last_hb = time.monotonic()
        eof = False
        while not eof:
            if cancel_check is not None and cancel_check():
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3.0)
                return {
                    'ok': False,
                    'cancelled': True,
                    'timed_out': False,
                    'weights_available': weights_available,
                    'pages': pages,
                    'failed_pages': failed_pages,
                    'error_code': 'cancelled',
                    'error_message': '识别已取消。',
                }
            now_m = time.monotonic()
            if now_m > deadline:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3.0)
                return {
                    'ok': False,
                    'cancelled': False,
                    'timed_out': True,
                    'weights_available': weights_available,
                    'pages': pages,
                    'failed_pages': failed_pages,
                    'error_code': 'ocr_timeout',
                    'error_message': '本地 OCR 识别超时，已回收子进程，可重试未处理页或人工核对。',
                }
            if on_heartbeat is not None and (now_m - last_hb) >= 15.0:
                last_hb = now_m
                on_heartbeat()
            try:
                item = line_q.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:
                eof = True
                break
            line_s = item.strip()
            if not line_s.startswith('{'):
                continue
            try:
                evt = json.loads(line_s)
            except json.JSONDecodeError:
                continue
            etype = evt.get('type')
            if etype == 'page_result':
                pages.append(evt)
                if evt.get('status') == 'failed':
                    failed_pages.append(evt)
                if on_page_result is not None:
                    on_page_result(evt)
            elif etype == 'done':
                done_seen = True
                weights_available = bool(evt.get('weights_available'))

        rc = proc.wait(timeout=5.0)
        if rc != 0 and not done_seen:
            return {
                'ok': False,
                'cancelled': False,
                'timed_out': False,
                'weights_available': weights_available,
                'pages': pages,
                'failed_pages': failed_pages,
                'error_code': 'ocr_subprocess_crashed',
                'error_message': f'本地 OCR 子进程异常退出（exit={rc}），可重试或人工核对。',
            }
        return {
            'ok': True,
            'cancelled': False,
            'timed_out': False,
            'weights_available': weights_available,
            'pages': pages,
            'failed_pages': failed_pages,
            'error_code': None,
            'error_message': None,
        }
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
        if proc is not None and proc.stdout is not None:
            try:
                proc.stdout.close()
            except Exception:
                pass
        if reader_thread is not None and reader_thread.is_alive():
            reader_thread.join(timeout=1.0)
        try:
            manifest_path.unlink(missing_ok=True)
        except OSError:
            pass
