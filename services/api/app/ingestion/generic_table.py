"""Generic multi-section / multi-sheet CSV & XLSX extractor with manual column mapping (M1b).

Design & safety invariants:
- Never executes Excel formulas (`read_only=True, data_only=False`); formula cells are preserved
  verbatim as literal text strings and flagged in warnings/notes.
- Streaming header-aware splitter handles:
  - CSV repeated/new header rows with **zero blank line** between sections!
  - Blank lines followed by **continuation data** (no new header) without losing the first row!
  - Multiple tables inside the **same XLSX worksheet**!
- Duplicate identical column headers (e.g. two `Price` columns) are disambiguated positionally
  (`Price`, `Price (2)`) AND flagged in `ambiguous_columns` — NEVER silently overwritten!
- Manual mapping rejects mapping the same source column to two different canonical fields (`422`),
  validates canonical keys and real header membership, and re-reads strictly from the original file.
"""
from __future__ import annotations

import csv
import io
from pathlib import Path
import re
from typing import Any

MAPPABLE_FIELDS: list[dict[str, str]] = [
    {'key': 'external_ref', 'label': '外部编号 / 成交号'},
    {'key': 'occurred_at', 'label': '成交时间（含日期与时刻）'},
    {'key': 'trade_date', 'label': '交易日期'},
    {'key': 'trade_clock', 'label': '交易时刻'},
    {'key': 'kind', 'label': '交易方向 / 类型'},
    {'key': 'symbol', 'label': '标的代码'},
    {'key': 'currency', 'label': '交易币种'},
    {'key': 'settle_currency', 'label': '交收币种'},
    {'key': 'report_currency', 'label': '折算参考币种'},
    {'key': 'quantity', 'label': '数量 / 份额'},
    {'key': 'price', 'label': '成交单价'},
    {'key': 'gross_amount', 'label': '成交毛额 / 金额'},
    {'key': 'net_amount', 'label': '实付/实收净额'},
    {'key': 'fee', 'label': '手续费 / 佣金'},
    {'key': 'fee_currency', 'label': '手续费币种'},
    {'key': 'fx_pair_id', 'label': '换汇配对编号'},
    {'key': 'row_type', 'label': '行角色（成交/核验/排除/期初期末）'},
    {'key': 'asset_category', 'label': '产品类别'},
]
VALID_MAPPABLE_KEYS = frozenset(f['key'] for f in MAPPABLE_FIELDS)

HEADER_SYNONYMS: dict[str, tuple[str, ...]] = {
    'external_ref': ('source_id', 'external_ref', 'trade_id', 'order_id', 'exec_id', 'deal_id', 'execution_id', 'id', '成交号', '成交编号', '订单号', '订单编号', '交易编号', '流水号'),
    'occurred_at': ('occurred_at', 'timestamp', 'datetime', 'date/time', 'trade_time', 'executed_at', 'time', '成交时间', '交易时间', '时间', '日期时间', '日期/时间'),
    'trade_date': ('date', 'trade_date', 'settle_date', '日期', '交易日期', '成交日期'),
    'trade_clock': ('clock', 'time_of_day', '成交时刻', '时刻'),
    'kind': ('kind', 'action', 'side', 'direction', 'type', 'tradetype', '方向', '类型', '买卖方向', '交易类型', '业务类型'),
    'symbol': ('symbol', 'code', 'ticker', 'instrument', 'asset', '代码', '标的代码', '证券代码', '标的'),
    'currency': ('currency', 'ccy', 'trade_currency', 'settlement_currency', '币种', '计价币', '货币', '结算币种'),
    'settle_currency': ('settle_currency', 'settlement_currency', '交收币种'),
    'report_currency': ('report_currency', 'base_currency', '折算币种', '基础货币'),
    'quantity': ('quantity', 'qty', 'shares', 'volume', 'size', '数量', '股数', '份额', '成交数量'),
    'price': ('price', 'avg_price', 'fill_price', 'unit_price', 't.price', 'trade_price', '成交价', '成交价格', '单价', '均价', '净值'),
    'gross_amount': ('gross_amount', 'amount', 'notional', 'proceeds', 'total', '金额', '成交金额', '毛额', '发生金额'),
    'net_amount': ('net_amount', 'net', '净额', '实付金额', '实收金额'),
    'fee': ('fee', 'commission', 'charge', 'fees', 'tax', 'comm/fee', '手续费', '佣金', '费用', '佣金/费用', '佣金/税', '佣金/税费'),
    'fee_currency': ('fee_currency', 'commission_currency', 'comm_currency', '费用币种', '手续费币种', '佣金币种'),
    'fx_pair_id': ('fx_pair_id', 'pair_id', '换汇编号', '配对编号'),
    'row_type': ('row_type', 'record_type', 'line_type', '行类型'),
    'asset_category': ('asset_category', 'asset_class', 'product', '资产类别', '产品类别'),
}

