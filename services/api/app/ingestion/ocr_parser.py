"""M2 OCR structured trade & holding-snapshot parser, multi-image overlap detector,
and coordinate-evidence binder.

Strict invariants:
- Keeps detection boxes and recognition items separated; unread/low-confidence boxes enter review.
- Distinguishes orders/delegations/cancelled fills vs executed trades vs pure holding snapshots.
- Detects cross-image overlaps via adjacent-page line/coordinate alignment (excluding fixed headers),
  and NEVER auto-deletes same-minute/same-amount/same-side fills without a reliable external_ref.
- Never back-calculates cost or trades from a bare "持有 100 股" snapshot lacking value/timestamp.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import re
from typing import Any

from .time_fee import parse_decimal_opt, preserve_raw_symbol

_FIXED_HEADER_TOKENS = (
    '日期', '时间', '成交时间', '标的', '代码', '证券代码', '方向', '买卖',
    '数量', '成交价', '价格', '金额', '手续费', '佣金', '持仓', '市值',
    'date', 'time', 'symbol', 'ticker', 'side', 'action', 'qty', 'quantity',
    'price', 'amount', 'fee', 'commission', 'market value', 'holdings',
)

_NON_EXECUTED_WORDS = (
    '已撤单', '撤单', '部分撤单', '委托中', '待成交', '已撤销', '申报', '申请中', '未成交', '废单', '已过期', '已取消', '失败',
    'cancelled', 'canceled', 'pending', 'open order', 'submitted', 'rejected', 'expired', 'unfilled', 'not filled', 'void', 'declined',
)

_KV_CARD_HEADER_WORDS = (
    'trade confirmation', 'order confirmation', 'execution report', 'order details', 'trade details',
    '成交确认', '成交明细', '成交通知', '交易确认', '委托详情', '订单详情',
)

_POSITIVE_FILLED_RE = re.compile(r'(?<!un)(?<!not\s)\b(filled|executed|completed)\b|已成交|全部成交', re.IGNORECASE)

_FOOTER_TOTAL_WORDS = ('合计', '总计', '小计', 'total', 'subtotal', 'summary')

_TRADE_LINE_RE = re.compile(
    r'(?P<dt>\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?(?:[+-]\d{2}:?\d{2}|Z)?)?)?'
    r'.*?'
    r'(?P<side>买入|卖出|申购|赎回|BUY|SELL|BOT|SLD)'
    r'\s+'
    r'(?P<symbol>[A-Za-z0-9._-]{1,20})'
    r'(?:.*?(?:数量|qty|股数|份额)?[:：\s]+(?P<qty>\d+(?:\.\d+)?))?'
    r'(?:.*?(?:@|价格|成交价|均价|price)[:：\s]*(?P<price>\d+(?:\.\d+)?))?'
    r'(?:.*?(?:金额|amount)[:：\s]*(?P<amount>\d+(?:\.\d+)?))?'
    r'(?:.*?(?:费用|佣金|手续费|fee)[:：\s]*(?P<fee>\d+(?:\.\d+)?))?'
    r'(?:.*?\b(?P<ccy>USDT|USDC|USD|HKD|CNY|MYR|JPY|EUR|GBP|SGD)\b)?',
    re.IGNORECASE,
)

_SNAPSHOT_LINE_RE = re.compile(
    r'(?:持仓|持有|\bHOLDINGS?\b|\bPOSITIONS?\b)\s*(?:[:：]|\s+)\s*'
    r'(?P<symbol>[A-Za-z0-9._-]{1,20})'
    r'(?:.*?(?:数量|股数|份额|qty)[:：\s]*(?P<qty>\d+(?:\.\d+)?)\s*(?:股|份)?)?'
    r'(?:.*?(?:市值|现值|market\s*value|value)[:：\s]*(?P<value>\d+(?:\.\d+)?))?'
    r'(?:.*?(?:成本|cost)[:：\s]*(?P<cost>\d+(?:\.\d+)?))?'
    r'(?:.*?\b(?P<ccy>USDT|USDC|USD|HKD|CNY|MYR|JPY|EUR|GBP|SGD)\b)?'
    r'(?:.*?(?P<as_of>\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?(?:[+-]\d{2}:?\d{2}|Z)))?',
    re.IGNORECASE,
)

_EXT_REF_RE = re.compile(r'(?:成交号|成交编号|订单号|流水号|ref|id)[:：#\s]+([A-Za-z0-9_-]{4,64})', re.IGNORECASE)

_KV_KEY_MAP: dict[str, str] = {
    'symbol': 'symbol', 'ticker': 'symbol', 'code': 'symbol', '代码': 'symbol', '标的': 'symbol', '证券代码': 'symbol',
    'side': 'side', 'action': 'side', 'direction': 'side', '方向': 'side', '买卖': 'side',
    'quantity': 'quantity', 'qty': 'quantity', 'shares': 'quantity', '数量': 'quantity', '股数': 'quantity', '份额': 'quantity',
    'price': 'price', 'fill price': 'price', 'avg price': 'price', '价格': 'price', '成交价': 'price', '均价': 'price',
    'currency': 'currency', 'ccy': 'currency', '币种': 'currency',
    'commission': 'fee', 'fee': 'fee', 'fees': 'fee', '佣金': 'fee', '手续费': 'fee', '费用': 'fee',
    'time': 'time', 'trade time': 'time', 'executed at': 'time', 'timestamp': 'time', 'date': 'time', '时间': 'time', '成交时间': 'time',
    'status': 'status', '状态': 'status',
    'market value': 'value', 'value': 'value', '市值': 'value',
    'cost': 'cost', '成本': 'cost',
    'ref': 'external_ref', 'order id': 'external_ref', 'trade id': 'external_ref', '成交号': 'external_ref', '订单号': 'external_ref',
}


def _parse_raw_timestamp_utc(raw: str) -> tuple[datetime | None, bool, str]:
    s = str(raw or '').strip()
    if not s:
        return None, False, 'unknown'
    # Normalize "2026-11-20 10:00:00 -05:00" -> "2026-11-20T10:00:00-05:00"
    norm = re.sub(r'\s+([+-]\d{2}:?\d{2}|Z)$', r'\1', s)
    norm = norm.replace('/', '-').replace('Z', '+00:00')
    if ' ' in norm and 'T' not in norm:
        norm = norm.replace(' ', 'T', 1)
    try:
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is not None:
            return dt.astimezone(timezone.utc), True, 'datetime'
        return None, False, 'datetime' if (':' in s) else 'date'
    except ValueError:
        return None, False, 'datetime' if (':' in s) else ('date' if re.match(r'^\d{4}-\d{1,2}-\d{1,2}', s) else 'unknown')


def _is_non_executed_text(text: str) -> bool:
    low = text.lower()
    return any(w in low for w in _NON_EXECUTED_WORDS)


def _is_positive_filled_text(text: str) -> bool:
    if _is_non_executed_text(text):
        return False
    return bool(_POSITIVE_FILLED_RE.search(text))


def _match_kv_line(txt: str) -> tuple[str, str] | None:
    m = re.match(r'^([A-Za-z\u4e00-\u9fff ]{2,20}?)\s*[:：\s]\s*(.+)$', txt)
    if not m:
        return None
    k_norm = re.sub(r'\s+', ' ', m.group(1).strip().lower())
    canon = _KV_KEY_MAP.get(k_norm)
    if not canon:
        return None
    val = m.group(2).strip()
    if not val:
        return None
    return canon, val


def _try_parse_kv_cards(
    lines: list[dict[str, Any]],
    *,
    att_id: str,
    page_no: int,
    transform: dict[str, Any],
    cur_default: str,
) -> tuple[list[dict[str, Any]], set[int]]:
    """Split and parse one or more two-column key-value trade cards on a page.

    - Repeated KV cards on the same page are split card-by-card instead of dropping later cards.
    - Non-filled / cancelled / rejected / pending cards are emitted as excluded ORDER rows (never TRADE).
    - Incomplete or uncertain-status KV cards are emitted as unresolved rows (never silently dropped).
    """
    segments: list[list[tuple[int, dict[str, Any], tuple[str, str] | None]]] = []
    cur_seg: list[tuple[int, dict[str, Any], tuple[str, str] | None]] = []
    cur_keys: set[str] = set()

    for idx, ln in enumerate(lines):
        txt = ln['text'].strip()
        if not txt:
            continue
        low = txt.lower()
        kv_pair = _match_kv_line(txt)
        is_header = any(h in low for h in _KV_CARD_HEADER_WORDS)

        if is_header:
            if cur_seg and cur_keys:
                segments.append(cur_seg)
                cur_seg = []
                cur_keys = set()
            cur_seg.append((idx, ln, kv_pair))
            if kv_pair:
                cur_keys.add(kv_pair[0])
            continue

        if kv_pair is not None:
            canon, _val = kv_pair
            if canon in cur_keys:
                segments.append(cur_seg)
                cur_seg = []
                cur_keys = set()
            cur_seg.append((idx, ln, kv_pair))
            cur_keys.add(canon)
            continue

        # Non-KV line: attach to current segment only if it looks like a status/header line for an open card
        if cur_seg and (_is_non_executed_text(txt) or _is_positive_filled_text(txt)):
            cur_seg.append((idx, ln, None))
        elif cur_seg and cur_keys:
            segments.append(cur_seg)
            cur_seg = []
            cur_keys = set()

    if cur_seg:
        segments.append(cur_seg)

    out_rows: list[dict[str, Any]] = []
    consumed_indices: set[int] = set()

    for seg in segments:
        kv: dict[str, str] = {}
        card_bbox: list[float] | None = None
        confidences: list[float] = []
        raw_texts: list[str] = []
        non_exec = False
        filled_confirmed = False
        has_header = False

        for _idx, ln, kv_pair in seg:
            txt = ln['text'].strip()
            raw_texts.append(txt)
            confidences.append(float(ln.get('min_confidence') or 0.0))
            if ln.get('bbox'):
                b = ln['bbox']
                if card_bbox is None:
                    card_bbox = list(b)
                else:
                    card_bbox = [
                        min(card_bbox[0], b[0]),
                        min(card_bbox[1], b[1]),
                        max(card_bbox[2], b[2]),
                        max(card_bbox[3], b[3]),
                    ]
            if any(h in txt.lower() for h in _KV_CARD_HEADER_WORDS):
                has_header = True
            if _is_non_executed_text(txt):
                non_exec = True
            elif _is_positive_filled_text(txt):
                filled_confirmed = True
            if kv_pair is not None:
                canon, val = kv_pair
                kv[canon] = val
                if canon == 'status':
                    if _is_non_executed_text(val):
                        non_exec = True
                    elif _is_positive_filled_text(val):
                        filled_confirmed = True

        # Only treat as a KV card if it actually has >=2 KV fields or (header + >=1 KV field)
        if len(kv) < 2 and not (has_header and len(kv) >= 1):
            continue

        for idx, _ln, _kvp in seg:
            consumed_indices.add(idx)

        locator = {
            'attachment_id': att_id,
            'page_no': page_no,
            'bbox': card_bbox,
            'transform': transform,
        }
        min_conf = round(min(confidences) if confidences else 0.0, 4)

        # Non-filled / cancelled / rejected / pending card MUST NEVER become a trade
        if non_exec:
            out_rows.append({
                'row_index': 0,
                'section_name': 'ocr_non_executed',
                'locator': locator,
                'raw_text': ' | '.join(raw_texts)[:2000],
                'raw_data': {'ocr_confidence': min_conf, 'line_kind': 'kv_non_executed', 'kv': kv},
                'role': 'excluded',
                'role_reason': 'OCR 键值卡片为撤单/未成交/非成交状态，不计入正式成交。',
                'included': False,
                'external_ref': str(kv.get('external_ref') or '').strip(),
                'kind': 'ORDER',
                'symbol': preserve_raw_symbol(kv['symbol']) if 'symbol' in kv else '',
                'trade_currency': str(kv.get('currency') or cur_default).strip().upper(),
                'settle_currency': str(kv.get('currency') or cur_default).strip().upper(),
                'quantity': parse_decimal_opt(kv.get('quantity')),
                'price': parse_decimal_opt(kv.get('price')),
                'gross_amount': None,
                'net_amount': None,
                'fee': None,
                'fee_currency': '',
                'fee_missing': False,
                'fee_source': 'missing',
                'raw_occurred_at': str(kv.get('time') or '').strip(),
                'has_explicit_tz': False,
                'raw_local_dt': str(kv.get('time') or '').strip(),
                'time_precision': 'unknown',
                'occurred_at_utc': None,
                'issues': [],
                'warnings': [],
            })
            continue

        # Explicit unknown/uncertain status (present but not confirmed filled) -> unresolved
        if 'status' in kv and not filled_confirmed:
            out_rows.append({
                'row_index': 0,
                'section_name': 'ocr_kv_unresolved',
                'locator': locator,
                'raw_text': ' | '.join(raw_texts)[:2000],
                'raw_data': {'ocr_confidence': min_conf, 'line_kind': 'kv_uncertain_status', 'kv': kv},
                'role': 'unresolved',
                'role_reason': 'OCR 键值卡片状态非明确已成交，请人工核对原图确认，不自动转为成交。',
                'included': False,
                'external_ref': str(kv.get('external_ref') or '').strip(),
                'kind': '',
                'symbol': preserve_raw_symbol(kv['symbol']) if 'symbol' in kv else '',
                'trade_currency': str(kv.get('currency') or cur_default).strip().upper(),
                'settle_currency': str(kv.get('currency') or cur_default).strip().upper(),
                'quantity': parse_decimal_opt(kv.get('quantity')),
                'price': parse_decimal_opt(kv.get('price')),
                'gross_amount': None,
                'net_amount': None,
                'fee': None,
                'fee_currency': '',
                'fee_missing': False,
                'fee_source': 'missing',
                'raw_occurred_at': str(kv.get('time') or '').strip(),
                'has_explicit_tz': False,
                'raw_local_dt': str(kv.get('time') or '').strip(),
                'time_precision': 'unknown',
                'occurred_at_utc': None,
                'issues': ['ocr_uncertain_order_status'],
                'warnings': ['状态未明确为已成交，须人工核对'],
            })
            continue

        # Incomplete KV card (missing symbol or valid BUY/SELL side) -> unresolved so never silently dropped
        kind = _norm_side(kv['side']) if 'side' in kv else ''
        if 'symbol' not in kv or kind not in {'BUY', 'SELL'}:
            out_rows.append({
                'row_index': 0,
                'section_name': 'ocr_kv_unresolved',
                'locator': locator,
                'raw_text': ' | '.join(raw_texts)[:2000],
                'raw_data': {'ocr_confidence': min_conf, 'line_kind': 'kv_incomplete_card', 'kv': kv},
                'role': 'unresolved',
                'role_reason': 'OCR 键值卡片缺少标的或有效买卖方向，保留为未决项供人工核对。',
                'included': False,
                'external_ref': str(kv.get('external_ref') or '').strip(),
                'kind': '',
                'symbol': preserve_raw_symbol(kv['symbol']) if 'symbol' in kv else '',
                'trade_currency': str(kv.get('currency') or cur_default).strip().upper(),
                'settle_currency': str(kv.get('currency') or cur_default).strip().upper(),
                'quantity': parse_decimal_opt(kv.get('quantity')),
                'price': parse_decimal_opt(kv.get('price')),
                'gross_amount': None,
                'net_amount': None,
                'fee': None,
                'fee_currency': '',
                'fee_missing': False,
                'fee_source': 'missing',
                'raw_occurred_at': str(kv.get('time') or '').strip(),
                'has_explicit_tz': False,
                'raw_local_dt': str(kv.get('time') or '').strip(),
                'time_precision': 'unknown',
                'occurred_at_utc': None,
                'issues': ['ocr_incomplete_kv_card'],
                'warnings': ['请对照原图核对不完整的键值卡片'],
            })
            continue

        sym = preserve_raw_symbol(kv['symbol'])
        qty = parse_decimal_opt(kv.get('quantity'))
        px = parse_decimal_opt(kv.get('price'))
        fee = parse_decimal_opt(kv.get('fee'))
        ccy = str(kv.get('currency') or cur_default).strip().upper()
        dt_raw = str(kv.get('time') or '').strip()
        dt_utc, has_tz, prec = _parse_raw_timestamp_utc(dt_raw)
        amt = (qty * px) if (qty is not None and px is not None) else None
        row_issues: list[str] = []
        if fee is None:
            row_issues.append('fee_missing')
        if not dt_raw or dt_utc is None:
            row_issues.append('missing_timestamp')

        out_rows.append({
            'row_index': 0,
            'section_name': 'ocr_kv_card',
            'locator': locator,
            'raw_text': ' | '.join(raw_texts)[:2000],
            'raw_data': {'ocr_confidence': min_conf, 'line_kind': 'kv_trade_card', 'kv': kv},
            'role': 'trade',
            'role_reason': 'OCR 键值成交单识别候选行（必须人工对照原图确认）。',
            'included': True,
            'external_ref': str(kv.get('external_ref') or '').strip(),
            'kind': kind,
            'symbol': sym,
            'trade_currency': ccy,
            'settle_currency': ccy,
            'quantity': qty,
            'price': px,
            'gross_amount': amt,
            'net_amount': None,
            'fee': fee,
            'fee_currency': ccy if fee is not None else '',
            'fee_missing': fee is None,
            'fee_source': 'raw' if fee is not None else 'missing',
            'raw_occurred_at': dt_raw,
            'has_explicit_tz': has_tz,
            'raw_local_dt': dt_raw,
            'time_precision': prec,
            'occurred_at_utc': dt_utc,
            'issues': row_issues,
            'warnings': ['OCR 内容须人工核对确认'],
        })

    return out_rows, consumed_indices


def _polygon_to_bbox(poly: Any) -> list[float] | None:
    if not isinstance(poly, list) or not poly:
        return None
    xs: list[float] = []
    ys: list[float] = []
    for pt in poly:
        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
            xs.append(float(pt[0]))
            ys.append(float(pt[1]))
    if not xs or not ys:
        return None
    return [round(min(xs), 2), round(min(ys), 2), round(max(xs), 2), round(max(ys), 2)]


_STANDALONE_SECTION_HEADERS = frozenset({
    'positions', 'position', 'holdings', 'holding', 'portfolio', 'summary', 'trades', 'executions',
    '持仓', '持仓明细', '持仓列表', '成交明细', '交易明细', '资产概览',
})


def _is_fixed_header_line(text: str) -> bool:
    low = text.strip().lower()
    if not low or len(low) > 120:
        return False
    if low in _STANDALONE_SECTION_HEADERS:
        return True
    hits = sum(1 for tok in _FIXED_HEADER_TOKENS if tok in low)
    return hits >= 2 and not re.search(r'\d{2,}', low)


def _group_rec_items_into_lines(rec_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group OCR boxes into horizontal visual lines by Y first, then sort items within each line by X."""
    enriched: list[tuple[float, float, dict[str, Any], list[float] | None]] = []
    for item in rec_items:
        txt = str(item.get('text') or '').strip()
        if not txt:
            continue
        bbox = _polygon_to_bbox(item.get('polygon'))
        y_mid = ((bbox[1] + bbox[3]) / 2.0) if bbox else 0.0
        x_left = bbox[0] if bbox else 0.0
        enriched.append((y_mid, x_left, item, bbox))
    enriched.sort(key=lambda t: (t[0], t[1]))

    lines: list[dict[str, Any]] = []
    for y_mid, x_left, item, bbox in enriched:
        h = (bbox[3] - bbox[1]) if bbox else 16.0
        tol = max(12.0, h * 0.65)
        if lines and abs(lines[-1]['y_mid'] - y_mid) <= tol:
            cur = lines[-1]
            cur['y_mids'].append(y_mid)
            cur['y_mid'] = sum(cur['y_mids']) / len(cur['y_mids'])
            cur['parts'].append((x_left, str(item.get('text') or '').strip()))
            cur['confidences'].append(float(item.get('confidence') or 0.0))
            if bbox:
                if cur['bbox'] is None:
                    cur['bbox'] = list(bbox)
                else:
                    cur['bbox'] = [
                        min(cur['bbox'][0], bbox[0]),
                        min(cur['bbox'][1], bbox[1]),
                        max(cur['bbox'][2], bbox[2]),
                        max(cur['bbox'][3], bbox[3]),
                    ]
        else:
            lines.append({
                'y_mid': y_mid,
                'y_mids': [y_mid],
                'parts': [(x_left, str(item.get('text') or '').strip())],
                'confidences': [float(item.get('confidence') or 0.0)],
                'bbox': list(bbox) if bbox else None,
            })

    out: list[dict[str, Any]] = []
    for ln in lines:
        ln['parts'].sort(key=lambda p: p[0])
        out.append({
            'text': ' '.join(t for _x, t in ln['parts']).strip(),
            'min_confidence': round(min(ln['confidences']) if ln['confidences'] else 0.0, 4),
            'bbox': ln['bbox'],
            'y_mid': ln['y_mid'],
        })
    return out


