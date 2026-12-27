"""M2 controlled CPU-only offline OCR & scanned-PDF subprocess worker.

Strict invariants:
- Read-only on original attachment files; receives server-resolved paths via manifest JSON.
- ZERO database access, ZERO network downloads, ZERO arbitrary command execution.
- Enforces 16,000,000 pixel/page limit BEFORE allocating any PDF bitmap (pypdfium2).
- Keeps detection boxes and recognition items separated (never index-zips filtered results).
- Emits structured NDJSON lines to stdout (one per page + final summary); never logs raw OCR text.
"""
from __future__ import annotations

import argparse
import gc
import json
import math
import os
from pathlib import Path
import sys
from typing import Any

# Hard-disable any implicit upstream model/hub checks or downloads
os.environ['PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK'] = 'True'
os.environ['HF_HUB_OFFLINE'] = '1'
os.environ['TRANSFORMERS_OFFLINE'] = '1'
os.environ['MODELSCOPE_CACHE_OFFLINE'] = '1'
os.environ['DISABLE_MODEL_SOURCE_CHECK'] = 'True'

MAX_PDF_PAGE_PIXELS = 16_000_000
DEFAULT_TARGET_DPI = 200.0
MIN_SAFE_DPI = 36.0
DEFAULT_PACKAGE_PIXEL_BUDGET = 80_000_000
MAX_IMAGE_PIXELS = 40_000_000
LONG_IMAGE_MIN_HEIGHT = 2400
LONG_IMAGE_MIN_ASPECT = 2.2
LONG_IMAGE_SLICE_HEIGHT = 1600
LONG_IMAGE_OVERLAP = 120
LOW_CONFIDENCE_THRESHOLD = 0.55


def _emit_ndjson(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(',', ':')) + '\n')
    sys.stdout.flush()


def compute_safe_pdf_render_plan(
    width_pt: float,
    height_pt: float,
    *,
    target_dpi: float = DEFAULT_TARGET_DPI,
    max_page_pixels: int = MAX_PDF_PAGE_PIXELS,
    remaining_budget_pixels: int = DEFAULT_PACKAGE_PIXEL_BUDGET,
) -> dict[str, Any]:
    """Compute safe PDF bitmap dimensions BEFORE allocation.

    Returns `{ok, dpi, width_px, height_px, pixels, scale_x, scale_y, error_code, error_message}`.
    Never allocates a bitmap; rejects non-positive/non-finite dimensions and unscalable pages.
    """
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
        # Proportionally scale down DPI so ceil(w)*ceil(h) fits strictly within eff_limit
        base_pt_area = width_pt * height_pt
        if base_pt_area <= 0.0:
            return {
                'ok': False,
                'error_code': 'invalid_pdf_page_dimensions',
                'error_message': 'PDF 页面面积非法，已跳过渲染。',
            }
        # Conservative factor 0.96 to absorb ceiling rounding
        max_scale = math.sqrt((eff_limit * 0.96) / base_pt_area)
        dpi = min(dpi, max_scale * 72.0)
        # Iterate downward slightly if ceil rounding still exceeds limit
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


def _candidate_weight_dirs() -> list[Path]:
    dirs: list[Path] = []
    env_dir = os.environ.get('PADDLE_OCR_MODEL_DIR', '').strip()
    if env_dir:
        dirs.append(Path(env_dir))
    local_dir = Path(__file__).resolve().parent / 'models'
    dirs.append(local_dir)
    home = Path.home()
    dirs.append(home / '.paddlex' / 'official_models')
    dirs.append(home / '.paddleocr' / 'whl')
    return dirs


DET_MODEL_NAME = 'PP-OCRv5_mobile_det'
REC_MODEL_NAME = 'PP-OCRv5_mobile_rec'
REQUIRED_MODEL_FILES = ('inference.json', 'inference.yml', 'inference.pdiparams')


def _has_complete_model_files(model_dir: Path) -> bool:
    return model_dir.is_dir() and all((model_dir / fn).is_file() for fn in REQUIRED_MODEL_FILES)