_EXACT_MAP: dict[str, str] = {}
_SYN_MAP: dict[str, str] = {}
for _canon, _aliases in HEADER_SYNONYMS.items():
    for _idx, _al in enumerate(_aliases):
        _nk = re.sub(r'[\s\-_/\\.:：]+', '', _al.lower())
        if _idx == 0:
            _EXACT_MAP[_nk] = _canon
        _SYN_MAP[_nk] = _canon

_ISO_OR_NUM_RE = re.compile(r'^(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|[-+]?[\d,]+(?:\.\d+)?)$')


def _norm_h(raw: Any) -> str:
    return re.sub(r'[\s\-_/\\.:：]+', '', str(raw or '').strip().lower())


def _disambiguate_headers(raw_vals: list[Any]) -> tuple[list[str], list[dict[str, Any]]]:
    """Ensure duplicate identical header names keep positional identity & emit ambiguity notices."""
    counts: dict[str, int] = {}
    out: list[str] = []
    seen_pos: dict[str, list[str]] = {}
    for i, c in enumerate(raw_vals):
        base = str(c).strip() if c is not None and str(c).strip() else f'col_{i + 1}'
        n = counts.get(base, 0) + 1
        counts[base] = n
        label = base if n == 1 else f'{base} ({n})'
        out.append(label)
        seen_pos.setdefault(base, []).append(label)
    dup_amb = [
        {'canonical': f'duplicate_header:{base}', 'candidates': labels}
        for base, labels in seen_pos.items() if len(labels) > 1
    ]
    return out, dup_amb


def detect_columns_mapping(headers: list[str]) -> dict[str, Any]:
    """Semantically map headers -> canonical fields, flagging ambiguous & unmapped columns honestly."""
    candidates_by_canon: dict[str, list[str]] = {}
    confidence: dict[str, str] = {}
    for h in headers:
        hs = h.strip()
        if not hs:
            continue
        # Strip positional suffix like `Price (2)` only for canonical lookup
        base_hs = re.sub(r'\s+\(\d+\)$', '', hs)
        nk = _norm_h(base_hs)
        canon = _EXACT_MAP.get(nk) or _SYN_MAP.get(nk)
        if canon:
            candidates_by_canon.setdefault(canon, []).append(hs)
            confidence[hs] = 'exact' if nk in _EXACT_MAP else 'synonym'

    detected: dict[str, str] = {}
    ambiguous: list[dict[str, Any]] = []
    used_headers: set[str] = set()
    for canon, cands in candidates_by_canon.items():
        if len(cands) == 1:
            detected[canon] = cands[0]
            used_headers.add(cands[0])
        else:
            exact_hits = [c for c in cands if confidence.get(c) == 'exact']
            if len(exact_hits) == 1 and not any(re.search(r'\s+\(\d+\)$', c) for c in cands):
                detected[canon] = exact_hits[0]
                used_headers.add(exact_hits[0])
            else:
                ambiguous.append({'canonical': canon, 'candidates': cands})

    unmapped = [h.strip() for h in headers if h.strip() and h.strip() not in used_headers]
    # Split `Date, Time` columns: when `trade_date` is present and `occurred_at` is a bare clock label (`Time`/`时间`),
    # promote it to `trade_clock` so date + clock merge accurately under the chosen timezone!
    if 'trade_date' in detected and 'occurred_at' in detected and 'trade_clock' not in detected:
        occ_col = detected['occurred_at']
        if _norm_h(re.sub(r'\s+\(\d+\)$', '', occ_col)) in {'time', '时间', '时刻'}:
            detected['trade_clock'] = occ_col
            del detected['occurred_at']
    return {
        'detected_mapping': detected,
        'confidence': confidence,
        'ambiguous_columns': ambiguous,
        'unmapped_columns': unmapped,
    }


def _is_strong_header_row(cells: list[Any]) -> bool:
    non_empty = [str(c).strip() for c in cells if c is not None and str(c).strip()]
    if len(non_empty) < 2:
        return False
    if any(_ISO_OR_NUM_RE.match(c) for c in non_empty):
        return False
    hits = sum(1 for c in non_empty if _norm_h(c) in _SYN_MAP)
    return hits >= 2