def _norm_side(raw: str) -> str:
    s = raw.strip().upper()
    if s in {'买入', '申购', 'BUY', 'BOT'}:
        return 'BUY'
    if s in {'卖出', '赎回', 'SELL', 'SLD'}:
        return 'SELL'
    return s


def parse_ocr_pages_to_candidates(
    page_results: list[dict[str, Any]],
    *,
    default_currency: str | None = None,
) -> dict[str, Any]:
    """Parse OCR page results into M1a/M2 candidate rows, overlap candidates, and review issues."""
    rows: list[dict[str, Any]] = []
    warnings: list[str] = []
    hard_blocks: list[dict[str, Any]] = []
    overlap_candidates: list[dict[str, Any]] = []
    unread_count = 0
    failed_pages_count = 0
    degraded_pages_count = 0
    page_line_signatures: list[list[tuple[int, str, str]]] = []  # per page: [(row_index, norm_text, att_id)]

    cur_default = str(default_currency or '').strip().upper()

    for p_idx, page in enumerate(page_results):
        att_id = str(page.get('attachment_id') or '')
        page_no = int(page.get('page_no') or 1)
        p_status = str(page.get('status') or 'ok')
        transform = {
            'orig_width': page.get('orig_width'),
            'orig_height': page.get('orig_height'),
            'rendered_width': page.get('rendered_width'),
            'rendered_height': page.get('rendered_height'),
            'rotation': page.get('rotation', 0),
            'scale_x': page.get('scale_x', 1.0),
            'scale_y': page.get('scale_y', 1.0),
        }

        if p_status == 'failed':
            failed_pages_count += 1
            warnings.append(f'附件 {att_id[:8]} 第 {page_no} 页识别失败：{page.get("error_message") or page.get("error_code")}')
            page_line_signatures.append([])
            continue

        if p_status == 'degraded_manual_review':
            degraded_pages_count += 1
            warnings.append(
                f'附件 {att_id[:8]} 第 {page_no} 页处于离线人工核对模式（{page.get("error_message") or "缺少本地 OCR 权重"}）。'
            )

        unread_boxes = list(page.get('unread_boxes') or [])
        unread_count += len(unread_boxes)
        for ub in unread_boxes:
            bbox = _polygon_to_bbox(ub.get('polygon'))
            rows.append({
                'row_index': len(rows),
                'section_name': 'ocr_unread',
                'locator': {
                    'attachment_id': att_id,
                    'page_no': page_no,
                    'bbox': bbox,
                    'transform': transform,
                },
                'raw_text': str(ub.get('text') or '(低置信度/未读区域)'),
                'raw_data': {'confidence': ub.get('confidence', 0.0), 'low_confidence': True},
                'role': 'unresolved',
                'role_reason': '检测到低置信度或未读文字框，需对照原图人工核对，防止漏掉数字或行。',
                'included': False,
                'external_ref': '',
                'kind': '',
                'symbol': '',
                'trade_currency': cur_default,
                'settle_currency': cur_default,
                'quantity': None,
                'price': None,
                'gross_amount': None,
                'net_amount': None,
                'fee': None,
                'fee_currency': '',
                'fee_missing': False,
                'fee_source': 'missing',
                'raw_occurred_at': '',
                'has_explicit_tz': False,
                'raw_local_dt': '',
                'time_precision': 'unknown',
                'occurred_at_utc': None,
                'issues': ['ocr_low_confidence_box'],
                'warnings': ['请点击高亮框回看原图核对'],
            })

        lines: list[dict[str, Any]] = []
        if page.get('mode') == 'pdf_text_layer' and page.get('text_layer'):
            for raw_ln in str(page['text_layer']).splitlines():
                t = raw_ln.strip()
                if t:
                    lines.append({'text': t, 'min_confidence': 1.0, 'bbox': None, 'y_mid': 0.0})
        else:
            lines = _group_rec_items_into_lines(list(page.get('rec_items') or []))

        cur_page_sigs: list[tuple[int, str, str]] = []
        # First check for one or more structured two-column key-value trade confirmation cards
        kv_cards, kv_consumed = _try_parse_kv_cards(
            lines,
            att_id=att_id,
            page_no=page_no,
            transform=transform,
            cur_default=cur_default,
        )
        for kv_card in kv_cards:
            kv_card['row_index'] = len(rows)
            rows.append(kv_card)
            if kv_card['role'] == 'trade':
                cur_page_sigs.append((kv_card['row_index'], re.sub(r'\s+', ' ', kv_card['raw_text'].lower()), att_id))

        for ln_idx, ln in enumerate(lines):
            if ln_idx in kv_consumed:
                continue
            text = ln['text']
            low = text.lower()
            locator = {
                'attachment_id': att_id,
                'page_no': page_no,
                'bbox': ln['bbox'],
                'transform': transform,
            }

            if _is_fixed_header_line(text):
                continue

            if any(w in low for w in _FOOTER_TOTAL_WORDS):
                rows.append({
                    'row_index': len(rows),
                    'section_name': 'ocr_summary',
                    'locator': locator,
                    'raw_text': text[:2000],
                    'raw_data': {'ocr_confidence': ln['min_confidence'], 'line_kind': 'footer_total'},
                    'role': 'verification',
                    'role_reason': '表尾合计/汇总行，仅作核验参考，不作为成交入账。',
                    'included': False,
                    'external_ref': '',
                    'kind': 'SUMMARY',
                    'symbol': '',
                    'trade_currency': cur_default,
                    'settle_currency': cur_default,
                    'quantity': None,
                    'price': None,
                    'gross_amount': None,
                    'net_amount': None,
                    'fee': None,
                    'fee_currency': '',
                    'fee_missing': False,
                    'fee_source': 'missing',
                    'raw_occurred_at': '',
                    'has_explicit_tz': False,
                    'raw_local_dt': '',
                    'time_precision': 'unknown',
                    'occurred_at_utc': None,
                    'issues': [],
                    'warnings': [],
                })
                continue

            if any(w in low for w in _NON_EXECUTED_WORDS):
                rows.append({
                    'row_index': len(rows),
                    'section_name': 'ocr_non_executed',
                    'locator': locator,
                    'raw_text': text[:2000],
                    'raw_data': {'ocr_confidence': ln['min_confidence'], 'line_kind': 'non_executed'},
                    'role': 'excluded',
                    'role_reason': '委托/撤单/未成交/申请中记录，不计入正式成交。',
                    'included': False,
                    'external_ref': '',
                    'kind': 'ORDER',
                    'symbol': '',
                    'trade_currency': cur_default,
                    'settle_currency': cur_default,
                    'quantity': None,
                    'price': None,
                    'gross_amount': None,
                    'net_amount': None,
                    'fee': None,
                    'fee_currency': '',
                    'fee_missing': False,
                    'fee_source': 'missing',
                    'raw_occurred_at': '',
                    'has_explicit_tz': False,
                    'raw_local_dt': '',
                    'time_precision': 'unknown',
                    'occurred_at_utc': None,
                    'issues': [],
                    'warnings': [],
                })
                continue

            # Check holding snapshot line
            m_snap = _SNAPSHOT_LINE_RE.search(text)
            if m_snap:
                sym = preserve_raw_symbol(m_snap.group('symbol'))
                qty = parse_decimal_opt(m_snap.group('qty'))
                val = parse_decimal_opt(m_snap.group('value'))
                cost = parse_decimal_opt(m_snap.group('cost'))
                ccy = str(m_snap.group('ccy') or cur_default).strip().upper()
                as_of_raw = str(m_snap.group('as_of') or '').strip()
                as_of_utc = None
                if as_of_raw:
                    try:
                        parsed_dt = datetime.fromisoformat(as_of_raw.replace('Z', '+00:00'))
                        if parsed_dt.tzinfo is not None:
                            as_of_utc = parsed_dt.astimezone(timezone.utc)
                    except ValueError:
                        as_of_utc = None
                row_issues: list[str] = []
                row_warns: list[str] = ['OCR 识别内容必须经人工核对确认']
                if val is None:
                    row_issues.append('snapshot_missing_market_value')
                if not as_of_raw or as_of_utc is None:
                    row_issues.append('snapshot_missing_as_of_tz')
                if not ccy:
                    row_issues.append('snapshot_missing_currency')
                r_idx = len(rows)
                rows.append({
                    'row_index': r_idx,
                    'section_name': 'ocr_snapshot',
                    'locator': locator,
                    'raw_text': text[:2000],
                    'raw_data': {
                        'ocr_confidence': ln['min_confidence'],
                        'line_kind': 'holding_snapshot',
                        'snapshot_value': str(val) if val is not None else None,
                        'snapshot_cost': str(cost) if cost is not None else None,
                        'snapshot_as_of': as_of_raw or None,
                    },
                    'role': 'verification' if row_issues else 'trade',
                    'role_reason': (
                        '仅含股数/缺少市值或带时区时点，仅留作证据，不倒推成本或成交。'
                        if row_issues
                        else '持仓快照候选行（需人工确认真实账户与单一币种后独立提交）。'
                    ),
                    'included': not bool(row_issues),
                    'external_ref': '',
                    'kind': 'HOLDING_SNAPSHOT',
                    'symbol': sym,
                    'trade_currency': ccy,
                    'settle_currency': ccy,
                    'quantity': qty,
                    'price': None,
                    'gross_amount': val,
                    'net_amount': val,
                    'fee': None,
                    'fee_currency': '',
                    'fee_missing': False,
                    'fee_source': 'missing',
                    'raw_occurred_at': as_of_raw,
                    'has_explicit_tz': as_of_utc is not None,
                    'raw_local_dt': as_of_raw,
                    'time_precision': 'datetime' if as_of_utc is not None else 'unknown',
                    'occurred_at_utc': as_of_utc,
                    'issues': row_issues,
                    'warnings': row_warns,
                })
                cur_page_sigs.append((r_idx, re.sub(r'\s+', ' ', text.lower()), att_id))
                continue

            # Check trade fill line
            m_tr = _TRADE_LINE_RE.search(text)
            if m_tr:
                kind = _norm_side(m_tr.group('side'))
                sym = preserve_raw_symbol(m_tr.group('symbol'))
                qty = parse_decimal_opt(m_tr.group('qty'))
                px = parse_decimal_opt(m_tr.group('price'))
                amt = parse_decimal_opt(m_tr.group('amount'))
                fee = parse_decimal_opt(m_tr.group('fee'))
                ccy = str(m_tr.group('ccy') or cur_default).strip().upper()
                dt_raw = str(m_tr.group('dt') or '').strip()
                dt_utc, has_tz, prec = _parse_raw_timestamp_utc(dt_raw)
                m_ref = _EXT_REF_RE.search(text)
                ext_ref = m_ref.group(1).strip() if m_ref else ''
                if amt is None and qty is not None and px is not None:
                    amt = qty * px
                row_issues = []
                if fee is None:
                    row_issues.append('fee_missing')
                if not dt_raw or dt_utc is None:
                    row_issues.append('missing_timestamp')
                r_idx = len(rows)
                rows.append({
                    'row_index': r_idx,
                    'section_name': 'ocr_trades',
                    'locator': locator,
                    'raw_text': text[:2000],
                    'raw_data': {'ocr_confidence': ln['min_confidence'], 'line_kind': 'trade_fill'},
                    'role': 'trade',
                    'role_reason': 'OCR 识别成交候选行（必须人工核对确认，缺费用或时区不填零）。',
                    'included': True,
                    'external_ref': ext_ref,
                    'kind': kind,
                    'symbol': sym,
                    'trade_currency': ccy,
                    'settle_currency': ccy,
                    'quantity': qty,
                    'price': px,
                    'gross_amount': amt,
                    'net_amount': None,
                    'fee': fee,
                    'fee_currency': ccy if fee is not None else '',
                    'fee_missing': fee is None,
                    'fee_source': 'raw' if fee is not None else 'missing',
                    'raw_occurred_at': dt_raw,
                    'has_explicit_tz': has_tz,
                    'raw_local_dt': dt_raw,
                    'time_precision': prec,
                    'occurred_at_utc': dt_utc,
                    'issues': row_issues,
                    'warnings': ['OCR 内容须人工核对确认'],
                })
                cur_page_sigs.append((r_idx, re.sub(r'\s+', ' ', text.lower()), att_id))
                continue

            # Unrecognized line with digits -> unresolved so no transaction line is silently dropped
            if re.search(r'\d', text):
                rows.append({
                    'row_index': len(rows),
                    'section_name': 'ocr_unresolved',
                    'locator': locator,
                    'raw_text': text[:2000],
                    'raw_data': {'ocr_confidence': ln['min_confidence'], 'line_kind': 'unparsed_numeric'},
                    'role': 'unresolved',
                    'role_reason': '含数字的未结构化文本行，保留供人工核对确认是否为交易或持仓。',
                    'included': False,
                    'external_ref': '',
                    'kind': '',
                    'symbol': '',
                    'trade_currency': cur_default,
                    'settle_currency': cur_default,
                    'quantity': None,
                    'price': None,
                    'gross_amount': None,
                    'net_amount': None,
                    'fee': None,
                    'fee_currency': '',
                    'fee_missing': False,
                    'fee_source': 'missing',
                    'raw_occurred_at': '',
                    'has_explicit_tz': False,
                    'raw_local_dt': '',
                    'time_precision': 'unknown',
                    'occurred_at_utc': None,
                    'issues': ['ocr_unparsed_line'],
                    'warnings': [],
                })

        # Multi-image adjacent overlap detection (compare bottom of previous page vs top of current page)
        if p_idx > 0 and page_line_signatures[-1] and cur_page_sigs:
            prev_tail = page_line_signatures[-1][-6:]
            cur_head = cur_page_sigs[:6]
            for prev_ridx, prev_sig, prev_att in prev_tail:
                for cur_ridx, cur_sig, cur_att in cur_head:
                    if prev_att == cur_att and page_no == int(page_results[p_idx - 1].get('page_no') or 1):
                        continue
                    if prev_sig == cur_sig:
                        cand_id = f'ov:{prev_ridx}:{cur_ridx}'
                        overlap_candidates.append({
                            'id': cand_id,
                            'left_row_index': prev_ridx,
                            'right_row_index': cur_ridx,
                            'left_attachment_id': prev_att,
                            'right_attachment_id': cur_att,
                            'text_preview': rows[prev_ridx]['raw_text'][:160],
                            'resolution': 'pending',  # pending | same_row | two_trades | uncertain
                        })
        page_line_signatures.append(cur_page_sigs)

    if overlap_candidates:
        hard_blocks.append({
            'code': 'unresolved_image_overlap',
            'message': f'检测到 {len(overlap_candidates)} 处相邻截图重叠候选，请并排核对原图并逐项裁决（同一行 / 两笔成交 / 暂不确定）后再提交。',
        })
    if unread_count > 0:
        warnings.append(f'存在 {unread_count} 处低置信度或未读检测框，请对照原图复核。')
    if failed_pages_count > 0:
        hard_blocks.append({
            'code': 'ocr_partial_pages_failed',
            'message': f'有 {failed_pages_count} 页识别失败，禁止静默提交，请重试失败页或人工核对补录。',
        })
        warnings.append(f'有 {failed_pages_count} 页识别失败，可重试未处理页或人工补录。')
    if degraded_pages_count > 0:
        hard_blocks.append({
            'code': 'ocr_weights_missing_or_degraded',
            'message': f'有 {degraded_pages_count} 页因缺少本地离线 OCR 权重或初始化失败而降级，请检查权重后重试或对照原图人工补录。',
        })
    if not rows:
        hard_blocks.append({
            'code': 'ocr_zero_rows_extracted',
            'message': '整包未识别出任何成交或持仓候选行，请检查原图清晰度/权重后重试，或对照原图人工补录。',
        })

    # Determine currency breakdown for snapshot/mixed statements
    currencies_found: dict[str, int] = {}
    has_trades = False
    has_snapshots = False
    for r in rows:
        if r['kind'] == 'HOLDING_SNAPSHOT':
            has_snapshots = True
        elif r['role'] == 'trade':
            has_trades = True
        c = str(r.get('trade_currency') or '').strip().upper()
        if c:
            currencies_found[c] = currencies_found.get(c, 0) + 1

    statement_kind = (
        'mixed' if (has_trades and has_snapshots)
        else ('snapshot' if has_snapshots else 'trade')
    )

    return {
        'rows': rows,
        'warnings': warnings,
        'hard_blocks': hard_blocks,
        'overlap_candidates': overlap_candidates,
        'statement_kind': statement_kind,
        'currencies_found': currencies_found,
        'unread_count': unread_count,
        'failed_pages_count': failed_pages_count,
    }