def _find_offline_weight_dirs() -> tuple[Path | None, Path | None]:
    det_dir: Path | None = None
    rec_dir: Path | None = None
    for base in _candidate_weight_dirs():
        if not base.is_dir():
            continue
        cand_det = base / DET_MODEL_NAME
        cand_rec = base / REC_MODEL_NAME
        if det_dir is None and _has_complete_model_files(cand_det):
            det_dir = cand_det
        if rec_dir is None and _has_complete_model_files(cand_rec):
            rec_dir = cand_rec
        if det_dir is not None and rec_dir is not None:
            return det_dir, rec_dir
    return det_dir, rec_dir


def check_offline_weights() -> dict[str, Any]:
    """Check whether local offline PP-OCRv5_mobile det+rec 3-file weights exist (zero network, no abs paths returned)."""
    det_dir, rec_dir = _find_offline_weight_dirs()

    has_paddle = False
    has_pypdfium2 = False
    try:
        import paddleocr  # noqa: F401
        has_paddle = True
    except Exception:
        has_paddle = False
    try:
        import pypdfium2  # noqa: F401
        has_pypdfium2 = True
    except Exception:
        has_pypdfium2 = False

    if det_dir is None or rec_dir is None:
        return {
            'ok': False,
            'weights_available': False,
            'has_paddleocr': has_paddle,
            'has_pypdfium2': has_pypdfium2,
            'det_ready': det_dir is not None,
            'rec_ready': rec_dir is not None,
            'code': 'ocr_weights_missing',
            'message': '本地缺少完整的离线 OCR 权重（需 PP-OCRv5_mobile_det 与 PP-OCRv5_mobile_rec 各 3 件套），已安全降级为人工核对模式（不会自动联网下载）。',
        }

    return {
        'ok': True,
        'weights_available': True,
        'has_paddleocr': has_paddle,
        'has_pypdfium2': has_pypdfium2,
        'det_ready': True,
        'rec_ready': True,
        'code': 'ok',
        'message': '离线 OCR 权重已就绪。',
    }


def plan_long_image_slices(width: int, height: int, gray_row_means: list[float] | None = None) -> list[tuple[int, int]]:
    """Slice tall screenshots along whitespace bands with overlap to avoid cutting text lines."""
    if height <= LONG_IMAGE_MIN_HEIGHT or (height / max(1, width)) < LONG_IMAGE_MIN_ASPECT:
        return [(0, height)]
    slices: list[tuple[int, int]] = []
    y = 0
    while y < height:
        target_end = min(height, y + LONG_IMAGE_SLICE_HEIGHT)
        if target_end < height and gray_row_means and len(gray_row_means) == height:
            # Look +/- 100px around target_end for the brightest (most whitespace) row
            lo = max(y + 400, target_end - 100)
            hi = min(height - 1, target_end + 100)
            best_row = target_end
            best_val = -1.0
            for r in range(lo, hi + 1):
                if gray_row_means[r] > best_val:
                    best_val = gray_row_means[r]
                    best_row = r
            target_end = best_row
        slices.append((y, target_end))
        if target_end >= height:
            break
        y = max(y + 1, target_end - LONG_IMAGE_OVERLAP)
    return slices


def _poly_bbox(pts: list[list[float]]) -> tuple[float, float, float, float]:
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def _bbox_iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[2], b[2])
    iy1 = min(a[3], b[3])
    iw = max(0.0, ix1 - ix0)
    ih = max(0.0, iy1 - iy0)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(0.0, (b[2] - b[0]) * (b[3] - b[1]))
    denom = area_a + area_b - inter
    return (inter / denom) if denom > 0.0 else 0.0


def _bbox_area(b: tuple[float, float, float, float]) -> float:
    return max(0.0, (b[2] - b[0]) * (b[3] - b[1]))