def _score_initial_header(cells: list[Any]) -> int:
    non_empty = [str(c).strip() for c in cells if c is not None and str(c).strip()]
    if len(non_empty) < 2:
        return 0
    hits = sum(1 for c in non_empty if _norm_h(c) in _SYN_MAP)
    if hits >= 2 and not any(_ISO_OR_NUM_RE.match(c) for c in non_empty):
        return hits * 10 + len(non_empty)
    numeric_cnt = sum(1 for c in non_empty if _ISO_OR_NUM_RE.match(c))
    if len(non_empty) >= 3 and numeric_cnt == 0:
        return len(non_empty)
    return 0


def _split_stream_sections(
    non_empty_rows: list[tuple[int, list[Any]]],
    *,
    id_prefix: str,
    sheet_name: str | None = None,
    blank_before_rows: set[int] | None = None,
) -> list[dict[str, Any]]:
    """Split a stream of non-empty `(row_no, vals)` rows into true table sections.

    - Handles repeated/new header rows with ZERO blank line between sections!
    - Handles blank lines followed by continuation data (same width) WITHOUT dropping the first row!
    - Handles blank lines followed by a structurally different text block (e.g. notes table) as a NEW section!
    """
    if not non_empty_rows:
        return []

    bbr = blank_before_rows or set()
    sections: list[dict[str, Any]] = []
    pos = 0
    n = len(non_empty_rows)
    sec_num = 0

    while pos < n:
        # ALWAYS pick the EARLIEST credible header row (NEVER skip over an earlier 1-row table
        # just because a later section's header happens to have one more column!).
        scan_end = min(n, pos + 5)
        best_p = pos
        found_strong = False
        for p in range(pos, scan_end):
            if _is_strong_header_row(non_empty_rows[p][1]):
                best_p = p
                found_strong = True
                break
        if not found_strong:
            for p in range(pos, scan_end):
                if _score_initial_header(non_empty_rows[p][1]) > 0:
                    best_p = p
                    break

        preamble_rows = non_empty_rows[pos:best_p]
        hdr_row_no, hdr_raw = non_empty_rows[best_p]
        headers, dup_amb = _disambiguate_headers(hdr_raw)
        hdr_width = sum(1 for c in hdr_raw if c is not None and str(c).strip())
        data_rows: list[tuple[int, list[Any]]] = []
        raw_block: list[tuple[int, list[Any]]] = list(non_empty_rows[pos:best_p + 1])

        pos = best_p + 1
        while pos < n:
            cur_ln, cur_vals = non_empty_rows[pos]
            if _is_strong_header_row(cur_vals):
                break
            if cur_ln in bbr:
                non_empty_cur = [str(c).strip() for c in cur_vals if c is not None and str(c).strip()]
                is_diff_text_block = (
                    len(non_empty_cur) < hdr_width
                    and not any(_ISO_OR_NUM_RE.match(x) for x in non_empty_cur)
                )
                if is_diff_text_block:
                    break
            data_rows.append((cur_ln, cur_vals))
            raw_block.append((cur_ln, cur_vals))
            pos += 1

        # Edge case: if a section had a preamble-only 1-column note followed by another header immediately,
        # keep it cleanly as an excluded section so zero lines are dropped.
        sec_num += 1
        sid = f'{id_prefix}_{sec_num}'
        if sheet_name:
            name = sheet_name if sec_num == 1 else f'{sheet_name}#{sec_num}'
        else:
            name = f'section_{sec_num}'
            if preamble_rows:
                first_txt = next((str(c).strip() for c in preamble_rows[0][1] if c is not None and str(c).strip()), '')
                if first_txt and len(first_txt) <= 40:
                    name = first_txt
        sections.append({
            'section_id': sid,
            'name': name,
            'sheet': sheet_name,
            'header_row': hdr_row_no,
            'headers': headers,
            'dup_amb': dup_amb,
            'preamble_rows': preamble_rows,
            'data_rows': data_rows,
            'raw_block': raw_block,
        })

    return sections


def _excel_number_format_has_time(fmt: str | None) -> bool:
    s = re.sub(r'"[^"]*"|\[[^\]]*\]|\\.', '', str(fmt or '').lower())
    return bool(re.search(r'[hs]|am/pm|a/p', s))


def _read_xlsx_sections(path: Path) -> tuple[list[dict[str, Any]], int]:
    """Read every XLSX worksheet independently without executing formulas (`data_only=False`).

    Inspects `cell.number_format` so Excel date-only cells read by openpyxl as midnight `datetime`
    are preserved honestly as `datetime.date` (NEVER fabricating `00:00:00`), while genuine midnight
    timestamps with time formatting remain `datetime`!
    """
    from datetime import date as _date, datetime as _dt
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=False)
    formula_cells = 0
    sections: list[dict[str, Any]] = []
    try:
        for s_idx, sname in enumerate(wb.sheetnames, 1):
            ws = wb[sname]
            non_empty_rows: list[tuple[int, list[Any]]] = []
            blank_before: set[int] = set()
            prev_was_blank = False
            for excel_row_no, cell_row in enumerate(ws.iter_rows(values_only=False), 1):
                row_vals: list[Any] = []
                any_val = False
                for cell in cell_row:
                    v = cell.value
                    if isinstance(v, str) and v.startswith('='):
                        formula_cells += 1
                    elif isinstance(v, _dt) and v.hour == 0 and v.minute == 0 and v.second == 0 and v.microsecond == 0:
                        if not _excel_number_format_has_time(getattr(cell, 'number_format', '')):
                            v = _date(v.year, v.month, v.day)
                    if v is not None and str(v).strip() != '':
                        any_val = True
                    row_vals.append(v)
                if not any_val:
                    prev_was_blank = True
                    continue
                if prev_was_blank:
                    blank_before.add(excel_row_no)
                    prev_was_blank = False
                non_empty_rows.append((excel_row_no, row_vals))
            if not non_empty_rows:
                continue
            sheet_secs = _split_stream_sections(
                non_empty_rows, id_prefix=f'sheet_{s_idx}', sheet_name=sname, blank_before_rows=blank_before,
            )
            if len(sheet_secs) == 1:
                sheet_secs[0]['section_id'] = f'sheet_{s_idx}'
            sections.extend(sheet_secs)
    finally:
        wb.close()
    return sections, formula_cells