def _is_same_orig_box(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    """Return True if two original-image bboxes from different slices represent the same text box."""
    if _bbox_iou(a, b) >= 0.5:
        return True
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[2], b[2])
    iy1 = min(a[3], b[3])
    iw = max(0.0, ix1 - ix0)
    ih = max(0.0, iy1 - iy0)
    inter = iw * ih
    if inter <= 0.0:
        return False
    min_area = min(_bbox_area(a), _bbox_area(b))
    min_w = min(max(0.0, a[2] - a[0]), max(0.0, b[2] - b[0]))
    min_h = min(max(0.0, a[3] - a[1]), max(0.0, b[3] - b[1]))
    if min_area <= 0.0 or min_w <= 0.0 or min_h <= 0.0:
        return False
    return (inter / min_area) >= 0.75 and (iw / min_w) >= 0.6 and (ih / min_h) >= 0.6


def dedupe_sliced_ocr_results(
    slice_results: list[tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Deduplicate overlapping boxes across long-image slices using original-image coordinates."""
    if not slice_results:
        return [], [], []
    if len(slice_results) == 1:
        return list(slice_results[0][0]), list(slice_results[0][1]), list(slice_results[0][2])

    kept_det: list[tuple[int, tuple[float, float, float, float], dict[str, Any]]] = []
    kept_rec: list[tuple[int, tuple[float, float, float, float], dict[str, Any]]] = []
    raw_unread: list[tuple[int, tuple[float, float, float, float], dict[str, Any]]] = []

    def _rec_rank(item: dict[str, Any], box: tuple[float, float, float, float]) -> tuple[int, int, float, float]:
        txt = str(item.get('text') or '').strip()
        return (
            0 if item.get('low_confidence') else 1,
            len(txt),
            float(item.get('confidence') or 0.0),
            _bbox_area(box),
        )

    for s_idx, (d_list, r_list, u_list) in enumerate(slice_results):
        for d in d_list:
            pts = d.get('polygon') or []
            if not pts:
                continue
            box = _poly_bbox(pts)
            matched_idx = None
            for idx, (prev_s, prev_box, _prev_d) in enumerate(kept_det):
                if prev_s != s_idx and _is_same_orig_box(prev_box, box):
                    matched_idx = idx
                    break
            if matched_idx is None:
                kept_det.append((s_idx, box, dict(d)))
            else:
                prev_s, prev_box, _prev_d = kept_det[matched_idx]
                if _bbox_area(box) > _bbox_area(prev_box):
                    kept_det[matched_idx] = (s_idx, box, dict(d))

        for r in r_list:
            pts = r.get('polygon') or []
            if not pts:
                continue
            box = _poly_bbox(pts)
            matched_idx = None
            for idx, (prev_s, prev_box, _prev_r) in enumerate(kept_rec):
                if prev_s != s_idx and _is_same_orig_box(prev_box, box):
                    matched_idx = idx
                    break
            if matched_idx is None:
                kept_rec.append((s_idx, box, dict(r)))
            else:
                prev_s, prev_box, prev_r = kept_rec[matched_idx]
                if _rec_rank(r, box) > _rec_rank(prev_r, prev_box):
                    kept_rec[matched_idx] = (s_idx, box, dict(r))

        for u in u_list:
            pts = u.get('polygon') or []
            if not pts:
                continue
            raw_unread.append((s_idx, _poly_bbox(pts), dict(u)))

    # Deduplicate unread boxes across slices and drop clipped fragments already read cleanly in another slice
    kept_unread: list[tuple[int, tuple[float, float, float, float], dict[str, Any]]] = []
    for s_idx, box, u in raw_unread:
        covered_by_good_rec = any(
            rec_s != s_idx and not rec_item.get('low_confidence') and _is_same_orig_box(rec_box, box)
            for rec_s, rec_box, rec_item in kept_rec
        )
        if covered_by_good_rec:
            continue
        matched_idx = None
        for idx, (prev_s, prev_box, _prev_u) in enumerate(kept_unread):
            if prev_s != s_idx and _is_same_orig_box(prev_box, box):
                matched_idx = idx
                break
        if matched_idx is None:
            kept_unread.append((s_idx, box, u))
        else:
            prev_s, prev_box, _prev_u = kept_unread[matched_idx]
            if _bbox_area(box) > _bbox_area(prev_box):
                kept_unread[matched_idx] = (s_idx, box, u)

    out_det: list[dict[str, Any]] = []
    for i, (_s, _b, d) in enumerate(kept_det):
        d['box_index'] = i
        out_det.append(d)

    out_rec: list[dict[str, Any]] = []
    for i, (_s, _b, r) in enumerate(kept_rec):
        r['rec_index'] = i
        out_rec.append(r)

    out_unread: list[dict[str, Any]] = [u for (_s, _b, u) in kept_unread]
    return out_det, out_rec, out_unread


def _run_paddle_on_rgb_array(ocr_engine: Any, rgb_arr: Any, offset_y: int = 0) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Run PaddleOCR on an RGB numpy array while keeping detection boxes and recognition items separated."""
    det_boxes: list[dict[str, Any]] = []
    rec_items: list[dict[str, Any]] = []
    unread_boxes: list[dict[str, Any]] = []

    raw_res = ocr_engine.predict(rgb_arr) if hasattr(ocr_engine, 'predict') else ocr_engine.ocr(rgb_arr)
    if not raw_res:
        return det_boxes, rec_items, unread_boxes

    # PaddleOCR 3.x returns list of dict-like result objects with dt_polys / rec_texts / rec_scores / rec_polys
    for page_obj in raw_res:
        if isinstance(page_obj, dict) or hasattr(page_obj, 'get'):
            dt_polys = page_obj.get('dt_polys') if hasattr(page_obj, 'get') else None
            dt_polys = list(dt_polys) if dt_polys is not None else []
            rec_polys = page_obj.get('rec_polys') if hasattr(page_obj, 'get') else None
            rec_polys = list(rec_polys) if rec_polys is not None else []
            rec_texts = page_obj.get('rec_texts') if hasattr(page_obj, 'get') else None
            rec_texts = list(rec_texts) if rec_texts is not None else []
            rec_scores = page_obj.get('rec_scores') if hasattr(page_obj, 'get') else None
            rec_scores = list(rec_scores) if rec_scores is not None else []

            det_bboxes: list[tuple[int, list[list[float]], tuple[float, float, float, float]]] = []
            for idx, poly in enumerate(dt_polys):
                pts = [[float(p[0]), float(p[1]) + offset_y] for p in poly]
                det_boxes.append({'box_index': idx, 'polygon': pts})
                det_bboxes.append((idx, pts, _poly_bbox(pts)))

            rec_bboxes: list[tuple[float, float, float, float]] = []
            for idx, (poly, txt, score) in enumerate(zip(rec_polys, rec_texts, rec_scores)):
                pts = [[float(p[0]), float(p[1]) + offset_y] for p in poly]
                rec_bboxes.append(_poly_bbox(pts))
                sc = float(score)
                t_clean = str(txt or '').strip()
                item = {
                    'rec_index': idx,
                    'polygon': pts,
                    'text': t_clean,
                    'confidence': round(sc, 4),
                    'low_confidence': sc < LOW_CONFIDENCE_THRESHOLD or not t_clean,
                }
                rec_items.append(item)
                if item['low_confidence']:
                    unread_boxes.append(item)

            # Match each detection box against rec_polys by actual spatial IoU (never assume tail-only!)
            for det_idx, pts, d_box in det_bboxes:
                matched = any(_bbox_iou(d_box, r_box) >= 0.3 for r_box in rec_bboxes)
                if not matched:
                    unread_boxes.append({
                        'rec_index': None,
                        'box_index': det_idx,
                        'polygon': pts,
                        'text': '',
                        'confidence': 0.0,
                        'low_confidence': True,
                    })
        elif isinstance(page_obj, list):
            for idx, entry in enumerate(page_obj):
                if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                    continue
                poly = entry[0]
                rec = entry[1]
                pts = [[float(p[0]), float(p[1]) + offset_y] for p in poly]
                det_boxes.append({'box_index': idx, 'polygon': pts})
                t_clean = str(rec[0] or '').strip() if isinstance(rec, (list, tuple)) and rec else ''
                sc = float(rec[1]) if isinstance(rec, (list, tuple)) and len(rec) > 1 else 0.0
                item = {
                    'rec_index': idx,
                    'polygon': pts,
                    'text': t_clean,
                    'confidence': round(sc, 4),
                    'low_confidence': sc < LOW_CONFIDENCE_THRESHOLD or not t_clean,
                }
                rec_items.append(item)
                if item['low_confidence']:
                    unread_boxes.append(item)

    return det_boxes, rec_items, unread_boxes


def _init_offline_ocr_engine() -> Any:
    from paddleocr import PaddleOCR

    det_dir, rec_dir = _find_offline_weight_dirs()
    if det_dir is None or rec_dir is None:
        raise FileNotFoundError('missing_offline_ocr_weights')
    return PaddleOCR(
        text_detection_model_name=DET_MODEL_NAME,
        text_detection_model_dir=str(det_dir),
        text_recognition_model_name=REC_MODEL_NAME,
        text_recognition_model_dir=str(rec_dir),
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_textline_orientation=False,
        device='cpu',
        enable_mkldnn=False,
        cpu_threads=4,
    )


def _pdf_page_has_image_objects(page: Any, pdfium_mod: Any) -> bool:
    """Detect whether a PDF page contains embedded raster/image objects (so hybrid pages with long headers are NOT skipped)."""
    try:
        img_type = getattr(getattr(pdfium_mod, 'raw', None), 'FPDF_PAGEOBJ_IMAGE', 3)
        for obj in page.get_objects(filter=[img_type]):
            if obj is not None:
                return True
        return False
    except Exception:
        try:
            for obj in page.get_objects():
                if getattr(obj, 'type', None) == 3:
                    return True
            return False
        except Exception:
            # Conservative fallback: if we cannot inspect objects, do not silently assume pure text!
            return True


def process_manifest(manifest_path: Path) -> int:
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    attachments: list[dict[str, Any]] = list(manifest.get('attachments') or [])
    pixel_budget = int(manifest.get('max_package_render_pixels') or DEFAULT_PACKAGE_PIXEL_BUDGET)
    weights_info = check_offline_weights()
    ocr_engine = None
    if weights_info.get('weights_available'):
        try:
            ocr_engine = _init_offline_ocr_engine()
        except Exception as exc:
            weights_info = {
                **weights_info,
                'ok': False,
                'weights_available': False,
                'code': 'ocr_init_failed',
                'message': f'本地 OCR 引擎初始化失败（{type(exc).__name__}），已安全降级为人工核对。',
            }

    remaining_pixels = pixel_budget
    total_pages_done = 0
    failed_pages: list[dict[str, Any]] = []

    for att in attachments:
        att_id = str(att.get('attachment_id') or '')
        fpath = Path(str(att.get('path') or ''))
        suffix = fpath.suffix.lower()
        if not fpath.is_file():
            err = {
                'type': 'page_result',
                'attachment_id': att_id,
                'page_no': 1,
                'status': 'failed',
                'error_code': 'attachment_missing',
                'error_message': '附件文件不存在或不可读。',
            }
            failed_pages.append(err)
            _emit_ndjson(err)
            continue

        if suffix == '.pdf':
            try:
                import pypdfium2 as pdfium
                import numpy as np
            except Exception as exc:
                err = {
                    'type': 'page_result',
                    'attachment_id': att_id,
                    'page_no': 1,
                    'status': 'failed',
                    'error_code': 'pdf_runtime_unavailable',
                    'error_message': f'PDF 渲染组件不可用（{type(exc).__name__}）。',
                }
                failed_pages.append(err)
                _emit_ndjson(err)
                continue

            pdf = pdfium.PdfDocument(str(fpath))
            try:
                page_count = len(pdf)
                for p_idx in range(page_count):
                    page_no = p_idx + 1
                    page = pdf[p_idx]
                    try:
                        w_pt, h_pt = page.get_size()
                        rotation = int(page.get_rotation() or 0)
                        # Check hybrid PDF text layer first
                        textpage = page.get_textpage()
                        try:
                            text_layer = (textpage.get_text_range() or '').strip()
                        finally:
                            textpage.close()

                        has_images = _pdf_page_has_image_objects(page, pdfium)
                        if len(text_layer) >= 40 and not has_images:
                            # Reliable pure text layer with ZERO embedded images: skip bitmap OCR
                            _emit_ndjson({
                                'type': 'page_result',
                                'attachment_id': att_id,
                                'page_no': page_no,
                                'status': 'ok',
                                'mode': 'pdf_text_layer',
                                'orig_width': float(w_pt),
                                'orig_height': float(h_pt),
                                'rotation': rotation,
                                'scale_x': 1.0,
                                'scale_y': 1.0,
                                'text_layer': text_layer,
                                'det_boxes': [],
                                'rec_items': [],
                                'unread_boxes': [],
                            })
                            total_pages_done += 1
                            continue

                        plan = compute_safe_pdf_render_plan(
                            float(w_pt),
                            float(h_pt),
                            remaining_budget_pixels=remaining_pixels,
                        )
                        if not plan['ok']:
                            err = {
                                'type': 'page_result',
                                'attachment_id': att_id,
                                'page_no': page_no,
                                'status': 'failed',
                                'error_code': plan['error_code'],
                                'error_message': plan['error_message'],
                                'orig_width': float(w_pt) if math.isfinite(float(w_pt)) else None,
                                'orig_height': float(h_pt) if math.isfinite(float(h_pt)) else None,
                            }
                            failed_pages.append(err)
                            _emit_ndjson(err)
                            continue

                        if ocr_engine is None:
                            err = {
                                'type': 'page_result',
                                'attachment_id': att_id,
                                'page_no': page_no,
                                'status': 'degraded_manual_review',
                                'error_code': weights_info.get('code') or 'ocr_weights_missing',
                                'error_message': weights_info.get('message') or '缺少本地 OCR 权重，请人工核对。',
                                'orig_width': float(w_pt),
                                'orig_height': float(h_pt),
                                'rotation': rotation,
                                'render_plan': plan,
                                'det_boxes': [],
                                'rec_items': [],
                                'unread_boxes': [],
                            }
                            _emit_ndjson(err)
                            total_pages_done += 1
                            continue

                        remaining_pixels -= int(plan['pixels'])
                        bitmap = page.render(scale=float(plan['dpi']) / 72.0)
                        try:
                            pil_img = bitmap.to_pil().convert('RGB')
                            rgb_arr = np.asarray(pil_img)
                        finally:
                            bitmap.close()

                        det_boxes, rec_items, unread_boxes = _run_paddle_on_rgb_array(ocr_engine, rgb_arr)
                        del rgb_arr
                        _emit_ndjson({
                            'type': 'page_result',
                            'attachment_id': att_id,
                            'page_no': page_no,
                            'status': 'ok',
                            'mode': 'pdf_hybrid_ocr' if (has_images and text_layer) else 'pdf_ocr',
                            'has_embedded_images': bool(has_images),
                            'orig_width': float(w_pt),
                            'orig_height': float(h_pt),
                            'rendered_width': int(plan['width_px']),
                            'rendered_height': int(plan['height_px']),
                            'rotation': rotation,
                            'scale_x': float(plan['scale_x']),
                            'scale_y': float(plan['scale_y']),
                            'text_layer': text_layer if has_images else '',
                            'det_boxes': det_boxes,
                            'rec_items': rec_items,
                            'unread_boxes': unread_boxes,
                        })
                        total_pages_done += 1
                    finally:
                        page.close()
                        gc.collect()
            finally:
                pdf.close()
            continue

        # Image attachment (.png, .jpg, .jpeg, .webp)
        try:
            from PIL import Image, ImageOps
            import numpy as np
        except Exception as exc:
            err = {
                'type': 'page_result',
                'attachment_id': att_id,
                'page_no': 1,
                'status': 'failed',
                'error_code': 'image_runtime_unavailable',
                'error_message': f'图像读取组件不可用（{type(exc).__name__}）。',
            }
            failed_pages.append(err)
            _emit_ndjson(err)
            continue

        with Image.open(fpath) as raw_im:
            im = ImageOps.exif_transpose(raw_im).convert('RGB')
            w_px, h_px = int(im.width), int(im.height)
            if w_px <= 0 or h_px <= 0 or (w_px * h_px) > MAX_IMAGE_PIXELS:
                err = {
                    'type': 'page_result',
                    'attachment_id': att_id,
                    'page_no': 1,
                    'status': 'failed',
                    'error_code': 'image_pixels_exceeded',
                    'error_message': '图片像素超出 4000 万安全上限，请裁切后上传。',
                }
                failed_pages.append(err)
                _emit_ndjson(err)
                continue

            if ocr_engine is None:
                _emit_ndjson({
                    'type': 'page_result',
                    'attachment_id': att_id,
                    'page_no': 1,
                    'status': 'degraded_manual_review',
                    'error_code': weights_info.get('code') or 'ocr_weights_missing',
                    'error_message': weights_info.get('message') or '缺少本地 OCR 权重，请人工核对。',
                    'orig_width': w_px,
                    'orig_height': h_px,
                    'rotation': 0,
                    'scale_x': 1.0,
                    'scale_y': 1.0,
                    'det_boxes': [],
                    'rec_items': [],
                    'unread_boxes': [],
                })
                total_pages_done += 1
                continue

            gray_means = list(np.asarray(im.convert('L')).mean(axis=1)) if h_px > LONG_IMAGE_MIN_HEIGHT else None
            slices = plan_long_image_slices(w_px, h_px, gray_means)
            slice_results: list[tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]] = []
            for y0, y1 in slices:
                crop = im.crop((0, y0, w_px, y1))
                rgb_arr = np.asarray(crop)
                slice_results.append(_run_paddle_on_rgb_array(ocr_engine, rgb_arr, offset_y=y0))
                del rgb_arr
            all_det, all_rec, all_unread = dedupe_sliced_ocr_results(slice_results)
            gc.collect()

            _emit_ndjson({
                'type': 'page_result',
                'attachment_id': att_id,
                'page_no': 1,
                'status': 'ok',
                'mode': 'image_ocr_sliced' if len(slices) > 1 else 'image_ocr',
                'orig_width': w_px,
                'orig_height': h_px,
                'rendered_width': w_px,
                'rendered_height': h_px,
                'rotation': 0,
                'scale_x': 1.0,
                'scale_y': 1.0,
                'slice_count': len(slices),
                'det_boxes': all_det,
                'rec_items': all_rec,
                'unread_boxes': all_unread,
            })
            total_pages_done += 1

    _emit_ndjson({
        'type': 'done',
        'weights_available': bool(weights_info.get('weights_available')),
        'weights_code': weights_info.get('code'),
        'completed_pages': total_pages_done,
        'failed_pages': len(failed_pages),
    })
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='M2 CPU-only offline OCR worker')
    parser.add_argument('--check-weights', action='store_true', help='Check offline OCR weights without downloading.')
    parser.add_argument('--manifest', type=str, default='', help='Path to server-generated manifest JSON.')
    args = parser.parse_args(argv)

    if args.check_weights:
        _emit_ndjson(check_offline_weights())
        return 0
    if not args.manifest:
        _emit_ndjson({'type': 'error', 'code': 'missing_manifest', 'message': '缺少 manifest 路径。'})
        return 2
    mp = Path(args.manifest)
    if not mp.is_file():
        _emit_ndjson({'type': 'error', 'code': 'manifest_not_found', 'message': 'manifest 文件不存在。'})
        return 2
    return process_manifest(mp)


if __name__ == '__main__':
    raise SystemExit(main())