def extract_generic_table_bundle(
    path: Path,
    suffix: str,
    *,
    section_mappings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Extract multi-section CSV/TSV/TXT or multi-sheet XLSX with optional validated manual mappings."""
    formula_cells = 0
    if suffix in {'.csv', '.tsv', '.txt'}:
        blob = path.read_bytes()
        try:
            text = blob.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = blob.decode('gb18030')
        delim = '\t' if suffix == '.tsv' else ','
        try:
            dialect = csv.Sniffer().sniff(text[:8192], delimiters=',;\t')
            delim = dialect.delimiter
        except Exception:
            pass
        non_empty_rows: list[tuple[int, list[Any]]] = []
        blank_before: set[int] = set()
        prev_blank = False
        for idx, row in enumerate(csv.reader(io.StringIO(text), delimiter=delim), 1):
            if not any(c.strip() for c in row):
                prev_blank = True
                continue
            if prev_blank:
                blank_before.add(idx)
                prev_blank = False
            non_empty_rows.append((idx, row))
        raw_sections = _split_stream_sections(non_empty_rows, id_prefix='sec', sheet_name=None, blank_before_rows=blank_before)
        base_ext_name = 'generic_table_csv'
    elif suffix == '.xlsx':
        raw_sections, formula_cells = _read_xlsx_sections(path)
        base_ext_name = 'generic_xlsx'
    else:
        raise ValueError(f'通用多表提取不支持后缀：{suffix}')

    override_by_id: dict[str, dict[str, Any]] = {}
    for sm in (section_mappings or []):
        if isinstance(sm, dict) and sm.get('section_id'):
            override_by_id[str(sm['section_id'])] = sm

    known_ids = {s['section_id'] for s in raw_sections}
    for sid in override_by_id:
        if sid not in known_ids:
            raise ValueError(f'手工映射引用了不存在的分段/工作表：{sid}')

    sections_meta: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    all_l1_std = False
    has_manual_mapping = bool(override_by_id)
    has_ambiguous = False

    for s_idx, sec in enumerate(raw_sections):
        sid = sec['section_id']
        ov = override_by_id.get(sid)
        skip_section = False
        active_hdr_row = sec['header_row']
        headers = list(sec['headers'])
        dup_amb = list(sec.get('dup_amb') or [])
        data_rows = list(sec['data_rows'])
        preamble_rows = list(sec['preamble_rows'])

        if ov and ov.get('header_row') is not None:
            want_hr = int(ov['header_row'])
            match_pos = next((i for i, (ln, _vals) in enumerate(sec['raw_block']) if ln == want_hr), None)
            if match_pos is None:
                raise ValueError(f'分段 {sec["name"]} 不存在指定的表头行号：{want_hr}')
            active_hdr_row = want_hr
            headers, dup_amb = _disambiguate_headers(sec['raw_block'][match_pos][1])
            preamble_rows = sec['raw_block'][:match_pos]
            data_rows = sec['raw_block'][match_pos + 1:]

        col_info = detect_columns_mapping(headers)
        effective_mapping = dict(col_info['detected_mapping'])
        ambiguous = list(dup_amb) + list(col_info['ambiguous_columns'])
        unmapped = list(col_info['unmapped_columns'])

        if ov:
            skip_section = bool(ov.get('skip_section'))
            if isinstance(ov.get('mapping'), dict):
                validated_map: dict[str, str] = {}
                used_src_cols: dict[str, str] = {}
                header_set = set(headers)
                for canon_k, src_col in ov['mapping'].items():
                    if not src_col:
                        continue
                    ck = str(canon_k).strip()
                    sc = str(src_col).strip()
                    if ck not in VALID_MAPPABLE_KEYS:
                        raise ValueError(f'不支持的标准映射字段：{ck}')
                    if sc not in header_set:
                        raise ValueError(f'分段 {sec["name"]} 的原始表头中不存在列：{sc}')
                    if sc in used_src_cols:
                        raise ValueError(
                            f'同一源列（{sc}）不能同时映射到多个标准字段（{used_src_cols[sc]} 与 {ck}）。'
                        )
                    used_src_cols[sc] = ck
                    validated_map[ck] = sc
                effective_mapping = validated_map
                ambiguous = []
                unmapped = [h for h in headers if h not in used_src_cols]

        if ambiguous:
            has_ambiguous = True

        if s_idx == 0 and len(raw_sections) == 1 and not has_manual_mapping and not ambiguous and not skip_section:
            norm_h = {_norm_h(h) for h in headers}
            if {'sourceid', 'occurredat', 'kind', 'symbol', 'currency', 'quantity', 'price', 'fee', 'feecurrency'}.issubset(norm_h):
                all_l1_std = True

        sections_meta.append({
            'section_id': sid,
            'name': sec['name'],
            'sheet': sec['sheet'],
            'header_row': active_hdr_row,
            'row_count': len(data_rows),
            'ignored_preamble_rows': len(preamble_rows),
            'headers': headers,
            'detected_mapping': effective_mapping,
            'confidence': col_info['confidence'],
            'ambiguous_columns': ambiguous,
            'unmapped_columns': unmapped,
            'skip_section': skip_section,
            'manual_mapped': bool(ov),
            'extraction_mode': 'manual_mapping' if ov else ('standard_template' if all_l1_std else 'generic_table'),
        })

        for row_no, vals in data_rows:
            raw_d = {headers[i]: ('' if i >= len(vals) or vals[i] is None else str(vals[i])) for i in range(len(headers))}
            mapped: dict[str, Any] = {}
            for canon_k, src_col in effective_mapping.items():
                if src_col in raw_d:
                    mapped[canon_k] = raw_d[src_col]
            has_formula = any(isinstance(v, str) and v.startswith('=') for v in vals)
            records.append({
                'section_id': sid,
                'section_name': sec['name'],
                'sheet': sec['sheet'],
                'row_no': row_no,
                'header_row': active_hdr_row,
                'raw': raw_d,
                'mapped': mapped,
                'skip_section': skip_section,
                'has_formula': has_formula,
            })

    layer = 'L1' if all_l1_std else 'L2'
    ext_name = (
        ('standard_template_csv' if suffix != '.xlsx' else 'standard_template_xlsx')
        if all_l1_std
        else ('manual_mapped_table' if has_manual_mapping else base_ext_name)
    )
    notes: list[str] = []
    if len(raw_sections) > 1:
        notes.append(f'检测到 {len(raw_sections)} 个分段/工作表，已按独立表头与行号分别定位提取。')
    if formula_cells > 0:
        notes.append(f'检测到 {formula_cells} 个 Excel 公式单元格，已按安全策略保留原文文本且不执行公式计算，请人工核对数值。')
    if has_ambiguous:
        notes.append('存在语义歧义或重复列名（多列候选同一标准字段），请通过“手工列映射”确认后再提交。')
    if has_manual_mapping:
        notes.append('已应用手工列映射并从原件重新解析生成新版本（旧预览摘要已失效）。')

    return {
        'extractor_layer': layer,
        'extractor_name': ext_name,
        'l1_certified': all_l1_std,
        'sections': sections_meta,
        'records': records,
        'notes': notes,
        'has_ambiguous': has_ambiguous,
        'has_manual_mapping': has_manual_mapping,
        'formula_cells': formula_cells,
    }
